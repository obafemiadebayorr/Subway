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
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple, Union

import terminals
from terminals import native as native_terminals
import threads

try:
    import fcntl
except ImportError:  # Windows: state stays atomic per write, but not serialized across processes.
    fcntl = None  # type: ignore[assignment]

from core.store import ttl_cached
import server as _s

# Set by the HUD relay endpoint to the calling chat's process facts ({"ppid": int, "env": {..}}),
# because the HUD is not that chat's child. Unset = this process is the caller (normal stdio).
CALLER: "contextvars.ContextVar[Optional[Dict[str, Any]]]" = contextvars.ContextVar("subway_caller", default=None)
_caller_self_cache: Dict[tuple, tuple] = {}


def _env(key: str) -> Optional[str]:
    c = CALLER.get()
    if c is not None:
        v = (c.get("env") or {}).get(key)
        return str(v) if v is not None else None
    return os.environ.get(key)


def _ppid() -> int:
    c = CALLER.get()
    if c is not None:
        try:
            return int(c.get("ppid") or 0)
        except (TypeError, ValueError):
            return 0
    return os.getppid()

# Single source of truth for chat providers Subway can detect.
DETECTED_CHAT_SOURCES: Tuple[str, ...] = (
    "claude",
    "antigravity",
    "opencode",
    "copilot",
    "pi",
    "cursor",
    "grok",
    "vibe",
    "kimi",
    "qwen",
    "kiro",
    "codex",
    "devin",
    "freemilk",
    "siri",
)


def _list_claude_chats(include_subagents: bool = False) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    opens = _s.claude_open_sessions()
    for p in _s.claude_files(include_subagents):
        try:
            out.append(_s.claude_meta(p, opens))
        except Exception as e:
            _s.log("claude meta failed", p, e)
    return out


_CHAT_LISTERS: Dict[str, Callable[[bool], List[Dict[str, Any]]]] = {
    "claude": _list_claude_chats,
    "antigravity": lambda include_subagents=False: _s.agy_list(include_subagents),
    "opencode": lambda include_subagents=False: _s.opencode_list(include_subagents),
    "copilot": lambda include_subagents=False: _s.copilot_list(include_subagents),
    "pi": lambda include_subagents=False: getattr(_s, "pi_list", lambda _inc=False: [])(include_subagents),
    "cursor": lambda include_subagents=False: getattr(_s, "cursor_list", lambda _inc=False: [])(include_subagents),
    "grok": lambda include_subagents=False: getattr(_s, "grok_list", lambda _inc=False: __import__("chat_readers.grok", fromlist=["grok_list"]).grok_list(_inc))(include_subagents),
    "vibe": lambda include_subagents=False: getattr(_s, "vibe_list", lambda _inc=False: __import__("chat_readers.vibe", fromlist=["vibe_list"]).vibe_list(_inc))(include_subagents),
    "kimi": lambda include_subagents=False: getattr(_s, "kimi_list", lambda _inc=False: __import__("chat_readers.kimi", fromlist=["kimi_list"]).kimi_list(_inc))(include_subagents),
    "qwen": lambda include_subagents=False: getattr(_s, "qwen_list", lambda _inc=False: __import__("chat_readers.qwen", fromlist=["qwen_list"]).qwen_list(_inc))(include_subagents),
    "freemilk": lambda include_subagents=False: __import__("chat_readers.freemilk", fromlist=["freemilk_list"]).freemilk_list(include_subagents),
    "kiro": lambda include_subagents=False: getattr(_s, "kiro_list", lambda _inc=False: __import__("chat_readers.kiro", fromlist=["kiro_list"]).kiro_list(_inc))(include_subagents),
    "codex": lambda include_subagents=False: getattr(_s, "codex_list", lambda _inc=False: [])(include_subagents),
    "devin": lambda include_subagents=False: getattr(_s, "devin_list", lambda _inc=False: [])(include_subagents),
    # server does not re-export the Siri lister; call the reader module itself
    "siri": lambda include_subagents=False: __import__("chat_readers.siri", fromlist=["list_siri_chats"]).list_siri_chats(include_subagents),
}


DEFAULT_LAUNCH_TITLES = ("subway event", "subway standing rules")
DEFAULT_LAUNCH_PREFIXES = ("[subway event]", "act as the implementation sub-agent", "act as the research sub-agent",
                           "act as the review sub-agent", "subway standing rules",
                           # model availability pings
                           "reply with the single word", "reply with exactly: pong")


def launched_marker(chat, titles=None, prefixes=None):
    """True for sessions Subway launched (wake runs, worker briefs), judged by title."""
    if titles is None or prefixes is None:
        cfg = _s._load_json("config.json") or {}
        if titles is None:
            titles = tuple(t.lower() for t in (cfg.get("launched_titles") or DEFAULT_LAUNCH_TITLES))
        if prefixes is None:
            prefixes = tuple(p.lower() for p in (cfg.get("launched_prefixes") or DEFAULT_LAUNCH_PREFIXES))
    title = str(chat.get("title") or "").strip().lower()
    return bool(title) and (title in titles or title.startswith(prefixes))


def all_chats(source: str = "all", include_subagents: bool = False) -> List[Dict[str, Any]]:
    chats: List[Dict[str, Any]] = []
    for src in DETECTED_CHAT_SOURCES:
        if source in ("all", src):
            lister = _CHAT_LISTERS.get(src)
            if lister:
                chats.extend(lister(include_subagents))
    # cursor_list also surfaces grok sessions, so dedupe by (source, id).
    _seen_chats: Set[Tuple[str, str]] = set()
    _deduped: List[Dict[str, Any]] = []
    for _c in chats:
        _key = (str(_c.get("source") or ""), str(_c.get("id") or ""))
        if _key in _seen_chats:
            continue
        _seen_chats.add(_key)
        _deduped.append(_c)
    chats = _deduped
    if not include_subagents:
        from chat_readers.antigravity import _thread_conversations  # Spun threads are chats, not hidden worker runs.
        worker_sessions = set(_s._worker_chat_session_ids()) - _thread_conversations()
        cfg = _s._load_json("config.json") or {}
        titles = tuple(t.lower() for t in (cfg.get("launched_titles") or DEFAULT_LAUNCH_TITLES))
        prefixes = tuple(p.lower() for p in (cfg.get("launched_prefixes") or DEFAULT_LAUNCH_PREFIXES))
        chats = [chat for chat in chats
                 if not _s._chat_is_in_worker_worktree(chat)
                 and str(chat.get("id") or "") not in worker_sessions
                 and not launched_marker(chat, titles, prefixes)]
    excl = threads.load_exclusions(_s.SUBWAY_DIR)
    if excl.get("apps") or excl.get("projects"):
        chats = [c for c in chats if not threads.is_chat_excluded(c, excl)]
    return chats


def _project_names(project: Any) -> List[str]:
    """Folder names for a chat's project. Claude stores a full cwd, and Antigravity can list several."""
    names = []
    for part in str(project or "").split(","):
        base = os.path.basename(part.strip().rstrip("/")).lower()
        if base and base != "unknown":
            names.append(base)
    return names


def _newest(chats: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return max(chats, key=lambda c: _s.sort_key_ts(c.get("updated"))) if chats else None


def resolve(ident: str, source: str = "all", project: str = "", strict: bool = False) -> Dict[str, Any]:
    """Resolve a chat reference. strict=True refuses fuzzy title matches, for actions
    such as send_note where the wrong recipient is worse than an error."""
    ident = (ident or "").strip()
    aliases = _s.load_aliases()
    clean_alias = ident.lower().lstrip("@")

    # 1. Explicit pinned aliases (highest precedence, never drifts)
    if clean_alias in aliases:
        target = aliases[clean_alias]
        for c in _s.all_chats(source, include_subagents=True):
            if c["id"].lower() == target.lower():
                return c
        ident = target
        clean_alias = ident.lower().lstrip("@")

    # 1b. Spawned thread IDs -> native conversation ID
    try:
        from threads import spawn as spawn_thread
        reg = spawn_thread.registry() or {}
        if clean_alias.startswith("thread_") or clean_alias in reg or ident in reg:
            ent = reg.get(ident) or reg.get(clean_alias)
            if ent is None:
                for k, v in reg.items():
                    if str(k).lower() == clean_alias:
                        ent = v
                        break
            conv = ""
            if isinstance(ent, dict):
                conv = str(ent.get("conversation") or "").strip()
                if not conv:
                    wids = list(reversed(list(ent.get("runs") or [])))
                    if ent.get("worker_id"):
                        wids.append(ent.get("worker_id"))
                    for wid in wids:
                        ws = str(wid or "").strip()
                        if not ws:
                            continue
                        meta = _s._load_worker(ws) or {}
                        conv = str(meta.get("conversation") or "").strip()
                        if conv:
                            break
            elif ent:
                meta = _s._load_worker(str(ent).strip()) or {}
                conv = str(meta.get("conversation") or "").strip()
            if conv:
                ident = conv
                clean_alias = conv.lower()
    except Exception:
        pass

    chats = _s.all_chats(source, include_subagents=True)
    if project:
        chats = [c for c in chats if project.lower() in (c.get("project") or "").lower()]
    if not chats:
        raise ValueError(f"no chats found across active agents (source={source}, project={project})")

    # 2. Floating Latest. Never the caller itself or a subagent: "the latest other window" is what's meant.
    me = _s.detect_self()
    my_id = (me or {}).get("id")
    boardable = [c for c in chats if not c.get("subagent") and c["id"] != my_id]
    if clean_alias in ("", "latest", "last", "newest"):
        hit = _s._newest(boardable)
        if hit:
            return hit
    latest_for = {"agy-latest": "antigravity", "gemini-latest": "antigravity", "agy": "antigravity",
                  "gemini": "antigravity", "claude-latest": "claude", "claude": "claude",
                  "opencode-latest": "opencode", "opencode": "opencode",
                  "copilot-latest": "copilot", "copilot": "copilot",
                  "deep-latest": "pi", "deep": "pi", "deepai-latest": "pi", "deepai": "pi",
                  "pi-latest": "pi", "pi": "pi",
                  "cursor-latest": "cursor", "cursor": "cursor",
                  "grok-latest": "grok", "grok": "grok",
                  "vibe-latest": "vibe", "vibe": "vibe",
                  "kimi-latest": "kimi", "kimi": "kimi",
                  "qwen-latest": "qwen", "qwen": "qwen",
                  "kiro-latest": "kiro", "kiro": "kiro",
                  "codex-latest": "codex", "codex": "codex",
                  "devin-latest": "devin", "devin": "devin",
                  "freemilk-latest": "freemilk", "freemilk": "freemilk"}
    if clean_alias in latest_for:
        _target_src = latest_for[clean_alias]
        # @cursor also finds Grok Build chats (Cursor's successor, surfaced by cursor_list).
        _pool_srcs = ("cursor", "grok") if _target_src == "cursor" else (_target_src,)
        hit = _s._newest([c for c in boardable if c.get("source") in _pool_srcs])
        if hit:
            return hit

    # 3. Dynamic Workspace Heads & Topic Slugs (<agent>-<target>)
    m = re.match(r"^(agy|gemini|claude|opencode|copilot|deep|deepai|pi|cursor|grok|vibe|kimi|qwen|kiro|devin|codex|freemilk)-([a-z0-9_.-]+)$", clean_alias)
    if m:
        agent_prefix, rest = m.group(1), m.group(2)
        src = {"agy": "antigravity", "gemini": "antigravity",
               "deep": "pi", "deepai": "pi"}.get(agent_prefix, agent_prefix)
        _pool_srcs = ("cursor", "grok") if src == "cursor" else (src,)
        agent_chats = [c for c in boardable if c.get("source") in _pool_srcs]

        # 3a. Workspace head: exact folder name first, then a partial folder name.
        exact = [c for c in agent_chats if rest in _s._project_names(c.get("project"))]
        hit = _s._newest(exact)
        if hit:
            return hit
        hit = _s._newest([c for c in agent_chats if any(rest in p for p in _s._project_names(c.get("project")))])
        if hit:
            return hit

        # 3b. Topic slug search within this agent (e.g. @agy-subway-stations, @agy-gitignore)
        if not strict:
            tokens = [t for t in re.split(r"[\s_-]+", rest) if len(t) >= 2]
            scored = []
            for c in agent_chats:
                title_low = (c.get("title") or "").lower()
                score = sum(1 for t in tokens if t in title_low)
                if score > 0:
                    scored.append((score, _s.sort_key_ts(c.get("updated")), c))
            if scored:
                scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
                return scored[0][2]

    # 4. Fallback: ID prefix, tab_name, or title match
    low = clean_alias
    clean_low = low.replace("agent-", "")
    hits = [c for c in chats if c["id"].lower().startswith(low) or c["id"].lower().replace("agent-", "").startswith(clean_low)]
    if not hits:
        hits = [c for c in chats if (c.get("tab_name") or "").lower() == low]
    if not hits and not strict:
        hits = [c for c in chats if low in (c.get("title") or "").lower()]
    if not hits and not strict:
        # Cross-agent topic slug match
        tokens = [t for t in re.split(r"[\s_-]+", low) if len(t) >= 2]
        scored = []
        for c in chats:
            title_low = (c.get("title") or "").lower()
            score = sum(1 for t in tokens if t in title_low)
            if score > 0:
                scored.append((score, _s.sort_key_ts(c.get("updated")), c))
        if scored:
            scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
            hits = [scored[0][2]]
    if not hits:
        raise ValueError(f"no chat matches '{ident}'. Use list_chats or search_chat.")
    if len(hits) > 1:
        hits.sort(key=lambda c: _s.sort_key_ts(c.get("updated")), reverse=True)
        exact_id = [c for c in hits if c["id"].lower() == low]
        if exact_id:
            return exact_id[0]
        listing = "\n".join(f"- {c['source']} {c['id'][:8]} {c.get('title')}" for c in hits[:10])
        raise ValueError(f"'{ident}' is ambiguous; specify more characters:\n{listing}")
    return hits[0]


def _is_claude_app(path: str) -> bool:
    """The Claude desktop app's main process (its chat hosts MCP servers itself), not the claude CLI."""
    p = (path or "").replace("\\", "/")
    return p.endswith("/Claude.app/Contents/MacOS/Claude") or "/anthropicclaude/" in p.lower()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _claude_app_self(opens: Optional[Dict[int, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Who is calling through the Claude desktop app's shared MCP process.

    The app runs one MCP process for all its chats and says nothing about which chat calls.
    Its Code chats each run a claude CLI that writes ~/.claude/sessions/<pid>.json with
    entrypoint "claude-desktop" and a busy/idle status: the chat making a tool call is mid-turn
    (busy), so the busy one, then the most recently updated, is the caller. Plain app chats keep
    no local record, so with no live Code chat the app as a whole stays the identity.
    """
    best = None
    for pid, d in (opens or {}).items():
        if not isinstance(d, dict) or d.get("entrypoint") != "claude-desktop" or not d.get("sessionId"):
            continue
        if not _pid_alive(int(pid or 0)):
            continue
        rank = (1 if str(d.get("status") or "") == "busy" else 0, float(d.get("updatedAt") or 0))
        if best is None or rank > best[0]:
            best = (rank, d)
    if best:
        d = best[1]
        return {"source": "claude", "id": d.get("sessionId"), "tab_name": d.get("name"),
                "cwd": d.get("cwd") or "", "via_app": True}
    return {"source": "claude-app", "id": "claude-app", "tab_name": "Claude app", "synthetic": True,
            "via_app": True}


def _detect_self_uncached() -> Optional[Dict[str, Any]]:
    if CALLER.get() is not None:
        forced = _env("SUBWAY_STATION_ID")
        if forced:
            return {"source": "manual", "id": forced, "tab_name": None, "synthetic": True}
        worker_id = _env("SUBWAY_WORKER_ID")
        if worker_id:
            return {"source": "worker", "id": worker_id, "tab_name": None, "synthetic": True}
    else:
        worker_id = _s.live_worker_id()
        forced = os.environ.get("SUBWAY_STATION_ID")
        if forced and (_s.WORKER_ID_RE.match(forced) or forced == os.environ.get("SUBWAY_WORKER_ID")) and not worker_id:
            forced = None
        if forced:
            return {"source": "manual", "id": forced, "tab_name": None, "synthetic": True}
        if worker_id:
            return {"source": "worker", "id": worker_id, "tab_name": None, "synthetic": True}
    # DeepAI Code (pi): the app spawns this MCP server as a child of the `pi`
    # runtime and marks the environment. The station id is the newest session
    # transcript for this cwd, so it matches what list_chats/read_chat report.
    if _env("PI_CODING_AGENT") or _env("PI_CODING_AGENT_DIR"):
        pi_sid = _pi_session_from_ancestry()
        return {"source": "pi", "id": pi_sid or f"pi-{_ppid()}", "tab_name": None,
                "synthetic": not bool(pi_sid)}

    agy_conv = _env("ANTIGRAVITY_CONVERSATION_ID")
    if agy_conv:
        return {"source": "antigravity", "id": agy_conv, "tab_name": None}
    if _env("SUBWAY_NO_NOTIFY"):
        return None

    opens: Dict[int, Dict[str, Any]] = {}
    for p in glob.glob(os.path.join(_s.CLAUDE_DIR, "sessions", "*.json")):
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            opens[int(d.get("pid", 0))] = d
        except Exception:
            pass

    pid = _ppid()
    if sys.platform == "win32":
        try:
            cmd = 'powershell -NoProfile -Command "Get-CimInstance Win32_Process | Select ProcessId,ParentProcessId,CommandLine | ConvertTo-Json"'
            raw = subprocess.check_output(cmd, shell=True, text=True, timeout=5)
            data = json.loads(raw)
            if isinstance(data, dict):
                data = [data]
            win_procs = {int(p["ProcessId"]): (int(p.get("ParentProcessId") or 0), str(p.get("CommandLine") or "")) for p in data if p.get("ProcessId")}
        except Exception:
            return None
        for _ in range(10):
            if pid <= 0:
                return None
            if pid in opens:
                return {"source": "claude", "id": opens[pid].get("sessionId"), "tab_name": opens[pid].get("name")}
            entry = win_procs.get(pid)
            if not entry:
                return None
            ppid, cl = entry
            name = os.path.basename(cl.split()[0].replace('"', '')).lower() if cl.strip() else ""
            if name.startswith("opencode"):
                return {"source": "opencode", "id": f"opencode-{pid}", "tab_name": None, "synthetic": True}
            if name == "agy" or name.startswith("antigravity"):
                return {"source": "antigravity", "id": f"agy-{pid}", "tab_name": None, "synthetic": True}
            if _is_claude_app(cl.split('" ')[0].replace('"', '')):
                return _claude_app_self(opens)
            if name.startswith("copilot"):
                session_id = _s._copilot_current_session()
                return {"source": "copilot", "id": session_id or f"copilot-{pid}",
                        "tab_name": None, "synthetic": not bool(session_id)}
            pid = ppid
        return None

    for _ in range(10):
        if pid <= 1:
            return None
        if pid in opens:
            return {"source": "claude", "id": opens[pid].get("sessionId"), "tab_name": opens[pid].get("name")}
        try:
            out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)],
                                 capture_output=True, text=True, timeout=2).stdout.strip()
            ppid, _, comm = out.partition(" ")
            name = os.path.basename(comm.strip()).lower()
        except Exception:
            return None
        # One MCP process serves a whole hub or client, so the window it belongs to is the
        # identity available. Synthetic ids keep windows apart but have no chat or inbox.
        if name.startswith("opencode"):
            return {"source": "opencode", "id": f"opencode-{pid}", "tab_name": None, "synthetic": True}
        if name == "agy" or name.startswith("antigravity"):
            best_cid = ""
            with contextlib.suppress(Exception):
                from wake_driver import resolve_agy_conversation
                best_cid = resolve_agy_conversation(os.getcwd(), allow_busy=True)
            if best_cid:
                return {"source": "antigravity", "id": best_cid, "tab_name": None}
            return {"source": "antigravity", "id": f"agy-{pid}", "tab_name": None, "synthetic": True}
        if _is_claude_app(comm.strip()):
            return _claude_app_self(opens)
        if name.startswith("copilot"):
            session_id = _s._copilot_current_session()
            return {"source": "copilot", "id": session_id or f"copilot-{pid}",
                    "tab_name": None, "synthetic": not bool(session_id)}
        try:
            pid = int(ppid)
        except ValueError:
            return None
    return None


def _pi_session_freshest_live() -> str:
    """Caller session for IDE-hosted pi chats, where ancestry cannot reach them.

    A chat running inside an IDE spawns its extension host as a SIBLING of the
    MCP server, never an ancestor, so the pid-mapping walk above always misses it
    and the newest-transcript fallback attributes the call to whichever other
    chat spoke last (A12: worker launched_by misattribution). Instead, resolve
    the caller as the live session that is active right now.
    Candidates come only from the pi_sessions registry entries whose pid is still
    alive, so closed chats can never win by being the most recent writer.

    Ranking uses the per-session liveness marker ~/.subway/pi_live/<sid>, touched
    by the wake extension at turn start and before EVERY tool call — so the chat
    making an MCP call has the freshest marker at the moment the server resolves,
    and a sibling chat that is merely idle or thinking cannot steal attribution.
    Transcript mtime is the tie-breaker for chats whose marker is missing.
    """
    subway_dir = getattr(_s, "SUBWAY_DIR", os.path.join(os.path.expanduser("~"), ".subway"))
    mapping_dir = os.path.join(subway_dir, "pi_sessions")
    live_dir = os.path.join(subway_dir, "pi_live")
    live_sids: set = set()
    try:
        for name in os.listdir(mapping_dir):
            try:
                pid = int(name)
                os.kill(pid, 0)
                with open(os.path.join(mapping_dir, name), "r", encoding="utf-8", errors="replace") as f:
                    sid = f.read().strip()
                if sid:
                    live_sids.add(sid)
            except (ValueError, OSError):
                continue
    except OSError:
        return ""
    if not live_sids:
        return ""
    if len(live_sids) == 1:
        return next(iter(live_sids))
    marker_mtime = {}
    for sid in live_sids:
        try:
            marker_mtime[sid] = os.path.getmtime(os.path.join(live_dir, sid))
        except OSError:
            marker_mtime[sid] = -1.0
    if max(marker_mtime.values(), default=-1.0) >= 0:
        return max(live_sids, key=lambda s: (marker_mtime.get(s, -1.0), s))
    best_sid, best_mtime = "", -1.0
    for path in _s.pi_files() or []:
        base = os.path.basename(path)
        sid = base.rsplit("_", 1)[-1].split(".")[0] if "_" in base else base.split(".")[0]
        if sid not in live_sids:
            continue
        try:
            m = os.path.getmtime(path)
        except OSError:
            continue
        if m > best_mtime:
            best_mtime, best_sid = m, sid
    return best_sid


def _pi_session_from_ancestry() -> str:
    """This pi chat's session id, found via the process that spawned this server.

    The wake extension writes ~/.subway/pi_sessions/<pi-pid> = sessionId,
    and this MCP server is a child of that pi process. Walking the ancestor chain
    gives the RIGHT session; picking the newest transcript file does not, because
    several chats share a cwd and the newest file belongs to whichever chatted last.
    Falls back to the newest session file when no mapping is present yet.
    """
    subway_dir = getattr(_s, "SUBWAY_DIR", os.path.join(os.path.expanduser("~"), ".subway"))
    mapping_dir = os.path.join(subway_dir, "pi_sessions")
    pid = os.getpid()
    for _ in range(6):
        try:
            pid = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)],
                                     capture_output=True, text=True, timeout=2).stdout.strip() or 0)
        except (OSError, ValueError, subprocess.SubprocessError):
            break
        if pid <= 1:
            break
        try:
            path = os.path.join(mapping_dir, str(pid))
            if os.path.isfile(path):
                sid = open(path, "r", encoding="utf-8", errors="replace").read().strip()
                if sid:
                    return sid
        except OSError:
            continue
    try:
        freshest = _pi_session_freshest_live()
        if freshest:
            return freshest
    except Exception:
        pass
    try:
        files = _s.pi_files()
        if files:
            newest = max(files, key=os.path.getmtime)
            base = os.path.basename(newest)
            return base.rsplit("_", 1)[-1].split(".")[0] if "_" in base else base.split(".")[0]
    except Exception:
        pass
    return f"pi-{_ppid()}"


def detect_self() -> Optional[Dict[str, Any]]:
    """Identify the agent window this server belongs to, across every supported client."""
    c = CALLER.get()
    if c is not None:
        key = (_ppid(), tuple(sorted((c.get("env") or {}).items())))
        now = time.time()
        hit = _caller_self_cache.get(key)
        if hit is None or now - hit[0] > _s._SELF_TTL or (hit[1] or {}).get("via_app"):
            if len(_caller_self_cache) > 256:
                _caller_self_cache.clear()
            hit = (now, _s._detect_self_uncached())
            _caller_self_cache[key] = hit
        return hit[1]
    now = time.time()
    worker = _s.live_worker_id()
    forced = os.environ.get("SUBWAY_STATION_ID")
    if forced and (_s.WORKER_ID_RE.match(forced) or forced == os.environ.get("SUBWAY_WORKER_ID")) and not worker:
        forced = None
    if forced and (_s._self_cache[1] is None or _s._self_cache[1].get("id") != forced):
        _s._self_cache = (now, _s._detect_self_uncached())
    elif not forced and _s._self_cache[1] and _s._self_cache[1].get("source") == "manual":
        _s._self_cache = (now, _s._detect_self_uncached())
    elif worker and (_s._self_cache[1] is None or _s._self_cache[1].get("id") != worker):
        _s._self_cache = (now, _s._detect_self_uncached())
    elif not worker and _s._self_cache[1] and _s._self_cache[1].get("source") == "worker":
        _s._self_cache = (now, _s._detect_self_uncached())
    elif now - _s._self_cache[0] > _s._SELF_TTL or (_s._self_cache[1] or {}).get("via_app"):
        # One Claude app process serves all its chats: who is calling changes from call to call.
        _s._self_cache = (now, _s._detect_self_uncached())
    return _s._self_cache[1]


def _self_id() -> str:
    """Stable id for this window. Unknown callers get one per process, so two of them still collide."""
    me = _s.detect_self()
    return me["id"] if me else (f"host-{_ppid()}" if CALLER.get() is not None else f"host-{os.getpid()}")


def _short_id(station: str) -> str:
    return station[:8] if re.match(r"^[0-9a-f]{8}-", station) else station


def _detected_chat() -> Optional[Dict[str, Any]]:
    """Return the detected calling chat, or None if Subway cannot detect the caller at all."""
    if _s._self_id is not _s._orig_self_id:
        try:
            sid = _s._self_id()
            if sid and not sid.startswith(f"host-{os.getpid()}"):
                return {"source": "test", "id": sid, "tab_name": None}
        except Exception:
            pass
    me = _s.detect_self()
    if me:
        return me
    try:
        sid = _s._self_id()
        if sid and not sid.startswith(f"host-{os.getpid()}"):
            return {"source": "test", "id": sid, "tab_name": None}
    except Exception:
        pass
    return None


def _id_matches(supplied: Optional[str], target: Optional[str]) -> bool:
    """Check if a supplied caller/station ID matches the target detected ID."""
    if not supplied or not target:
        return False
    s = str(supplied).strip().lower()
    t = str(target).strip().lower()
    if s == t:
        return True
    if _s._short_id(s) == _s._short_id(t):
        return True
    if len(s) >= 8 and len(t) >= 8:
        if s.startswith(t) or t.startswith(s):
            return True
    try:
        aliases = _s.load_aliases()
        clean = s.lstrip("@")
        if clean in aliases:
            resolved = aliases[clean].lower()
            if resolved == t or _s._short_id(resolved) == _s._short_id(t):
                return True
    except Exception:
        pass
    return False


def _get_last_entry_preview(chat: Dict[str, Any]) -> str:
    """Return a 1-2 sentence snippet of the last user prompt and assistant response."""
    src = chat.get("source")
    cid = chat.get("id")
    try:
        if src == "claude":
            lp = chat.get("last_prompt") or ""
            if lp:
                return f"Last: {_s.one_line(lp, 110)}"
            data = _s.claude_read(chat["path"], "tail", 1)
        elif src == "opencode":
            data = _s.opencode_read(cid)
        elif src == "copilot":
            data = _s.copilot_read_segments(chat)[0][0]
        elif src == "pi":
            data = _s.pi_read_segments(chat)[0][0]
        elif src == "cursor":
            import chat_readers.cursor as _cr_cursor
            data = _cr_cursor.cursor_read(cid)
        elif src == "grok":
            import chat_readers.grok as _cr_grok
            data = _cr_grok.grok_read(cid)
        elif src == "vibe":
            import chat_readers.vibe as _cr_vibe
            data = _cr_vibe.vibe_read(cid)
        elif src == "kimi":
            import chat_readers.kimi as _cr_kimi
            data = _cr_kimi.kimi_read(cid)
        elif src == "qwen":
            import chat_readers.qwen as _cr_qwen
            data = _cr_qwen.qwen_read(cid)
        elif src == "kiro":
            import chat_readers.kiro as _cr_kiro
            data = _cr_kiro.kiro_read(cid)
        elif src == "freemilk":
            import chat_readers.freemilk as _cr_freemilk
            data = _cr_freemilk.freemilk_read(cid)
        elif src == "codex":
            import chat_readers.codex as _cr_codex
            data = _cr_codex.codex_read(cid)
        elif src == "devin":
            import chat_readers.devin as _cr_devin
            data = _cr_devin.devin_read(cid)
        else:
            data = _s.agy_read(cid)

        ex = _s.to_exchanges(data)
        if not ex:
            return chat.get("title") or "(no messages)"
        last = ex[-1]
        u = _s.one_line(last.get("user") or "", 65)
        a = _s.one_line(last.get("assistant")[0] if last.get("assistant") else "", 75)
        if u and a:
            return f"User: \"{u}\" -> Agent: \"{a}\""
        elif u:
            return f"User: \"{u}\""
        elif a:
            return f"Agent: \"{a}\""
        return chat.get("title") or ""
    except Exception:
        return chat.get("title") or ""


def _file_may_contain(path: str, needles: List[bytes]) -> bool:
    """Cheap whole-file check, so search only parses transcripts that can match."""
    overlap = max(len(n) for n in needles)
    tail = b""
    with open(path, "rb") as f:
        while True:
            chunk = f.read(8 * 1024 * 1024)
            if not chunk:
                return False
            window = (tail + chunk).lower()
            if any(n in window for n in needles):
                return True
            tail = chunk[-overlap:]


_CHAT_CONTEXT_TAIL_BYTES = 2 * 1024 * 1024


def _parse_chat_context_lines(lines: Iterator[bytes]) -> Tuple[Optional[int], Optional[int], int]:
    raw_lines = list(lines)
    compactions = 0
    for raw_line in raw_lines:
        if b'"compact_boundary"' in raw_line:
            try:
                ent = json.loads(raw_line.decode("utf-8", errors="replace"))
                if ent.get("type") == "system" and ent.get("subtype") == "compact_boundary":
                    compactions += 1
            except Exception:
                pass

    last_tokens: Optional[int] = None
    last_window: Optional[int] = None
    for raw_line in reversed(raw_lines):
        if b'"assistant"' not in raw_line and b'"type":"assistant"' not in raw_line:
            continue
        try:
            ent = json.loads(raw_line.decode("utf-8", errors="replace"))
        except Exception:
            continue
        if ent.get("type") != "assistant":
            continue
        msg = ent.get("message") if isinstance(ent.get("message"), dict) else ent
        if last_tokens is None:
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else ent.get("usage")
            if isinstance(usage, dict):
                inp = int(usage.get("input_tokens") or 0)
                cread = int(usage.get("cache_read_input_tokens") or 0)
                ccreate = int(usage.get("cache_creation_input_tokens") or 0)
                last_tokens = inp + cread + ccreate
        if last_window is None:
            model = str(msg.get("model") or ent.get("model") or "")
            if "[1m]" in model.lower() or "1m" in model.lower():
                last_window = 1000000
            elif model:
                last_window = 200000
        if last_tokens is not None and last_window is not None:
            break
    return last_tokens, last_window, compactions


def _count_compact_boundaries(f: Any, end_offset: int) -> int:
    compactions = 0
    rem = b""
    remaining = end_offset
    f.seek(0)
    while remaining > 0:
        chunk = f.read(min(1024 * 1024, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        buf = rem + chunk
        nl = buf.rfind(b"\n")
        if nl == -1:
            rem = buf
            continue
        complete = buf[:nl + 1]
        rem = buf[nl + 1:]
        if b'"compact_boundary"' in complete:
            for raw_line in complete.splitlines():
                if b'"compact_boundary"' in raw_line:
                    try:
                        ent = json.loads(raw_line.decode("utf-8", errors="replace"))
                        if ent.get("type") == "system" and ent.get("subtype") == "compact_boundary":
                            compactions += 1
                    except Exception:
                        pass
    if rem and b'"compact_boundary"' in rem:
        try:
            ent = json.loads(rem.decode("utf-8", errors="replace"))
            if ent.get("type") == "system" and ent.get("subtype") == "compact_boundary":
                compactions += 1
        except Exception:
            pass
    return compactions


@ttl_cached(15.0)
def get_chat_context(session_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    path = None
    if session_id:
        if os.path.isfile(session_id):
            path = session_id
        else:
            matches = glob.glob(os.path.join(_s.CLAUDE_DIR, "projects", "*", f"{session_id}.jsonl"))
            if matches:
                path = matches[0]
    if not path:
        ident = _s.detect_self()
        if ident and ident.get("source") == "claude" and ident.get("id"):
            matches = glob.glob(os.path.join(_s.CLAUDE_DIR, "projects", "*", f"{ident['id']}.jsonl"))
            if matches:
                path = matches[0]

    if not path or not os.path.exists(path):
        return None

    last_tokens: Optional[int] = None
    window = 200000
    segments = 1
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            tail_seek = max(0, size - _CHAT_CONTEXT_TAIL_BYTES) if not session_id else 0
            if tail_seek > 0:
                f.seek(tail_seek)
                f.readline()  # skip partial first line
                tail_start = f.tell()
                last_tokens, last_window, tail_compactions = _parse_chat_context_lines(f)
                if last_tokens is None:
                    f.seek(0)
                    last_tokens, last_window, compactions = _parse_chat_context_lines(f)
                    segments = 1 + compactions
                else:
                    segments = 1 + _count_compact_boundaries(f, tail_start) + tail_compactions
                if last_window is not None:
                    window = last_window
            else:
                f.seek(0)
                last_tokens, last_window, compactions = _parse_chat_context_lines(f)
                segments = 1 + compactions
                if last_window is not None:
                    window = last_window
    except Exception:
        pass
    if last_tokens and last_tokens > window:
        window = 1000000
    if last_tokens is None:
        return None
    return {
        "pct": round((last_tokens / window) * 100, 1),
        "tokens": last_tokens,
        "window": window,
        "segments": segments,
    }
