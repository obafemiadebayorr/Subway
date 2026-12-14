from __future__ import annotations

import bisect
import json
import os
import re
import threading
from typing import Any

from manifest.envelope import ManifestEvent, from_json
from manifest.store import get_thread_dir

MAX_PAGE_LIMIT = 200


def _index_path(thread: str, base_dir: str | None = None) -> str:
    tdir = get_thread_dir(thread, base_dir=base_dir)
    return os.path.join(tdir, "manifest.idx")


_IDX_CACHE: dict[str, dict[str, Any]] = {}
_IDX_LOCK = threading.RLock()
_IDX_RE = re.compile(rb'"seq":(-?\d+),"offset":(\d+)')
_SEQ_RE = re.compile(rb'"seq":(-?\d+),"offset"')
_OFF_RE = re.compile(rb'"offset":(\d+)')


def clear_index_cache() -> None:
    with _IDX_LOCK:
        _IDX_CACHE.clear()


def _parse_arrays(data: bytes) -> tuple[list[int], list[int]]:
    """Fast path: two flat regex passes, no per-record tuples."""
    seqs = list(map(int, _SEQ_RE.findall(data)))
    if len(seqs) == data.count(b"\n"):
        offs = list(map(int, _OFF_RE.findall(data)))
        if len(offs) == len(seqs):
            return seqs, offs
    pairs = _parse_idx_bytes(data)
    return [p[0] for p in pairs], [p[1] for p in pairs]


def _parse_idx_bytes(data: bytes) -> list[tuple[int, int]]:
    out = [(int(a), int(b)) for a, b in _IDX_RE.findall(data)]
    if len(out) == data.count(b"\n"):
        return out
    out = []  # slow path: tolerate odd formatting / malformed lines
    for line in data.split(b"\n"):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
            s_, o_ = d.get("seq"), d.get("offset")
        except Exception:
            continue
        if (isinstance(s_, int) and not isinstance(s_, bool)
                and isinstance(o_, int) and not isinstance(o_, bool)):
            out.append((s_, o_))
    return out


def _fix_order(c: dict[str, Any]) -> None:
    seqs = c["seqs"]
    if all(seqs[i] < seqs[i + 1] for i in range(len(seqs) - 1)):
        return
    d = dict(zip(seqs, c["offs"]))
    ks = sorted(d)
    c["seqs"], c["offs"] = ks, [d[k] for k in ks]


def _rebuild_index(thread: str, base_dir: str | None) -> None:
    """Rebuild manifest.idx once from manifest.jsonl (binary line scan)."""
    mpath = os.path.join(get_thread_dir(thread, base_dir=base_dir), "manifest.jsonl")
    if not os.path.exists(mpath):
        return
    recs: list[str] = []
    pos = 0
    seq_re = re.compile(rb'"seq"\s*:\s*(\d+)')
    with open(mpath, "rb") as f:
        for line in f:
            n = len(line)
            raw = line.strip()
            if raw:
                seq = None
                m = seq_re.search(raw)
                if m:
                    seq = int(m.group(1))
                if seq is not None:
                    recs.append('{"seq":%d,"offset":%d}\n' % (seq, pos))
            pos += n
    path = _index_path(thread, base_dir=base_dir)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("".join(recs))
    os.replace(tmp, path)


def _get_arrays(thread: str, base_dir: str | None = None) -> tuple[list[int], list[int]]:
    """Return cached sorted (seqs, offsets); reload/extend on file change."""
    path = os.path.abspath(_index_path(thread, base_dir=base_dir))
    with _IDX_LOCK:
        try:
            st = os.stat(path)
        except OSError:
            st = None
        if st is None or st.st_size == 0:
            _IDX_CACHE.pop(path, None)
            mp = os.path.join(get_thread_dir(thread, base_dir=base_dir), "manifest.jsonl")
            if not (os.path.exists(mp) and os.path.getsize(mp) > 0):
                return [], []
            _rebuild_index(thread, base_dir)
            try:
                st = os.stat(path)
            except OSError:
                return [], []
        c = _IDX_CACHE.get(path)
        if c is not None and c["ino"] == st.st_ino and c["size"] == st.st_size and c["mtime"] == st.st_mtime_ns:
            return c["seqs"], c["offs"]
        if c is not None and c["ino"] == st.st_ino and st.st_size > c["size"]:
            with open(path, "rb") as f:
                f.seek(c["size"])
                tail = f.read()
            nl = tail.rfind(b"\n")
            if nl >= 0:
                for s_, o_ in _parse_idx_bytes(tail[: nl + 1]):
                    c["seqs"].append(s_)
                    c["offs"].append(o_)
                c["size"] += nl + 1
                _fix_order(c)
            c["mtime"] = st.st_mtime_ns
            return c["seqs"], c["offs"]
        with open(path, "rb") as f:
            data = f.read()
        nl = data.rfind(b"\n")
        data = data[: nl + 1] if nl >= 0 else b""
        sq, of = _parse_arrays(data)
        c = {"ino": st.st_ino, "size": len(data), "mtime": st.st_mtime_ns,
             "seqs": sq, "offs": of}
        _fix_order(c)
        _IDX_CACHE[path] = c
        return c["seqs"], c["offs"]


def record_offset(
    thread: str,
    seq: int,
    offset: int,
    base_dir: str | None = None,
) -> None:
    """Append one seq -> offset record to the per-thread index file."""
    path = _index_path(thread, base_dir=base_dir)
    rec = '{"seq":%d,"offset":%d}\n' % (int(seq), int(offset))
    with _IDX_LOCK:
        apath = os.path.abspath(path)
        c = _IDX_CACHE.get(apath)
        try:
            pre = os.stat(path)
        except OSError:
            pre = None
        with open(path, "a", encoding="utf-8") as f:
            f.write(rec)
        if c is None or pre is None:
            return
        try:
            post = os.stat(path)
        except OSError:
            _IDX_CACHE.pop(apath, None)
            return
        if c["ino"] == pre.st_ino and c["size"] == pre.st_size and (not c["seqs"] or int(seq) > c["seqs"][-1]):
            c["seqs"].append(int(seq))
            c["offs"].append(int(offset))
            c["size"] = post.st_size
            c["mtime"] = post.st_mtime_ns


def lookup_offset(
    thread: str,
    seq: int,
    base_dir: str | None = None,
) -> int | None:
    """Return the byte offset for *seq* in the thread manifest, or None."""
    seqs, offs = _get_arrays(thread, base_dir=base_dir)
    i = bisect.bisect_left(seqs, seq)
    if i < len(seqs) and seqs[i] == seq:
        return offs[i]
    return None


def _read_range(thread: str, offs: list[int], lo: int, hi: int, base_dir: str | None) -> list[ManifestEvent]:
    """Read indexed lines lo..hi (positions) via seek + readline."""
    if lo >= hi:
        return []
    mpath = os.path.join(get_thread_dir(thread, base_dir=base_dir), "manifest.jsonl")
    out: list[ManifestEvent] = []
    try:
        f = open(mpath, "rb")
    except OSError:
        return out
    with f:
        for i in range(lo, hi):
            f.seek(offs[i])
            raw = f.readline().strip()
            if not raw:
                continue
            try:
                out.append(from_json(raw.decode("utf-8"), validate=False))
            except Exception:
                continue
    return out


def _is_hidden_meta(ev: ManifestEvent) -> bool:
    block = ev.block
    return (
        isinstance(block, dict)
        and block.get("type") == "meta"
        and block.get("visibility") == "hidden"
    )


def _page_before_skip_meta(
    thread: str,
    seqs: list[int],
    offs: list[int],
    hi: int,
    lim: int,
    base_dir: str | None,
) -> tuple[list[ManifestEvent], int | None]:
    """Walk older events from position *hi* down, dropping hidden meta.

    Returns (kept events ascending, lowest scanned seq) where the lowest
    scanned seq is the seq of the last event examined, so a caller can
    continue paging below events that were skipped.
    """
    start = max(0, hi - 20 * lim)
    window = _read_range(thread, offs, start, hi, base_dir)
    kept: list[ManifestEvent] = []
    lowest_scanned: int | None = None
    for ev in reversed(window):
        if isinstance(ev.seq, int):
            lowest_scanned = ev.seq
        if _is_hidden_meta(ev):
            continue
        kept.append(ev)
        if len(kept) >= lim:
            break
    kept.reverse()
    return kept, lowest_scanned


def page_events_scanned(
    thread: str,
    *,
    before: int | None = None,
    after: int | None = None,
    around: int | None = None,
    limit: int = 50,
    base_dir: str | None = None,
    skip_meta: bool = False,
) -> tuple[list[ManifestEvent], int | None]:
    """Like page_events, plus the lowest seq actually scanned.

    The second value is only populated for ``before`` pages; it lets the
    caller continue below hidden meta events when ``skip_meta`` is set.
    """
    if sum([before is not None, after is not None, around is not None]) > 1:
        raise ValueError("exactly one of before, after, around may be set")
    lim = _clamp_limit(limit)
    seqs, offs = _get_arrays(thread, base_dir=base_dir)
    n = len(seqs)
    if n == 0:
        return [], None
    lowest_scanned: int | None = None
    if after is not None:
        lo = bisect.bisect_right(seqs, after)
        hi = min(n, lo + lim)
    elif before is not None:
        hi = bisect.bisect_left(seqs, before)
        if skip_meta:
            return _page_before_skip_meta(thread, seqs, offs, hi, lim, base_dir)
        lo = max(0, hi - lim)
        if lo < hi:
            lowest_scanned = seqs[lo]
    elif around is not None:
        i = bisect.bisect_left(seqs, around)
        if i < n and seqs[i] == around:
            pos = i
        elif i == 0:
            pos = 0
        elif i == n:
            pos = n - 1
        else:  # nearest, ties go to the lower seq
            pos = i - 1 if around - seqs[i - 1] <= seqs[i] - around else i
        lo = max(0, pos - lim // 2)
        hi = min(n, lo + lim)
        lo = max(0, hi - lim)
    else:
        hi = n
        lo = max(0, n - lim)
    return _read_range(thread, offs, lo, hi, base_dir), lowest_scanned


def page_events(
    thread: str,
    *,
    before: int | None = None,
    after: int | None = None,
    around: int | None = None,
    limit: int = 50,
    base_dir: str | None = None,
    skip_meta: bool = False,
) -> list[ManifestEvent]:
    """Page manifest events by seq (bisect over cached index + seek reads).

    Exactly one of before/after/around may be set. If none are set, returns
    the latest *limit* events. Results are in ascending seq order. With
    ``skip_meta`` and ``before``, hidden meta events are skipped and paging
    continues below them via :func:`page_events_scanned`.
    """
    events, _ = page_events_scanned(
        thread,
        before=before,
        after=after,
        around=around,
        limit=limit,
        base_dir=base_dir,
        skip_meta=skip_meta,
    )
    return events


def _load_index(thread: str, base_dir: str | None = None) -> list[tuple[int, int]]:
    """Load index entries as sorted (seq, offset) list. Skips malformed lines."""
    path = _index_path(thread, base_dir=base_dir)
    if not os.path.exists(path):
        return []
    entries: list[tuple[int, int]] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                data: dict[str, Any] = json.loads(line)
            except Exception:
                continue
            s = data.get("seq")
            off = data.get("offset")
            if (
                isinstance(s, int)
                and not isinstance(s, bool)
                and isinstance(off, int)
                and not isinstance(off, bool)
            ):
                entries.append((s, off))
    entries.sort(key=lambda x: x[0])
    return entries


def _scan_manifest(thread: str, base_dir: str | None = None) -> list[ManifestEvent]:
    """Full scan of manifest.jsonl, skipping malformed lines. Fallback path."""
    tdir = get_thread_dir(thread, base_dir=base_dir)
    manifest_path = os.path.join(tdir, "manifest.jsonl")
    if not os.path.exists(manifest_path):
        return []
    events: list[ManifestEvent] = []
    with open(manifest_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = from_json(line, validate=False)
            except Exception:
                continue
            events.append(ev)
    return events


def _read_events_from_offset(
    thread: str, start_offset: int, base_dir: str | None = None
) -> list[ManifestEvent]:
    """Read manifest events starting at byte offset, skipping malformed lines."""
    tdir = get_thread_dir(thread, base_dir=base_dir)
    manifest_path = os.path.join(tdir, "manifest.jsonl")
    if not os.path.exists(manifest_path):
        return []
    events: list[ManifestEvent] = []
    with open(manifest_path, "r", encoding="utf-8") as f:
        f.seek(start_offset)
        for line in f:
            raw = line.strip()
            if not raw:
                continue
            try:
                ev = from_json(raw, validate=False)
            except Exception:
                continue
            events.append(ev)
    return events


def _clamp_limit(limit: int) -> int:
    try:
        lim = int(limit)
    except Exception:
        lim = 50
    if lim < 1:
        lim = 1
    if lim > MAX_PAGE_LIMIT:
        lim = MAX_PAGE_LIMIT
    return lim


def _center_window(events: list[ManifestEvent], around: int, limit: int) -> list[ManifestEvent]:
    """Return limit events centered on around seq, ascending."""
    seqs = [e.seq for e in events if isinstance(e.seq, int)]
    if around not in seqs:
        # nearest
        if not seqs:
            return []
        around = min(seqs, key=lambda s: (abs(s - around), s))
    idx_pos = seqs.index(around)
    half = limit // 2
    start_i = max(0, idx_pos - half)
    end_i = start_i + limit
    if end_i > len(events):
        end_i = len(events)
        start_i = max(0, end_i - limit)
    return events[start_i:end_i]


def _select_page(
    events: list[ManifestEvent],
    *,
    before: int | None,
    after: int | None,
    around: int | None,
    limit: int,
) -> list[ManifestEvent]:
    """Select page from a full event list (fallback/scan path)."""
    events = [e for e in events if isinstance(e.seq, int)]
    events.sort(key=lambda e: e.seq if e.seq is not None else 0)
    if after is not None:
        filtered = [e for e in events if e.seq is not None and e.seq > after]
        return filtered[:limit]
    if before is not None:
        filtered = [e for e in events if e.seq is not None and e.seq < before]
        if len(filtered) > limit:
            filtered = filtered[-limit:]
        return filtered
    if around is not None:
        if not events:
            return []
        seqs = [e.seq for e in events if e.seq is not None]
        if around in seqs:
            target = around
        else:
            target = min(seqs, key=lambda s: (abs(s - around), s))
        return _center_window(events, target, limit)
    # latest
    if len(events) > limit:
        return events[-limit:]
    return events
