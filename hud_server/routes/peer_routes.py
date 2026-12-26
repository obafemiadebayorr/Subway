"""GET /api/peer/* and /api/peers/* route handlers (extracted from hud_server.handlers)."""
from __future__ import annotations

import json
import os
import re
import urllib.parse
from typing import Any, Dict, List

import server as _s
import threads
from network import pairing as pairing
from threads import state as thread_state


def handle_get_peer_routes(self, path, query) -> bool:
    """Handle peer routes; return True if this request was answered here."""
    if path == "/api/peers/activity":
        # HUD-side proxy for a linked station's activity (Devices page frame screen).
        # Reuses the peer grant-checked routes; no new grant.
        if not self._gate(api=True):
            return True
        if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
            self._deny(403, "pairing needs a full-access device")
            return True
        from network import peers as _peers
        peer_id = (query.get("peer_id") or [""])[0]
        track = (query.get("track") or ["main"])[0] or "main"
        target = next((p for p in _peers.list_peers() if p.get("peer_id") == peer_id), None)
        if not target:
            self.send_json({"error": "no such peer"}, status=404)
            return True
        qs = urllib.parse.urlencode({"track": track})
        # fresh=1 (the page was opened or shown again) skips the remembered "offline" and asks the station now.
        fresh = (query.get("fresh") or [""])[0] in ("1", "true")
        st = _peers.call(peer_id, "GET", "/api/peer/station", timeout=8, fresh=fresh)
        coord = _peers.call(peer_id, "GET", "/api/peer/coordination?" + qs, timeout=8, fresh=fresh)
        out = {"peer_id": peer_id, "ok": False}
        if st.get("status") == 200 and isinstance(st.get("data"), dict):
            out["station"] = st["data"].get("station") or st["data"]
            _peers.note_peer_telemetry(peer_id, (out["station"] or {}).get("telemetry"), st["data"].get("now"))
        else:
            out["station_error"] = st.get("error") or f"status {st.get('status')}"
        if coord.get("status") == 200 and isinstance(coord.get("data"), dict):
            out["coordination"] = coord["data"]
            out["ok"] = True
        else:
            out["coordination_error"] = coord.get("error") or f"status {coord.get('status')}"
            out["ok"] = bool(out.get("station"))
        self.send_json(out)
        return True

    if path == "/api/peer/ide":
        # This station's IDE snapshot for linked peers (grant: ide=read).
        if not self._gate(api=True):
            return True
        import ide_state as _ide
        self.send_json(_ide.read_snapshot())
        return True

    if path in ("/api/peers/ide", "/api/peers/file"):
        # Viewer-side proxies: pull a linked station's IDE snapshot or a shared file through the tunnel.
        if not self._gate(api=True):
            return True
        if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
            self._deny(403, "pairing needs a full-access device")
            return True
        from network import peers as _peers
        peer_id = (query.get("peer_id") or [""])[0]
        target = next((p for p in _peers.list_peers() if p.get("peer_id") == peer_id), None)
        if not target:
            self.send_json({"error": "no such peer"}, status=404)
            return True
        if path == "/api/peers/ide":
            res = _peers.call(peer_id, "GET", "/api/peer/ide", timeout=8)
            if res.get("status") != 200:
                self.send_json({"error": res.get("error") or f"status {res.get('status')}",
                                "status": res.get("status")}, status=res.get("status") or 502)
                return True
            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            data["peer_id"] = peer_id
            self.send_json(data)
            return True
        fpath = (query.get("path") or [""])[0]
        if not fpath:
            self.send_json({"error": "path is required"}, status=400)
            return True
        # Read the peer's shared file whole (bounded): /api/peer/file chunks at 256 KB.
        import base64 as _b64
        buf = b""
        off = 0
        size = None
        got_eof = False
        for _ in range(8):  # ~2 MB ceiling for the IDE preview
            res = _peers.call(peer_id, "GET", "/api/peer/file?" + urllib.parse.urlencode({"path": fpath, "offset": off}), timeout=15)
            if res.get("status") != 200:
                self.send_json({"error": ((res.get("data") or {}).get("error") if isinstance(res.get("data"), dict) else None) or res.get("error") or f"status {res.get('status')}",
                                "status": res.get("status")}, status=res.get("status") or 502)
                return True
            d = res.get("data") if isinstance(res.get("data"), dict) else {}
            size = d.get("size", size)
            try:
                chunk = _b64.b64decode(d.get("data") or "")
            except Exception:
                chunk = b""
            buf += chunk
            off += len(chunk)
            if d.get("eof"):
                got_eof = True
                break
        try:
            text = buf.decode("utf-8", errors="replace")
        except Exception:
            text = ""
        self.send_json({"path": fpath, "content": text, "size": size, "truncated": not got_eof})
        return True

    if path == "/api/peer/hello":
        if not self._gate(api=True):
            return True
        import socket
        from core import subway_home
        p = os.path.join(subway_home.subway_dir(), "tunnel", "station.json")
        try:
            with open(p, "r", encoding="utf-8") as fh:
                info = json.load(fh)
        except (OSError, ValueError):
            info = {}
        from core import station
        payload = {
            "ok": True,
            "station": socket.gethostname(),
            "station_name": station.get_display_name(),
            "display_name": station.get_person_name(),
            "sid": (info.get("sid") if isinstance(info, dict) else None),
        }
        lan_addr = (os.environ.get("SUBWAY_LAN_LISTEN") or "").strip()
        if lan_addr:
            payload["lan_addr"] = lan_addr
        try:
            from network import reachability as reachability
            _ms = reachability.get_primary_mac_and_subnet()
            for _k in ("mac", "subnet"):
                if _ms.get(_k):
                    payload[_k] = _ms[_k]
        except Exception:
            pass
        self.send_json(payload)
        return True

    if path in ("/api/peer/chats", "/api/peer/read_chat", "/api/peer/search_chat"):
        if not self._gate(api=True):
            return True
        from network import peers as _peers
        from cli_tools import chats as _chats
        q1 = lambda k, d="": (query.get(k, [d])[0] or d)
        if path == "/api/peer/chats":
            try:
                lim = min(50, max(1, int(q1("limit", "15"))))
            except ValueError:
                lim = 15
            cs = [c for c in _s.all_chats("all") if not threads.is_chat_excluded(c, base_dir=_s.SUBWAY_DIR)]
            needle = q1("query").lower()
            if needle:
                cs = [c for c in cs if needle in " ".join(str(c.get(k) or "") for k in
                                                          ("title", "first_prompt", "last_prompt", "tab_name")).lower()]
            cs.sort(key=lambda c: (bool(c.get("open")), _s.sort_key_ts(c.get("updated"))), reverse=True)
            first_alias: Dict[str, str] = {}
            for alias, cid in _s.load_aliases().items():
                first_alias.setdefault(str(cid), alias)
            try:
                from transplant import engine as _teng_cur
            except Exception:
                _teng_cur = None
            def _cur(cid, src=""):
                if not _teng_cur:
                    return str(src or "")
                try:
                    _, _rec = _teng_cur.conversation_for(cid)
                    _seg = _teng_cur.current_segment(_rec) if _rec else None
                    return str((_seg or {}).get("provider") or src or "")
                except Exception:
                    return str(src or "")
            self.send_json({"chats": [{"id": c.get("id"), "alias": first_alias.get(str(c.get("id")), ""),
                                       "title": c.get("title") or "", "source": c.get("source") or "",
                                       "current": _cur(str(c.get("id") or ""), c.get("source") or ""),
                                       "updated": c.get("updated")} for c in cs[:lim]]})
            return True
        if path == "/api/peer/search_chat":
            try:
                lim = min(10, max(1, int(q1("limit", "5"))))
            except ValueError:
                lim = 5
            self.send_json({"text": _chats.t_search_chat(quote=q1("quote"), limit=lim, peers_too=False)})
            return True
        mode = q1("mode", "recent")
        if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER:
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            if me and _peers.effective_grants(me).get("chats") == "decisions":
                mode = "decisions"
        try:
            turns = int(q1("turns", "6"))
        except ValueError:
            turns = 6
        try:
            text = _chats.t_read_chat(q1("chat_id"), mode=mode, turns=turns, since=q1("since"),
                                      anchor_text=q1("anchor_text"), local_only=True)
        except ValueError as e:
            self.send_json({"error": str(e)}, status=400)
            return True
        self.send_json({"text": text})
        return True

    if path == "/api/peer/thread_export":
        if not self._gate(api=True):
            return True
        import hashlib
        from network import peers as _peers
        from transplant import ir as _ir

        tid = query.get("id", [""])[0].strip()
        if not tid:
            self.send_json({"error": "missing thread id"}, status=400)
            return True

        chat = None
        for c in _s.all_chats("all"):
            if str(c.get("id") or "") == tid:
                chat = c
                break

        if not chat:
            self.send_json({"error": "thread not found"}, status=404)
            return True

        try:
            ir_conv = _ir.from_chat(chat)
        except Exception as e:
            self.send_json({"error": f"failed to export ir: {e}"}, status=500)
            return True

        seen_files = set()
        for f in chat.get("files") or []:
            if f:
                seen_files.add(f)
        for turn in ir_conv.get("turns", []):
            for f in turn.get("files", []):
                if f:
                    seen_files.add(f)
        for turn in chat.get("turns", []):
            for f in turn.get("files", []):
                if f:
                    seen_files.add(f)
        attachments = [{"path": f} for f in sorted(seen_files)]

        raw_bytes = json.dumps(ir_conv, sort_keys=True).encode("utf-8")
        content_hash = hashlib.sha256(raw_bytes).hexdigest()

        q_archive = query.get("archive", ["0"])[0].strip() in ("1", "true", "yes")
        archived = False
        if q_archive:
            allowed_archive = True
            if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER:
                me = _peers.by_device(getattr(self, "_device_id", "") or "")
                if not me or _peers.effective_grants(me).get("threads") != "pen":
                    allowed_archive = False
            if allowed_archive:
                try:
                    thread_state.apply_action(_s.SUBWAY_DIR, tid, "archive")
                    archived = True
                    _s.mark_hud_cache_stale()
                except Exception:
                    archived = False

        payload = {"ok": True, "id": tid, "ir": ir_conv, "attachments": attachments, "sha256": content_hash, "archived": archived}
        self.send_json(payload)
        return True

    if path == "/api/peer/worker":
        if not self._gate(api=True):
            return True
        from network import peers as _peers
        wid = query.get("id", [""])[0]
        meta = _s._load_worker(wid) if re.fullmatch(r"worker_[0-9a-f]{6,}", wid or "") else None
        if not meta:
            self.send_json({"error": "no such worker"}, status=404)
            return True
        if pairing._normalise_scope(getattr(self, "_scope", "full")) == pairing.SCOPE_PEER:
            me = _peers.by_device(getattr(self, "_device_id", "") or "")
            mine = me and (meta.get("origin") or {}).get("peer_id") == me.get("peer_id")
            if not me or (_peers.effective_grants(me).get("events") == "own" and not mine):
                self.send_json({"error": "not shared with this station"}, status=403)
                return True
        try:
            meta = _s._update_worker_status(meta)
        except Exception:
            pass
        report = str(meta.get("report") or meta.get("final_report") or "")[:4000]
        try:
            pending = [{"id": p.get("id"), "tool": p.get("tool"),
                        "detail": str(p.get("detail") or "")[:300],
                        "created_at": p.get("created_at")}
                       for p in _s._pending_permissions() if p.get("worker_id") == wid]
        except Exception:
            pending = []
        reason = ""
        if str(meta.get("status") or "") in ("failed", "stopped", "timeout"):
            try:
                tail = _s._log_tail(_s._log_file(wid), 400)
                for line in reversed(tail.splitlines()):
                    line = line.strip()
                    if line and line.startswith("["):
                        reason = line[:200]
                        break
            except Exception:
                reason = ""
        self.send_json({k: meta.get(k) for k in ("id", "status", "role", "provider", "model", "spent", "created_at",
                                                 "started_at", "finished_at", "origin")} | {"report": report,
                                                                                          "pending_permissions": pending,
                                                                                          "reason": reason} | {"has_patch": bool(meta.get("remote_patch"))})
        return True

    if path in ("/api/peer/files", "/api/peer/file"):
        if not self._gate(api=True):
            return True
        from network import peers as _peers
        me = _peers.by_device(getattr(self, "_device_id", "") or "")
        if not me:
            self._deny(403, "only linked stations use this route")
            return True
        defaults = sorted({str(c.get("project") or "") for c in _s.all_chats("all") if c.get("project")})
        roots = _peers.roots_for(me, defaults)
        raw = query.get("path", [""])[0]
        if path == "/api/peer/files" and not raw:
            self.send_json({"roots": roots})
            return True
        real = _peers.safe_path(raw, roots)
        if not real:
            self._deny(403, "outside the folders this station shares")
            return True
        if path == "/api/peer/files":
            if not os.path.isdir(real):
                self.send_json({"error": "not a folder"}, status=400)
                return True
            self.send_json({"path": real, "entries": _peers.list_dir(real)})
            return True
        cap = _peers.file_cap_for(me)
        if not os.path.isfile(real) or os.path.getsize(real) > cap:
            self.send_json({"error": "not a file, or over the {}-byte file cap".format(cap)}, status=400)
            return True
        try:
            off = max(0, int(query.get("offset", ["0"])[0]))
        except (ValueError, TypeError):
            off = 0
        # H6: a receiver asks for the sha256 of a prefix to verify a resume.
        verify = None
        if "verify" in query:
            try:
                verify = max(0, int(query.get("verify", ["0"])[0]))
            except (ValueError, TypeError):
                verify = None
        if off == 0:
            try:
                import security.audit as _audit
                _audit.record({"peer_id": me.get("peer_id"), "name": me.get("name")}, "peer.file.read", {"path": real}, peer_station=me.get("name"))
            except Exception:
                pass
        self.send_json(_peers.read_chunk(real, off, verify_prefix=verify))
        return True

    if path == "/api/peer/vfs_read":
        if not self._gate(api=True):
            return True
        from network import peers as _peers
        from system import vfs as _vfs
        me = _peers.by_device(getattr(self, "_device_id", "") or "")
        if not me:
            self._deny(403, "only linked stations use this route")
            return True
        if str(me.get("relation") or "partner") != "own" or _peers.effective_grants(me).get("files") not in ("read", "send"):
            self._deny(403, "remote vfs_read requires an own station link")
            return True
        raw_path = str(query.get("path", [""])[0] or "").strip()
        if not raw_path:
            self._deny(400, "path is required")
            return True
        try:
            s_line = int(query.get("start_line", ["1"])[0] or "1")
        except (TypeError, ValueError):
            self._deny(400, "invalid start_line")
            return True
        if s_line < 1:
            self._deny(400, "start_line must be >= 1")
            return True
        raw_end = query.get("end_line", [""])[0]
        if raw_end != "":
            try:
                e_line = int(raw_end)
            except (TypeError, ValueError):
                self._deny(400, "invalid end_line")
                return True
            if e_line < s_line:
                self._deny(400, "end_line must be >= start_line")
                return True
        else:
            e_line = s_line + 500 - 1
        defaults = sorted({str(c.get("project") or "") for c in _s.all_chats("all") if c.get("project")})
        roots = _peers.roots_for(me, defaults)
        real = _peers.safe_path(raw_path, roots, must_exist=True)
        if not real:
            self._deny(403, "outside the folders this station shares")
            return True
        if not os.path.isfile(real) or os.path.getsize(real) > _peers.MAX_FILE:
            self.send_json({"error": "not a file, or too large"}, status=400)
            return True
        with open(real, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines(keepends=True)
        total_lines = len(lines)
        sliced = lines[s_line - 1:e_line]
        max_bytes = 65536
        selected = []
        used_bytes = 0
        hit_cap = False
        for ln in sliced:
            ln_bytes = ln.encode("utf-8", errors="replace")
            if used_bytes + len(ln_bytes) > max_bytes:
                if not selected:
                    selected.append(ln_bytes[:max_bytes].decode("utf-8", errors="replace"))
                hit_cap = True
                break
            selected.append(ln)
            used_bytes += len(ln_bytes)
        text = "".join(selected)
        actual_end = (s_line + len(selected) - 1) if selected else (s_line - 1)
        truncated = hit_cap or (actual_end < total_lines)
        sha = _vfs._sha_file(real)
        try:
            import security.audit as _audit
            _audit.record(
                {"kind": "peer", "id": str(me.get("peer_id") or ""), "name": str(me.get("name") or "")},
                "peer.remote_read",
                {"path": real, "lines": f"{s_line}-{actual_end}"},
                peer_station=me.get("name"),
            )
        except Exception:
            pass
        self.send_json({
            "ok": True,
            "path": real,
            "content": text,
            "sha256": sha,
            "total_lines": total_lines,
            "start_line": s_line,
            "end_line": actual_end,
            "truncated": truncated,
        })
        return True

    if path in ("/api/peer/swarm/manifest", "/api/peer/swarm/bundle"):
        if not self._gate(api=True):
            return True
        from network import peers as _peers
        me = _peers.by_device(getattr(self, "_device_id", "") or "")
        if not me:
            self._deny(403, "only linked stations use this route")
            return True
        known = sorted({str(c.get("project") or "") for c in _s.all_chats("all") if c.get("project")})
        proj = _peers.resolve_project(query.get("project", [""])[0], known, os.environ.get("SUBWAY_PROJECT_DIR", "") or os.getcwd())
        repo = _peers.swarm_repo(proj) if proj else ""
        if not repo:
            self._deny(400, "no matching project on this station")
            return True
        if path.endswith("/manifest"):
            try:
                req = max(0, int(query.get("max_tokens", ["0"])[0]))
            except ValueError:
                req = 0
            status, body = _peers.swarm_manifest(me, repo, _s.load_locks() or {}, req)
            try:
                import security.audit as _audit
                _audit.record({"peer_id": me.get("peer_id"), "name": me.get("name")}, "peer.swarm.checkout", {"repo": repo}, peer_station=me.get("name"))
            except Exception:
                pass
            self.send_json(body, status=status)
            return True
        real = _peers.swarm_bundle_file(query.get("head", [""])[0])
        if not real:
            self.send_json({"error": "no such bundle"}, status=404)
            return True
        try:
            off = max(0, int(query.get("offset", ["0"])[0]))
        except ValueError:
            off = 0
        self.send_json(_peers.read_chunk(real, off))
        return True

    if path in ("/api/peer/skills", "/api/peer/skill"):
        if not self._gate(api=True):
            return True
        from network import peers as _peers
        me = _peers.by_device(getattr(self, "_device_id", "") or "")
        if not me:
            self._deny(403, "only linked stations use this route")
            return True
        if _peers.effective_grants(me).get("skills") != "read":
            self._deny(403, "this station has not granted skills")
            return True
        import skills as _skills
        line = query.get("line", [""])[0]
        if path == "/api/peer/skills":
            q = query.get("query", [""])[0].lower()
            rows = _skills._all_entries() if line else _skills.index_skills()
            out = [{"name": e.get("name"), "description": str(e.get("description") or "")[:300],
                    "line": e.get("line"), "version": e.get("version"), "has_scripts": bool(e.get("scripts"))}
                   for e in rows
                   if (not line or e.get("line") == line)
                   and (not q or q in str(e.get("name") or "").lower() or q in str(e.get("description") or "").lower())]
            self.send_json({"skills": out[:300]})
            return True
        ent = _skills.find_skill(query.get("name", [""])[0], line=line)
        if not ent:
            self.send_json({"error": "no such skill"}, status=404)
            return True
        self.send_json({"name": ent.get("name"), "line": ent.get("line"), "version": ent.get("version"),
                        "body": _skills.read_skill_body(ent), "instructions_only": True})
        return True

    if path in ("/api/peers/chats", "/api/peers/read_chat"):
        if not self._gate(api=True):
            return True
        if pairing._normalise_scope(getattr(self, "_scope", "full")) != pairing.SCOPE_FULL:
            self._deny(403, "pairing needs a full-access device")
            return True
        from network import peers as _peers
        if path == "/api/peers/chats":
            try:
                lim = min(50, max(1, int(query.get("limit", ["20"])[0])))
            except ValueError:
                lim = 20
            groups: Dict[str, Dict[str, Any]] = {}
            for r in _peers.remote_chats("", lim):
                g = groups.setdefault(r["peer_id"], {"station": r["station"], "peer_id": r["peer_id"],
                                                     "offline": False, "denied": False, "chats": []})
                if r.get("offline"):
                    g["offline"] = not r.get("denied")
                    g["denied"] = bool(r.get("denied"))
                else:
                    g["chats"].append({k: r.get(k) for k in ("id", "alias", "title", "source", "updated")})
            self.send_json({"stations": list(groups.values())})
            return True
        from cli_tools import chats as _chats
        cid = query.get("id", [""])[0]
        mode = query.get("mode", ["decisions"])[0]
        if mode not in ("recent", "outline", "full", "decisions"):
            mode = "decisions"
        if not _peers.split_remote(cid):
            self.send_json({"error": "not a chat on a linked station"}, status=400)
            return True
        self.send_json({"text": _chats.t_read_chat(cid, mode=mode, turns=8)})
        return True
    return False
