from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import contextvars
import datetime as _dt
import difflib
import glob
import hashlib
import hmac
import http.server
import json
import math
import os
import re
import secrets
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
try:
    import ctypes
except ImportError:
    ctypes = None  # type: ignore[assignment]
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple, Union

import terminals
from terminals import native as native_terminals
import threads

try:
    import fcntl
except ImportError:  # Windows: state stays atomic per write, but not serialized across processes.
    fcntl = None  # type: ignore[assignment]

import server as _s
def _opencode_timestamp(value: Any) -> Any:
    """OpenCode stores Unix timestamps in either seconds or milliseconds."""
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return value
    if numeric > 1e11:
        numeric /= 1000.0
    if numeric.is_integer():
        return int(numeric)
    return numeric


def extract_files_from_text(text: str) -> Set[str]:
    hits = set()
    for m in _s.FILE_PATH_RE.finditer(text):
        path = m.group(1).strip()
        if not path.startswith("http") and not path.startswith("0.") and "/" in path:
            hits.add(path)
        elif path.endswith((".py", ".ts", ".tsx", ".js", ".html", ".md", ".sql", ".json", ".sh")):
            hits.add(path)
    return hits


def slugify_topic(title: str, max_words: int = 3) -> str:
    """Extract a clean, readable topic slug from a conversation title."""
    if not title:
        return "chat"
    text = re.sub(r"[^\w\s-]", "", title).strip().lower()
    words = [w for w in re.split(r"[\s_-]+", text)
             if w and w not in ("to", "the", "a", "an", "and", "in", "on", "for", "of", "with", "at", "by", "from")]
    if not words:
        return "chat"
    return "-".join(words[:max_words])


def _read_tail(path: str, nbytes: int) -> List[str]:
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size > nbytes:
            f.seek(size - nbytes)
            data = f.read()
            lines = data.split(b"\n")[1:]
        else:
            lines = f.read().split(b"\n")
    return [l.decode("utf-8", "replace") for l in lines if l.strip()]


def _read_head(path: str, nbytes: int) -> List[str]:
    with open(path, "rb") as f:
        data = f.read(nbytes)
    lines = data.split(b"\n")
    if len(data) == nbytes:
        lines = lines[:-1]
    return [l.decode("utf-8", "replace") for l in lines if l.strip()]


class SegmentInfo(tuple):
    def __new__(cls, data, seg_label, total_segments, note: Optional[str] = None):
        return super().__new__(cls, (data, seg_label, total_segments))

    def __init__(self, data, seg_label, total_segments, note: Optional[str] = None):
        self.note = note


def _manifest_read_segments(chat: Dict[str, Any]) -> Tuple[Optional[List[List[Dict[str, Any]]]], Optional[str]]:
    """Read unified segments from manifest.jsonl (preserving pre-compaction & cross-provider turns).

    Returns (segs, note) when a non-empty manifest exists for this chat, else (None, None)
    so un-ingested / synthetic chats fall back to the legacy per-provider reader.
    """
    try:
        from manifest import store as _mstore
        base = getattr(_s, "SUBWAY_DIR", None)
        cand_ids: List[str] = []
        for k in ("thread_root", "thread", "id"):
            v = str(chat.get(k) or "").strip()
            if v and v not in cand_ids:
                cand_ids.append(v)
        if not cand_ids:
            return None, None
        # Also check transplant root so reading a secondary provider segment sees the full thread.
        try:
            from transplant import engine as _eng
            root, _rec = _eng.conversation_for(cand_ids[0])
            if root and root not in cand_ids:
                cand_ids.insert(0, str(root))
        except Exception:
            pass
        tid = ""
        for cid in cand_ids:
            mp = os.path.join(_mstore.get_thread_dir(cid, base_dir=base), "manifest.jsonl")
            if os.path.isfile(mp) and os.path.getsize(mp) > 0:
                tid = cid
                break
        if not tid:
            return None, None
        events = _mstore.read_events(tid, base_dir=base)
        if not events:
            return None, None

        segs: List[List[Dict[str, Any]]] = [[]]
        has_markers = False
        for ev in events:
            if getattr(ev, "hidden", False):
                continue
            blk = ev.block if isinstance(ev.block, dict) else {}
            btype = str(blk.get("type") or "").strip().lower()
            role = str(ev.role or "").strip().lower()
            ts = ev.ts

            # Era / compaction boundaries split segments cleanly across every provider.
            if btype == "compact_boundary" or (btype == "split" and str(blk.get("action") or "").lower() == "compacted"):
                has_markers = True
                if segs[-1]:
                    segs.append([])
                summary = str(blk.get("summary") or blk.get("text") or "").strip()
                if summary:
                    segs[-1].append({"role": "summary", "text": summary, "ts": ts})
                continue

            if btype in ("summary", "compaction", "compact"):
                txt = str(blk.get("text") or blk.get("summary") or "").strip()
                if txt:
                    has_markers = True
                    if segs[-1]:
                        segs.append([])
                    segs[-1].append({"role": "summary", "text": txt, "ts": ts})
                continue

            if role == "user":
                if btype == "text":
                    txt = str(blk.get("text") or "").strip()
                    if txt:
                        segs[-1].append({"role": "user", "text": txt, "ts": ts})
                elif btype == "attachment":
                    name = str(blk.get("name") or blk.get("path") or "attachment").strip()
                    if segs[-1] and segs[-1][-1].get("role") == "user":
                        segs[-1][-1].setdefault("images", []).append(name)
                continue

            if role == "assistant":
                if btype == "text":
                    txt = str(blk.get("text") or "").strip()
                    if txt:
                        segs[-1].append({"role": "assistant", "text": txt, "ts": ts})
                elif btype in ("thinking", "thought", "reasoning"):
                    th = str(blk.get("text") or blk.get("thinking") or "").strip()
                    if th:
                        segs[-1].append({"role": "assistant", "thought": th, "ts": ts})
                elif btype in ("tool_call", "tool_use"):
                    name = str(blk.get("name") or blk.get("tool") or "tool").strip()
                    args = blk.get("input") if isinstance(blk.get("input"), dict) else (blk.get("args") if isinstance(blk.get("args"), dict) else {})
                    arg_preview = ""
                    for ak in ("path", "file_path", "filepath", "command", "query", "pattern", "url"):
                        if ak in args and args[ak]:
                            arg_preview = f"({str(args[ak])[:80]})"
                            break
                    segs[-1].append({"role": "assistant", "tool": f"{name}{arg_preview}", "ts": ts})
                continue

            if btype == "handoff":
                to_p = str(blk.get("to_provider") or "").strip()
                to_m = str(blk.get("to_model") or "").strip()
                if to_p:
                    label = f"{to_p}/{to_m}" if to_m else to_p
                    segs[-1].append({"role": "assistant", "text": f"[Switched to {label}]", "ts": ts})

        segs = [s for s in segs if s]
        if not segs:
            return None, None
        note = None if has_markers else "unified manifest timeline"
        return segs, note
    except Exception:
        return None, None


def chat_segments_info(chat: Dict[str, Any], segment: Union[str, int] = "all", tail_bytes: Optional[int] = None) -> Tuple[List[Dict[str, Any]], str, int]:
    source = (chat.get("source") or "").lower()
    note = None

    m_segs, m_note = _manifest_read_segments(chat)
    if m_segs is not None:
        segs = m_segs
        note = m_note
    else:
        try:
            if source == "claude":
                is_sub = "/subagents/" in chat.get("path", "")
                segs = _s.claude_read_segments(chat.get("path", ""), is_sub=is_sub, **({"tail_bytes": tail_bytes} if tail_bytes else {}))
            elif source == "opencode":
                segs = _s.opencode_read_segments(chat.get("id", ""))
            elif source == "antigravity":
                segs, has_markers = _s.agy_read_segments(chat)
                if not has_markers:
                    segs = [segs[0]] if segs else [[]]
                    note = "compaction not marked in this transcript"
            elif source == "copilot":
                segs, has_markers = _s.copilot_read_segments(chat)
                if not has_markers:
                    segs = [segs[0]] if segs else [[]]
                    note = "compaction not marked in this transcript"
            elif source == "pi":
                segs, has_markers = _s.pi_read_segments(chat)
                if not has_markers:
                    segs = [segs[0]] if segs else [[]]
                    note = "compaction not marked in this transcript"
            elif source == "cursor":
                segs = _s.cursor_read_segments(chat)
                note = "compaction not marked in this transcript"
            elif source == "grok":
                segs = _s.grok_read_segments(chat)
                note = "compaction not marked in this transcript"
            elif source == "vibe":
                segs = _s.vibe_read_segments(chat)
                note = "compaction not marked in this transcript"
            elif source == "kimi":
                from chat_readers.kimi import kimi_read_segments
                segs = kimi_read_segments(chat)
                note = "compaction not marked in this transcript"
            elif source == "qwen":
                from chat_readers.qwen import qwen_read_segments
                segs = qwen_read_segments(chat)
                note = "compaction not marked in this transcript"
            elif source == "kiro":
                from chat_readers.kiro import kiro_read_segments
                segs = kiro_read_segments(chat)
            elif source == "freemilk":
                from chat_readers.freemilk import freemilk_read_segments
                segs = freemilk_read_segments(chat)
                note = "compaction not marked in this transcript"
            elif source == "codex":
                segs = _s.codex_read_segments(chat)
                note = "compaction not marked in this transcript"
            elif source == "devin":
                segs = _s.devin_read_segments(chat)
                note = "compaction not marked in this transcript"
            else:
                segs = [[]]
                note = "compaction history not supported for this provider"
        except Exception:
            segs = [[]]
            note = "compaction history not supported for this provider"

    if not segs:
        segs = [[]]

    total = len(segs)
    seg_str = str(segment).strip().lower()

    if seg_str == "all":
        all_turns: List[Dict[str, Any]] = []
        for i, s in enumerate(segs):
            if i > 0:
                all_turns.append({"role": "summary", "text": "--- compaction boundary ---"})
            all_turns.extend(s)
        return _s.SegmentInfo(all_turns, "all", total, note=note)
    elif seg_str == "latest":
        idx = total - 1
        return _s.SegmentInfo(segs[idx], str(total), total, note=note)
    else:
        try:
            k = int(segment)
            k = max(1, min(k, total))
        except (ValueError, TypeError):
            k = total
        idx = k - 1
        return _s.SegmentInfo(segs[idx], str(k), total, note=note)


def chat_turns(chat: Dict[str, Any], segment: Union[str, int] = "all") -> List[Dict[str, Any]]:
    """All turns of a chat, from any provider, in stable order."""
    return _s.chat_segments_info(chat, segment)[0]
