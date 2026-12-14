from __future__ import annotations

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

import queue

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

import sse_stream

import threads

try:
    import fcntl
except ImportError:  # Windows: state stays atomic per write, but not serialized across processes.
    fcntl = None  # type: ignore[assignment]

import security.guard as guard
import server as _s


def _compile_hud_data(project: str = "") -> Dict[str, Any]:
    """Compile a full snapshot of the Subway transit network for the HUD. Model health answers
    are pinned for the build (see local_models.bad_state_pinned)."""
    from models import local as local_models
    with local_models.bad_state_pinned():
        return _compile_hud_data_unpinned(project)


def project_matches(project: str, path: str, prefix: bool = False) -> bool:
    """Does a worker's folder (or, with prefix, a file inside it) belong to `project`?

    `project` is a folder name ("dziner") or a path. hud_status took the argument and ignored it.
    """
    want = str(project or "").strip().rstrip("/\\")
    have = str(path or "").replace("\\", "/").rstrip("/")
    if not want:
        return True
    if not have:
        return False
    if "/" in want.replace("\\", "/") or want.startswith("~"):
        root = os.path.realpath(os.path.expanduser(want)).replace("\\", "/").rstrip("/")
        return have == root or have.startswith(root + "/")
    parts = have.split("/")
    if prefix:
        return want in parts[:-1] or (len(parts) == 1 and parts[0] == want)
    return parts[-1] == want


def _compile_hud_data_unpinned(project: str = "") -> Dict[str, Any]:
    _s._ensure_subway_dir()
    state = _s.load_locks()
    now = time.time()
    lease_files = {}
    for path, s in state["signoffs"].items():
        lease_files[path] = dict(s, drifted=bool(s.get("content_sha")) and _s._file_sha(path) != s["content_sha"])

    records = _s._all_workers()
    if project:
        records = [w for w in records if project_matches(project, w.get("project_dir") or w.get("repo") or "")]
    active, history = [], []
    for w in records:
        w = dict(w)
        w.pop("cmd", None)
        if w.get("status") == "pending_approval":
            w["approval_code"] = _s.approval_code(w["id"])
        w["priority"] = w.get("priority") if w.get("priority") in ("urgent", "normal", "low") else "normal"
        if w.get("partial_patch") or "partial patch kept" in str(w.get("reason") or "").lower():
            w["partial_patch"] = True
        (active if w.get("status") in _s.ACTIVE_WORKER_STATES else history).append(w)
    history.sort(key=lambda x: str(x.get("completed_at") or x.get("created_at") or ""), reverse=True)

    tracks_summary = {}
    for tf in glob.glob(os.path.join(_s.TRACKS_DIR, "*.jsonl")):
        tname = os.path.basename(tf)[:-6]
        if tname == _s._ALERTS_TRACK:
            continue
        cnt = 0
        last_line = ""
        with contextlib.suppress(OSError):
            with open(tf, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.strip():
                        cnt += 1
                        last_line = line
        last_entry = None
        with contextlib.suppress(ValueError):
            last_entry = json.loads(last_line) if last_line else None
        tracks_summary[tname] = {"count": cnt, "last_entry": last_entry}

    b_info = _s._load_json("benchmarks.json")
    benchmarks_meta = {
        "source": b_info.get("source"),
        "fetched_at": b_info.get("fetched_at"),
        "error": b_info.get("error"),
    }

    cfg_data = _s._load_json("config.json")
    shed_pct = cfg_data.get("shed_at_pct", 20)
    low_limits = []
    quotas_data = _s.load_quotas(refresh=not _s._sampler_running)
    provs = quotas_data.get("providers") or []
    for p_val in provs:
        p_name = p_val["id"]
        if not isinstance(p_val, dict):
            continue
        for pool in p_val.get("pools", []):
            pool_name = pool.get("name") or ""
            for win in pool.get("windows", []):
                left_pct = win.get("left_pct")
                if left_pct is not None and left_pct <= shed_pct:
                    low_limits.append({
                        "provider": p_name,
                        "pool": pool_name,
                        "label": win.get("label") or "",
                        "left_pct": left_pct,
                        "resets_at": win.get("resets_at"),
                    })

    _mt = _s.get_models_track()
    hud_dict = {
        "version": _s.VERSION,
        "timestamp": now,
        "fetched_at": now,
        "time_iso": _dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        "locks": state["locks"] if not project else
                 {k: v for k, v in state["locks"].items() if project_matches(project, k, prefix=True)},
        "signoffs": lease_files if not project else
                    {k: v for k, v in lease_files.items() if project_matches(project, k, prefix=True)},
        "project": project,
        "workers": active,
        "history": [_slim_hist(e) for e in history[:50]],
        "total_history": len(history),
        "permissions": _s._pending_permissions(),
        "models_track": _mt,
        "models_track_rev": hashlib.sha1(json.dumps(_mt, sort_keys=True, default=str).encode()).hexdigest()[:12],
        "exhausted_models": _s.get_exhausted_models(),
        "settings": _live_settings(cfg_data, low_limits, benchmarks_meta, tracks_summary, quotas_data),
        "tracks": tracks_summary,
        "quotas": quotas_data,
        "mail": _s.list_mail_items(limit=100) if hasattr(_s, "list_mail_items") else {},
    }
    # The failure doctor settings, under the same keys they use in config.json.
    hud_dict.update(_doctor_settings(cfg_data))
    chat_ctx = _s.get_chat_context()
    if chat_ctx is not None:
        hud_dict["chat_context"] = chat_ctx
    try:
        from core import station
        hud_dict["station"] = station.get_station_card()
    except Exception:
        pass
    try:
        f = os.path.join(_s.SUBWAY_DIR, "copilot_inline_estimate.json")
        if os.path.exists(f):
            with open(f, "r", encoding="utf-8") as fh:
                hud_dict["copilot_inline_estimate"] = json.load(fh)
        else:
            hud_dict["copilot_inline_estimate"] = {"kind": "copilot_inline_estimate", "estimate": True, "days": {}}
    except Exception:
        hud_dict["copilot_inline_estimate"] = {"kind": "copilot_inline_estimate", "estimate": True, "days": {}}
    return hud_dict

def mark_hud_cache_stale() -> None:
    """Mark every HUD snapshot stale so the next request refreshes in the background."""
    with _s._hud_cache_lock:
        for entry in _s._hud_cache.values():
            entry["stale"] = True

def _bg_refresh_hud(project: str = "") -> None:
    try:
        data = _s._compile_hud_data(project)
        with _s._hud_cache_lock:
            _s._hud_cache[project] = {"data": data, "at": data.get("fetched_at", time.time()), "stale": False, "busy": False}
    except Exception:
        with _s._hud_cache_lock:
            if project in _s._hud_cache:
                _s._hud_cache[project]["busy"] = False

_HIST_DROP = ("spin_args", "git_dirty_before", "code_hashes")
_HIST_TRUNC = {"prompt": 400, "report": 600, "reason": 300}


def _slim_hist(e):
    """History rows ride every 1 s status poll: keep them small. Full rows come from /api/worker_state."""
    if not isinstance(e, dict):
        return e
    out = {k: v for k, v in e.items() if k not in _HIST_DROP}
    for k, n in _HIST_TRUNC.items():
        v = out.get(k)
        if isinstance(v, str) and len(v) > n:
            out[k] = v[:n] + "…"
            out[k + "_truncated"] = True
    return out


def get_hud_data(project: str = "") -> Dict[str, Any]:
    """The HUD snapshot for a project: the last one at once, refreshed in the background when over 10 s old or stale.
    Only the HUD reads this; routing and budgets read live data."""
    with _s._hud_cache_lock:
        entry = _s._hud_cache.get(project)
        if entry is not None:
            if (entry["stale"] or time.time() - entry["at"] > 10.0) and not entry["busy"]:
                entry["busy"] = True
                threading.Thread(target=_s._bg_refresh_hud, args=(project,), daemon=True).start()
            cached = entry["data"]
        else:
            cached = None
    if cached is not None:
        try:
            return {**cached, "settings": {**(cached.get("settings") or {}), **_fast_settings()}}
        except Exception:
            return cached
    # First call for this project. Exactly one thread builds it; any other request that arrives
    # meanwhile waits for that build instead of starting its own (concurrent builds starved the
    # server: each is seconds of GIL-bound JSON parsing, so N waiting tabs meant N times the work).
    with _FIRST_BUILD_LOCK:
        ev = _FIRST_BUILDS.get(project)
        builder = ev is None
        if builder:
            ev = _FIRST_BUILDS[project] = threading.Event()
    if not builder:
        ev.wait(60.0)
        with _s._hud_cache_lock:
            entry = _s._hud_cache.get(project)
        if entry is not None:
            return entry["data"]
    try:
        data = _s._compile_hud_data(project)  # Built outside the cache lock.
        with _s._hud_cache_lock:
            _s._hud_cache[project] = {"data": data, "at": data.get("fetched_at", time.time()), "stale": False, "busy": False}
        return data
    finally:
        if builder:
            with _FIRST_BUILD_LOCK:
                _FIRST_BUILDS.pop(project, None)
            ev.set()


_FIRST_BUILD_LOCK = threading.Lock()
_FIRST_BUILDS: Dict[str, threading.Event] = {}

def t_hud_status(project: str = "") -> str:
    """Display an ASCII departures-board style dashboard of the Subway transit network."""
    try:
        from workers.spawn import retry_swarm_pending
        retry_swarm_pending()
    except Exception:
        pass
    text = _t_hud_status_impl(project)
    # Strip the live clock and lease countdowns: cosmetic churn that isn't a real change.
    sig_text = re.sub(r"\[\d{4}-\d{2}-\d{2}T[\d:.-]+\]", "", text)
    sig_text = re.sub(r"\d+s left", "", sig_text)
    return _s.poll_guard_check("hud_status", project, text, sig_text=sig_text)


def _t_hud_status_impl(project: str = "") -> str:
    data = _s.get_hud_data(project=project)
    now = time.time()
    locks = data.get("locks", {})
    workers = data.get("workers", [])
    history = data.get("history", [])
    tracks = data.get("tracks", {})

    sep = "=" * 78
    subsep = "-" * 78
    lines = [
        sep,
        f"SUBWAY CONTEXT LIVE HUD - STATION DEPARTURE BOARD   [{data['time_iso']}]",
        sep,
        "[WORKSPACE GUARD - ACTIVE FILE LEASES]",
    ]
    if not locks:
        lines.append("  (No files locked.)")
    for p, info in locks.items():
        rem = max(0, int(info.get("expires_at", 0) - now))
        unv = " [unverified]" if info.get("unverified") else ""
        lines.append(f"  [LOCKED] {p} <- {info.get('holder')}{unv} ({info.get('role')}, {rem}s left) :: {info.get('purpose', '')}")

    lines.extend([subsep, "[AUTONOMOUS WORKER SWARM - ACTIVE]"])
    if not workers:
        hist_note = f" ({len(history)} past sessions in archive)" if history else ""
        lines.append(f"  (No active workers.{hist_note})")
    for w in workers[:6]:
        lines.append(f"  [*] {w['id']:<14} [{w.get('provider', '').upper():<11}] [{w.get('status', '').upper()}] "
                     f"Track: {w.get('track', 'main')} Role: {w.get('role')}"
                     f"{' :: ' + str(w.get('status_reason')) if w.get('status_reason') else ''}")

    lines.extend([subsep, "[SHARED CONTEXT TRACKS]"])
    if not tracks:
        lines.append("  (No active tracks. Join or broadcast with join_track() / broadcast_track().)")
    for tname, tinfo in tracks.items():
        last = tinfo.get("last_entry") or {}
        st = last.get('station_id', 'none')
        unv = " [unverified]" if last.get("unverified") else ""
        parent = f" (parent: {last.get('parent')})" if last.get("parent") else ""
        lines.append(f"  [TRACK] '{tname}': {tinfo.get('count', 0)} events. "
                     f"Latest from `{st}`{parent}{unv}: {last.get('message', 'No dispatches yet')}")

    probe = _s._hud_probe(_s.HUD_PORT)
    if probe and probe.get("version") == _s.VERSION:
        hud_line = f"Live Web HUD running at: {_s._hud_url(_s.HUD_PORT)}"
    elif probe:
        hud_line = f"An older HUD (v{probe.get('version', '?')}) holds port {_s.HUD_PORT}. Restart it to update."
    else:
        hud_line = "Live Web HUD is not running. Offer to start it with start_hud()."
    lines.extend([sep, hud_line, sep])
    return "\n".join(lines)


def _get_reply_style_settings() -> dict:
    try:
        import chat.reply_styles as reply_styles
        return reply_styles.settings()
    except Exception:
        return {"default": "concise", "providers": {}}


def _get_governor_settings() -> dict:
    try:
        import models.governor as governor
        return governor.settings()
    except Exception:
        return {
            "enabled": True,
            "probe_calls_per_turn": 6,
            "providers": {"claude": True, "antigravity": True, "opencode": True, "pi": True},
        }


_DECISION_BACKENDS = ("none", "local", "gemini_decision", "jev")
_DECISION_REMOTE_KEY_SPECS = (
    ("gemini_decision", "GEMINI_API_KEY", "gemini_decision"),
    ("jev", "JEV_API_KEY", "jev"),
)


def _decision_api_keys() -> dict:
    """Server-side presence check for remote decision backend keys (booleans only, never values)."""
    out = {bid: False for bid, _, _ in _DECISION_REMOTE_KEY_SPECS}
    try:
        from worker_supervision import decisions as _decisions
        for bid, env_name, profile_id in _DECISION_REMOTE_KEY_SPECS:
            try:
                out[bid] = bool(_decisions._api_key(env_name, profile_id))
            except Exception:
                out[bid] = False
    except Exception:
        pass
    return out


def _decision_settings(cfg_data: dict) -> dict:
    """Decision backend & auto-act settings from config.json with safe defaults."""
    raw_backend = str(cfg_data.get("decision_backend") or "none").strip().lower()
    backend = raw_backend if raw_backend in _DECISION_BACKENDS else "none"
    min_conf = 0.7
    try:
        from worker_supervision.doctor import _decision_min_confidence
        min_conf = _decision_min_confidence(cfg_data)
    except Exception:
        raw_conf = cfg_data.get("decision_min_confidence", 0.7)
        if not isinstance(raw_conf, bool) and isinstance(raw_conf, (int, float)):
            val = float(raw_conf)
            if math.isfinite(val) and 0.0 <= val <= 1.0:
                min_conf = val
    return {
        "decision_backend": backend,
        "decision_min_confidence": round(float(min_conf), 4),
        "decision_auto_act": bool(cfg_data.get("decision_auto_act", False)),
        "decision_api_keys": _decision_api_keys(),
    }


def _decisions_jsonl_path() -> str:
    env_dir = (os.environ.get("SUBWAY_DIR") or "").strip()
    if env_dir:
        return os.path.join(env_dir, "decisions.jsonl")
    base = getattr(_s, "SUBWAY_DIR", None)
    if base:
        return os.path.join(str(base), "decisions.jsonl")
    return os.path.join(os.path.expanduser("~"), ".subway", "decisions.jsonl")


def recent_decisions(limit: int = 50) -> list:
    """Return the last `limit` parsed rows from decisions.jsonl with a safe fixed field set."""
    from collections import deque

    cap = max(1, min(int(limit or 50), 200))
    path = _decisions_jsonl_path()
    if not os.path.isfile(path):
        return []
    rows = deque(maxlen=cap)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                conf = rec.get("confidence")
                conf_val = None
                if isinstance(conf, (int, float)) and not isinstance(conf, bool):
                    fval = float(conf)
                    if math.isfinite(fval):
                        conf_val = round(fval, 4)
                ts = rec.get("time")
                if ts is None:
                    ts = rec.get("ts") if rec.get("ts") is not None else rec.get("timestamp")
                rows.append({
                    "worker_id": str(rec.get("worker_id") or "")[:80],
                    "choice": str(rec.get("choice") or "")[:80],
                    "confidence": conf_val,
                    "source": str(rec.get("source") or "")[:60],
                    "action_taken": str(rec.get("action_taken") or "")[:80],
                    "time": ts,
                })
    except OSError:
        return []
    return list(rows)


def _doctor_settings(cfg_data=None) -> dict:
    """The failure doctor settings, read from config.json with the CONTRACT defaults."""
    if cfg_data is None:
        cfg_data = _s._load_json("config.json")
    cfg_data = cfg_data if isinstance(cfg_data, dict) else {}
    dec = _decision_settings(cfg_data)
    try:
        from worker_supervision.doctor import (doctor_mode, doctor_budget_mode,
                                               doctor_budget_tokens, doctor_budget_ceiling)
    except Exception:
        return {"doctor_mode": "auto", "doctor_budget_mode": "dynamic",
                "doctor_budget_tokens": 150000, "doctor_budget_ceiling": 400000,
                **dec}
    return {
        "doctor_mode": doctor_mode(cfg_data),
        "doctor_budget_mode": doctor_budget_mode(cfg_data),
        "doctor_budget_tokens": doctor_budget_tokens(cfg_data),
        "doctor_budget_ceiling": doctor_budget_ceiling(cfg_data),
        **dec,
    }


def _settings_flat(cfg_data) -> dict:
    """Every global setting from the contract, flat, so the HUD reads one key per setting."""
    try:
        from . import settings_api
        return settings_api.read_all(cfg_data if isinstance(cfg_data, dict) else None)
    except Exception:
        return {}


LAND_MODES = ("merge", "preserve", "queue", "manual")


def _norm_land_mode(raw) -> str:
    """merge | preserve | queue | manual; anything else (missing, corrupt, wrong type) is merge."""
    mode = str(raw if raw is not None else "merge").strip().lower()
    return mode if mode in LAND_MODES else "merge"


def _fast_settings(cfg_data=None) -> dict:
    """Settings a click changes: config reads and mode getters only, cheap enough for every /api/status.
    Slow parts (capacity, models, quotas, budgets, rows) stay in the cached snapshot."""
    if cfg_data is None:
        cfg_data = _s._load_json("config.json")
    cfg_data = cfg_data if isinstance(cfg_data, dict) else {}
    return {
        **_settings_flat(cfg_data),
        "permission_mode": _s.get_permission_mode(), "terminal_mode": _s.get_terminal_mode(),
        "protected_commands": _s.get_protected_commands(), "protected_exceptions": _s.get_protected_exceptions(),
        "compaction": _s.get_compaction(), "compact_at_tokens": _s.compact_at_tokens(),
        "chat_budget": cfg_data.get("chat_budget_default") or cfg_data.get("chat_budget_tokens", 0),
        "archive": {"compress_days": cfg_data.get("archive_compress_days", "off"),
                    "delete_days": cfg_data.get("archive_delete_days", "off"),
                    "branch_days": cfg_data.get("archive_branch_days", "off"),
                    "choices": ["off", "3", "7", "30", "60", "90"]},
        "wake": {"policy": cfg_data.get("wake_events", "all"), "choices": ["all", "outcomes", "failures", "off"]},
        "principal": {"guard_enabled": bool(cfg_data.get("principal_guard_enabled", True)),
                      "max_reads": max(0, int(cfg_data.get("principal_max_reads", 30) or 0)),
                      "mcp_read_tools": guard.principal_mcp_read_tools(cfg_data),
                      "small_edit_lines": max(0, int(cfg_data.get("principal_small_edit_lines", 0) or 0)),
                      "turn_edit_lines": max(0, int(cfg_data.get("principal_turn_edit_lines", 0) or 0))},
        "hud_autostart": bool(cfg_data.get("hud_autostart", True)),
        "hud_open_in": str(cfg_data.get("hud_open_in") or "auto"),
        "hud_open_on_use": bool(cfg_data.get("hud_open_on_use", True)),
        "god_mode": bool(cfg_data.get("god_mode", False)),
        "worker_limits": cfg_data.get("worker_limits", True) is not False,
        "max_workers": cfg_data.get("max_workers"),
        "local_memory_guard": cfg_data.get("local_memory_guard", True) is not False and os.environ.get("SUBWAY_LOCAL_MEMORY_GUARD") != "0",
        "local_concurrency_limits": cfg_data.get("local_concurrency_limits", True) is not False,
        "max_local_workers": cfg_data.get("max_local_workers"),
        "hub_concurrency_limits": cfg_data.get("hub_concurrency_limits", True) is not False,
        "hub_max_local": cfg_data.get("hub_max_local"),
        "hub_max_remote": cfg_data.get("hub_max_remote"),
        "private_routing": (
            cfg_data.get("private_routing")
            if cfg_data.get("private_routing") in ("local_only", "auto", "off") else "auto"
        ),
        "git_branch_mode": bool(cfg_data.get("git_branch_mode", False)),
        "land_mode": _norm_land_mode(cfg_data.get("land_mode", "merge")),
        "reply_style": _get_reply_style_settings(),
        "token_controls": {
            "read_budget": (cfg_data.get("read_budget") or {"reset": "compaction", "scope": "all"}),
            "nudge_builder_calls": int(cfg_data.get("nudge_builder_calls", 5) or 5),
            "nudge_default_calls": int(cfg_data.get("nudge_default_calls", 7) or 7),
            "no_edit_tool_calls": int(cfg_data.get("no_edit_tool_calls", 12) or 12),
            "models.governor": (lambda: _get_governor_settings())(),
        },
        "notification_targets": cfg_data.get("notification_targets", ["ide", "desktop"]),
        "notification_webhook": cfg_data.get("notification_webhook", ""),
        "edge_endpoints": cfg_data.get("edge_endpoints", []),
        "caffeinate": cfg_data.get("caffeinate", "off"),
        **_doctor_settings(cfg_data),
    }


def _live_settings(cfg_data=None, low_limits=None, benchmarks_meta=None, tracks_summary=None, quotas_data=None) -> dict:
    """The settings block, built from cheap live getters so /api/status always shows the current values."""
    if cfg_data is None:
        cfg_data = _s._load_json("config.json")
    if low_limits is None:
        low_limits = []
    if benchmarks_meta is None:
        b_info = _s._load_json("benchmarks.json")
        benchmarks_meta = {"source": b_info.get("source"), "fetched_at": b_info.get("fetched_at"), "error": b_info.get("error")}
    if tracks_summary is None:
        tracks_summary = {}
    if quotas_data is None:
        quotas_data = _s.load_quotas(refresh=not _s._sampler_running)
    slow = {
        "permission_modes": _s.PERMISSION_MODES,
        "protected_defaults": list(terminals.PROTECTED_DEFAULTS),
        "thread_permissions": _s.thread_permission_rows(),
        "capacity": _s.capacity(),
        "models": _s.model_catalog(),
        "benchmarks": benchmarks_meta,
        "chat_budgets": _s.chat_budget_rows(),
        "low_limits": low_limits,
        "budgets": _s.budget_rows(),
    }
    out = {**slow, **_fast_settings(cfg_data)}
    # config.json's raw "budgets" dict must not replace the computed rows the Budgets tab lists.
    out["budgets"] = slow["budgets"]
    return out


def patch_cached_worker(event_type: str, data: dict) -> None:
    """Spool listener: patch worker rows in every cached HUD snapshot so /api/status is current immediately."""
    if event_type != "worker" or not isinstance(data, dict) or not data.get("id"):
        return
    wid = data["id"]
    status = data.get("status")
    role = data.get("role")
    provider = data.get("provider")
    with _s._hud_cache_lock:
        for entry in _s._hud_cache.values():
            snap = entry.get("data") or {}
            rows = snap.get("workers")
            if not isinstance(rows, list):
                continue
            row = None
            for r in rows:
                if isinstance(r, dict) and (r.get("id") == wid or r.get("worker_id") == wid):
                    row = r
                    break
            if row is not None:
                if status is not None:
                    row["status"] = status
                if role is not None:
                    row["role"] = role
                if provider is not None:
                    row["provider"] = provider
            elif status in ("queued", "pending", "pending_approval", "running"):
                rows.insert(0, {"id": wid, "status": status, "role": role, "provider": provider})
            entry["stale"] = True
