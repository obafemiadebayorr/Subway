"""Slimmed status view for the hud_next frontend (GET /api/status?view=next).

Ported from the old dev server reference (removed) so the live HUD can serve the
prototype without the dev proxy. Only safe, UI-needed fields are exposed.
"""
from __future__ import annotations

import math
from typing import Any, Dict

# Workers page: safe worker fields only (never prompt, secret, env or paths).
WK_KEYS = (
    "id", "role", "status", "provider", "model", "effort", "track", "created_at",
    "started_at", "completed_at", "exit_code", "isolate", "branch_name", "merged", "branch_discarded", "branch_gone",
    "launched_by", "requested_by", "paid_by", "mode", "swarm_id", "reason",
    "tool_calls", "priority", "archived", "thread_root",
)

# Settings the prototype pages show, read from the status snapshot (never budgets, quotas or secrets).
READ = {
    "permission_mode", "permission_modes", "max_local_workers", "local_memory_guard",
    "local_concurrency_limits", "private_routing", "hub_max_local", "hub_max_remote",
    "hub_concurrency_limits", "compaction", "compact_at_tokens", "archive", "principal",
    "caffeinate", "chat_branch_auto", "git_branch_mode", "land_mode", "worktree_cleanup",
    "worker_log_days", "hud_autostart", "hud_open_in", "hud_wallpaper", "transplant_turns", "transplant_full", "hud_open_on_use",
    "notification_targets", "notification_webhook", "reply_style", "table_rows",
    "projector_enabled", "projector_max_lines", "nudge_builder_calls",
    "nudge_other_calls", "token_controls", "wake", "terminal_mode",
    "transplant_turns", "transplant_full",
    "protected_commands", "protected_exceptions", "doctor_mode", "doctor_budget_mode",
    "doctor_budget_tokens", "doctor_model", "decision_backend", "decision_min_confidence",
    "decision_auto_act", "decision_api_keys", "models", "benchmarks", "budgets",
    "launch_approval_remote", "link_default_preset", "link_default_allowance",
}


def _wk(w: Dict[str, Any]) -> Dict[str, Any]:
    o = {k: w.get(k) for k in WK_KEYS if w.get(k) not in (None, "")}
    u = w.get("usage") or {}
    if isinstance(u, dict):
        o["tokens"] = int(u.get("input") or 0) + int(u.get("output") or 0) or int(u.get("total") or 0)
    if isinstance(w.get("review"), (str, bool)):
        o["review"] = w["review"]
    for src in (w.get("budget"), w.get("spin_args")):
        if isinstance(src, dict) and str(src.get("max_tokens") or "").isdigit() and int(src["max_tokens"]) > 0:
            o["cap"] = int(src["max_tokens"])
            break
    sa = w.get("spin_args") if isinstance(w.get("spin_args"), dict) else {}
    bm = (w.get("billing_mode") or sa.get("billing_mode") or "")
    if str(bm).upper() in ("A", "B", "C"):
        o["billing_mode"] = str(bm).upper()
    r = w.get("report")
    if isinstance(r, str) and r.strip():
        o["report"] = r[-1500:]
    bs = w.get("borrowed_skills") or sa.get("skills") or []
    if isinstance(bs, list) and bs:
        o["skills"] = [str(x.get("name") if isinstance(x, dict) else x)[:80] for x in bs][:8]
    wp = w.get("workflow_pattern")
    pname = (wp.get("name") if wp.get("applied", True) else "") if isinstance(wp, dict) else wp
    if pname:
        o["pattern"] = str(pname)[:40]
    if w.get("verdict") in ("approve", "reject"):
        o["verdict"] = w["verdict"]
        o["verdict_reason"] = str(w.get("verdict_reason") or "")[:300]
        o["verdict_model"] = str(w.get("verdict_model") or "")[:60]
    if w.get("land_after_review"):
        o["awaiting_review"] = True
    fz = w.get("falsifier")
    if isinstance(fz, dict) and fz.get("ran") and fz.get("old_tests_pass") is False:
        o["falsifier"] = "Old versions of " + ", ".join(str(x) for x in (fz.get("files") or [])[:6]) + " fail on this change"
    tg = w.get("test_guard")
    if isinstance(tg, list) and tg:
        o["test_guard"] = "; ".join(str(x) for x in tg[:3])[:300]
    for key in ("topology", "dag", "shape"):
        if w.get(key):
            o[key] = str(w[key])[:40]
    if str(w.get("code_mode_calls") or "").isdigit() and int(w["code_mode_calls"]) > 0:
        o["code_mode_calls"] = int(w["code_mode_calls"])
    fc = w.get("failure_class")
    if isinstance(fc, dict) and (fc.get("failure_class") or fc.get("label")):
        o["failure_class"] = str(fc.get("label") or fc.get("failure_class"))[:60]
    if w.get("heal_suggestion"):
        o["heal_suggestion"] = str(w["heal_suggestion"])[:300]
    dec = w.get("decision")
    if isinstance(dec, dict) and dec.get("choice"):
        conf = dec.get("confidence")
        conf_val = float(conf) if isinstance(conf, (int, float)) and not isinstance(conf, bool) and math.isfinite(float(conf)) else None
        o["decision"] = {
            "choice": str(dec.get("choice"))[:60],
            "confidence": conf_val,
            "source": str(dec.get("source") or "")[:40],
        }
    if w.get("heal_parent"):
        o["heal_parent"] = str(w["heal_parent"])[:40]
        o["heal_attempt"] = int(w.get("heal_attempt") or 1)
    if w.get("steps_total"):
        o["steps_total"] = int(w["steps_total"])
        try:
            from workers.steps import load as _load_steps
            _st = _load_steps(str(w.get("id") or ""))
            _steps = _st.get("steps") if isinstance(_st, dict) else None
            o["steps_done"] = sum(1 for s in (_steps or []) if isinstance(s, dict) and s.get("status") in ("ok", "skipped"))
        except Exception:
            o["steps_done"] = 0
    nd = sa.get("needs") or w.get("needs") or []
    if isinstance(nd, list) and nd:
        o["mcp"] = [str(x)[:60] for x in nd][:8]
    return o


def slim(data: Dict[str, Any], models: bool = False) -> Dict[str, Any]:
    """Return the reduced status payload for hud_next."""
    st = data.get("settings") or {}
    out = {
        "capacity": st.get("capacity") or {},
        "settings": {k: st[k] for k in READ if k in st},
        "workers": [_wk(w) for w in (data.get("workers") or [])],
        "history": [_wk(w) for w in (data.get("history") or [])],
        "total_history": data.get("total_history") or 0,
        # Usage page: limits per tool and the Copilot inline estimate (counts only, no keys).
        "quotas": data.get("quotas") or {},
        "copilot_inline_estimate": data.get("copilot_inline_estimate") or {},
        "timestamp": data.get("timestamp"),
        # Workers page: leases, sign-offs, permissions and decision tracks.
        "locks": data.get("locks") or {},
        "signoffs": data.get("signoffs") or {},
        "tracks": data.get("tracks") or {},
        "permissions": data.get("permissions") or [],
    }
    # Models tab: ranking track and models out of allowance.
    if models:
        out["models_track"] = data.get("models_track")
        out["exhausted_models"] = data.get("exhausted_models")
    return out
