from __future__ import annotations

import contextlib
import importlib
import json
import os
import re
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional

import server as _s

DEBOUNCE_S: float = 20.0
WAKING_S: float = 300.0  # A run being resumed counts as busy this long, so a second wake can't fork the thread.

_LOCK = threading.Lock()
_PENDING: Dict[str, List[str]] = {}
_TIMERS: Dict[str, threading.Timer] = {}


def _pending_file_path() -> str:
    return os.path.join(_s.SUBWAY_DIR, "thread_wake_pending.json")


def _lock_file_path() -> str:
    return os.path.join(_s.SUBWAY_DIR, "thread_wake_pending.lock")


@contextlib.contextmanager
def _file_lock():
    lock_path = _lock_file_path()
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with _LOCK:
        lock_fd = None
        try:
            try:
                import fcntl
                lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o666)
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
            except (ImportError, AttributeError, OSError):
                try:
                    import msvcrt
                    if lock_fd is None:
                        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o666)
                    msvcrt.locking(lock_fd, msvcrt.LK_LOCK, 1)
                except (ImportError, AttributeError, OSError):
                    pass
            yield
        finally:
            if lock_fd is not None:
                try:
                    try:
                        import fcntl
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except (ImportError, AttributeError, OSError):
                        try:
                            import msvcrt
                            msvcrt.locking(lock_fd, msvcrt.LK_UNLCK, 1)
                        except (ImportError, AttributeError, OSError):
                            pass
                finally:
                    os.close(lock_fd)


def _load_pending_locked() -> Dict[str, Dict[str, Any]]:
    path = _pending_file_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_pending_locked(data: Dict[str, Dict[str, Any]]) -> None:
    path = _pending_file_path()
    dir_name = os.path.dirname(path)
    os.makedirs(dir_name, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, prefix="thread_wake_pending_tmp_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            with contextlib.suppress(Exception):
                os.remove(tmp_path)
        raise


def _is_pid_alive(pid: Optional[int]) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _is_waking(meta: Dict[str, Any]) -> bool:
    try:
        return time.time() - float(meta.get("waking_at") or 0) < WAKING_S
    except (TypeError, ValueError):
        return False


def _latest_run(thread_wid: str, meta: Dict[str, Any]):
    """Follow superseded_by to the thread's newest run."""
    for _ in range(50):
        if not meta.get("superseded_by"):
            break
        thread_wid, meta = meta["superseded_by"], _s._load_worker(meta["superseded_by"]) or {}
    return thread_wid, meta


def _park(thread_wid: str, texts: List[str]) -> None:
    """Keep results for a run that is busy: its own end flushes them (flush_if_pending)."""
    if not texts:
        return
    with _file_lock():
        pending = _load_pending_locked()
        entry = pending.setdefault(thread_wid, {"texts": [], "due_at": 0.0, "owner_pid": None})
        entry.setdefault("texts", []).extend(texts)
        entry["owner_pid"] = None
        _save_pending_locked(pending)




def _permission_hold(thread_wid: str, texts: List[str], provider: str, meta: Dict[str, Any]) -> bool:
    '''Ask-mode threads: park results behind a HUD card instead of waking headless.

    A CLI print run has no channel back to the HUD, so the provider default would
    deny the tools or answer on its own. Parking keeps every result until the user
    allows or denies; the allow path re-enters flush_if_pending(approved=True).
    '''
    if not provider or not texts:
        return False
    from providers import lines as provider_lines
    from security import permissions as perms
    project_dir = str(meta.get('project_dir') or meta.get('cwd') or '')
    if not provider_lines._ask_mode_holds(provider, thread_wid, project_dir):
        return False
    _park(thread_wid, texts)
    rid = ''
    for rec in perms._pending_permissions(station=thread_wid):
        if rec.get('kind') == 'thread_wake':
            rid = str(rec.get('id') or '')
            break
    if not rid:
        perms.request_permission(
            {'id': thread_wid, 'role': 'thread', 'provider': provider, 'launched_by': thread_wid,
             'thread_root': thread_wid, 'permission_mode': 'ask', 'project_dir': project_dir},
            'thread_wake',
            detail=f'{provider} wake held in ask mode: {len(texts)} result(s) waiting',
            extra={'kind': 'thread_wake', 'thread_wid': thread_wid,
                   'provider': provider, 'title': 'Wake this thread?'},
        )
    return True


def drop(thread_wid: str) -> int:
    '''Forget parked wake results (the user denied the hold). Never raises.'''
    try:
        with _file_lock():
            pending = _load_pending_locked()
            entry = pending.pop(thread_wid, None)
            _PENDING.pop(thread_wid, None)
            if entry is not None:
                _save_pending_locked(pending)
            return len((entry or {}).get('texts') or [])
    except Exception:
        return 0

STUCK_STREAK = 3  # builders in a row with no edits before the thread pauses and tells its launcher
FRESH_EVERY = 6  # every Nth wake starts a fresh chat primed with the digest, so context stays bounded


def _thread_keys(thread_wid, meta):
    return [k for k in (meta.get("spawned_thread"), thread_wid, meta.get("conversation")) if k]


def _digest(thread_wid, meta) -> str:
    """The thread's task board, not its transcript: what a resumed run needs, bounded."""
    try:
        from threads import tasks as thread_tasks
        tasks = thread_tasks.list_(thread=set(_thread_keys(thread_wid, meta)))
    except Exception:
        tasks = []
    open_ = [t for t in tasks if t.get("status") not in ("done", "dropped")][:15]
    done = [t for t in tasks if t.get("status") == "done"][-10:]
    goal = str(meta.get("thread_goal") or meta.get("prompt") or "")[:1200]
    lines = ["[THREAD STATE]", f"Goal: {goal}", "Open:"]
    lines += [f"- [{t.get('status')}] {t.get('title')} ({t.get('id')})" for t in open_] or ["- none"]
    lines += ["Done:"] + ([f"- {t.get('title')}" for t in done] or ["- none"])
    lines.append("Keep this board current with task(action=\"add\"/\"update\"): it is all the next wake will see.")
    lines.append("Steps that depend on each other or merge results: one spin(topology=, nodes=, links=) call, not spin_worker after spin_worker.")
    return "\n".join(lines)[:4000]


def is_thread(meta: Dict[str, Any]) -> bool:
    if not isinstance(meta, dict):
        return False
    if meta.get("spawned_thread"):
        return True
    if meta.get("thread_kind") in ("sub-workers", "independent", "fork"):
        return True
    wid = str(meta.get("worker_id") or meta.get("id") or "")
    if wid:
        with contextlib.suppress(Exception):
            from threads import spawn as spawn_thread
            reg = spawn_thread.registry()
            if isinstance(reg, dict):
                for v in reg.values():
                    if isinstance(v, dict) and v.get("worker_id") == wid:
                        return True
                    elif isinstance(v, str) and v == wid:
                        return True
    return False


def queue(thread_wid: str, child_wid: str, text: str, status: str) -> None:
    try:
        import hud_server.settings_api as settings_api
        from core import settings_layers as _settings_layers
        _eff = _settings_layers.effective("thread_wake", thread_wid)
        mode = _eff["value"] if _eff["value"] is not None else settings_api.value("thread_wake")
    except Exception:
        mode = "auto"
    if mode == "off":
        return

    # A child of an earlier run wakes the thread's latest run, never a duplicate.
    thread_wid, meta = _latest_run(thread_wid, _s._load_worker(thread_wid) or {})
    if not is_thread(meta):
        return
    tid_m = str(meta.get("thread_id") or "")
    if tid_m and importlib.import_module("threads.spawn").is_closed(tid_m):
        return
    with contextlib.suppress(Exception):  # N6: one native record per thread (plan/thread-wake-design.md line 10)
        from threads import spawn as spawn_thread
        _root = str(meta.get("thread_root") or "")
        _tid = str(meta.get("thread_id") or "") or spawn_thread.adopt_chain(_root if _root.startswith("worker_") else thread_wid)
        if _tid:
            if spawn_thread.is_closed(_tid):
                return
            if spawn_thread.inbox_put(_tid, text, child_wid):
                queue_thread(_tid)
            return

    now = time.time()
    should_start_timer = False

    with _file_lock():
        pending = _load_pending_locked()
        entry = pending.get(thread_wid)
        if entry is None:
            entry = {"texts": [], "due_at": 0.0, "owner_pid": None}
            pending[thread_wid] = entry

        entry.setdefault("texts", []).append(text)
        _PENDING[thread_wid] = entry["texts"]

        current_status = str(meta.get("status") or "")
        active_states = getattr(_s, "ACTIVE_WORKER_STATES", {"running", "starting", "claimed", "assigned", "active"})
        if current_status in active_states or _is_waking(meta):
            _save_pending_locked(pending)
            return

        owner_pid = entry.get("owner_pid")
        if not _is_pid_alive(owner_pid):
            entry["owner_pid"] = os.getpid()
            entry["due_at"] = now + DEBOUNCE_S
            should_start_timer = True

        _save_pending_locked(pending)

    if should_start_timer:
        old_timer = _TIMERS.pop(thread_wid, None)
        if old_timer is not None:
            old_timer.cancel()
        delay = max(0.0, entry["due_at"] - time.time())
        timer = threading.Timer(delay, _on_timer, args=[thread_wid])
        timer.daemon = False
        _TIMERS[thread_wid] = timer
        timer.start()


def join_timers() -> None:
    """Wait for pending wake timers before the caller returns: a timer firing during interpreter shutdown can't spawn."""
    for t in list(_TIMERS.values()):
        t.join()


def _on_timer(thread_wid: str) -> None:
    _TIMERS.pop(thread_wid, None)
    texts: List[str] = []
    meta = _s._load_worker(thread_wid) or {}
    active_states = getattr(_s, "ACTIVE_WORKER_STATES", {"running", "starting", "claimed", "assigned", "active"})
    current_status = str(meta.get("status") or "")

    with _file_lock():
        pending = _load_pending_locked()
        entry = pending.get(thread_wid)
        if not entry:
            _PENDING.pop(thread_wid, None)
            return

        if current_status in active_states:
            entry["owner_pid"] = None
            _save_pending_locked(pending)
            return

        texts = entry.get("texts") or []
        pending.pop(thread_wid, None)
        _PENDING.pop(thread_wid, None)
        _save_pending_locked(pending)

    if texts:
        _resume(thread_wid, texts)


def flush_if_pending(worker_id: str, approved: bool = False) -> None:
    meta = _s._load_worker(worker_id) or {}
    current_status = str(meta.get("status") or "")
    active_states = getattr(_s, "ACTIVE_WORKER_STATES", {"running", "starting", "claimed", "assigned", "active"})
    if current_status in active_states:
        return

    texts: List[str] = []
    with _file_lock():
        pending = _load_pending_locked()
        entry = pending.get(worker_id)
        if entry is None:
            return
        owner_pid = entry.get("owner_pid")
        if not _is_pid_alive(owner_pid):
            old_timer = _TIMERS.pop(worker_id, None)
            if old_timer is not None:
                old_timer.cancel()
            texts = entry.get("texts") or []
            pending.pop(worker_id, None)
            _PENDING.pop(worker_id, None)
            _save_pending_locked(pending)

    if texts:
        _resume(worker_id, texts, approved=approved)


def _resume(thread_wid: str, texts: Optional[List[str]] = None, approved: bool = False) -> None:
    if texts is None:
        with _file_lock():
            old_timer = _TIMERS.pop(thread_wid, None)
            if old_timer is not None:
                old_timer.cancel()
            pending = _load_pending_locked()
            entry = pending.pop(thread_wid, None)
            texts = entry.get("texts", []) if entry else []
            _PENDING.pop(thread_wid, None)
            _save_pending_locked(pending)
    if not texts:
        return

    meta = _s._load_worker(thread_wid) or {}
    tid_m = str(meta.get("thread_id") or "")
    if tid_m:
        from threads import spawn as spawn_thread
        if spawn_thread.is_closed(tid_m):
            return
    status = str(meta.get("status") or "")
    if status in ("stopped", "rejected"):
        return

    wake_hops = int(meta.get("wake_hops") or 0)
    if wake_hops >= 25:
        return

    max_tokens = meta.get("max_tokens")
    tokens_used = int((meta.get("usage") or {}).get("total_tokens") or meta.get("tokens_spent") or 0)
    if max_tokens is not None and tokens_used >= int(max_tokens) - 20000:
        return

    try:
        import hud_server.settings_api as settings_api
        from core import settings_layers as _settings_layers
        _eff = _settings_layers.effective("thread_wake", thread_wid, str(meta.get("project_dir") or meta.get("cwd") or ""))
        mode = _eff["value"] if _eff["value"] is not None else settings_api.value("thread_wake")
    except Exception:
        mode = "auto"
    if mode == "off":
        return

    if mode == "ask":
        summary_msg = f"[SUBWAY THREAD] Thread {thread_wid} has {len(texts)} worker result(s) waiting."
        with contextlib.suppress(Exception):
            _s._broadcast_track_internal(
                summary_msg,
                track=str(meta.get("track") or "main"),
                station_id=thread_wid,
            )
        return

    try:
        if not approved and _permission_hold(thread_wid, texts, str(meta.get("provider") or ""), meta):
            return
    except Exception as e:
        _s.log(f"thread wake permission hold failed: {e}")

    active_states = getattr(_s, "ACTIVE_WORKER_STATES", {"running", "starting", "claimed", "assigned", "active"})
    with _file_lock():  # Claim the run: two supervisors waking it at once must not fork the thread.
        fresh = _s._load_worker(thread_wid) or {}
        busy = bool(fresh.get("superseded_by") or _is_waking(fresh) or str(fresh.get("status") or "") in active_states)
        if not busy:
            fresh["waking_at"] = time.time()
            _s._save_worker(fresh)
    if busy:
        _park(_latest_run(thread_wid, fresh)[0], texts)
        return
    meta = fresh

    coalesced = "\n".join(texts)
    no_poll = "After launching workers, end your turn; you will be resumed with their results. Never poll."
    provider = str(meta.get("provider") or "").lower()
    conversation = meta.get("conversation")

    remaining = (int(max_tokens) - tokens_used) if max_tokens is not None else None
    role = meta.get("role") or "worker"
    model = meta.get("model")
    caps = meta.get("capabilities") or []
    max_seconds = meta.get("max_seconds")
    track = meta.get("track") or "main"

    import workers.spawn as spawn_mod

    if provider in ("claude", "antigravity") and conversation:
        full_prompt = f"{coalesced}\n\n{no_poll}"
        spawn_res = spawn_mod.t_spin_worker(
            role=role,
            prompt=full_prompt,
            provider=provider,
            model=model,
            thread=conversation,
            capabilities=caps,
            max_tokens=remaining if remaining is not None else None,
            max_seconds=max_seconds,
            track=track,
            wait=False,
        )
    else:
        name = meta.get("thread_name") or meta.get("name") or thread_wid
        prefix = f'You are thread {name} resuming. First read_chat(chat_id="{thread_wid}", mode="decisions").\n\n'
        full_prompt = f"{prefix}{coalesced}\n\n{no_poll}"
        spawn_res = spawn_mod.t_spin_worker(
            role=role,
            prompt=full_prompt,
            provider=provider,
            model=model,
            capabilities=caps,
            max_tokens=remaining if remaining is not None else None,
            max_seconds=max_seconds,
            track=track,
            wait=False,
        )

    # Parse worker id
    import re
    m = re.search(r"worker_[0-9a-f]{6}", str(spawn_res))
    if m:
        new_wid = m.group(0)
        new_meta = _s._load_worker(new_wid) or {"id": new_wid, "worker_id": new_wid}
        new_meta.setdefault("id", new_wid)
        new_meta.setdefault("worker_id", new_wid)
        if meta.get("thread_kind"):
            new_meta["thread_kind"] = meta["thread_kind"]
        if "spawned_thread" in meta:
            new_meta["spawned_thread"] = meta["spawned_thread"]
        new_meta["wake_hops"] = wake_hops + 1
        if conversation and provider in ("claude", "antigravity"):
            new_meta.setdefault("conversation", conversation)  # Same chat: the HUD keeps showing the thread while it runs.
        if meta.get("launched_by"):  # The thread's launcher keeps steering rights across resumes.
            new_meta["launched_by"] = meta["launched_by"]
        _s._save_worker(new_meta)
        meta["superseded_by"] = new_wid
        _s._save_worker(meta)
        with _file_lock():  # Results parked while this run was waking belong to the new run.
            pending = _load_pending_locked()
            moved = pending.pop(thread_wid, None)
            if moved and moved.get("texts"):
                dest = pending.setdefault(new_wid, {"texts": [], "due_at": 0.0, "owner_pid": None})
                dest.setdefault("texts", []).extend(moved["texts"])
            _save_pending_locked(pending)

        with contextlib.suppress(Exception):
            from threads import spawn as spawn_thread
            reg = spawn_thread.registry()
            if isinstance(reg, dict):
                updated = False
                for k, v in list(reg.items()):
                    if isinstance(v, dict) and v.get("worker_id") == thread_wid:
                        v["worker_id"] = new_wid
                        updated = True
                    elif isinstance(v, str) and v == thread_wid:
                        reg[k] = new_wid
                        updated = True
                if updated:
                    _s._save_json(spawn_thread.REGISTRY, reg)
    else:  # Launch failed: release the claim so the next event can try again.
        meta.pop("waking_at", None)
        _s._save_worker(meta)


# --- Native threads (plan/thread-wake-design.md line 10): one record, an inbox, runs appended. ---

def queue_thread(tid: str) -> None:
    """Debounce delivery of a native thread's inbox; one timer per thread."""
    from threads import spawn as spawn_thread
    if spawn_thread.is_closed(tid):
        return
    with _LOCK:
        if tid in _TIMERS:
            return
        timer = threading.Timer(DEBOUNCE_S, _deliver_safe, args=[tid])
        timer.daemon = False
        _TIMERS[tid] = timer
    timer.start()


def cancel_thread(tid: str) -> None:
    """Cancel the wake timer for a thread, if pending."""
    with _LOCK:
        t = _TIMERS.pop(tid, None)
    if t is not None:
        t.cancel()


def _deliver_safe(tid: str) -> None:
    with _LOCK:
        _TIMERS.pop(tid, None)
    from threads import spawn as spawn_thread
    held = list((spawn_thread.registry().get(tid) or {}).get("inbox") or [])
    try:
        _deliver(tid)
    except Exception:  # a crash after the inbox was taken must not lose the results
        left = {(i.get("text"), i.get("from")) for i in ((spawn_thread.registry().get(tid) or {}).get("inbox") or [])}
        for i in held:
            if (i.get("text"), i.get("from")) not in left:
                spawn_thread.inbox_put(tid, str(i.get("text") or ""), "")


def _wake_packets(body: str, root: str) -> List[str]:
    if not body or not root:
        return []
    with contextlib.suppress(Exception):
        from worker_supervision.code_items import resolve_target_code_packets
        paths = sorted(set(re.findall(r"[\w./-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|kt|swift|rb|php|cs|c|cpp|h)\b", body)))[:8]
        if paths and root:
            pkts = list(resolve_target_code_packets(paths, root) or [])
            if sum(len(str(p)) for p in pkts) > 60000:
                return []
            return pkts
    return []


# ---- Wake model choice: opt-in rotation, quota floor, principal transfer (all by live discovery) ----
WEEKLY_FLOOR_PCT = 4.0   # never launch on a pool with less than this much weekly left
SESSION_FLOOR_PCT = 2.0  # ...or this much of the session (5-hour) window
_EFFORTS = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
_SESSION_HINTS = ("5h", "five_hour", "5-hour", "session", "hour")
_WEEKLY_HINTS = ("week", "7d", "7-day")


def _alias(provider: str) -> str:
    p = str(provider or "").strip().lower()
    with contextlib.suppress(Exception):
        from models import local as local_models
        return local_models._provider_alias(p)
    return p


def rotation_enabled(ent: Dict[str, Any]) -> bool:
    """Off unless the thread itself opted in; the global setting can only switch an opted-in thread off."""
    if not (ent or {}).get("rotate_models"):
        return False
    with contextlib.suppress(Exception):
        import hud_server.settings_api as settings_api
        v = settings_api.value("thread_rotate_models")
        if v is not None:
            return bool(v)
    return True


def _discover(provider: str) -> List[Dict[str, Any]]:
    """Live model list for a provider via the server's own lister (_<provider>_models)."""
    fn = getattr(_s, f"_{_alias(provider)}_models", None)
    raw: Any = []
    if callable(fn):
        try:
            raw = fn(block=False)
        except TypeError:
            with contextlib.suppress(Exception):
                raw = fn()
        except Exception:
            raw = []
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in raw or []:
        d = {"model": item.strip()} if isinstance(item, str) else (dict(item) if isinstance(item, dict) else {})
        m = str(d.get("model") or d.get("id") or "").strip()
        d["model"] = m
        if m and m not in seen:
            seen.add(m)
            out.append(d)
    return out


def _catalog() -> List[Dict[str, Any]]:
    with contextlib.suppress(Exception):
        return list(_s.model_catalog() or [])
    return []


def _usable(provider: str, model: str, entry: Optional[Dict[str, Any]] = None) -> bool:
    e = entry or {}
    if e.get("exhausted") or e.get("retired") or e.get("auth_blocked"):
        return False
    with contextlib.suppress(Exception):
        if _s._model_is_bad(model):
            return False
    with contextlib.suppress(Exception):
        from workers import deny as _deny
        if _deny.is_denied(provider, model) or _deny.is_denied("", model):
            return False
    return True


def _cost_of(entry: Optional[Dict[str, Any]]) -> Optional[float]:
    """Relative cost from discovery data (free = 0); None when discovery says nothing."""
    e = entry or {}
    if e.get("free"):
        return 0.0
    for k in ("cost_per_task", "theos_cost"):
        with contextlib.suppress(TypeError, ValueError):
            if e.get(k) is not None:
                return float(e[k])
    return None


def _effort_rank(model: str) -> int:
    tok = str(model or "").lower().replace("/", "-").replace(":", "-").rsplit("-", 1)[-1]
    return _EFFORTS.index(tok) if tok in _EFFORTS else -1


def _not_costlier(cand: Optional[float], cur: Optional[float]) -> bool:
    if cand is None and cur is None:
        return True
    if cand is None:
        return False  # cannot prove it is no dearer
    if cur is None:
        return cand == 0.0
    return cand <= cur


def _not_higher_effort(cand: str, cur: str) -> bool:
    c, u = _effort_rank(cand), _effort_rank(cur)
    if c < 0:
        return True
    return c <= u if u >= 0 else False


def _provider_rows() -> List[Dict[str, Any]]:
    with contextlib.suppress(Exception):
        return [p for p in (_s.load_quotas(refresh=False).get("providers") or []) if isinstance(p, dict)]
    return []


def quota_left(provider: str, model: str = "", rows: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Optional[float]]:
    """{'weekly','session'} percent left for the pool serving this model, from the live quota data."""
    want = _alias(provider)
    out: Dict[str, Optional[float]] = {"weekly": None, "session": None}
    for p in (rows if rows is not None else _provider_rows()):
        if _alias(str(p.get("id") or p.get("name") or "")) != want:
            continue
        pool = None
        with contextlib.suppress(Exception):
            pool = _s._select_pool(p, model)
        for pl in ([pool] if pool else list(p.get("pools") or [])):
            for w in (pl or {}).get("windows") or []:
                if w.get("disabled") or w.get("left_pct") is None:
                    continue
                tag = f"{w.get('key') or ''} {w.get('label') or ''}".lower()
                kind = "weekly" if any(h in tag for h in _WEEKLY_HINTS) else ("session" if any(h in tag for h in _SESSION_HINTS) else "")
                if not kind:
                    continue
                with contextlib.suppress(TypeError, ValueError):
                    v = float(w["left_pct"])
                    if out[kind] is None or v < out[kind]:
                        out[kind] = v
    return out


def above_floor(provider: str, model: str = "", rows: Optional[List[Dict[str, Any]]] = None) -> Any:
    """(ok, why): False when weekly < 4% or session < 2% is left."""
    q = quota_left(provider, model, rows)
    if q["weekly"] is not None and q["weekly"] < WEEKLY_FLOOR_PCT:
        return False, f"{_alias(provider)} weekly {q['weekly']:.1f}% left (< {WEEKLY_FLOOR_PCT:g}% floor)"
    if q["session"] is not None and q["session"] < SESSION_FLOOR_PCT:
        return False, f"{_alias(provider)} session {q['session']:.1f}% left (< {SESSION_FLOOR_PCT:g}% floor)"
    return True, ""


def _next_model(provider: str, runs_models: List[str], current: str) -> str:
    """Opt-in rotation: another model of this provider that is no dearer, no higher effort, above the floor, least used."""
    if not current:
        return ""
    cat = {(_alias(str(e.get("provider") or "")), str(e.get("model") or "")): e for e in _catalog()}
    a = _alias(provider)
    entries = {d["model"]: dict(cat.get((a, d["model"]), {}), **{k: v for k, v in d.items() if k != "model"})
               for d in _discover(provider)}
    if not entries or not above_floor(provider, current)[0]:
        return current
    cur_cost = _cost_of(entries.get(current) or cat.get((a, current)))
    elig = [m for m in entries if _usable(provider, m, entries[m])
            and _not_costlier(_cost_of(entries[m]), cur_cost) and _not_higher_effort(m, current)]
    others = [m for m in elig if m != current]
    if others:  # same family: shared id prefix
        best = max(len(os.path.commonprefix([m, current])) for m in others)
        elig = [m for m in elig if len(os.path.commonprefix([m, current])) >= best] if best else [m for m in elig if m == current]
    if not elig:
        return current
    counts = {m: runs_models.count(m) for m in elig}
    lo = min(counts.values())
    least = [m for m in elig if counts[m] == lo]
    inf = float("inf")

    def _c(m: str) -> float:
        c = _cost_of(entries[m])
        return inf if c is None else c

    cheapest = min(_c(m) for m in least)
    least = [m for m in least if _c(m) == cheapest]
    if current in elig:
        i = elig.index(current)
        ordered = elig[i + 1:] + elig[:i + 1]
    else:
        ordered = elig
    return next((m for m in ordered if m in least), current)


def _pick_other_provider(provider: str, current: str) -> Any:
    """Best (provider, model) elsewhere: above the floor, usable, no dearer, no higher effort, cheapest first."""
    cat = _catalog()
    rows = _provider_rows()
    a = _alias(provider)
    cur_cost = _cost_of(next((e for e in cat if _alias(str(e.get("provider") or "")) == a and e.get("model") == current), None))
    inf = float("inf")
    cands = []
    for i, e in enumerate(cat):
        p, m = _alias(str(e.get("provider") or "")), str(e.get("model") or "").strip()
        if not p or not m or p == a or not _usable(p, m, e) or not above_floor(p, m, rows)[0]:
            continue
        c = _cost_of(e)
        if not (_not_costlier(c, cur_cost) or (cur_cost is None and c is not None)) or not _not_higher_effort(m, current):
            continue
        cands.append((inf if c is None else c, i, p, m))
    if not cands:
        return "", ""
    cands.sort()
    return cands[0][2], cands[0][3]


def _choose_principal(ent: Dict[str, Any], last: Dict[str, Any], provider: str, current: str, runs_models: List[str]) -> Dict[str, Any]:
    """Provider/model for a wake. 'transfer' is set when the principal must move (floor, model down, stalled)."""
    res: Dict[str, Any] = {"provider": provider, "model": current, "transfer": None}
    reason = ""
    if provider and provider != "auto":
        ok, why = above_floor(provider, current)
        if not ok:
            reason = why
        elif current and _s._model_is_bad(current):
            reason = f"model {current} is down"
        elif str((last or {}).get("status") or "").lower() in ("stalled", "rate_limited", "quota_exhausted", "limit_reached"):
            reason = f"principal run {str(last.get('status')).lower()}"
    if reason:
        p2, m2 = _pick_other_provider(provider, current)
        if p2 and m2:
            res.update(provider=p2, model=m2, transfer={"from": f"{provider}/{current}", "to": f"{p2}/{m2}", "reason": reason})
        return res
    if current and rotation_enabled(ent):
        res["model"] = _next_model(provider, runs_models, current) or current
    return res


def _record_transfer(tid: str, ent: Dict[str, Any], tr: Dict[str, Any], brief: str) -> None:
    from threads import spawn as spawn_thread
    origin = ent.get("transfer_origin") or tr["from"]

    def fn(e: Dict[str, Any]) -> None:
        e["transfer_origin"] = origin
        e["principal_provider"] = tr["to"].split("/", 1)[0]
        e["principal_transfers"] = (list(e.get("principal_transfers") or []) + [dict(tr, at=time.time())])[-20:]
        e["handback_offered"] = False

    spawn_thread._entry_update(tid, fn)
    with contextlib.suppress(Exception):
        from threads import log as threadlog
        threadlog.record_event(thread_id=tid, kind="principal_transfer",
                               detail={"from": tr["from"], "to": tr["to"], "reason": tr["reason"], "brief": brief[:1200]})


def _handback_offer(tid: str, ent: Dict[str, Any], native: bool = False) -> str:
    """One line, once per transfer, when the original principal's provider is back above the floor."""
    origin = str(ent.get("transfer_origin") or "")
    if not origin or ent.get("handback_offered"):
        return ""
    prov, _, model = origin.partition("/")
    if not above_floor(prov, model)[0]:
        return ""
    from threads import spawn as spawn_thread
    spawn_thread._entry_update(tid, lambda e: e.update(handback_offered=True))
    if native:
        return (f"[HANDBACK] The original principal {origin} is back above the quota floor. "
                f"Switch this chat's provider back to {prov} in the HUD to return the thread to it.")
    return (f"[HANDBACK] The original principal {origin} is back above the quota floor. "
            f"Reply 'hand back' (or reopen_thread with provider={prov}) to return the thread to it.")


def _deliver(tid: str) -> str:
    """Hand the inbox to the thread: into its open window if there is one, else resume the same conversation."""
    import re
    from threads import spawn as spawn_thread
    ent = (spawn_thread.registry() or {}).get(tid) or {}
    if not ent or spawn_thread.is_closed(tid) or str(ent.get("status") or "") in ("stopped", "rejected"):
        return "closed" if spawn_thread.is_closed(tid) else "missing"
    active = str(ent.get("active_run") or "")
    act_states = getattr(_s, "ACTIVE_WORKER_STATES", {"running", "starting", "claimed", "assigned", "active"})
    if active and str((_s._load_worker(active) or {}).get("status") or "") in act_states:
        return "busy"  # run_ended re-queues when this run finishes
    texts = spawn_thread.inbox_take(tid)
    if not texts:
        return "empty"
    runs = ent.get("runs") or []
    last = (_s._load_worker(runs[-1]) if runs else None) or {}
    conv = str(ent.get("conversation") or last.get("conversation") or "").strip()
    provider = str(last.get("provider") or ent.get("provider") or "").lower()
    body = "\n".join(texts)
    if conv and provider == "antigravity" and ent.get("gui_window"):  # headless runs live in the CLI store: GUI can't reach them
        with contextlib.suppress(Exception):
            import wake_driver
            if wake_driver.agy_window_pid(conv) and wake_driver.agy_gui_wake(conv, body):
                return "delivered"  # the thread is open in an Antigravity window: it reads it there, natively
    if conv and ent.get("native"):  # a native chat takes its inbox in its own session, never as a worker run
        res = spawn_thread.native_send(dict(ent, id=tid, conversation=conv, provider=ent.get("provider") or provider), body)
        if res.get("delivered"):
            return "delivered"
        spawn_thread.inbox_put(tid, body)  # keep it for the next wake rather than lose it
        return "failed"
    state = _digest(str(ent.get("name") or tid), dict(last, thread_goal=ent.get("goal") or last.get("thread_goal") or ""))
    no_poll = "After launching workers, end your turn; you will be resumed with their results. Never poll."
    kw: Dict[str, Any] = {"role": last.get("role") or ent.get("name") or "thread", "provider": provider or "auto",
                          "capabilities": last.get("capabilities") or [], "track": last.get("track") or "main",
                          "wait": False}
    if last.get("model"):
        runs_models = [str(w.get("model") or "") for r in runs for w in [(_s._load_worker(r) or {})] if w.get("model")]
        pick = _choose_principal(ent, last, provider, str(last["model"]), runs_models)
        kw["model"] = pick["model"] or last["model"]
        tr = pick.get("transfer")
        if tr:
            kw["provider"] = pick["provider"]
            _record_transfer(tid, ent, tr, state)
            body = (f"[PRINCIPAL TRANSFER] You take over from {tr['from']} ({tr['reason']}). "
                    "Open tasks and the last decisions are in the thread state below.\n" + body)
        else:
            offer = _handback_offer(tid, ent)
            if offer:
                body = offer + "\n" + body
    if ent.get("kind") == "independent" or (ent.get("kind") == "fork" and not ent.get("parent")):
        cap = ent.get("max_tokens")  # its own budget, like the principal; no hop cap
        kw["thread_kind"] = ent.get("kind") or "independent"  # else the Settings token range clamps its cap (3M became 1M)
        if cap:
            spent_since_reopen = max(0, int((ent.get("ledger") or {}).get("tokens") or 0) - int(ent.get("budget_baseline_tokens") or 0))
            kw["max_tokens"] = max(20000, int(cap) - spent_since_reopen)
    elif last.get("max_tokens"):
        kw["max_tokens"] = int(last["max_tokens"])
    if conv:
        kw["thread"] = conv
        kw["prompt"] = f"{state}\n\nNew results:\n{body}\n\n{no_poll}"
    else:
        kw["prompt"] = f"You are thread {ent.get('name') or tid} resuming.\n\n{state}\n\nNew results:\n{body}\n\n{no_poll}"
    with contextlib.suppress(Exception):
        root = str(last.get("project_dir") or ent.get("project_dir") or "")
        packets = _wake_packets(body, root)
        if packets:
            kw["code"] = packets
    import workers.spawn as spawn_mod
    m = re.search(r"worker_[0-9a-f]{6}", str(spawn_mod.t_spin_worker(**kw)))
    if not m and kw.pop("code", None):  # oversized auto packets must not block the wake
        m = re.search(r"worker_[0-9a-f]{6}", str(spawn_mod.t_spin_worker(**kw)))
    if not m:
        for t in texts:  # keep the results for the next try
            spawn_thread.inbox_put(tid, t, "")
        return "failed"
    spawn_thread.add_run(tid, m.group(0))
    nm = _s._load_worker(m.group(0))
    if nm:
        nm["thread_id"] = tid
        if conv:
            nm.setdefault("conversation", conv)
            spawn_thread.set_conversation(tid, conv)
        _s._save_worker(nm)
    return "resumed"
