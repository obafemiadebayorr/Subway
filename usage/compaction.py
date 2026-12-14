"""Usage package: compaction submodule (split from usage.py)."""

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


def _thread_compaction_override(session_id: Optional[str] = None) -> Dict[str, Any]:
    """Per-thread compaction settings from ``thread_settings.json``.

    The file is keyed by thread/chat id, mirroring the HUD ``GET /api/thread_settings``
    shape.  Missing, corrupt or non-object files (and unmatched ids) yield an empty
    override, so a compaction boundary cannot crash on bad settings.  Only the two
    compaction keys are consumed here: permission/terminal mode are deliberately never
    read by the compaction path, so a compaction override cannot escalate permissions.
    """
    if not session_id:
        return {}
    try:
        data = _s._load_json("thread_settings.json")
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    entry = data.get(str(session_id))
    return entry if isinstance(entry, dict) else {}


def get_compaction(session_id: Optional[str] = None) -> str:
    """Compaction mode; a valid per-thread override wins over the global config."""
    cfg = _s._load_json("config.json")
    ov = _thread_compaction_override(session_id).get("compaction")
    val = str(ov).lower().strip() if ov is not None else ""
    if val not in ("suggest", "auto", "never"):
        val = str(cfg.get("compaction") or "suggest").lower().strip()
    return val if val in ("suggest", "auto", "never") else "suggest"


def compact_at_tokens(session_id: Optional[str] = None) -> int:
    """The context size, in tokens, at which Subway asks for compaction (100K to 1M).

    A valid per-thread ``compact_at_tokens`` override wins over the global config.
    """
    try:
        ov = _thread_compaction_override(session_id).get("compact_at_tokens")
        raw = ov if ov not in (None, "") else _s._load_json("config.json").get("compact_at_tokens")
        v = int(raw or _s.COMPACT_AT_DEFAULT)
    except (TypeError, ValueError):
        v = _s.COMPACT_AT_DEFAULT
    return max(100000, min(1000000, v))


def _claude_settings_file() -> str:
    return os.path.join(_s.CLAUDE_DIR, "settings.json")


def _pi_settings_file() -> str:
    """The settings.json the running pi actually reads.

    pi's docs say ~/.pi/agent/settings.json, but DeepAI Code runs pi from its own
    userdata (~/.deepai-code/userdata/<app>/pi/<app>/settings.json) via
    PI_CODING_AGENT_DIR. Writing the OSS default silently did nothing there: the file
    never existed, so Subway's compaction point was never applied at all.
    """
    override = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
    if override:
        return os.path.join(os.path.expanduser(override), "settings.json")
    try:
        from models.local import pi_agent_dir

        return os.path.join(pi_agent_dir(), "settings.json")
    except Exception:
        return os.path.join(getattr(_s, "PI_DIR", os.path.join(getattr(_s, "HOME", os.path.expanduser("~")), ".pi", "agent")),
                            "settings.json")


_PI_COMPACT_DEFAULT_WINDOW = 200000  # documented default when model context limit is unknown


def _parse_ctx_size(value: Any) -> int:
    """Turn a displayed context size into tokens: 1000000, "1.0M", "200K", "131.1K".

    pi's --list-models prints these as human strings, so an isinstance(int) check
    silently failed and every model fell back to the 200K default (a 1M model looked
    like it was 5x smaller than it is).
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else 0
    if not isinstance(value, str):
        return 0
    s = value.strip().replace(",", "").replace("_", "").lower()
    if not s:
        return 0
    mult = 1
    for suffix, factor in (("m", 1_000_000), ("k", 1_000)):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
            mult = factor
            break
    try:
        return max(0, int(float(s) * mult))
    except (TypeError, ValueError):
        return 0


def _pi_model_context_limit(model: Optional[str]) -> int:
    """Resolve a pi model's context window from _pi_models() cache; fall back to 200K."""
    if not model:
        return _PI_COMPACT_DEFAULT_WINDOW
    try:
        models = _s._pi_models(block=False) or []
    except Exception:
        models = []
    want = str(model)
    for m in models:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "")
        if not mid:
            continue
        if mid == want or mid.endswith("/" + want) or want.endswith("/" + mid) or mid.split("/")[-1] == want.split("/")[-1]:
            ctx = _parse_ctx_size(m.get("context"))
            if ctx > 0:
                return ctx
            ctx = _parse_ctx_size(m.get("contextWindow"))
            if ctx > 0:
                return ctx
    return _PI_COMPACT_DEFAULT_WINDOW


def _pi_reference_window(at: int, model: Optional[str] = None) -> int:
    """Best-effort context window for mapping Subway's absolute `at` to pi reserveTokens."""
    if model:
        return _pi_model_context_limit(model)
    try:
        models = _s._pi_models(block=False) or []
    except Exception:
        models = []
    best = _PI_COMPACT_DEFAULT_WINDOW
    for m in models:
        if not isinstance(m, dict):
            continue
        ctx = _parse_ctx_size(m.get("context")) or _parse_ctx_size(m.get("contextWindow"))
        if ctx > best:
            best = int(ctx)
    return max(best, max(0, int(at)), _PI_COMPACT_DEFAULT_WINDOW)


def _pi_reserve_tokens_for_at(at: int, model: Optional[str] = None) -> int:
    """Map Subway's absolute compact_at_tokens point to pi's reserveTokens.

    Pi triggers when contextTokens > contextWindow - reserveTokens (docs/compaction.md:
    "When It Triggers": `contextTokens > contextWindow - reserveTokens`; Settings:
    reserveTokens). To compact near `at` tokens, reserveTokens = contextWindow - at.
    Uses the best-known/largest pi model context window as a reference when unknown."""
    window = _pi_reference_window(at, model)
    return max(0, min(window, window - max(0, int(at))))


def _sync_pi_autocompact(mode: str, at: int) -> str:
    """Auto mode: write pi-coding-agent's compaction config so pi compacts itself.

    pi exposes compaction.enabled / compaction.reserveTokens in ~/.pi/agent/settings.json
    (docs/compaction.md, "Settings": enabled/reserveTokens/keepRecentTokens; "When It
    Triggers": contextTokens > contextWindow - reserveTokens). So the config path is used;
    no wake-event fallback is needed. Leaves user-set values alone unless Subway set them
    (tracked in config.json as pi_autocompact_set)."""
    path = _pi_settings_file()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return ""
    except FileNotFoundError:
        data = {}
    except Exception:
        return " Couldn't read pi settings, so pi keeps its own compaction point."
    comp = data.get("compaction")
    if not isinstance(comp, dict):
        comp = {}
    cfg = _s._load_json("config.json")
    ours = cfg.get("pi_autocompact_set") if isinstance(cfg.get("pi_autocompact_set"), dict) else {}
    our_enabled = ours.get("enabled")
    our_reserve = ours.get("reserveTokens")
    cur_enabled = comp.get("enabled")
    cur_reserve = comp.get("reserveTokens")
    if mode == "auto":
        if (cur_enabled is not None and cur_enabled != our_enabled) or (
                cur_reserve is not None and our_reserve is not None and cur_reserve != our_reserve):
            return " pi already has its own compaction settings, so Subway left them alone."
        reserve = _pi_reserve_tokens_for_at(at)
        comp["enabled"] = True
        comp["reserveTokens"] = reserve
        # One trigger for every model pi actually reports, so a small-window model is not
        # asked to compact after its window is already gone, and a 1M model compacts at
        # Subway's point instead of app-wide default. modelOverrides keys are exact,
        # case-sensitive "provider/modelId" strings (settings.schema.json).
        overrides = dict(comp.get("modelOverrides") or {})
        our_overrides = dict(ours.get("modelOverrides") or {})
        try:
            known = _s._pi_models(block=False) or []
        except Exception:
            known = []
        for m in known:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "").strip()
            ctx = _parse_ctx_size(m.get("context")) or _parse_ctx_size(m.get("contextWindow"))
            if not mid or ctx <= 0:
                continue
            prior = overrides.get(mid) if isinstance(overrides.get(mid), dict) else {}
            prior_res = prior.get("reserveTokens")
            stale_impossible = isinstance(prior_res, (int, float)) and prior_res >= ctx
            if ctx <= int(at):
                # Subway's point sits above this model's window, so an override could only
                # be 0 ("never compact") — worse than pi's own default. Remove any impossible
                # (>= ctx) or prior Subway-owned override so pi doesn't compact on turn 1.
                if stale_impossible or (prior_res is not None and mid in our_overrides):
                    rest = {k: v for k, v in prior.items() if k != "reserveTokens"}
                    if rest:
                        overrides[mid] = rest
                    else:
                        overrides.pop(mid, None)
                    our_overrides.pop(mid, None)
                continue
            # Leave a sane value the user chose themselves alone (models Subway never managed),
            # but always update Subway-managed models and heal impossible reserveTokens >= ctx.
            if prior_res is not None and mid not in our_overrides and not stale_impossible:
                continue
            overrides[mid] = {**prior, "reserveTokens": ctx - int(at)}
            our_overrides[mid] = overrides[mid]["reserveTokens"]
        known_ids = {str(m.get("id") or "").strip() for m in known if isinstance(m, dict)}
        for mid in list(overrides.keys()):
            if mid in known_ids:
                continue
            entry = overrides.get(mid)
            res_v = entry.get("reserveTokens") if isinstance(entry, dict) else None
            if isinstance(res_v, (int, float)) and (res_v == our_overrides.get(mid) or res_v >= 500_000):
                rest = {k: v for k, v in entry.items() if k != "reserveTokens"}
                if rest:
                    overrides[mid] = rest
                else:
                    overrides.pop(mid, None)
                our_overrides.pop(mid, None)
        if overrides:
            comp["modelOverrides"] = overrides
        else:
            comp.pop("modelOverrides", None)
        data["compaction"] = comp
        cfg["pi_autocompact_set"] = {"enabled": True, "reserveTokens": reserve, "at": at,
                                     "modelOverrides": our_overrides}
        note = (f" pi compacts by itself near Subway's point (reserveTokens={reserve:,}, ~{at:,} tokens ref; "
                f"{len(overrides)} per-model overrides).")
    else:
        if not ours:
            return ""
        # Restore only values Subway set; preserve unrelated compaction keys.
        changed = False
        if cur_enabled == our_enabled and our_enabled is not None:
            if mode == "never":
                comp["enabled"] = False
                cfg["pi_autocompact_set"] = {**ours, "enabled": False}
            else:
                comp.pop("enabled", None)
            changed = True
        if cur_reserve == our_reserve and our_reserve is not None:
            comp.pop("reserveTokens", None)
            changed = True
        our_model_overrides = ours.get("modelOverrides") or {}
        cur_overrides = comp.get("modelOverrides")
        if isinstance(cur_overrides, dict) and our_model_overrides:
            kept = {}
            for mid, entry in cur_overrides.items():
                ours_mid = our_model_overrides.get(mid)
                if isinstance(entry, dict) and ours_mid is not None and entry.get("reserveTokens") == ours_mid:
                    rest = {k: v for k, v in entry.items() if k != "reserveTokens"}
                    if rest:
                        kept[mid] = rest
                    continue
                kept[mid] = entry
            if kept:
                comp["modelOverrides"] = kept
            else:
                comp.pop("modelOverrides", None)
            changed = True
        if not changed:
            return ""
        if comp:
            data["compaction"] = comp
        else:
            data.pop("compaction", None)
        if mode != "never":
            cfg.pop("pi_autocompact_set", None)
        note = " pi's compaction settings are back to their default." if mode != "never" else " pi auto-compaction disabled by Subway."
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".subway.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        return " Couldn't update pi settings."
    _s._save_json("config.json", cfg)
    return note


def _enqueue_pi_compact_wake(text: str = "/compact", station: str = "") -> bool:
    """Fallback: enqueue a wake event whose text is /compact for the subway-wake extension.

    subway-wake.js drains ~/.subway/wake_spools/<station>.jsonl and injects events
    as user messages via pi.sendUserMessage (agent_end / /subway-wake). Used only when pi
    exposes no supported auto-compaction config key (it does; see _sync_pi_autocompact)."""
    station = str(station or "").strip() or os.environ.get("SUBWAY_STATION_ID", "").strip()
    if not station:
        try:
            spath = os.path.join(getattr(_s, "SUBWAY_DIR", os.path.join(getattr(_s, "HOME", os.path.expanduser("~")), ".subway")),
                                 "station_id.txt")
            if os.path.isfile(spath):
                with open(spath, "r", encoding="utf-8") as f:
                    station = f.read().strip()
        except Exception:
            station = ""
    if not station:
        try:
            ident = _s.detect_self()
            if ident and ident.get("source") == "pi" and ident.get("id"):
                station = str(ident["id"])
        except Exception:
            station = ""
    if not station:
        return False
    try:
        from wake_driver import WakeEvent, wake_spool_enqueue
        return bool(wake_spool_enqueue(station, WakeEvent(kind="compaction", text=text)))
    except Exception:
        return False


def _sync_claude_autocompact(mode: str, at: int) -> str:
    """Auto mode: set Claude Code's own autoCompactWindow so Claude Code compacts by itself near `at` tokens.
    Leaves a value the user set themselves alone, and removes only the value Subway set."""
    path = _s._claude_settings_file()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return ""
    except FileNotFoundError:
        data = {}
    except Exception:
        return " Couldn't read Claude Code's settings, so Claude Code keeps its own compaction point."
    cfg = _s._load_json("config.json")
    ours = cfg.get("claude_autocompact_set")
    current = data.get("autoCompactWindow")
    if mode == "auto":
        if current is not None and current != ours:
            return f" Claude Code already has its own compaction point ({current:,} tokens), so Subway left it alone."
        data["autoCompactWindow"] = at
        cfg["claude_autocompact_set"] = at
        note = f" Claude Code now compacts by itself near {at:,} tokens."
    else:
        if current is None or current != ours:
            return ""
        data.pop("autoCompactWindow", None)
        cfg.pop("claude_autocompact_set", None)
        note = " Claude Code's compaction point is back to its default."
    try:
        tmp = path + ".subway.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        return " Couldn't update Claude Code's settings."
    _s._save_json("config.json", cfg)
    return note


def set_compaction(mode: str, at: Optional[int] = None) -> str:
    m = (mode or "").lower().strip()
    if m not in ("suggest", "auto", "never"):
        return f"Error: compaction mode must be one of 'suggest', 'auto', 'never', got '{mode}'."
    with _s._state_lock("config"):
        data = _s._load_json("config.json")
        data["compaction"] = m
        if at is not None:
            data["compact_at_tokens"] = max(100000, min(1000000, int(at)))
        _s._save_json("config.json", data)
        note = _s._sync_claude_autocompact(m, _s.compact_at_tokens())
        pi_note = _sync_pi_autocompact(m, _s.compact_at_tokens())
    return f"[COMPACTION] Compaction mode set to '{m}', at {_s.compact_at_tokens():,} tokens.{note}{pi_note}"


def _pi_session_cwd(path: str) -> str:
    """Read pi session header cwd/project without parsing the full transcript."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for _ in range(20):
                line = f.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    ent = json.loads(line)
                except Exception:
                    continue
                if isinstance(ent, dict) and ent.get("type") == "session":
                    return str(ent.get("cwd") or ent.get("project") or "")
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            head = f.read(8192)
        m = re.search(r'"type"\s*:\s*"session".*?"cwd"\s*:\s*"([^"]*)"', head, re.S)
        if m:
            return m.group(1)
        m = re.search(r'"cwd"\s*:\s*"([^"]*)"', head)
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


def _pi_newest_session_for_cwd(cwd: str) -> Optional[str]:
    """Newest pi/DeepAI session transcript whose header cwd matches `cwd`."""
    want = os.path.realpath(cwd or os.getcwd())
    try:
        candidates = _s.pi_files(include_subagents=False) if hasattr(_s, "pi_files") else []
    except Exception:
        candidates = []
    if not candidates:
        return None
    best: Optional[Tuple[float, str]] = None
    for path in candidates:
        try:
            scwd = _pi_session_cwd(path)
            if scwd:
                try:
                    if os.path.realpath(scwd) != want:
                        continue
                except Exception:
                    if os.path.normpath(scwd) != os.path.normpath(want):
                        continue
            else:
                # No header cwd: only consider if path hints at this project? Skip to avoid false matches.
                continue
            mt = os.path.getmtime(path)
            if best is None or mt > best[0]:
                best = (mt, path)
        except Exception:
            continue
    return best[1] if best else None


def _pi_usage_tokens(usage: Any) -> Optional[int]:
    """Extract context-ish token count from a pi usage dict (spec: totalTokens, else last assistant usage)."""
    if not isinstance(usage, dict):
        return None
    total = usage.get("totalTokens")
    if isinstance(total, (int, float)) and total >= 0:
        return int(total)
    total = usage.get("total_tokens")
    if isinstance(total, (int, float)) and total >= 0:
        return int(total)
    inp = usage.get("input")
    if inp is None:
        inp = usage.get("input_tokens")
    cread = usage.get("cacheRead")
    if cread is None:
        cread = usage.get("cache_read_input_tokens")
    cwrite = usage.get("cacheWrite")
    if cwrite is None:
        cwrite = usage.get("cache_creation_input_tokens")
    if inp is None and cread is None and cwrite is None:
        return None
    return int(inp or 0) + int(cread or 0) + int(cwrite or 0)


def _pi_context_tokens(usage: Any) -> Optional[int]:
    """Tokens actually resent on the LAST request: input + cacheRead + cacheWrite.

    pi's `totalTokens` is cumulative for the whole session, so using it as "context
    used" makes an old chat look permanently over budget. Claude Code's transcript is
    measured the same way (input + cache_read + cache_creation on the last assistant
    message), so this keeps the two clients on one definition.
    """
    if not isinstance(usage, dict):
        return None
    inp = usage.get("input")
    if inp is None:
        inp = usage.get("input_tokens")
    cread = usage.get("cacheRead")
    if cread is None:
        cread = usage.get("cache_read_input_tokens")
    cwrite = usage.get("cacheWrite")
    if cwrite is None:
        cwrite = usage.get("cache_creation_input_tokens")
    if inp is None and cread is None and cwrite is None:
        return None
    total = int(inp or 0) + int(cread or 0) + int(cwrite or 0)
    if total:
        return total
    # Present but all zero means the provider reported no per-request breakdown, so
    # fall back to the session total rather than claiming an empty context.
    fallback = usage.get("totalTokens")
    if fallback is None:
        fallback = usage.get("total_tokens")
    if isinstance(fallback, (int, float)) and fallback > 0:
        return int(fallback)
    return 0


def _pi_chat_context_usage(session_id: Optional[str] = None) -> Tuple[Optional[int], int]:
    """Estimate pi/DeepAI context from the newest session transcript for this cwd (or session_id).

    Uses the last assistant message's usage.totalTokens when present, else input+cache fields.
    Context limit comes from _pi_models() when available, else 200000 (documented default)."""
    path = None
    if session_id:
        # Only transcript paths count as paths (F3): an arbitrary file passed as a chat id
        # used to become an existence/size oracle. Real transcripts are .jsonl.
        if os.path.isfile(session_id) and str(session_id).endswith(".jsonl"):
            path = session_id
        else:
            # Resolve by pi session id.
            try:
                for candidate in (_s.pi_files(include_subagents=True) if hasattr(_s, "pi_files") else []):
                    if os.path.basename(candidate).startswith(str(session_id)) or str(session_id) in os.path.basename(candidate):
                        path = candidate
                        break
                    scwd = _pi_session_cwd(candidate)
                    _ = scwd  # header read is cheap enough when few candidates match; keep simple
                if not path and hasattr(_s, "pi_list"):
                    for meta in _s.pi_list(include_subagents=True) or []:
                        if str(meta.get("id") or "") == str(session_id):
                            path = meta.get("path")
                            break
            except Exception:
                path = None
    if not path:
        ident = None
        try:
            ident = _s.detect_self()
        except Exception:
            ident = None
        if ident and ident.get("source") == "pi" and ident.get("id"):
            try:
                for meta in (_s.pi_list(include_subagents=True) if hasattr(_s, "pi_list") else []) or []:
                    if str(meta.get("id") or "") == str(ident["id"]):
                        path = meta.get("path")
                        break
            except Exception:
                path = None
        if not path and ident and ident.get("source") == "pi":
            path = _pi_newest_session_for_cwd(os.getcwd())
    if not path:
        path = _pi_newest_session_for_cwd(os.getcwd())
    if not path or not os.path.exists(path):
        return None, _PI_COMPACT_DEFAULT_WINDOW

    last_tokens: Optional[int] = None
    model: Optional[str] = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ent = json.loads(line)
                except Exception:
                    continue
                if not isinstance(ent, dict):
                    continue
                msg = ent.get("message") if isinstance(ent.get("message"), dict) else {}
                role = str(msg.get("role") or ent.get("role") or "")
                etype = str(ent.get("type") or "")
                usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else (ent.get("usage") if isinstance(ent.get("usage"), dict) else None)
                if role == "assistant" or etype == "assistant":
                    toks = _pi_context_tokens(usage)
                    if toks is None:
                        toks = _pi_usage_tokens(usage)
                    if toks is not None:
                        last_tokens = toks
                    m = msg.get("model") or ent.get("model")
                    if m:
                        model = str(m)
                elif usage is not None and (role == "assistant" or "assistant" in etype):
                    toks = _pi_context_tokens(usage)
                    if toks is None:
                        toks = _pi_usage_tokens(usage)
                    if toks is not None:
                        last_tokens = toks
    except Exception:
        pass
    # Never widen the window to fit the measurement: that made used == window and
    # pinned every long chat at "100% of context" so the threshold never fired.
    window = _pi_model_context_limit(model)
    return last_tokens, window


def chat_context_usage(session_id: Optional[str] = None) -> Tuple[Optional[int], int]:
    """Measure the chat's context: for Claude Code, the last assistant message's
    input_tokens + cache_read_input_tokens + cache_creation_input_tokens in the transcript;
    window 200000 unless the model name has [1m]. For pi/DeepAI, uses the newest session
    transcript for this cwd (or session_id) and usage.totalTokens / last assistant usage."""
    path = None
    if session_id:
        # Same .jsonl restriction as the pi reader (F3): a raw path is only honoured for
        # transcript files, so an arbitrary file id stays a 404, not an oracle.
        if os.path.isfile(session_id) and str(session_id).endswith(".jsonl"):
            path = session_id
        else:
            matches = glob.glob(os.path.join(_s.CLAUDE_DIR, "projects", "*", f"{session_id}.jsonl"))
            if matches:
                path = matches[0]
    if not path:
        ident = _s.detect_self()
        if ident and ident.get("source") == "claude" and ident.get("id"):
            matches = glob.glob(os.path.join(_s.CLAUDE_DIR, "projects", "*", f"{ident['id']}.jsonl"))
            if matches:
                path = matches[0]

    if not path or not os.path.exists(path):
        # pi/DeepAI: Claude path not found; estimate from pi transcript when applicable.
        return _pi_chat_context_usage(session_id)

    last_tokens: Optional[int] = None
    biggest = 0  # The largest context this chat ever had: survives compaction.
    window = 200000
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"assistant"' not in line and '"type":"assistant"' not in line:
                    continue
                try:
                    ent = json.loads(line)
                except Exception:
                    continue
                if ent.get("type") != "assistant":
                    continue
                msg = ent.get("message") if isinstance(ent.get("message"), dict) else ent
                usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else ent.get("usage")
                if isinstance(usage, dict):
                    inp = int(usage.get("input_tokens") or 0)
                    cread = int(usage.get("cache_read_input_tokens") or 0)
                    ccreate = int(usage.get("cache_creation_input_tokens") or 0)
                    last_tokens = inp + cread + ccreate
                    biggest = max(biggest, last_tokens)
                model = str(msg.get("model") or ent.get("model") or "")
                if "[1m]" in model.lower() or "1m" in model.lower():
                    window = 1000000
                elif model:
                    window = 200000
    except Exception:
        pass
    if biggest > window:
        window = 1000000  # A context ever bigger than 200K proves the larger window, even after compaction.
    if last_tokens is None:
        # Not a Claude transcript; try pi (e.g. explicit .jsonl path under pi roots).
        pi_used, pi_window = _pi_chat_context_usage(session_id or path)
        if pi_used is not None:
            return pi_used, pi_window
    return last_tokens, window


def compaction_threshold_pct(prompt: str) -> float:
    """Threshold: 60% of window when estimate_complexity on latest user prompt is high, else 75%."""
    est = _s.estimate_complexity(prompt)
    if est.get("tier") in ("high", "frontier") or est.get("effort") in ("high", "max"):
        return 60.0
    return 75.0


def compaction_threshold(prompt: str, window: int = 200000,
                         session_id: Optional[str] = None) -> int:
    """The lower of a share of the window and the token point, since cost grows with the context.

    ``session_id`` is forwarded to ``compact_at_tokens`` so a per-thread override applies.
    """
    return min(int((_s.compaction_threshold_pct(prompt) / 100.0) * window),
               _s.compact_at_tokens(session_id))


def is_compaction_quiet(remaining_chat_budget: Optional[int], window: int = 200000) -> bool:
    """Stay quiet when the remaining chat budget is below half a window,
    because a fresh start would cost more than it saves."""
    if remaining_chat_budget is None:
        return False
    return remaining_chat_budget < (window / 2)


def compact_focus_line(track: str = "main", limit: int = 5) -> str:
    """Build a focus line from the latest ledger entries."""
    entries = _s.read_track_entries(track, limit=limit)
    items: List[str] = []
    for e in reversed(entries):
        decs = e.get("decisions")
        if isinstance(decs, list):
            for d in decs:
                s = str(d).strip()
                if s and s not in items:
                    items.append(s)
        elif isinstance(decs, str) and decs.strip():
            s = decs.strip()
            if s not in items:
                items.append(s)
        msg = (e.get("message") or "").strip()
        if msg and not msg.startswith(("[PERMISSION", "Compacted (")) and msg not in items:  # Records, not decisions.
            items.append(msg[:120])
        if len(items) >= 3:
            break
    return "keep " + "; ".join(items[:3]) if items else "keep the current task, its decisions and open items"


def _opencode_service() -> Tuple[str, Dict[str, str]]:
    """(base url, headers) of the running OpenCode service, or ("", {}) when it is not running."""
    service_path = os.path.join(_s.HOME, ".local", "state", "opencode", "service.json")
    try:
        with open(service_path, "r", encoding="utf-8") as f:
            service = json.load(f)
    except Exception:
        return "", {}
    url = str(service.get("url") or "").rstrip("/")
    pwd = service.get("password")
    headers = {"Content-Type": "application/json"}
    if pwd:
        headers["Authorization"] = "Basic " + base64.b64encode(f"opencode:{pwd}".encode()).decode()
    return url, headers


def compact_opencode_session(sess_id: str, wdir: str = "") -> bool:
    """Compact one OpenCode session through its service: v2 serves /api/session/:id/compact, older builds /session/:id/compact."""
    url, headers = _opencode_service()
    sid = str(sess_id or "").strip()
    if not url or not sid:
        return False
    h = dict(headers)
    if wdir:
        h["x-opencode-directory"] = wdir
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for route in (f"/api/session/{sid}/compact", f"/session/{sid}/compact"):
        try:
            with opener.open(urllib.request.Request(url + route, method="POST", data=b"{}", headers=h), timeout=5):
                return True
        except Exception:
            continue
    return False


def compact_opencode_workers() -> bool:
    """Compact every running OpenCode worker's session."""
    compacted = False
    try:
        for w in _s._all_workers():
            if w.get("status") == "running" and (w.get("provider") or "").lower() == "opencode":
                sess_id = w.get("session_id") or w.get("id")
                wdir = w.get("worktree") or w.get("project_dir") or _s.HOME
                compacted = compact_opencode_session(str(sess_id or ""), str(wdir or "")) or compacted
    except Exception:
        return compacted
    return compacted


def _compact_requests_file(session_id: Optional[str] = None) -> str:
    sid = session_id or _s._self_id() or "unknown-chat"
    safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(sid))
    base = getattr(_s, "SUBWAY_DIR", os.path.join(os.path.expanduser("~"), ".subway"))
    return os.path.join(base, "compact_requests", safe + ".jsonl")


def _split_plan_path(thread_id: Optional[str] = None) -> str:
    """Where a thread's proposed split plan lives (safe name + hash suffix)."""
    tid = thread_id or _s._self_id() or "unknown-chat"
    base = getattr(_s, "SUBWAY_DIR", os.path.join(os.path.expanduser("~"), ".subway"))
    return os.path.join(base, "compaction_splits", threads.safe_name(str(tid)) + ".json")


def _save_split_plan(thread_id: Optional[str] = None, plan: Optional[Dict[str, Any]] = None) -> None:
    """Atomically persist a split plan under the shared ``compact`` state lock.

    Both ``_save_split_plan(thread_id, plan)`` and ``_save_split_plan(plan, thread_id)``
    are accepted; a bare plan dict uses its own ``thread_id``/``session_id``.
    Missing/invalid plans are ignored rather than raising at a compaction boundary.
    """
    if isinstance(thread_id, dict):  # tolerate (plan, thread_id) call order
        thread_id, plan = plan, thread_id
    if not isinstance(plan, dict):
        return
    if not thread_id:
        thread_id = plan.get("thread_id") or plan.get("session_id")
    path = _split_plan_path(thread_id)
    try:
        with _s._state_lock("compact"):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            _s._write_json_atomic(path, plan)
    except OSError:
        pass


def _load_split_plan(thread_id: Optional[str] = None) -> Dict[str, Any]:
    """Read a split plan; missing, corrupt or non-object files yield an empty plan."""
    path = _split_plan_path(thread_id)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except (OSError, ValueError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def request_chat_compaction(session_id: Optional[str] = None, reason: str = "threshold",
                            instructions: str = "", min_gap: float = 1800.0) -> str:
    """Queue a real compaction request for this chat's client to execute.

    This is the missing half of autocompaction: Subway could measure and warn, but the
    only actor that can actually compact a pi chat is pi itself. The wake extension
    drains this queue and calls `/compact`, so a threshold crossing becomes a completed
    compaction instead of a notice the model may never read.

    Returns the queue path when a request was written, else "".
    """
    path = _compact_requests_file(session_id)
    now = time.time()
    try:
        if os.path.isfile(path):
            last_ts = 0.0
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        last_ts = max(last_ts, float(json.loads(line).get("ts") or 0))
                    except (ValueError, TypeError, json.JSONDecodeError):
                        continue
            if min_gap and (now - last_ts) < min_gap:
                return ""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rec = {"ts": now, "reason": reason, "instructions": (instructions or "").strip(),
               "session_id": session_id or _s._self_id() or ""}
        with _s._state_lock("compact"):
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
        return path
    except OSError:
        return ""


def pending_compaction_requests(session_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Peek at queued compaction requests (does not consume them)."""
    path = _compact_requests_file(session_id)
    out: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return []
    return out


def clear_compaction_requests(session_id: Optional[str] = None) -> None:
    """Consume the queue once the client has actually started the compaction."""
    path = _compact_requests_file(session_id)
    try:
        with _s._state_lock("compact"):
            if os.path.isfile(path):
                os.remove(path)
    except OSError:
        pass


def _segment_count(session_id: Optional[str]) -> int:
    try:
        chat = resolve(session_id or "", strict=False)
        return int(chat_segments_info(chat, "latest")[2])
    except Exception:
        return -1


def _auto_split(session_id: Optional[str]) -> str:
    """Auto mode: split a multi-highlight chat into threads once per compaction era; return the compact index (or '')."""
    sid = str(session_id or "")
    era = _segment_count(sid)
    prev = _load_split_plan(sid) or {}
    if prev.get("status") == "executed" and prev.get("era") == era and era >= 0:
        return str(prev.get("compact_index_markdown") or "")  # already split this era: never spin twice
    plan = plan_compaction_split(sid)
    if not (isinstance(plan, dict) and plan.get("split_needed")) or plan.get("excluded"):
        return ""  # single highlight: today's path
    res = execute_compaction_split(sid, auto=True)
    saved = _load_split_plan(sid) or {}
    saved["era"] = era
    tid = str(saved.get("thread_id") or sid)
    _save_split_plan(tid, saved)
    if res.get("spun") or res.get("continued"):
        try:
            from cli_tools.chats import _emit_split_manifest, _split_manifest_era
            m_era = _split_manifest_era(tid)
            hls = [h for h in (saved.get("highlights") or []) if isinstance(h, dict) and h.get("status") in ("spun", "continued")]
            summary = str(res.get("index") or saved.get("compact_index_markdown") or "")
            _emit_split_manifest(tid, m_era, m_era, "spun", highlights=hls, summary=summary)
            _emit_split_manifest(tid, m_era, m_era + 1, "compacted", highlights=hls, summary=summary)
        except Exception:
            pass
    return str(res.get("index") or "") if (res.get("spun") or res.get("continued")) else ""


def _resolve_agy_cid(project_dir: str = "") -> str:
    """Resolve the active Antigravity conversation id via chat_readers.dispatch / wake_driver."""
    try:
        import chat_readers.dispatch as _cd
        fn = getattr(_cd, "resolve_agy_conversation", None)
        if callable(fn):
            return str(fn(project_dir, allow_busy=True) or "").strip()
    except Exception:
        pass
    try:
        from wake_driver import resolve_agy_conversation
        return str(resolve_agy_conversation(project_dir, allow_busy=True) or "").strip()
    except Exception:
        return ""


def _queue_compact_note(session_id: Optional[str], instructions: str) -> bool:
    """Queue a mailbox note carrying compaction instructions; fall back to direct inbox append."""
    sid = str(session_id or _s._self_id() or "").strip()
    if not sid:
        return False
    text = f"[COMPACT] {instructions}".strip() if instructions else "[COMPACT] Context compaction requested."
    try:
        from cli_tools import notes as _notes
        _notes.t_send_note(to=sid, text=text, from_chat="subway-compaction", _wake_offline=False)
        return True
    except Exception:
        pass
    try:
        _s._ensure_subway_dir()
        inbox_dir = os.path.join(_s.SUBWAY_DIR, "inbox")
        os.makedirs(inbox_dir, exist_ok=True)
        inbox_path = os.path.join(inbox_dir, f"{sid}.jsonl")
        rec = {
            "ts": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "from": "subway-compaction",
            "text": text,
        }
        with _s._state_lock("inbox"):
            with open(inbox_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
        return True
    except Exception:
        return False


def _save_pending_compact_index(session_id: Optional[str], instructions: str) -> None:
    """Persist ``compact_index_pending`` on the thread's split plan so the index is never lost."""
    sid = str(session_id or _s._self_id() or "").strip()
    if not sid:
        return
    plan = _load_split_plan(sid) or {}
    if not plan.get("thread_id"):
        plan["thread_id"] = sid
    plan["compact_index_pending"] = instructions
    _save_split_plan(sid, plan)


def _chat_project_dir(session_id: str) -> str:
    """The chat's project folder when Subway can resolve it, else ""."""
    try:
        c = _s.resolve(str(session_id or ""), "", "") or {}
        return str(c.get("project_dir") or c.get("cwd") or "")
    except Exception:
        return ""


def _dispatch_provider_compact(session_id: Optional[str], provider: str,
                               instructions: str = "") -> Dict[str, Any]:
    """Dispatch compaction through the provider's native path, never losing the compact index."""
    prov = str(provider or "").strip().lower()
    inst = str(instructions or "").strip()
    sid = str(session_id or _s._self_id() or "").strip()
    try:
        if prov == "claude":
            req_path = request_chat_compaction(session_id, reason="threshold", instructions=inst)
            _sync_claude_autocompact("auto", _s.compact_at_tokens())
            return {"ok": True, "provider": prov, "method": "claude", "fallback": False, "path": req_path}
        if prov in ("pi", "opencode") and inst:  # their compactors take no instructions: carry the index as a note
            _save_pending_compact_index(sid, inst); _queue_compact_note(sid, inst)
        if prov == "pi":
            # The threshold sync covers later turns; the wake makes this chat compact now.
            note = _sync_pi_autocompact("auto", _s.compact_at_tokens())
            woke = _enqueue_pi_compact_wake("/compact", station=sid)
            return {"ok": True, "provider": prov, "method": "pi", "fallback": False, "note": note, "woke": woke}
        if prov == "opencode":
            if not compact_opencode_session(sid, _chat_project_dir(sid)):
                raise RuntimeError("opencode service not running or session not found")
            return {"ok": True, "provider": prov, "method": "opencode", "fallback": False}
        if prov == "antigravity":
            from system import binary_discovery
            agy_bin = binary_discovery.find_agy_binary()
            if not agy_bin:
                raise RuntimeError("agy binary not found")
            cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip() or _resolve_agy_cid(os.getcwd())
            if not cid:
                raise RuntimeError("antigravity conversation id unresolved")
            prompt_arg = f"/compact {inst}".strip() if inst else "/compact"
            proc = subprocess.run(
                [agy_bin, "-p", prompt_arg, "--conversation", cid],
                capture_output=True, text=True, timeout=30,
            )
            if getattr(proc, "returncode", 1) != 0:
                raise RuntimeError(f"agy exited {getattr(proc, 'returncode', 1)}")
            return {
                "ok": True, "provider": prov, "method": "antigravity_cli",
                "fallback": False, "conversation_id": cid,
            }
        # copilot / local / custom / unknown
        if not _queue_compact_note(sid, inst):
            raise RuntimeError("failed to queue mailbox note")
        return {
            "ok": True, "provider": prov or "unknown", "method": "mailbox_note",
            "fallback": False, "note_queued": True,
        }
    except Exception as exc:
        _save_pending_compact_index(sid, inst)
        note_queued = _queue_compact_note(sid, inst)
        return {
            "ok": False, "provider": prov or "unknown", "method": "fallback_note",
            "fallback": True, "note_queued": note_queued, "error": str(exc),
        }


def compaction_notice(session_id: Optional[str] = None, prompt: str = "") -> Optional[str]:
    mode = _s.get_compaction(session_id)
    if mode == "never":
        return None

    usage, window = _s.chat_context_usage(session_id)
    if usage is None or window <= 0:
        return None

    thresh_pct = _s.compaction_threshold_pct(prompt)
    thresh_tokens = _s.compaction_threshold(prompt, window, session_id)

    cfg = _s._load_json("config.json")
    chat_limit, _scope = _s.chat_budget_for(session_id, cfg)
    if chat_limit:
        used_tokens = _s.chat_tokens_used(session_id) or 0
        rem_budget = int(chat_limit) - used_tokens
        if _s.is_compaction_quiet(rem_budget, window):
            return None

    if usage < thresh_tokens:
        return None

    # Suggest mode: analyse this boundary once, persist a proposed split plan and
    # surface its highlights in the notice.  This is read-only with respect to
    # workers -- the user picks highlights later (split_compaction / HUD).  Never
    # and single-highlight paths keep the standard single-thread behaviour below.
    plan: Optional[Dict[str, Any]] = None
    highlights: List[Dict[str, Any]] = []
    if mode == "suggest":
        try:
            plan = plan_compaction_split(session_id)
        except Exception:
            plan = None
        if isinstance(plan, dict) and plan.get("split_needed"):
            raw = plan.get("highlights")
            if isinstance(raw, list):
                highlights = [h for h in raw if isinstance(h, dict)]

    pct = (usage / window) * 100.0
    level = 90 if pct >= 90 else (80 if pct >= 80 else (75 if (pct >= 75 and thresh_pct <= 75) else 60))
    level = f"{level}|{usage // 100000}"  # Warn again for every 100K more, not only at window shares.
    sid = session_id or _s._self_id() or "unknown-chat"
    key = f"compaction_warning|{sid}|{level}"
    now = time.time()
    with _s._state_lock("pings"):
        sent = _s._load_json("limit_pings.json")
        if key in sent:
            return None
        sent[key] = now
        _s._save_json("limit_pings.json", {k: v for k, v in sent.items() if now - v < 8 * 86400})

    # Auto mode: ask the client to compact for real, instead of only warning the model.
    # Runs AFTER the limit_pings dedupe gate so a long chat is not spammed with /compact
    # on every turn.
    if mode == "auto":
        instructions = compact_focus_line()
        try:
            instructions = _auto_split(session_id) or instructions
        except Exception:
            pass
        provider = ""
        try:
            chat = resolve(session_id or "", strict=False)
            if isinstance(chat, dict):
                provider = str(chat.get("provider") or chat.get("source") or "").strip().lower()
        except Exception:
            provider = ""
        if not provider:
            provider = "claude"
        try:
            _dispatch_provider_compact(session_id, provider, instructions)
        except Exception:
            pass

    focus = _s.compact_focus_line()
    x_pct = int(round(pct))
    if highlights:
        ids = [str(h.get("id") or f"hl_{i + 1}") for i, h in enumerate(highlights)]
        msg = (f"This chat holds {usage // 1000:,}K tokens of context ({x_pct}% of its window), "
               f"re-read on every turn. It spans {len(highlights)} open highlights; a proposed split was saved "
               f"(status=proposed). Call split_compaction(action='spin', ids={ids!r}) or pick in the "
               f"HUD, then compact into the index.")
        for hid, hl in zip(ids, highlights):
            title = str(hl.get("title") or hl.get("goal") or "").strip()
            if title:
                msg += f"\n  [{hid}] {title}"
    else:
        msg = (f"This chat holds {usage // 1000:,}K tokens of context ({x_pct}% of its window), re-read on every turn. "
               f"Compact now: /compact {focus}")
    _s.notify_desktop_event(key, "Subway", msg)

    if mode == "auto":
        at = _s.compact_at_tokens(session_id)
        # Say what actually happens per line, not a blanket "can't": Claude Code honours
        # autoCompactWindow, and pi honours compaction.modelOverrides reserveTokens, both
        # written by set_compaction. Only opencode workers are compacted by us directly.
        msg += (f". Auto mode is on: your client compacts by itself near {at:,} tokens "
                f"(Claude Code via autoCompactWindow, pi via compaction reserveTokens in its own settings.json)")
        _s.compact_opencode_workers()

    return msg


# --- Split planning (suggest mode; analysis + persistence only) -----------------
# These thin seams keep every cross-module call patchable at either layer: tests
# and callers may replace the name here or the server export it delegates to.

def resolve(ident: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _s.resolve(ident, *args, **kwargs)


def chat_segments_info(chat: Dict[str, Any], segment: str = "latest", *args: Any, **kwargs: Any) -> Any:
    return _s.chat_segments_info(chat, segment, *args, **kwargs)


def to_exchanges(turns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return _s.to_exchanges(turns)


def read_track_entries(track: str = "main", limit: int = 50, *args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
    return _s.read_track_entries(track, limit, *args, **kwargs)


def extract_highlights(exchanges: Any, track_entries: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """Patchable seam for the deterministic U2 extractor."""
    try:
        from chat_readers.render import extract_highlights as _impl
    except Exception:
        _impl = None
    fn = getattr(_s, "extract_highlights", None) or _impl
    if fn is None:
        return {"split_needed": False, "highlights": [], "finished_summary": []}
    return fn(exchanges, track_entries, **kwargs) or {}


def _split_settings_snapshot(chat: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Snapshot the parent's constraints for later children; never widen them."""
    cfg = cfg if isinstance(cfg, dict) else {}

    def pick(key: str) -> Any:
        value = chat.get(key)
        return cfg.get(key) if value is None else value

    def num(key: str) -> Optional[int]:
        value = pick(key)
        if value in (None, ""):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    return {
        "permission_mode": str(pick("permission_mode") or "ask"),
        "terminal_mode": str(pick("terminal_mode") or "ask"),
        "max_tokens": num("max_tokens"),
        "max_seconds": num("max_seconds"),
        "private": bool(pick("private") or False),
        "isolate": bool(pick("isolate") if pick("isolate") is not None else True),
        "requested_by": str(pick("requested_by") or ""),
        "paid_by": str(pick("paid_by") or ""),
        "launcher": pick("launcher"),
    }


def _render_proposed_index(thread_id: str, highlights: List[Dict[str, Any]],
                           finished: List[str]) -> str:
    lines = [f"## Compacted Project Index (Thread `{thread_id}`)", "### Finished Work"]
    lines.extend(f"- {line}" for line in finished[:10] if line)
    if not finished:
        lines.append("- (none)")
    lines.append("### Proposed Highlight Threads")
    for hl in highlights[:8]:
        files = ", ".join(f"`{f}`" for f in (hl.get("files") or [])[:3])
        lines.append(f"- [{hl.get('id', 'hl')}] **{hl.get('title') or hl.get('goal') or 'Highlight'}** "
                     f"(proposed){' | files: ' + files if files else ''}")
    if not highlights:
        lines.append("- (none)")
    return "\n".join(lines)


def _collect_finished_work(base_dir: str, project_dir: str = "") -> List[str]:
    """Collect recent git commits and Done tasks for the finished-work summary."""
    finished: List[str] = []
    seen: Set[str] = set()

    def _add(line: Any) -> None:
        text = str(line or "").strip()
        if not text or text in seen:
            return
        seen.add(text)
        finished.append(text)

    cwd = project_dir or os.getcwd()
    try:
        proc = subprocess.run(
            ["git", "log", "-n", "10", "--oneline"],
            cwd=cwd, capture_output=True, text=True, timeout=3,
        )
        if proc.returncode == 0:
            for line in (proc.stdout or "").splitlines():
                _add(f"commit: {line}")
    except Exception:
        pass

    try:
        tasks_path = os.path.join(base_dir, "tasks.json")
        if os.path.exists(tasks_path):
            with open(tasks_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            tasks = data.get("tasks", data) if isinstance(data, dict) else data
            if isinstance(tasks, list):
                for task in tasks:
                    if not isinstance(task, dict):
                        continue
                    status = str(task.get("status") or task.get("state") or "").strip().lower()
                    if status == "done":
                        title = str(task.get("title") or task.get("name") or task.get("id") or "").strip()
                        if title:
                            _add(f"task done: {title}")
    except Exception:
        pass

    return finished[:20]


def _collect_board_highlights(base_dir: str) -> List[Dict[str, Any]]:
    """Collect open threads and blocked tasks as proposed highlights."""
    highlights: List[Dict[str, Any]] = []
    seen: Set[str] = set()

    def _add(title: Any, source: str) -> None:
        text = str(title or "").strip()
        if not text or text in seen:
            return
        seen.add(text)
        highlights.append({
            "title": text,
            "source": source,
            "status": "proposed",
            "disposition": None,
            "files": [],
        })

    tasks_path = os.path.join(base_dir, "tasks.json")
    threads_path = os.path.join(base_dir, "threads.json")
    has_tasks = os.path.exists(tasks_path)
    has_threads = os.path.exists(threads_path)
    if not has_tasks and not has_threads:
        return []

    found_any = False
    try:
        if has_threads:
            with open(threads_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            items = data.get("threads", data) if isinstance(data, dict) else data
            if isinstance(items, dict):
                items = list(items.values())
            if isinstance(items, list):
                if items:
                    found_any = True
                for th in items:
                    if not isinstance(th, dict):
                        continue
                    status = str(th.get("status") or th.get("state") or "").strip().lower()
                    if status in {"closed", "done", "archived"}:
                        continue
                    title = th.get("title") or th.get("name") or th.get("subject") or th.get("id")
                    _add(title, "thread")
    except Exception:
        pass

    try:
        if has_tasks:
            with open(tasks_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            tasks = data.get("tasks", data) if isinstance(data, dict) else data
            if isinstance(tasks, list):
                if tasks:
                    found_any = True
                for task in tasks:
                    if not isinstance(task, dict):
                        continue
                    status = str(task.get("status") or task.get("state") or "").strip().lower()
                    if status == "blocked":
                        title = task.get("title") or task.get("name") or task.get("id")
                        _add(title, "blocked_task")
    except Exception:
        pass

    if not found_any and not highlights:
        return []
    return highlights


def plan_compaction_split(session_id: Optional[str] = None, track: str = "main",
                          **kwargs: Any) -> Dict[str, Any]:
    """Analyse a chat into proposed split highlights and persist a `proposed` plan.

    Pure suggest-side work: resolve the chat, refuse excluded chats, read the
    latest segment plus recent track entries, extract highlights, snapshot
    settings/context and save the plan atomically.  It never spawns a worker,
    queues a compaction or calls an agent CLI.  Missing/corrupt inputs degrade
    to an empty, non-splitting plan so a compaction boundary cannot crash.
    """
    sid = str(session_id if session_id is not None else (_s._self_id() or "unknown-chat"))
    base = str(kwargs.get("base_dir") or getattr(_s, "SUBWAY_DIR", "")
               or os.path.join(os.path.expanduser("~"), ".subway"))
    clean_track = str(track or "main")
    now = time.time()

    chat: Dict[str, Any] = {}
    try:
        found = resolve(sid)
        if isinstance(found, dict):
            chat = found
    except Exception:
        pass

    tid = str(chat.get("id") or sid or "unknown-chat")
    plan: Dict[str, Any] = {
        "v": 1,
        "thread_id": tid,
        "source": str(chat.get("source") or chat.get("app") or ""),
        "project": str(chat.get("project") or ""),
        "track": clean_track,
        "created_at": now,
        "updated_at": now,
        "mode_at_plan": get_compaction(sid),
        "status": "proposed",
        "split_needed": False,
        "context_usage": {
            "used_tokens": None, "window_tokens": None, "threshold_tokens": None,
        },
        "settings_snapshot": _split_settings_snapshot(chat),
        "finished_summary": [],
        "highlights": [],
        "compact_index_markdown": "",
    }

    # Excluded apps/projects never participate in splitting (item 41).
    try:
        excluded = bool(threads.is_chat_excluded(chat, base_dir=base))
    except Exception:
        excluded = False
    if excluded:
        plan.update(status="excluded", refused=True, excluded=True,
                    reason="chat excluded from split planning")
        return plan

    # Context snapshot: silent providers report None; never fabricate a zero gauge.
    try:
        used, window = _s.chat_context_usage(sid)
    except Exception:
        used, window = None, 0
    used_i = int(used) if isinstance(used, (int, float)) else None
    window_i = int(window) if isinstance(window, (int, float)) and window > 0 else None
    threshold_i = None
    if window_i:
        try:
            threshold_i = int(_s.compaction_threshold("", window_i, sid))
        except Exception:
            pass
    plan["context_usage"] = {
        "used_tokens": used_i,
        "window_tokens": window_i,
        "threshold_tokens": threshold_i,
    }

    try:
        plan["settings_snapshot"] = _split_settings_snapshot(chat, _s._load_json("config.json"))
    except Exception:
        pass
    try:
        plan["mode_at_plan"] = get_compaction(sid)
    except Exception:
        pass

    turns: List[Dict[str, Any]] = []
    try:
        info = chat_segments_info(chat, "latest")
        turns = list(info[0] or []) if info else []
    except Exception:
        turns = []
    exchanges: List[Dict[str, Any]] = []
    try:
        exchanges = list(to_exchanges(turns) or [])
    except Exception:
        exchanges = []
    entries: List[Dict[str, Any]] = []
    try:
        entries = list(read_track_entries(clean_track, 50) or [])
    except Exception:
        entries = []

    result: Dict[str, Any] = {}
    try:
        result = extract_highlights(list(enumerate(exchanges)), entries)
    except Exception:
        result = {}
    if not isinstance(result, dict):
        result = {}

    raw_highlights = result.get("highlights") or []
    if not isinstance(raw_highlights, list):
        raw_highlights = []
    highlights: List[Dict[str, Any]] = []
    for n, item in enumerate(raw_highlights):
        if not isinstance(item, dict):
            continue
        hl = dict(item)
        hl.setdefault("id", f"hl_{n + 1}")
        hl["status"] = "proposed"
        hl.setdefault("disposition", None)
        # A topic with open questions needs you: Suggest offers a continuation chat, Auto opens one.
        hl["suggest"] = "continuation_chat" if hl.get("open_questions") else "thread"
        if not isinstance(hl.get("files"), list):
            hl["files"] = []
        highlights.append(hl)

    try:
        extra_highlights = _collect_board_highlights(base)
    except Exception:
        extra_highlights = []
    if extra_highlights:
        seen_titles = {str(h.get("title") or "").strip() for h in highlights}
        for hl in extra_highlights:
            title = str(hl.get("title") or "").strip()
            if not title or title in seen_titles:
                continue
            seen_titles.add(title)
            hl = dict(hl)
            hl.setdefault("id", f"hl_{len(highlights) + 1}")
            highlights.append(hl)
        for n, hl in enumerate(highlights):
            hl["id"] = f"hl_{n + 1}"

    finished_raw = result.get("finished_summary") or []
    if not isinstance(finished_raw, list):
        finished_raw = []
    finished = [str(line) for line in finished_raw[:20] if str(line).strip()]
    try:
        extra_finished = _collect_finished_work(base, str(chat.get("project") or ""))
    except Exception:
        extra_finished = []
    if extra_finished:
        seen_finished = set(finished)
        for line in extra_finished:
            if line in seen_finished:
                continue
            seen_finished.add(line)
            finished.append(line)
        finished = finished[:20]

    plan.update(
        status="proposed",
        split_needed=len(highlights) >= 2,
        highlights=highlights,
        finished_summary=finished,
        compact_index_markdown=_render_proposed_index(tid, highlights, finished),
        updated_at=time.time(),
    )
    _save_split_plan(tid, plan)
    return plan


def record_precompact_split(session_id=None, track="main", **kwargs: Any) -> Dict[str, Any]:
    """Record a split plan at the PreCompact boundary."""
    plan = plan_compaction_split(session_id, track=track, **kwargs)
    if isinstance(plan, dict):
        plan["precompact_recorded_at"] = time.time()
        tid = str(plan.get("thread_id") or session_id or "unknown-chat")
        excluded = bool(plan.get("excluded") or plan.get("status") == "excluded")
        if not excluded and not kwargs.get("no_persist", False):
            _save_split_plan(tid, plan)
    return plan


def _render_compact_index(plan: Dict[str, Any]) -> str:
    lines = [f"# Compact index for {plan.get('thread_id', '')}"]
    fin = plan.get("finished_summary") or []
    if fin:
        lines += ["", "## Finished"] + [f"- {x}" for x in fin]
    spun = [h for h in plan.get("highlights") or [] if h.get("status") == "spun"]
    if spun:
        lines += ["", "## Continued in threads"] + [f"- {h.get('title') or h.get('id')} -> {h.get('target_id')}" for h in spun]
    cont = [h for h in plan.get("highlights") or [] if h.get("status") == "continued"]
    if cont:
        lines += ["", "## Continued in chats"] + [f"- {h.get('title') or h.get('id')} -> {h.get('target_id')}" for h in cont]
    parked = [h for h in plan.get("highlights") or [] if h.get("status") == "parked"]
    if parked:
        lines += ["", "## Parked"] + [f"- {h.get('title') or h.get('id')} ({h.get('disposition') or 'parked'})" for h in parked]
    done = [
        h for h in plan.get("highlights") or []
        if isinstance(h, dict) and (h.get("completed_at") or h.get("status") not in (None, "proposed", "open", "spun", "parked", "continued"))
    ]
    if done:
        lines += ["", "## Completed"] + [
            f"- {h.get('title') or h.get('id')} -> {h.get('target_id')} ({h.get('status')})"
            + (f": {str(h.get('result_summary')).splitlines()[0][:120]}" if h.get("result_summary") else "")
            for h in done
        ]
    return "\n".join(lines)


def _split_parent(session_id: str) -> Tuple[str, str]:
    """(parent_thread_id, kind) for a chat: a spawned thread splits into its own children; an independent thread's splits stay independent."""
    try:
        from threads import spawn as _st
        reg = _st.registry()
        if session_id in reg:
            e = reg[session_id]
            return session_id, ("independent" if e.get("kind") == "independent" else "child")
        for tid, e in reg.items():
            if isinstance(e, dict) and session_id in (e.get("conversation_id"), e.get("conv_id"), e.get("session_id")):
                return tid, ("independent" if e.get("kind") == "independent" else "child")
    except Exception:
        pass
    return "", "child"


def _continuation_brief(tid: str, h: Dict[str, Any]) -> str:
    return "\n".join([
        f"You are picking up one topic from conversation {tid}, which was split at compaction.",
        "This is a live chat with the user, not a solo task: start by saying in two lines where this stands,",
        "then ask the open questions below one at a time and wait for the answers before acting.",
        f"Topic: {h.get('goal') or h.get('title')}",
        "Decisions so far: " + "; ".join(map(str, h.get("decisions") or [])),
        "Files: " + ", ".join(map(str, h.get("files") or [])),
        "Open questions: " + "; ".join(map(str, h.get("open_questions") or [])),
        "Done when: " + str(h.get("done_when") or ""),
    ])


# Caps for a split's threads when the parent set none: a split never runs unbounded.
SPLIT_DEFAULT_TOKENS = 300_000
SPLIT_DEFAULT_SECONDS = 3600


def execute_compaction_split(session_id: str, choose: Optional[List[str]] = None, track: str = "main",
                             auto: bool = False, continue_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    """Turn chosen highlights into threads with lineage, budget and permission gates (R17 U8).

    A topic that needs you becomes a continuation chat (a native chat of its provider, seeded with only that
    topic and linked back here): the ones in ``continue_ids``, and in Auto every topic with open questions."""
    import re as _re
    from threads import spawn as _st
    from threads import edges as _te
    from workers import lineage as _lin
    plan = _load_split_plan(session_id) or {}
    tid = str(plan.get("thread_id") or session_id)
    hls = [h for h in (plan.get("highlights") or []) if isinstance(h, dict)
           and h.get("status") in ("proposed", "open") and (not choose or h.get("id") in choose)]
    if not hls:
        return {"status": "nothing", "spun": [], "parked": []}
    snap = plan.get("settings_snapshot") or {}
    parent_tid, kind = _split_parent(tid)
    depth = (_st.thread_depth(parent_tid) + 1) if parent_tid else 0  # a main chat splits at lead fan-out
    link_parent = parent_tid or (tid if kind == "child" else "")  # children of a main chat point back at it
    cap = _lin.fanout_cap(depth)
    budget = _lin.split_budget(int(snap.get("max_tokens") or 0), min(len(hls), cap)) or SPLIT_DEFAULT_TOKENS
    max_secs = snap.get("max_seconds") or SPLIT_DEFAULT_SECONDS
    mode = str(snap.get("permission_mode") or "")
    # Never looser than the parent: plan/read-only pass through, anything else runs at ask. An empty
    # mode used to fall back to the user default (auto_approve), so a split worker ran unattended.
    perm = mode if mode in ("plan", "read-only", "readonly") else "ask"
    spun: List[str] = []
    parked: List[str] = []
    continued: List[str] = []
    want_chat = set(continue_ids or [])
    stop_reason = ""
    for h in hls:
        if (h.get("id") in want_chat or (auto and h.get("open_questions"))) and not snap.get("private"):
            res = str(_st.t_spin_thread(name=str(h.get("slug") or h["id"]), brief=_continuation_brief(tid, h),
                                        provider=str(h.get("provider") or "auto"), parent_thread_id=link_parent or tid,
                                        model=str(h.get("model") or ""), track=track, kind="independent",
                                        permission_mode=perm, max_tokens=budget, max_seconds=max_secs))
            m = _re.search(r"thread_id:\s*(\S+)", res)
            if not m:
                h["status"], h["disposition"] = "parked", res[:200]
                parked.append(h["id"])
                continue
            h["status"], h["disposition"], h["target_id"] = "continued", "continuation_chat", m.group(1)
            continued.append(m.group(1))
            with contextlib.suppress(Exception):
                _te.edge("split", tid, m.group(1), {"highlight": h["id"], "continuation": True})
            continue
        why = stop_reason
        if not why and snap.get("private"):
            why = "private chat: split by hand"
        if not why and len(spun) >= cap:
            why = f"fan-out cap {cap} at depth {depth}"
        if not why and auto:
            # Auto continues only topics with open questions (as continuation chats, above); a topic
            # without one is finished or the parent's own work, not something to restart unasked.
            why = "auto split continues open topics only; continue it by hand if it isn't done"
        if not why and h.get("open_questions") and mode == "ask":
            why = "open question needs you"
        if why:
            h["status"], h["disposition"] = "parked", why
            parked.append(h["id"])
            continue
        brief = "\n".join([
            f"Continue one part of conversation {tid} (split at compaction).",
            f"Goal: {h.get('goal') or h.get('title')}",
            "Decisions so far: " + "; ".join(map(str, h.get("decisions") or [])),
            "Files: " + ", ".join(map(str, h.get("files") or [])),
            "Done when: " + str(h.get("done_when") or ""),
            "Open questions: " + "; ".join(map(str, h.get("open_questions") or [])),
        ])
        res = str(_st.t_spin_thread(name=str(h.get("slug") or h["id"]), brief=brief, provider=str(h.get("provider") or "auto"),
                                    parent_thread_id=link_parent, permission_mode=perm, model=str(h.get("model") or ""),
                                    max_tokens=budget, max_seconds=max_secs, track=track, kind=kind,
                                    capabilities=["files:read", "files:write", "terminal:safe"]))
        m = _re.search(r"thread_id:\s*(\S+)", res)
        if not m:
            h["status"], h["disposition"] = "parked", res[:200]
            parked.append(h["id"])
            if "budget" in res.lower() or "depth" in res.lower():
                stop_reason = res[:120]
            continue
        h["status"], h["target_id"] = "spun", m.group(1)
        spun.append(m.group(1))
        try:
            _te.edge("split", tid, m.group(1), {"highlight": h["id"]})
        except Exception:
            pass
    plan["status"] = "executed"
    plan["compact_index_markdown"] = _render_compact_index(plan)
    plan["updated_at"] = time.time()
    _save_split_plan(tid, plan)
    return {"status": "executed", "spun": spun, "parked": parked, "continued": continued,
            "index": plan["compact_index_markdown"]}


def _retire_split_thread(target_id: str) -> bool:
    """Close and archive a split thread once its topic is done, unless it was given more to do since.

    Only a thread whose single run was the split's own, with an empty inbox and nothing running, is closed;
    its provider chat is archived so it leaves Home's chat counts but stays reachable from the split list."""
    tid = str(target_id or "").strip()
    if not tid:
        return False
    try:
        from threads import spawn as _st
        e = _st.registry().get(tid)
        if not isinstance(e, dict) or e.get("kind") == "independent":
            return False
        if str(e.get("status") or "") in ("stopped", "closed", "running", "starting"):
            return False
        if len(e.get("runs") or []) > 1 or e.get("inbox") or e.get("active_run"):
            return False
        _st.t_thread_close(tid, reason="split topic done", cascade=False)
        from threads import state as _ts
        base = getattr(_s, "SUBWAY_DIR", "")
        for cid in {tid, str(e.get("conversation") or ""), str(e.get("conversation_id") or "")} - {""}:
            with contextlib.suppress(Exception):
                _ts.apply_action(base, cid, "archive", True)
        with contextlib.suppress(Exception):
            _s.mark_hud_cache_stale()
        return True
    except Exception:
        return False


def update_split_index_on_finish(worker_id: str, status: str, summary: str) -> bool:
    """Update a parent's saved split plan when a spun worker finishes, then wake & broadcast (R17 U10)."""
    wid = str(worker_id or "").strip()
    if not wid:
        return False
    base = getattr(_s, "SUBWAY_DIR", os.path.join(os.path.expanduser("~"), ".subway"))
    splits_dir = os.path.join(base, "compaction_splits")
    if not os.path.isdir(splits_dir):
        return False

    matched_plan: Optional[Dict[str, Any]] = None
    matched_hl: Optional[Dict[str, Any]] = None
    now = time.time()
    with _s._state_lock("compact"):
        try:
            names = sorted(n for n in os.listdir(splits_dir) if n.endswith(".json"))
        except OSError:
            return False
        for fname in names:
            path = os.path.join(splits_dir, fname)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    plan = json.load(f)
            except (OSError, ValueError, UnicodeError):
                continue
            if not isinstance(plan, dict):
                continue
            highlights = plan.get("highlights")
            if not isinstance(highlights, list):
                continue
            for h in highlights:
                if isinstance(h, dict) and str(h.get("target_id") or "") == wid:
                    h["status"] = str(status or "completed")
                    h["result_summary"] = str(summary or "")
                    h["completed_at"] = now
                    matched_hl = h
                    break
            if matched_hl is not None:
                plan["compact_index_markdown"] = _render_compact_index(plan)
                plan["updated_at"] = now
                try:
                    _s._write_json_atomic(path, plan)
                except OSError:
                    return False
                matched_plan = plan
                break

    if matched_plan is None or matched_hl is None:
        return False
    if str(matched_hl.get("status") or "") == "completed":
        _retire_split_thread(str(matched_hl.get("target_id") or ""))

    parent_chat_id = str(matched_plan.get("thread_id") or matched_plan.get("session_id") or "")
    hl_label = str(matched_hl.get("title") or matched_hl.get("id") or wid)
    clean_summary = str(summary or "").strip()
    msg = f"Split worker {wid} ({hl_label}) {matched_hl['status']}" + (f": {clean_summary[:200]}" if clean_summary else "")

    if parent_chat_id:
        try:
            import wake_driver
            wake_driver.wake_chat(
                parent_chat_id,
                wake_driver.WakeEvent(
                    kind="worker_milestone",
                    worker_id=wid,
                    chat_id=parent_chat_id,
                    text=msg,
                    data={"status": matched_hl["status"], "highlight_id": str(matched_hl.get("id") or "")},
                ),
            )
        except Exception:
            pass

    try:
        from cli_tools import tracks as _tracks
        _tracks._broadcast_track_internal(
            msg,
            track=str(matched_plan.get("track") or "main"),
            station_id=wid,
        )
    except Exception:
        pass

    return True
