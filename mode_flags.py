"""Native provider CLI flags for Subway layered permission and work modes."""
from __future__ import annotations

from typing import List, Tuple

PLAN_PREFIX = "Plan only: do not edit files; write the plan as your reply.\n\n"

_GOD_FLAG = "--dangerously-skip-permissions"


def native_flags(
    source: str,
    permission_mode: str,
    work_mode: str,
    god_mode: bool,
) -> Tuple[List[str], str, bool]:
    """Return (flags, text_prefix, native) for a provider's headless CLI invocation.

    work_mode: 'plan' | 'explore' | 'build' (explore acts like plan when no distinct explore exists).
    permission_mode: 'ask' | 'auto_safe' | 'auto_approve'.
    """
    src = str(source or "").strip().lower()
    perm = str(permission_mode or "ask").strip().lower() or "ask"
    wmode = str(work_mode or "build").strip().lower() or "build"
    god = bool(god_mode)
    is_plan = wmode in ("plan", "explore")

    if is_plan:
        if src == "claude":
            return (["--permission-mode", "plan"], "", True)
        if src == "antigravity":
            return (["--mode", "plan"], "", True)
        if src == "opencode":
            return (["--agent", "plan"], "", True)
        if src == "pi":
            return (["--no-tools"], PLAN_PREFIX, True)
        if src == "copilot":
            return (["--allow-tool=read", "--no-ask-user"], "", True)
        return ([], PLAN_PREFIX, False)

    # build (or any non-plan/explore work_mode)
    flags: List[str] = []
    if src == "claude":
        flags = []
    elif src == "antigravity":
        if perm == "auto_safe":
            flags = ["--mode", "accept-edits"]
        elif perm == "auto_approve":
            flags = ["--mode", "auto"]
    elif src == "opencode":
        if perm == "auto_approve":
            flags = ["--auto"]
    elif src == "pi":
        if perm == "auto_approve":
            flags = ["--approve"]
    elif src == "copilot":
        if perm == "auto_approve":
            flags = ["--allow-all-tools"]
    elif src == "devin":
        if god:
            flags = ["--permission-mode", "dangerous"]
        elif perm in ("auto_safe", "auto_approve"):
            flags = ["--permission-mode", "accept-edits"]
        else:
            # Print mode can't show Devin's approval prompt: its default ("auto") silently denies
            # anything not read-only (WebFetch included) and reports it as "user rejected". "smart"
            # lets a fast model approve the safe actions, so "ask" doesn't become "always no".
            flags = ["--permission-mode", "smart"]

    if god and src in ("claude", "antigravity"):
        flags = list(flags) + [_GOD_FLAG]

    return (flags, "", True)
