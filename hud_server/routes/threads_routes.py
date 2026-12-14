"""GET /api/chats and GET /api/threads route handler with Stale-While-Revalidate caching.

Extracted from hud_server.handlers to shrink the monolith and eliminate 1-3s GIL stalls
when multiple HUD views open or refresh simultaneously.
"""
from __future__ import annotations

import contextlib
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import server as _s
import threads
from threads import state as thread_state
from hud_server import handlers as _h

_THREADS_CACHE: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
_THREADS_LOCK = threading.Lock()
_THREADS_FRESH_TTL = 5.0
_THREADS_STALE_TTL = 30.0

# Shared base snapshot for ALL /api/threads + /api/chats variants.
# The expensive work is the full chat scan (all_chats) + worker scan (_all_workers);
# every (source, include_subagents) variant filters/slices from the SAME warm snapshot.
_SNAPSHOT_CACHE: Dict[Tuple[str, bool], Dict[str, Any]] = {}
_SNAPSHOT_LOCK = threading.Lock()
_SNAPSHOT_FRESH_TTL = 5.0
_SNAPSHOT_STALE_TTL = 30.0


def invalidate_threads_cache() -> None:
    """Drop every cached /api/chats + /api/threads payload and base snapshot.

    Called after any thread mutation (delete / delete_permanent / archive / rename / ...)
    so the next read rebuilds from disk instead of serving a stale list inside the
    5s-fresh / 30s-stale-while-revalidate window.
    """
    with _THREADS_LOCK:
        _THREADS_CACHE.clear()
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_CACHE.clear()


def _drop_moved(chats):
    return _h._drop_moved(chats)


def _child_threads_by_parent():
    return _h._child_threads_by_parent()


def _is_starting_chat(cid, src=""):
    return _h._is_starting_chat(cid, src)


def _epoch(v):
    return _h._epoch(v)


def _snapshot_key(source: str, include_subagents: bool) -> Tuple[str, bool]:
    return (str(source or "all"), bool(include_subagents))


def _load_base_snapshot(source: str, include_subagents: bool) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """The expensive part: full chat scan + worker scan, normalised once for all variants."""
    chats = _s.all_chats(source, include_subagents=include_subagents)
    chats = _drop_moved(chats)
    chats.sort(key=lambda c: (bool(c.get("open")), _s.sort_key_ts(c.get("updated"))), reverse=True)
    all_workers = _s._all_workers()
    return chats, all_workers


def _refresh_snapshot_bg(key: Tuple[str, bool]) -> None:
    try:
        chats, workers = _load_base_snapshot(*key)
        with _SNAPSHOT_LOCK:
            ent = _SNAPSHOT_CACHE.setdefault(key, {"at": 0.0, "chats": None, "workers": None, "busy": False})
            ent["chats"] = chats
            ent["workers"] = workers
            ent["at"] = time.monotonic()
    finally:
        with _SNAPSHOT_LOCK:
            ent = _SNAPSHOT_CACHE.get(key)
            if ent is not None:
                ent["busy"] = False


def _get_base_snapshot(source: str, include_subagents: bool) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Stale-while-revalidate base snapshot shared by every /api/threads + /api/chats variant.

    - Fresh (< 5 s): return immediately.
    - Stale (5-30 s): return last snapshot immediately and kick off one background refresh.
    - Cold (no snapshot yet or > 30 s): build synchronously once.
    """
    key = _snapshot_key(source, include_subagents)
    now = time.monotonic()
    with _SNAPSHOT_LOCK:
        ent = _SNAPSHOT_CACHE.get(key)
        if ent is not None and ent.get("chats") is not None:
            age = now - ent["at"]
            if age < _SNAPSHOT_FRESH_TTL:
                return ent["chats"], ent["workers"]
            if age < _SNAPSHOT_STALE_TTL:
                if not ent["busy"]:
                    ent["busy"] = True
                    threading.Thread(target=_refresh_snapshot_bg, args=(key,), name="hud-threads-snapshot-swr", daemon=True).start()
                return ent["chats"], ent["workers"]
    chats, workers = _load_base_snapshot(*key)
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_CACHE[key] = {"at": time.monotonic(), "chats": chats, "workers": workers, "busy": False}
    return chats, workers


def prewarm_threads(source: str = "all", include_subagents: bool = False) -> None:
    """Pre-warm the shared base snapshot + default /api/threads payload so the first request is warm."""
    source = str(source or "all")
    include_subagents = bool(include_subagents)
    chats, workers = _load_base_snapshot(source, include_subagents)
    key = _snapshot_key(source, include_subagents)
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_CACHE[key] = {"at": time.monotonic(), "chats": chats, "workers": workers, "busy": False}
    # Warm the per-variant payload cache for the common default shapes.
    snap_at = time.monotonic()
    for path in ("/api/threads", "/api/chats"):
        for scope in ("all", "subway"):
            cache_key = (path, scope, source, include_subagents, "", False, 200)
            try:
                val = _build_threads_payload(*cache_key)
            except Exception:
                continue
            with _THREADS_LOCK:
                _THREADS_CACHE[cache_key] = {"at": snap_at, "val": val, "busy": False}
    # /api/chats?limit=50 style
    try:
        cache_key = ("/api/chats", "all", source, include_subagents, "", False, 50)
        val = _build_threads_payload(*cache_key)
        with _THREADS_LOCK:
            _THREADS_CACHE[cache_key] = {"at": snap_at, "val": val, "busy": False}
    except Exception:
        pass


def _build_threads_payload(
    path: str,
    scope: str,
    source: str,
    include_subagents: bool,
    project_filter: str,
    open_only: bool,
    limit: int,
) -> Dict[str, Any]:
    aliases: Dict[str, List[str]] = {}
    for alias, chat_id in _s.load_aliases().items():
        aliases.setdefault(str(chat_id), []).append(alias)
    # Shared warm snapshot (5s fresh / 30s stale-while-revalidate); filtered/sliced per variant below.
    chats, all_workers = _get_base_snapshot(source, include_subagents)
    used_chats = threads.load_used_chats(_s.SUBWAY_DIR)
    chat_workers: Dict[str, List[Dict[str, Any]]] = {}
    for w in all_workers:
        root = str(w.get("thread_root") or w.get("launched_by") or "")
        if root:
            w_info = {
                "id": w.get("id"),
                "role": w.get("role") or "",
                "status": w.get("status") or "",
                "model": w.get("model") or "",
                "provider": w.get("provider") or "",
                "tokens": w.get("tokens") or (w.get("usage", {}).get("input", 0) + w.get("usage", {}).get("output", 0)),
                "spent": w.get("spent") or w.get("budget", {}).get("max_tokens"),
                "verdict": w.get("verdict"),
                "verdict_reason": w.get("verdict_reason"),
                "created_at": w.get("created_at"),
                "finished_at": w.get("completed_at"),
                "parent_id": w.get("parent_id") or w.get("triggered_by") or "",
                "summary": w.get("start_note") or w.get("summary") or w.get("role") or "",
            }
            chat_workers.setdefault(root, []).append(w_info)
    thread_overrides = _s._load_json("thread_settings.json")
    thread_meta_all = thread_state.load_all(_s.SUBWAY_DIR)

    def _thread_requester(chat, w_list):
        """The station that asked for this thread's work, else the chat itself."""
        for w in w_list:
            who = str(w.get("requested_by") or "").strip()
            if who:
                return who
        return str(chat.get("requested_by") or chat.get("id") or "unknown")

    def _thread_payers(w_list):
        """Providers whose quota paid for this thread, most-used first."""
        counts = {}
        for w in w_list:
            prov = str(w.get("paid_by") or w.get("provider") or "").strip()
            if prov:
                counts[prov] = counts.get(prov, 0) + 1
        if not counts:
            return "unknown"
        return ", ".join(p for p, _ in sorted(counts.items(), key=lambda kv: -kv[1]))

    _cfg = _s._load_json("config.json")
    prices = (_cfg.get("model_prices") if isinstance(_cfg, dict) else None) or {}
    def _thread_cost(w_list, chat=None):
        """USD for this thread's workers, or None when no price is known.

        Two sources, in order: a provider-reported cost_usd, then tokens
        priced from config.json -> model_prices (USD per 1M tokens, e.g.
        {"claude-opus-5-5": {"input": 15, "output": 75}}). Prices are
        config, never hardcoded, so a new model or a price change needs no
        code edit. Subscription-only providers report no price and stay
        None rather than showing a made-up number.
        """
        total = 0.0
        seen = False
        for w in w_list:
            cost = w.get("cost_usd")
            if isinstance(cost, (int, float)):
                total += float(cost)
                seen = True
                continue
            price = prices.get(str(w.get("model") or "")) or prices.get(str(w.get("model_used") or ""))
            usage = w.get("usage") or {}
            if isinstance(price, dict) and isinstance(usage, dict):
                inp = float(usage.get("input") or 0)
                out = float(usage.get("output") or 0)
                total += (inp * float(price.get("input") or 0) + out * float(price.get("output") or 0)) / 1_000_000.0
                seen = True
        if not seen and chat:
            # No per-worker usage (some providers report none): price the
            # thread's own token count when a price exists for its model.
            price = prices.get(str(chat.get("model") or ""))
            tokens = chat.get("tokens")
            if isinstance(price, dict) and isinstance(tokens, (int, float)) and tokens:
                # Transcript tokens are mostly input; use the input rate.
                total += float(tokens) * float(price.get("input") or 0) / 1_000_000.0
                seen = True
        return round(total, 4) if seen else None

    def _lifecycle(w_list, chat, meta):
        """Working / monitoring / done / snoozed / settled, from workers then user state."""
        if meta.get("settled") or meta.get("archived"):
            return "settled"
        if meta.get("snoozed_until") and float(meta["snoozed_until"]) > time.time():
            return "snoozed"
        if any(w.get("status") in ("launching", "running", "pending_approval", "stopping") for w in w_list):
            return "working"
        if w_list:
            return "monitoring"
        return "monitoring" if chat.get("open") else "done"

    def _activity(w_list):
        """The verb this thread is doing right now."""
        live = next((w for w in w_list if w.get("status") in ("launching", "running", "pending_approval")), None)
        if not live:
            return "idle"
        if live.get("status") == "pending_approval":
            return "waiting"
        role = str(live.get("role") or "").lower()
        if "plan" in role or "architect" in role or "overseer" in role:
            return "planning"
        if "review" in role or "verif" in role:
            return "reviewing"
        return "building"

    def _override_mode(cid: str) -> Optional[str]:
        entry = thread_overrides.get(str(cid or ""))
        mode = entry.get("permission_mode") if isinstance(entry, dict) else None
        return mode if mode in _s.PERMISSION_MODES else None

    thread_by_conv: Dict[str, Dict[str, Any]] = {}
    try:
        from threads import spawn as _spawn_map
        for _tid, _ent in (_spawn_map.registry() or {}).items():
            if not isinstance(_ent, dict):
                continue
            _wid = str(_ent.get("worker_id") or "").strip()
            _wrec = _s._load_worker(_wid) if _wid else None
            if not isinstance(_wrec, dict):
                _wrec = {}
            _conv = str(_ent.get("conversation") or "").strip()
            if not _conv:
                _conv = str(_wrec.get("conversation") or "").strip()
            if not _conv:
                for _rwid in reversed(list(_ent.get("runs") or [])):
                    _rw = _s._load_worker(str(_rwid or "").strip())
                    if isinstance(_rw, dict):
                        _rc = str(_rw.get("conversation") or "").strip()
                        if _rc:
                            _conv = _rc
                            if not _wrec:
                                _wrec = _rw
                            break
            if _conv and (_ent.get("kind") or _wrec.get("spawned_thread") or _wrec.get("thread_kind")):
                thread_by_conv[_conv] = {
                    "thread_id": str(_tid),
                    "thread_kind": str(_wrec.get("thread_kind") or _ent.get("kind") or "sub-workers"),
                    "worker_meta": _wrec,
                }
    except Exception:
        pass

    thread_items = []
    for c in chats:
        cid = str(c.get("id") or "")
        w_list = chat_workers.get(cid, [])
        in_used = cid in used_chats
        used_subway = in_used or len(w_list) > 0
        used_val = used_chats.get(cid)
        used_at = used_val.get("last_used") if isinstance(used_val, dict) else None
        ov_dict = thread_overrides.get(cid, {}) if isinstance(thread_overrides.get(cid), dict) else {}
        meta = thread_meta_all.get(cid) or thread_state.public(None)
        if meta.get("deleted"):
            continue
        t_info = thread_by_conv.get(cid)
        is_thread = t_info is not None
        row = {
            "source": c.get("source"), "id": cid, "title": meta.get("title") or c.get("title"),
            "meta": meta,
            "lifecycle": _lifecycle(w_list, c, meta),
            "activity": _activity(w_list),
            # Who asked for this thread's work and whose quota paid for it:
            # aggregate from the thread's workers (they record both at spawn).
            "requested_by": _thread_requester(c, w_list),
            "paid_by": _thread_payers(w_list),
            "cost_usd": _thread_cost(w_list, c),
            "project": c.get("project"), "updated": c.get("updated"), "open": bool(c.get("open")),
            "tab_name": c.get("tab_name"), "worker": False if is_thread else bool(c.get("worker")),
            "thread": is_thread,
            "subagent": bool(c.get("subagent")), "parent": c.get("parent") or "",
            "surface": c.get("surface") or "", "model": c.get("model") or "",
            "tokens": c.get("tokens"), "usage": c.get("usage"),
            "aliases": aliases.get(cid, []),
            "permission_override": _override_mode(cid),
            "terminal_override": ov_dict.get("terminal_mode"),
            "budget_override": ov_dict.get("budget_tokens"),
            "compaction_override": ov_dict.get("compaction"),
            "thread_settings": ov_dict,
            "used_subway": True if is_thread else used_subway,
            "used_subway_at": used_at,
            "workers": w_list,
            "worker_count": len(w_list),
        }
        # Fork segments are normal chat rows with the same title as their
        # source. Carry the transplant record's link so another device can
        # re-pin the fork tab beside its source after a reload.
        try:
            from transplant import engine as _teng
            _fork_root, _fork_rec = _teng.conversation_for(cid)
            row["fork_of"] = str((_fork_rec or {}).get("from_root") or "") if _fork_rec else ""
            _cur_seg = _teng.current_segment(_fork_rec) if _fork_rec else None
            row["current"] = str((_cur_seg or {}).get("provider") or row.get("source") or "")
        except Exception:
            row["fork_of"] = ""
            row["current"] = str(row.get("source") or "")
        if is_thread and t_info:
            row["thread_id"] = t_info["thread_id"]
            row["thread_kind"] = t_info["thread_kind"]
        thread_items.append(row)
    # Threads made by spin_thread run as workers, so the worker filter above hides them.
    # List each one as its own row so the panel shows it (kind child/independent/shadow/fork).
    try:
        from threads import spawn as _spawn
        by_id = {str(w.get("id") or ""): w for w in all_workers}

        def _thread_project(w):
            # Full path, like other chats: the Load filter compares paths, not folder names.
            # An isolated worker runs in a worktree, so its repo comes first.
            wt = os.path.join(_s.SUBWAY_DIR, "worktrees")
            for v in (w.get("repo"), w.get("project_dir")):
                if v and not os.path.abspath(str(v)).startswith(wt):
                    return str(v)
            return ""
        seen_cids = {str(r.get("id") or "") for r in thread_items}
        seen_tids = {str(r.get("thread_id") or "") for r in thread_items if r.get("thread_id")}
        for tid, ent in (_spawn.registry() or {}).items():
            if not isinstance(ent, dict):
                continue
            w = by_id.get(str(ent.get("worker_id") or "")) or {}
            _conv = str(ent.get("conversation") or w.get("conversation") or "").strip()
            _smeta = thread_meta_all.get(str(tid)) or (_conv and thread_meta_all.get(_conv)) or thread_state.public(None)
            if _smeta.get("deleted"):
                continue
            if str(tid) in seen_tids or (_conv and _conv in seen_cids):
                continue
            st = str(w.get("status") or ent.get("status") or "")
            thread_items.append({
                "source": w.get("provider") or ent.get("provider") or "", "id": tid,
                "title": _smeta.get("title") or ent.get("name") or tid, "meta": _smeta,
                "lifecycle": st or "starting", "activity": None,
                "project": _thread_project(w) or str(ent.get("project_dir") or ""), "updated": w.get("completed_at") or w.get("created_at") or ent.get("created"),
                "open": st in ("running", "starting", "pending", "approved"),
                "tab_name": ent.get("name") or "", "worker": False, "subagent": False,
                "spawned_thread": True, "kind": ent.get("kind") or "child",
                "parent": ent.get("parent") or "", "worker_id": ent.get("worker_id") or "",
                "conversation": _conv, "native": bool(ent.get("native")), "surface": "", "model": w.get("model") or ent.get("model") or "",
                "aliases": [], "used_subway": True, "workers": [], "worker_count": 0,
            })
    except Exception:
        pass
    # Each parent's open child threads, for the panel's paper-clip tray (the agent map).
    with contextlib.suppress(Exception):
        for _row in thread_items:
            _kids = _child_threads_by_parent().get(str(_row.get("id") or "")) or \
                _child_threads_by_parent().get(str(_row.get("thread_id") or ""))
            if _kids:
                _row["child_threads"] = _kids
    # Chats whose provider was uninstalled stay readable; the row says so.
    with contextlib.suppress(Exception):
        from providers import registry as _registry
        _gone = {str(p.get("id") or "").lower() for p in _registry.providers()
                 if p.get("kind") == "catalog" and not p.get("installed")}
        if _gone:
            for _row in thread_items:
                if str(_row.get("source") or "").lower() in _gone:
                    _row["uninstalled"] = True
    if project_filter:
        thread_items = [t for t in thread_items if str(t.get("project") or "") == project_filter]
    if open_only:
        thread_items = [t for t in thread_items if t.get("open")]
    # Spawned threads rank with open chats so a 2000-row limit never cuts them off.
    thread_items.sort(key=lambda t: (bool((t.get("meta") or {}).get("pinned")), bool(t.get("open")) or bool(t.get("spawned_thread"))), reverse=True)
    total_all = len(thread_items)
    subway_items = [t for t in thread_items if t["used_subway"]]
    total_subway = len(subway_items)
    final_items = subway_items[:limit] if scope == "subway" else thread_items[:limit]
    return {
        "threads": final_items,
        "chats": final_items,
        "scope": scope,
        "total": total_subway if scope == "subway" else total_all,
        "total_subway": total_subway,
        "total_all": total_all,
    }


def _refresh_threads_bg(cache_key: Tuple[Any, ...]) -> None:
    try:
        val = _build_threads_payload(*cache_key)
        with _THREADS_LOCK:
            ent = _THREADS_CACHE.setdefault(cache_key, {"at": 0.0, "val": None, "busy": False})
            ent["val"] = val
            ent["at"] = time.monotonic()
    finally:
        with _THREADS_LOCK:
            ent = _THREADS_CACHE.get(cache_key)
            if ent is not None:
                ent["busy"] = False


def handle_get_threads(self, path: str, query: Dict[str, List[str]]) -> None:
    scope_default = "all" if ("source" in query or path == "/api/chats") else "subway"
    scope = query.get("scope", [scope_default])[0].lower()
    source = query.get("source", ["all"])[0]
    include_subagents = query.get("include_subagents", ["false"])[0].lower() in ("1", "true", "yes", "on")
    project_filter = (query.get("folder") or query.get("project") or [""])[0].strip()
    open_only = (query.get("open_only") or [""])[0].strip() in ("1", "true")
    try:
        limit = min(2000, max(1, int(query.get("limit", ["200"])[0])))
    except (TypeError, ValueError):
        limit = 200
    project_filter = (query.get("folder") or query.get("project") or [""])[0].strip()
    open_only = (query.get("open_only") or [""])[0].strip() in ("1", "true")
    if query.get("lite", ["0"])[0].lower() in ("1", "true", "yes"):
        # Mentions need only names: skip the worker join and reuse the chat scan for 15 s.
        key = (source, include_subagents)
        cache = self.__class__.__dict__.get("_lite_chats") or {}
        hit = cache.get(key)
        if not hit or time.time() - hit[0] > 15:
            lc = _s.all_chats(source, include_subagents=include_subagents)
            lc = _drop_moved(lc)
            lc.sort(key=lambda c: (bool(c.get("open")), _s.sort_key_ts(c.get("updated"))), reverse=True)
            hit = (time.time(), lc)
            cache[key] = hit
            self.__class__._lite_chats = cache
        first_alias: Dict[str, str] = {}
        for alias, chat_id in _s.load_aliases().items():
            first_alias.setdefault(str(chat_id), alias)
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
        self.send_json({"chats": [{"id": c.get("id"), "title": c.get("title") or "", "alias": first_alias.get(str(c.get("id")), ""),
                                   "source": c.get("source") or "", "current": _cur(str(c.get("id") or ""), c.get("source") or ""),
                                   "updated": c.get("updated")} for c in hit[1][:limit]]})
        return
    cache_key = (path, scope, source, include_subagents, project_filter, open_only, limit)
    now = time.monotonic()
    with _THREADS_LOCK:
        ent = _THREADS_CACHE.get(cache_key)
        if ent is not None and ent["val"] is not None:
            age = now - ent["at"]
            if age < _THREADS_FRESH_TTL:
                self.send_json(ent["val"])
                return
            if age < _THREADS_STALE_TTL:
                if not ent["busy"]:
                    ent["busy"] = True
                    threading.Thread(
                        target=_refresh_threads_bg,
                        args=(cache_key,),
                        name="hud-threads-swr",
                        daemon=True,
                    ).start()
                self.send_json(ent["val"])
                return
    val = _build_threads_payload(*cache_key)
    with _THREADS_LOCK:
        _THREADS_CACHE[cache_key] = {"at": time.monotonic(), "val": val, "busy": False}
    self.send_json(val)
