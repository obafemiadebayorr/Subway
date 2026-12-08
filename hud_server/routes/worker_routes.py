"""Worker lifecycle, leases, iterations, verify, state, instruct, archive/unarchive/remediate routes (extracted from hud_server.handlers)."""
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


def handle_get_worker_routes(self, path, query) -> bool:
    """Handle worker GET routes; return True if answered here."""
    if path == "/api/iterations":
        from workers import iteration as _iter_mod
        items = _iter_mod.list_iterations() if hasattr(_iter_mod, "list_iterations") else []
        self.send_json({"iterations": items})
        return True

    if path == "/api/worker_steps":
        wid = (query.get("id") or [""])[0].strip()
        if not re.fullmatch(r"worker_[0-9a-f]{4,16}", wid):
            self.send_json({"error": "invalid worker id"}, 400)
            return True
        import workers.steps as steps_mod
        data = steps_mod.load(wid)
        steps = data.get("steps", []) if isinstance(data, dict) else []
        audit = steps_mod.audit_rows(wid) if hasattr(steps_mod, "audit_rows") else []
        self.send_json({"steps": steps, "audit": audit})
        return True

    if path == "/api/remote_workers/media":
        if not self._gate(api=True):
            return True
        if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
            self._deny(403, "needs a full-access device")
            return True
        from network import peers as _peers
        ref = query.get("id", [""])[0]
        name = os.path.basename(query.get("name", [""])[0])
        if not re.fullmatch(r"worker_[0-9a-f]{6,}(@[A-Za-z0-9_.-]+)?", ref or ""):
            self.send_json({"error": "bad request"}, status=400)
            return True
        if not name:
            from hud_server import media_watch
            self.send_json({"id": ref, "names": media_watch.list_media(ref)[:12]})
            return True
        if not name.lower().endswith(_peers.MEDIA_EXT):
            self.send_json({"error": "bad request"}, status=400)
            return True
        p = os.path.join(_peers.media_dir(ref), name)
        if not os.path.isfile(p):
            self.send_json({"error": "not found"}, status=404)
            return True
        ctype = {"png": "image/png", "gif": "image/gif", "webp": "image/webp"}.get(name.rsplit(".", 1)[-1].lower(), "image/jpeg")
        with open(p, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
        return True

    if path == "/api/remote_workers":
        if not self._gate(api=True):
            return True
        if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
            self._deny(403, "pairing needs a full-access device")
            return True
        from network import peers as _peers
        want_archive = (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("archived") or [""])[0] in ("1", "true")
        workers = _peers.remote_workers(archived=True) if want_archive else _peers.queue_remote_workers()
        self.send_json({"workers": workers, "archived": want_archive})
        return True

    if path == "/api/worker_log/stream":
        if not self._gate(api=True):
            return True
        self._stream_worker_log(query)
        return True

    if path == "/api/worker_log":
        wid = query.get("id", [""])[0]
        if not _s.WORKER_ID_RE.match(wid):
            self._deny(400, "invalid worker id")
            return True
        meta = _s._load_worker(wid) or {}
        if not meta:
            arch_json = os.path.join(_s._archive_dir(), f"{wid}.json")
            if os.path.exists(arch_json):
                with contextlib.suppress(Exception):
                    with open(arch_json, "r", encoding="utf-8") as af:
                        meta = json.load(af) or {}
        log_path = meta.get("log_file") or _s._log_file(wid)
        archived = os.path.join(_s._archive_dir(), f"{wid}.log")
        if not os.path.exists(log_path) and os.path.exists(archived):
            log_path = archived
        if os.path.exists(log_path):
            self.send_json({"id": wid, "log": _s._log_tail(log_path, 200), "status": meta.get("status"),
                            "exit_code": meta.get("exit_code")})
            return True
        for gz_path in (f"{log_path}.gz", os.path.join(_s._archive_dir(), f"{wid}.log.gz")):
            if os.path.exists(gz_path):
                import gzip
                tail_str = ""
                with contextlib.suppress(Exception):
                    with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as gf:
                        tail_str = "".join(gf.readlines()[-200:]).strip()
                self.send_json({"id": wid, "log": tail_str, "status": meta.get("status"),
                                "exit_code": meta.get("exit_code")})
                return True
        self._deny(404, "log not found")
        return True

    if path == "/api/worker_digest":
        try:
            from workers import digest as _wd
            self.send_json({"items": _wd.digest()})
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)
        return True

    if path == "/api/worker_activity":
        """Workers spun per day, for the overview terrain. Served from the ledger."""
        try:
            days = min(370, max(1, int(query.get("days", ["14"])[0])))
        except (TypeError, ValueError):
            days = 14
        self.send_json(_s.get_worker_activity(days))
        return True

    if path == "/api/worker_state":
        wid = query.get("id", [""])[0]
        if not _s.WORKER_ID_RE.match(wid):
            self._deny(400, "invalid worker id")
            return True
        meta = _s._load_worker(wid) or {}
        if not meta:
            self._deny(404, "worker not found")
            return True
        usage = meta.get("usage") or {}
        self.send_json({
            "id": wid, "status": meta.get("status"), "role": meta.get("role"),
            "provider": meta.get("provider"), "model": meta.get("model"),
            "progress": meta.get("progress"),
            "tokens": meta.get("tokens") or (usage.get("input", 0) + usage.get("output", 0)),
            "updated_at": meta.get("completed_at") or meta.get("created_at"),
        })
        return True

    return False


def handle_post_worker_routes(self, path, payload) -> bool:
    """Handle worker POST routes; return True if answered here."""
    if path == "/api/iteration/start":
        from workers import iteration as _iter_mod
        res = _iter_mod.t_spin_iteration(
            task=str(payload.get("task") or payload.get("goal") or payload.get("prompt") or ""),
            participants=payload.get("participants") or [],
            rubric=str(payload.get("rubric") or ""),
            max_rounds=int(payload.get("max_rounds", 3)),
            threshold=float(payload.get("threshold", payload.get("goal_score", 0.85))),
            round_seconds=int(payload.get("round_seconds", 900)),
            round_tokens=int(payload.get("round_tokens", 200000)),
            overseer=payload.get("overseer"),
            track=str(payload.get("track") or "main"),
        )
        if str(res).startswith("Error"):
            self.send_json({"error": str(res)}, status=400)
        else:
            self.send_json({"result": str(res)})
        return True

    if path == "/api/iteration/stop":
        from workers import iteration as _iter_mod
        iid = str(payload.get("iteration_id") or payload.get("id") or "").strip()
        if not iid:
            self.send_json({"error": "iteration_id is required"}, status=400)
            return True
        res = _iter_mod.t_stop_iteration(iid)
        if str(res).startswith("Error"):
            self.send_json({"error": str(res)}, status=400)
        else:
            self.send_json({"result": str(res)})
        return True

    if path == "/api/claim":
        claim_peer = ""
        try:
            from network import peers as _peers
            _p = _peers.by_device(getattr(self, "_device_id", "") or "")
            claim_peer = str((_p or {}).get("peer_id") or "")
        except Exception:
            claim_peer = ""
        claim_holder = str(payload.get("holder", ""))
        if claim_peer:
            claim_holder = "@" + _peers.slug(_p)  # a linked station never claims as a local chat
        res = _s.t_claim_file(filepath=str(payload.get("filepath", "")), holder=claim_holder,
                           duration_seconds=payload.get("duration", 300), purpose=str(payload.get("purpose", "")),
                           role=str(payload.get("role", "implementer")), peer_id=claim_peer)
        _s.mark_hud_cache_stale()
        self.send_json({"result": res})
        return True

    if path == "/api/release":
        rel_peer = None
        try:
            from network import peers as _peers
            rel_peer = _peers.by_device(getattr(self, "_device_id", "") or "")
        except Exception:
            rel_peer = None
        if rel_peer:
            # A linked station may release only its own claims.
            res = _s.t_release_file(filepath=str(payload.get("filepath", "")),
                                    holder="@" + _peers.slug(rel_peer), force=False)
        else:
            res = _s.t_release_file(filepath=str(payload.get("filepath", "")), holder="hud-user", force=True)
        _s.mark_hud_cache_stale()
        self.send_json({"result": res})
        return True

    if path == "/api/run_concurrent":
        tasks = payload.get("tasks")
        if isinstance(tasks, list):
            for _t in tasks:
                if isinstance(_t, dict) and isinstance(_t.get("apps"), list) and _t["apps"]:
                    _labels = [f"{a.get('name') or a.get('id')} ({a.get('station') or 'here'})" if isinstance(a, dict) else str(a) for a in _t["apps"] if a]
                    if _labels:
                        _t["prompt"] = str(_t.get("prompt", "")) + "\n\n[Attached apps: " + ", ".join(_labels) + "]"
                    _t.pop("apps", None)
        track = str(payload.get("track", "main"))
        from workers.concurrency import run_concurrent
        res = run_concurrent(tasks=tasks, track=track)
        if res.get("status") == "refused":
            self._deny(400, res.get("error", "Refused concurrent execution"))
            return True
        self.send_json({"ok": True, "data": res})
        return True

    if path in ("/api/remote_workers/approve", "/api/remote_workers/reject"):
        if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
            self._deny(403, "pairing needs a full-access device")
            return True
        from network import peers as _peers
        ref = str(payload.get("ref") or payload.get("id") or "")
        if path == "/api/remote_workers/approve":
            res = _peers.remote_approve(ref, by_user=True)
        else:
            res = _peers.remote_reject(ref, reason=str(payload.get("reason") or ""))
        if isinstance(res, str) and res.startswith("Error"):
            self._deny(400, res)
            return True
        self.send_json({"ok": True, "result": res})
        return True

    if path == "/api/remote_workers/land":
        if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
            self._deny(403, "landing needs a full-access device")
            return True
        from network import peers as _peers
        cands = [os.environ.get("SUBWAY_PROJECT_DIR", ""), os.getcwd()] + sorted({str(c.get("project") or "") for c in _s.all_chats("all") if c.get("project")})
        out = _peers.land_remote(str(payload.get("id", "")), cands)
        if out.startswith("Error"):
            self._deny(400, out)
            return True
        self.send_json({"ok": True, "result": out})
        return True

    if path == "/api/approve_worker":
        approve_id = str(payload.get("id", ""))
        from network import peers as _peers
        if _peers.split_worker(approve_id):
            if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER:
                self._deny(403, "linked stations cannot forward approvals")
                return True
            out = _peers.remote_approve(approve_id, by_user=True)
            if not out.startswith("Approved"):
                self._deny(400, out)
                return True
            self.send_json({"ok": True, "result": out})
            return True
        if _s.WORKER_ID_RE.match(approve_id):
            _s._thread_record(_s._thread_root(_s._load_worker(approve_id) or {"id": approve_id}), "approved", approve_id,
                           data={"by": "hud"})
        res = _s._launch_worker(approve_id)  # The HUD token proves this is the user.
        if isinstance(res, str) and (res.startswith("Error") or res.startswith("Refused")):
            self._deny(400, res)
            return True
        m_wid = re.search(r"worker_[0-9a-f]{6,}", str(res))
        if m_wid:
            meta = _s._load_worker(m_wid.group(0))
            if meta:
                meta["launched_by"] = "hud"
                meta["requester"] = str(payload.get("requester") or "")
                _s._save_worker(meta)
        _s.mark_hud_cache_stale()
        self.send_json({"result": res})
        return True

    if path == "/api/reject_worker":
        rid = str(payload.get("id", ""))
        reason = str(payload.get("reason", ""))
        from network import peers as _peers
        if _peers.split_worker(rid):
            if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER:
                self._deny(403, "linked stations cannot forward approvals")
                return True
            self.send_json({"ok": True, "result": _peers.remote_reject(rid, reason)})
            return True
        res = _s.t_reject_worker(worker_id=rid, reason=reason)
        _s.mark_hud_cache_stale()
        self.send_json({"result": res})
        return True

    if path == "/api/stop_worker":
        res = _s.t_stop_worker(worker_id=str(payload.get("id", "")), reason=str(payload.get("reason", "")))
        _s.mark_hud_cache_stale()
        self.send_json({"result": res})
        return True

    if path == "/api/verify":
        wid = str(payload.get("id") or payload.get("worker_id") or "")
        if not wid:
            self._deny(400, "Missing worker id")
            return True
        v_res = _s.verify_worker(wid)
        status = v_res.get("status", "FAIL")
        line = v_res.get("line", "")
        self.send_json({"status": status, "line": line, "result": f"[{status}] {line}"})
        return True

    if path == "/api/answer_permission":
        res = _s._answer_permission(str(payload.get("id", "")), str(payload.get("decision", "")), "hud-user")
        if res in ("already answered", "expired"):
            self._deny(409, res)
            return True
        _s.mark_hud_cache_stale()
        self.send_json({"result": res})
        return True

    if path == "/api/spawn":
        caps = payload.get("capabilities")
        _spawn_prompt = str(payload.get("prompt", ""))
        _apps = payload.get("apps")
        if isinstance(_apps, list) and _apps:
            _labels = [f"{a.get('name') or a.get('id')} ({a.get('station') or 'here'})" if isinstance(a, dict) else str(a) for a in _apps if a]
            if _labels:
                _spawn_prompt += "\n\n[Attached apps: " + ", ".join(_labels) + "]"
        res = _s.t_spin_worker(
            role=str(payload.get("role", "")), prompt=_spawn_prompt,
            provider=str(payload.get("provider", "auto")), model=str(payload.get("model", "")),
            effort=str(payload.get("effort", "auto")), mode=str(payload.get("mode", "standard")),
            track=str(payload.get("track", "main")), project_dir=str(payload.get("project_dir") or os.environ.get("SUBWAY_PROJECT_DIR", "")),
            permission_mode=str(payload.get("permission_mode", "")),
            timeout_seconds=int(payload.get("timeout_seconds") or 0),
            max_tokens=int(payload.get("max_tokens") or 0), private=bool(payload.get("private")),
            capabilities=[str(c) for c in caps] if isinstance(caps, list) else None,
            isolate=bool(payload.get("isolate")),
            skills=[str(x) for x in (payload.get("skills") or []) if str(x).strip()] or None,
            code=[str(x) for x in (payload.get("code") or []) if str(x).strip()] or None,
            needs=[str(x) for x in (payload.get("needs") or []) if str(x).strip()] or None,
            budget_session_pct=payload.get("budget_session_pct"),
            budget_weekly_pct=payload.get("budget_weekly_pct"),
            max_budget_usd=payload.get("max_budget_usd"),
            station=str(payload.get("station") or "").lstrip("@"),
            thread=str(payload.get("thread") or ""),
            attachments=[str(a) for a in payload.get("attachments")] if isinstance(payload.get("attachments"), list) else None)
        if isinstance(res, str) and (res.startswith("Error") or res.startswith("Refused")):
            self._deny(400, res)
            return True
        m_wid = re.search(r"worker_[0-9a-f]{6,}", str(res))
        if m_wid:
            meta = _s._load_worker(m_wid.group(0))
            if meta:
                meta["launched_by"] = "hud"
                meta["requester"] = str(payload.get("requester") or "")
                _s._save_worker(meta)
        _s.mark_hud_cache_stale()
        self.send_json({"result": res})
        return True

    if path == "/api/clear_history":
        res = _s.archive_history()
        _s.mark_hud_cache_stale()
        self.send_json({"result": res})
        return True

    if path == "/api/worker_remediate":
        wid = str(payload.get("worker_id") or payload.get("id") or "").strip()
        if not wid:
            self._deny(400, "Missing required 'worker_id'")
            return True
        from worker_supervision import doctor as _doc
        with _s._state_lock("workers"):
            meta = _s._load_worker(wid) or {}
            if not meta:
                self._deny(404, "Unknown worker")
                return True
            meta.pop("doctor_queued", None)
            meta["heal_suggestion"] = ""
            _s._save_worker(meta)
        cfg = dict(_s._load_json("config.json") or {}); cfg["worker_self_improve"] = "auto"; cfg["doctor_mode"] = "on"
        out = _doc.queue_failure_doctor(wid, meta, {"status": meta.get("status")}, cfg=cfg)
        self.send_json({"ok": bool(out.get("queued")), "result": out})
        return True

    if path == "/api/worker_unarchive":
        wid = str(payload.get("worker_id") or payload.get("id") or "").strip()
        if not wid:
            self._deny(400, "Missing required 'worker_id'")
            return True
        try:
            out = _s.t_worker_unarchive(wid)
        except ValueError as e:
            self._deny(400, str(e))
            return True
        if isinstance(out, str) and out.startswith("Error"):
            self._deny(400, out)
            return True
        _s.mark_hud_cache_stale()
        self.send_json({"ok": True, "result": out})
        return True

    if path == "/api/worker_archive":
        wid = str(payload.get("worker_id") or payload.get("id") or "").strip()
        if not wid:
            self._deny(400, "Missing required 'worker_id'")
            return True
        try:
            out = _s.t_worker_archive(wid)
        except ValueError as e:
            self._deny(400, str(e))
            return True
        if isinstance(out, str) and (out.startswith("Error") or out.startswith("Refused")):
            self._deny(400, out)
            return True
        _s.mark_hud_cache_stale()
        self.send_json({"ok": True, "result": out})
        return True

    if path == "/api/worker/instruct":
        # Steer a running worker from the composer: "stack" lands at its next tool call, "recall" interrupts now.
        from cli_tools.notes import t_instruct_worker
        wid = str(payload.get("worker_id") or "").strip()
        text = str(payload.get("text") or "").strip()
        mode = str(payload.get("mode") or "stack").strip().lower()
        if not wid or not text:
            self._deny(400, "worker_id and text are required")
            return True
        if mode not in ("stack", "recall"):
            self._deny(400, "mode must be stack or recall")
            return True
        atts = [str(a) for a in (payload.get("attachments") or []) if a]
        out = str(t_instruct_worker(wid, text, now=(mode == "recall"), attachments=atts or None))
        if out.startswith("Error: worker") and "not found" in out:
            self._deny(404, out)
            return True
        if not out.startswith("[INSTRUCT]"):
            self._deny(409, out)
            return True
        _s.mark_hud_cache_stale()
        self.send_json({"ok": True, "worker_id": wid, "mode": mode, "result": out})
        return True

    return False
