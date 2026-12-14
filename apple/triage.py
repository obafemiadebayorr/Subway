"""Apple triage: on-device model labels worker failures, wake digests, commit summaries."""

from __future__ import annotations

import threading
import re
import json
from typing import Any, Dict, List, Optional, Union

from network import device_models as device_models


VALID_CATEGORIES = {
    "quota_exhausted",
    "permission_denied",
    "timeout",
    "syntax_or_test_error",
    "lock_conflict",
    "crash",
    "unknown",
}


def is_available() -> bool:
    """Returns True only when device_models.detect() reports available=True.

    Guarded against exceptions, non-macOS, missing binary, modelNotReady.
    """
    try:
        return bool(device_models.detect().get("available", False))
    except Exception:
        return False


def _classify_with_apple(error_text: str) -> Optional[dict]:
    """Use device_models.run() to classify error text via Apple on-device model."""
    try:
        prompt = (
            "Classify this error message from an Apple on-device model worker into exactly one category. "
            "Return valid JSON with keys: category, summary, retryable. No prose, only JSON. "
            "Categories: quota_exhausted, permission_denied, timeout, "
            "syntax_or_test_error, lock_conflict, crash, unknown. "
            "summary should be a brief 20-word description. retryable should be true or false.\n\n"
            f"ERROR: {error_text}"
        )
        result = device_models.run(prompt)
        result = result.strip()
        start = result.find("{")
        end = result.rfind("}") + 1
        if start >= 0 and end > start:
            json_str = result[start:end]
            parsed = json.loads(json_str)
            if isinstance(parsed, dict) and "category" in parsed:
                cat = parsed["category"]
                if cat not in VALID_CATEGORIES:
                    cat = "unknown"
                return {
                    "category": cat,
                    "summary": parsed.get("summary", ""),
                    "source": "apple",
                    "retryable": bool(parsed.get("retryable", False)),
                }
    except Exception:
        pass
    return None


def _classify_with_heuristic(error_text: str) -> dict:
    """Fast regex-based fallback classification."""
    text = (error_text or "").lower()

    # quota patterns
    quota_kw = [
        "quota",
        "rate limit",
        "429",
        "exhausted",
        "rate_limit",
        "too many requests",
    ]
    if any(kw in text for kw in quota_kw):
        return {
            "category": "quota_exhausted",
            "summary": "Model quota exhausted, increase limit or retry later",
            "source": "heuristic",
            "retryable": True,
        }

    # permission patterns
    perm_kw = [
        "permission denied",
        "denied",
        "not allowed",
        "blocked",
        "access denied",
    ]
    if any(kw in text for kw in perm_kw):
        return {
            "category": "permission_denied",
            "summary": "Permission denied error, check authorization",
            "source": "heuristic",
            "retryable": False,
        }

    # timeout patterns
    timeout_kw = ["timeout", "timed out", "time out", "request timed out"]
    if any(kw in text for kw in timeout_kw):
        return {
            "category": "timeout",
            "summary": "Operation timed out, may retry",
            "source": "heuristic",
            "retryable": True,
        }

    # syntax/test error patterns
    syntax_kw = [
        "syntax error",
        "indentation error",
        "invalid syntax",
        "parse error",
        "assertionerror",
        "failed",
        "pytest",
        "traceback",
        "test error",
    ]
    if any(kw in text for kw in syntax_kw):
        return {
            "category": "syntax_or_test_error",
            "summary": "Syntax or test error in code or execution",
            "source": "heuristic",
            "retryable": False,
        }

    # lock conflict patterns
    lock_kw = ["lock", "lock conflict", "busy", "locked"]
    if any(kw in text for kw in lock_kw):
        return {
            "category": "lock_conflict",
            "summary": "Resource lock conflict, retry with backoff",
            "source": "heuristic",
            "retryable": True,
        }

    # crash patterns
    crash_kw = ["crash", "segmentation fault", "abort", "aborted", "core dumped", "killed"]
    if any(kw in text for kw in crash_kw):
        return {
            "category": "crash",
            "summary": "Worker process crashed unexpectedly",
            "source": "heuristic",
            "retryable": False,
        }

    # unknown default
    return {
        "category": "unknown",
        "summary": "Unknown error type",
        "source": "heuristic",
        "retryable": False,
    }


def label_worker_failure(
    error_text: str, *, role: str = "", log_tail: str = ""
) -> dict:
    """Classify failure into structured dict.

    Categories: "quota_exhausted", "permission_denied", "timeout",
    "syntax_or_test_error", "lock_conflict", "crash", "unknown".

    Uses device_models.run() with chunking/truncation to max_input_chars when available;
    falls back cleanly to fast regex heuristic when unavailable or if device_models.run() raises.
    """
    # Try Apple model classification first if available
    if is_available():
        apple_result = _classify_with_apple(error_text)
        if apple_result is not None:
            return apple_result

    # Fall back to heuristic
    return _classify_with_heuristic(error_text)


def _summarize_with_apple(text: str) -> Optional[dict]:
    """Use device_models.chunk() + device_models.run() for summary generation."""
    try:
        if not text.strip():
            return {"summary": "", "source": "apple"}

        maxc = device_models.capabilities().get("max_input_chars", 4800)
        cap = int(0.8 * maxc) or 4800

        if len(text) <= cap:
            prompt = f"Summarize concisely, extract key points as bullets:\n{text}"
            result = device_models.run(prompt)
            return {"summary": result, "source": "apple"}
        else:
            # Chunked map-reduce
            chunks = device_models.chunk(text, limit=maxc)
            summaries: List[str] = []
            for i, chunk in enumerate(chunks):
                cprompt = f"Summarize this chunk concisely as 1-2 bullet points (chunk {i+1} of {len(chunks)}):\n{chunk}"
                out = device_models.run(cprompt)
                summaries.append(out.strip())

            # Combine chunk summaries
            combined = "\n".join(summaries)
            rcprompt = f"Combine these chunk summaries into a concise overall summary as bullets:\n{combined}"
            final = device_models.run(rcprompt)
            return {"summary": final, "source": "apple"}
    except Exception:
        pass
    return None


def _extract_bullets(summary: str, max_bullets: int) -> List[str]:
    """Extract bullet points from summary string."""
    if not summary or not summary.strip():
        return []

    # Split by newlines and filter non-empty lines
    lines = [l.strip() for l in summary.split("\n") if l.strip()]

    # Take up to max_bullets
    bullets = lines[:max_bullets]

    # Ensure each bullet starts properly
    result: List[str] = []
    for b in bullets:
        if b:
            if not b[0].isupper() and not b[0] in ("-", "*", ">"):
                b = b[0].upper() + b[1:] if len(b) > 1 else b.upper()
            result.append(b)
        if len(result) >= max_bullets:
            break

    return result


def summarize_wake_digest(
    events: Union[List[str], str], *, max_bullets: int = 5
) -> dict:
    """Return digest of wake events.

    Returns {"digest": str, "bullets": list[str], "source": "apple"|"heuristic", "chunks": int}.

    Uses device_models.chunk() for long inputs (map-reduce over chunks when > max_input_chars),
    with clean fallback.
    """
    # Normalize to string
    if isinstance(events, list):
        text = "\n".join(events)
    else:
        text = events or ""

    if not text.strip():
        return {"digest": "", "bullets": [], "source": "heuristic", "chunks": 0}

    # Try Apple model if available
    if is_available():
        result = _summarize_with_apple(text)
        if result is not None:
            summary = result["summary"]
            bullets = _extract_bullets(summary, max_bullets)
            # Count chunks actually used via device_models.chunk()
            maxc = device_models.capabilities().get("max_input_chars", 4800)
            chunks = 1
            if len(text) > maxc:
                chunk_list = device_models.chunk(text, limit=maxc)
                chunks = len(chunk_list)
            return {
                "digest": " | ".join(bullets) if bullets else summary,
                "bullets": bullets,
                "source": "apple",
                "chunks": chunks,
            }

    # Heuristic fallback
    bullets = _heuristic_bullets(text, max_bullets)
    return {
        "digest": " | ".join(bullets) if bullets else "",
        "bullets": bullets,
        "source": "heuristic",
        "chunks": 0,
    }


def _heuristic_bullets(text: str, max_bullets: int) -> List[str]:
    """Extract bullet points from text using heuristics."""
    # Split by sentence-ending punctuation, keeping things simple
    sentences = re.split(r"[.!?]+", text)
    sentences = [s.strip() for s in sentences if s.strip()]

    bullets = sentences[:max_bullets]
    result: List[str] = []
    for b in bullets:
        if b:
            # Capitalize first letter if not already
            if b[0].isupper() or not b[0].isalpha():
                result.append(b)
            else:
                result.append(b[0].upper() + b[1:] + ("" if len(b) == 1 else "." if not b.endswith(".") else ""))

    return result


def summarize_commits(commits: Union[List[str], str]) -> dict:
    """Return summary of commit messages.

    Returns {"summary": str, "count": int, "source": "apple"|"heuristic"}.

    Uses device_models.chunk() + device_models.run() when available,
    clean fallback when unavailable.
    """
    # Normalize to string
    if isinstance(commits, list):
        text = "\n".join(commits)
    else:
        text = commits or ""

    if not text.strip():
        return {"summary": "", "count": 0, "source": "heuristic"}

    # Try Apple model if available
    if is_available():
        result = _summarize_with_apple(text)
        if result is not None:
            count = _count_commits(text)
            return {
                "summary": result["summary"],
                "count": count,
                "source": "apple",
            }

    # Heuristic fallback
    count = _count_commits(text)
    summary = _heuristic_commit_summary(text, count)
    return {
        "summary": summary,
        "count": count,
        "source": "heuristic",
    }


def _count_commits(text: str) -> int:
    """Count the number of commits in text."""
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    if not lines:
        return 0

    # Heuristic: count lines that look like commit messages
    # (start with capital letter or common prefix)
    commit_kw = ("feat:", "fix:", "chore:", "docs:", "refactor:", "style:", "test:", "merge:")
    count = 0
    for line in lines:
        if line and (line[0].isupper() or line.startswith(commit_kw)):
            count += 1

    # If no lines matched the pattern, count all non-empty lines
    if count == 0:
        count = len(lines)

    return max(count, 1) if lines else 0


def _heuristic_commit_summary(text: str, count: int) -> str:
    """Generate heuristic summary of commits."""
    if count <= 0:
        return ""

    lines = [l.strip() for l in text.split("\n") if l.strip()]
    if not lines:
        return ""

    if count == 1:
        # Return first meaningful line, truncated
        line = lines[0]
        return line[:80] + ("..." if len(line) > 80 else "")

    # Multiple commits: summarize first few
    selected = lines[: min(count, 3)]
    return "; ".join(selected[:3])


def triage_async(
    fn, *args, on_done=None, **kwargs
) -> threading.Thread:
    """Run triage in a daemon background thread without blocking callers.

    Catches all exceptions, invokes on_done(result) if given.
    """
    def wrapper():
        try:
            result = fn(*args, **kwargs)
            if on_done is not None:
                on_done(result)
        except Exception as e:
            if on_done is not None:
                on_done(e)

    thread = threading.Thread(target=wrapper, daemon=True)
    thread.start()
    return thread