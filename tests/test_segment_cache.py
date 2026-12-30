"""Tests for the persistent fragment cache (`libs/segment_cache.py`).

The point of the cache: a book is hundreds of fragments and hours of GPU time,
so a crash must cost at most the fragment that was being synthesized, never the
whole book.  The other half of the contract is safety: silence is never stored,
a corrupt entry is thrown away instead of failing the run, and the folder can
never grow without bound.
"""

from __future__ import annotations

import os
import time
import unittest
from pathlib import Path
import tempfile
from unittest import mock

import numpy as np

import libs.segment_cache as segment_cache


def _tone(seconds=0.3, amp=0.4, sample_rate=24000):
    t = np.arange(int(sample_rate * seconds), dtype=np.float32) / sample_rate
    return sample_rate, (amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


class SegmentCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="lecta_chunk_cache_")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        for patcher in (
            mock.patch.object(segment_cache, "CACHE_DIR", self.dir),
            mock.patch.dict(os.environ, {"LECTA_CHUNK_CACHE": "1"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        segment_cache.reset_stats()
        self.addCleanup(segment_cache.reset_stats)

    def test_roundtrip_keeps_audio_and_sample_rate(self):
        sr, audio = _tone(seconds=0.5)
        key = segment_cache.cache_key(5, "привет", "0", 1.0, 10)
        self.assertTrue(segment_cache.save(key, sr, audio))

        restored = segment_cache.load(key)
        self.assertIsNotNone(restored)
        sr2, audio2 = restored
        self.assertEqual(sr2, sr)
        self.assertEqual(audio2.dtype, np.int16)
        self.assertEqual(len(audio2), len(audio))
        self.assertAlmostEqual(float(np.max(np.abs(audio2))) / 32768.0,
                               float(np.max(np.abs(audio))), places=3)

    def test_key_depends_on_model_voice_speed_steps_and_text(self):
        base = segment_cache.cache_key(5, "текст", "0", 1.0, 10)
        variants = {
            segment_cache.cache_key(6, "текст", "0", 1.0, 10),
            segment_cache.cache_key(5, "текст!", "0", 1.0, 10),
            segment_cache.cache_key(5, "текст", "1", 1.0, 10),
            segment_cache.cache_key(5, "текст", "0", 1.1, 10),
            segment_cache.cache_key(5, "текст", "0", 1.0, 12),
        }
        self.assertNotIn(base, variants)
        self.assertEqual(base, segment_cache.cache_key(5, "текст", "0", 1.0, 10))

    def test_silence_is_never_stored(self):
        sr, _tone_audio = _tone()
        key = segment_cache.cache_key(5, "тишина", "0", 1.0, 10)
        self.assertFalse(segment_cache.save(key, sr, np.zeros(24000, dtype=np.float32)))
        self.assertFalse(segment_cache.save(key, sr, np.zeros(24000, dtype=np.int16)))
        self.assertFalse(segment_cache.save(key, sr, None))
        self.assertIsNone(segment_cache.load(key))

    def test_silent_entry_is_dropped_on_read(self):
        sr = 24000
        key = "silent"
        segment_cache.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(segment_cache._path_for(key),
                            audio=np.zeros(100, dtype=np.int16), sr=np.int32(sr))
        self.assertIsNone(segment_cache.load(key))
        self.assertFalse(segment_cache._path_for(key).exists())

    def test_corrupt_entry_is_removed_and_ignored(self):
        key = "broken"
        segment_cache.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        segment_cache._path_for(key).write_bytes(b"not an npz file")
        self.assertIsNone(segment_cache.load(key))
        self.assertFalse(segment_cache._path_for(key).exists())
        self.assertEqual(segment_cache.stats()["corrupt"], 1)

    def test_missing_entry_returns_none(self):
        self.assertIsNone(segment_cache.load("nope"))

    def test_disabled_cache_writes_nothing(self):
        sr, audio = _tone()
        key = segment_cache.cache_key(5, "выкл", "0", 1.0, 10)
        with mock.patch.dict(os.environ, {"LECTA_CHUNK_CACHE": "0"}):
            self.assertFalse(segment_cache.save(key, sr, audio))
            self.assertFalse(segment_cache._path_for(key).exists())
            self.assertIsNone(segment_cache.load(key))

    def test_pruning_keeps_the_folder_under_the_limit(self):
        sr, audio = _tone()
        with mock.patch.dict(os.environ, {"LECTA_CHUNK_CACHE_MAX_GB": "0.00003"}):  # ~32 KB
            for i in range(12):
                key = segment_cache.cache_key(5, f"фрагмент {i}", "0", 1.0, 10)
                segment_cache.save(key, sr, audio)
                time.sleep(0.01)  # distinct mtimes for deterministic pruning
            segment_cache.prune()
        self.assertLessEqual(segment_cache.total_bytes(), 40 * 1024)
        self.assertGreater(segment_cache.stats()["pruned"], 0)

    def test_clear_removes_everything(self):
        sr, audio = _tone()
        for i in range(3):
            segment_cache.save(segment_cache.cache_key(5, f"t{i}", "0", 1.0, 10), sr, audio)
        self.assertEqual(segment_cache.stats()["entries"], 3)
        self.assertEqual(segment_cache.clear(), 3)
        self.assertEqual(segment_cache.stats()["entries"], 0)


class SynthesisUsesDiskCacheTests(unittest.TestCase):
    """`_safe_synth_static` must restore a fragment after a "restart"."""

    def setUp(self):
        import gr_tabs.tts_tab as tt
        self.tt = tt
        self.tmp = tempfile.TemporaryDirectory(prefix="lecta_chunk_cache_tt_")
        self.addCleanup(self.tmp.cleanup)
        for patcher in (
            mock.patch.object(segment_cache, "CACHE_DIR", Path(self.tmp.name)),
            mock.patch.object(tt, "_local_segment_cache", {}),
            mock.patch.dict(os.environ, {"LECTA_CHUNK_CACHE": "1"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        segment_cache.reset_stats()
        self.addCleanup(segment_cache.reset_stats)

    def _run_once(self, synth_calls, preset_synth=None):
        fake = mock.Mock(ver=5)
        fake.synth_audio.side_effect = lambda *a, **k: (
            synth_calls.append(1), preset_synth or _tone()
        )[1]
        with mock.patch.object(self.tt, "synth", fake), \
                mock.patch.object(self.tt, "get_device", return_value="cpu"), \
                mock.patch.object(self.tt.txt_parser, "garbage", side_effect=lambda t: t), \
                mock.patch.object(self.tt.pause_control, "long_pause_recent", return_value=False):
            return self.tt._safe_synth_static("фрагмент книги", "0", 1.0, 10, False)

    def test_second_run_restores_from_disk_without_touching_the_engine(self):
        first_calls = []
        sr, audio = self._run_once(first_calls)
        self.assertEqual(len(first_calls), 1)
        self.assertGreater(len(audio), 0)

        # Simulate an app restart: RAM cache is empty, the folder survives.
        self.tt._local_segment_cache.clear()
        second_calls = []
        sr2, audio2 = self._run_once(second_calls)
        self.assertEqual(second_calls, [], "the engine must not be called again")
        self.assertEqual(len(audio2), len(audio))
        self.assertEqual(sr2, sr)
        self.assertEqual(segment_cache.stats()["hits"], 1)

    def test_silence_is_not_cached_so_the_retry_still_happens_after_restart(self):
        calls = []
        # First run: silence twice -> returns nothing, nothing cached.
        out = self._run_once(calls, preset_synth=(24000, np.zeros(4800, dtype=np.float32)))
        self.assertEqual(out, (None, None))
        self.assertEqual(segment_cache.stats()["entries"], 0)

        self.tt._local_segment_cache.clear()
        calls.clear()
        sr, audio = self._run_once(calls)  # a healthy run now works
        self.assertEqual(len(calls), 1)
        self.assertGreater(len(audio), 0)


if __name__ == "__main__":
    unittest.main()
