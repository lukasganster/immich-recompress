"""Regression tests for encode watchdog activity refresh and AMF CPU fallback."""

import io
import time
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from backend import jobs
from backend.state import _jobs

ASSET = "50000000-0000-4000-8000-000000000099"


class _StreamWithPauses:
    """Character-by-character stdout mock that simulates real encode output timing."""

    def __init__(self, chunks):
        self._items = list(chunks)
        self._buf = io.StringIO("")
        self.killed = False
        self.finished = False

    def read(self, n=1):
        if self.killed:
            return ""
        ch = self._buf.read(n)
        if ch:
            return ch
        while self._items:
            item = self._items.pop(0)
            if isinstance(item, (int, float)):
                time.sleep(item)
                if self.killed:
                    return ""
                continue
            self._buf = io.StringIO(item)
            ch = self._buf.read(n)
            if ch:
                return ch
        self.finished = True
        return ""


class _FakePopen:
    def __init__(self, chunks, returncode=0):
        self.stdout = _StreamWithPauses(chunks)
        self.returncode = returncode
        self.kill_calls = 0

    def poll(self):
        # Live like a real Popen: None until the stream is exhausted or killed.
        if self.stdout.killed or self.stdout.finished:
            return self.returncode
        return None

    def wait(self):
        return self.returncode

    def kill(self):
        self.kill_calls += 1
        self.returncode = -9
        self.stdout.killed = True


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(_jobs, {ASSET: {"id": ASSET, "status": "encoding"}}))
        self.stack.enter_context(patch.object(jobs, "emit_job_update"))
        self.stack.enter_context(patch.object(jobs, "WATCHDOG_POLL_S", 0.02))
        self.stack.enter_context(patch.object(jobs, "INACTIVITY_TIMEOUT_S", 0.12))
        self.stack.enter_context(patch.object(jobs, "is_cancelled", lambda asset_id: False))

    def test_active_encode_survives_past_inactivity_threshold(self):
        # Total runtime (~0.24s) exceeds INACTIVITY_TIMEOUT_S (0.12s),
        # but a chunk arrives every 0.04s, so the watchdog must not kill it.
        chunks = [
            "frame=  30 fps=30.0 time=00:00:01.00\r", 0.04,
            "frame=  60 fps=30.0 time=00:00:02.00\r", 0.04,
            "frame=  90 fps=30.0 time=00:00:03.00\r", 0.04,
            "frame= 120 fps=30.0 time=00:00:04.00\r", 0.04,
            "frame= 150 fps=30.0 time=00:00:05.00\n",
        ]
        proc = _FakePopen(chunks, returncode=0)
        with patch.object(jobs.subprocess, "Popen", return_value=proc):
            ok = jobs.run_handbrake(["HandBrakeCLI", "-i", "in.mp4", "-o", "out.mp4"], ASSET, 5.0)

        self.assertTrue(ok)
        self.assertEqual(proc.kill_calls, 0)
        # run_handbrake caps progress at 99.9
        self.assertAlmostEqual(_jobs[ASSET]["progress"], 99.9)

    def test_stalled_encode_is_killed_after_threshold(self):
        # Process emits one line and then stalls for 0.35s (> INACTIVITY_TIMEOUT_S).
        chunks = ["Encoding: task 1 of 1, 0.00 %\r", 0.35]
        proc = _FakePopen(chunks, returncode=0)
        with patch.object(jobs.subprocess, "Popen", return_value=proc):
            ok = jobs.run_handbrake(["HandBrakeCLI", "-i", "in.mp4", "-o", "out.mp4"], ASSET, 10.0)

        self.assertFalse(ok)
        self.assertGreaterEqual(proc.kill_calls, 1)

    def test_amf_failure_retries_once_on_cpu_unless_cancelled(self):
        calls = []

        def fake_popen(cmd, **kwargs):
            calls.append(list(cmd))
            rc = 1 if len(calls) == 1 else 0
            return _FakePopen(["frame=10 time=00:00:01.00\n"], returncode=rc)

        amf_cmd = [
            "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "info",
            "-i", "in.mp4", "-map_metadata", "0", "-c:v", "hevc_amf", "out.mp4",
        ]
        with patch.object(jobs.subprocess, "Popen", side_effect=fake_popen):
            ok = jobs.run_handbrake(amf_cmd, ASSET, 1.0)

        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)
        self.assertIn("libx265", calls[1])

        # Cancelled jobs must not trigger a CPU retry
        calls.clear()
        with patch.object(jobs.subprocess, "Popen", side_effect=fake_popen), \
                patch.object(jobs, "is_cancelled", lambda asset_id: True):
            ok_cancelled = jobs.run_handbrake(amf_cmd, ASSET, 1.0)

        self.assertFalse(ok_cancelled)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
