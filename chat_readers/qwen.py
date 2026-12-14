from __future__ import annotations

import datetime as _dt
import glob
import json
import os
import re
from typing import Any, Dict, List, Tuple

# path -> (st_mtime_ns, st_size, parsed). Re-parsed only when the file changes.
_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}

# User-role records Qwen injects itself: context, never a turn or a title.
_INJECTED = ("<environment_context>", "<user_instructions>", "<permissions",
             "<skills", "# AGENTS.md", "<developer_instructions>")

_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL | re.IGNORECASE)


def _qwen_home() -> str:
    """Return $QWEN_HOME, defaulting to ~/.qwen."""
    custom = os.environ.get("QWEN_HOME")
    if custom:
        return os.path.expanduser(custom)
    return os.path.expanduser(os.path.join("~", ".qwen"))


def _iso_from_mtime(path: str) -> str:
    try:
        return _dt.datetime.fromtimestamp(os.path.getmtime(path), tz=_dt.timezone.utc).isoformat()
    except Exception:
        return ""


def _ts_of(rec: Dict[str, Any]) -> str:
    value = rec.get("timestamp")
    if isinstance(value, str) and value.strip():
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            val = float(value)
            if val > 1e11:
                val /= 1000.0
            return _dt.datetime.fromtimestamp(val, tz=_dt.timezone.utc).isoformat()
        except Exception:
            return ""
    return ""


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


def _decode_project_dir(name: str) -> str:
    """Best-effort cwd from the encoded project folder name (path with '/' -> '-')."""
    if not name:
        return ""
    if name.startswith("-"):
        return "/" + name[1:].replace("-", "/")
    return name.replace("-", "/")


def _session_files() -> List[str]:
    """Find Qwen chat transcripts in the documented layout, plus flat fixtures.

    Documented: <home>/projects/<encoded-cwd>/chats/<sessionId>.jsonl
    Fixtures may point QWEN_HOME one or two levels deeper, so also accept
    <home>/*/chats/*.jsonl and <home>/chats/*.jsonl.
    """
    home = _qwen_home()
    patterns = (
        os.path.join(home, "projects", "*", "chats", "*.jsonl"),
        os.path.join(home, "*", "chats", "*.jsonl"),
        os.path.join(home, "chats", "*.jsonl"),
        os.path.join(home, "*.jsonl"),
    )
    found: List[str] = []
    seen = set()
    for pattern in patterns:
        for path in sorted(glob.glob(pattern)):
            if path.endswith(".runtime.json"):
                continue
            if path not in seen:
                seen.add(path)
                found.append(path)
    return found


def _parse_file(path: str) -> Dict[str, Any]:
    """Parse one Qwen JSONL transcript. Malformed lines are skipped, never fatal."""
    sid = ""
    cwd = ""
    turns: List[Dict[str, Any]] = []
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return {"id": os.path.splitext(os.path.basename(path))[0], "cwd": "",
                "title": "", "turns": []}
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
            sid = str(rec.get("sessionId") or sid)
            cwd = str(rec.get("cwd") or cwd)
            rtype = rec.get("type")
            if rtype not in ("user", "assistant", "message"):
                continue
            ts = _ts_of(rec)
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else rec
            role = str(msg.get("role") or (rtype if rtype in ("user", "assistant") else ""))
            if role not in ("user", "assistant"):
                continue
            for block in _content_blocks(msg):
                if isinstance(block, str):
                    text = _clean_user_text(block) if role == "user" else block.strip()
                    if text and not (role == "user" and text.lstrip().startswith(_INJECTED)):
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
                if not text:
                    continue
                if role == "user" and text.lstrip().startswith(_INJECTED):
                    continue
                turns.append({"role": role, "text": text, "ts": ts})
    if not sid:
        sid = os.path.splitext(os.path.basename(path))[0]
    if not cwd:
        parent = os.path.basename(os.path.dirname(os.path.dirname(path)))
        cwd = _decode_project_dir(parent)
    title = ""
    for turn in turns:
        if turn.get("role") == "user" and str(turn.get("text") or "").strip():
            title = " ".join(str(turn["text"]).split())[:120]
            break
    if not title:
        title = f"Qwen Session {sid[:8]}" if sid else "Qwen Session"
    return {"id": sid, "cwd": cwd, "title": title, "turns": turns, "path": path}


def _parse_cached(path: str) -> Dict[str, Any]:
    try:
        st = os.stat(path)
    except OSError:
        return _parse_file(path)
    hit = _CACHE.get(path)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    parsed = _parse_file(path)
    parsed["updated"] = _iso_from_mtime(path)
    _CACHE[path] = (st.st_mtime_ns, st.st_size, parsed)
    if len(_CACHE) > 512:
        for stale in [p for p in list(_CACHE) if not os.path.exists(p)]:
            _CACHE.pop(stale, None)
    return parsed


def qwen_list(include_subagents: bool = False) -> List[Dict[str, Any]]:
    """List Qwen Code sessions from $QWEN_HOME/projects/*/chats/*.jsonl."""
    out: List[Dict[str, Any]] = []
    for path in _session_files():
        parsed = _parse_cached(path)
        sid = str(parsed.get("id") or "")
        if not sid:
            continue
        cwd = str(parsed.get("cwd") or "")
        out.append({
            "source": "qwen",
            "id": sid,
            "title": parsed.get("title") or f"Qwen Session {sid[:8]}",
            "project": cwd,
            "cwd": cwd,
            "updated": parsed.get("updated") or _iso_from_mtime(path),
            "subagent": False,
            "path": path,
        })
    out.sort(key=lambda c: str(c.get("updated") or ""), reverse=True)
    return out


def _find_file(cid: str) -> str:
    cid = str(cid or "").strip()
    if not cid:
        return ""
    if os.path.isfile(cid):
        return cid
    if os.path.isdir(cid):
        hits = sorted(glob.glob(os.path.join(cid, "chats", "*.jsonl"))) or sorted(glob.glob(os.path.join(cid, "*.jsonl")))
        return hits[0] if hits else ""
    safe = os.path.basename(cid.rstrip(os.sep))
    if safe.endswith(".jsonl"):
        safe = safe[: -len(".jsonl")]
    prefix_hits = []
    for path in _session_files():
        stem = os.path.splitext(os.path.basename(path))[0]
        if stem == safe:
            return path
        parsed = _parse_cached(path)
        sid = str(parsed.get("id") or "")
        if sid == safe:
            return path
        if sid and (sid.startswith(safe) or safe.startswith(sid)):
            prefix_hits.append(path)
    return prefix_hits[0] if len(prefix_hits) == 1 else ""


def qwen_read(cid: str) -> List[Dict[str, Any]]:
    """Read all turns for a Qwen Code session, in the same shape as cursor_read."""
    path = _find_file(cid)
    if not path:
        return []
    return [dict(t) for t in _parse_cached(path).get("turns") or []]


def qwen_read_segments(chat: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    path = str(chat.get("path") or "")
    cid = path if path and os.path.isfile(path) else str(chat.get("id", ""))
    turns = qwen_read(cid)
    return [turns] if turns else [[]]
