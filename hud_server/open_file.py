"""Open an artifact file (HTML, Markdown, SVG) with the machine's default app, for the HUD's Open button.

Only those document types, only regular files that exist: the HUD never asks the OS to run a program.
"""
import os
import shutil
import subprocess
import sys

OPENABLE = (".html", ".htm", ".md", ".mdx", ".svg")


def check(path: str) -> tuple:
    """(real path, "") when the file may be opened, else ("", reason)."""
    p = os.path.realpath(os.path.expanduser(str(path or "").strip()))
    if not path or not str(path).strip():
        return "", "path is required"
    if not p.lower().endswith(OPENABLE):
        return "", "only HTML, Markdown and SVG files open from here"
    if not os.path.isfile(p):
        return "", "file not found: " + p
    return p, ""


def command(p: str) -> list:
    """The OS's own 'open with the default app' command, or [] where os.startfile does it."""
    if sys.platform == "win32":
        return []
    if sys.platform == "darwin":
        return ["open", p]
    opener = shutil.which("xdg-open") or shutil.which("gio")
    if not opener:
        return ["__none__"]
    return [opener, "open", p] if opener.endswith("gio") else [opener, p]


def open_path(path: str) -> dict:
    p, err = check(path)
    if err:
        return {"ok": False, "error": err}
    cmd = command(p)
    try:
        if not cmd:
            os.startfile(p)  # type: ignore[attr-defined]  # Windows only
        elif cmd == ["__none__"]:
            return {"ok": False, "error": "no default-app opener found (install xdg-utils)"}
        else:
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "path": p}
