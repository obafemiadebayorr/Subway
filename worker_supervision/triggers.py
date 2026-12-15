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


# Bus / chain fan-in barrier vocabulary. A `then` step may carry a `barrier`
# object (or the equivalent flat fields) describing which upstream workers it
# waits for and how a partial/failed upstream is treated.
FAN_IN_POLICIES = ("all_completed", "allow_partial")
_FAN_IN_STEP_FIELDS = frozenset({"wait_for", "policy", "include_failed", "chain_budget"})


def _parse_trigger_steps(raw: Any, label: str = "then") -> List[Dict[str, Any]]:
    """Parse and validate worker follow-up steps. Bad input is refused before anything is queued."""
    if raw in (None, "", []):
        return []
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            raise ValueError(f"{label} must be valid JSON.")
    else:
        data = raw
    if not isinstance(data, list):
        raise ValueError(f"{label} must be a JSON list of steps.")
    out = []
    for i, step in enumerate(data):
        if not isinstance(step, dict):
            raise ValueError(f"{label}[{i}] must be an object.")
        allowed_fields = _s._TRIGGER_STEP_FIELDS | _FAN_IN_STEP_FIELDS | {"barrier", "clean_context"}
        unknown = sorted(set(step) - allowed_fields)
        if unknown:
            raise ValueError(f"unknown field(s) in {label}[{i}]: {', '.join(unknown)}.")
        role = str(step.get("role") or "").strip()
        prompt = str(step.get("prompt") or "").strip()
        if not role or not prompt:
            raise ValueError(f"{label}[{i}] needs both role and prompt.")
        when = str(step.get("when") or "completed").lower()
        if when not in _s._TRIGGER_WHEN:
            raise ValueError(f"{label}[{i}] has unknown when '{when}'. Use {', '.join(_s._TRIGGER_WHEN)}.")
        include = str(step.get("include") or "patch").lower()
        if include not in _s._TRIGGER_INCLUDE:
            raise ValueError(f"{label}[{i}] has unknown include '{include}'. Use {', '.join(_s._TRIGGER_INCLUDE)}.")
        other_provider = step.get("other_provider", False)
        verdict = step.get("verdict", False)
        if not isinstance(other_provider, bool) or not isinstance(verdict, bool):
            raise ValueError(f"{label}[{i}] other_provider and verdict must be true or false.")
        clean_context = step.get("clean_context")
        if clean_context is not None and not isinstance(clean_context, bool):
            raise ValueError(f"{label}[{i}] clean_context must be true or false.")

        # Fan-in barrier fields. A barrier may be supplied as a nested object or
        # as flat step fields; both are normalised into step_dict so downstream
        # barrier/chain logic has a single shape to read.
        barrier = step.get("barrier")
        if barrier is not None and not isinstance(barrier, dict):
            raise ValueError(f"{label}[{i}].barrier must be an object.")
        if barrier is None:
            barrier = {}
        unknown_barrier = sorted(set(barrier) - _FAN_IN_STEP_FIELDS)
        if unknown_barrier:
            raise ValueError(f"unknown field(s) in {label}[{i}].barrier: {', '.join(unknown_barrier)}.")
        wait_for = step.get("wait_for", barrier.get("wait_for"))
        if wait_for is None:
            wait_for = []
        if (not isinstance(wait_for, (list, tuple)) or isinstance(wait_for, (str, bytes))
                or any(not isinstance(w, str) or not w for w in wait_for)):
            raise ValueError(f"{label}[{i}].wait_for must be a list of worker ids.")
        wait_for = list(wait_for)
        policy = step.get("policy", barrier.get("policy", "all_completed"))
        policy = str(policy or "all_completed").lower()
        if policy not in FAN_IN_POLICIES:
            raise ValueError(f"{label}[{i}] has unknown policy '{policy}'. Use {', '.join(FAN_IN_POLICIES)}.")
        include_failed = step.get("include_failed", barrier.get("include_failed", False))
        if not isinstance(include_failed, bool):
            raise ValueError(f"{label}[{i}].include_failed must be true or false.")
        chain_budget = step.get("chain_budget", barrier.get("chain_budget"))
        if chain_budget is not None and (isinstance(chain_budget, bool) or not isinstance(chain_budget, int) or chain_budget < 0):
            raise ValueError(f"{label}[{i}].chain_budget must be a non-negative integer.")
        max_tokens = step.get("max_tokens")
        if max_tokens is not None:
            if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 0:
                raise ValueError(f"{label}[{i}] max_tokens must be a non-negative integer.")
        for _cap_int in ("max_seconds", "max_tool_calls", "timeout_seconds"):
            _cap_val = step.get(_cap_int)
            if _cap_val is not None and (isinstance(_cap_val, bool) or not isinstance(_cap_val, int) or _cap_val < 0):
                raise ValueError(f"{label}[{i}].{_cap_int} must be a non-negative integer.")
        for _cap_pct in ("budget_session_pct", "budget_weekly_pct"):
            _cap_val = step.get(_cap_pct)
            if _cap_val is not None and (isinstance(_cap_val, bool) or not isinstance(_cap_val, (int, float))):
                raise ValueError(f"{label}[{i}].{_cap_pct} must be a number.")
        if step.get("permission_mode") is not None and not isinstance(step.get("permission_mode"), str):
            raise ValueError(f"{label}[{i}].permission_mode must be a string.")
        step_prov = str(step.get("provider") or "auto").lower()
        step_prov = {"claude-code": "claude", "opencode2": "opencode", "agy": "antigravity", "ollama": "local", "github-copilot": "copilot"}.get(step_prov, step_prov)
        step_model = str(step.get("model") or "")
        if step_prov == "copilot" and step_model and step_model != "auto" and _s.is_copilot_cli_refused(step_model):
            step_model = "auto"
        if step_prov != "auto" and step_model:
            ok, valid_m, err = _s._validate_model_for_provider(step_prov, step_model)
            if not ok:
                raise ValueError(err)
            step_model = valid_m
        if "capabilities" in step:
            caps = step["capabilities"]
            if not isinstance(caps, list) or any(not isinstance(c, str) for c in caps):
                raise ValueError(f"{label}[{i}] capabilities must be a list of strings.")
            for c in caps:
                if c not in _s.VALID_CAPABILITIES:
                    raise ValueError(f"{label}[{i}] has unknown capability '{c}'. Use {', '.join(sorted(_s.VALID_CAPABILITIES))}.")
        if "effort" in step:
            effort_raw = step["effort"]
            if not isinstance(effort_raw, str):
                raise ValueError(f"{label}[{i}] effort must be a string.")
            effort_val = effort_raw.lower()
            if effort_val not in _s._TRIGGER_EFFORTS:
                raise ValueError(f"{label}[{i}] has unknown effort '{effort_val}'. Use {', '.join(_s._TRIGGER_EFFORTS)}.")
        step_dict = {
            "role": role,
            "prompt": prompt,
            "provider": step_prov,
            "model": step_model,
            "when": when,
            "include": include,
            "other_provider": other_provider,
            "max_tokens": int(max_tokens or 0),
            "verdict": verdict,
            "wait_for": wait_for,
            "policy": policy,
            "include_failed": include_failed,
            "chain_budget": chain_budget,
            "barrier": {
                "wait_for": wait_for,
                "policy": policy,
                "include_failed": include_failed,
                "chain_budget": chain_budget,
            },
            "then": _s._parse_trigger_steps(step.get("then"), f"{label}[{i}].then"),
        }
        for _cap_key in ("max_seconds", "max_tool_calls", "timeout_seconds", "budget_session_pct",
                         "budget_weekly_pct", "permission_mode"):
            if _cap_key in step:
                step_dict[_cap_key] = step[_cap_key]
        if "capabilities" in step:
            step_dict["capabilities"] = list(step["capabilities"])
        if clean_context is not None:
            step_dict["clean_context"] = clean_context
        if "effort" in step:
            step_dict["effort"] = step["effort"].lower()
        if "unit" in step:
            unit = step["unit"]
            if (not isinstance(unit, dict) or isinstance(unit.get("index"), bool)
                    or not isinstance(unit.get("index"), int) or not isinstance(unit.get("cwd"), str) or not unit["cwd"]):
                raise ValueError(f"{label}[{i}].unit must be an object with an integer index and a cwd.")
            step_dict["unit"] = {k: unit[k] for k in ("index", "cwd", "title", "verify", "brief", "context", "total", "after", "chain_id", "caps",
                                                       "max_tokens", "max_seconds", "max_tool_calls", "timeout_seconds",
                                                       "budget_session_pct", "budget_weekly_pct", "permission_mode")
                                 if k in unit}  # chain_id + brief: the unit's own manifest and pinned brief
        if "code" in step:
            code_list = step["code"]
            if not isinstance(code_list, list) or any(not isinstance(c, str) for c in code_list):
                raise ValueError(f"{label}[{i}].code must be a list of strings.")
            step_dict["code"] = list(code_list)
        out.append(step_dict)
    return out


def _review_trigger_step(review: str) -> Optional[Dict[str, Any]]:
    review = (review or "").strip()
    if not review:
        return None
    provider, model = "auto", ""
    if review.lower() != "auto":
        if "/" not in review:
            raise ValueError("review must be '', 'auto', or 'provider/model'.")
        provider, model = (part.strip() for part in review.split("/", 1))
        if not provider or not model:
            raise ValueError("review must be '', 'auto', or 'provider/model'.")
    raw = [{
        "role": "Reviewer", "prompt": _s._REVIEW_PROMPT, "provider": provider.lower(), "model": model,
        "when": "completed", "include": "patch", "other_provider": True, "max_tokens": 0,
        "verdict": True, "then": [], "effort": "low",
    }]
    return _s._parse_trigger_steps(raw, label="review")[0]


def _resolve_review_step(step: Dict[str, Any], meta: Dict[str, Any], child_prompt: str) -> Tuple[str, str]:
    """Dynamically select a capable reviewer respecting remaining allowance, shed_at_pct, and other_provider."""
    provider = str(step.get("provider") or "auto").lower()
    model = str(step.get("model") or "")
    if provider == "copilot" and model and model != "auto" and _s.is_copilot_cli_refused(model):
        model = "auto"
    if provider == "auto":
        role = str(step.get("role") or "Reviewer")
        try:
            route = _s.route_task(child_prompt, role=role)
        except Exception:
            route = {}
        # Reviews stay off Claude first; only then prefer a provider other than the builder's.
        try:  # Settings → Workers → "Never reroute to" also keeps reviews off those models.
            from hud_server import settings_api as _sa
            avoid = [a.strip().lower() for a in str(_sa.value("reroute_avoid_models") or "").split(",") if a.strip()]
        except Exception:
            avoid = []
        picks = [p for p in (route.get("picks") or []) if p.get("provider") != "claude" and not any(a in str(p.get("model") or "").lower() for a in avoid)] or [{"provider": "opencode"}]
        if step.get("other_provider") and meta.get("provider"):
            diff_prov = [pick for pick in picks if pick.get("provider") != meta.get("provider")]
            picks = diff_prov or picks
        if picks:
            provider = picks[0].get("provider") or "auto"
            if not model:
                model = picks[0].get("model") or ""
    return provider, model


def _mark_unit_spawn_failed(unit_step: Dict[str, Any], error: str, meta: Optional[Dict[str, Any]] = None) -> None:
    from workers import units as _units
    note = ("next unit could not start: " + str(error))[:200]
    chain_id = str(unit_step.get("chain_id") or "")
    target_cwd = str(unit_step.get("cwd") or "")
    if meta:
        source_repo = str(meta.get("repo") or meta.get("project_dir") or "")
        worktree = str(meta.get("worktree") or "")
        if source_repo and (not target_cwd or (worktree and os.path.realpath(target_cwd) == os.path.realpath(worktree))):
            target_cwd = source_repo
    if target_cwd and not _units.load_manifest(target_cwd, chain_id):
        common = _units._git(target_cwd, "rev-parse", "--git-common-dir")
        if common:
            common_abs = common if os.path.isabs(common) else os.path.normpath(os.path.join(target_cwd, common))
            parent_repo = os.path.dirname(common_abs)
            if parent_repo and _units.load_manifest(parent_repo, chain_id):
                target_cwd = parent_repo
    try:
        _units._mark(target_cwd, int(unit_step["index"]), _units.FAILED, note=note, chain_id=chain_id)
    except Exception:
        pass
    try:
        _s.log(f"unit {int(unit_step['index']) + 1} in {target_cwd} could not start: {error}")
    except Exception:
        pass


def _note_step_failed(worker_id: str, meta: Dict[str, Any], step: Dict[str, Any], err: str) -> None:
    """A follow-up step could not start: record it on the parent and tell the track, never fail silently."""
    role = str(step.get("role") or "")
    err_str = str(err)[:300]
    msg = f"{worker_id} follow-up '{role}' could not start: {str(err)[:200]}"
    with contextlib.suppress(Exception):
        with _s._state_lock("workers"):
            parent = _s._load_worker(worker_id) or meta
            parent.setdefault("trigger_errors", []).append({"role": role, "error": err_str})
            _s._save_worker(parent)
    with contextlib.suppress(Exception):
        _s._broadcast_track_internal(f"{worker_id} finished, but follow-up '{role}' could not start: {str(err)[:200]}",
                                     track=meta.get("track", "main"), station_id=worker_id)
    with contextlib.suppress(Exception):
        chat_id = _originating_chat_for_worker(meta)
        tid = str((meta or {}).get("thread_id") or "")
        ptid = str((meta or {}).get("parent_thread_id") or "")
        if tid or ptid:
            from threads import spawn as spawn_thread
            from worker_supervision import thread_wake
            target = ptid
            if tid:
                ent = spawn_thread.registry().get(tid) or {}
                target = str(ent.get("parent") or "") if ent.get("kind") == "child" else ""
            if target and spawn_thread.inbox_put(target, msg, worker_id):
                thread_wake.queue_thread(target)
                thread_wake.join_timers()
        elif chat_id and chat_id != "hud":
            if _s.WORKER_ID_RE.match(chat_id):
                from worker_supervision import thread_wake
                thread_wake.queue(chat_id, worker_id, msg, "failed")
                thread_wake.join_timers()
            else:
                import wake_driver
                wake_driver.wake_chat(
                    chat_id,
                    wake_driver.WakeEvent(
                        kind="worker_milestone",
                        worker_id=worker_id,
                        chat_id=chat_id,
                        text=msg,
                        data={"status": "failed", "reason": err_str},
                    ),
                    project_dir=str((meta or {}).get("project_dir") or ""),
                )


def _run_triggers(worker_id: str, result: Dict[str, Any]) -> None:
    """Start a worker's follow-up steps from its own record, so no orchestrator has to be watching."""
    meta = _s._load_worker(worker_id)
    if not meta:
        return
    status = str(result.get("status") or meta.get("status") or "")
    response = str(result.get("response") or meta.get("response") or meta.get("report") or "")
    verdict, verdict_reason = "none", ""
    is_reviewer = meta.get("verdict") is True or bool(meta.get("is_reviewer")) or "review" in str(meta.get("role", "")).lower()
    if is_reviewer:
        first = next((line.strip() for line in response.splitlines() if line.strip()), "")
        match = re.match(r"^(APPROVE|REJECT)\b[:\s\-]*(.*)$", first, re.IGNORECASE)
        if match:
            verdict = "approve" if match.group(1).upper() == "APPROVE" else "reject"
            verdict_reason = match.group(2).strip()
    reviewer_model = meta.get("model") or meta.get("provider") or "reviewer"
    with _s._state_lock("workers"):
        current = _s._load_worker(worker_id) or meta
        steps = [] if current.get("chain_stopped") else list(current.get("then") or [])
        current["then"] = []
        if is_reviewer:
            current["verdict"] = verdict
            current["verdict_reason"] = verdict_reason
            current["verdict_model"] = reviewer_model
        _s._save_worker(current)
    meta = current
    if meta.get("unit") and not meta.get("chain_stopped"):
        # Unit chain: only a completed, committed, verified unit lets the next one start.
        try:
            from workers import units as _units
            steps = _units.continue_steps(steps, _units.on_unit_done(worker_id, meta, status))
        except Exception:
            steps = []
    parent_id = meta.get("triggered_by") or ""
    if is_reviewer and parent_id:
        with _s._state_lock("workers"):
            parent = _s._load_worker(parent_id)
            if parent:
                parent["verdict"] = verdict
                parent["verdict_reason"] = verdict_reason
                parent["verdict_model"] = reviewer_model
                _s._save_worker(parent)
    if is_reviewer and parent_id and verdict == "approve":
        with contextlib.suppress(Exception):
            _p = _s._load_worker(parent_id) or {}
            _lar = _p.get("land_after_review") or {}
            if _lar:
                from workers import spawn as _sp
                _ok, _note = _sp._merge_worker_branch(_lar["repo"], _lar["branch"], _lar["base"],
                                                      str(_p.get("role") or "worker"), parent_id, meta=_p)
                _p["merged"], _p["land_note"] = _ok, _note
                _p.pop("land_after_review", None)
                _s._save_worker(_p)
    if is_reviewer and verdict != "none":
        word = "APPROVE" if verdict == "approve" else "REJECT"
        _s._broadcast_track_internal(f"Review of {worker_id} by {reviewer_model}: {word}: {verdict_reason}".rstrip(),
                                  track=meta.get("track", "main"), station_id=worker_id)
    if meta.get("dag"):  # a scheduled graph: launch whatever this finish unblocked
        with contextlib.suppress(Exception):
            from workers import dag as _dag
            _dag.advance(meta["dag"], worker_id, status, str(result.get("response") or meta.get("response") or meta.get("report") or ""))
    for step in steps:
        when = step.get("when") or "completed"
        if when == "always":
            pass
        elif when == "completed":
            if status != "completed":
                continue
        elif when == "failed":
            if status not in ("failed", "budget_stopped", "timed_out"):
                continue
        elif when == "approved":
            if verdict != "approve":
                continue
        elif when == "rejected":
            if verdict != "reject":
                continue
        else:
            continue
        want = step.get("include") or "patch"
        patch_text = ""
        if want in ("patch", "both"):
            patch_file = (meta.get("patch_path") or meta.get("review_diff_path")
                          or os.path.join(_s.WORKERS_DIR, f"{worker_id}.patch"))
            with contextlib.suppress(OSError):
                with open(patch_file, "r", encoding="utf-8", errors="replace") as f:
                    patch_text = f.read(_s._REVIEW_DIFF_LIMIT)
        real_resp = result.get("response") or (meta.get("response") if "Awaiting" not in str(meta.get("response", "")) else "")
        # The agent's own report first; the supervisor's note on how it ended is added, never substituted.
        report_text = str(real_resp or meta.get("report") or "").strip()
        end_note = str(result.get("reason") or "").strip()
        if end_note and end_note not in report_text:
            report_text = f"{report_text}\n\nSupervisor note: {end_note}".strip()
        _lar = meta.get("land_after_review") or {}
        if not patch_text and (_lar or meta.get("merge_commit")):  # isolated workers have no .patch file
            _rng = f"{_lar['base']}..{_lar['branch']}" if _lar else f"{meta['merge_commit']}^1..{meta['merge_commit']}"
            with contextlib.suppress(Exception):
                patch_text = subprocess.run(["git", "-C", str(_lar.get("repo") or meta.get("project_dir") or "."), "diff", _rng],
                                            capture_output=True, text=True, timeout=60).stdout[:_s._REVIEW_DIFF_LIMIT]
        if not patch_text and meta.get("review_diff_note"):
            patch_text = str(meta["review_diff_note"])
        is_clean_critic = bool(step.get("verdict")) and bool(step.get("clean_context", True))
        if is_clean_critic and not str(patch_text).strip() and "No files changed." in end_note:  # nothing changed: don't spend a reviewer on it
            with contextlib.suppress(Exception):
                _s._broadcast_track_internal(f"{worker_id}: review skipped, it changed no files.",
                                             track=meta.get("track", "main"), station_id=worker_id)
            continue
        if is_clean_critic:
            pieces = [patch_text] if patch_text else ["No diff available."]
        else:
            if want in ("patch", "both") and not patch_text:
                patch_text = report_text[:40000]
            pieces = []
            if want in ("patch", "both") and patch_text:
                pieces.append(patch_text)
            if want in ("report", "both") and report_text:
                pieces.append(report_text[:40000])
        included = "\n\n".join(piece for piece in pieces if piece)
        child_prompt = str(step.get("prompt") or "").rstrip()
        if step.get("verdict"):  # Reviewers judge the patch against the task, whatever provider runs them.
            task_text = _s._reviewer_task_text(meta.get("prompt") or "")
            if task_text:
                child_prompt += f"\n\nTASK:\n{task_text}"
        if is_clean_critic:
            critic_header = (
                "Clean-context review: judge ONLY from the specification and diff below "
                "(producer reasoning is intentionally excluded). Emit APPROVE or REJECT with concrete file:line defects.\n\n"
            )
            if "Clean-context review:" not in child_prompt:
                child_prompt = critic_header + child_prompt
        unit_step = step.get("unit") if isinstance(step.get("unit"), dict) else None
        sa = meta.get("spin_args") or {}
        if unit_step:
            from workers import units as _units
            try:
                # F6: verify/brief pinned at spin time win over the (tamperable) manifest file.
                child_prompt = _units.unit_prompt(str(unit_step["cwd"]), int(unit_step["index"]),
                                                  pinned_verify=unit_step.get("verify"),
                                                  pinned_brief=unit_step.get("brief"),
                                                  chain_id=str(unit_step.get("chain_id") or ""),
                                                  context=unit_step.get("context"))  # never the legacy file
            except (ValueError, KeyError) as exc:
                _mark_unit_spawn_failed(unit_step, f"no unit prompt: {exc}")
                _note_step_failed(worker_id, meta, step, f"no unit prompt: {exc}")
                continue
            provider, model = str(meta.get("provider") or "auto"), str(meta.get("model") or "")
            _step_caps = dict(unit_step.get("caps") or {})
            step_max_tokens = int(step.get("max_tokens") or _step_caps.get("max_tokens") or sa.get("max_tokens") or 0)
        else:
            child_prompt += f"\n\nPREVIOUS WORKER {worker_id} ({meta.get('role') or 'worker'}, {status}):\n{included}"
            provider, model = _s._resolve_review_step(step, meta, child_prompt)
            step_max_tokens = int(step.get("max_tokens") or 0)
            if not step_max_tokens:
                step_max_tokens = 160000 if provider == "claude" else 80000
        try:
            with _s._thread_parent(worker_id, "followed", {"role": step.get("role"), "verdict": bool(step.get("verdict"))}):
                spin_kwargs = dict(
                    role=str(step["role"]),
                    prompt=child_prompt,
                    provider=provider,
                    model=model,
                    track=meta.get("track") or "main",
                    project_dir=meta.get("project_dir") or "",
                    max_tokens=step_max_tokens,
                    isolate=True,
                    then=json.dumps(step.get("then") or []),
                )
                if unit_step:
                    # Same provider/model/caps/budgets as the unit before; isolated; each unit lands by merge before the next starts.
                    spin_kwargs["isolate"] = True
                    try:
                        from hud_server import settings_api as _settings_api
                        _cfg = _s._load_json("config.json") or {}
                        if str(_settings_api.value("units_budget", _cfg) or "pool") == "pool":
                            _man = _units.load_manifest(str(unit_step["cwd"])) or {}
                            _pool = int(_man.get("call_pool") or 0)
                            if _pool > 0:
                                spin_kwargs["max_tool_calls"] = _units.call_pool_remaining(_man)
                    except Exception:
                        pass
                    spin_kwargs["code"] = list(step.get("code") or []) or None
                    spin_kwargs["_unit_step"] = True
                    spin_kwargs["capabilities"] = list(sa.get("capabilities") or [])
                    for key in ("max_seconds", "max_tool_calls", "effort", "permission_mode", "budget_session_pct",
                                "budget_weekly_pct", "max_budget_usd", "private", "timeout_seconds", "doctor"):
                        if sa.get(key) not in (None, ""):
                            spin_kwargs[key] = sa[key]
                    # Chain caps pinned on the step/unit at spin time win over the parent's spin_args.
                    for key in ("max_seconds", "max_tool_calls", "timeout_seconds", "budget_session_pct",
                                "budget_weekly_pct", "permission_mode"):
                        _cap_val = step.get(key, _step_caps.get(key))
                        if _cap_val not in (None, ""):
                            spin_kwargs[key] = _cap_val
                    if step.get("max_tokens"):
                        spin_kwargs["max_tokens"] = int(step["max_tokens"])
                if step.get("capabilities") is not None:
                    spin_kwargs["capabilities"] = step["capabilities"]
                if step.get("effort") is not None:
                    spin_kwargs["effort"] = step["effort"]
                if not unit_step and step.get("code"):
                    spin_kwargs["code"] = list(step["code"])
                res = _s.t_spin_worker(**spin_kwargs)
        except Exception as exc:
            if unit_step:
                _mark_unit_spawn_failed(unit_step, f"{type(exc).__name__}: {exc}", meta=meta)
            _note_step_failed(worker_id, meta, step, f"{type(exc).__name__}: {exc}")
            continue
        if isinstance(res, str) and res.startswith("Error:"):
            if unit_step:
                _mark_unit_spawn_failed(unit_step, res, meta=meta)
            _note_step_failed(worker_id, meta, step, res)
            continue
        child_match = re.search(r"worker_[0-9a-f]{6}", res)
        if not child_match:
            continue
        child_id = child_match.group(0)
        child = _s._load_worker(child_id)
        if child:
            child["triggered_by"] = worker_id
            if step.get("unit"):
                child["unit"] = step["unit"]
            child["verdict"] = bool(step.get("verdict"))
            child["is_reviewer"] = bool(step.get("verdict"))
            _s._save_worker(child)
            from threads import edges as thread_edges
            thread_edges.edge("reviewed" if step.get("verdict") else "handed_off", worker_id, child_id,
                              {"role": step.get("role"), "when": step.get("when") or "completed"})
        with _s._state_lock("workers"):
            parent = _s._load_worker(worker_id) or meta
            parent.setdefault("triggered", []).append(child_id)
            _s._save_worker(parent)
        _s._broadcast_track_internal(f"{worker_id} finished; started {child_id} ({step.get('role')})",
                                  track=meta.get("track", "main"), station_id=worker_id)
        with contextlib.suppress(Exception):
            _s._launch_worker(child_id)


def t_on_worker_done(worker_id: str, then: str = "") -> str:
    """Attach follow-up steps to a worker already running, or fire them now if it has finished."""
    from hud_server import settings_api as _shapes
    if str(then or "").strip() not in ("", "[]") and not _shapes.shape_enabled("pipeline"):
        return "Error: then= chains (pipeline shape) are turned off in Settings > Workers > Delegation."
    meta = _s._load_worker(worker_id)
    if not meta:
        return f"Error: worker `{worker_id}` not found."
    try:
        steps = _s._parse_trigger_steps(then)
    except ValueError as exc:
        return f"Error: {exc}"
    if not steps:
        return "Error: then must contain at least one step."
    active = ("pending_approval", "approved", "launching", "running", "stopping", "queued")
    if meta.get("status") in active:
        with _s._state_lock("workers"):
            current = _s._load_worker(worker_id) or meta
            current["then"] = list(current.get("then") or []) + steps
            _s._save_worker(current)
        return f"[TRIGGERS ADDED] Worker `{worker_id}` will start {len(steps)} step(s) when it finishes."
    with _s._state_lock("workers"):
        current = _s._load_worker(worker_id) or meta
        current["then"] = list(current.get("then") or []) + steps
        _s._save_worker(current)
    errors_before = len(current.get("trigger_errors") or [])
    result: Dict[str, Any] = {}
    with contextlib.suppress(OSError, ValueError):
        with open(_s._exit_file(worker_id), "r", encoding="utf-8") as f:
            result = json.load(f)
    if not result:
        result = {"status": meta.get("status"), "exit_code": meta.get("exit_code"),
                  "reason": meta.get("report") or "", "response": meta.get("report") or ""}
    _s._run_triggers(worker_id, result)
    # Say when a step could not start, instead of claiming they all did.
    errors = list((_s._load_worker(worker_id) or {}).get("trigger_errors") or [])[errors_before:]
    if errors:
        lines = "\n".join(f"- {e.get('role') or 'step'}: {e.get('error')}" for e in errors)
        return (f"[TRIGGERS FAILED] Worker `{worker_id}` already finished; "
                f"{len(errors)} follow-up step(s) could not start:\n{lines}")
    return f"[TRIGGERS FIRED] Worker `{worker_id}` already finished; started its follow-up steps."



def _originating_chat_for_worker(meta: Dict[str, Any]) -> str:
    chat = str((meta or {}).get("launched_by") or (meta or {}).get("thread") or (meta or {}).get("thread_root") or "").strip()
    if (not chat or chat == "hud" or _s.WORKER_ID_RE.match(chat)) and (meta or {}).get("iteration_id"):
        with contextlib.suppress(Exception):
            import workers.iteration as iteration
            st = iteration._load_state((meta or {}).get("iteration_id"))
            if st:
                chat = iteration._originating_chat_for_iteration(st)
    return chat


def _wake_worker_milestone(worker_id: str, meta: Dict[str, Any], result: Dict[str, Any]) -> None:
    """Milestone wake for originating chat after completion/follow-up completion."""
    with contextlib.suppress(Exception):
        from worker_supervision import thread_wake
        thread_wake.flush_if_pending(worker_id)
    iter_id = (meta or {}).get("iteration_id") or (_s._load_worker(worker_id) or {}).get("iteration_id")
    phase = (meta or {}).get("iteration_phase") or (_s._load_worker(worker_id) or {}).get("iteration_phase")
    if iter_id and phase != "overseer":
        return
    chat_id = _originating_chat_for_worker(meta)
    if (not chat_id or chat_id == "hud") and not ((meta or {}).get("thread_id") or (meta or {}).get("parent_thread_id")):
        return
    status = str((result or {}).get("status") or (meta or {}).get("status") or "unknown")
    reason = str((result or {}).get("reason") or "").strip()
    report = str((meta or {}).get("report") or (result or {}).get("response") or "").strip()
    role = str((meta or {}).get("role") or "")
    role_part = f" ({role})" if role else ""
    summary = (f"[SUBWAY MILESTONE] worker {worker_id}{role_part} {status}" + (f": {reason[:160]}" if reason else "")
               + (f"\n{report[:300]}\nFull report: ~/.subway/reports/{worker_id}.md" if report and report[:160] != reason[:160] else ""))
    with contextlib.suppress(Exception):
        import usage.compaction as _compaction
        _split_tid = str((meta or {}).get("thread_id") or "")
        _split_summary = report or reason
        if not (_split_tid and _compaction.update_split_index_on_finish(_split_tid, status, _split_summary)):
            _compaction.update_split_index_on_finish(worker_id, status, _split_summary)
    tid = str((meta or {}).get("thread_id") or "")
    ptid = str((meta or {}).get("parent_thread_id") or "")
    if tid or ptid:  # Native threads: results go to a thread's inbox, never to a run id.
        from threads import spawn as spawn_thread
        from worker_supervision import thread_wake
        target = ptid
        if tid:  # a run of a thread ended: book it; independent threads report to nobody
            usage = (meta or {}).get("usage") or {}
            spawn_thread.run_ended(tid, worker_id, int(usage.get("total_tokens") or 0), 0.0)
            ent = spawn_thread.registry().get(tid) or {}
            target = str(ent.get("parent") or "") if ent.get("kind") == "child" else ""
        if target and spawn_thread.inbox_put(target, summary, worker_id):
            thread_wake.queue_thread(target)
        thread_wake.join_timers()  # The supervisor exits next; fire the batched delivery first.
        return
    if _s.WORKER_ID_RE.match(chat_id):
        conv = (meta or {}).get("conversation")
        if conv and conv == (_s._load_worker(chat_id) or {}).get("conversation"):
            return  # A thread's own run ending must never wake its own chain (Railyard looped on this).
        with contextlib.suppress(Exception):
            from worker_supervision import thread_wake
            thread_wake.queue(chat_id, worker_id, summary, status)
            thread_wake.join_timers()  # The supervisor exits next; fire the batched wake first.
        return
    if (meta or {}).get("_digest_recorded"):
        return
    try:
        import wake_driver
        wake_driver.wake_chat(chat_id, wake_driver.WakeEvent(kind="worker_milestone", worker_id=worker_id,
                                                              chat_id=chat_id, text=summary,
                                                              data={"status": status, "reason": reason[:500]}),
                              project_dir=str((meta or {}).get("project_dir") or ""))
    except Exception as e:
        print(f"[wake] worker_milestone for {chat_id} failed: {e!r}", file=sys.stderr)
    with contextlib.suppress(Exception):
        _s._broadcast_track_internal(summary, track=str((meta or {}).get("track") or "main"), station_id=worker_id)
    with contextlib.suppress(Exception):
        from notify_driver import dispatch_notification
        dispatch_notification("Subway: Worker Milestone", summary, kind="worker_milestone",
                              data={"worker_id": worker_id, "chat_id": chat_id, "status": status, "track": (meta or {}).get("track", "main")})
