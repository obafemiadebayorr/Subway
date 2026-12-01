"""Thread artifact extraction (media, files, links) for the HUD Media tab."""

from __future__ import annotations

import inspect
import json
import os
import re
import time
from typing import Any

MEDIA_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"})
MEDIA_VIDEO_EXTS = frozenset({".mp4", ".mov", ".webm"})
MEDIA_PDF_EXTS = frozenset({".pdf"})
MEDIA_EXTS = MEDIA_IMAGE_EXTS | MEDIA_VIDEO_EXTS | MEDIA_PDF_EXTS

MAX_ITEMS = 200

_URL_RE = re.compile(r"https?://[^\s<>\"'`]+")
_IMAGE_MARKER_RE = re.compile(r"\[Image:\s*source:\s*([^,\]]+?)(?:,|\])")
_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:])(/(?:[^\s<>\"'`),;:\]\[]+))")
_TRAILING_URL_PUNCT = ").,;:'\"`>]"


def _subway_dir() -> str:
    return os.environ.get("SUBWAY_DIR") or os.path.expanduser("~/.subway")


def _media_kind(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in MEDIA_IMAGE_EXTS:
        return "image"
    if ext in MEDIA_VIDEO_EXTS:
        return "video"
    if ext in MEDIA_PDF_EXTS:
        return "pdf"
    return "image"


def _strip_url(raw: str) -> str:
    return raw.rstrip(_TRAILING_URL_PUNCT)


def _strip_path(raw: str) -> str:
    return re.sub(r"^/{2,}", "/", raw.rstrip(").,;:'\"`>]"))  # file:///Users/... -> /Users/...


_WORKER_METAS_CACHE: dict[str, tuple[float, float, list[dict[str, Any]]]] = {}
_WORKER_METAS_TTL_S = 30.0


def _iter_worker_metas(workers_dir: str) -> list[dict[str, Any]]:
    if not os.path.isdir(workers_dir):
        return []
    try:
        dir_mtime = os.stat(workers_dir).st_mtime
    except OSError:
        return []
    now = time.monotonic()
    cached = _WORKER_METAS_CACHE.get(workers_dir)
    if cached is not None:
        cached_at, cached_mtime, cached_metas = cached
        if cached_mtime == dir_mtime and (now - cached_at) < _WORKER_METAS_TTL_S:
            return cached_metas

    metas: list[dict[str, Any]] = []
    try:
        entries = os.listdir(workers_dir)
    except OSError:
        return []
    for name in entries:
        p = os.path.join(workers_dir, name)
        if os.path.isdir(p):
            meta_path = os.path.join(p, "meta.json")
        elif name.endswith(".json"):
            meta_path = p
        else:
            continue
        if not os.path.isfile(meta_path):
            continue
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                if "id" not in data and os.path.isdir(p):
                    data["id"] = name
                metas.append(data)
        except Exception:
            continue
    _WORKER_METAS_CACHE[workers_dir] = (now, dir_mtime, metas)
    return metas


SCAN_VERSION = 3  # bump when extraction rules change so cached scans are redone
_NOISE_DIRS = {"node_modules", "site-packages", "__pycache__", "dist-packages"}
_NOISE_EXTS = {".log", ".jsonl", ".patch", ".pyc", ".lock", ".tmp"}


def _user_file(p: str) -> bool:
    """A file a person would want in a gallery: not app state (hidden dirs), logs, or tool installs."""
    parts = [x for x in re.split(r"[\\/]", p) if x]
    ext = os.path.splitext(p)[1].lower()
    return bool(ext) and ext not in _NOISE_EXTS and not any(x.startswith(".") or x in _NOISE_DIRS for x in parts[:-1])


def _cache_dir() -> str:
    return os.path.join(_subway_dir(), "artifacts_cache")


def _safe_cache_name(cid: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", cid)


def _load_disk_cache(cid: str, mtime: Any, size: Any) -> dict[str, Any] | None:
    if mtime is None or size is None:
        return None
    cfile = os.path.join(_cache_dir(), f"{_safe_cache_name(cid)}.json")
    if not os.path.isfile(cfile):
        return None
    try:
        with open(cfile, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if (
            isinstance(payload, dict)
            and payload.get("mtime") == mtime
            and payload.get("size") == size
            and payload.get("v") == SCAN_VERSION
            and isinstance(payload.get("data"), dict)
        ):
            return payload["data"]
    except Exception:
        return None
    return None


def _save_disk_cache(cid: str, mtime: Any, size: Any, data: dict[str, Any]) -> None:
    if mtime is None or size is None:
        return
    cdir = _cache_dir()
    try:
        os.makedirs(cdir, exist_ok=True)
        cfile = os.path.join(cdir, f"{_safe_cache_name(cid)}.json")
        tmp = f"{cfile}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"mtime": mtime, "size": size, "v": SCAN_VERSION, "data": data}, f)
        os.replace(tmp, cfile)
    except Exception:
        pass


def _extract_text_artifacts(
    text: str,
    ts: Any,
    tid: Any,
    role: Any,
    media: list[dict[str, Any]],
    files: list[dict[str, Any]],
    links: list[dict[str, Any]],
    seen_media: set[str],
    seen_files: set[str],
    seen_links: set[str],
) -> None:
    if not text:
        return
    if len(links) < MAX_ITEMS:
        for m in _URL_RE.finditer(text):
            url = _strip_url(m.group(0))
            if not url or url in seen_links:
                continue
            seen_links.add(url)
            links.append({"url": url, "ts": ts, "tid": tid, "role": role})
            if len(links) >= MAX_ITEMS:
                break

    for m in _IMAGE_MARKER_RE.finditer(text):
        if len(media) >= MAX_ITEMS:
            break
        p = m.group(1).strip()
        if not p or p in seen_media:
            continue
        seen_media.add(p)
        media.append(
            {
                "path": p,
                "name": os.path.basename(p) or p,
                "ts": ts,
                "tid": tid,
                "kind": _media_kind(p),
                "exists": os.path.isfile(p),
            }
        )

    for m in _ABS_PATH_RE.finditer(text):
        p = _strip_path(m.group(1))
        if not p or p == "/":
            continue
        ext = os.path.splitext(p)[1].lower()
        if ext in MEDIA_EXTS:
            if len(media) < MAX_ITEMS and p not in seen_media:
                seen_media.add(p)
                media.append(
                    {
                        "path": p,
                        "name": os.path.basename(p) or p,
                        "ts": ts,
                        "tid": tid,
                        "kind": _media_kind(p),
                        "exists": os.path.isfile(p),
                    }
                )
        else:
            if len(files) < MAX_ITEMS and p not in seen_files:
                if _user_file(p) and os.path.isfile(p):
                    seen_files.add(p)
                    files.append(
                        {
                            "path": p,
                            "name": os.path.basename(p) or p,
                            "ts": ts,
                            "tid": tid,
                        }
                    )


def _scan_claude_jsonl(
    cpath: str,
    media: list[dict[str, Any]],
    files: list[dict[str, Any]],
    links: list[dict[str, Any]],
    seen_media: set[str],
    seen_files: set[str],
    seen_links: set[str],
) -> None:
    tool_names: dict[str, str] = {}
    with open(cpath, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if (
                "http" not in line
                and "[Image: source" not in line
                and '"type":"image"' not in line
                and '"type": "image"' not in line
                and "/" not in line
                and '"tool_use"' not in line
            ):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue

            line_uuid = obj.get("uuid") or obj.get("id") or ""
            ts = obj.get("timestamp") or obj.get("ts")
            msg = obj.get("message")
            role = msg.get("role") if isinstance(msg, dict) else obj.get("type")
            content = msg.get("content") if isinstance(msg, dict) else obj.get("content")

            if isinstance(content, str):
                _extract_text_artifacts(
                    content, ts, line_uuid, role, media, files, links, seen_media, seen_files, seen_links
                )
            elif isinstance(content, list):
                img_idx = 0
                text_parts: list[str] = []
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "tool_use":
                        tid_u = blk.get("id")
                        tname = blk.get("name")
                        if isinstance(tid_u, str) and isinstance(tname, str):
                            tool_names[tid_u] = tname
                    elif btype == "text":
                        t = blk.get("text")
                        if isinstance(t, str):
                            text_parts.append(t)
                    elif btype == "image":
                        src = blk.get("source")
                        if isinstance(src, dict) and src.get("data") and line_uuid:
                            ref = f"{line_uuid}:{img_idx}"
                            if len(media) < MAX_ITEMS and ref not in seen_media:
                                seen_media.add(ref)
                                media.append(
                                    {
                                        "ref": ref,
                                        "name": f"pasted-{img_idx}.png",
                                        "kind": "image",
                                        "ts": ts,
                                        "tid": line_uuid,
                                        "embedded": True,
                                    }
                                )
                            img_idx += 1
                    elif btype == "tool_result":
                        tname = tool_names.get(blk.get("tool_use_id") or "", "") or "tool"
                        sub_content = blk.get("content")
                        if isinstance(sub_content, str):
                            text_parts.append(sub_content)
                        elif isinstance(sub_content, list):
                            for sub in sub_content:
                                if not isinstance(sub, dict):
                                    continue
                                stype = sub.get("type")
                                if stype == "text":
                                    st = sub.get("text")
                                    if isinstance(st, str):
                                        text_parts.append(st)
                                elif stype == "image":
                                    src = sub.get("source")
                                    if isinstance(src, dict) and src.get("data") and line_uuid:
                                        ref = f"{line_uuid}:{img_idx}"
                                        if len(media) < MAX_ITEMS and ref not in seen_media:
                                            seen_media.add(ref)
                                            media.append(
                                                {
                                                    "ref": ref,
                                                    "name": f"{tname}-{img_idx}.png",
                                                    "kind": "image",
                                                    "ts": ts,
                                                    "tid": line_uuid,
                                                    "embedded": True,
                                                }
                                            )
                                        img_idx += 1
                if text_parts:
                    _extract_text_artifacts(
                        "\n".join(text_parts),
                        ts,
                        line_uuid,
                        role,
                        media,
                        files,
                        links,
                        seen_media,
                        seen_files,
                        seen_links,
                    )

    media.reverse()
    files.reverse()
    links.reverse()


def thread_artifacts(
    cid: str,
    chat: dict[str, Any] | None = None,
    worker_metas: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return {"media": [...], "files": [...], "links": [...]} for thread cid, newest first."""
    media: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []

    seen_media: set[str] = set()
    seen_files: set[str] = set()
    seen_links: set[str] = set()

    if not cid or not isinstance(cid, str):
        return {"media": media, "files": files, "links": links}

    error_msg: str | None = None

    def _add_media(raw_p: str, ts: Any, tid: Any) -> None:
        if len(media) >= MAX_ITEMS:
            return
        p = raw_p.strip()
        if not p or p in seen_media:
            return
        seen_media.add(p)
        media.append(
            {
                "path": p,
                "name": os.path.basename(p) or p,
                "ts": ts,
                "tid": tid,
                "kind": _media_kind(p),
                "exists": os.path.isfile(p),
            }
        )

    # Source A: raw scanner per provider (with memory + disk cache)
    # Check cache using (path, mtime, size) from chat dict / os.stat BEFORE resolving or reading transcript.
    cpath: str | None = None
    mtime: Any = None
    size: Any = None
    if isinstance(chat, dict):
        cp = chat.get("path")
        if isinstance(cp, str) and cp:
            try:
                st = os.stat(cp)
                if os.path.isfile(cp):
                    cpath = cp
                    mtime = st.st_mtime
                    size = st.st_size
            except OSError:
                mtime = None
                size = None
    else:
        try:
            import server as _s

            chat = _s.resolve(cid)
            if isinstance(chat, dict):
                cp = chat.get("path")
                if isinstance(cp, str) and cp:
                    try:
                        st = os.stat(cp)
                        if os.path.isfile(cp):
                            cpath = cp
                            mtime = st.st_mtime
                            size = st.st_size
                    except OSError:
                        mtime = None
                        size = None
        except Exception:
            chat = None

    cache_key = (cpath or cid, mtime, size)
    if mtime is not None and size is not None:
        cached = _CHAT_CACHE.get(cache_key)
        if cached is not None:
            return cached
        disk_cached = _load_disk_cache(cid, mtime, size)
        if disk_cached is not None:
            _CHAT_CACHE[cache_key] = disk_cached
            return disk_cached

    try:
        source = str((chat or {}).get("source") or (chat or {}).get("provider") or "").lower()
        if source == "claude" and cpath:
            _scan_claude_jsonl(cpath, media, files, links, seen_media, seen_files, seen_links)
        elif isinstance(chat, dict):
            # Other providers (antigravity, opencode, pi, copilot): segment readers
            # do not expose raw base64 image blocks in chat_segments_info (no embedded image data).
            import server as _s

            turns, _, _ = _s.chat_segments_info(chat, segment="all")
            if isinstance(turns, list):
                for turn in reversed(turns):
                    if not isinstance(turn, dict):
                        continue
                    text = turn.get("text")
                    if not isinstance(text, str):
                        text = ""
                    row_images = turn.get("images")
                    if not isinstance(row_images, list):
                        row_images = []
                    if not text and not row_images:
                        continue
                    ts = turn.get("ts")
                    tid = turn.get("tid")
                    role = turn.get("role")
                    for raw_p in row_images:
                        if len(media) >= MAX_ITEMS:
                            break
                        if isinstance(raw_p, str):
                            _add_media(raw_p, ts, tid)
                    _extract_text_artifacts(
                        text, ts, tid, role, media, files, links, seen_media, seen_files, seen_links
                    )
        else:
            from cli_tools import chats

            res = chats.chat_turns(cid, turns=300, apply_cut=False)
            turns = res.get("turns") if isinstance(res, dict) else []
            if not isinstance(turns, list):
                turns = []
            for turn in reversed(turns):
                if not isinstance(turn, dict):
                    continue
                text = turn.get("text")
                if not isinstance(text, str):
                    text = ""
                row_images = turn.get("images")
                if not isinstance(row_images, list):
                    row_images = []
                if not text and not row_images:
                    continue
                ts = turn.get("ts")
                tid = turn.get("tid")
                role = turn.get("role")
                for raw_p in row_images:
                    if len(media) >= MAX_ITEMS:
                        break
                    if isinstance(raw_p, str):
                        _add_media(raw_p, ts, tid)
                _extract_text_artifacts(
                    text, ts, tid, role, media, files, links, seen_media, seen_files, seen_links
                )
    except Exception as e:
        error_msg = str(e)

    # Source B: composer uploads
    # hud_server/attachments.py save_upload() stores files under attachments_dir()/YYYYMMDD/<hex>-<name>
    # and does not record a thread or chat ID, so no uploads can be linked to cid.

    # Source C: worker media
    try:
        sdir = _subway_dir()
        workers_dir = os.path.join(sdir, "workers")
        hub_media_root = os.path.join(sdir, "hub_media")
        metas = worker_metas if worker_metas is not None else _iter_worker_metas(workers_dir)
        for meta in metas:
            if (
                meta.get("thread") != cid
                and meta.get("chat") != cid
                and meta.get("parent") != cid
            ):
                continue
            wid = meta.get("id") or meta.get("worker_id")
            if not wid or not isinstance(wid, str):
                continue
            wdir = os.path.join(hub_media_root, wid)
            if not os.path.isdir(wdir):
                continue
            try:
                fnames = sorted(os.listdir(wdir))
            except OSError:
                continue
            for fname in fnames:
                if len(media) >= MAX_ITEMS:
                    break
                fpath = os.path.join(wdir, fname)
                if not os.path.isfile(fpath):
                    continue
                if fpath in seen_media:
                    continue
                seen_media.add(fpath)
                try:
                    mtime = os.path.getmtime(fpath)
                except OSError:
                    mtime = None
                media.append(
                    {
                        "path": fpath,
                        "name": fname,
                        "ts": mtime,
                        "tid": None,
                        "kind": _media_kind(fpath),
                        "exists": True,
                        "worker_id": wid,
                    }
                )
    except Exception as e:
        if error_msg is None:
            error_msg = str(e)

    out: dict[str, Any] = {"media": media, "files": files, "links": links}
    if error_msg is not None:
        out["error"] = error_msg
    elif mtime is not None and size is not None:
        _CHAT_CACHE[cache_key] = out
        _save_disk_cache(cid, mtime, size, out)
    return out


ALL_MAX_ITEMS = 500
_CHAT_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


def _sort_ts(ts: Any) -> float:
    if isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, str) and ts.strip():
        s = ts.strip()
        try:
            return float(s)
        except ValueError:
            pass
        try:
            from datetime import datetime

            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            return datetime.fromisoformat(s).timestamp()
        except Exception:
            return 0.0
    return 0.0


def all_artifacts(limit_chats: int = 30, offset: int = 0) -> dict[str, Any]:
    """Merge artifacts across recent chats and unattached hub_media, newest first."""
    media: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []

    try:
        try:
            limit = max(1, int(limit_chats))
        except (TypeError, ValueError):
            limit = 30
        try:
            off = max(0, int(offset))
        except (TypeError, ValueError):
            off = 0

        import server as _s

        chats_list = _s.all_chats("all", include_subagents=False)
        if not isinstance(chats_list, list):
            chats_list = []

        filtered = [
            c
            for c in chats_list
            if isinstance(c, dict)
            and c.get("id")
            and not c.get("is_worker")
            and c.get("kind") != "worker"
            and c.get("role") != "worker"
        ]
        filtered.sort(key=lambda c: _s.sort_key_ts(c.get("updated")), reverse=True)
        capped = filtered[:limit]
        batch_limit = min(10, max(0, len(capped) - off))
        recent = capped[off : off + batch_limit]
        has_more = (off + len(recent)) < len(capped)

        listed_cids: set[str] = set()
        seen_worker_ids: set[str] = set()

        sdir = _subway_dir()
        workers_dir = os.path.join(sdir, "workers")
        hub_media_root = os.path.join(sdir, "hub_media")
        worker_metas = _iter_worker_metas(workers_dir)

        ta_fn = thread_artifacts
        try:
            ta_params = inspect.signature(ta_fn).parameters
            ta_accepts_chat = "chat" in ta_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in ta_params.values()
            )
            ta_accepts_metas = "worker_metas" in ta_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in ta_params.values()
            )
        except (TypeError, ValueError):
            ta_accepts_chat = False
            ta_accepts_metas = False

        for c in recent:
            cid = str(c.get("id") or "")
            if not cid:
                continue
            listed_cids.add(cid)
            title = str(c.get("title") or c.get("name") or cid)
            source = str(c.get("source") or c.get("provider") or "")

            cpath = c.get("path")
            mtime: Any = None
            size: Any = None
            if isinstance(cpath, str) and cpath:
                try:
                    st = os.stat(cpath)
                    if os.path.isfile(cpath):
                        mtime = st.st_mtime
                        size = st.st_size
                except OSError:
                    mtime = None
                    size = None
            if mtime is not None and size is not None:
                cache_key: tuple[Any, ...] = (cpath, mtime, size)
            else:
                cache_key = (cid, c.get("updated"))

            art = _CHAT_CACHE.get(cache_key)
            if art is None:
                kwargs: dict[str, Any] = {}
                if ta_accepts_chat:
                    kwargs["chat"] = c
                if ta_accepts_metas:
                    kwargs["worker_metas"] = worker_metas
                art = ta_fn(cid, **kwargs)
                _CHAT_CACHE[cache_key] = art

            for item in art.get("media", []):
                if isinstance(item, dict):
                    wid = item.get("worker_id")
                    if isinstance(wid, str) and wid:
                        seen_worker_ids.add(wid)
                    media.append({**item, "chat_id": cid, "chat_title": title, "source": source})
            for item in art.get("files", []):
                if isinstance(item, dict):
                    files.append({**item, "chat_id": cid, "chat_title": title, "source": source})
            for item in art.get("links", []):
                if isinstance(item, dict):
                    links.append({**item, "chat_id": cid, "chat_title": title, "source": source})

        # Add hub_media items for workers not tied to any listed chat
        worker_meta_map: dict[str, dict[str, Any]] = {}
        for meta in worker_metas:
            wid = meta.get("id") or meta.get("worker_id")
            if isinstance(wid, str) and wid:
                worker_meta_map[wid] = meta

        if os.path.isdir(hub_media_root):
            try:
                wids = sorted(os.listdir(hub_media_root))
            except OSError:
                wids = []
            for wid in wids:
                if wid in seen_worker_ids:
                    continue
                meta = worker_meta_map.get(wid, {})
                if (
                    meta.get("thread") in listed_cids
                    or meta.get("chat") in listed_cids
                    or meta.get("parent") in listed_cids
                ):
                    continue
                wdir = os.path.join(hub_media_root, wid)
                if not os.path.isdir(wdir):
                    continue
                wsource = str(meta.get("provider") or meta.get("source") or "worker")
                try:
                    fnames = sorted(os.listdir(wdir))
                except OSError:
                    continue
                for fname in fnames:
                    fpath = os.path.join(wdir, fname)
                    if not os.path.isfile(fpath):
                        continue
                    try:
                        fmtime = os.path.getmtime(fpath)
                    except OSError:
                        fmtime = None
                    media.append(
                        {
                            "path": fpath,
                            "name": fname,
                            "ts": fmtime,
                            "tid": None,
                            "kind": _media_kind(fpath),
                            "exists": True,
                            "worker_id": wid,
                            "chat_id": "",
                            "chat_title": "",
                            "source": wsource,
                        }
                    )

        media.sort(key=lambda x: _sort_ts(x.get("ts")), reverse=True)
        files.sort(key=lambda x: _sort_ts(x.get("ts")), reverse=True)
        links.sort(key=lambda x: _sort_ts(x.get("ts")), reverse=True)

        out_all: dict[str, Any] = {
            "media": media[:ALL_MAX_ITEMS],
            "files": files[:ALL_MAX_ITEMS],
            "links": links[:ALL_MAX_ITEMS],
        }
        if has_more:
            out_all["more"] = True
            out_all["next_offset"] = off + len(recent)
        return out_all
    except Exception:
        return {"media": [], "files": [], "links": []}
