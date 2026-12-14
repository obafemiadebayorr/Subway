from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

from manifest.envelope import ManifestEvent, make_envelope
from manifest.readers import is_transplanted

PROVIDER_ID = Path(__file__).stem
READER_VERSION = 2
COCOA_EPOCH_OFFSET = 978307200
MAX_RECORD_BYTES = 256 * 1024
SEGB_MAGIC = b"SEGB"


def _default_index_path() -> Path:
    return (
        Path.home()
        / "Library"
        / "Biome"
        / "databases"
        / "IntelligenceFlow.Transcript.Datastream.Indexes"
        / "IntelligenceFlow.Transcript.Datastream.Indexes.sqlite3"
    )


def _default_stream_dir() -> Path:
    return (
        Path.home()
        / "Library"
        / "Biome"
        / "streams"
        / "restricted"
        / "IntelligenceFlow.Transcript.Datastream"
        / "local"
    )


def _index_path_from_env() -> Path | None:
    v = os.environ.get("SIRI_BIOME_INDEX")
    if not v:
        return None
    try:
        return Path(v)
    except Exception:
        return Path(str(v))


def _stream_dir_from_env() -> Path | None:
    v = os.environ.get("SIRI_BIOME_STREAM_DIR")
    if not v:
        return None
    try:
        return Path(v)
    except Exception:
        return Path(str(v))


def _is_macos() -> bool:
    return sys.platform == "darwin"


def _cocoa_to_unix(ts: float | int | None) -> float | None:
    if ts is None:
        return None
    try:
        return float(ts) + COCOA_EPOCH_OFFSET
    except Exception:
        return None


def _session_id_hex(value: Any) -> str:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, str):
        return value
    return str(value)


# --- Generic protobuf wire-format decoder ---

def _read_varint(data: bytes, pos: int) -> tuple[int | None, int]:
    result = 0
    shift = 0
    for i in range(10):
        if pos + i >= len(data):
            return None, pos
        b = data[pos + i]
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos + i + 1
        shift += 7
    return None, pos


def _is_plausible_utf8_text(s: str) -> bool:
    if len(s) < 2:
        return False
    # Filter out mostly-control/non-printable noise while allowing normal text.
    printable = 0
    for ch in s:
        o = ord(ch)
        if ch in "\n\r\t" or 0x20 <= o <= 0xD7FF or 0xE000 <= o <= 0xFFFD or o >= 0x10000:
            printable += 1
    return printable >= max(2, int(len(s) * 0.8))


def _try_decode_utf8(data: bytes) -> str | None:
    try:
        s = data.decode("utf-8")
    except Exception:
        return None
    if _is_plausible_utf8_text(s):
        return s
    return None


def decode_protobuf_strings(data: bytes, *, _depth: int = 0) -> list[str]:
    """Generic protobuf wire-format decoder collecting UTF-8 strings of length >= 2.

    Recurses into length-delimited fields that decode cleanly as protobuf messages.
    Returns strings in encounter order.
    """
    if _depth > 8 or not data:
        return []
    strings: list[str] = []
    pos = 0
    n = len(data)
    valid_fields = 0

    while pos < n:
        tag_val, new_pos = _read_varint(data, pos)
        if tag_val is None or new_pos == pos:
            break
        pos = new_pos
        wire_type = tag_val & 0x07
        field_number = tag_val >> 3
        if field_number == 0:
            break

        if wire_type == 0:  # varint
            _, pos = _read_varint(data, pos)
            if pos > n:
                break
            valid_fields += 1
        elif wire_type == 1:  # 64-bit
            if pos + 8 > n:
                break
            pos += 8
            valid_fields += 1
        elif wire_type == 2:  # length-delimited
            length, pos = _read_varint(data, pos)
            if length is None or length < 0 or pos + length > n:
                break
            chunk = data[pos : pos + length]
            pos += length
            valid_fields += 1

            # Try UTF-8 string first for collection
            text = _try_decode_utf8(chunk)
            if text is not None:
                strings.append(text)

            # Recurse if it looks like a nested message (even if it was also a string,
            # some protobufs embed text in submessages; but avoid double-collecting the
            # same bytes as a string - we only recurse when it decodes cleanly and
            # yields strings not identical to the raw text interpretation).
            if length > 0 and _depth < 8:
                nested = _decode_nested_message(chunk, _depth + 1)
                if nested is not None:
                    # nested returns strings from subfields; include them
                    strings.extend(nested)
        elif wire_type == 5:  # 32-bit
            if pos + 4 > n:
                break
            pos += 4
            valid_fields += 1
        else:
            # Unknown wire type - not a clean decode
            break

    # If we parsed nothing valid, signal unclean by returning what we have;
    # caller uses valid_fields heuristic via _decode_nested_message.
    return strings


def _decode_nested_message(data: bytes, depth: int) -> list[str] | None:
    """Try to decode data as a protobuf message. Return collected strings if it
    decodes cleanly, else None. 'Cleanly' means we consumed most bytes as valid fields."""
    if depth > 8 or not data:
        return None
    pos = 0
    n = len(data)
    valid_fields = 0
    strings: list[str] = []

    while pos < n:
        tag_val, new_pos = _read_varint(data, pos)
        if tag_val is None or new_pos == pos:
            return None
        pos = new_pos
        wire_type = tag_val & 0x07
        field_number = tag_val >> 3
        if field_number == 0 or field_number > 536870911:
            return None

        if wire_type == 0:
            _, pos = _read_varint(data, pos)
            if pos > n:
                return None
            valid_fields += 1
        elif wire_type == 1:
            if pos + 8 > n:
                return None
            pos += 8
            valid_fields += 1
        elif wire_type == 2:
            length, pos = _read_varint(data, pos)
            if length is None or length < 0 or pos + length > n:
                return None
            chunk = data[pos : pos + length]
            pos += length
            valid_fields += 1
            text = _try_decode_utf8(chunk)
            if text is not None:
                strings.append(text)
            if length > 0:
                nested = _decode_nested_message(chunk, depth + 1)
                if nested is not None:
                    strings.extend(nested)
        elif wire_type == 5:
            if pos + 4 > n:
                return None
            pos += 4
            valid_fields += 1
        else:
            return None

    if valid_fields == 0:
        return None
    # Require we consumed all bytes for a clean nested message
    if pos != n:
        return None
    return strings


# --- SEGB record reading ---

def _segb_v2_record(path: Path, offset: int) -> bytes | None:
    """SEGB v2: offset is a 16-byte trailer (end u32, state u32, ts f64); data follows a 32-byte header, 4-aligned, after an 8-byte crc/reserved header."""
    import struct
    with path.open("rb") as f:
        size = f.seek(0, 2); f.seek(offset); t = f.read(20)
        if len(t) < 8 or offset + 16 > size or struct.unpack("<I", t[4:8])[0] not in (1, 3):
            return None
        end = struct.unpack("<I", t[:4])[0]
        prev = struct.unpack("<I", t[16:20])[0] if len(t) == 20 else 0
        start = (prev + 32 + 3) // 4 * 4
        if not (start + 8 < end + 32 <= offset):
            return None
        f.seek(start + 8)
        return f.read(min(end + 32 - start - 8, MAX_RECORD_BYTES)) or None


def _read_segb_record(path: Path, offset: int) -> bytes | None:
    """Read a bounded record from a SEGB file at offset. Returns raw record bytes or None."""
    try:
        v2 = _segb_v2_record(path, offset)
        if v2:
            return v2
        with path.open("rb") as f:
            f.seek(0)
            magic = f.read(4)
            if magic != SEGB_MAGIC:
                # May not be SEGB or may be a different format; still try reading at offset
                pass
            f.seek(offset)
            data = f.read(MAX_RECORD_BYTES)
            return data if data else None
    except (FileNotFoundError, PermissionError, OSError):
        return None


def _is_valid_protobuf_start(data: bytes, pos: int) -> bool:
    """Heuristic: check if data[pos:] looks like a plausible protobuf message start."""
    if pos >= len(data):
        return False
    # Try to parse a few fields cleanly
    p = pos
    n = len(data)
    fields = 0
    limit = min(n, pos + 512)
    while p < limit and fields < 4:
        tag_val, new_p = _read_varint(data, p)
        if tag_val is None or new_p == p:
            return fields >= 1
        wire_type = tag_val & 0x07
        field_number = tag_val >> 3
        if field_number == 0 or field_number > 500:
            return fields >= 1
        if wire_type == 0:
            _, p = _read_varint(data, new_p)
        elif wire_type == 1:
            p = new_p + 8
        elif wire_type == 2:
            length, p = _read_varint(data, new_p)
            if length is None or length < 0:
                return fields >= 1
            p = p + length
        elif wire_type == 5:
            p = new_p + 4
        else:
            return fields >= 1
        if p > n:
            return fields >= 1
        fields += 1
    return fields >= 1


def _extract_protobuf_payload(record: bytes) -> bytes | None:
    """Skip small SEGB entry header by scanning for first valid protobuf start."""
    if not record:
        return None
    # Scan forward; SEGB entry headers are small (typically < 32 bytes)
    scan_limit = min(len(record), 64)
    for i in range(scan_limit):
        if _is_valid_protobuf_start(record, i):
            return record[i:]
    # Fallback: try from 0
    if _is_valid_protobuf_start(record, 0):
        return record
    return None


def _collect_strings_from_record(record: bytes) -> list[str]:
    payload = _extract_protobuf_payload(record)
    if payload is None:
        return []
    # Use the clean nested decoder at top level to avoid garbage; fall back to permissive
    strings = _decode_nested_message(payload, 0)
    if strings is None:
        strings = decode_protobuf_strings(payload)
    # Deduplicate adjacent identical strings while preserving order
    deduped: list[str] = []
    for s in strings:
        if not deduped or deduped[-1] != s:
            deduped.append(s)
    return deduped


def _detect_role(strings: list[str], fallback_role: str) -> str:
    """Heuristic role detection from decoded fields. Returns role or fallback."""
    role_markers_user = {"user", "human", "USER", "HUMAN"}
    role_markers_assistant = {"assistant", "siri", "assistantresponse", "ASSISTANT", "SIRI"}
    for s in strings[:8]:  # check early fields
        stripped = s.strip()
        if stripped in role_markers_user:
            return "user"
        if stripped in role_markers_assistant:
            return "assistant"
        lower = stripped.lower()
        if lower in {"user", "human"}:
            return "user"
        if lower in {"assistant", "siri"}:
            return "assistant"
    return fallback_role


def _pick_text(strings: list[str]) -> str:
    """Pick the most likely human-readable content string from decoded strings.

    Prefer longer strings; skip very short role-like tokens.
    """
    if not strings:
        return ""
    role_tokens = {"user", "assistant", "human", "siri"}
    candidates = [s for s in strings if s.strip().lower() not in role_tokens]
    if not candidates:
        candidates = strings
    # Choose the longest string as primary content; join if multiple substantial strings
    substantial = [s for s in candidates if len(s) >= 4]
    if not substantial:
        substantial = candidates
    if len(substantial) == 1:
        return substantial[0]
    # If there are multiple, prefer the longest; but also include others if they look like content
    # Heuristic: take strings >= 10 chars or the longest
    long_ones = [s for s in substantial if len(s) >= 10]
    if long_ones:
        # Return longest as main text to avoid duplicating metadata
        return max(long_ones, key=len)
    return max(substantial, key=len)


# --- Public API ---

def _emit(
    events: list[ManifestEvent],
    *,
    base: str,
    part: int,
    thread: str,
    provider: str,
    era: int,
    role: str,
    block: dict[str, Any],
    model: str = "",
) -> None:
    events.append(
        make_envelope(
            id=f"{base}:{part}",
            thread=thread,
            provider=provider,
            era=era,
            role=role,
            block=block,
            model=model,
            origin="native",
            validate=True,
        )
    )


def record_to_events(
    record: Mapping[str, Any],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    session_id: str = "",
    line_index: int = 0,
    current_model: str = "",
) -> list[ManifestEvent]:
    """Convert a single decoded Siri record (mapping with text/role/timestamp/session_id) to events."""
    events: list[ManifestEvent] = []
    if is_transplanted(record):
        return events
    base = str(record.get("id") or session_id or f"line-{line_index}")
    part = 0
    role = str(record.get("role") or "assistant")
    text = record.get("text")
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    if text == "" and not record.get("emit_empty", False):
        return events
    # The HUD appends the files it attached to the prompt text; emit them as
    # attachments, or a pasted screenshot arrives as a wall of paths and no image.
    if role == "user":
        from manifest import attach_section
        body, atts = attach_section.split(text)
        if atts:
            confidence = record.get("confidence")
            if body.strip():
                tblock: dict[str, Any] = {"type": "text", "text": body}
                if isinstance(confidence, str) and confidence:
                    tblock["confidence"] = confidence
                _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                      role=role, block=tblock, model=current_model)
                part += 1
            for _path, _name in atts:
                _emit(events, base=base, part=part, thread=thread, provider=provider, era=era,
                      role=role, block=attach_section.block(_path, thread), model=current_model)
                part += 1
            return events
    block: dict[str, Any] = {"type": "text", "text": text}
    confidence = record.get("confidence")
    if isinstance(confidence, str) and confidence:
        block["confidence"] = confidence
    _emit(
        events,
        base=base,
        part=part,
        thread=thread,
        provider=provider,
        era=era,
        role=role,
        block=block,
        model=current_model,
    )
    return events


def read_records(
    records: Iterable[Mapping[str, Any]],
    *,
    thread: str,
    provider: str = PROVIDER_ID,
    era: int = 0,
    session_id: str = "",
) -> list[ManifestEvent]:
    events: list[ManifestEvent] = []
    current_model = ""
    for line_index, record in enumerate(records):
        if not isinstance(record, Mapping):
            continue
        sid = str(record.get("session_id") or session_id or "")
        events.extend(
            record_to_events(
                record,
                thread=thread,
                provider=provider,
                era=era,
                session_id=sid,
                line_index=line_index,
                current_model=current_model,
            )
        )
    return events


def _empty_cursor(*, model: str = "") -> dict[str, Any]:
    return {"last_event_ts": 0.0}


def _read_index_rows(index_path: Path) -> list[dict[str, Any]]:
    """Read all rows from the Siri Biome index DB (read-only)."""
    uri = f"file:{index_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            'SELECT datestamp, sessionId, eventTimestamp, '
            '"_bookmark.streamId" AS stream_id, '
            '"_bookmark.segmentName" AS segment_name, '
            '"_bookmark.offset" AS bookmark_offset '
            "FROM ITDDatestampSessionIDIndexView "
            "ORDER BY eventTimestamp ASC"
        )
        rows = []
        for r in cur.fetchall():
            rows.append(
                {
                    "datestamp": r["datestamp"],
                    "sessionId": r["sessionId"],
                    "eventTimestamp": r["eventTimestamp"],
                    "stream_id": r["stream_id"],
                    "segment_name": r["segment_name"],
                    "bookmark_offset": r["bookmark_offset"],
                }
            )
        return rows
    finally:
        conn.close()


def _load_siri_events(index_path: Path, stream_dir: Path, *, min_event_ts: float = 0.0) -> list[dict[str, Any]]:
    """Load and decode Siri events from index + SEGB files. Never raises on missing/corrupt."""
    try:
        rows = _read_index_rows(index_path)
    except (FileNotFoundError, PermissionError, sqlite3.Error, OSError):
        return []

    sessions: dict[str, list[dict[str, Any]]] = {}
    session_order: list[str] = []
    for row in rows:
        try:
            ts_f = float(row.get("eventTimestamp") or 0.0)
        except Exception:
            ts_f = 0.0
        if ts_f < min_event_ts:
            continue
        sid = _session_id_hex(row.get("sessionId"))
        if sid not in sessions:
            sessions[sid] = []
            session_order.append(sid)
        sessions[sid].append(row)

    decoded_events: list[dict[str, Any]] = []
    for sid in session_order:
        session_rows = sessions[sid]
        session_rows.sort(key=lambda r: float(r.get("eventTimestamp") or 0.0))
        for i, row in enumerate(session_rows):
            seg = row.get("segment_name")
            off = row.get("bookmark_offset")
            if not isinstance(seg, str) or not seg:
                continue
            try:
                offset = int(off)
            except Exception:
                continue
            seg_path = stream_dir / seg
            record_bytes = _read_segb_record(seg_path, offset)
            if record_bytes is None:
                continue
            strings = _collect_strings_from_record(record_bytes)
            if not strings:
                continue
            text = _pick_text(strings)
            if not text:
                continue
            fallback_role = "user" if i % 2 == 0 else "assistant"
            role = _detect_role(strings, fallback_role)
            try:
                ts_f = float(row.get("eventTimestamp") or 0.0)
            except Exception:
                ts_f = 0.0
            decoded_events.append(
                {
                    "session_id": sid,
                    "role": role,
                    "text": text,
                    "event_ts": ts_f,
                    "unix_ts": _cocoa_to_unix(ts_f),
                    "confidence": "heuristic",
                    "order": i,
                }
            )
    decoded_events.sort(key=lambda e: (e.get("event_ts", 0.0), e.get("session_id", ""), e.get("order", 0)))
    return decoded_events


def read_new_bytes(
    path: str | os.PathLike[str] | None = None,
    *,
    thread: str = "siri",
    cursor: Mapping[str, Any] | None = None,
    provider: str = PROVIDER_ID,
    era: int = 0,
    sync_tasks: bool | None = None,
) -> tuple[list[ManifestEvent], dict[str, Any]]:
    """Read Siri Biome transcript events.

    `path` is accepted for API symmetry with other readers; the Siri reader uses
    SIRI_BIOME_INDEX / SIRI_BIOME_STREAM_DIR (or defaults) as the authoritative sources.
    If `path` points to a sqlite index file, it is used as the index path.
    """
    cur = dict(cursor) if isinstance(cursor, Mapping) else {}
    try:
        last_event_ts = float(cur.get("last_event_ts", 0.0) or 0.0)
    except Exception:
        last_event_ts = 0.0
    has_last_event_keys = "last_event_keys" in cur
    last_event_keys = {
        str(key) for key in cur.get("last_event_keys", [])
    } if isinstance(cur.get("last_event_keys", []), (list, tuple, set)) else set()
    initial_cursor: dict[str, Any] = {"last_event_ts": last_event_ts}
    if has_last_event_keys:
        initial_cursor["last_event_keys"] = sorted(last_event_keys)

    if not _is_macos():
        return [], initial_cursor

    index_path = _index_path_from_env()
    stream_dir = _stream_dir_from_env()

    if path is not None:
        p = Path(path)
        if p.suffix in (".sqlite3", ".sqlite") or p.name.endswith(".sqlite3"):
            index_path = index_path or p
        elif p.is_dir():
            stream_dir = stream_dir or p

    if index_path is None:
        index_path = _default_index_path()
    if stream_dir is None:
        stream_dir = _default_stream_dir()

    try:
        if not index_path.exists() or not stream_dir.exists():
            return [], initial_cursor
    except (PermissionError, OSError):
        return [], initial_cursor

    decoded = _load_siri_events(index_path, stream_dir, min_event_ts=last_event_ts)
    if not decoded:
        return [], initial_cursor

    events: list[ManifestEvent] = []
    new_last_ts = last_event_ts
    new_last_keys = set(last_event_keys)
    include_last_event_keys = has_last_event_keys
    for ev in decoded:
        ev_ts = float(ev.get("event_ts", 0.0) or 0.0)
        ev_sid = str(ev.get("session_id", "") or "")
        ev_order = int(ev.get("order", 0) or 0)
        key = f"{ev_sid}:{ev_order}:{int(ev_ts * 1000)}"
        if ev_ts < last_event_ts or (
            ev_ts == last_event_ts
            and (not has_last_event_keys or key in last_event_keys)
        ):
            continue
        base = key
        block: dict[str, Any] = {"type": "text", "text": ev["text"], "confidence": ev.get("confidence", "heuristic")}
        _emit(
            events,
            base=base,
            part=0,
            thread=f"siri:{ev_sid}",
            provider=provider,
            era=era,
            role=str(ev.get("role") or "assistant"),
            block=block,
        )
        if ev_ts > new_last_ts:
            new_last_ts = ev_ts
            new_last_keys = {key}
            include_last_event_keys = True
        elif ev_ts == new_last_ts:
            new_last_keys.add(key)

    if sync_tasks is None:
        sync_tasks = os.environ.get("SUBWAY_SIRI_TASK_SYNC", "").strip().lower() in ("1", "true", "yes")
    if sync_tasks and events:
        try:
            from manifest.readers.siri_tasks import sync_siri_events_to_board

            sync_siri_events_to_board(events)
        except Exception:
            pass

    new_cursor: dict[str, Any] = {"last_event_ts": new_last_ts}
    if include_last_event_keys:
        new_cursor["last_event_keys"] = sorted(new_last_keys)
    return events, new_cursor
