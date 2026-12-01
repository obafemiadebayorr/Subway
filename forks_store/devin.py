"""Devin: native fork at any turn.

A Devin CLI session lives in ~/.local/share/devin/cli/sessions.db: a `sessions` row whose
main_chain_id names the leaf of a node forest in `message_nodes` (parent_node_id links). The fork
copies the chain from the root up to the HUD row into a NEW session row (main_chain_id = the cut
node), so `devin --resume <new id>` continues from there. The source session is never written.
Desktop (acp-messages) sessions are not resumable by the CLI: they return "" and transplant.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from typing import Any, Dict, List, Optional

TOL = 0.002


def _db() -> str:
    try:
        from chat_readers import devin as _d
        return _d._cli_sessions_db()
    except Exception:
        return ""


def _ts(v: Any) -> Optional[float]:
    try:
        from transplant.ir import norm_ts
        t = float(norm_ts(v))
    except Exception:
        return None
    return t or None


def _msg(node: Dict[str, Any]) -> Dict[str, Any]:
    raw = node.get("chat_message")
    try:
        m = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return m if isinstance(m, dict) else {}


def _text(m: Dict[str, Any]) -> str:
    c = m.get("content")
    if isinstance(c, str):
        return c.strip()
    if isinstance(c, list):
        return "\n".join(str(b.get("text") or "").strip() for b in c if isinstance(b, dict) and b.get("text")).strip()
    return ""


def _node_ts(node: Dict[str, Any], m: Dict[str, Any]) -> Optional[float]:
    meta = m.get("metadata") if isinstance(m.get("metadata"), dict) else {}
    return _ts(meta.get("created_at")) or _ts(node.get("created_at"))


def cut_chain(chain: List[Dict[str, Any]], cut_ts: float, role: str = "assistant", text: str = "") -> List[Dict[str, Any]]:
    """The chain (root first) up to and including the row; [] when the row can't be placed."""
    msgs = [_msg(n) for n in chain]
    human = [m.get("role") == "user" and bool(_text(m)) for m in msgs]
    start = None
    for i, n in enumerate(chain):
        t = _node_ts(n, msgs[i]) if human[i] else None
        if t is not None and abs(t - float(cut_ts)) < TOL:
            start = i
    if start is None:
        return []
    if role == "user":
        return chain[:start + 1]
    end = next((j for j in range(start + 1, len(chain)) if human[j]), len(chain))
    replies = [j for j in range(start + 1, end) if msgs[j].get("role") == "assistant" and _text(msgs[j])]
    want = " ".join(str(text or "").split())[:200]
    if want and replies:
        for j in replies[:-1]:
            if " ".join(_text(msgs[j]).split()).startswith(want):
                end = j + 1
                break
    return chain[:end] if end > start + 1 else []


def fork_at(session_id: str, cut_ts: float, role: str = "assistant", text: str = "",
            chat: Optional[Dict[str, Any]] = None, db_path: str = "") -> str:
    db_path = db_path or _db()
    if not db_path or not session_id:
        return ""
    con = sqlite3.connect(db_path, timeout=5)
    try:
        con.row_factory = sqlite3.Row
        sess = con.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if sess is None or sess["main_chain_id"] is None:
            return ""
        nodes = {r["node_id"]: dict(r) for r in con.execute(
            "SELECT * FROM message_nodes WHERE session_id=?", (session_id,))}
        chain: List[Dict[str, Any]] = []
        cur, seen = sess["main_chain_id"], set()
        while cur is not None and cur in nodes and cur not in seen:
            seen.add(cur)
            chain.append(nodes[cur])
            cur = nodes[cur].get("parent_node_id")
        chain.reverse()
        kept = cut_chain(chain, cut_ts, role, text)
        if not kept:
            return ""
        new_id = f"{session_id}-fork-{secrets.token_hex(3)}"
        row = dict(sess)
        row.update(id=new_id, main_chain_id=kept[-1]["node_id"],
                   title=f"{row.get('title') or session_id} (fork)")
        cols = list(row)
        with con:
            con.execute(f"INSERT INTO sessions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [row[c] for c in cols])
            for n in kept:
                n = {k: v for k, v in n.items() if k != "row_id"}
                n["session_id"] = new_id
                ks = list(n)
                con.execute(f"INSERT INTO message_nodes ({','.join(ks)}) VALUES ({','.join('?' * len(ks))})",
                            [n[k] for k in ks])
        return new_id
    except sqlite3.Error:
        return ""
    finally:
        con.close()
