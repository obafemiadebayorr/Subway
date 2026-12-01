"""Antigravity (agy CLI): native fork at any turn.

An agy CLI conversation is antigravity-cli/conversations/<id>.db (`steps` keyed by step index,
`gen_metadata` per model generation, protobuf blobs that embed the conversation and trajectory
ids) plus brain/<id>/.system_generated/logs/transcript_full.jsonl (one line per step, with
step_index and created_at). The fork copies the db under a NEW id, drops the steps after the HUD
row, re-stamps both ids (same-length UUIDs, so the protobuf lengths stay valid), and writes the
transcript up to the row, so `agy --conversation <new id>` continues it. The source is never
written. IDE conversations without a CLI db return "" (transplant).
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from typing import Any, Dict, List, Optional

TOL = 0.002


def _cli_dir() -> str:
    try:
        from chat_readers import antigravity as _a
        return _a._agy_cli_dir()
    except Exception:
        return os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli")


def _ts(v: Any) -> Optional[float]:
    try:
        from transplant.ir import norm_ts
        t = float(norm_ts(v))
    except Exception:
        return None
    return t or None


def _human(o: Dict[str, Any]) -> bool:
    return o.get("type") == "USER_INPUT" and str(o.get("source") or "").startswith("USER")


def last_step(lines: List[Dict[str, Any]], cut_ts: float, role: str = "assistant", text: str = "") -> Optional[int]:
    """The last step index the fork keeps; None when the row can't be placed."""
    hits = [i for i, o in enumerate(lines) if _human(o) and (t := _ts(o.get("created_at"))) is not None
            and abs(t - float(cut_ts)) < TOL]
    want = " ".join(str(text or "").split())[:200]
    if role == "user" and want:
        hits = [i for i in hits if want in " ".join(str(lines[i].get("content") or "").split())] or hits
    if not hits:
        return None
    start = hits[-1]
    if role == "user":
        return int(lines[start].get("step_index") or 0)
    nxt = next((j for j in range(start + 1, len(lines)) if _human(lines[j])), len(lines))
    body = lines[start + 1:nxt]
    if not any(o.get("type") == "PLANNER_RESPONSE" for o in body):
        return None
    end = body[-1]
    if want:
        replies = [o for o in body if o.get("type") == "PLANNER_RESPONSE" and o.get("content")]
        for o in replies[:-1]:
            if " ".join(str(o["content"]).split()).startswith(want):
                end = o
                break
    return int(end.get("step_index") or 0)


def fork_at(session_id: str, cut_ts: float, role: str = "assistant", text: str = "",
            chat: Optional[Dict[str, Any]] = None, base: str = "") -> str:
    base = base or _cli_dir()
    src_db = os.path.join(base, "conversations", f"{session_id}.db")
    tr = os.path.join(base, "brain", session_id, ".system_generated", "logs", "transcript_full.jsonl")
    if not (os.path.isfile(src_db) and os.path.isfile(tr)):
        return ""
    lines: List[Dict[str, Any]] = []
    with open(tr, encoding="utf-8", errors="replace") as f:
        for ln in f:
            try:
                o = json.loads(ln)
            except ValueError:
                continue
            if isinstance(o, dict):
                lines.append(o)
    last = last_step(lines, cut_ts, role, text)
    if last is None:
        return ""
    new_id = str(uuid.uuid4())
    dst_db = os.path.join(base, "conversations", f"{new_id}.db")
    src = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=5)
    try:
        src.execute("SELECT 1 FROM steps LIMIT 1")
    except sqlite3.Error:  # read-only opens can fail on these files; with no WAL pending, immutable is exact
        src.close()
        if os.path.exists(src_db + "-wal"):
            return ""
        src = sqlite3.connect(f"file:{src_db}?immutable=1", uri=True, timeout=5)
    out = sqlite3.connect(dst_db)
    try:
        src.backup(out)
        old_traj = (out.execute("SELECT trajectory_id FROM trajectory_meta LIMIT 1").fetchone() or [""])[0] or ""
        swaps = [(session_id, new_id)] + ([(old_traj, str(uuid.uuid4()))] if len(old_traj) == 36 else [])
        kept_gens = sum(1 for o in lines if o.get("type") == "PLANNER_RESPONSE" and int(o.get("step_index") or 0) <= last)
        with out:
            out.execute("DELETE FROM steps WHERE idx > ?", (last,))
            out.execute("DELETE FROM gen_metadata WHERE idx >= ?", (kept_gens,))
            tables = [r[0] for r in out.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for t in tables:
                cols = [r[1] for r in out.execute(f'PRAGMA table_info("{t}")')]
                for row in out.execute(f'SELECT rowid, * FROM "{t}"').fetchall():
                    changes = {}
                    for c, v in zip(cols, row[1:]):
                        nv = v
                        for a, b in swaps:
                            if isinstance(nv, bytes):
                                nv = nv.replace(a.encode(), b.encode())
                            elif isinstance(nv, str):
                                nv = nv.replace(a, b)
                        if nv != v:
                            changes[c] = nv
                    if changes:
                        out.execute(f'UPDATE "{t}" SET {", ".join(f"`{c}`=?" for c in changes)} WHERE rowid=?',
                                    [*changes.values(), row[0]])
    except sqlite3.Error:
        out.close()
        src.close()
        for p in (dst_db, dst_db + "-wal", dst_db + "-shm"):
            if os.path.exists(p):
                os.remove(p)
        return ""
    out.close()
    src.close()
    logs = os.path.join(base, "brain", new_id, ".system_generated", "logs")
    os.makedirs(logs, exist_ok=True)
    with open(os.path.join(logs, "transcript_full.jsonl"), "w", encoding="utf-8") as f:
        for o in lines:
            if int(o.get("step_index") or 0) <= last:
                f.write(json.dumps(o, ensure_ascii=False) + "\n")
    return new_id
