"""Show a switched conversation in its first chat.

A conversation that moved to another provider continues in that provider's own
session (a "segment", see transplant.engine).  The chat list hides those later
sessions and shows the conversation in its first chat, so every event a segment
writes itself is copied into the first chat's thread too.  Event ids are kept, so
the copy is idempotent, and the HUD's paging and live stream work unchanged.

History the handoff copied into the new session keeps its original timestamps,
which fall before the segment's start: those are skipped, so nothing shows twice.
A late copy (a segment mirrored when the chat is next opened) lands after newer
events; a user turn the first chat already holds from the same moment (the handoff
primer) is skipped too, or it would show again at the bottom.
"""

from __future__ import annotations

from typing import Any, Mapping

# Events Subway itself writes about the switch: the first chat already has its own.
_SKIP_ROLES = ("subway",)
# A user turn in the first chat within this many seconds of the copy is the same turn.
_SAME_TURN_S = 10 * 60


def _tail_ts(root: str, base_dir: str | None) -> float:
    import os

    from manifest import store

    path = os.path.join(store.get_thread_dir(root, base_dir), "manifest.jsonl")
    for ev in reversed(store._recent_events(path, 5)):
        ts = store._event_ts(ev)
        if ts:
            return ts
    return 0.0


def _user_turns(root: str, base_dir: str | None) -> dict[str, list[float]]:
    from manifest import store

    out: dict[str, list[float]] = {}
    for ev in store.read_events(root, base_dir=base_dir):
        text = store._user_text_value(ev)
        ts = store._event_ts(ev)
        if text is not None and ts:
            out.setdefault(text, []).append(ts)
    return out


def _segment_of(rec: Mapping[str, Any], session_id: str) -> Mapping[str, Any] | None:
    for seg in rec.get("segments") or []:
        if str(seg.get("session_id") or "") == session_id:
            return seg
    return None


def mirror_segment(session_id: str, provider: str = "", *, base_dir: str | None = None) -> int:
    """Copy *session_id*'s own events into its conversation's first thread. Returns the count."""
    session_id = str(session_id or "").strip()
    if not session_id:
        return 0
    try:
        from transplant import engine

        found = engine.conversation_for(session_id, provider)
    except Exception:
        return 0
    if not found:
        return 0
    root, rec = found
    root = str(root or "")
    if not root or root == session_id or not isinstance(rec, Mapping):
        return 0
    seg = _segment_of(rec, session_id)
    if seg is None:
        return 0
    try:
        start = float(seg.get("start") or 0.0)
    except (TypeError, ValueError):
        start = 0.0

    from manifest import store
    from manifest.live import LiveWriter

    try:
        events = store.read_events(session_id, base_dir=base_dir)
    except Exception:
        return 0
    copies = []
    tail: float | None = None
    root_users: dict[str, list[float]] | None = None
    min_copy_ts = float("inf")
    for ev in events:
        d = ev.to_dict() if hasattr(ev, "to_dict") else dict(ev)
        if str(d.get("role") or "") in _SKIP_ROLES:
            continue
        try:
            if float(d.get("ts") or 0.0) < start:
                continue
        except (TypeError, ValueError):
            continue
        if not d.get("id"):
            continue
        if store.has_event_id(root, str(d["id"]), base_dir=base_dir):
            continue
        text = store._user_text_value(d)
        if text is not None:
            ts = float(d.get("ts") or 0.0)
            if tail is None:
                tail = _tail_ts(root, base_dir)
            if ts < tail:  # a late copy: only then is the whole first chat read
                if root_users is None:
                    root_users = _user_turns(root, base_dir)
                if any(abs(t - ts) <= _SAME_TURN_S for t in root_users.get(text, ())):
                    continue
        d.pop("seq", None)
        d["thread"] = root
        try:
            _cts = float(d.get("ts") or 0.0)
            if _cts > 0 and _cts < min_copy_ts:
                min_copy_ts = _cts
        except (TypeError, ValueError):
            pass
        copies.append(d)
    if not copies:
        return 0
    pre_tail = _tail_ts(root, base_dir)  # before the copies land at the tail
    if base_dir is None:
        LiveWriter(thread=root, provider=str(provider or seg.get("provider") or "")).commit(copies)
    else:
        for d in copies:
            store.append_event(root, d, base_dir=base_dir)
    # A late copy lands at the tail by seq even when its ts belongs back in the
    # middle; merge the root back into timestamp order once per mirror pass.
    try:
        if min_copy_ts < float("inf") and min_copy_ts + 1.0 < pre_tail:
            store.resequences_thread(root, base_dir=base_dir, force=True)
    except Exception:
        pass
    return len(copies)


__all__ = ["mirror_segment"]
