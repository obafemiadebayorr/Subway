"""Extract task/reminder intents from Siri manifest events and sync to task board."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Iterable, Mapping

from manifest.envelope import ManifestEvent

try:
    from threads import tasks as thread_tasks
except Exception:  # pragma: no cover - import guard
    thread_tasks = None  # type: ignore[assignment]


_LEADING_SIRI_RE = re.compile(r"^\s*(?:hey\s+siri[,!:.\s-]*|siri[,!:.\s-]*)", re.IGNORECASE)

# (rule_name, pattern) - pattern captures task body in group "task"
_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("remind_me_to", re.compile(r"^\s*remind\s+me\s+to\s+(?P<task>.+)$", re.IGNORECASE | re.DOTALL)),
    ("remind_me_about", re.compile(r"^\s*remind\s+me\s+about\s+(?P<task>.+)$", re.IGNORECASE | re.DOTALL)),
    ("add_a_task_to", re.compile(r"^\s*add\s+a\s+task\s+to\s+(?P<task>.+)$", re.IGNORECASE | re.DOTALL)),
    ("add_task", re.compile(r"^\s*add\s+task\s+(?P<task>.+)$", re.IGNORECASE | re.DOTALL)),
    ("create_a_task", re.compile(r"^\s*create\s+a\s+task\s+(?:to\s+)?(?P<task>.+)$", re.IGNORECASE | re.DOTALL)),
    ("remember_to", re.compile(r"^\s*remember\s+to\s+(?P<task>.+)$", re.IGNORECASE | re.DOTALL)),
    ("dont_let_me_forget_to", re.compile(
        r"^\s*(?:don['’]?t|do\s+not)\s+let\s+me\s+forget\s+to\s+(?P<task>.+)$",
        re.IGNORECASE | re.DOTALL,
    )),
    ("todo", re.compile(r"^\s*to[\s-]?do\s*:\s*(?P<task>.+)$", re.IGNORECASE | re.DOTALL)),
]

# Trailing due hint patterns. Checked against the task body; first match wins.
_DUE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(
        r"(?P<pre>.*?)(?:[,.\s]+)?(?P<due>\b(?:tomorrow|tonight|today)\b)\s*[.!?]*$",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?P<pre>.*?)(?:[,.\s]+)?(?P<due>\b(?:by|on|at)\s+"
        r"(?:[A-Za-z]+(?:\s+[A-Za-z0-9:]+){0,4}|\d{1,2}(?::\d{2})?\s*(?:am|pm)?))\s*[.!?]*$",
        re.IGNORECASE | re.DOTALL,
    ),
]


def _clean_text(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return text.strip()


def _strip_leading_siri(text: str) -> str:
    return _LEADING_SIRI_RE.sub("", text, count=1).strip()


def _extract_due(task: str) -> tuple[str, str]:
    """Return (clean_title, due_str) extracting a trailing due hint if present."""
    raw = task.strip().strip(" .!?")
    for pat in _DUE_PATTERNS:
        m = pat.match(raw)
        if not m:
            continue
        pre = (m.group("pre") or "").strip().strip(" ,.!?")
        due = (m.group("due") or "").strip().strip(" ,.!?")
        if pre and due:
            return pre, due
    return raw.strip().strip(" ,.!?"), ""


def extract_siri_task(text: str) -> dict | None:
    """Extract a task/reminder request from Siri phrasing.

    Returns {"title": clean_title, "due": due_str, "matched_rule": rule_name}
    or None if not a task request or title is empty.
    """
    cleaned = _strip_leading_siri(_clean_text(text))
    if not cleaned:
        return None
    for rule_name, pat in _RULES:
        m = pat.match(cleaned)
        if not m:
            continue
        task_body = (m.group("task") or "").strip()
        title, due = _extract_due(task_body)
        if not title:
            return None
        return {"title": title, "due": due, "matched_rule": rule_name}
    return None


def _event_field(event: dict | ManifestEvent | Any, key: str, default: Any = None) -> Any:
    if isinstance(event, Mapping):
        return event.get(key, default)
    return getattr(event, key, default)


def _event_text(event: dict | ManifestEvent | Any) -> str:
    block = _event_field(event, "block", None)
    if not isinstance(block, Mapping):
        return ""
    if block.get("type") != "text":
        return ""
    text = block.get("text")
    return text if isinstance(text, str) else ""


def _deterministic_task_id(event_id: str) -> str:
    digest = hashlib.sha256(event_id.encode("utf-8")).hexdigest()[:8]
    return f"t_siri_{digest}"


def event_to_task_spec(event: dict | ManifestEvent, *, thread: str = "siri") -> dict | None:
    """Convert a Siri user text event into a thread_tasks.upsert() spec.

    Only acts on provider=="siri" and role=="user" with text block content.
    Returns None for non-matching or corrupt events.
    """
    try:
        provider = _event_field(event, "provider", "")
        role = _event_field(event, "role", "")
        if provider != "siri" or role != "user":
            return None
        text = _event_text(event)
        extracted = extract_siri_task(text)
        if not extracted:
            return None
        event_id = _event_field(event, "id", "")
        if not isinstance(event_id, str) or not event_id.strip():
            return None
        event_id = event_id.strip()
        event_thread = _event_field(event, "thread", "")
        if not isinstance(event_thread, str) or not event_thread.strip():
            event_thread = thread if isinstance(thread, str) and thread.strip() else "siri"
        task_id = _deterministic_task_id(event_id)
        return {
            "id": task_id,
            "title": extracted["title"],
            "thread": event_thread,
            "status": "todo",
            "track": "siri",
            "flags": ["trigger"],
            "due": extracted.get("due", "") or "",
            "detail": f"source=siri thread={event_thread} event_id={event_id}",
        }
    except Exception:
        return None


def sync_siri_events_to_board(
    events: Iterable[dict | ManifestEvent],
    *,
    thread: str = "siri",
) -> list[dict]:
    """Extract Siri task intents from events and upsert into thread_tasks.

    Preserves existing done/dropped status for deterministic task ids so
    replaying Siri history never reopens completed tasks.
    """
    if thread_tasks is None:
        raise RuntimeError("thread_tasks module unavailable")
    out: list[dict] = []
    if events is None:
        return out
    for event in events:
        try:
            spec = event_to_task_spec(event, thread=thread)
            if not spec:
                continue
            # Preserve done/dropped status on replay.
            existing = thread_tasks.get(spec["id"])
            if isinstance(existing, dict) and existing.get("status") in ("done", "dropped"):
                spec = dict(spec)
                spec["status"] = existing["status"]
            stored = thread_tasks.upsert(spec)
            if isinstance(stored, dict):
                out.append(stored)
        except Exception:
            continue
    return out
