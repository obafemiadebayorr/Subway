"""First-hand Claude Code hook push into the live Manifest (unit M3).

Claude Code invokes ``python -m manifest.hook_push`` with a JSON object on
stdin (``session_id``, ``transcript_path``, ``hook_event_name`` plus
per-event fields).  Only transcript bytes *after* a persisted per-session
byte cursor are decoded with :mod:`manifest.readers.claude` and committed
through :class:`manifest.live.LiveWriter`, so the HUD gets a notice without a
file watcher.

This runs inside a hook: it must be fast, must write nothing to stdout and
must never fail the hook.  Every error path returns a benign result.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Mapping

# The installer invokes this through an absolute runner, so make both
# ``python -m manifest.hook_push`` and direct execution work from any cwd.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# Imports are deliberately lazy (inside _deps): a broken/missing dependency
# must not turn into a non-zero exit or a traceback from a hook.
def _deps() -> tuple[Any, Any, Any]:
    from manifest import cursors as cursors_mod
    from manifest import live as live_mod
    from manifest.readers import claude as claude_mod

    return cursors_mod, live_mod, claude_mod


def _text(value: Any) -> str:
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return ""
    try:
        return str(value).strip()
    except Exception:
        return ""


def _store_paths(spec: Mapping[str, Any], session_id: str) -> list[str]:
    """Store files a reader declares (manifest.readers.SOURCES) that hold *session_id*."""
    import glob
    from pathlib import Path

    from manifest.sources import _spec_roots

    found: list[str] = []
    for root in _spec_roots(spec, None, None):
        for pattern in spec.get("globs") or []:
            found.extend(p for p in glob.glob(os.path.join(root, pattern), recursive=True) if os.path.isfile(p))
    how = str(spec.get("thread_from") or "stem")
    if how == "row":
        return sorted(set(found))

    def thread_of(p: str) -> str:
        path = Path(p)
        if how == "parent":
            return path.parent.name
        if how == "stem_tail":
            return path.stem.rsplit("_", 1)[-1]
        return path.stem

    return sorted({p for p in found if thread_of(p) == session_id})


def _ingest_and_notify(provider: str, path: str, session_id: str, live_mod: Any, *,
                       base_dir: str | None = None, thread: str | None = "") -> int:
    """Read *path* through the watcher's own ingest (same cursor key, reader-version
    handling and chunk loop, so the hook never replays history the watcher read),
    then wake the HUD with one relay notice.  The thread is marked live-fed only
    once its source is read to the end, so a hook that is still catching up never
    switches the watcher off for a thread it has not covered.
    """
    from manifest import ingest

    appended = int(ingest.ingest_path(path, provider=provider,
                                      thread=(session_id if thread == "" else thread),
                                      base_dir=base_dir) or 0)
    # Wake the HUD on the session's own thread AND its conversation root: a
    # segment's rows are routed straight into the root by ingest, so a notice
    # naming only the segment would leave the root's live stream asleep.
    notice_threads = {session_id}
    try:
        from transplant import engine as _eng

        _root, _rec = _eng.conversation_for(session_id, provider)
        if _root:
            notice_threads.add(str(_root))
    except Exception:
        pass
    if appended > 0:
        for _t in notice_threads:
            try:
                live_mod.LiveWriter(thread=_t, provider=provider).commit([])
            except Exception:
                pass
        try:  # a switched conversation also shows this session's events in its first chat
            from manifest.segment_mirror import mirror_segment

            mirror_segment(session_id, provider, base_dir=base_dir)
        except BaseException:
            pass
    if _caught_up(provider, path, base_dir=base_dir):
        try:
            from manifest import live_marker

            live_marker.mark_live_fed(session_id, base_dir=base_dir, source="hook_push")
        except BaseException:
            pass
    return appended


def _caught_up(provider: str, path: str, *, base_dir: str | None = None) -> bool:
    try:
        from manifest import cursors

        cur = cursors.get_cursor(provider, path, base_dir=base_dir) or {}
        if cur.get("more"):
            return False
        if "size" in cur and "offset" in cur:
            return int(cur.get("offset") or 0) >= int(cur.get("size") or 0)
        return bool(cur)
    except Exception:
        return False


def process_store(provider: str, session_id: str, *, base_dir: str | None = None) -> int:
    """Push new records of one session from any declared reader store (non-Claude hooks).

    The store is found through the reader table, never a hard-coded path.  A
    per-(provider, session, file) cursor keeps each push incremental.
    """
    try:
        provider, session_id = _text(provider).lower(), _text(session_id)
        if not provider or not session_id:
            return 0
        # Subway's own workers stream through the pump adapters (manifest.live); a
        # second, reader-id copy of the same turns would duplicate them.
        if os.environ.get("SUBWAY_WORKER") == "1":
            return 0
        from manifest import live as live_mod
        from manifest.sources import reader_function, reader_specs

        specs = reader_specs()
        spec = specs.get(provider)
        if not spec:
            return 0
        fn = reader_function(provider, specs)
        if fn is None:
            return 0
        total = 0
        for path in _store_paths(spec, session_id):
            # Row stores (one shared db) fan out per session inside the reader: the
            # watcher's own shared cursor reads only rows past it, for every session.
            thread = None if spec.get("thread_from") == "row" else session_id
            total += _ingest_and_notify(provider, path, session_id, live_mod, base_dir=base_dir, thread=thread)
        return total
    except BaseException:
        return 0


# Claude Code writes transcript lines on its own schedule: a tool's result lands only
# after PostToolUse returns, and a reply's text can land after the hook that follows
# it.  So every hook makes sure one follower per session is running: it blocks on the
# OS's file-change notification (no polling), pushes each write as it lands, and exits
# after FOLLOW_IDLE_S without a write.  The turn's final Stop hook needs none.
FOLLOW_SKIP_EVENTS = ("Stop", "SessionEnd", "SubagentStop")
FOLLOW_IDLE_S = 10.0


def _follow_lock(session_id: str, base_dir: str | None = None) -> str:
    import hashlib

    root = base_dir or os.environ.get("SUBWAY_DIR") or os.path.expanduser("~/.subway")
    name = hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest()[:24]
    return os.path.join(root, "manifest", "followers", name + ".lock")


def _lock_fresh(path: str, idle_s: float) -> bool:
    import time

    try:
        return time.time() - os.path.getmtime(path) < idle_s + 5.0
    except OSError:
        return False


def _take_lock(path: str, idle_s: float) -> bool:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if _lock_fresh(path, idle_s):
        return False
    try:
        os.unlink(path)  # stale: its follower is gone
    except OSError:
        pass
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except OSError:
        return False


def follow_growth(path: str, session_id: str, *, base_dir: str | None = None,
                  idle_s: float = FOLLOW_IDLE_S, waiter: Any = None) -> int:
    """Push *path* on every write until it goes quiet for *idle_s*; one per session."""
    lock = _follow_lock(session_id, base_dir)
    total = 0
    try:
        if not _take_lock(lock, idle_s):
            return 0
    except BaseException:
        return 0
    try:
        if waiter is None:
            from manifest.file_wait import wait_for_change as waiter
        _cursors_mod, live_mod, claude_mod = _deps()
        provider = _text(getattr(claude_mod, "PROVIDER_ID", "")) or "claude"
        while True:
            size = os.path.getsize(path)
            total += _ingest_and_notify(provider, path, session_id, live_mod, base_dir=base_dir)
            os.utime(lock, None)  # keep the lock fresh while alive
            if not waiter(path, idle_s, size):
                return total
    except BaseException:
        return total
    finally:
        try:
            os.unlink(lock)
        except OSError:
            pass


def _spawn_follower(path: str, session_id: str) -> None:
    """Start :func:`follow_growth` detached, unless this session already has one."""
    if os.environ.get("SUBWAY_WORKER") == "1":
        return
    if _lock_fresh(_follow_lock(session_id), FOLLOW_IDLE_S):
        return
    try:
        import subprocess

        kw: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                              "stderr": subprocess.DEVNULL, "close_fds": True}
        if sys.platform == "win32":
            kw["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0x8)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200))
        else:
            kw["start_new_session"] = True
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "--follow", path, session_id], **kw)
    except BaseException:
        pass


def process(payload: Any, *, base_dir: str | None = None) -> int:
    """Push one hook payload; return the number of newly decoded events.

    Malformed payloads, missing transcripts, empty session ids and any I/O
    failure are skipped silently.  Duplicate delivery is impossible: the
    byte cursor stops re-reading and LiveWriter/store dedup by id (and seq).

    A payload naming another ``provider`` (or an Antigravity hook payload,
    which carries ``conversationId``) goes through :func:`process_store`.

    On a UserPromptSubmit payload with a pending revert, main() may emit one
    JSON hook response line to stdout so the agent receives the notice.
    """
    try:
        if not isinstance(payload, Mapping):
            return 0
        other = _text(payload.get("provider")).lower()
        if not other and payload.get("conversationId"):
            other = "antigravity"
        # A transcript file is pushed directly; a store-backed provider names itself.
        if other and not _text(payload.get("transcript_path")):
            sid = _text(payload.get("session_id") or payload.get("sessionID") or payload.get("conversationId"))
            return process_store(other, sid, base_dir=base_dir)
        session_id = _text(payload.get("session_id"))
        if not session_id:
            return 0
        transcript = _text(payload.get("transcript_path"))
        if not transcript:
            return 0
        try:
            if not os.path.isfile(transcript):
                return 0
        except Exception:
            return 0

        _cursors_mod, live_mod, claude_mod = _deps()
        provider = _text(getattr(claude_mod, "PROVIDER_ID", "")) or "claude"
        got = _ingest_and_notify(provider, transcript, session_id, live_mod, base_dir=base_dir)
        if base_dir is None and _text(payload.get("hook_event_name")) not in FOLLOW_SKIP_EVENTS:
            _spawn_follower(transcript, session_id)
        return got
    except BaseException:
        # A hook must never fail: no stdout, no exception, exit 0.
        return 0


# Prompt-submit events of hooks that cannot inject context into the model turn.
# These are event names, not provider names: for them the revert notice is sent
# as a follow-up through Subway's own chat send path instead of a hook response.
FOLLOWUP_PROMPT_EVENTS = ("beforeSubmitPrompt", "userPromptSubmitted")

# Session-id keys seen in prompt-submit hook payloads (hook vendors differ).
_FOLLOWUP_ID_KEYS = ("session_id", "sessionID", "sessionId", "conversationId", "conversation_id", "thread_id", "chat_id")


def _followup_session(payload: Mapping[str, Any]) -> str:
    """The session a prompt-submit hook is about, across payload shapes."""
    for key in _FOLLOWUP_ID_KEYS:
        sid = _text(payload.get(key))
        if sid:
            return sid
    return ""


def _deliver_followup(chat_id: str, notice: str, source: str = "", sender: Any = None) -> bool:
    """Send a revert notice as a follow-up through the HUD's own send path.

    Never blocks or denies the prompt: the send path queues a message while a
    turn is still running.  A stub ``sender`` is accepted so this is testable
    without agent CLIs or a HUD.
    """
    if not chat_id or not notice:
        return False
    fn = sender
    if fn is None:
        try:
            from providers.lines import send_to_chat as fn
        except Exception:
            fn = None
    delivered = False
    if fn is not None:
        try:
            res = fn(chat_id, notice)
            delivered = bool(isinstance(res, dict) and (res.get("delivered") or res.get("ok")))
        except Exception:
            delivered = False
    if not delivered and source:
        # No live channel: leave it in the per-chat queue for the current turn to drain.
        try:
            from chat import queue as chat_queue
            chat_queue.put(source, chat_id, notice)
        except Exception:
            pass
    return delivered


def _session_context(eng: Any, sid: str, payload: Mapping[str, Any]) -> str:
    try:
        from threads import primer  # revert notice first, then the thread primer
        return primer.take_session_context(sid, _text(payload.get("provider")))
    except Exception:
        return eng.take_cut_notice(sid)


def _fill(shape: Any, text: str) -> Any:
    if isinstance(shape, str):
        return shape.replace("{text}", text)
    if isinstance(shape, list):
        return [_fill(v, text) for v in shape]
    return {k: _fill(v, text) for k, v in shape.items()} if isinstance(shape, Mapping) else shape


def _hook_context_spec(provider: str, event: str) -> Mapping[str, Any]:
    """Adapter data saying how this agent's hooks take injected context, for this event."""
    from transplant import registry
    specs = [(pid, (getattr(a, "data", None) or {}).get("hook_context") or {})
             for pid, a in (registry.adapters() or {}).items()]
    try:  # agents without a transplant adapter keep their reply shape here
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook_context.json"), encoding="utf-8") as f:
            specs += [(_text(s.get("provider")), s) for s in json.load(f) if isinstance(s, dict)]
    except (OSError, ValueError):
        pass
    found = [spec for pid, spec in specs
             if event in (spec.get("events") or []) and (not provider or pid == provider)]
    return found[0] if len(found) == 1 else {}


def adapter_context_reply(payload: Any) -> str:
    """The JSON line to print for agents with an adapter-defined reply shape; "" otherwise."""
    if not isinstance(payload, Mapping):
        return ""
    event = _text(payload.get("hook_event_name") or payload.get("hookEventName"))
    sid = _followup_session(payload)
    spec = _hook_context_spec(_text(payload.get("provider")).lower(), event) if event and sid else {}
    if not spec or any(payload.get(k) != v for k, v in (spec.get("when") or {}).items()):
        return ""
    try:
        from threads import primer
        text = primer.take_session_context(sid, _text(payload.get("provider")))
    except Exception:
        text = ""
    return json.dumps(_fill(spec.get("reply") or {}, text)) if text else ""


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m manifest.hook_push``. Always returns 0."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 3 and args[0] == "--follow":
        follow_growth(args[1], args[2])
        return 0
    raw: Any = b""
    try:
        stream = getattr(sys, "stdin", None)
        buffer = getattr(stream, "buffer", None)
        raw = buffer.read() if buffer is not None else stream.read()
    except BaseException:
        raw = b""

    payload: Any = None
    try:
        if isinstance(raw, bytes):
            text = raw.decode("utf-8", errors="replace")
        else:
            text = str(raw)
        if text.strip():
            payload = json.loads(text)
    except BaseException:
        payload = None

    try:
        # ``--provider X``: the installer names the reader store for agents whose
        # payload does not say who sent it.  Their transcript_path (if any) is not
        # the store the reader uses, so the push goes through the store path.
        if "--provider" in args and isinstance(payload, dict):
            i = args.index("--provider")
            if i + 1 < len(args) and args[i + 1].strip():
                payload = dict(payload)
                payload["provider"] = args[i + 1].strip()
                payload.pop("transcript_path", None)
                payload.setdefault("session_id", payload.get("conversation_id") or payload.get("thread_id")
                                   or payload.get("sessionId") or "")
        # ``--event X``: for agents whose payload carries no event name.
        if "--event" in args[:-1] and isinstance(payload, dict) and not (
                payload.get("hook_event_name") or payload.get("hookEventName")):
            payload = dict(payload)
            payload["hook_event_name"] = args[args.index("--event") + 1].strip()
    except BaseException:
        pass
    # Replies go out before the ingest: a long first ingest must not run the hook past its timeout.
    try:
        line = adapter_context_reply(payload)
        if line:
            print(line, flush=True)
    except BaseException:
        pass
    try:
        if isinstance(payload, dict) and payload.get("hook_event_name") == "UserPromptSubmit":
            sid = _text(payload.get("session_id") or payload.get("sessionID") or payload.get("conversationId"))
            if sid:
                try:
                    from transplant import engine as _eng
                except Exception:
                    _eng = None
                if _eng is not None:
                    notice = _session_context(_eng, sid, payload)
                    if notice:
                        print(json.dumps({
                            "hookSpecificOutput": {
                                "hookEventName": "UserPromptSubmit",
                                "additionalContext": notice,
                            }
                        }), flush=True)
    except BaseException:
        pass
    try:
        process(payload)
    except BaseException:
        pass
    try:
        # Hooks that cannot add context to the turn deliver the same notice as a
        # follow-up message.  take_cut_notice is single-consumer, so a concurrent
        # HUD send never delivers it twice.
        if isinstance(payload, dict) and _text(payload.get("hook_event_name")) in FOLLOWUP_PROMPT_EVENTS:
            sid = _followup_session(payload)
            if sid:
                try:
                    from transplant import engine as _eng
                except Exception:
                    _eng = None
                if _eng is not None:
                    notice = _session_context(_eng, sid, payload)
                    if notice:
                        source = ""
                        if "--provider" in args:
                            i = args.index("--provider")
                            if i + 1 < len(args):
                                source = args[i + 1].strip()
                        _deliver_followup(sid, notice, source=source)
    except BaseException:
        pass
    return 0


# Friendly aliases for callers that drive hooks in-process.
handle = process
handle_event = process
run = process


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BaseException:
        sys.exit(0)


__all__ = ["process", "handle", "handle_event", "run", "main", "follow_growth"]
