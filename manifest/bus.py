"""Live partial-update bus for manifest events.

Implements Phase 3 tasks:
- 3.7: Partial updates tracked by (thread, event_id) with thread-isolated subscribers.
- 3.8: Coalesced merge window (default 50ms) and deterministic flush().
- 3.9: Final entry replaces partial and clears stale pending state.
"""

from __future__ import annotations

import copy
import threading
from typing import Any, Callable

Payload = dict[str, Any]
Callback = Callable[[Payload], None]

DEFAULT_MERGE_INTERVAL_MS = 50.0


class LiveBus:
    """Thread-safe live partial-update bus.

    - publish_partial(thread, event_id, delta): merge delta into in-flight state.
    - subscribe(thread, cb): register a callback for a thread.
    - unsubscribe(thread, cb): remove a callback for a thread.
    - flush(): immediately emit all pending merged partials (deterministic).
    - publish_final(thread, entry): emit final and clear any pending partial for that id.
    - close(): cancel pending timer and clear state.
    """

    def __init__(self, merge_interval_ms: float = DEFAULT_MERGE_INTERVAL_MS) -> None:
        self.merge_interval_ms = float(merge_interval_ms)
        self._lock = threading.RLock()
        # pending[(thread, event_id)] = merged_state_dict
        self._pending: dict[tuple[str, str], Payload] = {}
        # subscribers[thread] = list of callbacks
        self._subscribers: dict[str, list[Callback]] = {}
        self._timer: threading.Timer | None = None
        self._closed = False

    def subscribe(self, thread: str, cb: Callback) -> None:
        with self._lock:
            if self._closed:
                return
            subs = self._subscribers.setdefault(thread, [])
            if cb not in subs:
                subs.append(cb)

    def unsubscribe(self, thread: str, cb: Callback) -> None:
        with self._lock:
            subs = self._subscribers.get(thread)
            if not subs:
                return
            try:
                subs.remove(cb)
            except ValueError:
                return
            if not subs:
                self._subscribers.pop(thread, None)

    def _merge_delta(self, state: Payload, delta: Payload) -> Payload:
        """Merge delta into state.

        Rules:
        - text/delta/content keys: concatenate into accumulated text.
        - dict fields: shallow-merge.
        - other fields: overwrite.
        """
        text_appended = False
        for k, v in (delta or {}).items():
            if k in ("text", "delta", "content"):
                if not text_appended:
                    prev = state.get("_text_acc", "")
                    if not isinstance(prev, str):
                        prev = str(prev)
                    state["_text_acc"] = prev + ("" if v is None else str(v))
                    text_appended = True
                else:
                    # If multiple text-like keys appear in one delta, append them too.
                    state["_text_acc"] = str(state.get("_text_acc", "")) + ("" if v is None else str(v))
                continue

            if isinstance(v, dict) and isinstance(state.get(k), dict):
                merged = dict(state[k])
                merged.update(v)
                state[k] = merged
            elif isinstance(v, (dict, list)):
                state[k] = copy.deepcopy(v)
            else:
                state[k] = v
        return state

    def publish_partial(self, thread: str, event_id: str, delta: Payload) -> None:
        with self._lock:
            if self._closed:
                return
            key = (thread, str(event_id))
            state = self._pending.get(key)
            if state is None:
                state = {
                    "id": str(event_id),
                    "event_id": str(event_id),
                    "thread": thread,
                    "partial": True,
                }
                self._pending[key] = state
            self._pending[key] = self._merge_delta(state, delta or {})
            self._pending[key].setdefault("id", str(event_id))
            self._pending[key].setdefault("event_id", str(event_id))
            self._pending[key]["thread"] = thread
            self._pending[key]["partial"] = True

            if self._timer is None and self.merge_interval_ms > 0:
                try:
                    self._timer = threading.Timer(
                        self.merge_interval_ms / 1000.0, self._timer_flush
                    )
                    self._timer.daemon = True
                    self._timer.start()
                except Exception:
                    self._timer = None

    def _timer_flush(self) -> None:
        try:
            self.flush()
        finally:
            with self._lock:
                # Only clear if this timer is no longer active/replaced.
                if self._timer is not None and not self._timer.is_alive():
                    self._timer = None

    def flush(self) -> None:
        with self._lock:
            if not self._pending:
                return
            to_emit: list[tuple[str, Payload]] = []
            for (thread, _eid), state in list(self._pending.items()):
                payload = dict(state)
                if "_text_acc" in payload:
                    payload["text"] = payload.pop("_text_acc")
                if "id" not in payload and "event_id" in payload:
                    payload["id"] = payload["event_id"]
                if "event_id" not in payload and "id" in payload:
                    payload["event_id"] = payload["id"]
                payload["partial"] = True
                to_emit.append((thread, payload))
            self._pending.clear()
            self._cancel_timer_locked()

        for thread, payload in to_emit:
            self._emit(thread, payload)

    def _cancel_timer_locked(self) -> None:
        timer = self._timer
        self._timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _emit(self, thread: str, payload: Payload) -> None:
        with self._lock:
            cbs = list(self._subscribers.get(thread, []))
        for cb in cbs:
            try:
                cb(payload)
            except Exception:
                # Do not break other callbacks.
                pass

    def publish_final(self, thread: str, entry: Payload) -> None:
        """Publish a final entry for (thread, id). Clears any pending partial."""
        if isinstance(entry, dict):
            eid = entry.get("id") or entry.get("event_id")
        else:
            eid = None

        with self._lock:
            if eid is not None:
                self._pending.pop((thread, str(eid)), None)
            payload = dict(entry) if isinstance(entry, dict) else {"entry": entry}
            if eid is not None:
                payload.setdefault("id", eid)
                payload.setdefault("event_id", eid)
            payload["partial"] = False
            payload["final"] = True
            payload.setdefault("thread", thread)

        self._emit(thread, payload)

    def close(self) -> None:
        """Cancel pending timer and clear bus state."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._cancel_timer_locked()
            self._pending.clear()
            self._subscribers.clear()


_DEFAULT_BUS: LiveBus | None = None
_DEFAULT_BUS_LOCK = threading.Lock()


def get_default_bus() -> LiveBus:
    """Return the process-wide default ``LiveBus``."""
    global _DEFAULT_BUS
    with _DEFAULT_BUS_LOCK:
        if _DEFAULT_BUS is None:
            _DEFAULT_BUS = LiveBus()
        return _DEFAULT_BUS
