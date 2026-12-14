"""Full-text search across manifest threads.

Searches the event blocks stored in ``<root>/threads/<thread>/manifest.jsonl``
and returns compact, newest-first hits.  Everything here is defensive: a
missing threads directory, a corrupt events file, or an unreadable thread must
never take the search down.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from manifest.store import read_events, scrub_text

SNIPPET_WIDTH = 200


def _root(base_dir: str | None) -> str:
    return base_dir if base_dir is not None else os.environ.get("SUBWAY_DIR", os.path.expanduser("~/.subway"))


def _block_text(block: Any) -> str:
    if isinstance(block, dict):
        text = block.get("text")
        if isinstance(text, str):
            return text
    try:
        return json.dumps(block, ensure_ascii=False)
    except Exception:
        return str(block)


def _snippet(text: str, index: int, query_len: int, width: int = SNIPPET_WIDTH) -> str:
    """Return roughly ``width`` chars of ``text`` centred on the match."""
    half = max(0, (width - query_len) // 2)
    start = max(0, index - half)
    end = min(len(text), index + query_len + half)
    piece = re.sub(r"\s+", " ", text[start:end]).strip()
    if start > 0:
        piece = "…" + piece
    if end < len(text):
        piece = piece + "…"
    return piece


def _event_is_visible(event: Any) -> bool:
    if getattr(event, "hidden", False):
        return False
    meta = getattr(event, "meta", None)
    if isinstance(meta, dict) and meta.get("hidden"):
        return False
    if getattr(event, "visibility", "shared") == "private":
        return False
    return True


def _thread_names(threads_root: str, thread: str) -> list[str]:
    if thread:
        return [thread] if os.path.isdir(os.path.join(threads_root, thread)) else []
    try:
        return sorted(name for name in os.listdir(threads_root) if os.path.isdir(os.path.join(threads_root, name)))
    except OSError:
        return []


def read_manifest_thread(thread: str, turns: int = 6, start: int | None = None,
                         base_dir: str | None = None) -> str:
    """Render one manifest thread's visible events as ``[seq] role: text``.

    Keeps the last ``turns`` events, or every event with ``seq >= start`` when
    ``start`` is given.  Hidden and private events are skipped and text is
    scrubbed.  Returns a clear message when the thread does not exist.
    """
    name = (thread or "").strip()
    threads_root = os.path.join(_root(base_dir), "threads")
    if not name or not os.path.isdir(os.path.join(threads_root, name)):
        return f"Thread {name or '(none)'} not found."
    try:
        events = read_events(name, base_dir=base_dir)
    except Exception:
        events = []
    events.sort(key=lambda ev: getattr(ev, "seq", 0) or 0)

    lines: list[str] = []
    for event in events:
        try:
            if not _event_is_visible(event):
                continue
            seq = getattr(event, "seq", None)
            if start is not None and (seq or 0) < start:
                continue
            role = getattr(event, "role", "") or "subway"
            text = scrub_text(_block_text(getattr(event, "block", {})))[0]
            lines.append(f"[{seq}] {role}: {text}")
        except Exception:
            continue

    if start is None:
        try:
            turns = max(1, int(turns))
        except (TypeError, ValueError):
            turns = 6
        lines = lines[-turns:]

    if not lines:
        return f"Thread {name} has no readable events."
    return "\n".join(lines)


def search_manifest(query: str, limit: int = 5, thread: str = "", base_dir: str | None = None) -> list[dict]:
    """Search manifest thread blocks for ``query`` (case-insensitive).

    Returns ``[{thread, seq, id, role, ts, snippet}]`` newest first.  ``thread``
    narrows the search to one thread.  Never raises: missing directories and
    corrupt event logs are skipped silently.
    """
    target = (query or "").strip()
    if not target:
        return []
    query_low = target.lower()
    query_len = len(target)

    threads_root = os.path.join(_root(base_dir), "threads")
    if not os.path.isdir(threads_root):
        return []

    hits: list[dict] = []
    for name in _thread_names(threads_root, thread):
        try:
            events = read_events(name, base_dir=base_dir)
        except Exception:
            continue
        for event in events:
            try:
                if not _event_is_visible(event):
                    continue
                block = getattr(event, "block", {})
                text = _block_text(block)
                index = text.lower().find(query_low)
                if index < 0:
                    # Fallback: a block may carry the term in a field other than
                    # ``text`` (digests, tool payloads, ...).
                    dumped = json.dumps(block, ensure_ascii=False) if not isinstance(block, str) else block
                    if dumped == text:
                        continue
                    text = dumped
                    index = text.lower().find(query_low)
                if index < 0:
                    continue
                snippet = scrub_text(_snippet(text, index, query_len))[0]
                hits.append({
                    "thread": getattr(event, "thread", "") or name,
                    "seq": getattr(event, "seq", None),
                    "id": getattr(event, "id", ""),
                    "role": getattr(event, "role", "") or "subway",
                    "ts": getattr(event, "ts", 0.0) or 0.0,
                    "snippet": snippet,
                })
            except Exception:
                continue

    hits.sort(key=lambda hit: (hit.get("ts") or 0.0, hit.get("seq") or 0), reverse=True)
    try:
        limit = max(1, int(limit))
    except (TypeError, ValueError):
        limit = 5
    return hits[:limit]
