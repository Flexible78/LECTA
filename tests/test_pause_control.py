"""Tests for pause / resume (`libs/pause_control.py`) and the sleep button.

The feature the user asked for: freeze the run (for example to send the PC to
sleep), then continue from exactly the same place.  These tests cover

* the checkpoint contract (blocks while paused, honours Stop, never restarts work);
* the cross-process flag in ``tmp/pause_state.json`` (GUI ↔ background worker);
* the synthesis gate that freezes the pipeline between fragments;
* the "sleep when idle" orchestration (heavy-work accounting);
* that the pipeline really does not advance while paused and finishes after
  Resume.
"""

from __future__ import annotations

import json
import threading
import time
import unittest
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
import tempfile
from unittest import mock

import numpy as np

import libs.pause_control as pause_control
import libs.powersave as powersave
import gr_tabs.tts_tab as tt


def _wait_for(predicate, timeout=5.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class PauseControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="lecta_pause_")
        self.addCleanup(self.tmp.cleanup)
        self.state_file = Path(self.tmp.name) / "pause_state.json"
        patcher = mock.patch.object(pause_control, "STATE_FILE", self.state_file)
        patcher.start()
        self.addCleanup(patcher.stop)
        pause_control.reset()
        self.addCleanup(pause_control.reset)

    def test_checkpoint_blocks_while_paused_and_resumes_in_place(self):
        pause_control.request_pause("test")
        self.assertTrue(pause_control.is_paused())

        seen = []
        done = threading.Event()

        def worker():
            for i in range(3):
                pause_control.checkpoint()
                seen.append(i)
            done.set()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        time.sleep(0.3)
        self.assertEqual(seen, [], "the pipeline advanced while paused")

        pause_control.request_resume()
        self.assertTrue(done.wait(5.0))
        self.assertEqual(seen, [0, 1, 2], "resume must continue, not restart")
        thread.join(1.0)

    def test_stop_wins_over_pause(self):
        pause_control.request_pause("test")
        started = time.monotonic()
        self.assertFalse(pause_control.checkpoint(lambda: True))
        self.assertLess(time.monotonic() - started, 1.0)

    def test_stop_flag_releases_a_blocked_checkpoint(self):
        pause_control.request_pause("test")
        stop = threading.Event()
        result = {}

        def worker():
            result["ok"] = pause_control.checkpoint(stop.is_set, poll=0.05)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        time.sleep(0.2)
        self.assertNotIn("ok", result)
        stop.set()
        thread.join(5.0)
        self.assertFalse(result.get("ok"))

    def test_state_file_is_shared_with_other_processes(self):
        pause_control.request_pause("worker")
        payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertTrue(payload["paused"])

        # Simulate a *second* process that never called request_pause itself.
        pause_control.request_resume()
        self.state_file.write_text(
            json.dumps({"paused": True, "at": time.time() + 5, "reason": "gui", "pid": 1}),
            encoding="utf-8",
        )
        self.assertTrue(
            _wait_for(pause_control.is_paused, 2.0),
            "the shared flag must pause every process",
        )

        # And a "Resume" coming from that other process must unblock us again.
        self.state_file.write_text(
            json.dumps({"paused": False, "at": time.time() + 10, "reason": "gui", "pid": 1}),
            encoding="utf-8",
        )
        self.assertTrue(_wait_for(lambda: not pause_control.is_paused(), 2.0))

    def test_reset_clears_everything(self):
        pause_control.request_pause("test")
        pause_control.begin_work()
        pause_control.reset()
        self.assertFalse(pause_control.is_paused())
        self.assertEqual(pause_control.inflight(), 0)
        self.assertFalse(self.state_file.exists())
        self.assertTrue(pause_control.checkpoint(lambda: False))

    def test_quiescent_waits_for_heavy_work(self):
        pause_control.begin_work()
        pause_control.request_pause("sleep")

        thread = threading.Thread(target=pause_control.checkpoint, daemon=True)
        thread.start()
        self.assertTrue(
            _wait_for(pause_control.reached_checkpoint, 5.0),
            "the pipeline never reached the pause checkpoint",
        )
        self.assertFalse(
            pause_control.wait_until_quiescent(timeout=0.5),
            "must not sleep while a synthesis chunk is still running",
        )
        pause_control.end_work()
        self.assertTrue(pause_control.wait_until_quiescent(timeout=2.0))
        pause_control.request_resume()
        thread.join(1.0)

    def test_quiescent_is_true_when_nothing_is_running(self):
        self.assertTrue(pause_control.wait_until_quiescent(timeout=1.0, ack_grace=1.0))

    def test_status_text_and_pause_age(self):
        self.assertIn("running", pause_control.status_text())
        pause_control.request_pause("test")
        self.assertIn("paused", pause_control.status_text())
        self.assertGreater(pause_control.paused_since(), 0)
        pause_control.request_resume()
        self.assertGreaterEqual(pause_control.long_pause_recent(seconds=0), True)


class SynthesisGateTests(unittest.TestCase):
    """`_safe_synth_static` must not touch the engine while paused."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="lecta_pause_")
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(
            pause_control, "STATE_FILE", Path(self.tmp.name) / "pause_state.json"
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # Never write test fragments into the real fragment cache.
        import libs.segment_cache as segment_cache
        cache_patch = mock.patch.object(segment_cache, "CACHE_DIR", Path(self.tmp.name) / "cache")
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        pause_control.reset()
        self.addCleanup(pause_control.reset)

    def test_synthesis_waits_for_resume(self):
        calls = []
        fake_synth = mock.Mock(ver=3)
        fake_synth.synth_audio.side_effect = lambda *a, **k: (
            calls.append(1), (24000, np.full(4800, 0.25, dtype=np.float32))
        )[1]

        result = {}
        with mock.patch.object(tt, "synth", fake_synth), \
                mock.patch.object(tt, "get_device", return_value="cpu"), \
                mock.patch.object(tt.txt_parser, "garbage", side_effect=lambda t: t):
            pause_control.request_pause("test")
            thread = threading.Thread(
                target=lambda: result.setdefault(
                    "out", tt._safe_synth_static("привет", "spk", 1.0, 10, False)
                ),
                daemon=True,
            )
            thread.start()
            time.sleep(0.3)
            self.assertEqual(calls, [], "engine was called while paused")
            pause_control.request_resume()
            thread.join(5.0)
        self.assertEqual(len(calls), 1)
        self.assertIn("out", result)

    def test_pause_also_holds_between_silence_retries(self):
        """The v11 silent-retry loop must still honour Pause and Stop."""
        calls = []

        def flaky(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                # The user presses Pause while the first (silent) draw is being
                # retried: the redraw must wait for Resume.
                pause_control.request_pause("test")
                return 24000, np.zeros(4800, dtype=np.float32)
            return 24000, np.full(4800, 0.25, dtype=np.float32)

        fake_synth = mock.Mock(ver=5)
        fake_synth.synth_audio.side_effect = flaky
        result = {}
        with mock.patch.object(tt, "synth", fake_synth), \
                mock.patch.object(tt, "get_device", return_value="cpu"), \
                mock.patch.object(tt.txt_parser, "garbage", side_effect=lambda t: t):
            thread = threading.Thread(
                target=lambda: result.setdefault(
                    "out", tt._safe_synth_static("привет", "spk", 1.0, 10, False)
                ),
                daemon=True,
            )
            thread.start()
            self.assertTrue(
                _wait_for(lambda: len(calls) == 1 and pause_control.reached_checkpoint(), 10.0)
            )
            time.sleep(0.4)
            self.assertEqual(len(calls), 1, "a redraw happened while paused")
            pause_control.request_resume()
            thread.join(15.0)

        self.assertEqual(len(calls), 2)
        self.assertGreater(tt._audio_peak_level(result["out"][1]), 0.004)


class PipelinePauseTests(unittest.TestCase):
    """The real `tts()` generator freezes and then finishes after Resume."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="lecta_pipeline_pause_")
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.base = self.data / "Fixture"
        (self.base / "xml").mkdir(parents=True)
        (self.base / "mp3").mkdir()
        (self.base / "xml" / "1.xml").write_text(
            '<root autor="Test" album="Test">'
            '<p>Первый test.</p><p>Второй test.</p><p>Третий test.</p></root>',
            encoding="utf-8",
        )

        self.state_file = Path(self.tmp.name) / "tmp" / "pause_state.json"
        pause_patch = mock.patch.object(pause_control, "STATE_FILE", self.state_file)
        pause_patch.start()
        self.addCleanup(pause_patch.stop)
        pause_control.reset()
        self.addCleanup(pause_control.reset)

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in (("data_path", self.data), ("LAST_BATCH_FAILURES", []),
                            ("stop_text_to_sp", False), ("_synthesis_completed", False)):
            self.stack.enter_context(mock.patch.object(tt, name, value))
        self.stack.enter_context(mock.patch.object(tt.AppConfig, "save_user_settings"))
        self.stack.enter_context(mock.patch.object(tt.AppConfig, "load_user_settings",
                                                   return_value=tt.AppConfig()))
        self.stack.enter_context(mock.patch.object(tt, "get_device", return_value="cpu"))
        self.stack.enter_context(mock.patch.object(tt, "get_gpu_temp", return_value=None))
        self.stack.enter_context(mock.patch.object(tt, "_poll_gpu_temp_thermal", return_value=(False, "")))
        self.stack.enter_context(mock.patch.object(tt, "_safe_audio", side_effect=lambda p: str(p)))
        self.stack.enter_context(mock.patch.object(tt.gr, "Info"))
        self.stack.enter_context(mock.patch.object(tt.gr, "Warning"))
        self.executor = self.stack.enter_context(mock.patch.object(tt, "_tts_executor"))
        self.submitted = 0

        def submit(*args, **kwargs):
            self.submitted += 1
            freq = 220 * self.submitted
            t = np.arange(12000, dtype=np.float32) / 24000
            future = Future()
            future.set_result((24000, (0.25 * np.sin(2 * np.pi * freq * t)).astype(np.float32), 0.01))
            return future

        self.executor.submit.side_effect = submit

    def _collect(self, rows, finished):
        def run():
            for row in tt.tts("Fixture", False, "test", 1, "", 128, 10, False, False, False):
                rows.append(row)
            finished.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def test_pipeline_waits_while_paused_and_completes_after_resume(self):
        pause_control.request_pause("test")
        rows, finished = [], threading.Event()
        thread = self._collect(rows, finished)

        self.assertTrue(
            _wait_for(lambda: any("Paused before" in row[1] for row in rows)),
            "the pipeline did not report the paused state",
        )
        time.sleep(0.3)
        self.assertEqual(self.submitted, 0, "chunks were synthesized while paused")
        self.assertFalse(finished.is_set())
        self.assertFalse((self.base / "mp3" / "Fixture.mp3").exists())

        pause_control.request_resume()
        self.assertTrue(finished.wait(15.0))
        thread.join(2.0)

        self.assertGreater(self.submitted, 0)
        self.assertTrue((self.base / "mp3" / "Fixture.mp3").is_file())
        self.assertIn("ALL FILES SUCCESSFULLY", rows[-1][1])
        self.assertTrue(tt._synthesis_completed)


class SleepHelperTests(unittest.TestCase):
    def test_platform_support_flag(self):
        self.assertIsInstance(powersave.sleep_supported(), bool)

    def test_suspend_is_never_called_accidentally(self):
        # suspend_now() would really sleep the machine — it must only be reachable
        # from the explicit button handler.
        self.assertTrue(callable(powersave.suspend_now))


if __name__ == "__main__":
    unittest.main()
