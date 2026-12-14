"""Devin (CLI and Desktop) manifest reader.

Both front ends keep every session in one SQLite store (``sessions.db``):
``message_nodes`` rows hold one chat message each as JSON in ``chat_message``
(``role`` system/user/assistant/tool, ``content``, ``tool_calls``, ``thinking``).
The store is a forest: compaction and prompt rebuilds copy earlier messages
into new nodes with the same ``message_id``, so event ids derive from the
message id and a copy dedups against the original.  System prompt rows are
skipped; a node whose metadata says it was summarised becomes a compaction marker.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3

from manifest.readers._sqlite import open_ro
from pathlib import Path
from typing import Any, Mapping

from manifest.envelope import ManifestEvent, make_envelope
from manifest.readers import is_transplanted

PROVIDER_ID: str = Path(__file__).stem
READER_VERSION = 2
_MAX_ROWS = 2000


def _id(session: str, message_id: str, idx: int, suffix: str) -> str:
    key = f"{PROVIDER_ID}|{session}|{message_id}|{idx}|{suffix}"
    return "ev_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def _json(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw) if isinstance(raw, str) and raw.strip() else None
    except Exception:
        return None


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for c in content:
            if isinstance(c, str):
                out.append(c)
            elif isinstance(c, Mapping) and isinstance(c.get("text"), str):
                out.append(c["text"])
        return "\n".join(out)
    return ""


def _call_parts(call: Mapping[str, Any], idx: int) -> tuple[str, str, Any]:
    fn = call.get("function") if isinstance(call.get("function"), Mapping) else {}
    call_id = str(call.get("id") or call.get("tool_call_id") or call.get("call_id") or f"call_{idx}")
    name = str(call.get("name") or fn.get("name") or call.get("tool") or "tool")
    args = call.get("arguments", fn.get("arguments", call.get("input", call.get("args", {}))))
    parsed = _json(args)
    return call_id, name, parsed if parsed is not None else args


def message_to_events(msg: Mapping[str, Any], *, session: str, ts: float, node_meta: Any = None,
                      model: str = "", era: int = 0, provider: str = PROVIDER_ID) -> list[ManifestEvent]:
    if is_transplanted(msg):
        return []
    role = str(msg.get("role") or "")
    mid = str(msg.get("message_id") or "")
    meta = msg.get("metadata") if isinstance(msg.get("metadata"), Mapping) else {}
    nmeta = node_meta if isinstance(node_meta, Mapping) else {}
    specs: list[tuple[str, dict[str, Any], str]] = []
    if nmeta.get("summarized_from"):
        specs.append(("system", {"type": "compact", "summarized_from": nmeta.get("summarized_from")}, "compact"))
    if role == "user":
        text = _text_of(msg.get("content"))
        if text and meta.get("is_user_input") is not False:
            specs.append(("user", {"type": "text", "text": text, "format": "markdown"}, "text"))
    elif role == "assistant":
        think = msg.get("thinking")
        ttext = think.get("thinking") if isinstance(think, Mapping) else think if isinstance(think, str) else ""
        if ttext:
            specs.append(("assistant", {"type": "thinking", "kind": "text", "text": ttext, "signature": None, "model": model}, "thinking"))
        text = _text_of(msg.get("content"))
        if text:
            specs.append(("assistant", {"type": "text", "text": text, "format": "markdown"}, "text"))
        for i, call in enumerate(msg.get("tool_calls") or []):
            if isinstance(call, Mapping):
                cid, name, args = _call_parts(call, i)
                specs.append(("assistant", {"type": "tool_call", "call_id": cid, "tool": name, "origin_tool": "native", "args": args}, f"call{i}"))
    elif role == "tool":
        cid = str(msg.get("tool_call_id") or msg.get("call_id") or "")
        status = str(meta.get("status") or msg.get("status") or "").lower()
        specs.append(("assistant", {"type": "tool_result", "call_id": cid, "tool": str(msg.get("name") or "tool"),
                               "ok": status not in ("error", "failed"), "output": msg.get("content")}, "result"))
    # system rows are prompt scaffolding: not chat
    # The HUD appends the files it attached to the prompt text; emit them as
    # attachments, or a pasted screenshot arrives as a wall of paths and no image.
    if role == "user":
        from manifest import attach_section
        expanded: list[tuple[str, dict[str, Any], str]] = []
        for r, blk, sfx in specs:
            if r == "user" and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                body, atts = attach_section.split(blk["text"])
                if atts:
                    if body.strip():
                        expanded.append((r, {**blk, "text": body}, sfx))
                    for ai, (_path, _name) in enumerate(atts):
                        expanded.append((r, attach_section.block(_path, session), f"{sfx}-att{ai}"))
                    continue
            expanded.append((r, blk, sfx))
        specs = expanded
    out: list[ManifestEvent] = []
    for idx, (r, block, suffix) in enumerate(specs):
        out.append(make_envelope(id=_id(session, mid, idx, suffix), thread=session, provider=provider, model=model,
                                 origin="native", ts=ts, era=era, role=r, block=block, validate=True))
    return out


def read_new_rows(db_path: Any, *, thread: str | None = "", cursor: Mapping[str, Any] | None = None,
                  session_id: str = "", provider: str = PROVIDER_ID, era: int = 0) -> tuple[list[ManifestEvent], dict[str, Any]]:
    """Rows past the cursor for every session; events carry their session as the thread."""
    last = int((cursor or {}).get("rowid") or 0)
    try:
        conn = open_ro(db_path)
    except Exception:
        return [], dict(cursor or {})
    try:
        models: dict[str, str] = {}
        try:
            models = {str(r[0]): str(r[1] or "") for r in conn.execute("SELECT id, model FROM sessions")}
        except Exception:
            pass
        rows = conn.execute(
            "SELECT row_id, session_id, chat_message, created_at, metadata FROM message_nodes "
            "WHERE row_id > ? ORDER BY row_id LIMIT ?", (last, _MAX_ROWS + 1)).fetchall()
    except Exception:
        conn.close()
        return [], dict(cursor or {})
    conn.close()
    more = len(rows) > _MAX_ROWS
    rows = rows[:_MAX_ROWS]
    events: list[ManifestEvent] = []
    seen: set[str] = set()
    for row_id, sess, raw, created, nmeta in rows:
        last = max(last, int(row_id))
        sess = str(sess or "")
        if session_id and sess != session_id:
            continue
        msg = _json(raw)
        if not isinstance(msg, Mapping):
            continue
        key = f"{sess}|{msg.get('message_id')}"
        if key in seen:
            continue
        seen.add(key)
        ts = float(created or 0)
        if ts > 1e12:
            ts /= 1000.0
        try:
            events.extend(message_to_events(msg, session=sess, ts=ts, node_meta=_json(nmeta),
                                            model=models.get(sess, ""), era=era, provider=provider))
        except Exception:
            continue
    out: dict[str, Any] = {"rowid": last}
    if more:
        out["more"] = True
    return events, out


SOURCE = {"roots": ["{xdg_data}/devin/cli"], "globs": ["sessions.db"],
          "read": "read_new_rows", "cursor": "rowid", "store_kind": "sqlite", "thread_from": "row"}
