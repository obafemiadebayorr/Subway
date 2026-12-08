from __future__ import annotations

import os
import time

import server as _s
_WATCH_REPORTED: dict[str, set[str]] = {}


def _swarm_prefix(notes):
    if not notes:
        return ""
    return "Swarm retries that left the queue:\n" + "\n".join("- " + n for n in notes) + "\n\n"



def _format_ended_worker(w: dict) -> str:
    wid = w.get("id", "")
    role = w.get("role", "")
    status = w.get("status", "")
    exit_code = w.get("exit_code")

    v = w.get("verdict")
    v_str = v.strip().upper() if isinstance(v, str) else ""
    verdict_str = f" | verdict: {v_str}" if v_str in ("APPROVE", "REJECT") else ""

    report_text = w.get("report") or ""
    if isinstance(report_text, str) and report_text:
        # Strip standing rules if present
        if "SUBWAY STANDING RULES" in report_text:
            report_text = report_text.split("SUBWAY STANDING RULES")[0].rstrip()
        # Single-line snippet of first 400 chars, no raw line breaks
        snippet = " ".join(report_text[:400].split())
        report_str = f" | report: {snippet}"
    else:
        report_str = ""

    return f"Worker `{wid}` ({role}) ended: {status}, exit {exit_code}{verdict_str}{report_str}"


def t_watch_workers(wait_seconds: int = 50) -> str:
    """Wait for something that needs attention: a permission request, or a worker finishing."""
    caller_id = _s._self_id() if hasattr(_s, "_self_id") else ""
    reported = _WATCH_REPORTED.setdefault(caller_id, set())

    for w in _s._all_workers():
        if w.get("status") == "pending_approval" and not w.get("approved"):
            created = float(w.get("created_ts") or 0)
            if created and time.time() - created < 20:
                continue  # Just queued: give it the same grace as notify_if_still_waiting.
            _s.notify_desktop_event(f"worker_waiting|{w['id']}", "Subway",
                                 f"Worker {w['id']} waiting on your approval")

    deadline = time.time() + max(1, min(int(wait_seconds), 55))
    while True:
        pending = _s._pending_permissions()
        if pending:
            urgent_p = [p for p in pending if (_s._load_worker(p["worker_id"]) or {}).get("priority") == "urgent"]
            if urgent_p:
                running = [w["id"] for w in _s._all_workers() if w["id"] != urgent_p[0]["worker_id"] and w.get("status") in _s.ACTIVE_WORKER_STATES]
                extra = f"\nStill running: {', '.join(running)}." if running else ""
                return f"{_s.permission_text(pending)}{extra}"
            return _s.permission_text(pending)

        all_w = _s._all_workers()
        newly_ended = [
            w for w in all_w
            if w.get("status") not in _s.ACTIVE_WORKER_STATES
            and w.get("id")
            and w["id"] not in reported
        ]

        if newly_ended:
            lines = []
            for w in newly_ended:
                reported.add(w["id"])
                lines.append(_format_ended_worker(w))
            return "\n".join(lines)

        active = [w for w in all_w if w.get("status") in _s.ACTIVE_WORKER_STATES]
        if not active:
            return "No active workers."

        if time.time() >= deadline:
            break

        rem = min(1.0, max(0.05, deadline - time.time()))
        try:
            import security.permissions as _perm
            _perm.wait_for_activity(timeout=rem)
        except Exception:
            time.sleep(rem)
    return "Nothing new. Workers are still running."


CHAIN_CHILD_WAIT = 15


def t_await_worker(worker_id: str = "", timeout_seconds: int = 600, follow_chain: bool = True) -> str:
    """Block until a worker finishes, then return its own report.

    The native subagent shape: one call that returns the result. Spawning plus waiting
    for a later wake is the fallback for clients that cannot hold a call open.
    """
    wid = str(worker_id or "").strip()
    if not _s.WORKER_ID_RE.match(wid):
        return f"Invalid worker ID `{wid}`. Expected worker_<6 hex>."

    start_time = time.monotonic()
    curr_id = wid
    chain_lines: list[str] = []
    seen = {curr_id}
    hops = 0
    max_hops = 50

    last_meta: dict[str, Any] = {}
    last_status = "unknown"
    budget_exhausted = False

    while True:
        elapsed = time.monotonic() - start_time
        remaining_budget = max(0.0, float(timeout_seconds) - elapsed)
        if remaining_budget <= 0.0:
            budget_exhausted = True
            break

        meta = _s.wait_for_worker(curr_id, timeout_seconds=remaining_budget)
        last_meta = meta
        status = str(meta.get("status") or "unknown")
        last_status = status

        if not meta.get("wait_timed_out"):
            waiter = _s._self_id()
            if waiter and waiter != "unknown" and waiter != curr_id:
                from threads import edges as thread_edges
                thread_edges.edge("waited_on", waiter, curr_id, {"status": status})

        if meta.get("wait_timed_out"):
            # Timed out on curr_id
            break

        if not follow_chain:
            break

        _u = meta.get("unit") if isinstance(meta.get("unit"), dict) else {}
        _last_unit = bool(_u.get("total")) and not meta.get("then") and int(_u.get("index") or 0) + 1 >= int(_u.get("total") or 0)
        has_chain_steps = bool(meta.get("then") or _u) and not _last_unit
        if not has_chain_steps or hops >= max_hops:
            break

        # Poll parent meta up to CHAIN_CHILD_WAIT seconds (sleep 1s) for triggered to appear
        child_id = None
        child_meta = None
        poll_start = time.monotonic()
        while time.monotonic() - poll_start < CHAIN_CHILD_WAIT:
            parent_meta = _s._load_worker(curr_id) or meta
            triggered = parent_meta.get("triggered")
            if isinstance(triggered, list) and triggered:
                potential_child = str(triggered[-1])
                if potential_child and potential_child not in seen:
                    child_id = potential_child
                    child_meta = _s._load_worker(child_id) or {}
                    break
            time.sleep(1)

        if not child_id:
            chain_lines.append(f"Chain: ended at {curr_id}; no next step started (check worker_status).")
            break

        # Record chain continuation line
        is_rev = bool(child_meta.get("verdict") or child_meta.get("is_reviewer")) if child_meta else False
        if is_rev:
            chain_lines.append(f"Chain: {curr_id} ended ({status}); reviewed by {child_id}")
        else:
            chain_lines.append(f"Chain: {curr_id} ended ({status}); continued as {child_id}")

        seen.add(child_id)
        curr_id = child_id
        hops += 1

    lines = [f"# Worker `{wid}`", f"Status: {last_status}"]
    if last_meta.get("exit_code") is not None:
        lines.append(f"Exit code: {last_meta['exit_code']}")
    if last_meta.get("reason"):
        lines.append(f"Reason: {last_meta['reason']}")
    if last_meta.get("wait_timed_out") or budget_exhausted:
        if follow_chain and curr_id != wid:
            lines.append(f"Chain still running at {curr_id} after {timeout_seconds}s. Call await_worker({curr_id}) again.")
        else:
            lines.append(f"Still running after {timeout_seconds}s. Call await_worker again, or worker_status.")

    lines.extend(chain_lines)
    if follow_chain and not last_meta.get("wait_timed_out") and not budget_exhausted:
        # If follow_chain was enabled and chain completed (or only 1 worker with no chain)
        lines.append(f"Chain end: {curr_id} {last_status}")

    unit = last_meta.get("unit") or last_meta.get("units") or last_meta.get("chain")
    if isinstance(unit, dict):
        cwd = str(unit.get("cwd") or "")
        if cwd:
            try:
                from workers import units as _units
                manifest = _units.load_manifest(cwd)
                if manifest:
                    _units.summary(manifest)  # ensure available/valid
                    total = len(manifest.get("units") or [])
                    done = sum(1 for e in (manifest.get("units") or []) if isinstance(e, dict) and e.get("status") == "done")
                    lines.append(f"Chain: {done}/{total} units done")
            except Exception:
                pass

    report = str(last_meta.get("report") or "").strip()
    lines.append("")
    lines.append(report if report else "No final report: the worker did not write one.")
    return "\n".join(lines)


def t_worker_status(worker_id: str = "", track: str = "", all: bool = False) -> str:
    """Check the execution status and output tail of worker subagents."""
    _swarm_notes = []
    try:
        from workers.spawn import retry_swarm_pending
        _swarm_notes = retry_swarm_pending()
    except Exception:
        pass
    if worker_id:
        from network import peers as _peers
        if _peers.split_worker(worker_id):
            return _swarm_prefix(_swarm_notes) + _peers.remote_worker_status(worker_id)
    return _swarm_prefix(_swarm_notes) + _s.poll_guard_check("worker_status", worker_id or track, _t_worker_status_impl(worker_id, track, all=all))


def _t_worker_status_impl(worker_id: str = "", track: str = "", all: bool = False) -> str:
    if worker_id:
        match = [r for r in _s._all_workers(include_archive=True) if r.get("id") == worker_id or worker_id in r.get("id", "")]
        if match:
            return _s._worker_detail(match[0])
        log_file = _s._log_file(worker_id) if _s.WORKER_ID_RE.match(worker_id) else ""
        if log_file and __import__('os').path.exists(log_file):
            # Try to detect if it's a pi log
            tail = ""
            try:
                with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
                # Heuristic: if it's mostly JSONL with message_end events, treat as pi
                lines = content.splitlines()
                is_pi = False
                for l in lines[:50]:  # check start
                    if '"type":"message_end"' in l or '"message_end"' in l:
                        is_pi = True
                        break
                if is_pi:
                    snippets = []
                    for line in reversed(lines):
                        line_s = line.strip()
                        if not line_s:
                            continue
                        if line_s.startswith("{"):
                            try:
                                import json as _json
                                ev = _json.loads(line_s)
                            except Exception:
                                continue
                            if ev.get("type") == "message_end":
                                msg = ev.get("message") or {}
                                if msg.get("role") == "assistant":
                                    text_parts = []
                                    c = msg.get("content")
                                    if isinstance(c, str):
                                        text_parts.append(c)
                                    elif isinstance(c, list):
                                        for item in c:
                                            if isinstance(item, dict):
                                                if item.get("type") == "text" and item.get("text"):
                                                    text_parts.append(str(item.get("text")))
                                                elif item.get("text"):
                                                    text_parts.append(str(item.get("text")))
                                    if text_parts:
                                        t = "\n".join([p for p in text_parts if p]).strip()
                                        if t:
                                            snippets.append(t)
                                            if len(snippets) >= 5:
                                                break
                                            continue
                            if ev.get("type") in ("tool_call", "tool_call_end") or ev.get("tool"):
                                tool_name = ev.get("tool") or ev.get("name") or ev.get("toolName")
                                if tool_name:
                                    snippets.append(f"[tool] {tool_name}")
                                    if len(snippets) >= 5:
                                        break
                                    continue
                        else:
                            snippets.append(line_s)
                            if len(snippets) >= 5:
                                break
                    if snippets:
                        tail = "\n\n".join(reversed(snippets))
                if not tail:
                    tail = _s._log_tail(log_file)
            except Exception:
                tail = _s._log_tail(log_file)
            if tail and len(tail) > 4000:
                tail = tail[-4000:]
            if tail:
                return f"# Worker `{worker_id}`\nMetadata was deleted, but its log survives:\n```text\n{tail}\n```"
        return f"Worker `{worker_id}` not found."
    if all:
        return _s.worker_listing(track=track, all=all)
    records = _s._all_workers(include_archive=False)
    if track:
        records = [r for r in records if (r.get("track") or "main") == track]
    records.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    total = len(records)
    shown = records[:25]
    lines = []
    for r in shown:
        rid = str(r.get("id") or "")
        status = str(r.get("status") or "")
        prov = str(r.get("provider") or "")
        model = str(r.get("model") or "")
        role = str(r.get("role") or "")[:50]
        calls = r.get("tool_calls")
        try:
            calls = int(calls or 0)
        except (TypeError, ValueError):
            calls = 0
        lines.append(f"{rid} | {status} | {prov}/{model} | {role} | {calls} calls")
    # Log-only workers (metadata gone, log kept) count as track main, as in the full listing.
    if (track or "main") == "main":
        try:
            known = {str(r.get("id") or "") for r in records}
            for name in sorted(os.listdir(_s.WORKERS_DIR)):
                wid = name[:-4] if name.endswith(".log") else ""
                if wid and _s.WORKER_ID_RE.match(wid) and wid not in known \
                        and not os.path.exists(os.path.join(_s.WORKERS_DIR, wid + ".json")):
                    lines.append(f"{wid} | log only | - | - | -")
        except Exception:
            pass
    if total > len(shown):
        lines.append(f"… {total - len(shown)} more — pass worker_id=… for detail, or all=true for the full dump.")
    return "\n".join(lines) if lines else "No workers have been spawned yet."
