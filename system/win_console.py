"""Windows: stop console children from opening visible windows.

A Subway process started without a console (the HUD launched by the VS Code
extension, a service, pythonw) makes Windows give every console child it starts
(git, node, powershell, py) a NEW visible console window. On Windows 11 each
one opens a Windows Terminal window.

``CREATE_NO_WINDOW`` alone is not enough: it only covers the direct child. An
agent spawned that way has no console either, so every console program the
agent itself starts (python hooks, node MCP servers, git) gets yet another
visible console. Consoles are inherited, not flags — so ``install()`` gives
children a HIDDEN console instead: no ``CREATE_NO_WINDOW``, but a
``STARTUPINFO`` with ``wShowWindow = SW_HIDE``. The child's console window
never appears, and everything the child spawns attaches to that same hidden
console silently, at any depth.

Rules:
- Only on Windows, and only when this process has no console of its own. A
  process with a console shares it with its children, so nothing pops up and
  inherited output must keep reaching that console.
- A caller that passes CREATE_NEW_CONSOLE or CREATE_NO_WINDOW keeps its choice:
  a terminal Subway opens on purpose still opens.
- DETACHED_PROCESS is dropped in favour of the hidden console: detach only
  means "no console", and a hidden console serves the same purpose while also
  silencing the detached process's own children.
- Opt out with SUBWAY_SHOW_CONSOLES=1.
"""
from __future__ import annotations

import os
import subprocess

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_CONSOLE = 0x00000010
DETACHED_PROCESS = 0x00000008
SW_HIDE = 0
_CONSOLE_FLAGS = CREATE_NO_WINDOW | CREATE_NEW_CONSOLE | DETACHED_PROCESS

_installed = False


def _has_console() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.kernel32.GetConsoleWindow())  # type: ignore[attr-defined]
    except Exception:
        return True  # unknown: leave behaviour unchanged


def hidden_flags(flags: int) -> int:
    """The creationflags to use: keep an explicit console choice, else detach is
    dropped so the child gets a (hidden) console its own children can inherit."""
    flags = int(flags or 0)
    if flags & (CREATE_NEW_CONSOLE | CREATE_NO_WINDOW):
        return flags
    return flags & ~DETACHED_PROCESS


def _hide_console_startupinfo(startupinfo):
    """Merge SW_HIDE into a STARTUPINFO, creating one when the caller passed none."""
    if not hasattr(subprocess, "STARTUPINFO"):
        return startupinfo
    if startupinfo is None:
        startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0x1)
    startupinfo.wShowWindow = SW_HIDE
    return startupinfo


def install(*, force: bool = False) -> bool:
    """Patch subprocess.Popen once. Returns True when the patch is active."""
    global _installed
    if _installed:
        return True
    if os.environ.get("SUBWAY_SHOW_CONSOLES"):
        return False
    if not force and (os.name != "nt" or _has_console()):
        return False
    original_init = subprocess.Popen.__init__

    def _init(self, *args, **kwargs):
        flags = int(kwargs.get("creationflags", 0) or 0)
        kwargs["creationflags"] = hidden_flags(flags)
        if not (flags & (CREATE_NEW_CONSOLE | CREATE_NO_WINDOW)):
            kwargs["startupinfo"] = _hide_console_startupinfo(kwargs.get("startupinfo"))
        original_init(self, *args, **kwargs)

    _init.__wrapped__ = original_init  # type: ignore[attr-defined]
    subprocess.Popen.__init__ = _init  # type: ignore[method-assign]
    _installed = True
    return True
