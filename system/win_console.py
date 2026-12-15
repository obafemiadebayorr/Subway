"""Windows: stop console children from opening visible windows.

A Subway process started without a console (the HUD launched by the VS Code
extension, a service, pythonw) makes Windows give every console child it starts
(git, node, powershell, py) a NEW visible console window. On Windows 11 each
one opens a Windows Terminal window. ``install()`` makes ``subprocess.Popen``
default to CREATE_NO_WINDOW in that case, so no call site has to remember it.

Rules:
- Only on Windows, and only when this process has no console of its own. A
  process with a console shares it with its children, so nothing pops up and
  inherited output must keep reaching that console.
- A caller that passes its own console flags (CREATE_NEW_CONSOLE,
  DETACHED_PROCESS, CREATE_NO_WINDOW) keeps them: a terminal Subway opens on
  purpose still opens.
- Opt out with SUBWAY_SHOW_CONSOLES=1.
"""
from __future__ import annotations

import os
import subprocess

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_CONSOLE = 0x00000010
DETACHED_PROCESS = 0x00000008
_CONSOLE_FLAGS = CREATE_NO_WINDOW | CREATE_NEW_CONSOLE | DETACHED_PROCESS

_installed = False


def _has_console() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.kernel32.GetConsoleWindow())  # type: ignore[attr-defined]
    except Exception:
        return True  # unknown: leave behaviour unchanged


def hidden_flags(flags: int) -> int:
    """The creationflags to use: add CREATE_NO_WINDOW unless a console flag is already chosen."""
    flags = int(flags or 0)
    if flags & _CONSOLE_FLAGS:
        return flags
    return flags | CREATE_NO_WINDOW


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
        kwargs["creationflags"] = hidden_flags(kwargs.get("creationflags", 0))
        original_init(self, *args, **kwargs)

    _init.__wrapped__ = original_init  # type: ignore[attr-defined]
    subprocess.Popen.__init__ = _init  # type: ignore[method-assign]
    _installed = True
    return True
