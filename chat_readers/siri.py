"""Chat reader for Siri conversations from macOS Biome index.

Wraps manifest.readers.siri.read_new_bytes (read-only, macOS-guarded,
never raises when Biome missing or on Linux/Windows).
"""

from __future__ import annotations

import sys
from typing import Any, Dict, List


def _is_macos() -> bool:
    return sys.platform == "darwin"


def list_siri_chats(include_subagents: bool = False) -> List[Dict[str, Any]]:
    """List Siri conversations as standard Subway chat dicts.

    Calls manifest.readers.siri.read_new_bytes() (respecting
    SIRI_BIOME_INDEX / SIRI_BIOME_STREAM_DIR env vars).
    Groups events by event.thread ("siri:<sid>") and returns standard Subway chat dicts:
    {"id": thread_id, "source": "siri", "provider": "siri", "title": first_user_text[:80] or f"Siri {sid[:8]}",
     "project": "Siri", "updated": latest_ts, "ts": latest_ts, "message_count": len(evs), "read_only": True, "can_continue_via_swap": True}
    """
    if not _is_macos():
        return []

    try:
        from manifest.readers.siri import read_new_bytes
        events, _ = read_new_bytes()
    except Exception:
        return []

    if not events:
        return []

    # Group events by thread ("siri:<sid>")
    grouped: Dict[str, List[Any]] = {}
    for ev in events:
        th = getattr(ev, "thread", "") or ""
        if not th:
            continue
        grouped.setdefault(th, []).append(ev)

    chats: List[Dict[str, Any]] = []
    for thread_id, evs in grouped.items():
        sid = thread_id[len("siri:"):] if thread_id.startswith("siri:") else thread_id
        first_user_text = ""
        latest_ts = 0.0

        for ev in evs:
            ts = float(getattr(ev, "ts", 0.0) or 0.0)
            if ts > latest_ts:
                latest_ts = ts
            role = str(getattr(ev, "role", "") or "")
            if not first_user_text and role == "user":
                block = getattr(ev, "block", {}) or {}
                if isinstance(block, dict):
                    txt = str(block.get("text", "") or "").strip()
                    if txt:
                        first_user_text = txt

        title = first_user_text[:80] if first_user_text else f"Siri {sid[:8]}"
        chats.append({
            "id": thread_id,
            "source": "siri",
            "provider": "siri",
            "title": title,
            "project": "Siri",
            "updated": latest_ts,
            "ts": latest_ts,
            "message_count": len(evs),
            "read_only": True,
            "can_continue_via_swap": True,
        })

    # Sort newest first for consistency
    chats.sort(key=lambda c: float(c.get("updated") or 0.0), reverse=True)
    return chats


def read_siri_turns(chat_id: str) -> List[Dict[str, Any]]:
    """Return ordered turn dicts for chat_id.

    Returns ordered turn dicts [{"role": "user"|"assistant", "text": ..., "ts": ..., "provider": "siri"}] for chat_id.
    """
    if not _is_macos():
        return []

    target_thread = chat_id if chat_id.startswith("siri:") else f"siri:{chat_id}"

    try:
        from manifest.readers.siri import read_new_bytes
        events, _ = read_new_bytes()
    except Exception:
        return []

    evs = [ev for ev in events if getattr(ev, "thread", "") == target_thread]
    # Ensure chronological order by timestamp, then sequence/order if present
    evs.sort(key=lambda ev: (float(getattr(ev, "ts", 0.0) or 0.0), getattr(ev, "seq", 0)))

    turns: List[Dict[str, Any]] = []
    for ev in evs:
        role = str(getattr(ev, "role", "assistant") or "assistant")
        if role not in ("user", "assistant"):
            role = "assistant"
        block = getattr(ev, "block", {}) or {}
        text = ""
        if isinstance(block, dict):
            text = str(block.get("text", "") or "")
        ts = float(getattr(ev, "ts", 0.0) or 0.0)

        turns.append({
            "role": role,
            "text": text,
            "ts": ts,
            "provider": "siri",
        })

    return turns


def format_siri_context(chat_id: str, max_chars: int = 8000) -> str:
    """Format the Siri conversation as clean markdown context truncated to max_chars.

    Formats the Siri conversation as clean markdown context ("## Siri Conversation (<chat_id>)\n...") truncated to max_chars.
    """
    turns = read_siri_turns(chat_id)
    header = f"## Siri Conversation ({chat_id})\n\n"
    if not turns:
        res = f"{header}(No messages found)"
        return res[:max_chars]

    lines: List[str] = [header]
    for turn in turns:
        role_label = "User" if turn.get("role") == "user" else "Siri"
        text = str(turn.get("text", "") or "").strip()
        lines.append(f"**{role_label}**: {text}\n\n")

    full_text = "".join(lines).strip()
    if len(full_text) > max_chars:
        return full_text[:max_chars]
    return full_text
