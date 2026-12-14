"""Cursor manifest reader (Tasks 2.13 & 2.14).

Converts Cursor ``state.vscdb`` bubble rows into validated ``ManifestEvent``
envelopes with deterministic IDs, and supports incremental cursor-based
reading of new bubbles only.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3

from manifest.readers._sqlite import open_ro
from pathlib import Path
from typing import Any, Iterable, Mapping

from manifest.envelope import ManifestEvent, make_envelope
from manifest.readers import is_transplanted

PROVIDER_ID: str = Path(__file__).stem
READER_VERSION = 1


def _normalize_ts(raw: Any) -> float:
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
        raw = raw.strip()
        if not raw:
            return 0.0
        try:
            return _normalize_ts(float(raw))
        except ValueError:
            pass
        try:
            from datetime import datetime
            s = raw.replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            import time as _t
            return _t.mktime(dt.timetuple()) if dt.tzinfo is None else dt.timestamp()
        except Exception:
            return 0.0
    return 0.0


def _det_id(provider, composer_id, bubble_id, suffix, index=0):
    key = f"{provider}|{composer_id}|{bubble_id}|{suffix}|{index}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return f"ev_{digest}"


def _blocks_for(bubble, model):
    blocks = []
    typ = bubble.get("type")
    text = bubble.get("text") or bubble.get("richText")
    if text:
        blocks.append({"type": "text", "format": "markdown", "text": text})
    thinking = bubble.get("thinking")
    if isinstance(thinking, dict) and thinking.get("text") is not None:
        blocks.append({
            "type": "thinking",
            "kind": "text",
            "text": thinking.get("text"),
            "signature": thinking.get("signature"),
            "duration_ms": bubble.get("thinkingDurationMs"),
            "model": model,
        })
    tfd = bubble.get("toolFormerData")
    if isinstance(tfd, dict):
        name = tfd.get("name")
        call_id = tfd.get("toolCallId")
        args = tfd.get("params", tfd.get("rawArgs"))
        blocks.append({
            "type": "tool_call",
            "call_id": call_id,
            "tool": name,
            "origin_tool": "native",
            "args": args,
        })
        if tfd.get("result") is not None or tfd.get("error") is not None or tfd.get("status") is not None:
            ok = True
            if tfd.get("error") is not None:
                ok = False
            if tfd.get("status") is not None:
                s = str(tfd.get("status")).lower()
                ok = s in ("done", "success", "completed", "ok")
            blocks.append({
                "type": "tool_result",
                "call_id": call_id,
                "tool": name,
                "ok": ok,
                "output": tfd.get("result") if tfd.get("result") is not None else tfd.get("error"),
            })
    if bubble.get("diffHistories") or bubble.get("assistantSuggestedDiffs"):
        blocks.append({"type": "edit", "diffs": bubble.get("diffHistories") or bubble.get("assistantSuggestedDiffs")})
    if bubble.get("images") or bubble.get("attachedCodeChunks"):
        blocks.append({"type": "attachment", "images": bubble.get("images"), "code_chunks": bubble.get("attachedCodeChunks")})
    todos = bubble.get("todos")
    if todos is not None:
        blocks.append({"type": "task_list", "items": todos})
    if typ not in (1, 2):
        blocks.append({"type": "unknown", "raw_kind": str(typ), "raw": bubble})
    if not blocks:
        blocks.append({"type": "unknown", "raw_kind": str(typ), "raw": bubble})
    return blocks


def _is_user_bubble(bubble) -> bool:
    """True for a Cursor user bubble: numeric type 1 (Cursor's own marker), a
    string type containing 'user', or an explicit role. Assistant (type 2) and
    unknown types are not user bubbles."""
    if not isinstance(bubble, Mapping):
        return False
    typ = bubble.get("type")
    if isinstance(typ, bool):
        return False
    if isinstance(typ, (int, float)):
        return typ == 1
    s = str(typ if typ is not None else "").strip().lower()
    if s in ("user", "human", "1"):
        return True
    if "user" in s:
        return True
    role = str(bubble.get("role") or "").strip().lower()
    return role in ("user", "human")


def bubble_to_events(bubble, *, thread, composer_id="", bubble_id="", provider=PROVIDER_ID, era=0, model=""):
    if is_transplanted(bubble):
        return []
    ts = 0.0
    if bubble.get("createdAt") is not None:
        ts = _normalize_ts(bubble.get("createdAt"))
    if bubble.get("startedAtMs") is not None:
        t = _normalize_ts(bubble.get("startedAtMs"))
        if t > 0 and ts == 0:
            ts = t
    if bubble.get("completedAtMs") is not None:
        t = _normalize_ts(bubble.get("completedAtMs"))
        if t > 0 and ts == 0:
            ts = t
    blocks = _blocks_for(bubble, model)
    # Render user bubbles on the user side and assistant bubbles on the agent side.
    role = "user" if _is_user_bubble(bubble) else "assistant"
    # The HUD appends the files it attached to the prompt text; emit them as
    # attachments, or a pasted screenshot arrives as a wall of paths and no image.
    if role == "user":
        from manifest import attach_section
        expanded: list[dict[str, Any]] = []
        for blk in blocks:
            if blk.get("type") == "text" and isinstance(blk.get("text"), str):
                body, atts = attach_section.split(blk["text"])
                if atts:
                    if body.strip():
                        expanded.append({**blk, "text": body})
                    for _path, _name in atts:
                        expanded.append(attach_section.block(_path, thread))
                    continue
            expanded.append(blk)
        blocks = expanded
    events = []
    for i, b in enumerate(blocks):
        ev = make_envelope(
            thread=thread,
            provider=provider,
            block=b,
            id=_det_id(provider, composer_id, bubble_id, b["type"], i),
            era=era,
            model=model,
            ts=ts if ts > 0 else None,
            origin="native",
            role=role,
            validate=True,
        )
        events.append(ev)
    return events


def read_bubbles(bubbles, *, thread, composer_id="", provider=PROVIDER_ID, era=0, model=""):
    out = []
    for b in bubbles:
        bid = ""
        if isinstance(b, Mapping):
            bid = b.get("bubble_id") or b.get("id") or ""
        out.extend(bubble_to_events(b, thread=thread, composer_id=composer_id, bubble_id=bid, provider=provider, era=era, model=model))
    return out


def read_new_bubbles(db_path, *, composer_id=None, thread="", cursor=None, provider=PROVIDER_ID, era=0):
    """Read Cursor bubbles.

    When composer_id is omitted, discovers all composers from the db and returns
    their bubbles in per-composer threads named after the composer id. Caps 2000
    bubbles per call with 'more'. Cursor keeps per-composer seen ids.
    When composer_id is given, reads only that composer's bubbles (backward compat).
    """
    from manifest.readers import cursor_cli
    if cursor_cli.is_cli_store(db_path):  # the CLI's per-chat store, not the editor's state.vscdb
        return cursor_cli.read_store(db_path, cursor=cursor, provider=provider, era=era)
    cursor = dict(cursor or {})

    def _open():
        return open_ro(db_path)

    def _composer_model(cur, cid):
        try:
            cur.execute("SELECT value FROM cursorDiskKV WHERE key=?", (f"composerData:{cid}",))
            row = cur.fetchone()
            if row and row[0]:
                data = json.loads(row[0])
                return (data.get("modelConfig") or {}).get("modelName", "") or ""
        except Exception:
            pass
        return ""

    def _parse_bubbles(rows):
        parsed = []
        for rowid, key, value in rows:
            bid = key.split(":")[-1] if ":" in key else key
            try:
                obj = json.loads(value)
            except Exception:
                obj = {}
            created_for_sort = _normalize_ts(obj.get("createdAt"))
            if created_for_sort == 0:
                for c in ("startedAtMs", "completedAtMs"):
                    t = _normalize_ts(obj.get(c))
                    if t > 0:
                        created_for_sort = t
                        break
            parsed.append((created_for_sort, rowid, bid, obj))
        parsed.sort(key=lambda x: (x[0], x[1], x[2]))
        return parsed

    # Single-composer mode (backward compat)
    if composer_id is not None:
        seen_set = set(cursor.get("seen_ids", []))
        last_rowid = cursor.get("last_rowid", 0)
        conn = _open()
        cur = conn.cursor()
        model = _composer_model(cur, composer_id)
        cur.execute("SELECT rowid, key, value FROM cursorDiskKV WHERE key LIKE ?", (f"bubbleId:{composer_id}:%",))
        rows = cur.fetchall()
        parsed = _parse_bubbles(rows)
        events = []
        max_rowid = last_rowid
        for _ts, rowid, bid, obj in parsed:
            if bid in seen_set:
                if rowid > max_rowid:
                    max_rowid = rowid
                continue
            evs = bubble_to_events(obj, thread=thread, composer_id=composer_id, bubble_id=bid, provider=provider, era=era, model=model)
            events.extend(evs)
            seen_set.add(bid)
            if rowid > max_rowid:
                max_rowid = rowid
        conn.close()
        updated = {"seen_ids": sorted(seen_set), "last_rowid": max_rowid, "composer_id": composer_id}
        return events, updated

    # All-composers mode
    seen_map: dict[str, set[str]] = {}
    raw_seen = cursor.get("seen")
    if isinstance(raw_seen, Mapping):
        for k, v in raw_seen.items():
            if isinstance(v, (list, set)):
                seen_map[str(k)] = set(str(x) for x in v)
    # backward compat: flat seen_ids with composer_id
    if not seen_map and isinstance(cursor.get("seen_ids"), list) and cursor.get("composer_id"):
        seen_map[str(cursor["composer_id"])] = set(str(x) for x in cursor["seen_ids"])

    conn = _open()
    cur = conn.cursor()
    cur.execute(
        "SELECT DISTINCT substr(key, length('bubbleId:') + 1, instr(substr(key, length('bubbleId:') + 1), ':') - 1) "
        "FROM cursorDiskKV WHERE key LIKE 'bubbleId:%'"
    )
    all_composers = sorted([r[0] for r in cur.fetchall() if r[0]])

    events: list[ManifestEvent] = []
    emitted_bubbles = 0
    more = False
    new_seen_map: dict[str, set[str]] = {k: set(v) for k, v in seen_map.items()}

    for cid in all_composers:
        if emitted_bubbles >= 2000:
            more = True
            break
        cmodel = _composer_model(cur, cid)
        cur.execute("SELECT rowid, key, value FROM cursorDiskKV WHERE key LIKE ?", (f"bubbleId:{cid}:%",))
        parsed = _parse_bubbles(cur.fetchall())
        cid_seen = new_seen_map.setdefault(cid, set())
        for _ts, _rowid, bid, obj in parsed:
            if bid in cid_seen:
                continue
            if emitted_bubbles >= 2000:
                more = True
                break
            evs = bubble_to_events(obj, thread=cid, composer_id=cid, bubble_id=bid, provider=provider, era=era, model=cmodel)
            events.extend(evs)
            cid_seen.add(bid)
            emitted_bubbles += 1
        else:
            continue
        # broke out of inner loop due to budget
        # check if this composer or later composers have unseen bubbles
        more = True
        break

    # If we finished all composers without hitting budget break, check no more unseen
    if not more:
        # verify: no remaining unseen bubbles in any composer (we processed all)
        pass

    conn.close()
    out_cursor: dict[str, Any] = {"seen": {k: sorted(v) for k, v in new_seen_map.items() if v}}
    if more:
        out_cursor["more"] = True
    return events, out_cursor
