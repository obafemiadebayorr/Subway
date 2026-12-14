"""Compact live state card for a chat (workers, spawned threads, board tasks).

Pure and never raises; returns "" when nothing to show. Used after compaction/reload
and by the my_state MCP tool.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List


_ACTIVE = {"running", "launching", "pending_approval", "awaiting_approval"}
_OPEN_TASK = {"doing", "blocked", "stalled", "handoff", "research"}
_SIX_HOURS = 6 * 60 * 60


def _ts(v: Any) -> float:
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str) and v.strip():
        try:
            import datetime as _dt
            s = v.strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            return _dt.datetime.fromisoformat(s).timestamp()
        except Exception:
            return 0.0
    return 0.0


def _short(s: Any, n: int) -> str:
    t = str(s or "").replace("\n", " ").strip()
    if len(t) > n:
        return t[: n - 1] + "…"
    return t


def build(chat_id: str, max_lines: int = 20) -> str:
    try:
        if not chat_id or not isinstance(chat_id, str):
            return ""
        try:
            max_lines = int(max_lines)
        except Exception:
            max_lines = 20
        if max_lines < 2:
            max_lines = 2

        try:
            import server as _s  # noqa: F401
        except Exception:
            _s = None  # type: ignore[assignment]

        now = time.time()
        sections: List[str] = []

        # Workers launched by this chat
        try:
            workers = []
            if _s is not None and hasattr(_s, "_all_workers"):
                workers = _s._all_workers() or []
            active, ended = [], []
            for w in workers:
                try:
                    if not isinstance(w, dict):
                        continue
                    lb = str(w.get("launched_by") or "")
                    tr = str(w.get("thread_root") or "")
                    if chat_id not in (lb, tr):
                        continue
                    status = str(w.get("status") or "")
                    wid = str(w.get("id") or "")
                    role = _short(w.get("role") or "", 40)
                    if status in _ACTIVE:
                        active.append(" · ".join(p for p in (wid, role, status) if p))
                    else:
                        done_at = _ts(w.get("completed_at") or w.get("ended_at") or w.get("finished_at") or w.get("updated_at"))
                        if done_at and (now - done_at) <= _SIX_HOURS:
                            reason = _short(w.get("reason") or w.get("failure_reason") or w.get("error") or "", 60)
                            ended.append(" · ".join(p for p in (wid, role, status, reason) if p))
                except Exception:
                    continue
            if active or ended:
                sections.append("Workers:")
                sections.extend(active)
                sections.extend(ended)
        except Exception:
            pass

        # Spawned threads
        try:
            from threads import spawn as spawn_thread
            reg = spawn_thread.registry() or {}
            tlines = []
            for tid, info in reg.items():
                try:
                    if not isinstance(info, dict):
                        continue
                    if str(info.get("parent") or "") != chat_id:
                        continue
                    name = _short(info.get("name") or tid, 40)
                    kind = _short(info.get("kind") or "", 20)
                    status = _short(info.get("status") or "", 20)
                    tlines.append(f"{tid} · {name} · {kind} · {status}")
                except Exception:
                    continue
            if tlines:
                sections.append("Threads:")
                sections.extend(tlines)
        except Exception:
            pass

        # Board tasks
        try:
            from threads import tasks as thread_tasks
            tasks = thread_tasks.load() or []
            blines = []
            for t in tasks:
                try:
                    if not isinstance(t, dict):
                        continue
                    if str(t.get("status") or "") not in _OPEN_TASK:
                        continue
                    th = str(t.get("thread") or "")
                    ow = str(t.get("owner") or "")
                    if chat_id not in (th, ow):
                        continue
                    tid = str(t.get("id") or "")
                    title = _short(t.get("title") or "", 60)
                    status = str(t.get("status") or "")
                    blines.append(f"{tid} · {title} · {status}")
                except Exception:
                    continue
            if blines:
                sections.append("Tasks:")
                sections.extend(blines)
        except Exception:
            pass

        if not sections:
            return ""

        header = "Subway state for this chat (after compaction/reload):"
        lines = [header] + sections
        if len(lines) > max_lines:
            lines = lines[: max_lines - 1] + ["… more: worker_status / task_list"]
        return "\n".join(lines)
    except Exception:
        return ""
