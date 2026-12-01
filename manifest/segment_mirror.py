"""Show a switched conversation in its first chat.

A conversation that moved to another provider continues in that provider's own
session (a "segment", see transplant.engine).  The chat list hides those later
sessions and shows the conversation in its first chat, so every event a segment
writes itself is copied into the first chat's thread too.  Event ids are kept, so
the copy is idempotent, and the HUD's paging and live stream work unchanged.

History the handoff copied into the new session keeps its original timestamps,
which fall before the segment's start: those are skipped, so nothing shows twice.
"""

from __future__ import annotations

from typing import Any, Mapping

# Events Subway itself writes about the switch: the first chat already has its own.
_SKIP_ROLES = ("subway",)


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
        d.pop("seq", None)
        d["thread"] = root
        copies.append(d)
    if not copies:
        return 0
    if base_dir is None:
        LiveWriter(thread=root, provider=str(provider or seg.get("provider") or "")).commit(copies)
    else:
        for d in copies:
            store.append_event(root, d, base_dir=base_dir)
    return len(copies)


__all__ = ["mirror_segment"]
