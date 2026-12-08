from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
import uuid
import tempfile
from typing import Any, Dict, List

from core import subway_home as _sh

_THREAD_LOCKS: Dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _clean(track: str) -> str:
    """Keep only [A-Za-z0-9_-], default to 'main'."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(track or "").strip().lower())
    return cleaned if cleaned else "main"


def _board_file(track: str) -> str:
    base = _sh.subway_dir()
    board_dir = os.path.join(base, "boards")
    os.makedirs(board_dir, exist_ok=True)
    return os.path.join(board_dir, f"{_clean(track)}.json")


@contextlib.contextmanager
def _board_lock(track: str):
    """Serialize all writes with store._state_lock('board-' + track).

    Combines an in-process thread lock (for same-process concurrency) with
    the store file lock (for cross-process safety).
    """
    clean = _clean(track)
    with _THREAD_LOCKS_GUARD:
        tlock = _THREAD_LOCKS.get(clean)
        if tlock is None:
            tlock = threading.Lock()
            _THREAD_LOCKS[clean] = tlock

    tlock.acquire()
    try:
        try:
            from core import store as _store
            flock_cm = _store._state_lock("board-" + clean)
        except Exception:
            import server as _s
            flock_cm = _s._state_lock("board-" + clean)
        with flock_cm:
            yield
    finally:
        tlock.release()


def _write_atomic(path: str, data: Any) -> None:
    """Write JSON through a tmp file + os.replace."""
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def _read_board(path: str) -> Dict[str, Any]:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def is_alive(owner: str) -> bool:
    """Default liveness check. Module-level so tests can monkeypatch.

    owner not starting with 'worker_' -> True.
    Else load via server._load_worker(owner); alive iff m and
    m.get('status') in server.ACTIVE_WORKER_STATES; exceptions -> True.
    """
    try:
        if not str(owner).startswith("worker_"):
            return True
        import server as _s
        m = _s._load_worker(owner)
        if m is None:
            return True
        return m.get("status") in _s.ACTIVE_WORKER_STATES
    except Exception:
        return True


def post(track: str, title: str, by: str = "") -> Dict[str, Any]:
    """Post a new item to the per-track work board."""
    try:
        clean = _clean(track)
        path = _board_file(clean)
        now = time.time()
        item = {
            "id": "b_" + uuid.uuid4().hex[:6],
            "title": str(title) if title is not None else "",
            "status": "open",
            "by": str(by) if by is not None else "",
            "owner": "",
            "lease_until": 0,
            "created": now,
            "updated": now,
        }
        with _board_lock(clean):
            board = _read_board(path)
            board[item["id"]] = item
            _write_atomic(path, board)
        return dict(item)
    except Exception:
        return {}


def claim(track: str, item_id: str, owner: str, lease_seconds: int = 600) -> Dict[str, Any]:
    """Claim an item. Exactly one concurrent claimer wins."""
    try:
        clean = _clean(track)
        path = _board_file(clean)
        with _board_lock(clean):
            board = _read_board(path)
            item = board.get(item_id)
            if not isinstance(item, dict):
                return {"ok": False, "error": "item not found"}

            status = item.get("status")
            current_owner = str(item.get("owner", "") or "")
            lease_until = float(item.get("lease_until", 0) or 0)
            now = time.time()

            can_claim = False
            if status == "open":
                can_claim = True
            elif status == "claimed":
                if now >= lease_until:
                    can_claim = True
                elif current_owner and not is_alive(current_owner):
                    can_claim = True
                elif current_owner == owner:
                    can_claim = True  # idempotent re-claim by same owner

            if not can_claim:
                return {"ok": False, "error": "item not claimable", "item": dict(item)}

            item["status"] = "claimed"
            item["owner"] = str(owner)
            try:
                ls = float(lease_seconds)
            except Exception:
                ls = 600.0
            item["lease_until"] = now + max(ls, 0.0)
            item["updated"] = now
            board[item_id] = item
            _write_atomic(path, board)
            return {"ok": True, "item": dict(item)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def complete(track: str, item_id: str, owner: str) -> Dict[str, Any]:
    """Mark an item done. Only the holding owner can complete it."""
    try:
        clean = _clean(track)
        path = _board_file(clean)
        with _board_lock(clean):
            board = _read_board(path)
            item = board.get(item_id)
            if not isinstance(item, dict):
                return {"ok": False, "error": "item not found"}
            if str(item.get("owner", "")) != str(owner) or item.get("status") != "claimed":
                return {"ok": False, "error": "owner does not hold item", "item": dict(item)}
            item["status"] = "done"
            item["updated"] = time.time()
            board[item_id] = item
            _write_atomic(path, board)
            return {"ok": True, "item": dict(item)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def release(track: str, item_id: str, owner: str) -> Dict[str, Any]:
    """Release a claimed item back to open."""
    try:
        clean = _clean(track)
        path = _board_file(clean)
        with _board_lock(clean):
            board = _read_board(path)
            item = board.get(item_id)
            if not isinstance(item, dict):
                return {"ok": False, "error": "item not found"}
            if str(item.get("owner", "")) != str(owner) or item.get("status") != "claimed":
                return {"ok": False, "error": "owner does not hold item", "item": dict(item)}
            item["status"] = "open"
            item["owner"] = ""
            item["lease_until"] = 0
            item["updated"] = time.time()
            board[item_id] = item
            _write_atomic(path, board)
            return {"ok": True, "item": dict(item)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def items(track: str, status: str = "") -> List[Dict[str, Any]]:
    """Return items on a track, optionally filtered by status."""
    try:
        clean = _clean(track)
        path = _board_file(clean)
        with _board_lock(clean):
            board = _read_board(path)
        vals = [dict(v) for v in board.values() if isinstance(v, dict)]
        if status:
            vals = [v for v in vals if v.get("status") == status]
        vals.sort(key=lambda x: float(x.get("created", 0) or 0))
        return vals
    except Exception:
        return []
