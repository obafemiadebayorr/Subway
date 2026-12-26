"""Worker records, spawn, launch, verification, batch and swarm handlers, worker status tools.

Moved from server.py (Subway 1.3.5). Rule: server-level names are read late through `_s.NAME` so tests that patch `server.X` still apply. Import this module through server, not directly."""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import contextvars
import datetime as _dt
import difflib
import glob
import gzip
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
from system.binary_discovery import node_bin
import signal
import sqlite3
import subprocess
import sys
sys.modules.setdefault("server", sys.modules[__name__])  # one module object when run as a script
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

from .prompts import _clip_prompt_summary


def route_task(prompt: str, role: str = "", private: bool = False, god: bool = False,
               providers: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Pick models using all three signals:
    the task sets hard rules and how strong the model must be, the role sets which strength counts,
    and remaining allowance chooses among models that are good enough.
    """
    c = _s.estimate_complexity(prompt, role=role)
    text = prompt.lower()
    scale = _s._scale_of(text)
    bulk = scale >= 100 and _s._has_any(text, _s.BULK_WORDS)
    skill, skill_from = _s._skill_for(role, prompt)
    config = _s._load_json("config.json")
    privacy_mode = str(config.get("private_routing", "auto")).lower()
    if privacy_mode not in ("local_only", "auto", "off"):
        privacy_mode = "auto"
    import security.privacy as privacy
    assessment = privacy.assess(prompt) if privacy_mode != "off" else {"private": False, "reason": "", "kind": "none"}
    explicit_private = bool(private)
    privacy_flagged = explicit_private or (privacy_mode != "off" and assessment["private"])
    private_reason = "explicit private flag" if explicit_private else (assessment["reason"] if privacy_flagged else "")
    private_kind = "explicit_phrase" if explicit_private else (assessment["kind"] if privacy_flagged else "none")
    local_model = _s.choose_local_model(need_tools=False) if privacy_flagged else None
    force_local = privacy_flagged and (
        explicit_private or privacy_mode in ("local_only", "off") or bool(local_model)
    )
    if force_local:
        return {"order": ["local"], "picks": [{"provider": "local", "model": local_model or "local"}], "tier": c["tier"], "effort": c["effort"],
                "private": True, "private_reason": private_reason, "private_kind": private_kind, "skill": skill,
                "reason": "Private task routed to local models."}

    tier = "frontier" if god else c["tier"]
    need = _s.TIER_STRENGTH[tier]
    if bulk:
        need = 1
    providers = providers if providers is not None else _s.discover_connected_providers()
    usable = {p["id"] for p in providers if (p.get("client") or {}).get("dispatchable")}
    stats = _s._load_model_stats()
    raw_copilot = _s._copilot_raw()
    copilot_limited = False
    copilot_exhausted = False
    copilot_chat_low = False
    shed_pct = float(_s._load_json("config.json").get("shed_at_pct", 20))
    if isinstance(raw_copilot, dict):
        snaps = raw_copilot.get("quota_snapshots") or {}
        chat = snaps.get("chat") or {}
        prem = snaps.get("premium_interactions") or {}
        chat_ent = chat.get("entitlement", 0)
        chat_unl = bool(chat.get("unlimited", False))
        chat_rem = chat.get("remaining")
        chat_pct = chat.get("percent_remaining")
        if chat_pct is None and chat_ent > 0 and chat_rem is not None:
            chat_pct = (chat_rem / chat_ent) * 100.0

        if not chat_unl and (chat_rem == 0 or (chat_rem is not None and chat_rem <= 0) or (chat_pct is not None and chat_pct <= 0)):
            copilot_exhausted = True

        chat_finite = (not chat_unl) and (chat_ent > 0)
        chat_little_left = (not chat_unl) and (chat_pct is not None and chat_pct <= shed_pct)
        if chat_little_left:
            copilot_chat_low = True

        prem_ent = prem.get("entitlement", 0)
        prem_unl = prem.get("unlimited", False)
        prem_pct = prem.get("percent_remaining")
        prem_little_left = (not prem_unl) and (prem_pct is not None and prem_pct <= shed_pct)
        if chat_finite and not chat_little_left and not copilot_exhausted and ((prem_ent == 0 and not prem_unl) or prem_little_left):
            copilot_limited = True
    is_code_edit = (skill == "coding" and not _s._has_any(text, ["review", "audit"]))
    ranked = []
    for m in _s.model_catalog():
        if m["provider"] not in usable:
            continue
        model_name = (m.get("model") or "").strip()
        if m["provider"] == "antigravity" and (not model_name or model_name == "inherit"):
            model_name = _s._resolve_agy_model(model_name)
        elif not model_name:
            if m["provider"] == "local":
                model_name = _s.choose_local_model(need_tools=False) or "local"
            elif m["provider"] == "opencode":
                oc_cand = [om for om in _s._opencode_models() if om and not _s._model_is_bad(om) and not _s._is_opencode_model_exhausted(om, providers)]
                model_name = oc_cand[0] if oc_cand else ""
            elif m["provider"] == "copilot":
                cp_cand = [cm["model"] for cm in _s._copilot_models() if cm.get("model") and not _s._model_is_bad(cm["model"]) and not _s.is_copilot_cli_refused(cm["model"])]
                model_name = cp_cand[0] if cp_cand else "auto"
            else:
                model_name = m["provider"]
        if not model_name or _s._model_is_bad(model_name):
            continue
        if m["provider"] == "opencode" and _s._is_opencode_model_exhausted(model_name, providers):
            continue
        if m["provider"] == "copilot" and _s.is_copilot_cli_refused(model_name):
            continue
        if m["provider"] == "copilot" and copilot_exhausted:
            continue
        if m["provider"] == "copilot" and copilot_limited:
            usable_cp = {cm["model"] for cm in _s._copilot_models() if cm.get("model") and not _s.is_copilot_cli_refused(cm["model"])}
            if model_name not in usable_cp and model_name != "auto":
                continue
        if m["provider"] == "local" and model_name:
            fit_ok, _ = _s.local_fit(model_name)
            if not fit_ok:
                continue
        m_entry = dict(m, model=model_name)
        skill_val = m_entry.get(skill)
        strength = float(skill_val) if skill_val is not None else 1.0
        left = _s._pool_left(providers, m_entry["provider"], m_entry["model"])
        if left is not None and left <= 0:
            continue
        is_over_threshold = bool(left is not None and left <= shed_pct)
        if is_over_threshold:
            m_entry["over_threshold"] = True
        if m["provider"] == "copilot" and is_over_threshold:
            m_entry["copilot_low"] = True

        # Weigh recent landed rate for this job type (if >= 5 records; benchmarks stay as prior otherwise)
        m_recs = [r for r in stats if r.get("provider") == m_entry["provider"]
                  and (not r.get("model") or r.get("model") == m_entry["model"])
                  and _s._matches_job_type(r, tier, role)]
        if len(m_recs) >= 5:
            landed = sum(1 for r in m_recs if r.get("outcome") == "landed")
            no_change = sum(1 for r in m_recs if r.get("outcome") == "no_change")
            landed_rate = landed / len(m_recs)
            no_change_rate = no_change / len(m_recs)
            strength = round(strength * landed_rate, 2)
            m_entry["landed_rate"] = landed_rate
            m_entry["no_change_rate"] = no_change_rate
            if is_code_edit and no_change_rate >= 0.2:
                m_entry["high_no_change"] = True

        ranked.append((strength, left if left is not None else 25.0, m_entry, is_over_threshold))
    enough = [r for r in ranked if r[0] >= need and not r[3]]
    if not enough:
        enough = [r for r in ranked if not r[3]]
    if not enough:
        enough = [r for r in ranked if r[0] >= need]
    if not enough:
        enough = sorted(ranked, key=lambda r: -r[0])[:3]  # Nothing is strong enough: offer the strongest available.

    def _pref(m_info: Dict[str, Any]) -> int:
        prov = m_info.get("provider", "")
        m_name = m_info.get("model", "")
        is_free = bool(m_info.get("free") or m_name.endswith("-free") or prov == "local")
        if bulk:
            return 0 if (is_free or prov == "local") else 1
        if is_code_edit:
            if m_info.get("high_no_change"):
                return 4
            if is_free or prov == "local":
                return 3
            if prov == "copilot":
                return 2 if (copilot_chat_low or m_info.get("copilot_low")) else (0 if (copilot_limited and need <= 2) else 2)
            if prov == "antigravity":
                return 0
            if prov == "claude":
                return 1
            return 2
        else:
            if is_free or prov == "local":
                return 0
            if prov == "copilot":
                return 2 if (copilot_chat_low or m_info.get("copilot_low")) else (0 if (copilot_limited and need <= 2) else 2)
            if prov == "antigravity":
                return 1
            if prov == "claude":
                return 3
            return 2

    if god:
        # God mode: prefer the strongest model that still has quota, reaching for frontier models
        enough.sort(key=lambda r: (r[3], -r[0], bool(r[2].get("scarce")), -r[1]))
    elif need >= 4:
        # Hard work: the strongest model, and a scarce one only if nothing else is as strong. Free models last on code edits.
        enough.sort(key=lambda r: (
            r[3],
            2 if (r[2]["provider"] == "copilot" and (copilot_limited or copilot_chat_low or r[2].get("copilot_low"))) else (
                2 if is_code_edit and r[2].get("high_no_change") else (1 if is_code_edit and (r[2].get("free") or r[2]["model"].endswith("-free") or r[2]["provider"] == "local") else 0)
            ),
            -r[0],
            bool(r[2].get("scarce")),
            -r[1]
        ))
    else:
        # Everyday work: prefer provider tier according to task type, then weakest good enough, saving strong allowances.
        enough.sort(key=lambda r: (r[3], _pref(r[2]), r[0], -r[1]))

    picks = [{"provider": r[2]["provider"], "model": r[2]["model"]} for r in enough if (r[2].get("model") or "").strip() and not _s._model_is_bad(r[2].get("model") or "")]
    first = picks[0] if picks else {}
    label = first.get("model") or first.get("provider", "no agent")
    if bulk:
        reason = f"Repetitive work over about {scale:,} items, so the cheapest capable model: {label}. Use spin_batch so it can resume."
    else:
        reason = f"{tier.capitalize()} {skill} task, with skill taken from {skill_from}. {label} is " + \
                 ("the strongest available." if need >= 4 else "the cheapest good enough, saving stronger allowances.")
    return {"order": list(dict.fromkeys(p["provider"] for p in picks)), "picks": picks, "tier": tier, "effort": c["effort"],
            "private": privacy_flagged, "private_reason": private_reason, "private_kind": private_kind,
            "skill": skill, "reason": reason}



_ROLE_PATTERNS = (
    ("orchestrator", re.compile(r"orchestrat|\blead\b|coordinator|\boverseer\b|\bwatcher\b|\bshadow thread\b|\bsupervisor\b", re.I)),
    # B3c: auditor-flavored roles (hunter/sweep/bug-bounty/xss) are research — they read
    # all day and never edit; classifying them as builders got them killed by the
    # progress guard at 'N tool calls and no edits' before finishing their sweep.
    ("research", re.compile(r"plan|planner|investigat|triage|diagnos|research|survey|measure|analys|scan|market|competit|look ?up|find out|explore|web search|scrape|hunt|sweep|bug[ -]?bounty|\bxss\b", re.I)),
    ("reviewer", re.compile(r"review|audit|verif", re.I)),
)
# Tools each role must NOT have. Fewer tools = smaller prompt each call, and no accidental edits.
ROLE_DISALLOWED_TOOLS = {
    "builder": ["WebFetch", "WebSearch"],
    "reviewer": ["Edit", "Write", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch"],
    "research": ["Edit", "Write", "MultiEdit", "NotebookEdit"],
    "orchestrator": ["Edit", "Write", "MultiEdit", "NotebookEdit"],
}

def _copilot_effort_supported(model: str, effort: str) -> bool:
    """Copilot exits 1 when --reasoning-effort goes to a model without levels (Auto mode,
    gpt-4.1, haiku). Send it only when discovery lists that level for the model."""
    if not effort or effort == "auto" or not model or model == "auto":
        return False
    try:
        from models.local import effort_levels
        levels = effort_levels("copilot", model)
    except Exception:
        return False
    return bool(levels) and effort in levels


def _is_principal_class_thread(meta_or_kind: Any = None) -> bool:
    """True for principal-class threads: independent, root forks (no parent), or explicit principal_class."""
    if isinstance(meta_or_kind, dict):
        meta = meta_or_kind
        tk = str(meta.get("thread_kind") or "")
        if meta.get("principal_class") is True:
            return True
        if tk == "independent":
            return True
        if tk == "fork":
            return not (meta.get("thread_parent") or meta.get("parent") or meta.get("parent_thread_id"))
        return False
    tk = str(meta_or_kind or "")
    if tk == "independent":
        return True
    if tk == "fork":
        # No meta to prove parentage; treat as principal-class (root fork).
        return True
    return False


def role_kind(role: str, caps: List[str], prompt: str = "", thread_kind: str = "") -> str:
    """builder | reviewer | research | orchestrator, from the role text and capabilities.

    A principal-class thread is a full peer of the principal: it keeps Edit/Write whatever
    its title says, so it must never be classified as a tool-stripped role.
    """
    if _is_principal_class_thread(thread_kind):
        return "builder"
    for kind, rx in _ROLE_PATTERNS:
        if rx.search(role or ""):
            return kind
    low = (prompt or "").lower()
    if "no code edits" in low or "research task" in low:
        return "research"
    return "builder" if "files:write" in (caps or []) else "orchestrator"


def _subway_mcp_entry() -> Dict[str, Any]:
    """The user's own `subway` MCP entry from ~/.claude.json (keeps npm/pip installs working), else this checkout's server.py."""
    try:
        with open(os.path.join(os.path.expanduser("~"), ".claude.json"), encoding="utf-8") as fh:
            ent = (json.load(fh).get("mcpServers") or {}).get("subway")
        if isinstance(ent, dict) and (ent.get("command") or ent.get("url")):
            return ent
    except Exception:
        pass
    return {"command": sys.executable, "args": [os.path.abspath(_s.__file__)]}


def _worker_lean() -> bool:
    try:
        from hud_server import settings_api as _sa
        cfg = _s._load_json("config.json") or {}
        if isinstance(cfg, dict) and "claude_worker_lean" in cfg and "worker_lean" not in cfg:
            return bool(cfg["claude_worker_lean"])
        return bool(_sa.value("worker_lean", cfg))
    except Exception:
        return True


def _lean_for(meta_or_worker_id: Any = None) -> bool:
    """Return False for principal-class threads; otherwise fall back to _worker_lean()."""
    if isinstance(meta_or_worker_id, dict):
        meta = meta_or_worker_id
    elif isinstance(meta_or_worker_id, str) and meta_or_worker_id:
        try:
            meta = _s._load_worker(meta_or_worker_id) or {}
        except Exception:
            meta = {}
    else:
        meta = {}
    if _is_principal_class_thread(meta):
        return False
    return _worker_lean()


_claude_lean = _worker_lean


def _lean_drop_servers(config_paths: List[str], keep: List[str]) -> List[str]:
    """MCP server names configured in the first readable JSON file of config_paths (keys of "mcpServers", else "servers", else "mcp"), minus `keep` (case-insensitive) and minus anything starting with "subway"."""
    try:
        keep_set = {str(k).lower() for k in (keep or []) if k}
        for path in config_paths or []:
            if not path:
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            servers = None
            for key in ("mcpServers", "servers", "mcp"):
                if isinstance(data.get(key), dict):
                    servers = data[key]
                    break
            if not isinstance(servers, dict):
                return []
            return [
                str(name)
                for name in servers.keys()
                if not str(name).lower().startswith("subway") and str(name).lower() not in keep_set
            ]
        return []
    except Exception:
        return []


def _lent_mcp_file(worker_id: str, fmt: str, workdir: str = "") -> Optional[str]:
    """Private MCP config for the servers this worker was lent (spin_worker needs=...), or None."""
    if not worker_id:
        return None
    try:
        rec = _s._load_worker(worker_id) or {}
        needs = rec.get("needs") or []
        if not needs:
            return None
        from mcp import hub as mcp_hub
        return mcp_hub.write_worker_mcp_file(worker_id, needs, rec.get("project_dir") or workdir or "", fmt=fmt)
    except Exception:
        return None


def _find_codex_binary() -> Optional[str]:
    """Locate the Muse: $CODEX_BIN, then PATH, then ~/.local/bin/codex."""
    env_bin = os.environ.get("CODEX_BIN")
    if env_bin:
        return env_bin
    found = shutil.which("codex")
    if found:
        return found
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "codex")
    return cand if os.path.exists(cand) else None


find_codex_binary = _find_codex_binary
_codex_binary = _find_codex_binary


def _find_qwen_binary() -> Optional[str]:
    """Locate the Qwen Code CLI: $QWEN_BIN, then PATH, then ~/.local/bin/qwen."""
    env_bin = os.environ.get("QWEN_BIN")
    if env_bin:
        return env_bin
    found = shutil.which("qwen")
    if found:
        return found
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "qwen.exe" if os.name == "nt" else "qwen")
    return cand if os.path.exists(cand) else None


find_qwen_binary = _find_qwen_binary
_qwen_binary = _find_qwen_binary


def _find_kiro_binary() -> Optional[str]:
    """Locate the Kiro CLI: $KIRO_BIN, then kiro-cli/kiro on PATH, then ~/.local/bin."""
    env_bin = os.environ.get("KIRO_BIN")
    if env_bin:
        return env_bin
    for name in ("kiro-cli", "kiro"):
        found = shutil.which(name)
        if found:
            return found
    home = os.path.expanduser("~")
    for name in ("kiro-cli", "kiro"):
        cand = os.path.join(home, ".local", "bin", name + (".exe" if os.name == "nt" else ""))
        if os.path.exists(cand) or os.path.lexists(cand):
            return cand
    return None


find_kiro_binary = _find_kiro_binary
_kiro_binary = _find_kiro_binary


def _find_kimi_binary() -> Optional[str]:
    """Locate the Kimi Code CLI: $KIMI_BIN, then PATH, then ~/.local/bin/kimi."""
    env_bin = os.environ.get("KIMI_BIN")
    if env_bin:
        return env_bin
    found = shutil.which("kimi")
    if found:
        return found
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "kimi.exe" if os.name == "nt" else "kimi")
    return cand if os.path.exists(cand) else None


find_kimi_binary = _find_kimi_binary
_kimi_binary = _find_kimi_binary


def _find_vibe_binary() -> Optional[str]:
    """Locate the Mistral Vibe CLI: $VIBE_BIN, then PATH, then ~/.local/bin/vibe."""
    env_bin = os.environ.get("VIBE_BIN")
    if env_bin:
        return env_bin
    found = shutil.which("vibe")
    if found:
        return found
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "vibe.exe" if os.name == "nt" else "vibe")
    return cand if os.path.exists(cand) else None


find_vibe_binary = _find_vibe_binary
_vibe_binary = _find_vibe_binary


def _find_grok_binary() -> Optional[str]:
    """Locate the Grok CLI: $GROK_BIN, then PATH, then ~/.local/bin/grok."""
    env_bin = os.environ.get("GROK_BIN")
    if env_bin:
        return env_bin
    found = shutil.which("grok")
    if found:
        return found
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "grok.exe" if os.name == "nt" else "grok")
    return cand if os.path.exists(cand) else None


def _worker_command(provider: str, bin_path: str, model: str, effort: str, god: bool, caps: List[str],
                    permission_mode: str, prompt: str, max_budget_usd: Optional[float],
                    thread_id: str, worker_id: str = "", workdir: str = "",
                    isolate: bool = False, isolated: bool = False, session_id: str = "",
                    role: str = "", thread_kind: str = "",
                    feature_route: Optional[Dict[str, Any]] = None,
                    work_mode: str = "build") -> List[str]:
    """Translate a worker spec into the real flags of each agent CLI."""
    from core import mode_flags
    _wmode = (work_mode or "build").strip().lower() or "build"
    _is_plan = _wmode in ("plan", "explore")
    _flags, _prefix, _native = mode_flags.native_flags(provider, permission_mode or "ask", _wmode, god)
    if _prefix:
        prompt = _prefix + prompt
    if not _native and _wmode != "build":
        prompt = prompt + "\nPlan only: do not edit files. Write your plan to plan/worker_plan.md."
    skip_permissions = (god or permission_mode == "auto_approve" or "terminal:full" in caps) and not _is_plan
    safe = (permission_mode == "auto_safe") and not _is_plan
    text = _s._safe_prompt(prompt, provider=provider)
    _apply = (lambda c: __import__("railyard_route").apply_feature_args(c, provider, feature_route=feature_route)) if feature_route else (lambda c: c)
    def _insert_flags(c: List[str], pflag: Optional[str] = None) -> List[str]:
        if not _flags:
            return c
        out = list(c)
        ins_at = out.index(pflag) if (pflag and pflag in out) else len(out)
        i = 0
        while i < len(_flags):
            f = _flags[i]
            v = _flags[i + 1] if (f.startswith("-") and i + 1 < len(_flags) and not _flags[i + 1].startswith("-")) else None
            if v is not None:
                if f in out:
                    idx = out.index(f)
                    if idx + 1 < len(out) and not out[idx + 1].startswith("-"):
                        out[idx + 1] = v
                    else:
                        out.insert(idx + 1, v)
                else:
                    out[ins_at:ins_at] = [f, v]
                    ins_at += 2
                i += 2
            else:
                if f not in out:
                    out.insert(ins_at, f)
                    ins_at += 1
                i += 1
        return out

    if provider == "copilot":
        m = model if (model and model != "inherit") else "auto"
        wd = workdir or os.getcwd()
        cmd = [bin_path or "copilot", "--model", m, "--add-dir", wd]
        if not (_is_principal_class_thread(thread_kind) or thread_id):
            cmd.append("--sync-session=off")
        cmd.append("--no-ask-user")
        if max_budget_usd is not None:
            # Copilot AI credits are cent-denominated (1 credit = $0.01); round up so a fractional USD cap is not weakened.
            cmd.extend(["--max-ai-credits", str(max(30, math.ceil(max_budget_usd * 100)))])  # the CLI refuses fewer than 30
        if _copilot_effort_supported(m, effort):  # Auto mode and level-less models refuse the flag
            cmd.extend(["--reasoning-effort", effort])
        if permission_mode == "ask" and not _is_plan:
            cmd.append("--acp")
        else:
            # --stream on keeps -p output flowing; the session id lets the stall watchdog follow the events file.
            cmd.extend(["-p", text, "--output-format", "json", "--stream", "on"])
            if thread_id:
                cmd.extend(["--resume", thread_id])
            if session_id:
                cmd.extend(["--session-id", session_id])
        if skip_permissions:
            cmd.append("--allow-all-tools")
        elif safe:
            # OS sandbox: shell commands can only write inside the allowed folders, so python3 is safe to allow below.
            cmd.append("--sandbox")
            if "files:write" in caps:
                safe_workdir = os.path.join(_s.SUBWAY_DIR, "worktrees", worker_id) if (isolate or isolated) and worker_id else wd
                # Copilot matches write(<dir>) only as that exact path; <dir>/** covers files inside it.
                cmd.append(f"--allow-tool=write({os.path.realpath(safe_workdir)}/**)")
            if "terminal:safe" in caps:
                cmd.extend(f"--allow-tool=shell({command}:*)" for command in _s.AGY_SAFE_COMMANDS + _s.COPILOT_SANDBOXED_COMMANDS)
        if _lean_for({"thread_kind": thread_kind} if thread_kind else worker_id):
            cmd.append("--disable-builtin-mcps")
            try:
                _needs = (_s._load_worker(worker_id) or {}).get("needs") or []
            except Exception:
                _needs = []
            for _srv in _lean_drop_servers([os.path.join(os.path.expanduser("~"), ".copilot", "mcp-config.json")], _needs):
                cmd.extend(["--disable-mcp-server", _srv])
        _lent = _lent_mcp_file(worker_id, "copilot", workdir)
        if _lent:
            cmd.extend(["--additional-mcp-config", "@" + _lent])
        return _apply(_insert_flags(cmd, "-p"))

    if provider == "claude":
        cmd = [bin_path, "--model", model]
        if effort:  # Only send --effort when the model actually has levels.
            cmd.extend(["--effort", effort])
        cmd.extend(["--output-format", "stream-json", "--verbose", "--include-partial-messages"])
        _deny = ROLE_DISALLOWED_TOOLS.get(role_kind(role, caps, prompt, thread_kind), [])
        if _deny:
            cmd.extend(["--disallowedTools", ",".join(_deny)])
        if thread_id:
            cmd.extend(["--resume", thread_id])
        if "browser" in caps:
            cmd.append("--chrome")
        if max_budget_usd is not None:
            cmd.extend(["--max-budget-usd", str(max_budget_usd)])
        _is_independent = _is_principal_class_thread(thread_kind)
        if not _is_independent and worker_id:
            try:
                _is_independent = _is_principal_class_thread(_s._load_worker(worker_id) or {})
            except Exception:
                pass
        if skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        else:
            if not _is_independent:
                allowed: List[str] = []
                if "files:read" in caps:
                    allowed.extend(["Read", "Glob", "Grep"])
                if safe and "files:write" in caps:
                    allowed.extend(["Edit", "Write"])
                if safe and "terminal:safe" in caps:
                    allowed.extend(["Bash(git status*)", "Bash(git diff*)", "Bash(git log*)", "Bash(pytest*)",
                                    "Bash(npm test*)", "Bash(python3 -m pytest*)", "Bash(python3 -m unittest*)"])
                if allowed:
                    cmd.extend(["--allowedTools", ",".join(allowed)])
            # Anything outside that list is asked of the user through the permission relay.
            cmd.extend(["--permission-prompt-tool", "mcp__subway_permit__request", "--mcp-config", json.dumps(
                {"mcpServers": {"subway_permit": {"command": sys.executable,
                                                  "args": [os.path.abspath(_s.__file__), "__permit_server", worker_id]}}})])
        if _lean_for({"thread_kind": thread_kind} if thread_kind else worker_id):
            # Only Subway (+ the permit relay and lent servers added via their own --mcp-config) instead of every MCP server the user has.
            cmd.extend(["--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {"subway": _subway_mcp_entry()}}), "--disable-slash-commands"])
        _lent = _lent_mcp_file(worker_id, "claude", workdir)
        if _lent:
            cmd.extend(["--mcp-config", _lent])
        return _apply(_insert_flags(cmd + ["--output-format", "stream-json", "--verbose", "--include-partial-messages", "-p", text], "-p"))

    if provider == "pi":
        # `pi` on PATH can resolve to the DeepAI Code Electron launcher, which is a GUI and
        # rejects -p/--mode ("bad option: --mode"), so every pi worker died at exec. Prefer
        # the repo's headless wrapper, which pins PI_CODING_AGENT_DIR and runs the real CLI.
        repo_dir = os.path.dirname(os.path.abspath(_s.__file__))
        wrapper = os.path.join(repo_dir, "bin", "pi-deep")
        found = shutil.which("pi") or (shutil.which("pi.cmd") or shutil.which("pi.bat") or shutil.which("pi.exe") if os.name == "nt" else None)
        if found and "Contents/MacOS" in found:
            found = None  # app launcher, not the CLI
        if os.name != "nt" and os.path.isfile(wrapper) and os.access(wrapper, os.X_OK):
            pi_cmd = [wrapper]
        elif found:
            pi_cmd = [found]
        else:
            npx_bin = shutil.which("npx") or (shutil.which("npx.cmd") or shutil.which("npx.bat") if os.name == "nt" else None) or ("npx.cmd" if os.name == "nt" else "npx")
            pi_cmd = [npx_bin, "-y", "@earendil-works/pi-coding-agent"]
        cmd = pi_cmd + ["-p", text, "--mode", "json"]
        if thread_id:
            cmd.extend(["--session", thread_id])
        if model and model not in ("inherit", "auto", "default"):
            # An explicit model is passed exactly as asked; t_spin_worker validates it against live discovery.
            m = model
            cmd.extend(["--model", m])
        # pi --thinking accepts off|minimal|low|medium|high|xhigh|max; fixed if docs disagree (cli.md --thinking <level>).
        if effort and effort != "auto":
            cmd.extend(["--thinking", effort])
        if _lean_for({"thread_kind": thread_kind} if thread_kind else worker_id):
            cmd.extend(["--no-skills", "--no-prompt-templates"])
            try:
                _pi_dir = (_s.pi_env({}) or {}).get("PI_CODING_AGENT_DIR") or os.path.join(os.path.expanduser("~"), ".pi", "agent")
            except Exception:
                _pi_dir = os.path.join(os.path.expanduser("~"), ".pi", "agent")
            try:
                _needs = (_s._load_worker(worker_id) or {}).get("needs") or []
            except Exception:
                _needs = []
            _drop = _lean_drop_servers(
                [os.path.join(_pi_dir, "mcp.json"), os.path.join(os.path.expanduser("~"), ".pi", "agent", "mcp.json")],
                _needs,
            )
            if _drop:
                cmd.extend(["--exclude-tools", ",".join(f"mcp__{n}__*" for n in _drop)])
        return _apply(_insert_flags(cmd, "-p"))

    if provider == "apple":  # on-device model; the supervisor writes the prompt to stdin
        return [bin_path or "apple_llm"] + _flags

    if provider == "cursor":
        _grok = _find_grok_binary()
        if _grok:
            cmd = [_grok, "-p", text, "--output-format", "streaming-json", "--cwd", workdir or os.getcwd(), "--no-auto-update"]
            if model and model != "auto":
                cmd.extend(["-m", model])
            _perm = (permission_mode or "ask").strip().lower()
            if god:
                cmd.append("--always-approve")
            elif _perm == "auto_approve":
                cmd.extend(["--permission-mode", "bypassPermissions"])
            elif _perm == "auto_safe":
                cmd.extend(["--permission-mode", "acceptEdits"])
            else:  # ask
                cmd.extend(["--permission-mode", "dontAsk"])
            if thread_id:
                cmd.extend(["--resume", thread_id])
            return _apply(cmd)
        cmd = [bin_path or "cursor-agent", "-p", text, "--output-format", "stream-json", "--trust", "--approve-mcps"]
        if model and model != "auto":
            cmd.extend(["--model", model])
        if not _is_plan and ("files:write" in caps or skip_permissions):
            cmd.append("--force")
        elif _is_plan or ("files:write" not in caps and "terminal:safe" not in caps and "terminal:full" not in caps):
            cmd.extend(["--mode", "ask"])
        if thread_id:
            cmd.extend(["--resume", thread_id])
        return _apply(_insert_flags(cmd, "-p"))

    if provider == "codex":
        # `codex exec` is headless: prompt is positional, events are JSON with --json.
        # mode_flags' codex flags are deliberately not inserted here: its auto_approve
        # flag is the dangerous bypass, which a worker may only get in god mode.
        cmd = [bin_path or "codex", "exec", "--json"]
        _perm = (permission_mode or "").strip().lower()
        if god:
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        elif _is_plan:
            cmd.extend(["--sandbox", "read-only", "--ask-for-approval", "on-request"])
        elif _perm == "auto_approve" or (not _perm and skip_permissions):
            cmd.extend(["--sandbox", "danger-full-access", "--ask-for-approval", "never", "--full-auto"])
        elif _perm == "auto_safe" or safe:
            cmd.extend(["--sandbox", "workspace-write", "--ask-for-approval", "on-request"])
        else:  # ask: read-only sandbox, escalations ask first
            cmd.extend(["--sandbox", "read-only", "--ask-for-approval", "on-request"])
        if model and model not in ("auto", "inherit", "default"):
            cmd.extend(["-m", model])
        cmd.extend(["--cd", workdir or os.getcwd()])
        if thread_id:
            cmd.extend(["resume", thread_id])
        cmd.append(text)
        return _apply(cmd)

    if provider == "qwen":
        # `qwen -p` is headless: prompt follows -p, events are stream-json.
        # No --cwd flag: the supervisor launches the process in the worker's workdir.
        cmd = [bin_path or "qwen", "-p", text, "--output-format", "stream-json"]
        _perm = (permission_mode or "").strip().lower()
        if god:
            cmd.append("--yolo")
        elif _is_plan:
            cmd.extend(["--approval-mode", "plan"])
        elif _perm == "auto_approve" or (not _perm and skip_permissions):
            cmd.extend(["--approval-mode", "yolo"])
        elif _perm == "auto_safe" or safe:
            cmd.extend(["--approval-mode", "auto-edit"])
        else:  # ask
            cmd.extend(["--approval-mode", "default"])
        if model and model not in ("auto", "inherit", "default"):
            cmd.extend(["-m", model])
        if thread_id:
            cmd.extend(["--resume", thread_id])
        return _apply(cmd)

    if provider == "kiro":
        # `kiro-cli chat --no-interactive` is headless: the prompt is positional and
        # events are ACP-shaped stream-json lines.
        cmd = [bin_path or "kiro-cli", "chat", "--no-interactive", "--output-format", "stream-json"]
        _perm = (permission_mode or "").strip().lower()
        if god:
            cmd.append("--trust-all-tools")
        elif _perm == "auto_approve" or (not _perm and skip_permissions):
            cmd.append("--trust-all-tools")
        # ask / auto_safe / plan: keep tool trust off so approvals stay explicit.
        if thread_id:
            cmd.extend(["--resume-id", thread_id])
        cmd.append(text)
        return _apply(cmd)

    if provider == "kimi":
        # `kimi -p` is headless: the prompt follows -p and events are stream-json lines.
        # No --cwd flag: the supervisor launches the process in the worker's workdir.
        cmd = [bin_path or "kimi", "-p", text, "--output-format", "stream-json"]
        _perm = (permission_mode or "").strip().lower()
        if god:
            cmd.extend(["--auto", "-y"])
        elif _is_plan:
            pass  # plan: keep approvals explicit
        elif _perm == "auto_approve" or (not _perm and skip_permissions):
            cmd.append("--auto")
        elif _perm == "auto_safe" or safe:
            cmd.append("-y")
        if model and model not in ("auto", "inherit", "default"):
            cmd.extend(["-m", model])
        if thread_id:
            cmd.extend(["-S", thread_id])
        return _apply(cmd)

    if provider == "vibe":
        # `vibe -p` is headless; --output streaming prints one public entry per line.
        # No --cwd flag: the supervisor launches the process in the worker's workdir.
        cmd = [bin_path or "vibe", "-p", text, "--output", "streaming"]
        _perm = (permission_mode or "").strip().lower()
        if god:
            cmd.append("--auto-approve")
        elif _is_plan:
            pass  # plan: keep approvals explicit
        elif _perm == "auto_approve" or (not _perm and skip_permissions):
            cmd.append("--auto-approve")
        elif _perm == "auto_safe" or safe:
            cmd.append("--smart-approve")
        if model and model not in ("auto", "inherit", "default"):
            cmd.extend(["--model", model])
        if thread_id:
            cmd.extend(["--resume", thread_id])
        return _apply(cmd)

    if provider == "devin":  # its own print mode; without this branch it got the Antigravity argv and failed
        cmd = [bin_path or "devin"] + (["--resume", thread_id] if thread_id else []) + ["-p", text]
        cmd.extend(["--respect-workspace-trust", "false"])  # print mode can't answer the trust prompt
        if model and model not in ("auto", "default", "inherit"):
            with contextlib.suppress(Exception):
                from providers import lines as _pl
                model = _pl._cli_variant("devin", model, effort)
            cmd.extend(["--model", model])
        if not _is_plan:
            if skip_permissions:
                cmd.extend(["--permission-mode", "dangerous"])
            elif "files:write" in caps:
                cmd.extend(["--permission-mode", "accept-edits"])
        return _apply(cmd)  # a worker's caps set Devin's permission mode, not the chat-level flags

    if provider == "opencode":
        # `opencode acp` takes no --agent flag (only `opencode run` does): a plan worker passed it
        # and died at launch. The ACP pump says plan-only in the first prompt and selects the
        # agent's plan mode when the session advertises one.
        return [bin_path, "acp"]

    cp = next((p for p in _s.load_custom_providers() if p["id"] == provider), None)
    if cp:
        bname = cp.get("bin", "")
        exe = bin_path or shutil.which(bname) or (shutil.which(f"{bname}.cmd") or shutil.which(f"{bname}.bat") or shutil.which(f"{bname}.exe") if os.name == "nt" and bname else None) or cp.get("bin", provider)
        raw_args = list(cp.get("args") or [])
        if model and cp.get("model_args"):
            raw_args.extend(cp.get("model_args") or [])
        cmd = [exe] + _flags
        for a in raw_args:
            cmd.append(str(a).replace("{prompt}", text).replace("{model}", model or ""))
        return _apply(cmd)

    cmd = [bin_path, "--print", text, "--output-format", "stream-json", "--print-timeout", "0"]
    from providers.lines import agy_model_effort_args
    cmd.extend(agy_model_effort_args(model or "", effort or ""))
    if thread_id:
        cmd.extend(["--conversation", thread_id])
    if skip_permissions:
        cmd.append("--dangerously-skip-permissions")
        _flags = [f for i, f in enumerate(_flags) if not (f == "--mode" or (i > 0 and _flags[i - 1] == "--mode"))]
    elif safe:
        if "files:write" in caps:
            cmd.extend(["--mode", "accept-edits"])
        else:
            _flags = [f for i, f in enumerate(_flags) if not (f == "--mode" or (i > 0 and _flags[i - 1] == "--mode"))]
        if "terminal:safe" in caps:  # Anything else pauses the worker and asks the user.
            cmd.extend(["--settings", json.dumps({"permissions": {"allow": [f"command({c})" for c in _s.AGY_SAFE_COMMANDS]}})])
    return _apply(_insert_flags(cmd, "--print"))


_s._worker_command = _worker_command
for _mod in ("workers", "workers.routing", "server"):
    if _mod in sys.modules:
        setattr(sys.modules[_mod], "_worker_command", _worker_command)


def _coerce_sandbox_policy(raw: Any) -> Optional[Any]:
    """Convert a dict or SandboxPolicy into a SandboxPolicy instance."""
    if raw is None:
        return None
    import security.sandbox as sandbox

    if isinstance(raw, sandbox.SandboxPolicy):
        return raw
    if isinstance(raw, dict):
        kwargs = dict(raw)
        for tuple_field in ("writable_roots", "allow_domains", "excluded_commands", "read_roots", "local_allow_ports"):
            if tuple_field in kwargs and isinstance(kwargs[tuple_field], list):
                kwargs[tuple_field] = tuple(kwargs[tuple_field])
        return sandbox.SandboxPolicy(**kwargs)
    return raw


def _resolve_store_read_roots() -> Tuple[str, ...]:
    """Resolve read-only roots for provider session stores.

    Sources: manifest reader roots (manifest.readers.SOURCES and reader module
    SOURCE declarations via manifest.sources) plus transplant/provider_data.json
    db_sig dirs. Roots are expanded, globbed, realpathed, deduped, existing-only.
    """
    candidates: List[str] = []

    try:
        from manifest.sources import expand_store_patterns, reader_specs

        for spec in reader_specs().values():
            roots = spec.get("roots") or []
            for pat in expand_store_patterns(list(roots)):
                if any(ch in pat for ch in "*?["):
                    try:
                        candidates.extend(glob.glob(pat))
                    except OSError:
                        pass
                else:
                    candidates.append(pat)
    except Exception:
        pass

    try:
        from manifest.sources import expand_store_patterns

        pd_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "transplant", "provider_data.json")
        with open(pd_path, "r", encoding="utf-8") as fh:
            pd = json.load(fh)
        db_sig = pd.get("db_sig") if isinstance(pd, dict) else None
        if isinstance(db_sig, dict):
            for entry in db_sig.values():
                if not isinstance(entry, dict):
                    continue
                raw_dir = entry.get("dir")
                if isinstance(raw_dir, list) and raw_dir and all(isinstance(p, str) for p in raw_dir):
                    parts = list(raw_dir)
                    if parts and parts[0] in ("~", "$HOME"):
                        parts[0] = "{home}"
                    normed: List[str] = []
                    for p in parts:
                        m = re.match(r"^%([A-Za-z_][A-Za-z0-9_]*)%$", str(p))
                        normed.append("{env:" + m.group(1) + "}" if m else str(p))
                    joined = os.path.join(*normed) if normed else ""
                    if joined:
                        candidates.extend(expand_store_patterns([joined]))
                elif isinstance(raw_dir, str) and raw_dir:
                    candidates.extend(expand_store_patterns([raw_dir]))
                elif isinstance(raw_dir, list):
                    for item in raw_dir:
                        if isinstance(item, str) and item:
                            candidates.extend(expand_store_patterns([item]))
    except Exception:
        pass

    seen: set[str] = set()
    out: List[str] = []
    for p in candidates:
        if not isinstance(p, str) or not p.strip():
            continue
        expanded = os.path.expanduser(p.strip())
        try:
            rp = os.path.realpath(expanded)
        except OSError:
            continue
        if not os.path.exists(rp):
            continue
        norm = os.path.normcase(os.path.normpath(rp))
        if norm in seen:
            continue
        seen.add(norm)
        out.append(rp)
    return tuple(out)


def resolve_worker_sandbox_policy(
    workdir: str,
    *,
    from_link: bool = False,
    peer_sandbox: str = "",
    peer_relation: str = "own",
    requested: Any = None,
    provider: str = "",
    capabilities: Optional[List[str]] = None,
) -> Optional[Any]:
    """Resolve and clamp the SandboxPolicy for a worker from settings and peer/local context."""
    import security.sandbox as sandbox

    try:
        from hud_server import settings_api as _settings

        raw_exec = _settings.value("security.sandbox.exec_default")
        raw_net = _settings.value("security.sandbox.net_default")
        raw_domains = _settings.value("security.sandbox.allow_domains")
        raw_fallback = _settings.value("security.sandbox.unsandboxed_fallback")
        raw_state = _settings.value("security.sandbox.state_mode")
    except Exception:
        raw_exec = raw_net = raw_domains = raw_fallback = raw_state = None

    exec_default = str(raw_exec or "").strip() or ("os" if from_link else "off")
    net_default = str(raw_net or "").strip() or "off"
    state_mode = str(raw_state or "").strip() or "live"
    unsandboxed_fallback = bool(raw_fallback)

    if isinstance(raw_domains, str):
        allow_domains: Tuple[str, ...] = tuple(d.strip() for d in raw_domains.split(",") if d.strip())
    elif isinstance(raw_domains, (list, tuple)):
        allow_domains = tuple(str(d).strip() for d in raw_domains if str(d).strip())
    else:
        allow_domains = ()

    req_policy = _coerce_sandbox_policy(requested)

    cap_set = {str(c).strip() for c in (capabilities or []) if str(c).strip()}
    store_read = "stores:read" in cap_set
    store_roots: Tuple[str, ...] = _resolve_store_read_roots() if store_read else ()

    if not from_link and not peer_sandbox:
        if exec_default == "off" and state_mode == "live" and req_policy is None and not store_read:
            return None

    local_ports = (11434,) if str(provider or "").strip().lower() == "local" else ()
    floor_exec = (str(peer_sandbox).strip() or "os") if (from_link or peer_sandbox) else exec_default
    if store_read and sandbox.EXEC_MODE_RANKS.get(floor_exec, 0) < sandbox.EXEC_MODE_RANKS["os"]:
        floor_exec = "os"
    host_floor = sandbox.SandboxPolicy(
        exec_sandbox=floor_exec,
        net_policy=net_default,
        state_mode=state_mode,
        writable_roots=(workdir,) if workdir else (),
        allow_domains=allow_domains,
        unsandboxed_fallback=unsandboxed_fallback,
        local_allow_ports=local_ports,
        read_roots=store_roots,
    )

    # Ensure granted store roots survive clamp_policy's host-floor intersection.
    if store_roots:
        if req_policy is None:
            req_policy = sandbox.SandboxPolicy(read_roots=store_roots)
        else:
            merged = tuple(dict.fromkeys(tuple(getattr(req_policy, "read_roots", ()) or ()) + store_roots))
            try:
                req_policy = sandbox.SandboxPolicy(**{**req_policy.__dict__, "read_roots": merged})
            except Exception:
                # Fallback: rebuild with dataclasses-like field copy
                import dataclasses as _dc

                if _dc.is_dataclass(req_policy):
                    req_policy = _dc.replace(req_policy, read_roots=merged)
                else:
                    req_policy.read_roots = merged  # type: ignore[attr-defined]

    return sandbox.clamp_policy(
        host_floor,
        req_policy,
        relation=peer_relation,
        is_remote=from_link and peer_relation != "own",
    )


# Provider-specific API keys and tokens preserved when sandboxing scrubs the environment
_PROVIDER_PRESERVED_ENV_KEYS: Dict[str, Tuple[str, ...]] = {
    "pi": (
        "DEEPAI_API_KEY",
        "PI_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
    ),
    "claude": ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
    "opencode": (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "DEEPAI_API_KEY",
    ),
    "copilot": ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"),
    "codex": ("OPENAI_API_KEY",),
    "qwen": ("OPENAI_API_KEY",),
    "antigravity": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
}


def apply_sandbox_to_cmd(
    cmd: List[str],
    env: Dict[str, str],
    workdir: str,
    *,
    sandbox_policy: Any = None,
    provider: str = "",
    proxy_port: Optional[int] = None,
) -> Tuple[List[str], Dict[str, str]]:
    """Optionally wrap a worker command and environment with OS/state sandboxing."""
    if sandbox_policy is None:
        return list(cmd), dict(env)

    import security.sandbox as sandbox

    policy = _coerce_sandbox_policy(sandbox_policy)
    if getattr(policy, "exec_sandbox", None) in ("os", "vm"):
        merged_env = sandbox.scrub_env(env)
        allowed_keys = _PROVIDER_PRESERVED_ENV_KEYS.get(provider, ())
        for k in allowed_keys:
            if k in env:
                merged_env[k] = env[k]
        _gc = sandbox.worker_git_config(workdir)
        if _gc:
            merged_env["GIT_CONFIG_GLOBAL"] = _gc
    else:
        _gc = ""
        merged_env = dict(env)
    state_mode = getattr(policy, "state_mode", None)
    if provider == "copilot" and "--sandbox" in cmd and state_mode != "dry_run":
        _, env_overrides = sandbox.wrap_command(
            list(cmd), policy, workdir, proxy_port=proxy_port, git_config_path=_gc or None
        )
        if env_overrides:
            merged_env.update(env_overrides)
        return list(cmd), merged_env

    wrapped_cmd, env_overrides = sandbox.wrap_command(
        list(cmd), policy, workdir, proxy_port=proxy_port, git_config_path=_gc or None
    )
    if env_overrides:
        merged_env.update(env_overrides)
    return list(wrapped_cmd), merged_env


_apply_sandbox_to_cmd = apply_sandbox_to_cmd




def _thread_finished(worker_id: str, meta: Dict[str, Any], result: Dict[str, Any]) -> None:
    """Record a worker's finish once per run, using the freshest stored meta. Never breaks the caller."""
    try:
        finished_meta = _s._load_worker(worker_id) or meta or {}
        finished_at = _dt.datetime.now().astimezone()
        duration_s = None
        started_at = str(finished_meta.get("started_at") or "")
        if started_at:
            with contextlib.suppress(ValueError, TypeError):
                duration_s = round((finished_at - _dt.datetime.fromisoformat(started_at)).total_seconds(), 1)
        _s._thread_record(finished_meta.get("thread_root") or _s._thread_root(finished_meta), "finished", worker_id, data={
            "status": (result or {}).get("status"), "exit_code": (result or {}).get("exit_code"),
            "reason": _s.one_line(str((result or {}).get("reason") or ""), 300),
            "rerouted_to": (result or {}).get("rerouted_to"),
            "usage": dict(finished_meta.get("usage") or {}),
            "model_used": finished_meta.get("model_used"),
            "created_at": finished_meta.get("created_at"),
            "completed_at": finished_at.isoformat(), "duration_s": duration_s})
    except Exception:
        pass
    with contextlib.suppress(Exception):
        done_meta = _s._load_worker(worker_id) or (dict(meta) if isinstance(meta, dict) else {})
        if worker_id and not done_meta.get("id"):
            done_meta["id"] = worker_id
        _flush_deferred_collect(done_meta)
    # Thread digest sidecar (worker_supervision/thread_digest.py): record one
    # structured lifecycle event into the per-thread standby orchestrator.
    # Best-effort ONLY — must never break worker completion or tests.
    digested = False
    try:
        from worker_supervision import thread_digest as _thread_digest
        done_meta = _s._load_worker(worker_id) or (dict(meta) if isinstance(meta, dict) else {})
        if worker_id and not done_meta.get("id"):
            done_meta["id"] = worker_id
        entry_thread_id = _thread_digest.entry_thread_id_from(done_meta)
        if not entry_thread_id:
            with contextlib.suppress(Exception):
                entry_thread_id = _s._thread_root(done_meta) or worker_id
        result = result or {}
        st = result.get("status") or done_meta.get("status") or "completed"
        ec = result.get("exit_code")
        if ec is None:
            ec = done_meta.get("exit_code")
        role = done_meta.get("role") or "worker"
        report = result.get("report") or done_meta.get("report") or ""
        if not report:
            report = result.get("reason") or done_meta.get("reason") or ""
        usage = done_meta.get("usage") if isinstance(done_meta.get("usage"), dict) else {}
        st_norm = str(st or "").strip().lower()
        kind = "worker_failed" if (st_norm in {"failed", "failure", "error", "errored", "timeout", "timed_out",
                                               "killed", "stalled", "cancelled", "canceled", "aborted", "crashed"}
                                   or (ec is not None and ec != "" and ec != 0 and str(ec) != "0")) else "worker_done"
        payload = {
            "worker_id": worker_id,
            "role": role,
            "status": st,
            "exit_code": ec,
            "reason": _s.one_line(str(result.get("reason") or done_meta.get("reason") or ""), 300),
            "report": _s.one_line(str(report or ""), 300),
            "verdict": done_meta.get("verdict") or result.get("verdict"),
            "conversation": done_meta.get("conversation"),
            "caller_chat_id": done_meta.get("caller_chat_id"),
            "launched_by": done_meta.get("launched_by") or done_meta.get("requested_by"),
            "parent_chat_id": done_meta.get("parent_chat_id"),
            "thread_root": done_meta.get("thread_root"),
            "usage": dict(usage),
            "tokens": usage.get("total_tokens") or usage.get("total") or ((usage.get("input") or 0) + (usage.get("output") or 0)) or None,
            "cost_usd": done_meta.get("cost_usd"),
            "model_used": done_meta.get("model_used"),
        }
        with contextlib.suppress(Exception):
            _term = {"completed", "failed", "budget_stopped", "rejected", "stopped", "cancelled", "error"}
            _rem = 0
            raw_steps = done_meta.get("then") or []
            if isinstance(raw_steps, str):
                try:
                    import json as _json
                    raw_steps = _json.loads(raw_steps)
                except (ValueError, TypeError):
                    raw_steps = [raw_steps] if raw_steps.strip() else []
            chain_pending = bool(raw_steps) and not done_meta.get("chain_stopped")
            triggered = done_meta.get("triggered") or []
            if isinstance(triggered, str):
                triggered = [triggered]
            triggered_ids = {str(item) for item in triggered if item}
            for _w in _s._all_workers():
                _wid = str(_w.get("id") or "")
                _status = str(_w.get("status") or "").lower()
                if (_wid in triggered_ids or str(_w.get("triggered_by") or "") == worker_id
                        or str(_w.get("parent_id") or "") == worker_id):
                    if _status not in _term and not _w.get("archived"):
                        chain_pending = True
                if _wid == worker_id or _status in _term:
                    continue
                if _w.get("archived"):
                    continue
                if _thread_digest.entry_thread_id_from(_w) == entry_thread_id:
                    _rem += 1
            payload["active_workers_remaining"] = _rem
            payload["chain_pending"] = chain_pending
        payload = {k: v for k, v in payload.items() if v is not None}
        # Recorded (sidecar enabled + thread resolved) -> the batched digest
        # replaces the per-worker note; otherwise fall back to the old note.
        digested = bool(_thread_digest.is_enabled() and entry_thread_id
                        and _thread_digest.get_sidecar().record_event(entry_thread_id, kind, payload))
    except Exception:
        digested = False
    if digested and isinstance(meta, dict):
        meta["_digest_recorded"] = True
    with contextlib.suppress(Exception):
        done_meta = _s._load_worker(worker_id) or (dict(meta) if isinstance(meta, dict) else {})
        if worker_id and not done_meta.get("id"):
            done_meta["id"] = worker_id
        caller = (done_meta.get("caller_chat_id")
                  or done_meta.get("parent_chat_id")
                  or done_meta.get("from_chat"))
        if caller and not digested:
            notified = set(done_meta.get("completion_notified_chats") or [])
            if caller not in notified:
                st = (result or {}).get("status") or done_meta.get("status") or "completed"
                ec = (result or {}).get("exit_code")
                if ec is None:
                    ec = done_meta.get("exit_code")
                role = done_meta.get("role") or "worker"
                report = (result or {}).get("report") or done_meta.get("report") or ""
                if not report:
                    report = (result or {}).get("reason") or done_meta.get("reason") or ""
                rep_tail = _s.one_line(str(report or ""), 160)
                text = f"Worker {worker_id} ({role}) finished with status '{st}' (exit {ec}): {rep_tail}"
                send_fn = getattr(_s, "t_send_note", None)
                if not send_fn:
                    with contextlib.suppress(Exception):
                        from cli_tools.notes import t_send_note as send_fn
                if send_fn:
                    send_fn(to=caller, text=text, from_chat=worker_id)
                notified.add(caller)
                done_meta["completion_notified_chats"] = list(notified)
                with contextlib.suppress(Exception):
                    stored = _s._load_worker(worker_id) or {}
                    stored["completion_notified_chats"] = list(notified)
                    _s._save_worker(stored)


def _overshoot_warning(provider: str, model: str, effort: str, max_tokens: int) -> str:
    if provider == "antigravity" and max_tokens and max_tokens < 200000 and (str(model).endswith("-high") or effort in ("high", "max")):
        return f"Warning: {model} can think for 120K+ tokens in one step and the cap is only checked between steps, so a {max_tokens:,} cap can be passed by a single step. Use a -low or -medium model, or a cap of at least 200,000.\n"
    return ""


_AUTO_ITEM_RE = re.compile(r"(?<![\w/.-])([\w./-]+\.(?:py|js|mjs|cjs|ts|tsx)):([A-Za-z_][\w.]*|\d+(?:-\d+)?)\b")

_AUTO_FILE_RE = re.compile(r"(?<![\w/.-])[\w./-]+\.(?:py|js|mjs|cjs|ts|tsx)\b")
_AUTO_TEST_RE = re.compile(r"(?<![\w/.-])([\w./-]+\.py)::(?:[A-Za-z_]\w*::)*([A-Za-z_]\w*)")
_AUTO_LINE_RE = re.compile(r"(?<![\w/.-])([\w./-]+\.(?:py|js|mjs|cjs|ts|tsx))\b[^\n`]{0,24}?\blines?\s+~?(\d+)(?:\s*[-–]\s*(\d+))?", re.I)
_AUTO_TICK_RE = re.compile(r"`([A-Za-z_][\w.]*)(?:\(\))?`")


def _auto_code_items(prompt: str, cwd: str, max_items: int = 0, max_lines: int = 0) -> List[str]:
    """Turn code mentions in a brief into code packets, so builders don't search.

    Understands path:Symbol, path:LINE[-END], path.py::Class::test, "path.py ~line N" / "lines N-M",
    and `backticked_name` when exactly one file named in the brief defines it. Caps come from
    config auto_code_packet_max_count (6) and auto_code_packet_max_lines (400)."""
    cfg: Dict[str, Any] = {}
    with contextlib.suppress(Exception):
        cfg = _s._load_json("config.json") or {}
    max_items = max_items or int(cfg.get("auto_code_packet_max_count", 6) or 6)
    max_lines = max_lines or int(cfg.get("auto_code_packet_max_lines", 400) or 400)
    cands: List[Tuple[str, str]] = []  # (item, ambiguity group; "" means the brief named it exactly)
    for m in _AUTO_ITEM_RE.finditer(prompt):
        cands.append((f"{m.group(1)}:{m.group(2)}", ""))
    for m in _AUTO_TEST_RE.finditer(prompt):
        cands.append((f"{m.group(1)}:{m.group(2)}", ""))
    for m in _AUTO_LINE_RE.finditer(prompt):
        cands.append((f"{m.group(1)}:{m.group(2)}" + (f"-{m.group(3)}" if m.group(3) else ""), ""))
    named = list(dict.fromkeys(m.group(0) for m in _AUTO_FILE_RE.finditer(prompt)))
    for m in _AUTO_TICK_RE.finditer(prompt):
        name = m.group(1).split(".")[-1]
        if len(name) >= 3:
            cands.extend((f"{f}:{name}", name) for f in named)
    resolved: List[Tuple[str, str, int]] = []
    for item, group in cands:
        try:
            r = _s._extract_code_item(item, cwd)
        except Exception:
            r = None
        if r:
            resolved.append((item, group, int(r[2]) - int(r[1]) + 1))
    hits: Dict[str, int] = {}
    for _item, group, _span in resolved:
        if group:
            hits[group] = hits.get(group, 0) + 1
    items: List[str] = []
    total, seen = 0, set()
    for item, group, span in resolved:
        if item in seen or (group and hits.get(group) != 1):
            continue  # a backticked name defined in several named files is ambiguous: skip it
        seen.add(item)
        if total + span > max_lines:
            continue
        items.append(item)
        total += span
        if len(items) >= max_items:
            break
    return items


def _thin_brief_warning(prompt: Optional[str], capabilities: Optional[List[str]]) -> str:
    named_files = re.findall(r"[\w./-]+\.(?:py|js|ts|tsx|css|html|md)\b", prompt or "")
    return ("Warning: this brief names files but carries no code. Builders then spend their budget reading; "
            "put the exact functions and the exact edit in the prompt.\n"
            if "files:write" in (capabilities or []) and named_files and "```" not in (prompt or "")
            and "=== CODE (all you need" not in (prompt or "") else "")


_CODE_PACKET_MODES = ("off", "warn", "require", "auto")
_CODE_EXEMPT_ROLE_RE = re.compile(
    r"research|review|audit|plan|investigat|analys|verif|measure|orchestrat|\blead\b|coordinator|ping", re.I)
_CODE_BUILDER_ROLE_RE = re.compile(r"build|fix|\bland|implement", re.I)  # "Builder: Verify & Land" still builds.


def _code_packet_mode() -> str:
    """code_packets_mode from config.json: off | warn | require | auto. Missing or corrupt -> auto."""
    try:
        cfg = _s._load_json("config.json")
    except Exception:
        return "auto"
    raw = str(cfg.get("code_packets_mode") or "auto").strip().lower() if isinstance(cfg, dict) else "auto"
    return raw if raw in _CODE_PACKET_MODES else "auto"


def _code_packet_refusal(role: Optional[str], prompt: Optional[str], capabilities: Optional[List[str]],
                         mode: Optional[str] = None) -> str:
    """An Error string when the mode refuses this spin (a files:write brief that names files but carries
    no code), else "". off and warn never refuse; auto exempts research/review/audit/planner roles."""
    mode = mode or _code_packet_mode()
    if mode not in ("require", "auto"):
        return ""
    if mode == "auto" and _CODE_EXEMPT_ROLE_RE.search(role or "") and not _CODE_BUILDER_ROLE_RE.search(role or ""):
        return ""
    if not _thin_brief_warning(prompt, capabilities):
        return ""
    return ("Error: this brief names files but carries no code, and code_packets_mode is "
            f"'{mode}'. Add code=[\"path:symbol\", ...] (or paste the exact functions in a fenced block). "
            "To allow thin briefs: `subway settings set code_packets_mode warn` (or off).")


def _doctor_launch_overrides(provider: str, model: str, doctor: str):
    """Doctors never doctor their fix workers and never pick claude for them."""
    try:
        from worker_supervision import doctor as _doc
        _launcher = next((w for w in _s._all_workers() if w.get("id") == _s._self_id()), None)
        if _launcher and _doc._is_doctor_worker(_launcher):
            doctor = "off"
            _target = next((w for w in _s._all_workers() if w.get("id") == _launcher.get("doctor_for")), None) or {}
            if str(provider).lower() == "claude" and str(_target.get("provider") or "").lower() != "claude":
                provider, model = _doc.pick_doctor_model(_target)
    except Exception:
        pass
    return provider, model, doctor


def _swarm_pending_dir() -> str:
    from network import peers as _peers
    return os.path.join(_peers.swarm_dir(), "pending")


def _park_swarm(kwargs: Dict[str, Any]) -> str:
    """Mode C: keep a swarm spawn whose station is offline, to retry later."""
    d = _swarm_pending_dir()
    os.makedirs(d, exist_ok=True)
    pid = "swarm_pending_" + secrets.token_hex(3)
    with open(os.path.join(d, pid + ".json"), "w", encoding="utf-8") as fh:
        json.dump(dict(kwargs, parked_at=time.time()), fh)
    return pid


_SWARM_RETRY_AT = 0.0


def retry_swarm_pending(force: bool = False) -> List[str]:
    """One retry for each parked swarm spawn. Returns a note per spawn that left the queue."""
    global _SWARM_RETRY_AT
    if not force and time.time() - _SWARM_RETRY_AT < 60:
        return []
    _SWARM_RETRY_AT = time.time()
    d = _swarm_pending_dir()
    notes: List[str] = []
    if not os.path.isdir(d):
        return notes
    for name in sorted(os.listdir(d)):
        if not name.endswith(".json"):
            continue
        fp = os.path.join(d, name)
        try:
            with open(fp, "r", encoding="utf-8") as fh:
                kw = json.load(fh)
            kw.pop("parked_at", None)
            link_origin = kw.pop("link_origin", None)
            os.remove(fp)  # t_spin_worker parks it again under a new id if the station is still offline
        except (OSError, ValueError):
            continue
        res = t_spin_worker(**kw)
        if link_origin and not str(res).startswith("Queued as swarm_pending"):
            m = re.search(r"worker_[0-9a-f]{6,}", str(res))
            if m:
                wmeta = _s._load_worker(m.group(0))
                if wmeta:
                    wmeta["link_origin"] = link_origin
                    _s._save_worker(wmeta)
        if not str(res).startswith("Queued as swarm_pending"):
            note = f"{name[:-5]} ({kw.get('swarm_station')}): {str(res).splitlines()[0][:160]}"
            notes.append(note)
            try:
                with open(os.path.join(d, "failed.jsonl"), "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"ts": time.time(), "note": note}) + "\n")
            except OSError:
                pass
    return notes


def token_cap_for(max_tokens, mode=None, lo=None, hi=None, independent=False):
    """(cap, note) for a new worker under the worker_budget_mode setting: none | auto | range.

    Independent threads are peers of the principal: their own requested budget stands,
    never clamped to the Settings worker range.
    """
    if mode is None:
        try:
            from hud_server import settings_api as _settings
            mode = _settings.value("worker_budget_mode")
            lo = _settings.value("worker_budget_min")
            hi = _settings.value("worker_budget_max")
        except Exception:
            mode = "auto"
    mode = str(mode or "auto").strip().lower()
    asked = max(0, int(max_tokens or 0))
    if independent:
        return asked, ""
    if mode == "none":
        return 0, ("token cap removed (Settings: no cap)" if asked else "")
    if mode != "range":
        return asked, ""
    lo, hi = int(lo or 200000), int(hi or 1000000)
    if lo > hi:
        lo, hi = hi, lo
    cap = hi if not asked else min(max(asked, lo), hi)
    return cap, ("" if cap == asked else f"token cap set to {cap:,} (Settings range {lo:,}-{hi:,})")


_TOP_TIER_MARKS = ("opus", "fable")


def approval_decision(mode, isolate=False, caps=(0, 0, 0), model=""):
    """(launch_now, why) for the launch_approval_local setting: ask | auto | never."""
    mode = str(mode or "ask").strip().lower()
    if mode == "never":
        return True, "approval before launch is off"
    if mode != "auto":
        return False, ""
    names = ("token cap", "time cap", "tool-call cap")
    missing = ([] if isolate else ["not isolated"]) + [f"no {n}" for n, v in zip(names, caps) if not int(v or 0)]
    if any(m in str(model or "").lower() for m in _TOP_TIER_MARKS):
        missing.append(f"top-tier model {model}")
    if missing:
        return False, ", ".join(missing)
    return True, "auto-approved: isolated, capped, not top-tier"


def _git_branch_label(path: str) -> str:
    """Return the active git branch name for ``path``, or ``""`` on non-git dirs or errors."""
    if not path or not os.path.isdir(path):
        return ""
    try:
        res = subprocess.run(
            ["git", "-C", path, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if res.returncode != 0:
            return ""
        return (res.stdout or "").strip()
    except Exception:
        return ""


def _pattern_auto() -> bool:
    """workflow_pattern_mode: auto (every plain worker) or explicit (only pattern= or /slash)."""
    try:
        from hud_server import settings_api
        return str(settings_api.value("workflow_pattern_mode") or "auto") != "explicit"
    except Exception:
        return True


def _bad_reason(model: str) -> str:
    """Why _model_is_bad says this model is down, in one short phrase, for the swap note."""
    try:
        import models.local as _lm
        st = _lm._bad_state()
        entry = _lm._match_prepared(st["bad"], model) or _lm._match_prepared(st["cool"], model)
        if isinstance(entry, dict):
            r = str(entry.get("reason") or "").strip().replace("\n", " ")[:120]
            if r:
                return f"it was marked down: {r}"
        if model in st["oc"] or (model.split("/", 1)[1] if "/" in model else model) in st["oc"]:
            return "its free allowance is used up"
    except Exception:
        pass
    return "it is rate-limited or exhausted"


def _probe_live(provider: str, model: str) -> bool:
    """One cheap real call before trusting a 'down' mark. OpenCode CLI only; other providers return False."""
    if provider != "opencode" or not shutil.which("opencode"):
        return False
    try:
        r = subprocess.run(["opencode", "run", "-m", model if "/" in model else f"opencode/{model}", "reply ok"],
                           capture_output=True, text=True, timeout=25)
    except Exception:
        return False
    return r.returncode == 0 and "error" not in (r.stdout + r.stderr).lower()


def _healthy_sibling(provider: str, model: str) -> str:
    """Another model of the same provider that is not marked bad, or ''. Lists come from the probes already used by routing."""
    try:
        if provider == "opencode":
            pool = list(_s._opencode_models() or [])
        elif provider == "copilot":
            pool = [m.get("model") for m in (_s._copilot_models() or []) if isinstance(m, dict)]
        elif provider == "antigravity":
            pool = [m.get("model") or m.get("id") for m in (_s._antigravity_models(block=False) or []) if isinstance(m, dict)]
        elif provider == "pi":
            pool = [m.get("id") or m.get("model") for m in (_s._pi_models(block=False) or []) if isinstance(m, dict)]
        elif provider == "cursor":
            pool = [m for m in (_s._cursor_models(block=False) or []) if isinstance(m, str)]
        else:
            return ""
    except Exception:
        return ""
    ok = [m for m in pool if m and m != model and not _s._model_is_bad(m)]
    # Never swap up a price tier. Name similarity alone moved gemini-4-carbon-medium (the low tier) to
    # gemini-4-neon-medium: every gemini-4-* id shares the same prefix. Keep only siblings whose tier is
    # known and no dearer, then prefer the same family (another effort level), then the closest name.
    want = _sibling_tier(model)
    if want is None:
        # Unranked model (e.g. an OpenCode free id): only other unranked ids, never a known paid family.
        ok = [m for m in ok if _sibling_tier(m) is None]
    else:
        ok = [m for m in ok if (_sibling_tier(m) is not None and _sibling_tier(m) <= want)]
    fam = _sibling_family(model)
    return max(ok, key=lambda m: (_sibling_family(m) == fam, len(os.path.commonprefix([m, model]))), default="")


# Cheapest first. Effort suffixes (-low/-medium/-high/-xhigh) are not tiers. Unknown families -> None,
# so they are never chosen as a swap and never stand in for a known one.
_SIBLING_TIERS = (
    ("gemini-4-carbon", 1), ("gemini-4-neon", 2), ("gemini-4-hydrogen", 3), ("gemini-4-argon", 4),
    ("flash", 1), ("gpt-oss", 1), ("haiku", 2), ("sonnet", 3), ("opus", 4), ("fable", 5),
)


def _sibling_family(model: str) -> str:
    m = str(model or "").lower().split("/", 1)[-1]
    parts = m.rsplit("-", 1)
    return parts[0] if len(parts) == 2 and parts[1] in ("none", "minimal", "low", "medium", "high", "xhigh", "max") else m


def _sibling_tier(model: str):
    fam = _sibling_family(model)
    for key, rank in _SIBLING_TIERS:
        if key in fam:
            return rank
    return None


def _resolve_code_item_for_spawn(item: str, cwd: str) -> Optional[Tuple[str, int, int, str, str]]:
    """Resolve a code= item; for a bare path over the whole-file line limit, fall back to its outline."""
    if not item:
        return None
    resolved = _s._extract_code_item(item, cwd)
    if resolved:
        return resolved
    raw = str(item or "").strip()
    if not raw or "\n" in raw or "\x00" in raw:
        return None
    root = os.path.realpath(cwd)
    abs_path = os.path.realpath(os.path.join(root, raw))
    norm_root = os.path.normcase(root)
    norm_abs = os.path.normcase(abs_path)
    if not (norm_abs == norm_root or norm_abs.startswith(norm_root + os.sep)):
        return None
    if not os.path.isfile(abs_path):
        return None
    try:
        with open(abs_path, "rb") as f:
            if b"\x00" in f.read(8192):
                return None
        with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return None
    if not lines:
        return None
    from worker_supervision.code_items import outline as _file_outline
    out = _file_outline(abs_path)
    if not out:
        head = "".join(lines[:40])
        if head and not head.endswith("\n"):
            head += "\n"
        out = head + (f"[... {len(lines) - 40} more lines]\n" if len(lines) > 40 else "")
    rel_path = os.path.relpath(abs_path, root)
    header = f"# Outline of {rel_path} ({len(lines)} lines; pass path:symbol or path:START-END for full bodies)\n"
    return (rel_path, 1, len(lines), header + out, abs_path)


def _account_week_pct(provider: str, account_id: str, cfg: Optional[Dict[str, Any]] = None) -> float:
    """Weekly use of one account as a percentage of its weekly cap (0 when uncapped)."""
    scope = f"{provider}:{account_id}"
    limit = int(_s.budget_limit(cfg, scope, "week") or 0)
    if limit <= 0:
        return 0.0
    used = int(_s.budget_scope_used(scope, "week") or 0)
    return (used / limit) * 100.0


def _account_env(provider: str, account: Dict[str, Any]) -> Dict[str, str]:
    """Home/API-key environment for a registry account (never reads credentials itself)."""
    acct = account or {}
    env: Dict[str, str] = {}
    profile_id = str(acct.get("profile_id") or "").strip()
    home = str(acct.get("home_dir") or "").strip()
    shadow = ""
    if profile_id:
        try:
            from providers import profiles
            prof = profiles.get_profile(profile_id) or {}
            shadow = str(prof.get("shadow_home_dir") or "").strip()
            _binary, prof_env = profiles.resolve_profile_env(profile_id)
            env.update(prof_env or {})
            key = profiles.resolve_api_key(profile_id)
            if key:
                env.setdefault("ANTHROPIC_API_KEY", key)
                env.setdefault("OPENAI_API_KEY", key)
        except Exception:
            pass
    if shadow:
        env["HOME"] = os.path.expanduser(shadow)
    elif home:
        target = os.path.expanduser(home)
        if provider == "claude":
            env.setdefault("CLAUDE_CONFIG_DIR", target)
        elif provider == "codex":
            env.setdefault("CODEX_HOME", target)
    return env


def _spawn_account(provider: str, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """First account in configured order whose weekly use is below switch_at_pct.

    Returns {} when the provider has one account, no switch threshold is set, or every
    account is at/over the threshold. The chosen account's "env" is resolved at launch.
    """
    cfg = cfg if cfg is not None else _s._load_json("config.json")
    threshold = _s.switch_at_pct(provider, cfg)
    if threshold is None:
        return {}
    try:
        from providers import registry
        accounts = _s.ordered_accounts(provider, registry.accounts_for(provider), cfg)
    except Exception:
        return {}
    if len(accounts) <= 1:
        return {}
    default_id = str((next((a for a in accounts if a.get("default")), accounts[0])).get("id") or "")
    for acct in accounts:
        aid = str(acct.get("id") or "")
        if not aid:
            continue
        if _account_week_pct(provider, aid, cfg) < threshold:
            return {
                "id": aid,
                "name": str(acct.get("name") or aid),
                "home_dir": str(acct.get("home_dir") or ""),
                "profile_id": str(acct.get("profile_id") or ""),
                "default_id": default_id,
                "switched": aid != default_id,
            }
    return {}


def _account_spawn_env(meta: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Environment for the account recorded on a worker record, resolved at launch time."""
    account_id = str(meta.get("account") or "").strip()
    provider = str(meta.get("provider") or "").strip().lower()
    if not account_id or not provider:
        return None
    try:
        from providers import registry
        account = next((a for a in registry.accounts_for(provider)
                        if str(a.get("id") or "") == account_id), None)
    except Exception:
        account = None
    if not account:
        return None
    env = _account_env(provider, account)
    return env or None


def t_spin_worker(role: str = "", prompt: str = "", provider: str = "auto", track: str = "main",
                  project_dir: str = "", timeout_seconds: int = getattr(_s, "DEFAULT_WORKER_TIMEOUT", 3600), effort: str = "auto",
                  mode: str = "standard", model: str = "", permission_mode: str = "",
                  capabilities: Optional[List[str]] = None,
                  budget_session_pct: Optional[float] = None, budget_weekly_pct: Optional[float] = None,
                  max_budget_usd: Optional[float] = None, thread: str = "", private: bool = False,
                  max_tokens: int = 0, max_seconds: int = 0, max_tool_calls: int = 0, swarm_id: str = "", isolate: bool = False, route_reason: str = "",
                  priority: str = "normal", code: Optional[List[str]] = None,
                  attachments: Optional[List[str]] = None,
                  then: str = "", review: str = "",
                  needs: Optional[List[str]] = None,
                  skills: Optional[List[str]] = None,
                  features: Optional[List[str]] = None,
                  wait: bool = False, wait_timeout_seconds: int = 0,
                  doctor: str = "", doctor_budget: int = 0,
                  units: Optional[List[Dict[str, Any]]] = None,
                  _unit_step: bool = False, station: str = "", from_link: bool = False, swarm_station: str = "",
                  lane: str = "", kind: str = "",
                  session_id: str = "", session_sender: str = "",
                  peer_sandbox: str = "", peer_relation: str = "own",
                  sandbox_policy: Any = None, thread_kind: str = "",
                  pattern: str = "", allowed_files: Optional[List[str]] = None, fork: bool = False,
                  fresh: bool = False, steps: Optional[List[Dict[str, Any]]] = None,
                  work_mode: str = "", title: str = "",
                  files: Optional[List[str]] = None) -> str:
    """Queue a worker for user approval. Agents can request workers, but only the user can launch them.

    wait=True makes this the native subagent shape: the call returns when the worker is done,
    with the worker's own report, instead of leaving the caller to look for it later.
    """
    title_str = str(title or "").strip()
    role_str = str(role or "").strip()
    if not role_str and title_str:
        role = title_str
    elif role_str:
        role = role_str
    label_str = title_str if (title_str and role_str) else ""
    if files is not None:
        files_list = [files] if isinstance(files, str) else list(files)
        if allowed_files:
            allowed_files = list(allowed_files) + [f for f in files_list if f not in allowed_files]
        else:
            allowed_files = files_list
    _tool_steps = steps
    if session_id and session_sender:
        try:
            from hud_server import session_quota as _sq
            if not _sq.check_or_stop(session_id, session_sender):
                try:
                    from hud_server import collab_api as _ca
                    with _ca._LOCK:
                        _s_doc = _ca._load()
                        if _s_doc is not None and str(_s_doc.get("id")) == str(session_id):
                            events = _s_doc.setdefault("cap_events", [])
                            events.append({"sender": str(session_sender), "at": __import__("time").time(),
                                           "kind": "cap_stop"})
                            _s_doc["cap_events"] = events[-20:]
                            _ca._save(_s_doc)
                            _ca._fanout(_s_doc)
                except Exception:
                    pass
                return (f"Error: lending cap reached for sender '{session_sender}' in session "
                        f"'{session_id}'. No provider call was made. Both sides were notified via the session.")
        except Exception:
            return f"Error: could not verify lending cap for session '{session_id}'; refusing to dispatch."
    _heal_pid = ""
    _heal_attempt = 0
    _heal_note = ""
    if not fresh and not re.search(r"doctor|review|land", role or "", re.I):
        try:
            from workers.spin_lineage import apply_lineage, find_parent
            from workers.outcomes import _all_workers as _aw; _recent = _aw()
            _parent = find_parent(role, prompt, project_dir, _recent)
            if _parent is not None:
                _lkw, _heal_note, _refuse = apply_lineage(
                    _parent, {"prompt": prompt, "max_tokens": max_tokens}
                )
                if _refuse:
                    return _refuse
                prompt = _lkw["prompt"]
                max_tokens = _lkw["max_tokens"]
                _heal_pid = str(_lkw.get("_heal_parent") or "")
                _heal_attempt = int(_lkw.get("_heal_attempt") or 0)
        except Exception:
            pass
    max_tokens, _cap_note = token_cap_for(max_tokens, independent=_is_principal_class_thread(thread_kind))
    if str(station or "").strip().lower() == "auto":
        # Score this station with the linked ones; it keeps the work when it has the most room.
        from network import peers as _peers
        _pick = _peers.pick_best_station(provider=str(provider or ""), include_local=True)
        station = "" if _pick.get("local") or not _pick.get("peer") else str(_pick.get("station") or "")
    if station:
        from network import peers as _peers
        det = _s._detected_chat()
        return _peers.spawn_remote(station, {"role": role, "prompt": prompt, "provider": provider, "model": model,
            "effort": effort, "track": track, "max_tokens": max_tokens, "max_seconds": max_seconds,
            "max_tool_calls": max_tool_calls, "timeout_seconds": timeout_seconds, "code": code,
            "project": os.path.basename(project_dir.rstrip("/")) if project_dir else os.path.basename(os.getcwd()),
            "isolate": isolate, "capabilities": capabilities}, launched_by=(det or {}).get("id", "") if det else "")
    if swarm_station:
        # Mode C: the sender's own agents work on the receiver's checkout (pulled over the link).
        from network import peers as _peers
        proj_name = os.path.basename(project_dir.rstrip("/")) if project_dir else os.path.basename(os.getcwd())
        det = _s._detected_chat()
        dest = os.path.join(_peers.swarm_dir(), "s-" + secrets.token_hex(4))
        got = _peers.swarm_checkout(swarm_station, proj_name, dest, max_tokens,
                                    requested_by=str((det or {}).get("id", "")) if det else "")
        if got.get("error"):
            if got.get("offline"):
                pid = _park_swarm({"role": role, "prompt": prompt, "provider": provider, "track": track,
                                   "project_dir": project_dir, "effort": effort, "model": model,
                                   "max_budget_usd": max_budget_usd, "max_tokens": max_tokens,
                                   "max_seconds": max_seconds, "isolate": isolate, "code": code,
                                   "swarm_station": swarm_station})
                return (f"Queued as swarm_pending ({pid}): {swarm_station} is offline. "
                        "Subway retries it once on each worker_status or hud_status call.")
            return "Error: " + got["error"]
        project_dir = dest
        isolate = True
        claimed = [str(c.get("rel")) for c in got.get("claims") or [] if c.get("rel")]
        prompt = (f"{prompt}\n\n[SWARM] You work on a copy of {got['station']}'s checkout; your changes go back as a "
                  f"patch that its owner approves."
                  + (f" Do NOT edit these files, they are claimed on {got['station']}: {', '.join(claimed[:50])}." if claimed else ""))
    provider, model, doctor = _doctor_launch_overrides(provider, model, doctor)
    if not role or (not prompt and not units):
        return "Error: role and prompt are required."
    if project_dir and not os.path.isdir(os.path.expanduser(project_dir)):
        return f"[ERROR] project_dir does not exist: {project_dir}"
    from workers import shapes as _shapes
    if not _unit_step and str(_s._self_id() or "").startswith("worker_") and not _shapes.enabled("tree"):
        return "Error: sub-workers (tree shape) are turned off in Settings > Workers > Delegation."
    if str(then or "").strip() not in ("", "[]") and not _shapes.enabled("pipeline"):
        return "Error: then= chains (pipeline shape) are turned off in Settings > Workers > Delegation."
    original_prompt = prompt
    wf_pat: Dict[str, Any] = {"name": "feature_build", "reason": "", "tuned": False}
    _wf_applied = False
    norm_allowed_files: List[str] = []
    try:
        from workers import patterns as _w_patterns
        wf_pat = _w_patterns.route_workflow_pattern(original_prompt or "", role=role, explicit_pattern=pattern or "")
        _explicit_wf = bool((pattern or "").strip()) or bool(re.match(r"^\s*/(?:pattern:)?[a-zA-Z0-9_-]+\b", original_prompt or ""))
        # Auto mode: every plain worker gets its pattern's defaults. Thread runs, units, swarms and landers
        # (direct, non-isolated by design) keep what they were given.
        _wf_applied = _explicit_wf or (_pattern_auto() and not units and not _unit_step and not thread
                                       and not thread_kind and not swarm_id
                                       and not re.search(r"\bland", str(role or ""), re.I))
        if _wf_applied:
            if _explicit_wf and not isolate and wf_pat.get("isolate"):  # auto mode never forces isolation
                isolate = True
            if not max_tokens and wf_pat.get("max_tokens"):
                max_tokens = int(wf_pat["max_tokens"])
            if not max_tool_calls and wf_pat.get("max_tool_calls"):
                max_tool_calls = int(wf_pat["max_tool_calls"])
            # A model id that names its effort (gemini-helium-high) keeps it; the pattern only fills a gap.
            _named_sfx = str(model or "").rsplit("-", 1)[-1].lower() if "-" in str(model or "") else ""
            if effort == "auto" and wf_pat.get("effort") and _named_sfx not in _s.LADDER:
                effort = str(wf_pat["effort"])
            _auto_rev = False
            try:
                from hud_server import settings_api as _sa_rv
                _auto_rev = bool(_sa_rv.value("auto_review_isolated", _s._load_json("config.json") or {}))
            except Exception:
                pass
            if not review and wf_pat.get("review") and not units and (_explicit_wf or (_auto_rev and isolate and not str(then or "").strip(" []"))):
                review = "auto"
        if allowed_files:
            norm_allowed_files = _w_patterns.derive_allowed_files(target_files=allowed_files)
    except Exception:
        pass
    try:
        steps = _s._parse_trigger_steps(then)
        review_step = _s._review_trigger_step(review)
    except ValueError as exc:
        return f"Error: {exc}"
    if review_step:
        steps.append(review_step)
    priority = (priority or "normal").lower()
    if priority not in ("urgent", "normal", "low"):
        return f"Error: unknown priority '{priority}'. Must be 'urgent', 'normal', or 'low'."
    doctor_mode = str(doctor or "").strip().lower()
    if doctor_mode and doctor_mode not in ("off", "on", "auto"):
        return f"Error: unknown doctor mode '{doctor}'. Must be 'off', 'on', or 'auto'."
    if isinstance(doctor_budget, bool) or not isinstance(doctor_budget, (int, str)):
        return f"Error: doctor_budget must be an integer: {doctor_budget!r}"
    try:
        doctor_budget = int(doctor_budget or 0)
    except (TypeError, ValueError):
        return f"Error: doctor_budget must be an integer: {doctor_budget!r}"
    if doctor_budget < 0:
        return f"Error: doctor_budget must not be negative: {doctor_budget}"
    _s._ensure_subway_dir()

    cwd = os.path.realpath(os.path.expanduser(project_dir)) if project_dir else default_workdir()
    if not os.path.isdir(cwd):
        return f"[ERROR] project_dir does not exist: {project_dir or cwd}"
    if not project_dir and _is_root_dir(cwd):
        return ("[ERROR] No project folder: this chat app runs Subway from the filesystem root. "
                "Pass project_dir (the repo the worker should work in).")

    lane_arg = str(lane or "").strip()
    kind_arg = str(kind or "").strip()
    lane_origin_dir = cwd
    resolved_lane: Optional[Dict[str, Any]] = None
    try:
        import workers.lanes as _lanes
    except ImportError:
        _lanes = None
    if _lanes is not None:
        try:
            resolved_lane = _lanes.resolve(lane_origin_dir, lane_arg or None, thread or None)
        except Exception as exc:
            if lane_arg:
                return f"Error: {exc}"
            resolved_lane = None  # no lane asked for: lanes are optional, never block a spin
        if lane_arg and resolved_lane is None:
            try:
                _ldata = _lanes.load(lane_origin_dir) or {}
                _lnames = [str(_l.get("name")) for _l in (_ldata.get("lanes") or []) if isinstance(_l, dict) and _l.get("name")]
            except Exception:
                _lnames = []
            _avail = ", ".join(_lnames) if _lnames else "(none)"
            return f"No lane '{lane_arg}'. Lanes: {_avail}"
        if resolved_lane is not None:
            _lrole = str(resolved_lane.get("role") or "")
            _lfrozen = bool(resolved_lane.get("frozen")) if "frozen" in resolved_lane else (_lrole == "ship")
            if _lrole == "ship" and _lfrozen:
                _is_fix = kind_arg.lower() == "fix" or bool(
                    re.search(r"\b(fix|bug|regression|failing test|hotfix)\b", f"{role}\n{original_prompt}", re.IGNORECASE)
                )
                if not _is_fix:
                    _dev_name = ""
                    try:
                        _ldata = _lanes.load(lane_origin_dir) or {}
                        for _l in (_ldata.get("lanes") or []):
                            if isinstance(_l, dict) and _l.get("role") == "dev" and _l.get("name"):
                                _dev_name = str(_l["name"])
                                break
                    except Exception:
                        pass
                    _lname = str(resolved_lane.get("name") or lane_arg)
                    if _dev_name:
                        return f"Lane {_lname} is frozen for release: only fixes land there. Use lane='{_dev_name}' or kind='fix'."
                    return f"Lane {_lname} is frozen for release: only fixes land there. Use kind='fix'."
            if _lrole != "main":
                _lwt = str(resolved_lane.get("worktree") or "").strip()
                if _lwt:
                    if not os.path.isdir(_lwt):
                        return f"Error: lane '{resolved_lane.get('name')}' worktree '{_lwt}' does not exist."
                    cwd = os.path.realpath(_lwt)

    unit_meta: Optional[Dict[str, Any]] = None
    if units is not None:
        # Unit chain: this worker is unit N; later units ride as nested follow-up steps (workers/units.py).
        from workers import units as _units
        isolate = True  # Unit chains always run isolated; each unit lands by merge before the next starts.
        if steps or then or review:
            return "Error: units cannot be combined with then or review."
        clean_units, clean_err = _units.validate_units(units)
        if clean_err:
            return f"Error: {clean_err}"
        for _ui, _u in enumerate(clean_units, start=1):
            _ucode = _u.get("code") or []
            if _ucode:
                # Later units may name files an earlier unit creates: a missing file re-resolves when the unit starts.
                _ufailed = [c for c in _ucode if not _resolve_code_item_for_spawn(c, cwd) and (_ui == 1 or os.path.exists(
                    os.path.join(cwd, c.rsplit(":", 1)[0] if ":" in os.path.basename(c) else c)))]
                if _ufailed:
                    return (
                        f"Error: unit {_ui}: could not resolve code names: "
                        f"{', '.join(str(f) for f in _ufailed)}. "
                        "Use path:symbol, path:LINE, path:START-END, or an existing file path."
                    )
        unit_plan, unit_err = _units.plan(units, cwd, max_tool_calls=int(max_tool_calls or 0), context=str(prompt or ""),
                                          caps={"max_tokens": int(max_tokens or 0), "max_seconds": int(max_seconds or 0),
                                                "max_tool_calls": int(max_tool_calls or 0),
                                                "timeout_seconds": int(timeout_seconds or 0),
                                                "budget_session_pct": budget_session_pct,
                                                "budget_weekly_pct": budget_weekly_pct,
                                                "permission_mode": permission_mode})
        if unit_err:
            return f"Error: {unit_err}"
        try:
            from hud_server import settings_api as _settings_api
            _cfg = _s._load_json("config.json") or {}
            if str(_settings_api.value("units_budget", _cfg) or "pool") == "pool":
                _pool = int((_units.load_manifest(cwd) or {}).get("call_pool") or 0)
                if _pool > 0:
                    max_tool_calls = _pool
        except Exception:
            pass
        if unit_plan["done_all"]:
            return (f"[UNITS DONE] Every unit in {_units.manifest_path(cwd)} is already [x]; nothing to run.\n"
                    f"{unit_plan['summary']}")
        try:
            steps = _s._parse_trigger_steps(unit_plan["steps"])
        except ValueError as exc:
            return f"Error: {exc}"
        role, prompt, code = unit_plan["role"], unit_plan["prompt"], (unit_plan["code"] or None)
        original_prompt = prompt
        then = json.dumps(steps)
        unit_meta = unit_plan["unit"]
    if _unit_step:
        isolate = True  # Unit-chain follow-up steps always run isolated, like the first unit.

    file_hashes: Dict[str, str] = {}
    code_ranges: Dict[str, List[List[int]]] = {}
    try:
        if _s._load_json("config.json").get("worker_self_improve", "suggest") != "off" and not thread_kind:  # threads: no lessons
            _f_mentioned = re.findall(r"[\w./-]+\.(?:py|js|ts|tsx|css|html|md)\b", prompt or "")
            if code:
                _f_mentioned.extend([str(c).split(":")[0] for c in code if c])
            import workers.prompts as _w_prompts
            prompt = _w_prompts.inject_lessons_into_prompt(prompt or "", task_kind="coding", files=_f_mentioned)
    except Exception:
        pass
    try:
        from hud_server import settings_api as _sa_k3
        if _sa_k3.value("skill_suggest", _s._load_json("config.json") or {}) and not re.search(r"doctor|review|land", role or "", re.I):
            import skills as _sk
            _sugg = _sk.suggest_for(prompt or "", limit=3, project_dir=cwd)
            if _sugg:
                prompt = (prompt or "") + "\n\n[SUBWAY SKILLS] These installed skills may fit this task; load one with borrow_skill(name, line) only if it helps:\n" + "\n".join(f"- {x['name']} ({x['line']}): {x['description']}" for x in _sugg)
    except Exception:
        pass
    try:
        if _lean_for({"thread_kind": thread_kind}):
            from mcp import hub as mcp_hub
            _names = sorted({str(s.get("name") or s.get("key") or "") for s in (mcp_hub.list_servers(cwd) or []) if isinstance(s, dict)} - {"", "subway"})[:30]
            if _names:
                prompt = (prompt or "") + "\n\n[SUBWAY MCP] Other MCP servers load on demand, no setup: hub_tools(server) lists its tools, hub_call(server, tool, arguments) runs one (read-only tools are automatic; writes ask the user). Servers: " + ", ".join(_names) + ". Skills: borrow_skill(name); list_skills to search."
    except Exception:
        pass
    _steps_norm = None
    if _tool_steps:
        from workers import steps as _steps_mod
        try:
            _steps_norm = _steps_mod.normalize(_tool_steps)
        except ValueError as e:
            return f"Error: steps: {e}"
        if _steps_norm:
            prompt = (prompt or "") + "\n\n" + _steps_mod.render(_steps_norm)
    if not code:
        code = _auto_code_items(prompt or "", cwd) or None
    if code is not None:
        packet_pieces = []
        failed_names = []
        for item in code:
            resolved = _resolve_code_item_for_spawn(item, cwd) if item else None
            if not resolved:
                failed_names.append(item)
            else:
                rel_path, start_l, end_l, content, abs_path = resolved
                packet_pieces.append(f"--- {rel_path}:{start_l}-{end_l} ---\n{content.rstrip()}\n")
                if abs_path not in file_hashes:
                    file_hashes[abs_path] = _s._file_sha256(abs_path)
                code_ranges.setdefault(abs_path, []).append([int(start_l), int(end_l)])

        if failed_names:
            return (f"Error: could not resolve code names: {', '.join(str(f) for f in failed_names)}. "
                    "Use path:symbol, path:LINE, path:START-END, or an existing file path.")

        if packet_pieces:
            packet_text = "\n".join(packet_pieces).strip()
            if len(packet_text) > 60000:
                return f"Error: code packet exceeds 60000 characters ({len(packet_text)} chars)."
            prompt = f"{prompt}\n\n=== CODE (all you need: do not search) ===\n\n{packet_text}"
            try:
                import models.token_savings as _ts
                _skel = "… folded (lines " in packet_text
                _ts.record("skel" if _skel else "packet", _ts.file_chars(file_hashes.keys()), len(packet_text))
            except Exception:
                pass

    attach_warn = ""
    borrowed_skills: List[Dict[str, Any]] = []
    if skills:
        import skills as _skills_mod
        blocks: List[str] = []
        for sk in [str(x).strip() for x in skills if str(x).strip()][:4]:
            if "@" in sk:
                blk = _skills_mod.t_borrow_skill(sk)
                if blk.startswith("Error"):
                    return blk
                blocks.append(blk)
                borrowed_skills.append({"name": sk, "line": "remote", "path": "", "version": ""})
                continue
            ent = _skills_mod.find_skill(sk)
            if not ent:
                return f"Error: unknown skill {sk}. See list_skills."
            blocks.append(_skills_mod.borrow_block(ent))
            borrowed_skills.append({"name": ent.get("name"), "line": ent.get("line"),
                                    "path": ent.get("path"), "version": ent.get("version")})
        sk_text = "\n\n".join(blocks)
        if len(sk_text) > 48000:
            sk_text = sk_text[:48000] + "\n[borrowed skills truncated to 48000 chars]"
        prompt = f"{prompt}\n\n=== BORROWED SKILLS ===\n\n{sk_text}"

    features_auto = False
    if not features:
        import railyard_route
        features = railyard_route.default_features(provider, str(wf_pat.get("name") or ""), role, prompt) or None
        if features:
            features_auto = True

    feature_notes: List[str] = []
    feature_route: Optional[Dict[str, Any]] = None
    if features:
        import railyard_route
        r = railyard_route.select_route(
            features,
            provider,
            explicit_provider=provider not in ("", "auto"),
            budget=max_budget_usd,
            max_tokens=int(max_tokens or 0),
            max_seconds=int(max_seconds or 0),
            permission_mode=permission_mode,
            launcher=_s._self_id(),
            identity=role,
        )
        feature_route = r
        if provider in ("", "auto") and r["provider"] != provider:
            provider = r["provider"]
        if r["prompt_text"]:
            prompt = f"{prompt}\n\n{r['prompt_text']}"
        feature_notes = r["notes"]
        if feature_notes:
            note_str = "; ".join(feature_notes)
            route_reason = f"{route_reason}; {note_str}".strip("; ") if route_reason else note_str

    if attachments:
        from hud_server import attachments as _attach
        paths, err = _attach.validate(attachments)
        if err:
            return f"Error: {err}"
        prompt = prompt + _attach.section(paths)
        if any(_attach.is_image(p) for p in paths) and not _attach.model_has_vision(provider, model):
            attach_warn = "Warning: an image is attached but this model may not read images.\n"

    if capabilities and "desktop" in capabilities:
        needs = list(needs or [])
        if "desktop" not in needs:
            needs.append("desktop")

    auto_lent = []
    try:
        from mcp import hub as _mcp_hub_auto
        _specs = _mcp_hub_auto.discover_servers(project_dir=cwd) or {}
        _skip = {"github", "desktop", "pdf", "paper", "linear"}
        # Match the user's brief only: the appended [SUBWAY MCP] note lists every server by name.
        from workers.prompts import _strip_standing_rules_and_code as _strip_brief
        _brief_only = _strip_brief(prompt or "")
        _names = set()
        for _key, _spec in _specs.items():
            for _cand in (_key, (_spec or {}).get("name"), (_spec or {}).get("key")):
                if _cand:
                    _names.add(_cand)
        for _name in sorted(_names):
            if str(_name).lower() in _skip:
                continue
            if re.search(rf"\b{re.escape(_name)}\b", _brief_only, re.I):
                needs = list(needs or [])
                if _name not in needs:
                    needs.append(_name)
                    auto_lent.append(_name)
    except Exception:
        auto_lent = []

    hub_needs = None
    if needs is not None:
        if not isinstance(needs, list) or not all(isinstance(x, str) and x.strip() for x in needs):
            return "Error: needs must be a list of non-empty MCP hub server names/keys."
        try:
            from mcp import hub as _mcp_hub
            specs = _mcp_hub.discover_servers(project_dir=cwd)
        except Exception as e:
            return f"Error: could not validate needs: {e}"
        hub_needs = []
        for n in needs:
            n = n.strip()
            found = n in specs
            if not found:
                for spec in specs.values():
                    if spec.get("name") == n or spec.get("key") == n:
                        found = True
                        break
                    if "." in n:
                        owner, nm = n.split(".", 1)
                        if spec.get("name") == nm and owner in (spec.get("owners") or []):
                            found = True
                            break
            if not found:
                return f"Error: unknown MCP hub server in needs: '{n}'."
            if n not in hub_needs:
                hub_needs.append(n)

    lineage_parent = _s._lineage_parent()
    permission_mode, mode = _s._inherit_from_parent(lineage_parent, _s._MODE_ALIASES.get(permission_mode, permission_mode),
                                                 (mode or "standard").lower())
    _picked_perm = permission_mode  # set by the caller or inherited from a parent
    permission_mode = permission_mode or _s.get_permission_mode(_s._self_id())
    if permission_mode not in _s.PERMISSION_MODES:
        return f"Error: unknown permission_mode '{permission_mode}'. Must be one of {', '.join(_s.PERMISSION_MODES)}."
    from core import settings_layers
    work_mode = (work_mode or "").strip().lower() or settings_layers.get_setting("work_mode", _s._self_id(), default="build")
    if work_mode not in ("plan", "explore", "build"):
        return f"Error: unknown work_mode '{work_mode}'. Must be 'plan', 'explore', or 'build'."
    selected_mode = (mode or "standard").lower()
    if selected_mode not in ("standard", "god"):
        return f"Error: unknown mode '{mode}'. Must be 'standard' or 'god'."
    selected_provider = (provider or "auto").lower()
    if selected_provider == "god":
        selected_provider, selected_mode = "auto", "god"
    selected_provider = {"claude-code": "claude", "opencode2": "opencode", "agy": "antigravity", "ollama": "local", "github-copilot": "copilot"}.get(selected_provider, selected_provider)
    if not _picked_perm and (_lm := __import__("providers.approval", fromlist=["x"]).launch_mode(selected_provider)):
        permission_mode = _lm  # the mode picked in the HUD for a CLI that only takes it as a flag
    custom_map = {p["id"]: p for p in _s.load_custom_providers()}
    valid_providers = ("auto", "claude", "opencode", "antigravity", "local", "copilot", "pi", "cursor", "codex", "qwen", "kiro", "kimi", "vibe", "devin", "apple") + tuple(custom_map.keys())
    if selected_provider not in valid_providers:
        # Derive the message from the list actually accepted, so a provider can never be
        # valid but invisible (pi was, which made the error actively misleading).
        choices = [p for p in valid_providers if p != "auto"] + ["god"]
        return (f"Error: unknown provider '{provider}'. Must be 'auto', " +
                ", ".join(f"'{c}'" for c in choices[:-1]) + f", or '{choices[-1]}'.")
    cfg = _s._load_json("config.json")
    _agent_worker_id = _s.live_worker_id()
    from workers import deny as _deny
    _deny_providers, _deny_models = _deny.lists(cfg)
    if selected_provider != "auto" and selected_provider in _deny_providers:
        return f"Error: {selected_provider} is on the spin deny-list (Settings -> Workers); pick another provider/model."
    if model and any(part in model.lower() for part in _deny_models):
        return f"Error: {model} is on the spin deny-list (Settings -> Workers); pick another provider/model."
    if selected_provider != "auto" and model:
        ok, valid_model, err = _s._validate_model_for_provider(selected_provider, model)
        if not ok:
            return err
        model = valid_model
    is_god_mode = selected_mode == "god" or cfg.get("god_mode") is True
    if is_god_mode:
        selected_mode = "god"

    # Permissions come from an explicit request, never from words in a prompt.
    if capabilities is None:
        try:
            from workers import patterns as _w_patterns
            capabilities = list(_w_patterns.derive_minimal_capabilities(role=role, prompt=original_prompt or "", pattern_cfg=wf_pat))
        except Exception:
            capabilities = ["files:read", "files:write", "terminal:safe"]
        p_low = f"{role} {prompt}".lower()
        if _s._has_any(p_low, ["browser", "chrome", "scrape", "dom", "ui test", "e2e"]) and "browser" not in capabilities:
            capabilities.append("browser")
        if _s._has_any(p_low, ["mcp", "database", "sql"]) and "mcp" not in capabilities:
            capabilities.append("mcp")
    if hub_needs and "mcp" not in capabilities:
        capabilities.append("mcp")

    is_lead = "subagents" in (capabilities or []) or re.search(r"\b(?:lead|orchestrator)\b", str(role or "").lower())
    if is_lead:
        if "mcp" not in capabilities:
            capabilities.append("mcp")
        if "subagents" in capabilities and "files:write" in capabilities and not _is_principal_class_thread(thread_kind):
            # An orchestrator/lead delegates to sub-workers; strip files:write so it cannot bypass delegation
            capabilities = [c for c in capabilities if c != "files:write"]
    unknown = [c for c in capabilities if c not in _s.VALID_CAPABILITIES]
    if unknown:
        return f"Error: unknown capabilities {unknown}. Valid: {sorted(_s.VALID_CAPABILITIES)}."
    capabilities = list(capabilities)
    packet_refusal = "" if _unit_step else _code_packet_refusal(role, prompt, capabilities)
    if packet_refusal:
        return packet_refusal
    if is_god_mode and "terminal:full" not in capabilities:
        capabilities.append("terminal:full")

    if _s._load_json("config.json").get("worker_rules", True) is not False:
        reviewer = (prompt.lstrip().lower().startswith(("read-only", "read only"))
                    or re.search(r"\b(?:review|reviewer|research|researcher|read[- ]?only)\b", str(role or "").lower()))
        if reviewer:
            if _s._WORKER_READING_RULE not in prompt:
                prompt = f"{prompt.rstrip()}\n\n{_s._WORKER_READING_RULE}"
                if "mcp" in (capabilities or []):
                    prompt += " With Subway MCP, batch several reads into one run_script call."
        elif _is_principal_class_thread(thread_kind):
            pass  # principal-equal: its brief carries the principal rules, not lead/worker ones
        elif is_lead:
            orch_rules = getattr(_s, "_ORCHESTRATOR_RULES", None)
            if orch_rules and orch_rules not in prompt and not thread:  # a resumed chat already has them
                prompt = f"{prompt.rstrip()}\n\n{orch_rules}"
        elif _s._WORKER_STANDING_RULES not in prompt:
            prompt = f"{prompt.rstrip()}\n\n{_s._WORKER_STANDING_RULES}"
        if "mcp" in (capabilities or []):
            _cm_line = "Code Mode: two or more Subway calls in a row go in ONE run_script call."
            if _cm_line not in prompt:
                prompt = f"{prompt.rstrip()}\n\n{_cm_line}"
        if "mcp" in (capabilities or []) and "run_script" not in prompt:
            _cm = "safe"
            with contextlib.suppress(Exception):
                from hud_server import settings_api as _sa
                _cm = _sa.value("code_mode")
            if _cm != "off":
                prompt = f"{prompt.rstrip()}\n\nCode Mode (default): make every Subway call through run_script from the first one."
        if capabilities and "subagents" in capabilities:
            lead_rule = "Leads: never run shell wait or poll loops; wait with await_worker, or one collect_reports(wait=True) or watch_workers call; never paste large code or logs into your own context."
            if lead_rule not in prompt:
                prompt = f"{prompt.rstrip()}\n{lead_rule}"

    complexity = _s.estimate_complexity(prompt, role)
    chosen_effort = (effort or "auto").lower()
    if chosen_effort == "auto":  # an effort suffix the model offers (gemini-4-neon-low) wins over the estimate
        _sfx = str(model or "").rsplit("-", 1)[-1].lower() if "-" in str(model or "") else ""
        _lv = []
        if _sfx in _s.LADDER:
            _lv = (_s.effort_levels(provider or "", str(model or ""))
                   or _s.effort_levels(provider or "", str(model).rsplit("-", 1)[0]) or [])
        # A tier the caller named in the id (gemini-4-carbon-medium) is kept: when the levels can't be
        # looked up, the named suffix still wins over the estimate instead of being swapped for "low".
        chosen_effort = _sfx if (_sfx in _s.LADDER and (_sfx in _lv or not _lv)) else complexity["effort"]
    if chosen_effort not in _s.LADDER:
        return f"Error: unknown effort '{effort}'. Must be 'auto' or one of: {', '.join(_s.LADDER)}."
    if is_god_mode:
        chosen_effort = "god"  # resolve_effort maps this to the highest level the final model offers

    opencode_bin = _s.find_opencode_binary()
    copilot_bin = _s.find_copilot_binary()
    # Workers run the cursor-agent CLI; find_cursor_binary() finds the editor app, which ignores -p.
    from system.binary_discovery import _which_win as _ww
    cursor_bin = os.environ.get("CURSOR_AGENT_BIN") or _ww("cursor-agent") or next(
        (c for c in (os.path.join(os.path.expanduser("~"), ".local", "bin", "cursor-agent"),) if os.path.exists(c)), None)
    devin_bin = getattr(_s, "find_devin_binary", lambda: None)()
    codex_bin = _find_codex_binary()
    qwen_bin = _find_qwen_binary()
    kiro_bin = _find_kiro_binary()
    kimi_bin = _find_kimi_binary()
    vibe_bin = _find_vibe_binary()
    binaries = {
        "claude": _s.find_claude_binary(),
        "opencode": opencode_bin,
        "antigravity": _s.find_agy_binary(),
        "local": opencode_bin,
        "copilot": copilot_bin,
        "pi": getattr(_s, "find_pi_binary", lambda: None)(),
        "cursor": cursor_bin,
        "codex": codex_bin,
        "qwen": qwen_bin,
        "kiro": kiro_bin,
        "kimi": kimi_bin,
        "vibe": vibe_bin,
        "apple": os.environ.get("APPLE_LLM_BIN") or next((c for c in (os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "apple_llm", "apple_llm"),) if os.path.exists(c)), None),
        "devin": devin_bin,
    }
    for cid, cp in custom_map.items():
        binaries[cid] = shutil.which(cp.get("bin", ""))
    route = _s.route_task(prompt, role, private=private, god=is_god_mode)
    privacy_config = _s._load_json("config.json")
    privacy_mode = str(privacy_config.get("private_routing", "auto")).lower()
    if privacy_mode not in ("local_only", "auto", "off"):
        privacy_mode = "auto"
    local_model_available = bool(_s.choose_local_model(need_tools=False))
    private_reason = route.get("private_reason") or "explicit private flag"
    import security.privacy as privacy
    policy = privacy.provider_policy(
        route["private"], private_reason, privacy_mode, bool(private), selected_provider, local_model_available,
    )
    if policy["error"]:
        return policy["error"]
    if selected_provider != "auto" and not model:
        model = next((p["model"] for p in route["picks"] if p["provider"] == selected_provider and not _deny.is_denied(p["provider"], p["model"], cfg)), "")
    if selected_provider == "auto":
        candidates = [p for p in route["picks"] if binaries.get(p["provider"])]
        if _deny_providers or _deny_models:
            _allowed_candidates = [
                p for p in candidates
                if str(p.get("provider") or "").lower() not in _deny_providers
                and not any(part in str(p.get("model") or "").lower() for part in _deny_models)
            ]
            if candidates and not _allowed_candidates:
                _denied_choice = str(candidates[0].get("model") or candidates[0].get("provider") or provider)
                return f"Error: {_denied_choice} is on the spin deny-list (Settings -> Workers); pick another provider/model."
            candidates = _allowed_candidates
        if not candidates:
            return "Error: no agent available for this task. " + route["reason"]
    else:
        candidates = [{"provider": selected_provider, "model": model}]
        if not binaries.get(selected_provider):
            return f"Error: could not locate the {selected_provider} CLI. Ensure it is installed and on PATH."
    explicit_model = bool(model) and selected_provider == "auto"

    # The budget is checked against the agent that will really run, so 'auto' skips exhausted ones.
    ok, budget_msg = False, ""
    first_failure = ""
    for cand in candidates:
        ok, budget_msg = _s.check_budget_preflight(model=model if explicit_model else cand["model"], provider=cand["provider"],
                                                budget_session_pct=budget_session_pct, budget_weekly_pct=budget_weekly_pct,
                                                max_budget_usd=max_budget_usd)
        if ok:
            selected_provider = cand["provider"]
            model = model if explicit_model else cand["model"]
            break
        first_failure = first_failure or budget_msg
    if not ok:
        _s._broadcast_track_internal(f"[BUDGET GUARD HALT] Worker '{role}' ({model or provider}) blocked: {first_failure}",
                                  track=track, station_id="budget-guard")
        return first_failure
    privacy_warning = privacy.provider_policy(
        route["private"], private_reason, privacy_mode, bool(private), selected_provider, local_model_available,
    )["warning"]
    spawn_account = _spawn_account(selected_provider, cfg)

    thread_id = ""
    if thread:
        try:
            from threads import spawn as _st
            _tkey = thread.strip().lstrip("@")
            _treg = _st.registry()
            _tmatch = _tkey in _treg or any(
                (e.get("name") or "").lower() == _tkey.lower() for e in _treg.values()
            )
            if _tmatch:
                return (f"Error: '{thread}' is a Subway thread, not a chat. "
                        f"Use thread_send(thread='{thread}', text=...) to give it work, or spin_thread for a new one.")
        except Exception:
            pass
        try:
            thread_chat = _s.resolve(thread, strict=True)
        except ValueError as e:
            return f"Error: {e}"
        if thread_chat["source"] != selected_provider:
            return (f"Error: thread '{thread}' belongs to {thread_chat['source']}, "
                    f"but this worker would run on {selected_provider}.")
        thread_id = thread_chat["id"]
        if selected_provider == "antigravity" and not glob.glob(
                os.path.join(_s.HOME, ".gemini", "antigravity-cli", "conversations", f"{thread_id}*")):
            return (f"Error: thread '{thread}' is an Antigravity IDE chat, and the agy CLI can only continue its own "
                    f"conversations. Leave thread empty, and use send_note to reach that chat.")

    target_model = (model or "").strip()
    if selected_provider == "claude":
        target_model = target_model or ("opus" if (is_god_mode or chosen_effort == "max") else "haiku" if chosen_effort == "low" else "sonnet")
    elif selected_provider == "local":
        target_model = target_model or _s.choose_local_model(need_tools=True) or ""
        if not target_model:
            return "[MEMORY GUARD] No installed local model that can use tools fits in the memory that's free right now."
    elif selected_provider == "opencode":
        target_model = target_model or "default"
    elif selected_provider == "copilot":
        target_model = target_model or "auto"
    elif selected_provider == "pi":
        target_model = target_model or "auto"
    elif selected_provider == "cursor":
        target_model = target_model or "auto"  # _worker_command omits --model for auto
    elif selected_provider == "codex":
        target_model = target_model or "auto"  # _worker_command omits -m for auto
    elif selected_provider == "qwen":
        target_model = target_model or "auto"  # _worker_command omits -m for auto
    elif selected_provider == "apple":
        target_model = target_model or "on-device"
    elif selected_provider in custom_map:
        target_model = target_model or ""
    else:
        target_model = target_model or "inherit"

    if target_model and target_model not in ("inherit", "auto", "default"):
        ok, valid_model, err = _s._validate_model_for_provider(selected_provider, target_model)
        if not ok:
            return err
        target_model = valid_model
    requested_model = target_model
    health_note = ""
    explicit = bool(target_model) and target_model not in ("inherit", "auto", "default")
    if explicit and _s._model_is_bad(target_model) and _probe_live(selected_provider, target_model):
        health_note = f"[MODEL CHECKED] {target_model} was marked down but answered a live probe; keeping it."
        explicit = False  # stale mark: keep the asked-for model
        with contextlib.suppress(Exception):
            import models.local as _lm_probe
            _lm_probe._clear_model_bad(target_model)
    if explicit and _s._model_is_bad(target_model):
        why = _bad_reason(target_model)
        alt = _healthy_sibling(selected_provider, target_model)
        if alt:
            health_note = f"[MODEL SWAPPED] asked {requested_model}, running {alt}: {requested_model} is {why}."
            target_model = alt
        else:
            return (f"Error: {target_model} is down right now ({why}) and {selected_provider} has no healthy "
                    f"alternative. Pick another provider or model, or wait for its reset.")

    # Effort levels differ per model: map the requested level onto what this model offers.
    effort_note = ""
    try:
        if str(selected_provider).lower() in ("local", "ollama"):
            # OpenCode refuses any effort for local models ("effort not found"), so send none.
            effort_res = {"effort": "", "model": target_model,
                          "note": f"effort {chosen_effort} not sent: local models have no effort levels" if chosen_effort not in ("", "auto", "none") else ""}
        else:
            effort_model = target_model
            if selected_provider == "opencode" and (not effort_model or effort_model == "default"):
                try:
                    from providers import defaults as _provider_defaults
                    resolved_default = _provider_defaults.resolve_opencode_default_model(
                        subway_dir=getattr(_s, "SUBWAY_DIR", None))
                    if resolved_default:
                        effort_model = resolved_default
                except Exception:
                    pass
            effort_res = _s.resolve_effort(selected_provider, effort_model, "god" if is_god_mode else chosen_effort)
        chosen_effort = str(effort_res.get("effort") or "")
        effort_note = str(effort_res.get("note") or "")
        if effort_res.get("model"):
            # For opencode default resolution we pass effort_model for variant lookup only;
            # keep "default"/original target_model when effort_model was only a lookup alias.
            resolved_model = str(effort_res["model"])
            if not (selected_provider == "opencode" and target_model in ("", "default") and effort_model != target_model):
                target_model = resolved_model
    except Exception:
        if is_god_mode:
            chosen_effort = "max" if "max" in getattr(_s, "LADDER", ()) else chosen_effort

    worker_id = f"worker_{uuid.uuid4().hex[:6]}"
    copilot_session_id = str(uuid.uuid4()) if selected_provider == "copilot" else ""
    fork_method, fork_parent = "", ""
    if fork and thread_id:
        import forks as _forks
        fork_parent = thread_id
        fork_method = "native" if selected_provider in _forks.NATIVE_FORK else "primer"
        if fork_method == "primer":
            prompt = _forks.primer_text(thread_id, prompt)
            thread_id = ""  # a fresh session that starts from the parent's decisions

    cmd = _s._worker_command("opencode" if selected_provider == "local" else selected_provider, binaries[selected_provider] or "",
                          f"ollama/{target_model}" if selected_provider == "local" else target_model, chosen_effort,
                          is_god_mode, capabilities, permission_mode, prompt, max_budget_usd, thread_id, worker_id,
                          workdir=cwd, isolate=bool(isolate), session_id=copilot_session_id, role=role,
                          thread_kind=thread_kind, feature_route=feature_route, work_mode=work_mode)
    if fork_method == "native":
        cmd, _ = _forks.apply_fork(selected_provider, cmd, fork_parent)
    elif selected_provider == "pi" and thread_id and "--session" not in cmd:
        cmd = cmd + ["--session", thread_id]  # pi workers resume their thread
    preflight_lines: List[str] = []
    try:
        import preflight as _preflight
        preflight_lines = _preflight.run(prompt, cwd, selected_provider, target_model)
    except Exception:
        preflight_lines = []
    if privacy_warning:
        preflight_lines.insert(0, privacy_warning)
    from workers import shapes as _shapes_mod
    _shape_val = _shapes_mod.shape_for({"topology": "", "units": units, "then": then, "swarm_id": swarm_id, "thread_kind": thread_kind})
    meta = {
        "id": worker_id,
        "role": role,
        **({"title": title_str} if title_str else {}),
        **({"label": label_str} if label_str else {}),
        "provider": selected_provider,
        **({"account": spawn_account["id"], "account_name": spawn_account["name"],
            **({"account_home": spawn_account["home_dir"]} if spawn_account.get("home_dir") else {})}
           if spawn_account else {}),
        **({"copilot_session_id": copilot_session_id} if copilot_session_id else {}),
        "model": target_model,
        "requested_model": requested_model,
        "preflight": preflight_lines,
        "effort": chosen_effort,
        "effort_note": effort_note,
        "mode": "god" if is_god_mode else "standard",
        "permission_mode": permission_mode,
        "work_mode": work_mode,
        "capabilities": capabilities,
        "needs": list(hub_needs) if hub_needs is not None else None,
        "borrowed_skills": borrowed_skills or None,
        "feature_notes": feature_notes or None,
        **({"features": list(features), "feature_route": feature_route, "feature_native": bool(feature_route.get("feature_native", True)), **({"features_auto": True} if features_auto else {})} if feature_route else {}),
        "role_kind": role_kind(role, capabilities or [], prompt, thread_kind),
        "workflow_pattern": wf_pat.get("name", "feature_build"),
        "pattern_reason": wf_pat.get("reason", ""),
        "pattern_tuned": bool(wf_pat.get("tuned")),
        **({"allowed_files": norm_allowed_files} if norm_allowed_files else {}),
        "disallowed_tools": ROLE_DISALLOWED_TOOLS.get(role_kind(role, capabilities or [], prompt, thread_kind), []),
        **({"thread_kind": thread_kind, "spawned_thread": True} if thread_kind else {}),
        **({"fork_of": fork_parent, "fork_method": fork_method} if fork_method else {}),
        **({"shape": _shape_val} if _shape_val else {}),
        "skip_permissions": any(f in cmd for f in ("--dangerously-skip-permissions", "--auto", "--allow-all-tools")),
        "budget": {
            "session_pct": budget_session_pct,
            "weekly_pct": budget_weekly_pct,
            "max_usd": max_budget_usd,
            "max_tokens": int(max_tokens or 0),
            "max_seconds": int(max_seconds or 0),
            "max_tool_calls": int(max_tool_calls or 0),
            "preflight": budget_msg,
        },
        "track": track,
        "project_dir": cwd,
        "thread": thread_id,
        "lane": str(resolved_lane.get("name") or "") if resolved_lane else "",
        **({"lane_role": str(resolved_lane.get("role") or ""),
            "lane_worktree": str(resolved_lane.get("worktree") or ""),
            "lane_branch": str(resolved_lane.get("branch") or ""),
            "lane_project_dir": lane_origin_dir} if resolved_lane else {}),
        "launched_by": _s._self_id(),
        "swarm_id": swarm_id,
        "isolate": bool(isolate),
        "priority": priority,
        "private": bool(route.get("private")),
        "requested_by": _s._self_id() or os.environ.get("USER") or "user",
        "paid_by": selected_provider,
        "spin_args": {
            "role": role,
            **({"title": title_str} if title_str else {}),
            "prompt": original_prompt,
            "provider": selected_provider,
            "track": track,
            "project_dir": cwd,
            "timeout_seconds": int(timeout_seconds or 0),
            "effort": effort,
            "mode": "god" if is_god_mode else "standard",
            "model": target_model,
            "permission_mode": permission_mode,
            "work_mode": work_mode,
            "capabilities": list(capabilities),
            "budget_session_pct": budget_session_pct,
            "budget_weekly_pct": budget_weekly_pct,
            "max_budget_usd": max_budget_usd,
            "thread": thread,
            "private": bool(route.get("private")),
            "max_tokens": int(max_tokens or 0),
            "max_seconds": int(max_seconds or 0),
            "max_tool_calls": int(max_tool_calls or 0),
            "swarm_id": swarm_id,
            "isolate": bool(isolate),
            "route_reason": route_reason,
            "priority": priority,
            "code": list(code) if code is not None else None,
            "attachments": list(attachments) if attachments is not None else None,
            "then": then,
            "review": review,
            "needs": list(hub_needs) if hub_needs is not None else None,
            "skills": list(skills) if skills is not None else None,
            "doctor": doctor_mode,
            "doctor_budget": doctor_budget,
            "lane": lane_arg or (str(resolved_lane.get("name") or "") if resolved_lane else ""),
            "kind": kind_arg,
            "pattern": pattern,
            "allowed_files": list(norm_allowed_files) if norm_allowed_files else None,
        },
        "code_hashes": file_hashes,
        "code_ranges": code_ranges,
        "route": route_reason or (route["reason"] if provider in ("auto", "god") else f"You chose {selected_provider}."),
        "then": steps,
        "review": review,
        "usage": {"input": 0, "output": 0, "cache_read": 0},
        # Failure doctor (roadmap 51): a per-call override of the doctor setting.
        "doctor": doctor_mode,
        "doctor_budget": doctor_budget,
        "status": "pending_approval",
        "cmd": cmd,
        "timeout_seconds": int(timeout_seconds or 0),
        "pid": None,
        "exit_code": None,
        "created_at": _dt.datetime.now().astimezone().isoformat(),
        "completed_at": None,
        "prompt": prompt,
        "workflow_pattern": {"name": str(wf_pat.get("name") or ""), "reason": str(wf_pat.get("reason") or ""),
                             "applied": bool(_wf_applied)},
        "log_file": _s._log_file(worker_id),
        "report": "Awaiting user approval before launching.",
        "secret": secrets.token_hex(16),
    }
    if selected_provider == "copilot":
        meta["input_excludes_cache"] = True
    if lineage_parent:
        # The user approved the parent, so its sub-workers start without a second approval.
        meta["parent_id"] = lineage_parent["id"]
        meta["approved_by"] = f"lineage:{lineage_parent['id']}"
    if unit_meta:
        meta["unit"] = unit_meta
    resolved_sandbox_policy = resolve_worker_sandbox_policy(
        cwd,
        from_link=from_link,
        peer_sandbox=peer_sandbox,
        peer_relation=peer_relation,
        requested=sandbox_policy,
        provider=provider,
        capabilities=capabilities,
    )
    if resolved_sandbox_policy is not None:
        import dataclasses

        meta["sandbox_policy"] = (
            dataclasses.asdict(resolved_sandbox_policy)
            if dataclasses.is_dataclass(resolved_sandbox_policy)
            else resolved_sandbox_policy
        )
    thread_override = _s._THREAD_PARENT.get()
    thread_extra: Dict[str, Any] = {}
    thread_kind: str = "spawned"
    thread_from: str = "hud"
    if thread_override:
        thread_parent = _s._load_worker(thread_override[0]) or {"id": thread_override[0]}
        meta["thread_root"] = _s._thread_root(thread_parent)
        thread_kind, thread_from = str(thread_override[1]), str(thread_override[0])
        thread_extra = dict(thread_override[2] or {})
    elif lineage_parent:
        meta["thread_root"] = _s._thread_root(lineage_parent)
        thread_kind, thread_from = "spawned", str(lineage_parent["id"])
    else:
        launched_by_str = str(meta.get("launched_by") or "")
        meta["thread_root"] = _s._thread_root_for_caller(launched_by_str) or meta["id"]
        thread_kind, thread_from = "spawned", launched_by_str or "hud"
    if _steps_norm:
        meta["steps_total"] = len(_steps_norm)
    _s._save_worker(meta)
    if spawn_account.get("switched"):
        import sse_stream
        with contextlib.suppress(Exception):
            sse_stream.publish("worker_account", {
                "id": worker_id,
                "provider": selected_provider,
                "account": spawn_account["id"],
                "account_name": spawn_account["name"],
                "default": spawn_account["default_id"],
            })
    if _steps_norm:
        _steps_mod.save(worker_id, _steps_norm)
    if _heal_pid:
        try:
            with _s._state_lock("workers"):
                _cur_w = _s._load_worker(worker_id) or meta
                _cur_w["heal_parent"] = _heal_pid
                _cur_w["heal_attempt"] = _heal_attempt
                _s._save_worker(_cur_w)
                _p_w = _s._load_worker(_heal_pid)
                if _p_w is not None:
                    _p_w["superseded_by"] = worker_id
                    _s._save_worker(_p_w)
        except Exception:
            pass
    with contextlib.suppress(Exception):  # A thread's worker reports to the thread's inbox, not to a run id.
        _lb = str(meta.get("launched_by") or "")
        _ptid = str((_s._load_worker(_lb) or {}).get("thread_id") or "") if _lb.startswith("worker_") else ""
        if _ptid and not meta.get("thread_id"):
            meta["parent_thread_id"] = _ptid
            _s._save_worker(meta)
    with contextlib.suppress(Exception):  # Task board: every worker shows as a Doing task under its thread.
        from threads import tasks as thread_tasks
        _root = str(meta.get("thread_root") or "")
        _tname = str((_s._load_worker(_root) or {}).get("role") or _root) if _root.startswith("worker_") else _root
        thread_tasks.link_worker(worker_id=meta["id"], role=role, thread=_tname, track=track)
    _s._record_activity_spun(meta)
    _s._thread_record(str(meta.get("thread_root") or meta["id"]), thread_kind, thread_from, worker_id, {
        "settings": _s._settings_snapshot(meta), "prompt_head": prompt[:200],
        "approved_by": meta.get("approved_by", ""), **thread_extra})
    if lineage_parent:
        launched = _s._launch_worker(worker_id)
        _s._broadcast_track_internal(f"{lineage_parent['id']} started sub-worker `{worker_id}` ({role}, "
                                  f"{selected_provider.upper()}, {_s.PERMISSION_MODES[permission_mode]}).",
                                  track=track, station_id="guard")
        return _await_block(
            (f"{attach_warn}{launched}\n- Sub-worker of `{lineage_parent['id']}`: approved with its parent, "
             f"permissions: {_s.PERMISSION_MODES[permission_mode]} (never broader than the parent's)."),
            worker_id, wait, wait_timeout_seconds)

    god_warning = ("[WARNING: GOD MODE] This worker runs with permission prompts off and maximum effort.\n"
                   if is_god_mode else "")
    _s._broadcast_track_internal(
        f"[PENDING APPROVAL] Worker `{worker_id}` queued ({role}, {selected_provider.upper()} "
        f"model:{target_model} effort:{chosen_effort}). User authorization required.",
        track=track, station_id="guard")
    import sse_stream
    with contextlib.suppress(Exception):
        sse_stream.publish("worker", {"id": worker_id, "status": "pending_approval", "role": role, "provider": selected_provider})
    _s.notify_if_still_waiting(f"worker_waiting|{worker_id}", f"Worker {worker_id} waiting on your approval ({role})",
                            lambda: (_s._load_worker(worker_id) or {}).get("status") == "pending_approval", delay=0.0)
    budget_line = "" if (budget_session_pct or budget_weekly_pct or max_budget_usd or max_tokens) else (
        "No budget set for this worker. Ask your user whether they want one before it starts.\n")
    thin_brief = _thin_brief_warning(prompt, capabilities) if _code_packet_mode() != "off" else ""
    overshoot = _overshoot_warning(selected_provider, target_model, chosen_effort, int(max_tokens or 0))
    repo_name = os.path.basename(cwd.rstrip("/\\")) or cwd
    branch_label = _git_branch_label(cwd)
    repo_label = f"{repo_name} ({branch_label})" if branch_label else repo_name
    lent_line = f"Lent hub servers from the brief: {', '.join(auto_lent)}\n" if auto_lent else ""
    queued = (f"{attach_warn}{god_warning}{overshoot}{thin_brief}{lent_line}[APPROVAL REQUIRED] Worker `{worker_id}` is queued in PENDING APPROVAL state.\n"
            f"- Role: **{role}**\n"
            f"- Repo: {repo_label}\n"
            f"- Target Provider: **{selected_provider.upper()}**\n"
            f"- Why this agent: {meta['route']}\n"
            f"- Model: **{target_model}** | Effort: **{chosen_effort or 'none'}** | Mode: **{meta['mode']}**\n"
            + (f"- {effort_note}\n" if effort_note else "")
            + (f"- {health_note}\n" if health_note else "")
            + f"- Capabilities: `[{', '.join(capabilities)}]`\n"
            f"- Permissions: {'NOT ASKED (prompts off)' if meta['skip_permissions'] else _s.PERMISSION_MODES[permission_mode]}\n"
            f"- Budget: {budget_msg}\n\n"
            f"{budget_line}"
            f"Only your user can launch this worker. They can approve it in the Live HUD, run "
            f"`subway approve {worker_id}`, or give you the approval code shown in those places "
            f"for approve_worker(worker_id='{worker_id}', approval_code=...).")
    if _heal_note:
        queued += f"\n{_heal_note}"
    if _is_principal_class_thread(meta) and permission_mode != "ask" and not from_link:
        _s._thread_record(_s._thread_root(_s._load_worker(worker_id) or {"id": worker_id}), "approved", worker_id,
                          data={"by": "principal-class thread (native chat approval)"})
        launched = _s._launch_worker(worker_id)
        text = f"[LAUNCHED] Worker `{worker_id}` ({role}, {selected_provider.upper()} {target_model}) launched at once: native chat approval.\n- Repo: {repo_label}\n{launched}"
        return _await_block(text, worker_id, wait, wait_timeout_seconds)
    if not from_link and meta.get("mode") != "god":
        try:
            from hud_server import settings_api as _settings
            approval_mode = str(_settings.value("launch_approval_local") or "ask")
        except Exception:
            approval_mode = "ask"
        # Unit chains always run isolated, so the first unit (and any _unit_step follow-up)
        # is treated as isolated for auto-launch even if the caller did not pass isolate=True.
        _unit_isolated = bool(isolate or units is not None or unit_meta is not None or _unit_step)
        auto_local, approval_why = approval_decision(approval_mode, isolate=_unit_isolated, caps=(max_tokens, max_seconds, max_tool_calls),
                                                     model=target_model)
        if not auto_local and approval_why:
            queued += f"\n\nAuto approval asked anyway: {approval_why}."
        if auto_local:
            _s._thread_record(_s._thread_root(_s._load_worker(worker_id) or {"id": worker_id}), "approved", worker_id,
                              data={"by": f"setting: {approval_why}"})
            launched = _s._launch_worker(worker_id)
            text = (f"[LAUNCHED] Worker `{worker_id}` ({role}, {selected_provider.upper()} {target_model}) launched at once: "
                    f"{approval_why} (Settings → Workers).\n- Repo: {repo_label}\n{launched}")
            if preflight_lines:
                text += "\n\n- Preflight:\n" + "\n".join(f"  - {line}" for line in preflight_lines)
            return _await_block(text, worker_id, wait, wait_timeout_seconds)
    if preflight_lines:
        queued += "\n\n- Preflight:\n" + "\n".join(f"  - {line}" for line in preflight_lines)
    return _await_block(queued, worker_id, wait, wait_timeout_seconds)


def _await_block(text: str, worker_id: str, wait: bool, wait_timeout_seconds: int) -> str:
    """Hold the call until the worker finishes, then hand back its own report.

    This is what makes a spawn behave like a native subagent call: one request, one result.
    It stays opt-in, because a client that cannot hold a call open must keep the old
    fire-and-forget behaviour.
    """
    if not wait:
        return text
    timeout = int(wait_timeout_seconds or 0) or int(getattr(_s, "DEFAULT_WORKER_TIMEOUT", 3600))
    meta = _s.wait_for_worker(worker_id, timeout_seconds=timeout)
    status = str(meta.get("status") or "unknown")
    report = str(meta.get("report") or "").strip()
    lines = [text, "", "---", f"[WAITED {timeout}s] Status: {status}"]
    if meta.get("exit_code") is not None:
        lines.append(f"Exit code: {meta['exit_code']}")
    if meta.get("reason"):
        lines.append(f"Reason: {meta['reason']}")
    if meta.get("wait_timed_out"):
        if status == "pending_approval":
            lines.append("Still waiting on your user's approval. Nothing has run yet; call await_worker to keep waiting.")
        else:
            lines.append("Still running. Call await_worker to keep waiting, or worker_status to look in.")
    lines.append("")
    lines.append(report if report else "No final report: the worker did not write one.")
    return "\n".join(lines)


def capacity() -> Dict[str, Any]:
    """How many workers this machine should run at once. Override with max_workers in config.json."""
    cfg = _s._load_json("config.json")
    mem = _s.memory_snapshot()
    avail = mem["available"]
    cpus = os.cpu_count() or 1
    limit = max(1, min(int(avail / (500 * 1024 * 1024)), cpus * 2))
    custom = cfg.get("max_workers")
    custom_int: Optional[int] = int(custom) if isinstance(custom, (int, float, str)) and str(custom).isdigit() and int(custom) > 0 else None
    machine = custom_int if custom_int is not None else limit
    chats = {w.get("launched_by") for w in _s._all_workers() if w.get("status") in ("running", "launching", "stopping")}
    worker_limits = cfg.get("worker_limits", True) is not False
    loc_cap = _s.local_capacity() if hasattr(_s, "local_capacity") else {}
    res = {
        "machine": machine,
        "auto_limit": limit,
        "custom_limit": custom_int,
        "chat": max(1, machine // max(1, len(chats))),
        "chats": len(chats),
        "available": avail,
        "free_ram_gb": round(avail / _s.GB, 2),
        "worker_limits": worker_limits,
        "max_workers": custom_int,
        "local": loc_cap,
        "local_memory_guard": loc_cap.get("local_memory_guard", True),
        "local_concurrency_limits": loc_cap.get("local_concurrency_limits", True),
        "max_local_workers": loc_cap.get("max_local_workers"),
        "auto_local_workers": loc_cap.get("auto_local_workers", 1),
        "effective_local_workers": loc_cap.get("effective_local_workers", 1),
        "hub": hub_capacity(),
    }
    if not worker_limits:
        res["limits_off"] = True
    return res


HUB_LOCAL_RAM = 400 * 1024 * 1024  # one per-worker MCP server copy (a browser, a node server)
HUB_REMOTE_AUTO = 16


def _pos_int(v: Any) -> Optional[int]:
    try:
        n = int(v)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def hub_capacity() -> Dict[str, Any]:
    """How many workers may hold lent MCP servers at once: heavy local copies are RAM-bound, remote ones are cheap."""
    cfg = _s._load_json("config.json")
    try:
        avail = _s.memory_snapshot()["available"]
    except Exception:
        avail = 4 * 1024 ** 3
    auto_local = max(1, min(int(avail / HUB_LOCAL_RAM), (os.cpu_count() or 1) * 2))
    max_local = _pos_int(cfg.get("hub_max_local"))
    max_remote = _pos_int(cfg.get("hub_max_remote"))
    return {
        "hub_concurrency_limits": cfg.get("hub_concurrency_limits", True) is not False,
        "hub_max_local": max_local,
        "hub_max_remote": max_remote,
        "auto_hub_local": auto_local,
        "auto_hub_remote": HUB_REMOTE_AUTO,
        "effective_hub_local": max_local or auto_local,
        "effective_hub_remote": max_remote or HUB_REMOTE_AUTO,
        "hub_local_ram_mb": HUB_LOCAL_RAM // (1024 * 1024),
    }


def _hub_capacity_block(meta: Dict[str, Any]) -> str:
    """Queue a worker whose lent MCP servers would exceed the hub concurrency limits."""
    needs = meta.get("needs") or []
    if not needs:
        return ""
    hc = hub_capacity()
    if not hc["hub_concurrency_limits"]:
        return ""
    try:
        from mcp import hub as mcp_hub
        found = mcp_hub.discover_servers(meta.get("project_dir") or "")
        mine = mcp_hub.need_kinds(needs, _found=found)
        if not mine:
            return ""
        counts = {"local": 0, "remote": 0}
        for w in _s._all_workers():
            if w.get("id") == meta.get("id") or w.get("status") not in ("running", "launching", "stopping"):
                continue
            for k in mcp_hub.need_kinds(w.get("needs") or [], _found=found):
                counts[k] += 1
    except Exception:
        return ""
    if "local" in mine and counts["local"] >= hc["effective_hub_local"]:
        return (f"[CAPACITY] {counts['local']} workers already run their own copy of a lent MCP server "
                f"(limit: {hc['effective_hub_local']}). It stays queued.")
    if "remote" in mine and counts["remote"] >= hc["effective_hub_remote"]:
        return (f"[CAPACITY] {counts['remote']} workers are already using lent remote MCP servers "
                f"(limit: {hc['effective_hub_remote']}). It stays queued.")
    return ""


def _capacity_block(meta: Dict[str, Any]) -> str:
    cfg = _s._load_json("config.json")
    is_god = cfg.get("god_mode") is True or str(meta.get("mode") or "").lower() == "god"
    cap = _s.capacity()
    hub_block = _hub_capacity_block(meta)
    if hub_block:
        return hub_block
    if is_god:  # God mode has no worker count: only free memory can hold it back.
        return f"[CAPACITY] Only {cap['available'] / _s.GB:.1f} GB of memory is free. It stays queued." if cap["available"] < _s.WORKER_RAM else ""

    # Check local model concurrency and memory guard if local provider
    if meta.get("provider") == "local":
        running_local = [w for w in _s._all_workers() if w.get("status") in ("running", "launching", "stopping") and w.get("provider") == "local" and w.get("id") != meta.get("id")]
        loc_cap = cap.get("local") or (_s.local_capacity() if hasattr(_s, "local_capacity") else {})
        if loc_cap.get("local_concurrency_limits", True) is not False:
            allowed_local = loc_cap.get("effective_local_workers", 1)
            if len(running_local) >= allowed_local:
                return f"[CAPACITY] {len(running_local)} local model workers are already running (limit: {allowed_local}). It stays queued."
        if loc_cap.get("local_memory_guard", True) is not False:
            fit, reason = _s.local_fit(meta.get("model") or "")
            if not fit:
                return f"[CAPACITY] {reason} It stays queued."

    if cfg.get("worker_limits") is False:
        return ""
    running = [w for w in _s._all_workers() if w.get("status") in ("running", "launching", "stopping")]
    if len(running) >= cap["machine"]:
        return f"[CAPACITY] {len(running)} workers are running, and this machine's limit is {cap['machine']}. It stays queued."
    # Independent threads are their own chat: they neither consume nor are counted against
    # the launcher's per-chat share of workers.
    mine = [w for w in running if w.get("launched_by") == meta.get("launched_by")
            and not _is_principal_class_thread(w)]
    if not _is_principal_class_thread(meta):
        chats = {w.get("launched_by") for w in running}
        chats.add(meta.get("launched_by"))
        num_chats = max(1, len(chats))
        chat_share = max(1, cap["machine"] // num_chats)
        if len(mine) >= chat_share:
            return f"[CAPACITY] This chat already has {len(mine)} workers running, and the limit is {chat_share}. It stays queued."
    if cap["available"] < _s.WORKER_RAM:
        return f"[CAPACITY] Only {cap['available'] / _s.GB:.1f} GB of memory is free. It stays queued."
    return ""


def _git(repo: str, *args: str) -> str:
    return subprocess.check_output(["git", "-C", repo, *args], stderr=subprocess.STDOUT, text=True, timeout=60).strip()


def _worktree_base(repo: str) -> str:
    """Create a temporary commit holding all tracked, modified, and untracked (non-ignored) files.
    Falls back to `git stash create -u` or HEAD on error."""
    tmp_fd, tmp_idx = tempfile.mkstemp(prefix="subway_idx_")
    os.close(tmp_fd)
    try:
        env = dict(os.environ, GIT_INDEX_FILE=tmp_idx, GIT_WORK_TREE=repo)
        subprocess.check_call(["git", "-C", repo, "read-tree", "HEAD"], env=env, stderr=subprocess.DEVNULL)
        subprocess.check_call(["git", "-C", repo, "add", "-A"], env=env, stderr=subprocess.DEVNULL)
        tree = subprocess.check_output(["git", "-C", repo, "write-tree"], env=env, text=True, stderr=subprocess.DEVNULL).strip()
        head = _s._git(repo, "rev-parse", "HEAD")
        return subprocess.check_output(
            ["git", "-C", repo, "commit-tree", "-p", head, "-m", "subway worktree base", tree],
            env=env, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:
        return _s._git(repo, "stash", "create", "-u") or _s._git(repo, "rev-parse", "HEAD")
    finally:
        with contextlib.suppress(OSError):
            if os.path.exists(tmp_idx):
                os.remove(tmp_idx)


def _link_or_copy_dir_fallback(src: str, dst: str) -> None:
    if os.name == "nt":
        try:
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", dst, src],
                capture_output=True, text=True, timeout=15
            )
            if res.returncode == 0 and os.path.exists(dst):
                return
        except Exception:
            pass
    with contextlib.suppress(Exception):
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)


def _link_dir_if_missing(src: str, dst: str) -> None:
    if not os.path.isdir(src) or os.path.lexists(dst):
        return
    try:
        os.symlink(src, dst, target_is_directory=True)
    except TypeError:
        try:
            os.symlink(src, dst)
        except OSError:
            _link_or_copy_dir_fallback(src, dst)
    except OSError:
        _link_or_copy_dir_fallback(src, dst)


def _link_worktree_node_modules(repo: str, worktree_path: str) -> None:
    """Symlink root node_modules and any first-level <dir>/node_modules into the worktree when absent."""
    _link_dir_if_missing(os.path.join(repo, "node_modules"), os.path.join(worktree_path, "node_modules"))
    try:
        entries = os.listdir(repo)
    except OSError:
        entries = []
    for name in entries:
        if name in ("node_modules", ".git") or name.startswith("."):
            continue
        sub_repo = os.path.join(repo, name)
        sub_wt = os.path.join(worktree_path, name)
        if os.path.isdir(sub_repo) and os.path.isdir(sub_wt):
            _link_dir_if_missing(os.path.join(sub_repo, "node_modules"), os.path.join(sub_wt, "node_modules"))


_IGNORED_SKIP = frozenset({"node_modules", "__pycache__", "worktrees", "build", "dist", "out", "target",
                           "coverage", "htmlcov", "tmp", "temp", "logs"})


def _link_worktree_ignored_dirs(repo: str, worktree_path: str, limit: int = 40) -> List[str]:
    """Symlink the main checkout's git-ignored folders (data/, venv/, models/ ...) into a worktree.

    A worktree only holds tracked files, so an isolated worker could not see the inputs a task
    is about (a run_concurrent worker found no data/). Ignored folders are linked, not copied:
    git keeps ignoring them, so nothing in them is ever staged or landed. Dot folders, caches and
    build output are skipped. Returns the linked relative paths.
    """
    try:
        raw = subprocess.run(["git", "-C", repo, "ls-files", "-z", "--others", "--ignored",
                              "--exclude-standard", "--directory"],
                             capture_output=True, timeout=30, check=True).stdout
    except Exception:
        return []
    linked: List[str] = []
    for ent in raw.split(b"\x00"):
        rel = ent.decode("utf-8", "replace")
        if not rel.endswith("/"):
            continue  # folders only: a stray ignored file is often a secret (.env)
        parts = rel.rstrip("/").split("/")
        if any(p.startswith(".") or p.lower() in _IGNORED_SKIP or p.endswith(".egg-info") for p in parts):
            continue
        src = os.path.join(repo, *parts)
        dst = os.path.join(worktree_path, *parts)
        if not os.path.isdir(src) or os.path.islink(src) or not os.path.isdir(os.path.dirname(dst)):
            continue
        if os.path.lexists(dst):
            continue
        _link_dir_if_missing(src, dst)
        if os.path.lexists(dst):
            linked.append("/".join(parts))
        if len(linked) >= limit:
            break
    if linked:
        _exclude_linked_paths(repo, linked)
    return linked


def _exclude_linked_paths(repo: str, rels: List[str]) -> None:
    """Keep the links themselves out of git: "data/" ignores a folder but not a symlink named data.

    The exact "/data" lines go in the repo's shared info/exclude. In the main checkout those paths
    are ignored folders already, so the lines change nothing there.
    """
    try:
        common = subprocess.run(["git", "-C", repo, "rev-parse", "--git-common-dir"], capture_output=True,
                                text=True, timeout=10, check=True).stdout.strip()
    except Exception:
        return
    if not common:
        return
    path = os.path.join(common if os.path.isabs(common) else os.path.join(repo, common), "info", "exclude")
    try:
        have = open(path, encoding="utf-8").read().splitlines() if os.path.exists(path) else []
    except OSError:
        return
    add = [f"/{r}" for r in rels if f"/{r}" not in have]
    if not add:
        return
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            if "# subway: ignored folders linked into worker worktrees" not in have:
                fh.write("\n# subway: ignored folders linked into worker worktrees\n")
            fh.write("\n".join(add) + "\n")


def _prepare_worktree(meta: Dict[str, Any]) -> None:
    """Give a worker its own copy of the repo, including uncommitted work, so workers can't overwrite each other."""
    repo = _s._git(meta["project_dir"], "rev-parse", "--show-toplevel")
    if meta.get("lane") and meta.get("lane_role") != "main":
        base = _s._git(repo, "rev-parse", "HEAD")
    else:
        base = _worktree_base(repo)
    path = os.path.join(_s.SUBWAY_DIR, "worktrees", meta["id"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cfg = _s._load_json("config.json")
    swarm = {}
    try:
        from network import peers as _peers
        swarm = _peers.swarm_marker(meta.get("project_dir") or "")
    except Exception:
        swarm = {}
    if swarm:
        meta["swarm"] = True
        meta["hold_for_peer"] = True
        meta["origin"] = {"station": swarm.get("station"), "peer_id": swarm.get("peer_id"), "billing_mode": "C",
                          "requested_by": swarm.get("requested_by", ""), "paid_by": "self"}
    branch_mode = bool(cfg.get("git_branch_mode") or meta.get("branch_mode") or swarm or (meta.get("lane") and meta.get("lane_role") != "main"))
    if os.path.exists(path):
        raise OSError(f"{path} already exists from an earlier launch of {meta['id']}. "
                      f"If no worker runs there, remove it with `git worktree remove --force {path}`.")
    if os.name == "nt":
        with contextlib.suppress(Exception):
            _s._git(repo, "config", "core.longpaths", "true")
    if branch_mode:
        role_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(meta.get("role") or "worker")).strip("-")[:20]
        branch_name = f"subway/{meta['id']}-{role_slug}"
        if _s._git(repo, "branch", "--list", branch_name):
            raise OSError(f"branch {branch_name} already exists from an earlier launch of {meta['id']}; "
                          f"reject this worker or delete the branch.")
        _s._git(repo, "worktree", "add", "-b", branch_name, path, base)
        meta["branch_name"] = branch_name
    else:
        _s._git(repo, "worktree", "add", "--detach", path, base)
    _link_worktree_node_modules(repo, path)
    linked_ignored = _link_worktree_ignored_dirs(repo, path)
    if linked_ignored:
        meta["linked_ignored"] = linked_ignored
    if meta.get("seed_patch"):
        seed_patch = str(meta["seed_patch"])
        err = ""
        if not os.path.isfile(seed_patch):
            err = "missing file"
        elif os.path.getsize(seed_patch) == 0:
            err = "empty file"
        else:
            try:
                proc = subprocess.run(
                    ["git", "-C", path, "apply", "--whitespace=nowarn", seed_patch],
                    capture_output=True, text=True, timeout=60,
                )
                if proc.returncode != 0:
                    lines = (proc.stderr or "").strip().splitlines()
                    err = lines[0].strip() if lines else f"git apply exited with code {proc.returncode}"
            except Exception as e:
                lines = str(e).strip().splitlines()
                err = lines[0].strip() if lines else "apply failed"
        if not err:
            meta["seed_note"] = "Started from your previous round's work."
        else:
            meta["seed_note"] = f"Could not carry over your previous round's work ({err}); start from the main tree."
    meta.update({"repo": repo, "base": base, "worktree": path})
    proj = meta.get("project_dir") or ""
    old_prompt = meta.get("prompt") if isinstance(meta.get("prompt"), str) else None
    if proj:
        if "prompt" in meta and isinstance(meta["prompt"], str):
            meta["prompt"] = meta["prompt"].replace(proj, path)
    dir_msg = f"\nYour working directory is your private worktree {path}; edit files only there."
    if linked_ignored:
        dir_msg += (f" Git-ignored folders from the main checkout are linked in for reading: "
                    f"{', '.join(linked_ignored[:12])}{' …' if len(linked_ignored) > 12 else ''}. "
                    f"Writes there change the main checkout and are never landed; write results inside the worktree.")
    if "prompt" in meta and isinstance(meta["prompt"], str) and dir_msg not in meta["prompt"]:
        meta["prompt"] = f"{meta['prompt']}{dir_msg}"
    seed_note = meta.get("seed_note")
    if seed_note:
        if "prompt" in meta and isinstance(meta["prompt"], str):
            if seed_note not in meta["prompt"]:
                meta["prompt"] = f"{meta['prompt']}\n{seed_note}"
        else:
            meta["prompt"] = f"\n{seed_note}"
    if "cmd" in meta and isinstance(meta["cmd"], list):
        new_cmd = []
        for arg in meta["cmd"]:
            if isinstance(arg, str):
                new_arg = arg
                if old_prompt and old_prompt in new_arg:
                    new_arg = new_arg.replace(old_prompt, meta["prompt"])
                if proj and proj in new_arg:
                    new_arg = new_arg.replace(proj, path)
                if dir_msg not in new_arg and (path in new_arg or (old_prompt and old_prompt in arg)):
                    # ensure dir_msg is included if this arg corresponds to prompt
                    pass
                new_cmd.append(new_arg)
            else:
                new_cmd.append(arg)
        meta["cmd"] = new_cmd


def _fallback_copilot_acp(meta: Dict[str, Any], workdir: str) -> bool:
    """Replace a failed Copilot ask-mode ACP start with the safe-command allow list."""
    if (meta.get("provider") != "copilot" or meta.get("permission_mode") != "ask"
            or "--acp" not in (meta.get("cmd") or [])):
        return False

    budget = meta.get("budget") or {}
    cmd = _s._worker_command(
        "copilot", (meta.get("cmd") or ["copilot"])[0], str(meta.get("model") or "auto"),
        str(meta.get("effort") or "auto"), meta.get("mode") == "god",
        list(meta.get("capabilities") or []), "auto_safe", str(meta.get("prompt") or ""),
        budget.get("max_usd"), str(meta.get("thread") or ""), str(meta.get("id") or ""),
        workdir=workdir, isolate=bool(meta.get("isolate")), session_id=str(meta.get("copilot_session_id") or ""),
        role=str(meta.get("role") or ""), thread_kind=str(meta.get("thread_kind") or ""),
        feature_route=meta.get("feature_route"),
        work_mode=str(meta.get("work_mode") or "build"),
    )
    note = "Copilot ACP unavailable; running with safe-command auto-approval"
    with _s._state_lock("workers"):
        current = _s._load_worker(str(meta.get("id") or "")) or meta
        current.update({"cmd": cmd, "start_note": note})
        _s._save_worker(current)
    meta.update({"cmd": cmd, "start_note": note})
    _s._ping_launcher(str(meta.get("launched_by") or ""), f"[WORKER START NOTE] {note}.", from_id=str(meta.get("id") or ""))
    return True


def _repo_has_uncommitted_changes(repo: str) -> bool:
    """True when the target repo has edits that are not committed.

    Merging a worker's branch into a dirty tree mixes its change with somebody else's
    uncommitted work. That is how a worker merge (or a later `git add -A`) sweeps up and
    reverts unrelated edits: it happened on 2026-11-08, when a commit meant to fix an
    install path carried 468 lines of another agent's HUD work and reverted
    modelProvider.memory. A dirty tree is a reason to keep the branch, not to merge.
    """
    try:
        out = subprocess.run(["git", "-C", repo, "status", "--porcelain"],
                             capture_output=True, text=True, timeout=30).stdout
    except Exception:
        return True  # can't tell: treat as dirty and leave the branch alone
    return bool(out.strip())




def _land_mode() -> str:
    """config land_mode: "merge" (default) records a real merge even when the tree has
    uncommitted edits, without committing them; "preserve" keeps the old rule (merge only
    into a clean tree, otherwise keep the branch); "queue" holds finished branches until no
    other worker in the repo is running; "manual" never merges on its own."""
    with contextlib.suppress(Exception):
        v = str((_s._load_json("config.json") or {}).get("land_mode", "merge")).strip().lower()
        if v in ("merge", "preserve", "queue", "manual"):
            return v
    return "merge"


def _tree_with_patch(repo: str, start: str, patch: str) -> Optional[str]:
    """Tree of `start` with `patch` applied, built in a throwaway index (files and the real index are untouched)."""
    fd, idx = tempfile.mkstemp(prefix="subway_land_idx_")
    os.close(fd)
    try:
        env = dict(os.environ, GIT_INDEX_FILE=idx)
        subprocess.check_call(["git", "-C", repo, "read-tree", start], env=env, stderr=subprocess.DEVNULL)
        r = subprocess.run(["git", "-C", repo, "apply", "--cached", "--whitespace=nowarn"], input=patch, env=env,
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            return None
        return subprocess.check_output(["git", "-C", repo, "write-tree"], env=env, text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        return None
    finally:
        with contextlib.suppress(OSError):
            os.remove(idx)


def _undo_partial_apply(repo: str, head: str, changed: set, in_head: set) -> None:
    """Put back files a failed `git apply --index` may have half-written. Safe because the overlap
    check guarantees none of these paths had uncommitted edits or existed untracked before."""
    if in_head:
        with contextlib.suppress(Exception):
            _s._git(repo, "checkout", head, "--", *sorted(in_head))
    for p in sorted(changed - in_head):
        with contextlib.suppress(Exception):
            subprocess.run(["git", "-C", repo, "rm", "-q", "--cached", "--ignore-unmatch", "--", p],
                           capture_output=True, timeout=30)
        full = os.path.join(repo, p)
        with contextlib.suppress(OSError):
            if os.path.islink(full) or os.path.isfile(full):
                os.remove(full)


def _worker_commit_summary(repo: str, base: str, branch: str, role: str, wid: str, meta: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """Return (commit_subject, short_summary) for a worker's commit/merge."""
    if meta is None and wid and _s.WORKER_ID_RE.match(str(wid)):
        with contextlib.suppress(Exception):
            meta = _s._load_worker(str(wid))
    meta = meta if isinstance(meta, dict) else {}
    role_str = str(role or meta.get("role") or "worker").strip() or "worker"
    summary = ""
    for key in ("summary", "report", "worker_report", "last_text", "response", "reason"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            for line in val.splitlines():
                s = line.strip().lstrip("#*- ").strip()
                if s and not s.startswith("```"):
                    summary = _s.one_line(s, 72)
                    break
            if summary:
                break
    if not summary and wid and _s.WORKER_ID_RE.match(str(wid)):
        with contextlib.suppress(Exception):
            ef = _s._exit_file(str(wid))
            if os.path.isfile(ef):
                with open(ef, "r", encoding="utf-8") as f:
                    ed = json.load(f)
                for key in ("summary", "report", "reason"):
                    val = ed.get(key) if isinstance(ed, dict) else ""
                    if isinstance(val, str) and val.strip():
                        summary = _s.one_line(val.splitlines()[0].strip().lstrip("#*- ").strip(), 72)
                        if summary:
                            break
    if not summary and repo and base and branch:
        with contextlib.suppress(Exception):
            files = [f.strip() for f in _s._git(repo, "diff", "--name-only", base, branch).splitlines() if f.strip()]
            if files:
                shown = ", ".join(files[:3])
                if len(files) > 3:
                    shown += f" (+{len(files) - 3} more)"
                summary = f"updated {shown}"
    if not summary and repo:
        with contextlib.suppress(Exception):
            files = [f.strip() for f in _s._git(repo, "diff", "--cached", "--name-only").splitlines() if f.strip()]
            if files:
                shown = ", ".join(files[:3])
                if len(files) > 3:
                    shown += f" (+{len(files) - 3} more)"
                summary = f"updated {shown}"
    if not summary:
        summary = "completed task"
    if wid:
        subject = f"{role_str}: {summary} (worker {wid})"
    else:
        subject = f"{role_str}: {summary}"
    return subject, summary


def _forward_port_ship_to_dev(ship_lane: Dict[str, Any], origin_dir: str, wid: str,
                               meta: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """After a merge into a ship lane, forward-port its branch into every dev lane."""
    cfg = _s._load_json("config.json") or {}
    try:
        from hud_server import settings_api as _settings_api
        fp_enabled = bool(_settings_api.value("lanes_forward_port", cfg))
    except Exception:
        fp_enabled = cfg.get("lanes_forward_port", True) is not False
    if not fp_enabled:
        return None
    try:
        import workers.lanes as _lanes
        data = _lanes.load(origin_dir) or {}
    except Exception:
        return None
    dev_lanes = [l for l in (data.get("lanes") or []) if isinstance(l, dict) and l.get("role") == "dev"]
    if not dev_lanes:
        return None
    ship_name = str(ship_lane.get("name") or "")
    ship_wt = str(ship_lane.get("worktree") or "")
    ship_branch = str(ship_lane.get("branch") or "")
    if not ship_branch and ship_wt and os.path.isdir(ship_wt):
        with contextlib.suppress(Exception):
            ship_branch = _s._git(ship_wt, "rev-parse", "--abbrev-ref", "HEAD")
    if not ship_branch:
        return None
    results: List[Dict[str, Any]] = []
    for dev in dev_lanes:
        dev_name = str(dev.get("name") or "")
        dev_wt = str(dev.get("worktree") or "")
        if not dev_wt or not os.path.isdir(dev_wt):
            continue
        st_proc = subprocess.run(
            ["git", "-C", dev_wt, "status", "--porcelain"],
            capture_output=True, text=True, timeout=30,
        )
        dirty_lines = [ln for ln in (st_proc.stdout or "").splitlines() if ln.strip() and not ln.startswith("??")]
        if dirty_lines:
            dirty_files = [ln[3:].strip() for ln in dirty_lines]
            results.append({"lane": dev_name, "status": "skipped_dirty", "files": dirty_files})
            continue
        mproc = subprocess.run(
            ["git", "-C", dev_wt, "merge", "--no-ff", "--no-edit", ship_branch],
            capture_output=True, text=True, timeout=60,
        )
        if mproc.returncode == 0:
            results.append({"lane": dev_name, "status": "merged", "files": []})
        else:
            cf_proc = subprocess.run(
                ["git", "-C", dev_wt, "diff", "--name-only", "--diff-filter=U"],
                capture_output=True, text=True, timeout=30,
            )
            conflict_files = [f.strip() for f in (cf_proc.stdout or "").splitlines() if f.strip()]
            subprocess.run(["git", "-C", dev_wt, "merge", "--abort"], capture_output=True, text=True, timeout=30)
            entry = {"lane": dev_name, "status": "conflict", "files": conflict_files}
            results.append(entry)
            files_text = ", ".join(conflict_files) if conflict_files else "unknown files"
            text = f"Fix on {ship_name} didn't carry to {dev_name}: merge conflict in {files_text}"
            with contextlib.suppress(Exception):
                import sse_stream
                sse_stream.publish("forward_port", {
                    "text": text,
                    "ship": ship_name,
                    "dev": dev_name,
                    "status": "conflict",
                    "files": conflict_files,
                    "worker_id": wid,
                })
            with contextlib.suppress(Exception):
                _s.notify_desktop_event(
                    f"forward_port|{wid}|{ship_name}|{dev_name}",
                    "Subway", text, route="workers",
                )
    if not results:
        return None
    chosen = next((r for r in results if r["status"] == "conflict"), None)
    if chosen is None:
        chosen = next((r for r in results if r["status"] == "skipped_dirty"), results[-1])
    if meta is not None:
        meta["forward_port"] = chosen
        if len(results) > 1:
            meta["forward_ports"] = results
    return chosen


def _record_verdict(meta: Optional[Dict[str, Any]], wid: str, key: str, value: Any) -> None:
    """Keep a landing verdict on the worker record, also when the caller passed no meta (queue/CLI landings)."""
    if isinstance(meta, dict):
        meta[key] = value
        return
    with contextlib.suppress(Exception):
        if _s.WORKER_ID_RE.match(wid or ""):
            m = _s._load_worker(wid)
            if m:
                m[key] = value
                _s._save_worker(m)


def _merge_worker_branch(repo: str, branch: str, base: str, role: str, wid: str,
                         lane: Optional[Any] = None, meta: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    """Land a worker as a real --no-ff merge without committing anyone's uncommitted edits.

    The worker's own change is base..branch. `base` may be a "subway worktree base" snapshot of
    the tree at spawn, which must never enter history, so the change is replayed onto the commit
    the snapshot was taken from, merged into HEAD, then applied to the index and files.
    Uncommitted edits by the user or other agents stay uncommitted. If the change touches a file
    that has uncommitted edits, or no longer applies, the branch is kept for a manual merge.
    """
    from threads import edges as thread_edges
    lane_obj: Optional[Dict[str, Any]] = lane if isinstance(lane, dict) else None
    lane_name = str((lane_obj or {}).get("name") or (lane if isinstance(lane, str) else "") or (meta or {}).get("lane") or "").strip()
    if lane_obj is None and lane_name:
        with contextlib.suppress(Exception):
            import workers.lanes as _lanes
            lane_obj = _lanes.get((meta or {}).get("lane_project_dir") or repo, lane_name)
    if isinstance(lane_obj, dict) and lane_obj.get("role") != "main":
        _lwt = str(lane_obj.get("worktree") or "").strip()
        if _lwt and os.path.isdir(_lwt):
            repo = _lwt
    keep = f"Branch '{branch}' preserved for a manual merge"
    commit_subj, short_sum = _worker_commit_summary(repo, base, branch, role, wid)
    lane_tag = f" [lane {lane_name}]" if lane_name else ""
    msg = f"Merge branch '{branch}' (worker {wid}: {role} — {short_sum}){lane_tag}"
    falsifier_note = ""
    heal = int((meta or {}).get("heal_attempt") or 0) > 0

    def _flag(key, val):
        with contextlib.suppress(Exception):
            with _s._state_lock("workers"):
                cur = _s._load_worker(wid) or {}
                if cur:
                    cur[key] = val
                    _s._save_worker(cur)

    with contextlib.suppress(Exception):
        from hud_server import settings_api as _settings
        fmode = str(_settings.value("falsifier_mode") or "warn")
        if fmode != "off" or heal:
            from workers import falsifier
            fres = falsifier.check(repo, base, branch)
            fmsg = falsifier.summary(fres)
            if fmsg:
                _record_verdict(meta, wid, "falsifier", fres)
                if fmode == "block" or heal:
                    if heal:
                        _flag("falsifier_rejected", True)
                    return False, f"{keep}: {fmsg}."
                falsifier_note = f" ({fmsg} — review)"
    try:
        with _s._state_lock("land_merge", timeout=60):
            patch = subprocess.run(["git", "-C", repo, "diff", "--binary", base, branch],
                                   capture_output=True, text=True, timeout=60).stdout
            if not patch.strip():
                return False, "No files changed."
            with contextlib.suppress(Exception):
                import workers.kind as _wk
                _ps = _wk.patch_stats(patch)
                with _s._state_lock("workers"):
                    _cur = _s._load_worker(wid) or {}
                    if _cur:
                        _stt = dict(_cur.get("stats") or {})
                        _stt.update(lines_added=_ps["lines_added"], lines_removed=_ps["lines_removed"], files_changed=len(_ps["files"]))
                        _cur["stats"] = _stt
                        _cur["work_type"] = _wk.classify(str(_cur.get("role") or ""), str(_cur.get("role_kind") or ""), _ps["files"])
                        _s._save_worker(_cur)
            # Falsifier guard: a worker may not weaken the tests that check it. Keep the branch
            # for a person to look at instead of landing it.
            with contextlib.suppress(Exception):
                import security.test_guard as test_guard
                weak = test_guard.weakened(patch)
                if weak:
                    _record_verdict(meta, wid, "test_guard", weak)
                    if heal:
                        _flag("falsifier_rejected", True)
                    return False, f"{keep}: it weakens tests ({'; '.join(weak[:3])})."
            changed = set(_s._git(repo, "diff", "--name-only", base, branch).splitlines())
            if heal:
                import security.test_guard as _tg
                ok_safe, why = _tg.check_remediation_safety(changed)
                if not ok_safe:
                    _record_verdict(meta, wid, "guard_tamper", why)
                    _flag("quarantined", True)
                    return False, f"{keep}: self-healing retry {why}; quarantined."
            dirty = set(_s._git(repo, "diff", "--name-only", "HEAD").splitlines())
            dirty |= set(_s._git(repo, "ls-files", "--others", "--exclude-standard").splitlines())
            in_head = set(_s._git(repo, "ls-tree", "-r", "--name-only", "HEAD", "--", *sorted(changed)).splitlines()) if changed else set()
            # A path the change would create that already exists untracked or ignored (a node_modules
            # folder, build output) makes `git apply` fail halfway through writing files.
            blocked = sorted(p for p in changed - in_head if p and os.path.lexists(os.path.join(repo, p)))
            if blocked:  # never write over it, not even into the working files
                return False, f"{keep}: it would create paths that already exist untracked or ignored ({', '.join(blocked[:5])})."
            overlap = sorted(p for p in changed & dirty if p)

            def _land_patch(land_patch_text: str, land_changed: set) -> Tuple[bool, str, Optional[str]]:
                """Merge a subset patch into HEAD. Returns (ok, note, landed_sha)."""
                subject = _s._git(repo, "log", "-1", "--format=%s", base)
                spawn_head = _s._git(repo, "rev-parse", f"{base}^") if subject == "subway worktree base" else base
                head = _s._git(repo, "rev-parse", "HEAD")
                side_tree = _tree_with_patch(repo, spawn_head, land_patch_text)
                merged_tree = _tree_with_patch(repo, head, land_patch_text)
                if not side_tree:
                    return False, f"{keep}: its change no longer applies to HEAD.", None
                side = _s._git(repo, "commit-tree", side_tree, "-p", spawn_head, "-m", commit_subj)
                how = ""
                cur_patch = land_patch_text
                if not merged_tree:
                    # 62c: the patch no longer applies to HEAD. A real 3-way merge keeps both sides where they
                    # do not overlap; overlaps are recorded for a resolver and never written into the tree.
                    from landing import conflicts as land_conflicts
                    tw = land_conflicts.three_way(repo, spawn_head, side, head)
                    if not tw.get("clean") or not tw.get("tree"):
                        if tw.get("conflicts"):
                            cid = land_conflicts.record(_s.SUBWAY_DIR, {
                                "repo": repo, "branch": branch, "worker_id": wid, "role": role, "base": spawn_head,
                                "conflicts": tw["conflicts"], "deletes_landed": tw.get("deletes_landed", [])})
                            return False, f"{keep}; {len(tw['conflicts'])} overlapping file(s) recorded for resolution ({cid}).", None
                        return False, f"{keep}: its change no longer applies to HEAD ({tw.get('error') or 'merge failed'}).", None
                    merged_tree = tw["tree"]
                    cur_patch = subprocess.run(["git", "-C", repo, "diff", "--binary", head, merged_tree],
                                               capture_output=True, text=True, timeout=60).stdout
                    how = " (3-way)"
                    if tw.get("deletes_landed"):
                        how += f"; deletions landed: {', '.join(tw['deletes_landed'][:5])}"
                merge_commit = _s._git(repo, "commit-tree", merged_tree, "-p", head, "-p", side, "-m", msg + thread_edges.trailer(wid))
                chk = subprocess.run(["git", "-C", repo, "apply", "--index", "--check", "--whitespace=nowarn"],
                                     input=cur_patch, capture_output=True, text=True, timeout=60)
                if chk.returncode != 0:
                    return False, f"{keep}: its change clashes with the working files.", None
                ref = subprocess.run(["git", "-C", repo, "symbolic-ref", "-q", "HEAD"],
                                     capture_output=True, text=True, timeout=30).stdout.strip() or "HEAD"
                _s._git(repo, "update-ref", "-m", msg, ref, merge_commit, head)  # refuses if someone committed meanwhile
                r = subprocess.run(["git", "-C", repo, "apply", "--index", "--whitespace=nowarn"],
                                   input=cur_patch, capture_output=True, text=True, timeout=60)
                if r.returncode != 0:
                    _s._git(repo, "update-ref", ref, head, merge_commit)
                    return False, f"{keep}: applying its change failed ({_s.one_line(r.stderr, 120)}).", None
                return True, f"Branch '{branch}' merged into {ref.rsplit('/', 1)[-1]}{how}; uncommitted edits were left as they were.{falsifier_note}", merge_commit

            clean = sorted(changed - set(overlap))
            notes: List[str] = []
            landed_sha: Optional[str] = None
            any_landed = False

            if clean:
                clean_patch = subprocess.run(
                    ["git", "-C", repo, "diff", "--binary", base, branch, "--"] + clean,
                    capture_output=True, text=True, timeout=60).stdout
                if clean_patch.strip():
                    ok, note, sha = _land_patch(clean_patch, set(clean))
                    if not ok:
                        return False, note
                    any_landed = True
                    landed_sha = sha
                    notes.append(note)

            if overlap:
                overlap_patch = subprocess.run(
                    ["git", "-C", repo, "diff", "--binary", base, branch, "--"] + overlap,
                    capture_output=True, text=True, timeout=60).stdout
                if overlap_patch.strip():
                    # Apply to working files only (no --index). Plain apply, no restore/reset/checkout.
                    ap = subprocess.run(
                        ["git", "-C", repo, "apply", "--whitespace=nowarn"],
                        input=overlap_patch, capture_output=True, text=True, timeout=60)
                    if ap.returncode == 0:
                        any_landed = True
                        notes.append(
                            f"applied to the working files, left uncommitted because they already had uncommitted edits: {', '.join(overlap)}")
                    else:
                        if not any_landed:
                            return False, f"{keep}: it changes files with uncommitted edits ({', '.join(overlap[:5])}); commit or discard them, then land again."
                        notes.append(
                            f"overlap files not applied ({', '.join(overlap[:5])}); commit or discard them, then land again: {_s.one_line(ap.stderr, 120)}")

            if not any_landed:
                # Should not happen, but keep safe.
                return False, f"{keep}: it changes files with uncommitted edits ({', '.join(overlap[:5])})."
            landed = (True, " | ".join(notes))
    except Exception as e:
        return False, f"{keep}: {_s.one_line(str(e), 160)}"
    thread_edges.merged(wid, landed_sha, role)
    try:
        from landing import conflicts as land_conflicts
        rows = land_conflicts._load(_s.SUBWAY_DIR)
        closed = False
        for row in rows:
            if row.get("resolver") == wid and row.get("status") == "resolving":
                row["status"], row["note"] = "resolved", f"resolver landed {str(landed_sha)[:8]}"
                closed = True
        if closed:
            land_conflicts._save(_s.SUBWAY_DIR, rows)
    except Exception:
        pass
    if isinstance(lane_obj, dict) and lane_obj.get("role") == "ship":
        _forward_port_ship_to_dev(lane_obj, (meta or {}).get("lane_project_dir") or repo, wid, meta=meta)
    return landed


def _drop_snapshot(repo: str, branch: str, base: str, role: str, wid: str) -> str:
    """Rebuild the branch on the commit the "subway worktree base" snapshot was taken from, so a kept
    branch holds only the worker's change, never other agents' uncommitted files. Returns the new base,
    or `base` unchanged when there is no snapshot or the change depends on uncommitted files."""
    try:
        if _s._git(repo, "log", "-1", "--format=%s", base) != "subway worktree base":
            return base
        spawn_head = _s._git(repo, "rev-parse", f"{base}^")
        patch = subprocess.run(["git", "-C", repo, "diff", "--binary", base, branch],
                               capture_output=True, text=True, timeout=60).stdout
        tree = _tree_with_patch(repo, spawn_head, patch) if patch.strip() else None
        if not tree:
            return base
        commit_subj, _ = _worker_commit_summary(repo, base, branch, role, wid)
        commit = _s._git(repo, "commit-tree", tree, "-p", spawn_head, "-m", commit_subj)
        _s._git(repo, "update-ref", f"refs/heads/{branch}", commit)
        return spawn_head
    except Exception:
        return base


_FINISHING_WORKERS: set = set()


def _active_children_in(path: str) -> List[str]:
    """Return ids of active workers whose project_dir is ``path`` or inside it."""
    if not path:
        return []
    root = os.path.realpath(str(path))
    children: List[str] = []
    for fp in sorted(glob.glob(os.path.join(_s.WORKERS_DIR, "worker_*.json"))):
        wid = os.path.basename(fp)[:-5]
        if wid in _FINISHING_WORKERS:
            continue
        w = _s._load_worker(wid)
        if not isinstance(w, dict) or w.get("status") not in _s.ACTIVE_WORKER_STATES:
            continue
        proj = w.get("project_dir")
        if not proj:
            continue
        real_proj = os.path.realpath(str(proj))
        try:
            if os.path.commonpath([root, real_proj]) != root:
                continue
        except ValueError:
            continue
        children.append(str(w.get("id") or wid))
    return children


def _flush_deferred_collect(child_meta: Dict[str, Any]) -> List[str]:
    """Trigger deferred parent worktree collection if ``child_meta`` was the last active sub-worker."""
    proj = child_meta.get("project_dir") if isinstance(child_meta, dict) else None
    if not proj:
        return []
    child_id = str(child_meta.get("id") or "")
    child_proj = os.path.realpath(str(proj))
    notes: List[str] = []
    if child_id:
        _FINISHING_WORKERS.add(child_id)
    try:
        for fp in sorted(glob.glob(os.path.join(_s.WORKERS_DIR, "worker_*.json"))):
            pid = os.path.basename(fp)[:-5]
            if child_id and pid == child_id:
                continue
            pmeta = _s._load_worker(pid)
            if not isinstance(pmeta, dict):
                continue
            dc = pmeta.get("deferred_collect")
            wt = pmeta.get("worktree")
            if not isinstance(dc, dict) or not wt:
                continue
            wt_real = os.path.realpath(str(wt))
            try:
                if os.path.commonpath([wt_real, child_proj]) != wt_real:
                    continue
            except ValueError:
                continue
            if _active_children_in(wt_real):
                continue
            pmeta.pop("deferred_collect", None)
            _s._save_worker(pmeta)
            note = _collect_worktree(pmeta, partial=bool(dc.get("partial")))
            _s._save_worker(pmeta)
            notes.append(note)
    finally:
        if child_id:
            _FINISHING_WORKERS.discard(child_id)
    return notes


def _stage_worktree_changes(path: str) -> None:
    """Stage modified, added, and deleted non-ignored files without failing on ignored node_modules symlinks."""
    status = subprocess.run(
        ["git", "-C", path, "status", "--porcelain", "-z", "-uall"],
        capture_output=True,
        timeout=60,
        check=True,
        text=False,  # porcelain -z paths are handled as bytes below (3.14 defaults to text)
    )
    entries = status.stdout.split(b"\x00")
    to_add: List[bytes] = []
    to_remove: List[bytes] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if not entry or len(entry) < 4:
            continue
        xy = entry[:2]
        rel = entry[3:]
        if xy[:1] in (b"R", b"C"):
            # Porcelain -z emits an extra NUL-terminated original path for renames/copies.
            i += 1
        if not rel or rel == b"node_modules" or rel.startswith(b"node_modules/"):
            continue
        if xy[1:2] == b" " or xy == b"!!":
            # Worktree already matches the index (e.g. `git rm` -> `D `, staged edits/renames) or ignored.
            continue
        rel_str = os.fsdecode(rel).rstrip("/")
        full_path = os.path.join(path, *rel_str.split("/")) if rel_str else path
        if xy[1:2] == b"D" or not os.path.lexists(full_path):
            to_remove.append(rel)
        else:
            to_add.append(rel)
    if to_add:
        subprocess.run(
            ["git", "-C", path, "--literal-pathspecs", "add", "--pathspec-from-file=-", "--pathspec-file-nul"],
            input=b"\x00".join(to_add) + b"\x00",
            capture_output=True,
            timeout=60,
            check=True,
            text=False,
        )
    if to_remove:
        subprocess.run(
            [
                "git", "-C", path, "--literal-pathspecs",
                "rm", "--cached", "--ignore-unmatch",
                "--pathspec-from-file=-", "--pathspec-file-nul",
            ],
            input=b"\x00".join(to_remove) + b"\x00",
            capture_output=True,
            timeout=60,
            check=True,
            text=False,
        )


def _report_excerpt(worker_id: str, max_chars: int = 400) -> str:
    """Concise excerpt from ~/.subway/reports/<worker_id>.md for completion wake messages.

    Strips leading blank lines and markdown headings; truncated to ~max_chars.
    Returns "" when the worker id is empty or the report file is missing/unreadable.
    """
    if not worker_id:
        return ""
    try:
        report_path = os.path.join(_s.SUBWAY_DIR, "reports", f"{worker_id}.md")
        if not os.path.isfile(report_path):
            return ""
        with open(report_path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return ""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        break
    excerpt = "\n".join(lines[i:]).strip()
    if len(excerpt) > max_chars:
        excerpt = excerpt[:max_chars].rstrip()
    return excerpt


def _append_report_excerpt(note: str, meta: Dict[str, Any]) -> str:
    """Append a concise worker-report excerpt to a completion note when ~/.subway/reports/<worker_id>.md exists."""
    excerpt = _report_excerpt(str(meta.get("id") or ""))
    if excerpt:
        return f"{note}\nReport excerpt:\n{excerpt}" if note else excerpt
    return note


def _collect_worktree(meta: Dict[str, Any], partial: bool = False) -> str:
    """Bring a worker's change back as a patch or merge commit. A clash or partial is left for review instead of corrupting main."""
    repo, path, base = meta["repo"], meta["worktree"], meta["base"]
    active_kids = [wid for wid in _active_children_in(path) if wid != meta.get("id")]
    if active_kids:
        meta["deferred_collect"] = {"sub-workers": active_kids, "partial": partial}
        _s._save_worker(meta)
        return f"Collect deferred: sub-worker(s) {', '.join(active_kids)} still writing in the worktree."
    if "deferred_collect" in meta:
        meta.pop("deferred_collect", None)
        _s._save_worker(meta)
    lane_obj: Optional[Dict[str, Any]] = None
    lane_name = str(meta.get("lane") or "").strip()
    if lane_name:
        with contextlib.suppress(Exception):
            import workers.lanes as _lanes
            lane_obj = _lanes.get(meta.get("lane_project_dir") or repo, lane_name)
        if lane_obj is None and (meta.get("lane_worktree") or meta.get("lane_role")):
            lane_obj = {
                "name": lane_name,
                "worktree": meta.get("lane_worktree") or repo,
                "branch": meta.get("lane_branch") or "",
                "role": meta.get("lane_role") or "",
            }
        if isinstance(lane_obj, dict) and lane_obj.get("role") != "main":
            _lwt = str(lane_obj.get("worktree") or "").strip()
            if _lwt and os.path.isdir(_lwt):
                repo = _lwt
    branch_name = meta.get("branch_name")
    if branch_name:
        _stage_worktree_changes(path)
        diff = subprocess.run(["git", "-C", path, "diff", "--cached", "--binary", base], capture_output=True, text=True, timeout=60).stdout
        note = "No files changed."
        # Mode C: a swarm worker's patch always goes back to the station that owns the checkout.
        held = bool(meta.get("hold_for_peer") or meta.get("swarm")) and bool(diff.strip()) and not partial
        if held:
            patch = os.path.join(_s.WORKERS_DIR, f"{meta['id']}.patch")
            with open(patch, "w", encoding="utf-8") as f:
                f.write(diff)
            meta["patch_path"] = patch
            meta["remote_patch"] = True
            st = (meta.get("origin") or {}).get("station") or "the linked station"
            note = f"Patch kept for {st} to land (not merged here): {patch}"
            if meta.get("swarm"):
                try:
                    from network import peers as _peers
                    note = _peers.swarm_submit_remote(meta, _peers.swarm_marker(meta.get("project_dir") or ""), diff)
                except Exception as e:
                    note = f"Patch kept for {st} (could not notify it: {str(e)[:120]}): {patch}"
        if diff.strip() and not held:
            role = meta.get("role") or "worker"
            # A worker that committed its own work leaves nothing staged; committing again would fail and strand the branch.
            staged = subprocess.run(["git", "-C", path, "diff", "--cached", "--quiet"], capture_output=True, timeout=60).returncode != 0
            if staged:
                commit_subj, _ = _worker_commit_summary(path, base, "HEAD", role, meta["id"], meta=meta)
                _s._git(path, "commit", "-m", commit_subj)
            base = _drop_snapshot(repo, branch_name, base, role, meta["id"])
            if partial:
                meta["partial_patch"] = True
                note = f"Partial branch kept: {branch_name}."
            elif _land_mode() == "queue":
                from landing import queue as landing_queue
                landing_queue.enqueue(repo, branch_name, base, role, meta["id"])
                meta["land_queued"] = True
                note = f"Branch '{branch_name}' queued to land."
                with contextlib.suppress(Exception):
                    note = f"{note} {landing_queue.drain_if_quiet(repo, exclude_worker=meta['id'])['note']}"
            elif _land_mode() == "manual":
                meta["land_manual"] = True
                note = f"Branch '{branch_name}' kept for you to land: subway land {branch_name}"
            elif any(isinstance(s, dict) and s.get("verdict") for s in (meta.get("then") or [])) and not meta.get("unit"):
                meta["land_after_review"] = {"repo": repo, "branch": branch_name, "base": base}  # lands on APPROVE
                note = f"Branch '{branch_name}' waits for its review before landing."
            elif meta.get("unit") or _land_mode() == "merge":
                # Unit chains always land by merge so the next unit starts from this one's commit.
                merged, note = _merge_worker_branch(repo, branch_name, base, role, meta["id"], lane=lane_obj, meta=meta)
                meta["merged"] = merged
                if merged:
                    from threads import edges as thread_edges
                    meta["merge_commit"] = thread_edges.merge_commit_for(repo, meta["id"])
            elif _repo_has_uncommitted_changes(repo):
                # Never merge into a dirty tree: the worker's work is safe on its branch,
                # and mixing it with uncommitted edits is how unrelated code gets reverted.
                note = (f"Branch '{branch_name}' preserved: {repo} has uncommitted changes, "
                        "so it was not merged. Commit or stash them, then merge the branch.")
            else:
                try:
                    from threads import edges as thread_edges
                    _, short_sum = _worker_commit_summary(repo, base, branch_name, role, meta["id"], meta=meta)
                    _s._git(repo, "merge", "--no-ff", "-m", f"subway: merge worker '{role}' — {short_sum} ({meta['id']})" + thread_edges.trailer(meta["id"]), branch_name)
                    note = f"Branch '{branch_name}' merged into working tree."
                    thread_edges.merged(meta["id"], thread_edges.head_commit(repo), role, mark=False)
                except Exception as e:
                    with contextlib.suppress(Exception):
                        _s._git(repo, "merge", "--abort")
                    note = f"Merge conflict on '{branch_name}': {e}. Preserved branch for review."
        else:
            # The branch is kept: only meta["merged"] licenses deleting it.
            pass
        with contextlib.suppress(Exception):
            _s._git(repo, "worktree", "remove", "--force", path)
        if meta.get("merged"):
            # The work is in history through the merge commit, so the branch name is no longer needed.
            with contextlib.suppress(Exception):
                _git(repo, "branch", "-D", branch_name)
            meta["branch_deleted"] = True
        try:
            import workers.worktree_cleanup as worktree_cleanup
            worktree_cleanup.sweep_if_enabled()
        except Exception:
            pass
        with contextlib.suppress(Exception):
            _flush_deferred_collect(meta)
        return _append_report_excerpt(note, meta)

    _stage_worktree_changes(path)
    diff = subprocess.run(["git", "-C", path, "diff", "--cached", "--binary", base], capture_output=True, text=True, timeout=60).stdout
    note = "No files changed."
    if diff.strip():
        patch = os.path.join(_s.WORKERS_DIR, f"{meta['id']}.patch")
        with open(patch, "w", encoding="utf-8") as f:
            f.write(diff)
        if partial:
            note = f"Partial patch kept: {patch}."
            meta["partial_patch"] = True
        else:
            applied = subprocess.run(["git", "-C", repo, "apply", "--whitespace=nowarn", patch], capture_output=True, text=True, timeout=60)
            note = "Patch applied to the working tree." if applied.returncode == 0 else f"Patch clashes, not applied: {patch}. {_s.one_line(applied.stderr, 160)}"
            meta["patch_applied"] = applied.returncode == 0
            meta["land_note"] = note
    with contextlib.suppress(Exception):
        _s._git(repo, "worktree", "remove", "--force", path)
    with contextlib.suppress(Exception):
        _flush_deferred_collect(meta)
    return _append_report_excerpt(note, meta)


def prune_worker_branches(repo: str, days: int = 14, dry_run: bool = True) -> Dict[str, Any]:
    """Delete stale finished worker branches and their worktrees.

    Order matters: live workers and recent work are never touched, and anything with
    real unmerged changes (unless explicitly rejected) is kept for review.
    """
    deleted: List[str] = []
    applied: List[str] = []
    worktrees_removed: List[str] = []
    kept: List[Dict[str, str]] = []
    cutoff = time.time() - days * 86400
    wt_by_branch: Dict[str, str] = {}
    path: Optional[str] = None
    for line in _git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):].strip()
        elif line.startswith("branch ") and path:
            wt_by_branch[line[len("branch "):].strip().replace("refs/heads/", "")] = path
            path = None
    for line in _git(repo, "for-each-ref", "--format=%(refname:short) %(committerdate:unix)", "refs/heads/subway/").splitlines():
        parts = line.split()
        if len(parts) != 2 or "worker_" not in parts[0]:
            continue
        branch, committed = parts[0], float(parts[1])
        m = re.search(r"worker_[0-9a-f]{6}", branch)
        worker_id = m.group(0) if m else ""
        meta = _s._load_worker(worker_id) if worker_id else None
        status = (meta or {}).get("status")
        if status in ("pending", "pending_approval", "approved", "queued", "running"):
            kept.append({"branch": branch, "reason": "active"})
            continue
        if committed > cutoff:
            kept.append({"branch": branch, "reason": "recent"})
            continue
        wt = wt_by_branch.get(branch)
        if wt and _git(wt, "status", "--porcelain"):
            kept.append({"branch": branch, "reason": "checked_out_dirty"})
            continue
        base = _git(repo, "log", "--format=%H", "--grep=subway worktree base", "-1", branch)
        if not base:
            with contextlib.suppress(Exception):
                base = _git(repo, "merge-base", branch, "HEAD")
        if not base:
            kept.append({"branch": branch, "reason": "no_base"})
            continue
        differs = subprocess.run(["git", "-C", repo, "diff", "--quiet", base, branch],
                                  capture_output=True, timeout=60).returncode != 0
        if differs and status != "rejected":
            diff_proc = subprocess.run(["git", "-C", repo, "diff", base, branch],
                                       capture_output=True, timeout=60)
            apply_check = subprocess.run(["git", "-C", repo, "apply", "-R", "--check"],
                                         input=diff_proc.stdout, capture_output=True, timeout=60)
            if apply_check.returncode == 0:
                applied.append(branch)
            else:
                kept.append({"branch": branch, "reason": "unmerged"})
                continue
        if dry_run:
            if wt:
                worktrees_removed.append(wt)
            deleted.append(branch)
        else:
            if wt:
                with contextlib.suppress(Exception):
                    _git(repo, "worktree", "remove", wt)
                worktrees_removed.append(wt)
            _git(repo, "branch", "-D", branch)
            deleted.append(branch)
    if not dry_run:
        with contextlib.suppress(Exception):
            _git(repo, "worktree", "prune")
    return {"deleted": deleted, "applied": applied, "worktrees_removed": worktrees_removed, "kept": kept, "dry_run": dry_run}


def t_prune_branches(days: int = 14, dry_run: bool = True, project_dir: str = "") -> str:
    repo = os.path.realpath(project_dir or os.getcwd())
    res = prune_worker_branches(repo, days=days, dry_run=dry_run)
    verb = "would delete" if dry_run else "deleted"
    out = ([f"[PRUNE] dry run: {verb} {len(res['deleted'])} branches, "
            f"remove {len(res['worktrees_removed'])} worktrees, keep {len(res['kept'])}"]
           if dry_run else
           [f"[PRUNE] deleted {len(res['deleted'])} branches, "
            f"removed {len(res['worktrees_removed'])} worktrees, keep {len(res['kept'])}"])
    if res["deleted"]:
        out.append("deleted: " + ", ".join(res["deleted"][:20]))
    if res["worktrees_removed"]:
        out.append("worktrees: " + ", ".join(res["worktrees_removed"][:20]))
    if res["kept"]:
        counts: Dict[str, int] = {}
        for k in res["kept"]:
            counts[k["reason"]] = counts.get(k["reason"], 0) + 1
        out.append("kept: " + ", ".join(f"{r}={n}" for r, n in sorted(counts.items())))
        out.append("kept branches: " + ", ".join(k["branch"] for k in res["kept"][:20]))
    return "\n".join(out)


def _verify_result(status: str, reasons: List[str]) -> Dict[str, Any]:
    if status == "PASS":
        line = "PASS"
    else:
        line = f"{status}: {'; '.join(reasons)}"
    line = line.replace("\n", " ").strip()
    return {
        "status": status,
        "reasons": reasons,
        "line": line,
        "ok": status == "PASS",
    }


def verify_worker(worker_id: Any) -> Dict[str, Any]:
    """Fail-closed checklist for worker patch verification."""
    meta: Dict[str, Any]
    if isinstance(worker_id, dict):
        meta = dict(worker_id)
        wid = str(meta.get("id") or "worker")
    else:
        wid = str(worker_id)
        meta_file = os.path.join(_s.WORKERS_DIR, f"{wid}.json")
        if os.path.exists(meta_file):
            try:
                with open(meta_file, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception as e:
                return _s._verify_result("FAIL", [f"failed to read worker metadata: {e}"])
        else:
            meta = {"id": wid}

    def _finish(res: Dict[str, Any]) -> Dict[str, Any]:
        if wid:
            with contextlib.suppress(Exception):
                w_meta: Dict[str, Any] = _s._load_worker(wid) or dict(meta)
                w_meta["verify"] = {"status": res["status"], "line": res["line"], "at": time.time()}
                _s._save_worker(w_meta)
        return res

    def _vr(status: str, reasons: List[str]) -> Dict[str, Any]:
        return _finish(_s._verify_result(status, reasons))  # A local of the same name would hide the global one.

    repo = meta.get("repo") or os.getcwd()
    base = meta.get("base") or "HEAD"
    patch_file = meta.get("patch_path") or os.path.join(_s.WORKERS_DIR, f"{wid}.patch")
    if not os.path.exists(patch_file) and os.path.isfile(wid):
        patch_file = wid

    if not os.path.exists(patch_file):
        return _vr("FAIL", [f"patch file not found: {patch_file}"])

    try:
        with open(patch_file, "r", encoding="utf-8", errors="replace") as f:
            patch_text = f.read()
    except Exception as e:
        return _vr("FAIL", [f"cannot read patch: {e}"])

    if not patch_text.strip():
        return _vr("FAIL", ["empty patch"])

    # 1) Patch applies (git apply --check)
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "apply", "--check", "--whitespace=nowarn", patch_file],
            capture_output=True, text=True, timeout=30
        )
        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip() or "git apply --check failed"
            return _vr("FAIL", [f"patch does not apply: {_s.one_line(err, 120)}"])
    except subprocess.TimeoutExpired:
        return _vr("FAIL", ["timeout running git apply --check"])
    except Exception as e:
        return _vr("FAIL", [f"git apply --check failed: {e}"])

    # Parse changed files, deleted lines, and added python lines
    changed_files: List[str] = []
    deleted_lines: List[str] = []
    added_py_lines: Dict[str, Set[int]] = {}
    current_file: Optional[str] = None
    current_new_line = 0

    def is_exec_line(s: str) -> bool:
        t = s.strip()
        if not t or t.startswith("#"):
            return False
        if t in ('"""', "'''", '):', ']:', '}', ']', ')'):
            return False
        return True

    for raw_line in patch_text.splitlines():
        if raw_line.startswith("diff --git "):
            parts = raw_line.split()
            if len(parts) >= 4 and parts[3].startswith("b/"):
                current_file = parts[3][2:]
                if current_file not in changed_files:
                    changed_files.append(current_file)
        elif raw_line.startswith("+++ b/"):
            current_file = raw_line[6:].strip()
            if current_file and current_file != "/dev/null" and current_file not in changed_files:
                changed_files.append(current_file)
        elif raw_line.startswith("@@ "):
            m = re.search(r"\+(\d+)(?:,(\d+))?", raw_line)
            if m:
                current_new_line = int(m.group(1))
        elif raw_line.startswith("+") and not raw_line.startswith("+++"):
            if current_file and current_file.endswith(".py"):
                if is_exec_line(raw_line[1:]):
                    added_py_lines.setdefault(current_file, set()).add(current_new_line)
            current_new_line += 1
        elif raw_line.startswith("-") and not raw_line.startswith("---"):
            deleted_lines.append(raw_line[1:])
        else:
            if not raw_line.startswith("\\"):
                current_new_line += 1

    fail_reasons: List[str] = []
    flag_reasons: List[str] = []

    # 4) Flag, never pass, if the patch deletes tests or removes assert lines
    for dl in deleted_lines:
        s = dl.strip()
        if re.search(r"^\s*assert\b", s) or "self.assert" in s:
            if "patch removes assert line" not in flag_reasons:
                flag_reasons.append("patch removes assert line")
        if re.search(r"^\s*def\s+test_", s) or re.search(r"^\s*class\s+Test", s):
            if "patch deletes test" not in flag_reasons:
                flag_reasons.append("patch deletes test")

    # 5) Flag files outside the brief's files when meta lists them
    brief_files = meta.get("files")
    if brief_files is not None:
        brief_set = {os.path.normpath(f) for f in brief_files}
        for cf in changed_files:
            if os.path.normpath(cf) not in brief_set:
                flag_reasons.append(f"file outside brief: {cf}")

    # Set up isolated worktree for compilation and test execution
    tmp_worktree = tempfile.mkdtemp(prefix="subway_verify_")
    worktree_created = False
    try:
        wt_cmd = subprocess.run(
            ["git", "-C", repo, "worktree", "add", "--detach", tmp_worktree, base],
            capture_output=True, text=True, timeout=30
        )
        if wt_cmd.returncode != 0:
            return _vr("FAIL", [f"failed to create temporary worktree: {_s.one_line(wt_cmd.stderr, 120)}"])
        worktree_created = True

        app_cmd = subprocess.run(
            ["git", "-C", tmp_worktree, "apply", "--whitespace=nowarn", patch_file],
            capture_output=True, text=True, timeout=30
        )
        if app_cmd.returncode != 0:
            return _vr("FAIL", [f"failed to apply patch in worktree: {_s.one_line(app_cmd.stderr, 120)}"])

        # 2) Every changed .py compiles and every changed .js passes node --check if node exists
        import py_compile
        for cf in changed_files:
            target_path = os.path.join(tmp_worktree, cf)
            if not os.path.exists(target_path):
                continue
            if cf.endswith(".py"):
                try:
                    py_compile.compile(target_path, doraise=True)
                except py_compile.PyCompileError as e:
                    fail_reasons.append(f"compilation error in {cf}: {e}")
            elif cf.endswith(".js") and (_node := node_bin()):
                nproc = subprocess.run([_node, "--check", target_path], capture_output=True, text=True, timeout=15)
                if nproc.returncode != 0:
                    fail_reasons.append(f"node --check failed for {cf}: {_s.one_line(nproc.stderr, 120)}")

        # Check JS imports in hud/*.js
        import glob
        hud_dir = os.path.join(tmp_worktree, "hud")
        if os.path.isdir(hud_dir):
            for js_file in sorted(glob.glob(os.path.join(hud_dir, "*.js"))):
                try:
                    with open(js_file, "r", encoding="utf-8", errors="replace") as f:
                        js_code = f.read()
                except Exception:
                    continue
                for m in re.finditer(r'import\s*\{([^}]+)\}\s*from\s*[\'"]\.\/([^\'"]+)[\'"]', js_code):
                    names_part = m.group(1)
                    target_rel = m.group(2)
                    target_name = os.path.basename(target_rel)
                    target_path = os.path.normpath(os.path.join(os.path.dirname(js_file), target_rel))
                    if not os.path.exists(target_path):
                        fail_reasons.append(f"{target_name} not found")
                        continue
                    try:
                        with open(target_path, "r", encoding="utf-8", errors="replace") as f:
                            tcode = f.read()
                    except Exception as e:
                        fail_reasons.append(f"cannot read {target_name}: {e}")
                        continue
                    exported: Set[str] = set()
                    for em in re.finditer(r'export\s+(?:async\s+)?(?:function\*?|const|let|var|class)\s+([a-zA-Z0-9_$]+)', tcode):
                        exported.add(em.group(1))
                    for eb in re.finditer(r'export\s*\{([^}]+)\}', tcode):
                        for item in eb.group(1).split(","):
                            item = item.split("//")[0].strip()
                            if item:
                                exported.add(item.split()[-1])
                    for item in names_part.split(","):
                        item = item.split("//")[0].strip()
                        if not item:
                            continue
                        imported_name = item.split()[0]
                        if imported_name not in exported:
                            fail_reasons.append(f"{target_name} doesn't export {imported_name}")

        if fail_reasons:
            return _vr("FAIL", fail_reasons)

        # 3) Both test suites run, and pass only if tests ran > 0, none failed, and the count is not lower than the base commit's
        test_suites = meta.get("test_suites") or ["tests.test_subway", "tests.test_budgets"]

        # Base commit test count
        base_cmd = [
            sys.executable, "-c",
            f"import unittest; suites={json.dumps(test_suites)}; s=unittest.TestSuite([unittest.defaultTestLoader.loadTestsFromName(t) for t in suites]); print(s.countTestCases())"
        ]
        base_proc = subprocess.run(base_cmd, cwd=repo, capture_output=True, text=True, timeout=30)
        base_count = int(base_proc.stdout.strip()) if (base_proc.returncode == 0 and base_proc.stdout.strip().isdigit()) else 0

        # Run test suites in worktree with stdlib trace
        runner_code = (
            "import sys, unittest, trace, json, os\n"
            f"test_suites = {json.dumps(test_suites)}\n"
            "loader = unittest.defaultTestLoader\n"
            "suite = unittest.TestSuite()\n"
            "for s in test_suites:\n"
            "    try:\n"
            "        suite.addTests(loader.loadTestsFromName(s))\n"
            "    except Exception as e:\n"
            "        print(json.dumps({'error': f'Failed loading {s}: {e}'}))\n"
            "        sys.exit(2)\n"
            "total_loaded = suite.countTestCases()\n"
            "tracer = trace.Trace(count=1, trace=0)\n"
            "runner = unittest.TextTestRunner(stream=open(os.devnull, 'w'), verbosity=0)\n"
            "res = tracer.runfunc(runner.run, suite)\n"
            "traced = tracer.results().counts\n"
            "executed = {}\n"
            "for (fname, lineno), cnt in traced.items():\n"
            "    if cnt > 0:\n"
            "        executed.setdefault(fname, []).append(lineno)\n"
            "print(json.dumps({\n"
            "    'tests_run': res.testsRun,\n"
            "    'failures': len(res.failures),\n"
            "    'errors': len(res.errors),\n"
            "    'total_loaded': total_loaded,\n"
            "    'was_successful': res.wasSuccessful(),\n"
            "    'executed': executed\n"
            "}))\n"
        )

        test_run = subprocess.run(
            [sys.executable, "-c", runner_code],
            cwd=tmp_worktree, capture_output=True, text=True, timeout=120
        )
        if test_run.returncode != 0:
            err = test_run.stderr.strip() or test_run.stdout.strip()
            return _vr("FAIL", [f"test runner crashed: {_s.one_line(err, 120)}"])

        try:
            test_data = json.loads(test_run.stdout.strip())
        except Exception as e:
            return _vr("FAIL", [f"invalid test runner output: {e}"])

        if "error" in test_data:
            return _vr("FAIL", [test_data["error"]])

        tests_run = test_data.get("tests_run", 0)
        failures = test_data.get("failures", 0)
        errors = test_data.get("errors", 0)
        successful = test_data.get("was_successful", False)

        if tests_run <= 0:
            fail_reasons.append("tests ran <= 0")
        if failures > 0 or errors > 0 or not successful:
            fail_reasons.append(f"tests failed ({failures} failures, {errors} errors)")
        if base_count > 0 and tests_run < base_count:
            fail_reasons.append(f"test count lower than base ({tests_run} < {base_count})")

        if fail_reasons:
            return _vr("FAIL", fail_reasons)

        # 6) Flag 'untested change' when changed Python lines never execute during tests
        executed_map = test_data.get("executed", {})
        for cf, added_lines in added_py_lines.items():
            full_cf = os.path.realpath(os.path.join(tmp_worktree, cf))
            exec_set: Set[int] = set()
            for fname, lnos in executed_map.items():
                if os.path.realpath(fname) == full_cf or fname.endswith("/" + cf) or fname == cf:
                    exec_set.update(lnos)
            untested = added_lines - exec_set
            if untested:
                flag_reasons.append(f"untested change in {cf} (lines {sorted(list(untested))[:5]})")

    except subprocess.TimeoutExpired:
        return _vr("FAIL", ["operation timed out during verification"])
    except Exception as e:
        return _vr("FAIL", [f"unexpected error: {e}"])
    finally:
        if worktree_created:
            subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", tmp_worktree], capture_output=True, timeout=30)
            shutil.rmtree(tmp_worktree, ignore_errors=True)

    if fail_reasons:
        return _vr("FAIL", fail_reasons)
    if flag_reasons:
        return _vr("FLAG", flag_reasons)
    return _vr("PASS", [])


def start_approved_workers() -> None:
    """Start approved workers that were waiting for a slot, oldest first."""
    waiting = [w for w in _s._all_workers() if w.get("status") == "pending_approval" and w.get("approved")]
    for w in sorted(waiting, key=lambda x: str(x.get("created_at") or "")):
        if _s._capacity_block(w):
            return
        _s._launch_worker(w["id"])


def _process_group_kwargs() -> Dict[str, Any]:
    """Return subprocess.Popen kwargs to isolate a child in its own process group."""
    if os.name != "nt":
        _ = getattr(os, "setsid", None)
        return {"start_new_session": True}
    return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}


def _terminate_process_tree(proc: Any) -> None:
    """Terminate a process and its entire process group/tree across POSIX and Windows."""
    pid = getattr(proc, "pid", proc) if not isinstance(proc, int) else proc
    if os.name == "nt":
        try:
            r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=5)
            if r.returncode != 0 and hasattr(proc, "kill"):
                proc.kill()
        except (OSError, subprocess.SubprocessError):
            if hasattr(proc, "kill"):
                with contextlib.suppress(OSError):
                    proc.kill()
    else:
        try:
            os.killpg(os.getpgid(int(pid)), signal.SIGKILL)
        except (OSError, AttributeError):
            if hasattr(proc, "kill"):
                with contextlib.suppress(OSError):
                    proc.kill()


def _is_computer_use_worker(meta: dict) -> bool:
    if "desktop" in (meta.get("capabilities") or []) or meta.get("apps") == "desktop":
        return True
    text = f"{meta.get('role') or ''}".lower()
    return bool(re.search(r"computer[- ]use|desktop", text))


def _launch_worker(worker_id: str) -> str:
    """Start a queued worker. Callers must have established that the user approved it."""
    with _s._state_lock("workers"):  # The transition is atomic, so a double click can't launch twice.
        meta = _s._load_worker(worker_id)
        if not meta:
            return f"Error: worker `{worker_id}` not found."
        if meta.get("status") != "pending_approval":
            return f"Worker `{worker_id}` is not pending approval (current status: {meta.get('status')})."
        if not meta.get("cmd"):
            return f"Error: no command stored for worker `{worker_id}`."
        for fpath, expected_hash in (meta.get("code_hashes") or {}).items():
            current_hash = _s._file_sha256(fpath) if os.path.exists(fpath) else None
            if current_hash != expected_hash:
                return f"Error: source file '{fpath}' has changed since worker was queued."
        blocked = _s._capacity_block(meta)
        if blocked:
            meta["approved"] = True  # The user said yes: it starts by itself when a slot opens.
            _s._save_worker(meta)
            return f"{blocked} It's approved, and will start by itself when a slot opens."
        meta["status"] = "launching"
        _s._save_worker(meta)  # Claim it now: a second approval sees "launching" and is refused.
    with contextlib.suppress(Exception):
        _s.sync_caffeinate()  # now that this worker counts as launching, stay-awake sees it
    # Worktree and git-state work can take longer than the lock's 10 s timeout, so it runs unlocked.
    # Holding the lock here let a second approval time out, proceed, and clobber the running record.
    if meta.get("isolate"):
        try:
            _s._prepare_worktree(meta)
        except (OSError, subprocess.SubprocessError) as exc:
            in_repo = subprocess.run(["git", "-C", str(meta.get("project_dir")), "rev-parse", "--is-inside-work-tree"],
                                     capture_output=True).returncode == 0
            if in_repo:
                meta["status"] = "pending_approval"
                _s._save_worker(meta)
                detail = (getattr(exc, "stderr", "") or "").strip().splitlines()
                msg = detail[-1] if detail else str(exc)
                return f"Error: couldn't create a worktree: {msg}"
            meta["isolate"] = False  # Not a git folder, so there's nothing to copy: it works in place.
        if meta.get("isolate") and meta.get("worktree"):
            path = meta["worktree"]
            proj = meta.get("project_dir") or ""
            dir_msg = f"\nYour working directory is your private worktree {path}; edit files only there."
            old_prompt = meta.get("prompt") if isinstance(meta.get("prompt"), str) else None
            if "prompt" in meta and isinstance(meta["prompt"], str) and dir_msg not in meta["prompt"]:
                meta["prompt"] = f"{meta['prompt']}{dir_msg}"
            if "cmd" in meta and isinstance(meta["cmd"], list):
                new_cmd = []
                for arg in meta["cmd"]:
                    if isinstance(arg, str):
                        new_arg = arg
                        if old_prompt and old_prompt in new_arg:
                            new_arg = new_arg.replace(old_prompt, meta["prompt"])
                        if proj and proj in new_arg:
                            new_arg = new_arg.replace(proj, path)
                        new_cmd.append(new_arg)
                    else:
                        new_cmd.append(arg)
                meta["cmd"] = new_cmd
    if not meta.get("isolate") and _s._worker_expected_to_edit(meta):
        try:
            git_state = _s._git_change_fingerprint(meta.get("project_dir") or _s.HOME)
            git_dirty_before = _s._git_dirty_paths(meta.get("project_dir") or _s.HOME)
        except (OSError, subprocess.SubprocessError) as exc:
            meta["status"] = "pending_approval"
            _s._save_worker(meta)
            return f"Error: couldn't record starting git state: {exc}"
        if git_state is not None:
            meta["git_state_before"] = git_state
            meta["git_dirty_before"] = git_dirty_before or []

    # Option A: do not wrap the outer agent CLI command in sandbox-exec;
    # keep meta["sandbox_policy"] so supervise.py configures the tool-level OS jail.
    spawn_env: Optional[Dict[str, str]] = _account_spawn_env(meta)
    _s._save_worker(meta)

    # A supervisor that dies leaves the worker reporting "supervisor disappeared before
    # reporting" with no evidence, because its stderr went to DEVNULL. Keep it in a file so
    # the cause is readable instead of guessed.
    sup_log = _s._supervisor_log_file(worker_id)
    with contextlib.suppress(OSError):
        _s._ensure_subway_dir()
        os.makedirs(os.path.dirname(sup_log), exist_ok=True)
    try:
        err_handle = open(sup_log, "ab", buffering=0)
    except OSError:
        err_handle = subprocess.DEVNULL
    lease_id = ""
    child_env = None
    if _is_computer_use_worker(meta):
        try:
            import vdisplay
            lease_id = "worker:" + worker_id
            vdisplay.acquire_lease(lease_id, 1440, 900)
            venv = vdisplay.display_env()
            if venv:
                child_env = dict(os.environ, **venv)
            else:
                vdisplay.release_lease(lease_id)
                lease_id = ""
        except Exception:
            lease_id = ""
    try:
        popen_kw = _process_group_kwargs()
        merged_env = dict(child_env) if child_env is not None else None
        if spawn_env is not None:
            if merged_env is None:
                merged_env = dict(spawn_env)
            else:
                merged_env.update(spawn_env)
        if merged_env is not None:
            popen_kw["env"] = merged_env
        proc = subprocess.Popen([sys.executable, os.path.abspath(_s.__file__), "__supervise", worker_id],
                                cwd=meta.get("project_dir") or _s.HOME, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=err_handle, **popen_kw)
    except OSError as exc:
        if lease_id:
            with contextlib.suppress(Exception):
                import vdisplay
                vdisplay.release_lease(lease_id)
        meta.update({"status": "failed", "report": f"Could not start supervisor: {exc}"})
        _s._save_worker(meta)
        if not meta.get("iteration_id"):
            _s.notify_desktop_event(f"worker_ended|{worker_id}|failed", "Subway",
                                 f"Worker {worker_id} failed to start: {exc}", route="workers")
        return f"Error spawning approved worker process: {exc}"
    close_fn = getattr(err_handle, "close", None)
    if callable(close_fn):
        with contextlib.suppress(Exception):
            close_fn()  # the child keeps its own descriptor
    def _reap(p=proc, lid=lease_id):
        p.wait()  # Reap the child, so no zombie lingers.
        if lid:
            with contextlib.suppress(Exception):
                import vdisplay
                vdisplay.release_lease(lid)
    threading.Thread(target=_reap, daemon=True).start()

    meta.update({"status": "running", "pid": proc.pid, "report": "",
                 "started_at": _dt.datetime.now().astimezone().isoformat()})
    _s._save_worker(meta)
    _s._thread_record(meta.get("thread_root") or _s._thread_root(meta), "started", worker_id, data={"pid": proc.pid})
    _s._broadcast_track_internal(
        f"[WORKER APPROVED & LAUNCHED] Worker `{worker_id}` [{meta.get('provider', '').upper()}] "
        f"(PID {proc.pid}) started for role: '{meta.get('role')}'",
        track=meta.get("track", "main"), station_id=worker_id)
    import sse_stream
    with contextlib.suppress(Exception):
        sse_stream.publish("worker", {"id": worker_id, "status": "running", "role": meta.get("role"), "provider": meta.get("provider")})
    return (f"[APPROVED & LAUNCHED] Worker `{worker_id}` [{meta.get('provider', '').upper()}] (PID {proc.pid}) is now running.\n"
            f"Live Log: `{meta.get('log_file')}`\n"
            f"Call watch_workers now and again: its permission requests come to this chat.")


def notify_if_still_waiting(key: str, message: str, still_waiting: Callable[[], bool], delay: float = 20.0,
                            route: str = "workers") -> None:
    """Alert only for what's really waiting on the user: most requests are answered or launched within seconds."""
    def later() -> None:
        time.sleep(delay)
        try:
            if still_waiting():
                _s.notify_desktop_event(key, "Subway", message, route=route)
        except Exception as exc:
            _s._log_notification_failure("waiting check", exc)
    threading.Thread(target=later, daemon=True).start()


def _active_subworkers(worker_id: str) -> List[str]:
    """Ids of queued or running workers that this worker started."""
    if not worker_id:
        return []
    active = []
    for fp in glob.glob(os.path.join(_s.WORKERS_DIR, "worker_*.json")):
        try:
            with open(fp, "r", encoding="utf-8") as f:
                child = json.load(f)
        except (ValueError, OSError):
            continue
        if (isinstance(child, dict) and worker_id in (child.get("launched_by"), child.get("parent_id")) and child.get("id") != worker_id
                and child.get("status") in _s._SUBWORKER_ACTIVE_STATES):
            active.append(str(child.get("id")))
    return sorted(active)


def _is_root_dir(path: str) -> bool:
    p = os.path.realpath(path or "")
    return p == os.path.dirname(p)  # "/" on POSIX, "C:\\" on Windows


def default_workdir() -> str:
    """Where a worker runs when no project_dir is given: the calling chat's folder.

    Chat apps that host Subway themselves (the Claude desktop app) start it with the filesystem
    root as cwd, and one process serves every chat, so the caller's own folder (from its session
    record) is the workspace, not the process cwd.
    """
    with contextlib.suppress(Exception):
        me = _s.detect_self() or {}
        c = str(me.get("cwd") or "")
        if me.get("via_app") and c and os.path.isdir(c):
            return os.path.realpath(c)
    return os.getcwd()


def t_spin_batch(role: str, prompt: str, input_glob: str, output_file: str, model: str = "", project_dir: str = "",
                 track: str = "main", timeout_seconds: int = 0, merge_prompt: str = "") -> str:
    """Queue a big job for a local model: split into chunks that fit, saved one at a time so it can resume."""
    if not role or not prompt or not input_glob or not output_file:
        return "Error: role, prompt, input_glob and output_file are required."
    cwd = os.path.realpath(os.path.expanduser(project_dir)) if project_dir else default_workdir()
    if not os.path.isdir(cwd):
        return f"[ERROR] project_dir does not exist: {project_dir or cwd}"
    if not project_dir and _is_root_dir(cwd):
        return ("[ERROR] No project folder: this chat app runs Subway from the filesystem root. "
                "Pass project_dir (the repo the worker should work in).")
    files = sorted(p for p in glob.glob(os.path.join(cwd, input_glob), recursive=True) if os.path.isfile(p))
    if not files:
        return f"Error: no files match '{input_glob}' in {cwd}."
    data = _s._source("local", 5.0).get("data") or {}
    if not data.get("running"):
        return "Error: Ollama isn't running."
    chosen = model or _s.choose_local_model(need_tools=False, data=data)
    if not chosen:
        return "[MEMORY GUARD] No installed local model fits in the memory that's free right now."
    ok, msg = _s.local_fit(chosen, data)
    if not ok:
        return f"[MEMORY GUARD] {msg}"
    out_path = output_file if os.path.isabs(output_file) else os.path.join(cwd, output_file)
    worker_id = f"worker_{uuid.uuid4().hex[:6]}"
    meta = {
        "id": worker_id, "kind": "batch", "role": role, "provider": "local", "model": chosen, "effort": "batch", "mode": "standard",
        "permission_mode": "ask", "capabilities": [], "skip_permissions": False, "budget": {"preflight": msg}, "track": track,
        "project_dir": cwd, "thread": "", "launched_by": _s._self_id(), "route": "Batch run on a local model, one chunk at a time.",
        "requested_by": _s._self_id() or os.environ.get("USER") or "user", "paid_by": "local",
        "usage": {"input": 0, "output": 0, "cache_read": 0}, "status": "pending_approval", "cmd": ["batch"],
        "timeout_seconds": int(timeout_seconds or 0), "pid": None, "exit_code": None,
        "created_at": _dt.datetime.now().astimezone().isoformat(), "completed_at": None, "prompt": prompt, "log_file": _s._log_file(worker_id),
        "report": "Awaiting user approval before launching.", "files": files, "output_file": out_path,
        "progress": {"files_done": 0, "files_total": len(files), "chunks_done": 0, "failed": 0},
        "merge_prompt": merge_prompt,
        "secret": secrets.token_hex(16),
    }
    launched_by_str = str(meta.get("launched_by") or "")
    meta["thread_root"] = _s._thread_root_for_caller(launched_by_str) or meta["id"]
    _s._save_worker(meta)
    _s._thread_record(str(meta["thread_root"]), "spawned", launched_by_str or "hud", worker_id, {
        "settings": _s._settings_snapshot(meta), "prompt_head": str(prompt or "")[:200],
        "approved_by": meta.get("approved_by", "")})
    _s._broadcast_track_internal(f"[PENDING APPROVAL] Batch `{worker_id}` queued ({role}, {len(files)} files, model {chosen}).", track=track, station_id="guard")
    return (f"[APPROVAL REQUIRED] Batch `{worker_id}` is queued in PENDING APPROVAL state.\n"
            f"- Files: {len(files)}\n- Model: **{chosen}** ({msg})\n- Results: `{out_path}`\n\n"
            f"Only your user can launch this. It resumes where it stopped if it's interrupted. They can approve it in the Live HUD, "
            f"run `subway approve {worker_id}`, or give you the approval code.")


def _chunks(text: str, size: int) -> List[str]:
    return [text[i:i + size] for i in range(0, len(text), size)] or [""]


def t_approve_worker(worker_id: str, approval_code: str = "") -> str:
    """Launch a pending worker, given the code only the user can see."""
    from network import peers as _peers
    if _peers.split_worker(worker_id):
        return _peers.remote_approve(worker_id, approval_code)
    if not _s.WORKER_ID_RE.match(worker_id or ""):
        return f"Error: worker `{worker_id}` not found."
    if not hmac.compare_digest((approval_code or "").strip().upper(), vars(_s)["approval_code"](worker_id)):
        return (f"[APPROVAL REFUSED] Worker `{worker_id}` needs the approval code shown to your user in the "
                f"Live HUD or by `subway workers`. Ask them for it, or ask them to approve it there.")
    _s._thread_record(_s._thread_root(_s._load_worker(worker_id) or {"id": worker_id}), "approved", worker_id,
                   data={"by": "approval code"})
    return _s._launch_worker(worker_id)


def t_stop_worker(worker_id: str, reason: str = "", cascade: bool = False) -> str:
    """Stop a running worker's process."""
    meta = _s._load_worker(worker_id)
    if not meta:
        return f"Error: worker `{worker_id}` not found."
    meta = _s._update_worker_status(meta)
    stop_reason = reason or "Stopped on request"
    is_running = meta.get("status") == "running"
    if not is_running and not cascade:
        return f"Worker `{worker_id}` is not running (current status: {meta.get('status')})."
    with _s._state_lock("workers"):
        fresh = _s._load_worker(worker_id) or meta
        if is_running:
            fresh["status"] = "stopping"
            fresh["stop_reason"] = stop_reason
        if cascade:
            fresh["chain_stopped"] = True
            fresh["then"] = []
        _s._save_worker(fresh)
        meta = fresh
    if is_running:
        _s._thread_record(meta.get("thread_root") or _s._thread_root(meta), "stopped", worker_id,
                       data={"reason": meta["stop_reason"]})
        with contextlib.suppress(OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
            if os.name == "nt" or sys.platform == "win32":
                _terminate_process_tree(int(meta["pid"]))
            elif hasattr(signal, "SIGTERM"):
                os.kill(int(meta["pid"]), signal.SIGTERM)  # The supervisor forwards it and records the result.
    cascaded_stopped = 0
    cascaded_rejected = 0
    for child in _s._all_workers():
        cid = child.get("id")
        if not cid or cid == worker_id:
            continue
        is_child = child.get("parent_id") == worker_id or (cascade and child.get("triggered_by") == worker_id)
        if not is_child:
            continue
        cstatus = child.get("status")
        if cstatus in ("running", "launching"):
            if cascade:
                _s.t_stop_worker(cid, reason=f"Parent worker `{worker_id}` stopped.", cascade=True)
            else:
                _s.t_stop_worker(cid, reason=f"Parent worker `{worker_id}` stopped.")
            cascaded_stopped += 1
        elif cascade and cstatus == "pending_approval":
            _s.t_reject_worker(cid, reason=f"Parent worker `{worker_id}` chain stopped.")
            cascaded_rejected += 1
    if is_running:
        _s._broadcast_track_internal(f"[WORKER STOPPED] Worker `{worker_id}` stop requested. Reason: {meta['stop_reason']}",
                                  track=meta.get("track", "main"), station_id="guard")
        if cascade:
            return (
                f"[STOPPING] Worker `{worker_id}` was told to stop "
                f"(chain cancelled; {cascaded_stopped} sub-worker(s) stopped, {cascaded_rejected} rejected)."
            )
        return f"[STOPPING] Worker `{worker_id}` was told to stop."
    _s._broadcast_track_internal(f"[CHAIN STOPPED] Worker `{worker_id}` chain cancelled. Reason: {stop_reason}",
                              track=meta.get("track", "main"), station_id="guard")
    return (
        f"Worker `{worker_id}` is not running (current status: {meta.get('status')}); "
        f"chain cancelled ({cascaded_stopped} sub-worker(s) stopped, {cascaded_rejected} rejected)."
    )


def t_reject_worker(worker_id: str, reason: str = "") -> str:
    """Reject a pending worker. A running worker is stopped instead of just being relabelled."""
    from network import peers as _peers
    if _peers.split_worker(worker_id):
        return _peers.remote_reject(worker_id, reason)
    meta = _s._load_worker(worker_id)
    if not meta:
        return f"Error: worker `{worker_id}` not found."
    meta = _s._update_worker_status(meta)
    status = meta.get("status")
    if status == "running":
        return _s.t_stop_worker(worker_id, reason)
    if status != "pending_approval":
        return f"Worker `{worker_id}` already finished (status: {status})."
    with _s._state_lock("workers"):
        meta["status"] = "rejected"
        meta["rejection_reason"] = reason or "Cancelled by user"
        _s._save_worker(meta)
    _s._thread_record(meta.get("thread_root") or _s._thread_root(meta), "rejected", worker_id,
                   data={"reason": meta["rejection_reason"]})
    _s._broadcast_track_internal(f"[WORKER REJECTED] Worker `{worker_id}` rejected. Reason: {meta['rejection_reason']}",
                              track=meta.get("track", "main"), station_id="guard")
    import sse_stream
    with contextlib.suppress(Exception):
        sse_stream.publish("worker", {"id": worker_id, "status": "rejected", "role": meta.get("role"), "provider": meta.get("provider")})
    return f"[REJECTED] Worker `{worker_id}` was rejected and cancelled."


def t_worker_unarchive(worker_id: str) -> str:
    """Restore an archived worker to the active workers dir."""
    if not _s.WORKER_ID_RE.match(worker_id or ""):
        return f"Error: invalid worker id `{worker_id}`."
    arch = _s._archive_dir()
    arch_json = os.path.join(arch, f"{worker_id}.json")
    if not os.path.exists(arch_json):
        return f"Error: worker `{worker_id}` is not in the archive."
    _s._ensure_subway_dir()
    os.makedirs(_s.WORKERS_DIR, exist_ok=True)
    moved = []
    # Move metadata and exit marker.
    for ext in (".json", ".exit"):
        src = os.path.join(arch, worker_id + ext)
        if os.path.exists(src):
            dst = os.path.join(_s.WORKERS_DIR, worker_id + ext)
            os.replace(src, dst)
            moved.append(ext.lstrip("."))
    # Restore log: gunzip back if compressed.
    gz_src = os.path.join(arch, worker_id + ".log.gz")
    log_src = os.path.join(arch, worker_id + ".log")
    log_dst = os.path.join(_s.WORKERS_DIR, worker_id + ".log")
    if os.path.exists(gz_src):
        tmp = log_dst + f".tmp.{os.getpid()}"
        try:
            with gzip.open(gz_src, "rb") as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.replace(tmp, log_dst)
            with contextlib.suppress(OSError):
                os.remove(gz_src)
            moved.append("log")
        except OSError:
            with contextlib.suppress(OSError):
                if os.path.exists(tmp):
                    os.remove(tmp)
            return f"Error: failed to restore compressed log for `{worker_id}`."
    elif os.path.exists(log_src):
        os.replace(log_src, log_dst)
        moved.append("log")
    _emit_thread_lifecycle_manifest(worker_id, "unarchive")
    return f"[UNARCHIVED] Worker `{worker_id}` restored to active workers ({', '.join(moved) or 'no files'})."


def _track_only_workers(known: Set[str]) -> Dict[str, str]:
    """Workers the ledger remembers but whose metadata is gone, so nothing silently disappears."""
    found: Dict[str, str] = {}
    for tf in glob.glob(os.path.join(_s.TRACKS_DIR, "*.jsonl")):
        with contextlib.suppress(OSError):
            with open(tf, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    for wid in re.findall(r"worker_[0-9a-f]{6}", line):
                        if wid not in known:
                            found[wid] = os.path.basename(tf)[:-6]
    return found


def _worker_detail(m: Dict[str, Any]) -> str:
    code = "n/a" if m.get("exit_code") is None else m.get("exit_code")
    out = [
        f"# Worker Detail: `{m['id']}`",
        f"- **Role**: {m.get('role')}",
        f"- **Provider**: {m.get('provider', '').upper()}",
        f"- **Mode**: {m.get('mode', 'standard').upper()}",
        f"- **Effort**: {m.get('effort', 'auto')}",
        f"- **Status**: [{m.get('status', 'unknown').upper()}]",
        *([f"- **Start note**: {m.get('start_note')}"] if m.get("start_note") else []),
        *([f"- **Reason**: {m.get('status_reason')}"] if m.get("status_reason") else []),
        f"- **Exit code**: {code}",
        f"- **PID**: {m.get('pid')}",
        f"- **Track**: {m.get('track')}",
        f"- **Directory**: `{m.get('project_dir')}`",
        f"- **Created At**: {m.get('created_at')}",
        f"- **Completed At**: {m.get('completed_at') or 'in progress'}",
        "",
        "## Task Prompt",
        f"> {_clip_prompt_summary(m.get('prompt') or '', max_chars=200)}",
        "",
        "## Output Log Tail",
    ]
    provider = str(m.get("provider") or "").lower()
    if provider == "pi":
        log_file = m.get("log_file")
        tail = ""
        if log_file and os.path.exists(log_file):
            try:
                with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
                # Parse JSONL and extract last few assistant texts / tool names
                lines = content.splitlines()
                snippets = []
                for line in reversed(lines):
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("{"):
                        try:
                            ev = json.loads(line)
                        except Exception:
                            continue
                        if ev.get("type") == "message_end":
                            msg = ev.get("message") or {}
                            if msg.get("role") == "assistant":
                                text_parts = []
                                c = msg.get("content")
                                if isinstance(c, str):
                                    text_parts.append(c)
                                elif isinstance(c, list):
                                    for item in c:
                                        if isinstance(item, dict):
                                            if item.get("type") == "text" and item.get("text"):
                                                text_parts.append(str(item.get("text")))
                                            elif item.get("text"):
                                                text_parts.append(str(item.get("text")))
                                if text_parts:
                                    t = "\n".join([p for p in text_parts if p]).strip()
                                    if t:
                                        snippets.append(t)
                                        if len(snippets) >= 5:
                                            break
                                        continue
                        # Also look for tool calls
                        if ev.get("type") in ("tool_call", "tool_call_end") or ev.get("tool"):
                            tool_name = ev.get("tool") or ev.get("name") or ev.get("toolName")
                            if tool_name:
                                snippets.append(f"[tool] {tool_name}")
                                if len(snippets) >= 5:
                                    break
                                continue
                    else:
                        # non-JSON line, might be useful
                        snippets.append(line)
                        if len(snippets) >= 5:
                            break
                if snippets:
                    tail = "\n\n".join(reversed(snippets))
            except Exception:
                tail = _s._log_tail(log_file, n=15)
        else:
            tail = _s._log_tail(log_file, n=15)
        if tail:
            tail = "\n".join(tail.splitlines()[-15:])
        if tail and len(tail) > 4000:
            tail = tail[-4000:]
        out.append(f"```text\n{tail}\n```" if tail else "*(no output yet)*")
        return "\n".join(out)
    tail = _s._log_tail(m.get("log_file"), n=15)
    if tail:
        tail = "\n".join(tail.splitlines()[-15:])
    if tail and len(tail) > 4000 and provider == "pi":  # extra safety
        tail = tail[-4000:]
    out.append(f"```text\n{tail}\n```" if tail else "*(no output yet)*")
    return "\n".join(out)


def worker_listing(track: str = "", show_codes: bool = False, all: bool = False) -> str:
    """Worker overview as a compact pipe table."""
    records = _s._all_workers(include_archive=all)
    if not all:
        records = [r for r in records if not r.get("archived")]
    all_known_ids = {r["id"] for r in records if "id" in r}
    if track:
        records = [r for r in records if (r.get("track") or "main") == track]
    orphan_logs = sorted(os.path.basename(p)[:-4] for p in glob.glob(os.path.join(_s.WORKERS_DIR, "worker_*.log"))
                         if os.path.basename(p)[:-4] not in all_known_ids)
    if track and track != "main":
        orphan_logs = []
    remembered = _s._track_only_workers(all_known_ids | set(orphan_logs))
    if track:
        remembered = {wid: tr for wid, tr in remembered.items() if (tr or "main") == track}
    if not records and not orphan_logs and not remembered:
        return "No workers have been spawned yet."

    records.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    if not all:
        n = int((_s._load_json("config.json") or {}).get("worker_status_rows", 15) or 15)
        selected = []
        selected_ids = set()
        for r in records[:n]:
            selected.append(r)
            selected_ids.add(r.get("id"))
        for r in records[n:]:
            st = str(r.get("status") or "").lower()
            if st in ("running", "pending_approval", "pending", "launching", "stopping"):
                if r.get("id") not in selected_ids:
                    selected.append(r)
                    selected_ids.add(r.get("id"))
        records = selected

    from core.tables import table, format_id, truncate_text, format_age, format_tokens_k

    cols = ["id", "prov", "model", "state", "tok_k", "age", "role", "note"]
    rows = []
    for r in records:
        tok = r.get("tokens") or (r.get("usage", {}).get("input", 0) + r.get("usage", {}).get("output", 0)) or 0
        wid = format_id(r.get("id", ""))
        prov = str(r.get("provider") or "").lower()
        model = str(r.get("model") or "")
        state = str(r.get("status") or "")
        tok_k = format_tokens_k(tok)
        age = format_age(r.get("created_at"))
        role = truncate_text(r.get("role") or "", 40)
        raw_note = r.get("start_note") or r.get("reason") or r.get("report") or r.get("error") or ""
        if (not raw_note or raw_note == "supervisor disappeared before reporting") and r.get("log_file") and os.path.exists(r.get("log_file")):
            with contextlib.suppress(OSError):
                with open(r.get("log_file"), "r", encoding="utf-8", errors="replace") as _lf:
                    _content = _lf.read().strip()
                    if _content:
                        raw_note = _content.splitlines()[-1]
        note = "" if state in ("running", "pending_approval") else truncate_text(raw_note, 100)
        rows.append([wid, prov, model, state, tok_k, age, role, note])
    for wid in orphan_logs:
        rows.append([format_id(wid), "", "", "log_only", "", "", "Log only, metadata deleted", ""])
    for wid, tr in sorted(remembered.items()):
        rows.append([format_id(wid), "", "", "track_only", "", "", truncate_text(f"Track {tr}", 40), ""])
    return table(f"workers {len(rows)}", cols, rows)


def estimate_workers(prompt: str) -> Dict[str, Any]:
    """How many workers a task can really use, from its breadth. One narrow task never needs a crowd."""
    text = (prompt or "").lower()
    named = len(re.findall(r"(?:^|\n)\s*(?:[-*]|\d+[.)])\s+\S", prompt or ""))  # Listed items.
    commas = text.count(",") + len(re.findall(r"\band\b", text))
    breadth = sum(1 for w in _s.BREADTH_WORDS if re.search(rf"\b{w}\b", text))
    deep = _s._has_any(text, _s.DEPTH_WORDS)
    count = 1
    if named >= 2:
        count = named
    elif deep or breadth:
        count = 1 + breadth + (1 if deep else 0) + min(commas, 8) // 2
    count = max(count, min(15, _s._scale_of(text) // 1000 + 1))
    limit = _s.capacity()["machine"]
    final = max(1, min(count, 15, limit))
    reason = f"{'Broad' if final > 1 else 'Narrow'} task: suggests {min(count, 15)} worker(s)."
    if final < min(count, 15):
        reason += f" This machine's limit is {limit} right now."
    return {"count": final, "reason": reason}


_ARCHIVE_DAY_CHOICES = {"off", 3, 7, 30, 60, 90, "3", "7", "30", "60", "90"}


def _archive_days(key: str) -> Optional[int]:
    """Return retention days for an archive config key, or None when off/invalid."""
    try:
        cfg = _s._load_json("config.json")
    except Exception:
        return None
    if not isinstance(cfg, dict):
        return None
    val = cfg.get(key, "off")
    if val in ("off", None, "", False):
        return None
    if val in _ARCHIVE_DAY_CHOICES:
        try:
            days = int(val)
            return days if days in (3, 7, 30, 60, 90) else None
        except (TypeError, ValueError):
            return None
    return None


_ARCHIVE_SETTING_KEYS = (("archive_compress_days", "compress"), ("archive_delete_days", "delete"))


def t_archive_settings(compress_days=None, delete_days=None, branch_days=None, action: str = "") -> str:
    """Read or set archive retention, or run maintenance now.

    These config keys were read by archive_maintain() but nothing could write them: no
    tool, no CLI, no endpoint, no UI. The retention feature existed and was unreachable.
    """
    cfg = _s._load_json("config.json")
    if not isinstance(cfg, dict):
        cfg = {}
    current = {
        "compress_days": cfg.get("archive_compress_days", "off"),
        "delete_days": cfg.get("archive_delete_days", "off"),
        "branch_days": cfg.get("archive_branch_days", "off"),
    }
    if str(action or "").strip().lower() in ("maintain", "run", "now"):
        stats = archive_maintain()
        return (f"[ARCHIVE] Maintenance ran: compressed {stats.get('compressed', 0)}, "
                f"deleted {stats.get('deleted', 0)}.")
    supplied = compress_days is not None or delete_days is not None or branch_days is not None
    if not supplied:
        return (f"[ARCHIVE] Compress archived workers after {current['compress_days']} days; "
                f"delete after {current['delete_days']} days; "
                f"delete finished worker branches after {current['branch_days']} days. "
                f"Set with compress_days/delete_days/branch_days: one of off, 3, 7, 30, 60, 90. "
                f"action='maintain' runs it now.")

    def norm(value, label):
        if value is None:
            return None, ""
        text = str(value).strip().lower()
        if text in ("off", "none", "0", "false", ""):
            return "off", ""
        if text.isdigit() and int(text) in (3, 7, 30, 60, 90):
            return int(text), ""
        return None, f"Error: {label} must be off, 3, 7, 30, 60 or 90 (got '{value}')."

    new_compress, err = norm(compress_days, "compress_days")
    if err:
        return err
    new_delete, err = norm(delete_days, "delete_days")
    if err:
        return err
    new_branch, err = norm(branch_days, "branch_days")
    if err:
        return err
    if new_compress is not None:
        cfg["archive_compress_days"] = new_compress
    if new_delete is not None:
        cfg["archive_delete_days"] = new_delete
    if new_branch is not None:
        cfg["archive_branch_days"] = new_branch
    _s._save_json("config.json", cfg)
    return (f"[ARCHIVE] Compress archived workers after {cfg.get('archive_compress_days', 'off')} days; "
            f"delete after {cfg.get('archive_delete_days', 'off')} days; "
            f"delete finished worker branches after {cfg.get('archive_branch_days', 'off')} days.")


WAKE_POLICIES = ("all", "outcomes", "failures", "off")


def t_wake_settings(chat_id: str = "", policy: str = "") -> str:
    """Read or set wake-up event policies (all, outcomes, failures, off)."""
    cfg = _s._load_json("config.json")
    if not isinstance(cfg, dict):
        cfg = {}
    default_policy = cfg.get("wake_events", "all")
    if default_policy not in WAKE_POLICIES:
        default_policy = "all"

    cid = str(chat_id or "").strip()
    pol = str(policy or "").strip().lower()

    if pol and pol not in WAKE_POLICIES:
        return f"Error: policy must be one of {', '.join(WAKE_POLICIES)} (got '{policy}')."

    if cid:
        ts = _s._load_json("thread_settings.json")
        if not isinstance(ts, dict):
            ts = {}
        if pol:
            entry = ts.get(cid)
            entry = dict(entry) if isinstance(entry, dict) else {}
            entry["wake_events"] = pol
            ts[cid] = entry
            _s._save_json("thread_settings.json", ts)
            chat_policy = pol
        else:
            entry = ts.get(cid)
            val = entry.get("wake_events") if isinstance(entry, dict) else None
            chat_policy = str(val).strip().lower() if val in WAKE_POLICIES else default_policy
        return f"[WAKE] Default wake-ups: {default_policy}; {cid}: {chat_policy}."

    if pol:
        cfg["wake_events"] = pol
        _s._save_json("config.json", cfg)
        return f"[WAKE] Default wake-ups: {pol}."

    return f"[WAKE] Default wake-ups: {default_policy}."


def archive_maintain() -> Dict[str, int]:
    """Compress/delete old archived workers per config. Never touches active workers."""
    compress_days = _archive_days("archive_compress_days")
    delete_days = _archive_days("archive_delete_days")
    branch_days = _archive_days("archive_branch_days")
    stats = {"compressed": 0, "deleted": 0}
    if compress_days is None and delete_days is None and branch_days is None:
        return stats
    arch = _s._archive_dir()
    if branch_days is not None:
        repos = set()
        all_fps = []
        if os.path.isdir(arch):
            all_fps.extend(glob.glob(os.path.join(arch, "worker_*.json")))
        if hasattr(_s, "WORKERS_DIR") and os.path.isdir(_s.WORKERS_DIR):
            all_fps.extend(glob.glob(os.path.join(_s.WORKERS_DIR, "worker_*.json")))
        for fp in all_fps:
            meta = _s._load_json(fp)
            if isinstance(meta, dict) and meta.get("repo"):
                repo_path = str(meta["repo"])
                if os.path.isdir(repo_path):
                    repos.add(repo_path)
        branches_deleted = 0
        for repo in sorted(repos):
            res = prune_worker_branches(repo, days=branch_days, dry_run=False)
            if isinstance(res, dict) and "deleted" in res:
                branches_deleted += len(res["deleted"])
        stats["branches_deleted"] = branches_deleted
    if not os.path.isdir(arch):
        return stats
    now = time.time()
    for fp in glob.glob(os.path.join(arch, "worker_*.json")):
        worker_id = os.path.basename(fp)[:-5]
        if not _s.WORKER_ID_RE.match(worker_id):
            continue
        try:
            age = now - os.path.getmtime(fp)
        except OSError:
            continue
        # Deletion takes precedence: if past delete threshold, remove all artifacts.
        if delete_days is not None and age >= delete_days * 86400:
            for ext in (".json", ".exit", ".log", ".log.gz"):
                path = os.path.join(arch, worker_id + ext)
                with contextlib.suppress(OSError):
                    if os.path.exists(path):
                        os.remove(path)
            stats["deleted"] += 1
            continue
        if compress_days is not None and age >= compress_days * 86400:
            log_path = os.path.join(arch, worker_id + ".log")
            gz_path = os.path.join(arch, worker_id + ".log.gz")
            if os.path.exists(log_path) and not os.path.exists(gz_path):
                tmp = gz_path + f".tmp.{os.getpid()}"
                try:
                    with open(log_path, "rb") as src, gzip.open(tmp, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    os.replace(tmp, gz_path)
                    with contextlib.suppress(OSError):
                        os.remove(log_path)
                    stats["compressed"] += 1
                except OSError:
                    with contextlib.suppress(OSError):
                        if os.path.exists(tmp):
                            os.remove(tmp)
            elif os.path.exists(log_path) and os.path.exists(gz_path):
                # Idempotent cleanup: compressed form exists, drop plain log.
                with contextlib.suppress(OSError):
                    os.remove(log_path)
    return stats


def archive_history() -> str:
    """Move finished workers aside. Nothing is deleted, so worker_status can still find them."""
    archive_maintain()
    os.makedirs(_s._archive_dir(), exist_ok=True)
    moved = 0
    for w in _s._all_workers():
        if w.get("status") in _s.ACTIVE_WORKER_STATES:
            continue
        for src in (_s._worker_file(w["id"]), _s._exit_file(w["id"]), _s._log_file(w["id"])):
            if os.path.exists(src):
                os.replace(src, os.path.join(_s._archive_dir(), os.path.basename(src)))
        moved += 1
    return f"Archived {moved} past worker sessions."


def _emit_thread_lifecycle_manifest(target_thread, action, reason="", archived_at=None, thread_id=None):
    """Emit a thread_lifecycle manifest event for a worker/thread transition.

    Best-effort only: manifest failures must never break the caller.
    """
    try:
        import manifest.envelope as _env
        import manifest.store as _mstore
        tid = str(thread_id or target_thread or "main")
        block = {
            "type": "thread_lifecycle",
            "target_thread": str(target_thread),
            "action": str(action),
            "reason": str(reason or ""),
            "archived_at": archived_at,
        }
        ev = _env.make_envelope(
            thread=tid,
            provider="subway",
            origin="subway",
            role="subway",
            block=block,
            actor={"kind": "station", "id": str(target_thread or "main"), "verified": True},
        )
        _mstore.append_event(tid, ev, base_dir=getattr(_s, "SUBWAY_DIR", None))
    except Exception:
        pass


def t_worker_archive(worker_id: str) -> str:
    """Move a single finished worker's files from active workers to the archive."""
    if not _s.WORKER_ID_RE.match(worker_id or ""):
        return f"Error: invalid worker id `{worker_id}`."
    meta = _s._load_worker(worker_id)
    if meta is None:
        arch = _s._archive_dir()
        if os.path.exists(os.path.join(arch, f"{worker_id}.json")):
            return f"[ARCHIVED] Worker `{worker_id}` is already in the archive."
        return f"Error: worker `{worker_id}` not found."
    if (meta.get("status") or "") in _s.ACTIVE_WORKER_STATES:
        return f"Refused: worker `{worker_id}` is active ({meta.get('status')}); stop it before archiving."
    os.makedirs(_s._archive_dir(), exist_ok=True)
    moved = []
    for ext in (".json", ".exit", ".log", ".log.gz"):
        src = os.path.join(_s.WORKERS_DIR, worker_id + ext)
        if os.path.exists(src):
            dst = os.path.join(_s._archive_dir(), worker_id + ext)
            os.replace(src, dst)
            moved.append(ext.lstrip("."))
    if not moved:
        # Idempotent: metadata existed but files may already be gone; check archive.
        if os.path.exists(os.path.join(_s._archive_dir(), f"{worker_id}.json")):
            return f"[ARCHIVED] Worker `{worker_id}` is already in the archive."
        return f"Error: no files found to archive for worker `{worker_id}`."
    _emit_thread_lifecycle_manifest(worker_id, "archive", archived_at=time.time())
    return f"[ARCHIVED] Worker `{worker_id}` moved to archive ({', '.join(moved)})."


def pending_worker_pings(chat: str, consume: bool = True) -> List[str]:
    """Workers launched by chat that finished, failed, or stopped and haven't been reported yet.

    consume=False peeks without marking them sent. The background notifier peeks
    (it can only push notifications/message, which many clients ignore); the MCP
    tool-result path consumes, because that text is guaranteed to reach the model.
    Without this split the notifier silently ate every ping and no chat ever saw one.
    """
    lines: List[str] = []
    if not chat:
        return lines
    with _s._state_lock("worker_pings"):
        sent = _s._load_json("worker_pings.json")
        updated = False
        for w in _s._all_workers(include_archive=True):
            if w.get("launched_by") != chat:
                continue
            if w.get("status") in _s.ACTIVE_WORKER_STATES:
                continue
            wid = w.get("id")
            if not wid or wid in sent:
                continue
            status = w.get("status") or "completed"
            role = w.get("role") or "worker"
            reason = w.get("reason") or w.get("report") or ""
            if len(str(reason)) > 160 or "\n" in str(reason):
                rpath = os.path.join(_s.SUBWAY_DIR, "reports", f"{wid}.md")
                if not os.path.exists(rpath):  # written at finish (report and reason); don't clobber it
                    with contextlib.suppress(Exception):
                        from workers.outcomes import write_report_file
                        write_report_file(w)
                reason = f"{_s.one_line(str(reason), 160)} (full: ~/{os.path.basename(_s.SUBWAY_DIR)}/reports/{wid}.md)"
            reason_str = f": {reason}" if reason else ""
            prefix = "[URGENT] " if w.get("priority") == "urgent" else ""
            lines.append(f"{prefix}[WORKER] {wid} ({role}) {status}{reason_str}")
            if consume:
                sent[wid] = time.time()
                updated = True
        if updated:
            _s._save_json("worker_pings.json", sent)
    return lines


def _worker_ping_loop() -> None:
    """Notify clients when a launched worker finishes, fails, or stops.

    Woken by the OS when a worker record changes (fswatch), not a 1 s poll; each line is
    pushed once per process, since the peek (consume=False) would otherwise resend it."""
    from system.fswatch import DirWatch
    os.makedirs(_s.WORKERS_DIR, exist_ok=True)
    watch = DirWatch(_s.WORKERS_DIR)
    shown: set = set()
    while True:
        try:
            cid = _s._self_id()
            if cid:
                for line in _s.pending_worker_pings(cid, consume=False):
                    if line in shown:
                        continue
                    if len(shown) > 500:
                        shown.clear()
                    shown.add(line)
                    _s.send({"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": line}})
        except Exception:
            pass
        watch.wait(60.0)
