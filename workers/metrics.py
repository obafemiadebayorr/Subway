"""Work done, as numbers: commits, lines, files, tasks and worker outcomes over a window.

Computed on request from git and the worker records; nothing runs in the background.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from typing import Any, Dict, Optional

import server as _s

_WORKER_IN_SUBJECT = re.compile(r"\(worker (worker_[0-9a-f]{6})\)")


def _ts(v: Any) -> float:
    """Epoch seconds from a number or an ISO-8601 string; 0 when unknown."""
    try:
        return float(v)
    except (TypeError, ValueError):
        pass
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(v)).timestamp()
    except Exception:
        return 0.0


def _git_numstat(project_dir: str, since_ts: float) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", project_dir, "log", f"--since=@{int(since_ts)}", "--no-merges",
             "--numstat", "--format=@@%H|%s"],
            capture_output=True, text=True, timeout=20)
        return out.stdout if out.returncode == 0 else ""
    except Exception:
        return ""


def _git_merges(project_dir: str, since_ts: float) -> int:
    try:
        out = subprocess.run(["git", "-C", project_dir, "rev-list", "--count", "--merges",
                              f"--since=@{int(since_ts)}", "HEAD"], capture_output=True, text=True, timeout=20)
        return int(out.stdout.strip() or 0) if out.returncode == 0 else 0
    except Exception:
        return 0


def compute(days: float = 1.0, project_dir: str = "", now: Optional[float] = None) -> Dict[str, Any]:
    now = time.time() if now is None else now
    since = now - max(0.04, float(days or 1)) * 86400
    project_dir = project_dir or os.getcwd()
    workers = {}
    try:
        workers = {str(w.get("id") or w.get("worker_id")): w for w in (_s._all_workers() or [])}
    except Exception:
        pass

    commits = added = removed = 0
    files = set()
    by_provider: Dict[str, Dict[str, int]] = {}
    cur_prov = "you"
    for line in _git_numstat(project_dir, since).splitlines():
        if line.startswith("@@"):
            commits += 1
            m = _WORKER_IN_SUBJECT.search(line)
            w = workers.get(m.group(1)) if m else None
            cur_prov = str((w or {}).get("provider") or ("worker" if m else "you"))
            by_provider.setdefault(cur_prov, {"commits": 0, "added": 0, "removed": 0})["commits"] += 1
            continue
        parts = line.split("\t")
        if len(parts) == 3:
            a = int(parts[0]) if parts[0].isdigit() else 0
            r = int(parts[1]) if parts[1].isdigit() else 0
            added += a
            removed += r
            files.add(parts[2])
            bp = by_provider.setdefault(cur_prov, {"commits": 0, "added": 0, "removed": 0})
            bp["added"] += a
            bp["removed"] += r

    outcomes = {"completed": 0, "failed": 0, "stopped": 0, "running": 0, "no_edit_builders": 0}
    by_type: Dict[str, Dict[str, int]] = {}
    for w in workers.values():
        if _ts(w.get("started_at") or w.get("created") or w.get("created_at")) < since:
            continue
        st = str(w.get("status") or "")
        if st == "completed":
            outcomes["completed"] += 1
        elif st in ("running", "starting", "launching"):
            outcomes["running"] += 1
        elif st in ("budget_stopped", "timed_out", "stopped", "rejected"):
            outcomes["stopped"] += 1
        else:
            outcomes["failed"] += 1 if st else 0
        stats = w.get("stats") if isinstance(w.get("stats"), dict) else {}
        wt = str(w.get("work_type") or "unknown")
        bt = by_type.setdefault(wt, {"workers": 0, "lines": 0, "landed_lines": 0, "unlanded_lines": 0})
        bt["workers"] += 1
        lines = int(stats.get("lines_added") or 0) + int(stats.get("lines_removed") or 0)
        bt["lines"] += lines
        if bool(w.get("merged")):
            bt["landed_lines"] += lines
        else:
            bt["unlanded_lines"] += lines
        if ("files:write" in (w.get("capabilities") or []) and st not in ("running", "starting", "launching")
                and "edits" in stats and int(stats.get("edits") or 0) == 0):
            outcomes["no_edit_builders"] += 1

    tasks_done = tasks_open = 0
    try:
        from threads import tasks as thread_tasks
        for t in thread_tasks.list_():
            if t.get("status") == "done" and float(t.get("updated") or 0) >= since:
                tasks_done += 1
            elif t.get("status") not in ("done", "dropped"):
                tasks_open += 1
    except Exception:
        pass

    return {"since": since, "days": days, "commits": commits, "merges": _git_merges(project_dir, since),
            "lines_added": added, "lines_removed": removed, "files_touched": len(files),
            "tasks_done": tasks_done, "tasks_open": tasks_open, "workers": outcomes,
            "by_provider": by_provider, "by_type": by_type}
