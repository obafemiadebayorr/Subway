"""R29: Code Mode for every MCP client.

run_script runs one short Python script that calls several Subway or hub tools and returns
only what the caller needs, instead of one model round trip per call.

Each inner call passes the same guard as a direct call (guard.hook_guard), under its own
name: mcp__subway__<tool>, mcp__<server>__<tool>, Bash, Read or Edit. Leases, the principal
edit cap, the read governor and chat budgets therefore apply exactly as they would outside
the script. Code Mode is a way to save round trips, never a way around a limit.

The script runs in a separate `python -I` process with an audit hook: it cannot open files
for writing, read files outside the Python install, start processes or open sockets. Every
effect goes through the guarded helpers below, answered by this server over a pipe.

Helpers inside a script:
    call(tool, **args)        any Subway tool, e.g. call("worker_status", worker_id="worker_abc123")
    hub(server, tool, **args) a tool on a hub MCP server
    sh(command, timeout=60)   a shell command the terminal classifier rates "safe" (or "normal"
                              when code_mode=full); anything else is refused: use your own shell
    read(path, start, end)    file text, optional 1-based inclusive line range (project files only)
    edit(path, old, new)      replace one exact occurrence (project files only)
The value of the last expression (or a variable named `result`) is returned.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import server as _s

DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600  # Claude Code Mode's foreground limit is 10 minutes too.
MAX_READ_BYTES = 400_000
_NO_NEST = {"run_script"}
_READ_ONLY_ROLE_DENY = frozenset({
    "spin_worker", "spin_swarm", "spin_batch", "spin_iteration", "spin_thread",
    "run_concurrent", "approve_worker", "answer_permission", "set_quota",
    "apply_edits", "land_chat", "ship_lane",
})
ROLE_DENY = {
    "reviewer": _READ_ONLY_ROLE_DENY,
    "research": _READ_ONLY_ROLE_DENY,
    "builder": frozenset({"approve_worker", "answer_permission", "set_quota"}),
}

_ARG_ALIASES = {"file": ("filepath", "file_path", "path", "filename"), "project_dir": ("project", "cwd")}


def _alias_args(fn: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    """Map common argument spellings (filepath -> file, project -> project_dir) onto the tool's own
    names, so a worker's guess doesn't cost it a failed call."""
    import inspect
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return args
    out = dict(args)
    for canon, alts in _ARG_ALIASES.items():
        if canon in params and canon not in out:
            for alt in alts:
                if alt in out and alt not in params:
                    out[canon] = out.pop(alt)
                    break
    return out


def _accepted(fn: Any) -> str:
    import inspect
    try:
        return " (accepted: " + ", ".join(inspect.signature(fn).parameters) + ")"
    except (TypeError, ValueError):
        return ""


_CHILD = r'''
import ast, contextlib, io, json, os, sys, sysconfig, traceback
_in, _out, _buf = sys.stdin, sys.__stdout__, io.StringIO()

class Refused(Exception):
    """An inner call the guard refused. Catch it to carry on without that call."""

def _rpc(kind, **payload):
    _out.write(json.dumps({"kind": kind, **payload}) + "\n")
    _out.flush()
    line = _in.readline()
    if not line:
        raise SystemExit("server closed the script channel")
    rep = json.loads(line)
    if rep.get("refused"):
        raise Refused(rep["refused"])
    if rep.get("error"):
        raise RuntimeError(rep["error"])
    return rep.get("value")

def call(_tool, /, **args): return _rpc("call", tool=_tool, args=args)  # positional-only: hub_call(tool=...) must not collide
def hub(server, tool, **args): return _rpc("hub", server=server, tool=tool, args=args)
def sh(command, timeout=60): return _rpc("sh", command=command, timeout=timeout)
def read(path, start=None, end=None): return _rpc("read", path=path, start=start, end=end)
def edit(path, old, new): return _rpc("edit", path=path, old=old, new=new)

_BASES = [p for p in (sys.prefix, sys.base_prefix, sys.exec_prefix,
          sysconfig.get_paths().get("stdlib", ""), sysconfig.get_paths().get("platstdlib", "")) if p]
_ROOTS = tuple({q for p in _BASES for q in (os.path.normpath(p), os.path.realpath(p))})
_BLOCKED = ("subprocess.", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork", "os.forkpty",
            "socket.", "ctypes.", "os.remove", "os.unlink", "os.rename", "os.replace", "os.rmdir", "os.mkdir",
            "os.chmod", "os.chown", "os.truncate", "os.symlink", "os.link", "os.listdir", "os.scandir",
            "os.chdir", "os.putenv", "os.kill", "shutil.", "webbrowser.", "winreg.", "mmap.")
_NO_IMPORT = {"_posixsubprocess", "_winapi", "subprocess", "ctypes", "_ctypes", "socket", "_socket", "ssl",
              "mmap", "pty", "fcntl", "msvcrt", "multiprocessing", "_multiprocessing", "asyncio", "signal"}

def _audit(event, args):
    if event == "import":
        if str(args[0]).split(".")[0] in _NO_IMPORT:
            raise ImportError(f"run_script: importing {args[0]} is not allowed; use sh() or a Subway tool")
        return
    if event == "open":
        path, mode = args[0], args[1] if len(args) > 1 else "r"
        if isinstance(path, int):
            return
        if any(c in str(mode or "r") for c in "wax+"):
            raise PermissionError("run_script: change files with edit()")
        p = os.fspath(path)
        p = p.decode("utf-8", "replace") if isinstance(p, bytes) else p
        if not any(p == r or p.startswith(r + os.sep) for r in _ROOTS):
            raise PermissionError("run_script: read files with read()")
        return
    if event.startswith(_BLOCKED):
        raise PermissionError(f"run_script: {event} is not allowed; use sh() or a Subway tool")

code = json.loads(_in.readline())["code"]
sys.addaudithook(_audit)
g = {"call": call, "hub": hub, "sh": sh, "read": read, "edit": edit, "Refused": Refused, "__name__": "__run_script__"}
result, err = None, None
try:
    tree = ast.parse(code, "<run_script>", "exec")
    last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
    with contextlib.redirect_stdout(_buf):
        exec(compile(tree, "<run_script>", "exec"), g)
        if last is not None:
            result = eval(compile(ast.Expression(last.value), "<run_script>", "eval"), g)
        elif "result" in g:
            result = g["result"]
except BaseException as e:
    err = "".join(traceback.format_exception_only(type(e), e)).strip()
try:
    json.dumps(result)
except (TypeError, ValueError):
    result = repr(result)
_out.write(json.dumps({"kind": "done", "result": result, "stdout": _buf.getvalue()[-20000:], "error": err}) + "\n")
_out.flush()
'''


def _setting(key: str, default: str) -> str:
    with contextlib.suppress(Exception):
        from hud_server import settings_api as _settings
        return str(_settings.value(key) or default).strip().lower()
    return default


def _denial(res: Any) -> str:
    """Reason text when guard.hook_guard denied, else ''."""
    if not isinstance(res, dict):
        return ""
    if str(res.get("decision") or "").lower() in ("deny", "block"):
        return str(res.get("reason") or "denied by guard")
    hso = res.get("hookSpecificOutput") or {}
    if isinstance(hso, dict) and str(hso.get("permissionDecision") or "").lower() == "deny":
        return str(hso.get("permissionDecisionReason") or "denied by guard")
    return ""


class _Run:
    def __init__(self, cwd: str):
        self.cwd = os.path.realpath(cwd)
        self.sid = _s._self_id()
        me = None
        with contextlib.suppress(Exception):
            me = _s.detect_self()
        src = str((me or {}).get("source") or "").lower()
        self.provider = src if src in ("claude", "antigravity", "opencode", "pi", "codex", "copilot") else "claude"
        self.tools_used: List[str] = []
        self.refused: List[Dict[str, str]] = []

    # --- guard -------------------------------------------------------------------------
    def guard(self, tool_name: str, tool_input: Dict[str, Any]) -> str:
        """Run the PreToolUse guard under the inner call's own name. Fails closed."""
        try:
            import security.guard as guard
            res = guard.hook_guard({"hook_event_name": "PreToolUse", "session_id": self.sid,
                                    "tool_name": tool_name, "tool_input": tool_input,
                                    "cwd": self.cwd, "provider": self.provider})
        except Exception as e:
            return f"guard could not check this call ({e!r})"
        return _denial(res)

    def _project_path(self, path: str) -> Tuple[str, str]:
        p = os.path.realpath(os.path.join(self.cwd, os.path.expanduser(str(path or ""))))
        if not (p == self.cwd or p.startswith(self.cwd + os.sep)):
            return "", "run_script reads and edits project files only"
        return p, ""

    # --- operations ----------------------------------------------------------------------
    def op(self, req: Dict[str, Any]) -> Dict[str, Any]:
        kind = req.get("kind")
        if kind == "call":
            return self._call(str(req.get("tool") or ""), req.get("args") or {})
        if kind == "hub":
            return self._hub(str(req.get("server") or ""), str(req.get("tool") or ""), req.get("args") or {})
        if kind == "sh":
            return self._sh(str(req.get("command") or ""), req.get("timeout") or 60)
        if kind == "read":
            return self._read(req.get("path"), req.get("start"), req.get("end"))
        if kind == "edit":
            return self._edit(req.get("path"), req.get("old"), req.get("new"))
        return {"error": f"unknown operation {kind!r}"}

    def _refuse(self, name: str, tool_input: Any, reason: str) -> Dict[str, Any]:
        self.refused.append({"tool": name, "input": _s.one_line(json.dumps(tool_input, default=str), 200), "reason": reason})
        return {"refused": f"{name}: {reason}"}

    def _checked(self, name: str, tool_input: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if name.startswith("mcp__subway__"):
            wid = _s.live_worker_id()
            if wid:
                meta = _s._load_worker(wid) or {}
                if meta.get("thread_kind") != "independent":
                    import workers.spawn
                    kind = meta.get("role_kind") or workers.spawn.role_kind(
                        meta.get("role", ""), meta.get("capabilities") or [], "", meta.get("thread_kind", "")
                    )
                    tool = name[len("mcp__subway__"):]
                    if tool in ROLE_DENY.get(kind, ()):
                        return self._refuse(name, tool_input, f"not needed for a {kind} worker (least tools)")
        why = self.guard(name, tool_input)
        if why:
            return self._refuse(name, tool_input, why)
        self.tools_used.append(name)
        return None

    def _call(self, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        name = f"mcp__subway__{tool}"
        if tool in _NO_NEST:
            return self._refuse(name, args, "run_script cannot call itself")
        if tool not in _s.TOOLS:
            return {"error": f"unknown Subway tool {tool!r}"}
        if not isinstance(args, dict):
            return {"error": "arguments must be keyword arguments"}
        stop = self._checked(name, args)
        if stop:
            return stop
        fn = _s.TOOLS[tool][0]
        args = _alias_args(fn, args)
        try:
            return {"value": fn(**args)}
        except TypeError as e:
            return {"error": f"{tool}: {e}{_accepted(fn)}"}

    def _hub(self, server: str, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        name = f"mcp__{server}__{tool}"
        stop = self._checked(name, args if isinstance(args, dict) else {})
        if stop:
            return stop
        from hub_tools import t_hub_call
        return {"value": t_hub_call(server, tool, args if isinstance(args, dict) else {})}

    def _sh(self, command: str, timeout: Any) -> Dict[str, Any]:
        tool_input = {"command": command}
        import terminals
        kind, reason = terminals.classify_command(command, _s.AGY_SAFE_COMMANDS,
                                                  _s.get_protected_commands(), _s.get_protected_exceptions())
        allowed = ("safe", "normal") if _setting("code_mode", "safe") == "full" else ("safe",)
        if kind not in allowed:
            return self._refuse("Bash", tool_input, f"{kind} command ({reason}); run it with your own shell tool so your usual permissions apply")
        _live_wid = _s.live_worker_id()
        if _live_wid:
            meta = _s._load_worker(_live_wid) or {}
            if not any(str(c).startswith("terminal") for c in (meta.get("capabilities") or [])):
                return self._refuse("Bash", tool_input, "this worker has no terminal capability")
        stop = self._checked("Bash", tool_input)
        if stop:
            return stop
        try:
            t = max(1, min(int(timeout or 60), MAX_TIMEOUT))
        except (TypeError, ValueError):
            t = 60
        try:
            cp = subprocess.run(command, shell=True, cwd=self.cwd, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=t)
        except subprocess.TimeoutExpired:
            return {"error": f"sh timed out after {t}s"}
        return {"value": {"code": cp.returncode, "stdout": cp.stdout[-50000:], "stderr": cp.stderr[-10000:]}}

    def _read(self, path: Any, start: Any, end: Any) -> Dict[str, Any]:
        p, why = self._project_path(str(path or ""))
        if why:
            return self._refuse("Read", {"file_path": str(path)}, why)
        stop = self._checked("Read", {"file_path": p})
        if stop:
            return stop
        try:
            with open(p, "rb") as f:
                text = f.read(MAX_READ_BYTES).decode("utf-8", "replace")
        except OSError as e:
            return {"error": f"read {path}: {e.strerror or e}"}
        if start or end:
            lines = text.splitlines(keepends=True)
            a = max(1, int(start or 1))
            b = int(end) if end else len(lines)
            text = "".join(lines[a - 1:b])
        return {"value": text}

    def _edit(self, path: Any, old: Any, new: Any) -> Dict[str, Any]:
        p, why = self._project_path(str(path or ""))
        tool_input = {"file_path": p or str(path), "old_string": str(old or ""), "new_string": str(new or "")}
        if why:
            return self._refuse("Edit", tool_input, why)
        if not tool_input["old_string"]:
            return {"error": "edit needs the exact text to replace"}
        stop = self._checked("Edit", tool_input)
        if stop:
            return stop
        try:
            with open(p, "r", encoding="utf-8", newline="") as f:
                text = f.read()
        except OSError as e:
            return {"error": f"edit {path}: {e.strerror or e}"}
        n = text.count(tool_input["old_string"])
        if n != 1:
            return {"error": f"edit {path}: old text found {n} times; it must match exactly once"}
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".run_script_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.write(text.replace(tool_input["old_string"], tool_input["new_string"], 1))
            os.replace(tmp, p)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        return {"value": f"edited {os.path.relpath(p, self.cwd)}"}


def _fold(out: Dict[str, Any], max_chars: int) -> str:
    text = json.dumps(out, default=str)
    if len(text) <= max_chars:
        return text
    from worker_supervision import skeleton
    out = dict(out)
    out["result"] = skeleton.fold_json(out.get("result"))
    out["stdout"] = str(out.get("stdout") or "")[-2000:]
    out["note"] = "Result folded to fit max_chars; return a smaller value (e.g. pick the fields you need) for the full text."
    return json.dumps(out, default=str)


def _note_worker(run: "_Run", error: Any, secs: float) -> None:
    """Inside a worker: write the call into its log (shown on the HUD worker card) and count it on its record."""
    wid = _s.live_worker_id()
    if not wid or not _s.WORKER_ID_RE.match(wid):
        return
    counts: Dict[str, int] = {}
    for name in run.tools_used:
        short = str(name).rsplit("__", 1)[-1]
        counts[short] = counts.get(short, 0) + 1
    text = "Code Mode: run_script called " + (", ".join(f"{n} x{k}" if k > 1 else n for n, k in counts.items()) or "no tools")
    if run.refused:
        text += f" · {len(run.refused)} refused"
    if error:
        text += f" · error: {str(error)[:120]}"
    text += f" · {secs:.1f}s"
    with contextlib.suppress(Exception):
        meta = _s._load_worker(wid) or {}
        with open(meta.get("log_file") or _s._log_file(wid), "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "subway_code_mode", "text": text}) + "\n")
    with contextlib.suppress(Exception):
        with _s._state_lock("workers"):
            meta = _s._load_worker(wid)
            if meta:
                meta["code_mode_calls"] = int(meta.get("code_mode_calls") or 0) + 1
                _s._save_worker(meta)


def _emit_code_mode_manifest(run: "_Run", error: Any, secs: float) -> None:
    try:
        from manifest.envelope import make_envelope
        from manifest.store import append_event
        wid = _s.live_worker_id() or ""
        thread_id = "main"
        actor_id = wid or "subway"
        if wid and _s.WORKER_ID_RE.match(wid):
            meta = _s._load_worker(wid) or {}
            thread_id = str(meta.get("thread") or meta.get("track") or wid)
        script_id = f"cm_{int(time.time() * 1000)}_{len(run.tools_used)}"
        refused_list = [str(r.get("tool") or r) if isinstance(r, dict) else str(r) for r in (run.refused or [])]
        calls_list = [
            {"tool": str(name).rsplit("__", 1)[-1], "ok": True, "duration_ms": None}
            for name in (run.tools_used or [])
        ]
        nested_count = len(calls_list)
        turns_saved = max(0, nested_count - 1) if nested_count > 1 else 0
        ev = make_envelope(
            thread=thread_id,
            provider="subway",
            origin="subway",
            role="subway",
            block={
                "type": "code_mode",
                "script_id": script_id,
                "calls": calls_list,
                "nested_count": nested_count,
                "refused": refused_list,
                "turns_saved": turns_saved,
            },
            actor={"kind": "worker" if wid else "station", "id": actor_id, "verified": True},
        )
        append_event(thread_id, ev)
    except Exception:
        pass


def t_run_script(code: str, timeout: int = DEFAULT_TIMEOUT, max_chars: int = 6000) -> str:
    mode = _setting("code_mode", "safe")
    if mode == "off":
        return "Error: Code Mode is off (Settings → Workers → code_mode)."
    if not isinstance(code, str) or not code.strip():
        return "Error: code is empty."
    try:
        limit = max(1, min(int(timeout or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    except (TypeError, ValueError):
        limit = DEFAULT_TIMEOUT
    run = _Run(os.getcwd())
    proc = subprocess.Popen([sys.executable, "-I", "-c", _CHILD], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                            cwd=tempfile.gettempdir(), bufsize=1)
    err_chunks: List[str] = []
    threading.Thread(target=lambda: err_chunks.append(proc.stderr.read()[-10000:]), daemon=True).start()
    timer = threading.Timer(limit, proc.kill)
    timer.daemon = True
    timer.start()
    started = time.time()
    done: Dict[str, Any] = {}
    try:
        proc.stdin.write(json.dumps({"code": code}) + "\n")
        proc.stdin.flush()
        for line in proc.stdout:
            try:
                req = json.loads(line)
            except ValueError:
                continue
            if req.get("kind") == "done":
                done = req
                break
            try:
                rep = run.op(req)
            except Exception as e:
                rep = {"error": f"{type(e).__name__}: {e}"}
            try:
                payload = json.dumps(rep)
            except (TypeError, ValueError):  # A tool returned something JSON can't carry.
                payload = json.dumps({"value": repr(rep["value"])} if "value" in rep else rep, default=str)
            proc.stdin.write(payload + "\n")
            proc.stdin.flush()
    except (BrokenPipeError, OSError):
        pass
    finally:
        timer.cancel()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        if proc.poll() is None:
            proc.kill()
    error = done.get("error")
    if not done:
        error = f"script stopped after {limit}s" if time.time() - started >= limit - 0.5 else "script ended without a result"
    out = {"result": done.get("result"), "stdout": done.get("stdout", ""), "stderr": "".join(err_chunks)[-4000:],
           "toolsUsed": run.tools_used, "refusedCalls": run.refused}
    if error:
        out["error"] = error
    _note_worker(run, error, time.time() - started)
    _emit_code_mode_manifest(run, error, time.time() - started)
    return _fold(out, max(1000, int(max_chars or 6000)))


TOOL_SPEC = {
    "description": (
        "Code Mode: run one short Python script that calls several Subway/hub tools and returns only what you need, "
        "instead of one round trip per call. Helpers: call(tool, **args), hub(server, tool, **args), sh(cmd) for safe "
        "commands, read(path, start, end), edit(path, old, new). The last expression is the result. Every inner call "
        "passes the same guard under its own name (leases, edit cap, read limits, budgets); a refused call raises Refused. "
        "No direct file, process or network access: use the helpers. "
        "call('subway', tool='list') returns the compact catalog; args={'name': X} gives one tool's full schema."),
    "inputSchema": {"type": "object", "required": ["code"], "properties": {
        "code": {"type": "string", "description": "Python source. Example: s=[call('worker_status', worker_id=w) for w in ids]; [x[:80] for x in s]"},
        "timeout": {"type": "integer", "description": f"Seconds before the script is stopped (default {DEFAULT_TIMEOUT}, max {MAX_TIMEOUT})."},
        "max_chars": {"type": "integer", "description": "Fold the reply above this size (default 6000)."},
    }},
}
