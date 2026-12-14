"""Universal proactive chat wakeup driver (Roadmap Item 47).

Spools and delivers wakeup events across AI coding clients (OpenCode, Claude Code, Antigravity).
"""
import os
import subprocess as _subprocess_for_guard
_REAL_POPEN = _subprocess_for_guard.Popen
import glob
import json
import re
import time
import sqlite3
import threading
import contextlib
import win_lock
from dataclasses import dataclass, field, asdict
from typing import Dict, Any, Optional, List
import server as _s

@dataclass
class WakeEvent:
    kind: str
    worker_id: str = ""
    chat_id: str = ""
    text: str = ""
    data: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)
    thread_id: str = ""


def _emit_wake_manifest(
    chat_id: str = "",
    kind: str = "",
    worker_id: str = "",
    text: str = "",
    thread_id: str = "",
    delivered: bool = False,
    delivered_at: Optional[float] = None,
) -> None:
    """Emit a manifest ``wake`` block. Best-effort: this never raises."""
    try:
        from manifest.envelope import make_envelope
        from manifest.store import append_event

        tid = str(thread_id or chat_id or "main")
        ev = make_envelope(
            thread=tid,
            provider="subway",
            origin="subway",
            role="subway",
            block={
                "type": "wake",
                "entity_id": str(chat_id or tid),
                "chat_id": str(chat_id),
                "kind": str(kind),
                "worker_id": str(worker_id),
                "text": str(text),
                "delivered": bool(delivered),
                "delivered_at": delivered_at,
            },
            actor={"kind": "chat", "id": tid, "verified": True},
        )
        append_event(tid, ev)
    except Exception:
        pass


def get_spool_dir() -> str:
    spool_dir = os.path.join(_s.SUBWAY_DIR, "wake_spools")
    os.makedirs(spool_dir, exist_ok=True)
    return spool_dir

def wake_spool_enqueue(chat_id: str, event: WakeEvent) -> bool:
    if not chat_id:
        return False
    safe_id = "".join(c for c in chat_id if c.isalnum() or c in ("-", "_", "@", "."))
    spool_file = os.path.join(get_spool_dir(), f"{safe_id}.jsonl")
    payload = asdict(event)
    if not payload.get("thread_id") and isinstance(event.data, dict):
        payload["thread_id"] = str(event.data.get("thread_id") or event.data.get("thread") or "")
    payload["timestamp"] = payload.get("timestamp") or time.time()
    try:
        with open(spool_file, "a", encoding="utf-8") as f:
            win_lock.lock(f.fileno())
            f.write(json.dumps(payload) + "\n")
            win_lock.unlock(f.fileno())
        _emit_wake_manifest(
            chat_id=chat_id,
            kind=getattr(event, "kind", ""),
            worker_id=getattr(event, "worker_id", ""),
            text=getattr(event, "text", ""),
            thread_id=getattr(event, "thread_id", ""),
            delivered=False,
        )
        return True
    except Exception:
        return False

def wake_spool_drain(chat_id: str) -> List[Dict[str, Any]]:
    if not chat_id:
        return []
    safe_id = "".join(c for c in chat_id if c.isalnum() or c in ("-", "_", "@", "."))
    spool_file = os.path.join(get_spool_dir(), f"{safe_id}.jsonl")
    if not os.path.exists(spool_file):
        return []
    events = []
    try:
        with open(spool_file, "r+", encoding="utf-8") as f:
            win_lock.lock(f.fileno())
            for line in f:
                line = line.strip()
                if line:
                    try:
                        events.append(json.loads(line))
                    except Exception:
                        pass
            f.seek(0)
            f.truncate(0)
            win_lock.unlock(f.fileno())
    except Exception:
        pass
    return events

def _push_file(chat_id: str) -> str:
    safe_id = "".join(c for c in chat_id if c.isalnum() or c in ("-", "_", "@", "."))
    return os.path.join(get_spool_dir(), f"{safe_id}.push.jsonl")


PUSH_MAX_BYTES = 256 * 1024


def wake_push_enqueue(chat_id: str, text: str, kind: str = "", worker_id: str = "", thread_id: str = "") -> bool:
    """Events the user's wake rules say should wake this chat now. Read by the chat's own MCP server."""
    if not chat_id or not text:
        return False
    path = _push_file(chat_id)
    line = json.dumps({"ts": time.time(), "kind": kind, "worker_id": worker_id, "thread_id": thread_id, "text": text}) + "\n"
    try:
        with open(path, "a+", encoding="utf-8") as f:
            win_lock.lock(f.fileno())
            f.seek(0, os.SEEK_END)
            if f.tell() > PUSH_MAX_BYTES:
                f.seek(0)
                keep = f.readlines()[-100:]
                f.seek(0)
                f.truncate(0)
                f.writelines(keep)
            f.write(line)
            win_lock.unlock(f.fileno())
        return True
    except Exception:
        return False


def wake_push_tail(chat_id: str, offset: int):
    """New push events after byte offset: (events, new_offset). Never consumes. Restarts at 0 if the file shrank."""
    path = _push_file(chat_id)
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], 0
    if offset > size:
        offset = 0
    events = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            f.seek(offset)
            for line in f:
                if not line.endswith("\n"):
                    break
                offset += len(line.encode("utf-8"))
                try:
                    events.append(json.loads(line))
                except Exception:
                    pass
    except OSError:
        return [], offset
    return events, offset


def wake_push_end(chat_id: str) -> int:
    try:
        return os.path.getsize(_push_file(chat_id))
    except OSError:
        return 0


def archive_orphaned_spools(min_age_days: float = 2.0) -> Dict[str, int]:
    """Across-the-board spool hygiene: move spool files of dead chats to an archive dir.

    A spool file only drains when its chat next calls Subway; chats that are gone keep
    the file forever (236 of 393 files here were dead-chat graveyards, 156 holding
    undelivered events). Events are archived, never deleted — they are the record of
    what never arrived. Live sessions (by pi_sessions pid mapping or an open worker)
    are never touched.
    """
    import shutil, time as _time
    spool = get_spool_dir()
    attic = os.path.join(os.path.dirname(spool), "wake_spools_archive")
    os.makedirs(attic, exist_ok=True)
    cutoff = _time.time() - max(0.0, min_age_days) * 86400.0
    live_ids: set = set()
    # live pi sessions
    pd = os.path.join(os.path.dirname(spool), "pi_sessions")
    try:
        for name in os.listdir(pd):
            try:
                pid = int(name)
                os.kill(pid, 0)
                with open(os.path.join(pd, name), "r", encoding="utf-8", errors="replace") as f:
                    sid = f.read().strip()
                    if sid:
                        live_ids.add(sid)
            except (ValueError, OSError):
                continue
    except OSError:
        pass
    # live workers
    try:
        for w in _s._all_workers():
            if str(w.get("status") or "") in getattr(_s, "ACTIVE_WORKER_STATES", ()):
                live_ids.add(str(w.get("id") or ""))
    except Exception:
        pass
    moved = 0
    bytes_moved = 0
    for path in glob.glob(os.path.join(spool, "*.jsonl")):
        try:
            if os.path.getmtime(path) > cutoff:
                continue  # too young to judge
            sid = os.path.basename(path)[:-6]
            if sid in live_ids:
                continue
            size = os.path.getsize(path)
            stamp = _time.strftime("%Y%m%d-%H%M%S", _time.localtime(os.path.getmtime(path)))
            dest = os.path.join(attic, f"{stamp}-{sid}.jsonl")
            shutil.move(path, dest)
            moved += 1
            bytes_moved += size
        except OSError:
            continue
    return {"moved": moved, "bytes": bytes_moved, "archive_dir": attic}


def wake_spool_depth(chat_id: str) -> int:
    if not chat_id:
        return 0
    safe_id = "".join(c for c in chat_id if c.isalnum() or c in ("-", "_", "@", "."))
    spool_file = os.path.join(get_spool_dir(), f"{safe_id}.jsonl")
    if not os.path.exists(spool_file):
        return 0
    count = 0
    try:
        with open(spool_file, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    count += 1
    except Exception:
        pass
    return count

# One worker event reaches a chat from two places: outcomes._update_worker_status wakes with
# kind "worker_<status>", and worker_supervision._wake_worker_milestone wakes again with
# "worker_milestone". Nothing deduplicated them, so a single worker ending produced two
# bubbles in the same chat (and, in one report, 7 events for 3 workers).
WAKE_DEDUPE_SECONDS = 90.0
_recent_wakes: Dict[tuple, float] = {}
_recent_wakes_lock = threading.Lock()


def _wake_dedupe_key(chat_id: str, event: WakeEvent) -> Optional[tuple]:
    """Identity of the underlying event, not of the message that describes it."""
    data = getattr(event, "data", None) or {}
    wid = str(getattr(event, "worker_id", "") or "")
    if not wid and isinstance(data, dict):
        # Some callers only stamp the worker id into the payload.
        wid = str(data.get("worker_id") or "")
    if not wid:
        return None
    status = str(data.get("status") or "") if isinstance(data, dict) else ""
    if not status:
        kind = str(getattr(event, "kind", "") or "")
        status = kind[len("worker_"):] if kind.startswith("worker_") else kind
    return (str(chat_id or ""), wid, status)


def _already_woke_recently(key: Optional[tuple]) -> bool:
    if not key:
        return False
    now = time.time()
    with _recent_wakes_lock:
        cutoff = now - WAKE_DEDUPE_SECONDS
        for stale in [k for k, ts in _recent_wakes.items() if ts < cutoff]:
            _recent_wakes.pop(stale, None)
        if key in _recent_wakes:
            return True
        _recent_wakes[key] = now
    return False


AGY_WAKE_COOLDOWN_SECONDS = float(os.environ.get("SUBWAY_AGY_WAKE_COOLDOWN", "5.0"))
_last_agy_wake: Dict[str, float] = {}
last_agy_wake_lock = threading.Lock()


def agy_wake_allowed(chat_id: str, now: Optional[float] = None) -> bool:
    """At most one real Antigravity turn per chat per cooldown.

    A wake starts a turn, that turn can spawn workers, and their completions wake again.
    Without this a busy chain would drive an unbounded loop of paid turns.
    """
    now = time.time() if now is None else now
    with last_agy_wake_lock:
        previous = _last_agy_wake.get(chat_id, 0.0)
        if previous and now - previous < AGY_WAKE_COOLDOWN_SECONDS:
            return False
        _last_agy_wake[chat_id] = now
        return True


AGY_SUMMARIES_DB = os.path.expanduser("~/.gemini/antigravity/conversation_summaries.db")
AGY_DAEMON_DIR = os.path.expanduser("~/.gemini/antigravity/daemon")
_AGY_CID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def agy_conversation_known(cid: str, db_path: Optional[str] = None) -> bool:
    """True when this id is an Antigravity conversation id.

    A worker launched from an Antigravity chat records `launched_by` as the conversation
    UUID itself (80 of ~190 worker records here), not `agy-<pid>`. Recognising the UUID is
    what makes a per-event wake fire at all for the common case.
    """
    cid = (cid or "").strip().lower()
    if not _AGY_CID_RE.match(cid):
        return False
    path = db_path if db_path is not None else AGY_SUMMARIES_DB
    if not path or not os.path.exists(path):
        return False
    for uri in (f"file:{path}?mode=ro", f"file:{path}?immutable=1"):
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5)
            try:
                return bool(conn.execute(
                    "SELECT 1 FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                    (cid,)).fetchone())
            finally:
                conn.close()
        except Exception:
            continue
    return False


def is_agy_chat_id(chat_id: str, db_path: Optional[str] = None) -> bool:
    """Is this chat an Antigravity chat we can wake with `agy --conversation`?"""
    t = (chat_id or "").strip().lstrip("@")
    if not t:
        return False
    if t.startswith("agy-") or "antigravity" in t.lower():
        return True
    return agy_conversation_known(t, db_path=db_path)


def resolve_agy_conversation(project_dir: str = "", db_path: Optional[str] = None, allow_busy: bool = False) -> str:
    """Best conversation id for a project, or "" when there is nothing safe to resume.

    There is no pid->conversation mapping in Antigravity's data, so this picks the most
    recently modified conversation for that workspace. Rows whose source is the CLI are
    Subway's own worker conversations: they are skipped when any non-CLI row exists in the
    same workspace, otherwise a wake would resume a worker instead of the user's chat.
    When allow_busy is True (e.g. for ConnectRPC wakes), active turns are not filtered out.
    """
    # rules, in order:
    #  1. path = <HOME>/.gemini/antigravity/conversation_summaries.db ; if missing return ""
    #  2. select conversation_id, workspace_uris, source, not_fully_idle, last_modified_time
    #  3. if project_dir: keep rows whose workspace_uris contains project_dir, else keep all
    #  4. drop rows where not_fully_idle is truthy (a turn is already running) unless allow_busy is True
    #  5. prefer rows whose source is NULL/empty; if none, fall back to CLI rows
    #  6. order by the max of last_modified_time (text ISO sorts correctly) desc, take 1
    #  7. any exception -> return "" (never raise)
    try:
        path = db_path if db_path is not None else AGY_SUMMARIES_DB
        if not path or not os.path.exists(path):
            return ""

        rows = None
        for uri in (f"file:{path}?mode=ro", f"file:{path}?immutable=1"):
            try:
                conn = sqlite3.connect(uri, uri=True, timeout=5)
                try:
                    rows = conn.execute(
                        "SELECT conversation_id, workspace_uris, source, not_fully_idle, last_modified_time "
                        "FROM conversation_summaries"
                    ).fetchall()
                    break
                finally:
                    conn.close()
            except Exception:
                continue

        if not rows:
            return ""

        # 3. if project_dir: keep rows whose workspace_uris contains project_dir, else keep all
        # Bound the match: '/x/subway-context' must not match '/x/subway-context-refactor'.
        if project_dir:
            p_strip = project_dir.rstrip("/")
            matched = []
            for r in rows:
                ws_str = str(r[1] or "")
                if not p_strip:
                    continue
                if f'{p_strip}"' in ws_str or f"{p_strip}/" in ws_str:
                    matched.append(r)
            rows = matched

        if not rows:
            return ""

        # 4. drop rows where not_fully_idle is truthy (a turn is already running) unless allow_busy is True
        if not allow_busy:
            def _is_busy(val: Any) -> bool:
                if not val:
                    return False
                if isinstance(val, (int, float)):
                    return val != 0
                if isinstance(val, str):
                    return val.strip().lower() not in ("", "0", "false", "null")
                return bool(val)

            rows = [r for r in rows if not _is_busy(r[3])]
            if not rows:
                return ""

        # 5. prefer rows whose source is NULL/empty; if none, fall back to CLI rows
        gui_rows = [r for r in rows if not (r[2] and str(r[2]).strip())]
        if gui_rows:
            rows = gui_rows

        # 6. order by the max of last_modified_time (text ISO sorts correctly) desc, take 1
        best = max(rows, key=lambda r: str(r[4] or ""))
        return str(best[0] or "").strip()
    except Exception:
        return ""


def agy_conversation_id() -> str:
    """`agy --conversation` needs a conversation UUID.

    A woken Antigravity chat is keyed `agy-<pid>` (a window id), so the spool key is never
    a valid argument here. Only an explicit ANTIGRAVITY_CONVERSATION_ID can be used.
    """
    return os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()


def antigravity_resume(message: str, chat_id: str, project_dir: str = "") -> bool:
    """Wake an Antigravity chat with a real headless turn, the way a user message would.

    `agy --print` with `--conversation`/`--continue` appends a USER_INPUT turn to the
    stored conversation and runs the model on it. Verified on this station: the turn
    lands in brain/<cid>/.system_generated/logs/transcript.jsonl as
    USER_INPUT -> SYSTEM_MESSAGE -> PLANNER_RESPONSE.

    Deliberately not `--output-format stream-json`: that form requires --input-format.
    """
    try:
        import binary_discovery
        agy = binary_discovery.find_agy_binary()
    except Exception:
        return False
    if not agy:
        return False
    import subprocess as _sp
    if (os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("_SUBWAY_SANDBOX_INITIALIZED")) and _sp.Popen is _REAL_POPEN:
        # Under pytest/unittest sandbox this would start a real, paid Antigravity turn (or spawn
        # the sandbox stub_agent.sh and drain the spool). Tests that exercise this path mock
        # subprocess.Popen; anything else is refused.
        return False
    try:
        from providers import lines as _pl
        _settings = _pl._agy_headless_settings()
    except Exception:
        _settings = json.dumps({"permissions": {"allow": ["mcp(subway/*)"]}})
    cmd = [agy, "--print", message, "--output-format", "json", "--print-timeout", "0", "--settings", _settings]
    # A chat id that already IS a conversation id needs no guessing at all.
    cid = chat_id.strip().lstrip("@") if agy_conversation_known(chat_id) else ""
    cid = cid or agy_conversation_id() or resolve_agy_conversation(project_dir)
    if cid:
        cmd += ["--conversation", cid]
    else:
        # No UUID for this window, so resume the most recently active conversation.
        cmd += ["--continue"]
    try:
        import subprocess
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except Exception:
        return False


def agy_window_registered(pid: int) -> bool:
    """True when an Antigravity window has published a heartbeat for this pid."""
    try:
        path_ = os.path.join(_s.SUBWAY_DIR, "agy_windows", f"{int(pid)}.json")
        if not os.path.exists(path_):
            return False
        age = time.time() - os.path.getmtime(path_)
        return age < 120  # the extension rewrites it every second
    except (OSError, ValueError):
        return False


_AGY_WIN_PID_RE = re.compile(r"^agy-(\d+)$")


def agy_window_pid(chat_id: str) -> Optional[int]:
    """`agy-<pid>` names a GUI window directly; a UUID conversation id is resolved to a
    window through the ~/.subway/agy_windows/*.json registry (pid, app, workspace,
    updated_at), preferring the newest window whose workspace matches the cwd. B4."""
    clean = str(chat_id or "").strip().lstrip("@")
    m = _AGY_WIN_PID_RE.match(clean)
    if m:
        return int(m.group(1))
    # A UUID is only an Antigravity window target when Antigravity knows the conversation;
    # Claude session ids are UUIDs too, and treating them as Antigravity opened the
    # Antigravity agent chat for a Claude chat's worker events.
    if not _AGY_CID_RE.match(clean) or not agy_conversation_known(clean):
        return None
    try:
        reg = os.path.join(_s.SUBWAY_DIR, "agy_windows")
        files = sorted(glob.glob(os.path.join(reg, "*.json")),
                       key=lambda p: os.path.getmtime(p), reverse=True)
    except Exception:
        return None
    try:
        cwd = os.path.normpath(os.getcwd()).lower()
    except Exception:
        cwd = ""
    for path in files:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            continue
        pid = int(data.get("pid") or 0)
        if pid <= 0:
            continue
        workspaces = data.get("workspace") or []
        hit = any(os.path.normpath(str(w)).lower() and cwd and os.path.normpath(str(w)).lower() in cwd
                  or (cwd and cwd in os.path.normpath(str(w)).lower())
                  for w in workspaces if isinstance(w, str))
        if hit:
            return pid  # newest window whose workspace matches cwd
    return None  # no fallback to an unrelated window


def agy_gui_wake(chat_id: str, text: str) -> bool:
    """Spool text for the Antigravity GUI extension, which calls the app's chat command.

    `agy --print --conversation` writes to ~/.gemini/antigravity-cli/brain, a different
    store from the GUI's ~/.gemini/antigravity/brain, so the CLI cannot reach a GUI chat.
    The GUI can only be reached from inside itself, via
    antigravity.sendPromptToAgentPanel; the extension watches this spool and calls it.
    """
    pid = agy_window_pid(chat_id)
    if not pid or not str(text or "").strip():
        return False
    # Only spool when a window has actually registered. Otherwise the extension is not
    # running (not installed, not reloaded, or the window closed), nothing would read the
    # file, and claiming delivery would be the same silent lie this path replaced.
    if not agy_window_registered(pid):
        return False
    try:
        directory = os.path.join(_s.SUBWAY_DIR, "agy_wake")
        os.makedirs(directory, exist_ok=True)
        path_ = os.path.join(directory, f"{pid}-events.jsonl")
        with open(path_, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"text": str(text), "at": time.time()}) + "\n")
        return True
    except OSError:
        return False


def antigravity_connectrpc_wake(
    chat_id: str,
    message: str,
    project_dir: str = "",
    daemon_dir: Optional[str] = None,
    sender_id: str = "subway",
    *,
    require_running: bool = False,
) -> bool:
    """Wake an Antigravity chat via the local language server daemon ConnectRPC endpoint.

    Pushes directly into CascadeState.PendingAgentMessages via SendAgentMessage, triggering
    a native reactive wake without fake keystrokes or CLI trajectory mismatches.
    When ``require_running=True``, only sends to a hub where ``cid`` is currently
    ``CASCADE_RUN_STATUS_RUNNING`` (on IDLE/dormant conversations, SendAgentMessage
    returns HTTP 200 without starting a turn, so callers should fall back to headless
    ``agy --conversation <cid> --print``).
    """
    clean = (chat_id or "").strip().lstrip("@")
    cid = clean if _AGY_CID_RE.match(clean) and agy_conversation_known(clean) else ""
    if not cid and _AGY_CID_RE.match(clean):
        cid = clean
    if not cid:
        cid = agy_conversation_id()
    if not cid and project_dir:
        cid = resolve_agy_conversation(project_dir, allow_busy=True)
    if not cid and chat_id:
        with contextlib.suppress(Exception):
            hit = _s.resolve(chat_id)
            if hit and hit.get("source") == "antigravity":
                candidate = str(hit.get("id") or "").strip()
                if _AGY_CID_RE.match(candidate):
                    cid = candidate
    if not cid:
        cid = resolve_agy_conversation(os.getcwd(), allow_busy=True)
    if not cid or not _AGY_CID_RE.match(cid):
        return False

    ddir = daemon_dir if daemon_dir is not None else AGY_DAEMON_DIR
    hubs = _s._agy_hubs(daemon_dir=ddir)
    if not hubs:
        return False

    target_pid = agy_window_pid(chat_id)
    if target_pid:
        hubs.sort(key=lambda h: 0 if int(h.get("pid") or 0) == target_pid else 1)

    for hub in hubs:
        if require_running:
            try:
                res = _s._agy_rpc(hub, "GetAllCascadeTrajectories", data={}, timeout=1.5)
                sums = (res or {}).get("trajectorySummaries") or {}
                st = (sums.get(cid) or {}).get("status")
                if st != "CASCADE_RUN_STATUS_RUNNING":
                    continue
            except Exception:
                continue
        try:
            _s._agy_rpc(
                hub,
                "SendAgentMessage",
                data={
                    "recipient": cid,
                    "senderId": sender_id,
                    "content": message,
                },
                timeout=3.0,
            )
            return True
        except Exception:
            continue
    return False


def _antigravity_ade_env_hub() -> Optional[Dict[str, Any]]:
    """Build a ConnectRPC hub from ADE-injected env, or None.

    Antigravity.app (ADE) exposes its local language server to active chats via
    ANTIGRAVITY_LS_ADDRESS (host:port, loopback) + ANTIGRAVITY_CSRF_TOKEN.
    """
    ls_address = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf_token = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not ls_address or not csrf_token:
        return None
    addr = ls_address
    for prefix in ("http://", "https://"):
        if addr.lower().startswith(prefix):
            addr = addr[len(prefix):]
    addr = addr.rstrip("/")
    host, _, port = addr.rpartition(":")
    if not port:
        # Bare port number (no host) or bare host; require a numeric port for `_agy_rpc`.
        port = addr
        host = ""
    try:
        port_num = int(port)
    except (TypeError, ValueError):
        return None
    if port_num <= 0:
        return None
    return {
        "httpPort": port_num,
        "csrfToken": csrf_token,
        "pid": os.getpid(),
        "_host": (host or "127.0.0.1"),
    }


def _agy_hubs_owning(hubs: List[Dict[str, Any]], cid: str) -> List[Dict[str, Any]]:
    """Hubs whose language server knows this conversation (GetCascadeTrajectory answers)."""
    out = []
    for hub in hubs:
        with contextlib.suppress(Exception):
            if (_s._agy_rpc(hub, "GetCascadeTrajectory", data={"cascadeId": cid}, timeout=5.0) or {}).get("trajectory"):
                out.append(hub)
    return out


def _agy_cascade_model(hub: Dict[str, Any], cid: str) -> str:
    """The model this conversation last ran on (if still valid on this hub), else the hub's default."""
    valid_models: set[str] = set()
    default_model = ""
    with contextlib.suppress(Exception):
        cfg = _s._agy_rpc(hub, "GetCascadeModelConfigData", data={}, timeout=5.0) or {}
        for entry in (cfg.get("clientModelConfigs") or []):
            if isinstance(entry, dict):
                m = ((entry.get("modelOrAlias") or {}).get("model") or "").strip()
                if m:
                    valid_models.add(m)
        dm = ((cfg.get("defaultOverrideModelConfig") or {}).get("modelOrAlias") or {}).get("model")
        if dm:
            default_model = str(dm).strip()
            valid_models.add(default_model)
    with contextlib.suppress(Exception):
        steps = ((_s._agy_rpc(hub, "GetCascadeTrajectory", data={"cascadeId": cid}, timeout=5.0)
                  or {}).get("trajectory") or {}).get("steps") or []
        found = re.findall(r'"(?:generatorModel|planModel)":\s*"([A-Z0-9_]+)"', json.dumps(steps))
        for cand in reversed(found):
            if not valid_models or cand in valid_models:
                return cand
    return default_model


def antigravity_ade_wake(chat_id: str, text: str, project_dir: str = "", *, require_running_fallback: bool = False) -> bool:
    """Wake the active Antigravity ADE (Antigravity.app) chat via its local daemon.

    Checks ADE-injected ANTIGRAVITY_LS_ADDRESS + ANTIGRAVITY_CSRF_TOKEN, plus
    hub_*.json discovery files under ~/.gemini/antigravity/daemon/ if present,
    then sends ConnectRPC `SendUserCascadeMessage` on the ADE daemon. Falls back
    to `antigravity_connectrpc_wake` (SendAgentMessage). Never raises.
    """
    clean_text = str(text or "").strip()
    if not clean_text:
        return False

    clean_chat = str(chat_id or "").strip().lstrip("@")
    daemon_dir = (os.environ.get("ANTIGRAVITY_DAEMON_DIR") or "").strip() or AGY_DAEMON_DIR

    hubs: List[Dict[str, Any]] = []
    env_hub = _antigravity_ade_env_hub()
    if env_hub is not None:
        hubs.append(env_hub)
    with contextlib.suppress(Exception):
        hubs.extend(_s._agy_hubs(daemon_dir=daemon_dir))
    if not hubs:
        return False

    # Best-effort conversation (cascade) id; active-chat send does not require it.
    cid = clean_chat if _AGY_CID_RE.match(clean_chat) else ""
    if not cid:
        with contextlib.suppress(Exception):
            cid = agy_conversation_id() or ""
    if not cid and project_dir:
        with contextlib.suppress(Exception):
            cid = resolve_agy_conversation(project_dir, allow_busy=True) or ""
    if not _AGY_CID_RE.match(cid):
        cid = ""

    # Measured on ls 2.38.0: the server reads items[].text (a "content" field arrives as an
    # empty input) and refuses to run without a model, so name one: the conversation's own.
    if cid:
        for hub in _agy_hubs_owning(hubs, cid):
            model = _agy_cascade_model(hub, cid)
            data: Dict[str, Any] = {"cascadeId": cid, "items": [{"text": clean_text}]}
            if model:
                data["cascadeConfig"] = {"plannerConfig": {"requestedModel": {"model": model}}}
            try:
                _s._agy_rpc(hub, "SendUserCascadeMessage", data=data, timeout=5.0)
                return True
            except Exception:
                continue

    try:
        return antigravity_connectrpc_wake(
            chat_id,
            clean_text,
            project_dir=project_dir,
            daemon_dir=daemon_dir,
            require_running=require_running_fallback,
        )
    except Exception:
        return False


def devin_cli_resume(sid: str, text: str) -> bool:
    """Resume a Devin session with prompt text: devin -r <sid> -p <text>."""
    clean_sid = str(sid or "").strip()
    clean_text = str(text or "").strip()
    if not clean_sid or not clean_text:
        return False
    try:
        import binary_discovery
        devin_bin = None
        for attr in ("find_devin_binary", "find_devin", "devin_binary"):
            fn = getattr(binary_discovery, attr, None)
            if callable(fn):
                devin_bin = fn()
                if devin_bin:
                    break
        if not devin_bin:
            import shutil
            devin_bin = shutil.which("devin")
    except Exception:
        return False
    if not devin_bin:
        return False
    cmd = [devin_bin, "-r", clean_sid, "-p", clean_text]
    try:
        import subprocess
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception:
        return False


_GUI_HOST_SPOOLS = {"devin": "devin_wake", "cursor": "cursor_wake"}
_GUI_WIN_RE = re.compile(r"^(devin|cursor)-(\d+)$")


def _window_alive(pid: int) -> bool:
    """A heartbeat can be up to 120s old after its window closed; the pid settles it."""
    try:
        from workers.records import _pid_alive
    except Exception:
        return True
    return _pid_alive(int(pid))


def gui_window_pid(host: str, chat_id: str = "") -> Optional[int]:
    """The registered editor window for an editor-fork host. `<host>-<pid>` names a window
    directly; otherwise the newest live window (heartbeat under 120s) whose app name
    contains the host. The registry is the one the editor extension writes for every fork."""
    m = _GUI_WIN_RE.match(str(chat_id or "").strip().lstrip("@"))
    if m and m.group(1) == host:
        pid = int(m.group(2))
        return pid if agy_window_registered(pid) and _window_alive(pid) else None
    try:
        files = sorted(glob.glob(os.path.join(_s.SUBWAY_DIR, "agy_windows", "*.json")),
                       key=os.path.getmtime, reverse=True)
    except OSError:
        return None
    bare: Optional[int] = None
    for path_ in files:
        try:
            if time.time() - os.path.getmtime(path_) >= 120:
                break  # sorted newest first: everything after is stale too
            with open(path_, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        pid = int(data.get("pid") or 0)
        if host in str(data.get("app") or "").lower() and pid > 0 and _window_alive(pid):
            if data.get("workspace"):
                return pid  # a window with a folder open has a chat panel to land in
            bare = bare or pid  # a folderless host may have no window at all
    return bare


def gui_host_wake(host: str, chat_id: str, text: str) -> bool:
    """Spool text for an editor-fork window; the editor extension in that window drains
    ~/.subway/<host>_wake/<pid>-events.jsonl into the host's own chat command."""
    clean_text = str(text or "").strip()
    spool = _GUI_HOST_SPOOLS.get(host)
    pid = gui_window_pid(host, chat_id) if spool and clean_text else None
    if not pid:
        return False  # no live window: nothing would read the file, so do not claim delivery
    try:
        directory = os.path.join(_s.SUBWAY_DIR, spool)
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, f"{pid}-events.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"text": clean_text, "chat_id": str(chat_id or ""), "at": time.time()}) + "\n")
        return True
    except (OSError, ValueError):
        return False


def devin_desktop_session(chat_id: str) -> bool:
    """True when the id is a Devin desktop (app) session rather than a CLI one."""
    clean = str(chat_id or "").strip().lstrip("@")
    if not re.fullmatch(r"[0-9a-f]{40}", clean):
        return False
    try:
        from chat_readers.devin import _devin_dir
        return os.path.exists(os.path.join(_devin_dir(), "acp-messages", f"{clean}.db"))
    except Exception:
        return False


def gui_host_for(chat_id: str) -> str:
    """Which editor-fork host a wake target belongs to, or "". Cursor is only reached by an
    explicit `cursor-<pid>` target: its extension command opens a new chat per send, so an
    existing Cursor conversation id is never woken this way."""
    clean = str(chat_id or "").strip().lstrip("@")
    m = _GUI_WIN_RE.match(clean)
    if m:
        return m.group(1)
    return "devin" if devin_desktop_session(clean) else ""


def devin_gui_wake(chat_id: str, text: str) -> bool:
    return gui_host_wake("devin", chat_id, text)


def cursor_deeplink_wake(text: str) -> bool:
    """Open Cursor prompt deeplink: open cursor://anysphere.cursor-deeplink/prompt?text=..."""
    clean_text = str(text or "").strip()
    if not clean_text:
        return False
    try:
        import urllib.parse
        import shutil
        import subprocess
        encoded = urllib.parse.quote(clean_text)
        uri = f"cursor://anysphere.cursor-deeplink/prompt?text={encoded}"
        open_bin = shutil.which("open") or shutil.which("xdg-open")
        if not open_bin:
            return False
        subprocess.Popen(
            [open_bin, uri],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception:
        return False


def cursor_gui_wake(chat_id: str, text: str) -> bool:
    return gui_host_wake("cursor", chat_id, text)


# Event categorization mapping
WAKE_EVENT_KINDS = {
    "iteration_done": "success",
    "worker_done": "success",
    "worker_failed": "failure",
    "worker_stopped": "failure",
    "worker_timed_out": "failure",
    "worker_budget_stopped": "failure",
    "iteration_round": "progress",
    "worker_milestone": "progress",
    "milestone": "progress",
    "permission": "permission",
    "permission_request": "permission",
    "worker_permission": "permission",
    "approval_needed": "approval",
}

WAKE_POLICIES = ("all", "outcomes", "failures", "off")

WAKE_EVENT_RULES = {
    "worker_ended":      {"wake": True,  "actions": ["open", "review", "dismiss"]},
    "worker_failed":     {"wake": True,  "actions": ["review", "rebrief", "dismiss"]},
    "budget_stopped":    {"wake": True,  "actions": ["review", "rebrief", "dismiss"]},
    "permission_needed": {"wake": True,  "actions": ["allow", "deny", "open_hud"]},
    "approval_needed":   {"wake": True,  "actions": ["approve", "reject"]},
    "mail_fired":        {"wake": True,  "actions": ["open"]},
    "minor":             {"wake": False, "actions": []},
}
LOCKED_RULES = {"permission_needed"}  # never overridable: the user always decides


def rule_key_for(kind: str, status: str = "") -> str:
    """Map an event kind/status to a WAKE_EVENT_RULES key."""
    k = str(kind or "").strip().lower()
    s = str(status or "").strip().lower()
    if "approval" in k:
        return "approval_needed"
    if "permission" in k:
        return "permission_needed"
    if "budget" in k or "budget" in s:
        return "budget_stopped"
    if "composer_mail" in k or "mail" in k:
        return "mail_fired"
    category = classify_wake_event(k)
    if "error" in k or category == "failure":
        return "worker_failed"
    if category == "success" or "complet" in k:
        return "worker_ended"
    if category == "permission":
        return "permission_needed"
    if "composer_mail" in k or "mail" in k:
        return "mail_fired"
    return "minor"


def resolve_wake_rule(kind: str, status: str = "", provider: str = "",
                      thread_id: str = "", config: Optional[Dict[str, Any]] = None,
                      thread_settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Resolve a wake rule with precedence: thread > provider > universal > default.

    Partial overrides merge key-by-key over the previous level.
    """
    key = rule_key_for(kind, status)
    if key in LOCKED_RULES:
        rule: Dict[str, Any] = dict(WAKE_EVENT_RULES[key])
        rule.update({"key": key, "source": "default"})
        return rule
    rule = dict(WAKE_EVENT_RULES[key])
    source = "default"

    def _merge(overlay: Any, level: str) -> None:
        nonlocal rule, source
        if isinstance(overlay, dict):
            changed = False
            for kk, vv in overlay.items():
                if kk in ("wake", "actions"):
                    rule[kk] = vv
                    changed = True
            if changed:
                source = level

    if config is None:
        try:
            config = _s._load_json("config.json")
        except Exception:
            config = {}
    if isinstance(config, dict):
        wr = config.get("wake_rules")
        if isinstance(wr, dict):
            _merge(wr.get(key), "universal")
        wbp = config.get("wake_rules_by_provider")
        if isinstance(wbp, dict) and provider:
            prov = wbp.get(str(provider))
            if isinstance(prov, dict):
                _merge(prov.get(key), "provider")

    if thread_id and thread_settings is None:
        try:
            from threads.state import get_thread_settings
            thread_settings = get_thread_settings(thread_id)
        except Exception:
            thread_settings = None
    if isinstance(thread_settings, dict):
        twr = thread_settings.get("wake_rules")
        if isinstance(twr, dict):
            _merge(twr.get(key), "thread")

    rule["key"] = key
    rule["source"] = source
    return rule


_WAKE_OUTCOME_KINDS = {
    "worker_completed": "success",
    "worker_ended": "success",
    "worker_failed": "failure",
    "worker_stopped": "failure",
    "worker_timed_out": "failure",
    "worker_budget_stopped": "failure",
}


def classify_wake_event(kind: str) -> str:
    k = str(kind or "").strip().lower()
    if "permission" in k:
        return "permission"
    if k in _WAKE_OUTCOME_KINDS:
        return _WAKE_OUTCOME_KINDS[k]
    return WAKE_EVENT_KINDS.get(k, "progress")


def should_wake_for_policy(policy: str, category: str) -> bool:
    pol = str(policy or "all").strip().lower()
    if pol not in WAKE_POLICIES:
        pol = "all"
    if category == "permission":
        return True
    if pol == "all":
        return True
    if pol == "outcomes":
        return category in ("success", "failure")
    if pol == "failures":
        return category == "failure"
    if pol == "off":
        return False
    return True


def get_wake_policy(chat_id: str = "", config: Optional[Dict[str, Any]] = None) -> str:
    # Per-chat override in thread_settings.json -> config.json key wake_events -> "all"
    if chat_id:
        try:
            ts = _s._load_json("thread_settings.json")
            if isinstance(ts, dict):
                chat_entry = ts.get(chat_id)
                if isinstance(chat_entry, dict):
                    val = chat_entry.get("wake_events")
                    if val and str(val).strip().lower() in WAKE_POLICIES:
                        return str(val).strip().lower()
        except Exception:
            pass
    if config is not None and isinstance(config, dict):
        val = config.get("wake_events")
        if val and str(val).strip().lower() in WAKE_POLICIES:
            return str(val).strip().lower()
    try:
        cfg = _s._load_json("config.json")
        if isinstance(cfg, dict):
            val = cfg.get("wake_events")
            if val and str(val).strip().lower() in WAKE_POLICIES:
                return str(val).strip().lower()
    except Exception:
        pass
    return "all"


def wake_chat(chat_id: str, event: WakeEvent, config: Optional[Dict[str, Any]] = None, project_dir: str = "") -> Dict[str, Any]:
    key = _wake_dedupe_key(chat_id, event)
    if _already_woke_recently(key):
        # Same worker, same status, already delivered: say so rather than waking twice.
        return {"ok": True, "deduped": True, "spooled": False, "delivered": False, "method": "dedupe"}

    policy = get_wake_policy(chat_id, config)
    category = classify_wake_event(getattr(event, "kind", ""))
    if not should_wake_for_policy(policy, category):
        return {"ok": False, "chat_id": chat_id, "spooled": False, "delivered": False, "method": "policy_filtered", "dispatch": {}}

    # Rule layer: fine-grained wake/actions overrides, threaded into notification data
    # so adapters can render action buttons. The policy gate above stays the kill switch.
    rule = resolve_wake_rule(getattr(event, "kind", ""), getattr(event, "status", ""),
                             getattr(event, "provider", ""), chat_id, config=config)

    # An earlier throttled wake may have left events spooled; the pending count is
    # read before this event is enqueued so the suffix reports only earlier events.
    pending_before = wake_spool_depth(chat_id)
    spooled = wake_spool_enqueue(chat_id, event)
    if not rule["wake"]:
        # Quiet event: it is spooled for the next woken turn, but do not wake anyone now.
        return {"ok": False, "chat_id": chat_id, "spooled": spooled, "delivered": False,
                "method": "policy_filtered", "reason": "rule", "dispatch": {}}
    message_for_agy = event.text or f"Worker {event.worker_id} event: {event.kind}"
    gui_woken = agy_gui_wake(chat_id, message_for_agy) if agy_window_pid(chat_id) else False

    cfg = config
    if cfg is None:
        try:
            cfg = _s._load_json("config.json") if hasattr(_s, "_load_json") else {}
        except Exception:
            cfg = {}

    title = f"Subway: {event.kind.replace('_', ' ').title()}"
    message = event.text or f"Worker {event.worker_id} event: {event.kind}"
    if pending_before:
        message = f"{message} (+{pending_before} earlier event(s) queued while this chat was throttled)"
    event_dict: Dict[str, Any] = asdict(event)
    event_dict["chat_id"] = chat_id
    event_dict["rule_key"] = rule["key"]
    event_dict["actions"] = list(rule["actions"])
    event_dict["rule_source"] = rule["source"]

    event_thread_id = getattr(event, "thread_id", "") or (
        str(event.data.get("thread_id") or event.data.get("thread") or "")
        if isinstance(getattr(event, "data", None), dict)
        else ""
    )
    wake_push_enqueue(
        chat_id,
        message,
        kind=getattr(event, "kind", ""),
        worker_id=getattr(event, "worker_id", ""),
        thread_id=event_thread_id,
    )

    dispatch_res: Dict[str, bool] = {}
    try:
        from notify_driver import dispatch_notification
        dispatch_res = dispatch_notification(
            title=title,
            message=message,
            kind=event.kind,
            data=event_dict,
            config=cfg
        )
    except Exception:
        pass

    delivered = any(v for k, v in dispatch_res.items() if k != "deduped")
    method = "spool_and_notify"
    if gui_woken:
        delivered = True
        method = "spool_and_notify+agy_gui"

    if chat_id:
        target = chat_id.strip()
        if target.startswith("@claude") or "claude" in target.lower():
            # Never spawn `claude -p`: it starts a separate headless session that does not reach this
            # chat and spends the user's Claude budget. The event is spooled and notified above; the
            # chat sees it through its hook or session monitor (a channel push replaces this later).
            method = "claude_spooled"
        elif gui_host_for(target):
            if gui_host_wake(gui_host_for(target), target, f"[SUBWAY EVENT] {message}"):
                delivered = True
                method = f"{gui_host_for(target)}_gui"
            else:
                method = f"{gui_host_for(target)}_gui_failed"
        elif agy_window_pid(target) and gui_woken:
            # A GUI window: the extension delivers it to the agent panel. Do not also run
            # `agy --print --conversation` — that writes to the CLI store, and a GUI
            # conversation id is not a trajectory there ("trajectory not found").
            method = "agy_gui"
        elif is_agy_chat_id(target) or agy_window_pid(target):
            if not agy_wake_allowed(chat_id):
                # Event is already spooled above; it is not lost, just not another paid turn.
                method = "antigravity_throttled"
            elif antigravity_connectrpc_wake(chat_id, f"[SUBWAY EVENT] {message}", project_dir=project_dir, daemon_dir=AGY_DAEMON_DIR):
                delivered = True
                method = "antigravity_connectrpc"
            elif antigravity_ade_wake(chat_id, f"[SUBWAY EVENT] {message}", project_dir=project_dir):
                delivered = True
                method = "antigravity_ade"
            elif antigravity_resume(f"[SUBWAY EVENT] {message}", chat_id, project_dir=project_dir):
                delivered = True
                method = "antigravity_resume"
            else:
                # No agy binary, or the spawn failed. Say so instead of leaving it looking
                # like a plain notification, so a broken path is visible rather than silent.
                method = "antigravity_failed"

    # The wake is out (push enqueued and/or dispatched); it stands in for everything
    # in the spool, so drain it. Quiet events returned earlier and stay spooled, and so do
    # undelivered events, claude_spooled (consumed by hook/session monitor), and events whose
    # Antigravity wake was throttled or failed: the next wake reports them as
    # "(+N earlier event(s) queued ...)".
    if delivered and method not in ("antigravity_throttled", "antigravity_failed", "claude_spooled"):
        wake_spool_drain(chat_id)

    _emit_wake_manifest(
        chat_id=chat_id,
        kind=getattr(event, "kind", ""),
        worker_id=getattr(event, "worker_id", ""),
        text=str(message),
        thread_id=event_thread_id,
        delivered=bool(delivered),
        delivered_at=time.time() if delivered else None,
    )

    return {
        "chat_id": chat_id,
        "spooled": spooled,
        "delivered": delivered,
        "method": method,
        "dispatch": dispatch_res
    }
