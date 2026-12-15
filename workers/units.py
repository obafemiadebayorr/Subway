"""Unit-chained workers: one manifest per chain (.subway-units/<chain_id>.json), one short fresh worker per unit.

Each unit runs in an isolated worktree and lands by merge before the next unit starts, so a
half-finished unit never leaves the main tree broken. A unit is done only when its worker
completed, its branch merged (HEAD moved) and its verify command exited 0.
The chain itself rides on the existing `then` machinery: each later unit is a nested follow-up step.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
from typing import Any, Callable, Dict, List, Optional, Tuple

MANIFEST_NAME = ".subway-units.json"
MANIFEST_DIR = ".subway-units"
VERIFY_TIMEOUT = 600
MAX_UNITS = 12
SUMMARY_CHARS = 600  # about 150 tokens
TODO, DONE, FAILED = "[ ]", "[x]", "[!]"
_UNIT_FIELDS = {"title", "prompt", "code", "verify", "after"}


def _git(cwd: str, *args: str) -> str:
    try:
        proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def head_sha(cwd: str) -> str:
    return _git(cwd, "rev-parse", "HEAD")


def _is_ancestor(cwd: str, sha: str) -> bool:
    if not sha:
        return False
    try:
        proc = subprocess.run(["git", "-C", cwd, "merge-base", "--is-ancestor", sha, "HEAD"],
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


@contextlib.contextmanager
def _lock():
    try:
        import server as _s
        ctx = _s._state_lock("units")
    except Exception:
        ctx = contextlib.nullcontext()
    with ctx:
        yield


def manifest_path(cwd: str, chain_id: str = "") -> str:
    if chain_id:
        return os.path.join(cwd, MANIFEST_DIR, f"{chain_id}.json")
    return os.path.join(cwd, MANIFEST_NAME)


def load_manifest(cwd: str, chain_id: str = "") -> Optional[Dict[str, Any]]:
    path = manifest_path(cwd, chain_id)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = None
    if data is None and not chain_id:
        # Single-chain compat: if legacy is absent, fall back to per-chain manifests.
        d = os.path.join(cwd, MANIFEST_DIR)
        try:
            files = [os.path.join(d, n) for n in os.listdir(d) if n.endswith(".json")]
        except OSError:
            files = []
        if files:
            # Prefer the most recently modified manifest for single-chain callers.
            files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
            for path in files:
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except (OSError, ValueError):
                    data = None
                if isinstance(data, dict):
                    break
    if not isinstance(data, dict) or not isinstance(data.get("units"), list) or not data["units"]:
        return None
    for entry in data["units"]:
        if not isinstance(entry, dict) or entry.get("status") not in (TODO, DONE, FAILED):
            return None
    return data


def save_manifest(cwd: str, manifest: Dict[str, Any], chain_id: str = "") -> None:
    if not chain_id:
        chain_id = str(manifest.get("chain_id") or "")
    path = manifest_path(cwd, chain_id)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    try:
        from core import store
        store._write_json_atomic(path, manifest)
        return
    except ImportError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    os.replace(tmp, path)


def validate_units(units: Any) -> Tuple[List[Dict[str, Any]], str]:
    """(clean units, error). Each unit: title, prompt, optional code (list of str), optional verify (str)."""
    if not isinstance(units, list) or not units:
        return [], "units must be a non-empty list of {title, prompt, code, verify}."
    if len(units) > MAX_UNITS:
        return [], f"units has {len(units)} entries; the limit is {MAX_UNITS}."
    clean: List[Dict[str, Any]] = []
    for i, u in enumerate(units):
        if not isinstance(u, dict):
            return [], f"units[{i}] must be an object."
        unknown = sorted(set(u) - _UNIT_FIELDS)
        if unknown:
            return [], f"unknown field(s) in units[{i}]: {', '.join(unknown)}."
        title = str(u.get("title") or "").strip()
        prompt = str(u.get("prompt") or "").strip()
        if not title or not prompt:
            return [], f"units[{i}] needs both title and prompt."
        code = u.get("code") or []
        if not isinstance(code, list) or any(not isinstance(c, str) or not c.strip() for c in code):
            return [], f"units[{i}].code must be a list of non-empty strings."
        verify = u.get("verify") or ""
        if not isinstance(verify, str):
            return [], f"units[{i}].verify must be a string."
        after = str(u.get("after") or "success").strip().lower()
        if after not in ("success", "any"):
            return [], f'units[{i}].after must be "success" or "any".'
        entry = {"title": title[:80], "prompt": prompt, "code": [c.strip() for c in code], "verify": verify.strip()}
        if after == "any":
            entry["after"] = "any"  # only stored when set, so existing manifests keep their hash
        clean.append(entry)
    return clean, ""


def units_hash(clean: List[Dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(clean, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def summary(manifest: Dict[str, Any]) -> str:
    lines = []
    for i, e in enumerate(manifest["units"]):
        sha = f" ({str(e.get('sha') or '')[:7]})" if e.get("sha") else ""
        lines.append(f"{e['status']} {i + 1}. {str(e.get('title') or '')[:60]}{sha}")
    text = "\n".join(lines)
    return text if len(text) <= SUMMARY_CHARS else text[:SUMMARY_CHARS - 1] + "…"


CAP_FIELDS = ("max_tokens", "max_seconds", "max_tool_calls", "timeout_seconds",
              "budget_session_pct", "budget_weekly_pct", "permission_mode")


def normalize_caps(caps: Optional[Dict[str, Any]] = None, **overrides: Any) -> Dict[str, Any]:
    """Chain caps carried to every unit, with defaults for absent fields."""
    out: Dict[str, Any] = dict(caps or {})
    for k, v in overrides.items():
        if v not in (None, ""):
            out[k] = v
    for k in ("max_tokens", "max_seconds", "max_tool_calls", "timeout_seconds"):
        try:
            out[k] = int(out.get(k) or 0)
        except (TypeError, ValueError):
            out[k] = 0
    for k in ("budget_session_pct", "budget_weekly_pct"):
        if out.get(k) in (None, ""):
            out[k] = None
    if not out.get("permission_mode"):
        out["permission_mode"] = None
    return {k: out.get(k) for k in CAP_FIELDS}


def unit_meta(clean: List[Dict[str, Any]], index: int, cwd: str, context: str = "",
              caps: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    caps = normalize_caps(caps)
    return {"index": index, "cwd": cwd, "title": clean[index]["title"], "verify": clean[index]["verify"],
            "brief": clean[index]["prompt"], "context": context,
            "total": len(clean), "after": clean[index].get("after", "success"),
            "chain_id": units_hash(clean)[:12], "caps": caps, **caps}


def unit_prompt(cwd: str, index: int, clean: Optional[List[Dict[str, Any]]] = None,
                pinned_verify: Optional[str] = None, pinned_brief: Optional[str] = None,
                chain_id: str = "", context: Optional[str] = None) -> str:
    """Manifest summary + this unit's brief. Built when the unit starts so the statuses are current.

    F6: verify/brief pinned at spin time (unit_meta/chain_steps) override the manifest file when
    provided — the manifest sits uncommitted in the tree and a tampered `verifies[i]` used to be
    executed with shell=True in the main checkout on the resume path."""
    if not chain_id and clean:
        chain_id = units_hash(clean)[:12]
    manifest = load_manifest(cwd, chain_id)
    if not manifest and chain_id:
        manifest = load_manifest(cwd)  # legacy fallback
    if not manifest or index >= len(manifest["units"]):
        raise ValueError(f"no unit {index + 1} in {manifest_path(cwd, chain_id)}")
    entry = manifest["units"][index]
    brief = (clean[index]["prompt"] if clean else
             (pinned_brief if pinned_brief is not None else (manifest.get("briefs") or [""] * (index + 1))[index]))
    verify = (clean[index]["verify"] if clean else
              (pinned_verify if pinned_verify is not None else (manifest.get("verifies") or [""] * (index + 1))[index]))
    n = len(manifest["units"])
    # The spin's own prompt is the brief every unit shares (API facts, standing rules): without it a
    # unit only sees its own paragraph and has to rediscover the rest by reading.
    shared = str(context if context is not None else (manifest.get("context") or "")).strip()
    lines = [f"UNITS (you are unit {index + 1} of {n}; earlier units are finished and committed):",
             summary(manifest), ""]
    if shared:
        lines += ["SHARED BRIEF (applies to every unit):", shared, ""]
    lines += [
             f"Do ONLY unit {index + 1}: {entry['title']}", brief]
    if verify:
        lines += ["", f"Verify (must exit 0): {verify}"]
    lines += ["", "When done: run the verify command if there is one, then `git add <the files you changed>` "
              "(never git add -A; do not commit .subway-units/ or .subway-units.json) and `git commit -m \"<unit title>\"`. "
              "Stop right after committing."]
    return "\n".join(lines)


def chain_steps(clean: List[Dict[str, Any]], start: int, cwd: str, context: str = "", caps: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Nested follow-up steps for units start+1 .. end, for the `then` machinery."""
    caps = normalize_caps(caps)
    nested: List[Dict[str, Any]] = []
    for i in range(len(clean) - 1, start, -1):
        nested = [{
            "role": f"Unit {i + 1}: {clean[i]['title']}"[:60],
            "prompt": "(built from .subway-units.json when this step fires)",
            "provider": "auto", "model": "", "include": "report",
            "when": "always" if clean[i].get("after") == "any" else "completed",
            "other_provider": False, "max_tokens": caps.get("max_tokens") or 0, "verdict": False,
            "max_seconds": caps.get("max_seconds") or 0,
            "max_tool_calls": caps.get("max_tool_calls") or 0,
            "timeout_seconds": caps.get("timeout_seconds") or 0,
            "budget_session_pct": caps.get("budget_session_pct"),
            "budget_weekly_pct": caps.get("budget_weekly_pct"),
            "permission_mode": caps.get("permission_mode"),
            "unit": unit_meta(clean, i, cwd, context, caps=caps), "code": list(clean[i]["code"]), "then": nested,
        }]
    return nested


def plan(units: Any, cwd: str, max_tool_calls: int = 0, context: str = "",
         caps: Optional[Dict[str, Any]] = None, max_tokens: int = 0, max_seconds: int = 0,
         timeout_seconds: int = 0, budget_session_pct: Any = None, budget_weekly_pct: Any = None,
         permission_mode: Any = None, **extra_caps: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    """Validate, write or resume the manifest. Returns (plan, error).
    plan = {"done_all": bool, "start": int, "role": str, "prompt": str, "code": [...], "steps": [...], "unit": {...}}"""
    merged_caps = dict(caps or {})
    merged_caps.update({k: v for k, v in extra_caps.items() if k in CAP_FIELDS})
    if max_tool_calls:
        merged_caps.setdefault("max_tool_calls", max_tool_calls)
    eff_caps = normalize_caps(merged_caps, max_tokens=max_tokens or None, max_seconds=max_seconds or None,
                              timeout_seconds=timeout_seconds or None,
                              budget_session_pct=budget_session_pct, budget_weekly_pct=budget_weekly_pct,
                              permission_mode=permission_mode)
    # max_tool_calls positional arg wins over a caps dict when explicitly given to plan()
    if max_tool_calls:
        eff_caps["max_tool_calls"] = int(max_tool_calls or 0)
    clean, err = validate_units(units)
    if err:
        return None, err
    digest = units_hash(clean)
    chain_id = digest[:12]
    with _lock():
        manifest = load_manifest(cwd, chain_id)
        if not manifest:
            legacy = load_manifest(cwd)  # read-only fallback so old chains still resume
            if legacy and legacy.get("hash") == digest and len(legacy["units"]) == len(clean):
                manifest = legacy
        if not manifest or manifest.get("hash") != digest or len(manifest["units"]) != len(clean):
            base = head_sha(cwd)
            if not base:
                return None, "units need a git project with at least one commit (each unit must commit)."
            manifest = {"version": 1, "hash": digest, "base": base,
                        "call_pool": int(max_tool_calls or 0) * len(clean), "calls_used": 0,
                        "units": [{"title": u["title"], "status": TODO, "sha": ""} for u in clean]}
        else:
            for e in manifest["units"]:
                if e["status"] == DONE and not _is_ancestor(cwd, str(e.get("sha") or "")):
                    e["status"], e["sha"] = TODO, ""
                elif e["status"] == FAILED:
                    e["status"] = TODO
        manifest["chain_id"] = chain_id
        manifest["briefs"] = [u["prompt"] for u in clean]
        manifest["verifies"] = [u["verify"] for u in clean]
        manifest["context"] = str(context or "").strip()
        save_manifest(cwd, manifest, chain_id)
    start = next((i for i, e in enumerate(manifest["units"]) if e["status"] != DONE), None)
    if start is None:
        return {"done_all": True, "start": len(clean), "summary": summary(manifest)}, ""
    return {"done_all": False, "start": start, "role": f"Unit {start + 1}: {clean[start]['title']}"[:60],
            "prompt": unit_prompt(cwd, start, clean, chain_id=chain_id, context=context), "code": list(clean[start]["code"]),
            "steps": chain_steps(clean, start, cwd, context, caps=eff_caps),
            "unit": unit_meta(clean, start, cwd, context, caps=eff_caps), "caps": eff_caps}, ""


def call_pool_remaining(manifest: Optional[Dict[str, Any]]) -> int:
    """Calls left in a shared unit pool (floor 4). 0 when no pool is configured."""
    if not manifest:
        return 0
    pool = int(manifest.get("call_pool") or 0)
    if pool <= 0:
        return 0
    return max(4, pool - int(manifest.get("calls_used") or 0))


def _mark(cwd: str, index: int, status: str, sha: str = "", note: str = "", chain_id: str = "") -> None:
    with _lock():
        manifest = load_manifest(cwd, chain_id)
        if not manifest and chain_id:
            manifest = load_manifest(cwd)
        if not manifest or index >= len(manifest["units"]):
            return
        entry = manifest["units"][index]
        entry["status"], entry["sha"] = status, sha
        if note:
            entry["note"] = note[:300]
        else:
            entry.pop("note", None)
        save_manifest(cwd, manifest, chain_id if chain_id else "")


def on_unit_done(worker_id: str, meta: Dict[str, Any], status: str,
                 run: Callable[..., Any] = subprocess.run) -> bool:
    """Called from _run_triggers before follow-ups fire. True only when the chain may continue."""
    unit = meta.get("unit") or {}
    cwd, index = str(unit.get("cwd") or ""), unit.get("index")
    if not cwd or not isinstance(index, int):
        return False
    chain_id = str(unit.get("chain_id") or "")
    manifest = load_manifest(cwd, chain_id)
    if not manifest and chain_id:
        manifest = load_manifest(cwd)  # legacy fallback
    if not manifest or index >= len(manifest["units"]):
        return False
    try:
        used = int(meta.get("tool_calls") or 0)
    except (TypeError, ValueError):
        used = 0
    if used:
        with _lock():
            fresh = load_manifest(cwd, chain_id)
            if not fresh and chain_id:
                fresh = load_manifest(cwd)
            if fresh:
                fresh["calls_used"] = int(fresh.get("calls_used") or 0) + used
                save_manifest(cwd, fresh, chain_id)
                manifest = fresh
    if status != "completed":
        _mark(cwd, index, FAILED, note=f"worker {worker_id} ended {status}", chain_id=chain_id)
        return False
    # A patch applied to the main working tree (not merged on a branch) still landed the
    # unit's work in the tree the next unit starts from, so it is not a failed merge.
    land_text = " ".join(str(meta.get(k) or "") for k in ("land_note", "reason", "report", "response"))
    patch_applied = bool(meta.get("patch_applied")) or "patch applied to the working tree" in land_text.lower()
    if meta.get("isolate") and not meta.get("merged") and not patch_applied:
        note = meta.get("land_note") or "clash or no changes"
        _mark(cwd, index, FAILED, note=f"worker {worker_id} branch not merged: {note}", chain_id=chain_id)
        return False
    sha = head_sha(cwd)
    # Compare against the last unit that actually landed: with after="any" the one just before may have failed.
    prior = next((str(e.get("sha") or "") for e in reversed(manifest["units"][:index])
                  if e.get("status") == DONE and e.get("sha")), manifest["base"])
    if not patch_applied and (not sha or sha == prior):
        _mark(cwd, index, FAILED, note=f"worker {worker_id} made no commit", chain_id=chain_id)
        return False
    if patch_applied and not sha:
        sha = str(prior or "")
    verify = str(unit.get("verify") or "").strip()
    if verify:
        try:
            proc = run(verify, shell=True, cwd=cwd, capture_output=True, text=True, timeout=VERIFY_TIMEOUT)
            code = proc.returncode
            tail = ((getattr(proc, "stdout", "") or "") + (getattr(proc, "stderr", "") or ""))[-200:]
        except (OSError, subprocess.SubprocessError) as exc:
            code, tail = 1, str(exc)
        if code != 0:
            note = f"verify exited {code}: {tail}".strip()
            if patch_applied and not meta.get("merged"):
                note = f"patch applied to working tree but verify failed, chain stopped: {note}"
            _mark(cwd, index, FAILED, note=note, chain_id=chain_id)
            return False
    if patch_applied and not meta.get("merged"):
        _mark(cwd, index, DONE, sha=sha, note="patch applied to working tree (not merged)", chain_id=chain_id)
    else:
        _mark(cwd, index, DONE, sha=sha, chain_id=chain_id)
    return True


def continue_steps(steps: List[Dict[str, Any]], ok: bool) -> List[Dict[str, Any]]:
    """Follow-up steps allowed after a unit ends: all when it landed, else only units marked after="any"."""
    if ok:
        return steps
    return [s for s in steps if (s.get("unit") or {}).get("after") == "any"]
