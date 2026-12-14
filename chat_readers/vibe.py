from __future__ import annotations

import datetime as _dt
import glob
import json
import os
from typing import Any, Dict, List, Tuple

# path -> (st_mtime_ns, st_size, parsed). Re-parsed only when the file changes.
_META_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}
_JOURNAL_CACHE: Dict[str, Tuple[int, int, List[Dict[str, Any]]]] = {}


def _vibe_home() -> str:
    """Return $VIBE_HOME, defaulting to ~/.vibe."""
    custom = os.environ.get("VIBE_HOME")
    if custom:
        return os.path.expanduser(custom)
    return os.path.expanduser(os.path.join("~", ".vibe"))


def _sessions_dir() -> str:
    """Sessions live under logs/session/unified; a bare VIBE_HOME (tests) is used as-is."""
    home = _vibe_home()
    unified = os.path.join(home, "logs", "session", "unified")
    return unified if os.path.isdir(unified) else home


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


def _session_dirs() -> List[str]:
    root = _sessions_dir()
    out: List[str] = []
    for path in sorted(glob.glob(os.path.join(root, "*"))):
        if os.path.isdir(path) and (
            os.path.isfile(os.path.join(path, "meta.json"))
            or os.path.isfile(os.path.join(path, "listing-summary.json"))
        ):
            out.append(path)
    return out


def _session_dir(cid: str) -> str:
    cid = str(cid or "")
    if not cid:
        return ""
    if os.path.isdir(cid):
        return cid
    path = os.path.join(_sessions_dir(), cid)
    if os.path.isdir(path):
        return path
    for d in _session_dirs():
        if os.path.basename(d) == cid:
            return d
    return ""


def _summary(session_dir: str) -> Dict[str, Any]:
    summary = _parse_json_cached(os.path.join(session_dir, "listing-summary.json"))
    entry = summary.get("entry")
    return entry if isinstance(entry, dict) else {}


def _is_subagent(meta: Dict[str, Any], entry: Dict[str, Any]) -> bool:
    identity = entry.get("identity")
    kind = str(identity.get("kind") or "") if isinstance(identity, dict) else ""
    return bool(meta.get("parent_session_id") or meta.get("spawned_by_session_id") or (kind and kind != "root"))


def vibe_list(include_subagents: bool = False) -> List[Dict[str, Any]]:
    """List Mistral Vibe sessions from $VIBE_HOME/logs/session/unified/<id>/."""
    out: List[Dict[str, Any]] = []
    for session_dir in _session_dirs():
        meta = _parse_json_cached(os.path.join(session_dir, "meta.json"))
        entry = _summary(session_dir)
        if not meta and not entry:
            continue
        if meta.get("archived_at"):
            continue
        subagent = _is_subagent(meta, entry)
        if subagent and not include_subagents:
            continue
        sid = str(meta.get("session_id") or entry.get("session_id") or os.path.basename(session_dir))
        if not sid:
            continue
        sess = entry.get("session") if isinstance(entry.get("session"), dict) else {}
        metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        env = meta.get("environment") if isinstance(meta.get("environment"), dict) else {}
        title = str(meta.get("title") or sess.get("title") or "").strip()
        if not title:
            title = str(sess.get("preview") or "").strip() or f"Vibe Session {sid[:8]}"
        project = str(
            env.get("working_directory")
            or meta.get("origin_directory")
            or metadata.get("cwd")
            or ""
        )
        updated = (
            str(meta.get("end_time") or "")
            or str(meta.get("bumped_at") or "")
            or _iso_from_ms(sess.get("updatedAt"))
            or _iso_from_mtime(session_dir)
        )
        out.append({
            "source": "vibe",
            "id": sid,
            "title": title,
            "project": project,
            "cwd": project,
            "updated": updated,
            "subagent": subagent,
        })
    out.sort(key=lambda c: str(c.get("updated") or ""), reverse=True)
    return out


def _entry_turns(entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    role = str(entry.get("role") or "")
    if role not in ("user", "assistant"):
        return []
    ts = _iso_from_ms(entry.get("createdAt") or entry.get("updatedAt"))
    content = entry.get("content")
    blocks = content if isinstance(content, list) else ([content] if content is not None else [])
    turns: List[Dict[str, Any]] = []
    for block in blocks:
        if isinstance(block, str):
            text = block.strip()
            if text:
                turns.append({"role": role, "text": text, "ts": ts})
            continue
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "")
        text = block.get("text")
        if btype in ("tool_use", "tool_call", "toolCall"):
            name = str(block.get("name") or block.get("toolName") or "tool")
            label = f"[tool {name}]"
            turns.append({"role": "assistant", "text": label, "tool": label,
                          "tool_name": name, "tool_input": block.get("input"), "ts": ts})
            continue
        if btype in ("tool_result", "toolResult"):
            continue
        if isinstance(text, str) and text.strip():
            turns.append({"role": role, "text": text.strip(), "ts": ts})
        elif btype in ("thinking", "thought"):
            thought = str(block.get("thinking") or "").strip()
            if thought:
                turns.append({"role": "assistant", "text": "", "thought": thought, "ts": ts})
    return turns


def _parse_journal(path: str) -> List[Dict[str, Any]]:
    try:
        st = os.stat(path)
    except OSError:
        return []
    hit = _JOURNAL_CACHE.get(path)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return [dict(t) for t in hit[2]]
    turns: List[Dict[str, Any]] = []
    seen: set = set()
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
                continue  # malformed line: skip it, keep the rest of the journal
            if not isinstance(rec, dict):
                continue
            payload = rec.get("payload")
            if not isinstance(payload, dict):
                continue
            delta = payload.get("delta")
            if not isinstance(delta, list):
                continue
            for item in delta:
                if not isinstance(item, dict) or item.get("op") != "append_entry":
                    continue
                entry = item.get("entry")
                if not isinstance(entry, dict):
                    continue
                eid = str(entry.get("id") or "")
                if eid:
                    if eid in seen:
                        continue
                    seen.add(eid)
                turns.extend(_entry_turns(entry))
    _JOURNAL_CACHE[path] = (st.st_mtime_ns, st.st_size, turns)
    if len(_JOURNAL_CACHE) > 512:
        for stale in [p for p in list(_JOURNAL_CACHE) if not os.path.exists(p)]:
            _JOURNAL_CACHE.pop(stale, None)
    return [dict(t) for t in turns]


def vibe_read(cid: str) -> List[Dict[str, Any]]:
    """Read all turns for a Mistral Vibe session, in the same shape as cursor_read."""
    session_dir = _session_dir(cid)
    if not session_dir:
        return []
    turns: List[Dict[str, Any]] = []
    for path in sorted(glob.glob(os.path.join(session_dir, "journal", "*.jsonl"))):
        turns.extend(_parse_journal(path))
    return turns


def vibe_read_segments(chat: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    cid = str(chat.get("path") or "") if os.path.isdir(str(chat.get("path") or "")) else str(chat.get("id", ""))
    turns = vibe_read(cid)
    return [turns] if turns else [[]]
