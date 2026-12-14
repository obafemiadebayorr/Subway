from __future__ import annotations

import contextlib
import datetime as _dt
import glob
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

# path -> (st_mtime_ns, st_size, parsed). Re-parsed only when the file changes.
_META_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}
_TRANSCRIPT_CACHE: Dict[str, Tuple[int, int, List[Dict[str, Any]]]] = {}

_TIMESTAMP_RE = re.compile(r"<timestamp>.*?</timestamp>", re.DOTALL | re.IGNORECASE)
_USER_QUERY_RE = re.compile(r"<user_query>(.*?)</user_query>", re.DOTALL | re.IGNORECASE)


def _grok_home() -> str:
    """Return $GROK_HOME, defaulting to ~/.grok."""
    custom = os.environ.get("GROK_HOME")
    if custom:
        return os.path.expanduser(custom)
    return os.path.expanduser(os.path.join("~", ".grok"))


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
    for key in ("timestamp", "ts", "createdAtMs", "createdAt", "time"):
        v = rec.get(key)
        if isinstance(v, str) and v.strip():
            return v
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return _iso_from_ms(v)
    return ""


def _parse_meta_cached(path: str) -> Dict[str, Any]:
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


def _meta_files() -> List[str]:
    home = _grok_home()
    return sorted(glob.glob(os.path.join(home, "agent-host", "sessions", "*", "meta.json")))


def _meta_for(cid: str) -> Dict[str, Any]:
    cid = str(cid or "")
    if not cid:
        return {}
    path = os.path.join(_grok_home(), "agent-host", "sessions", cid, "meta.json")
    if os.path.isfile(path):
        return _parse_meta_cached(path)
    # Fall back to scanning meta files for a sessionId match.
    for p in _meta_files():
        meta = _parse_meta_cached(p)
        if str(meta.get("sessionId") or "") == cid or os.path.basename(os.path.dirname(p)) == cid:
            return meta
    return {}


def _is_subagent_meta(meta: Dict[str, Any]) -> bool:
    return bool(
        meta.get("subagent")
        or meta.get("isSubagent")
        or meta.get("parentSessionId")
        or meta.get("parentId")
        or meta.get("parent_session_id")
    )


def grok_list(include_subagents: bool = False) -> List[Dict[str, Any]]:
    """List Grok Build sessions from $GROK_HOME/agent-host/sessions/<id>/meta.json."""
    out: List[Dict[str, Any]] = []
    for path in _meta_files():
        meta = _parse_meta_cached(path)
        if not meta:
            continue
        if meta.get("isArchived") or meta.get("is_archived") or meta.get("archived"):
            continue
        if _is_subagent_meta(meta) and not include_subagents:
            continue
        sid = str(meta.get("sessionId") or meta.get("id") or os.path.basename(os.path.dirname(path)))
        if not sid:
            continue
        title = str(meta.get("title") or "").strip() or f"Grok Session {sid[:8]}"
        project = ""
        paths = meta.get("workspacePaths")
        if isinstance(paths, list) and paths:
            project = str(paths[0] or "")
        elif isinstance(paths, str):
            project = paths
        if not project:
            project = str(meta.get("cwd") or meta.get("project") or meta.get("workspacePath") or "")
        updated = _iso_from_ms(meta.get("updatedAtMs"))
        if not updated:
            updated = (
                _iso_from_ms(meta.get("updatedAt"))
                or (str(meta.get("updated_at")) if isinstance(meta.get("updated_at"), str) else "")
                or _iso_from_mtime(path)
            )
        out.append({
            "source": "grok",
            "id": sid,
            "title": title,
            "project": project,
            "cwd": project,
            "updated": updated,
            "subagent": _is_subagent_meta(meta),
        })
    out.sort(key=lambda c: str(c.get("updated") or ""), reverse=True)
    return out


def _user_text(raw: str) -> str:
    """User text sits inside <user_query>; strip the <timestamp> wrapper."""
    text = raw or ""
    m = _USER_QUERY_RE.search(text)
    if m:
        inner = _TIMESTAMP_RE.sub("", m.group(1))
        return inner.strip()
    text = _TIMESTAMP_RE.sub("", text)
    return text.strip()


def _args(raw: Any) -> Any:
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped[:1] in ("{", "["):
            with contextlib.suppress(Exception):
                return json.loads(stripped)
    return raw


def _tool_turn(name: str, tool_input: Any, ts: str) -> Dict[str, Any]:
    label = f"[tool {name}]"
    return {"role": "assistant", "text": label, "tool": label,
            "tool_name": name, "tool_input": _args(tool_input), "ts": ts}


def _content_blocks(rec: Dict[str, Any]) -> List[Any]:
    msg = rec.get("message")
    content: Any = None
    if isinstance(msg, dict):
        content = msg.get("content")
        if content is None:
            content = msg.get("text")
    elif isinstance(msg, str):
        content = msg
    if content is None:
        content = rec.get("content", rec.get("text"))
    if content is None:
        return []
    if isinstance(content, list):
        return content
    return [content]


def _parse_transcript(path: str, default_ts: str = "") -> List[Dict[str, Any]]:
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
                continue  # malformed line: skip it, keep the rest of the transcript
            if not isinstance(rec, dict):
                continue
            role = str(rec.get("role") or "")
            if not role and isinstance(rec.get("message"), dict):
                role = str(rec["message"].get("role") or "")
            if role not in ("user", "assistant"):
                continue
            ts = _ts_of(rec) or default_ts
            for block in _content_blocks(rec):
                if isinstance(block, str):
                    text = _user_text(block) if role == "user" else block.strip()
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
                        tool_input = block.get("args", block.get("arguments", block.get("rawInput")))
                    turns.append(_tool_turn(name, tool_input, ts))
                    continue
                if btype in ("tool_result", "toolResult"):
                    continue
                if btype in ("thinking", "thought"):
                    thought = str(block.get("text") or block.get("thinking") or "").strip()
                    if thought:
                        turns.append({"role": "assistant", "text": "", "thought": thought, "ts": ts})
                    continue
                # Text block (type "text" or untyped carrying text).
                text_raw = block.get("text")
                if not isinstance(text_raw, str):
                    # Some blocks nest the payload.
                    inner = block.get("content")
                    text_raw = inner if isinstance(inner, str) else ""
                if not text_raw or not text_raw.strip():
                    continue
                text = _user_text(text_raw) if role == "user" else text_raw.strip()
                if text:
                    turns.append({"role": role, "text": text, "ts": ts})
    return turns


def _parse_transcript_cached(path: str, default_ts: str = "") -> List[Dict[str, Any]]:
    try:
        st = os.stat(path)
    except OSError:
        return []
    hit = _TRANSCRIPT_CACHE.get(path)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        # Default ts comes from meta.json, which rarely changes for a live
        # transcript; if it does, the cached turns keep the earlier stamp.
        return [dict(t) for t in hit[2]]
    parsed = _parse_transcript(path, default_ts)
    _TRANSCRIPT_CACHE[path] = (st.st_mtime_ns, st.st_size, parsed)
    if len(_TRANSCRIPT_CACHE) > 512:
        for stale in [p for p in list(_TRANSCRIPT_CACHE) if not os.path.exists(p)]:
            _TRANSCRIPT_CACHE.pop(stale, None)
    return [dict(t) for t in parsed]


def _find_transcript(cid: str) -> str:
    cid = str(cid or "")
    if cid and os.path.isfile(cid):
        return cid
    if not cid:
        return ""
    safe = os.path.basename(cid)
    home = _grok_home()
    patterns = (
        os.path.join(home, "agent-host", "projects", "*", "agent-transcripts", safe, f"{safe}.jsonl"),
        os.path.join(home, "agent-host", "projects", "*", "agent-transcripts", safe, "*.jsonl"),
    )
    for pattern in patterns:
        hits = sorted(glob.glob(pattern))
        if hits:
            return hits[0]
    return ""


def grok_read(cid: str) -> List[Dict[str, Any]]:
    """Read all turns for a Grok Build session, in the same shape as cursor_read."""
    path = _find_transcript(cid)
    if not path:
        return []
    meta = _meta_for(str(cid)) if not os.path.isfile(str(cid or "")) else {}
    default_ts = _iso_from_ms(meta.get("createdAtMs")) or _iso_from_ms(meta.get("updatedAtMs"))
    return _parse_transcript_cached(path, default_ts)


def grok_read_segments(chat: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    cid = str(chat.get("path") or "") if os.path.isfile(str(chat.get("path") or "")) else str(chat.get("id", ""))
    turns = grok_read(cid)
    return [turns] if turns else [[]]
