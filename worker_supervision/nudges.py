"""Mid-run messages for workers whose CLI has no stdin channel (Antigravity's agy --print).

The supervisor's pump queues a line here; the agent's own PreInvocation hook
(adapters/antigravity_nudge.py) takes the queue before the next model call and injects
it as a system message, so the model actually reads the progress guard's warnings.
Stdlib only: the hook runs on the critical path of every model call."""
import json
import os
import re
from typing import List, Optional

_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def nudge_dir(base: Optional[str] = None) -> str:
    root = base or os.environ.get("SUBWAY_DIR") or os.path.join(os.path.expanduser("~"), ".subway")
    return os.path.join(root, "nudges")


def _key(s: str) -> str:
    return _SAFE.sub("_", str(s or ""))[:120]


def bind_conversation(worker_id: str, conversation: str, base: Optional[str] = None) -> None:
    """Remember which worker a conversation belongs to, for hooks that run without the worker's env."""
    if not worker_id or not conversation:
        return
    d = nudge_dir(base)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "conv-" + _key(conversation))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(worker_id)
    os.replace(tmp, path)


def push(worker_id: str, text: str, base: Optional[str] = None) -> None:
    if not worker_id or not str(text or "").strip():
        return
    d = nudge_dir(base)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, _key(worker_id) + ".jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"text": str(text).strip()}) + "\n")


def worker_for(conversation: str = "", base: Optional[str] = None) -> str:
    wid = (os.environ.get("SUBWAY_WORKER_ID") or "").strip()
    if wid or not conversation:
        return wid
    try:
        with open(os.path.join(nudge_dir(base), "conv-" + _key(conversation)), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def take(worker_id: str, base: Optional[str] = None) -> List[str]:
    """Return and clear the queued messages (rename first, so a concurrent push lands in a new file)."""
    if not worker_id:
        return []
    path = os.path.join(nudge_dir(base), _key(worker_id) + ".jsonl")
    claimed = path + ".%d.taking" % os.getpid()
    try:
        os.replace(path, claimed)
    except OSError:
        return []
    out: List[str] = []
    try:
        with open(claimed, encoding="utf-8") as fh:
            for line in fh:
                try:
                    t = str(json.loads(line).get("text") or "").strip()
                except (ValueError, AttributeError):
                    continue
                if t and t not in out:
                    out.append(t)
    finally:
        try:
            os.remove(claimed)
        except OSError:
            pass
    return out


def clear(worker_id: str, conversation: str = "", base: Optional[str] = None) -> None:
    d = nudge_dir(base)
    for name in ([_key(worker_id) + ".jsonl"] if worker_id else []) + (["conv-" + _key(conversation)] if conversation else []):
        try:
            os.remove(os.path.join(d, name))
        except OSError:
            pass
