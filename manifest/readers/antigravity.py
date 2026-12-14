"""Manifest reader for Antigravity steps/rows."""

from __future__ import annotations

import json
import os
import re
import sqlite3

from manifest.readers._sqlite import open_ro
from pathlib import Path
from typing import Any, Iterable, Mapping

from manifest.envelope import ManifestEvent, make_envelope
from manifest.readers import is_transplanted

PROVIDER_ID = Path(__file__).stem
READER_VERSION = 5
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)

_USER_TYPES = {"user", "user_input", "USER_INPUT"}
_ASSISTANT_TYPES = {"assistant", "reply", "planner_response", "PLANNER_RESPONSE"}
_TOOL_CALL_TYPES = {"tool_call", "TOOL_CALL", "132", 132}
_TOOL_RESULT_TYPES = {"tool_result", "TOOL_RESULT"}
_COMPACTION_TYPES = {"compaction", "compact_boundary", "COMPACTION"}


def _step_type(step: Mapping[str, Any]) -> Any:
    if "step_type" in step:
        return step.get("step_type")
    if "type" in step:
        return step.get("type")
    return step.get("type")


def _val(step: Mapping[str, Any], *names: str) -> Any:
    for n in names:
        if n in step and step.get(n) is not None:
            return step.get(n)
    return None


def _ts(step: Mapping[str, Any]) -> float | None:
    v = _val(step, "ts", "timestamp", "created_at", "last_step_created_at")
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return v  # type: ignore[return-value]


def _make(thread, provider, block, *, role, era, session_id, id_str, step_index, part, ts=None, model=""):
    ev_id = f"{id_str}-p{part}" if part > 0 else id_str
    # deterministic: include part always for uniqueness but spec says + part index
    ev_id = f"{id_str}-p{part}"
    return make_envelope(
        thread=thread,
        provider=provider,
        block=block,
        id=ev_id,
        origin="native",
        role=role,
        era=era,
        ts=ts,
        model=model,
        validate=True,
    )


def step_to_events(step: Mapping[str, Any], *, thread: str, provider: str = PROVIDER_ID, era: int = 0, session_id: str = "", step_index: int = 0) -> list[ManifestEvent]:
    if is_transplanted(step):
        return []
    step = dict(step) if not isinstance(step, dict) else step
    sid = step.get("id") or f"step-{step_index}"
    base_id = f"{sid}"
    st = _step_type(step)
    # normalize
    st_norm = st
    if isinstance(st, str):
        st_norm = st
    role_step = step.get("role")
    ts = _ts(step)
    model = step.get("model", "") or ""

    events: list[ManifestEvent] = []
    part = 0

    is_user = st in _USER_TYPES or role_step == "user"
    is_assistant = st in _ASSISTANT_TYPES or role_step == "assistant"
    is_tool_result = st in _TOOL_RESULT_TYPES
    is_tool_call = (st in _TOOL_CALL_TYPES or (("tool_name" in step or "tool" in step) and not is_tool_result))
    is_compaction = st in _COMPACTION_TYPES

    if is_user:
        text = _val(step, "text", "content", "response")
        # The HUD appends the files it attached to the prompt text; emit them as
        # attachments, or a pasted screenshot arrives as a wall of paths and no image.
        from manifest import attach_section
        stext = text if isinstance(text, str) else ""
        _m = _USER_REQ_RE.search(stext)
        if _m:
            stext = _m.group(1)
        body, atts = attach_section.split(stext)
        if atts:
            if body.strip():
                block = {"type": "text", "text": body, "format": "markdown"}
                events.append(_make(thread, provider, block, role="user", era=era, session_id=session_id, id_str=base_id, step_index=step_index, part=part, ts=ts, model=model))
                part += 1
            for _path, _name in atts:
                events.append(_make(thread, provider, attach_section.block(_path, thread), role="user", era=era, session_id=session_id, id_str=base_id, step_index=step_index, part=part, ts=ts, model=model))
                part += 1
        else:
            block = {"type": "text", "text": stext if text is not None else "", "format": "markdown"}
            events.append(_make(thread, provider, block, role="user", era=era, session_id=session_id, id_str=base_id, step_index=step_index, part=part, ts=ts, model=model))
            part += 1
    elif is_assistant:
        # thinking
        thinking = _val(step, "thinking", "P_REPLY_THINKING", "thought")
        signature = _val(step, "signature", "P_REPLY_SIGNATURE")
        duration_ms = _val(step, "duration_ms")
        if thinking is not None and str(thinking).strip() != "":
            block = {
                "type": "thinking",
                "kind": "text",
                "text": thinking,
                "signature": signature,
                "duration_ms": duration_ms,
                "model": model or step.get("model", "") or "",
            }
            events.append(_make(thread, provider, block, role="assistant", era=era, session_id=session_id, id_str=base_id, step_index=step_index, part=part, ts=ts, model=model))
            part += 1
        text = _val(step, "text", "response", "content")
        if text is not None and str(text).strip() != "" or (text is not None and text != ""):
            # emit if present (even empty? spec says if reply text present)
            if _val(step, "text", "response", "content") is not None:
                block = {"type": "text", "text": text, "format": "markdown"}
                events.append(_make(thread, provider, block, role="assistant", era=era, session_id=session_id, id_str=base_id, step_index=step_index, part=part, ts=ts, model=model))
                part += 1
    elif is_tool_call:
        call_id = _val(step, "call_id", "id") or step.get("call_id")
        if call_id is None:
            call_id = f"{base_id}-call"
        tool = _val(step, "tool_name", "tool", "name") or ""
        args = _val(step, "args", "arguments", "tool_input") or {}
        if not isinstance(args, dict):
            args = {} if args is None else {"value": args}
        block = {"type": "tool_call", "call_id": call_id, "tool": tool, "origin_tool": "native", "args": args}
        events.append(_make(thread, provider, block, role="assistant", era=era, session_id=session_id, id_str=base_id, step_index=step_index, part=part, ts=ts, model=model))
        part += 1
        # result present?
        result = _val(step, "result", "output", "exit_code")
        output = _val(step, "output", "result")
        exit_code = _val(step, "exit_code")
        ok = _val(step, "ok")
        has_result = ("result" in step) or ("output" in step) or ("exit_code" in step)
        if has_result:
            if isinstance(output, dict):
                exit_code = output.get("exit_code", exit_code)
                ok = output.get("ok", ok)
                output = output.get("output", output)
            if ok is None:
                ok = True if (exit_code is None or exit_code == 0) else False
            block = {"type": "tool_result", "call_id": call_id, "tool": tool, "ok": ok, "output": output, "exit_code": exit_code}
            events.append(_make(thread, provider, block, role="assistant", era=era, session_id=session_id, id_str=base_id, step_index=step_index, part=part, ts=ts, model=model))
            part += 1
    elif is_tool_result:
        call_id = _val(step, "call_id") or f"{base_id}-call"
        tool = _val(step, "tool", "tool_name", "name") or ""
        output = _val(step, "output", "result")
        exit_code = _val(step, "exit_code")
        ok = _val(step, "ok")
        if ok is None:
            ok = True if (exit_code is None or exit_code == 0) else False
        block = {"type": "tool_result", "call_id": call_id, "tool": tool, "ok": ok, "output": output, "exit_code": exit_code}
        events.append(_make(thread, provider, block, role="system", era=era, session_id=session_id, id_str=base_id, step_index=step_index, part=part, ts=ts, model=model))
        part += 1
    elif is_compaction:
        subtype = _val(step, "subtype") or "auto"
        summary = _val(step, "summary") or ""
        block = {"type": "compact", "subtype": subtype, "summary": summary}
        events.append(_make(thread, provider, block, role="system", era=era, session_id=session_id, id_str=base_id, step_index=step_index, part=part, ts=ts, model=model))
        part += 1
    else:
        block = {"type": "unknown", "raw_kind": str(st), "raw": dict(step)}
        events.append(_make(thread, provider, block, role="system", era=era, session_id=session_id, id_str=base_id, step_index=step_index, part=part, ts=ts, model=model))
        part += 1

    if not events:
        # safety: never drop
        block = {"type": "unknown", "raw_kind": str(st), "raw": dict(step)}
        events.append(_make(thread, provider, block, role="system", era=era, session_id=session_id, id_str=base_id, step_index=step_index, part=part, ts=ts, model=model))

    return events


def read_steps(steps: Iterable[Mapping[str, Any]], *, thread: str, provider: str = PROVIDER_ID, era: int = 0, session_id: str = "") -> list[ManifestEvent]:
    out: list[ManifestEvent] = []
    for i, s in enumerate(steps):
        out.extend(step_to_events(s, thread=thread, provider=provider, era=era, session_id=session_id, step_index=i))
    return out


def _row_to_step(colnames: list[str], rec_in: dict[str, Any]) -> dict[str, Any]:
    rec = dict(rec_in)
    # JSON payload column
    for key in ("payload", "data", "json", "content_json"):
        if key in rec and isinstance(rec[key], str):
            try:
                parsed = json.loads(rec[key])
                if isinstance(parsed, dict):
                    merged = dict(parsed)
                    # preserve structured cols override
                    for k, v in rec.items():
                        if k != key and v is not None:
                            merged.setdefault(k, v)
                    rec = merged
                    break
            except (json.JSONDecodeError, TypeError):
                pass
    # map common structured columns
    if "step_type" not in rec and "type" not in rec:
        if "step_type" in rec:
            pass
    # normalize types
    out = {}
    for k, v in rec.items():
        out[k] = {"bytes": len(v)} if isinstance(v, (bytes, bytearray, memoryview)) else v  # BLOB cols broke JSON
    if "rowid" in out:
        del out["rowid"]
    return out



# --- protobuf step_payload decoding (conversation dbs store content as wire-format blobs) ---

def _pb_collect(b: bytes) -> list[tuple[int, int, Any]] | None:
    out: list[tuple[int, int, Any]] = []
    i, n = 0, len(b)
    while i < n:
        tag = shift = 0
        while True:
            if i >= n or shift > 63:
                return None
            x = b[i]
            i += 1
            tag |= (x & 0x7F) << shift
            shift += 7
            if x < 0x80:
                break
        f, w = tag >> 3, tag & 7
        if f == 0:
            return None
        if w == 0:
            v = shift = 0
            while True:
                if i >= n or shift > 63:
                    return None
                x = b[i]
                i += 1
                v |= (x & 0x7F) << shift
                shift += 7
                if x < 0x80:
                    break
        elif w == 2:
            ln = shift = 0
            while True:
                if i >= n or shift > 63:
                    return None
                x = b[i]
                i += 1
                ln |= (x & 0x7F) << shift
                shift += 7
                if x < 0x80:
                    break
            if i + ln > n:
                return None
            v = b[i:i + ln]
            i += ln
        elif w == 1:
            v, i = b[i:i + 8], i + 8
        elif w == 5:
            v, i = b[i:i + 4], i + 4
        else:
            return None
        out.append((f, w, v))
    return out


def _pb_fields(b: Any) -> dict[int, list[Any]]:
    """Field number -> list of values for one message (empty when *b* is not a message)."""
    res: dict[int, list[Any]] = {}
    for f, _w, v in (_pb_collect(b) if isinstance(b, (bytes, bytearray)) else None) or []:
        res.setdefault(f, []).append(v)
    return res


def _pb_text(v: Any, depth: int = 2) -> str:
    """Text of a length-delimited value: utf-8 string, or the first string nested inside a wrapper message."""
    if not isinstance(v, (bytes, bytearray)) or not v:
        return ""
    try:
        t = bytes(v).decode("utf-8")
        if t.isprintable() or "\n" in t or "\t" in t:
            return t
    except UnicodeDecodeError:
        pass
    if depth > 0:
        for _f, w, sv in _pb_collect(bytes(v)) or []:
            if w == 2:
                t = _pb_text(sv, depth - 1)
                if t:
                    return t
    return ""


def _pb_ts(msg: Any) -> float | None:
    f = _pb_fields(msg)
    if not f.get(1) or not isinstance(f[1][0], int):
        return None
    ns = f.get(2, [0])[0]
    return float(f[1][0]) + (ns / 1e9 if isinstance(ns, int) else 0.0)


def _json_args(raw: str) -> dict[str, Any]:
    try:
        o = json.loads(raw)
    except (ValueError, TypeError):
        return {"value": raw} if raw else {}
    return o if isinstance(o, dict) else {"value": o}


def payload_to_events(payload: bytes, *, rid: int, thread: str, provider: str = PROVIDER_ID, era: int = 0, session_id: str = "") -> list[ManifestEvent]:
    """Typed events from one ``steps.step_payload`` protobuf blob; [] when nothing is recognised."""
    top = _pb_fields(payload)
    if not top:
        return []
    meta = _pb_fields((top.get(5) or [b""])[0])
    ts = _pb_ts((meta.get(1) or [b""])[0])
    base = f"row-{rid}"
    evs: list[ManifestEvent] = []

    def add(block: dict[str, Any], role: str) -> None:
        evs.append(_make(thread, provider, block, role=role, era=era, session_id=session_id, id_str=base, step_index=rid, part=len(evs), ts=ts))

    if top.get(19):  # user input
        f = _pb_fields(top[19][0])
        text = _pb_text((f.get(2) or [b""])[0], depth=4)
        if not text.strip() and f.get(3):  # 19/3 wraps the text one message deeper (field 1)
            text = _pb_text((_pb_fields(f[3][0]).get(1) or f[3])[0], depth=4)
        if text.strip():
            add({"type": "text", "text": text, "format": "markdown"}, "user")
    elif top.get(20):  # planner response: thinking, text, tool calls
        f = _pb_fields(top[20][0])
        thinking = _pb_text((f.get(3) or [b""])[0])
        text = _pb_text((f.get(8) or f.get(1) or [b""])[0])
        if thinking.strip():
            add({"type": "thinking", "kind": "text", "text": thinking, "signature": None, "model": ""}, "assistant")
        for call in f.get(7, []):
            cf = _pb_fields(call)
            name = _pb_text((cf.get(2) or [b""])[0])
            if not name:
                continue
            cid = _pb_text((cf.get(1) or [b""])[0]) or f"{base}-call{len(evs)}"
            add({"type": "tool_call", "call_id": cid, "tool": name, "origin_tool": "native", "args": _json_args(_pb_text((cf.get(3) or [b""])[0]))}, "assistant")
        if text.strip():
            add({"type": "text", "text": text, "format": "markdown"}, "assistant")
    elif top.get(114):  # injected system message
        f = _pb_fields(top[114][0])
        text = _pb_text((f.get(1) or [b""])[0])
        if text.strip():
            add({"type": "text", "text": text, "format": "markdown"}, "system")
    elif top.get(140) or top.get(31):  # tool execution result
        call = _pb_fields((meta.get(4) or [b""])[0])
        cid = _pb_text((call.get(1) or [b""])[0]) or f"{base}-call"
        name = _pb_text((call.get(2) or [b""])[0])
        err = _pb_text((_pb_fields((top.get(31) or [b""])[0]).get(2) or [b""])[0])
        out = _pb_text((_pb_fields((top.get(140) or [b""])[0]).get(2) or [b""])[0])
        add({"type": "tool_result", "call_id": cid, "tool": name, "ok": not err, "output": err or out, "exit_code": None}, "system")
    elif top.get(24):  # error step
        text = _pb_text((_pb_fields(top[24][0]).get(3) or [b""])[0])
        if text.strip():
            add({"type": "text", "text": text, "format": "markdown"}, "system")
    rest = [k for k in top if k not in (1, 4, 5)]  # IDE layout: a typed field per tool (21 -> 28, 5 -> 10 ...), or none when stripped
    call = _pb_fields((meta.get(4) or [b""])[0]) if not evs else {}
    body = _pb_text(top[rest[0]][0], depth=4) if not evs and rest else ""
    if call.get(2) and rest:
        add({"type": "tool_result", "call_id": _pb_text(call.get(1, [b""])[0]) or f"{base}-call", "tool": _pb_text(call[2][0]), "ok": True, "output": body, "exit_code": None}, "system")
    elif call.get(2):
        add({"type": "tool_call", "call_id": _pb_text(call.get(1, [b""])[0]) or f"{base}-call", "tool": _pb_text(call[2][0]), "origin_tool": "native", "args": _json_args(_pb_text(call.get(3, [b""])[0]))}, "assistant")
    elif body.strip():
        add({"type": "text", "text": body, "format": "markdown"}, "system")
    elif not evs:  # bookkeeping (23, 98, 99 ...) or a stripped step with no call
        add({"type": "meta", "raw_type": str((top.get(1) or [""])[0]), "visibility": "hidden"}, "system")
    return evs


_MAX_ROWS = 2000


def read_new_rows(db_path, *, thread: str, cursor: Mapping[str, Any] | None = None, session_id: str = "", provider: str = PROVIDER_ID, era: int = 0) -> tuple[list[ManifestEvent], dict[str, Any]]:
    last_rowid = 0
    if cursor and isinstance(cursor, Mapping):
        last_rowid = int(cursor.get("last_rowid", 0) or 0)

    con = open_ro(db_path)
    try:
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    except sqlite3.OperationalError:  # WAL db without -shm access: read the file as a snapshot
        con.close()
        con = sqlite3.connect(f"file:{db_path}?immutable=1", uri=True)
    try:
        # inspect
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        if "steps" not in tables:
            return ([], {"last_rowid": last_rowid})
        cols = [r[1] for r in con.execute("PRAGMA table_info(steps)").fetchall()]
        has_session = "session_id" in cols
        # determine rowid availability
        query = "SELECT rowid, * FROM steps"
        conditions = ["rowid > ?"]
        params: list[Any] = [last_rowid]
        if has_session and session_id:
            conditions.append("session_id = ?")
            params.append(session_id)
        where = " WHERE " + " AND ".join(conditions)
        sql = f"SELECT rowid, {', '.join(cols)} FROM steps{where} ORDER BY rowid ASC LIMIT {_MAX_ROWS + 1}"  # one extra row tells whether more remain
        params_full = [last_rowid] + ([session_id] if (has_session and session_id) else [])
        # rebuild params properly
        params = [last_rowid]
        if has_session and session_id:
            params.append(session_id)
        rows = con.execute(sql, params).fetchall()
        more = len(rows) > _MAX_ROWS
        rows = rows[:_MAX_ROWS]
    finally:
        con.close()

    colnames = ["rowid"] + cols
    events: list[ManifestEvent] = []
    new_last = last_rowid
    for row in rows:
        rec = dict(zip(colnames, row))
        rid = rec.pop("rowid")
        new_last = max(new_last, int(rid))
        payload = rec.get("step_payload")
        if isinstance(payload, (bytes, bytearray, memoryview)):
            pevs = payload_to_events(bytes(payload), rid=int(rid), thread=thread, provider=provider, era=era, session_id=session_id)
            if pevs:
                events.extend(pevs)
                continue
        step = _row_to_step(cols, rec)
        # attach rowid? no
        step.setdefault("id", None)
        # if no id, use rowid-based deterministic id
        if not step.get("id"):
            step["id"] = f"row-{rid}"
        evs = step_to_events(step, thread=thread, provider=provider, era=era, session_id=session_id, step_index=int(rid))
        events.extend(evs)

    return events, {"last_rowid": new_last, **({"more": True} if more else {})}
