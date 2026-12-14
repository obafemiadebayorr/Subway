from __future__ import annotations

import datetime as _dt
import glob
import json
import os
import re
from typing import Any, Dict, List, Tuple

# path -> (st_mtime_ns, st_size, parsed). Re-parsed only when the file changes.
_META_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}
_TRANSCRIPT_CACHE: Dict[str, Tuple[int, int, List[Dict[str, Any]]]] = {}


def _kiro_home() -> str:
    """Return $KIRO_HOME, defaulting to ~/.kiro."""
    custom = os.environ.get("KIRO_HOME")
    if custom:
        return os.path.expanduser(custom)
    return os.path.expanduser(os.path.join("~", ".kiro"))


def _iso_from_ts(value: Any) -> str:
    try:
        if isinstance(value, bool) or value is None:
            return ""
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return ""
            # ISO strings pass through; numeric strings are epoch seconds.
            if re.match(r"^\d+(\.\d+)?$", text):
                value = float(text)
            else:
                return text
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


def _one_line(s: Any, n: int = 80) -> str:
    text = re.sub(r"\s+", " ", str(s or "")).strip()
    return text if len(text) <= n else text[: max(0, n - 1)] + "…"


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


def _meta_files() -> List[str]:
    return sorted(glob.glob(os.path.join(_kiro_home(), "sessions", "cli", "*.json")))


def _id_from_path(path: str) -> str:
    return os.path.splitext(os.path.basename(path))[0]


def _transcript_path(meta_path: str) -> str:
    return os.path.splitext(meta_path)[0] + ".jsonl"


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


def _content_blocks(rec: Dict[str, Any]) -> List[Any]:
    data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
    content = data.get("content")
    if isinstance(content, list):
        return content
    if content is None:
        return []
    return [content]


def _rec_ts(rec: Dict[str, Any]) -> str:
    data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    for key in ("timestamp", "ts", "time"):
        if meta.get(key) is not None:
            return _iso_from_ts(meta.get(key))
        if data.get(key) is not None:
            return _iso_from_ts(data.get(key))
    return ""


def _parse_transcript(path: str) -> List[Dict[str, Any]]:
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
            kind = str(rec.get("kind") or "")
            role = "user" if kind in ("Prompt", "UserMessage", "user") else (
                "assistant" if kind in ("AssistantMessage", "assistant") else "")
            if not role:
                continue
            ts = _rec_ts(rec)
            for block in _content_blocks(rec):
                if isinstance(block, str):
                    if block.strip():
                        turns.append({"role": role, "text": block.strip(), "ts": ts})
                    continue
                if not isinstance(block, dict):
                    continue
                bkind = str(block.get("kind") or block.get("type") or "")
                data = block.get("data")
                if bkind in ("text", "output_text"):
                    text = data if isinstance(data, str) else (
                        data.get("text") if isinstance(data, dict) else block.get("text"))
                    if isinstance(text, str) and text.strip():
                        turns.append({"role": role, "text": text.strip(), "ts": ts})
                    continue
                if bkind in ("thinking", "reasoning", "thought"):
                    inner = data if isinstance(data, dict) else block
                    thought = str(inner.get("text") or "").strip()
                    if thought:
                        turns.append({"role": "assistant", "text": "", "thought": thought, "ts": ts})
                    continue
                if bkind in ("toolUse", "tool_use", "toolCall", "tool_call"):
                    inner = data if isinstance(data, dict) else block
                    name = str(inner.get("name") or inner.get("toolName") or "tool")
                    tool_input = inner.get("input", inner.get("args", inner.get("arguments")))
                    turns.append(_tool_turn(name, tool_input, ts))
                    continue
                # toolResult and unknown block kinds are not turns.
    return turns


def _parse_transcript_cached(path: str) -> List[Dict[str, Any]]:
    try:
        st = os.stat(path)
    except OSError:
        return []
    hit = _TRANSCRIPT_CACHE.get(path)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return [dict(t) for t in hit[2]]
    parsed = _parse_transcript(path)
    _TRANSCRIPT_CACHE[path] = (st.st_mtime_ns, st.st_size, parsed)
    if len(_TRANSCRIPT_CACHE) > 512:
        for stale in [p for p in list(_TRANSCRIPT_CACHE) if not os.path.exists(p)]:
            _TRANSCRIPT_CACHE.pop(stale, None)
    return [dict(t) for t in parsed]


def _title_for(meta: Dict[str, Any], sid: str, meta_path: str) -> str:
    title = meta.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    for turn in _parse_transcript_cached(_transcript_path(meta_path)):
        if turn.get("role") == "user" and str(turn.get("text") or "").strip():
            return _one_line(turn["text"], 80)
    return f"Kiro Session {sid[:8]}"


def _is_subagent(meta: Dict[str, Any]) -> bool:
    return str(meta.get("session_created_reason") or "").strip().lower() == "subagent"


def kiro_list(include_subagents: bool = False) -> List[Dict[str, Any]]:
    """List Kiro CLI sessions from $KIRO_HOME/sessions/cli/*.json."""
    out: List[Dict[str, Any]] = []
    for path in _meta_files():
        meta = _parse_json_cached(path)
        sid = str(meta.get("session_id") or _id_from_path(path))
        if not sid:
            continue
        subagent = _is_subagent(meta)
        if subagent and not include_subagents:
            continue
        cwd = str(meta.get("cwd") or "")
        updated = _iso_from_ts(meta.get("updated_at")) or _iso_from_mtime(path)
        out.append({
            "source": "kiro",
            "id": sid,
            "title": _title_for(meta, sid, path),
            "project": cwd,
            "cwd": cwd,
            "updated": updated,
            "subagent": subagent,
            "path": path,
        })
    out.sort(key=lambda c: str(c.get("updated") or ""), reverse=True)
    return out


def _find_meta(cid: str) -> str:
    cid = str(cid or "").strip()
    if not cid:
        return ""
    if os.path.isfile(cid):
        return cid if cid.endswith(".json") else ""
    safe = os.path.basename(cid.rstrip(os.sep))
    for path in _meta_files():
        meta = _parse_json_cached(path)
        sid = str(meta.get("session_id") or _id_from_path(path))
        if safe in (sid, _id_from_path(path)) or (sid and sid.startswith(safe)):
            return path
    return ""


def kiro_read(cid: str) -> List[Dict[str, Any]]:
    """Read all turns for a Kiro CLI session, in the same shape as cursor_read."""
    path = _find_meta(cid)
    if not path:
        return []
    return _parse_transcript_cached(_transcript_path(path))


def kiro_read_segments(chat: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    cid = str(chat.get("id", ""))
    path = str(chat.get("path") or "")
    if path and os.path.isfile(path):
        cid = path
    turns = kiro_read(cid)
    return [turns] if turns else [[]]
