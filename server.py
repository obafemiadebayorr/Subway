#!/usr/bin/env python3
"""Subway: an on-demand, multi-window context transit system for AI coding agents.

Connects Antigravity, Claude Code, OpenCode (terminal), and any MCP-compatible agent.
Named after a subway transit system: jump between windows, lines, and stations on demand
without serial numbers or full re-reading penalties.

Features:
  1. Multi-Client Support:
     - Claude Code (~/.claude/projects/ & ~/.claude/sessions/)
     - Antigravity (~/.gemini/antigravity/brain/ & conversation_summaries.db)
     - OpenCode (~/.local/share/opencode/opencode.db)
  2. Quote / Anchor Search: search across any agent chat by exact words or code snippet.
  3. Incremental Stations / Watermarks: since="last", since="bridge -N" syncs only the delta.
  4. Decision & Rationale Extraction: mode="decisions" extracts instructions, plans,
     architectural choices, and execution commitments.
  5. Touch Manifest: auto-detects and lists all project files referenced or changed.
  6. Sticky Station Aliases: tag_chat("claude-main") so you don't need IDs.
  7. Cross-Agent Mailbox: send_note / check_notes for inter-agent handoffs.

Data sources (read-only):
  * Claude Code:  ~/.claude/projects/*/*.jsonl, ~/.claude/sessions/*.json
  * Antigravity:  ~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl
                  & conversation_summaries.db
  * OpenCode:     ~/.local/share/opencode/opencode.db
  * GitHub Copilot: ~/.copilot/session-state/*/events.jsonl and VS Code User chatSessions/*.jsonl
Writes:
  * ~/.subway/ (aliases, checkpoints, note inboxes, leases, tracks, workers, HUD token)
  * ~/.config/opencode/agents/ (generated @alias stubs, marked <!-- subway-auto-stub -->)
"""
from __future__ import annotations

import sys as _relay_sys
if __name__ == "__main__" and _relay_sys.argv[1:2] in ([], ["--stdio"]):
    from mcp import relay as _mcp_relay  # stdlib-only; decides before any heavy import
    if _mcp_relay.enabled():
        _relay_sys.exit(_mcp_relay.main())

from system import win_console as _win_console
_win_console.install()  # Windows without a console: children start hidden, no pop-up windows

import atexit
import importlib
from core import subway_home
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

VERSION = "1.4.5"
if os.environ.get("_SUBWAY_SANDBOX_INITIALIZED") == "1":
    os.environ.pop("SUBWAY_HUD_NO_OPEN", None)
HOME = os.path.expanduser("~")
CLAUDE_DIR = os.environ.get("SUBWAY_CLAUDE_DIR", os.path.join(HOME, ".claude"))
CLAUDE_JSON = os.environ.get("SUBWAY_CLAUDE_JSON", os.path.join(HOME, ".claude.json"))
AGY_DIR = os.environ.get("SUBWAY_AGY_DIR", os.path.join(HOME, ".gemini", "antigravity"))
def _default_opencode_dir() -> str:
    posix_dir = os.path.join(HOME, ".local", "share", "opencode")
    if os.name == "nt" and not os.path.exists(posix_dir):
        localappdata = os.environ.get("LOCALAPPDATA", "").strip()
        if localappdata:
            return os.path.join(localappdata, "opencode")
    return posix_dir


def _default_opencode_agents_dir() -> str:
    posix_dir = os.path.join(HOME, ".config", "opencode", "agents")
    if os.name == "nt" and not os.path.exists(posix_dir):
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            return os.path.join(appdata, "opencode", "agents")
    return posix_dir


OPENCODE_DIR = os.environ.get("SUBWAY_OPENCODE_DIR", _default_opencode_dir())
OPENCODE_AGENTS_DIR = os.environ.get("SUBWAY_OPENCODE_AGENTS_DIR", _default_opencode_agents_dir())
COPILOT_DIR = os.environ.get("SUBWAY_COPILOT_DIR", os.path.join(HOME, ".copilot"))
def _discover_pi_dir() -> str:
    """The agent dir the running pi actually uses.

    pi's docs name ~/.pi/agent, but that is only the OSS default: DeepAI Code runs pi
    with PI_CODING_AGENT_DIR pointing at ~/.deepai-code/userdata/<app>/pi/<app>. Code
    that assumed the default silently read and wrote nothing there (settings, sessions
    and extensions were all affected). Resolved by env override, then the relocated
    userdata dir, then the OSS default.
    """
    for var in ("SUBWAY_PI_DIR", "PI_CODING_AGENT_DIR"):
        override = os.environ.get(var, "").strip()
        if override:
            return os.path.expanduser(override)
    try:
        candidates = sorted(glob.glob(os.path.join(HOME, ".deepai-code", "userdata", "*", "pi", "*")))
    except Exception:
        candidates = []
    for cand in candidates:
        if os.path.isfile(os.path.join(cand, "settings.json")) or os.path.isfile(os.path.join(cand, "models.json")):
            return cand
    return os.path.join(HOME, ".pi", "agent")


PI_DIR = _discover_pi_dir()
SUBWAY_DIR = subway_home.subway_dir()
LOCKS_FILE = os.path.join(SUBWAY_DIR, "locks.json")
WORKERS_DIR = os.path.join(SUBWAY_DIR, "workers")
TRACKS_DIR = os.path.join(SUBWAY_DIR, "tracks")
QUOTAS_FILE = os.path.join(SUBWAY_DIR, "quotas.json")
# Legacy `hud/` (classic `/classic` UI) retired; hud_next is served at `/`.
# `HUD_DIR`/`HUD_FILE` are kept (aliased to hud_next) so existing references don't crash on import.
HUD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hud_next")
HUD_FILE = os.path.join(HUD_DIR, "index.html")
HUD_HOST = os.environ.get("SUBWAY_HOST") or "127.0.0.1"
HUD_PORT = int(os.environ.get("SUBWAY_HUD_PORT", "7890"))

DEFAULT_MAX_CHARS = 30000
MAX_THOUGHT_CHARS = 1200
_WORKER_READING_RULE = "Never read a file over 400 lines whole; grep for what you need, then read line ranges."
_EDIT_WORKER_RULE = "Make the edits early, before two thirds of your cap. Edit workers that finish with no file changes are marked failed."
_ORCHESTRATOR_RULES = (
    "Subway orchestrator rules (apply to this lead task):\n"
    "- Your FIRST tool calls MUST be spin_worker calls to spawn sub-workers; you are an orchestrator and MUST NOT attempt to do the whole task or write final target files directly.\n"
    "- Delegate, don't do it all yourself: split analysis and investigation into parallel wave-1 sub-workers via spin_worker (passing capabilities=['files:read', 'terminal:safe', 'mcp'] or ['files:read', 'files:write', 'terminal:safe'] as needed).\n"
    "- Multi-wave execution: after launching wave 1, end your turn; you are woken with their reports. Then spin wave-2 builders and reviewers with exact file/line briefs from wave-1 findings. Never call await_worker, or poll worker_status/hud_status/read_track/collect_reports.\n"
    "- Waves that depend on each other or merge results: launch them all at once with spin(topology=\"chain\"|\"bus\"|\"tree\"|\"hybrid\", nodes=[...], links=[{from, to}]); each node starts when its upstreams complete and gets their reports.\n"
    "- Use diverse models: route sub-workers across antigravity (gemini-4-carbon-low/medium), opencode and pi; never use pools below shed_at_pct (20%).\n"
    "- Several reads or Subway calls in a row: do them in one run_script call (Code Mode) instead of many tool calls.\n"
    "- If a sub-worker or test fails, immediately spin a fixer sub-worker automatically without waiting for user input."
)
_WORKER_STANDING_RULES = """SUBWAY STANDING RULES
Never read a file over 400 lines whole; grep for what you need, then read line ranges. For a Python symbol, read_symbol(file, symbol) first; lock(action="claim_symbol", filepath=..., symbol=...) before editing it, and only fall back to lock(action="claim") when the change truly spans a whole file. Change only what the task asks.
Handle applicable edge cases: missing/corrupt inputs; claude, antigravity, opencode, copilot, local, custom; ask, auto_safe, auto_approve; isolated and in-place workers; silent providers.
On retry, reroute, or copy, preserve max_tokens, max_seconds, budgets, privacy, permissions, and launcher. Use the worker's own identity for its records.
For concurrency, use existing atomic-write helpers and state locks. Never log or print secrets.
Guard macOS, Linux, and Windows paths with existence checks. Keep HUD fields correct when empty, loading, or stale, including phone width.
Tests: use a temporary SUBWAY_DIR and patch/restore every touched *_DIR and home path; never touch real home state, network, or agent CLIs.
Clear module caches and restore env/patches. Do not sleep for timing; use threading.Event or timed joins. Test real functions, not reimplemented logic.
Run the full suite twice; tests must pass in any order."""


from core.store import (ttl_cached, log, clip, one_line, fmt_ts, sort_key_ts)


from chat_readers import _opencode_timestamp


# --------------------------------------------------------------------------
# File extraction & touch tracking
# --------------------------------------------------------------------------

from models.heuristics import FILE_PATH_RE  # noqa: E402


from chat_readers import extract_files_from_text


# --------------------------------------------------------------------------
# Stations & Checkpoints (~/.subway/)
# --------------------------------------------------------------------------

from core.store import (_ensure_subway_dir, _state_lock, _write_json_atomic, _load_json, _save_json)


from chat_readers import (slugify_topic, load_aliases)


from models.heuristics import ALIAS_RE, _STUB_MARKER, _STUB_SYNC_INTERVAL  # noqa: E402
# Stub-sync mutable state; rebound as server._last_stub_sync by chat_readers.aliases (keep here).
_last_stub_sync = 0.0


from core.store import _write_if_changed


from chat_readers import (_sync_opencode_agent_stubs, save_alias, _checkpoint_key, get_checkpoints, record_checkpoint, to_exchanges, render_exchange)


# Comprehensive decision & intent heuristics
from models.heuristics import DECISION_PATTERNS, DECISION_RE  # noqa: E402


from chat_readers import (render_decisions, extract_highlights, render_chat)


# --------------------------------------------------------------------------
# Provider 1: Claude Code
# --------------------------------------------------------------------------

_claude_meta_cache: Dict[str, Tuple[Tuple[float, int], Dict[str, Any]]] = {}


from chat_readers import (claude_open_sessions, _read_tail, _read_head, _claude_is_human, claude_parse_lines, claude_files, claude_meta, _claude_read_full, claude_read, SegmentInfo, opencode_read_segments, agy_read_segments, claude_read_segments, chat_segments_info, chat_turns, _agy_db, _agy_transcript_path, _workspace_name, _workspace_paths, agy_list, _strip_user_request, agy_read, _opencode_db, opencode_list, opencode_read, _copilot_session_store, _copilot_worker_index, _copilot_open_sessions, _copilot_current_session, _copilot_int, _copilot_usage_checkpoint, _copilot_session_usage, _copilot_cli_meta, _vscode_user_dirs, _vscode_workspace_project, _vscode_chat_files, _vscode_patch_path, _vscode_set_path, _vscode_chat_state, _vscode_response_text, _vscode_request_model, _vscode_chat_data, _vscode_transcript_path, _timestamp_seconds, _vscode_transcript_latest_timestamp, _vscode_chat_meta, _copilot_agent_host_ids, copilot_list, pi_files, pi_meta, pi_turns, pi_list)


from models.heuristics import _SECRET_PATTERN  # noqa: E402

from chat_readers import (_redact_secrets, _last_tool_line, copilot_read_segments, pi_read_segments, cursor_list, cursor_read, cursor_read_segments, grok_list, grok_read, grok_read_segments, vibe_list, vibe_read, vibe_read_segments, codex_list, codex_read, codex_read_segments, devin_list, devin_read, devin_read_segments)


from usage import _copilot_tokens_for_session


# --------------------------------------------------------------------------
# Multi-Window Registry & Resolution — extracted
# --------------------------------------------------------------------------

from chat_readers import (  # noqa: E402
    _detect_self_uncached, _detected_chat, _id_matches, _newest,
    _project_names, _self_id, _short_id, all_chats, detect_self, resolve,
)
from registry import (  # noqa: E402
    _SELF_TTL, _chat_is_in_worker_worktree, _is_authorized_worker,
    _orig_self_id, _worker_chat_session_ids,
)

# Live self cache; rebound by chat_readers.dispatch via server._self_cache (keep here).
_self_cache = (0.0, None)

# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------

from chat_readers import _get_last_entry_preview


from cli_tools import t_list_chats


from chat_readers import _file_may_contain


from chat.agent import t_agent_chat
from cli_tools import (t_search_chat, t_tag_chat, t_read_chat, t_send_note, t_check_notes, t_whoami, t_reply_note, t_fastmail_status)
from cli_tools.chats import t_split_compaction
from mail.broadcast import t_ask_room
from mail.postmail import (t_mail_post, t_mail_list, t_mail_ack, t_mail_cancel, t_mail_edit, t_post_mail, t_list_mail, t_edit_mail, t_cancel_mail, list_mail_items, evaluate_mail_items, recover_interrupted_mail)


# --------------------------------------------------------------------------
# Dynamic Binary Discovery (extracted)
# --------------------------------------------------------------------------
from system.binary_discovery import (
    find_agy_binary,
    find_claude_binary,
    find_copilot_binary,
    find_codex_binary,
    find_cursor_binary,
    find_devin_binary,
    find_opencode_binary,
    find_pi_binary,
    find_qwen_binary,
)

# ---- Feature B: Live Workspace Guard & Shared Tracks — extracted to guard.py (3/7) ----

from security.guard import (  # noqa: E402
    _ALERTS_TRACK, DESTRUCTIVE_RE, _broadcast_track_internal, _canon_path,
    _clean_locks, _clean_track, _file_sha, _git_head, _track_file,
    _writes_subway_state, hook_guard, load_locks, read_track_entries,
    save_locks, t_broadcast_track, t_claim_file, t_join_track, t_list_locks,
    t_read_track, t_release_file, t_signoff_file,
)
from cli_tools.symbols import t_claim_symbol, t_read_symbol, t_read_outline
from threads.state import t_set_principal
from chat.composer_context import t_context_slice, t_project_files, t_thread_export


def t_list_lanes(project: str = "") -> str:
    """List release lanes for a project as a markdown table."""
    import workers.lanes as _lanes

    p = (project or "").strip() or os.environ.get("SUBWAY_PROJECT_DIR") or os.getcwd()
    try:
        rows = _lanes.status(p)
        data = _lanes.load(p)
        lim = _lanes.limit()
        rec = _lanes.recommend(p)
    except ValueError as exc:
        return f"Error: {exc}"
    default_name = data.get("default") or ""
    lines = [
        "| Name | Role | Branch | Ahead | Dirty | Frozen | Worktree |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        name = f"{r['name']} *" if r["name"] == default_name else r["name"]
        lines.append(
            f"| {name} | {r.get('role', '')} | {r.get('branch', '')} | "
            f"{r.get('ahead_main', 0)} | {'yes' if r.get('dirty') else 'no'} | "
            f"{'yes' if r.get('frozen') else 'no'} | {r.get('worktree', '')} |"
        )
    lines.append(
        f"\nDefault: {default_name or '(none)'} | Limit: {lim['limit']} "
        f"(Recommended: {rec['recommended']} — {rec['reason']})"
    )
    return "\n".join(lines)


def _emit_lane_ship_manifest(lane, action, gate_status="pass", version=None, thread_id="main"):
    """Emit a lane/ship manifest event, never raising exceptions."""
    try:
        from manifest.envelope import make_envelope
        from manifest.store import append_event

        tid = str(thread_id or "main")
        block = {
            "type": "lane_ship",
            "lane": str(lane),
            "action": str(action),
            "gate_status": str(gate_status),
            "version": version,
        }
        ev = make_envelope(
            thread=tid,
            provider="subway",
            origin="subway",
            role="subway",
            block=block,
            actor={"kind": "station", "id": tid, "verified": True},
        )
        append_event(tid, ev, base_dir=SUBWAY_DIR)
    except Exception:
        pass


def t_lane(
    action: str,
    name: str = "",
    branch: str = "",
    base: str = "",
    role: str = "dev",
    force: bool = False,
    frozen: bool = True,
    project: str = "",
) -> str:
    """Manage release lanes (create, remove, default, freeze, ensure, get)."""
    import workers.lanes as _lanes

    p = (project or "").strip() or os.environ.get("SUBWAY_PROJECT_DIR") or os.getcwd()
    act = (action or "").strip().lower()
    try:
        if act == "create":
            res = _lanes.create(p, name, branch=branch or None, base=base or None, role=role or "dev")
            _emit_lane_ship_manifest(res.get("name") or name, "create", gate_status="pass")
            return f"Created lane '{res['name']}' on branch '{res['branch']}' at {res['worktree']}."
        if act == "switch":
            # Some callers/workflows use switch as an action
            _emit_lane_ship_manifest(name, "switch", gate_status="pass")
            return f"Switched to lane '{name}'."
        if act == "remove":
            res = _lanes.remove(p, name, force=bool(force))
            return f"Removed lane '{res['name']}' (branch '{res.get('branch', '')}' kept)."
        if act == "default":
            d = _lanes.set_default(p, name)
            if d:
                _emit_lane_ship_manifest(name, "switch", gate_status="pass")
            return f"Default lane set to '{d}'." if d else "Default lane cleared."
        if act == "freeze":
            res = _lanes.set_frozen(p, name, bool(frozen))
            return f"Lane '{res['name']}' frozen={res['frozen']}."
        if act == "ensure":
            res = _lanes.ensure_worktree(p, name)
            return f"Lane '{res['name']}' worktree ready at {res['worktree']}."
        if act == "get":
            res = _lanes.get(p, name)
            return json.dumps(res) if res else f"No lane '{name}'."
        return f"Error: Unknown lane action '{action}'."
    except ValueError as exc:
        return f"Error: {exc}"


def t_ship_lane(lane: str, dry_run: bool = True, run_tests: bool = True) -> str:
    """Run the read-only ship preflight for a release lane."""
    import workers.lanes as _lanes

    if not bool(dry_run):
        return "Outward steps run from the HUD Ship card (1.3.9 Phase 2)."
    name = (lane or "").strip()
    if not name:
        return "Error: lane is required."
    p = os.environ.get("SUBWAY_PROJECT_DIR") or os.getcwd()
    try:
        res = _lanes.get(p, name)
    except ValueError as exc:
        return f"Error: {exc}"
    if not res:
        return f"No lane '{name}'."
    worktree = res.get("worktree") or ""
    if not worktree:
        return f"Error: Lane '{name}' has no worktree."
    from landing import ship_preflight as _preflight

    result = _preflight.run(worktree, run_tests=bool(run_tests))
    ok = bool(result.get("ok", True))
    gate_status = "pass" if ok else "fail"
    _emit_lane_ship_manifest(name, "preflight", gate_status=gate_status)

    lines = []
    for c in result.get("checks", []):
        mark = "PASS" if c.get("ok") else "FAIL"
        label = c.get("label") or c.get("id") or "check"
        lines.append(f"{mark} {label}: {c.get('detail', '')}")
    return "\n".join(lines)


from worker_supervision.code_items import _extract_code_item, outline

# --------------------------------------------------------------------------
# Automated Worker Spawner & Delegation
# --------------------------------------------------------------------------

WORKER_ID_RE = re.compile(r"^worker_[0-9a-f]{6}$")
VALID_CAPABILITIES = {"files:read", "files:write", "terminal:safe", "terminal:full", "browser", "mcp", "subagents", "desktop", "stores:read"}
from models.local import LADDER, effort_levels, resolve_effort, _claude_efforts  # noqa: E402
VALID_EFFORTS = LADDER
ACTIVE_WORKER_STATES = ("pending_approval", "launching", "running", "stopping")
DEFAULT_WORKER_TIMEOUT = 3600


from workers import (_archive_dir, _worker_file, _exit_file, _log_file, _load_worker, _save_worker, _strftime, _pid_alive, _log_tail, _job_type, _is_read_only_prompt, _worker_expected_to_edit, _git_change_fingerprint, _git_status_entries, _git_dirty_paths)


def live_worker_id() -> str:
    """Return SUBWAY_WORKER_ID from os.environ only if that worker is active and its pid (if any) is alive."""
    wid = os.environ.get("SUBWAY_WORKER_ID", "").strip()
    if not wid:
        return ""
    meta = _load_worker(wid)
    if not isinstance(meta, dict):
        return ""
    status = str(meta.get("status") or "").strip().lower()
    active_states = set(ACTIVE_WORKER_STATES) | {"running", "starting", "claimed", "assigned", "active"}
    if status not in active_states:
        return ""
    pid = meta.get("pid")
    if pid not in (None, ""):
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            return ""
        if pid_int <= 0 or not _pid_alive(pid_int):
            return ""
    return wid


_HEADLESS_DENIAL_RE = re.compile(r'required the "([\w:.\-]+)" permission that headless mode cannot prompt for')


from workers import (_headless_permission_denial, _settle_worker_result, _determine_outcome, _record_read_guard_hit, _record_worker_stat, record_worker_outcome, load_routing_weights)


from models.local import _load_model_stats


from workers import (_matches_job_type, _update_worker_status, _all_workers, wait_for_worker)
from workers import _record_activity_spun, _record_activity_finished, get_worker_activity


from system.caffeinate import (sync_caffeinate, _stop_caffeinate)


from threads.log import _WORD_CACHE, _SCALE_RE  # noqa: E402

from workers import _has_any  # noqa: E402
from worker_supervision import classify_mcp_tool  # noqa: E402  (Roadmap 4a: publish/delete always asks)


from workers import (_scale_of, estimate_complexity)


# Section 4/7: threadlog (worker spawner helpers + thread recording state) — extracted/verified.
from threads.log import (  # noqa: E402
    BULK_WORDS, DEFAULT_MODELS, PRIVATE_WORDS, ROLE_SKILLS, TASK_SKILLS, TIER_STRENGTH,
)


from models.local import load_custom_providers
from models.benchmarks import benchmark_axis_strengths, benchmark_costs, benchmark_strengths, refresh_benchmarks


_discovery_lock = threading.Lock()
_discovery_refreshing: Set[str] = set()
_discovery_threads: Dict[str, threading.Thread] = {}


from models.local import (_refresh_discovery_background, _model_metadata, _antigravity_models, _opencode_models, _local_models, _claude_models, _cursor_models, _devin_models, _pi_models, pi_agent_dir, pi_env)


COPILOT_CLI_MODELS_FILE = "copilot_cli_models.json"
COPILOT_CLI_MODEL_EXPIRY = 7 * 86400.0  # 7 days


from models.local import (_load_copilot_cli_models, _save_copilot_cli_models, record_copilot_cli_refused, record_copilot_cli_accepted, is_copilot_cli_refused, _copilot_models, _catalog_stamp, _discovered_model_ids, _validate_model_for_provider)


_LOCAL_OPENCODE_PROVIDERS = {"ollama", "lmstudio", "llama.cpp", "local"}


from usage import (_opencode_free_exhausted_models, _is_opencode_model_exhausted)


from models.local import (model_catalog, _model_catalog, set_model_rankings, DynamicModelCatalog, load_discovered_models, save_discovered_models, get_edge_endpoints, _discover_edge_models)


from workers import (_skill_for, _pool_left)


from usage import _parse_reset_seconds


from models.local import (_mark_model_bad, _mark_model_stall_cooldown, _clear_model_stall_cooldown, _match_bad_entry, _model_is_bad, _resolve_agy_model)


from workers import (route_task, t_routing_weights)


from cli_tools import t_estimate_complexity
from skills import t_list_skills, t_borrow_skill


from workers import (_safe_prompt, _worker_command)


PERMISSION_MODES = {
    "ask": "Approve everything",
    "auto_safe": "Auto-approve safe commands",
    "auto_approve": "Auto-approve everything",
}
_MODE_ALIASES = {"standard": "ask", "dangerously_skip": "auto_approve"}


from security.permissions import get_permission_mode


from usage import (chat_tokens_used, _provider_5h_tokens, get_compaction)


COMPACT_AT_DEFAULT = 300000  # Every turn re-reads the whole context, so a big context costs on every turn.


from usage import (compact_at_tokens, _claude_settings_file, _sync_claude_autocompact, set_compaction, chat_context_usage, compaction_threshold_pct, compaction_threshold, is_compaction_quiet, compact_focus_line, compact_opencode_workers, compaction_notice, request_chat_compaction, pending_compaction_requests, clear_compaction_requests, _chat_budget_cfg, chat_budget_for, chat_budget_rows, set_budget, set_chat_budget, budget_state)

from usage.glue import _provider_5h_cache

from usage import (_cached_provider_5h_tokens, _newest_claude_transcript_tokens, budget_rows, budget_ping_notice, _provider_budget_reset, enforce_budgets, BUDGET_WINDOWS, DEFAULT_BUDGET_WINDOW, budget_window, split_scope, scope_provider, budget_limit, switch_at_pct, account_order, ordered_accounts, budget_scope_used)

from security.permissions import (set_permission_mode, get_terminal_mode, set_terminal_mode, get_protected_commands, get_protected_exceptions, thread_permission_rows)


AGY_SAFE_COMMANDS = ["ls", "cat", "head", "tail", "wc", "grep", "rg", "find", "mkdir", "git status", "git diff", "git log",
                     "git grep", "git show", "git blame", "git ls-files",
                     "pytest", "npm test", "python3 -m pytest", "python3 -m unittest", "python3 --version",
                     "/usr/bin/python3 -m unittest", "/usr/bin/python3 --version"]
# Copilot matches shell rules on the command name only (plus git/gh subcommands), so "python3 -m unittest" can't
# be scoped; these are allowed only together with --sandbox.
COPILOT_SANDBOXED_COMMANDS = ["python3", "/usr/bin/python3"]
PERMISSION_WAIT = 1800


from security.permissions import approval_code


from core.store import _file_sha256



_TRIGGER_STEP_FIELDS = {"role", "prompt", "provider", "model", "when", "include", "other_provider", "max_tokens", "verdict", "then", "capabilities", "effort", "unit", "code", "max_seconds", "max_tool_calls", "timeout_seconds", "budget_session_pct", "budget_weekly_pct", "permission_mode"}
_TRIGGER_WHEN = ("completed", "failed", "always", "approved", "rejected")
_TRIGGER_EFFORTS = ("auto",) + tuple(LADDER)
_TRIGGER_INCLUDE = ("patch", "report", "both", "none")
_REVIEW_PROMPT = ("Read-only review. Do not edit any file and use no tools. Reply with the first line APPROVE or REJECT: <reason>, "
                  "then at most 4 lines. Approve only if the patch does the TASK below, nothing else, and would not break "
                  "existing behaviour. Anything the TASK asks for is not scope creep.")

_TASK_RULES_OPENERS = ("Work only in this repo", "Private repo copy")


from worker_supervision import _reviewer_task_text


_REVIEW_DIFF_LIMIT = 60000


from worker_supervision import (_capture_in_place_review_diff, _parse_trigger_steps, _review_trigger_step, _resolve_review_step)


_PERMISSION_RANK = {"ask": 0, "auto_safe": 1, "auto_approve": 2}


from workers import (_lineage_parent, _inherit_from_parent)


from threads.log import _THREAD_PARENT, WORKER_RAM  # noqa: E402 — thread recording (section 4/7)

from hub_tools import t_hub_servers, t_hub_tools, t_hub_call  # noqa: E402
from code_mode import t_run_script, TOOL_SPEC as _RUN_SCRIPT_SPEC  # noqa: E402 — R29 Code Mode
from workers import (_thread_parent, _thread_record, _thread_finished, _thread_root, _thread_root_for_caller, _settings_snapshot, t_spin_worker)  # noqa: E402
from workers.concurrency import (run_concurrent, t_run_concurrent)


from workers import (capacity, _capacity_block, _git, _worktree_base, _prepare_worktree, _fallback_copilot_acp)


OPENCODE_WATCHDOG_TIMEOUT = 120


from workers import (_collect_worktree, _repo_has_uncommitted_changes, _supervisor_log_file, _verify_result, verify_worker, start_approved_workers, _launch_worker)


from security.permissions import (_perm_dir, _perm_file, _pending_permissions)


from hud_server import _hud_port


from core.store import _escape_xml


from hud_server.lifecycle import _notification_log_lock


from hud_server import (_log_notification_failure, _run_notification_command)


from core.store import _find_executable


from hud_server import _send_desktop_notification


from workers import notify_if_still_waiting


from hud_server import notify_desktop_event


from security.permissions import (_command_writes, _large_file_read_denial, _packet_reread_denial, _read_target, _readonly_terminal_denial, _terminal_command, request_permission)


def await_permission(rid: str, wait: int = PERMISSION_WAIT, stop: Optional[Callable[[], bool]] = None) -> str:
    """Block until the user answers. No answer means no: a worker never proceeds by default."""
    deadline = time.time() + wait
    while time.time() < deadline:
        if stop and stop():
            _answer_permission(rid, "deny", "worker stopped")
            return "deny"
        with contextlib.suppress(OSError, ValueError):
            with open(_perm_file(rid), "r", encoding="utf-8") as f:
                rec = json.load(f)
            if rec.get("status") != "pending":
                return str(rec.get("decision") or "deny")
        rem = min(1.0, max(0.05, deadline - time.time()))
        try:
            wait_for_activity(timeout=rem)
        except Exception:
            time.sleep(rem)
    _answer_permission(rid, "deny", "timeout")
    return "deny"


from security.permissions import _answer_permission


from cli_tools import t_answer_permission


from security.permissions import (permission_text, wait_for_activity)


from cli_tools import (t_permission_requests, t_watch_workers, _terminals_dir, terminal_sharing_enabled, set_terminal_sharing, _tidy_terminals, t_list_terminals, t_read_terminal, t_search_terminal)


_last_capture_thread: Optional[threading.Thread] = None


from cli_tools import (_capture_hook_output, t_run_terminal)


from worker_supervision import (stream_activity, _agy_rules, _claude_resume, _agy_resume, _check_lead_tool_gate)


from usage import (_add_usage, _copilot_fresh_input, _normalise_copilot_worker_record, _check_cap, _resume_reuses_cache, _quota_error_event_text)


from worker_supervision import (_pump_plain, _pump_pi, _pump_cursor, _pump_codex, _pump_grok, _pump_qwen, _pump_kiro, _pump_kimi, _pump_vibe, _pump_apple, _pump_claude, _pump_agy, _process_copilot_event)


from chat_readers import parse_copilot_jsonl


from worker_supervision import (_pump_copilot, _run_triggers, t_on_worker_done, doctor_mode, doctor_budget_mode, doctor_budget_tokens, doctor_budget_ceiling, worker_doctor_mode, doctor_budget_for, should_doctor, pick_doctor_model, doctor_brief, queue_failure_doctor, maybe_queue_failure_doctor)

from workers.iteration import t_spin_iteration, t_stop_iteration


DEFAULT_STALL_TIMEOUT = 120.0

from usage.glue import QUOTA_ERROR_PATTERNS


from usage import check_quota_error


from worker_supervision import (get_stall_timeout, _worker_stall_timeout, _process_cpu_time, _file_activity_signature, _copilot_has_open_tool_execution, _worker_folder_activity, _opencode_worker_session_activity, _worker_activity_signals, _collect_worker_activity_signals)


_SUBWORKER_ACTIVE_STATES = ("pending", "pending_approval", "launching", "running", "stopping")


from workers import _active_subworkers


from worker_supervision import (_update_worker_activity, _worker_is_stalled, _poll_opencode_worker_retry, _reroute_cost_rank)


from cli_tools import _ping_launcher


from worker_supervision import (_handle_worker_exhaustion_or_stall, supervise_worker)
from worker_supervision import (_originating_chat_for_worker, _wake_worker_milestone)


from workers import (t_spin_batch, _chunks)


from models.local import run_batch


from chat_readers import _opencode_api


from usage import _opencode_session_tokens


from workers.topology import spin as t_spin
from workers.acp_pump import _opencode_progress_guard, _pump_opencode  # noqa: F401


def run_permit_server(worker_id: str) -> int:
    """Thin wrapper: the implementation lives in permissions.py."""
    from security.permissions import run_permit_server as _impl
    return _impl(worker_id)


from workers import (t_approve_worker, t_stop_worker, t_reject_worker, _track_only_workers, _worker_detail, worker_listing, archive_history, t_worker_archive, t_worker_unarchive, t_archive_settings, t_wake_settings)
from workers.spawn import t_prune_branches
from landing.resolver import t_list_conflicts, t_resolve_conflict
from chat.branches import t_chat_branch, t_land_chat


from cli_tools import (t_worker_status, t_collect_reports, t_instruct_worker, t_await_worker)


BREADTH_WORDS = ["compare", "across", "survey", "every", "all", "each", "audit", "landscape", "versus", "vs"]
DEPTH_WORDS = ["research", "investigate", "deep dive", "analyze", "analyse", "benchmark", "review"]


from workers import estimate_workers


from cli_tools import (t_spin_swarm, t_escalate_worker)


# --------------------------------------------------------------------------
# Feature B.2: Real Usage Sources & Budget Guard
#
# Every number here comes from the tool that owns it. When a tool doesn't report
# a value it stays None and the HUD says so: an estimate is never shown as a limit.
#
#   Antigravity  local language server, RetrieveUserQuotaSummary (per-pool limits)
#   Claude Code  `claude -p /usage`, which keeps its own login and costs no tokens,
#                falling back to the cache Claude Code writes to ~/.claude.json
#   OpenCode     its SQLite database (real tokens, per message). It reports no limits.
# --------------------------------------------------------------------------

from usage.glue import (
    LIVE_SECONDS, APPLICATIONS_DIRS, FIVE_H, SEVEN_D,
    _usage, _usage_lock, _viewer_seen, _RESET_RE,
    _ledger_files, _ledger_cache, _usage_tails,
    GB, _ollama_caps, _ollama_details, _BPW,
    SOURCE_DEADLINE, _SOURCES, _SHARED_SOURCES,
    _source_pool, _source_in_flight, _source_in_flight_lock,
    _other_sessions_cache, _other_sessions_refreshing, _other_sessions_refresh_lock,
    _KIMI_TOKEN_DIR, _last_low_limit_check, _limit_checked,
)

from usage import _parse_ts


# ---- Antigravity ----------------------------------------------------------

from chat_readers import (_agy_hubs, _agy_rpc)


from usage import _fetch_agy_limits


# ---- Claude Code ----------------------------------------------------------

from usage import (_parse_reset_text, _parse_usage_text, _fetch_claude_live, _read_claude_json, _fetch_claude_cached)


# ---- Real token counts ----------------------------------------------------

from usage import _window_totals


from usage import _scan_ledger


from usage import (_parse_claude_usage, _fetch_claude_tokens, _parse_agy_usage, _fetch_agy_tokens, _fetch_opencode_usage, _pi_usage, pi_theos, token_history)
# ---- Local LLMs -----------------------------------------------------------

from models.local import (_ollama_base, _ollama, memory_snapshot, local_profile)


from models.local import (_estimate_local_model_bytes, _fetch_local, local_room, local_fit, choose_local_model, _unload_local, _wait_for_memory, local_capacity)


# ---- Source registry ------------------------------------------------------

from usage import (_run_source_task, _fallback_source_record, _refresh_source, _source, _sampler_loop)


# ---- Detection ------------------------------------------------------------

from hud_server import (_config_has_subway, _subway_sessions, _app_installed)


from core.store import _home


from hud_server import (detect_clients, _window, _state_of)


from hud_server import (_other_sessions, _other_sessions_for_hud, _source_record_age, _other_sessions_uncached, _claude_view, _agy_view)


from usage import _copilot_cli_usage


from chat_readers import _copilot_raw

from hud_server import _copilot_view

from usage import (_kimi_token, _KimiUsageError, _kimi_raw)

from hud_server import (_kimi_view, _opencode_view, _local_view, _pi_view, discover_connected_providers)


from usage import (load_quotas, _select_pool)


from usage import (low_limit_notice, _fmt_reset, check_budget_preflight)


from cli_tools import (t_quota_status, t_set_quota)


# --------------------------------------------------------------------------
# Feature C: Live Station Board HUD (Dashboard & HTTP Server)
# --------------------------------------------------------------------------

from models.local import get_models_track


from usage import get_exhausted_models


from chat_readers import get_chat_context


from hud_server import _compile_hud_data


from hud_server.lifecycle import _hud_cache_lock, _hud_cache


from hud_server import (mark_hud_cache_stale, _bg_refresh_hud, get_hud_data, t_hud_status)


def t_app_action(app_id: str, action: str = "run", title: str = "", date: str = "", notes: str = "", list_name: str = "", script: str = "", foreground: bool = False, uri: str = "", restart: bool = False) -> str:
    """Run a gated action on a connected/discovered local app via app_connectors.run_action."""
    from hud_server import app_connectors
    res = app_connectors.run_action(
        app_id=app_id, action=action, script=script, title=title, date=date, notes=notes, list_name=list_name, foreground=foreground,
        uri=uri, restart=restart,
    )
    try:
        __import__("workers.steps", fromlist=["audit"]).audit(
            "app",
            f"{app_id}/{action}",
            ok=not (isinstance(res, dict) and res.get("error")),
            note=str((res or {}).get("error") or "") if isinstance(res, dict) else "",
        )
    except Exception:
        pass
    return json.dumps(res)


_POLL_GUARD_CACHE: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
_POLL_GUARD_LOCK = threading.Lock()
POLL_GUARD_TOOLS = frozenset({"worker_status", "hud_status", "read_track", "collect_reports"})


def poll_guard_check(tool_name: str, target: str, output: str, sig_text: Optional[str] = None) -> str:
    """Repeat status/report polls are cheap: an unchanged result from the same caller for the
    same target collapses to one line, and after poll_guard_limit identical calls in a row
    refuses, pointing the caller at await_worker. A real change always returns the full output.
    Pass sig_text to compare on content that excludes purely cosmetic fields (e.g. a live clock)."""
    caller_id = _self_id() if callable(_self_id) else "unknown"
    key = (caller_id, tool_name, target or "")
    sig = hashlib.sha256((sig_text if sig_text is not None else (output or "")).encode("utf-8", "replace")).hexdigest()
    cfg = _load_json("config.json") or {}
    limit = int(cfg.get("poll_guard_limit", 3) or 0)
    with _POLL_GUARD_LOCK:
        entry = _POLL_GUARD_CACHE.get(key)
        if entry is None or entry.get("sig") != sig:
            _POLL_GUARD_CACHE[key] = {"sig": sig, "repeats": 0, "ts_iso": fmt_ts(time.time())}
            return output
        entry["repeats"] = int(entry.get("repeats") or 0) + 1
        if limit and entry["repeats"] >= limit:
            return (f"[poll guard] {tool_name}({target or ''}) unchanged for {entry['repeats']} calls in a row. "
                     "Stop polling: wait with await_worker instead.")
        return f"no change since {entry.get('ts_iso', 'unknown')}."


from hud_server.lifecycle import _hud_token_cache


from hud_server import (hud_token, _hud_url, _hud_probe, _autostart_hud, _editors, _host_editor, _cli_path, _has_extension)


from hud_server.lifecycle import EDITOR_HINT


from hud_server import (_find_editor_cli, _open_hud, t_start_hud, t_restart_hud, t_run_server)


from hud_server.lifecycle import MAX_BODY_BYTES


from hud_server import SubwayHUDHandler




from hud_server import SubwayHUDServer


from hud_server.lifecycle import _hud_server_instance, _sampler_running, _hud_opened_on_use, _hud_open_lock, _hud_open_thread


from hud_server import start_hud_server

from system.live_reload import (check_and_reload, _server as _lr_server, _last_reload_error)
from providers.copilot_inline import t_copilot_inline


# --- first-run onboarding: t_subway(list) returns use-when hints (minimal, owned edit) ---
_ONBOARDING_USE_WHEN = {
    "read_chat": "Catch up on another agent; use mode=\"decisions\" first, since=\"last\" for deltas.",
    "search_chat": "Find a chat/topic without UUIDs; use quote= to jump to an exact point.",
    "list_chats": "Discover active lines/stations across agents and recent sessions.",
    "tag_chat": "Pin a chat to an @alias so others can address it by name.",
    "claim_file": "Lease a file BEFORE editing to avoid multi-agent collisions.",
    "lock": "Lease a file (claim) or one function (claim_symbol) BEFORE editing, so agents don't collide.",
    "claim_symbol": "Lease one function so others can edit the rest of the file.",
    "set_principal": "Hand a thread's principal baton to another chat, with its leases and notes.",
    "read_symbol": "Read one function or class (and optionally its callers) instead of a whole file.",
    "read_outline": "List a file's classes and functions with line ranges, not the bodies.",
    "project_files": "Find files in the project by name for the composer's @ mentions.",
    "context_slice": "Build a token-capped context slice of files and threads for a prompt.",
    "thread_export": "Export a whole thread (ledger, workers, patches) as Markdown or JSON.",
    "split_compaction": "Show, propose, spin, park, or continue (as a live chat) compaction-split highlights for a chat.",
    "send_note": "Leave a dispatch/mailbox note for another agent window.",
    "reply_note": "Reply to a fast mail message; marks the original replied.",
    "fastmail_status": "Show fast mail outbox/inbox states.",
    "ask_room": "Ask the room: broadcast a question and collect replies.",
    "check_notes": "Read and clear dispatches left for this agent window.",
    "spin_worker": "Delegate an isolated task to a worker; keep scope small and spec exact.",
    "escalate_worker": "Escalate when a worker struggles, stalls, or needs a stronger model/route.",
    "instruct_worker": "Steer a running worker mid-run with new guidance or constraints.",
    "on_worker_done": "Register follow-up actions; chain dependent work with then=.",
    "quota_status": "Check spend/quota before big runs to avoid surprise exhaustion.",
    "estimate_complexity": "Get routing/effort advice before choosing model or delegation shape.",
    "broadcast_track": "Share a decision on a track with files/decisions for the fleet.",
    "collect_reports": "Gather completed worker reports; wait=True to block for results.",
    "prune_branches": "List or delete finished worker branches and worktrees (dry run first).",
    "list_conflicts": "Landing overlaps kept for a resolver (worker branch vs HEAD).",
    "chat_branch": "Give this chat its own branch and worktree so other chats can't overwrite its edits.",
    "land_chat": "Land this chat's branch (3-way merge; overlaps go to the Landing view).",
    "resolve_conflict": "Queue an isolated resolver worker for one landing overlap.",
    "spin": "Run a multi-node delegation graph when one worker is not enough; prefer spin_worker for single tasks.",
    "subway": "Call any Subway tool by name, including reloaded ones; start with tool='list' to browse the catalog.",
    "chat.agent": "Hold a threaded dialogue with another agent, or collect consensus votes on a shared track.",
    "worker_archive": "Archive one finished worker when clearing the HUD; prefer archive_history for all at once.",
    "worker_unarchive": "Restore one archived worker when you need its record or log queryable again.",
    "archive_settings": "Set retention for archived workers, or run cleanup now; active workers are never touched.",
    "list_skills": "Discover skills this station can lend before borrowing one; filter by query or line.",
    "borrow_skill": "Borrow a skill's instructions to follow it here, without installing anything locally.",
    "railyard": "Browse the provider feature registry when you need a thin index of skills, agents, or MCP.",
    "use_feature": "Learn how to invoke a registry feature natively, or get its portable fallback text.",
    "wake_status": "Check whether this Mac can wake for network access before queueing overnight work.",
    "wake_queue": "Queue work to run when this Mac wakes, or list, drain, and remove what is waiting.",
    "wake_settings": "Set which wake-up events notify you: all, outcomes only, failures only, or off.",
    "whoami": "Confirm your active station ID and line before addressing other stations.",
    "list_lanes": "List a project's release lanes as a table before choosing one to ship.",
    "lane": "Manage release lanes: create, freeze, or set the default before shipping.",
    "ship_lane": "Run the read-only ship preflight (tests, version, changelog) before releasing a lane.",
    "fetch_file": "Copy a file from a linked station to here when you need it locally; prefer remote_view first.",
    "send_file": "Copy a local file to a linked station that allows sends; overwrites need overwrite=true.",
    "remote_write": "Write a file on your own linked station, optionally guarded by a base_sha lock.",
    "remote_exec": "Run a shell command on your own linked station when local access is not enough.",
    "station_term": "Run a command via a linked station's terminal API and wait for its full output.",
    "remote_test": "Run a test command on your own linked station without touching local state.",
    "tool_search": "Find a Subway tool by keywords or exact name; prefer run_script call('subway', tool='list').",
    "run_terminal": "Run a command in a user-opted-in editor terminal; refuses terminals without opt-in.",
    "hub_call": "Call another agent's MCP tool through Subway; workers need it granted via spin_worker.",
    "run_script": "Batch several Subway or hub calls in one script instead of one round trip per call.",
    "spin_thread": "Open a named, long-lived thread with a brief; prefer spin_worker for one-off tasks.",
    "thread_digest": "Get a thread's pending events and last digest, or flush one now; empty means all threads.",
    "thread_send": "Give an existing thread new work; it wakes on its own conversation, no new chain.",
    "close_thread": "Close a thread for good, cancelling wakes and optionally cascading to its children.",
    "reopen_thread": "Reopen a closed thread for fresh work with memory, without rerunning old work.",
    "worker_step": "Report a finished plan step and fetch the next one; workers only, during a run.",
    "my_state": "Check your live workers, threads, and open tasks after compaction or when results pile up.",
    "locate": "Find where task code lives by keywords before feeding results to a worker; model-free.",
    "apply_edits": "Apply exact known edits without a model, reverting on verify failure; brief must hold code.",
    "distill_worker": "Turn a finished worker run into a reusable SKILL.md draft, model-free.",
    "spin_batch": "Process many repetitive files with a local model in resumable chunks; needs user approval.",
    "spin_swarm": "Queue parallel workers for one task; in god mode, size the swarm before assigning subtasks.",
    "run_concurrent": "Run independent subtasks at once in isolated workers; refuses overlapping files or dependencies.",
    "stop_worker": "Stop a running worker's process when it stalls or goes off-brief.",
    "spin_iteration": "Pit 2-4 agents on the same task through critique rounds until one clears the goal.",
    "stop_iteration": "Stop a running iteration and record its final report without launching an overseer.",
    "permission_requests": "List worker permission requests waiting on your user before proceeding.",
    "answer_permission": "Relay your user's permission answer to a waiting worker; ask them first, never decide.",
    "watch_workers": "Wait briefly for a worker permission request or a finish instead of polling.",
    "set_quota": "Record quota limits by hand for a client that cannot report them; live readings win.",
    "approve_worker": "Launch a pending worker with the approval code your user read in the HUD; never guess it.",
    "reject_worker": "Reject a pending worker, or stop it if it is already running.",
    "await_worker": "Block until a worker finishes and get its final report in one call instead of polling.",
    "worker_status": "Check a worker's status, exit code, or log tail, including archived workers.",
    "app_action": "Run a gated action on a local app (Calendar, Reminders, AppleScript) in the background.",
    "hud_status": "Snapshot active lines, leases, swarms, and tracks in one departure-board view.",
    "start_hud": "Start the Live HUD dashboard; ask your user first, it never starts automatically.",
    "restart_hud": "Restart a stale HUD cleanly, reloading live modules on its port.",
    "run_server": "Run or restart the HUD server cleanly, reloading the latest modules.",
    "copilot_inline": "Request a small single-file inline fill from Copilot; implementer workers only.",
    "routing_weights": "Inspect learned routing weights and counts to understand model choices.",
    "post_mail": "Queue a scheduled or event-driven task in the persistent HUD mailbox.",
    "list_mail": "List mailbox items with state, waiting reason, and next check time.",
    "mail_ack": "Confirm you received and handled a mailbox message that named your mail_id.",
    "cancel_mail": "Cancel a queued or waiting mailbox item so it never runs.",
    "edit_mail": "Edit a queued mailbox item's prompt, provider, or condition before it fires.",
    "task": "Manage the shared task board: add, update, list, archive, or share board tasks.",
    "schedule": "Manage station cron schedules: add, list, remove, or toggle recurring prompts.",
    "hub": "List MCP servers Subway can lend, or one server's tools and schemas.",
    "terminal": "List shared terminals, or read and search their command history like chats.",
    "remote_view": "Read or list files on your own linked station; prefer this over copying whole files.",
}


def _catalog_summary(desc: str, limit: int = 140) -> str:
    """First sentence of a tool description, cut to one short line."""
    line = " ".join(str(desc or "").split())
    for stop in (". ", "; "):
        i = line.find(stop)
        if 0 < i < limit:
            return line[: i + 1]
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _subway_catalog(_s: Any, args: Dict[str, Any]) -> str:
    """subway(tool='list'): a compact catalog (name, summary, use_when, args; * = required).
    args={'name': 'x'} or {'names': [...]} returns those tools' full input schemas; {'full': true} returns all."""
    _hidden = getattr(_s, "HIDDEN_TOOLS", ())
    want = args.get("names") or ([args["name"]] if args.get("name") else [])
    full = bool(args.get("full"))
    tools = []
    for name, (_fn, spec) in _s.TOOLS.items():
        if name in _hidden or (want and name not in want):
            continue
        item: Dict[str, Any] = {"name": name}
        if want or full:
            item["description"] = spec.get("description", "")
            item["inputSchema"] = spec.get("inputSchema", {})
        else:
            item["summary"] = _catalog_summary(spec.get("description", ""))
            schema = spec.get("inputSchema") or {}
            req = set(schema.get("required") or [])
            item["args"] = [k + ("*" if k in req else "") for k in (schema.get("properties") or {})]
        if name in _ONBOARDING_USE_WHEN:
            item["use_when"] = _ONBOARDING_USE_WHEN[name]
        tools.append(item)
    if want or full:
        return json.dumps(tools, indent=2)
    return json.dumps(tools, separators=(",", ":"), ensure_ascii=False)


def t_subway(tool: str, args: Optional[Dict[str, Any]] = None) -> str:
    """Stable dispatcher to call any Subway tool by name."""
    _s = _lr_server()
    if tool == "list":
        return _subway_catalog(_s, args or {})
    entry = _s.TOOLS.get(tool)
    if entry is None:
        msg = f"Error: unknown tool {tool}"
        if _last_reload_error:
            msg += f"\nLast reload error: {_last_reload_error}"
        return msg
    fn = entry[0]
    fn_name = getattr(fn, "__name__", None)
    fn_module = getattr(fn, "__module__", None)
    if fn_name and fn_module and fn_module in sys.modules:
        try:
            fresh = getattr(sys.modules[fn_module], fn_name, None)
            if fresh is not None and fresh is not fn:
                fn = fresh
        except Exception:
            pass
    return fn(**(args or {}))


READ_SOURCE = {"type": "string", "enum": ["all", "antigravity", "claude", "opencode", "copilot"], "default": "all"}

def t_wake_queue(action: str = "list", run_id: str = "", args: str = "", note: str = "", limit: int = 5) -> str:
    """Queue a worker run for when this Mac wakes up, or drain what is waiting.

    action=list | add | drain | remove. `args` is a JSON object with the same fields spin_worker takes.
    """
    import json as _json

    import wake_queue as _wq

    act = (action or "list").strip().lower()
    if act == "add":
        try:
            parsed = _json.loads(args or "{}")
        except ValueError as exc:
            return f"Error: args must be JSON ({exc})."
        if not isinstance(parsed, dict) or not parsed.get("role") or not parsed.get("prompt"):
            return "Error: args needs at least `role` and `prompt`."
        run = _wq.enqueue(SUBWAY_DIR, parsed, note=note)
        return f"[QUEUED] {run['id']} will run when this Mac wakes ({parsed.get('role')})."
    if act == "drain":
        drained = _wq.drain(SUBWAY_DIR, lambda **kw: t_spin_worker(**kw), limit=max(1, int(limit)))
        if not drained:
            return "Nothing is waiting to run."
        return "\n".join(f"- {r['id']}: {r['status']} — {r.get('result', '')[:160]}" for r in drained)
    if act == "remove":
        return "[REMOVED]" if _wq.remove(SUBWAY_DIR, run_id) else f"Error: no queued run `{run_id}`."
    waiting = _wq.listing(SUBWAY_DIR, include_done=True)
    if not waiting:
        return "The wake queue is empty."
    lines = []
    for r in waiting[-20:]:
        lines.append(f"- {r['id']} [{r['status']}] {r['args'].get('role', '?')}: {str(r['args'].get('prompt', ''))[:70]}")
    return "\n".join(lines)


def t_wake_status() -> str:
    """Read the Mac's sleep settings so a phone knows whether a closed lid can still work."""
    import wake as _wake

    return _wake.human_status(_wake.status())


def t_station_files(station: str, path: str = "") -> str:
    from network import peers as peers
    return peers.station_files(station, path)


def t_fetch_file(station: str, path: str, to: str = "") -> str:
    from network import peers as peers
    return peers.fetch_file(station, path, to)


def t_send_file(station: str, path: str, to: str, overwrite: bool = False) -> str:
    from network import peers as peers
    return peers.send_file(station, path, to, overwrite)


def t_remote_read(station: str, path: str, start_line: int = 1, end_line: int = 0) -> str:
    from network import remote_bridge as remote_bridge
    return remote_bridge.remote_read(station, path, start_line, end_line)


def t_remote_write(station: str, path: str, content: str, base_sha: Optional[str] = None) -> str:
    from network import remote_bridge as remote_bridge
    return remote_bridge.remote_write(station, path, content, base_sha)


def t_remote_exec(station: str, cmd: str, cwd: str = "", timeout: int = 60) -> str:
    from network import remote_bridge as remote_bridge
    return remote_bridge.remote_exec(station, cmd, cwd, timeout)


def t_station_term(station: str, cmd: str, cwd: str = "", timeout: float = 60.0) -> dict:
    """Run a command on an 'own' linked station and return the full terminal result."""
    from terminals import remote as term_remote
    return term_remote.station_term(station, cmd, cwd, timeout)


def t_remote_test(station: str, cmd: str = "pytest -q", cwd: str = "", timeout: int = 120) -> str:
    from network import remote_bridge as remote_bridge
    return remote_bridge.remote_test(station, cmd, cwd, timeout)


def t_tool_search(query: str = "", select: str = "", limit: int = 8) -> str:
    """Find Subway tools and return their full schemas (a Subway version of Claude Code's ToolSearch)."""
    items = {n: spec for n, (_f, spec) in TOOLS.items() if n not in HIDDEN_TOOLS}
    if select:
        names = [s.strip() for s in select.split(",") if s.strip()]
        hits = [n for n in names if n in items]
    else:
        q = [w for w in (query or "").lower().split() if w]
        scored = []
        for n, spec in items.items():
            text = (n + " " + str(spec.get("description", ""))).lower()
            s = sum(3 if w in n.lower() else 1 for w in q if w in text)
            if s:
                scored.append((-s, n))
        hits = [n for _s2, n in sorted(scored)[:max(1, min(int(limit or 8), 20))]]
    return json.dumps([{"name": n, "description": items[n].get("description", ""), "inputSchema": items[n].get("inputSchema", {})} for n in hits])


# Tools still callable (tools/call and subway(tool=...)) but left out of tools/list, so each turn sends fewer schemas.
HIDDEN_TOOLS = {"mail_post", "mail_list", "mail_edit", "mail_cancel"}
# Code Mode lists only these with full schemas; every other tool runs through run_script (call('name', **args)).
CORE_TOOLS = ("run_script", "subway", "tool_search", "approve_worker", "answer_permission", "check_notes")

TOOLS = {
    "spin": (t_spin, {"description": "Run a whole delegation graph in one call. topology: star (independent nodes), bus (every node feeds the last), chain/pipeline (in order), tree (first node, then the rest), ring (producer + critic rounds), mesh (peers share a track; with no nodes, action= post/claim/complete/release/items on the blackboard), hybrid (a node may hold its own topology/nodes/links). Empty topology lets the router pick. A node starts only when every upstream completed; a failed upstream skips what is below it.", "inputSchema": {"type": "object", "properties": {
        "topology": {"type": "string", "enum": ["", "star", "bus", "chain", "pipeline", "tree", "ring", "mesh", "hybrid", "adaptive"]},
        "nodes": {"type": "array", "items": {"type": "object"}, "description": "spin_worker arguments per node, plus a unique id."},
        "links": {"type": "array", "items": {"type": "object"}, "description": "[{from, to}] by node id. Omit to use the topology's default wiring."},
        "verify": {"type": "string", "description": "Check the last node(s) must run and report; the pass rule for a ring."},
        "budget": {"type": "object", "description": "max_tokens, max_seconds, max_tool_calls per node; max_rounds for a ring; policy all_completed|allow_partial."},
        "prompt": {"type": "string"}, "role": {"type": "string"}, "track": {"type": "string"}, "action": {"type": "string"}}}}),
    "subway": (t_subway, {
        "description": "Stable dispatcher to call any Subway tool (including newly reloaded tools) by name. tool='list' returns a compact catalog (name, summary, use_when, args); args={'name': X} gives one tool's full schema.",
        "inputSchema": {"type": "object", "required": ["tool"], "properties": {
            "tool": {"type": "string", "description": "Tool name, or 'list' to see current tools."},
            "args": {"type": "object", "description": "Arguments object for the tool."}
        }}
    }),
    "list_chats": (t_list_chats, {
        "description": "List all active lines and stations (chats) across Antigravity, Claude Code, OpenCode, and GitHub Copilot. "
                       "Highlights open tabs and sticky @aliases.",
        "inputSchema": {"type": "object", "properties": {
            "source": READ_SOURCE,
            "project": {"type": "string", "description": "Filter by project directory, e.g. 'my-project'."},
            "query": {"type": "string", "description": "Filter by text substring in title or prompts."},
            "limit": {"type": "integer", "default": 15},
            "include_subagents": {"type": "boolean", "default": False},
        }},
    }),
    "search_chat": (t_search_chat, {
        "description": "Find which agent window contains an exact phrase, code snippet, or instruction. Searches whole "
                       "transcripts, newest chats first. Returns the station ID and stop index to board from.",
        "inputSchema": {"type": "object", "required": ["quote"], "properties": {
            "quote": {"type": "string", "description": "The phrase, quote, or code snippet you remember."},
            "query": {"type": "string", "description": "Alias for quote."},
            "source": READ_SOURCE,
            "project": {"type": "string"},
            "segment": {"type": "string", "description": "'all' (default), 'latest', or a segment number, split at each compaction."},
            "limit": {"type": "integer", "default": 5},
            "include_subagents": {"type": "boolean", "default": True, "description": "Search across spun worker subagents as well."},
            "peers_too": {"type": "boolean", "default": True, "description": "Search chats on linked stations too."},
        }},
    }),
    "tag_chat": (t_tag_chat, {
        "description": "Assign a sticky station alias to a chat (e.g. tag_chat(alias='claude-main')). "
                       "If chat_id is omitted, it automatically tags the current active session. "
                       "You can then use '@alias' directly without remembering IDs.",
        "inputSchema": {"type": "object", "required": ["alias"], "properties": {
            "alias": {"type": "string", "description": "Memorable nickname, e.g. 'claude-main' or 'terminal-coder'."},
            "chat_id": {"type": "string", "description": "Optional Chat ID or prefix. Omit to tag current chat."},
        }},
    }),
    "read_chat": (t_read_chat, {
        "description": "Board and read a chat context from another agent, including GitHub Copilot CLI and VS Code chats. "
                       "chat_id can be UUID, prefix, open tab name, or @alias. "
                       "Modes: 'recent' (last N stops), 'decisions' (comprehensive rulings/files only), 'outline', 'full'. "
                       "since='last' returns what you haven't seen, and continues where a truncated read stopped. "
                       "anchor_text='phrase' boards at an exact quote.",
        "inputSchema": {"type": "object", "required": ["chat_id"], "properties": {
            "segment": {"type": "string", "description": "'all' (default), 'latest', or a segment number, split at each compaction."},
            "chat_id": {"type": "string", "description": "Chat ID, prefix, open tab name, or @alias."},
            "mode": {"type": "string", "enum": ["recent", "outline", "full", "decisions"], "default": "recent"},
            "turns": {"type": "integer", "default": 6, "description": "Number of exchanges for recent/outline."},
            "start": {"type": "integer", "description": "First exchange index to board from."},
            "since": {"type": "string", "description": "Delta since previous transit: 'last' or 'bridge -N'."},
            "anchor_text": {"type": "string", "description": "Board from the exchange containing this exact quote."},
            "max_chars": {"type": "integer", "default": DEFAULT_MAX_CHARS},
            "include_tools": {"type": "boolean", "default": False},
            "include_thoughts": {"type": "boolean", "description": "Include agent thoughts. Omit to follow the thoughts_mode setting (include or exclude)."},
            "source": READ_SOURCE,
            "project": {"type": "string"},
            "local_only": {"type": "boolean", "default": False, "description": "Read only local chats without forwarding to linked stations."},
        }},
    }),
    "send_note": (t_send_note, {
        "description": "Send a transit dispatch to another agent window (seen via check_notes). "
                       "Needs an exact alias, ID, or tab name: it won't guess a recipient from a title.",
        "inputSchema": {"type": "object", "required": ["to", "text"], "properties": {
            "to": {"type": "string", "description": "Recipient chat ID, prefix, tab name, or @alias."},
            "text": {"type": "string"},
            "from_chat": {"type": "string"},
            "share_chat": {"type": "string"},
            "mode": {"type": "string", "enum": ["fast", "normal"]},
            "reply_to": {"type": "string"},
            "linked_sender": {"type": "boolean", "default": False, "description": "Internal flag for notes arriving over a station link."},
        }},
    }),
    "reply_note": (t_reply_note, {
        "description": "Reply to a fast mail message; sets reply_to/thread_id and marks the original replied.",
        "inputSchema": {"type": "object", "required": ["msg_id", "text"], "properties": {
            "msg_id": {"type": "string"},
            "text": {"type": "string"},
            "from_chat": {"type": "string"},
        }},
    }),
    "ask_room": (t_ask_room, {
        "description": "Ask the room: broadcast one question to the active chats in this project and collect replies.",
        "inputSchema": {"type": "object", "required": ["text"], "properties": {
            "text": {"type": "string"},
            "project": {"type": "string", "default": ""},
            "wait_seconds": {"type": "integer", "default": 0},
            "mode": {"type": "string", "default": "normal"},
            "track": {"type": "string", "default": "main"},
        }},
    }),
    "fastmail_status": (t_fastmail_status, {
        "description": "Show fast mail outbox/inbox states (or one message / one broadcast).",
        "inputSchema": {"type": "object", "properties": {
            "msg_id": {"type": "string"},
            "broadcast_id": {"type": "string"},
            "limit": {"type": "integer", "default": 20},
        }},
    }),
    "check_notes": (t_check_notes, {
        "description": "Check and clear dispatches left for this agent window.",
        "inputSchema": {"type": "object", "properties": {
            "my_chat_id": {"type": "string"},
            "keep": {"type": "boolean", "default": False},
        }},
    }),
    "chat.agent": (t_agent_chat, {
        "description": "Threaded agent-to-agent dialogue (consensus, steering, planning). "
                       "Post/list/close conversations; @-address stations; consensus proposals "
                       "collect approve/reject replies and write verdicts to a shared track. "
                       "Messages to running workers deliver via instruct_worker(now=True).",
        "inputSchema": {"type": "object", "properties": {
            "chat_id": {"type": "string", "description": "Conversation key, e.g. 'consensus-routing-fix'."},
            "to": {"description": "Recipient station alias/id(s): string or comma-separated list."},
            "text": {"type": "string", "description": "Message text (required to post)."},
            "reply_to": {"type": "string", "description": "Message id being replied to."},
            "join": {"type": "boolean", "default": True},
            "list": {"type": "boolean", "default": False, "description": "List open conversations."},
            "read": {"type": "boolean", "default": False, "description": "Read thread messages (or omit text)."},
            "close": {"type": "boolean", "default": False, "description": "Close/archive chat_id."},
            "consensus": {"type": "boolean", "default": False, "description": "Mark as a consensus proposal."},
            "track": {"type": "string", "default": "main", "description": "Track for consensus verdicts."},
            "limit": {"type": "integer", "default": 50, "description": "Max messages when reading."},
            "from_station": {"type": "string", "description": "Override sender (normally auto-detected)."},
        }},
    }),
    "worker_archive": (t_worker_archive, {
        "description": "Move a single finished worker's record, exit code and log into the archive. "
                       "Refuses if the worker is active. Use for HUD undo/archive of one worker; "
                       "use archive_history to archive all finished workers at once.",
        "inputSchema": {"type": "object", "required": ["worker_id"], "properties": {
            "worker_id": {"type": "string", "description": "Worker id, e.g. worker_ab12cd."},
        }},
    }),
    "worker_unarchive": (t_worker_unarchive, {
        "description": "Restore an archived worker's record, exit code and log back into the active "
                       "workers dir so it is queryable again. Use when you need to inspect or resume "
                       "a past worker's detail after archive_history moved it aside.",
        "inputSchema": {"type": "object", "required": ["worker_id"], "properties": {
            "worker_id": {"type": "string", "description": "Worker id, e.g. worker_ab12cd."},
        }},
    }),
    "archive_settings": (t_archive_settings, {
        "description": "Read or set how long archived worker records are kept, or run cleanup now. "
                       "Compress and delete are each one of off, 3, 7, 30, 60, 90 days. Active workers are never touched.",
        "inputSchema": {"type": "object", "properties": {
            "compress_days": {"type": "string", "description": "Compress archived workers older than this: off, 3, 7, 30, 60 or 90."},
            "delete_days": {"type": "string", "description": "Delete archived workers older than this: off, 3, 7, 30, 60 or 90."},
            "branch_days": {"type": "string", "description": "Delete finished worker branches older than this: off, 3, 7, 30, 60 or 90."},
            "action": {"type": "string", "description": "'maintain' runs compression and deletion now."},
        }},
    }),
    "list_skills": (t_list_skills, {
        "description": "List skills this station can lend (Claude, Gemini/Antigravity, OpenCode and other providers), filtered by query or line.",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Filter by name or description."},
            "line": {"type": "string", "description": "Only this provider line, e.g. claude, agy, opencode; or @station for a linked station's skills."},
            "offset": {"type": "integer", "description": "Skip this many matches (60 per page)."},
        }},
    }),
    "borrow_skill": (t_borrow_skill, {
        "description": "Return a skill's instructions and its local script paths, so this chat can follow it without installing it.",
        "inputSchema": {"type": "object", "required": ["name"], "properties": {
            "name": {"type": "string", "description": "Skill name; long skills come folded: name#* for the whole skill, name#<Section> for one section; name@station borrows from a linked station (instructions only)."},
            "line": {"type": "string", "description": "Pick this provider's copy when several have the name."},
        }},
    }),
    "railyard": (lambda **kw: __import__("railyard_tools").t_railyard(**kw), {
        "description": "Read-only view of the provider feature registry (skills, agents, commands, hooks, plugins, MCP) per provider; thin index.",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Filter by name, description, or portable_id substring."},
            "kind": {"type": "string", "description": "Filter by feature kind (skill, agent, command, hook, plugin, mcp, ...)."},
            "provider": {"type": "string", "description": "Filter by provider name."},
            "limit": {"type": "integer", "description": "Max rows to return (default 50)."},
        }},
    }),
    "use_feature": (lambda **kw: __import__("railyard_tools").t_use_feature(**kw), {
        "description": "Describe how to use a registry feature. Returns native invoke text when feature_native, otherwise portable skill/description fallback.",
        "inputSchema": {"type": "object", "required": ["name"], "properties": {
            "name": {"type": "string", "description": "Feature id, portable_id, or name."},
            "provider": {"type": "string", "description": "Optional provider filter."},
        }},
    }),
    "wake_status": (t_wake_status, {
        "description": "Report whether this Mac can be woken for network access (pmset womp/powernap), with the exact commands to enable it.",
        "inputSchema": {"type": "object", "properties": {}},
    }),
    "wake_queue": (t_wake_queue, {
        "description": "Queue a worker run to execute when this Mac wakes (action=add, args=JSON), list what waits, drain it, or remove one.",
        "inputSchema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["list", "add", "drain", "remove"]},
            "run_id": {"type": "string"},
            "args": {"type": "string", "description": "JSON object: role, prompt, provider, model, max_tokens, ..."},
            "note": {"type": "string"},
            "limit": {"type": "integer"},
        }},
    }),
    "wake_settings": (t_wake_settings, {
        "description": "Read or set wake-up event policies (all, outcomes, failures, off).",
        "inputSchema": {"type": "object", "required": [], "properties": {
            "chat_id": {"type": "string", "description": "Optional chat ID to configure per-chat wake policy."},
            "policy": {"type": "string", "description": "Wake policy: all, outcomes, failures, or off (empty to read)."},
        }},
    }),
    "chat_branch": (t_chat_branch, {
        "description": "Give this chat its own branch and worktree (start), show it (status), or close it (drop). Edit in the worktree, commit there, then land_chat.",
        "inputSchema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["start", "status", "drop"], "default": "start"},
            "project_dir": {"type": "string", "description": "Repository to branch (default: current project)."},
        }},
    }),
    "land_chat": (t_land_chat, {
        "description": "Land this chat's branch into its repository: serialized, 3-way merge, overlaps recorded for a resolver.",
        "inputSchema": {"type": "object", "properties": {}},
    }),
    "list_conflicts": (t_list_conflicts, {
        "description": "Landing overlaps: worker branches whose change overlapped HEAD and were kept for a resolver.",
        "inputSchema": {"type": "object", "properties": {
            "project_dir": {"type": "string", "description": "Only overlaps for this repository (default: all)."},
            "include_closed": {"type": "boolean", "default": False, "description": "Also list resolved and dropped overlaps."},
        }},
    }),
    "resolve_conflict": (t_resolve_conflict, {
        "description": "Queue an isolated resolver worker that merges the kept branch into HEAD, keeps both sides working, and commits; its branch then lands normally. Needs your approval like any worker.",
        "inputSchema": {"type": "object", "required": ["conflict_id"], "properties": {
            "conflict_id": {"type": "string", "description": "An lc_ id from list_conflicts."},
            "provider": {"type": "string", "default": "pi", "description": "Resolver provider (not auto)."},
            "model": {"type": "string", "description": "Optional model."},
            "max_tokens": {"type": "integer", "default": 200000},
            "max_seconds": {"type": "integer", "default": 1200},
            "max_tool_calls": {"type": "integer", "default": 30},
        }},
    }),
    "prune_branches": (t_prune_branches, {
        "description": "List or delete finished worker branches and worktrees (dry run first).",
        "inputSchema": {"type": "object", "properties": {
            "days": {"type": "integer", "description": "Delete branches older than this many days (default 14)."},
            "dry_run": {"type": "boolean", "default": True, "description": "When true, report what would be deleted without deleting."},
            "project_dir": {"type": "string", "description": "Optional repository path (defaults to current project)."},
        }},
    }),
    "set_principal": (t_set_principal, {
        "description": "Hand a thread's principal baton to another chat, with its leases and notes.",
        "inputSchema": {"type": "object", "required": ["thread_id", "principal_id"], "properties": {
            "thread_id": {"type": "string", "description": "Thread whose principal is being transferred."},
            "principal_id": {"type": "string", "description": "New principal chat ID (empty string clears)."},
            "note": {"type": "string", "description": "Optional reason recorded in the handoff history."},
            "auto_handoff": {"type": "boolean", "description": "Whether auto-handoff stays enabled on the thread."},
        }},
    }),
    "whoami": (t_whoami, {
        "description": "Report active station ID and line for this server.",
        "inputSchema": {"type": "object", "properties": {}},
    }),
    "claim_file": (t_claim_file, {
        "description": "Acquire a temporary workspace lease on a file to prevent collision and regressions across agents. "
                       "Prefer absolute paths, or pass project_dir with a relative path.",
        "inputSchema": {"type": "object", "required": ["filepath"], "properties": {
            "filepath": {"type": "string", "description": "Target file path to claim."},
            "holder": {"type": "string", "description": "Station ID or agent alias claiming the file (default: self)."},
            "duration_seconds": {"type": "integer", "default": 300, "description": "Lease lifetime in seconds (10-3600)."},
            "purpose": {"type": "string", "description": "Short explanation of the planned changes."},
            "baseline_commit": {"type": "string", "description": "Git commit hash to anchor against for Regression Shield."},
            "role": {"type": "string", "enum": ["implementer", "reviewer", "refactorer", "coordinator"], "default": "implementer"},
            "project_dir": {"type": "string", "description": "Base folder for a relative filepath."},
            "peer_id": {"type": "string", "description": "Internal peer ID when claiming on behalf of a linked station."},
        }},
    }),
    "claim_symbol": (t_claim_symbol, {
        "description": "Acquire a temporary workspace lease on a specific function or class to allow concurrent editing of other parts of the file.",
        "inputSchema": {"type": "object", "required": ["filepath", "symbol"], "properties": {
            "filepath": {"type": "string", "description": "Target file path containing the symbol."},
            "symbol": {"type": "string", "description": "Function or class name to lease."},
            "holder": {"type": "string", "description": "Station ID or agent alias claiming the symbol (default: self)."},
            "duration_seconds": {"type": "integer", "default": 300, "description": "Lease lifetime in seconds (10-3600)."},
            "purpose": {"type": "string", "description": "Short explanation of the planned changes."},
            "project_dir": {"type": "string", "description": "Base folder for a relative filepath."},
            "baseline_commit": {"type": "string", "description": "Git commit hash to anchor against for Regression Shield."},
            "role": {"type": "string", "enum": ["implementer", "reviewer", "refactorer", "coordinator"], "default": "implementer"},
        }},
    }),
    "read_symbol": (t_read_symbol, {
        "description": "Read one function or class (and optionally its callers) instead of a whole file.",
        "inputSchema": {"type": "object", "required": ["file", "symbol"], "properties": {
            "file": {"type": "string", "description": "Target file containing the symbol."},
            "symbol": {"type": "string", "description": "Function or class name to read."},
            "include_callers": {"type": "boolean", "default": False, "description": "Whether to list call sites of the symbol."},
            "project_dir": {"type": "string", "description": "Base folder for relative paths."},
        }},
    }),
    "read_outline": (t_read_outline, {
        "description": "List a file's classes and functions with line ranges, not the bodies.",
        "inputSchema": {"type": "object", "required": ["file"], "properties": {
            "file": {"type": "string", "description": "Target file to outline."},
            "project_dir": {"type": "string", "description": "Base folder for relative paths."},
        }},
    }),
    "project_files": (t_project_files, {
        "description": "Find files in the project by name for the composer's @ mentions.",
        "inputSchema": {"type": "object", "properties": {
            "q": {"type": "string", "default": "", "description": "Fuzzy search query for file paths."},
            "project_dir": {"type": "string", "default": "", "description": "Base repository folder."},
            "limit": {"type": "integer", "default": 50, "description": "Maximum number of files to return."},
        }},
    }),
    "context_slice": (t_context_slice, {
        "description": "Build a token-capped context slice of files and threads for a prompt.",
        "inputSchema": {"type": "object", "properties": {
            "spec": {"type": "string", "default": "", "description": "File or symbol specification (e.g. path#item or #path:start-end)."},
            "path": {"type": "string", "default": "", "description": "Target file path."},
            "start_line": {"type": "integer", "default": 0, "description": "Starting line number (1-based)."},
            "end_line": {"type": "integer", "default": 0, "description": "Ending line number (1-based, inclusive)."},
            "project_dir": {"type": "string", "default": "", "description": "Base folder for relative paths."},
            "item": {"type": "string", "default": "", "description": "Symbol or item name alias for spec."},
        }},
    }),
    "thread_export": (t_thread_export, {
        "description": "Export a whole thread (ledger, workers, patches) as Markdown or JSON.",
        "inputSchema": {"type": "object", "required": ["thread"], "properties": {
            "thread": {"type": "string", "description": "Thread ID to export."},
            "fmt": {"type": "string", "default": "md", "description": "Export format: 'md', 'json', or 'patch'."},
        }},
    }),
    "split_compaction": (t_split_compaction, {"description": "Show (status), propose (plan), spin, park, or continue compaction-split highlights for a chat. continue opens each chosen topic as a live chat in its provider's app, seeded with only that topic and linked back.", "inputSchema": {"type": "object", "required": ["chat_id"], "properties": {"chat_id": {"type": "string"}, "action": {"type": "string", "enum": ["status", "plan", "spin", "park", "continue"], "default": "status"}, "track": {"type": "string", "default": "main"}, "ids": {"type": "array", "items": {"type": "string"}}}}}),
    "signoff_file": (t_signoff_file, {
        "description": "Review and sign off on a completed file modification. The agent that changed a file can't approve it.",
        "inputSchema": {"type": "object", "required": ["filepath"], "properties": {
            "filepath": {"type": "string", "description": "Target file path to sign off."},
            "verdict": {"type": "string", "enum": ["approved", "needs_work"], "default": "approved"},
            "notes": {"type": "string", "description": "Evaluation rationale, test verification notes, or rework requirements."},
            "reviewer": {"type": "string", "description": "Station ID or alias of reviewer."},
            "project_dir": {"type": "string", "description": "Base folder for a relative filepath."},
        }},
    }),
    "release_file": (t_release_file, {
        "description": "Release your workspace file lease so other agents can edit it.",
        "inputSchema": {"type": "object", "required": ["filepath"], "properties": {
            "filepath": {"type": "string", "description": "File path to release."},
            "holder": {"type": "string", "description": "Station ID or agent alias releasing the file."},
            "project_dir": {"type": "string", "description": "Base folder for a relative filepath."},
            "force": {"type": "boolean", "default": False, "description": "Release another agent's lease. Only when your user asks."},
            "symbol": {"type": "string", "description": "Specific symbol lease to release instead of the whole file."},
        }},
    }),
    "list_locks": (t_list_locks, {
        "description": "List all active workspace file leases and sign-offs across all agents.",
        "inputSchema": {"type": "object", "properties": {}},
    }),
    "list_lanes": (t_list_lanes, {
        "description": "List release lanes for a git project as a markdown table.",
        "inputSchema": {"type": "object", "properties": {
            "project": {"type": "string", "description": "Project directory (defaults to current git repo)."},
        }},
    }),
    "lane": (t_lane, {
        "description": "Manage release lanes (create, remove, default, freeze, ensure, get).",
        "inputSchema": {"type": "object", "required": ["action"], "properties": {
            "action": {"type": "string", "enum": ["create", "remove", "default", "freeze", "ensure", "get"]},
            "name": {"type": "string", "description": "Lane name."},
            "branch": {"type": "string", "description": "Branch name (default: release/<name>)."},
            "base": {"type": "string", "description": "Base ref when creating a new branch."},
            "role": {"type": "string", "enum": ["dev", "ship"], "default": "dev"},
            "force": {"type": "boolean", "default": False},
            "frozen": {"type": "boolean", "default": True},
            "project": {"type": "string", "description": "Project directory."},
        }},
    }),
    "ship_lane": (t_ship_lane, {
        "description": "Run the read-only ship preflight for a release lane (tests, version, changelog, docs, clean). Never performs outward actions.",
        "inputSchema": {"type": "object", "required": ["lane"], "properties": {
            "lane": {"type": "string", "description": "Release lane name."},
            "dry_run": {"type": "boolean", "default": True, "description": "Read-only preflight only. False is not supported here."},
            "run_tests": {"type": "boolean", "default": True, "description": "Run the test suite as part of the preflight."},
        }},
    }),
    "station_files": (t_station_files, {
        "description": "List folders and files on a linked station (needs its files grant). No path lists the folders it shares.",
        "inputSchema": {"type": "object", "required": ["station"], "properties": {
            "station": {"type": "string"}, "path": {"type": "string"}}},
    }),
    "fetch_file": (t_fetch_file, {
        "description": "Copy a file from a linked station to this one. to: local path or folder (default: current folder).",
        "inputSchema": {"type": "object", "required": ["station", "path"], "properties": {
            "station": {"type": "string"}, "path": {"type": "string"}, "to": {"type": "string"}}},
    }),
    "send_file": (t_send_file, {
        "description": "Copy a local file to a linked station (needs files=send there). Refuses to overwrite unless overwrite=true.",
        "inputSchema": {"type": "object", "required": ["station", "path", "to"], "properties": {
            "station": {"type": "string"}, "path": {"type": "string"}, "to": {"type": "string"},
            "overwrite": {"type": "boolean"}}},
    }),
    "remote_read": (t_remote_read, {
        "description": "Read a file on an 'own' linked station.",
        "inputSchema": {"type": "object", "required": ["station", "path"], "properties": {
            "station": {"type": "string"},
            "path": {"type": "string"},
            "start_line": {"type": "integer", "default": 1},
            "end_line": {"type": "integer", "default": 0},
        }},
    }),
    "remote_write": (t_remote_write, {
        "description": "Write a file on an 'own' linked station (with optional optimistic-lock base_sha).",
        "inputSchema": {"type": "object", "required": ["station", "path", "content"], "properties": {
            "station": {"type": "string"},
            "path": {"type": "string"},
            "content": {"type": "string"},
            "base_sha": {"type": "string"},
        }},
    }),
    "remote_exec": (t_remote_exec, {
        "description": "Execute a shell command on an 'own' linked station.",
        "inputSchema": {"type": "object", "required": ["station", "cmd"], "properties": {
            "station": {"type": "string"},
            "cmd": {"type": "string"},
            "cwd": {"type": "string", "default": ""},
            "timeout": {"type": "integer", "default": 60},
        }},
    }),
    "station_term": (t_station_term, {
        "description": "Run a command on an 'own' linked station via its terminal API; polls to completion and returns {ok, output, exit, id}.",
        "inputSchema": {"type": "object", "required": ["station", "cmd"], "properties": {
            "station": {"type": "string"},
            "cmd": {"type": "string"},
            "cwd": {"type": "string", "default": ""},
            "timeout": {"type": "number", "default": 60.0},
        }},
    }),
    "remote_test": (t_remote_test, {
        "description": "Run a test command on an 'own' linked station.",
        "inputSchema": {"type": "object", "required": ["station"], "properties": {
            "station": {"type": "string"},
            "cmd": {"type": "string", "default": "pytest -q"},
            "cwd": {"type": "string", "default": ""},
            "timeout": {"type": "integer", "default": 120},
        }},
    }),
    "tool_search": (t_tool_search, {"description": "Find Subway tools by keywords (query) or exact names (select='a,b') and get their full argument schemas. Only a few tools are listed directly; call the rest through run_script: call('name', **args).", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "select": {"type": "string"}, "limit": {"type": "integer", "default": 8}}}}),
    "list_terminals": (t_list_terminals, {
        "description": "List terminals your user has opted in to sharing: name, folder, last command, failures.",
        "inputSchema": {"type": "object", "properties": {}},
    }),
    "read_terminal": (t_read_terminal, {
        "description": "Read a terminal's command history like a chat. since='last' returns only what you haven't seen.",
        "inputSchema": {"type": "object", "required": ["terminal_id"], "properties": {
            "terminal_id": {"type": "string"},
            "since": {"type": "string", "default": "last", "description": "'last' or a unix timestamp."},
            "mode": {"type": "string", "enum": ["commands", "errors", "full"], "default": "commands",
                     "description": "'errors' shows only non-zero exits, with output."},
        }},
    }),
    "search_terminal": (t_search_terminal, {
        "description": "Find a command or output substring across shared terminals.",
        "inputSchema": {"type": "object", "required": ["query"], "properties": {
            "query": {"type": "string"},
            "terminal": {"type": "string", "default": "", "description": "Limit to one terminal id."},
        }},
    }),
    "run_terminal": (t_run_terminal, {
        "description": "Run a command in an editor terminal your user opted in to running commands. Refuses "
                       "terminals without that opt-in, without shell integration, or closed. Standalone terminals "
                       "(Terminal, iTerm2, etc.) aren't supported here.",
        "inputSchema": {"type": "object", "required": ["terminal_id", "command"], "properties": {
            "terminal_id": {"type": "string"},
            "command": {"type": "string"},
            "timeout_seconds": {"type": "integer", "default": 120},
        }},
    }),
    "hub_servers": (t_hub_servers, {"description": "List every agent's MCP servers that Subway can lend (Claude, Antigravity, OpenCode, Claude Desktop, Gemini).", "inputSchema": {"type": "object", "properties": {"project": {"type": "string", "description": "Project dir for project-scoped servers."}}}}),
    "hub_tools": (t_hub_tools, {"description": "List one shared MCP server's tools and input schemas.", "inputSchema": {"type": "object", "required": ["server"], "properties": {"server": {"type": "string"}, "project": {"type": "string"}}}}),
    "hub_call": (t_hub_call, {"description": "Call a tool on another agent's MCP server through Subway. Workers need it granted with spin_worker(needs=[...]).", "inputSchema": {"type": "object", "required": ["server", "tool"], "properties": {"server": {"type": "string"}, "tool": {"type": "string"}, "arguments": {"type": "object"}, "project": {"type": "string"}, "visible": {"type": "boolean", "description": "Show the lent browser window for this call (overrides the hub_browser_visible setting)."}}}}),
    "run_script": (t_run_script, _RUN_SCRIPT_SPEC),
    "spin_worker": (t_spin_worker, {
        "description": "Queue an autonomous worker (Claude Code, OpenCode, or Antigravity) for your user's approval. "
                       "Before calling, ask your user whether they want a budget for it. Nothing runs until they approve. "
                       "Costs and limits are checked against the agent that will actually run.",
        "inputSchema": {"type": "object", "required": ["role", "prompt"], "properties": {
            "role": {"type": "string", "description": "Brief 2-5 word job title for the worker (e.g. 'Unit Tester')."},
            "title": {"type": "string", "description": "Display title for the worker; also used as role when role is empty."},
            "prompt": {"type": "string", "description": "Clear actionable instruction for the subagent."},
            "code": {"type": "array", "items": {"type": "string"}, "description": "Deterministic code packet items to include with prompt."},
            "pattern": {"type": "string", "default": "", "description": "Optional named workflow pattern (e.g. quick_fix, feature_build, critical_change, parallel_audit, review_only, boost)."},
            "allowed_files": {"type": "array", "items": {"type": "string"}, "description": "Optional least-files allowlist enforced live by guard.py on edits."},
            "files": {"type": "array", "items": {"type": "string"}, "description": "Files to focus the worker on; merged into allowed_files."},
            "attachments": {"type": "array", "items": {"type": "string"}, "description": "Absolute paths returned by /api/composer/upload."},
            "provider": {"type": "string", "default": "auto",
                         "description": "'auto' picks the agent from what the task needs. 'local' uses Ollama through OpenCode."},
            "model": {"type": "string", "description": "Claude: 'opus', 'sonnet', 'haiku'. Antigravity: e.g. 'gemini-4-carbon-medium', 'gemini-4-hydrogen-high', 'claude-sonnet-5-5-medium'. OpenCode: e.g. 'gemini-2.5-pro', 'claude-3-5-sonnet'. Copilot: 'auto', or model id. Local: e.g. 'llama3:8b'. Unknown ids are refused with the list of available models."},
            "private": {"type": "boolean", "default": False, "description": "The task must stay on this machine."},
            "swarm_id": {"type": "string", "description": "Set by spin_swarm. Leave empty."},
            "isolate": {"type": "boolean", "default": False, "description": "Work in a private git worktree, and return the change as a patch. Use it whenever workers share a repo."},
            "lane": {"type": "string", "default": "", "description": "Release lane name (e.g. ship/dev/main)."},
            "kind": {"type": "string", "default": "", "description": "Worker kind (e.g. 'fix' to allow landing on a frozen ship lane)."},
            "max_tokens": {"type": "integer", "description": "Stop the worker after this many tokens. Antigravity, OpenCode and DeepAI (pi) workers."},
            "max_seconds": {"type": "integer", "description": "Stop the worker after this many seconds. For providers that report no tokens, this is the cap."},
            "max_tool_calls": {"type": "integer", "description": "Hard stop after this many tool calls in total (0 = off)."},
            "station": {"type": "string", "description": "Run the worker on a linked station (its short name from list_chats / subway link list). That station's grants decide whether it waits for approval there. See its models with `subway link models <station>`; a refused model lists them."},
            "swarm_station": {"type": "string", "description": "Mode C: work on a linked station's checkout with YOUR agents and quota. Its checkout is copied here; the result goes back as a patch its owner approves. The station must have granted swarm."},
            "session_id": {"type": "string", "description": "Lending session id; with session_sender, enforces the per-sender cap before any provider call."},
            "session_sender": {"type": "string", "description": "Device id of the lender whose cap applies to this borrowed-model run."},
            "route_reason": {"type": "string", "description": "Why this worker got this provider, shown in the HUD."},
            "priority": {"type": "string", "enum": ["urgent", "normal", "low"], "default": "normal", "description": "Worker priority: urgent, normal, or low."},
            "track": {"type": "string", "default": "main", "description": "Shared context track name."},
            "project_dir": {"type": "string", "description": "Working directory (default: current workspace)."},
            "timeout_seconds": {"type": "integer", "default": DEFAULT_WORKER_TIMEOUT, "description": "Stop the worker after this long. 0 means no limit."},
            "effort": {"type": "string", "enum": ["auto"] + list(LADDER), "default": "auto",
                       "description": "Effort level. Levels differ per model; Subway maps to the nearest the model offers (and sends none for models without levels)."},
            "mode": {"type": "string", "enum": ["standard", "god"], "default": "standard", "description": "'god' turns permission prompts off. Only with your user's explicit request."},
            "permission_mode": {"type": "string", "enum": ["ask", "auto_safe", "auto_approve"],
                                "description": "Omit to use this chat's effective mode: its own per-chat override if your user set one, else their universal default. A per-chat override always wins over the universal default. 'ask' sends every request to this chat and the HUD. 'auto_safe' auto-approves a read-only list. 'auto_approve' never asks: use it only if your user said so."},
            "work_mode": {"type": "string", "enum": ["plan", "explore", "build"], "description": "plan/explore: read-only research using the provider's native plan mode; build: normal work. Default: the caller chat's layered work_mode, else build."},
            "capabilities": {"type": "array", "items": {"type": "string", "enum": sorted(VALID_CAPABILITIES)}, "description": "Default: files:read, files:write, terminal:safe."},
            "budget_session_pct": {"type": "number", "description": "Most of the 5-hour limit this worker may use, in points. Checked before it starts, and it's stopped when reached."},
            "budget_weekly_pct": {"type": "number", "description": "Most of the weekly limit this worker may use, in points. Checked before it starts, and it's stopped when reached."},
            "max_budget_usd": {"type": "number", "description": "Hard USD spend cap. Enforced by Claude and Copilot workers."},
            "thread": {"type": "string", "description": "Continue an existing chat of that agent, by @alias or ID, instead of starting fresh."},
            "fork": {"type": "boolean", "default": False, "description": "With thread: fork that chat instead of continuing it (native on Claude and pi, a decisions primer elsewhere)."},
            "fresh": {"type": "boolean", "description": "Start a new lineage instead of continuing a recent stopped or failed worker on the same task."},
            "steps": {"type": "array", "items": {"type": "object"}, "description": "Ordered tool plan: [{kind: skill|mcp|app|tool, target, args, on_fail: retry|stop|skip, max_retries}]. The worker reports each with worker_step; step n's output is handed to step n+1."},
            "needs": {"type": "array", "items": {"type": "string"}, "description": "MCP hub server keys/names this worker needs access to."},
            "features": {"type": "array", "items": {"type": "string"}, "description": "Subway features to switch on for this worker (names from use_feature)."},
            "thread_kind": {"type": "string", "description": "Internal: the kind of thread this worker runs for (child, independent, fork); set by spin_thread."},
            "skills": {"type": "array", "items": {"type": "string"}, "description": "Skills to lend this worker (names from list_skills); their instructions are added to its brief. Max 4."},
            "then": {"type": "string", "description": "Optional JSON list of follow-up steps. Each step: role, prompt, provider, model, when, include, other_provider, max_tokens, verdict, capabilities, effort, then. The next worker starts when this one finishes."},
            "units": {"type": "array", "items": {"type": "object", "required": ["title", "prompt"], "properties": {
                "title": {"type": "string"}, "prompt": {"type": "string"},
                "code": {"type": "array", "items": {"type": "string"}, "description": "Code packets for this unit only."},
                "verify": {"type": "string", "description": "Shell command that must exit 0 for the unit to count as done."},
                "after": {"type": "string", "enum": ["success", "any"],
                          "description": "success (default): start only after the unit before landed. any: start even if it failed (independent tasks)."}}},
                "description": "Unit chain: run each unit as a fresh short isolated worker, one after another, with the same provider, model, capabilities and caps. Each unit is merged into the main tree before the next starts. A manifest .subway-units.json in the project tracks [ ]/[x]; re-spinning with the same units resumes. Cannot combine with then or review. Mark a unit after=\"any\" when it does not depend on the one before."},
            "review": {"type": "string", "description": "Preset follow-up: '' (none), 'auto', or 'provider/model'. Appends a read-only Reviewer step that replies APPROVE or REJECT."},
            "wait": {"type": "boolean", "default": False, "description": "Block until the worker finishes and return its own final report. This is the native subagent shape: one call, one result. Leave false to spawn and move on."},
            "wait_timeout_seconds": {"type": "integer", "default": 0, "description": "How long to wait when wait=true. 0 uses the worker timeout."},
            "doctor": {"type": "string", "enum": ["off", "on", "auto"],
                       "description": "Failure doctor for THIS worker only: 'off' never, 'on' always, 'auto' for builders that edit or run tests. Overrides the doctor_mode setting."},
            "doctor_budget": {"type": "integer",
                              "description": "Token budget for this worker's failure doctor. Overrides the doctor budget setting."},
            "from_link": {"type": "string", "description": "Internal linked-station origin identifier."},
            "sandbox_policy": {"type": "object", "description": "Internal: sandbox policy for the worker's commands (set by the HUD or trusted callers; see workers.spawn.resolve_worker_sandbox_policy)."},
            "peer_sandbox": {"type": "string", "description": "Internal: the linked station's sandbox grant (set by the HUD relay)."},
            "peer_relation": {"type": "string", "description": "Internal: the linked station's relation to this device (set by the HUD relay)."},
        }},
    }),
    "spin_thread": (lambda **kw: importlib.import_module("threads.spawn").t_spin_thread(**kw), {
        "description": "Open a named thread (a new chat, not just a task run): hands it a brief and returns a thread_<6hex> handle. "
                       "Kinds: child (default, spawned under a parent), independent (no parent edge), shadow (watches another thread), "
                       "fork (continues from another thread's context). Same approval, budget and permission rules as spin_worker.",
        "inputSchema": {"type": "object", "required": ["name", "brief"], "properties": {
            "name": {"type": "string", "description": "Short name for the child thread."},
            "brief": {"type": "string", "description": "What the child thread should do."},
            "provider": {"type": "string", "default": "auto"},
            "parent_thread_id": {"type": "string", "description": "Parent thread (alias, chat id or thread_<6hex>); omit for a top-level thread."},
            "permission_mode": {"type": "string"},
            "model": {"type": "string"},
            "max_tokens": {"type": "integer"},
            "max_seconds": {"type": "integer"},
            "max_tool_calls": {"type": "integer"},
            "track": {"type": "string", "default": "main"},
            "capabilities": {"type": "array", "items": {"type": "string", "enum": ["browser", "desktop", "files:read", "files:write", "mcp", "stores:read", "subagents", "terminal:full", "terminal:safe"]},
                             "description": "Same as spin_worker; add 'mcp' so the thread can call Subway tools (e.g. an overseer)."},
            "skills": {"type": "array", "items": {"type": "string"}, "description": "Skills to lend (max 4)."},
            "code": {"type": "array", "items": {"type": "string"}, "description": "Code packet items (path:symbol)."},
            "effort": {"type": "string"},
            "isolate": {"type": "boolean"},
            "kind": {"type": "string", "enum": ["child", "independent", "shadow", "fork"], "description": "child (default), independent (no parent edge, depth 0), shadow (watches a thread), fork (continues another thread)."},
            "watch": {"type": "string", "description": "Thread id the shadow watches, or the source thread for a fork. Required for shadow and fork."},
            "intervene": {"type": "boolean", "description": "Shadow only: may it steer the watched thread."},
            "native": {"type": "boolean", "description": "Independent only (default true): open it as a native chat of its provider, listed in the chat panel like a HUD-made chat. false runs it as worker turns."},
        }},
    }),
    "thread_digest": (lambda **kw: __import__("worker_supervision.thread_digest", fromlist=["x"]).t_thread_digest(**kw), {
        "description": "On-demand thread digest: pending lifecycle events + last flushed digest for a thread (all threads if empty). flush=true flushes now; question asks a targeted question (Tier 1 if configured, else structured Tier 0).",
        "inputSchema": {"type": "object", "properties": {
            "thread": {"type": "string"}, "flush": {"type": "boolean", "default": False}, "question": {"type": "string"}}},
    }),
    "thread_send": (lambda **kw: importlib.import_module("threads.spawn").t_thread_send(**kw), {
        "description": "Give an existing thread new work or a result. It lands in the thread's inbox and the thread wakes on its own "
                       "conversation: one record, no new chain. Takes thread_<6hex>, a thread name, or a worker id of an older thread "
                       "(that thread is moved into a native record first).",
        "inputSchema": {"type": "object", "required": ["thread", "text"], "properties": {
            "thread": {"type": "string"}, "text": {"type": "string"}}},
    }),
    "close_thread": (lambda **kw: importlib.import_module("threads.spawn").t_thread_close(**kw), {
        "description": "Close a thread for good: status stopped, inbox cleared, pending wake cancelled, active run stopped, child threads closed too (cascade). A closed thread is never woken, doctored or relaunched.",
        "inputSchema": {"type": "object", "required": ["thread"], "properties": {
            "thread": {"type": "string"}, "reason": {"type": "string"}, "cascade": {"type": "boolean", "default": True}}},
    }),
    "reopen_thread": (lambda **kw: importlib.import_module("threads.spawn").t_thread_reopen(**kw), {
        "description": "Reopen a closed thread for fresh work with its memory, without re-running old work: status idle, stale inbox/pending wakes cleared, closed_at kept.",
        "inputSchema": {"type": "object", "required": ["thread"], "properties": {
            "thread": {"type": "string"},
            "message": {"type": "string"},
            "text": {"type": "string"},
            "provider": {"type": "string"},
            "model": {"type": "string"},
            "reason": {"type": "string"},
            "max_tokens": {"type": "integer"},
            "max_seconds": {"type": "integer"},
            "max_tool_calls": {"type": "integer"},
        }},
    }),
    "task_add": (lambda **kw: __import__("threads.tasks", fromlist=["t_task_add"]).t_task_add(**kw), {
        "description": "Add a task to the shared task departure board (HUD Tasks page). Status: todo, doing, research, blocked, stalled (rate limit/unfinished), handoff, migrate, done, dropped, scrapped.",
        "inputSchema": {"type": "object", "required": ["title"], "properties": {"title": {"type": "string"}, "thread": {"type": "string", "description": "Thread/chat alias or id the task belongs to."}, "status": {"type": "string", "enum": ["todo", "doing", "research", "blocked", "stalled", "handoff", "migrate", "done", "dropped", "scrapped"]}, "track": {"type": "string", "default": "main"}, "owner": {"type": "string"}, "flags": {"type": "array", "items": {"type": "string"}, "description": "Flags (bare name or name:value, e.g. snoozed:1764000000, superseded:t_abc, delegated:worker_x, transformed:t_old, schedule:sch_1): teamwork, priority, settled, ignored, snoozed, trigger, schedule, needs_review, uncommitted, discarded, superseded, delegated, transformed, unresolved, abandoned."}, "due": {"type": "string"}, "detail": {"type": "string", "description": "Free-text plan notes or details (max 4000 chars)."}}},
    }),
    "task_update": (lambda **kw: __import__("threads.tasks", fromlist=["t_task_update"]).t_task_update(**kw), {
        "description": "Change a board task's status, title, flags, owner, due date, or detail.",
        "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}, "status": {"type": "string", "enum": ["todo", "doing", "research", "blocked", "stalled", "handoff", "migrate", "done", "dropped", "scrapped"]}, "title": {"type": "string"}, "flags_add": {"type": "array", "items": {"type": "string"}, "description": "Flags to add (bare name or name:value): teamwork, priority, settled, ignored, snoozed, trigger, schedule, needs_review, uncommitted, discarded, superseded, delegated, transformed, unresolved, abandoned."}, "flags_remove": {"type": "array", "items": {"type": "string"}, "description": "Flags to remove (bare name or name:value): teamwork, priority, settled, ignored, snoozed, trigger, schedule, needs_review, uncommitted, discarded, superseded, delegated, transformed, unresolved, abandoned."}, "owner": {"type": "string"}, "due": {"type": "string"}, "detail": {"type": "string", "description": "Free-text plan notes or details (max 4000 chars); pass empty string to clear."}}},
    }),
    "task_get": (lambda **kw: __import__("threads.tasks", fromlist=["t_task_get"]).t_task_get(**kw), {
        "description": "Get a single board task by id, including its detail.",
        "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}},
    }),
    "worker_step": (lambda **kw: __import__("workers.steps", fromlist=["t_worker_step"]).t_worker_step(**kw), {
        "description": "Workers: report a step of your [SUBWAY STEPS] plan (ok|failed|skipped) and get the next step with the previous output.",
        "inputSchema": {"type": "object", "required": ["n", "status"], "properties": {"n": {"type": "integer"}, "status": {"type": "string", "enum": ["ok", "failed", "skipped"]}, "output": {"type": "string"}}},
    }),
    "task_list": (lambda **kw: __import__("threads.tasks", fromlist=["t_task_list"]).t_task_list(**kw), {
        "description": "List board tasks as a table, optionally for one thread, or pass id for a single task with its detail.",
        "inputSchema": {"type": "object", "required": [], "properties": {"thread": {"type": "string"}, "include_archived": {"type": "boolean", "default": False}, "id": {"type": "string", "description": "Optional task id to show a single task with its detail."}}},
    }),
    "my_state": (lambda **kw: _my_state(str(kw.get("chat_id") or "").strip()), {
        "description": "This chat's live workers, spawned threads and open tasks in <=20 lines. Call after compaction or when results pile up.",
        "inputSchema": {"type": "object", "required": [], "properties": {"chat_id": {"type": "string", "description": "Chat/session id; defaults to the caller's own chat."}}},
    }),
    "locate": (lambda **kw: __import__("locate").t_locate(**kw), {
        "description": "Find where code for a task lives without reading files: ranks path:symbol by keyword hits (model-free). Feed results to spin_worker code=[...].",
        "inputSchema": {"type": "object", "required": ["keywords"], "properties": {
            "keywords": {"type": "array", "items": {"type": "string"}},
            "project_dir": {"type": "string"}, "limit": {"type": "integer", "default": 20}}}
    }),
    "apply_edits": (lambda **kw: __import__("apply_edits").t_apply_edits(**kw), {
        "description": "Apply exact old->new edits without a model (each old must match once), run verify, revert on failure, optional commit. Use when the brief already holds the code.",
        "inputSchema": {"type": "object", "required": ["edits"], "properties": {
            "edits": {"type": "array", "items": {"type": "object", "required": ["path", "old", "new"], "properties": {
                "path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}}}},
            "verify": {"type": "string"}, "commit": {"type": "string"}, "project_dir": {"type": "string"}}}
    }),
    "distill_worker": (lambda **kw: __import__("workers.distill", fromlist=["t_distill_worker"]).t_distill_worker(**kw), {
        "description": "Draft a reusable SKILL.md from a finished worker run (brief, verify, files, steps, pitfalls, outcome), model-free. save=true writes it to the distilled skills folder.",
        "inputSchema": {"type": "object", "required": ["worker_id"], "properties": {
            "worker_id": {"type": "string"}, "name": {"type": "string"},
            "save": {"type": "boolean", "default": False}, "root": {"type": "string"}}}
    }),
    "task_archive": (lambda **kw: __import__("threads.tasks", fromlist=["t_task_archive"]).t_task_archive(**kw), {
        "description": "Archive board tasks by id (list or comma-separated).",
        "inputSchema": {"type": "object", "required": ["ids"], "properties": {"ids": {"type": ["array", "string"], "items": {"type": "string"}}}},
    }),
    "task_share": (lambda **kw: __import__("threads.tasks", fromlist=["t_task_share"]).t_task_share(**kw), {
        "description": "Export board tasks (one thread or all) as a markdown table to share.",
        "inputSchema": {"type": "object", "required": [], "properties": {"thread": {"type": "string"}}},
    }),
    "schedule_add": (lambda **kw: __import__("schedules").t_schedule_add(**kw), {
        "description": "Add a station cron schedule. Kinds: spin (worker), note (to=), tool (tool=).",
        "inputSchema": {"type": "object", "required": ["name", "cron"], "properties": {"to": {"type": "string", "description": "Deliver the prompt as a note to this chat (@alias or id) instead of spinning a worker; use it to wake a chat, e.g. when a usage limit resets."}, 
            "name": {"type": "string", "description": "Schedule name; used as worker role."},
            "cron": {"type": "string", "description": "5-field cron (min hour dom month dow), optional CRON_TZ=Area/City prefix."},
            "prompt": {"type": "string", "description": "Prompt passed to the spun worker."},
            "provider": {"type": "string", "default": "auto"},
            "model": {"type": "string", "default": ""},
            "max_tokens": {"type": "integer"},
            "max_seconds": {"type": "integer"},
            "max_tool_calls": {"type": "integer"},
            "goal": {"type": "string", "description": "A durable goal: each run sees it and the previous run's report; the schedule stops when a run reports GOAL MET"},
            "max_runs": {"type": "integer"},
            "tool": {"type": "object", "description": "Run one tool at the cron time instead of a worker: {server: 'subway' or a hub server like 'apify', tool, arguments}. Result goes to `to` as a note and to last_result."},
        }},
    }),
    "schedule_list": (lambda **kw: __import__("schedules").t_schedule_list(**kw), {
        "description": "List station cron schedules.",
        "inputSchema": {"type": "object", "required": [], "properties": {}},
    }),
    "schedule_remove": (lambda **kw: __import__("schedules").t_schedule_remove(**kw), {
        "description": "Remove a station cron schedule by id.",
        "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}},
    }),
    "schedule_toggle": (lambda **kw: __import__("schedules").t_schedule_toggle(**kw), {
        "description": "Enable or disable a station cron schedule.",
        "inputSchema": {"type": "object", "required": ["id", "enabled"], "properties": {"id": {"type": "string"}, "enabled": {"type": "boolean"}}},
    }),
    "spin_batch": (t_spin_batch, {
        "description": "Queue a big job for a local model: files are split into chunks that fit in memory and processed one at a time, "
                       "saved as they finish so it can resume. Use it for repetitive work over many documents. Needs your user's approval.",
        "inputSchema": {"type": "object", "required": ["role", "prompt", "input_glob", "output_file"], "properties": {
            "role": {"type": "string", "description": "Short label for the job."},
            "prompt": {"type": "string", "description": "What to do with each chunk."},
            "input_glob": {"type": "string", "description": "Files to process, relative to project_dir, e.g. 'docs/**/*.txt'."},
            "output_file": {"type": "string", "description": "JSONL file for results. Re-running with the same file resumes."},
            "model": {"type": "string", "description": "Ollama model name. Omit to use the largest general model that fits."},
            "project_dir": {"type": "string"},
            "track": {"type": "string", "default": "main"},
            "timeout_seconds": {"type": "integer", "default": 0, "description": "0 means no limit."},
            "merge_prompt": {"type": "string", "default": "", "description": "Prompt to summarize or merge chunk results into one document once finished."},
        }},
    }),
    "spin_swarm": (t_spin_swarm, {
        "description": "Queue a group of workers for one task. In god mode, call it without subtasks to learn how many the task can use, "
                       "then call again with subtasks that don't overlap. Your user never has to pick a number.",
        "inputSchema": {"type": "object", "required": ["role", "prompt"], "properties": {
            "role": {"type": "string"}, "prompt": {"type": "string", "description": "The overall goal."},
            "provider": {"type": "string", "default": "auto"}, "track": {"type": "string", "default": "main"},
            "project_dir": {"type": "string"}, "mode": {"type": "string", "enum": ["standard", "god"], "default": "standard"},
            "subtasks": {"type": "array", "items": {"type": "string"}, "description": "One non-overlapping part per worker."},
            "max_tokens_each": {"type": "integer", "default": 0}, "permission_mode": {"type": "string", "enum": ["ask", "auto_safe", "auto_approve"]},
            "priority": {"type": "string", "enum": ["urgent", "normal", "low"], "default": "normal", "description": "Worker priority: urgent, normal, or low."},
            "code": {"type": "array", "items": {"type": "string"}, "description": "Code packets as path:symbol; each worker gets the exact code, so it never searches."},
        }},
    }),
    "run_concurrent": (t_run_concurrent, {
        "description": "Run multiple independent sub-tasks concurrently using isolated workers. Refuses dependent tasks (depends_on, after_worker, wait_for) or tasks with overlapping target files.",
        "inputSchema": {"type": "object", "required": ["tasks"], "properties": {
            "tasks": {
                "type": "array",
                "items": {"type": "object"},
                "description": "List of task dicts (each with prompt, role, files, provider, model, max_tokens, etc.)."
            },
            "track": {"type": "string", "default": "main", "description": "Shared context track name."},
            "auto_schedule": {"type": "boolean", "description": "Default: plain fan-out, and coupled tasks are scheduled instead of refused. true: always schedule; false: refuse coupled tasks. Order coupled tasks (shared files/imports) into waves; independent ones still run at once."},
        }},
    }),
    "stop_worker": (t_stop_worker, {
        "description": "Stop a running worker's process.",
        "inputSchema": {"type": "object", "required": ["worker_id"], "properties": {
            "worker_id": {"type": "string", "description": "Worker ID to stop."},
            "reason": {"type": "string", "description": "Why it's being stopped."},
            "cascade": {"type": "boolean", "default": False, "description": "If true, also cancel chained follow-up steps (including after='any' units) and stop/reject active sub-workers."},
        }},
    }),
    "instruct_worker": (t_instruct_worker, {
        "description": "Recall a running worker or stack instructions onto it.",
        "inputSchema": {"type": "object", "required": ["worker_id", "text"], "properties": {
            "worker_id": {"type": "string", "description": "Worker ID to instruct"},
            "text": {"type": "string", "description": "Instruction text"},
            "now": {"type": "boolean", "default": False, "description": "True to recall immediately, False to stack onto worker"},
            "attachments": {"type": "array", "items": {"type": "string"}, "description": "Absolute paths returned by /api/composer/upload."},
        }}
    }),
    "spin_iteration": (t_spin_iteration, {
        "description": "Give the same task to 2-4 participants (capable agents). Each works in its own isolated "
                       "worktree, then every participant reviews, critiques and scores the others plus itself. "
                       "They revise and keep improving round over round until someone clears the goal threshold, "
                       "a round limit, a stall, or a budget stops it. No auto-merge: all branches are kept and a "
                       "final report ranks participants. The first round's work needs your approval; later rounds "
                       "launch on their own.",
        "inputSchema": {"type": "object", "required": ["task", "participants"], "properties": {
            "task": {"type": "string", "description": "The task every participant attempts."},
            "participants": {"type": "array", "minItems": 2, "maxItems": 4,
                              "items": {"type": "object", "required": ["provider"], "properties": {
                                  "provider": {"type": "string"},
                                  "model": {"type": "string"},
                                  "effort": {"type": "string", "enum": ["auto", "low", "medium", "high", "max"]},
                                  "role": {"type": "string"},
                              }},
                              "description": "2-4 participants, each {provider, model?, effort?, role?}."},
            "threshold": {"type": "number", "description": "Omitted: Settings > Workers > Delegation. Self-score and peer-mean score both need to clear this (0-1, or 1-10 read as out of 10) to converge."},
            "max_rounds": {"type": "integer", "description": "Omitted: Settings > Workers > Delegation. Maximum rounds to run; 0 means no limit."},
            "stall_rounds": {"type": "integer", "description": "Omitted: Settings > Workers > Delegation. Rounds in a row with no gain in the best peer score before stopping; 0 never stops on a stall."},
            "round_seconds": {"type": "integer", "description": "Omitted: Settings > Workers > Delegation. Seconds budget per round (split across phases); 0 means no cap."},
            "round_tokens": {"type": "integer", "description": "Omitted: Settings > Workers > Delegation. Token budget per round (split across phases); 0 means no cap."},
            "overseer": {"type": ["object", "string"], "description": "Optional overseer spun once on finish: {provider, model?, effort?} or JSON string."},
            "overseer_provider": {"type": "string", "description": "Flat form of overseer.provider, used when overseer is not given."},
            "overseer_model": {"type": "string", "description": "Flat form of overseer.model."},
            "overseer_effort": {"type": "string", "enum": ["auto", "low", "medium", "high", "max"], "description": "Flat form of overseer.effort."},
            "rubric": {"type": "string", "description": "Freeform scoring rubric shown to every participant."},
            "track": {"type": "string", "default": "main"},
            "budget_per_phase": {"type": "number", "default": 0, "description": "USD cap per participant per phase. 0 means unlimited."},
            "project_dir": {"type": "string", "description": "Working directory (default: current workspace)."},
            "code": {"type": "array", "items": {"type": "string"}, "description": "Code packets as path:symbol; each worker gets the exact code, so it never searches."},
        }},
    }),
    "stop_iteration": (t_stop_iteration, {
        "description": "Stop an ongoing iteration, halting its pending workers, updating status to stopped, and recording a final report without spinning an overseer.",
        "inputSchema": {"type": "object", "required": ["iteration_id"], "properties": {
            "iteration_id": {"type": "string", "description": "Iteration ID to stop."},
        }},
    }),
    "on_worker_done": (t_on_worker_done, {
        "description": "Attach follow-up worker steps to a running or queued worker, or fire them at once if it already finished.",
        "inputSchema": {"type": "object", "required": ["worker_id"], "properties": {
            "worker_id": {"type": "string", "description": "Worker ID to attach the steps to."},
            "then": {"type": "string", "description": "JSON list of follow-up steps, in the same form as spin_worker's then. Each step: role, prompt, provider, model, when, include, other_provider, max_tokens, verdict, capabilities, effort, then."},
        }},
    }),
    "permission_requests": (t_permission_requests, {
        "description": "List permission requests from spun workers that are waiting on your user.",
        "inputSchema": {"type": "object", "properties": {
            "worker_id": {"type": "string", "description": "Only this worker's requests."},
        }},
    }),
    "answer_permission": (t_answer_permission, {
        "description": "Pass on your user's answer to a worker's permission request. Ask them first: never decide for them.",
        "inputSchema": {"type": "object", "required": ["request_id", "decision"], "properties": {
            "request_id": {"type": "string"},
            "decision": {"type": "string", "enum": ["allow", "allow_always", "deny"]},
        }},
    }),
    "watch_workers": (t_watch_workers, {
        "description": "Wait up to wait_seconds for a worker's permission request or for a worker to finish.",
        "inputSchema": {"type": "object", "properties": {
            "wait_seconds": {"type": "integer", "default": 50},
        }},
    }),
    "quota_status": (t_quota_status, {
        "description": "Real session and weekly limits, token counts, and data freshness for each LLM client detected on this machine.",
        "inputSchema": {"type": "object", "properties": {"source": READ_SOURCE,
            "session_id": {"type": "string", "description": "Optional collaboration session id; adds per-sender lending cap block."},
            "sender": {"type": "string", "description": "Optional device_id to limit the cap block to one sender."}}},
    }),
    "set_quota": (t_set_quota, {
        "description": "Record limits by hand for a client that can't report them. Live readings always take priority.",
        "inputSchema": {"type": "object", "required": ["category"], "properties": {
            "category": {"type": "string", "enum": ["claude", "antigravity", "opencode", "kimi", "copilot"]},
            "weekly_left_pct": {"type": "number", "description": "Percentage remaining of weekly quota (0-100)."},
            "session_5h_left_pct": {"type": "number", "description": "Percentage remaining of 5-hour session quota (0-100)."},
            "daily_theos": {"type": "integer", "description": "DeepAI daily Theos allowance."},
        }},
    }),
    "approve_worker": (t_approve_worker, {
        "description": "Launch a pending worker with the approval code your user read from the Live HUD or their terminal. "
                       "Never guess a code or read it from files: if you don't have one, ask your user.",
        "inputSchema": {"type": "object", "required": ["worker_id", "approval_code"], "properties": {
            "worker_id": {"type": "string", "description": "Worker ID to approve. Use worker_x@station for a worker on a linked station."},
            "approval_code": {"type": "string", "description": "Six-character code from your user."},
        }},
    }),
    "reject_worker": (t_reject_worker, {
        "description": "Reject a pending worker, or stop it if it's already running.",
        "inputSchema": {"type": "object", "required": ["worker_id"], "properties": {
            "worker_id": {"type": "string", "description": "Worker ID to reject. Use worker_x@station for a worker on a linked station."},
            "reason": {"type": "string", "description": "Cancellation reason."},
        }},
    }),
    "await_worker": (t_await_worker, {
        "description": "Block until a worker finishes and return its own final report. This is the native subagent shape: spawn, then one call that returns the result, instead of waiting for a later wake.",
        "inputSchema": {"type": "object", "required": ["worker_id"], "properties": {
            "worker_id": {"type": "string", "description": "Worker ID, e.g. worker_ab12cd."},
            "timeout_seconds": {"type": "integer", "default": 600, "description": "Give up after this long and report the worker's last state."},
            "follow_chain": {"type": "boolean", "default": True, "description": "Follow then=/unit chains to their last worker (default true)."},
        }},
    }),
    "worker_status": (t_worker_status, {
        "description": "Check execution status, exit codes and log tails of workers, including archived ones.",
        "inputSchema": {"type": "object", "properties": {
            "worker_id": {"type": "string", "description": "Specific worker ID to inspect, or omit to list all. Use worker_x@station for a worker on a linked station."},
            "track": {"type": "string", "description": "Filter by shared context track name."},
            "all": {"type": "boolean", "default": False, "description": "Include all workers including archived."},
        }},
    }),
    "collect_reports": (t_collect_reports, {
        "description": "Collect completion reports from your newest workers on a track (bounded; worker_ids for specific ones).",
        "inputSchema": {"type": "object", "properties": {
            "track": {"type": "string", "default": "main", "description": "Track name or 'all'."},
            "wait": {"type": "boolean", "default": False, "description": "Wait up to 15s for running workers to finish."},
            "worker_ids": {"type": "array", "items": {"type": "string"}, "description": "Only these workers (any number)."},
            "limit": {"type": "integer", "default": 10, "description": "Newest N of your workers (max 50)."},
        }},
    }),
    "estimate_complexity": (t_estimate_complexity, {
        "description": "Recommend effort, tier, and provider for a task. Advisory only: it never changes permissions.",
        "inputSchema": {"type": "object", "required": ["prompt"], "properties": {
            "prompt": {"type": "string", "description": "Task description to evaluate."},
            "role": {"type": "string", "description": "Optional worker role."},
        }},
    }),
    "escalate_worker": (t_escalate_worker, {
        "description": "Stop a struggling worker and queue a stronger successor with its context, for your user's approval.",
        "inputSchema": {"type": "object", "required": ["worker_id"], "properties": {
            "worker_id": {"type": "string", "description": "Target worker ID to escalate."},
            "new_effort": {"type": "string", "enum": ["medium", "high", "max"], "default": "max"},
            "new_mode": {"type": "string", "enum": ["standard", "god"], "default": "god"},
            "reason": {"type": "string", "description": "Why escalation was triggered."},
            "successor_provider": {"type": "string", "enum": ["auto", "claude", "opencode", "antigravity"], "default": "auto"},
        }},
    }),
    "join_track": (t_join_track, {
        "description": "Subscribe this station to a shared multi-agent decision track and receive current track state.",
        "inputSchema": {"type": "object", "properties": {
            "track": {"type": "string", "default": "main", "description": "Track name (e.g. 'main', 'pr')."},
            "station_id": {"type": "string", "description": "Station ID or alias (default: self)."},
        }},
    }),
    "broadcast_track": (t_broadcast_track, {
        "description": "Publish a decision, milestone, or file modification to a shared multi-agent track. "
                       "Only post what is true: other agents treat the ledger as fact, so tests belong on their own track.",
        "inputSchema": {"type": "object", "required": ["message"], "properties": {
            "message": {"type": "string", "description": "Summary of decision or progress update."},
            "track": {"type": "string", "default": "main"},
            "files": {"type": "array", "items": {"type": "string"}, "description": "List of files touched or claimed."},
            "decisions": {"type": "array", "items": {"type": "string"}, "description": "Architectural rulings or commitments."},
            "station_id": {"type": "string", "description": "Author station ID or alias."},
            "session_id": {"type": "string", "description": "Session to attribute the entry to."},
        }},
    }),
    "read_track": (t_read_track, {
        "description": "Read latest synchronized decisions and status dispatches from a shared context track.",
        "inputSchema": {"type": "object", "properties": {
            "track": {"type": "string", "default": "main"},
            "limit": {"type": "integer", "default": 15},
            "since_timestamp": {"type": "number", "default": 0.0},
        }},
    }),
    "app_action": (t_app_action, {
        "description": "Run a gated action on a connected/discovered local app (e.g. Calendar create_event, Reminders create_reminder, open, or safe AppleScript without shell). Runs in the background by default; pass foreground=true only when the user asks to see the app.",
        "inputSchema": {"type": "object", "properties": {
            "app_id": {"type": "string", "description": "App id or name (e.g. 'calendar', 'reminders')."},
            "action": {"type": "string", "default": "run", "description": "Action: open, create_event, create_reminder, or run."},
            "title": {"type": "string", "default": "", "description": "Event/reminder title."},
            "date": {"type": "string", "default": "", "description": "Date/time string for calendar events."},
            "notes": {"type": "string", "default": "", "description": "Notes/body text."},
            "list_name": {"type": "string", "default": "", "description": "Optional Reminders list name."},
            "script": {"type": "string", "default": "", "description": "Optional AppleScript (shell execution forbidden)."},
            "foreground": {"type": "boolean", "default": False, "description": "Bring the app to the front (use when the user says open/launch/show it in the foreground or 'take me to' the app). Default runs hidden in the background and keeps the user's screen."},
            "uri": {"type": "string", "default": "", "description": "Spotify: play/queue a spotify: URI without showing Spotify (used by play_uri and queue; may also be passed via script)."},
            "restart": {"type": "boolean", "default": False, "description": "Spotify: quit and relaunch with the debug port if Spotify is already running without it."},
        }, "required": ["app_id"]},
    }),
    "hud_status": (t_hud_status, {
        "description": "Snapshot departure-board view of active lines, file leases, worker swarms, and shared tracks.",
        "inputSchema": {"type": "object", "properties": {
            "project": {"type": "string", "description": "Optional project filter."},
        }},
    }),
    "start_hud": (t_start_hud, {
        "description": "Start the Live HUD dashboard. Ask your user first: it isn't started automatically.",
        "inputSchema": {"type": "object", "properties": {
            "port": {"type": "integer", "description": "Port to use (default 7890)."},
        }},
    }),
    "restart_hud": (t_restart_hud, {
        "description": "Stop any stale HUD/server process on the port, reload live modules, and start the latest Subway HUD server cleanly.",
        "inputSchema": {"type": "object", "properties": {
            "port": {"type": "integer", "description": "Port to use (default 7890)."},
        }},
    }),
    "run_server": (t_run_server, {
        "description": "Run or restart the latest Subway HUD server cleanly, reloading live modules.",
        "inputSchema": {"type": "object", "properties": {
            "port": {"type": "integer", "description": "Port to use (default 7890)."},
        }},
    }),
    "copilot_inline": (t_copilot_inline, {
        "description": "Request a small single-file inline code completion fill from Copilot (LSP first, then VS Code extension). Only implementer workers may call this. If unavailable, write the fill yourself.",
        "inputSchema": {"type": "object", "required": ["worker_id", "prompt"], "properties": {
            "worker_id": {"type": "string", "description": "Worker ID of the calling implementer."},
            "prompt": {"type": "string", "description": "Prompt or instruction describing the fill."},
            "prefix": {"type": "string", "description": "Code preceding the cursor/fill point."},
            "suffix": {"type": "string", "description": "Code following the cursor/fill point."},
            "filepath": {"type": "string", "description": "Target single file path."}
        }}
    }),
    "routing_weights": (t_routing_weights, {
        "description": "Inspect learned adaptive routing weights, run counts, and explanations.",
        "inputSchema": {"type": "object", "properties": {
            "role": {"type": "string", "description": "Filter by target role or role category.", "default": ""},
            "complexity": {"type": "string", "description": "Filter by task complexity tier (e.g. low, medium, high, frontier).", "default": ""},
        }}
    }),
    "mail_post": (t_mail_post, {
        "description": "Queue a scheduled or event-driven task in the persistent HUD mailbox.",
        "inputSchema": {"type": "object", "required": ["role", "prompt", "condition_type", "condition"], "properties": {
            "role": {"type": "string", "description": "Short worker role title (2-5 words)."},
            "prompt": {"type": "string", "description": "Full self-contained instructions for the worker when fired."},
            "provider": {"type": "string", "default": "auto", "description": "Target provider ('auto', 'claude', 'antigravity', 'opencode', 'copilot', 'local', or custom id)."},
            "model": {"type": "string", "default": "", "description": "Optional specific model identifier."},
            "condition_type": {"type": "string", "enum": ["time", "worker_done", "ledger_message", "file_change", "token_warning", "allowance_return", "usage_rise", "github"], "description": "Event or schedule condition that triggers the task."},
            "condition": {"type": "object", "description": "Condition parameters."},
            "to_chat": {"type": "string", "description": "Optional chat id/alias: deliver the prompt as a message into that chat instead of starting a worker."},
            "track": {"type": "string", "default": "main"},
            "project_dir": {"type": "string", "default": ""},
            "effort": {"type": "string", "enum": ["auto", "low", "medium", "high"], "default": "auto"},
            "isolate": {"type": "boolean", "default": True},
            "private": {"type": "boolean", "default": False},
            "permission_mode": {"type": "string", "enum": ["", "ask", "auto_safe", "auto_approve"], "default": ""},
            "capabilities": {"type": "array", "items": {"type": "string"}},
            "max_tokens": {"type": "integer", "default": 0},
            "max_seconds": {"type": "integer", "default": 0},
            "max_tool_calls": {"type": "integer", "default": 0},
            "budget_session_pct": {"type": "number"},
            "budget_weekly_pct": {"type": "number"},
            "max_budget_usd": {"type": "number"},
            "review": {"type": "string", "default": ""},
            "then": {"type": "string", "default": ""}
        }}
    }),
    "post_mail": (t_post_mail, {
        "description": "Queue a scheduled or event-driven task in the persistent HUD mailbox.",
        "inputSchema": {"type": "object", "required": ["prompt", "condition_type", "condition"], "properties": {
            "role": {"type": "string", "default": "", "description": "Short worker role title (2-5 words). Defaults to 'Chat message' when to_chat is set."},
            "prompt": {"type": "string", "description": "Full self-contained instructions for the worker when fired, or the message text when to_chat is set."},
            "to_chat": {"type": "string", "default": "", "description": "to_chat: deliver the prompt as a message into that chat (id, @alias, or self) instead of starting a worker. An offline chat is woken only if the user allows it in the HUD (mail.wake_offline)."},
            "provider": {"type": "string", "default": "auto", "description": "Target provider ('auto', 'claude', 'antigravity', 'opencode', 'copilot', 'local', or custom id)."},
            "model": {"type": "string", "default": "", "description": "Optional specific model identifier."},
            "condition_type": {"type": "string", "enum": ["time", "worker_done", "ledger_message", "file_change", "token_warning", "allowance_return", "usage_rise", "chat_idle", "github"], "description": "Event or schedule condition that triggers the task."},
            "condition": {"type": "object", "description": "Condition parameters."},
            "track": {"type": "string", "default": "main"},
            "project_dir": {"type": "string", "default": ""},
            "effort": {"type": "string", "enum": ["auto", "low", "medium", "high"], "default": "auto"},
            "isolate": {"type": "boolean", "default": True},
            "private": {"type": "boolean", "default": False},
            "permission_mode": {"type": "string", "enum": ["", "ask", "auto_safe", "auto_approve"], "default": ""},
            "capabilities": {"type": "array", "items": {"type": "string"}},
            "max_tokens": {"type": "integer", "default": 0},
            "max_seconds": {"type": "integer", "default": 0},
            "max_tool_calls": {"type": "integer", "default": 0},
            "budget_session_pct": {"type": "number"},
            "budget_weekly_pct": {"type": "number"},
            "max_budget_usd": {"type": "number"},
            "review": {"type": "string", "default": ""},
            "then": {"type": "string", "default": ""}
        }}
    }),
    "mail_list": (t_mail_list, {
        "description": "List mailbox items with state, waiting reason, and next check time.",
        "inputSchema": {"type": "object", "properties": {
            "state": {"type": "string", "enum": ["all", "active", "queued", "waiting", "running", "done", "dropped", "cancelled"], "default": "all"},
            "track": {"type": "string", "default": ""},
            "limit": {"type": "integer", "default": 50}
        }}
    }),
    "list_mail": (t_list_mail, {
        "description": "List mailbox items with state, waiting reason, and next check time.",
        "inputSchema": {"type": "object", "properties": {
            "state": {"type": "string", "enum": ["all", "active", "queued", "waiting", "running", "done", "dropped", "cancelled"], "default": "all"},
            "track": {"type": "string", "default": ""},
            "limit": {"type": "integer", "default": 50}
        }}
    }),
    "mail_ack": (t_mail_ack, {
        "description": "Confirm you received and handled a mailbox message delivered to this chat (the message names the mail_id).",
        "inputSchema": {"type": "object", "required": ["mail_id"], "properties": {
            "mail_id": {"type": "string", "description": "Mailbox item ID from the delivered message (e.g. 'mail_a1b2c3d4')."}
        }}
    }),
    "mail_cancel": (t_mail_cancel, {
        "description": "Cancel a queued or waiting mailbox item so it never runs.",
        "inputSchema": {"type": "object", "required": ["mail_id"], "properties": {
            "mail_id": {"type": "string", "description": "Mailbox item ID (e.g. 'mail_a1b2c3d4')."},
            "reason": {"type": "string", "default": "Cancelled by user/agent"}
        }}
    }),
    "cancel_mail": (t_cancel_mail, {
        "description": "Cancel a queued or waiting mailbox item so it never runs.",
        "inputSchema": {"type": "object", "required": ["mail_id"], "properties": {
            "mail_id": {"type": "string", "description": "Mailbox item ID (e.g. 'mail_a1b2c3d4')."},
            "reason": {"type": "string", "default": "Cancelled by user/agent"}
        }}
    }),
    "mail_edit": (t_mail_edit, {
        "description": "Edit task parameters, target provider/model, or condition of a queued or waiting mailbox item.",
        "inputSchema": {"type": "object", "required": ["mail_id"], "properties": {
            "mail_id": {"type": "string", "description": "Mailbox item ID to update."},
            "role": {"type": "string"},
            "prompt": {"type": "string"},
            "provider": {"type": "string"},
            "model": {"type": "string"},
            "condition_type": {"type": "string", "enum": ["time", "worker_done", "ledger_message", "file_change", "token_warning", "allowance_return", "usage_rise", "github"]},
            "condition": {"type": "object"},
            "track": {"type": "string"},
            "effort": {"type": "string", "enum": ["auto", "low", "medium", "high"]},
            "isolate": {"type": "boolean"},
            "private": {"type": "boolean"},
            "permission_mode": {"type": "string", "enum": ["", "ask", "auto_safe", "auto_approve"]},
            "max_tokens": {"type": "integer"},
            "max_seconds": {"type": "integer"},
            "max_tool_calls": {"type": "integer"}
        }}
    }),
    "edit_mail": (t_edit_mail, {
        "description": "Edit task parameters, target provider/model, or condition of a queued or waiting mailbox item.",
        "inputSchema": {"type": "object", "required": ["mail_id"], "properties": {
            "mail_id": {"type": "string", "description": "Mailbox item ID to update."},
            "role": {"type": "string"},
            "prompt": {"type": "string"},
            "provider": {"type": "string"},
            "model": {"type": "string"},
            "condition_type": {"type": "string", "enum": ["time", "worker_done", "ledger_message", "file_change", "token_warning", "allowance_return", "usage_rise", "github"]},
            "condition": {"type": "object"},
            "track": {"type": "string"},
            "effort": {"type": "string", "enum": ["auto", "low", "medium", "high"]},
            "isolate": {"type": "boolean"},
            "private": {"type": "boolean"},
            "permission_mode": {"type": "string", "enum": ["", "ask", "auto_safe", "auto_approve"]},
            "max_tokens": {"type": "integer"},
            "max_seconds": {"type": "integer"},
            "max_tool_calls": {"type": "integer"}
        }}
    }),

}


_REPEAT_GUARD_LOCK = threading.Lock()
_REPEAT_GUARD: Dict[str, List[Tuple[float, str]]] = {}
# Tools that can block for minutes. The read loop dispatches these off-thread, so the
# elicitation reply a waiting worker needs still gets read (cli_tools.main).
SLOW_TOOLS = {"spin_worker", "collect_reports", "await_worker", "remote_exec", "remote_test"}

_REPEAT_GUARD_TOOLS = {
    "hud_status", "worker_status", "list_chats", "list_terminals",
    "quota_status", "collect_reports", "read_chat", "search_chat",
}
_REPEAT_GUARD_WINDOW = 120.0
_REPEAT_GUARD_LIMIT = 3
_REPEAT_GUARD_KEEP = 5


def _repeat_guard_hash(args: Dict[str, Any]) -> str:
    try:
        raw = json.dumps(args, sort_keys=True, default=str, separators=(",", ":"))
    except Exception:
        raw = repr(args)
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


def _repeat_guard_check(name: str, args: Dict[str, Any]) -> Optional[str]:
    """Tool-dispatch guard: refuse identical expensive repeat calls within the window."""
    now = time.time()
    ah = _repeat_guard_hash(args)
    with _REPEAT_GUARD_LOCK:
        hist = _REPEAT_GUARD.get(name) or []
        if not hist or hist[-1][1] != ah:
            hist = [(now, ah)]
        else:
            hist = [e for e in hist if now - e[0] <= _REPEAT_GUARD_WINDOW and e[1] == ah]
            hist.append((now, ah))
        hist = hist[-_REPEAT_GUARD_KEEP:]
        _REPEAT_GUARD[name] = hist
        n = len(hist)
        if n >= _REPEAT_GUARD_LIMIT:
            return (
                f"[REPEAT GUARD] You have called '{name}' {n} times in the last 2 minutes "
                "with identical arguments. The result will not change. If you are stuck in "
                "a call loop: route your intended action through a different tool "
                "(e.g. codemode), or use the cached output you already have. "
                "State what decision this call was supposed to inform."
            )
    return None


def _repeat_guard_wrap(name: str, fn: Callable[..., str]) -> Callable[..., str]:
    def wrapped(**args: Any) -> str:
        refusal = _repeat_guard_check(name, args)
        if refusal is not None:
            return refusal
        return fn(**args)

    wrapped.__name__ = getattr(fn, "__name__", name)
    wrapped.__doc__ = getattr(fn, "__doc__", None)
    setattr(wrapped, "__wrapped__", fn)  # preserve signature for schema/signature tests
    setattr(wrapped, "_repeat_guard_tool", name)
    return wrapped


for _rg_name in list(_REPEAT_GUARD_TOOLS):
    if _rg_name in TOOLS:
        _entry = TOOLS[_rg_name]
        TOOLS[_rg_name] = (_repeat_guard_wrap(_rg_name, _entry[0]), _entry[1])  # type: ignore[assignment]


# ---- MCP stdio JSON-RPC loop + __main__ (stays, 7/7) ----

_send_lock = threading.Lock()
_client: Dict[str, Any] = {}
_asked: Set[str] = set()
_closed: Set[str] = set()


from cli_tools import (send, _note_client, _elicitation_step, _elicitation_loop)


from security.permissions import _handle_elicitation_reply
    # Anything else stays pending. Some clients decline these prompts by themselves, with nobody having seen them.


from workers import (pending_worker_pings, _worker_ping_loop)


from hud_server import _maybe_open_hud_on_use


import cli_tools as _cli_tools
# server wraps cli_tools.handle (see the end of this module). A second import of
# server (a reload) must wrap the original, not its own wrapper, or every call recurses.
_base_handle = getattr(_cli_tools, "_base_handle_unwrapped", None) or _cli_tools.handle
_cli_tools._base_handle_unwrapped = _base_handle


# --- first-run onboarding: MCP initialize carries a compact capability playbook ---
_SUBWAY_ONBOARDING_INSTRUCTIONS = (
    "Subway: multi-agent transit. Board other chats on demand only. "
    "Token rules: 1) prefer mode=\"decisions\" first; 2) use since=\"last\" for ongoing loops; 3) use quote=/anchor_text to target a topic. "
    "Coordination: lock(action=\"claim\") BEFORE editing; escalate_worker when a worker struggles; on_worker_done + then= for dependent chains; "
    "instruct_worker to steer mid-run; review=\"auto\" for built-in review; quota_status before big spends; estimate_complexity for routing advice. "
    "Delegation shapes (pick one before starting; default to parallel when parts are independent): "
    "run_concurrent(tasks=[...]) = independent sub-tasks or separate files, fanned out at once as isolated workers; "
    "spin_worker(units=[...], verify=...) = one worker, ordered units, each checked by a test; "
    "on_worker_done / then= = a step that needs an earlier result; spin_swarm = many workers on one goal; "
    "spin_batch = the same brief over many items; spin_thread = a long-lived child thread with its own task list; spin(topology=, nodes=, links=) = a whole graph (bus, chain, tree, ring, mesh, hybrid) in one call. "
    "Never run independent tasks one after another; run tasks in sequence (units or then=) when a later step needs an earlier one's context or result. "
    "Code Mode is the default: make Subway calls through run_script from the first one, call('tool', **args) per tool, and return only what you need. Call a tool directly only when it must stand alone (run_script itself, approvals). "
    "Read narrowly: read_outline(file) then read_symbol(file, symbol); grep for line ranges; never read a file over 400 lines whole. "
    "Call subway with tool='list' for the compact catalog; args={'name': X} for one tool's schema."
    " Principals: lead with the answer, at most 8 lines unless asked, no recaps; think as long as needed."
)

# Tool calls that change shared state are recorded in the audit log (roadmap 53, layer 2).
AUDITED_TOOLS = frozenset({
    "spin_worker", "spin_batch", "spin_swarm", "run_concurrent", "approve_worker",
    "reject_worker", "stop_worker", "instruct_worker", "answer_permission",
    "send_note", "reply_note", "post_mail", "broadcast_track", "claim_file",
    "release_file", "signoff_file", "land_chat", "resolve_conflict", "set_quota",
    "restart_hud", "remote_read", "remote_write", "remote_exec", "remote_test",
})


# Tool families (plan/structure-audit.md section 3): same-risk tools fold into one tool with an action.
# The old names stay callable (tools/call, run_script, subway tool=) but leave tools/list. Tools that run
# commands, call external servers or write to other machines stay separate so per-tool permission rules still work.
TOOL_FAMILIES: Dict[str, Dict[str, str]] = {
    "task": {"add": "task_add", "update": "task_update", "get": "task_get", "list": "task_list", "archive": "task_archive",
             "share": "task_share"},
    "track": {"join": "join_track", "broadcast": "broadcast_track", "read": "read_track"},
    "lock": {"claim": "claim_file", "claim_symbol": "claim_symbol", "release": "release_file",
             "signoff": "signoff_file", "list": "list_locks"},
    "schedule": {"add": "schedule_add", "list": "schedule_list", "remove": "schedule_remove",
                 "toggle": "schedule_toggle"},
    "hub": {"servers": "hub_servers", "tools": "hub_tools"},
    "terminal": {"list": "list_terminals", "read": "read_terminal", "search": "search_terminal"},
    "remote_view": {"read": "remote_read", "files": "station_files"},
}


def _family_tool(family: str, actions: Dict[str, str]):
    def run(action: str = "", **kw):
        target = actions.get(str(action or "").strip().lower())
        if not target:
            return f"Error: {family} needs action= one of: {', '.join(actions)}."
        return TOOLS[target][0](**kw)

    props: Dict[str, Any] = {"action": {"type": "string", "enum": list(actions)}}
    lines = []
    for act, name in actions.items():
        spec = TOOLS[name][1]
        lines.append(f"{act}: {str(spec.get('description') or '').split('. ')[0].rstrip('.')}")
        for key, val in ((spec.get("inputSchema") or {}).get("properties") or {}).items():
            if key in props:
                if props[key].get("type") != (val or {}).get("type"):
                    props[key].pop("type", None)
                continue
            props[key] = dict(val or {})
    desc = f"{family} actions. " + ". ".join(lines) + "."
    return run, {"description": desc[:1200], "inputSchema": {"type": "object", "required": ["action"], "properties": props}}


for _fam, _acts in TOOL_FAMILIES.items():
    if _fam not in TOOLS and all(n in TOOLS for n in _acts.values()):
        TOOLS[_fam] = _family_tool(_fam, _acts)
        HIDDEN_TOOLS.update(_acts.values())
        if AUDITED_TOOLS & set(_acts.values()):
            AUDITED_TOOLS = AUDITED_TOOLS | {_fam}
        _uw = [f"{a}: {_ONBOARDING_USE_WHEN[n]}" for a, n in _acts.items() if n in _ONBOARDING_USE_WHEN]
        if _uw and _fam not in _ONBOARDING_USE_WHEN:
            _ONBOARDING_USE_WHEN[_fam] = " ".join(_uw)


_CODE_MODE_SEEN = {"last_at": 0.0, "last_tool": "", "hinted_at": 0.0}


def _alias_for(station: str) -> str:
    """The chat's pinned @alias for a station id, or the station id itself."""
    try:
        for alias, cid in load_aliases().items():
            if cid == station:
                return "@" + str(alias)
    except Exception:
        pass
    return station


try:
    _START_CWD = os.getcwd()
except OSError:
    _START_CWD = os.path.expanduser("~")


def _enter_caller_folder() -> None:
    """Run an app-hosted tool call in the calling chat's folder.

    The Claude desktop app starts one Subway process, cwd "/", for all its chats. Tools that
    default to the current folder (list_lanes, locks, symbols, spin ...) then saw "/" ("Not a git
    repository: /"). The caller's Code chat records its folder, so each call moves there; a call
    from an app chat with no folder moves back to where the process started. Calls run one at a
    time on the read loop; only slow tools run beside it, and they read the folder at start.
    """
    me = detect_self() or {}
    if not me.get("via_app"):
        return
    want = str(me.get("cwd") or "")
    if not want or not os.path.isdir(want):
        want = _START_CWD
    try:
        if os.path.realpath(os.getcwd()) != os.path.realpath(want):
            os.chdir(want)
    except OSError:
        pass


def _my_state(chat_id: str = "") -> str:
    """my_state never answers with nothing: an empty card says who was asked about.

    A chat in the Claude desktop app may also own workers recorded under the app as a whole
    ("claude-app", before calls were named by chat), so those are included for app callers.
    """
    import core.state_card as state_card
    me = detect_self() or {}
    cid = chat_id or str(me.get("id") or "")
    if not cid:
        return "No caller identity: pass chat_id to see a chat's workers, threads and tasks."
    card = state_card.build(cid) or ""
    if not chat_id and me.get("via_app") and cid != "claude-app":
        extra = state_card.build("claude-app") or ""
        if extra:
            card = (card + "\n" if card else "") + "Started from the Claude app (before per-chat names):\n" + extra
    return card or f"Nothing live for {me.get('tab_name') or cid}: no running workers, spawned threads or open tasks."


def handle(req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if isinstance(req, dict) and req.get("method") == "tools/call":
        try:
            _enter_caller_folder()
        except Exception:
            pass
        try:
            _live_wid = live_worker_id()
            is_worker = bool(_live_wid or (os.environ.get("SUBWAY_WORKER") == "1" and not os.environ.get("SUBWAY_WORKER_ID")))
            _self = getattr(sys.modules.get(__name__), "_self_id", _self_id)
            station = _self() if callable(_self) else ""
            if station and ("worker_" in station or station.startswith("worker-")):
                is_worker = True
            if not is_worker:
                import models.governor as governor
                params = req.get("params") or {}
                tool_name = params.get("name") or ""
                args = params.get("arguments") or {}
                provider = "mcp"
                if station:
                    for p in ("claude", "antigravity", "opencode", "pi"):
                        if station.startswith(p):
                            provider = p
                            break
                # Clients with their own governor hook (claude, antigravity, opencode, pi) are counted
                # there, per user turn; checking again here double-counts and never resets.
                r = (governor.check(provider, station, tool_name, args, "", idle_reset_seconds=90)
                     if provider == "mcp" else {"allow": True})
                if isinstance(r, dict) and not r.get("allow", True):
                    return {
                        "jsonrpc": "2.0",
                        "id": req.get("id"),
                        "result": {
                            "content": [{"type": "text", "text": r.get("reason", "Governor limit reached.")}],
                            "isError": False,
                        },
                    }
        except Exception:
            pass
    res = _base_handle(req)
    try:
        if isinstance(req, dict) and req.get("method") == "tools/call":
            _p = req.get("params") or {}
            _tool = _p.get("name") or ""
            if _tool in AUDITED_TOOLS:
                import security.audit as audit
                _wid = live_worker_id()
                _who = _wid or (locals().get("station") or "agent")
                _r = res.get("result") if isinstance(res, dict) else None
                _err = bool((_r.get("isError") if isinstance(_r, dict) else False)
                            or (isinstance(res, dict) and res.get("error")))
                _tgt = audit.target_of(_p.get("arguments") or {})
                if _tool in audit.SPAWN_ACTIONS and "worker_id" not in _tgt:
                    _new = audit.worker_id_in(_r)
                    if _new:
                        _tgt["worker_id"] = _new
                audit.record({"kind": "agent", "id": _who, "name": _alias_for(_who)}, _tool, _tgt, ok=not _err)
    except Exception:
        pass
    if isinstance(req, dict) and req.get("method") == "initialize" and isinstance(res, dict):
        result = res.get("result")
        if isinstance(result, dict):
            suffix = ""
            try:
                params = req.get("params") or {}
                cname = str((params.get("clientInfo") or {}).get("name") or "").lower()
                if "claude" in cname:
                    p = "claude"
                elif "antigravity" in cname or "gemini" in cname:
                    p = "antigravity"
                elif "opencode" in cname:
                    p = "opencode"
                elif "pi" in cname:
                    p = "pi"
                else:
                    p = "mcp"
                import chat.reply_styles as reply_styles
                suffix = " " + reply_styles.text_for(p)
            except Exception:
                suffix = ""
            result["instructions"] = _SUBWAY_ONBOARDING_INSTRUCTIONS + suffix
    if isinstance(req, dict) and req.get("method") == "tools/call" and isinstance(res, dict):
        result = res.get("result")
        if isinstance(result, dict):
            notice = ""
            try:
                _self = getattr(sys.modules.get(__name__), "_self_id", _self_id)
                pending = _pending_permissions(station=_self())
                notice = permission_text(pending) if pending else ""
            except Exception:
                notice = ""
            try:
                tool = (req.get("params") or {}).get("name") or ""
                now = time.time()
                if (tool != "run_script"
                        and _CODE_MODE_SEEN.get("last_tool") != "run_script"
                        and 0 <= now - _CODE_MODE_SEEN.get("last_at", 0.0) < 20
                        and now - _CODE_MODE_SEEN.get("hinted_at", 0.0) > 600):
                    hint = "[CODE MODE] Two Subway calls in a row. Next time put them in ONE run_script call: call('tool', **args) for each, return only what you need."
                    notice = (hint + ("\n\n" if notice else "") + notice) if notice else hint
                    _CODE_MODE_SEEN["hinted_at"] = now
                _CODE_MODE_SEEN["last_at"] = now
                _CODE_MODE_SEEN["last_tool"] = tool
            except Exception:
                pass
            if notice:
                content = result.get("content")
                if isinstance(content, list) and content:
                    first = content[0]
                    if isinstance(first, dict) and first.get("type") == "text":
                        text = first.get("text") or ""
                        first["text"] = notice + ("\n\n" if text else "") + text
    return res


_cli_tools.handle = handle


USAGE = """Subway v{version}

  subway                     Run as an MCP server over stdio
  subway hud [port] [--open] Start the Live HUD on {host}
  subway workers             List workers, with approval codes for pending ones
  subway approve <worker_id> Launch a pending worker
  subway reject <worker_id> [reason]
  subway stop <worker_id>    Stop a running worker
  subway permissions         List worker permission requests
  subway watch [--stream]    Wait for, or stream, permission requests and finished workers
  subway mode [ask|auto_safe|auto_approve]  Show or set how workers get permissions
  subway allow|always|deny <request_id>
  subway tail <worker_id>    Show a worker's status and log
  subway locks | track [name] | quota [source]
  subway pair [list]           Devices asking to connect; pair approve <id> | pair deny <id> | pair revoke <device_id>
  subway wake                  Whether this Mac can be woken, and how to enable it; wake queue to see what waits
  subway notify test           Send a test desktop notification
  subway install | status | uninstall
  subway <tool> '<json args>' Call any MCP tool directly"""


from security.permissions import run_hook_guard

from usage import hook_prompt

from cli_tools import (_track_for_session, hook_precompact, run_hook_precompact, run_hook_session)


from usage import run_hook_prompt


from cli_tools import (run_cli, main)


if __name__ == "__main__":
    main()
