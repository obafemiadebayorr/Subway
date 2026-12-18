"""Dynamic binary discovery for Subway provider CLIs.

Extracted from server.py. Functions read HOME from the live ``server`` module
at call time so tests/patches that affect server.HOME remain effective.
"""
from __future__ import annotations

import glob
import os
import shutil
import sys
from typing import Optional


def _is_windows() -> bool:
    return os.name == "nt" or sys.platform == "win32"


def _which_win(name: str) -> Optional[str]:
    p = shutil.which(name)
    if p or not _is_windows():
        return p
    for ext in (".cmd", ".bat", ".exe"):
        p = shutil.which(f"{name}{ext}")
        if p:
            return p
    return None


def node_bin() -> Optional[str]:
    """Resolve the Node.js executable: $SUBWAY_NODE first (the VS Code extension provides it), then PATH."""
    return os.environ.get("SUBWAY_NODE") or shutil.which("node")


def find_claude_binary() -> Optional[str]:
    """Dynamically locate Claude Code binary across system PATH, user bins, or IDE extension bundles."""
    import server
    HOME = server.HOME
    env_bin = os.environ.get("CLAUDE_BIN")
    if env_bin and (os.path.exists(env_bin) or os.path.lexists(env_bin)):
        return env_bin
    p = _which_win("claude")
    if p:
        return p
    candidates = [
        os.path.join(HOME, ".local", "bin", "claude"),
        "/usr/local/bin/claude",
        "/opt/homebrew/bin/claude",
        os.path.expanduser("~/.local/bin/claude"),
        "/usr/bin/claude",
        *glob.glob(os.path.join(HOME, ".nvm", "versions", "node", "*", "bin", "claude")),
        *glob.glob(os.path.join(HOME, ".npm-global", "bin", "claude")),
        # The Claude Code editor extension bundles the CLI (claude.exe on Windows): signed in there
        # counts even with no separate install.
        *sorted((p for ide in (".vscode", ".vscode-insiders", ".antigravity-ide", ".cursor", ".windsurf",
                        ".vscode-server", ".vscode-server-insiders", ".cursor-server", ".windsurf-server")
                 for p in glob.glob(os.path.join(HOME, ide, "extensions", "anthropic.claude-code-*",
                                                 "resources", "native-binary", "claude*"))
                 if os.path.basename(p).lower() in ("claude", "claude.exe")),
                key=os.path.getmtime, reverse=True),
        os.path.join(HOME, "Library", "Application Support", "Claude", "claude"),
    ]
    if _is_windows():
        # The native installer puts claude.exe in %USERPROFILE%\.local\bin.
        candidates.insert(0, os.path.join(HOME, ".local", "bin", "claude.exe"))
    if _is_windows():
        appdata = os.environ.get("APPDATA", "")
        localappdata = os.environ.get("LOCALAPPDATA", "")
        if appdata:
            for ext in (".cmd", ".bat", ".exe", ""):
                candidates.append(os.path.join(appdata, "npm", f"claude{ext}"))
        if localappdata:
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "claude.cmd"), recursive=True))
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "claude.bat"), recursive=True))
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "claude.exe"), recursive=True))
    for c in candidates:
        if os.path.exists(c) or os.path.lexists(c):
            return c
    return None


def find_opencode_binary() -> Optional[str]:
    """Dynamically locate OpenCode / OpenCode2 binary across PATH, nvm, or local bins."""
    import server
    HOME = server.HOME
    env_bin = os.environ.get("OPENCODE_BIN")
    if env_bin and (os.path.exists(env_bin) or os.path.lexists(env_bin)):
        return env_bin
    for name in ("opencode", "opencode2"):
        p = _which_win(name)
        if p:
            return p
    candidates = [
        *glob.glob(os.path.join(HOME, ".nvm", "versions", "node", "*", "bin", "opencode*")),
        *glob.glob(os.path.join(HOME, ".local", "bin", "opencode*")),
        "/usr/local/bin/opencode",
        "/usr/local/bin/opencode2",
        "/opt/homebrew/bin/opencode",
        "/opt/homebrew/bin/opencode2",
        os.path.expanduser("~/.local/bin/opencode"),
        os.path.expanduser("~/.local/bin/opencode2"),
        "/usr/bin/opencode",
        "/usr/bin/opencode2",
    ]
    if _is_windows():
        appdata = os.environ.get("APPDATA", "")
        localappdata = os.environ.get("LOCALAPPDATA", "")
        if appdata:
            for name in ("opencode", "opencode2"):
                for ext in (".cmd", ".bat", ".exe", ""):
                    candidates.append(os.path.join(appdata, "npm", f"{name}{ext}"))
        if localappdata:
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "opencode*.cmd"), recursive=True))
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "opencode*.bat"), recursive=True))
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "opencode*.exe"), recursive=True))
    for c in candidates:
        if os.path.exists(c) or os.path.lexists(c):
            return c
    return None


def find_agy_binary() -> Optional[str]:
    """Locate the Antigravity CLI, which runs headless workers with `agy --print`."""
    import server
    HOME = server.HOME
    env_bin = os.environ.get("AGY_BIN")
    if env_bin and os.path.exists(env_bin):
        return env_bin
    p = _which_win("agy")
    if p:
        return p
    candidates = [os.path.join(HOME, ".gemini", "bin", "agy")]
    if _is_windows():
        appdata = os.environ.get("APPDATA", "")
        localappdata = os.environ.get("LOCALAPPDATA", "")
        if appdata:
            for ext in ("", ".cmd", ".bat", ".exe"):
                candidates.append(os.path.join(HOME, ".gemini", "bin", f"agy{ext}"))
                candidates.append(os.path.join(appdata, "npm", f"agy{ext}"))
        if localappdata:
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "agy*.cmd"), recursive=True))
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "agy*.bat"), recursive=True))
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "agy*.exe"), recursive=True))
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "agy"), recursive=True))
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return None


def find_copilot_binary() -> Optional[str]:
    """Dynamically locate GitHub Copilot CLI binary."""
    import server
    HOME = server.HOME
    env_bin = os.environ.get("COPILOT_BIN")
    if env_bin and (os.path.exists(env_bin) or os.path.lexists(env_bin)):
        return env_bin
    p = _which_win("copilot")
    if p:
        return p
    candidates = [
        os.path.join(HOME, ".local", "bin", "copilot"),
        "/usr/local/bin/copilot",
        "/opt/homebrew/bin/copilot",
        os.path.expanduser("~/.local/bin/copilot"),
        "/usr/bin/copilot",
    ]
    for c in candidates:
        if os.path.exists(c) or os.path.lexists(c):
            return c
    return None


def _pi_wrapper() -> Optional[str]:
    """The repo's headless launcher, which pins PI_CODING_AGENT_DIR so the deepai/* models resolve."""
    if _is_windows():
        return None
    w = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "pi-deep")
    return w if os.path.isfile(w) and os.access(w, os.X_OK) else None


def _is_app_bundle(path: str) -> bool:
    """The DeepAI Code GUI rejects -p/--mode, so a path inside a macOS .app is never the CLI."""
    return ".app/Contents/" in path or path.rstrip("/").endswith(".app")


def find_pi_binary() -> Optional[str]:
    """Locate a headless pi CLI: PI_BIN, then the repo wrapper, then PATH, then known install dirs."""
    import server
    HOME = server.HOME
    env_bin = os.environ.get("PI_BIN")
    if env_bin and not _is_app_bundle(env_bin) and (os.path.exists(env_bin) or os.path.lexists(env_bin)):
        return env_bin
    wrapper = _pi_wrapper()
    if wrapper:
        return wrapper
    for name in ("pi", "deepai"):
        p = _which_win(name)
        if p and not _is_app_bundle(p):
            return p
    candidates = [
        os.path.join(HOME, ".local", "bin", "pi"),
        "/usr/local/bin/pi",
        "/opt/homebrew/bin/pi",
    ]
    if _is_windows():
        appdata = os.environ.get("APPDATA", "")
        localappdata = os.environ.get("LOCALAPPDATA", "")
        if appdata:
            for ext in (".cmd", ".bat", ".exe", ""):
                candidates.append(os.path.join(appdata, "npm", f"pi{ext}"))
        if localappdata:
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "pi*.cmd"), recursive=True))
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "pi*.bat"), recursive=True))
            candidates.extend(glob.glob(os.path.join(localappdata, "Programs", "**", "pi*.exe"), recursive=True))
    for c in candidates:
        if os.path.exists(c) or os.path.lexists(c):
            return c
    return None


def find_cursor_binary() -> Optional[str]:
    """Locate Cursor CLI binary."""
    import server
    HOME = server.HOME
    env_bin = os.environ.get("CURSOR_BIN")
    if env_bin and (os.path.exists(env_bin) or os.path.lexists(env_bin)):
        return env_bin
    p = _which_win("cursor")
    if p:
        return p
    candidates = [
        "/Applications/Cursor.app/Contents/Resources/app/bin/cursor",
        os.path.join(HOME, "Applications", "Cursor.app", "Contents", "Resources", "app", "bin", "cursor"),
        "/usr/local/bin/cursor",
        os.path.join(HOME, ".local", "bin", "cursor"),
    ]
    if _is_windows():
        localappdata = os.environ.get("LOCALAPPDATA", "")
        if localappdata:
            candidates.extend([
                os.path.join(localappdata, "Programs", "cursor", "Cursor.exe"),
                os.path.join(localappdata, "cursor", "bin", "cursor.cmd"),
            ])
    for c in candidates:
        if os.path.exists(c) or os.path.lexists(c):
            return c
    return None


def find_cursor_agent() -> Optional[str]:
    """Locate cursor-agent CLI binary."""
    import server
    HOME = server.HOME
    env_bin = os.environ.get("CURSOR_AGENT_BIN")
    if env_bin and (os.path.exists(env_bin) or os.path.lexists(env_bin)):
        return env_bin
    p = shutil.which("cursor-agent") or _which_win("cursor-agent")
    if p:
        return p
    candidates = [
        os.path.join(HOME, ".local", "bin", "cursor-agent"),
        "/usr/local/bin/cursor-agent",
    ]
    for c in candidates:
        if os.path.exists(c) or os.path.lexists(c):
            return c
    return None


def find_codex_binary() -> Optional[str]:
    """Locate the Muse: $CODEX_BIN, then PATH, then ~/.local/bin/codex."""
    env_bin = os.environ.get("CODEX_BIN")
    if env_bin:
        return env_bin
    found = shutil.which("codex")
    if found:
        return found
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "codex")
    if os.path.exists(cand) or os.path.lexists(cand):
        return cand
    return None


def find_qwen_binary() -> Optional[str]:
    """Locate the Qwen Code CLI: $QWEN_BIN, then PATH, then ~/.local/bin/qwen."""
    env_bin = os.environ.get("QWEN_BIN")
    if env_bin:
        return env_bin
    found = shutil.which("qwen")
    if found:
        return found
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "qwen.exe" if os.name == "nt" else "qwen")
    if os.path.exists(cand) or os.path.lexists(cand):
        return cand
    return None


def find_kiro_binary() -> Optional[str]:
    """Locate the Kiro CLI: $KIRO_BIN, then PATH (kiro-cli or kiro), then ~/.local/bin."""
    env_bin = os.environ.get("KIRO_BIN")
    if env_bin and (os.path.exists(env_bin) or os.path.lexists(env_bin)):
        return env_bin
    for name in ("kiro-cli", "kiro"):
        found = _which_win(name)
        if found:
            return found
    home = os.path.expanduser("~")
    for name in ("kiro-cli", "kiro"):
        cand = os.path.join(home, ".local", "bin", name + (".exe" if os.name == "nt" else ""))
        if os.path.exists(cand) or os.path.lexists(cand):
            return cand
    return None


def find_kimi_binary() -> Optional[str]:
    """Locate the Kimi Code CLI: $KIMI_BIN, then PATH, then ~/.local/bin/kimi."""
    env_bin = os.environ.get("KIMI_BIN")
    if env_bin and (os.path.exists(env_bin) or os.path.lexists(env_bin)):
        return env_bin
    found = _which_win("kimi")
    if found:
        return found
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "kimi" + (".exe" if os.name == "nt" else ""))
    if os.path.exists(cand) or os.path.lexists(cand):
        return cand
    return None


def find_vibe_binary() -> Optional[str]:
    """Locate the Mistral Vibe CLI: $VIBE_BIN, then PATH, then ~/.local/bin/vibe."""
    env_bin = os.environ.get("VIBE_BIN")
    if env_bin and (os.path.exists(env_bin) or os.path.lexists(env_bin)):
        return env_bin
    found = _which_win("vibe")
    if found:
        return found
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "vibe" + (".exe" if os.name == "nt" else ""))
    if os.path.exists(cand) or os.path.lexists(cand):
        return cand
    return None


def find_devin_binary() -> Optional[str]:
    """Locate Devin CLI / desktop launcher binary."""
    import server
    HOME = server.HOME
    env_bin = os.environ.get("DEVIN_BIN")
    if env_bin and (os.path.exists(env_bin) or os.path.lexists(env_bin)):
        return env_bin
    rust_cli = "/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin"
    if os.path.exists(rust_cli) or os.path.lexists(rust_cli):
        return rust_cli
    user_rust_cli = os.path.join(HOME, "Applications", "Devin.app", "Contents", "Resources", "app", "extensions", "windsurf", "devin", "bin", "devin")
    if os.path.exists(user_rust_cli) or os.path.lexists(user_rust_cli):
        return user_rust_cli
    p = shutil.which("devin") or _which_win("devin")
    if p:
        return p
    # Fallback to devin-desktop (GUI)
    p = _which_win("devin-desktop")
    if p:
        return p
    candidates = [
        "/Applications/Devin.app/Contents/Resources/app/bin/devin-desktop",
        os.path.join(HOME, "Applications", "Devin.app", "Contents", "Resources", "app", "bin", "devin-desktop"),
        "/Applications/Devin.app/Contents/MacOS/Devin",
        "/usr/local/bin/devin-desktop",
        os.path.join(HOME, ".local", "bin", "devin-desktop"),
    ]
    if _is_windows():
        localappdata = os.environ.get("LOCALAPPDATA", "")
        if localappdata:
            candidates.append(os.path.join(localappdata, "Programs", "devin", "Devin.exe"))
    for c in candidates:
        if os.path.exists(c) or os.path.lexists(c):
            return c
    return None
