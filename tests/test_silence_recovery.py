"""Regression tests for the real production failure of 2026-11-23.

Log:

    Failed at chunk 8 of 705 in ...xml: RuntimeError: Local TTS returned silent
    audio for RU-LOCAL: 'экстремистская.'

Root cause (reproduced with the real F5-TTS model on CPU): ``smart_split`` cut
the 151-character unit into 109 + 15 characters, and the 15-character tail
alone decodes to near-silence (peak 0.005–0.013 versus 0.37–0.48 for normal
fragments).  One unvoiceable fragment aborted a 705-chunk book.

The contract these tests lock in:

* a tiny tail is merged into its neighbour, so the engine gets enough context;
* a silent draw is redrawn (F5 is stochastic), then voiced by Edge TTS;
* if no engine can voice it, the fragment is skipped **and reported** and the
  run continues;
* only a whole streak of unvoiceable fragments (dead CUDA context / broken
  model) aborts the run, with an actionable message;
* digital silence is never cached (it used to poison every later run).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

import libs.multilingual_router as router


def _tone(seconds=0.4, freq=220, sample_rate=24000, amp=0.3):
    t = np.arange(int(sample_rate * seconds), dtype=np.float32) / sample_rate
    return sample_rate, (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _silence(seconds=1.5, sample_rate=24000):
    return sample_rate, np.zeros(int(sample_rate * seconds), dtype=np.float32)


#: The exact sentence from the failing XML (one RU unit + five EN terms).
FAILING_TEXT = (
    "В книге упоминаются социальные сети , Instagram и/или , Facebook продукты компании , "
    "Meta Platforms Inc.  деятельность которой по реализации соответствующих продуктов "
    "на территории Российской Федерации запрещена как экстремистская."
)


class ShortFragmentSplitTests(unittest.TestCase):
    def test_tiny_tail_is_merged_into_the_previous_chunk(self):
        unit = (
            "деятельность которой по реализации соответствующих продуктов на территории "
            "Российской Федерации запрещена как экстремистская."
        )
        chunks = router.smart_split(unit, max_chars=110)
        self.assertNotIn("экстремистская.", chunks)
        self.assertTrue(any("экстремистская." in c for c in chunks))
        self.assertEqual(len(chunks), 1, chunks)

    def test_no_chunk_shorter_than_the_safe_minimum_when_splitting(self):
        long_text = " ".join(["Первое короткое предложение номер один."] * 6 + ["Итог."])
        chunks = router.smart_split(long_text, max_chars=110)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks[:-1]:
            self.assertGreaterEqual(len(chunk), router.MIN_SAFE_CHUNK_CHARS, chunks)

    def test_single_short_phrase_is_kept_as_is(self):
        self.assertEqual(router.smart_split("Да.", 110), ["Да."])

    def test_merging_does_not_exceed_the_doubled_limit(self):
        merged = router.merge_short_tail(["x" * 100, "y" * 20], max_chars=110)
        self.assertEqual(len(merged), 1)
        split = router.merge_short_tail(["x" * 300, "y" * 20], max_chars=110)
        self.assertEqual(len(split), 2)


class SilenceRecoveryTests(unittest.TestCase):
    def setUp(self):
        router.reset_skipped_fragments()
        self.addCleanup(router.reset_skipped_fragments)
        self.addCleanup(setattr, router, "EDGE_FALLBACK_FOR_SILENCE",
                        router.EDGE_FALLBACK_FOR_SILENCE)

    def test_silent_draw_is_redrawn_and_the_word_survives(self):
        calls = {"n": 0}

        def flaky(text, disable_norm=False):
            calls["n"] += 1
            return _silence() if calls["n"] == 1 else _tone()

        sr, audio = router.process_multilingual_text(
            "экстремистская.", flaky,
            use_edge_en=False, use_edge_he=False, use_edge_ru=False, dict_mode=False,
        )
        self.assertGreater(len(audio), 0)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(router.skipped_fragments(), [])

    def test_stubborn_fragment_is_voiced_by_edge_instead_of_being_lost(self):
        router.EDGE_FALLBACK_FOR_SILENCE = True
        with mock.patch.object(router, "get_edge_audio", return_value=_tone()[1]) as edge:
            sr, audio = router.process_multilingual_text(
                "экстремистская.", lambda *a, **k: _silence(),
                use_edge_en=False, use_edge_he=False, use_edge_ru=False, dict_mode=False,
            )
        self.assertTrue(edge.called)
        self.assertGreater(len(audio), 0)
        self.assertEqual(router.skipped_fragments(), [])

    def test_unvoiceable_fragment_is_skipped_and_the_rest_is_kept(self):
        router.EDGE_FALLBACK_FOR_SILENCE = False

        def per_text(text, disable_norm=False):
            return _silence() if "экстремистская" in text else _tone()

        sr, audio = router.process_multilingual_text(
            "Упоминание запрещено как экстремистская. Это второе предложение.",
            per_text,
            use_edge_en=False, use_edge_he=False, use_edge_ru=False, dict_mode=False,
        )
        self.assertGreater(len(audio), 0, "the book must continue without that fragment")
        skipped = router.skipped_fragments()
        self.assertEqual(len(skipped), 1)
        self.assertIn("экстремистская", skipped[0])

    def test_engine_dead_streak_aborts_with_an_actionable_message(self):
        router.EDGE_FALLBACK_FOR_SILENCE = False
        with self.assertRaisesRegex(RuntimeError, "stopped producing audio"):
            router.process_multilingual_text(
                "Первое предложение. Второе предложение. Третье предложение.",
                lambda *a, **k: _silence(),
                use_edge_en=False, use_edge_he=False, use_edge_ru=False, dict_mode=False,
            )

    def test_silent_neighbours_do_not_break_the_gap_policy(self):
        router.EDGE_FALLBACK_FOR_SILENCE = False

        def per_text(text, disable_norm=False):
            return _silence() if "второе" in text.lower() else _tone()

        sr, audio = router.process_multilingual_text(
            "Первое предложение. Второе предложение. Третье предложение.",
            per_text,
            use_edge_en=False, use_edge_he=False, use_edge_ru=False, dict_mode=False,
        )
        self.assertGreater(len(audio), 0)


class SynthesisCacheTests(unittest.TestCase):
    """Digital silence must never enter the segment cache."""

    def setUp(self):
        import gr_tabs.tts_tab as tt  # imported here: heavy module
        import libs.segment_cache as segment_cache
        self.tt = tt
        self.tmp = tempfile.TemporaryDirectory(prefix="lecta_silence_cache_")
        self.addCleanup(self.tmp.cleanup)
        cache_patch = mock.patch.object(segment_cache, "CACHE_DIR", Path(self.tmp.name))
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        self.cache_patch = mock.patch.object(tt, "_local_segment_cache", {})
        self.cache_patch.start()
        self.addCleanup(self.cache_patch.stop)
        self.addCleanup(setattr, tt, "_LOCAL_CACHE_MAX", tt._LOCAL_CACHE_MAX)

    def test_silence_is_not_cached(self):
        results = [_silence(), _tone()]
        calls = {"n": 0}

        def fake_synth(*args, **kwargs):
            result = results[min(calls["n"], len(results) - 1)]
            calls["n"] += 1
            return result

        fake = mock.Mock(ver=5)
        fake.synth_audio.side_effect = fake_synth
        with mock.patch.object(self.tt, "synth", fake), \
                mock.patch.object(self.tt, "get_device", return_value="cpu"), \
                mock.patch.object(self.tt.txt_parser, "garbage", side_effect=lambda t: t), \
                mock.patch.object(self.tt.pause_control, "long_pause_recent", return_value=False):
            sr, audio = self.tt._safe_synth_static("экстремистская.", "0", 1.0, 10, False)

        self.assertEqual(calls["n"], 2, "a silent draw must be redrawn")
        self.assertGreater(self.tt._audio_peak_level(audio), 0.004)
        # The good take is cached, so a repeat costs nothing.
        self.assertEqual(len(self.tt._local_segment_cache), 1)


class ProductionSentenceTests(unittest.TestCase):
    """The exact sentence from the failed run must never reach the engine as an ogryzok."""

    def setUp(self):
        router.reset_skipped_fragments()
        self.addCleanup(router.reset_skipped_fragments)

    def test_the_failing_tail_is_never_sent_to_the_engine_alone(self):
        calls: list[str] = []

        def spy(text, disable_norm=False):
            calls.append(text)
            return _tone(0.3)

        router.process_multilingual_text(
            FAILING_TEXT, spy,
            use_edge_en=False, use_edge_he=False, use_edge_ru=False, dict_mode=False,
        )
        sent = [c.strip() for c in calls]
        self.assertNotIn("экстремистская.", sent, sent)
        self.assertTrue(any("экстремистская." in c for c in sent), sent)

    def test_the_whole_sentence_is_voiced_with_no_skips(self):
        """Short RU fragments at the language boundary now get the Edge safety net."""
        def add(*args, **kwargs):
            self.addCleanup(setattr, router, "EDGE_FALLBACK_FOR_SILENCE",
                            router.EDGE_FALLBACK_FOR_SILENCE)
            router.EDGE_FALLBACK_FOR_SILENCE = True

        add()

        def context_hungry(text, disable_norm=False):
            # Measured F5 behaviour: fragments under ~24 characters decode to silence.
            return _silence() if len(text.strip()) < 24 else _tone(0.3)

        with mock.patch.object(router, "get_edge_audio", return_value=_tone(0.2)[1]):
            sr, audio = router.process_multilingual_text(
                FAILING_TEXT, context_hungry,
                use_edge_en=False, use_edge_he=False, use_edge_ru=False, dict_mode=False,
            )
        self.assertEqual(router.skipped_fragments(), [])
        self.assertGreater(len(audio) / sr, 1.0)


if __name__ == "__main__":
    unittest.main()
