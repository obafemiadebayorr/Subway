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
        if src in ("kimi", "qwen", "kiro", "vibe"):
            return ([], PLAN_PREFIX, False)  # no native plan flag is documented for these CLIs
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
    elif src in ("opencode", "local"): # local runs the opencode CLI
        if perm == "auto_approve":
            flags = ["--auto"]
    elif src == "cursor":
        if perm == "auto_safe":
            flags = ["--auto-review"] # "Smart Auto": the CLI's own classifier
        elif perm == "auto_approve":
            flags = ["--force"]
    elif src == "codex":
        if perm == "auto_approve":
            flags = ["--dangerously-bypass-approvals-and-sandbox"]
    elif src == "pi":
        if perm == "auto_approve":
            flags = ["--approve"]
    elif src == "copilot":
        if perm == "auto_approve":
            flags = ["--allow-all-tools"]
    elif src == "kimi":
        if perm == "auto_safe":
            flags = ["-y"]  # yolo: ask only when the CLI itself needs to
        elif perm == "auto_approve":
            flags = ["--auto"]  # never ask
    elif src == "qwen":
        if perm == "auto_safe":
            flags = ["--approval-mode", "auto-edit"]  # approve edits, ask for the rest
        elif perm == "auto_approve":
            flags = ["--yolo"]
    elif src == "kiro":
        if perm == "auto_approve":
            flags = ["--trust-all-tools"]
    elif src == "vibe":
        if perm == "auto_approve":
            flags = ["--auto-approve"]
    elif src == "devin":
        if god or perm == "auto_approve":
            # "accept-edits" only covers workspace edits: MCP tools (spin_worker, the subway
            # dispatcher) still ask, and a print-mode turn has nobody to ask, so every worker
            # call came back "user rejected". auto_approve means Subway already answers for the
            # user, so hand Devin the mode that actually auto-approves every tool.
            flags = ["--permission-mode", "dangerous"]
        else:
            # Print mode can't show Devin's approval prompt: its default ("auto") silently denies
            # anything not read-only (WebFetch included) and reports it as "user rejected".
            # "smart" lets a fast model approve the safe actions, which is what auto_safe asks
            # for and the closest headless answer to "ask" (accept-edits prompts on every
            # non-edit action and therefore denies it outright).
            flags = ["--permission-mode", "smart"]

    if god and src in ("claude", "antigravity"):
        flags = list(flags) + [_GOD_FLAG]

    return (flags, "", True)
