"""Manifest reader for Kimi Code CLI ``wire.jsonl`` session logs."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from manifest.envelope import ManifestEvent, make_envelope
from manifest.readers import is_transplanted

PROVIDER_ID = "kimi"
READER_VERSION = 1

_DEFAULT_CURSOR = {"offset": 0, "inode": 0, "size": 0, "line_index": 0, "model": ""}
_SECRET_MARKERS = ("credential", "secret", ".env", "auth.json", "id_rsa", "keychain")
# Harness bookkeeping: kept for the record, hidden from the chat.
_HIDDEN_TYPES = frozenset(
    {
        "metadata",
        "environment.set_binding",
        "changeNotifier.snapshot",
        "profile.bind",
        "permission.set_mode",
        "plugin.session_start",
        "tools.settled",
        "tool_select.initialized",
        "llm.tools_snapshot",
        "context.append_loop_event",
        "turn.prompt",
        "prompt.completed",
    }
)


def _parse_ts(value: Any) -> float | None:
    """Parse a Kimi timestamp (epoch ms/s, ISO string) to epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        return val / 1000.0 if abs(val) > 1e11 else val
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            try:
                return _parse_ts(float(text))
            except ValueError:
                return None
    return None


def _record_ts(record: Mapping[str, Any]) -> float | None:
    for key in ("time", "timestamp", "ts", "created_at", "createdAt", "finishedAt"):
        ts = _parse_ts(record.get(key))
        if ts is not None:
            return ts
    return None


def _record_model(record: Mapping[str, Any]) -> str:
    for key in ("model", "modelAlias"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    msg = record.get("message")
    if isinstance(msg, Mapping):
        value = msg.get("model")
        if isinstance(value, str) and value.strip():
            return value.strip()
    steps = record.get("modelSteps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, Mapping) and isinstance(step.get("model"), str) and step["model"].strip():
                return step["model"].strip()
    return ""


def _base_id(record: Mapping[str, Any]) -> str:
    msg = record.get("message")
    candidates = (
        record.get("id"),
        record.get("promptId"),
        msg.get("id") if isinstance(msg, Mapping) else None,
        record.get("type"),
    )
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "record"


def _args(raw: Any) -> Any:
    if isinstance(raw, str) and raw.strip()[:1] in ("{", "["):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def _message_to_events(msg: Mapping[str, Any], emit: Callable[..., None]) -> None:
    """Map one Kimi chat message (role + content parts + toolCalls) to blocks."""
    raw_role = str(msg.get("role") or "user")
    role = {
        "user": "user",
        "assistant": "assistant",
        "system": "system",
        "developer": "system",
        "meta": "system",
        "tool": "user",
        "function": "user",
    }.get(raw_role, "system")
    origin = msg.get("origin") if isinstance(msg.get("origin"), Mapping) else {}
    if origin.get("kind") == "injection":
        block = {"type": "meta", "raw_type": "injection", "visibility": "hidden"}
        if origin.get("variant"):
            block["variant"] = origin["variant"]
        emit(block, "system")
        return

    content = msg.get("content")
    if content is None:
        content = msg.get("text")
    parts = content if isinstance(content, list) else ([content] if content is not None else [])
    for raw_part in parts:
        if isinstance(raw_part, str):
            part: Mapping[str, Any] = {"type": "text", "text": raw_part}
        elif isinstance(raw_part, Mapping):
            part = raw_part
        else:
            emit({"type": "unknown", "raw_type": type(raw_part).__name__, "raw": raw_part}, role)
            continue
        ptype = str(part.get("type") or "")
        if ptype in ("", "text"):
            text = part.get("text")
            if not isinstance(text, str):
                inner = part.get("content")
                text = inner if isinstance(inner, str) else ""
            if not text:
                continue
            if role == "user" and text.lstrip().startswith("<system-reminder>"):
                emit({"type": "meta", "raw_type": "system-reminder", "visibility": "hidden"}, "system")
            else:
                emit({"type": "text", "text": text, "role": role}, role)
        elif ptype in ("thinking", "reasoning", "thought"):
            thought = part.get("thinking") or part.get("text") or part.get("reasoning")
            if isinstance(thought, str) and thought.strip():
                emit(
                    {"type": "thinking", "kind": "text", "text": thought,
                     "signature": part.get("signature"), "model": ""},
                    "assistant",
                )
        elif ptype in ("tool_use", "toolCall", "tool_call", "tool-call"):
            tool_input = part.get("input")
            if tool_input is None:
                tool_input = part.get("args", part.get("arguments"))
            emit(
                {"type": "tool_call",
                 "call_id": part.get("id") or part.get("tool_use_id") or part.get("toolCallId"),
                 "tool": part.get("name") or part.get("toolName") or part.get("tool"),
                 "origin_tool": "native",
                 "args": _args(tool_input)},
                "assistant",
            )
        elif ptype in ("tool_result", "toolResult", "tool-result"):
            emit(
                {"type": "tool_result",
                 "call_id": part.get("tool_use_id") or part.get("toolCallId") or part.get("id"),
                 "tool": part.get("name") or part.get("toolName"),
                 "ok": not bool(part.get("is_error")),
                 "output": part.get("content") if part.get("content") is not None else part.get("output")},
                "user",
            )
        elif ptype in ("image", "file", "document", "attachment"):
            emit(
                {"type": "attachment", "kind": ptype,
                 "name": part.get("name") or part.get("filename"),
                 "path": part.get("path"),
                 "mime": part.get("mime_type") or part.get("media_type")},
                role,
            )
        else:
            emit({"type": "unknown", "raw_type": ptype or "content", "raw": dict(part)}, role)

    for key in ("toolCalls", "tool_calls"):
        calls = msg.get(key)
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, Mapping):
                continue
            fn = call.get("function") if isinstance(call.get("function"), Mapping) else {}
            tool_input = call.get("input", call.get("arguments", fn.get("arguments")))
            emit(
                {"type": "tool_call",
                 "call_id": call.get("id") or call.get("toolCallId"),
                 "tool": call.get("name") or fn.get("name") or "tool",
                 "origin_tool": "native",
                 "args": _args(tool_input)},
                "assistant",
            )


def event_to_events(
    record: Mapping[str, Any],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    line_index: int = 0,
    fallback_ts: float = 0.0,
) -> list[ManifestEvent]:
    """Map one wire.jsonl record to ManifestEvents (never raises on odd shapes)."""
    if is_transplanted(record):
        return []
    rec = dict(record)
    rec_type = str(rec.get("type") or "")
    ts = _record_ts(rec)
    if ts is None:
        ts = fallback_ts
    base = _base_id(rec)
    model = _record_model(rec)
    events: list[ManifestEvent] = []
    part = 0

    def emit(block: dict[str, Any], role: str) -> None:
        nonlocal part
        ev_id = f"{line_index}:{base}" if part == 0 else f"{line_index}:{base}:{part}"
        events.append(
            make_envelope(
                id=ev_id,
                thread=thread,
                provider=provider,
                era=era,
                role=role,
                block=block,
                model=model,
                origin="native",
                ts=ts,
                validate=True,
            )
        )
        part += 1

    if rec_type == "context.append_message":
        msg = rec.get("message")
        if isinstance(msg, Mapping):
            _message_to_events(msg, emit)
        if not events:
            emit({"type": "meta", "raw_type": rec_type, "visibility": "hidden"}, "system")
        return events

    if rec_type == "turn.ended":
        error = rec.get("error")
        if error:
            message = error.get("message") if isinstance(error, Mapping) else str(error)
            block: dict[str, Any] = {
                "type": "notice",
                "level": "error",
                "message": message or "turn failed",
                "reason": rec.get("reason"),
            }
            if isinstance(error, Mapping) and error.get("code"):
                block["code"] = error.get("code")
            emit(block, "system")
        else:
            emit({"type": "meta", "raw_type": rec_type, "visibility": "hidden"}, "system")
        return events

    if rec_type in _HIDDEN_TYPES or rec_type.startswith("token_counting."):
        emit({"type": "meta", "raw_type": rec_type, "visibility": "hidden"}, "system")
        return events

    # Defensive: some future record may carry a message or a loop event with one.
    msg = rec.get("message")
    if isinstance(msg, Mapping):
        _message_to_events(msg, emit)
        if events:
            return events
    loop_event = rec.get("event")
    if isinstance(loop_event, Mapping) and isinstance(loop_event.get("message"), Mapping):
        _message_to_events(loop_event["message"], emit)
        if events:
            return events

    emit({"type": "unknown", "raw_kind": rec_type, "raw": rec}, "system")
    return events


def read_events(
    records: Iterable[Mapping[str, Any]],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    fallback_ts: float = 0.0,
) -> list[ManifestEvent]:
    """Map an in-memory record stream, carrying the model label forward."""
    events: list[ManifestEvent] = []
    current_model = ""
    for line_index, record in enumerate(records):
        model = _record_model(record)
        if model:
            current_model = model
        for event in event_to_events(
            record, thread=thread, provider=provider, era=era,
            line_index=line_index, fallback_ts=fallback_ts,
        ):
            if not event.model:
                event.model = current_model
            if isinstance(event.block, dict) and event.block.get("type") == "thinking":
                event.block["model"] = event.model
            events.append(event)
    return events


def read_new_lines(
    path: str | os.PathLike[str],
    *,
    thread: str,
    cursor: Mapping[str, Any] | None = None,
    provider: str = PROVIDER_ID,
    era: int = 0,
) -> tuple[list[ManifestEvent], dict[str, Any]]:
    """Read complete newline-delimited records after ``cursor`` (byte offset)."""
    p = Path(path)
    cur = dict(cursor) if isinstance(cursor, Mapping) else dict(_DEFAULT_CURSOR)
    cur.setdefault("model", "")
    if any(marker in p.name.lower() for marker in _SECRET_MARKERS):
        return [], cur

    try:
        st = os.stat(p)
    except FileNotFoundError:
        return [], cur

    inode = int(getattr(st, "st_ino", 0) or 0)
    size = int(st.st_size)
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
        return [], {"offset": offset, "inode": inode, "size": size,
                    "line_index": line_index, "model": current_model}

    with p.open("rb") as f:
        f.seek(offset)
        chunk = f.read(8 << 20)  # bounded: ingest loops chunk by chunk, saving the cursor each time
        if len(chunk) == 8 << 20 and b"\n" not in chunk:
            chunk += f.readline()

    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        return [], {"offset": offset, "inode": inode, "size": size,
                    "line_index": line_index, "model": current_model}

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
        for event in event_to_events(
            record, thread=thread, provider=provider, era=era,
            line_index=line_index, fallback_ts=float(st.st_mtime),
        ):
            if not event.model:
                event.model = current_model
            if isinstance(event.block, dict) and event.block.get("type") == "thinking":
                event.block["model"] = event.model
            events.append(event)
        line_index += 1

    return events, {"offset": new_offset, "inode": inode, "size": size,
                    "line_index": line_index, "model": current_model}
