"""Named workflow patterns, routing, and scope reduction helpers (T19 Items 1 & 5a).

Implements Google Research T19 named workflow patterns (quick_fix, feature_build,
parallel_audit, ordered_pipeline, critical_change, review_only, deep_refactor, explore),
alias/slash-command resolution, deterministic pattern routing, least-scope capability
derivation, and allowed file derivation.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional


WORKFLOW_PATTERNS: Dict[str, Dict[str, Any]] = {
    "quick_fix": {
        "topology": "star",
        "capabilities": ["files:read", "files:write", "terminal:safe"],
        "isolate": True,
        "review": "",
        "max_tokens": 200000,
        "max_tool_calls": 30,
        "effort": "low",
    },
    "feature_build": {
        "topology": "star",
        "capabilities": ["files:read", "files:write", "terminal:safe"],
        "isolate": True,
        "review": "code",
        "max_tokens": 450000,
        "max_tool_calls": 60,
        "effort": "medium",
    },
    "parallel_audit": {
        "topology": "bus",
        "capabilities": ["files:read", "terminal:safe"],
        "isolate": False,
        "review": "",
        "max_tokens": 350000,
        "max_tool_calls": 35,
        "effort": "low",
    },
    "ordered_pipeline": {
        "topology": "chain",
        "capabilities": ["files:read", "files:write", "terminal:safe"],
        "isolate": True,
        "review": "",
        "max_tokens": 450000,
        "max_tool_calls": 60,
        "effort": "medium",
    },
    "critical_change": {
        "topology": "ring",
        "capabilities": ["files:read", "files:write", "terminal:safe"],
        "isolate": True,
        "review": "strict",
        "max_tokens": 500000,
        "max_tool_calls": 70,
        "effort": "high",
    },
    "review_only": {
        "topology": "star",
        "capabilities": ["files:read", "terminal:safe"],
        "isolate": False,
        "review": "",
        "max_tokens": 250000,
        "max_tool_calls": 30,
        "effort": "low",
    },
    "deep_refactor": {
        "topology": "hybrid",
        "capabilities": ["files:read", "files:write", "terminal:safe"],
        "isolate": True,
        "review": "strict",
        "max_tokens": 600000,
        "max_tool_calls": 80,
        "effort": "high",
    },
    "explore": {
        "topology": "mesh",
        "capabilities": ["files:read", "terminal:safe"],
        "isolate": False,
        "review": "",
        "max_tokens": 300000,
        "max_tool_calls": 35,
        "effort": "low",
    },
}

PATTERN_ALIASES: Dict[str, str] = {
    "star": "quick_fix",
    "bus": "parallel_audit",
    "chain": "ordered_pipeline",
    "ring": "critical_change",
    "mesh": "explore",
    "hybrid": "deep_refactor",
    "boost": "critical_change",
    "audit": "parallel_audit",
    "review": "review_only",
}

READ_ONLY_ROLES = {
    "scout",
    "research",
    "researcher",
    "review",
    "reviewer",
    "critic",
    "audit",
    "auditor",
    "investigator",
    "inspector",
}

READ_ONLY_KEYWORDS = [
    "read-only",
    "readonly",
    "inspect",
    "audit",
    "review",
    "investigate",
    "explore",
    "research",
    "analyze",
    "check",
]

WRITE_KEYWORDS = [
    "edit",
    "write",
    "modify",
    "fix",
    "implement",
    "create",
    "delete",
    "remove",
    "add",
    "patch",
    "update",
    "refactor",
    "build",
    "convert",
    "migrate",
]


def derive_minimal_capabilities(
    role: str = "",
    prompt: str = "",
    pattern_cfg: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Derive least-privilege capabilities for an agent (T19 Item 5a).

    Read-only roles and read-only intents NEVER get 'files:write'.
    Builders get ['files:read', 'files:write', 'terminal:safe'].
    Only add 'mcp' if role or prompt explicitly requires Subway/MCP orchestration.
    """
    role_lower = (role or "").strip().lower()
    prompt_lower = (prompt or "").lower()

    # Read-only role check
    is_ro_role = any(r in role_lower for r in READ_ONLY_ROLES)

    # Read-only prompt intent check
    has_ro_kw = any(re.search(rf"\b{re.escape(k)}\b", prompt_lower) for k in READ_ONLY_KEYWORDS)
    has_write_verb = any(re.search(rf"\b{re.escape(w)}\b", prompt_lower) for w in WRITE_KEYWORDS)
    is_ro_prompt = has_ro_kw and not has_write_verb

    # Pattern default check
    pattern_is_ro = False
    if pattern_cfg and "capabilities" in pattern_cfg:
        pattern_is_ro = "files:write" not in pattern_cfg["capabilities"]

    is_read_only = is_ro_role or is_ro_prompt or (pattern_is_ro and not has_write_verb)

    if is_read_only:
        caps = ["files:read", "terminal:safe"]
    else:
        caps = ["files:read", "files:write", "terminal:safe"]

    # Subway/MCP orchestration capability
    mcp_pattern = r"\b(subway|mcp|orchestrat(?:e|ion|or|ed|ing)?|spin_worker|run_concurrent|peer|transit)\b"
    if re.search(mcp_pattern, f"{role_lower} {prompt_lower}"):
        if "mcp" not in caps:
            caps.append("mcp")

    return caps


def derive_allowed_files(
    code: Optional[List[str]] = None,
    prompt: str = "",
    target_files: Optional[List[str]] = None,
) -> List[str]:
    """Extract normalized relative file paths from target_files and code packet specs.

    Converts 'path:L1-L2' or 'path:symbol' -> 'path', deduplicated and sorted.
    Returns [] if none explicitly declared.
    """
    raw_specs: List[str] = []
    if target_files:
        raw_specs.extend(target_files)
    if code:
        raw_specs.extend(code)

    if not raw_specs and prompt:
        m = re.search(r"Target code packets:\s*([^\n]+)", prompt)
        if m:
            raw_specs.extend([p.strip() for p in m.group(1).split(",") if p.strip()])

    if not raw_specs:
        return []

    collected: set[str] = set()
    for spec in raw_specs:
        if not spec or not isinstance(spec, str):
            continue
        cleaned = spec.strip()
        if not cleaned:
            continue
        # Strip code packet range or symbol spec if present (e.g. 'path:10-20' or 'path:Class.func')
        # Handle mac/linux paths; Windows absolute drives shouldn't appear in relative project specs
        path_part = cleaned.split(":", 1)[0].strip()
        if not path_part:
            continue
        # Normalize relative path
        norm = os.path.normpath(path_part)
        if norm.startswith("./") or norm.startswith(".\\"):
            norm = norm[2:]
        if norm and norm != ".":
            collected.add(norm)

    return sorted(list(collected))


def route_workflow_pattern(
    prompt: str,
    role: str = "",
    explicit_pattern: str = "",
    tuning: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Route a task to a named workflow pattern based on explicit pattern, slash tokens, or keywords.

    Applies mined tuning when available and returns the complete pattern configuration.
    """
    name = ""
    reason = ""

    # 1. Explicit pattern passed directly
    if explicit_pattern:
        raw_exp = explicit_pattern.strip().lower()
        if raw_exp.startswith("/pattern:"):
            raw_exp = raw_exp[len("/pattern:"):]
        elif raw_exp.startswith("/"):
            raw_exp = raw_exp[1:]
        resolved = PATTERN_ALIASES.get(raw_exp, raw_exp)
        if resolved in WORKFLOW_PATTERNS:
            name = resolved
            reason = f"explicit pattern '{explicit_pattern}'"

    # 2. Leading slash command in prompt
    if not name and prompt:
        m = re.match(r"^\s*/([a-zA-Z0-9_:-]+)", prompt)
        if m:
            token = m.group(1).lower()
            cand = token[len("pattern:"):] if token.startswith("pattern:") else token
            resolved = PATTERN_ALIASES.get(cand, cand)
            if resolved in WORKFLOW_PATTERNS:
                name = resolved
                reason = f"slash command '/{token}'"

    # 3. Deterministic keyword and role routing
    if not name:
        text = f"{prompt} {role}".lower()
        role_lower = (role or "").strip().lower()
        critical_text = " ".join(
            t for t in f"{role} {prompt[:400]}".lower().split() if "_" not in t and "." not in t
        )

        # Check for reviewer / critic role first
        if role_lower in ("reviewer", "critic", "review") or role_lower.endswith("critic") or role_lower.endswith("reviewer"):
            name = "review_only"
            reason = f"reviewer/critic role '{role}'"
        # Security / auth / concurrency / runtime / guard -> critical_change
        elif any(
            re.search(rf"\b{re.escape(k)}\b", critical_text)
            for k in ["security", "auth", "authentication", "authorization", "concurrency", "crypto", "encryption", "race condition", "secret", "permission"]
        ):
            name = "critical_change"
            reason = "security/auth/concurrency/runtime/guard keywords matched"
        # Refactor / migrate / multi-module -> deep_refactor
        elif any(re.search(rf"\b{re.escape(k)}\b", text) for k in ["refactor", "migrate", "migration", "multi-module", "multimodule", "architectural overhaul", "redesign"]):
            name = "deep_refactor"
            reason = "refactor/migrate/multi-module keywords matched"
        # Audit / investigate / scout / research / read-only -> parallel_audit or review_only
        elif any(re.search(rf"\b{re.escape(k)}\b", text) for k in ["audit", "investigate", "scout", "research", "read-only", "readonly"]):
            if any(re.search(rf"\b{re.escape(k)}\b", text) for k in ["review", "critic"]):
                name = "review_only"
                reason = "review/critic intent matched"
            else:
                name = "parallel_audit"
                reason = "audit/investigate/scout/research intent matched"
        # Review / critic
        elif any(re.search(rf"\b{re.escape(k)}\b", text) for k in ["review", "critic", "critique"]):
            name = "review_only"
            reason = "review/critic keywords matched"
        # Step / pipeline / sequence / after
        elif any(re.search(rf"\b{re.escape(k)}\b", text) for k in ["step", "pipeline", "sequence", "after", "workflow"]):
            name = "ordered_pipeline"
            reason = "step/pipeline/sequence intent matched"
        # Typo / rename / small fix
        elif any(re.search(rf"\b{re.escape(k)}\b", text) for k in ["typo", "rename", "small fix", "quick fix", "one-line", "docstring", "comment", "lint", "format"]):
            name = "quick_fix"
            reason = "typo/rename/small fix keywords matched"
        else:
            name = "feature_build"
            reason = "default coding task"

    base_cfg = WORKFLOW_PATTERNS.get(name, WORKFLOW_PATTERNS["feature_build"])
    pattern_cfg = dict(base_cfg)
    pattern_cfg["name"] = name

    if tuning is None:
        try:
            from worker_supervision import miner as _miner
            tuning = _miner.load_pattern_tuning()
        except Exception:
            tuning = {}

    try:
        from worker_supervision.miner import tune_pattern_defaults
        tuned_cfg = tune_pattern_defaults(pattern_cfg, tuning)
    except Exception:
        tuned_cfg = dict(pattern_cfg)
        tuned_cfg["tuned"] = False

    return {
        "name": name,
        "topology": tuned_cfg["topology"],
        "capabilities": list(tuned_cfg["capabilities"]),
        "isolate": bool(tuned_cfg["isolate"]),
        "review": str(tuned_cfg.get("review", "")),
        "max_tokens": int(tuned_cfg["max_tokens"]),
        "max_tool_calls": int(tuned_cfg["max_tool_calls"]),
        "effort": str(tuned_cfg["effort"]),
        "reason": reason,
        "tuned": bool(tuned_cfg.get("tuned", False)),
    }
