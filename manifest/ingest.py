"""Manifest ingest and lazy backfill helpers."""

from __future__ import annotations

import glob
import importlib
import logging
import os
import sys
import threading
import time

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
MAX_EVENTS_PER_TICK = 200
_INGEST_BATCH_START = 0

# Threads that received out-of-order (backlog) appends, awaiting a ts resequence.
# Keyed by (base_dir, thread); survives across chunked reads of one source and is
# flushed by whichever ingest call next touches the thread to completion.
_RESEAT_PENDING: dict[tuple[str, str], float] = {}
_RESEAT_LOCK = threading.Lock()
_RESEAT_TTL_S = 3600.0
# Only flag genuinely-out-of-place events: routine multi-writer skew is seconds,
# real backlog (reset re-ingests, mirrored segments) is minutes to days old.
_RESEAT_TS_TOLERANCE_S = 1.0


def _reseat_key(thread: str, base_dir: str | None) -> tuple[str, str]:
    return (str(base_dir or ""), str(thread))


def _mark_reseat(thread: str, base_dir: str | None = None) -> None:
    now = time.monotonic()
    with _RESEAT_LOCK:
        for k, ts in list(_RESEAT_PENDING.items()):
            if now - ts > _RESEAT_TTL_S:
                _RESEAT_PENDING.pop(k, None)
        _RESEAT_PENDING[_reseat_key(thread, base_dir)] = now


def _reseat_take(targets: set[str], base_dir: str | None) -> list[str]:
    """Clear and return pending reseat threads that are in *targets*."""
    out: list[str] = []
    with _RESEAT_LOCK:
        for t in targets:
            k = _reseat_key(t, base_dir)
            if k in _RESEAT_PENDING:
                _RESEAT_PENDING.pop(k, None)
                out.append(t)
    return out


def _log_failure(key: str, e: BaseException) -> None:
    sig = f"{type(e).__name__}: {e}"[:300]
    if _FAILED.get(key) != sig:
        _LOG.warning("manifest ingest failed for %s: %s", key, sig, exc_info=e)
    _FAILED[key] = sig


def _resolve_root(session_id: str) -> str | None:
    """Conversation root for *session_id* if it is a segment of a swapped conversation.

    Returns ``None`` when the session is not part of any conversation, is itself
    the root, or the transplant engine cannot be consulted.  The per-source read
    offset cursor stays keyed by source path, independent of this root.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return None
    try:
        from transplant import engine as _engine

        root, _rec = _engine.conversation_for(sid)
    except Exception:
        return None
    root = str(root or "").strip()
    try:
        from transplant import engine as _engine

        sid_norm = _engine._norm_id(sid)
    except Exception:
        sid_norm = sid
    if root and root != sid and root != sid_norm:
        return root
    return None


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
    elif thread_from == "ancestor":
        # N directories above the file's parent dir (1=parent, 2=grandparent, ...);
        # depth comes from spec["thread_ancestor"], default 2
        depth = int(spec.get("thread_ancestor") or 2)
        d = os.path.dirname(path)
        for _ in range(max(1, depth) - 1):
            d = os.path.dirname(d)
        return os.path.basename(d) or stem or provider
    elif thread_from == "stem_tail":
        # text after the last "_" in the stem; whole stem if no "_"
        if "_" in stem:
            return stem.rsplit("_", 1)[-1]
        return stem or provider
    else:  # "stem" default
        return stem or provider


def _canon_event_block(ev: Any, prov: str) -> None:
    """Canonicalize ev.block in place: tool_call gains a semantic ``kind``; ``unknown``
    or typeless blocks become canonical unknown. Every other type passes through untouched."""
    try:
        blk = getattr(ev, "block", None)
        if not isinstance(blk, dict) or not blk:
            return
        btype = str(blk.get("type") or "")
        import manifest.canonical as _canon

        if btype == "tool_call":
            tname = str(blk.get("tool") or blk.get("name") or "").strip().lower()
            if tname == "notify_user":
                ev.block = _canon.normalize_block(blk, provider=getattr(ev, "provider", "") or prov)
            elif not blk.get("kind"):
                blk["kind"] = _canon.classify_tool_kind(blk.get("tool") or blk.get("name"), blk,
                                                        origin_tool=str(blk.get("origin_tool") or ""))
        elif btype in ("", "unknown", "config_change", "session_meta", "branch_summary",
                       "decision", "patch", "citations", "media_preview", "timeline_marker"):
            ev.block = _canon.normalize_block(blk, provider=getattr(ev, "provider", "") or prov)
    except Exception:
        pass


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
    event_budget: int = MAX_EVENTS_PER_TICK,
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
        # Bug 2: multi-segment (provider-swapped) conversations — write events
        # into the conversation ROOT thread, not the per-segment session id.
        # `session_id` here is this source's own id; `root` != session_id means
        # this source is a segment.  The per-source read offset cursor below
        # stays keyed by source path, independent of the root's cursor.
        session_id = thread_id
        root = _resolve_root(session_id)
        if skip_live:
            # The watcher must not do second-hand work for a thread a live
            # adapter already fed. On-demand first-open catch-up calls
            # ingest_path() without this flag and still reads the source.
            from manifest.live_marker import is_live_fed

            if is_live_fed(thread_id, base_dir=base_dir):
                return 0
        cursor = cursors.get_cursor(prov, norm_path, base_dir=base_dir)
        in_reingest = bool(isinstance(cursor, Mapping) and cursor.get("reingest"))
        did_reset = False

        fn = _sources.reader_function(prov, specs)
        if fn is None:
            return 0
        reader_rv = int(getattr(sys.modules.get(getattr(fn, "__module__", ""), None), "READER_VERSION", 0) or 0)
        store_rv = int(getattr(store, "READER_VERSION", 0) or 0)
        rv = reader_rv + store_rv if reader_rv else reader_rv  # +store bump only for versioned readers
        if cursor and int(cursor.get("rv", 0) or 0) != rv and spec:
            if spec.get("thread_from") != "row":
                # Drop only THIS provider's native events: a swapped conversation's root
                # holds other providers' segments too, and their sources are not re-read
                # here (their cursors stay at the end), so wiping them loses that history.
                store.reset_thread(
                    root or thread_id,
                    keep=lambda ev, _p=prov: (getattr(ev, "origin", "native") != "native"
                                              or str(getattr(ev, "provider", "") or "") not in (_p, "")),
                    base_dir=base_dir,
                )
            cursor = None  # decoder changed: re-read this source from the start
            did_reset = True
            # Persist a reingest marker immediately.  The real cursor is only
            # saved after the append loop below, so without this the stale cursor
            # survives every later ingest and each one resets again - the reset
            # loop that inflated seqs and interleaved live events with history.
            try:
                cursors.set_cursor(prov, norm_path, {"rv": rv, "reingest": True}, base_dir=base_dir)
            except Exception:
                pass
        events, new_cursor = _sources.call_reader(fn, norm_path, thread=thread_id, cursor=cursor)
        # Normalise HUD attachment trailers centrally for every reader (including newer/custom readers).
        if events:
            try:
                from manifest import attach_section
                _expanded = []
                for _ev in events:
                    _blk = getattr(_ev, "block", None) if not isinstance(_ev, Mapping) else _ev.get("block")
                    _role = getattr(_ev, "role", "") if not isinstance(_ev, Mapping) else _ev.get("role", "")
                    if _role == "user" and isinstance(_blk, Mapping) and _blk.get("type") == "text" and isinstance(_blk.get("text"), str) and "=== ATTACHMENTS" in _blk["text"]:
                        _body, _atts = attach_section.split(_blk["text"])
                        if _atts:
                            _d = _ev.to_dict() if hasattr(_ev, "to_dict") else dict(_ev)
                            _eid = str(_d.get("id") or "")
                            _t = str(_d.get("thread") or root or thread_id)
                            for _ai, (_apath, _aname) in enumerate(_atts):
                                _aev = dict(_d)
                                if _eid:
                                    _aev["id"] = f"{_eid}:att{_ai}"
                                _aev["block"] = attach_section.block(_apath, _t, base_dir=base_dir)
                                _expanded.append(_aev)
                            if _body.strip():
                                _bev = dict(_d)
                                _bev["block"] = {**dict(_blk), "text": _body}
                                _expanded.append(_bev)
                            continue
                    _expanded.append(_ev)
                events = _expanded
            except Exception:
                pass
        try:
            _sources.learn_from_events(prov, events, base_dir=base_dir)
        except Exception:
            pass

        appended = 0
        budget_exhausted = False
        call_targets: set[str] = set()
        # A shared store (one db for every session) hands back events already filed
        # under each one's own session: route each by ITS session's conversation, never
        # by the session this read was asked for, or opening one switched chat pulls
        # every other session's new rows into it.
        own_roots: dict[str, str] = {}
        tail_ts_cache: dict[str, float] = {}

        def _target_tail_ts(target: str) -> float:
            """Newest event ts in *target*'s manifest tail, sampled once per call."""
            if target not in tail_ts_cache:
                best = 0.0
                try:
                    mpath = os.path.join(store.get_thread_dir(target, base_dir=base_dir), "manifest.jsonl")
                    for _ev in store._recent_events(mpath, 10):
                        _ts = store._event_ts(_ev)
                        if _ts is not None and _ts > best:
                            best = _ts
                except Exception:
                    pass
                tail_ts_cache[target] = best
            return tail_ts_cache[target]

        def _route(ev_thread: str) -> tuple[str, str]:
            if not ev_thread or ev_thread == session_id:
                return root or (ev_thread or thread_id), session_id
            if ev_thread not in own_roots:
                own_roots[ev_thread] = _resolve_root(ev_thread) or ev_thread
            return own_roots[ev_thread], ev_thread

        for ev in events:
            if appended >= event_budget:
                budget_exhausted = True
                break
            _canon_event_block(ev, prov)
            # Route every event into the conversation root when its session is a
            # segment; ev.thread = root.  Dedup by event id via append_event.
            target_thread, ev_session = _route(str(getattr(ev, "thread", "") or ""))
            try:
                ev.thread = target_thread  # ev["thread"] = root for swapped segments
            except Exception:
                pass
            existed = store.has_event_id(target_thread, ev.id, base_dir=base_dir)
            if not existed:
                # An event whose ts predates the target's current tail is backlog
                # (first-open catch-up, a mirrored segment, a reset re-ingest): it
                # lands at the tail by seq but belongs back in the middle.  Flag the
                # target for a ts resequence once this read finishes.
                try:
                    _ev_ts = store._event_ts(ev)
                    if _ev_ts is not None and _ev_ts > 0 and _ev_ts + _RESEAT_TS_TOLERANCE_S < _target_tail_ts(target_thread):
                        _mark_reseat(target_thread, base_dir=base_dir)
                except Exception:
                    pass
            stored = store.append_event(target_thread, ev, base_dir=base_dir)
            call_targets.add(target_thread)
            if str(getattr(stored, "role", "") or "") == "assistant":
                # The reply is in: whatever send was in flight for this session is no
                # longer pending. Done on the reply, not on the sender, because a
                # dispatch that was delivered but never answered must stay pending
                # (that is the receipt the HUD needs); the reply is what ends the wait.
                try:
                    from transplant import engine as _engine
                    _aroot, _arec = _engine.conversation_for(ev_session)
                    _asid = _engine._norm_id(ev_session)
                    if _arec and any(str(s.get("session_id") or "") == _asid and s.get("pending_run")
                                     for s in _arec.get("segments") or []):
                        _engine.clear_pending_run(_aroot, ev_session)
                except Exception:
                    pass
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

        if budget_exhausted:
            return appended

        reingest_done = False
        if rv and isinstance(new_cursor, Mapping):
            new_cursor = {**new_cursor, "rv": rv}
            if in_reingest or did_reset:
                if new_cursor.get("more") or int(new_cursor.get("offset") or 0) < int(new_cursor.get("size") or 0):
                    new_cursor["reingest"] = True  # still chunking: keep the marker
                else:
                    reingest_done = True
        elif in_reingest or did_reset:
            # Reader returned no cursor: a single-shot read is already complete.
            reingest_done = True
        if isinstance(new_cursor, Mapping) and new_cursor != cursor:
            cursors.set_cursor(prov, norm_path, new_cursor, base_dir=base_dir)
            if new_cursor.get("more") or int(new_cursor.get("offset") or 0) < int(new_cursor.get("size") or 0):  # bounded reader: next chunk
                return appended + ingest_path(path, provider=prov, thread=thread, base_dir=base_dir,
                                              root_providers=root_providers, broker=broker, bus=bus,
                                              skip_live=skip_live,
                                              event_budget=max(0, event_budget - appended))

        # This read finished (not budget-exhausted): merge any out-of-order
        # appends back into timestamp order.  A finished reader-version reingest
        # always resequences its target - reset+reappend cannot preserve order.
        try:
            if reingest_done:
                store.resequences_thread(root or thread_id, base_dir=base_dir, force=True)
            for _t in _reseat_take(call_targets, base_dir):
                if not (reingest_done and _t == (root or thread_id)):
                    store.resequences_thread(_t, base_dir=base_dir)
        except Exception:
            pass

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
        event_budget = min(MAX_EVENTS_PER_TICK, max(0, int(kw.get("event_budget", MAX_EVENTS_PER_TICK))))
        n = 0
        while True:
            if n >= event_budget:
                return n
            _DIRTY.discard(path)
            n += _ingest_path_unlocked(path, **{**kw, "event_budget": event_budget - n})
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
    unique_paths: list[str] = []
    for path in paths:
        norm = _normalize_watch_path(path)
        if norm not in seen:
            seen.add(norm)
            unique_paths.append(norm)

    if unique_paths:
        global _INGEST_BATCH_START
        with _BUSY_LOCK:
            start = _INGEST_BATCH_START % len(unique_paths)
            _INGEST_BATCH_START = (
                start + min(MAX_EVENTS_PER_TICK, len(unique_paths))
            ) % len(unique_paths)
        unique_paths = unique_paths[start:] + unique_paths[:start]

    total_appended = 0
    remaining = MAX_EVENTS_PER_TICK
    for index, path in enumerate(unique_paths):
        if remaining <= 0:
            break
        paths_left = len(unique_paths) - index
        quota = max(1, remaining // paths_left)
        appended = ingest_path(
            path,
            root_providers=root_providers,
            base_dir=base_dir,
            broker=broker,
            bus=bus,
            skip_live=skip_live,
            event_budget=quota,
        )
        total_appended += appended
        remaining -= appended
    return total_appended


def ingest_for_thread(thread: str, provider: str, *, base_dir: str | None = None) -> int:
    """Ingest source files for a thread when resolve() has no path. Never raises."""
    try:
        import manifest.sources as _sources

        # Bug 2: resolve conversation root; events for a segment land in root
        # (ingest_path -> _ingest_path_unlocked routes target_thread into root).
        session_id = thread
        try:
            from transplant import engine as _engine

            root, rec = _engine.conversation_for(session_id)
        except Exception:
            root, rec = (None, None)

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
            _derived = _derive_thread_id(provider, f)
            if _derived == session_id or (root and _derived == root):
                total += ingest_path(f, provider=provider, thread=session_id, base_dir=base_dir)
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
            from chat import swap as conversation_swap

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
