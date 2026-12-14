from __future__ import annotations
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator, Mapping
from manifest.envelope import ManifestEvent, from_dict, from_json, to_json, to_dict
from models.heuristics import _SECRET_PATTERN

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None  # type: ignore[assignment]

# Module-level lock state for per-thread locking (see thread_lock).
_MODULE_LOCK = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_LOCK_STATE = threading.local()

FSYNC_MAX_EVENTS = 64
FSYNC_MAX_INTERVAL_S = 0.1
TERMINAL_BLOCK_TYPES = frozenset({"handoff", "fork_to", "forked_from", "revert", "turn_end"})
TERMINAL_WORKER_STATUSES = frozenset({"completed", "failed", "stopped", "merged", "budget_stopped", "timed_out"})
TERMINAL_TURN_STATES = frozenset({"end", "ended", "completed", "done"})
_FSYNC_STATE: dict[str, dict[str, Any]] = {}

STATE_FLUSH_MAX_EVENTS = 64
STATE_FLUSH_MAX_INTERVAL_S = 0.5

# Bumped +1: threads ingested before 6ef6544c (bulletless attachment lines in
# `=== ATTACHMENTS ===` sections) re-ingest once so raw paths re-render as real
# attachments/image thumbnails. Readers add their own per-reader version on top
# (see manifest.ingest rv handling).
READER_VERSION = 1
_HEAD_STATE: dict[str, dict[str, Any]] = {}  # abs manifest path -> {head, flushed, last}
_HEAD_STATE_LOCK = threading.Lock()  # used by the flush path; the merged branch referenced it undefined
_HEAD_LOCK = threading.Lock()

_LOG_CACHE: dict[str, dict[str, Any]] = {}
_LOG_CACHE_LOCK = threading.Lock()


def _ids_path(manifest_path: str) -> str:
    return manifest_path + ".ids"


def _load_ids_sidecar(manifest_path: str) -> tuple[int, dict[str, int]]:
    """Load (max_seq, id_offsets) from manifest.ids. Skips corrupt lines."""
    max_seq = 0
    id_offsets: dict[str, int] = {}
    p = _ids_path(manifest_path)
    if not os.path.exists(p):
        return 0, {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line:
                    continue
                parts = line.split("\t")
                if len(parts) != 3:
                    continue
                try:
                    off = int(parts[0])
                    seq = int(parts[1])
                    eid = parts[2]
                except Exception:
                    continue
                if off < 0 or not eid:
                    continue
                id_offsets[eid] = off
                if seq > max_seq:
                    max_seq = seq
    except Exception:
        return 0, {}
    return max_seq, id_offsets


def _scan_manifest_ids(manifest_path: str, start_offset: int = 0) -> tuple[int, dict[str, int], int]:
    """Scan manifest.jsonl from start_offset, returning (max_seq, id_offsets, end_offset)."""
    max_seq = 0
    id_offsets: dict[str, int] = {}
    end_offset = start_offset
    if not os.path.exists(manifest_path):
        return 0, {}, 0
    with open(manifest_path, "r", encoding="utf-8") as f:
        f.seek(start_offset)
        while True:
            line_start = f.tell()
            line = f.readline()
            if not line:
                end_offset = f.tell()
                break
            end_offset = f.tell()
            stripped = line.strip()
            if not stripped:
                continue
            try:
                data = json.loads(stripped)
            except Exception:
                continue
            if not isinstance(data, dict):  # a bare `null` or other non-event line must not stop the reader
                continue
            s = data.get("seq")
            if isinstance(s, int) and not isinstance(s, bool) and s > max_seq:
                max_seq = s
            eid = data.get("id")
            if isinstance(eid, str) and eid:
                id_offsets[eid] = line_start
    return max_seq, id_offsets, end_offset


def _rebuild_ids_sidecar(manifest_path: str, id_offsets: dict[str, int], seq_by_id: dict[str, int] | None = None) -> None:
    """Rewrite manifest.ids from id_offsets. Best-effort."""
    p = _ids_path(manifest_path)
    try:
        with open(p, "w", encoding="utf-8") as f:
            # Write in offset order for determinism
            for eid, off in sorted(id_offsets.items(), key=lambda kv: kv[1]):
                seq = 0
                if seq_by_id and eid in seq_by_id:
                    seq = seq_by_id[eid]
                f.write(f"{off}\t{seq}\t{eid}\n")
    except Exception:
        pass


def _stat_manifest(manifest_path: str) -> tuple[int | None, int | None]:
    try:
        st = os.stat(manifest_path)
        return st.st_ino, st.st_size
    except Exception:
        return None, None


def _sync_cache_locked(manifest_path: str, thread: str | None = None, base_dir: str | None = None) -> dict[str, Any]:
    """Sync cache entry. Caller must hold _LOG_CACHE_LOCK."""
    abs_manifest_path = os.path.abspath(manifest_path)
    ino, size = _stat_manifest(manifest_path)
    cached = _LOG_CACHE.get(abs_manifest_path)

    # Warm: same file identity and size
    if cached is not None and ino is not None and cached.get("ino") == ino and cached.get("size") == size:
        # Ensure ids sidecar is present; if missing, rebuild once from manifest
        if not os.path.exists(_ids_path(manifest_path)) and size > 0:
            max_seq, id_offsets, _ = _scan_manifest_ids(manifest_path, 0)
            # build seq_by_id for sidecar
            seq_by_id: dict[str, int] = {}
            # We got max_seq but not per-id seq; rescan to build seq_by_id cheaply? 
            # Instead, store seq in cache as unknown per id; write sidecar with seq=0 is bad.
            # Better: scan once and capture seq.
            max_seq2, id_offsets2, seq_by_id2, _ = _scan_manifest_ids_full(manifest_path, 0)
            _rebuild_ids_sidecar(manifest_path, id_offsets2, seq_by_id2)
            cached["max_seq"] = max(cached.get("max_seq", 0), max_seq2)
            cached["id_offsets"] = id_offsets2
            cached["seq_by_id"] = seq_by_id2
        return cached

    # Stale or missing: rebuild
    max_seq = 0
    id_offsets: dict[str, int] = {}
    seq_by_id: dict[str, int] = {}

    if ino is not None and size is not None:
        ids_p = _ids_path(manifest_path)
        if os.path.exists(ids_p):
            max_seq, id_offsets = _load_ids_sidecar(manifest_path)
            # Rebuild seq_by_id by a quick scan? No - avoid full JSON parse.
            # We can store seq in id_offsets? No, format is dict[str,int].
            # Keep seq_by_id in cache only; on cold load from ids we don't know per-id seq except max.
            # That's fine - we only need max_seq and id_offsets for O(1).
            # Tail-scan only new bytes if manifest grew beyond last indexed offset.
            last_off = max(id_offsets.values()) if id_offsets else 0
            if size > last_off:
                # scan only from last indexed offset
                t_max, t_ids, t_seq_by_id, _ = _scan_manifest_ids_full(manifest_path, last_off)
                if t_max > max_seq:
                    max_seq = t_max
                id_offsets.update(t_ids)
                seq_by_id.update(t_seq_by_id)
            # If manifest was truncated/replaced (size < last_off or inode changed) we already took rebuild path? 
            # inode changed is handled by condition above; size < cached size also stale.
        else:
            # No sidecar: if manifest exists, scan once (unavoidable) and create sidecar
            max_seq, id_offsets, seq_by_id, _ = _scan_manifest_ids_full(manifest_path, 0)
            if size > 0:
                _rebuild_ids_sidecar(manifest_path, id_offsets, seq_by_id)
    else:
        # manifest missing
        max_seq = 0
        id_offsets = {}
        seq_by_id = {}

    # Consistency fallback from state
    if thread is not None:
        try:
            from manifest.state import load_state as _load_state
            st_load = _load_state(thread, base_dir=base_dir)
            hs = st_load.get("head_seq", 0) if isinstance(st_load, dict) else 0
            if isinstance(hs, int) and not isinstance(hs, bool) and hs > max_seq:
                max_seq = hs
        except Exception:
            pass

    entry = {"ino": ino, "size": size if size is not None else 0, "max_seq": max_seq, "id_offsets": id_offsets, "seq_by_id": seq_by_id}
    _LOG_CACHE[abs_manifest_path] = entry
    return entry


def _scan_manifest_ids_full(manifest_path: str, start_offset: int = 0) -> tuple[int, dict[str, int], dict[str, int], int]:
    """Scan manifest.jsonl from start_offset, returning (max_seq, id_offsets, seq_by_id, end_offset)."""
    max_seq = 0
    id_offsets: dict[str, int] = {}
    seq_by_id: dict[str, int] = {}
    end_offset = start_offset
    if not os.path.exists(manifest_path):
        return 0, {}, {}, 0
    with open(manifest_path, "r", encoding="utf-8") as f:
        f.seek(start_offset)
        while True:
            line_start = f.tell()
            line = f.readline()
            if not line:
                end_offset = f.tell()
                break
            end_offset = f.tell()
            stripped = line.strip()
            if not stripped:
                continue
            try:
                data = json.loads(stripped)
            except Exception:
                continue
            if not isinstance(data, dict):  # a bare `null` or other non-event line must not stop the reader
                continue
            s = data.get("seq")
            if isinstance(s, int) and not isinstance(s, bool):
                if s > max_seq:
                    max_seq = s
            else:
                s = None
            eid = data.get("id")
            if isinstance(eid, str) and eid:
                id_offsets[eid] = line_start
                if isinstance(s, int) and not isinstance(s, bool):
                    seq_by_id[eid] = s
    return max_seq, id_offsets, seq_by_id, end_offset


def _get_or_sync_cache(thread: str, base_dir: str | None = None) -> tuple[str, dict[str, Any]]:
    tdir = get_thread_dir(thread, base_dir=base_dir)
    manifest_path = os.path.join(tdir, "manifest.jsonl")
    abs_manifest_path = os.path.abspath(manifest_path)
    with _LOG_CACHE_LOCK:
        ino, size = _stat_manifest(manifest_path)
        cached = _LOG_CACHE.get(abs_manifest_path)
        if cached is not None and ino is not None and cached.get("ino") == ino and cached.get("size") == size:
            return abs_manifest_path, cached
        # external growth (size > cached size, same ino) -> tail-scan only new bytes
        if cached is not None and ino is not None and cached.get("ino") == ino and isinstance(size, int) and isinstance(cached.get("size"), int) and size > cached["size"]:
            t_max, t_ids, t_seq_by_id, end_off = _scan_manifest_ids_full(manifest_path, cached["size"])
            if t_max > cached.get("max_seq", 0):
                cached["max_seq"] = t_max
            cached["id_offsets"].update(t_ids)
            cached.setdefault("seq_by_id", {}).update(t_seq_by_id)
            cached["size"] = size
            # append to ids sidecar for tail entries
            if t_ids:
                try:
                    with open(_ids_path(manifest_path), "a", encoding="utf-8") as ids_f:
                        for eid, off in sorted(t_ids.items(), key=lambda kv: kv[1]):
                            seq = t_seq_by_id.get(eid, 0)
                            ids_f.write(f"{off}\t{seq}\t{eid}\n")
                except Exception:
                    pass
            return abs_manifest_path, cached
        entry = _sync_cache_locked(manifest_path, thread=thread, base_dir=base_dir)
        return abs_manifest_path, entry


def clear_cache(thread: str | None = None, base_dir: str | None = None) -> None:
    """Clear in-memory log cache. If thread is None, clear all."""
    with _LOG_CACHE_LOCK:
        if thread is None:
            _LOG_CACHE.clear()
        else:
            tdir = get_thread_dir(thread, base_dir=base_dir)
            manifest_path = os.path.join(tdir, "manifest.jsonl")
            _LOG_CACHE.pop(os.path.abspath(manifest_path), None)
    try:
        from manifest.state import flush_state as flush_coalesced_state, _flush_all_states
        if thread is None:
            _flush_all_states()
        else:
            flush_coalesced_state(thread, base_dir=base_dir)
    except Exception:
        pass
    if thread is not None:
        flush_state_head(thread, base_dir=base_dir)
    else:
        # best-effort flush all head states
        with _HEAD_STATE_LOCK:
            head_keys = list(_HEAD_STATE.keys())
        for k in head_keys:
            st = _HEAD_STATE.get(k) or {}
            t = st.get("thread")
            bd = st.get("base_dir")
            if isinstance(t, str):
                try:
                    flush_state_head(t, base_dir=bd)
                except Exception:
                    pass


def _get_cached_log(thread: str, base_dir: str | None = None) -> dict[str, Any]:
    """Return the cache entry for this thread's manifest, syncing if needed."""
    tdir = get_thread_dir(thread, base_dir=base_dir)
    manifest_path = os.path.join(tdir, "manifest.jsonl")
    abs_manifest_path = os.path.abspath(manifest_path)
    with _LOG_CACHE_LOCK:
        # If already synced and file unchanged, just return
        if abs_manifest_path in _LOG_CACHE:
            # Quick stat check to guard against external truncation
            try:
                st = os.stat(manifest_path)
                if _LOG_CACHE[abs_manifest_path].get("ino") == st.st_ino and _LOG_CACHE[abs_manifest_path].get("size") == st.st_size:
                    return _LOG_CACHE[abs_manifest_path]
            except Exception:
                pass
            # stat mismatch => sync
        # Sync and store
        entry = _sync_cache(manifest_path, thread=thread, base_dir=base_dir)
        _LOG_CACHE[abs_manifest_path] = entry
        return entry


def _clear_cached_log(abs_manifest_path: str) -> None:
    """Remove cache entry for *abs_manifest_path* (for test cold-reload)."""
    with _LOG_CACHE_LOCK:
        _LOG_CACHE.pop(abs_manifest_path, None)
    """Return (or create) the RLock for ``lock_key`` under the module lock."""
    with _MODULE_LOCK:
        rlock = _THREAD_LOCKS.get(lock_key)
        if rlock is None:
            rlock = threading.RLock()
            _THREAD_LOCKS[lock_key] = rlock
        return rlock


def _get_thread_rlock(lock_key: str) -> threading.RLock:
    with _MODULE_LOCK:  # restored: bbc89a68 deleted it but thread_lock still calls it
        return _THREAD_LOCKS.setdefault(lock_key, threading.RLock())


def _acquire_file_lock(lock_path: str) -> Any:
    """Acquire an exclusive cross-process file lock. Returns a handle or None."""
    if fcntl is not None:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o666)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return ("fcntl", fd)
    if msvcrt is not None:
        f = open(lock_path, "a+b")
        f.seek(0)
        if os.path.getsize(lock_path) == 0:
            f.write(b"\0")
            f.flush()
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        return ("msvcrt", f)
    return None


def _release_file_lock(handle: Any) -> None:
    """Release a handle from ``_acquire_file_lock``."""
    if handle is None:
        return
    kind, target = handle
    if kind == "fcntl":
        fcntl.flock(target, fcntl.LOCK_UN)
        os.close(target)
    elif kind == "msvcrt":
        target.seek(0)
        msvcrt.locking(target.fileno(), msvcrt.LK_UNLCK, 1)
        target.close()


@contextmanager
def thread_lock(thread: str, base_dir: str | None = None) -> Iterator[None]:
    """Serialize writers per thread: per-Python-thread RLock + cross-process
    file lock. Reentrant on the same thread (tracked via ``_LOCK_STATE``), so
    nested ``with thread_lock(...)`` on one thread does not deadlock on flock."""
    tdir = get_thread_dir(thread, base_dir=base_dir)
    lock_key = os.path.abspath(tdir)
    rlock = _get_thread_rlock(lock_key)
    depths = getattr(_LOCK_STATE, "depths", None)
    if depths is None:
        depths = _LOCK_STATE.depths = {}
    depth = depths.get(lock_key, 0)
    file_handle: Any = None
    if depth == 0:
        file_handle = _acquire_file_lock(os.path.join(tdir, "manifest.lock"))
    rlock.acquire()
    depths[lock_key] = depth + 1
    try:
        yield
    finally:
        depths[lock_key] -= 1
        if depths[lock_key] == 0:
            depths.pop(lock_key, None)
            if file_handle is not None:
                try:
                    _release_file_lock(file_handle)
                except Exception:
                    pass
        rlock.release()

def get_thread_dir(thread: str, base_dir: str | None = None) -> str:
    root = base_dir if base_dir is not None else os.environ.get("SUBWAY_DIR", os.path.expanduser("~/.subway"))
    tdir = os.path.join(root, "threads", thread)
    os.makedirs(tdir, exist_ok=True)
    return tdir

def is_terminal_event(event: ManifestEvent | Mapping[str, Any]) -> bool:
    if isinstance(event, ManifestEvent):
        block = event.block
    elif isinstance(event, Mapping):
        block = event.get("block")
    else:
        return False
    if not isinstance(block, Mapping):
        return False
    btype = block.get("type")
    if btype in TERMINAL_BLOCK_TYPES:
        return True
    if btype == "worker" and block.get("status") in TERMINAL_WORKER_STATUSES:
        return True
    if btype == "turn" and (
        block.get("phase") in TERMINAL_TURN_STATES
        or block.get("status") in TERMINAL_TURN_STATES
        or block.get("action") in TERMINAL_TURN_STATES
        or block.get("ended") is True
    ):
        return True
    if block.get("terminal") is True:
        return True
    return False


REDACTED_PLACEHOLDER = "[REDACTED]"


def scrub_text(text: str) -> tuple[str, bool]:
    changed = False

    def _repl(m: "re.Match[str]") -> str:
        nonlocal changed
        changed = True
        if m.lastindex and m.group(1) is not None:
            # preserve key prefix, replace only captured value
            start = m.start(1)
            end = m.end(1)
            # rebuild match string with placeholder in value span
            return m.group(0)[: start - m.start()] + REDACTED_PLACEHOLDER + m.group(0)[end - m.start():]
        return REDACTED_PLACEHOLDER

    import re

    new_text = _SECRET_PATTERN.sub(_repl, text)
    if new_text == text:
        return text, False
    return new_text, True


def scrub_value(value: Any, prefix: str = "") -> tuple[Any, list[str]]:
    fields: list[str] = []
    if isinstance(value, str):
        new_text, changed = scrub_text(value)
        if changed:
            if prefix:
                fields.append(prefix)
            return new_text, fields
        return value, fields
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            child_prefix = f"{prefix}.{k}" if prefix else str(k)
            new_v, sub_fields = scrub_value(v, child_prefix)
            out[k] = new_v
            fields.extend(sub_fields)
        return out, fields
    if isinstance(value, (list, tuple)):
        out_list = []
        for i, item in enumerate(value):
            child_prefix = f"{prefix}[{i}]"
            new_item, sub_fields = scrub_value(item, child_prefix)
            out_list.append(new_item)
            fields.extend(sub_fields)
        if isinstance(value, tuple):
            return tuple(out_list), fields
        return out_list, fields
    return value, fields


def scrub_envelope(event: ManifestEvent) -> ManifestEvent:
    fields: list[str] = []
    if isinstance(event.block, Mapping):
        new_block, f1 = scrub_value(event.block, "block")
        event.block = new_block
        fields.extend(f1)
    else:
        # block may be str? handle
        if isinstance(event.block, str):
            new_text, changed = scrub_text(event.block)
            if changed:
                event.block = new_text
                fields.append("block")
    if event.meta is not None:
        if isinstance(event.meta, Mapping):
            new_meta, f2 = scrub_value(event.meta, "meta")
            event.meta = new_meta
            fields.extend(f2)
        elif isinstance(event.meta, str):
            new_text, changed = scrub_text(event.meta)
            if changed:
                event.meta = new_text
                fields.append("meta")
    if fields:
        unique = sorted(set(fields))
        if isinstance(event.redaction, dict):
            red = dict(event.redaction)
            red["scrubbed"] = True
            existing_fields = red.get("fields", [])
            if isinstance(existing_fields, list):
                merged = sorted(set(existing_fields) | set(unique))
            else:
                merged = unique
            red["fields"] = merged
            red["reason"] = "secret_pattern"
            event.redaction = red
        else:
            event.redaction = {"scrubbed": True, "fields": unique, "reason": "secret_pattern"}
    return event


def _read_event_at_offset(manifest_path: str, offset: int) -> ManifestEvent | None:
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            f.seek(offset)
            line = f.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            return None
        return from_json(line, validate=False)
    except Exception:
        return None


# The HUD and the transcript reader each write a copy of the same user send.
# Only those two copies may pair; distinct sends of identical text must stay
# distinct.  The scan is bounded both by count and by the age gap between the
# two copies so an old turn can never fold into a new one.
_PAIR_SCAN_LIMIT = 200
_PAIR_WINDOW_S = 30 * 60
_HUD_PAIR_WINDOW_S = 2 * 60


_LEADING_NOTICE_RE = re.compile(
    r"^(?:"
    r"\[The user reverted this conversation\.[^\n]*?available in the HUD\.\]\s*"
    r"|\[Subway:[^\]]*\]\s*"
    r")+",
    re.IGNORECASE,
)


def _user_text_value(event: ManifestEvent | Mapping[str, Any]) -> str | None:
    """Return the whitespace-normalised text of a user text event, or None."""
    if isinstance(event, Mapping):
        role = event.get("role")
        block = event.get("block")
    else:
        role = getattr(event, "role", None)
        block = getattr(event, "block", None)
    if role != "user" or not isinstance(block, Mapping) or block.get("type") != "text":
        return None
    text = block.get("text")
    if not isinstance(text, str) or not text.strip():
        return None
    text = _LEADING_NOTICE_RE.sub("", text.lstrip())
    if not text.strip():
        return None
    return " ".join(text.split())


def _user_pair_key(event: ManifestEvent | Mapping[str, Any]) -> tuple[str, str] | None:
    """Return a pairing key for a user text or user attachment event, or None."""
    text = _user_text_value(event)
    if text is not None:
        # Unwrap Subway away-delta / primer handoff envelopes so the provider's echoed
        # `[SUBWAY CONTEXT] ... User message: <msg>` pairs & hides behind the clean HUD bubble.
        if text.startswith("[SUBWAY") and "User message:" in text:
            tail = text.rsplit("User message:", 1)[1].strip()
            if tail:
                text = tail
        return ("text", text)
    if isinstance(event, Mapping):
        role = event.get("role")
        block = event.get("block")
    else:
        role = getattr(event, "role", None)
        block = getattr(event, "block", None)
    if role == "user" and isinstance(block, Mapping) and block.get("type") == "attachment":
        blob = str(block.get("blob") or "").strip()
        if blob:
            return ("att", blob)
    return None


def _event_ts(event: ManifestEvent) -> float | None:
    """A usable positive timestamp, or None."""
    value = getattr(event, "ts", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _recent_events(manifest_path: str, limit: int = _PAIR_SCAN_LIMIT) -> list[ManifestEvent]:
    """Parse only the tail of a manifest; a pair check must not scan the whole log."""
    try:
        with open(manifest_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size <= 0:
                return []
            f.seek(max(0, size - 262144))
            data = f.read().decode("utf-8", "replace")
    except Exception:
        return []
    lines = [ln.strip() for ln in data.splitlines() if ln.strip()]
    out: list[ManifestEvent] = []
    for line in lines[-(limit + 1):]:
        try:
            out.append(from_json(line, validate=False))
        except Exception:
            continue
    return out[-limit:]


def last_model(thread: str, base_dir: str | None = None) -> str:
    """The most recent non-empty model recorded for a thread, or ""."""
    try:
        root = base_dir if base_dir is not None else os.environ.get("SUBWAY_DIR", os.path.expanduser("~/.subway"))
        tdir = os.path.join(root, "threads", str(thread))
        if not os.path.isdir(tdir):
            return ""
        path = os.path.join(tdir, "manifest.jsonl")
        for ev in reversed(_recent_events(path)):
            model = str(getattr(ev, "model", "") or "").strip()
            if model:
                return model
    except Exception:
        pass
    return ""


def append_event(
    thread: str,
    event: ManifestEvent | Mapping[str, Any],
    base_dir: str | None = None,
    *,
    fsync: bool | None = None,
) -> ManifestEvent:
    with thread_lock(thread, base_dir=base_dir):
        tdir = get_thread_dir(thread, base_dir=base_dir)
        manifest_path = os.path.join(tdir, "manifest.jsonl")
        abs_manifest_path = os.path.abspath(manifest_path)

        ev_id = None
        if isinstance(event, ManifestEvent):
            ev_id = getattr(event, "id", None)
        elif isinstance(event, Mapping):
            ev_id = event.get("id")

        # O(1) dedup via cache + single-line seek
        _, cache = _get_or_sync_cache(thread, base_dir=base_dir)
        if ev_id:
            off = cache.get("id_offsets", {}).get(ev_id)
            if off is not None:
                existing = _read_event_at_offset(manifest_path, off)
                if existing is not None:
                    return existing
                # stale offset (corrupt/truncated line) - fall through to recheck by resync
                with _LOG_CACHE_LOCK:
                    _LOG_CACHE.pop(abs_manifest_path, None)
                _, cache = _get_or_sync_cache(thread, base_dir=base_dir)
                off = cache.get("id_offsets", {}).get(ev_id)
                if off is not None:
                    existing = _read_event_at_offset(manifest_path, off)
                    if existing is not None:
                        return existing

        new_seq = int(cache.get("max_seq", 0)) + 1

        if isinstance(event, ManifestEvent):
            ev = event
            ev.seq = new_seq
            ev.thread = thread
        elif isinstance(event, Mapping):
            data = dict(event)
            data["seq"] = new_seq
            data["thread"] = thread
            ev = from_dict(data, validate=False)
        else:
            raise TypeError(f"event must be ManifestEvent or Mapping, got {type(event).__name__}")

        # Optimistic writers may omit ts (from_dict defaults it to 0.0), so a
        # user turn always gets a real timestamp.  A HUD copy and a transcript
        # copy of the *same send* pair up: the later one is marked hidden so the
        # renderer shows one bubble.  Nothing is dropped here - two distinct
        # sends of identical text must produce two visible turns.
        pair_key = _user_pair_key(ev)
        if pair_key is not None:
            if _event_ts(ev) is None:
                ev.ts = time.time()
            anchor_ts = _event_ts(ev)
            recent = _recent_events(manifest_path)

            # A copy is already paired if it carries ``pairs`` itself or a
            # later event points at its id with ``pairs``.
            paired_ids: set[str] = set()
            for prior in recent:
                prior_meta = getattr(prior, "meta", None)
                prior_meta = prior_meta if isinstance(prior_meta, Mapping) else {}
                prior_pairs = getattr(prior, "pairs", None) or prior_meta.get("pairs")
                if prior_pairs:
                    paired_ids.add(str(prior_pairs))
                    paired_ids.add(prior.id)
                if getattr(prior, "hidden", False) or prior_meta.get("hidden"):
                    paired_ids.add(prior.id)

            origin = str(getattr(ev, "origin", "") or "")
            window = _HUD_PAIR_WINDOW_S if origin == "hud" else _PAIR_WINDOW_S
            # Nearest copy within the window, never simply the first: a failed send
            # retried with the same text leaves two HUD copies, and the transcript
            # copy belongs to the one it actually followed. Taking the oldest match
            # credited the reply to the dead bubble and left the answered one pending.
            best = None
            best_ts = None
            for prior in recent:
                if prior.id in paired_ids:
                    continue
                prior_origin = str(getattr(prior, "origin", "") or "")
                if origin == "hud":
                    # A HUD copy pairs only with a transcript copy.
                    if prior_origin == "hud":
                        continue
                elif prior_origin != "hud":
                    # Transcript copies never fold into other transcript copies.
                    continue
                if _user_pair_key(prior) != pair_key:
                    continue
                prior_ts = _event_ts(prior)
                if prior_ts is None or anchor_ts is None:
                    continue
                delta = abs(anchor_ts - prior_ts)
                if delta > window:
                    continue
                if best is None or delta < abs(anchor_ts - best_ts) or (delta == abs(anchor_ts - best_ts) and prior_ts > best_ts):
                    best, best_ts = prior, prior_ts
            if best is not None:
                ev.pairs = best.id
                ev.hidden = True
                # Mirror onto meta as well: the transcript reader's envelopes
                # carry their pairing bookkeeping there, and the frontends read
                # both shapes.
                if not isinstance(ev.meta, dict):
                    ev.meta = {}
                ev.meta["pairs"] = best.id
                ev.meta["hidden"] = True

        # Pair duplicate assistant text events from file readers against live-streamed
        # finals (e.g. stream_tee + .pb/.jsonl reader), same-turn stream+result doubles,
        # or transplanted cross-provider echoes. Never folds across a new user turn.
        if (
            not getattr(ev, "hidden", False)
            and str(getattr(ev, "role", "") or "").lower() == "assistant"
            and isinstance(ev.block, Mapping)
            and str(ev.block.get("type") or "").lower() == "text"
        ):
            _atxt = str(ev.block.get("text") or "").strip()
            _aorig = str(getattr(ev, "origin", "") or "").lower()
            if _atxt:
                _recent_a = _recent_events(manifest_path)
                _aprov = str(getattr(ev, "provider", "") or "").lower()
                _ats = _event_ts(ev) or time.time()
                _saw_handoff = any(
                    isinstance(getattr(p, "block", None), Mapping)
                    and str(p.block.get("type") or "").lower() == "handoff"
                    for p in _recent_a[-12:]
                )
                _saw_user_between = False
                for prior in reversed(_recent_a[-20:]):
                    if getattr(prior, "hidden", False):
                        continue
                    prole = str(getattr(prior, "role", "") or "").lower()
                    if prole == "user":
                        _saw_user_between = True
                        continue
                    if prole != "assistant":
                        continue
                    pblk = getattr(prior, "block", None)
                    if not isinstance(pblk, Mapping) or str(pblk.get("type") or "").lower() != "text":
                        continue
                    if str(pblk.get("text") or "").strip() != _atxt:
                        continue
                    porig = str(getattr(prior, "origin", "") or "").lower()
                    pprov = str(getattr(prior, "provider", "") or "").lower()
                    pts = _event_ts(prior) or 0.0
                    is_same_turn_dup = (not _saw_user_between and abs(_ats - pts) <= 180.0 and (
                        (_aorig not in ("live", "hud") and porig == "live")
                        or (pprov == _aprov and abs(_ats - pts) <= 30.0)
                    ))
                    is_transplant_echo = (_saw_handoff and _aorig not in ("live", "hud") and pprov and _aprov and pprov != _aprov)
                    if is_same_turn_dup or is_transplant_echo:
                        ev.pairs = prior.id
                        ev.hidden = True
                        if not isinstance(ev.meta, dict):
                            ev.meta = {}
                        ev.meta["pairs"] = prior.id
                        ev.meta["hidden"] = True
                        break

        scrub_envelope(ev)

        if isinstance(ev.block, Mapping) or isinstance(ev.meta, Mapping):
            from manifest.blobs import offload_block_payloads

            if isinstance(ev.block, Mapping):
                ev.block = offload_block_payloads(thread, ev.block, base_dir=base_dir)
            if isinstance(ev.meta, Mapping) and ev.meta:
                ev.meta = offload_block_payloads(thread, ev.meta, base_dir=base_dir)

        line_str = to_json(ev)
        if not line_str.startswith("{"):
            # Only event objects go in the log. A bare `null` here once came from a half-edited
            # serializer loaded mid-commit; refuse it rather than corrupt the thread.
            raise ValueError(f"refusing to append a non-object manifest line: {line_str[:40]!r}")
        start_offset = os.path.getsize(manifest_path) if os.path.exists(manifest_path) else 0
        with open(manifest_path, "a", encoding="utf-8") as f:
            f.write(line_str + "\n")
            f.flush()

            key = abs_manifest_path
            now = time.monotonic()
            if key not in _FSYNC_STATE:
                _FSYNC_STATE[key] = {"pending": 0, "last_fsync": now}
            state = _FSYNC_STATE[key]
            state["pending"] += 1
            should_fsync = is_terminal_event(ev) or fsync is True
            if fsync is not False:
                should_fsync = should_fsync or (
                    (state["pending"] >= FSYNC_MAX_EVENTS)
                    or ((now - state["last_fsync"]) >= FSYNC_MAX_INTERVAL_S)
                )
            if should_fsync:
                os.fsync(f.fileno())
                state["pending"] = 0
                state["last_fsync"] = now

        # Update in-memory cache
        with _LOG_CACHE_LOCK:
            c = _LOG_CACHE.get(abs_manifest_path)
            if c is None:
                c = {"ino": None, "size": 0, "max_seq": 0, "id_offsets": {}, "seq_by_id": {}}
                _LOG_CACHE[abs_manifest_path] = c
            ino, size = _stat_manifest(manifest_path)
            c["ino"] = ino
            c["size"] = size if size is not None else c.get("size", 0)
            if new_seq > c.get("max_seq", 0):
                c["max_seq"] = new_seq
            if ev.id:
                c.setdefault("id_offsets", {})[ev.id] = start_offset
                c.setdefault("seq_by_id", {})[ev.id] = new_seq

        # Append to manifest.ids sidecar (O(1))
        try:
            with open(_ids_path(manifest_path), "a", encoding="utf-8") as ids_f:
                ids_f.write(f"{start_offset}\t{new_seq}\t{ev.id}\n")
        except Exception:
            pass

        from manifest.index import record_offset

        record_offset(thread, new_seq, start_offset, base_dir=base_dir)
        _note_head(thread, new_seq, abs_manifest_path, is_terminal_event(ev), base_dir)

        try:
            from manifest.sse import get_default_broker

            get_default_broker().publish(thread, ev)
        except Exception:
            pass

        return ev

def pending_head_seq(thread: str, base_dir: str | None = None) -> int:
    """Highest seq appended in this process (may be ahead of state.json on disk)."""
    key = os.path.abspath(os.path.join(get_thread_dir(thread, base_dir=base_dir), "manifest.jsonl"))
    with _HEAD_LOCK:
        h = _HEAD_STATE.get(key)
        return int(h["head"]) if h else 0


def flush_state_head(thread: str, base_dir: str | None = None) -> None:
    """Write the pending head_seq into state.json (caller holds thread_lock or is quiescent)."""
    key = os.path.abspath(os.path.join(get_thread_dir(thread, base_dir=base_dir), "manifest.jsonl"))
    with _HEAD_LOCK:
        h = _HEAD_STATE.get(key)
        if not h or h["head"] <= h["flushed"]:
            return
        head = h["head"]
    try:
        from manifest.state import load_state, save_state

        st = load_state(thread, base_dir=base_dir)
        st["head_seq"] = max(int(st.get("head_seq", 0)), head)
        st["updated"] = time.time()
        save_state(thread, st, base_dir=base_dir, durable=False)
    except Exception:
        return
    with _HEAD_LOCK:
        h["flushed"] = max(h["flushed"], head)
        h["last"] = time.monotonic()


def _note_head(thread: str, seq: int, key: str, terminal: bool, base_dir: str | None) -> None:
    now = time.monotonic()
    with _HEAD_LOCK:
        h = _HEAD_STATE.get(key)
        if h is None:
            h = {"head": 0, "flushed": 0, "last": now, "pending": 0}
            _HEAD_STATE[key] = h
        if seq > h["head"]:
            h["head"] = seq
        h["pending"] += 1
        due = terminal or h["pending"] >= STATE_FLUSH_MAX_EVENTS or (now - h["last"]) >= STATE_FLUSH_MAX_INTERVAL_S
        if due:
            h["pending"] = 0
    if due:
        flush_state_head(thread, base_dir=base_dir)


def read_events(thread: str, base_dir: str | None = None) -> list[ManifestEvent]:
    tdir = get_thread_dir(thread, base_dir=base_dir)
    manifest_path = os.path.join(tdir, "manifest.jsonl")
    if not os.path.exists(manifest_path):
        return []
    events: list[ManifestEvent] = []
    with open(manifest_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                # A single junk line (a literal `null`, a half-written event) must
                # not take the whole thread down: the rest of the log is still
                # readable, and one bad line is exactly what a crash mid-write leaves.
                events.append(from_json(line, validate=False))
            except Exception:
                continue
    return events


def reset_thread(thread: str, *, keep=None, base_dir: str | None = None) -> int:
    with thread_lock(thread, base_dir=base_dir):
        events = read_events(thread, base_dir=base_dir)
        kept = [ev for ev in events if keep and keep(ev)]
        tdir = get_thread_dir(thread, base_dir=base_dir)
        manifest_path = os.path.join(tdir, "manifest.jsonl")
        if not os.path.exists(manifest_path):
            return 0
        os.replace(manifest_path, manifest_path + ".bak")
        ids_path = _ids_path(manifest_path)
        if os.path.exists(ids_path):
            os.remove(ids_path)
        clear_cache(thread, base_dir=base_dir)
    for ev in kept:
        append_event(thread, ev, base_dir=base_dir)
    return len(kept)


# Resequence throttle: a full manifest rewrite costs O(file size), and triggers
# (out-of-order appends, segment mirrors) can fire on every ingest for busy
# aggregate threads.  Skip the pass when one ran recently; the interval grows
# with manifest size so a 300MB+ thread is not rewritten every few seconds.
_RESEQ_BASE_INTERVAL_S = 30.0
_RESEQ_BYTES_PER_INTERVAL_S = 500_000.0
_RESEQ_MAX_INTERVAL_S = 900.0


def _reseq_interval_s(size: int) -> float:
    return min(_RESEQ_MAX_INTERVAL_S,
               _RESEQ_BASE_INTERVAL_S + size / _RESEQ_BYTES_PER_INTERVAL_S)


def resequences_thread(thread: str, base_dir: str | None = None, *, force: bool = False) -> int:
    """Rewrite manifest.jsonl ordered by event time, renumbering seq from 1.

    Append-only seqs cannot express "this old event belongs back in the middle",
    which is what reader-version resets, segment mirrors and backlog ingests
    produce.  This pass merges everything back into (ts, file-order) sequence.
    Runs under ``thread_lock`` so no append can interleave with the rewrite;
    readers see either the old or the new file because the replace is atomic.
    Throttled per thread (``.reseq_ts`` stamp, interval scaled by file size);
    pass ``force=True`` for correctness-critical callers (reader re-ingest).
    Returns the number of events rewritten, or 0 when there was nothing to do
    or the throttle skipped the pass.
    """
    with thread_lock(thread, base_dir=base_dir):
        tdir = get_thread_dir(thread, base_dir=base_dir)
        manifest_path = os.path.join(tdir, "manifest.jsonl")
        if not os.path.exists(manifest_path) or os.path.getsize(manifest_path) <= 0:
            return 0

        stamp_path = os.path.join(tdir, ".reseq_ts")

        def _stamp() -> None:
            try:
                with open(stamp_path, "w", encoding="utf-8") as sf:
                    sf.write(str(time.time()))
            except OSError:
                pass

        if not force:
            try:
                interval = _reseq_interval_s(os.path.getsize(manifest_path))
                with open(stamp_path, "r", encoding="utf-8") as sf:
                    last = float(sf.read().strip() or 0)
            except (OSError, ValueError):
                last = 0.0
            if last and time.time() - last < interval:
                return 0

        events = read_events(thread, base_dir=base_dir)
        if len(events) < 2:
            return 0

        # Effective timestamp: forward-fill missing ts so ts-less meta events
        # stay with the run they belong to instead of jumping to an edge.
        keyed: list[tuple[float, int, ManifestEvent]] = []
        last_ts = 0.0
        for idx, ev in enumerate(events):
            ts = _event_ts(ev)
            if ts is not None:
                last_ts = ts
            keyed.append((last_ts, idx, ev))
        # Stable sort: equal timestamps keep manifest order.
        keyed.sort(key=lambda k: (k[0], k[1]))
        ordered = [ev for _, _, ev in keyed]
        if all(old.seq == new_seq for old, new_seq in zip(events, range(1, len(events) + 1))):
            # Already 1..N in order AND same sequence as before? seq equality alone
            # is not enough - the sort may still have moved events. Compare ids.
            if [getattr(e, "id", None) for e in events] == [getattr(e, "id", None) for e in ordered]:
                _stamp()
                return 0

        tmp_path = manifest_path + ".reseq.tmp"
        ids_tmp = _ids_path(manifest_path) + ".reseq.tmp"
        idx_path = os.path.join(tdir, "manifest.idx")
        idx_tmp = idx_path + ".reseq.tmp"
        id_offsets: dict[str, int] = {}
        seq_by_id: dict[str, int] = {}
        idx_lines: list[str] = []
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                for new_seq, ev in enumerate(ordered, start=1):
                    off = f.tell()
                    ev.seq = new_seq
                    ev.thread = thread
                    line = to_json(ev)
                    if not line.startswith("{"):
                        raise ValueError(f"refusing to rewrite non-object manifest line: {line[:40]!r}")
                    f.write(line + "\n")
                    eid = getattr(ev, "id", None)
                    if isinstance(eid, str) and eid:
                        id_offsets[eid] = off
                        seq_by_id[eid] = new_seq
                    idx_lines.append('{"seq":%d,"offset":%d}\n' % (new_seq, off))
                f.flush()
                os.fsync(f.fileno())
            with open(ids_tmp, "w", encoding="utf-8") as f:
                for eid, off in sorted(id_offsets.items(), key=lambda kv: kv[1]):
                    f.write(f"{off}\t{seq_by_id.get(eid, 0)}\t{eid}\n")
            with open(idx_tmp, "w", encoding="utf-8") as f:
                f.write("".join(idx_lines))
            os.replace(tmp_path, manifest_path)
            os.replace(ids_tmp, _ids_path(manifest_path))
            os.replace(idx_tmp, idx_path)
        except BaseException:
            for p in (tmp_path, ids_tmp, idx_tmp):
                try:
                    os.remove(p)
                except OSError:
                    pass
            raise

        abs_manifest_path = os.path.abspath(manifest_path)
        key = abs_manifest_path
        with _LOG_CACHE_LOCK:
            _LOG_CACHE.pop(abs_manifest_path, None)
        with _HEAD_LOCK:
            h = _HEAD_STATE.get(key)
            if h is not None:
                h["head"] = len(ordered)
                h["flushed"] = len(ordered)
                h["pending"] = 0
        try:
            from manifest.index import clear_index_cache
            clear_index_cache()
        except Exception:
            pass
        try:
            from manifest.state import load_state, save_state
            st = load_state(thread, base_dir=base_dir)
            st["head_seq"] = len(ordered)
            st["updated"] = time.time()
            save_state(thread, st, base_dir=base_dir, durable=False)
        except Exception:
            pass
        try:
            from hud_server import live_relay as _lr
            _lr.reset_thread_cursor(thread, len(ordered))
        except Exception:
            pass
        _stamp()
        return len(ordered)


def flush_thread(thread: str, base_dir: str | None = None) -> bool:
    with thread_lock(thread, base_dir=base_dir):
        flush_state_head(thread, base_dir=base_dir)
        try:
            from manifest.state import flush_state as flush_coalesced_state

            flush_coalesced_state(thread, base_dir=base_dir)
        except Exception:
            pass
        manifest_path = os.path.join(get_thread_dir(thread, base_dir=base_dir), "manifest.jsonl")
        key = os.path.abspath(manifest_path)
        if not os.path.exists(manifest_path):
            _FSYNC_STATE.pop(key, None)
            return False
        if _FSYNC_STATE.get(key, {}).get("pending", 0) <= 0:
            return False
        with open(manifest_path, "ab") as f:
            os.fsync(f.fileno())
        state = _FSYNC_STATE.get(key)
        if state is None:
            state = {"pending": 0, "last_fsync": time.monotonic()}
            _FSYNC_STATE[key] = state
        state["pending"] = 0
        state["last_fsync"] = time.monotonic()
        return True


def has_event_id(thread: str, event_id: str, base_dir: str | None = None) -> bool:
    return get_event_by_id(thread, event_id, base_dir=base_dir) is not None


def get_event_by_id(thread: str, event_id: str, base_dir: str | None = None) -> "ManifestEvent | None":
    if not event_id:
        return None
    tdir = get_thread_dir(thread, base_dir=base_dir)
    manifest_path = os.path.join(tdir, "manifest.jsonl")
    if not os.path.exists(manifest_path):
        return None
    _, cache = _get_or_sync_cache(thread, base_dir=base_dir)  # O(1) via ids index; was a full scan per call
    off = cache.get("id_offsets", {}).get(event_id)
    found = _read_event_at_offset(manifest_path, off) if off is not None else None
    if found is not None and found.id == event_id:
        return found
    if off is None and cache.get("size"):
        return None  # the index covers the whole file and has no such id
    with open(manifest_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except Exception:
                continue
            if not isinstance(data, dict):  # a bare `null` or other non-event line must not stop the reader
                continue
            if data.get("id") == event_id:
                return from_dict(data, validate=False)
    return None
