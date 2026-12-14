"""CLI chats of the Cursor agent: ~/.cursor/chats/<workspace hash>/<chat id>/store.db.

The CLI (`agent` / `cursor-agent`) keeps each chat in its own content-addressed SQLite
store: a `blobs` table whose JSON rows are the messages ({"role", "content"}) and whose
binary rows are the tree that links them.  Rows are inserted as the chat runs, so rowid
order is message order.  Messages carry no timestamps: the first read dates rows from the
chat's meta.json (createdAtMs), later reads from the moment they are read.

The Cursor reader (manifest.readers.cursor) hands store.db paths here.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3

from manifest.readers._sqlite import open_ro
import time
from typing import Any, Mapping

from manifest.envelope import ManifestEvent, make_envelope
from manifest.readers import is_transplanted

_MAX_ROWS = 2000
READER_VERSION = 1
_QUERY = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.S)


def _open(db_path: str) -> sqlite3.Connection:
    con = open_ro(db_path)
    try:
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return con
    except sqlite3.OperationalError:  # WAL store without -shm access: read a snapshot
        con.close()
        return sqlite3.connect(f"file:{db_path}?immutable=1", uri=True)


def _created_at(db_path: str) -> float:
    try:
        with open(os.path.join(os.path.dirname(db_path), "meta.json"), encoding="utf-8") as fh:
            return float(json.load(fh).get("createdAtMs") or 0) / 1000.0
    except Exception:
        return 0.0


def _user_text(content: Any) -> str:
    if isinstance(content, list):
        content = "\n".join(str(p.get("text") or "") for p in content
                            if isinstance(p, Mapping) and p.get("type") == "text")
    text = str(content or "")
    if text.lstrip().startswith("<user_info>"):
        return ""  # the CLI's own environment preamble, not something the user typed
    m = _QUERY.search(text)
    return m.group(1) if m else text.strip()


def _model_of(part: Mapping[str, Any]) -> str:
    opts = part.get("providerOptions") or {}
    cur = opts.get("cursor") if isinstance(opts, Mapping) else None
    return str((cur or {}).get("modelName") or "") if isinstance(cur, Mapping) else ""


def _blocks(msg: Mapping[str, Any]) -> tuple[str, list[dict[str, Any]], str]:
    role = str(msg.get("role") or "")
    content = msg.get("content")
    if role == "user":
        text = _user_text(content)
        return "user", ([{"type": "text", "text": text}] if text else []), ""
    parts = content if isinstance(content, list) else [{"type": "text", "text": str(content or "")}]
    out: list[dict[str, Any]] = []
    model = ""
    for p in parts:
        if not isinstance(p, Mapping):
            continue
        model = model or _model_of(p)
        kind = p.get("type")
        if kind == "text" and str(p.get("text") or "").strip():
            out.append({"type": "text", "text": str(p["text"])})
        elif kind == "reasoning" and str(p.get("text") or "").strip():
            out.append({"type": "thinking", "kind": "text", "text": str(p["text"]), "signature": p.get("signature"), "model": model})
        elif kind == "tool-call":
            out.append({"type": "tool_call", "call_id": p.get("toolCallId"), "tool": p.get("toolName"),
                        "origin_tool": "native", "args": p.get("args")})
        elif kind == "tool-result":
            out.append({"type": "tool_result", "call_id": p.get("toolCallId"), "tool": p.get("toolName"),
                        "ok": not bool(p.get("isError")), "output": p.get("result")})
    if role in ("assistant", "tool"):
        return "assistant", out, model
    return "", [], ""


def read_store(db_path, *, cursor: Mapping[str, Any] | None = None, provider: str = "",
               thread: str = "", era: int = 0) -> tuple[list[ManifestEvent], dict[str, Any]]:
    db_path = os.fspath(db_path)
    thread = thread or os.path.basename(os.path.dirname(db_path))
    last = int((cursor or {}).get("last_rowid", 0) or 0)
    try:
        con = _open(db_path)
        try:
            rows = con.execute("SELECT rowid, id, data FROM blobs WHERE rowid > ? ORDER BY rowid LIMIT ?",
                               (last, _MAX_ROWS + 1)).fetchall()
        finally:
            con.close()
    except Exception:
        return [], {"last_rowid": last}
    more = len(rows) > _MAX_ROWS
    rows = rows[:_MAX_ROWS]
    base = (_created_at(db_path) or time.time()) if last == 0 else time.time()
    events: list[ManifestEvent] = []
    new_last = last
    for n, (rid, blob_id, data) in enumerate(rows):
        new_last = max(new_last, int(rid))
        try:
            msg = json.loads(bytes(data).decode("utf-8") if isinstance(data, (bytes, bytearray, memoryview)) else data)
        except Exception:
            continue  # a tree node, not a message
        if not isinstance(msg, Mapping):
            continue
        if is_transplanted(msg):
            continue
        role, blocks, model = _blocks(msg)
        # The HUD appends the files it attached to the prompt text; emit them as
        # attachments, or a pasted screenshot arrives as a wall of paths and no image.
        if role == "user":
            from manifest import attach_section
            expanded_blocks: list[dict[str, Any]] = []
            for blk in blocks:
                if blk.get("type") == "text" and isinstance(blk.get("text"), str):
                    body, atts = attach_section.split(blk["text"])
                    if atts:
                        if body.strip():
                            expanded_blocks.append({**blk, "text": body})
                        for _path, _name in atts:
                            expanded_blocks.append(attach_section.block(_path, thread))
                        continue
                expanded_blocks.append(blk)
            blocks = expanded_blocks
        for i, blk in enumerate(blocks):
            events.append(make_envelope(
                thread=thread, provider=provider, block=blk, id=f"cli-{str(blob_id)[:24]}-{i}",
                origin="native", role=role, era=era, ts=base + n * 1e-3 + i * 1e-6, model=model, validate=True,
            ))
    return events, {"last_rowid": new_last, **({"more": True} if more else {})}


def is_cli_store(path: Any) -> bool:
    return os.path.basename(os.fspath(path)) == "store.db"


__all__ = ["read_store", "is_cli_store"]
