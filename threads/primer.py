"""Thread primer: give a provider's own app or IDE chat the context of its Subway thread.

When a session belongs to a Subway conversation, turns that happened in its other
segments (another provider, the HUD) are not in this chat's own transcript. Hooks call
take_session_context() on a prompt and inject the result. Provider-neutral: labels come
from the conversation record, never from literals. Every call fails open ("" on error).
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any

HEADER = "[Subway thread context: turns from this thread that this chat has not seen]"
_TURN_CHARS = 200


def _server() -> Any:
    import server as _s
    return _s


def _cfg() -> dict:
    try:
        return _server()._load_json("config.json") or {}
    except Exception:
        return {}


def enabled() -> bool:
    return bool(_cfg().get("thread_primer", True))


def _max_chars() -> int:
    try:
        return max(300, min(8000, int(_cfg().get("thread_primer_max_chars", 2000))))
    except (TypeError, ValueError):
        return 2000


def _line(label: str, turn: dict) -> str:
    text = " ".join(str(turn.get("text") or "").split())
    if not text:
        return ""
    if len(text) > _TURN_CHARS:
        text = text[:_TURN_CHARS - 1] + "…"
    return f"[{label}] {turn.get('role') or 'turn'}: {text}"


def _foreign_lines(session_id: str, provider: str) -> list[str]:
    from transplant import engine
    _root, rec = engine.conversation_for(session_id, provider)
    if not rec:
        return []
    from cli_tools import chats
    lines: list[str] = []
    for seg in rec.get("segments") or []:
        sid = str(seg.get("session_id") or "")
        if not sid or sid == session_id:
            continue
        label = str(seg.get("provider") or "other")
        try:
            turns = (chats.chat_turns(sid, turns=12) or {}).get("turns") or []
        except Exception:
            turns = []
        lines.extend(l for l in (_line(label, t) for t in turns) if l)
    return lines


def _state(session_id: str) -> str:
    try:
        from core import state_card
        return state_card.build(session_id) or ""
    except Exception:
        return ""


def build(session_id: str, provider: str = "") -> str:
    """The digest for this session, newest content kept within the size cap; "" if none or off."""
    try:
        if not session_id or not enabled():
            return ""
        lines = _foreign_lines(session_id, provider)
        state = _state(session_id)
        if not lines and not state:
            return ""
        budget = _max_chars() - len(HEADER) - (len(state) + 2 if state else 0)
        kept: list[str] = []
        for line in reversed(lines):  # newest last in the record: keep from the end
            if budget - (len(line) + 1) < 0:
                break
            kept.append(line)
            budget -= len(line) + 1
        parts = [HEADER] + list(reversed(kept))
        if state:
            parts += ["", state[: max(0, _max_chars() - len(HEADER))]]
        return "\n".join(parts).strip()[: _max_chars()]
    except Exception:
        return ""


def _seen_path() -> str:
    return os.path.join(_server().SUBWAY_DIR, "primer_seen.json")


def take(session_id: str, provider: str = "") -> str:
    """build(), but only when it differs from what this session last received."""
    try:
        text = build(session_id, provider)
        if not text:
            return ""
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()
        from core.store import _state_lock, _write_json_atomic
        with _state_lock("thread_primer"):
            path = _seen_path()
            try:
                with open(path, encoding="utf-8") as fh:
                    seen = json.load(fh)
            except Exception:
                seen = {}
            if not isinstance(seen, dict):
                seen = {}
            if seen.get(session_id) == digest:
                return ""
            seen[session_id] = digest
            _write_json_atomic(path, seen)
        return text
    except Exception:
        return ""


def take_session_context(session_id: str, provider: str = "") -> str:
    """Pending revert notice first, then the thread primer; "" when neither applies."""
    parts: list[str] = []
    try:
        from transplant import engine
        notice = engine.take_cut_notice(session_id)
        if notice:
            parts.append(notice)
    except Exception:
        pass
    primer = take(session_id, provider)
    if primer:
        parts.append(primer)
    return "\n\n".join(parts)
