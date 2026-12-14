from __future__ import annotations

import contextlib
import datetime as _dt
import glob
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

# User-role messages Codex injects itself (same prefixes forks_store.codex skips):
# they are context, not things the human typed, so they never become turns/titles.
_INJECTED = ("<environment_context>", "<user_instructions>", "<permissions",
             "<skills", "# AGENTS.md", "<developer_instructions>")

# path -> (st_mtime_ns, st_size, parsed). Re-parsed only when the file changes.
_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}


def _codex_home() -> str:
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def _one_line(s: Any, n: int = 80) -> str:
    text = re.sub(r"\s+", " ", str(s or "")).strip()
    return text if len(text) <= n else text[: max(0, n - 1)] + "…"


def _iso_from_mtime(path: str) -> str:
    try:
        return _dt.datetime.fromtimestamp(os.path.getmtime(path), tz=_dt.timezone.utc).isoformat()
    except Exception:
        return ""


def _ts_of(rec: Dict[str, Any]) -> str:
    v = rec.get("timestamp")
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        try:
            val = float(v)
            if val > 1e11:
                val /= 1000.0
            return _dt.datetime.fromtimestamp(val, tz=_dt.timezone.utc).isoformat()
        except Exception:
            return ""
    return ""


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, str):
                if block.strip():
                    parts.append(block.strip())
            elif isinstance(block, dict):
                t = block.get("text")
                if isinstance(t, str) and t.strip():
                    parts.append(t.strip())
        return "\n".join(parts).strip()
    if isinstance(content, dict):
        t = content.get("text")
        return t.strip() if isinstance(t, str) else ""
    return ""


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


def _id_from_filename(path: str) -> str:
    stem = os.path.splitext(os.path.basename(path))[0]
    m = re.match(r"rollout-\d{4}-\d{2}-\d{2}T[\d:\-.]+-(.+)$", stem)
    if m:
        return m.group(1)
    return stem[len("rollout-"):] if stem.startswith("rollout-") else stem


def _rollout_files() -> List[str]:
    home = _codex_home()
    found = set(glob.glob(os.path.join(home, "sessions", "*", "*", "*", "rollout-*.jsonl")))
    found.update(glob.glob(os.path.join(home, "sessions", "**", "rollout-*.jsonl"), recursive=True))
    return sorted(found)


def _parse_file(path: str) -> Dict[str, Any]:
    """Parse one rollout JSONL. Malformed lines are skipped, never fatal."""
    sid = ""
    cwd = ""
    subagent = False
    turns: List[Dict[str, Any]] = []
    event_turns: List[Dict[str, Any]] = []  # event_msg fallback, used only if no response_item turns

    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return {"id": _id_from_filename(path), "cwd": "", "title": "", "turns": [], "subagent": False}

    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue  # malformed line: skip it, keep the rest of the rollout
            if not isinstance(rec, dict):
                continue
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            ts = _ts_of(rec)
            rtype = rec.get("type")

            if rtype == "session_meta":
                sid = str(payload.get("id") or sid)
                cwd = str(payload.get("cwd") or cwd)
                if (payload.get("agent_role") or payload.get("agent_nickname")
                        or payload.get("parent_thread_id")
                        or payload.get("thread_source") == "subagent"
                        or payload.get("source") == "subagent"):
                    subagent = True
                continue
            if rtype == "turn_context":
                cwd = cwd or str(payload.get("cwd") or "")
                continue

            if rtype == "response_item" and payload:
                ptype = payload.get("type")
                if ptype == "message":
                    role = str(payload.get("role") or "")
                    text = _content_text(payload.get("content"))
                    if not text:
                        continue
                    if role == "user":
                        if text.lstrip().startswith(_INJECTED):
                            continue
                        turns.append({"role": "user", "text": text, "ts": ts})
                    elif role == "assistant":
                        turns.append({"role": "assistant", "text": text, "ts": ts})
                    continue
                if ptype == "reasoning":
                    text = _content_text(payload.get("summary")) or _content_text(payload.get("content"))
                    if text:
                        turns.append({"role": "assistant", "text": "", "thought": text, "ts": ts})
                    continue
                if ptype in ("function_call", "custom_tool_call"):
                    name = str(payload.get("name") or "tool")
                    turns.append(_tool_turn(name, payload.get("arguments", payload.get("input")), ts))
                    continue
                if ptype == "web_search_call":
                    turns.append(_tool_turn("web_search", payload.get("action"), ts))
                    continue
                if isinstance(ptype, str) and ptype.endswith("_call") and payload.get("name"):
                    turns.append(_tool_turn(str(payload["name"]),
                                            payload.get("arguments", payload.get("input", payload.get("args"))), ts))
                    continue
                continue  # *_output and everything else: not a turn

            if rtype == "event_msg" and payload:
                etype = payload.get("type")
                if etype in ("user_message", "userMessage"):
                    text = _content_text(payload.get("message", payload.get("text")))
                    if text and not text.lstrip().startswith(_INJECTED):
                        event_turns.append({"role": "user", "text": text, "ts": ts})
                elif etype in ("agent_message", "agentMessage"):
                    text = _content_text(payload.get("message", payload.get("text")))
                    if text:
                        event_turns.append({"role": "assistant", "text": text, "ts": ts})
                elif etype == "agent_reasoning":
                    text = _content_text(payload.get("text"))
                    if text:
                        event_turns.append({"role": "assistant", "text": "", "thought": text, "ts": ts})
                elif etype in ("exec_command_begin", "mcp_tool_call_begin"):
                    name = str(payload.get("name") or ("shell" if etype == "exec_command_begin" else "tool"))
                    event_turns.append(_tool_turn(name, payload.get("command", payload.get("arguments")), ts))
                continue

    if not turns:
        turns = event_turns
    if not sid:
        sid = _id_from_filename(path)
    title = ""
    for turn in turns:
        if turn.get("role") == "user" and (turn.get("text") or "").strip():
            title = _one_line(turn["text"], 80)
            break
    if not title:
        title = f"Codex Session {sid[:8]}" if sid else "Codex Session"
    return {"id": sid, "cwd": cwd, "title": title, "turns": turns, "subagent": subagent}


def _parse_cached(path: str) -> Dict[str, Any]:
    try:
        st = os.stat(path)
    except OSError:
        return _parse_file(path)
    hit = _CACHE.get(path)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    parsed = _parse_file(path)
    parsed["path"] = path
    parsed["updated"] = _iso_from_mtime(path)
    _CACHE[path] = (st.st_mtime_ns, st.st_size, parsed)
    if len(_CACHE) > 512:
        for stale in [p for p in list(_CACHE) if not os.path.exists(p)]:
            _CACHE.pop(stale, None)
    return parsed


def codex_list(include_subagents: bool = False) -> List[Dict[str, Any]]:
    """List Codex sessions from $CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl."""
    out: List[Dict[str, Any]] = []
    for path in _rollout_files():
        parsed = _parse_cached(path)
        sid = str(parsed.get("id") or "")
        if not sid:
            continue
        if parsed.get("subagent") and not include_subagents:
            continue
        cwd = str(parsed.get("cwd") or "")
        out.append({
            "source": "codex",
            "id": sid,
            "title": parsed.get("title") or f"Codex Session {sid[:8]}",
            "project": cwd,
            "cwd": cwd,
            "updated": parsed.get("updated") or _iso_from_mtime(path),
            "subagent": bool(parsed.get("subagent")),
            "path": path,
        })
    out.sort(key=lambda c: str(c.get("updated") or ""), reverse=True)
    return out


def _find_file(cid: str) -> str:
    cid = str(cid or "")
    if cid and os.path.isfile(cid):
        return cid
    if not cid:
        return ""
    home = _codex_home()
    for pattern in (f"rollout-*-{cid}.jsonl", f"rollout-*{cid}*.jsonl"):
        hits = sorted(glob.glob(os.path.join(home, "sessions", "**", pattern), recursive=True))
        if hits:
            return hits[0]
    # Fall back to the session_meta id (filename may not carry it verbatim).
    prefix_hits = []
    for path in _rollout_files():
        sid = str(_parse_cached(path).get("id") or "")
        if sid == cid:
            return path
        if sid and (sid.startswith(cid) or cid.startswith(sid)):
            prefix_hits.append(path)
    return prefix_hits[0] if len(prefix_hits) == 1 else ""


def codex_read(cid: str) -> List[Dict[str, Any]]:
    """Read all turns for a Codex session, in the same shape as cursor_read."""
    path = _find_file(cid)
    if not path:
        return []
    return [dict(t) for t in _parse_cached(path).get("turns") or []]


def codex_read_segments(chat: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    cid = str(chat.get("path") or "") if os.path.isfile(str(chat.get("path") or "")) else str(chat.get("id", ""))
    turns = codex_read(cid)
    return [turns] if turns else [[]]
