from __future__ import annotations

import contextlib
import copy
import json
import os
import tempfile
import threading
import time
from typing import Any, Iterator, Mapping

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

CURSORS_FILENAME = "ingest_cursors.json"

_MODULE_LOCK = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}


def _base_dir(base_dir: str | None) -> str:
    if base_dir is not None:
        return base_dir
    return os.environ.get("SUBWAY_DIR", os.path.expanduser("~/.subway"))


def cursors_path(base_dir: str | None = None) -> str:
    return os.path.join(_base_dir(base_dir), CURSORS_FILENAME)


def _get_lock(path: str) -> threading.RLock:
    key = os.path.abspath(path)
    with _MODULE_LOCK:
        rlock = _PATH_LOCKS.get(key)
        if rlock is None:
            rlock = threading.RLock()
            _PATH_LOCKS[key] = rlock
        return rlock


@contextlib.contextmanager
def _cursors_lock(path: str) -> Iterator[None]:
    """Cross-process + in-process lock for ingest_cursors.json."""
    rlock = _get_lock(path)
    with rlock:
        lock_path = os.path.abspath(path) + ".lock"
        directory = os.path.dirname(lock_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        fh = None
        try:
            fh = open(lock_path, "a+", encoding="utf-8")
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            elif msvcrt is not None:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            yield
        finally:
            if fh is not None:
                try:
                    if fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    elif msvcrt is not None:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
                try:
                    fh.close()
                except Exception:
                    pass


def make_cursor_key(provider: str, source_key: str) -> str:
    return f"{provider}::{source_key}"


def _load_raw(base_dir: str | None = None) -> dict[str, Any]:
    path = cursors_path(base_dir=base_dir)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    cursors = data.get("cursors")
    if not isinstance(cursors, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in cursors.items():
        if isinstance(k, str) and isinstance(v, Mapping):
            out[k] = {kk: copy.deepcopy(vv) for kk, vv in v.items()}
    return out


def load_cursors(base_dir: str | None = None) -> dict[str, dict[str, Any]]:
    path = cursors_path(base_dir=base_dir)
    with _get_lock(path):
        return _load_raw(base_dir=base_dir)


def save_cursors(cursors: Mapping[str, Mapping[str, Any]], base_dir: str | None = None) -> str:
    path = cursors_path(base_dir=base_dir)
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    payload = {
        "version": 1,
        "updated_at": time.time(),
        "cursors": {k: {kk: vv for kk, vv in v.items()} for k, v in cursors.items()},
    }
    with _get_lock(path):
        fd, tmp = tempfile.mkstemp(dir=directory or ".", prefix=".cursors-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.close(fd)
            except Exception:
                pass
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
    return path


def get_cursor(provider: str, source_key: str, *, base_dir: str | None = None) -> dict[str, Any] | None:
    key = make_cursor_key(provider, source_key)
    with _get_lock(cursors_path(base_dir=base_dir)):
        data = _load_raw(base_dir=base_dir)
    val = data.get(key)
    if isinstance(val, Mapping):
        return {k: copy.deepcopy(v) for k, v in val.items()}
    return None


def set_cursor(provider: str, source_key: str, cursor: Mapping[str, Any], *, base_dir: str | None = None) -> dict[str, Any]:
    key = make_cursor_key(provider, source_key)
    path = cursors_path(base_dir=base_dir)
    with _cursors_lock(path):
        data = _load_raw(base_dir=base_dir)
        data[key] = {k: copy.deepcopy(v) for k, v in cursor.items()}
        save_cursors(data, base_dir=base_dir)
    return {k: copy.deepcopy(v) for k, v in cursor.items()}


def delete_cursor(provider: str, source_key: str, *, base_dir: str | None = None) -> bool:
    key = make_cursor_key(provider, source_key)
    path = cursors_path(base_dir=base_dir)
    with _cursors_lock(path):
        data = _load_raw(base_dir=base_dir)
        if key in data:
            del data[key]
            save_cursors(data, base_dir=base_dir)
            return True
        return False


class CursorStore:
    def __init__(self, base_dir: str | None = None):
        self.base_dir = base_dir

    def get(self, provider: str, source_key: str) -> dict[str, Any] | None:
        return get_cursor(provider, source_key, base_dir=self.base_dir)

    def set(self, provider: str, source_key: str, cursor: Mapping[str, Any]) -> dict[str, Any]:
        return set_cursor(provider, source_key, cursor, base_dir=self.base_dir)

    def delete(self, provider: str, source_key: str) -> bool:
        return delete_cursor(provider, source_key, base_dir=self.base_dir)

    def all(self) -> dict[str, dict[str, Any]]:
        return load_cursors(base_dir=self.base_dir)

    def reload(self) -> None:
        pass
