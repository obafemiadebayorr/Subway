"""Spin lineage tracking for re-spun workers."""

from __future__ import annotations

import datetime as _dt
import difflib
import os
from typing import Any, Optional

_ELIGIBLE_STATUSES = frozenset({"budget_stopped", "failed", "timed_out", "stopped"})
_MAX_AGE_SECONDS = 3 * 3600
_MAX_ATTEMPTS = 2
_SIMILARITY_THRESHOLD = 0.6


def _parse_ts(val: Any) -> Optional[float]:
    """Parse an ISO timestamp string or numeric epoch into a float epoch."""
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        s = val.strip()
        try:
            return float(s)
        except ValueError:
            pass
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = _dt.datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_dt.timezone.utc)
            return dt.timestamp()
        except Exception:
            return None
    return None


def _norm_dir(path: Optional[str]) -> str:
    if not path:
        return ""
    return os.path.realpath(path)


def find_parent(
    role: str,
    prompt: str,
    project_dir: Optional[str],
    workers: list[dict[str, Any]],
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Find the most recent eligible stopped/failed parent worker for the same task."""
    if now is None:
        now = _dt.datetime.now(_dt.timezone.utc).timestamp()

    target_dir = _norm_dir(project_dir)
    target_role = (role or "").strip().lower()
    target_prompt = (prompt or "")[:2000]

    best_meta: Optional[dict[str, Any]] = None
    best_ts: float = -1.0

    for meta in workers or []:
        if not isinstance(meta, dict):
            continue
        if meta.get("status") not in _ELIGIBLE_STATUSES:
            continue
        if meta.get("superseded_by"):
            continue

        completed_ts = _parse_ts(meta.get("completed_at"))
        if completed_ts is None:
            continue
        if (now - completed_ts) > _MAX_AGE_SECONDS or (now - completed_ts) < -60:
            continue

        meta_dir = _norm_dir(meta.get("project_dir"))
        if meta_dir != target_dir:
            continue

        meta_role = (meta.get("role") or "").strip().lower()
        role_match = bool(target_role and target_role == meta_role)
        if not role_match:
            meta_prompt = (meta.get("prompt") or "")[:2000]
            ratio = difflib.SequenceMatcher(None, target_prompt, meta_prompt).ratio()
            if ratio < _SIMILARITY_THRESHOLD:
                continue

        if completed_ts > best_ts:
            best_ts = completed_ts
            best_meta = meta

    return best_meta


def apply_lineage(
    parent: dict[str, Any],
    kwargs: dict[str, Any],
) -> tuple[dict[str, Any], str, str]:
    """Apply budget carry-over, retry cap, and lineage prompt prefix from parent."""
    pid = parent["id"]
    attempt = int(parent.get("heal_attempt") or 0) + 1
    if attempt > _MAX_ATTEMPTS:
        return (
            kwargs,
            "",
            f"{pid} was already retried twice; pass fresh=True to start a new lineage",
        )

    out = dict(kwargs)
    usage = parent.get("usage") or {}
    spent = (
        int(usage.get("input") or 0)
        + int(usage.get("output") or 0)
        + int(usage.get("thinking") or 0)
    )
    pmax = int((parent.get("budget") or {}).get("max_tokens") or 0)
    edited = bool(
        parent.get("files_changed")
        or parent.get("changed_files")
        or parent.get("merged")
    )
    if pmax and (not out.get("max_tokens") or int(out["max_tokens"]) > pmax):
        out["max_tokens"] = max(20000, pmax - spent) if edited else pmax

    status = parent.get("status") or "stopped"
    report = parent.get("report") or parent.get("result") or ""
    report_part = f"Its report: {report[:1200]} " if report else ""
    prefix = (
        f"[LINEAGE] Continues {pid} (attempt {attempt}/{_MAX_ATTEMPTS}), "
        f"which ended {status}. "
        f"{report_part}"
        "Do not re-read what it already read; edit first.\n\n"
    )
    out["prompt"] = prefix + (out.get("prompt") or "")
    out["_heal_parent"] = pid
    out["_heal_attempt"] = attempt

    note = (
        f"[LINEAGE] continues {pid} (attempt {attempt}/{_MAX_ATTEMPTS}); "
        f"max_tokens {out.get('max_tokens')}"
    )
    return out, note, ""
