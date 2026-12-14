"""Incremental SQLite index over worker metadata.

Keeps a local `~/.subway/index.db` (WAL mode) mirroring `worker_*.json` files so
hot paths can query worker session ids without re-reading/parsing thousands of
unchanged files on every call. Only newly written/changed files are opened;
unchanged `(mtime_ns, size)` rows are skipped; stale rows are deleted.

Callers should treat any `sqlite3.Error` as a signal to fall back to a direct
filesystem scan (see registry._worker_chat_session_ids_uncached and
chat_readers.copilot._copilot_worker_index_scan).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS worker_index (
    path TEXT PRIMARY KEY,
    mtime_ns INTEGER,
    size INTEGER,
    worker_id TEXT,
    provider TEXT,
    status TEXT,
    session_ids_json TEXT,
    copilot_sid TEXT,
    record_json TEXT
)
"""

INDEX_DB_FILENAME = "index.db"

# Fields on a worker record that can carry a provider session id.
_SESSION_ID_FIELDS = ("session_id", "copilot_session_id", "conversation", "thread")

_BAD_SESSION_VALUES = ("", "None", "null")

_WRITE_LOCK = threading.Lock()


def db_path() -> str:
    """Location of the index DB: $SUBWAY_INDEX_DB, else <SUBWAY_DIR|~/.subway>/index.db."""
    explicit = os.environ.get("SUBWAY_INDEX_DB")
    if explicit:
        return explicit
    base = os.environ.get("SUBWAY_DIR") or os.path.expanduser(os.path.join("~", ".subway"))
    return os.path.join(base, INDEX_DB_FILENAME)


def _connect(path: Optional[str] = None) -> sqlite3.Connection:
    target = path or db_path()
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    con = sqlite3.connect(target, timeout=5.0)
    try:
        con.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass  # read-only location: WAL is a preference, not a requirement
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute(SCHEMA)
    return con


def _norm_dirs(dirs: Iterable[str]) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for d in dirs or []:
        if not d:
            continue
        try:
            nd = os.path.abspath(os.path.expanduser(os.fspath(d)))
        except (OSError, TypeError, ValueError):
            continue
        if nd in seen:
            continue
        seen.add(nd)
        out.append(nd)
    return out


def _is_worker_file(name: str) -> bool:
    return name.startswith("worker_") and name.endswith(".json")


def _scan_worker_files(dirs: List[str]) -> Dict[str, Tuple[int, int]]:
    """path -> (mtime_ns, size) for every worker_*.json in the dirs (no recursion)."""
    found: Dict[str, Tuple[int, int]] = {}
    for d in dirs:
        try:
            with os.scandir(d) as it:
                for entry in it:
                    if not _is_worker_file(entry.name):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    try:
                        path = os.path.abspath(entry.path)
                    except (OSError, ValueError):
                        continue
                    found[path] = (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            continue
    return found


def _extract_log_session_id(log_file: Any) -> Optional[str]:
    """Session id from the first line of a worker log ({"type":"session","id":...})."""
    if not isinstance(log_file, str) or not log_file or not os.path.isfile(log_file):
        return None
    try:
        with open(log_file, "r", encoding="utf-8", errors="replace") as lf:
            first = lf.read(1024).split("\n", 1)[0]
        rec = json.loads(first)
    except Exception:
        return None
    if isinstance(rec, dict) and rec.get("type") == "session" and isinstance(rec.get("id"), str):
        return rec["id"]
    return None


def _extract_session_ids(worker: Dict[str, Any]) -> List[str]:
    out: Set[str] = set()
    for field in _SESSION_ID_FIELDS:
        session_id = worker.get(field)
        if session_id and str(session_id) not in _BAD_SESSION_VALUES:
            out.add(str(session_id))
    log_sid = _extract_log_session_id(worker.get("log_file"))
    if log_sid and log_sid not in _BAD_SESSION_VALUES:
        out.add(log_sid)
    return sorted(out)


def _copilot_sid(worker: Dict[str, Any]) -> Optional[str]:
    sid = worker.get("conversation") or worker.get("thread")
    return str(sid) if sid else None


def _parse_worker_file(path: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """(parsed worker dict or None, raw file text)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except OSError:
        return None, ""
    try:
        worker = json.loads(raw)
    except ValueError:
        return None, raw
    if not isinstance(worker, dict):
        return None, raw
    return worker, raw


def _row_for(path: str, mtime_ns: int, size: int) -> Tuple[str, int, int, Optional[str], Optional[str], Optional[str], str, Optional[str], str]:
    worker, raw = _parse_worker_file(path)
    if worker is None:
        # Corrupt/unreadable: remember it (so we don't re-parse every sync) but expose nothing.
        return (path, mtime_ns, size, None, None, None, "[]", None, raw if raw else "")
    worker_id = worker.get("id")
    provider = worker.get("provider")
    status = worker.get("status")
    session_ids = _extract_session_ids(worker)
    copilot_sid = _copilot_sid(worker) if str(provider or "") == "copilot" else None
    record_json = json.dumps(worker, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (
        path,
        mtime_ns,
        size,
        str(worker_id) if worker_id not in (None, "") else None,
        str(provider) if provider not in (None, "") else None,
        str(status) if status not in (None, "") else None,
        json.dumps(session_ids, separators=(",", ":")),
        copilot_sid,
        record_json,
    )


def sync_worker_dirs(dirs: Iterable[str]) -> Dict[str, int]:
    """Bring the SQLite index in sync with worker_*.json files in `dirs`.

    Skips rows whose (mtime_ns, size) are unchanged; only opens/parses new or
    changed files; deletes rows inside `dirs` whose files no longer exist.
    Returns simple counts. Raises sqlite3.Error on database failure.
    """
    norm_dirs = _norm_dirs(dirs)
    scanned = _scan_worker_files(norm_dirs)

    con = _connect()
    try:
        existing: Dict[str, Tuple[int, int]] = {}
        existing_paths: Set[str] = set()
        for path, mtime_ns, size in con.execute("SELECT path, mtime_ns, size FROM worker_index"):
            existing_paths.add(path)
            existing[path] = (int(mtime_ns or 0), int(size or 0))

        to_upsert: List[Tuple[str, int, int, Optional[str], Optional[str], Optional[str], str, Optional[str], str]] = []
        skipped = 0
        for path, (mtime_ns, size) in scanned.items():
            prev = existing.get(path)
            if prev is not None and prev == (mtime_ns, size):
                skipped += 1
                continue
            to_upsert.append(_row_for(path, mtime_ns, size))

        stale: List[str] = []
        for path in existing_paths:
            if path in scanned:
                continue
            # only forget rows inside directories we just scanned
            parent = os.path.dirname(path)
            if any(parent == d for d in norm_dirs):
                stale.append(path)

        with _WRITE_LOCK:
            with con:
                if to_upsert:
                    con.executemany(
                        """INSERT INTO worker_index
                           (path, mtime_ns, size, worker_id, provider, status, session_ids_json, copilot_sid, record_json)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(path) DO UPDATE SET
                               mtime_ns=excluded.mtime_ns,
                               size=excluded.size,
                               worker_id=excluded.worker_id,
                               provider=excluded.provider,
                               status=excluded.status,
                               session_ids_json=excluded.session_ids_json,
                               copilot_sid=excluded.copilot_sid,
                               record_json=excluded.record_json""",
                        to_upsert,
                    )
                if stale:
                    con.executemany("DELETE FROM worker_index WHERE path = ?", [(p,) for p in stale])
    finally:
        con.close()

    return {
        "scanned": len(scanned),
        "updated": len(to_upsert),
        "skipped": skipped,
        "deleted": len(stale),
    }


def _path_in_dirs(path: str, dirs: List[str]) -> bool:
    parent = os.path.dirname(path)
    return any(parent == d for d in dirs)


def get_worker_session_ids(dirs: Iterable[str]) -> Set[str]:
    """Union of provider session ids for workers in `dirs`, queried from SQLite.

    Pure SELECT (no filesystem scan): call sync_worker_dirs first for freshness.
    """
    norm_dirs = _norm_dirs(dirs)
    if not norm_dirs:
        return set()
    con = _connect()
    try:
        ids: Set[str] = set()
        for path, session_ids_json in con.execute("SELECT path, session_ids_json FROM worker_index"):
            if not _path_in_dirs(path, norm_dirs):
                continue
            try:
                items = json.loads(session_ids_json or "[]")
            except ValueError:
                continue
            if isinstance(items, list):
                for item in items:
                    if item is not None and str(item) not in _BAD_SESSION_VALUES:
                        ids.add(str(item))
        return ids
    finally:
        con.close()


def get_copilot_worker_index(dirs: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """Copilot session id -> worker record for provider=='copilot' workers in `dirs`.

    Pure SELECT (no filesystem scan): call sync_worker_dirs first for freshness.
    """
    norm_dirs = _norm_dirs(dirs)
    if not norm_dirs:
        return {}
    con = _connect()
    try:
        result: Dict[str, Dict[str, Any]] = {}
        for path, copilot_sid, record_json in con.execute(
            "SELECT path, copilot_sid, record_json FROM worker_index WHERE provider = 'copilot' AND copilot_sid IS NOT NULL AND copilot_sid != ''"
        ):
            if not copilot_sid or not _path_in_dirs(path, norm_dirs):
                continue
            try:
                worker = json.loads(record_json or "")
            except ValueError:
                continue
            if isinstance(worker, dict):
                result[str(copilot_sid)] = worker
        return result
    finally:
        con.close()
