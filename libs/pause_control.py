"""Global pause / resume for LECTA's long-running pipelines.

LECTA runs long work in two different places:

* the Gradio process — ``tts()`` / ``batch_tts_all_projects()`` / parsing;
* the detached background worker (``worker.py``) — a *separate* process.

Both must be pausable, and a pause must survive the machine going to sleep and
waking up again (threads simply stay blocked on an event; nothing is lost).
A tiny JSON file (``fb2tts/tmp/pause_state.json``) is therefore the source of
truth for "is the pipeline paused", so a button in the GUI can pause the
background worker and vice versa.  An in-process ``threading.Event`` keeps the
local checkpoints free of disk I/O while nothing is paused.

Usage inside a long loop::

    while work:
        if not pause_control.checkpoint(lambda: stop_flag):
            break                      # stop requested
        do_one_unit()

``begin_work()`` / ``end_work()`` bracket a unit of heavy work (a synthesis
chunk, an export).  "Pause + sleep the PC" waits until a checkpoint has
actually blocked *and* no heavy unit is running, so Windows never suspends in
the middle of a GPU/ffmpeg job.

Public API: ``request_pause``, ``request_resume``, ``is_paused``,
``checkpoint``, ``wait_while_paused``, ``begin_work``, ``end_work``,
``wait_until_quiescent``, ``paused_since``, ``long_pause_recent``,
``status_text``, ``reset``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

APP_ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = APP_ROOT / "tmp" / "pause_state.json"

#: How often a blocked checkpoint looks at the resume event.
CHECKPOLL_SEC = 0.15
#: How often the state file is re-read (cross-process flag).
FILE_POLL_SEC = 0.25
#: A pause longer than this is assumed to have included an OS sleep, after
#: which the CUDA context may be unusable — synthesis gets an extra retry.
LONG_PAUSE_SEC = 120.0
#: How long a resumed-flag stays "recent" for the extra CUDA retry.
LONG_PAUSE_MEMORY_SEC = 15 * 60.0

_lock = threading.RLock()
_cond = threading.Condition(_lock)
_resume_evt = threading.Event()
_resume_evt.set()

_paused_local = False
_pause_seq = 0
_ack_seq = 0
_pause_started_at = 0.0
_last_resume_duration = 0.0
_last_resume_at = 0.0
_inflight = 0
_file_cache = {"mtime": None, "paused": False, "stamp": 0.0, "checked_at": 0.0}


# ─────────────────────────── state file (cross-process) ───────────────────────


def _write_state(paused: bool, reason: str = "user") -> None:
    """Publish the pause flag atomically so other processes see it instantly."""
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "paused": bool(paused),
            "reason": reason,
            "at": time.time(),
            "pid": os.getpid(),
        }
        tmp = STATE_FILE.with_name(f"{STATE_FILE.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
        _file_cache["mtime"] = STATE_FILE.stat().st_mtime_ns
        _file_cache["paused"] = bool(paused)
        _file_cache["stamp"] = payload["at"]
        _file_cache["checked_at"] = time.monotonic()
    except OSError as exc:  # a read-only tmp/ must never break a run
        logger.warning("pause state could not be written: %s", exc)


def _read_state() -> bool:
    """Paused flag as written by *any* process, cached by mtime."""
    now = time.monotonic()
    if now - _file_cache["checked_at"] < FILE_POLL_SEC:
        return _file_cache["paused"]
    _file_cache["checked_at"] = now
    try:
        stat = STATE_FILE.stat()
    except OSError:
        _file_cache["mtime"] = None
        _file_cache["paused"] = False
        _file_cache["stamp"] = 0.0
        return False
    if stat.st_mtime_ns == _file_cache["mtime"]:
        return _file_cache["paused"]
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        paused = bool(data.get("paused"))
        stamp = float(data.get("at") or 0.0)
    except (OSError, ValueError, TypeError):
        paused = _file_cache["paused"]
        stamp = _file_cache["stamp"]
    _file_cache["mtime"] = stat.st_mtime_ns
    _file_cache["paused"] = paused
    _file_cache["stamp"] = stamp
    return paused


# ─────────────────────────────── pause / resume ───────────────────────────────


def request_pause(reason: str = "user") -> None:
    """Pause every LECTA pipeline (this process and the background worker)."""
    global _paused_local, _pause_seq, _pause_started_at
    with _lock:
        if _paused_local:
            return
        _paused_local = True
        _pause_seq += 1
        _pause_started_at = time.time()
        _resume_evt.clear()
    _write_state(True, reason)
    logger.info("[PAUSE] Pause requested (%s)", reason)


def request_resume() -> None:
    """Let a paused pipeline continue from the exact point where it stopped."""
    global _paused_local, _last_resume_duration, _last_resume_at, _pause_started_at
    with _lock:
        paused = _paused_local or _read_state()
        if paused and _pause_started_at:
            _last_resume_duration = time.time() - _pause_started_at
            _last_resume_at = time.time()
        _paused_local = False
        _pause_started_at = 0.0
        _resume_evt.set()
        _cond.notify_all()
    _write_state(False, "user")
    if paused:
        logger.info("[PAUSE] Resumed (was paused %.1fs)", _last_resume_duration)


def is_paused() -> bool:
    """True while the pipeline is paused (locally or by another process)."""
    global _paused_local
    if _paused_local:
        if _read_state():
            return True
        # The file may say "running" only because another process pressed
        # Resume after we paused; a stale/absent file must not cancel a pause.
        if _file_cache["mtime"] is not None and _file_cache["stamp"] >= _pause_started_at:
            with _lock:
                _paused_local = False
                _resume_evt.set()
                _cond.notify_all()
            return False
        return True
    return _read_state()


def paused_since() -> float:
    """Unix timestamp of the current pause, or 0.0 when running."""
    if not _paused_local:
        return 0.0
    return _pause_started_at


def long_pause_recent(seconds: float = LONG_PAUSE_SEC) -> bool:
    """True if the last pause was long enough to have included an OS sleep."""
    with _lock:
        if _last_resume_duration < seconds or not _last_resume_at:
            return False
        return (time.time() - _last_resume_at) < LONG_PAUSE_MEMORY_SEC


def status_text() -> str:
    """Short human-readable state for logs and status panels."""
    if not is_paused():
        return "▶ running"
    since = _pause_started_at
    if not since:
        return "⏸ paused"
    return "⏸ paused %s" % _format_elapsed(time.time() - since)


def _format_elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


# ───────────────────────────────── checkpoints ────────────────────────────────


def _note_pause_ack() -> None:
    """Record that a running pipeline actually reached a pause checkpoint."""
    global _ack_seq
    with _cond:
        _ack_seq = max(_ack_seq, _pause_seq)
        _cond.notify_all()


def reached_checkpoint() -> bool:
    """True once a running pipeline has actually blocked on the current pause."""
    with _lock:
        return _pause_seq > 0 and _ack_seq >= _pause_seq


def checkpoint(should_stop=None, *, poll: float = CHECKPOLL_SEC) -> bool:
    """Block while paused; return False when the caller should stop.

    ``should_stop`` is an optional zero-argument callable (LECTA uses
    ``lambda: stop_text_to_sp``) that is honoured both before and during the
    wait, so Stop always wins over Pause.
    """
    if should_stop is not None and should_stop():
        return False
    if not is_paused():
        return True
    _note_pause_ack()
    while is_paused():
        if should_stop is not None and should_stop():
            return False
        _resume_evt.wait(poll)
    logger.debug("[PAUSE] pipeline resumed")
    return True


def wait_while_paused(should_stop=None, *, poll: float = CHECKPOLL_SEC) -> bool:
    """Alias of :func:`checkpoint` — reads better at call sites."""
    return checkpoint(should_stop, poll=poll)


# ───────────────────────── heavy-work accounting (sleep) ──────────────────────


def begin_work() -> None:
    """Mark the start of a heavy unit (synthesis chunk, export)."""
    global _inflight
    with _cond:
        _inflight += 1


def end_work() -> None:
    """Mark the end of a heavy unit."""
    global _inflight
    with _cond:
        _inflight = max(0, _inflight - 1)
        _cond.notify_all()


def inflight() -> int:
    with _lock:
        return _inflight


def wait_until_quiescent(timeout: float = 900.0, ack_grace: float = 90.0) -> bool:
    """Wait until a checkpoint blocked and no heavy unit is running.

    Used before suspending Windows: the point of pausing first is to make sure
    the GPU and ffmpeg are idle when the machine goes to sleep.

    Returns True when it is safe to sleep (also when the pipeline has already
    finished: nothing is running and no checkpoint will ever acknowledge).
    """
    started = time.monotonic()
    deadline = started + max(1.0, timeout)
    ack_deadline = started + max(0.0, ack_grace)
    with _cond:
        target = _pause_seq
        while True:
            now = time.monotonic()
            idle = _inflight == 0
            acked = _ack_seq >= target
            if idle and (acked or now >= ack_deadline):
                return True
            if now >= deadline:
                return idle
            _cond.wait(0.25)


# ──────────────────────────────────── reset ───────────────────────────────────


def reset(*, remove_file: bool = True) -> None:
    """Forget every pause (called when a new run starts)."""
    global _paused_local, _pause_seq, _ack_seq, _pause_started_at
    global _last_resume_duration, _last_resume_at, _inflight
    with _cond:
        _paused_local = False
        _pause_seq = 0
        _ack_seq = 0
        _pause_started_at = 0.0
        _last_resume_duration = 0.0
        _last_resume_at = 0.0
        _inflight = 0
        _resume_evt.set()
        _cond.notify_all()
    _file_cache.update({"mtime": None, "paused": False, "stamp": 0.0, "checked_at": 0.0})
    if remove_file:
        try:
            STATE_FILE.unlink(missing_ok=True)
        except OSError:
            pass
