"""Manifest reader for Mistral Vibe recovery journals (JSONL).

Vibe stores a session as ``~/.vibe/logs/session/unified/<sessionId>/journal/NNNN.jsonl``.
Each line is one recovery-journal record.  Chat turns are projected as
``projection_delta`` records whose ``append_entry`` operations carry the
canonical user/assistant entries; ``core_input`` and ``action_*`` records carry
the command and tool traffic.  Records are read incrementally with a
byte-offset cursor, exactly like the Copilot reader.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from manifest.envelope import ManifestEvent, make_envelope
from manifest.readers import is_transplanted

PROVIDER_ID = "vibe"
READER_VERSION = 1

_CHUNK = 8 << 20  # bounded read: ingest loops chunk by chunk, saving the cursor each time
_MS_THRESHOLD = 1e11  # epoch milliseconds are ~1e12, epoch seconds ~1e9


def _parse_ts(value: Any) -> float | None:
    """Parse an epoch number (seconds or milliseconds) or an ISO timestamp."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if abs(num) > _MS_THRESHOLD:
            num /= 1000.0
        return num
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            try:
                return _parse_ts(float(text))
            except ValueError:
                return None
    return None


def _as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _load_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _record_base(record: Mapping[str, Any], line_index: int) -> str:
    seq = record.get("sequence")
    if isinstance(seq, int) and not isinstance(seq, bool):
        return f"seq-{seq}"
    return f"line-{line_index}"


def _record_model(record: Mapping[str, Any]) -> str:
    payload = _as_mapping(record.get("payload"))
    session_api = _as_mapping(payload.get("session_api"))
    agent_config = _as_mapping(session_api.get("agent_config"))
    completion = _as_mapping(agent_config.get("completion"))
    model = completion.get("model")
    if isinstance(model, str) and model:
        return model
    for key in ("model", "model_name", "active_model"):
        value = payload.get(key) or record.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _record_ts(record: Mapping[str, Any]) -> float | None:
    payload = _as_mapping(record.get("payload"))
    determinism = _as_mapping(payload.get("determinism"))
    ts = _parse_ts(determinism.get("time_unix_ms"))
    if ts is not None:
        return ts
    ts = _parse_ts(record.get("timestamp") or record.get("createdAt") or payload.get("timestamp"))
    if ts is not None:
        return ts
    delta = payload.get("delta")
    if isinstance(delta, list):
        for op in delta:
            entry = _as_mapping(_as_mapping(op).get("entry"))
            ts = _parse_ts(entry.get("createdAt"))
            if ts is not None:
                return ts
    return None


def _role_for(role: Any, block_type: str) -> str:
    if block_type in ("tool_call", "tool_result"):
        return "assistant"
    text = str(role or "").lower()
    if text == "user":
        return "user"
    if text in ("assistant", "model"):
        return "assistant"
    if text in ("system", "meta", "developer"):
        return "system"
    if text in ("tool", "function"):
        return "assistant"
    return "assistant"


def _parse_args(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _result_output(value: Any) -> Any:
    if isinstance(value, Mapping):
        for key in ("content", "output", "result", "text"):
            if key in value:
                return _result_output(value[key])
        return dict(value)
    if isinstance(value, list):
        texts = [
            str(_as_mapping(part).get("text"))
            for part in value
            if _as_mapping(part).get("type") in ("text", "output_text") and _as_mapping(part).get("text")
        ]
        if texts:
            return "\n".join(texts)
        return value
    return value


def _tool_call_block(source: Mapping[str, Any]) -> dict[str, Any]:
    call_id = source.get("call_id") or source.get("callId") or source.get("toolCallId") or source.get("id")
    tool = source.get("tool") or source.get("toolName") or source.get("name")
    if not tool:
        fn = _as_mapping(source.get("function"))
        tool = fn.get("name")
    args = source.get("args")
    if args is None:
        args = source.get("arguments")
    if args is None:
        args = source.get("input")
    if args is None:
        args = _as_mapping(source.get("function")).get("arguments")
    return {
        "type": "tool_call",
        "call_id": call_id,
        "tool": tool,
        "origin_tool": "native",
        "args": _parse_args(args),
    }


def _tool_result_block(source: Mapping[str, Any]) -> dict[str, Any]:
    call_id = source.get("call_id") or source.get("callId") or source.get("toolCallId") or source.get("id")
    tool = source.get("tool") or source.get("toolName") or source.get("name")
    ok = source.get("ok")
    if ok is None:
        ok = source.get("success")
    if ok is None:
        ok = source.get("state") not in ("failed", "error")
    output = source.get("output")
    if output is None:
        output = source.get("content")
    if output is None:
        output = source.get("result")
    return {
        "type": "tool_result",
        "call_id": call_id,
        "tool": tool,
        "ok": bool(ok),
        "output": _result_output(output),
    }


def _part_to_block(part: Mapping[str, Any], *, model: str) -> tuple[dict[str, Any], str] | None:
    """Map one content part (or entry) to a canonical block + its role."""
    part = dict(part)
    ptype = str(part.get("type") or "").strip()
    if ptype in ("text", "input_text", "output_text"):
        text = part.get("text")
        text = text if isinstance(text, str) else ("" if text is None else str(text))
        return {"type": "text", "text": text, "role": "assistant"}, "assistant"
    if ptype in ("thinking", "reasoning", "reasoning_text", "thought"):
        text = part.get("text") or part.get("thinking") or part.get("reasoning")
        text = text if isinstance(text, str) else ("" if text is None else str(text))
        return {"type": "thinking", "kind": "text", "text": text, "signature": None, "model": model}, "assistant"
    if ptype in ("tool_call", "tool_use", "function_call", "tool_invocation", "tool_call_request"):
        return _tool_call_block(part), "assistant"
    if ptype in ("tool_result", "tool_response", "function_result", "tool_call_result"):
        return _tool_result_block(part), "assistant"
    if ptype in ("image", "image_url", "input_image"):
        return {"type": "attachment", "kind": "image", "raw": part}, "user"
    return {"type": "unknown", "raw_kind": ptype or "part", "raw": part}, "assistant"


def _entry_to_events(
    entry: Mapping[str, Any],
    *,
    thread: str,
    provider: str,
    era: int,
    fallback_base: str,
    model: str,
) -> list[ManifestEvent]:
    entry = dict(entry)
    base = entry.get("id")
    base = str(base) if isinstance(base, (str, int)) and str(base) else fallback_base
    ts = _parse_ts(entry.get("createdAt") or entry.get("timestamp"))
    role = entry.get("role")
    content = entry.get("content")
    if isinstance(content, str):
        parts: list[Any] = [{"type": "text", "text": content}]
    elif isinstance(content, list):
        parts = content
    elif entry.get("type") in ("tool_call", "tool_use", "tool_result"):
        parts = [entry]
    else:
        parts = []

    events: list[ManifestEvent] = []
    part_index = 0
    for part in parts:
        if not isinstance(part, Mapping):
            mapped = ({"type": "unknown", "raw_kind": type(part).__name__, "raw": part}, "assistant")
        else:
            mapped = _part_to_block(part, model=model)
        if mapped is None:
            continue
        block, part_role = mapped
        final_role = _role_for(role, str(block.get("type") or "")) if role else part_role
        if block.get("type") == "text":
            block["role"] = final_role
        events.append(
            make_envelope(
                id=f"{base}:{part_index}",
                thread=thread,
                provider=provider,
                era=era,
                role=final_role,
                block=block,
                model=model,
                origin="native",
                ts=ts if ts is not None else 0.0,
                validate=True,
            )
        )
        part_index += 1
    return events


def record_to_events(
    record: Mapping[str, Any],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    line_index: int = 0,
    model: str = "",
) -> list[ManifestEvent]:
    """Map one Vibe journal record to zero or more canonical manifest events."""
    events: list[ManifestEvent] = []
    if is_transplanted(record):
        return events
    if not isinstance(record, Mapping):
        return events
    rec = dict(record)
    rec_type = str(rec.get("type") or "")
    payload = _as_mapping(rec.get("payload"))
    base = _record_base(rec, line_index)
    ts = _record_ts(rec)
    part = 0

    def emit(block: dict[str, Any], role: str, *, at: float | None = None) -> None:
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
                ts=at if at is not None else (ts if ts is not None else 0.0),
                validate=True,
            )
        )
        part += 1

    def hidden_meta(raw_type: str, **fields: Any) -> None:
        block: dict[str, Any] = {"type": "meta", "raw_type": raw_type, "visibility": "hidden"}
        block.update(fields)
        emit(block, "system")

    if rec_type == "projection_delta":
        delta = payload.get("delta")
        if isinstance(delta, list):
            for op in delta:
                op = _as_mapping(op)
                if op.get("op") != "append_entry":
                    continue
                entry = op.get("entry")
                if not isinstance(entry, Mapping):
                    continue
                events.extend(
                    _entry_to_events(
                        entry,
                        thread=thread,
                        provider=provider,
                        era=era,
                        fallback_base=base,
                        model=model,
                    )
                )
        return events

    if rec_type == "core_input":
        command = _as_mapping(_as_mapping(payload.get("input")).get("command"))
        ctype = str(command.get("type") or "")
        if ctype == "user_message":
            # projection_delta already carries the canonical user entry
            return events
        if ctype == "completion_succeeded":
            return events
        if "tool" in ctype:
            if "result" in ctype or ctype.endswith("_result"):
                emit(_tool_result_block(command), "assistant")
            else:
                emit(_tool_call_block(command), "assistant")
            return events
        hidden_meta(f"core_input:{ctype}" if ctype else "core_input")
        return events

    if rec_type == "action_intent":
        kind = str(payload.get("kind") or "")
        request = _as_mapping(payload.get("request"))
        if kind == "completion":
            hidden_meta("action_intent:completion")
        elif request.get("tool") or request.get("tool_name") or request.get("name"):
            emit(_tool_call_block(request), "assistant")
        else:
            hidden_meta(f"action_intent:{kind}" if kind else "action_intent")
        return events

    if rec_type == "action_result":
        result = _as_mapping(payload.get("result"))
        rtype = str(result.get("type") or "")
        if "tool" in rtype:
            emit(_tool_result_block(result), "assistant")
        else:
            hidden_meta(f"action_result:{rtype}" if rtype else "action_result")
        return events

    if rec_type in ("command_reserved", "receipt_succeeded", "receipt_failed"):
        hidden_meta(rec_type)
        return events

    emit({"type": "unknown", "raw_kind": rec_type or "record", "raw": rec}, "system")
    return events


def read_events(
    records: Iterable[Mapping[str, Any]],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    model: str = "",
) -> list[ManifestEvent]:
    events: list[ManifestEvent] = []
    current_model = model
    for line_index, record in enumerate(records):
        if not isinstance(record, Mapping):
            continue
        record_model = _record_model(record)
        if record_model:
            current_model = record_model
        events.extend(
            record_to_events(
                record,
                thread=thread,
                provider=provider,
                era=era,
                line_index=line_index,
                model=current_model,
            )
        )
    return events


def _session_meta_event(
    path: Path,
    *,
    thread: str,
    provider: str,
    era: int,
) -> ManifestEvent | None:
    """Cheap hidden meta from the sibling meta.json / listing-summary.json."""
    session_dir = path.parent.parent
    meta = _load_json(session_dir / "meta.json")
    title = meta.get("title")
    environment = _as_mapping(meta.get("environment"))
    cwd = environment.get("working_directory") or meta.get("origin_directory")
    start = meta.get("start_time")
    if not title or not cwd:
        entry = _as_mapping(_load_json(session_dir / "listing-summary.json").get("entry"))
        session = _as_mapping(entry.get("session"))
        metadata = _as_mapping(entry.get("metadata"))
        title = title or session.get("title")
        cwd = cwd or metadata.get("cwd") or metadata.get("origin_cwd")
    if not title and not cwd:
        return None
    block: dict[str, Any] = {"type": "meta", "raw_type": "session_meta", "visibility": "hidden"}
    if isinstance(title, str) and title:
        block["title"] = title
    if isinstance(cwd, str) and cwd:
        block["cwd"] = cwd
    ts = _parse_ts(start)
    return make_envelope(
        id=f"{path.stem}:meta",
        thread=thread,
        provider=provider,
        era=era,
        role="system",
        block=block,
        origin="native",
        ts=ts if ts is not None else 0.0,
        validate=True,
    )


def read_new_lines(
    path: str | os.PathLike[str],
    *,
    thread: str,
    cursor: Mapping[str, Any] | None = None,
    provider: str = PROVIDER_ID,
    era: int = 0,
) -> tuple[list[ManifestEvent], dict[str, Any]]:
    """Read complete lines appended since *cursor*; return events and the new cursor."""
    p = Path(path)
    empty_cursor = {"offset": 0, "inode": 0, "size": 0, "line_index": 0, "model": ""}
    try:
        st = os.stat(p)
    except FileNotFoundError:
        cur = dict(cursor) if isinstance(cursor, Mapping) else dict(empty_cursor)
        cur.setdefault("model", "")
        return [], cur

    inode = int(getattr(st, "st_ino", 0) or 0)
    size = int(st.st_size)
    cur = dict(cursor) if isinstance(cursor, Mapping) else dict(empty_cursor)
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
        return [], {
            "offset": offset,
            "inode": inode,
            "size": size,
            "line_index": line_index,
            "model": current_model,
        }

    with p.open("rb") as f:
        f.seek(offset)
        chunk = f.read(_CHUNK)
        if len(chunk) == _CHUNK and b"\n" not in chunk:
            chunk += f.readline()

    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        return [], {
            "offset": offset,
            "inode": inode,
            "size": size,
            "line_index": line_index,
            "model": current_model,
        }

    complete = chunk[: last_nl + 1]
    new_offset = offset + len(complete)
    events: list[ManifestEvent] = []
    if offset == 0 and line_index == 0:
        meta_event = _session_meta_event(p, thread=thread, provider=provider, era=era)
        if meta_event is not None:
            events.append(meta_event)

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
        record_model = _record_model(record)
        if record_model:
            current_model = record_model
        events.extend(
            record_to_events(
                record,
                thread=thread,
                provider=provider,
                era=era,
                line_index=line_index,
                model=current_model,
            )
        )
        line_index += 1

    return events, {
        "offset": new_offset,
        "inode": inode,
        "size": size,
        "line_index": line_index,
        "model": current_model,
    }
