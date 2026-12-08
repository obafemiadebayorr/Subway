"""Thread digest sidecar — a standby per-thread orchestrator (Tier-0 + Tier-1).

See plan/thread-digest-sidecar.md.

Every entry thread gets a standby observer that:

1. Binds structured lifecycle events to ``entry_thread_id``
   (``caller_chat_id`` / ``parent_chat_id`` / ``conversation`` / ``thread_root``).
2. Taps ONLY structured lifecycle events — ``worker_done``, ``worker_failed``,
   ``review_ended``, ``permission_request``, ``stall``, ``mail`` — and strips
   noise (raw transcripts, ``tool_call`` / ``thinking`` / ``tool_result`` blocks).
3. Coalesces bursts with a per-thread quiet-period debounce (default 30.0s,
   ``debounce_sec`` / ``SUBWAY_DIGEST_DEBOUNCE_SEC``); N workers finishing
   together produce ONE digest. ``flush(entry_thread_id)`` forces immediate flush.
4. Two-tier digest:
   - Tier 0: pure Python rollup, 0 tokens.
   - Tier 1: cheap LLM, event-driven ONLY when ``needs_tier1(events)``
     (conflicting verdicts/reports, unexplained failure, explicit user query),
     input capped strictly to <= 4096 bytes of structured metadata.
5. Dual output on flush (both best-effort, never raise):
   - ``role: "subway"`` manifest orchestration event, ``block.type ==
     "thread_digest"``, via manifest/actions.py (0 agent context tokens).
   - When ``needs_attention``, a SINGLE batched ``send_note`` wake to the
     entry thread instead of N per-worker notes.

Enable check: ``SUBWAY_THREAD_DIGEST`` env (default enabled unless "0"/"false")
and ``config.json`` key ``thread_digest_sidecar``.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

LIFECYCLE_EVENT_KINDS = frozenset({
    "worker_done",
    "worker_failed",
    "review_ended",
    "permission_request",
    "stall",
    "mail",
    "decision",
})

URGENT_KINDS = frozenset({"permission_request", "decision", "worker_failed", "stall"})


def is_urgent_event(kind: str, payload: Any) -> bool:
    """True when an event must bypass the debounce window."""
    if kind in URGENT_KINDS:
        return True
    if isinstance(payload, Mapping):
        if payload.get("urgent") is True or payload.get("conflict") is True:
            return True
        try:
            rem = payload.get("active_workers_remaining")
            if rem is not None and not isinstance(rem, bool) and int(rem) == 0:
                return True
        except (TypeError, ValueError):
            pass
    if kind not in LIFECYCLE_EVENT_KINDS:
        from worker_supervision.decisions import decide

        result = decide(
            "Should this unknown lifecycle event bypass digest debounce?",
            {"ambiguous": True, "event_kind": str(kind)},
            ["urgent", "not_urgent"],
            default="not_urgent",
        )
        return result.get("choice") == "urgent"
    return False

# Manifest block types that are pure noise — never digested.
NOISE_BLOCK_TYPES = frozenset({
    "tool_call",
    "thinking",
    "tool_result",
    "tool_use",
    "tool-use",
    "reasoning",
})

# Transcript-ish event types that are not structured lifecycle events.
TRANSCRIPT_EVENT_TYPES = frozenset({
    "transcript",
    "raw_transcript",
    "transcript_block",
    "message",
})

DEFAULT_DEBOUNCE_SEC = 30.0
MAX_TIER1_BYTES = 4096

ENV_ENABLE = "SUBWAY_THREAD_DIGEST"
ENV_DEBOUNCE = "SUBWAY_DIGEST_DEBOUNCE_SEC"
CONFIG_KEY = "thread_digest_sidecar"

_FALSEY = {"0", "false", "off", "no", "none", "disabled", ""}
_TRUEY = {"1", "true", "on", "yes", "enabled"}


_DIGEST_HOST_LOCK = threading.Lock()
_DIGEST_HOST_STOP = threading.Event()
_DIGEST_HOST_THREAD: Optional[threading.Thread] = None
_DIGEST_HOST_BASE_DIR = ""


def _digest_queue_paths(base_dir: str) -> tuple[str, str, str]:
    queue_dir = os.path.join(base_dir, "digest_queue")
    return queue_dir, os.path.join(queue_dir, ".notify"), os.path.join(queue_dir, "host.json")


def _host_pid_alive(base_dir: str) -> bool:
    _, _, state_path = _digest_queue_paths(base_dir)
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            pid = int(json.load(f).get("pid") or 0)
        if pid <= 0 or pid == os.getpid():
            return False
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _append_queue_line(path: str, line: str, lock_name: str) -> bool:
    import server as _s

    with _s._state_lock(lock_name):
        created = not os.path.exists(path)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
    return created


def _queue_event_for_live_hud(entry_thread_id: str, event: Mapping[str, Any]) -> bool:
    try:
        import server as _s
        from threads import safe_name

        base_dir = os.path.abspath(os.environ.get("SUBWAY_DIR") or _s.SUBWAY_DIR)
        if not _host_pid_alive(base_dir):
            return False
        queue_dir, notify_path, _ = _digest_queue_paths(base_dir)
        os.makedirs(queue_dir, mode=0o700, exist_ok=True)
        safe_thread = safe_name(entry_thread_id)
        queue_path = os.path.join(queue_dir, safe_thread + ".jsonl")
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
        _append_queue_line(queue_path, line, "digest_queue_" + safe_thread)
        # Always ping the notify file: it only grows, so the host's size watch can't miss it.
        # A drained queue file is truncated, and a refill of equal length looks unchanged.
        _append_queue_line(notify_path, f"{time.time_ns()}\n", "digest_queue_notify")
        return True
    except Exception:
        return False


def _digest_waiter_available() -> bool:
    import select
    import sys

    return sys.platform == "win32" or sys.platform.startswith("linux") or hasattr(select, "kqueue")


def _log_digest_error(operation: str, exc: Exception) -> None:
    try:
        import server as _s
        _s.log(f"Thread digest {operation} failed: {exc}")
    except Exception:
        pass


def _write_digest_host_state(base_dir: str) -> None:
    import tempfile

    _, _, state_path = _digest_queue_paths(base_dir)
    fd, tmp = tempfile.mkstemp(prefix=".host-", suffix=".json", dir=os.path.dirname(state_path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "heartbeat": time.time()}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, state_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _drain_digest_queue(base_dir: str, sidecar: ThreadDigestSidecar) -> int:
    import glob
    import server as _s

    queue_dir, _, _ = _digest_queue_paths(base_dir)
    consumed = 0
    for path in sorted(glob.glob(os.path.join(queue_dir, "*.jsonl"))):
        safe_thread = os.path.basename(path)[:-6]
        keep: List[str] = []
        with _s._state_lock("digest_queue_" + safe_thread):
            try:
                with open(path, "r+", encoding="utf-8") as f:
                    lines = f.readlines()
                    for line in lines:
                        try:
                            event = json.loads(line)
                            entry = str(event.get("entry_thread_id") or "")
                            kind = str(event.get("event_kind") or "")
                            payload = event.get("payload")
                            if not entry or not kind or not isinstance(payload, Mapping):
                                continue
                        except (ValueError, TypeError, AttributeError):
                            continue
                        if sidecar.record_event(entry, kind, payload, defer_worker_done=True):
                            consumed += 1
                        else:
                            keep.append(line)
                    if keep != lines:
                        f.seek(0)
                        f.truncate()
                        f.writelines(keep)
                        f.flush()
                        os.fsync(f.fileno())
            except FileNotFoundError:
                continue
    return consumed


def _digest_host_loop(base_dir: str, sidecar: ThreadDigestSidecar) -> None:
    import glob
    import server as _s
    from manifest.file_wait import wait_for_change

    queue_dir, notify_path, _ = _digest_queue_paths(base_dir)
    if not _digest_waiter_available():
        try:
            while not _DIGEST_HOST_STOP.is_set():
                _write_digest_host_state(base_dir)
                _drain_digest_queue(base_dir, sidecar)
                _DIGEST_HOST_STOP.wait(5.0)
        except Exception as exc:
            _s.log(f"Thread digest host stopped: {exc}")
        finally:
            _remove_digest_host_state(base_dir)
        return

    changed = threading.Event()
    watched: set[str] = set()
    watcher_threads: List[threading.Thread] = []

    def watch(path: str, initial_size: int) -> None:
        if path in watched:
            return
        watched.add(path)

        def wait_on_file() -> None:
            known_size = initial_size
            while not _DIGEST_HOST_STOP.is_set():
                wait_for_change(path, 3600.0, known_size=known_size)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    return
                if size != known_size:
                    known_size = size
                    changed.set()

        watcher = threading.Thread(target=wait_on_file, name="thread-digest-file-wait", daemon=True)
        watcher_threads.append(watcher)
        watcher.start()

    try:
        watch(notify_path, os.path.getsize(notify_path))
        for path in glob.glob(os.path.join(queue_dir, "*.jsonl")):
            watch(path, 0)
        changed.set()
        while not _DIGEST_HOST_STOP.is_set():
            changed.wait()
            changed.clear()
            if _DIGEST_HOST_STOP.is_set():
                break
            _write_digest_host_state(base_dir)
            for path in glob.glob(os.path.join(queue_dir, "*.jsonl")):
                watch(path, 0)
            _drain_digest_queue(base_dir, sidecar)
    except Exception as exc:
        _s.log(f"Thread digest host stopped: {exc}")
    finally:
        _DIGEST_HOST_STOP.set()
        for watcher in watcher_threads:
            if watcher is not threading.current_thread():
                watcher.join(timeout=0.1)
        _remove_digest_host_state(base_dir)


def _remove_digest_host_state(base_dir: str) -> None:
    _, _, state_path = _digest_queue_paths(base_dir)
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
        if int(state.get("pid") or 0) == os.getpid():
            os.unlink(state_path)
    except (OSError, ValueError, TypeError, AttributeError):
        pass


def start_digest_host(base_dir: Optional[str] = None) -> bool:
    """Run the durable queue consumer in the long-lived HUD process."""
    global _DIGEST_HOST_THREAD, _DIGEST_HOST_BASE_DIR
    import server as _s

    root = os.path.abspath(base_dir or _s.SUBWAY_DIR)
    with _DIGEST_HOST_LOCK:
        if _DIGEST_HOST_THREAD is not None and _DIGEST_HOST_THREAD.is_alive():
            return _DIGEST_HOST_BASE_DIR == root
        queue_dir, notify_path, _ = _digest_queue_paths(root)
        os.makedirs(queue_dir, mode=0o700, exist_ok=True)
        with _s._state_lock("digest_queue_notify"):
            with open(notify_path, "w", encoding="utf-8"):  # reset: queue files are drained at start
                pass
        _DIGEST_HOST_STOP.clear()
        _DIGEST_HOST_BASE_DIR = root
        _write_digest_host_state(root)
        _DIGEST_HOST_THREAD = threading.Thread(
            target=_digest_host_loop, args=(root, get_sidecar()),
            name="thread-digest-host", daemon=True,
        )
        _DIGEST_HOST_THREAD.start()
        return True


def stop_digest_host(timeout: float = 2.0) -> None:
    """Stop the consumer cleanly; primarily useful for bounded host shutdowns."""
    global _DIGEST_HOST_THREAD
    thread = _DIGEST_HOST_THREAD
    if thread is None:
        return
    _DIGEST_HOST_STOP.set()
    import glob

    queue_dir, notify_path, _ = _digest_queue_paths(_DIGEST_HOST_BASE_DIR)
    try:
        _append_queue_line(notify_path, f"{time.time_ns()}\n", "digest_queue_notify")
        for path in glob.glob(os.path.join(queue_dir, "*.jsonl")):
            safe_thread = os.path.basename(path)[:-6]
            _append_queue_line(path, "\n", "digest_queue_" + safe_thread)
    except Exception:
        pass
    if thread is not threading.current_thread():
        thread.join(timeout=max(0.0, timeout))
    if not thread.is_alive():
        _DIGEST_HOST_THREAD = None

_FAILED_STATUSES = frozenset({
    "failed", "failure", "error", "errored", "timeout", "timed_out", "timed-out",
    "killed", "stalled", "cancelled", "canceled", "aborted", "crashed",
    "exit_nonzero", "nonzero",
})

_POSITIVE_VERDICTS = frozenset({
    "approve", "approved", "pass", "passed", "ok", "accept", "accepted",
    "clean", "allow", "allowed", "success", "succeeded", "green", "lgtm",
    "no_issues", "no issues", "ship", "ship_it", "merge", "ready",
})

_NEGATIVE_VERDICTS = frozenset({
    "reject", "rejected", "fail", "failed", "block", "blocked", "deny", "denied",
    "changes_requested", "needs_changes", "needs changes", "red", "conflict",
    "conflicts", "error", "unsafe", "not_ok", "not ok", "hold",
})

_WS_RE = re.compile(r"\s+")

SendNoteFn = Callable[..., Any]
LlmFn = Callable[[str], Any]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def one_line(s: Any, n: int = 200) -> str:
    """Collapse whitespace, strip, truncate."""
    s = "" if s is None else str(s)
    s = _WS_RE.sub(" ", s).strip()
    return s if len(s) <= n else s[: max(0, n - 1)] + "…"


def _truthy(v: Any) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in _TRUEY or (v.strip() != "" and v.strip().lower() not in _FALSEY)
    return bool(v)


def _norm(s: Any) -> str:
    return str(s or "").strip().lower().replace("-", "_").replace(" ", "_")


def _kind(event: Mapping[str, Any]) -> str:
    """Structured kind of an event (checks event_kind / kind / type / block.type)."""
    for key in ("event_kind", "kind"):
        v = event.get(key)
        if isinstance(v, str) and v.strip():
            return _norm(v)
    t = event.get("type")
    if isinstance(t, str) and t.strip():
        return _norm(t)
    block = event.get("block")
    if isinstance(block, Mapping):
        bt = block.get("type")
        if isinstance(bt, str) and bt.strip():
            return _norm(bt)
    return ""


def _block_type(event: Mapping[str, Any]) -> str:
    block = event.get("block")
    if isinstance(block, Mapping):
        return _norm(block.get("type"))
    bt = event.get("block_type")
    if isinstance(bt, str):
        return _norm(bt)
    return _norm(event.get("type"))


def _get(event: Mapping[str, Any], key: str, default: Any = None) -> Any:
    """Read a field from the event, its payload, its block, or its meta."""
    if key in event:
        return event[key]
    payload = event.get("payload")
    if isinstance(payload, Mapping) and key in payload:
        return payload[key]
    block = event.get("block")
    if isinstance(block, Mapping) and key in block:
        return block[key]
    meta = event.get("meta")
    if isinstance(meta, Mapping) and key in meta:
        return meta[key]
    return default


def _norm_verdict(v: Any) -> str:
    return _norm(v)


def _is_positive_verdict(v: Any) -> bool:
    return _norm_verdict(v) in _POSITIVE_VERDICTS


def _is_negative_verdict(v: Any) -> bool:
    return _norm_verdict(v) in _NEGATIVE_VERDICTS


def _norm_status(event: Mapping[str, Any]) -> str:
    return _norm(_get(event, "status") or _get(event, "result") or _get(event, "outcome") or "")


# ---------------------------------------------------------------------------
# Noise stripping
# ---------------------------------------------------------------------------

def _scrub_noise_blocks(obj: Any) -> Any:
    """Deep-copy ``obj`` removing any nested tool_call/thinking/tool_result blocks."""
    if isinstance(obj, Mapping):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            if _norm(k) in NOISE_BLOCK_TYPES:
                continue  # key literally named thinking / tool_call / tool_result
            if isinstance(v, Mapping) and _block_type(v) in NOISE_BLOCK_TYPES:
                continue  # nested noise block value
            if _norm(v) in NOISE_BLOCK_TYPES and _norm(k) in ("type", "block_type"):
                continue
            out[k] = _scrub_noise_blocks(v)
        return out
    if isinstance(obj, (list, tuple)):
        kept: List[Any] = []
        for item in obj:
            if isinstance(item, Mapping) and _block_type(item) in NOISE_BLOCK_TYPES:
                continue
            if isinstance(item, Mapping) and _norm(item.get("type")) in NOISE_BLOCK_TYPES:
                continue
            kept.append(_scrub_noise_blocks(item))
        return kept
    return obj


def _is_raw_transcript(event: Mapping[str, Any]) -> bool:
    """True if the event looks like a raw transcript row rather than structured data."""
    if _truthy(event.get("raw_transcript")) or event.get("transcript") is not None or _truthy(event.get("is_transcript")):
        return True
    if _norm(event.get("type")) in TRANSCRIPT_EVENT_TYPES and not event.get("block") and not event.get("event_kind"):
        return True
    role = _norm(event.get("role"))
    kind = _kind(event)
    if role in ("user", "assistant", "human", "ai"):
        # Raw transcript row: unless it carries a structured lifecycle kind,
        # it is transcript noise.
        return kind not in LIFECYCLE_EVENT_KINDS
    return False


def strip_noise(events: Iterable[Any]) -> List[Dict[str, Any]]:
    """Filter an event list down to structured events with noise removed.

    Drops: non-mapping entries, raw-transcript rows, transcript types, and any
    event whose own block type is ``tool_call`` / ``thinking`` / ``tool_result``;
    nested noise blocks are scrubbed from everything kept.
    """
    if not events:
        return []
    if isinstance(events, Mapping):
        events = [events]
    cleaned: List[Dict[str, Any]] = []
    for ev in events:
        if isinstance(ev, str):
            continue  # raw transcript text
        if not isinstance(ev, Mapping):
            continue
        if _block_type(ev) in NOISE_BLOCK_TYPES or _norm(ev.get("type")) in NOISE_BLOCK_TYPES:
            continue
        if _norm(ev.get("event_kind")) in NOISE_BLOCK_TYPES or _norm(ev.get("kind")) in NOISE_BLOCK_TYPES:
            continue
        if _is_raw_transcript(ev):
            continue
        cleaned.append(_scrub_noise_blocks(dict(ev)))
    return cleaned


# ---------------------------------------------------------------------------
# Field extraction
# ---------------------------------------------------------------------------

def _worker_id(event: Mapping[str, Any]) -> str:
    for key in ("worker_id", "id", "worker", "name"):
        v = _get(event, key)
        if v:
            return str(v)
    return "unknown"


def _role_of(event: Mapping[str, Any]) -> str:
    for key in ("role", "role_kind", "kind_role"):
        v = _get(event, key)
        if v:
            return str(v)
    return "worker"


def _tokens_of(event: Mapping[str, Any]) -> int:
    v = _get(event, "tokens")
    if v is None:
        v = _get(event, "total_tokens")
    if v is not None:
        try:
            return int(v)
        except (TypeError, ValueError):
            pass
    usage = _get(event, "usage")
    if isinstance(usage, Mapping):
        try:
            if usage.get("total_tokens") is not None:
                return int(usage.get("total_tokens") or 0)
            if usage.get("total") is not None:
                return int(usage.get("total") or 0)
            inp = usage.get("input", usage.get("input_tokens", 0)) or 0
            out = usage.get("output", usage.get("output_tokens", 0)) or 0
            cache_read = usage.get("cache_read", 0) or 0
            return int(inp) + int(out) + int(cache_read)
        except (TypeError, ValueError):
            return 0
    return 0


def _cost_of(event: Mapping[str, Any]) -> float:
    for key in ("cost_usd", "cost", "total_cost_usd"):
        v = _get(event, key)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    usage = _get(event, "usage")
    if isinstance(usage, Mapping):
        for key in ("cost_usd", "cost"):
            v = usage.get(key)
            if v is not None:
                try:
                    return float(v)
                except (TypeError, ValueError):
                    continue
    return 0.0


def _is_worker_event(event: Mapping[str, Any]) -> bool:
    return _kind(event) in ("worker_done", "worker_failed")


def _is_failure(event: Mapping[str, Any]) -> bool:
    kind = _kind(event)
    if kind == "worker_failed":
        return True
    if kind == "worker_done":
        if _norm_status(event) in _FAILED_STATUSES:
            return True
        if _is_negative_verdict(_get(event, "verdict")):
            return True
        ec = _get(event, "exit_code")
        if ec is not None and ec != "":
            try:
                if int(ec) != 0:
                    return True
            except (TypeError, ValueError):
                return True
        return False
    # non-worker kinds: explicit failure flags
    if _norm_status(event) in _FAILED_STATUSES:
        return True
    if _is_negative_verdict(_get(event, "verdict")) and kind in ("review_ended",):
        return False  # a reviewer reject is a verdict, not a worker failure
    return False


def _failure_reason(event: Mapping[str, Any]) -> str:
    for key in ("reason", "error", "failure", "message", "report", "one_line", "detail"):
        v = _get(event, key)
        if v:
            return one_line(v, 160)
    return ""


def _failure_detail(event: Mapping[str, Any]) -> str:
    """'w_c timeout (exit 1)'."""
    wid = _worker_id(event)
    reason = _failure_reason(event) or "failed"
    parts = [wid, reason]
    ec = _get(event, "exit_code")
    if ec is not None and ec != "":
        parts.append(f"(exit {ec})")
    return " ".join(str(p) for p in parts)


def _conflicts(events: List[Dict[str, Any]]) -> bool:
    """Conflicting verdicts/reports across the batch."""
    verdicts: List[str] = []
    for e in events:
        for key in ("verdict", "decision"):
            v = _norm_verdict(_get(e, key))
            if v:
                verdicts.append(v)
        if _truthy(_get(e, "conflict")) or _truthy(_get(e, "conflicting_reports")) or _truthy(_get(e, "conflicting_verdicts")):
            return True
        if _kind(e) == "conflict":
            return True
    has_pos = any(_is_positive_verdict(v) for v in verdicts)
    has_neg = any(_is_negative_verdict(v) for v in verdicts)
    return has_pos and has_neg


def _unexplained_failure(events: List[Dict[str, Any]]) -> bool:
    for e in events:
        if not _is_failure(e):
            continue
        if _kind(e) == "review_ended":
            continue
        if not _failure_reason(e):
            return True
    return False


def _explicit_user_query(events: List[Dict[str, Any]]) -> bool:
    for e in events:
        for key in ("user_query", "explicit_user_query", "explicit_query", "user_ask", "ask", "query"):
            if _truthy(_get(e, key)):
                return True
        if _kind(e) in ("user_query", "query"):
            return True
    return False


# ---------------------------------------------------------------------------
# Tier 0 — deterministic, zero tokens
# ---------------------------------------------------------------------------

class Tier0Digest(dict):
    """Dict with attribute access; str() yields the rollup summary."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __str__(self) -> str:  # type: ignore[override]
        return str(self.get("summary", ""))


def _verdict_mark(event: Mapping[str, Any]) -> str:
    return "✗" if _is_failure(event) else "✓"


def tier0_digest(events: Iterable[Any]) -> Tier0Digest:
    """Pure-Python deterministic rollup over structured lifecycle events. 0 tokens.

    Returns Tier0Digest:
      summary: "3 workers landed: w_a(builder)✓ w_b(reviewer)✓ w_c(research)✗ —
                failures: w_c timeout (exit 1)"
      needs_attention, tokens (+total_tokens), cost_usd (+total_cost_usd),
      failures, counts, workers, conflicts, pending_permissions, stalls, ...
    """
    evs = strip_noise(list(events) if events else [])

    workers = [e for e in evs if _is_worker_event(e)]
    reviews = [e for e in evs if _kind(e) == "review_ended"]
    permissions = [e for e in evs if _kind(e) == "permission_request" and not _truthy(_get(e, "resolved"))]
    stalls = [e for e in evs if _kind(e) == "stall"]
    mails = [e for e in evs if _kind(e) == "mail"]

    failures = [_failure_detail(e) for e in evs if _is_failure(e)]
    conflicts = _conflicts(evs)

    parts: List[str] = []
    for w in workers:
        parts.append(f"{_worker_id(w)}({_role_of(w)}){_verdict_mark(w)}")
    n = len(workers)
    rollup = f"{n} worker{'s' if n != 1 else ''} landed" + ((": " + " ".join(parts)) if parts else "")

    if n == 0 and not evs:
        rollup = "0 workers landed"

    if failures:
        rollup += " — failures: " + "; ".join(failures)
    if conflicts:
        rollup += " — conflicting verdicts"
    if permissions:
        rollup += f" — {len(permissions)} pending permission request(s)"
    if stalls:
        rollup += f" — {len(stalls)} stall(s)"
    if reviews:
        verdicts = [one_line(_get(r, "verdict"), 32) for r in reviews if _get(r, "verdict")]
        rollup += f" — {len(reviews)} review(s)" + ((" [" + ", ".join(verdicts) + "]") if verdicts else "")

    total_tokens = sum(_tokens_of(e) for e in evs)
    total_cost = round(sum(_cost_of(e) for e in evs), 6)

    _PENDING_WORDS = ("", "running", "pending", "started", "in_progress", "queued", "spawned")
    attention_workers = [w for w in workers if not _truthy(_get(w, "chain_pending"))]
    attention_failures = [e for e in evs if _is_failure(e) and not _truthy(_get(e, "chain_pending"))]
    all_workers_completed = bool(attention_workers) and all(
        ((_norm_status(w) or _kind(w)) not in _PENDING_WORDS) for w in attention_workers
    )
    needs_attention = bool(
        attention_failures or conflicts or permissions or stalls or all_workers_completed
    )

    return Tier0Digest({
        "summary": rollup,
        "rollup": rollup,
        "needs_attention": needs_attention,
        "tokens": total_tokens,
        "total_tokens": total_tokens,
        "cost_usd": total_cost,
        "total_cost_usd": total_cost,
        "events": len(evs),
        "n_events": len(evs),
        "workers": n,
        "n_workers": n,
        "failures": failures,
        "conflicts": conflicts,
        "pending_permissions": len(permissions),
        "stalls": len(stalls),
        "reviews": len(reviews),
        "mail": len(mails),
        "all_workers_completed": all_workers_completed,
    })


# ---------------------------------------------------------------------------
# Tier 1 — cheap LLM, event-driven only, <= 4096 bytes structured metadata
# ---------------------------------------------------------------------------

def needs_tier1(events: Iterable[Any]) -> bool:
    """Tier 1 fires ONLY on conflicting verdicts/reports, unexplained failure,
    or an explicit user query."""
    evs = strip_noise(list(events) if events else [])
    if not evs:
        return False
    if _conflicts(evs):
        return True
    if _unexplained_failure(evs):
        return True
    if _explicit_user_query(evs):
        return True
    return False


def _slim_event(event: Mapping[str, Any]) -> Dict[str, Any]:
    """Compact structured metadata for one event — never raw transcripts."""
    out: Dict[str, Any] = {"kind": _kind(event)}
    wid = _worker_id(event)
    if wid != "unknown":
        out["worker_id"] = wid
    role = _role_of(event)
    if role != "worker":
        out["role"] = role
    for key in ("status", "verdict", "exit_code", "conflict", "conflicting_reports",
                "user_query", "explicit_user_query", "query", "resolved", "stall_reason"):
        v = _get(event, key)
        if v is not None and v != "":
            out[key] = v
    reason = _failure_reason(event)
    if reason:
        out["reason"] = reason
    report = _get(event, "report") or _get(event, "one_line") or _get(event, "summary")
    if report:
        out["report"] = one_line(report, 200)
    tok = _tokens_of(event)
    if tok:
        out["tokens"] = tok
    cost = _cost_of(event)
    if cost:
        out["cost_usd"] = cost
    # verdicts inside nested lists (e.g. reviewer lists)
    return out


def _capped_metadata_json(events: List[Dict[str, Any]], tier0_summary: str) -> str:
    """Strictly <= MAX_TIER1_BYTES (4096) bytes of compact structured JSON."""
    meta = {
        "tier0_summary": tier0_summary,
        "events": [_slim_event(e) for e in events],
    }
    blob = json.dumps(meta, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    data = blob.encode("utf-8")
    if len(data) > MAX_TIER1_BYTES:
        # Trim whole events from the tail first, then hard-cap bytes.
        kept = list(meta["events"])
        while kept and len(json.dumps({"tier0_summary": meta["tier0_summary"], "events": kept},
                                      ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                                      default=str).encode("utf-8")) > MAX_TIER1_BYTES:
            kept.pop()
        blob = json.dumps({"tier0_summary": meta["tier0_summary"], "events": kept},
                          ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        data = blob.encode("utf-8")
        if len(data) > MAX_TIER1_BYTES:
            data = data[:MAX_TIER1_BYTES]
            while data:
                try:
                    blob = data.decode("utf-8")
                    break
                except UnicodeDecodeError:
                    data = data[:-1]
            else:
                blob = ""
            data = blob.encode("utf-8")
    return blob if isinstance(blob, str) else data.decode("utf-8", errors="ignore")


def _tier0_summary_text(tier0_summary: Any) -> str:
    if tier0_summary is None:
        return ""
    if isinstance(tier0_summary, Mapping):
        return str(tier0_summary.get("summary") or tier0_summary.get("rollup") or "")
    return str(tier0_summary)


def tier1_digest(
    events: Iterable[Any],
    tier0_summary: Any,
    llm_fn: Optional[LlmFn] = None,
) -> str:
    """Event-driven Tier-1 digest. Fires ONLY when needs_tier1(events) is True.

    Input to llm_fn is strictly <= 4096 bytes of structured metadata — never
    raw transcripts. Without llm_fn (or on any error) falls back to the
    Tier-0 summary. Returns tier0_summary unchanged when Tier 1 doesn't fire.
    """
    evs = strip_noise(list(events) if events else [])
    base = _tier0_summary_text(tier0_summary)
    if not needs_tier1(evs):
        return base
    if llm_fn is None or not callable(llm_fn):
        return base
    capped = _capped_metadata_json(evs, base)
    if len(capped.encode("utf-8")) > MAX_TIER1_BYTES:  # defensive; should never happen
        capped = capped.encode("utf-8")[:MAX_TIER1_BYTES].decode("utf-8", errors="ignore")
    try:
        result = llm_fn(capped)
    except Exception:
        return base
    if result is None:
        return base
    text = str(result).strip()
    return text or base


# ---------------------------------------------------------------------------
# Enable check
# ---------------------------------------------------------------------------

def _subway_dirs() -> List[str]:
    """Candidate config roots: env SUBWAY_DIR, server.SUBWAY_DIR, ~/.subway."""
    out: List[str] = []
    env = os.environ.get("SUBWAY_DIR")
    if env:
        out.append(env)
    s = _server_mod()
    d = getattr(s, "SUBWAY_DIR", None) if s is not None else None
    if d:
        out.append(str(d))
    home = os.path.join(os.path.expanduser("~"), ".subway")
    out.append(home)
    seen: List[str] = []
    for d in out:
        if d not in seen:
            seen.append(d)
    return seen


def _subway_dir() -> str:
    return _subway_dirs()[0]


def _load_config() -> Dict[str, Any]:
    """config.json ({} on missing/corrupt); searches candidate roots."""
    for d in _subway_dirs():
        path = os.path.join(d, "config.json")
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, Mapping):
                return dict(data)
            return {}
        except Exception:
            continue  # corrupt in one root; try next
    s = _server_mod()
    loader = getattr(s, "_load_json", None) if s is not None else None
    if callable(loader):
        try:
            data = loader("config.json")
            if isinstance(data, Mapping):
                return dict(data)
        except Exception:
            pass
    return {}


def _env_flag(val: Optional[str]) -> Optional[bool]:
    if val is None:
        return None
    v = val.strip().lower()
    if v in ("0", "false"):
        return False
    if v in ("1", "true"):
        return True
    return None


def is_enabled() -> bool:
    """SUBWAY_THREAD_DIGEST env (default enabled unless "0"/"false") AND
    config.json thread_digest_sidecar (a false there disables)."""
    env = _env_flag(os.environ.get(ENV_ENABLE))
    if env is False:
        return False
    cfg = _load_config()
    flag = cfg.get(CONFIG_KEY)
    cfg_enabled = True
    if flag is not None:
        if isinstance(flag, bool):
            cfg_enabled = flag
        else:
            f = _norm(flag)
            if f in _FALSEY:
                cfg_enabled = False
            elif f in _TRUEY:
                cfg_enabled = True
    return cfg_enabled


def _server_mod() -> Any:
    try:
        import server as _s  # noqa: PLC0415
        return _s
    except Exception:
        return None


def _manifest_base_dir() -> Optional[str]:
    s = _server_mod()
    d = getattr(s, "SUBWAY_DIR", None) if s is not None else None
    if d:
        return str(d)
    env = os.environ.get("SUBWAY_DIR")
    return env or None


def _resolve_send_note() -> Optional[SendNoteFn]:
    s = _server_mod()
    fn = getattr(s, "t_send_note", None) if s is not None else None
    if callable(fn):
        return fn
    try:
        from cli_tools.notes import t_send_note as fn2  # noqa: PLC0415
        if callable(fn2):
            return fn2
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Debounce parsing
# ---------------------------------------------------------------------------

def _parse_debounce(val: Any) -> Optional[float]:
    """None -> disabled. Numeric strings/floats -> seconds. invalid -> default."""
    if val is None or val is False:
        return None
    if isinstance(val, (int, float)):
        if val <= 0:
            return None
        return float(val)
    s = str(val).strip().lower()
    if s in _FALSEY:
        return None
    try:
        f = float(s)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return DEFAULT_DEBOUNCE_SEC


def _default_debounce_sec() -> Optional[float]:
    raw = os.environ.get(ENV_DEBOUNCE)
    if raw is None or raw.strip() == "":
        try:
            cfg_val = _load_config().get("thread_digest_debounce_sec")
        except Exception:
            cfg_val = None
        if cfg_val is None or isinstance(cfg_val, bool):
            return DEFAULT_DEBOUNCE_SEC
        return _parse_debounce(cfg_val)
    return _parse_debounce(raw)


def tier1_model() -> str:
    """Tier 1 model from env SUBWAY_DIGEST_TIER1_MODEL, else config.json thread_digest_tier1_model."""
    env = (os.environ.get("SUBWAY_DIGEST_TIER1_MODEL") or "").strip()
    if env:
        return env
    try:
        v = _load_config().get("thread_digest_tier1_model")
    except Exception:
        return ""
    return v.strip() if isinstance(v, str) else ""


# ---------------------------------------------------------------------------
# Thread binder
# ---------------------------------------------------------------------------

def entry_thread_id_from(meta: Mapping[str, Any]) -> str:
    """Derive entry thread id: caller_chat_id / parent_chat_id / conversation /
    thread_root (then from_chat / id / thread), in that priority order."""
    if not isinstance(meta, Mapping):
        return str(meta or "")
    for key in ("caller_chat_id", "parent_chat_id", "conversation", "thread_root", "from_chat", "thread"):
        v = meta.get(key)
        if v:
            return str(v)
    payload = meta.get("payload")
    if isinstance(payload, Mapping):
        return entry_thread_id_from(payload)
    return ""


# ---------------------------------------------------------------------------
# The sidecar
# ---------------------------------------------------------------------------

class ThreadDigestSidecar:
    """Thread-safe standby orchestrator. Per-entry-thread event bin + debounce."""

    def __init__(
        self,
        debounce_sec: Any = None,
        send_note: Optional[SendNoteFn] = None,
        llm_fn: Optional[LlmFn] = None,
        base_dir: Optional[str] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._debounce_sec: Optional[float] = _default_debounce_sec() if debounce_sec is None else _parse_debounce(debounce_sec)
        self._send_note = send_note
        self._llm_fn = llm_fn
        self._base_dir = base_dir
        # entry_thread_id -> {"events": [...], "timer": Timer|None, "send_note": fn, "base_dir": str|None}
        self._threads: Dict[str, Dict[str, Any]] = {}
        self._last_digest: Dict[str, Dict[str, Any]] = {}

    # -- configuration -----------------------------------------------------
    @property
    def debounce_sec(self) -> Optional[float]:
        return self._debounce_sec

    def set_debounce_sec(self, sec: Any) -> None:
        with self._lock:
            self._debounce_sec = _parse_debounce(sec) if sec is not None else None

    def set_send_note(self, fn: Optional[SendNoteFn]) -> None:
        with self._lock:
            self._send_note = fn

    def set_llm_fn(self, fn: Optional[LlmFn]) -> None:
        with self._lock:
            self._llm_fn = fn

    def is_enabled(self) -> bool:
        return is_enabled()

    # -- event tap ---------------------------------------------------------
    def record_event(
        self,
        entry_thread_id: str,
        event_kind: str,
        payload: Any,
        *,
        defer_worker_done: bool = False,
    ) -> bool:
        """Record one structured lifecycle event. Returns True if recorded.

        Only LIFECYCLE_EVENT_KINDS are accepted; raw transcripts and
        tool_call/thinking/tool_result noise are filtered out. Never raises.
        Schedules per-thread quiet-period flush when debounce is enabled.
        """
        try:
            if not self.is_enabled():
                return False
            kind = _norm(event_kind)
            if kind not in LIFECYCLE_EVENT_KINDS:
                return False
            entry = str(entry_thread_id or "").strip()
            if not entry:
                return False
            if isinstance(payload, str):
                return False  # raw transcript
            if payload is None:
                payload = {}
            if not isinstance(payload, Mapping):
                return False
            clean_payload = _scrub_noise_blocks(dict(payload))
            event = {
                "event_kind": kind,
                "payload": clean_payload,
                "entry_thread_id": entry,
                "ts": time.time(),
            }
            if _queue_event_for_live_hud(entry, event):
                return True
            send_fn = self._send_note or _resolve_send_note()
            base_dir = self._base_dir or _manifest_base_dir()
            with self._lock:
                bin_ = self._threads.setdefault(
                    entry, {"events": [], "timer": None, "send_note": None, "base_dir": None, "wake_chat": True})
                bin_["events"].append(event)
                bin_["send_note"] = send_fn
                bin_["base_dir"] = base_dir
                bin_["wake_chat"] = self._send_note is None or self._send_note is send_fn
                urgent = is_urgent_event(kind, clean_payload)
                if (defer_worker_done and kind == "worker_done"
                        and not clean_payload.get("urgent") and not clean_payload.get("conflict")):
                    urgent = False
                chain_pending = bool(clean_payload.get("chain_pending"))
                if not urgent and not chain_pending:
                    self._schedule_locked(entry)
            if urgent and not chain_pending:
                self.flush(entry, force_note=True)
            return True
        except Exception:
            return False

    def _schedule_locked(self, entry_thread_id: str) -> None:
        sec = self._debounce_sec
        if not sec or sec <= 0:
            return  # debounce disabled -> no auto flush; manual flush() still works
        bin_ = self._threads.get(entry_thread_id)
        if bin_ is None:
            return
        timer = bin_.get("timer")
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        t = threading.Timer(sec, self._fire, args=(entry_thread_id,))
        t.daemon = True
        bin_["timer"] = t
        t.start()

    def _fire(self, entry_thread_id: str) -> None:
        try:
            self.flush(entry_thread_id)
        except Exception:
            pass

    # -- flush -------------------------------------------------------------
    def flush(self, entry_thread_id: str, force_note: bool = False) -> Dict[str, Any]:
        """Flush a thread's pending events NOW: Tier-0 (+Tier-1 if warranted),
        dual output. Returns digest. Never raises."""
        entry = str(entry_thread_id or "").strip()
        empty: Dict[str, Any] = {"summary": "", "needs_attention": False, "events": 0, "tier1": None}
        try:
            with self._lock:
                bin_ = self._threads.get(entry)
                if not bin_ or not bin_.get("events"):
                    return empty
                events = list(bin_["events"])
                bin_["events"] = []
                timer = bin_.get("timer")
                bin_["timer"] = None
                if timer is not None:
                    try:
                        timer.cancel()
                    except Exception:
                        pass
                send_fn = bin_.get("send_note")
                base_dir = bin_.get("base_dir")
                wake_enabled = bool(bin_.get("wake_chat", True))
            return self._digest_and_emit(
                entry, events, send_fn=send_fn, base_dir=base_dir, force_note=force_note, wake_enabled=wake_enabled)
        except Exception:
            return empty

    # aliases
    def flush_thread(self, entry_thread_id: str) -> Dict[str, Any]:
        return self.flush(entry_thread_id)

    def _digest_and_emit(
        self,
        entry_thread_id: str,
        events: List[Dict[str, Any]],
        *,
        send_fn: Optional[SendNoteFn] = None,
        base_dir: Optional[str] = None,
        force_note: bool = False,
        wake_enabled: bool = True,
    ) -> Dict[str, Any]:
        if not self.is_enabled():
            return {"summary": "", "needs_attention": False, "events": 0, "tier1": None}
        tier0 = tier0_digest(events)
        worker_statuses = sorted({
            _norm_status(event) or _kind(event)
            for event in events
            if _is_worker_event(event)
        })
        needs_attention = bool(tier0["needs_attention"])
        if not needs_attention and (tier0["stalls"] or len(worker_statuses) > 1):
            from worker_supervision.decisions import decide

            decision = decide(
                "Should this mixed or stalled worker batch require attention?",
                {
                    "ambiguous": True,
                    "summary": tier0["summary"],
                    "stalls": tier0["stalls"],
                    "worker_statuses": worker_statuses,
                },
                ["yes", "no"],
                default="no",
            )
            needs_attention = decision.get("choice") == "yes"
        tier0["needs_attention"] = needs_attention

        stall_events = [event for event in events if _kind(event) == "stall"]
        stall_action: Optional[str] = None
        if stall_events:
            from worker_supervision.decisions import decide

            stall_reasons = [
                one_line(_get(event, "stall_reason") or _failure_reason(event), 120)
                for event in stall_events[:4]
            ]
            decision = decide(
                "What action should be suggested for these stalled workers?",
                {"ambiguous": True, "stalls": len(stall_events), "reasons": stall_reasons},
                ["wait", "nudge", "rebrief", "stop"],
                default="wait",
            )
            choice = decision.get("choice")
            stall_action = choice if choice in {"wait", "nudge", "rebrief", "stop"} else "wait"

        tier1: Optional[str] = None
        try:
            if needs_tier1(events):
                t1 = tier1_digest(events, tier0["summary"], llm_fn=self._llm_fn)
                if t1 and t1 != tier0["summary"]:
                    tier1 = t1
        except Exception:
            tier1 = None

        digest: Dict[str, Any] = {
            "type": "thread_digest",
            "entry_thread_id": entry_thread_id,
            "summary": (
                f"{tier0['summary']} — stall action suggestion: {stall_action}"
                if stall_action else tier0["summary"]
            ),
            "needs_attention": needs_attention,
            "tokens": tier0["tokens"],
            "total_tokens": tier0["tokens"],
            "cost_usd": tier0["cost_usd"],
            "total_cost_usd": tier0["cost_usd"],
            "events": tier0["events"],
            "n_events": tier0["n_events"],
            "workers": tier0["n_workers"],
            "n_workers": tier0["n_workers"],
            "failures": list(tier0["failures"]),
            "conflicts": tier0["conflicts"],
            "pending_permissions": tier0["pending_permissions"],
            "stalls": tier0["stalls"],
            "stall_action": stall_action,
            # Chats that launched these workers: the wake goes to them, not to whichever chat a later
            # provider switch made the thread's principal.
            "launchers": sorted({str((e.get("payload") or {}).get("launched_by") or "")
                                 for e in events if (e.get("payload") or {}).get("launched_by")}),
            "tier0": dict(tier0),
            "tier1": tier1,
        }

        # Output 1: role="subway" manifest orchestration event (best-effort).
        self._emit_manifest(entry_thread_id, digest, base_dir=base_dir)

        # Output 2: single batched wake note, only when attention is needed.
        with self._lock:
            self._last_digest[entry_thread_id] = digest
        if needs_attention or force_note:
            text = tier1 or tier0["summary"]
            if stall_action:
                text += f" — stall action suggestion: {stall_action}"
            self._send_batched_note(
                entry_thread_id, text, digest, send_fn=send_fn or self._send_note, wake_enabled=wake_enabled)

        return digest

    def _emit_manifest(self, entry_thread_id: str, digest: Dict[str, Any], *, base_dir: Optional[str]) -> None:
        """Emit role="subway" block {"type":"thread_digest",...} via manifest/actions.py. Never raises."""
        try:
            from manifest import actions as manifest_actions  # noqa: PLC0415
            block = {k: v for k, v in digest.items() if k not in ("tier0",)}
            ev = manifest_actions.ManifestEvent(
                id=manifest_actions.generate_event_id("ev"),
                thread=entry_thread_id,
                provider="subway",
                model="",
                origin="subway",
                role="subway",
                ts=time.time(),
                block=block,
            )
            ev = manifest_actions.append_event(
                entry_thread_id, ev, base_dir=base_dir or self._base_dir or _manifest_base_dir())
            manifest_actions.update_state(
                entry_thread_id, ev, base_dir=base_dir or self._base_dir or _manifest_base_dir())
        except Exception:
            pass

    def _send_batched_note(
        self,
        entry_thread_id: str,
        text: str,
        digest: Dict[str, Any],
        *,
        send_fn: Optional[SendNoteFn],
        wake_enabled: Optional[bool] = None,
    ) -> None:
        """Single batched send_note to the entry thread. Never raises."""
        try:
            resolved_fn = _resolve_send_note()
            fn = send_fn or self._send_note or resolved_fn
            if wake_enabled is None:
                wake_enabled = fn is None or fn is resolved_fn
            body = "[thread digest] " + str(text or digest.get("summary") or "")
            if callable(fn):
                try:
                    launchers = [t for t in (digest.get("launchers") or []) if t and t != "hud"]
                    kwargs: Dict[str, Any] = {"to": launchers[0] if len(launchers) == 1 else entry_thread_id, "text": body}
                    try:
                        import inspect  # noqa: PLC0415
                        params = inspect.signature(fn).parameters
                    except (TypeError, ValueError):
                        kwargs["from_chat"] = "subway"
                        fn(**kwargs)
                    else:
                        has_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                        if has_kwargs or "from_chat" in params:
                            kwargs["from_chat"] = "subway"
                        if not has_kwargs and "to" not in params and "text" not in params:
                            fn(entry_thread_id, body)
                        else:
                            if not has_kwargs and "to" in params and "text" not in params:
                                kwargs.pop("text", None)
                            fn(**kwargs)
                except Exception as exc:
                    _log_digest_error("send_note", exc)
            # Injected senders remain isolated; a missing host sender must not prevent
            # the durable wake from reaching the launching chat.
            if wake_enabled:
                from wake_driver import WakeEvent, wake_chat  # noqa: PLC0415
                import server as _s; from threads import state as _ts  # noqa: PLC0415, E702
                targets = [t for t in (digest.get("launchers") or []) if t and t != "hud"]
                if not targets:
                    targets = [str((_ts.get(_s.SUBWAY_DIR, entry_thread_id) or {}).get("principal_id") or entry_thread_id)]
                # Wake under the worker rule the user set (Settings → wake rules): a "thread_digest"
                # kind resolves to the "minor" rule, which never wakes.
                failures = list(digest.get("failures") or [])
                kind, status = ("worker_failed", "failed") if failures else ("worker_done", "completed")
                for target_chat in targets:
                    wake_chat(target_chat, WakeEvent(kind=kind, worker_id="subway", chat_id=target_chat, text=body[:500],
                                                     data={"digest": True, "status": status, "n_workers": digest.get("n_workers", 0), "failures": failures}))
        except Exception as exc:
            _log_digest_error("wake", exc)

    # -- housekeeping ------------------------------------------------------
    def threads_with_pending(self) -> List[str]:
        with self._lock:
            return [k for k, b in self._threads.items() if b.get("events")]

    def last_digest(self, entry_thread_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._last_digest.get(str(entry_thread_id or ""))

    def known_threads(self) -> List[str]:
        with self._lock:
            return sorted(set(self._threads) | set(self._last_digest))

    def pending_events(self, entry_thread_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            bin_ = self._threads.get(str(entry_thread_id or ""))
            return list(bin_["events"]) if bin_ else []

    def pending_count(self, entry_thread_id: str) -> int:
        with self._lock:
            bin_ = self._threads.get(str(entry_thread_id or ""))
            return len(bin_["events"]) if bin_ else 0

    def reset(self, entry_thread_id: Optional[str] = None) -> None:
        with self._lock:
            if entry_thread_id is None:
                targets = list(self._threads.items())
                self._threads.clear()
            else:
                targets = [(entry_thread_id, self._threads.pop(entry_thread_id, {}))]
            for _, bin_ in targets:
                timer = (bin_ or {}).get("timer")
                if timer is not None:
                    try:
                        timer.cancel()
                    except Exception:
                        pass


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_SINGLETON_LOCK = threading.Lock()
_SIDECAR: Optional[ThreadDigestSidecar] = None


def get_sidecar() -> ThreadDigestSidecar:
    """Thread-safe module singleton."""
    global _SIDECAR
    if _SIDECAR is None:
        with _SINGLETON_LOCK:
            if _SIDECAR is None:
                _SIDECAR = ThreadDigestSidecar()
    return _SIDECAR


def reset_sidecar() -> None:
    global _SIDECAR
    with _SINGLETON_LOCK:
        if _SIDECAR is not None:
            _SIDECAR.reset()
        _SIDECAR = None


def flush_pending() -> int:
    """Flush every thread with pending events now (process exit). Returns threads flushed. Never raises."""
    n = 0
    try:
        sc = _SIDECAR
        if sc is None:
            return 0
        for tid in sc.threads_with_pending():
            try:
                sc.flush(tid)
                n += 1
            except Exception:
                pass
    except Exception:
        pass
    return n


def t_thread_digest(thread: str = "", flush: bool = False, question: str = "") -> str:
    """On-demand digest: flush and/or report pending events + last digest."""
    try:
        sc = get_sidecar()
        thread = str(thread or "").strip()
        targets = [thread] if thread else sc.known_threads()
        if not targets:
            return "No active threads with digest activity."
        lines: List[str] = []
        for t in targets:
            if flush:
                d = sc.flush(t, force_note=False)
                if d.get("events"):
                    lines.append(f"[{t}] flushed {d['events']} event(s): {d.get('summary')}")
                    continue
            pend = sc.pending_events(t)
            last = sc.last_digest(t)
            part = f"[{t}] pending={len(pend)}"
            if pend:
                part += " (" + tier0_digest(pend)["summary"] + ")"
            if last:
                part += f"; last digest: {last.get('summary')}"
            if question:
                evs = pend or []
                t0 = tier0_digest(evs) if evs else (last or {}).get("tier0") or {}
                ans = ""
                if evs and tier1_model():
                    try:
                        ans = tier1_digest(evs, t0.get("summary", ""), llm_fn=sc._llm_fn) or ""
                    except Exception:
                        ans = ""
                if not ans:
                    ans = (f"failures={t0.get('failures') or []}; conflicts={t0.get('conflicts')}; "
                           f"pending_permissions={t0.get('pending_permissions')}; stalls={t0.get('stalls')}"
                           if t0 else "no data")
                part += f"\n  Q: {question}\n  A: {ans}"
            lines.append(part)
        return "\n".join(lines)
    except Exception as e:  # never raise from a tool
        return f"thread_digest error: {e}"
