"""Per-thread reaction store for chat messages.

Shaped as: {event_id: {emoji: count, "mine": [emoji]}}
ALLOWED emojis are enforced; atomic writes use temp-file + os.replace.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading

ALLOWED = ("👍", "✅", "👀", "❤️", "❓")
_LOCK = threading.Lock()


def _thread_dir(thread: str, base_dir: str | None) -> str:
    root = base_dir if base_dir is not None else os.environ.get("SUBWAY_DIR", os.path.expanduser("~/.subway"))
    return os.path.join(root, "threads", str(thread))


def _reactions_path(thread: str, *, base_dir: str | None = None) -> str:
    return os.path.join(_thread_dir(thread, base_dir), "reactions.json")


def _read(thread: str, *, base_dir: str | None = None) -> dict:
    path = _reactions_path(thread, base_dir=base_dir)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def _write(thread: str, data: dict, *, base_dir: str | None = None) -> None:
    path = _reactions_path(thread, base_dir=base_dir)
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".cv-reactions-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, sort_keys=True)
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
        raise


def get(thread: str, base_dir: str | None = None) -> dict:
    """Return the full reactions dict for *thread* (may be empty)."""
    if not thread or ".." in thread or "/" in thread or "\\" in thread:
        raise ValueError(f"bad thread: {thread!r}")
    with _LOCK:
        return _read(thread, base_dir=base_dir)


def toggle(thread: str, event_id: str, emoji: str, on: bool, base_dir: str | None = None) -> dict:
    """Toggle a reaction for *event_id* in *thread*.

    Returns the modified entry for *event_id*.
    Raises ValueError if *emoji* is not in ALLOWED or *thread* is invalid.
    """
    if emoji not in ALLOWED:
        raise ValueError(f"emoji not allowed: {emoji!r}")
    if not thread or ".." in thread or "/" in thread or "\\" in thread:
        raise ValueError(f"bad thread: {thread!r}")

    with _LOCK:
        data = _read(thread, base_dir=base_dir)

        # Ensure thread entry exists
        if thread not in data:
            data[thread] = {}

        entry = data[thread].setdefault(event_id, {})

        # Ensure the emoji key exists in the entry
        if emoji not in entry:
            entry[emoji] = 0

        mine: list[str] = entry.setdefault("mine", [])

        if on:
            # Add: idempotent if already mine
            if emoji not in mine:
                mine.append(emoji)
                entry[emoji] += 1
        else:
            # Remove
            if emoji in mine:
                mine.remove(emoji)
                entry[emoji] -= 1
                if entry[emoji] <= 0:
                    del entry[emoji]
            if not mine:
                del entry["mine"]

        # Remove event entry if empty (no emoji counts and no mine list)
        if not entry:
            del data[thread]

        _write(thread, data, base_dir=base_dir)

    return entry