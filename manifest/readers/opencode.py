"""OpenCode SQLite manifest reader (Tasks 2.5 & 2.6).

Converts OpenCode SQLite rows (both modern ``message`` + ``part`` tables and
legacy ``session_message`` tables) into validated ``ManifestEvent`` envelopes
with deterministic IDs, and supports incremental cursor-based reading.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping

from manifest.blobs import put_blob
from manifest.envelope import ManifestEvent, VALID_ROLES, make_envelope
from manifest.readers import is_transplanted

PROVIDER_ID: str = Path(__file__).stem
READER_VERSION = 1


def _normalize_ts(raw: Any) -> float:
    """Normalize a timestamp value to Unix seconds (ms > 1e12 -> / 1000.0)."""
    if isinstance(raw, bool) or raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val < 0:
            return 0.0
        if val > 1e12:
            return val / 1000.0
        return val
    if isinstance(raw, str):
        try:
            return _normalize_ts(float(raw.strip()))
        except ValueError:
            return 0.0
    return 0.0


def _parse_json_maybe(raw: Any) -> Any:
    """Parse JSON if *raw* is a JSON-encoded object/array string; else return *raw*."""
    if not isinstance(raw, str):
        return raw
    stripped = raw.strip()
    if not stripped or stripped[0] not in "{[":
        return raw
    try:
        return json.loads(stripped)
    except Exception:
        return raw


def _deterministic_id(
    provider: str,
    session_id: str,
    row_id: str,
    part_id: str,
    index: int,
    suffix: str = "",
) -> str:
    """Return a deterministic event ID for idempotent replay deduplication."""
    key = f"{provider}|{session_id}|{row_id}|{part_id}|{index}|{suffix}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return f"ev_{digest}"


def _extract_ts(row: Mapping[str, Any], data_dict: Mapping[str, Any]) -> float:
    """Extract and normalize the best available timestamp from a row."""
    for candidate in (
        row.get("part_time_created"),
        row.get("time_created"),
        row.get("created_at"),
        row.get("ts"),
        data_dict.get("time_created"),
        data_dict.get("created_at"),
    ):
        ts = _normalize_ts(candidate)
        if ts > 0:
            return ts
    time_obj = data_dict.get("time")
    if isinstance(time_obj, Mapping):
        for key in ("created", "start", "completed"):
            ts = _normalize_ts(time_obj.get(key))
            if ts > 0:
                return ts
    return 0.0


_MAX_ROWS = 2000
_MAX_BYTES = 24 * 1024 * 1024  # per-read data budget so huge tool outputs cannot balloon memory


def _model_name(raw: Any) -> str:
    """Model id from a plain string or a ``{"id": ..}`` object."""
    if isinstance(raw, Mapping):
        raw = raw.get("id") or raw.get("modelID") or raw.get("name")
    return raw if isinstance(raw, str) else ""


def _tool_output(state: Mapping[str, Any]) -> Any:
    """Tool result payload: plain output, error, or joined text of a ``content`` list."""
    if "output" in state:
        return state.get("output")
    if "error" in state:
        return state.get("error")
    content = state.get("content")
    if isinstance(content, list):
        texts = [str(c.get("text")) for c in content if isinstance(c, Mapping) and c.get("type") == "text" and c.get("text") is not None]
        if texts and len(texts) == len(content):
            return "\n".join(texts)
    return content


def _file_specs(files: Any, *, role: str, thread: str) -> list[tuple[str, dict[str, Any], str]]:
    """Typed attachment blocks for a message's ``files`` list; bytes go to the blob store."""
    specs: list[tuple[str, dict[str, Any], str]] = []
    if not isinstance(files, list):
        return specs
    for i, f in enumerate(files):
        if not isinstance(f, Mapping):
            continue
        mime = str(f.get("mime") or "")
        name = f.get("name") if isinstance(f.get("name"), str) else None
        src = f.get("source")
        uri = src.get("uri") if isinstance(src, Mapping) else None
        block: dict[str, Any] = {
            "type": "attachment",
            "kind": "image" if mime.startswith("image/") else "file",
            "mime": mime,
            "name": name,
        }
        if isinstance(uri, str):
            block["uri"] = uri
        data = f.get("data")
        if isinstance(data, str) and data:
            try:
                ref = put_blob(thread, base64.b64decode(data, validate=False))
                block["size"] = ref["bytes"]
                block["blob"] = ref["blob"]
            except (binascii.Error, ValueError, OSError):
                pass
        specs.append((role, block, f"file{i}"))
    return specs


def _resolve_role(raw_role: Any, m_type: Any) -> str:
    """Resolve a canonical manifest role from row metadata."""
    if str(m_type or "").lower() == "compaction":
        return "system"
    for cand in (raw_role, m_type):
        if isinstance(cand, str) and cand in VALID_ROLES:
            return cand
    return "system"


def _part_to_block_specs(
    part: Any,
    *,
    default_role: str,
    model: str,
    index: int,
) -> list[tuple[str, dict[str, Any], str]]:
    """Convert a single native part into ``(role, block, id_suffix)`` tuples."""
    if isinstance(part, str):
        return [(default_role, {"type": "text", "text": part, "format": "markdown"}, "text")]

    if not isinstance(part, Mapping):
        return [
            (
                default_role,
                {"type": "unknown", "raw_kind": type(part).__name__, "raw": {"value": part}},
                "unknown",
            )
        ]

    ptype = part.get("type")

    if ptype == "text":
        text = str(part.get("text") or "")
        return [(default_role, {"type": "text", "text": text, "format": "markdown"}, "text")]

    if ptype == "reasoning":
        text = str(part.get("text") or "")
        sig = part.get("signature")
        return [
            (
                default_role,
                {
                    "type": "thinking",
                    "kind": "text",
                    "text": text,
                    "signature": sig if isinstance(sig, str) else None,
                    "model": model,
                },
                "thinking",
            )
        ]

    if ptype in ("tool", "tool-invocation", "tool_call"):
        call_id = str(
            part.get("callID")
            or part.get("call_id")
            or part.get("toolCallId")
            or part.get("id")
            or f"call_{index}"
        )
        tool_name = str(
            part.get("tool") or part.get("name") or part.get("toolName") or "tool"
        )
        state = part.get("state") if isinstance(part.get("state"), Mapping) else {}
        args = part.get("input")
        if args is None:
            args = part.get("arguments")
        if args is None:
            args = part.get("args")
        if args is None:
            args = state.get("input")
        if args is None:
            args = {}

        specs: list[tuple[str, dict[str, Any], str]] = [
            (
                default_role,
                {
                    "type": "tool_call",
                    "call_id": call_id,
                    "tool": tool_name,
                    "origin_tool": "native",
                    "args": args,
                },
                "tool_call",
            )
        ]

        has_result = (
            "output" in state
            or "error" in state
            or "content" in state
            or "output" in part
            or "result" in part
        )
        if has_result:
            status = str(state.get("status") or "").lower()
            ok = not (status in ("error", "failed") or state.get("error") is not None)
            if "output" in state or "error" in state or "content" in state:
                output = _tool_output(state)
            elif "output" in part:
                output = part.get("output")
            else:
                output = part.get("result")
            specs.append(
                (
                    default_role,
                    {
                        "type": "tool_result",
                        "call_id": call_id,
                        "tool": tool_name,
                        "ok": ok,
                        "output": output,
                    },
                    "tool_result",
                )
            )
        return specs

    if ptype == "compaction":
        payload = {k: v for k, v in part.items() if k != "type"}
        return [("system", {"type": "compact", **payload}, "compact")]

    raw_kind = str(ptype) if ptype is not None else "unknown"
    return [(default_role, {"type": "unknown", "raw_kind": raw_kind, "raw": dict(part)}, "unknown")]


def row_to_events(
    row: Mapping[str, Any],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    session_id: str = "",
) -> list[ManifestEvent]:
    """Convert a single OpenCode SQLite row into validated ``ManifestEvent``s."""
    parsed_data = _parse_json_maybe(row.get("data"))
    data_dict: Mapping[str, Any] = parsed_data if isinstance(parsed_data, Mapping) else {}
    if is_transplanted(row) or is_transplanted(data_dict):
        return []

    eff_session_id = str(session_id or row.get("session_id") or data_dict.get("sessionID") or "")
    row_id = str(row.get("message_id") or row.get("id") or row.get("rowid") or "")
    part_id = str(row.get("part_id") or "")

    m_type = row.get("m_type") or row.get("type") or data_dict.get("type")
    role = _resolve_role(row.get("role") or data_dict.get("role"), m_type)
    model = _model_name(
        row.get("model")
        or row.get("modelID")
        or data_dict.get("modelID")
        or data_dict.get("model")
    )
    ts = _extract_ts(row, data_dict)

    block_specs: list[tuple[str, dict[str, Any], str]] = []

    if "part_data" in row and row["part_data"] is not None:
        part_obj = _parse_json_maybe(row["part_data"])
        block_specs.extend(
            _part_to_block_specs(part_obj, default_role=role, model=model, index=0)
        )
    elif str(m_type or "").lower() == "compaction":
        raw_content = _parse_json_maybe(row.get("content"))
        if isinstance(raw_content, Mapping):
            payload = {k: v for k, v in raw_content.items() if k != "type"}
        elif isinstance(data_dict, Mapping) and data_dict:
            payload = {k: v for k, v in data_dict.items() if k != "type"}
        else:
            payload = {"raw": raw_content} if raw_content is not None else {}
        block_specs.append(("system", {"type": "compact", **payload}, "compact"))
    elif "parts" in row or "parts" in data_dict:
        parts_raw = row.get("parts") if "parts" in row else data_dict.get("parts")
        parts_list = _parse_json_maybe(parts_raw)
        if isinstance(parts_list, list):
            for idx, part in enumerate(parts_list):
                block_specs.extend(
                    _part_to_block_specs(part, default_role=role, model=model, index=idx)
                )
        else:
            block_specs.extend(
                _part_to_block_specs(parts_list, default_role=role, model=model, index=0)
            )
    elif "content" in row or "content" in data_dict:
        raw_content = row.get("content") if "content" in row else data_dict.get("content")
        parsed_content = _parse_json_maybe(raw_content)
        if isinstance(parsed_content, list):
            for idx, item in enumerate(parsed_content):
                block_specs.extend(
                    _part_to_block_specs(item, default_role=role, model=model, index=idx)
                )
        elif isinstance(parsed_content, str):
            block_specs.append(
                (role, {"type": "text", "text": parsed_content, "format": "markdown"}, "text")
            )
        elif isinstance(parsed_content, Mapping):
            if "type" in parsed_content:
                block_specs.extend(
                    _part_to_block_specs(parsed_content, default_role=role, model=model, index=0)
                )
            else:
                raw_kind = str(m_type) if m_type is not None else "unknown"
                block_specs.append(
                    (
                        role,
                        {"type": "unknown", "raw_kind": raw_kind, "raw": dict(parsed_content)},
                        "unknown",
                    )
                )
        else:
            raw_kind = str(m_type) if m_type is not None else type(parsed_content).__name__
            block_specs.append(
                (role, {"type": "unknown", "raw_kind": raw_kind, "raw": {"value": parsed_content}}, "unknown")
            )
    elif "text" in data_dict:
        block_specs.append(
            (role, {"type": "text", "text": str(data_dict.get("text") or ""), "format": "markdown"}, "text")
        )
    elif "seq" in row and m_type and data_dict and not any(k in data_dict for k in ("parts", "content", "summary")):
        # session_message bookkeeping rows (switches, idle markers): hidden meta, not unknown
        meta: dict[str, Any] = {"type": "meta", "raw_type": str(m_type), "visibility": "hidden"}
        for k, v in data_dict.items():
            if k != "time" and isinstance(v, (str, int, float, bool)):
                meta[k] = v
            elif k == "model":
                meta[k] = _model_name(v)
        block_specs.append(("system", meta, "meta"))
    else:
        raw_kind = str(m_type) if m_type is not None else "unknown"
        block_specs.append(
            (role, {"type": "unknown", "raw_kind": raw_kind, "raw": dict(row)}, "unknown")
        )

    if isinstance(data_dict.get("files"), list) and role == "user":
        block_specs.extend(_file_specs(data_dict["files"], role=role, thread=thread))

    # The HUD appends the files it attached to the prompt text; emit them as
    # attachments, or a pasted screenshot arrives as a wall of paths and no image.
    if role == "user":
        from manifest import attach_section
        expanded: list[tuple[str, dict[str, Any], str]] = []
        for ev_role, blk, sfx in block_specs:
            if ev_role == "user" and isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                body, atts = attach_section.split(blk["text"])
                if atts:
                    if body.strip():
                        expanded.append((ev_role, {**blk, "text": body}, sfx))
                    for ai, (_path, _name) in enumerate(atts):
                        expanded.append((ev_role, attach_section.block(_path, thread), f"{sfx}-att{ai}"))
                    continue
            expanded.append((ev_role, blk, sfx))
        block_specs = expanded

    events: list[ManifestEvent] = []
    for idx, (ev_role, block, suffix) in enumerate(block_specs):
        ev_id = _deterministic_id(provider, eff_session_id, row_id, part_id, idx, suffix)
        events.append(
            make_envelope(
                id=ev_id,
                thread=thread,
                provider=provider,
                model=model,
                origin="native",
                ts=ts,
                era=era,
                role=ev_role,
                block=block,
                validate=True,
            )
        )
    return events


def read_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    session_id: str = "",
) -> list[ManifestEvent]:
    """Convert an iterable of OpenCode row mappings into ``ManifestEvent``s."""
    events: list[ManifestEvent] = []
    for row in rows:
        events.extend(
            row_to_events(
                row,
                thread=thread,
                provider=provider,
                era=era,
                session_id=session_id,
            )
        )
    return events


def _open_ro(path_str: str) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path_str}?mode=ro", uri=True)
    try:
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    except sqlite3.OperationalError:  # WAL db without -shm access: read as a snapshot
        con.close()
        con = sqlite3.connect(f"file:{path_str}?immutable=1", uri=True)
    return con


def _bounded_fetch(con: sqlite3.Connection, sql: str, params: tuple, rowid_idx: int, table: str, where: str, wparams: tuple) -> tuple[list[tuple], bool]:
    """Fetch up to _MAX_ROWS rows / _MAX_BYTES of text; ``more`` is True only when rows really remain."""
    rows: list[tuple] = []
    size = 0
    cur = con.execute(sql, params)
    for row in cur:
        rows.append(row)
        size += sum(len(v) for v in row if isinstance(v, (str, bytes)))
        if len(rows) >= _MAX_ROWS or size >= _MAX_BYTES:
            break
    cur.close()
    if not rows:
        return rows, False
    last = int(rows[-1][rowid_idx])
    more = con.execute(f"SELECT 1 FROM {table} WHERE rowid > ?{where} LIMIT 1", (last, *wparams)).fetchone() is not None
    return rows, more


def read_new_rows(
    db_path: str | os.PathLike[str],
    *,
    thread: str,
    session_id: str = "",
    cursor: Mapping[str, Any] | None = None,
    provider: str = PROVIDER_ID,
    era: int = 0,
) -> tuple[list[ManifestEvent], dict[str, Any]]:
    """Incrementally read new SQLite rows past *cursor*.

    With a *session_id* only that session is read into *thread*. With none
    (the shared db case) every session is read and each lands in its own
    thread, named after its session id.
    """
    path_str = os.fspath(db_path)
    con = _open_ro(path_str)
    sess_where = " AND session_id = ?" if session_id else ""
    sess_params: tuple = (session_id,) if session_id else ()
    try:
        tables = {
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

        if "part" in tables and "message" in tables:
            last_part_rowid = int(
                (cursor or {}).get("last_part_rowid", (cursor or {}).get("last_rowid", 0))
            )
            p_where = " AND p.session_id = ?" if session_id else ""
            rows, more = _bounded_fetch(
                con,
                f"""
                SELECT p.rowid, p.id, p.message_id, p.session_id, p.time_created, p.data,
                       m.data, m.time_created
                FROM part p
                LEFT JOIN message m ON p.message_id = m.id
                WHERE p.rowid > ?{p_where}
                ORDER BY p.rowid ASC
                """,
                (last_part_rowid, *sess_params), 0, "part", sess_where, sess_params,
            )

            events: list[ManifestEvent] = []
            max_rowid = last_part_rowid
            for (p_rowid, p_id, m_id, s_id, p_ts, p_data, m_data, m_ts) in rows:
                max_rowid = max(max_rowid, int(p_rowid))
                row_dict: dict[str, Any] = {
                    "rowid": p_rowid,
                    "part_id": p_id,
                    "message_id": m_id,
                    "session_id": s_id,
                    "part_time_created": p_ts,
                    "time_created": m_ts if m_ts is not None else p_ts,
                    "part_data": p_data,
                    "data": m_data,
                }
                events.extend(
                    row_to_events(
                        row_dict,
                        thread=thread if session_id or not s_id else str(s_id),
                        provider=provider,
                        era=era,
                        session_id=session_id or str(s_id or ""),
                    )
                )
            new_cursor: dict[str, Any] = {
                "last_part_rowid": max_rowid,
                "last_rowid": max_rowid,
                "session_id": session_id,
            }
            if more:
                new_cursor["more"] = True
            return events, new_cursor

        if "session_message" in tables:
            last_rowid = int((cursor or {}).get("last_rowid", 0))
            col_names = [
                r[1] for r in con.execute("PRAGMA table_info(session_message)").fetchall()
            ]
            raw_rows, more = _bounded_fetch(
                con,
                f"SELECT rowid, * FROM session_message WHERE rowid > ?{sess_where} ORDER BY rowid ASC",
                (last_rowid, *sess_params), 0, "session_message", sess_where, sess_params,
            )

            events = []
            max_rowid = last_rowid
            for raw_row in raw_rows:
                rowid_val = int(raw_row[0])
                max_rowid = max(max_rowid, rowid_val)
                row_dict = {"rowid": rowid_val}
                for col_name, val in zip(col_names, raw_row[1:]):
                    row_dict[col_name] = val
                s_id = str(row_dict.get("session_id") or "")
                events.extend(
                    row_to_events(
                        row_dict,
                        thread=thread if session_id or not s_id else s_id,
                        provider=provider,
                        era=era,
                        session_id=session_id or s_id,
                    )
                )
            new_cursor = {"last_rowid": max_rowid, "session_id": session_id}
            if more:
                new_cursor["more"] = True
            return events, new_cursor

        base_rowid = int((cursor or {}).get("last_rowid", 0))
        return [], {"last_rowid": base_rowid, "session_id": session_id}
    finally:
        con.close()
