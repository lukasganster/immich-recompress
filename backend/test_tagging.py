"""Tagging replaced assets: request validation, call order and failure handling."""

import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask

from backend import jobs, routes
from backend.immich_api import MAX_TAG_NAME, clean_tag_name
from backend.jobs import do_recompress_motion, do_replace, new_job
from backend.state import _jobs, _queue_order, _tagging

ENV = {"url": "https://immich.test", "api_key": "owner", "api_keys": ["owner"]}
ASSET = "30000000-0000-4000-8000-000000000001"
TAG, TRAVEL = "tag-recompressed", "tag-travel"


class TagNameTest(unittest.TestCase):
    def test_names_match_what_immich_stores(self):
        for raw, expected in ((" Recompressed ", "Recompressed"), ("Media / Small", "Media/Small"),
                              ("/Media//Small/", "Media/Small"), ("x" * MAX_TAG_NAME, "x" * MAX_TAG_NAME)):
            with self.subTest(raw=raw):
                self.assertEqual(clean_tag_name(raw), expected)

    def test_unusable_names_are_rejected(self):
        for raw in (None, 5, "", "  ", " / ", "x" * (MAX_TAG_NAME + 1), "a\nb"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                clean_tag_name(raw)


class EnqueueTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(routes.bp)
        self.client = app.test_client()
        for target in (_jobs, _queue_order):
            before = target.copy()
            target.clear()
            self.addCleanup(lambda t=target, b=before: (
                t.clear(), t.update(b) if isinstance(t, dict) else t.extend(b)))
        for name in ("get_env", "schedule_job", "schedule_confirmation", "broadcast_queue_update"):
            mock = patch.object(routes, name, return_value=ENV)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)

    def enqueue(self, **body):
        _jobs.clear()
        return self.client.post("/api/enqueue", json={"ids": [ASSET], **body})

    def confirm(self, target, **params):
        with patch.object(routes, target) as replace:
            _jobs[ASSET] = {**new_job(ASSET, {"tag_name": "Recompressed", **params}), "status": "review"}
            self.assertEqual(self.client.post(f"/api/confirm/{ASSET}").status_code, 200)
            self.schedule_confirmation.call_args.args[1]()
        return replace.call_args

    def test_requests_without_the_setting_do_not_tag(self):
        for body in ({}, {"tag_replaced": False, "tag_name": "Recompressed"},
                     {"tag_replaced": False, "tag_name": ""}):
            with self.subTest(body=body):
                self.assertEqual(self.enqueue(**body).status_code, 200)
                self.assertEqual(_jobs[ASSET]["tag_name"], "")

    def test_enabled_setting_travels_with_the_job(self):
        self.assertEqual(self.enqueue(tag_replaced=True, tag_name=" Recompressed ").status_code, 200)
        self.assertEqual(_jobs[ASSET]["tag_name"], "Recompressed")

    def test_invalid_settings_queue_nothing(self):
        for body in ({"tag_replaced": True}, {"tag_replaced": True, "tag_name": " "},
                     {"tag_replaced": True, "tag_name": "x" * 101}, {"tag_replaced": "yes", "tag_name": "a"}):
            with self.subTest(body=body):
                result = self.enqueue(**body)
                self.assertEqual(result.status_code, 400)
                self.assertTrue(result.get_json()["error"])
                self.assertFalse(_jobs)

    def test_confirmation_passes_the_tag_on(self):
        for media in ("video", "image"):
            with self.subTest(media=media):
                self.assertEqual(self.confirm("do_replace", media=media).kwargs.get("tag_name"), "Recompressed")

    def test_confirmed_live_photo_is_not_tagged(self):
        call = self.confirm("do_recompress_motion", media="motionphoto", motion_action="recompress")
        self.assertNotIn("Recompressed", str(call))


class FakeImmich:
    """Enough of Immich's asset and tag API, including the metadata read that
    follows a tag change on a clock the tests control."""

    def __init__(self):
        self.now = 0.0
        self.pending = []  # (time, change) applied once the clock gets there
        self.calls = []
        self.scan_version = {}  # browse scan version when a call came in
        self.fail = set()
        self.extraction = (3.0, 6.0)  # updates of the asset after a tag change
        self.upload_read = 2.0  # until Immich has read a new file
        self.pending_at_restore = None
        self.keeps_tags = True
        self.assets = {"original": self.asset([TRAVEL])}

    @staticmethod
    def asset(tags):
        return {"updatedAt": "t0", "tags": [{"id": tag} for tag in tags],
                "fileCreatedAt": "2025-02-03T18:37:35.000Z", "exifInfo": {}}

    def tags(self, asset_id):
        return [tag["id"] for tag in self.assets[asset_id]["tags"]]

    def sleep(self, seconds):
        self.now += seconds

    def touch(self, asset_id, **changes):
        self.assets[asset_id].update(changes, updatedAt=f"t{self.now}-{len(self.pending)}")

    def read_metadata(self, asset_id):
        """Queue what Immich does after a tag change."""
        changes = {} if self.keeps_tags else {"tags": []}
        self.pending += [(self.now + after, lambda: self.touch(asset_id, **changes)) for after in self.extraction]

    def settle(self):
        due = [item for item in self.pending if item[0] <= self.now]
        self.pending = [item for item in self.pending if item[0] > self.now]
        for _, change in due:
            change()

    def request(self, method):
        def handle(url, json=None, **kwargs):
            self.settle()
            path = url.split("/api/", 1)[1]
            if method == "get":
                return Mock(status_code=200, json=lambda: self.assets.get(path.split("/")[1], {}))
            name = {("put", "tags"): "upsert", ("post", "assets"): "upload", ("put", "assets/copy"): "copy",
                    ("put", "tags/assets"): "tag", ("delete", "assets"): "trash"}.get((method, path))
            name = name or "restore"
            self.calls.append((name, json))
            self.scan_version[name] = _tagging.version
            if name == "restore":
                self.pending_at_restore = len(self.pending)
            if name in self.fail:
                return Mock(status_code=403, json=lambda: {"message": "Forbidden"})
            body = {}
            if name == "upsert":
                body = [{"id": TAG, "name": json["tags"][0], "value": json["tags"][0]}]
            elif name == "upload":
                self.assets["new"] = self.asset([])
                self.pending.append((self.now + self.upload_read, lambda: self.touch(
                    "new", exifInfo={"modifyDate": "2025-02-03T18:37:35.000Z"})))
                body = {"id": "new", "status": "created"}
            elif name == "tag":
                for asset_id in json["assetIds"]:
                    self.assets[asset_id]["tags"] += [{"id": tag} for tag in json["tagIds"]]
                    self.read_metadata(asset_id)
            return Mock(status_code=200, json=lambda: body)
        return handle

    def names(self):
        return [name for name, _ in self.calls]


class TaggedReplacementTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.output = directory / "encoded.mp4"
        self.output.write_bytes(b"encoded")
        self.immich = FakeImmich()
        for method in ("get", "put", "post", "patch", "delete"):
            self.stack.enter_context(patch(f"backend.immich_api.requests.{method}",
                                           side_effect=self.immich.request(method)))
        clock = self.stack.enter_context(patch("backend.jobs.time"))
        clock.sleep.side_effect = self.immich.sleep
        clock.monotonic.side_effect = lambda: self.immich.now
        for name in ("append_csv_log", "db_save_job", "broadcast"):
            self.stack.enter_context(patch(f"backend.jobs.{name}"))
        self.stack.enter_context(patch.dict(_jobs, {"original": new_job("original", {})}))
        self.version = _tagging.version

    def replace(self, tag_name="Recompressed"):
        return do_replace(ENV, "original", "clip.mp4", str(self.output), 100, 50, 50, "h264", tag_name=tag_name)

    def test_tag_is_resolved_before_the_upload_and_added_with_the_copied_tags(self):
        self.assertTrue(self.replace())
        self.assertEqual(self.immich.names(), ["upsert", "upload", "copy", "tag", "restore", "trash"])
        self.assertEqual(self.immich.calls[0][1], {"tags": ["Recompressed"]})
        self.assertEqual(self.immich.calls[3][1], {"assetIds": ["new"], "tagIds": [TRAVEL, TAG]})

    def test_filtered_scans_are_dropped_after_tagging_and_after_the_trash(self):
        self.assertTrue(self.replace())
        self.assertGreater(self.immich.scan_version["restore"], self.version)
        self.assertGreater(_tagging.version, self.immich.scan_version["trash"])

    def test_original_with_tags_needs_no_wait(self):
        self.assertTrue(self.replace())
        self.assertEqual(self.immich.now, 0)

    def test_tag_on_an_untagged_original_is_written_before_date_and_location(self):
        # Two sidecar writes at the same time can lose the metadata. The second case
        # needs the full five quiet seconds, the third the longer ones of a slow server.
        self.immich.assets["original"]["tags"] = []
        for read, extraction in ((2.0, (3.0, 6.0)), (2.0, (0.5, 5.5)), (20.0, (12.0, 35.5))):
            with self.subTest(read=read, extraction=extraction):
                self.output.write_bytes(b"encoded")
                self.immich.calls, self.immich.upload_read, self.immich.extraction = [], read, extraction
                self.immich.pending_at_restore = None
                self.assertTrue(self.replace())
                self.assertEqual(self.immich.names(), ["upsert", "upload", "copy", "tag", "restore", "trash"])
                self.assertEqual(self.immich.pending_at_restore, 0)
                self.assertEqual(self.immich.tags("new"), [TAG])

    def test_untagged_original_is_kept_when_the_tag_does_not_arrive(self):
        self.immich.assets["original"]["tags"] = []
        for change, log in (({"upload_read": 999.0}, "did not read the new asset in time"),
                            ({"extraction": (999.0, 999.0)}, "did not finish tagging in time"),
                            ({"keeps_tags": False}, "did not keep the tag"), ({"fail": {"tag"}}, "Could not tag")):
            with self.subTest(log=log):
                self.immich.__init__()
                self.immich.assets["original"]["tags"] = []
                vars(self.immich).update(change)
                self.output.write_bytes(b"encoded")
                self.assertFalse(self.replace())
                self.assertNotIn("trash", self.immich.names())
                self.assertNotIn("restore", self.immich.names())
                self.assertIn(log, _jobs["original"]["log"])
                self.assertIn("original kept", _jobs["original"]["log"])

    def test_tag_travels_when_a_tagged_asset_is_recompressed_again(self):
        self.immich.assets["original"]["tags"].append({"id": TAG})
        for tag_name in ("Recompressed", ""):
            with self.subTest(tag_name=tag_name):
                self.output.write_bytes(b"encoded")
                self.assertTrue(self.replace(tag_name))
                self.assertEqual(self.immich.tags("new"), [TRAVEL, TAG])

    def test_without_the_setting_no_tag_is_created(self):
        self.assertTrue(self.replace(""))
        self.assertNotIn("upsert", self.immich.names())
        self.assertEqual(self.immich.tags("new"), [TRAVEL])
        self.assertEqual(_tagging.version, self.version)

    def test_unavailable_tag_uploads_nothing(self):
        self.immich.fail = {"upsert"}
        self.assertFalse(self.replace())
        self.assertEqual(self.immich.names(), ["upsert"])
        self.assertIn('"Recompressed"', _jobs["original"]["log"])

    def test_failed_tagging_keeps_the_original(self):
        self.immich.fail = {"tag"}
        self.assertFalse(self.replace())
        self.assertNotIn("trash", self.immich.names())
        self.assertIn("original kept", _jobs["original"]["log"])

    def test_live_photo_recompression_sends_no_tag_request(self):
        self.immich.assets.update(still={**self.immich.asset([TRAVEL]), "livePhotoVideoId": "clip"},
                                  clip=self.immich.asset([]))
        self.assertTrue(do_recompress_motion(ENV, "still", "clip", str(self.output), "clip.mov", 100, 50, 50))
        self.assertIn("trash", self.immich.names())
        self.assertFalse({"upsert", "tag"} & set(self.immich.names()))


class WorkerTest(unittest.TestCase):
    """The tag name on its way from the job to the replacement, without review."""

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        for name, value in (("WORK_DIR", self.directory), ("BACKUP_DIR", self.directory)):
            self.stack.enter_context(patch.object(jobs, name, value))
        for name, kwargs in (
            ("get_env", {"return_value": ENV}),
            ("env_for_asset_verified", {"return_value": ENV}),
            ("has_free_space", {"return_value": (True, 0)}),
            ("ffprobe_info", {"return_value": ("h264", 6.0)}),
            ("download_original", {"side_effect": self.download}),
            ("run_handbrake", {"side_effect": self.encode_video}),
            ("compress_image_to_target", {"side_effect": self.encode_photo}),
            ("fetch_asset", {"side_effect": lambda env, asset_id: {
                "still": {"livePhotoVideoId": "clip"},
                "clip": {"originalFileName": "clip.mov", "exifInfo": {"fileSizeInByte": 1000}}}[asset_id]}),
            ("append_csv_log", {}), ("db_save_job", {}), ("broadcast", {}),
        ):
            self.stack.enter_context(patch.object(jobs, name, **kwargs))
        self.replace = self.stack.enter_context(patch.object(jobs, "do_replace"))
        self.recompress = self.stack.enter_context(patch.object(jobs, "do_recompress_motion"))
        self.stack.enter_context(patch.dict(_jobs))

    @staticmethod
    def download(env, asset_id, path, **kwargs):
        Path(path).write_bytes(b"\xff\xd8\xff" + b"x" * 997)
        return True, ""

    @staticmethod
    def encode_video(cmd, asset_id, duration):
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"x" * 100)
        return True

    @staticmethod
    def encode_photo(src, out, *args):
        Path(out).write_bytes(b"x" * 100)
        return True, 80, 90

    def process(self, asset_id, media, name, **params):
        _jobs[asset_id] = new_job(asset_id, {
            "media": media, "name": name, "motion_action": "recompress", "skip_codecs": "", "confirm": False,
            "tag_name": "Recompressed", **params})
        jobs.process_job(asset_id)

    def test_video_worker_passes_the_tag_on(self):
        self.process("video", "video", "holiday.mp4")
        self.assertEqual(self.replace.call_args.kwargs.get("tag_name"), "Recompressed")

    def test_photo_worker_passes_the_tag_on(self):
        self.process("photo", "image", "holiday.jpg")
        self.assertEqual(self.replace.call_args.kwargs, {"mime": "image/jpeg", "tag_name": "Recompressed"})

    def test_live_photo_worker_does_not_tag(self):
        self.process("still", "motionphoto", "holiday.jpg")
        self.recompress.assert_called_once()
        self.assertNotIn("Recompressed", str(self.recompress.call_args))
        self.replace.assert_not_called()


if __name__ == "__main__":
    unittest.main()
