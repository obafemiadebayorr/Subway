from __future__ import annotations

import base64
import binascii
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from manifest.blobs import put_blob
from manifest.envelope import make_envelope, ManifestEvent
from manifest.readers import is_transplanted


PROVIDER_ID = Path(__file__).stem
READER_VERSION = 1

# Claude Code transcript bookkeeping lines. They carry no conversation content
# and used to arrive as hidden meta events (a large slice of every thread).
_BOOKKEEPING_TYPES = frozenset({
    "attachment",
    "data-flow-records",
    "api-request",
    "api-request-route",
    "api-request-blob",
    "last-prompt",
    "pr-link",
    "frame-link",
})


def _parse_ts(ts: Any) -> float | None:
    if ts is None:
        return None
    if isinstance(ts, bool):
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, str):
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            return dt.timestamp()
        except ValueError:
            try:
                return float(ts)
            except ValueError:
                return None
    return None


def _text_block(text: str, role: str) -> dict[str, Any]:
    return {"type": "text", "text": text, "role": role}


_ATTACH_PART_TYPES = frozenset({"image", "document"})
_META_SCALAR_KEYS = ("subtype", "level", "content", "toolUseID", "parentToolUseID", "messageId", "operation", "sessionId", "cwd")


def _attachment_from_source(thread: str, kind: str, source: Any, name: Any = None) -> dict[str, Any] | None:
    """Store base64 bytes in the blob store; return an attachment block or None."""
    if not isinstance(source, Mapping):
        return None
    data = source.get("data")
    mime = source.get("media_type") or source.get("mime") or ""
    if source.get("type") == "base64" and isinstance(data, str):
        try:
            raw = base64.b64decode(data, validate=False)
        except (binascii.Error, ValueError):
            return None
    elif source.get("type") == "text" and isinstance(data, str):
        raw = data.encode("utf-8")
    else:
        return None
    ref = put_blob(thread, raw)
    return {
        "type": "attachment",
        "kind": kind,
        "mime": str(mime),
        "name": name if isinstance(name, str) else None,
        "size": ref["bytes"],
        "blob": ref["blob"],
    }


def _meta_block(rec: Mapping[str, Any]) -> dict[str, Any]:
    blk: dict[str, Any] = {"type": "meta", "raw_type": str(rec.get("type")), "visibility": "hidden"}
    for k in _META_SCALAR_KEYS:
        v = rec.get(k)
        if isinstance(v, (str, int, float, bool)) and not (k == "content" and isinstance(v, str) and len(v) > 512):
            blk[k] = v
    return blk


def record_to_events(
    record: Mapping[str, Any],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    session_id: str = "",
    line_index: int = 0,
) -> list[ManifestEvent]:
    events: list[ManifestEvent] = []
    if is_transplanted(record):
        return events
    rec = dict(record)
    rec_type = rec.get("type")
    # Resolve a real attachment (base64/bytes) before dropping bookkeeping: an
    # attachment record that carries payload must still surface as an attachment.
    att_blk: dict[str, Any] | None = None
    if rec_type == "attachment" and isinstance(rec.get("attachment"), Mapping):
        _a = rec["attachment"]
        att_blk = _attachment_from_source(
            thread, str(_a.get("type") or "file"),
            _a.get("source") or _a, _a.get("name") or _a.get("filename"),
        )
    if str(record.get("type") or "") in _BOOKKEEPING_TYPES and att_blk is None:
        return events
    uuid_val = rec.get("uuid") or f"line-{line_index}"
    msg = rec.get("message") or {}
    if not isinstance(msg, Mapping):
        msg = {}
    model = msg.get("model", "") or ""
    ts = _parse_ts(rec.get("timestamp"))
    parent = rec.get("parentUuid")
    content = msg.get("content")

    if rec_type == "user":
        blocks_out: list[dict[str, Any]] = []
        if isinstance(content, str):
            blocks_out.append({"type": "text", "text": content, "role": "user"})
        elif isinstance(content, list):
            for b in content:
                if not isinstance(b, Mapping):
                    blocks_out.append({"type": "unknown", "raw_kind": str(type(b).__name__), "raw": b})
                    continue
                bt = b.get("type")
                if bt == "text":
                    blocks_out.append({"type": "text", "text": b.get("text", ""), "role": "user"})
                elif bt == "tool_result":
                    blocks_out.append({
                        "type": "tool_result",
                        "call_id": b.get("tool_use_id") or b.get("id"),
                        "ok": not bool(b.get("is_error", False)),
                        "output": b.get("content"),
                    })
                elif bt in _ATTACH_PART_TYPES:
                    att = _attachment_from_source(thread, str(bt), b.get("source"), b.get("name") or b.get("title"))
                    blocks_out.append(att or {"type": "unknown", "raw_kind": str(bt), "raw": {"type": bt}})
                else:
                    blocks_out.append({"type": "unknown", "raw_kind": str(bt), "raw": dict(b)})
        else:
            blocks_out.append({"type": "unknown", "raw_kind": str(type(content).__name__) if content is not None else "none", "raw": content})
        # The HUD appends the files it attached to the prompt text; emit them as
        # attachments, or a pasted screenshot arrives as a wall of paths and no image.
        from manifest import attach_section
        split_out: list[dict[str, Any]] = []
        for blk in blocks_out:
            if blk.get("type") == "text" and isinstance(blk.get("text"), str):
                body, atts = attach_section.split(blk["text"])
                if atts:
                    if body.strip():
                        split_out.append({**blk, "text": body})
                    for _path, _name in atts:
                        split_out.append(attach_section.block(_path, thread))
                    continue
            split_out.append(blk)
        blocks_out = split_out
        # emit one event per block? spec says entries. We'll emit one per block for deterministic part index
        for idx, blk in enumerate(blocks_out):
            ev_id = f"{uuid_val}-{idx}"
            events.append(make_envelope(
                thread=thread, provider=provider, block=blk, id=ev_id,
                parent=parent, model=model, origin="native", ts=ts,
                era=era, role="user",
                meta={"session_id": session_id, "line_index": line_index} if session_id or True else None,
                validate=True,
            ))
        if not blocks_out:
            events.append(make_envelope(
                thread=thread, provider=provider, block={"type": "text", "text": "", "role": "user"}, id=f"{uuid_val}-0",
                parent=parent, model=model, origin="native", ts=ts, era=era, role="user", validate=True,
            ))
        return events

    if rec_type == "assistant":
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            content = []
        for idx, b in enumerate(content):
            if not isinstance(b, Mapping):
                blk = {"type": "unknown", "raw_kind": str(type(b).__name__), "raw": b}
            else:
                bt = b.get("type")
                if bt == "text":
                    blk = {"type": "text", "text": b.get("text", ""), "role": "assistant"}
                elif bt == "thinking":
                    blk = {"type": "thinking", "kind": "text", "text": b.get("thinking", ""), "signature": b.get("signature"), "model": model}
                elif bt == "redacted_thinking":
                    blk = {"type": "thinking", "kind": "redacted", "text": "", "signature": b.get("signature"), "model": model}
                elif bt == "tool_use":
                    blk = {"type": "tool_call", "call_id": b.get("id"), "tool": b.get("name"), "origin_tool": "native", "args": b.get("input")}
                else:
                    blk = {"type": "unknown", "raw_kind": str(bt), "raw": dict(b)}
            ev_id = f"{uuid_val}-{idx}"
            events.append(make_envelope(
                thread=thread, provider=provider, block=blk, id=ev_id,
                parent=parent, model=model, origin="native", ts=ts,
                era=era, role="assistant", validate=True,
            ))
        if not content:
            events.append(make_envelope(
                thread=thread, provider=provider, block={"type": "text", "text": "", "role": "assistant"}, id=f"{uuid_val}-0",
                parent=parent, model=model, origin="native", ts=ts, era=era, role="assistant", validate=True,
            ))
        return events

    if rec_type == "system" and rec.get("subtype") == "compact_boundary":
        blk = {"type": "compact", "subtype": "compact_boundary"}
        # include rest
        for k, v in rec.items():
            if k not in ("type", "subtype"):
                blk[k] = v
        events.append(make_envelope(
            thread=thread, provider=provider, block=blk, id=f"{uuid_val}-0",
            parent=parent, model=model, origin="native", ts=ts, era=era, role="system", validate=True,
        ))
        return events

    if rec_type == "summary":
        blk = {"type": "summary", "text": rec.get("summary")}
        events.append(make_envelope(
            thread=thread, provider=provider, block=blk, id=f"{uuid_val}-0",
            parent=parent, model=model, origin="native", ts=ts, era=era, role="system", validate=True,
        ))
        return events

    blk = att_blk
    if blk is None:
        # bookkeeping / non-message record: hidden meta, never inline raw payload
        blk = _meta_block(rec)
    events.append(make_envelope(
        thread=thread, provider=provider, block=blk, id=f"{uuid_val}-0",
        parent=parent, model=model, origin="native", ts=ts, era=era, role="system",
        visibility="private", validate=True,
    ))
    return events


def read_records(records, *, thread, provider=PROVIDER_ID, era=0, session_id=""):
    out: list[ManifestEvent] = []
    for i, r in enumerate(records):
        out.extend(record_to_events(r, thread=thread, provider=provider, era=era, session_id=session_id, line_index=i))
    return out


_MAX_READ_BYTES = 8 * 1024 * 1024


def read_new_bytes(path, *, thread, cursor=None, provider=PROVIDER_ID, era=0):
    p = os.fspath(path)
    st = os.stat(p)
    offset = 0
    line_index = 0
    inode = st.st_ino
    if cursor is not None:
        try:
            c_inode = cursor.get("inode")
            c_offset = int(cursor.get("offset", 0))
            c_size = int(cursor.get("size", 0))
        except Exception:
            c_inode = None
            c_offset = 0
            c_size = 0
        if c_inode == st.st_ino and st.st_size >= c_offset:
            offset = c_offset
            line_index = int(cursor.get("line_index", 0))
        else:
            offset = 0
            line_index = 0
    events: list[ManifestEvent] = []
    with open(p, "rb") as f:
        f.seek(offset)
        data = f.read(_MAX_READ_BYTES)  # bounded: ingest loops chunk by chunk, saving the cursor each time
        if len(data) == _MAX_READ_BYTES and b"\n" not in data:
            data += f.readline()  # one line longer than the cap: finish it so the cursor moves
    # find last newline
    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        chunk = b""
        consumed = 0
    else:
        chunk = data[: last_nl + 1]
        consumed = last_nl + 1
    text = chunk.decode("utf-8", errors="replace")
    lines = text.splitlines(keepends=False)
    # only non-empty
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, Mapping):
            continue
        evs = record_to_events(obj, thread=thread, provider=provider, era=era, session_id="", line_index=line_index + i)
        events.extend(evs)
    new_offset = offset + consumed
    new_cursor = {"offset": new_offset, "inode": st.st_ino, "size": st.st_size, "line_index": line_index + len(lines)}
    return events, new_cursor
