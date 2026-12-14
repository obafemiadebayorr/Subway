"""Senders that are Subway itself, not a chat.

schedules.py sends run results as "scheduler"; thread digests and worker events come from
"subway"; compaction and composer notices from "subway-compaction" / "subway-composer".
Mail from them has no chat behind it: it needs no reply and must not ask for one.
"""
SYSTEM_SENDERS = frozenset({"scheduler", "subway", "subway-compaction", "subway-composer"})


def is_system_sender(sender: str) -> bool:
    return str(sender or "").strip().lower() in SYSTEM_SENDERS
