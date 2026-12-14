"""Minimal LSP client for @github/copilot-language-server (stdio).

Used by copilot_inline.py for real inline completions. No sleep/poll loops:
a reader thread frames JSON-RPC messages and responses are delivered through
queue.Queue.get(timeout=...).
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, Optional, Tuple

from system.binary_discovery import node_bin

_SERVER_NAMES = ("copilot-language-server", "copilot-language-server.exe")
_PKG = "@github/copilot-language-server"
_IDLE_TIMEOUT_S = 300.0

_lock = threading.Lock()
_warm: Optional["_LspProcess"] = None
_warm_last_used = 0.0


def _config_dirs() -> list[str]:
    home = os.path.expanduser("~")
    dirs = []
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        dirs.append(os.path.join(xdg, "github-copilot"))
    dirs.append(os.path.join(home, ".config", "github-copilot"))
    dirs.append(os.path.join(home, "Library", "Application Support", "github-copilot"))
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        dirs.append(os.path.join(local, "github-copilot"))
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        dirs.append(os.path.join(appdata, "github-copilot"))
    # de-dup preserving order
    out = []
    seen = set()
    for d in dirs:
        k = os.path.normcase(os.path.normpath(d))
        if k not in seen:
            seen.add(k)
            out.append(d)
    return out


def _old_auth_status() -> Tuple[bool, str]:
    """Check for existing Copilot sign-in files. Never starts sign-in."""
    for d in _config_dirs():
        hosts = os.path.join(d, "hosts.json")
        apps = os.path.join(d, "apps.json")
        for p in (hosts, apps):
            try:
                if os.path.isfile(p) and os.path.getsize(p) > 0:
                    with open(p, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict) and data:
                        return True, f"found {os.path.basename(p)} in {d}"
            except Exception:
                continue
    # Token envs documented/used by Copilot tooling; presence is a weak signal,
    # but we report it only as a hint, not as confirmed sign-in.
    for env in ("COPILOT_GITHUB_TOKEN", "GH_COPILOT_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        if os.environ.get(env, "").strip():
            return True, f"env {env} is set"
    return False, "no github-copilot hosts.json/apps.json found and no Copilot token env set"


def find_server() -> Optional[list[str]]:
    """Return command argv to start the Copilot language server, or None."""
    for name in _SERVER_NAMES:
        p = shutil.which(name)
        if p:
            return [p, "--stdio"]
    # npx-resolvable package: try node <resolved>/dist/language-server.js
    try:
        import importlib.util
        # Try resolving via node's require.resolve through subprocess? Simpler: look in common locations.
    except Exception:
        pass
    # Try npm/npx resolution without installing: check node_modules near cwd and common global locations.
    candidates = []
    # Local node_modules resolution
    for base in (os.getcwd(), os.path.dirname(os.path.abspath(__file__))):
        candidates.append(os.path.join(base, "node_modules", "@github", "copilot-language-server", "dist", "language-server.js"))
    # npx cache / global npm roots are unpredictable; try `npm root -g`
    try:
        r = subprocess.run(["npm", "root", "-g"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            candidates.append(os.path.join(r.stdout.strip(), "@github", "copilot-language-server", "dist", "language-server.js"))
    except Exception:
        pass
    # VS Code Copilot extension bundled server
    candidates.extend(_vscode_extension_servers())
    for c in candidates:
        if c and os.path.isfile(c):
            node = node_bin()
            if node:
                return [node, c, "--stdio"]
    # Last resort: npx --no-install (fails if not installed; no network install)
    npx = shutil.which("npx")
    if npx:
        return [npx, "--no-install", "@github/copilot-language-server", "--stdio"]
    return None


def _vscode_extension_servers() -> list[str]:
    home = os.path.expanduser("~")
    roots = []
    if os.name == "nt":
        for env in ("USERPROFILE", "HOME"):
            h = os.environ.get(env, "").strip()
            if h:
                roots.append(os.path.join(h, ".vscode", "extensions"))
                roots.append(os.path.join(h, ".vscode-insiders", "extensions"))
    elif sys_platform() == "darwin":
        roots.append(os.path.join(home, ".vscode", "extensions"))
        roots.append(os.path.join(home, ".vscode-insiders", "extensions"))
    else:
        roots.append(os.path.join(home, ".vscode", "extensions"))
        roots.append(os.path.join(home, ".vscode-insiders", "extensions"))
    found = []
    for root in roots:
        try:
            for name in os.listdir(root):
                if not name.startswith("github.copilot-"):
                    continue
                # Common layouts
                base = os.path.join(root, name)
                for rel in (
                    os.path.join("dist", "language-server.js"),
                    os.path.join("node_modules", "@github", "copilot-language-server", "dist", "language-server.js"),
                    os.path.join("copilot-language-server", "dist", "language-server.js"),
                ):
                    p = os.path.join(base, rel)
                    if os.path.isfile(p):
                        found.append(p)
        except Exception:
            continue
    # Prefer newest-looking path by mtime
    found.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
    return found


def sys_platform() -> str:
    import sys
    return sys.platform


class _LspProcess:
    def __init__(self, cmd: list[str]):
        self.cmd = cmd
        self.proc: Optional[subprocess.Popen] = None
        self._next_id = 1
        self._responses: Dict[int, queue.Queue] = {}
        self._notifications: "queue.Queue[dict]" = queue.Queue()
        self._lock = threading.Lock()
        self._reader: Optional[threading.Thread] = None
        self._stderr_reader: Optional[threading.Thread] = None
        self._dead = False

    def start(self) -> None:
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(self.cmd, **kwargs)
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self._stderr_reader = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_reader.start()

    def _drain_stderr(self) -> None:
        try:
            if self.proc and self.proc.stderr:
                while self.proc.stderr.read(4096):
                    pass
        except Exception:
            pass

    def _read_loop(self) -> None:
        try:
            stdout = self.proc.stdout if self.proc else None
            if stdout is None:
                return
            while True:
                msg = _read_frame(stdout)
                if msg is None:
                    break
                if "id" in msg and ("result" in msg or "error" in msg) and "method" not in msg:
                    msg_id = msg.get("id")
                    with self._lock:
                        q = self._responses.get(msg_id)
                    if q is not None:
                        q.put(msg)
                else:
                    if "id" in msg and "method" in msg:  # the server waits on its own requests (workspace/configuration first)
                        m, items = msg["method"], (msg.get("params") or {}).get("items") or []
                        self._send({"jsonrpc": "2.0", "id": msg["id"], "result": [None] * len(items) if m == "workspace/configuration" else ({"success": True} if m == "window/showDocument" else None)})
                    self._notifications.put(msg)
        except Exception:
            pass
        finally:
            self._dead = True
            with self._lock:
                for q in self._responses.values():
                    try:
                        q.put({"error": {"message": "lsp process closed"}})
                    except Exception:
                        pass

    def request(self, method: str, params: Any, timeout: float) -> Dict[str, Any]:
        with self._lock:
            msg_id = self._next_id
            self._next_id += 1
            q: "queue.Queue[dict]" = queue.Queue(maxsize=1)
            self._responses[msg_id] = q
        try:
            self._send({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params})
            try:
                return q.get(timeout=timeout)
            except queue.Empty:
                return {"error": {"message": f"timeout waiting for {method}"}}
        finally:
            with self._lock:
                self._responses.pop(msg_id, None)

    def notify(self, method: str, params: Any) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _send(self, obj: Dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin or self._dead:
            raise RuntimeError("lsp process not running")
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        self.proc.stdin.write(header + body)
        self.proc.stdin.flush()

    def shutdown(self) -> None:
        try:
            if not self._dead:
                self.request("shutdown", None, timeout=2.0)
        except Exception:
            pass
        try:
            self.notify("exit", None)
        except Exception:
            pass
        try:
            if self.proc:
                self.proc.stdin.close()  # type: ignore[union-attr]
        except Exception:
            pass
        try:
            if self.proc:
                self.proc.wait(timeout=2.0)
        except Exception:
            try:
                if self.proc:
                    self.proc.kill()
            except Exception:
                pass


def _read_frame(stream) -> Optional[Dict[str, Any]]:
    headers = {}
    while True:
        line = stream.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        if b":" in line:
            k, v = line.decode("ascii", errors="replace").split(":", 1)
            headers[k.strip().lower()] = v.strip()
    length = int(headers.get("content-length", "0") or "0")
    if length <= 0:
        return None
    body = b""
    while len(body) < length:
        chunk = stream.read(length - len(body))
        if not chunk:
            return None
        body += chunk
    try:
        return json.loads(body.decode("utf-8"))
    except Exception:
        return None


def _language_id(filepath: str) -> str:
    ext = os.path.splitext(filepath or "")[1].lower()
    return {
        ".py": "python", ".js": "javascript", ".ts": "typescript", ".tsx": "typescriptreact",
        ".jsx": "javascriptreact", ".go": "go", ".rs": "rust", ".java": "java", ".rb": "ruby",
        ".c": "c", ".cpp": "cpp", ".h": "c", ".hpp": "cpp", ".cs": "csharp", ".php": "php",
        ".sh": "shellscript", ".json": "json", ".yaml": "yaml", ".yml": "yaml", ".md": "markdown",
        ".html": "html", ".css": "css", ".sql": "sql",
    }.get(ext, "plaintext")


def _position_for_prefix(prefix: str) -> Dict[str, int]:
    lines = (prefix or "").split("\n")
    line = max(0, len(lines) - 1)
    char = len(lines[-1]) if lines else 0
    return {"line": line, "character": char}


def _extract_insert_text(result: Any) -> str:
    items = []
    if isinstance(result, dict):
        items = result.get("items") or []
    elif isinstance(result, list):
        items = result
    for it in items:
        if not isinstance(it, dict):
            continue
        ins = it.get("insertText")
        if isinstance(ins, str) and ins:
            return ins
        if isinstance(ins, dict):
            val = ins.get("value")
            if isinstance(val, str) and val:
                return val
        text = it.get("text")
        if isinstance(text, str) and text:
            return text
    return ""


def _first_range(result):
    items = result.get("items") if isinstance(result, dict) else result if isinstance(result, list) else []
    for it in items or []:
        if isinstance(it, dict) and (it.get("insertText") or it.get("text")):
            r = it.get("range")
            return r if isinstance(r, dict) else None
    return None


def _offset(text, pos):
    lines = text.split("\n"); ln = max(0, min(int(pos.get("line", 0)), len(lines) - 1))
    return sum(len(l) + 1 for l in lines[:ln]) + max(0, min(int(pos.get("character", 0)), len(lines[ln])))


def _initialize(lsp: _LspProcess, timeout: float) -> Tuple[bool, str]:
    params = {
        "processId": os.getpid(),
        "clientInfo": {"name": "Subway", "version": "1.0.0"},
        "capabilities": {
            "textDocument": {"inlineCompletion": {"dynamicRegistration": False}},
            "workspace": {"configuration": True},
        },
        "initializationOptions": {
            "editorInfo": {"name": "Subway", "version": "1.0.0"},
            "editorPluginInfo": {"name": "subway-copilot-inline", "version": "1.0.0"},
        },
        "workspaceFolders": None,
    }
    res = lsp.request("initialize", params, timeout=timeout)
    if "error" in res:
        return False, str(res["error"].get("message") or res["error"])
    lsp.notify("initialized", {})
    return True, ""


def complete(prefix: str, suffix: str, filepath: str, timeout: float = 15.0) -> Dict[str, Any]:
    """Return {status,text,method,reason} using the Copilot LSP."""
    ok, reason = auth_status()
    if not ok:
        return {"status": "unavailable", "text": "", "method": "lsp", "reason": f"Copilot not signed in: {reason}"}
    cmd = find_server()
    if not cmd:
        return {"status": "unavailable", "text": "", "method": "lsp", "reason": "Copilot language server not found"}
    lsp = _get_warm(cmd)
    created = False
    if lsp is None:
        lsp = _LspProcess(cmd)
        try:
            lsp.start()
            ok_init, err = _initialize(lsp, timeout=min(timeout, 10.0))
            if not ok_init:
                lsp.shutdown()
                return {"status": "unavailable", "text": "", "method": "lsp", "reason": f"LSP initialize failed: {err}"}
            _set_warm(lsp)
            created = True
        except Exception as e:
            try:
                lsp.shutdown()
            except Exception:
                pass
            return {"status": "unavailable", "text": "", "method": "lsp", "reason": f"LSP start failed: {e}"}
    try:
        return _complete_with_lsp(lsp, prefix, suffix, filepath, timeout)
    except Exception as e:
        _discard_warm(lsp)
        try:
            lsp.shutdown()
        except Exception:
            pass
        return {"status": "unavailable", "text": "", "method": "lsp", "reason": f"LSP request failed: {e}"}


def _complete_with_lsp(lsp: _LspProcess, prefix: str, suffix: str, filepath: str, timeout: float) -> Dict[str, Any]:
    lang = _language_id(filepath)
    uri = "file:///subway-copilot-inline/" + (os.path.basename(filepath) or "fill.py").replace("\\", "/")
    text = (prefix or "") + (suffix or "")
    version = 1
    lsp.notify("textDocument/didOpen", {
        "textDocument": {"uri": uri, "languageId": lang, "version": version, "text": text}
    })
    pos = _position_for_prefix(prefix or "")
    res = lsp.request("textDocument/inlineCompletion", {
        "textDocument": {"uri": uri, "version": version},
        "position": pos,
        "context": {"triggerKind": 2},
    }, timeout=timeout)
    try:
        lsp.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
    except Exception:
        pass
    if "error" in res:
        msg = str(res["error"].get("message") or res["error"])
        return {"status": "unavailable", "text": "", "method": "lsp", "reason": f"inlineCompletion error: {msg}"}
    insert = _extract_insert_text(res.get("result"))
    if insert:
        rng = _first_range(res.get("result"))
        if rng:
            s = _offset(text, rng["start"])
            e = _offset(text, rng["end"])
            replaces = text[s:e]
            replace_from = max(0, len(prefix or "") - s)
            replace_to = max(0, e - len(prefix or ""))
        else:
            replaces = ""
            replace_from = 0
            replace_to = 0
        return {"status": "ok", "text": insert, "method": "lsp", "reason": "", "replaces": replaces, "replace_prefix_chars": replace_from, "replace_suffix_chars": replace_to}
    return {"status": "unavailable", "text": "", "method": "lsp", "reason": "no inline completion returned"}


def _get_warm(cmd: list[str]) -> Optional[_LspProcess]:
    global _warm, _warm_last_used
    with _lock:
        lsp = _warm
        if lsp is None:
            return None
        if lsp._dead or (time.time() - _warm_last_used) > _IDLE_TIMEOUT_S:
            _warm = None
            threading.Thread(target=lsp.shutdown, daemon=True).start()
            return None
        # If command differs, discard
        if lsp.cmd != cmd:
            _warm = None
            threading.Thread(target=lsp.shutdown, daemon=True).start()
            return None
        _warm_last_used = time.time()
        return lsp


def _set_warm(lsp: _LspProcess) -> None:
    global _warm, _warm_last_used
    with _lock:
        old = _warm
        _warm = lsp
        _warm_last_used = time.time()
    if old is not None and old is not lsp:
        threading.Thread(target=old.shutdown, daemon=True).start()


def _discard_warm(lsp: _LspProcess) -> None:
    global _warm
    with _lock:
        if _warm is lsp:
            _warm = None


def _start(timeout: float = 20):
    cmd = find_server()
    if cmd is None:
        return None, "copilot-language-server not installed: npm install -g @github/copilot-language-server"
    lsp = _LspProcess(cmd)
    try:
        lsp.start()
        ok, reason = _initialize(lsp, timeout)
        if not ok:
            try:
                lsp.shutdown()
            except Exception:
                pass
            return None, reason or "initialize failed"
        return lsp, ""
    except Exception as e:
        try:
            lsp.shutdown()
        except Exception:
            pass
        return None, str(e)


def _next_status(lsp: _LspProcess, timeout: float):
    deadline = time.time() + max(0.0, float(timeout))
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            return None
        try:
            msg = lsp._notifications.get(timeout=remaining)
        except queue.Empty:
            return None
        if msg.get("method") == "didChangeStatus":
            params = msg.get("params") or {}
            if not params.get("busy"):
                return params


def status(timeout: float = 20) -> Dict[str, Any]:
    lsp, reason = _start(timeout=timeout)
    if lsp is None:
        return {"ok": False, "kind": "Error", "message": reason, "reason": reason}
    try:
        st = _next_status(lsp, timeout)
        if st is None:
            return {"ok": False, "kind": "Error", "message": "no status received", "reason": "no status received"}
        kind = st.get("kind") or ""
        message = st.get("message") or ""
        return {"ok": kind == "Normal", "kind": kind, "message": message, "reason": message or kind}
    finally:
        try:
            lsp.shutdown()
        except Exception:
            pass


def sign_in(timeout: float = 300, open_browser: bool = True, out=print) -> Dict[str, Any]:
    lsp, reason = _start(timeout=min(20, timeout))
    if lsp is None:
        return {"ok": False, "reason": reason}
    try:
        st = _next_status(lsp, 20)
        if st and st.get("kind") == "Normal":
            return {"ok": True, "already": True}
        r = lsp.request("signIn", {}, 30)
        res = r.get("result") or {}
        if res.get("status") == "AlreadySignedIn":
            return {"ok": True, "already": True, "user": res.get("user")}
        user_code = res.get("userCode") or ""
        uri = res.get("verificationUri") or "https://github.com/login/device"
        out(f"Open {uri} and enter code {user_code}")
        if open_browser:
            try:
                import webbrowser
                webbrowser.open(uri)
            except Exception:
                pass
        cmd = res.get("command") or {}
        if cmd.get("command"):
            lsp.request(
                "workspace/executeCommand",
                {"command": cmd.get("command"), "arguments": cmd.get("arguments") or []},
                timeout=timeout,
            )
        st = _next_status(lsp, 30)
        if st and st.get("kind") == "Normal":
            return {"ok": True, "kind": st.get("kind"), "reason": st.get("message") or ""}
        return {
            "ok": False,
            "kind": (st or {}).get("kind"),
            "reason": (st or {}).get("message") or (st or {}).get("kind") or "no status",
        }
    finally:
        try:
            lsp.shutdown()
        except Exception:
            pass


def sign_out() -> Dict[str, Any]:
    lsp, reason = _start(timeout=20)
    if lsp is None:
        return {"ok": False, "reason": reason}
    try:
        lsp.request("signOut", {}, 30)
        return {"ok": True}
    finally:
        try:
            lsp.shutdown()
        except Exception:
            pass


def auth_status() -> Tuple[bool, str]:
    """Check Copilot auth via LSP when available, else fallback to file check."""
    if find_server() is not None:
        st = status(15)
        return bool(st.get("ok")), st.get("message") or st.get("kind") or st.get("reason") or ""
    return _old_auth_status()
