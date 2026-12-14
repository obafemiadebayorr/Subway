from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

from manifest.envelope import ManifestEvent, make_envelope
from manifest.readers import is_transplanted

PROVIDER_ID = Path(__file__).stem
READER_VERSION = 1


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


def _default_apple_log_path() -> Path:
    return Path.home() / ".apple_llm" / "history.jsonl"


def _apple_log_path_from_env() -> Path | None:
    v = os.environ.get("APPLE_LLM_LOG")
    if not v:
        return None
    try:
        return Path(v)
    except Exception:
        return Path(str(v))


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
    if is_transplanted(record):
        return events
    base = _base_id(record, line_index)
    part = 0

    # Each JSONL line = one session with two events: user (prompt) + assistant (reply or error)
    # Session/thread id = id; project = cwd
    prompt = record.get("prompt")
    reply = record.get("reply")
    err = record.get("error")

    # user message from prompt
    if isinstance(prompt, str):
        # The HUD appends the files it attached to the prompt text; emit them as
        # attachments, or a pasted screenshot arrives as a wall of paths and no image.
        from manifest import attach_section
        body, atts = attach_section.split(prompt)
        if atts:
            if body.strip():
                _emit(
                    events,
                    base=base,
                    part=part,
                    thread=thread,
                    provider=provider,
                    era=era,
                    role="user",
                    block={"type": "text", "text": body},
                    model=current_model,
                )
                part += 1
            for _path, _name in atts:
                _emit(
                    events,
                    base=base,
                    part=part,
                    thread=thread,
                    provider=provider,
                    era=era,
                    role="user",
                    block=attach_section.block(_path, thread),
                    model=current_model,
                )
                part += 1
        else:
            _emit(
                events,
                base=base,
                part=part,
                thread=thread,
                provider=provider,
                era=era,
                role="user",
                block={"type": "text", "text": prompt},
                model=current_model,
            )
            part += 1
    elif prompt is not None:
        # best effort
        _emit(
            events,
            base=base,
            part=part,
            thread=thread,
            provider=provider,
            era=era,
            role="user",
            block={"type": "text", "text": str(prompt)},
            model=current_model,
        )
        part += 1

    # assistant message: error event if error is set, else reply
    if err is not None and str(err) != "":
        _emit(
            events,
            base=base,
            part=part,
            thread=thread,
            provider=provider,
            era=era,
            role="assistant",
            block={"type": "error", "message": str(err)},
            model=current_model,
        )
        part += 1
    else:
        if isinstance(reply, str):
            if reply != "":
                _emit(
                    events,
                    base=base,
                    part=part,
                    thread=thread,
                    provider=provider,
                    era=era,
                    role="assistant",
                    block={"type": "text", "text": reply},
                    model=current_model,
                )
                part += 1
            else:
                _emit(
                    events,
                    base=base,
                    part=part,
                    thread=thread,
                    provider=provider,
                    era=era,
                    role="assistant",
                    block={"type": "text", "text": reply},
                    model=current_model,
                )
                part += 1
        elif reply is not None:
            _emit(
                events,
                base=base,
                part=part,
                thread=thread,
                provider=provider,
                era=era,
                role="assistant",
                block={"type": "text", "text": str(reply)},
                model=current_model,
            )
            part += 1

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
        if not isinstance(record, Mapping):
            continue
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