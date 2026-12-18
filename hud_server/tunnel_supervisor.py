"""Keeps the Subway Tunnel connector (bin/subway-tunnel.mjs) running beside the HUD.

Starts once the tunnel is set up (station.json has a relay url) and node is on PATH. Restarts the
connector when it exits, backing off 5s doubling to 60s. If another connector for this Mac is
already running (say, `subway tunnel` in a terminal), it waits and takes over only when that one stops,
so two connectors never knock each other off the relay.

Off with config.json `"tunnel_autostart": false`, or SUBWAY_NO_TUNNEL=1. Never runs inside workers.
Output goes to <subway_dir>/tunnel/connector.log (the connector logs no payloads or headers).
"""
import json
import os
import shutil
import signal
import sys
import socket
import subprocess
import threading
import time
from typing import Callable, List, Optional

from core import subway_home
from system.binary_discovery import node_bin

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(_REPO, "bin", "subway-tunnel.mjs")

_started = False
_lock = threading.Lock()
_proc: Optional[subprocess.Popen] = None


# Windows: the connector and its PowerShell process scan must never open a console window
# (each restart or scan used to pop a Windows Terminal window). 0 elsewhere.
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _tunnel_dir() -> str:
    return os.path.join(subway_home.subway_dir(), "tunnel")


def relay_url() -> str:
    try:
        with open(os.path.join(_tunnel_dir(), "station.json"), "r", encoding="utf-8") as fh:
            return str(json.load(fh).get("url") or "").strip()
    except (OSError, ValueError, AttributeError):
        return ""


def enabled(cfg: dict) -> bool:
    if os.environ.get("SUBWAY_WORKER") or os.environ.get("SUBWAY_NO_TUNNEL"):
        return False
    v = (cfg or {}).get("tunnel_autostart", True)
    return not (v is False or str(v).lower() in ("false", "off", "0", "no"))


def _find_tunnel_pids() -> List[tuple]:
    """Cross-platform scan for running tunnel connectors: list of (pid, cmdline) pairs.
    Own connector is skipped. POSIX uses pgrep; Windows uses psutil (PowerShell fallback)."""
    mine = _proc.pid if _proc and _proc.poll() is None else None
    pairs: List[tuple] = []
    if sys.platform == "win32":
        try:
            import psutil  # type: ignore

            for p in psutil.process_iter(["pid", "cmdline"]):
                try:
                    cmdline = " ".join(p.info.get("cmdline") or [])
                    if "subway-tunnel.mjs" in cmdline and p.info["pid"] != mine:
                        pairs.append((int(p.info["pid"]), cmdline))
                except (psutil.Error, OSError, TypeError, ValueError):
                    continue
        except ImportError:
            try:
                out = subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     "Get-CimInstance Win32_Process | "
                     "Where-Object { $_.CommandLine -like '*subway-tunnel.mjs*' } | "
                     "Select-Object -ExpandProperty CommandLine"],
                    capture_output=True, text=True, timeout=10, creationflags=_NO_WINDOW).stdout
            except (OSError, subprocess.SubprocessError):
                return []
            for line in out.splitlines():
                cmd = line.strip()
                if cmd and "subway-tunnel.mjs" in cmd:
                    pairs.append((-1, cmd))
            return pairs
    else:
        try:
            out = subprocess.run(["pgrep", "-fl", "subway-tunnel.mjs"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        for line in out.splitlines():
            pid, _, cmd = line.strip().partition(" ")
            if pid.isdigit() and int(pid) != mine:
                pairs.append((int(pid), cmd))
    return pairs


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        # os.kill(pid, 0) terminates the process on Windows; ask OpenProcess instead.
        try:
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        except (OSError, AttributeError):
            return False
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def recorded_connector() -> Optional[dict]:
    """The live connector named in <subway_dir>/tunnel/connector.json, if it isn't ours.
    The relay keys connectors by station identity, so any live one for this SUBWAY_DIR counts,
    whatever HUD port it forwards to."""
    try:
        with open(os.path.join(_tunnel_dir(), "connector.json"), "r", encoding="utf-8") as fh:
            rec = json.load(fh)
        pid = int(rec.get("pid") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    mine = _proc.pid if _proc and _proc.poll() is None else None
    if pid == mine or not _pid_alive(pid):
        return None
    beat = rec.get("beat")
    if beat is not None:
        # The connector rewrites `beat` every 20s; a stale beat means the pid was
        # recycled (Windows reuses pids fast) or the connector hung. Same 60s
        # freshness window the connector itself uses in bin/subway-tunnel.mjs.
        try:
            if time.time() * 1000 - float(beat) > 60_000:
                return None
        except (TypeError, ValueError):
            pass
    return rec


def other_connector_running(port: int = 7890) -> bool:
    """A connector for this station that this supervisor didn't start (e.g. `subway tunnel` in a terminal).
    Connectors of other stations on this machine (another SUBWAY_DIR and port) don't count."""
    if recorded_connector():
        return True
    for _, cmd in _find_tunnel_pids():
        parts = cmd.split()
        their = int(parts[parts.index("--port") + 1]) if "--port" in parts[:-1] and parts[parts.index("--port") + 1].isdigit() else 7890
        if their == port:
            return True
    return False


def start(port: int, cfg: dict, log: Callable[[str], None]) -> bool:
    """Start the supervisor thread once per process. Returns True if it started."""
    global _started
    with _lock:
        if _started or not enabled(cfg):
            return False
        node = node_bin()
        if not node or not os.path.exists(SCRIPT) or not relay_url():
            return False
        _started = True
    threading.Thread(target=_loop, args=(node, port, log), daemon=True, name="subway-tunnel").start()
    return True


def default_relay_wss() -> str:
    from network.lan_discovery import DEFAULT_RELAY_HTTP

    return "wss://" + DEFAULT_RELAY_HTTP.split("://", 1)[1]


def setup(port: int, cfg: dict, log: Callable[[str], None], url: str = "") -> dict:
    """Put this station on the tunnel from the HUD (the Start tunnel button): write the identity with
    the relay url if there is none yet, then start the connector, or wake it if it's already supervised.
    Returns {"ok": True, "sid", "url", "running"} or {"ok": False, "error": plain words}."""
    node = node_bin()
    if not node:
        return {"ok": False, "error": "Node.js isn't installed or isn't on PATH. Install Node 18 or newer, then try again."}
    if not os.path.exists(SCRIPT):
        return {"ok": False, "error": "The tunnel connector is missing from this install (bin/subway-tunnel.mjs). Reinstall Subway."}
    want = (url or relay_url() or default_relay_wss()).strip().rstrip("/")
    if not want.startswith(("wss://", "ws://")):
        return {"ok": False, "error": "The relay url must start with wss://."}
    info: dict = {}
    if relay_url() != want:
        try:
            r = subprocess.run([node, SCRIPT, "--identity", "--url", want], capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as e:
            return {"ok": False, "error": f"Couldn't run the tunnel connector: {e}"}
        if r.returncode != 0:
            tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or ["no output"]
            return {"ok": False, "error": f"Setting up the tunnel identity failed: {tail[0][:300]}"}
        try:
            info = json.loads((r.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            info = {}
        log(f"Subway Tunnel: identity set up for {want}")
    try:
        with open(os.path.join(_tunnel_dir(), "station.json"), "r", encoding="utf-8") as fh:
            info = json.load(fh) or info
    except (OSError, ValueError):
        pass
    if not enabled(cfg):
        return {"ok": False, "sid": info.get("sid"), "url": want,
                "error": "The tunnel is set up, but tunnel_autostart is off in config.json (or SUBWAY_NO_TUNNEL is set), "
                         "so the HUD won't run the connector. Turn it on, or run `subway tunnel`."}
    if not start(port, cfg, log):
        wake()
    return {"ok": True, "sid": info.get("sid"), "url": want, "running": bool(recorded_connector()) or bool(_proc and _proc.poll() is None)}


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
            return True
    except OSError:
        return False


def reap_orphans(port: int = 7890) -> List[int]:
    """Stop connectors whose HUD port no longer listens: leftovers of HUDs that exited."""
    killed: List[int] = []
    for pid, cmd in _find_tunnel_pids():
        if pid < 0:
            continue
        parts = cmd.split()
        their = int(parts[parts.index("--port") + 1]) if "--port" in parts[:-1] and parts[parts.index("--port") + 1].isdigit() else 7890
        if their != port and not _port_open(their):
            try:
                os.kill(int(pid), signal.SIGTERM)
                killed.append(int(pid))
            except OSError:
                pass
    return killed


_wake = threading.Event()


def wake() -> None:
    _wake.set()


def _loop(node: str, port: int, log: Callable[[str], None]) -> None:
    global _proc
    delay = 5.0
    while True:
        url = relay_url()
        if not url:
            _wake.wait(timeout=30)
            _wake.clear()
            continue
        gone = reap_orphans(port)
        if gone:
            log(f"Subway Tunnel: stopped {len(gone)} orphaned connector(s): {gone}")
        if other_connector_running(port):
            _wake.wait(timeout=30)
            _wake.clear()
            continue
        os.makedirs(_tunnel_dir(), mode=0o700, exist_ok=True)
        began = time.time()
        try:
            with open(os.path.join(_tunnel_dir(), "connector.log"), "ab") as out:
                _proc = subprocess.Popen([node, SCRIPT, "--url", url, "--port", str(port), "--exit-with-parent"],
                                         stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                         creationflags=_NO_WINDOW)
                log(f"Subway Tunnel connector started (pid {_proc.pid})")
                code = _proc.wait()
        except OSError as e:
            code = f"error: {e}"
        log(f"Subway Tunnel connector exited ({code}); restarting")
        delay = 5.0 if time.time() - began > 60 else min(delay * 2, 60.0)
        _wake.wait(timeout=delay)
        _wake.clear()
