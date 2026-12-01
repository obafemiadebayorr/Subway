"""Copilot: native fork at any turn.

A Copilot CLI session is ~/.copilot/session-state/<uuid>/: events.jsonl (one event per line,
linked by parentId) and workspace.yaml (its id, cwd, name). The fork writes a NEW session dir with
the events up to the HUD row (session.start re-stamped with the new id) and the workspace with the
new id, so `copilot --resume <new id>` continues it. Checkpoints describe later turns and are not
copied. The source dir is never written.
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from typing import Any, Dict, List, Optional

TOL = 0.002


def _root() -> str:
    return os.path.join(os.environ.get("COPILOT_HOME") or os.path.join(os.path.expanduser("~"), ".copilot"),
                        "session-state")


def _ts(v: Any) -> Optional[float]:
    try:
        from transplant.ir import norm_ts
        t = float(norm_ts(v))
    except Exception:
        return None
    return t or None


def _norm(s: Any) -> str:
    return " ".join(str(s or "").split())


def _human(e: Dict[str, Any]) -> bool:
    return e.get("type") == "user.message" and bool(_norm((e.get("data") or {}).get("content")))


def cut_events(events: List[Dict[str, Any]], cut_ts: float, role: str = "assistant", text: str = "") -> List[Dict[str, Any]]:
    """Events up to and including the row; [] when the row can't be placed."""
    want = _norm(text)[:200]
    hits = [i for i, e in enumerate(events)
            if _human(e) and (t := _ts(e.get("timestamp"))) is not None and abs(t - float(cut_ts)) < TOL]
    if role == "user" and want:  # transplanted primers can share one timestamp: the text decides
        hits = [i for i in hits if _norm(events[i]["data"].get("content")).startswith(want)] or hits
    if not hits:
        return []
    start = hits[-1]
    if role == "user":
        return events[:start + 1]
    nxt = next((j for j in range(start + 1, len(events)) if _human(events[j])), len(events))
    ans = [j for j in range(start + 1, nxt) if str(events[j].get("type") or "").startswith("assistant.")]
    if not ans:
        return []
    end = ans[-1] + 1
    replies = [j for j in ans if events[j].get("type") == "assistant.message" and _norm((events[j].get("data") or {}).get("content"))]
    if want and replies:
        for j in replies[:-1]:
            if _norm(events[j]["data"].get("content")).startswith(want):
                end = next((k + 1 for k in ans if k > j and events[k].get("type") == "assistant.turn_end"), j + 1)
                break
    return events[:end]


def fork_at(session_id: str, cut_ts: float, role: str = "assistant", text: str = "",
            chat: Optional[Dict[str, Any]] = None, root: str = "") -> str:
    base = root or _root()
    src = os.path.join(base, session_id)
    ev_path = os.path.join(src, "events.jsonl")
    if not session_id or not os.path.isfile(ev_path):
        return ""
    events: List[Dict[str, Any]] = []
    with open(ev_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if isinstance(o, dict):
                events.append(o)
    kept = cut_events(events, cut_ts, role, text)
    if not kept:
        return ""
    new_id = str(uuid.uuid4())
    dst = os.path.join(base, new_id)
    tmp = dst + ".tmp"
    os.makedirs(tmp)
    try:
        for sub in ("files", "research"):
            if os.path.isdir(os.path.join(src, sub)):
                shutil.copytree(os.path.join(src, sub), os.path.join(tmp, sub))
        os.makedirs(os.path.join(tmp, "checkpoints"), exist_ok=True)
        with open(os.path.join(tmp, "events.jsonl"), "w", encoding="utf-8") as f:
            for e in kept:
                if e.get("type") == "session.start":
                    e = dict(e, data=dict(e.get("data") or {}, sessionId=new_id))
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        ws = os.path.join(src, "workspace.yaml")
        if os.path.isfile(ws):
            with open(ws, encoding="utf-8") as f:
                lines = f.read().splitlines()
            out = [f"id: {new_id}" if ln.startswith("id: ") else ln for ln in lines]
            with open(os.path.join(tmp, "workspace.yaml"), "w", encoding="utf-8") as f:
                f.write("\n".join(out) + "\n")
        os.replace(tmp, dst)
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)
        return ""
    return new_id
