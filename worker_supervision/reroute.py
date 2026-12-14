from __future__ import annotations
import sys
sys.modules.setdefault("server", sys.modules[__name__])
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
import importlib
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
    ctypes = None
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
    fcntl = None
import server as _s
from worker_supervision.classifier import classify_worker_failure, classify_to_dict


def _reliability_path() -> str:
    subway_dir = getattr(_s, "SUBWAY_DIR", None) or os.environ.get("SUBWAY_DIR") or ""
    return os.path.join(subway_dir, "model_reliability.json")


def _norm_model_keys(provider: str, model: str) -> List[str]:
    p = (provider or "").strip().lower()
    m = (model or "").strip().lower()
    keys = []
    if p and m:
        keys.append(f"{p}:{m}")
    if m:
        keys.append(m)
        if "/" in m:
            keys.append(m.split("/", 1)[-1])
    return list(dict.fromkeys(keys))


def _emit_routing_entry(
    worker_id: str,
    meta: Dict[str, Any],
    chosen_provider: str,
    chosen_model: str,
    reason: str = "exhausted_reroute",
    detail: str = "",
) -> None:
    """Emit a manifest routing event recording the reroute decision."""
    try:
        from manifest.envelope import make_envelope
        from manifest.store import append_event

        thread = str(meta.get("thread") or meta.get("track") or worker_id or "default")
        block = {
            "type": "routing",
            "chosen_provider": str(chosen_provider or ""),
            "chosen_model": str(chosen_model or ""),
            "reason": reason,
            "complexity": meta.get("complexity"),
            "quota_left_pct": None,
            "pot": None,
            "weights_used": None,
        }
        ev = make_envelope(
            thread=thread,
            provider=str(chosen_provider or "subway"),
            model=str(chosen_model or ""),
            origin="subway",
            role="subway",
            block=block,
        )
        base_dir = os.environ.get("SUBWAY_DIR") or None
        append_event(thread, ev, base_dir=base_dir)
    except Exception:
        pass


def _load_model_reliability() -> Dict[str, Any]:
    path = _reliability_path()
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_model_reliability(data: Dict[str, Any]) -> None:
    path = _reliability_path()
    if not path:
        return
    dir_name = os.path.dirname(path)
    if dir_name:
        os.makedirs(dir_name, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}.{time.time()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            with contextlib.suppress(OSError):
                os.remove(tmp_path)


def record_model_stall(provider: str, model: str, reason: str = "") -> None:
    """Increment stall count, append recent stall timestamp (keep last 20 within rolling 24h), store last_reason."""
    if not model:
        return
    p = (provider or "").strip().lower()
    m = (model or "").strip().lower()
    main_key = f"{p}:{m}" if p else m
    now = time.time()
    cutoff_24h = now - 24 * 3600

    lock_ctx = _s._state_lock("model_reliability") if hasattr(_s, "_state_lock") else contextlib.nullcontext()
    with lock_ctx:
        data = _load_model_reliability()
        entry = data.get(main_key) or {}
        stalls = [float(ts) for ts in entry.get("stalls", []) if isinstance(ts, (int, float)) and ts >= cutoff_24h]
        stalls.append(now)
        stalls = stalls[-20:]

        entry["provider"] = p
        entry["model"] = m
        entry["stalls"] = stalls
        entry["stall_count"] = entry.get("stall_count", 0) + 1
        entry["last_stall"] = now
        if reason:
            entry["last_reason"] = reason
        data[main_key] = entry
        _save_model_reliability(data)


def record_model_exhaustion(provider: str, model: str, expires_seconds: int = 1800) -> None:
    """Set exhausted_until = time.time() + max(1, expires_seconds) and last_reason = 'exhausted'."""
    if not model:
        return
    p = (provider or "").strip().lower()
    m = (model or "").strip().lower()
    main_key = f"{p}:{m}" if p else m
    now = time.time()
    expires = now + max(1, int(expires_seconds))

    lock_ctx = _s._state_lock("model_reliability") if hasattr(_s, "_state_lock") else contextlib.nullcontext()
    with lock_ctx:
        data = _load_model_reliability()
        entry = data.get(main_key) or {}
        entry["provider"] = p
        entry["model"] = m
        entry["exhausted_until"] = expires
        entry["last_reason"] = "exhausted"
        entry["last_exhausted"] = now
        data[main_key] = entry
        _save_model_reliability(data)


def get_model_reliability_penalty(provider: str, model: str) -> float:
    """Return 0.0 (healthy) to 1.0 (unusable)."""
    if not model:
        return 0.0
    now = time.time()
    data = _load_model_reliability()
    keys = _norm_model_keys(provider, model)

    matching_entries = [data[k] for k in keys if k in data and isinstance(data[k], dict)]
    if not matching_entries:
        return 0.0

    # 1. Exhaustion check across any matching entry
    for entry in matching_entries:
        exhausted_until = float(entry.get("exhausted_until") or 0.0)
        if exhausted_until > now:
            return 1.0

    # 2. Count non-expired stalls within last 6 hours
    cutoff_6h = now - 6 * 3600
    all_stalls: List[float] = []
    for entry in matching_entries:
        for ts in entry.get("stalls", []):
            if isinstance(ts, (int, float)) and ts >= cutoff_6h:
                all_stalls.append(float(ts))

    # Remove duplicates from aliased keys
    unique_stalls = sorted(list(set(all_stalls)))
    n_stalls = len(unique_stalls)

    if n_stalls == 0:
        penalty = 0.0
    elif n_stalls == 1:
        penalty = 0.25
    elif n_stalls == 2:
        penalty = 0.60
    else:
        penalty = 0.95

    return max(0.0, min(1.0, penalty))


def get_model_demotion_score(provider: str, model: str) -> float:
    """Alias/wrapper returning get_model_reliability_penalty(provider, model)."""
    return get_model_reliability_penalty(provider, model)


_PI_FREE = {"muse-ember", "solar-mini-4", "gpt-6-luna", "claude-haiku-5-5", "mimo-2.6-pro", "glyph-cluster", "deepai-cyber"}


def _reroute_cost_rank(provider: str, model: str) -> int:
    provider = (provider or "").lower()
    provider = {"claude-code": "claude", "opencode2": "opencode", "agy": "antigravity", "ollama": "local", "github-copilot": "copilot"}.get(provider, provider)
    model_name = (model or "").lower().split("/", 1)[-1]
    if provider == "local":
        return 0
    if provider == "opencode" and "free" in model_name:
        return 1
    if provider == "pi":
        # pi's default and every -flash/free DeepAI id cost 0 Theos; a stalled free pi worker must not
        # reroute to a paid tier (it used to rank 3 and landed on gemini-4-neon).
        if not model_name or "flash" in model_name or model_name in _PI_FREE:
            return 1
        return 3
    if provider == "antigravity":
        if "carbon" in model_name:  # the low Gemini tier
            return 1
        if "gpt-oss" in model_name or "flash" in model_name:
            return 2
        if "argon" in model_name:
            return 3
        if "sonnet" in model_name:
            return 4
        if "opus" in model_name:
            return 5
        return 3
    if provider == "copilot":
        return 3
    if provider == "claude":
        if "opus" in model_name:
            return 5
        if "sonnet" in model_name:
            return 4
        if "haiku" in model_name:
            return 3
        return 3
    if provider == "opencode":
        if "opus" in model_name:
            return 5
        if "sonnet" in model_name:
            return 4
        if "haiku" in model_name or "flash" in model_name:
            return 2
        return 3
    return 3


def _try_same_provider_model_reroute(
    worker_id: str,
    meta: Dict[str, Any],
    provider_name: str,
    from_model: str,
    next_cand: Dict[str, Any],
    classification: Any,
    launcher: str,
) -> Optional[Dict[str, Any]]:
    """Try an in-place model swap on the worker's existing session (no new worker/session).

    Returns the reroute result dict on success, or None when an in-place swap is
    not possible (different provider, no session id, no swap function, or a failed
    swap) so the caller can fall back to the normal t_spin_worker reroute path.
    """
    if str(next_cand.get("provider") or "").lower() != provider_name.lower():
        return None
    session_id = str(meta.get("session_id") or meta.get("conversation") or "").strip()
    if not session_id:
        return None
    conversation_swap = importlib.import_module("chat.swap")
    fn = getattr(conversation_swap, f"switch_{provider_name.lower()}_session_model", None)
    if not callable(fn):
        return None
    res = fn(
        session_id=session_id,
        model=next_cand["model"],
        cwd=meta.get("project_dir") or "",
        effort=meta.get("effort") or "",
    )
    if not (isinstance(res, dict) and res.get("ok")):
        return None
    with _s._state_lock("workers"):
        meta["model"] = next_cand["model"]
        meta["rerouted_model_from"] = from_model
        meta["reroute_method"] = "model_only"
        _s._save_worker(meta)
    _emit_routing_entry(
        worker_id,
        meta,
        chosen_provider=provider_name,
        chosen_model=next_cand["model"],
        reason="exhausted_reroute",
    )
    swap_msg = (
        f"Worker `{worker_id}` model swapped in place: `{from_model}` -> `{next_cand['model']}` "
        "(same worker, same session)."
    )
    _s._ping_launcher(launcher, swap_msg, from_id=worker_id)
    _s.t_broadcast_track(swap_msg, track=meta.get("track", "main"), station_id=worker_id)
    return {
        "status": "rerouted",
        "rerouted_to": worker_id,
        "same_worker": True,
        "same_session": True,
        "provider": provider_name,
        "from_model": from_model,
        "to_model": next_cand["model"],
        "failure_classification": classify_to_dict(classification),
    }


def _handle_worker_exhaustion_or_stall(
    worker_id: str,
    meta: Dict[str, Any],
    reason: str,
    is_stall: bool = False,
    reset_time: Optional[float] = None,
) -> Dict[str, Any]:
    """Stop a quota-limited or stalled worker, then reroute once or mark failed."""
    from workers import deny as _deny
    with contextlib.suppress(Exception):
        from threads import spawn as _st
        _tid = str(meta.get("thread_id") or "") or _st.thread_of(worker_id)
        if _tid and _st.is_closed(_tid):
            return {
                "status": "stopped",
                "exit_code": 0,
                "reason": f"Thread {_tid} is closed; not rerouting.",
            }
    model = (meta.get("model") or "").strip()
    if not model or model in ("auto", "inherit", "default"):
        model = (meta.get("model_used") or "").strip()
    if not model:
        cmd = meta.get("cmd") or []
        if "--model" in cmd:
            idx = cmd.index("--model")
            if idx + 1 < len(cmd):
                model = cmd[idx + 1]
    if not model:
        model = meta.get("provider", "")

    classification = classify_worker_failure(
        meta,
        {"status": "stalled" if is_stall else "failed", "reason": reason, "stall": is_stall, "quota_error": not is_stall},
        reason or "",
    )
    provider_name = str(meta.get("provider") or "")
    if classification.failure_class == "STALL_TIMEOUT" or is_stall:
        record_model_stall(provider_name, model, reason=reason)
    elif classification.failure_class in ("EXHAUSTED_QUOTA", "PROVIDER_UNAVAILABLE") or not is_stall:
        record_model_exhaustion(provider_name, model)

    if is_stall:
        _s._mark_model_stall_cooldown(model)
    else:
        if reset_time is None and reason:
            m_retry = re.search(r"retry\s+(?:after|in)\s+(\d+)", reason, re.IGNORECASE)
            if m_retry:
                reset_time = time.time() + float(m_retry.group(1))
        if reset_time is None:
            reset_time = time.time() + 4 * 3600
        _s._mark_model_bad(model, reason=reason, reset_time=reset_time)
        if "/" in model:
            _s._mark_model_bad(model.split("/", 1)[1], reason=reason, reset_time=reset_time)

    meta["failure_classification"] = classify_to_dict(classification)

    condition = "stalled" if is_stall else "exhausted"

    launcher = str(meta.get("launched_by") or "")

    def fail_worker(fail_msg: str) -> Dict[str, Any]:
        _s._ping_launcher(launcher, fail_msg, from_id=worker_id)
        _s.notify_desktop_event(
            f"worker_stall_or_exhausted|{worker_id}", "Subway",
            fail_msg[:500], route="workers",
        )
        return {
            "status": "failed",
            "exit_code": 1,
            "reason": fail_msg,
            "stall_alerted": True,
            "failure_classification": classify_to_dict(classification),
        }

    # Loop prevention: once per original task (no loops; keep a chain 'rerouted_from')
    if meta.get("rerouted_from"):
        fail_msg = f"Model '{model}' {condition}; worker `{worker_id}` was already rerouted from `{meta['rerouted_from']}`, not rerouting again."
        return fail_worker(fail_msg)

    # Route next model
    prompt = meta.get("prompt", "")
    role = meta.get("role", "")
    private = bool(meta.get("private"))
    is_god = meta.get("mode") == "god"
    route = _s.route_task(prompt, role=role, private=private, god=is_god)
    picks = route.get("picks", [])
    original_cost_rank = _s._reroute_cost_rank(str(meta.get("provider") or ""), model)

    excluded = {model.lower(), (model.split("/", 1)[1] if "/" in model else model).lower()}
    binaries = {
        "claude": _s.find_claude_binary(),
        "opencode": _s.find_opencode_binary(),
        "antigravity": _s.find_agy_binary(),
        "local": _s.find_opencode_binary(),
        "copilot": _s.find_copilot_binary(),
        "pi": getattr(_s, "find_pi_binary", lambda: None)(),
    }
    for cid, cp in {p["id"]: p for p in _s.load_custom_providers()}.items():
        binaries[cid] = shutil.which(cp.get("bin", ""))

    try:  # Models the user never wants a stalled worker moved to.
        from hud_server import settings_api as _sa
        avoid = [a.strip().lower() for a in str(_sa.value("reroute_avoid_models") or "").split(",") if a.strip()]
    except Exception:
        avoid = []
    next_cand = None
    for cand in picks:
        cand_m = (cand.get("model") or "").lower()
        if any(a in cand_m for a in avoid):
            continue
        if _deny.is_denied(cand.get("provider"), cand.get("model")):
            continue
        cand_m_clean = (cand_m.split("/", 1)[1] if "/" in cand_m else cand_m).lower()
        if cand_m in excluded or cand_m_clean in excluded:
            continue
        candidate_cost_rank = _s._reroute_cost_rank(
            str(cand.get("provider") or ""), str(cand.get("model") or ""),
        )
        if (original_cost_rank is None or candidate_cost_rank is None
                or candidate_cost_rank > original_cost_rank):
            continue
        if private and cand.get("provider") != "local":
            continue
        if _s._model_is_bad(cand.get("model") or ""):
            continue
        cand_prov = cand.get("provider", "")
        if not binaries.get(cand_prov):
            continue
        next_cand = cand
        break

    if not next_cand:
        if private:
            no_candidate_reason = (
                "Private worker cannot leave the local provider; no same-cost or cheaper local model is available. "
                f"{route.get('reason', 'no candidates')}"
            )
        elif original_cost_rank is None:
            no_candidate_reason = (
                "The original provider/model cost tier is unknown, so a safe non-more-expensive reroute "
                f"cannot be established. {route.get('reason', 'no candidates')}"
            )
        else:
            no_candidate_reason = (
                "No same-cost or cheaper provider/model is available for rerouting. "
                f"{route.get('reason', 'no candidates')}"
            )
        fail_msg = f"Model '{model}' {condition} and no alternative model available to reroute: {no_candidate_reason}"
        return fail_worker(fail_msg)

    # Same-provider fast path: swap the model on the existing session instead of
    # spawning a new worker/session. Returns None when not possible (then t_spin_worker).
    model_only_result = _try_same_provider_model_reroute(
        worker_id, meta, provider_name, model, next_cand, classification, launcher
    )
    if model_only_result is not None:
        return model_only_result

    # Keep the original request intact and only replace the provider/model choice.
    spin_args = dict(meta.get("spin_args") or {})
    if not spin_args:
        budget = meta.get("budget") or {}
        then = meta.get("then") or []
        spin_args = {
            "role": meta.get("role", ""),
            "prompt": prompt,
            "track": meta.get("track", "main"),
            "project_dir": meta.get("project_dir", ""),
            "timeout_seconds": int(meta.get("timeout_seconds") or _s.DEFAULT_WORKER_TIMEOUT),
            "effort": meta.get("effort", "auto"),
            "mode": meta.get("mode", "standard"),
            "permission_mode": meta.get("permission_mode", ""),
            "capabilities": meta.get("capabilities"),
            "budget_session_pct": budget.get("session_pct"),
            "budget_weekly_pct": budget.get("weekly_pct"),
            "max_budget_usd": budget.get("max_usd"),
            "max_tokens": int(budget.get("max_tokens") or 0),
            "max_seconds": int(budget.get("max_seconds") or 0),
            "max_tool_calls": int(budget.get("max_tool_calls") or 0),
            "thread": meta.get("thread", ""),
            "private": private,
            "isolate": bool(meta.get("isolate")),
            "priority": meta.get("priority", "normal"),
            "swarm_id": meta.get("swarm_id", ""),
            "then": json.dumps(then) if isinstance(then, list) else then,
            "review": meta.get("review", ""),
            "doctor": meta.get("doctor") or "",
            "doctor_budget": int(meta.get("doctor_budget") or 0),
        }
    for _k in ("max_tokens", "max_seconds", "max_tool_calls"):  # a stored spin_args may lack the caps
        if not spin_args.get(_k) and (meta.get("budget") or {}).get(_k):
            spin_args[_k] = int(meta["budget"][_k])
    if meta.get("session_sender") and not spin_args.get("session_sender"):
        spin_args["session_sender"] = meta.get("session_sender")
    # Deduct what the failed run already consumed (bug-hunt-1.3.5 Bug 4).
    # NOTE: supervision records spend as meta["usage"] = {input, output, cache_read}
    # (worker_supervision/supervise.py _add_usage path); the historical
    # meta["spent_tokens"] key has never been written by any code path.
    usage = meta.get("usage") or {}
    spent_tokens = (int(usage.get("input") or 0) + int(usage.get("output") or 0)
                    + int(usage.get("thinking") or 0))
    if spin_args.get("max_tokens") and spent_tokens > 0:
        spin_args["max_tokens"] = max(1000, int(spin_args["max_tokens"]) - spent_tokens)
    started_raw = meta.get("started_at")
    started_at = 0.0
    if isinstance(started_raw, (int, float)):
        started_at = float(started_raw)
    elif isinstance(started_raw, str) and started_raw:
        try:
            started_at = _dt.datetime.fromisoformat(started_raw).timestamp()
        except Exception:
            pass
    if started_at > 0 and spin_args.get("max_seconds"):
        elapsed = int(time.time() - started_at)
        spin_args["max_seconds"] = max(10, int(spin_args["max_seconds"]) - elapsed)
    spin_args.pop("provider", None)
    spin_args.pop("model", None)
    spin_args.update(provider=next_cand["provider"], model=next_cand["model"])
    with _s._thread_parent(worker_id, "rerouted", {"condition": condition, "from_model": model, "to_model": next_cand["model"]}):
        spin_res = _s.t_spin_worker(**spin_args)

    m_wid = re.search(r"Worker `(worker_[0-9a-f]+)`", spin_res)
    if not m_wid:
        fail_msg = f"Model '{model}' exhausted/stalled; reroute failed: {spin_res}"
        return fail_worker(fail_msg)

    new_worker_id = m_wid.group(1)
    with _s._state_lock("workers"):
        new_meta = _s._load_worker(new_worker_id)
        if new_meta:
            new_meta["rerouted_from"] = worker_id
            if meta.get("launched_by"):
                new_meta["launched_by"] = meta.get("launched_by")
            for _wake_key in ("thread_id", "thread_root", "parent_thread_id", "launched_by_thread", "session_sender", "notify_thread"):
                if meta.get(_wake_key):
                    new_meta[_wake_key] = meta.get(_wake_key)
            if meta.get("priority"):
                new_meta["priority"] = meta.get("priority")
            if meta.get("review"):
                new_meta["review"] = meta.get("review")
            if meta.get("unit") and not new_meta.get("unit"):  # keeps on_unit_done verify + manifest marking
                new_meta["unit"] = meta.get("unit")
            if meta.get("then") and not new_meta.get("then"):
                new_meta["then"] = meta.get("then")
            _s._save_worker(new_meta)

    _emit_routing_entry(
        worker_id,
        meta,
        chosen_provider=next_cand["provider"],
        chosen_model=next_cand["model"],
        reason="exhausted_reroute",
    )

    ping_text = f"Worker `{worker_id}` model `{model}` {condition}. Task rerouted to `{next_cand['model']}` (`{new_worker_id}`)."
    _s._ping_launcher(launcher, ping_text, from_id=worker_id)
    _s.t_broadcast_track(ping_text, track=meta.get("track", "main"), station_id=worker_id)

    return {
        "status": "stopped",
        "exit_code": 0,
        "reason": f"Model '{model}' {condition}; stopped and rerouted to `{new_worker_id}` ({next_cand['model']}).",
        "rerouted_to": new_worker_id,
    }

