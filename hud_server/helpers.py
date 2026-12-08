"""Domain helper functions for the Subway HUD server (extracted from hud_server.handlers).

Covers git/landing diff helpers, compaction/context meters, status SWR caching,
provider archive/delete, and DAG payload construction.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import server as _s
import sse_stream
from hud_server import git_cache
from mail import fastmail
from threads import state as thread_state

def _epoch(v: Any) -> float:
    """Seconds since the epoch from a number or an ISO timestamp (worker records use ISO)."""
    if v in (None, ""):
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        pass
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _child_threads_by_parent() -> Dict[str, list]:
    """{parent chat id or thread id: [open child threads]} from the spawned-thread registry. A parent named by
    alias or thread id is mapped to its conversation, so the parent's own chat row finds its children."""
    import time as _t
    cache = getattr(_child_threads_by_parent, "_cache", None)
    if cache and _t.time() - cache[0] < 2.0:
        return cache[1]
    from threads import spawn as _spk
    reg = _spk.registry() or {}
    try:
        aliases = {str(k).lower(): str(v) for k, v in (_s.load_aliases() or {}).items()}
    except Exception:
        aliases = {}
    active = getattr(_s, "ACTIVE_WORKER_STATES", {"running", "starting", "claimed", "assigned", "active"})

    def run_of(e: Dict[str, Any]) -> Dict[str, Any]:
        runs = list(e.get("runs") or [])
        wid = str(e.get("active_run") or (runs[-1] if runs else "") or e.get("worker_id") or "")
        return (_s._load_worker(wid) or {}) if wid else {}

    def conv_of(e: Dict[str, Any]) -> str:
        return str(e.get("conversation") or run_of(e).get("conversation") or "")

    out: Dict[str, list] = {}
    for tid, e in reg.items():
        if not isinstance(e, dict) or str(e.get("kind") or "") != "child" or e.get("closed_at"):
            continue
        if str(e.get("status") or "") in ("stopped", "closed", "rejected"):
            continue
        p = str(e.get("parent") or "").strip().lstrip("@")
        if not p:
            continue
        w = run_of(e)
        running = str(w.get("status") or "") in active
        st = str(e.get("status") or "idle")
        item = {"thread_id": str(tid), "name": str(e.get("name") or tid), "conversation": conv_of(e),
                "provider": str(w.get("provider") or e.get("provider") or ""), "model": str(w.get("model") or e.get("model") or ""),
                "status": "running" if running else ("idle" if st in ("running", "starting") else st), "depth": int(e.get("depth") or 1),
                "tokens": int((e.get("ledger") or {}).get("tokens") or 0), "created": _epoch(e.get("created")),
                "started": _epoch(w.get("started_at") or w.get("created_at")) if running else 0.0}
        keys = {p}
        if p in reg and isinstance(reg[p], dict):
            keys.add(conv_of(reg[p]))
        if p.lower() in aliases:
            keys.add(aliases[p.lower()])
        for k in keys:
            if k:
                out.setdefault(k, []).append(item)
    for v in out.values():
        v.sort(key=lambda x: (x["status"] != "running", -x["created"]))
    _child_threads_by_parent._cache = (_t.time(), out)
    return out


def _conversation_links() -> list:
    """Linked-provider handoffs: which chats continue as one conversation elsewhere."""
    from providers import lines as provider_lines
    raw = provider_lines._load_handoff_map()
    links = []
    for k, v in raw.items():
        if k.endswith(":needs_digest") or not isinstance(v, str) or ":" not in k:
            continue
        cid, prov = k.rsplit(":", 1)
        links.append({"from": cid, "to_provider": prov, "to": v})
    return links


def _is_starting_chat(chat_id: str) -> bool:
    """Return True when chat_id is a newly launched/pending or handoff-mapped session."""
    cid = str(chat_id or "").strip().lstrip("@")
    if not cid:
        return False
    try:
        from providers import lines as provider_lines
    except Exception:
        provider_lines = None
    if provider_lines is not None:
        try:
            if provider_lines.latest_run(cid) is not None:
                return True
        except Exception:
            pass
        pending_fn = getattr(provider_lines, "is_pending_launch", None)
        if callable(pending_fn):
            try:
                if pending_fn(cid):
                    return True
            except Exception:
                pass
        try:
            hmap = provider_lines._load_handoff_map() or {}
            if cid in hmap or cid in hmap.values():
                return True
        except Exception:
            pass
    try:
        import handoff_sessions
        load_fn = getattr(handoff_sessions, "load_handoff_map", None)
        if callable(load_fn):
            hmap = load_fn() or {}
            if cid in hmap or cid in hmap.values():
                return True
    except Exception:
        pass
    return False


def _principal_checkpoints(chat_id: str) -> list:
    """Principal swaps that involve this chat, oldest first, for the HUD's swap dividers."""
    cid = str(chat_id or "").strip().lstrip("@")
    if not cid:
        return []
    out = []
    try:
        threads_all = thread_state.load_all(_s.SUBWAY_DIR)
    except Exception:
        return []
    for tid, entry in threads_all.items():
        for h in entry.get("principal_history") or []:
            a, b = str(h.get("from_principal") or ""), str(h.get("to_principal") or "")
            a_norm, b_norm, tid_norm = a.strip().lstrip("@"), b.strip().lstrip("@"), str(tid).strip().lstrip("@")
            if not a_norm or a_norm == b_norm or cid not in (a_norm, b_norm, tid_norm):
                continue
            try:
                at = float(h.get("at") or 0)
            except (TypeError, ValueError):
                continue
            out.append({"thread": str(tid), "from": a, "to": b, "at": at, "reason": str(h.get("reason") or "")})
    out.sort(key=lambda x: x["at"])
    return out[-50:]


def _safe_git_ref(ref: str) -> bool:
    return bool(ref) and not ref.startswith("-") and not any(c.isspace() or c == "\x00" for c in ref)


def _uncommitted_diff(repo: str) -> str:
    """Return unified diff of uncommitted tracked changes plus untracked text files in repo."""
    chunks: List[str] = []
    p = subprocess.run(["git", "-C", repo, "diff", "--no-color", "HEAD"], capture_output=True, timeout=10)
    if p.returncode != 0:
        p = subprocess.run(["git", "-C", repo, "diff", "--no-color"], capture_output=True, timeout=10)
    if p.returncode == 0:
        tracked = p.stdout.decode("utf-8", "replace")
        if tracked.strip():
            chunks.append(tracked)
    st = subprocess.run(["git", "-C", repo, "status", "--porcelain", "-uall"], capture_output=True, timeout=5)
    if st.returncode == 0:
        for line in st.stdout.decode("utf-8", "replace").splitlines():
            if not line.startswith("?? "):
                continue
            rel = line[3:].strip().strip('"')
            full = os.path.realpath(os.path.join(repo, rel))
            if not full.startswith(os.path.realpath(repo) + os.sep) or not os.path.isfile(full):
                continue
            if os.path.getsize(full) > 128_000:
                continue
            try:
                raw = open(full, "rb").read()
                if b"\x00" in raw:
                    continue
                lines = raw.decode("utf-8", "replace").splitlines()
            except OSError:
                continue
            header = f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(lines)} @@\n"
            chunks.append(header + "\n".join(f"+{ln}" for ln in lines) + "\n")
    return "\n".join(chunks)


def _is_git_repo(path: str) -> bool:
    return git_cache.is_git_repo(path)


def _default_git_repo() -> str:
    cwd = os.getcwd()
    if _is_git_repo(cwd):
        return cwd
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _is_git_repo(here):
        return here
    return cwd


def _landing_diff(query: Dict[str, List[str]]) -> Tuple[int, Dict[str, Any]]:
    """Return unified diff for a landing queue branch, overlap conflict, worker, or physical working tree."""
    cid = str((query.get("id") or [""])[0] or "").strip()
    wid = str((query.get("worker_id") or [""])[0] or "").strip()
    branch = str((query.get("branch") or [""])[0] or "").strip()
    base = str((query.get("base") or [""])[0] or "").strip()
    repo = str((query.get("repo") or [""])[0] or "").strip()
    working = str((query.get("working") or [""])[0] or "").strip() in ("1", "true", "yes")
    patch_path = ""
    worktree = ""
    merge_commit = ""

    if cid:
        from landing import conflicts as land_conflicts
        row = next((c for c in land_conflicts.list_conflicts(_s.SUBWAY_DIR) if str(c.get("id") or "") == cid), None)
        if not row:
            return 404, {"error": "conflict not found"}
        repo = repo or str(row.get("repo") or "")
        branch = branch or str(row.get("branch") or "")
        base = base or str(row.get("base") or "")
        wid = wid or str(row.get("worker_id") or "")

    if wid:
        if not _s.WORKER_ID_RE.match(wid):
            return 400, {"error": "invalid worker_id"}
        meta = _s._load_worker(wid) or {}
        if not meta:
            arch_json = os.path.join(_s._archive_dir(), f"{wid}.json")
            if os.path.exists(arch_json):
                with contextlib.suppress(Exception):
                    with open(arch_json, "r", encoding="utf-8") as af:
                        meta = json.load(af) or {}
        if meta:
            branch = branch or str(meta.get("branch_name") or "")
            base = base or str(meta.get("base_commit") or "")
            repo = repo or str(meta.get("directory") or meta.get("cwd") or "")
            patch_path = str(meta.get("patch_path") or "")
            worktree = str(meta.get("worktree") or "")
            merge_commit = str(meta.get("merge_commit") or "")

    repo = repo or _default_git_repo()
    if not os.path.isdir(repo):
        return 400, {"error": "repo directory not found"}

    if working:
        diff_text = _uncommitted_diff(repo)
        max_chars = 256_000
        return 200, {
            "ok": True,
            "diff": diff_text[:max_chars],
            "branch": "working-tree",
            "base": "HEAD",
            "repo": repo,
            "truncated": len(diff_text) > max_chars,
        }

    diff_text = ""
    if worktree and os.path.isdir(worktree):
        wt_uncommitted = _uncommitted_diff(worktree)
        wt_committed = ""
        if base and _safe_git_ref(base):
            p = subprocess.run(["git", "-C", worktree, "diff", "--no-color", f"{base}..HEAD"], capture_output=True, timeout=10)
            if p.returncode == 0:
                wt_committed = p.stdout.decode("utf-8", "replace")
        diff_text = "\n".join(x for x in (wt_committed, wt_uncommitted) if x.strip())

    if not diff_text and branch:
        if not _safe_git_ref(branch) or (base and not _safe_git_ref(base)):
            return 400, {"error": "invalid git ref"}
        ref_range = f"{base}..{branch}" if base else f"HEAD..{branch}"
        p = subprocess.run(["git", "-C", repo, "diff", "--no-color", ref_range], capture_output=True, timeout=10)
        if p.returncode != 0:
            p = subprocess.run(["git", "-C", repo, "show", "--no-color", "--format=", branch], capture_output=True, timeout=10)
        if p.returncode == 0:
            diff_text = p.stdout.decode("utf-8", "replace")

    if not diff_text and merge_commit and _safe_git_ref(merge_commit):
        p = subprocess.run(["git", "-C", repo, "show", "--no-color", "--format=", "--first-parent", merge_commit], capture_output=True, timeout=10)
        if p.returncode == 0:
            diff_text = p.stdout.decode("utf-8", "replace")

    if not diff_text and (wid or branch):
        for needle in [x for x in (wid, branch) if x]:
            p = subprocess.run(["git", "-C", repo, "log", "-n", "1", "--fixed-strings", "--grep", needle, "--format=%H"], capture_output=True, timeout=5)
            sha = p.stdout.decode("utf-8", "replace").strip() if p.returncode == 0 else ""
            if sha and _safe_git_ref(sha):
                p2 = subprocess.run(["git", "-C", repo, "show", "--no-color", "--format=", "--first-parent", sha], capture_output=True, timeout=10)
                if p2.returncode == 0 and p2.stdout.strip():
                    diff_text = p2.stdout.decode("utf-8", "replace")
                    break

    if not diff_text and patch_path and os.path.isfile(patch_path) and os.path.getsize(patch_path) <= 4_000_000:
        with contextlib.suppress(OSError):
            with open(patch_path, "r", encoding="utf-8", errors="replace") as pf:
                diff_text = pf.read()

    if not branch and not patch_path and not wid:
        return 400, {"error": "missing branch, id, or worker_id"}
    if not diff_text and not branch and not wid:
        return 404, {"error": "no diff available"}

    max_chars = 256_000
    truncated = len(diff_text) > max_chars
    return 200, {
        "ok": True,
        "diff": diff_text[:max_chars],
        "branch": branch or merge_commit or wid,
        "base": base,
        "repo": repo,
        "truncated": truncated,
    }


_BRANCH_REFS_CACHE: dict = {}  # repo -> (ts, existing:set, merged:set)


def _branch_refs(repo: str):
    """Local branch names and those merged into HEAD, cached via git_cache (TTL 15s, 2 git calls on miss)."""
    return git_cache.cached_git(
        key=("branch_refs", repo),
        ttl=15.0,
        fn=lambda: _branch_refs_fn(repo),
        default=(None, None),
        sync_on_miss=True,
    )


def _branch_refs_fn(repo: str):
    existing, merged = set(), set()
    try:
        r = subprocess.run(["git", "-C", repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            existing = {l.strip() for l in r.stdout.splitlines() if l.strip()}
        m = subprocess.run(["git", "-C", repo, "branch", "--merged", "HEAD", "--format=%(refname:short)"], capture_output=True, text=True, timeout=5)
        if m.returncode == 0:
            merged = {l.strip() for l in m.stdout.splitlines() if l.strip()}
    except (OSError, subprocess.SubprocessError):
        pass
    return existing, merged


def _settle_worker_branch(wid: str, action: str) -> Tuple[int, Dict[str, Any]]:
    """Merge or discard an unmerged worker branch."""
    if not wid or not _s.WORKER_ID_RE.match(wid):
        return 400, {"error": "invalid worker_id"}
    meta = _s._load_worker(wid)
    arch_json = os.path.join(_s._archive_dir(), f"{wid}.json")
    from_archive = False
    if not meta and os.path.exists(arch_json):
        with contextlib.suppress(Exception):
            with open(arch_json, "r", encoding="utf-8") as af:
                meta = json.load(af) or {}
                from_archive = True
    if not meta:
        return 404, {"error": "worker not found"}
    branch = str(meta.get("branch_name") or "").strip()
    if not branch or not _safe_git_ref(branch):
        return 400, {"error": "worker has no branch"}
    repo = str(meta.get("directory") or meta.get("cwd") or "") or _default_git_repo()
    if not os.path.isdir(repo):
        return 400, {"error": "repo directory not found"}
    if action == "merge":
        st = subprocess.run(["git", "-C", repo, "status", "--porcelain"], capture_output=True, timeout=5)
        if st.stdout.strip():
            return 409, {"error": "Working tree has uncommitted changes. Commit or stash them before merging."}
        m = subprocess.run(["git", "-C", repo, "merge", "--no-ff", "-m", f"subway: merge worker '{meta.get('role') or wid}' ({wid})", branch], capture_output=True, timeout=30)
        if m.returncode != 0:
            subprocess.run(["git", "-C", repo, "merge", "--abort"], capture_output=True, timeout=5)
            err = (m.stderr or m.stdout).decode("utf-8", "replace").strip() or "merge conflict"
            return 409, {"error": f"Merge conflict: {err[:200]}"}
        subprocess.run(["git", "-C", repo, "branch", "-D", branch], capture_output=True, timeout=5)
        meta["merged"] = True
        meta["branch_deleted"] = True
    else:
        wt = str(meta.get("worktree") or "")
        if wt and os.path.isdir(wt):
            subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", wt], capture_output=True, timeout=10)
        subprocess.run(["git", "-C", repo, "branch", "-D", branch], capture_output=True, timeout=5)
        meta["branch_deleted"] = True
        meta["branch_discarded"] = True
    if from_archive:
        with contextlib.suppress(OSError):
            with open(arch_json, "w", encoding="utf-8") as af:
                json.dump(meta, af, indent=2)
    elif hasattr(_s, "_save_worker"):
        _s._save_worker(wid, meta)
    else:
        with contextlib.suppress(OSError):
            with open(os.path.join(_s.WORKERS_DIR, f"{wid}.json"), "w", encoding="utf-8") as wf:
                json.dump(meta, wf, indent=2)
    git_cache.invalidate(("branch_refs", repo))
    with contextlib.suppress(Exception):
        sse_stream.publish("worker", {"id": wid, "status": meta.get("status"), "merged": bool(meta.get("merged"))})
    return 200, {"ok": True, "result": f"Merged {branch}" if action == "merge" else f"Discarded {branch}"}


def fastmail_mute_station(station_id: str) -> Dict[str, Any]:
    """Append station_id to mail.muted_senders in config.json (dedupe)."""
    sid = str(station_id or "").strip()
    if not sid:
        raise ValueError("missing station_id")
    with _s._state_lock("config"):
        cfg = _s._load_json("config.json")
        if not isinstance(cfg, dict):
            cfg = {}
        raw = cfg.get("mail.muted_senders")
        if raw is None:
            nested = cfg.get("mail") if isinstance(cfg.get("mail"), dict) else {}
            raw = nested.get("muted_senders", "")
        muted = [s.strip() for s in str(raw or "").split(",") if s.strip()]
        if sid not in muted:
            muted.append(sid)
        cfg["mail.muted_senders"] = ", ".join(muted)
        _s._save_json("config.json", cfg)
    return {"ok": True, "muted_senders": muted}


_STATUS_CACHE: Dict[str, Dict[str, Any]] = {}
_STATUS_LOCK = threading.Lock()
_STATUS_FRESH_TTL = 2.0
_STATUS_STALE_TTL = 30.0


def _refresh_status_bg(project: str) -> None:
    try:
        val = _s.get_hud_data(project=project)
        with _STATUS_LOCK:
            ent = _STATUS_CACHE.setdefault(project, {"at": 0.0, "val": None, "busy": False})
            ent["val"] = val
            ent["at"] = time.monotonic()
    finally:
        with _STATUS_LOCK:
            ent = _STATUS_CACHE.get(project)
            if ent is not None:
                ent["busy"] = False


def _status_cached(project: str):
    """Stale-while-revalidate /api/status cache per project:
    - Fresh (< 2 s): return immediately.
    - Stale (2–30 s): return last snapshot immediately and kick off one background refresh so
      no HTTP request stalls behind get_hud_data().
    - Cold (no snapshot yet or > 30 s): build synchronously."""
    now = time.monotonic()
    start_bg = False
    with _STATUS_LOCK:
        ent = _STATUS_CACHE.get(project)
        if ent is not None and ent["val"] is not None:
            age = now - ent["at"]
            if age < _STATUS_FRESH_TTL:
                return ent["val"]
            if age < _STATUS_STALE_TTL:
                if not ent["busy"]:
                    ent["busy"] = True
                    start_bg = True
                val = ent["val"]
                if start_bg:
                    threading.Thread(target=_refresh_status_bg, args=(project,), name="hud-status-swr", daemon=True).start()
                return val
    # Cold build (outside _STATUS_LOCK so other projects / stale readers are never blocked).
    val = _s.get_hud_data(project=project)
    with _STATUS_LOCK:
        _STATUS_CACHE[project] = {"at": time.monotonic(), "val": val, "busy": False}
    return val



# ---- Compaction in the Home panel: context meter + manual compaction (auto-compaction lives in usage/compaction.py) ----
# Only paths that run the command as a command: Claude headless resume (no window open) and pi's queue.
# A push into an open window's inbox, or `opencode run "/compact"`, may arrive as plain text, so those stay off
# until verified; the panel tells the user to type it in the window instead.
COMPACT_CMD = {"claude": "/compact"}
_CTX_MAX = 200
_QUEUE_COMPACT = ("pi", "deepai")
_CTX_CACHE: dict = {}


def _claude_tail_context(path, tail=2 << 20):
    """(tokens in context, window) from the last assistant usage in the transcript's tail. Never reads the whole file."""
    import json as _j
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            fh.seek(max(0, size - tail))
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None, 0
    for line in reversed(lines):
        if '"assistant"' not in line or '"usage"' not in line:
            continue
        try:
            ent = _j.loads(line)
        except ValueError:
            continue
        msg = ent.get("message") if isinstance(ent.get("message"), dict) else {}
        u = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
        if ent.get("type") != "assistant" or not u:
            continue
        used = int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
        model = str(msg.get("model") or "").lower()
        window = 1000000 if ("1m" in model or used > 200000) else 200000
        return used, window
    return None, 0


def _project_allowed(project_dir: str) -> bool:
    """The HUD may only browse/discover in projects this station actually knows (F1/F2/F5 fix)."""
    cand = os.path.realpath(str(project_dir or "").strip())
    if not cand or cand == "/":
        return False
    known = {os.path.realpath(str(os.environ.get("SUBWAY_PROJECT_DIR", "") or os.getcwd())), os.path.realpath(os.getcwd())}
    known |= {os.path.realpath(str(c.get("project") or "")) for c in _s.all_chats("all") if c.get("project")}
    return cand in known


def _chat_context_info(cid):
    """{provider, used, window, at, pct, can_compact, compactions} for one chat; cached 10 s per id."""
    import time as _t
    hit = _CTX_CACHE.get(cid)
    if hit and _t.time() - hit[0] < 10:
        return dict(hit[1])
    from usage import compaction as _cmp
    try:
        c = _s.resolve(cid, strict=True) or {}
    except Exception:
        c = {}
    prov = str(c.get("source") or "").lower()
    cacheable = bool(prov)
    used, window = None, 0
    if prov == "claude" and c.get("path"):
        used, window = _claude_tail_context(c["path"])
    elif prov in _QUEUE_COMPACT:
        try:
            used, window = _cmp.chat_context_usage(cid)
        except Exception:
            used, window = None, 0
    at = int(_cmp.compact_at_tokens() or 0)
    marks = []
    if prov == "claude" and c.get("path"):
        try:
            from transplant.ir import norm_ts
            # Same 8MB tail the panel reads (cached by size+mtime), so markers line up with the shown turns.
            segs = _s.claude_read_segments(c["path"], tail_bytes=8 << 20)
            for seg in (segs or [])[1:]:
                ts = norm_ts(seg[0].get("ts")) if seg and isinstance(seg[0], dict) else None
                if ts:
                    marks.append(float(ts))
        except Exception:
            marks = []
    info = {"id": cid, "provider": prov, "used": used, "window": int(window or 0), "at": at,
            "pct": (round(100 * used / at) if used is not None and at else None),
            "can_compact": prov in COMPACT_CMD or prov in _QUEUE_COMPACT, "compactions": marks[-20:]}
    if cacheable:
        if len(_CTX_CACHE) >= _CTX_MAX:
            _CTX_CACHE.pop(min(_CTX_CACHE, key=lambda k: _CTX_CACHE[k][0]), None)
        _CTX_CACHE[cid] = (_t.time(), info)
    return dict(info)


def _chat_compact(cid):
    """(status, body) for a manual compaction: the provider's own slash command, or pi's compaction queue."""
    try:
        c = _s.resolve(cid, strict=True) or {}
    except Exception:
        c = {}
    prov = str(c.get("source") or "").lower()
    name = prov.capitalize() or "This chat"
    if prov not in COMPACT_CMD and prov not in _QUEUE_COMPACT:
        return 409, {"error": f"{name} can't be compacted from Subway yet; it compacts on its own at the threshold"}
    try:
        from cli_tools import chats as _chats
        working = ((_chats.chat_live(cid, turns=2) or {}).get("live") or {}).get("working")
    except Exception:
        return 502, {"error": "couldn't tell whether a reply is running; try again"}
    if working:
        return 409, {"error": "turn running"}
    from providers import lines as provider_lines
    if prov == "claude" and not provider_lines.claude_window_closed(cid, c.get("path", "")):
        return 409, {"error": "This chat is open in a Claude window: type /compact there"}
    _CTX_CACHE.pop(cid, None)
    if prov in _QUEUE_COMPACT:
        from usage import compaction as _cmp
        path = _cmp.request_chat_compaction(cid, reason="manual", min_gap=0)
        return (200, {"ok": True, "method": "queued", "command": "/compact"}) if path else (502, {"error": "could not queue the compaction"})
    cmd = COMPACT_CMD[prov]
    res = provider_lines.send_to_chat(cid, cmd, source=prov) or {}
    if res.get("delivered") or res.get("ok"):
        _CTX_CACHE.pop(cid, None)
        return 200, {"ok": True, "method": "slash", "command": cmd}
    return 502, {"error": str(res.get("detail") or "not delivered")}


def _opencode_db_file() -> str:
    """Path to the OpenCode store, honouring the SUBWAY_OPENCODE_DIR override."""
    root = getattr(_s, "OPENCODE_DIR", "") or os.path.join(
        os.path.expanduser("~"), ".local", "share", "opencode")
    return os.path.join(str(root), "opencode.db")


def _provider_archive_or_delete(tid: str, action: str, value: Any = None) -> Dict[str, Any]:
    """Best-effort mirror of an archive/delete onto the provider's own store.

    Returns a small dict merged into the thread_action response. Provider failures never
    stop Subway's own record from changing: the user can still recall or delete there.
    """
    out: Dict[str, Any] = {}
    try:
        chat = _s.resolve(tid, strict=False) or {}
    except Exception:
        chat = {}
    source = str(chat.get("source") or "").lower()
    cid = str(chat.get("id") or tid)

    if action == "archive":
        if source != "opencode":
            return out
        db = _opencode_db_file()
        if not os.path.isfile(db):
            return out
        try:
            con = sqlite3.connect(db, timeout=5)
        except Exception:
            return out
        try:
            ts = int(time.time() * 1000) if thread_state._truthy(value) else None
            for table in ("session", "session_v2"):
                try:
                    cols = {row[1] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}
                except Exception:
                    continue
                if "time_archived" not in cols or "id" not in cols:
                    continue
                con.execute(f"UPDATE {table} SET time_archived = ? WHERE id = ?", (ts, cid))
                con.commit()
                out["provider_archived"] = True
                break
        except Exception:
            pass
        finally:
            con.close()
        return out

    if action != "delete_permanent":
        return out
    if not (thread_state._truthy(value) or value in ("on", True, "true", "1", "")):
        return out

    if source == "opencode":
        db = _opencode_db_file()
        if not os.path.isfile(db):
            out["provider_deleted"] = False
            return out
        try:
            con = sqlite3.connect(db, timeout=5)
        except Exception:
            out["provider_deleted"] = False
            return out
        deleted = False
        try:
            for table in ("part", "message", "session_message"):
                try:
                    deleted = con.execute(
                        f"DELETE FROM {table} WHERE session_id = ?", (cid,)).rowcount > 0 or deleted
                except Exception:
                    pass
            for table in ("session", "session_v2"):
                try:
                    deleted = con.execute(
                        f"DELETE FROM {table} WHERE id = ?", (cid,)).rowcount > 0 or deleted
                except Exception:
                    pass
            con.commit()
        except Exception:
            pass
        finally:
            con.close()
        out["provider_deleted"] = bool(deleted)
        return out

    if source == "antigravity":
        out["provider_deleted"] = False
        # Only ever touch a safe Antigravity UUID: no path traversal, no separators.
        if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", cid or ""):
            return out
        # Ask any live Antigravity hub(s) to delete the conversation.
        try:
            hubs = _s._agy_hubs() or []
        except Exception:
            hubs = []
        for hub in hubs:
            try:
                _s._agy_rpc(hub, "DeleteCascadeTrajectory", {"cascadeId": cid}, timeout=5.0)
                out["provider_deleted"] = True
            except Exception:
                continue
        # Remove the on-disk conversation file if it's still there.
        agy_dir = getattr(_s, "AGY_DIR", os.path.join(os.path.expanduser("~"), ".gemini", "antigravity"))
        conv_dir = os.path.join(agy_dir, "conversations")
        pb = os.path.join(conv_dir, cid + ".pb")
        if os.path.isfile(pb):
            try:
                os.remove(pb)
                out["provider_deleted"] = True
            except OSError:
                pass
        return out

    path = str(chat.get("path") or "")
    if path and os.path.isfile(path):
        try:
            os.remove(path)
            out["provider_deleted"] = True
        except OSError:
            out["provider_deleted"] = False
    else:
        out["provider_deleted"] = False
    return out


def dags_payload(limit=50):
    """Read newest dag state files under SUBWAY_DIR/dags and return summaries for Atlas."""
    import server
    dags_dir = os.path.join(server.SUBWAY_DIR, "dags")
    if not os.path.isdir(dags_dir):
        return []
    entries = []
    try:
        with os.scandir(dags_dir) as it:
            for entry in it:
                if entry.name.endswith(".json") and entry.is_file():
                    try:
                        mtime = entry.stat().st_mtime
                        entries.append((mtime, entry.path))
                    except OSError:
                        continue
    except OSError:
        return []

    entries.sort(key=lambda x: x[0], reverse=True)
    out = []
    for _, fpath in entries[:limit]:
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                continue
            deps = data.get("deps") or {}
            workers = data.get("workers") or {}
            edges = []
            if isinstance(deps, dict) and isinstance(workers, dict):
                for task_id, up_list in deps.items():
                    to_w = workers.get(task_id)
                    if not to_w or not isinstance(up_list, (list, tuple)):
                        continue
                    for up_id in up_list:
                        from_w = workers.get(up_id)
                        if from_w:
                            edges.append({"from": from_w, "to": to_w})
            out.append({
                "id": data.get("id"),
                "topology": data.get("topology"),
                "created": data.get("created"),
                "edges": edges,
            })
        except Exception:
            continue
    return out
