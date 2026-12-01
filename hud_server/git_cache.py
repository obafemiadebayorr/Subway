"""Thread-safe git result cache with TTL for the HUD server.

Stdlib only. Never forks git on the request thread unless sync_on_miss=True.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Optional

# key -> (ts, value)
_CACHE: dict[Any, tuple[float, Any]] = {}
_LOCK = threading.Lock()
_INFLIGHT: set[Any] = set()

# is_git_repo cache: realpath -> (ts, bool)
_GIT_REPO_CACHE: dict[str, tuple[float, bool]] = {}
_GIT_REPO_LOCK = threading.Lock()


def _spawn_refresh(key: Any, fn: Callable[[], Any]) -> bool:
    """Spawn a single-flight background daemon refresh for key. Returns True if spawned."""
    with _LOCK:
        if key in _INFLIGHT:
            return False
        _INFLIGHT.add(key)

    def _run() -> None:
        try:
            val = fn()
            with _LOCK:
                _CACHE[key] = (time.time(), val)
        except Exception:
            pass
        finally:
            with _LOCK:
                _INFLIGHT.discard(key)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return True


def cached_git(
    key: Any,
    ttl: float,
    fn: Callable[[], Any],
    default: Any = None,
    sync_on_miss: bool = False,
) -> Any:
    """Thread-safe cached git result.

    - Fresh hit (now - ts < ttl): return cached value immediately.
    - Stale hit: return stale value immediately and spawn at most one
      background daemon thread per key to refresh.
    - Cold miss: if sync_on_miss=True, run fn() and cache; if False, spawn
      single-flight background daemon thread and return default immediately.
    - Never crashes if fn() raises; always clears _inflight in finally.
    """
    now = time.time()
    with _LOCK:
        entry = _CACHE.get(key)
    if entry is not None:
        ts, val = entry
        if now - ts < ttl:
            return val
        # Stale hit: return stale, refresh in background
        _spawn_refresh(key, fn)
        return val

    # Cold miss
    if sync_on_miss:
        with _LOCK:
            if key in _INFLIGHT:
                # Another thread is filling it; return default
                return default
            _INFLIGHT.add(key)
        try:
            val = fn()
            with _LOCK:
                _CACHE[key] = (time.time(), val)
            return val
        except Exception:
            return default
        finally:
            with _LOCK:
                _INFLIGHT.discard(key)

    _spawn_refresh(key, fn)
    return default


def invalidate(key: Any = None, prefix: Any = None) -> None:
    """Invalidate cache entries by exact key or by string prefix on str(key)."""
    with _LOCK:
        if key is not None:
            _CACHE.pop(key, None)
            _INFLIGHT.discard(key)
            return
        if prefix is not None:
            p = str(prefix)
            to_del = [k for k in _CACHE if str(k).startswith(p)]
            for k in to_del:
                _CACHE.pop(k, None)
                _INFLIGHT.discard(k)
            return
        _CACHE.clear()
        _INFLIGHT.clear()


def clear() -> None:
    """Clear all caches, including is_git_repo cache."""
    invalidate()
    with _GIT_REPO_LOCK:
        _GIT_REPO_CACHE.clear()


def is_git_repo(path: str, ttl: float = 60.0) -> bool:
    """Pure-Python git repo check: walk up parents looking for .git. Cached per realpath."""
    if not path or not os.path.isdir(path):
        return False
    real = os.path.realpath(path)
    now = time.time()
    with _GIT_REPO_LOCK:
        entry = _GIT_REPO_CACHE.get(real)
        if entry is not None and now - entry[0] < ttl:
            return entry[1]

    cur = real
    found = False
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            found = True
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent

    with _GIT_REPO_LOCK:
        _GIT_REPO_CACHE[real] = (time.time(), found)
    return found
