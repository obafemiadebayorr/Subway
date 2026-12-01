"""Block until a file changes, using the OS's own change notification (no polling).

kqueue on macOS/BSD, inotify on Linux, FindFirstChangeNotification on Windows.
Returns True when the file was written to before the timeout, False otherwise
(including when no notification API is available: the caller then simply
falls back to the next hook).
"""

from __future__ import annotations

import os
import sys


def wait_for_change(path: str, timeout: float, known_size: int | None = None) -> bool:
    """*known_size*: the size the caller last saw.  It is compared once the watch
    is registered, so a write that landed before the watch still counts."""
    try:
        if sys.platform == "win32":
            return _wait_windows(path, timeout, known_size)
        import select

        if hasattr(select, "kqueue"):
            return _wait_kqueue(path, timeout, known_size)
        if sys.platform.startswith("linux"):
            return _wait_inotify(path, timeout, known_size)
    except Exception:
        return False
    return False


def _grew(path: str, known_size: int | None) -> bool:
    if known_size is None:
        return False
    try:
        return os.path.getsize(path) != known_size
    except OSError:
        return False


def _wait_kqueue(path: str, timeout: float, known_size: int | None = None) -> bool:
    import select

    fd = os.open(path, getattr(os, "O_EVTONLY", os.O_RDONLY))
    kq = select.kqueue()
    try:
        ev = select.kevent(fd, filter=select.KQ_FILTER_VNODE,
                           flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                           fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND)
        kq.control([ev], 0, 0)
        if _grew(path, known_size):
            return True
        return bool(kq.control(None, 1, max(0.0, timeout)))
    finally:
        kq.close()
        os.close(fd)


def _wait_inotify(path: str, timeout: float, known_size: int | None = None) -> bool:
    import ctypes
    import select

    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_NONBLOCK)
    if fd < 0:
        return False
    try:
        IN_MODIFY = 0x00000002
        if libc.inotify_add_watch(fd, os.fsencode(path), IN_MODIFY) < 0:
            return False
        if _grew(path, known_size):
            return True
        ready, _, _ = select.select([fd], [], [], max(0.0, timeout))
        return bool(ready)
    finally:
        os.close(fd)


def _wait_windows(path: str, timeout: float, known_size: int | None = None) -> bool:
    import ctypes

    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    k32.FindFirstChangeNotificationW.restype = ctypes.c_void_p
    FILE_NOTIFY_CHANGE_SIZE, FILE_NOTIFY_CHANGE_LAST_WRITE = 0x8, 0x10
    h = k32.FindFirstChangeNotificationW(os.path.dirname(os.path.abspath(path)), False,
                                         FILE_NOTIFY_CHANGE_SIZE | FILE_NOTIFY_CHANGE_LAST_WRITE)
    if not h or h == ctypes.c_void_p(-1).value:
        return False
    try:
        if _grew(path, known_size):
            return True
        return k32.WaitForSingleObject(ctypes.c_void_p(h), int(max(0.0, timeout) * 1000)) == 0
    finally:
        k32.FindCloseChangeNotification(ctypes.c_void_p(h))
