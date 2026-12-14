"""Short pairing codes (via Subway Tunnel relay) + Same-LAN UDP station discovery.

Two ways to link two stations without copying a 160-char subway://pair URI:
1. Short 6-char pairing code (e.g. ``K7M-4QP``): registered ephemerally on the
   configured relay (POST /v1/pair-code, 5-min TTL, one-time redeem) and
   resolved automatically by POST /api/peer/link.
2. Same-LAN UDP discovery (UDP port 47890): broadcasts public station metadata
   (sid, name, pk, relay, hud_port — never tokens/secrets) every 10s so two
   stations on the same Wi-Fi / VMware bridged network see each other under
   Devices -> Nearby on this network.
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_RELAY_HTTP = "https://subway-tunnel.subway-tunnel.workers.dev"
LAN_UDP_PORT = 47890
LAN_BEACON_INTERVAL_S = 10.0
LAN_PEER_TTL_S = 45.0
SHORT_CODE_RE = re.compile(r"^\s*([A-Za-z0-9]{3})\s*-?\s*([A-Za-z0-9]{3})\s*$")

_LOCK = threading.Lock()
_NEARBY: dict[str, dict[str, Any]] = {}
_STARTED = False
_HUD_PORT = 7890
_SOCK: socket.socket | None = None


def _relay_http_base(relay_url: str = "") -> str:
    raw = str(relay_url or "").strip()
    if not raw:
        try:
            from core import subway_home
            p = os.path.join(subway_home.subway_dir(), "tunnel", "station.json")
            with open(p, "r", encoding="utf-8") as fh:
                info = json.load(fh)
            raw = str((info or {}).get("url") or "").strip()
        except Exception:
            raw = ""
    if not raw:
        return DEFAULT_RELAY_HTTP
    if raw.startswith("wss://"):
        raw = "https://" + raw[6:]
    elif raw.startswith("ws://"):
        raw = "http://" + raw[5:]
    elif not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    return raw.rstrip("/")


def is_short_code(value: str) -> bool:
    return bool(SHORT_CODE_RE.match(str(value or "")))


def normalise_short_code(value: str) -> str:
    m = SHORT_CODE_RE.match(str(value or ""))
    if not m:
        return ""
    return (m.group(1) + m.group(2)).upper()


def register_short_code(relay_url: str, link: str, ttl_s: int = 300) -> str:
    """Register a 6-char pairing code on the relay. Returns 'XXX-XXX' or ''."""
    if not link or not str(link).startswith("subway://pair?"):
        return ""
    base = _relay_http_base(relay_url)
    url = f"{base}/v1/pair-code"
    body = json.dumps({"link": link, "ttl_s": int(ttl_s)}).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "subway-hud"},
    )
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        code = str((data or {}).get("code") or "").strip()
        return code if is_short_code(code) else ""
    except Exception:
        return ""


def resolve_short_code(code: str, relay_url: str = "") -> tuple[str, str]:
    """Redeem a 6-char pairing code on the relay. Returns (link, error)."""
    raw = normalise_short_code(code)
    if not raw:
        return "", "invalid 6-character pairing code"
    base = _relay_http_base(relay_url)
    url = f"{base}/v1/pair-code/{raw}"
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "subway-hud"})
    try:
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        link = str((data or {}).get("link") or "").strip()
        if link.startswith("subway://pair?"):
            return link, ""
        return "", str((data or {}).get("error") or "pairing code did not return a link")
    except urllib.error.HTTPError as exc:
        try:
            err_body = json.loads(exc.read().decode("utf-8", "replace"))
            msg = str(err_body.get("error") or f"HTTP {exc.code}")
        except Exception:
            msg = f"HTTP {exc.code}"
        return "", msg
    except Exception as exc:
        return "", f"could not reach relay: {exc}"


def _self_beacon(hud_port: int) -> dict[str, Any]:
    sid = ""
    pk = ""
    relay = ""
    try:
        from core import subway_home
        p = os.path.join(subway_home.subway_dir(), "tunnel", "station.json")
        with open(p, "r", encoding="utf-8") as fh:
            info = json.load(fh)
        if isinstance(info, dict):
            sid = str(info.get("sid") or "")
            pk = str(info.get("x25519_pub") or "")
            relay = str(info.get("url") or "")
    except Exception:
        pass
    name = socket.gethostname().split(".")[0] or "Subway station"
    return {
        "v": 1,
        "sid": sid,
        "name": name,
        "hud_port": int(hud_port or 7890),
        "relay": relay,
        "pk": pk,
        "os": sys.platform,
    }


def _send_beacon(sock: socket.socket, hud_port: int) -> None:
    try:
        payload = json.dumps(_self_beacon(hud_port), separators=(",", ":")).encode("utf-8")
        sock.sendto(payload, ("255.255.255.255", LAN_UDP_PORT))
    except Exception:
        pass


def _handle_packet(raw: bytes, addr: tuple[str, int], self_sid: str, self_name: str, self_port: int) -> None:
    try:
        msg = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return
    if not isinstance(msg, dict) or msg.get("v") != 1:
        return
    ip = str(addr[0] or "")
    sid = str(msg.get("sid") or "").strip()
    name = str(msg.get("name") or "").strip() or ip
    port = int(msg.get("hud_port") or 7890)
    # Ignore our own broadcasts.
    if self_sid and sid and sid == self_sid:
        return
    if not sid and name == self_name and port == self_port:
        return
    key = sid or f"{ip}:{port}"
    now = time.time()
    with _LOCK:
        _NEARBY[key] = {
            "sid": sid,
            "name": name,
            "ip": ip,
            "hud_port": port,
            "relay": str(msg.get("relay") or ""),
            "pk": str(msg.get("pk") or ""),
            "os": str(msg.get("os") or ""),
            "last_seen": now,
        }


def _beacon_loop(hud_port: int) -> None:
    global _SOCK
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", LAN_UDP_PORT))
        sock.settimeout(1.0)
    except OSError:
        try:
            sock.close()
        except Exception:
            pass
        return
    with _LOCK:
        _SOCK = sock
    last_tx = 0.0
    while True:
        now = time.time()
        if now - last_tx >= LAN_BEACON_INTERVAL_S:
            _send_beacon(sock, hud_port)
            last_tx = now
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        except OSError:
            return
        me = _self_beacon(hud_port)
        _handle_packet(data, addr, me["sid"], me["name"], me["hud_port"])


def start_beacon(hud_port: int = 7890) -> bool:
    """Start the background LAN UDP beacon once per process."""
    global _STARTED, _HUD_PORT
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("_SUBWAY_SANDBOX_INITIALIZED"):
        return False
    with _LOCK:
        if _STARTED:
            return True
        _STARTED = True
        _HUD_PORT = int(hud_port or 7890)
    t = threading.Thread(target=_beacon_loop, args=(_HUD_PORT,), name="subway-lan-beacon", daemon=True)
    t.start()
    return True


def probe_once() -> None:
    with _LOCK:
        sock = _SOCK
        port = _HUD_PORT
    if sock is not None:
        _send_beacon(sock, port)


def nearby_stations() -> list[dict[str, Any]]:
    """Return live unlinked Subway stations heard on the local network."""
    probe_once()
    now = time.time()
    linked_sids: set[str] = set()
    try:
        from network import peers as _peers
        for p in _peers.list_peers() or []:
            s = str((p.get("station") or {}).get("sid") or p.get("sid") or "")
            if s:
                linked_sids.add(s)
    except Exception:
        pass
    out: list[dict[str, Any]] = []
    with _LOCK:
        expired = [k for k, v in _NEARBY.items() if now - float(v.get("last_seen") or 0) > LAN_PEER_TTL_S]
        for k in expired:
            _NEARBY.pop(k, None)
        for v in _NEARBY.values():
            if v.get("sid") and v["sid"] in linked_sids:
                continue
            item = dict(v)
            item["age_s"] = max(0, int(now - float(v.get("last_seen") or now)))
            out.append(item)
    out.sort(key=lambda x: x.get("last_seen", 0), reverse=True)
    return out
