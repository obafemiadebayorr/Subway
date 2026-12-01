"""Pi RPC/JSON event adapter into the manifest LiveBus (Task 3.11)."""

from __future__ import annotations

import json
from typing import Any

from manifest.bus import LiveBus, get_default_bus

Payload = dict[str, Any]

_LIFECYCLE_TYPES = {
    "agent_start",
    "agent_settled",
    "agent_end",
    "turn_start",
    "turn_end",
    "compaction_start",
    "compaction_end",
    "auto_retry_start",
    "auto_retry_end",
}


class PiRpcBusAdapter:
    """Translate Pi ``--mode rpc`` / ``--mode json`` events into LiveBus updates."""

    def __init__(
        self,
        thread: str,
        bus: LiveBus | None = None,
        provider: str = "pi",
        model: str = "",
    ) -> None:
        self.thread = str(thread)
        self.bus = bus if bus is not None else get_default_bus()
        self.provider = str(provider) if provider is not None else "pi"
        self.model = str(model) if model is not None else ""
        self.role = "assistant"
        self._seq = 0
        self.current_message_id = self._next_message_id()

    def _next_message_id(self) -> str:
        self._seq += 1
        return f"{self.provider}-msg-{self._seq}"

    def _ensure_message_id(self, rec: Payload | None = None) -> str:
        rec = rec if isinstance(rec, dict) else {}
        msg = rec.get("message")
        msg = msg if isinstance(msg, dict) else {}
        mid = (
            msg.get("id")
            or rec.get("message_id")
            or rec.get("messageId")
            or rec.get("id")
            or self.current_message_id
        )
        if mid is None or str(mid) == "":
            mid = self._next_message_id()
        self.current_message_id = str(mid)
        return self.current_message_id

    def _update_from_message(self, rec: Payload) -> None:
        msg = rec.get("message")
        src = msg if isinstance(msg, dict) else rec
        if not isinstance(src, dict):
            src = {}
        self._ensure_message_id(rec)
        role = src.get("role")
        if role is not None and str(role) != "":
            self.role = str(role)
        provider = src.get("provider")
        if provider is not None and str(provider) != "":
            self.provider = str(provider)
        model = src.get("model")
        if model is not None and str(model) != "":
            self.model = str(model)

    def _base_meta(self, role: str | None = None) -> Payload:
        return {
            "provider": self.provider,
            "model": self.model,
            "role": role if role is not None else self.role,
        }

    def _tool_call_id(self, ev: Payload, rec: Payload) -> str:
        for src in (ev, rec):
            if not isinstance(src, dict):
                continue
            tcid = (
                src.get("toolCallId")
                or src.get("tool_call_id")
                or src.get("toolUseId")
                or src.get("tool_use_id")
                or src.get("id")
            )
            if tcid is not None and str(tcid) != "":
                return str(tcid)
        # Stable fallback within current message.
        return f"{self.current_message_id}:tool"

    def _bash_id(self, rec: Payload) -> str:
        for key in ("id", "bash_id", "bashId", "execution_id", "executionId"):
            val = rec.get(key)
            if val is not None and str(val) != "":
                return str(val)
        return f"{self.current_message_id}:bash"

    def feed_line(self, line: str) -> dict | None:
        """Parse a JSON line and feed it. Never raises on bad input."""
        try:
            if line is None:
                return None
            if isinstance(line, (bytes, bytearray)):
                line = line.decode("utf-8", errors="replace")
            if not isinstance(line, str):
                line = str(line)
            s = line.strip()
            if not s:
                return None
            rec = json.loads(s)
        except Exception:
            return None
        return self.feed_event(rec)

    def feed_event(self, rec: dict) -> dict | None:
        """Feed a parsed Pi RPC event dict. Never raises on bad input."""
        try:
            if not isinstance(rec, dict):
                return None
            t = rec.get("type")
            if not isinstance(t, str) or not t:
                return None

            if t in _LIFECYCLE_TYPES:
                return {"type": t}

            if t == "message_start":
                self._update_from_message(rec)
                self._ensure_message_id(rec)
                return {"type": t, "id": self.current_message_id}

            if t == "message_update":
                self._update_from_message(rec)
                event_id = self._ensure_message_id(rec)
                ev = rec.get("assistantMessageEvent")
                if not isinstance(ev, dict):
                    ev = rec
                ev_type = ev.get("type") if isinstance(ev, dict) else None
                if not isinstance(ev_type, str):
                    return {"type": t}

                if ev_type == "text_delta":
                    delta = ev.get("delta")
                    if delta is None:
                        delta = ev.get("text", "")
                    payload = {
                        "text": "" if delta is None else str(delta),
                        "block_type": "text",
                        **self._base_meta(role="assistant"),
                    }
                    self.bus.publish_partial(self.thread, event_id, payload)
                    return {"type": t, "event": ev_type, "id": event_id}

                if ev_type == "thinking_delta":
                    delta = ev.get("delta")
                    if delta is None:
                        delta = ev.get("text", "")
                    payload = {
                        "text": "" if delta is None else str(delta),
                        "block_type": "thinking",
                        **self._base_meta(role="assistant"),
                    }
                    self.bus.publish_partial(self.thread, event_id, payload)
                    return {"type": t, "event": ev_type, "id": event_id}

                if ev_type in ("toolcall_delta", "tool_call_delta"):
                    delta = ev.get("delta")
                    if delta is None:
                        delta = ev.get("text", "")
                    tool_event_id = self._tool_call_id(ev, rec)
                    payload = {
                        "text": "" if delta is None else str(delta),
                        "block_type": "tool_use",
                        **self._base_meta(role="assistant"),
                    }
                    self.bus.publish_partial(self.thread, tool_event_id, payload)
                    return {"type": t, "event": ev_type, "id": tool_event_id}

                if ev_type == "error":
                    msg = ev.get("error") or ev.get("message") or rec.get("error") or rec.get("message") or "error"
                    final = {
                        "id": event_id,
                        "type": "error",
                        "is_error": True,
                        "error": msg,
                        **self._base_meta(role="assistant"),
                    }
                    self.bus.publish_final(self.thread, final)
                    return {"type": "error", "id": event_id}

                return {"type": t, "event": ev_type, "id": event_id}

            if t == "message_end":
                self._update_from_message(rec)
                event_id = self._ensure_message_id(rec)
                msg = rec.get("message")
                msg = msg if isinstance(msg, dict) else {}
                role = msg.get("role") or rec.get("role") or self.role
                stop_reason = msg.get("stop_reason")
                if stop_reason is None:
                    stop_reason = msg.get("stopReason")
                if stop_reason is None:
                    stop_reason = rec.get("stop_reason")
                if stop_reason is None:
                    stop_reason = rec.get("stopReason")
                usage = msg.get("usage") if "usage" in msg else rec.get("usage")
                final = {
                    "id": event_id,
                    "type": "message_end",
                    **self._base_meta(role=str(role) if role is not None else self.role),
                    "message": msg if msg else rec.get("message"),
                    "stop_reason": stop_reason,
                    "usage": usage,
                }
                # Keep model/provider from message if present.
                if isinstance(msg, dict):
                    if msg.get("model") is not None and str(msg.get("model")) != "":
                        final["model"] = str(msg.get("model"))
                    if msg.get("provider") is not None and str(msg.get("provider")) != "":
                        final["provider"] = str(msg.get("provider"))
                self.bus.publish_final(self.thread, final)
                self.current_message_id = self._next_message_id()
                return {"type": t, "id": event_id}

            if t == "tool_execution_start":
                tool_call_id = self._tool_call_id(rec, rec)
                tool_name = rec.get("toolName") or rec.get("tool_name") or rec.get("name")
                args = rec.get("args")
                if args is None:
                    args = rec.get("input")
                payload = {
                    "block_type": "tool_execution",
                    "tool_name": tool_name,
                    "tool_call_id": tool_call_id,
                    "status": "running",
                    "args": args,
                    **self._base_meta(role="assistant"),
                }
                self.bus.publish_partial(self.thread, tool_call_id, payload)
                return {"type": t, "id": tool_call_id}

            if t == "tool_execution_update":
                tool_call_id = self._tool_call_id(rec, rec)
                tool_name = rec.get("toolName") or rec.get("tool_name") or rec.get("name")
                chunk = rec.get("partialResult")
                if chunk is None:
                    chunk = rec.get("delta")
                if chunk is None:
                    chunk = rec.get("text")
                if chunk is None:
                    chunk = rec.get("result")
                payload = {
                    "text": "" if chunk is None else (chunk if isinstance(chunk, str) else str(chunk)),
                    "block_type": "tool_execution",
                    "tool_name": tool_name,
                    "tool_call_id": tool_call_id,
                    **self._base_meta(role="assistant"),
                }
                self.bus.publish_partial(self.thread, tool_call_id, payload)
                return {"type": t, "id": tool_call_id}

            if t == "tool_execution_end":
                tool_call_id = self._tool_call_id(rec, rec)
                tool_name = rec.get("toolName") or rec.get("tool_name") or rec.get("name")
                is_error = bool(rec.get("isError") or rec.get("is_error") or rec.get("error"))
                result = rec.get("result")
                if result is None and "output" in rec:
                    result = rec.get("output")
                duration_ms = rec.get("durationMs")
                if duration_ms is None:
                    duration_ms = rec.get("duration_ms")
                final = {
                    "id": tool_call_id,
                    "type": "tool_execution_end",
                    "block_type": "tool_execution",
                    "tool_name": tool_name,
                    "tool_call_id": tool_call_id,
                    "is_error": is_error,
                    "result": result,
                    "duration_ms": duration_ms,
                    **self._base_meta(role="assistant"),
                }
                self.bus.publish_final(self.thread, final)
                return {"type": t, "id": tool_call_id}

            if t == "bash_execution_update":
                bash_id = self._bash_id(rec)
                chunk = rec.get("delta")
                if chunk is None:
                    chunk = rec.get("text")
                if chunk is None:
                    chunk = rec.get("output")
                payload = {
                    "text": "" if chunk is None else (chunk if isinstance(chunk, str) else str(chunk)),
                    "block_type": "bash_execution",
                    **self._base_meta(role="assistant"),
                }
                self.bus.publish_partial(self.thread, bash_id, payload)
                return {"type": t, "id": bash_id}

            if t in ("extension_error", "error"):
                err_id = rec.get("id") or rec.get("error_id") or rec.get("errorId") or f"{self.provider}-err-{self._seq}"
                err_msg = rec.get("error") or rec.get("message") or rec.get("detail") or "error"
                final = {
                    "id": str(err_id),
                    "type": t,
                    "is_error": True,
                    "error": err_msg,
                    **self._base_meta(role="system"),
                }
                self.bus.publish_final(self.thread, final)
                return {"type": t, "id": str(err_id)}

            return {"type": t}
        except Exception:
            return None


def feed_pi_rpc_line(
    line: str,
    thread: str,
    bus: LiveBus | None = None,
    adapter: PiRpcBusAdapter | None = None,
) -> dict | None:
    """Feed a single Pi RPC JSON line through an adapter."""
    try:
        ad = adapter if adapter is not None else PiRpcBusAdapter(thread=thread, bus=bus)
        return ad.feed_line(line)
    except Exception:
        return None
