from __future__ import annotations

import json
import math
import os
import sqlite3

from manifest.readers._sqlite import open_ro
from pathlib import Path
from typing import Any, Iterable, Mapping

from manifest.envelope import ManifestEvent, make_envelope
from manifest.readers import is_transplanted

PROVIDER_ID = Path(__file__).stem
READER_VERSION = 1


def _normalize_ts(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val < 0:
            return None
        if val > 1e12:
            return val / 1000.0
        return val
    if isinstance(raw, str):
        try:
            return _normalize_ts(float(raw.strip()))
        except ValueError:
            return None
    return None


def _parse_json(raw: Any) -> Any:
    if not isinstance(raw, str):
        return raw
    stripped = raw.strip()
    if not stripped or stripped[0] not in "{[":
        return raw
    try:
        return json.loads(stripped)
    except Exception:
        return raw


def _ts_from_ms(started: Any, completed: Any) -> float | None:
    for candidate in (started, completed):
        ts = _normalize_ts(candidate)
        if ts is not None:
            return ts
    return None


def _duration_ms(started: Any, completed: Any, explicit: Any = None) -> Any:
    if explicit is not None:
        return explicit
    s = _normalize_ts(started)
    c = _normalize_ts(completed)
    if s is not None and c is not None and c >= s:
        return int(round((c - s) * 1000.0))
    return None


def item_to_events(
    row: Mapping[str, Any],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    model: str = "",
) -> list[ManifestEvent]:
    item_json = _parse_json(row.get("item_json"))
    if not isinstance(item_json, dict):
        item_json = {"raw": item_json} if item_json is not None else {}
    if is_transplanted(row) or is_transplanted(item_json):
        return []
    item_type = str(row.get("item_type") or item_json.get("type") or "")
    started = row.get("started_at_ms")
    completed = row.get("completed_at_ms")
    turn_id = row.get("turn_id")
    item_id = row.get("item_id")
    ordinal = row.get("rollout_ordinal")
    thread_id = row.get("thread_id")

    base = str(item_id) if isinstance(item_id, str) and item_id else str(ordinal if ordinal is not None else "item")

    events: list[ManifestEvent] = []
    part = 0

    def emit(block: dict[str, Any], role: str = "system") -> None:
        nonlocal part
        ev_id = f"{base}:{part}"
        ts = _ts_from_ms(started, completed)
        ev = make_envelope(
            id=ev_id,
            thread=thread,
            provider=provider,
            era=era,
            model=model,
            origin="native",
            role=role,
            block=block,
            ts=ts,
            turn=str(turn_id) if turn_id is not None else None,
            validate=True,
        )
        events.append(ev)
        part += 1

    if item_type in ("userMessage", "hookPrompt"):
        text = item_json.get("text")
        if not isinstance(text, str):
            text = item_json.get("content")
        if not isinstance(text, str):
            text = ""
        # The HUD appends the files it attached to the prompt text; emit them as
        # attachments, or a pasted screenshot arrives as a wall of paths and no image.
        from manifest import attach_section
        body, atts = attach_section.split(text)
        if body.strip():
            emit({"type": "text", "text": body}, role="user")
        for _path, _name in atts:
            _blk = attach_section.block(_path, thread)
            if _blk:
                emit(_blk, role="user")
    elif item_type == "agentMessage":
        text = item_json.get("text")
        if not isinstance(text, str):
            text = item_json.get("content")
            if not isinstance(text, str):
                text = ""
        emit({"type": "text", "text": text}, role="assistant")
    elif item_type == "reasoning":
        summary = item_json.get("summary")
        content = item_json.get("content")
        text = content if isinstance(content, str) else (summary if isinstance(summary, str) else "")
        if not isinstance(text, str):
            text = ""
        if not isinstance(summary, str) and summary is not None:
            summary = None
        dur = _duration_ms(started, completed, item_json.get("durationMs") or item_json.get("duration_ms"))
        emit({
            "type": "thinking",
            "kind": "text",
            "text": text,
            "summary": summary,
            "duration_ms": dur,
            "signature": None,
            "model": model,
        }, role="assistant")
    elif item_type == "commandExecution":
        command = item_json.get("command")
        cwd = item_json.get("cwd")
        emit({
            "type": "tool_call",
            "tool": "commandExecution",
            "args": {"command": command, "cwd": cwd},
        }, role="assistant")
        exit_code = item_json.get("exitCode")
        if exit_code is None:
            exit_code = item_json.get("exit_code")
        agg = item_json.get("aggregatedOutput")
        if agg is None:
            agg = item_json.get("aggregated_output")
        duration_ms = item_json.get("durationMs")
        if duration_ms is None:
            duration_ms = item_json.get("duration_ms")
        if exit_code is not None or agg is not None:
            ok = (exit_code == 0) if exit_code is not None else True
            emit({
                "type": "tool_result",
                "tool": "commandExecution",
                "ok": ok,
                "exit_code": exit_code,
                "output": agg,
                "duration_ms": duration_ms,
            }, role="assistant")
    elif item_type in ("mcpToolCall", "dynamicToolCall", "webSearch"):
        tool = item_type
        name = item_json.get("name") or item_json.get("tool") or item_type
        args = item_json.get("arguments") or item_json.get("args") or {}
        emit({
            "type": "tool_call",
            "tool": name,
            "args": args,
        }, role="assistant")
        result = item_json.get("result")
        error = item_json.get("error")
        if result is not None or error is not None:
            ok = error is None
            output = result if result is not None else error
            emit({
                "type": "tool_result",
                "tool": name,
                "ok": ok,
                "output": output,
            }, role="assistant")
    elif item_type == "fileChange":
        changes = item_json.get("changes")
        status = item_json.get("status")
        path = item_json.get("path")
        diff = item_json.get("diff")
        emit({
            "type": "edit",
            "changes": changes,
            "status": status,
            "path": path,
            "diff": diff,
        }, role="assistant")
    elif item_type == "plan":
        emit({"type": "task_list", **{k: v for k, v in item_json.items() if k != "type"}}, role="assistant")
    elif item_type in ("collabAgentToolCall", "subAgentActivity"):
        emit({"type": "child_thread", **{k: v for k, v in item_json.items() if k != "type"}}, role="assistant")
    elif item_type == "contextCompaction":
        emit({"type": "compact", **{k: v for k, v in item_json.items() if k != "type"}}, role="system")
    elif item_type in ("imageView", "imageGeneration"):
        emit({"type": "attachment", **{k: v for k, v in item_json.items() if k != "type"}}, role="assistant")
    else:
        emit({"type": "unknown", "raw_kind": str(item_type), "raw": dict(item_json)}, role="system")

    # ensure turn attached already via make_envelope turn param above
    return events


def read_items(
    rows: Iterable[Mapping[str, Any]],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    model: str = "",
) -> list[ManifestEvent]:
    events: list[ManifestEvent] = []
    for row in rows:
        events.extend(item_to_events(row, thread=thread, provider=provider, era=era, model=model))
    return events


def read_new_ordinals(
    db_path: str | os.PathLike[str],
    *,
    thread_id: str = "",
    thread: str = "",
    cursor: Mapping[str, Any] | None = None,
    provider: str = PROVIDER_ID,
    era: int = 0,
    model: str = "",
) -> tuple[list[ManifestEvent], dict[str, Any]]:
    """Read Codex thread_items ordinals.

    When thread_id is empty, reads all threads in the db, each landing in its own
    thread named after the row's thread_id. Cursor: {'last': {thread_id: last_ordinal}, 'more': bool}.
    When thread_id is provided, reads only that thread (backward compat cursor also accepted).
    Returns ([], cursor or {}) when thread_items table is missing.
    """
    con = open_ro(db_path)
    colnames = ["thread_id", "turn_id", "item_id", "rollout_ordinal", "item_type", "item_json", "started_at_ms", "completed_at_ms"]
    try:
        # check if thread_items table exists
        try:
            con.execute("SELECT 1 FROM thread_items LIMIT 1")
        except sqlite3.OperationalError as e:
            if "no such table: thread_items" in str(e):
                return ([], cursor or {})
            raise

        if thread_id:
            last_ordinal = -1
            if isinstance(cursor, Mapping):
                # support both old and new cursor shapes
                last_map = cursor.get("last")
                if isinstance(last_map, Mapping) and thread_id in last_map:
                    try:
                        last_ordinal = int(last_map[thread_id])
                    except (TypeError, ValueError):
                        last_ordinal = -1
                else:
                    try:
                        last_ordinal = int(cursor.get("last_ordinal", -1))
                    except (TypeError, ValueError):
                        last_ordinal = -1
            rows = con.execute(
                "SELECT thread_id, turn_id, item_id, rollout_ordinal, item_type, item_json, started_at_ms, completed_at_ms "
                "FROM thread_items WHERE thread_id = ? AND rollout_ordinal > ? ORDER BY rollout_ordinal ASC LIMIT 2000",
                (thread_id, last_ordinal),
            ).fetchall()
            events: list[ManifestEvent] = []
            max_ordinal = last_ordinal
            for r in rows:
                row = dict(zip(colnames, r))
                max_ordinal = max(max_ordinal, int(row["rollout_ordinal"]))
                ev_thread = str(row.get("thread_id") or thread or thread_id)
                events.extend(item_to_events(row, thread=ev_thread, provider=provider, era=era, model=model))
            new_cursor: dict[str, Any] = {"last_ordinal": max_ordinal, "thread_id": thread_id}
            if len(rows) >= 2000:
                new_cursor["more"] = True
            return events, new_cursor

        # All-threads mode
        last_map: dict[str, int] = {}
        if isinstance(cursor, Mapping):
            raw_last = cursor.get("last")
            if isinstance(raw_last, Mapping):
                for k, v in raw_last.items():
                    try:
                        last_map[str(k)] = int(v)
                    except (TypeError, ValueError):
                        pass
            elif "last_ordinal" in cursor and cursor.get("thread_id"):
                # backward compat single-thread cursor
                try:
                    last_map[str(cursor["thread_id"])] = int(cursor.get("last_ordinal", -1))
                except (TypeError, ValueError):
                    pass

        thread_rows = con.execute(
            "SELECT DISTINCT thread_id FROM thread_items ORDER BY thread_id ASC"
        ).fetchall()
        all_threads = [str(r[0]) for r in thread_rows if r[0] is not None]
        events = []
        new_last = dict(last_map)
        more = False
        budget = 2000
        for tid in all_threads:
            if budget <= 0:
                more = True
                break
            last_ord = int(last_map.get(tid, -1))
            rows = con.execute(
                "SELECT thread_id, turn_id, item_id, rollout_ordinal, item_type, item_json, started_at_ms, completed_at_ms "
                "FROM thread_items WHERE thread_id = ? AND rollout_ordinal > ? ORDER BY rollout_ordinal ASC LIMIT ?",
                (tid, last_ord, budget),
            ).fetchall()
            for r in rows:
                row = dict(zip(colnames, r))
                ord_val = int(row["rollout_ordinal"])
                ev_thread = str(row.get("thread_id") or tid)
                events.extend(item_to_events(row, thread=ev_thread, provider=provider, era=era, model=model))
                if ord_val > new_last.get(tid, -1):
                    new_last[tid] = ord_val
            if len(rows) >= budget:
                # there may be more rows in this thread or remaining threads
                # check if this thread has more
                rem = con.execute(
                    "SELECT 1 FROM thread_items WHERE thread_id = ? AND rollout_ordinal > ? LIMIT 1",
                    (tid, new_last.get(tid, last_ord)),
                ).fetchone()
                if rem is not None:
                    more = True
                else:
                    # this thread exhausted exactly at budget; remaining threads may exist
                    idx = all_threads.index(tid)
                    if idx < len(all_threads) - 1:
                        more = True
                budget = 0
                break
            budget -= len(rows)
        out_cursor: dict[str, Any] = {"last": new_last}
        if more:
            out_cursor["more"] = True
        return events, out_cursor
    finally:
        con.close()
