from __future__ import annotations

import contextlib
import datetime as _dt
import glob
import json
import os
import sqlite3
import sys
from typing import Any, Dict, List, Optional

import server as _s


def _devin_dir() -> str:
    """Return the User directory for Devin."""
    custom = os.environ.get("DEVIN_STORAGE_DIR")
    if custom:
        return custom
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/Devin/User")
    elif sys.platform == "win32":
        app_data = os.environ.get("APPDATA", "")
        return os.path.join(app_data, "Devin", "User")
    return os.path.expanduser("~/.config/Devin/User")


def _iso_from_unix(ts: Any) -> str:
    try:
        val = float(ts)
        if val > 1e12:
            val /= 1000.0
        if val <= 0:
            return ""
        return _dt.datetime.fromtimestamp(val, tz=_dt.timezone.utc).isoformat()
    except Exception:
        return ""


def _cli_sessions_db() -> str:
    try:
        from manifest.sources import expand_store_patterns
        paths = expand_store_patterns(["{xdg_data}/devin/cli/sessions.db"])
        return paths[0] if paths else ""
    except Exception:
        return ""


def _open_ro(db_path: str) -> Optional[sqlite3.Connection]:
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1)
    except Exception:
        try:
            return sqlite3.connect(db_path, timeout=1)
        except Exception:
            return None


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: List[str] = []
        for c in content:
            if isinstance(c, str):
                if c.strip():
                    parts.append(c.strip())
            elif isinstance(c, dict):
                t = c.get("text") or c.get("content") or ""
                if isinstance(t, str) and t.strip():
                    parts.append(t.strip())
        return "\n".join(parts).strip()
    if isinstance(content, dict):
        t = content.get("text") or content.get("content") or ""
        return t.strip() if isinstance(t, str) else ""
    return ""


def _cli_first_user_title(conn: sqlite3.Connection, session_id: str) -> str:
    try:
        rows = conn.execute(
            "SELECT chat_message, node_id, parent_node_id, metadata FROM message_nodes WHERE session_id=? ORDER BY row_id ASC",
            (session_id,),
        ).fetchall()
    except Exception:
        return ""
    for raw, _nid, _pid, _meta in rows:
        try:
            msg = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            continue
        if not isinstance(msg, dict):
            continue
        if str(msg.get("role") or "") != "user":
            continue
        meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
        if meta.get("is_user_input") is False:
            continue
        text = _content_text(msg.get("content"))
        if text:
            return _s.one_line(text, 80)
    return ""


def _cli_list_rows() -> List[Dict[str, Any]]:
    db_path = _cli_sessions_db()
    conn = _open_ro(db_path)
    if conn is None:
        return []
    out: List[Dict[str, Any]] = []
    try:
        rows = conn.execute(
            "SELECT id, title, working_directory, last_activity_at, model, hidden FROM sessions ORDER BY last_activity_at DESC"
        ).fetchall()
    except Exception:
        conn.close()
        return []
    for sid, title, working_directory, last_activity_at, model, hidden in rows:
        try:
            if int(hidden or 0) == 1:
                continue
        except Exception:
            pass
        sid = str(sid or "")
        display_title = (title or "").strip() if isinstance(title, str) else ""
        if not display_title:
            display_title = _cli_first_user_title(conn, sid)
        if not display_title:
            display_title = f"Devin Session {sid[:8]}"
        out.append({
            "source": "devin",
            "id": sid,
            "title": display_title,
            "project": str(working_directory or ""),
            "updated": _iso_from_unix(last_activity_at),
            "model": str(model or ""),
            "subagent": False,
        })
    conn.close()
    return out


def _desktop_project(meta: Dict[str, Any]) -> str:
    info_raw = meta.get("info", "{}")
    if not info_raw:
        return ""
    try:
        info = json.loads(info_raw)
    except Exception:
        return ""
    if not isinstance(info, dict):
        return ""
    for key in ("cwd", "workingDirectory", "working_directory", "project", "path"):
        val = info.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _desktop_title(conn: sqlite3.Connection, sid: str) -> str:
    try:
        rows = conn.execute(
            "SELECT kind, payload FROM messages ORDER BY position ASC"
        ).fetchall()
    except Exception:
        rows = []
    for kind, payload in rows:
        k = str(kind or "").lower()
        if k != "user_message":
            continue
        text = _desktop_payload_text(payload)
        if text:
            return _s.one_line(text, 80)
    return f"Devin Session {sid[:8]}"


def _desktop_list_rows() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    base = os.path.join(_devin_dir(), "acp-messages")
    if not os.path.isdir(base):
        return out

    files = glob.glob(os.path.join(base, "*.db"))
    files.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0.0, reverse=True)

    for p in files:
        sid = os.path.splitext(os.path.basename(p))[0]
        mtime = os.path.getmtime(p)
        ts_str = _iso_from_unix(mtime)
        title = f"Devin Session {sid[:8]}"
        project = ""
        model = ""
        conn = _open_ro(p)
        if conn is not None:
            try:
                meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
                project = _desktop_project(meta)
                info_raw = meta.get("info", "{}")
                info = {}
                if info_raw:
                    with contextlib.suppress(Exception):
                        info = json.loads(info_raw)
                if isinstance(info, dict):
                    t = str(info.get("title") or "").strip()
                    if t:
                        title = _s.one_line(t, 80)
                    else:
                        title = _desktop_title(conn, sid)
                    for opt in info.get("configOptions") or []:
                        if isinstance(opt, dict) and opt.get("id") == "devin_version":
                            model = str(opt.get("currentValue") or opt.get("value") or "")
                            break
                else:
                    title = _desktop_title(conn, sid)
            except Exception:
                pass
            finally:
                conn.close()

        row = {
            "source": "devin",
            "id": str(sid),
            "title": title,
            "project": project,
            "updated": ts_str,
            "subagent": False,
        }
        if model:
            row["model"] = model
        out.append(row)

    return out


def devin_list(include_subagents: bool = False) -> List[Dict[str, Any]]:
    """List all Devin sessions from CLI and Desktop stores."""
    rows = _cli_list_rows() + _desktop_list_rows()
    # Dedupe by id, prefer first seen (CLI first).
    seen: set[str] = set()
    out: List[Dict[str, Any]] = []
    for row in rows:
        sid = str(row.get("id") or "")
        if not sid or sid in seen:
            continue
        seen.add(sid)
        out.append(row)
    out.sort(key=lambda r: str(r.get("updated") or ""), reverse=True)
    return out


def _cli_session_exists(sid: str) -> bool:
    db_path = _cli_sessions_db()
    conn = _open_ro(db_path)
    if conn is None:
        return False
    try:
        row = conn.execute("SELECT 1 FROM sessions WHERE id=? LIMIT 1", (sid,)).fetchone()
        return bool(row)
    except Exception:
        return False
    finally:
        conn.close()


def _cli_turns(sid: str) -> List[Dict[str, Any]]:
    db_path = _cli_sessions_db()
    conn = _open_ro(db_path)
    if conn is None:
        return []
    try:
        sess = conn.execute(
            "SELECT main_chain_id FROM sessions WHERE id=? LIMIT 1", (sid,)
        ).fetchone()
        if not sess:
            return []
        main_chain_id = sess[0]
        rows = conn.execute(
            "SELECT node_id, parent_node_id, chat_message, created_at, metadata FROM message_nodes WHERE session_id=?",
            (sid,),
        ).fetchall()
    except Exception:
        conn.close()
        return []
    conn.close()

    by_node: Dict[str, Dict[str, Any]] = {}
    for node_id, parent_node_id, chat_message, created_at, metadata in rows:
        nid = str(node_id or "")
        if not nid:
            continue
        by_node[nid] = {
            "node_id": nid,
            "parent_node_id": str(parent_node_id or "") if parent_node_id else None,
            "chat_message": chat_message,
            "created_at": created_at,
            "metadata": metadata,
        }

    # Walk from main_chain_id up to root.
    chain: List[Dict[str, Any]] = []
    cur = str(main_chain_id or "") if main_chain_id else ""
    visited: set[str] = set()
    while cur and cur in by_node and cur not in visited:
        visited.add(cur)
        node = by_node[cur]
        chain.append(node)
        cur = str(node.get("parent_node_id") or "")
    chain.reverse()

    # Dedupe by message_id, skip system.
    seen_msg: set[str] = set()
    turns: List[Dict[str, Any]] = []
    for node in chain:
        raw = node.get("chat_message")
        try:
            msg = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            continue
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").lower()
        if role == "system":
            continue
        msg_id = str(msg.get("message_id") or "")
        if msg_id:
            if msg_id in seen_msg:
                continue
            seen_msg.add(msg_id)

        msg_meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
        ts = msg_meta.get("created_at") or _iso_from_unix(node.get("created_at"))
        if isinstance(ts, (int, float)):
            ts = _iso_from_unix(ts)

        if role == "user":
            text = _content_text(msg.get("content"))
            if text:
                turns.append({"role": "user", "text": text, "ts": ts})
            continue

        if role == "assistant":
            think = msg.get("thinking")
            if isinstance(think, dict):
                thought = str(think.get("thinking") or think.get("text") or "").strip()
            elif isinstance(think, str):
                thought = think.strip()
            else:
                thought = ""
            if thought:
                turns.append({"role": "assistant", "text": "", "thought": thought, "ts": ts})

            text = _content_text(msg.get("content"))
            if text:
                turns.append({"role": "assistant", "text": text, "ts": ts})

            for call in msg.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = str(call.get("name") or fn.get("name") or call.get("tool") or "tool")
                raw_args = call.get("arguments", fn.get("arguments", call.get("input", call.get("args"))))
                if isinstance(raw_args, str):
                    with contextlib.suppress(Exception):
                        raw_args = json.loads(raw_args)
                turns.append({
                    "role": "assistant",
                    "text": f"[tool {name}]",
                    "tool": f"[tool {name}]",
                    "tool_name": name,
                    "tool_input": raw_args,
                    "ts": ts,
                })
            continue

        if role == "tool":
            name = str(msg.get("name") or "tool")
            text = _content_text(msg.get("content"))
            turns.append({
                "role": "tool",
                "text": text if text else f"[tool {name}]",
                "tool": f"[tool {name}]",
                "tool_name": name,
                "ts": ts,
            })
    return turns


def _desktop_payload_text(payload: Any) -> str:
    data = payload
    if isinstance(payload, str):
        try:
            data = json.loads(payload)
        except Exception:
            return payload.strip()
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, dict):
        content = data.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts: List[str] = []
            for chunk in content:
                if isinstance(chunk, str):
                    parts.append(chunk)
                    continue
                if not isinstance(chunk, dict):
                    continue
                inner = chunk.get("content")
                if isinstance(inner, dict):
                    txt = inner.get("text")
                    if isinstance(txt, str) and txt:
                        parts.append(txt)
                elif isinstance(inner, str) and inner:
                    parts.append(inner)
                txt = chunk.get("text")
                if isinstance(txt, str) and txt and (not parts or parts[-1] != txt):
                    # Avoid duplicating when inner.content.text already captured
                    if not (isinstance(inner, dict) and inner.get("text") == txt):
                        parts.append(txt)
            return "".join(parts)
        if content is not None:
            text = _content_text(content)
            if text:
                return text
        text = data.get("text")
        if isinstance(text, str):
            return text.strip()
    return ""


def _desktop_payload_ts(payload: Any) -> Any:
    data = payload
    if isinstance(payload, str):
        try:
            data = json.loads(payload)
        except Exception:
            return None
    if not isinstance(data, dict):
        return None
    ts = data.get("timestamp") or data.get("time")
    if ts is not None:
        return ts
    meta = data.get("_meta") if isinstance(data.get("_meta"), dict) else {}
    return meta.get("timestamp") or meta.get("time")


def _desktop_group_key(kind: str, payload: Any) -> str:
    data = payload
    if isinstance(payload, str):
        with contextlib.suppress(Exception):
            data = json.loads(payload)
    if isinstance(data, dict):
        meta = data.get("_meta") if isinstance(data.get("_meta"), dict) else {}
        for k in ("cognition.ai/streamingMessageId", "streamingMessageId", "cognition.ai/clientMessageId", "clientMessageId"):
            val = meta.get(k)
            if val:
                return f"{kind}:{val}"
        for k in ("messageId", "id"):
            val = data.get(k)
            if val:
                return f"{kind}:{val}"
    return ""


def _desktop_turns(sid: str) -> List[Dict[str, Any]]:
    db_path = os.path.join(_devin_dir(), "acp-messages", f"{sid}.db")
    conn = _open_ro(db_path)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT position, kind, payload FROM messages ORDER BY position ASC"
        ).fetchall()
    except Exception:
        conn.close()
        return []
    conn.close()

    # Group streamed chunks by message id.
    grouped: List[Dict[str, Any]] = []
    key_to_idx: Dict[str, int] = {}
    for pos, kind, payload in rows:
        k = str(kind or "").lower()
        gk = _desktop_group_key(k, payload)
        text = _desktop_payload_text(payload)
        ts = _desktop_payload_ts(payload)
        if gk and gk in key_to_idx:
            idx = key_to_idx[gk]
            if text:
                prev = grouped[idx].get("text") or ""
                grouped[idx]["text"] = prev + text
            if grouped[idx].get("ts") is None and ts is not None:
                grouped[idx]["ts"] = ts
        else:
            entry = {"kind": k, "text": text, "ts": ts, "payload": payload}
            grouped.append(entry)
            if gk:
                key_to_idx[gk] = len(grouped) - 1

    turns: List[Dict[str, Any]] = []
    for item in grouped:
        kind = str(item.get("kind") or "").lower()
        text = str(item.get("text") or "").strip()
        ts = item.get("ts")
        if isinstance(ts, (int, float)):
            ts = _iso_from_unix(ts)

        if kind == "user_message":
            if text:
                turns.append({"role": "user", "text": text, "ts": ts})
            continue
        if kind == "agent_message":
            if text:
                turns.append({"role": "assistant", "text": text, "ts": ts})
            continue
        if kind == "agent_thought":
            if text:
                turns.append({"role": "assistant", "text": "", "thought": text, "ts": ts})
            continue
        if kind == "tool_call":
            # payload may have title/name; fallback to text
            payload = item.get("payload")
            data = payload
            if isinstance(payload, str):
                with contextlib.suppress(Exception):
                    data = json.loads(payload)
            name = "tool"
            tool_input = None
            if isinstance(data, dict):
                name = str(data.get("title") or data.get("name") or data.get("toolName") or text or "tool")
                tool_input = data.get("rawInput") or data.get("input") or data.get("arguments")
            elif text:
                name = text
            label = name if name.startswith("[tool ") else f"[tool {name}]"
            turn: Dict[str, Any] = {"role": "assistant", "text": label, "tool": label, "tool_name": name, "ts": ts}
            if tool_input is not None:
                turn["tool_input"] = tool_input
            turns.append(turn)
            continue
        # Ignore other kinds for now.
    return turns


def devin_read(sid: str) -> List[Dict[str, Any]]:
    """Read all turns for a Devin session (CLI or Desktop)."""
    if _cli_session_exists(sid):
        return _cli_turns(sid)
    return _desktop_turns(sid)


def devin_read_segments(chat: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    sid = chat.get("id", "")
    turns = devin_read(sid)
    return [turns] if turns else [[]]
