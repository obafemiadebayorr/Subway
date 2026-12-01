"""Native forks at any turn, one module per provider.

Each provider module (forks_store/<provider>.py) exposes

    fork_at(session_id: str, cut_ts: float, role: str, text: str, chat: dict) -> str

It copies that provider's own stored session up to and including the HUD row (cut_ts is the
row's exchange time, role/text identify the row) into a NEW session in the same store, and
returns the new session id, ready for the provider's ordinary headless resume
(provider_lines._build_headless_cmd with new_session=False). The original is never touched.
It returns "" when the row can't be placed or the store is unknown; the caller then falls back
to a transplant. No module here may write outside its own provider's store.
"""

from __future__ import annotations

import importlib
from typing import Any, Callable, Dict, Optional


# Other names chats and aliases use for a provider whose store module has its own name.
ALIASES: Dict[str, str] = {"agy": "antigravity", "gemini": "antigravity", "deep": "pi", "deepai": "pi"}


def canon(provider: str) -> str:
    """The provider name the fork stores and launchers know (agy -> antigravity, deepai -> pi)."""
    p = str(provider or "").strip().lower()
    return ALIASES.get(p, p)


def fork_fn(provider: str) -> Optional[Callable[..., str]]:
    name = "".join(ch for ch in canon(provider) if ch.isalnum() or ch == "_")
    if not name:
        return None
    try:
        mod = importlib.import_module(f"forks_store.{name}")
    except ImportError:
        return None
    fn = getattr(mod, "fork_at", None)
    return fn if callable(fn) else None


def fork_at(provider: str, session_id: str, cut_ts: float, role: str = "assistant", text: str = "",
            chat: Optional[Dict[str, Any]] = None) -> str:
    fn = fork_fn(provider)
    if fn is None:
        return ""
    try:
        return str(fn(session_id, float(cut_ts), role, text, dict(chat or {})) or "")
    except Exception:
        return ""
