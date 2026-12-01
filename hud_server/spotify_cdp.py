"""Drive Spotify through its own player API over CDP -- no window, no focus theft.

Standard library only.  Spotify's web player exposes a React fiber tree whose
player controller is reachable from the xpui page; Chrome DevTools Protocol on
127.0.0.1:9229 lets us call it without activating Spotify.
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time
from typing import Any, Dict, Optional
from urllib.parse import urlparse
from urllib.request import urlopen

CDP_HOST = "127.0.0.1"
CDP_PORT = 9229
VERSION_URL = "http://127.0.0.1:9229/json/version"
LIST_URL = "http://127.0.0.1:9229/json/list"
URI_RE = re.compile(r"^spotify:(track|album|playlist|artist|episode):[A-Za-z0-9]{22}$")

# Proven React-fiber walk.  Sets window.__pl to the live player controller.
_PLAYER_INIT_JS = r'''(() => { const el = document.getElementById("main") || document.body.firstElementChild; const k = Object.keys(el).find(k => k.startsWith("__reactContainer")); let f = el[k]; if (f && f.stateNode && f.stateNode.current) f = f.stateNode.current; const has = o => { try { return o && typeof o === "object" && typeof o.addToQueue === "function" && typeof o.play === "function"; } catch(e){return false} }; const vs = new Set(); let hit = null; const scan = (o, depth) => { if (hit || !o || typeof o !== "object" || vs.has(o) || depth > 3) return; vs.add(o); if (has(o)) { hit = o; return; } let ks; try { ks = Object.keys(o).slice(0, 60); } catch(e) { return; } for (const kk of ks) { if (kk === "_owner" || kk === "children" || kk.startsWith("__react")) continue; let v; try { v = o[kk]; } catch(e){continue} scan(v, depth+1); } }; const seen = new Set(); const stack = [f]; let n = 0; while (stack.length && n < 30000 && !hit) { const x = stack.pop(); if (!x || seen.has(x)) continue; seen.add(x); n++; scan(x.memoizedProps, 0); let d = x.dependencies && x.dependencies.firstContext; while (d) { scan(d.memoizedValue, 0); d = d.next; } stack.push(x.child, x.sibling); } window.__pl = hit; return !!hit; })()'''

STATE_JS = ('(async()=>{const s=await __pl.getState(); return {paused:s.isPaused, '
            'name:s.item&&s.item.name, artist:s.item&&s.item.artists&&s.item.artists[0].name}})()')
QUEUE_LIST_JS = '(async()=>{const q=await __pl.getQueue(); return (q.queued||[]).slice(0,10).map(t=>t.name)})()'


def valid_uri(uri: Any) -> bool:
    """Only allow canonical spotify:<type>:<22-char id> URIs into generated JS."""
    return isinstance(uri, str) and bool(URI_RE.match(uri.strip()))


class WSClient:
    """Minimal RFC6455 client: handshake, one masked text frame, reply frames."""

    def __init__(self, url: str, timeout: float = 5.0):
        parsed = urlparse(url)
        host = parsed.hostname or CDP_HOST
        port = parsed.port or 80
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self._buf = bytearray()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        request = (
            "GET " + path + " HTTP/1.1\r\n"
            "Host: " + host + ":" + str(port) + "\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: " + key + "\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        try:
            self.sock.sendall(request.encode("ascii"))
            header = bytearray()
            while b"\r\n\r\n" not in header:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise ConnectionError("CDP handshake closed early")
                header += chunk
            head, _, rest = bytes(header).partition(b"\r\n\r\n")
            status = head.split(b"\r\n", 1)[0]
            if b" 101 " not in status:
                raise RuntimeError("CDP upgrade failed: " + status.decode("latin-1", "replace"))
            self._buf += rest
        except Exception:
            self.sock.close()
            raise

    def _read(self, count: int) -> bytes:
        while len(self._buf) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("CDP socket closed")
            self._buf += chunk
        data = bytes(self._buf[:count])
        del self._buf[:count]
        return data

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        length = len(payload)
        mask = os.urandom(4)
        frame = bytearray([0x81])  # FIN + text opcode
        if length < 126:
            frame.append(0x80 | length)
        elif length < 65536:
            frame.append(0x80 | 126)
            frame += struct.pack("!H", length)
        else:
            frame.append(0x80 | 127)
            frame += struct.pack("!Q", length)
        frame += mask
        frame += bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        self.sock.sendall(bytes(frame))

    def recv_text(self) -> str:
        """Read frames until a text frame arrives (control frames are skipped)."""
        while True:
            first, second = self._read(2)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read(8))[0]
            mask = self._read(4) if masked else b""
            data = self._read(length)
            if masked:
                data = bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))
            if opcode == 0x8:
                raise ConnectionError("CDP socket closed by peer")
            if opcode == 0x9:  # ping: reply with pong
                self.sock.sendall(b"\x8a\x80" + os.urandom(4))
                continue
            if opcode in (0x1, 0x0):
                return data.decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


def _http_json(url: str, timeout: float) -> Any:
    with urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def _port_ready() -> bool:
    try:
        return _http_json(VERSION_URL, timeout=1.0) is not None
    except Exception:
        return False


def _spotify_running() -> bool:
    try:
        if sys.platform == "darwin":
            proc = subprocess.run(["pgrep", "-x", "Spotify"], capture_output=True,
                                  text=True, timeout=5)
            return proc.returncode == 0
        if os.name == "nt":
            proc = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Spotify.exe"],
                                  capture_output=True, text=True, timeout=5)
            return "Spotify.exe" in (proc.stdout or "")
    except Exception:
        return False
    return False


def _spotify_exe() -> str:
    if sys.platform not in ("darwin", "win32"):
        import shutil
        return shutil.which("spotify") or ""
    candidates = []
    appdata = os.environ.get("APPDATA") or ""
    if appdata:
        candidates.append(os.path.join(appdata, "Spotify", "Spotify.exe"))
    local = os.environ.get("LOCALAPPDATA") or ""
    if local:
        candidates.append(os.path.join(local, "Microsoft", "WindowsApps", "Spotify.exe"))
        candidates.append(os.path.join(local, "Spotify", "Spotify.exe"))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return ""


def _quit_spotify() -> Dict[str, Any]:
    try:
        if sys.platform == "darwin":
            subprocess.run(["osascript", "-e", 'tell application "Spotify" to quit'],
                           capture_output=True, text=True, timeout=10)
        elif os.name == "nt":
            subprocess.run(["taskkill", "/IM", "Spotify.exe"],
                           capture_output=True, text=True, timeout=10)
    except Exception as exc:
        return {"ok": False, "error": "spotify_quit_failed: " + str(exc)}
    return {"ok": True}


def _launch_hidden() -> Dict[str, Any]:
    try:
        if sys.platform == "darwin":
            subprocess.run(["open", "-g", "-j", "-a", "Spotify", "--args",
                            "--remote-debugging-port=" + str(CDP_PORT)],
                           capture_output=True, text=True, timeout=15)
        elif sys.platform == "win32":
            exe = _spotify_exe()
            if not exe:
                return {"ok": False, "error": "spotify_exe_not_found",
                        "hint": "Spotify.exe was not found in APPDATA or WindowsApps."}
            flags = {}
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                flags["creationflags"] = subprocess.CREATE_NO_WINDOW
            subprocess.Popen([exe, "--remote-debugging-port=" + str(CDP_PORT), "--minimized"], **flags)
        else:
            import shutil
            exe = shutil.which("spotify")
            if exe:
                subprocess.Popen(
                    [exe, "--remote-debugging-port=" + str(CDP_PORT)],
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                xdg = shutil.which("xdg-open")
                if xdg:
                    subprocess.Popen(
                        [xdg, "spotify:"],
                        start_new_session=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    return {"ok": False, "error": "spotify_exe_not_found",
                            "hint": "Spotify was not found in PATH."}
    except Exception as exc:
        return {"ok": False, "error": "spotify_launch_failed: " + str(exc)}
    return {"ok": True, "launched": True}


def ensure_port(restart: bool = False) -> Dict[str, Any]:
    """Make sure the CDP port is live, launching Spotify hidden only if needed."""
    if _port_ready():
        return {"ok": True, "ready": True}

    running = _spotify_running()
    if running and not restart:
        return {
            "ok": False,
            "error": "spotify_restart_needed",
            "hint": ("Spotify is already running without the debug port. Quit it and retry, "
                     "or pass restart=true to let app_action quit and relaunch it hidden."),
        }

    if running:
        quit_result = _quit_spotify()
        if not quit_result.get("ok"):
            return quit_result
    launch_result = _launch_hidden()
    if not launch_result.get("ok"):
        return launch_result

    # One-off bounded startup wait (not background polling).
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if _port_ready():
            return {"ok": True, "ready": True}
        time.sleep(0.5)
    return {"ok": False, "error": "spotify_port_timeout",
            "hint": "Spotify did not open the debug port within 10 seconds."}


def evaluate(expression: str, timeout: float = 10.0) -> Dict[str, Any]:
    """Evaluate JavaScript in Spotify's xpui page and return the CDP value."""
    try:
        targets = _http_json(LIST_URL, timeout=2.0)
    except Exception as exc:
        return {"ok": False, "error": "spotify_cdp_list_failed: " + str(exc)}

    page: Optional[Dict[str, Any]] = None
    if isinstance(targets, list):
        for target in targets:
            if not isinstance(target, dict):
                continue
            if "xpui" in str(target.get("url") or "") and target.get("webSocketDebuggerUrl"):
                page = target
                break
    if page is None:
        return {"ok": False, "error": "spotify_xpui_target_not_found",
                "hint": "Open a Spotify page once so the xpui target appears in /json/list."}

    script = ('if (typeof window.__pl === "undefined") { ' + _PLAYER_INIT_JS + ' }\n'
              + '(' + expression + ')')
    message = {
        "id": 1,
        "method": "Runtime.evaluate",
        "params": {
            "expression": script,
            "awaitPromise": True,
            "returnByValue": True,
        },
    }
    ws: Optional[WSClient] = None
    try:
        ws = WSClient(page["webSocketDebuggerUrl"], timeout=timeout)
        ws.send_text(json.dumps(message))
        reply: Dict[str, Any] = {}
        while True:
            reply = json.loads(ws.recv_text())
            if reply.get("id") == 1:
                break
        if "error" in reply:
            return {"ok": False, "error": str((reply["error"] or {}).get("message") or reply["error"])}
        result = reply.get("result") or {}
        if result.get("exceptionDetails"):
            detail = result["exceptionDetails"]
            text = detail.get("text") or ((detail.get("exception") or {}).get("description")) or "JavaScript exception"
            return {"ok": False, "error": str(text)}
        value = (result.get("result") or {}).get("value")
        return {"ok": True, "value": value}
    except Exception as exc:
        return {"ok": False, "error": "spotify_cdp_eval_failed: " + str(exc)}
    finally:
        if ws is not None:
            ws.close()


def activate() -> Dict[str, Any]:
    """Foreground only: deliberately bring Spotify to the front."""
    try:
        if sys.platform == "darwin":
            subprocess.run(["open", "-a", "Spotify"], capture_output=True, text=True, timeout=10)
        elif sys.platform == "win32":
            exe = _spotify_exe()
            if not exe:
                return {"ok": False, "error": "spotify_exe_not_found"}
            subprocess.Popen([exe])
        else:
            import shutil
            exe = shutil.which("spotify")
            if exe:
                subprocess.Popen(
                    [exe],
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                xdg = shutil.which("xdg-open")
                if xdg:
                    subprocess.Popen(
                        [xdg, "spotify:"],
                        start_new_session=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    return {"ok": False, "error": "spotify_exe_not_found"}
    except Exception as exc:
        return {"ok": False, "error": "spotify_activate_failed: " + str(exc)}
    return {"ok": True, "activated": True}


def perform(action: str, uri: str = "", restart: bool = False,
            foreground: bool = False) -> Dict[str, Any]:
    """Run a Spotify player action without showing Spotify (unless foreground)."""
    if action in ("play_uri", "queue") and not valid_uri(uri):
        return {"ok": False, "error": "invalid_spotify_uri",
                "hint": "Use spotify:track:<22 id>, spotify:album:<22 id>, etc."}

    ready = ensure_port(restart=restart)
    if not ready.get("ok"):
        return ready

    safe = (uri or "").strip()
    expressions = {
        "play_uri": '__pl.play({uri:"' + safe + '"},{featureIdentifier:"queue"})',
        "queue": '__pl.addToQueue([{uri:"' + safe + '"}])',
        "pause": "__pl.pause()",
        "resume": "__pl.resume()",
        "next": "__pl.skipToNext()",
        "previous": "__pl.skipToPrevious()",
        "now_playing": STATE_JS,
        "queue_list": QUEUE_LIST_JS,
    }
    expression = expressions.get(action)
    if expression is None:
        return {"ok": False, "error": "unsupported_spotify_action: " + str(action)}

    result = evaluate(expression)
    if result.get("ok") and action == "play_uri" and foreground:
        activated = activate()
        if not activated.get("ok"):
            result["warning"] = activated.get("error")
    return result
