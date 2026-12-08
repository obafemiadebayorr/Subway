"""Import native todo lists from providers onto the Subway task board (read-only)."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from typing import Any, Dict, List, Optional

STATUS: Dict[str, str] = {
    "pending": "todo",
    "todo": "todo",
    "in_progress": "doing",
    "doing": "doing",
    "completed": "done",
    "done": "done",
    "cancelled": "dropped",
}

_CHECKLIST_RE = re.compile(r"^\s*-\s*\[([ /xX])\]\s+(.+?)\s*$")
_CHECKLIST_STATUS = {" ": "todo", "/": "doing", "x": "done", "X": "done"}


def _map_status(raw: Any) -> str:
    return STATUS.get(str(raw or "").strip().lower(), "todo")


def claude_items(path: str) -> List[Dict[str, str]]:
    """Scan a Claude session jsonl and return items from the last TodoWrite tool_use."""
    if not path or not os.path.exists(path):
        return []
    last_todos: Optional[List[Any]] = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                msg = rec.get("message")
                content = msg.get("content") if isinstance(msg, dict) else rec.get("content")
                if not isinstance(content, list):
                    continue
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use" and block.get("name") == "TodoWrite":
                        inp = block.get("input")
                        if isinstance(inp, dict) and isinstance(inp.get("todos"), list):
                            last_todos = inp["todos"]
    except Exception:
        return []
    if not last_todos:
        return []
    out: List[Dict[str, str]] = []
    for t in last_todos:
        if not isinstance(t, dict):
            continue
        title = str(t.get("content") or t.get("title") or "").strip()
        if title:
            out.append({"title": title, "status": _map_status(t.get("status"))})
    return out


def antigravity_items(cid: str, root: Optional[str] = None) -> List[Dict[str, str]]:
    """Read Antigravity brain/<cid>/task.md checklist items."""
    if not cid:
        return []
    try:
        if root is None:
            import server as _s
            root = _s.AGY_DIR
        path = os.path.join(root, "brain", cid, "task.md")
        if not os.path.exists(path):
            return []
        out: List[Dict[str, str]] = []
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = _CHECKLIST_RE.match(line)
                if not m:
                    continue
                mark, title = m.group(1), m.group(2).strip()
                if title:
                    out.append({"title": title, "status": _CHECKLIST_STATUS.get(mark, "todo")})
        return out
    except Exception:
        return []


def opencode_items(db_path: str, session_id: str) -> List[Dict[str, str]]:
    """Read OpenCode sqlite todo table for *session_id* (read-only)."""
    if not db_path or not session_id or not os.path.exists(db_path):
        return []
    con: Optional[sqlite3.Connection] = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        has_table = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='todo'"
        ).fetchone()
        if not has_table:
            return []
        cols = {row[1] for row in con.execute("PRAGMA table_info(todo)").fetchall()}
        title_col = "content" if "content" in cols else ("title" if "title" in cols else None)
        if not title_col or "status" not in cols or "session_id" not in cols:
            return []
        rows = con.execute(
            f"SELECT {title_col}, status FROM todo WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        out: List[Dict[str, str]] = []
        for title, st in rows:
            t = str(title or "").strip()
            if t:
                out.append({"title": t, "status": _map_status(st)})
        return out
    except Exception:
        return []
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def _extract_pi_blocks(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    blocks: List[Dict[str, Any]] = []
    msg = rec.get("message")
    content = msg.get("content") if isinstance(msg, dict) else rec.get("content")
    if isinstance(content, list):
        blocks.extend(b for b in content if isinstance(b, dict))
    if rec.get("type") == "toolCall":
        blocks.append(rec)
    return blocks


def pi_items(path: str) -> List[Dict[str, str]]:
    """Scan a Pi session jsonl and return items from the last todo toolCall."""
    if not path or not os.path.exists(path):
        return []
    last_items: Optional[List[Any]] = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                for block in _extract_pi_blocks(rec):
                    btype = str(block.get("type") or "")
                    name = str(block.get("name") or "")
                    if btype in ("toolCall", "tool_use") and "todo" in name.lower():
                        args = block.get("arguments")
                        if args is None:
                            args = block.get("input")
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except Exception:
                                continue
                        if isinstance(args, list):
                            last_items = args
                        elif isinstance(args, dict):
                            for key in ("todos", "items"):
                                if isinstance(args.get(key), list):
                                    last_items = args[key]
                                    break
    except Exception:
        return []
    if not last_items:
        return []
    out: List[Dict[str, str]] = []
    for item in last_items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("content") or item.get("text") or item.get("title") or "").strip()
        if not title:
            continue
        if "status" in item and item.get("status") is not None:
            st = _map_status(item.get("status"))
        elif "done" in item:
            st = "done" if item.get("done") else "todo"
        else:
            st = "todo"
        out.append({"title": title, "status": st})
    return out


def import_native(thread: str, provider: str, items: List[Dict[str, str]]) -> int:
    """Upsert *items* onto *thread* as native tasks; never touch non-native tasks."""
    if not thread or not items:
        return 0
    try:
        from threads import tasks as thread_tasks
        existing = thread_tasks._load_unlocked()
        non_native_titles = {
            thread_tasks._normalize_title(t.get("title", ""))
            for t in existing
            if t.get("archived") is None
            and t.get("thread", "") == thread
            and t.get("source", "manual") != "native"
        }
        count = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            if thread_tasks._normalize_title(title) in non_native_titles:
                continue
            thread_tasks.upsert({
                "title": title,
                "thread": thread,
                "status": _map_status(item.get("status")),
                "source": "native",
                "owner": provider,
            })
            count += 1
        return count
    except Exception:
        return 0


def sync_chat(chat: Optional[Dict[str, Any]]) -> int:
    """Dispatch *chat* (from server.resolve()) to the provider reader and import_native."""
    if not isinstance(chat, dict):
        return 0
    try:
        source = str(chat.get("source") or chat.get("provider") or "").strip().lower()
        cid = str(chat.get("id") or "").strip()
        path = str(chat.get("path") or "").strip()
        if not source or not cid:
            return 0
        if source == "claude":
            items = claude_items(path)
        elif source == "antigravity":
            items = antigravity_items(cid)
        elif source == "opencode":
            import server as _s
            db_path = path or os.path.join(_s.OPENCODE_DIR, "opencode.db")
            items = opencode_items(db_path, cid)
        elif source == "pi":
            items = pi_items(path)
        else:
            return 0
        return import_native(cid, source, items)
    except Exception:
        return 0
