"""Loopback UDP relay: stream live text deltas from provider processes to HUD in memory."""
from __future__ import annotations

import json
import os
import secrets
import socket
import threading
import time
from typing import Any, Dict, Mapping, Optional

try:
    import subway_globals as _s
except Exception:  # pragma: no cover
    try:
        import server as _s  # type: ignore
    except Exception:
        _s = None  # type: ignore

_SUBWAY_DIR_FALLBACK = os.path.join(os.path.expanduser("~"), ".subway")

_lock = threading.Lock()
_started = False
_sock: Optional[socket.socket] = None
_secret: str = ""
_runs: Dict[str, dict] = {}
_cond = threading.Condition(_lock)

_CHUNK = 8 * 1024
_MAX_LINE = 64 * 1024
_CAP = 256 * 1024
_OOO_MAX = 64
_IDLE_EVICT = 30 * 60

# Per-thread seq cursor: every Manifest entry after this has been published.
_THREAD_CURSOR: Dict[str, int] = {}


def _subway_dir() -> str:
    d = getattr(_s, "SUBWAY_DIR", None) if _s else None
    return d or _SUBWAY_DIR_FALLBACK


def _port_path() -> str:
    return os.path.join(_subway_dir(), "live_relay.port")


def _key_path() -> str:
    return os.path.join(_subway_dir(), "live_relay.key")


def _write_atomic(path: str, data: str, mode: int = 0o600) -> None:
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
    except Exception:
        try:
            os.close(fd)
        except Exception:
            pass
        raise


def _evict_locked(now: float) -> None:
    dead = [k for k, v in _runs.items() if now - v.get("updated_at", now) > _IDLE_EVICT]
    for k in dead:
        _runs.pop(k, None)


def _get_run_locked(key: str, now: float) -> dict:
    r = _runs.get(key)
    if r is None:
        r = {
            "text": "",
            "running": True,
            "version": 0,
            "updated_at": now,
            "next_seq": 0,
            "ooo": {},
        }
        _runs[key] = r
    return r


def _apply_locked(r: dict, seq: int, delta: str, done: bool, now: float) -> bool:
    if seq < r["next_seq"]:
        return False
    if seq > r["next_seq"]:
        ooo = r["ooo"]
        if seq not in ooo and len(ooo) < _OOO_MAX:
            ooo[seq] = (delta, done)
        elif seq in ooo:
            ooo[seq] = (delta, done)
        return False
    changed = False
    while True:
        if delta:
            r["text"] = (r["text"] + delta)[-_CAP:]
            changed = True
        if done and r.get("running", True):
            r["running"] = False
            changed = True
        r["next_seq"] = seq + 1
        nxt = r["ooo"].pop(r["next_seq"], None)
        if nxt is None:
            break
        seq, (delta, done) = r["next_seq"], nxt
    r["updated_at"] = now
    if changed:
        r["version"] = r.get("version", 0) + 1
    return changed


def _thread_key_for(key: str, msg: Mapping[str, Any]) -> str:
    """Resolve the thread a relay frame belongs to (same rules as the text path)."""
    parts = key.split("-", 1)
    sid = parts[1] if len(parts) == 2 and parts[1] else key
    if isinstance(msg.get("t"), str) and msg.get("t"):
        return str(msg["t"])
    if isinstance(msg.get("thread"), str) and msg.get("thread"):
        return str(msg["thread"])
    thread_key = sid
    try:
        from transplant import engine as _eng
        root, _rec = _eng.conversation_for(sid)
        if root:
            thread_key = root
    except Exception:
        pass
    return str(thread_key)


def _publish_replace(key: str, msg: Mapping[str, Any], final_id: str, delta_id: str) -> None:
    """Tell the HUD that a committed final supersedes a streamed partial."""
    thread_key = _thread_key_for(key, msg)
    from manifest.sse import get_default_broker
    get_default_broker().publish(
        thread_key,
        {
            "event": "replace-partial",
            "id": final_id,
            "replace_id": delta_id,
            "thread": thread_key,
            "partial": True,
        },
    )


_PATCH_COALESCE_S = 0.05
_PATCH_LAST_AT: Dict[Tuple[str, str], float] = {}
_PATCH_PENDING: Dict[Tuple[str, str], Dict[str, Any]] = {}
_PATCH_TIMERS: Dict[Tuple[str, str], threading.Timer] = {}


def _flush_coalesced_patch(pk: Tuple[str, str]) -> None:
    with _lock:
        payload = _PATCH_PENDING.pop(pk, None)
        _PATCH_TIMERS.pop(pk, None)
        if payload is not None:
            _PATCH_LAST_AT[pk] = time.monotonic()
    if payload is None:
        return
    try:
        from manifest.sse import get_default_broker
        get_default_broker().publish(pk[0], payload)
    except Exception:
        pass


def _publish_coalesced_patch(thread_key: str, key: str, delta: str, full_text: str) -> None:
    """Coalesce rapid per-token patch-by-id frames to <= 20 Hz per (thread, id)."""
    pk = (thread_key, key)
    now = time.monotonic()
    emit_now = None
    with _lock:
        prev = _PATCH_PENDING.get(pk)
        acc_delta = (prev.get("delta", "") + delta) if prev else delta
        payload = {
            "event": "patch-by-id",
            "id": key,
            "thread": thread_key,
            "delta": acc_delta,
            "text": full_text,
        }
        last = _PATCH_LAST_AT.get(pk, 0.0)
        if now - last >= _PATCH_COALESCE_S and pk not in _PATCH_TIMERS:
            _PATCH_PENDING.pop(pk, None)
            _PATCH_LAST_AT[pk] = now
            emit_now = payload
        else:
            _PATCH_PENDING[pk] = payload
            if pk not in _PATCH_TIMERS:
                delay = max(0.005, _PATCH_COALESCE_S - (now - last))
                t = threading.Timer(delay, _flush_coalesced_patch, args=(pk,))
                t.daemon = True
                _PATCH_TIMERS[pk] = t
                t.start()
    if emit_now is not None:
        try:
            from manifest.sse import get_default_broker
            get_default_broker().publish(thread_key, emit_now)
        except Exception:
            pass


_COLD_START_TAIL_CAP = 32


def reset_thread_cursor(thread: str, head_seq: int | None = None) -> None:
    """Reset or seed the in-memory relay cursor (e.g. after resequences_thread)."""
    if not thread:
        return
    with _lock:
        if head_seq is None:
            _THREAD_CURSOR.pop(thread, None)
        else:
            _THREAD_CURSOR[thread] = max(0, int(head_seq))


def _handle_notice(thread: str) -> None:
    """Publish every Manifest entry after the last seq published for thread.

    A lost notice is covered by the next one: the per-thread cursor only
    advances when entries are actually published.  On cold start (thread not
    yet in _THREAD_CURSOR after a HUD restart), cap replay to the most recent
    tail window so huge threads do not flood seq 1..N into SSE queues.
    """
    if not thread:
        return
    try:
        from manifest.sse import _extract_seq, get_default_broker, resume_from
    except Exception:
        return
    with _lock:
        cold_start = thread not in _THREAD_CURSOR
        cursor = int(_THREAD_CURSOR.get(thread, 0))
    try:
        if cold_start and cursor == 0:
            from manifest import index as manifest_index
            events = list(manifest_index.page_events(thread, limit=_COLD_START_TAIL_CAP))
        else:
            events = resume_from(thread, cursor)
    except Exception:
        try:
            events = resume_from(thread, cursor)
        except Exception:
            return
    try:
        broker = get_default_broker()
    except Exception:
        return
    for ev in events:
        seq = _extract_seq(ev)
        if seq is None or seq <= cursor:
            continue
        try:
            broker.publish(thread, ev)
        except Exception:
            # Do not advance cursor; next notice will replay.
            continue
        with _lock:
            cur = int(_THREAD_CURSOR.get(thread, 0))
            if seq > cur:
                _THREAD_CURSOR[thread] = seq
        cursor = seq


def _recv_loop() -> None:
    global _sock
    while True:
        try:
            data, _addr = _sock.recvfrom(65535)
        except Exception:
            with _lock:
                if not _started:
                    return
            time.sleep(0.05)
            continue
        try:
            msg = json.loads(data.decode("utf-8", "replace"))
        except Exception:
            continue
        if not isinstance(msg, dict):
            continue
        if msg.get("m") != _secret:
            continue
        key = msg.get("k")
        if not isinstance(key, str) or not key:
            continue

        # Replace: a committed final supersedes a streamed partial.  Handled
        # before the partial branch so the client drops the stale delta id.
        replacement = msg.get("r")
        delta_id = msg.get("i")
        if isinstance(replacement, str) and replacement and isinstance(delta_id, str) and delta_id:
            try:
                _publish_replace(key, msg, replacement, delta_id)
            except Exception:
                pass
            continue

        # Per-event partial: text / thinking / tool_input keyed by event id.
        ev_id = msg.get("i")
        if isinstance(ev_id, str) and ev_id:
            try:
                parts = key.split("-", 1)
                sid = parts[1] if len(parts) == 2 and parts[1] else key
                if isinstance(msg.get("t"), str) and msg.get("t"):
                    thread_key = msg["t"]
                elif isinstance(msg.get("thread"), str) and msg.get("thread"):
                    thread_key = msg["thread"]
                else:
                    thread_key = sid
                    try:
                        from transplant import engine as _eng
                        root, _rec = _eng.conversation_for(sid)
                        if root:
                            thread_key = root
                    except Exception:
                        pass
                delta = msg.get("d") or ""
                if not isinstance(delta, str):
                    delta = ""
                kind = msg.get("x")
                if not isinstance(kind, str) or not kind:
                    kind = "text"
                from manifest.sse import get_default_broker
                get_default_broker().publish(
                    thread_key,
                    {
                        "event": "patch-by-id",
                        "id": ev_id,
                        "thread": thread_key,
                        "delta": delta,
                        "kind": kind,
                        "partial": True,
                    },
                )
            except Exception:
                pass
            continue

        # Notice: a finished entry was appended; replay after cursor.
        notice_thread = msg.get("c")
        if isinstance(notice_thread, str) and notice_thread:
            try:
                _handle_notice(notice_thread)
            except Exception:
                pass
            continue

        try:
            seq = int(msg.get("s", 0))
        except Exception:
            continue
        delta = msg.get("d") or ""
        if not isinstance(delta, str):
            delta = ""
        done = bool(msg.get("e"))
        now = time.time()
        with _cond:
            _evict_locked(now)
            r = _get_run_locked(key, now)
            changed = _apply_locked(r, seq, delta, done, now)
            r["updated_at"] = now
            if changed:
                _cond.notify_all()
        if changed:
            try:
                parts = key.split("-", 1)
                prov = parts[0] if len(parts) == 2 and parts[0] else "subway"
                sid = parts[1] if len(parts) == 2 and parts[1] else key
                if isinstance(msg.get("thread"), str) and msg.get("thread"):
                    thread_key = msg["thread"]
                else:
                    thread_key = sid
                    try:
                        from transplant import engine as _eng
                        root, _rec = _eng.conversation_for(sid)
                        if root:
                            thread_key = root
                    except Exception:
                        pass

                from manifest.bus import get_default_bus
                from manifest.sse import get_default_broker

                bus = get_default_bus()
                broker = get_default_broker()
                if delta:
                    bus.publish_partial(
                        thread_key,
                        key,
                        {"delta": delta, "text": r["text"], "role": "assistant"},
                    )
                    _publish_coalesced_patch(thread_key, key, delta, r["text"])
                if done:
                    _flush_coalesced_patch((thread_key, key))
                    bus.publish_final(
                        thread_key,
                        {"id": key, "text": r["text"], "role": "assistant"},
                    )
                    final_text = r.get("text", "").strip()
                    # A provider with a manifest reader stores its own reply (pushed when the run
                    # ends); saving the streamed text too would show the reply twice.
                    if final_text and not _has_reader(prov):
                        try:
                            from manifest.envelope import make_envelope
                            from manifest.store import append_event
                            ev = make_envelope(
                                thread=thread_key,
                                role="assistant",
                                provider=prov,
                                block={"type": "text", "text": final_text},
                            )
                            append_event(thread_key, ev)
                        except Exception:
                            pass
            except Exception:
                pass


def _has_reader(provider: str) -> bool:
    try:
        from manifest.readers import SOURCES
        return str(provider or "") in SOURCES
    except Exception:
        return False


def start_receiver() -> None:
    """Bind loopback UDP receiver and publish port/secret files. Idempotent."""
    global _started, _sock, _secret
    with _lock:
        if _started:
            return
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        secret = secrets.token_hex(16)
        _write_atomic(_port_path(), str(port), 0o600)
        _write_atomic(_key_path(), secret, 0o600)
        _sock = s
        _secret = secret
        _started = True
    t = threading.Thread(target=_recv_loop, name="live-relay-recv", daemon=True)
    t.start()


def has(key: str) -> bool:
    with _lock:
        return key in _runs


def text(key: str) -> str:
    with _lock:
        r = _runs.get(key)
        return r.get("text", "") if r else ""


def running(key: str) -> Optional[bool]:
    with _lock:
        r = _runs.get(key)
        if r is None:
            return None
        return bool(r.get("running", False))


def version(key: str) -> int:
    with _lock:
        r = _runs.get(key)
        return int(r.get("version", 0)) if r else 0


def wait(key: str, since_version: int, timeout: float) -> int:
    deadline = time.monotonic() + max(0.0, float(timeout))
    with _cond:
        while True:
            r = _runs.get(key)
            v = int(r.get("version", 0)) if r else 0
            if v != since_version:
                return v
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return v
            _cond.wait(remaining)


class Sender:
    """Fire-and-forget UDP sender for stream_tee (runs in provider child wrapper process)."""

    def __init__(self, key: str):
        self.key = key
        self._seq = 0
        self._port: Optional[int] = None
        self._secret: Optional[str] = None
        self._last_read = 0.0
        self._sock: Optional[socket.socket] = None
        self._dir = _subway_dir()

    def _ensure(self, now: float) -> bool:
        if self._port is not None and self._secret is not None:
            return True
        if now - self._last_read < 5.0:
            return False
        self._last_read = now
        try:
            with open(os.path.join(self._dir, "live_relay.port"), "r", encoding="utf-8") as f:
                self._port = int(f.read().strip())
            with open(os.path.join(self._dir, "live_relay.key"), "r", encoding="utf-8") as f:
                self._secret = f.read().strip()
            if self._sock is None:
                self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            return bool(self._secret)
        except Exception:
            self._port = None
            self._secret = None
            return False

    def send(self, delta: str, done: bool = False) -> None:
        """Send a text delta; kept for backwards compatibility."""
        self.send_frame({"d": delta, "e": bool(done)})

    def send_frame(self, frame: dict) -> None:
        """Send an arbitrary relay frame; fire-and-forget.

        ``frame`` is merged with ``k``/``s``/``m``. ``d`` is chunked into
        <=_CHUNK byte pieces; lines over 64 KB are chunked. ``e`` is only set
        on the last chunk. Extra fields (e.g. ``t``/``i``/``x``/``c``) are
        passed through. Never raises; UDP frames may drop.
        """
        try:
            if not isinstance(frame, dict):
                return
            now = time.monotonic()
            if not self._ensure(now):
                if self._port is None or self._secret is None:
                    self._last_read = 0.0
                    if not self._ensure(time.monotonic()):
                        return
            delta = frame.get("d") or ""
            if not isinstance(delta, str):
                delta = "" if delta is None else str(delta)
            data = delta.encode("utf-8", "replace")
            chunks: list[bytes] = []
            for i in range(0, len(data), _CHUNK):
                chunks.append(data[i:i + _CHUNK])
            if not chunks:
                chunks.append(b"")
            done = bool(frame.get("e"))
            extras = {k: v for k, v in frame.items() if k not in ("k", "s", "m", "e", "d")}
            for idx, chunk in enumerate(chunks):
                is_last = idx == len(chunks) - 1
                msg = {
                    "k": self.key,
                    "s": self._seq,
                    "d": chunk.decode("utf-8", "replace"),
                    "e": bool(done and is_last),
                    "m": self._secret,
                }
                msg.update(extras)
                self._seq += 1
                payload = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                try:
                    self._sock.sendto(payload, ("127.0.0.1", int(self._port)))
                except Exception:
                    pass
        except Exception:
            return
