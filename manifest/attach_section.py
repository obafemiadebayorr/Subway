
"""Pull the attachment block(s) a HUD send appended into its text.

hud_server.attachments.section() appends a trailing

    === ATTACHMENTS (read these files by absolute path) ===
    - /path/to/shot.png (image)

to the message text. Providers echo that text back in their own transcripts, so
every reader must drop the section and show the files it names as attachments;
left alone it paints a script's worth of paths into the chat. Text written before
the marker came into use is part of the message and is always returned whole.
"""
from __future__ import annotations

import mimetypes
import os
from typing import Any

from manifest.blobs import put_blob

MARKER = "=== ATTACHMENTS (read these files by absolute path) ==="

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".svg"})


def split(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Return (text without the section, [(path, name)]). No marker: (text, [])."""
    if not isinstance(text, str) or MARKER not in text:
        return (text if isinstance(text, str) else "", [])
    head, sep, tail = text.rpartition(MARKER)
    found: list[tuple[str, str]] = []
    for line in tail.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith(("- ", "* ")):
            item = s[2:].strip()
        elif os.path.isabs(s):
            item = s
        else:
            return (text, [])  # the user wrote the marker themselves: leave it alone
        entry, _sep, note = item.rpartition(" (")
        path = (entry if _sep and note.endswith(")") else item).strip()
        # A real entry is the absolute path the HUD wrote. Anything else means this is
        # prose the user typed, not a send section: leave the message whole.
        if not os.path.isabs(path):
            return (text, [])
        if _sep and note.endswith(")") and not os.path.splitext(path)[1]:
            return (text, [])
        if not os.path.isfile(path):
            return (text, [])  # a file the user deleted: keep naming it rather than lose it
        found.append((path, os.path.basename(path) or path))
    if not found:
        return (text, [])
    return (head.rstrip(), found)


def block(path: str, thread: str) -> dict[str, Any]:
    """An attachment block the chat view can thumbnail, or a path-only record when the
    file is gone (it is the user's own file: the transcript keeps naming it)."""
    name = os.path.basename(path) or path
    ext = os.path.splitext(path)[1].lower()
    mime = mimetypes.guess_type(path)[0] or ""
    if ext in _IMAGE_EXTS and not mime.startswith("image/"):
        mime = "image/" + ext.lstrip(".")
    b: dict[str, Any] = {"type": "attachment", "kind": "image" if ext in _IMAGE_EXTS else "file",
                         "mime": mime, "name": name, "size": 0, "blob": "", "path": path}
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return b
    ref = put_blob(thread, raw)
    b["size"] = ref["bytes"]
    b["blob"] = ref["blob"]
    return b
