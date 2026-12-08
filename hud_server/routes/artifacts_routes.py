"""GET /api/artifact_file route handler (extracted from hud_server.handlers).

Also hosts anchored artifact comments (claude.ai artifact-comments style, W12):

  GET    /api/artifacts/comments?thread=<id>&artifact=<key> -> {ok, comments}
  POST   /api/artifacts/comments  {thread, artifact, quote, line_start, line_end, body, author}
  POST   /api/artifacts/comments/resolve {thread, id, resolved}
  DELETE /api/artifacts/comments?thread=<id>&id=<cid>

Comments persist per thread in <SUBWAY_DIR>/artifact_comments/<safe_thread_id>.json
(atomic temp-file + os.replace writes, guarded by a reentrant lock).
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import tempfile
import threading
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import server as _s


def handle_get_artifact_file(self, query: Dict[str, List[str]]) -> None:
    if not self._gate(api=True):
        return
    import mimetypes
    import tempfile
    import artifacts as _artifacts
    from hud_server import attachments as _attachments

    cid = query.get("id", [""])[0]
    req_ref = query.get("ref", [""])[0]
    req_path = query.get("path", [""])[0]
    if not cid or (not req_path and not req_ref):
        self.send_error(404)
        return

    if req_ref:
        import base64

        if ":" not in req_ref:
            self.send_error(404)
            return
        msg_id, idx_str = req_ref.rsplit(":", 1)
        try:
            img_idx = int(idx_str)
        except ValueError:
            self.send_error(404)
            return
        if not msg_id or img_idx < 0:
            self.send_error(404)
            return

        chat = _s.resolve(cid)
        cpath = chat.get("path") if isinstance(chat, dict) else None
        if not isinstance(cpath, str) or not cpath or not os.path.isfile(cpath):
            self.send_error(404)
            return

        found_src = None
        try:
            with open(cpath, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if msg_id not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if (obj.get("uuid") or obj.get("id")) != msg_id:
                        continue
                    msg = obj.get("message")
                    content = msg.get("content") if isinstance(msg, dict) else obj.get("content")
                    if not isinstance(content, list):
                        break
                    cur = 0
                    for blk in content:
                        if not isinstance(blk, dict):
                            continue
                        btype = blk.get("type")
                        if btype == "image":
                            src = blk.get("source")
                            if isinstance(src, dict) and src.get("data"):
                                if cur == img_idx:
                                    found_src = src
                                    break
                                cur += 1
                        elif btype == "tool_result":
                            sub_c = blk.get("content")
                            if isinstance(sub_c, list):
                                for sub in sub_c:
                                    if isinstance(sub, dict) and sub.get("type") == "image":
                                        src = sub.get("source")
                                        if isinstance(src, dict) and src.get("data"):
                                            if cur == img_idx:
                                                found_src = src
                                                break
                                            cur += 1
                            if found_src is not None:
                                break
                    break
        except OSError:
            self.send_error(404)
            return

        if not isinstance(found_src, dict):
            self.send_error(404)
            return
        mtype = str(found_src.get("media_type") or "")
        if not mtype.startswith("image/"):
            self.send_error(404)
            return
        raw_b64 = found_src.get("data")
        if not isinstance(raw_b64, str) or not raw_b64:
            self.send_error(404)
            return
        try:
            data = base64.b64decode(raw_b64, validate=True)
        except Exception:
            self.send_error(404)
            return
        if len(data) > 20 * 1024 * 1024:
            self.send_error(404)
            return

        self.send_response(200)
        self.send_header("Content-Type", mtype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=86400")
        self.end_headers()
        self.wfile.write(data)
        return

    is_worker = cid.startswith("worker:")
    wid = ""
    if is_worker:
        wid = cid[len("worker:"):]
        if not wid or "/" in wid or "\\" in wid or ".." in wid:
            self.send_error(404)
            return
    else:
        art = _artifacts.thread_artifacts(cid)
        media_paths = {m.get("path") for m in art.get("media", []) if isinstance(m, dict)}
        if req_path not in media_paths:
            self.send_error(404)
            return

    ext = os.path.splitext(req_path)[1].lower()
    if ext not in _artifacts.MEDIA_EXTS:
        self.send_error(404)
        return

    real_p = os.path.realpath(req_path)
    if not os.path.isfile(real_p):
        self.send_error(404)
        return

    try:
        if os.path.getsize(real_p) > 20 * 1024 * 1024:
            self.send_error(404)
            return
    except OSError:
        self.send_error(404)
        return

    sdir = os.environ.get("SUBWAY_DIR") or os.path.expanduser("~/.subway")
    if is_worker:
        allowed_roots = [
            os.path.realpath(os.path.join(sdir, "hub_media", wid)),
        ]
    else:
        allowed_roots = [
            os.path.realpath(os.path.join(sdir, "hub_media")),
            os.path.realpath(_attachments.attachments_dir()),
            os.path.realpath(tempfile.gettempdir()),
            os.path.realpath("/private/tmp"),
        ]
        try:
            from cli_tools import chats as _chats
            meta = _chats.chat_turns(cid, turns=1, apply_cut=False)
            proj = meta.get("project") if isinstance(meta, dict) else None
            if proj and isinstance(proj, str):
                allowed_roots.append(os.path.realpath(proj))
        except Exception:
            pass

    def _under_root(p: str, root: str) -> bool:
        try:
            return os.path.commonpath([p, root]) == root
        except ValueError:
            return False

    if not any(_under_root(real_p, r) for r in allowed_roots):
        self.send_error(404)
        return

    ctype, _ = mimetypes.guess_type(real_p)
    if not ctype:
        ctype = "application/octet-stream"
    try:
        with open(real_p, "rb") as f:
            data = f.read()
    except OSError:
        self.send_error(404)
        return

    self.send_response(200)
    self.send_header("Content-Type", ctype)
    self.send_header("Content-Length", str(len(data)))
    self.send_header("Cache-Control", "private, max-age=300")
    self.end_headers()
    self.wfile.write(data)
    return


# ---------------------------------------------------------------------------
# Anchored artifact comments
# ---------------------------------------------------------------------------

COMMENTS_DIRNAME = "artifact_comments"
MAX_THREAD_LEN = 200
MAX_ARTIFACT_LEN = 512
MAX_QUOTE_LEN = 4000
MAX_BODY_LEN = 20000
MAX_AUTHOR_LEN = 200

_COMMENTS_LOCK = threading.RLock()
_SAFE_THREAD_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _subway_dir() -> str:
    return os.environ.get("SUBWAY_DIR") or os.path.expanduser("~/.subway")


def safe_thread_id(thread: str) -> str:
    """Map an arbitrary thread id to a safe single-file name component.

    Never yields '', '.', '..', or anything containing path separators.
    """
    raw = str(thread or "").strip()
    if not raw:
        raise ValueError("Missing required 'thread'")
    if len(raw) > MAX_THREAD_LEN:
        raise ValueError("Thread id too long")
    safe = _SAFE_THREAD_RE.sub("_", raw)
    safe = safe.replace("..", "_")
    safe = safe.strip(".").strip() or "_"
    if safe in {".", ".."} or "/" in safe or "\\" in safe or "\x00" in safe:
        raise ValueError(f"Unsafe thread id: {thread!r}")
    return safe[:128]


def _comments_dir(subway_dir: str) -> str:
    return os.path.join(str(subway_dir or _subway_dir()), COMMENTS_DIRNAME)


def comments_path(subway_dir: str, thread: str) -> str:
    return os.path.join(_comments_dir(subway_dir), safe_thread_id(thread) + ".json")


def _read_comments_file(path: str) -> List[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return []
    if isinstance(data, dict):
        items = data.get("comments")
        return [c for c in items if isinstance(c, dict)] if isinstance(items, list) else []
    if isinstance(data, list):
        return [c for c in data if isinstance(c, dict)]
    return []


def _write_comments_file_atomic(path: str, comments: List[Dict[str, Any]]) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    payload = json.dumps({"comments": comments}, ensure_ascii=False, sort_keys=True, indent=1)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".sa-comments-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _norm_line(value: Any, name: str) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer or null")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer or null") from None
    if n < 1:
        raise ValueError(f"{name} must be >= 1")
    return n


def list_comments(subway_dir: str, thread: str, artifact: Optional[str] = None) -> List[Dict[str, Any]]:
    path = comments_path(subway_dir, thread)
    with _COMMENTS_LOCK:
        comments = _read_comments_file(path)
    if artifact is not None:
        artifact = str(artifact)
        comments = [c for c in comments if str(c.get("artifact") or "") == artifact]
    return sorted(comments, key=lambda c: (str(c.get("created_at") or ""), str(c.get("id") or "")))


def add_comment(
    subway_dir: str,
    thread: str,
    artifact: str,
    quote: str,
    line_start: Any,
    line_end: Any,
    body: str,
    author: str,
) -> Dict[str, Any]:
    thread = str(thread or "").strip()
    # Validate thread id early (raises ValueError on unsafe/empty).
    safe_thread_id(thread)
    artifact = str(artifact or "").strip()
    if not artifact:
        raise ValueError("Missing required 'artifact'")
    if len(artifact) > MAX_ARTIFACT_LEN:
        raise ValueError("'artifact' too long")
    quote = str(quote or "")
    if len(quote) > MAX_QUOTE_LEN:
        quote = quote[:MAX_QUOTE_LEN]
    body = str(body or "").strip()
    if not body:
        raise ValueError("Missing required 'body'")
    if len(body) > MAX_BODY_LEN:
        raise ValueError("'body' too long")
    author = str(author or "").strip()[:MAX_AUTHOR_LEN]
    ls = _norm_line(line_start, "line_start")
    le = _norm_line(line_end, "line_end")
    if ls is not None and le is None:
        le = ls
    if le is not None and ls is None:
        ls = le
    if ls is not None and le is not None and le < ls:
        ls, le = le, ls

    comment: Dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "thread": thread,
        "artifact": artifact,
        "quote": quote,
        "line_start": ls,
        "line_end": le,
        "body": body,
        "author": author,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "resolved": False,
    }
    path = comments_path(subway_dir, thread)
    with _COMMENTS_LOCK:
        comments = _read_comments_file(path)
        comments.append(comment)
        _write_comments_file_atomic(path, comments)
    return comment


def set_resolved(subway_dir: str, thread: str, comment_id: str, resolved: bool) -> Dict[str, Any]:
    thread = str(thread or "").strip()
    safe_thread_id(thread)
    comment_id = str(comment_id or "").strip()
    if not comment_id:
        raise ValueError("Missing required 'id'")
    path = comments_path(subway_dir, thread)
    with _COMMENTS_LOCK:
        comments = _read_comments_file(path)
        for c in comments:
            if str(c.get("id") or "") == comment_id:
                c["resolved"] = bool(resolved)
                _write_comments_file_atomic(path, comments)
                return dict(c)
    raise KeyError(comment_id)


def delete_comment(subway_dir: str, thread: str, comment_id: str) -> bool:
    thread = str(thread or "").strip()
    safe_thread_id(thread)
    comment_id = str(comment_id or "").strip()
    if not comment_id:
        raise ValueError("Missing required 'id'")
    path = comments_path(subway_dir, thread)
    with _COMMENTS_LOCK:
        comments = _read_comments_file(path)
        kept = [c for c in comments if str(c.get("id") or "") != comment_id]
        if len(kept) == len(comments):
            return False
        _write_comments_file_atomic(path, kept)
    return True


def _subway_base(self: Any, fallback: str) -> str:
    base = getattr(_s, "SUBWAY_DIR", None) or os.environ.get("SUBWAY_DIR") or fallback
    return str(base)


def handle_get_artifact_comments(self: Any, query: Dict[str, List[str]]) -> None:
    if not self._gate(api=True):
        return
    thread = ((query.get("thread") or [""])[0] or "").strip()
    artifact = (query.get("artifact") or [None])[0]
    if artifact is not None:
        artifact = str(artifact)
    try:
        comments = list_comments(_subway_base(self, _subway_dir()), thread, artifact)
    except ValueError as e:
        self.send_json({"error": str(e)}, status=400)
        return
    self.send_json({"ok": True, "comments": comments})


def handle_post_artifact_comment(self: Any, payload: Dict[str, Any]) -> None:
    if not self._gate(api=True):
        return
    try:
        comment = add_comment(
            _subway_base(self, _subway_dir()),
            thread=str(payload.get("thread") or ""),
            artifact=str(payload.get("artifact") or ""),
            quote=str(payload.get("quote") or ""),
            line_start=payload.get("line_start"),
            line_end=payload.get("line_end"),
            body=str(payload.get("body") or ""),
            author=str(payload.get("author") or ""),
        )
    except ValueError as e:
        self.send_json({"error": str(e)}, status=400)
        return
    self.send_json({"ok": True, "comment": comment}, status=200)


def handle_post_artifact_comment_resolve(self: Any, payload: Dict[str, Any]) -> None:
    if not self._gate(api=True):
        return
    try:
        comment = set_resolved(
            _subway_base(self, _subway_dir()),
            thread=str(payload.get("thread") or ""),
            comment_id=str(payload.get("id") or ""),
            resolved=bool(payload.get("resolved")),
        )
    except ValueError as e:
        self.send_json({"error": str(e)}, status=400)
        return
    except KeyError:
        self.send_json({"error": "comment not found"}, status=404)
        return
    self.send_json({"ok": True, "comment": comment})


def handle_delete_artifact_comment(self: Any, query: Dict[str, List[str]]) -> None:
    if not self._gate(api=True):
        return
    thread = ((query.get("thread") or [""])[0] or "").strip()
    comment_id = ((query.get("id") or [""])[0] or "").strip()
    try:
        deleted = delete_comment(_subway_base(self, _subway_dir()), thread, comment_id)
    except ValueError as e:
        self.send_json({"error": str(e)}, status=400)
        return
    if not deleted:
        self.send_json({"error": "comment not found"}, status=404)
        return
    self.send_json({"ok": True})
