from __future__ import annotations

import os
from typing import Any, Dict

import server

from worker_supervision import decisions
from worker_supervision.classifier import classify_to_dict, classify_worker_failure
from worker_supervision.code_items import resolve_target_code_packets
from worker_supervision.lessons import query_relevant_lessons
from worker_supervision.supervise import brief_paths
from workers.prompts import assemble_self_healing_prompt

SUGGEST: Dict[str, str] = {
    "EXHAUSTED_QUOTA": "Reroute to fallback provider/model.",
    "STALL_TIMEOUT": "Demote model; retry with higher stall timeout or different provider.",
    "NO_EDIT_CAP": "Rebrief with exact AST code packets (code=[...]) to restrict search.",
    "SANDBOX_VIOLATION": "Requires privilege elevation or sandbox domain allowlist.",
    "PROVIDER_UNAVAILABLE": "Provider unavailable; reroute to local or alternative CLI.",
    "TEST_REGRESSION": "Inspect diff; pass error log to worker as focused fix task.",
    "CONTEXT_OVERFLOW": "Compact brief; strip non-essential file contents.",
    "UNKNOWN_ERROR": "Inspect failure logs and rebrief with a tighter scope.",
}

DECISION_OPTIONS = ["retry_with_context", "reroute_model", "escalate"]

RULES: Dict[str, str] = {
    "EXHAUSTED_QUOTA": "reroute_model",
    "PROVIDER_UNAVAILABLE": "reroute_model",
    "STALL_TIMEOUT": "reroute_model",
    "TEST_REGRESSION": "retry_with_context",
    "NO_EDIT_CAP": "retry_with_context",
    "UNKNOWN_ERROR": "retry_with_context",
    "CONTEXT_OVERFLOW": "retry_with_context",
    "SANDBOX_VIOLATION": "escalate",
}

_UPGRADE_TO_PRO_TEXT = "upgrade to pro"


def _read_log_tail(meta: Dict[str, Any], lines: int = 60, max_chars: int = 4000) -> str:
    try:
        tail = str(server._log_tail(meta.get("log_file"), lines) or "")
    except Exception:
        tail = ""
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


def handle_worker_post_mortem(worker_id: str, meta: Dict[str, Any], result: Dict[str, Any], cfg: Dict[str, Any] | None = None) -> Dict[str, Any]:
    cfg = cfg if cfg is not None else (server._load_json("config.json") or {})
    mode = str(cfg.get("worker_self_improve", "auto") or "auto").strip().lower()  # unset keeps the old doctor behaviour
    meta = meta if isinstance(meta, dict) else {}
    result = result if isinstance(result, dict) else {}

    log_tail = _read_log_tail(meta, 60, 4000)
    c = classify_worker_failure(meta, result, log_tail)
    d = classify_to_dict(c)
    cls = str(d.get("failure_class") or "UNKNOWN_ERROR")
    if _UPGRADE_TO_PRO_TEXT in log_tail.lower() and cls != "SANDBOX_VIOLATION":
        cls = "PROVIDER_UNAVAILABLE"
        d["failure_class"] = cls
        if not d.get("reason"):
            d["reason"] = "plan-gated model (Upgrade to Pro)"
    meta["failure_class"] = d

    if mode == "off":
        return {"action": "record", "class": cls, "log_tail": log_tail}

    falsifier_rejected = bool(meta.get("falsifier_rejected") or result.get("falsifier_rejected"))
    quarantined = bool(meta.get("quarantined") or result.get("quarantined"))
    if cls == "SANDBOX_VIOLATION" or falsifier_rejected or quarantined:
        if cls == "SANDBOX_VIOLATION":
            reason = "sandbox violation"
        elif quarantined:
            reason = "quarantined: touched guard files"
        else:
            reason = "falsifier rejected"
        return {"action": "escalate", "class": cls, "reason": reason, "log_tail": log_tail}

    attempt = int(meta.get("heal_attempt") or 0)
    if attempt >= 2:
        return {"action": "escalate", "class": cls, "reason": "retry cap", "log_tail": log_tail}

    if mode == "suggest":
        meta["heal_suggestion"] = SUGGEST.get(cls, SUGGEST["UNKNOWN_ERROR"])
        return {"action": "suggest", "class": cls, "log_tail": log_tail}

    if mode == "auto":
        brief_extra = ""
        try:
            files = sorted(brief_paths(meta))
            lessons = query_relevant_lessons(str(meta.get("role") or ""), files)
            packets = resolve_target_code_packets(files, str(meta.get("project_dir") or os.getcwd()))
            brief_extra = assemble_self_healing_prompt(log_tail, c, lessons, packets)
        except Exception:
            brief_extra = ""
        return {"action": "doctor", "class": cls, "brief_extra": brief_extra, "attempt": attempt + 1, "log_tail": log_tail}

    # Unknown mode: record only.
    return {"action": "record", "class": cls, "log_tail": log_tail}


def decide_failure(meta: Dict[str, Any], heal_plan: Dict[str, Any]) -> Dict[str, Any]:
    meta = meta if isinstance(meta, dict) else {}
    heal_plan = heal_plan if isinstance(heal_plan, dict) else {}

    log_tail = heal_plan.get("log_tail")
    if not isinstance(log_tail, str):
        log_tail = _read_log_tail(meta, 60, 4000)
    elif len(log_tail) > 4000:
        log_tail = log_tail[-4000:]

    fc = meta.get("failure_class") if isinstance(meta.get("failure_class"), dict) else {}
    cls = str(heal_plan.get("class") or fc.get("failure_class") or "UNKNOWN_ERROR").strip().upper() or "UNKNOWN_ERROR"
    if _UPGRADE_TO_PRO_TEXT in log_tail.lower() and cls != "SANDBOX_VIOLATION":
        cls = "PROVIDER_UNAVAILABLE"

    action = str(heal_plan.get("action") or "").strip().lower()
    if action == "escalate" or cls == "SANDBOX_VIOLATION":
        return {
            "choice": "escalate",
            "confidence": 1.0,
            "source": "rules",
            "latency_ms": 0,
        }

    default = RULES.get(cls, "retry_with_context")
    reason = str(heal_plan.get("reason") or fc.get("reason") or meta.get("error") or "").strip()
    attempt = int(meta.get("heal_attempt") or 0)
    ambiguous = (
        bool(heal_plan["ambiguous"])
        if "ambiguous" in heal_plan
        else cls not in ("SANDBOX_VIOLATION", "EXHAUSTED_QUOTA", "PROVIDER_UNAVAILABLE")
    )
    context = {
        "class": cls,
        "reason": reason,
        "log_tail": log_tail,
        "attempt": attempt,
        "role": str(meta.get("role") or ""),
        "provider": str(meta.get("provider") or ""),
        "model": str(meta.get("model") or ""),
        "ambiguous": ambiguous,
    }
    return decisions.decide(
        question="How should Subway handle this failed worker?",
        context=context,
        options=list(DECISION_OPTIONS),
        default=default,
    )