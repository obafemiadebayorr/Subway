"""Per-thread task store backed by a single JSON file in SUBWAY_DIR.

The file is ``SUBWAY_DIR/thread_tasks.json`` and holds a JSON list of task
records.  ``server`` is imported late and ``SUBWAY_DIR`` is read on every call,
so callers (and tests that patch ``server.SUBWAY_DIR``) always see the current
location.  Every read-modify-write is serialized with a module-level lock, and
writes are atomic (temp file in the same directory + ``os.replace``).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import string
import tempfile
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Union

STATUSES = ("todo", "doing", "research", "blocked", "stalled", "handoff", "migrate", "done", "dropped", "scrapped")
FLAGS = ("teamwork", "priority", "settled", "ignored", "snoozed", "trigger", "schedule", "needs_review", "uncommitted", "discarded", "superseded", "delegated", "transformed", "unresolved", "abandoned", "resumed")
DETAIL_MAX_LEN = 4000


def _clean_detail(val: Any) -> str:
    """Normalize a task's free-text detail field to a string capped at DETAIL_MAX_LEN."""
    if val is None:
        return ""
    return str(val)[:DETAIL_MAX_LEN]


def _clean_flags(flags: Any) -> List[str]:
    """Keep valid flags (bare name from FLAGS or ``name:value``), deduped in order."""
    if not flags:
        return []
    items = [s.strip() for s in flags.split(",") if s.strip()] if isinstance(flags, str) else flags
    out: List[str] = []
    for raw in items:
        s = str(raw or "").strip()
        if not s:
            continue
        name = s.split(":", 1)[0]
        if name in FLAGS and s not in out:
            out.append(s)
    return out


def _unknown_flags(flags: Any) -> List[str]:
    if not flags:
        return []
    items = [s.strip() for s in flags.split(",") if s.strip()] if isinstance(flags, str) else flags
    bad: List[str] = []
    for raw in items:
        s = str(raw or "").strip()
        if not s:
            continue
        name = s.split(":", 1)[0]
        if name not in FLAGS and name not in bad:
            bad.append(name)
    return bad

# Lazy server handle: never resolve SUBWAY_DIR at import time.
_s = None  # type: ignore[assignment]
_LOCK = threading.Lock()

_TMP_PREFIX = ".thread_tasks."
_TMP_SUFFIX = ".tmp"
_FILENAME = "threads.tasks.json"


def _server():
    """Return the server module, importing it only on first use."""
    global _s
    if _s is None:
        import server as _server_module
        _s = _server_module
    return _s


def _path() -> str:
    """Current path of the task store (resolved at call time)."""
    return os.path.join(_server().SUBWAY_DIR, _FILENAME)


def _quarantine(path: str) -> None:
    """Move a corrupt store aside so a later load starts from a clean slate."""
    try:
        target = path + ".corrupt-" + str(int(time.time()))
        os.replace(path, target)
    except OSError:
        pass


def _load_unlocked() -> List[Dict[str, Any]]:
    """Read the store; a missing/corrupt file yields an empty list."""
    path = _path()
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError("task store is not a list")
        out: List[Dict[str, Any]] = []
        for item in data:
            if isinstance(item, dict):
                item["detail"] = _clean_detail(item.get("detail"))
                out.append(item)
        return out
    except Exception:
        _quarantine(path)
        return []


def _push_change(directory: str) -> None:
    """Tell open HUD boards to reload (cross-process SSE spool). Only for the real store,
    so a test's temp store never writes events into the live spool."""
    try:
        import sse_stream
        from core import subway_home
        if os.path.realpath(directory or ".") == os.path.realpath(subway_home.subway_dir()):
            sse_stream.publish("tasks", {"at": time.time()})
    except Exception:
        pass


def _emit_task_manifest(task: Dict[str, Any], action: str) -> None:
    """Append a ``task`` state-patch envelope for a board mutation.

    Emits are best-effort: a broken/absent manifest store must never break the
    task board. Writes stay under the same SUBWAY_DIR as the task store so tests
    with a temp board never touch the real home directory.
    """
    try:
        from manifest.envelope import make_envelope
        from manifest.store import append_event

        tid = str(task.get("thread") or "main")
        ev = make_envelope(
            thread=tid,
            provider="subway",
            origin="subway",
            role="subway",
            block={
                "type": "task",
                "entity_id": str(task.get("id") or ""),
                "action": str(action),
                "title": str(task.get("title") or ""),
                "status": str(task.get("status") or ""),
                "thread": str(task.get("thread") or ""),
                "track": str(task.get("track") or ""),
                "flags": list(task.get("flags") or ()),
                # The worker behind it (link_worker keeps the id as owner), so the chat can show
                # that worker's ticket instead of a bare task card.
                **({"worker_id": wid} if (wid := str(task.get("worker_id") or "") or
                   (str(task.get("owner") or "") if str(task.get("owner") or "").startswith("worker_") else "")) else {}),
            },
            actor={"kind": "station", "id": "subway", "verified": True},
        )
        append_event(tid, ev, base_dir=_server().SUBWAY_DIR)
    except Exception:
        pass


def _save_unlocked(tasks: Iterable[Dict[str, Any]]) -> None:
    """Atomically write the whole store through a temp file in the same dir."""
    path = _path()
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory or ".", prefix=_TMP_PREFIX, suffix=_TMP_SUFFIX)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(list(tasks), f, indent=2)
        os.replace(tmp, path)
        _push_change(directory)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def load() -> List[Dict[str, Any]]:
    """Return all stored tasks (missing or corrupt file -> ``[]``)."""
    return _load_unlocked()


def save(tasks: Iterable[Dict[str, Any]]) -> None:
    """Atomically persist *tasks*, replacing the current store contents."""
    _save_unlocked(tasks)


def _normalize_title(title: Optional[str]) -> str:
    """Lowercase, collapse whitespace and drop leading/trailing punctuation."""
    s = re.sub(r"\s+", " ", (title or "").lower()).strip()
    return s.strip(string.punctuation).strip()


def upsert(task: Dict[str, Any]) -> Dict[str, Any]:
    """Insert or update *task*, returning the stored record.

    Match order: exact ``id``; else ``(thread, source, native_id)`` when a
    ``native_id`` is given; else ``(thread, normalized title)``.  The two
    fallback matches only consider non-archived tasks.
    """
    if not isinstance(task, dict):
        raise ValueError("task must be a dict")
    status = task.get("status", "todo")
    if status not in STATUSES:
        raise ValueError("invalid status: %r" % (status,))
    now = time.time()

    title = task.get("title", "") or ""
    thread = task.get("thread", "") or ""
    source = task.get("source", "manual") or "manual"
    native_id = task.get("native_id", "") or ""
    given_id = task.get("id", "") or ""

    with _LOCK:
        tasks = _load_unlocked()
        index = None

        if given_id:
            for i, existing in enumerate(tasks):
                if existing.get("id") == given_id:
                    index = i
                    break

        if index is None and native_id:
            for i, existing in enumerate(tasks):
                if existing.get("archived") is not None:
                    continue
                if (existing.get("thread", "") == thread
                        and existing.get("source", "") == source
                        and existing.get("native_id", "") == native_id):
                    index = i
                    break

        if index is None:
            normalized = _normalize_title(title)
            if normalized:
                for i, existing in enumerate(tasks):
                    if existing.get("archived") is not None:
                        continue
                    if (existing.get("thread", "") == thread
                            and _normalize_title(existing.get("title", "")) == normalized):
                        index = i
                        break

        action = "update" if index is not None else "add"
        if index is not None:
            stored = dict(tasks[index])
            for key in ("thread", "title", "status", "track", "source", "native_id", "owner", "worker_id", "due", "note", "worktree"):
                if key in task:
                    stored[key] = task[key]
            if "detail" in task and task["detail"] is not None:
                stored["detail"] = _clean_detail(task["detail"])
            else:
                stored["detail"] = _clean_detail(stored.get("detail"))
            flags = _clean_flags(task["flags"] if "flags" in task else stored.get("flags"))
            if task.get("flags_add"):
                flags = _clean_flags(flags + list(task.get("flags_add") or ()))
            if task.get("flags_remove"):
                rem = {str(x).strip() for x in (task.get("flags_remove") or ()) if str(x).strip()}
                rem_names = {r for r in rem if ":" not in r}
                flags = [f for f in flags if f not in rem and f.split(":", 1)[0] not in rem_names]
            stored["flags"] = flags
            stored.setdefault("thread", thread)
            stored.setdefault("title", title)
            stored.setdefault("status", status)
            stored.setdefault("track", task.get("track", "") or "")
            stored.setdefault("source", source)
            stored.setdefault("native_id", native_id)
            stored.setdefault("owner", task.get("owner", "") or "")
            stored.setdefault("worker_id", task.get("worker_id", "") or "")
            stored.setdefault("due", task.get("due", "") if task.get("due") is not None else "")
            stored.setdefault("note", task.get("note", "") or "")
            stored.setdefault("archived", None)
            stored.setdefault("created", now)
            stored["updated"] = now
            tasks[index] = stored
        else:
            flags = _clean_flags(task.get("flags"))
            if task.get("flags_add"):
                flags = _clean_flags(flags + list(task.get("flags_add") or ()))
            if task.get("flags_remove"):
                rem = {str(x).strip() for x in (task.get("flags_remove") or ()) if str(x).strip()}
                rem_names = {r for r in rem if ":" not in r}
                flags = [f for f in flags if f not in rem and f.split(":", 1)[0] not in rem_names]
            stored = {
                "id": given_id or ("t_" + secrets.token_hex(4)),
                "thread": thread,
                "title": title,
                "status": status,
                "flags": flags,
                "track": task.get("track", "") or "",
                "source": source,
                "native_id": native_id,
                "owner": task.get("owner", "") or "",
                "worker_id": task.get("worker_id", "") or "",
                "due": task.get("due", "") if task.get("due") is not None else "",
                "note": task.get("note", "") or "",
                "detail": _clean_detail(task.get("detail")),
                "created": now,
                "updated": now,
                "archived": None,
            }
            if task.get("worktree"):
                stored["worktree"] = str(task["worktree"])
            tasks.append(stored)

        _save_unlocked(tasks)
        _emit_task_manifest(stored, action)
        return dict(stored)


def get(id: str) -> Optional[Dict[str, Any]]:
    """Return the task with *id*, or ``None`` (archived tasks included)."""
    for task in _load_unlocked():
        if task.get("id") == id:
            return task
    return None


ThreadFilter = Optional[Union[str, Iterable[str]]]


def _is_snoozed_future(task: Dict[str, Any], now: float) -> bool:
    for f in (task.get("flags") or ()):
        if isinstance(f, str) and f.startswith("snoozed:"):
            try:
                if float(f.split(":", 1)[1]) > now:
                    return True
            except (TypeError, ValueError):
                continue
    return False


def list_(thread: ThreadFilter = None,
          status: ThreadFilter = None,
          include_archived: bool = False,
          include_snoozed: bool = False) -> List[Dict[str, Any]]:
    """Return tasks matching the optional thread/status filters."""
    out = []
    now = time.time()
    for task in _load_unlocked():
        if not include_archived and task.get("archived") is not None:
            continue
        if not include_snoozed and _is_snoozed_future(task, now):
            continue
        if thread is not None:
            if isinstance(thread, (list, tuple, set, frozenset)):
                if task.get("thread", "") not in thread:
                    continue
            elif task.get("thread", "") != thread:
                continue
        if status is not None:
            if isinstance(status, (list, tuple, set, frozenset)):
                if task.get("status") not in status:
                    continue
            elif task.get("status") != status:
                continue
        out.append(task)
    return out


def archive(ids: Iterable[str]) -> int:
    """Archive the tasks whose ids appear in *ids*; return how many changed."""
    wanted = set(ids or ())
    now = time.time()
    count = 0
    changed: List[Dict[str, Any]] = []
    with _LOCK:
        tasks = _load_unlocked()
        for task in tasks:
            if task.get("id") in wanted and task.get("archived") is None:
                task["archived"] = now
                count += 1
                changed.append(dict(task))
        if count:
            _save_unlocked(tasks)
        for task in changed:
            _emit_task_manifest(task, "archive")
    return count


def archive_done(older_than_days: float = 7, manual_too: bool = False) -> int:
    """Archive old ``done`` tasks, skipping manual ones unless asked.

    "Old" is measured from a task's ``updated`` timestamp.  Returns the number
    of tasks newly archived.
    """
    now = time.time()
    cutoff = now - max(0.0, float(older_than_days)) * 86400.0
    count = 0
    changed: List[Dict[str, Any]] = []
    with _LOCK:
        tasks = _load_unlocked()
        for task in tasks:
            if task.get("archived") is not None:
                continue
            if task.get("status") != "done":
                continue
            if task.get("source") == "manual" and not manual_too:
                continue
            try:
                updated = float(task.get("updated", 0))
            except (TypeError, ValueError):
                continue
            if updated <= cutoff:
                task["archived"] = now
                count += 1
                changed.append(dict(task))
        if count:
            _save_unlocked(tasks)
        for task in changed:
            _emit_task_manifest(task, "archive")
    return count


def link_worker(worker_id: str = "", role: str = "", thread: str = "",
                task_id: str = "", track: str = "main") -> Dict[str, Any]:
    """Claim or create a task for a worker; never raises."""
    try:
        wid = worker_id or ""
        with _LOCK:
            tasks = _load_unlocked()
            now = time.time()
            if task_id:
                for i, existing in enumerate(tasks):
                    if existing.get("id") == task_id:
                        stored = dict(existing)
                        stored["owner"] = wid
                        stored["status"] = "doing"
                        stored["updated"] = now
                        tasks[i] = stored
                        _save_unlocked(tasks)
                        return dict(stored)
        # Not claimed by task_id: upsert by (thread, source=worker, native_id=worker_id) / title
        return upsert({
            "title": role or "",
            "thread": thread or "",
            "status": "doing",
            "owner": wid,
            "source": "worker",
            "native_id": wid,
            "track": track or "main",
        })
    except Exception:
        return {}


_OUTCOME_STATUS = {
    "completed": "done",
    "merged": "done",
    "success": "done",
    "budget_stopped": "stalled",
    "stalled": "stalled",
    "rate_limited": "stalled",
    "timeout": "stalled",
    "exhausted": "stalled",
    "failed": "blocked",
    "error": "blocked",
    "rejected": "blocked",
    "handoff": "handoff",
    "escalated": "handoff",
    "cancelled": "dropped",
    "stopped": "dropped",
}


def worker_ended(worker_id: str = "", outcome: str = "", reason: str = "",
                 files_changed: Any = None) -> int:
    """Update tasks owned by *worker_id* based on outcome; never raises."""
    try:
        wid = worker_id or ""
        if not wid:
            return 0
        outcome_key = (outcome or "").strip().lower()
        new_status = _OUTCOME_STATUS.get(outcome_key)
        if new_status == "done" and files_changed == 0:
            new_status = "stalled"
        note = (reason or "")[:200]
        now = time.time()
        count = 0
        with _LOCK:
            tasks = _load_unlocked()
            changed = False
            for task in tasks:
                if task.get("archived") is not None:
                    continue
                if task.get("owner") != wid:
                    continue
                task["note"] = note
                if new_status is not None and task.get("status") != new_status and not (
                        new_status == "done" and task.get("status") == "stalled"):  # a later countless call can't undo stalled
                    task["status"] = new_status
                task["updated"] = now
                changed = True
                count += 1
            if changed:
                _save_unlocked(tasks)
        return count
    except Exception:
        return 0


# --- MCP tools (task_add / task_update / task_list / task_archive / task_share) ---

def _fmt_time(ts: Any) -> str:
    try:
        return time.strftime("%I:%M %p", time.localtime(float(ts))).lstrip("0")  # same format as the HUD clock
    except (TypeError, ValueError):
        return "--:--"


def _status_arg(status: str) -> Optional[str]:
    s = (status or "").strip().lower()
    return s if s in STATUSES else None


def t_task_add(title: str = "", thread: str = "", status: str = "todo", track: str = "main", owner: str = "",
               flags: Any = None, due: Any = "", detail: str = "") -> str:
    cfg = _server()._load_json("config.json") or {}
    if cfg.get("tasks_agents_may_add") is False:
        return "Error: agents may not add tasks (Settings → Tasks)."
    if not (title or "").strip():
        return "Error: title is required."
    st = _status_arg(status or "todo")
    if not st:
        return "Error: status must be one of: %s." % ", ".join(STATUSES)
    bad = _unknown_flags(flags)
    if bad:
        return "Error: unknown flag(s): %s. Valid: %s" % (", ".join(bad), ", ".join(FLAGS))
    if not thread:
        try:
            from threads import spawn as spawn_thread
            import server as _s
            wid = _s.live_worker_id()
            if wid:
                tid = spawn_thread.thread_of(wid)
                if tid:
                    e = spawn_thread.registry().get(tid) or {}
                    thread = e.get("name") or tid
        except Exception:
            pass
    payload: Dict[str, Any] = {
        "title": title.strip(),
        "thread": thread or "",
        "status": st,
        "track": track or "main",
        "owner": owner or "",
        "source": "manual",
        "detail": _clean_detail(detail),
    }
    if flags is not None:
        payload["flags"] = _clean_flags(flags)
    if due not in (None, ""):
        payload["due"] = due
    rec = upsert(payload)
    return "Added %s: %s [%s]" % (rec.get("id"), rec.get("title"), rec.get("status"))


def t_task_update(id: str = "", status: str = "", title: str = "",
                  flags_add: Any = None, flags_remove: Any = None,
                  owner: str = "", due: Any = "", detail: Optional[str] = None) -> str:
    cur = get(id) if id else None
    if not cur:
        return "Error: no task %r." % (id,)
    bad = _unknown_flags(flags_add)
    for name in _unknown_flags(flags_remove):
        if name not in bad:
            bad.append(name)
    if bad:
        return "Error: unknown flag(s): %s. Valid: %s" % (", ".join(bad), ", ".join(FLAGS))
    task = dict(cur)
    if status:
        st = _status_arg(status)
        if not st:
            return "Error: status must be one of: %s." % ", ".join(STATUSES)
        task["status"] = st
    if title and title.strip():
        task["title"] = title.strip()
    if flags_add is not None:
        task["flags_add"] = flags_add
    if flags_remove is not None:
        task["flags_remove"] = flags_remove
    if owner:
        task["owner"] = owner
    if due not in (None, ""):
        task["due"] = due
    if detail is not None:
        task["detail"] = _clean_detail(detail)
    rec = upsert(task)
    return "Updated %s: %s [%s]" % (rec.get("id"), rec.get("title"), rec.get("status"))


def _table(tasks: List[Dict[str, Any]]) -> str:
    lines = ["| Time | Task | No. | To thread | Status | Track | Flags |", "|---|---|---|---|---|---|---|"]
    for t in sorted(tasks, key=lambda x: float(x.get("created") or 0)):
        title = str(t.get("title", "")).replace("|", "\\|")
        flags = ", ".join(str(f) for f in (t.get("flags") or ())) or "—"
        lines.append("| %s | %s | %s | %s | %s | %s | %s |" % (
            _fmt_time(t.get("created")), title, t.get("id", ""), t.get("thread", "") or "-",
            str(t.get("status", "")).capitalize(), t.get("track", "") or "-", flags))
    return "\n".join(lines)


def _format_task_detail(t: Dict[str, Any]) -> str:
    flags = ", ".join(str(f) for f in (t.get("flags") or ())) or "—"
    lines = [
        "%s: %s [%s]" % (t.get("id", ""), t.get("title", ""), t.get("status", "")),
        "Thread: %s | Track: %s | Owner: %s | Flags: %s" % (
            t.get("thread") or "-", t.get("track") or "-", t.get("owner") or "-", flags),
    ]
    if t.get("due"):
        lines.append("Due: %s" % (t["due"],))
    if t.get("note"):
        lines.append("Note: %s" % (t["note"],))
    detail = t.get("detail") or ""
    if detail:
        lines.append("")
        lines.append(detail)
    return "\n".join(lines)


def t_task_get(id: str = "") -> str:
    cur = get(id) if id else None
    if not cur:
        return "Error: no task %r." % (id,)
    return _format_task_detail(cur)


def t_task_list(thread: str = "", include_archived: bool = False, id: str = "") -> str:
    if id:
        return t_task_get(id=id)
    cfg = _server()._load_json("config.json") or {}
    days = cfg.get("task_auto_archive_days", 7)
    try:
        days = float(days)
    except (TypeError, ValueError):
        days = 7
    if days > 0:
        archive_done(older_than_days=days, manual_too=True)
    tasks = list_(thread=thread or None, include_archived=bool(include_archived))
    if not tasks:
        return "No tasks."
    return _table(tasks)


def t_task_archive(ids: Any = None) -> str:
    if isinstance(ids, str):
        ids = [i.strip() for i in ids.split(",") if i.strip()]
    if not ids:
        return "Error: ids is required."
    return "Archived %d task(s)." % archive(list(ids))


def t_task_share(thread: str = "") -> str:
    tasks = list_(thread=thread or None)
    head = "## Task departures" + (" — %s" % thread if thread else "")
    return head + "\n\n" + _table(tasks)
