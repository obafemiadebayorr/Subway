"""Chat git bar: the checkout a chat runs in, its branch and changes, branch switching,
commit & push, and per-project scripts. Pure helpers; HTTP wiring is in routes/git_routes.py.

Every git call runs with a list argv (no shell), a timeout, and -C <dir>. Works on Windows:
paths go through os.path and git is found on PATH.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

GIT_TIMEOUT = 20
PUSH_TIMEOUT = 120
REFS_LIMIT = 100


class GitBarError(Exception):
    def __init__(self, status: int, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.status, self.code, self.detail = status, code, detail


def _git(dir_: str, *args: str, timeout: int = GIT_TIMEOUT, check: bool = True) -> str:
    exe = shutil.which("git")
    if not exe:
        raise GitBarError(500, "git_missing", "git is not installed")
    try:
        p = subprocess.run([exe, "-C", dir_, *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise GitBarError(504, "git_timeout", " ".join(args[:2]))
    if check and p.returncode != 0:
        raise GitBarError(409, "git_failed", (p.stderr or p.stdout).strip()[:400])
    return p.stdout


def checkout_dir(dir_: str) -> str:
    """The repo root for a chat folder, or GitBarError(400/404)."""
    d = os.path.realpath(os.path.expanduser(str(dir_ or "").strip()))
    if not dir_ or not os.path.isdir(d):
        raise GitBarError(400, "bad_dir", "folder not found")
    try:
        root = _git(d, "rev-parse", "--show-toplevel").strip()
    except GitBarError:
        raise GitBarError(404, "not_git", "not a git checkout")
    return os.path.realpath(root) if root else d


def _changes(root: str) -> Dict[str, int]:
    """Uncommitted changes against HEAD, untracked files counted as added lines."""
    added = removed = files = 0
    out = _git(root, "diff", "HEAD", "--numstat", check=False)
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files += 1
        if parts[0].isdigit():
            added += int(parts[0])
        if parts[1].isdigit():
            removed += int(parts[1])
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z", check=False)
    for rel in [p for p in untracked.split("\0") if p][:500]:
        files += 1
        try:
            with open(os.path.join(root, rel), "rb") as fh:
                data = fh.read(2_000_000)
            if b"\0" not in data[:8192]:
                added += data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        except OSError:
            pass
    return {"added": added, "removed": removed, "files": files}


def info(dir_: str) -> Dict[str, Any]:
    root = checkout_dir(dir_)
    branch = _git(root, "branch", "--show-current", check=False).strip()
    if not branch:
        branch = _git(root, "rev-parse", "--short", "HEAD", check=False).strip() or "HEAD"
    git_dir = _git(root, "rev-parse", "--git-dir", check=False).strip()
    common = _git(root, "rev-parse", "--git-common-dir", check=False).strip()
    is_worktree = bool(git_dir and common and os.path.realpath(os.path.join(root, git_dir))
                       != os.path.realpath(os.path.join(root, common)))
    upstream = _git(root, "rev-parse", "--abbrev-ref", "@{upstream}", check=False).strip()
    ahead = behind = 0
    if upstream and "fatal" not in upstream:
        counts = _git(root, "rev-list", "--left-right", "--count", f"{upstream}...HEAD", check=False).split()
        if len(counts) == 2 and all(c.isdigit() for c in counts):
            behind, ahead = int(counts[0]), int(counts[1])
    else:
        upstream = ""
    return {"root": root, "name": os.path.basename(root), "branch": branch, "worktree": is_worktree,
            "upstream": upstream, "ahead": ahead, "behind": behind, "changes": _changes(root)}


def refs(dir_: str, q: str = "", limit: int = REFS_LIMIT) -> Dict[str, Any]:
    root = checkout_dir(dir_)
    current = _git(root, "branch", "--show-current", check=False).strip()
    wt_branches = {}
    for block in _git(root, "worktree", "list", "--porcelain", check=False).split("\n\n"):
        path = br = ""
        for line in block.splitlines():
            if line.startswith("worktree "):
                path = line[9:]
            elif line.startswith("branch refs/heads/"):
                br = line[len("branch refs/heads/"):]
        if br and os.path.realpath(path) != root:
            wt_branches[br] = path
    rows: List[Dict[str, Any]] = []
    fmt = "%(refname:short)\t%(committerdate:unix)"
    for kind, ns in (("branch", "refs/heads"), ("remote", "refs/remotes")):
        for line in _git(root, "for-each-ref", "--sort=-committerdate", f"--format={fmt}", ns, check=False).splitlines():
            name, _, ts = line.partition("\t")
            if not name or name.endswith("/HEAD"):
                continue
            kd = "worktree" if name in wt_branches else kind
            rows.append({"name": name, "kind": kd, "current": name == current,
                         "at": int(ts) if ts.isdigit() else 0, "path": wt_branches.get(name, "")})
    rows.sort(key=lambda r: (not r["current"], r["kind"] == "remote", -r["at"]))
    ql = str(q or "").strip().lower()
    if ql:
        rows = [r for r in rows if ql in r["name"].lower()]
    return {"total": len(rows), "refs": rows[: max(1, int(limit or REFS_LIMIT))]}


def switch(dir_: str, ref: str) -> Dict[str, Any]:
    root = checkout_dir(dir_)
    ref = str(ref or "").strip()
    if not ref or ref.startswith("-"):
        raise GitBarError(400, "bad_ref")
    listed = refs(root, limit=100000)["refs"]
    row = next((r for r in listed if r["name"] == ref), None)
    if row is None:
        raise GitBarError(404, "unknown_ref")
    if row["kind"] == "worktree":
        # Checked out in another worktree: git refuses to switch to it here; point the chat there.
        return {"ok": True, "moved_to": row["path"], **info(row["path"])}
    if row["kind"] == "remote":
        local = ref.split("/", 1)[-1]
        _git(root, "switch", "--track", ref) if not any(r["name"] == local for r in listed) else _git(root, "switch", local)
    else:
        _git(root, "switch", ref)
    return {"ok": True, **info(root)}


def commit_push(dir_: str, message: str, push: bool = True) -> Dict[str, Any]:
    """Commit every change in the checkout (the button says so), then push the current branch."""
    root = checkout_dir(dir_)
    msg = str(message or "").strip()
    if not msg:
        raise GitBarError(400, "message_required")
    if not _changes(root)["files"]:
        raise GitBarError(409, "nothing_to_commit")
    _git(root, "add", "--all", "--", ".")
    _git(root, "commit", "-m", msg)
    sha = _git(root, "rev-parse", "--short", "HEAD").strip()
    pushed, push_error = False, ""
    if push:
        branch = _git(root, "branch", "--show-current", check=False).strip()
        has_up = bool(_git(root, "rev-parse", "--abbrev-ref", "@{upstream}", check=False).strip())
        try:
            if has_up:
                _git(root, "push", timeout=PUSH_TIMEOUT)
            elif branch:
                _git(root, "push", "-u", "origin", branch, timeout=PUSH_TIMEOUT)
            pushed = True
        except GitBarError as e:
            push_error = e.detail or e.code
    return {"ok": True, "commit": sha, "pushed": pushed, "push_error": push_error, **info(root)}


# ---- project scripts --------------------------------------------------------------------------

_lock = threading.Lock()


def _scripts_path(base: str) -> str:
    return os.path.join(base, "project_scripts.json")


def _load(base: str) -> Dict[str, List[Dict[str, str]]]:
    try:
        with open(_scripts_path(base), encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(base: str, data: Dict[str, Any]) -> None:
    os.makedirs(base, exist_ok=True)
    tmp = _scripts_path(base) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, _scripts_path(base))


def list_scripts(base: str, dir_: str) -> List[Dict[str, str]]:
    root = checkout_dir(dir_)
    return list(_load(base).get(root, []))


def add_script(base: str, dir_: str, name: str, command: str) -> List[Dict[str, str]]:
    root = checkout_dir(dir_)
    name, command = str(name or "").strip()[:60], str(command or "").strip()[:2000]
    if not name or not command:
        raise GitBarError(400, "name_and_command_required")
    with _lock:
        data = _load(base)
        rows = [r for r in data.get(root, []) if r.get("name") != name]
        rows.append({"id": uuid.uuid4().hex[:8], "name": name, "command": command})
        data[root] = rows
        _save(base, data)
    return rows


def remove_script(base: str, dir_: str, sid: str) -> List[Dict[str, str]]:
    root = checkout_dir(dir_)
    with _lock:
        data = _load(base)
        rows = [r for r in data.get(root, []) if r.get("id") != sid]
        data[root] = rows
        _save(base, data)
    return rows


def run_script(base: str, dir_: str, sid: str) -> Dict[str, Any]:
    """Start a saved script in the checkout, detached; output goes to a log the bar can show."""
    root = checkout_dir(dir_)
    row = next((r for r in _load(base).get(root, []) if r.get("id") == sid), None)
    if row is None:
        raise GitBarError(404, "unknown_script")
    logs = os.path.join(base, "project_scripts")
    os.makedirs(logs, exist_ok=True)
    run_id = f"{sid}-{int(time.time())}"
    log_path = os.path.join(logs, run_id + ".log")
    shell = [os.environ.get("COMSPEC", "cmd.exe"), "/c", row["command"]] if sys.platform == "win32" \
        else [os.environ.get("SHELL") or "/bin/sh", "-lc", row["command"]]
    kw: Dict[str, Any] = {"cwd": root, "stdin": subprocess.DEVNULL}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kw["start_new_session"] = True
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(shell, stdout=log, stderr=subprocess.STDOUT, **kw)
    return {"ok": True, "run": run_id, "pid": proc.pid, "log": log_path, "name": row["name"]}


def script_log(base: str, run_id: str, tail: int = 8000) -> str:
    safe = "".join(c for c in str(run_id or "") if c.isalnum() or c == "-")
    path = os.path.join(base, "project_scripts", safe + ".log")
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - tail))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        raise GitBarError(404, "unknown_run")
