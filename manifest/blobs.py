from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from typing import Any, Mapping

from manifest.store import get_thread_dir

INLINE_THRESHOLD_BYTES = 16 * 1024
BLOB_OFFLOAD_THRESHOLD_BYTES = 64 * 1024
PREVIEW_HEAD_LINES = 5
PREVIEW_TAIL_LINES = 5
PREVIEW_MAX_BYTES = 1024
BLOB_PREVIEW_MAX_BYTES = 2048

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def get_blobs_dir(thread: str, base_dir: str | None = None) -> str:
    tdir = get_thread_dir(thread, base_dir=base_dir)
    bdir = os.path.join(tdir, "blobs")
    os.makedirs(bdir, exist_ok=True)
    return bdir


def is_valid_sha256(sha: str) -> bool:
    return isinstance(sha, str) and _SHA256_RE.fullmatch(sha) is not None


def blob_path(thread: str, sha: str, base_dir: str | None = None) -> str:
    if not is_valid_sha256(sha):
        raise ValueError(f"invalid sha256: {sha!r}")
    return os.path.join(get_blobs_dir(thread, base_dir=base_dir), sha)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    truncated = encoded[:max_bytes]
    return truncated.decode("utf-8", errors="ignore")


def make_preview(
    text: str,
    head_lines: int = PREVIEW_HEAD_LINES,
    tail_lines: int = PREVIEW_TAIL_LINES,
    max_bytes: int = BLOB_PREVIEW_MAX_BYTES,
) -> str:
    lines = text.splitlines()
    if len(lines) <= head_lines + tail_lines:
        preview = "\n".join(lines)
    else:
        head = lines[:head_lines] if head_lines > 0 else []
        tail = lines[-tail_lines:] if tail_lines > 0 else []
        preview = "\n".join([*head, "...", *tail])
    return _truncate_utf8(preview, max_bytes)


def is_blob_ref(value: Any) -> bool:
    return (
        isinstance(value, Mapping)
        and isinstance(value.get("blob"), str)
        and is_valid_sha256(value["blob"])
        and ("bytes" in value or "size" in value)
    )


def _guess_mime(data: str | bytes) -> str:
    if isinstance(data, str):
        return "text/plain; charset=utf-8"
    # try utf-8 text heuristic
    try:
        data.decode("utf-8")
        return "text/plain; charset=utf-8"
    except Exception:
        return "application/octet-stream"


def put_blob(thread: str, data: str | bytes, base_dir: str | None = None) -> dict[str, Any]:
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    sha = hashlib.sha256(raw).hexdigest()
    path = blob_path(thread, sha, base_dir=base_dir)
    if not os.path.exists(path):
        bdir = os.path.dirname(path)
        fd, tmp_path = tempfile.mkstemp(dir=bdir, prefix=".tmp-", suffix=".blob")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except Exception:
            try:
                os.close(fd)
            except Exception:
                pass
            try:
                os.remove(tmp_path)
            except Exception:
                pass
            raise
        # If another writer won the race, keep existing file.
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
    text = raw.decode("utf-8", errors="replace")
    line_count = text.count("\n") + 1 if text else 0
    size = len(raw)
    return {
        "blob": sha,
        "size": size,
        "bytes": size,
        "lines": line_count,
        "mime": _guess_mime(data),
        "preview": make_preview(text),
    }


def get_blob(thread: str, sha: str, base_dir: str | None = None, *, as_bytes: bool = False) -> str | bytes:
    path = blob_path(thread, sha, base_dir=base_dir)
    with open(path, "rb") as f:
        raw = f.read()
    if as_bytes:
        return raw
    return raw.decode("utf-8")


def blob_exists(thread: str, sha: str, base_dir: str | None = None) -> bool:
    path = blob_path(thread, sha, base_dir=base_dir)
    return os.path.exists(path)


def maybe_offload(
    thread: str,
    value: str | bytes,
    base_dir: str | None = None,
    *,
    threshold: int = INLINE_THRESHOLD_BYTES,
) -> str | bytes | dict[str, Any]:
    raw_len = len(value.encode("utf-8") if isinstance(value, str) else value)
    if raw_len <= threshold:
        return value
    return put_blob(thread, value, base_dir=base_dir)


def offload_block_payloads(
    thread: str,
    block: Mapping[str, Any],
    base_dir: str | None = None,
    *,
    threshold: int = INLINE_THRESHOLD_BYTES,
) -> dict[str, Any]:
    def _raw_len(value: Any) -> int:
        if isinstance(value, str):
            return len(value.encode("utf-8"))
        if isinstance(value, (bytes, bytearray)):
            return len(value)
        try:
            return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        except Exception:
            return 0

    def _truncated(value: Any) -> dict[str, Any]:
        marker = {"_truncated": True, "original_bytes": _raw_len(value)}
        return marker if _raw_len(marker) <= threshold else {"_truncated": True}

    def _walk(value: Any, *, key: str | None = None, root: bool = False) -> Any:
        if is_blob_ref(value):
            return dict(value)
        if isinstance(value, Mapping):
            out: dict[str, Any] = {}
            for k, v in value.items():
                out[k] = _walk(v, key=k if isinstance(k, str) else None)
            if not root and _raw_len(out) > threshold:
                try:
                    return put_blob(
                        thread,
                        json.dumps(out, ensure_ascii=False, separators=(",", ":")),
                        base_dir=base_dir,
                    )
                except Exception:
                    return _truncated(out)
            return out
        if isinstance(value, (list, tuple)):
            out_list = [_walk(v) for v in value]
            if not root and _raw_len(out_list) > threshold:
                try:
                    return put_blob(
                        thread,
                        json.dumps(out_list, ensure_ascii=False, separators=(",", ":")),
                        base_dir=base_dir,
                    )
                except Exception:
                    return _truncated(out_list)
            return out_list
        if key != "type" and isinstance(value, (str, bytes)):
            raw_len = len(value.encode("utf-8") if isinstance(value, str) else value)
            if raw_len > threshold:
                try:
                    return put_blob(thread, value, base_dir=base_dir)
                except Exception:
                    return _truncated(value)
        return value

    walked = _walk(dict(block), root=True)
    # _walk on a dict returns a dict
    if not isinstance(walked, dict):
        return dict(block)
    return walked


def resolve_blob_ref(thread: str, ref: Any, base_dir: str | None = None) -> Any:
    if is_blob_ref(ref):
        return get_blob(thread, ref["blob"], base_dir=base_dir)
    return ref
