"""Manifest ingest and lazy backfill helpers."""

from __future__ import annotations

import glob
import importlib
import logging
import os
import sys
import threading

_BUSY_LOCK = threading.Lock()
_BUSY: dict[str, threading.Lock] = {}  # one ingest per source path at a time
_DIRTY: set[str] = set()  # writes that arrived while that path was being ingested
from collections.abc import Iterable, Mapping
from typing import Any

import manifest.cursors as cursors
import manifest.envelope as envelope
import manifest.state as state
import manifest.store as store


_LOG = logging.getLogger(__name__)
_FAILED: dict[str, str] = {}  # key -> last error; a trace is logged once per new error


def _log_failure(key: str, e: BaseException) -> None:
    sig = f"{type(e).__name__}: {e}"[:300]
    if _FAILED.get(key) != sig:
        _LOG.warning("manifest ingest failed for %s: %s", key, sig, exc_info=e)
    _FAILED[key] = sig


def _normalize_watch_path(path: str) -> str:
    """Strip SQLite companion suffixes (-wal, -shm, -journal) back to base .db/.sqlite/.sqlite3 path."""
    for suffix in ("-wal", "-shm", "-journal"):
        if path.endswith(suffix):
            base = path[: -len(suffix)]
            if base.endswith((".db", ".sqlite", ".sqlite3")):
                return base
    return path


def _detect_provider_for_path(path: str, root_providers: Mapping[str, str] | None = None) -> str | None:
    """Longest matching prefix in root_providers; fallback to path hints."""
    norm_path = os.path.abspath(path)
    if root_providers:
        best_prefix = ""
        best_provider = None
        for root, prov in root_providers.items():
            norm_root = os.path.abspath(root)
            if norm_path == norm_root or norm_path.startswith(norm_root.rstrip(os.sep) + os.sep):
                if len(norm_root) > len(best_prefix):
                    best_prefix = norm_root
                    best_provider = prov
        if best_provider:
            return best_provider

    import manifest.sources as _sources

    return _sources.detect_reader(path)


def _derive_thread_id(provider: str, path: str) -> str:
    """Derive thread id from path using provider's thread_from setting."""
    from manifest.sources import reader_specs
    specs = reader_specs()
    spec = specs.get(provider, {})
    thread_from = spec.get("thread_from", "stem")

    stem = os.path.splitext(os.path.basename(path))[0]

    if thread_from == "parent":
        # parent directory name
        parent = os.path.basename(os.path.dirname(path))
        return parent if parent else stem or provider
    elif thread_from == "stem_tail":
        # text after the last "_" in the stem; whole stem if no "_"
        if "_" in stem:
            return stem.rsplit("_", 1)[-1]
        return stem or provider
    else:  # "stem" default
        return stem or provider


def _ingest_path_unlocked(
    path: str,
    *,
    provider: str | None = None,
    thread: str | None = None,
    base_dir: str | None = None,
    root_providers: Mapping[str, str] | None = None,
    broker: Any = None,
    bus: Any = None,
    skip_live: bool = False,
) -> int:
    """Ingest incremental updates from a source file into the manifest store."""
    try:
        norm_path = _normalize_watch_path(path)
        if not os.path.exists(norm_path):
            return 0

        prov = provider or _detect_provider_for_path(norm_path, root_providers=root_providers)
        if not prov:
            return 0

        import manifest.sources as _sources

        specs = _sources.reader_specs()
        spec = specs.get(prov) if isinstance(specs, dict) else None
        if spec:
            globs = spec.get("globs") or ["*"]
            roots = _sources._spec_roots(spec, None, None)
            matched_root = None
            for rp in roots:
                r = _sources._under_root(norm_path, rp)
                if r and (matched_root is None or len(r) > len(matched_root)):
                    matched_root = r
            if matched_root is None:
                # also check root_providers for an explicit root
                if root_providers:
                    for root, rp_prov in root_providers.items():
                        if rp_prov != prov:
                            continue
                        nr = os.path.abspath(root).rstrip(os.sep)
                        if norm_path == nr or norm_path.startswith(nr + os.sep):
                            if matched_root is None or len(nr) > len(matched_root):
                                matched_root = nr
            # outside every known root (a discovered store, or an on-demand chat path): judge the file name alone
            rel = os.path.relpath(norm_path, matched_root) if matched_root else os.path.basename(norm_path)
            if not _sources._glob_ok(rel, globs):
                return 0

        thread_id = thread or _derive_thread_id(prov, norm_path)
        if skip_live:
            # The watcher must not do second-hand work for a thread a live
            # adapter already fed. On-demand first-open catch-up calls
            # ingest_path() without this flag and still reads the source.
            from manifest.live_marker import is_live_fed

            if is_live_fed(thread_id, base_dir=base_dir):
                return 0
        cursor = cursors.get_cursor(prov, norm_path, base_dir=base_dir)

        fn = _sources.reader_function(prov, specs)
        if fn is None:
            return 0
        rv = int(getattr(sys.modules.get(getattr(fn, "__module__", ""), None), "READER_VERSION", 0) or 0)
        if cursor and int(cursor.get("rv", 0) or 0) != rv and spec and spec.get("thread_from") != "row":
            store.reset_thread(thread_id, keep=lambda ev: getattr(ev, "origin", "native") != "native", base_dir=base_dir)
            cursor = None  # decoder changed: re-read this source from the start
        events, new_cursor = _sources.call_reader(fn, norm_path, thread=thread_id, cursor=cursor)
        try:
            _sources.learn_from_events(prov, events, base_dir=base_dir)
        except Exception:
            pass

        appended = 0
        for ev in events:
            target_thread = ev.thread or thread_id
            existed = store.has_event_id(target_thread, ev.id, base_dir=base_dir)
            stored = store.append_event(target_thread, ev, base_dir=base_dir)
            if not existed:
                try:
                    state.update_state(target_thread, stored, base_dir=base_dir)
                except Exception:
                    pass
                if broker is not None:
                    try:
                        broker.publish(target_thread, stored)
                    except Exception:
                        pass
                try:
                    active_bus = bus
                    if active_bus is None:
                        import manifest.bus as _bus

                        active_bus = _bus.get_default_bus()
                    if active_bus is not None and hasattr(active_bus, "publish_final"):
                        active_bus.publish_final(target_thread, stored.to_dict())
                except Exception:
                    pass
                appended += 1

        if rv and isinstance(new_cursor, Mapping):
            new_cursor = {**new_cursor, "rv": rv}
        if isinstance(new_cursor, Mapping) and new_cursor != cursor:
            cursors.set_cursor(prov, norm_path, new_cursor, base_dir=base_dir)
            if new_cursor.get("more") or int(new_cursor.get("offset") or 0) < int(new_cursor.get("size") or 0):  # bounded reader: next chunk
                return appended + ingest_path(path, provider=prov, thread=thread, base_dir=base_dir,
                                              root_providers=root_providers, broker=broker, bus=bus,
                                              skip_live=skip_live)

        return appended
    except Exception as e:
        _log_failure(path, e)
        return 0


def ingest_path(path: str, **kw: Any) -> int:
    """Serialised per path: a second caller marks the path dirty and returns; the running one loops."""
    with _BUSY_LOCK:
        lk = _BUSY.setdefault(path, threading.Lock())
    if not lk.acquire(blocking=False):
        _DIRTY.add(path)
        return 0
    try:
        n = 0
        while True:
            _DIRTY.discard(path)
            n += _ingest_path_unlocked(path, **kw)
            if path not in _DIRTY:
                return n
    finally:
        lk.release()


def ingest_batch(
    paths: Iterable[str],
    *,
    root_providers: Mapping[str, str] | None = None,
    base_dir: str | None = None,
    broker: Any = None,
    bus: Any = None,
    skip_live: bool = False,
) -> int:
    """Deduplicate normalized paths, call ingest_path on each, return total appended."""
    seen: set[str] = set()
    total_appended = 0
    for p in paths:
        norm = _normalize_watch_path(p)
        if norm not in seen:
            seen.add(norm)
            total_appended += ingest_path(
                norm,
                root_providers=root_providers,
                base_dir=base_dir,
                broker=broker,
                bus=bus,
                skip_live=skip_live,
            )
    return total_appended


def ingest_for_thread(thread: str, provider: str, *, base_dir: str | None = None) -> int:
    """Ingest source files for a thread when resolve() has no path. Never raises."""
    try:
        import manifest.sources as _sources

        specs = _sources.reader_specs()
        spec = specs.get(provider) if isinstance(specs, dict) else None
        if not spec:
            return 0

        roots = list(_sources._spec_roots(spec, None, None))
        # Expand any '*' in roots via glob.glob as requested.
        expanded_roots: list[str] = []
        for r in roots:
            if "*" in r:
                expanded_roots.extend(glob.glob(r))
            else:
                expanded_roots.append(r)

        globs = spec.get("globs") or ["*"]
        thread_from = spec.get("thread_from", "stem")

        # Collect candidate files, preserving order, deduped.
        seen: set[str] = set()
        candidates: list[str] = []
        for root in expanded_roots:
            if not root or not os.path.isdir(root):
                continue
            for g in globs:
                pattern = os.path.join(root, g)
                for f in glob.glob(pattern, recursive=True):
                    if not os.path.isfile(f):
                        continue
                    nf = _normalize_watch_path(os.path.abspath(f))
                    if nf in seen:
                        continue
                    seen.add(nf)
                    candidates.append(nf)

        total = 0
        if thread_from == "row":
            for f in candidates[:20]:
                total += ingest_path(f, provider=provider, base_dir=base_dir)
            return total

        for f in candidates:
            if _derive_thread_id(provider, f) == thread:
                total += ingest_path(f, provider=provider, thread=thread, base_dir=base_dir)
                break
        return total
    except Exception as e:
        _log_failure(f"ingest_for_thread:{provider}:{thread}", e)
        return 0



def backfill_thread(thread_id: str, *, base_dir: str | None = None) -> int:
    """Backfill a thread's manifest from existing conversation/chat turns if no text events exist yet."""
    if not thread_id:
        return 0

    existing_ids = {ev.id for ev in store.read_events(thread_id, base_dir=base_dir)}

    turns: list[dict[str, Any]] = []
    try:
        from transplant import engine as _eng

        _root, rec = _eng.conversation_for(thread_id)
        if rec is not None:
            import conversation_swap

            raw = conversation_swap.full_turns(rec, None)
            if isinstance(raw, list):
                turns = raw
        else:
            from cli_tools import chats as _chats

            res = _chats.chat_turns(thread_id, turns=60)
            if isinstance(res, dict):
                raw = res.get("turns")
                if isinstance(raw, list):
                    turns = raw
            elif isinstance(res, list):
                turns = res
    except Exception as e:
        _log_failure(f"backfill:{thread_id}", e)
        return 0

    appended = 0
    for idx, turn in enumerate(turns):
        if not isinstance(turn, dict):
            continue
        text = turn.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        role_raw = turn.get("role")
        role = "user" if role_raw == "user" else "assistant"
        ev_id = f"bf:{thread_id}:{idx}:{role}"
        if ev_id in existing_ids:
            continue
        ev = envelope.make_envelope(
            id=ev_id,
            thread=thread_id,
            role=role,
            provider=str(turn.get("provider") or "subway"),
            model=str(turn.get("model") or ""),
            ts=turn.get("ts"),
            block={"type": "text", "text": text},
        )
        store.append_event(thread_id, ev, base_dir=base_dir)
        existing_ids.add(ev_id)
        appended += 1

        actions = turn.get("actions")
        if isinstance(actions, list) and actions:
            for aidx, action in enumerate(actions):
                if not isinstance(action, dict):
                    continue
                act_id = f"bf:{thread_id}:{idx}:act:{aidx}"
                if act_id in existing_ids:
                    continue
                act_ev = envelope.make_envelope(
                    id=act_id,
                    thread=thread_id,
                    role=role,
                    provider=str(turn.get("provider") or "subway"),
                    model=str(turn.get("model") or ""),
                    ts=turn.get("ts"),
                    block={
                        "type": "tool_result",
                        "tool": str(action.get("tool") or ""),
                        "output": action.get("result") or action.get("args") or "",
                        "ok": bool(action.get("ok", True)),
                    },
                )
                store.append_event(thread_id, act_ev, base_dir=base_dir)
                existing_ids.add(act_id)
                appended += 1

    return appended
