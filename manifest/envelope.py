"""Manifest Event Envelope (Section 2.1 + actor, turn, lane).

Defines the canonical ``ManifestEvent`` structure along with helpers to
construct, validate, and serialize/deserialize envelopes to/from dicts
and single-line JSON (suitable for ``manifest.jsonl``).

Discovery rule: provider and model names are never validated against a
hardcoded allowlist; any non-empty provider string and any model string
(including ``""`` for Subway control events) are accepted.
"""

from __future__ import annotations

import copy
import json
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping

ENVELOPE_FIELDS: tuple[str, ...] = (
    "id",
    "thread",
    "seq",
    "parent",
    "provider",
    "model",
    "origin",
    "ts",
    "visibility",
    "redaction",
    "era",
    "role",
    "block",
    "meta",
    "actor",
    "turn",
    "lane",
)

VALID_ORIGINS: frozenset[str] = frozenset({"native", "subway", "peer", "hud"})

# Pairing bookkeeping for a user turn written by two producers (the HUD and
# the transcript reader).  These travel on the envelope but are not part of
# the canonical wire fields, so they are serialized only when set.
PAIRING_FIELDS: tuple[str, ...] = ("pairs", "hidden", "client_id", "awaiting_transcript")
PAIRING_DEFAULTS: dict[str, Any] = {
    "pairs": None,
    "hidden": False,
    "client_id": None,
    "awaiting_transcript": False,
}
VALID_VISIBILITIES: frozenset[str] = frozenset({"private", "shared"})
VALID_ROLES: frozenset[str] = frozenset({"user", "assistant", "system", "subway"})


class ValidationError(ValueError):
    """Raised when a manifest envelope fails validation."""


@dataclass
class Actor:
    """Actor sub-object on a manifest envelope (kind, id, verified)."""

    kind: str
    id: str
    verified: bool


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def generate_event_id(prefix: str = "ev") -> str:
    """Return a globally unique event identifier."""
    clean_prefix = prefix.strip() or "ev"
    return f"{clean_prefix}_{uuid.uuid4().hex}"


@dataclass
class ManifestEvent:
    """Canonical Manifest Event Envelope."""

    id: str
    thread: str
    seq: int | None = None
    parent: str | None = None
    provider: str = ""
    model: str = ""
    origin: str = "subway"
    ts: float = 0.0
    visibility: str = "shared"
    redaction: dict[str, Any] | None = None
    era: int = 0
    role: str = "subway"
    block: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] | None = None
    actor: dict[str, Any] | Actor | None = None
    turn: str | None = None
    lane: str | None = None
    # --- pairing bookkeeping (not canonical ENVELOPE_FIELDS) ---
    pairs: str | None = None
    hidden: bool = False
    client_id: str | None = None
    awaiting_transcript: bool = False

    def validate(self) -> list[str]:
        return validate_envelope(self)

    def to_dict(self) -> dict[str, Any]:
        return to_dict(self)

    def to_json(self) -> str:
        return to_json(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, validate: bool = True) -> ManifestEvent:
        return from_dict(data, validate=validate)

    @classmethod
    def from_json(cls, raw: str | bytes, *, validate: bool = True) -> ManifestEvent:
        return from_json(raw, validate=validate)


def validate_actor(actor: Any) -> list[str]:
    """Return a list of validation error strings for an *actor* sub-object.

    Accepts an ``Actor`` instance or a mapping with ``kind``/``id``/``verified``
    keys; anything else is reported as a type error.
    """
    if isinstance(actor, Actor):
        kind = actor.kind
        actor_id = actor.id
        verified = actor.verified
    elif isinstance(actor, Mapping):
        kind = actor.get("kind")
        actor_id = actor.get("id")
        verified = actor.get("verified")
    else:
        return [f"actor must be an Actor or mapping, got {type(actor).__name__}"]

    errors: list[str] = []
    if not isinstance(kind, str) or not kind.strip():
        errors.append("actor.kind must be a non-empty string")
    if not isinstance(actor_id, str) or not actor_id.strip():
        errors.append("actor.id must be a non-empty string")
    if not isinstance(verified, bool):
        errors.append("actor.verified must be a bool")
    return errors


def _actor_to_dict(actor: Actor | Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return a plain-dict view of an actor sub-object, or ``None``."""
    if actor is None:
        return None
    if isinstance(actor, Actor):
        return {"kind": actor.kind, "id": actor.id, "verified": actor.verified}
    return copy.deepcopy(actor)


def validate_envelope(entry: ManifestEvent | Mapping[str, Any]) -> list[str]:
    """Return a list of validation error strings for *entry* (empty if valid)."""
    if isinstance(entry, ManifestEvent):
        data: Mapping[str, Any] = {name: getattr(entry, name) for name in ENVELOPE_FIELDS}
    elif isinstance(entry, Mapping):
        data = entry
    else:
        return [f"envelope must be a ManifestEvent or mapping, got {type(entry).__name__}"]

    errors: list[str] = []

    ev_id = data.get("id")
    if not isinstance(ev_id, str) or not ev_id.strip():
        errors.append("id must be a non-empty string")

    thread = data.get("thread")
    if not isinstance(thread, str) or not thread.strip():
        errors.append("thread must be a non-empty string")

    seq = data.get("seq")
    if seq is not None and (not _is_int(seq) or seq < 0):
        errors.append("seq must be None or a non-negative integer")

    parent = data.get("parent")
    if parent is not None and (not isinstance(parent, str) or not parent.strip()):
        errors.append("parent must be None or a non-empty string")

    provider = data.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        errors.append("provider must be a non-empty string")

    model = data.get("model")
    if not isinstance(model, str):
        errors.append("model must be a string")

    origin = data.get("origin")
    if not isinstance(origin, str) or origin not in VALID_ORIGINS:
        errors.append(f"origin must be one of {sorted(VALID_ORIGINS)}")

    ts = data.get("ts")
    if not _is_number(ts) or not math.isfinite(float(ts)) or float(ts) < 0:
        errors.append("ts must be a finite non-negative number")

    visibility = data.get("visibility")
    if not isinstance(visibility, str) or visibility not in VALID_VISIBILITIES:
        errors.append(f"visibility must be one of {sorted(VALID_VISIBILITIES)}")

    redaction = data.get("redaction")
    if redaction is not None and not isinstance(redaction, dict):
        errors.append("redaction must be None or a dict")

    era = data.get("era")
    if not _is_int(era) or era < 0:
        errors.append("era must be a non-negative integer")

    role = data.get("role")
    if not isinstance(role, str) or role not in VALID_ROLES:
        errors.append(f"role must be one of {sorted(VALID_ROLES)}")

    block = data.get("block")
    if not isinstance(block, dict):
        errors.append("block must be a dict")
    else:
        block_type = block.get("type")
        if not isinstance(block_type, str) or not block_type.strip():
            errors.append("block.type must be a non-empty string")

    meta = data.get("meta")
    if meta is not None and not isinstance(meta, dict):
        errors.append("meta must be None or a dict")

    actor = data.get("actor")
    if actor is not None:
        errors.extend(validate_actor(actor))

    turn = data.get("turn")
    if turn is not None and (not isinstance(turn, str) or not turn.strip()):
        errors.append("turn must be None or a non-empty string")

    lane = data.get("lane")
    if lane is not None and (not isinstance(lane, str) or not lane.strip()):
        errors.append("lane must be None or a non-empty string")

    return errors


def assert_valid_envelope(entry: ManifestEvent | Mapping[str, Any]) -> None:
    """Raise ``ValidationError`` if *entry* fails envelope validation."""
    errors = validate_envelope(entry)
    if errors:
        raise ValidationError("Invalid manifest envelope: " + "; ".join(errors))


def make_envelope(
    *,
    thread: str,
    provider: str,
    block: dict[str, Any],
    id: str | None = None,
    seq: int | None = None,
    parent: str | None = None,
    model: str = "",
    origin: str = "subway",
    ts: float | None = None,
    visibility: str = "shared",
    redaction: dict[str, Any] | None = None,
    era: int = 0,
    role: str = "subway",
    meta: dict[str, Any] | None = None,
    actor: dict[str, Any] | Actor | None = None,
    turn: str | None = None,
    lane: str | None = None,
    pairs: str | None = None,
    hidden: bool = False,
    client_id: str | None = None,
    awaiting_transcript: bool = False,
    validate: bool = True,
) -> ManifestEvent:
    """Construct a ``ManifestEvent`` with defensive copies and optional validation."""
    ev_ts = time.time() if ts is None else (float(ts) if _is_number(ts) else ts)
    entry = ManifestEvent(
        id=generate_event_id() if id is None else id,
        thread=thread,
        seq=seq,
        parent=parent,
        provider=provider,
        model=model,
        origin=origin,
        ts=ev_ts,  # type: ignore[arg-type]
        visibility=visibility,
        redaction=copy.deepcopy(redaction) if isinstance(redaction, dict) else redaction,
        era=era,
        role=role,
        block=copy.deepcopy(block) if isinstance(block, dict) else block,
        meta=copy.deepcopy(meta) if isinstance(meta, dict) else meta,
        actor=copy.deepcopy(actor) if isinstance(actor, (dict, Actor)) else actor,
        turn=turn,
        lane=lane,
        pairs=pairs,
        hidden=bool(hidden),
        client_id=client_id,
        awaiting_transcript=bool(awaiting_transcript),
    )
    if validate:
        assert_valid_envelope(entry)
    return entry


def to_dict(entry: ManifestEvent) -> dict[str, Any]:
    """Serialize a ``ManifestEvent`` to a plain dict with all canonical fields."""
    if not isinstance(entry, ManifestEvent):
        raise TypeError(f"Expected ManifestEvent, got {type(entry).__name__}")
    data: dict[str, Any] = {
        "id": entry.id,
        "thread": entry.thread,
        "seq": entry.seq,
        "parent": entry.parent,
        "provider": entry.provider,
        "model": entry.model,
        "origin": entry.origin,
        "ts": entry.ts,
        "visibility": entry.visibility,
        "redaction": copy.deepcopy(entry.redaction) if entry.redaction is not None else None,
        "era": entry.era,
        "role": entry.role,
        "block": copy.deepcopy(entry.block),
        "meta": copy.deepcopy(entry.meta) if entry.meta is not None else None,
        "actor": _actor_to_dict(entry.actor),
        "turn": entry.turn,
        "lane": entry.lane,
    }
    # Pairing fields are additive metadata: only emit the ones actually set so
    # ordinary envelopes keep the canonical shape (and existing wire tests pass).
    for name in PAIRING_FIELDS:
        value = getattr(entry, name, PAIRING_DEFAULTS[name])
        if value != PAIRING_DEFAULTS[name]:
            data[name] = value
    return data


def from_dict(data: Mapping[str, Any], *, validate: bool = True) -> ManifestEvent:
    """Deserialize a mapping into a ``ManifestEvent``."""
    if not isinstance(data, Mapping):
        raise ValueError(f"Envelope data must be a mapping, got {type(data).__name__}")
    if validate:
        assert_valid_envelope(data)

    raw_ts = data.get("ts", 0.0)
    ts_val: Any = float(raw_ts) if _is_number(raw_ts) else raw_ts

    redaction = data.get("redaction")
    block = data.get("block")
    meta = data.get("meta")
    actor = data.get("actor")

    return ManifestEvent(
        id=data.get("id", ""),
        thread=data.get("thread", ""),
        seq=data.get("seq"),
        parent=data.get("parent"),
        provider=data.get("provider", ""),
        model=data.get("model", ""),
        origin=data.get("origin", "subway"),
        ts=ts_val,
        visibility=data.get("visibility", "shared"),
        redaction=copy.deepcopy(redaction) if isinstance(redaction, dict) else redaction,
        era=data.get("era", 0),
        role=data.get("role", "subway"),
        block=copy.deepcopy(block) if isinstance(block, dict) else ({} if block is None else block),
        meta=copy.deepcopy(meta) if isinstance(meta, dict) else meta,
        actor=copy.deepcopy(actor) if isinstance(actor, (dict, Actor)) else actor,
        turn=data.get("turn"),
        lane=data.get("lane"),
        pairs=data.get("pairs") or None,
        hidden=bool(data.get("hidden", False)),
        client_id=data.get("client_id") or None,
        awaiting_transcript=bool(data.get("awaiting_transcript", False)),
    )


def to_json(entry: ManifestEvent) -> str:
    """Serialize a ``ManifestEvent`` to compact single-line JSON."""
    return json.dumps(to_dict(entry), separators=(",", ":"), ensure_ascii=False)


def from_json(raw: str | bytes, *, validate: bool = True) -> ManifestEvent:
    """Deserialize a JSON string or UTF-8 bytes into a ``ManifestEvent``."""
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Invalid UTF-8 in manifest envelope JSON: {exc}") from exc
    elif isinstance(raw, str):
        text = raw
    else:
        raise ValueError(f"Expected str or bytes, got {type(raw).__name__}")

    if not text.strip():
        raise ValueError("Empty JSON string for manifest envelope")

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON for manifest envelope: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError(f"Manifest envelope JSON must be an object, got {type(parsed).__name__}")

    return from_dict(parsed, validate=validate)
