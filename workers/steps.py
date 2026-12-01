"""Ordered tool step plans for Subway workers."""

from __future__ import annotations

import json
import os
import tempfile
import time
from typing import Any, Dict, List, Optional

VALID_KINDS = ("skill", "mcp", "app", "tool")
VALID_ON_FAIL = ("retry", "stop", "skip")
VALID_STATUSES = ("ok", "failed", "skipped")
MAX_STEPS = 12
MAX_OUTPUT_CHARS = 1500


def _get_subway_dir() -> str:
    """Resolve SUBWAY_DIR from server module, env, or ~/.subway."""
    try:
        import server as _s
        d = getattr(_s, "SUBWAY_DIR", None)
        if d:
            return str(d)
    except Exception:
        pass
    return os.environ.get("SUBWAY_DIR") or os.path.join(os.path.expanduser("~"), ".subway")


def _state_path(worker_id: str) -> str:
    """Return the path to a worker's step state JSON file."""
    safe_id = os.path.basename(str(worker_id).strip())
    return os.path.join(_get_subway_dir(), "worker_steps", f"{safe_id}.json")


def _atomic_write_json(path: str, data: Dict[str, Any]) -> None:
    """Atomically write JSON data to path using tempfile + os.replace."""
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".steps_", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def normalize(steps: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Normalize and validate up to 12 worker steps."""
    if not steps:
        return []
    out: List[Dict[str, Any]] = []
    for item in steps:
        if not isinstance(item, dict):
            continue
        target = str(item.get("target") or "").strip()
        if not target:
            continue
        kind = str(item.get("kind") or "tool").strip().lower()
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid step kind {kind!r}; expected one of {VALID_KINDS}")
        on_fail = str(item.get("on_fail") or "retry").strip().lower()
        if on_fail not in VALID_ON_FAIL:
            raise ValueError(f"invalid on_fail {on_fail!r}; expected one of {VALID_ON_FAIL}")
        raw_args = item.get("args")
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        raw_retries = item.get("max_retries", 1)
        try:
            max_retries = max(0, int(1 if raw_retries is None else raw_retries))
        except (TypeError, ValueError):
            max_retries = 1
        out.append({
            "n": len(out) + 1,
            "kind": kind,
            "target": target,
            "args": args,
            "on_fail": on_fail,
            "max_retries": max_retries,
        })
        if len(out) >= MAX_STEPS:
            break
    return out


def _format_step_line(step: Dict[str, Any]) -> str:
    """Format a single normalized step line for briefs and next-step prompts."""
    n = step["n"]
    kind = step["kind"]
    target = step["target"]
    args_json = json.dumps(step.get("args") or {}, separators=(",", ":"), sort_keys=True)
    on_fail = step.get("on_fail", "retry")
    base = f"{n}. {kind} {target} args={args_json} on_fail={on_fail}"
    if kind == "skill":
        return f"{base} — borrow_skill(name)"
    if kind == "mcp":
        return f"{base} — hub_call(server, tool)"
    if kind == "app":
        return f"{base} — app_action(app_id, action)"
    return base


def render(steps: List[Dict[str, Any]]) -> str:
    """Render normalized steps into a [SUBWAY STEPS] brief block."""
    header = (
        "[SUBWAY STEPS] Run these in order. After each step call "
        "worker_step(n, status, output) with status ok|failed|skipped and a short "
        "output (<= 1500 chars); the output of step n is given to you when you "
        "start step n+1.\n"
    )
    lines = [_format_step_line(s) for s in steps]
    return header + "\n".join(lines)


def save(worker_id: str, steps: List[Dict[str, Any]]) -> str:
    """Persist initial pending step state for worker_id and return state path."""
    path = _state_path(worker_id)
    records = []
    for s in steps:
        rec = dict(s)
        rec["status"] = "pending"
        rec["tries"] = 0
        rec["output"] = ""
        records.append(rec)
    _atomic_write_json(path, {"worker_id": worker_id, "steps": records})
    return path


def load(worker_id: str) -> Dict[str, Any]:
    """Load step state for worker_id, returning {} if missing or unreadable."""
    if not worker_id:
        return {}
    path = _state_path(worker_id)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def report(worker_id: str, n: int, status: str, output: str = "") -> str:
    """Update step n's status/output and return the next instruction for the worker."""
    if not worker_id:
        return "Error: unknown worker_id."
    state = load(worker_id)
    steps = state.get("steps")
    if not isinstance(steps, list) or not steps:
        return f"Error: unknown worker {worker_id!r}."
    norm_status = str(status or "").strip().lower()
    if norm_status not in VALID_STATUSES:
        return f"Error: invalid status {status!r}; expected ok|failed|skipped."

    target_idx: Optional[int] = None
    for idx, s in enumerate(steps):
        if s.get("n") == n:
            target_idx = idx
            break
    if target_idx is None:
        return f"Error: step {n} not found for worker {worker_id!r}."

    step = steps[target_idx]
    _rows = [r for r in audit_rows(worker_id) if r.get("step") == n]
    if norm_status == "ok" and _rows and not any(r.get("ok") for r in _rows):  # every audited call for this step failed
        norm_status, output = "failed", f"[audit: every call for step {n} failed: {_rows[-1].get('note', '')}] {output or ''}"
    trimmed_output = str(output or "")[:MAX_OUTPUT_CHARS]
    tries = int(step.get("tries") or 0) + 1
    step["tries"] = tries
    step["output"] = trimmed_output
    step["ts"] = time.time()
    step["status"] = norm_status

    path = _state_path(worker_id)
    if norm_status == "failed":
        on_fail = step.get("on_fail", "retry")
        max_retries = int(step.get("max_retries", 1))
        if on_fail == "retry" and tries <= max_retries:
            _atomic_write_json(path, state)
            return f"Retry step {n} only (try {tries} of {max_retries})."
        if on_fail == "skip":
            step["status"] = "skipped"
        else:
            _atomic_write_json(path, state)
            return f"Stop: step {n} failed. Report the failure and end."

    _atomic_write_json(path, state)
    if target_idx + 1 < len(steps):
        nxt = steps[target_idx + 1]
        return (
            f"Step {n} done. Next: step {nxt['n']} {_format_step_line(nxt)}. "
            f"Previous output: {trimmed_output}"
        )
    return "All steps done."


def t_worker_step(n: int, status: str, output: str = "", worker_id: str = "") -> str:
    """MCP tool entry point for workers to report step completion."""
    wid = str(worker_id or os.environ.get("SUBWAY_WORKER_ID") or "").strip()
    if not wid:
        return "Error: SUBWAY_WORKER_ID is not set."
    return report(wid, int(n), status, output)


def _audit_path() -> str:
    """Return the path to the worker tool audit JSONL file."""
    return os.path.join(_get_subway_dir(), "worker_tool_audit.jsonl")


def audit(kind: str, target: str, ok: bool = True, note: str = "") -> None:
    """Append one tool-use record for the calling worker to <subway dir>/worker_tool_audit.jsonl. No worker -> no-op. Never raises."""
    try:
        worker_id = (os.environ.get("SUBWAY_WORKER_ID") or "").strip()
        if not worker_id:
            return
        from datetime import datetime, timezone

        step: Optional[int] = None
        state = load(worker_id)
        if isinstance(state, dict):
            for s in state.get("steps") or []:
                if isinstance(s, dict) and s.get("status") == "pending":
                    step = s.get("n")
                    break
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "worker_id": worker_id,
            "step": step,
            "kind": str(kind or ""),
            "target": str(target or ""),
            "ok": bool(ok),
            "note": str(note or "")[:300],
        }
        path = _audit_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def audit_rows(worker_id: str, limit: int = 200) -> list:
    """Read worker_tool_audit.jsonl and return the last `limit` rows for worker_id."""
    path = _audit_path()
    if not os.path.exists(path):
        return []
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if isinstance(rec, dict) and rec.get("worker_id") == worker_id:
                    rows.append(rec)
    except Exception:
        return []
    if limit <= 0:
        return []
    return rows[-limit:]
