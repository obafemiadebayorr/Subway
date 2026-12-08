"""Mail, schedules, wake, fastmail and broadcast routes (extracted from hud_server.handlers)."""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import urllib.parse

import server as _s

from hud_server import git_cache
from hud_server.helpers import (
    _default_git_repo,
    _landing_diff,
    _settle_worker_branch,
    dags_payload,
    fastmail_mute_station,
)
from mail import fastmail as fastmail
from mail import postmail as postmail
from network import pairing as pairing


def handle_get_mail_schedule_routes(self, path, query) -> bool:
    """Handle mail/schedule GET routes; return True if answered here."""
    if path == "/api/wake":
        import wake as _wake
        self.send_json(_wake.status())
        return True

    if path == "/api/schedules":
        import schedules as _sched
        self.send_json({"schedules": _sched.list_()})
        return True

    if path == "/api/wake_rules":
        import wake_driver
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        thread = (q.get("thread") or [""])[0].strip()
        provider = (q.get("provider") or [""])[0].strip()
        cfg = _s._load_json("config.json")
        cfg = cfg if isinstance(cfg, dict) else {}
        ts = _s._load_json("thread_settings.json")
        ts = ts if isinstance(ts, dict) else {}
        tentry = ts.get(thread, {}) if thread and isinstance(ts.get(thread), dict) else {}
        kind_for_key = {
            "worker_ended": "completed",
            "worker_failed": "error",
            "budget_stopped": "budget",
            "permission_needed": "permission",
            "approval_needed": "approval",
            "mail_fired": "mail",
            "minor": "minor",
        }
        self.send_json({
            "universal": {k: {**v, **(cfg.get("wake_rules", {}) or {}).get(k, {})} for k, v in wake_driver.WAKE_EVENT_RULES.items()},
            "provider_override": ((cfg.get("wake_rules_by_provider") or {}).get(provider) or {}) if provider else {},
            "thread_override": tentry.get("wake_rules") or {},
            "effective": {k: wake_driver.resolve_wake_rule(kind_for_key[k], provider=provider, thread_id=thread, config=cfg, thread_settings=tentry) for k in wake_driver.WAKE_EVENT_RULES},
            "locked": sorted(wake_driver.LOCKED_RULES),
        })
        return True

    if path == "/api/wake_settings":
        cfg = _s._load_json("config.json")
        if not isinstance(cfg, dict):
            cfg = {}
        self.send_json({
            "wake": {
                "policy": cfg.get("wake_events", "all"),
                "choices": ["all", "outcomes", "failures", "off"],
            }
        })
        return True

    if path == "/api/mail/triggers":
        if not self._gate(api=True):
            return True
        from hud_server import trigger_catalog
        self.send_json({"ok": True, "triggers": trigger_catalog.trigger_catalog(query.get("project_dir", [""])[0])})
        return True

    if path == "/api/mail":
        if not self._gate(api=True):
            return True
        state = query.get("state", ["all"])[0]
        track = query.get("track", [""])[0]
        try:
            limit = int(query.get("limit", [100])[0])
        except (ValueError, TypeError):
            limit = 100
        self.send_json(postmail.http_get_mail(state=state, track=track, limit=limit))
        return True

    if path == "/api/fastmail":
        if not self._gate(api=True):
            return True
        scope = query.get("scope", ["outbox"])[0]
        state = query.get("state", [""])[0]
        try:
            limit = int(query.get("limit", [50])[0])
        except (ValueError, TypeError):
            limit = 50
        self.send_json(fastmail.http_get(scope=scope, state=state, limit=limit))
        return True

    return False


def handle_post_mail_schedule_routes(self, path, payload) -> bool:
    """Handle mail/schedule POST routes; return True if answered here."""
    if path == "/api/schedules/add":
        import schedules as _sched
        name = str(payload.get("name") or "").strip()
        cron = str(payload.get("cron") or "").strip()
        prompt = str(payload.get("prompt") or "").strip()
        if not name or not cron or not prompt:
            self._deny(400, "name, cron, and prompt are required")
            return True
        try:
            rec = _sched.add(
                name=name,
                cron=cron,
                prompt=prompt,
                provider=str(payload.get("provider") or "auto"),
                model=str(payload.get("model") or ""),
                to=str(payload.get("to") or ""),
                once=bool(payload.get("once", False)),
                track=str(payload.get("track") or ""),
                thread=str(payload.get("thread") or ""),
            )
        except Exception as e:
            self._deny(400, str(e))
            return True
        self.send_json({"ok": True, "schedule": rec})
        return True

    if path == "/api/schedules/toggle":
        import schedules as _sched
        sid = str(payload.get("id") or "").strip()
        if not sid:
            self._deny(400, "id is required")
            return True
        enabled = bool(payload.get("enabled", True))
        if not _sched.set_enabled(sid, enabled):
            self._deny(404, "no such schedule")
            return True
        self.send_json({"ok": True, "id": sid, "enabled": enabled})
        return True

    if path == "/api/schedules/prune_stale":
        import schedules as _sched
        self.send_json({"ok": True, "removed": _sched.prune_stale_resume_schedules()})
        return True

    if path == "/api/schedules/remove":
        import schedules as _sched
        sid = str(payload.get("id") or "").strip()
        if not sid:
            self._deny(400, "id is required")
            return True
        if not _sched.remove(sid):
            self._deny(404, "no such schedule")
            return True
        self.send_json({"ok": True, "id": sid})
        return True

    if path == "/api/broadcast":
        res = _s._broadcast_track_internal(
            message=str(payload.get("message", "")), track=str(payload.get("track", "main")),
            files=[str(f) for f in payload.get("files") or []],
            decisions=[str(d) for d in payload.get("decisions") or []],
            station_id="user (HUD)")
        _s.mark_hud_cache_stale()
        self.send_json({"result": res})
        return True

    if path == "/api/wake_rules":
        rules = payload.get("rules")
        from hud_server.handlers import _wake_rules_error
        err = _wake_rules_error(rules)
        if err:
            self._deny(400, err)
            return True
        provider = str(payload.get("provider") or "").strip()
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg = dict(cfg) if isinstance(cfg, dict) else {}
            if provider:
                byp = dict(cfg.get("wake_rules_by_provider") or {})
                byp[provider] = {**(byp.get(provider) or {}), **rules}
                cfg["wake_rules_by_provider"] = byp
            else:
                cfg["wake_rules"] = {**(cfg.get("wake_rules") or {}), **rules}
            _s._save_json("config.json", cfg)
        _s.mark_hud_cache_stale()
        self.send_json({"ok": True})
        return True

    if path == "/api/wake_settings":
        try:
            out = _s.t_wake_settings(
                chat_id=str(payload.get("chat_id") or "").strip(),
                policy=str(payload.get("policy") or "").strip(),
            )
        except ValueError as e:
            self._deny(400, str(e))
            return True
        if isinstance(out, str) and out.startswith("Error"):
            self._deny(400, out)
            return True
        _s.mark_hud_cache_stale()
        self.send_json({"ok": True, "result": out})
        return True

    if path == "/api/mail":
        status, res = postmail.http_post_mail(payload)
        if status != 200:
            self._deny(status, res.get("error", "Error"))
            return True
        _s.mark_hud_cache_stale()
        self.send_json(res)
        return True

    if path == "/api/fastmail/mute":
        try:
            out = fastmail_mute_station(payload.get("station_id"))
        except ValueError as e:
            self._deny(400, str(e))
            return True
        _s.mark_hud_cache_stale()
        self.send_json(out)
        return True
    # /api/composer/mail is routed via composer_api.dispatch above.

    if path in ("/api/mail/edit", "/api/mail_edit"):
        from mail import postmail as _pm
        if hasattr(_pm, "handle_composer_edit"):
            res = _pm.handle_composer_edit(payload)
        elif hasattr(_pm, "handle_edit_mail"):
            res = _pm.handle_edit_mail(payload)
        else:
            res = {"error": "edit handler unavailable"}
        err = res.get("error") if isinstance(res, dict) else None
        status = int(res.get("status", 400)) if isinstance(res, dict) and err else 200
        _s.mark_hud_cache_stale()
        self.send_json(res if isinstance(res, dict) else {"result": str(res)}, status=status)
        return True

    if path in ("/api/mail/cancel", "/api/mail_cancel"):
        from mail import postmail as _pm
        if hasattr(_pm, "handle_composer_cancel"):
            res = _pm.handle_composer_cancel(payload)
        elif hasattr(_pm, "handle_cancel_mail"):
            res = _pm.handle_cancel_mail(payload)
        else:
            res = {"error": "cancel handler unavailable"}
        err = res.get("error") if isinstance(res, dict) else None
        status = int(res.get("status", 404 if "not found" in str(err).lower() else 400)) if isinstance(res, dict) and err else 200
        _s.mark_hud_cache_stale()
        self.send_json(res if isinstance(res, dict) else {"result": str(res)}, status=status)
        return True

    return False
