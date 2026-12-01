import json
"""Per-provider line deliverers, headless execution, and send_to_chat.

Every _deliver_* returns (ok, method) and never raises.
Mail-only routing (HOP_CAP/_wire_text/_queue_result/deliver) lives in
fastmail_lines.py, which re-exports this module's symbols.
"""
import os
import re
import sys
import threading
import time
import subprocess
from typing import Any, Callable, Dict, List, Optional, Tuple

import wake_driver
import server as _s
import forks
import mode_flags
import settings_layers


# Per-source delivery capability reported by delivery_coverage().
_DELIVERY_CAPABILITY: Dict[str, str] = {
    "claude": "live",       # push, falls back to spool
    "antigravity": "live",  # connectrpc/gui/resume
    "opencode": "live",     # push to live pids when running
    "local": "live",
    "pi": "spool",          # spool only
    "copilot": "headless",  # copilot --resume -p, no open-window channel
    "codex": "headless",    # codex exec resume
    "cursor": "none",
    "devin": "headless",
}


def _deliver_no_channel(source: str, reason: str) -> Callable[[str, str], Tuple[bool, str]]:
    def _fn(chat_id: str, text: str) -> Tuple[bool, str]:
        return False, f"{source} has no live input channel: {reason}"
    return _fn


def _canonical_chat_id(chat_id: str, source: str = "") -> str:
    """A4: wake spools are keyed by canonical chat id — only canonical ids are drained.
    An alias (`@claude-main`) spooled raw sits there forever. Everything must be live:
    a resolvable alias returns its canonical id; an UNRESOLVABLE alias returns ""
    so the deliverer fails loudly (`unresolved`) instead of silently stranding the
    message in a spool file no one ever drains."""
    clean = (chat_id or "").strip()
    if not (clean.startswith("@") or clean.lower().endswith("-latest")):
        return chat_id
    try:
        hit = (_s.load_aliases() or {}).get(clean.lstrip("@").lower())
        if hit:
            return str(hit)
    except Exception:
        pass
    try:
        c = _s.resolve(clean, strict=True, source=source) if source else _s.resolve(clean, strict=True)
        return str(c.get("id") or "")
    except Exception:
        return ""


def _deliver_claude(chat_id: str, text: str) -> Tuple[bool, str]:
    chat_id = _canonical_chat_id(chat_id, "claude")
    if not chat_id:
        return False, "unresolved: send to a chat id, not an unresolvable alias"
    try:
        if wake_driver.wake_push_enqueue(chat_id, text, kind="fastmail"):
            return True, "push"
    except Exception:
        pass
    try:
        ev = wake_driver.WakeEvent(kind="fastmail", chat_id=chat_id, text=text)
        if wake_driver.wake_spool_enqueue(chat_id, ev):
            return True, "spool"
    except Exception:
        pass
    return False, "spool"


def _deliver_pi(chat_id: str, text: str, kind: str = "fastmail") -> Tuple[bool, str]:
    # Live rule: a spool file is only drained when the pi session next calls Subway —
    # spooling into a closed session's file (the 'No reply after 4 minutes' case)
    # pretends delivery while the message rots. Spool live/mid-turn sessions; refuse
    # dead ones loudly.
    if not is_online({"source": "pi", "chat_id": chat_id}):
        return False, "chat is closed: pi delivers only to a running session — start a new chat or spin a worker"
    try:
        ev = wake_driver.WakeEvent(kind=kind, chat_id=chat_id, text=text)
        if wake_driver.wake_spool_enqueue(chat_id, ev):
            return True, "spool"
    except Exception:
        pass
    return False, "spool"


def _deliver_antigravity(chat_id: str, text: str, project_dir: str = "", sender_id: str = "fastmail") -> Tuple[bool, str]:
    try:
        if wake_driver.antigravity_connectrpc_wake(chat_id, text, project_dir, sender_id=sender_id):
            return True, "connectrpc"
    except Exception:
        pass
    try:
        if wake_driver.agy_gui_wake(chat_id, text):
            return True, "gui"
    except Exception:
        pass
    try:
        if wake_driver.antigravity_resume(text, chat_id, project_dir):
            return True, "resume"
    except Exception:
        pass
    return False, "none"


def _opencode_session_directory(session_id: str) -> str:
    try:
        con = _s._opencode_db() if hasattr(_s, "_opencode_db") else None
    except Exception:
        con = None
    if con is None:
        try:
            from chat_readers import opencode as _oc
            con = _oc._opencode_db() if hasattr(_oc, "_opencode_db") else None
        except Exception:
            con = None
    if con is None:
        return ""
    try:
        row = con.execute("select directory from session_v2 where id = ?", (session_id,)).fetchone()
        return str(row[0] or "") if row else ""
    except Exception:
        return ""
    finally:
        try:
            con.close()
        except Exception:
            pass


def _opencode_cwd_pids(directory: str) -> List[int]:
    """Pids of running opencode processes whose working directory is `directory` (macOS/Linux, via lsof)."""
    try:
        out = subprocess.run(["lsof", "-a", "-d", "cwd", "-c", "opencode", "-Fpn"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    want = os.path.realpath(directory)
    pids: List[int] = []
    pid = 0
    for line in out.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid and os.path.realpath(line[1:]) == want and pid not in pids:
            pids.append(pid)
    return pids


def _opencode_live_pids(session_id: str) -> List[int]:
    """Map an OpenCode station to live pids. Returns [] when unknown (queue only)."""
    directory = _opencode_session_directory(session_id)
    if not directory:
        return []
    try:
        if sys.platform.startswith("win"):
            out = subprocess.run(["tasklist", "/v", "/fo", "csv"], capture_output=True,
                                 text=True, timeout=5).stdout
            pids: List[int] = []
            for line in out.splitlines():
                if "opencode" in line.lower():
                    parts = [p.strip('" ') for p in line.split(",")]
                    for p in parts:
                        if p.isdigit():
                            pids.append(int(p))
                            break
            return pids
        out = subprocess.run(["ps", "-o", "pid=,command=", "-ax"], capture_output=True,
                             text=True, timeout=5).stdout
        pids = []
        for line in out.splitlines():
            line = line.strip()
            if not line or "opencode" not in line.lower():
                continue
            parts = line.split(None, 1)
            if not parts or not parts[0].isdigit():
                continue
            cmd = parts[1] if len(parts) > 1 else ""
            # Cheap, safe match: the command line references the session's directory.
            if directory and directory in cmd:
                pids.append(int(parts[0]))
        for p in _opencode_cwd_pids(directory):
            if p not in pids:
                pids.append(p)
        # Only an interactive window drains pushes: a headless `opencode run`, the background service and the
        # pty daemon never read them, so a push there strands the message.
        cmds = {int(ln.split(None, 1)[0]): (ln.split(None, 1) + [""])[1]
                for ln in out.splitlines() if ln.strip() and ln.split(None, 1)[0].isdigit()}
        return [p for p in pids if not _opencode_headless_cmd(cmds.get(p, ""))]
    except Exception:
        return []


def _opencode_headless_cmd(cmd: str) -> bool:
    words = os.path.basename(cmd.split(None, 1)[0]).lower() if cmd.strip() else ""
    args = cmd.split()[1:]
    return "pty" in words or any(a in ("run", "serve", "acp") for a in args[:3])


def _deliver_opencode(chat_id: str, text: str) -> Tuple[bool, str]:
    try:
        session_id = chat_id.strip().lstrip("@")
        if session_id.startswith("opencode-"):
            session_id = session_id[len("opencode-"):]
        pids = _opencode_live_pids(session_id)
        if not pids:
            return False, "no live pid"
        ok_any = False
        for pid in pids:
            try:
                if wake_driver.wake_push_enqueue(f"opencode-{pid}", text, kind="fastmail"):
                    ok_any = True
            except Exception:
                continue
        return (True, "push") if ok_any else (False, "push")
    except Exception:
        return False, "no live pid"


def _deliver_worker(worker_id: str, text: str) -> Tuple[bool, str]:
    try:
        from cli_tools import t_instruct_worker
        res = t_instruct_worker(worker_id=worker_id, text=text, now=True)
    except Exception as e:
        return False, f"instruct_worker error: {e}"
    if isinstance(res, str) and (res.startswith("Error") or res.startswith("Refused")):
        return False, res
    return True, "instruct"


_deliver_copilot = _deliver_no_channel("copilot", "Copilot chat history is read-only in Subway")
_deliver_codex = _deliver_no_channel("codex", "Codex sessions have no live input channel")
_deliver_cursor = _deliver_no_channel("cursor", "Cursor conversations are read-only in Subway")
_deliver_devin = _deliver_no_channel("devin", "Devin sessions are read-only in Subway")
_deliver_local = _deliver_no_channel("local", "Local sessions use headless continue")


# Registry: detected chat source -> deliver(chat_id, text[, project_dir]) handler.
# send_to_chat derives "unsupported/no channel" from absence in this registry.
# Entries defer to module attributes so tests/patches can replace deliverers.
CHAT_DELIVERERS: Dict[str, Callable[..., Tuple[bool, str]]] = {
    "claude": lambda chat_id, text: _deliver_claude(chat_id, text),
    "antigravity": lambda chat_id, text, project_dir="": _deliver_antigravity(chat_id, text, project_dir),
    "opencode": lambda chat_id, text: _deliver_opencode(chat_id, text),
    "local": lambda chat_id, text: _deliver_local(chat_id, text),
    "pi": lambda chat_id, text: _deliver_pi(chat_id, text),
    "copilot": lambda chat_id, text: _deliver_copilot(chat_id, text),
    "codex": lambda chat_id, text: _deliver_codex(chat_id, text),
    "cursor": lambda chat_id, text: _deliver_cursor(chat_id, text),
    "devin": lambda chat_id, text: _deliver_devin(chat_id, text),
}


def _detected_chat_sources() -> Tuple[str, ...]:
    try:
        from chat_readers import dispatch as _dispatch
        srcs = getattr(_dispatch, "DETECTED_CHAT_SOURCES", None)
        if srcs:
            return tuple(srcs)
    except Exception:
        pass
    try:
        import chat_readers.dispatch as _dispatch
        srcs = getattr(_dispatch, "DETECTED_CHAT_SOURCES", None)
        if srcs:
            return tuple(srcs)
    except Exception:
        pass
    return tuple(CHAT_DELIVERERS.keys())


def delivery_coverage() -> Dict[str, str]:
    """Return {source: "live"|"spool"|"none"} for every source chat_readers can detect."""
    cov: Dict[str, str] = {}
    for source in _detected_chat_sources():
        cov[source] = _DELIVERY_CAPABILITY.get(source, "none" if source in CHAT_DELIVERERS else "none")
    return cov


def loose_chat_dir() -> str:
    """A fresh, empty folder for a chat that belongs to no project (never the HUD's own cwd or $HOME)."""
    import secrets
    base = os.path.join(os.path.expanduser("~"), ".subway", "chats")
    path = os.path.join(base, time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2))
    os.makedirs(path, exist_ok=True)
    return path


def claude_waiter_alive(cid: str) -> bool:
    """True when an open Claude window has a live wake waiter that will turn a push into a reply."""
    try:
        import wake_driver
        safe = "".join(ch for ch in cid if ch.isalnum() or ch in "-_@.")
        with open(os.path.join(wake_driver.get_spool_dir(), f"{safe}.waiter")) as f:
            pid = int(f.read().split()[0])
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def claude_window_closed(cid: str, path: str = "", idle_seconds: float = 90.0) -> bool:
    """True only on positive evidence that no Claude window holds this chat.

    Claude registers every open interactive window in its sessions list, so that list is the
    evidence. A recent transcript write is not: a headless reply that just finished looks the same.
    If the list can't be read we report "open" (push), never a second writer."""
    try:
        from chat_readers import claude_open_sessions
        sessions = claude_open_sessions()
    except Exception:
        return False
    if not isinstance(sessions, dict):
        return False
    return not any(cid == k or cid in str(k) or cid in str((v or {}).get("id", "")) for k, v in sessions.items())


def claude_headless_running(cid: str) -> bool:
    """A headless `claude -p` run for this chat is still going (it isn't in the open-window list)."""
    sid = (cid or "").strip().lstrip("@")
    if sid.startswith("claude-"):
        sid = sid[len("claude-"):]
    if sid:
        with _headless_lock:
            for cand in _handoff_aliases(sid):
                proc = _headless_runs.get(f"claude:{cand}")
                if proc is not None and proc.poll() is None:
                    return True
    if os.name == "nt":
        return False
    try:
        out = subprocess.run(["pgrep", "-f", f"--(resume|session-id)[ =]{cid}"], capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return False
    return any(pid.strip() and int(pid) != os.getpid() for pid in out.split())


def is_online(target: Dict[str, Any]) -> bool:
    source = str((target or {}).get("source") or (target or {}).get("provider") or "").lower()
    tid = str((target or {}).get("chat_id") or (target or {}).get("id") or (target or {}).get("to") or "")
    try:
        if source == "claude":
            from chat_readers import claude_open_sessions
            sessions = claude_open_sessions() or {}
            return any(tid == k or tid in str(k) or tid in str((v or {}).get("id", "")) for k, v in sessions.items())
        if source == "antigravity":
            pid = wake_driver.agy_window_pid(tid)
            if pid and wake_driver.agy_window_registered(pid):
                return True
            try:
                from chat_readers import _agy_hubs
                return bool(_agy_hubs())
            except Exception:
                return False
        if source == "opencode":
            session_id = tid.strip().lstrip("@")
            if session_id.startswith("opencode-"):
                session_id = session_id[len("opencode-"):]
            return bool(_opencode_live_pids(session_id))
        if source == "pi":
            # Live check for THE chat: ~/.subway/pi_sessions/<pid> = sessionId is written
            # by each RUNNING pi's wake extension. The old check — "does the dir have any
            # entries" — returned online forever once mappings accumulated (3,316 stale
            # pid files here), so dead sessions read as live and messages were spooled
            # into graveyards no one drains (the 'No reply after 4 minutes' case).
            mapping_dir = os.path.join(getattr(_s, "SUBWAY_DIR", os.path.expanduser("~/.subway")), "pi_sessions")
            try:
                names = os.listdir(mapping_dir)
            except OSError:
                return False
            tid_clean = tid.strip().lstrip("@")
            if not tid_clean:
                return False
            for name in names:
                try:
                    pid = int(name)
                except ValueError:
                    continue
                try:
                    with open(os.path.join(mapping_dir, name), "r", encoding="utf-8", errors="replace") as f:
                        sid = f.read().strip()
                except OSError:
                    continue
                if sid and (sid == tid_clean or tid_clean in sid):
                    # Mapping matches; the session is live only if its pi process still runs.
                    try:
                        os.kill(pid, 0)
                        return True
                    except OSError:
                        continue
            return False
        if source == "worker":
            try:
                w = _s._load_worker(tid)
            except Exception:
                return False
            return bool(w) and str(w.get("status") or "") in getattr(_s, "ACTIVE_WORKER_STATES", ())
        return False
    except Exception:
        return False



def _find_headless_bin(cli: str) -> Optional[str]:
    import shutil
    if cli == "pi":
        if os.name != "nt":
            wrapper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin", "pi-deep")
            if os.path.isfile(wrapper) and os.access(wrapper, os.X_OK):
                return wrapper
        return shutil.which("pi")
    if cli in ("opencode", "local"):
        return shutil.which("opencode") or shutil.which("opencode2")
    if cli == "antigravity":
        find_agy = getattr(_s, "find_agy_binary", None)
        return (find_agy() if callable(find_agy) else None) or shutil.which("agy")
    if cli == "devin":
        found = shutil.which("devin")
        if found:
            return found
        import glob as _g
        _home = os.path.expanduser("~")
        _tail = ("resources", "app", "extensions", "*", "devin", "bin", "devin")
        _pats = ["/Applications/Devin.app/Contents/Resources/app/extensions/*/devin/bin/devin",
                 os.path.join(_home, "Applications", "Devin.app", "Contents", "Resources", "app", "extensions", "*", "devin", "bin", "devin")]
        for _env in ("LOCALAPPDATA", "PROGRAMFILES"):  # Windows; skip unset vars so the glob never goes relative
            _base = os.environ.get(_env, "")
            if _base:
                _pats.append(os.path.join(_base, *(("Programs",) if _env == "LOCALAPPDATA" else ()), "Devin", *_tail[:-1], "devin.exe"))
        for _base in ("/opt/Devin", "/opt/devin", "/usr/share/devin", "/usr/lib/devin",
                      os.path.join(_home, ".local", "share", "devin-app")):  # Linux app installs
            _pats.append(os.path.join(_base, *_tail))
        for pat in _pats:
            hits = [p for p in _g.glob(pat) if os.path.isfile(p)]
            if hits:
                return hits[0]
        return None
    if cli == "apple_session":
        return sys.executable
    if cli == "agent":  # Cursor's CLI; "agent" alone is a generic name, so its own alias first
        return shutil.which("cursor-agent") or shutil.which("agent")
    return shutil.which(cli)


def _opencode_model_ref(model: str) -> str:
    """OpenCode's -m wants provider/model. The catalog lists its own models bare (iceman-free ->
    opencode/iceman-free). A model from another provider (e.g. a Claude id left in the composer)
    is dropped, so the session keeps its own model instead of failing."""
    model = str(model or "").strip()
    if not model or "/" in model:
        return model
    try:
        import local_models
        known = set(local_models._opencode_models(block=False) or [])
    except Exception:
        known = set()
    return f"opencode/{model}" if model in known else ""


def _claude_permit_args(chat_id: str) -> List[str]:
    """A headless Claude turn sent from the HUD can't show Claude Code's own prompt, so every edit or
    command it would ask about was silently refused. Route those asks through Subway's permit relay
    (the same one Claude workers use): the chat's own Subway mode decides, falling back to the device
    default, so auto_approve lets edits through and ask sends the question to the HUD."""
    cid = str(chat_id or "").strip()
    if not cid:
        return []
    return ["--permission-prompt-tool", "mcp__subway_permit__request", "--mcp-config", json.dumps(
        {"mcpServers": {"subway_permit": {"command": sys.executable,
                                          "args": [os.path.abspath(_s.__file__), "__permit_server", cid]}}})]


# Headless Antigravity can't prompt, so it auto-denies MCP calls. Allow only Subway's own MCP server,
# for these background sends only (--settings is per-session and never saved). Edits and shell stay denied.
def _agy_headless_settings() -> str:
    """Build per-session Antigravity headless permissions from config (shell stays denied)."""
    allow = ["mcp(subway/*)"]
    try:
        cfg = _s._load_json("config.json")
        extra = cfg.get("headless_allow") if isinstance(cfg, dict) else None
        if isinstance(extra, list):
            for item in extra:
                if isinstance(item, str) and item.strip() and item not in allow:
                    allow.append(item.strip())
    except Exception:
        pass
    return json.dumps({"permissions": {"allow": allow}})


def _cli_variant(source: str, model: str, effort: str) -> str:
    """The concrete CLI id for a composer family + effort pick (e.g. swe-2-flash + high)."""
    try:
        from hud_server import cli_models
        return cli_models.resolve_variant(model, effort, cli_models.cached_models(source, _s._load_json))
    except Exception:
        return model


def _native_mode_args(source: str, chat_id: str) -> Tuple[List[str], str, bool]:
    perm = settings_layers.get_setting("permission_mode", chat_id, default="ask")
    wmode = settings_layers.get_setting("work_mode", chat_id, default="build")
    cfg = _s._load_json("config.json")
    god = bool(cfg.get("god_mode")) if isinstance(cfg, dict) else False
    return mode_flags.native_flags(source, perm, wmode, god)


def _build_headless_cmd(
    source: str,
    binary: str,
    sid: str,
    text: str,
    model: str = "",
    effort: str = "",
    new_session: bool = False,
    fork_from: str = "",
    fork_at: str = "",
) -> List[str]:
    m_flags, text_prefix, _ = _native_mode_args(source, sid)
    if text_prefix:
        text = text_prefix + text
    skip = {"", "auto", "default", "inherit"}
    if source == "opencode":
        # Subcommand-scoped flags must follow 'run'; never hand them to top-level
        # 'opencode' (that is the 'Unrecognized flag: --format / -m' error).
        cmd = [binary, "run"]
        # --session only accepts a real ses_* id. A launched 'subway-*' sid is a
        # placeholder; let opencode create the session and let stream_tee record
        # the launched->real id mapping (SUBWAY_LAUNCH_SID / _record_launch_id).
        if new_session and fork_from:
            cmd.extend(forks.native_fork_args(source, fork_from))
        elif not new_session or sid.startswith("ses_"):
            cmd.extend(["--session", sid])
        ref = _opencode_model_ref(model) if model not in skip else ""
        if ref:
            cmd.extend(["-m", ref])
        return cmd + m_flags + [text]
    if source == "local":
        cmd = [binary, "run"]
        if new_session and fork_from:
            cmd.extend(forks.native_fork_args(source, fork_from))
        elif not new_session or sid.startswith("ses_"):
            cmd.extend(["--session", sid])
        if model not in skip:
            mref = model if model.startswith("ollama/") else f"ollama/{model}"
            cmd.extend(["-m", mref])
        return cmd + m_flags + [text]
    if source == "claude":
        flag = "--session-id" if new_session else "--resume"
        cmd = [binary, "-p", flag, sid]
        if new_session and fork_from:
            cmd.extend(forks.native_fork_args(source, fork_from, fork_at))
        if model not in skip:
            cmd.extend(["--model", model])
        if effort and effort not in ("auto", "none"):
            cmd.extend(["--effort", effort])
        cmd.extend(_claude_permit_args(sid))
        cmd.extend(m_flags)
        return cmd + [text]
    if source == "pi":
        flag = "--session-id" if new_session else "--session"
        cmd = [binary, flag, sid if new_session else _pi_session_ref(sid), "-p"]
        if new_session and fork_from:
            cmd.extend(forks.native_fork_args(source, fork_from))
        if model not in skip:
            cmd.extend(["--model", model])
        if effort and effort not in ("auto", "none"):
            cmd.extend(["--thinking", effort])
        return cmd + m_flags + [text]
    if source == "copilot":
        cmd = [binary] if new_session else [binary, "--resume", sid]
        cmd.extend(m_flags)
        cmd.extend(["-p", text, "--output-format", "json"])
        if model not in skip:
            cmd.extend(["--model", model])
        return cmd
    if source == "codex":
        cmd = [binary, "exec", "--json", "--skip-git-repo-check"] + (["-m", model] if model not in skip else [])  # a chat may live outside a git repo
        if effort and effort not in ("auto", "none", "default"):
            cmd.extend(["-c", f"model_reasoning_effort={effort}"])
        if new_session:
            return cmd + m_flags + [text]
        return cmd + ["resume", sid] + m_flags + [text]
    if source == "antigravity":
        if new_session:
            cmd = [binary] + m_flags + ["--print", text, "--output-format", "stream-json", "--print-timeout", "0", "--settings", _agy_headless_settings()]
        else:
            cmd = [binary] + m_flags + ["--conversation", sid, "--print", text, "--output-format", "stream-json", "--print-timeout", "0", "--settings", _agy_headless_settings()]
        if model not in skip:
            cmd.extend(["--model", model])
        if effort and effort not in ("auto", "none"):
            cmd.extend(["--effort", effort])
        return cmd
    if source in ("cursor", "devin") and model not in skip:
        model = _cli_variant(source, model, effort)
    if source == "cursor":
        cmd = [binary, "-p"] if new_session else [binary, "-p", "--resume", sid]
        cmd.extend(["--trust", "--model", model if model not in skip else "auto"])  # headless can't answer the trust prompt; the saved model may be off the user's plan
        return cmd + m_flags + [text]
    if source == "apple":  # no sessions: every run carries its full prompt; the sid names the store file
        return HEADLESS_CONTINUE["apple"][1](binary, sid, text)
    if source == "devin":
        cmd = ([binary] + m_flags + ["-p", text]) if new_session else ([binary] + m_flags + ["--resume", sid, "-p", text])
        # Print mode can't show Devin's trust prompt and refuses a folder never opened interactively;
        # the user chose this project by switching to it (Cursor gets --trust the same way).
        cmd.extend(["--respect-workspace-trust", "false"])
        if model not in skip:
            cmd.extend(["--model", model])
        return cmd
    return []


HEADLESS_CONTINUE = {
    "opencode": ("opencode", lambda b, sid, text: [b, "run", "--session", sid, text]),
    "local": ("opencode", lambda b, sid, text: [b, "run", "--session", sid, text]),
    "claude": ("claude", lambda b, sid, text: [b, "-p", "--resume", sid, text]),
    "pi": ("pi", lambda b, sid, text: [b, "--session", _pi_session_ref(sid), "-p", text]),
    "copilot": ("copilot", lambda b, sid, text: [b, "--resume", sid, "-p", text, "--output-format", "json"]),
    "codex": ("codex", lambda b, sid, text: [b, "exec", "--json", "resume", sid, text]),
    "antigravity": ("antigravity", lambda b, sid, text: [b, "--conversation", sid, "--print", text, "--output-format", "stream-json", "--print-timeout", "0", "--settings", _agy_headless_settings()]),
    "cursor": ("agent", lambda b, sid, text: [b, "-p", "--resume", sid, text]),
    "devin": ("devin", lambda b, sid, text: [b, "--resume", sid, "-p", text, "--respect-workspace-trust", "false"]),
    "apple": ("apple_session", lambda b, sid, text: [b, os.path.join(os.path.dirname(os.path.abspath(__file__)), "apple_session.py"), sid, text]),
}


def _pi_session_ref(sid: str) -> str:
    """The session's file path when it lives outside the headless config's own sessions dir.

    pi looks an id up only in its agent dir; chats made in another pi host (an app with its
    own data dir) are found by the pi reader's discovery and opened by path instead."""
    try:
        import glob as _glob
        from chat_readers import pi as _pi

        for root in _pi._pi_session_roots() + [_pi._pi_worker_sessions_root()]:
            hits = _glob.glob(os.path.join(root, "**", f"*{sid}*.jsonl"), recursive=True)
            if hits:
                return max(hits, key=os.path.getmtime)
    except Exception:
        pass
    return sid


_headless_runs: Dict[str, Any] = {}
_headless_meta: Dict[str, Dict[str, Any]] = {}
_headless_lock = threading.Lock()
# HUD-sent in-flight processes keyed by chat_id (for stop API). Value is Popen-like with poll()/terminate()/wait().
_hud_inflight_procs: Dict[str, Any] = {}
_hud_inflight_lock = threading.Lock()


def _hud_inflight_keys(chat_id: str) -> List[str]:
    raw = str(chat_id or "").strip()
    if not raw:
        return []
    keys = [raw, raw.lstrip("@")]
    try:
        resolved = _canonical_chat_id(raw)
    except Exception:
        resolved = raw
    for k in (resolved, str(resolved or "").lstrip("@")):
        if k and k not in keys:
            keys.append(k)
    return keys


def register_hud_inflight(chat_id: str, proc: Any) -> None:
    keys = _hud_inflight_keys(chat_id)
    if not keys or proc is None:
        return
    with _hud_inflight_lock:
        for k in keys:
            _hud_inflight_procs[k] = proc


def unregister_hud_inflight(chat_id: str, proc: Any = None) -> None:
    keys = _hud_inflight_keys(chat_id)
    with _hud_inflight_lock:
        if keys:
            for k in keys:
                cur = _hud_inflight_procs.get(k)
                if proc is None or cur is proc:
                    _hud_inflight_procs.pop(k, None)
        if proc is not None:
            for k, cur in list(_hud_inflight_procs.items()):
                if cur is proc:
                    _hud_inflight_procs.pop(k, None)


def hud_inflight_proc(chat_id: str) -> Any:
    keys = _hud_inflight_keys(chat_id)
    with _hud_inflight_lock:
        for k in keys:
            proc = _hud_inflight_procs.get(k)
            if proc is not None:
                return proc
    with _headless_lock:  # runs started before the registry existed, keyed "<provider>:<sid>"
        for key, proc in _headless_runs.items():
            if proc is not None and hasattr(proc, "poll") and key.split(":", 1)[-1] in keys:
                return proc
    return None


def _own_group(proc: Any) -> bool:
    """True when the turn leads its own process group, so a group kill cannot reach the HUD."""
    if os.name == "nt":
        return True  # taskkill /T walks the child tree from this pid only
    try:
        return os.getpgid(int(proc.pid)) == int(proc.pid) != os.getpgid(0)
    except Exception:
        return False


def _is_subway_stoppable_chat(chat_id: str) -> bool:
    raw = str(chat_id or "").strip().lstrip("@")
    if not raw:
        return False
    # Engine-managed sessions are stoppable through Subway.
    try:
        from transplant import engine as _te
        root, rec = _te.conversation_for(raw)
        if rec and (rec.get("segments") or []):
            return True
    except Exception:
        pass
    # Headless-continue sources are stoppable.
    source = raw.split("-", 1)[0] if "-" in raw else ""
    if source in HEADLESS_CONTINUE:
        return True
    try:
        resolved = _canonical_chat_id(raw)
        src2 = str(resolved or "").split("-", 1)[0]
        if src2 in HEADLESS_CONTINUE:
            return True
    except Exception:
        pass
    return False


def stop_hud_inflight(chat_id: str, timeout: float = 5.0) -> Dict[str, Any]:
    raw = str(chat_id or "").strip()
    proc = hud_inflight_proc(raw)
    if proc is None:
        # Check if anything still registered by scanning for exited procs to clean up
        unregister_hud_inflight(raw, None)
        proc = hud_inflight_proc(raw)
    if proc is None:
        if _is_subway_stoppable_chat(raw):
            return {"ok": True, "stopped": False, "reason": "nothing running"}
        return {"ok": True, "stopped": False, "reason": "This agent runs in its own app; stop it there."}
    try:
        if hasattr(proc, "poll") and proc.poll() is not None:
            unregister_hud_inflight(raw, proc)
            return {"ok": True, "stopped": False, "reason": "nothing running"}
    except Exception:
        pass

    try:
        if not _own_group(proc):
            raise RuntimeError("shared process group")
        from workers.spawn import _terminate_process_tree
        _terminate_process_tree(proc)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass

    try:
        proc.wait(timeout=timeout)
    except Exception:
        # Last resort: try again
        try:
            if _own_group(proc):
                from workers.spawn import _terminate_process_tree
                _terminate_process_tree(proc)
            else:
                proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass
    unregister_hud_inflight(raw, proc)
    with _headless_lock:
        for key, cur in list(_headless_runs.items()):
            if cur is proc:
                _headless_runs.pop(key, None)
    return {"ok": True, "stopped": True}


class _PendingRun:
    pid = 0

    def poll(self) -> None:
        return None


def _handoff_aliases(sid: str) -> List[str]:
    """Return sid plus any launched/real session aliases from handoff_sessions.json."""
    aliases: List[str] = [sid]
    if not sid:
        return aliases
    hmap = _load_handoff_map()
    mapped = hmap.get(sid)
    if mapped and mapped not in aliases:
        aliases.append(mapped)
    for launched, real in hmap.items():
        if real == sid and launched not in aliases:
            aliases.append(launched)
    return aliases


def _record_headless_meta(key: str, proc: Any, log_path: str, offset: int, text: str) -> None:
    """Remember where a headless run streams its output so the HUD can tail it live."""
    _headless_meta[key] = {"log": log_path, "offset": int(offset or 0),
                           "text": text or "", "started": time.time()}


def latest_run(chat_id: str) -> Optional[Dict[str, Any]]:
    """Newest headless run for a chat: {"log", "offset", "text", "started", "running"} or None.

    Accepts a bare session id or a "<source>-<sid>" chat id, matching how the
    launcher strips the source prefix from chat ids.
    """
    cid = (chat_id or "").strip().lstrip("@")
    if not cid:
        return None
    hmap = _load_handoff_map()
    best_key: Optional[str] = None
    best_started = -1.0
    with _headless_lock:
        for key in list(_headless_meta):
            source, _, sid = key.partition(":")
            cands = [sid]
            mapped = hmap.get(sid)
            if mapped:
                cands.append(mapped)
            for launched, real in hmap.items():
                if real == sid and launched not in cands:
                    cands.append(launched)
            if any(c == cid or (source and f"{source}-{c}" == cid) for c in cands):
                try:
                    started = float(_headless_meta[key].get("started") or 0.0)
                except (TypeError, ValueError):
                    started = 0.0
                if started > best_started:
                    best_started, best_key = started, key
        if best_key is None:
            return None
        meta = dict(_headless_meta[best_key])
        proc = _headless_runs.get(best_key)
    meta["running"] = bool(proc is not None and proc.poll() is None)
    return meta


def live_from_run(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Live reply text for a headless run: the CLI-noise-stripped tail of its run log."""
    text = ""
    try:
        from transplant import engine as _eng
        text = _eng._strip_cli_noise(_eng._log_tail(meta["log"], meta.get("offset") or 0))
    except Exception:
        text = ""
    return {"text": text, "user": meta.get("text") or "", "running": bool(meta.get("running"))}


def is_pending_launch(chat_id: str) -> bool:
    """True when chat_id is a launch not yet backed by any transcript (no registry: never)."""
    return False


def _push_store(provider: str, sid: str) -> None:
    """A headless run has written its reply: push the session store into the Manifest
    (event-driven, on exit) so providers without their own hook still go live."""
    try:
        from manifest import hook_push as _hp
        _hp.process_store(provider, sid)
    except Exception:
        pass


def _discover_devin_session(cwd: str, since: float) -> str:
    try:
        import sqlite3
        from manifest import sources as _ms

        paths = _ms.expand_store_patterns(["{xdg_data}/devin/cli/sessions.db"])
        if not paths:
            return ""
        db_path = paths[0]
        uri = f"file:{db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1)
        try:
            row = conn.execute(
                "SELECT id FROM sessions WHERE working_directory=? AND created_at>=? ORDER BY created_at DESC LIMIT 1",
                (cwd, int(float(since or 0) - 5)),
            ).fetchone()
            return str(row[0] or "") if row else ""
        finally:
            conn.close()
    except Exception:
        return ""


def _same_dir(a: str, b: str) -> bool:
    try:
        return os.path.realpath(str(a or "")) == os.path.realpath(str(b or ""))
    except Exception:
        return False


def _discover_cursor_session(cwd: str, since: float) -> str:
    """Cursor's CLI keeps each chat in ~/.cursor/chats/<hash>/<chat id>/meta.json (cwd, createdAtMs)."""
    import glob as _g
    best, best_ts = "", -1.0
    for meta in _g.glob(os.path.join(os.path.expanduser("~"), ".cursor", "chats", "*", "*", "meta.json")):
        try:
            if os.path.getmtime(meta) < float(since or 0) - 5:
                continue
            with open(meta, encoding="utf-8") as fh:
                d = json.load(fh)
            ts = float(d.get("createdAtMs") or 0) / 1000.0
            if ts >= float(since or 0) - 5 and ts > best_ts and _same_dir(d.get("cwd"), cwd):
                best, best_ts = os.path.basename(os.path.dirname(meta)), ts
        except Exception:
            continue
    return best


def _discover_codex_session(cwd: str, since: float) -> str:
    """Codex writes $CODEX_HOME/sessions/Y/M/D/rollout-*.jsonl; its first line names the id and cwd."""
    import glob as _g
    home = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    best, best_ts = "", -1.0
    for path in _g.glob(os.path.join(home, "sessions", "*", "*", "*", "rollout-*.jsonl")):
        try:
            mt = os.path.getmtime(path)
            if mt < float(since or 0) - 5 or mt <= best_ts:
                continue
            with open(path, encoding="utf-8") as fh:
                first = json.loads(fh.readline() or "{}")
            pl = first.get("payload") or {}
            if first.get("type") == "session_meta" and _same_dir(pl.get("cwd"), cwd) and pl.get("id"):
                best, best_ts = str(pl["id"]), mt
        except Exception:
            continue
    return best


def _discover_opencode_session(cwd: str, since: float) -> str:
    """OpenCode keeps sessions in opencode.db; a new `opencode run` makes one in its cwd. The first one
    made after the launch that no other launch has claimed is this run's (parallel launches stay apart)."""
    import sqlite3 as _sq
    db = os.path.join(os.path.expanduser("~"), ".local", "share", "opencode", "opencode.db")
    if not os.path.isfile(db):
        return ""
    try:
        con = _sq.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute("SELECT id, directory FROM session_v2 WHERE time_created >= ? AND parent_id IS NULL "
                               "ORDER BY time_created", (int((float(since or 0) - 2) * 1000),)).fetchall()
        finally:
            con.close()
    except Exception:
        return ""
    claimed = set(_load_handoff_map().values())
    return next((str(r[0]) for r in rows if _same_dir(r[1], cwd) and str(r[0]) not in claimed), "")


SESSION_DISCOVERY = {"devin": _discover_devin_session, "cursor": _discover_cursor_session,
                     "codex": _discover_codex_session, "opencode": _discover_opencode_session,
                     "local": _discover_opencode_session}


def _log_tail(log_path: str, size: int = 800) -> str:
    try:
        with open(log_path, "rb") as f:
            f.seek(max(0, os.path.getsize(log_path) - size))
            raw = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return re.sub(r"\x1b\[[0-9;]*m", "", raw).strip()


def _post_run_failure(provider: str, sid: str, detail: str) -> None:
    """Tell the conversation a headless run died before replying (quota, sign-in, crash)."""
    try:
        from transplant import engine as _te
        root, _rec = _te.conversation_for(sid, provider)
    except Exception:
        root = None
    thread = str(root or sid)
    try:
        from manifest.envelope import make_envelope
        from manifest.live import LiveWriter
        text = f"[SUBWAY SYSTEM] {provider} stopped before replying: {detail[-300:]}"
        ev = make_envelope(thread=thread, provider=provider, role="system", origin="subway",
                           block={"type": "text", "text": text})
        LiveWriter(thread=thread, provider=provider).commit([ev.to_dict()])
    except Exception:
        pass


def _note_refused_model(provider: str, proc: Any, detail: str) -> None:
    """A plan refusal ("Upgrade to Pro to access this model") is remembered for the picker."""
    try:
        from hud_server import cli_models
        args = getattr(proc, "args", None)
        cli_models.note_refusal(provider, list(args) if isinstance(args, (list, tuple)) else [], detail,
                                _s._load_json, _s._save_json)
    except Exception:
        pass


def _push_store_on_exit(proc: Any, provider: str, sid: str, launch_ts: float = 0.0, cwd: str = "",
                        log_path: str = "", chat_id: str = "") -> None:
    def _run() -> None:
        try:
            proc.wait()
        except Exception:
            pass
        code = getattr(proc, "returncode", 0)
        if log_path and code not in (0, None):
            tail = _log_tail(log_path) or f"exit code {code}"
            _post_run_failure(provider, sid, tail)
            _note_refused_model(provider, proc, tail)
        real_sid = sid
        if sid.startswith("subway-") and provider in SESSION_DISCOVERY:
            try:
                real = SESSION_DISCOVERY[provider](cwd, launch_ts)
            except Exception:
                real = ""
            if real:
                try:
                    from transplant import engine as _te
                    _te.rebind_segment(old_sid=sid, new_sid=real)
                except Exception:
                    pass
                record_real_session(provider, sid, real)
                try:  # a native thread launched under the placeholder now follows its real session
                    import spawn_thread as _st
                    for _tid, _ent in (_st.registry() or {}).items():
                        if isinstance(_ent, dict) and str(_ent.get("conversation") or "") == sid:
                            _st.set_conversation(_tid, real)
                except Exception:
                    pass
                real_sid = real
        _push_store(provider, real_sid)
        # Cleanup HUD in-flight registry by chat_id and by proc handle.
        for cid in (chat_id, sid, real_sid, f"{provider}-{sid}", f"{provider}-{real_sid}"):
            if cid:
                unregister_hud_inflight(cid, proc)
        unregister_hud_inflight("", proc)
    threading.Thread(target=_run, daemon=True).start()


def _continue_headless(source: str, chat_id: str, text: str, project_dir: str = "",
                       model: str = "", effort: str = "") -> Tuple[bool, str, Dict[str, Any]]:
    """Run `<cli> <resume> <sid> <text>` detached so the chat gets the message and replies in its own transcript."""
    import subprocess
    entry = HEADLESS_CONTINUE.get(source)
    if not entry:
        return False, f"no headless continue for {source or 'this source'}", {}
    cli, build = entry
    sid = chat_id.strip().lstrip("@")
    if sid.startswith(f"{source}-"):
        sid = sid[len(source) + 1:]
    run_key = f"{source}:{sid}"
    sentinel = _PendingRun()
    with _headless_lock:
        for cand in _handoff_aliases(sid):
            prev = _headless_runs.get(f"{source}:{cand}")
            if prev is not None and prev.poll() is None:
                import chat_queue
                chat_queue.put(source, sid, text)
                return True, "queued", {"pid": prev.pid, "queued": chat_queue.pending(source, sid)}
        _headless_runs[run_key] = sentinel
    try:
        binary = _find_headless_bin(cli)
        if not binary:
            return False, f"{cli} not found on PATH", {}
        log_dir = os.path.join(_s.SUBWAY_DIR, "chat_runs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, f"{source}-{sid}.log")
        kwargs: Dict[str, Any] = {"cwd": project_dir if project_dir and os.path.isdir(project_dir) else None,
                                  "stdin": subprocess.DEVNULL}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0)
        else:
            kwargs["start_new_session"] = True
        argv = _build_headless_cmd(source, binary, sid, text, model=model, effort=effort) if (model or effort) else build(binary, sid, text)
        _pin_pwd(kwargs)
        argv = _tee_wrap(source, sid, argv, kwargs, thread=chat_id)
        offset = os.path.getsize(log_path) if os.path.exists(log_path) else 0
        with open(log_path, "ab") as log:
            proc = subprocess.Popen(argv, stdout=log, stderr=log, **kwargs)
        register_hud_inflight(chat_id, proc)
        with _headless_lock:
            _headless_runs[run_key] = proc
            _record_headless_meta(run_key, proc, log_path, offset, text)
    finally:
        with _headless_lock:
            if _headless_runs.get(run_key) is sentinel:
                _headless_runs.pop(run_key, None)
        if _headless_runs.get(run_key) is sentinel:
            unregister_hud_inflight(chat_id, locals().get("proc"))
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass
    else:
        try:
            with open(log_path, "rb") as f:
                f.seek(max(0, os.path.getsize(log_path) - 800))
                raw = f.read().decode("utf-8", "replace")
        except OSError:
            raw = ""
        tail = re.sub(r"\x1b\[[0-9;]*m", "", raw).strip()
        # A fast exit can be a finished short turn (fine) or a fatal startup
        # condition (not fine). Distinguish by the log: provider-auth failures
        # print the /login banner and die before producing any reply, and pi
        # exits 0 even then — so exit code alone never catches it (the HUD
        # reported "New Pi chat" success while every spawn died instantly).
        fatal = re.search(r"No API key found|log into a provider via OAuth", tail)
        if fatal:
            with _headless_lock:
                if _headless_runs.get(run_key) is proc:
                    _headless_runs.pop(run_key, None)
            unregister_hud_inflight(chat_id, proc)
            hint = tail[-300:]
            if "deepai" in tail:
                hint = ("the deepai provider is app-managed and does not exist in the bare "
                        "pi CLI — create the chat inside the DeepAI Code app, or pick a "
                        "provider with a real key (auth.json). Log: " + log_path)
            return False, "headless exited before any reply: " + hint, {"pid": proc.pid, "log": log_path}
        if proc.returncode != 0:
            with _headless_lock:
                if _headless_runs.get(run_key) is proc:
                    _headless_runs.pop(run_key, None)
            unregister_hud_inflight(chat_id, proc)
            return False, "headless exited: " + tail[-300:], {"pid": proc.pid, "log": log_path}
        # Fast exit success - still need to push store/drain; let drain thread handle cleanup.
        # Fall through to drain thread start below.

    _drained = False
    _drain_lock = threading.Lock()

    def _wait_and_drain() -> None:
        nonlocal _drained
        try:
            proc.wait()
        except Exception:
            pass
        with _headless_lock:
            if _headless_runs.get(run_key) is proc:
                _headless_runs.pop(run_key, None)
        unregister_hud_inflight(chat_id, proc)
        code = getattr(proc, "returncode", 0)
        if code not in (0, None):
            tail = _log_tail(log_path) or f"exit code {code}"
            _post_run_failure(source, sid, tail)
            _note_refused_model(source, proc, tail)
        _push_store(source, sid)
        with _drain_lock:
            if _drained:
                return
            _drained = True
        import chat_queue
        texts = chat_queue.take_all(source, sid)
        if texts:
            try:
                from transplant import engine as _te
                _root, _rec = _te.conversation_for(sid, provider=source)
                _cur = _te.current_segment(_rec) if _rec else None
            except Exception:
                _cur = None
            cur_source = ((_cur or {}).get("provider") or "").strip().lower()
            cur_sid = str((_cur or {}).get("session_id") or "").strip()
            if _cur and (cur_source != (source or "").strip().lower() or cur_sid != str(sid or "").strip()):
                if cur_source and cur_sid:
                    try:
                        send_to_chat(cur_sid, "\n\n---\n\n".join(texts), source=cur_source,
                                     project_dir=project_dir, model=model, effort=effort)
                    except Exception:
                        _continue_headless(source, sid, "\n\n---\n\n".join(texts), project_dir, model=model, effort=effort)
                else:
                    _continue_headless(source, sid, "\n\n---\n\n".join(texts), project_dir, model=model, effort=effort)
            else:
                _continue_headless(source, sid, "\n\n---\n\n".join(texts), project_dir, model=model, effort=effort)

    threading.Thread(target=_wait_and_drain, daemon=True).start()
    return True, "headless", {"pid": proc.pid, "log": log_path, "offset": offset}



_HANDOFFS_FILE = "handoff_sessions.json"


def _deepai_headless_ready(target_model: str) -> Tuple[bool, Any]:
    """Gate + env for DeepAI-app models in HUD-started pi chats (settings: headless_deepai).

    The deepai provider exists only through the app's own local proxy (its
    models.json baseUrl, auth $T3_DEEPAI_TOKEN). Using that path bills exactly
    like in-app chats — 0-theo models stay free — because it IS the app's path.
    Returns (False, reason) when the toggle is off, the snapshot is missing, or
    the proxy is down (app closed): a loud failure, never a re-route to a
    billed path. Returns (True, env-dict) when ready to spawn.
    """
    from hud_server import settings_api as _sa
    try:
        enabled = _sa.value("headless_deepai")
    except Exception:
        enabled = False
    wants_deepai = str(target_model or "").strip().lower().startswith("deepai/")
    env_path = os.path.join(_s.SUBWAY_DIR, "app_env.json")
    snap = {}
    if os.path.isfile(env_path):
        try:
            data = json.load(open(env_path, "r", encoding="utf-8"))
            snap = data.get("env") if isinstance(data, dict) else {}
        except Exception:
            snap = {}
    snap = snap if isinstance(snap, dict) else {}
    if not wants_deepai and not enabled:
        return True, {}  # other providers never needed this
    if not enabled:
        if wants_deepai:
            return False, ("DeepAI models are app-managed; the bare pi CLI has no deepai provider. "
                           "Create the chat inside the DeepAI Code app, or enable "
                           "Settings → Chats → 'DeepAI models in HUD-started chats' "
                           "to use them through the app's own proxy (same billing as in-app).")
        return True, {}
    if not snap:
        return False, ("headless_deepai is on, but no app env snapshot exists yet. Open any DeepAI "
                       "app chat once (its wake extension snapshots the app env), then retry.")
    # Proxy health: the app's own models.json names the baseUrl; any HTTP answer means it's up.
    cfg_dir = ""
    try:
        from local_models import pi_config_dir as _pcd
        cfg_dir = _pcd()
    except Exception:
        cfg_dir = ""
    mjson = os.path.join(cfg_dir, "models.json") if cfg_dir else ""
    base = ""
    if mjson and os.path.isfile(mjson):
        try:
            data = json.load(open(mjson, "r", encoding="utf-8"))
            base = str(((data.get("providers") or {}).get("deepai") or {}).get("baseUrl") or "")
        except Exception:
            base = ""
    if base:
        import urllib.request as _ur
        try:
            _ur.urlopen(base, timeout=2.0).read(1)
        except Exception as e:
            if isinstance(e, _ur.HTTPError):
                pass  # the proxy answered — it's up
            else:
                return False, ("headless_deepai is on, but the DeepAI app's local proxy is not "
                               "reachable (" + base + "). Open the app, then retry.")
    return True, {k: str(v) for k, v in snap.items() if re.match(r"^(T3_|PI_|DEEPAI)", k)}


def _load_handoff_map() -> Dict[str, str]:
    path = os.path.join(_s.SUBWAY_DIR, _HANDOFFS_FILE)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_handoff_map(data: Dict[str, str]) -> None:
    path = os.path.join(_s.SUBWAY_DIR, _HANDOFFS_FILE)
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


def record_real_session(source: str, launched_sid: str, real_id: str) -> None:
    """Map a launched (placeholder) session id to the provider's real conversation id."""
    if not launched_sid or not real_id:
        return
    try:
        data = _load_handoff_map()
        data[launched_sid] = real_id
        _save_handoff_map(data)
    except Exception:
        pass


def _get_chat_context_digest(chat_id: str, max_chars: int = 1600) -> str:
    try:
        from cli_tools import chats as _chats
        dig = _chats.t_read_chat(chat_id, mode="decisions", turns=6, max_chars=max_chars)
        if isinstance(dig, str) and dig and not dig.startswith("Error") and not dig.startswith("[ERROR]"):
            return dig.strip()[:max_chars]
    except Exception:
        pass
    try:
        dig = _s.t_read_chat(chat_id, mode="decisions", turns=6)
        if isinstance(dig, str) and dig and not dig.startswith("Error") and not dig.startswith("[ERROR]"):
            return dig.strip()[:max_chars]
    except Exception:
        pass
    return ""


def _pin_pwd(kwargs: Dict[str, Any]) -> None:
    """A child started in `cwd` must not inherit the launcher's PWD: CLIs such as OpenCode take PWD as the
    project folder, so an MCP server started in / filed every chat it launched under /."""
    cwd = kwargs.get("cwd")
    if cwd:
        env = dict(kwargs.get("env") or os.environ)
        env["PWD"] = str(cwd)
        kwargs["env"] = env


def _tee_wrap(source: str, sid: str, argv: List[str], kwargs: Dict[str, Any], thread: str = "") -> List[str]:
    """Run a headless CLI through stream_tee so its answer reaches the live relay (key "<source>-<sid>",
    the same name as its chat_runs log) as it is written. Providers stream_tee can't read run unwrapped.
    SUBWAY_MANIFEST_THREAD makes stream_tee publish every step (tools, thinking), not only the final text,
    to the chat's live manifest; without it a HUD turn's steps waited for the slower file ingest."""
    from transplant.stream_tee import supports as _tee_supports
    if not argv or not _tee_supports(source):
        return argv
    from subway_env import headless_env
    env = dict(kwargs.get("env") or headless_env())
    repo = os.path.dirname(os.path.abspath(__file__))
    env["PYTHONPATH"] = repo + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["SUBWAY_LIVE_KEY"] = f"{source}-{sid}"
    env["SUBWAY_LAUNCH_SID"] = sid
    env["SUBWAY_MANIFEST_THREAD"] = str(thread or sid)
    if "SUBWAY_DIR" not in env:
        env["SUBWAY_DIR"] = os.environ.get("SUBWAY_DIR", getattr(_s, "SUBWAY_DIR", os.path.join(os.path.expanduser("~"), ".subway")))
    kwargs["env"] = env
    return [sys.executable, "-m", "transplant.stream_tee", source, "--"] + list(argv)


def _launch_handoff_session(
    target_provider: str,
    target_model: str = "",
    project_dir: str = "",
    seed_prompt: str = "",
    effort: str = "",
    fork_from: str = "",
    fork_at: str = "",
) -> Tuple[bool, str, Dict[str, Any]]:
    import uuid
    import subprocess
    clean_provider = target_provider.lower().strip()
    entry = HEADLESS_CONTINUE.get(clean_provider)
    if not entry:
        return False, f"target provider '{target_provider}' not supported for handoff", {}
    cli, build = entry
    binary = _find_headless_bin(cli)
    if not binary:
        return False, f"{cli} binary not found on PATH", {}

    hex_id = uuid.uuid4().hex[:8]
    if clean_provider in ("antigravity", "claude"):
        target_sid = str(uuid.uuid4())
    else:
        target_sid = f"subway-{hex_id}"

    target_cid = target_sid

    log_dir = os.path.join(_s.SUBWAY_DIR, "chat_runs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"{clean_provider}-{target_sid}.log")
    kwargs: Dict[str, Any] = {
        "cwd": project_dir if project_dir and os.path.isdir(project_dir) else None,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        kwargs["start_new_session"] = True

    argv = _build_headless_cmd(
        clean_provider,
        binary,
        target_sid,
        seed_prompt,
        model=target_model,
        effort=effort,
        new_session=True,
        fork_from=fork_from,
        fork_at=fork_at,
    )
    extra_env = {}
    if clean_provider == "pi":
        ok_toggle, why = _deepai_headless_ready(target_model)
        if not ok_toggle:
            return False, why, {}
        extra_env = why or {}
    try:
        offset = os.path.getsize(log_path) if os.path.exists(log_path) else 0
        from subway_env import headless_env
        spawn_env = headless_env(kwargs.get("env"))
        if extra_env:
            spawn_env.update(extra_env)
        kwargs["env"] = spawn_env
        _pin_pwd(kwargs)
        with open(log_path, "ab") as log:
            argv = _tee_wrap(clean_provider, target_sid, argv, kwargs, thread=target_cid)
            launch_ts = time.time()
            proc = subprocess.Popen(argv, stdout=log, stderr=log, **kwargs)
        register_hud_inflight(target_cid, proc)
        with _headless_lock:
            _headless_runs[f"{clean_provider}:{target_sid}"] = proc
            _record_headless_meta(f"{clean_provider}:{target_sid}", proc, log_path, offset, seed_prompt)
    except Exception as e:
        return False, f"failed to launch {clean_provider}: {e}", {}

    # Fail loudly when the spawn dies of a fatal startup condition (e.g. the
    # app-managed deepai provider does not exist in the bare pi CLI). The
    # process exits 0 in that case, so success was reported while every
    # "New Pi chat" died instantly and the panel matched the dead tab to a
    # wrong chat (false history). A quick finished turn is still success.
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass
    else:
        try:
            with open(log_path, "rb") as f:
                f.seek(max(0, os.path.getsize(log_path) - 800))
                raw = f.read().decode("utf-8", "replace")
        except OSError:
            raw = ""
        tail = re.sub(r"\x1b\[[0-9;]*m", "", raw).strip()
        if re.search(r"No API key found|log into a provider via OAuth", tail):
            with _headless_lock:
                if _headless_runs.get(f"{clean_provider}:{target_sid}") is proc:
                    _headless_runs.pop(f"{clean_provider}:{target_sid}", None)
            unregister_hud_inflight(target_cid, proc)
            hint = tail[-300:]
            if "deepai" in tail:
                hint = ("the deepai provider is app-managed and does not exist in the bare "
                        "pi CLI — create the chat inside the DeepAI Code app, or pick a "
                        "provider with a real key (auth.json). Log: " + log_path)
            return False, "headless exited before any reply: " + hint, {"pid": proc.pid, "log": log_path}
        if proc.returncode != 0:
            with _headless_lock:
                if _headless_runs.get(f"{clean_provider}:{target_sid}") is proc:
                    _headless_runs.pop(f"{clean_provider}:{target_sid}", None)
            unregister_hud_inflight(target_cid, proc)
            return False, "headless exited: " + tail[-300:], {"pid": proc.pid, "log": log_path}

    _push_store_on_exit(proc, clean_provider, target_sid, launch_ts=launch_ts, cwd=kwargs.get("cwd") or os.getcwd(),
                        log_path=log_path, chat_id=target_cid)
    return True, target_cid, {"pid": proc.pid, "log": log_path, "sid": target_sid, "offset": offset}


def send_to_chat(
    chat_id: str,
    text: str,
    source: str = "",
    model: str = "",
    effort: str = "",
    target_provider: str = "",
    swap: bool = False,
) -> Dict[str, Any]:
    """The HUD user's own text straight into a chat (never wrapped as fastmail)."""
    # Sessions the transplant engine made may have no chat reader: route them through the engine.
    try:
        from transplant import engine as _engine
        eng_root, eng_seg = _engine.session_segment(chat_id)
        if eng_seg is None and not swap:
            _root, _rec = _engine.conversation_for(chat_id)
            if _rec and (_rec.get("segments") or []):
                _active = _rec["segments"][-1]
                _cur_prov = str(_rec.get("current_provider") or _active.get("provider") or "").lower()
                _want = target_provider.strip().lower()
                if _active.get("method") in (_engine.TRANSPLANT, "revert") and (not _want or _want == _cur_prov):
                    eng_root, eng_seg = _root, _active
    except Exception:
        eng_root, eng_seg = None, None
    if eng_seg is not None:
        import conversation_swap
        eng_target = target_provider.strip().lower()
        if swap and eng_target and eng_target != eng_seg.get("provider"):
            return conversation_swap.swap_chat(None, eng_seg["session_id"], eng_seg.get("provider", ""), eng_target, text,
                                               model=model, effort=effort, project_dir=eng_seg.get("cwd", ""))
        if eng_target and eng_target != eng_seg.get("provider"):
            model, effort = "", ""
        return conversation_swap.continue_engine_session(eng_root, eng_seg, text, model=model, effort=effort)
    try:
        try:
            c = _s.resolve(chat_id, strict=True, source=source) if source else _s.resolve(chat_id, strict=True)
        except TypeError:
            c = _s.resolve(chat_id, strict=True)
    except Exception as e:
        return {"delivered": False, "method": "unresolved", "detail": str(e).splitlines()[0] if str(e) else "chat not found"}
    resolved_source = str(c.get("source") or source or "").lower()
    cid = str(c.get("id") or chat_id)
    project_dir = str(c.get("project_dir") or c.get("_project_path") or c.get("cwd") or c.get("project") or "")

    clean_target = target_provider.strip().lower()
    ignored = bool(clean_target and clean_target != resolved_source and not swap)
    if ignored:
        model = ""
        effort = ""
    if not swap and (not clean_target or clean_target == resolved_source):
        try:
            import conversation_swap as _cs
            _rv = _cs.revert_native(c, cid, resolved_source, text, model=model, effort=effort, project_dir=project_dir)
        except Exception:
            _rv = None
        if _rv:
            return _rv
    moved = False
    if swap and clean_target == resolved_source:
        try:
            from transplant import engine as _engine
            _root, _rec = _engine.conversation_for(cid)
            moved = bool(_rec and len(_rec.get("segments") or []) > 1)
        except Exception:
            moved = False
    if swap and clean_target and (clean_target != resolved_source or moved):
        import conversation_swap
        return conversation_swap.swap_chat(c, cid, resolved_source, clean_target, text, model=model, effort=effort, project_dir=project_dir)
    deliverer = CHAT_DELIVERERS.get(resolved_source)
    def _with_note(ret: Dict[str, Any]) -> Dict[str, Any]:
        if ignored:
            ret["note"] = "target provider ignored: use Switch provider to move this conversation"
        return ret
    if deliverer is None:
        detail = f"{resolved_source or 'this'} chats have no live delivery path yet"
        return _with_note({"delivered": False, "ok": False, "method": "unsupported", "source": resolved_source,
                "detail": detail, "error": detail})
    try:
        if resolved_source == "antigravity":
            ok, method = deliverer(cid, text, project_dir)
        elif resolved_source == "pi":
            # Only enqueue to Pi's live spool if a Pi window is actually open; otherwise continue headless via pi --session.
            if is_online({"source": "pi", "chat_id": cid}):
                ok, method = _deliver_pi(cid, text, kind="chat")
            else:
                ok, method = False, "no live pi window"
        elif resolved_source == "claude" and claude_window_closed(cid, (c or {}).get("path", "")) and claude_headless_running(cid):
            try:
                from transplant import engine as _te
                _root, _rec = _te.conversation_for(cid, provider=resolved_source)
                _cur = _te.current_segment(_rec) if _rec else None
            except Exception:
                _cur = None
            cur_source = ((_cur or {}).get("provider") or "").strip().lower()
            cur_sid = str((_cur or {}).get("session_id") or "").strip()
            if _cur and (cur_source != (resolved_source or "").strip().lower() or cur_sid != str(cid or "").strip()):
                if cur_source and cur_sid:
                    return _with_note(send_to_chat(cur_sid, text, source=cur_source,
                                                   project_dir=project_dir, model=model, effort=effort))
            import chat_queue
            chat_queue.put(resolved_source, cid, text)
            return _with_note({
                "delivered": True, "ok": True, "method": "queued",
                "source": resolved_source, "chat_id": cid,
                "detail": "Queued: delivers when the current reply finishes",
                "queued": chat_queue.pending(resolved_source, cid),
            })
        elif resolved_source == "claude" and claude_window_closed(cid, (c or {}).get("path", "")):
            # A push only lands in an inbox an open window drains; with no window it would sit there unanswered.
            ok, method = False, "no open window"
        else:
            ok, method = deliverer(cid, text)
            if ok and resolved_source == "claude" and not claude_waiter_alive(cid):
                method = "queued: the Claude tab is idle with no listener, it reads this on its next turn"
    except Exception as e:
        ok, method = False, f"error: {e}"
    if not ok and resolved_source in HEADLESS_CONTINUE:
        try:
            h_ok, h_method, info = _continue_headless(resolved_source, cid, text, project_dir, model=model, effort=effort)
        except Exception as e:
            h_ok, h_method, info = False, f"launch failed: {e}", {}
        if h_ok:
            if h_method == "queued":
                return _with_note({
                    "delivered": True, "ok": True, "method": "queued",
                    "source": resolved_source, "chat_id": cid,
                    "detail": "Queued: delivers when the current reply finishes",
                    "queued": info.get("queued", 1),
                })
            return _with_note({"delivered": True, "ok": True, "method": "headless", "source": resolved_source, "chat_id": cid,
                    "pid": info.get("pid"), "detail": "continued headless (no open window)"})
        return _with_note({"delivered": False, "ok": False, "method": "headless", "source": resolved_source, "chat_id": cid,
                "detail": f"live: {method}; headless: {h_method}", "error": f"live: {method}; headless: {h_method}"})
    if not ok and resolved_source in CHAT_DELIVERERS and _DELIVERY_CAPABILITY.get(resolved_source) == "none":
        err = str(method) if method else f"{resolved_source} has no live input channel"
        if "has no live input channel" not in err:
            err = f"{resolved_source} has no live input channel: {err}"
        return _with_note({"delivered": False, "ok": False, "method": "unsupported", "source": resolved_source,
                "chat_id": cid, "detail": err, "error": err})
    return _with_note({"delivered": bool(ok), "method": method, "source": resolved_source, "chat_id": cid,
            "detail": "delivered" if ok else f"delivery failed via {method}"})
