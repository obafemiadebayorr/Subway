"""Capability classification and provider grid for Railyard.

Classes are defined by keyword/regex matches against feature portable_id, name,
and description. Feature data always comes from railyard.registry().
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional


CLASSES: List[Dict[str, Any]] = [
    {"id": "slash_autocomplete", "title": "Slash autocomplete", "match": ["slash", "autocomplete", "command palette"]},
    {"id": "focus_view", "title": "Focus view", "match": ["focus", "focus view"]},
    {"id": "remote_control", "title": "Remote control", "match": ["remote control", "remote-control", "remote"]},
    {"id": "side_question", "title": "Side question (btw)", "match": ["btw", "side question", "side-question"]},
    {"id": "goal_loop", "title": "Goal loop", "match": ["goal", "until done", "until-done"]},
    {"id": "interview", "title": "Interview", "match": ["grill-me", "grill me", "interview"]},
    {"id": "teamwork", "title": "Teamwork", "match": ["agents", "subagents", "subagent", "team"]},
    {"id": "plan_mode", "title": "Plan mode", "match": ["plan"]},
    {"id": "compact", "title": "Compact", "match": ["autocompact", "compact"]},
    {"id": "schedule", "title": "Schedule", "match": ["schedule", "cron", "loop"]},
    {"id": "browser", "title": "Browser", "match": ["browser", "chrome"]},
    {"id": "skills", "title": "Skills", "match": ["skill"]},
    {"id": "hooks", "title": "Hooks", "match": ["hook"]},
    {"id": "tool_search", "title": "Tool search", "match": ["tool search", "deferred tools", "toolsearch"]},
    {"id": "cache_read", "title": "Cache read", "match": ["cache"]},
    {"id": "mcp", "title": "MCP", "match": ["mcp"]},
    {"id": "model_select", "title": "Model select", "match": ["fallback-model", "fallback model", "model", "effort"]},
    {"id": "resume_fork", "title": "Resume/fork", "match": ["fork-session", "fork session", "resume", "continue"]},
    {"id": "permissions", "title": "Permissions", "match": ["dangerously", "permission", "allow"]},
    {"id": "orchestrator_model", "title": "Orchestrator model", "match": ["orchestrator", "neon"]},
]


def _match_text(text: str, pattern: str) -> bool:
    t = (text or "").lower()
    p = (pattern or "").lower()
    if not p:
        return False
    # Treat as regex if it looks regexy, else substring/keyword match.
    if any(ch in p for ch in ".^$*+?[]()|\\"):
        try:
            return re.search(p, t, re.IGNORECASE) is not None
        except re.error:
            return p in t
    return p in t


def _feature_haystacks(feature: Dict[str, Any]) -> List[str]:
    if not isinstance(feature, dict):
        return []
    pid = str(feature.get("portable_id") or "").lower()
    name = str(feature.get("name") or "").lower()
    desc = str(feature.get("description") or "").lower()
    # Match portable_id/name before description.
    return [pid, name, desc]


def classify(feature: Dict[str, Any]) -> str:
    """Return capability class id for a feature, or 'raw' if unmatched."""
    haystacks = _feature_haystacks(feature)
    if not haystacks:
        return "raw"
    for cls in CLASSES:
        patterns = cls.get("match") or []
        for h in haystacks:
            for pat in patterns:
                if _match_text(h, pat):
                    return str(cls.get("id"))
    return "raw"


def _best_how(entries: List[Dict[str, Any]]) -> str:
    # Prefer native entry, then any; prefer command/name-like portable_id.
    if not entries:
        return ""
    def score(e: Dict[str, Any]) -> tuple:
        native = 1 if e.get("feature_native") else 0
        pid = str(e.get("portable_id") or "")
        # prefer command/flag portable ids over long descriptions
        kind = str(e.get("kind") or "")
        kind_score = 1 if kind in ("command", "flag", "mode") else 0
        return (native, kind_score, -len(pid))
    best = sorted(entries, key=score, reverse=True)[0]
    pid = str(best.get("portable_id") or best.get("name") or "")
    # Return command/name part if portable_id is kind.name
    if ":" in pid:
        return pid.split(":")[-1]
    if "." in pid:
        return pid.split(".", 1)[1]
    return pid


def grid(force: bool = False) -> Dict[str, Any]:
    """Build capability grid from railyard.registry()."""
    import railyard

    rows = railyard.registry(force=force) or []
    providers: List[str] = []
    seen_p = set()
    for r in rows:
        if not isinstance(r, dict):
            continue
        p = str(r.get("provider") or "").strip()
        if p and p not in seen_p:
            seen_p.add(p)
            providers.append(p)
    providers.sort()

    # Antigravity ACP cache presence: if absent, mark stale in output (no invented data).
    stale_sources: Dict[str, List[str]] = {}
    try:
        acp = railyard._read_acp_cache("antigravity")
        if not acp:
            stale_sources.setdefault("antigravity", []).append("acp_cache")
    except Exception:
        stale_sources.setdefault("antigravity", []).append("acp_cache")

    classes_out = []
    for cls in CLASSES:
        cid = str(cls["id"])
        prov_map: Dict[str, Any] = {}
        for p in providers:
            matches = [r for r in rows if isinstance(r, dict) and str(r.get("provider") or "") == p and classify(r) == cid]
            native = any(bool(m.get("feature_native")) for m in matches)
            how = _best_how(matches)
            prov_map[p] = {"native": bool(native), "how": how, "count": len(matches)}
        classes_out.append({"id": cid, "title": cls.get("title", cid), "providers": prov_map})

    out: Dict[str, Any] = {"classes": classes_out, "providers": providers}
    if stale_sources:
        out["stale_sources"] = stale_sources
    return out
