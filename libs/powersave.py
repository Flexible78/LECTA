"""Put the PC to sleep from LECTA.

Used by the "Pause + sleep the PC" button: the GUI pauses the pipeline, waits
until the GPU/ffmpeg work is really idle, and only then asks the OS to suspend.
After waking the user presses "▶ Resume" and the run continues from the exact
fragment where it stopped.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys

logger = logging.getLogger(__name__)

__all__ = ["suspend_now", "sleep_supported"]


def _suspend_windows() -> tuple[bool, str]:
    """Ask Windows to enter S3/sleep (not hibernate) via powrprof."""
    try:
        import ctypes
        from ctypes import wintypes

        powrprof = ctypes.WinDLL("powrprof.dll")
        powrprof.SetSuspendState.argtypes = [wintypes.BOOLEAN, wintypes.BOOLEAN, wintypes.BOOLEAN]
        powrprof.SetSuspendState.restype = wintypes.BOOLEAN
        hibernate, force, disable_wake_events = 0, 1, 0
        if powrprof.SetSuspendState(hibernate, force, disable_wake_events):
            return True, "Windows sleep requested — press Resume after waking up."
        return False, (
            "Windows refused the sleep request. A driver or another app may block sleep; "
            "the pipeline stays paused, so you can sleep the PC manually."
        )
    except Exception as exc:  # pragma: no cover - depends on the host
        logger.warning("SetSuspendState failed: %s", exc)
    try:  # last resort: the classic rundll32 entry point
        subprocess.run(
            ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
            check=False,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return True, "Windows sleep requested (rundll32 fallback) — press Resume after waking up."
    except Exception as exc:  # pragma: no cover - depends on the host
        return False, f"Sleep failed: {exc}"


def _suspend_posix() -> tuple[bool, str]:
    if sys.platform == "darwin":
        cmd = ["pmset", "sleepnow"]
    else:
        cmd = ["systemctl", "suspend"]
    try:
        proc = subprocess.run(cmd, check=False, timeout=30, capture_output=True, text=True)
        if proc.returncode == 0:
            return True, "Sleep requested — press Resume after waking up."
        return False, f"Sleep failed (exit {proc.returncode}): {(proc.stderr or '').strip()[:200]}"
    except Exception as exc:  # pragma: no cover - depends on the host
        return False, f"Sleep failed: {exc}"


def sleep_supported() -> bool:
    """True when this platform has a known way to suspend the machine."""
    return os.name == "nt" or sys.platform in ("darwin", "linux")


def suspend_now() -> tuple[bool, str]:
    """Suspend the machine. Returns (ok, human readable message)."""
    if os.name == "nt":
        return _suspend_windows()
    if sys.platform in ("darwin", "linux"):
        return _suspend_posix()
    return False, f"Sleep is not supported on {sys.platform}"
