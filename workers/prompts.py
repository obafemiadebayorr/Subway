from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import contextvars
import datetime as _dt
import difflib
import glob
import hashlib
import hmac
import http.server
import json
import math
import os
import re
import secrets
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
try:
    import ctypes
except ImportError:
    ctypes = None  # type: ignore[assignment]
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

import terminals
from terminals import native as native_terminals
import threads

try:
    import fcntl
except ImportError:  # Windows: state stays atomic per write, but not serialized across processes.
    fcntl = None  # type: ignore[assignment]

import server as _s

def _job_type(tier: str, role: str = "") -> str:
    r = (role or "").strip().lower()
    return f"{tier}:{r}" if r else tier

def _strip_standing_rules_and_code(prompt: str) -> str:
    text = prompt or ""
    for marker in ("\n\n[SUBWAY MCP]", "\n\nSUBWAY STANDING RULES", "\n\n=== CODE", "\n\nNever read a file over 400 lines whole",
                   "\n\nSubway orchestrator rules", "\n\nMake the edits early"):
        if marker in text:
            text = text.split(marker)[0]
    lead_rule = "Leads: never run shell wait or poll loops; wait with await_worker, or one collect_reports(wait=True) or watch_workers call; never paste large code or logs into your own context."
    if lead_rule in text:
        text = text.replace(lead_rule, "")
    orch_rules = getattr(_s, "_ORCHESTRATOR_RULES", None)
    if orch_rules and orch_rules in text:
        text = text.replace(orch_rules, "")
    edit_rule = getattr(_s, "_EDIT_WORKER_RULE", None)
    if edit_rule and edit_rule in text:
        text = text.replace(edit_rule, "")
    rules = getattr(_s, "_WORKER_STANDING_RULES", None)
    if rules and rules in text:
        text = text.replace(rules, "")
    reading = getattr(_s, "_WORKER_READING_RULE", None)
    if reading and reading in text:
        text = text.replace(reading, "")
    return text.strip()

def _clip_prompt_summary(prompt: str, max_chars: int = 300) -> str:
    cleaned = _strip_standing_rules_and_code(prompt)
    if len(cleaned) <= max_chars:
        return cleaned
    return f"{cleaned[:max_chars]}… ({len(cleaned)} chars)"

def _is_read_only_prompt(prompt: str) -> bool:
    text = (prompt or "").lower()
    return any(p in text for p in ("read-only", "read only", "do not edit", "do not modify"))

def _worker_expected_to_edit(meta: Dict[str, Any]) -> bool:
    role = str(meta.get("role") or "").lower()
    raw_prompt = str(meta.get("prompt") or "")
    prompt = _strip_standing_rules_and_code(raw_prompt)
    if _s._is_read_only_prompt(prompt):
        return False
    capabilities = meta.get("capabilities") or []
    if "subagents" in capabilities:
        return False
    worker_id = meta.get("id")
    if worker_id and any(w.get("parent_id") == worker_id for w in _s._all_workers()):
        return False
    # If capabilities is non-empty and lacks files:write and terminal:full (and mode != god), return False
    if capabilities and "files:write" not in capabilities and "terminal:full" not in capabilities and meta.get("mode") != "god":
        return False
    if ("files:write" not in capabilities and "terminal:full" not in capabilities
            and meta.get("mode") != "god" and meta.get("permission_mode") != "auto_approve"):
        return False
    if re.search(r"review|reviewer|analyst|investigat|diag|audit|research|lead|certif|judge|probe|check|verif|inspect|plan", role):
        if not re.search(r"\b(?:edit|modify)\b", prompt, re.IGNORECASE):
            return False
    return bool(re.search(
        r"\b(?:add|change|create|implement|update|modify|edit|fix|refactor|remove|delete|rename|write|replace|introduce|extend|migrate|convert|build)\b",
        prompt,
        re.IGNORECASE,
    ))


def _format_lessons_block(lessons: List[Any], max_lesson_tokens: int = 250) -> str:
    """Format at most top 3 lessons concisely with a bounded token budget."""
    if not lessons:
        return ""
    char_budget = max_lesson_tokens * 4
    formatted_rules: List[str] = []
    current_len = 0

    for item in lessons[:3]:
        if hasattr(item, "lesson"):
            text = getattr(item, "lesson", "") or ""
            files = getattr(item, "files_touched", []) or []
        elif isinstance(item, dict):
            text = item.get("lesson") or ""
            files = item.get("files_touched") or []
        else:
            text = str(item)
            files = []

        path_label = files[0] if files else "general"
        rule = f"[SUBWAY LESSON: For '{path_label}', {text.strip()}]"
        added_len = len(rule) if not formatted_rules else (len(rule) + 1)
        if current_len + added_len > char_budget:
            # If nothing added yet and this single rule is huge, truncate it to fit
            if not formatted_rules:
                allowed = char_budget - len(f"[SUBWAY LESSON: For '{path_label}', ...]")
                if allowed > 0:
                    truncated = text.strip()[:allowed]
                    rule = f"[SUBWAY LESSON: For '{path_label}', {truncated}...]"
                    formatted_rules.append(rule)
            break
        formatted_rules.append(rule)
        current_len += added_len

    return "\n".join(formatted_rules)


def assemble_self_healing_prompt(
    base_prompt: str,
    failure: Optional[Any],
    lessons: List[Any],
    code_packets: List[str],
    max_lesson_tokens: int = 250,
) -> str:
    """Combine self-healing failure context, bounded lessons, code packets, and base prompt."""
    sections: List[str] = []

    lessons_block = _format_lessons_block(lessons, max_lesson_tokens=max_lesson_tokens)
    if lessons_block:
        sections.append(lessons_block)

    if failure:
        if hasattr(failure, "failure_class"):
            f_class = getattr(failure, "failure_class", "") or "UNKNOWN_ERROR"
            s_action = getattr(failure, "suggested_action", "") or "inspect_logs"
            summary = getattr(failure, "summary", "") or ""
        elif isinstance(failure, dict):
            f_class = failure.get("failure_class") or "UNKNOWN_ERROR"
            s_action = failure.get("suggested_action") or "inspect_logs"
            summary = failure.get("summary") or ""
        else:
            f_class = str(failure)
            s_action = "inspect_logs"
            summary = ""

        # Take first line of summary, avoiding raw stack dumps
        summary_line = summary.splitlines()[0].strip() if summary else ""
        fail_lines = [
            f"[SELF-HEALING GUIDANCE: Prior attempt failed with {f_class} (suggested action: {s_action}).]"
        ]
        if summary_line:
            fail_lines.append(f"Summary: {summary_line}")
        sections.append("\n".join(fail_lines))

    if code_packets:
        sections.append("Target code packets: " + ", ".join(code_packets))

    if base_prompt:
        sections.append(base_prompt)

    return "\n\n".join(sections)


def inject_lessons_into_prompt(
    prompt: str,
    task_kind: str = "coding",
    files: Optional[List[str]] = None,
    limit: int = 3,
    max_lesson_tokens: int = 250,
) -> str:
    """Prepend bounded lessons into prompt safely without duplication."""
    if not prompt or "[SUBWAY LESSON:" in prompt:
        return prompt or ""
    try:
        from worker_supervision import lessons as _ws_lessons
        matched = _ws_lessons.query_relevant_lessons(task_kind, files or [], limit=limit)
        if matched:
            block = _format_lessons_block(matched, max_lesson_tokens=max_lesson_tokens)
            if block:
                return f"{prompt}\n\n{block}"  # after the brief: IDEs title the chat from its first line
    except Exception:
        pass
    return prompt


def prepare_worker_brief(
    prompt: str,
    task_kind: str = "coding",
    files: Optional[List[str]] = None,
    limit: int = 3,
    max_lesson_tokens: int = 250,
) -> str:
    """Helper to prepare worker prompt with lessons injected."""
    return inject_lessons_into_prompt(
        prompt, task_kind=task_kind, files=files, limit=limit, max_lesson_tokens=max_lesson_tokens
    )


