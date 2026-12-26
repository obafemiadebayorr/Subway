"""Provider install catalog and command planner.

The catalog is the single source of truth for what Subway offers to install,
how each provider is installed on each OS, and which providers need an account.
This module is pure: it never touches the network and only runs a command when
``run_install`` is explicitly called.
"""
from __future__ import annotations

import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

CATALOG_PATH = Path(__file__).with_name("install_catalog.json")

# Providers with no install.py detection key are recognised by their binary.
_BIN_FALLBACK = frozenset({"gemini", "local"})

# Where provider installers put their CLIs when that folder isn't on PATH.
_CLI_DIRS = (
    "~/.gemini/bin", "~/.antigravity/bin", "~/.local/bin", "~/.opencode/bin",
    "~/.vibe/bin", "/opt/homebrew/bin", "/usr/local/bin",
)

_OS_NAMES = {
    "darwin": "Darwin",
    "mac": "Darwin",
    "macos": "Darwin",
    "linux": "Linux",
    "windows": "Windows",
    "win": "Windows",
    "win32": "Windows",
}

_NODE_HINTS = {
    "Darwin": "Install Node.js with: brew install node",
    "Windows": "Install Node.js with: winget install OpenJS.NodeJS.LTS",
    "Linux": "Install Node.js with your package manager (for example: sudo apt install nodejs npm)",
}


def load_catalog(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Return the catalog entries in catalog order; [] when missing/corrupt."""
    try:
        with open(path or CATALOG_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        return []
    items = data.get("providers") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    return [dict(item) for item in items if isinstance(item, dict) and item.get("installable", True) is not False]


def _os_name(system: str) -> str:
    return _OS_NAMES.get(str(system or "").lower(), str(system or ""))


def _env_detected(envs: Any, key: str) -> bool:
    if not key:
        return False
    if isinstance(envs, dict):
        value = envs.get(key)
        if isinstance(value, dict):
            return bool(value.get("detected"))
        return bool(value)
    if isinstance(envs, (list, tuple, set, frozenset)):
        return key in envs
    return False


def missing_providers(envs: Any, which: Callable[[str], str | None] | None = None) -> list[dict[str, Any]]:
    """Catalog entries that are neither detected nor already on PATH.

    ``envs`` is the dict returned by ``install.detect_environments`` (a plain
    collection of keys also works). Catalog order is preserved.
    """
    if which is None:
        which = shutil.which
    missing: list[dict[str, Any]] = []
    for entry in load_catalog():
        key = str(entry.get("key") or "")
        env_key = str(entry.get("env") or "")
        detected = _env_detected(envs, env_key)
        if not detected and key in _BIN_FALLBACK:
            binary = str(entry.get("bin") or key)
            detected = bool(which(binary))
        if not detected:
            missing.append(entry)
    return missing


def _script_for(entry: dict[str, Any], system: str) -> str:
    scripts = entry.get("scripts")
    if not isinstance(scripts, dict):
        return ""
    name = _os_name(system)
    value = scripts.get(name, scripts.get(str(system), ""))
    return str(value) if isinstance(value, str) else ""


def _node_hint(system: str) -> str:
    return _NODE_HINTS.get(_os_name(system), "Install Node.js from https://nodejs.org/")


def plan_install(
    key: str,
    system: str = platform.system(),
    which: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Choose how to install one catalog entry.

    Resolution order: npm when npm is on PATH, then the OS install script, then
    a Node.js requirement. Entries with no command at all are docs-only.
    """
    if which is None:
        which = shutil.which
    entry = next((item for item in load_catalog() if item.get("key") == key), None)
    plan: dict[str, Any] = {
        "key": key,
        "name": key,
        "shown": "",
        "needs": [],
        "hint": "",
        "docs_only": "",
    }
    if entry is None:
        plan["error"] = "unknown provider"
        return plan

    plan["name"] = str(entry.get("name") or key)
    plan["tier"] = str(entry.get("tier") or "")
    plan["needs_account"] = bool(entry.get("needs_account"))
    plan["login"] = str(entry.get("login") or "")
    docs = str(entry.get("docs") or "")
    plan["docs"] = docs

    npm = entry.get("npm")
    npm_argv = [str(part) for part in npm] if isinstance(npm, list) and npm else []
    script = _script_for(entry, system)

    if npm_argv and which("npm"):
        plan["argv"] = npm_argv
        plan["shown"] = shlex.join(npm_argv)
        return plan

    if script:
        plan["script"] = script
        plan["shown"] = _shell_shown(script, system)
        return plan

    if npm_argv:
        hint = _node_hint(system)
        plan["shown"] = shlex.join(npm_argv)
        plan["needs"] = ["node"]
        plan["hint"] = hint
        return plan

    plan["docs_only"] = docs
    return plan


def _shell_shown(script: str, system: str) -> str:
    if _os_name(system) == "Windows":
        return f'powershell -NoProfile -Command "{script}"'
    return script


def _shell_argv(script: str, system: str) -> list[str]:
    if _os_name(system) == "Windows":
        return ["powershell", "-NoProfile", "-Command", script]
    shell = "bash" if shutil.which("bash") else "sh"
    return [shell, "-c", script]


def _failure_detail(result: Any) -> str:
    for attr in ("stderr", "stdout"):
        text = getattr(result, attr, "")
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        text = str(text or "").strip()
        if text:
            return text.splitlines()[-1].strip()
    return ""


def run_install(plan: dict[str, Any], runner: Callable[..., Any] = subprocess.run) -> tuple[bool, str]:
    """Run one plan and return ``(ok, message)``.

    Scripts run through bash/sh -c on POSIX and powershell on Windows.
    """
    plan = plan if isinstance(plan, dict) else {}
    name = str(plan.get("name") or plan.get("key") or "provider")
    needs = plan.get("needs") or []
    if needs:
        return False, str(plan.get("hint") or "Install Node.js first.")

    docs_only = str(plan.get("docs_only") or "")
    if docs_only:
        return False, f"No automatic install for {name}. See {docs_only}"

    argv = plan.get("argv")
    if isinstance(argv, list) and argv:
        cmd = [str(part) for part in argv]
        shown = str(plan.get("shown") or shlex.join(cmd))
        # Windows ships npm/winget as .cmd/.exe shims that a bare name in an argv list won't find.
        if platform.system() == "Windows":
            cmd[0] = shutil.which(cmd[0]) or cmd[0]
    else:
        script = str(plan.get("script") or "")
        if not script:
            return False, f"No install command for {name}."
        cmd = _shell_argv(script, platform.system())
        shown = str(plan.get("shown") or script)

    try:
        result = runner(cmd)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Install failed: {exc}"

    code = getattr(result, "returncode", result)
    if code == 0:
        return True, f"Installed {name} with: {shown}"
    detail = _failure_detail(result)
    message = f"Install failed (exit {code}): {shown}"
    if detail:
        message += f" — {detail}"
    return False, message


def _detected_keys(envs: Any) -> list[str]:
    """Env keys whose value is marked detected."""
    if not isinstance(envs, dict):
        return []
    keys: list[str] = []
    for key, value in envs.items():
        detected = value.get("detected") if isinstance(value, dict) else bool(value)
        if detected:
            keys.append(str(key))
    return keys


def setup_payload(envs: Any) -> dict[str, Any]:
    """Shape for GET /api/providers/setup."""
    missing: list[dict[str, Any]] = []
    for entry in missing_providers(envs):
        key = str(entry.get("key") or "")
        plan = plan_install(key)
        missing.append({
            "key": key,
            "name": str(entry.get("name") or key),
            "tier": str(entry.get("tier") or ""),
            "needs_account": bool(entry.get("needs_account")),
            "login": str(entry.get("login") or ""),
            "login_command": [str(a) for a in entry.get("login_command") or []],
            "login_flow": dict(entry["login_flow"]) if isinstance(entry.get("login_flow"), dict) else None,
            "docs": str(entry.get("docs") or ""),
            "shown": str(plan.get("shown") or ""),
            "docs_only": str(plan.get("docs_only") or ""),
            "needs": list(plan.get("needs") or []),
            "hint": str(plan.get("hint") or ""),
        })
    return {"detected": _detected_keys(envs), "missing": missing}


def install_payload(
    key: Any,
    *,
    runner: Callable[..., Any] = subprocess.run,
    detect: Callable[[], Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Shape for POST /api/providers/install. Never runs request-supplied commands."""
    name = str(key or "")
    entry = next((item for item in load_catalog() if item.get("key") == name), None)
    if entry is None:
        return 400, {"error": "unknown provider"}

    plan = plan_install(name)
    ok, message = run_install(plan, runner)

    detect_fn = detect
    if detect_fn is None:
        from install import detect_environments as detect_fn
    try:
        envs = detect_fn()
    except Exception:
        envs = {}

    return 200, {
        "ok": ok,
        "message": message,
        "login": str(plan.get("login") or ""),
        "login_command": [str(a) for a in entry.get("login_command") or []],
        "login_flow": dict(entry["login_flow"]) if isinstance(entry.get("login_flow"), dict) else None,
        "needs_account": bool(entry.get("needs_account")),
        "detected": _detected_keys(envs),
    }


def find_cli(name: str, which: Callable[[str], str | None] = shutil.which) -> str | None:
    """A provider CLI on PATH, or in the folders its own installer uses.

    A HUD started by an editor or at login often has a shorter PATH than the
    user's shell. The extra folders are skipped when a caller passes ``which``.
    """
    if not name:
        return None
    found = which(name)
    if not found and which is shutil.which:
        found = shutil.which(name, path=os.pathsep.join(os.path.expanduser(d) for d in _CLI_DIRS))
    return found


def update_command(entry: dict[str, Any]) -> list[str]:
    """The argv that updates this CLI: its own updater, else npm at the latest version."""
    own = entry.get("update")
    if isinstance(own, list) and own:
        return [str(a) for a in own]
    npm = entry.get("npm")
    if isinstance(npm, list) and len(npm) > 1:
        return [str(a) for a in npm[:-1]] + [f"{npm[-1]}@latest"]
    return []


def update_payload(
    key: Any,
    *,
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    version: Callable[[str], str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Shape for POST /api/providers/update. Catalog commands only, never request-supplied."""
    name = str(key or "")
    entry = next((item for item in load_catalog() if item.get("key") == name), None)
    if entry is None:
        return 400, {"error": "unknown provider"}
    label = str(entry.get("name") or name)
    cmd = update_command(entry)
    if not cmd:
        return 400, {"error": f"{label} has no update command; it updates itself or from its own app."}
    if not find_cli(str(entry.get("bin") or ""), which):
        return 200, {"ok": False, "changed": False, "message": f"{label} is not installed."}
    program = find_cli(cmd[0], which)
    if not program:
        return 200, {"ok": False, "changed": False, "message": f"Updating {label} needs {cmd[0]}, which isn't installed."}

    if version is None:
        def version(provider: str) -> str:
            from providers.status import provider_status
            return str(provider_status(provider, force=True).get("version") or "")
    run = runner
    if run is None:
        def run(argv):  # type: ignore[no-redef]
            # No terminal here: an updater that asks a question gets end-of-file, not a hang.
            return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=600, stdin=subprocess.DEVNULL)

    shown = shlex.join(cmd)
    before = version(name)
    try:
        result = run([program, *cmd[1:]])
    except subprocess.TimeoutExpired:
        return 200, {"ok": False, "changed": False, "ran": shown, "message": f"{shown} was still running after 10 minutes and was stopped."}
    except Exception as exc:
        return 200, {"ok": False, "changed": False, "ran": shown, "message": f"Couldn't run {shown}: {exc}"}
    code = getattr(result, "returncode", result)
    if code != 0:
        detail = _failure_detail(result)
        return 200, {"ok": False, "changed": False, "ran": shown,
                     "message": f"{shown} failed (exit {code})" + (f": {detail}" if detail else "")}
    after = version(name)
    changed = bool(after) and after != before
    if changed:
        message = f"{label} is now {after}" + (f" (was {before})." if before else ".")
    else:
        message = f"{label} is already on the latest version" + (f", {after}." if after else ".")
    return 200, {"ok": True, "changed": changed, "ran": shown, "before": before, "after": after, "message": message}


def uninstall_payload(
    key: Any,
    *,
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[int, dict[str, Any]]:
    """Shape for POST /api/providers/uninstall.

    Runs the catalog's ``uninstall`` argv candidates in order — package-manager
    removals first, then known binary paths. ``~`` is expanded; candidates are
    catalog-defined only, never request-supplied. Data dirs are left in place.
    """
    name = str(key or "")
    entry = next((item for item in load_catalog() if item.get("key") == name), None)
    if entry is None:
        return 400, {"error": "unknown provider"}

    candidates = entry.get("uninstall")
    if not isinstance(candidates, list) or not candidates:
        return 400, {"error": f"No uninstall method for {entry.get('name') or name}."}

    bin_name = str(entry.get("bin") or "")
    if bin_name and not which(bin_name):
        return 200, {
            "ok": True, "removed": True, "ran": [],
            "message": f"{entry.get('name') or name} is not installed.",
        }

    run = runner
    if run is None:
        def run(cmd):  # type: ignore[no-redef]
            return subprocess.run(cmd, capture_output=True, text=True, timeout=300)

    ran: list[dict[str, Any]] = []
    for cand in candidates:
        if not isinstance(cand, (list, tuple)):
            continue
        cmd = [os.path.expanduser(str(a)) for a in cand if str(a).strip()]
        if not cmd:
            continue
        if platform.system() == "Windows":
            cmd[0] = shutil.which(cmd[0]) or cmd[0]
        shown = shlex.join(cmd)
        try:
            result = run(cmd)
        except Exception as exc:
            ran.append({"command": shown, "ok": False, "detail": str(exc)})
            continue
        code = getattr(result, "returncode", result)
        ran.append({
            "command": shown,
            "ok": code == 0,
            "detail": "" if code == 0 else _failure_detail(result),
        })

    removed = bool(bin_name) and which(bin_name) is None
    label = str(entry.get("name") or name)
    if removed:
        message = f"Uninstalled {label}."
    else:
        message = f"Uninstall finished but {label} may still be on PATH."
    return 200, {"ok": removed, "removed": removed, "message": message, "ran": ran}


def _detected_any(envs: Any, which: Callable[[str], str | None] = shutil.which) -> bool:
    """True when any catalog provider is detected in ``envs`` or on PATH."""
    if envs is None:
        return False
    for entry in load_catalog():
        if _env_detected(envs, str(entry.get("env") or "")):
            return True
        if _env_detected(envs, str(entry.get("key") or "")):
            return True
        if str(entry.get("key") or "") in _BIN_FALLBACK and which(str(entry.get("bin") or "")):
            return True
    if isinstance(envs, dict):
        return any(
            bool(value.get("detected")) if isinstance(value, dict) else bool(value)
            for value in envs.values()
        )
    if isinstance(envs, (list, tuple, set, frozenset)):
        return bool(envs)
    return bool(envs)


def _key_detected(entry: dict[str, Any], envs: Any, which: Callable[[str], str | None]) -> bool:
    key = str(entry.get("key") or "")
    if _env_detected(envs, str(entry.get("env") or "")) or _env_detected(envs, key):
        return True
    return key in _BIN_FALLBACK and bool(which(str(entry.get("bin") or key)))


def _describe(entry: dict[str, Any]) -> str:
    tier = str(entry.get("tier") or "provider")
    account = "account needed" if entry.get("needs_account") else "no account needed"
    return f"{tier}, {account}"


def _print_commands(
    entries: list[dict[str, Any]],
    system: str,
    which: Callable[[str], str | None],
    out: Callable[[str], None],
) -> None:
    out("Providers Subway can install:")
    for i, entry in enumerate(entries, 1):
        plan = plan_install(str(entry.get("key") or ""), system, which)
        out(f"  [{i}] {plan['name']} ({_describe(entry)})")
        shown = str(plan.get("shown") or "")
        if plan.get("docs_only"):
            out(f"      No automatic install. See {plan['docs_only']}")
        elif shown:
            out(f"      {shown}")
        if plan.get("hint"):
            out(f"      {plan['hint']}")
    out("")
    out("To install one: python3 install.py --add-provider <name> --yes")


def _print_menu(entries: list[dict[str, Any]], out: Callable[[str], None]) -> None:
    out("Providers Subway can install:")
    for i, entry in enumerate(entries, 1):
        out(f"  [{i}] {entry.get('name') or entry.get('key')} ({_describe(entry)})")
    out("  [0] Skip")


def _install_plan(
    plan: dict[str, Any],
    runner: Callable[..., Any],
    prompt: Callable[[str], str],
    out: Callable[[str], None],
) -> bool:
    """Show one plan's command, confirm, run it, and print the login hint.

    Returns True when a command was actually attempted.
    """
    name = str(plan.get("name") or plan.get("key") or "provider")
    docs_only = str(plan.get("docs_only") or "")
    if docs_only:
        out(f"No automatic install for {name}. See {docs_only}")
        return False
    if plan.get("needs"):
        out(str(plan.get("hint") or "Install the missing requirements first."))
        return False

    out(f"Command: {plan.get('shown')}")
    try:
        answer = prompt("Run it? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        out("")
        return False
    if str(answer).strip().lower() not in ("y", "yes"):
        out("Skipped.")
        return False

    ok, message = run_install(plan, runner)
    out(("✓ " if ok else "✗ ") + message)
    login = str(plan.get("login") or "")
    if ok and login:
        out(f"Next: {login}")
    return True


def offer_providers(
    envs: Any,
    interactive: bool | None = None,
    auto_yes: bool = False,
    key: str | None = None,
    *,
    runner: Callable[..., Any] = subprocess.run,
    detect: Callable[[], Any] | None = None,
    prompt: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
    system: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> bool:
    """Offer to install a missing provider and return True if one is now detected.

    ``interactive`` defaults to ``sys.stdin.isatty()``. With no tty, or with
    ``--yes`` but no ``key``, the providers and their commands are only printed.
    A ``key`` with ``--yes`` installs that provider without asking. After an
    install the environment is re-detected through ``detect`` when supplied.
    """
    system = system or platform.system()
    key = str(key or "").strip()
    can_ask = sys.stdin.isatty() if interactive is None else bool(interactive)
    if auto_yes and not key:
        can_ask = False

    def finish() -> bool:
        fresh = detect() if detect is not None else envs
        return _detected_any(fresh, which)

    if key:
        plan = plan_install(key, system, which)
        if plan.get("error"):
            known = ", ".join(str(entry.get("key")) for entry in load_catalog())
            out(f"Unknown provider: {key}. Known providers: {known}")
            return _detected_any(envs, which)
        entry = next((item for item in load_catalog() if item.get("key") == key), {})
        if _key_detected(entry, envs, which):
            out(f"{plan['name']} is already detected.")
            return True
        if can_ask:
            if _install_plan(plan, runner, prompt, out):
                return finish()
            return _detected_any(envs, which)
        elif auto_yes:
            out(f"Command: {plan.get('shown') or plan.get('docs_only') or '(none)'}")
            ok, message = run_install(plan, runner)
            out(message)
            login = str(plan.get("login") or "")
            if ok and login:
                out(f"Next: {login}")
        else:
            _print_commands([entry] if entry else [], system, which, out)
        return finish()

    candidates = missing_providers(envs, which)
    if not candidates:
        out("All supported providers are already detected.")
        return _detected_any(envs, which)

    if not can_ask:
        _print_commands(candidates, system, which, out)
        return _detected_any(envs, which)

    _print_menu(candidates, out)
    choice: dict[str, Any] | None = None
    while choice is None:
        try:
            raw = prompt(f"Pick one [1-{len(candidates)}, 0 to skip]: ")
        except (EOFError, KeyboardInterrupt):
            out("")
            return _detected_any(envs, which)
        text = str(raw).strip()
        if text in ("", "0", "q", "Q"):
            out("Skipped.")
            return _detected_any(envs, which)
        if text.isdigit() and 1 <= int(text) <= len(candidates):
            choice = candidates[int(text) - 1]
        else:
            out(f"Enter a number from 1 to {len(candidates)}, or 0 to skip.")

    plan = plan_install(str(choice.get("key") or ""), system, which)
    if _install_plan(plan, runner, prompt, out):
        return finish()
    return _detected_any(envs, which)
