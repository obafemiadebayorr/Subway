"""Provider sign-in flows, modelled on the MCP sign-in (mcp/connect_api.py).

Two kinds of flow, declared per catalog entry as ``login_flow``:

- ``device_code`` / ``paste_code``: spawn the CLI's login command with pipes,
  scrape the authorize URL (and one-time code for device flows) from its
  output, and report ``waiting`` until the process exits and the provider's
  ``auth_paths`` show a credential. ``paste_code`` flows take the code the
  user copies from the provider's page via ``submit_code``.
- ``terminal`` (or a plain ``login_command`` with no flow): open the command
  in a new terminal window — for TUIs that demand an interactive terminal.

Nothing here ever returns credential material; state is URL/code/process
metadata only.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from providers.setup import load_catalog

_URL_RE = re.compile(r"https?://[^\s\x1b\[\]()\"'<>]+")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
# One-time codes look like XXXX-XXXXX / XXXX-XXXX-XXXX (uppercase, digits).
_CODE_RE = re.compile(r"\b[A-Z0-9]{4,6}(?:-[A-Z0-9]{4,6}){1,2}\b")
_FLOW_TIMEOUT = 900.0  # 15 minutes, same ballpark as the MCP connect timeout
_PROBE_TIMEOUT = 6.0  # grace period to find an authorize URL before TTY fallback

_sessions: dict[str, dict[str, Any]] = {}
_lock = threading.RLock()

# Extra PATH entries the GUI-launched server may not have (nvm, Homebrew,
# user-local bins). The spawned CLI gets the same login-shell PATH a terminal
# would, so npm/brew installs resolve.
_PATH_EXPORT = (
    'export PATH="$HOME/.gemini/bin:$HOME/.antigravity/bin:$HOME/.local/bin:$HOME/.opencode/bin:$HOME/.vibe/bin:/opt/homebrew/bin:/usr/local/bin:'
    '$HOME/.volta/bin:$HOME/.asdf/shims:$PATH"\n'
    'for d in "$HOME"/.nvm/versions/node/*/bin; do PATH="$d:$PATH"; done\n'
)

_LINUX_TERMINALS = (
    ("gnome-terminal", lambda s: ["--", "bash", s]),
    ("konsole", lambda s: ["-e", "bash", s]),
    ("xfce4-terminal", lambda s: ["-e", f"bash {s}"]),
    ("xterm", lambda s: ["-e", "bash", s]),
    ("alacritty", lambda s: ["-e", "bash", s]),
    ("wezterm", lambda s: ["start", "--", "bash", s]),
    ("kitty", lambda s: ["bash", s]),
)


def _entry_for(key: str) -> dict[str, Any] | None:
    return next((e for e in load_catalog() if str(e.get("key") or "") == key), None)


def login_command(key: str) -> list[str]:
    """Argv for the provider's sign-in flow; [] when the catalog has none.

    Only an explicit ``login_command``/``login_flow`` counts — falling back
    to the bare binary would launch the agent TUI (or worse, a server like
    ``ollama``) for providers whose sign-in is unknown.
    """
    entry = _entry_for(str(key or ""))
    if entry is None:
        return []
    flow = entry.get("login_flow")
    if isinstance(flow, dict):
        argv = flow.get("argv")
        if isinstance(argv, list) and argv:
            return [str(a) for a in argv]
    argv = entry.get("login_command")
    if isinstance(argv, list) and argv:
        return [str(a) for a in argv]
    return []


def _flow_type(key: str) -> str:
    entry = _entry_for(str(key or ""))
    flow = (entry or {}).get("login_flow")
    if isinstance(flow, dict):
        kind = str(flow.get("type") or "")
        if kind in ("device_code", "paste_code", "terminal"):
            return kind
    return "terminal" if login_command(key) else ""


def _augmented_environ() -> dict[str, str]:
    env = dict(os.environ)
    extra = [os.path.expanduser(p) for p in (
        "~/.gemini/bin", "~/.antigravity/bin", "~/.local/bin",
        "~/.opencode/bin", "~/.vibe/bin", "/opt/homebrew/bin", "/usr/local/bin",
        "~/.volta/bin", "~/.asdf/shims")]
    extra += sorted(str(p) for p in Path.home().glob(".nvm/versions/node/*/bin"))
    env["PATH"] = ":".join(extra + [env.get("PATH", "")])
    return env


def _resolve_argv(argv: list[str], which: Callable[[str], str | None]) -> list[str]:
    """Absolute path for argv[0] when findable; the bare name otherwise."""
    head = argv[0]
    if "/" in head or "\\" in head:
        return argv
    found = which(head) or shutil.which(head, path=_augmented_environ().get("PATH"))
    return [found or head, *argv[1:]]


def _signed_in_now(key: str) -> bool | None:
    try:
        from providers import status as provider_status
        entry = _entry_for(key) or {}
        # Relative auth_paths (e.g. Vibe's auth_mechanism.json) live under the provider's catalog homes.
        paths = provider_status._resolve_auth_paths(entry.get("auth_paths"), homes=entry.get("homes"))
        return provider_status._signed_in(paths)
    except Exception:
        return None


def _public(sess: dict[str, Any]) -> dict[str, Any]:
    return {k: sess.get(k) for k in (
        "key", "state", "flow", "authorize_url", "user_code", "needs_code",
        "error", "started", "shown")}


def _finish(sess: dict[str, Any]) -> None:
    """Process exited: mark done when credentials appeared (or keychain provider exited 0), else error."""
    signed = _signed_in_now(str(sess.get("key") or ""))
    proc = sess.get("proc")
    rc = proc.poll() if proc is not None else None
    if signed is True or (signed is None and rc == 0):
        sess["state"] = "done"
    elif sess.get("state") != "cancelled":
        sess["state"] = "error"
        sess["error"] = sess.get("error") or "Sign-in ended without credentials."


def _watch(sess: dict[str, Any]) -> None:
    proc = sess.get("proc")
    try:
        if proc is not None:
            proc.wait(timeout=_FLOW_TIMEOUT)
    except Exception:
        pass
    try:
        if proc is not None and proc.poll() is None:
            proc.kill()
    except Exception:
        pass
    _finish(sess)


def _scrape(sess: dict[str, Any], text: str) -> None:
    """Pull authorize URL / one-time code out of CLI output."""
    text = _ANSI_RE.sub("", text)
    if sess.get("authorize_url") is None:
        m = _URL_RE.search(text)
        if m:
            sess["authorize_url"] = m.group(0).rstrip(".,;)")
    if sess.get("flow") in ("device_code", "browser", "terminal") and not sess.get("user_code"):
        # Codes sit on their own line near 'code'; skip lines that are URLs.
        for line in text.splitlines():
            if "http" in line:
                continue
            if "code" not in line.lower():
                continue
            m = _CODE_RE.search(line)
            if m:
                sess["user_code"] = m.group(0)
                break
        if not sess.get("user_code"):
            for line in text.splitlines():
                if "http" in line:
                    continue
                m = _CODE_RE.search(line.strip())
                if m:
                    sess["user_code"] = m.group(0)
                    break


def _reader(sess: dict[str, Any]) -> None:
    proc = sess.get("proc")
    stream = getattr(proc, "stdout", None)
    if stream is None:
        return
    try:
        for raw in stream:
            try:
                text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            except Exception:
                continue
            _scrape(sess, text)
            if (sess.get("state") in ("starting", "waiting")
                    and sess.get("authorize_url")
                    and (sess.get("flow") != "device_code" or sess.get("user_code"))):
                sess["state"] = "waiting"
    except Exception:
        pass


def start_login(key: str, *, which: Callable[[str], str | None] = shutil.which,
                popen: Callable[..., Any] = subprocess.Popen) -> tuple[int, dict[str, Any]]:
    """Begin a provider sign-in. Returns (http_status, body)."""
    name = str(key or "")
    entry = _entry_for(name)
    if entry is None:
        return 400, {"error": "unknown provider"}
    argv = login_command(name)
    if not argv:
        return 400, {"error": f"{entry.get('name') or name} has no sign-in command"}
    flow = _flow_type(name)

    with _lock:
        old = _sessions.pop(name, None)
    if old:
        _cancel(old)

    cmd = _resolve_argv(argv, which)
    sess = _spawn_session(name, cmd, flow, popen)
    if sess is None:
        return 500, {"error": "Could not start sign-in.", "shown": shlex.join(cmd)}

    if flow == "terminal":
        # Browser-first: many "run once to sign in" CLIs still print an
        # authorize URL before going interactive. Give the headless spawn a
        # few seconds to surface one; only then fall back to a terminal.
        deadline = time.time() + _PROBE_TIMEOUT
        while time.time() < deadline:
            if sess.get("authorize_url"):
                sess["flow"] = "browser"
                with _lock:
                    _sessions[name] = sess
                return 200, {"ok": True, **_public(sess)}
            try:
                if sess.get("proc") is not None and sess["proc"].poll() is not None:
                    break
            except Exception:
                break
            time.sleep(0.1)
        _cancel(sess)
        with _lock:
            _sessions.pop(name, None)
        ok, message = _launch_terminal(argv, system=sys.platform, which=which, popen=popen)
        return (200 if ok else 500), {
            "ok": ok, "message": message, "state": "launched" if ok else "error",
            "command": argv, "shown": shlex.join(argv),
            "login": str(entry.get("login") or ""),
        }

    with _lock:
        _sessions[name] = sess
    return 200, {"ok": True, **_public(sess)}


def _spawn_session(name: str, cmd: list[str], flow: str,
                   popen: Callable[..., Any]) -> dict[str, Any] | None:
    sess = {
        "key": name, "flow": flow, "argv": cmd, "shown": shlex.join(cmd),
        "proc": None, "state": "starting", "authorize_url": None,
        "user_code": None, "needs_code": flow == "paste_code",
        "error": "", "started": time.time(),
    }
    try:
        proc = popen(
            cmd,
            stdin=subprocess.PIPE if flow == "paste_code" else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=_augmented_environ(), text=False,
        )
    except Exception:
        return None
    sess["proc"] = proc
    threading.Thread(target=_reader, args=(sess,), daemon=True).start()
    threading.Thread(target=_watch, args=(sess,), daemon=True).start()
    return sess


def _cancel(sess: dict[str, Any]) -> None:
    sess["state"] = "cancelled"
    proc = sess.get("proc")
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass


def submit_code(key: str, code: str) -> tuple[int, dict[str, Any]]:
    """Feed the pasted code into a waiting paste_code session."""
    name = str(key or "")
    with _lock:
        sess = _sessions.get(name)
    if not sess or sess.get("flow") != "paste_code":
        return 404, {"error": "no paste-code sign-in in progress"}
    if sess.get("state") in ("done", "error", "cancelled"):
        return 409, {"error": f"sign-in already {sess.get('state')}"}
    proc = sess.get("proc")
    stdin = getattr(proc, "stdin", None)
    if proc is None or proc.poll() is not None or stdin is None:
        return 409, {"error": "sign-in process is gone"}
    try:
        stdin.write((str(code).strip() + "\n").encode("utf-8"))
        stdin.flush()
    except Exception as exc:
        return 500, {"error": f"Could not deliver code: {exc}"}
    return 200, {"ok": True, **_public(sess)}


def login_status(key: str) -> tuple[int, dict[str, Any]]:
    """Poll a session: waiting/done/error plus the public fields."""
    name = str(key or "")
    with _lock:
        sess = _sessions.get(name)
    if not sess:
        return 404, {"error": "no sign-in in progress"}
    return 200, _public(sess)


def cancel_login(key: str) -> tuple[int, dict[str, Any]]:
    name = str(key or "")
    with _lock:
        sess = _sessions.pop(name, None)
    if not sess:
        return 404, {"error": "no sign-in in progress"}
    _cancel(sess)
    return 200, {"ok": True, "state": "cancelled"}


# ---------------------------------------------------------------- terminal --

def _script_text(argv: list[str]) -> str:
    # Keep the window open after the flow exits so the user sees the result.
    return (_PATH_EXPORT + shlex.join(argv)
            + '\necho\nread -r -p "Sign-in finished. Press Enter to close."\n')


def _write_script(argv: list[str], suffix: str) -> str:
    fd, path = tempfile.mkstemp(prefix="subway-login-", suffix=suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(_script_text(argv))
        os.chmod(path, 0o755)
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def _launch_terminal(argv: list[str], *, system: str | None = None,
                     which: Callable[[str], str | None] = shutil.which,
                     popen: Callable[..., Any] = subprocess.Popen) -> tuple[bool, str]:
    system = (system or sys.platform).lower()
    if system == "darwin" or system == "mac":
        path = _write_script(argv, ".command")
        try:
            proc = popen(["open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, f"Opened Terminal (pid {getattr(proc, 'pid', '?')})."
        except Exception as exc:
            return False, f"Could not open Terminal: {exc}"
    if system.startswith("win"):
        try:
            from terminals.native import open_windows_terminal
            ok, detail = open_windows_terminal(subprocess.list2cmdline(argv))
            return (True, f"Opened a terminal window (pid {detail}).") if ok \
                else (False, f"Could not open a terminal window: {detail}")
        except Exception as exc:
            return False, f"Windows terminal launch unavailable: {exc}"
    script = _write_script(argv, ".sh")
    for name, build in _LINUX_TERMINALS:
        binary = which(name)
        if not binary:
            continue
        try:
            proc = popen([binary, *build(script)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, f"Opened {name} (pid {getattr(proc, 'pid', '?')})."
        except Exception:
            continue
    return False, ("No terminal emulator found. Run this yourself in a terminal:\n"
                   + shlex.join(argv))


def launch_login(key: str, **kwargs: Any) -> tuple[int, dict[str, Any]]:
    """Back-compat shim: start a flow (device/paste) or open a terminal."""
    return start_login(key, **kwargs)


def login_payload(key: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
    """Shape for POST /api/providers/login."""
    return start_login(str(key or ""), **kwargs)
