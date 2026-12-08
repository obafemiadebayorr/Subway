"""Restore manifest history lost to a whole-thread reset.

Until the fix in manifest.ingest, a reader-version bump for ONE provider reset a
swapped conversation's root thread and dropped every provider's native events,
while only that one provider's source was re-read. The pre-reset log survives as
``manifest.jsonl.bak``. For each thread with a backup this merges back the native
events of providers that were NOT re-read (their provider has no native events in
the current log), orders the result by time, and rewrites the log once.

Runs once per backup (a marker records the backup's size and mtime), keeps a
dated copy of both files before writing, and never raises.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from manifest import store

_LOG = logging.getLogger("subway.manifest")
_MARKER = "recovered.json"
_VERSION = 2


def _drop_index(thread: str, path: str, base_dir: Optional[str]) -> None:
    """Remove the id sidecar and the seq->offset index so both rebuild from the new log."""
    for side in (path + ".ids", os.path.join(os.path.dirname(path), "manifest.idx")):
        if os.path.exists(side):
            os.remove(side)
    store.clear_cache(thread, base_dir=base_dir)
    try:
        from manifest import index as _index
        _index.clear_index_cache()
    except Exception:
        pass


def _read_lines(path: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if isinstance(d, dict):
                    out.append(d)
    except OSError:
        pass
    return out


def _native(d: Dict[str, Any]) -> bool:
    return str(d.get("origin") or "native") == "native"


def _ts(d: Dict[str, Any]) -> Optional[float]:
    try:
        v = float(d.get("ts"))
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _seq(d: Dict[str, Any]) -> int:
    try:
        return int(d.get("seq") or 0)
    except (TypeError, ValueError):
        return 0


def plan_merge(backup: List[Dict[str, Any]], current: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """Return (merged events in time order, number restored). Pure; no I/O."""
    reread = {str(d.get("provider") or "") for d in current if _native(d)}
    have = {str(d.get("id")) for d in current if d.get("id")}
    lost: List[Dict[str, Any]] = []
    for d in backup:
        if not _native(d):
            continue  # non-native events were kept by the reset
        if str(d.get("provider") or "") in reread:
            continue  # this provider was re-decoded; the current copy wins
        if d.get("id") and str(d.get("id")) in have:
            continue
        lost.append(d)
    if not lost:
        return current, 0
    merged = current + lost
    # Order by time; an event without a timestamp keeps the time of the event
    # before it in its own log, so optimistic rows stay next to their turn.
    keyed: List[Tuple[float, int, int, Dict[str, Any]]] = []
    for src, rows in ((0, current), (1, lost)):
        last = 0.0
        for d in sorted(rows, key=_seq):
            t = _ts(d)
            last = t if t is not None else last
            keyed.append((last, src, _seq(d), d))
    keyed.sort(key=lambda k: (k[0], k[2], k[1]))
    merged = [k[3] for k in keyed]
    return merged, len(lost)


def recover_thread(thread: str, base_dir: Optional[str] = None) -> int:
    """Merge lost native events back from manifest.jsonl.bak. Returns events restored."""
    try:
        tdir = store.get_thread_dir(thread, base_dir=base_dir)
        path = os.path.join(tdir, "manifest.jsonl")
        bak = path + ".bak"
        if not os.path.exists(bak) or not os.path.exists(path):
            return 0
        st = os.stat(bak)
        stamp = {"bak_size": st.st_size, "bak_mtime": st.st_mtime}
        marker = os.path.join(tdir, _MARKER)
        try:
            with open(marker, "r", encoding="utf-8") as f:
                done = json.load(f)
            if done.get("stamp") == stamp:
                if done.get("v") != _VERSION and done.get("restored"):
                    # v1 rewrote the log but left manifest.idx pointing at old offsets.
                    with store.thread_lock(thread, base_dir=base_dir):
                        _drop_index(thread, path, base_dir)
                    done["v"] = _VERSION
                    with open(marker, "w", encoding="utf-8") as f:
                        json.dump(done, f)
                return 0
        except (OSError, ValueError, AttributeError):
            pass
        with store.thread_lock(thread, base_dir=base_dir):
            merged, restored = plan_merge(_read_lines(bak), _read_lines(path))
            if restored:
                when = time.strftime("%Y%m%d-%H%M%S")
                shutil.copy2(bak, f"{bak}.{when}.pre-recover")
                shutil.copy2(path, f"{path}.{when}.pre-recover")
                base = max([_seq(d) for d in merged] + [0])
                tmp = path + ".recover.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    for i, d in enumerate(merged, 1):
                        d = dict(d)
                        d["seq"] = base + i  # above every seq a client has seen
                        d["thread"] = thread
                        f.write(json.dumps(d, ensure_ascii=False) + "\n")
                os.replace(tmp, path)
                _drop_index(thread, path, base_dir)
                try:
                    from manifest.state import load_state, save_state
                    s = load_state(thread, base_dir=base_dir)
                    s["head_seq"] = base + len(merged)
                    s["updated"] = time.time()
                    save_state(thread, s, base_dir=base_dir)
                except Exception:
                    pass
            with open(marker, "w", encoding="utf-8") as f:
                json.dump({"stamp": stamp, "restored": restored, "at": time.time(), "v": _VERSION}, f)
        if restored:
            _LOG.warning("manifest recover: %s restored %d events from backup", thread, restored)
        return restored
    except Exception as e:  # never take the HUD down over a repair
        _LOG.warning("manifest recover failed for %s: %s", thread, e)
        return 0


def recover_all(base_dir: Optional[str] = None) -> Dict[str, int]:
    """Run recover_thread for every thread directory that has a backup."""
    out: Dict[str, int] = {}
    try:
        base = base_dir if base_dir is not None else os.environ.get("SUBWAY_DIR", os.path.expanduser("~/.subway"))
        root = os.path.join(base, "threads")
        if not os.path.isdir(root):
            return out
        for name in os.listdir(root):
            if os.path.exists(os.path.join(root, name, "manifest.jsonl.bak")):
                n = recover_thread(name, base_dir=base_dir)
                if n:
                    out[name] = n
    except Exception as e:
        _LOG.warning("manifest recover_all failed: %s", e)
    return out


def recover_all_background(base_dir: Optional[str] = None) -> None:
    threading.Thread(target=recover_all, kwargs={"base_dir": base_dir},
                     name="manifest-recover", daemon=True).start()
