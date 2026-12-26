"""Each provider's own permission / approval mode: read it, and set it from Subway.

Two kinds, both checked against the installed binaries (help text, strings, live config):
  config  the provider keeps a default mode in its own settings file, so its CLI and IDE sessions
          start in it too. The mode names come from the installed binary's --help when it is
          there (`probe`); the static list is only what that binary printed when it was checked.
            claude       ~/.claude/settings.json            permissions.defaultMode
                         + each editor's claudeCode.initialPermissionMode (the IDE extension's own start mode)
            codex        ~/.codex/config.toml               approval_policy
            opencode     ~/.config/opencode/opencode.json   permission.edit + permission.bash
            antigravity  ~/.gemini/config/config.json       userSettings.permissionPreset (agy enum)
            grok         ~/.grok/config.toml                [ui] permission_mode
            vibe         ~/.vibe/config.toml                default_approval_policy
            devin        ~/.config/devin/config.json        permission_mode
  launch  the CLI only takes the mode as a flag (cursor, copilot, kiro, kimi, qwen). Subway keeps
          the choice in SUBWAY_DIR/provider_modes.json and passes the flag when it launches the
          binary (core/mode_flags.py maps ask / auto_safe / auto_approve to that CLI's flag).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

ADAPTERS: dict[str, dict[str, Any]] = {
    "claude": {"file": ".claude/settings.json", "format": "json", "keys": ["permissions.defaultMode"],
               "default": "manual", "probe": {"bins": ["claude"], "flag": "--permission-mode"},
               "options": ["manual", "acceptEdits", "auto", "dontAsk", "bypassPermissions", "plan"]},
    "codex": {"file": ".codex/config.toml", "format": "toml", "keys": ["approval_policy"],
              "default": "on-request", "probe": {"bins": ["codex"], "flag": "--ask-for-approval"},
              "options": ["on-request", "never"]},
    "opencode": {"file": ".config/opencode/opencode.json", "format": "json",
                 "keys": ["permission.edit", "permission.bash"], "default": "ask",
                 "options": ["ask", "allow", "deny"]},
    "antigravity": {"file": ".gemini/config/config.json", "format": "json",
                    "keys": ["userSettings.permissionPreset"], "default": "AGENT_PERMISSION_PRESET_DEFAULT",
                    "options": ["AGENT_PERMISSION_PRESET_REQUEST", "AGENT_PERMISSION_PRESET_DEFAULT",
                                "AGENT_PERMISSION_PRESET_AUTO", "AGENT_PERMISSION_PRESET_TURBO"]},
    "grok": {"file": ".grok/config.toml", "format": "toml", "keys": ["ui.permission_mode"],
             "default": "default", "probe": {"bins": ["grok"], "flag": "--permission-mode"},
             "options": ["default", "acceptEdits", "auto", "dontAsk", "bypassPermissions", "plan"]},
    "vibe": {"file": ".vibe/config.toml", "format": "toml", "keys": ["default_approval_policy"],
             "default": "ask", "probe": {"bins": ["vibe"], "flag": "--approval-policy"},
             "options": ["ask", "accept-edits", "smart-approve", "auto-approve"]},
    "devin": {"file": ".config/devin/config.json", "format": "json", "keys": ["permission_mode"],
              "default": "normal", "exclude": ["autonomous"],  # needs --sandbox on every launch
              "probe": {"bins": ["devin"], "paths": [
                  "/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin",
                  "~/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin"],
                  "flag": "--permission-mode"},
              "options": ["normal", "accept-edits", "smart", "dangerous"]},
}

# CLIs that only take the mode per launch: Subway stores it and passes the flag (core/mode_flags.py).
LAUNCH: dict[str, dict[str, Any]] = {
    # (value, label, the flag Subway passes): the label stays short, it is the composer chip's text
    "cursor": {"bin": "cursor-agent", "options": [("ask", "Ask", ""), ("auto_safe", "Auto-review", "--auto-review"),
                                                  ("auto_approve", "Run everything", "--force")]},
    "copilot": {"bin": "copilot", "options": [("ask", "Ask", ""), ("auto_approve", "Allow all tools", "--allow-all-tools")]},
    "kiro": {"bin": "kiro-cli", "options": [("ask", "Ask", ""), ("auto_approve", "Trust all tools", "--trust-all-tools")]},
    "kimi": {"bin": "kimi", "options": [("ask", "Ask", ""), ("auto_safe", "Yolo", "-y"), ("auto_approve", "Never ask", "--auto")]},
    "qwen": {"bin": "qwen", "options": [("ask", "Ask", ""), ("auto_safe", "Auto-edit", "--approval-mode auto-edit"),
                                        ("auto_approve", "YOLO", "--yolo")]},
}

UNSUPPORTED: dict[str, str] = {
    "pi": "pi has no tool approval: its --approve only trusts project-local files.",
}

LABELS: dict[str, str] = {
    "manual": "Manual", "default": "Default", "acceptEdits": "Accept edits", "accept-edits": "Accept edits",
    "auto": "Auto", "dontAsk": "Don't ask", "bypassPermissions": "Bypass permissions", "plan": "Plan",
    "on-request": "Ask when needed", "never": "Never ask", "untrusted": "Ask unless trusted",
    "on-failure": "Ask on failure", "ask": "Ask", "allow": "Allow all", "deny": "Deny",
    "smart-approve": "Smart approve", "auto-approve": "Auto approve", "normal": "Normal",
    "smart": "Smart", "dangerous": "Dangerous (all tools)",
    "AGENT_PERMISSION_PRESET_REQUEST": "Request review", "AGENT_PERMISSION_PRESET_DEFAULT": "Default",
    "AGENT_PERMISSION_PRESET_AUTO": "Auto", "AGENT_PERMISSION_PRESET_TURBO": "Turbo",
}

_VALUE_RE = r"""(?:"([^"]*)"|'([^']*)'|([^\s#]+))"""
_PROBED: dict[tuple, list[str]] = {}


def _home(home: str | Path | None) -> Path:
    return Path(home).expanduser() if home else Path.home()


def _path(spec: dict[str, Any], home: str | Path | None) -> Path:
    return _home(home).joinpath(*spec["file"].split("/"))


def parse_help_values(text: str, flag: str) -> list[str]:
    """The values a CLI's --help lists for `flag`: (choices: "a", "b"), [possible values: a, b],
    '- a:' bullets, or a plain (a, b or c) list. [] when the flag or its values aren't there."""
    at = text.find(flag)
    if at < 0:
        return []
    seg = text[at + len(flag):]
    stop = re.search(r"\n\s*(?:-[A-Za-z],|--[a-z])", seg)
    seg = seg[:stop.start()] if stop else seg[:800]
    m = re.search(r"\(choices:([^)]*)\)", seg)
    if m:
        return re.findall(r'"([^"]+)"', m.group(1))
    m = re.search(r"\[possible values:([^\]]*)\]", seg)
    if m:
        return [v.strip() for v in m.group(1).split(",") if v.strip()]
    bullets = re.findall(r"(?m)^\s*- ([A-Za-z][\w-]*):", seg)
    if bullets:
        return bullets
    m = re.search(r"\(([A-Za-z][\w-]*(?:, [A-Za-z][\w-]*)*(?:,? or [A-Za-z][\w-]*))\)", seg)
    return [v.strip() for v in re.split(r",\s*(?:or\s+)?|\s+or\s+", m.group(1)) if v.strip()] if m else []


def _find_bin(probe: dict[str, Any]) -> str | None:
    for p in probe.get("paths", []):
        p = os.path.expanduser(p)
        if os.path.isfile(p):
            return p
    for name in probe.get("bins", []):
        found = shutil.which(name) or next((c for c in (os.path.expanduser(f"~/.local/bin/{name}"),)
                                            if os.path.isfile(c)), None)
        if found:
            return found
    return None


def _probe(spec: dict[str, Any]) -> list[str]:
    """Mode names from the installed binary's --help, cached per binary version (path + mtime)."""
    probe = spec.get("probe")
    if not probe:
        return []
    exe = _find_bin(probe)
    if not exe:
        return []
    try:
        key = (exe, os.stat(exe).st_mtime, probe["flag"])
    except OSError:
        return []
    if key not in _PROBED:
        try:
            out = subprocess.run([exe, "--help"], capture_output=True, text=True, timeout=8,
                                 stdin=subprocess.DEVNULL)
            _PROBED[key] = parse_help_values((out.stdout or "") + (out.stderr or ""), probe["flag"])
        except (OSError, subprocess.SubprocessError, ValueError):
            _PROBED[key] = []
    return _PROBED[key]


def _values(spec: dict[str, Any]) -> list[str]:
    vals = _probe(spec) or list(spec["options"])
    return [v for v in vals if v not in spec.get("exclude", [])]


def _options(spec: dict[str, Any]) -> list[dict[str, str]]:
    return [{"value": v, "label": LABELS.get(v, v.replace("-", " ").replace("_", " ").capitalize())}
            for v in _values(spec)]


def _launch_file() -> Path:
    from core.subway_home import subway_dir
    return Path(subway_dir()) / "provider_modes.json"


def _launch_store() -> dict[str, str]:
    try:
        data = json.loads(_launch_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def launch_mode(provider: str) -> str:
    """The Subway permission mode (ask / auto_safe / auto_approve) the user picked for a
    launch-only CLI, or "" when they haven't, so spawn keeps its own default."""
    value = str(_launch_store().get(provider) or "")
    return value if value in {o[0] for o in LAUNCH.get(provider, {}).get("options", [])} else ""


def _json_get(data: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(part)
    return data


def _json_set(data: dict, dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    for part in parts[:-1]:
        nxt = data.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            data[part] = nxt
        data = nxt
    data[parts[-1]] = value


def _split_toml_key(dotted: str) -> tuple[str, str]:
    section, _, key = dotted.rpartition(".")
    return section, key


def _toml_get(text: str, dotted: str) -> str | None:
    section, key = _split_toml_key(dotted)
    current = ""
    for line in text.splitlines():
        s = line.strip()
        m = re.match(r"^\[\s*([^\[\]]+?)\s*\]$", s)
        if m:
            current = m.group(1)
            continue
        if s.startswith("[["):
            current = None  # array tables never hold our keys
            continue
        if current == section:
            km = re.match(r"^" + re.escape(key) + r"\s*=\s*" + _VALUE_RE, s)
            if km:
                return next(g for g in km.groups() if g is not None)
    return None


def _toml_set(text: str, dotted: str, value: str) -> str:
    section, key = _split_toml_key(dotted)
    new_line = f'{key} = "{value}"'
    lines = text.splitlines()
    current = ""
    section_at = None
    first_table = None
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("["):
            if first_table is None:
                first_table = i
            m = re.match(r"^\[\s*([^\[\]]+?)\s*\]$", s)
            current = m.group(1) if m else None
            if current == section and section_at is None:
                section_at = i
            continue
        if current == section and re.match(r"^" + re.escape(key) + r"\s*=", s):
            lines[i] = new_line
            return "\n".join(lines) + "\n"
    if not section:
        at = first_table if first_table is not None else len(lines)
        lines.insert(at, new_line)
        if first_table is not None:
            lines.insert(at + 1, "")
    elif section_at is not None:
        lines.insert(section_at + 1, new_line)
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [f"[{section}]", new_line]
    return "\n".join(lines) + "\n"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".subway-bak"))
    tmp = path.with_name(path.name + ".subway-tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# The Claude Code editor extension starts new chats in its own `claudeCode.initialPermissionMode` (empty = the mode
# picked last in the editor), not in ~/.claude/settings.json. Subway writes it next to the CLI setting in every
# editor that has a user settings file. The setting has no Auto: for auto/dontAsk it is cleared, so the editor
# falls back to the last pick, and the user picks Auto there once.
IDE_KEY = "claudeCode.initialPermissionMode"
IDE_VALUES = {"manual": "manual", "default": "manual", "acceptEdits": "acceptEdits", "plan": "plan",
              "bypassPermissions": "bypassPermissions"}
EDITOR_APPS = ("Code", "Code - Insiders", "VSCodium", "Cursor", "Windsurf", "Antigravity", "Antigravity IDE", "Kiro")


def _editor_settings(home: str | Path | None = None, system: str | None = None) -> list[Path]:
    """User settings.json of each VS Code-family editor on this machine (only files that already exist)."""
    import platform
    h = _home(home)
    system = system or platform.system()
    if system == "Darwin":
        base = h / "Library" / "Application Support"
    elif system == "Windows":
        appdata = os.environ.get("APPDATA") if home is None else None
        base = Path(appdata) if appdata else h / "AppData" / "Roaming"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME") if home is None else None
        base = Path(xdg) if xdg else h / ".config"
    return [f for f in (base / app / "User" / "settings.json" for app in EDITOR_APPS) if f.is_file()]


def _jsonc_set_top(text: str, key: str, value: str | None) -> str:
    """Set or remove one top-level string key in a JSONC file (comments and trailing commas kept as they are)."""
    line = re.compile(r'(?m)^([ \t]*)"' + re.escape(key) + r'"\s*:\s*"[^"]*"(\s*,)?[ \t]*(?:\r?\n)?')
    m = line.search(text)
    if value is None:
        return text[:m.start()] + text[m.end():] if m else text
    entry = f'"{key}": {json.dumps(value)}'
    if m:
        return text[:m.start()] + m.group(1) + entry + (m.group(2) or "") + "\n" + text[m.end():]
    brace = text.find("{")
    if brace < 0:
        return "{\n  " + entry + "\n}\n"
    rest = text[brace + 1:]
    sep = "" if rest.strip().startswith("}") else ","
    return text[:brace + 1] + "\n  " + entry + sep + rest


def _sync_claude_ide(value: str, home: str | Path | None = None) -> dict[str, Any]:
    ide = IDE_VALUES.get(value)
    written: list[str] = []
    errors: list[str] = []
    for f in _editor_settings(home):
        try:
            text = f.read_text(encoding="utf-8")
            out = _jsonc_set_top(text, IDE_KEY, ide)
            if out != text:
                _atomic_write(f, out)
            written.append(str(f))
        except OSError as exc:
            errors.append(f"{f}: {exc}")
    note = "" if ide else (f"The editor has no {value} setting: new editor chats start in the mode you picked "
                           f"there last, so pick {value} once in the editor's mode menu.")
    if ide == "bypassPermissions":
        note = "The editor also needs Allow Dangerously Skip Permissions turned on in its Claude settings."
    return {"key": IDE_KEY, "value": ide or "", "files": written, "errors": errors, "note": note}


def get_mode(provider: str, home: str | Path | None = None) -> dict[str, Any]:
    if provider in LAUNCH:
        spec = LAUNCH[provider]
        picked = launch_mode(provider)
        return {"supported": True, "applies": "launch", "value": picked or "ask", "explicit": bool(picked),
                "options": [{"value": v, "label": label, "hint": flag} for v, label, flag in spec["options"]],
                "file": str(_launch_file()),
                "reason": f"{spec['bin']} takes this per launch: Subway passes the flag when it starts it."}
    spec = ADAPTERS.get(provider)
    if not spec:
        return {"supported": False, "value": None, "options": [], "file": None,
                "reason": UNSUPPORTED.get(provider, "No permission mode is known for this provider.")}
    path = _path(spec, home)
    value = None
    reason = ""
    try:
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            if spec["format"] == "json":
                value = _json_get(json.loads(text or "{}"), spec["keys"][0])
            else:
                value = _toml_get(text, spec["keys"][0])
    except (OSError, ValueError) as exc:
        reason = f"Could not read {path}: {exc}"
    return {"supported": True, "applies": "config", "value": value or spec["default"],
            "explicit": value is not None, "options": _options(spec), "file": str(path), "reason": reason}


def safe_get(provider: str, home: str | Path | None = None) -> dict[str, Any]:
    try:
        return get_mode(provider, home)
    except Exception as exc:  # a status row must never fail on this
        return {"supported": False, "value": None, "options": [], "file": None, "reason": str(exc)}


def set_payload(payload: Any) -> tuple[int, dict[str, Any]]:
    """POST /api/providers/approval {provider|key, value} -> (status, body)."""
    p = payload if isinstance(payload, dict) else {}
    provider = str(p.get("provider") or p.get("key") or "").strip()
    try:
        return 200, {"ok": True, "provider": provider, "approval": set_mode(provider, str(p.get("value") or ""))}
    except (ValueError, OSError) as exc:
        return 400, {"ok": False, "provider": provider, "error": str(exc)}


def set_mode(provider: str, value: str, home: str | Path | None = None) -> dict[str, Any]:
    if provider in LAUNCH:
        if value not in {o[0] for o in LAUNCH[provider]["options"]}:
            raise ValueError(f"{value!r} is not a {provider} permission mode.")
        store = _launch_store()
        store[provider] = value
        _atomic_write(_launch_file(), json.dumps(store, indent=2) + "\n")
        return get_mode(provider, home)
    spec = ADAPTERS.get(provider)
    if not spec:
        raise ValueError(UNSUPPORTED.get(provider, f"{provider} has no settable permission mode."))
    if value not in _values(spec):
        raise ValueError(f"{value!r} is not a {provider} permission mode.")
    path = _path(spec, home)
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if spec["format"] == "json":
        data = json.loads(text) if text.strip() else {}
        if not isinstance(data, dict):
            raise ValueError(f"{path} is not a JSON object.")
        for key in spec["keys"]:
            _json_set(data, key, value)
        out = json.dumps(data, indent=2) + "\n"
    else:
        out = text
        for key in spec["keys"]:
            out = _toml_set(out, key, value)
    _atomic_write(path, out)
    res = get_mode(provider, home)
    if provider == "claude":
        res["ide"] = _sync_claude_ide(value, home)
    return res
