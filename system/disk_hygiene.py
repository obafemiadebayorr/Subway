"""Disk hygiene: reclaim space once at HUD start, off the request path.

Old, small laptops fill up with orphaned temp files, finished worker records and
stale git worktrees. Every function here is pure: it takes the directory (and
clock) it works on and returns a summary dict, so tests can pass ``tmp_path``.
The HUD wrapper that runs this in one daemon thread is
:func:`hud_server.lifecycle.start_disk_hygiene`.

Safety rules, in every function:

- never touch a path under a mobile checkout or worktree
  (``subway-context-mobile`` or a ``mobile`` folder)
- never follow a symlink
- one locked or unreadable file never stops the sweep (Windows keeps files open)
- a branch is deleted only when it is merged and old, with ``git branch -d``
  (never ``-D``), and never while checked out

``workers.spawn.prune_worker_branches`` already exists but is not reused here:
it deletes unmerged "applied" branches with ``-D`` and removes worktrees, which
this task's hard rules forbid.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

__all__ = [
    "DEFAULTS",
    "sweep_temp_files",
    "prune_branches",
    "prune_worktrees",
    "sweep_worker_records",
    "sweep_research_records",
    "prune_backups",
    "prune_thread_records",
    "run",
]

LogFn = Optional[Callable[[str], None]]

# Config keys read from config.json, with the defaults the task specifies.
DEFAULTS: Dict[str, int] = {
    # Workers, research and branches follow Settings > Archive (archive_delete_days,
    # archive_branch_days), which default to off: nothing is deleted until the user picks a window.
    "retention_worker_days": 0,
    "retention_research_days": 0,
    "retention_backups_keep": 10,
    "retention_thread_days": 0,  # 0 = off: threads are never deleted by default
}

TMP_MAX_AGE_S = 3600          # a younger temp file may still be mid-write
BRANCH_MAX_AGE_DAYS = 7
BRANCH_PREFIX = "subway/"

# A worker in any of these states is still live (or waiting for a human), never swept.
KEEP_WORKER_STATUSES = frozenset({
    "pending", "pending_approval", "approved", "queued", "launching",
    "running", "stopping", "starting", "claimed", "assigned", "active",
})

_WORKER_FILE_RE = re.compile(r"^(worker_[0-9a-f]{6})\.")


# ---------------------------------------------------------------------------
# small shared helpers
# ---------------------------------------------------------------------------

def _log(log: LogFn, line: str) -> None:
    if log is not None:
        try:
            log(line)
        except Exception:
            pass


def _human(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{n} B"


def _parts(path: str) -> List[str]:
    return [p for p in re.split(r"[\\/]+", str(path or "")) if p]


def _protected(path: str) -> bool:
    """True for a mobile checkout/worktree, which this module must never touch."""
    for part in _parts(path):
        low = part.lower()
        if "subway-context-mobile" in low:
            return True
        if low == "mobile" or low.startswith("mobile-"):
            return True
    return False


def _entry_size(path: str) -> int:
    """Bytes in a file or directory tree, never following a symlink."""
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    if stat.S_ISLNK(st.st_mode):
        return 0
    if stat.S_ISREG(st.st_mode):
        return st.st_size
    if not stat.S_ISDIR(st.st_mode):
        return 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
        for name in filenames:
            fp = os.path.join(dirpath, name)
            try:
                fst = os.lstat(fp)
            except OSError:
                continue
            if stat.S_ISREG(fst.st_mode):
                total += fst.st_size
    return total


def _remove_entry(path: str) -> Tuple[bool, int]:
    """Delete one whole file or directory entry. Returns (removed, bytes freed)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False, 0
    if stat.S_ISLNK(st.st_mode):
        return False, 0  # never follow (or unlink) a link
    size = _entry_size(path)
    try:
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(path, ignore_errors=True)
            return (not os.path.exists(path)), (size if not os.path.exists(path) else 0)
        os.remove(path)
        return True, size
    except OSError:
        return False, 0


def archive_days(config: Optional[Dict[str, Any]], key: str) -> int:
    """Days from a Settings > Archive select ("off", "3" ... "90"); 0 when off or unset."""
    value = (config or {}).get(key, "off")
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _retention(config: Optional[Dict[str, Any]], key: str, archive: int) -> int:
    """An explicit retention_* key wins; otherwise the Settings > Archive choice (off = keep)."""
    if key in (config or {}):
        return _setting(config, key)
    return archive


def _setting(config: Optional[Dict[str, Any]], key: str) -> int:
    value = (config or {}).get(key, DEFAULTS[key])
    try:
        return int(value)
    except (TypeError, ValueError):
        return DEFAULTS[key]


# ---------------------------------------------------------------------------
# 1. temp sweep
# ---------------------------------------------------------------------------

def _is_tmp_name(name: str) -> bool:
    return name.startswith(".tmp-") or name.endswith(".tmp")


def sweep_temp_files(root: str, now: Optional[float] = None,
                     max_age_s: float = TMP_MAX_AGE_S, log: LogFn = None) -> Dict[str, Any]:
    """Delete ``.tmp-*`` / ``*.tmp`` files older than ``max_age_s`` under ``root``.

    A younger file is kept: it may be mid-write. Returns counts and bytes freed.
    """
    now = time.time() if now is None else float(now)
    summary: Dict[str, Any] = {"removed": 0, "kept": 0, "skipped": 0, "freed": 0}
    if not root or _protected(root) or os.path.islink(root) or not os.path.isdir(root):
        _log(log, "disk hygiene: temp sweep skipped (missing, linked or mobile path)")
        return summary
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if _protected(dirpath):
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames
                       if not _protected(os.path.join(dirpath, d))
                       and not os.path.islink(os.path.join(dirpath, d))]
        for name in filenames:
            if not _is_tmp_name(name):
                continue
            path = os.path.join(dirpath, name)
            if _protected(path):
                summary["skipped"] += 1
                continue
            try:
                st = os.lstat(path)
            except OSError:
                summary["skipped"] += 1
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                summary["skipped"] += 1
                continue
            if now - st.st_mtime <= max_age_s:
                summary["kept"] += 1
                continue
            try:
                os.remove(path)
            except OSError:  # Windows lock, permission: keep going
                summary["skipped"] += 1
                continue
            summary["removed"] += 1
            summary["freed"] += st.st_size
    _log(log, f"disk hygiene: temp files removed {summary['removed']} "
              f"({_human(summary['freed'])}), kept {summary['kept']} young")
    return summary


# ---------------------------------------------------------------------------
# 2/3. git branches and worktrees
# ---------------------------------------------------------------------------

def _git(repo: str, *args: str, timeout: int = 60) -> Optional["subprocess.CompletedProcess[str]"]:
    try:
        return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _is_git_repo(repo: str) -> bool:
    res = _git(repo, "rev-parse", "--git-dir")
    return bool(res is not None and res.returncode == 0)


def _branch_exists(repo: str, name: str) -> bool:
    res = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}")
    return bool(res is not None and res.returncode == 0 and res.stdout.strip())


def _default_branch(repo: str) -> str:
    res = _git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if res is not None and res.returncode == 0 and res.stdout.strip():
        name = res.stdout.strip().split("/", 1)[-1]
        if _branch_exists(repo, name):
            return name
    for name in ("main", "master"):
        if _branch_exists(repo, name):
            return name
    return ""


def _worktree_branches(repo: str) -> Set[str]:
    """Every branch checked out in any worktree (porcelain, so paths with spaces survive)."""
    out: Set[str] = set()
    res = _git(repo, "worktree", "list", "--porcelain")
    if res is None or res.returncode != 0:
        return out
    for line in res.stdout.splitlines():
        if line.startswith("branch "):
            branch = line[len("branch "):].strip()
            if branch.startswith("refs/heads/"):
                branch = branch[len("refs/heads/"):]
            if branch:
                out.add(branch)
    return out


def prune_branches(repo: str, now: Optional[float] = None, days: int = BRANCH_MAX_AGE_DAYS,
                   prefix: str = BRANCH_PREFIX, log: LogFn = None) -> Dict[str, Any]:
    """Delete local ``subway/*`` branches merged into the default branch and older than ``days``.

    Uses ``git branch -d`` only, and never the current branch or one checked out in
    any worktree. Unmerged branches are never candidates (``--merged`` filters them).
    """
    now = time.time() if now is None else float(now)
    summary: Dict[str, Any] = {"deleted": [], "kept": [], "freed": 0}
    if not repo or _protected(repo) or not os.path.isdir(repo) or not _is_git_repo(repo):
        _log(log, "disk hygiene: branch prune skipped (not a git repo, or mobile path)")
        return summary
    default = _default_branch(repo)
    if not default:
        _log(log, "disk hygiene: branch prune skipped (no main/master branch)")
        return summary
    merged = _git(repo, "branch", "--merged", default)
    if merged is None or merged.returncode != 0:
        _log(log, "disk hygiene: branch prune skipped (git branch --merged failed)")
        return summary
    checked_out = _worktree_branches(repo)
    head = _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    current = head.stdout.strip() if head is not None and head.returncode == 0 else ""
    cutoff = now - max(0, int(days)) * 86400
    for raw in merged.stdout.splitlines():
        name = raw.strip().lstrip("*+").strip()
        if not name or not name.startswith(prefix):
            continue
        if name == current or name in checked_out:
            summary["kept"].append(name)
            continue
        stamp = _git(repo, "log", "-1", "--format=%ct", name)
        try:
            committed = float((stamp.stdout if stamp is not None else "").strip())
        except (TypeError, ValueError):
            summary["kept"].append(name)
            continue
        if committed > cutoff:
            summary["kept"].append(name)
            continue
        deleted = _git(repo, "branch", "-d", name)
        if deleted is not None and deleted.returncode == 0:
            summary["deleted"].append(name)
        else:
            summary["kept"].append(name)
    _log(log, f"disk hygiene: branches deleted {len(summary['deleted'])}, kept {len(summary['kept'])}")
    return summary


def prune_worktrees(repo: str, log: LogFn = None) -> Dict[str, Any]:
    """``git worktree prune``: drop only entries whose directory is gone. Never removes directories."""
    summary: Dict[str, Any] = {"pruned": 0, "kept": 0, "freed": 0}
    if not repo or _protected(repo) or not os.path.isdir(repo) or not _is_git_repo(repo):
        _log(log, "disk hygiene: worktree prune skipped (not a git repo, or mobile path)")
        return summary
    listed = _git(repo, "worktree", "list", "--porcelain")
    paths: List[str] = []
    if listed is not None and listed.returncode == 0:
        for line in listed.stdout.splitlines():
            if line.startswith("worktree "):
                paths.append(line[len("worktree "):].strip())
    missing = [p for p in paths if p and not os.path.exists(p)]
    res = _git(repo, "worktree", "prune")
    if res is not None and res.returncode == 0:
        summary["pruned"] = len(missing)
    summary["kept"] = max(0, len(paths) - summary["pruned"])
    _log(log, f"disk hygiene: worktrees pruned {summary['pruned']}, kept {summary['kept']}")
    return summary


# ---------------------------------------------------------------------------
# 4. retention: workers, research, backups, threads
# ---------------------------------------------------------------------------

def _worker_status(workers_dir: str, worker_id: str,
                   load_status: Optional[Callable[[str], Any]] = None) -> Optional[str]:
    """The worker's record status, or None when there is no readable record."""
    if load_status is not None:
        try:
            meta = load_status(worker_id)
        except Exception:
            return None
        if isinstance(meta, dict):
            status = meta.get("status")
        else:
            status = meta
        return str(status) if status is not None else None
    try:
        with open(os.path.join(workers_dir, f"{worker_id}.json"), "r", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    return str(meta.get("status")) if isinstance(meta, dict) and meta.get("status") is not None else None


def sweep_worker_records(workers_dir: str, days: int, now: Optional[float] = None,
                         load_status: Optional[Callable[[str], Any]] = None,
                         log: LogFn = None) -> Dict[str, Any]:
    """Delete whole worker record sets older than ``days``, never a live one.

    A record set is every ``worker_<id>.*`` file (json, log, exit, patch, ...) in
    ``workers_dir``; they are deleted together. The record status is checked first:
    running/pending/queued workers are always kept. ``days`` <= 0 disables this.
    """
    now = time.time() if now is None else float(now)
    summary: Dict[str, Any] = {"deleted": [], "kept": [], "freed": 0}
    days = int(days or 0)
    if days <= 0:
        _log(log, "disk hygiene: worker retention off")
        return summary
    if not workers_dir or _protected(workers_dir) or not os.path.isdir(workers_dir) or os.path.islink(workers_dir):
        _log(log, "disk hygiene: worker retention skipped (missing or mobile path)")
        return summary
    cutoff = now - days * 86400
    groups: Dict[str, List[str]] = {}
    try:
        names = os.listdir(workers_dir)
    except OSError:
        names = []
    for name in names:
        match = _WORKER_FILE_RE.match(name)
        if not match:
            continue
        path = os.path.join(workers_dir, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        groups.setdefault(match.group(1), []).append(path)
    for worker_id, paths in sorted(groups.items()):
        status = (_worker_status(workers_dir, worker_id, load_status) or "").lower()
        if status in KEEP_WORKER_STATUSES:
            summary["kept"].append(worker_id)
            continue
        try:
            newest = max(os.lstat(p).st_mtime for p in paths)
        except OSError:
            summary["kept"].append(worker_id)
            continue
        if newest > cutoff:
            summary["kept"].append(worker_id)
            continue
        removed = False
        for path in paths:
            try:
                size = os.lstat(path).st_size
                os.remove(path)
            except OSError:  # a locked file is left behind; the rest still go
                continue
            removed = True
            summary["freed"] += size
        if removed:
            summary["deleted"].append(worker_id)
        else:
            summary["kept"].append(worker_id)
    _log(log, f"disk hygiene: worker records deleted {len(summary['deleted'])} "
              f"({_human(summary['freed'])}), kept {len(summary['kept'])}")
    return summary


def sweep_research_records(research_dir: str, days: int, now: Optional[float] = None,
                           log: LogFn = None) -> Dict[str, Any]:
    """Delete whole entries under ``research_dir`` older than ``days`` (mtime). 0 disables."""
    now = time.time() if now is None else float(now)
    summary: Dict[str, Any] = {"deleted": [], "kept": 0, "freed": 0}
    days = int(days or 0)
    if days <= 0:
        _log(log, "disk hygiene: research retention off")
        return summary
    if not research_dir or _protected(research_dir) or not os.path.isdir(research_dir) or os.path.islink(research_dir):
        _log(log, "disk hygiene: research retention skipped (missing or mobile path)")
        return summary
    cutoff = now - days * 86400
    try:
        names = sorted(os.listdir(research_dir))
    except OSError:
        names = []
    for name in names:
        path = os.path.join(research_dir, name)
        if _protected(path):
            continue
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or st.st_mtime > cutoff:
            summary["kept"] += 1
            continue
        removed, freed = _remove_entry(path)
        if removed:
            summary["deleted"].append(name)
            summary["freed"] += freed
        else:
            summary["kept"] += 1
    _log(log, f"disk hygiene: research records deleted {len(summary['deleted'])} "
              f"({_human(summary['freed'])}), kept {summary['kept']}")
    return summary


def prune_backups(backups_dir: str, keep: int, log: LogFn = None) -> Dict[str, Any]:
    """Keep the newest ``keep`` entries in ``backups_dir`` by mtime and delete the rest. 0 disables."""
    summary: Dict[str, Any] = {"kept": [], "deleted": [], "freed": 0}
    keep = int(keep or 0)
    if keep <= 0:
        _log(log, "disk hygiene: backup retention off")
        return summary
    if not backups_dir or _protected(backups_dir) or not os.path.isdir(backups_dir) or os.path.islink(backups_dir):
        _log(log, "disk hygiene: backup retention skipped (missing or mobile path)")
        return summary
    entries: List[Tuple[float, str, str]] = []
    try:
        names = os.listdir(backups_dir)
    except OSError:
        names = []
    for name in names:
        path = os.path.join(backups_dir, name)
        if _protected(path):
            continue
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):  # never follow a link
            continue
        entries.append((st.st_mtime, name, path))
    entries.sort(key=lambda e: (e[0], e[1]), reverse=True)
    for index, (_mtime, name, path) in enumerate(entries):
        if index < keep:
            summary["kept"].append(name)
            continue
        removed, freed = _remove_entry(path)
        if removed:
            summary["deleted"].append(name)
            summary["freed"] += freed
        else:
            summary["kept"].append(name)
    _log(log, f"disk hygiene: backups deleted {len(summary['deleted'])} "
              f"({_human(summary['freed'])}), kept {len(summary['kept'])}")
    return summary


def prune_thread_records(threads_dir: str, days: int, now: Optional[float] = None,
                         log: LogFn = None) -> Dict[str, Any]:
    """Delete whole thread record files (``*.jsonl``) older than ``days``. 0 (the default) is off."""
    now = time.time() if now is None else float(now)
    summary: Dict[str, Any] = {"deleted": [], "kept": 0, "freed": 0}
    days = int(days or 0)
    if days <= 0:
        _log(log, "disk hygiene: thread retention off")
        return summary
    if not threads_dir or _protected(threads_dir) or not os.path.isdir(threads_dir) or os.path.islink(threads_dir):
        _log(log, "disk hygiene: thread retention skipped (missing or mobile path)")
        return summary
    cutoff = now - days * 86400
    try:
        names = sorted(os.listdir(threads_dir))
    except OSError:
        names = []
    for name in names:
        if not name.endswith(".jsonl"):
            continue  # one file is one whole thread record; never split it
        path = os.path.join(threads_dir, name)
        if _protected(path):
            continue
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_mtime > cutoff:
            summary["kept"] += 1
            continue
        try:
            size = st.st_size
            os.remove(path)
        except OSError:
            summary["kept"] += 1
            continue
        summary["deleted"].append(name)
        summary["freed"] += size
    _log(log, f"disk hygiene: thread records deleted {len(summary['deleted'])} "
              f"({_human(summary['freed'])}), kept {summary['kept']}")
    return summary


# ---------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------

def run(subway_dir: str, repo: Optional[str] = None, config: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None, log: LogFn = None) -> Dict[str, Any]:
    """Run every step once. ``subway_dir`` is SUBWAY_DIR, ``repo`` the HUD's git checkout."""
    now = time.time() if now is None else float(now)
    cfg = dict(config or {})
    subway_dir = str(subway_dir or "")
    out: Dict[str, Any] = {}

    def _sub(name: str) -> str:
        return os.path.join(subway_dir, name) if subway_dir else ""

    def _step(key: str, fn: Callable[[], Dict[str, Any]]) -> None:
        try:
            out[key] = fn()
        except Exception as exc:  # one bad folder must not stop the rest
            out[key] = {"error": str(exc)}
            _log(log, f"disk hygiene: {key} failed: {exc}")

    branch_days = archive_days(cfg, "archive_branch_days")
    record_days = archive_days(cfg, "archive_delete_days")
    _step("temp", lambda: sweep_temp_files(subway_dir, now=now, log=log))
    if repo:
        if branch_days:
            _step("branches", lambda: prune_branches(repo, now=now, days=branch_days, log=log))
        _step("worktrees", lambda: prune_worktrees(repo, log=log))
    _step("workers", lambda: sweep_worker_records(
        _sub("workers"), _retention(cfg, "retention_worker_days", record_days), now=now, log=log))
    _step("research", lambda: sweep_research_records(
        _sub("research"), _retention(cfg, "retention_research_days", record_days), now=now, log=log))
    _step("backups", lambda: prune_backups(
        _sub("backups"), _setting(cfg, "retention_backups_keep"), log=log))
    _step("threads", lambda: prune_thread_records(
        _sub("threads"), _setting(cfg, "retention_thread_days"), now=now, log=log))
    return out
