"""Install/remove native Claude Code wake hooks for Subway."""

from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
from typing import Any, Dict, Optional, Tuple


def _settings_path(settings_path: Optional[str] = None) -> str:
    if settings_path:
        return os.path.expanduser(settings_path)
    return os.path.join(os.path.expanduser("~"), ".claude", "settings.json")


def _wake_wait_path() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "wake_wait.py"))


def _hook_entry() -> Dict[str, Any]:
    return {
        "type": "command",
        "command": f"{shlex.quote(sys.executable)} {shlex.quote(_wake_wait_path())}",
        "asyncRewake": True,
        "timeout": 86400,
        "rewakeSummary": "Subway event",
    }


_WAKE_EVENTS = ("SessionStart", "Stop")
# PreToolUse matters: Claude Code writes a tool result only after PostToolUse returns, so the next
# PreToolUse is the first moment that result (and the text before the next call) is on disk.
_HOOK_PUSH_EVENTS = ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "SubagentStop", "PreCompact", "SessionStart", "Notification")
_MANAGED_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "SubagentStop", "PreCompact", "Notification")


def _hook_push_entry() -> Dict[str, Any]:
    """Run the Claude hook push module from any cwd (installer-controlled opt-in)."""
    root = os.path.dirname(os.path.abspath(__file__))
    code = (
        "import sys, runpy; sys.path.insert(0, %r); "
        "runpy.run_module('manifest.hook_push', run_name='__main__') "
        "# python -m manifest.hook_push"
    ) % root
    return {
        "type": "command",
        "command": f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}",
        "timeout": 10,
    }


def _command_of(entry: Any) -> str:
    if not isinstance(entry, dict):
        return ""
    cmd = entry.get("command", "")
    return cmd if isinstance(cmd, str) else ""


def _is_wake(entry: Any) -> bool:
    return "wake_wait.py" in _command_of(entry)


def _is_hook_push(entry: Any) -> bool:
    cmd = _command_of(entry)
    return "manifest.hook_push" in cmd or "hook_push.py" in cmd


def _is_ours(entry: Any) -> bool:
    return _is_wake(entry) or _is_hook_push(entry)


def _filter_ours(group: Any) -> Any:
    if not isinstance(group, dict):
        return group
    hooks = group.get("hooks")
    if not isinstance(hooks, list):
        return group
    kept = [h for h in hooks if not _is_ours(h)]
    if kept == hooks:
        return group
    out = dict(group)
    out["hooks"] = kept
    return out


def _replace_matching(hooks: Dict[str, Any], event: str, matcher: Any, ours: Dict[str, Any]) -> None:
    """Replace entries matching *matcher* for *event* with exactly one fresh entry."""
    groups = hooks.get(event)
    if not isinstance(groups, list):
        groups = []
    new_groups = []
    for g in groups:
        if not isinstance(g, dict):
            new_groups.append(g)
            continue
        hs = g.get("hooks")
        if isinstance(hs, list):
            kept = [h for h in hs if not matcher(h)]
            if len(kept) != len(hs):
                # drop a group that only contained our old entry
                if kept:
                    ng = dict(g)
                    ng["hooks"] = kept
                    new_groups.append(ng)
                continue
        new_groups.append(g)
    new_groups.append({"hooks": [ours]})
    hooks[event] = new_groups


def _install_into(data: Dict[str, Any], hook_push: bool = True) -> Dict[str, Any]:
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    hooks = dict(hooks)
    wake = _hook_entry()
    for event in _WAKE_EVENTS:
        _replace_matching(hooks, event, _is_wake, wake)
    # First-hand transcript push for chats Subway does not start.  The user's
    # installer (claude_hooks.install) is the opt-in switch.
    if hook_push:
        push = _hook_push_entry()
        for event in _HOOK_PUSH_EVENTS:
            _replace_matching(hooks, event, _is_hook_push, push)
    out = dict(data)
    out["hooks"] = hooks
    return out


def _remove_from(data: Dict[str, Any]) -> Dict[str, Any]:
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return data
    hooks = dict(hooks)
    for event in _MANAGED_EVENTS:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        new_groups = []
        for g in groups:
            if not isinstance(g, dict):
                new_groups.append(g)
                continue
            hs = g.get("hooks")
            if isinstance(hs, list):
                kept = [h for h in hs if not _is_ours(h)]
                if len(kept) != len(hs):
                    if kept:
                        ng = dict(g)
                        ng["hooks"] = kept
                        new_groups.append(ng)
                    continue
            new_groups.append(g)
        hooks[event] = new_groups
    out = dict(data)
    out["hooks"] = hooks
    return out


def _load_settings(path: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not os.path.exists(path):
        return {}, None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
    except Exception as e:
        return None, f"Could not read settings: {e}"
    if not raw.strip():
        return {}, None
    try:
        data = json.loads(raw)
    except Exception:
        return None, "Existing settings JSON is invalid; refusing to write."
    if not isinstance(data, dict):
        return None, "Existing settings JSON must be an object; refusing to write."
    return data, None


def _atomic_write(path: str, data: Dict[str, Any]) -> None:
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def _backup(path: str) -> None:
    if os.path.exists(path):
        bak = path + ".subway-bak"
        with open(path, "rb") as src, open(bak, "wb") as dst:
            dst.write(src.read())


def install(settings_path: Optional[str] = None, hook_push: bool = True):
    path = _settings_path(settings_path)
    data, err = _load_settings(path)
    if err:
        return {"ok": False, "error": err, "path": path}
    new = _install_into(data or {}, hook_push=hook_push)
    try:
        _backup(path)
        _atomic_write(path, new)
    except Exception as e:
        return {"ok": False, "error": str(e), "path": path}
    return {"ok": True, "installed": True, "path": path}


def remove(settings_path: Optional[str] = None):
    path = _settings_path(settings_path)
    data, err = _load_settings(path)
    if err:
        return {"ok": False, "error": err, "path": path}
    new = _remove_from(data or {})
    try:
        _backup(path)
        _atomic_write(path, new)
    except Exception as e:
        return {"ok": False, "error": str(e), "path": path}
    return {"ok": True, "installed": False, "path": path}


def status(settings_path: Optional[str] = None):
    path = _settings_path(settings_path)
    data, err = _load_settings(path)
    if err or not isinstance(data, dict):
        return {"installed": False, "path": path, "error": err}
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return {"installed": False, "path": path}
    found = False
    push_found = False
    for event in _MANAGED_EVENTS:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        for g in groups:
            if not isinstance(g, dict):
                continue
            hs = g.get("hooks")
            if not isinstance(hs, list):
                continue
            if any(_is_ours(h) for h in hs):
                found = True
            if any(_is_hook_push(h) for h in hs):
                push_found = True
    return {"installed": found, "path": path, "hook_push": push_found}
