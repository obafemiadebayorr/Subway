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

# Antigravity's file-writing tools, as they appear in its step events (seen in worker logs).
_EDIT_TOOLS = frozenset({"edit_file", "write_file", "write_to_file", "replace_file_content", "multi_replace_file_content"})

_TERMINAL_TOOLS = frozenset({
    "bash", "shell", "terminal", "runterminal", "exec", "execute",
    "command", "runcommand", "execcommand", "shellcommand",
    "runinterminal", "run_in_terminal",
})


def _cache_weight() -> float:
    """Share of cache-read tokens that counts toward a worker's token cap (config cap_cache_weight)."""
    with contextlib.suppress(Exception):
        cfg = _s._load_json("config.json") or {}
        from hud_server import settings_api as _settings_api
        if "cap_cache_weight_pct" not in cfg and "cap_cache_weight" in cfg:
            return max(0.0, float(cfg["cap_cache_weight"]))
        return max(0.0, float(_settings_api.value("cap_cache_weight_pct", cfg) or 0) / 100.0)
    return 0.25


def _is_principal_class_thread(meta: dict) -> bool:
    if meta.get("principal_class") is True:
        return True
    thread_kind = str(meta.get("thread_kind") or "")
    if thread_kind == "independent":
        return True
    if thread_kind == "fork" and not (meta.get("thread_parent") or meta.get("parent") or meta.get("parent_thread_id")):
        return True
    return False


def _is_terminal_tool(tool_name: str) -> bool:
    return re.sub(r"[\s_-]+", "", str(tool_name or "").lower()) in _TERMINAL_TOOLS


def _shell_write_counts_as_edit(tool_name: str, params: Any) -> bool:
    """A shell/terminal tool call whose command writes files counts as an edit for the progress guard."""
    if not _is_terminal_tool(tool_name):
        return False
    from security.permissions import _command_writes, _terminal_command
    cmd = _terminal_command(params)
    return bool(cmd and _command_writes(cmd))


_CLAUDE_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "edit", "write", "multiedit", "notebookedit", "replace"})
_PI_EDIT_TOOLS = frozenset({"edit", "write", "Edit", "Write", "replace"})


def _lent_mcp_inner_tool(tool_name, params):
    """The MCP tool a call really runs, or "" when it is not an MCP call.
    Lent MCP work that changes something counts as progress, like a file edit."""
    import json as _json
    name = str(tool_name or "")
    p = params if isinstance(params, dict) else {}
    if name == "call_mcp_tool":
        inner = str(p.get("ToolName") or "")
        if inner != "hub_call":
            return inner
        args = p.get("Arguments")
        if isinstance(args, str):
            try:
                args = _json.loads(args)
            except ValueError:
                args = {}
        return str(args.get("tool") or "") if isinstance(args, dict) else ""
    if name.startswith("mcp__"):
        return name.split("__", 2)[-1]
    if name == "hub_call" or name.endswith("_hub_call"):
        return str(p.get("tool") or "")
    if "_" in name and "-" in name.split("_", 1)[1]:
        return name.split("_", 1)[1]  # OpenCode native, e.g. notion_notion-create-pages
    return ""

DEFAULT_COORDINATION_TOOLS = [
    "spin_worker", "spin_batch", "run_concurrent", "await_worker",
    "on_worker_done", "instruct_worker", "approve_worker", "reject_worker",
    "answer_permission", "broadcast_track", "track", "send_note",
    "spin_swarm", "spin_iteration", "escalate_worker", "stop_worker",
    "worker_status", "collect_reports", "hud_status", "permission_requests",
    "watch_workers", "check_notes"
]
DEFAULT_COUNTED_READ_TOOLS = [
    "Read", "read", "grep", "sed", "cat", "git show", "git diff", "git log",
    "read_symbol", "context_slice", "project_files", "search"
]
DEFAULT_TEST_COMMANDS = ["pytest", "node --check", "npm test"]
DEFAULT_NO_EDIT_TOOL_CALLS = 24  # was 12: killed 3 of 4 builders on 2026-11-23 while they were still reading their brief
DEFAULT_CALLS_SINCE_EDIT = 25
DEFAULT_NO_EDIT_WARN = 18
DEFAULT_CALLS_SINCE_EDIT_WARN = 20


def _progress_guard_settings() -> Dict[str, Any]:
    """Progress-guard tool lists and thresholds, from config.json with hardcoded defaults as fallback."""
    cfg = _s._load_json("config.json") or {}
    return {
        "coordination_tools": set(cfg.get("progress_guard_coordination_tools") or DEFAULT_COORDINATION_TOOLS),
        "test_commands": cfg.get("progress_guard_test_commands") or DEFAULT_TEST_COMMANDS,
        "no_edit_limit": int(cfg.get("no_edit_tool_calls", DEFAULT_NO_EDIT_TOOL_CALLS) or 0),
        "stale_edit_limit": int(cfg.get("calls_since_edit", DEFAULT_CALLS_SINCE_EDIT) or 0),
        "no_edit_warn": int(cfg.get("no_edit_tool_calls_warn", DEFAULT_NO_EDIT_WARN) or 0),
        "stale_edit_warn": int(cfg.get("calls_since_edit_warn", DEFAULT_CALLS_SINCE_EDIT_WARN) or 0),
    }


def _is_test_run_command(tool_name: str, params: Any, test_commands: List[str]) -> bool:
    """True if this terminal call is a test/typecheck run (pytest, node --check, npm test, ...)."""
    if not _is_terminal_tool(tool_name):
        return False
    from security.permissions import _terminal_command
    cmd = str(_terminal_command(params) or "")
    return any(t in cmd for t in test_commands)


_MCP_PREFIX_RE = re.compile(r"^(?:mcp__)?subway(?:[-_]context)?(?:__|_|\.)")


def _role_kind(role: Any = "", caps: Any = None) -> str:
    """Classify worker role into orchestrator, research, reviewer, or builder."""
    r = str(role or "").lower()
    if bool(re.search(r"orchestrat|lead|coordinator|\boverseer\b|\bwatcher\b|\bshadow thread\b|\bsupervisor\b", r)):
        return "orchestrator"
    # B3c: match spawn.py's research pattern for auditor-flavored roles, and audit for
    # reviewers (drift: spawn had audit in reviewer, this copy did not).
    if bool(re.search(r"plan|planner|investigat|triage|diagnos|research|survey|measure|analys|audit|hunt|sweep|scan", r)):
        return "research"
    if bool(re.search(r"review|verif", r)):
        return "reviewer"
    if caps is not None:
        if isinstance(caps, (list, tuple, set, frozenset)):
            if "files:write" not in caps:
                return "orchestrator"
        elif isinstance(caps, str):
            if "files:write" not in caps:
                return "orchestrator"
    return "builder"


role_kind = _role_kind


def _check_git_log_clamp(run: Dict[str, Any], write: Callable[[str], None], tool_name: str, params: Any, kind: str = "") -> None:
    """Nudge to clamp git log if run without -n/--max-count/-<digit>."""
    if run.get("git_log_nudged"):
        return
    k = str(kind or "").lower()
    tn = re.sub(r"[\s_-]+", "", str(tool_name or "").lower())
    is_term = _is_terminal_tool(tool_name) or k in ("execute", "terminal", "bash", "shell", "command") or tn in {
        "bash", "shell", "terminal", "runterminal", "exec", "execute", "command", "runcommand",
        "execcommand", "shellcommand", "runinterminal", "run_in_terminal",
    }
    if not is_term:
        return
    cmd = ""
    try:
        from security.permissions import _terminal_command
        cmd = str(_terminal_command(params) or "")
    except Exception:
        pass
    if not cmd:
        if isinstance(params, str):
            cmd = params
        elif isinstance(params, dict):
            cmd = str(params.get("command") or params.get("CommandLine") or params.get("cmd") or params.get("input") or "")
    if not cmd:
        return
    m = re.search(r"\bgit\s+log\b(.*)$", cmd, re.DOTALL)
    if m:
        rest = m.group(1)
        if not re.search(r"(?:-n\b|-n\d+|--max-count\b|-\d+)", rest):
            run["git_log_nudged"] = True
            write("use git log -n 15 --oneline")


def _bare_tool_name(tool_name: Any) -> str:
    """`mcp__subway__spin_worker` / `subway_spin_worker` (or the old subway-context prefix) -> `spin_worker`."""
    name = str(tool_name or "")
    name = _MCP_PREFIX_RE.sub("", name)
    return name.rsplit("__", 1)[-1]


def _subway_calls(tool_name: Any, params: Any) -> List[str]:
    """Bare Subway tool names a call runs: mcp__subway__x, antigravity call_mcp_tool(ServerName=subway), opencode execute code with tools.subway.x(."""
    name = str(tool_name or "")
    p = params if isinstance(params, dict) else {}
    if _MCP_PREFIX_RE.match(name):
        return [_bare_tool_name(name)]
    if name == "call_mcp_tool" and str(p.get("ServerName") or "").lower().replace("-", "_").startswith("subway"):
        return [str(p.get("ToolName") or "")] if p.get("ToolName") else []
    code = p.get("code")
    if isinstance(code, str) and "tools.subway." in code:
        return re.findall(r"tools\.subway\.(\w+)\s*\(", code)
    return []


_BRIEF_PATH_TOKEN_RE = re.compile(
    r"([\w./-]+\.(?:py|js|tsx|ts|md|json|sh|css|html))\b", re.IGNORECASE
)
_READ_TOOLS = frozenset({
    "read", "readfile", "grep", "sed", "cat", "readsymbol", "contextslice",
    "projectfiles", "search",
    # Antigravity / Gemini and OpenCode spellings, so their reads are counted and named too.
    "viewfile", "viewcodeitem", "grepsearch", "findbyname", "listdir", "codebasesearch",
    "readoutline", "readtextfile", "glob", "list",
})


def _is_read_call(tool_name: str, kind: str = "") -> bool:
    """True for a read/search tool call: the calls that otherwise look like stalling."""
    k = re.sub(r"[\s_-]+", "", str(kind or "").lower())
    if k in _READ_TOOLS:
        return True
    bare = re.sub(r"[\s_-]+", "", str(_bare_tool_name(tool_name)).lower())
    return bare in _READ_TOOLS


_SHELL_READ_CMDS = frozenset({
    "cat", "sed", "head", "tail", "grep", "ls", "rg", "find", "wc",
})
_SHELL_READ_GIT_SUBCMDS = frozenset({"show", "log", "diff"})


def _shell_read_paths(cmd: str) -> Set[str]:
    """Extract target paths from a read-only shell command (cat/sed/head/grep/ls/rg/find/wc/git show|log|diff)."""
    import shlex
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    if not tokens:
        return set()
    head = os.path.basename(tokens[0]).lower()
    args: List[str] = []
    if head in _SHELL_READ_CMDS:
        args = tokens[1:]
    elif head == "git" and len(tokens) >= 2 and tokens[1].lower() in _SHELL_READ_GIT_SUBCMDS:
        args = tokens[2:]
    else:
        return set()
    paths: Set[str] = set()
    skip_next = False
    for i, tok in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if tok in ("|", "||", "&&", ";", ">", ">>", "<"):
            break
        if tok.startswith("-"):
            if tok in ("-n", "-e", "-f", "-m", "-A", "-B", "-C", "-g", "-t") and head != "ls":
                skip_next = True
            continue
        if head == "sed" and i == 0 and re.match(r"^\d+(?:,\d+)?[pd]$", tok):
            continue
        paths.add(tok.lstrip("./") or tok)
    return paths or {head}


def _read_target_paths(tool_name: str, params: Any, kind: str = "") -> Set[str]:
    """Repo-relative paths a read/grep call targets, normalised like brief_paths."""
    if not _is_read_call(tool_name, kind):
        return set()
    candidates: List[str] = []

    def walk(v: Any, depth: int = 0) -> None:
        # Every string in the arguments, nested ones too: providers name the path key differently
        # (AbsolutePath, TargetFile, file_path...) and Code Mode nests it under Arguments.code.
        if depth > 4:
            return
        if isinstance(v, str):
            candidates.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x, depth + 1)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x, depth + 1)

    walk(params)
    out = set()
    for text in candidates:
        for m in _BRIEF_PATH_TOKEN_RE.finditer(text):
            path = re.sub(r"^\./", "", m.group(1).replace("\\", "/"))
            if path:
                out.add(path)
    return out


def _read_summary(files: Dict[str, int]) -> str:
    """`a.py, b.py ×3` for the no-edit stop reason; `none` when no file was read."""
    if not files:
        return "none"
    return ", ".join(
        f"{path} ×{n}" if n > 1 else path
        for path, n in sorted(files.items(), key=lambda kv: (-kv[1], kv[0]))
    )


def _brief_key(path: str, brief: Set[str]) -> str:
    """The brief path a read targets: exact, or an absolute/longer path ending in it."""
    norm = str(path or "").replace("\\", "/")
    if norm in brief:
        return norm
    for b in brief:
        if b and norm.endswith("/" + b):
            return b
    return ""


def note_read_args(
    run: Dict[str, Any],
    tool_name: str,
    params: Any,
    kind: str = "",
) -> None:
    """Record files read from late-arriving tool args and apply the brief-read exemption."""
    read_paths = _read_target_paths(tool_name, params, kind)
    if not read_paths:
        return
    seen = run.setdefault("files_read", {})
    for path in sorted(read_paths):
        seen[path] = int(seen.get(path, 0) or 0) + 1

    brief = set(run.get("brief_paths") or ())
    reads = run.setdefault("brief_reads", {})
    keys = [_brief_key(p, brief) for p in sorted(read_paths)]
    if brief and all(k and int(reads.get(k, 0) or 0) < 2 for k in keys):
        for k in keys:
            reads[k] = int(reads.get(k, 0) or 0) + 1
        run["tool_calls"] = max(0, int(run.get("tool_calls", 0) or 0) - 1)
        run["calls_since_edit"] = max(0, int(run.get("calls_since_edit", 0) or 0) - 1)


def _digest_tap(worker_or_meta: Any, kind: str, payload: Dict[str, Any]) -> None:
    """Best-effort: record a lifecycle event into the thread digest sidecar. Never raises."""
    try:
        from worker_supervision import thread_digest as _td
        if not _td.is_enabled():
            return
        meta = worker_or_meta
        if not isinstance(meta, dict):
            meta = _s._load_worker(str(worker_or_meta or "")) or {}
        entry = _td.entry_thread_id_from(meta)
        if not entry:
            entry = _s._thread_root(meta) if meta else ""
        if not entry:
            return
        body = {"worker_id": meta.get("id") or payload.get("worker_id"), "role": meta.get("role")}
        body.update(payload)
        body = {k: v for k, v in body.items() if v is not None}
        _td.get_sidecar().record_event(entry, kind, body)
    except Exception:
        pass


def _progress_guard_note_tool(
    run: Dict[str, Any],
    write: Callable[[str], None],
    tool_name: str,
    params: Any,
    *,
    edit_tool_names: Optional[Set[str]] = None,
    kind: str = "",
) -> None:
    """Count a tool call for the progress guard. Shell/terminal writes count as edits.

    Coordination calls (spin_worker, await_worker, ...) don't count toward idle at all.
    A test run (pytest/node --check/npm test) after at least one edit doesn't advance
    the since-last-edit counter -- it's verifying the edit, not stalling on reads.
    """
    _sc = _subway_calls(tool_name, params)
    if _sc or _bare_tool_name(tool_name) in ("ToolSearch", "tool_search"):
        _ad = run.setdefault("adoption", {"direct": 0, "run_script": 0, "tool_search": 0})
        for _bn in (_sc or ["tool_search"]):
            if _bn in ("run_script", "run_concurrent"):
                _ad["run_script"] += 1
            elif _bn == "tool_search":
                _ad["tool_search"] += 1
            else:
                _ad["direct"] += 1
    settings = _progress_guard_settings()
    k = str(kind or "").lower()
    if _bare_tool_name(tool_name) in settings["coordination_tools"]:
        run["orchestrating"] = True
        return
    if k in {
        "spin_worker", "spin_batch", "run_concurrent", "await_worker", "on_worker_done",
        "instruct_worker", "approve_worker", "reject_worker", "answer_permission",
        "broadcast_track", "send_note",
    }:
        return

    _check_git_log_clamp(run, write, tool_name, params, kind=kind)

    if run.get("orchestrating"):
        # It dispatches work now: its reads are planning, not stalling. Count, never stop.
        run["tool_calls"] = run.get("tool_calls", 0) + 1
        return

    counts_as_edit = k == "edit"
    if not counts_as_edit:
        _inner = _lent_mcp_inner_tool(tool_name, params)
        if _sc:  # Subway's own tools: only apply_edits writes files
            counts_as_edit = "apply_edits" in _sc
        elif _inner and classify_mcp_tool(_inner) in ("write", "publish_delete"):
            counts_as_edit = True
    tn = re.sub(r"[\s_-]+", "", str(tool_name or "").lower())
    is_term = _is_terminal_tool(tool_name) or k in ("execute", "terminal", "bash", "shell", "command") or tn in {
        "bash", "shell", "terminal", "runterminal", "exec", "execute", "command", "runcommand",
        "execcommand", "shellcommand", "runinterminal", "run_in_terminal",
    }
    cmd = ""
    if is_term:
        try:
            from security.permissions import _terminal_command, _command_writes
            cmd = _terminal_command(params)
            if not _sc and not counts_as_edit and cmd and _command_writes(cmd):
                counts_as_edit = True
        except Exception:
            pass

    names = edit_tool_names if edit_tool_names is not None else _EDIT_TOOLS
    if not _sc and not counts_as_edit:
        counts_as_edit = (tool_name in names) or _shell_write_counts_as_edit(tool_name, params)

    is_test_run = (not counts_as_edit) and run.get("edits") and (
        _is_test_run_command(tool_name, params, settings["test_commands"])
        or (is_term and cmd and any(t in cmd for t in settings["test_commands"]))
    )

    # Reading a file the brief names is directed work, not stalling. Record every
    # file read for the stop reason; exempt at most two reads per named file from
    # the guard's counters so a worker can re-check the brief but cannot loop on it.
    read_paths = _read_target_paths(tool_name, params, k)
    if is_term and not counts_as_edit and not is_test_run and cmd:
        read_paths = set(read_paths) | _shell_read_paths(cmd)
    if read_paths:
        seen = run.setdefault("files_read", {})
        for path in sorted(read_paths):
            seen[path] = int(seen.get(path, 0) or 0) + 1
        if not counts_as_edit and not is_test_run:
            brief = set(run.get("brief_paths") or ())
            reads = run.setdefault("brief_reads", {})
            for path in sorted(read_paths):
                key = _brief_key(path, brief)
                if key and int(reads.get(key, 0) or 0) < 2:
                    reads[key] = int(reads.get(key, 0) or 0) + 1
                    return

    run["tool_calls"] = run.get("tool_calls", 0) + 1
    if is_test_run:
        run["last_test_call"] = run["tool_calls"]

    if counts_as_edit:
        run["edits"] = run.get("edits", 0) + 1
        run["calls_since_edit"] = 0
    elif not is_test_run:
        run["calls_since_edit"] = run.get("calls_since_edit", 0) + 1

    meta = run.get("meta") if isinstance(run.get("meta"), dict) else {}
    # The worker's kind is decided once at spawn (meta["role_kind"]). Without it every
    # worker read as a builder, so planners, researchers and reviewers got the no-edit stop.
    kind_name = run.get("role_kind") or meta.get("role_kind")
    if not kind_name:
        kind_name = _role_kind(
            run.get("role") or run.get("role_name") or meta.get("role") or "",
            run.get("capabilities") or run.get("caps") or meta.get("capabilities"),
        )
    if run.get("orchestrating"):
        kind_name = "orchestrator"
    if _is_principal_class_thread(meta) or _is_principal_class_thread(run):
        kind_name = "orchestrator"  # principal-equal: no no-edit nudge or stop (caps still apply)

    def _check_principal_allowance(meta, run, write):
        left = meta.get("provider_left_pct")
        if left is None:
            left = run.get("provider_left_pct")
        if left is not None:
            left_f = float(left)
            if left_f <= 4.0 and not run.get("allowance_floor_stopped"):
                run["allowance_floor_stopped"] = True
                if run.get("on_cap"):
                    run["on_cap"]("Stopped at provider 4%-left allowance floor.")
            elif left_f <= 20.0 and not run.get("allowance_warned"):
                run["allowance_warned"] = True
                write("Principal budget warning: 80% of provider allowance used.")

    # Hard total tool-call cap (max_tool_calls): warn near it, stop exactly once at it.
    # A worker that just edited or ran tests is still progressing, so give it room
    # instead of cutting it off mid-task (twice, at most). Token/time caps stay hard.
    if _is_principal_class_thread(meta) or _is_principal_class_thread(run):
        _check_principal_allowance(meta, run, write)
        return
    cap = int(run.get("max_tool_calls") or 0)
    if cap and run["tool_calls"] >= cap and not run.get("call_cap_stopped"):
        cfg = _s._load_json("config.json") or {}
        from hud_server import settings_api as _settings_api
        extend_ok = bool(_settings_api.value("call_cap_extend", cfg))
        recent_edit = bool(run.get("edits")) and run.get("calls_since_edit", 0) < 10
        recent_test = run["tool_calls"] - int(run.get("last_test_call", -999)) < 5
        n_ext = int(run.get("cap_extensions", 0) or 0)
        if extend_ok and (recent_edit or recent_test) and n_ext < 2:
            extra = max(5, cap // 2)
            run["cap_extensions"] = n_ext + 1
            run["max_tool_calls"] = cap + extra
            write(f"[call cap] extended by {extra}: the worker is making progress (edit/test in the last calls)")
        else:
            run["call_cap_stopped"] = True
            write(f"[call cap] {run['tool_calls']} tool calls")
            if run.get("on_cap"):
                run["on_cap"](f"Stopped at its tool-call cap of {cap}.")
            return
    elif cap and run["tool_calls"] >= cap - 3 and not run.get("call_cap_warned"):
        run["call_cap_warned"] = True
        write("3 tool calls left before your cap: commit what you have now and report.")

    # EXEMPT research and orchestrator kinds from the nudge AND from the hard stop.
    if kind_name in ("research", "orchestrator") or _is_principal_class_thread(meta) or _is_principal_class_thread(run):
        return

    # Nudges (fire once when no edits):
    # builder: at 5 calls with no edit, nudge "5 read/search calls without an edit. Apply your first change now, or say what blocks you."
    # every other non-exempt worker: at 7 calls with no edit, the same message with 7.
    if not run.get("edits"):
        cfg = _s._load_json("config.json") or {}
        from hud_server import settings_api as _settings_api
        b = int(_settings_api.value("nudge_builder_calls", cfg) or 5)
        o = int(_settings_api.value("nudge_other_calls", cfg) or 7)
        if kind_name == "builder":
            if run["tool_calls"] >= b and not run.get("no_edit_nudge"):
                run["no_edit_nudge"] = True
                write(f"{b} read/search calls without an edit. Apply your first change now, or say what blocks you.")
        else:
            if run["tool_calls"] >= o and not run.get("no_edit_nudge"):
                run["no_edit_nudge"] = True
                write(f"{o} read/search calls without an edit. Apply your first change now, or say what blocks you.")

    # Reviewers get the nudge at 7 but no hard stop (they never edit).
    # Keep the existing hard stop at DEFAULT_NO_EDIT_TOOL_CALLS (no edit) / 25 (since last edit) for builders only.
    if kind_name != "builder":
        return

    stale = int(run.get("stale_edit_limit") or 0)
    if stale and run.get("edits") and run["calls_since_edit"] >= stale and not run.get("stale_edit_stopped"):
        run["stale_edit_stopped"] = True
        _digest_tap(run.get("worker_id") or "", "stall", {"reason": f"{run['calls_since_edit']} tool calls since last edit", "status": "stalled"})
        write(f"[progress guard] {run['calls_since_edit']} tool calls since the last edit")
        if run.get("on_cap"):
            run["on_cap"](f"Stopped after {run['calls_since_edit']} tool calls since its last edit: it is re-reading instead of editing. Rebrief it with the remaining exact edits.")
    elif stale and run.get("edits") and settings["stale_edit_warn"] and run["calls_since_edit"] >= settings["stale_edit_warn"] and not run.get("stale_edit_warned"):
        run["stale_edit_warned"] = True
        write(f"You have {stale - run['calls_since_edit']} calls left before the progress guard stops you: make your edit now, or write your findings into your final report.")
    limit = int(run.get("no_edit_limit") or 0)
    if limit and not run.get("edits") and run["tool_calls"] >= limit and not run.get("no_edit_stopped"):
        run["no_edit_stopped"] = True
        _digest_tap(run.get("worker_id") or "", "stall", {"reason": f"{run['tool_calls']} tool calls and no edits", "status": "stalled"})
        write(f"[progress guard] {run['tool_calls']} tool calls and no edits")
        if run.get("on_cap"):
            read_desc = _read_summary(run.get("files_read") or {})
            run["on_cap"](f"Stopped after {run['tool_calls']} tool calls without an edit "
                          f"(read: {read_desc}): rebrief it with the exact code it has to change.")
    elif limit and not run.get("edits") and settings["no_edit_warn"] and run["tool_calls"] >= settings["no_edit_warn"] and not run.get("no_edit_warned"):
        run["no_edit_warned"] = True
        write(f"You have {limit - run['tool_calls']} calls left before the progress guard stops you: make your edit now, or write your findings into your final report.")


def stream_activity(emit: Callable[[str], None] = print, once: bool = False) -> None:
    """One line per new permission request or finished worker, the moment it happens."""
    seen = {r["id"] for r in _s._pending_permissions()} if not once else set()
    ended = ({os.path.basename(p)[:-5] for p in glob.glob(os.path.join(_s.WORKERS_DIR, "worker_*.exit"))}
             | {w["id"] for w in _s._all_workers() if w.get("status") not in _s.ACTIVE_WORKER_STATES}) if not once else set()
    seen_iter_rounds: Set[Tuple[str, int]] = set()
    iter_dir = os.path.join(_s.SUBWAY_DIR, "iterations")
    if not once and os.path.isdir(iter_dir):
        for fp in glob.glob(os.path.join(iter_dir, "iter_*.json")):
            with contextlib.suppress(Exception):
                with open(fp, "r", encoding="utf-8") as f:
                    st = json.load(f)
                    for ev in st.get("consensus_events", []):
                        seen_iter_rounds.add((st.get("id", ""), int(ev.get("round", 0))))
    while True:
        for r in _s._pending_permissions():
            if r["id"] not in seen:
                seen.add(r["id"])
                _digest_tap(r.get("worker_id") or "", "permission_request", {"tool": r.get("tool"), "detail": _s.one_line(str(r.get("detail") or ""), 200), "request_id": r.get("id")})
                emit(f"PERMISSION {r['id']} {r['worker_id']} ({r.get('role')}) {r['tool']}: {_s.one_line(str(r['detail']), 300)}")
        for w in _s._all_workers():
            if w["id"] not in ended and w.get("status") not in _s.ACTIVE_WORKER_STATES:
                ended.add(w["id"])
                if not w.get("iteration_id"):
                    emit(f"WORKER_ENDED {w['id']} {w.get('status')}")
                    if w.get("verdict") and w.get("verdict") != "none":
                        _digest_tap(w, "review_ended", {"worker_id": w.get("triggered_by") or w["id"], "verdict": w.get("verdict"), "reason": _s.one_line(str(w.get("verdict_reason") or ""), 200)})
                        emit(f"REVIEW_ENDED {w.get('triggered_by') or w['id']} {w.get('verdict')} {w.get('verdict_reason', '')}")
        if os.path.isdir(iter_dir):
            for fp in glob.glob(os.path.join(iter_dir, "iter_*.json")):
                with contextlib.suppress(Exception):
                    with open(fp, "r", encoding="utf-8") as f:
                        st = json.load(f)
                        iid = st.get("id")
                        for ev in st.get("consensus_events", []):
                            rnd_num = int(ev.get("round", 0))
                            if (iid, rnd_num) not in seen_iter_rounds:
                                seen_iter_rounds.add((iid, rnd_num))
                                emit(f"ITERATION_ROUND {iid} {rnd_num} {ev.get('summary', '')}")
        if once:
            return
        _s.wait_for_activity(20.0)


def _agy_rules(command: str) -> List[str]:
    """Allow-rules for a shell command: one per segment of a compound command."""
    rules = []
    for seg in re.split(r"&&|\|\||;|\|", command):
        words = seg.strip().split()
        if not words:
            continue
        target = " ".join(words[:2]) if words[0] == "git" and len(words) > 1 else words[0]
        rules.append(f"command({target})")
    return list(dict.fromkeys(rules))


def _claude_resume(cmd: List[str], conversation: str, prompt: str) -> List[str]:
    out = list(cmd)
    out[out.index("-p") + 1] = prompt
    if "--resume" in out:
        out[out.index("--resume") + 1] = conversation
    else:
        out[out.index("-p"):out.index("-p")] = ["--resume", conversation]
    return out


def _agy_resume(cmd: List[str], conversation: str, prompt: str, extra_rules: List[str]) -> List[str]:
    out = list(cmd)
    out[out.index("--print") + 1] = prompt
    if "--conversation" not in out:
        out.extend(["--conversation", conversation])
    if "--settings" in out:
        i = out.index("--settings") + 1
        settings = json.loads(out[i])
    else:
        settings = {"permissions": {"allow": []}}
        out.extend(["--settings", ""])
        i = len(out) - 1
    allow = settings["permissions"]["allow"]
    allow.extend(r for r in extra_rules if r not in allow)
    out[i] = json.dumps(settings)
    return out


def _pump_plain(proc: subprocess.Popen, out: Any, quota_handler: Callable[[str, str], None]) -> None:
    """Log a non-structured provider stream while watching error-shaped lines."""
    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            continue
        out.write((line + "\n").encode("utf-8", "replace"))
        out.flush()
        quota_handler(line, "stdout")


_PI_TIME_LIMIT_RE = re.compile(r"This call reached its time limit", re.IGNORECASE)


def _live_writer_for_run(run: Dict[str, Any], provider: str):
    """Build a manifest.live.LiveWriter for a worker run, or None."""
    try:
        from manifest.live import LiveWriter
    except Exception:
        return None
    meta = run.get("meta") or {}
    if not isinstance(meta, dict):
        meta = {}
    thread = ""
    try:
        thread = _s._thread_root(meta)
    except Exception:
        thread = ""
    if not thread:
        thread = str(
            meta.get("thread_root")
            or meta.get("thread_id")
            or meta.get("thread")
            or meta.get("id")
            or run.get("worker_id")
            or ""
        )
    # The thread root above is the initiator's chat; the worker's own thread is its session id, adopted from the stream.
    try:
        return LiveWriter(thread="", provider=provider, key=f"{provider}-{run.get('worker_id') or thread or 'run'}")
    except Exception:
        return None


def _pump_pi(
    proc: subprocess.Popen, out: Any, run: Dict[str, Any],
    quota_handler: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Log pi JSON stream, track tokens and enforce caps."""
    def _send_steer(text: str) -> None:
        stdin = getattr(proc, "stdin", None)
        if stdin is None or getattr(stdin, "closed", False) or text.startswith("["):
            return
        payload = json.dumps({"type": "steer", "message": text.rstrip("\n")}) + "\n"
        try:
            try:
                stdin.write(payload.encode("utf-8", "replace"))
            except TypeError:
                stdin.write(payload)
            stdin.flush()
        except Exception:
            pass

    def write(text: str) -> None:
        out.write((text.rstrip("\n") + "\n").encode("utf-8", "replace"))
        out.flush()
        _send_steer(text)

    live_writer = _live_writer_for_run(run, "pi")

    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            continue
        out.write((line + "\n").encode("utf-8", "replace"))
        out.flush()
        if live_writer is not None:
            try:
                live_writer.feed_line(line)
            except Exception:
                pass
        if quota_handler:
            quota_handler(line, "stdout")
        if _PI_TIME_LIMIT_RE.search(line) and not run.get("time_limit_hit"):
            run["time_limit_hit"] = (_PI_TIME_LIMIT_RE.search(line).group(0))
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        ev_type = ev.get("type")
        if ev_type == "session" and ev.get("id"):
            run["conversation"] = ev["id"]  # pi's session header: lets the HUD map a thread run to its chat.
        if ev_type in ("tool_call", "tool_execution_start", "tool_use"):
            tid = ev.get("id") or ev.get("toolCallId") or ev.get("call_id") or ""
            seen_tools = run.setdefault("seen_tool_ids", set())
            if not (tid and tid in seen_tools):
                if tid:
                    seen_tools.add(tid)
                tc = ev.get("toolCall") if isinstance(ev.get("toolCall"), dict) else {}
                tool_name = ev.get("toolName") or ev.get("name") or ev.get("tool") or tc.get("name") or tc.get("toolName") or ""
                params = ev.get("input") or ev.get("arguments") or ev.get("args") or tc.get("input") or tc.get("arguments") or {}
                _progress_guard_note_tool(run, write, str(tool_name), params, edit_tool_names=_PI_EDIT_TOOLS)
            continue
        if ev_type == "message_end":
            msg = ev.get("message") or {}
            if msg.get("role") == "assistant":
                # tool calls may be embedded in assistant message content
                content = msg.get("content")
                if isinstance(content, list):
                    for item in content:
                        if isinstance(item, dict) and item.get("type") in ("toolCall", "tool_use", "tool_call"):
                            tid = item.get("id") or item.get("toolCallId") or ""
                            seen_tools = run.setdefault("seen_tool_ids", set())
                            if tid and tid in seen_tools:
                                continue
                            if tid:
                                seen_tools.add(tid)
                            tool_name = item.get("name") or item.get("toolName") or ""
                            params = item.get("arguments") or item.get("input") or item.get("args") or {}
                            _progress_guard_note_tool(run, write, str(tool_name), params, edit_tool_names=_PI_EDIT_TOOLS)
                # Check for errors first
                stop_reason = msg.get("stopReason") or ev.get("stopReason")
                error_message = msg.get("errorMessage") or msg.get("error") or ev.get("errorMessage") or ev.get("error")
                if stop_reason == "error" or error_message:
                    if isinstance(error_message, dict):
                        error_message = error_message.get("message") or str(error_message)
                    error_message = str(error_message or "").strip()
                    if error_message:
                        run["error"] = error_message
                        run["last_error"] = error_message
                        # Call quota handler for theos_insufficient or quota-related errors
                        if quota_handler:
                            try:
                                quota_handler(error_message, "error_event")
                                quota_handler(line, "error_event")
                            except Exception:
                                pass
                        if "theos_insufficient" in error_message.lower() or "theos_exhausted" in error_message.lower():
                            if quota_handler:
                                try:
                                    quota_handler(error_message, "error_event")
                                except Exception:
                                    pass
                u = msg.get("usage") or {}
                inp = int(u.get("input") or 0)
                outp = int(u.get("output") or 0)
                think = int(u.get("reasoning") or 0)
                cache = int(u.get("cacheRead") or 0)
                step_cost = inp + outp + think + int(cache * _cache_weight())
                run["spent"] = run.get("spent", 0) + step_cost
                run["last_step"] = (inp + outp) or run.get("last_step", 0)
                usage = run.setdefault("usage", {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "thinking_tokens": 0,
                    "cache_read_tokens": 0,
                })
                usage["input_tokens"] += inp
                usage["output_tokens"] += outp
                usage["thinking_tokens"] += think
                usage["cache_read_tokens"] += cache
                # Extract assistant text
                text_parts = []
                content = msg.get("content")
                if isinstance(content, str):
                    text_parts.append(content)
                elif isinstance(content, list):
                    for item in content:
                        if isinstance(item, dict):
                            if item.get("type") == "text" and item.get("text"):
                                text_parts.append(str(item.get("text")))
                            elif item.get("text"):
                                text_parts.append(str(item.get("text")))
                elif content is None and msg.get("text"):
                    text_parts.append(str(msg.get("text")))
                full_text = "\n".join([t for t in text_parts if t and str(t).strip()]).strip()
                if full_text:
                    run["last_text"] = full_text
                    run["response"] = full_text
                if run.get("cap"):
                    spent = run.get("spent", 0)
                    if "cap_logged" not in run or run["cap_logged"] != spent:
                        run["cap_logged"] = spent
                        write(f"[cap] spent {spent} of {run['cap']}, soft {run.get('soft', 0)}")
                _s._check_cap(run)


def _pump_cursor(
    proc: subprocess.Popen, out: Any, run: Dict[str, Any],
    quota_handler: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Read Cursor stream-json output, track activity, final text and usage."""
    def write(text: str) -> None:
        out.write((text.rstrip("\n") + "\n").encode("utf-8", "replace"))
        out.flush()

    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            continue
        out.write((line + "\n").encode("utf-8", "replace"))
        out.flush()
        if quota_handler:
            quota_handler(line, "stdout")
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        # Any JSON line is activity.
        run["last_activity"] = time.time()
        run["conversation"] = ev.get("session_id") or run.get("conversation")  # resumed via --resume
        kind = ev.get("type")
        if kind == "assistant":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
            text_parts = []
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                text_parts.append(content)
            elif isinstance(content, list):
                for item in content:
                    if isinstance(item, dict):
                        if item.get("type") == "text" and item.get("text"):
                            text_parts.append(str(item.get("text")))
                        elif item.get("text") and not item.get("type"):
                            text_parts.append(str(item.get("text")))
            elif msg.get("text"):
                text_parts.append(str(msg.get("text")))
            full_text = "\n".join([t for t in text_parts if t and str(t).strip()]).strip()
            if full_text:
                run["last_text"] = full_text
                run["response"] = full_text
        elif kind == "result":
            result = ev.get("result")
            if result is None:
                result = ev.get("response")
            if result is not None and str(result).strip():
                run["last_text"] = str(result)
                run["response"] = str(result)
            usage = ev.get("usage")
            if isinstance(usage, dict):
                usage_out = run.setdefault("usage", {})
                for k, alt in (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
                               ("thinking_tokens", "reasoningTokens"), ("cache_read_tokens", "cacheReadTokens")):
                    v = usage.get(k) if usage.get(k) is not None else usage.get(alt)  # cursor-agent sends camelCase
                    if v is not None:
                        try:
                            usage_out[k] = int(v or 0)
                        except Exception:
                            pass
                inp = int(usage_out.get("input_tokens") or 0)
                outp = int(usage_out.get("output_tokens") or 0)
                think = int(usage_out.get("thinking_tokens") or 0)
                cache = int(usage_out.get("cache_read_tokens") or 0)
                run["spent"] = run.get("spent", 0) + inp + outp + think + int(cache * _cache_weight())
                run["last_step"] = (inp + outp) or run.get("last_step", 0)
            if run.get("cap"):
                spent = run.get("spent", 0)
                if "cap_logged" not in run or run["cap_logged"] != spent:
                    run["cap_logged"] = spent
                    write(f"[cap] spent {spent} of {run['cap']}, soft {run.get('soft', 0)}")
            _s._check_cap(run)


def _pump_codex(
    proc: subprocess.Popen, out: Any, run: Dict[str, Any],
    quota_handler: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Read `codex exec --json` events, track activity, final text and usage.

    Event shapes (one JSON object per line): thread.started carries the
    thread id, item.completed with an agent_message item carries assistant
    text, and turn.completed carries the token usage. The cursor-style
    assistant/result shapes are accepted too, so a flat fixture parses.
    """
    def write(text: str) -> None:
        out.write((text.rstrip("\n") + "\n").encode("utf-8", "replace"))
        out.flush()

    def _set_text(text: Any) -> None:
        if text is not None and str(text).strip():
            run["last_text"] = str(text)
            run["response"] = str(text)

    def _apply_usage(usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        usage_out = run.setdefault("usage", {})
        for k, alt in (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
                       ("thinking_tokens", "reasoning_output_tokens"), ("cache_read_tokens", "cached_input_tokens")):
            v = usage.get(k)
            if v is None and alt in usage:
                v = usage.get(alt)
            if v is not None:
                try:
                    usage_out[k] = int(v or 0)
                except Exception:
                    pass
        # camelCase fallbacks for reasoning/cache under their other names
        for k, alt in (("thinking_tokens", "reasoningTokens"), ("cache_read_tokens", "cacheReadTokens")):
            if usage_out.get(k) in (None, 0) and usage.get(alt) is not None:
                try:
                    usage_out[k] = int(usage.get(alt) or 0)
                except Exception:
                    pass
        inp = int(usage_out.get("input_tokens") or 0)
        outp = int(usage_out.get("output_tokens") or 0)
        think = int(usage_out.get("thinking_tokens") or 0)
        cache = int(usage_out.get("cache_read_tokens") or 0)
        spent = inp + outp + think + int(cache * _cache_weight())
        # A turn's usage replaces the running total only when it is not
        # smaller than what we already counted for this same turn stream.
        if spent > run.get("spent", 0) or not run.get("usage_seen"):
            run["usage_seen"] = True
            run["spent"] = run.get("spent", 0) + spent if run.get("usage_events", 0) else spent
            run["usage_events"] = run.get("usage_events", 0) + 1
        run["last_step"] = (inp + outp) or run.get("last_step", 0)
        if run.get("cap"):
            spent_now = run.get("spent", 0)
            if run.get("cap_logged") != spent_now:
                run["cap_logged"] = spent_now
                write(f"[cap] spent {spent_now} of {run['cap']}, soft {run.get('soft', 0)}")
        with contextlib.suppress(Exception):
            _s._check_cap(run)

    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            continue
        out.write((line + "\n").encode("utf-8", "replace"))
        out.flush()
        if quota_handler:
            quota_handler(line, "stdout")
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        # Any JSON line is activity.
        run["last_activity"] = time.time()
        kind = ev.get("type")
        thread_id = ev.get("thread_id") or ev.get("session_id")
        if thread_id:
            run["conversation"] = thread_id
        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        if kind in ("item.completed", "item.updated") and item:
            if item.get("type") == "agent_message":
                _set_text(item.get("text") or item.get("content"))
            continue
        if kind == "turn.completed":
            _apply_usage(ev.get("usage"))
            continue
        if kind in ("turn.failed", "error"):
            err = ev.get("error") or ev.get("message")
            if isinstance(err, dict):
                err = err.get("message") or ""
            if err and str(err).strip():
                run["error"] = str(err)
                run["last_error"] = str(err)
            continue
        # Cursor-style fallbacks (assistant / result / agent_message events).
        if kind == "assistant":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
            content = msg.get("content")
            if isinstance(content, str):
                _set_text(content)
            elif isinstance(content, list):
                parts = [str(p.get("text")) for p in content
                         if isinstance(p, dict) and p.get("text") and p.get("type") in (None, "text", "output_text")]
                if parts:
                    _set_text("\n".join(parts))
            elif msg.get("text"):
                _set_text(msg.get("text"))
        elif kind in ("result", "agent_message"):
            _set_text(ev.get("result") or ev.get("response") or ev.get("text") or item.get("text"))
        if ev.get("usage"):
            _apply_usage(ev.get("usage"))


pump_codex = _pump_codex


def _pump_grok(
    proc: subprocess.Popen, out: Any, run: Dict[str, Any],
    quota_handler: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Read `grok -p --output-format streaming-json` events, track activity,
    final text, token usage and the session id."""

    def _set_text(text: Any) -> None:
        if text is not None and str(text).strip():
            run["last_text"] = str(text)
            run["response"] = str(text)

    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            continue
        out.write((line + "\n").encode("utf-8", "replace"))
        out.flush()
        if quota_handler:
            quota_handler(line, "stdout")
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        run["last_activity"] = time.time()
        kind = ev.get("type")
        if kind == "text":
            _set_text(ev.get("data"))
        elif kind == "tool_call":
            title = ev.get("title") or ev.get("name") or "tool"
            out.write((f"[tool] {title}\n").encode("utf-8", "replace"))
            out.flush()
        elif kind == "end":
            usage = ev.get("usage")
            if isinstance(usage, dict):
                usage_out = run.setdefault("usage", {})
                for k in ("input_tokens", "output_tokens", "total_tokens"):
                    v = usage.get(k)
                    if v is not None:
                        try:
                            usage_out[k] = int(v or 0)
                        except Exception:
                            pass
                inp = int(usage_out.get("input_tokens") or 0)
                outp = int(usage_out.get("output_tokens") or 0)
                if not usage_out.get("total_tokens"):
                    usage_out["total_tokens"] = inp + outp
                run["last_step"] = (inp + outp) or run.get("last_step", 0)
                run["usage_seen"] = True
                run["spent"] = usage_out["total_tokens"]
            sid = ev.get("sessionId") or ev.get("session_id")
            if sid:
                run["conversation"] = str(sid)


pump_grok = _pump_grok


def _pump_qwen(
    proc: subprocess.Popen, out: Any, run: Dict[str, Any],
    quota_handler: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Read `qwen -p --output-format stream-json` events, track activity, text and usage.

    Qwen's stream is Claude-Code-like (system/assistant/user/result). Assistant
    messages carry content blocks, and the final result line carries the
    session id, token usage, the final text and any error.
    """
    def write(text: str) -> None:
        out.write((text.rstrip("\n") + "\n").encode("utf-8", "replace"))
        out.flush()

    def _set_text(text: Any) -> None:
        if text is not None and str(text).strip():
            run["last_text"] = str(text)
            run["response"] = str(text)

    def _apply_usage(usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        usage_out = run.setdefault("usage", {})
        for k, alt in (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
                       ("thinking_tokens", "reasoning_output_tokens"), ("cache_read_tokens", "cached_input_tokens")):
            v = usage.get(k)
            if v is None and alt in usage:
                v = usage.get(alt)
            if v is not None:
                try:
                    usage_out[k] = int(v or 0)
                except Exception:
                    pass
        inp = int(usage_out.get("input_tokens") or 0)
        outp = int(usage_out.get("output_tokens") or 0)
        think = int(usage_out.get("thinking_tokens") or 0)
        cache = int(usage_out.get("cache_read_tokens") or 0)
        spent = inp + outp + think + int(cache * _cache_weight())
        if spent > run.get("spent", 0) or not run.get("usage_seen"):
            run["usage_seen"] = True
            run["spent"] = run.get("spent", 0) + spent if run.get("usage_events", 0) else spent
            run["usage_events"] = run.get("usage_events", 0) + 1
        run["last_step"] = (inp + outp) or run.get("last_step", 0)
        if run.get("cap"):
            spent_now = run.get("spent", 0)
            if run.get("cap_logged") != spent_now:
                run["cap_logged"] = spent_now
                write(f"[cap] spent {spent_now} of {run['cap']}, soft {run.get('soft', 0)}")
        with contextlib.suppress(Exception):
            _s._check_cap(run)

    def _record_error(err: Any) -> None:
        if isinstance(err, dict):
            err = err.get("message") or ""
        if err and str(err).strip():
            run["error"] = str(err)
            run["last_error"] = str(err)
            if quota_handler:
                quota_handler(str(err), "error_event")

    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            continue
        out.write((line + "\n").encode("utf-8", "replace"))
        out.flush()
        if quota_handler:
            quota_handler(line, "stdout")
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        run["last_activity"] = time.time()
        error_text = _s._quota_error_event_text(ev)
        if error_text and quota_handler:
            quota_handler(error_text, "error_event")
        kind = ev.get("type")
        sid = ev.get("session_id") or ev.get("sessionId")
        if sid:
            run["conversation"] = str(sid)
        if kind == "assistant":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            _apply_usage(msg.get("usage"))
            parts: List[str] = []
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype in ("text", "output_text"):
                    text = block.get("text")
                    if text:
                        parts.append(str(text))
                elif btype in ("tool_use", "tool_call"):
                    name = str(block.get("name") or block.get("tool") or "tool")
                    write(f"[tool] {name}")
            if parts:
                _set_text("\n".join(parts))
        elif kind == "result":
            _apply_usage(ev.get("usage"))
            if ev.get("is_error") or str(ev.get("subtype") or "").startswith("error"):
                _record_error(ev.get("error") or ev.get("result"))
            if ev.get("result") is not None:
                _set_text(ev.get("result"))
        elif kind == "error":
            _record_error(ev.get("error") or ev.get("message"))
        elif ev.get("usage"):
            _apply_usage(ev.get("usage"))


pump_qwen = _pump_qwen


def _pump_kiro(
    proc: subprocess.Popen, out: Any, run: Dict[str, Any],
    quota_handler: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Read `kiro-cli chat --no-interactive --output-format stream-json` lines.

    Kiro emits ACP-shaped events wrapped as {"type": ..., "data": ...}:
    runStarted, metadata (sessionId), sessionUpdate (agent_message_chunk,
    tool_call, tool_call_update) and runFinished (status, finalText).
    """
    def write(text: str) -> None:
        out.write((text.rstrip("\n") + "\n").encode("utf-8", "replace"))
        out.flush()

    def _set_text(text: Any) -> None:
        if text is not None and str(text).strip():
            run["last_text"] = str(text)
            run["response"] = str(text)

    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            continue
        out.write((line + "\n").encode("utf-8", "replace"))
        out.flush()
        if quota_handler:
            quota_handler(line, "stdout")
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        run["last_activity"] = time.time()
        kind = ev.get("type")
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        sid = data.get("sessionId") or data.get("session_id")
        if sid:
            run["conversation"] = str(sid)
        if kind == "sessionUpdate":
            up = data.get("update") if isinstance(data.get("update"), dict) else {}
            s_up = up.get("sessionUpdate")
            if s_up == "agent_message_chunk":
                content = up.get("content") if isinstance(up.get("content"), dict) else {}
                if content.get("type") in (None, "text"):
                    _set_text(content.get("text"))
            elif s_up in ("tool_call", "tool_call_update"):
                title = up.get("title") or up.get("name") or up.get("kind") or "tool"
                write(f"[tool] {title}")
            elif s_up in ("agent_thought_chunk", "thought"):
                content = up.get("content") if isinstance(up.get("content"), dict) else {}
                thought = str(content.get("text") or "").strip()
                if thought:
                    run["last_thought"] = thought
            continue
        if kind in ("runFinished", "runError"):
            status = str(data.get("status") or "")
            final = data.get("finalText")
            if final:
                _set_text(final)
            if kind == "runError" or status not in ("", "success"):
                err = data.get("error") or data.get("message") or status
                if isinstance(err, dict):
                    err = err.get("message") or ""
                if err and str(err).strip():
                    run["error"] = str(err)
                    run["last_error"] = str(err)
            continue
        if ev.get("usage"):
            usage = ev.get("usage")
            if isinstance(usage, dict):
                usage_out = run.setdefault("usage", {})
                for k in ("input_tokens", "output_tokens", "total_tokens"):
                    if usage.get(k) is not None:
                        try:
                            usage_out[k] = int(usage.get(k) or 0)
                        except Exception:
                            pass


pump_kiro = _pump_kiro


def _pump_kimi(
    proc: subprocess.Popen, out: Any, run: Dict[str, Any],
    quota_handler: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Read `kimi -p --output-format stream-json` lines, track text, tools, usage and errors.

    Kimi streams wire-shaped JSON (the same events its sessions log to
    agents/main/wire.jsonl): a meta line, context.append_message events whose
    message carries role/content blocks and toolCalls, context.append_loop_event
    step markers, turn.ended (reason + error), token_counting.turn_recorded and
    prompt.completed. Plain message lines (role/content, no type) are accepted too.
    """
    def write(text: str) -> None:
        out.write((text.rstrip("\n") + "\n").encode("utf-8", "replace"))
        out.flush()

    def _set_text(text: Any) -> None:
        if text is not None and str(text).strip():
            run["last_text"] = str(text)
            run["response"] = str(text)

    def _record_error(err: Any) -> None:
        if isinstance(err, dict):
            err = err.get("message") or err.get("code") or ""
        if err and str(err).strip():
            run["error"] = str(err)
            run["last_error"] = str(err)
            if quota_handler:
                quota_handler(str(err), "error_event")

    def _apply_tokens(tokens: Any) -> None:
        if isinstance(tokens, bool) or not isinstance(tokens, (int, float)):
            return
        t = int(tokens)
        if t <= 0:
            return
        usage_out = run.setdefault("usage", {})
        usage_out["total_tokens"] = int(usage_out.get("total_tokens") or 0) + t
        run["spent"] = int(run.get("spent") or 0) + t
        run["last_step"] = t
        run["usage_seen"] = True

    def _message(msg: Any) -> None:
        if not isinstance(msg, dict):
            return
        role = str(msg.get("role") or "")
        parts: List[str] = []
        content = msg.get("content")
        blocks = content if isinstance(content, list) else ([content] if content is not None else [])
        for block in blocks:
            if isinstance(block, str):
                if block.strip():
                    parts.append(block)
                continue
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "")
            if btype in ("text", "output_text"):
                txt = block.get("text")
                if txt:
                    parts.append(str(txt))
            elif btype in ("tool_use", "toolCall", "tool_call"):
                name = str(block.get("name") or block.get("toolName") or block.get("tool") or "tool")
                write(f"[tool] {name}")
            elif btype in ("thinking", "reasoning", "thought"):
                thought = str(block.get("text") or block.get("thinking") or "").strip()
                if thought:
                    run["last_thought"] = thought
        for call in (msg.get("toolCalls") if isinstance(msg.get("toolCalls"), list) else []):
            if isinstance(call, dict):
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = str(call.get("name") or fn.get("name") or "tool")
                write(f"[tool] {name}")
        if role in ("", "assistant") and parts:
            _set_text("\n".join(parts))

    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            continue
        out.write((line + "\n").encode("utf-8", "replace"))
        out.flush()
        if quota_handler:
            quota_handler(line, "stdout")
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        run["last_activity"] = time.time()
        error_text = _s._quota_error_event_text(ev)
        if error_text and quota_handler:
            quota_handler(error_text, "error_event")
        sid = ev.get("session_id") or ev.get("sessionId") or ev.get("conversation_id")
        if not sid and isinstance(ev.get("session"), dict):
            sid = ev["session"].get("id") or ev["session"].get("sessionId")
        if not sid and isinstance(ev.get("message"), dict):
            sid = ev["message"].get("sessionId")
        if sid:
            run["conversation"] = str(sid)
        kind = str(ev.get("type") or "")
        if kind == "context.append_message":
            _message(ev.get("message"))
        elif kind == "context.append_loop_event":
            event = ev.get("event") if isinstance(ev.get("event"), dict) else {}
            if event.get("finishReason") in ("error", "aborted"):
                run["last_step_error"] = str(event.get("finishReason"))
        elif kind == "turn.ended":
            _record_error(ev.get("error"))
            if str(ev.get("reason") or "") == "failed" and not run.get("error"):
                _record_error("turn failed")
        elif kind == "token_counting.turn_recorded":
            _apply_tokens(ev.get("tokens"))
        elif kind == "prompt.completed":
            if str(ev.get("reason") or "") == "failed" and not run.get("error"):
                _record_error("prompt failed")
        elif kind in ("message", "assistant", "response") or (not kind and ev.get("role") in ("assistant", "user")):
            _message(ev)
        elif ev.get("usage"):
            usage = ev.get("usage")
            if isinstance(usage, dict):
                usage_out = run.setdefault("usage", {})
                for k in ("input_tokens", "output_tokens", "total_tokens"):
                    if usage.get(k) is not None:
                        try:
                            usage_out[k] = int(usage.get(k) or 0)
                        except Exception:
                            pass


pump_kimi = _pump_kimi


def _pump_vibe(
    proc: subprocess.Popen, out: Any, run: Dict[str, Any],
    quota_handler: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Read `vibe -p --output streaming` entries, track text, tools, usage and errors.

    Vibe prints one public session entry per JSON line: message entries carry
    role/content blocks, reasoning entries carry thoughts, effect entries carry
    tool calls with their state, and checkpoint entries note compaction. The
    session id is on every entry (sessionId); token usage arrives on usage (or
    tokenUsage) objects and turn errors on effect state, error or turn lines.
    """
    def write(text: str) -> None:
        out.write((text.rstrip("\n") + "\n").encode("utf-8", "replace"))
        out.flush()

    def _set_text(text: Any) -> None:
        if text is not None and str(text).strip():
            run["last_text"] = str(text)
            run["response"] = str(text)

    def _record_error(err: Any) -> None:
        if isinstance(err, dict):
            err = err.get("message") or err.get("code") or ""
        if err and str(err).strip():
            run["error"] = str(err)
            run["last_error"] = str(err)
            if quota_handler:
                quota_handler(str(err), "error_event")

    def _apply_tokens(tokens: Any) -> None:
        if isinstance(tokens, bool) or not isinstance(tokens, (int, float)):
            return
        t = int(tokens)
        if t <= 0:
            return
        usage_out = run.setdefault("usage", {})
        usage_out["total_tokens"] = int(usage_out.get("total_tokens") or 0) + t
        run["spent"] = int(run.get("spent") or 0) + t
        run["last_step"] = t
        run["usage_seen"] = True

    def _apply_usage(usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        usage_out = run.setdefault("usage", {})
        for k, alt in (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
                       ("cached_input_tokens", "cachedInputTokens"), ("total_tokens", "totalTokens")):
            v = usage.get(k)
            if v is None and alt in usage:
                v = usage.get(alt)
            if v is not None:
                try:
                    usage_out[k] = int(v or 0)
                except Exception:
                    pass
        inp = int(usage_out.get("input_tokens") or 0)
        outp = int(usage_out.get("output_tokens") or 0)
        total = int(usage_out.get("total_tokens") or 0)
        if total <= 0:
            total = inp + outp
        if total > 0:
            usage_out["total_tokens"] = total
            run["spent"] = int(run.get("spent") or 0) + total if run.get("usage_events") else total
            run["usage_events"] = int(run.get("usage_events") or 0) + 1
            run["last_step"] = (inp + outp) or total
            run["usage_seen"] = True

    def _content(blocks: Any) -> List[str]:
        parts: List[str] = []
        content = blocks if isinstance(blocks, list) else ([blocks] if blocks is not None else [])
        for block in content:
            if isinstance(block, str):
                if block.strip():
                    parts.append(block)
                continue
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "")
            if btype in ("text", "output_text"):
                txt = block.get("text")
                if txt:
                    parts.append(str(txt))
            elif btype in ("tool_use", "toolCall", "tool_call"):
                name = str(block.get("name") or block.get("toolName") or block.get("tool") or "tool")
                write(f"[tool] {name}")
            elif btype in ("thinking", "reasoning", "thought"):
                thought = str(block.get("text") or block.get("thinking") or "").strip()
                if thought:
                    run["last_thought"] = thought
        return parts

    def _message(msg: Any) -> None:
        if not isinstance(msg, dict):
            return
        role = str(msg.get("role") or "")
        parts = _content(msg.get("content"))
        if role in ("", "assistant") and parts:
            _set_text("\n".join(parts))

    def _effect(ev: Dict[str, Any]) -> None:
        detail = ev.get("detail") if isinstance(ev.get("detail"), dict) else {}
        state = ev.get("state") if isinstance(ev.get("state"), dict) else {}
        name = str(detail.get("toolName") or ev.get("title") or "tool")
        write(f"[tool] {name}")
        status = str(state.get("status") or "")
        if state.get("error"):
            _record_error(state.get("error"))
        elif status in ("failed", "cancelled"):
            _record_error(state.get("reason") or status)

    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            continue
        out.write((line + "\n").encode("utf-8", "replace"))
        out.flush()
        if quota_handler:
            quota_handler(line, "stdout")
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        run["last_activity"] = time.time()
        error_text = _s._quota_error_event_text(ev)
        if error_text and quota_handler:
            quota_handler(error_text, "error_event")
        sid = ev.get("sessionId") or ev.get("session_id")
        if not sid and isinstance(ev.get("session"), dict):
            sid = ev["session"].get("id") or ev["session"].get("sessionId")
        if sid:
            run["conversation"] = str(sid)
        kind = str(ev.get("type") or "")
        if kind == "message" or (not kind and ev.get("role")):
            _message(ev)
        elif kind == "reasoning":
            thought = str(ev.get("text") or "").strip()
            if not thought and isinstance(ev.get("summary"), list):
                thought = " ".join(str(s) for s in ev["summary"] if str(s).strip()).strip()
            if thought:
                run["last_thought"] = thought
        elif kind == "effect":
            _effect(ev)
        elif kind == "checkpoint":
            msg = ev.get("message")
            if msg:
                write(f"[checkpoint] {msg}")
        elif kind == "result":
            if ev.get("is_error") or str(ev.get("subtype") or "").startswith("error") or ev.get("error"):
                _record_error(ev.get("error") or ev.get("result"))
            if ev.get("result") is not None:
                _set_text(ev.get("result"))
        elif kind in ("error", "turn.ended", "turn/ended"):
            if ev.get("error") or str(ev.get("reason") or "") in ("failed", "error"):
                _record_error(ev.get("error") or ev.get("reason") or "turn failed")
        elif ev.get("error") and not ev.get("content"):
            _record_error(ev.get("error"))
        if ev.get("usage"):
            _apply_usage(ev.get("usage"))
        if ev.get("tokenUsage"):
            _apply_usage(ev.get("tokenUsage"))
        if ev.get("tokens") is not None:
            _apply_tokens(ev.get("tokens"))


pump_vibe = _pump_vibe


def _pump_apple(
    proc: subprocess.Popen, out: Any, run: Dict[str, Any],
    quota_handler: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Read apple_llm stdout as the final report; exit 2 means model not ready."""
    def write(text: str) -> None:
        out.write((text.rstrip("\n") + "\n").encode("utf-8", "replace"))
        out.flush()

    chunks: List[str] = []
    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            continue
        out.write((line + "\n").encode("utf-8", "replace"))
        out.flush()
        chunks.append(line)
        run["last_activity"] = time.time()
        if quota_handler:
            quota_handler(line, "stdout")
    text = "\n".join(chunks).strip()
    if text:
        run["last_text"] = text
        run["response"] = text


def _pump_claude(
    proc: subprocess.Popen, out: Any, run: Dict[str, Any],
    quota_handler: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Read Claude's stream-json output, log text, track tokens and caps."""
    def write(text: str) -> None:
        out.write((text.rstrip("\n") + "\n").encode("utf-8", "replace"))
        out.flush()

    live_writer = _live_writer_for_run(run, "claude")

    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        if live_writer is not None:
            try:
                live_writer.feed_line(line)
            except Exception:
                pass
        try:
            ev = json.loads(line)
        except ValueError:
            write(line)
            if quota_handler:
                quota_handler(line, "stdout")
            continue
        error_text = _s._quota_error_event_text(ev)
        if error_text and quota_handler:
            quota_handler(error_text, "error_event")
        kind = ev.get("type")
        run["conversation"] = ev.get("session_id") or run.get("conversation")  # A stopped run never reaches its result.
        if kind == "assistant":
            msg = ev.get("message") or {}
            usage = msg.get("usage") or {}
            # One message arrives as several events with growing usage, so only count what's new.
            seen = run.setdefault("seen_messages", {})
            step_cost = int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0) + int(usage.get("output_tokens") or 0) + int(int(usage.get("cache_read_input_tokens") or 0) * _cache_weight())
            msg_id = msg.get("id") or f"no-id-{len(seen)}"  # Messages with no id can't be repeats of each other.
            new_cost = max(0, step_cost - seen.get(msg_id, 0))
            seen[msg_id] = max(step_cost, seen.get(msg_id, 0))
            run["spent"] = run.get("spent", 0) + new_cost
            # The next call resends the context, so that's its likely cost. Thinking and output vary too much to predict from.
            context = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "output_tokens"))
            run["last_step"] = context or run.get("last_step", 0)
            if run.get("cap"):
                spent = run.get("spent", 0)
                if "cap_logged" not in run or run["cap_logged"] != spent:
                    run["cap_logged"] = spent
                    write(f"[cap] spent {spent} of {run['cap']}, soft {run.get('soft', 0)}")
            _s._check_cap(run)
            text_parts = []
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    write(block.get("text", ""))
                    run["text_streamed"] = True
                    if block.get("text"):
                        text_parts.append(str(block.get("text")))
                elif btype == "tool_use":
                    tid = block.get("id") or ""
                    seen_tools = run.setdefault("seen_tool_ids", set())
                    if tid and tid in seen_tools:
                        continue
                    if tid:
                        seen_tools.add(tid)
                    tool_name = block.get("name") or ""
                    params = block.get("input") or {}
                    _progress_guard_note_tool(run, write, tool_name, params, edit_tool_names=_CLAUDE_EDIT_TOOLS)
            if text_parts:
                run["last_text"] = "\n".join(text_parts)
        elif kind == "result":
            run["conversation"] = ev.get("session_id") or run.get("conversation")
            run["response"] = ev.get("result") or ""
            usage = ev.get("usage") or {}
            run["usage"] = {
                "input_tokens": int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0),
                "output_tokens": int(usage.get("output_tokens") or 0),
                "cache_read_tokens": int(usage.get("cache_read_input_tokens") or 0),
            }
            if run["response"] and (not run.get("seen_messages") or not run.get("text_streamed")):
                write(str(run["response"]))


def classify_mcp_tool(tool_name: str) -> str:
    """Classify MCP tool into 'read', 'write', or 'publish_delete' (Roadmap Item 4a)."""
    tl = (tool_name or "").lower()
    norm = tl.split("__")[-1] if "__" in tl else tl
    publish_delete_kws = (
        "publish", "delete", "destroy", "drop", "terminate", "truncate",
        "purge", "rm", "unlink", "deploy", "release", "kill_all"
    )
    # Match whole words, so "rm" in "fill_form" or "drop" in "dropdown" is not a delete.
    # Keywords of 5+ letters also match inside a word ("unpublish", "redeploy", "deletePage").
    toks = [t for t in re.split(r"[^a-z0-9]+", norm) if t]
    if "kill_all" in norm or any(t == kw or (len(kw) >= 5 and kw in t) for t in toks for kw in publish_delete_kws):
        return "publish_delete"
    read_kws = ("read", "get", "list", "search", "find", "grep", "cat", "view", "show", "describe", "status")
    if any(norm.startswith(kw) or f"_{kw}" in norm or f"{kw}_" in norm for kw in read_kws):
        return "read"
    return "write"


def _check_publish_delete_gate(w_meta: Dict[str, Any], tool_name: str, params: Any = None) -> Optional[str]:
    """Roadmap Item 4a: publish_delete tools always require explicit human approval, regardless of mode."""
    if not isinstance(w_meta, dict):
        return None
    cls = classify_mcp_tool(tool_name)
    if cls == "publish_delete":
        return f"[MCP SAFETY GATE] Tool '{tool_name}' is classified as publish_delete and requires explicit user confirmation."
    return None


def _check_lead_tool_gate(w_meta: Dict[str, Any], tool_name: str, params: Any = None) -> Optional[str]:
    """Hard tool-call gate on lead/overseer/orchestrator workers (Roadmap Item 17)."""
    if not isinstance(w_meta, dict):
        return None
    if _is_principal_class_thread(w_meta):
        return None
    is_lead = "subagents" in (w_meta.get("capabilities") or []) or bool(re.search(r"\b(?:lead|overseer|orchestrator)\b", str(w_meta.get("role") or "").lower()))
    if not is_lead:
        return None

    tl = tool_name.lower()
    if tl in ("spin_worker", "spin_batch", "spin_swarm"):
        w_meta["lead_read_calls"] = 0
        if w_meta.get("id"):
            with contextlib.suppress(Exception):
                with _s._state_lock("workers"):
                    cur = _s._load_worker(w_meta["id"])
                    if cur:
                        cur["lead_read_calls"] = 0
                        _s._save_worker(cur)
        return None

    if tl in ("locate", "read_outline", "read_symbol", "context_slice"):
        return None

    read_tools = {"read_file", "read", "read_text_file", "grep", "search", "find", "search_chat", "read_chat"}
    is_read_tool = tl in read_tools or any(k in tl for k in ("read", "grep", "search"))
    if not is_read_tool:
        return None
    _p = str(params.get("path") or params.get("file_path") or params.get("AbsolutePath") or "") if isinstance(params, dict) else ""
    if any(s in _p.replace("\\", "/") for s in ("/antigravity-cli/mcp/", "/tool-results/")):
        return None  # A spilled MCP result is the tool's own output, not a project read.

    w_meta["lead_read_calls"] = int(w_meta.get("lead_read_calls") or 0) + 1
    if w_meta.get("id"):
        with contextlib.suppress(Exception):
            with _s._state_lock("workers"):
                cur = _s._load_worker(w_meta["id"])
                if cur:
                    cur["lead_read_calls"] = w_meta["lead_read_calls"]
                    _s._save_worker(cur)

    if w_meta["lead_read_calls"] == 6:
        return "[LEAD GATE BLOCKED] 5 read/grep calls used. Use locate(query) to get file:line coordinates without reading, then call spin_worker with code=[path:symbol] packets for a builder."
    elif w_meta["lead_read_calls"] > 6:
        return "[LEAD GATE HARD STOP] Lead worker continued reading after gate warning. Terminating runaway loop."
    return None


def _pump_agy(
    proc: subprocess.Popen, out: Any, run: Dict[str, Any],
    quota_handler: Optional[Callable[[str, str], None]] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> None:
    """Turn agy's event stream into a readable log, and note what got denied."""
    def write(text: str) -> None:
        out.write((text.rstrip("\n") + "\n").encode("utf-8", "replace"))
        out.flush()

    from worker_supervision import nudges as _nudges

    def guard_write(text: str) -> None:
        """Guard lines meant for the model ("make your edit now") also go to the worker's
        nudge queue: agy has no stdin, so its PreInvocation hook delivers them. Bracketed
        lines ([progress guard], [call cap]) are log-only status."""
        write(text)
        if run.get("worker_id") and not str(text).lstrip().startswith("["):
            with contextlib.suppress(Exception):
                _nudges.push(run["worker_id"], text)

    live_writer = _live_writer_for_run(run, "antigravity")

    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        if live_writer is not None:
            try:
                live_writer.feed_line(line)
            except Exception:
                pass
        try:
            ev = json.loads(line)
        except ValueError:
            write(line)
            if quota_handler:
                quota_handler(line, "stdout")
            # File tools don't report an error step: this notice is the only sign they were denied.
            m = re.search(r'required the "(\w+)" permission', line)
            if m and run.get("last_tool"):
                run["last_error"] = (m.group(1), run["last_tool"], run.get("last_tool_input"))
            continue
        error_text = _s._quota_error_event_text(ev)
        if error_text and quota_handler:
            quota_handler(error_text, "error_event")
        kind = ev.get("event")
        if kind == "init":
            run["conversation"] = ev.get("conversation_id") or run.get("conversation")
            if run.get("worker_id") and run.get("conversation"):
                with contextlib.suppress(Exception):
                    _nudges.bind_conversation(run["worker_id"], run["conversation"])
        elif kind == "step_update":
            st = ev.get("step_update") or {}
            used = st.get("usage") or {}
            step_cost = int(used.get("input_tokens") or 0) + int(used.get("output_tokens") or 0) + int(used.get("thinking_tokens") or 0) + int(int(used.get("cache_read_tokens") or 0) * _cache_weight())
            run["spent"] = run.get("spent", 0) + step_cost
            think = int(used.get("thinking_tokens") or 0)
            run["max_thinking"] = max(run.get("max_thinking", 0), think)
            # The next call resends the context, so that's its likely cost. Thinking varies too much to predict from.
            run["last_step"] = int(used.get("input_tokens") or 0) + int(used.get("output_tokens") or 0) or run.get("last_step", 0)
            if run.get("cap"):
                spent = run.get("spent", 0)
                if "cap_logged" not in run or run["cap_logged"] != spent:
                    run["cap_logged"] = spent
                    write(f"[cap] spent {spent} of {run['cap']}, soft {run.get('soft', 0)}")
            _s._check_cap(run)
            if run.get("cap") and step_cost > 0 and run["spent"] > run["cap"] and not run.get("overshoot_logged"):
                run["overshoot_logged"] = True
                write(f"[cap] one step overshot the cap by {run['spent'] - run['cap']:,} tokens ({step_cost:,} in that step)")
            params = (st.get("tool_info") or {}).get("parameters") or {}
            detail = params.get("CommandLine") or params.get("TargetFile") or params.get("Path") or json.dumps(params)[:200]
            start = params.get("StartLine") if "StartLine" in params else (params.get("start_line") if "start_line" in params else params.get("startLine"))
            end = params.get("EndLine") if "EndLine" in params else (params.get("end_line") if "end_line" in params else params.get("endLine"))
            offset = params.get("Offset") if "Offset" in params else params.get("offset")
            limit = params.get("Limit") if "Limit" in params else params.get("limit")

            range_suffix = ""
            if start is not None and end is not None:
                range_suffix = f" lines {start}-{end}"
            elif start is not None:
                range_suffix = f" lines {start}+"
            elif end is not None:
                range_suffix = f" lines 1-{end}"
            elif offset is not None and limit is not None:
                range_suffix = f" offset {offset} limit {limit}"
            elif offset is not None:
                range_suffix = f" offset {offset}"
            elif limit is not None:
                range_suffix = f" limit {limit}"

            detail_log = f"{detail}{range_suffix}"
            if st.get("step_type") == "tool":
                tool_name = st.get("tool_name") or ""
                if st.get("state") == "ACTIVE":
                    run["last_tool"] = str(detail)
                    run["last_tool_input"] = params
                    write(f"[tool] {tool_name}: {_s.one_line(str(detail_log), 200)}")

                    _progress_guard_note_tool(run, guard_write, tool_name, params)

                    w_meta = meta if meta is not None else run.get("meta")
                    if w_meta is None and run.get("worker_id"):
                        w_meta = _s._load_worker(run["worker_id"])
                    if w_meta and not w_meta.get("provider"):
                        w_meta = dict(w_meta, provider="antigravity")
                    if w_meta:
                        pub_del_denial = _check_publish_delete_gate(w_meta, tool_name, params)
                        if pub_del_denial:
                            write(f"[mcp safety gate] {pub_del_denial}")
                            # Keep what was attempted, so the supervisor can ask the user and
                            # resume instead of leaving the worker dead with an unread flag.
                            run["mcp_safety_denial"] = (tool_name, str(detail), params)
                            if hasattr(proc, "terminate"):
                                with contextlib.suppress(Exception):
                                    proc.terminate()
                        else:
                            lead_denial = _check_lead_tool_gate(w_meta, tool_name, params)
                            if lead_denial:
                                write(f"[lead gate] {lead_denial}")
                                run["lead_gate_denial"] = lead_denial
                                is_hard_stop = int(w_meta.get("lead_read_calls") or 0) > 6 or "HARD STOP" in lead_denial
                                if is_hard_stop and hasattr(proc, "terminate"):
                                    with contextlib.suppress(Exception):
                                        proc.terminate()
                            else:
                                denial = (_s._readonly_terminal_denial(w_meta, tool_name, params)
                                          or _s._packet_reread_denial(w_meta, tool_name, params)
                                          or _s._large_file_read_denial(w_meta, tool_name, params))
                                if denial:
                                    is_terminal = bool(getattr(_s, "_readonly_terminal_denial", lambda *a, **k: None)(w_meta, tool_name, params))
                                    label = "read-only terminal" if is_terminal else "read guard"
                                    write(f"[{label}] {denial}")
                                    run["read_guard_denial"] = denial
                                    w_meta["read_guard_hits"] = int(w_meta.get("read_guard_hits") or 0) + 1
                                    if w_meta.get("id"):
                                        with contextlib.suppress(Exception):
                                            with _s._state_lock("workers"):
                                                cur = _s._load_worker(w_meta["id"])
                                                if cur:
                                                    cur["read_guard_hits"] = w_meta["read_guard_hits"]
                                                    _s._save_worker(cur)
                                    if not is_terminal:
                                        _s._record_read_guard_hit(w_meta)
                                    if hasattr(proc, "terminate"):
                                        with contextlib.suppress(Exception):
                                            proc.terminate()
                elif st.get("state") == "ERROR":
                    write(f"[denied or failed] {tool_name}: {_s.one_line(str(detail_log), 200)}")
                    run["last_error"] = (tool_name, str(detail), params)
        elif kind == "result":
            res = ev.get("result") or {}
            run["conversation"] = res.get("conversation_id") or run.get("conversation")
            run["response"] = res.get("response") or ""
            run["usage"] = res.get("usage") or {}
            if run["response"]:
                write(run["response"])


def _process_copilot_event(ev: Dict[str, Any], run: Dict[str, Any], write: Callable[[str], None]) -> None:
    kind = ev.get("type")
    sess_id = ev.get("sessionId") or ev.get("data", {}).get("interactionId") or ev.get("id")
    if sess_id and not run.get("conversation"):
        run["conversation"] = sess_id

    if kind == "session.auto_mode_resolved":
        chosen = ev.get("data", {}).get("chosenModel")
        if chosen:
            run["model_used"] = chosen
    elif kind == "assistant.message":
        content = ev.get("data", {}).get("content") or ""
        if content:
            run["response"] = content
            write(content)
        model = ev.get("data", {}).get("model")
        if model and not run.get("model_used"):
            run["model_used"] = model
    elif kind == "result":
        if ev.get("sessionId"):
            run["conversation"] = ev["sessionId"]
        if ev.get("result") and not run.get("response"):
            run["response"] = ev["result"]
            write(str(ev["result"]))
        usage = ev.get("usage") or {}
        reqs = usage.get("premiumRequests")  # A request count, never credits.
        creds = usage.get("credits")
        if reqs is not None or creds is not None:
            u = run.setdefault("usage", {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "credits": 0.0, "requests": 0})
            if reqs is not None:
                u["requests"] = int(reqs)
            if creds is not None:
                u["credits"] = float(creds)
    elif kind == "session.usage_checkpoint":
        data = ev.get("data") or {}
        snap = data.get("accountingSnapshot") or {}
        credits_val = None
        if data.get("totalNanoAiu") is not None:
            credits_val = data["totalNanoAiu"] / 1e9
        elif snap.get("totalNanoAiu") is not None:
            credits_val = snap["totalNanoAiu"] / 1e9
        elif snap.get("credits") is not None:
            credits_val = float(snap["credits"])

        reqs_val = data.get("totalPremiumRequests")
        if reqs_val is None:
            reqs_val = snap.get("totalPremiumRequests")

        td = data.get("tokenDetails") or snap.get("tokenDetails") or {}
        inp = int((td.get("input") or {}).get("tokenCount", 0))
        out_tok = int((td.get("output") or {}).get("tokenCount", 0))
        cache_read = int((td.get("cache_read") or {}).get("tokenCount", 0))
        td_inp = inp
        td_write = int((td.get("cache_write") or td.get("cache_creation") or {}).get("tokenCount", 0))

        mm = data.get("modelMetrics") or snap.get("modelMetrics") or {}
        mm_inp = mm_out = mm_cache = mm_reasoning = 0
        for m_name, m_info in mm.items():
            if m_name and not run.get("model_used"):
                run["model_used"] = m_name
            mu = m_info.get("usage") or {}
            mm_inp += int(mu.get("inputTokens") or 0)
            mm_out += int(mu.get("outputTokens") or 0)
            mm_cache += int(mu.get("cacheReadTokens") or 0)
            mm_reasoning += int(mu.get("reasoningTokens") or 0)

        if mm_inp > inp:
            inp = mm_inp
        if mm_cache > cache_read:
            cache_read = mm_cache

        if not inp and not out_tok:
            inp = mm_inp
            out_tok = mm_out + mm_reasoning
            cache_read = mm_cache
        elif mm_reasoning:
            out_tok += mm_reasoning

        u = run.setdefault("usage", {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "credits": 0.0, "requests": 0})
        if credits_val is not None:
            u["credits"] = credits_val
        if reqs_val is not None:
            u["requests"] = int(reqs_val)
        # Checked against live events: tokenDetails.input already excludes cache reads and writes, while
        # modelMetrics inputTokens = uncached input + cache reads + cache writes. Fresh input = uncached + cache writes.
        if mm_inp:
            fresh_inp = _s._copilot_fresh_input(mm_inp, mm_cache)
        else:
            fresh_inp = td_inp + td_write
        u["input_tokens"] = fresh_inp
        u["output_tokens"] = out_tok
        u["cache_read_tokens"] = cache_read
        run["input_excludes_cache"] = True

        step_cost = fresh_inp + out_tok + int(cache_read * _cache_weight())
        new_cost = max(0, step_cost - run.get("seen_tokens", 0))
        run["seen_tokens"] = max(step_cost, run.get("seen_tokens", 0))
        run["spent"] = run.get("spent", 0) + new_cost
        run["last_step"] = step_cost or run.get("last_step", 0)
        if run.get("cap"):
            spent = run.get("spent", 0)
            if "cap_logged" not in run or run["cap_logged"] != spent:
                run["cap_logged"] = spent
                write(f"[cap] spent {spent} of {run['cap']}, soft {run.get('soft', 0)}")
        _s._check_cap(run)
    else:
        if "response" in ev and not run.get("response"):
            run["response"] = ev["response"]
            write(str(ev["response"]))
        if "credits" in ev:
            u = run.setdefault("usage", {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "credits": 0.0, "requests": 0})
            u["credits"] = float(ev["credits"])
        if "requests" in ev:
            u = run.setdefault("usage", {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "credits": 0.0, "requests": 0})
            u["requests"] = int(ev["requests"])
        if "usage" in ev and isinstance(ev["usage"], dict):
            u_dict = ev["usage"]
            u = run.setdefault("usage", {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "credits": 0.0, "requests": 0})
            if "credits" in u_dict:
                u["credits"] = float(u_dict["credits"])
            if "requests" in u_dict:
                u["requests"] = int(u_dict["requests"])
            for k_src, k_dst in [("input_tokens", "input_tokens"), ("input", "input_tokens"),
                                 ("output_tokens", "output_tokens"), ("output", "output_tokens"),
                                 ("cache_read_tokens", "cache_read_tokens"), ("cache_read", "cache_read_tokens")]:
                if k_src in u_dict:
                    u[k_dst] = int(u_dict[k_src] or 0)
            u["input_tokens"] = _s._copilot_fresh_input(u.get("input_tokens"), u.get("cache_read_tokens"))
            run["input_excludes_cache"] = True
            step_cost = u.get("input_tokens", 0) + u.get("output_tokens", 0)
            if step_cost:
                new_cost = max(0, step_cost - run.get("seen_tokens", 0))
                run["seen_tokens"] = max(step_cost, run.get("seen_tokens", 0))
                run["spent"] = run.get("spent", 0) + new_cost
                run["last_step"] = step_cost or run.get("last_step", 0)
                if run.get("cap"):
                    _s._check_cap(run)


def _pump_copilot(
    proc: subprocess.Popen, out: Any, run: Dict[str, Any],
    quota_handler: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Read Copilot's JSONL output, track text, tokens, credits and caps."""
    def write(text: str) -> None:
        out.write((text.rstrip("\n") + "\n").encode("utf-8", "replace"))
        out.flush()

    raw_lines = []
    for raw in proc.stdout:  # type: ignore[union-attr]
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        raw_lines.append(line)
        try:
            ev = json.loads(line)
        except ValueError:
            write(line)
            if quota_handler:
                quota_handler(line, "stdout")
            continue
        error_text = _s._quota_error_event_text(ev)
        if error_text and quota_handler:
            quota_handler(error_text, "error_event")
        _s._process_copilot_event(ev, run, write)
    if raw_lines:
        run["raw_output"] = "\n".join(raw_lines)

