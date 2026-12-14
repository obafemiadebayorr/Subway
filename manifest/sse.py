"""Server-Sent Events (SSE) streaming for manifest threads.

Implements Phase 3 tasks:
- 3.4: Stream new manifest entries to per-thread subscribers.
- 3.5: Resume from ``Last-Event-ID`` or ``after_seq`` via ``manifest.index.page_events``
  with race-free, deduplicated handoff to the live stream.
- 3.6: Emit periodic keepalive comments when idle and cleanly terminate slow
  (laggard) clients whose queue exceeds ``max_queue_size``.
"""

from __future__ import annotations

import json
import queue
import threading
import uuid
from typing import Any, Iterator, Mapping

from manifest.envelope import ManifestEvent, to_json
from manifest.index import page_events

DEFAULT_MAX_QUEUE_SIZE = 256
DEFAULT_KEEPALIVE_INTERVAL_S = 15.0

_CLOSE = object()
_LAGGED = object()


def _sanitize_header_value(value: Any) -> str:
    return str(value).replace("\r", "").replace("\n", "")


def _extract_seq(event: ManifestEvent | Mapping[str, Any]) -> int | None:
    if isinstance(event, ManifestEvent):
        seq = event.seq
    elif isinstance(event, Mapping):
        seq = event.get("seq")
    else:
        return None
    if isinstance(seq, int) and not isinstance(seq, bool):
        return seq
    return None


def _serialize_data(data: Any) -> str:
    if isinstance(data, ManifestEvent):
        return to_json(data)
    if isinstance(data, str):
        return data
    return json.dumps(data, separators=(",", ":"), default=str)


def format_sse_event(
    event_id: int | str | None,
    event_type: str | None,
    data: Any,
) -> str:
    """Format a standard Server-Sent Events frame ending with a blank line."""
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {_sanitize_header_value(event_id)}")
    if event_type is not None:
        lines.append(f"event: {_sanitize_header_value(event_type)}")

    payload = _serialize_data(data)
    for line in payload.split("\n"):
        lines.append(f"data: {line}")

    return "\n".join(lines) + "\n\n"


def format_keepalive() -> str:
    """Format an SSE keepalive comment frame."""
    return ": keepalive\n\n"


def parse_last_event_id(last_event_id: str | int | None) -> int | None:
    """Parse an HTTP ``Last-Event-ID`` header or integer sequence cursor.

    Returns a non-negative integer sequence number, or ``None`` if absent or invalid.
    """
    if last_event_id is None or isinstance(last_event_id, bool):
        return None
    if isinstance(last_event_id, int):
        return last_event_id if last_event_id >= 0 else None
    if isinstance(last_event_id, str):
        raw = last_event_id.strip()
        if not raw:
            return None
        try:
            val = int(raw)
        except ValueError:
            return None
        return val if val >= 0 else None
    return None


class SSEClient:
    """A single per-thread SSE subscriber with bounded backlog and keepalive support."""

    def __init__(
        self,
        thread: str,
        *,
        max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE,
        keepalive_interval_s: float = DEFAULT_KEEPALIVE_INTERVAL_S,
        last_sent_seq: int | None = None,
        client_id: str | None = None,
    ) -> None:
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be >= 1")
        if keepalive_interval_s <= 0:
            raise ValueError("keepalive_interval_s must be > 0")

        self.thread = thread
        self.client_id = client_id or uuid.uuid4().hex
        self.max_queue_size = max_queue_size
        self.keepalive_interval_s = keepalive_interval_s
        self.last_sent_seq = last_sent_seq

        self.closed = False
        self.lagged = False
        self.close_reason: str | None = None

        self._lock = threading.Lock()
        self._queue: queue.Queue[Any] = queue.Queue()
        self._pending = 0

    def enqueue(self, event: ManifestEvent | Mapping[str, Any]) -> bool:
        """Push an event to this client's queue.

        Returns ``True`` if accepted, or ``False`` if the client is already closed
        or fell too far behind (``_pending >= max_queue_size``), in which case it
        is marked lagged/closed and woken up to terminate cleanly.
        """
        with self._lock:
            if self.closed:
                return False
            if self._pending >= self.max_queue_size:
                self.lagged = True
                self.closed = True
                self.close_reason = "lagged"
                self._queue.put(_LAGGED)
                return False
            self._pending += 1
            self._queue.put(event)
            return True

    def close(self, reason: str | None = "closed") -> None:
        """Close the client stream cleanly and wake any blocked consumer."""
        with self._lock:
            if self.closed:
                return
            self.closed = True
            self.close_reason = reason
            self._queue.put(_CLOSE)

    def iter_frames(
        self,
        *,
        max_events: int | None = None,
        emit_resync: bool = True,
        stop_event: threading.Event | None = None,
    ) -> Iterator[str]:
        """Yield formatted SSE frames, keepalives on idle, and terminate on close/lag."""
        emitted = 0
        while max_events is None or emitted < max_events:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                item = self._queue.get(timeout=self.keepalive_interval_s)
            except queue.Empty:
                if stop_event is not None and stop_event.is_set():
                    break
                if self.closed:
                    break
                yield format_keepalive()
                continue

            if item is _LAGGED:
                if emit_resync:
                    yield format_sse_event(
                        None,
                        "resync",
                        {"reason": "lagged", "thread": self.thread},
                    )
                break

            if item is _CLOSE:
                break

            with self._lock:
                self._pending = max(0, self._pending - 1)

            seq = _extract_seq(item)
            if seq is not None and self.last_sent_seq is not None and seq <= self.last_sent_seq:
                continue
            if seq is not None:
                self.last_sent_seq = seq

            yield format_sse_event(seq, "entry", item)
            emitted += 1


class SSEBroker:
    """In-process pub/sub broker managing per-thread SSE subscriber queues."""

    def __init__(
        self,
        *,
        max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE,
        keepalive_interval_s: float = DEFAULT_KEEPALIVE_INTERVAL_S,
    ) -> None:
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be >= 1")
        if keepalive_interval_s <= 0:
            raise ValueError("keepalive_interval_s must be > 0")

        self.max_queue_size = max_queue_size
        self.keepalive_interval_s = keepalive_interval_s
        self._lock = threading.Lock()
        self._subscribers: dict[str, set[SSEClient]] = {}

    def subscribe(
        self,
        thread: str,
        *,
        max_queue_size: int | None = None,
        keepalive_interval_s: float | None = None,
        last_sent_seq: int | None = None,
    ) -> SSEClient:
        """Create and register a new ``SSEClient`` for ``thread``."""
        client = SSEClient(
            thread,
            max_queue_size=self.max_queue_size if max_queue_size is None else max_queue_size,
            keepalive_interval_s=(
                self.keepalive_interval_s
                if keepalive_interval_s is None
                else keepalive_interval_s
            ),
            last_sent_seq=last_sent_seq,
        )
        with self._lock:
            self._subscribers.setdefault(thread, set()).add(client)
        try:
            from manifest import watcher as _mw
            _mw.wake()
        except Exception:
            pass
        return client

    def unsubscribe(self, client: SSEClient) -> None:
        """Remove a client from its thread's subscriber set."""
        with self._lock:
            subs = self._subscribers.get(client.thread)
            if subs is not None:
                subs.discard(client)
                if not subs:
                    del self._subscribers[client.thread]
        try:
            from manifest import watcher as _mw
            _mw.wake()
        except Exception:
            pass

    def publish(self, thread: str, event: ManifestEvent | Mapping[str, Any]) -> int:
        """Publish an event to all subscribers of ``thread``.

        Slow/closed subscribers that reject the event are automatically pruned.
        Returns the number of subscribers that accepted the event.
        """
        with self._lock:
            clients = list(self._subscribers.get(thread, ()))

        delivered = 0
        to_remove: list[SSEClient] = []
        for client in clients:
            if client.enqueue(event):
                delivered += 1
            else:
                to_remove.append(client)

        if to_remove:
            with self._lock:
                subs = self._subscribers.get(thread)
                if subs is not None:
                    for client in to_remove:
                        subs.discard(client)
                    if not subs:
                        del self._subscribers[thread]
            # Close pruned clients so their HTTP SSE handler exits and the browser's
            # EventSource reconnects with Last-Event-ID instead of staying a zombie.
            for client in to_remove:
                client.close()

        return delivered

    def subscriber_count(self, thread: str | None = None) -> int:
        """Return active subscriber count for ``thread`` (or across all threads)."""
        with self._lock:
            if thread is not None:
                return len(self._subscribers.get(thread, ()))
            return sum(len(subs) for subs in self._subscribers.values())

    def close_all(self, thread: str | None = None) -> None:
        """Close and remove all subscribers for ``thread`` (or all threads)."""
        with self._lock:
            if thread is not None:
                clients = list(self._subscribers.pop(thread, ()))
            else:
                clients = [c for subs in self._subscribers.values() for c in subs]
                self._subscribers.clear()

        for client in clients:
            client.close()


_DEFAULT_BROKER = SSEBroker()


def get_default_broker() -> SSEBroker:
    """Return the process-wide default ``SSEBroker``."""
    return _DEFAULT_BROKER


def resume_from(
    thread: str,
    last_event_id: str | int | None,
    *,
    base_dir: str | None = None,
    page_size: int = 200,
) -> list[ManifestEvent]:
    """Replay missed events with ``seq > last_seq`` in ascending ``seq`` order."""
    start_seq = parse_last_event_id(last_event_id)
    if start_seq is None:
        return []

    if page_size < 1:
        raise ValueError("page_size must be >= 1")

    replayed: list[ManifestEvent] = []
    seen_seqs: set[int] = set()
    cursor = start_seq

    while True:
        batch = page_events(thread, after=cursor, limit=page_size, base_dir=base_dir)
        if not batch:
            break

        advanced = False
        for ev in batch:
            seq = _extract_seq(ev)
            if seq is None or seq <= start_seq or seq in seen_seqs:
                continue
            seen_seqs.add(seq)
            replayed.append(ev)
            if seq > cursor:
                cursor = seq
                advanced = True

        if not advanced or len(batch) < page_size:
            break

    return replayed


def stream_thread(
    thread: str,
    *,
    broker: SSEBroker | None = None,
    last_event_id: str | int | None = None,
    after_seq: int | None = None,
    base_dir: str | None = None,
    max_queue_size: int | None = None,
    keepalive_interval_s: float | None = None,
    emit_resync: bool = True,
    stop_event: threading.Event | None = None,
    page_size: int = 200,
) -> Iterator[str]:
    """Stream SSE frames for ``thread`` with optional replay and live handoff.

    Subscribes to ``broker`` before replaying missed entries so events published
    during replay are buffered and deduplicated by ``seq``.
    """
    active_broker = _DEFAULT_BROKER if broker is None else broker
    cursor = (
        parse_last_event_id(after_seq)
        if after_seq is not None
        else parse_last_event_id(last_event_id)
    )

    client = active_broker.subscribe(
        thread,
        max_queue_size=max_queue_size,
        keepalive_interval_s=keepalive_interval_s,
        last_sent_seq=cursor,
    )
    try:
        if cursor is not None:
            missed = resume_from(thread, cursor, base_dir=base_dir, page_size=page_size)
            for ev in missed:
                if stop_event is not None and stop_event.is_set():
                    return
                seq = _extract_seq(ev)
                if seq is not None and client.last_sent_seq is not None and seq <= client.last_sent_seq:
                    continue
                if seq is not None:
                    client.last_sent_seq = seq
                yield format_sse_event(seq, "entry", ev)

        yield from client.iter_frames(
            emit_resync=emit_resync,
            stop_event=stop_event,
        )
    finally:
        active_broker.unsubscribe(client)
        client.close()
