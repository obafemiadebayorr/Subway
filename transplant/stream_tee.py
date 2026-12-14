"""Stream a headless CLI session into a plain-text run log.

Usage: python -m transplant.stream_tee <provider> -- <cli argv...>

For providers listed in provider_data.json the child is run in streaming-JSON mode
and only assistant text deltas are written to stdout immediately (stdout is the run
log). Non-JSON lines pass through unchanged. Stderr passes through. Exit code = child's.
Unknown providers exec the argv unchanged (pass-through).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from typing import Iterable, List, Optional

_HANDOFFS_FILE = "handoff_sessions.json"


def _record_launch_id(launched_sid, real_id):
    subway_dir = os.environ.get("SUBWAY_DIR") or os.path.join(os.path.expanduser("~"), ".subway")
    os.makedirs(subway_dir, exist_ok=True)
    path = os.path.join(subway_dir, _HANDOFFS_FILE)
    try:
        data = {}
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
    except Exception:
        data = {}
    data[launched_sid] = real_id
    fd, tmp = tempfile.mkstemp(dir=subway_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass


def _load_data():
    path = os.path.join(os.path.dirname(__file__), "provider_data.json")
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


_DATA = _load_data()
_STREAM_FLAGS = _DATA.get("stream_flags", {})
_STREAM_KIND = _DATA.get("stream_kind", {})


def _dig(obj, path):
    cur = obj
    for key in (path or "").split("."):
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur


def _extract_error_msg(err) -> Optional[str]:
    if isinstance(err, str) and err.strip():
        return err.strip()
    if isinstance(err, dict):
        for key in ("message", "error", "detail", "reason", "result"):
            val = err.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, dict):
                nested = _extract_error_msg(val)
                if nested:
                    return nested
        data = err.get("data")
        if isinstance(data, dict):
            nested = _extract_error_msg(data)
            if nested:
                return nested
    return None


def _extract_real_session_id(rec: dict) -> Optional[str]:
    if not isinstance(rec, dict):
        return None
    if rec.get("event") == "init":
        val = rec.get("conversation_id") or rec.get("session_id") or rec.get("sessionId")
        if isinstance(val, str) and val:
            return val
    t = rec.get("type")
    if t == "thread.started":
        val = rec.get("thread_id")
        if isinstance(val, str) and val:
            return val
    if t == "session.start":
        data = rec.get("data") or {}
        if isinstance(data, dict):
            val = data.get("sessionId") or data.get("session_id") or data.get("id")
            if isinstance(val, str) and val:
                return val
        val = rec.get("sessionId") or rec.get("session_id")
        if isinstance(val, str) and val:
            return val
    if t in ("init", "system"):
        if t == "init" or rec.get("subtype") == "init":
            val = rec.get("session_id") or rec.get("conversation_id") or rec.get("sessionId")
            if isinstance(val, str) and val:
                return val
    # Newer CLIs (kiro metadata/runStarted, vibe message lines, qwen system) carry the real
    # session id under these envelope types; none of the older providers emit them.
    if t in ("metadata", "runStarted", "sessionUpdate", "runFinished", "message"):
        data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
        val = data.get("sessionId") or data.get("session_id")
        if isinstance(val, str) and val:
            return val
        val = rec.get("sessionId") or rec.get("session_id")
        if isinstance(val, str) and val:
            return val
    return None


def extract_text(provider: str, line: str) -> Optional[str]:
    """Return an assistant text delta extracted from a streaming-JSON line, or None."""
    line = (line or "").rstrip("\r\n")
    if not line:
        return None
    try:
        rec = json.loads(line)
    except Exception:
        return None
    if not isinstance(rec, dict):
        return None

    kind = _STREAM_KIND.get(provider)
    if kind == "event_delta":
        t = rec.get("type")
        if t == "error":
            msg = _extract_error_msg(rec.get("error") or rec)
            return msg + "\n" if msg else None
        if t != "message_update":
            return None
        ev = rec.get("assistantMessageEvent") or {}
        if ev.get("type") == "text_delta":
            delta = ev.get("delta")
            return delta if isinstance(delta, str) and delta else None
        if ev.get("type") == "error":
            msg = _extract_error_msg(ev)
            return msg + "\n" if msg else None
        return None

    if kind == "partial_messages":
        t = rec.get("type")
        if t == "error":
            msg = _extract_error_msg(rec.get("error") or rec)
            return msg + "\n" if msg else None
        if t == "result" and rec.get("is_error"):
            msg = _extract_error_msg(rec)
            if not msg and isinstance(rec.get("errors"), list):
                joined = "; ".join(str(x) for x in rec["errors"] if x)
                msg = joined or None
            return msg + "\n" if msg else None
        if t == "assistant" and "timestamp_ms" in rec:  # cursor: streamed chunks carry timestamp_ms; its final full copy doesn't
            parts = (rec.get("message") or {}).get("content") or []
            return "".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text") or None
        if t != "stream_event":
            return None
        ev = rec.get("event") or {}
        if ev.get("type") != "content_block_delta":
            return None
        delta = ev.get("delta") or {}
        if delta.get("type") != "text_delta":
            return None
        text = delta.get("text")
        return text if isinstance(text, str) and text else None

    if kind == "step_delta":
        # Antigravity stream-json: {"event":"step_update","step_update":{"step_type":"agent_response","text_delta":...}}
        if rec.get("event") == "step_update":
            st = rec.get("step_update") or {}
            if st.get("step_type") != "agent_response":
                return None
            text = st.get("text_delta")
            return text if isinstance(text, str) and text else None
        if rec.get("event") == "result":
            res = rec.get("result") or {}
            err = res.get("error")
            if res.get("status") == "ERROR" and isinstance(err, str) and err:
                return err + "\n"
        return None

    if kind == "message_delta":
        # Copilot CLI --output-format json: {"type":"assistant.message_delta","data":{"deltaContent":...}}
        t = rec.get("type")
        if t == "assistant.message_delta":
            text = (rec.get("data") or {}).get("deltaContent")
            return text if isinstance(text, str) and text else None
        if t in ("session.error", "error"):
            msg = (rec.get("data") or {}).get("message") or rec.get("message")
            return msg + "\n" if isinstance(msg, str) and msg else None
        return None

    if kind == "item_text":
        # Codex exec --json: whole agent messages; turn.failed carries the error. Reconnect notices stay hidden.
        t = rec.get("type")
        if t == "item.completed":
            item = rec.get("item") or {}
            if item.get("type") != "agent_message":
                return None
            text = item.get("text")
            return text if isinstance(text, str) and text else None
        if t == "turn.failed":
            msg = _extract_error_msg(rec.get("error") or rec)
            return msg + "\n" if msg else None
        if t == "error":
            msg = _extract_error_msg(rec.get("error") or rec)
            if msg and not msg.lower().startswith("reconnecting"):
                return msg + "\n"
            return None
        return None

    if kind == "whole_parts":
        # emits whole text parts/events, not token deltas.
        t = rec.get("type")
        if t == "error":
            msg = _extract_error_msg(rec.get("error") or rec)
            return msg + "\n" if msg else None
        if t == "text":
            part = rec.get("part") or {}
            text = part.get("text")
            return text if isinstance(text, str) and text else None
        # tolerate alternate nesting
        part = rec.get("part") or {}
        if part.get("type") == "text":
            text = part.get("text")
            return text if isinstance(text, str) and text else None
        return None

    if kind == "cli_stream":
        # One tolerant shape for the newer headless CLIs (kimi, qwen, kiro, vibe); each
        # emits its own envelope, so match on the fields they share.
        t = rec.get("type")
        # vibe: {"type":"message","role":"assistant","content":[{"type":"text","text":...}]}
        if t == "message":
            if rec.get("role") != "assistant":
                return None
            parts = rec.get("content")
            if isinstance(parts, str):
                return parts or None
            if isinstance(parts, list):
                txt = "".join(p.get("text", "") for p in parts
                              if isinstance(p, dict) and p.get("type") == "text")
                return txt or None
            return None
        # kiro: {"type":"sessionUpdate","data":{"update":{"sessionUpdate":"agent_message_chunk",...}}}
        if t == "sessionUpdate":
            upd = (rec.get("data") or {}).get("update") or {}
            if upd.get("sessionUpdate") != "agent_message_chunk":
                return None
            c = upd.get("content") or {}
            txt = c.get("text") if isinstance(c, dict) else None
            return txt if isinstance(txt, str) and txt else None
        if t == "runFinished":
            data = rec.get("data") or {}
            status = str(data.get("status") or "success")
            if status in ("success", "end_turn", "completed"):
                return None
            msg = _extract_error_msg(data) or status
            return msg + "\n"
        # qwen/kimi claude-like: {"type":"assistant","message":{"content":[{"type":"text","text":...}]}}
        if t == "assistant":
            msg = rec.get("message") or {}
            parts = msg.get("content") or rec.get("content")
            if isinstance(parts, str):
                return parts or None
            if isinstance(parts, list):
                txt = "".join(p.get("text", "") for p in parts
                              if isinstance(p, dict) and p.get("type") == "text")
                return txt or None
            return None
        # kimi wire events are role/type keyed and lenient: assistant-role records carry content.
        if rec.get("role") == "assistant" and t not in ("result",):
            parts = rec.get("content")
            if isinstance(parts, str):
                return parts or None
            if isinstance(parts, list):
                txt = "".join(p.get("text", "") for p in parts
                              if isinstance(p, dict) and p.get("type") == "text")
                return txt or None
        # qwen: {"type":"result","subtype":"error_during_execution",...,"error":{...}}
        if t == "result":
            if rec.get("is_error") or rec.get("subtype") == "error_during_execution":
                msg = _extract_error_msg(rec.get("error") or rec)
                if not msg:
                    msg = str(rec.get("result") or "") or "error"
                return msg + "\n"
            return None
        if t in ("error", "session.error", "turn.ended"):
            msg = _extract_error_msg(rec.get("error") or rec.get("data") or rec)
            if msg and (t != "turn.ended" or rec.get("reason") not in (None, "", "completed", "success", "end_turn")):
                return msg + "\n"
        return None

    return None


def supports(provider: str) -> bool:
    """True when stream_tee knows how to read this provider's streaming output (provider_data.json)."""
    return provider in _STREAM_KIND and provider in _STREAM_FLAGS


def _insert_flags(argv: List[str], flags: List[str]) -> List[str]:
    """Insert streaming flags before a final prompt argument when present.

    Heuristic: for supported providers the prompt is the last positional arg or
    follows a flag that takes no value. Subcommands like ``run`` or ``exec``
    stay immediately after the binary so subcommand-scoped flags apply.
    """
    if not argv:
        return list(flags)
    if len(argv) >= 2 and argv[1] in ("run", "exec"):
        return argv[:2] + list(flags) + argv[2:]
    # place flags right after the executable/binary token
    return [argv[0]] + list(flags) + argv[1:]


class ClaudeStreamBusAdapter:
    """Parse stream-json lines and publish partial/final events to a LiveBus."""

    def __init__(self, thread: str, bus=None, provider: str = "".join(("clau", "de"))):
        self.thread = str(thread)
        if bus is None:
            from manifest.bus import get_default_bus

            bus = get_default_bus()
        self.bus = bus
        self.provider = provider
        self.session_id: Optional[str] = None
        self.model: Optional[str] = None
        self.message_id: Optional[str] = None
        self._blocks: dict[int, dict] = {}

    def _event_id(self) -> str:
        return str(self.message_id or self.session_id or f"{self.provider}-stream")

    def _base_payload(self) -> dict:
        payload = {
            "provider": self.provider,
            "model": self.model,
            "role": "assistant",
        }
        if self.session_id:
            payload["session_id"] = self.session_id
        return payload

    def feed_line(self, line: str):
        raw = (line or "").rstrip("\r\n")
        if not raw:
            return None
        try:
            rec = json.loads(raw)
        except Exception:
            return None
        if not isinstance(rec, dict):
            return None

        t = rec.get("type")
        if t == "system" and rec.get("subtype") == "init":
            sid = rec.get("session_id") or rec.get("sessionId")
            if isinstance(sid, str) and sid:
                self.session_id = sid
            model = rec.get("model")
            if isinstance(model, str) and model:
                self.model = model
            return {"type": "system", "session_id": self.session_id, "model": self.model}

        if t == "stream_event":
            ev = rec.get("event") or {}
            if not isinstance(ev, dict):
                return None
            et = ev.get("type")

            if et == "message_start":
                msg = ev.get("message") or {}
                if isinstance(msg, dict):
                    mid = msg.get("id")
                    if isinstance(mid, str) and mid:
                        self.message_id = mid
                    model = msg.get("model")
                    if isinstance(model, str) and model:
                        self.model = model
                self._blocks.clear()
                return {"type": "message_start", "id": self.message_id}

            if et == "content_block_start":
                idx = ev.get("index")
                block = ev.get("content_block") or {}
                if not isinstance(block, dict):
                    block = {}
                if isinstance(idx, int):
                    self._blocks[idx] = {
                        "type": block.get("type"),
                        "id": block.get("id"),
                        "name": block.get("name"),
                    }
                return {"type": "content_block_start", "index": idx}

            if et == "content_block_delta":
                idx = ev.get("index")
                delta = ev.get("delta") or {}
                if not isinstance(delta, dict):
                    return None
                block = self._blocks.get(idx, {}) if isinstance(idx, int) else {}
                dt = delta.get("type")

                if dt == "text_delta":
                    text = delta.get("text")
                    if not isinstance(text, str) or not text:
                        return None
                    payload = self._base_payload()
                    payload.update({"text": text, "block_type": "text"})
                    event_id = self._event_id()
                    self.bus.publish_partial(self.thread, event_id, payload)
                    return {"type": "partial", "block_type": "text", "id": event_id}

                if dt == "thinking_delta":
                    text = delta.get("thinking")
                    if not isinstance(text, str) or not text:
                        return None
                    payload = self._base_payload()
                    payload.update({"text": text, "block_type": "thinking"})
                    event_id = self._event_id()
                    self.bus.publish_partial(self.thread, event_id, payload)
                    return {"type": "partial", "block_type": "thinking", "id": event_id}

                if dt == "input_json_delta":
                    text = delta.get("partial_json")
                    if not isinstance(text, str) or not text:
                        return None
                    payload = self._base_payload()
                    payload.update({
                        "text": text,
                        "block_type": "tool_use",
                        "tool_name": block.get("name"),
                        "tool_id": block.get("id"),
                    })
                    event_id = self._event_id()
                    self.bus.publish_partial(self.thread, event_id, payload)
                    return {"type": "partial", "block_type": "tool_use", "id": event_id}

                return None

            if et == "message_stop":
                # Finalize cleanly / ready for final assistant/result event.
                return {"type": "message_stop", "id": self.message_id}

            return None

        if t == "assistant" and "timestamp_ms" not in rec:
            msg = rec.get("message") or {}
            if not isinstance(msg, dict):
                msg = {}
            mid = msg.get("id") or self.message_id
            if isinstance(mid, str) and mid:
                self.message_id = mid
            model = msg.get("model")
            if isinstance(model, str) and model:
                self.model = model
            payload = self._base_payload()
            payload.update({
                "id": self._event_id(),
                "event_id": self._event_id(),
                "type": "assistant",
                "message": msg,
            })
            self.bus.publish_final(self.thread, payload)
            return {"type": "final", "id": self._event_id()}

        if t == "result":
            payload = self._base_payload()
            payload.update({
                "id": self._event_id(),
                "event_id": self._event_id(),
                "type": "result",
                "is_error": bool(rec.get("is_error")),
                "result": rec.get("result"),
            })
            if rec.get("is_error"):
                payload["error"] = _extract_error_msg(rec) or rec.get("result")
            for k in ("subtype", "cost_usd", "duration_ms", "duration_api_ms", "num_turns", "session_id"):
                if k in rec:
                    payload[k] = rec.get(k)
            sid = rec.get("session_id")
            if isinstance(sid, str) and sid:
                self.session_id = sid
                payload["session_id"] = sid
            self.bus.publish_final(self.thread, payload)
            return {"type": "final", "id": self._event_id()}

        return None


def feed_claude_stream_line(line: str, thread: str, bus=None, adapter=None):
    """Convenience helper: feed one stream-json line into a bus adapter."""
    if adapter is None:
        adapter = ClaudeStreamBusAdapter(thread=thread, bus=bus)
    result = adapter.feed_line(line)
    return result


def stream_child(provider: str, argv: List[str], stdout=None, stderr=None, *, bus=None, thread=None) -> int:
    """Run argv, streaming extracted text deltas to stdout. Returns child exit code."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    flags = _STREAM_FLAGS.get(provider)
    child_argv = _insert_flags(list(argv), flags) if flags else list(argv)
    kind = _STREAM_KIND.get(provider)

    # The child's console notes (stderr) are held apart: the run log is what the reply is read
    # from, so a CLI warning written there became the first line of the assistant's turn.
    # They reach the log only when the run fails, where they are the error detail.
    held = tempfile.TemporaryFile()
    proc = subprocess.Popen(
        child_argv,
        stdout=subprocess.PIPE,
        stderr=held,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert proc.stdout is not None
    seen_parts = set()
    sender = None
    real_sender = None
    live_key = os.environ.get("SUBWAY_LIVE_KEY")
    if live_key:
        try:
            from hud_server.live_relay import Sender
            sender = Sender(live_key)
        except Exception:
            sender = None

    if thread is None:
        thread = os.environ.get("SUBWAY_MANIFEST_THREAD")
    bus_adapter = None
    if thread and kind == "partial_messages":
        try:
            bus_adapter = ClaudeStreamBusAdapter(thread=thread, bus=bus, provider=provider)
        except Exception:
            bus_adapter = None

    live_writer = None
    if thread:
        try:
            from manifest.live import LiveWriter
            live_writer = LiveWriter(
                thread=thread,
                provider=provider,
                key=live_key or f"{provider}-{thread}",
            )
        except Exception:
            live_writer = None

    def _relay(chunk: str, done: bool = False):
        for s in (sender, real_sender):
            if s is not None:
                try:
                    s.send(chunk, done=done) if done else s.send(chunk)
                except Exception:
                    pass

    try:
        for line in proc.stdout:
            raw = line.rstrip("\r\n")
            if not raw:
                continue
            if bus_adapter is not None:
                try:
                    bus_adapter.feed_line(raw)
                except Exception:
                    pass
            if live_writer is not None:
                try:
                    live_writer.feed_line(raw)
                except Exception:
                    pass
            # Map launched sid -> real conversation/thread/session id for new chats.
            try:
                rec = json.loads(raw)
            except Exception:
                rec = None
            real_id = _extract_real_session_id(rec) if isinstance(rec, dict) else None
            if real_id:
                launched_sid = os.environ.get("SUBWAY_LAUNCH_SID")
                if launched_sid and real_id != launched_sid:
                    try:
                        _record_launch_id(launched_sid, real_id)
                    except Exception:
                        pass
                    # Finals belong to the real conversation, where its own reader files them too;
                    # left on the placeholder, one reply lived in two threads.
                    if live_writer is not None and live_writer.thread == launched_sid:
                        try:
                            live_writer.retarget(real_id)
                        except Exception:
                            pass
                if live_key and real_sender is None:
                    real_live_key = f"{provider}-{real_id}"
                    if real_live_key != live_key:
                        try:
                            from hud_server.live_relay import Sender
                            real_sender = Sender(real_live_key)
                        except Exception:
                            real_sender = None
            # Try JSON extraction first.
            delta = extract_text(provider, raw)
            if delta is not None:
                # whole_parts may repeat full accumulated text; emit only unseen chunks.
                if kind == "whole_parts":
                    if delta in seen_parts:
                        continue
                    # if this is a superset of a previous part, emit the suffix
                    emitted = False
                    for prev in list(seen_parts):
                        if delta.startswith(prev) and len(delta) > len(prev):
                            piece = delta[len(prev):]
                            out.write(piece)
                            out.flush()
                            _relay(piece)
                            seen_parts.add(delta)
                            emitted = True
                            break
                    if emitted:
                        continue
                    seen_parts.add(delta)
                out.write(delta)
                out.flush()
                _relay(delta)
                continue
            # JSON but no delta (tool/usage/thinking events) -> suppress; non-JSON passes through.
            stripped = raw.lstrip()
            if stripped.startswith("{") or stripped.startswith("["):
                continue
            out.write(raw + "\n")
            out.flush()
            _relay(raw + "\n")
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        _relay("", done=True)
    rc = proc.wait()
    _release_stderr(held, err, rc)
    return rc


def _release_stderr(held, err, rc: int) -> None:
    """Pass a failed run's console notes on to the log; a clean run's stay out of the reply."""
    try:
        if rc != 0:
            held.seek(0)
            text = held.read().decode("utf-8", errors="replace")
            if text:
                err.write(text)
                err.flush()
    except Exception:
        pass
    finally:
        held.close()


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--" in args:
        sep = args.index("--")
        provider = args[sep - 1].strip() if sep >= 1 else ""
        child = args[sep + 1:]
    elif len(args) >= 2:
        provider = args[0].strip()
        child = args[1:]
    else:
        sys.stderr.write("usage: python -m transplant.stream_tee <provider> -- <cli argv...>\n")
        return 2

    if not child:
        return 0

    if provider not in _STREAM_FLAGS:
        os.execvp(child[0], child)

    return stream_child(provider, child)


if __name__ == "__main__":
    raise SystemExit(main())
