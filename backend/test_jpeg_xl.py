"""JPEG XL round trips, review/upload contracts, and failure handling."""

import shutil
import struct
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from backend.jobs import _encode_jxl_image, new_job, process_image_job, update_job
from backend.media import build_cjxl_cmd, image_preview_path
from backend.routes import bp
from backend.state import _jobs, _queue_order


class PhotoOutputTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.directory = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.asset_id = "12345678-1234-1234-1234-123456789abc"
        self.params = {"media": "image", "name": "holiday.JPEG", "photo_format": "jxl"}
        self.env = {"url": "https://immich.test", "api_key": "test-key"}
        self.stack.enter_context(patch("backend.jobs.WORK_DIR", str(self.directory)))
        self.stack.enter_context(patch("backend.jobs.BACKUP_DIR", str(self.directory / "backup")))
        self.stack.enter_context(patch("backend.jobs.shutil.which", return_value="/usr/bin/tool"))
        for name in ("emit_job_update", "broadcast_queue_update", "append_csv_log"):
            self.stack.enter_context(patch(f"backend.jobs.{name}"))
        self.replace = self.stack.enter_context(patch("backend.jobs.do_replace"))
        self.download = self.stack.enter_context(patch(
            "backend.jobs.download_original", side_effect=self.download_original))
        self.encoder = self.stack.enter_context(patch(
            "backend.jobs._encode_jxl_image", side_effect=self.encode))
        self.output = self.directory / f"{self.asset_id}_out.jxl"
        self.preview = Path(image_preview_path(str(self.output)))
        self.addCleanup(lambda: _jobs.pop(self.asset_id, None))
        self.addCleanup(lambda: _queue_order.remove(self.asset_id)
                        if self.asset_id in _queue_order else None)
        app = Flask(__name__)
        app.register_blueprint(bp)
        self.client = app.test_client()

    def download_original(self, env, asset_id, path, **kwargs):
        Path(path).write_bytes(b"\xff\xd8\xfforiginal" * 100)
        return True, ""

    def encode(self, src, out, asset_id, threads, preview=True, distance=0, effort=7, pixels=False):
        Path(out).write_bytes(b"encoded jxl" * 50)
        if preview:
            Path(image_preview_path(out)).write_bytes(b"png-preview")
        return True, ""

    def process(self, **overrides):
        params = {**self.params, **overrides}
        _jobs[self.asset_id] = new_job(self.asset_id, params)
        process_image_job(self.env, self.asset_id, params)
        return _jobs[self.asset_id]

    def test_review_serves_png_but_confirms_jxl_name_and_mime(self):
        job = self.process(photo_target_savings="not applicable")
        self.assertEqual(job["status"], "review")
        self.assertEqual(job["new_codec"], "JPEG XL")
        self.assertEqual(job["_upload_name"], "holiday.jxl")
        response = self.client.get(f"/api/preview/{self.asset_id}")
        self.assertEqual(response.mimetype, "image/png")
        self.assertEqual(response.data, b"png-preview")
        response.close()
        with (
            patch("backend.routes.schedule_confirmation") as schedule,
            patch("backend.routes.do_replace") as replace,
        ):
            response = self.client.post(f"/api/confirm/{self.asset_id}")
            schedule.call_args.args[1]()
        self.assertEqual(response.status_code, 200)
        replace.assert_called_once()
        self.assertEqual(replace.call_args.args[2:4], ("holiday.jxl", str(self.output)))
        self.assertEqual(replace.call_args.kwargs, {"mime": "image/jxl", "tag_name": ""})

    def test_automatic_replacement_uploads_jxl_and_records_backup(self):
        job = self.process(confirm=False)
        self.assertEqual(self.replace.call_args.args[2:4], ("holiday.jxl", str(self.output)))
        self.assertEqual(self.replace.call_args.kwargs["mime"], "image/jxl")
        self.assertFalse(self.preview.exists())
        backup = self.directory / "backup" / f"{self.asset_id}_holiday.JPEG"
        self.assertEqual(backup.read_bytes(), b"\xff\xd8\xfforiginal" * 100)
        self.assertEqual(job["_backup_path"], str(backup))

    def test_lossy_distance_reaches_encoder_and_review(self):
        job = self.process(photo_jxl_distance=1.5, photo_target_savings="not applicable")
        self.assertEqual(job["status"], "review")
        self.assertEqual(job["photo_jxl_distance"], 1.5)
        self.assertEqual(self.encoder.call_args.kwargs, {"preview": True, "distance": 1.5, "effort": 7, "pixels": False})
        self.assertEqual(job["_output_mime"], "image/jxl")
        self.assertEqual(job["_upload_name"], "holiday.jxl")
        self.assertTrue(self.preview.exists())

    def test_lossy_automatic_replacement_skips_preview_and_uses_jxl_mime(self):
        self.process(photo_jxl_distance=2, confirm=False)
        self.assertEqual(self.encoder.call_args.kwargs, {"preview": False, "distance": 2, "effort": 7, "pixels": False})
        self.assertEqual(self.replace.call_args.kwargs["mime"], "image/jxl")

    def test_effort_reaches_encoder_job_and_log(self):
        with patch("backend.jobs.update_job", wraps=update_job) as update:
            job = self.process(photo_jxl_effort=9)
        self.assertEqual(job["status"], "review")
        self.assertEqual(job["photo_jxl_effort"], 9)
        self.assertEqual(self.encoder.call_args.kwargs, {"preview": True, "distance": 0, "effort": 9, "pixels": False})
        logs = [call.kwargs.get("log") for call in update.call_args_list]
        self.assertIn("Compressing photo to JPEG XL (lossless JPEG reconstruction, effort 9)", logs)

    def test_keep_original_retains_jxl_and_preview_until_discarded(self):
        job = self.process(replace=False, confirm=False)
        self.assertEqual(job["status"], "encoded")
        self.replace.assert_not_called()
        self.assertTrue(self.output.exists())
        self.assertTrue(self.preview.exists())
        with patch("backend.routes.persist_if_terminal"):
            response = self.client.post(f"/api/discard/{self.asset_id}")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.preview.exists())

    def test_clearing_history_removes_preview_but_keeps_saved_output(self):
        self.process(replace=False)
        with patch("backend.routes.db_delete_jobs"):
            response = self.client.post("/api/clear")
        self.assertIn(self.asset_id, response.json["removed"])
        self.assertTrue(self.output.exists())
        self.assertFalse(self.preview.exists())

    def test_missing_either_tool_skips_before_download(self):
        for missing in ("cjxl", "djxl"):
            with self.subTest(missing=missing), patch(
                "backend.jobs.shutil.which", side_effect=lambda name: None if name == missing else "/tool"
            ):
                job = self.process()
                self.assertEqual(job["status"], "skipped")
                self.assertIn("libjxl-tools", job["log"])
        self.download.assert_not_called()

    def test_formats_without_a_safe_decoder_are_skipped(self):
        for name in ("photo.heic", "photo.avif", "photo.gif"):
            with self.subTest(name=name):
                job = self.process(name=name, compress_raw=True)
                self.assertEqual((job["status"], job["skip_reason"]), ("skipped", "no decoder"))
        self.download.assert_not_called()
        self.encoder.assert_not_called()

    def test_encode_failure_removes_partial_output_and_keeps_original(self):
        def fail(*args, **kwargs):
            self.output.write_bytes(b"partial")
            self.preview.write_bytes(b"partial preview")
            return False, "invalid JPEG"
        self.encoder.side_effect = fail
        job = self.process()
        self.assertEqual(job["status"], "error")
        self.assertIn("invalid JPEG", job["log"])
        self.assertFalse(self.output.exists())
        self.assertFalse(self.preview.exists())
        self.replace.assert_not_called()

    def test_cancellation_after_encode_prevents_replacement(self):
        def cancel(*args, **kwargs):
            result = self.encode(*args, **kwargs)
            _jobs[self.asset_id]["_cancel"] = True
            return result
        self.encoder.side_effect = cancel
        self.assertEqual(self.process(confirm=False)["status"], "cancelled")
        self.assertFalse(self.output.exists())
        self.replace.assert_not_called()

    def test_larger_outputs_are_skipped_even_with_zero_minimum(self):
        def larger(*args, **kwargs):
            self.output.write_bytes(b"x" * 2000)
            return True, ""
        self.encoder.side_effect = larger
        self.assertEqual(self.process(min_savings=0)["status"], "skipped")
        self.assertFalse(self.output.exists())
        self.replace.assert_not_called()

    def test_minimum_savings_applies_to_lossless_output(self):
        self.assertEqual(self.process(min_savings=90)["status"], "skipped")
        self.assertFalse(self.preview.exists())
        self.replace.assert_not_called()

    def test_minimum_savings_applies_to_lossy_output(self):
        self.assertEqual(self.process(photo_jxl_distance=1, min_savings=90)["status"], "skipped")
        self.assertFalse(self.output.exists())
        self.assertFalse(self.preview.exists())
        self.replace.assert_not_called()

    def test_jpeg_remains_the_default_and_uses_existing_encoder(self):
        def jpeg(src, out, *args):
            Path(out).write_bytes(b"jpeg" * 100)
            return True, "test q2", 50
        self.params.pop("photo_format")
        with patch("backend.jobs.compress_image_to_target", side_effect=jpeg):
            job = self.process()
        self.assertEqual(job["status"], "review")
        self.assertEqual(job["new_codec"], "JPEG")
        self.assertEqual(job["_output_mime"], "image/jpeg")
        self.assertEqual(job["_upload_name"], "holiday.JPEG")
        self.encoder.assert_not_called()

    def test_invalid_format_is_rejected_by_enqueue(self):
        for value in ("png", None, ["jxl"]):
            with self.subTest(value=value):
                response = self.client.post("/api/enqueue", json={"photo_format": value})
                self.assertEqual(response.status_code, 400)
        self.assertNotIn(self.asset_id, _queue_order)

    def test_invalid_distance_is_rejected_before_enqueue(self):
        for value in (-1, 25.1, None, True, "1", [], {}, float("nan"), float("inf")):
            with self.subTest(value=value):
                response = self.client.post("/api/enqueue", json={
                    "ids": [self.asset_id], "photo_format": "jxl", "photo_jxl_distance": value,
                })
                self.assertEqual(response.status_code, 400)
                self.assertIn("distance", response.json["error"])
        self.assertNotIn(self.asset_id, _queue_order)
        self.assertNotIn(self.asset_id, _jobs)

    def test_invalid_max_megapixels_and_chroma_are_rejected(self):
        for setting in ({"photo_max_mp": -1}, {"photo_max_mp": "5"}, {"photo_max_mp": True},
                        {"photo_max_mp": float("nan")}, {"photo_max_mp": float("inf")},
                        {"photo_jpeg_chroma": "422"}, {"photo_jpeg_chroma": None}):
            with self.subTest(setting=setting):
                response = self.client.post("/api/enqueue", json={
                    "ids": [self.asset_id], "media": "image", **setting})
                self.assertEqual(response.status_code, 400)
        self.assertNotIn(self.asset_id, _jobs)

    def test_enqueue_keeps_max_megapixels_and_chroma(self):
        for setting, expected in (({}, (None, "source")),
                                  ({"photo_max_mp": 0}, (None, "source")),
                                  ({"photo_max_mp": 12.5, "photo_jpeg_chroma": "444"},
                                   (12.5, "444"))):
            with (
                self.subTest(setting=setting),
                patch("backend.routes.schedule_job"),
                patch("backend.routes.broadcast_queue_update"),
            ):
                _jobs.pop(self.asset_id, None)
                response = self.client.post("/api/enqueue", json={
                    "ids": [self.asset_id], "media": "image", **setting})
                self.assertEqual(response.status_code, 200)
                job = _jobs[self.asset_id]
                self.assertEqual((job["photo_max_mp"], job["photo_jpeg_chroma"]), expected)

    def test_invalid_effort_is_rejected_before_enqueue(self):
        for value in (0, 10, -1, 7.5, 7.0, None, True, "7", [], {}, float("nan"), float("inf")):
            with self.subTest(value=value):
                response = self.client.post("/api/enqueue", json={
                    "ids": [self.asset_id], "photo_format": "jxl", "photo_jxl_effort": value,
                })
                self.assertEqual(response.status_code, 400)
                self.assertIn("effort", response.json["error"])
        self.assertNotIn(self.asset_id, _queue_order)
        self.assertNotIn(self.asset_id, _jobs)

    def test_enqueue_preserves_effort_and_defaults_to_seven(self):
        for setting in ({}, {"photo_jxl_effort": 1}, {"photo_jxl_effort": 7},
                        {"photo_jxl_effort": 9}):
            with (
                self.subTest(setting=setting),
                patch("backend.routes.schedule_job"),
                patch("backend.routes.broadcast_queue_update"),
            ):
                _jobs.pop(self.asset_id, None)
                response = self.client.post("/api/enqueue", json={
                    "ids": [self.asset_id], "photo_format": "jxl", "media": "image", **setting,
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(_jobs[self.asset_id]["photo_jxl_effort"],
                                 setting.get("photo_jxl_effort", 7))

    def test_enqueue_preserves_distance_and_defaults_to_lossless(self):
        for setting in ({}, {"photo_jxl_distance": 0}, {"photo_jxl_distance": 0.5},
                        {"photo_jxl_distance": 25}):
            with (
                self.subTest(setting=setting),
                patch("backend.routes.schedule_job"),
                patch("backend.routes.broadcast_queue_update"),
            ):
                _jobs.pop(self.asset_id, None)
                response = self.client.post("/api/enqueue", json={
                    "ids": [self.asset_id], "photo_format": "jxl", "media": "image", **setting,
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json["added"], [self.asset_id])
                self.assertEqual(_jobs[self.asset_id]["photo_jxl_distance"],
                                 setting.get("photo_jxl_distance", 0))


class JpegXlCommandTest(unittest.TestCase):
    def test_effort_defaults_to_seven_and_leaves_the_mode_to_the_distance(self):
        self.assertEqual(
            build_cjxl_cmd("in.jpg", "out.jxl"),
            ["cjxl", "in.jpg", "out.jxl", "--lossless_jpeg=1", "--distance=0", "--effort=7"])
        self.assertEqual(
            build_cjxl_cmd("in.jpg", "out.jxl", 2, distance=1.5, effort=9),
            ["cjxl", "in.jpg", "out.jxl", "--lossless_jpeg=0", "--distance=1.5", "--effort=9",
             "--num_threads=2"])

    def test_slow_encodes_have_no_time_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / "original.jpg", Path(tmp) / "encoded.jxl"
            src.write_bytes(b"\xff\xd8")

            def run(cmd, asset_id, timeout):
                Path(cmd[2]).write_bytes(b"output")
                return 0, ""

            with patch("backend.jobs.run_killable", side_effect=run) as runner:
                ok, error = _encode_jxl_image(str(src), str(out), "slow-encode", effort=9)
            self.assertTrue(ok, error)
            limits = {call.args[0][0]: call.kwargs["timeout"] for call in runner.call_args_list}
            self.assertEqual(limits, {"cjxl": None, "djxl": 300})
            self.assertIn("--effort=9", runner.call_args_list[0].args[0])

    def test_reports_a_killed_encoder_but_keeps_a_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "original.jpg"
            src.write_bytes(b"\xff\xd8")
            for output, expected in (
                    ("JPEG XL encoder\nEncoding [VarDCT, effort: 9]", "cjxl was killed, possibly because memory ran out"),
                    ("Encoding\nTimeout", "Timeout")):
                with (self.subTest(expected=expected),
                      patch("backend.jobs.run_killable", return_value=(-9, output))):
                    self.assertEqual(_encode_jxl_image(str(src), str(Path(tmp) / "out.jxl"), "killed"),
                                     (False, expected))


@unittest.skipUnless(all(shutil.which(tool) for tool in ("cjxl", "djxl", "ffmpeg")),
                     "requires cjxl, djxl and ffmpeg")
class JpegXlToolTest(unittest.TestCase):
    def test_api_to_real_encoder_and_review_with_lossless_and_lossy_distance(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            directory = Path(tmp)
            src = directory / "original.jpg"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc=size=256x128", "-frames:v", "1", "-q:v", "2", str(src)],
                           check=True, capture_output=True)
            original = src.read_bytes()
            asset_id = "12345678-1234-1234-1234-123456789abc"
            stack.callback(lambda: _jobs.pop(asset_id, None))
            stack.callback(lambda: _queue_order.remove(asset_id)
                           if asset_id in _queue_order else None)
            stack.enter_context(patch("backend.jobs.WORK_DIR", tmp))
            stack.enter_context(patch("backend.routes.schedule_job"))
            stack.enter_context(patch("backend.jobs.append_csv_log"))

            def download(env, requested_id, path, **kwargs):
                self.assertEqual(requested_id, asset_id)
                Path(path).write_bytes(original)
                return True, ""

            stack.enter_context(patch("backend.jobs.download_original", side_effect=download))
            app = Flask(__name__)
            app.register_blueprint(bp)
            client = app.test_client()
            for distance in (0, 1.5, 25):
                with self.subTest(distance=distance):
                    _jobs.pop(asset_id, None)
                    response = client.post("/api/enqueue", json={
                        "ids": [asset_id], "names": {asset_id: "photo.jpg"}, "media": "image",
                        "photo_format": "jxl", "photo_jxl_distance": distance,
                        "min_savings": 0, "threads": 1, "backup_dir": str(directory / "backup"),
                    })
                    self.assertEqual(response.json["added"], [asset_id])
                    process_image_job({}, asset_id, dict(_jobs[asset_id]))
                    job = client.get("/api/jobs").json["jobs"][asset_id]
                    self.assertEqual(job["status"], "review", job["log"])
                    self.assertEqual(job["photo_jxl_distance"], distance)
                    self.assertEqual(job["new_codec"], "JPEG XL")
                    self.assertLess(job["new_size"], job["old_size"])
                    self.assertEqual(Path(_jobs[asset_id]["_backup_path"]).read_bytes(), original)
                    preview = client.get(f"/api/preview/{asset_id}")
                    self.assertEqual(preview.mimetype, "image/png")
                    self.assertEqual(preview.data[:8], b"\x89PNG\r\n\x1a\n")
                    preview.close()

    def test_real_lossless_round_trip_including_metadata_and_oriented_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / "original.jpg", Path(tmp) / "encoded.jxl"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc=size=64x32", "-frames:v", "1", str(src)],
                           check=True, capture_output=True)
            # A valid TIFF/Exif orientation tag and an XMP APP1 segment.
            exif = b"Exif\0\0II" + struct.pack("<HIHHHIHHI", 42, 8, 1, 274, 3, 1, 6, 0, 0)
            xmp = b"http://ns.adobe.com/xap/1.0/\0<x:xmpmeta xmlns:x='adobe:ns:meta/'/>"
            segments = b"".join(b"\xff\xe1" + struct.pack(">H", len(p) + 2) + p for p in (exif, xmp))
            original = src.read_bytes()
            src.write_bytes(original[:2] + segments + original[2:])
            restored = Path(tmp) / "restored.jpg"
            for effort in (1, 9, 7):
                with self.subTest(effort=effort):
                    ok, error = _encode_jxl_image(
                        str(src), str(out), "tool-round-trip", threads=1, effort=effort)
                    self.assertTrue(ok, error)
                    subprocess.run(["djxl", str(out), str(restored)], check=True, capture_output=True)
                    self.assertEqual(src.read_bytes(), restored.read_bytes())
            png = Path(image_preview_path(str(out))).read_bytes()
            self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(struct.unpack(">II", png[16:24]), (32, 64))

    def test_corrupt_jpeg_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / "invalid.jpg", Path(tmp) / "encoded.jxl"
            src.write_bytes(b"not an image")
            ok, _ = _encode_jxl_image(str(src), str(out), "corrupt-jpeg")
            self.assertFalse(ok)
            self.assertFalse(Path(image_preview_path(str(out))).exists())

    def test_real_lossy_encoding_changes_pixels_and_honors_distance(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "original.jpg"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc=size=64x32", "-frames:v", "1", str(src)],
                           check=True, capture_output=True)
            exif = b"Exif\0\0II" + struct.pack("<HIHHHIHHI", 42, 8, 1, 274, 3, 1, 6, 0, 0)
            original = src.read_bytes()
            src.write_bytes(original[:2] + b"\xff\xe1" + struct.pack(">H", len(exif) + 2)
                            + exif + original[2:])

            def pixels(path):
                return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path),
                                       "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                                      check=True, capture_output=True).stdout

            original_pixels = pixels(src)
            results = []
            for distance in (1, 5):
                out = Path(tmp) / f"encoded-{distance}.jxl"
                ok, error = _encode_jxl_image(str(src), str(out), "tool-lossy",
                                              threads=1, distance=distance)
                self.assertTrue(ok, error)
                preview = Path(image_preview_path(str(out)))
                self.assertEqual(struct.unpack(">II", preview.read_bytes()[16:24]), (32, 64))
                results.append(pixels(preview))
                self.assertEqual(len(results[-1]), len(original_pixels))
                self.assertNotEqual(results[-1], original_pixels)
            self.assertNotEqual(*results)

    def test_mislabeled_png_is_not_lossily_transcoded(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / "mislabeled.jpg", Path(tmp) / "encoded.jxl"
            src.write_bytes((Path(__file__).parent / "static" / "logo.png").read_bytes())
            ok, error = _encode_jxl_image(str(src), str(out), "mislabeled-jpeg")
            self.assertFalse(ok)
            self.assertIn("JPEG file contents", error)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
