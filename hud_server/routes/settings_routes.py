"""POST /api/settings route handler (extracted from hud_server.handlers)."""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict

import security.guard as guard
import server as _s


def handle_post_settings(self, payload: Dict[str, Any]) -> None:
    res = {}
    raw_payload = dict(payload) if isinstance(payload, dict) else {}
    _scope = getattr(self, "_scope", "full")
    rejected_keys = []
    if _scope != "full":
        from hud_server import cross_device_settings
        payload, rejected_keys = cross_device_settings.filter_remote_settings_patch(raw_payload)
    # Managed schema keys are validated and written by settings_api (all-or-nothing);
    # whatever it does not own stays in the payload for the legacy per-key handlers below.
    try:
        from hud_server import settings_api
        st, body, rest = settings_api.handle_post(payload)
    except Exception:
        st, body, rest = 200, {}, payload
    if st != 200:
        self._deny(st, str((body or {}).get("error") or "Invalid settings"))
        return
    if isinstance(body, dict):
        res.update(body.get("applied") or {})
    payload = rest if isinstance(rest, dict) else {}
    # Defensive validation (schema-managed keys may remain in rest on fallback).
    for _nk in ("nudge_builder_calls", "nudge_other_calls", "nudge_default_calls", "no_edit_tool_calls"):
        if _nk in payload:
            try:
                _nv = int(payload[_nk])
            except (TypeError, ValueError):
                self._deny(400, f"{_nk} must be an integer between 2 and 50")
                return
            if not (2 <= _nv <= 50):
                self._deny(400, f"{_nk} must be between 2 and 50")
                return
    if "station_name" in payload:
        sn = str(payload.get("station_name") or "").strip()[:60]
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json") or {}
            if sn:
                cfg["station_name"] = sn
            else:
                cfg.pop("station_name", None)
            _s._save_json("config.json", cfg)
        res["station_name"] = sn
    if "caffeinate" in payload:
        c_val = str(payload.get("caffeinate", "")).lower().strip()
        if c_val not in ("off", "workers", "always"):
            self._deny(403 if c_val else 400, f"Invalid caffeinate mode: {c_val}")
            return
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["caffeinate"] = c_val
            _s._save_json("config.json", cfg)
        _s.sync_caffeinate()
        res["caffeinate"] = c_val
    if "reply_style" in payload:
        val = str(payload.get("reply_style", "")).lower().strip()
        if val not in ("explanatory", "normal", "concise"):
            self._deny(400, f"Invalid reply_style: {val}")
            return
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json") or {}
            rs = cfg.get("reply_style")
            if not isinstance(rs, dict):
                rs = {"default": "concise", "providers": {}}
            rs["default"] = val
            cfg["reply_style"] = rs
            _s._save_json("config.json", cfg)
        res["reply_style"] = rs
        try:
            import chat.reply_styles as reply_styles
            new_claude = reply_styles.style_for("claude")
            if reply_styles.current_claude_output_style() != f"Subway {new_claude.capitalize()}":
                reply_styles.apply_claude(new_claude)
                res["claude_output_style"] = f"Subway {new_claude.capitalize()}"
        except Exception:
            pass
    if "reply_style_provider" in payload:
        p = str(payload.get("reply_style_provider", "")).lower().strip()
        v = str(payload.get("reply_style_value", "")).lower().strip()
        if p not in ("claude", "antigravity", "opencode", "pi") or (v and v not in ("explanatory", "normal", "concise")):
            self._deny(400, "Invalid reply_style_provider or reply_style_value")
            return
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json") or {}
            rs = cfg.get("reply_style")
            if not isinstance(rs, dict):
                rs = {"default": "concise", "providers": {}}
            provs = rs.get("providers")
            if not isinstance(provs, dict):
                provs = {}
            if v:
                provs[p] = v
            else:
                provs.pop(p, None)
            rs["providers"] = provs
            cfg["reply_style"] = rs
            _s._save_json("config.json", cfg)
        res["reply_style"] = rs
        try:
            import chat.reply_styles as reply_styles
            new_claude = reply_styles.style_for("claude")
            if reply_styles.current_claude_output_style() != f"Subway {new_claude.capitalize()}":
                reply_styles.apply_claude(new_claude)
                res["claude_output_style"] = f"Subway {new_claude.capitalize()}"
        except Exception:
            pass
    if "git_branch_mode" in payload:
        b_val = bool(payload.get("git_branch_mode"))
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["git_branch_mode"] = b_val
            _s._save_json("config.json", cfg)
        res["git_branch_mode"] = b_val
    if "land_mode" in payload:
        lm = str(payload.get("land_mode") or "").strip().lower()
        if lm not in ("merge", "preserve", "queue", "manual"):
            self._deny(400, f"Invalid land_mode: {lm}")
            return
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["land_mode"] = lm
            _s._save_json("config.json", cfg)
        res["land_mode"] = lm
    if "governor_enabled" in payload:
        b_val = bool(payload.get("governor_enabled"))
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json") or {}
            gov = cfg.get("models.governor")
            if not isinstance(gov, dict):
                gov = {"enabled": True, "probe_calls_per_turn": 6, "providers": {"claude": True, "antigravity": True, "opencode": True, "pi": True}}
            gov["enabled"] = b_val
            cfg["models.governor"] = gov
            _s._save_json("config.json", cfg)
        res["governor_enabled"] = b_val
    if "governor_limit" in payload:
        try:
            lim = int(payload.get("governor_limit"))
        except (ValueError, TypeError):
            self._deny(400, "Invalid governor_limit")
            return
        if not (2 <= lim <= 30):
            self._deny(400, "governor_limit must be between 2 and 30")
            return
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json") or {}
            gov = cfg.get("models.governor")
            if not isinstance(gov, dict):
                gov = {"enabled": True, "probe_calls_per_turn": 6, "providers": {"claude": True, "antigravity": True, "opencode": True, "pi": True}}
            gov["probe_calls_per_turn"] = lim
            cfg["models.governor"] = gov
            _s._save_json("config.json", cfg)
        res["governor_limit"] = lim
    if "governor_provider" in payload:
        prov = str(payload.get("governor_provider") or "").lower().strip()
        if prov not in ("claude", "antigravity", "opencode", "pi"):
            self._deny(400, f"Invalid governor_provider: {prov}")
            return
        p_on = bool(payload.get("governor_provider_on", True))
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json") or {}
            gov = cfg.get("models.governor")
            if not isinstance(gov, dict):
                gov = {"enabled": True, "probe_calls_per_turn": 6, "providers": {"claude": True, "antigravity": True, "opencode": True, "pi": True}}
            provs = gov.get("providers")
            if not isinstance(provs, dict):
                provs = {"claude": True, "antigravity": True, "opencode": True, "pi": True}
            provs[prov] = p_on
            gov["providers"] = provs
            cfg["models.governor"] = gov
            _s._save_json("config.json", cfg)
        res["governor_provider"] = prov
        res["governor_provider_on"] = p_on
    if "read_budget_reset" in payload:
        r_val = str(payload.get("read_budget_reset") or "").lower().strip()
        if r_val not in ("compaction", "forever"):
            self._deny(400, f"Invalid read_budget_reset: {r_val}")
            return
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json") or {}
            rb = cfg.get("read_budget")
            if not isinstance(rb, dict):
                rb = {"reset": "compaction", "scope": "all"}
            rb["reset"] = r_val
            cfg["read_budget"] = rb
            _s._save_json("config.json", cfg)
        res["read_budget_reset"] = r_val
    if "read_budget_scope" in payload:
        s_val = str(payload.get("read_budget_scope") or "").lower().strip()
        if s_val not in ("all", "provider"):
            self._deny(400, f"Invalid read_budget_scope: {s_val}")
            return
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json") or {}
            rb = cfg.get("read_budget")
            if not isinstance(rb, dict):
                rb = {"reset": "compaction", "scope": "all"}
            rb["scope"] = s_val
            cfg["read_budget"] = rb
            _s._save_json("config.json", cfg)
        res["read_budget_scope"] = s_val
    for int_key in ("nudge_builder_calls", "nudge_default_calls", "no_edit_tool_calls"):
        if int_key in payload:
            val = payload.get(int_key)
            try:
                if isinstance(val, bool) or not isinstance(val, (int, str)):
                    raise ValueError()
                int_val = int(val)
            except (ValueError, TypeError):
                self._deny(400, f"Invalid {int_key}: {val}")
                return
            if not (2 <= int_val <= 50):
                self._deny(400, f"{int_key} out of range (must be 2..50): {int_val}")
                return
            with _s._state_lock("config"):
                cfg = _s._load_json("config.json") or {}
                cfg[int_key] = int_val
                _s._save_json("config.json", cfg)
            res[int_key] = int_val
    if payload.get("read_budget_reset_now") is True:
        guard.reset_principal_reads(None)
        res["read_budget_reset_now"] = True
    if "permission_mode" in payload:
        res["permission_mode"] = _s.set_permission_mode(str(payload.get("permission_mode", "")),
                                                      thread_id=str(payload.get("thread", "")))
    if "terminal_mode" in payload:
        res["terminal_mode"] = _s.set_terminal_mode(str(payload.get("terminal_mode", "")),
                                                  thread_id=str(payload.get("thread_id", "")))
    if payload.get("protected_reset") is True:
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg.pop("protected_commands", None)
            cfg.pop("protected_exceptions", None)
            _s._save_json("config.json", cfg)
        res["protected_reset"] = True
    for protected_key in ("protected_commands", "protected_exceptions"):
        if protected_key not in payload:
            continue
        raw_list = payload.get(protected_key)
        if not isinstance(raw_list, list):
            self._deny(400, f"{protected_key} must be a list of strings")
            return
        if len(raw_list) > 200:
            self._deny(400, f"{protected_key} can have at most 200 entries")
            return
        cleaned_list = []
        for item in raw_list:
            if not isinstance(item, str):
                self._deny(400, f"{protected_key} must contain only strings")
                return
            value = item.strip()
            if not value:
                self._deny(400, f"{protected_key} entries must not be empty")
                return
            if len(value) > 200:
                self._deny(400, f"{protected_key} entries must be 200 characters or fewer")
                return
            cleaned_list.append(value)
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg[protected_key] = cleaned_list
            _s._save_json("config.json", cfg)
        res[protected_key] = cleaned_list
    if "compaction" in payload:
        c_val = str(payload.get("compaction", "")).lower().strip()
        if c_val not in ("suggest", "auto", "never"):
            self._deny(400, f"Invalid compaction mode: {payload.get('compaction')}")
            return
        at_val = payload.get("compact_at_tokens")
        res["compaction"] = _s.set_compaction(c_val, int(at_val) if isinstance(at_val, (int, float)) else None)
    if "hud_open_in" in payload:
        allowed_targets = {"auto", "browser", "off", "app", "editor", "antigravity", "vscode", "cursor", "windsurf"}  # older values still accepted
        target = str(payload.get("hud_open_in") or "").strip().lower()
        if target not in allowed_targets:
            self._deny(400, f"hud_open_in must be one of: {', '.join(sorted(allowed_targets))}")
            return
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["hud_open_in"] = target
            _s._save_json("config.json", cfg)
        res["hud_open_in"] = target
    if "hud_autostart" in payload:
        val = payload["hud_autostart"]
        if isinstance(val, bool):
            b_val = val
        elif str(val).lower() in ("true", "1", "on"):
            b_val = True
        elif str(val).lower() in ("false", "0", "off"):
            b_val = False
        else:
            self._deny(400, "hud_autostart must be a boolean")
            return
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["hud_autostart"] = b_val
            _s._save_json("config.json", cfg)
        res["hud_autostart"] = b_val
    if "hud_open_on_use" in payload:
        val = payload["hud_open_on_use"]
        if isinstance(val, bool):
            b_val = val
        elif str(val).lower() in ("true", "1", "on"):
            b_val = True
        elif str(val).lower() in ("false", "0", "off"):
            b_val = False
        else:
            self._deny(400, "hud_open_on_use must be a boolean")
            return
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["hud_open_on_use"] = b_val
            _s._save_json("config.json", cfg)
        res["hud_open_on_use"] = b_val
    if "terminal_sharing" in payload:
        val = payload["terminal_sharing"]
        if isinstance(val, bool):
            b_val = val
        elif str(val).lower() in ("true", "1", "on"):
            b_val = True
        elif str(val).lower() in ("false", "0", "off"):
            b_val = False
        else:
            self._deny(400, "terminal_sharing must be a boolean")
            return
        _s.set_terminal_sharing(b_val)
        res["terminal_sharing"] = b_val
    if "god_mode" in payload:
        val = payload["god_mode"]
        b_val = val if isinstance(val, bool) else str(val).lower() in ("true", "1", "on")
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["god_mode"] = b_val
            _s._save_json("config.json", cfg)
        res["god_mode"] = b_val
    if "worker_limits" in payload:
        val = payload["worker_limits"]
        b_val = val if isinstance(val, bool) else str(val).lower() in ("true", "1", "on")
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["worker_limits"] = b_val
            _s._save_json("config.json", cfg)
        res["worker_limits"] = b_val
    if "max_workers" in payload:
        val = payload["max_workers"]
        try:
            n_val = int(val) if val not in (None, "", "auto", 0, "0") else None
        except (ValueError, TypeError):
            n_val = None
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            if n_val and n_val > 0:
                cfg["max_workers"] = n_val
            else:
                cfg.pop("max_workers", None)
            _s._save_json("config.json", cfg)
        res["max_workers"] = n_val if (n_val and n_val > 0) else "auto"
    if "local_memory_guard" in payload:
        val = payload["local_memory_guard"]
        b_val = val if isinstance(val, bool) else str(val).lower() in ("true", "1", "on")
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["local_memory_guard"] = b_val
            _s._save_json("config.json", cfg)
        res["local_memory_guard"] = b_val
    if "local_concurrency_limits" in payload:
        val = payload["local_concurrency_limits"]
        b_val = val if isinstance(val, bool) else str(val).lower() in ("true", "1", "on")
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["local_concurrency_limits"] = b_val
            _s._save_json("config.json", cfg)
        res["local_concurrency_limits"] = b_val
    if "max_local_workers" in payload:
        val = payload["max_local_workers"]
        try:
            n_val = int(val) if val not in (None, "", "auto", 0, "0") else None
        except (ValueError, TypeError):
            n_val = None
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            if n_val and n_val > 0:
                cfg["max_local_workers"] = n_val
            else:
                cfg.pop("max_local_workers", None)
            _s._save_json("config.json", cfg)
        res["max_local_workers"] = n_val if (n_val and n_val > 0) else "auto"
    if "private_routing" in payload:
        val = payload["private_routing"]
        if val not in ("local_only", "auto", "off"):
            self.send_json({"error": "private_routing must be local_only, auto, or off"}, status=400)
            return
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["private_routing"] = val
            _s._save_json("config.json", cfg)
        res["private_routing"] = val
    if "hub_concurrency_limits" in payload:
        val = payload["hub_concurrency_limits"]
        b_val = val if isinstance(val, bool) else str(val).lower() in ("true", "1", "on")
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["hub_concurrency_limits"] = b_val
            _s._save_json("config.json", cfg)
        res["hub_concurrency_limits"] = b_val
    for _hk in ("hub_max_local", "hub_max_remote"):
        if _hk in payload:
            val = payload[_hk]
            try:
                n_val = int(val) if val not in (None, "", "auto", 0, "0") else None
            except (ValueError, TypeError):
                n_val = None
            with _s._state_lock("config"):
                cfg = _s._load_json("config.json")
                if n_val and n_val > 0:
                    cfg[_hk] = n_val
                else:
                    cfg.pop(_hk, None)
                _s._save_json("config.json", cfg)
            res[_hk] = n_val if (n_val and n_val > 0) else "auto"
    if "git_branch_mode" in payload:
        val = payload["git_branch_mode"]
        b_val = val if isinstance(val, bool) else str(val).lower() in ("true", "1", "on")
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["git_branch_mode"] = b_val
            _s._save_json("config.json", cfg)
        res["git_branch_mode"] = b_val
    if "notification_targets" in payload:
        val = payload["notification_targets"]
        if isinstance(val, list):
            with _s._state_lock("config"):
                cfg = _s._load_json("config.json")
                cfg["notification_targets"] = val
                _s._save_json("config.json", cfg)
            res["notification_targets"] = val
    if "notification_webhook" in payload:
        val = str(payload["notification_webhook"]).strip()
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["notification_webhook"] = val
            _s._save_json("config.json", cfg)
        res["notification_webhook"] = val
    if "edge_endpoints" in payload and isinstance(payload["edge_endpoints"], list):
        with _s._state_lock("config"):
            cfg = _s._load_json("config.json")
            cfg["edge_endpoints"] = payload["edge_endpoints"]
            _s._save_json("config.json", cfg)
        res["edge_endpoints"] = payload["edge_endpoints"]
    # The HUD shows the reply as text, so say what changed rather than returning an object.
    names = {"compaction": "Compaction", "hud_autostart": "Start the HUD with Subway",
             "hud_open_on_use": "Open the HUD when Subway is used",
             "terminal_sharing": "Terminal sharing",
             "god_mode": "God mode",
             "worker_limits": "Worker limits",
             "max_workers": "Max workers",
             "local_memory_guard": "Local memory guard",
             "local_concurrency_limits": "Local concurrency limits",
             "max_local_workers": "Max local workers",
             "git_branch_mode": "Git Branch Track Mode",
             "notification_targets": "Notification channels",
             "notification_webhook": "Notification webhook",
             "edge_endpoints": "Edge endpoints",
             "caffeinate": "Stay awake (caffeinate)"}
    said = [res[k] for k in ("permission_mode", "terminal_mode") if k in res]
    said += [f"{names[k]}: {'on' if v is True else 'off' if v is False else v}" for k, v in res.items() if k in names]
    if "protected_commands" in res:
        said.append(f"Protected commands: {len(res['protected_commands'])}")
    if "protected_exceptions" in res:
        said.append(f"Protected exceptions: {len(res['protected_exceptions'])}")
    if res.get("protected_reset"):
        said.append("Protected commands: back to defaults")
    res = "Saved. " + "; ".join(said) if said else "Nothing to change."
    cross_device_res = None
    target_val = str(raw_payload.get("target") or "").strip()
    if target_val and target_val != "self":
        from network import peers as _peers
        can_fanout = _scope == "full"
        if not can_fanout:
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            can_fanout = bool(me and str(me.get("relation") or "partner").strip().lower() == "own")
        if can_fanout:
            from hud_server import cross_device_settings

            def _forward_to_peer(peer, safe_patch):
                pid = str(peer.get("peer_id") or "")
                out = _peers.call(pid, "POST", "/api/settings", safe_patch, timeout=10)
                if not isinstance(out, dict):
                    return False, "invalid response"
                if "error" in out:
                    return False, str(out["error"])
                st_code = int(out.get("status") or 0)
                if 200 <= st_code < 300:
                    return True, ""
                data = out.get("data")
                err = data.get("error") if isinstance(data, dict) else None
                return False, str(err or f"HTTP {st_code}")

            cross_device_res = cross_device_settings.fanout_settings(
                raw_payload,
                target_val,
                _peers.list_peers(),
                forward_fn=_forward_to_peer,
            )
    if rejected_keys or cross_device_res is not None:
        out_body = {"result": res}
        if rejected_keys:
            out_body["rejected_keys"] = rejected_keys
        if cross_device_res is not None:
            out_body["cross_device"] = cross_device_res
        self.send_json(out_body)
        return
    self.send_json({"result": res})
