from __future__ import annotations

import atexit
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
def _pi_sessions_root() -> str:
    return os.path.join(_s.PI_DIR, "sessions")


def _pi_session_roots() -> List[str]:
    """Candidate pi session roots: env override, default PI_DIR, and DeepAI userdata globs."""
    roots: List[str] = []
    override = os.environ.get("SUBWAY_PI_SESSIONS_DIR", "").strip()
    if override:
        roots.append(os.path.expanduser(override))
    pi_dir = getattr(_s, "PI_DIR", os.path.join(getattr(_s, "HOME", os.path.expanduser("~")), ".pi", "agent"))
    roots.append(os.path.join(pi_dir, "sessions"))
    home = getattr(_s, "HOME", os.path.expanduser("~"))
    # DeepAI Code stores sessions under ~/.deepai-code/userdata/*/pi/*/sessions
    # (glob app segments; do not hardcode a specific app name).
    roots.extend(glob.glob(os.path.join(home, ".deepai-code", "userdata", "*", "pi", "*", "sessions")))
    seen: set = set()
    out: List[str] = []
    for root in roots:
        try:
            key = os.path.realpath(root)
        except OSError:
            key = os.path.normpath(root)
        if key in seen or not os.path.isdir(root):
            continue
        seen.add(key)
        out.append(root)
    return out


def _pi_worker_sessions_root() -> str:
    return os.path.join(getattr(_s, "HOME", os.path.expanduser("~")), ".subway-context", "pi", "sessions")


def _pi_thread_conversations() -> set:
    out: set = set()
    try:
        from threads import spawn as spawn_thread
        for ent in (spawn_thread.registry() or {}).values():
            if isinstance(ent, dict):
                conv = str(ent.get("conversation") or "").strip()
                if conv:
                    out.add(conv)
                wids = []
                seen_wids = set()
                for wid in list(ent.get("runs") or []) + [ent.get("worker_id")]:
                    ws = str(wid or "").strip()
                    if ws and ws not in seen_wids:
                        seen_wids.add(ws)
                        wids.append(ws)
                for wid in wids:
                    meta = _s._load_worker(wid) or {}
                    wconv = str(meta.get("conversation") or "").strip()
                    if wconv:
                        out.add(wconv)
            else:
                meta = _s._load_worker(str(ent or "")) or {}
                if meta.get("conversation"):
                    out.add(str(meta["conversation"]))
    except Exception:
        pass
    return out


def pi_files(include_subagents: bool = False) -> List[str]:
    """Session transcript files from pi/DeepAI session roots (JSONL)."""
    files: List[str] = []
    for root in _pi_session_roots():
        files.extend(p for p in glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)
                     if os.path.isfile(p))
    return sorted(set(files))

_B64_RE = re.compile(r'"data":"[A-Za-z0-9+/=]{512,}"')


def _pi_entries(path: str, slim: bool = False) -> List[Dict[str, Any]]:
    """Parse a pi transcript file into entry dicts; corrupt lines are skipped.

    JSONL is read line by line so a large file never sits in memory whole. slim=True blanks
    inline base64 image data (pasted screenshots) for metadata scans, which never show it;
    the transcript on disk is untouched and full reads still return the images."""
    entries: List[Dict[str, Any]] = []
    try:
        f = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return entries
    with f:
        head = f.read(4096)
        if head.lstrip()[:1] == "[":
            raw = head + f.read()
            try:
                data = json.loads(raw)
                if isinstance(data, list):
                    return [e for e in data if isinstance(e, dict)]
            except ValueError:
                pass
            lines: Any = raw.splitlines()
        else:
            f.seek(0)
            lines = f
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if slim and len(line) > 4096:
                line = _B64_RE.sub('"data":""', line)
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
            elif isinstance(entry, list):
                entries.extend(e for e in entry if isinstance(e, dict))
    return entries


def _pi_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                if block.strip():
                    parts.append(block.strip())
            elif isinstance(block, dict) and block.get("type") in ("text", None):
                text = block.get("text") or block.get("content") or ""
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return "\n".join(parts).strip()
    if isinstance(content, dict):
        text = content.get("text") or content.get("content") or ""
        return text.strip() if isinstance(text, str) else ""
    return ""


def _pi_active_branch(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    has_parent_link = any(e.get("parentId") for e in entries)
    if not has_parent_link:
        return entries
    by_id = {str(e["id"]): e for e in entries if e.get("id")}
    if not by_id:
        return entries
    leaf: Optional[Dict[str, Any]] = None
    for e in reversed(entries):
        if e.get("id"):
            leaf = e
            break
    if not leaf:
        return entries
    branch: List[Dict[str, Any]] = []
    visited: Set[str] = set()
    curr: Optional[Dict[str, Any]] = leaf
    while curr:
        cid = str(curr.get("id"))
        if cid in visited:
            break
        visited.add(cid)
        branch.append(curr)
        pid = curr.get("parentId")
        if not pid or str(pid) not in by_id:
            break
        curr = by_id[str(pid)]
    branch.reverse()
    return branch


def _pi_apply_context_edits(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not any(isinstance(e, dict) and e.get("type") == "context_edit" for e in entries):
        return entries
    omitted: Set[str] = set()
    id_keys = ("omittedIds", "omitted", "omit", "removeIds", "targetIds", "messageIds", "ids")
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("type") != "context_edit":
            continue
        dicts = [entry]
        data = entry.get("data")
        if isinstance(data, dict):
            dicts.append(data)
        action = str(entry.get("action") or entry.get("op") or (data.get("action") if isinstance(data, dict) else "") or (data.get("op") if isinstance(data, dict) else "") or "").lower()
        for d in dicts:
            for k in id_keys:
                val = d.get(k)
                if val is not None:
                    if isinstance(val, (list, tuple, set)):
                        for x in val:
                            if x is not None:
                                omitted.add(str(x))
                    elif isinstance(val, (str, int)):
                        omitted.add(str(val))
            if action in ("omit", "remove", "delete"):
                tid = d.get("targetId")
                if tid is not None:
                    if isinstance(tid, (list, tuple, set)):
                        for x in tid:
                            if x is not None:
                                omitted.add(str(x))
                    elif isinstance(tid, (str, int)):
                        omitted.add(str(tid))

    filtered: List[Dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            filtered.append(entry)
            continue
        if entry.get("type") == "context_edit":
            continue
        eid = entry.get("id")
        msg = entry.get("message")
        mid = msg.get("id") if isinstance(msg, dict) else None
        if eid is not None and str(eid) in omitted:
            continue
        if mid is not None and str(mid) in omitted:
            continue
        filtered.append(entry)
    return filtered


def _pi_turns_from_entries(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    entries = _pi_active_branch(entries)
    entries = _pi_apply_context_edits(entries)
    turns: List[Dict[str, Any]] = []
    for entry in entries:
        typ = str(entry.get("type") or "")
        if typ in ("session", "model_change", "thinking_level_change", "label", "custom"):
            continue
        if typ == "custom_message":
            custom_type = str(entry.get("customType") or entry.get("custom_type") or "")
            display = entry.get("display", True)
            if custom_type == "subway-wake" and display:
                text = _pi_content_text(entry.get("content") or entry.get("text") or entry.get("message"))
                if text:
                    turns.append({"role": "user", "text": text, "custom_type": "subway-wake", "ts": entry.get("timestamp")})
            continue
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else entry
        role = str(msg.get("role") or entry.get("role") or typ or "").lower()
        if role not in ("user", "assistant", "toolresult", "tool_result", "tool"):
            # Compaction/summary entries surface as summary turns.
            if typ in ("compaction", "summary") or "compact" in typ:
                text = _pi_content_text(entry.get("summary") or entry.get("content") or msg.get("content"))
                if text:
                    turns.append({"role": "summary", "text": text, "ts": entry.get("timestamp")})
            continue
        ts = entry.get("timestamp") or msg.get("timestamp")
        content = msg.get("content", entry.get("content"))
        if role == "user":
            text = _pi_content_text(content)
            if text:
                turns.append({"role": "user", "text": text, "ts": ts})
        elif role == "assistant":
            stop_reason = str(msg.get("stopReason") or entry.get("stopReason") or "").strip().lower()
            error_msg = str(msg.get("errorMessage") or entry.get("errorMessage") or "").strip()
            blocks = content if isinstance(content, list) else []
            text_parts = []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    thought = str(block.get("thinking") or block.get("text") or "").strip()
                    if thought:
                        turns.append({"role": "assistant", "text": "", "thought": thought, "ts": ts})
                    elif block.get("thinkingSignature") or block.get("signature") or block.get("encrypted_content"):
                        dur_ms = block.get("durationMs") or msg.get("durationMs") or entry.get("durationMs")
                        if isinstance(dur_ms, (int, float)) and dur_ms > 0:
                            secs = max(1, round(float(dur_ms) / 1000.0))
                            placeholder = f"Thought for {secs}s"
                        else:
                            placeholder = "Thought"
                        turns.append({"role": "assistant", "text": "", "thought": placeholder, "ts": ts})
                elif btype == "toolCall":
                    name = str(block.get("name") or "tool")
                    args = block.get("arguments") if block.get("arguments") is not None else block.get("args", block.get("input"))
                    turns.append({"role": "assistant", "text": f"[tool {name}]", "tool": f"[tool {name}]",
                                  "tool_name": name, "tool_input": args, "ts": ts})
                elif btype in ("text", None):
                    text = str(block.get("text") or "").strip()
                    if text:
                        text_parts.append(text)
            text = "\n".join(text_parts).strip() or _pi_content_text(content) if not blocks else "\n".join(text_parts).strip()
            if text:
                turns.append({"role": "assistant", "text": text, "ts": ts})
            if stop_reason in ("error", "aborted") or (error_msg and stop_reason in ("error", "aborted", "failure", "failed")):
                turns.append({
                    "role": "assistant",
                    "kind": "error",
                    "stop_reason": stop_reason or "error",
                    "error": error_msg or stop_reason,
                    "text": f"[{stop_reason or 'error'}] {error_msg}".strip() if error_msg else f"[{stop_reason or 'error'}]",
                    "ts": ts,
                })
        else:  # toolResult / tool_result / tool
            name = str(msg.get("toolName") or msg.get("name") or entry.get("toolName") or "tool")
            result = _pi_content_text(content)
            line = f"[tool {name}] {result}".strip() if result else f"[tool {name}]"
            details = msg.get("details") if isinstance(msg.get("details"), dict) else (entry.get("details") if isinstance(entry.get("details"), dict) else {})
            diff_val = details.get("diff") or details.get("patch") or msg.get("diff") or msg.get("patch") or ""
            diff = str(diff_val).strip() if diff_val else ""
            path = str(details.get("path") or details.get("file") or msg.get("path") or "").strip()
            turn: Dict[str, Any] = {"role": "assistant", "text": line, "tool": f"[tool {name}]",
                                    "tool_name": name, "ts": ts}
            if diff:
                turn["kind"] = "edit"
                turn["diff"] = diff
                turn["edit"] = diff
                if path:
                    turn["path"] = path
                turn["text"] = f"[edit {path or name}] {line}".strip() if line else f"[edit {path or name}]"
            turns.append(turn)
    return turns


def pi_turns(path: str) -> List[Dict[str, Any]]:
    """Extract user prompts, agent turns, tool calls and decisions from a pi file."""
    if not path or not os.path.isfile(path):
        return []
    return _pi_turns_from_entries(_pi_entries(path))


def pi_read(path: str, mode: str = "full", n: int = 0) -> List[Dict[str, Any]]:
    return pi_turns(path)


def pi_read_segments(chat: Dict[str, Any], mode: str = "full") -> Tuple[List[List[Dict[str, Any]]], bool]:
    """Split pi turns into segments at compaction entries."""
    path = str(chat.get("path") or "")
    segs: List[List[Dict[str, Any]]] = [[]]
    has_markers = False
    if not path or not os.path.isfile(path):
        return segs, has_markers
    for entry in _pi_entries(path):
        typ = str(entry.get("type") or "")
        if typ in ("compaction",) or (typ == "message" and isinstance(entry.get("message"), dict)
                                      and entry["message"].get("role") == "compaction"):
            has_markers = True
            summary = _pi_content_text(entry.get("summary") or (entry.get("message") or {}).get("content"))
            if summary:
                segs[-1].append({"role": "summary", "text": summary, "ts": entry.get("timestamp")})
            segs.append([])
            continue
        segs[-1].extend(_pi_turns_from_entries([entry]))
    return (segs if segs else [[]]), has_markers


# path -> (st_mtime_ns, st_size, meta). Entries are replaced per path, so growth only
# comes from files that have since been deleted; those are pruned on insert.
_PI_META_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}
_PI_META_LOCK = threading.Lock()
_PI_META_LIVE = 0
_PI_META_DISK = os.path.join(_s.SUBWAY_DIR, "cache", "pi_meta.json")
_PI_META_LOADED = False
_PI_META_SAVED_AT = 0.0
_PI_META_DIRTY = False  # set when a parse adds to the cache; a clean cache never rewrites the disk file


def _pi_meta_disk_load() -> None:
    """Load the shared on-disk cache once per process (caller holds _PI_META_LOCK)."""
    global _PI_META_LOADED, _PI_META_DIRTY
    if _PI_META_LOADED:
        return
    _PI_META_LOADED = True
    try:
        with open(_PI_META_DISK, "r", encoding="utf-8") as f:
            data = json.load(f)
        for p, v in (data or {}).items():
            if isinstance(v, list) and len(v) == 3 and isinstance(v[2], dict):
                for k in ("first_prompt", "last_prompt"):  # trim entries written before the 600-char cap
                    if isinstance(v[2].get(k), str) and len(v[2][k]) > 600:
                        v[2][k] = v[2][k][:600]; _PI_META_DIRTY = True
                _PI_META_CACHE.setdefault(p, (int(v[0]), int(v[1]), v[2]))
    except (OSError, ValueError, TypeError):
        pass


def _pi_meta_disk_save(force: bool = False) -> None:
    global _PI_META_SAVED_AT, _PI_META_DIRTY
    now = time.time()
    if not _PI_META_DIRTY or (not force and now - _PI_META_SAVED_AT < 2.0):
        return
    _PI_META_SAVED_AT = now
    _PI_META_DIRTY = False
    try:
        with _PI_META_LOCK:
            snap = {p: [m, s, meta] for p, (m, s, meta) in _PI_META_CACHE.items()}
        # Never let an empty snapshot wipe a shared cache; merge with on-disk entries.
        if not snap and not force:
            return
        os.makedirs(os.path.dirname(_PI_META_DISK), exist_ok=True)
        disk: Dict[str, Any] = {}
        try:
            with open(_PI_META_DISK, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                disk = data
        except (OSError, ValueError, TypeError):
            pass
        disk.update(snap)
        # Drop paths that no longer exist to keep the cache bounded.
        for p in list(disk.keys()):
            try:
                if not os.path.exists(p):
                    del disk[p]
            except OSError:
                pass
        if not disk and not force:
            return
        _s._write_json_atomic(_PI_META_DISK, disk)
    except Exception:
        pass


atexit.register(lambda: _pi_meta_disk_save(force=True))


def pi_meta(path: str) -> Dict[str, Any]:
    """Cached pi_meta: re-parses only when the file's mtime or size changes."""
    global _PI_META_LIVE, _PI_META_DIRTY
    st = os.stat(path)
    with _PI_META_LOCK:
        _pi_meta_disk_load()
        hit = _PI_META_CACHE.get(path)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return dict(hit[2])
    result = _pi_meta_compute(path)
    with _PI_META_LOCK:
        _PI_META_CACHE[path] = (st.st_mtime_ns, st.st_size, dict(result))
        _PI_META_DIRTY = True
        if len(_PI_META_CACHE) > 2 * max(_PI_META_LIVE, 1):
            for stale in [p for p in _PI_META_CACHE if not os.path.exists(p)]:
                del _PI_META_CACHE[stale]
            _PI_META_LIVE = len(_PI_META_CACHE)
    _pi_meta_disk_save()
    return dict(result)


def _pi_meta_compute(path: str) -> Dict[str, Any]:
    st = os.stat(path)
    try:
        entries = _pi_entries(path, slim=True)
    except TypeError:
        entries = _pi_entries(path)
    sid = ""
    project = ""
    title = ""
    model = ""
    tokens = 0
    updated: Any = st.st_mtime
    first_prompt = ""
    last_prompt = ""
    is_sub = bool(re.search(r"(?:^|/)subagents?/", path.lower()))  # parent/parentId is branching, not a subagent signal
    parent = ""
    for entry in entries:
        if entry.get("type") == "session":
            sid = str(entry.get("id") or sid)
            project = str(entry.get("cwd") or entry.get("project") or project)
            title = str(entry.get("name") or entry.get("title") or title)
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else entry.get("usage")
        if isinstance(usage, dict):
            tokens += int(usage.get("input") or usage.get("input_tokens") or 0)
            tokens += int(usage.get("output") or usage.get("output_tokens") or 0)
        if msg.get("model") or entry.get("model"):
            model = str(msg.get("model") or entry.get("model"))
        ts = _s._timestamp_seconds(entry.get("timestamp") or msg.get("timestamp"))
        if ts is not None:
            updated = max(updated, ts) if isinstance(updated, (int, float)) else ts
        if entry.get("parent") or entry.get("parentId"):
            parent = str(entry.get("parent") or entry.get("parentId"))
    for turn in _pi_turns_from_entries(entries):
        if turn["role"] == "user":
            if not first_prompt:
                first_prompt = turn["text"]
            last_prompt = turn["text"]
    if not sid:
        sid = os.path.basename(path)
        for suffix in (".jsonl", ".json"):
            if sid.endswith(suffix):
                sid = sid[: -len(suffix)]
                break
    if not project:
        encoded = os.path.basename(os.path.dirname(path))
        project = encoded.lstrip("-").replace("-", "/") if encoded and encoded != "sessions" else ""
        if project and not os.path.isabs(project):
            project = "/" + project
    display_title = title or (_s.one_line(first_prompt, 80) if first_prompt else "(untitled)")
    if is_sub and not title:
        display_title = f"[Subagent] {display_title}"
    return {
        "source": "pi", "id": sid, "path": path, "format": "pi-jsonl",
        "title": display_title, "first_prompt": first_prompt[:600], "last_prompt": last_prompt[:600],  # previews only; full briefs made the cache 34 MB
        "project": project, "updated": updated, "size": st.st_size,
        "model": model, "usage": {"total": tokens}, "tokens": tokens,
        "open": False, "subagent": bool(is_sub), "parent": parent,
    }


def _is_worker_session(path: str) -> bool:
    """Worker worktree sessions are temporary and are never listed as chats.

    ~/.subway-context is a symlink to ~/.subway, so the cwd slug shows up spelled
    both ways; match the worktrees-worker_<id> tail either spelling produces.
    """
    slug = os.path.basename(os.path.dirname(path))
    return ".subway-worktrees-worker_" in slug or ".subway-context-worktrees-worker_" in slug


_PI_WORKER_IDS_CACHE: Dict[str, Any] = {"ids": None, "ts": 0.0}
_PI_WORKER_IDS_TTL = 120.0


def _pi_worker_session_ids() -> set:
    """Session ids of pi-provider Subway workers: a worker run's transcript is not a chat.

    Workers and interactive chats share the same session root (~/.subway-context/pi is a
    real pi agent dir), so the path alone cannot tell them apart; the worker registry can.
    """
    now = time.time()
    workers_dir = os.path.join(getattr(_s, "SUBWAY_DIR", ""), "workers")
    cached = _PI_WORKER_IDS_CACHE.get("ids")
    if (cached is not None and _PI_WORKER_IDS_CACHE.get("dir") == workers_dir
            and now - float(_PI_WORKER_IDS_CACHE.get("ts") or 0.0) < _PI_WORKER_IDS_TTL):
        return cached
    ids: set = set()
    for wdir in (workers_dir, os.path.join(workers_dir, "archive")):
        for path in glob.glob(os.path.join(wdir, "worker_*.json")):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = f.read()
            except OSError:
                continue
            if '"provider": "pi"' not in raw and '"provider":"pi"' not in raw:
                continue
            try:
                meta = json.loads(raw)
            except ValueError:
                continue
            conv = str((meta or {}).get("conversation") or "").strip()
            if conv:
                ids.add(conv)
    _PI_WORKER_IDS_CACHE["ids"], _PI_WORKER_IDS_CACHE["ts"], _PI_WORKER_IDS_CACHE["dir"] = ids, now, workers_dir
    return ids


def _hud_pi_sessions() -> set:
    """Session ids the HUD made in Subway's pi root: forks/transplants (engine) — new chats use a 'subway-' id."""
    try:
        from transplant import engine
        data = engine._load()
        out = set()
        for rec in (data.get("conversations") or {}).values():
            for seg in (rec or {}).get("segments") or []:
                out.add(str(seg.get("session_id") or ""))
        return out
    except Exception:
        return set()


def pi_list(include_subagents: bool = False) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen_ids: set = set()
    thread_ids = _pi_thread_conversations()
    worker_ids = _pi_worker_session_ids()
    paths = list(pi_files(include_subagents))
    paths += glob.glob(os.path.join(_pi_worker_sessions_root(), "**", "*.jsonl"), recursive=True)
    for path in paths:
        if not os.path.isfile(path):
            continue
        try:
            meta = pi_meta(path)
        except Exception as e:
            _s.log("pi meta failed", path, e)
            continue
        sid = str(meta.get("id") or "")
        if sid in seen_ids:
            continue
        # ~./subway-context/pi/sessions is a real pi agent dir: interactive chats live
        # next to worker runs there, so only registered worker sessions and worker
        # worktree paths are hidden - never the whole root.
        if sid not in thread_ids and (sid in worker_ids or _is_worker_session(path)):
            continue
        if meta.get("subagent") and not include_subagents:
            continue
        out.append(meta)
        seen_ids.add(sid)
    # Ensure entries populated by this scan are persisted even if per-call
    # saves were rate-limited and to outlive short-lived processes.
    _pi_meta_disk_save(force=True)
    return out
