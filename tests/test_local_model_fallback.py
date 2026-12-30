"""Regression test for cloud-only runs with no local model loaded (2026-12-25)."""
from __future__ import annotations

import unittest
from unittest import mock

import gr_tabs.tts_tab as tt


class LazyLocalModelTests(unittest.TestCase):
    def test_loads_model_on_demand_when_none(self):
        with mock.patch.object(tt, "synth") as synth, \
                mock.patch.object(tt.AppConfig, "load_user_settings",
                                  return_value=tt.AppConfig()):
            synth.ver = None
            synth.load.return_value = (6, "Model loaded successfully!")
            self.assertTrue(tt._ensure_local_model())
            synth.load.assert_called_once_with(6)
            synth.load.reset_mock()
            # Already loaded: no second load.
            synth.ver = 6
            self.assertTrue(tt._ensure_local_model())
            synth.load.assert_not_called()

    def test_safe_synth_returns_none_when_model_cannot_load(self):
        with mock.patch.object(tt, "_ensure_local_model", return_value=False):
            self.assertEqual(tt._safe_synth_static("тест", "0", 1.0, 10, False), (None, None))


if __name__ == "__main__":
    unittest.main()
