"""Persistent per-fragment cache for locally synthesized speech.

Why
---
A book chapter is split into hundreds of fragments, and F5-TTS needs minutes
to hours for a whole book.  Before this module everything lived in RAM only, so
one crash (or a restart after a driver reset) threw away *all* finished audio
and the next run started from fragment 1 again.

Every successfully synthesized fragment is now written to
``fb2tts/data/tts_cache/local/<key>.npz`` (16-bit PCM + sample rate, zlib
compressed) and restored on the next run, so a crash costs one fragment — not
the whole book.  Silent results are never stored, so a poisoned entry cannot
survive a restart.

Guards
------
* ``LECTA_CHUNK_CACHE=0`` disables the cache entirely.
* ``LECTA_CHUNK_CACHE_MAX_GB`` (default 8) caps the folder; the oldest entries
  are pruned automatically, so a very long book cannot fill the disk.
* A corrupt entry is deleted and re-synthesized instead of failing the run.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

APP_ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = APP_ROOT / "data" / "tts_cache" / "local"

#: Peak below which a fragment counts as digital silence and is never cached.
SILENCE_PEAK = 0.004

_lock = threading.Lock()
_save_count = 0
_last_prune = 0.0
_PRUNE_EVERY_SAVES = 25
_PRUNE_MIN_INTERVAL = 60.0
_stats = {"hits": 0, "saves": 0, "pruned": 0, "corrupt": 0}


# ─────────────────────────────── settings ────────────────────────────────────


def enabled() -> bool:
    return os.getenv("LECTA_CHUNK_CACHE", "1").lower() not in ("0", "false", "no", "off")


def max_bytes() -> int:
    try:
        gb = float(os.getenv("LECTA_CHUNK_CACHE_MAX_GB", "8"))
    except ValueError:
        gb = 8.0
    return max(0, int(gb * 1024 ** 3))


# ──────────────────────────────── key / paths ────────────────────────────────


def cache_key(model_ver, text: str, speaker_id, speed, steps) -> str:
    """Stable key: model + exact text + voice + speed + inference steps."""
    raw = f"{model_ver}|{text}|{speaker_id}|{speed}|{steps}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _path_for(key: str) -> Path:
    return CACHE_DIR / f"{key}.npz"


# ───────────────────────────────── storage ───────────────────────────────────


def _to_int16(audio) -> np.ndarray:
    arr = np.asarray(audio)
    if arr.size == 0:
        return arr.astype(np.int16)
    if np.issubdtype(arr.dtype, np.integer):
        if arr.dtype != np.int16:
            arr = arr.astype(np.int32)
        return np.clip(arr, -32768, 32767).astype(np.int16)
    float_arr = np.nan_to_num(arr.astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    if float(np.max(np.abs(float_arr))) > 10.0:
        float_arr = float_arr / 32768.0
    return (np.clip(float_arr, -1.0, 1.0) * 32767.0).astype(np.int16)


def peak_of(audio) -> float:
    """Peak of an engine result on the 0..1 scale (int16 and float both fine)."""
    try:
        arr = np.asarray(audio)
    except Exception:
        return 0.0
    if arr.size == 0:
        return 0.0
    peak = float(np.max(np.abs(arr.astype(np.float32))))
    if np.issubdtype(arr.dtype, np.integer) or peak > 10.0:
        peak /= 32768.0
    return peak


def save(key: str, sample_rate, audio) -> bool:
    """Store one fragment. Returns True when it was written."""
    if not enabled() or not key:
        return False
    if audio is None or getattr(audio, "size", 0) == 0:
        return False
    if peak_of(audio) < SILENCE_PEAK:
        return False  # never persist silence — it would poison later runs
    payload = _to_int16(audio)
    target = _path_for(key)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp.npz")
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(tmp, audio=payload, sr=np.int32(int(sample_rate)))
        os.replace(tmp, target)
    except Exception as exc:  # a cache failure must never break synthesis
        logger.debug("[CHUNK CACHE] save failed: %s", exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    with _lock:
        _stats["saves"] += 1
        count = _stats["saves"]
    if count % _PRUNE_EVERY_SAVES == 0:
        prune()
    return True


def load(key: str):
    """Return ``(sample_rate, int16 audio)`` or ``None``."""
    if not enabled() or not key:
        return None
    path = _path_for(key)
    try:
        if not path.is_file():
            return None
        with np.load(str(path), allow_pickle=False) as data:
            audio = np.asarray(data["audio"])
            sr = int(np.asarray(data["sr"]).ravel()[0])
    except Exception as exc:
        logger.warning("[CHUNK CACHE] unreadable entry %s (%s) — re-synthesizing", path.name, exc)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        with _lock:
            _stats["corrupt"] += 1
        return None
    if audio.size == 0 or peak_of(audio) < SILENCE_PEAK:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    try:  # keep the cache warm for the OS too
        os.utime(path, None)
    except OSError:
        pass
    with _lock:
        _stats["hits"] += 1
    return sr, audio.astype(np.int16, copy=False)


# ──────────────────────────────── maintenance ────────────────────────────────


def _entries() -> list[tuple[float, int, Path]]:
    items = []
    try:
        for path in CACHE_DIR.glob("*.npz"):
            try:
                st = path.stat()
            except OSError:
                continue
            items.append((st.st_mtime, st.st_size, path))
    except OSError:
        pass
    return items


def total_bytes() -> int:
    return sum(size for _mtime, size, _p in _entries())


def prune(max_size: int | None = None, *, keep_ratio: float = 0.8) -> int:
    """Drop the oldest fragments once the folder exceeds its limit."""
    global _last_prune
    limit = max_bytes() if max_size is None else int(max_size)
    if limit <= 0:
        return 0
    with _lock:
        _last_prune = time.monotonic()
    items = _entries()
    total = sum(size for _m, size, _p in items)
    if total <= limit:
        return 0
    target = int(limit * keep_ratio)
    removed = 0
    for _mtime, size, path in sorted(items):
        if total <= target:
            break
        try:
            path.unlink(missing_ok=True)
            total -= size
            removed += 1
        except OSError:
            continue
    with _lock:
        _stats["pruned"] += removed
    if removed:
        logger.info(
            "[CHUNK CACHE] pruned %d old fragment(s); folder is now %.1f MB",
            removed, total / (1024 * 1024),
        )
    return removed


def stats() -> dict:
    with _lock:
        data = dict(_stats)
    data["bytes"] = total_bytes()
    data["entries"] = len(_entries())
    data["enabled"] = enabled()
    data["max_bytes"] = max_bytes()
    return data


def reset_stats() -> None:
    with _lock:
        for name in _stats:
            _stats[name] = 0


def clear() -> int:
    """Delete every cached fragment (used by tests and manual cleanup)."""
    removed = 0
    for _m, _s, path in _entries():
        try:
            path.unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    with _lock:
        for name in _stats:
            _stats[name] = 0
    return removed


__all__ = [
    "CACHE_DIR", "SILENCE_PEAK", "cache_key", "enabled", "max_bytes", "load", "save",
    "peak_of", "prune", "stats", "reset_stats", "clear", "total_bytes",
]
