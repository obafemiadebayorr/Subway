from __future__ import annotations

import os
from typing import Any, Dict

import server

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


def handle_worker_post_mortem(worker_id: str, meta: Dict[str, Any], result: Dict[str, Any], cfg: Dict[str, Any] | None = None) -> Dict[str, Any]:
    cfg = cfg if cfg is not None else (server._load_json("config.json") or {})
    mode = str(cfg.get("worker_self_improve", "auto") or "auto").strip().lower()  # unset keeps the old doctor behaviour
    meta = meta if isinstance(meta, dict) else {}
    result = result if isinstance(result, dict) else {}

    c = classify_worker_failure(meta, result, "")
    d = classify_to_dict(c)
    cls = str(d.get("failure_class") or "UNKNOWN_ERROR")
    meta["failure_class"] = d

    if mode == "off":
        return {"action": "record", "class": cls}

    falsifier_rejected = bool(meta.get("falsifier_rejected") or result.get("falsifier_rejected"))
    quarantined = bool(meta.get("quarantined") or result.get("quarantined"))
    if cls == "SANDBOX_VIOLATION" or falsifier_rejected or quarantined:
        if cls == "SANDBOX_VIOLATION":
            reason = "sandbox violation"
        elif quarantined:
            reason = "quarantined: touched guard files"
        else:
            reason = "falsifier rejected"
        return {"action": "escalate", "class": cls, "reason": reason}

    attempt = int(meta.get("heal_attempt") or 0)
    if attempt >= 2:
        return {"action": "escalate", "class": cls, "reason": "retry cap"}

    if mode == "suggest":
        meta["heal_suggestion"] = SUGGEST.get(cls, SUGGEST["UNKNOWN_ERROR"])
        return {"action": "suggest", "class": cls}

    if mode == "auto":
        brief_extra = ""
        try:
            files = sorted(brief_paths(meta))
            lessons = query_relevant_lessons(str(meta.get("role") or ""), files)
            packets = resolve_target_code_packets(files, str(meta.get("project_dir") or os.getcwd()))
            brief_extra = assemble_self_healing_prompt("", c, lessons, packets)
        except Exception:
            brief_extra = ""
        return {"action": "doctor", "class": cls, "brief_extra": brief_extra, "attempt": attempt + 1}

    # Unknown mode: record only.
    return {"action": "record", "class": cls}