from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import sqlite3
import sys
from typing import Any, Dict, List, Optional

import server as _s

def _cursor_dir() -> str:
    """Return the globalStorage directory for Cursor."""
    custom = os.environ.get("CURSOR_STORAGE_DIR")
    if custom:
        return custom
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/Cursor/User/globalStorage")
    elif sys.platform == "win32":
        app_data = os.environ.get("APPDATA", "")
        return os.path.join(app_data, "Cursor", "User", "globalStorage")
    return os.path.expanduser("~/.config/Cursor/User/globalStorage")


def _cursor_db() -> Optional[sqlite3.Connection]:
    p = os.path.join(_cursor_dir(), "conversation-search.db")
    if not os.path.exists(p):
        return None
    for uri in (f"file:{p}?mode=ro", f"file:{p}?immutable=1"):
        try:
            con = sqlite3.connect(uri, uri=True, timeout=5)
            con.execute("SELECT 1")
            return con
        except Exception:
            continue
    try:
        con = sqlite3.connect(p, timeout=5)
        con.execute("SELECT 1")
        return con
    except Exception:
        return None


def _cursor_vscdb() -> Optional[sqlite3.Connection]:
    p = os.path.join(_cursor_dir(), "state.vscdb")
    if not os.path.exists(p):
        return None
    for uri in (f"file:{p}?mode=ro", f"file:{p}?immutable=1"):
        try:
            con = sqlite3.connect(uri, uri=True, timeout=5)
            con.execute("SELECT 1")
            return con
        except Exception:
            continue
    try:
        con = sqlite3.connect(p, timeout=5)
        con.execute("SELECT 1")
        return con
    except Exception:
        return None


def cursor_list(include_subagents: bool = False) -> List[Dict[str, Any]]:
    """List all Cursor Composer conversations."""
    out: List[Dict[str, Any]] = []
    con = _cursor_db()
    if con is not None:
        try:
            rows = con.execute(
                "SELECT id, title, updated_at, is_archived FROM conversations ORDER BY updated_at DESC"
            ).fetchall()
            for cid, title, up_at, is_arch in rows:
                ts_str = ""
                if up_at:
                    try:
                        ts_str = _dt.datetime.fromtimestamp(
                            up_at / 1000.0, tz=_dt.timezone.utc
                        ).isoformat()
                    except Exception:
                        ts_str = str(up_at)
                display_title = (title or "").strip() or f"Cursor Composer {cid[:8]}"
                out.append({
                    "source": "cursor",
                    "id": str(cid),
                    "title": display_title,
                    "project": "",
                    "updated": ts_str,
                    "subagent": False,
                    "archived": bool(is_arch),
                })
        except Exception:
            pass
        finally:
            con.close()

    # Fallback to state.vscdb cursorDiskKV if conversation-search.db is empty
    if not out:
        vcon = _cursor_vscdb()
        if vcon is not None:
            try:
                rows = vcon.execute(
                    "SELECT key, value FROM cursorDiskKV WHERE key LIKE 'composerData:%'"
                ).fetchall()
                for key, val in rows:
                    cid = key.replace("composerData:", "")
                    if not cid or cid == "empty-state-draft":
                        continue
                    title = f"Cursor Composer {cid[:8]}"
                    ts_str = ""
                    try:
                        d = json.loads(val or "{}")
                        created = d.get("createdAt")
                        if created:
                            ts_str = _dt.datetime.fromtimestamp(
                                created / 1000.0, tz=_dt.timezone.utc
                            ).isoformat()
                        txt = (d.get("text") or "").strip()
                        if txt:
                            title = _s.one_line(txt, 60)
                    except Exception:
                        pass
                    out.append({
                        "source": "cursor",
                        "id": str(cid),
                        "title": title,
                        "project": "",
                        "updated": ts_str,
                        "subagent": False,
                    })
            except Exception:
                pass
            finally:
                vcon.close()

    # Grok Build is Cursor's successor and shares this reader: include its
    # sessions (source "grok") so @cursor still finds the newer chats.
    try:
        from chat_readers.grok import grok_list as _grok_list

        seen_ids = {str(c.get("id") or "") for c in out}
        for entry in _grok_list(include_subagents):
            eid = str(entry.get("id") or "")
            if not eid or eid in seen_ids:
                continue
            seen_ids.add(eid)
            out.append(entry)
    except Exception:
        pass

    def _sort_ts(c: Dict[str, Any]) -> float:
        fn = getattr(_s, "sort_key_ts", None)
        if fn is not None:
            try:
                return float(fn(c.get("updated")))
            except Exception:
                pass
        return 0.0

    out.sort(key=_sort_ts, reverse=True)
    return out


def _bubble_to_turns(bval: Dict[str, Any], default_ts: str) -> List[Dict[str, Any]]:
    b_type = bval.get("type") if bval.get("type") is not None else bval.get("bubbleType")
    role = "user" if b_type in (1, "user", "human") else "assistant"

    # Extract thinking text
    thought = ""
    th_val = bval.get("thinking")
    if isinstance(th_val, dict):
        thought = str(th_val.get("text") or "").strip()
    elif isinstance(th_val, str):
        thought = th_val.strip()
    elif th_val is None:
        th_val = bval.get("thinkingText")
        if isinstance(th_val, str):
            thought = th_val.strip()

    # Extract toolFormerData
    tool_turns: List[Dict[str, Any]] = []
    tfd = bval.get("toolFormerData")
    if isinstance(tfd, str):
        with contextlib.suppress(Exception):
            tfd = json.loads(tfd)
    if isinstance(tfd, dict):
        tool_items = [tfd]
    elif isinstance(tfd, list):
        tool_items = [item for item in tfd if isinstance(item, dict)]
    else:
        tool_items = []

    # Extract message text
    txt = (bval.get("text") or "").strip()

    if not thought and not txt and not tool_items:
        return []

    t_str = default_ts
    b_ts = bval.get("createdAt")
    if b_ts:
        with contextlib.suppress(Exception):
            t_str = _dt.datetime.fromtimestamp(
                b_ts / 1000.0, tz=_dt.timezone.utc
            ).isoformat()

    turns: List[Dict[str, Any]] = []
    if thought:
        turns.append({"role": "assistant", "text": "", "thought": thought, "ts": t_str})
    for item in tool_items:
        name = str(item.get("name") or item.get("toolName") or item.get("tool") or "tool")
        raw_args = item.get("rawArgs") or item.get("params") or item.get("args") or item.get("input")
        if isinstance(raw_args, str):
            with contextlib.suppress(Exception):
                raw_args = json.loads(raw_args)
        tool_turns.append({
            "role": "assistant",
            "text": f"[tool {name}]",
            "tool": f"[tool {name}]",
            "tool_name": name,
            "tool_input": raw_args,
            "ts": t_str,
        })
    turns.extend(tool_turns)
    if txt:
        turns.append({"role": role, "text": txt, "ts": t_str})
    return turns


def _bubble_to_turn(bval: Dict[str, Any], default_ts: str) -> Optional[Dict[str, Any]]:
    turns = _bubble_to_turns(bval, default_ts)
    return turns[0] if turns else None


def _cursor_bubbles(
    vcon: sqlite3.Connection, cid: str, headers: Any
) -> List[Dict[str, Any]]:
    header_order: Dict[str, int] = {}
    if isinstance(headers, list):
        for idx, item in enumerate(headers):
            bid = (
                item.get("bubbleId") or item.get("id")
                if isinstance(item, dict)
                else (item if isinstance(item, str) else None)
            )
            if bid and bid not in header_order:
                header_order[str(bid)] = idx

    prefix = f"bubbleId:{cid}:"
    rows = vcon.execute(
        "SELECT key, value FROM cursorDiskKV WHERE key LIKE ? AND value IS NOT NULL",
        (f"{prefix}%",),
    ).fetchall()

    items: List[tuple[float, float, str, Dict[str, Any]]] = []
    for key, val in rows:
        try:
            bval = json.loads(val)
        except Exception:
            continue
        if not isinstance(bval, dict):
            continue
        bid = key[len(prefix):] if key.startswith(prefix) else key
        b_ts = bval.get("createdAt")
        ts_key = float(b_ts) if isinstance(b_ts, (int, float)) else float("inf")
        ord_key = float(header_order[bid]) if bid in header_order else float("inf")
        items.append((ts_key, ord_key, key, bval))

    items.sort(key=lambda it: (it[0], it[1], it[2]))
    return [it[3] for it in items]


def cursor_read(cid: str) -> List[Dict[str, Any]]:
    """Read all turns for a Cursor conversation."""
    turns: List[Dict[str, Any]] = []
    vcon = _cursor_vscdb()
    if vcon is None:
        return turns

    try:
        row = vcon.execute(
            "SELECT value FROM cursorDiskKV WHERE key = ?",
            (f"composerData:{cid}",),
        ).fetchone()
        data: Dict[str, Any] = {}
        if row and row[0]:
            with contextlib.suppress(Exception):
                parsed = json.loads(row[0])
                if isinstance(parsed, dict):
                    data = parsed

        created = data.get("createdAt")
        ts_str = ""
        if created:
            with contextlib.suppress(Exception):
                ts_str = _dt.datetime.fromtimestamp(
                    created / 1000.0, tz=_dt.timezone.utc
                ).isoformat()

        bubbles = _cursor_bubbles(vcon, cid, data.get("fullConversationHeadersOnly"))
        if bubbles:
            for bval in bubbles:
                turns.extend(_bubble_to_turns(bval, ts_str))
        else:
            cmap = data.get("conversationMap") or {}
            if isinstance(cmap, dict) and cmap:
                for _bid, bval in sorted(cmap.items(), key=lambda kv: kv[1].get("createdAt") or 0):
                    if not isinstance(bval, dict):
                        continue
                    turns.extend(_bubble_to_turns(bval, ts_str))

        # Fallback to top-level text if no bubble turns were found
        if not turns:
            top_text = (data.get("text") or "").strip()
            if top_text:
                turns.append({"role": "user", "text": top_text, "ts": ts_str})
    except Exception:
        pass
    finally:
        vcon.close()

    return turns


def cursor_read_segments(chat: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    cid = chat.get("id", "")
    turns = cursor_read(cid)
    return [turns] if turns else [[]]
