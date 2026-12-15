#!/usr/bin/env python3
"""Subway — Universal Interactive Installer & Connector.

Connects Subway across coding agent environments with full user control:
- Auto-detects installed coding agents.
- Shows disclaimer and detected paths before making any changes.
- Supports installing on ALL detected agents or SELECTING specific ones (e.g. just 2 of 3).
- Supports granular removal/disconnect per agent.

Usage:
    python3 install.py                         # Interactive install (select all or specific)
    python3 install.py --targets claude,gemini # Install only to Claude Code and Antigravity
    python3 install.py --skip opencode         # Install to all except OpenCode
    python3 install.py --yes                   # Non-interactive: connect all detected
    python3 install.py --status                # Show connection status per agent
    python3 install.py --remove opencode       # Disconnect Subway from only OpenCode
    python3 install.py --remove all            # Disconnect Subway from all agents
"""

import glob
from core import subway_home as subway_home
import workers.pi_lane as pi_lane
import claude_hooks
import json
import os
import platform
import re
import select
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple


def _atomic_write_json(path: str, data: Dict[str, Any]) -> None:
    dirname = os.path.dirname(os.path.abspath(path))
    if dirname:
        os.makedirs(dirname, exist_ok=True)

    if os.path.exists(path):
        bak_path = path + ".subway-bak"
        shutil.copy2(path, bak_path)
        mode = stat.S_IMODE(os.stat(path).st_mode)
    else:
        mode = 0o600

    fd, tmp_path = tempfile.mkstemp(dir=dirname, prefix=".subway_tmp_")
    try:
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def _load_json(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
        # A brand-new or never-populated config can be an empty file; that is a valid
        # starting state, not a parse error (Windows Antigravity ships one empty).
        if not text.strip():
            return {}
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError(f"Root of JSON in {path} must be an object, got {type(data).__name__}")
        return data
    except Exception as err:
        if isinstance(err, ValueError):
            raise
        raise ValueError(f"Could not read or parse {path}: {err}") from err


def _safe_write_marked_file(path: str, content: str, marker: str = "<!-- subway-managed -->") -> bool:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                existing = f.read()
            if marker not in existing:
                print(f"  Note: Skipping {path} (missing '{marker}' marker)")
                return False
        except Exception as e:
            print(f"  Note: Skipping {path} (could not read: {e})")
            return False

    content = content.rstrip() + "\n" + marker + "\n"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return True
    except Exception as e:
        print(f"  Note: Failed to write {path}: {e}")
        return False


def get_default_paths() -> Tuple[str, str]:
    server_dir = os.path.dirname(os.path.abspath(__file__))
    server_py = os.path.join(server_dir, "server.py")
    py_bin = sys.executable or shutil.which("python3") or shutil.which("python") or ("python" if os.name == "nt" else "/usr/bin/python3")
    return server_py, py_bin


def server_command(server_py: str, py_bin: str) -> List[str]:
    if "/_npx/" in server_py.replace("\\", "/"):
        npx = "npx.cmd" if sys.platform == "win32" else "npx"
        return [npx, "-y", "@obafemi_adebayorr/subway"]
    return [py_bin, server_py]


def _norm_cmp_path(p: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.expanduser(p)))


def _user_home() -> str:
    if os.name == "nt":
        up = os.environ.get("USERPROFILE", "").strip()
        if up:
            return up
    return os.path.expanduser("~")


def _opencode_config_dirs() -> List[str]:
    home = _user_home()
    dirs = [os.path.join(home, ".config", "opencode")]
    appdata = os.environ.get("APPDATA", "").strip()
    localappdata = os.environ.get("LOCALAPPDATA", "").strip()
    if appdata:
        dirs.append(os.path.join(appdata, "opencode"))
    if localappdata:
        dirs.append(os.path.join(localappdata, "opencode"))
    seen = set()
    out = []
    for d in dirs:
        nd = _norm_cmp_path(d)
        if nd not in seen:
            seen.add(nd)
            out.append(d)
    return out


def _opencode_config_dir() -> str:
    cands = _opencode_config_dirs()
    for d in cands:
        if os.path.exists(os.path.join(d, "opencode.json")) or os.path.exists(d):
            return d
    if os.name == "nt" and os.environ.get("APPDATA", "").strip():
        return os.path.join(os.environ["APPDATA"].strip(), "opencode")
    return cands[0]


def _opencode_data_dirs() -> List[str]:
    home = _user_home()
    dirs = [os.path.join(home, ".local", "share", "opencode")]
    localappdata = os.environ.get("LOCALAPPDATA", "").strip()
    appdata = os.environ.get("APPDATA", "").strip()
    if localappdata:
        dirs.append(os.path.join(localappdata, "opencode"))
    if appdata:
        dirs.append(os.path.join(appdata, "opencode"))
    return dirs

_CODEX_BLOCK_START = "# >>> subway (managed) >>>"
_CODEX_BLOCK_END = "# <<< subway (managed) <<<"


def _codex_home() -> str:
    return os.path.expanduser(os.environ.get("CODEX_HOME") or os.path.join(_user_home(), ".codex"))


def _codex_config_path() -> str:
    return os.path.join(_codex_home(), "config.toml")


def _grok_home() -> str:
    return os.path.expanduser(os.environ.get("GROK_HOME") or os.path.join(_user_home(), ".grok"))


def _grok_config_path() -> str:
    return os.path.join(_grok_home(), "config.toml")


def _vibe_home() -> str:
    return os.path.expanduser(os.environ.get("VIBE_HOME") or os.path.join(_user_home(), ".vibe"))


def _vibe_config_path() -> str:
    return os.path.join(_vibe_home(), "config.toml")


def _kimi_home() -> str:
    return os.path.expanduser(os.environ.get("KIMI_HOME") or os.path.join(_user_home(), ".kimi-code"))


def _kimi_config_path() -> str:
    return os.path.join(_kimi_home(), "mcp.json")


def _kiro_home() -> str:
    return os.path.expanduser(os.environ.get("KIRO_HOME") or os.path.join(_user_home(), ".kiro"))


def _kiro_config_path() -> str:
    return os.path.join(_kiro_home(), "settings", "mcp.json")


def _qwen_home() -> str:
    return os.path.expanduser(os.environ.get("QWEN_HOME") or os.path.join(_user_home(), ".qwen"))


def _qwen_config_path() -> str:
    return os.path.join(_qwen_home(), "settings.json")


def _is_codex_subway_header(stripped: str) -> bool:
    if not (stripped.startswith("[") and stripped.endswith("]")):
        return False
    inner = stripped.strip("[]")
    # Drop the trailing comment and whitespace/quotes so [mcp_servers."subway"] matches too.
    inner = inner.split("#", 1)[0]
    inner = inner.replace('"', "").replace("'", "").replace(" ", "").replace("\t", "")
    return inner == "mcp_servers.subway" or inner.startswith("mcp_servers.subway.")


def _strip_codex_subway_blocks(text: str) -> Tuple[str, bool]:
    """Remove our marked [mcp_servers.subway] block (or an unmarked legacy one)."""
    out: List[str] = []
    found = False
    skipping = ""
    for line in text.splitlines():
        stripped = line.strip()
        if skipping == "marked":
            if _CODEX_BLOCK_END in line:
                skipping = ""
            continue
        if skipping == "section":
            if stripped.startswith("[") and not _is_codex_subway_header(stripped):
                skipping = ""  # fall through: this header starts a kept section
            else:
                continue
        if _CODEX_BLOCK_START in line:
            found = True
            skipping = "marked"
            continue
        if _is_codex_subway_header(stripped):
            found = True
            skipping = "section"
            continue
        out.append(line)
    return "\n".join(out), found


def _atomic_write_text(path: str, text: str) -> None:
    dirname = os.path.dirname(os.path.abspath(path))
    if dirname:
        os.makedirs(dirname, exist_ok=True)
    mode = stat.S_IMODE(os.stat(path).st_mode) if os.path.exists(path) else 0o600
    fd, tmp_path = tempfile.mkstemp(dir=dirname, prefix=".subway_tmp_")
    try:
        with open(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def _codex_subway_block(cmd: List[str]) -> str:
    args = ", ".join(json.dumps(a, ensure_ascii=False) for a in cmd[1:])
    return "\n".join([
        _CODEX_BLOCK_START,
        "[mcp_servers.subway]",
        f"command = {json.dumps(cmd[0], ensure_ascii=False)}",
        f"args = [{args}]",
        _CODEX_BLOCK_END,
    ])


_VIBE_BLOCK_START = "# >>> subway (managed) >>>"
_VIBE_BLOCK_END = "# <<< subway (managed) <<<"


def _strip_vibe_subway_blocks(text: str) -> Tuple[str, bool]:
    """Remove our marked block and any unmarked [[mcp_servers]] table named subway."""
    lines = text.splitlines()
    out: List[str] = []
    found = False
    in_marked = False
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if _VIBE_BLOCK_START in line:
            found = True
            in_marked = True
            i += 1
            continue
        if in_marked:
            if _VIBE_BLOCK_END in line:
                in_marked = False
            i += 1
            continue
        if stripped.replace(" ", "") == "[[mcp_servers]]":
            j = i + 1
            while (
                j < len(lines)
                and not lines[j].strip().startswith("[")
                and _VIBE_BLOCK_START not in lines[j]
            ):
                j += 1
            table = lines[i:j]
            name = ""
            for row in table[1:]:
                compact = row.strip().replace(" ", "")
                if compact.startswith("name="):
                    name = compact.split("=", 1)[1].strip('"\'')
            if name in ("subway", "subway-context"):
                found = True
                i = j
                continue
            out.extend(table)
            i = j
            continue
        out.append(line)
        i += 1
    return "\n".join(out), found


def _vibe_subway_block(cmd: List[str]) -> str:
    args = ", ".join(json.dumps(a, ensure_ascii=False) for a in cmd[1:])
    return "\n".join([
        _VIBE_BLOCK_START,
        "[[mcp_servers]]",
        'name = "subway"',
        'transport = "stdio"',
        f"command = {json.dumps(cmd[0], ensure_ascii=False)}",
        f"args = [{args}]",
        _VIBE_BLOCK_END,
    ])


def _remove_vibe_subway() -> bool:
    config_path = _vibe_config_path()
    if not os.path.exists(config_path):
        return False
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        print(f"  Error updating {config_path}: {e}")
        return False
    body, found = _strip_vibe_subway_blocks(text)
    if not found:
        return False
    body = body.rstrip()
    try:
        _atomic_write_text(config_path, body + "\n" if body else "")
    except Exception as e:
        print(f"  Error updating {config_path}: {e}")
        return False
    return True


def _remove_codex_subway() -> bool:
    return _remove_toml_subway(_codex_config_path(), "Codex")


def _remove_toml_subway(config_path: str, label: str) -> bool:
    """Shared removal for TOML config homes (Codex, Grok Build)."""
    if not os.path.exists(config_path):
        return False
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        print(f"  Error updating {config_path}: {e}")
        return False
    body, found = _strip_codex_subway_blocks(text)
    if not found:
        return False
    body = body.rstrip()
    try:
        _atomic_write_text(config_path, body + "\n" if body else "")
    except Exception as e:
        print(f"  Error updating {config_path}: {e}")
        return False
    return True


def _claude_bundled_binary() -> str:
    """Claude Code that is not on PATH: the copy inside an editor's Claude Code extension, or the
    native installer's ~/.local/bin/claude(.exe)."""
    home = _user_home()
    native = [os.path.join(home, ".local", "bin", n) for n in ("claude.exe", "claude")]
    for p in native:
        if os.path.isfile(p):
            return p
    found = []
    for ide in (".vscode", ".vscode-insiders", ".antigravity-ide", ".cursor", ".windsurf",
                        ".vscode-server", ".vscode-server-insiders", ".cursor-server", ".windsurf-server"):
        for p in glob.glob(os.path.join(home, ide, "extensions", "anthropic.claude-code-*",
                                        "resources", "native-binary", "claude*")):
            if os.path.basename(p).lower() in ("claude", "claude.exe") and os.path.isfile(p):
                found.append(p)
    return max(found, key=os.path.getmtime) if found else ""


def detect_environments() -> Dict[str, Dict[str, Any]]:
    """Probes system to see which supported coding agent environments exist."""
    c_config = os.path.expanduser("~/.claude.json")
    c_bin = shutil.which("claude")
    c_projects = os.path.expanduser("~/.claude/projects")
    claude_detected = False
    claude_evidence = ""
    c_bundled = "" if c_bin else _claude_bundled_binary()
    if c_bin:
        claude_detected = True
        claude_evidence = f"claude binary on PATH ({c_bin})"
    elif c_bundled:
        claude_detected = True
        claude_evidence = f"claude bundled with an editor or installed natively ({c_bundled})"
    elif os.path.exists(c_projects):
        claude_detected = True
        claude_evidence = f"projects folder exists ({c_projects})"
    else:
        claude_evidence = "neither claude binary on PATH nor ~/.claude/projects found"

    a_config = os.path.expanduser("~/.gemini/config/mcp_config.json")
    agy_bin = os.path.join(_user_home(), ".gemini", "bin", "agy.exe" if os.name == "nt" else "agy")
    if not os.path.exists(agy_bin): agy_bin = os.path.expanduser("~/.gemini/bin/agy")
    agy_which = shutil.which("agy")
    agy_app = "/Applications/Antigravity IDE.app"
    if os.name == "nt" and not os.path.exists(agy_app):
        for _b in filter(None, [os.environ.get("LOCALAPPDATA"), os.environ.get("PROGRAMFILES")]):
            _p = os.path.join(_b, "Programs", "Antigravity IDE", "Antigravity IDE.exe")
            if os.path.exists(_p): agy_app = _p; break
    agy_brain = os.path.expanduser("~/.gemini/antigravity/brain")
    agy_detected = False
    agy_evidence = ""
    if os.path.exists(agy_bin):
        agy_detected = True
        agy_evidence = f"binary exists ({agy_bin})"
    elif agy_which:
        agy_detected = True
        agy_evidence = f"agy on PATH ({agy_which})"
    elif os.path.exists(agy_app):
        agy_detected = True
        agy_evidence = f"application exists ({agy_app})"
    elif os.path.exists(agy_brain):
        agy_detected = True
        agy_evidence = f"brain directory exists ({agy_brain})"
    else:
        agy_evidence = "none of ~/.gemini/bin/agy, agy on PATH, /Applications/Antigravity IDE.app, ~/.gemini/antigravity/brain found"

    o_config = os.path.join(_opencode_config_dir(), "opencode.json")
    o_bin2 = shutil.which("opencode2")
    o_bin = shutil.which("opencode")
    o_dbs = [os.path.join(d, "opencode.db") for d in _opencode_data_dirs()]
    o_db = next((p for p in o_dbs if os.path.exists(p)), o_dbs[0])
    opencode_detected = False
    opencode_evidence = ""
    if o_bin2:
        opencode_detected = True
        opencode_evidence = f"opencode2 on PATH ({o_bin2})"
    elif o_bin:
        opencode_detected = True
        opencode_evidence = f"opencode on PATH ({o_bin})"
    elif os.path.exists(o_db):
        opencode_detected = True
        opencode_evidence = f"database exists ({o_db})"
    else:
        opencode_evidence = "neither opencode2/opencode on PATH nor ~/.local/share/opencode/opencode.db found"

    pi_config = os.path.expanduser("~/.pi/agent/mcp.json")
    pi_which = shutil.which("pi") or shutil.which("deepai")
    pi_app = "/Applications/DeepAI Code.app"
    if os.name == "nt" and not os.path.exists(pi_app):
        for _b in filter(None, [os.environ.get("LOCALAPPDATA"), os.environ.get("PROGRAMFILES")]):
            _p = os.path.join(_b, "Programs", "DeepAI Code", "DeepAI Code.exe")
            if os.path.exists(_p): pi_app = _p; break
    pi_dir = os.path.expanduser("~/.pi")
    pi_agent_dir = os.path.expanduser("~/.pi/agent")
    pi_detected = False
    pi_evidence = ""
    if pi_which:
        pi_detected = True
        pi_evidence = f"binary on PATH ({pi_which})"
    elif os.path.exists(pi_app):
        pi_detected = True
        pi_evidence = f"application exists ({pi_app})"
    elif os.path.exists(pi_dir) or os.path.exists(pi_agent_dir):
        pi_detected = True
        pi_evidence = f"directory exists ({pi_dir if os.path.exists(pi_dir) else pi_agent_dir})"
    elif os.path.exists(os.path.expanduser("~/.deepai-code")):
        pi_userdata = os.path.expanduser("~/.deepai-code")
        pi_detected = True
        pi_evidence = f"DeepAI Code userdata exists ({pi_userdata})"
    else:
        pi_evidence = "neither pi/deepai binary on PATH, DeepAI Code app install, ~/.pi directory, nor ~/.deepai-code userdata found"

    cursor_config = os.path.expanduser("~/.cursor/mcp.json")
    cursor_app = "/Applications/Cursor.app"
    if os.name == "nt" and not os.path.exists(cursor_app):
        for _b in filter(None, [os.environ.get("LOCALAPPDATA"), os.environ.get("PROGRAMFILES")]):
            _p = os.path.join(_b, "Programs", "cursor", "Cursor.exe")
            if os.path.exists(_p): cursor_app = _p; break
    cursor_dir = os.path.expanduser("~/.cursor")
    cursor_detected = False
    cursor_evidence = ""
    if shutil.which("cursor"):
        cursor_detected = True
        cursor_evidence = f"cursor on PATH ({shutil.which('cursor')})"
    elif os.path.exists(cursor_app):
        cursor_detected = True
        cursor_evidence = f"application exists ({cursor_app})"
    elif os.path.exists(cursor_dir):
        cursor_detected = True
        cursor_evidence = f"~/.cursor directory exists ({cursor_dir})"
    elif shutil.which("grok"):
        cursor_detected = True
        cursor_evidence = "Grok Build (grok on PATH)"
    else:
        cursor_evidence = "neither cursor CLI nor /Applications/Cursor.app nor ~/.cursor found"

    codex_home = _codex_home()
    codex_config = _codex_config_path()
    codex_which = shutil.which("codex")
    codex_sessions = os.path.join(codex_home, "sessions")
    codex_detected = False
    codex_evidence = ""
    if codex_which:
        codex_detected = True
        codex_evidence = f"codex on PATH ({codex_which})"
    elif os.path.exists(codex_sessions):
        codex_detected = True
        codex_evidence = f"sessions folder exists ({codex_sessions})"
    else:
        codex_evidence = f"neither codex binary on PATH nor {codex_sessions} found"

    vibe_home = _vibe_home()
    vibe_config = _vibe_config_path()
    vibe_which = shutil.which("vibe")
    vibe_detected = False
    vibe_evidence = ""
    if vibe_which:
        vibe_detected = True
        vibe_evidence = f"vibe on PATH ({vibe_which})"
    elif os.path.exists(vibe_home):
        vibe_detected = True
        vibe_evidence = f"home directory exists ({vibe_home})"
    else:
        vibe_evidence = f"neither vibe binary on PATH nor {vibe_home} found"

    kimi_home = _kimi_home()
    kimi_config = _kimi_config_path()
    kimi_which = shutil.which("kimi")
    kimi_detected = False
    kimi_evidence = ""
    if kimi_which:
        kimi_detected = True
        kimi_evidence = f"kimi on PATH ({kimi_which})"
    elif os.path.exists(kimi_home):
        kimi_detected = True
        kimi_evidence = f"home directory exists ({kimi_home})"
    else:
        kimi_evidence = f"neither kimi binary on PATH nor {kimi_home} found"

    kiro_home = _kiro_home()
    kiro_config = _kiro_config_path()
    kiro_which = shutil.which("kiro-cli")
    kiro_detected = False
    kiro_evidence = ""
    if kiro_which:
        kiro_detected = True
        kiro_evidence = f"kiro-cli on PATH ({kiro_which})"
    elif os.path.exists(kiro_home):
        kiro_detected = True
        kiro_evidence = f"home directory exists ({kiro_home})"
    else:
        kiro_evidence = f"neither kiro-cli binary on PATH nor {kiro_home} found"

    qwen_home = _qwen_home()
    qwen_config = _qwen_config_path()
    qwen_which = shutil.which("qwen")
    qwen_detected = False
    qwen_evidence = ""
    if qwen_which:
        qwen_detected = True
        qwen_evidence = f"qwen on PATH ({qwen_which})"
    elif os.path.exists(qwen_home):
        qwen_detected = True
        qwen_evidence = f"home directory exists ({qwen_home})"
    else:
        qwen_evidence = f"neither qwen binary on PATH nor {qwen_home} found"

    devin_config = os.path.expanduser("~/.codeium/windsurf/mcp_config.json")
    devin_app = "/Applications/Devin.app"
    if os.name == "nt" and not os.path.exists(devin_app):
        for _b in filter(None, [os.environ.get("LOCALAPPDATA"), os.environ.get("PROGRAMFILES")]):
            _p = os.path.join(_b, "Programs", "Devin", "Devin.exe")
            if os.path.exists(_p): devin_app = _p; break
    devin_dir = os.path.expanduser("~/.devin")
    devin_user = os.path.expanduser("~/Library/Application Support/Devin")
    if os.name == "nt" and not os.path.exists(devin_user):
        for _b in filter(None, [os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")]):
            _p = os.path.join(_b, "Devin")
            if os.path.exists(_p): devin_user = _p; break
    devin_detected = False
    devin_evidence = ""
    if os.path.exists(devin_app):
        devin_detected = True
        devin_evidence = f"application exists ({devin_app})"
    elif os.path.exists(devin_dir):
        devin_detected = True
        devin_evidence = f"~/.devin directory exists ({devin_dir})"
    elif os.path.exists(devin_user):
        devin_detected = True
        devin_evidence = f"Devin user data exists ({devin_user})"
    else:
        devin_evidence = "neither /Applications/Devin.app nor ~/.devin found"

    copilot_config = os.path.expanduser("~/.copilot/mcp-config.json")
    copilot_dir = os.path.expanduser("~/.copilot")
    copilot_which = shutil.which("copilot")
    copilot_detected = False
    copilot_evidence = ""
    if os.path.exists(copilot_dir):
        copilot_detected = True
        copilot_evidence = f"~/.copilot directory exists ({copilot_dir})"
    elif copilot_which:
        copilot_detected = True
        copilot_evidence = f"copilot on PATH ({copilot_which})"
    else:
        copilot_evidence = "neither ~/.copilot directory nor copilot on PATH found"

    cd_config = _claude_desktop_config_path()
    cd_app = _claude_desktop_app()
    if cd_app:
        cd_detected, cd_evidence = True, f"application exists ({cd_app})"
    elif os.path.isdir(os.path.dirname(cd_config)):
        cd_detected, cd_evidence = True, f"Claude app data exists ({os.path.dirname(cd_config)})"
    else:
        cd_detected, cd_evidence = False, "no Claude desktop app or app data found"

    envs = {
        "claude": {
            "name": "Claude Code",
            "detected": claude_detected,
            "evidence": claude_evidence,
            "config": c_config,
        },
        "claude-desktop": {
            "name": "Claude app (desktop chat)",
            "detected": cd_detected,
            "evidence": cd_evidence,
            "config": cd_config,
        },
        "antigravity": {
            "name": "Antigravity (Gemini)",
            "detected": agy_detected,
            "evidence": agy_evidence,
            "config": a_config,
        },
        "opencode": {
            "name": "OpenCode (Terminal)",
            "detected": opencode_detected,
            "evidence": opencode_evidence,
            "config": o_config,
        },
        "pi": {
            "name": "pi (DeepAI Code)",
            "detected": pi_detected,
            "evidence": pi_evidence,
            "config": pi_config,
        },
        "cursor": {
            "name": "Cursor",
            "detected": cursor_detected,
            "evidence": cursor_evidence,
            "config": cursor_config,
        },
        "codex": {
            "name": "Codex",
            "detected": codex_detected,
            "evidence": codex_evidence,
            "config": codex_config,
        },
        "vibe": {
            "name": "Mistral Vibe",
            "detected": vibe_detected,
            "evidence": vibe_evidence,
            "config": vibe_config,
        },
        "kimi": {
            "name": "Kimi Code",
            "detected": kimi_detected,
            "evidence": kimi_evidence,
            "config": kimi_config,
        },
        "kiro": {
            "name": "Kiro CLI",
            "detected": kiro_detected,
            "evidence": kiro_evidence,
            "config": kiro_config,
        },
        "qwen": {
            "name": "Qwen Code",
            "detected": qwen_detected,
            "evidence": qwen_evidence,
            "config": qwen_config,
        },
        "devin": {
            "name": "Devin",
            "detected": devin_detected,
            "evidence": devin_evidence,
            "config": devin_config,
        },
        "copilot-cli": {
            "name": "Copilot CLI",
            "detected": copilot_detected,
            "evidence": copilot_evidence,
            "config": copilot_config,
        },
    }

    for v in envs.values():
        status = "Detected" if v["detected"] else "Not found"
        print(f"  {v['name']}: {status} — evidence: {v['evidence']}")

    return envs


def install_governor_adapters(repo_dir: Optional[str] = None) -> bool:
    """Install governor adapters for OpenCode (plugin) and Antigravity (hooks.json).

    Idempotent and non-destructive: merges into existing configuration.
    """
    if repo_dir is None:
        repo_dir = os.path.dirname(os.path.abspath(__file__))

    # 1. OpenCode plugin: copy or link into ~/.config/opencode/plugin/ when ~/.config/opencode exists
    opencode_dir = _opencode_config_dir()
    if os.path.exists(opencode_dir):
        plugin_dir = os.path.join(opencode_dir, "plugin")
        os.makedirs(plugin_dir, exist_ok=True)
        src_name = "opencode-governor-v1.js" if _opencode_major() == 1 else "opencode-governor.js"
        src_plugin = os.path.join(repo_dir, "adapters", src_name)
        dst_plugin = os.path.join(plugin_dir, "opencode-governor.js")
        if os.path.exists(src_plugin):
            try:
                shutil.copy2(src_plugin, dst_plugin)
            except Exception as e:
                print(f"  Warning: failed to copy opencode governor plugin: {e}")

        # 1b. OpenCode wake plugin: native wake only exists in the OpenCode 2 format.
        if _opencode_major() >= 2:
            src_wake = os.path.join(repo_dir, "adapters", "opencode-wake.js")
            dst_wake = os.path.join(plugin_dir, "opencode-wake.js")
            if os.path.exists(src_wake):
                try:
                    shutil.copy2(src_wake, dst_wake)
                except Exception as e:
                    print(f"  Warning: failed to copy opencode wake plugin: {e}")
        else:
            print("OpenCode wake needs OpenCode 2")

    # 2. Antigravity hook: add PreToolUse entry (matcher ".*") running
    #    python3 <repo>/adapters/antigravity_governor.py to ~/.gemini/config/hooks.json
    #    when that file's directory exists.
    gemini_config_dir = os.path.expanduser("~/.gemini/config")
    if os.path.exists(gemini_config_dir):
        hooks_path = os.path.join(gemini_config_dir, "hooks.json")
        try:
            hooks_data = _load_json(hooks_path)
        except Exception:
            hooks_data = {}
        if not isinstance(hooks_data, dict):
            hooks_data = {}

        agy_adapter = os.path.join(repo_dir, "adapters", "antigravity_governor.py")
        if os.name == "nt":
            hook_cmd = subprocess.list2cmdline([sys.executable or "python", agy_adapter])
        else:
            hook_cmd = f"python3 {shlex.quote(agy_adapter)}"

        governor_entry = hooks_data.get("subway-governor")
        if not isinstance(governor_entry, dict):
            governor_entry = {}

        pre_tool_list = governor_entry.get("PreToolUse")
        if not isinstance(pre_tool_list, list):
            pre_tool_list = []

        already_present = False
        for item in pre_tool_list:
            if isinstance(item, dict) and item.get("matcher") == ".*":
                for h in item.get("hooks", []):
                    if isinstance(h, dict) and "antigravity_governor.py" in h.get("command", ""):
                        h["command"] = hook_cmd
                        already_present = True
                        break

        if not already_present:
            pre_tool_list.append({
                "matcher": ".*",
                "hooks": [{"type": "command", "command": hook_cmd}],
            })

        governor_entry["PreToolUse"] = pre_tool_list
        hooks_data["subway-governor"] = governor_entry
        _atomic_write_json(hooks_path, hooks_data)

    install_manifest_hooks(repo_dir)
    return True


# Antigravity rejects the whole hooks.json if a flat event (SessionStart, Stop, PreInvocation) is grouped.
# PreInvocation replaces the undocumented UserPromptSubmit: it carries lastUserInput and can inject context.
MANIFEST_AGY_EVENTS = ("PreInvocation", "PreToolUse", "PostToolUse", "Stop", "SessionStart")
MANIFEST_AGY_TOOL_EVENTS = ("PreToolUse", "PostToolUse")


# Cursor (~/.cursor/hooks.json) and Codex (~/.codex/hooks.json) hook events that end a step.
MANIFEST_CURSOR_EVENTS = ("afterAgentResponse", "afterAgentThought", "afterShellExecution",
                          "afterFileEdit", "afterMCPExecution", "stop", "beforeSubmitPrompt")
# Copilot CLI (~/.copilot/hooks/*.json, measured on 1.0.121): sessionStart can add
# context (the thread primer); the prompt hook cannot, so it sends a follow-up.
# Its payloads carry no event name, so each command passes --event.
MANIFEST_COPILOT_EVENTS = ("sessionStart", "userPromptSubmitted")
# Devin (CLI and Desktop share it): "hooks" key in the user config, Claude Code format.
MANIFEST_DEVIN_EVENTS = ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "PostCompaction", "SessionStart")
MANIFEST_CODEX_EVENTS = ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "SubagentStop",
                         "PreCompact", "PostCompact", "SessionStart")
MANIFEST_CODEX_CONTEXT_EVENTS = ("UserPromptSubmit",)  # run in step so the thread primer can be added


def _manifest_push_command(repo_dir: str, provider: str = "", event: str = "", shell: str = "") -> str:
    """Run manifest.hook_push from any cwd with the interpreter that runs Subway.

    *provider* names the reader store to push from, for agents whose hook payload
    does not identify them (Cursor, Codex).  *event* is for payloads that carry no
    event name.  *shell* "powershell" quotes for PowerShell instead of cmd.exe."""
    repo_dir = os.path.abspath(repo_dir)  # a relative dir breaks when the agent runs hooks from another cwd
    args = ["hook_push"] + (["--provider", provider] if provider else []) + (["--event", event] if event else [])
    argv = "sys.argv = %r; " % args if len(args) > 1 else ""
    code = ("import sys, runpy; sys.path.insert(0, %r); " % repo_dir + argv +
            "runpy.run_module('manifest.hook_push', run_name='__main__')")
    py = sys.executable or ("python" if os.name == "nt" else "python3")
    if shell == "powershell":
        q = lambda s: "'" + s.replace("'", "''") + "'"
        return f"& {q(py)} -c {q(code)}"
    if os.name == "nt":
        return subprocess.list2cmdline([py, "-c", code])
    return f"{shlex.quote(py)} -c {shlex.quote(code)}"


def install_manifest_hooks(repo_dir: Optional[str] = None) -> Dict[str, bool]:
    """First-hand live Manifest push for chats Subway does not start (OpenCode 2 plugin, Antigravity hooks)."""
    repo_dir = repo_dir or os.path.dirname(os.path.abspath(__file__))
    done = {"opencode": False, "antigravity": False}
    opencode_dir = _opencode_config_dir()
    src = os.path.join(repo_dir, "adapters", "opencode-manifest.js")
    if os.path.exists(opencode_dir) and os.path.exists(src) and _opencode_major() >= 2:
        try:
            plugin_dir = os.path.join(opencode_dir, "plugin")
            os.makedirs(plugin_dir, exist_ok=True)
            with open(src, encoding="utf-8") as fh:
                text = fh.read().replace("const ROOT_PLACEHOLDER = '__SUBWAY_ROOT__';",
                                         "const ROOT_PLACEHOLDER = " + json.dumps(repo_dir) + ";")
            dst = os.path.join(plugin_dir, "opencode-manifest.js")
            tmp = dst + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, dst)
            done["opencode"] = True
        except Exception as e:
            print(f"  Warning: failed to install opencode manifest plugin: {e}")
    gemini_config_dir = os.path.expanduser("~/.gemini/config")
    if os.path.exists(gemini_config_dir):
        hooks_path = os.path.join(gemini_config_dir, "hooks.json")
        try:
            hooks_data = _load_json(hooks_path)
        except Exception:
            hooks_data = {}
        if not isinstance(hooks_data, dict):
            hooks_data = {}
        cmd = _manifest_push_command(repo_dir)
        h = {"type": "command", "command": cmd, "timeout": 10}  # tool events are grouped; the rest are flat lists
        hooks_data["subway-manifest"] = {ev: ([{"matcher": ".*", "hooks": [h]}] if ev in MANIFEST_AGY_TOOL_EVENTS else [h])
                                         for ev in MANIFEST_AGY_EVENTS}
        # Mid-run supervisor messages for Subway's agy workers (no stdin in --print): the
        # PreInvocation hook injects the queued progress-guard lines before each model call.
        nudge = os.path.abspath(os.path.join(repo_dir, "adapters", "antigravity_nudge.py"))
        if os.path.exists(nudge):
            py = sys.executable or ("python" if os.name == "nt" else "python3")
            ncmd = subprocess.list2cmdline([py, nudge]) if os.name == "nt" else f"{shlex.quote(py)} {shlex.quote(nudge)}"
            hooks_data["subway-nudge"] = {"PreInvocation": [{"type": "command", "command": ncmd, "timeout": 5}]}
        try:
            _atomic_write_json(hooks_path, hooks_data)
            done["antigravity"] = True
        except Exception as e:
            print(f"  Warning: failed to write Antigravity manifest hooks: {e}")
    done["cursor"] = _install_cursor_manifest_hooks(repo_dir)
    done["codex"] = _install_codex_manifest_hooks(repo_dir)
    done["devin"] = _install_devin_manifest_hooks(repo_dir)
    return done


def _devin_config_path() -> str:
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA", ""), "devin", "config.json")
    return os.path.expanduser("~/.config/devin/config.json")


def _install_devin_manifest_hooks(repo_dir: str) -> bool:
    """Devin hooks: {"hooks": {event: [{"matcher": "", "hooks": [{"type": "command", ...}]}]}} in its user config."""
    path = _devin_config_path()
    if not os.path.isdir(os.path.dirname(path)):
        return False
    try:
        data = _load_json(path)
    except Exception:
        return False
    if not isinstance(data, dict):
        data = {}
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    cmd = _manifest_push_command(repo_dir, "devin")
    for ev in MANIFEST_DEVIN_EVENTS:
        groups = []
        for g in hooks.get(ev) or []:
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                kept = [h for h in g["hooks"] if not _is_manifest_push(h)]
                if not kept:
                    continue
                g = {**g, "hooks": kept}
            groups.append(g)
        groups.append({"matcher": "", "hooks": [{"type": "command", "command": cmd, "timeout": 10}]})
        hooks[ev] = groups
    data["hooks"] = hooks
    try:
        _atomic_write_json(path, data)
        return True
    except Exception as e:
        print(f"  Warning: failed to write Devin manifest hooks: {e}")
        return False


def _is_manifest_push(entry: Any) -> bool:
    return isinstance(entry, dict) and "manifest.hook_push" in str(entry.get("command") or "")


def _install_cursor_manifest_hooks(repo_dir: str) -> bool:
    """Cursor agent hooks: {"version": 1, "hooks": {event: [{"command": ...}]}}."""
    base = os.path.expanduser("~/.cursor")
    if not os.path.isdir(base):
        return False
    path = os.path.join(base, "hooks.json")
    try:
        data = _load_json(path)
    except Exception:
        return False  # never overwrite a hooks file we cannot parse
    if not isinstance(data, dict):
        data = {}
    data.setdefault("version", 1)
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    cmd = _manifest_push_command(repo_dir, "cursor")
    for ev in MANIFEST_CURSOR_EVENTS:
        rows = [r for r in (hooks.get(ev) or []) if not _is_manifest_push(r)]
        rows.append({"command": cmd})
        hooks[ev] = rows
    data["hooks"] = hooks
    try:
        _atomic_write_json(path, data)
        return True
    except Exception as e:
        print(f"  Warning: failed to write Cursor manifest hooks: {e}")
        return False


def _install_copilot_manifest_hooks(repo_dir: str) -> bool:
    """Copilot CLI user hooks: ~/.copilot/hooks/subway-manifest.json, a file Subway owns.

    Format {"version": 1, "hooks": {event: [{"type": "command", "bash"|"powershell": cmd}]}}.
    sessionStart adds the thread primer; the prompt event sends a pending notice as
    a follow-up.  Neither blocks or alters the prompt.
    """
    base = os.path.expanduser("~/.copilot")
    if not os.path.isdir(base):
        return False
    key = "powershell" if os.name == "nt" else "bash"
    hooks = {ev: [{"type": "command", key: _manifest_push_command(repo_dir, "copilot", ev, key), "timeoutSec": 10}]
             for ev in MANIFEST_COPILOT_EVENTS}
    try:
        os.makedirs(os.path.join(base, "hooks"), exist_ok=True)
        _atomic_write_json(os.path.join(base, "hooks", "subway-manifest.json"), {"version": 1, "hooks": hooks})
        return True
    except Exception as e:
        print(f"  Warning: failed to write Copilot CLI manifest hooks: {e}")
        return False


def _install_codex_manifest_hooks(repo_dir: str) -> bool:
    """Codex hooks ($CODEX_HOME/hooks.json): event -> [{"hooks": [{"type": "command", ...}]}].
    Codex asks the user to trust new hooks once (/hooks) before they run."""
    base = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    if not os.path.isdir(base):
        return False
    path = os.path.join(base, "hooks.json")
    try:
        data = _load_json(path)
    except Exception:
        return False
    if not isinstance(data, dict):
        data = {}
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    cmd = _manifest_push_command(repo_dir, "codex")
    for ev in MANIFEST_CODEX_EVENTS:
        groups = []
        for g in hooks.get(ev) or []:
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                kept = [h for h in g["hooks"] if not _is_manifest_push(h)]
                if not kept:
                    continue
                g = {**g, "hooks": kept}
            groups.append(g)
        h = {"type": "command", "command": cmd, "timeout": 10}
        if ev not in MANIFEST_CODEX_CONTEXT_EVENTS:  # an async hook's output never reaches the turn
            h["async"] = True
        groups.append({"hooks": [h]})
        hooks[ev] = groups
    data["hooks"] = hooks
    try:
        _atomic_write_json(path, data)
        return True
    except Exception as e:
        print(f"  Warning: failed to write Codex manifest hooks: {e}")
        return False


def _migrate_claude_tool_names(home: str = "") -> None:
    """Subway's MCP server was renamed from subway-context: carry Claude permission rules over to mcp__subway__*."""
    base = os.path.join(home or os.path.expanduser("~"), ".claude")
    for name in ("settings.json", "settings.local.json"):
        path = os.path.join(base, name)
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            if "mcp__subway-context__" not in text:
                continue
            json.loads(text)
            with open(path + ".subway-rename.bak", "w", encoding="utf-8") as fh:
                fh.write(text)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text.replace("mcp__subway-context__", "mcp__subway__"))
        except (OSError, ValueError):
            continue


def install_claude(server_py: str, py_bin: str) -> Tuple[bool, str]:
    config_path = os.path.expanduser("~/.claude.json")
    try:
        data = _load_json(config_path)
    except ValueError as err:
        reason = str(err)
        print(f"  Error reading {config_path}: {reason}")
        return False, reason

    settings_path = os.path.expanduser("~/.claude/settings.json")
    try:
        settings_data = _load_json(settings_path)
    except ValueError as err:
        reason = str(err)
        print(f"  Error reading {settings_path}: {reason}")
        return False, reason

    base_cmd = server_command(server_py, py_bin)
    servers = data.setdefault("mcpServers", {})
    _migrate_claude_tool_names()
    servers.pop("subway-context", None)
    servers["subway"] = {
        "command": base_cmd[0],
        "args": base_cmd[1:]
    }
    _atomic_write_json(config_path, data)

    # Hook in ~/.claude/settings.json
    hooks = settings_data.setdefault("hooks", {})
    if isinstance(hooks, dict):
        if "/_npx/" in server_py.replace("\\", "/"):
            npx = "npx.cmd" if sys.platform == "win32" else "npx"
            base = [npx, "-y", "@obafemi_adebayorr/subway"]
        else:
            base = [py_bin, server_py]
        # Windows gets command + args (no shell); see claude_hooks.hook_command.
        hook_cmd, hook_prompt_cmd, hook_precompact_cmd, hook_session_cmd = (
            claude_hooks.hook_command(base + [verb])
            for verb in ("hook-guard", "hook-prompt", "hook-precompact", "hook-session"))
        _cmd_of = claude_hooks._command_of

        # Remove existing subway hooks and drop entries left empty
        for event, entries in list(hooks.items()):
            if not isinstance(entries, list):
                continue
            cleaned = []
            for entry in entries:
                if isinstance(entry, dict) and "hooks" in entry and isinstance(entry["hooks"], list):
                    remaining_hooks = [
                        h for h in entry["hooks"]
                        if isinstance(h, dict) and not (
                            "hook-guard" in _cmd_of(h) or "hook-prompt" in _cmd_of(h) or "hook-precompact" in _cmd_of(h) or "hook-session" in _cmd_of(h)
                        )
                    ]
                    if remaining_hooks:
                        entry_copy = dict(entry)
                        entry_copy["hooks"] = remaining_hooks
                        cleaned.append(entry_copy)
                elif isinstance(entry, dict):
                    cmd = _cmd_of(entry)
                    if not ("hook-guard" in cmd or "hook-prompt" in cmd or "hook-precompact" in cmd or "hook-session" in cmd):
                        cleaned.append(entry)
                else:
                    cleaned.append(entry)
            hooks[event] = cleaned

        pre_tool = hooks.setdefault("PreToolUse", [])
        if isinstance(pre_tool, list):
            pre_tool.append({
                "matcher": "*",
                "hooks": [{"type": "command", **hook_cmd}],
            })

        user_prompt = hooks.setdefault("UserPromptSubmit", [])
        if isinstance(user_prompt, list):
            user_prompt.append({
                "hooks": [{"type": "command", **hook_prompt_cmd}],
            })

        pre_compact = hooks.setdefault("PreCompact", [])
        if isinstance(pre_compact, list):
            pre_compact.append({
                "hooks": [{"type": "command", **hook_precompact_cmd}],
            })

        session_start = hooks.setdefault("SessionStart", [])
        if isinstance(session_start, list):
            session_start.append({
                "hooks": [{"type": "command", **hook_session_cmd}],
            })

        _atomic_write_json(settings_path, settings_data)

    # Native asyncRewake hook (replaces the channel push); never fail install.
    try:
        claude_hooks.install(settings_path)
    except Exception as err:
        print(f"  Warning: could not install Claude wake hook: {err}")

    install_governor_adapters()

    # Keyboard / slash command listeners (~/.claude/commands/)
    cmds_dir = os.path.expanduser("~/.claude/commands")
    _safe_write_marked_file(
        os.path.join(cmds_dir, "opencode.md"),
        "Read the latest decisions and files modified by OpenCode terminal agent via Subway:\n"
        "Call MCP tool `read_chat(chat_id=\"@opencode\", mode=\"decisions\", since=\"last\")` and summarize the results.\n"
    )
    _safe_write_marked_file(
        os.path.join(cmds_dir, "gemini.md"),
        "Read the latest decisions and files modified by the Antigravity/Gemini session via Subway:\n"
        "Call MCP tool `read_chat(chat_id=\"@agy-latest\", mode=\"decisions\", since=\"last\")` and summarize the results.\n"
    )
    _safe_write_marked_file(
        os.path.join(cmds_dir, "subway.md"),
        "List all active agent stations and highlights across Claude Code, Antigravity, and OpenCode:\n"
        "Call MCP tool `list_chats()` and present the active lines.\n"
    )

    return True, f"Connected in {config_path} & commands synced"


def _claude_desktop_config_path() -> str:
    """Claude desktop app's MCP config: macOS Application Support, Windows %APPDATA%, Linux ~/.config."""
    if sys.platform == "darwin":
        return os.path.join(_user_home(), "Library", "Application Support", "Claude", "claude_desktop_config.json")
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.join(_user_home(), "AppData", "Roaming")
        return os.path.join(base, "Claude", "claude_desktop_config.json")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(_user_home(), ".config")
    return os.path.join(base, "Claude", "claude_desktop_config.json")


def _claude_desktop_app() -> str:
    """Path of an installed Claude desktop app, or ""."""
    cands = []
    if sys.platform == "darwin":
        cands += ["/Applications/Claude.app", os.path.join(_user_home(), "Applications", "Claude.app")]
    elif os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or ""
        if local:
            cands += [os.path.join(local, "AnthropicClaude", "claude.exe"), os.path.join(local, "Programs", "Claude", "Claude.exe")]
    for c in cands:
        if os.path.exists(c):
            return c
    return ""


def install_claude_desktop(server_py: str, py_bin: str) -> Tuple[bool, str]:
    """Register Subway as a local MCP server in the Claude desktop app (its chat, not Claude Code)."""
    config_path = _claude_desktop_config_path()
    try:
        data = _load_json(config_path)
    except ValueError as err:
        reason = str(err)
        print(f"  Error reading {config_path}: {reason}")
        return False, reason
    base_cmd = list(server_command(server_py, py_bin))
    # A GUI app does not get the login shell's PATH, so the command must be an absolute path.
    if not os.path.isabs(base_cmd[0]):
        base_cmd[0] = shutil.which(base_cmd[0]) or base_cmd[0]
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers.pop("subway-context", None)
    servers["subway"] = {"command": base_cmd[0], "args": base_cmd[1:]}
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    _atomic_write_json(config_path, data)
    return True, f"Registered in {config_path}; quit and reopen the Claude app to load it"


def install_antigravity(server_py: str, py_bin: str) -> Tuple[bool, str]:
    config_path = os.path.expanduser("~/.gemini/config/mcp_config.json")
    try:
        data = _load_json(config_path)
    except ValueError as err:
        reason = str(err)
        print(f"  Error reading {config_path}: {reason}")
        return False, reason

    base_cmd = server_command(server_py, py_bin)
    servers = data.setdefault("mcpServers", {})
    servers.pop("subway-context", None)
    servers["subway"] = {
        "command": base_cmd[0],
        "args": base_cmd[1:]
    }
    _atomic_write_json(config_path, data)

    # Antigravity visual @ skills (~/.gemini/config/skills/)
    skills_base = os.path.expanduser("~/.gemini/config/skills")
    for s_name, s_desc, s_call in (
        ("opencode", "Subway connector to OpenCode terminal agent.", 'read_chat(chat_id="@opencode", mode="decisions", since="last")'),
        ("claude", "Subway connector to Claude Code.", 'read_chat(chat_id="@claude-latest", mode="decisions", since="last")'),
        ("subway", "Subway multi-window agent transit system.", "list_chats()"),
    ):
        s_file = os.path.join(skills_base, s_name, "SKILL.md")
        s_content = (
            f"---\nname: {s_name}\ndescription: {s_desc}\n---\n\n"
            f"# {s_name.capitalize()} Transit Connector\n\n"
            f"When mentioned or invoked with `@{s_name}`, call Subway MCP tool `{s_call}`.\n"
        )
        _safe_write_marked_file(s_file, s_content)

    # Lifecycle hook: guard & read-budget gate
    if "/_npx/" in server_py.replace("\\", "/"):
        npx = "npx.cmd" if sys.platform == "win32" else "npx"
        argv = [npx, "-y", "@obafemi_adebayorr/subway", "hook-guard"]
    else:
        argv = [py_bin, server_py, "hook-guard"]
    # Windows: cmd.exe-style quoting (as the governor hook above), not POSIX single quotes.
    hook_cmd = subprocess.list2cmdline(argv) if os.name == "nt" else " ".join(shlex.quote(a) for a in argv)

    hooks_path = os.path.expanduser("~/.gemini/config/hooks.json")
    try:
        hooks_data = _load_json(hooks_path)
    except Exception:
        hooks_data = {}
    if not isinstance(hooks_data, dict):
        hooks_data = {}
    hooks_data["subway-guard"] = {
        "PreToolUse": [
            {
                "matcher": "*",
                "hooks": [{"type": "command", "command": hook_cmd}],
            }
        ]
    }
    _atomic_write_json(hooks_path, hooks_data)

    return True, f"Connected in {config_path}, @ skills synced & guard hook registered"


def _opencode_major() -> int:
    """Major version of the installed opencode CLI (opencode --version -> 'opencode v2.3.0' or '2.3.0'); 0 when unknown."""
    import re
    import shutil
    import subprocess

    exe = shutil.which("opencode") or shutil.which("opencode.cmd")
    if not exe:
        return 0
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
    except Exception:
        return 0
    if proc.returncode != 0:
        return 0
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    match = re.search(r"(\d+)\.\d+", output)
    return int(match.group(1)) if match else 0


def install_opencode(server_py: str, py_bin: str) -> Tuple[bool, str]:
    oc_dir = _opencode_config_dir()
    jsonc_path = os.path.join(oc_dir, "opencode.jsonc")
    if os.path.exists(jsonc_path):
        print(f"  Note: {jsonc_path} exists; leaving it unmodified.")

    config_path = os.path.join(oc_dir, "opencode.json")
    try:
        data = _load_json(config_path)
    except ValueError as err:
        reason = str(err)
        print(f"  Error reading {config_path}: {reason}")
        return False, reason

    base_cmd = server_command(server_py, py_bin)
    entry = {"type": "local", "command": base_cmd}
    mcp_obj = data.setdefault("mcp", {})
    major = _opencode_major()
    if major == 1 and not isinstance(mcp_obj.get("servers"), dict):
        mcp_obj.pop("subway-context", None)
        mcp_obj["subway"] = entry          # v1 shape
    else:
        servers = mcp_obj.setdefault("servers", {})   # v2 (and unknown: current default)
        servers.pop("subway-context", None)
        servers["subway"] = entry
        if major >= 2:
            mcp_obj.pop("subway", None)    # a stale v1-shape entry would be read as a server named "subway" with v2 keys
    _atomic_write_json(config_path, data)

    # Sync initial agent stubs
    try:
        sys.path.insert(0, os.path.dirname(server_py))
        from server import _sync_opencode_agent_stubs
        _sync_opencode_agent_stubs()
    except Exception:
        pass

    return True, f"Connected in {config_path} & stubs synced"


def install_copilot_cli(server_py: str, py_bin: str) -> Tuple[bool, str]:
    config_path = os.path.expanduser("~/.copilot/mcp-config.json")
    try:
        data = _load_json(config_path)
    except ValueError as err:
        reason = str(err)
        print(f"  Error reading {config_path}: {reason}")
        return False, reason

    cmd = server_command(server_py, py_bin)
    mcp_servers = data.get("mcpServers")
    if not isinstance(mcp_servers, dict):
        mcp_servers = {}
        data["mcpServers"] = mcp_servers
    mcp_servers.pop("subway-context", None)
    mcp_servers["subway"] = {
        "type": "local",
        "command": cmd[0],
        "args": cmd[1:],
        "tools": ["*"],
    }
    _atomic_write_json(config_path, data)
    try:
        _install_copilot_manifest_hooks(os.path.dirname(os.path.abspath(__file__)))
    except Exception:
        pass
    return True, config_path


def _sync_deepai_models(agent_dirs: List[str]) -> str:
    """Configures direct upstream routing for DeepAI Code models in models.json.

    DeepAI Code's local Electron proxy (http://127.0.0.1:<port>) can fail on Wi-Fi
    due to Node.js 18+ dual-stack timeouts. Syncing the authenticated API key from
    ~/.deepai-code/userdata/secrets/deepai-account.bin directly into models.json
    allows the headless pi CLI to route directly to https://api.deepai.org/deepai_code.
    """
    home = os.path.expanduser("~")
    secret_candidates = glob.glob(os.path.join(home, ".deepai-code", "userdata", "*", "deepai-account.bin")) + \
                        glob.glob(os.path.join(home, ".deepai-code", "userdata", "secrets", "deepai-account.bin"))
    api_key = ""
    for sc in secret_candidates:
        if os.path.isfile(sc):
            try:
                with open(sc, "r", encoding="utf-8") as f:
                    sec_data = json.load(f)
                    if isinstance(sec_data, dict) and sec_data.get("apiKey"):
                        api_key = str(sec_data["apiKey"]).strip()
                        break
            except Exception:
                continue

    if not api_key:
        return ""

    subway_pi = os.path.join(subway_home.subway_dir(home), "pi")
    os.makedirs(subway_pi, exist_ok=True)
    all_dirs = [subway_pi] + list(agent_dirs)

    # Seed subway_pi models.json from agent dirs if missing
    subway_models = os.path.join(subway_pi, "models.json")
    if not os.path.isfile(subway_models):
        for d in agent_dirs:
            src = os.path.join(d, "models.json")
            if os.path.isfile(src):
                try:
                    shutil.copy2(src, subway_models)
                    break
                except Exception:
                    pass

    updated = []
    for d in all_dirs:
        mpath = os.path.join(d, "models.json")
        if not os.path.isfile(mpath):
            continue
        try:
            with open(mpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                continue
            provs = data.get("providers") or {}
            deepai_prov = provs.get("deepai")
            if isinstance(deepai_prov, dict):
                catalog = pi_lane.app_catalog(home) or deepai_prov
                provs["deepai"] = pi_lane.build_provider(api_key, catalog)
                data["providers"] = provs
                _atomic_write_json(mpath, data)
                updated.append(mpath)
        except Exception:
            continue

    return f"; synced direct DeepAI credentials to {', '.join(updated)}" if updated else ""


def _pi_budget_guard_config_path() -> str:
    subway_dir = subway_home.subway_dir()
    return os.path.join(subway_dir, "pi_budget_guard.json")


def install_pi(server_py: str, py_bin: str) -> Tuple[bool, str]:
    config_path = os.path.expanduser("~/.pi/agent/mcp.json")
    try:
        data = _load_json(config_path)
    except ValueError as err:
        reason = str(err)
        print(f"  Error reading {config_path}: {reason}")
        return False, reason

    base_cmd = server_command(server_py, py_bin)
    servers = data.setdefault("mcpServers", {})
    servers.pop("subway-context", None)
    servers["subway"] = {
        "command": base_cmd[0],
        "args": base_cmd[1:]
    }
    _atomic_write_json(config_path, data)

    # Register subway-wake extension wherever the running pi discovers extensions.
    # extensions.md names ~/.pi/agent/extensions, but that is only the OSS default:
    # extension discovery follows the agent dir, and DeepAI Code relocates it via
    # PI_CODING_AGENT_DIR (~/.deepai-code/userdata/<app>/pi/<app>). Installing only
    # into the OSS path meant the extension was never loaded by the app at all — no
    # wake, no budget gate. Install into every plausible agent dir; a stray copy in the
    # OSS path is harmless, a missing copy in the real one breaks the feature silently.
    ext_src = os.path.join(os.path.dirname(os.path.abspath(server_py)), "extensions", "subway-wake.js")
    ext_dst_dirs = [os.path.expanduser("~/.pi/agent/extensions")]
    override = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
    if override:
        ext_dst_dirs.insert(0, os.path.join(os.path.expanduser(override), "extensions"))
    try:
        from models.local import pi_agent_dir

        discovered = os.path.join(pi_agent_dir(), "extensions")
        if _norm_cmp_path(discovered) not in {_norm_cmp_path(x) for x in ext_dst_dirs}:
            ext_dst_dirs.insert(0, discovered)
    except Exception:
        pass
    # Every app-managed pi dir too: discovery only sees the app's dir while its proxy
    # is up, so installing with the app closed left the app on a stale copy.
    for app_pi in glob.glob(os.path.join(os.path.expanduser("~"), ".deepai-code", "userdata", "*", "pi", "*")):
        cand = os.path.join(app_pi, "extensions")
        if os.path.isdir(app_pi) and _norm_cmp_path(cand) not in {_norm_cmp_path(x) for x in ext_dst_dirs}:
            ext_dst_dirs.append(cand)
    ext_msg = ""
    written = []
    if os.path.exists(ext_src):
        for ext_dst_dir in ext_dst_dirs:
            try:
                os.makedirs(ext_dst_dir, exist_ok=True)
                ext_dst = os.path.join(ext_dst_dir, "subway-wake.js")
                shutil.copy2(ext_src, ext_dst)
                written.append(ext_dst)
            except OSError:
                continue
        ext_msg = (f"; wake extension registered at {', '.join(written)}" if written
                   else "; couldn't write the wake extension")
    else:
        ext_msg = f"; wake extension source not found at {ext_src}"

    # Budget guard config for the pi extension (read by subway-wake.js handlers).
    # Idempotent: overwrites with current server/py/subway paths.
    budget_msg = ""
    try:
        budget_cfg_path = _pi_budget_guard_config_path()
        budget_cfg = {
            "server_py": os.path.abspath(server_py),
            "py_bin": py_bin,
            "subway_dir": subway_home.subway_dir(),
        }
        _atomic_write_json(budget_cfg_path, budget_cfg)
        budget_msg = f"; budget guard config written to {budget_cfg_path}"
    except Exception as e:
        budget_msg = f"; budget guard config failed: {e}"

    # Sync authenticated DeepAI credentials to bypass local proxy timeouts on Wi-Fi.
    deepai_msg = ""
    try:
        agent_dirs = [os.path.dirname(d) for d in ext_dst_dirs]
        deepai_msg = _sync_deepai_models(agent_dirs)
    except Exception as e:
        deepai_msg = f"; deepai sync failed: {e}"

    # Terminal capture hook (termishare parity): installs the shell rc hook that
    # reports command events to the HUD. Idempotent (terminals.install_hook strips
    # and re-adds its marked block). install_claude/install_opencode in install.py
    # do not currently call terminals.install_hook; install_pi adds it for
    # DeepAI/pi parity as specified.
    hook_msg = ""
    try:
        import terminals as _terminals

        hook_msg = f"; terminal hook: {_terminals.install_hook()}"
    except Exception as e:
        hook_msg = f"; terminal hook install failed: {e}"

    return True, f"Connected in {config_path}{ext_msg}{budget_msg}{deepai_msg}{hook_msg}"


def install_cursor(server_py: str, py_bin: str) -> Tuple[bool, str]:
    config_path = os.path.expanduser("~/.cursor/mcp.json")
    try:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
        data = _load_json(config_path)
    except ValueError as err:
        reason = str(err)
        print(f"  Error reading {config_path}: {reason}")
        return False, reason

    base_cmd = server_command(server_py, py_bin)
    servers = data.setdefault("mcpServers", {})
    servers.pop("subway-context", None)
    servers["subway"] = {
        "command": base_cmd[0],
        "args": base_cmd[1:]
    }
    _atomic_write_json(config_path, data)

    # Write Subway skill in ~/.cursor/skills-cursor if directory exists
    skills_dir = os.path.expanduser("~/.cursor/skills-cursor")
    if os.path.exists(skills_dir):
        subway_skill = os.path.join(skills_dir, "subway", "SKILL.md")
        content = (
            "---\nname: subway\ndescription: Subway multi-window agent transit system.\n---\n\n"
            "# Subway Connector\n\n"
            "Use Subway to read decisions and changes from other coding agents:\n"
            "- `read_chat(chat_id=\"@claude-latest\", mode=\"decisions\")`\n"
            "- `read_chat(chat_id=\"@agy-latest\", mode=\"decisions\")`\n"
            "- `list_chats()` to list active sessions across agents.\n"
        )
        _safe_write_marked_file(subway_skill, content)

    # Cursor install also connects Grok Build when it is present.
    grok_msg = ""
    try:
        grok_bin = shutil.which("grok")
    except (AttributeError, OSError):
        # which() can fail when the host OS and the reported platform disagree.
        grok_bin = None
    if grok_bin or os.path.exists(os.path.expanduser("~/.grok/config.toml")) or os.environ.get("GROK_HOME"):
        try:
            g_ok, g_msg = install_grok(server_py, py_bin)
            grok_msg = f"; Grok Build: {g_msg}" if g_ok else f"; Grok Build not connected: {g_msg}"
        except Exception as e:
            grok_msg = f"; Grok Build not connected: {e}"
    return True, f"Connected in {config_path}{grok_msg}"


def install_codex(server_py: str, py_bin: str) -> Tuple[bool, str]:
    """Write a marked [mcp_servers.subway] table into $CODEX_HOME/config.toml.

    The rest of the TOML is preserved verbatim; re-running replaces the marked
    block (or a legacy unmarked subway table) instead of duplicating it. The
    pre-install file is backed up once to config.toml.subway-bak.
    """
    config_path = _codex_config_path()
    try:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
        text = ""
        if os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                text = f.read()
    except OSError as err:
        reason = str(err)
        print(f"  Error reading {config_path}: {reason}")
        return False, reason

    cmd = server_command(server_py, py_bin)
    body, _found = _strip_codex_subway_blocks(text)
    body = body.rstrip()
    block = _codex_subway_block(cmd)
    new_text = f"{body}\n\n{block}\n" if body else f"{block}\n"

    try:
        bak_path = config_path + ".subway-bak"
        if os.path.exists(config_path) and not os.path.exists(bak_path):
            shutil.copy2(config_path, bak_path)
        _atomic_write_text(config_path, new_text)
    except OSError as err:
        reason = str(err)
        print(f"  Error writing {config_path}: {reason}")
        return False, reason
    return True, f"Connected in {config_path}"


def install_grok(server_py: str, py_bin: str) -> Tuple[bool, str]:
    """Write a marked [mcp_servers.subway] table into $GROK_HOME/config.toml.

    Modelled on install_codex: the rest of the TOML is preserved verbatim;
    re-running replaces the marked block (or a legacy unmarked subway table)
    instead of duplicating it. The pre-install file is backed up once to
    config.toml.subway-bak.
    """
    config_path = _grok_config_path()
    try:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
        text = ""
        if os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                text = f.read()
    except OSError as err:
        reason = str(err)
        print(f"  Error reading {config_path}: {reason}")
        return False, reason

    cmd = server_command(server_py, py_bin)
    body, _found = _strip_codex_subway_blocks(text)
    body = body.rstrip()
    block = _codex_subway_block(cmd)
    new_text = f"{body}\n\n{block}\n" if body else f"{block}\n"

    try:
        bak_path = config_path + ".subway-bak"
        if os.path.exists(config_path) and not os.path.exists(bak_path):
            shutil.copy2(config_path, bak_path)
        _atomic_write_text(config_path, new_text)
    except OSError as err:
        reason = str(err)
        print(f"  Error writing {config_path}: {reason}")
        return False, reason
    return True, f"Connected in {config_path}"


def install_vibe(server_py: str, py_bin: str) -> Tuple[bool, str]:
    """Write a marked [[mcp_servers]] table into $VIBE_HOME/config.toml.

    Modelled on install_grok: other entries are preserved verbatim; re-running
    replaces the marked block (or an unmarked subway table) instead of
    duplicating it. The pre-install file is backed up once to
    config.toml.subway-bak.
    """
    config_path = _vibe_config_path()
    try:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
        text = ""
        if os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                text = f.read()
    except OSError as err:
        reason = str(err)
        print(f"  Error reading {config_path}: {reason}")
        return False, reason

    cmd = server_command(server_py, py_bin)
    body, _found = _strip_vibe_subway_blocks(text)
    body = body.rstrip()
    block = _vibe_subway_block(cmd)
    new_text = f"{body}\n\n{block}\n" if body else f"{block}\n"

    try:
        bak_path = config_path + ".subway-bak"
        if os.path.exists(config_path) and not os.path.exists(bak_path):
            shutil.copy2(config_path, bak_path)
        _atomic_write_text(config_path, new_text)
    except OSError as err:
        reason = str(err)
        print(f"  Error writing {config_path}: {reason}")
        return False, reason
    return True, f"Connected in {config_path}"


def _write_json_backup_once(path: str, data: Dict[str, Any]) -> None:
    dirname = os.path.dirname(os.path.abspath(path))
    if dirname:
        os.makedirs(dirname, exist_ok=True)
    if os.path.exists(path):
        bak_path = path + ".subway-bak"
        if not os.path.exists(bak_path):
            shutil.copy2(path, bak_path)
        mode = stat.S_IMODE(os.stat(path).st_mode)
    else:
        mode = 0o600
    fd, tmp_path = tempfile.mkstemp(dir=dirname, prefix=".subway_tmp_")
    try:
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def _install_json_mcp(config_path: str, server_py: str, py_bin: str) -> Tuple[bool, str]:
    """Write mcpServers.subway into a JSON config, keeping other servers/keys.

    Modelled on install_vibe: other entries are preserved; re-running replaces
    the subway entry instead of duplicating it. The pre-install file is backed
    up once to <config>.subway-bak.
    """
    try:
        data = _load_json(config_path)
    except ValueError as err:
        reason = str(err)
        print(f"  Error reading {config_path}: {reason}")
        return False, reason
    cmd = server_command(server_py, py_bin)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers.pop("subway-context", None)
    servers["subway"] = {"command": cmd[0], "args": cmd[1:]}
    try:
        _write_json_backup_once(config_path, data)
    except OSError as err:
        reason = str(err)
        print(f"  Error writing {config_path}: {reason}")
        return False, reason
    return True, f"Connected in {config_path}"


def _remove_json_mcp(config_path: str) -> bool:
    """Remove mcpServers.subway from a JSON config; other servers/keys stay."""
    if not os.path.exists(config_path):
        return False
    try:
        data = _load_json(config_path)
    except ValueError:
        return False
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or "subway" not in servers:
        return False
    del servers["subway"]
    try:
        _write_json_backup_once(config_path, data)
    except OSError:
        return False
    return True


def install_kimi(server_py: str, py_bin: str) -> Tuple[bool, str]:
    """Write mcpServers.subway into $KIMI_HOME/mcp.json (default ~/.kimi-code/mcp.json)."""
    return _install_json_mcp(_kimi_config_path(), server_py, py_bin)


def install_kiro(server_py: str, py_bin: str) -> Tuple[bool, str]:
    """Write mcpServers.subway into $KIRO_HOME/settings/mcp.json (default ~/.kiro/settings/mcp.json)."""
    return _install_json_mcp(_kiro_config_path(), server_py, py_bin)


def install_qwen(server_py: str, py_bin: str) -> Tuple[bool, str]:
    """Write mcpServers.subway into $QWEN_HOME/settings.json (default ~/.qwen/settings.json)."""
    return _install_json_mcp(_qwen_config_path(), server_py, py_bin)


def install_devin(server_py: str, py_bin: str) -> Tuple[bool, str]:
    config_path = os.path.expanduser("~/.codeium/windsurf/mcp_config.json")
    targets = [config_path]
    devin_dir = os.path.expanduser("~/.config/devin")
    if os.path.exists(devin_dir):
        targets.append(os.path.join(devin_dir, "mcp_config.json"))

    base_cmd = server_command(server_py, py_bin)
    written = []
    first_err = ""
    for path in targets:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            data = _load_json(path)
        except ValueError as err:
            reason = str(err)
            print(f"  Error reading {path}: {reason}")
            if not first_err:
                first_err = reason
            continue

        servers = data.setdefault("mcpServers", {})
        servers.pop("subway-context", None)
        servers["subway"] = {
            "command": base_cmd[0],
            "args": base_cmd[1:]
        }
        _atomic_write_json(path, data)
        written.append(path)

    if not written and first_err:
        return False, first_err
    return True, f"Connected in {', '.join(written)}"


def _install_antigravity_ade_plugin() -> bool:
    """Symlink <repo>/plugins/subway-hud into ~/.gemini/config/plugins/subway-hud (Antigravity ADE plugin).

    Non-fatal: returns False when ~/.gemini/config is absent, the plugin source is
    missing, a real file/directory already occupies the target, or linking fails.
    An existing symlink at the target is refreshed to point at this checkout.
    """
    try:
        config_dir = os.path.join(_user_home(), ".gemini", "config")
        if not os.path.isdir(config_dir):
            return False
        repo_dir = os.path.dirname(os.path.abspath(__file__))
        src = os.path.join(repo_dir, "plugins", "subway-hud")
        if not os.path.isdir(src):
            return False
        plugins_dir = os.path.join(config_dir, "plugins")
        os.makedirs(plugins_dir, exist_ok=True)
        dest = os.path.join(plugins_dir, "subway-hud")
        if os.path.islink(dest):
            try:
                if os.path.realpath(dest) == os.path.realpath(src):
                    return True
            except OSError:
                pass
            os.unlink(dest)
        elif os.path.lexists(dest):
            # Never clobber a real directory or file the user placed there.
            return False
        os.symlink(src, dest, target_is_directory=True)
        return True
    except OSError:
        return False


def install_all() -> int:
    moved = subway_home.migrate()
    if moved:
        print(f"  {moved}")
    server_py, py_bin = get_default_paths()
    # Antigravity ADE plugin (subway-hud): non-fatal when ~/.gemini/config is absent.
    try:
        _install_antigravity_ade_plugin()
    except Exception:
        pass
    envs = detect_environments()
    detected_keys = [k for k, v in envs.items() if v["detected"]]
    installers = {
        "claude": install_claude,
        "claude-desktop": install_claude_desktop,
        "antigravity": install_antigravity,
        "opencode": install_opencode,
        "pi": install_pi,
        "copilot-cli": install_copilot_cli,
        "cursor": install_cursor,
        "grok": install_grok,
        "codex": install_codex,
        "vibe": install_vibe,
        "kimi": install_kimi,
        "kiro": install_kiro,
        "qwen": install_qwen,
        "devin": install_devin,
    }
    all_ok = True
    connected = []
    for k in detected_keys:
        installer = installers.get(k)
        if installer:
            success, msg = installer(server_py, py_bin)
            print(f"  {'✓' if success else '✗'} {envs[k]['name']}: {msg}")
            if success:
                connected.append(k)
            else:
                all_ok = False
    _record_connected(connected, server_py)
    if connected:
        print("\nRestart (or reload) those agents so they pick up the Subway MCP server.")
    return 0 if all_ok else 1


# Agents whose config this file can read back (key -> path, container). Others are written by
# their installer but can't be checked afterwards.
def _known_configs() -> Dict[str, Tuple[str, str]]:
    return {
        "claude": (os.path.expanduser("~/.claude.json"), "mcpServers"),
        "claude-desktop": (_claude_desktop_config_path(), "mcpServers"),
        "antigravity": (os.path.expanduser("~/.gemini/config/mcp_config.json"), "mcpServers"),
        "pi": (os.path.expanduser("~/.pi/agent/mcp.json"), "mcpServers"),
    }


def _registered_command(key: str) -> Optional[List[str]]:
    """The command the agent's config runs for Subway, [] when Subway isn't registered there,
    None when this agent's config format can't be read back."""
    conf = _known_configs().get(key)
    if not conf:
        return None
    try:
        data = _load_json(conf[0])
    except ValueError:
        return None
    servers = data.get(conf[1], {}) if isinstance(data, dict) else {}
    entry = (servers.get("subway") or servers.get("subway-context")) if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return []
    cmd, args = entry.get("command"), entry.get("args", [])
    cmd = list(cmd) if isinstance(cmd, list) else ([cmd] if isinstance(cmd, str) and cmd else [])
    return cmd + (list(args) if isinstance(args, list) else [])


def _connected_record_path() -> str:
    return os.path.join(subway_home.subway_dir(), "connected_agents.json")


def _load_connected() -> Dict[str, str]:
    try:
        data = _load_json(_connected_record_path())
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _record_connected(keys: List[str], server_py: str) -> None:
    if not keys:
        return
    rec = _load_connected()
    for k in keys:
        rec[k] = server_py
    try:
        os.makedirs(os.path.dirname(_connected_record_path()), exist_ok=True)
        _atomic_write_json(_connected_record_path(), rec)
    except OSError:
        pass


def auto_connect(log: Any = None, detect: Any = None, installers: Optional[Dict[str, Any]] = None) -> List[str]:
    """Connect Subway to agents found since the last run, without a terminal.

    The editor extension only starts the HUD, so `subway install` never ran for people who
    installed that way, and an agent installed later (e.g. from Settings -> Providers) was never
    told about Subway. Runs at HUD start and after a provider install. Rules:
    - an agent seen for the first time is connected (or just recorded if Subway is already there);
    - an agent the user disconnected afterwards stays disconnected;
    - an entry whose command is gone (an editor-extension update moves the bundled server) is
      rewritten to the current one.
    Returns the agent keys it (re)connected."""
    say = log or (lambda _m: None)
    server_py, py_bin = get_default_paths()
    installers = installers if installers is not None else {
        "claude": install_claude, "claude-desktop": install_claude_desktop,
        "antigravity": install_antigravity, "opencode": install_opencode, "pi": install_pi,
        "copilot-cli": install_copilot_cli, "cursor": install_cursor, "grok": install_grok,
        "codex": install_codex, "vibe": install_vibe, "kimi": install_kimi, "kiro": install_kiro,
        "qwen": install_qwen, "devin": install_devin,
    }
    envs = (detect or detect_environments)()
    rec = _load_connected()
    done, seen = [], []
    for key, env in envs.items():
        installer = installers.get(key)
        if not installer or not env.get("detected"):
            continue
        cmd = _registered_command(key)
        if key == "claude" and cmd != [] and claude_hooks.windows_hooks_broken():
            pass  # old shell-string hooks block every tool without Git Bash: rewrite them
        elif key in rec:
            if cmd == []:
                continue  # the user disconnected it; leave it that way
            stale = (not _check_command_exists(cmd)) if cmd else not os.path.exists(rec[key])
            if not stale:
                continue
        elif cmd and _check_command_exists(cmd):
            seen.append(key)  # already connected (e.g. by `subway install`)
            continue
        try:
            ok, msg = installer(server_py, py_bin)
        except Exception as e:  # one broken agent config must not stop the rest
            ok, msg = False, str(e)
        say(f"auto-connect {env.get('name', key)}: {'connected' if ok else 'failed'} ({msg})")
        if ok:
            done.append(key)
    _record_connected(seen + done, server_py)
    return done


def remove_all() -> bool:
    return remove_target("all")


def remove_target(target: str) -> bool:
    target = target.lower()
    removed = False

    if target in ("claude", "all"):
        c_path = os.path.expanduser("~/.claude.json")
        if os.path.exists(c_path):
            try:
                d = _load_json(c_path)
                if "mcpServers" in d and any(k in d["mcpServers"] for k in ("subway", "subway-context")):
                    for k in ("subway", "subway-context"): d["mcpServers"].pop(k, None)
                    _atomic_write_json(c_path, d)
                    print("  ✓ Claude Code: Disconnected from ~/.claude.json")
                    removed = True
            except Exception as e:
                print(f"  Error updating {c_path}: {e}")

        s_path = os.path.expanduser("~/.claude/settings.json")
        if os.path.exists(s_path):
            try:
                s_data = _load_json(s_path)
                hooks = s_data.get("hooks", {})
                pre_tool = hooks.get("PreToolUse", [])
                if isinstance(pre_tool, list):
                    new_pre = []
                    hook_found = False
                    for entry in pre_tool:
                        if isinstance(entry, dict) and entry.get("matcher") in ("Edit|Write|MultiEdit|NotebookEdit", "*"):
                            sub_hooks = entry.get("hooks", [])
                            filtered = [h for h in sub_hooks if isinstance(h, dict) and "hook-guard" not in claude_hooks._command_of(h)]
                            if len(filtered) != len(sub_hooks):
                                hook_found = True
                            if filtered:
                                entry["hooks"] = filtered
                                new_pre.append(entry)
                            else:
                                hook_found = True
                        else:
                            new_pre.append(entry)
                    if hook_found:
                        hooks["PreToolUse"] = new_pre
                        _atomic_write_json(s_path, s_data)
                        print("  ✓ Claude Code: Removed Subway hook from ~/.claude/settings.json")
                        removed = True

                user_prompt = hooks.get("UserPromptSubmit", [])
                if isinstance(user_prompt, list):
                    new_up = []
                    up_found = False
                    for entry in user_prompt:
                        if isinstance(entry, dict):
                            sub_hooks = entry.get("hooks", [])
                            filtered = [h for h in sub_hooks if isinstance(h, dict) and "hook-prompt" not in claude_hooks._command_of(h)]
                            if len(filtered) != len(sub_hooks):
                                up_found = True
                            if filtered:
                                entry["hooks"] = filtered
                                new_up.append(entry)
                            else:
                                up_found = True
                        else:
                            new_up.append(entry)
                    if up_found:
                        hooks["UserPromptSubmit"] = new_up
                        _atomic_write_json(s_path, s_data)
                        removed = True

                pre_compact = hooks.get("PreCompact", [])
                if isinstance(pre_compact, list):
                    new_pc = []
                    pc_found = False
                    for entry in pre_compact:
                        if isinstance(entry, dict):
                            sub_hooks = entry.get("hooks", [])
                            filtered = [h for h in sub_hooks if isinstance(h, dict) and "hook-precompact" not in claude_hooks._command_of(h)]
                            if len(filtered) != len(sub_hooks):
                                pc_found = True
                            if filtered:
                                entry["hooks"] = filtered
                                new_pc.append(entry)
                            else:
                                pc_found = True
                        else:
                            new_pc.append(entry)
                    if pc_found:
                        hooks["PreCompact"] = new_pc
                        _atomic_write_json(s_path, s_data)
                        removed = True

                session_start = hooks.get("SessionStart", [])
                if isinstance(session_start, list):
                    new_ss = []
                    ss_found = False
                    for entry in session_start:
                        if isinstance(entry, dict):
                            sub_hooks = entry.get("hooks", [])
                            filtered = [h for h in sub_hooks if isinstance(h, dict) and "hook-session" not in claude_hooks._command_of(h)]
                            if len(filtered) != len(sub_hooks):
                                ss_found = True
                            if filtered:
                                entry["hooks"] = filtered
                                new_ss.append(entry)
                            else:
                                ss_found = True
                        else:
                            new_ss.append(entry)
                    if ss_found:
                        hooks["SessionStart"] = new_ss
                        _atomic_write_json(s_path, s_data)
                        removed = True
            except Exception as e:
                print(f"  Error updating {s_path}: {e}")

        c_cmds = os.path.expanduser("~/.claude/commands")
        if os.path.isdir(c_cmds):
            for fname in os.listdir(c_cmds):
                fpath = os.path.join(c_cmds, fname)
                if os.path.isfile(fpath):
                    try:
                        with open(fpath, "r", encoding="utf-8") as f:
                            content = f.read()
                        if "<!-- subway-managed -->" in content:
                            os.remove(fpath)
                            print(f"  ✓ Claude Code: Removed managed file {fpath}")
                            removed = True
                    except Exception:
                        pass

    if target in ("claude-desktop", "claude-app", "all"):
        cd_path = _claude_desktop_config_path()
        if os.path.exists(cd_path):
            try:
                d = _load_json(cd_path)
                if isinstance(d.get("mcpServers"), dict) and any(k in d["mcpServers"] for k in ("subway", "subway-context")):
                    for k in ("subway", "subway-context"): d["mcpServers"].pop(k, None)
                    _atomic_write_json(cd_path, d)
                    print(f"  ✓ Claude app: Disconnected from {cd_path}")
                    removed = True
            except Exception as e:
                print(f"  Error updating {cd_path}: {e}")

    if target in ("antigravity", "gemini", "agy", "all"):
        a_path = os.path.expanduser("~/.gemini/config/mcp_config.json")
        if os.path.exists(a_path):
            try:
                d = _load_json(a_path)
                if "mcpServers" in d and any(k in d["mcpServers"] for k in ("subway", "subway-context")):
                    for k in ("subway", "subway-context"): d["mcpServers"].pop(k, None)
                    _atomic_write_json(a_path, d)
                    print("  ✓ Antigravity: Disconnected from ~/.gemini/config/mcp_config.json")
                    removed = True
            except Exception as e:
                print(f"  Error updating {a_path}: {e}")

        hooks_base = os.path.expanduser("~/.gemini/config/hooks.json")
        if os.path.exists(hooks_base):
            try:
                hd = _load_json(hooks_base)
                if isinstance(hd, dict) and "subway-guard" in hd:
                    del hd["subway-guard"]
                    if hd:
                        _atomic_write_json(hooks_base, hd)
                    else:
                        os.remove(hooks_base)
                    print("  ✓ Antigravity: Removed Subway hook from ~/.gemini/config/hooks.json")
                    removed = True
            except Exception as e:
                print(f"  Error updating {hooks_base}: {e}")

        skills_base = os.path.expanduser("~/.gemini/config/skills")
        if os.path.isdir(skills_base):
            for root, _, files in os.walk(skills_base, topdown=False):
                for fname in files:
                    fpath = os.path.join(root, fname)
                    try:
                        with open(fpath, "r", encoding="utf-8") as f:
                            content = f.read()
                        if "<!-- subway-managed -->" in content:
                            os.remove(fpath)
                            print(f"  ✓ Antigravity: Removed managed file {fpath}")
                            removed = True
                    except Exception:
                        pass
                try:
                    if not os.listdir(root):
                        os.rmdir(root)
                except OSError:
                    pass

    if target in ("opencode", "opencode2", "all"):
        for oc_dir in _opencode_config_dirs():
            o_path = os.path.join(oc_dir, "opencode.json")
            if os.path.exists(o_path):
                try:
                    d = _load_json(o_path)
                    if "mcp" in d and "servers" in d["mcp"] and any(k in d["mcp"]["servers"] for k in ("subway", "subway-context")):
                        for k in ("subway", "subway-context"): d["mcp"]["servers"].pop(k, None)
                        _atomic_write_json(o_path, d)
                        print("  ✓ OpenCode: Disconnected from ~/.config/opencode/opencode.json")
                        removed = True
                except Exception as e:
                    print(f"  Error updating {o_path}: {e}")

            agents_dir = os.path.join(oc_dir, "agents")
            if os.path.isdir(agents_dir):
                for fname in os.listdir(agents_dir):
                    fpath = os.path.join(agents_dir, fname)
                    if os.path.isfile(fpath):
                        try:
                            with open(fpath, "r", encoding="utf-8") as f:
                                content = f.read()
                            if "<!-- subway-auto-stub -->" in content:
                                os.remove(fpath)
                                print(f"  ✓ OpenCode: Removed stub {fpath}")
                                removed = True
                        except Exception:
                            pass

    if target in ("pi", "deepai", "all"):
        p_path = os.path.expanduser("~/.pi/agent/mcp.json")
        if os.path.exists(p_path):
            try:
                d = _load_json(p_path)
                if "mcpServers" in d and any(k in d["mcpServers"] for k in ("subway", "subway-context")):
                    for k in ("subway", "subway-context"): d["mcpServers"].pop(k, None)
                    _atomic_write_json(p_path, d)
                    print(f"  ✓ pi (DeepAI Code): Disconnected from {p_path}")
                    removed = True
            except Exception as e:
                print(f"  Error updating {p_path}: {e}")

    if target in ("copilot-cli", "copilot_cli", "all"):
        cp_path = os.path.expanduser("~/.copilot/mcp-config.json")
        if os.path.exists(cp_path):
            try:
                d = _load_json(cp_path)
                if "mcpServers" in d and isinstance(d["mcpServers"], dict) and any(k in d["mcpServers"] for k in ("subway", "subway-context")):
                    for k in ("subway", "subway-context"): d["mcpServers"].pop(k, None)
                    _atomic_write_json(cp_path, d)
                    print(f"  ✓ Copilot CLI: Disconnected from {cp_path}")
                    removed = True
            except Exception as e:
                print(f"  Error updating {cp_path}: {e}")

    if target in ("codex", "all"):
        if _remove_toml_subway(_codex_config_path(), "Codex"):
            print(f"  ✓ Codex: Disconnected from {_codex_config_path()}")
            removed = True

    if target in ("grok", "all"):
        if _remove_toml_subway(_grok_config_path(), "Grok Build"):
            print(f"  ✓ Grok Build: Disconnected from {_grok_config_path()}")
            removed = True

    if target in ("vibe", "all"):
        if _remove_vibe_subway():
            print(f"  ✓ Mistral Vibe: Disconnected from {_vibe_config_path()}")
            removed = True

    if target in ("kimi", "all"):
        if _remove_json_mcp(_kimi_config_path()):
            print(f"  ✓ Kimi Code: Disconnected from {_kimi_config_path()}")
            removed = True

    if target in ("kiro", "all"):
        if _remove_json_mcp(_kiro_config_path()):
            print(f"  ✓ Kiro CLI: Disconnected from {_kiro_config_path()}")
            removed = True

    if target in ("qwen", "all"):
        if _remove_json_mcp(_qwen_config_path()):
            print(f"  ✓ Qwen Code: Disconnected from {_qwen_config_path()}")
            removed = True

    return removed


def _check_command_exists(full_cmd: List[str]) -> bool:
    if not full_cmd:
        return False
    exe = full_cmd[0]
    if not (os.path.exists(exe) or shutil.which(exe)):
        return False
    if len(full_cmd) > 1 and full_cmd[1].endswith(".py"):
        if not os.path.exists(full_cmd[1]):
            return False
    return True


def _probe_mcp_server(full_cmd: List[str], timeout: float = 10.0) -> Tuple[bool, str]:
    if not full_cmd:
        return False, "No command configured"

    exe = full_cmd[0]
    if not (os.path.exists(exe) or shutil.which(exe)):
        return False, f"Command executable not found: {exe}"

    init_req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "subway-status", "version": "1.0.0"}
        }
    }
    tools_req = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/list",
        "params": {}
    }

    try:
        proc = subprocess.Popen(
            full_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
    except Exception as err:
        return False, f"Failed to spawn process: {err}"

    deadline = time.time() + timeout

    def send_line(msg_dict: Dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(msg_dict) + "\n")
        proc.stdin.flush()

    def read_response(expected_id: int) -> Optional[Dict[str, Any]]:
        while time.time() < deadline:
            remaining = max(0.05, deadline - time.time())
            if proc.stdout is None:
                return None
            rlist, _, _ = select.select([proc.stdout], [], [], remaining)
            if not rlist:
                if proc.poll() is not None:
                    return None
                continue
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    return None
                continue
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict) and parsed.get("id") == expected_id:
                    return parsed
            except Exception:
                continue
        return None

    try:
        send_line(init_req)
        init_resp = read_response(expected_id=1)
        if not init_resp:
            err_msg = ""
            if proc.stderr:
                try:
                    rlist, _, _ = select.select([proc.stderr], [], [], 0.1)
                    if rlist:
                        err_msg = proc.stderr.read()
                except Exception:
                    pass
            proc.kill()
            return False, f"Timeout or no initialize response{f': {err_msg.strip()[:200]}' if err_msg.strip() else ''}"

        send_line({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send_line(tools_req)

        tools_resp = read_response(expected_id=2)
        proc.terminate()
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            proc.kill()

        if not tools_resp:
            return False, "Timeout or no tools/list response"

        if "error" in tools_resp:
            return False, f"tools/list error: {tools_resp['error']}"

        result = tools_resp.get("result", {})
        tools = result.get("tools", [])
        return True, f"{len(tools)}"

    except Exception as err:
        try:
            proc.kill()
        except Exception:
            pass
        return False, f"Communication error: {err}"


def check_status() -> None:
    print("🚇 Subway Connection Status:\n")
    targets = [
        ("Claude Code", os.path.expanduser("~/.claude.json"), "claude"),
        ("Claude app", _claude_desktop_config_path(), "claude-desktop"),
        ("Antigravity", os.path.expanduser("~/.gemini/config/mcp_config.json"), "antigravity"),
        ("OpenCode", os.path.join(_opencode_config_dir(), "opencode.json"), "opencode"),
        ("pi (DeepAI Code)", os.path.expanduser("~/.pi/agent/mcp.json"), "pi"),
    ]

    for name, config_path, key in targets:
        print(f"[{name}] ({config_path})")
        try:
            data = _load_json(config_path)
        except ValueError as err:
            print("  Registered: no")
            print("  Command exists: no")
            print(f"  Failure: Unreadable config ({err})\n")
            continue

        if key in ("claude", "claude-desktop", "antigravity", "pi"):
            servers = data.get("mcpServers", {}) if isinstance(data, dict) else {}
            entry = servers.get("subway") or servers.get("subway-context")
        else:
            mcp = data.get("mcp", {}) if isinstance(data, dict) else {}
            servers = mcp.get("servers", {}) if isinstance(mcp, dict) else {}
            entry = servers.get("subway") or servers.get("subway-context")

        if not entry:
            print("  Registered: no")
            print("  Command exists: no")
            print("  Failure: Not registered\n")
            continue

        print("  Registered: yes")
        cmd = entry.get("command")
        args = entry.get("args", [])
        if isinstance(cmd, list):
            full_cmd = list(cmd) + (args if isinstance(args, list) else [])
        elif isinstance(cmd, str):
            full_cmd = [cmd] + (args if isinstance(args, list) else [])
        else:
            full_cmd = []

        cmd_exists = _check_command_exists(full_cmd)
        print(f"  Command exists: {'yes' if cmd_exists else 'no'}")

        if not cmd_exists:
            cmd_str = " ".join(full_cmd) if full_cmd else "<none>"
            print(f"  Failure: Registered command does not exist ({cmd_str})\n")
            continue

        ok, result = _probe_mcp_server(full_cmd, timeout=10.0)
        if ok:
            print(f"  Tool count: {result}\n")
        else:
            print(f"  Failure: {result}\n")


def parse_cli_targets(args: List[str], detected_keys: List[str]) -> Optional[List[str]]:
    """Parse command line flags like --targets claude,gemini or --skip opencode."""
    for i, a in enumerate(args):
        if a in ("--targets", "--only") and i + 1 < len(args):
            raw = args[i + 1]
            return _normalize_selection(raw, detected_keys)
        if a.startswith("--targets=") or a.startswith("--only="):
            raw = a.split("=", 1)[1]
            return _normalize_selection(raw, detected_keys)

    for i, a in enumerate(args):
        if a == "--skip" and i + 1 < len(args):
            skip_targets = _normalize_selection(args[i + 1], detected_keys)
            return [k for k in detected_keys if k not in skip_targets]
        if a.startswith("--skip="):
            skip_targets = _normalize_selection(a.split("=", 1)[1], detected_keys)
            return [k for k in detected_keys if k not in skip_targets]

    individual = []
    if "--claude" in args:
        individual.append("claude")
    if "--gemini" in args or "--antigravity" in args or "--agy" in args:
        individual.append("antigravity")
    if "--opencode" in args or "--open" in args:
        individual.append("opencode")
    if "--pi" in args or "--deepai" in args:
        individual.append("pi")

    if individual:
        return list(dict.fromkeys(individual))
    return None


def _normalize_selection(raw: str, detected_keys: List[str]) -> List[str]:
    raw = raw.strip().strip("'\"[]() ").lower()
    if raw in ("a", "all", "both"):
        return detected_keys
    chosen = []
    num_map = {str(i + 1): k for i, k in enumerate(detected_keys)}
    for part in raw.replace(" ", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if part in num_map:
            chosen.append(num_map[part])
        elif part in detected_keys:
            chosen.append(part)
        elif part in ("gemini", "agy") and "antigravity" in detected_keys:
            chosen.append("antigravity")
        elif part in ("open", "opencode2") and "opencode" in detected_keys:
            chosen.append("opencode")
        elif part in ("pi", "deepai") and "pi" in detected_keys:
            chosen.append("pi")
    return list(dict.fromkeys(chosen))


def ensure_notifier(interactive: bool, auto_yes: bool) -> str:
    """Offer or verify desktop alert integration so clicking an alert opens the HUD. Always says what it did."""
    if sys.platform.startswith("win"):
        print("  ✓ Desktop alerts: Windows native toasts need nothing extra; clicking an alert opens the HUD.")
        return "present"
    if sys.platform.startswith("linux"):
        if shutil.which("notify-send"):
            has_action = False
            try:
                proc = subprocess.run(["notify-send", "--help"], capture_output=True, text=True, timeout=2)
                has_action = "--action" in ((proc.stdout or "") + (proc.stderr or ""))
            except Exception:
                has_action = False
            if has_action:
                print("  ✓ Desktop alerts: notify-send found with action support; clicking an alert opens the HUD.")
                return "present"
            print("  ! Desktop alerts: notify-send found. Alerts work, but can't open the HUD on click.")
            return "no-action"

        why = ("Subway sends desktop alerts when a worker needs you. "
               "With action support, clicking one opens the HUD.")
        pkg_cmd = ""
        if shutil.which("apt") or shutil.which("apt-get"):
            pkg_cmd = "sudo apt install libnotify-bin"
        elif shutil.which("dnf"):
            pkg_cmd = "sudo dnf install libnotify"
        elif shutil.which("pacman"):
            pkg_cmd = "sudo pacman -S libnotify"

        if pkg_cmd:
            print(f"\n  Optional: {why}\n  To add desktop alerts, run: {pkg_cmd}")
        else:
            print(f"\n  Optional: {why}\n  To add desktop alerts, install libnotify (notify-send).")
        return "missing"
    if sys.platform != "darwin":
        return "skipped"
    if shutil.which("terminal-notifier"):
        print("  ✓ Desktop alerts: terminal-notifier found, so clicking an alert opens the HUD.")
        return "present"
    why = ("Subway sends desktop alerts when a worker needs you. With terminal-notifier, clicking one opens the HUD; "
           "without it alerts still show, but macOS opens Script Editor when you click them.")
    brew = shutil.which("brew")
    if not brew:
        print(f"\n  Optional: {why}\n  Install Homebrew, then run: brew install terminal-notifier")
        return "no-brew"
    if not interactive and not auto_yes:
        print(f"\n  Optional: {why}\n  To add it: brew install terminal-notifier")
        return "hint"
    if interactive and not auto_yes:
        print(f"\n  {why}")
        answer = input("  Install terminal-notifier with Homebrew now? [Y/n]: ").strip().lower()
        if answer not in ("", "y", "yes"):
            print("  Skipped. You can add it any time: brew install terminal-notifier")
            return "declined"
    print("  Installing terminal-notifier with Homebrew (brew install terminal-notifier)...")
    try:
        done = subprocess.run([brew, "install", "terminal-notifier"], timeout=600).returncode == 0
    except (OSError, subprocess.SubprocessError):
        done = False
    if done:
        print("  ✓ terminal-notifier installed: clicking a Subway alert now opens the HUD.")
        return "installed"
    print("  ✗ Couldn't install it. Alerts still work. To try again: brew install terminal-notifier")
    return "failed"


EDITORS = [
    # (name, cli names, macOS app bundles, Windows/Linux install folder names)
    ("code", ("code",), ("Visual Studio Code.app",), ("Microsoft VS Code", "code")),
    ("cursor", ("cursor",), ("Cursor.app",), ("cursor", "Cursor")),
    ("devin", ("devin",), ("Devin.app",), ("Devin",)),
    ("windsurf", ("windsurf",), ("Windsurf.app",), ("Windsurf", "windsurf")),
    ("antigravity-ide", ("antigravity-ide", "agy-ide", "antigravity"), ("Antigravity IDE.app", "Antigravity.app"),
     ("Antigravity IDE", "Antigravity", "antigravity-ide")),
]


def _editor_cli(clis, apps, dirs, home=None, system=None):
    """An editor's command: inside its install folder first (a same-named command on PATH can be another
    program, e.g. an agent CLI), then PATH, on macOS, Windows or Linux."""
    system = system or platform.system()
    home = home or os.path.expanduser("~")
    roots = []
    if system == "Darwin":
        for a in apps:
            for base in ("/Applications", os.path.join(home, "Applications")):
                roots.append(os.path.join(base, a, "Contents", "Resources", "app", "bin"))
    elif system == "Windows":
        for d in dirs:
            for env in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
                b = os.environ.get(env)
                if b:
                    roots.append(os.path.join(b, "Programs", d, "bin") if env == "LOCALAPPDATA" else os.path.join(b, d, "bin"))
    else:
        for d in dirs:
            roots += [os.path.join("/usr/share", d, "bin"), os.path.join("/opt", d, "bin"),
                      os.path.join(home, ".local", "share", d, "bin")]
    exts = (".cmd", ".exe", "") if system == "Windows" else ("",)
    for r in roots:
        for c in tuple(clis) + ("code",):
            for e in exts:
                p = os.path.join(r, c + e)
                if os.path.isfile(p):
                    return p
    for c in clis:
        p = shutil.which(c)
        if p:
            return p
    if "agy-ide" in clis:
        legacy = os.path.join(home, ".antigravity-ide", "antigravity-ide", "bin", "agy-ide")
        if os.path.isfile(legacy):
            return legacy
    return None


def _vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v or ""))[:3])


def _ext_version(pkg_dir):
    try:
        with open(os.path.join(pkg_dir, "vscode", "package.json"), encoding="utf-8") as f:
            return str(json.load(f).get("version") or "")
    except (OSError, ValueError):
        return ""


def _installed_ext(cli_path):
    """(version of EXT_ID or "", legacy ids listed). version None when listing failed."""
    from ext_ids import EXT_ID, LEGACY_EXT_IDS
    try:
        proc = subprocess.run([cli_path, "--list-extensions", "--show-versions"], capture_output=True, text=True,
                              timeout=20, shell=(os.name == "nt" and cli_path.lower().endswith(".cmd")))
    except (OSError, subprocess.SubprocessError):
        return None, []
    if proc.returncode != 0:
        return None, []
    ver, old = "", []
    for line in (proc.stdout or "").splitlines():
        ident, _, v = line.strip().lower().partition("@")
        if ident == EXT_ID:
            ver = v or "0"
        elif ident in LEGACY_EXT_IDS:
            old.append(ident)
    return ver, old


def _bump_patch(pkg_json):
    with open(pkg_json, encoding="utf-8") as f:
        text = f.read()
    m = re.search(r'"version"\s*:\s*"(\d+)\.(\d+)\.(\d+)"', text)
    if not m:
        return
    new = f'"version": "{m.group(1)}.{m.group(2)}.{int(m.group(3)) + 1}"'
    with open(pkg_json, "w", encoding="utf-8") as f:
        f.write(text[:m.start()] + new + text[m.end():])


def build_vsix_if_stale(pkg_dir):
    """Rebuild vscode/subway.vsix when extension.js or package.json is newer; a git checkout also bumps the patch version."""
    vdir = os.path.join(pkg_dir, "vscode")
    vsix = os.path.join(vdir, "subway.vsix")
    src = os.path.join(vdir, "extension.js")
    pkg_json = os.path.join(vdir, "package.json")
    newest = max((os.path.getmtime(p) for p in (src, pkg_json) if os.path.exists(p)), default=0)
    if os.path.exists(vsix) and os.path.getmtime(vsix) >= newest:
        return vsix
    npx = shutil.which("npx")
    if not npx:
        print("  ! npx not found: can't rebuild the editor extension package.")
        return vsix if os.path.exists(vsix) else None
    if os.path.isdir(os.path.join(pkg_dir, ".git")) and os.path.exists(vsix) and os.path.exists(src) \
            and os.path.getmtime(src) > os.path.getmtime(vsix):
        _bump_patch(pkg_json)
    bundler = os.path.join(pkg_dir, "scripts", "bundle_extension_server.py")
    if os.path.exists(bundler):
        try:
            bundled = subprocess.run([sys.executable, bundler], cwd=pkg_dir, capture_output=True, timeout=300)
            if bundled.returncode != 0:
                print("  ! could not bundle the Subway server into the editor extension; continuing without it.")
        except (OSError, subprocess.SubprocessError):
            print("  ! could not bundle the Subway server into the editor extension; continuing without it.")
    try:
        subprocess.run([npx, "-y", "@vscode/vsce@3", "package", "--allow-missing-repository", "--skip-license",
                        "-o", "subway.vsix"], cwd=vdir, capture_output=True, timeout=300, shell=(os.name == "nt"))
    except (OSError, subprocess.SubprocessError):
        pass
    return vsix if os.path.exists(vsix) else None


def ensure_editor_extension(interactive: bool, auto_yes: bool) -> List[str]:
    """Offer or install Subway HUD editor extension in detected editors."""
    pkg_dir = os.path.dirname(os.path.abspath(__file__))
    vsix_path = os.path.join(pkg_dir, "vscode", "subway.vsix")

    built = build_vsix_if_stale(pkg_dir)
    if built:
        vsix_path = built
    want = _ext_version(pkg_dir)
    candidates = [(name, _editor_cli(clis, apps, dirs)) for name, clis, apps, dirs in EDITORS]

    results = []
    why = "Subway HUD extension integrates the dashboard into your editor."

    for name, cli_path in candidates:
        if not cli_path:
            continue

        cur, old_ext = _installed_ext(cli_path)
        if cur and want and _vtuple(cur) >= _vtuple(want):
            print(f"  ✓ Editor extension: {name} has Subway {cur} (up to date).")
            results.append("installed")
            continue
        updating = bool(cur) or bool(old_ext)  # an older id counts: replace it without asking

        if not os.path.exists(vsix_path):
            print(f"\n  ! Editor extension for {name}: {vsix_path} not found.")
            print("    To build it: npm run build:vsix")
            print("    (or: cd vscode && npx -y @vscode/vsce@3 package --allow-missing-repository --skip-license -o subway.vsix)")
            results.append("missing-vsix")
            continue

        if not updating and not interactive and not auto_yes:
            print(f"\n  Optional: {why}")
            print(f"  To install in {name}: {cli_path} --install-extension {vsix_path}")
            results.append("hint")
            continue

        if not updating and interactive and not auto_yes:
            print(f"\n  {why}")
            answer = input(f"  Install Subway extension in {name} now? [Y/n]: ").strip().lower()
            if answer not in ("", "y", "yes"):
                print(f"  Skipped. You can install it any time: {cli_path} --install-extension {vsix_path}")
                results.append("declined")
                continue

        for legacy in old_ext or []:
            try:
                subprocess.run([cli_path, "--uninstall-extension", legacy], capture_output=True, timeout=60,
                               shell=(os.name == "nt" and cli_path.lower().endswith(".cmd")))
            except (OSError, subprocess.SubprocessError):
                pass
        print(f"  Installing Subway extension in {name} ({cli_path} --install-extension {vsix_path})...")
        try:
            done = subprocess.run([cli_path, "--install-extension", vsix_path, "--force"], timeout=60,
                                  shell=(os.name == "nt" and cli_path.lower().endswith(".cmd"))).returncode == 0
        except (OSError, subprocess.SubprocessError):
            done = False

        if done:
            print(f"  ✓ Subway extension installed in {name}.")
            results.append("installed-now")
        else:
            print(f"  ✗ Couldn't install in {name}. To try manually: {cli_path} --install-extension {vsix_path}")
            results.append("failed")

    return results


def main() -> None:
    args = sys.argv[1:]

    # Status check
    if "--status" in args:
        check_status()
        return

    # Offer to add a provider
    if "--add-provider" in args:
        from providers import setup as provider_setup

        pos = args.index("--add-provider")
        add_key = None
        if pos + 1 < len(args) and not args[pos + 1].startswith("-"):
            add_key = args[pos + 1]
        auto_yes = any(flag in args for flag in ("--yes", "-y", "-f", "--force"))
        provider_setup.offer_providers(
            detect_environments(),
            sys.stdin.isatty(),
            auto_yes,
            add_key,
            detect=detect_environments,
        )
        return

    # Disconnect / Removal
    if "--remove" in args or "--uninstall" in args:
        target = "all"
        for i, a in enumerate(args):
            if a in ("--remove", "--uninstall") and i + 1 < len(args) and not args[i + 1].startswith("-"):
                target = args[i + 1]
                break
        print(f"🚇 Disconnecting Subway ({target})...\n")
        if target == "all":
            remove_all()
        else:
            remove_target(target)
        print("\n✓ Completed.")
        return

    server_py, py_bin = get_default_paths()
    print("🚇 Subway Universal Connector\n")
    print("Environment Detection:")
    envs = detect_environments()
    detected_keys = [k for k, v in envs.items() if v["detected"]]

    if not detected_keys:
        from providers import setup as provider_setup

        auto_yes = any(flag in args for flag in ("--yes", "-y", "-f", "--force"))
        if not provider_setup.offer_providers(
            envs, sys.stdin.isatty(), auto_yes, None, detect=detect_environments
        ):
            return
        envs = detect_environments()
        detected_keys = [k for k, v in envs.items() if v["detected"]]
        if not detected_keys:
            return

    print("\nDisclaimer & Privacy:")
    print("  Subway runs locally and serves MCP over stdio.")
    print("  The optional dashboard listens on 127.0.0.1 only.")
    print("  It writes generated stubs to ~/.config/opencode/agents.\n")

    # Determine targets
    cli_targets = parse_cli_targets(args, detected_keys)
    auto_yes = "--yes" in args or "-y" in args or "-f" in args or "--force" in args

    if cli_targets is not None:
        selected_keys = cli_targets
    elif auto_yes or not sys.stdin.isatty():
        selected_keys = detected_keys
    else:
        print("Select environments to connect:")
        for i, k in enumerate(detected_keys):
            print(f"  [{i + 1}] {envs[k]['name']}")
        print("  [A] All detected environments (Default)")
        print("  [Q] Cancel / Quit")

        try:
            choice = input("\nEnter choice (e.g. 1,2 or 'A') [A]: ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nInstallation aborted.")
            return

        if choice.lower() in ("q", "quit", "exit", "n", "no"):
            print("Installation cancelled. No changes made.")
            return

        selected_keys = _normalize_selection(choice if choice else "all", detected_keys)

    if not selected_keys:
        print("No environments selected. Exiting without changes.")
        return

    print(f"\nProceeding to connect Subway to {len(selected_keys)} environment(s):")
    installers = {
        "claude": install_claude,
        "claude-desktop": install_claude_desktop,
        "antigravity": install_antigravity,
        "opencode": install_opencode,
        "pi": install_pi,
        "copilot-cli": install_copilot_cli,
        "cursor": install_cursor,
        "grok": install_grok,
        "codex": install_codex,
        "vibe": install_vibe,
        "kimi": install_kimi,
        "kiro": install_kiro,
        "qwen": install_qwen,
        "devin": install_devin,
    }

    connected_count = 0
    for k in selected_keys:
        installer = installers.get(k)
        if installer:
            success, msg = installer(server_py, py_bin)
            icon = "✓" if success else "✗"
            print(f"  {icon} {envs[k]['name']:<22}: {msg}")
            if success:
                connected_count += 1

    failed = len(selected_keys) - connected_count
    if failed:
        print(f"\n✗ {connected_count} connected, {failed} failed. Nothing was changed for the failed ones.")
        sys.exit(1)
    print(f"\n✓ Completed. {connected_count} agent line(s) connected.")
    print("You can now bridge chats across your selected windows.")
    ensure_notifier(interactive=sys.stdin.isatty(), auto_yes=auto_yes)
    ensure_editor_extension(interactive=sys.stdin.isatty(), auto_yes=auto_yes)


if __name__ == "__main__":
    main()
