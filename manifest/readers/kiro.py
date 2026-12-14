"""Manifest reader for Kiro CLI session transcripts (``~/.kiro/sessions/cli/*.jsonl``).

Each line is one JSON record::

    {"version": "v1", "kind": "Prompt" | "AssistantMessage" | ...,
     "data": {"message_id": ..., "content": [{"kind": ..., "data": ...}],
              "meta": {"timestamp": <epoch>}}}

The matching ``<id>.json`` file is session metadata, not transcript, and is
never opened here (callers glob ``*.jsonl`` only).
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from manifest.envelope import ManifestEvent, make_envelope
from manifest.readers import is_transplanted

PROVIDER_ID = "kiro"
READER_VERSION = 1

# Files whose names look like credential stores are never read.
_SECRET_HINTS = ("credential", "secret", "token", "auth", "keychain", "password")

_USER_KINDS = frozenset({"prompt", "usermessage", "user"})
_ASSISTANT_KINDS = frozenset({"assistantmessage", "assistant"})
_SYSTEM_KINDS = frozenset({"systemmessage", "system", "meta", "sessionmeta", "session", "clear", "compaction"})
_TEXT_KINDS = frozenset({"text", "output_text", "text_delta"})
_THINKING_KINDS = frozenset({"thinking", "reasoning", "thought"})
_TOOL_CALL_KINDS = frozenset({"tooluse", "tool_use", "toolcall", "tool_call", "function_call", "functioncall"})
_TOOL_RESULT_KINDS = frozenset({"toolresult", "tool_result", "function_result", "functionresult"})
_ATTACHMENT_KINDS = frozenset({"image", "file", "document", "attachment"})


def _parse_ts(ts: Any) -> float | None:
    if ts is None or isinstance(ts, bool):
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, str):
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            try:
                return float(ts)
            except ValueError:
                return None
    return None


def _record_ts(record: Mapping[str, Any], data: Mapping[str, Any]) -> float | None:
    meta = data.get("meta")
    meta = meta if isinstance(meta, Mapping) else {}
    for src in (meta, data, record):
        for key in ("timestamp", "ts", "time"):
            parsed = _parse_ts(src.get(key))
            if parsed is not None:
                return parsed
    return None


def _content_blocks(data: Mapping[str, Any]) -> list[Any]:
    content = data.get("content")
    if isinstance(content, list):
        return content
    if content is None:
        return []
    return [content]


def _base_id(record: Mapping[str, Any], data: Mapping[str, Any], kind: str, line_index: int) -> str:
    for value in (data.get("message_id"), record.get("id"), record.get("message_id")):
        if isinstance(value, str) and value:
            return value
        if value is not None and not isinstance(value, (dict, list)):
            return str(value)
    return kind.lower() or f"line-{line_index}"


def _is_secret_path(path: Path) -> bool:
    name = path.name.lower()
    return any(hint in name for hint in _SECRET_HINTS)


def _content_block(block: Any, role: str) -> list[dict[str, Any]]:
    """Map one Kiro content block onto canonical manifest blocks."""
    if isinstance(block, str):
        return [{"type": "text", "text": block, "role": role}]
    if not isinstance(block, Mapping):
        return [{"type": "unknown", "raw_type": "content", "raw": block}]
    bkind = str(block.get("kind") or block.get("type") or "")
    key = bkind.lower()
    data = block.get("data")
    inner = data if isinstance(data, Mapping) else block

    if key in _TEXT_KINDS or (not key and isinstance(data, str)):
        text = data if isinstance(data, str) else inner.get("text")
        return [{"type": "text", "text": "" if text is None else str(text), "role": role}]

    if key in _THINKING_KINDS:
        text = str(inner.get("text") or "")
        signature = inner.get("signature")
        model = str(inner.get("modelId") or inner.get("model") or "")
        redacted = inner.get("redactedContent")
        if not text and not signature and not redacted:
            return []
        out: dict[str, Any] = {"type": "thinking", "kind": "text", "text": text,
                               "signature": signature, "model": model}
        if redacted and not text:
            out["redacted"] = True
        return [out]

    if key in _TOOL_CALL_KINDS:
        return [{
            "type": "tool_call",
            "call_id": inner.get("toolUseId") or inner.get("callId") or inner.get("id"),
            "tool": inner.get("name") or inner.get("toolName") or "tool",
            "origin_tool": "native",
            "args": inner.get("input", inner.get("args", inner.get("arguments"))),
        }]

    if key in _TOOL_RESULT_KINDS:
        status = str(inner.get("status") or "")
        ok = bool(inner.get("success", status.lower() not in ("error", "failed", "denied")))
        output = inner.get("content", inner.get("output", inner.get("result")))
        return [{
            "type": "tool_result",
            "call_id": inner.get("toolUseId") or inner.get("callId") or inner.get("id"),
            "tool": inner.get("name") or inner.get("toolName") or "",
            "ok": ok,
            "output": output,
        }]

    if key in _ATTACHMENT_KINDS:
        return [{
            "type": "attachment",
            "raw_type": bkind,
            "name": str(inner.get("name") or inner.get("filename") or ""),
            "path": str(inner.get("path") or inner.get("filePath") or ""),
            "mime": str(inner.get("mime") or inner.get("mimeType") or ""),
            "text": str(inner.get("text") or "") if isinstance(inner.get("text"), str) else "",
        }]

    return [{"type": "unknown", "raw_type": bkind or "content", "raw": dict(block)}]


def record_to_events(
    record: Mapping[str, Any],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    line_index: int = 0,
    fallback_ts: float = 0.0,
) -> list[ManifestEvent]:
    """Turn one Kiro transcript record into manifest events (never drops a record)."""
    events: list[ManifestEvent] = []
    if is_transplanted(record):
        return events
    rec = record if isinstance(record, Mapping) else {}
    data = rec.get("data")
    data = data if isinstance(data, Mapping) else {}
    kind = str(rec.get("kind") or rec.get("type") or "")
    key = kind.lower()
    base = _base_id(rec, data, kind, line_index)
    ts = _record_ts(rec, data)
    ts = max(0.0, ts if ts is not None else float(fallback_ts or 0.0))
    part = 0

    def emit(block: dict[str, Any], role: str, model: str = "") -> None:
        nonlocal part
        events.append(make_envelope(
            id=f"{line_index}:{base}:{part}",
            thread=thread,
            provider=provider,
            era=era,
            role=role,
            block=block,
            model=model,
            origin="native",
            ts=ts,
            validate=True,
        ))
        part += 1

    if key in _USER_KINDS or key in _ASSISTANT_KINDS:
        role = "user" if key in _USER_KINDS else "assistant"
        model = str(data.get("model") or "")
        for block in _content_blocks(data):
            for mapped in _content_block(block, role):
                emit(mapped, role, str(mapped.get("model") or model) if mapped.get("type") == "thinking" else model)
        if not events:
            emit({"type": "text", "text": "", "role": role}, role)
        return events

    if key in _TOOL_CALL_KINDS or key in _TOOL_RESULT_KINDS:
        role = "assistant"
        for mapped in _content_block({"kind": kind, "data": dict(data)}, role):
            emit(mapped, role)
        return events

    if key in _SYSTEM_KINDS:
        emit({"type": "meta", "raw_type": kind or "system", "visibility": "hidden"}, "system")
        return events

    emit({"type": "unknown", "raw_kind": kind, "raw": dict(rec)}, "system")
    return events


def _record_model(record: Mapping[str, Any]) -> str:
    data = record.get("data")
    data = data if isinstance(data, Mapping) else {}
    model = data.get("model")
    if isinstance(model, str) and model:
        return model
    for block in _content_blocks(data):
        if isinstance(block, Mapping):
            inner = block.get("data")
            inner = inner if isinstance(inner, Mapping) else block
            model = inner.get("modelId") or inner.get("model")
            if isinstance(model, str) and model:
                return model
    return ""


def read_new_lines(
    path: str | os.PathLike[str],
    *,
    thread: str,
    cursor: Mapping[str, Any] | None = None,
    provider: str = PROVIDER_ID,
    era: int = 0,
) -> tuple[list[ManifestEvent], dict[str, Any]]:
    """Read complete newline-terminated records after ``cursor`` (bounded chunks)."""
    p = Path(path)
    try:
        st = os.stat(p)
    except FileNotFoundError:
        cur = dict(cursor) if isinstance(cursor, Mapping) else {"offset": 0, "inode": 0, "size": 0, "line_index": 0, "model": ""}
        cur.setdefault("model", "")
        return [], cur

    inode = int(getattr(st, "st_ino", 0) or 0)
    size = int(st.st_size)
    mtime = float(getattr(st, "st_mtime", 0.0) or 0.0)
    cur = dict(cursor) if isinstance(cursor, Mapping) else {"offset": 0, "inode": 0, "size": 0, "line_index": 0, "model": ""}
    offset = int(cur.get("offset", 0) or 0)
    line_index = int(cur.get("line_index", 0) or 0)
    current_model = str(cur.get("model") or "")
    prev_inode = int(cur.get("inode", 0) or 0)
    prev_size = int(cur.get("size", 0) or 0)

    if _is_secret_path(p):
        # Never read credential stores; park the cursor at EOF so it is not retried.
        return [], {"offset": size, "inode": inode, "size": size, "line_index": line_index, "model": current_model}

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
        model = _record_model(record)
        if model:
            current_model = model
        evs = record_to_events(record, thread=thread, provider=provider, era=era,
                               line_index=line_index, fallback_ts=mtime)
        for e in evs:
            if not e.model:
                e.model = current_model
        events.extend(evs)
        line_index += 1

    return events, {"offset": new_offset, "inode": inode, "size": size, "line_index": line_index, "model": current_model}
