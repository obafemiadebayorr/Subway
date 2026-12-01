"""OpenCode: native fork at any turn, through OpenCode's own API.

OpenCode forks natively (`POST /api/session/<id>/fork {before: <message id>}` on its local
background service copies the history before that message into a child session, recorded with
fork_session_id/fork_boundary). This module only picks the boundary from the HUD row: the next
human message after the row's exchange (none = the full history), or the message right after a
user row. The store is read read-only; OpenCode writes the fork itself.
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

TOL = 0.002


def _db() -> str:
    return os.path.join(os.path.expanduser("~"), ".local", "share", "opencode", "opencode.db")


def _text(data: str) -> str:
    try:
        d = json.loads(data)
    except (ValueError, TypeError):
        return ""
    return " ".join(str(d.get("text") or "").split()) if isinstance(d, dict) else ""


def boundary(rows: List[Tuple[str, str, int, str]], cut_ts: float, role: str = "assistant", text: str = "") -> Optional[str]:
    """rows: (id, type, time_created ms, data) in seq order. The `before` message id; "" = full
    history; None = the row can't be placed."""
    human = [r[1] == "user" and bool(_text(r[3])) for r in rows]
    want = " ".join(str(text or "").split())[:200]
    hits = [i for i, r in enumerate(rows) if human[i] and abs(r[2] / 1000.0 - float(cut_ts)) < TOL]
    if role == "user" and want:
        hits = [i for i in hits if _text(rows[i][3]).startswith(want)] or hits
    if not hits:
        return None
    start = hits[-1]
    if role == "user":
        return rows[start + 1][0] if start + 1 < len(rows) else ""
    nxt = next((j for j in range(start + 1, len(rows)) if human[j]), len(rows))
    if want:  # a mid-exchange reply: cut right after it
        for j in range(start + 1, nxt - 1):
            if rows[j][1] == "assistant" and want and want in _assistant_text(rows[j][0]):
                return rows[j + 1][0]
    return rows[nxt][0] if nxt < len(rows) else ""


def _assistant_text(message_id: str) -> str:
    try:
        con = sqlite3.connect(f"file:{_db()}?mode=ro", uri=True, timeout=5)
        try:
            parts = con.execute("SELECT data FROM session_part WHERE message_id=? AND type='text' ORDER BY ordinal",
                                (message_id,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return ""
    return " ".join(" ".join(_text(p[0]) for p in parts).split())


def fork_at(session_id: str, cut_ts: float, role: str = "assistant", text: str = "",
            chat: Optional[Dict[str, Any]] = None, api=None) -> str:
    try:
        con = sqlite3.connect(f"file:{_db()}?mode=ro", uri=True, timeout=5)
        try:
            srow = con.execute("SELECT directory FROM session_v2 WHERE id=?", (session_id,)).fetchone()
            rows = con.execute("SELECT id, type, time_created, data FROM session_message WHERE session_id=? ORDER BY seq",
                               (session_id,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return ""
    if not srow or not rows:
        return ""
    before = boundary(rows, cut_ts, role, text)
    if before is None:
        return ""
    if api is None:
        from chat_readers.opencode import _opencode_api as api
    try:
        res = api("POST", f"/api/session/{session_id}/fork", srow[0], {"before": before} if before else {})
    except Exception:
        return ""
    data = res.get("data") if isinstance(res, dict) else None
    return str((data or {}).get("id") or "") if isinstance(data, dict) else ""
