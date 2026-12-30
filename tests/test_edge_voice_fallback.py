"""Regression tests for the 2026-12-25 batch failure ("files not generating").

Edge TTS `ru-RU-DmitryNeural` deterministically answers "No audio was
received" for some Russian phrases while `ru-RU-SvetlanaNeural` reads them
fine.  Retrying the same voice 4 times and then aborting the entire file
produced 0-byte projects in batch TTS.
"""
from __future__ import annotations

import unittest
from unittest import mock

import numpy as np

import libs.multilingual_router as router


class EdgeVoiceFallbackTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(router._EDGE_BAD_VOICE_TEXTS.clear)
        router._EDGE_BAD_VOICE_TEXTS.clear()
        self.addCleanup(router.reset_skipped_fragments)
        router.reset_skipped_fragments()

    def test_russian_voice_chain_contains_svetlana(self):
        chain = router._edge_voice_chain("ru-RU-DmitryNeural")
        self.assertEqual(chain, ("ru-RU-DmitryNeural", "ru-RU-SvetlanaNeural"))

    def test_unknown_voice_chain_is_single_voice(self):
        self.assertEqual(router._edge_voice_chain("xx-XX-CustomNeural"),
                         ("xx-XX-CustomNeural",))

    def test_get_edge_audio_switches_voice_on_no_audio(self):
        good = np.full(2400, 0.2, dtype=np.float32)

        def fake_single(clean_text, voice, target_sr, max_retries, _depth=0):
            if voice == "ru-RU-DmitryNeural":
                raise RuntimeError("No audio was received. Please verify that your parameters are correct.")
            return good

        with mock.patch.object(router, "_get_edge_audio_single_voice", side_effect=fake_single):
            audio = router.get_edge_audio("Подчинённых не было.", voice="ru-RU-DmitryNeural")

        self.assertIs(audio, good)

    def test_bad_voice_text_is_remembered_within_run(self):
        with mock.patch.object(router, "_segment_cache", {}), \
                mock.patch.object(router, "_load_from_disk_cache", return_value=None), \
                mock.patch.object(router, "_edge_reserve_slot"), \
                mock.patch.object(router, "_run_async_safely",
                                  side_effect=RuntimeError("No audio was received")):
            with self.assertRaises(RuntimeError):
                router._get_edge_audio_single_voice(
                    "Подчинённых", "ru-RU-DmitryNeural", 24000, 1,
                )
            self.assertIn(("ru-RU-DmitryNeural", "Подчинённых"),
                          router._EDGE_BAD_VOICE_TEXTS)
            # Second call fails immediately without another websocket attempt.
            with mock.patch.object(router, "_edge_reserve_slot") as reserve:
                with self.assertRaises(RuntimeError):
                    router._get_edge_audio_single_voice(
                        "Подчинённых", "ru-RU-DmitryNeural", 24000, 4,
                    )
                reserve.assert_not_called()

    def test_cloud_failure_skips_one_unit_without_aborting_file(self):
        speech = np.full(2400, 0.2, dtype=np.float32)

        def fake_edge(text, voice, target_sr):
            if "Подчинённых" in text:
                raise RuntimeError("Edge TTS failed for voice ru-RU-DmitryNeural: No audio was received")
            return speech

        with mock.patch.object(router, "EDGE_LOCAL_FALLBACK", False), \
                mock.patch.object(router, "get_edge_audio", side_effect=fake_edge):
            sr, audio = router.process_multilingual_text(
                "У нас есть новый сервер. Подчинённых не было.",
                lambda *args, **kwargs: (24000, None),
                use_edge_en=False, use_edge_he=False, use_edge_ru=True,
                dict_mode=False,
            )

        self.assertEqual(sr, 24000)
        self.assertGreater(len(audio), 0)
        self.assertTrue(any("Подчинённых" in s for s in router.skipped_fragments()))


if __name__ == "__main__":
    unittest.main()
