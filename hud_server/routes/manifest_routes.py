"""GET /api/manifest route handler (extracted from hud_server.handlers)."""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Dict, List

import server as _s
from hud_server import handlers as _h
from hud_server.helpers import _is_starting_chat


def _peer_event_ok(*a, **k):
    return _h._peer_event_ok(*a, **k)


def _ingest_one_source(session_id: str, provider: str, path: str | None) -> None:
    """Catch-up ingest a single source session (path if known, else resolve by id)."""
    import manifest.ingest as _ingest

    if not provider:
        return
    # explicit path on the segment wins; else resolve the chat for its path/source
    chat_path = path
    chat_source = provider
    if not chat_path:
        try:
            chat = _s.resolve(session_id)
        except Exception:
            chat = None
        if isinstance(chat, dict):
            chat_path = chat.get("path")
            chat_source = str(chat.get("source") or provider)
    if chat_path and os.path.exists(str(chat_path)):
        _ingest.ingest_path(str(chat_path), provider=str(chat_source), thread=session_id)
    elif hasattr(_ingest, "ingest_for_thread"):
        _ingest.ingest_for_thread(session_id, str(chat_source))


def _first_open_ingest(thread: str) -> None:
    """First-open catch-up: re-ingest source + every conversation segment into root.

    Bug 2: multi-segment (provider-swapped) conversations must catch up EVERY
    segment (Devin, OpenCode, Copilot, ...) into the root thread's manifest.
    Never raises.
    """
    try:
        import manifest.ingest as _ingest  # noqa: F401  (ensure import works)
    except Exception:
        return

    # 1) the thread itself (original first-open behavior)
    try:
        chat = _s.resolve(thread)
    except Exception:
        chat = None
    if isinstance(chat, dict):
        _chat_path = chat.get("path")
        _chat_source = chat.get("source")
        if _chat_source:
            if _chat_path and os.path.exists(str(_chat_path)):
                try:
                    _ingest.ingest_path(str(_chat_path), provider=str(_chat_source))
                except Exception:
                    pass
            elif not _chat_path and hasattr(_ingest, "ingest_for_thread"):
                try:
                    _ingest.ingest_for_thread(thread, str(_chat_source))
                except Exception:
                    pass

    # 2) every swapped segment of the conversation, caught up into root
    try:
        from transplant import engine as _eng
        _root, _rec = _eng.conversation_for(thread)
    except Exception:
        _root, _rec = None, None
    if not _rec:
        return
    segs = _rec.get("segments") or []
    if not isinstance(segs, list):
        return
    seen: set[str] = set()
    for seg in segs:
        if not isinstance(seg, dict):
            continue
        seg_session = str(seg.get("session_id") or "").strip()
        if not seg_session or seg_session in seen:
            continue
        seen.add(seg_session)
        seg_provider = str(seg.get("provider") or "").strip()
        seg_path = seg.get("path") or seg.get("ref")
        seg_path = str(seg_path) if seg_path else None
        # ref is usually a session id, not a file; only treat as path if it exists
        if seg_path and not os.path.exists(seg_path):
            seg_path = None
        try:
            _ingest_one_source(seg_session, seg_provider, seg_path)
        except Exception:
            pass
        # Events a segment wrote before it was linked to this conversation landed in
        # its own thread, and its read position is already at the end, so the ingest
        # above never moves them. Copy any the conversation is missing (idempotent).
        if seg_session != str(_root or thread):
            try:
                from manifest.segment_mirror import mirror_segment
                mirror_segment(seg_session, seg_provider)
            except Exception:
                pass


def handle_get_manifest(self, query: Dict[str, List[str]]) -> None:
    SubwayHUDHandler = _h.SubwayHUDHandler
    thread = (query.get("thread") or [""])[0].strip()
    project = (query.get("project") or [""])[0].strip()
    if bool(thread) == bool(project):
        self._deny(400, "Provide exactly one of 'thread' or 'project'")
        return


    if project:
        from system import vfs
        try:
            limit = (query.get("limit") or [str(vfs.MAX_FILES)])[0]
            self.send_json(vfs.manifest(project, limit=limit))
        except ValueError as e:
            self._deny(400, str(e))
        except FileNotFoundError as e:
            self._deny(404, str(e))
        return

    # thread manifest
    # Validate thread id: reject empty, >200 chars, or containing unsafe patterns
    if not thread or len(thread) > 200 or any(p in thread for p in ("..", "/", "\\")):
        self._deny(400, "Invalid thread identifier")
        return

    resolved_id = None
    if ":" not in thread:
        try:
            from providers import lines as provider_lines
            handoff_map = provider_lines._load_handoff_map() or {}
            candidate = handoff_map.get(thread)
            if isinstance(candidate, str) and candidate and candidate != thread:
                if len(candidate) > 200 or any(p in candidate for p in ("..", "/", "\\")):
                    self._deny(400, "Invalid thread identifier")
                    return
                thread = candidate
                resolved_id = candidate
        except Exception:
            pass

    def _qint(name: str):
        vals = query.get(name)
        if not vals:
            return None, False
        raw = vals[0]
        try:
            return int(raw), True
        except Exception:
            raise ValueError(f"Invalid integer for '{name}'")

    try:
        limit_raw = (query.get("limit") or ["60"])[0]
        try:
            limit = int(limit_raw)
        except Exception:
            raise ValueError("Invalid integer for 'limit'")
        if limit <= 0:
            raise ValueError("Invalid integer for 'limit'")
        skip_meta = (query.get("skip_meta") or [""])[0] in ("1", "true")

        cursor_specs = []
        for canon, aliases in (("before", ("before", "before_seq")),
                               ("after", ("after", "after_seq")),
                               ("around", ("around", "around_seq"))):
            found_val = None
            found = False
            for a in aliases:
                v, present = _qint(a)
                if present:
                    if found and found_val != v:
                        # same semantic cursor given twice inconsistently
                        raise ValueError(f"Conflicting values for '{canon}'")
                    found = True
                    found_val = v
            if found:
                cursor_specs.append((canon, found_val))
        if len(cursor_specs) > 1:
            self._deny(400, "Provide at most one of before/after/around")
            return

        before = after = around = None
        for name, val in cursor_specs:
            if name == "before":
                before = val
            elif name == "after":
                after = val
            elif name == "around":
                around = val

        # First-read ingest.
        # Bug 1: when manifest.jsonl ALREADY exists on disk and this is an
        # initial tail open (no before/after/around cursor), serve page_events
        # IMMEDIATELY (<20ms) and kick off the catch-up / READER_VERSION
        # re-ingest in a daemon background thread. Only run ingest synchronously
        # when manifest.jsonl does NOT exist yet (nothing to serve).
        ingest_error = None
        try:
            _manifest_path = os.path.join(str(_s.SUBWAY_DIR), "threads", thread, "manifest.jsonl")
            _manifest_exists = os.path.exists(_manifest_path)
            _opened_at = SubwayHUDHandler.__dict__.get("_mf_opened_at")
            if not isinstance(_opened_at, dict):
                _opened_at = {}
                SubwayHUDHandler._mf_opened_at = _opened_at
            _initial_tail_open = before is None and after is None and around is None
            _now_t = time.time()
            _needs_catchup = (_now_t - float(_opened_at.get(thread, 0.0))) >= 5.0
            if _needs_catchup:
                _opened_at[thread] = _now_t

            if not _manifest_exists:
                # Nothing on disk to serve yet: ingest synchronously.
                try:
                    _first_open_ingest(thread)
                except Exception as exc:
                    ingest_error = str(exc)
                    logging.getLogger(__name__).exception(
                        "Manifest first-open ingest failed for thread %s", thread
                    )
            elif _initial_tail_open and _needs_catchup:
                # Serve existing tail now; catch up any new IDE/disk rows in background.
                threading.Thread(target=_first_open_ingest, args=(thread,), daemon=True).start()
        except Exception:
            pass

        from manifest import index as manifest_index
        from manifest import state as manifest_state

        events, lowest_scanned = manifest_index.page_events_scanned(
            thread,
            before=before,
            after=after,
            around=around,
            limit=limit,
            base_dir=str(_s.SUBWAY_DIR),
            skip_meta=skip_meta,
        )
        st = manifest_state.load_state(thread, base_dir=str(_s.SUBWAY_DIR))
        event_dicts = [ev.to_dict() for ev in events]
        oldest_seq = event_dicts[0]["seq"] if event_dicts else None
        newest_seq = event_dicts[-1]["seq"] if event_dicts else None
        head_seq = st.get("head_seq", 0)
        try:
            _seqs, _ = manifest_index._get_arrays(thread, base_dir=str(_s.SUBWAY_DIR))
            if _seqs and _seqs[-1] > head_seq:
                head_seq = _seqs[-1]
        except Exception:
            pass
        if isinstance(newest_seq, int) and newest_seq > head_seq:
            head_seq = newest_seq
        if not event_dicts:
            has_more = False
        elif after is not None:
            has_more = len(event_dicts) >= limit
        elif before is not None:
            if skip_meta:
                has_more = isinstance(lowest_scanned, int) and lowest_scanned > 1
            else:
                has_more = isinstance(oldest_seq, int) and oldest_seq > 1
        elif around is not None:
            has_more = (isinstance(oldest_seq, int) and oldest_seq > 1) or (
                isinstance(newest_seq, int) and isinstance(head_seq, int) and newest_seq < head_seq
            )
        else:
            has_more = isinstance(oldest_seq, int) and oldest_seq > 1

        pm = getattr(self, "_peer_manifest", None)
        if pm:
            event_dicts = [e for e in event_dicts if _peer_event_ok(e, pm == "decisions")]
        page_seqs = [e["seq"] for e in event_dicts if isinstance(e.get("seq"), int)]
        min_seq = min(page_seqs) if page_seqs else None
        if skip_meta and isinstance(lowest_scanned, int):
            min_seq = lowest_scanned
        max_seq = max(page_seqs) if page_seqs else None
        cut_pub = None
        try:
            from transplant import engine as _eng
            _c = _eng.cut_for(thread)
            if isinstance(_c, dict):
                cut_pub = {
                    "seq": _c.get("seq"),
                    "sent": bool(_c.get("sent")),
                    "ranges": list(_c.get("ranges") or []),
                }
        except Exception:
            cut_pub = None
        response = {
            "thread": thread,
            "events": event_dicts,
            "head_seq": head_seq,
            "era": st.get("era", 0),
            "has_older": isinstance(min_seq, int) and min_seq > 1,
            "has_newer": (
                isinstance(max_seq, int)
                and isinstance(head_seq, int)
                and max_seq < head_seq
            ),
            "min_seq": min_seq,
            "max_seq": max_seq,
            "has_more": has_more,
            "oldest_seq": oldest_seq,
            "newest_seq": newest_seq,
            "starting": bool(not event_dicts and not pm and _is_starting_chat(thread)),  # launched, no transcript yet
            "cut": cut_pub,
            "ingest_error": ingest_error,
        }
        if resolved_id is not None:
            response["resolved_id"] = resolved_id
        self.send_json(response)
    except ValueError as e:
        self._deny(400, str(e))
    except Exception as e:
        self._deny(400, str(e))
    return


def dispatch_manifest_action(
    action: str,
    payload: Dict[str, Any],
    *,
    base_dir: str | None = None,
) -> Dict[str, Any]:
    """Dispatch a Manifest action with its live provider/mail integrations."""
    from manifest.actions import dispatch_action
    from providers import lines as provider_lines

    def _send_to(chat_id: str, text: str, data: Dict[str, Any]) -> Dict[str, Any]:
        return provider_lines.send_to_chat(
            chat_id,
            text,
            source=str(data.get("provider") or ""),
            model=str(data.get("model") or ""),
            effort=str(data.get("effort") or ""),
        )

    def _send_dispatch(data: Dict[str, Any]) -> Dict[str, Any]:
        return _send_to(str(data.get("thread") or ""), str(data.get("text") or ""), data)

    def _stack_dispatch(data: Dict[str, Any]) -> Dict[str, Any]:
        return _send_to(str(data.get("worker_id") or ""), str(data.get("text") or ""), data)

    def _mail_dispatch(data: Dict[str, Any]) -> Dict[str, Any]:
        from cli_tools.notes import t_send_note

        result = t_send_note(
            to=str(data.get("to_chat") or ""),
            text=str(data.get("text") or ""),
            from_chat=str(data.get("from_chat") or data.get("thread") or ""),
            mode="fast" if data.get("fast") else "",
        )
        detail = str(result or "")
        ok = not detail.lstrip().lower().startswith(("error:", "refused:"))
        return {"ok": ok, "delivered": ok, "detail": detail}

    def _event_timestamp(thread: str, at_seq: int) -> float:
        from manifest.store import read_events

        event = next(
            (ev for ev in read_events(thread, base_dir=base_dir) if ev.seq == at_seq),
            None,
        )
        if event is None:
            raise ValueError(f"manifest event {at_seq} was not found")
        try:
            timestamp = float(event.ts)
        except (TypeError, ValueError):
            timestamp = 0.0
        if timestamp <= 0:
            raise ValueError(f"manifest event {at_seq} has no usable timestamp")
        return timestamp

    def _fork_dispatch(data: Dict[str, Any]) -> Dict[str, Any]:
        from chat import swap as conversation_swap
        import forks_store

        thread = str(data.get("thread") or "")
        at_seq = data.get("at_seq")
        if not isinstance(at_seq, int) or isinstance(at_seq, bool):
            return {"ok": False, "error": "at_seq must be an integer"}
        try:
            chat = _s.resolve(thread, strict=True)
        except Exception:
            chat = {}
        chat = chat if isinstance(chat, dict) else {}
        source = forks_store.canon(str(chat.get("source") or data.get("provider") or ""))
        target = forks_store.canon(str(data.get("provider") or source))
        if not target:
            return {"ok": False, "error": "provider is required for a fork"}
        chat_id = str(chat.get("id") or thread)
        if thread.startswith("thread_") and chat.get("id"):
            chat_id = str(chat["id"])
        project_dir = str(
            chat.get("project_dir")
            or chat.get("_project_path")
            or chat.get("cwd")
            or chat.get("project")
            or ""
        )
        try:
            cut_ts = _event_timestamp(thread, at_seq)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return conversation_swap.fork_chat(
            chat,
            chat_id,
            source,
            target,
            str(data.get("text") or "").strip() or "Continue from here.",
            cut_ts,
            tid=str(data.get("child_thread") or ""),
            model=str(data.get("model") or ""),
            effort=str(data.get("effort") or ""),
            project_dir=project_dir,
        )

    def _rewind_dispatch(thread: str, at_seq: int) -> Dict[str, Any]:
        import forks

        timestamp = _event_timestamp(thread, at_seq)
        return forks.rewind_thread(
            thread_id=thread,
            at=timestamp,
            note=f"Manifest rewind at sequence {at_seq}",
            base_dir=base_dir,
        )

    act = action.strip().lower()
    kwargs: Dict[str, Any] = {}
    if act == "send":
        kwargs["dispatcher"] = _send_dispatch
    elif act == "stack":
        kwargs["dispatcher"] = _stack_dispatch
    elif act == "mail":
        kwargs["dispatcher"] = _mail_dispatch
    elif act in ("fork", "fork_and_rewind", "rewind"):
        kwargs["fork_dispatcher"] = _fork_dispatch
        kwargs["rewind_fn"] = _rewind_dispatch
    return dispatch_action(action, payload, base_dir=base_dir, **kwargs)
