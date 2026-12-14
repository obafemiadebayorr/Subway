"""Reopen a previously closed thread without re-running pre-close work."""
from __future__ import annotations

import contextlib
import ntpath
import os
import posixpath
import re
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

_QUOTA_RE = re.compile(r"\b(?:quota|exhausted|rate[\s_-]?limit|429|free limit|allowance|limit reached)\b", re.I)
_RECLAIM_RE = re.compile(r"\b(?:reclaim|take\s+back|undo\s+handoff)\b", re.I)
_HANDOFF_PREFIXES = ("delegated:", "superseded:", "transformed:")
_SETTLED_STATUSES = frozenset({"done", "dropped", "scrapped"})
_INCOMPLETE_STATUSES = frozenset({"todo", "doing", "research", "blocked", "stalled", "handoff", "migrate"})
_PACKET_MAX_CHARS = 60_000
_PROVIDER_SECTION_HINTS = {
    "claude": ("claude code", "claude"),
    "antigravity": ("antigravity", "gemini"),
    "opencode": ("opencode",),
    "pi": ("deepai", "pi"),
    "copilot": ("copilot",),
    "cursor": ("cursor",),
    "apple": ("apple", "local models"),
}


def _path_exists(p: str) -> bool:
    return bool(p) and os.path.exists(p)


def _is_dir(p: str) -> bool:
    return bool(p) and os.path.isdir(p)


def _path_basename(p: str) -> str:
    if not p:
        return ""
    if "\\" in p and not p.startswith("/"):
        return ntpath.basename(p)
    return posixpath.basename(p) if "/" in p else os.path.basename(p)


def _worktree_dirty(wt: str) -> bool:
    if not _is_dir(wt):
        return False
    try:
        res = subprocess.run(
            ["git", "-C", wt, "status", "--porcelain"],
            capture_output=True, text=True, timeout=3,
        )
        return res.returncode == 0 and bool((res.stdout or "").strip())
    except Exception:
        return False


def _provider_has_headroom(provider: str) -> Tuple[bool, str]:
    """Return (has_headroom, note) across all supported providers without provider-only gates."""
    from threads import spawn as _st

    prov = str(provider or "").strip().lower()
    if not prov or prov == "auto":
        return True, ""

    s = getattr(_st, "_s", None)
    if s is not None and hasattr(s, "_model_is_bad"):
        with contextlib.suppress(Exception):
            if s._model_is_bad(prov):
                return False, f"provider {prov} marked bad/exhausted"

    try:
        import cli_tools as _cli
        qfn = getattr(_cli, "t_quota_status", None)
        if callable(qfn):
            try:
                raw = qfn(prov)
            except TypeError:
                raw = qfn()
            if isinstance(raw, dict):
                if "left_pct" in raw:
                    pct = float(raw["left_pct"])
                    if pct <= 4.0:
                        return False, f"{pct:.1f}% left (<= 4% floor)"
                used = int(raw.get("used") or 0)
                limit = int(raw.get("limit") or 0)
                if limit > 0 and used >= limit:
                    return False, "quota limit reached"
            elif isinstance(raw, str) and raw.strip():
                hints = _PROVIDER_SECTION_HINTS.get(prov, (prov,))
                section_lines: List[str] = []
                in_sec = False
                for line in raw.splitlines():
                    low = line.strip().lower()
                    if low.startswith("==="):
                        in_sec = any(h in low for h in hints)
                    elif in_sec:
                        section_lines.append(low)
                sec_text = "\n".join(section_lines) if section_lines else raw.lower()
                if "hit its free limit" in sec_text:
                    return False, f"{prov} hit its free limit"
                for m in re.finditer(r"(\d+(?:\.\d+)?)%\s*left", sec_text):
                    if float(m.group(1)) <= 4.0:
                        return False, f"{m.group(1)}% left (<= 4% floor)"
    except Exception:
        pass
    return True, ""


def _is_quota_closed(ent: Dict[str, Any], workers: List[Dict[str, Any]]) -> bool:
    texts = [
        str(ent.get("close_reason") or ""),
        str(ent.get("last_run_reason") or ""),
    ]
    for w in workers:
        texts.append(str(w.get("reason") or ""))
        texts.append(str(w.get("stop_reason") or ""))
    return any(_QUOTA_RE.search(t) for t in texts if t)


def _fork_context_digest(tid: str, msg: str, ent: Dict[str, Any]) -> str:
    goal = str(ent.get("goal") or "").strip()
    with contextlib.suppress(Exception):
        import forks
        if hasattr(forks, "primer_text"):
            p = forks.primer_text(tid, msg or "Continue from prior context.")
            if isinstance(p, str) and p.strip():
                text = p.strip()[:12000]
                if goal and goal.lower() not in text.lower():
                    text = f"Fork context digest (goal: {goal[:400]})\n\n{text}"
                elif "digest" not in text.lower():
                    text = f"Fork context digest\n\n{text}"
                return text
    runs = ent.get("runs") or []
    return (
        f"Fork context digest from {tid} ({ent.get('name') or tid}):\n"
        + (f"- Original goal: {goal[:400]}\n" if goal else "")
        + f"- Prior runs: {', '.join(runs) if runs else 'none'}\n"
        + (f"- Close reason: {ent.get('close_reason')}\n" if ent.get("close_reason") else "")
    ).strip()


def _settle_stalled_or_empty_runs(runs: List[str]) -> List[str]:
    from threads import spawn as _st

    s = getattr(_st, "_s", None)
    if s is None:
        return []
    stalled_ids: List[str] = []
    for wid in runs:
        w = None
        with contextlib.suppress(Exception):
            w = s._load_worker(wid)
        if not isinstance(w, dict):
            continue
        st = str(w.get("status") or "").strip().lower()
        reply = str(w.get("report") or w.get("response") or "").strip()
        files_changed = int(((w.get("stats") or {}).get("files_changed")) or 0)
        has_patch = bool(w.get("patch_path"))
        if st == "stalled" or (st == "completed" and not reply and files_changed == 0 and not has_patch):
            w["status"] = "stalled"
            w["stall"] = True
            if not w.get("reason"):
                w["reason"] = "Marked stalled on reopen (empty completed result or stalled at close)."
            with contextlib.suppress(Exception):
                s._save_worker(w)
            stalled_ids.append(wid)
    return stalled_ids


def release_thread_locks(tid: str, runs: Optional[List[str]] = None) -> int:
    """Release any workspace locks held by the thread or its runs."""
    from threads import spawn as _st

    s = getattr(_st, "_s", None)
    if s is None:
        return 0
    holders = {str(tid)} | {str(r) for r in (runs or []) if r}
    removed = 0
    try:
        from cli_tools import locks as _locks
        with s._state_lock("locks"):
            data = _locks.load_locks() or {}
            locks_map = data.get("locks")
            if isinstance(locks_map, dict):
                keep = {}
                for fp, entry in locks_map.items():
                    if isinstance(entry, dict) and (
                        str(entry.get("holder") or "") in holders
                        or str(entry.get("peer_id") or "") == tid
                    ):
                        removed += 1
                        continue
                    keep[fp] = entry
                if removed:
                    data["locks"] = keep
                    _locks.save_locks(data)
    except Exception:
        pass
    return removed


def _discard_pre_close_queued(tid: str, runs: List[str], closed_at: float) -> None:
    from threads import spawn as _st

    s = getattr(_st, "_s", None)
    with contextlib.suppress(Exception):
        from worker_supervision import thread_wake
        thread_wake.cancel_thread(tid)
        keys = {tid} | {str(r) for r in runs if r}
        with thread_wake._file_lock():
            pending = thread_wake._load_pending_locked()
            changed = False
            for k in list(pending.keys()):
                if k in keys:
                    pending.pop(k, None)
                    thread_wake._PENDING.pop(k, None)
                    changed = True
            if changed:
                thread_wake._save_pending_locked(pending)

    if s is None:
        return

    for wid in runs:
        with contextlib.suppress(Exception):
            w = s._load_worker(wid)
            if isinstance(w, dict):
                dirty = False
                for key in ("pending_doctor", "pending_reroute", "budget_relaunch", "after", "then_pending"):
                    if key in w:
                        w.pop(key, None)
                        dirty = True
                if dirty:
                    s._save_worker(w)

    with contextlib.suppress(Exception):
        import schedules as _sched
        # schedules.json is a list; store._load_json only returns dicts, so read it through its module.
        items = _sched.list_()
        if isinstance(items, list):
            for it in list(items):
                if not isinstance(it, dict):
                    continue
                owner = str(it.get("thread") or it.get("owner") or "")
                created = float(it.get("created") or it.get("created_at") or 0)
                if owner == tid and (not closed_at or created <= float(closed_at)):
                    sid = str(it.get("id") or "")
                    if sid:
                        _sched.remove(sid)


def _reconcile_board_tasks(
    tid: str,
    ent_name: str,
    msg: str,
    runs: List[str],
    live_threads: set,
) -> Tuple[List[str], List[str]]:
    from threads import spawn as _st

    incomplete_lines: List[str] = []
    reaped_notes: List[str] = []
    allow_reclaim = bool(_RECLAIM_RE.search(msg or ""))
    s = getattr(_st, "_s", None)

    workers_by_id: Dict[str, Dict[str, Any]] = {}
    if s is not None:
        for wid in runs:
            with contextlib.suppress(Exception):
                w = s._load_worker(wid)
                if isinstance(w, dict):
                    workers_by_id[wid] = w

    try:
        from threads import tasks as thread_tasks
        all_tasks = thread_tasks.list_(include_archived=False)
        match_threads = {tid} | ({ent_name} if ent_name else set())
        seen_ids = set()
        for t in all_tasks:
            if not isinstance(t, dict):
                continue
            if str(t.get("thread") or "") not in match_threads:
                continue
            st = str(t.get("status") or "todo").strip().lower()
            if st in _SETTLED_STATUSES:
                continue
            if st not in _INCOMPLETE_STATUSES:
                continue

            flags = [str(f) for f in (t.get("flags") or []) if f]
            handoff_targets = [
                f.split(":", 1)[1].strip()
                for f in flags
                if f.startswith(_HANDOFF_PREFIXES) and ":" in f
            ]
            other_owner = str(t.get("owner") or "").strip()
            handed_elsewhere = bool(handoff_targets) or (other_owner and other_owner not in match_threads and other_owner not in set(runs))
            if handed_elsewhere and not allow_reclaim:
                # Never double-claim a task owned by another thread/owner.
                if other_owner in live_threads or any(ht in live_threads for ht in handoff_targets):
                    continue
                continue

            task_id = str(t.get("id") or "")
            if task_id and task_id in seen_ids:
                continue
            if task_id:
                seen_ids.add(task_id)

            new_flags = list(flags)
            if "resumed" not in new_flags:
                new_flags.append("resumed")

            wt = str(t.get("worktree") or "").strip()
            if not wt and other_owner in workers_by_id:
                wt = str(workers_by_id[other_owner].get("worktree") or "").strip()
            if wt:
                if not _is_dir(wt):
                    reaped_notes.append(f"reaped worktree: {_path_basename(wt) or wt} ({wt}) (not recreated)")
                elif _worktree_dirty(wt) and "uncommitted" not in new_flags:
                    new_flags.append("uncommitted")

            updated = dict(t)
            updated["status"] = "todo"
            updated["flags"] = new_flags
            thread_tasks.upsert(updated)
            incomplete_lines.append(f"- [{updated.get('id')}] {updated.get('title')} (todo, resumed)")
    except Exception:
        pass

    return incomplete_lines, reaped_notes


def _tag_fork_siblings(tid: str) -> List[str]:
    from threads import spawn as _st

    reg = _st.registry()
    siblings: List[str] = []
    for k, e in list(reg.items()):
        if not isinstance(e, dict) or k == tid:
            continue
        if _st.is_closed(k):
            continue
        if str(e.get("kind") or "") == "fork" and str(e.get("watch") or "").lstrip("@") == tid:
            siblings.append(k)
    if siblings:
        for sib in siblings:
            def _tag_sib(e, parent_tid=tid):
                cur = list(e.get("siblings") or [])
                if parent_tid not in cur:
                    cur.append(parent_tid)
                e["siblings"] = cur
            _st._entry_update(sib, _tag_sib)
        def _tag_self(e, sibs=siblings):
            cur = list(e.get("siblings") or [])
            for s_id in sibs:
                if s_id not in cur:
                    cur.append(s_id)
            e["siblings"] = cur
        _st._entry_update(tid, _tag_self)
    return siblings


def reopen_thread(
    thread: str,
    message: str = "",
    text: str = "",
    provider: str = "",
    model: str = "",
    reason: str = "",
    max_tokens: Optional[int] = None,
    max_seconds: Optional[int] = None,
    max_tool_calls: Optional[int] = None,
    _by: str = "",
) -> str:
    """Reopen a closed thread with its memory and fresh caps, without re-running old work."""
    from threads import spawn as _st

    tid = _st._resolve_thread(str(thread or "").strip().lstrip("@"))
    if not tid:
        return f"Error: no thread '{thread}'."

    reg = _st.registry()
    ent = dict(reg.get(tid) or {})
    status = str(ent.get("status") or "")
    if not _st.is_closed(tid):
        return f"{tid} is already open (status: {status})."

    msg = str(message or text or "").strip()
    runs = [str(r) for r in (ent.get("runs") or []) if r]
    s = getattr(_st, "_s", None)

    workers: List[Dict[str, Any]] = []
    if s is not None:
        for wid in runs:
            with contextlib.suppress(Exception):
                w = s._load_worker(wid)
                if isinstance(w, dict):
                    workers.append(w)

    prev_prov = str(ent.get("provider") or (workers[-1].get("provider") if workers else "") or "").strip().lower()
    req_prov = str(provider or "").strip().lower()
    target_prov = req_prov or prev_prov

    # Edge case 1: closed because quota ran out.
    fork_digest = ""
    fork_switched = False
    if _is_quota_closed(ent, workers):
        if not req_prov or (prev_prov and req_prov == prev_prov):
            ok, why = _provider_has_headroom(target_prov)
            if not ok:
                return (
                    f"Refused reopen of {tid}: provider '{target_prov or 'same'}' quota exhausted "
                    f"({why}). Wait for quota headroom or pass provider=<other> to fork with context."
                )
        else:
            ok, why = _provider_has_headroom(req_prov)
            if not ok:
                return f"Refused reopen of {tid}: target provider '{req_prov}' also lacks quota headroom ({why})."
            fork_digest = _fork_context_digest(tid, msg, ent)
            fork_switched = True

    # Edge case 2: mark stalled / empty 'completed' runs as stalled, never resume them.
    stalled_runs = _settle_stalled_or_empty_runs(runs)

    # Edge case 5: release locks held at close; stopped workers stay stopped.
    released_locks = release_thread_locks(tid, runs)

    # Discard queued pre-closed_at items (inbox, thread_wake_pending, doctor/reroute/schedules).
    closed_at = float(ent.get("closed_at") or 0.0)
    _discard_pre_close_queued(tid, runs, closed_at)

    # Edge case 6: tag live fork siblings.
    siblings = _tag_fork_siblings(tid)

    # Edge cases 3 & 4: reconcile board tasks without auto-starting or stealing handed-off tasks.
    live_threads = {k for k in reg.keys() if not _st.is_closed(k)} | {tid}
    incomplete_lines, reaped_notes = _reconcile_board_tasks(
        tid, str(ent.get("name") or ""), msg, runs, live_threads,
    )

    caller = str(_by or "").strip()
    if not caller and s is not None and hasattr(s, "_detected_chat"):
        with contextlib.suppress(Exception):
            caller = str((s._detected_chat() or {}).get("id") or "")
    caller = caller or "principal"

    def fn(e: Dict[str, Any]) -> None:
        e["status"] = "idle"
        e["active_run"] = ""
        e["inbox"] = []
        e["reopened_at"] = time.time()
        e["reopened_by"] = caller
        e["reopen_reason"] = str(reason or "")[:300]
        for k in ("pending_doctor", "pending_reroute", "budget_relaunch", "after_chain", "duplicate_run_refused"):
            e.pop(k, None)
        # Keep closed_at as high-water mark so pre-close work never re-runs.
        led = e.get("ledger") if isinstance(e.get("ledger"), dict) else {}
        e["budget_baseline_tokens"] = int(led.get("tokens") or 0)
        if max_tokens is not None:
            e["max_tokens"] = int(max_tokens)
        elif "max_tokens" not in e and e.get("kind") == "independent":
            e["max_tokens"] = 200_000
        if max_seconds is not None:
            e["max_seconds"] = int(max_seconds)
        if max_tool_calls is not None:
            e["max_tool_calls"] = int(max_tool_calls)
        if target_prov:
            e["provider"] = target_prov
        if model:
            e["model"] = str(model).strip()
        if fork_switched:
            e["fork_from"] = tid
            e["kind"] = "fork"

    _st._entry_update(tid, fn)

    with contextlib.suppress(Exception):
        from workers.spawn import _emit_thread_lifecycle_manifest
        _emit_thread_lifecycle_manifest(tid, "reopen", reason=reason)

    packet_parts: List[str] = []
    if fork_digest:
        packet_parts.append(fork_digest)
    if incomplete_lines:
        packet_parts.append("Open tasks (todo, not auto-started):\n" + "\n".join(incomplete_lines))
    if reaped_notes:
        packet_parts.append("Worktree notes:\n" + "\n".join(f"- {n}" for n in reaped_notes))
    if siblings:
        packet_parts.append(f"Live fork siblings (avoid overlapping lanes): {', '.join(siblings)}")
    if stalled_runs:
        packet_parts.append(f"Runs marked stalled (not resumed): {', '.join(stalled_runs)}")

    packet = "\n\n".join(packet_parts).strip()
    if len(packet) > _PACKET_MAX_CHARS:
        packet = ""  # Edge case 9: drop oversized auto-wake packets and wake cleanly on message.

    wake_body = f"{msg}\n\n{packet}".strip() if (msg and packet) else (msg or packet)
    if len(wake_body) > _PACKET_MAX_CHARS and msg:
        wake_body = msg

    woke = False
    if wake_body:
        _st.inbox_put(tid, wake_body)
        from worker_supervision import thread_wake
        thread_wake.queue_thread(tid)
        woke = True

    notes = []
    if fork_switched:
        notes.append(f"forked to {target_prov} with context digest")
    if released_locks:
        notes.append(f"released {released_locks} lock(s)")
    if siblings:
        notes.append(f"siblings: {', '.join(siblings)}")
    extra = f" ({'; '.join(notes)})" if notes else ""
    return (
        f"Reopened {tid} (status: idle){extra}. "
        + ("Wake message queued." if woke else "No wake message queued.")
        + " Work from before it closed stays closed; new work wakes on its own conversation."
    )
