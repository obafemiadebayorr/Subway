"""Cursor: native fork at any turn (cursor-agent sessions).

A cursor-agent session is ~/.cursor/chats/<workspace hash>/<agent id>/store.db: content-addressed
`blobs` (id = sha256 of data; messages are JSON, roots are protobuf whose leading field-1 entries
list the message blob ids in order) and a `meta` row (hex JSON) whose latestRootBlobId is the
head. The fork copies the store into a NEW agent id beside it and points its head at a root that
lists the messages up to the HUD row (an existing root when one matches, else a new one built from
the head's trailing fields). `cursor-agent --resume <new id>` continues it. The source is never
written. IDE-only Composer chats have no store and return "" (transplant).
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import sqlite3
import uuid
from typing import Any, Dict, List, Optional, Tuple

TOL = 0.002
_Q = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.S)


def _store(session_id: str) -> str:
    hits = glob.glob(os.path.join(os.path.expanduser("~"), ".cursor", "chats", "*", session_id, "store.db"))
    return hits[0] if hits else ""


def _varint(b: bytes, i: int) -> Tuple[int, int]:
    v = s = 0
    while True:
        c = b[i]
        i += 1
        v |= (c & 0x7F) << s
        s += 7
        if c < 0x80:
            return v, i


def root_ids(root: bytes) -> Tuple[List[str], int]:
    """The leading field-1 message ids of a root blob and the offset where the rest begins."""
    ids: List[str] = []
    i = 0
    while i < len(root):
        key, j = _varint(root, i)
        if key != 0x0A:
            break
        ln, k = _varint(root, j)
        if ln != 32:
            break
        ids.append(root[k:k + 32].hex())
        i = k + 32
    return ids, i


def _msg(data: bytes) -> Dict[str, Any]:
    try:
        m = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return {}
    return m if isinstance(m, dict) else {}


def _text(m: Dict[str, Any]) -> str:
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(str(b.get("text") or "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _norm(s: str) -> str:
    return " ".join(str(s or "").split())


def _query(m: Dict[str, Any]) -> Optional[str]:
    if m.get("role") != "user":
        return None
    hit = _Q.search(_text(m))
    return _norm(hit.group(1)) if hit else None


def _exchange_text(session_id: str, cut_ts: float, role: str, text: str) -> str:
    if role == "user" and text:
        return _norm(text)
    try:
        from chat_readers import cursor as _c
        from transplant.ir import norm_ts
        for t in _c.cursor_read(session_id):
            if t.get("role") == "user" and abs(float(norm_ts(t.get("ts"))) - float(cut_ts)) < TOL:
                return _norm(t.get("text") or "")
    except Exception:
        pass
    return ""


def cut_length(msgs: List[Dict[str, Any]], user_text: str, role: str = "assistant", text: str = "") -> int:
    """How many messages the fork keeps; 0 when the row can't be placed."""
    want_q = user_text[:200]
    if not want_q:
        return 0
    start = None
    for i, m in enumerate(msgs):
        q = _query(m)
        if q is not None and q.startswith(want_q):
            start = i
    if start is None:
        return 0
    if role == "user":
        return start + 1
    end = next((j for j in range(start + 1, len(msgs)) if _query(msgs[j]) is not None), len(msgs))
    replies = [j for j in range(start + 1, end) if msgs[j].get("role") == "assistant" and _norm(_text(msgs[j]))]
    want = _norm(text)[:200]
    if want and replies:
        for j in replies[:-1]:
            if _norm(_text(msgs[j])).startswith(want):
                end = j + 1
                break
    return end if end > start + 1 else 0


def fork_at(session_id: str, cut_ts: float, role: str = "assistant", text: str = "",
            chat: Optional[Dict[str, Any]] = None, store: str = "", user_text: str = "") -> str:
    src = store or _store(session_id)
    if not src:
        return ""
    con = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=5)
    try:
        meta_key, meta_hex = con.execute("SELECT key, value FROM meta LIMIT 1").fetchone()
        meta = json.loads(bytes.fromhex(meta_hex))
        blobs = dict(con.execute("SELECT id, data FROM blobs"))
        head = blobs.get(meta.get("latestRootBlobId") or "")
        if head is None:
            return ""
        ids, tail_at = root_ids(head)
        msgs = [_msg(blobs.get(h, b"")) for h in ids]
        n = cut_length(msgs, user_text or _exchange_text(session_id, cut_ts, role, text), role, text)
        if not n:
            return ""
        want = ids[:n]
        root_id = next((k for k, v in blobs.items() if root_ids(v)[0] == want), "")
        new_root = b""
        if not root_id:
            new_root = b"".join(b"\x0a\x20" + bytes.fromhex(h) for h in want) + head[tail_at:]
            root_id = hashlib.sha256(new_root).hexdigest()
        new_id = str(uuid.uuid4())
        dst_dir = os.path.join(os.path.dirname(os.path.dirname(src)), new_id)
        os.makedirs(dst_dir, exist_ok=True)
        dst = os.path.join(dst_dir, "store.db")
        out = sqlite3.connect(dst)
        try:
            con.backup(out)
            meta.update(agentId=new_id, latestRootBlobId=root_id, name=f"{meta.get('name') or 'Agent'} (fork)")
            with out:
                if new_root:
                    out.execute("INSERT OR REPLACE INTO blobs (id, data) VALUES (?, ?)", (root_id, new_root))
                out.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(meta).encode().hex(), meta_key))
        finally:
            out.close()
        return new_id
    except (sqlite3.Error, ValueError, TypeError):
        return ""
    finally:
        con.close()
