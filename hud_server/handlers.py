from __future__ import annotations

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

import http.cookies
import http.server

import ipaddress

import json

import math

import os

import queue

import re

import secrets

import select

# /api/station short-TTL stale-while-revalidate cache. The station card reads model
# catalog (which probes edge endpoints over the network), worker capacity, quotas and
# host telemetry; cache it briefly so cold/warm requests don't re-pay slow calls.
_STATION_CACHE: Dict[str, Any] = {"at": 0.0, "val": None, "busy": False}

# Blob route image mime whitelist: browser-renderable types (+ SVG served with a strict CSP).
_BLOB_IMAGE_MIMES = frozenset({
    "image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp",
    "image/svg+xml", "image/bmp", "image/heic", "image/tiff",
})
import threading
_STATION_LOCK = threading.Lock()
_STATION_FRESH_TTL = 5.0
_STATION_STALE_TTL = 30.0


def _build_station_card() -> Dict[str, Any]:
    from core import station
    card = station.get_station_card()
    try:
        from network import reachability as reachability
        card = {**card, "subnet": reachability.get_primary_mac_and_subnet().get("subnet")}
    except Exception:
        pass
    return card


def _refresh_station_bg() -> None:
    try:
        val = _build_station_card()
        with _STATION_LOCK:
            _STATION_CACHE["val"] = val
            _STATION_CACHE["at"] = time.monotonic()
    except Exception:
        pass
    finally:
        with _STATION_LOCK:
            _STATION_CACHE["busy"] = False


def _station_cached() -> Dict[str, Any]:
    """Stale-while-revalidate cache for /api/station (5s fresh / 30s stale, safe read-only data)."""
    now = time.monotonic()
    with _STATION_LOCK:
        ent = _STATION_CACHE
        if ent["val"] is not None:
            age = now - ent["at"]
            if age < _STATION_FRESH_TTL:
                return ent["val"]
            if age < _STATION_STALE_TTL:
                if not ent["busy"]:
                    ent["busy"] = True
                    threading.Thread(target=_refresh_station_bg, name="hud-station-swr", daemon=True).start()
                return ent["val"]
    val = _build_station_card()
    with _STATION_LOCK:
        _STATION_CACHE["val"] = val
        _STATION_CACHE["at"] = time.monotonic()
        _STATION_CACHE["busy"] = False
    return val


# ---- real account identity + GitHub handle (profile menu) ----
_GH_CACHE: Dict[str, Any] = {"at": 0.0, "val": None}
_GH_LOCK = threading.Lock()
_GH_TTL = 60.0            # cache `gh auth status` for 60s
_GH_TIMEOUT = 1.5         # never block longer than 1.5s on the `gh` CLI
_LOCAL_ACCOUNT_ID = "local"


def _gh_auth_status_sync() -> Dict[str, Any]:
    """Best-effort GitHub handle via `gh auth status`. Never raises; `gh` absent -> not logged in."""
    out: Dict[str, Any] = {"available": False, "logged_in": False, "handle": None, "host": None}
    try:
        exe = shutil.which("gh")
    except Exception:
        exe = None
    if not exe:
        return out
    out["available"] = True
    try:
        proc = subprocess.run(
            [exe, "auth", "status"],
            capture_output=True, text=True, timeout=_GH_TIMEOUT, check=False,
        )
    except Exception:
        return out
    if proc.returncode != 0:
        return out
    text = ((proc.stdout or "") + "\n" + (proc.stderr or ""))
    host: Optional[str] = None
    handle: Optional[str] = None
    m = re.search(r"Logged in to\s+(\S+)\s+(?:account|as)\s+([^\s(]+)", text)
    if m:
        host = m.group(1)
        handle = m.group(2)
    else:
        m2 = re.search(r"Logged in to\s+(\S+)", text)
        if m2:
            host = m2.group(1)
    out["logged_in"] = True
    out["host"] = host
    out["handle"] = handle
    return out


def _gh_auth_status_guarded() -> Dict[str, Any]:
    """Run `gh auth status` in a short-lived thread with a hard 1.5s timeout; never blocks or fails."""
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return ex.submit(_gh_auth_status_sync).result(timeout=_GH_TIMEOUT + 0.5)
    except Exception:
        try:
            available = bool(shutil.which("gh"))
        except Exception:
            available = False
        return {"available": available, "logged_in": False, "handle": None, "host": None}
    finally:
        ex.shutdown(wait=False)


def _github_account() -> Dict[str, Any]:
    """Cached (60s TTL) GitHub identity; safe when `gh` is missing."""
    now = time.monotonic()
    with _GH_LOCK:
        cached = _GH_CACHE.get("val")
        if cached is not None and (now - float(_GH_CACHE.get("at") or 0.0)) < _GH_TTL:
            return dict(cached)
    val = _gh_auth_status_guarded()
    with _GH_LOCK:
        _GH_CACHE["at"] = time.monotonic()
        _GH_CACHE["val"] = val
    return dict(val)


def _cfg_json() -> Dict[str, Any]:
    try:
        cfg = _s._load_json("config.json") or {}
    except Exception:
        cfg = {}
    return cfg if isinstance(cfg, dict) else {}


def _local_account(cfg: Dict[str, Any], card: Dict[str, Any], active: str) -> Dict[str, Any]:
    card = card if isinstance(card, dict) else {}
    person = (str(cfg.get("person") or "").strip()
              or str(card.get("person") or "").strip()
              or (os.environ.get("USER") or os.environ.get("USERNAME") or "user"))
    # Person name (human) and device name (this machine) are separate identities.
    display_name = str(cfg.get("display_name") or "").strip() or _greeting_name(person)
    station_name = str(cfg.get("station_name") or "").strip()
    if not station_name:
        try:
            import socket
            host = str(socket.gethostname() or "").strip()
        except Exception:
            host = ""
        if host.lower().endswith(".local"):
            host = host[:-6]
        station_name = host[:60]
    if not station_name:
        station_name = person
    station_id = str(card.get("station_id") or "").strip()
    if not station_id:
        try:
            from core import station as _station
            station_id = str(_station.get_station_id() or "")
        except Exception:
            station_id = ""
    is_active = active in (_LOCAL_ACCOUNT_ID, "", station_id)
    return {
        "id": _LOCAL_ACCOUNT_ID,
        "type": "local",
        "kind": "station",
        "name": station_name,
        "person": person,
        "display_name": display_name,
        "station_name": station_name,
        "station_id": station_id,
        "local": True,
        "active": bool(is_active),
    }


def _peer_slug(p: Dict[str, Any]) -> str:
    try:
        from network import peers as _peers
        return _peers.slug(p)
    except Exception:
        return str(p.get("name") or p.get("peer_id") or "").strip().lower()


def _linked_own_stations(active: str) -> List[Dict[str, Any]]:
    """Peers linked as our own stations (network/peers.py, relation == 'own')."""
    try:
        from network import peers as _peers
        peers = _peers.list_peers()
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for p in peers:
        if not isinstance(p, dict):
            continue
        if str(p.get("relation") or "partner").strip().lower() != "own":
            continue
        st = p.get("station") if isinstance(p.get("station"), dict) else {}
        pid = str(p.get("peer_id") or "").strip()
        name = str(p.get("alias") or p.get("name") or st.get("name") or pid or "Station")
        sid = str(st.get("sid") or "").strip()
        slug = _peer_slug(p)
        out.append({
            "id": pid,
            "peer_id": pid,
            "type": "own_station",
            "kind": "own-station",
            "name": name,
            "station_id": sid,
            "slug": slug,
            "active": bool(active and active in (pid, sid, slug)),
        })
    return out


def _greeting_name(person: str = "") -> str:
    """First name for the HUD greeting: the OS account's full name, else the login name."""
    full = ""
    try:
        if os.name == "nt":
            import ctypes
            size = ctypes.c_ulong(0)
            ctypes.windll.secur32.GetUserNameExW(3, None, ctypes.byref(size))  # NameDisplay
            if size.value:
                buf = ctypes.create_unicode_buffer(size.value)
                if ctypes.windll.secur32.GetUserNameExW(3, buf, ctypes.byref(size)):
                    full = buf.value
        else:
            import pwd
            full = pwd.getpwuid(os.getuid()).pw_gecos.split(",")[0]
    except Exception:
        full = ""
    first = (full or "").strip().split()
    name = first[0] if first else str(person or "").strip()
    return name[:40]


def _accounts_payload() -> Dict[str, Any]:
    cfg = _cfg_json()
    try:
        card = _station_cached()
    except Exception:
        card = {}
    if not isinstance(card, dict):
        card = {}
    active = str(cfg.get("active_station") or cfg.get("active_peer") or _LOCAL_ACCOUNT_ID).strip() or _LOCAL_ACCOUNT_ID
    local = _local_account(cfg, card, active)
    peers = _linked_own_stations(active)
    gh = _github_account()
    handle = gh.get("handle") if gh.get("logged_in") else None
    accounts = [local] + peers
    return {
        "ok": True,
        "person": local["person"],
        "greeting_name": str(local["display_name"] or "").strip()[:40] or _greeting_name(local["person"]),
        "display_name": local["display_name"],
        "station_name": local["station_name"],
        "station_id": local["station_id"],
        "name": local["name"],
        "active": active,
        "account": local,
        "identity": {
            "person": local["person"],
            "display_name": local["display_name"],
            "station_name": local["station_name"],
            "station_id": local["station_id"],
        },
        "station": {
            "person": local["person"],
            "display_name": local["display_name"],
            "station_name": local["station_name"],
            "station_id": local["station_id"],
            "name": local["name"],
        },
        "accounts": accounts,
        "own_stations": peers,
        "github": gh,
        "github_handle": handle,
        "github_logged_in": bool(gh.get("logged_in")),
    }


def _peer_exists(target: str) -> bool:
    try:
        from network import peers as _peers
        if _peers.get(target):
            return True
        for p in _peers.list_peers():
            if not isinstance(p, dict):
                continue
            st = p.get("station") if isinstance(p.get("station"), dict) else {}
            if target in (str(p.get("peer_id") or ""), str(st.get("sid") or ""), _peer_slug(p),
                          str(p.get("name") or ""), str(p.get("alias") or "")):
                return True
        return False
    except Exception:
        return False


def _apply_account_switch(payload: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    """Update active person/display_name or active station target in config.json; mark HUD cache stale."""
    payload = payload if isinstance(payload, dict) else {}
    kind = str(payload.get("type") or payload.get("kind") or "").strip().lower()
    with _s._state_lock("config"):
        cfg = _s._load_json("config.json") or {}
        if not isinstance(cfg, dict):
            cfg = {}
        # --- active station target ---
        if "account" in payload or "peer_id" in payload or "target" in payload or kind in ("local", "peer", "own_station", "station"):
            raw = payload.get("account", payload.get("peer_id", payload.get("target")))
            target = "" if raw in (None, "", _LOCAL_ACCOUNT_ID, "self") else str(raw).strip()
            if target and not _peer_exists(target):
                return False, {"error": "unknown account", "account": target}
            if target:
                cfg["active_station"] = target
                cfg["active_peer"] = target
            else:
                cfg["active_station"] = _LOCAL_ACCOUNT_ID
                cfg.pop("active_peer", None)
        # --- active person ---
        if "person" in payload or kind == "person":
            pv = str(payload.get("person") or "").strip()[:60]
            if pv:
                cfg["person"] = pv
            else:
                cfg.pop("person", None)
        # --- person display name (never touches station_name) ---
        applied_name = None
        if any(k in payload for k in ("display_name", "name")) or kind in ("display_name", "name", "set_display_name"):
            name_raw = payload.get("display_name", payload.get("name"))
            nm = str(name_raw or "").strip()[:60]
            if nm:
                cfg["display_name"] = nm
            else:
                cfg.pop("display_name", None)
            applied_name = nm
            # a renamed local identity switches back to the local account
            cfg["active_station"] = _LOCAL_ACCOUNT_ID
            cfg.pop("active_peer", None)
        # --- device name (never touches display_name) ---
        applied_station = None
        if "station_name" in payload or kind in ("station_name", "rename_device", "device_name"):
            dn_raw = payload.get("station_name")
            dn = str(dn_raw or "").strip()[:60]
            if dn:
                cfg["station_name"] = dn
            else:
                cfg.pop("station_name", None)
            applied_station = dn
        _s._save_json("config.json", cfg)
        final_name = str(applied_name if applied_name is not None
                         else (cfg.get("display_name") or "")).strip()
        final_station = str(applied_station if applied_station is not None
                            else (cfg.get("station_name") or "")).strip()
    # clear station identity cache + mark HUD snapshot stale (incl. /api/station, /api/accounts)
    with _STATION_LOCK:
        _STATION_CACHE["val"] = None
        _STATION_CACHE["at"] = 0.0
        _STATION_CACHE["busy"] = False
    with _GH_LOCK:
        _GH_CACHE["val"] = None
        _GH_CACHE["at"] = 0.0
    try:
        _s.mark_hud_cache_stale()
    except Exception:
        pass
    if applied_name is not None:
        _push_person_name(final_name)
    return True, {"ok": True, "display_name": final_name, "station_name": final_station}


def _push_person_name(display_name: str) -> None:
    """Best-effort: send the person name to linked OWN stations; never device id/name."""
    try:
        targets = _linked_own_stations(_LOCAL_ACCOUNT_ID)
        if not targets:
            return
        from network import peers as _peers
        for p in targets:
            pid = str(p.get("peer_id") or "").strip()
            if not pid:
                continue
            try:
                _peers.call(pid, "POST", "/api/peer/identity", {"display_name": display_name}, timeout=8)
            except Exception:
                pass
    except Exception:
        pass



def _drop_moved(chats):
    """Hide a conversation's later provider segments; the conversation shows in its first chat."""
    try:
        from transplant import engine as _eng
        moved = _eng.moved_copies()
    except Exception:
        return chats
    return [c for c in chats if str(c.get("id") or "") not in moved] if moved else chats

def _parse_devin_models(out: str) -> list:
    from hud_server import cli_models
    return cli_models.parse_devin(out)


def _cli_models_entry(pid: str):
    """Provider entry from that provider's own CLI (see hud_server.cli_models), or None."""
    from hud_server import cli_models
    return cli_models.entry(pid, load=_s._load_json, save=_s._save_json,
                            run=lambda *a, **k: subprocess.run(*a, **k))


def _devin_models_entry():
    return _cli_models_entry("devin")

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

# Peer-scope rate-limit audit throttle: at most one audit entry per device per minute.
_peer_rate_audit_lock = threading.Lock()
_peer_rate_audit_last: dict = {}


def _wake_rules_error(rules):
    """None when rules is a valid {event: {"wake": bool, "actions": [str]}} override, else the reason."""
    import wake_driver
    if not isinstance(rules, dict):
        return "wake_rules must be an object"
    for key, rule in rules.items():
        if key not in wake_driver.WAKE_EVENT_RULES:
            return f"unknown wake event: {key}"
        if key in wake_driver.LOCKED_RULES:
            return "locked: the user always decides permissions"
        if not isinstance(rule, dict) or set(rule) - {"wake", "actions"}:
            return f"{key}: only 'wake' and 'actions' may be set"
        if "wake" in rule and not isinstance(rule["wake"], bool):
            return f"{key}: wake must be true or false"
        if "actions" in rule and not (isinstance(rule["actions"], list) and all(isinstance(a, str) for a in rule["actions"])):
            return f"{key}: actions must be a list of strings"
    return None

from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

import terminals

from terminals import native as native_terminals

import sse_stream

import threads
from threads import state as thread_state

try:
    import fcntl
except ImportError:  # Windows: state stays atomic per write, but not serialized across processes.
    fcntl = None  # type: ignore[assignment]

import security.guard as guard
import server as _s
import ide_state
from hud_server import attachments
from hud_server import composer_api
from hud_server import git_cache
from network import pairing as pairing
from mail import postmail as postmail


from mail import fastmail as fastmail


# Mutating routes whose successful answers are recorded in audit.jsonl (layer 2: who did what).
AUDITED = frozenset({"/api/chatapps/mcp", "/api/acp_pump/close", "/api/peer/thread/send", "/api/answer_permission", "/api/approve_worker", "/api/reject_worker", "/api/stop_worker",
    "/api/spawn", "/api/peer/spawn", "/api/peer/approve_worker", "/api/run_concurrent", "/api/thread_action", "/api/thread_cut", "/api/thread_fork", "/api/chat_compact", "/api/home_prefs", "/api/mail", "/api/peer/mail", "/api/chat", "/api/chat/new", "/api/chat/stop", "/api/conversation/swap", "/api/peer/hub_call", "/api/peer/file", "/api/peer/term/run", "/api/broadcast", "/api/settings",
    "/api/remote_workers/approve", "/api/remote_workers/reject", "/api/remote_workers/land", "/api/peers/answer_permission", "/api/peers/alias",
    "/api/budget", "/api/chat_budget", "/api/pair/approve", "/api/pair/deny", "/api/pair/revoke", "/api/pair/rename", "/api/worker/instruct", "/api/devices/grant",
    "/api/claim", "/api/release", "/api/landing/resolve", "/api/landing/drop", "/api/landing/merge", "/api/landing/discard", "/api/worker_archive", "/api/worker_unarchive", "/api/worker_remediate", "/api/clear_history",
    "/api/iteration/start", "/api/iteration/stop", "/api/thread/rewind", "/api/thread/fork",
    "/api/peer/prepare", "/api/peer/complete", "/api/peers/allowance", "/api/peers/grants", "/api/peers/controller", "/api/peers/rotate_keys", "/api/peer/unlink", "/api/peer/wake", "/api/peer/link", "/api/peer/identity", "/api/peer/screen/request", "/api/screen/answer", "/api/screen/control", "/api/ship/start", "/api/ship/advance", "/api/peer/thread/pen", "/api/vms/action",
    "/api/git/switch", "/api/git/commit_push", "/api/project/scripts/add", "/api/project/scripts/remove", "/api/project/scripts/run",
    "/api/schedules/add", "/api/schedules/toggle", "/api/schedules/remove", "/api/schedules/prune_stale",
    "/api/auth/logout", "/api/accounts/switch"})


# Domain helpers live in hud_server.helpers; re-exported here for backwards compatibility.
from hud_server.helpers import (
    _epoch,
    _child_threads_by_parent,
    _conversation_links,
    _is_starting_chat,
    _principal_checkpoints,
    _safe_git_ref,
    _uncommitted_diff,
    _is_git_repo,
    _default_git_repo,
    _landing_diff,
    _BRANCH_REFS_CACHE,
    _branch_refs,
    _branch_refs_fn,
    _settle_worker_branch,
    fastmail_mute_station,
    _STATUS_CACHE,
    _STATUS_LOCK,
    _STATUS_FRESH_TTL,
    _STATUS_STALE_TTL,
    _refresh_status_bg,
    _status_cached,
    COMPACT_CMD,
    _CTX_MAX,
    _QUEUE_COMPACT,
    _CTX_CACHE,
    _claude_tail_context,
    _project_allowed,
    _chat_context_info,
    _chat_compact,
    _opencode_db_file,
    _provider_archive_or_delete,
    dags_payload,
)


def _invalidate_threads_cache(handler=None) -> None:
    """Drop cached /api/chats + /api/threads snapshots after a thread mutation.

    threads_routes keeps stale-while-revalidate caches (5s fresh / 30s stale); a mutation
    must clear them so an immediate re-fetch sees the change. Also clears the handler
    class' `lite` mention cache. Best-effort: cache clearing must never fail the mutation.
    """
    try:
        from hud_server.routes import threads_routes as _threads_routes
        _threads_routes.invalidate_threads_cache()
    except Exception:
        pass
    try:
        cls = type(handler) if handler is not None else None
        if cls is not None and cls.__dict__.get("_lite_chats") is not None:
            cls._lite_chats = {}
    except Exception:
        pass


def search_payload(q: str) -> Dict[str, Any]:
    q = (q or "").strip()
    if len(q) < 3:
        return {"results": []}
    from cli_tools import chats as _chats
    text = _chats.t_search_chat(quote=q, peers_too=False)
    return {"results": [], "text": str(text or "")[:4000]}


_PEER_DECISION_TYPES = {"text", "edit", "task_list", "error"}


def _peer_event_ok(ev, decisions: bool) -> bool:
    """Linked stations never see private events; a 'decisions' grant sees only outcome blocks."""
    if not isinstance(ev, dict) or ev.get("visibility") == "private":
        return False
    return not decisions or ((ev.get("block") or {}).get("type") in _PEER_DECISION_TYPES)


def _peer_frame_ok(frame: str, decisions: bool) -> bool:
    for line in frame.splitlines():
        if line.startswith("data: "):
            try:
                ev = json.loads(line[6:])
            except ValueError:
                return True
            if isinstance(ev, dict) and ("block" in ev or "visibility" in ev):
                return _peer_event_ok(ev, decisions)
    return True


from hud_server.streaming import StreamingMixin


class _BodyReader:
    """The request's body only: reads stop at Content-Length, and `left` says what wasn't read."""

    def __init__(self, raw, length: int):
        self._raw = raw
        self.left = int(length)

    def read(self, n: int = -1) -> bytes:
        if self.left <= 0:
            return b""
        n = self.left if n is None or n < 0 else min(int(n), self.left)
        data = self._raw.read(n)
        self.left -= len(data)
        if not data:
            self.left = 0
        return data

    def readline(self, limit: int = -1) -> bytes:
        if self.left <= 0:
            return b""
        limit = self.left if limit is None or limit < 0 else min(int(limit), self.left)
        data = self._raw.readline(limit)
        self.left -= len(data)
        if not data:
            self.left = 0
        return data

    def __getattr__(self, name):
        return getattr(self._raw, name)


class SubwayHUDHandler(StreamingMixin, http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SubwayHUD"
    sys_version = ""

    def log_message(self, format, *args):
        pass

    # ---- request gate ----

    def parse_request(self):
        ok = super().parse_request()
        if ok:
            self._apply_tunnel_origin()
        return ok

    def _apply_tunnel_origin(self) -> None:
        """Requests forwarded by the tunnel connector arrive on loopback but come from a remote device.

        With the connector's secret they are marked remote (client address `tunnel:<device>`), so no
        loopback privilege applies. A wrong secret is refused in `_gate`. Without the header, nothing changes.
        """
        self._tunnel_bad = False
        presented = self.headers.get("X-Subway-Tunnel")
        if presented is None:
            return
        device = re.sub(r"[^0-9a-f]", "", (self.headers.get("X-Subway-Tunnel-Device") or "").lower())[:32] or "unknown"
        peer = (self.client_address or ("", 0))[0]
        self._tunnel_bad = not _tunnel_secret_ok(presented, peer)
        self.client_address = ("tunnel:" + device, 0)

    def _port(self) -> int:
        return int(self.server.server_address[1])

    def _host_ok(self) -> bool:
        """Refuses DNS rebinding: a hostile domain pointed at 127.0.0.1 still sends its own Host."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        allowed = {"127.0.0.1", "localhost", "::1"}
        allowed.update(x.strip().lower().rstrip(".") for x in os.environ.get("SUBWAY_HUD_HOSTS", "").split(",") if x.strip())
        host = host.rstrip(".")
        bound_host = getattr(_s, "HUD_HOST", None)
        if bound_host:
            h = bound_host.strip().lower().rstrip(".")
            if h in ("0.0.0.0", "::"):
                extra = {x.strip().lower() for x in os.environ.get("SUBWAY_HUD_HOSTS", "").split(",") if x.strip()}
                if host in allowed or host in extra:
                    return True
                try:
                    ipaddress.ip_address(host)
                    return True
                except (ValueError, AttributeError):
                    return False
            allowed.add(h)
        return host in allowed

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        port = self._port()
        allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        bound_host = getattr(_s, "HUD_HOST", None)
        if bound_host and bound_host not in ("127.0.0.1", "0.0.0.0", "::"):
            allowed.add(f"http://{bound_host}:{port}")
        allowed.update(o.strip() for o in os.environ.get("SUBWAY_HUD_ORIGINS", "").split(",") if o.strip())
        return origin in allowed

    def _presented_tokens(self) -> List[str]:
        """Every place a token may arrive, in the order `_authorized` checks them."""
        header = self.headers.get("X-Subway-Token", "").strip()
        auth = self.headers.get("Authorization", "").strip()
        bearer = auth[7:].strip() if auth.startswith("Bearer ") else ""
        cookie_token = ""
        cookie_header = self.headers.get("Cookie", "")
        if cookie_header:
            try:
                jar = http.cookies.SimpleCookie(cookie_header)
                morsel = jar.get("subway_token")
                if morsel:
                    cookie_token = morsel.value.strip()
            except Exception:
                cookie_token = ""
        return [t for t in (header, bearer, cookie_token) if t]

    def _authorized(self) -> bool:
        """Set `self._scope` and `self._device_id`; False when the request may not proceed."""
        self._scope = "full"
        self._device_id = ""
        self._revoked = False
        expected = _s.hud_token()
        candidates = self._presented_tokens()
        if expected:
            for cand in candidates:
                if hmac.compare_digest(cand, expected):
                    return True
        # A paired device token. Its scope decides what it may do (38c), and a revoked device
        # is reported as revoked rather than as a wrong token, so the phone can re-pair itself.
        for cand in candidates:
            try:
                device = pairing.find_device(cand)
            except Exception:
                device = None
            if not device:
                continue
            if device.get("revoked"):
                self._revoked = True
                continue
            self._scope = pairing._normalise_scope(device.get("scope"))
            self._device_id = str(device.get("device_id") or "")
            with contextlib.suppress(Exception):
                pairing.touch(cand, platform=pairing.platform_from_ua(self.headers.get("User-Agent", "")))
            return True
        return False

    def _security_headers(self, nonce: str = "") -> None:
        # Antigravity ADE hosts MCP Apps in an isolated sandbox iframe whose embedding
        # origin is unique/opaque or https://, which `frame-ancestors` could not match.
        # The HUD binds strictly to loopback (127.0.0.1) and every /api/* route is
        # protected by X-Subway-Token + a Host-header check, so allow those sandbox
        # embeds (loopback + https:) in frame-ancestors. Those token/host checks are
        # unaffected. On `/` when `?ade=1` is passed we omit frame-ancestors entirely
        # for ADE; the token + Host protections remain in force.
        parsed = urllib.parse.urlparse(getattr(self, "path", "") or "")
        ade = (urllib.parse.parse_qs(parsed.query).get("ade") or [""])[0].strip().lower() in ("1", "true", "yes")
        ade_frame_root = ade and parsed.path in ("/", "/index.html")
        frame_ancestors = ("frame-ancestors 'self' vscode-webview: vscode-file: "
                           "http://127.0.0.1:* http://localhost:* https://localhost:* https://*")
        csp_parts = ["default-src 'none'", "connect-src 'self'", "manifest-src 'self'", "img-src 'self' data: blob:", "media-src 'self' blob:",
                     "base-uri 'none'", "form-action 'none'",
                     "font-src https://fonts.gstatic.com", "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
                     "script-src 'self'" + (f" {repr('nonce-' + nonce)}" if nonce else ""), "frame-src 'self'"]
        if not ade_frame_root:
            csp_parts.append(frame_ancestors)
        self.send_header("Content-Security-Policy", "; ".join(csp_parts))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _cors_origin(self) -> str:
        """Cross-origin access is opt-in per origin, never a wildcard. Empty by default."""
        headers = getattr(self, "headers", None)
        if headers is None:
            return ""
        origin = (headers.get("Origin") or "").strip()
        if not origin:
            return ""
        allowed = {o.strip() for o in os.environ.get("SUBWAY_HUD_CORS_ORIGINS", "").split(",") if o.strip()}
        return origin if origin in allowed else ""

    def _send_raw_json(self, status: int, payload: bytes, extra_headers: Optional[Dict[str, str]] = None) -> None:
        """Resend a stored JSON answer as-is (idempotent replay)."""
        self.send_response(status)
        cors = self._cors_origin()
        if cors:
            self.send_header("Access-Control-Allow-Origin", cors)
            self.send_header("Vary", "Origin")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self._security_headers()
        self.end_headers()
        self.wfile.write(payload)

    def _audit_actor(self) -> dict:
        dev = getattr(self, "_device_id", "") or ""
        if dev:
            name = next((d.get("name") or d.get("device") or "Device" for d in pairing.list_devices()
                         if d.get("device_id") == dev), "Device")
            return {"kind": "device", "id": dev, "name": name}
        return {"kind": "mac", "id": "mac", "name": "This Mac"}

    def _maybe_audit(self, status: int, data: Any = None) -> None:
        if getattr(self, "command", "") != "POST" or getattr(self, "_audited", False):
            return
        path = urllib.parse.urlparse(self.path).path
        if path not in AUDITED:
            return
        self._audited = True
        try:
            import security.audit as audit
            target = audit.target_of(getattr(self, "_audit_payload", None))
            if path in audit.SPAWN_ACTIONS and "worker_id" not in target:
                wid = audit.worker_id_in(data)
                if wid:
                    target["worker_id"] = wid
            if "worker_id" not in target and isinstance(getattr(self, "_audit_payload", None), dict):
                pid = str(self._audit_payload.get("id") or "")
                if pid.startswith("worker_"):
                    target["worker_id"] = pid[:120]
            audit.record(self._audit_actor(), path, target, ok=status < 400)
        except Exception:
            pass

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        if str(getattr(self, "path", "")).startswith("/api/"):  # API clients get JSON, not an HTML page
            self.send_json({"error": message or self.responses.get(code, ("error",))[0]}, code)
            return
        super().send_error(code, message, explain)

    def send_json(self, data: Any, status: int = 200, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self._maybe_audit(status, data)
        try:
            payload = json.dumps(data).encode("utf-8")
            idem = getattr(self, "_idem", None)
            if idem:
                # Remember this answer so a retry with the same request key gets it back unchanged.
                self._idem = None
                from hud_server import idempotency
                idempotency.finish(idem[0], idem[1], status, payload)
            from hud_server import wire
            hdrs = getattr(self, "headers", None) or {}
            etag = None
            if status == 200 and getattr(self, "command", "") == "GET":
                etag = wire.etag_for(payload)
                if wire.etag_matches(hdrs.get("If-None-Match"), etag):
                    status, payload = 304, b""
            body, encoding = wire.encode_body(payload, hdrs.get("Accept-Encoding")) if payload else (payload, None)
            self.send_response(status)
            cors = self._cors_origin()
            vary = ["Accept-Encoding"]
            if cors:
                self.send_header("Access-Control-Allow-Origin", cors)
                vary.insert(0, "Origin")
            self.send_header("Vary", ", ".join(vary))
            if etag:
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")  # always revalidate; never serve stale state
            if status != 304:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            if encoding:
                self.send_header("Content-Encoding", encoding)
            self.send_header("Content-Length", str(len(body)))
            for _hk, _hv in (extra_headers or {}).items():
                self.send_header(_hk, _hv)
            self._security_headers()
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _deny(self, status: int, message: str) -> None:
        self.send_json({"error": message}, status)

    def _redirect(self, location: str) -> None:
        try:
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self._security_headers()
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            return

    def _gate(self, api: bool) -> bool:
        if getattr(self, "_tunnel_bad", False):
            self._deny(403, "Bad tunnel credential")
            return False
        if not self._host_ok():
            self._deny(403, "Host not allowed")
            return False
        if not self._origin_ok():
            self._deny(403, "Origin not allowed")
            return False
        if api and not self._authorized():
            if getattr(self, "_revoked", False):
                # Distinct from a bad token: the device was removed on the Mac, so the phone
                # must throw its key away and pair again rather than retry.
                self.send_json({"error": "This device was removed on the station", "reason": "device_revoked"}, 401)
            else:
                self._deny(401, "Missing or invalid token")
            return False
        if api:
            _scope = getattr(self, "_scope", "full")
            _route = urllib.parse.urlparse(self.path).path
            _method = getattr(self, "command", "GET")
            if pairing._normalise_scope(_scope) == pairing.SCOPE_PEER:
                from network import peers as peers
                _dev = getattr(self, "_device_id", "") or ""
                _rok, _retry = peers.rate_ok(_dev)
                if not _rok:
                    with _peer_rate_audit_lock:
                        _now = time.time()
                        _last = _peer_rate_audit_last.get(_dev, 0.0)
                        _do_audit = (_now - _last) >= 60.0
                        if _do_audit:
                            _peer_rate_audit_last[_dev] = _now
                    if _do_audit:
                        try:
                            import security.audit as audit
                            audit.record(self._audit_actor(), "peer_rate_limit", {"device_id": _dev[:120]}, ok=False)
                        except Exception:
                            pass
                    _body = json.dumps({"error": "too many requests from this linked station"}).encode("utf-8")
                    try:
                        self.send_response(429)
                        self.send_header("Retry-After", str(_retry))
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self.send_header("Content-Length", str(len(_body)))
                        self._security_headers()
                        self.end_headers()
                        self.wfile.write(_body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    return False
                allowed, reason = peers.allows(_dev, _route, _method)
            else:
                allowed, reason = pairing.scope_allows(_scope, _route, _method)
            if not allowed:
                self._deny(403, reason)
                return False
        return True

    # ---- verbs ----

    def do_OPTIONS(self):
        # Cross-origin is opt-in by origin (SUBWAY_HUD_CORS_ORIGINS); everything else gets nothing.
        cors = self._cors_origin() if self._host_ok() else ""
        if not cors:
            self.send_response(403)
            self.end_headers()
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", cors)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Subway-Token, Mcp-Method, Mcp-Name")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Vary", "Origin")
        self.end_headers()

    def do_HEAD(self):
        if not self._host_ok():
            self.send_response(403)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()

    def _hud_next_dir(self) -> str:
        return os.path.realpath(os.path.join(os.path.dirname(os.path.dirname(__file__)), "hud_next"))

    def _serve_hud_next_page(self) -> None:
        hud_next_dir = self._hud_next_dir()
        idx = os.path.join(hud_next_dir, "index.html")
        try:
            with open(idx, "r", encoding="utf-8") as f:
                page = f.read()
        except OSError as e:
            self._deny(500, f"HUD page missing: {e}")
            return
        nonce = secrets.token_urlsafe(16)
        client_ip = ""
        with contextlib.suppress(Exception):
            client_ip = self.client_address[0]
        try:
            remote_loopback = ipaddress.ip_address(client_ip).is_loopback if client_ip else False
        except (ValueError, AttributeError):
            remote_loopback = False
        token = _s.hud_token() if remote_loopback else ""
        page = page.replace('<meta name="subway-token" content="">',
                            f'<meta name="subway-token" content="{token}">', 1)
        shim = (
            '<script nonce="__CSP_NONCE__">(function(){'
            'var m=document.querySelector(\'meta[name="subway-token"]\');'
            'var t=m?m.content:"";function s(u){try{return new URL(u,location.origin)}catch(e){return null}}'
            'var F=window.fetch;window.fetch=function(i,init){var u=typeof i==="string"?i:(i&&i.url)||"";var p=s(u);'
            'if(p&&p.origin===location.origin&&p.pathname.indexOf("/api/")===0&&t){'
            'if(init&&init.headers&&typeof init.headers.append==="function"){init=new Object(init);init.headers=new Headers(init.headers);init.headers.set("X-Subway-Token",t)}'
            'else{init=init?Object.assign({},init):{};var h=new Headers(init.headers||((typeof i!=="string"&&i&&i.headers)?i.headers:undefined));h.set("X-Subway-Token",t);init.headers=h}}'
            'return F.call(this,i,init)};'
            # In an IDE webview the HUD is a cross-site frame, so the SameSite=Strict cookie is dropped
            # and a plain <img src="/api/..."> 401s (broken previews). Framed only: load those images
            # through the token-carrying fetch and show them as blob: URLs.
            'if(t&&window.self!==window.top){'
            'var fx=function(el){var a=el.getAttribute("src");if(!a||a.indexOf("blob:")===0||el.__swSrc===a)return;'
            'var p=s(a);if(!p||p.origin!==location.origin||p.pathname.indexOf("/api/")!==0)return;el.__swSrc=a;'
            'window.fetch(a,{cache:"no-store"}).then(function(r){if(!r.ok)throw 0;return r.blob()}).then(function(b){'
            'if(el.__swSrc!==a)return;if(el.__swBlob)URL.revokeObjectURL(el.__swBlob);el.__swBlob=URL.createObjectURL(b);el.src=el.__swBlob}).catch(function(){})};'
            'var sc=function(n){if(n.nodeType!==1)return;if(n.tagName==="IMG")fx(n);else if(n.querySelectorAll){var l=n.querySelectorAll("img[src]");for(var k=0;k<l.length;k++)fx(l[k])}};'
            'new MutationObserver(function(ms){for(var x=0;x<ms.length;x++){var mu=ms[x];'
            'if(mu.type==="attributes")fx(mu.target);else for(var y=0;y<mu.addedNodes.length;y++)sc(mu.addedNodes[y])}})'
            '.observe(document.documentElement,{childList:true,subtree:true,attributes:true,attributeFilter:["src"]});'
            'document.addEventListener("DOMContentLoaded",function(){sc(document.documentElement)})}'
            '})();</script>'
        ).replace("__CSP_NONCE__", nonce)
        # EventSource cannot send headers, and in an IDE webview iframe the SameSite=Strict cookie is
        # dropped as cross-site, so every stream 401'd there. Streams go over fetch (header above).
        es_shim = _eventsource_fetch_js()
        if es_shim and token:
            shim += f'<script nonce="{nonce}">{es_shim}</script>'
        if "</head>" in page:
            page = page.replace("</head>", shim + "\n</head>", 1)
        else:
            page = shim + page
        payload = page.encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            if token:
                self.send_header(
                    "Set-Cookie",
                    f"subway_token={token}; Path=/api/; HttpOnly; SameSite=Strict",
                )
            self._security_headers(nonce)
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _serve_hud_next_asset(self, path: str) -> None:
        """Serve hud_next static root files and allowed subdirs (icons/, wallpaper/, logo/)."""
        rel = path.lstrip("/").split("?", 1)[0]
        if os.path.isabs(rel):
            rel = rel[1:]
        hud_next_dir = self._hud_next_dir()
        root = hud_next_dir
        if re.fullmatch(r"wallpaper/custom\.(png|jpg|webp)", rel):
            # The uploaded wallpaper lives in the user's state dir, not the repo.
            root = os.path.realpath(os.path.join(_s.SUBWAY_DIR, "wallpaper"))
            full = os.path.realpath(os.path.join(root, os.path.basename(rel)))
        else:
            full = os.path.realpath(os.path.join(hud_next_dir, rel))
        if not full.startswith(root + os.sep) or not os.path.isfile(full):
            self._deny(404, "Not found")
            return
        base = os.path.basename(rel)
        if base.startswith(".") or base.endswith(".txt") or base.endswith(".bak"):
            self._deny(404, "Not found")
            return
        if rel.startswith(("icons/", "wallpaper/", "logo/", "assets/devices/")):
            depth = 2 if rel.startswith("assets/devices/") else 1  # device frame images sit one level deeper
            if "/" not in rel.rstrip("/") or rel.count("/") != depth:
                self._deny(404, "Not found")
                return
        elif "/" in rel:
            self._deny(404, "Not found")
            return
        ext = os.path.splitext(rel)[1].lower()
        kinds = {
            ".js": "text/javascript",
            ".css": "text/css",
            ".html": "text/html",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".ico": "image/x-icon",
            ".woff2": "font/woff2",
            ".webmanifest": "application/manifest+json",
        }
        kind = kinds.get(ext)
        if not kind:
            self._deny(404, "Not found")
            return
        if ext == ".html" and rel != "block_demos.html":
            self._deny(404, "Not found")
            return
        if not re.fullmatch(r"(?:icons/|wallpaper/|logo/|assets/devices/)?[A-Za-z0-9._-]+\.(?:html|js|css|svg|png|jpg|jpeg|webp|gif|ico|woff2|webmanifest)", rel):
            self._deny(404, "Not found")
            return
        try:
            with open(full, "rb") as f:
                payload = f.read()
        except OSError:
            self._deny(404, "Not found")
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", f"{kind}; charset=utf-8" if kind.startswith("text/") or kind == "image/svg+xml" or kind == "application/manifest+json" else kind)
            self.send_header("Content-Length", str(len(payload)))
            is_static_img = kind.startswith("image/") and not rel.startswith("wallpaper/custom.")
            self.send_header("Cache-Control", "public, max-age=3600" if is_static_img else "no-store")
            self._security_headers()
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            return

    # SSE streaming methods (_stream_events, _stream_manifest, _stream_worker_log,
    # _stream_diff, _stream_diagnostics) live in hud_server.streaming.StreamingMixin.

    def do_GET(self):
        pr = urllib.parse.urlparse(self.path)
        path = pr.path
        query = urllib.parse.parse_qs(pr.query)

        if path in ("/api/peer/manifest", "/api/peer/manifest/stream"):
            if not self._gate(api=True):
                return
            from network import peers as _peers
            tid = (query.get("thread") or [""])[0].strip()
            if tid and threads.is_chat_excluded({"id": tid}, base_dir=_s.SUBWAY_DIR):
                self._deny(403, "Thread not shared")
                return
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            as_peer = pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER
            decisions = bool(as_peer and me and _peers.effective_grants(me).get("chats") == "decisions")
            self._peer_manifest = "decisions" if decisions else "full"
            path = path.replace("/api/peer/manifest", "/api/manifest", 1)

        from hud_server.routes.peer_routes import handle_get_peer_routes
        if handle_get_peer_routes(self, path, query):
            return

        if path.startswith("/api/mcp/proxy/"):
            if self._gate(api=False):
                from mcp import proxy as mcp_proxy
                mcp_proxy.handle(self, "GET")
            return
        if path == "/healthz":
            if self._gate(api=False):
                self.send_json({"service": "subway", "version": _s.VERSION, "pid": os.getpid()})
            return
        if path == "/api/mcp/connect":
            if not self._gate(api=True):
                return
            from mcp import connect_api as mcp_connect_api
            _mc_proj = (query.get("project") or [""])[0]
            if str(_mc_proj).strip() and not _project_allowed(_mc_proj):
                self._deny(403, "project folder is not a known station project")
                return
            status, body = mcp_connect_api.handle_get(_mc_proj)
            self.send_json(body, status=status)
            return
        if path == "/api/providers/setup":
            if not self._gate(api=True):
                return
            try:
                from install import detect_environments
                from providers import setup as provider_setup
                self.send_json(provider_setup.setup_payload(detect_environments()))
            except Exception as e:
                self.send_json({"error": str(e)}, status=500)
            return
        if path == "/api/providers/status":
            if not self._gate(api=True):
                return
            try:
                from providers import status as provider_status_mod
                refresh = (query.get("refresh") or [""])[0] in ("1", "true")
                self.send_json({"providers": provider_status_mod.all_status(refresh=refresh)})
            except Exception as e:
                self.send_json({"providers": [], "error": str(e)}, status=500)
            return
        if path == "/api/providers/approval":
            if self._gate(api=True):
                key = (query.get("provider") or [""])[0]
                self.send_json({"provider": key, "approval": __import__("providers.approval", fromlist=["x"]).safe_get(key)})
            return
        if path == "/api/providers/login":
            if not self._gate(api=True):
                return
            try:
                from providers import login as provider_login
                status, body = provider_login.login_status((query.get("key") or [""])[0])
                self.send_json(body, status=status)
            except Exception as e:
                self.send_json({"error": str(e)}, status=500)
            return
        if path == "/api/providers/discovered":
            if not self._gate(api=True):
                return
            try:
                from providers import discover
                self.send_json({"providers": discover.discover_providers(force=(query.get("refresh") or [""])[0] in ("1", "true"))})
            except Exception as e:
                self.send_json({"providers": [], "error": str(e)})
            return
        if path == "/api/providers/local_data":
            if not self._gate(api=True):
                return
            try:
                from providers import local_data
                self.send_json({"providers": local_data.leftovers(
                    force=(query.get("refresh") or [""])[0] in ("1", "true"))})
            except Exception as e:
                self.send_json({"providers": [], "error": str(e)}, status=500)
            return
        if path == "/api/providers/registry":
            if not self._gate(api=True):
                return
            try:
                from providers import registry as provider_registry
                # Only ids and display names: the settings form must not hardcode providers.
                self.send_json({"providers": [
                    {"id": str(p.get("id") or ""), "name": str(p.get("name") or p.get("id") or "")}
                    for p in provider_registry.providers()
                    if isinstance(p, dict) and p.get("id")
                ]})
            except Exception as e:
                self.send_json({"providers": [], "error": str(e)}, status=500)
            return
        if path == "/api/fork_targets":
            if not self._gate(api=True):
                return
            import forks
            try:
                self.send_json({"targets": forks.fork_targets()})
            except Exception as e:
                self.send_json({"targets": {}, "error": str(e)})
            return

        if path == "/api/mcp/hub/servers":
            if not self._gate(api=True):
                return
            import hub_tools
            status, body = hub_tools.handle_get_servers((query.get("project") or [""])[0])
            self.send_json(body, status=status)
            return

        if path == "/api/reload":
            if not self._gate(api=True):
                return
            reloaded, msg = False, ""
            if hasattr(_s, "check_and_reload"):
                with contextlib.suppress(Exception):
                    reloaded, msg = _s.check_and_reload(force=True)
            self.send_json({"ok": True, "reloaded": reloaded, "message": msg, "version": _s.VERSION, "pid": os.getpid()})
            return
        if path in ("/", "/index.html"):
            if self._gate(api=False):
                self._serve_hud_next_page()
            return
        if path in ("/classic", "/classic/"):
            # Legacy `hud/` classic UI retired; send old links to the hud_next dashboard at `/`.
            if self._gate(api=False):
                self._redirect("/")
            return
        if path != "/" and not path.startswith("/api/"):
            # hud_next static files at root and allowed subdirs
            if re.fullmatch(r"/[A-Za-z0-9._-]+\.(?:js|css|svg|png|jpg|jpeg|webp|woff2|webmanifest)", path) or path == "/block_demos.html" or \
               re.fullmatch(r"/(?:icons|wallpaper|logo)/[A-Za-z0-9._-]+\.(?:js|css|svg|png|jpg|jpeg|webp|woff2)", path):
                if self._gate(api=False):
                    self._serve_hud_next_asset(path)
                return
        if not path.startswith("/api/"):
            self._deny(404, "Not found")
            return
        if path == "/api/collab/people" or path.startswith("/api/collab/people/"):
            if not self._gate(api=True):
                return
            from hud_server import collab_people
            actor = str(getattr(self, "_device_id", "") or "master")
            master = not bool(getattr(self, "_device_id", ""))
            try:
                status, body = collab_people.handle_get(self.path, actor, master=master)
                if status is not None:
                    self.send_json(body, status=status)
            except Exception as exc:
                self._deny(500, str(exc))
            return
        if path.startswith("/api/collab/"):
            if not self._gate(api=True):
                return
            from hud_server import collab_api
            res = collab_api.handle_get(path)
            if res is not None:
                self.send_json(res[1], status=res[0])
                return
        if path == "/api/settings":
            if not self._gate(api=True):
                return
            from hud_server import settings_api
            status, body = settings_api.handle_get({"group": (query.get("group") or [""])[0]})
            self.send_json(body, status=status)
            return
        if path == "/api/pair/status":
            # The polling phone has no token yet; the host gate still applies, and nothing is
            # handed over unless the Mac approved this exact request id.
            if self._gate(api=False):
                ip = str(self.client_address[0]) if self.client_address else ""
                if not pairing.status_rate_ok(ip):
                    self.send_json({"error": "Too many pairing checks, wait a minute",
                                    "retry_after": 60}, status=429)
                    return
                st = pairing.status((query.get("request_id") or [""])[0])
                if st.get("status") == "unknown":
                    pairing.note_status_miss(ip)
                self.send_json(st)
            return
        if not self._gate(api=True):
            return

        if path == "/api/events":
            self._stream_events()
            return

        if path == "/api/manifest/stream":
            self._stream_manifest()
            return

        if path == "/api/chat_stream":
            self.send_json({"error": "retired: use /api/manifest"}, status=410)
            return

        if path == "/api/debug/stacks":
            import sys, threading, traceback
            root = os.getcwd()
            tmap = {t.ident: t for t in threading.enumerate()}
            stack_rows = []
            for ident, fr in sys._current_frames().items():
                t = tmap.get(ident)
                stack = []
                for fi in traceback.extract_stack(fr)[-25:]:
                    fn = fi.filename
                    if fn.startswith(root + os.sep):
                        fn = os.path.relpath(fn, root)
                    stack.append(f"{fn}:{fi.lineno} {fi.name}")
                stack_rows.append({"name": t.name if t else None, "ident": ident, "daemon": t.daemon if t else None, "stack": stack})
            self.send_json({"threads": stack_rows, "count": len(stack_rows)})
            return

        if path == "/api/manifest":
            from hud_server.routes.manifest_routes import handle_get_manifest
            handle_get_manifest(self, query)
            return

        if path == "/api/blob":
            from system import vfs
            rel = (query.get("path") or query.get("p") or [""])[0]
            sha = (query.get("sha") or [""])[0]
            proj = query.get("project", [""])[0]
            if str(proj).strip() and not _project_allowed(proj):
                self._deny(403, "project folder is not a known station project")
                return
            try:
                self.send_json(vfs.blob(
                    project_dir=query.get("project", [""])[0],
                    rel=rel,
                    sha=sha,
                    subway_dir=str(_s.SUBWAY_DIR),
                ))
            except FileNotFoundError as e:
                self._deny(404, str(e))
            except ValueError as e:
                self._deny(400, str(e))
            return

        if path == "/api/outbox/idempotency":
            from system import vfs
            entries = vfs._idem_load(str(_s.SUBWAY_DIR))
            self.send_json({"count": len(entries), "keys": sorted(entries)[:50]})
            return

        if path == "/api/ide/state":
            self.send_json(ide_state.read_snapshot())
            return

        if path == "/api/ping":
            now = time.time()
            with _s._usage_lock:
                sources = {k: {"age_s": round(now - v["fetched_at"], 1) if v.get("fetched_at") else None,
                               "latency_ms": v.get("latency_ms"), "error": v.get("error")} for k, v in _s._usage.items()}
            self.send_json({"version": _s.VERSION, "pid": os.getpid(), "time": now, "sources": sources})
            return

        if path == "/api/status":
            _s._viewer_seen = time.time()
            d = _status_cached(query.get("project", [""])[0])
            if query.get("view", [""])[0] == "next":
                from hud_server import next_view
                models = query.get("models", ["0"])[0] in ("1", "true", "yes")
                self.send_json(next_view.slim(d if isinstance(d, dict) else {}, models=models))
                return
            rev = d.get("models_track_rev") if isinstance(d, dict) else None
            if rev and query.get("models_rev", [""])[0] == rev:
                d = {k: v for k, v in d.items() if k != "models_track"}
            self.send_json(d)
            return

        if path == "/api/project_settings":
            from core import settings_layers
            project = query.get("project", [""])[0]
            self.send_json({"project": project, "values": settings_layers.project_values(project)})
            return

        if path == "/api/slash_commands":
            from core import settings_layers
            import chat.slash_commands as slash_commands
            chat = (query.get("chat") or [""])[0].strip()
            project = (query.get("project") or [""])[0].strip()
            if not project and chat:
                try:
                    project = settings_layers.project_for_chat(chat)
                except Exception:
                    project = ""
            raw_prov = (query.get("provider") or [""])[0].strip()
            if not raw_prov and chat:
                resolved = {}
                try:
                    if chat.startswith("worker_"):
                        resolved = _s._load_worker(chat) or {}
                    else:
                        resolved = _s.resolve(chat, "", "") or {}
                except Exception:
                    resolved = {}
                if isinstance(resolved, dict):
                    raw_prov = str(
                        resolved.get("agent")
                        or resolved.get("provider")
                        or resolved.get("source")
                        or ""
                    ).strip()
            prov = slash_commands.normalize_provider(raw_prov)
            cmds, stamp = slash_commands.commands_with_stamp(prov, project or None)
            self.send_json({"provider": prov, "commands": cmds, "stamp": float(stamp)})
            return

        if path == "/api/pair/list":
            self.send_json({"requests": pairing.list_requests(include_done=False), "devices": pairing.list_devices()})
            return

        if path == "/api/thread_log":
            self.send_json({"threads": threads.list_threads(_s.SUBWAY_DIR)})
            return

        if path == "/api/routing_weights":
            data = _s.load_routing_weights() if hasattr(_s, "load_routing_weights") else {}
            self.send_json(data)
            return

        if path == "/api/conversation/preview":
            chat_id = (query.get("chat_id") or query.get("id") or [""])[0].strip()
            to_provider = (query.get("to_provider") or query.get("provider") or [""])[0].strip().lower()
            if not chat_id:
                self._deny(400, "Missing chat_id")
                return
            from chat import swap as conversation_swap
            self.send_json(conversation_swap.preview_swap(chat_id, to_provider))
            return

        if path == "/api/chat_context":
            cid = query.get("id", [""])[0]
            if not cid:
                self._deny(400, "Missing chat id")
                return
            self.send_json(_chat_context_info(cid))
            return
        if path == "/api/chat_read":
            self.send_json({"error": "retired: use /api/manifest"}, status=410)
            return
        if path == "/api/conversation/links":
            self.send_json({"links": _conversation_links()})
            return

        if path == "/api/thread_log_read":
            thread_wanted = query.get("id", [""])[0]
            if not thread_wanted:
                self._deny(400, "Missing thread id")
                return
            try:
                self.send_json(threads.read_thread(_s.SUBWAY_DIR, thread_wanted))
            except ValueError as e:
                self._deny(400, str(e))
            except OSError as e:
                self._deny(404, str(e))
            return

        if path == "/api/composer/project_files":
            q = query.get("q", [""])[0]
            project_dir = query.get("project_dir", [""])[0]
            if str(project_dir).strip() and not _project_allowed(project_dir):
                self._deny(403, "project folder is not a known station project")
                return
            limit_raw = query.get("limit", ["50"])[0]
            try:
                import chat.composer_context as composer_context
                res = composer_context.project_files(q=q, project_dir=project_dir, limit=int(limit_raw))
                self.send_json(res)
            except ValueError as e:
                self._deny(400, str(e))
            except Exception as e:
                self._deny(500, str(e))
            return

        if path == "/api/composer/thread_export":
            thread = query.get("thread", [""])[0]
            fmt = query.get("format", ["md"])[0]
            if not thread:
                self._deny(400, "Missing required 'thread' query parameter")
                return
            try:
                import chat.composer_context as composer_context
                res = composer_context.thread_export(thread=thread, fmt=fmt)
                if fmt.lower() == "json":
                    self.send_json(res)
                else:
                    content = res.get("content", "")
                    mime = res.get("mime_type", "text/plain")
                    payload = content.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", f"{mime}; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload)))
                    self._security_headers()
                    self.end_headers()
                    self.wfile.write(payload)
            except ValueError as e:
                self._deny(400, str(e))
            except Exception as e:
                self._deny(500, str(e))
            return


        if path == "/api/delivery_coverage":
            try:
                from providers import lines as provider_lines
                self.send_json(provider_lines.delivery_coverage())
            except Exception as e:
                self._deny(500, str(e))
            return

        if path == "/api/thread_state":
            tid = query.get("id", [""])[0].strip()
            if not tid:
                self._deny(400, "Missing thread id")
                return
            st_ = thread_state.get(_s.SUBWAY_DIR, tid) or {}
            self.send_json({k: st_.get(k) for k in ("principal_id", "initiator_id", "auto_handoff") if k in st_})
            return

        if path == "/api/thread_settings":
            from core import settings_layers
            tid = query.get("id", [""])[0].strip()
            data = _s._load_json("thread_settings.json")
            overrides = data.get(tid, {}) if isinstance(data, dict) else {}
            overrides = overrides if isinstance(overrides, dict) else {}
            cfg = _s._load_json("config.json")
            universal = {
                "permission_mode": cfg.get("permission_mode") or "ask",
                "terminal_mode": cfg.get("terminal_mode") or "ask",
                "budget_tokens": cfg.get("budget_tokens") or None,
                "compaction": cfg.get("compaction") or "auto",
                "compact_at_tokens": cfg.get("compact_at_tokens") or 80000,
                "thread_wake": cfg.get("thread_wake") or "auto",
            }
            layers = {k: settings_layers.effective(k, tid) for k in settings_layers.LAYERED_KEYS}
            effective = {k: layers[k]["value"] for k in settings_layers.LAYERED_KEYS}
            effective["permission_mode"] = layers["permission_mode"]["value"] or universal["permission_mode"]
            effective["terminal_mode"] = layers["terminal_mode"]["value"] or universal["terminal_mode"]
            effective["budget_tokens"] = overrides.get("budget_tokens", universal["budget_tokens"])
            effective["compaction"] = overrides.get("compaction") or universal["compaction"]
            effective["compact_at_tokens"] = overrides.get("compact_at_tokens", universal["compact_at_tokens"])
            effective["thread_wake"] = layers["thread_wake"]["value"] or universal["thread_wake"]
            self.send_json({"id": tid, "effective": effective, "universal": universal,
                            "overrides": overrides, "layers": layers})
            return

        if path == "/api/tasks":
            from threads import tasks as _tt
            _thr = (query.get("thread") or [""])[0].strip()
            _arch = (query.get("include_archived") or ["0"])[0].strip().lower() in ("1", "true", "yes")
            _snoozed = (query.get("include_snoozed") or ["0"])[0].strip().lower() in ("1", "true", "yes")
            self.send_json({"tasks": _tt.list_(thread=_thr or None, include_archived=_arch, include_snoozed=_snoozed),
                            "statuses": list(_tt.STATUSES),
                            "flags": list(_tt.FLAGS)})
            return

        if path == "/api/tasks/share":
            from threads import tasks as _tt
            _thr = (query.get("thread") or [""])[0].strip()
            self.send_json({"markdown": _tt.t_task_share(_thr)})
            return

        if path == "/api/search":
            q = (query.get("q") or [""])[0].strip()
            self.send_json(search_payload(q))
            return

        if path == "/api/compaction_split":
            import json as _json
            from cli_tools.chats import t_split_compaction
            cid = (query.get("chat_id") or query.get("chat") or [""])[0]
            act = (query.get("action") or ["status"])[0].strip().lower()
            if act not in ("status", "plan"):
                self.send_json({"error": "GET action must be 'status' or 'plan'"}, status=400); return
            out = t_split_compaction(cid, act)
            self.send_json(_json.loads(out) if out.startswith("{") else {"error": out}); return

        if path in ("/api/chats", "/api/threads"):
            from hud_server.routes.threads_routes import handle_get_threads
            handle_get_threads(self, path, query)
            return

        if path == "/api/home_prefs":
            prefs = _s._load_json("home_prefs.json")
            if not isinstance(prefs, dict):
                prefs = {}
            self.send_json({
                "scopes": prefs.get("scopes") if isinstance(prefs.get("scopes"), dict) else {},
                "closed": prefs.get("closed") if isinstance(prefs.get("closed"), dict) else {},
            })
            return

        if path == "/api/archive_settings":
            cfg = _s._load_json("config.json")
            if not isinstance(cfg, dict):
                cfg = {}
            self.send_json({
                "archive": {
                    "compress_days": cfg.get("archive_compress_days", "off"),
                    "delete_days": cfg.get("archive_delete_days", "off"),
                    "branch_days": cfg.get("archive_branch_days", "off"),
                    "choices": ["off", "3", "7", "30", "60", "90"],
                }
            })
            return

        if path == "/api/governor_status":
            try:
                import models.governor as governor
                st = governor.status()
            except Exception:
                st = []
            self.send_json({"sessions": st})
            return

        if path == "/api/principal_settings":
            cfg = _s._load_json("config.json")
            if not isinstance(cfg, dict):
                cfg = {}
            try:
                max_reads = max(0, int(cfg.get("principal_max_reads", 30) or 0))
            except (TypeError, ValueError):
                max_reads = 30
            self.send_json({
                "principal": {
                    "guard_enabled": bool(cfg.get("principal_guard_enabled", True)),
                    "max_reads": max_reads,
                    "mcp_read_tools": guard.principal_mcp_read_tools(cfg),
                    "small_edit_lines": max(0, int(cfg.get("principal_small_edit_lines", 0) or 0)),
                    "turn_edit_lines": max(0, int(cfg.get("principal_turn_edit_lines", 0) or 0)),
                }
            })
            return

        if path == "/api/lanes":
            import workers.lanes as _lanes
            p = str((query.get("project") or [""])[0] or "").strip() or _default_git_repo()
            try:
                data = _lanes.load(p)
                self.send_json({
                    "lanes": _lanes.status(p),
                    "default": data.get("default", ""),
                    "limit": _lanes.limit(),
                    "recommend": _lanes.recommend(p),
                })
            except ValueError as exc:
                self.send_json({"lanes": [], "default": "", "limit": {}, "recommend": {}, "error": str(exc)}, 400)
            return

        if path == "/api/exclusions":
            self.send_json({"exclusions": threads.load_exclusions(_s.SUBWAY_DIR)})
            return

        if path == "/api/copilot_inline_estimate":
            f = os.path.join(_s.SUBWAY_DIR, "copilot_inline_estimate.json")
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except Exception:
                data = {"kind": "copilot_inline_estimate", "estimate": True, "days": {}}
            self.send_json(data)
            return

        if path == "/api/transplant/providers":
            try:
                from transplant import registry as _treg, probe as _tprobe, learn as _tlearn
                cache = _tprobe._load()
                out = []
                for pid, ad in sorted(_treg.adapters().items()):
                    e = cache.get(_tprobe.fingerprint_key(ad))
                    try:
                        moved, where = _tlearn.drifted(ad)
                    except Exception:
                        moved, where = False, ""
                    lp = ({"ok": bool(e.get("ok")), "ts": float(e.get("ts") or 0), "detail": str(e.get("detail") or "")[-300:]}
                          if isinstance(e, dict) else None)
                    out.append({"id": pid, "origin": ad.origin, "drifted": bool(moved), "drift_detail": str(where or ""), "last_probe": lp})
                for pid in _tlearn.unmapped():
                    out.append({"id": pid, "origin": "unmapped", "drifted": False, "drift_detail": "", "last_probe": None})
                self.send_json({"providers": out})
            except Exception as exc:
                self.send_json({"providers": [], "error": str(exc)})
            return

        if path == "/api/acp_pump":
            if not self._gate(api=True):
                return
            import acp_pump as _ap
            self.send_json({"ok": True, "active_sessions": _ap.get_pump().get_session_count()})
            return

        if path == "/api/decisions":
            if not self._gate(api=True):
                return
            from hud_server import data as _hud_data
            self.send_json({"decisions": _hud_data.recent_decisions(limit=50)})
            return

        if path == "/api/provider_profiles":
            try:
                from providers import profiles as _pp
                self.send_json({"profiles": _pp.list_profiles()})
            except Exception as exc:
                self.send_json({"profiles": [], "error": str(exc)})
            return

        if path == "/api/deepai_tunnel":
            if not self._gate(api=True):
                return
            import deepai_tunnel as _dt
            from hud_server import settings_api as _sa
            st = _dt.status()
            st["setting"] = _sa.value("deepai_tunnel")
            self.send_json(st)
            return

        if path == "/api/vms":
            if not self._gate(api=True):
                return
            from system import vm_station as _vm
            from network import peers as peers
            vms = _vm.list_vms()
            plist = peers.list_peers()
            for v in vms:
                match = next(
                    (
                        p
                        for p in plist
                        if p.get("device_id") == f"vm:{v.get('backend')}:{v.get('name')}"
                        or p.get("name") == v.get("name")
                    ),
                    None,
                )
                v["linked"] = bool(match)
                v["peer_id"] = (match or {}).get("peer_id", "")
            self.send_json({"ok": True, "vms": vms})
            return

        if path == "/api/models":
            import models.local as _lm
            cat = _s.model_catalog()
            providers_map = {}
            for m in cat:
                providers_map.setdefault(m.get("provider") or "unknown", []).append(m)
            claude_cfg = _lm._claude_account_catalog() if hasattr(_lm, "_claude_account_catalog") else {}
            if isinstance(claude_cfg, dict) and isinstance(claude_cfg.get("models"), list) and claude_cfg["models"]:
                providers_map["claude"] = [
                    {
                        "provider": "claude",
                        "model": cm.get("id") or "",
                        "name": cm.get("name") or cm.get("id") or "",
                        "efforts": list((cm.get("runtime") or {}).get("effort_levels") or []),
                        "hint": cm.get("description") or "",
                    }
                    for cm in claude_cfg["models"]
                    if isinstance(cm, dict) and cm.get("id")
                ]
            # Pickers list only providers on this machine: built-in default models must not
            # surface a provider the registry knows but can't find installed.
            try:
                from providers import registry as _registry
                _missing = {str(p.get("id") or "").lower() for p in _registry.providers()
                            if p.get("kind") == "catalog" and not p.get("installed")}
            except Exception:
                _missing = set()
            for _pid in [k for k in providers_map if str(k).lower() in _missing]:
                del providers_map[_pid]
            providers_list = []
            for pid, group in providers_map.items():
                models_out = []
                seen_ids = set()
                for m in group:
                    mid = m.get("model") or ""
                    if not mid:
                        continue
                    effs = m.get("efforts")
                    out_id = mid
                    out_name = m.get("label") or m.get("name") or mid
                    if pid == "antigravity" and hasattr(_lm, "_antigravity_base_and_efforts"):
                        out_id, agy_effs = _lm._antigravity_base_and_efforts(mid)
                        if effs is None:
                            effs = agy_effs
                        if effs:
                            out_name = re.sub(r"\s*\([^()]+\)\s*$", "", str(out_name)).strip() or out_id
                    elif effs is None and hasattr(_s, "effort_levels"):
                        effs = _s.effort_levels(pid, mid)
                    if out_id in seen_ids:
                        continue
                    seen_ids.add(out_id)
                    m_entry = {
                        "id": out_id,
                        "name": out_name,
                        "efforts": effs,
                        "hint": m.get("hint") or "",
                        "tag": m.get("tag") or "",
                    }
                    if "max_input_chars" in m:
                        m_entry["max_input_chars"] = m["max_input_chars"]
                    models_out.append(m_entry)
                providers_list.append({
                    "id": pid,
                    "label": pid.replace("-", " ").title(),
                    "models": models_out,
                })
            # Providers whose CLI lists its own models: shown only when that CLI is installed.
            from hud_server import cli_models as _cm
            for _pid in _cm.SPECS:
                if not any(p.get("id") == _pid for p in providers_list):
                    _dv = _cli_models_entry(_pid)
                    if _dv:
                        providers_list.append(_dv)
            self.send_json({"models": cat, "providers": providers_list, "ladder": list(getattr(_s, "LADDER", []))})
            return

        if path == "/api/tunnel/identity":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing identity needs a full-access device")
                return
            from core import subway_home
            p = os.path.join(subway_home.subway_dir(), "tunnel", "station.json")
            try:
                with open(p, "r", encoding="utf-8") as fh:
                    info = json.load(fh)
            except (OSError, ValueError):
                self.send_json({"error": "tunnel not set up"}, 404)
                return
            self.send_json({"sid": info.get("sid"), "x25519_pub": info.get("x25519_pub"), "url": info.get("url")})
            return

        if path == "/api/audit":
            if not self._gate(api=True):
                return
            import security.audit as audit
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            limit = max(1, min(500, int((q.get("limit") or ["100"])[0] or 100)))
            self.send_json({"entries": audit.recent(limit, (q.get("worker_id") or [""])[0], (q.get("actor") or [""])[0])})
            return

        if path == "/api/audit/started":
            if not self._gate(api=True):
                return
            import security.audit as audit
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            ids = [i for i in ((q.get("ids") or [""])[0]).split(",") if i][:200]
            self.send_json({"started": audit.started_by(ids)})
            return

        if path == "/api/peers":
            if not self._gate(api=True):
                return
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as peers
            self.send_json({"peers": peers.list_peers(), "grant_schema": peers.grant_schema()})
            return

        if path == "/api/devices/nearby":
            if not self._gate(api=True):
                return
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import lan_discovery
            self.send_json({"stations": lan_discovery.nearby_stations()})
            return


        if path == "/api/skills":
            if not self._gate(api=True):
                return
            import skills as _skills
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            want_all = (q.get("all") or ["0"])[0] in ("1", "true")
            rows = _skills.skills_rows(_skills.index_skills(all=want_all), (q.get("q") or [""])[0])
            self.send_json({"skills": rows, "count": len(rows)})
            return

        if path == "/api/railyard":
            if not self._gate(api=True):
                return
            try:
                import railyard
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                provider = (qs.get("provider") or [""])[0].strip()
                kind = (qs.get("kind") or [""])[0].strip()
                q = (qs.get("q") or [""])[0].strip()
                rows = railyard.find_features(query=q, kind=kind, provider=provider)
                self.send_json({
                    "features": rows[:500],
                    "count": len(rows),
                    "status": railyard.registry_status(),
                    "providers": sorted({r.get("provider") for r in rows if r.get("provider")}),
                })
            except Exception as e:
                self.send_json({"features": [], "count": 0, "error": str(e)})
            return

        if path == "/api/apps":
            if not self._gate(api=True):
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            st = (q.get("station") or [""])[0].strip()
            if st and st != "here":
                from network import peers as _peers
                res = _peers.remote_apps(st)
                self.send_json({"ok": not res.get("error"), **res})
                return
            from hud_server import app_connectors
            self.send_json({"ok": True, "apps": app_connectors.list_apps()})
            return

        if path == "/api/usage/work":
            import workers.metrics as work_metrics
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                days = min(365.0, max(0.04, float((q.get("days") or ["1"])[0] or 1)))
            except ValueError:
                days = 1.0
            self.send_json(work_metrics.compute(days=days, project_dir=(q.get("project") or [""])[0]))
            return
        if path == "/api/usage/ledger":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "usage ledger needs a full-access device")
                return
            from usage import ledger as usage_ledger
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                since = float((q.get("since") or ["0"])[0] or 0)
            except ValueError:
                since = 0.0
            self.send_json(usage_ledger.summary(since_ts=since, session_id=(q.get("session") or [""])[0]))
            return
        if path in ("/api/screen/active", "/api/screen/session"):
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "screen sharing needs a full-access device")
                return
            from screen import share as screen_share
            if path == "/api/screen/active":
                self.send_json({"shares": screen_share.active()})
                return
            res = screen_share.take(query.get("session_id", [""])[0], "sharer")
            st = res.pop("status", 400) if "error" in res else 200
            self.send_json(res, status=st)
            return

        if path == "/api/peers/train":
            from network import peers as _peers
            self.send_json(_peers.my_train())
            return




        if path == "/api/peer/permissions":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if me and str(me.get("relation") or "partner") != "own":
                self.send_json({"error": "permission fan-out requires an own station link"}, status=403)
                return
            try:
                # Metadata only: command payloads (detail/raw_input) are never exposed here.
                pending = [{"id": p.get("id"), "worker_id": p.get("worker_id"),
                            "role": p.get("role"), "tool": p.get("tool"),
                            "created_at": p.get("created_at"), "expires_at": p.get("expires_at")}
                           for p in _s._pending_permissions()]
            except Exception:
                pending = []
            self.send_json({"permissions": pending})
            return


        if path == "/api/peer/patch":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            wid = query.get("id", [""])[0]
            meta = _s._load_worker(wid) if re.fullmatch(r"worker_[0-9a-f]{6,}", wid or "") else None
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not meta or not me or (meta.get("origin") or {}).get("peer_id") != me.get("peer_id"):
                self.send_json({"error": "no such worker"}, status=404)
                return
            pp = meta.get("patch_path") or ""
            if not meta.get("remote_patch") or not pp or not os.path.isfile(pp) or os.path.getsize(pp) > 4_000_000:
                self.send_json({"error": "no patch"}, status=404)
                return
            with open(pp, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            ident = _peers.repo_identity(meta.get("repo") or "")
            self.send_json({"patch": text, "root": ident[0] if ident else "", "role": meta.get("role") or ""})
            return



        if path == "/api/peer/term/read":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            from terminals import remote as _term_remote
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not me:
                self._deny(403, "only linked stations use this route")
                return
            if str(me.get("relation") or "partner") != "own" or _peers.effective_grants(me).get("terminal") != "on":
                self._deny(403, "terminal grant requires an own station link")
                return
            jid = query.get("id", [""])[0]
            try:
                off = max(0, int(query.get("offset", ["0"])[0]))
            except ValueError:
                off = 0
            res = _term_remote.read(jid, off, peer_id=str(me.get("peer_id") or ""))
            if res.get("error"):
                self.send_json(res, status=404)
                return
            self.send_json(res)
            return

        if path == "/api/thread_artifacts":
            if not self._gate(api=True):
                return
            import artifacts as _artifacts
            cid = query.get("id", [""])[0]
            self.send_json(_artifacts.thread_artifacts(cid))
            return

        if path == "/api/artifacts":
            if not self._gate(api=True):
                return
            import artifacts as _artifacts

            try:
                limit = max(1, int(query.get("limit", ["30"])[0]))
            except (TypeError, ValueError):
                limit = 30
            self.send_json(_artifacts.all_artifacts(limit))
            return

        if path == "/api/artifacts/comments":
            from hud_server.routes.artifacts_routes import handle_get_artifact_comments
            handle_get_artifact_comments(self, query)
            return

        if path == "/api/manifest/reactions":
            if not self._gate(api=True):
                return
            from manifest import reactions as _reactions
            thread = (query.get("thread") or [""])[0].strip()
            if not thread or len(thread) > 200 or any(p in thread for p in ("..", "/", "\\")):
                self.send_error(400)
                return
            self.send_json(_reactions.get(thread, base_dir=str(_s.SUBWAY_DIR)))
            return

        if path == "/api/manifest/blob":  # an attachment's stored bytes: image previews in the chat view
            if not self._gate(api=True):
                return
            from manifest import blobs as _mblobs
            b_thread = (query.get("thread") or [""])[0].strip()
            b_sha = (query.get("sha") or [""])[0].strip()
            b_mime = (query.get("mime") or [""])[0].strip().lower()
            b_base = getattr(_s, "SUBWAY_DIR", None)
            b_base = str(b_base) if b_base else None
            if (not b_thread or len(b_thread) > 200 or any(p in b_thread for p in ("..", "/", "\\"))
                    or not _mblobs.is_valid_sha256(b_sha)
                    or not os.path.isdir(os.path.join(str(_s.SUBWAY_DIR), "threads", b_thread))
                    or not _mblobs.blob_exists(b_thread, b_sha, base_dir=b_base)):
                self.send_error(404)
                return
            b_data = _mblobs.get_blob(b_thread, b_sha, base_dir=b_base, as_bytes=True)
            b_type = b_mime if b_mime in _BLOB_IMAGE_MIMES else "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", b_type)
            self.send_header("Content-Length", str(len(b_data)))
            self.send_header("Cache-Control", "private, max-age=86400, immutable")
            self.send_header("X-Content-Type-Options", "nosniff")
            if b_type == "image/svg+xml":
                # SVG can carry scripts: render it but forbid every active/loaded part.
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'none'; object-src 'none'; sandbox")
            self._security_headers()
            self.end_headers()
            self.wfile.write(b_data)
            return

        if path == "/api/artifact_file":
            from hud_server.routes.artifacts_routes import handle_get_artifact_file
            handle_get_artifact_file(self, query)
            return

        if path == "/api/peer/media":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            wid = query.get("id", [""])[0]
            meta = _s._load_worker(wid) if re.fullmatch(r"worker_[0-9a-f]{6,}", wid or "") else None
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not meta or not me or (meta.get("origin") or {}).get("peer_id") != me.get("peer_id"):
                self.send_json({"error": "no such worker"}, status=404)
                return
            self.send_json({"media": _peers.local_media(wid)})
            return

        if path == "/api/peer/claims":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            root = query.get("root", [""])[0]
            rel = query.get("rel", [""])[0]
            if not re.fullmatch(r"[0-9a-f]{7,64}", root or "") or not rel or os.path.isabs(rel) or ".." in rel.split("/"):
                self.send_json({"error": "root and rel are required"}, status=400)
                return
            locks = (_s.load_locks() or {}).get("locks") or {}
            if query.get("train", ["1"])[0] == "0":
                # A coach asking its engine for its own view must not trigger a fan-out back to coaches.
                self.send_json({"claims": _peers.local_claims_for(root, rel, locks)})
                return
            self.send_json({"claims": _peers.claims_with_train(root, rel, locks)})
            return

        if path == "/api/peer/coordination":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            track = query.get("track", ["main"])[0] or "main"
            station = "peer"
            try:
                me = _peers.by_device(getattr(self, "_device_id", "") or "")
                if me:
                    station = _peers.slug(me)
            except Exception:
                pass
            self.send_json(_peers.local_coordination_state(station=station, track=track))
            return

        if path == "/api/coordination":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            track = query.get("track", ["main"])[0] or "main"
            peer_slug = query.get("peer", [""])[0] or query.get("station", [""])[0] or ""
            self.send_json(_peers.coordination_view(track=track, peer_slug=peer_slug))
            return
        if path == "/api/coordination/all":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            track = query.get("track", ["main"])[0] or "main"
            self.send_json(_peers.coordination_view_all(track=track))
            return

        if path == "/api/peer/screen/session":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            from screen import share as screen_share
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not me or _peers.effective_grants(me).get("screen") != "live":
                self._deny(403, "this station has not allowed live screen viewing")
                return
            res = screen_share.take(query.get("session_id", [""])[0], "viewer", viewer_peer=str(me.get("peer_id") or ""))
            st = res.pop("status", 400) if "error" in res else 200
            self.send_json(res, status=st)
            return

        if path == "/api/peer/screen/stream":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            from screen import share as screen_share
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not me or _peers.effective_grants(me).get("screen") != "live":
                self._deny(403, "this station has not allowed live screen viewing")
                return
            try:
                since = int(query.get("since", ["0"])[0] or 0)
                wait_ms = float(query.get("wait_ms", ["900"])[0] or 900)
            except (TypeError, ValueError):
                since, wait_ms = 0, 900.0
            res = screen_share.stream_frame(query.get("session_id", [""])[0],
                                            viewer_peer=str(me.get("peer_id") or ""),
                                            since=since, wait_ms=wait_ms)
            st = res.pop("status", 400) if "error" in res else 200
            self.send_json(res, status=st)
            return

        if path == "/api/peer/screen":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not me:
                self._deny(403, "only linked stations use this route")
                return
            if _peers.effective_grants(me).get("screen") not in ("snapshot", "live"):
                self._deny(403, "this station has not shared its screen")
                return
            from screen import share as screen_share
            res = screen_share.snapshot(query.get("max_w", ["1600"])[0])
            try:
                import security.audit as audit
                audit.record({"kind": "peer", "id": str(me.get("peer_id") or ""), "name": str(me.get("name") or "")},
                             "screen.snapshot", ok="error" not in res)
            except Exception:
                pass
            if "error" in res:
                self.send_json({"error": res["error"]}, status=res.get("status", 503))
                return
            self.send_json(res)
            return

        if path == "/api/peer/tasks":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not me:
                self._deny(403, "only linked stations use this route")
                return
            if _peers.effective_grants(me).get("threads") in ("", "off", None):
                self._deny(403, "this station has not granted threads")
                return
            from threads import tasks as _tt
            _thr = (query.get("thread") or [""])[0].strip()
            raw = _tt.list_(thread=_thr or None)
            compact = [
                {
                    "id": t.get("id"),
                    "title": t.get("title"),
                    "status": t.get("status"),
                    "thread": t.get("thread"),
                    "track": t.get("track"),
                    "updated": t.get("updated"),
                }
                for t in raw
            ]
            self.send_json({"tasks": compact})
            return


        if path == "/api/peer/allowance":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not me:
                self._deny(403, "only linked stations use this route")
                return
            self.send_json(_peers.allowance_status(me["peer_id"]))
            return

        if path == "/api/peers/allowance":
            if not self._gate(api=True):
                return
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as _peers
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            station = (q.get("station") or [""])[0]
            if station:
                self.send_json(_peers.remote_allowance(station))
                return
            pid = (q.get("peer_id") or [""])[0]
            if not pid:
                stale_raw = (q.get("stale_after_seconds") or [""])[0]
                kwargs = {}
                if stale_raw:
                    try:
                        kwargs["stale_after_seconds"] = max(0.0, float(stale_raw))
                    except (TypeError, ValueError):
                        pass
                self.send_json(_peers.combined_allowance(**kwargs))
                return
            if not _peers.get(pid):
                self._deny(404, "unknown peer")
                return
            self.send_json({"peer_id": pid, **_peers.allowance_status(pid)})
            return

        if path == "/api/peers/allowance/history":
            if not self._gate(api=True):
                return
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as _peers
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            pid = (q.get("peer_id") or [""])[0]
            if not _peers.get(pid):
                self._deny(404, "unknown peer")
                return
            self.send_json({"peer_id": pid,
                            "history": _peers.allowance_history_snapshot(pid, (q.get("days") or ["14"])[0])})
            return

        if path == "/api/peer/apps":
            if not self._gate(api=True):
                return
            from hud_server import app_connectors
            self.send_json({"ok": True, "apps": app_connectors.list_apps()})
            return

        if path == "/api/peer/models":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            self.send_json({"models": _peers.share_models(_s.model_catalog())})
            return

        if path == "/api/peer/thread/pen":
            if not self._gate(api=True):
                return
            tid = (query.get("thread_id") or [""])[0].strip()
            if not tid:
                self.send_json({"error": "thread_id is required"}, status=400)
                return
            from threads import pen as thread_pen
            pen = thread_pen.get_pen(tid)
            self.send_json(pen or {"thread_id": tid, "holder": None})
            return

        if path == "/api/peer/station":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", ""))
            # Existing grant: station card is a presence/metadata view, allowed to peers with events visibility.
            if not me or _peers.effective_grants(me).get("events", "off") == "off":
                self._deny(403, "events grant required")
                return
            from core import station
            card = station.get_station_card()
            if me.get("relation") == "own" or not station.telemetry_valid(card.get("telemetry")):
                # An own station places work here, so it gets resources read now, not a stored card.
                card["telemetry"] = _peers._telemetry_snapshot()
            self.send_json({"station": card, "now": time.time()})
            return

        if path == "/api/peer/mcp":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", ""))
            if not me or str(me.get("relation") or "partner") != "own":
                self._deny(403, "own station relation required")
                return
            if _peers.effective_grants(me).get("mcp", "off") != "on":
                self._deny(403, "mcp grant required")
                return
            self.send_json({"mcps": _peers.local_mcp_signins()})
            return

        if path == "/api/peers/models":
            if not self._gate(api=True):
                return
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as _peers
            st = query.get("station", [""])[0]
            pl = [p for p in _peers.list_peers() if not st or _peers.slug(p) == st]  # peer_id lets the HUD match rows
            out = [dict(_peers.remote_models(_peers.slug(p)), peer_id=p.get("peer_id")) for p in pl]
            self.send_json({"stations": out if (out or not st) else [_peers.remote_models(st)]})
            return

        if path == "/api/peers/mcp":
            if not self._gate(api=True):
                return
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as _peers
            self.send_json({"peers": _peers.remote_mcps()})
            return


        if path == "/api/metrics":
            if not self._gate(api=True):
                return
            rng = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("range", ["30d"])[0] or "30d"
            from hud_server import metrics as _metrics
            self.send_json(_metrics.summary(rng))
            return

        if path == "/api/token_savings":
            if not self._gate(api=True):
                return
            import models.token_savings as _ts
            try:
                days = int((urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("days") or ["1"])[0])
            except ValueError:
                days = 1
            self.send_json({"today": _ts.summary(1), "range": _ts.summary(max(1, min(90, days)))})
            return

        if path == "/api/station":
            self.send_json(_station_cached())
            return

        if path == "/api/accounts":
            if not self._gate(api=True):
                return
            self.send_json(_accounts_payload())
            return

        if path == "/api/station/telemetry":
            from core import station
            self.send_json({"telemetry": station.get_telemetry()})
            return

        if path == "/api/token_history":
            """Hourly tokens per provider over a wider window, for the spend chart's paging."""
            try:
                hours = int(query.get("hours", ["24"])[0])
            except (TypeError, ValueError):
                hours = 24
            self.send_json(_s.token_history(hours))
            return

        if path == "/api/stats":
            try:
                from hud_server import stats as _stats
                range_key = query.get("range", ["24h"])[0]
                metric = query.get("metric", ["tokens"])[0]
                group = query.get("group", ["provider"])[0]
                end_raw = query.get("end", [""])[0]
                try:
                    end = float(end_raw) if end_raw else None
                except (TypeError, ValueError):
                    end = None
                self.send_json(_stats.compute(range_key, metric, group, end=end))
            except Exception as exc:
                self.send_json({"error": str(exc), "range": query.get("range", ["24h"])[0]}, 500)
            return

        if path == "/api/diagnostics":
            try:
                from hud_server import diagnostics as _diag
                self.send_json(_diag.compute())
            except Exception as exc:
                self.send_json({"error": str(exc)}, 500)
            return

        if path == "/api/thermals":
            try:
                from hud_server import thermals as _th
                self.send_json(_th.read_sensors())
            except Exception as exc:
                self.send_json({"error": str(exc)}, 500)
            return

        if path == "/api/diagnostics/stream":
            self._stream_diagnostics()
            return

        if path in ("/api/track", "/api/ledger"):
            tname = query.get("name", ["main"])[0]
            self.send_json({"track": _s._clean_track(tname), "entries": _s.read_track_entries(tname, 50)})
            return

        if path == "/api/history":
            view = (query.get("view", [""])[0] or "").strip().lower()
            max_limit = 5000 if view == "next" else 200
            try:
                offset = max(0, int(query.get("offset", [0])[0]))
            except (ValueError, TypeError):
                offset = 0
            try:
                limit = min(max_limit, max(1, int(query.get("limit", [100])[0])))
            except (ValueError, TypeError):
                limit = 100
            # archived=include adds archived workers (each keeps its `archived` flag, so the HUD can
            # offer Unarchive); archived=only lists just those. Absent: live records only, as before.
            archived = (query.get("archived", [""])[0] or "").strip().lower()
            if archived and archived not in ("include", "only"):
                self._deny(400, "archived must be include or only")
                return
            records = _s._all_workers(include_archive=bool(archived))
            if archived == "only":
                records = [w for w in records if w.get("archived")]
            history = []
            for w in records:
                if w.get("status") not in _s.ACTIVE_WORKER_STATES:
                    w = dict(w)
                    w.pop("cmd", None)
                    history.append(w)
            history.sort(key=lambda x: str(x.get("completed_at") or x.get("created_at") or ""), reverse=True)
            page = history[offset:offset + limit]
            # Reconcile branch state against git (read-only; page items are dict copies).
            for w in page:
                if w.get("branch_name") and not w.get("merged") and not w.get("branch_discarded"):
                    repo = str(w.get("directory") or w.get("cwd") or "") or _default_git_repo()
                    existing, merged = _branch_refs(repo)
                    if existing is None:
                        continue
                    if w["branch_name"] not in existing:
                        w["branch_gone"] = True
                    elif w["branch_name"] in merged:
                        w["merged"] = True
            if view == "next":
                from hud_server import next_view
                page = [next_view._wk(w) for w in page]
            self.send_json({"entries": page, "total": len(history)})
            return

        from hud_server.routes.git_routes import handle_get_git_routes
        if handle_get_git_routes(self, path, query):
            return
        if path == "/api/terminals":
            with _s._state_lock("terminals"):
                _s._tidy_terminals()
                rows = terminals.list_terminals(_s._terminals_dir())
            self.send_json({"terminals": rows, "sharing": _s.terminal_sharing_enabled()})
            return

        if path == "/api/terminal":
            tid = query.get("id", [""])[0]
            if not tid:
                self._deny(400, "missing id")
                return
            with _s._state_lock("terminals"):
                rec = terminals.get_terminal(_s._terminals_dir(), tid)
            if not rec:
                self._deny(404, "terminal not found")
                return
            self.send_json({"terminal": rec})
            return

        if path == "/api/pending_runs":
            tid = query.get("terminal_id", [""])[0]
            with _s._state_lock("terminals"):
                runs = terminals.list_pending_runs(_s._terminals_dir(), terminal_id=tid)
            self.send_json({"runs": runs})
            return

        if path == "/api/peer/approve/list":
            if not self._gate(api=True):
                return
            from network import device_approval as device_approval
            self.send_json({"requests": device_approval.list_requests()})
            return

        from hud_server.routes.worker_routes import handle_get_worker_routes
        if handle_get_worker_routes(self, path, query):
            return
        from hud_server.routes.mail_schedule_routes import handle_get_mail_schedule_routes
        if handle_get_mail_schedule_routes(self, path, query):
            return
        from hud_server.routes.landing_routes import handle_get_landing_routes
        if handle_get_landing_routes(self, path, query):
            return
        self._deny(404, "Not found")

    def _read_payload(self) -> Optional[Dict[str, Any]]:
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            self._deny(415, "Content-Type must be application/json")
            return None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        pth = urllib.parse.urlparse(self.path).path
        if pth == "/api/composer/upload":
            limit = attachments.UPLOAD_MAX_BODY
        elif pth == "/api/wallpaper":
            limit = max(attachments.UPLOAD_MAX_BODY, 12 * 1024 * 1024)
        elif pth == "/api/peer/file":
            limit = max(getattr(_s, "MAX_BODY_BYTES", 0) or 0, 512 * 1024)
        else:
            limit = _s.MAX_BODY_BYTES
        if length < 0 or length > limit:
            self._deny(413, "Request too large")
            return None
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self._deny(400, "Invalid JSON")
            return None
        if not isinstance(payload, dict):
            self._deny(400, "Expected a JSON object")
            return None
        self._audit_payload = payload
        return payload

    def do_DELETE(self):
        with self._request_body():
            self._do_DELETE_routes()

    def _do_DELETE_routes(self):
        pr = urllib.parse.urlparse(self.path)
        path = pr.path
        if path == "/api/artifacts/comments":
            from hud_server.routes.artifacts_routes import handle_delete_artifact_comment
            handle_delete_artifact_comment(self, urllib.parse.parse_qs(pr.query))
            return
        if path.startswith("/api/mcp/proxy/") and self._gate(api=False):
            from mcp import proxy as mcp_proxy
            mcp_proxy.handle(self, "DELETE")
            return
        self.send_error(404)

    def _fork_chat_at(self, cid, turn, rows, payload):
        from chat import swap as conversation_swap
        text = str(payload.get("text") or "").strip() or "Continue from here."
        import forks_store
        provider = forks_store.canon(str(payload.get("provider") or ""))
        try:
            c = _s.resolve(cid, strict=True)
        except Exception:
            c = {}
        resolved_source = forks_store.canon(str((c or {}).get("source") or provider or ""))
        project_dir = str((c or {}).get("project_dir") or (c or {}).get("_project_path") or (c or {}).get("cwd") or (c or {}).get("project") or "")
        target = provider or resolved_source
        if str(cid).startswith("thread_") and (c or {}).get("id"):
            cid = str(c["id"])  # a spawned thread forks its own provider session, not the registry id
        row = next((r for r in rows if r.get("tid") == turn), None)
        cut_ts = float((row or {}).get("ts") or 0)
        if not cut_ts:
            self._deny(409, "that turn has no timestamp")
            return None
        res = conversation_swap.fork_chat(c, cid, resolved_source, target, text, cut_ts, tid=turn,
                                          model=str(payload.get("model") or ""), effort=str(payload.get("effort") or ""),
                                          project_dir=project_dir)
        if res.get("ok"):
            _s.mark_hud_cache_stale()
            _invalidate_threads_cache(self)
            return res
        self._deny(502, res.get("error") or "fork failed")
        return None

    @contextlib.contextmanager
    def _request_body(self):
        """Hand routes a reader capped at this request's Content-Length, and drain what they leave.
        A route that answers without reading its body (a denial, a 404, a route that needs no
        payload) would otherwise leave those bytes on a keep-alive connection, where they get glued
        to the next request line: the browser then sees 501 "Unsupported method ('{}GET')"."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            yield
            return
        raw = self.rfile
        body = _BodyReader(raw, length)
        self.rfile = body
        try:
            yield
        finally:
            self.rfile = raw
            if body.left > 0:
                if body.left <= max(int(getattr(_s, "MAX_BODY_BYTES", 0) or 0), 1 << 20):
                    try:
                        body.read(body.left)
                    except OSError:
                        self.close_connection = True
                if body.left > 0:
                    self.close_connection = True

    def do_POST(self):
        self._idem = None
        self._audited = False
        self._audit_payload = None
        try:
            with self._request_body():
                self._do_POST_routes()
        finally:
            idem = getattr(self, "_idem", None)
            if idem:
                # No answer was recorded (the route raised): free the key so the client may retry.
                self._idem = None
                from hud_server import idempotency
                idempotency.abandon(*idem)

    def _idem_guard(self, path: str) -> bool:
        """True when this request was answered here: a duplicate still running, or one already done."""
        from hud_server import idempotency
        key = (self.headers.get("X-Idempotency-Key") or "").strip()
        if not key or path not in idempotency.PATHS or len(key) > idempotency.MAX_KEY_LEN:
            return False
        owner = getattr(self, "_device_id", "") or "master"
        state, stored = idempotency.begin(owner, key)
        if state == "inflight":
            self.send_json({"error": "Request already in progress", "retry_after": 1}, status=409)
            return True
        if state == "done":
            self._send_raw_json(stored[0], stored[1], {"Idempotent-Replayed": "true"})
            return True
        self._idem = (owner, key)
        return False

    def _do_POST_routes(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/providers/install":
            if not self._gate(api=True):
                return
            payload = self._read_payload()
            if payload is None:
                return
            from providers import setup as provider_setup
            status, body = provider_setup.install_payload((payload or {}).get("key"))
            if isinstance(body, dict) and body.get("ok") is True:
                from hud_server import lifecycle as _lc
                _lc.start_auto_connect()  # the new agent gets the Subway MCP server too
            self.send_json(body, status=status)
            return
        if path == "/api/providers/login":
            if not self._gate(api=True):
                return
            payload = self._read_payload()
            if payload is None:
                return
            from providers import login as provider_login
            action = str((payload or {}).get("action") or "")
            if action == "code":
                status, body = provider_login.submit_code(
                    (payload or {}).get("key"), (payload or {}).get("code"))
            elif action == "cancel":
                status, body = provider_login.cancel_login((payload or {}).get("key"))
            else:
                status, body = provider_login.login_payload((payload or {}).get("key"))
            self.send_json(body, status=status)
            return
        if path == "/api/providers/approval":
            if self._gate(api=True) and (payload := self._read_payload()) is not None:
                status, body = __import__("providers.approval", fromlist=["x"]).set_payload(payload)
                self.send_json(body, status=status)
            return
        if path == "/api/providers/update":
            if self._gate(api=True) and (payload := self._read_payload()) is not None:
                from providers import setup as provider_setup
                status, body = provider_setup.update_payload(payload.get("key"))
                self.send_json(body, status=status)
            return
        if path == "/api/providers/uninstall":
            if not self._gate(api=True):
                return
            payload = self._read_payload()
            if payload is None:
                return
            from providers import setup as provider_setup
            status, body = provider_setup.uninstall_payload((payload or {}).get("key"))
            self.send_json(body, status=status)
            return
        if path == "/api/providers/delete_data":
            if not self._gate(api=True):
                return
            payload = self._read_payload()
            if payload is None:
                return
            from providers import local_data
            status, body = local_data.delete((payload or {}).get("id"), (payload or {}).get("confirm"))
            self.send_json(body, status=status)
            return
        if path == "/api/artifacts/comments/resolve":
            from hud_server.routes.artifacts_routes import handle_post_artifact_comment_resolve
            payload = self._read_payload()
            if payload is None:
                return
            handle_post_artifact_comment_resolve(self, payload)
            return
        if path == "/api/artifacts/comments":
            from hud_server.routes.artifacts_routes import handle_post_artifact_comment
            payload = self._read_payload()
            if payload is None:
                return
            handle_post_artifact_comment(self, payload)
            return
        if path == "/api/manifest/reaction":
            if not self._gate(api=True):
                return
            payload = self._read_payload()
            if payload is None:
                return
            from manifest import reactions as _reactions
            try:
                entry = _reactions.toggle(
                    str(payload.get("thread") or ""),
                    str(payload.get("event_id") or ""),
                    str(payload.get("emoji") or ""),
                    bool(payload.get("on")),
                    base_dir=str(_s.SUBWAY_DIR),
                )
                self.send_json({"ok": True, "entry": entry})
            except ValueError as e:
                self.send_json({"error": str(e)}, status=400)
            return
        if path == "/api/pair/request":
            if not self._gate(api=False):
                return
            payload = self._read_payload()
            if payload is None:
                return
            if payload.get("kind") == "station":
                qr = payload.get("qr_code")
                st = payload.get("station") if isinstance(payload.get("station"), dict) else {}
                their_token = str(payload.get("peer_token") or "")
                if not qr or not pairing.consume_qr_code(str(qr)):
                    pairing.alert_failed_pair("station", f"ip={self.client_address[0] if self.client_address else ''}")
                    self.send_json({"error": "pairing code invalid or used"}, status=403)
                    return
                if not their_token or not st.get("sid") or not st.get("pk"):
                    self.send_json({"error": "station identity and peer_token are required"}, status=400)
                    return
                res = pairing.create_request(device=str(st.get("name") or "Station"), platform="station",
                                             ip=str(self.client_address[0]) if self.client_address else "",
                                             note="station link", notify=False)
                if "error" in res:
                    self.send_json(res, status=429)
                    return
                ap = pairing.approve(res["request_id"], scope=pairing.SCOPE_PEER)
                from network import peers as peers
                rel = str(payload.get("relation") or "").strip().lower()
                peers.add(str(st.get("name") or "Station"), st, their_token, ap.get("device_id", ""), "personal",
                          rel if rel in ("own", "partner") else "partner")
                self.send_json(res)
                return
            qr = payload.get("qr_code")
            if qr and not pairing.consume_qr_code(str(qr)):
                pairing.alert_failed_pair("device", f"ip={self.client_address[0] if self.client_address else ''}")
                self.send_json({"error": "pairing code invalid or used"}, status=403)
                return
            res = pairing.create_request(
                device=str(payload.get("device") or "Unknown device"),
                platform=str(payload.get("platform") or "") or pairing.platform_from_ua(self.headers.get("User-Agent", "")),
                ip=str(self.client_address[0]) if self.client_address else "",
                note=str(payload.get("note") or ""),
                notify=not qr,
            )
            if qr and "error" not in res:
                pairing.approve(res["request_id"], scope="device")
            self.send_json(res, status=429 if "error" in res else 200)
            return
        if path == "/api/pair/qr":
            if not self._gate(api=True):
                return
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from core import subway_home
            p = os.path.join(subway_home.subway_dir(), "tunnel", "station.json")
            try:
                with open(p, "r", encoding="utf-8") as fh:
                    info = json.load(fh)
            except (OSError, ValueError):
                info = None
            if not isinstance(info, dict) or not info.get("url"):
                self.send_json({"error": "tunnel not set up"}, 404)
                return
            minted = pairing.mint_qr_code()
            link = "subway://pair?" + urllib.parse.urlencode({
                "sid": info.get("sid") or "", "pk": info.get("x25519_pub") or "",
                "relay": info.get("url"), "code": minted["code"]})
            short_code = ""
            try:
                from network import lan_discovery
                short_code = lan_discovery.register_short_code(str(info.get("url") or ""), link, ttl_s=300)
            except Exception:
                short_code = ""
            self.send_json({"link": link, "short_code": short_code, "expires_at": minted["expires_at"]})
            return
        if path.startswith("/api/mcp/proxy/"):
            # Workers authenticate with a capability token, not the HUD token (50c-5).
            if self._gate(api=False):
                from mcp import proxy as mcp_proxy
                mcp_proxy.handle(self, "POST")
            return
        if not self._gate(api=True):
            return
        if self._idem_guard(path):
            return

        if path == "/api/compaction_split":
            payload = self._read_payload()
            if payload is None:
                return
            chat_id = str(payload.get("chat_id") or payload.get("chat") or "").strip()
            action = str(payload.get("action") or "").strip().lower()
            ids = payload.get("ids")
            if not chat_id:
                self.send_json({"error": "chat_id is required"}, status=400)
                return
            if action not in ("spin", "park", "continue"):
                self.send_json({"error": "action must be 'spin', 'park' or 'continue'"}, status=400)
                return
            if not isinstance(ids, list) or not ids or any(not isinstance(i, str) or not i.strip() for i in ids):
                self.send_json({"error": "ids must be a non-empty list of strings"}, status=400)
                return
            import json as _json
            from cli_tools.chats import t_split_compaction
            out = t_split_compaction(chat_id, action, ids=ids)
            if out.startswith("Error:"):
                self.send_json({"error": out}, status=400)
                return
            self.send_json(_json.loads(out) if out.startswith("{") else {"result": out})
            return

        if path == "/api/handoff/prewarm":
            payload = self._read_payload()
            if payload is None:
                return
            chat_id = str(payload.get("chat_id") or payload.get("chat") or "").strip()
            to_provider = str(payload.get("to_provider") or payload.get("provider") or "").strip()
            if not chat_id or not to_provider:
                self.send_json({"error": "chat_id and to_provider are required"}, status=400)
                return
            from chat import swap as _swap
            try:
                _swap.prewarm_swap(chat_id, to_provider,
                                   model=str(payload.get("model") or ""),
                                   effort=str(payload.get("effort") or ""))
            except Exception:
                pass
            self.send_json({"ok": True, "warming": True})
            return

        if path == "/api/peer/approve/request":
            # Reachable even before approval: this is the handshake itself.
            from network import device_approval as device_approval
            from network import peers as peers
            dev = str(getattr(self, "_device_id", "") or "")
            peer = peers.by_device(dev) if dev else None
            pid = str((peer or {}).get("peer_id") or "") or dev
            if not pid:
                self._deny(400, "unknown peer")
                return
            self.send_json({"code": device_approval.request(pid), "peer": pid})
            return

        if path in ("/api/peer/approve/approve", "/api/peer/approve/deny"):
            from network import device_approval as device_approval
            payload = self._read_payload()
            if payload is None:
                return
            code = str(payload.get("code") or "").strip().upper()
            try:
                res = (device_approval.approve(code) if path.endswith("/approve")
                       else device_approval.deny(code))
            except (KeyError, ValueError) as exc:
                self.send_json({"error": str(exc) or "invalid or expired code"}, status=403)
                return
            self.send_json(res)
            return

        if path == "/api/mcp/connect":
            payload = self._read_payload()
            if payload is None:
                return
            from mcp import connect_api as mcp_connect_api
            status, body = mcp_connect_api.handle_post(payload)
            self.send_json(body, status=status)
            return
        if path.startswith("/api/mcp/hub/"):
            payload = self._read_payload()
            if payload is None:
                return
            import hub_tools
            if path == "/api/settings":
                status, body = None, None
            else:
                status, body = hub_tools.handle_post(path, payload)
            if status is not None:
                self.send_json(body, status=status)
                return

        if path in ("/api/budget", "/api/chat_budget", "/api/settings", "/api/thread_settings"):
            ref = self.headers.get("Origin") or self.headers.get("Referer") or ""
            host = self.headers.get("Host") or ""
            parsed = urllib.parse.urlparse(ref).netloc
            if not parsed and "://" not in ref:
                parsed = urllib.parse.urlparse("//" + ref).netloc
            if not ref or not parsed or (host and parsed != host):
                self._deny(403, "Origin not allowed")
                return
        payload = self._read_payload()
        if payload is None:
            return

        from hud_server.routes.chat_routes import handle_post_chat_routes
        if handle_post_chat_routes(self, path, payload):
            return
        from hud_server.routes.git_routes import handle_post_git_routes
        if handle_post_git_routes(self, path, payload):
            return
        from hud_server.routes.worker_routes import handle_post_worker_routes
        if handle_post_worker_routes(self, path, payload):
            return
        from hud_server.routes.mail_schedule_routes import handle_post_mail_schedule_routes
        if handle_post_mail_schedule_routes(self, path, payload):
            return
        from hud_server.routes.landing_routes import handle_post_landing_routes
        if handle_post_landing_routes(self, path, payload):
            return
        # /api/chatapps/mcp is unregistered until chatapps.backend_read/backend_write land
        # (plan/in-app-chat-platforms.md, "Handoff"). Re-add the dispatch here then.

        if path == "/api/collab/people" or path.startswith("/api/collab/people/"):
            from hud_server import collab_people
            actor = str(getattr(self, "_device_id", "") or "master")
            master = not bool(getattr(self, "_device_id", ""))
            device_name = "Station administrator" if master else "Paired device"
            if not master:
                try:
                    device_name = next((str(d.get("name") or device_name) for d in pairing.list_devices()
                                        if d.get("device_id") == actor), device_name)
                except Exception:
                    pass
            try:
                status, body = collab_people.handle_post(
                    self.path, payload, actor, master=master, actor_name=device_name,
                )
                if status is not None:
                    self.send_json(body, status=status)
            except Exception as exc:
                self._deny(500, str(exc))
            return

        if path.startswith("/api/collab/"):
            from hud_server import collab_api
            res = collab_api.handle_post(path, payload)
            if res is not None:
                self.send_json(res[1], status=res[0])
                return

        if path == "/api/coordination/handoff":
            from network import peers as _peers
            files = payload.get("files") or []
            if isinstance(files, str):
                files = [f for f in files.split(",") if f.strip()]
            res = _peers.record_handoff(to_station=str(payload.get("to") or payload.get("peer") or ""),
                                        subject=str(payload.get("subject") or "handoff"),
                                        text=str(payload.get("text") or ""), files=list(files),
                                        track=str(payload.get("track") or "main"))
            self.send_json(res, status=200 if res.get("ok") else 400)
            return

        if path == "/api/pair/approve":
            rid = str(payload.get("request_id") or "")
            res = pairing.approve(rid, scope=str(payload.get("scope") or "device"))
            self.send_json(res, status=400 if "error" in res else 200)
            return

        if path == "/api/pair/deny":
            rid = str(payload.get("request_id") or "")
            res = pairing.deny(rid, str(payload.get("reason") or ""))
            self.send_json(res, status=400 if "error" in res else 200)
            return

        if path == "/api/pair/revoke":
            revoke_id = str(payload.get("device_id") or "")
            res = pairing.revoke(revoke_id)
            if "error" not in res and revoke_id:
                try:
                    import push
                    push.unregister(revoke_id)
                except Exception:
                    pass
            self.send_json(res, status=400 if "error" in res else 200)
            return

        if path == "/api/push/register":
            device_id = getattr(self, "_device_id", "")
            if not device_id:
                self.send_json({"error": "only paired devices can register for pushes"}, status=400)
                return
            import push
            if push.register(device_id, str(payload.get("token") or ""), str(payload.get("platform") or "")):
                self.send_json({"ok": True})
            else:
                self.send_json({"error": "invalid push token"}, status=400)
            return

        if path == "/api/push/unregister":
            device_id = getattr(self, "_device_id", "")
            if device_id:
                import push
                push.unregister(device_id)
            self.send_json({"ok": True})
            return

        if path == "/api/pair/rename":
            res = pairing.rename(str(payload.get("device_id") or ""), str(payload.get("name") or ""))
            self.send_json(res, status=400 if "error" in res else 200)
            return

        if path == "/api/devices/grant":
            caller_id = getattr(self, "_device_id", "")
            grant = str(payload.get("grant", ""))
            target_id = str(payload.get("device_id", ""))
            on = bool(payload.get("on"))
            allowed_grants = ("terminal.run", "settings.write", "chat.send", "files.write")
            if grant not in allowed_grants:
                self._deny(400, "unknown grant")
                return
            if caller_id:
                caller = next((d for d in pairing.list_devices() if isinstance(d, dict) and d.get("device_id") == caller_id), None)
                caller_grants = (caller or {}).get("grants") or []
                has_grant = grant in caller_grants and grant in ("settings.write", "chat.send", "files.write")
                if not has_grant:
                    self._deny(403, "grants are set on the Mac")
                    return
            if target_id == "self":
                target_id = caller_id
            if target_id == "*" and grant in ("settings.write", "chat.send", "files.write"):
                cfg_key = {
                    "settings.write": "remote_settings_all",
                    "chat.send": "remote_chat_all",
                    "files.write": "remote_files_all",
                }[grant]
                cfg = _s._load_json("config.json") or {}
                if not isinstance(cfg, dict):
                    cfg = {}
                cfg[cfg_key] = on
                _s._save_json("config.json", cfg)
                self.send_json({"ok": True, "all": on})
                return
            data = pairing._load("devices.json")
            devices = data.get("devices")
            devices = devices if isinstance(devices, list) else []
            target = next((d for d in devices if isinstance(d, dict) and d.get("device_id") == target_id), None)
            if target is None:
                self.send_json({"ok": False, "error": "unknown device"}, status=400)
                return
            grants = [g for g in (target.get("grants") or []) if g != grant]
            if on:
                grants.append(grant)
            target["grants"] = grants
            pairing._save("devices.json", {"devices": devices})
            self.send_json({"ok": True, "device_id": target_id, "grants": grants})
            return

        if path == "/api/peer/collab/couple":
            from network import peers as _peers
            from hud_server import collab_api
            p = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not p:
                self._deny(403, "linked station required")
                return
            result = collab_api.couple_from_peer(p["peer_id"], payload or {})
            self.send_json(result[1], status=result[0])
            return

        if path == "/api/peer/collab/plan":
            from hud_server import collab_api
            from network import peers as _peers
            p = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not p:
                self._deny(403, "linked station required")
                return
            result = collab_api.accept_plan(p["peer_id"], payload or {})
            self.send_json(result[1], status=result[0])
            return

        if path in ("/api/peer/screen/request", "/api/peer/screen/signal"):
            from network import peers as _peers
            from screen import share as screen_share
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not me or _peers.effective_grants(me).get("screen") != "live":
                self._deny(403, "this station has not allowed live screen viewing")
                return
            vid = str(me.get("peer_id") or "")
            if path == "/api/peer/screen/request":
                res = screen_share.request(vid, str(me.get("name") or ""))
                if not res.get("error") and res.get("auto") and res.get("state") == "pending":
                    res = screen_share.answer(str(res.get("id") or ""), "accept")
            else:
                res = screen_share.signal(payload.get("session_id"), "viewer", str(payload.get("kind") or ""),
                                          payload.get("payload"), viewer_peer=vid)
            st = res.pop("status", 400) if "error" in res else 200
            self.send_json(res, status=st)
            return

        if path in ("/api/peer/screen/input", "/api/peer/screen/control/stop"):
            from network import peers as _peers
            from screen import share as screen_share
            from screen import input as screen_input
            import security.audit as audit
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if (not me or str(me.get("relation") or "partner") != "own"
                    or _peers.effective_grants(me).get("control") != "on"):
                self._deny(403, "remote control needs an own station link with control on")
                return
            vid = str(me.get("peer_id") or "")
            sid = str(payload.get("session_id") or "")
            actor = {"kind": "peer", "id": vid, "name": str(me.get("name") or "")}
            if path == "/api/peer/screen/control/stop":
                was = screen_input.is_active(sid)
                res = screen_input.stop_control(sid)
                if was:
                    audit.record(actor, "screen.control.stop", {"session_id": sid})
                self.send_json(res)
                return
            ok, why, owner = screen_share.input_allowed(sid)
            if not ok or owner != vid:
                self._deny(403, why or "not your session")
                return
            if not screen_input.is_active(sid):
                screen_input.start_control(sid, vid)
                audit.record(actor, "screen.control.start", {"session_id": sid})
            res = screen_input.inject(sid, payload)
            st = res.pop("status", 400) if "error" in res else 200
            self.send_json(res, status=st)
            return

        if path == "/api/peer/hub_call":
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not me or _peers.effective_grants(me).get("mcp") != "on":
                self._deny(403, "this station has not lent its MCP tools")
                return
            wid = str(payload.get("worker_id") or "").strip()
            if wid:
                wmeta = _s._load_worker(wid)
                if wmeta:
                    ok_c, why_c = _peers.check_link_ceiling(wmeta, "mcp", ("on",))
                    if not ok_c:
                        self._deny(403, why_c)
                        return
            import hub_tools
            server, tool = str(payload.get("server") or ""), str(payload.get("tool") or "")
            if not server or not tool:
                self.send_json({"error": "server and tool are required"}, status=400)
                return
            args = payload.get("arguments") if isinstance(payload.get("arguments"), dict) else {}
            res = hub_tools.t_hub_call(server, tool, args)
            self.send_json(res if isinstance(res, dict) else {"result": res})
            return

        if path == "/api/peer/collab/sync":
            from hud_server import collab_api
            from network import peers as _peers
            _sender = _peers.by_device(getattr(self, "_device_id", "") or "") or {}
            result = collab_api.apply_peer_sync(payload or {}, from_peer=str(_sender.get("peer_id") or ""))
            self.send_json(result[1], status=result[0])
            return
        if path == "/api/peer/collab/handover":
            from network import peers as _peers
            from hud_server import collab_api
            p = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not p:
                self._deny(403, "linked station required")
                return
            result = collab_api.handover(str(payload.get("to") or ""), from_peer=p["peer_id"])
            self.send_json(result[1], status=result[0])
            return

        if path == "/api/peer/thread/pen":
            action = str(payload.get("action") or "").strip().lower()
            if action not in ("claim", "release", "handover"):
                self.send_json({"error": "action must be 'claim', 'release', or 'handover'"}, status=400)
                return
            tid = str(payload.get("thread_id") or "").strip()
            if not tid:
                self.send_json({"error": "thread_id is required"}, status=400)
                return
            from threads import pen as thread_pen
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "") or {}
            caller_name = str(me.get("name") or getattr(self, "_device_id", "") or "")
            holder = str(payload.get("holder") or caller_name or "").strip()
            ttl = payload.get("ttl")

            if action == "claim":
                res = thread_pen.acquire(tid, holder=holder, ttl=ttl if ttl is not None else 120.0)
            elif action == "release":
                res = thread_pen.release(tid, holder=holder)
            elif action == "handover":
                to_holder = str(payload.get("to_holder") or "").strip()
                res = thread_pen.handover(tid, from_holder=holder, to_holder=to_holder, ttl=ttl if ttl is not None else 120.0)

            err_code = res.get("code") or (res.get("error") if isinstance(res.get("error"), str) else None)
            if not res.get("ok"):
                st = 409 if err_code == "held" else 403 if err_code == "not_holder" else 400
                self.send_json(res, status=st)
                return

            target = {"thread_id": tid, "holder": holder, "to_holder": payload.get("to_holder")}
            try:
                import security.audit as _audit
                _audit.record(
                    self._audit_actor(),
                    action=f"thread.pen.{action}",
                    target=target,
                    peer_station=me.get("name") or None,
                )
            except Exception:
                pass
            self.send_json(res)
            return

        if path == "/api/tunnel/start":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "starting the tunnel needs a full-access device")
                return
            from hud_server import tunnel_supervisor
            port = int(getattr(self.server, "server_port", 0) or os.environ.get("SUBWAY_HUD_PORT") or 7890)
            res = tunnel_supervisor.setup(port, _s._load_json("config.json") or {}, _s.log,
                                          url=str(payload.get("url") or ""))
            self.send_json(res, 200 if res.get("ok") else 409)
            return

        if path == "/api/peer/prepare":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as peers
            mine = peers.my_station()
            if not mine:
                self.send_json({"error": "tunnel not set up"}, 404)
                return
            m = pairing.mint_device(str(payload.get("name") or "Station"), "station", pairing.SCOPE_PEER)
            self.send_json({
                "device_id": m["device_id"],
                "token": m["token"],
                "station": mine,
            })
            return

        if path == "/api/peer/link":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as peers, lan_discovery
            relation = str(payload.get("relation") or "").strip().lower()
            if relation not in ("own", "partner"):
                preset = str(payload.get("preset") or "personal")
                relation = "own" if preset == "personal" else "partner"
            raw_link = str(payload.get("link") or "").strip()
            if raw_link and not raw_link.startswith("subway://pair?") and lan_discovery.is_short_code(raw_link):
                resolved_link, err = lan_discovery.resolve_short_code(raw_link, str(payload.get("relay") or ""))
                if err:
                    self.send_json({"error": err}, status=400)
                    return
                raw_link = resolved_link
            res = peers.link_add(raw_link, payload.get("preset") or "personal", relation)
            self.send_json(res, status=400 if "error" in res else 200)
            return

        if path == "/api/peer/complete":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as peers
            peer = payload.get("peer") if isinstance(payload.get("peer"), dict) else {}
            res = peers.add(str(peer.get("name") or "Station"), peer, str(payload.get("token") or ""),
                            str(payload.get("device_id") or ""), payload.get("grants") or "personal")
            self.send_json(res)
            return

        if path in ("/api/screen/control", "/api/screen/input"):
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "screen control needs a full-access device")
                return
            from screen import share as screen_share
            if path == "/api/screen/control":
                res = screen_share.allow_control(payload.get("session_id"), bool(payload.get("on")))
                self.send_json(res, status=res.pop("status", 400) if "error" in res else 200)
                return
            sid = payload.get("session_id")
            ok, why, vp = screen_share.input_allowed(sid)
            if not ok:
                self.send_json({"error": why}, status=403)
                return
            from network import peers as peers
            from mcp import desktop as desktop_mcp
            import security.audit as audit
            rec = next((p for p in peers.list_peers() if p.get("peer_id") == vp), None)
            if not rec or peers.effective_grants(rec).get("control") != "on":
                self.send_json({"error": "this station has not granted control"}, status=403)
                return
            kind = str(payload.get("type") or "")
            if kind == "click":
                desktop_mcp.t_click({"x": int(payload.get("x")), "y": int(payload.get("y"))})
            elif kind == "type":
                desktop_mcp.t_type({"text": str(payload.get("text") or "")[:500]})
            elif kind == "key":
                desktop_mcp.t_key({"key": str(payload.get("key") or "")[:40]})
            else:
                self.send_json({"error": "unknown input type"}, status=400)
                return
            audit.record({"peer": "viewer:" + vp}, "screen.input", target={"type": kind})
            self.send_json({"ok": True})
            return

        if path in ("/api/screen/answer", "/api/screen/signal", "/api/screen/remote"):
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "screen sharing needs a full-access device")
                return
            from screen import share as screen_share
            if path == "/api/screen/answer":
                res = screen_share.answer(payload.get("session_id"), str(payload.get("action") or ""))
            elif path == "/api/screen/signal":
                res = screen_share.signal(payload.get("session_id"), "sharer", str(payload.get("kind") or ""), payload.get("payload"))
            else:
                from network import peers as _peers
                from urllib.parse import quote as _q
                pid, op = str(payload.get("peer_id") or ""), str(payload.get("op") or "")
                sid = str(payload.get("session_id") or "")
                if op == "snapshot":
                    r = _peers.call(pid, "GET", "/api/peer/screen?max_w=" + _q(str(payload.get("max_w") or 1600)), timeout=40)
                elif op == "request":
                    r = _peers.call(pid, "POST", "/api/peer/screen/request", {})
                elif op == "signal":
                    r = _peers.call(pid, "POST", "/api/peer/screen/signal",
                                    {"session_id": sid, "kind": str(payload.get("kind") or ""), "payload": payload.get("payload")})
                elif op == "poll":
                    r = _peers.call(pid, "GET", "/api/peer/screen/session?session_id=" + _q(sid))
                elif op == "stream":
                    r = _peers.call(pid, "GET", "/api/peer/screen/stream?session_id=" + _q(sid)
                                    + "&since=" + _q(str(payload.get("since") or 0))
                                    + "&wait_ms=" + _q(str(payload.get("wait_ms") or 900)), timeout=30)
                else:
                    self.send_json({"error": "unknown op"}, status=400)
                    return
                if "error" in r:
                    self.send_json({"error": r["error"]}, status=502)
                    return
                data = r.get("data") if isinstance(r.get("data"), dict) else {"error": "bad reply"}
                self.send_json(data, status=int(r.get("status") or 200))
                return
            st = res.pop("status", 400) if "error" in res else 200
            self.send_json(res, status=st)
            return

        if path == "/api/peers/grants":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as peers
            res = peers.set_grants(str(payload.get("peer_id") or ""), payload.get("grants"))
            self.send_json(res, status=400 if "error" in res else 200)
            return

        if path == "/api/peers/allowance":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as peers
            res = peers.set_allowance(str(payload.get("peer_id") or ""), payload.get("tokens_per_day"))
            self.send_json(res, status=400 if "error" in res else 200)
            return

        if path == "/api/peers/relation":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as peers
            res = peers.set_relation(str(payload.get("peer_id") or ""), payload.get("relation"),
                                     engine=bool(payload.get("engine")))
            self.send_json(res, status=400 if "error" in res else 200)
            return

        if path == "/api/peers/train":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as peers
            if "train_role" in payload:
                res = peers.set_train_role(payload.get("train_role"))
                if "error" in res:
                    self.send_json(res, status=400)
                    return
            if "shared_coaches" in payload:
                res = peers.set_shared_coaches(payload.get("shared_coaches"))
                self.send_json(res, status=400 if "error" in res else 200)
                return
            self.send_json(peers.my_train())
            return

        if path == "/api/peers/rotate_keys":
            # Local-only: never from a peer scope, nor from a tunnel-forwarded request.
            if (pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL
                    or str((self.client_address or ("", 0))[0]).startswith("tunnel:")):
                self._deny(403, "key rotation is local-only")
                return
            from network import peers as peers
            try:
                res = peers.rotate_keys()
            except Exception:
                self.send_json({"pk_rotated": False, "error": "rotate failed", "results": {}}, status=500)
                return
            if not isinstance(res, dict):
                res = {"pk_rotated": False, "error": "rotate failed", "results": {}}
            self.send_json(res, status=200 if res.get("pk_rotated") else 500)
            return

        if path == "/api/peers/controller":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as peers
            res = peers.set_controller(payload.get("peer_id") or None)
            self.send_json(res, status=400 if "error" in res else 200)
            return

        if path == "/api/peer/wake":
            from network import peers as peers
            from network import reachability as reachability
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            p = (peers._data().get("peers") or {}).get(str(payload.get("peer_id") or ""))
            if not p:
                self.send_json({"error": "unknown peer"}, status=400)
                return
            mac = str(p.get("mac") or "")
            mine = reachability.get_primary_mac_and_subnet().get("subnet")
            if not mac:
                self.send_json({"error": "peer has no known MAC"}, status=400)
                return
            if not mine or p.get("subnet") != mine:
                self.send_json({"error": "peer is not on this LAN"}, status=400)
                return
            try:
                reachability.send_wol(mac)
            except (OSError, ValueError) as e:
                self.send_json({"error": "wake failed: " + type(e).__name__}, status=400)
                return
            self.send_json({"ok": True, "peer_id": p.get("peer_id")})
            return

        if path == "/api/peer/unlink":
            from network import peers as peers
            if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER:
                p = peers.by_device(getattr(self, "_device_id", "") or "")
                if not p:
                    self.send_json({"error": "unknown peer"}, status=400)
                    return
                res = peers.remove(p.get("peer_id"))
            else:
                if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                    self._deny(403, "pairing needs a full-access device")
                    return
                res = peers.unlink(str(payload.get("peer_id") or ""))
            self.send_json(res, status=400 if "error" in res else 200)
            return

        if path == "/api/peer/pk_rotate":
            from network import peers as peers
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_PEER:
                self._deny(403, "linked station required")
                return
            p = peers.by_device(getattr(self, "_device_id", "") or "")
            if not p:
                self._deny(403, "unknown peer")
                return
            status, res = peers.handle_pk_rotate(str(p.get("peer_id") or ""), payload)
            self.send_json(res, status=status)
            return

        if path == "/api/outbox/sync":
            from system import vfs
            try:
                result = vfs.sync(
                    payload.get("items"),
                    project_dir=str(payload.get("project_dir") or payload.get("project") or ""),
                    subway_dir=str(_s.SUBWAY_DIR),
                    device=str(getattr(self, "_device_id", "")),
                    idempotency_key=str(self.headers.get("X-Idempotency-Key") or payload.get("idempotency_key") or ""),
                )
                _s.mark_hud_cache_stale()
                self.send_json(result)
            except ValueError as e:
                self._deny(400, str(e))
            except Exception as e:
                self._deny(500, str(e))
            return

        if path in ("/api/relay/rpc", "/api/relay/pings"):
            # Thin MCP relay: a chat's ~15 MB stdio relay forwards here, and we answer as that chat.
            if self.client_address[0] not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                self._deny(403, "relay is loopback-only")
                return
            from chat_readers import dispatch as _disp
            caller = payload.get("caller") if isinstance(payload.get("caller"), dict) else {}
            allowed = ("SUBWAY_STATION_ID", "SUBWAY_WORKER_ID", "PI_CODING_AGENT", "PI_CODING_AGENT_DIR",
                       "ANTIGRAVITY_CONVERSATION_ID", "SUBWAY_NO_NOTIFY")
            raw_env = caller.get("env") if isinstance(caller.get("env"), dict) else {}
            env = {k: str(raw_env[k]) for k in allowed if raw_env.get(k) is not None}
            try:
                ppid = int(caller.get("ppid") or 0)
            except (TypeError, ValueError):
                ppid = 0
            tok = _disp.CALLER.set({"ppid": ppid, "env": env})
            try:
                if path == "/api/relay/pings":
                    cid = _s._self_id()
                    lines = _s.pending_worker_pings(cid, consume=False) if cid else []
                    self.send_json({"cid": cid, "lines": lines})
                    return
                req = payload.get("request")
                if not isinstance(req, dict):
                    self._deny(400, "request must be a JSON-RPC object")
                    return
                if req.get("method") == "initialize" and isinstance(req.get("params"), dict):
                    # The HUD can't reach the chat's UI, so never take on elicitation for it.
                    caps = dict(req["params"].get("capabilities") or {})
                    caps.pop("elicitation", None)
                    req = {**req, "params": {**req["params"], "capabilities": caps}}
                try:
                    resp = _s.handle(req)
                except Exception as e:
                    resp = {"jsonrpc": "2.0", "id": req.get("id"), "error": {"code": -32603, "message": str(e)}}
                self.send_json({"response": resp})
            finally:
                _disp.CALLER.reset(tok)
            return

        if path == "/api/mcp/call":
            method = self.headers.get("Mcp-Method") or payload.get("method") or "tools/call"
            name = self.headers.get("Mcp-Name") or (payload.get("params", {}).get("name") if isinstance(payload.get("params"), dict) else "") or ""
            params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
            args = params.get("arguments", {}) if "arguments" in params else payload.get("arguments", {})
            req_id = payload.get("id", 1)

            if method == "tools/list":
                _hidden = getattr(_s, "HIDDEN_TOOLS", ())
                tools = [dict(name=n, **spec) for n, (_f, spec) in getattr(_s, "TOOLS", {}).items() if n not in _hidden]
                self.send_json({"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}})
                return
            if method == "tools/call":
                if not name:
                    self.send_json({"jsonrpc": "2.0", "error": {"code": -32602, "message": "Missing tool name"}}, status=400)
                    return
                # Check if user confirmation or permission is required (e.g. for protected actions)
                protected_actions = getattr(_s, "PROTECTED_ACTIONS", {"run_terminal", "approve_worker", "reject_worker", "stop_worker"})
                if name in protected_actions:
                    self.send_json({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "type": "input_required",
                            "prompt": "User confirmation required",
                            "name": name,
                            "arguments": args,
                        },
                    })
                    return
                entry = getattr(_s, "TOOLS", {}).get(name)
                if entry is None:
                    self.send_json({"jsonrpc": "2.0", "error": {"code": -32602, "message": f"unknown tool {name}"}}, status=400)
                    return
                tool_func = entry[0]
                if not isinstance(args, dict):
                    self.send_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "arguments must be an object"}}, status=400)
                    return
                try:
                    res = tool_func(**args)
                except TypeError as e:
                    self.send_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(e)}}, status=400)
                    return
                except Exception as e:
                    self.send_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(e)}}, status=500)
                    return
                self.send_json({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(res)}],
                    },
                })
                return
            self.send_json({"jsonrpc": "2.0", "error": {"code": -32601, "message": f"Method not found: {method}"}}, status=404)
            return
        elif path == "/api/composer/context_slice":
            try:
                import chat.composer_context as composer_context
                res = composer_context.context_slice(
                    spec=str(payload.get("spec") or ""),
                    path=str(payload.get("path") or ""),
                    start_line=int(payload.get("start_line") or 0),
                    end_line=int(payload.get("end_line") or 0),
                    project_dir=str(payload.get("project_dir") or ""),
                    item=str(payload.get("item") or ""),
                )
                self.send_json(res)
            except FileNotFoundError as e:
                self._deny(404, str(e))
            except ValueError as e:
                msg = str(e)
                code = 422 if "Path exceeds" in msg else 400
                self._deny(code, msg)
            except Exception as e:
                self._deny(500, str(e))
            return
        elif path == "/api/reload":
            reloaded, msg = False, ""
            if hasattr(_s, "check_and_reload"):
                with contextlib.suppress(Exception):
                    reloaded, msg = _s.check_and_reload(force=True)
            self.send_json({"ok": True, "reloaded": reloaded, "message": msg, "version": _s.VERSION, "pid": os.getpid()})
            return
        elif path == "/api/composer/upload":
            info, err = attachments.save_upload(str(payload.get("name", "")), str(payload.get("type", "")), str(payload.get("data_base64", "")))
            if err:
                self.send_json({"error": err}, 400); return
            self.send_json(info); return
        elif path in ("/api/composer/principal", "/api/composer/rewind", "/api/composer/compact", "/api/composer/mail", "/api/composer/initiator"):
            if not self._gate(api=True):
                return
            action = path.rsplit("/", 1)[-1]
            status, obj = composer_api.dispatch(action, payload)
            if 200 <= status < 300:
                self.send_json(obj, status=status)
            else:
                self._deny(status, str(obj.get("error", "composer action failed")))
            return
        elif path in ("/api/tasks", "/api/tasks/archive"):
            from threads import tasks as _tt
            try:
                if path == "/api/tasks":
                    task = {k: payload[k] for k in ("id", "title", "thread", "status", "track", "owner",
                                                    "flags", "flags_add", "flags_remove", "worker_id", "due", "note", "detail") if k in payload}
                    if task.get("id"):
                        cur = _tt.get(str(task["id"]))
                        if not cur:
                            self.send_json({"error": "no such task"}, 404)
                            return
                        task = {**cur, **task}
                    elif not str(task.get("title", "")).strip():
                        self.send_json({"error": "title is required"}, 400)
                        return
                    task["status"] = str(task.get("status") or "todo").lower()
                    task.setdefault("source", "manual")
                    self.send_json({"task": _tt.upsert(task)})
                elif "done_older_than_days" in payload:
                    n = _tt.archive_done(float(payload.get("done_older_than_days") or 0), manual_too=True)
                    self.send_json({"archived": n})
                else:
                    self.send_json({"archived": _tt.archive([str(i) for i in (payload.get("ids") or [])])})
            except ValueError as e:
                self.send_json({"error": str(e)}, 400)
            return
        elif path == "/api/thread/rewind":
            thread_id = payload.get("thread_id")
            if not thread_id:
                self._deny(400, "Missing required 'thread_id'")
                return
            import forks
            at = payload.get("timestamp")
            if at is None:
                at = payload.get("at")
            note = str(payload.get("note") or "")
            res = forks.rewind_thread(
                thread_id=str(thread_id),
                at=float(at) if at is not None else None,
                note=note,
            )
            self.send_json(res)
            return
        elif path == "/api/thread/fork":
            cid = str(payload.get("thread_id") or "").strip()
            if not cid:
                self._deny(400, "Missing required 'thread_id'")
                return
            from cli_tools import chats as _chats
            rows = (_chats.chat_turns(cid, turns=100, apply_cut=False) or {}).get("turns") or []
            if not rows:
                self._deny(404, "No turns found")
                return
            at = payload.get("at")
            if at is None:
                at = payload.get("timestamp")
            if at is not None:
                at_ts = float(at)
                eligible = [r for r in rows if float(r.get("ts") or 0) <= at_ts]
                row = eligible[-1] if eligible else rows[-1]
            else:
                row = rows[-1]
            turn = str(row.get("tid") or "")
            res = self._fork_chat_at(cid, turn, rows, payload)
            if res is not None:
                out = dict(res)
                out["thread"] = res.get("chat_id") or res.get("fork_id") or ""
                self.send_json(out)
            return
        elif path == "/api/peer/swarm/submit":
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "") if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER else None
            if not me:
                self._deny(403, "only linked stations use this route")
                return
            known = sorted({str(c.get("project") or "") for c in _s.all_chats("all") if c.get("project")})
            proj = _peers.resolve_project(str(payload.get("project") or ""), known, os.environ.get("SUBWAY_PROJECT_DIR", "") or os.getcwd())
            repo = _peers.swarm_repo(proj) if proj else ""
            if not repo:
                self._deny(400, "no matching project on this station")
                return
            status, body = _peers.swarm_submit(me, payload, repo, _s.load_locks() or {})
            if status != 200:
                self._deny(status, str(body.get("error") or "refused"))
                return
            self.send_json(body)
            return
        elif path in ("/api/peer/spawn", "/api/peer/approve_worker"):
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "") if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER else None
            if not me:
                self._deny(403, "only linked stations use this route")
                return
            if path == "/api/peer/approve_worker":
                from workers.spawn import t_approve_worker
                res = t_approve_worker(str(payload.get("id", "")), str(payload.get("approval_code", "")))
                if isinstance(res, str) and ("REFUSED" in res or res.startswith("Error")):
                    self._deny(403 if "REFUSED" in res else 400, res.splitlines()[0])
                    return
                self.send_json({"ok": True, "result": str(res)[:300]})
                return
            known = sorted({str(c.get("project") or "") for c in _s.all_chats("all") if c.get("project")})
            proj = _peers.resolve_project(str(payload.get("project") or ""), known, os.environ.get("SUBWAY_PROJECT_DIR", "") or os.getcwd())
            if not proj:
                self._deny(400, "no matching project on this station")
                return
            def _int(k):
                try:
                    return max(0, int(payload.get(k) or 0))
                except (TypeError, ValueError):
                    return 0
            caps_in = payload.get("capabilities") if isinstance(payload.get("capabilities"), list) else []
            caps, why = _peers.check_caps(me, caps_in)
            if why:
                self._deny(403, why)
                return
            code = payload.get("code")
            allowed_tokens, why = _peers.allowance_limit(me["peer_id"], _int("max_tokens"))
            if why:
                self._deny(403, why)
                return
            # Collab dispatch modes (roadmap 38 point 4): Mode A queues for this station's local
            # initiator; Mode B launches under the link's grants. Plain links (no session) are unchanged.
            from hud_server import collab_api as _collab
            try:
                _dm = _collab.dispatch_mode(str(me.get("device_id") or ""), str(me.get("peer_id") or ""),
                                            str(payload.get("collab_device") or "")[:64])
            except Exception:
                _dm = {"mode": "", "review": False, "session_id": "", "local_initiator_chat": "", "paid_by": ""}
            billing_mode = _dm.get("mode") or ""
            res = _s.t_spin_worker(
                role=str(payload.get("role") or "Remote worker")[:80], prompt=str(payload.get("prompt") or ""),
                provider=str(payload.get("provider") or "auto"), model=str(payload.get("model") or ""),
                effort=str(payload.get("effort") or "auto"), mode="standard",
                track=str(payload.get("track") or "main"), project_dir=proj,
                timeout_seconds=_int("timeout_seconds") or 3600, max_tokens=allowed_tokens,
                max_seconds=_int("max_seconds"), max_tool_calls=_int("max_tool_calls"),
                isolate=bool(payload.get("isolate")) or _peers.effective_grants(me).get("land") != "edits",
                code=[str(c) for c in code] if isinstance(code, list) else None,
                capabilities=caps or None,
                route_reason=f"Started from linked station {_peers.slug(me)}", from_link=True,
                peer_sandbox=str(_peers.effective_grants(me).get("sandbox") or "os"),
                peer_relation=str(me.get("relation") or "partner"))
            m = re.search(r"worker_[0-9a-f]{6,}", str(res))
            wid = m.group(0) if m else ""
            if not wid or str(res).startswith(("Error", "Refused")):
                self._deny(400, str(res).splitlines()[0][:300])
                return
            meta = _s._load_worker(wid) or {}
            if meta:
                meta["origin"] = {"station": _peers.slug(me), "peer_id": me["peer_id"],
                                  "chat": str(payload.get("origin_chat") or "")[:120],
                                  "billing_mode": billing_mode or "link",
                                  "requested_by": _peers.slug(me),
                                  "session_id": _dm.get("session_id") or "",
                                  "paid_by": _dm.get("paid_by") or "this station"}
                meta["link_origin"] = {
                    "peer": me["peer_id"],
                    "grants_at_spawn": dict(_peers.effective_grants(me)),
                }
                if _dm.get("review"):
                    meta["awaiting_local_initiator"] = True
                    meta["local_initiator_chat"] = _dm.get("local_initiator_chat") or "principal"
                if _peers.effective_grants(me).get("land") != "edits":
                    meta["hold_for_peer"] = True
                _s._save_worker(meta)
            status = meta.get("status") or "pending_approval"
            try:
                from hud_server import settings_api as _settings
                remote_ask = _settings.value("launch_approval_remote") == "ask"
            except Exception:
                remote_ask = False
            if _dm.get("review") and status == "pending_approval":
                try:  # tell the local initiator there is a Mode A request to plan and approve
                    _note = getattr(_s, "t_send_note", None)
                    if _note:
                        _note(to=_dm.get("local_initiator_chat") or "principal",
                              text=f"[Mode A] {_peers.slug(me)} asks for a worker: {str(payload.get('role') or 'Remote worker')[:80]} "
                                   f"({wid}). Approve or reject it in Remote workers.")
                except Exception:
                    pass
            if not _dm.get("review") and not remote_ask and _peers.effective_grants(me).get("spawn") == "direct" and status == "pending_approval":
                _s._thread_record(_s._thread_root(meta or {"id": wid}), "approved", wid, data={"by": f"link {_peers.slug(me)} (direct)"})
                _s._launch_worker(wid)
                status = "launching"
            self.send_json({"ok": True, "worker_id": wid, "status": status, "result": str(res)[:400]})
            return
        elif path == "/api/peer/identity":
            if not self._gate(api=True):
                return
            if "station_name" in payload or "station_id" in payload:
                self._deny(400, "identity carries display_name only")
                return
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if not me or str(me.get("relation") or "partner").strip().lower() != "own":
                self._deny(403, "only own stations may share the person name")
                return
            nm = str(payload.get("display_name") or "").strip()[:60]
            with _s._state_lock("config"):
                cfg = _s._load_json("config.json") or {}
                if not isinstance(cfg, dict):
                    cfg = {}
                if nm:
                    cfg["display_name"] = nm
                else:
                    cfg.pop("display_name", None)
                _s._save_json("config.json", cfg)
            with _STATION_LOCK:
                _STATION_CACHE["val"] = None
                _STATION_CACHE["at"] = 0.0
                _STATION_CACHE["busy"] = False
            try:
                _s.mark_hud_cache_stale()
            except Exception:
                pass
            self.send_json({"ok": True, "display_name": nm})
            return
        elif path == "/api/peers/alias":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as _peers
            res = _peers.set_alias(str(payload.get("peer_id") or ""), str(payload.get("alias") or ""))
            if isinstance(res, dict) and res.get("error"):
                self._deny(400, res["error"])
                return
            self.send_json(res)
            return
        elif path == "/api/peer/permissions":
            if not self._gate(api=True):
                return
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if me and str(me.get("relation") or "partner") != "own":
                self._deny(403, "permission fan-out requires an own station link")
                return
            decision = str(payload.get("decision") or "")
            if decision not in ("allow", "allow_always", "deny"):
                self._deny(400, "decision must be allow, allow_always or deny")
                return
            res = _s._answer_permission(str(payload.get("id", "")), decision, "linked station")
            if res in ("already answered", "expired"):
                self._deny(409, res)
                return
            self.send_json({"ok": True, "result": res})
            return
        elif path == "/api/peers/answer_permission":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "pairing needs a full-access device")
                return
            from network import peers as _peers
            decision = str(payload.get("decision") or "")
            if decision not in ("allow", "allow_always", "deny"):
                self._deny(400, "decision must be allow, allow_always or deny")
                return
            wid = str(payload.get("worker_id") or "")
            rid = str(payload.get("id") or "")
            peer = None
            r = _peers.split_worker(wid)
            if r:
                peer = r[1]
            else:
                stub = (_peers._data().get("remote_workers") or {}).get(wid)
                if stub:
                    peer = _peers.get(stub.get("peer_id") or "")
            if not peer:
                self._deny(404, "no linked station for this worker")
                return
            res = _peers.call(peer["peer_id"], "POST", "/api/answer_permission", {"id": rid, "decision": decision})
            if res.get("status") == 200:
                self.send_json({"ok": True})
                return
            if res.get("status") == 409:
                self._deny(409, (res.get("data") or {}).get("error") or "already answered")
                return
            if res.get("status") == 403:
                self._deny(403, "that station has not granted approving permissions")
                return
            err = (res.get("data") or {}).get("error") if res.get("status") else res.get("error")
            self._deny(res.get("status") or 502, str(err or "the linked station refused"))
            return
        elif path == "/api/chat_budget":
            res = _s.set_chat_budget(int(payload.get("tokens") or 0), session_id=str(payload.get("session_id") or "") or None)
        elif path == "/api/budget":
            res = _s.set_budget(
                str(payload.get("scope", "")),
                int(payload["tokens"]) if payload.get("tokens") is not None else None,
                window=str(payload.get("window") or "5h"),
                switch_at_pct=payload.get("switch_at_pct"),
                account_order=payload.get("account_order"),
            )
        elif path == "/api/settings":
            from hud_server.routes.settings_routes import handle_post_settings
            handle_post_settings(self, payload)
            return
        elif path == "/api/notify_test":
            from notify_driver import dispatch_notification
            with _s._state_lock("config"):
                cfg = _s._load_json("config.json")
            dispatch_res = dispatch_notification(
                "Subway",
                "Test alert: Notifications are working in your IDE and desktop!",
                config=cfg
            )
            self.send_json({"ok": True, "delivered": dispatch_res})
            return
        elif path == "/api/models":
            res = _s.set_model_rankings(payload.get("models"))
        elif path == "/api/lanes":
            import workers.lanes as _lanes
            p = str(payload.get("project") or "").strip() or _default_git_repo()
            action = str(payload.get("action") or "").strip()
            try:
                if action == "create":
                    lane_obj = _lanes.create(
                        p,
                        str(payload.get("name") or ""),
                        branch=payload.get("branch") or None,
                        base=payload.get("base") or None,
                        role=str(payload.get("role") or "dev"),
                        version=str(payload.get("version") or ""),
                    )
                    self.send_json({"ok": True, "lane": lane_obj})
                elif action == "remove":
                    removed = _lanes.remove(p, str(payload.get("name") or ""), force=bool(payload.get("force", False)))
                    self.send_json({"ok": True, "lane": removed})
                elif action == "default":
                    default_name = _lanes.set_default(p, str(payload.get("name") or ""))
                    self.send_json({"ok": True, "default": default_name})
                elif action == "freeze":
                    lane_obj = _lanes.set_frozen(p, str(payload.get("name") or ""), bool(payload.get("frozen", True)))
                    self.send_json({"ok": True, "lane": lane_obj})
                else:
                    raise ValueError(f"Unknown lanes action: {action}")
            except ValueError as e:
                self.send_json({"error": str(e)}, 400)
            return
        elif path == "/api/preflight":
            provider = str(payload.get("provider", "claude"))
            ok, msg = _s.check_budget_preflight(model=str(payload.get("model", "")), provider=provider,
                                             budget_session_pct=payload.get("budget_session_pct"),
                                             budget_weekly_pct=payload.get("budget_weekly_pct"),
                                             max_budget_usd=payload.get("max_budget_usd"))
            self.send_json({"ok": ok, "result": msg})
            return
        elif path == "/api/benchmarks/refresh":
            if not self._gate(api=True):
                return
            # Force the weekly leaderboard calibration now (all arena.ai/HF axis configs).
            # Runs inline (a few seconds); the button disables itself while in flight.
            import models.benchmarks as _mb
            _mb.refresh_benchmarks(force=True)
            b_info = _s._load_json("benchmarks.json")
            rows = b_info.get("rows") or []
            from collections import Counter as _Counter
            self.send_json({
                "ok": True,
                "fetched_at": b_info.get("fetched_at"),
                "error": b_info.get("error"),
                "partial_errors": b_info.get("partial_errors") or [],
                "rows": len(rows),
                "by_metric": dict(_Counter(str(r.get("metric") or "") for r in rows)),
            })
            return
        elif path == "/api/terminal_sharing":
            val = payload.get("enabled")
            if val is None:
                self._deny(400, "missing enabled")
                return
            if isinstance(val, bool):
                b_val = val
            elif str(val).lower() in ("true", "1", "on"):
                b_val = True
            elif str(val).lower() in ("false", "0", "off"):
                b_val = False
            else:
                self._deny(400, "enabled must be a boolean")
                return
            _s.set_terminal_sharing(b_val)
            res = {"ok": True, "terminal_sharing": b_val}
        elif path == "/api/ide/state":
            # Editor extension pushes its IDE snapshot here; peers read it via /api/peer/ide.
            try:
                ttl = float(payload.get("ttl_seconds") or ide_state.DEFAULT_TTL_SECONDS)
            except (TypeError, ValueError):
                ttl = ide_state.DEFAULT_TTL_SECONDS
            res = {"ok": True, "state": ide_state.update_state(payload.get("state") or payload, ttl_seconds=ttl)}
        elif path == "/api/terminal_opt_in":
            tid = str(payload.get("terminal_id", ""))
            if not tid:
                self._deny(400, "missing terminal_id")
                return
            source = str(payload.get("source", ""))
            if source not in ("hook", "editor"):
                source = ""
            raw_app = str(payload.get("app", "") or "")
            app = raw_app if raw_app in ("terminal", "iterm") else ""
            raw_tty = str(payload.get("tty", "") or "")
            tty = raw_tty if re.match(r"^/dev/ttys[0-9]+$", raw_tty) else ""
            try:
                with _s._state_lock("terminals"):
                    rec = terminals.set_terminal_opt_in(
                        _s._terminals_dir(), tid, name=str(payload.get("name", "")),
                        window_id=str(payload.get("window_id", "")), folder=str(payload.get("folder", "")),
                        share_enabled=payload.get("share_enabled"), allow_commands=payload.get("allow_commands"),
                        capture_output=payload.get("capture_output"),
                        shell_integration=payload.get("shell_integration"), closed=payload.get("closed"),
                        source=source, app=app, tty=tty)
            except ValueError:
                self._deny(409, "terminal is closed")
                return
            res = {"ok": True, "terminal": rec}
        elif path == "/api/terminal_log":
            action = str(payload.get("action", ""))
            if action not in ("delete", "archive"):
                self._deny(400, "action must be 'delete' or 'archive'")
                return
            done: List[str] = []
            with _s._state_lock("terminals"):
                if payload.get("all_closed") is True:
                    for r in terminals.list_terminals(_s._terminals_dir()):
                        if r.get("closed") and terminals.close_log_action(_s._terminals_dir(), r["id"], action):
                            done.append(r["id"])
                else:
                    tid = str(payload.get("terminal_id", ""))
                    if not tid:
                        self._deny(400, "missing terminal_id")
                        return
                    if not terminals.close_log_action(_s._terminals_dir(), tid, action):
                        self._deny(404, "terminal not found or not closed")
                        return
                    done.append(tid)
            res = {"done": done, "action": action}
        elif path == "/api/terminal_event":
            if not _s.terminal_sharing_enabled():
                self._deny(403, "terminal sharing is off")
                return
            tid = str(payload.get("terminal_id", ""))
            if not tid:
                self._deny(400, "missing terminal_id")
                return
            raw_app = str(payload.get("app", "") or "")
            app = raw_app if raw_app in ("terminal", "iterm") else ""
            raw_tty = str(payload.get("tty", "") or "")
            tty = raw_tty if re.match(r"^/dev/ttys[0-9]+$", raw_tty) else ""
            cmd_text = str(payload.get("command", ""))
            start_ts = payload.get("start_ts")
            end_ts = payload.get("end_ts")
            with _s._state_lock("terminals"):
                term = terminals.get_terminal(_s._terminals_dir(), tid)
                if not term or not term.get("share_enabled"):
                    self._deny(403, "terminal has not opted in to sharing")
                    return
                terminals.record_command(
                    _s._terminals_dir(), tid, cmd_text,
                    exit_code=payload.get("exit_code"), start_ts=start_ts,
                    end_ts=end_ts, output=str(payload.get("output", "")),
                    caller_id=str(payload.get("caller_id") or "editor"),
                    name=str(payload.get("name", "")), window_id=str(payload.get("window_id", "")),
                    folder=str(payload.get("folder", "")), app=app, tty=tty)
                term = terminals.get_terminal(_s._terminals_dir(), tid)
                eff_app = (term or {}).get("app") or app
                eff_tty = (term or {}).get("tty") or tty
                should_capture = (
                    _s.terminal_sharing_enabled()
                    and bool((term or {}).get("share_enabled"))
                    and bool((term or {}).get("capture_output"))
                    and eff_app in ("terminal", "iterm")
                    and bool(eff_tty)
                )
            if should_capture:
                t = threading.Thread(
                    target=_s._capture_hook_output,
                    args=(_s._terminals_dir(), tid, cmd_text, start_ts, end_ts, eff_app, eff_tty),
                    daemon=True,
                )
                _s._last_capture_thread = t
                t.start()
            res = {"ok": True}
        elif path == "/api/run_result":
            rid = str(payload.get("run_id", ""))
            if not rid:
                self._deny(400, "missing run_id")
                return
            try:
                # Sharing switched off while the command ran: close the request but keep none of its output.
                sharing_on = _s.terminal_sharing_enabled()
                with _s._state_lock("terminals"):
                    rec = terminals.complete_run_request(
                        _s._terminals_dir(), rid, output=str(payload.get("output", "")) if sharing_on else "",
                        exit_code=payload.get("exit_code"),
                        error=str(payload.get("error", "")) if sharing_on else "terminal sharing was turned off; output not kept")
            except ValueError:
                self._deny(400, "invalid run_id")
                return
            if not rec:
                self._deny(404, "run request not found")
                return
            res = {"ok": True}
        elif path == "/api/archive_settings":
            try:
                out = _s.t_archive_settings(
                    compress_days=payload.get("compress_days"),
                    delete_days=payload.get("delete_days"),
                    branch_days=payload.get("branch_days"),
                    action=str(payload.get("action") or ""),
                )
            except ValueError as e:
                self._deny(400, str(e))
                return
            _s.mark_hud_cache_stale()
            self.send_json({"ok": True, "result": out})
            return
        elif path == "/api/wallpaper":
            import base64 as _b64
            name = str(payload.get("name") or "")
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext == "jpeg":
                ext = "jpg"
            if ext not in ("png", "jpg", "webp"):
                self._deny(400, "PNG, JPG or WebP only")
                return
            try:
                data = _b64.b64decode(payload.get("data") or "", validate=False)
            except Exception:
                self._deny(400, "bad image data")
                return
            if len(data) > 8 * 1024 * 1024:
                self._deny(413, "max 8 MB")
                return
            magic = {"png": data[:4] == b"\x89PNG", "jpg": data[:2] == b"\xff\xd8", "webp": data[:4] == b"RIFF" and data[8:12] == b"WEBP"}
            real_ext = ext if magic.get(ext) else next((k for k, ok in magic.items() if ok), "")
            if not real_ext:
                self._deny(400, "not an image")
                return
            ext = real_ext
            wdir = os.path.join(_s.SUBWAY_DIR, "wallpaper")
            os.makedirs(wdir, exist_ok=True)
            for old in os.listdir(wdir):
                if old.startswith("custom."):
                    os.remove(os.path.join(wdir, old))
            with open(os.path.join(wdir, "custom." + ext), "wb") as fh:
                fh.write(data)
            self.send_json({"ok": True, "url": "/wallpaper/custom.%s?v=%d" % (ext, int(time.time()))})
            return
        elif path == "/api/transplant/map":
            pid = str(payload.get("provider") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", pid):
                self._deny(400, "provider must be 1-64 chars of letters, digits, _ . -")
                return
            from transplant import learn as _tlearn
            res = _tlearn.prepare(pid)
            self.send_json({"ok": bool(res.get("ok")), "reason": res.get("reason", ""), "brief_path": res.get("brief_path", "")})
            return
        elif path == "/api/deepai_tunnel":
            if not self._gate(api=True):
                return
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "deepai tunnel control requires full-access")
                return
            import deepai_tunnel as _dt
            action = str((payload or {}).get("action") or "").strip()
            st = _dt.status()
            st["setting"] = None
            if action == "prepare":
                st.update(_dt.prepare())
            elif action == "command_off":
                st.update(_dt.command_off())
            else:
                self._deny(400, "action must be prepare or command_off")
                return
            self.send_json(st)
            return
        elif path == "/api/vms/action":
            if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
                self._deny(403, "vm actions require full-access")
                return
            from system import vm_station as _vm
            action = str(payload.get("action") or "").strip().lower()
            name = str(payload.get("name") or "").strip() or ("subway-vm" if action == "create" else "")
            backend = str(payload.get("backend") or "lima").strip().lower()
            if not name or action not in ("start", "stop", "create", "link", "unlink", "bootstrap_screen"):
                self._deny(
                    400,
                    "name and action ('start', 'stop', 'create', 'link', 'unlink', or 'bootstrap_screen') are required",
                )
                return
            if action == "link":
                res = _vm.link_vm(
                    name,
                    backend,
                    bootstrap_screen=bool(payload.get("bootstrap_screen", True)),
                )
            elif action == "unlink":
                res = _vm.unlink_vm(name, backend)
            elif action == "bootstrap_screen":
                res = _vm.bootstrap_vdisplay_vm(name, backend)
            else:
                fn = _vm.create_vm if action == "create" else (_vm.start_vm if action == "start" else _vm.stop_vm)
                res = fn(name, backend)
            self.send_json({"ok": bool(res.get("ok")), **res})
            return
        elif path == "/api/provider_profiles":
            from providers import profiles as _pp
            if not isinstance(payload, dict):
                self._deny(400, "JSON body must be an object")
                return
            action = str(payload.get("action") or "").strip().lower()
            raw_data = payload.get("profile") if isinstance(payload.get("profile"), dict) else {
                k: v for k, v in payload.items() if k != "action"
            }
            data = dict(raw_data)
            try:
                if action == "add":
                    prof = _pp.add_profile(data)
                elif action == "update":
                    pid = str(data.get("id") or payload.get("id") or "").strip()
                    if not pid:
                        self._deny(400, "missing profile id")
                        return
                    prof = _pp.update_profile(pid, data)
                elif action == "toggle":
                    pid = str(data.get("id") or payload.get("id") or "").strip()
                    if not pid:
                        self._deny(400, "missing profile id")
                        return
                    enabled = payload.get("enabled") if "enabled" in payload else data.get("enabled")
                    prof = _pp.toggle_profile(pid, enabled=enabled)
                elif action == "delete":
                    pid = str(data.get("id") or payload.get("id") or "").strip()
                    if not pid:
                        self._deny(400, "missing profile id")
                        return
                    if not _pp.delete_profile(pid):
                        self._deny(404, f"profile not found: {pid}")
                        return
                    prof = None
                elif action in ("", "upsert"):
                    if not str(data.get("id") or "").strip() and not str(data.get("name") or "").strip():
                        self._deny(400, "missing profile id or name")
                        return
                    prof = _pp.upsert_profile(data)
                else:
                    self._deny(400, f"unknown action: {action}")
                    return
                self.send_json({"ok": True, "profile": prof, "profiles": _pp.list_profiles()})
            except KeyError as exc:
                self._deny(404, str(exc).strip("'\""))
            except ValueError as exc:
                self._deny(400, str(exc))
            return
        elif path == "/api/station/telemetry":
            # A phone reports its own battery, thermal and network state; the station decides
            # what that permits (see local_models.edge_telemetry_ok).
            from core import station
            try:
                clean = station.set_telemetry(payload if isinstance(payload, dict) else {})
            except ValueError as e:
                self._deny(400, str(e))
                return
            self.send_json({"ok": True, "telemetry": clean})
            return
        elif path == "/api/principal_settings":
            updates = {}
            if "guard_enabled" in payload:
                v = payload.get("guard_enabled")
                if isinstance(v, str):
                    v = v.strip().lower() in ("1", "true", "yes", "on")
                updates["principal_guard_enabled"] = bool(v)
            if "max_reads" in payload:
                raw = payload.get("max_reads")
                try:
                    n = int(raw)
                except (TypeError, ValueError):
                    self._deny(400, "max_reads must be a non-negative integer")
                    return
                if n < 0:
                    self._deny(400, "max_reads must be a non-negative integer")
                    return
                updates["principal_max_reads"] = n
            if "small_edit_lines" in payload:
                try:
                    n = int(payload.get("small_edit_lines"))
                except (TypeError, ValueError):
                    self._deny(400, "small_edit_lines must be an integer from 0 to 50")
                    return
                if n < 0 or n > 50:
                    self._deny(400, "small_edit_lines must be an integer from 0 to 50")
                    return
                updates["principal_small_edit_lines"] = n
            if "turn_edit_lines" in payload:
                try:
                    n = int(payload.get("turn_edit_lines"))
                except (TypeError, ValueError):
                    self._deny(400, "turn_edit_lines must be an integer from 0 to 500")
                    return
                if n < 0 or n > 500:
                    self._deny(400, "turn_edit_lines must be an integer from 0 to 500")
                    return
                updates["principal_turn_edit_lines"] = n
            if "mcp_read_tools" in payload:
                raw = payload.get("mcp_read_tools")
                if isinstance(raw, str):
                    tools = [x.strip() for x in raw.split(",") if x.strip()]
                elif isinstance(raw, list) and all(isinstance(x, str) for x in raw):
                    tools = [x.strip() for x in raw if x.strip()]
                else:
                    self._deny(400, "mcp_read_tools must be a comma-separated string or a list of strings")
                    return
                updates["principal_mcp_read_tools"] = tools
            if updates:
                with _s._state_lock("config"):
                    cfg = _s._load_json("config.json")
                    if not isinstance(cfg, dict):
                        cfg = {}
                    cfg.update(updates)
                    _s._save_json("config.json", cfg)
            _s.mark_hud_cache_stale()
            cfg = _s._load_json("config.json")
            if not isinstance(cfg, dict):
                cfg = {}
            self.send_json({"ok": True, "principal": {
                "guard_enabled": bool(cfg.get("principal_guard_enabled", True)),
                "max_reads": max(0, int(cfg.get("principal_max_reads", 30) or 0)),
                "mcp_read_tools": guard.principal_mcp_read_tools(cfg),
                "small_edit_lines": max(0, int(cfg.get("principal_small_edit_lines", 0) or 0)),
                "turn_edit_lines": max(0, int(cfg.get("principal_turn_edit_lines", 0) or 0)),
            }})
            return
        elif path == "/api/thread_action":
            tid = str(payload.get("id") or "").strip()
            action = str(payload.get("action") or "").strip().lower()
            if not tid:
                self._deny(400, "Missing required 'id'")
                return
            try:
                out = thread_state.apply_action(_s.SUBWAY_DIR, tid, action, payload.get("value"))
            except ValueError as e:
                self._deny(400, str(e))
                return
            try:
                out.update(_provider_archive_or_delete(tid, action, payload.get("value")))
            except Exception:
                pass
            _s.mark_hud_cache_stale()
            _invalidate_threads_cache(self)
            self.send_json(out)
            return
        elif path == "/api/peer/thread/send":
            from threads import pen as thread_pen
            tid = str(payload.get("thread_id") or payload.get("id") or "").strip()
            text = payload.get("text")
            if not tid:
                self._deny(400, "Missing required 'thread_id'")
                return
            if text is None or not str(text).strip():
                self._deny(400, "Empty message")
                return

            try:
                active_pen = thread_pen.get_pen(tid)
            except Exception:
                active_pen = None

            actor = str(getattr(self, "_device_id", "") or "").strip()
            if active_pen is not None:
                pen_holder = str(active_pen.get("holder") or "").strip()
                if pen_holder and actor and pen_holder != actor:
                    self._deny(403, f"Pen held by another holder: {pen_holder}")
                    return
                elif pen_holder and not actor:
                    self._deny(403, f"Pen held by another holder: {pen_holder}")
                    return

            try:
                res = thread_state.queue_thread_message(
                    base_dir=_s.SUBWAY_DIR,
                    thread_id=tid,
                    text=str(text),
                    sender=actor,
                )
                self.send_json(res, status=200)
                return
            except KeyError as e:
                self._deny(404, str(e))
                return
            except ValueError as e:
                msg = str(e)
                if "archived" in msg:
                    self._deny(409, "Thread is archived")
                else:
                    self._deny(400, msg)
                return
        elif path == "/api/chat_compact":
            cid = str(payload.get("id") or "").strip()
            if not cid:
                self._deny(400, "Missing required 'id'")
                return
            status, body = _chat_compact(cid)
            if status == 200:
                self.send_json(body)
            else:
                self._deny(status, body.get("error") or "compaction failed")
            return
        elif path == "/api/home_prefs":
            prefs = _s._load_json("home_prefs.json")
            if not isinstance(prefs, dict):
                prefs = {}
            if isinstance(payload.get("scopes"), dict):
                prefs["scopes"] = payload["scopes"]
            if isinstance(payload.get("closed"), dict):
                prefs["closed"] = payload["closed"]
            _s._save_json("home_prefs.json", prefs)
            self.send_json({"ok": True, "scopes": prefs.get("scopes", {}), "closed": prefs.get("closed", {})})
            return
        elif path == "/api/exclusions":
            threads.save_exclusions(_s.SUBWAY_DIR, payload)
            self.send_json({"ok": True, "exclusions": threads.load_exclusions(_s.SUBWAY_DIR)})
            return
        elif path == "/api/peer/file":
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "") if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER else None
            if not me:
                self._deny(403, "only linked stations use this route")
                return
            defaults = sorted({str(c.get("project") or "") for c in _s.all_chats("all") if c.get("project")})
            real = _peers.safe_path(str(payload.get("path") or ""), _peers.roots_for(me, defaults), must_exist=False)
            if not real or os.path.isdir(real):
                self._deny(403, "outside the folders this station shares")
                return
            try:
                off = max(0, int(payload.get("offset") or 0))
            except (TypeError, ValueError):
                off = 0
            res = _peers.write_chunk(real, str(payload.get("data") or ""), off, bool(payload.get("final")),
                                     bool(payload.get("overwrite")), cap=_peers.file_cap_for(me))
            if res.get("error"):
                self._deny(400, res["error"])
                return
            self.send_json(res)
            return
        elif path == "/api/peer/vfs_write":
            from network import peers as _peers
            from system import vfs as _vfs
            me = _peers.by_device(getattr(self, "_device_id", "") or "") if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER else None
            if not me:
                self._deny(403, "only linked stations use this route")
                return
            if str(me.get("relation") or "partner") != "own" or _peers.effective_grants(me).get("files") != "send":
                self._deny(403, "remote vfs_write requires an own station link")
                return
            raw_path = str(payload.get("path") or "").strip()
            if not raw_path:
                self._deny(400, "path is required")
                return
            content = payload.get("content")
            if not isinstance(content, str):
                self._deny(400, "content must be a string")
                return
            if len(content.encode("utf-8")) > _peers.MAX_FILE:
                self._deny(400, "content too large")
                return
            base_sha = payload.get("base_sha")
            defaults = sorted({str(c.get("project") or "") for c in _s.all_chats("all") if c.get("project")})
            roots = _peers.roots_for(me, defaults)
            real = _peers.safe_path(raw_path, roots, must_exist=False)
            if not real:
                self._deny(403, "outside the folders this station shares")
                return
            matched_root = ""
            for r in roots:
                try:
                    if os.path.commonpath([r, real]) == r:
                        matched_root = r
                        break
                except ValueError:
                    continue
            holder = _vfs._claimed_by_someone_else(matched_root, real)
            if holder:
                self.send_json({"error": f"file locked by {holder}", "holder": holder}, status=409)
                return
            if os.path.exists(real):
                if not os.path.isfile(real):
                    self._deny(400, "target is not a file")
                    return
                disk_sha = _vfs._sha_file(real)
                if base_sha is not None and str(base_sha) != disk_sha:
                    self.send_json({"error": "sha mismatch; base_sha does not match disk", "disk_sha": disk_sha}, status=409)
                    return
            else:
                if base_sha:
                    self.send_json({"error": "file does not exist for base_sha"}, status=409)
                    return
            parent = os.path.dirname(real)
            if parent:
                os.makedirs(parent, exist_ok=True)
            _vfs._atomic_write(real, content.encode("utf-8"))
            new_sha = _vfs._sha_file(real)
            size = os.path.getsize(real)
            try:
                import security.audit as _audit
                _audit.record(
                    {"kind": "peer", "id": str(me.get("peer_id") or ""), "name": str(me.get("name") or "")},
                    "peer.remote_write",
                    {"path": real, "sha256": new_sha},
                    peer_station=me.get("name"),
                )
            except Exception:
                pass
            self.send_json({"ok": True, "path": real, "sha256": new_sha, "size": size})
            return
        elif path == "/api/peer/term/run":
            from network import peers as _peers
            import security.sandbox as sandbox
            from terminals import remote as _term_remote
            me = _peers.by_device(getattr(self, "_device_id", "") or "") if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER else None
            if not me:
                self._deny(403, "only linked stations use this route")
                return
            if str(me.get("relation") or "partner") != "own" or _peers.effective_grants(me).get("terminal") != "on":
                self._deny(403, "terminal grant requires an own station link")
                return
            cmd = str(payload.get("cmd") or "")
            if not cmd.strip():
                self._deny(400, "cmd is required")
                return
            defaults = sorted({str(c.get("project") or "") for c in _s.all_chats("all") if c.get("project")})
            roots = _peers.roots_for(me, defaults)
            raw_cwd = str(payload.get("cwd") or "").strip()
            if raw_cwd:
                real_cwd = _peers.safe_path(raw_cwd, roots, must_exist=True)
                if not real_cwd or not os.path.isdir(real_cwd):
                    self._deny(403, "cwd outside the folders this station shares")
                    return
            else:
                if not roots:
                    self._deny(403, "no shared folders for cwd")
                    return
                real_cwd = roots[0]
            try:
                timeout = float(payload.get("timeout") if payload.get("timeout") is not None else 60.0)
            except (TypeError, ValueError):
                timeout = 60.0
            kind = str(payload.get("kind") or "exec").strip().lower()
            action = "peer.remote_test" if kind == "test" else "peer.remote_exec"
            peer_sb = _peers.effective_grants(me).get("sandbox") or "os"
            peer_rel = str(me.get("relation") or "partner")
            host_floor = sandbox.SandboxPolicy(
                exec_sandbox=peer_sb,
                net_policy="off",
                state_mode="live",
                writable_roots=(real_cwd,) if real_cwd else (),
                strict_reads=True,
            )
            clamped = sandbox.clamp_policy(host_floor, relation=peer_rel, is_remote=(peer_rel != "own"))
            res = _term_remote.run(
                cmd,
                cwd=real_cwd,
                timeout=timeout,
                peer_id=str(me.get("peer_id") or ""),
                peer_name=str(me.get("name") or ""),
                audit_action=action,
                sandbox_policy=clamped,
            )
            if res.get("error"):
                self._deny(400, res["error"])
                return
            self.send_json(res)
            return
        elif path == "/api/open_file":
            from hud_server import open_file
            res = open_file.open_path(str(payload.get("path") or ""))
            if not res.get("ok"):
                self._deny(400, res.get("error") or "could not open")
                return
            self.send_json(res)
            return
        elif path == "/api/project_settings":
            from core import settings_layers
            res = settings_layers.set_project(
                str(payload.get("project") or ""),
                str(payload.get("key") or ""),
                payload.get("value"),
            )
            if not res.get("ok"):
                self._deny(400, res.get("error") or "invalid project setting")
                return
            self.send_json(res)
            return
        elif path == "/api/chat/stop":
            from providers import lines as provider_lines
            chat_id = str(payload.get("chat_id") or "").strip()
            if not chat_id:
                self._deny(400, "chat_id is required")
                return
            self.send_json(provider_lines.stop_hud_inflight(chat_id))
            return
        elif path == "/api/manifest/action":
            try:
                from hud_server.routes.manifest_routes import dispatch_manifest_action
                act = str(body.get("action") or "").strip()
                res = dispatch_manifest_action(act, body, base_dir=getattr(_s, "SUBWAY_DIR", None))
                code = int(res.get("status") or (200 if res.get("ok") else 400))
                self._json(res, status=code)
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, status=500)
        elif path == "/api/peer/telemetry":
            # A linked own station's resources, pushed when its workers change (placement reads this first).
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "") if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER else None
            if not me or str(me.get("relation") or "partner") != "own":
                self._deny(403, "own station relation required")
                return
            if not _peers.note_peer_telemetry(me.get("peer_id"), payload.get("telemetry"), payload.get("now")):
                self._deny(400, "telemetry must be an object")
                return
            self.send_json({"ok": True})
        elif path == "/api/peer/mail":
            from network import peers as _peers
            me = _peers.by_device(getattr(self, "_device_id", "") or "") if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER else None
            if not me:
                self._deny(403, "only linked stations send mail here")
                return
            to = str(payload.get("to") or "").strip()
            text = str(payload.get("text") or "").strip()
            if not to or not text:
                self._deny(400, "to and text are required")
                return
            if _peers.split_remote(to) or to.count("@") > 1:
                self._deny(400, "notes are not relayed to a third station")
                return
            from cli_tools.notes import t_send_note
            sender = f"{str(payload.get('from') or 'agent').lstrip('@')}@{_peers.slug(me)}"
            try:
                result = t_send_note(to=to, text=text, from_chat=sender, mode=str(payload.get("mode") or ""), linked_sender=True)
            except ValueError as e:
                self._deny(400, str(e).splitlines()[0])
                return
            _s.mark_hud_cache_stale()
            self.send_json({"ok": True, "result": result})
            return
        elif path in ("/api/apps/connect", "/api/apps/disconnect"):
            from hud_server import app_connectors
            app_id = str(payload.get("id") or "").strip()
            if path.endswith("/connect"):
                res = app_connectors.connect(app_id)
            else:
                res = app_connectors.disconnect(app_id)
            if not res.get("ok"):
                self.send_json(res, status=409)
                return
            _s.mark_hud_cache_stale()
            self.send_json(res)
            return
        elif path == "/api/auth/logout":
            # Sign out: clear the HttpOnly `subway_token` cookie. Audited; no body required.
            if not self._gate(api=False):
                return
            self.send_json(
                {"ok": True, "signed_out": True},
                extra_headers={"Set-Cookie": ("subway_token=; Path=/api/; Max-Age=0; HttpOnly; SameSite=Strict; "
                                              "Expires=Thu, 01 Jan 1970 00:00:00 GMT")},
            )
            return
        elif path == "/api/accounts/switch":
            # The body was already read above; reading it again blocks until the client gives up.
            ok, info = _apply_account_switch(payload)
            if not ok:
                self.send_json(info, status=400)
                return
            out = _accounts_payload()
            out.update(info)            # ok + display_name/station_name (+ any extra fields)
            out["ok"] = True
            # names reflect the just-persisted values immediately; name stays the device name
            if info.get("display_name") is not None:
                out["display_name"] = info["display_name"]
            if info.get("station_name") is not None:
                out["station_name"] = info["station_name"]
                out["name"] = info["station_name"]
            self.send_json(out)
            return
        else:
            self._deny(404, "Not found")
            return
        _s.mark_hud_cache_stale()
        self.send_json({"result": res})


def _tunnel_secret_path() -> str:
    from core import subway_home
    return os.path.join(subway_home.subway_dir(), "tunnel", "connector.secret")


def _tunnel_secret_ok(presented: str, peer_ip: str) -> bool:
    """The connector runs on this Mac: its header counts only from loopback and only with its 0600 secret."""
    try:
        if not ipaddress.ip_address(peer_ip).is_loopback:
            return False
    except ValueError:
        return False
    try:
        with open(_tunnel_secret_path(), "r", encoding="utf-8") as fh:
            expected = fh.read().strip()
    except OSError:
        return False
    return bool(expected) and hmac.compare_digest(presented.strip(), expected)


_ES_FETCH_CACHE: dict = {}


def _eventsource_fetch_js() -> str:
    """hud_next/eventsource_fetch.js, inlined into the page under the CSP nonce (re-read on change)."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hud_next", "eventsource_fetch.js")
    try:
        mtime = os.path.getmtime(path)
        if _ES_FETCH_CACHE.get("m") != mtime:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            _ES_FETCH_CACHE.update(m=mtime, t=text.replace("</script", "<\\/script"))
        return _ES_FETCH_CACHE.get("t", "")
    except OSError:
        return ""


def _replay_gap(since: int, oldest) -> bool:
    """True when a resuming client missed frames that are no longer kept, so it must refetch state."""
    return since >= 0 and oldest is not None and since < oldest - 1


class SubwayHUDServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    max_threads: Optional[int] = None  # None: SUBWAY_HUD_MAX_THREADS, else 128

    def _thread_cap(self):
        cap = getattr(self, "_cap", None)
        if cap is None:
            from hud_server import wire
            limit = self.max_threads if self.max_threads is not None else wire.max_threads_from_env()
            cap = self._cap = wire.ThreadCap(limit)
        return cap

    def process_request(self, request, client_address):
        """Refuse with 503 once `max_threads` requests are running, instead of spawning without bound."""
        cap = self._thread_cap()
        if not cap.try_acquire():
            from hud_server import wire
            with contextlib.suppress(OSError):
                request.sendall(wire.BUSY_RESPONSE)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            cap.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._thread_cap().release()

    def handle_error(self, request, client_address):
        _cls, val, _tb = sys.exc_info()
        # The client went away mid-response (tab closed, reload, Windows' WinError 10053/10054):
        # nothing to report.
        if isinstance(val, (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)
