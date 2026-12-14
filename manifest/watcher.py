"""Event-driven (zero-polling) kernel file watcher for open/subscribed HUD manifest threads.

Uses OS kernel file-change notifications (`select.kqueue()` with `EVFILT_VNODE` on
macOS/BSD) ONLY for threads with an active SSE subscriber. Zero `time.sleep` loops,
zero polling, 0% CPU when idle, and <10ms push latency whenever an IDE-driven store
file (Antigravity `.db`/`-wal`, Devin, Cursor, Claude/Pi `.jsonl`) is written.
"""
from __future__ import annotations

import os
import select
import threading
import time
from typing import Any

_LOCK = threading.Lock()
_STARTED = False
_PATH_CACHE: dict[str, tuple[float, str, str]] = {}  # thread -> (resolved_at, provider, path)
_STAMPS: dict[str, tuple[int, int, int, int]] = {}  # path -> (mtime_ns, size, wal_mtime_ns, wal_size)
_WAKE_R: int = -1
_WAKE_W: int = -1
_O_EVTONLY = getattr(os, "O_EVTONLY", os.O_RDONLY)


def _file_stamp(path: str) -> tuple[int, int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    wm, ws = 0, 0
    wal = path + "-wal"
    try:
        wst = os.stat(wal)
        wm, ws = wst.st_mtime_ns, wst.st_size
    except OSError:
        pass
    return (st.st_mtime_ns, st.st_size, wm, ws)


def _resolve_store(thread: str) -> tuple[str, str]:
    now = time.monotonic()
    cached = _PATH_CACHE.get(thread)
    if cached and now - cached[0] < 30.0:
        return cached[1], cached[2]
    prov, path = "", ""
    try:
        import server as _s
        chat = _s.resolve(thread, strict=False)
        if isinstance(chat, dict):
            prov = str(chat.get("source") or chat.get("provider") or "").strip().lower()
            path = str(chat.get("path") or "").strip()
    except Exception:
        pass
    _PATH_CACHE[thread] = (now, prov, path)
    return prov, path


def check_thread_once(thread: str, *, provider: str = "", path: str = "", base_dir: str | None = None) -> int:
    """Ingest a thread's backing file if its mtime/size/-wal changed, and push SSE notice."""
    if not path or not provider:
        rp, rpath = _resolve_store(thread)
        provider = provider or rp
        path = path or rpath
    if not path or not provider:
        return 0
    stamp = _file_stamp(path)
    if stamp is None:
        return 0
    prev = _STAMPS.get(path)
    if prev == stamp:
        return 0
    _STAMPS[path] = stamp
    try:
        from manifest import ingest
        appended = int(ingest.ingest_path(path, provider=provider, thread=thread, base_dir=base_dir, skip_live=True) or 0)
    except Exception:
        appended = 0
    if appended > 0:
        try:
            from hud_server import live_relay
            live_relay._handle_notice(thread)
        except Exception:
            pass
    return appended


def wake() -> None:
    """Wake the kqueue event loop so newly subscribed/unsubscribed threads are registered immediately."""
    w = _WAKE_W
    if w >= 0:
        try:
            os.write(w, b"1")
        except OSError:
            pass


def _active_threads() -> list[str]:
    try:
        from manifest.sse import get_default_broker
        broker = get_default_broker()
        with broker._lock:
            return [t for t, subs in broker._subscribers.items() if subs]
    except Exception:
        return []


def _watch_loop_kqueue() -> None:
    """Pure kernel-pushed EVFILT_VNODE loop (zero polling)."""
    global _WAKE_R, _WAKE_W
    kq = select.kqueue()
    r_fd, w_fd = os.pipe()
    os.set_blocking(r_fd, False)
    os.set_blocking(w_fd, False)
    _WAKE_R, _WAKE_W = r_fd, w_fd

    kq.control([select.kevent(r_fd, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)], 0)

    # fd -> (thread, provider, primary_path, watched_path)
    watched_fds: dict[int, tuple[str, str, str, str]] = {}
    path_to_fd: dict[str, int] = {}

    vnode_flags = (
        select.KQ_NOTE_WRITE
        | select.KQ_NOTE_EXTEND
        | select.KQ_NOTE_ATTRIB
        | select.KQ_NOTE_RENAME
        | select.KQ_NOTE_DELETE
    )

    def _sync_watches() -> None:
        threads = _active_threads()
        desired: dict[str, tuple[str, str, str]] = {}  # watch_path -> (thread, prov, primary_path)
        for tid in threads:
            prov, p = _resolve_store(tid)
            if not prov or not p:
                continue
            if os.path.exists(p):
                desired[p] = (tid, prov, p)
            wal = p + "-wal"
            if os.path.exists(wal):
                desired[wal] = (tid, prov, p)
            elif os.path.isdir(os.path.dirname(p)):
                # Watch parent dir when -wal doesn't exist yet so creation wakes us
                desired[os.path.dirname(p)] = (tid, prov, p)

        # Close removed watches
        for wp in list(path_to_fd.keys()):
            if wp not in desired:
                fd = path_to_fd.pop(wp)
                watched_fds.pop(fd, None)
                try:
                    os.close(fd)
                except OSError:
                    pass

        # Add new watches
        changelist = []
        for wp, (tid, prov, p) in desired.items():
            if wp in path_to_fd:
                continue
            try:
                fd = os.open(wp, _O_EVTONLY)
            except OSError:
                continue
            path_to_fd[wp] = fd
            watched_fds[fd] = (tid, prov, p, wp)
            changelist.append(
                select.kevent(
                    fd,
                    filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=vnode_flags,
                )
            )
        if changelist:
            try:
                kq.control(changelist, 0)
            except OSError:
                pass

    _sync_watches()
    while True:
        try:
            events = kq.control(None, 32, None)  # blocks in kernel until an OS event fires (0 polling)
        except InterruptedError:
            continue
        except OSError:
            break

        need_sync = False
        dirty_threads: dict[str, tuple[str, str]] = {}
        for ev in events:
            if ev.ident == r_fd:
                try:
                    while os.read(r_fd, 4096):
                        pass
                except OSError:
                    pass
                need_sync = True
                continue
            meta = watched_fds.get(ev.ident)
            if not meta:
                continue
            tid, prov, primary_path, wp = meta
            dirty_threads[tid] = (prov, primary_path)
            if ev.fflags & (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME):
                # Re-open replaced file on next sync
                path_to_fd.pop(wp, None)
                watched_fds.pop(ev.ident, None)
                try:
                    os.close(ev.ident)
                except OSError:
                    pass
                need_sync = True

        for tid, (prov, primary_path) in dirty_threads.items():
            try:
                check_thread_once(tid, provider=prov, path=primary_path)
            except Exception:
                pass

        if need_sync:
            _sync_watches()


def start() -> bool:
    """Start the zero-polling kernel watcher once per HUD process (macOS/BSD kqueue)."""
    global _STARTED
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("_SUBWAY_SANDBOX_INITIALIZED"):
        return False
    if not hasattr(select, "kqueue"):
        return False
    with _LOCK:
        if _STARTED:
            return True
        _STARTED = True
    t = threading.Thread(target=_watch_loop_kqueue, name="subway-manifest-kqueue", daemon=True)
    t.start()
    return True
