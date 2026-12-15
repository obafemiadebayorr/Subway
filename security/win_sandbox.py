"""Windows OS sandbox: run a command inside an AppContainer.

macOS uses Seatbelt (sandbox-exec) and Linux uses bubblewrap; this is the Windows member of
that set. ``security.sandbox.wrap_command`` turns a command into

    [python, <this file>, "--spec", <base64 json>, "--", *cmd]

and this launcher, running with the user's normal rights, sets the sandbox up and starts the
command inside it:

- An AppContainer ("subway.sandbox") is a Windows security boundary: the process can only
  open files and folders whose ACL names the container (or ALL APPLICATION PACKAGES, which
  covers C:\\Windows and Program Files). Everything else in the user profile, including
  Documents, Desktop, .ssh and ~/.subway, is unreadable.
- Writable roots (the worktree, shared folders) get a Modify grant for the container; read
  roots and the command's toolchain folders (Python, Node, npm, git, cargo ... under the user
  profile) get Read & execute. Inside each writable root, .git/hooks and .git/config stop
  inheriting and keep only Read & execute for the container, so they stay read-only as on the
  other two platforms (Windows ignores deny entries for the container's own SID).
- Network: "off" adds no capability, so the process has no network. "on" adds the internet
  and private-network capabilities. "allowlist" (the egress proxy on 127.0.0.1) and local
  ports (Ollama) need loopback, which Windows blocks for AppContainers until the container
  is exempted once with an administrator command; until then they fail with that command.
- The child runs in a job object with KILL_ON_JOB_CLOSE: when the launcher exits or is
  killed, the whole process tree goes with it. The child's exit code is the launcher's.
- TEMP/TMP point at the container's own temp folder.

Stdlib only, runnable as a script: the caller's cwd is the work folder, not the repo.
Grants are ACL entries for the container's SID only; they stay on the folders (a later run
reuses them) and give no other program extra access.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

CONTAINER_NAME = "subway.sandbox"
CONTAINER_DISPLAY = "Subway sandbox"

# Capability SIDs (well known).
CAP_INTERNET_CLIENT = "S-1-15-3-1"
CAP_INTERNET_CLIENT_SERVER = "S-1-15-3-2"
CAP_PRIVATE_NETWORK = "S-1-15-3-3"

# Folders under the user profile that hold toolchains a command may need to read and run.
# The Windows counterpart of the Seatbelt profile's .pyenv/.nvm/.local/.cargo/.rustup allows.
_PROFILE_TOOLCHAINS = (
    ("LOCALAPPDATA", "Programs"),        # python.org installs, VS Code, many per-user apps
    ("LOCALAPPDATA", "Microsoft", "WindowsApps"),
    ("APPDATA", "npm"),
    ("LOCALAPPDATA", "pnpm"),
    ("APPDATA", "nvm"),
    ("LOCALAPPDATA", "nvm"),
    ("USERPROFILE", ".cargo"),
    ("USERPROFILE", ".rustup"),
    ("USERPROFILE", ".pyenv"),
    ("USERPROFILE", "scoop"),
    ("USERPROFILE", ".local", "bin"),
)

LOOPBACK_HELP = (
    "Windows blocks loopback (127.0.0.1) for sandboxed programs until the Subway sandbox is "
    "exempted once. Run this in an administrator terminal, then try again:\n"
    f"    CheckNetIsolation.exe LoopbackExempt -a -n={CONTAINER_NAME}"
)


class SandboxSetupError(RuntimeError):
    """The sandbox could not be set up; nothing was started."""


# ---------------------------------------------------------------------------
# Spec (built on any OS by security.sandbox.wrap_command; read here)
# ---------------------------------------------------------------------------

def encode_spec(spec: Dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(spec, sort_keys=True).encode("utf-8")).decode("ascii")


def decode_spec(text: str) -> Dict[str, Any]:
    data = json.loads(base64.urlsafe_b64decode(text.encode("ascii")).decode("utf-8"))
    if not isinstance(data, dict):
        raise SandboxSetupError("sandbox spec is not an object")
    return data


def build_spec(writable_roots: Sequence[str], *, net_policy: str = "off", read_roots: Sequence[str] = (),
               proxy_port: Optional[int] = None, local_allow_ports: Sequence[int] = ()) -> Dict[str, Any]:
    roots = [str(r) for r in writable_roots if r]
    deny = [os.path.join(r, ".git", p) for r in roots for p in ("hooks", "config")]
    ports = []
    for p in local_allow_ports or ():
        if isinstance(p, bool):
            continue
        try:
            n = int(p)
        except (TypeError, ValueError):
            continue
        if 1 <= n <= 65535:
            ports.append(n)
    return {
        "write": roots,
        "read": [str(r) for r in read_roots if r],
        "deny_write": deny,
        "net": str(net_policy or "off"),
        "proxy_port": int(proxy_port) if proxy_port else None,
        "local_ports": ports,
    }


def launcher_argv(cmd: Sequence[str], spec: Dict[str, Any], python: Optional[str] = None) -> List[str]:
    return [python or sys.executable, os.path.abspath(__file__), "--spec", encode_spec(spec), "--", *cmd]


# ---------------------------------------------------------------------------
# Pure planning helpers (tested on every OS)
# ---------------------------------------------------------------------------

def capabilities_for(net: str, needs_loopback: bool) -> List[str]:
    """Capability SIDs for a network policy. Loopback needs the private-network capability too."""
    if net == "on":
        return [CAP_INTERNET_CLIENT, CAP_INTERNET_CLIENT_SERVER, CAP_PRIVATE_NETWORK]
    if needs_loopback:
        return [CAP_PRIVATE_NETWORK]
    return []


def toolchain_dirs(cmd: Sequence[str], env: Dict[str, str], which=shutil.which) -> List[str]:
    """Folders the command needs to read and run that an AppContainer can't by default:
    the folder of the program itself and of this Python, plus known per-user toolchains.
    System folders (C:\\Windows, Program Files) are readable by every AppContainer already."""
    out: List[str] = []

    system = [os.path.normcase(os.path.abspath(v)) for v in (
        env.get("SystemRoot") or os.environ.get("SystemRoot") or "",
        env.get("ProgramFiles") or os.environ.get("ProgramFiles") or "",
        env.get("ProgramFiles(x86)") or os.environ.get("ProgramFiles(x86)") or "",
        env.get("ProgramW6432") or os.environ.get("ProgramW6432") or "",
    ) if v]

    def add(path: str) -> None:
        # System folders are readable by every AppContainer already, and their ACLs can't be changed.
        if path and any(os.path.normcase(os.path.abspath(path)).startswith(sp.rstrip("\\/") + os.sep)
                        or os.path.normcase(os.path.abspath(path)) == sp for sp in system):
            return
        if path and os.path.isdir(path):
            norm = os.path.normcase(os.path.abspath(path))
            if norm not in (os.path.normcase(p) for p in out):
                out.append(os.path.abspath(path))

    if cmd:
        exe = which(str(cmd[0]), path=env.get("PATH")) if not os.path.isabs(str(cmd[0])) else str(cmd[0])
        if exe:
            add(os.path.dirname(os.path.abspath(exe)))
    add(os.path.dirname(os.path.abspath(sys.executable)))
    add(getattr(sys, "base_prefix", "") or "")
    for parts in _PROFILE_TOOLCHAINS:
        base = env.get(parts[0]) or os.environ.get(parts[0]) or ""
        if base:
            add(os.path.join(base, *parts[1:]))
    return out


def icacls_grant_args(path: str, sid: str, rights: str) -> List[str]:
    """icacls arguments: an inheritable grant for the container SID (rights "M" or "RX")."""
    return ["icacls", path, "/grant", f"*{sid}:(OI)(CI)({rights})", "/Q", "/C"]


def icacls_read_only_cmds(path: str, sid: str, is_dir: bool) -> List[List[str]]:
    """Make *path* read-only for the container. Windows doesn't enforce deny entries for an
    AppContainer's own SID against an inherited Modify grant, so instead: stop inheriting (the
    inherited entries are copied as explicit ones), drop the container's grants, grant Read &
    execute back. Other users and programs keep exactly the access they had."""
    inherit = "(OI)(CI)" if is_dir else ""
    return [
        ["icacls", path, "/inheritance:d", "/Q", "/C"],
        ["icacls", path, "/remove:g", f"*{sid}", "/Q", "/C"],
        ["icacls", path, "/grant", f"*{sid}:{inherit}(RX)", "/Q", "/C"],
    ]


def command_line(cmd: Sequence[str]) -> str:
    return subprocess.list2cmdline([str(c) for c in cmd])


def env_block(env: Dict[str, str]) -> str:
    """CreateProcessW Unicode environment block: sorted, case-insensitive, NUL separated."""
    items = sorted(((str(k), str(v)) for k, v in env.items() if k and "=" not in str(k)),
                   key=lambda kv: kv[0].upper())
    return "".join(f"{k}={v}\0" for k, v in items) + "\0"


# ---------------------------------------------------------------------------
# Win32 (only imported and run on Windows)
# ---------------------------------------------------------------------------

def _win():
    import ctypes
    from ctypes import wintypes as w

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    try:
        uenv = ctypes.WinDLL("userenv", use_last_error=True)
        uenv.CreateAppContainerProfile  # noqa: B018 (Windows 8+)
    except (OSError, AttributeError) as exc:
        raise SandboxSetupError("AppContainers need Windows 8 or newer") from exc

    class SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", w.DWORD)]

    class SECURITY_CAPABILITIES(ctypes.Structure):
        _fields_ = [("AppContainerSid", ctypes.c_void_p), ("Capabilities", ctypes.POINTER(SID_AND_ATTRIBUTES)),
                    ("CapabilityCount", w.DWORD), ("Reserved", w.DWORD)]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR), ("lpTitle", w.LPWSTR),
                    ("dwX", w.DWORD), ("dwY", w.DWORD), ("dwXSize", w.DWORD), ("dwYSize", w.DWORD),
                    ("dwXCountChars", w.DWORD), ("dwYCountChars", w.DWORD), ("dwFillAttribute", w.DWORD),
                    ("dwFlags", w.DWORD), ("wShowWindow", w.WORD), ("cbReserved2", w.WORD),
                    ("lpReserved2", ctypes.c_void_p), ("hStdInput", w.HANDLE), ("hStdOutput", w.HANDLE),
                    ("hStdError", w.HANDLE)]

    class STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", w.HANDLE), ("hThread", w.HANDLE), ("dwProcessId", w.DWORD), ("dwThreadId", w.DWORD)]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", w.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    adv.ConvertStringSidToSidW.argtypes = [w.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(w.LPWSTR)]
    uenv.CreateAppContainerProfile.argtypes = [w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, ctypes.c_void_p, w.DWORD,
                                               ctypes.POINTER(ctypes.c_void_p)]
    uenv.CreateAppContainerProfile.restype = ctypes.c_long
    uenv.DeriveAppContainerSidFromAppContainerName.argtypes = [w.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    uenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
    uenv.GetAppContainerFolderPath.argtypes = [w.LPCWSTR, ctypes.POINTER(w.LPWSTR)]
    uenv.GetAppContainerFolderPath.restype = ctypes.c_long
    k32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.POINTER(ctypes.c_size_t)]
    k32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, w.DWORD, ctypes.c_size_t, ctypes.c_void_p,
                                              ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
    k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    k32.CreateProcessW.argtypes = [w.LPCWSTR, w.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, w.BOOL, w.DWORD,
                                   ctypes.c_void_p, w.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(PROCESS_INFORMATION)]
    k32.GetStdHandle.restype = w.HANDLE
    k32.GetStdHandle.argtypes = [w.DWORD]
    k32.SetHandleInformation.argtypes = [w.HANDLE, w.DWORD, w.DWORD]
    k32.CreateJobObjectW.restype = w.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    k32.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    k32.ResumeThread.argtypes = [w.HANDLE]
    k32.TerminateProcess.argtypes = [w.HANDLE, ctypes.c_uint]
    k32.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    k32.WaitForSingleObject.restype = w.DWORD
    k32.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    k32.CloseHandle.argtypes = [w.HANDLE]
    k32.LocalFree.argtypes = [ctypes.c_void_p]

    return {"ctypes": ctypes, "w": w, "k32": k32, "adv": adv, "uenv": uenv,
            "SID_AND_ATTRIBUTES": SID_AND_ATTRIBUTES, "SECURITY_CAPABILITIES": SECURITY_CAPABILITIES,
            "STARTUPINFOEXW": STARTUPINFOEXW, "PROCESS_INFORMATION": PROCESS_INFORMATION,
            "JOBOBJECT_EXTENDED_LIMIT_INFORMATION": JOBOBJECT_EXTENDED_LIMIT_INFORMATION}


def available() -> bool:
    """True on Windows 8+ where AppContainers can be created."""
    if os.name != "nt":
        return False
    try:
        _win()
        return True
    except Exception:
        return False


def container_sid(api) -> Tuple[Any, str]:
    """(PSID, "S-1-15-2-...") of the Subway AppContainer, creating its profile the first time."""
    ctypes = api["ctypes"]
    psid = ctypes.c_void_p()
    hr = api["uenv"].CreateAppContainerProfile(CONTAINER_NAME, CONTAINER_DISPLAY, CONTAINER_DISPLAY, None, 0,
                                               ctypes.byref(psid))
    if hr != 0:
        psid = ctypes.c_void_p()
        hr2 = api["uenv"].DeriveAppContainerSidFromAppContainerName(CONTAINER_NAME, ctypes.byref(psid))
        if hr2 != 0:
            raise SandboxSetupError(f"could not create the sandbox container (0x{hr & 0xFFFFFFFF:08X})")
    text = api["w"].LPWSTR()
    if not api["adv"].ConvertSidToStringSidW(psid, ctypes.byref(text)):
        raise SandboxSetupError("could not read the sandbox container SID")
    sid = text.value
    api["k32"].LocalFree(text)
    return psid, sid


def container_temp(api, sid: str) -> str:
    ctypes = api["ctypes"]
    out = api["w"].LPWSTR()
    if api["uenv"].GetAppContainerFolderPath(sid, ctypes.byref(out)) != 0 or not out.value:
        return ""
    path = os.path.join(out.value, "Temp")
    api["ctypes"].windll.ole32.CoTaskMemFree(out)
    os.makedirs(path, exist_ok=True)
    return path


def _grants_file() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "Subway", "sandbox_grants.json")


def _load_grants() -> Dict[str, float]:
    try:
        with open(_grants_file(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_grants(grants: Dict[str, float]) -> None:
    path = _grants_file()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(grants, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def grant_key(path: str, sid: str, kind: str) -> str:
    return f"{kind}|{sid}|{os.path.normcase(os.path.abspath(path))}"


def _icacls(args: List[str]) -> Tuple[bool, str]:
    r = subprocess.run(args, capture_output=True, text=True, creationflags=0x08000000)
    msg = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or ["icacls failed"]
    return r.returncode == 0, msg[0]


def plan_grants(spec: Dict[str, Any], sid: str, tool_dirs: Sequence[str],
                done: Dict[str, float], isdir=os.path.isdir) -> List[Tuple[str, List[List[str]], bool]]:
    """(cache key, icacls args, required) for every grant not made yet. Writable roots and the
    .git deny entries are required; read grants are best effort (a folder whose ACL the user
    can't change stays unreadable, and the command reports that itself)."""
    out: List[Tuple[str, List[List[str]], bool]] = []
    for root in spec.get("write") or []:
        out.append((grant_key(root, sid, "M"), [icacls_grant_args(root, sid, "M")], True))
    for path in list(spec.get("read") or []) + list(tool_dirs):
        out.append((grant_key(path, sid, "RX"), [icacls_grant_args(path, sid, "RX")], False))
    for path in spec.get("deny_write") or []:
        out.append((grant_key(path, sid, "RO"), icacls_read_only_cmds(path, sid, isdir(path)), True))
    return [g for g in out if g[0] not in done]


def apply_grants(spec: Dict[str, Any], sid: str, tool_dirs: Sequence[str]) -> None:
    for root in spec.get("write") or []:
        os.makedirs(root, exist_ok=True)
    done = _load_grants()
    changed = False
    for key, cmds, required in plan_grants(spec, sid, tool_dirs, done):
        target = cmds[0][1]
        if not os.path.exists(target):
            continue  # e.g. a worktree without .git/hooks; checked again next run
        ok, msg = True, ""
        for args in cmds:
            ok, msg = _icacls(args)
            if not ok:
                break
        if ok:
            done[key] = 1.0
            changed = True
        elif required:
            raise SandboxSetupError(f"could not set the sandbox's access to {target}: {msg}")
    if changed:
        _save_grants(done)


def run(cmd: Sequence[str], spec: Dict[str, Any], env: Optional[Dict[str, str]] = None,
        cwd: Optional[str] = None) -> int:
    """Start *cmd* inside the AppContainer, wait for it, return its exit code."""
    if os.name != "nt":
        raise SandboxSetupError("the AppContainer sandbox runs on Windows only")
    if not cmd:
        raise SandboxSetupError("no command to run")
    api = _win()
    ctypes, w, k32, adv = api["ctypes"], api["w"], api["k32"], api["adv"]
    env = dict(os.environ if env is None else env)
    cwd = cwd or os.getcwd()

    net = str(spec.get("net") or "off")
    needs_loopback = bool(spec.get("local_ports")) or (net == "allowlist" and spec.get("proxy_port"))
    psid, sid = container_sid(api)
    if needs_loopback and not loopback_exempt():
        raise SandboxSetupError(LOOPBACK_HELP)
    apply_grants(spec, sid, toolchain_dirs(cmd, env))
    tmp = container_temp(api, sid)
    if tmp:
        env["TEMP"] = env["TMP"] = tmp

    caps = capabilities_for(net, bool(needs_loopback))
    cap_arr = (api["SID_AND_ATTRIBUTES"] * max(1, len(caps)))()
    for i, cap in enumerate(caps):
        p = ctypes.c_void_p()
        if not adv.ConvertStringSidToSidW(cap, ctypes.byref(p)):
            raise SandboxSetupError(f"bad capability SID {cap}")
        cap_arr[i].Sid = p
        cap_arr[i].Attributes = 0x00000004  # SE_GROUP_ENABLED
    sc = api["SECURITY_CAPABILITIES"]()
    sc.AppContainerSid = psid
    sc.Capabilities = ctypes.cast(cap_arr, ctypes.POINTER(api["SID_AND_ATTRIBUTES"])) if caps else None
    sc.CapabilityCount = len(caps)

    size = ctypes.c_size_t(0)
    k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
    attr = ctypes.create_string_buffer(size.value)
    if not k32.InitializeProcThreadAttributeList(attr, 1, 0, ctypes.byref(size)):
        raise SandboxSetupError(f"InitializeProcThreadAttributeList failed ({ctypes.get_last_error()})")
    PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
    if not k32.UpdateProcThreadAttribute(attr, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, ctypes.byref(sc),
                                         ctypes.sizeof(sc), None, None):
        raise SandboxSetupError(f"UpdateProcThreadAttribute failed ({ctypes.get_last_error()})")

    si = api["STARTUPINFOEXW"]()
    si.StartupInfo.cb = ctypes.sizeof(si)
    si.StartupInfo.dwFlags = 0x00000100  # STARTF_USESTDHANDLES
    handles = []
    for n in (-10, -11, -12):  # STD_INPUT/OUTPUT/ERROR_HANDLE
        h = k32.GetStdHandle(n & 0xFFFFFFFF)
        if h:
            k32.SetHandleInformation(h, 1, 1)  # HANDLE_FLAG_INHERIT (harmless if it fails)
        handles.append(h)
    si.StartupInfo.hStdInput, si.StartupInfo.hStdOutput, si.StartupInfo.hStdError = handles
    si.lpAttributeList = ctypes.cast(attr, ctypes.c_void_p)

    pi = api["PROCESS_INFORMATION"]()
    line = ctypes.create_unicode_buffer(command_line(cmd))
    block = ctypes.create_unicode_buffer(env_block(env))
    flags = 0x00080000 | 0x00000004 | 0x00000400  # EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED | UNICODE_ENV
    if not k32.CreateProcessW(None, line, None, None, True, flags, block, cwd, ctypes.byref(si), ctypes.byref(pi)):
        err = ctypes.get_last_error()
        k32.DeleteProcThreadAttributeList(attr)
        raise SandboxSetupError(f"could not start {cmd[0]} in the sandbox (Windows error {err})")
    k32.DeleteProcThreadAttributeList(attr)

    job = k32.CreateJobObjectW(None, None)
    info = api["JOBOBJECT_EXTENDED_LIMIT_INFORMATION"]()
    info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not job or not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)) \
            or not k32.AssignProcessToJobObject(job, pi.hProcess):
        k32.TerminateProcess(pi.hProcess, 1)
        raise SandboxSetupError(f"could not contain the sandboxed process (Windows error {ctypes.get_last_error()})")
    k32.ResumeThread(pi.hThread)
    k32.CloseHandle(pi.hThread)
    k32.WaitForSingleObject(pi.hProcess, 0xFFFFFFFF)
    code = w.DWORD(1)
    k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
    k32.CloseHandle(pi.hProcess)
    k32.CloseHandle(job)  # kills anything the command left running
    return int(code.value)


def loopback_exempt() -> bool:
    """Whether the Subway container may reach 127.0.0.1 (CheckNetIsolation LoopbackExempt)."""
    try:
        r = subprocess.run(["CheckNetIsolation.exe", "LoopbackExempt", "-s"], capture_output=True, text=True,
                           timeout=20, creationflags=0x08000000)
    except (OSError, subprocess.SubprocessError):
        return False
    return CONTAINER_NAME.lower() in (r.stdout or "").lower()


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 4 or args[0] != "--spec" or args[2] != "--":
        print("usage: win_sandbox.py --spec <base64 json> -- <command> [args ...]", file=sys.stderr)
        return 2
    try:
        spec = decode_spec(args[1])
        return run(args[3:], spec)
    except SandboxSetupError as exc:
        print(f"[subway sandbox] {exc}", file=sys.stderr)
        return 126


if __name__ == "__main__":
    sys.exit(main())
