from __future__ import annotations

import datetime as _dt
import glob
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

# path -> (st_mtime_ns, st_size, parsed). Re-parsed only when the file changes.
_META_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}
_INDEX_CACHE: Dict[str, Tuple[int, int, Dict[str, Dict[str, Any]]]] = {}
_TRANSCRIPT_CACHE: Dict[str, Tuple[int, int, List[Dict[str, Any]]]] = {}

_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL | re.IGNORECASE)


def _kimi_home() -> str:
    """Return $KIMI_HOME, defaulting to ~/.kimi-code."""
    custom = os.environ.get("KIMI_HOME")
    if custom:
        return os.path.expanduser(custom)
    return os.path.expanduser(os.path.join("~", ".kimi-code"))


def _iso_from_ms(value: Any) -> str:
    try:
        if isinstance(value, bool) or value is None:
            return ""
        val = float(value)
        if val > 1e11:
            val /= 1000.0
        if val <= 0:
            return ""
        return _dt.datetime.fromtimestamp(val, tz=_dt.timezone.utc).isoformat()
    except Exception:
        return ""


def _iso_from_mtime(path: str) -> str:
    try:
        return _dt.datetime.fromtimestamp(os.path.getmtime(path), tz=_dt.timezone.utc).isoformat()
    except Exception:
        return ""


def _ts_of(rec: Dict[str, Any]) -> str:
    for key in ("time", "timestamp", "ts", "createdAt", "createdAtMs"):
        v = rec.get(key)
        if isinstance(v, str) and v.strip():
            return v
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return _iso_from_ms(v)
    return ""


def _parse_json_cached(path: str) -> Dict[str, Any]:
    try:
        st = os.stat(path)
    except OSError:
        return {}
    hit = _META_CACHE.get(path)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            parsed = json.load(f)
    except Exception:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    _META_CACHE[path] = (st.st_mtime_ns, st.st_size, parsed)
    if len(_META_CACHE) > 512:
        for stale in [p for p in list(_META_CACHE) if not os.path.exists(p)]:
            _META_CACHE.pop(stale, None)
    return parsed


def _state_files() -> List[str]:
    """Find state.json files in the documented layout, plus flat fixtures.

    Documented: <home>/sessions/wd_<slug>_<hash>/session_<uuid>/state.json
    Fixtures may point KIMI_HOME one or two levels deeper, so also accept
    <home>/*/session_*/state.json and <home>/session_*/state.json.
    """
    home = _kimi_home()
    patterns = (
        os.path.join(home, "sessions", "*", "session_*", "state.json"),
        os.path.join(home, "*", "session_*", "state.json"),
        os.path.join(home, "session_*", "state.json"),
    )
    found: List[str] = []
    seen = set()
    for pattern in patterns:
        for path in sorted(glob.glob(pattern)):
            if path not in seen:
                seen.add(path)
                found.append(path)
    return found


def _session_id(state: Dict[str, Any], session_dir: str) -> str:
    sid = str(state.get("id") or "").strip()
    if sid:
        return sid
    name = os.path.basename(session_dir.rstrip(os.sep))
    if name.startswith("session_"):
        return name[len("session_"):]
    return name


def _wire_path(session_dir: str) -> str:
    return os.path.join(session_dir, "agents", "main", "wire.jsonl")


def _index_titles() -> Dict[str, str]:
    """Read <home>/session_index.jsonl (id -> title), tolerating any shape."""
    home = _kimi_home()
    path = os.path.join(home, "session_index.jsonl")
    try:
        st = os.stat(path)
    except OSError:
        return {}
    hit = _INDEX_CACHE.get(path)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    out: Dict[str, str] = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                sid = str(rec.get("id") or rec.get("sessionId") or rec.get("session_id") or "").strip()
                title = str(rec.get("title") or rec.get("summary") or rec.get("name") or "").strip()
                if sid and title:
                    out[sid] = title
    except OSError:
        out = {}
    _INDEX_CACHE[path] = (st.st_mtime_ns, st.st_size, out)
    return out


def _content_blocks(msg: Dict[str, Any]) -> List[Any]:
    content = msg.get("content")
    if content is None:
        content = msg.get("text")
    if content is None:
        return []
    if isinstance(content, list):
        return content
    return [content]


def _args(raw: Any) -> Any:
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped[:1] in ("{", "["):
            try:
                return json.loads(stripped)
            except Exception:
                return raw
    return raw


def _tool_turn(name: str, tool_input: Any, ts: str) -> Dict[str, Any]:
    label = f"[tool {name}]"
    return {"role": "assistant", "text": label, "tool": label,
            "tool_name": name, "tool_input": _args(tool_input), "ts": ts}


def _clean_user_text(text: str) -> str:
    return _REMINDER_RE.sub("", text or "").strip()


def _tool_calls(msg: Dict[str, Any]) -> List[Any]:
    calls = msg.get("toolCalls")
    if isinstance(calls, list):
        return calls
    return []


def _parse_wire(path: str, default_ts: str = "") -> List[Dict[str, Any]]:
    turns: List[Dict[str, Any]] = []
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return []
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue  # malformed line: skip it, keep the rest
            if not isinstance(rec, dict):
                continue
            if rec.get("type") != "context.append_message":
                continue
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "")
            origin = msg.get("origin") if isinstance(msg.get("origin"), dict) else {}
            if origin.get("kind") == "injection":
                continue  # date/permission reminders are harness noise, not chat
            if role not in ("user", "assistant"):
                continue
            ts = _ts_of(rec) or default_ts
            for block in _content_blocks(msg):
                if isinstance(block, str):
                    text = _clean_user_text(block) if role == "user" else block.strip()
                    if text:
                        turns.append({"role": role, "text": text, "ts": ts})
                    continue
                if not isinstance(block, dict):
                    continue
                btype = str(block.get("type") or "")
                if btype in ("tool_use", "toolCall", "tool_call"):
                    name = str(block.get("name") or block.get("toolName") or block.get("tool") or "tool")
                    tool_input = block.get("input")
                    if tool_input is None:
                        tool_input = block.get("args", block.get("arguments"))
                    turns.append(_tool_turn(name, tool_input, ts))
                    continue
                if btype in ("tool_result", "toolResult"):
                    continue
                if btype in ("thinking", "reasoning", "thought"):
                    thought = str(block.get("text") or block.get("thinking") or "").strip()
                    if thought:
                        turns.append({"role": "assistant", "text": "", "thought": thought, "ts": ts})
                    continue
                text_raw = block.get("text")
                if not isinstance(text_raw, str):
                    inner = block.get("content")
                    text_raw = inner if isinstance(inner, str) else ""
                if not text_raw or not text_raw.strip():
                    continue
                text = _clean_user_text(text_raw) if role == "user" else text_raw.strip()
                if text:
                    turns.append({"role": role, "text": text, "ts": ts})
            for call in _tool_calls(msg):
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = str(call.get("name") or fn.get("name") or "tool")
                tool_input = call.get("input", call.get("arguments", fn.get("arguments")))
                turns.append(_tool_turn(name, tool_input, ts))
    return turns


def _parse_wire_cached(path: str, default_ts: str = "") -> List[Dict[str, Any]]:
    try:
        st = os.stat(path)
    except OSError:
        return []
    hit = _TRANSCRIPT_CACHE.get(path)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return [dict(t) for t in hit[2]]
    parsed = _parse_wire(path, default_ts)
    _TRANSCRIPT_CACHE[path] = (st.st_mtime_ns, st.st_size, parsed)
    if len(_TRANSCRIPT_CACHE) > 512:
        for stale in [p for p in list(_TRANSCRIPT_CACHE) if not os.path.exists(p)]:
            _TRANSCRIPT_CACHE.pop(stale, None)
    return [dict(t) for t in parsed]


def _first_user_text(session_dir: str) -> str:
    for turn in _parse_wire_cached(_wire_path(session_dir)):
        if turn.get("role") == "user" and str(turn.get("text") or "").strip():
            return str(turn["text"])
    return ""


def _title_for(state: Dict[str, Any], session_dir: str, sid: str) -> str:
    for key in ("title", "name", "summary", "customTitle"):
        value = state.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    indexed = _index_titles().get(sid)
    if indexed:
        return indexed
    first = _first_user_text(session_dir)
    if first:
        line = first.splitlines()[0].strip()
        if line:
            return line[:120]
    return f"Kimi Session {sid[:8]}"


def kimi_list(include_subagents: bool = False) -> List[Dict[str, Any]]:
    """List Kimi Code sessions from $KIMI_HOME/sessions/*/session_*/state.json."""
    out: List[Dict[str, Any]] = []
    for path in _state_files():
        state = _parse_json_cached(path)
        if not state:
            continue
        if state.get("archived") or state.get("isArchived") or state.get("is_archived"):
            continue
        session_dir = os.path.dirname(path)
        sid = _session_id(state, session_dir)
        if not sid:
            continue
        cwd = str(state.get("cwd") or state.get("workspace") or "")
        updated = _iso_from_ms(state.get("updatedAt") or state.get("updated_at")) or _iso_from_mtime(path)
        out.append({
            "source": "kimi",
            "id": sid,
            "title": _title_for(state, session_dir, sid),
            "project": cwd,
            "cwd": cwd,
            "updated": updated,
            "subagent": False,
        })
    out.sort(key=lambda c: str(c.get("updated") or ""), reverse=True)
    return out


def _find_session(cid: str) -> str:
    cid = str(cid or "").strip()
    if not cid:
        return ""
    if os.path.isfile(cid):
        return cid
    if os.path.isdir(cid):
        if os.path.isfile(os.path.join(cid, "state.json")) or os.path.isfile(_wire_path(cid)):
            return cid
    safe = os.path.basename(cid.rstrip(os.sep))
    if safe.startswith("session_"):
        safe = safe[len("session_"):]
    for path in _state_files():
        session_dir = os.path.dirname(path)
        state = _parse_json_cached(path)
        sid = _session_id(state, session_dir)
        name = os.path.basename(session_dir.rstrip(os.sep))
        if cid in (sid, name) or safe in (sid, name) or name == f"session_{safe}":
            return session_dir
    return ""


def kimi_read(cid: str) -> List[Dict[str, Any]]:
    """Read all turns for a Kimi Code session, in the same shape as cursor_read."""
    session = _find_session(cid)
    if not session:
        return []
    if os.path.isfile(session):
        return _parse_wire_cached(session)
    state = _parse_json_cached(os.path.join(session, "state.json"))
    default_ts = _iso_from_ms(state.get("createdAt")) or _iso_from_ms(state.get("updatedAt"))
    return _parse_wire_cached(_wire_path(session), default_ts)


def kimi_read_segments(chat: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    path = str(chat.get("path") or "")
    cid = path if path and os.path.isfile(path) else str(chat.get("id", ""))
    turns = kimi_read(cid)
    return [turns] if turns else [[]]
