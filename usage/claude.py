"""Usage package: claude submodule (split from usage.py)."""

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
sys.modules.setdefault("server", sys.modules[__name__])  # one module object when run as a script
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
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

import terminals
from terminals import native as native_terminals
import threads

try:
    import fcntl
except ImportError:  # Windows: state stays atomic per write, but not serialized across processes.
    fcntl = None  # type: ignore[assignment]

import server as _s


def _newest_claude_transcript_tokens() -> Optional[int]:
    try:
        patterns = [
            os.path.join(_s.CLAUDE_DIR, "projects", "*", "*.jsonl"),
            os.path.join(_s.CLAUDE_DIR, "projects", "**", "*.jsonl"),
            os.path.expanduser("~/.claude/projects/*/*.jsonl"),
            os.path.expanduser("~/.claude/projects/**/*.jsonl"),
        ]
        files = []
        for pat in patterns:
            files.extend([p for p in glob.glob(pat, recursive=True) if os.path.isfile(p)])
        if not files:
            return None
        newest = max(set(files), key=os.path.getmtime)
        total = 0
        for ts, inp, out, cache_read in _s._parse_claude_usage(newest):
            total += inp + out
        if total == 0:
            with open(newest, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ent = json.loads(line)
                        u = ent.get("usage") if isinstance(ent.get("usage"), dict) else ent
                        total += int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0)
                    except Exception:
                        pass
        return total
    except Exception:
        return None


def _parse_usage_text(text: str) -> Dict[str, Any]:
    """Pull the two limit lines out of Claude Code's /usage report."""
    out: Dict[str, Any] = {}
    for key, pat in (("five_hour", r"Current session:\s*([\d.]+)%\s*used([^\n]*)"),
                     ("seven_day", r"Current week \(all models\):\s*([\d.]+)%\s*used([^\n]*)")):
        m = re.search(pat, text or "")
        if m:
            out[key] = {"used_pct": float(m.group(1)), "resets_at": _s._parse_reset_text(m.group(2))}
    return out


def _fetch_claude_live() -> Dict[str, Any]:
    """Ask Claude Code itself. It handles its own login and this spends no tokens or API cost."""
    cb = _s.find_claude_binary()
    if not cb:
        raise RuntimeError("Claude Code CLI not found")
    _s._ensure_subway_dir()
    r = subprocess.run([cb, "-p", "/usage", "--output-format", "json", "--no-session-persistence",
                        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'],
                       cwd=_s.SUBWAY_DIR, capture_output=True, text=True, timeout=45, stdin=subprocess.DEVNULL)
    body = json.loads(r.stdout or "{}")
    parsed = _s._parse_usage_text(body.get("result") or "")
    if not parsed:
        raise RuntimeError(_s.one_line(str(body.get("result") or r.stderr or "no usage in response"), 120))
    return parsed


def _claude_paths(home_dir: Optional[str] = None) -> Tuple[str, str]:
    """(config dir, .claude.json) for an account home, or this machine's default account.

    A profile's home may be the Claude config dir itself (~/.claude) or a whole
    home containing one.  Claude Code keeps .claude.json beside the config dir,
    but some setups put it inside; read whichever exists.
    """
    if not home_dir:
        return _s.CLAUDE_DIR, _s.CLAUDE_JSON
    hd = os.path.abspath(os.path.expanduser(str(home_dir)))
    cfg = hd
    if not (os.path.isdir(os.path.join(hd, "projects")) or os.path.basename(hd).startswith(".claude")):
        nested = os.path.join(hd, ".claude")
        if os.path.isdir(nested) or not os.path.isdir(hd):
            cfg = nested
    candidates = [os.path.join(hd, ".claude.json"), os.path.join(cfg, ".claude.json")]
    if os.path.basename(cfg).startswith(".claude"):
        candidates.append(os.path.join(os.path.dirname(cfg), ".claude.json"))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return cfg, candidate
    return cfg, candidates[0]


def _read_claude_json(home_dir: Optional[str] = None) -> Dict[str, Any]:
    try:
        _cfg_dir, json_path = _claude_paths(home_dir)
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _fetch_claude_cached(home_dir: Optional[str] = None) -> Dict[str, Any]:
    """The usage snapshot Claude Code caches, which it may only rewrite every so often."""
    cfg = _s._read_claude_json(home_dir)
    oauth = cfg.get("oauthAccount") or {}
    cache = cfg.get("cachedUsageUtilization") or {}
    org = str(oauth.get("organizationType") or "")
    plan = {"claude_pro": "Pro", "claude_max": "Max", "claude_team": "Team",
            "claude_enterprise": "Enterprise"}.get(org, org.replace("claude_", "").replace("_", " ").title())
    out: Dict[str, Any] = {"plan": plan, "signed_in": bool(oauth), "fetched_at": None}
    same_account = not cache.get("accountUuid") or cache.get("accountUuid") == oauth.get("accountUuid")
    util = cache.get("utilization") or {}
    if same_account and util:
        out["fetched_at"] = (cache.get("fetchedAtMs") or 0) / 1000.0
        for key in ("five_hour", "seven_day"):
            w = util.get(key)
            if isinstance(w, dict) and w.get("utilization") is not None:
                out[key] = {"used_pct": float(w["utilization"]), "resets_at": _s._parse_ts(w.get("resets_at"))}
    return out


def _window_totals(events: List[Tuple[float, int, int, int]], now: float) -> Dict[str, Dict[str, int]]:
    totals: Dict[str, Any] = {"5h": {"input": 0, "output": 0, "cache_read": 0},
                              "7d": {"input": 0, "output": 0, "cache_read": 0}}
    hourly = [0] * 24  # New tokens per hour, oldest first, ending now.
    for ts, inp, out, cache in events:
        for name, span in (("5h", _s.FIVE_H), ("7d", _s.SEVEN_D)):
            if ts >= now - span:
                totals[name]["input"] += inp
                totals[name]["output"] += out
                totals[name]["cache_read"] += cache
        age = int((now - ts) // 3600)
        if 0 <= age < 24:
            hourly[23 - age] += inp + out
    totals["hourly"] = hourly
    return totals


def _scan_ledger(paths: List[str], parse: Callable[[str], List[Tuple[float, int, int, int]]]) -> Dict[str, Dict[str, int]]:
    """Token windows across transcripts, re-reading only files that changed."""
    now = time.time()
    state = _s._ledger_cache.setdefault(parse, {"last_scan": 0.0, "last_result": None, "files": {}})
    last_scan = state.get("last_scan", 0.0)
    last_result = state.get("last_result")
    files: Dict[str, Tuple[Tuple[float, int], List[Tuple[float, int, int, int]]]] = state["files"]

    current_paths = set(paths)
    any_changed = False

    for p in list(files.keys()):
        if p not in current_paths:
            del files[p]
            any_changed = True

    for p in paths:
        try:
            st = os.stat(p)
        except OSError:
            if p in files:
                del files[p]
                any_changed = True
            continue
        if st.st_mtime < now - _s.SEVEN_D:
            if p in files:
                del files[p]
                any_changed = True
            continue
        key = (st.st_mtime, st.st_size)
        cached = files.get(p)
        if cached is not None and cached[0] == key:
            continue
        any_changed = True
        try:
            parsed = parse(p)
        except OSError:
            continue
        files[p] = (key, parsed)
        _s._ledger_files[p] = (key, parsed)

    if not any_changed and last_result is not None and (now - last_scan < 60.0):
        return last_result

    events = [ev for _, file_events in files.values() for ev in file_events]
    result = _s._window_totals(events, now)
    state["last_scan"] = now
    state["last_result"] = result
    return result


_TAILS_RETENTION_SECONDS = 8 * 86400
_tails_lock = threading.Lock()
_tails_loaded = False
_tails_dirty = False


def _tails_cache_path() -> str:
    return os.path.join(_s.SUBWAY_DIR, "cache", "claude_usage_tails.json")


def _load_tails_once() -> None:
    global _tails_loaded
    if _tails_loaded:
        return
    with _tails_lock:
        if _tails_loaded:
            return
        try:
            try:
                with open(_tails_cache_path(), "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                return
            if not isinstance(data, dict):
                return
            for p, entry in data.items():
                if not isinstance(p, str) or not isinstance(entry, dict) or p in _s._usage_tails:
                    continue
                offset = entry.get("offset")
                rows = entry.get("rows")
                if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0 or not isinstance(rows, dict):
                    continue
                if not os.path.isfile(p):
                    continue
                try:
                    if offset > os.path.getsize(p):
                        continue
                except OSError:
                    continue
                by_message: Dict[str, Tuple[float, int, int, int]] = {}
                ok = True
                for mid, vals in rows.items():
                    if not isinstance(mid, str) or not isinstance(vals, (list, tuple)) or len(vals) != 4:
                        ok = False
                        break
                    try:
                        by_message[mid] = (float(vals[0]), int(vals[1]), int(vals[2]), int(vals[3]))
                    except (TypeError, ValueError):
                        ok = False
                        break
                if ok:
                    _s._usage_tails[p] = (offset, by_message)
        finally:
            _tails_loaded = True


def _save_tails() -> None:
    global _tails_dirty
    if not _tails_dirty:
        return
    with _tails_lock:
        if not _tails_dirty:
            return
        _tails_dirty = False
        cutoff = time.time() - _TAILS_RETENTION_SECONDS
        payload: Dict[str, Dict[str, Any]] = {}
        for p, val in list(_s._usage_tails.items()):
            if not isinstance(p, str) or not isinstance(val, tuple) or len(val) != 2:
                continue
            offset, by_message = val
            if not isinstance(offset, int) or not isinstance(by_message, dict):
                continue
            try:
                size = os.path.getsize(p)
            except OSError:
                size = offset
            kept_mem: Dict[str, Tuple[float, int, int, int]] = {}
            kept_json: Dict[str, List[Any]] = {}
            for mid, tup in list(by_message.items()):
                if not isinstance(mid, str) or not isinstance(tup, (tuple, list)) or len(tup) != 4:
                    continue
                ts = float(tup[0])
                if ts < cutoff:
                    continue
                inp, out, cache_read = int(tup[1]), int(tup[2]), int(tup[3])
                kept_mem[mid] = (ts, inp, out, cache_read)
                kept_json[mid] = [ts, inp, out, cache_read]
            cur = _s._usage_tails.get(p)
            if len(kept_mem) != len(by_message) and cur is not None and cur[1] is by_message:
                _s._usage_tails[p] = (offset, kept_mem)
            payload[p] = {"offset": offset, "size": size, "rows": kept_json}
        cache_path = _tails_cache_path()
        cache_dir = os.path.dirname(cache_path)
        tmp_path: Optional[str] = None
        try:
            os.makedirs(cache_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".claude_usage_tails.", suffix=".tmp", dir=cache_dir)
            try:
                f = os.fdopen(fd, "w", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
            with f:
                json.dump(payload, f, separators=(",", ":"))
            os.replace(tmp_path, cache_path)
            tmp_path = None
        except OSError:
            _tails_dirty = True
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


atexit.register(_save_tails)


def _parse_claude_usage(path: str) -> List[Tuple[float, int, int, int]]:
    """Transcripts only grow, so read from where the last scan stopped. One can be hundreds of MB."""
    global _tails_dirty
    _load_tails_once()
    offset, prev_by_message = _s._usage_tails.get(path, (0, {}))  # A streamed reply repeats across lines.
    by_message = dict(prev_by_message)
    if os.path.getsize(path) < offset:
        offset, by_message = 0, {}
    with open(path, "rb") as f:
        f.seek(offset)
        for raw in f:
            if not raw.endswith(b"\n"):
                break
            offset += len(raw)
            if b'"type":"assistant"' not in raw or b'"usage"' not in raw:
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            m = o.get("message") or {}
            u = m.get("usage")
            if isinstance(u, dict) and m.get("id"):
                by_message[m["id"]] = (_s.sort_key_ts(o.get("timestamp")),
                                       int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0),
                                       int(u.get("output_tokens") or 0), int(u.get("cache_read_input_tokens") or 0))
    _s._usage_tails[path] = (offset, by_message)
    _tails_dirty = True
    return list(by_message.values())


def _claude_project_files(home_dir: str) -> List[str]:
    cfg_dir, _json_path = _claude_paths(home_dir)
    files = [p for p in glob.glob(os.path.join(cfg_dir, "projects", "*", "*.jsonl")) if os.path.isfile(p)]
    files.extend(
        p for p in glob.glob(os.path.join(cfg_dir, "projects", "*", "*", "subagents", "*.jsonl"))
        if os.path.isfile(p)
    )
    return files


def _fetch_claude_tokens(home_dir: Optional[str] = None) -> Dict[str, Any]:
    try:
        paths = _s.claude_files(include_subagents=True) if not home_dir else _claude_project_files(str(home_dir))
        return _s._scan_ledger(paths, _s._parse_claude_usage)
    finally:
        _save_tails()
