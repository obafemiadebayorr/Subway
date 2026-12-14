"""Per-chat FIFO message queue for messages sent while a headless reply is running."""
import json
import os
import re
import tempfile
import threading
import time
from typing import List

import server as _s

_QUEUE_LOCK = threading.Lock()


def _safe_part(val: str) -> str:
    """Return a basename-safe identifier component."""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(val or "").strip())
    cleaned = cleaned.replace("..", "_").lstrip(".")
    return cleaned or "unknown"


def _queue_path(source: str, chat_id: str) -> str:
    src = _safe_part((source or "").strip().lower())
    cid = (chat_id or "").strip().lstrip("@")
    if src and cid.startswith(f"{src}-"):
        cid = cid[len(src) + 1:]
    safe_cid = _safe_part(cid)
    qdir = os.path.join(_s.SUBWAY_DIR, "chat.queue")
    return os.path.join(qdir, f"{src}_{safe_cid}.json")


def _read_items(path: str) -> List[dict]:
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict) and "text" in x]
    except Exception:
        pass
    return []


def _write_items_atomic(path: str, items: List[dict]) -> None:
    qdir = os.path.dirname(path)
    os.makedirs(qdir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".cq_", suffix=".tmp", dir=qdir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(items, f)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
        raise


def _emit_queue_manifest(source: str, chat_id: str, action: str, text: str, entity_id: str) -> None:
    try:
        from manifest.envelope import make_envelope
        from manifest.store import append_event
        src = _safe_part((source or "").strip().lower())
        cid = (chat_id or "").strip().lstrip("@")
        thread_id = cid or src or "main"  # the chat's own manifest thread (threads/<chat id>), which the HUD reads
        ev = make_envelope(
            thread=thread_id,
            provider="subway",
            origin="subway",
            role="subway",
            block={
                "type": "queue_item",
                "entity_id": entity_id,
                "action": action,
                "text": str(text),
                "when": {"kind": "next"},
                "target_lane": src,
            },
            actor={"kind": "chat", "id": thread_id, "verified": True},
        )
        append_event(thread_id, ev)
    except Exception:
        pass


def put(source: str, chat_id: str, text: str) -> bool:
    """Append {text, ts} to the chat's queue file. Never raises."""
    try:
        path = _queue_path(source, chat_id)
        ts = time.time()
        with _QUEUE_LOCK:
            items = _read_items(path)
            item_id = f"q_{int(ts * 1000)}_{len(items)}"
            items.append({"id": item_id, "text": str(text), "ts": ts})
            _write_items_atomic(path, items)
        _emit_queue_manifest(source, chat_id, "queued", str(text), item_id)
        return True
    except Exception:
        return False


def take_all(source: str, chat_id: str) -> List[str]:
    """Return queued texts in FIFO order and delete the queue file. Never raises."""
    try:
        path = _queue_path(source, chat_id)
        with _QUEUE_LOCK:
            items = _read_items(path)
            try:
                if os.path.exists(path):
                    os.unlink(path)
            except Exception:
                pass
        for x in items:
            _emit_queue_manifest(
                source,
                chat_id,
                "dispatched",
                str(x.get("text", "")),
                str(x.get("id") or f"q_{int(float(x.get('ts', 0)) * 1000)}"),
            )
        return [str(x["text"]) for x in items]
    except Exception:
        return []


def drop(source: str, chat_id: str) -> int:
    """Forget this chat's queued texts (a held turn was denied). Never raises."""
    try:
        path = _queue_path(source, chat_id)
        with _QUEUE_LOCK:
            items = _read_items(path)
            try:
                if os.path.exists(path):
                    os.unlink(path)
            except Exception:
                pass
        for x in items:
            _emit_queue_manifest(
                source,
                chat_id,
                "dropped",
                str(x.get("text", "")),
                str(x.get("id") or f"q_{int(float(x.get('ts', 0)) * 1000)}"),
            )
        return len(items)
    except Exception:
        return 0


def pending(source: str, chat_id: str) -> int:
    """Return the number of queued messages for this chat. Never raises."""
    try:
        path = _queue_path(source, chat_id)
        with _QUEUE_LOCK:
            return len(_read_items(path))
    except Exception:
        return 0
