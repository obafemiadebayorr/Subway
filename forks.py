"""Forks, rewind and resume engine for Subway (W13).

Handles:
- workers_after_rewind: identifying workers started after rewind point.
- create_git_checkpoint: restorable git checkpoints before rewinding.
- carry_over_parent_state: carrying over mode, budget, and file claims from parent.
- rewind_thread / fork_thread / fork_conversation: rewind and fork orchestration.
- native_fork_args / native_fork_cmd / apply_fork: provider CLI fork flags.
- PROVIDER_RESUME_SUPPORT table and session resume logic for retry/rejection.
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import server as _s
from threads import log as threadlog
import threads

# Provider resume capability table
PROVIDER_RESUME_SUPPORT: Dict[str, Dict[str, Any]] = {
    "claude": {
        "supported": True,
        "mechanism": "cli_flag",
        "flag": "--resume",
        "fork_flag": "--fork-session",
        "description": "Claude Code supports native fork via `claude --resume <session_id> --fork-session`",
    },
    "antigravity": {
        "supported": False,
        "mechanism": "primer",
        "flag": None,
        "fork_at": "forks_store",
        "description": "Antigravity's CLI has no fork flag, so a whole-chat launch uses a primer; a fork at a turn "
                       "is native (forks_store/antigravity.py copies the conversation up to that turn)",
    },
    "opencode": {
        "supported": True,
        "mechanism": "cli_flag",
        "flag": "--session",
        "fork_flag": "--fork",
        "description": "OpenCode supports native fork via `opencode run --session <session_id> --fork`",
    },
    "pi": {
        "supported": True,
        "mechanism": "cli_flag",
        "flag": "--fork",
        "fork_flag": "--fork",
        "description": "Pi supports native fork via `pi --fork <path|id>`",
    },
    "codex": {
        "supported": True,
        "mechanism": "cli_flag",
        "flag": "fork",
        "fork_flag": "fork",
        "description": "Codex supports native fork via `codex fork <session_id>`",
    },
}


def workers_after_rewind(thread_id: str, rewind_timestamp: float) -> List[Dict[str, Any]]:
    """Identify all workers in _s.WORKERS_DIR belonging to thread_id whose created_at/started_at is after rewind_timestamp."""
    matched = []
    workers_dir = str(getattr(_s, "WORKERS_DIR", os.path.join(_s.SUBWAY_DIR, "workers")))
    if not os.path.isdir(workers_dir):
        return matched

    for entry in os.scandir(workers_dir):
        if not entry.is_dir() and not entry.name.endswith(".json"):
            continue
        state_file = entry.path if entry.name.endswith(".json") else os.path.join(entry.path, "state.json")
        if not os.path.isfile(state_file):
            continue
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue

        worker_thread = data.get("thread_id") or data.get("parent_thread") or data.get("chat_id")
        # Match thread_id or check if thread_id matches worker or parent
        if worker_thread != thread_id and data.get("worker_id") != thread_id:
            # Also check if thread_id is substring or matches initiator
            if data.get("initiator") != thread_id:
                continue

        created_at = float(data.get("created_at") or data.get("started_at") or 0.0)
        if created_at > rewind_timestamp:
            matched.append({
                "worker_id": data.get("worker_id") or entry.name.replace(".json", ""),
                "thread_id": worker_thread,
                "created_at": created_at,
                "status": data.get("status", "unknown"),
                "role": data.get("role", ""),
            })

    matched.sort(key=lambda w: w.get("created_at", 0.0))
    return matched


def create_git_checkpoint(base_dir: Optional[str] = None, note: str = "") -> Dict[str, Any]:
    """Create a restorable git checkpoint before rewinding.
    
    Never discard uncommitted user work without creating a restorable checkpoint first!
    Saves patch under _s.SUBWAY_DIR / 'checkpoints' / f'ckpt_{id}.patch' + metadata JSON.
    """
    ckpt_id = uuid.uuid4().hex[:12]
    checkpoints_dir = os.path.join(str(_s.SUBWAY_DIR), "checkpoints")
    os.makedirs(checkpoints_dir, exist_ok=True)

    patch_file = os.path.join(checkpoints_dir, f"ckpt_{ckpt_id}.patch")
    meta_file = os.path.join(checkpoints_dir, f"ckpt_{ckpt_id}.json")

    cwd = base_dir or os.getcwd()
    # Check if in a git repo
    is_git = False
    diff_content = ""
    stash_ref = None
    try:
        res = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=cwd, capture_output=True, text=True)
        if res.returncode == 0 and "true" in res.stdout:
            is_git = True
    except Exception:
        pass

    if is_git:
        try:
            # Try git diff HEAD to capture working copy and staged changes
            diff_res = subprocess.run(["git", "diff", "HEAD"], cwd=cwd, capture_output=True, text=True)
            diff_content = diff_res.stdout
            if not diff_content:
                # Try untracked or clean diff
                diff_res2 = subprocess.run(["git", "diff"], cwd=cwd, capture_output=True, text=True)
                diff_content = diff_res2.stdout
            # Try git stash create
            stash_res = subprocess.run(["git", "stash", "create", f"subway_checkpoint_{ckpt_id}"], cwd=cwd, capture_output=True, text=True)
            if stash_res.returncode == 0 and stash_res.stdout.strip():
                stash_ref = stash_res.stdout.strip()
        except Exception:
            pass

    with open(patch_file, "w", encoding="utf-8") as f:
        f.write(diff_content)

    meta = {
        "checkpoint_id": ckpt_id,
        "created_at": time.time(),
        "note": note,
        "patch_file": patch_file,
        "is_git": is_git,
        "stash_ref": stash_ref,
        "cwd": cwd,
    }
    with open(meta_file, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)

    return meta


def carry_over_parent_state(parent_id: str, new_session_id: str) -> Dict[str, Any]:
    """Carry over mode (permission_mode, terminal_mode), budget_tokens, and file claims from parent."""
    carried: Dict[str, Any] = {
        "permission_mode": None,
        "terminal_mode": None,
        "budget_tokens": None,
        "claims_copied": 0,
    }

    # 1. Permission and terminal mode overrides (copied ONLY if parent has its own per-chat override)
    import security.permissions as permissions
    pid = str(parent_id or "").strip()
    if pid:
        override = _s._load_json("thread_settings.json").get(pid)
        if isinstance(override, dict):
            perm_mode = override.get("permission_mode")
            if perm_mode in _s.PERMISSION_MODES:
                permissions.set_permission_mode(perm_mode, new_session_id)
                carried["permission_mode"] = perm_mode

            term_mode = override.get("terminal_mode")
            if term_mode in _s.PERMISSION_MODES:
                permissions.set_terminal_mode(term_mode, new_session_id)
                carried["terminal_mode"] = term_mode

    # 2. Budget (copied ONLY if parent has its own per-chat budget)
    from usage.budget import chat_budget_for, set_chat_budget
    tokens, source = chat_budget_for(parent_id)
    if source == "chat" and tokens is not None:
        set_chat_budget(tokens, new_session_id)
        carried["budget_tokens"] = tokens

    # 3. Leases from locks.json
    from cli_tools.locks import t_claim_file
    now = time.time()
    locks_data = _s._load_json("locks.json")
    if isinstance(locks_data, dict):
        for fp, lease in locks_data.items():
            if isinstance(lease, dict) and lease.get("holder") == parent_id:
                expires_at = float(lease.get("expires_at") or 0.0)
                if expires_at > now:
                    purpose = lease.get("purpose") or f"Carried over from {parent_id}"
                    duration_seconds = max(60, int(expires_at - now))
                    t_claim_file(
                        filepath=fp,
                        holder=new_session_id,
                        duration_seconds=duration_seconds,
                        purpose=purpose,
                    )
                    carried["claims_copied"] += 1

    return carried


def rewind_thread(
    thread_id: str,
    at: Optional[float] = None,
    note: str = "",
    base_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute rewind for a thread/composer session:
    1. Create a restorable git checkpoint first (NEVER discard uncommitted user work).
    2. Record "rewound" thread event.
    3. Identify and return workers started after the rewind point.
    """
    rewind_ts = float(at) if at is not None else time.time()
    bdir = base_dir or str(_s.SUBWAY_DIR)

    # 1. Create restorable checkpoint
    ckpt = create_git_checkpoint(note=note or f"Rewind of {thread_id} at {rewind_ts}")

    # 2. Record "rewound" thread event
    threadlog.record_event(
        base_dir=bdir,
        thread_id=thread_id,
        kind="rewound",
        detail={"at": rewind_ts, "note": note, "checkpoint_id": ckpt.get("checkpoint_id")},
    )

    # 3. Report workers started after rewind point
    after_workers = workers_after_rewind(thread_id, rewind_ts)

    return {
        "result": "ok",
        "thread_id": thread_id,
        "checkpoint_id": ckpt.get("checkpoint_id"),
        "rewound_at": rewind_ts,
        "workers_after_rewind": after_workers,
    }


def fork_thread(
    thread_id: str,
    at: Optional[float] = None,
    carry_over: bool = True,
    base_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute fork for a thread/composer session:
    1. Fork thread at `at`.
    2. Link child to parent with a "forked" edge in threads.py.
    3. Record "forked" thread event.
    4. Carry over mode/budget/claims when requested.
    """
    fork_ts = float(at) if at is not None else time.time()
    bdir = base_dir or str(_s.SUBWAY_DIR)
    fork_id = f"fork_{uuid.uuid4().hex[:8]}"

    # Link sub-workers/child to parent in threads.py
    threads.record_edge(
        thread_id,
        fork_id,
        kind="forked",
        detail={"at": fork_ts},
        base_dir=bdir,
    )

    # Record thread event in threadlog
    threadlog.record_event(
        base_dir=bdir,
        thread_id=fork_id,
        kind="forked",
        detail={"parent_id": thread_id, "fork_id": fork_id, "at": fork_ts},
    )

    carried = {}
    if carry_over:
        carried = carry_over_parent_state(thread_id, fork_id)

    return {
        "result": "ok",
        "fork_id": fork_id,
        "parent_id": thread_id,
        "forked_at": fork_ts,
        "carried_over": carried,
    }


def native_fork_args(provider: str, session_id: str, at_message: str = "") -> Optional[List[str]]:
    """Return native CLI fork flags for a provider, or None if unsupported/empty session_id.

    at_message (Claude only): the transcript uuid to fork at; the new session holds the
    conversation up to and including that message (`--resume-session-at`)."""
    sid = (session_id or "").strip()
    if not sid:
        return None
    prov = (provider or "").strip().lower()
    if prov == "claude":
        at = (at_message or "").strip()
        return ["--resume", sid, "--fork-session"] + (["--resume-session-at", at] if at else [])
    if prov in ("opencode", "local"):
        return ["--session", sid, "--fork"]
    if prov == "pi":
        return ["--fork", sid]
    return None


def native_fork_cmd(provider: str, session_id: str, prompt: str = "") -> list[str] | None:
    """Return argv for a provider's native fork command, or None if unsupported/empty session_id."""
    sid = (session_id or "").strip()
    if not sid:
        return None
    prov = (provider or "").strip().lower()
    p = (prompt or "")
    args = native_fork_args(prov, sid)
    if prov == "claude" and args is not None:
        cmd = ["claude"] + args
        if p:
            cmd += ["-p", p]
        return cmd
    if prov == "opencode" and args is not None:
        cmd = ["opencode", "run"] + args
        if p:
            cmd.append(p)
        return cmd
    if prov == "pi" and args is not None:
        cmd = ["pi"] + args
        if p:
            cmd += ["-p", p]
        return cmd
    if prov == "codex":
        cmd = ["codex", "fork", sid]
        if p:
            cmd.append(p)
        return cmd
    return None


import re
from typing import Optional, Dict, Any, List

NATIVE_FORK = ("claude", "pi", "opencode")


def primer_text(chat_id: str, prompt: str = "") -> str:
    """Opening context for a fork on a provider without a native fork: the parent's decisions."""
    try:
        from cli_tools.chats import t_read_chat
        decisions = str(t_read_chat(chat_id=chat_id, mode="decisions"))[:12000]
    except Exception as e:
        decisions = f"(could not read parent: {e})"
    return f"You continue from chat {chat_id}. Its decisions so far:\n{decisions}\n\n" + (prompt or "")


def apply_fork(provider: str, cmd: list, thread_id: str) -> tuple:
    """(cmd, method) for a forked launch: native flags where the CLI has them, else 'primer'."""
    cmd = list(cmd)
    for flag in ("--resume", "--session", "--conversation"):
        while flag in cmd:
            i = cmd.index(flag)
            del cmd[i:i + 2]
    args = native_fork_args(provider, thread_id)
    if args is not None:
        return cmd + args, "native"
    return cmd, "primer"


def fork_conversation(chat_id: str, provider: str = "", prompt: str = "", base_dir: Optional[str] = None) -> Dict[str, Any]:
    """Fork a chat and launch the fork: native on Claude, pi and OpenCode, a decisions primer elsewhere."""
    res = fork_thread(chat_id, base_dir=base_dir)   # keeps edge/event/carry-over
    cmd = native_fork_cmd(provider, chat_id, prompt)
    if cmd is not None:
        res["command"] = cmd  # for display only
    from workers.spawn import t_spin_worker
    out = str(t_spin_worker(role=f"Fork of {chat_id[:12]}", prompt=prompt or "Continue from here.",
                            provider=provider or "auto", thread=chat_id, fork=True))
    m = re.search(r"worker_[0-9a-f]{6}", out)
    method = "native" if (provider or "").lower() in NATIVE_FORK else "primer"
    res.update(worker_id=m.group(0) if m else "", launch=out[:400], method=method)
    if method == "primer":
        res["primer"] = primer_text(chat_id, prompt)
    return res


def claude_fork_point(path: str, cut_ts: float, role: str = "assistant", text: str = "") -> str:
    """The transcript uuid a Claude fork at one HUD row should resume at.

    Rows carry the exchange's start time (the human message's timestamp). A user row forks at
    that human message; an assistant row forks at the last main-chain record of its exchange,
    or, for a mid-exchange reply (a hook break), at the record holding that reply's text.
    Returns "" when the row can't be placed (the caller falls back to a transplant)."""
    import json as _json
    try:
        from transplant.ir import norm_ts
    except Exception:
        norm_ts = None
    recs = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"uuid"' not in line:
                    continue
                try:
                    o = _json.loads(line)
                except Exception:
                    continue
                if not isinstance(o, dict) or not o.get("uuid") or o.get("isSidechain"):
                    continue
                if o.get("type") not in ("user", "assistant"):
                    continue
                recs.append(o)
    except OSError:
        return ""

    def ts_of(o):
        t = o.get("timestamp")
        try:
            return float(norm_ts(t)) if norm_ts and t else None
        except Exception:
            return None

    def human(o):
        if o.get("type") != "user" or o.get("isMeta") or o.get("isCompactSummary"):
            return False
        c = (o.get("message") or {}).get("content")
        if isinstance(c, str):
            return bool(c.strip())
        return isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "text" for b in c)

    start = None
    for i, o in enumerate(recs):
        t = ts_of(o)
        if human(o) and t is not None and abs(t - float(cut_ts)) < 0.002:
            start = i
    if start is None:
        return ""
    if role == "user":
        return str(recs[start]["uuid"])
    end = len(recs)
    for j in range(start + 1, len(recs)):
        if human(recs[j]):
            end = j
            break
    body = recs[start + 1:end]
    if not body:
        return ""
    want = (text or "").strip()[:200]
    if want:
        for j in range(len(body) - 1, -1, -1):
            o = body[j]
            if o.get("type") != "assistant":
                continue
            c = (o.get("message") or {}).get("content")
            parts = [b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"] if isinstance(c, list) else [str(c or "")]
            if any(want and p.strip().startswith(want[:120]) for p in parts):
                # The final reply forks at the exchange's last record; a mid-exchange one at its own.
                last_asst = max(k for k, x in enumerate(body) if x.get("type") == "assistant")
                return str((body[last_asst] if j == last_asst else o)["uuid"])
    return str(body[-1]["uuid"])


_TARGETS_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}


def fork_targets(ttl: float = 60.0) -> Dict[str, Dict[str, bool]]:
    """{provider: {launch, native_at}}: a fork can only start where a headless launcher and its
    binary exist; native_at says a same-provider fork at a turn copies the provider's own session
    (anything else becomes a transplant)."""
    import time as _time
    now = _time.time()
    if _TARGETS_CACHE["data"] is not None and now - float(_TARGETS_CACHE["at"]) < ttl:
        return _TARGETS_CACHE["data"]
    from providers import lines as fl
    import forks_store
    out: Dict[str, Dict[str, bool]] = {}
    for prov, entry in getattr(fl, "HEADLESS_CONTINUE", {}).items():
        try:
            launch = bool(fl._find_headless_bin(entry[0]))
        except Exception:
            launch = False
        out[prov] = {"launch": launch, "native_at": prov == "claude" or forks_store.fork_fn(prov) is not None}
    for alias, prov in forks_store.ALIASES.items():
        if prov in out and alias not in out:
            out[alias] = dict(out[prov])
    _TARGETS_CACHE.update(at=now, data=out)
    return out
