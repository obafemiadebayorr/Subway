"""Atomic materialized projection for a manifest thread (state.json).

Holds head_seq and era; era increments on compaction boundaries.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
from typing import Any

from .envelope import ManifestEvent
from .store import get_thread_dir, thread_lock

# Era boundaries: split with action "compacted", or compact_boundary.
ERA_BOUNDARY_KINDS: tuple[str, ...] = ("compact_boundary", "split")

_DEFAULT_STATE: dict[str, Any] = {"head_seq": 0, "era": 0, "eras": {}, "entities": {}}


def state_path(thread: str, base_dir: str | None = None) -> str:
    """Return the path to state.json for *thread*."""
    return os.path.join(get_thread_dir(thread, base_dir=base_dir), "state.json")


def _default_state() -> dict[str, Any]:
    return {"head_seq": 0, "era": 0, "eras": {}, "entities": {}}


def load_state(thread: str, base_dir: str | None = None) -> dict[str, Any]:
    """Load state.json; missing/corrupt file returns defaults, never raises."""
    # Prefer in-memory cached state (coalesced writes).
    try:
        key = _state_cache_key(thread, base_dir=base_dir)
        with _STATE_CACHE_LOCK:
            cached = _STATE_CACHE.get(key)
        if cached is not None:
            st = copy.deepcopy(cached["state"])
            try:
                from .store import pending_head_seq

                st["head_seq"] = max(int(st.get("head_seq", 0)), pending_head_seq(thread, base_dir=base_dir))
            except Exception:
                pass
            return st
    except Exception:
        pass

    path = state_path(thread, base_dir=base_dir)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return _default_state()
        # Ensure required keys have sane defaults
        state = _default_state()
        state.update(data)
        if not isinstance(state.get("eras"), dict):
            state["eras"] = {}
        if not isinstance(state.get("entities"), dict):
            state["entities"] = {}
        try:
            state["head_seq"] = int(state.get("head_seq", 0))
        except Exception:
            state["head_seq"] = 0
        try:
            from .store import pending_head_seq

            state["head_seq"] = max(state["head_seq"], pending_head_seq(thread, base_dir=base_dir))
        except Exception:
            pass
        try:
            state["era"] = int(state.get("era", 0))
        except Exception:
            state["era"] = 0
        return state
    except Exception:
        d = _default_state()
        try:
            from .store import pending_head_seq

            d["head_seq"] = pending_head_seq(thread, base_dir=base_dir)
        except Exception:
            pass
        return d


def save_state(thread: str, state: dict[str, Any], base_dir: str | None = None, *, durable: bool = True) -> None:
    """Atomically persist *state* to state.json (temp + flush + fsync + os.replace)."""
    path = state_path(thread, base_dir=base_dir)
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory or ".", prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, sort_keys=True)
            f.flush()
            if durable:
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
    # Keep in-memory cache consistent with explicit saves.
    try:
        key = _state_cache_key(thread, base_dir=base_dir)
        with _STATE_CACHE_LOCK:
            c = _STATE_CACHE.get(key)
            if c is not None:
                c["state"] = copy.deepcopy(state)
                c["pending"] = 0
                c["last_save"] = _time.monotonic()
    except Exception:
        pass


def _event_kind(event: ManifestEvent) -> str:
    block = event.block if isinstance(event.block, dict) else {}
    kind = block.get("type")
    return kind if isinstance(kind, str) else ""


def _is_era_boundary(event: ManifestEvent) -> bool:
    kind = _event_kind(event)
    if kind not in ERA_BOUNDARY_KINDS:
        return False
    if kind == "split":
        block = event.block if isinstance(event.block, dict) else {}
        return block.get("action") == "compacted"
    # compact_boundary
    return True


def apply_event(state: dict[str, Any], event: ManifestEvent) -> dict[str, Any]:
    """Pure: apply *event* to *state* and return the updated state.

    - head_seq = max(head_seq, event.seq)
    - on era boundary (split with action compacted, or compact_boundary):
      era += 1 and eras[str(era)] = {start_seq, summary_event_id, ts}
    - if block.entity_id is a non-empty string, entities[entity_id] is replaced
      only when event.seq >= stored seq (older/out-of-order replay ignored).
    """
    out = dict(state)
    # copy eras/entities dicts to keep pure/no-shared-mutation
    eras = out.get("eras")
    out["eras"] = dict(eras) if isinstance(eras, dict) else {}
    entities = out.get("entities")
    out["entities"] = dict(entities) if isinstance(entities, dict) else {}

    try:
        seq = int(event.seq) if event.seq is not None else 0
    except Exception:
        seq = 0
    try:
        head = int(out.get("head_seq", 0))
    except Exception:
        head = 0
    out["head_seq"] = max(head, seq)

    if _is_era_boundary(event):
        try:
            era = int(out.get("era", 0))
        except Exception:
            era = 0
        era += 1
        out["era"] = era
        out["eras"][str(era)] = {
            "start_seq": seq,
            "summary_event_id": event.id,
            "ts": event.ts,
        }

    block = event.block if isinstance(event.block, dict) else {}
    entity_id = block.get("entity_id")
    if isinstance(entity_id, str) and entity_id:
        existing = out["entities"].get(entity_id)
        existing_seq = None
        if isinstance(existing, dict):
            try:
                existing_seq = int(existing.get("seq", 0))
            except Exception:
                existing_seq = 0
        if existing_seq is None or seq >= existing_seq:
            out["entities"][entity_id] = {
                "seq": seq,
                "id": event.id,
                "kind": _event_kind(event),
                "block": copy.deepcopy(block),
            }
    return out


import time as _time

_STATE_CACHE: dict[str, dict[str, Any]] = {}
_STATE_CACHE_LOCK = __import__("threading").Lock()
_STATE_SAVE_MAX_ENTRIES = 200
_STATE_SAVE_MAX_INTERVAL_S = 0.5


def _state_cache_key(thread: str, base_dir: str | None = None) -> str:
    from .store import get_thread_dir

    return __import__("os").path.abspath(os.path.join(get_thread_dir(thread, base_dir=base_dir), "state.json"))


def _file_stamp(path: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _get_cached_state(thread: str, base_dir: str | None = None) -> dict[str, Any] | None:
    key = _state_cache_key(thread, base_dir=base_dir)
    disk_stamp = _file_stamp(key)
    with _STATE_CACHE_LOCK:
        cached = _STATE_CACHE.get(key)
        if cached is None:
            return None
        # If another process updated state.json on disk, invalidate stale cache.
        if disk_stamp is not None and cached.get("stamp") != disk_stamp:
            _STATE_CACHE.pop(key, None)
            return None
        return __import__("copy").deepcopy(cached["state"])


def _should_save_state(thread: str, base_dir: str | None = None) -> bool:
    key = _state_cache_key(thread, base_dir=base_dir)
    with _STATE_CACHE_LOCK:
        cached = _STATE_CACHE.get(key)
        if cached is None:
            return True
        now = _time.monotonic()
        pending = cached.get("pending", 0)
        last = cached.get("last_save", now)
        return pending >= _STATE_SAVE_MAX_ENTRIES or (now - last) >= _STATE_SAVE_MAX_INTERVAL_S


def flush_state(thread: str, base_dir: str | None = None) -> None:
    key = _state_cache_key(thread, base_dir=base_dir)
    with _STATE_CACHE_LOCK:
        cached = _STATE_CACHE.get(key)
        if not cached:
            return
        pending = cached.get("pending", 0)
        if pending <= 0:
            return
        state = __import__("copy").deepcopy(cached["state"])
        saved_pending = pending
    save_state(thread, state, base_dir=base_dir, durable=False)
    new_stamp = _file_stamp(key)
    with _STATE_CACHE_LOCK:
        c = _STATE_CACHE.get(key)
        if c is not None:
            c["pending"] = max(0, c.get("pending", 0) - saved_pending)
            c["last_save"] = _time.monotonic()
            c["stamp"] = new_stamp


def update_state(thread: str, event: ManifestEvent, base_dir: str | None = None) -> dict[str, Any]:
    """Load, apply, save under thread_lock; returns updated state."""
    with thread_lock(thread, base_dir=base_dir):
        key = _state_cache_key(thread, base_dir=base_dir)
        cached = _get_cached_state(thread, base_dir=base_dir)
        if cached is not None:
            state = cached
            with _STATE_CACHE_LOCK:
                stamp = (_STATE_CACHE.get(key) or {}).get("stamp")
        else:
            # The stamp of the disk copy this state came from: a later stamp change means
            # another process wrote, and only then is the cache stale.
            stamp = _file_stamp(key)
            with _STATE_CACHE_LOCK:
                _STATE_CACHE.pop(key, None)
            state = load_state(thread, base_dir=base_dir)  # cache dropped above: reads disk
        state = apply_event(state, event)
        with _STATE_CACHE_LOCK:
            prev = _STATE_CACHE.get(key, {})
            _STATE_CACHE[key] = {
                "state": __import__("copy").deepcopy(state),
                "pending": prev.get("pending", 0) + 1,
                "last_save": prev.get("last_save", _time.monotonic()),
                "stamp": stamp,
                "thread": thread,
                "base_dir": base_dir,
            }
        if _should_save_state(thread, base_dir=base_dir):
            flush_state(thread, base_dir=base_dir)
        return state


import atexit


def _flush_all_states() -> None:
    try:
        with _STATE_CACHE_LOCK:
            snapshot = [(v.get("thread"), v.get("base_dir"), __import__("copy").deepcopy(v.get("state"))) for v in _STATE_CACHE.values() if v.get("pending", 0) > 0]
        for thread, base_dir, state in snapshot:
            try:
                save_state(thread, state, base_dir=base_dir, durable=False)
            except Exception:
                pass
    except Exception:
        pass


atexit.register(_flush_all_states)
