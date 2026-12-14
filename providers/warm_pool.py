"""Persistent warm provider daemons / RPC backends.

Keeps long-lived provider processes hot between turns instead of cold-spawning a
fresh CLI subprocess per turn:

* **Pi** (`PiRpcSession`): `pi --mode rpc` (+ project_dir) once per
  `(chat_id, project_dir)`, newline-delimited JSON-RPC on stdin/stdout, turn
  events streamed to a callback, auto-respawn on unexpected exit.
* **OpenCode** (`OpenCodeServeClient`): one persistent
  `opencode serve --port <free_port>` (or attach to an already-running server),
  OpenCode HTTP sessions created/reused per `chat_id`, turns over loopback HTTP
  (proxies bypassed via `urllib.request.ProxyHandler({})`).
* **WarmProviderPool**: thread-safe singleton (`get_pool()`) keyed reuse,
  idle-TTL reaping (default 15 min), `status()` diagnostics, `close_all()`,
  `atexit` cleanup.

Graceful fallback: `try_warm_turn(...)` NEVER raises — any error, unsupported
flag (`--mode rpc` / `serve`), or failed health check marks the backend
unavailable for that attempt and returns `None` so callers fall back to the
existing cold CLI subprocess path.

Disabled via env `SUBWAY_WARM_DAEMONS=0` or config.json
`{"warm_provider_daemons": false}` (key `warm_provider_daemons`, default true).
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

WARM_DAEMONS_CONFIG_KEY = "warm_provider_daemons"
WARM_DAEMONS_ENV = "SUBWAY_WARM_DAEMONS"
DEFAULT_IDLE_TTL_SEC = 15 * 60.0          # 15 minutes
DEFAULT_REQUEST_TIMEOUT_SEC = 300.0
DEFAULT_STARTUP_TIMEOUT_SEC = 15.0
_DISABLED_VALUES = {"0", "false", "no", "off", "disabled"}

EventCallback = Callable[[Dict[str, Any]], None]


def _truthy(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if not s:
        return default
    return s not in _DISABLED_VALUES


def warm_daemons_enabled() -> bool:
    """`warm_provider_daemons` (default True). `SUBWAY_WARM_DAEMONS=0` wins over config.json."""
    env = os.environ.get(WARM_DAEMONS_ENV)
    if env is not None and env.strip():
        return _truthy(env, default=True)
    try:
        cfg: Dict[str, Any] = {}
        try:
            from core.store import _load_json
            cfg = _load_json("config.json") or {}
        except Exception:
            try:
                import server as _s
                cfg = _s._load_json("config.json") or {}
            except Exception:
                cfg = {}
        if isinstance(cfg, dict) and WARM_DAEMONS_CONFIG_KEY in cfg:
            return _truthy(cfg.get(WARM_DAEMONS_CONFIG_KEY), default=True)
    except Exception:
        pass
    return True


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class WarmProviderError(Exception):
    """A warm backend could not serve the request; caller should fall back to cold CLI."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _norm_project(p: str) -> str:
    p = str(p or "").strip()
    if not p:
        return ""
    try:
        return os.path.normcase(os.path.realpath(os.path.expanduser(p)))
    except Exception:
        return p


def _safe_emit(cb: Optional[EventCallback], event: Dict[str, Any]) -> None:
    if cb is None:
        return
    try:
        cb(event)
    except Exception:
        pass


def _extract_text_parts(content: Any) -> List[str]:
    """Pull text out of pi-mono / OpenCode content shapes."""
    if content is None:
        return []
    if isinstance(content, str):
        return [content] if content else []
    texts: List[str] = []
    if isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                if part:
                    texts.append(part)
                continue
            if not isinstance(part, dict):
                continue
            ptype = str(part.get("type") or "")
            if ptype and ptype not in ("text", "output_text"):
                continue
            t = part.get("text")
            if isinstance(t, str) and t:
                texts.append(t)
    elif isinstance(content, dict):
        t = content.get("text")
        if isinstance(t, str) and t:
            texts.append(t)
    return texts


def _message_text(msg: Any) -> str:
    if not isinstance(msg, dict):
        return ""
    for key in ("content", "parts", "text"):
        if key in msg:
            texts = _extract_text_parts(msg.get(key))
            if texts:
                return "".join(texts)
    return ""


def _find_free_port(host: str = "127.0.0.1") -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, 0))
        return int(s.getsockname()[1])
    except OSError:
        # restricted sandbox / no network-bind: pick a random high port and let
        # the spawned server claim it (or fail its health check → fallback).
        import random
        return random.randint(20000, 60000)
    finally:
        s.close()


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    """Loopback HTTP must bypass any configured proxy (NO_PROXY-proof)."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(opener: urllib.request.OpenerDirector, method: str, url: str,
               body: Optional[Dict[str, Any]] = None, timeout: float = 30.0,
               headers: Optional[Dict[str, str]] = None) -> Any:
    data = None
    hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")[:500]
        except Exception:
            detail = ""
        raise WarmProviderError(f"HTTP {e.code} {method} {url}: {detail}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise WarmProviderError(f"HTTP {method} {url} failed: {e}") from e
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise WarmProviderError(f"HTTP {method} {url}: non-JSON response: {e}") from e


def _http_ok(opener: urllib.request.OpenerDirector, url: str, timeout: float = 2.0) -> bool:
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp.read(4096)
            return True
    except urllib.error.HTTPError:
        # Server answered — it's up even if this path 404s.
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _quote_seg(s: str) -> str:
    return urllib.parse.quote(str(s), safe="")


# ---------------------------------------------------------------------------
# Pi RPC backend
# ---------------------------------------------------------------------------

class _Pending:
    __slots__ = ("event", "response", "done", "accepted")

    def __init__(self) -> None:
        self.event = threading.Event()      # set when turn completes
        self.response: Optional[Dict[str, Any]] = None
        self.done = False
        self.accepted = False


class PiRpcSession:
    """One long-lived `pi --mode rpc` child; newline-delimited JSON-RPC on stdin/stdout.

    Keyed by `(chat_id, project_dir)`. Lazily spawns, auto-respawns on unexpected
    exit, streams every parsed event line to `on_event` callbacks, `send_turn`
    returns `{"ok", "reply", "events", "result", "pid", ...}`.
    """

    provider = "pi"

    def __init__(self, chat_id: str, project_dir: str = "", *,
                 binary: Optional[str] = None,
                 session_ref: Optional[str] = None,
                 extra_args: Optional[List[str]] = None,
                 idle_ttl_sec: float = DEFAULT_IDLE_TTL_SEC,
                 auto_respawn: bool = True,
                 request_timeout: float = DEFAULT_REQUEST_TIMEOUT_SEC,
                 startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SEC,
                 startup_grace: float = 0.15,
                 popen_factory: Optional[Callable[..., Any]] = None,
                 env: Optional[Dict[str, str]] = None,
                 on_event: Optional[EventCallback] = None) -> None:
        self.chat_id = str(chat_id)
        self.project_dir = str(project_dir or "")
        self.binary = binary or shutil.which("pi") or "pi"
        self.session_ref = session_ref
        self.extra_args = list(extra_args or [])
        self.idle_ttl_sec = float(idle_ttl_sec)
        self.auto_respawn = bool(auto_respawn)
        self.request_timeout = float(request_timeout)
        self.startup_timeout = float(startup_timeout)
        self.startup_grace = float(startup_grace)
        self._popen_factory = popen_factory or subprocess.Popen
        self._env = env
        self.on_event = on_event

        self.proc: Any = None
        self.last_active = time.time()
        self._closed = False
        self._lock = threading.RLock()          # protects proc lifecycle
        self._respawn_lock = threading.Lock()
        self._send_lock = threading.Lock()      # one turn at a time
        self._write_lock = threading.Lock()
        self._pending: Dict[str, _Pending] = {}
        self._next_id = 0
        self._reader: Optional[threading.Thread] = None
        self._respawns = 0
        # per-turn accumulation (only one turn at a time thanks to _send_lock)
        self._turn_events: List[Dict[str, Any]] = []
        self._turn_texts: List[str] = []
        self._turn_cb: Optional[EventCallback] = None

    # -- lifecycle ------------------------------------------------------

    @classmethod
    def open(cls, *args: Any, **kwargs: Any) -> Optional["PiRpcSession"]:
        """Construct + start + health-check; None (not raise) when unsupported/unhealthy."""
        try:
            sess = cls(*args, **kwargs)
            sess.start()
            return sess
        except Exception:
            return None

    @property
    def pid(self) -> Optional[int]:
        proc = self.proc
        try:
            return int(proc.pid) if proc is not None and proc.pid is not None else None
        except Exception:
            return None

    @property
    def closed(self) -> bool:
        return self._closed

    def is_alive(self) -> bool:
        if self._closed:
            return False
        proc = self.proc
        if proc is None:
            return False
        try:
            return proc.poll() is None
        except Exception:
            return False

    def start(self) -> "PiRpcSession":
        with self._lock:
            if self._closed:
                raise WarmProviderError("PiRpcSession is closed")
            if self.is_alive():
                return self
            self._start_locked()
        return self

    def _start_locked(self) -> None:
        """Spawn child + reader + health check. Caller holds _lock."""
        if not self.binary:
            raise WarmProviderError("pi binary not found")
        argv = [self.binary, "--mode", "rpc"]
        cwd = self.project_dir if self.project_dir and os.path.isdir(self.project_dir) else None
        if self.project_dir:
            argv += ["--cwd", self.project_dir]
        if self.session_ref:
            argv += ["--session", str(self.session_ref)]
        argv += self.extra_args
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "cwd": cwd,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        env = None
        if self._env is not None:
            env = dict(os.environ)
            env.update(self._env)
            kwargs["env"] = env
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        try:
            proc = self._popen_factory(argv, **kwargs)
        except Exception as e:
            raise WarmProviderError(f"failed to spawn pi rpc ({argv[0]} --mode rpc): {e}") from e
        self.proc = proc
        self.last_active = time.time()
        reader = threading.Thread(target=self._read_loop, args=(proc,), daemon=True,
                                  name=f"pi-rpc-reader-{self.chat_id}")
        self._reader = reader
        reader.start()
        if not self._health_check_locked(proc):
            self._kill_proc(proc)
            self.proc = None
            raise WarmProviderError("pi rpc health check failed (binary may not support --mode rpc)")
        self._respawns += 1

    def _health_check_locked(self, proc: Any) -> bool:
        """Process must still be running shortly after spawn (unsupported flags exit immediately)."""
        deadline = time.time() + max(0.0, self.startup_grace)
        while True:
            try:
                if proc.poll() is not None:
                    return False
            except Exception:
                return False
            if time.time() >= deadline:
                return True
            time.sleep(0.01)

    def _kill_proc(self, proc: Any) -> None:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=3.0)
            except Exception:
                pass

    def _ensure_alive_locked(self) -> None:
        if self._closed:
            raise WarmProviderError("PiRpcSession is closed")
        proc = self.proc
        alive = False
        try:
            alive = proc is not None and proc.poll() is None
        except Exception:
            alive = False
        if not alive:
            self._start_locked()

    def _on_process_gone(self, proc: Any) -> None:
        """Reader EOF / child exit: fail in-flight, mark dead, auto-respawn."""
        with self._lock:
            if proc is not self.proc:
                return
            # fail any in-flight turns
            pending = list(self._pending.values())
            self._pending.clear()
        for p in pending:
            p.response = {"error": "pi rpc process exited"}
            p.done = True
            p.event.set()
        if self._closed or not self.auto_respawn:
            return
        # eager auto-respawn (single winner)
        if not self._respawn_lock.acquire(blocking=False):
            return
        def _respawn() -> None:
            try:
                with self._lock:
                    if self._closed:
                        return
                    if self.proc is proc:
                        try:
                            self._kill_proc(proc)
                        except Exception:
                            pass
                        self.proc = None
                    try:
                        self._start_locked()
                    except WarmProviderError:
                        pass
            finally:
                self._respawn_lock.release()
        threading.Thread(target=_respawn, daemon=True, name=f"pi-rpc-respawn-{self.chat_id}").start()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            proc = self.proc
            self.proc = None
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for p in pending:
            p.response = {"error": "closed"}
            p.done = True
            p.event.set()
        if proc is not None:
            # pi-mono: closing stdin requests orderly shutdown; SIGTERM + kill backup.
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            self._kill_proc(proc)
        reader = self._reader
        if reader is not None and reader.is_alive() and threading.current_thread() is not reader:
            reader.join(timeout=2.0)

    # -- reader ---------------------------------------------------------

    def _read_loop(self, proc: Any) -> None:
        stream = proc.stdout
        try:
            while True:
                if stream is None:
                    break
                line = stream.readline()
                if line == "" or line is None:
                    break
                if isinstance(line, bytes):
                    line = line.decode("utf-8", "replace")
                line = line.rstrip("\r\n")
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    msg = None
                if isinstance(msg, dict):
                    self._handle_message(msg)
                else:
                    # non-JSON noise on stdout: surface, don't die
                    self._emit({"type": "output", "text": line})
        except Exception:
            pass
        finally:
            try:
                self._on_process_gone(proc)
            except Exception:
                pass

    def _handle_message(self, msg: Dict[str, Any]) -> None:
        # --- JSON-RPC 2.0 response to a pending request ---
        msg_id = msg.get("id")
        is_jsonrpc_response = ("result" in msg or "error" in msg) and ("jsonrpc" in msg or "method" not in msg and "type" not in msg)
        if msg_id is not None and is_jsonrpc_response:
            key = str(msg_id)
            with self._lock:
                pending = self._pending.get(key)
            if pending is not None:
                pending.response = msg
                pending.accepted = True
                pending.done = True
                pending.event.set()
                return
        # --- pi-mono `type: response` record ---
        mtype = str(msg.get("type") or "")
        if mtype == "response":
            key = str(msg_id) if msg_id is not None else ""
            with self._lock:
                pending = self._pending.get(key)
                if pending is None and len(self._pending) == 1:
                    pending = next(iter(self._pending.values()))
            success = bool(msg.get("success", True))
            if pending is not None:
                pending.accepted = True
                if not success:
                    pending.response = {"error": msg.get("error") or "command failed", "message": msg}
                    pending.done = True
                    pending.event.set()
                    return
                # success response = accepted; real pi then streams events; turn
                # completes on agent_settled/agent_end. A bare `response` with no
                # `command`-event stream still satisfies simple mocks.
                if msg.get("command") == "prompt" and not self._expects_events(msg):
                    pending.response = pending.response or {"result": msg.get("data"), "message": msg}
                    pending.done = True
                    pending.event.set()
            # don't swallow `response` records from event forwarding for diagnostics
            self._emit(msg)
            return
        # --- streamed events ---
        self._emit(msg)
        if mtype in ("agent_settled", "agent_end", "turn_end"):
            with self._lock:
                pending_list = list(self._pending.values())
            for pending in pending_list:
                if pending.done:
                    continue
                if pending.response is None:
                    pending.response = {"result": self._turn_result_text(), "message": msg}
                pending.done = True
                pending.event.set()

    def _expects_events(self, msg: Dict[str, Any]) -> bool:
        data = msg.get("data")
        if isinstance(data, dict) and data.get("disposition") in ("started", "queued"):
            return True
        return False

    def _turn_result_text(self) -> str:
        return "".join(self._turn_texts)

    def _emit(self, event: Dict[str, Any]) -> None:
        self.last_active = time.time()
        try:
            self._turn_events.append(event)
        except Exception:
            pass
        # harvest assistant text from pi-mono message_end / OpenAI-style shapes
        try:
            mtype = str(event.get("type") or "")
            if mtype in ("message_end", "message", "assistant_message"):
                msg = event.get("message") if isinstance(event.get("message"), dict) else event
                role = str(msg.get("role") or "assistant")
                if role == "assistant":
                    txt = _message_text(msg)
                    if txt:
                        self._turn_texts.append(txt)
            elif mtype == "agent_end":
                for m in event.get("messages") or []:
                    if isinstance(m, dict) and str(m.get("role") or "") == "assistant":
                        txt = _message_text(m)
                        if txt and txt not in self._turn_texts:
                            self._turn_texts.append(txt)
        except Exception:
            pass
        _safe_emit(self._turn_cb, event)
        _safe_emit(self.on_event, event)

    # -- turns ----------------------------------------------------------

    def send_turn(self, prompt: str, on_event: Optional[EventCallback] = None,
                  timeout: Optional[float] = None, **params: Any) -> Dict[str, Any]:
        """Send one user turn; stream events to `on_event`; return collected result."""
        if self._closed:
            raise WarmProviderError("PiRpcSession is closed")
        with self._send_lock:
            with self._lock:
                self._ensure_alive_locked()
                req_id = f"warm-{os.getpid()}-{self._next_id}"
                self._next_id += 1
                pending = _Pending()
                self._pending[req_id] = pending
                # reset per-turn accumulators
                self._turn_events = []
                self._turn_texts = []
                self._turn_cb = on_event
                # JSON-RPC 2.0 + pi-mono fields together: `method` for JSON-RPC
                # readers, `type`/`message` for pi-mono `--mode rpc`.
                request: Dict[str, Any] = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "prompt",
                    "type": "prompt",
                    "message": prompt,
                    "params": {"message": prompt, **params},
                }
                request.update(params)
                proc = self.proc
            try:
                self._write(proc, request)
            except Exception as e:
                with self._lock:
                    self._pending.pop(req_id, None)
                self._turn_cb = None
                raise WarmProviderError(f"pi rpc write failed: {e}") from e
            wait = float(timeout) if timeout is not None else self.request_timeout
            got = pending.event.wait(timeout=wait)
            with self._lock:
                self._pending.pop(req_id, None)
            self._turn_cb = None
            if not got:
                raise WarmProviderError(f"pi rpc turn timed out after {wait}s")
            response = pending.response or {}
            events = list(self._turn_events)
            reply = self._turn_result_text() or _reply_from_rpc_result(response.get("result"))
            err = response.get("error")
            ok = not err
            self.last_active = time.time()
            result = {
                "ok": ok,
                "provider": self.provider,
                "pid": self.pid,
                "chat_id": self.chat_id,
                "reply": reply,
                "events": events,
                "result": response.get("result"),
                "message": response.get("message"),
            }
            if err:
                result["error"] = err if isinstance(err, str) else json.dumps(err, default=str)
                raise WarmProviderError(f"pi rpc error: {result['error']}")
            return result

    def _write(self, proc: Any, request: Dict[str, Any]) -> None:
        if proc is None or proc.stdin is None:
            raise WarmProviderError("pi rpc stdin unavailable")
        line = json.dumps(request, ensure_ascii=False) + "\n"
        with self._write_lock:
            proc.stdin.write(line)
            proc.stdin.flush()

    # -- introspection --------------------------------------------------

    def idle_sec(self, now: Optional[float] = None) -> float:
        return max(0.0, (time.time() if now is None else now) - self.last_active)

    def status(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "pid": self.pid,
            "chat_id": self.chat_id,
            "project_dir": self.project_dir,
            "idle_sec": round(self.idle_sec(), 3),
            "alive": self.is_alive(),
        }


def _reply_from_rpc_result(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        txt = _message_text(result)
        if txt:
            return txt
        for key in ("reply", "text", "output", "content"):
            v = result.get(key)
            if isinstance(v, str) and v:
                return v
    return ""


# ---------------------------------------------------------------------------
# OpenCode serve backend
# ---------------------------------------------------------------------------

class _OcSession:
    __slots__ = ("chat_id", "session_id", "project_dir", "created", "last_active")

    def __init__(self, chat_id: str, session_id: str, project_dir: str = "") -> None:
        self.chat_id = chat_id
        self.session_id = session_id
        self.project_dir = project_dir
        self.created = time.time()
        self.last_active = time.time()


class OpenCodeServeClient:
    """Persistent `opencode serve` process + reusable HTTP sessions per chat_id."""

    provider = "opencode"

    def __init__(self, *, binary: Optional[str] = None,
                 host: str = "127.0.0.1", port: Optional[int] = None,
                 base_url: Optional[str] = None,
                 project_dir: str = "",
                 idle_ttl_sec: float = DEFAULT_IDLE_TTL_SEC,
                 http_timeout: float = 120.0,
                 startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SEC,
                 attach: bool = True,
                 popen_factory: Optional[Callable[..., Any]] = None,
                 env: Optional[Dict[str, str]] = None,
                 auth: Optional[Tuple[str, str]] = None,
                 extra_args: Optional[List[str]] = None) -> None:
        self.binary = binary or shutil.which("opencode") or shutil.which("opencode2") or "opencode"
        self.host = host
        self.port = port
        self._base_url = (base_url or os.environ.get("OPENCODE_SERVER_URL") or os.environ.get("OPENCODE_BASE_URL") or "").rstrip("/") or None
        self.project_dir = str(project_dir or "")
        self.idle_ttl_sec = float(idle_ttl_sec)
        self.http_timeout = float(http_timeout)
        self.startup_timeout = float(startup_timeout)
        self.attach = bool(attach)
        self._popen_factory = popen_factory or subprocess.Popen
        self._env = env
        self._auth = auth
        self.extra_args = list(extra_args or [])
        self.proc: Any = None
        self._started = False
        self._attached = False
        self._closed = False
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._sessions: Dict[str, _OcSession] = {}
        self._opener = _no_proxy_opener()
        self.last_active = time.time()
        self._headers: Dict[str, str] = {}
        if auth:
            import base64
            token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
            self._headers["Authorization"] = f"Basic {token}"

    # -- lifecycle ------------------------------------------------------

    @classmethod
    def open(cls, *args: Any, **kwargs: Any) -> Optional["OpenCodeServeClient"]:
        try:
            client = cls(*args, **kwargs)
            client.ensure_started()
            return client
        except Exception:
            return None

    @property
    def base_url(self) -> str:
        if self._base_url:
            return self._base_url
        return f"http://{self.host}:{self.port or 0}"

    @property
    def pid(self) -> Optional[int]:
        proc = self.proc
        try:
            return int(proc.pid) if proc is not None and proc.pid is not None else None
        except Exception:
            return None

    def is_alive(self) -> bool:
        if self._closed:
            return False
        if not self._started:
            return False
        if self._attached:
            return True
        proc = self.proc
        try:
            return proc is not None and proc.poll() is None
        except Exception:
            return False

    def ensure_started(self) -> "OpenCodeServeClient":
        with self._lock:
            if self._closed:
                raise WarmProviderError("OpenCodeServeClient is closed")
            if self._started and self.is_alive():
                return self
            self._start_locked()
        return self

    def _start_locked(self) -> None:
        # 1) explicit base_url / env: attach only.
        if self._base_url:
            if _http_ok(self._opener, self.base_url + "/app", timeout=min(5.0, self.http_timeout)) or \
               _http_ok(self._opener, self.base_url + "/global/health", timeout=min(5.0, self.http_timeout)) or \
               _http_ok(self._opener, self.base_url, timeout=min(5.0, self.http_timeout)):
                self._attached = True
                self._started = True
                return
            raise WarmProviderError(f"no opencode server at {self.base_url} (health check failed)")
        port = self.port or _find_free_port(self.host)
        url = f"http://{self.host}:{port}"
        # 2) attach to an already-running server on this address.
        if self.attach and (_http_ok(self._opener, url + "/app", timeout=2.0) or _http_ok(self._opener, url, timeout=2.0)):
            self.port = port
            self._base_url = url
            self._attached = True
            self._started = True
            return
        # 3) spawn `opencode serve`.
        argv = [self.binary, "serve", "--port", str(port), "--hostname", self.host] + self.extra_args
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "cwd": self.project_dir if self.project_dir and os.path.isdir(self.project_dir) else None,
        }
        if self._env is not None:
            env = dict(os.environ)
            env.update(self._env)
            kwargs["env"] = env
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        try:
            proc = self._popen_factory(argv, **kwargs)
        except Exception as e:
            raise WarmProviderError(f"failed to spawn `opencode serve` (binary may not support serve): {e}") from e
        self.proc = proc
        # health-check loop
        deadline = time.time() + self.startup_timeout
        while time.time() < deadline:
            try:
                if proc.poll() is not None:
                    # exited immediately: `serve` unsupported or fatal startup
                    self._kill_proc(proc)
                    self.proc = None
                    raise WarmProviderError("opencode serve exited before health check (serve unsupported?)")
            except WarmProviderError:
                raise
            except Exception:
                pass
            if _http_ok(self._opener, url + "/app", timeout=1.0) or _http_ok(self._opener, url, timeout=1.0):
                self.port = port
                self._base_url = url
                self._started = True
                self._attached = False
                return
            time.sleep(0.05)
        self._kill_proc(proc)
        self.proc = None
        raise WarmProviderError(f"opencode serve failed health check within {self.startup_timeout}s")

    def _kill_proc(self, proc: Any) -> None:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def stop(self) -> None:
        with self._lock:
            proc = self.proc
            self.proc = None
            was_attached = self._attached
            self._started = False
            self._attached = False
            self._sessions.clear()
        if proc is not None and not was_attached:
            self._kill_proc(proc)

    def close(self) -> None:
        self._closed = True
        self.stop()

    # -- HTTP -----------------------------------------------------------

    def _request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None,
                 timeout: Optional[float] = None) -> Any:
        if not self._started:
            self.ensure_started()
        url = self.base_url + path
        return _http_json(self._opener, method, url, body=body,
                          timeout=float(timeout or self.http_timeout), headers=self._headers)

    # -- sessions -------------------------------------------------------

    def _session_exists(self, session_id: str) -> bool:
        try:
            self._request("GET", f"/session/{_quote_seg(session_id)}", timeout=min(5.0, self.http_timeout))
            return True
        except Exception:
            return False

    def _create_session(self, project_dir: str, title: str = "") -> str:
        body: Dict[str, Any] = {}
        if title:
            body["title"] = title
        pd = project_dir or self.project_dir
        if pd:
            body["directory"] = pd
        resp = self._request("POST", "/session", body=body or {})
        sid = _session_id_from(resp)
        if not sid:
            raise WarmProviderError(f"opencode session creation returned no id: {resp!r}")
        return sid

    def session_for(self, chat_id: str, project_dir: Optional[str] = None) -> _OcSession:
        key = str(chat_id)
        with self._lock:
            existing = self._sessions.get(key)
            if existing is not None:
                existing.last_active = time.time()
                return existing
        self.ensure_started()
        pd = project_dir if project_dir is not None else self.project_dir
        # chat_id may itself already be an opencode session id → reuse server-side.
        if key and self._session_exists(key):
            sid = key
        else:
            sid = self._create_session(pd, title=key)
        with self._lock:
            # another thread may have created it meanwhile
            existing = self._sessions.get(key)
            if existing is not None:
                return existing
            sess = _OcSession(chat_id=key, session_id=sid, project_dir=pd)
            self._sessions[key] = sess
            return sess

    # -- turns ----------------------------------------------------------

    def send_turn(self, chat_id: str, prompt: str, on_event: Optional[EventCallback] = None,
                  project_dir: Optional[str] = None, timeout: Optional[float] = None,
                  model: Optional[str] = None, **params: Any) -> Dict[str, Any]:
        """Send one turn on this chat's warm OpenCode session; stream/collect the reply."""
        with self._send_lock:
            sess = self.session_for(chat_id, project_dir=project_dir)
            body: Dict[str, Any] = {"parts": [{"type": "text", "text": prompt}]}
            if model:
                body["model"] = model
            body.update(params)
            resp = self._request("POST", f"/session/{_quote_seg(sess.session_id)}/message",
                                 body=body, timeout=float(timeout or self.http_timeout))
            sess.last_active = time.time()
            self.last_active = time.time()
            reply = _opencode_reply(resp)
            event = {"type": "message", "message": resp, "session_id": sess.session_id, "reply": reply}
            _safe_emit(on_event, event)
            return {
                "ok": True,
                "provider": self.provider,
                "pid": self.pid,
                "chat_id": str(chat_id),
                "session_id": sess.session_id,
                "reply": reply,
                "events": [event],
                "result": resp,
            }

    # -- reaping / status -----------------------------------------------

    def sessions(self) -> List[Dict[str, Any]]:
        with self._lock:
            now = time.time()
            return [{
                "provider": self.provider,
                "pid": self.pid,
                "chat_id": s.chat_id,
                "session_id": s.session_id,
                "project_dir": s.project_dir,
                "idle_sec": round(max(0.0, now - s.last_active), 3),
                "alive": self.is_alive(),
            } for s in self._sessions.values()]

    def reap_idle(self, now: Optional[float] = None, ttl: Optional[float] = None) -> List[Dict[str, Any]]:
        now = time.time() if now is None else now
        ttl = self.idle_ttl_sec if ttl is None else ttl
        reaped: List[Dict[str, Any]] = []
        with self._lock:
            for key, s in list(self._sessions.items()):
                if now - s.last_active >= ttl:
                    reaped.append({
                        "provider": self.provider,
                        "pid": self.pid,
                        "chat_id": s.chat_id,
                        "session_id": s.session_id,
                        "idle_sec": round(max(0.0, now - s.last_active), 3),
                        "alive": self.is_alive(),
                    })
                    # drop warm reuse cache only — never delete the server-side conversation
                    self._sessions.pop(key, None)
            idle_server = not self._sessions and self._started and not self._attached \
                and self.proc is not None and now - self.last_active >= ttl
        if idle_server:
            self.stop()
        return reaped


def _session_id_from(resp: Any) -> str:
    if isinstance(resp, dict):
        for key in ("id", "sessionID", "session_id", "sessionId"):
            v = resp.get(key)
            if isinstance(v, str) and v:
                return v
        info = resp.get("info")
        if isinstance(info, dict):
            for key in ("id", "sessionID", "session_id"):
                v = info.get(key)
                if isinstance(v, str) and v:
                    return v
    return ""


def _opencode_reply(resp: Any) -> str:
    """Best-effort text extraction from OpenCode message/session responses."""
    if isinstance(resp, str):
        return resp
    if isinstance(resp, list):
        return "".join(_opencode_reply(r) for r in resp)
    if not isinstance(resp, dict):
        return ""
    # {info, parts}
    parts = resp.get("parts")
    if isinstance(parts, list):
        texts = [t for t in _extract_text_parts(parts)]
        if texts:
            return "".join(texts)
    msg = resp.get("message")
    if isinstance(msg, dict):
        inner = _opencode_reply(msg)
        if inner:
            return inner
    for key in ("text", "reply", "output", "content"):
        v = resp.get(key)
        texts = _extract_text_parts(v)
        if texts:
            return "".join(texts)
    return ""


# ---------------------------------------------------------------------------
# WarmProviderPool
# ---------------------------------------------------------------------------

class WarmProviderPool:
    """Thread-safe pool of warm provider backends with idle-TTL reaping."""

    def __init__(self, idle_ttl_sec: float = DEFAULT_IDLE_TTL_SEC,
                 reap_interval: Optional[float] = None,
                 pi_binary: Optional[str] = None,
                 opencode_binary: Optional[str] = None,
                 pi_popen_factory: Optional[Callable[..., Any]] = None,
                 opencode_popen_factory: Optional[Callable[..., Any]] = None,
                 auto_respawn: bool = True,
                 reaper: bool = True) -> None:
        self.idle_ttl_sec = float(idle_ttl_sec)
        self.reap_interval = float(reap_interval) if reap_interval is not None else max(1.0, self.idle_ttl_sec / 4.0)
        self.pi_binary = pi_binary
        self.opencode_binary = opencode_binary
        self.pi_popen_factory = pi_popen_factory
        self.opencode_popen_factory = opencode_popen_factory
        self.auto_respawn = bool(auto_respawn)
        self._lock = threading.RLock()
        self._pi: Dict[Tuple[str, str], PiRpcSession] = {}
        self._opencode: Optional[OpenCodeServeClient] = None
        self._closed = False
        self._unavailable: Dict[str, float] = {}   # provider -> ts (informational)
        self._reaper_stop = threading.Event()
        self._reaper: Optional[threading.Thread] = None
        if reaper:
            self._reaper = threading.Thread(target=self._reap_loop, daemon=True, name="warm-pool-reaper")
            self._reaper.start()

    # -- construction ---------------------------------------------------

    @property
    def closed(self) -> bool:
        return self._closed

    def _mark_unavailable(self, provider: str) -> None:
        with self._lock:
            self._unavailable[provider] = time.time()

    def unavailable(self, provider: str) -> bool:
        with self._lock:
            return provider in self._unavailable

    # -- Pi -------------------------------------------------------------

    def pi_session(self, chat_id: str, project_dir: str = "", *,
                   session_ref: Optional[str] = None,
                   binary: Optional[str] = None) -> Optional[PiRpcSession]:
        """Warm PiRpcSession for `(chat_id, project_dir)`; None if it can't start."""
        key = (str(chat_id), _norm_project(project_dir))
        with self._lock:
            if self._closed:
                return None
            sess = self._pi.get(key)
            if sess is not None:
                if sess.closed:
                    self._pi.pop(key, None)
                else:
                    # keep the entry; send_turn respawns a dead child on demand
                    sess.last_active = time.time()
                    return sess
            sess = PiRpcSession(
                chat_id=str(chat_id), project_dir=project_dir,
                binary=binary or self.pi_binary,
                session_ref=session_ref,
                idle_ttl_sec=self.idle_ttl_sec,
                auto_respawn=self.auto_respawn,
                popen_factory=self.pi_popen_factory,
            )
            try:
                sess.start()
            except Exception:
                try:
                    sess.close()
                except Exception:
                    pass
                self._mark_unavailable("pi")
                return None
            self._pi[key] = sess
            return sess

    # -- OpenCode -------------------------------------------------------

    def opencode_client(self, project_dir: str = "", *,
                        binary: Optional[str] = None,
                        base_url: Optional[str] = None) -> Optional[OpenCodeServeClient]:
        with self._lock:
            if self._closed:
                return None
            if self._opencode is not None and self._opencode.is_alive():
                return self._opencode
            if self._opencode is not None:
                try:
                    self._opencode.stop()
                except Exception:
                    pass
                self._opencode = None
            client = OpenCodeServeClient(
                binary=binary or self.opencode_binary,
                project_dir=project_dir,
                base_url=base_url,
                idle_ttl_sec=self.idle_ttl_sec,
                popen_factory=self.opencode_popen_factory,
            )
            try:
                client.ensure_started()
            except Exception:
                try:
                    client.close()
                except Exception:
                    pass
                self._mark_unavailable("opencode")
                return None
            self._opencode = client
            return client

    # -- routing --------------------------------------------------------

    def try_warm_turn(self, provider: str, chat_id: str, prompt: str, *,
                      project_dir: str = "", on_event: Optional[EventCallback] = None,
                      timeout: Optional[float] = None, **params: Any) -> Optional[Dict[str, Any]]:
        """Warm-pool attempt; NEVER raises. `None` → caller uses cold CLI fallback."""
        provider = (provider or "").strip().lower()
        try:
            if provider == "pi":
                sess = self.pi_session(chat_id, project_dir=project_dir)
                if sess is None:
                    return None
                return sess.send_turn(prompt, on_event=on_event, timeout=timeout, **params)
            if provider in ("opencode", "local"):
                client = self.opencode_client(project_dir=project_dir)
                if client is None:
                    return None
                return client.send_turn(chat_id, prompt, on_event=on_event,
                                        project_dir=project_dir, timeout=timeout, **params)
            return None   # unsupported provider → fall back
        except Exception:
            self._mark_unavailable(provider)
            return None

    # -- reaping --------------------------------------------------------

    def _reap_loop(self) -> None:
        while not self._reaper_stop.wait(self.reap_interval):
            try:
                self.reap_idle()
            except Exception:
                pass

    def reap_idle(self, now: Optional[float] = None, ttl: Optional[float] = None) -> List[Dict[str, Any]]:
        """Close warm sessions idle longer than TTL. Returns reaped entries."""
        now = time.time() if now is None else now
        ttl = self.idle_ttl_sec if ttl is None else ttl
        reaped: List[Dict[str, Any]] = []
        with self._lock:
            pi_items = list(self._pi.items())
            opencode = self._opencode
        for key, sess in pi_items:
            try:
                if sess.idle_sec(now) >= ttl:
                    info = sess.status()
                    sess.close()
                    with self._lock:
                        self._pi.pop(key, None)
                    info["reaped"] = True
                    reaped.append(info)
            except Exception:
                pass
        if opencode is not None:
            try:
                reaped.extend(opencode.reap_idle(now=now, ttl=ttl))
            except Exception:
                pass
            # stop idle opencode server when no warm sessions remain
            try:
                with self._lock:
                    if not opencode.sessions() and opencode.proc is not None and now - opencode.last_active >= ttl:
                        opencode.stop()
                        self._opencode = None
            except Exception:
                pass
        return reaped

    # -- diagnostics ----------------------------------------------------

    def status(self) -> List[Dict[str, Any]]:
        """Active warm sessions: provider, pid, chat_id, idle_sec, alive."""
        out: List[Dict[str, Any]] = []
        with self._lock:
            pi_sessions = list(self._pi.values())
            opencode = self._opencode
        for sess in pi_sessions:
            try:
                out.append(sess.status())
            except Exception:
                pass
        if opencode is not None:
            try:
                out.extend(opencode.sessions())
            except Exception:
                pass
        return out

    # -- shutdown -------------------------------------------------------

    def close_all(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            pi_sessions = list(self._pi.values())
            self._pi.clear()
            opencode = self._opencode
            self._opencode = None
        self._reaper_stop.set()
        for sess in pi_sessions:
            try:
                sess.close()
            except Exception:
                pass
        if opencode is not None:
            try:
                opencode.close()
            except Exception:
                pass

    # alias
    close = close_all


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_POOL: Optional[WarmProviderPool] = None
_POOL_LOCK = threading.Lock()


def get_pool(**kwargs: Any) -> WarmProviderPool:
    """Thread-safe singleton. kwargs only used on first construction."""
    global _POOL
    with _POOL_LOCK:
        if _POOL is None or _POOL.closed:
            _POOL = WarmProviderPool(**kwargs)
        return _POOL


def close_all() -> None:
    global _POOL
    with _POOL_LOCK:
        pool = _POOL
    if pool is not None:
        pool.close_all()


def reset_pool() -> None:
    """Close and drop the singleton (tests)."""
    global _POOL
    with _POOL_LOCK:
        pool = _POOL
        _POOL = None
    if pool is not None:
        try:
            pool.close_all()
        except Exception:
            pass


def status() -> List[Dict[str, Any]]:
    return get_pool().status()


def try_warm_turn(provider: str, chat_id: str, prompt: str, *,
                  project_dir: str = "", on_event: Optional[EventCallback] = None,
                  timeout: Optional[float] = None, **params: Any) -> Optional[Dict[str, Any]]:
    """Convenience wrapper on `get_pool()`. Never raises; None → cold CLI fallback."""
    if not warm_daemons_enabled():
        return None
    try:
        return get_pool().try_warm_turn(provider, chat_id, prompt,
                                        project_dir=project_dir, on_event=on_event,
                                        timeout=timeout, **params)
    except Exception:
        return None


def _atexit_close_all() -> None:
    try:
        close_all()
    except Exception:
        pass


atexit.register(_atexit_close_all)
