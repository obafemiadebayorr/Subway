"""Atomic schedule store and cron runner for Subway station schedules.

Schedules live in ``SUBWAY_DIR/schedules.json``. The store is read and
written under a module lock; writes go through a temp file + ``os.replace``
so readers never see a partial file.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

try:
    from system import os_wake as _os_wake
except Exception:  # pragma: no cover
    _os_wake = None  # type: ignore

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover - py<3.9 fallback unlikely
    ZoneInfo = None  # type: ignore

_FILENAME = "schedules.json"
_TMP_PREFIX = ".schedules-"
_TMP_SUFFIX = ".tmp"
_LOCK = threading.Lock()
_WORKER_RE = re.compile(r"worker_[0-9a-f]{6}")
_INSTANCE: Optional["Scheduler"] = None


def _server():
    """Lazy import so tests can monkeypatch ``server.SUBWAY_DIR``."""
    import server  # local import by design

    return server


def _path() -> str:
    """Current path of the schedule store (resolved at call time)."""
    return os.path.join(_server().SUBWAY_DIR, _FILENAME)


def _quarantine(path: str) -> None:
    try:
        os.replace(path, path + ".corrupt.%d" % int(time.time()))
    except OSError:
        pass


def _load_unlocked() -> List[Dict[str, Any]]:
    path = _path()
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError("schedule store is not a list")
        return [item for item in data if isinstance(item, dict)]
    except Exception:
        _quarantine(path)
        return []


def _save_unlocked(items: Iterable[Dict[str, Any]]) -> None:
    path = _path()
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory or ".", prefix=_TMP_PREFIX, suffix=_TMP_SUFFIX)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(list(items), f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _new_id() -> str:
    return "sch_" + os.urandom(4).hex()


def _now() -> float:
    return time.time()


# --- cron parsing ---

_FIELD_RANGES = [
    (0, 59),   # minute
    (0, 23),   # hour
    (1, 31),   # dom
    (1, 12),   # month
    (0, 6),    # dow (0=Sunday)
]
_FIELD_NAMES = ["minute", "hour", "day-of-month", "month", "day-of-week"]


def _parse_field(field: str, lo: int, hi: int, name: str):
    """Parse one cron field into a set of ints, or None for wildcard."""
    field = field.strip()
    if not field:
        raise ValueError("empty %s field" % name)
    if field == "*":
        return None
    values: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError("empty part in %s field" % name)
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) < 1:
                raise ValueError("bad step in %s: %r" % (name, part))
            step = int(step_s)
        else:
            base = part
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            if not a.lstrip("-").isdigit() or not b.lstrip("-").isdigit():
                raise ValueError("bad range in %s: %r" % (name, part))
            start, end = int(a), int(b)
        else:
            if not base.lstrip("-").isdigit():
                raise ValueError("bad value in %s: %r" % (name, part))
            start = end = int(base)
        if start < lo or end > hi or start > end:
            raise ValueError("%s out of range %d-%d: %r" % (name, lo, hi, part))
        for v in range(start, end + 1, step):
            values.add(v)
    return values


def parse_cron(expr: str):
    """Parse a 5-field cron expression.

    Returns ``(fields, tzinfo_or_None, dom_restricted, dow_restricted)``.
    ``fields`` is a list of 5 sets-or-None (None means wildcard).
    Supports optional ``CRON_TZ=Area/City`` prefix.
    """
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("cron expression is required")
    s = expr.strip()
    tz = None
    m = re.match(r"^CRON_TZ=(\S+)\s+(.*)$", s)
    if m:
        tz_name, s = m.group(1), m.group(2).strip()
        if ZoneInfo is None:
            tz = None
        else:
            try:
                tz = ZoneInfo(tz_name)
            except Exception as e:
                raise ValueError("unknown CRON_TZ %r: %s" % (tz_name, e))
    parts = s.split()
    if len(parts) != 5:
        raise ValueError("cron must have 5 fields (min hour dom month dow), got %d" % len(parts))
    fields = []
    for i, part in enumerate(parts):
        lo, hi = _FIELD_RANGES[i]
        fields.append(_parse_field(part, lo, hi, _FIELD_NAMES[i]))
    dom_restricted = parts[2].strip() != "*"
    dow_restricted = parts[4].strip() != "*"
    return fields, tz, dom_restricted, dow_restricted


def _dt_from_ts(ts: float, tz):
    if tz is not None:
        return datetime.fromtimestamp(ts, tz)
    return datetime.fromtimestamp(ts).astimezone()


def _ts_from_dt(dt: datetime) -> float:
    return dt.timestamp()


def _cron_matches(dt: datetime, fields, dom_restricted: bool, dow_restricted: bool) -> bool:
    minute, hour, dom, month, dow = fields
    if minute is not None and dt.minute not in minute:
        return False
    if hour is not None and dt.hour not in hour:
        return False
    if month is not None and dt.month not in month:
        return False
    dom_ok = dom is None or dt.day in dom
    # cron dow: 0=Sunday; Python weekday(): Mon=0..Sun=6
    cron_dow = (dt.weekday() + 1) % 7
    dow_ok = dow is None or cron_dow in dow
    if dom_restricted and dow_restricted:
        return dom_ok or dow_ok
    return dom_ok and dow_ok


def next_run(expr: str, after_ts: float) -> float:
    """Return the next matching minute strictly after ``after_ts``."""
    fields, tz, dom_restricted, dow_restricted = parse_cron(expr)
    dt = _dt_from_ts(float(after_ts), tz)
    # advance to next minute boundary strictly after after_ts
    dt = dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    end = dt + timedelta(days=366)
    while dt <= end:
        if _cron_matches(dt, fields, dom_restricted, dow_restricted):
            return _ts_from_dt(dt)
        dt += timedelta(minutes=1)
    raise ValueError("no next run found within 366 days for %r" % expr)


def _normalize_record(rec: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    now = _now() if now is None else float(now)
    cron = str(rec.get("cron", "")).strip()
    if not cron:
        raise ValueError("cron is required")
    parse_cron(cron)  # validate
    name = str(rec.get("name", "")).strip()
    if not name:
        raise ValueError("name is required")
    prompt = str(rec.get("prompt", "")).strip()
    tool = rec.get("tool") if isinstance(rec.get("tool"), dict) else None
    kind = "tool" if isinstance(rec.get("tool"), dict) and rec["tool"].get("tool") else ("note" if str(rec.get("to") or "").strip() else "spin")
    if kind != "tool" and not prompt:
        raise ValueError("prompt is required")
    goal = str(rec.get("goal") or "").strip()
    out = {
        "id": str(rec.get("id") or _new_id()),
        "name": name,
        "cron": cron,
        "prompt": prompt,
        "provider": str(rec.get("provider") or "auto"),
        "model": str(rec.get("model") or ""),
        "max_tokens": rec.get("max_tokens"),
        "max_seconds": rec.get("max_seconds"),
        "max_tool_calls": rec.get("max_tool_calls"),
        "goal": goal,
        "max_runs": rec.get("max_runs"),
        "runs": int(rec.get("runs") or 0),
        "goal_status": str(rec.get("goal_status") or ("open" if goal else "")),
        "goal_met_at": rec.get("goal_met_at"),
        "enabled": bool(rec.get("enabled", True)),
        "created": float(rec.get("created") or now),
        "last_run": rec.get("last_run"),
        "last_worker": rec.get("last_worker"),
        "next_run": rec.get("next_run"),
        # kind "note": no worker; the scheduler itself delivers `prompt` to chat `to` (fast mail),
        # so a chat can be woken (e.g. when a usage limit resets) without spending a model run.
        "kind": kind,
        "tool": tool,
        "last_result": rec.get("last_result"),
        "to": str(rec.get("to") or "").strip(),
        "once": bool(rec.get("once", False)),
        "key": str(rec.get("key") or ""),
        "track": str(rec.get("track") or ""),
        "thread": str(rec.get("thread") or ""),
    }
    for k in ("max_tokens", "max_seconds", "max_tool_calls", "max_runs"):
        v = out[k]
        if v is None or v == "":
            out[k] = None
        else:
            out[k] = int(v)
    if out["next_run"] is None:
        out["next_run"] = next_run(out["cron"], now)
    else:
        out["next_run"] = float(out["next_run"])
    return out


def _emit_schedule_manifest(rec: Dict[str, Any], action: str) -> None:
    try:
        import manifest.envelope
        import manifest.store
        thread_id = str(rec.get("thread") or rec.get("track") or "main")
        ev = manifest.envelope.make_envelope(
            thread=str(rec.get("thread") or rec.get("track") or "main"),
            provider="subway",
            origin="subway",
            role="subway",
            block={
                "type": "schedule",
                "entity_id": str(rec.get("id") or ""),
                "action": str(action),
                "cron": rec.get("cron") or None,
                "condition": rec.get("condition") or None,
                "next_run_ts": float(rec["next_run"]) if isinstance(rec.get("next_run"), (int, float)) else None,
                "enabled": bool(rec.get("enabled", True)),
                "name": str(rec.get("name") or "")[:120] or None,
                "prompt": str(rec.get("prompt") or "")[:200] or None,
            },
            actor={"kind": "station", "id": thread_id, "verified": True},
        )
        manifest.store.append_event(thread_id, ev)
    except Exception:
        pass


def add(name: str, cron: str, prompt: str, **opts) -> Dict[str, Any]:
    now = _now()
    rec = _normalize_record({
        "id": _new_id(), "name": name, "cron": cron, "prompt": prompt,
        "provider": opts.get("provider", "auto"),
        "model": opts.get("model", ""),
        "max_tokens": opts.get("max_tokens"),
        "max_seconds": opts.get("max_seconds"),
        "max_tool_calls": opts.get("max_tool_calls"),
        "goal": opts.get("goal", ""),
        "max_runs": opts.get("max_runs"),
        "to": opts.get("to", ""),
        "once": opts.get("once", False),
        "key": opts.get("key", ""),
        "tool": opts.get("tool"),
        "track": opts.get("track", ""),
        "thread": opts.get("thread", ""),
        "enabled": True, "created": now,
    }, now=now)
    with _LOCK:
        items = _load_unlocked()
        items.append(rec)
        _save_unlocked(items)
    _wake_instance()
    if rec.get("enabled") and rec.get("next_run") and _os_wake is not None:
        try:
            _os_wake.schedule_wake(str(rec.get("id")), float(rec["next_run"]))
        except Exception:
            pass
    _emit_schedule_manifest(rec, "add")
    return dict(rec)


def remove(id: str) -> bool:
    sid = str(id or "").strip()
    if not sid:
        return False
    removed = None
    with _LOCK:
        items = _load_unlocked()
        new_items = []
        for it in items:
            if str(it.get("id")) == sid:
                removed = it
            else:
                new_items.append(it)
        if removed is None:
            return False
        _save_unlocked(new_items)
    _wake_instance()
    if _os_wake is not None:
        try:
            _os_wake.cancel_wake(sid)
        except Exception:
            pass
    _emit_schedule_manifest(removed, "remove")
    return True


def set_enabled(id: str, on: bool) -> Optional[Dict[str, Any]]:
    sid = str(id or "").strip()
    if not sid:
        return None
    with _LOCK:
        items = _load_unlocked()
        found = None
        for it in items:
            if str(it.get("id")) == sid:
                it["enabled"] = bool(on)
                if it["enabled"] and not it.get("next_run"):
                    it["next_run"] = next_run(str(it.get("cron", "")), _now())
                found = dict(it)
                break
        if found is None:
            return None
        _save_unlocked(items)
    _wake_instance()
    if _os_wake is not None and found is not None:
        try:
            if found.get("enabled") and found.get("next_run"):
                _os_wake.schedule_wake(sid, float(found["next_run"]))
            else:
                _os_wake.cancel_wake(sid)
        except Exception:
            pass
    _emit_schedule_manifest(found, "toggle")
    return found


def list_() -> List[Dict[str, Any]]:
    with _LOCK:
        return [dict(it) for it in _load_unlocked()]


def due(now: Optional[float] = None) -> List[Dict[str, Any]]:
    now = _now() if now is None else float(now)
    with _LOCK:
        items = _load_unlocked()
        out = []
        for it in items:
            if not it.get("enabled"):
                continue
            nr = it.get("next_run")
            try:
                nr = float(nr)
            except Exception:
                continue
            if nr <= now:
                out.append(dict(it))
        return out


def _extract_worker_id(result: Any) -> Optional[str]:
    if isinstance(result, dict):
        for k in ("worker_id", "id", "worker"):
            v = result.get(k)
            if isinstance(v, str) and _WORKER_RE.search(v):
                return _WORKER_RE.search(v).group(0)
        result = json.dumps(result, sort_keys=True)
    if not isinstance(result, str):
        result = str(result)
    m = _WORKER_RE.search(result)
    return m.group(0) if m else None


def _call_tool(spec):
    """spec = {server, tool, arguments}. server "subway" (or empty) calls a Subway tool from server.TOOLS; anything else goes through hub_tools.t_hub_call."""
    server_name = str(spec.get("server") or "subway")
    name = str(spec.get("tool") or "")
    args = spec.get("arguments") if isinstance(spec.get("arguments"), dict) else {}
    if server_name == "subway":
        srv = _server()
        entry = srv.TOOLS.get(name)
        if not entry:
            raise ValueError("unknown Subway tool: %s" % name)
        return entry[0](**args)
    import hub_tools
    return hub_tools.t_hub_call(server=server_name, tool=name, arguments=args)


def run_due(now: Optional[float] = None, spin: Optional[Callable[..., Any]] = None) -> List[Dict[str, Any]]:
    now = _now() if now is None else float(now)
    if spin is None:
        spin = _server().t_spin_worker
    due_items = due(now)
    results: List[Dict[str, Any]] = []
    for item in due_items:
        sid = str(item.get("id"))
        # Re-check under lock to avoid double-run
        with _LOCK:
            items = _load_unlocked()
            live = None
            for it in items:
                if str(it.get("id")) == sid:
                    live = it
                    break
            if live is None or not live.get("enabled"):
                continue
            try:
                nr = float(live.get("next_run") or 0)
            except Exception:
                nr = 0
            if nr > now:
                continue
            # Mark as running by advancing next_run before spin to reduce double-fire
            try:
                live["next_run"] = next_run(str(live.get("cron", "")), now)
            except Exception:
                live["next_run"] = now + 3600
            live["last_run"] = now
            _save_unlocked(items)
            run_rec = dict(live)
        if run_rec.get("enabled") and run_rec.get("next_run") and _os_wake is not None:
            try:
                _os_wake.schedule_wake(sid, float(run_rec["next_run"]))
            except Exception:
                pass

        if run_rec.get("kind") == "tool" and run_rec.get("tool"):
            error, text = None, ""
            try:
                text = str(_call_tool(run_rec["tool"]))
            except Exception as e:
                error = str(e)
            short = (text or error or "")[:1500]
            if short and (short.startswith("Error:") or short.startswith("Refused:")) and not error:
                error = short
            with _LOCK:
                items = _load_unlocked()
                for it in items:
                    if it.get("id") == sid:
                        it["last_result"] = short
                        it["runs"] = int(it.get("runs") or 0) + 1
                        max_runs = it.get("max_runs")
                        if max_runs is not None and int(it.get("runs") or 0) >= int(max_runs):
                            it["enabled"] = False
                            it["next_run"] = None
                        break
                _save_unlocked(items)
            if run_rec.get("to"):
                try:
                    from cli_tools.notes import t_send_note
                    head = run_rec.get("prompt") or run_rec.get("name")
                    note_ret = t_send_note(to=str(run_rec["to"]), text="%s\n%s" % (head, short), from_chat="scheduler", mode="fast")
                    note_ret = str(note_ret or "")
                    if note_ret:
                        with _LOCK:
                            items = _load_unlocked()
                            for it in items:
                                if it.get("id") == sid:
                                    it["last_result"] = note_ret[:1500]
                                    break
                            _save_unlocked(items)
                    if note_ret.startswith("Error:") or note_ret.startswith("Refused:") or "fast mail refused" in note_ret:
                        error = error or note_ret
                except Exception as e:
                    error = error or str(e)
            if run_rec.get("max_runs") is not None:
                with _LOCK:
                    items = _load_unlocked()
                    for it in items:
                        if it.get("id") == sid:
                            if int(it.get("runs") or 0) >= int(run_rec["max_runs"]):
                                it["enabled"] = False
                                it["next_run"] = None
                            break
                    _save_unlocked(items)
                if _os_wake is not None:
                    try:
                        _os_wake.cancel_wake(sid)
                    except Exception:
                        pass
            results.append({"id": sid, "worker_id": None, "tool": run_rec["tool"].get("tool"), "error": error})
            if run_rec.get("once"):
                remove(sid)
            continue

        if run_rec.get("kind") == "note" and run_rec.get("to"):
            error = None
            ret = ""
            try:
                from cli_tools.notes import t_send_note
                ret = t_send_note(to=str(run_rec["to"]), text=str(run_rec.get("prompt", "")), from_chat="scheduler", mode="fast")
                ret = str(ret or "")
                if ret.startswith("Error:") or ret.startswith("Refused:") or "fast mail refused" in ret:
                    error = ret
            except Exception as e:
                error = str(e)
                ret = error
            short = (ret or error or "")[:1500]
            with _LOCK:
                items = _load_unlocked()
                for it in items:
                    if it.get("id") == sid:
                        it["last_result"] = short
                        it["runs"] = int(it.get("runs") or 0) + 1
                        mr = it.get("max_runs")
                        if mr is not None and int(it.get("runs") or 0) >= int(mr):
                            it["enabled"] = False
                            it["next_run"] = None
                        break
                _save_unlocked(items)
            if run_rec.get("max_runs") is not None:
                if int(run_rec.get("runs") or 0) + 1 >= int(run_rec["max_runs"]):
                    if _os_wake is not None:
                        try:
                            _os_wake.cancel_wake(sid)
                        except Exception:
                            pass
            results.append({"id": sid, "worker_id": None, "note_to": run_rec["to"], "error": error})
            if run_rec.get("once"):
                remove(sid)
            continue

        goal = str(run_rec.get("goal") or "").strip()
        runs = int(run_rec.get("runs") or 0)
        max_runs = run_rec.get("max_runs")
        prompt_to_send = run_rec.get("prompt", "")
        if goal:
            w = _server()._load_worker(run_rec.get("last_worker") or "") or {}
            prev = str(w.get("result") or w.get("report") or w.get("summary") or "")[:2000]
            if "GOAL MET" in prev.upper():
                with _LOCK:
                    items = _load_unlocked()
                    for it in items:
                        if str(it.get("id")) == sid:
                            it["enabled"] = False
                            it["goal_status"] = "met"
                            it["goal_met_at"] = now
                            break
                    _save_unlocked(items)
                if _os_wake is not None:
                    try:
                        _os_wake.cancel_wake(sid)
                    except Exception:
                        pass
                results.append({"id": sid, "goal": "met"})
                continue
            if max_runs and runs >= int(max_runs):
                with _LOCK:
                    items = _load_unlocked()
                    for it in items:
                        if str(it.get("id")) == sid:
                            it["enabled"] = False
                            it["goal_status"] = "gave_up"
                            break
                    _save_unlocked(items)
                if _os_wake is not None:
                    try:
                        _os_wake.cancel_wake(sid)
                    except Exception:
                        pass
                results.append({"id": sid, "goal": "gave_up"})
                continue
            prompt_to_send = (
                f"Durable goal: {goal}\nRun {runs + 1}"
                + (f" of {max_runs}" if max_runs else "")
                + f".\n\nThis run: {prompt_to_send}\n\n"
                + (f"Previous run reported:\n{prev}\n\n" if prev else "")
                + "Work toward the goal. If the goal is now fully met, end your report with the line GOAL MET."
            )

        caps_set = any(run_rec.get(k) is not None for k in ("max_tokens", "max_seconds", "max_tool_calls"))
        kwargs: Dict[str, Any] = {
            "role": run_rec.get("name", ""),
            "prompt": prompt_to_send,
            "provider": run_rec.get("provider") or "auto",
            "model": run_rec.get("model") or "",
        }
        if caps_set:
            for k in ("max_tokens", "max_seconds", "max_tool_calls"):
                if run_rec.get(k) is not None:
                    kwargs[k] = run_rec[k]
        else:
            kwargs["max_tokens"] = 200000
            kwargs["max_seconds"] = 1200

        worker_id = None
        error = None
        try:
            res = spin(**kwargs)
            worker_id = _extract_worker_id(res)
        except Exception as e:
            error = str(e)

        with _LOCK:
            items = _load_unlocked()
            for it in items:
                if str(it.get("id")) == sid:
                    if worker_id:
                        it["last_worker"] = worker_id
                    it["runs"] = int(it.get("runs") or 0) + 1
                    mr = it.get("max_runs")
                    if mr is not None and int(it.get("runs") or 0) >= int(mr):
                        it["enabled"] = False
                        it["next_run"] = None
                    # next_run already advanced; keep it
                    break
            _save_unlocked(items)

        if run_rec.get("max_runs") is not None and int(run_rec.get("runs") or 0) + 1 >= int(run_rec["max_runs"]):
            if _os_wake is not None:
                try:
                    _os_wake.cancel_wake(sid)
                except Exception:
                    pass

        results.append({"id": sid, "worker_id": worker_id, "error": error})
    return results


def _wake_instance() -> None:
    inst = _INSTANCE
    if inst is not None:
        try:
            inst.wake()
        except Exception:
            pass


class Scheduler:
    def __init__(self, spin: Optional[Callable[..., Any]] = None):
        self._spin = spin
        self._event = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._event.clear()
            self._thread = threading.Thread(target=self._loop, name="subway-scheduler", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            self._event.set()
            t = self._thread
        if t:
            t.join(timeout=2)

    def wake(self) -> None:
        self._event.set()

    def _next_timeout(self) -> float:
        now = _now()
        with _LOCK:
            items = _load_unlocked()
        soonest = None
        for it in items:
            if not it.get("enabled"):
                continue
            try:
                nr = float(it.get("next_run"))
            except Exception:
                continue
            if soonest is None or nr < soonest:
                soonest = nr
        # Event.wait runs on a monotonic clock that stops while the machine sleeps, so a long wait
        # overshoots wall time after a laptop sleep; re-check the wall clock every 5 minutes at most.
        if soonest is None:
            return 300.0
        return max(0.0, min(300.0, soonest - now))

    def _loop(self) -> None:
        while not self._stop.is_set():
            timeout = self._next_timeout()
            self._event.wait(timeout=timeout)
            self._event.clear()
            if self._stop.is_set():
                break
            try:
                run_due(spin=self._spin)
            except Exception:
                pass


def get_scheduler(spin: Optional[Callable[..., Any]] = None) -> Scheduler:
    global _INSTANCE
    if _INSTANCE is None:
        _INSTANCE = Scheduler(spin=spin)
    return _INSTANCE


# --- tool functions ---

def t_schedule_add(name: str = "", cron: str = "", prompt: str = "", provider: str = "auto",
                   model: str = "", max_tokens: Any = None, max_seconds: Any = None,
                   max_tool_calls: Any = None, to: str = "", tool: Any = None,
                   goal: str = "", max_runs: Any = None) -> str:
    if not str(name or "").strip():
        return "Error: name is required."
    if not str(cron or "").strip():
        return "Error: cron is required."
    if not isinstance(tool, dict) and not str(prompt or "").strip():
        return "Error: prompt is required."
    try:
        opts: Dict[str, Any] = {
            "provider": provider or "auto",
            "model": model or "",
            "to": to or "",
            "tool": tool if isinstance(tool, dict) else None,
            "goal": str(goal or "").strip(),
        }
        for k, v in (("max_tokens", max_tokens), ("max_seconds", max_seconds), ("max_tool_calls", max_tool_calls), ("max_runs", max_runs)):
            if v is None or v == "":
                opts[k] = None
            else:
                opts[k] = int(v)
        rec = add(name=name, cron=cron, prompt=prompt, **opts)
        _wake_instance()
        return "Added %s: %s (%s), next run %s" % (
            rec.get("id"), rec.get("name"), rec.get("cron"),
            time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(float(rec.get("next_run", 0)))),
        )
    except Exception as e:
        return "Error: %s" % e


def t_schedule_list() -> str:
    items = list_()
    if not items:
        return "No schedules."
    lines = ["id | enabled | kind | cron | name | next_run | last_worker | tool | last_result"]
    for it in items:
        nr = it.get("next_run")
        try:
            nr_s = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(nr))) if nr else ""
        except Exception:
            nr_s = str(nr)
        kind = it.get("kind", "")
        tool_spec = it.get("tool") if isinstance(it.get("tool"), dict) else None
        tool_s = ""
        last_result = ""
        if kind == "tool" and tool_spec:
            server_name = str(tool_spec.get("server") or "subway")
            tool_s = "%s.%s" % (server_name, tool_spec.get("tool") or "")
            last_result = str(it.get("last_result") or "")[:120]
        lines.append("%s | %s | %s | %s | %s | %s | %s | %s | %s" % (
            it.get("id", ""), "on" if it.get("enabled") else "off", kind,
            it.get("cron", ""), it.get("name", ""), nr_s, it.get("last_worker") or "",
            tool_s, last_result,
        ))
    return "\n".join(lines)


def t_schedule_remove(id: str = "") -> str:
    sid = str(id or "").strip()
    if not sid:
        return "Error: id is required."
    if remove(sid):
        return "Removed %s" % sid
    return "Error: schedule %s not found." % sid


def t_schedule_toggle(id: str = "", enabled: Any = None) -> str:
    sid = str(id or "").strip()
    if not sid:
        return "Error: id is required."
    if enabled is None:
        return "Error: enabled is required."
    if isinstance(enabled, str):
        on = enabled.strip().lower() in ("1", "true", "yes", "on")
    else:
        on = bool(enabled)
    rec = set_enabled(sid, on)
    if rec is None:
        return "Error: schedule %s not found." % sid
    return "%s %s" % ("Enabled" if on else "Disabled", sid)


def _resume_enabled() -> bool:
    try:
        from hud_server import settings_api
        return bool(settings_api.value("auto_resume_after_limit"))
    except Exception:
        return False


def _resume_group(rec: Dict[str, Any]) -> tuple:
    m = re.match(r"^Your (.*?)\s?usage limit", str(rec.get("prompt") or ""))
    prov = (m.group(1).strip().lower() if m else "") or "default"
    return (prov, str(rec.get("cron") or ""))


def _pid_dead(target: str) -> bool:
    m = re.match(r"^agy-(\d+)$", str(target or ""))
    if not m:
        return False
    try:
        os.kill(int(m.group(1)), 0)
        return False
    except ProcessLookupError:
        return True
    except Exception:
        return False


def _is_resume(r: Dict[str, Any]) -> bool:
    return str(r.get("key") or "").startswith("resume|")


def prune_stale_resume_schedules(keep_group: Optional[tuple] = None) -> int:
    """Remove dead-PID and duplicate `Resume after limit reset` schedules; returns how many."""
    removed = 0
    try:
        seen = set()
        if keep_group is not None:
            seen.add(keep_group)
        for r in list(list_()):
            if not _is_resume(r):
                continue
            grp = _resume_group(r)
            if _pid_dead(r.get("to")) or grp in seen:
                if remove(str(r.get("id"))):
                    removed += 1
            else:
                seen.add(grp)
    except Exception:
        pass
    return removed


def arm_resume(chat_id: str, resets_at: float, provider_name: str = "") -> Optional[Dict[str, Any]]:
    """One-shot note into `chat_id` a minute after its usage limit resets. Opt-in
    (auto_resume_after_limit); deduped per (provider, reset minute). Never raises."""
    try:
        if not _resume_enabled():
            return None
        chat_id = str(chat_id or "").strip()
        if not chat_id or not resets_at:
            return None
        at = datetime.fromtimestamp(float(resets_at) + 60)
        cron = "%d %d %d %d *" % (at.minute, at.hour, at.day, at.month)
        prov = (provider_name or "").strip().lower() or "default"
        key = "resume|%s|%s" % (prov, at.strftime("%Y-%m-%d %H:%M"))
        if any(r.get("key") == key for r in list_()):
            return None
        prune_stale_resume_schedules(keep_group=None)
        if any(_is_resume(r) and _resume_group(r) == (prov, cron) for r in list_()):
            return None
        text = ("Your %susage limit has reset. Continue the work you were doing when the limit hit: "
                "check the task board (task_list) and your last turn, then carry on." % (provider_name + " " if provider_name else ""))
        return add("Resume after limit reset", cron, text, to=chat_id, once=True, key=key)
    except Exception:
        return None
