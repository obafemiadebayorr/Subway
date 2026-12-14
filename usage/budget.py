"""Usage package: budget submodule (split from usage.py)."""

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


BUDGET_WINDOWS: Tuple[str, ...] = ("5h", "week")
DEFAULT_BUDGET_WINDOW = "5h"
_SWITCH_AT_KEY = "budget_switch_at_pct"
_ACCOUNT_ORDER_KEY = "budget_account_order"
_provider_week_cache: Dict[str, Tuple[float, int]] = {}


def _chat_budget_cfg(cfg: Dict[str, Any]) -> Tuple[Dict[str, int], Optional[int]]:
    """(per-chat budgets, universal default) from a loaded config, honoring the legacy global key."""
    chat_budgets = cfg.get("chat_budgets") or {}
    default = cfg.get("chat_budget_default")
    if default is None:
        default = cfg.get("chat_budget_tokens")
    return chat_budgets, (int(default) if default else None)


def budget_window(window: Optional[str]) -> str:
    """Normalize a window name to one of BUDGET_WINDOWS."""
    w = str(window or "").strip().lower()
    if w in ("week", "weekly", "7d", "seven_day", "seven-day"):
        return "week"
    return DEFAULT_BUDGET_WINDOW


def split_scope(scope: str) -> Tuple[str, Optional[str]]:
    """'claude:work' -> ('claude', 'work'); 'claude' -> ('claude', None)."""
    raw = str(scope or "").strip()
    if ":" in raw:
        provider, _, account = raw.partition(":")
        return provider.strip().lower(), (account.strip() or None)
    return raw.lower(), None


def scope_provider(scope: str) -> str:
    return split_scope(scope)[0]


def _budget_windows(raw: Any) -> Dict[str, int]:
    """One budget entry as {window: tokens}, accepting the legacy int form (a 5-hour cap)."""
    if isinstance(raw, dict):
        out: Dict[str, int] = {}
        for key, val in raw.items():
            win = budget_window(str(key))
            if str(key).strip().lower() not in ("5h", "five_hour", "week", "weekly", "7d", "seven_day", "seven-day"):
                continue
            try:
                n = int(val or 0)
            except (TypeError, ValueError):
                n = 0
            if n > 0:
                out[win] = out.get(win, 0) + n
        return out
    try:
        n = int(raw or 0)
    except (TypeError, ValueError):
        n = 0
    return {DEFAULT_BUDGET_WINDOW: n} if n > 0 else {}


def budget_limit(cfg: Optional[Dict[str, Any]], scope: str, window: str = DEFAULT_BUDGET_WINDOW,
                 inherit: bool = True) -> int:
    """The token cap for a scope and window; an account scope inherits its provider's cap."""
    cfg = cfg if cfg is not None else _s._load_json("config.json")
    budgets = cfg.get("budgets") or {}
    win = budget_window(window)
    limit = int(_budget_windows(budgets.get(scope)).get(win) or 0)
    if limit <= 0 and inherit:
        provider, account = split_scope(scope)
        if account:
            limit = int(_budget_windows(budgets.get(provider)).get(win) or 0)
    return max(0, limit)


def switch_at_pct(provider: str, cfg: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """Weekly percentage at which work switches to the next account, if configured."""
    cfg = cfg if cfg is not None else _s._load_json("config.json")
    provider = scope_provider(provider)
    raw = (cfg.get(_SWITCH_AT_KEY) or {}).get(provider)
    if raw is None:
        entry = (cfg.get("budgets") or {}).get(provider)
        if isinstance(entry, dict):
            raw = entry.get("switch_at_pct")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def account_order(provider: str, cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """The user's account order for a provider."""
    cfg = cfg if cfg is not None else _s._load_json("config.json")
    provider = scope_provider(provider)
    raw = (cfg.get(_ACCOUNT_ORDER_KEY) or {}).get(provider)
    if raw is None:
        entry = (cfg.get("budgets") or {}).get(provider)
        if isinstance(entry, dict):
            raw = entry.get("account_order")
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(x) for x in raw if str(x or "").strip()]


def ordered_accounts(provider: str, accounts: Optional[List[Dict[str, Any]]] = None,
                     cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Accounts in configured order; ids missing from the order keep their registry order after."""
    if accounts is None:
        accounts = []
        with contextlib.suppress(Exception):
            from providers import registry
            accounts = registry.accounts_for(provider)
    items = [dict(a) for a in (accounts or []) if isinstance(a, dict)]
    order = account_order(provider, cfg)
    if not order:
        return items
    rank = {aid: i for i, aid in enumerate(order)}
    return sorted(items, key=lambda a: rank.get(str(a.get("id") or ""), len(rank)))


def chat_budget_for(session_id: Optional[str], cfg: Optional[Dict[str, Any]] = None) -> Tuple[Optional[int], Optional[str]]:
    """This chat's own budget if set, else the universal default, else (None, None). Scope is 'chat' or 'universal'."""
    cfg = cfg if cfg is not None else _s._load_json("config.json")
    chat_budgets, default = _s._chat_budget_cfg(cfg)
    if session_id and session_id in chat_budgets:
        v = int(chat_budgets[session_id] or 0)
        if v > 0:
            return v, "chat"
    if default:
        return default, "universal"
    return None, None


def chat_budget_rows(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """One row per chat with its own budget, for the HUD's per-chat budget list."""
    cfg = cfg if cfg is not None else _s._load_json("config.json")
    chat_budgets, _default = _s._chat_budget_cfg(cfg)
    if not chat_budgets:
        return {"chats": []}
    titles = {}
    with contextlib.suppress(Exception):
        titles = {c["id"]: c.get("title") for c in _s.all_chats("all") if c.get("id")}
    rows = []
    for session_id, limit in chat_budgets.items():
        limit = int(limit or 0)
        if limit <= 0:
            continue
        used = _s.chat_tokens_used(session_id) or 0
        pct = round((used / limit) * 100, 1) if limit > 0 else 0.0
        status = "reached" if used >= limit else "warning" if used >= 0.8 * limit else "ok"
        rows.append({
            "session_id": session_id,
            "label": titles.get(session_id) or _s._short_id(session_id),
            "used": used,
            "limit": limit,
            "pct": pct,
            "status": status,
        })
    rows.sort(key=lambda r: r["pct"], reverse=True)
    return {"chats": rows}


def set_budget(scope: str, tokens: Optional[int], session_id: Optional[str] = None,
               window: str = DEFAULT_BUDGET_WINDOW, switch_at_pct: Optional[int] = None,
               account_order: Optional[List[str]] = None) -> str:
    scope = (scope or "").lower().strip()
    with _s._state_lock("config"):
        data = _s._load_json("config.json")
        legacy = data.pop("chat_budget_tokens", None)
        if legacy and "chat_budget_default" not in data:
            data["chat_budget_default"] = legacy
        if scope == "chat":
            value = max(0, int(tokens or 0))
            if session_id:
                chat_budgets = data.setdefault("chat_budgets", {})
                if value > 0:
                    chat_budgets[session_id] = value
                else:
                    chat_budgets.pop(session_id, None)
            else:
                if value > 0:
                    data["chat_budget_default"] = value
                else:
                    data.pop("chat_budget_default", None)
            _s._save_json("config.json", data)
            label = "this chat's" if session_id else "the universal chat"
            return f"[BUDGET] Set {label} budget to {value:,} tokens." if value > 0 else f"[BUDGET] Cleared {label} budget."

        win = budget_window(window)
        provider, _account = split_scope(scope)
        budgets = data.setdefault("budgets", {})
        if tokens is not None:
            value = max(0, int(tokens or 0))
            windows = _budget_windows(budgets.get(scope))
            if value > 0:
                windows[win] = value
            else:
                windows.pop(win, None)
            if windows:
                budgets[scope] = windows
            else:
                budgets.pop(scope, None)
        if switch_at_pct is not None:
            pct = int(switch_at_pct or 0)
            switches = data.setdefault(_SWITCH_AT_KEY, {})
            if pct > 0:
                switches[provider] = pct
            else:
                switches.pop(provider, None)
            if not switches:
                data.pop(_SWITCH_AT_KEY, None)
        if account_order is not None:
            if isinstance(account_order, str):
                account_order = [a for a in account_order.split(",") if a.strip()]
            order = [str(a) for a in account_order if str(a or "").strip()]
            orders = data.setdefault(_ACCOUNT_ORDER_KEY, {})
            if order:
                orders[provider] = order
            else:
                orders.pop(provider, None)
            if not orders:
                data.pop(_ACCOUNT_ORDER_KEY, None)
        if not budgets:
            data.pop("budgets", None)
        _s._save_json("config.json", data)

    label = scope
    parts: List[str] = []
    if tokens is not None:
        value = max(0, int(tokens or 0))
        parts.append(f"Set {label} budget ({win}) to {value:,} tokens." if value > 0
                     else f"Cleared {label} budget ({win}).")
    if switch_at_pct is not None:
        pct = int(switch_at_pct or 0)
        parts.append(f"Switch {provider} account at {pct}% weekly." if pct > 0
                     else f"Cleared {provider} account switch threshold.")
    if account_order is not None:
        parts.append(f"Saved {provider} account order: {', '.join(account_order) or 'none'}.")
    return "[BUDGET] " + " ".join(parts) if parts else "[BUDGET] Nothing changed."


def set_chat_budget(tokens: int, session_id: Optional[str] = None) -> str:
    return _s.set_budget("chat", tokens, session_id=session_id)


def budget_state() -> List[Dict[str, Any]]:
    cfg = _s._load_json("config.json")
    res = []
    sid = _s._self_id() if "_self_id" in vars(_s) else None
    chat_limit, _scope = _s.chat_budget_for(sid, cfg)
    if chat_limit:
        limit = int(chat_limit)
        used = _s.chat_tokens_used(sid) or 0
        pct = round((used / limit) * 100, 1) if limit > 0 else 0.0
        status = "reached" if (limit > 0 and used >= limit) else "warning" if (limit > 0 and used >= 0.8 * limit) else "ok"
        res.append({
            "scope": "chat",
            "used": used,
            "limit": limit,
            "pct": pct,
            "status": status,
        })
    budgets = cfg.get("budgets") or {}
    for scope, raw in budgets.items():
        provider, account = split_scope(scope)
        for win, limit in _budget_windows(raw).items():
            if limit <= 0:
                continue
            used = budget_scope_used(scope, win)
            row = {"scope": scope, "window": win, **_window_status(used, limit)}
            if account:
                row["account"] = account
            row["provider"] = provider
            if not account:
                row["switch_at_pct"] = switch_at_pct(provider, cfg)
                row["account_order"] = account_order(provider, cfg)
            res.append(row)
    return res


def _cached_provider_5h_tokens(scope: str) -> int:
    now = time.time()
    hit = _s._provider_5h_cache.get(scope)
    if hit and (now - hit[0]) < 30:
        return hit[1]
    val = _s._provider_5h_tokens(scope)
    _s._provider_5h_cache[scope] = (now, val)
    return val


def _quota_snapshot() -> List[Dict[str, Any]]:
    try:
        return [p for p in (_s.load_quotas(refresh=False).get("providers") or []) if isinstance(p, dict)]
    except Exception:
        return []


def _quota_window_tokens(provider: str, window: str, account: Optional[str] = None,
                         snapshot: Optional[List[Dict[str, Any]]] = None) -> Optional[int]:
    """Used tokens for a provider/account window from the usage view, when it reports them."""
    win = budget_window(window)
    keys = ("5h", "five_hour", "session", "rolling") if win == "5h" else ("week", "weekly", "7d", "seven_day")
    for p in (snapshot if snapshot is not None else _quota_snapshot()):
        if str(p.get("id") or "") != provider:
            continue
        sources: List[Dict[str, Any]] = []
        if account:
            sources = [a for a in (p.get("accounts") or [])
                       if isinstance(a, dict) and str(a.get("id") or "") == account]
        if not sources:
            sources = [p]
        for src in sources:
            if account:
                win_obj = src.get("five_hour" if win == "5h" else "seven_day")
                windows = [win_obj] if isinstance(win_obj, dict) else []
            else:
                windows = [w for pool in (src.get("pools") or []) if isinstance(pool, dict)
                           for w in (pool.get("windows") or []) if isinstance(w, dict)]
            for w in windows:
                key = str(w.get("key") or "").lower()
                label = str(w.get("label") or "").lower()
                if key not in keys and not any(k in label for k in ("5-hour", "weekly")):
                    continue
                tok = w.get("tokens")
                if isinstance(tok, (int, float)):
                    return int(tok)
                if isinstance(tok, dict):
                    return int(tok.get("input") or 0) + int(tok.get("output") or 0)
    return None


def _worker_window_tokens(provider: str, seconds: float, account: Optional[str] = None) -> int:
    total = 0
    try:
        cutoff = time.time() - seconds
        for w in _s._all_workers():
            if str(w.get("provider") or "").lower().strip() != provider:
                continue
            if account:
                w_acct = str(w.get("account") or w.get("account_id") or "").strip()
                if w_acct and w_acct != account:
                    continue
            created = 0.0
            if w.get("created_at"):
                with contextlib.suppress(Exception):
                    created = _dt.datetime.fromisoformat(w["created_at"]).timestamp()
            if created and created < cutoff:
                continue
            u = w.get("usage") or {}
            total += int(u.get("input") or 0) + int(u.get("output") or 0)
    except Exception:
        pass
    return total


def _provider_window_tokens(provider: str, window: str) -> int:
    win = budget_window(window)
    if win == "5h":
        return int(_s._provider_5h_tokens(provider) or 0)
    now = time.time()
    hit = _provider_week_cache.get(provider)
    if hit and (now - hit[0]) < 30:
        return hit[1]
    val = _quota_window_tokens(provider, win)
    if val is None:
        val = _worker_window_tokens(provider, 7 * 86400)
    _provider_week_cache[provider] = (now, int(val))
    return int(val)


def budget_scope_used(scope: str, window: str = DEFAULT_BUDGET_WINDOW,
                      snapshot: Optional[List[Dict[str, Any]]] = None,
                      cached: bool = False) -> int:
    """Used tokens for a '<provider>' or '<provider>:<account>' scope in one window."""
    provider, account = split_scope(scope)
    win = budget_window(window)
    if account:
        val = _quota_window_tokens(provider, win, account, snapshot)
        if val is not None:
            return val
        if provider == "claude":
            with contextlib.suppress(Exception):
                from providers import registry
                acct = next((a for a in registry.accounts_for(provider)
                             if str(a.get("id")) == account), None)
                home = (acct or {}).get("home_dir")
                if home:
                    tokens = _s._fetch_claude_tokens(home)
                    bucket = tokens.get("5h" if win == "5h" else "7d") or {}
                    return int(bucket.get("input") or 0) + int(bucket.get("output") or 0)
        val = _worker_window_tokens(provider, 5 * 3600 if win == "5h" else 7 * 86400, account)
        if val:
            return val
    if cached and win == "5h":
        return int(_cached_provider_5h_tokens(provider) or 0)
    return _provider_window_tokens(provider, win)


def _window_status(used: int, limit: int) -> Dict[str, Any]:
    used = max(0, int(used or 0))
    limit = max(0, int(limit or 0))
    pct = round((used / limit) * 100, 1) if limit > 0 else 0.0
    status = "reached" if (limit > 0 and used >= limit) else "warning" if (limit > 0 and used >= 0.8 * limit) else "ok"
    return {"used": used, "limit": limit, "pct": pct, "status": status}


def _gauge_scopes() -> List[str]:
    """Providers with a meter: a numeric left_pct, or a live/stale reading on this machine.
    Providers only 'detected' (installed, no access: kimi, cursor, devin) or erroring are left out."""
    out: List[str] = []
    with contextlib.suppress(Exception):
        for p in _s.load_quotas(refresh=False).get("providers") or []:
            if not isinstance(p, dict) or p.get("error") or not p.get("id"):
                continue
            gauged = any(isinstance(w, dict) and isinstance(w.get("left_pct"), (int, float))
                         for pl in (p.get("pools") or []) if isinstance(pl, dict)
                         for w in (pl.get("windows") or []))
            if gauged or p.get("state") in ("live", "stale"):
                pid = str(p["id"])
                if pid not in out:
                    out.append(pid)
    return out


def _row_windows(row: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The per-window status on a row, whether it already nests them or only carries one window."""
    nested = row.get("windows")
    if isinstance(nested, dict):
        out: Dict[str, Dict[str, Any]] = {}
        for key, val in nested.items():
            if isinstance(val, dict):
                out[budget_window(key)] = dict(val)
        if out:
            return out
    win = budget_window(row.get("window"))
    return {win: {k: row[k] for k in ("used", "limit", "pct", "status") if k in row}}


def _merge_budget_row(rows: Dict[str, Dict[str, Any]], row: Dict[str, Any]) -> None:
    scope = str(row.get("scope") or "")
    if not scope:
        return
    existing = rows.get(scope)
    if existing is None:
        new = dict(row)
        new["windows"] = _row_windows(row)
        rows[scope] = new
        return
    wins = existing.setdefault("windows", {})
    for win, val in _row_windows(row).items():
        cur = wins.get(win)
        if cur is None or int(val.get("limit") or 0) >= int(cur.get("limit") or 0):
            wins[win] = val
    primary = budget_window(existing.get("window"))
    if int(wins.get(primary, {}).get("limit") or 0) <= 0:
        primary = next((w for w in BUDGET_WINDOWS if int(wins.get(w, {}).get("limit") or 0) > 0), primary)
    if primary in wins:
        existing.update(wins[primary])
        existing["window"] = primary
    for key in ("provider", "account", "name", "switch_at_pct", "account_order"):
        if row.get(key) is not None and existing.get(key) is None:
            existing[key] = row[key]


def _registry_scope_row(scope: str, provider: str, entry: Dict[str, Any],
                        account: Optional[Dict[str, Any]], cfg: Dict[str, Any],
                        snapshot: List[Dict[str, Any]]) -> Dict[str, Any]:
    own = _budget_windows((cfg.get("budgets") or {}).get(scope))
    inherited = _budget_windows((cfg.get("budgets") or {}).get(provider))
    windows: Dict[str, Dict[str, Any]] = {}
    for win in BUDGET_WINDOWS:
        limit = int(own.get(win) or inherited.get(win) or 0)
        used = budget_scope_used(scope, win, snapshot=snapshot, cached=True)
        windows[win] = _window_status(used, limit)
    primary = DEFAULT_BUDGET_WINDOW
    if windows["5h"]["limit"] <= 0 and windows["week"]["limit"] > 0:
        primary = "week"
    row: Dict[str, Any] = {
        "scope": scope,
        "provider": provider,
        "account": (account or {}).get("id"),
        "name": (account or {}).get("name") or entry.get("name") or provider,
        "window": primary,
        **windows[primary],
        "windows": windows,
    }
    if account is None:
        row["switch_at_pct"] = switch_at_pct(provider, cfg)
        row["account_order"] = account_order(provider, cfg)
    return row


def budget_rows() -> List[Dict[str, Any]]:
    """budget_state plus a row for every registry provider and account (limit 0 = no cap)."""
    cfg = _s._load_json("config.json")
    rows: Dict[str, Dict[str, Any]] = {}
    for row in _s.budget_state():
        _merge_budget_row(rows, row)

    chat_used = _s.chat_tokens_used()
    chat_detected = chat_used is not None
    newest_tokens: Optional[int] = None
    if not chat_detected:
        newest_tokens = _s._newest_claude_transcript_tokens()
    if "chat" not in rows:
        _merge_budget_row(rows, {"scope": "chat", "used": (chat_used if chat_detected else newest_tokens) or 0,
                                 "limit": 0, "pct": 0.0, "status": "ok"})
    elif not chat_detected and newest_tokens is not None:
        chat = rows["chat"]
        chat.update(_window_status(newest_tokens, int(chat.get("limit") or 0)))

    snapshot = _quota_snapshot()
    seen_registry: Set[str] = set()
    with contextlib.suppress(Exception):
        from providers import registry
        for entry in registry.providers():
            pid = str(entry.get("id") or "")
            if not pid:
                continue
            seen_registry.add(pid)
            _merge_budget_row(rows, _registry_scope_row(pid, pid, entry, None, cfg, snapshot))
            for acct in ordered_accounts(pid, entry.get("accounts") or [], cfg):
                sid = f"{pid}:{acct.get('id') or 'default'}"
                _merge_budget_row(rows, _registry_scope_row(sid, pid, entry, acct, cfg, snapshot))

    for scope in _gauge_scopes():
        if scope in rows or scope in seen_registry:
            continue
        used = _s._cached_provider_5h_tokens(scope)
        _merge_budget_row(rows, {"scope": scope, "used": used or 0, "limit": 0, "pct": 0.0, "status": "ok"})
    return list(rows.values())


def budget_ping_notice(scope: str, used: int, limit: int, label: Optional[str] = None,
                        chat_id: Optional[str] = None, subject_id: Optional[str] = None,
                        window: Optional[str] = None, reset_at: Any = None,
                        desktop: bool = False) -> str:
    if not limit or limit <= 0:
        return ""
    pct = (used / limit) * 100
    if pct < 80 or pct >= 100:
        return ""
    level = 90 if pct >= 90 else 80
    if scope == "chat":
        subject = subject_id or chat_id or _s._self_id() or "unknown-chat"
        key = f"budget_warning|chat|{subject}|{limit}|{level}"
    else:
        key = f"budget_warning|provider|{scope}|{window or '5h'}|{reset_at or 'unknown'}|{limit}|{level}"
    label = label or scope
    cmd = f"subway budget {scope} <tokens>" + (f" --chat {chat_id}" if scope == "chat" and chat_id else "")
    message = (f"[BUDGET] Warning: {label} budget at {pct:.1f}% ({used:,} of {limit:,} tokens). "
               f"Add more with: {cmd}, or in the HUD.")
    if desktop:
        return message if _s.notify_desktop_event(key, "Subway budget warning", message, route="overview") else ""
    now = time.time()
    with _s._state_lock("pings"):
        sent = _s._load_json("limit_pings.json")
        if key in sent:
            return ""
        sent[key] = now
        _s._save_json("limit_pings.json", {k: v for k, v in sent.items() if now - v < 8 * 86400})
    return message


def _provider_budget_reset(provider_id: str) -> Optional[float]:
    for provider in _s.discover_connected_providers(refresh=False):
        if provider.get("id") != provider_id:
            continue
        for pool in provider.get("pools") or []:
            for window in pool.get("windows") or []:
                key = str(window.get("key") or "").lower()
                label = str(window.get("label") or "").lower()
                if key in ("5h", "five_hour") or "5-hour" in label:
                    reset = window.get("resets_at")
                    try:
                        return float(reset) if reset is not None else None
                    except (TypeError, ValueError):
                        return None
    return None


def enforce_budgets(workers: Optional[List[Dict[str, Any]]] = None) -> None:
    try:
        cfg = _s._load_json("config.json")
        budgets = cfg.get("budgets") or {}
        custom_ids = {p.get("id") for p in _s.load_custom_providers()} if "load_custom_providers" in vars(_s) else set()
        source = workers if workers is not None else _s._all_workers()
        used_cache: Dict[Tuple[str, str], int] = {}
        for w in (source or []):
            if w.get("status") != "running":
                continue
            prov = (w.get("provider") or "").lower().strip()
            acct = str(w.get("account") or w.get("account_id") or "").strip()
            scopes = [prov] + ([f"{prov}:{acct}"] if acct else [])
            stopped = False
            for scope in scopes:
                for win in BUDGET_WINDOWS:
                    p_limit = budget_limit(cfg, scope, win, inherit=False)
                    if p_limit <= 0:
                        continue
                    key = (scope, win)
                    if key not in used_cache:
                        used_cache[key] = budget_scope_used(scope, win)
                    if used_cache[key] >= p_limit:
                        _s.t_stop_worker(w["id"], reason="budget")
                        stopped = True
                        break
                if stopped:
                    break
            if stopped:
                continue
            w_budget = w.get("budget") or {}
            max_sec = int(w_budget.get("max_seconds") or 0)
            if max_sec > 0 and (prov in custom_ids or prov not in ("claude", "antigravity", "opencode", "local")):
                st = 0
                s_at = w.get("started_at")
                if s_at:
                    if isinstance(s_at, (int, float)):
                        st = float(s_at)
                    else:
                        try:
                            st = _dt.datetime.fromisoformat(s_at).timestamp()
                        except Exception:
                            st = 0
                if st > 0 and (time.time() - st) >= max_sec:
                    _s.t_stop_worker(w["id"], reason="budget")
                    continue
    except Exception as e:
        _s.log("enforce_budgets error:", e)


def check_budget_preflight(model: str = "", provider: str = "auto",
                           budget_session_pct: Optional[float] = None,
                           budget_weekly_pct: Optional[float] = None,
                           max_budget_usd: Optional[float] = None) -> Tuple[bool, str]:
    """Check one concrete agent against its own real limits. Unknown stays unknown, never invented."""
    cfg = _s._load_json("config.json")
    for win in BUDGET_WINDOWS:
        p_limit = budget_limit(cfg, provider, win, inherit=False)
        if p_limit > 0:
            p_used = budget_scope_used(provider, win)
            if p_used >= p_limit:
                return False, (f"[BUDGET GUARD VIOLATION] Provider '{provider}' budget reached "
                               f"({p_used:,} of {p_limit:,} tokens, {win}).")
    if provider == "local":
        model_name = model or _s.choose_local_model(need_tools=False) or ""
        if not model_name:
            return False, "[MEMORY GUARD] No installed local model fits in the memory that's free right now."
        ok, msg = _s.local_fit(model_name)
        return ok, msg if ok else f"[MEMORY GUARD] {msg}"
    if max_budget_usd is not None and provider not in ("claude", "copilot"):
        return False, (f"[BUDGET GUARD ALERT] {provider} can't enforce a USD cap (max_budget_usd). "
                       f"Remove the cap or use provider='claude' or 'copilot'.")
    record = next((p for p in _s.discover_connected_providers() if p["id"] == provider), None)
    if record is None:
        return True, f"Budget unknown: {provider} isn't detected on this machine."
    if provider == "copilot":
        raw = _s._copilot_raw()
        if isinstance(raw, dict):
            snaps = raw.get("quota_snapshots") or {}
            chat = snaps.get("chat") or {}
            unlimited = bool(chat.get("unlimited"))
            rem = chat.get("remaining")
            ent = chat.get("entitlement")
            reset_date = raw.get("quota_reset_date") or ""
            pct = chat.get("percent_remaining")
            if not unlimited and rem is not None and rem <= 0:
                return False, f"[BUDGET GUARD VIOLATION] Copilot chat pool exhausted: 0 of {ent} remaining (resets {reset_date})."
            if budget_weekly_pct is not None and pct is not None and pct < budget_weekly_pct:
                return False, f"[BUDGET GUARD ALERT] Requested task weekly budget cap ({budget_weekly_pct}%) exceeds available chat allowance ({pct}% left)."
            if budget_session_pct is not None and pct is not None and pct < budget_session_pct:
                return False, f"[BUDGET GUARD ALERT] Requested task 5h budget cap ({budget_session_pct}%) exceeds available chat allowance ({pct}% left)."
            if unlimited:
                reset_info = f" (resets {reset_date})" if reset_date else ""
                return True, f"Budget approved: Copilot chat pool is unlimited{reset_info}."
            if rem is not None and ent is not None:
                reset_info = f" (resets {reset_date})" if reset_date else ""
                return True, f"Budget approved: Copilot chat pool has {rem} of {ent} remaining{reset_info}."
    limited = (record.get("limited") or {}).get(model) if provider == "opencode" else None
    if limited and limited.get("recent"):
        return False, (f"[BUDGET GUARD VIOLATION] {model} is at its free limit, and OpenCode retries around "
                       f"{_s.fmt_ts(limited['retry_at'])}. Try another free model.")
    pool = _s._select_pool(record, model)
    if pool is None:
        return True, f"Budget unknown: {record['name']} doesn't report limits. Running without a limit check."

    label = record["name"] if pool["name"] in ("Subscription", "Set by hand") else f"{record['name']} / {pool['name']}"
    weekly = next((w for w in pool["windows"] if w["key"] == "weekly"), None)
    five = next((w for w in pool["windows"] if w["key"] == "5h"), None)

    def left(w: Optional[Dict[str, Any]]) -> Optional[float]:
        if not w or w.get("disabled") or w.get("left_pct") is None:
            return None
        if w.get("resets_at") and w["resets_at"] <= time.time():
            return None  # The window has already rolled over since this reading.
        return float(w["left_pct"])

    w_left, s_left = left(weekly), left(five)
    fresh = "" if record["state"] == "live" else f" (reading is {record['state']})"

    if w_left is not None and w_left <= 0:
        return False, (f"[BUDGET GUARD VIOLATION] '{label}' has 0% weekly allowance left "
                       f"(resets in {_s._fmt_reset(weekly['resets_at'])}). Cannot launch model '{model or label}'.")
    if s_left is not None and s_left <= 0:
        return False, (f"[BUDGET GUARD VIOLATION] '{label}' has 0% of its 5-hour limit left "
                       f"(resets in {_s._fmt_reset(five['resets_at'])}). Cannot launch model '{model or label}'.")
    if budget_weekly_pct is not None and w_left is not None and w_left < budget_weekly_pct:
        return False, (f"[BUDGET GUARD ALERT] Requested task weekly budget cap ({budget_weekly_pct}%) exceeds "
                       f"available weekly allowance for '{label}' ({w_left}% left, resets in {_s._fmt_reset(weekly['resets_at'])}).")
    if budget_session_pct is not None and s_left is not None and s_left < budget_session_pct:
        return False, (f"[BUDGET GUARD ALERT] Requested task 5h budget cap ({budget_session_pct}%) exceeds "
                       f"available 5h quota for '{label}' ({s_left}% left, resets in {_s._fmt_reset(five['resets_at'])}).")

    def show(v: Optional[float]) -> str:
        return "unknown" if v is None else f"{v}%"

    return True, f"Budget approved: '{label}' has {show(w_left)} weekly and {show(s_left)} 5h limit available{fresh}."
