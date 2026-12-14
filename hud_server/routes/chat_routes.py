"""POST /api/chat* and /api/thread_* route handlers (extracted from hud_server.handlers)."""
from __future__ import annotations

import json
import math
import os
import time
import uuid

import server as _s
from hud_server import attachments
from network import pairing as pairing


def handle_post_chat_routes(self, path, payload) -> bool:
    """Handle chat POST routes; return True if this request was answered here."""
    if path == "/api/chat":
        scope = pairing._normalise_scope(getattr(self, "_scope", "full"))
        allowed = scope == pairing.SCOPE_FULL
        if not allowed:
            caller_id = getattr(self, "_device_id", "")
            if caller_id:
                caller = next((d for d in pairing.list_devices() if isinstance(d, dict) and d.get("device_id") == caller_id), None)
                caller_grants = (caller or {}).get("grants") or []
                if "chat.send" in caller_grants:
                    allowed = True
        if not allowed:
            cfg = _s._load_json("config.json") or {}
            if isinstance(cfg, dict) and cfg.get("remote_chat_all"):
                allowed = True
        if not allowed:
            self._deny(403, "sending to a chat needs a full-access device")
            return True
        from hud_server import chat_send
        _client_key = str(self.headers.get("X-Idempotency-Key") or "").strip() or uuid.uuid4().hex
        if isinstance(payload, dict) and "_client_key" not in payload:
            payload = {**payload, "_client_key": _client_key}
        status, body = chat_send.send(payload)
        if status != 200:
            self._deny(status, str(body.get("error") or "not delivered"))
            return True
        if body.get("ok") or body.get("delivered"):
            try:
                from manifest import store as _manifest_store
                _chat_id = str(payload.get("chat_id") or payload.get("target") or body.get("chat_id") or "").strip()
                _chat_id = chat_send._canonical_chat_id(_chat_id)
                _text = str(payload.get("text") or payload.get("message") or "")
                if _chat_id and _text:
                    # One optimistic copy per send.  The id is derived from
                    # the client key so a retried POST folds into this same
                    # event instead of producing a second bubble; the
                    # transcript reader's copy pairs with it on arrival.
                    # Record what actually carried this send, not just that it left:
                    # the HUD copy used to say nothing about provider, model or
                    # delivery, so a message that landed on the wrong provider (or
                    # on a dead one) looked identical to a clean send in the log.
                    _prov = str(body.get("source") or body.get("provider") or payload.get("provider") or "").strip().lower()
                    _model = str(payload.get("model") or body.get("model") or "").strip()
                    _delivery = {
                        "ok": True,
                        "method": str(body.get("method") or ""),
                        "via": str(body.get("via") or "handoff"),
                    }
                    for _dk in ("pid", "log", "queued", "detail"):
                        _dv = body.get(_dk)
                        if _dv not in (None, "", {}, []):
                            _delivery[_dk] = _dv
                    _meta = {
                        "client_id": _client_key,
                        "awaiting_transcript": True,
                        "delivery": _delivery,
                    }
                    # A send that kept the conversation on its own provider: the
                    # receipt says so, so a later "why did Claude answer?" does not
                    # have to be reconstructed from prose.
                    if body.get("provider_ignored"):
                        _delivery["ignored"] = True
                        _meta["provider_ignored"] = True
                        _meta["requested_provider"] = str(payload.get("provider") or "")
                    _eff = str(payload.get("effort") or "").strip()
                    if _eff:
                        _meta["effort"] = _eff
                    # chat_send already wrote this send's user turn under the same id
                    # before launching the provider, and the store skips a repeated id,
                    # so a second copy here would be dropped with its receipt. The
                    # receipt goes in its own hidden event that points at the turn;
                    # the full copy is written only if the early write did not happen.
                    _mthread = chat_send.manifest_thread(_chat_id)
                    _base = getattr(_s, "SUBWAY_DIR", None)
                    _turn_id = "hud-" + _client_key
                    _now = time.time()
                    _turn = _manifest_store.get_event_by_id(_mthread, _turn_id, base_dir=_base)
                    if _turn is not None:
                        if isinstance(_turn.meta, dict) and _turn.meta.get("delivery"):
                            pass  # a retried POST: this send's receipt is already on file
                        else:
                            _manifest_store.append_event(_mthread, {
                                "thread": _mthread,
                                "id": _turn_id + ":receipt",
                                "parent": _turn_id,
                                "origin": "hud",
                                "client_id": _client_key,
                                "provider": _prov,
                                "model": _model,
                                "hidden": True,
                                "meta": {**_meta, "hidden": True, "receipt_for": _turn_id},
                                "type": "meta",
                                "kind": "meta",
                                "role": "subway",
                                "ts": _now,
                                "block": {"type": "meta", "receipt": _delivery},
                            }, base_dir=_base)
                    else:
                        _manifest_store.append_event(_mthread, {
                            "thread": _mthread,
                            "id": _turn_id,
                            "origin": "hud",
                            "client_id": _client_key,
                            "awaiting_transcript": True,
                            "provider": _prov,
                            "model": _model,
                            "meta": _meta,
                            "type": "message",
                            "kind": "message",
                            "role": "user",
                            "ts": _now,
                            "block": {"type": "text", "text": _text},
                        }, base_dir=_base)
            except Exception:
                pass
        self.send_json(body)
        return True

    if path == "/api/chat/new":
        from providers import lines as provider_lines
        provider = str(payload.get("provider") or "").strip().lower()
        text = str(payload.get("text") or "").strip()
        if not provider or not text:
            self._deny(400, "provider and text are required")
            return True
        model = str(payload.get("model") or "").strip()
        effort = str(payload.get("effort") or "").strip()
        project_dir = str(payload.get("project_dir") or "").strip()
        if provider == "apple":
            from network import device_models as device_models
            res = device_models.route_prompt(text, fallback_provider=payload.get("fallback_provider"))
            if res.get("route") == "fallback" and res.get("provider") and res.get("provider") != "apple":
                provider = res["provider"]
            elif not res.get("ok"):
                self._deny(502, res.get("error") or "Apple on-device model unavailable")
                return True
            else:
                self.send_json({
                    "ok": True,
                    "provider": "apple",
                    "model": model or "apple-on-device",
                    "chat_id": f"apple-{int(time.time())}",
                    "reply": res.get("reply", ""),
                    "chunked": res.get("chunked", False),
                    "chunks": res.get("chunks", 1),
                    "max_input_chars": res.get("max_input_chars"),
                    "route": res.get("route"),
                })
                return True
        # A chat either belongs to a project folder the caller names, or to no folder at all; then it
        # starts in a fresh empty folder. Never fall back to the HUD's own cwd (that is often $HOME).
        no_folder = bool(payload.get("no_folder")) or not project_dir
        if no_folder:
            project_dir = provider_lines.loose_chat_dir()
        elif not os.path.isdir(project_dir):
            self._deny(400, f"folder not found: {project_dir}")
            return True
        ok, detail, info = provider_lines._launch_handoff_session(
            provider, target_model=model, project_dir=project_dir, seed_prompt=text, effort=effort
        )
        if not ok:
            self._deny(502, str(detail or "failed to start chat"))
            return True
        info = dict(info or {})
        chat_id = str(info.pop("chat_id", "") or info.pop("session_id", "") or info.get("sid") or "")
        res = {"ok": True, "detail": detail, "chat_id": chat_id, "project_dir": project_dir, "no_folder": no_folder}
        for k, v in info.items():
            try:
                json.dumps(v)
                res[k] = v
            except Exception:
                res[k] = str(v)
        _s.mark_hud_cache_stale()
        self.send_json(res)
        return True

    if path == "/api/conversation/swap":
        if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
            self._deny(403, "swapping a conversation needs a full-access device")
            return True
        from chat import swap as conversation_swap
        chat_id = str(payload.get("chat_id") or "").strip()
        to_provider = str(payload.get("to_provider") or "").strip()
        if not chat_id or not to_provider:
            self._deny(400, "chat_id and to_provider are required")
            return True
        _swap_text = str(payload.get("text") or "")
        _atts_in = payload.get("attachments")
        if _atts_in is not None and not isinstance(_atts_in, list):
            self._deny(400, "attachments must be a list of file paths")
            return True
        _att_paths = [str(p) for p in (_atts_in or []) if str(p or "").strip()]
        _valid_atts, _att_err = attachments.validate(_att_paths or None)
        if _att_err:
            self._deny(400, _att_err)
            return True
        if _valid_atts:
            _swap_text += attachments.section(_valid_atts)
        _swap_apps = payload.get("apps")
        if isinstance(_swap_apps, list) and _swap_apps:
            _labels = [f"{a.get('name') or a.get('id')} ({a.get('station') or 'here'})" if isinstance(a, dict) else str(a) for a in _swap_apps if a]
            if _labels:
                _swap_text += "\n\n[Attached apps: " + ", ".join(_labels) + " — use Subway MCP tool app_action]"
        _raw_swap_text = str(payload.get("text") or "").strip()
        if _raw_swap_text:
            try:
                from manifest.envelope import make_envelope
                from manifest.store import append_event
                from providers import lines as _pl_sw
                _sw_tid = (_pl_sw._load_handoff_map() or {}).get(chat_id) or chat_id
                try:
                    from transplant import engine as _te_sw
                    _sw_root, _ = _te_sw.conversation_for(_sw_tid)
                    if _sw_root:
                        _sw_tid = str(_sw_root)
                except Exception:
                    pass
                _u_ev = make_envelope(
                    thread=_sw_tid,
                    provider=to_provider,
                    model=str(payload.get("model") or ""),
                    origin="hud",
                    role="user",
                    block={"type": "text", "text": _raw_swap_text},
                )
                append_event(_sw_tid, _u_ev, base_dir=getattr(_s, "SUBWAY_DIR", None))
            except Exception:
                pass
        try:
            res = conversation_swap.swap(chat_id, to_provider, text=_swap_text,
                                         model=str(payload.get("model") or ""), effort=str(payload.get("effort") or ""))
        except Exception as e:
            self._deny(500, f"swap error: {e}")
            return True
        if not res.get("delivered") and not res.get("ok"):
            self._deny(502, str(res.get("detail") or res.get("error") or "swap failed"))
            return True
        self.send_json(res)
        return True

    if path in ("/api/thread_cut", "/api/thread_fork"):
        # Revert/fork a chat at a turn. Only Subway's own record changes; transcripts are never edited.
        from transplant import engine as _eng
        from cli_tools import chats as _chats
        cid = str(payload.get("id") or "").strip()
        turn = str(payload.get("tid") or "").strip()
        at_payload = payload.get("at")
        if not cid:
            self._deny(400, "Missing required 'id'")
            return True
        if path == "/api/thread_cut" and not turn and not isinstance(at_payload, dict):
            try:
                self.send_json({"ok": True, "cleared": _eng.clear_cut(cid)})
            except ValueError as e:
                self._deny(409, str(e))
            return True
        try:
            live = _chats.chat_live(cid, turns=2)
        except Exception:
            live = {}
        working = bool(((live or {}).get("live") or {}).get("working"))
        if working and path == "/api/thread_cut":
            self._deny(409, "the chat is mid-turn; revert once it finishes")
            return True
        rows = (_chats.chat_turns(cid, turns=100, apply_cut=False) or {}).get("turns") or []
        if turn not in {r.get("tid") for r in rows}:
            # Long chats: the target turn may be older than the last 100 exchanges.
            rows = (_chats.chat_turns(cid, turns=10**9, apply_cut=False) or {}).get("turns") or []
        if turn not in {r.get("tid") for r in rows} and isinstance(at_payload, dict):
            resolved = _chats.resolve_turn(rows, at_payload)
            if resolved:
                turn = resolved
        if turn not in {r.get("tid") for r in rows}:
            self._deny(404, "turn not found")
            return True
        # A fork copies turns up to the chosen one, so a running chat can fork at any finished turn;
        # only the exchange still being written can't be forked yet.
        if working and rows and rows[-1].get("tid") == turn:
            self._deny(409, "that turn is still running; fork at an earlier one or wait for it to finish")
            return True
        if path == "/api/thread_cut":
            cut = _eng.set_cut(
                cid,
                turn,
                provider=str(payload.get("provider") or ""),
                at=at_payload if isinstance(at_payload, dict) else None,
            )
            _s.mark_hud_cache_stale()
            cut_resp = dict(cut)
            cut_resp.setdefault("seq", None)
            cut_resp.setdefault("sent", False)
            cut_resp.setdefault("ranges", [])
            self.send_json({"ok": True, "cut": cut_resp})
            return True

        res = self._fork_chat_at(cid, turn, rows, payload)
        if res is not None:
            self.send_json(res)
        return True

    if path == "/api/thread_settings":
        tid = str(payload.get("id") or "").strip()
        if not tid:
            self._deny(400, "Missing required 'id'")
            return True
        if "permission_mode" in payload:
            pm = str(payload.get("permission_mode") or "").strip()
            if pm and pm not in _s.PERMISSION_MODES:
                self._deny(400, f"Invalid permission_mode: {pm}")
                return True
        if "terminal_mode" in payload:
            tm = str(payload.get("terminal_mode") or "").strip()
            if tm and tm not in _s.PERMISSION_MODES:
                self._deny(400, f"Invalid terminal_mode: {tm}")
                return True
        if "work_mode" in payload:
            wm = str(payload.get("work_mode") or "").strip()
            if wm and wm not in ("plan", "explore", "build"):
                self._deny(400, f"Invalid work_mode: {wm}")
                return True
        for _sk in ("default_provider", "default_model"):
            if _sk in payload:
                _sv = payload.get(_sk)
                if _sv not in (None, "") and (not isinstance(_sv, str) or not _sv.strip()):
                    self._deny(400, f"Invalid {_sk}: {_sv}")
                    return True
        if "split_at_compaction" in payload:
            _sc = payload.get("split_at_compaction")
            if _sc not in (None, "") and not isinstance(_sc, bool):
                self._deny(400, f"Invalid split_at_compaction: {_sc}")
                return True
        if "worker_budget" in payload:
            _wb = payload.get("worker_budget")
            if _wb not in (None, ""):
                if (isinstance(_wb, bool) or not isinstance(_wb, (int, float))
                        or (isinstance(_wb, float) and not math.isfinite(_wb)) or _wb < 0):
                    self._deny(400, f"Invalid worker_budget: {_wb}")
                    return True
        if "auto_handoff" in payload:
            _ah = payload.get("auto_handoff")
            if _ah not in (None, "") and not isinstance(_ah, bool):
                self._deny(400, f"Invalid auto_handoff: {_ah}")
                return True
        if "thread_wake" in payload:
            tw = str(payload.get("thread_wake") or "").strip()
            if tw and tw not in ("off", "ask", "auto"):
                self._deny(400, f"Invalid thread_wake: {tw}")
                return True
        if "wake_rules" in payload:
            from hud_server.handlers import _wake_rules_error
            err = _wake_rules_error(payload.get("wake_rules"))
            if err:
                self._deny(400, err)
                return True
        allowed_keys = {"permission_mode", "terminal_mode", "work_mode", "default_provider", "default_model", "split_at_compaction", "worker_budget", "auto_handoff", "budget_tokens", "compaction", "compact_at_tokens", "thread_wake", "wake_rules"}
        with _s._state_lock("thread_settings"):
            data = _s._load_json("thread_settings.json")
            data = dict(data) if isinstance(data, dict) else {}
            entry = dict(data.get(tid, {})) if isinstance(data.get(tid), dict) else {}
            for k in allowed_keys:
                if k in payload:
                    v = payload[k]
                    if v == "" or v is None:
                        entry.pop(k, None)
                    else:
                        entry[k] = v
            if entry:
                data[tid] = entry
            else:
                data.pop(tid, None)
            _s._save_json("thread_settings.json", data)
        from core import settings_layers
        layers = {k: settings_layers.effective(k, tid) for k in settings_layers.LAYERED_KEYS}
        cfg = _s._load_json("config.json")
        universal = {
            "permission_mode": cfg.get("permission_mode") or "ask",
            "terminal_mode": cfg.get("terminal_mode") or "ask",
            "budget_tokens": cfg.get("budget_tokens") or None,
            "compaction": cfg.get("compaction") or "auto",
            "thread_wake": cfg.get("thread_wake") or "auto",
            "compact_at_tokens": cfg.get("compact_at_tokens") or 80000,
        }
        effective = {k: layers[k]["value"] for k in settings_layers.LAYERED_KEYS}
        effective["permission_mode"] = layers["permission_mode"]["value"] or universal["permission_mode"]
        effective["terminal_mode"] = layers["terminal_mode"]["value"] or universal["terminal_mode"]
        effective["budget_tokens"] = entry.get("budget_tokens", universal["budget_tokens"])
        effective["compaction"] = entry.get("compaction") or universal["compaction"]
        effective["compact_at_tokens"] = entry.get("compact_at_tokens", universal["compact_at_tokens"])
        effective["thread_wake"] = layers["thread_wake"]["value"] or universal["thread_wake"]
        self.send_json({"id": tid, "effective": effective, "universal": universal,
                        "overrides": entry, "layers": layers})
        return True
    return False
