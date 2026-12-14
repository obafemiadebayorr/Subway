"""Small per-thread marker written by first-hand live adapters.

``LiveWriter.commit`` and ``manifest.hook_push`` call :func:`mark_live_fed`
when they commit to a thread.  The file lives inside that thread's manifest
directory, so the file watcher can tell that a path for this thread is already
covered first-hand and should not be ingested a second time.

A marker is only honoured for the current run: it carries a wall-clock
timestamp and :func:`is_live_fed` ignores markers left over from an earlier
process start.  Malformed or missing markers are simply not live.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections.abc import Mapping
from typing import Any

MARKER_NAME = "live-fed.json"
LIVE_TTL_S = 15.0

_RUN_STARTED = time.time()
_LOCK = threading.Lock()


def _thread_dir(thread: str, base_dir: str | None) -> str:
    root = base_dir if base_dir is not None else os.environ.get(
        "SUBWAY_DIR", os.path.expanduser("~/.subway")
    )
    # Same layout as manifest.store.get_thread_dir, but without creating it:
    # checking a non-live thread must not litter empty directories.
    return os.path.join(root, "threads", str(thread))


def marker_path(thread: str, *, base_dir: str | None = None) -> str:
    """Path of the live-feed marker for *thread*."""
    return os.path.join(_thread_dir(thread, base_dir), MARKER_NAME)


def mark_live_fed(thread: str, *, base_dir: str | None = None, source: str = "") -> str | None:
    """Record that a first-hand adapter fed *thread*. Never raises.

    Returns the marker path on success, ``None`` when the marker could not be
    written (a read-only store must not break a live adapter).
    """
    if not thread:
        return None
    path = marker_path(str(thread), base_dir=base_dir)
    directory = os.path.dirname(path)
    payload: dict[str, Any] = {
        "thread": str(thread),
        "source": str(source or ""),
        "ts": time.time(),
    }
    with _LOCK:
        try:
            os.makedirs(directory, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".live-fed-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, sort_keys=True)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                return None
        except BaseException:
            return None
    return path


def is_live_fed(thread: str, *, base_dir: str | None = None, since: float | None = None) -> bool:
    """True when *thread* was fed live during the current run.

    ``since`` defaults to this process's start time; a marker older than that
    belongs to a previous run and is ignored.  Missing, empty and corrupt
    markers are treated as "not live".
    """
    if not thread:
        return False
    path = marker_path(str(thread), base_dir=base_dir)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(data, Mapping):
        return False
    raw_ts = data.get("ts")
    try:
        ts = float(raw_ts)
    except (TypeError, ValueError):
        try:
            ts = os.path.getmtime(path)
        except OSError:
            return False
    if since is not None:
        return ts >= float(since)
    now = time.time()
    return ts >= float(_RUN_STARTED) and (now - ts) <= LIVE_TTL_S


__all__ = ["MARKER_NAME", "mark_live_fed", "is_live_fed", "marker_path"]
