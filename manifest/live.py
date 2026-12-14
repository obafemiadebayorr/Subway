"""First-hand live Manifest writer for runs Subway starts.

A provider child process calls ``LiveWriter.feed_line`` for every stdout line.
Text / thinking / tool-input deltas are streamed to the HUD over the loopback
UDP relay; finished provider records are converted to ManifestEvents with the
provider readers and appended to the Manifest once, deduplicated by id.

Provider-specific mapping lives here, not in transplant/.
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Iterable, Mapping, Optional

from manifest.envelope import ManifestEvent, make_envelope
from manifest.live_marker import mark_live_fed
from manifest.store import append_event, has_event_id

KIND_TEXT = "text"
KIND_THINKING = "thinking"
KIND_TOOL_INPUT = "tool_input"

# (event_id, text, kind)
Delta = tuple[str, str, str]

_MAX_LINE = 64 * 1024
_CHUNK = 64 * 1024


# ---------------------------------------------------------------------------
# Resilient partial-JSON field extraction for live tool-call arguments.
#
# Provider tool-call arguments stream in as JSON fragments (e.g. Claude
# `input_json_delta.partial_json`).  While a tool call is still streaming the
# accumulated fragment is usually NOT valid JSON: strings may be unterminated,
# keys may be half-written, and closing braces may not have arrived yet.  This
# extractor scans the raw fragment and recovers complete-or-partial scalar
# values for the fields the HUD needs to render a live tool card / diff, without
# requiring the document to be valid JSON.
# ---------------------------------------------------------------------------

# Canonical field -> accepted aliases in provider JSON.
_PARTIAL_ARG_ALIASES: dict[str, tuple[str, ...]] = {
    "path": ("path", "file_path", "filePath", "file", "filename", "target_file", "absolute_path"),
    "old_string": ("old_string", "old_str", "old", "Target", "target", "oldText", "old_text", "search"),
    "new_string": ("new_string", "new_str", "new", "Replacement", "replacement", "newText", "new_text", "replace"),
    "content": ("content", "Content", "contents", "text", "body", "new_content"),
    "command": ("command", "CommandLine", "command_line", "cmd", "script", "shell"),
}

# Scalar (string/number/bool/null) keys we accept anywhere in the fragment.
def _unescape_json_string(s: str) -> str:
    """Decode JSON string escapes in `s`, tolerating a truncated escape at the end."""
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        i += 1
        if i >= n:
            break  # dangling backslash at end of fragment
        e = s[i]
        i += 1
        if e == "n":
            out.append("\n")
        elif e == "t":
            out.append("\t")
        elif e == "r":
            out.append("\r")
        elif e == "b":
            out.append("\b")
        elif e == "f":
            out.append("\f")
        elif e == "/":
            out.append("/")
        elif e == "\\":
            out.append("\\")
        elif e == '"':
            out.append('"')
        elif e == "u":
            hexs = s[i:i + 4]
            if len(hexs) == 4 and all(ch in "0123456789abcdefABCDEF" for ch in hexs):
                try:
                    out.append(chr(int(hexs, 16)))
                    i += 4
                except Exception:
                    out.append("u" + hexs)
                    i += 4
            else:
                # truncated \uXXXX at end of fragment: keep what we have
                out.append("u" + hexs)
                i += len(hexs)
        else:
            out.append(e)
    return "".join(out)


def _scan_json_string_value(raw: str, start: int) -> tuple[str, bool]:
    """Read a JSON string value starting at `start` (the opening quote index).

    Returns (value, terminated).  `terminated` is False when the string runs off
    the end of the fragment without a closing quote; the partial value is still
    returned.  Escapes are decoded; a truncated trailing escape is dropped.
    """
    i = start + 1
    n = len(raw)
    buf: list[str] = []
    while i < n:
        c = raw[i]
        if c == '"':
            return _unescape_json_string("".join(buf)), True
        if c == "\\":
            # keep escape sequence verbatim; unescape at the end.  A dangling
            # backslash at end-of-fragment is dropped.
            if i + 1 < n:
                buf.append(raw[i])
                buf.append(raw[i + 1])
                i += 2
                continue
            break
        buf.append(c)
        i += 1
    return _unescape_json_string("".join(buf)), False


def _find_field_value(raw: str, key: str) -> Optional[tuple[str, bool]]:
    """Find `"key": <value>` in raw JSON fragment; return (value, terminated) or None.

    Only string scalar values are extracted.  The key itself must be complete.
    """
    needle = json.dumps(key)
    pos = 0
    n = len(raw)
    while True:
        idx = raw.find(needle, pos)
        if idx < 0:
            return None
        # ensure `needle` is a key (next non-space char after it is ':')
        j = idx + len(needle)
        while j < n and raw[j] in " \t\r\n":
            j += 1
        if j < n and raw[j] == ":":
            k = j + 1
            while k < n and raw[k] in " \t\r\n":
                k += 1
            if k < n and raw[k] == '"':
                return _scan_json_string_value(raw, k)
            return None  # value present but not a string scalar (yet)
        pos = idx + len(needle)


def extract_partial_tool_args(raw_json_fragment: Any) -> dict:
    """Resiliently extract tool-call argument fields from an incomplete JSON fragment.

    `raw_json_fragment` may be a partial / unclosed JSON string, truncated
    mid-key, mid-value, or mid-escape.  Never raises.  Returns a dict with any
    subset of canonical keys ``path``, ``old_string``, ``new_string``,
    ``content``, ``command``; original alias keys are also preserved.  String
    values that are still streaming are returned with whatever prefix has
    arrived so far.  Aliases map onto canonical keys when the canonical key is
    absent.
    """
    out: dict = {}
    if raw_json_fragment is None:
        return out
    if isinstance(raw_json_fragment, (bytes, bytearray)):
        raw = bytes(raw_json_fragment).decode("utf-8", "replace")
    elif isinstance(raw_json_fragment, str):
        raw = raw_json_fragment
    elif isinstance(raw_json_fragment, Mapping):
        # Already-parsed args: normalize aliases onto canonical keys.
        src = raw_json_fragment
        for canonical, aliases in _PARTIAL_ARG_ALIASES.items():
            for a in aliases:
                v = src.get(a)
                if isinstance(v, str) and v != "" and canonical not in out:
                    out[canonical] = v
                elif isinstance(v, str) and v != "":
                    out.setdefault(a, v)
        return out
    else:
        raw = str(raw_json_fragment)

    if not raw:
        return out

    # First try a full parse; fall back to fragment scanning.
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, Mapping):
            return extract_partial_tool_args(parsed)
    except Exception:
        pass

    for canonical, aliases in _PARTIAL_ARG_ALIASES.items():
        for alias in aliases:
            found = _find_field_value(raw, alias)
            if found is None:
                continue
            value, _terminated = found
            if value == "" and not _terminated:
                # empty/unclosed string: still record canonical key as present-but-empty
                out.setdefault(canonical, "")
            else:
                out[canonical] = value
            # preserve original alias key too
            if alias != canonical:
                out[alias] = value
            break  # first matching alias wins for canonical key
    return out


def _json_line(line: Any) -> Optional[dict]:
    """Parse a stdout line. Malformed lines are skipped."""
    try:
        if line is None:
            return None
        if isinstance(line, (bytes, bytearray)):
            line = bytes(line).decode("utf-8", "replace")
        if not isinstance(line, str):
            line = str(line)
        s = line.strip()
        if not s:
            return None
        # Lines over 64 KB are chunked for relay; still try to parse whole line.
        rec = json.loads(s)
        if isinstance(rec, dict):
            return rec
        return None
    except Exception:
        return None


def _event_id(ev: Any) -> str:
    if isinstance(ev, ManifestEvent):
        return str(ev.id or "")
    if isinstance(ev, Mapping):
        v = ev.get("id")
        return str(v) if v is not None else ""
    return ""


def _norm_kind(kind: str) -> str:
    k = (kind or KIND_TEXT).lower()
    if k in (KIND_TEXT, KIND_THINKING, KIND_TOOL_INPUT):
        return k
    if k in ("thinking", "thinking_delta"):
        return KIND_THINKING
    if k in ("tool_input", "tool_use", "tool_call", "input_json_delta", "toolcall_delta", "tool_call_delta", "tool_execution", "bash_execution"):
        return KIND_TOOL_INPUT
    return KIND_TEXT


def _chunks(text: str, size: int = _CHUNK) -> list[str]:
    if size < 1:
        size = _CHUNK
    if not text:
        return [""]
    # chunk on UTF-8 byte boundaries; relay decodes with replace.
    data = text.encode("utf-8", "replace")
    out: list[str] = []
    for i in range(0, len(data), size):
        out.append(data[i:i + size].decode("utf-8", "replace"))
    return out or [""]


# Reader final ids are not knowable while a stream is still arriving (the
# readers add a block/part suffix, or use the record uuid).  Adapters record
# the id they used for each streamed delta here; when the final commits, the
# writer sends a replace frame so the HUD can drop the now-stale partial.
_KIND_TO_BLOCK = {
    KIND_TEXT: ("text",),
    KIND_THINKING: ("thinking",),
    KIND_TOOL_INPUT: ("tool_call", "tool_result"),
}


def _link_deltas_to_finals(
    pending: Iterable[tuple[str, str]], finals: Iterable[Any]
) -> dict[str, str]:
    """Map streamed delta ids to the reader ids of the events that replace them."""
    by_type: dict[str, list[str]] = {}
    by_call: dict[str, str] = {}
    all_ids: list[str] = []
    for ev in finals or []:
        ev_id = _event_id(ev)
        if not ev_id:
            continue
        all_ids.append(ev_id)
        blk = ev.block if isinstance(ev, ManifestEvent) else ev.get("block")
        if not isinstance(blk, Mapping):
            continue
        bt = str(blk.get("type") or "")
        if bt:
            by_type.setdefault(bt, []).append(ev_id)
        cid = blk.get("call_id") or blk.get("tool_call_id")
        if isinstance(cid, str) and cid:
            by_call.setdefault(cid, ev_id)
    out: dict[str, str] = {}
    for delta_id, kind in pending or []:
        if not delta_id or delta_id in out:
            continue
        final_id = by_call.get(delta_id, "")
        if not final_id:
            for bt in _KIND_TO_BLOCK.get(kind, ()):
                for candidate in by_type.get(bt, []):
                    if candidate != delta_id:
                        final_id = candidate
                        break
                if final_id:
                    break
        if not final_id and len(all_ids) == 1 and all_ids[0] != delta_id:
            final_id = all_ids[0]
        if final_id and final_id != delta_id:
            out[str(delta_id)] = final_id
    return out


# ---------------------------------------------------------------------------
# Claude adapter
# ---------------------------------------------------------------------------

_CLAUDE_INIT_SC_MEMO: dict[str, tuple[str, ...]] = {}


class _ClaudeAdapter:
    def __init__(self, thread: str, provider: str) -> None:
        self.thread = thread
        self.provider = provider
        self.session_id = ""
        self.message_id = ""
        self._blocks: dict[int, dict] = {}
        self._delta_ids: dict[int, str] = {}
        self.replacements: dict[str, str] = {}
        self.tool_names: dict[str, str] = {}
        self._line_index = 0

    def feed_line(self, line: str) -> tuple[list[Delta], list[ManifestEvent]]:
        rec = _json_line(line)
        if rec is None:
            return [], []
        self._line_index += 1
        self.replacements = {}
        t = rec.get("type")

        if t == "system" and rec.get("subtype") == "init":
            sid = rec.get("session_id") or rec.get("sessionId")
            if isinstance(sid, str) and sid:
                self.session_id = sid
            sc = rec.get("chat.slash_commands")
            if isinstance(sc, list) and sc:
                try:
                    import chat.slash_commands as slash_commands

                    prov = slash_commands.CLAUDE
                    names = tuple(
                        str(x).strip().lstrip("/")
                        for x in sc
                        if isinstance(x, str) and str(x).strip()
                    )
                    if names and _CLAUDE_INIT_SC_MEMO.get(prov) != names:
                        slash_commands.learn(prov, list(sc))
                        _CLAUDE_INIT_SC_MEMO[prov] = names
                except Exception:
                    pass
            return [], []

        if t == "stream_event":
            ev = rec.get("event") or {}
            if not isinstance(ev, Mapping):
                return [], []
            et = ev.get("type")
            if et == "message_start":
                msg = ev.get("message") or {}
                if isinstance(msg, Mapping):
                    mid = msg.get("id")
                    if isinstance(mid, str) and mid:
                        self.message_id = mid
                self._blocks.clear()
                self._delta_ids.clear()
                self.tool_names.clear()
                return [], []
            if et == "content_block_start":
                idx = ev.get("index")
                block = ev.get("content_block") or {}
                if isinstance(idx, int) and isinstance(block, Mapping):
                    self._blocks[idx] = dict(block)
                    # remember tool name for partial tool_call streaming
                    name = block.get("name") or block.get("tool_name") or block.get("tool") or block.get("toolName")
                    if isinstance(name, str) and name:
                        keys = []
                        tid = block.get("id") or block.get("tool_use_id") or block.get("call_id")
                        if isinstance(tid, str) and tid:
                            keys.append(tid)
                        msg = self.message_id or self.session_id or "stream"
                        keys.append(f"{msg}:{idx}")
                        keys.append(str(idx))
                        for k in keys:
                            self.tool_names[k] = name
                return [], []
            if et == "content_block_delta":
                idx = ev.get("index")
                delta = ev.get("delta") or {}
                if not isinstance(delta, Mapping):
                    return [], []
                dt = delta.get("type")
                kind: Optional[str] = None
                text = ""
                if dt == "text_delta":
                    kind = KIND_TEXT
                    text = delta.get("text") or ""
                elif dt == "thinking_delta":
                    kind = KIND_THINKING
                    text = delta.get("thinking") or delta.get("text") or ""
                elif dt == "input_json_delta":
                    kind = KIND_TOOL_INPUT
                    text = delta.get("partial_json") or ""
                else:
                    return [], []
                if not isinstance(text, str) or text == "":
                    return [], []
                event_id = self._delta_event_id(ev, idx, dt)
                if isinstance(idx, int):
                    self._delta_ids[idx] = event_id
                return [(event_id, text, kind or KIND_TEXT)], []
            return [], []

        if t in ("assistant", "user"):
            sid = rec.get("session_id") or rec.get("sessionId")
            if isinstance(sid, str) and sid:
                self.session_id = sid
            session_id = self.session_id
            try:
                from manifest.readers.claude import record_to_events
                finals = record_to_events(
                    rec,
                    thread=self.thread,
                    provider=self.provider,
                    session_id=session_id,
                    line_index=self._line_index,
                )
            except Exception:
                finals = []
            finals = list(finals)
            if t == "assistant":
                # Claude reader ids are "<uuid>-<part>"; match part -> delta id.
                for ev in finals:
                    ev_id = _event_id(ev)
                    try:
                        part = int(ev_id.rsplit("-", 1)[1])
                    except Exception:
                        continue
                    delta_id = self._delta_ids.get(part)
                    if delta_id and delta_id != ev_id:
                        self.replacements[delta_id] = ev_id
            return [], finals

        return [], []

    def _delta_event_id(self, ev: Mapping, idx: Any, dt: Any) -> str:
        block = self._blocks.get(idx, {}) if isinstance(idx, int) else {}
        if dt == "input_json_delta":
            tid = block.get("id") or block.get("tool_use_id") or block.get("call_id")
            if isinstance(tid, str) and tid:
                return tid
            msg = self.message_id or self.session_id or "stream"
            return f"{msg}:{idx}" if idx is not None else msg
        msg = self.message_id or self.session_id or "stream"
        if idx is not None:
            return f"{msg}:{idx}"
        return msg


# ---------------------------------------------------------------------------
# Pi adapter (wrap PiRpcBusAdapter)
# ---------------------------------------------------------------------------

class _CaptureBus:
    """Minimal LiveBus that captures partials/finals instead of publishing."""

    def __init__(self) -> None:
        self.partials: list[tuple[str, dict]] = []
        self.finals: list[dict] = []

    def publish_partial(self, thread: str, event_id: str, payload: dict) -> None:
        self.partials.append((str(event_id), dict(payload)))

    def publish_final(self, thread: str, payload: dict) -> None:
        self.finals.append(dict(payload))


def _pi_kind(payload: Mapping) -> str:
    bt = str(payload.get("block_type") or payload.get("type") or KIND_TEXT)
    return _norm_kind(bt)


class _PiAdapter:
    def __init__(self, thread: str, provider: str) -> None:
        self.thread = thread
        self.provider = provider
        self._adapter: Any = None
        self._pending: list[tuple[str, str]] = []
        self.replacements: dict[str, str] = {}
        self._line_index = 0

    def _ensure(self) -> Any:
        if self._adapter is None:
            from manifest.live_pi import PiRpcBusAdapter
            self._adapter = PiRpcBusAdapter(thread=self.thread, bus=_CaptureBus(), provider=self.provider)
        return self._adapter

    def feed_line(self, line: str) -> tuple[list[Delta], list[ManifestEvent]]:
        rec = _json_line(line)
        if rec is None:
            return [], []
        self._line_index += 1
        self.replacements = {}
        adapter = self._ensure()
        bus: _CaptureBus = adapter.bus  # type: ignore[assignment]
        bus.partials.clear()
        bus.finals.clear()
        try:
            result = adapter.feed_line(line)
        except Exception:
            result = None

        deltas: list[Delta] = []
        for event_id, payload in bus.partials:
            text = payload.get("text")
            if not isinstance(text, str) or text == "":
                continue
            kind = _pi_kind(payload)
            if kind not in (KIND_TEXT, KIND_THINKING, KIND_TOOL_INPUT):
                kind = KIND_TEXT
            deltas.append((str(event_id), text, kind))
            if (str(event_id), kind) not in self._pending:
                self._pending.append((str(event_id), kind))
                if len(self._pending) > 256:
                    self._pending.pop(0)

        finals: list[ManifestEvent] = []
        rec_type = rec.get("type")
        event_id = ""
        if isinstance(result, Mapping):
            v = result.get("id")
            event_id = str(v) if v is not None else ""
        event_id = event_id or (rec.get("id") or rec.get("messageId") or rec.get("message_id") or "")

        try:
            from manifest.readers.pi import record_to_events

            if rec_type == "message":
                finals = list(record_to_events(
                    rec, thread=self.thread, provider=self.provider, line_index=self._line_index,
                ))
            elif rec_type == "message_end":
                msg = rec.get("message") or {}
                if isinstance(msg, Mapping):
                    msg = dict(msg)
                    msg.setdefault("id", event_id or rec.get("id") or "")
                    msg.setdefault("role", msg.get("role") or "assistant")
                    finals = list(record_to_events(
                        {"type": "message", "id": event_id or rec.get("id") or msg.get("id") or f"line-{self._line_index}", "message": msg},
                        thread=self.thread, provider=self.provider, line_index=self._line_index,
                    ))
            elif rec_type in ("session", "custom_message", "model_change", "thinking_level_change", "compaction", "summary"):
                finals = list(record_to_events(
                    rec, thread=self.thread, provider=self.provider, line_index=self._line_index,
                ))
            elif rec_type == "tool_execution_end":
                tid = rec.get("toolCallId") or rec.get("tool_call_id") or rec.get("id") or event_id or f"line-{self._line_index}"
                result_out = rec.get("result")
                if isinstance(result_out, Mapping):
                    result_out = result_out.get("content", result_out)
                finals = [make_envelope(
                    id=f"{tid}:0",
                    thread=self.thread,
                    provider=self.provider,
                    role="assistant",
                    block={
                        "type": "tool_result",
                        "call_id": rec.get("toolCallId") or rec.get("tool_call_id") or tid,
                        "tool": rec.get("toolName") or rec.get("tool_name") or rec.get("name"),
                        "ok": not bool(rec.get("isError") or rec.get("is_error") or rec.get("error")),
                        "output": result_out,
                    },
                    origin="native",
                    validate=True,
                )]
        except Exception:
            finals = list(finals)

        if finals:
            self.replacements = _link_deltas_to_finals(self._pending, finals)
            self._pending.clear()
        return deltas, finals


# ---------------------------------------------------------------------------
# Copilot adapter
# ---------------------------------------------------------------------------

class _CopilotAdapter:
    def __init__(self, thread: str, provider: str) -> None:
        self.thread = thread
        self.provider = provider
        self._pending: list[tuple[str, str]] = []
        self.replacements: dict[str, str] = {}
        self._line_index = 0

    def feed_line(self, line: str) -> tuple[list[Delta], list[ManifestEvent]]:
        rec = _json_line(line)
        if rec is None:
            return [], []
        self._line_index += 1
        self.replacements = {}
        t = str(rec.get("type") or "")
        data = rec.get("data")
        if not isinstance(data, Mapping):
            data = {}
        deltas: list[Delta] = []

        if t == "assistant.message_delta":
            mid = data.get("messageId") or data.get("message_id") or rec.get("messageId") or "message"
            content = data.get("deltaContent") or data.get("delta_content") or data.get("content") or ""
            if isinstance(content, str) and content:
                deltas.append((str(mid), content, KIND_TEXT))
                if (str(mid), KIND_TEXT) not in self._pending:
                    self._pending.append((str(mid), KIND_TEXT))
                    if len(self._pending) > 256:
                        self._pending.pop(0)
        elif t == "assistant.tool_call_delta":
            tcid = data.get("toolCallId") or data.get("tool_call_id") or rec.get("toolCallId") or "tool"
            content = data.get("inputDelta") or data.get("input_delta") or data.get("delta") or ""
            if isinstance(content, str) and content:
                deltas.append((str(tcid), content, KIND_TOOL_INPUT))
                if (str(tcid), KIND_TOOL_INPUT) not in self._pending:
                    self._pending.append((str(tcid), KIND_TOOL_INPUT))
                    if len(self._pending) > 256:
                        self._pending.pop(0)

        finals: list[ManifestEvent] = []
        if t in ("user.message", "assistant.message", "tool.execution_start", "tool.execution_complete", "result"):
            try:
                from manifest.readers.copilot import event_to_events
                rec2 = dict(rec)
                if not rec2.get("id"):
                    rec2["id"] = (
                        data.get("messageId")
                        or data.get("message_id")
                        or data.get("toolCallId")
                        or data.get("tool_call_id")
                        or rec2.get("id")
                        or ""
                    )
                finals = list(event_to_events(
                    rec2, thread=self.thread, provider=self.provider, line_index=self._line_index,
                ))
            except Exception:
                finals = []

        if finals:
            self.replacements = _link_deltas_to_finals(self._pending, finals)
            self._pending.clear()
        return deltas, finals


# ---------------------------------------------------------------------------
# Shared turn accumulator for stream-json providers without a reader per line
# ---------------------------------------------------------------------------

def _live_event(thread: str, provider: str, block: dict, *, ev_id: str, role: str, model: str = "") -> Optional[ManifestEvent]:
    try:
        return make_envelope(thread=thread, provider=provider, block=block, id=ev_id,
                             origin="native", role=role, model=model, validate=True)
    except Exception:
        return None


class _TurnAdapter:
    """Accumulate streamed text/thinking per turn; tools finalize on completion."""

    def __init__(self, thread: str, provider: str) -> None:
        self.thread = thread
        self.provider = provider
        self.session_id = ""
        self.model = ""
        self.replacements: dict[str, str] = {}
        self._run = uuid.uuid4().hex[:8]
        self._turn = 0
        self._last_text = ""  # text of the most recent committed turn, to drop result echoes
        self._text: dict[str, list[str]] = {KIND_TEXT: [], KIND_THINKING: []}
        self._pending: list[tuple[str, str]] = []
        self._tools: dict[str, dict] = {}

    def _tid(self) -> str:
        return self.thread or self.session_id or "live"

    def _delta_id(self, kind: str) -> str:
        return f"{self.provider}-live-{self._run}-{self._turn}-{kind}"

    def _push(self, kind: str, text: Any, deltas: list) -> None:
        if not isinstance(text, str) or not text:
            return
        did = self._delta_id(kind)
        self._text[kind].append(text)
        deltas.append((did, text, kind))
        if (did, kind) not in self._pending:
            self._pending.append((did, kind))

    def _tool_delta(self, call_id: str, args: Any, deltas: list) -> None:
        if not call_id or call_id in self._tools:
            return
        self._tools[call_id] = {}
        s = args if isinstance(args, str) else json.dumps(args or {}, default=str)[:_CHUNK]
        if s:
            deltas.append((call_id, s, KIND_TOOL_INPUT))
            self._pending.append((call_id, KIND_TOOL_INPUT))

    def _tool_finals(self, call_id: str, tool: str, args: Any, ok: bool, output: Any) -> list:
        if not isinstance(args, dict):
            args = {} if args in (None, "") else {"value": args}
        base = f"{self._tid()}:{self._run}:{call_id}"
        out = []
        for ev in (
            _live_event(self._tid(), self.provider, {"type": "tool_call", "call_id": call_id, "tool": tool or "tool",
                        "origin_tool": "native", "args": args}, ev_id=f"{base}:call", role="assistant", model=self.model),
            _live_event(self._tid(), self.provider, {"type": "tool_result", "call_id": call_id, "tool": tool or "tool",
                        "ok": bool(ok), "output": output, "exit_code": None}, ev_id=f"{base}:result", role="system", model=self.model),
        ):
            if ev is not None:
                out.append(ev)
        self._tools.pop(call_id, None)
        return out

    def _end_turn(self, fallback_text: str = "") -> list:
        finals = []
        base = f"{self._tid()}:{self._run}:t{self._turn}"
        thinking = "".join(self._text[KIND_THINKING])
        if thinking.strip():
            ev = _live_event(self._tid(), self.provider, {"type": "thinking", "kind": "text", "text": thinking,
                             "signature": None, "duration_ms": None, "model": self.model},
                             ev_id=f"{base}:thinking", role="assistant", model=self.model)
            if ev is not None:
                finals.append(ev)
        text = "".join(self._text[KIND_TEXT]) or (fallback_text or "")
        if text.strip():
            ev = _live_event(self._tid(), self.provider, {"type": "text", "text": text, "format": "markdown"},
                             ev_id=f"{base}:text", role="assistant", model=self.model)
            if ev is not None:
                finals.append(ev)
            self._last_text = text
        self._text = {KIND_TEXT: [], KIND_THINKING: []}
        self._turn += 1
        return finals

    def _finish(self, finals: list) -> list:
        if finals:
            self.replacements = _link_deltas_to_finals(self._pending, finals)
            done = set(self.replacements)
            self._pending = [p for p in self._pending if p[0] not in done]
        return finals


class _AntigravityAdapter(_TurnAdapter):
    """agy CLI stream-json: init / step_update / result."""

    def feed_line(self, line: str) -> tuple[list[Delta], list[ManifestEvent]]:
        rec = _json_line(line)
        if rec is None:
            return [], []
        self.replacements = {}
        deltas: list[Delta] = []
        finals: list = []
        ev = rec.get("event")
        if ev == "init":
            self.session_id = str(rec.get("conversation_id") or self.session_id or "")
            init = rec.get("init") if isinstance(rec.get("init"), Mapping) else {}
            self.model = str(init.get("model") or self.model or "")
        elif ev == "step_update":
            st = rec.get("step_update") if isinstance(rec.get("step_update"), Mapping) else {}
            if not self.session_id:
                self.session_id = str(st.get("conversation_id") or "")
            stype, state = st.get("step_type"), st.get("state")
            if stype == "agent_response":
                self._push(KIND_THINKING, st.get("thinking_delta"), deltas)
                self._push(KIND_TEXT, st.get("text_delta"), deltas)
                if state == "DONE":
                    finals = self._end_turn()
            elif stype == "tool":
                call_id = f"step-{st.get('step_index', len(self._tools))}"
                tinfo = st.get("tool_info") if isinstance(st.get("tool_info"), Mapping) else {}
                params = tinfo.get("parameters") if isinstance(tinfo.get("parameters"), Mapping) else {}
                tname = str(st.get("tool_name") or tinfo.get("name") or "").strip()
                if state == "ACTIVE":
                    payload = dict(params) if params else {}
                    if tname and "tool" not in payload:
                        payload["tool"] = tname
                    self._tool_delta(call_id, payload, deltas)
                elif state in ("DONE", "ERROR"):
                    out = st.get("output") or st.get("result") or st.get("error") or ""
                    finals = self._tool_finals(call_id, tname, params or {}, state == "DONE", out)
        elif ev == "result":
            res = rec.get("result") if isinstance(rec.get("result"), Mapping) else {}
            if not self.session_id:
                self.session_id = str(res.get("conversation_id") or "")
            resp = str(res.get("response") or "")
            buffered = bool(self._text[KIND_TEXT] or self._text[KIND_THINKING])
            # A result that only echoes the turn already streamed+committed must
            # not re-commit it (that duplicates the text in the transcript). Emit
            # only when there is buffered text, or the response is genuinely new.
            if buffered or (resp.strip() and resp != self._last_text):
                finals = self._end_turn(fallback_text=resp)
        return deltas, self._finish(finals)


class _AcpAdapter(_TurnAdapter):
    """ACP JSON-RPC (OpenCode/local workers): session/update chunks, tool calls, prompt replies."""

    def feed_line(self, line: str) -> tuple[list[Delta], list[ManifestEvent]]:
        rec = _json_line(line)
        if rec is None:
            return [], []
        self.replacements = {}
        deltas: list[Delta] = []
        finals: list = []
        res = rec.get("result") if isinstance(rec.get("result"), Mapping) else None
        if res is not None and res.get("sessionId") and not self.session_id:
            self.session_id = str(res.get("sessionId"))
        if rec.get("method") == "session/update":
            params = rec.get("params") if isinstance(rec.get("params"), Mapping) else {}
            if params.get("sessionId") and not self.session_id:
                self.session_id = str(params.get("sessionId"))
            up = params.get("update") if isinstance(params.get("update"), Mapping) else {}
            kind = up.get("sessionUpdate")
            if kind in ("agent_message_chunk", "agent_thought_chunk"):
                c = up.get("content")
                text = up.get("text") or (c if isinstance(c, str) else (c or {}).get("text") if isinstance(c, Mapping) else "")
                self._push(KIND_TEXT if kind == "agent_message_chunk" else KIND_THINKING, text, deltas)
            elif kind in ("tool_call", "tool_call_update"):
                tc = up.get("toolCall") if isinstance(up.get("toolCall"), Mapping) else up
                call_id = str(tc.get("toolCallId") or tc.get("id") or "")
                if call_id:
                    raw = tc.get("rawInput") if tc.get("rawInput") is not None else tc.get("input")
                    if raw is not None:
                        self._tools.setdefault(call_id, {})
                        self._tools[call_id]["args"] = raw
                    title = tc.get("title") or tc.get("name") or tc.get("kind")
                    if title:
                        self._tools.setdefault(call_id, {})
                        self._tools[call_id]["tool"] = str(title)
                    status = str(tc.get("status") or "")
                    if kind == "tool_call" and status not in ("completed", "failed"):
                        info = self._tools.pop(call_id, {})
                        self._tool_delta(call_id, info.get("args") or {}, deltas)
                        self._tools[call_id] = info
                    if status in ("completed", "failed"):
                        info = self._tools.get(call_id, {})
                        out = tc.get("rawOutput") if tc.get("rawOutput") is not None else tc.get("content")
                        finals = self._tool_finals(call_id, info.get("tool", ""), info.get("args") or {}, status == "completed", out)
            elif kind == "available_commands_update":
                prov = getattr(self, "provider", None) or getattr(self, "source", None)
                avail = up.get("availableCommands")
                if prov and isinstance(avail, list) and avail:
                    try:
                        import chat.slash_commands as slash_commands
                        slash_commands.learn(prov, avail)
                    except Exception:
                        pass
        elif res is not None and res.get("stopReason"):
            finals = self._end_turn()
        else:
            # Handle `opencode run --format json` events (step_start, text, reasoning, tool_use, step_finish, error).
            sid = rec.get("sessionID") or rec.get("session_id")
            if sid and not self.session_id:
                self.session_id = str(sid)
            ev_type = str(rec.get("type") or "")
            part = rec.get("part") if isinstance(rec.get("part"), Mapping) else {}
            if ev_type == "text":
                txt = part.get("text") if isinstance(part.get("text"), str) else rec.get("text")
                if isinstance(txt, str) and txt:
                    self._push(KIND_TEXT, txt, deltas)
            elif ev_type in ("reasoning", "thinking"):
                txt = part.get("text") if isinstance(part.get("text"), str) else rec.get("text")
                if isinstance(txt, str) and txt:
                    self._push(KIND_THINKING, txt, deltas)
            elif ev_type == "tool_use":
                call_id = str(part.get("callID") or part.get("id") or "")
                tname = str(part.get("tool") or part.get("name") or "")
                state = part.get("state") if isinstance(part.get("state"), Mapping) else {}
                status = str(state.get("status") or "")
                args = state.get("input") if isinstance(state.get("input"), Mapping) else {}
                if call_id and status in ("completed", "error", "failed"):
                    out = state.get("output") if state.get("output") is not None else state.get("error")
                    finals = self._tool_finals(call_id, tname, args, status == "completed", out)
            elif ev_type == "step_finish":
                finals = self._end_turn()
            elif ev_type == "error":
                err = rec.get("error")
                msg = (err.get("message") if isinstance(err, Mapping) else str(err or "")) or str(rec.get("message") or "")
                if msg:
                    self._push(KIND_TEXT, f"[error] {msg}", deltas)
                finals = self._end_turn()
        return deltas, self._finish(finals)


# ---------------------------------------------------------------------------
# Unknown provider
# ---------------------------------------------------------------------------

class _ToolCallEventsAdapter(_TurnAdapter):
    """stream-json with top-level tool_call / thinking events (Cursor agent CLI):
    system/init, assistant (partial text chunks carry timestamp_ms; the final full copy does not),
    thinking delta/completed, tool_call started/completed ({"<name>ToolCall": {"args", "result"}}),
    result (the whole answer)."""

    @staticmethod
    def _tool_parts(rec: Mapping) -> tuple[str, Any, Any]:
        tc = rec.get("tool_call") if isinstance(rec.get("tool_call"), Mapping) else {}
        for key, body in tc.items():
            if isinstance(body, Mapping):
                name = key[:-8] if key.endswith("ToolCall") else key
                return name, body.get("args") or {}, body.get("result")
        return "tool", {}, None

    def feed_line(self, line: str) -> tuple[list[Delta], list[ManifestEvent]]:
        rec = _json_line(line)
        if rec is None:
            return [], []
        self.replacements = {}
        deltas: list[Delta] = []
        finals: list = []
        t = rec.get("type")
        if rec.get("session_id") and not self.session_id:
            self.session_id = str(rec["session_id"])
        if t == "system":
            self.model = str(rec.get("model") or self.model or "")
        elif t == "assistant" and "timestamp_ms" in rec:
            parts = (rec.get("message") or {}).get("content") or []
            self._push(KIND_TEXT, "".join(p.get("text", "") for p in parts
                                          if isinstance(p, Mapping) and p.get("type") == "text"), deltas)
        elif t == "thinking" and rec.get("subtype") == "delta":
            self._push(KIND_THINKING, rec.get("text"), deltas)
        elif t == "tool_call":
            call_id = str(rec.get("call_id") or f"call-{len(self._tools)}")
            name, args, result = self._tool_parts(rec)
            if rec.get("subtype") == "started":
                self._tool_delta(call_id, args, deltas)
            elif rec.get("subtype") == "completed":
                res = result if isinstance(result, Mapping) else {}
                ok = "error" not in res and "failure" not in res
                out = res.get("success") if "success" in res else (res.get("error") or res.get("failure") or result or "")
                finals = self._tool_finals(call_id, name, args, ok, out)
        elif t == "result":
            whole = rec.get("result") if isinstance(rec.get("result"), str) else ""
            if whole:
                self._text[KIND_TEXT] = [whole]  # the whole answer beats the chunks if both arrived
            if self._text[KIND_TEXT] or self._text[KIND_THINKING]:
                finals = self._end_turn()
        return deltas, self._finish(finals)


class _ItemEventsAdapter(_TurnAdapter):
    """JSONL item events (thread/turn/item lifecycle): item.started/updated/completed
    with item.type agent_message | reasoning | command_execution | file_change |
    mcp_tool_call | web_search | todo_list, plus turn.completed/failed/error."""

    _TOOL_TYPES = {"command_execution", "file_change", "mcp_tool_call", "web_search"}

    def __init__(self, thread: str, provider: str) -> None:
        super().__init__(thread, provider)
        self._seen_text: dict[str, str] = {}

    @staticmethod
    def _item(rec: Mapping) -> dict:
        item = rec.get("item")
        return dict(item) if isinstance(item, Mapping) else {}

    @staticmethod
    def _call_id(item: Mapping) -> str:
        for k in ("id", "item_id", "call_id"):
            v = item.get(k)
            if isinstance(v, str) and v:
                return v
        return ""

    @staticmethod
    def _item_text(item: Mapping) -> str:
        for k in ("text", "content"):
            v = item.get(k)
            if isinstance(v, str):
                return v
        return ""

    def _tool_name_args(self, item_type: str, item: Mapping) -> tuple[str, Any]:
        if item_type == "command_execution":
            return "commandExecution", {"command": item.get("command"), "cwd": item.get("cwd")}
        if item_type == "file_change":
            args = {k: item.get(k) for k in ("changes", "status", "path", "diff") if item.get(k) is not None}
            return "fileChange", args
        if item_type == "mcp_tool_call":
            name = item.get("name") or item.get("tool") or "mcpToolCall"
            args = item.get("arguments") if item.get("arguments") is not None else item.get("args") or {}
            return str(name), args
        if item_type == "web_search":
            name = item.get("name") or item.get("tool") or "webSearch"
            args = item.get("arguments") if item.get("arguments") is not None else item.get("args") or {}
            if not args:
                args = {k: item.get(k) for k in ("query", "search_query") if item.get(k) is not None}
            return str(name), args
        return str(item_type or "tool"), {}

    @staticmethod
    def _tool_output(item: Mapping) -> Any:
        for k in ("aggregated_output", "aggregatedOutput", "output", "result", "error"):
            v = item.get(k)
            if v is not None and v != "":
                return v
        return ""

    @staticmethod
    def _tool_ok(item: Mapping) -> bool:
        status = str(item.get("status") or "").lower()
        if status in ("failed", "error"):
            return False
        if item.get("error") is not None and item.get("error") != "":
            return False
        ec = item.get("exit_code")
        if ec is None:
            ec = item.get("exitCode")
        if ec is not None and ec != 0:
            return False
        return True

    def _push_text_delta(self, kind: str, item: Mapping, deltas: list) -> None:
        call_id = self._call_id(item)
        text = self._item_text(item)
        key = f"{kind}:{call_id or self._turn}"
        prev = self._seen_text.get(key, "")
        if not isinstance(text, str):
            return
        if text.startswith(prev):
            delta = text[len(prev):]
        else:
            delta = text
        self._seen_text[key] = text
        if delta:
            self._push(kind, delta, deltas)

    def feed_line(self, line: str) -> tuple[list[Delta], list[ManifestEvent]]:
        rec = _json_line(line)
        if rec is None:
            return [], []
        self.replacements = {}
        deltas: list[Delta] = []
        finals: list = []
        t = rec.get("type")
        if t == "thread.started":
            tid = rec.get("thread_id") or rec.get("threadId")
            if isinstance(tid, str) and tid and not self.session_id:
                self.session_id = tid
            return [], []
        if t in ("turn.started",):
            return [], []
        if t in ("turn.completed", "turn.failed", "error"):
            if self._text[KIND_TEXT] or self._text[KIND_THINKING]:
                finals = self._end_turn()
            return deltas, self._finish(finals)
        if t not in ("item.started", "item.updated", "item.completed"):
            return [], []
        item = self._item(rec)
        item_type = str(item.get("type") or "")
        call_id = self._call_id(item) or f"item-{len(self._tools)}"
        if item_type == "agent_message":
            if t in ("item.started", "item.updated"):
                self._push_text_delta(KIND_TEXT, item, deltas)
            elif t == "item.completed":
                text = self._item_text(item)
                if isinstance(text, str) and text:
                    self._text[KIND_TEXT] = [text]
        elif item_type == "reasoning":
            if t in ("item.started", "item.updated"):
                self._push_text_delta(KIND_THINKING, item, deltas)
            elif t == "item.completed":
                text = self._item_text(item)
                if isinstance(text, str) and text:
                    self._text[KIND_THINKING] = [text]
        elif item_type in self._TOOL_TYPES:
            name, args = self._tool_name_args(item_type, item)
            if t == "item.started":
                self._tool_delta(call_id, args, deltas)
                info = self._tools.get(call_id, {})
                info["tool"] = name
                info["args"] = args
                self._tools[call_id] = info
            elif t == "item.updated":
                info = self._tools.get(call_id, {})
                if info:
                    info["args"] = args
                    info["tool"] = name
                    self._tools[call_id] = info
            elif t == "item.completed":
                info = self._tools.pop(call_id, {})
                tool = info.get("tool") or name
                tool_args = args if args != {} else info.get("args") or {}
                finals = self._tool_finals(call_id, tool, tool_args, self._tool_ok(item), self._tool_output(item))
        return deltas, self._finish(finals)


class _NullAdapter:
    replacements: dict[str, str] = {}

    def feed_line(self, line: str) -> tuple[list[Delta], list[ManifestEvent]]:
        return [], []


_PROVIDER_ADAPTERS = {
    "claude": _ClaudeAdapter,
    "pi": _PiAdapter,
    "copilot": _CopilotAdapter,
    "antigravity": _AntigravityAdapter,
    "opencode": _AcpAdapter,
    "local": _AcpAdapter,
}

# Providers whose stream shape is named in transplant/provider_data.json ("live_adapter"),
# so a new CLI with a known shape needs a data entry, not code.
_SHAPE_ADAPTERS = {
    "tool_call_events": _ToolCallEventsAdapter,
    "item_events": _ItemEventsAdapter,
}


def _shape_adapter(provider: str) -> Any:
    try:
        import os
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "transplant", "provider_data.json")
        with open(path, encoding="utf-8") as fh:
            shape = (json.load(fh).get("live_adapter") or {}).get(provider, "")
    except Exception:
        return None
    return _SHAPE_ADAPTERS.get(shape)


# ---------------------------------------------------------------------------
# LiveWriter
# ---------------------------------------------------------------------------

class LiveWriter:
    """Stream live deltas to the HUD and write finished Manifest entries once."""

    def __init__(self, thread: str, provider: str = "claude", key: str = "") -> None:
        self.thread = str(thread)
        self.provider = str(provider or "claude")
        self.key = str(key or self.thread)
        self._adapter = self._make_adapter(self.provider)
        self._sender: Any = None
        # Per-tool-call accumulated raw JSON + recovered partial args.
        self._tool_stream: dict[str, dict] = {}
        self.partial_tool_calls: list[dict] = []

    def _make_adapter(self, provider: str) -> Any:
        cls = _PROVIDER_ADAPTERS.get(str(provider).lower()) or _shape_adapter(str(provider).lower())
        if cls is None:
            return _NullAdapter()
        return cls(self.thread, self.provider)

    def retarget(self, thread: str) -> None:
        """Write finals into *thread* from now on (a new chat's real id replaced its launch
        placeholder). The relay key is kept: the HUD is still listening on it."""
        thread = str(thread or "")
        if not thread or thread == self.thread:
            return
        old_thread = self.thread
        self.thread = thread
        inner = getattr(self._adapter, "_adapter", None)  # wrappers that build a bus adapter lazily
        for obj in (self._adapter, inner):
            if obj is not None and hasattr(obj, "thread"):
                obj.thread = thread
        # Carry over any Turn-1 HUD user prompt written to the launch placeholder so immediate
        # cross-provider handoffs on the real thread see the user's opening message.
        if old_thread:
            try:
                from manifest.store import append_event, read_events
                bdir = getattr(self, "_base_dir", None)
                for ev in read_events(old_thread, base_dir=bdir):
                    if getattr(ev, "origin", "") == "hud" and getattr(ev, "role", "") == "user":
                        append_event(thread, ev, base_dir=bdir)
            except Exception:
                pass

    def _sender_obj(self) -> Any:
        if self._sender is None:
            try:
                from hud_server.live_relay import Sender
                self._sender = Sender(self.key)
            except Exception:
                self._sender = False
        return self._sender or None

    def delta(self, event_id: str, text: str, kind: str) -> None:
        """Send a relay frame for a text/thinking/tool-input delta."""
        if text is None:
            text = ""
        if not isinstance(text, str):
            text = str(text)
        k = _norm_kind(kind)
        # Live tool-call streaming: accumulate raw JSON fragments per tool call
        # id and emit partial `tool_call` SSE events with extracted args.  This
        # is independent of the UDP relay (works with no HUD attached).
        if k == KIND_TOOL_INPUT:
            try:
                self._emit_partial_tool_call(str(event_id), text)
            except Exception:
                pass
        sender = self._sender_obj()
        if sender is None:
            return
        # Lines over 64 KB are chunked.
        for piece in _chunks(text, _CHUNK):
            frame = {
                "d": piece,
                "e": False,
                "t": self.thread,
                "i": str(event_id),
                "x": k,
            }
            try:
                sender.send_frame(frame)
            except Exception:
                # UDP frames can drop; only deltas may be lost.
                return

    def _tool_name(self, event_id: str) -> str:
        names = getattr(self._adapter, "tool_names", None)
        if isinstance(names, Mapping):
            v = names.get(event_id)
            if isinstance(v, str) and v:
                return v
        # other adapters expose per-call tool info under different names
        for attr in ("_tools", "tools", "tool_names_by_call", "tool_names"):
            m = getattr(self._adapter, attr, None)
            if isinstance(m, Mapping):
                rec = m.get(event_id)
                if isinstance(rec, str) and rec:
                    return rec
                if isinstance(rec, Mapping):
                    name = rec.get("tool") or rec.get("name") or rec.get("tool_name") or rec.get("toolName")
                    if isinstance(name, str) and name:
                        return name
        return ""

    def _emit_partial_tool_call(self, event_id: str, fragment: str) -> dict:
        """Accumulate a raw JSON tool-input fragment and emit a partial `tool_call`.

        Produces `{type: "tool_call", id, tool, args_partial, input, streaming: True}`.
        """
        st = self._tool_stream.setdefault(event_id, {"raw": "", "tool": ""})
        st["raw"] += fragment or ""
        if not st["tool"]:
            st["tool"] = self._tool_name(event_id)
        args_partial = extract_partial_tool_args(st["raw"])
        tool = st["tool"] or "tool"
        event = {
            "event": "tool_call",
            "type": "tool_call",
            "kind": "tool_call",
            "id": event_id,
            "tool": tool,
            "args_partial": args_partial,
            "input": args_partial,
            "streaming": True,
            "partial": True,
            "raw_input": st["raw"],
            "thread": self.thread,
        }
        self.partial_tool_calls.append(event)
        # Emit as SSE `tool_call` partial through the manifest broker.
        try:
            from manifest.sse import get_default_broker
            get_default_broker().publish(self.thread, event)
        except Exception:
            pass
        return event

    def commit(
        self,
        events: Iterable[Any],
        *,
        replacements: Optional[Mapping[str, str]] = None,
    ) -> None:
        """Append each event whose id is not yet in the store, then notify.

        ``replacements`` maps a streamed delta id to the reader id of the
        final that supersedes it.  The relay publishes these as replace
        frames so the HUD drops the stale partial instead of showing both.
        """
        if events is None:
            events = []
        saw_native = False
        last_written = None
        for ev in events:
            ev_id = _event_id(ev)
            if not ev_id:
                continue
            ev_origin = getattr(ev, "origin", None) if not isinstance(ev, dict) else ev.get("origin")
            if str(ev_origin or "native") == "native":
                saw_native = True
            try:
                if has_event_id(self.thread, ev_id):
                    continue
            except Exception:
                pass
            try:
                written = append_event(self.thread, ev)
                if written is not None:
                    last_written = written
            except Exception:
                # HUD down means finals still land; but a store failure shouldn't crash.
                continue
        if last_written is not None and self.thread:
            try:
                from manifest import state as _mstate
                _mstate.update_state(self.thread, last_written)
            except Exception:
                pass
        if saw_native and self.thread:
            # First-hand coverage: only mark live-fed when real native stream events
            # were committed — never for one-off [SUBWAY SYSTEM] notices or HUD cards,
            # which otherwise blind the file watcher to IDE .db/.jsonl updates.
            try:
                mark_live_fed(self.thread, source=self.provider)
            except Exception:
                pass
        sender = self._sender_obj()
        if sender is not None:
            # Tell the HUD which partial ids are obsolete before the notice
            # replays the committed finals.  The existing text path is untouched.
            for delta_id, final_id in (replacements or {}).items():
                if not delta_id or not final_id or str(delta_id) == str(final_id):
                    continue
                try:
                    sender.send_frame({
                        "r": str(final_id),
                        "i": str(delta_id),
                        "t": self.thread,
                        "d": "",
                    })
                except Exception:
                    pass
            try:
                sender.send_frame({"c": self.thread, "d": "", "e": False})
            except Exception:
                pass

    def feed_line(self, line: Any) -> tuple[list[Delta], list[ManifestEvent]]:
        """Parse one provider stdout line; stream deltas; commit finals once."""
        try:
            deltas, finals = self._adapter.feed_line(line)
        except Exception:
            return [], []
        if not self.thread:  # no thread given: adopt the run's own session id from the stream (workers)
            sid = str(getattr(self._adapter, "session_id", "") or "")
            if not sid:
                return [], []
            self.thread = self._adapter.thread = sid
        deltas = list(deltas or [])
        finals = list(finals or [])
        replacements = dict(getattr(self._adapter, "replacements", {}) or {})
        for event_id, text, kind in deltas:
            try:
                self.delta(str(event_id), text, kind)
            except Exception:
                pass
        if finals:
            self.commit(finals, replacements=replacements)
        return deltas, finals


# Re-export chunk helper for callers/tests.
def chunk_text(text: str, size: int = _CHUNK) -> list[str]:
    return _chunks(text, size)


__all__ = ["LiveWriter", "KIND_TEXT", "KIND_THINKING", "KIND_TOOL_INPUT", "chunk_text", "extract_partial_tool_args"]
