"""Regression tests for the 2026-11-24 hang ("stopped at 94%, GPU idle").

Root cause: ``_run_async_safely`` enforced its timeout only on the
"already inside an event loop" branch.  The branch used by plain worker
threads called ``asyncio.run`` with **no** timeout, so a stalled Edge TTS
websocket hung the synthesis worker forever (process alive, GPU idle,
nothing logged).  Now every branch wraps the coroutine in
``asyncio.wait_for``.
"""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

import libs.multilingual_router as router


class EdgeTimeoutTests(unittest.TestCase):
    def test_no_loop_branch_still_times_out(self):
        """A coroutine that never finishes must raise after ~0.3 s, not hang."""

        async def never_completes():
            await asyncio.Event().wait()  # forever

        with mock.patch.object(router, "_edge_executor", None):
            with self.assertRaises((asyncio.TimeoutError, TimeoutError)):
                router._run_async_safely(never_completes, timeout=0.3)

    def test_happy_path_still_returns_result(self):
        async def quick():
            return "audio"

        self.assertEqual(router._run_async_safely(quick, timeout=2.0), "audio")

    def test_slow_but_fitting_coroutine_succeeds(self):
        async def slowish():
            await asyncio.sleep(0.1)
            return "ok"

        self.assertEqual(router._run_async_safely(slowish, timeout=2.0), "ok")

    def test_get_edge_audio_treats_timeout_as_retryable_failure(self):
        """A stalled websocket must surface as RuntimeError, never hang."""

        async def never_completes():
            await asyncio.Event().wait()

        with mock.patch.object(router, "_run_async_safely",
                               side_effect=lambda coro, timeout: asyncio.run(
                                   asyncio.wait_for(coro(), timeout=0.2))), \
                mock.patch.object(router, "_clean_edge_text", return_value="текст"), \
                mock.patch.object(router, "_load_from_disk_cache", return_value=None), \
                mock.patch.object(router.time, "sleep"):
            with self.assertRaises(RuntimeError):
                router.get_edge_audio("текст", voice="ru-RU-DmitryNeural",
                                      target_sr=24000, max_retries=1)


if __name__ == "__main__":
    unittest.main()
