"""R22: explicit thread creation. A thread or worker opens a named child thread.

`t_spin_thread` mints a `thread_<6hex>` handle, records a `spawned` edge on the parent
thread, and starts the child's first run through the normal spin_worker path (same
approval, budget and permission rules). Child threads are kept in a small registry,
spawned_threads.json, so their depth can be capped and their status looked up later.
"""
from __future__ import annotations

import contextlib
import os
import re
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

import server as _s

REGISTRY = "spawned_threads.json"
MAX_THREAD_DEPTH = 3  # same cap as sub-worker lineage (workers/lineage.py MAX_LINEAGE_DEPTH)
_LOCK = threading.Lock()
_WORKER_ID_RE = re.compile(r"\bworker_[0-9a-f]{6}\b")


def _max_depth() -> int:
    """Spawn-depth cap: the `thread_max_depth` setting, else the lineage constant."""
    try:
        from hud_server import settings_api as _settings_api
        v = _settings_api.value("thread_max_depth")
        if v is not None:
            return int(v)
    except Exception:
        pass
    try:
        from workers import lineage as _lineage
        return int(getattr(_lineage, "MAX_LINEAGE_DEPTH", MAX_THREAD_DEPTH))
    except Exception:
        return MAX_THREAD_DEPTH


def registry() -> Dict[str, Any]:
    data = _s._load_json(REGISTRY)
    return data if isinstance(data, dict) else {}


def thread_depth(thread_id: str) -> int:
    """0 for a thread that was not spawned by another thread, else 1 + its parent's depth."""
    entry = registry().get(str(thread_id or ""))
    if not isinstance(entry, dict):
        return 0
    try:
        return int(entry.get("depth", 0))
    except (TypeError, ValueError):
        return 0


def _new_thread_id(existing: Dict[str, Any]) -> str:
    while True:
        tid = "thread_" + uuid.uuid4().hex[:6]
        if tid not in existing:
            return tid


def _emit_thread_spawn_manifest(
    parent_thread: str,
    tid: str,
    name: str,
    kind: str,
    watch: str,
    intervene: bool,
    worker_id: str,
    provider: str,
    model: str,
    goal: str,
    depth: int,
) -> None:
    try:
        from manifest.envelope import make_envelope
        from manifest.store import append_event

        thread_id = str(parent_thread or tid or "main")
        block = {
            "type": "thread_spawn",
            "entity_id": str(tid),
            "name": str(name),
            "kind": str(kind),
            "watch": (watch or None),
            "intervene": bool(intervene),
            "worker_id": str(worker_id or ""),
            "provider": str(provider or ""),
            "model": str(model or ""),
            "goal": str(goal or "")[:500],
            "depth": int(depth),
        }
        ev = make_envelope(
            thread=thread_id,
            provider="subway",
            origin="subway",
            role="subway",
            block=block,
            actor={"kind": "thread", "id": thread_id, "verified": True},
        )
        append_event(thread_id, ev, base_dir=getattr(_s, "SUBWAY_DIR", None))
    except Exception:
        pass


def _caller_project_dir() -> str:
    """The calling chat's project folder. The MCP server's own cwd can be / or $HOME (it depends on the
    client), and a chat must never start there: then it gets a fresh empty folder like a HUD loose chat."""
    from providers import lines as provider_lines
    bad = ("/", os.path.realpath(os.path.expanduser("~")))

    def pick(c: Any) -> str:
        for k in ("project_dir", "_project_path", "cwd"):
            v = str((c or {}).get(k) or "") if isinstance(c, dict) else ""
            if v and os.path.isdir(v) and os.path.realpath(v) not in bad:
                return v
        return ""
    me: Dict[str, Any] = {}
    with contextlib.suppress(Exception):
        me = _s.detect_self() or {}
    if pick(me):
        return pick(me)
    if me.get("id"):
        with contextlib.suppress(Exception):
            found = pick(_s.resolve(str(me["id"]), strict=True))
            if found:
                return found
    cwd = os.getcwd()
    if os.path.realpath(cwd) not in bad:
        return cwd
    return provider_lines.loose_chat_dir()


def _native_provider(provider: str, brief: str, name: str) -> str:
    """A concrete provider that can start a native chat; 'auto' takes the router's first installed pick."""
    from providers import lines as provider_lines
    want = str(provider or "auto").strip().lower()

    def usable(p: str) -> bool:
        entry = provider_lines.HEADLESS_CONTINUE.get(p)
        return bool(entry) and p != "apple" and bool(provider_lines._find_headless_bin(entry[0]))

    if want and want != "auto":
        return want
    picks = []
    with contextlib.suppress(Exception):
        picks = [str(p.get("provider") or "").lower() for p in (_s.route_task(brief, name).get("picks") or [])]
    return next((p for p in picks if usable(p)), "")


def t_spin_thread(name: str, brief: str, provider: str = "auto", parent_thread_id: str = "",
                  permission_mode: str = "", model: str = "",
                  max_tokens: Optional[int] = None, max_seconds: Optional[int] = None,
                  max_tool_calls: Optional[int] = None, track: str = "main",
                  capabilities: Optional[list] = None, skills: Optional[list] = None,
                  code: Optional[list] = None, effort: str = "", isolate: Optional[bool] = None,
                  kind: str = "child", watch: str = "", intervene: bool = False,
                  native: Optional[bool] = None) -> str:
    name = str(name or "").strip()
    brief = str(brief or "").strip()
    if not name or not brief:
        return "Error: spin_thread needs a name and a brief."
    kind = str(kind or "child").strip().lower()
    if kind not in ("child", "independent", "shadow", "fork"):
        return "Error: kind must be child, independent, shadow or fork."
    watch = str(watch or "").strip().lstrip("@")
    if kind in ("shadow", "fork") and not watch:
        return f"Error: kind={kind} needs watch=<thread id>."
    parent = "" if kind == "independent" else str(parent_thread_id or "").strip().lstrip("@")
    if kind == "child" and not parent and not os.environ.get("SUBWAY_WORKER"):
        with contextlib.suppress(Exception):  # a child spawned from a chat belongs to that chat
            parent = str((_s.detect_self() or {}).get("id") or "").strip()
    depth = 0
    if parent:
        depth = thread_depth(parent) + 1
        if depth > _max_depth():
            return f"Error: maximum thread depth ({_max_depth()}) reached under '{parent}'."

    with _LOCK:
        reg = registry()
        name_key = name.lower()
        for existing_tid, existing in reg.items():
            if not isinstance(existing, dict):
                continue
            existing_name = str(existing.get("name") or "").strip().lower()
            existing_parent = str(existing.get("parent") or "").strip().lstrip("@")
            existing_status = str(existing.get("status") or "").strip().lower()
            if existing_name == name_key and existing_parent == parent and existing_status in ("starting", "running"):
                existing_wid = str(existing.get("worker_id") or "")
                if not existing_wid:
                    existing["status"] = "failed"
                    existing["error"] = existing.get("error") or "stale starting entry with no worker_id"
                    continue
                _w = _s._load_worker(existing_wid)  # stale "running" (worker gone) must not block a respawn
                if str((_w or {}).get("status") or "") not in ("pending", "pending_approval", "running", "starting"):
                    continue
                return f"thread_id: {existing_tid} already running (worker {existing_wid}) - use thread_send to give it work."
        tid = _new_thread_id(reg)
        reg[tid] = {"name": name, "parent": parent, "depth": depth, "provider": provider,
                    "created": time.time(), "worker_id": "", "status": "starting",
                    "kind": kind, "watch": watch, "intervene": bool(intervene), "goal": brief[:1200],
                    **({"max_tokens": int(max_tokens)} if ((kind == "independent" or (kind == "fork" and not parent)) and max_tokens) else {})}
        _s._save_json(REGISTRY, reg)

    fork_info: Dict[str, Any] = {}
    try:
        edge = None
        import threads as _threads
        if kind == "child" and parent:
            edge = _threads.record_edge(parent, tid, kind="spawned",
                                        detail={"name": name, "brief": brief[:500], "spawned_thread": True})
        elif kind == "shadow":
            edge = _threads.record_edge(watch, tid, kind="shadow",
                                        detail={"name": name, "intervene": bool(intervene)})
        elif kind == "fork":
            edge = _threads.record_edge(watch, tid, kind="forked",detail={"name": name})

        # An independent thread is a native chat of its provider (the HUD's own new-chat launch),
        # not a worker run: no worker framing, caps or card; it shows in the chat panel and takes the composer.
        if kind == "independent" and (native if native is not None else True):
            from providers import lines as provider_lines
            provider = _native_provider(provider, brief, name)
            if not provider:
                raise RuntimeError("no installed provider can start a native chat")
            project_dir = _caller_project_dir()
            ok, detail, _meta = provider_lines._launch_handoff_session(
                provider,
                target_model=model,
                project_dir=project_dir,
                seed_prompt=brief,
                effort=effort,
            )
            if ok:
                chat_id = str(detail or "").strip()
                with _LOCK:
                    reg = registry()
                    entry = reg.get(tid) or {}
                    entry["conversation"] = chat_id
                    entry["status"] = "idle"
                    entry["native"] = True
                    entry["provider"] = provider
                    entry["model"] = model
                    entry["project_dir"] = project_dir
                    if max_tokens:
                        entry["max_tokens"] = int(max_tokens)
                    if str(parent_thread_id or "").strip():
                        entry["started_by"] = str(parent_thread_id).strip().lstrip("@")
                    reg[tid] = entry
                    _s._save_json(REGISTRY, reg)
                if max_tokens:  # a native chat has no worker cap: max_tokens becomes this chat's own budget
                    with contextlib.suppress(Exception):
                        _s.set_chat_budget(int(max_tokens), session_id=chat_id)
                with contextlib.suppress(Exception):
                    _s.mark_hud_cache_stale()
                _emit_thread_spawn_manifest(
                    parent_thread=chat_id,
                    tid=tid,
                    name=name,
                    kind=kind,
                    watch=watch,
                    intervene=bool(intervene),
                    worker_id="",
                    provider=provider,
                    model=model,
                    goal=brief,
                    depth=depth,
                )
                return f"thread_id: {tid}\nconversation: {chat_id}\nprovider: {provider}\nstatus: running (native)"
            err = str(detail or "native launch failed")[:300]
            with _LOCK:
                reg = registry()
                entry = reg.get(tid) or {}
                entry["worker_id"] = ""
                entry["status"] = "failed"
                entry["error"] = err
                reg[tid] = entry
                _s._save_json(REGISTRY, reg)
            return f"Error: spin_thread '{name}' ({tid}) failed: {err}"

        prompt = brief
        if kind == "shadow":
            prompt = (
                f"You are a shadow thread watching thread {watch}. "
                f"Read it with read_chat(chat_id=\"{watch}\", mode=\"decisions\", since=\"last\"). "
                + ("You may steer it with send_note/instruct_worker. " if intervene
                   else "Observe only: never message or change it; report to your parent. ")
                + brief
            )
        if kind == "fork":
            # spin_worker can't resume a session, so the worker always starts from the parent's
            # decisions (primer). Where the provider forks natively, keep that command for a real fork.
            try:
                import forks as _forks
                res = _forks.fork_conversation(watch, provider="", prompt=brief)
                prompt = str(res.get("primer") or brief)
                fork_info = {"fork_method": "primer", "fork_id": res.get("fork_id", "")}
                if str(provider or "").lower() == "claude":
                    fork_info["fork_command"] = ["claude", "--resume", watch, "--fork-session"]
            except Exception:
                prompt = (
                    f"You continue from thread {watch}. "
                    f"First read it with read_chat(chat_id=\"{watch}\", mode=\"decisions\") and carry on from there. "
                    + brief
                )
                fork_info = {"fork_method": "fallback"}

        if kind in ("child", "independent", "fork"):
            prompt += ("\n\nAfter launching workers, end your turn; you will be resumed with their results. "
                       "Never poll worker_status or await_worker in a loop."
                       f"\nKeep your plan on the task board: task(action=\"add\"/\"update\") with thread=\"{name}\". "
                       "Your next wake reads that board, not your whole history."
                       "\nDependent or fan-in work: ONE spin(topology=\"chain\"|\"bus\"|\"tree\"|\"hybrid\", nodes=[...], links=[{from, to}]) call; each node starts when its upstreams complete and gets their reports. Independent work: run_concurrent.")
        _powers_block = (
            "Tools you have: run_concurrent(tasks=[...]) or spin(topology=...) to fan out independent work in parallel; "
            "hub_servers/hub_tools/hub_call for connected MCP apps; list_skills/borrow_skill(name) for skills; "
            "pass code=[path:symbol] packets to every worker you spin. Prefer parallel when parts are independent."
        )
        if _powers_block not in prompt:
            prompt += "\n" + _powers_block
        _is_pc = (kind == "independent") or (kind == "fork" and not parent)
        if _is_pc:
            _independent_block = (
                "You are a principal-equal thread. The principal rules apply to you: "
                "delegate by default (spin builders for edits over the small-edit limit), "
                "read narrowly, the read budget and edit block apply. "
                "Read docs/agents/principal.md first."
            )
            if _independent_block not in prompt:
                prompt += "\n" + _independent_block
        if skills:
            _skill_names = [str(s).strip() for s in skills if str(s).strip()]
            if _skill_names:
                _skills_line = "Skills attached: " + ", ".join(_skill_names)
                if _skills_line not in prompt:
                    prompt += "\n" + _skills_line
        kwargs: Dict[str, Any] = {"role": (f"Shadow thread: {name}" if kind == "shadow" else name), "prompt": prompt, "provider": provider, "track": track}
        if model:
            kwargs["model"] = model
        if permission_mode:
            kwargs["permission_mode"] = permission_mode
        for key, val in (("max_tokens", max_tokens), ("max_seconds", max_seconds), ("max_tool_calls", max_tool_calls)):
            if val is not None:
                kwargs[key] = int(val)
        # Same launch options as spin_worker, so a thread (e.g. an overseer) can get MCP, skills and code packets.
        if kind in ("child", "independent", "fork"):  # Threads delegate: without subagents every spin is refused.
            # Principal-class threads (independent, or fork with no parent) are full peers: they can write files.
            default_caps = (["mcp", "files:read", "files:write", "terminal:safe", "subagents"]
                            if _is_pc
                            else ["mcp", "files:read", "terminal:safe", "subagents"])
            capabilities = list(capabilities) if capabilities is not None else default_caps
            if "subagents" not in capabilities:
                capabilities.append("subagents")
        if kind in ("child", "independent") or _is_pc:
            kwargs["thread_kind"] = kind
        for key, val in (("capabilities", capabilities), ("skills", skills), ("code", code)):
            if val:
                kwargs[key] = list(val)
        if effort:
            kwargs["effort"] = effort
        if isolate is not None:
            kwargs["isolate"] = bool(isolate)
        elif kind == "independent":
            kwargs["isolate"] = False
        result = str(_s.t_spin_worker(**kwargs))
    except Exception as exc:
        err = str(exc)[:300]
        with _LOCK:
            reg = registry()
            entry = reg.get(tid) or {}
            entry["worker_id"] = ""
            entry["status"] = "failed"
            entry["error"] = err
            entry.update(fork_info)
            reg[tid] = entry
            _s._save_json(REGISTRY, reg)
        return f"Error: spin_thread '{name}' ({tid}) failed: {err}"

    m = _WORKER_ID_RE.search(result)
    with _LOCK:
        reg = registry()
        entry = reg.get(tid) or {}
        entry["worker_id"] = m.group(0) if m else ""
        entry["status"] = "running" if m else "failed"
        if not m:
            entry["error"] = result[:300]
        entry.update(fork_info)
        reg[tid] = entry
        _s._save_json(REGISTRY, reg)

    worker_id = m.group(0) if m else ""
    if m:  # One thread record: this run joins it, and the run knows which thread it belongs to.
        add_run(tid, worker_id)
        _wm = _s._load_worker(worker_id)
        if _wm:
            _wm["thread_id"] = tid
            _s._save_worker(_wm)
    _emit_thread_spawn_manifest(
        parent_thread=parent,
        tid=tid,
        name=name,
        kind=kind,
        watch=watch,
        intervene=bool(intervene),
        worker_id=worker_id,
        provider=provider,
        model=model,
        goal=brief,
        depth=depth,
    )
    head = f"thread_id: {tid}" + (f" (child of {parent}, depth {depth})" if parent else "")
    if edge is not None:
        head += " — spawned edge recorded"
    return head + "\n" + result


# --- One native thread: a record with runs, a ledger and an inbox (plan/thread-wake-design.md line 10). ---

def _entry_update(tid: str, fn) -> Dict[str, Any]:
    with _LOCK:
        reg = registry()
        entry = reg.get(tid)
        if entry is None:
            return {}
        out = fn(entry)
        reg[tid] = entry
        _s._save_json(REGISTRY, reg)
        return out if isinstance(out, dict) else entry


def set_conversation(tid: str, conversation: str) -> None:
    """Persist the native conversation id on a spawned thread record."""
    conv = str(conversation or "").strip()
    tid = str(tid or "").strip()
    if not tid or not conv:
        return
    _entry_update(tid, lambda e: e.__setitem__("conversation", conv))
    ent = registry().get(tid) or {}
    if ent.get("native") and ent.get("max_tokens"):  # a native chat's budget is keyed by its session id
        with contextlib.suppress(Exception):
            _s.set_chat_budget(int(ent["max_tokens"]), session_id=conv)


def add_run(tid: str, worker_id: str) -> Dict[str, Any]:
    """Record a new run of the thread; the thread keeps one identity across wakes."""
    refused = False

    def fn(e):
        nonlocal refused
        cur = str(e.get("active_run") or "").strip()
        if cur and worker_id and cur != worker_id:
            try:
                cur_rec = _s._load_worker(cur)
            except Exception:
                cur_rec = None
            cur_status = str((cur_rec or {}).get("status") or "").strip().lower()
            if cur_status in ("pending", "pending_approval", "running", "starting"):
                e["duplicate_run_refused"] = worker_id
                refused = True
                return e
        runs = e.setdefault("runs", [])
        if worker_id and worker_id not in runs:
            runs.append(worker_id)
        e["active_run"] = worker_id
        e["worker_id"] = worker_id
        e["status"] = "running"

    entry = _entry_update(tid, fn)
    if refused and worker_id:
        stop_fn = getattr(_s, "t_stop_worker", None)
        if callable(stop_fn):
            try:
                stop_fn(worker_id)
            except Exception:
                pass
    return entry


_LIVE_RUN = ("pending", "pending_approval", "launching", "running", "starting", "stopping")


def settle_run(tid: str, worker_id: str) -> bool:
    """Free a thread whose run ended without the supervisor booking it (it died, or was reaped).

    run_ended is the normal path; a worker marked failed by the reaper ("supervisor disappeared
    before reporting") never reached it, so the thread showed "running" forever. No ledger change.
    """
    try:
        w_status = str((_s._load_worker(worker_id) or {}).get("status") or "").strip().lower()
    except Exception:
        return False
    if not w_status or w_status in _LIVE_RUN:
        return False
    changed = False

    def fn(e):
        nonlocal changed
        if str(e.get("active_run") or "") == worker_id:
            e["active_run"] = ""
            e["last_run_status"] = w_status
            e["status"] = "idle" if w_status == "completed" else w_status
            changed = True

    with contextlib.suppress(Exception):
        _entry_update(str(tid or ""), fn)
    return changed


def heal_stuck_runs() -> List[str]:
    """Settle every thread still pinned to a run that already ended (records from before settle_run)."""
    healed = []
    for tid, e in list(registry().items()):
        if isinstance(e, dict) and e.get("active_run") and settle_run(tid, str(e["active_run"])):
            healed.append(tid)
    return healed


def run_ended(tid: str, worker_id: str, tokens: int = 0, seconds: float = 0.0) -> Dict[str, Any]:
    """Add a finished run to the thread's ledger; wake it if results arrived meanwhile."""
    try:
        wm = _s._load_worker(worker_id) if worker_id else None
    except Exception:
        wm = None
    w_status = str((wm or {}).get("status") or "").strip().lower()
    reason = ""
    if isinstance(wm, dict):
        for k in ("rejection_reason", "stop_reason", "reason"):
            val = wm.get(k)
            if val:
                reason = str(val).strip()[:200]
                break

    def fn(e):
        led = e.setdefault("ledger", {"tokens": 0, "seconds": 0.0})
        try:
            tok = int(tokens or 0)
        except (TypeError, ValueError):
            tok = 0
        try:
            sec = float(seconds or 0.0)
        except (TypeError, ValueError):
            sec = 0.0
        led["tokens"] = int(led.get("tokens") or 0) + tok
        led["seconds"] = float(led.get("seconds") or 0.0) + sec
        e["last_run_status"] = w_status
        if reason:
            e["last_run_reason"] = reason
        if e.get("active_run") == worker_id:
            e["active_run"] = ""
            e["status"] = "idle" if (not w_status or w_status == "completed") else w_status

    try:
        entry = _entry_update(tid, fn)
    except Exception:
        return {}
    if entry.get("inbox"):
        try:
            from worker_supervision import thread_wake
            if hasattr(thread_wake, "queue_thread"):
                thread_wake.queue_thread(tid)
        except Exception:
            pass
    return entry


def inbox_put(tid: str, text: str, from_worker: str = "") -> bool:
    """Queue a result for the thread. A thread's own run never fills its own inbox."""
    done = {"ok": False}

    def fn(e):
        if str(e.get("status") or "") in ("stopped", "closed"):
            return
        if from_worker and from_worker in (e.get("runs") or []):
            return
        e.setdefault("inbox", []).append({"text": str(text), "from": from_worker, "ts": time.time()})
        done["ok"] = True
    _entry_update(tid, fn)
    return done["ok"]


def inbox_take(tid: str) -> List[str]:
    """Return and clear the thread's queued results."""
    got: List[str] = []

    def fn(e):
        got.extend(str(i.get("text") or "") for i in (e.get("inbox") or []))
        e["inbox"] = []
    _entry_update(tid, fn)
    return got


def thread_of(worker_id: str) -> str:
    """The thread whose runs include this worker, else ''."""
    for tid, e in registry().items():
        if worker_id and worker_id in ((e or {}).get("runs") or []):
            return tid
    return ""


def adopt_chain(root_wid: str) -> str:
    """Move a legacy worker-id thread (a superseded_by chain) into one native record. Returns its thread id."""
    root = _s._load_worker(root_wid) or {}
    if not root:
        return ""
    if root.get("thread_id"):
        return str(root["thread_id"])
    pairs, wid, meta = [], root_wid, root
    for _ in range(200):
        pairs.append((wid, meta))
        nxt = str(meta.get("superseded_by") or "")
        if not nxt or any(nxt == w for w, _m in pairs):
            break
        wid, meta = nxt, _s._load_worker(nxt) or {}
        if not meta:
            break
    runs = [w for w, _m in pairs]
    last = pairs[-1][1]
    active_states = getattr(_s, "ACTIVE_WORKER_STATES", ("pending_approval", "launching", "running", "stopping"))
    active = runs[-1] if str(last.get("status") or "") in active_states else ""
    tokens = sum(int((m.get("usage") or {}).get("total_tokens") or 0) for _w, m in pairs)
    kind = str(root.get("thread_kind") or "independent")
    with _LOCK:
        reg = registry()
        tid = next((k for k, e in reg.items() if isinstance(e, dict)
                    and set(runs) & set(list(e.get("runs") or []) + [e.get("worker_id")])), "")
        if not tid:
            tid = _new_thread_id(reg)
            reg[tid] = {"name": str(root.get("role") or root_wid), "parent": "", "depth": 0,
                        "provider": str(root.get("provider") or ""), "created": time.time(),
                        "kind": kind if kind in ("child", "independent") else "independent",
                        "watch": "", "intervene": False, "goal": str(root.get("prompt") or "")[:1200],
                        "adopted_from": root_wid}
        e = reg[tid]
        e["runs"] = list(dict.fromkeys(list(e.get("runs") or []) + runs))
        e["worker_id"] = runs[-1]
        e["active_run"] = active
        e["status"] = "running" if active else "idle"
        e.setdefault("ledger", {"tokens": tokens, "seconds": 0.0})
        _s._save_json(REGISTRY, reg)
    for w, m in pairs:
        if not m.get("thread_id"):
            m["id"] = m.get("id") or w
            m["thread_id"] = tid
            _s._save_worker(m)
    return tid


def _resolve_thread(key: str) -> str:
    key = str(key or "").strip().lstrip("@")
    if not key:
        return ""
    reg = registry()
    if key in reg:
        tid = key
    else:
        matches = [(k, e) for k, e in reg.items() if isinstance(e, dict) and (
            str(e.get("name") or "").lower() == key.lower() or key in (e.get("runs") or []))]
        live = [k for k, e in matches if str(e.get("status") or "") not in ("stopped", "closed")]
        tid = live[-1] if live else (matches[-1][0] if matches else "")
    if not tid and _WORKER_ID_RE.fullmatch(key):
        meta = _s._load_worker(key) or {}
        root = str(meta.get("thread_root") or "")
        tid = str(meta.get("thread_id") or "") or adopt_chain(root if _WORKER_ID_RE.fullmatch(root) else key)
    return tid


def is_closed(tid: str) -> bool:
    return str((registry().get(tid) or {}).get("status") or "") in ("stopped", "closed")


def t_thread_send(thread: str, text: str) -> str:
    """Give a thread new work or a result: it joins the inbox and the thread wakes on its own conversation."""
    key = str(thread or "").strip().lstrip("@")
    text = str(text or "").strip()
    if not key or not text:
        return "Error: thread_send needs a thread and a text."
    tid = _resolve_thread(key)
    if not tid:
        return f"Error: no thread '{key}'. Use a thread_<6hex>, a thread name, or a worker id of the thread."
    if is_closed(tid):
        return f"Error: {tid} is closed; cannot queue message."
    # A run that ended (budget_stopped, failed, ...) must not pin the thread forever:
    # drop the stale active_run before queueing so the wake can start a fresh run.
    def clear_dead_run(e):
        rid = str(e.get("active_run") or "").strip()
        if not rid:
            return
        try:
            wstatus = str((_s._load_worker(rid) or {}).get("status") or "")
        except Exception:
            wstatus = ""
        if wstatus not in ("pending", "pending_approval", "launching", "running", "starting"):
            e["active_run"] = ""
            e["status"] = "idle"

    _entry_update(tid, clear_dead_run)
    ent = registry().get(tid) or {}
    if ent.get("native") and ent.get("conversation"):  # a native chat: straight in, never a worker run
        res = native_send(dict(ent, id=tid), text)
        if res.get("delivered"):
            conv_now = (registry().get(tid) or {}).get("conversation") or ent["conversation"]
            return f"{tid}: delivered natively to {conv_now} ({res.get('method') or ent.get('provider')})."
        return f"Error: {tid} could not take the message: {res.get('detail') or 'not delivered'}"
    if ent.get("kind") == "independent" and not ent.get("active_run"):
        conv = str(ent.get("conversation") or "").strip()
        prov = str(ent.get("provider") or "").strip().lower()
        runs = ent.get("runs") or []
        if (not conv or not prov or prov == "auto") and runs:
            with contextlib.suppress(Exception):
                last_w = _s._load_worker(runs[-1]) or {}
                if not conv:
                    conv = str(last_w.get("conversation") or "").strip()
                if not prov or prov == "auto":
                    prov = str(last_w.get("provider") or "").strip().lower()
        if conv and prov and prov != "auto":
            try:
                from providers import lines as provider_lines
                res = provider_lines.send_to_chat(conv, text, source=prov)
                if isinstance(res, dict) and (res.get("delivered") or res.get("ok")):
                    return f"{tid}: delivered natively to {conv} ({res.get('method') or prov})."
            except Exception:
                pass
    inbox_put(tid, text)
    from worker_supervision import thread_wake
    thread_wake.queue_thread(tid)
    return f"{tid}: queued. It wakes on its own conversation as soon as its current run (if any) ends."


def _native_holder(conv: str, src: str) -> Any:
    """(provider holding the conversation now, has it moved) from the swap engine, so a HUD switch counts."""
    rec = None
    with contextlib.suppress(Exception):
        from transplant import engine
        rec = engine.conversation_for(conv)[1]
    if not rec:
        return src, False
    segs = rec.get("segments") or []
    cur = str(rec.get("current_provider") or (segs[-1].get("provider") if segs else "") or src).strip().lower()
    return cur or src, len(segs) > 1


def _native_deliver(ent: Dict[str, Any], conv: str, src: str, target: str, moved: bool, text: str, model: str) -> Dict[str, Any]:
    from providers import lines as provider_lines
    res: Dict[str, Any] = {}
    if target != src or moved:  # the conversation lives (or goes) elsewhere: the HUD's own provider switch
        with contextlib.suppress(Exception):
            res = provider_lines.send_to_chat(conv, text, source=src, target_provider=target, model=model, swap=True) or {}
        return res if (res.get("delivered") or res.get("ok")) else dict(res, delivered=False)
    with contextlib.suppress(Exception):
        res = provider_lines.send_to_chat(conv, text, source=src) or {}
    if res.get("delivered") or res.get("ok"):
        return res
    if src in provider_lines.HEADLESS_CONTINUE:  # a just-launched chat may not be listed yet
        try:
            ok, method, _info = provider_lines._continue_headless(src, conv, text, str(ent.get("project_dir") or ""), model=model)
        except Exception as e:
            ok, method = False, f"launch failed: {e}"
        if ok:
            return {"delivered": True, "ok": True, "method": "queued" if method == "queued" else "headless", "chat_id": conv}
        return {"delivered": False, "detail": f"{res.get('detail') or ''}; headless: {method}".strip("; ")}
    return {"delivered": False, "detail": str(res.get("detail") or "not delivered")}


def native_send(ent: Dict[str, Any], text: str) -> Dict[str, Any]:
    """Text straight into a native thread's own chat. Like a worker thread's wake, the principal moves when
    its provider is under the quota floor, its model is down, or the send stalls: the chat switches
    provider through the HUD's swap (same conversation, same thread record) and the move is logged."""
    from providers import lines as provider_lines
    from worker_supervision import thread_wake as _tw
    conv = str(ent.get("conversation") or "").strip()
    src = str(ent.get("provider") or "").strip().lower()
    tid = str(ent.get("id") or "")
    if not conv or not src or src == "auto":
        return {"delivered": False, "detail": "no conversation"}
    with contextlib.suppress(Exception):  # a launch placeholder (subway-*) the provider has since named
        real = str(provider_lines._load_handoff_map().get(conv) or "")
        disc = provider_lines.SESSION_DISCOVERY.get(src)
        if not real and conv.startswith("subway-") and disc:  # the launcher exited before it could bind the id
            real = str(disc(str(ent.get("project_dir") or ""), float(ent.get("created") or 0)) or "")
            if real:
                provider_lines.record_real_session(src, conv, real)
        if real and real != conv:
            conv = real
            if tid:
                set_conversation(tid, real)
    cur, moved = _native_holder(conv, src)
    if cur == src:
        model = str(ent.get("model") or "")
    else:
        model = str(ent.get("principal_model") or "") if str(ent.get("principal_provider") or "") == cur else ""

    def transfer(last: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            return _tw._choose_principal(ent, last, cur, model, []).get("transfer")
        except Exception:
            return None

    def note(tr: Dict[str, Any]) -> str:
        return (f"[PRINCIPAL TRANSFER] You take over this thread from {tr['from']} ({tr['reason']}). "
                "The conversation so far is above.\n")

    tr = transfer({})
    if tr:
        to_p, _, to_m = tr["to"].partition("/")
        res = _native_deliver(ent, conv, src, to_p, True, note(tr) + text, to_m)
    else:
        offer = ""
        with contextlib.suppress(Exception):
            if tid and str(ent.get("transfer_origin") or "").partition("/")[0] != cur:  # not once it is back there
                offer = _tw._handback_offer(tid, ent, native=True)
        res = _native_deliver(ent, conv, src, cur, moved, (offer + "\n" if offer else "") + text, model)
        if not res.get("delivered"):
            tr = transfer({"status": "stalled"})
            if tr:
                to_p, _, to_m = tr["to"].partition("/")
                res = _native_deliver(ent, conv, src, to_p, True, note(tr) + text, to_m)
    if tr and res.get("delivered") and tid:  # logged only once the move really happened
        _tw._record_transfer(tid, ent, tr, text)
        _entry_update(tid, lambda e: e.update(principal_provider=tr["to"].partition("/")[0],
                                              principal_model=tr["to"].partition("/")[2]))
        res["transfer"] = tr
    return res


def t_thread_close(thread: str, reason: str = "", cascade: bool = True) -> str:
    """Close a thread: status stopped, inbox cleared, wake timer cancelled, active run stopped; children too when cascade."""
    tid = _resolve_thread(str(thread or "").strip().lstrip("@"))
    if not tid:
        return f"Error: no thread '{thread}'."
    closed = []

    def close_one(t):
        if t in closed:
            return
        closed.append(t)
        run = {}

        def fn(e):
            run["id"] = str(e.get("active_run") or "")
            e["status"] = "stopped"
            e["closed_at"] = time.time()
            e["close_reason"] = str(reason or "")[:300]
            e["inbox"] = []

        _entry_update(t, fn)
        from worker_supervision import thread_wake
        thread_wake.cancel_thread(t)
        from workers.spawn import _emit_thread_lifecycle_manifest
        _emit_thread_lifecycle_manifest(t, "close", reason=reason)
        rid = run.get("id") or ""
        if rid and str((_s._load_worker(rid) or {}).get("status") or "") in ("pending", "pending_approval", "launching", "running", "starting"):
            from workers.spawn import t_stop_worker
            t_stop_worker(rid, reason=f"thread {t} closed")
        if cascade:
            for k, e in list(registry().items()):
                if isinstance(e, dict) and str(e.get("parent") or "").lstrip("@") == t:
                    close_one(k)

    close_one(tid)
    with contextlib.suppress(Exception):
        from threads import reopen as thread_reopen
        reg = registry()
        for t in closed:
            thread_reopen.release_thread_locks(t, (reg.get(t) or {}).get("runs") or [])
    return f"Closed {', '.join(closed)}. They take no new results and are never woken, doctored or relaunched."


def t_thread_reopen(
    thread: str,
    message: str = "",
    text: str = "",
    provider: str = "",
    model: str = "",
    reason: str = "",
    max_tokens: Optional[int] = None,
    max_seconds: Optional[int] = None,
    max_tool_calls: Optional[int] = None,
    _by: str = "",
) -> str:
    """Reopen a closed thread for fresh work with its memory, without re-running old work."""
    from threads import reopen as thread_reopen
    return thread_reopen.reopen_thread(
        thread=thread,
        message=message,
        text=text,
        provider=provider,
        model=model,
        reason=reason,
        max_tokens=max_tokens,
        max_seconds=max_seconds,
        max_tool_calls=max_tool_calls,
        _by=_by,
    )
