"""pi: native fork at any turn.

A pi session is a JSONL file: a `session` header, then entries linked by id/parentId (a tree;
the last entry's chain is the live branch). The fork copies that branch up to the HUD row into a
new file beside the source, under a new session id, so `pi --session <id>` resumes it like any
other pi session. The source file is never written.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional

TOL = 0.002  # HUD rows carry the exchange's start time to the millisecond


def _ts(v: Any) -> Optional[float]:
    try:
        from transplant.ir import norm_ts
        t = float(norm_ts(v))
    except Exception:
        return None
    if t > 1e12:  # pi's message.timestamp is in ms
        t /= 1000.0
    return t or None


def _text(entry: Dict[str, Any]) -> str:
    c = (entry.get("message") or {}).get("content")
    if isinstance(c, str):
        return c.strip()
    if isinstance(c, list):
        return "\n".join(str(b.get("text") or "").strip() for b in c
                         if isinstance(b, dict) and b.get("type") == "text" and b.get("text")).strip()
    return ""


def _role(entry: Dict[str, Any]) -> str:
    return str((entry.get("message") or {}).get("role") or "") if entry.get("type") == "message" else ""


def _human(entry: Dict[str, Any]) -> bool:
    return _role(entry) == "user" and bool(_text(entry))


def _branch(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    body = [e for e in entries if e.get("type") != "session"]
    if not any(e.get("parentId") for e in body):
        return body
    by_id = {str(e["id"]): e for e in body if e.get("id")}
    leaf = next((e for e in reversed(body) if e.get("id")), None)
    out: List[Dict[str, Any]] = []
    seen = set()
    while leaf is not None and str(leaf.get("id")) not in seen:
        seen.add(str(leaf.get("id")))
        out.append(leaf)
        pid = leaf.get("parentId")
        leaf = by_id.get(str(pid)) if pid else None
    out.reverse()
    return out


def _session_file(session_id: str, chat: Dict[str, Any]) -> str:
    p = str(chat.get("path") or "")
    if p and os.path.isfile(p):
        return p
    try:
        from chat_readers import pi as _pi
        for f in _pi.pi_files():
            if os.path.basename(f).endswith(f"_{session_id}.jsonl") or os.path.basename(f) == f"{session_id}.jsonl":
                return f
    except Exception:
        pass
    return ""


def cut_entries(entries: List[Dict[str, Any]], cut_ts: float, role: str = "assistant", text: str = "") -> List[Dict[str, Any]]:
    """The live branch up to and including the row; [] when the row can't be placed."""
    br = _branch(entries)
    start = None
    for i, e in enumerate(br):
        if not _human(e):
            continue
        for v in (e.get("timestamp"), (e.get("message") or {}).get("timestamp")):
            t = _ts(v)
            if t is not None and abs(t - float(cut_ts)) < TOL:
                start = i
    if start is None:
        return []
    if role == "user":
        return br[:start + 1]
    end = next((j for j in range(start + 1, len(br)) if _human(br[j])), len(br))
    want = " ".join(str(text or "").split())[:200]
    replies = [j for j in range(start + 1, end) if _role(br[j]) == "assistant" and _text(br[j])]
    if want and replies:  # a mid-exchange reply (not the exchange's last): stop at the record that holds it
        for j in replies[:-1]:
            if " ".join(_text(br[j]).split()).startswith(want):
                end = j + 1
                break
    return br[:end] if end > start + 1 else []


def fork_at(session_id: str, cut_ts: float, role: str = "assistant", text: str = "",
            chat: Optional[Dict[str, Any]] = None) -> str:
    src = _session_file(session_id, dict(chat or {}))
    if not src:
        return ""
    entries: List[Dict[str, Any]] = []
    with open(src, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if isinstance(o, dict):
                entries.append(o)
    head = next((e for e in entries if e.get("type") == "session"), None)
    kept = cut_entries(entries, cut_ts, role, text)
    if head is None or not kept:
        return ""
    new_id = str(uuid.uuid4())
    now = time.time()
    iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03d}Z"
    header = dict(head, id=new_id, timestamp=iso, parentSession=src)
    dst = os.path.join(os.path.dirname(src), f"{iso.replace(':', '-').replace('.', '-', 1)}_{new_id}.jsonl")
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for o in [header] + kept:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")
    os.replace(tmp, dst)
    return new_id
