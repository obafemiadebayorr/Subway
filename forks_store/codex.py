"""Codex: native fork at any turn.

A Codex session is one rollout file, ~/.codex/sessions/YYYY/MM/DD/rollout-<time>-<id>.jsonl, a
linear log whose turns sit between task_started and task_complete events. The fork copies the
log up to the HUD row into a NEW rollout under a new id (the old id is re-stamped throughout), so
`codex exec resume <new id>` continues it. The source file is never written.
"""

from __future__ import annotations

import glob
import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional

TOL = 0.002
_INJECTED = ("<environment_context>", "<user_instructions>", "<permissions", "<skills", "# AGENTS.md")


def _home() -> str:
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def _ts(v: Any) -> Optional[float]:
    try:
        from transplant.ir import norm_ts
        t = float(norm_ts(v))
    except Exception:
        return None
    return t or None


def _norm(s: Any) -> str:
    return " ".join(str(s or "").split())


def _text(o: Dict[str, Any]) -> str:
    c = (o.get("payload") or {}).get("content")
    if isinstance(c, list):
        return "\n".join(str(b.get("text") or "") for b in c if isinstance(b, dict))
    return str(c or "")


def _human(o: Dict[str, Any]) -> bool:
    p = o.get("payload") or {}
    if o.get("type") != "response_item" or p.get("type") != "message" or p.get("role") != "user":
        return False
    t = _text(o).lstrip()
    return bool(t) and not t.startswith(_INJECTED)


def _assistant(o: Dict[str, Any]) -> bool:
    p = o.get("payload") or {}
    return o.get("type") == "response_item" and p.get("type") == "message" and p.get("role") == "assistant"


def _evt(o: Dict[str, Any], kind: str) -> bool:
    return o.get("type") == "event_msg" and (o.get("payload") or {}).get("type") == kind


def cut_lines(rows: List[Dict[str, Any]], cut_ts: float, role: str = "assistant", text: str = "") -> int:
    """How many rollout lines the fork keeps; 0 when the row can't be placed."""
    want = _norm(text)[:200]
    hits = [i for i, o in enumerate(rows) if _human(o) and (t := _ts(o.get("timestamp"))) is not None
            and abs(t - float(cut_ts)) < TOL]
    if role == "user" and want:
        hits = [i for i in hits if _norm(_text(rows[i])).startswith(want)] or hits
    if not hits:
        return 0
    start = hits[-1]
    if role == "user":
        return start + 1
    nxt = next((j for j in range(start + 1, len(rows)) if _human(rows[j]) or _evt(rows[j], "task_started")), len(rows))
    done = [j for j in range(start + 1, nxt) if _evt(rows[j], "task_complete")]
    replies = [j for j in range(start + 1, nxt) if _assistant(rows[j]) and _norm(_text(rows[j]))]
    if not replies:
        return 0
    end = (done[-1] if done else replies[-1]) + 1
    if want:
        for j in replies[:-1]:
            if _norm(_text(rows[j])).startswith(want):
                end = j + 1
                break
    return end


def _rollout(session_id: str, chat: Dict[str, Any]) -> str:
    p = str(chat.get("path") or "")
    if p and os.path.isfile(p):
        return p
    hits = glob.glob(os.path.join(_home(), "sessions", "*", "*", "*", f"rollout-*-{session_id}.jsonl"))
    return hits[0] if hits else ""


def fork_at(session_id: str, cut_ts: float, role: str = "assistant", text: str = "",
            chat: Optional[Dict[str, Any]] = None) -> str:
    src = _rollout(session_id, dict(chat or {}))
    if not src:
        return ""
    raw: List[str] = []
    rows: List[Dict[str, Any]] = []
    with open(src, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if isinstance(o, dict):
                raw.append(line)
                rows.append(o)
    n = cut_lines(rows, cut_ts, role, text)
    if not n or not rows or rows[0].get("type") != "session_meta":
        return ""
    old = str((rows[0].get("payload") or {}).get("id") or session_id)
    new_id = str(uuid.uuid4())
    now = time.time()
    day = time.strftime("%Y/%m/%d", time.localtime(now)).split("/")
    stamp = time.strftime("%Y-%m-%dT%H-%M-%S", time.localtime(now))
    d = os.path.join(_home(), "sessions", *day)
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, f"rollout-{stamp}-{new_id}.jsonl")
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for line in raw[:n]:
            f.write(line.replace(old, new_id) + "\n")
    os.replace(tmp, dst)
    return new_id
