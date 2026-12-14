"""FreeMilk (freemilk.ai, formerly Milq) chats, read from the Mac app's own files.

FreeMilk has no CLI. Its Mac app keeps one folder per chat:
  <home>/PCChats/<UUID>/thread.json   {id, title, kind, createdAt, updatedAt, contextTokens}
  <home>/PCChats/<UUID>/history.json  [{type: userPrompt|agentResponse, content, timestamp,
                                        attachmentFilenames, providerContext{modelID, displayReasoning}}]
Timestamps are Apple reference-date seconds (since 2001-01-01 UTC).
"""
from __future__ import annotations

import datetime as _dt
import glob
import json
import os
import re
import sys
from typing import Any, Dict, List, Tuple

APPLE_EPOCH = 978307200.0

_CACHE: Dict[str, Tuple[int, int, Any]] = {}


def freemilk_home() -> str:
    """$SUBWAY_FREEMILK_DIR, else the app's folder (macOS Application Support; Windows/Linux AppData-style)."""
    custom = os.environ.get("SUBWAY_FREEMILK_DIR")
    if custom:
        return os.path.expanduser(custom)
    if sys.platform == "win32":
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "FreeMilk")
    if sys.platform == "darwin":
        return os.path.expanduser(os.path.join("~", "Library", "Application Support", "FreeMilk"))
    return os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "FreeMilk")


def _iso(apple_ts: Any) -> str:
    try:
        val = float(apple_ts)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    return _dt.datetime.fromtimestamp(val + APPLE_EPOCH, tz=_dt.timezone.utc).isoformat()


def _load(path: str) -> Any:
    try:
        st = os.stat(path)
    except OSError:
        return None
    hit = _CACHE.get(path)
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except Exception:
        data = None
    _CACHE[path] = (st.st_mtime_ns, st.st_size, data)
    return data


def _chat_dirs() -> List[str]:
    return sorted(d for d in glob.glob(os.path.join(freemilk_home(), "PCChats", "*")) if os.path.isdir(d))


def _one_line(s: Any, n: int = 80) -> str:
    text = re.sub(r"\s+", " ", str(s or "")).strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def freemilk_list(include_subagents: bool = False) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for d in _chat_dirs():
        meta = _load(os.path.join(d, "thread.json"))
        meta = meta if isinstance(meta, dict) else {}
        sid = str(meta.get("id") or os.path.basename(d))
        history = _load(os.path.join(d, "history.json"))
        if not isinstance(history, list) or not history:
            continue  # an opened-but-empty chat is not a conversation yet
        title = str(meta.get("title") or "").strip()
        if not title or title == "Chat":
            first = next((h.get("content") for h in history if isinstance(h, dict) and h.get("type") == "userPrompt"), "")
            title = _one_line(first) or f"FreeMilk chat {sid[:8]}"
        model = ""
        for h in reversed(history):
            ctx = h.get("providerContext") if isinstance(h, dict) else None
            if isinstance(ctx, dict) and ctx.get("modelID"):
                model = str(ctx["modelID"])
                break
        out.append({
            "source": "freemilk", "id": sid, "title": title, "project": "", "cwd": "",
            "updated": _iso(meta.get("updatedAt")), "model": model,
            "context_tokens": int(meta.get("contextTokens") or 0),
            "subagent": False, "path": d,
        })
    out.sort(key=lambda c: str(c.get("updated") or ""), reverse=True)
    return out


def _find_dir(cid: str) -> str:
    cid = str(cid or "").strip()
    if not cid:
        return ""
    if os.path.isdir(cid):
        return cid
    safe = os.path.basename(cid.rstrip("/\\"))
    for d in _chat_dirs():
        if os.path.basename(d) == safe or os.path.basename(d).startswith(safe):
            return d
    return ""


def freemilk_read(cid: str) -> List[Dict[str, Any]]:
    d = _find_dir(cid)
    if not d:
        return []
    history = _load(os.path.join(d, "history.json"))
    turns: List[Dict[str, Any]] = []
    for h in history if isinstance(history, list) else []:
        if not isinstance(h, dict):
            continue
        ts = _iso(h.get("timestamp"))
        kind = h.get("type")
        if kind == "userPrompt":
            turn = {"role": "user", "text": str(h.get("content") or ""), "ts": ts}
            files = [f for f in (h.get("attachmentFilenames") or []) if f]
            if files:
                turn["attachments"] = files
            turns.append(turn)
        elif kind == "agentResponse":
            ctx = h.get("providerContext") if isinstance(h.get("providerContext"), dict) else {}
            reasoning = str(ctx.get("displayReasoning") or "").strip()
            if reasoning:
                turns.append({"role": "assistant", "text": "", "thought": reasoning, "ts": ts})
            turn = {"role": "assistant", "text": str(h.get("content") or ""), "ts": ts}
            if ctx.get("modelID"):
                turn["model"] = str(ctx["modelID"])
            turns.append(turn)
    return turns


def freemilk_read_segments(chat: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    turns = freemilk_read(str(chat.get("path") or chat.get("id") or ""))
    return [turns] if turns else [[]]
