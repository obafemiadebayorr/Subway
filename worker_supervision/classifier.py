from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Any, Dict, Optional, Tuple


FAILURE_CLASSES: Tuple[str, ...] = (
    "SANDBOX_VIOLATION",
    "PROVIDER_UNAVAILABLE",
    "EXHAUSTED_QUOTA",
    "STALL_TIMEOUT",
    "NO_EDIT_CAP",
    "CONTEXT_OVERFLOW",
    "TEST_REGRESSION",
    "UNKNOWN_ERROR",
)

SUGGESTED_ACTIONS: Dict[str, str] = {
    "EXHAUSTED_QUOTA": "reroute_model",
    "STALL_TIMEOUT": "reroute_model",
    "NO_EDIT_CAP": "rebrief_packets",
    "SANDBOX_VIOLATION": "escalate_sandbox",
    "PROVIDER_UNAVAILABLE": "reroute_provider",
    "TEST_REGRESSION": "fix_tests",
    "CONTEXT_OVERFLOW": "reduce_scope",
    "UNKNOWN_ERROR": "inspect_logs",
}


@dataclass
class FailureClassification:
    failure_class: str
    confidence: float
    summary: str
    root_cause_detail: str
    suggested_action: str
    metadata: Dict[str, Any] = field(default_factory=dict)


def classify_to_dict(c: FailureClassification) -> Dict[str, Any]:
    """Serialize a FailureClassification to a plain dict for JSON persistence."""
    return asdict(c)


def _safe_dict(val: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return val if isinstance(val, dict) else {}


def _combined_text(meta: Dict[str, Any], res: Dict[str, Any], log_text: str) -> str:
    parts = []
    for src in (res, meta):
        for k in (
            "reason",
            "stop_reason",
            "error",
            "quota_error",
            "quota_result",
            "stall",
            "status",
            "stderr",
            "stdout",
            "message",
            "detail",
        ):
            v = src.get(k)
            if v is not None and not isinstance(v, bool):
                parts.append(str(v))
    if log_text:
        parts.append(str(log_text))
    return "\n".join(parts)


_SANDBOX_PATTERNS = (
    re.compile(r"\[SANDBOX\]", re.IGNORECASE),
    re.compile(r"\bsandbox_blocked\b", re.IGNORECASE),
    re.compile(r"\bsandbox[\s_-]*(?:violation|denied|denial|block)\b", re.IGNORECASE),
    re.compile(r"outside\s+worktree\s+denied", re.IGNORECASE),
    re.compile(r"blocked\s+outside\s+worktree", re.IGNORECASE),
    re.compile(r"operation\s+not\s+permitted", re.IGNORECASE),
    re.compile(r"network\s+policy", re.IGNORECASE),
    re.compile(r"unapproved\s+(?:network|domain)", re.IGNORECASE),
    re.compile(r"domain\s+block(?:ed)?", re.IGNORECASE),
)

_PROVIDER_PATTERNS = (
    re.compile(r"\bENOENT\b"),
    re.compile(r"\bECONNREFUSED\b"),
    re.compile(r"connection\s+refused", re.IGNORECASE),
    re.compile(r"provider\s+unavailable", re.IGNORECASE),
    re.compile(r"no\s+api\s+key\s+found", re.IGNORECASE),
    re.compile(r"binary\s+not\s+found", re.IGNORECASE),
    re.compile(r"executable\s+(?:not\s+found|missing)", re.IGNORECASE),
    re.compile(r"cli\s+(?:not\s+found|missing)", re.IGNORECASE),
    re.compile(r"command\s+not\s+found", re.IGNORECASE),
    re.compile(r"no\s+such\s+file\s+or\s+directory.*(?:claude|opencode|agy|antigravity|copilot|pi)\b", re.IGNORECASE),
    re.compile(r"backend\s+server\s+unreachable", re.IGNORECASE),
    re.compile(r"server\s+unreachable", re.IGNORECASE),
)

_QUOTA_PATTERNS = (
    re.compile(r"\bHTTP\s*429\b", re.IGNORECASE),
    re.compile(r"\bstatus(?:\s+code)?\s*[:=]?\s*429\b", re.IGNORECASE),
    re.compile(r"\b429\s+Too\s+Many\s+Requests\b", re.IGNORECASE),
    re.compile(r"\brate[\s_-]*limit(?:ed|s)?\b", re.IGNORECASE),
    re.compile(r"\bquota_error\b", re.IGNORECASE),
    re.compile(r"\bquota_result\b", re.IGNORECASE),
    re.compile(r"\bquota\s+exceeded\b", re.IGNORECASE),
    re.compile(r"\bresource[\s_-]*exhausted\b", re.IGNORECASE),
    re.compile(r"\bexhausted\b", re.IGNORECASE),
    re.compile(r"insufficient\s+credit", re.IGNORECASE),
    re.compile(r"\btheos_insufficient\b", re.IGNORECASE),
    re.compile(r"\btheos_exhausted\b", re.IGNORECASE),
    re.compile(r"billing\s+hard\s+limit", re.IGNORECASE),
)

_STALL_PATTERNS = (
    re.compile(r"\bstall[\s_-]*timeout\b", re.IGNORECASE),
    re.compile(r"stopped\s+after\s+the\s+.*?\s*timeout", re.IGNORECASE),
    re.compile(r"\bhandshake_stalled\b", re.IGNORECASE),
    re.compile(r"\bworker\s+stalled\b", re.IGNORECASE),
    re.compile(r"\binactivity\s+timeout\b", re.IGNORECASE),
    re.compile(r"\btimed_out\b", re.IGNORECASE),
)

_NO_EDIT_PATTERNS = (
    re.compile(r"\bno_edit_stopped\b", re.IGNORECASE),
    re.compile(r"\bno_edit_limit\b", re.IGNORECASE),
    re.compile(r"\bno[\s_-]*edit\s+guard\b", re.IGNORECASE),
    re.compile(r"\bno_edit_tool_calls\b", re.IGNORECASE),
    re.compile(r"\bno\s+edits\b", re.IGNORECASE),
    re.compile(r"stopped\s+without\s+edits", re.IGNORECASE),
    re.compile(r"without\s+making\s+any\s+edits", re.IGNORECASE),
)

_CONTEXT_PATTERNS = (
    re.compile(r"context\s+length", re.IGNORECASE),
    re.compile(r"context\s+window", re.IGNORECASE),
    re.compile(r"maximum\s+context", re.IGNORECASE),
    re.compile(r"prompt\s+is\s+too\s+long", re.IGNORECASE),
    re.compile(r"\btoken\s+limit\b", re.IGNORECASE),
    re.compile(r"\bbudget_stopped\b", re.IGNORECASE),
    re.compile(r"\bbudget\s+exhausted\b", re.IGNORECASE),
    re.compile(r"\[cap\]\s+spent\b", re.IGNORECASE),
    re.compile(r"exceed(?:ed|ing)\s+(?:token\s+)?cap", re.IGNORECASE),
)

_TEST_PATTERNS = (
    re.compile(r"\bfalsifier\b", re.IGNORECASE),
    re.compile(r"\btest_guard\b", re.IGNORECASE),
    re.compile(r"FAILED\s+\S+::\S+"),
    re.compile(r"FAILED\s+"),
    re.compile(r"\bAssertionError\b"),
    re.compile(r"\bpytest\b.*(?:failed|error|exit\s+code\s+[1-9])", re.IGNORECASE),
    re.compile(r"\btests?\s+failed\b", re.IGNORECASE),
    re.compile(r"\btest\s+regression\b", re.IGNORECASE),
)


def _match_sandbox_denial(meta: Dict[str, Any], res: Dict[str, Any], text: str) -> Optional[Tuple[float, str, str]]:
    if meta.get("sandbox_blocked") or res.get("sandbox_blocked") or meta.get("sandbox_violation") or res.get("sandbox_violation"):
        detail = str(res.get("reason") or res.get("stop_reason") or meta.get("reason") or "sandbox_blocked flag set")
        return (0.98, "Worker blocked by sandbox policy", detail)
    for pat in _SANDBOX_PATTERNS:
        m = pat.search(text)
        if m:
            return (0.95, "Worker blocked by sandbox or network policy", f"Matched sandbox pattern: {m.group(0)}")
    return None


def _match_provider_unavailable(meta: Dict[str, Any], res: Dict[str, Any], text: str) -> Optional[Tuple[float, str, str]]:
    exit_code = res.get("exit_code") if res.get("exit_code") is not None else meta.get("exit_code")
    if exit_code == 127:
        return (0.98, "Provider CLI executable not found (exit code 127)", "Process exited with code 127")
    if res.get("provider_unavailable") or meta.get("provider_unavailable"):
        return (0.97, "Provider marked unavailable", "provider_unavailable flag set")
    for pat in _PROVIDER_PATTERNS:
        m = pat.search(text)
        if m:
            return (0.93, "Provider CLI or backend unavailable", f"Matched provider unavailability pattern: {m.group(0)}")
    return None


def _match_quota_exhaustion(meta: Dict[str, Any], res: Dict[str, Any], text: str) -> Optional[Tuple[float, str, str]]:
    for src in (res, meta):
        if src.get("quota_error") or src.get("quota_result") or src.get("quota_exhausted"):
            val = src.get("quota_error") or src.get("quota_result") or "quota_exhausted"
            return (0.98, "Provider quota or rate limit exhausted", f"Quota signal: {val}")
    # Avoid matching "budget exhausted" which belongs to CONTEXT_OVERFLOW unless accompanied by explicit quota/rate/429/theos
    cleaned = re.sub(r"\bbudget\s+exhausted\b", "", text, flags=re.IGNORECASE)
    for pat in _QUOTA_PATTERNS:
        m = pat.search(cleaned)
        if m:
            return (0.94, "Provider quota or rate limit exhausted", f"Matched quota pattern: {m.group(0)}")
    return None


def _match_stall_timeout(meta: Dict[str, Any], res: Dict[str, Any], text: str) -> Optional[Tuple[float, str, str]]:
    status = str(res.get("status") or meta.get("status") or "").lower()
    if status == "timed_out":
        return (0.98, "Worker timed out or stalled", "Worker status is timed_out")
    for src in (res, meta):
        if src.get("stalled") or src.get("stall") or src.get("handshake_stalled"):
            detail = src.get("stall") or src.get("reason") or src.get("stop_reason") or "stalled flag set"
            return (0.97, "Worker stalled during execution", f"Stall indicator: {detail}")
    for pat in _STALL_PATTERNS:
        m = pat.search(text)
        if m:
            return (0.92, "Worker stalled or hit inactivity timeout", f"Matched stall pattern: {m.group(0)}")
    return None


def _match_no_edit_cap(meta: Dict[str, Any], res: Dict[str, Any], text: str) -> Optional[Tuple[float, str, str]]:
    for src in (res, meta):
        if src.get("no_edit_stopped") or src.get("no_edit_limit_hit"):
            detail = src.get("stop_reason") or src.get("reason") or "no_edit_stopped flag set"
            return (0.98, "Worker stopped by no-edit tool call cap", str(detail))
    for pat in _NO_EDIT_PATTERNS:
        m = pat.search(text)
        if m:
            return (0.93, "Worker exceeded tool call limit without making edits", f"Matched no-edit pattern: {m.group(0)}")
    return None


def _match_context_overflow(meta: Dict[str, Any], res: Dict[str, Any], text: str) -> Optional[Tuple[float, str, str]]:
    status = str(res.get("status") or meta.get("status") or "").lower()
    if status == "budget_stopped":
        return (0.97, "Worker stopped due to token/context budget limit", "Worker status is budget_stopped")
    for src in (res, meta):
        if src.get("budget_stopped") or src.get("context_overflow"):
            return (0.96, "Worker exceeded context or token budget", "budget_stopped/context_overflow flag set")
    for pat in _CONTEXT_PATTERNS:
        m = pat.search(text)
        if m:
            return (0.91, "Worker exceeded context window or token budget cap", f"Matched context/budget pattern: {m.group(0)}")
    return None


def _match_test_regression(meta: Dict[str, Any], res: Dict[str, Any], text: str) -> Optional[Tuple[float, str, str]]:
    for src in (res, meta):
        if src.get("test_regression") or src.get("falsifier_failed") or src.get("test_guard_failed"):
            return (0.96, "Worker failed verification or falsifier tests", "Test regression flag set")
    for pat in _TEST_PATTERNS:
        m = pat.search(text)
        if m:
            return (0.90, "Verification test failure or falsifier regression", f"Matched test failure pattern: {m.group(0)}")
    return None


def classify_worker_failure(
    worker_meta: Optional[Dict[str, Any]],
    run_result: Optional[Dict[str, Any]],
    log_text: str = "",
) -> FailureClassification:
    """Deterministically classify a worker failure across the 7 taxonomy classes + UNKNOWN_ERROR fallback."""
    meta = _safe_dict(worker_meta)
    res = _safe_dict(run_result)
    safe_log = str(log_text or "")
    text = _combined_text(meta, res, safe_log)

    common_meta: Dict[str, Any] = {
        "worker_id": res.get("worker_id") or meta.get("worker_id") or meta.get("id"),
        "provider": res.get("provider") or meta.get("provider"),
        "model": res.get("model") or meta.get("model"),
        "status": res.get("status") or meta.get("status"),
        "exit_code": res.get("exit_code") if res.get("exit_code") is not None else meta.get("exit_code"),
    }

    matchers = (
        ("SANDBOX_VIOLATION", _match_sandbox_denial),
        ("PROVIDER_UNAVAILABLE", _match_provider_unavailable),
        ("EXHAUSTED_QUOTA", _match_quota_exhaustion),
        ("STALL_TIMEOUT", _match_stall_timeout),
        ("NO_EDIT_CAP", _match_no_edit_cap),
        ("CONTEXT_OVERFLOW", _match_context_overflow),
        ("TEST_REGRESSION", _match_test_regression),
    )

    for failure_class, matcher in matchers:
        matched = matcher(meta, res, text)
        if matched is not None:
            confidence, summary, detail = matched
            return FailureClassification(
                failure_class=failure_class,
                confidence=confidence,
                summary=summary,
                root_cause_detail=detail,
                suggested_action=SUGGESTED_ACTIONS[failure_class],
                metadata=dict(common_meta),
            )

    fallback_detail = (
        str(res.get("error") or res.get("reason") or res.get("stop_reason") or meta.get("error") or meta.get("reason") or safe_log.strip() or "No matching failure signature found")
    )[:300]
    return FailureClassification(
        failure_class="UNKNOWN_ERROR",
        confidence=0.30,
        summary="Unclassified worker failure",
        root_cause_detail=fallback_detail,
        suggested_action=SUGGESTED_ACTIONS["UNKNOWN_ERROR"],
        metadata=dict(common_meta),
    )
