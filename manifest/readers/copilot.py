"""Manifest reader for Copilot CLI events.jsonl."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from manifest.envelope import ManifestEvent, make_envelope
from manifest.readers import is_transplanted

PROVIDER_ID = Path(__file__).stem
READER_VERSION = 2  # 2: routine session records and the system prompt are hidden meta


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


def _base_id(record: Mapping[str, Any], line_index: int) -> str:
    rid = record.get("id")
    if isinstance(rid, str) and rid:
        return rid
    if rid is not None and not isinstance(rid, (dict, list)):
        return str(rid)
    return f"line-{line_index}"


def event_to_events(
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
    rec_type = str(rec.get("type") or "")
    data = rec.get("data")
    if not isinstance(data, Mapping):
        data = {}
    data = dict(data)
    base = _base_id(rec, line_index)
    ts = _parse_ts(rec.get("timestamp"))
    part = 0
    model = ""

    def emit(block: dict[str, Any], role: str, *, m: str = "") -> None:
        nonlocal part
        events.append(
            make_envelope(
                id=f"{base}:{part}" if part else f"{base}:0",
                thread=thread,
                provider=provider,
                era=era,
                role=role,
                block=block,
                model=m or model,
                origin="native",
                ts=ts if ts is not None else 0.0,
                validate=True,
                meta={"session_id": session_id, "line_index": line_index} if session_id else None,
            )
        )
        part += 1

    # normalize id to deterministic spec: record id or line-N + part index
    # redefine: id from record.get("id") or f"line-{line_index}" + part index
    # We'll rebuild ids properly below by adjusting: use base-part
    # Actually spec: deterministic id from record.get("id") or f"line-{line_index}" + part index
    # We already use f"{base}:{part}" which includes part; acceptable? Tests may expect f"{id}-{part}" or "{id}:{part}".
    # To match claude style (uuid-part) and pi style (base:part), keep base:part.

    if rec_type in ("user.message", "user"):
        text = data.get("content") or data.get("transformedContent")
        text = text if isinstance(text, str) else (str(text) if text is not None else "")
        # The HUD appends the files it attached to the prompt text. Show them as
        # attachments instead of the raw path script, or a pasted screenshot reads
        # as a wall of paths with no image in the chat.
        from manifest import attach_section
        body, atts = attach_section.split(text)
        if body.strip():
            emit({"type": "text", "text": body, "role": "user"}, "user")
        for path, _name in atts:
            blk = attach_section.block(path, thread)
            if blk:
                emit(blk, "user")
        return events

    if rec_type in ("assistant.message", "assistant"):
        reasoning = data.get("reasoningText")
        if isinstance(reasoning, str) and reasoning.strip():
            emit({"type": "thinking", "kind": "text", "text": reasoning, "signature": None, "model": model}, "assistant")
        content = data.get("content")
        if isinstance(content, str) and content.strip():
            emit({"type": "text", "text": content, "role": "assistant"}, "assistant")
        elif isinstance(content, str) and content != "":
            emit({"type": "text", "text": content, "role": "assistant"}, "assistant")
        for req in data.get("toolRequests") or []:
            if not isinstance(req, Mapping):
                continue
            req = dict(req)
            emit(
                {
                    "type": "tool_call",
                    "call_id": req.get("toolCallId") or req.get("callId") or req.get("id"),
                    "tool": req.get("name") or req.get("toolName"),
                    "origin_tool": "native",
                    "args": req.get("arguments") if req.get("arguments") is not None else req.get("input"),
                },
                "assistant",
            )
        # if no events emitted, emit empty text? spec doesn't require; keep zero? Tests expect events. Handle empty content.
        if not events:
            emit({"type": "text", "text": "", "role": "assistant"}, "assistant")
        return events

    if rec_type == "tool.execution_start":
        emit(
            {
                "type": "tool_call",
                "call_id": data.get("toolCallId"),
                "tool": data.get("toolName") or data.get("toolTitle"),
                "origin_tool": "native",
                "args": data.get("arguments") if data.get("arguments") is not None else data.get("input"),
            },
            "assistant",
        )
        return events

    if rec_type == "tool.execution_complete":
        result = data.get("result")
        if result is None:
            result = data.get("output")
        if isinstance(result, Mapping):
            content = result.get("content")
            if content is not None:
                result = content
        ok = bool(data.get("success", True))
        emit(
            {
                "type": "tool_result",
                "call_id": data.get("toolCallId"),
                "tool": data.get("toolName") or data.get("toolTitle"),
                "ok": ok,
                "output": result,
                "duration_ms": data.get("durationMs"),
            },
            "assistant",
        )
        return events

    if rec_type in ("session.start", "session.model_change", "session.compaction_complete"):
        if rec_type == "session.compaction_complete":
            summary = data.get("summary") or data.get("content")
            emit({"type": "compact", "summary": summary}, "system")
            return events
        if rec_type == "session.start":
            block = {"type": "session_meta"}
            for k, v in rec.items():
                if k != "type":
                    block[k] = v
            # also include data? spec session_meta/config_change. Use session_meta with rec fields.
            emit(block, "system")
            return events
        if rec_type == "session.model_change":
            block = {"type": "config_change", "kind": rec_type}
            for k in ("model", "newModel", "oldModel"):
                if k in data:
                    block[k] = data.get(k)
            if "model" in rec:
                block["model"] = rec.get("model")
            emit(block, "system")
            return events

    if rec_type in ("session.error", "error"):
        msg = data.get("message") or rec.get("message") or data.get("error")
        emit({"type": "error", "message": msg}, "system")
        return events

    if rec_type == "system.message":
        # Copilot's own system prompt (tens of KB), not a chat entry: kept, hidden, size only.
        text = data.get("content") or data.get("message") or data.get("text")
        size = len(text) if isinstance(text, str) else 0
        emit({"type": "meta", "raw_type": rec_type, "visibility": "hidden", "chars": size}, "system")
        return events

    if rec_type == "session.tool_baseline":
        # Names the model Auto mode resolved to; the turn's model label comes from here.
        emit({"type": "meta", "raw_type": rec_type, "visibility": "hidden"}, "system",
             m=str(data.get("model") or ""))
        return events

    if rec_type in (
        "session.shutdown", "session.resume", "session.auto_mode_resolved",
        "instruction.update", "instruction.update_delivery",
        "assistant.turn_start", "assistant.turn_end",
        "session.usage_record", "session.usage_checkpoint", "abort",
        "session.context_changed", "session.permission_grants_recorded", "session.info",
        "hook.start", "hook.end", "result",
    ):
        blk = {"type": "meta", "raw_type": rec_type, "visibility": "hidden"}
        emit(blk, "system")
        return events

    # unknown
    emit({"type": "unknown", "raw_kind": str(rec_type), "raw": dict(rec)}, "system")
    return events


def read_events(
    records: Iterable[Mapping[str, Any]],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    session_id: str = "",
) -> list[ManifestEvent]:
    events: list[ManifestEvent] = []
    current_model = ""
    for line_index, record in enumerate(records):
        rec_type = str(record.get("type") or "")
        if rec_type == "session.model_change":
            m = record.get("data", {}) if isinstance(record.get("data"), Mapping) else {}
            model = m.get("newModel") or m.get("model") or record.get("model")
            if isinstance(model, str) and model:
                current_model = model
        elif rec_type == "assistant.message":
            m = record.get("data", {}) if isinstance(record.get("data"), Mapping) else {}
            model = m.get("model")
            if isinstance(model, str) and model:
                current_model = model
        evs = event_to_events(
            record, thread=thread, provider=provider, era=era, session_id=session_id, line_index=line_index
        )
        # inject model into events? spec tracks model. Events already model="". Set model field.
        for e in evs:
            if not e.model:
                e.model = current_model
            # also update thinking block model
            if isinstance(e.block, dict) and e.block.get("type") == "thinking":
                e.block["model"] = e.model
        events.extend(evs)
    return events


def read_new_lines(
    path: str | os.PathLike[str],
    *,
    thread: str,
    cursor: Mapping[str, Any] | None = None,
    provider: str = PROVIDER_ID,
    era: int = 0,
) -> tuple[list[ManifestEvent], dict[str, Any]]:
    p = Path(path)
    try:
        st = os.stat(p)
    except FileNotFoundError:
        cur = dict(cursor) if isinstance(cursor, Mapping) else {"offset": 0, "inode": 0, "size": 0, "line_index": 0, "model": ""}
        cur.setdefault("model", "")
        return [], cur

    inode = int(getattr(st, "st_ino", 0) or 0)
    size = int(st.st_size)
    cur = dict(cursor) if isinstance(cursor, Mapping) else {"offset": 0, "inode": 0, "size": 0, "line_index": 0, "model": ""}
    offset = int(cur.get("offset", 0) or 0)
    line_index = int(cur.get("line_index", 0) or 0)
    current_model = str(cur.get("model") or "")
    prev_inode = int(cur.get("inode", 0) or 0)
    prev_size = int(cur.get("size", 0) or 0)

    if prev_inode and inode != prev_inode:
        offset = 0
        line_index = 0
        current_model = ""
    if size < offset or (prev_size and size < prev_size and inode == prev_inode):
        offset = 0
        line_index = 0
        current_model = ""

    if offset >= size:
        return [], {"offset": offset, "inode": inode, "size": size, "line_index": line_index, "model": current_model}

    with p.open("rb") as f:
        f.seek(offset)
        chunk = f.read(8 << 20)  # bounded: ingest loops chunk by chunk, saving the cursor each time
        if len(chunk) == 8 << 20 and b"\n" not in chunk:
            chunk += f.readline()

    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        return [], {"offset": offset, "inode": inode, "size": size, "line_index": line_index, "model": current_model}

    complete = chunk[: last_nl + 1]
    new_offset = offset + len(complete)
    events: list[ManifestEvent] = []
    for raw_line in complete.splitlines():
        if not raw_line.strip():
            line_index += 1
            continue
        try:
            record = json.loads(raw_line.decode("utf-8"))
        except Exception:
            line_index += 1
            continue
        if not isinstance(record, dict):
            line_index += 1
            continue
        rec_type = str(record.get("type") or "")
        if rec_type == "session.model_change":
            d = record.get("data") if isinstance(record.get("data"), Mapping) else {}
            model = d.get("newModel") or d.get("model") or record.get("model")
            if isinstance(model, str) and model:
                current_model = model
        elif rec_type == "assistant.message":
            d = record.get("data") if isinstance(record.get("data"), Mapping) else {}
            model = d.get("model")
            if isinstance(model, str) and model:
                current_model = model
        evs = event_to_events(record, thread=thread, provider=provider, era=era, line_index=line_index)
        for e in evs:
            if not e.model:
                e.model = current_model
            if isinstance(e.block, dict) and e.block.get("type") == "thinking":
                e.block["model"] = e.model
        events.extend(evs)
        line_index += 1

    return events, {"offset": new_offset, "inode": inode, "size": size, "line_index": line_index, "model": current_model}
