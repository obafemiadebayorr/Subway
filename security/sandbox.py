"""Execution, network, and state sandboxing primitives for Subway workers."""

from __future__ import annotations

import http.client
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

EXEC_MODES: Tuple[str, ...] = ("off", "worktree", "os", "vm")
EXEC_MODE_RANKS: Dict[str, int] = {
    "off": 0,
    "worktree": 1,
    "os": 2,
    "vm": 3,
}

NET_POLICIES: Tuple[str, ...] = ("open", "allowlist", "off")
NET_POLICY_RANKS: Dict[str, int] = {
    "open": 0,
    "allowlist": 1,
    "off": 2,
}

STATE_MODES: Tuple[str, ...] = ("live", "dry_run")

_SHELL_META_CHARS = frozenset(";&|")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class SandboxUnavailableError(RuntimeError):
    """Raised when a required sandbox backend cannot be enforced."""


@dataclass
class SandboxPolicy:
    """Policy governing execution, network, and state isolation."""

    exec_sandbox: str = "os"
    net_policy: str = "off"
    state_mode: str = "live"
    writable_roots: Tuple[str, ...] = ()
    allow_domains: Tuple[str, ...] = ()
    excluded_commands: Tuple[str, ...] = ()
    unsandboxed_fallback: bool = False
    strict_reads: bool = True
    vm_name: str = ""
    vm_backend: str = "lima"
    local_allow_ports: Tuple[int, ...] = ()
    read_roots: Tuple[str, ...] = ()


def _max_ranked(
    a: str,
    b: str,
    ranks: Dict[str, int],
    default: str,
) -> str:
    """Return the stricter (higher-ranked) value from *a* and *b*."""
    rank_a = ranks.get(a, ranks[default])
    rank_b = ranks.get(b, ranks[default])
    norm_a = a if a in ranks else default
    norm_b = b if b in ranks else default
    return norm_a if rank_a >= rank_b else norm_b


def _intersect_tuples(
    host_items: Tuple[str, ...],
    req_items: Tuple[str, ...],
) -> Tuple[str, ...]:
    """Return intersection preserving host order when both are non-empty."""
    if host_items and req_items:
        req_set = set(req_items)
        return tuple(item for item in host_items if item in req_set)
    return host_items


def clamp_policy(
    host_floor: SandboxPolicy,
    requested: Optional[SandboxPolicy] = None,
    *,
    relation: str = "partner",
    is_remote: bool = False,
) -> SandboxPolicy:
    """Clamp *requested* against *host_floor* (host-enforced, downgrade-only)."""
    req = requested if requested is not None else host_floor

    exec_sandbox = _max_ranked(
        host_floor.exec_sandbox,
        req.exec_sandbox,
        EXEC_MODE_RANKS,
        "os",
    )
    net_policy = _max_ranked(
        host_floor.net_policy,
        req.net_policy,
        NET_POLICY_RANKS,
        "off",
    )
    state_mode = (
        "dry_run"
        if (host_floor.state_mode == "dry_run" or req.state_mode == "dry_run")
        else "live"
    )

    allow_domains = _intersect_tuples(host_floor.allow_domains, req.allow_domains)

    if host_floor.writable_roots and req.writable_roots:
        writable_roots = _intersect_tuples(host_floor.writable_roots, req.writable_roots)
        if not writable_roots:
            writable_roots = host_floor.writable_roots
    elif host_floor.writable_roots:
        writable_roots = host_floor.writable_roots
    elif is_remote or relation != "own":
        writable_roots = ()
    else:
        writable_roots = req.writable_roots

    if is_remote or relation != "own":
        if EXEC_MODE_RANKS.get(exec_sandbox, EXEC_MODE_RANKS["os"]) < EXEC_MODE_RANKS["os"]:
            exec_sandbox = "os"
        unsandboxed_fallback = False
        excluded_commands: Tuple[str, ...] = ()
        strict_reads = True
    else:
        unsandboxed_fallback = bool(
            host_floor.unsandboxed_fallback and req.unsandboxed_fallback
        )
        excluded_commands = _intersect_tuples(
            host_floor.excluded_commands,
            req.excluded_commands,
        )
        strict_reads = bool(host_floor.strict_reads or req.strict_reads)

    vm_name = host_floor.vm_name or ("" if (is_remote or relation != "own") else req.vm_name)
    vm_backend = host_floor.vm_backend or "lima"
    if host_floor.local_allow_ports and req.local_allow_ports:
        req_ports = set(req.local_allow_ports)
        local_allow_ports: Tuple[int, ...] = tuple(
            p for p in host_floor.local_allow_ports if p in req_ports
        )
    else:
        local_allow_ports = host_floor.local_allow_ports

    if not host_floor.read_roots:
        read_roots: Tuple[str, ...] = ()
    else:
        resolved_host_reads = [
            os.path.normcase(os.path.normpath(os.path.realpath(os.path.expanduser(r))))
            for r in host_floor.read_roots
            if r
        ]
        kept_reads: List[str] = []
        for r in req.read_roots:
            if not r:
                continue
            cand = os.path.normcase(os.path.normpath(os.path.realpath(os.path.expanduser(r))))
            if any(cand == hr or cand.startswith(hr + os.sep) for hr in resolved_host_reads):
                kept_reads.append(r)
        read_roots = tuple(kept_reads)

    return SandboxPolicy(
        exec_sandbox=exec_sandbox,
        net_policy=net_policy,
        state_mode=state_mode,
        writable_roots=writable_roots,
        allow_domains=allow_domains,
        excluded_commands=excluded_commands,
        unsandboxed_fallback=unsandboxed_fallback,
        strict_reads=strict_reads,
        vm_name=vm_name,
        vm_backend=vm_backend,
        local_allow_ports=local_allow_ports,
        read_roots=read_roots,
    )


def _sbpl_quote(path: str) -> str:
    """Escape a filesystem path for use inside an SBPL string literal."""
    if "\n" in path or "\r" in path or "\x00" in path:
        raise ValueError("invalid control character in sandbox path")
    return path.replace("\\", "\\\\").replace('"', '\\"')


def _resolve_path(path: str) -> str:
    """Resolve a path to its canonical absolute form."""
    return os.path.realpath(os.path.abspath(path))


_SENSITIVE_HOME_PATHS = (
    ".ssh",
    ".aws",
    ".subway",
    ".gnupg",
    ".netrc",
    ".config/gh",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".claude.json",
    ".claude",
    ".gemini",
    ".kube",
    ".docker",
)

_STRICT_READ_SIBLINGS = ("Documents", "Desktop", "Downloads")

SCRUB_ENV_KEYS = (
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "NPM_TOKEN",
    "PYPI_TOKEN",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "SUBWAY_TOKEN",
    "SUBWAY_SECRET",
)
_SCRUB_ENV_SET = frozenset(SCRUB_ENV_KEYS)


def scrub_env(env: Dict[str, str]) -> Dict[str, str]:
    """Return a copy of *env* with credential, token, and secret keys removed."""
    cleaned: Dict[str, str] = {}
    for key, val in env.items():
        upper_key = key.upper()
        if upper_key in _SCRUB_ENV_SET:
            continue
        if (
            upper_key.endswith(("_SECRET", "_TOKEN", "_API_KEY", "_PASSWORD", "_CREDENTIAL", "_CREDENTIALS"))
            and not upper_key.startswith("SUBWAY_SANDBOX_")
        ):
            continue
        cleaned[key] = val
    return cleaned


def build_seatbelt_profile(
    writable_roots: Sequence[str],
    *,
    net_policy: str = "off",
    home_dir: Optional[str] = None,
    extra_deny: Sequence[str] = (),
    proxy_port: Optional[int] = None,
    strict_reads: bool = True,
    local_allow_ports: Sequence[int] = (),
    read_roots: Sequence[str] = (),
) -> str:
    """Generate a macOS Seatbelt (.sbpl) profile with scoped write permissions."""
    resolved_home = _resolve_path(home_dir if home_dir is not None else os.path.expanduser("~"))
    resolved_roots = [_resolve_path(root) for root in writable_roots]

    lines: List[str] = [
        "(version 1)",
        "(allow default)",
        '(deny file-write* (subpath "/"))',
    ]

    allow_paths: List[str] = list(resolved_roots)
    for sys_writable in ("/tmp", "/private/tmp", "/dev/null"):
        if sys_writable not in allow_paths:
            allow_paths.append(sys_writable)

    if strict_reads:
        lines.append(f'(deny file-read* (subpath "{_sbpl_quote(resolved_home)}"))')
        for sibling_dir in _STRICT_READ_SIBLINGS:
            target = os.path.join(resolved_home, sibling_dir)
            lines.append(f'(deny file-read* (subpath "{_sbpl_quote(target)}"))')
        for tc_dir in (".pyenv", ".nvm", ".local", ".cargo", ".rustup"):
            target = os.path.join(resolved_home, tc_dir)
            lines.append(f'(allow file-read* (subpath "{_sbpl_quote(target)}"))')
        for mach_service in (
            "com.apple.metadata.mds",
            "com.apple.metadata.mds.legacy",
            "com.apple.metadata.mdwrite",
            "com.apple.spotlight.IndexAgent",
            "com.apple.pasteboard.1",
        ):
            lines.append(f'(deny mach-lookup (global-name "{mach_service}"))')

    for sensitive_write in _SENSITIVE_HOME_PATHS:
        target = os.path.join(resolved_home, sensitive_write)
        lines.append(f'(deny file-write* (subpath "{_sbpl_quote(target)}"))')

    for sensitive_read in _SENSITIVE_HOME_PATHS:
        target = os.path.join(resolved_home, sensitive_read)
        lines.append(f'(deny file-read* (subpath "{_sbpl_quote(target)}"))')

    # Root allowances must follow the home denies so a worktree nested under
    # e.g. ~/.subway/worktrees stays usable while the rest of ~/.subway stays denied.
    for path in allow_paths:
        lines.append(f'(allow file-write* (subpath "{_sbpl_quote(path)}"))')

    if strict_reads:
        for root in resolved_roots:
            lines.append(f'(allow file-read* (subpath "{_sbpl_quote(root)}"))')
        for read_root in read_roots:
            if read_root:
                resolved_read = _resolve_path(read_root)
                lines.append(f'(allow file-read* (subpath "{_sbpl_quote(resolved_read)}"))')

    # Re-apply git internals after the writable-root allows so they stay read-only.
    for root in resolved_roots:
        for protected in (".git/hooks", ".git/config"):
            target = os.path.join(root, protected)
            lines.append(f'(deny file-write* (subpath "{_sbpl_quote(target)}"))')

    for deny_path in extra_deny:
        target = _resolve_path(deny_path)
        lines.append(f'(deny file-write* (subpath "{_sbpl_quote(target)}"))')

    if net_policy in ("off", "allowlist"):
        lines.append("(deny network-outbound)")
        lines.append("(deny network-inbound)")
        lines.append("(deny network-bind)")
        if net_policy == "allowlist" and proxy_port is not None:
            lines.append(f'(allow network-outbound (remote ip "localhost:{int(proxy_port)}"))')
        for port in local_allow_ports:
            if isinstance(port, bool):
                continue
            try:
                p = int(port)
            except (TypeError, ValueError):
                continue
            if 1 <= p <= 65535:
                lines.append(f'(allow network-outbound (remote ip "localhost:{p}"))')

    return "\n".join(lines) + "\n"


def build_bwrap_cmd(
    cmd: Sequence[str],
    writable_roots: Sequence[str],
    *,
    net_policy: str = "off",
    cwd: Optional[str] = None,
    home_dir: Optional[str] = None,
    strict_reads: bool = True,
    read_roots: Sequence[str] = (),
    git_config_path: Optional[str] = None,
    tmp_dir: Optional[str] = None,
) -> List[str]:
    """Build a Linux bubblewrap (bwrap) command list.

    *tmp_dir* (a host folder) is mounted as /tmp so files a worker leaves in /tmp
    survive from one shell command to the next, as they do under Seatbelt; without
    it /tmp is a fresh empty tmpfs."""
    bwrap_cmd: List[str] = [
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
    ]
    if tmp_dir:
        bwrap_cmd.extend(["--bind", _resolve_path(tmp_dir), "/tmp"])
    else:
        bwrap_cmd.extend(["--tmpfs", "/tmp"])

    resolved_home = _resolve_path(home_dir if home_dir is not None else os.path.expanduser("~"))
    resolved_roots = [_resolve_path(root) for root in writable_roots]
    if strict_reads:
        for sibling_dir in _STRICT_READ_SIBLINGS:
            target = os.path.join(resolved_home, sibling_dir)
            if os.path.isdir(target):
                bwrap_cmd.extend(["--tmpfs", target])
        for read_root in read_roots:
            if read_root:
                resolved_read = _resolve_path(read_root)
                if os.path.exists(resolved_read):
                    bwrap_cmd.extend(["--ro-bind", resolved_read, resolved_read])

    for root in resolved_roots:
        bwrap_cmd.extend(["--bind", root, root])
        for protected in (".git/hooks", ".git/config"):
            target = os.path.join(root, protected)
            if os.path.lexists(target):
                bwrap_cmd.extend(["--ro-bind", target, target])

    for sensitive in _SENSITIVE_HOME_PATHS:
        target = os.path.join(resolved_home, sensitive)
        if os.path.isdir(target):
            bwrap_cmd.extend(["--tmpfs", target])
        elif os.path.exists(target):
            bwrap_cmd.extend(["--ro-bind", "/dev/null", target])

    if git_config_path and os.path.exists(git_config_path):
        resolved_gc = _resolve_path(git_config_path)
        bwrap_cmd.extend(["--ro-bind", resolved_gc, resolved_gc])

    if net_policy == "off":
        bwrap_cmd.append("--unshare-net")

    if cwd is not None:
        bwrap_cmd.extend(["--chdir", cwd])

    bwrap_cmd.append("--")
    bwrap_cmd.extend(cmd)
    return bwrap_cmd


def _has_shell_meta(cmd: Sequence[str]) -> bool:
    """Return True if any command token contains shell metacharacters."""
    return any(ch in token for token in cmd for ch in _SHELL_META_CHARS)


def _is_excluded_command(cmd: Sequence[str], excluded_commands: Tuple[str, ...]) -> bool:
    """Return True if cmd[0] is excluded and cmd contains no shell metacharacters."""
    if not cmd or not excluded_commands or _has_shell_meta(cmd):
        return False
    prog = cmd[0]
    base = os.path.basename(prog)
    return prog in excluded_commands or base in excluded_commands


_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)


def _is_domain_allowed(host: str, allow_domains: Sequence[str]) -> bool:
    """Return True if *host* matches an entry in *allow_domains* (exact or .domain suffix)."""
    clean_host = (host or "").strip().lower().rstrip(".")
    if not clean_host or not allow_domains:
        return False
    for entry in allow_domains:
        dom = (entry or "").strip().lower().rstrip(".")
        if not dom:
            continue
        if dom.startswith("."):
            if clean_host.endswith(dom):
                return True
        elif clean_host == dom or clean_host.endswith("." + dom):
            return True
    return False


def _parse_host_port(raw_host: str, default_port: int) -> Tuple[str, int]:
    """Parse a host[:port] or [ipv6]:port string."""
    text = (raw_host or "").strip()
    if text.startswith("["):
        end = text.find("]")
        if end != -1:
            host = text[1:end]
            rest = text[end + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                return host, int(rest[1:])
            return host, default_port
    if text.count(":") > 1:
        return text, default_port
    if ":" in text:
        host, _, port_str = text.rpartition(":")
        if port_str.isdigit():
            return host, int(port_str)
    return text, default_port


class SandboxNetworkProxy:
    """Lightweight stdlib HTTP/CONNECT proxy enforcing an outbound domain allowlist."""

    def __init__(
        self,
        allow_domains: Sequence[str] = (),
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.allow_domains: Tuple[str, ...] = tuple(allow_domains)
        self._host = host
        self._port = port
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.port: int = 0

    @property
    def proxy_url(self) -> str:
        """Return the HTTP proxy URL for the bound port."""
        return f"http://{self._host}:{self.port}"

    def start(self) -> int:
        """Start the proxy server in a daemon thread and return its bound port."""
        if self._server is not None:
            return self.port

        allow_domains = self.allow_domains

        class _ProxyHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_CONNECT(self) -> None:  # noqa: N802
                target_host, target_port = _parse_host_port(self.path, 443)
                if not _is_domain_allowed(target_host, allow_domains):
                    self.send_error(403, "Forbidden")
                    return
                try:
                    upstream = socket.create_connection((target_host, target_port), timeout=10)
                except OSError:
                    self.send_error(502, "Bad Gateway")
                    return
                try:
                    self.send_response(200, "Connection Established")
                    self.end_headers()
                    self._tunnel(self.connection, upstream)
                finally:
                    upstream.close()

            @staticmethod
            def _tunnel(client: socket.socket, upstream: socket.socket) -> None:
                sockets = [client, upstream]
                while True:
                    readable, _, _ = select.select(sockets, [], [], 30.0)
                    if not readable:
                        break
                    for src in readable:
                        dst = upstream if src is client else client
                        try:
                            data = src.recv(65536)
                        except OSError:
                            return
                        if not data:
                            return
                        try:
                            dst.sendall(data)
                        except OSError:
                            return

            def _handle_http(self) -> None:
                parsed = urlsplit(self.path)
                if parsed.hostname:
                    target_host = parsed.hostname
                    target_port = parsed.port or (443 if parsed.scheme == "https" else 80)
                    rel_path = parsed.path or "/"
                    if parsed.query:
                        rel_path = f"{rel_path}?{parsed.query}"
                    raw_host_hdr = self.headers.get("Host", "")
                    if raw_host_hdr:
                        hdr_host, _ = _parse_host_port(raw_host_hdr, target_port)
                        if hdr_host.strip().lower().rstrip(".") != target_host.strip().lower().rstrip("."):
                            self.send_error(403, "Forbidden")
                            return
                else:
                    target_host, target_port = _parse_host_port(self.headers.get("Host", ""), 80)
                    rel_path = self.path

                if not _is_domain_allowed(target_host, allow_domains):
                    self.send_error(403, "Forbidden")
                    return

                try:
                    content_len = int(self.headers.get("Content-Length", "0") or "0")
                except ValueError:
                    self.send_error(400, "Bad Request")
                    return
                if content_len < 0:
                    self.send_error(400, "Bad Request")
                    return
                body = self.rfile.read(content_len) if content_len > 0 else None
                fwd_headers = {
                    k: v
                    for k, v in self.headers.items()
                    if k.lower() not in _HOP_BY_HOP_HEADERS
                }

                conn_cls = (
                    http.client.HTTPSConnection
                    if parsed.scheme == "https"
                    else http.client.HTTPConnection
                )
                conn = conn_cls(target_host, target_port, timeout=10)
                try:
                    conn.request(self.command, rel_path, body=body, headers=fwd_headers)
                    resp = conn.getresponse()
                    resp_body = resp.read()
                    self.send_response(resp.status, resp.reason)
                    for k, v in resp.getheaders():
                        if k.lower() not in _HOP_BY_HOP_HEADERS and k.lower() != "content-length":
                            self.send_header(k, v)
                    self.send_header("Content-Length", str(len(resp_body)))
                    self.end_headers()
                    if self.command != "HEAD" and resp_body:
                        self.wfile.write(resp_body)
                except OSError:
                    self.send_error(502, "Bad Gateway")
                finally:
                    conn.close()

            do_GET = _handle_http
            do_POST = _handle_http
            do_PUT = _handle_http
            do_DELETE = _handle_http
            do_HEAD = _handle_http
            do_OPTIONS = _handle_http
            do_PATCH = _handle_http

        class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _ReusableThreadingHTTPServer((self._host, self._port), _ProxyHandler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        """Shut down the proxy server and wait for its thread."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> SandboxNetworkProxy:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()


_BWRAP_OK: Optional[bool] = None


def bwrap_usable() -> bool:
    """True when bwrap exists and can start a sandbox here (probed once per process)."""
    global _BWRAP_OK
    if _BWRAP_OK is None:
        exe = shutil.which("bwrap")
        ok = False
        if exe:
            try:
                ok = subprocess.run(
                    [exe, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--", "true"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                ).returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok = False
        _BWRAP_OK = ok
    return bool(_BWRAP_OK)


def bwrap_shell_prefix(
    policy: "SandboxPolicy",
    workdir: str,
    *,
    tmp_dir: Optional[str] = None,
    read_roots: Sequence[str] = (),
) -> List[str]:
    """The bwrap argv a worker's shell commands run under, ending in "--": the
    shell shim appends the shell and its arguments."""
    return build_bwrap_cmd(
        [],
        [workdir],
        net_policy=getattr(policy, "net_policy", "off"),
        strict_reads=bool(getattr(policy, "strict_reads", True)),
        read_roots=tuple(read_roots or ()),
        tmp_dir=tmp_dir,
    )


def unconfined_launch_refusal(
    policy: "SandboxPolicy",
    workdir: str,
    *,
    platform_name: Optional[str] = None,
) -> str:
    """Why a worker asked to run under the OS sandbox must not start here, or "".

    Windows has no OS sandbox yet, so a worker's shell commands there would run
    with the user's full rights. That is allowed only when the user switched on
    ``security.sandbox.unsandboxed_fallback`` and the worker runs in its own git
    worktree (a linked worktree has a ``.git`` file, not a directory). The guard
    still blocks file-tool writes outside the worktree on every OS.
    """
    if getattr(policy, "exec_sandbox", None) != "os":
        return ""
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    if plat.startswith("linux"):
        if bwrap_usable() or getattr(policy, "unsandboxed_fallback", False):
            return ""
        return ("Bubblewrap (bwrap) is missing or cannot create a sandbox on this machine "
                "(some distributions block unprivileged user namespaces), so this worker would run "
                "unconfined. Install bwrap, or turn on security.sandbox.unsandboxed_fallback.")
    if plat != "win32":
        return ""
    from security import win_sandbox

    if platform_name is not None or win_sandbox.available():
        return ""  # AppContainer sandbox (security/win_sandbox.py)
    if not getattr(policy, "unsandboxed_fallback", False):
        return ("This Windows version can't create AppContainers (Windows 8 or newer is needed), "
                "so this worker would run unconfined. Turn on security.sandbox.unsandboxed_fallback "
                "to allow it in a worktree, or set the sandbox to off for this worker.")
    if not os.path.isfile(os.path.join(workdir or "", ".git")):
        return ("On Windows an unsandboxed worker must run in its own git worktree; "
                f"{workdir or 'its working folder'} is not one.")
    return ""


def wrap_command(
    cmd: Sequence[str],
    policy: SandboxPolicy,
    cwd: str,
    *,
    platform_name: Optional[str] = None,
    proxy_port: Optional[int] = None,
    git_config_path: Optional[str] = None,
) -> Tuple[List[str], Dict[str, str]]:
    """Wrap *cmd* according to *policy* without executing it."""
    env_overrides: Dict[str, str] = {
        "SUBWAY_SANDBOX_EXEC": policy.exec_sandbox,
        "SUBWAY_SANDBOX_NET": policy.net_policy,
        "SUBWAY_SANDBOX_STATE": policy.state_mode,
    }
    if policy.state_mode == "dry_run":
        env_overrides["SUBWAY_NO_NOTIFY"] = "1"
    if policy.net_policy == "allowlist" and proxy_port is not None:
        proxy_url = f"http://127.0.0.1:{int(proxy_port)}"
        env_overrides["HTTP_PROXY"] = proxy_url
        env_overrides["HTTPS_PROXY"] = proxy_url

    cmd_list = list(cmd)
    if policy.exec_sandbox == "vm":
        if policy.vm_name:
            from system import vm_station

            return (
                vm_station.build_exec_cmd(policy.vm_name, cmd_list, policy.vm_backend),
                env_overrides,
            )
        if not policy.unsandboxed_fallback:
            raise SandboxUnavailableError("VM sandbox requires vm_name")
        return cmd_list, env_overrides

    if policy.exec_sandbox != "os":
        return cmd_list, env_overrides

    if _is_excluded_command(cmd_list, policy.excluded_commands):
        return cmd_list, env_overrides

    roots: Tuple[str, ...] = policy.writable_roots if policy.writable_roots else (cwd,)
    read_roots = tuple(getattr(policy, "read_roots", ()) or ())
    if read_roots:
        env_overrides["SUBWAY_SANDBOX_READ_ROOTS"] = os.pathsep.join(read_roots)
    plat = (platform_name if platform_name is not None else sys.platform).lower()

    if plat == "darwin":
        profile = build_seatbelt_profile(
            roots,
            net_policy=policy.net_policy,
            proxy_port=proxy_port,
            strict_reads=policy.strict_reads,
            local_allow_ports=policy.local_allow_ports,
            read_roots=read_roots,
        )
        return ["sandbox-exec", "-p", profile, *cmd_list], env_overrides

    if plat == "linux":
        return (
            build_bwrap_cmd(
                cmd_list,
                roots,
                net_policy=policy.net_policy,
                cwd=cwd,
                strict_reads=policy.strict_reads,
                read_roots=read_roots,
                git_config_path=git_config_path,
            ),
            env_overrides,
        )

    if plat == "win32":
        # AppContainer: writes only to the roots, no profile reads beyond read_roots and the
        # command's toolchain, network per policy (security/win_sandbox.py).
        from security import win_sandbox

        if platform_name is None and not win_sandbox.available():
            if not policy.unsandboxed_fallback:
                raise SandboxUnavailableError("AppContainers need Windows 8 or newer")
            return cmd_list, env_overrides
        spec = win_sandbox.build_spec(
            roots,
            net_policy=policy.net_policy,
            read_roots=read_roots,
            proxy_port=proxy_port,
            local_allow_ports=policy.local_allow_ports,
        )
        return win_sandbox.launcher_argv(cmd_list, spec), env_overrides

    if not policy.unsandboxed_fallback:
        raise SandboxUnavailableError(f"OS sandbox unsupported on {plat}")

    return cmd_list, env_overrides


def _sanitize_thread_id(thread_id: str) -> str:
    """Sanitize a thread identifier into a safe single directory component."""
    cleaned = _SAFE_ID_RE.sub("_", str(thread_id or "")).strip("._")
    return cleaned or "default"


def create_dry_run_dir(base_dir: str, thread_id: str) -> str:
    """Create and return an isolated dry-run directory under <base_dir>/sandboxes/."""
    safe_id = _sanitize_thread_id(thread_id)
    sandboxes_dir = os.path.join(os.path.abspath(base_dir), "sandboxes")
    os.makedirs(sandboxes_dir, mode=0o700, exist_ok=True)
    target = os.path.join(sandboxes_dir, safe_id)
    os.makedirs(target, mode=0o700, exist_ok=True)
    os.chmod(target, 0o700)
    return target


def discard_dry_run(sandbox_dir: str) -> bool:
    """Safely remove a dry-run directory located under a 'sandboxes' parent."""
    if not sandbox_dir:
        return False
    target = Path(os.path.abspath(sandbox_dir))
    if target.name == "sandboxes" or target.parent.name != "sandboxes":
        return False
    if target.is_symlink() or target.parent.is_symlink():
        return False
    if not target.exists():
        return False
    shutil.rmtree(target)
    return True


def worker_git_config(workdir: str, worker_id: str = "") -> str:
    """Write a minimal git config a sandboxed worker can read; return its path ("" on failure)."""
    try:
        user_lines: List[str] = []
        for key, field in (("user.name", "name"), ("user.email", "email")):
            res = subprocess.run(
                ["git", "-C", workdir, "config", "--get", key],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if res.returncode == 0:
                val = res.stdout.strip()
                if val:
                    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
                    user_lines.append(f'\t{field} = "{escaped}"\n')

        suffix = _sanitize_thread_id(worker_id) if worker_id else str(os.getpid())
        path = os.path.join(tempfile.gettempdir(), f"subway-gitconfig-{suffix}")

        content_parts: List[str] = []
        if user_lines:
            content_parts.append("[user]\n")
            content_parts.extend(user_lines)
        content_parts.append("[commit]\n\tgpgsign = false\n")

        with open(path, "w", encoding="utf-8") as fh:
            fh.write("".join(content_parts))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return path
    except Exception:
        return ""

