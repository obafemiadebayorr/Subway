"""Landing, ship, diff and DAG routes (extracted from hud_server.handlers)."""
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


def handle_get_landing_routes(self, path, query) -> bool:
    """Handle landing GET routes; return True if answered here."""
    if path == "/api/ship/preflight":
        if not self._gate(api=True):
            return True
        project = (query.get("project") or [""])[0]
        lane = (query.get("lane") or [""])[0]
        tests_param = (query.get("tests") or ["0"])[0]
        run_tests = tests_param in ("1", "true", "yes")
        worktree = None
        if lane:
            try:
                from workers import lanes as lanes
                worktree = lanes.get(project, lane)["worktree"]
            except Exception:
                worktree = None
        if not worktree:
            worktree = _default_git_repo()
        from landing import ship_preflight as ship_preflight
        res = ship_preflight.run(worktree, run_tests=run_tests)
        self.send_json(res)
        return True

    if path == "/api/ship/state":
        if not self._gate(api=True):
            return True
        project = (query.get("project") or [""])[0]
        lane = (query.get("lane") or [""])[0]
        if not lane:
            self.send_json({"error": "lane is required"}, 400)
            return True
        from landing import ship_flow as ship_flow
        try:
            self.send_json(ship_flow.state(project or _default_git_repo(), lane))
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)
        return True

    if path == "/api/dags":
        try:
            self.send_json(dags_payload())
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)
        return True

    if path == "/api/landing":
        if not self._gate(api=True):
            return True
        from landing import conflicts as land_conflicts
        from landing import queue as landing_queue
        cfg = _s._load_json("config.json") or {}
        repo = _default_git_repo()
        st = git_cache.cached_git(
            ("landing_status", repo), 10.0,
            lambda r=repo: subprocess.run(["git", "-C", r, "status", "--porcelain"], capture_output=True, text=True, timeout=3),
            default=None, sync_on_miss=True,
        )
        dirty = len([ln for ln in (st.stdout if st and st.returncode == 0 else "").splitlines() if ln.strip()]) if st else 0
        br = git_cache.cached_git(
            ("landing_refs", repo), 10.0,
            lambda r=repo: subprocess.run(["git", "-C", r, "for-each-ref", "--format=%(refname:short)", "refs/heads/subway/"], capture_output=True, text=True, timeout=3),
            default=None, sync_on_miss=True,
        )
        live_branches = [ln.strip() for ln in (br.stdout if br and br.returncode == 0 else "").splitlines() if ln.strip()] if br else None
        self.send_json({"queue": landing_queue.list_queue(),
                        "conflicts": land_conflicts.list_conflicts(_s.SUBWAY_DIR),
                        "land_mode": str(cfg.get("land_mode") or "merge"),
                        "working_changes": dirty,
                        "live_branches": live_branches})
        return True

    if path == "/api/landing/diff":
        if not self._gate(api=True):
            return True
        code, body = _landing_diff(query)
        self.send_json(body, code)
        return True

    if path == "/api/landing/diff/stream":
        if not self._gate(api=True):
            return True
        self._stream_diff(query)
        return True

    return False


def handle_post_landing_routes(self, path, payload) -> bool:
    """Handle landing POST routes; return True if answered here."""
    if path == "/api/landing/resolve":
        from landing import resolver as land_resolver
        self.send_json({"result": land_resolver.t_resolve_conflict(str(payload.get("id", "")),
                                                                   provider=str(payload.get("provider") or "pi"))})
        return True

    if path == "/api/landing/drop":
        from landing import conflicts as land_conflicts
        ok = land_conflicts.resolve(_s.SUBWAY_DIR, str(payload.get("id", "")), "dropped", note="dropped in the HUD")
        self.send_json({"result": "Dropped. The branch is kept." if ok else "Error: unknown overlap"})
        return True

    if path == "/api/ship/start":
        from landing import ship_flow as ship_flow
        p = str(payload.get("project") or "").strip() or _default_git_repo()
        lane = str(payload.get("lane") or "").strip()
        if not lane:
            self.send_json({"error": "lane is required"}, 400)
            return True
        try:
            self.send_json(ship_flow.start(p, lane))
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)
        return True

    if path == "/api/ship/advance":
        from landing import ship_flow as ship_flow
        p = str(payload.get("project") or "").strip() or _default_git_repo()
        lane = str(payload.get("lane") or "").strip()
        step = str(payload.get("step") or "").strip()
        confirm = bool(payload.get("confirm", False))
        if not lane or not step:
            self.send_json({"error": "lane and step are required"}, 400)
            return True
        try:
            self.send_json(ship_flow.advance(p, lane, step, confirm=confirm))
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)
        return True

    if path in ("/api/landing/merge", "/api/landing/discard"):
        act = "merge" if path.endswith("/merge") else "discard"
        code, body = _settle_worker_branch(str(payload.get("worker_id") or payload.get("id") or ""), act)
        self.send_json(body, code)
        return True

    return False
