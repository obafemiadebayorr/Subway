from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import contextvars
import datetime as _dt
import difflib
import glob
import hashlib
import hmac
import http.server
import json
import math
import os
import re
import secrets
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
try:
    import ctypes
except ImportError:
    ctypes = None  # type: ignore[assignment]
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

import terminals
from terminals import native as native_terminals
import threads

try:
    import fcntl
except ImportError:  # Windows: state stays atomic per write, but not serialized across processes.
    fcntl = None  # type: ignore[assignment]

import server as _s

from .routing import estimate_complexity

def _headless_permission_denial(log_text: str) -> Optional[str]:
    """The permission name refused, if the log shows a headless-mode denial the worker could not recover from
    (e.g. Antigravity's auto_safe headless mode: 'a tool required the "command" permission that headless mode
    cannot prompt for'). None otherwise."""
    m = _s._HEADLESS_DENIAL_RE.search(log_text or "")
    return m.group(1) if m else None

def _settle_worker_result(result: Dict[str, Any], meta: Dict[str, Any], no_changes: bool, reply: str) -> None:
    if result.get("status") != "completed" or not no_changes:
        return
    if meta.get("needs"):
        return  # lent MCP servers: its work lives in the service (Notion, Paper), not in the repo
    # The reply is the report (result["response"]); reason only says how the run ended.
    note = str(result.get("reason") or "").strip()
    worker_id = meta.get("id")
    has_children = bool(worker_id and any(w.get("parent_id") == worker_id for w in _s._all_workers()))
    if "subagents" in (meta.get("capabilities") or []) or has_children or not _s._worker_expected_to_edit(meta):
        return
    if not str(reply or "").strip():
        result["status"] = "stalled"
        result["stall"] = True
        result["reason"] = f"Completed with no files changed and empty reply. {note}".strip()
        return
    result["status"] = "failed"
    result["reason"] = f"No changes made. {note}".strip()

def _determine_outcome(meta: Dict[str, Any], result: Dict[str, Any]) -> str:
    if "outcome" in result:
        return result["outcome"]
    if "outcome" in meta:
        return meta["outcome"]
    status = result.get("status") or meta.get("status", "")
    reason = str(result.get("reason") or meta.get("reason") or "")
    if status == "stalled":
        return "stalled"
    if status == "budget_stopped" or "budget" in reason.lower():
        return "budget_stopped"
    if "no files changed" in reason.lower() or "no changes made" in reason.lower():
        return "no_change"
    if status == "completed" or "patch applied" in reason.lower():
        return "landed"
    return "failed"

def _record_read_guard_hit(meta: Dict[str, Any]) -> None:
    stats_file = os.path.join(_s.SUBWAY_DIR, "model_stats.json")
    with _s._state_lock("model_stats"):
        stats = []
        if os.path.exists(stats_file):
            with contextlib.suppress(Exception):
                with open(stats_file, "r", encoding="utf-8") as f:
                    stats = json.load(f)
        if not isinstance(stats, list):
            stats = []
        wid = meta.get("id")
        found = False
        for s in stats:
            if wid and s.get("worker_id") == wid:
                s["read_guard_hits"] = int(s.get("read_guard_hits") or 0) + 1
                found = True
                break
        if not found:
            entry = {
                "worker_id": wid,
                "provider": str(meta.get("provider") or ""),
                "model": str(meta.get("model") or ""),
                "role": meta.get("role") or "",
                "read_guard_hits": 1,
                "timestamp": time.time(),
            }
            stats.append(entry)
        _s._write_json_atomic(stats_file, stats)

def _record_worker_stat(meta: Dict[str, Any], result: Dict[str, Any]) -> None:
    provider = meta.get("provider") or ""
    model = meta.get("model") or ""
    if not provider and not model:
        return
    role = meta.get("role") or ""
    prompt = meta.get("prompt") or ""
    c = _s.estimate_complexity(prompt, role=role)
    tier = c.get("tier", "medium")
    jt = _s._job_type(tier, role)
    outcome = _s._determine_outcome(meta, result)
    entry = {
        "provider": provider,
        "model": model,
        "job_type": jt,
        "tier": tier,
        "role": role,
        "outcome": outcome,
        "timestamp": time.time(),
    }
    if meta.get("read_guard_hits"):
        entry["read_guard_hits"] = int(meta["read_guard_hits"])
    if meta.get("id"):
        entry["worker_id"] = meta["id"]
    stats_file = os.path.join(_s.SUBWAY_DIR, "model_stats.json")
    with _s._state_lock("model_stats"):
        stats = []
        if os.path.exists(stats_file):
            with contextlib.suppress(Exception):
                with open(stats_file, "r", encoding="utf-8") as f:
                    stats = json.load(f)
        if not isinstance(stats, list):
            stats = []
        wid = meta.get("id")
        updated = False
        if wid:
            for s in stats:
                if s.get("worker_id") == wid and "outcome" not in s:
                    s.update(entry)
                    updated = True
                    break
        if not updated:
            stats.append(entry)
        _s._write_json_atomic(stats_file, stats)
    # Adaptive weights update (Item 20 §3.1.C & Flow 4)
    record_worker_outcome(meta, result)

def load_routing_weights() -> Dict[str, Any]:
    weights_file = os.path.join(_s.SUBWAY_DIR, "routing_weights.json")
    if os.path.exists(weights_file):
        with contextlib.suppress(Exception):
            with open(weights_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                if "edges" not in data or not isinstance(data["edges"], dict):
                    data["edges"] = {}
                return data
    return {"version": 1, "updated_at": time.time(), "edges": {}}

def record_worker_outcome(meta: Dict[str, Any], result: Dict[str, Any]) -> None:
    provider = meta.get("provider") or ""
    model = meta.get("model") or ""
    if not provider and not model:
        return
    role = (meta.get("role") or "").strip()
    prompt = meta.get("prompt") or ""
    c = _s.estimate_complexity(prompt, role=role)
    tier = (meta.get("tier") or c.get("tier", "medium")).lower()

    handoff_from = meta.get("handoff_from") or {}
    from_role = str(handoff_from.get("role") or meta.get("from_role") or "*").strip().lower()
    to_role = role.lower() if role else "worker"
    role_category = to_role
    complexity = tier

    outcome = _s._determine_outcome(meta, result)
    verdict = str(result.get("verdict") or meta.get("verdict") or "").strip().lower()

    # Base outcome reward (Flow 4 step 2)
    if outcome == "landed":
        reward = 0.7
    elif outcome == "no_change":
        reward = 0.2
    else:
        reward = 0.0

    if "approve" in verdict:
        reward += 0.3
    elif "reject" in verdict:
        reward *= 0.2

    # Efficiency bonus/penalty if usage/duration present
    duration_s = result.get("duration_s") or meta.get("duration_s")
    if duration_s is None:
        with contextlib.suppress(Exception):
            s_at = meta.get("started_at")
            c_at = meta.get("completed_at") or result.get("completed_at")
            if s_at and c_at:
                duration_s = round((_dt.datetime.fromisoformat(c_at) - _dt.datetime.fromisoformat(s_at)).total_seconds(), 1)
    if duration_s is not None:
        try:
            duration_s = float(duration_s)
        except (ValueError, TypeError):
            duration_s = None

    tokens = None
    usage = result.get("usage") or meta.get("usage")
    if isinstance(usage, dict):
        with contextlib.suppress(Exception):
            tokens = float(usage.get("input", 0) + usage.get("output", 0) + usage.get("thinking", 0))
    if tokens is None:
        with contextlib.suppress(Exception):
            raw_tok = meta.get("tokens_used") or result.get("tokens_used") or meta.get("tokens") or result.get("tokens")
            if raw_tok is not None:
                tokens = float(raw_tok)

    reward = max(0.0, min(1.0, reward))

    weights_file = os.path.join(_s.SUBWAY_DIR, "routing_weights.json")
    with _s._state_lock("model_stats"):
        data = load_routing_weights()
        edges = data.get("edges", {})
        if not isinstance(edges, dict):
            edges = {}
            data["edges"] = edges

        key_slash = f"{role_category}/{complexity}/{provider}:{model}"
        key_arrow = f"{from_role}->{to_role}|{provider}/{model}" if from_role and from_role != "*" else ""

        existing = edges.get(key_slash) or (edges.get(key_arrow) if key_arrow else None) or {}
        old_runs = int(existing.get("runs") or existing.get("run_count") or 0)
        old_ema_reward = float(existing.get("ema_reward") if existing.get("ema_reward") is not None else existing.get("reward", 0.5))
        old_successes = int(existing.get("successes") or 0)
        old_approved = int(existing.get("approved") or 0)
        old_rejected = int(existing.get("rejected") or 0)
        old_ema_tokens = existing.get("ema_tokens")
        old_ema_dur = existing.get("ema_duration_s")

        alpha = 0.25
        if old_runs == 0:
            new_ema_reward = round(reward, 4)
        else:
            new_ema_reward = round(alpha * reward + (1.0 - alpha) * old_ema_reward, 4)

        new_weight = round(max(0.25, min(1.75, 0.5 + new_ema_reward)), 2)
        new_runs = old_runs + 1
        new_successes = old_successes + (1 if outcome == "landed" else 0)
        new_approved = old_approved + (1 if "approve" in verdict else 0)
        new_rejected = old_rejected + (1 if "reject" in verdict else 0)

        new_ema_tokens = round(alpha * tokens + (1.0 - alpha) * float(old_ema_tokens), 1) if (tokens is not None and old_ema_tokens is not None) else (tokens if tokens is not None else old_ema_tokens)
        new_ema_dur = round(alpha * duration_s + (1.0 - alpha) * float(old_ema_dur), 1) if (duration_s is not None and old_ema_dur is not None) else (duration_s if duration_s is not None else old_ema_dur)

        win_rate = int(round((new_successes / new_runs) * 100)) if new_runs > 0 else 0
        rev_tot = new_approved + new_rejected
        app_rate = int(round((new_approved / rev_tot) * 100)) if rev_tot > 0 else 0

        rev_text = f", {new_approved}/{rev_tot} review approved ({app_rate}% approval rate)" if rev_tot > 0 else (f", {new_approved} review approved" if new_approved > 0 else "")
        eff_parts = []
        if new_ema_tokens is not None:
            eff_parts.append(f"avg {new_ema_tokens/1000.0:.1f}k tok")
        if new_ema_dur is not None:
            eff_parts.append(f"{new_ema_dur:.1f}s")
        eff_text = f", { ' / '.join(eff_parts) }" if eff_parts else ""

        last_explanation = f"weight {new_weight:.2f} from {new_runs} runs ({new_successes}/{new_runs} landed ({win_rate}% win rate){rev_text}{eff_text})"

        now = time.time()
        edge_entry = {
            "from_role": from_role,
            "to_role": to_role,
            "role": to_role,
            "role_category": role_category,
            "complexity": complexity,
            "tier": complexity,
            "provider": provider,
            "model": model,
            "runs": new_runs,
            "run_count": new_runs,
            "successes": new_successes,
            "approved": new_approved,
            "rejected": new_rejected,
            "ema_reward": new_ema_reward,
            "reward": new_ema_reward,
            "ema_tokens": new_ema_tokens,
            "ema_duration_s": new_ema_dur,
            "weight": new_weight,
            "last_used_at": now,
            "updated_at": now,
            "last_explanation": last_explanation,
        }

        edges[key_slash] = edge_entry
        if key_arrow:
            edges[key_arrow] = edge_entry
        data["updated_at"] = now
        _s._write_json_atomic(weights_file, data)

    # Miner hook: extract lessons and tune patterns from completed runs
    with contextlib.suppress(Exception):
        from worker_supervision import miner as _ws_miner
        _ws_miner.extract_lesson_from_run(meta, result)
        _ws_miner.mine_past_runs()

    _emit_worker_manifest(meta)


def _emit_worker_manifest(meta: Dict[str, Any]) -> None:
    try:
        import manifest.envelope
        import manifest.store

        thread_id = str(meta.get("thread") or meta.get("track") or "main")

        tokens = meta.get("tokens_used") or meta.get("tokens")
        if tokens is None:
            usage = meta.get("usage")
            if isinstance(usage, dict):
                tokens = usage.get("total") or usage.get("total_tokens")
                if tokens is None:
                    tok_sum = usage.get("input", 0) + usage.get("output", 0) + usage.get("thinking", 0)
                    if tok_sum > 0:
                        tokens = tok_sum

        elapsed_s = meta.get("elapsed_s") or meta.get("duration_s")

        block = {
            "type": "worker",
            "entity_id": str(meta.get("id") or ""),
            "role": str(meta.get("role") or ""),
            "status": str(meta.get("status") or ""),
            "provider": str(meta.get("provider") or ""),
            "model": str(meta.get("model") or ""),
            "isolate": bool(meta.get("isolate", False)),
            "branch": meta.get("branch") or None,
            "tokens": tokens,
            "elapsed_s": elapsed_s,
            "approval_code": meta.get("approval_code") or None,
            "report": meta.get("report") or None,
            "reason": meta.get("reason") or None,
            "step_summary": meta.get("step_summary") or None,
        }

        actor = {
            "kind": "worker",
            "id": str(meta.get("id") or thread_id),
            "verified": True,
        }

        ev = manifest.envelope.make_envelope(
            thread=thread_id,
            provider="subway",
            origin="subway",
            role="subway",
            block=block,
            actor=actor,
        )
        manifest.store.append_event(thread_id, ev)

        # Budget entry for this worker's exit usage (best effort, never raises).
        from models.governor import emit_budget_manifest

        def _to_int(value):
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0

        usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
        tokens_in = _to_int(usage.get("input") or usage.get("tokens_in") or meta.get("tokens_in"))
        tokens_out = _to_int(usage.get("output") or usage.get("tokens_out") or meta.get("tokens_out"))
        if not (tokens_in or tokens_out) and tokens is not None:
            tokens_in = _to_int(tokens)

        emit_budget_manifest(
            thread_id=thread_id,
            scope="worker",
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=meta.get("cost_usd") or 0.0,
            elapsed_s=elapsed_s or 0.0,
            limit_tokens=meta.get("limit_tokens"),
            limit_seconds=meta.get("limit_seconds"),
            governor_action=(
                meta.get("governor_action")
                or ("block" if str(meta.get("status") or "") == "budget_stopped" else None)
            ),
            reason=str(meta.get("reason") or ""),
        )
    except Exception:
        pass

def _matches_job_type(record: Dict[str, Any], tier: str, role: str) -> bool:
    rec_jt = record.get("job_type")
    jt = _s._job_type(tier, role)
    if rec_jt and rec_jt == jt:
        return True
    if record.get("tier") == tier and (record.get("role") or "").lower() == (role or "").lower():
        return True
    if rec_jt and (rec_jt == f"{tier}:{role}" or rec_jt == f"{tier}_{role}" or rec_jt == tier):
        return True
    return False


def _is_principal_class_thread(meta: Dict[str, Any]) -> bool:
    return isinstance(meta, dict) and (
        meta.get("principal_class") is True
        or meta.get("thread_kind") == "independent"
        or (
            meta.get("thread_kind") == "fork"
            and not (meta.get("thread_parent") or meta.get("parent") or meta.get("parent_thread_id"))
        )
    )


def write_report_file(meta: Dict[str, Any]) -> str:
    """Save every finished worker's report to SUBWAY_DIR/reports/<id>.md, whatever its length.

    Only long reports used to be saved (and only when the launching chat was pinged), so callers
    that read reports/ found one file for three finished workers. Returns the path, or "".
    """
    wid = str(meta.get("id") or "")
    report = str(meta.get("report") or "").strip()
    reason = str(meta.get("reason") or "").strip()
    if not wid or not (report or reason):
        return ""
    rdir = os.path.join(_s.SUBWAY_DIR, "reports")
    os.makedirs(rdir, exist_ok=True)
    path = os.path.join(rdir, f"{wid}.md")
    head = f"# {wid} · {meta.get('role') or 'worker'} · {meta.get('status') or ''}\n\n"
    body = report or ""
    if reason and reason != report:
        body = (body + "\n\n" if body else "") + f"Ended: {reason}"
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(head + body + "\n")
    os.replace(tmp, path)
    return path


def _update_worker_status(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Settle a running worker from its supervisor's exit record, the only reliable result."""
    if meta.get("status") not in ("running", "stopping"):
        return meta
    wid = meta["id"]
    result: Optional[Dict[str, Any]] = None
    with contextlib.suppress(OSError, ValueError):
        with open(_s._exit_file(wid), "r", encoding="utf-8") as f:
            result = json.load(f)
    if result is None:
        if meta.get("pid") and _s._pid_alive(int(meta["pid"])):
            return meta
        reason = "supervisor disappeared before reporting"
        with contextlib.suppress(Exception):
            tail = _s._log_tail(_s._supervisor_log_file(wid), 12)
            if tail and str(tail).strip():
                reason += f". Supervisor stderr: {_s.one_line(str(tail).strip()[-600:], 600)}"
        result = {"status": "failed", "exit_code": None, "reason": reason}

    should_record = False
    with _s._state_lock("workers"):
        current = _s._load_worker(wid) or meta
        if current.get("status") in ("running", "stopping"):
            current.update({
                "status": result.get("status", "failed"),
                "exit_code": result.get("exit_code"),
                "completed_at": _dt.datetime.now().astimezone().isoformat(),
                # report is the agent's own final message, whatever the outcome; reason is the
                # supervisor's note on how the run ended. A log is never stored as a report.
                "report": str(result.get("response") or "").strip(),
                "reason": str(result.get("reason") or "").strip(),
            })
            _s._save_worker(current)
            should_record = True
    if should_record:
        with contextlib.suppress(Exception):
            write_report_file(current)
        if current.get("thread_id"):
            with contextlib.suppress(Exception):
                from threads import spawn as _spawn_thread
                _spawn_thread.settle_run(str(current["thread_id"]), wid)
    if should_record and result is not None:
        # Activity ledger: the record just reached a terminal status with its
        # final usage; count it once (record_finished is idempotent per id).
        _s._record_activity_finished(current)
        status = str(current.get("status") or result.get("status") or "failed")
        message = f"Worker {wid} ({current.get('role') or 'worker'}) ended: {status}."
        # Board: tasks this worker owns move to done/stalled/blocked/dropped as it ends (before the
        # worker event, so a board reloading on that event already sees the change).
        with contextlib.suppress(Exception):
            from threads import tasks as thread_tasks
            thread_tasks.worker_ended(wid, status, str(result.get("reason") or current.get("reason") or ""))
        # Roadmap 38a2: a state change on the live stream, so a phone can follow work
        # without polling /api/status. Non-blocking; a missing HUD is not an error.
        with contextlib.suppress(Exception):
            import sse_stream
            sse_stream.publish("worker", {
                "id": wid, "status": status, "role": current.get("role"),
                "provider": current.get("provider"), "exit_code": result.get("exit_code"),
                "track": current.get("track"), "thread": current.get("thread"),
            })
        # Tasks extension: a chat that spawned this worker holds the task, so it learns the
        # worker ended by polling or by this notification, without Subway waking the chat.
        # Terminal states are emitted once; mcp_tasks drops repeats.
        with contextlib.suppress(Exception):
            from mcp import tasks as mcp_tasks
            mcp_tasks.notify_status(wid)
        reason = result.get("reason") or current.get("reason")
        if reason:
            message += f" {reason}"
        iteration_id = current.get("iteration_id") or meta.get("iteration_id")
        if not iteration_id:
            if ((status in ("failed", "stopped", "timed_out", "budget_stopped") or current.get("priority") == "urgent")
                    and not result.get("rerouted_to") and not result.get("stall_alerted")):
                _s.notify_desktop_event(f"worker_ended|{wid}|{status}", "Subway", message[:500], route="workers")
            if current.get("launched_by") == "hud" or "requester" in current:
                target_chat = current.get("requester") or None
            else:
                target_chat = current.get("launched_by")
                if target_chat:
                    thread_id = current.get("thread") or current.get("thread_root")
                    if thread_id:
                        with contextlib.suppress(Exception):
                            from threads import state as thread_state
                            ts = thread_state.get(_s.SUBWAY_DIR, str(thread_id))
                            if ts.get("principal_id"):
                                target_chat = ts["principal_id"]
            if target_chat:
                try:
                    from wake_driver import WakeEvent, wake_chat
                    if _is_principal_class_thread(current):
                        if status == "completed":
                            pass  # skip wake_chat for principal-class completed
                        elif status in ("failed", "stopped", "timed_out", "budget_stopped", "stalled"):
                            wake_ev = WakeEvent(
                                kind="peer_note",
                                worker_id=wid,
                                chat_id=str(target_chat),
                                text=f"[Peer thread {wid}] {status}: {reason or message}"[:500],
                                data={"status": status, "role": current.get("role"), "exit_code": result.get("exit_code")}
                            )
                            wake_chat(str(target_chat), wake_ev)
                    elif _digest_covers(current):
                        pass  # thread digest sidecar delivers one batched [thread digest] wake instead
                    else:
                        wake_ev = WakeEvent(
                            kind=f"worker_{status}",
                            worker_id=wid,
                            chat_id=str(target_chat),
                            text=message[:500],
                            data={"status": status, "role": current.get("role"), "exit_code": result.get("exit_code")}
                        )
                        wake_chat(str(target_chat), wake_ev)
                except Exception as e:
                    print(f"[wake] {status} for {target_chat} failed: {e!r}", file=sys.stderr)
        _s._record_worker_stat(current, result)
        # Failure doctor (roadmap 51): a failed worker may get one cheap doctor
        # that diagnoses the failure and rebriefs one fix worker. Never auto-approved.
        if str(current.get("status") or "") in ("failed", "timed_out", "budget_stopped"):
            with contextlib.suppress(Exception):
                from worker_supervision import doctor as _doctor
                _doctor.fresh().maybe_queue_failure_doctor(wid, result)
        # Fastmail offline resume: a responder worker posts its report back as a threaded reply.
        if (current.get("fastmail_reply_to") or meta.get("fastmail_reply_to")) and str(current.get("status") or "") == "completed":
            try:
                from mail import offline as fastmail_offline
                fastmail_offline.capture_reply(wid)
            except Exception:
                pass
    return current

def _digest_covers(meta: Dict[str, Any]) -> bool:
    """True when the thread digest sidecar will report this worker's end (so no per-worker push)."""
    try:
        from worker_supervision import thread_digest as _td
        return bool(_td.is_enabled() and _td.entry_thread_id_from(meta))
    except Exception:
        return False


# Parsed worker records keyed by path, reused while the file's (mtime_ns, size) is unchanged.
# A HUD snapshot used to scan ~1,000 records (23 MB of JSON) about 29 times; now each call
# is one listdir + one stat per file, and only changed files are parsed again.
_RECORD_CACHE: Dict[str, Any] = {}
_RECORD_CACHE_LOCK = threading.Lock()


def _read_worker_record(fp: str) -> Optional[Dict[str, Any]]:
    try:
        st = os.stat(fp)
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    with _RECORD_CACHE_LOCK:
        hit = _RECORD_CACHE.get(fp)
    if hit is not None and hit[0] == key:
        meta = hit[1]
    else:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                meta = json.load(f)
        except (ValueError, OSError):
            return None
        with _RECORD_CACHE_LOCK:
            _RECORD_CACHE[fp] = (key, meta)
    # Callers may change the dict they get: hand out a copy (nested values stay shared, read-only by convention).
    return dict(meta) if isinstance(meta, dict) else None


def _worker_paths(folder: str) -> List[str]:
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return [os.path.join(folder, n) for n in names if n.startswith("worker_") and n.endswith(".json")]


_ALL_WORKERS_CACHE: Dict[Any, Any] = {}
_ALL_WORKERS_CACHE_LOCK = threading.Lock()
_TERMINAL_WORKER_STATUSES = {"completed", "failed", "budget_stopped", "rejected", "stopped", "cancelled", "error"}


def _all_workers_cache_key(include_archive: bool, paths: List[str]):
    try:
        dir_mtime = os.stat(_s.WORKERS_DIR).st_mtime_ns
    except OSError:
        dir_mtime = None
    arch_mtime = None
    if include_archive:
        try:
            arch_mtime = os.stat(_s._archive_dir()).st_mtime_ns
        except OSError:
            arch_mtime = None
    return (bool(include_archive), dir_mtime, arch_mtime)


def _all_workers(include_archive: bool = False) -> List[Dict[str, Any]]:
    _s._ensure_subway_dir()
    try:
        dir_mtime = os.stat(_s.WORKERS_DIR).st_mtime_ns
    except OSError:
        dir_mtime = None
    arch_mtime = None
    if include_archive:
        try:
            arch_mtime = os.stat(_s._archive_dir()).st_mtime_ns
        except OSError:
            arch_mtime = None
    key = (bool(include_archive), dir_mtime, arch_mtime)
    with _ALL_WORKERS_CACHE_LOCK:
        cached = _ALL_WORKERS_CACHE.get(key)
    if cached is not None:
        out = []
        for meta in cached:
            item = dict(meta)
            if str(item.get("status") or "") not in _TERMINAL_WORKER_STATUSES:
                item = _s._update_worker_status(item)
                item = _s._normalise_copilot_worker_record(item)
                item["archived"] = bool(item.get("archived"))
            out.append(item)
        return out
    paths = _worker_paths(_s.WORKERS_DIR)
    if include_archive:
        paths += _worker_paths(_s._archive_dir())
    live = set(paths)
    with _RECORD_CACHE_LOCK:
        for fp in [p for p in _RECORD_CACHE if p not in live and os.path.dirname(p) == _s.WORKERS_DIR]:
            _RECORD_CACHE.pop(fp, None)
    records = []
    for fp in paths:
        meta = _read_worker_record(fp)
        if meta is None:
            continue
        if isinstance(meta, dict) and _s.WORKER_ID_RE.match(str(meta.get("id", ""))):
            meta = _s._update_worker_status(meta)
            meta = _s._normalise_copilot_worker_record(meta)
            meta["archived"] = os.path.dirname(fp) != _s.WORKERS_DIR
            records.append(meta)
    records.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    with _ALL_WORKERS_CACHE_LOCK:
        _ALL_WORKERS_CACHE.clear()
        _ALL_WORKERS_CACHE[key] = [dict(r) for r in records]
    return [dict(r) for r in records]


TERMINAL_WORKER_STATUSES = ("completed", "failed", "stopped", "timed_out", "budget_stopped", "cancelled", "rejected")


def wait_for_worker(worker_id: str, timeout_seconds: float = 600.0, poll_seconds: float = 1.0) -> Dict[str, Any]:
    """Block until a worker reaches a terminal status, then return its record.

    This is the native subagent shape: one call that returns the worker's own report,
    instead of spawning it and hoping a later wake reaches some window. The caller's
    transport must be able to serve other traffic meanwhile, since the worker's own
    permission answers arrive through the same channel.
    """
    deadline = time.time() + max(0.0, float(timeout_seconds or 0))
    meta: Dict[str, Any] = {}
    while True:
        meta = _s._load_worker(worker_id) or meta
        if not meta:
            return {"id": worker_id, "status": "unknown", "report": "", "wait_timed_out": False}
        with contextlib.suppress(Exception):
            _update_worker_status(meta)   # settle from the supervisor's exit record
        meta = _s._load_worker(worker_id) or meta
        if str(meta.get("status") or "") in TERMINAL_WORKER_STATUSES:
            out = dict(meta)
            out["wait_timed_out"] = False
            return out
        if time.time() >= deadline:
            out = dict(meta)
            out["wait_timed_out"] = True
            return out
        rem = min(float(poll_seconds or 1.0), max(0.05, deadline - time.time()))
        try:
            import security.permissions as _perm
            _perm.wait_for_activity(timeout=rem)
        except Exception:
            time.sleep(rem)
