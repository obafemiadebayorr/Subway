from __future__ import annotations

import base64
import binascii
import json
import os
from pathlib import Path
from typing import Any, Iterable, Mapping

from manifest.blobs import put_blob
from manifest.envelope import ManifestEvent, make_envelope

PROVIDER_ID = Path(__file__).stem
READER_VERSION = 2


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
            elif isinstance(block, str) and block.strip():
                parts.append(block.strip())
        return "\n".join(parts).strip()
    if isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str):
            return text.strip()
    return ""


def _base_id(record: Mapping[str, Any], line_index: int) -> str:
    rid = record.get("id")
    if isinstance(rid, str) and rid:
        return rid
    return f"line-{line_index}"


def _emit(
    events: list[ManifestEvent],
    *,
    base: str,
    part: int,
    thread: str,
    provider: str,
    era: int,
    role: str,
    block: dict[str, Any],
    model: str = "",
) -> None:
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
            validate=True,
        )
    )


def record_to_events(
    record: Mapping[str, Any],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    session_id: str = "",
    line_index: int = 0,
    current_model: str = "",
) -> list[ManifestEvent]:
    events: list[ManifestEvent] = []
    if record.get("subwayTransplant"):
        return events
    base = _base_id(record, line_index)
    part = 0
    rec_type = str(record.get("type") or "")
    role_default = "system"

    if rec_type == "message":
        msg = record.get("message") if isinstance(record.get("message"), dict) else {}
        if msg.get("subwayTransplant") or msg.get("subwaySourceProvider"):
            return events
        msg_role = str(msg.get("role") or "")

        if msg_role == "user":
            content = msg.get("content")
            blocks = content if isinstance(content, list) else ([{"type": "text", "text": content}] if isinstance(content, str) else [])
            # The HUD appends the files it attached to the prompt text; emit them as
            # attachments, or a pasted screenshot arrives as a wall of paths and no image.
            from manifest import attach_section
            def _emit_user_text(text: str) -> None:
                nonlocal part
                body, atts = attach_section.split(text)
                if not atts:
                    _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                          role="user", block={"type": "text", "text": text}, model=current_model)
                    part += 1
                    return
                if body.strip():
                    _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                          role="user", block={"type": "text", "text": body}, model=current_model)
                    part += 1
                for _path, _name in atts:
                    _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                          role="user", block=attach_section.block(_path, thread), model=current_model)
                    part += 1
            emitted = False
            for b in blocks:
                if isinstance(b, dict):
                    btype = b.get("type")
                    if btype in (None, "text"):
                        text = b.get("text")
                        if isinstance(text, str) and text != "":
                            _emit_user_text(text)
                            emitted = True
                    elif btype == "image":
                        # move image bytes to blob store
                        src = b.get("source") if isinstance(b.get("source"), dict) else {}
                        data = src.get("data")
                        mime = src.get("mimeType") or src.get("media_type") or src.get("mime") or "image/png"
                        if src.get("type") == "base64" and isinstance(data, str):
                            try:
                                raw = base64.b64decode(data, validate=False)
                            except Exception:
                                raw = None
                        elif isinstance(data, (bytes, bytearray)):
                            raw = bytes(data)
                        else:
                            raw = None
                        if raw is not None:
                            ref = put_blob(thread, raw)
                            _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                                  role="user", block={"type": "attachment", "kind": "image", "mime": str(mime), "size": ref["bytes"], "blob": ref["blob"]}, model=current_model)
                        else:
                            _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                                  role="user", block={"type": "attachment", "kind": "image", "mime": str(mime), "size": 0, "blob": ""}, model=current_model)
                        part += 1
                        emitted = True
                    else:
                        _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                              role="user", block={"type": "unknown", "raw_kind": str(btype), "raw": dict(b)}, model=current_model)
                        part += 1
                        emitted = True
                elif isinstance(b, str) and b != "":
                    _emit_user_text(b)
                    emitted = True
            if not emitted:
                text = _content_text(content)
                if text:
                    _emit_user_text(text)
            return events

        if msg_role == "assistant":
            content = msg.get("content")
            blocks = content if isinstance(content, list) else []
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                btype = b.get("type")
                if btype == "text":
                    text = b.get("text")
                    if isinstance(text, str):
                        _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                              role="assistant", block={"type": "text", "text": text}, model=current_model)
                        part += 1
                elif btype == "thinking":
                    thinking_text = b.get("thinking")
                    if not isinstance(thinking_text, str):
                        thinking_text = b.get("text")
                    if not isinstance(thinking_text, str):
                        thinking_text = ""
                    sig = b.get("thinkingSignature")
                    if sig is None:
                        sig = b.get("signature")
                    dur = b.get("durationMs")
                    if dur is None:
                        dur = b.get("duration_ms")
                    block = {
                        "type": "thinking",
                        "kind": "text",
                        "text": thinking_text,
                        "duration_ms": dur,
                        "signature": sig,
                        "model": current_model,
                    }
                    _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                          role="assistant", block=block, model=current_model)
                    part += 1
                elif btype == "toolCall":
                    block = {
                        "type": "tool_call",
                        "call_id": b.get("id") or b.get("toolCallId") or "",
                        "tool": b.get("name") or "",
                        "origin_tool": "native",
                        "args": b.get("arguments") if b.get("arguments") is not None else b.get("args"),
                    }
                    _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                          role="assistant", block=block, model=current_model)
                    part += 1
                else:
                    _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                          role="assistant", block={"type": "unknown", "raw_kind": str(btype), "raw": dict(b)}, model=current_model)
                    part += 1

            stop_reason = msg.get("stopReason")
            error_message = msg.get("errorMessage")
            has_error = stop_reason in ("error", "aborted") or error_message
            if has_error and (stop_reason in ("error", "aborted") or bool(error_message)):
                _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                      role="assistant",
                      block={"type": "error", "stop_reason": stop_reason, "message": error_message},
                      model=current_model)
                part += 1
            return events

        if msg_role == "toolResult":
            call_id = msg.get("toolCallId") or msg.get("tool_call_id") or ""
            tool_name = msg.get("toolName") or msg.get("tool") or ""
            is_error = bool(msg.get("isError"))
            output = _content_text(msg.get("content"))
            _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                  role="assistant",
                  block={"type": "tool_result", "call_id": call_id, "tool": tool_name, "ok": not is_error, "output": output},
                  model=current_model)
            part += 1
            details = msg.get("details") if isinstance(msg.get("details"), dict) else {}
            diff = details.get("diff") if details.get("diff") is not None else details.get("patch")
            if isinstance(diff, str) and diff != "":
                path = details.get("path") or details.get("file") or msg.get("path") or ""
                _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                      role="assistant",
                      block={"type": "edit", "path": str(path), "op": "edit", "diff": diff},
                      model=current_model)
                part += 1
            return events

        if msg_role == "system":
            text = _content_text(msg.get("content"))
            blk = {"type": "system", "text": text, "role": "system"}
            _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                  role="system", block=blk, model=current_model)
            return events

        # unknown message role
        _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
              role=role_default, block={"type": "unknown", "raw_kind": f"message:{msg_role}", "raw": dict(record)})
        return events

    if rec_type in ("model_change", "thinking_level_change"):
        block = {"type": "config_change", "kind": rec_type}
        for k in ("model", "thinkingLevel", "thinking_level"):
            if k in record:
                block[k] = record.get(k)
        _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
              role="system", block=block, model=current_model)
        return events

    if rec_type in ("compaction", "summary"):
        summary = record.get("summary")
        if summary is None:
            summary = record.get("content")
        if not isinstance(summary, str):
            summary = _content_text(summary)
        _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
              role="system", block={"type": "compact", "kind": rec_type, "summary": summary}, model=current_model)
        return events

    if rec_type == "session":
        block = {"type": "session_meta"}
        for k, v in record.items():
            if k == "type":
                continue
            block[k] = v
        _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
              role="system", block=block, model=current_model)
        return events

    if rec_type == "custom_message":
        payload = record.get("message") if isinstance(record.get("message"), dict) else {}
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else payload
        custom_type = str(payload.get("customType") or payload.get("custom_type") or record.get("customType") or record.get("custom_type") or "")
        text = ""
        for k in ("text", "message", "content"):
            v = payload.get(k) if isinstance(payload.get(k), str) else record.get(k)
            if isinstance(v, str):
                text = v
                break
        blk = {"type": "text", "text": text, "custom_type": custom_type}
        _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
              role="user", block=blk, model=current_model)
        return events

    if rec_type in ("context_edit", "session_info", "custom"):
        blk = {"type": "meta", "raw_type": str(rec_type), "visibility": "hidden"}
        if rec_type == "context_edit":
            for k in ("omittedIds", "omit", "targetId", "action", "op"):
                v = record.get(k)
                if isinstance(v, (str, int, float, bool, list)):
                    blk[k] = v
            data = record.get("data") if isinstance(record.get("data"), dict) else {}
            if isinstance(data.get("omittedIds"), list):
                blk["omittedIds"] = data["omittedIds"]
        elif rec_type == "session_info":
            for k, v in record.items():
                if k == "type":
                    continue
                if isinstance(v, (str, int, float, bool)):
                    blk[k] = v
        _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
              role="system", block=blk, model=current_model)
        return events

    _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
          role="system", block={"type": "unknown", "raw_kind": str(rec_type), "raw": dict(record)}, model=current_model)
    return events


def read_records(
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
        if rec_type == "model_change":
            model = record.get("model")
            if isinstance(model, str) and model:
                current_model = model
        events.extend(
            record_to_events(
                record,
                thread=thread,
                provider=provider,
                era=era,
                session_id=session_id,
                line_index=line_index,
                current_model=current_model,
            )
        )
    return events


def _empty_cursor(*, model: str = "") -> dict[str, Any]:
    return {"offset": 0, "inode": 0, "size": 0, "line_index": 0, "model": model}


def read_new_bytes(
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
        cur = dict(cursor) if isinstance(cursor, Mapping) else _empty_cursor()
        cur.setdefault("model", "")
        return [], cur

    inode = int(getattr(st, "st_ino", 0) or 0)
    size = int(st.st_size)
    cur = dict(cursor) if isinstance(cursor, Mapping) else _empty_cursor()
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

    # only complete \n-terminated lines
    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        return [], {"offset": offset, "inode": inode, "size": size, "line_index": line_index, "model": current_model}

    complete = chunk[: last_nl + 1]
    new_offset = offset + len(complete)
    active_ids: set[str] | None = None
    all_complete = p.read_bytes().splitlines()
    all_records: list[dict[str, Any]] = []
    for raw in all_complete:
        try:
            record = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(record, dict):
            all_records.append(record)
    identified = [
        record for record in all_records
        if record.get("id") is not None and "parentId" in record
    ]
    if identified:
        by_id = {str(record["id"]): record for record in identified}
        head: Mapping[str, Any] | None = None
        for record in reversed(identified):
            if str(record.get("type") or "") == "message":
                head = record
                break
        if head is not None:
            active_ids = set()
            current: Mapping[str, Any] | None = head
            while current is not None:
                record_id = str(current.get("id"))
                if record_id in active_ids:
                    break
                active_ids.add(record_id)
                parent_id = current.get("parentId")
                current = by_id.get(str(parent_id)) if parent_id is not None else None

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
        if active_ids is not None and record.get("id") is not None and str(record["id"]) not in active_ids:
            line_index += 1
            continue
        rec_type = str(record.get("type") or "")
        if rec_type == "model_change":
            model = record.get("model")
            if isinstance(model, str) and model:
                current_model = model
        events.extend(
            record_to_events(
                record,
                thread=thread,
                provider=provider,
                era=era,
                line_index=line_index,
                current_model=current_model,
            )
        )
        line_index += 1

    return events, {"offset": new_offset, "inode": inode, "size": size, "line_index": line_index, "model": current_model}
