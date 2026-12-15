"""Permission modes, requests, approvals and protected-command policy.

Moved from server.py (Subway 1.3.5). Rule: server-level names are read late through `_s.NAME` so tests that patch `server.X` still apply. Import this module through server, not directly."""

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

_MODE_ALIASES = {"standard": "ask", "dangerously_skip": "auto_approve"}
import server as _s


def get_permission_mode(thread_id: str = "") -> str:
    """The effective mode for a thread (a chat id or worker id): its own override if set, else the
    universal default. Oversight unless the user chose otherwise."""
    from core import settings_layers  # chat > project > device
    return settings_layers.get_setting("permission_mode", str(thread_id or "").strip(), default="ask")


def set_permission_mode(mode: str, thread_id: str = "") -> str:
    """Only the HUD and terminal call this: agents can't loosen oversight for themselves.

    With thread_id, sets (or with an empty mode, clears) that chat's or worker's own override
    instead of the universal default. A thread override always wins over the universal mode
    (see get_permission_mode)."""
    thread_id = str(thread_id or "").strip()
    if thread_id:
        mode = _s._MODE_ALIASES.get(mode, mode) if mode else ""
        if mode and mode not in _s.PERMISSION_MODES:
            return f"Error: mode must be one of {', '.join(_s.PERMISSION_MODES)}."
        with _s._state_lock("thread_settings"):
            data = _s._load_json("thread_settings.json")
            entry = data.get(thread_id)
            entry = dict(entry) if isinstance(entry, dict) else {}
            if mode:
                entry["permission_mode"] = mode
            else:
                entry.pop("permission_mode", None)
            if entry:
                data[thread_id] = entry
            else:
                data.pop(thread_id, None)
            _s._save_json("thread_settings.json", data)
        if mode:
            return f"[PERMISSION MODE] {thread_id}: {_s.PERMISSION_MODES[mode]} (overrides the universal mode)."
        return f"[PERMISSION MODE] {thread_id}: reset to the universal mode."
    mode = _s._MODE_ALIASES.get(mode, mode)
    if mode not in _s.PERMISSION_MODES:
        return f"Error: mode must be one of {', '.join(_s.PERMISSION_MODES)}."
    with _s._state_lock("config"):
        data = _s._load_json("config.json")
        data["permission_mode"] = mode
        _s._save_json("config.json", data)
    running = [w for w in _s._all_workers() if w.get("status") in _s.ACTIVE_WORKER_STATES]
    return f"[PERMISSION MODE] {_s.PERMISSION_MODES[mode]}. Applied to {len(running)} running workers."


def get_terminal_mode(thread_id: str = "") -> str:
    """How run_terminal treats requests from a thread: its own terminal override if set, else
    the universal terminal mode. Independent of the worker permission mode: terminal commands
    keep asking unless the user chose a terminal mode on purpose."""
    from core import settings_layers  # chat > project > device
    return settings_layers.get_setting("terminal_mode", str(thread_id or "").strip(), default="ask")


def set_terminal_mode(mode: str, thread_id: str = "") -> str:
    """Only the HUD and terminal call this. With thread_id, sets (or with an empty mode,
    clears) that chat's or worker's terminal override; otherwise the universal terminal mode.
    Merges into the thread's other settings instead of replacing them."""
    thread_id = str(thread_id or "").strip()
    if thread_id:
        mode = _s._MODE_ALIASES.get(mode, mode) if mode else ""
        if mode and mode not in _s.PERMISSION_MODES:
            return f"Error: mode must be one of {', '.join(_s.PERMISSION_MODES)}."
        with _s._state_lock("thread_settings"):
            data = _s._load_json("thread_settings.json")
            entry = data.get(thread_id)
            entry = dict(entry) if isinstance(entry, dict) else {}
            if mode:
                entry["terminal_mode"] = mode
            else:
                entry.pop("terminal_mode", None)
            if entry:
                data[thread_id] = entry
            else:
                data.pop(thread_id, None)
            _s._save_json("thread_settings.json", data)
        if mode:
            return (f"[TERMINAL MODE] {thread_id}: {_s.PERMISSION_MODES[mode]} for terminal commands "
                    "(overrides the universal mode).")
        return f"[TERMINAL MODE] {thread_id}: reset to the universal mode."
    mode = _s._MODE_ALIASES.get(mode, mode)
    if mode not in _s.PERMISSION_MODES:
        return f"Error: mode must be one of {', '.join(_s.PERMISSION_MODES)}."
    with _s._state_lock("config"):
        data = _s._load_json("config.json")
        data["terminal_mode"] = mode
        _s._save_json("config.json", data)
    return f"[TERMINAL MODE] {_s.PERMISSION_MODES[mode]} for terminal commands."


def get_protected_commands() -> List[str]:
    """The protected-command list from config.json, or the built-in defaults when unset."""
    value = _s._load_json("config.json").get("protected_commands")
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return list(terminals.PROTECTED_DEFAULTS)


def get_protected_exceptions() -> List[str]:
    """The protected-command exceptions from config.json, or the built-in defaults when unset."""
    value = _s._load_json("config.json").get("protected_exceptions")
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return list(terminals.PROTECTED_EXCEPTIONS_DEFAULTS)


def thread_permission_rows() -> Dict[str, Any]:
    """One row per chat or worker with its own permission-mode override, for the HUD."""
    overrides = _s._load_json("thread_settings.json")
    if not overrides:
        return {"threads": []}
    universal = _s.get_permission_mode()
    rows = []
    for thread_id, entry in overrides.items():
        mode = (entry or {}).get("permission_mode") if isinstance(entry, dict) else None
        if mode not in _s.PERMISSION_MODES:
            continue
        worker = _s._load_worker(thread_id) if _s.WORKER_ID_RE.match(thread_id) else None
        label = (worker.get("role") if worker else None) or _s._short_id(thread_id)
        rows.append({
            "thread_id": thread_id,
            "label": label,
            "permission_mode": mode,
            "universal": universal,
            "is_worker": bool(worker),
        })
    rows.sort(key=lambda r: r["label"])
    return {"threads": rows}


def approval_code(worker_id: str) -> str:
    """Six-character code shown only on user surfaces. Telling it to an agent is the approval."""
    return hmac.new(_s.hud_token().encode(), worker_id.encode(), hashlib.sha256).hexdigest()[:6].upper()


def _perm_dir() -> str:
    path = os.path.join(_s.SUBWAY_DIR, "permissions")
    os.makedirs(path, exist_ok=True)
    return path


def _perm_file(request_id: str) -> str:
    if not re.match(r"^perm_[0-9a-f]{8}$", request_id or ""):
        raise ValueError(f"invalid permission request '{request_id}'")
    return os.path.join(_s._perm_dir(), f"{request_id}.json")


_SETTLED_INDEX = ".settled.json"
_settled_mem: Dict[str, Any] = {"dir": "", "names": set()}
_settled_lock = threading.Lock()


def _settled_names(pdir: str) -> set:
    """Names of request files already answered or expired. A request is only ever written as
    "pending" when it is created under a fresh random id, so once settled it never needs reading
    again; the index survives restarts so a cold /api/status does not parse every old request."""
    with _settled_lock:
        if _settled_mem["dir"] != pdir:
            names: set = set()
            with contextlib.suppress(OSError, ValueError, TypeError):
                with open(os.path.join(pdir, _SETTLED_INDEX), "r", encoding="utf-8") as f:
                    names = set(json.load(f).get("names") or [])
            _settled_mem.update(dir=pdir, names=names)
        return set(_settled_mem["names"])


def _remember_settled(pdir: str, new: set, present: set) -> None:
    with _settled_lock:
        names = (set(_settled_mem["names"]) | new) & present  # drop names whose files were cleaned up
        _settled_mem.update(dir=pdir, names=names)
    fp = os.path.join(pdir, _SETTLED_INDEX)
    with contextlib.suppress(OSError):
        tmp = f"{fp}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"names": sorted(names)}, f)
        os.replace(tmp, fp)


def _pending_permissions(worker_id: str = "", station: str = "", now: Optional[float] = None) -> List[Dict[str, Any]]:
    out = []
    now_val = time.time() if now is None else now
    pdir = _s._perm_dir()
    settled = _settled_names(pdir)
    present: set = set()
    newly: set = set()
    for fp in glob.glob(os.path.join(pdir, "perm_*.json")):
        name = os.path.basename(fp)
        present.add(name)
        if name in settled:
            continue
        with contextlib.suppress(OSError, ValueError):
            with open(fp, "r", encoding="utf-8") as f:
                r = json.load(f)
            expires_at = r.get("expires_at")
            expired = expires_at is not None and now_val >= expires_at
            if r.get("status") != "pending" or expired:
                newly.add(name)
                continue
            if (not worker_id or r.get("worker_id") == worker_id) \
                    and (not station or r.get("launched_by") == station):
                out.append(r)
    if newly or (settled - present):
        _remember_settled(pdir, newly, present)
    return sorted(out, key=lambda r: r.get("created_at", 0))


def _read_target(detail: Any, locations: Optional[List[str]] = None) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    """Parse target file path and optional line range (start, end) from tool inputs.

    Returns (path, start, end) where start/end None means a whole-file read.
    """
    raw: Any = detail
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                raw = parsed
        except ValueError:
            pass

    path: Optional[str] = None
    start: Optional[int] = None
    end: Optional[int] = None

    if isinstance(raw, dict):
        path_keys = {"path", "filepath", "targetfile", "filename", "file"}
        for key, value in raw.items():
            normalized = re.sub(r"[\s_-]+", "", str(key).lower())
            if normalized in path_keys and isinstance(value, str) and value:
                path = value
                break

        offset_val: Optional[int] = None
        limit_val: Optional[int] = None

        for key, value in raw.items():
            normalized = re.sub(r"[\s_-]+", "", str(key).lower())
            if normalized == "startline" and value is not None and value != "":
                try:
                    start = int(value)
                except (TypeError, ValueError):
                    pass
            elif normalized == "endline" and value is not None and value != "":
                try:
                    end = int(value)
                except (TypeError, ValueError):
                    pass
            elif normalized in ("linerange", "lines", "range") and value is not None and value != "":
                if isinstance(value, (list, tuple)) and len(value) >= 2:
                    try:
                        start = int(value[0])
                        end = int(value[1])
                    except (TypeError, ValueError):
                        pass
                elif isinstance(value, str) and value.strip():
                    m = re.match(r"^\s*(\d+)\s*[-:]\s*(\d+)\s*$", value.strip())
                    if m:
                        start = int(m.group(1))
                        end = int(m.group(2))
            elif normalized == "offset" and value is not None and value != "":
                try:
                    offset_val = int(value)
                except (TypeError, ValueError):
                    pass
            elif normalized == "limit" and value is not None and value != "":
                try:
                    limit_val = int(value)
                except (TypeError, ValueError):
                    pass

        if start is None and end is None:
            if offset_val is not None:
                start = offset_val
                if limit_val is not None:
                    end = start + limit_val - 1
            elif limit_val is not None:
                start = 1
                end = limit_val
        elif start is not None and end is None and limit_val is not None:
            end = start + limit_val - 1
        elif start is None and end is not None:
            start = 1
    elif isinstance(raw, str):
        path = raw.strip()

    if not path and locations:
        path = next((p for p in locations if p), None)

    return (path, start, end)


def _large_file_read_denial(meta: Dict[str, Any], tool: str, detail: Any, kind: str = "",
                            locations: Optional[List[str]] = None) -> Optional[str]:
    """Block identifiable whole-file reads of large files inside a worker's workspace."""
    if str(meta.get("provider") or "").lower() not in ("antigravity", "opencode", "local"):
        return None
    config = _s._load_json("config.json")
    if str(config.get("large_file_reads") or "").lower() == "allow":
        return None
    tool_name = re.sub(r"[\s_-]+", "", str(tool or "").lower())
    kind_name = str(kind or "").lower()
    if tool_name not in ("read", "readfile", "readtextfile") and kind_name != "read":
        return None

    path, start, _end = _read_target(detail, locations)
    ranged = start is not None
    if ranged:
        return None
    if not path:
        return None

    workspace = str(meta.get("worktree") or meta.get("project_dir") or "")
    if not workspace:
        return None
    root = os.path.realpath(os.path.expanduser(workspace))
    resolved = os.path.realpath(os.path.expanduser(path if os.path.isabs(path) else os.path.join(root, path)))
    try:
        if os.path.commonpath((root, resolved)) != root or not os.path.isfile(resolved):
            return None
    except (OSError, ValueError):
        return None

    threshold = config.get("large_file_read_lines", 1500)
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 1:
        threshold = 1500
    try:
        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            line_count = sum(1 for _ in f)
    except OSError:
        return None
    if line_count <= threshold:
        return None
    return f"{path} has {line_count} lines. Grep for what you need, then read a line range."


_TERMINAL_WRITE_DENY = ("read-only worker: shell command may write files (missing files:write capability)")


def _terminal_command(detail: Any) -> Optional[str]:
    if isinstance(detail, dict):
        for key in ("command", "cmd", "input", "CommandLine", "commandLine", "command_line"):
            val = detail.get(key)
            if isinstance(val, str) and val.strip():
                return val
        for key in ("file_path", "path"):
            val = detail.get(key)
            if isinstance(val, str) and val.strip():
                return None
        raw = detail.get("raw") or detail.get("detail")
        if isinstance(raw, str) and raw.strip():
            return raw
        return json.dumps(detail, ensure_ascii=False)
    if isinstance(detail, str):
        return detail
    if detail is None:
        return None
    return str(detail)


def _command_writes(command: str) -> bool:
    cmd = command or ""
    stripped = re.sub(r"'(?:\\.|[^'])*'|\"(?:\\.|[^\"])*\"", "''", cmd)
    # Redirects > >> except to /dev/null (handles 2>/dev/null, &>/dev/null, 1>>/dev/null).
    if re.search(r"(?<!<)(?:&|\d*)(?:>>|>(?!>))\s*(?!&?\d+\b)(?!/dev/null\b)\S", stripped):
        return True
    if re.search(r"\btee\b", stripped) and not re.search(r"\btee\b[^;&|]*\s+/dev/null\b", stripped):
        return True
    if re.search(r"\bsed\b[^;&|]*\s-(?=[a-zA-Z]*i)[a-zA-Z]*i", stripped):
        return True
    if re.search(r"\bperl\b[^;&|]*\s-(?=[a-zA-Z]*i)[a-zA-Z]*i", stripped):
        return True
    if re.search(r"\b(?:mv|cp|rm|touch|mkdir)\b", stripped):
        return True
    if re.search(r"\bgit\b[^;&|]*\b(?:apply|checkout|reset|commit|stash)\b", stripped):
        return True
    # Check original (not stripped): inline code strings contain open/write tokens.
    if re.search(r"\b(?:python[23]?|python|node)\b[^;&|]*\s-(?:c|e)\b[^;&|]*\b(?:open\s*\(|write)", cmd):
        return True
    return False


def _readonly_terminal_denial(meta: Dict[str, Any], tool: str, detail: Any, kind: str = "",
                              locations: Optional[List[str]] = None) -> Optional[str]:
    """Deny shell commands that write when a worker lacks files:write."""
    caps = meta.get("capabilities") or []
    if not isinstance(caps, (list, tuple, set)):
        caps = []
    if "files:write" in caps or meta.get("mode") == "god":
        return None
    tool_name = re.sub(r"[\s_-]+", "", str(tool or "").lower())
    kind_name = str(kind or "").lower()
    terminal_tools = {
        "bash", "shell", "terminal", "runterminal", "exec", "execute",
        "command", "runcommand", "execcommand", "shellcommand",
        "run_in_terminal", "runinterminal",
    }
    if tool_name not in terminal_tools and kind_name not in ("terminal", "bash", "shell", "command"):
        return None
    command = _terminal_command(detail)
    if command is None:
        return None
    if _command_writes(command):
        return f"{_TERMINAL_WRITE_DENY}: {_s.one_line(command, 180)}"
    return None


# Tools that carry a shell command (OpenCode "Bash", Claude "Bash", terminal MCP, ...).
_TERMINAL_TOOLS = {
    "bash", "shell", "terminal", "runterminal", "exec", "execute",
    "command", "runcommand", "execcommand", "shellcommand",
    "run_in_terminal", "runinterminal",
}


def _is_terminal_tool(tool: str) -> bool:
    return re.sub(r"[\s_-]+", "", str(tool or "").lower()) in _TERMINAL_TOOLS


def _auto_approve_terminal_denial(tool: str, detail: Any) -> Optional[str]:
    """Refuse a shell command outright for an auto-approve worker when it is destructive
    or touches a protected path. Read-only / in-worktree commands return None and just run.
    The point is never to turn such a command into a question for the principal: an
    auto-approve worker must never prompt, so unsafe work is declined with a clear reason."""
    if not _is_terminal_tool(tool):
        return None
    command = _terminal_command(detail)
    if command is None:
        return None
    try:
        kind, reason = terminals.classify_command(
            command, _s.AGY_SAFE_COMMANDS,
            _s.get_protected_commands(), _s.get_protected_exceptions())
    except Exception:
        kind, reason = "protected", "could not read the command clearly"
    if kind == "protected":
        return f"auto-approve worker: command refused ({reason}): {_s.one_line(command, 180)}"
    return None


_PACKET_READS: Dict[str, set] = {}


def _first_packet_read(meta: Dict[str, Any], resolved: str, s: int, e: int) -> bool:
    """Agents refuse to edit a file they have not read, so each packet range may be read once per worker."""
    seen = _PACKET_READS.setdefault(str(meta.get("id") or ""), set())
    if (resolved, s, e) in seen:
        return False
    seen.add((resolved, s, e))
    return True


def _packet_reread_denial(meta: Dict[str, Any], tool: str, detail: Any, kind: str = "",
                          locations: Optional[List[str]] = None) -> Optional[str]:
    """Block re-reading code already provided in the worker's brief code packet."""
    config = _s._load_json("config.json")
    if str(config.get("packet_rereads") or "").lower() == "allow":
        return None

    tool_name = re.sub(r"[\s_-]+", "", str(tool or "").lower())
    kind_name = str(kind or "").lower()
    if tool_name not in ("read", "readfile", "readtextfile") and kind_name != "read":
        return None

    path, start, end = _read_target(detail, locations)
    if not path:
        return None

    workspace = str(meta.get("worktree") or meta.get("project_dir") or "")
    if not workspace:
        return None
    root = os.path.realpath(os.path.expanduser(workspace))
    resolved = os.path.realpath(os.path.expanduser(path if os.path.isabs(path) else os.path.join(root, path)))
    try:
        rel = os.path.relpath(resolved, root)
    except (OSError, ValueError):
        rel = path

    code_ranges = meta.get("code_ranges")
    if not isinstance(code_ranges, dict):
        return None
    ranges = code_ranges.get(resolved)
    if not ranges:
        for k, v in code_ranges.items():
            if os.path.realpath(k) == resolved:
                ranges = v
                break
    if not ranges:
        return None

    if start is None and end is None:
        s, e = ranges[0][0], ranges[0][1]
        if _first_packet_read(meta, resolved, s, e):
            return None
        return f'Denied: lines {s}-{e} of {rel} are already in your brief under "=== CODE ===". Use that copy; do not re-read it.'

    req_start = start if start is not None else 1
    req_end = end if end is not None else req_start
    if req_start > req_end:
        req_start, req_end = req_end, req_start
    req_len = max(1, req_end - req_start + 1)

    for r in ranges:
        pkt_s, pkt_e = r[0], r[1]
        overlap = max(0, min(req_end, pkt_e) - max(req_start, pkt_s) + 1)
        if overlap >= 0.8 * req_len:
            s, e = pkt_s, pkt_e
            if _first_packet_read(meta, resolved, s, e):
                return None
            return f'Denied: lines {s}-{e} of {rel} are already in your brief under "=== CODE ===". Use that copy; do not re-read it.'

    return None


def _emit_permission_manifest(rec: Dict[str, Any], action: str, mode: str = "ask", who_id: str = "") -> None:
    try:
        thread_id = str(rec.get("thread_root") or rec.get("launched_by") or rec.get("worker_id") or "main")
        who = {"kind": "station", "id": str(who_id), "verified": True} if who_id else None
        block = {
            "type": "permission",
            "entity_id": str(rec.get("id") or ""),
            "action": str(action),
            "title": str(rec.get("title") or ""),
            "target_id": str(rec.get("worker_id") or rec.get("launched_by") or ""),
            "tool": str(rec.get("tool") or ""),
            "command": str(rec.get("detail") or "")[:300],
            "decision": rec.get("decision") or None,
            "who": who,
            "mode": str(mode or "ask"),
        }
        import manifest.envelope
        import manifest.store

        ev = manifest.envelope.make_envelope(
            thread=thread_id,
            provider="subway",
            block=block,
        )
        manifest.store.append_event(thread_id, ev, base_dir=getattr(_s, "SUBWAY_DIR", None))
    except Exception:
        pass


def request_permission(meta: Dict[str, Any], tool: str, detail: str, rules: Optional[List[str]] = None,
                       raw_input: Any = None, expires_at: Optional[float] = None,
                       extra: Optional[Dict[str, Any]] = None) -> str:
    """Queue a question for the user, and tell the window that launched this worker."""
    rid = f"perm_{uuid.uuid4().hex[:8]}"
    denial = (_readonly_terminal_denial(meta, tool, raw_input or detail)
              or _s._packet_reread_denial(meta, tool, raw_input or detail)
              or _s._large_file_read_denial(meta, tool, raw_input or detail))
    rec = {"id": rid, "worker_id": meta["id"], "role": meta.get("role"), "provider": meta.get("provider"),
           "tool": tool, "detail": detail, "rules": rules or [], "status": "pending",
           "launched_by": meta.get("launched_by"), "created_at": time.time(), "expires_at": expires_at,
           "thread_root": meta.get("thread_root") or "", "mode": meta.get("permission_mode") or "ask"}
    if extra: # deferred work keyed to this record: chat_turn, fastmail_offline
        rec.update(extra)
    _s._write_json_atomic(_s._perm_file(rid), rec)
    _s._thread_record(meta.get("thread_root") or _s._thread_root_for_caller(meta["id"]), "permission_asked", meta["id"],
                   data={"request_id": rid, "tool": tool, "detail": "[redacted]"})
    if denial:
        _s._answer_permission(rid, "deny", "Subway large-file read guard", denial_reason=denial)
        return rid
    # Roadmap 4a: publish/delete must ask in EVERY mode. Auto-approval is about convenience
    # for ordinary work; it must never approve a publish or a delete, because those actions
    # outside git cannot be undone by a patch.
    publish_delete = _s.classify_mcp_tool(tool) == "publish_delete"

    if meta.get("skip_permissions") and not publish_delete:
        _s._answer_permission(rid, "allow", "your auto-approve setting")
        return rid

    wid = str(meta.get("id") or "")
    parent_id = str(meta.get("parent_id") or "")
    from core import settings_layers  # chat > project > device, the same resolver every reader uses
    layered = settings_layers.effective("permission_mode", wid, str(meta.get("project_dir") or ""))
    launched = meta.get("permission_mode")
    # A mode chosen at launch beats the device default; a chat or project override still wins.
    if launched and layered["source"] in ("device", "default"):
        eff_mode = launched
    else:
        eff_mode = layered["value"] or launched or "ask"

    # A parent only constrains a genuine sub-worker (its parent is a worker). A worker the
    # principal launched keeps the mode it was launched with, even if the principal chat is
    # in `ask` mode; otherwise an auto_approve builder would silently be downgraded.
    if parent_id and _s.WORKER_ID_RE.match(parent_id):
        parent_mode = get_permission_mode(parent_id)
        if _s._PERMISSION_RANK.get(eff_mode, 0) > _s._PERMISSION_RANK.get(parent_mode, 0):
            eff_mode = parent_mode

    rec["mode"] = eff_mode
    _s._write_json_atomic(_s._perm_file(rid), rec)
    _emit_permission_manifest(rec, "request", mode=eff_mode)

    # run_terminal keeps the user's separate terminal mode (Settings), which may still say ask.
    if tool != "run_terminal" and eff_mode == "auto_approve" and not publish_delete:
        # An auto-approve worker never waits on the user, for ANY tool including shell
        # commands. For a shell command, destructive ones and ones touching protected
        # paths are refused outright with a clear reason instead of being asked about;
        # read-only and in-worktree commands simply run.
        refusal = _auto_approve_terminal_denial(tool, raw_input or detail)
        if refusal:
            _s._answer_permission(rid, "deny", "auto-approve safety guard", denial_reason=refusal)
            return rid
        _s._answer_permission(rid, "allow", "your auto-approve setting")
        return rid
    launcher = str(meta.get("launched_by") or "")
    if re.match(r"^[0-9a-f]{8}-", launcher) or launcher.startswith("ses_"):
        with contextlib.suppress(OSError):
            with _s._state_lock("inbox"):
                with open(os.path.join(_s.SUBWAY_DIR, "inbox", f"{launcher}.jsonl"), "a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                                        "from": meta["id"], "shared_chat": None,
                                        "text": f"Permission needed ({rid}): {tool}"}) + "\n")
    _s._broadcast_track_internal(f"[PERMISSION REQUEST] `{meta['id']}` ({meta.get('role')}) asks to use {tool}",
                              track=meta.get("track", "main"), station_id=meta["id"])
    _s.notify_if_still_waiting(f"permission_request|{meta['id']}|{rid}", f"Permission needed ({meta['id']}): {tool}",
                            lambda: rid in {r["id"] for r in _s._pending_permissions()}, route="workers")
    return rid


def _resume_chat_turn(source: str, chat_id: str, text: str, project_dir: str = "") -> None:
    """Start a held headless turn now that the user allowed it. Runs off the answer path."""
    try:
        from providers import lines as _provider_lines
        _provider_lines._continue_headless(source, chat_id, text, project_dir=project_dir, approved=True)
    except Exception as e:
        _s.log(f"held turn resume failed for {source}/{chat_id}: {e}")


def _settle_chat_turn(rec: Dict[str, Any], decision: str) -> None:
    """Allow drains the queued text and starts the held turn; deny drops it.

    The text waited in chat.queue, so the chat's own FIFO is the store and the
    permission record only names it: no message body is copied into the record.
    """
    try:
        from chat import queue as _chat_queue
        source = str(rec.get("source") or "")
        chat_id = str(rec.get("chat_id") or "")
        if not source or not chat_id:
            return
        if decision not in ("allow", "allow_always"):
            _chat_queue.drop(source, chat_id)
            return
        texts = _chat_queue.take_all(source, chat_id)
        if not texts:
            return
        text = "\n\n---\n\n".join(texts)
        project_dir = str(rec.get("project_dir") or "")
        threading.Thread(target=_resume_chat_turn, args=(source, chat_id, text, project_dir),
                         daemon=True).start()
    except Exception as e:
        _s.log(f"chat turn approval handling failed for {rec.get('id')}: {e}")


def _release_thread_wake(thread_wid: str) -> None:
    '''Start the parked wake now that the user allowed it. Runs off the answer path.'''
    try:
        from worker_supervision import thread_wake as _thread_wake
        _thread_wake.flush_if_pending(thread_wid, approved=True)
    except Exception as e:
        _s.log(f'held thread wake release failed for {thread_wid}: {e}')


def _settle_thread_wake(rec: Dict[str, Any], decision: str) -> None:
    '''Allow drains the parked results into the thread; deny forgets them.

    The texts wait in thread_wake_pending, so the permission record only names
    the thread: no result bodies are copied into ~/.subway/permissions.
    '''
    try:
        from worker_supervision import thread_wake as _thread_wake
        thread_wid = str(rec.get('thread_wid') or '')
        if not thread_wid:
            return
        if decision not in ('allow', 'allow_always'):
            _thread_wake.drop(thread_wid)
            return
        threading.Thread(target=_release_thread_wake, args=(thread_wid,), daemon=True).start()
    except Exception as e:
        _s.log(f'thread wake approval handling failed for {rec.get("id")}: {e}')


def _answer_permission(rid: str, decision: str, answered_by: str, denial_reason: str = "", *,
                       now: Optional[float] = None) -> str:
    if decision not in ("allow", "allow_always", "deny"):
        return "Error: decision must be 'allow', 'allow_always', or 'deny'."
    now_val = time.time() if now is None else now
    with _s._state_lock("permissions"):
        try:
            with open(_s._perm_file(rid), "r", encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            return f"Error: permission request `{rid}` not found."
        if rec.get("status") != "pending":
            return "already answered"
        expires_at = rec.get("expires_at")
        if expires_at is not None and now_val >= expires_at:
            rec.update({"status": "expired", "expired_at": now_val})
            _s._write_json_atomic(_s._perm_file(rid), rec)
            return "expired"
        rec.update({"status": "answered", "decision": decision, "answered_by": answered_by, "answered_at": time.time()})
        if denial_reason:
            rec["denial_reason"] = denial_reason
        _s._write_json_atomic(_s._perm_file(rid), rec)
    _emit_permission_manifest(rec, "answer", mode=rec.get("mode", "ask"), who_id=answered_by)
    _perm_node = str(rec.get("worker_id") or rec.get("launched_by") or "")
    _s._thread_record(_s._thread_root_for_caller(_perm_node), "permission_answered", _perm_node, data={
        "request_id": rid, "decision": decision, "answered_by": answered_by})
    _s._broadcast_track_internal(f"[PERMISSION {decision.upper()}] `{rec['worker_id']}`: {rec['tool']} "
                              f"(by {answered_by})", track="main", station_id="guard")
    if rec.get("kind") == "fastmail_offline":
        try:
            from mail import offline as fastmail_offline
            from mail import fastmail as fastmail
            msg_id = rec.get("message_id") or rec.get("worker_id")
            msg = fastmail.load_message(msg_id) if msg_id else None
            if decision in ("allow", "allow_always"):
                if msg:
                    fastmail_offline._spawn(msg)
            else:
                if msg:
                    fastmail.set_state(msg["id"], "queued", "resume declined")
        except Exception as e:
            _s.log(f"fastmail_offline approval handling failed for {rid}: {e}")
    if rec.get("kind") == "chat_turn":
        _settle_chat_turn(rec, decision)
    elif rec.get("kind") == "thread_wake":
        _settle_thread_wake(rec, decision)
    return f"[{decision.upper()}] `{rid}`: {rec['tool']}"


def permission_text(requests: List[Dict[str, Any]]) -> str:
    lines = [f"[PERMISSION NEEDED] {len(requests)} request(s) from your workers. Show each to your user and ask them. "
             f"Then call answer_permission(request_id, decision) with allow, allow_always, or deny. Don't decide for them."]
    for r in requests:
        if r.get("kind") == "fastmail_offline":
            lines.append(f"- `{r['id']}` [fastmail_offline] peer `{r.get('peer') or r.get('provider')}` "
                         f"wants to resume offline chat to answer fast mail `{r.get('message_id') or r.get('worker_id')}`: "
                         f"{r.get('preview') or r.get('detail')} (budget: {r.get('budget_tokens', '?')} tokens)")
        elif r.get("kind") == "chat_turn":
            lines.append(f"- `{r['id']}` [{r.get('source')}] turn held in ask mode: {r.get('detail')}")
        elif r.get("kind") == "thread_wake":
            lines.append(f"- `{r['id']}` [{r.get('provider')}] thread `{r.get('thread_wid')}` wake held in ask mode: {r.get('detail')}")
        else:
            lines.append(f"- `{r['id']}` worker `{r['worker_id']}` ({r.get('role')}, {str(r.get('provider')).upper()}) "
                         f"wants {r['tool']}: {r['detail']}")
    return "\n".join(lines)


def wait_for_activity(timeout: float = 25.0) -> None:
    """Block until a worker or permission file changes. The OS wakes this, so nothing is polled on macOS and BSD."""
    paths = [_s._perm_dir(), _s.WORKERS_DIR]
    if not hasattr(select, "kqueue"):
        before = [os.stat(p).st_mtime_ns for p in paths]
        deadline = time.time() + timeout
        while time.time() < deadline and [os.stat(p).st_mtime_ns for p in paths] == before:
            time.sleep(0.05)
        return
    fds = [os.open(p, os.O_RDONLY) for p in paths]
    kq = select.kqueue()
    try:
        kq.control([select.kevent(fd, select.KQ_FILTER_VNODE, select.KQ_EV_ADD | select.KQ_EV_CLEAR, select.KQ_NOTE_WRITE)
                    for fd in fds], 2, timeout)
    finally:
        kq.close()
        for fd in fds:
            os.close(fd)


def run_permit_server(worker_id: str) -> int:
    """MCP server handed to a Claude worker as --permission-prompt-tool. It asks the user and waits."""
    meta = _s._load_worker(worker_id) or {"id": worker_id}
    always: Set[str] = set()
    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        rid, method = req.get("id"), req.get("method")
        if rid is None:
            continue
        if method == "initialize":
            result: Dict[str, Any] = {"protocolVersion": (req.get("params") or {}).get("protocolVersion") or "2025-06-18",
                                      "capabilities": {"tools": {}},
                                      "serverInfo": {"name": "subway_permit", "version": _s.VERSION}}
        elif method == "tools/list":
            result = {"tools": [{"name": "request", "description": "Ask the user to allow a tool call.",
                                 "inputSchema": {"type": "object", "properties": {
                                     "tool_name": {"type": "string"}, "input": {"type": "object"}}}}]}
        elif method == "tools/call":
            args = (req.get("params") or {}).get("arguments") or {}
            tool, tool_input = str(args.get("tool_name")), args.get("input") or {}
            if tool in always:
                decision = "allow"
            else:
                detail = tool_input.get("command") or tool_input.get("file_path") or json.dumps(tool_input)[:300]
                decision = _s.await_permission(_s.request_permission(meta, tool, str(detail)))
                if decision == "allow_always":
                    always.add(tool)
            answer = ({"behavior": "allow", "updatedInput": tool_input} if decision != "deny"
                      else {"behavior": "deny", "message": "The user denied this."})
            result = {"content": [{"type": "text", "text": json.dumps(answer)}]}
        else:
            result = {}
        _s.send({"jsonrpc": "2.0", "id": rid, "result": result})
    return 0


def _handle_elicitation_reply(msg: Dict[str, Any]) -> None:
    rid = str(msg.get("id"))[len("elicit-"):]
    _s._closed.add(rid)
    result = msg.get("result") or {}
    decision = (result.get("content") or {}).get("decision")
    if result.get("action") == "accept" and decision in ("allow", "allow_always", "deny"):
        _s._answer_permission(rid, str(decision), "chat")


def run_hook_guard() -> int:
    """Claude Code hook entry. Fails open: a Subway bug must never block someone's editing."""
    try:
        decision = _s.hook_guard(json.load(sys.stdin))
    except Exception as e:
        _s.log("hook guard error:", e)
        return 0
    if decision:
        print(json.dumps(decision))
    return 0
