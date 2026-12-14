"""Manifest reader for Qwen Code session JSONL.

Qwen Code stores one JSONL file per chat under
``~/.qwen/projects/<cwd-with-dashes>/chats/<sessionId>.jsonl``. Each line is a
record with ``uuid`` / ``parentUuid`` / ``sessionId`` / ``timestamp`` / ``type``
(``system`` | ``user`` | ``assistant`` | ``meta``) and a Gemini-style
``message`` (``{role, parts: [{text} | {functionCall} | {functionResponse}],
content}``). Reading is incremental: the returned cursor keeps the byte offset,
inode, size, line index and last model, so ingest only ever sees new lines.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from manifest.envelope import ManifestEvent, make_envelope
from manifest.readers import is_transplanted

PROVIDER_ID = "qwen"
READER_VERSION = 1

# Files that hold credentials rather than conversation: never read them.
_SECRET_MARKERS = ("credential", "secret", "token", "cookie", "password", "auth")
_SECRET_NAMES = {".env", "env", "auth.json", "tokens.json", "credentials.json"}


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


def _is_secret_path(path: Path) -> bool:
    name = path.name.lower()
    if name in _SECRET_NAMES:
        return True
    return any(marker in name for marker in _SECRET_MARKERS)


def _base_id(record: Mapping[str, Any], line_index: int) -> str:
    for key in ("uuid", "id"):
        rid = record.get(key)
        if isinstance(rid, str) and rid:
            return rid
        if rid is not None and not isinstance(rid, (dict, list)):
            return str(rid)
    return f"line-{line_index}"


def _record_model(record: Mapping[str, Any]) -> str:
    message = record.get("message")
    if isinstance(message, Mapping):
        model = message.get("model")
        if isinstance(model, str) and model:
            return model
    model = record.get("model")
    return model if isinstance(model, str) else ""


def _parts(message: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    for key in ("parts", "content"):
        value = message.get(key)
        if isinstance(value, list):
            return [p for p in value if isinstance(p, Mapping)]
    return []


def _plain_text(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    for key in ("text", "reasoning_content"):
        value = message.get(key)
        if isinstance(value, str):
            return value
    return ""


def _text_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        for key in ("text", "content", "value"):
            out = _text_of(value.get(key))
            if out:
                return out
        return ""
    if isinstance(value, list):
        return "\n".join(t for t in (_text_of(v) for v in value) if t)
    return ""


def _part_kind(part: Mapping[str, Any]) -> str:
    ptype = str(part.get("type") or "").lower()
    if isinstance(part.get("functionCall"), Mapping) or ptype in ("function_call", "tool_call", "tool_use"):
        return "tool_call"
    if isinstance(part.get("functionResponse"), Mapping) or ptype in ("function_response", "tool_result"):
        return "tool_result"
    if part.get("thought") is True or ptype in ("thinking", "reasoning", "thought"):
        return "thinking"
    if ptype in ("", "text") or "text" in part:
        return "text"
    return ""


def event_to_events(
    record: Mapping[str, Any],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    line_index: int = 0,
    default_ts: float | None = None,
) -> list[ManifestEvent]:
    events: list[ManifestEvent] = []
    if is_transplanted(record):
        return events
    rec = dict(record) if isinstance(record, Mapping) else {}
    rec_type = str(rec.get("type") or "").lower()
    message = rec.get("message")
    message = dict(message) if isinstance(message, Mapping) else {}
    base = _base_id(rec, line_index)
    ts = _parse_ts(rec.get("timestamp"))
    if ts is None:
        ts = default_ts
    model = _record_model(rec)
    part = 0

    def emit(block: dict[str, Any], role: str) -> None:
        nonlocal part
        events.append(
            make_envelope(
                id=f"{base}:{part}",
                thread=thread,
                provider=provider,
                era=era,
                role=role,
                block=block,
                model=model,
                origin="native",
                ts=ts if ts is not None else 0.0,
                validate=True,
            )
        )
        part += 1

    def emit_part(p: Mapping[str, Any], role: str) -> None:
        kind = _part_kind(p)
        if kind == "thinking":
            text = _text_of(p.get("text")) or _text_of(p)
            emit({"type": "thinking", "kind": "text", "text": text, "signature": None, "model": model}, role)
        elif kind == "tool_call":
            fc = p.get("functionCall")
            fc = dict(fc) if isinstance(fc, Mapping) else {}
            emit(
                {
                    "type": "tool_call",
                    "call_id": fc.get("id") or p.get("id"),
                    "tool": fc.get("name") or p.get("name"),
                    "origin_tool": "native",
                    "args": fc.get("args") if fc.get("args") is not None else p.get("args"),
                },
                role,
            )
        elif kind == "tool_result":
            fr = p.get("functionResponse")
            fr = dict(fr) if isinstance(fr, Mapping) else {}
            result = fr.get("response")
            if result is None:
                result = fr.get("result")
            emit(
                {
                    "type": "tool_result",
                    "call_id": fr.get("id") or p.get("id"),
                    "tool": fr.get("name") or p.get("name"),
                    "ok": not bool(fr.get("error")),
                    "output": result,
                },
                role,
            )
        elif kind == "text":
            text = _text_of(p.get("text")) or _text_of(p)
            if text:
                emit({"type": "text", "text": text, "role": role}, role)

    if rec_type in ("user", "assistant"):
        role = rec_type
        for p in _parts(message):
            emit_part(p, role)
        # OpenAI-style tool calls / tool results carried beside parts.
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if not isinstance(tc, Mapping):
                    continue
                fn = tc.get("function")
                fn = dict(fn) if isinstance(fn, Mapping) else {}
                emit(
                    {
                        "type": "tool_call",
                        "call_id": tc.get("id"),
                        "tool": fn.get("name") or tc.get("name"),
                        "origin_tool": "native",
                        "args": fn.get("arguments"),
                    },
                    role,
                )
        if message.get("tool_call_id") is not None:
            emit(
                {
                    "type": "tool_result",
                    "call_id": message.get("tool_call_id"),
                    "tool": message.get("name"),
                    "ok": not bool(message.get("error")),
                    "output": _plain_text(message),
                },
                role,
            )
        text = _plain_text(message)
        if text and not _parts(message):
            emit({"type": "text", "text": text, "role": role}, role)
        if not events:
            emit({"type": "text", "text": "", "role": role}, role)
        return events

    if rec_type in ("system", "meta"):
        emit({"type": "meta", "raw_type": rec_type or "system", "visibility": "hidden"}, "system")
        return events

    emit({"type": "unknown", "raw_type": rec_type or "unknown", "raw_kind": rec_type or "unknown", "raw": dict(rec)}, "system")
    return events


def read_events(
    records: Iterable[Mapping[str, Any]],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
) -> list[ManifestEvent]:
    events: list[ManifestEvent] = []
    for line_index, record in enumerate(records):
        events.extend(event_to_events(record, thread=thread, provider=provider, era=era, line_index=line_index))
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
    if _is_secret_path(p):
        cur = dict(cursor) if isinstance(cursor, Mapping) else {"offset": 0, "inode": 0, "size": 0, "line_index": 0, "model": ""}
        cur.setdefault("model", "")
        return [], cur

    try:
        st = os.stat(p)
    except (FileNotFoundError, NotADirectoryError):
        cur = dict(cursor) if isinstance(cursor, Mapping) else {"offset": 0, "inode": 0, "size": 0, "line_index": 0, "model": ""}
        cur.setdefault("model", "")
        return [], cur

    inode = int(getattr(st, "st_ino", 0) or 0)
    size = int(st.st_size)
    default_ts = float(getattr(st, "st_mtime", 0) or 0)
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
        model = _record_model(record)
        if model:
            current_model = model
        evs = event_to_events(
            record,
            thread=thread,
            provider=provider,
            era=era,
            line_index=line_index,
            default_ts=default_ts,
        )
        for e in evs:
            if not e.model:
                e.model = current_model
        events.extend(evs)
        line_index += 1

    return events, {"offset": new_offset, "inode": inode, "size": size, "line_index": line_index, "model": current_model}
