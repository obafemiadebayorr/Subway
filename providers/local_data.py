"""Local data an uninstalled provider left behind, and the user's opt-in delete of it.

Uninstalling a provider removes its program only; its folders keep the old chats, so Subway can
still read them. This module lists what an uninstalled provider left (with sizes) and deletes it
only when the user asks, one provider at a time. Guards: the provider must not be installed, every
path must sit strictly inside the home folder, and a folder another installed provider uses (or one
that holds or sits inside such a folder, or Subway's own) is never touched.
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

from providers import registry

_SIZE_BUDGET_S = 2.0


def _norm(p: str | Path) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(str(p))))


def _inside(child: str, parent: str) -> bool:
    child, parent = _norm(child), _norm(parent)
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def _subway_dirs(home: Path) -> list[str]:
    out = [str(home / ".subway"), str(home / ".subway-context")]
    for env in ("SUBWAY_DIR", "SUBWAY_HOME"):
        v = os.environ.get(env)
        if v:
            out.append(v)
    return out


def _size(path: str, deadline: float) -> tuple[int, bool]:
    """Bytes under path (symlinks not followed) and whether the count finished in time."""
    total, stack = 0, [path]
    while stack:
        if time.monotonic() > deadline:
            return total, False
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total, True


def _blocked(path: str, home: Path, installed_homes: list[str]) -> str:
    """Why this path may not be deleted, or "" when it may."""
    if os.path.islink(path):
        return "is a link"
    if not _inside(path, str(home)) or _norm(path) == _norm(home):
        return "outside the home folder"
    for s in _subway_dirs(home):
        if _inside(path, s) or _inside(s, path):
            return "Subway's own folder"
    for h in installed_homes:
        if _inside(path, h) or _inside(h, path):
            return "shared with an installed provider"
    return ""


def _plan(entry: dict[str, Any], all_entries: list[dict[str, Any]], home: Path) -> list[dict[str, Any]]:
    installed_homes = [h for e in all_entries if e.get("installed") and e.get("id") != entry.get("id")
                       for h in (e.get("homes") or [])]
    out = []
    for h in entry.get("homes") or []:
        if not h or not os.path.lexists(h):
            continue
        out.append({"path": h, "blocked": _blocked(h, home, installed_homes)})
    return out


def leftovers(home_dir: str | Path | None = None, force: bool = False) -> list[dict[str, Any]]:
    """Uninstalled providers that still have folders on disk, with sizes."""
    home = Path(home_dir or Path.home())
    entries = registry.providers(home_dir=home_dir, force=force)
    deadline = time.monotonic() + _SIZE_BUDGET_S
    rows = []
    for e in entries:
        if e.get("installed") or e.get("kind") != "catalog":
            continue
        paths = _plan(e, entries, home)
        if not paths:
            continue
        total, exact = 0, True
        for p in paths:
            if p["blocked"]:
                p["bytes"] = 0
                continue
            n, done = _size(p["path"], deadline)
            p["bytes"] = n
            total += n
            exact = exact and done
        rows.append({"id": e["id"], "name": e.get("name") or e["id"], "paths": paths,
                     "bytes": total, "exact": exact,
                     "deletable": any(not p["blocked"] for p in paths)})
    return rows


def delete(provider_id: str, confirm: str, home_dir: str | Path | None = None) -> tuple[int, dict[str, Any]]:
    """Delete an uninstalled provider's leftover folders. ``confirm`` must repeat the provider id."""
    pid = str(provider_id or "").strip().lower()
    if not pid or str(confirm or "").strip().lower() != pid:
        return 400, {"error": "Confirm by repeating the provider id."}
    home = Path(home_dir or Path.home())
    entries = registry.providers(home_dir=home_dir, force=True)
    entry = next((e for e in entries if e.get("id") == pid), None)
    if entry is None or entry.get("kind") != "catalog":
        return 404, {"error": "unknown provider"}
    if entry.get("installed"):
        return 409, {"error": f"{entry.get('name') or pid} is still installed. Uninstall it first."}
    removed, skipped, freed = [], [], 0
    for p in _plan(entry, entries, home):
        if p["blocked"]:
            skipped.append({"path": p["path"], "reason": p["blocked"]})
            continue
        n, _ = _size(p["path"], time.monotonic() + _SIZE_BUDGET_S)
        try:
            if os.path.isdir(p["path"]):
                shutil.rmtree(p["path"])
            else:
                os.remove(p["path"])
        except OSError as exc:
            skipped.append({"path": p["path"], "reason": str(exc)})
            continue
        removed.append(p["path"])
        freed += n
    registry.clear_cache()
    return 200, {"ok": bool(removed) and not skipped, "removed": removed, "skipped": skipped, "bytes": freed}
