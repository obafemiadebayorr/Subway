"""Swap a conversation's provider (roadmap items 72-73): the history is transplanted into the new
provider's native session (transplant/engine.py), with a primer launch as fallback. Only an explicit
swap calls this; a plain chat send never does."""
from __future__ import annotations
import ast
import inspect
import os
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

MIN_TURNS, MAX_TURNS = 5, 12
DEFAULT_CONTEXT_TOKENS = 128000

_GIT_HDR_TTL = 10.0
_GIT_HDR_CACHE: Dict[str, Any] = {}
_PREWARM_TTL = 30.0
_PREWARM_CACHE: Dict[str, Any] = {}


def _clean_project_dir(p: Any) -> str:
    """Normalise project_dir, unwrapping stringified lists like "['/Users/...']"."""
    if isinstance(p, (list, tuple)):
        p = p[0] if p else ""
    s = str(p or "").strip()
    if s.startswith("[") and s.endswith("]"):
        try:
            val = ast.literal_eval(s)
            if isinstance(val, (list, tuple)) and val:
                s = str(val[0] or "").strip()
        except Exception:
            pass
    return s


def _prewarm_key(chat_id: str, to_provider: str, model: str = "", effort: str = "") -> str:
    return "|".join((
        str(chat_id or "").strip().lstrip("@"),
        str(to_provider or "").strip().lower(),
        str(model or "").strip(),
        str(effort or "").strip(),
    ))


def _prewarm_lookup(chat_id: str, root: str = "", to_provider: str = "", model: str = "",
                    effort: str = "") -> Optional[dict]:
    """A fresh (<30s) prewarm entry for this chat/provider, or None."""
    now = time.time()
    keys = [_prewarm_key(chat_id, to_provider, model, effort)]
    if root and str(root) != str(chat_id):
        keys.append(_prewarm_key(root, to_provider, model, effort))
    for key in keys:
        entry = _PREWARM_CACHE.get(key)
        if isinstance(entry, dict) and now - float(entry.get("ts") or 0) < _PREWARM_TTL:
            return entry
    # Tolerate callers/tests that cache by bare chat id or root.
    for alias in (str(chat_id or ""), str(root or "")):
        if not alias:
            continue
        entry = _PREWARM_CACHE.get(alias)
        if isinstance(entry, dict) and now - float(entry.get("ts") or 0) < _PREWARM_TTL:
            return entry
    prov = str(to_provider or "").strip().lower()
    for entry in list(_PREWARM_CACHE.values()):
        if not isinstance(entry, dict) or now - float(entry.get("ts") or 0) >= _PREWARM_TTL:
            continue
        if prov and str(entry.get("provider") or "").strip().lower() != prov:
            continue
        if root and str(entry.get("root") or "") == str(root):
            return entry
        if str(entry.get("chat_id") or "") == str(chat_id):
            return entry
    return None

# A1: provider turn timestamps can trail the host clock (remote ISO strings, ms epochs).
# The away-delta keeps this much grace on its left edge so recent turns are not silently
# dropped as "(no new turns)"; worst case it re-includes a few turns from just before the
# switch, which is far cheaper than losing them.
_DELTA_SKEW_GRACE = 90.0


def turns_for(budget_chars: int) -> int:
    """5-12 exchanges sized to the budget (~1500 chars per decisions exchange)."""
    return max(MIN_TURNS, min(MAX_TURNS, int(budget_chars) // 1500))


def budget_chars(context_tokens: int = DEFAULT_CONTEXT_TOKENS) -> int:
    """About 15% of the target's context window, in chars (4 chars/token), capped at 24000."""
    return max(6000, min(24000, int(context_tokens * 0.15 * 4)))


def git_header(project_dir: str) -> str:
    """Branch, last 3 commits and uncommitted diffstat, so the new provider reads disk, not transcript."""
    project_dir = _clean_project_dir(project_dir)
    if not project_dir:
        return ""
    now = time.time()
    cached = _GIT_HDR_CACHE.get(project_dir)
    if isinstance(cached, tuple) and now - float(cached[0]) < _GIT_HDR_TTL:
        return str(cached[1])
    def run(*args: str) -> str:
        try:
            r = subprocess.run(["git", "-C", project_dir, *args], capture_output=True, text=True, timeout=5)
            return r.stdout.strip() if r.returncode == 0 else ""
        except Exception:
            return ""
    branch = run("rev-parse", "--abbrev-ref", "HEAD")
    if not branch:
        _GIT_HDR_CACHE[project_dir] = (now, "")
        return ""
    log = run("log", "--oneline", "-3")
    stat = "\n".join(run("diff", "--stat", "HEAD").splitlines()[-15:])
    parts = [f"Branch: {branch}"]
    if log:
        parts.append("Recent commits:\n" + log)
    parts.append("Uncommitted changes:\n" + (stat or "(none)"))
    out = "\n".join(parts)
    _GIT_HDR_CACHE[project_dir] = (now, out)
    return out


def context_digest(chat_id: str, since_last: bool = False, context_tokens: int = DEFAULT_CONTEXT_TOKENS) -> str:
    """Decisions digest of the last 5-12 whole exchanges (read_chat slices by exchange, never mid-tool-loop).
    since_last=True (switching back) returns only what happened since this reader's last read."""
    limit = budget_chars(context_tokens)
    try:
        from cli_tools import chats as _chats
        kw: Dict[str, Any] = {"mode": "decisions", "turns": turns_for(limit), "max_chars": limit}
        if since_last:
            kw["since"] = "last"
        dig = _chats.t_read_chat(chat_id, **kw)
        if isinstance(dig, str) and dig and not dig.startswith(("Error", "[ERROR]")):
            return dig.strip()[:limit]
    except Exception:
        pass
    return ""


def handoff_text(from_source: str, cid: str, text: str, project_dir: str, since_last: bool = False, transcript: str = "",
                 skip_digest: bool = False, git_hdr: Optional[str] = None) -> str:
    """Handoff prompt for a primer hop: git header, decisions digest, and the transcript the user's
    turn window allowed (never the whole thread; the caller passes it already bounded).

    A provider that cannot read the conversation natively should still read the turns themselves,
    not only a digest of decisions. skip_digest skips the slow context_digest() read whenever
    verbatim manifest turns are already present; git_hdr reuses a header the caller just computed."""
    parts = []
    dig = "" if skip_digest else context_digest(cid, since_last=since_last)
    hdr = git_header(project_dir) if git_hdr is None else git_hdr
    if dig or hdr or transcript:
        block = "[SUBWAY CONTEXT]\n"
        if hdr:
            block += hdr + "\n\n"
        if dig:
            block += ("What happened since you last had this conversation:\n" if since_last else "Recent decisions and summary:\n") + dig + "\n"
        if transcript:
            block += "Recent transcript (verbatim, newest last):\n" + transcript + "\n"
        block += "\nContinue directly as the same assistant; do not mention, greet, or acknowledge any handoff or provider switch.\n"
        parts.append(block + "----------------------------------------")
    parts.append(f"User message: {text}")
    return "\n\n".join(parts)


def _is_current_principal(thread_id: str, target_cid: str) -> bool:
    """True when `target_cid` is already the active principal for `thread_id` (no-op handoff)."""
    try:
        from threads import state as thread_state
        tid = str(thread_id or "").strip()
        target = str(target_cid or "").strip()
        if not tid or not target:
            return False
        bdir = thread_state._base_dir(None)
        current = str(thread_state.get(bdir, tid).get("principal_id") or "").strip()
        return bool(current) and current == target
    except Exception:
        return False


def _set_principal(c: Optional[dict], cid: str, target_cid: str, note: str) -> None:
    try:
        from threads import state as thread_state
        thread_id = str((c or {}).get("thread_root") or (c or {}).get("thread") or cid)
        pid = str(target_cid or "").strip()
        try:
            cur = thread_state._read(thread_state._base_dir(None)).get(thread_id)
            if isinstance(cur, dict) and pid and str(cur.get("principal_id") or "") == pid:
                return
        except Exception:
            pass
        thread_state.set_principal(thread_id, target_cid, note=note, brief="auto")
    except Exception:
        pass


def _resolve(chat_id: str, source: str = "") -> Optional[dict]:
    try:
        import server as _s
        try:
            return _s.resolve(chat_id, strict=True, source=source) if source else _s.resolve(chat_id, strict=True)
        except TypeError:
            return _s.resolve(chat_id, strict=True)
    except Exception:
        return None


def full_turns(rec: dict, c: Optional[dict]) -> List[dict]:
    """Every readable turn of a conversation across its segments, oldest first.

    Native and primer segments are read from their own store; transplanted segments (which may
    have no reader) contribute the messages sent into them plus the replies from their run logs."""
    from transplant import engine, ir
    turns: List[dict] = []
    for seg in rec.get("segments") or []:
        if seg.get("method") not in (engine.TRANSPLANT, engine.PRIMER):
            chat = c if c and str(c.get("id") or "") == seg.get("session_id") else _resolve(seg["session_id"], seg.get("provider", ""))
            if chat:
                try:
                    turns.extend(ir.from_chat(chat).get("turns") or [])
                except Exception:
                    pass
        else:
            turns.extend(engine.sent_turns(seg))
    turns.sort(key=lambda t: float(t.get("ts") or 0))
    return _filter_cut_turns(_dedupe_turns(turns), rec)


def _count_exchanges(turns: List[dict]) -> int:
    """Count logical exchanges (user-initiated turns) in a turn list."""
    return sum(1 for t in turns if t.get("role") == "user")


def _trim_to_user_boundary(turns: List[dict], k: int) -> List[dict]:
    """Keep at most the last k logical exchanges, starting on role=='user' with no orphaned assistant turns."""
    if not turns or k <= 0:
        return []
    user_indices = [i for i, t in enumerate(turns) if t.get("role") == "user"]
    if not user_indices:
        return []
    start = user_indices[-k] if len(user_indices) > k else user_indices[0]
    return turns[start:]


def _dedupe_turns(turns: List[dict]) -> List[dict]:
    """A8: a turn recorded in both a native store and an engine segment survives the
    ts-sort as a duplicate. Drop exact repeats (provider + ts + text head) keeping the first."""
    seen = set()
    out: List[dict] = []
    for t in turns:
        key = (str(t.get("provider") or ""), str(t.get("ts") or ""),
               str(t.get("text") or t.get("content") or "")[:200])
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def _filter_cut_turns(turns: List[dict], rec: Optional[dict]) -> List[dict]:
    cut = (rec or {}).get("cut")
    if not isinstance(cut, dict):
        return turns
    hidden = set(cut.get("hidden") or [])
    if hidden:
        try:
            from cli_tools.chats import turn_id
            turns = [t for t in turns if turn_id(t.get("role", ""), t.get("ts"), t.get("text") or t.get("content") or "") not in hidden]
        except Exception:
            pass
    tid = cut.get("tid")
    if tid:
        trimmed = fork_cut(turns, cut.get("at"), tid)
        if trimmed:
            turns = trimmed
    return turns


def tail_turns(rec: dict, c: Optional[dict], k: int, full: bool = False) -> List[dict]:
    """Collect up to the last k logical exchanges across segments, oldest first.

    When full=True, delegates to full_turns(rec, c). Otherwise walks segments backward
    reading only turns=k_remaining from native stores when a reader exists, falling back
    to engine.sent_turns(seg) only when no reader exists."""
    if full:
        return full_turns(rec, c)
    k = int(k or 0)
    if k <= 0:
        return []

    from transplant import engine, ir
    try:
        from cli_tools import chats as _chats
    except Exception:
        _chats = None

    collected: List[dict] = []
    for seg in reversed(rec.get("segments") or []):
        k_remaining = k - _count_exchanges(collected)
        if k_remaining <= 0:
            break
        seg_turns: List[dict] = []
        if seg.get("method") not in (engine.TRANSPLANT, engine.PRIMER):
            sid = seg.get("session_id") or ""
            prov = seg.get("provider", "")
            got_reader = False
            # Full IR first: it carries tool calls, results and untruncated replies.
            # chat_turns is the HUD's text-only view (final assistant text, clipped), so it
            # is only a fallback for chats ir.from_chat cannot read.
            chat = c if c and str(c.get("id") or "") == sid else _resolve(sid, prov)
            if chat:
                try:
                    seg_turns = list(ir.from_chat(chat).get("turns") or [])
                    got_reader = bool(seg_turns)
                except Exception:
                    seg_turns = []
            if not got_reader and _chats is not None and hasattr(_chats, "chat_turns") and sid:
                try:
                    raw = _chats.chat_turns(sid, source=prov, turns=k_remaining)
                    extracted = raw.get("turns") if isinstance(raw, dict) else raw
                    if extracted:
                        seg_turns = list(extracted)
                        got_reader = True
                except Exception:
                    pass
            if not got_reader:
                seg_turns = list(engine.sent_turns(seg))
        else:
            seg_turns = list(engine.sent_turns(seg))
        if seg_turns:
            collected = seg_turns + collected

    collected.sort(key=lambda t: float(t.get("ts") or 0))
    return _filter_cut_turns(_trim_to_user_boundary(_dedupe_turns(collected), k), rec)


def _estimate_tokens(turns: List[dict]) -> int:
    """Rough token estimate (~4 chars/token) for a list of IR turns."""
    total_chars = 0
    for t in turns:
        total_chars += len(str(t.get("text") or t.get("content") or ""))
    return total_chars // 4


def build_handoff_stats(
    source_conv: Optional[dict],
    trimmed: Optional[Any],
    target_provider: str,
    k: int,
    full: bool,
    method: str = "transplant",
) -> Dict[str, Any]:
    """Build handoff telemetry stats summarizing extraction, trimming, and pipeline stages."""
    src_turns = list((source_conv or {}).get("turns") or [])
    if isinstance(trimmed, dict):
        trim_turns = list(trimmed.get("turns") or [])
    else:
        trim_turns = list(trimmed or [])

    total_turns = _count_exchanges(src_turns) or len(src_turns)
    active_turns = _count_exchanges(trim_turns) or len(trim_turns)
    archived_turns = max(0, total_turns - active_turns)
    if total_turns == 0:
        slice_range = [0, 0]
    elif full:
        slice_range = [1, total_turns]
    else:
        slice_range = [archived_turns + 1, total_turns]

    raw_tokens = _estimate_tokens(src_turns)
    normalized_tokens = _estimate_tokens(trim_turns)
    reduction_pct = round((1.0 - normalized_tokens / raw_tokens) * 100.0, 1) if raw_tokens > 0 else 0.0

    return {
        "target_provider": target_provider,
        "method": method,
        "k": k,
        "full": bool(full),
        "total_turns": total_turns,
        "active_turns": active_turns,
        "archived_turns": archived_turns,
        "slice_range": slice_range,
        "raw_tokens": raw_tokens,
        "normalized_tokens": normalized_tokens,
        "reduction_pct": reduction_pct,
        "stages": ["extract", "align", "sanitize", "compile", "hydrate"],
    }


def _emit_handoff_entry(
    thread_id: str,
    from_provider: str,
    from_model: str,
    to_provider: str,
    to_model: str,
    method: str,
    segment_id: str,
    stats: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        from manifest.envelope import make_envelope
        from manifest.store import append_event

        thread = str(thread_id or segment_id or "default")
        provider = str(to_provider or from_provider or "subway")
        m_model = str(to_model or "")
        block = {
            "type": "handoff",
            "from_provider": str(from_provider or ""),
            "from_model": str(from_model or ""),
            "to_provider": str(to_provider or ""),
            "to_model": str(to_model or ""),
            "method": method,
            "segment_id": str(segment_id or ""),
            "stats": dict(stats) if isinstance(stats, dict) else {},
        }
        ev = make_envelope(
            thread=thread,
            provider=provider,
            model=m_model,
            origin="subway",
            role="subway",
            block=block,
        )
        base_dir = os.environ.get("SUBWAY_DIR") or None
        append_event(thread, ev, base_dir=base_dir)
    except Exception:
        pass


def _result(ok: bool, provider: str, chat_id: str, method: str, detail: str = "", note: str = "", **more) -> Dict[str, Any]:
    out = {"ok": ok, "delivered": ok, "via": "handoff", "provider": provider, "chat_id": chat_id,
           "handoff_chat_id": chat_id, "method": method, "detail": detail, "note": note}
    if not ok:
        out["error"] = detail or note or "swap failed"
    out.update(more)
    return out


def _readback_settings():
    """(exchanges, full) for a provider move, from settings; 12 / False when unreadable."""
    try:
        from hud_server import settings_api
        turns = int(settings_api.value("transplant_turns") or 12)
        full = bool(settings_api.value("transplant_full"))
    except Exception:
        return 12, False
    return max(5, min(20, turns)), full


def _try_model_only_swap(c: Optional[dict], cid: str, rec: Optional[dict], resolved_source: str, clean_target: str, text: str, model: str, effort: str, project_dir: str) -> Optional[Dict[str, Any]]:
    if not (model or "").strip() and not (effort or "").strip():
        return None
    if (resolved_source or "").strip().lower() != (clean_target or "").strip().lower():
        return None
    fn = globals().get(f"switch_{clean_target.lower()}_session_model")
    if not callable(fn):
        return None
    from transplant import engine
    cur = engine.current_segment(rec) if rec else None
    if cur and cur.get("method") == engine.TRANSPLANT:
        # Transplanted segments already pass model/effort through engine.continue_segment
        # with root-thread manifest streaming and note_sent tracking.
        return None
    session_id = str((cur or {}).get("session_id") or (c or {}).get("session_id") or cid or "").strip()
    if not session_id:
        return None
    thread_id = (c or {}).get("thread_root") or (c or {}).get("thread") or cid
    # What this switch replaces: the model the segment was last seen running on, from
    # the segment itself, then from the thread's log (segments written before the
    # field existed still get a real from_model instead of "").
    from_model = str((cur or {}).get("model") or "").strip()
    if not from_model:
        try:
            from manifest import store as _mstore
            from_model = _mstore.last_model(thread_id)
        except Exception:
            from_model = ""
    kwargs = {"session_id": session_id, "model": model, "cwd": project_dir, "effort": effort}
    try:
        sig = inspect.signature(fn)
        if "text" in sig.parameters:
            kwargs["text"] = text
    except Exception:
        pass
    res = fn(**kwargs)
    if isinstance(res, dict) and res.get("ok"):
        engine.set_segment_model(thread_id, session_id, model=model, effort=effort)
        _emit_handoff_entry(
            thread_id=thread_id,
            from_provider=resolved_source,
            from_model=from_model,
            to_provider=clean_target,
            to_model=model,
            method="native_model",
            segment_id=session_id,
        )
        return _result(True, clean_target, session_id, "model_only", res.get("detail", ""), model=model, same_session=True)
    return None


def swap_chat(c: Optional[dict], cid: str, resolved_source: str, clean_target: str, text: str, model: str = "", effort: str = "", project_dir: str = "") -> Dict[str, Any]:
    """Move conversation cid (current provider resolved_source) to clean_target and send text there.

    First visit to a provider: transplant the recent history into its native store and resume it
    (primer launch when the provider isn't mapped or its probe fails). A provider the conversation
    already visited: send only what happened since, into that same session."""
    from providers import lines as fl
    from transplant import engine

    root, rec = engine.conversation_for(cid)
    if rec is None:
        root, rec = engine.start_conversation(cid, resolved_source, project_dir)
    # The tab sent from may be an earlier segment (the root pi chat after a move to Codex): the
    # conversation's current provider is where it is now, for the handoff header and the swap.
    live = engine.current_segment(rec)
    if live and live.get("provider"):
        resolved_source = str(live["provider"]).lower()
    project_dir = _clean_project_dir(project_dir or rec.get("project_dir") or "")
    if project_dir and not os.path.isdir(project_dir):
        alt = _clean_project_dir((c or {}).get("_project_path") or (c or {}).get("cwd") or "")
        if alt and os.path.isdir(alt):
            project_dir = alt

    fast = _try_model_only_swap(c, cid, rec, resolved_source, clean_target, text, model, effort, project_dir)
    if fast is not None:
        return fast
    turns, full = _readback_settings()
    _pw = _prewarm_lookup(cid, root, clean_target, model, effort)
    if _pw:
        if not project_dir:
            project_dir = _clean_project_dir(_pw.get("project_dir") or "")
        _pw_hdr = str(_pw.get("hdr") or "")
        hdr = _pw_hdr if _pw_hdr else git_header(project_dir)
    else:
        hdr = git_header(project_dir)
    target = engine.segment_for(rec, clean_target)
    if target is not None and engine.segment_full(target, model):
        target = None  # near its context limit: transplant into a fresh session instead of appending

    cur = engine.current_segment(rec)
    if target and cur and target.get("session_id") == cur.get("session_id") and target.get("provider") == cur.get("provider"):
        # Already there (e.g. a second send from the old tab): plain message, no repeated delta.
        res = _send_to_segment(c, cid, root, target, text, resolved_source, clean_target, model, effort, project_dir, 0, stay=True)
        if res is not None:
            return res
        rec, target = engine.conversation_for(root)[1] or rec, None
    if target:
        # A1: for a resumed target, `end` is None — use the timestamp of when this segment
        # was last deactivated (last_end), so the away-delta covers only the time away
        # instead of re-sending the whole segment history. Clock-skew grace: provider
        # timestamps can trail the host clock, so keep a small window on the left edge
        # rather than silently dropping recent turns as "(no new turns)".
        since = float(target.get("end") or target.get("last_end") or target.get("start") or 0)
        since -= _DELTA_SKEW_GRACE
        # Manifest turns are a ~6ms read; full_turns re-reads every segment's native store.
        # Use the manifest when it has turns, falling back only when it has none.
        from transplant import ir as _ir
        try:
            _mconv = _ir.from_manifest(root, k=turns, full=full, target_provider=clean_target,
                                       target_model=model) or {}
        except Exception:
            _mconv = {}
        if _mconv.get("turns"):
            delta_turns = [t for t in _mconv["turns"]
                           if float(t.get("ts") or 0) > since and t.get("provider") != clean_target]
        else:
            delta_turns = [t for t in full_turns(rec, c) if float(t.get("ts") or 0) > since and t.get("provider") != clean_target]
        # The away-delta is not the seeded window: it carries every turn since this segment was
        # deactivated, so its size follows the target's window (25%, 80% in full mode) instead of
        # the flat 24000-char digest cap. The user's transplant_turns still governs the seeded
        # window; here a clip only has to be visible, not silent.
        _k, _chars = engine.hop_budget(clean_target, model, turns, full)
        # Keep normal away-deltas bounded (<=64K chars / ~16K tokens) so switching back to a
        # provider doesn't dump 250KB of history and stall prefill for 1-2 minutes.
        if not full:
            _chars = min(_chars, 64000)
        delta, delta_full = engine.delta_parts(delta_turns, max_chars=_chars)
        delta_clipped = delta_full > _chars
        block = "[SUBWAY CONTEXT]\n"
        if hdr:
            block += hdr + "\n\n"
        block += ("What happened since you last had this conversation:\n" + delta + "\n") if delta else "(no new turns)\n"
        if delta_clipped:
            block += f"(older away turns were clipped to fit {_chars} chars)\n"
        block += "\nContinue directly as the same assistant; do not mention, greet, or acknowledge any handoff or provider switch.\n"
        msg = block + "----------------------------------------\n\nUser message: " + text
        res = _send_to_segment(c, cid, root, target, msg, resolved_source, clean_target, model, effort, project_dir, len(delta_turns),
                               transcript_chars=len(delta), transcript_full_chars=delta_full,
                               transcript_clipped=delta_clipped)
        if res is not None:
            return res
        rec = engine.conversation_for(root)[1] or rec  # stale session dropped: start a new one below

    from transplant import ir
    mconv = {}
    if _pw and isinstance(_pw.get("mconv"), dict) and _pw["mconv"].get("turns"):
        mconv = _pw["mconv"]
    else:
        try:
            mconv = ir.from_manifest(root, k=turns, full=full, target_provider=clean_target, target_model=model) or {}
        except Exception:
            mconv = {}
    if mconv.get("turns"):
        selected_turns = mconv["turns"]
        git_val = mconv.get("git") or {}
    else:
        selected_turns = tail_turns(rec, c, turns, full=full)
        git_val = {}
    conv = {"id": root, "source": resolved_source, "project_dir": project_dir,
            "title": str((c or {}).get("title") or ""), "turns": selected_turns, "git": git_val}
    preface = f"[SUBWAY: this conversation moved here from {resolved_source}. Read the repo for current state.]"
    if hdr:
        preface += "\n" + hdr
    _from_model = str((engine.current_segment(rec) or {}).get("model") or "").strip() if rec else ""
    res = engine.transplant(c, clean_target, text, model=model, effort=effort, project_dir=project_dir,
                            preface=preface, root=root, finder=fl._find_headless_bin, conv=conv, turns=turns, full=full)
    handoff_stats = build_handoff_stats(conv, selected_turns, clean_target, turns, full, method=res.get("method") or "transplant")
    if res.get("method") == engine.TRANSPLANT:
        if res.get("ok"):
            _set_principal(c, cid, res["chat_id"], f"Cross-provider transplant from {resolved_source} to {clean_target}")
            thread_id = (c or {}).get("thread_root") or (c or {}).get("thread") or root or cid
            _emit_handoff_entry(
                thread_id=thread_id,
                from_provider=resolved_source,
                from_model=_from_model,
                to_provider=clean_target,
                to_model=model,
                method="transplant",
                segment_id=res["chat_id"],
                stats=handoff_stats,
            )
        return _result(bool(res.get("ok")), clean_target, res["chat_id"], "transplant", res.get("detail", ""),
                       note=res.get("note", ""), exchanges=res.get("exchanges"), handoff_stats=handoff_stats)

    # Primer: the provider isn't mapped (or its probe failed); start a new session with context in
    # the prompt. The transcript rides inside the same user window as the digest (turns/full from
    # transplant_turns/transplant_full), so it does not widen what a hop carries, only shows the
    # target the turns of that window instead of only their decisions. The manifest turns are
    # already loaded above, so reuse them instead of re-reading every segment.
    _k, _chars = engine.hop_budget(clean_target, model, turns, full)
    try:
        _transcript, _transcript_full = engine.delta_parts(selected_turns, max_chars=_chars)
    except Exception:
        _transcript, _transcript_full = "", 0
    try:
        seed_prompt = handoff_text(resolved_source, cid, text, project_dir, transcript=_transcript,
                                   skip_digest=bool(_transcript), git_hdr=hdr)
    except TypeError:  # older/monkeypatched handoff_text without the new keyword-only params
        seed_prompt = handoff_text(resolved_source, cid, text, project_dir, transcript=_transcript)
    handoff_stats.update({
        "transcript_chars": len(_transcript),
        "transcript_full_chars": _transcript_full,
        "transcript_clipped": _transcript_full > _chars,
    })
    thread_id = (c or {}).get("thread_root") or (c or {}).get("thread") or root or cid
    ok, target_cid, info = fl._launch_handoff_session(clean_target, target_model=model, project_dir=project_dir,
                                                      seed_prompt=seed_prompt, effort=effort,
                                                      thread_root=thread_id)
    if not ok:
        return _result(False, clean_target, cid, "primer", f"cross-provider takeover launch failed: {target_cid}",
                       note=res.get("note", ""), handoff_stats=handoff_stats)
    _from_model = str((engine.current_segment(rec) or {}).get("model") or "").strip() if rec else ""
    engine.add_segment(root, clean_target, target_cid, target_cid, engine.PRIMER,
                       reason=res.get("reason", ""), model=model, effort=effort)
    engine.note_sent(root, target_cid, text, (info or {}).get("log") or "", (info or {}).get("offset") or 0)
    _set_principal(c, cid, target_cid, f"Cross-provider takeover from {resolved_source} to {clean_target}")
    thread_id = (c or {}).get("thread_root") or (c or {}).get("thread") or root or cid
    _emit_handoff_entry(
        thread_id=thread_id,
        from_provider=resolved_source,
        from_model=_from_model,
        to_provider=clean_target,
        to_model=model,
        method="primer",
        segment_id=target_cid,
        stats=handoff_stats,
    )
    return _result(True, clean_target, target_cid, "primer", f"handed off to {clean_target}",
                   note=res.get("note", ""), handoff_stats=handoff_stats)


def prewarm_swap(chat_id: str, to_provider: str, model: str = "", effort: str = "") -> Dict[str, Any]:
    """Speculatively warm the read-only inputs a swap needs, in the background.

    Called when the HUD hovers/opens the provider picker. swap_chat() consumes the cached
    git header and manifest turns when they are still fresh (<30s), skipping the git
    subprocess and the manifest re-read at the moment the user actually swaps."""
    key = _prewarm_key(chat_id, to_provider, model, effort)
    now = time.time()
    entry = _PREWARM_CACHE.get(key)
    if isinstance(entry, dict) and now - float(entry.get("ts") or 0) < _PREWARM_TTL:
        return {"ok": True, "warming": True, "cached": True}
    slot: Dict[str, Any] = {
        "ts": now, "chat_id": str(chat_id or ""), "root": "", "provider": str(to_provider or ""),
        "model": str(model or ""), "effort": str(effort or ""), "project_dir": "", "hdr": "", "mconv": {},
    }
    _PREWARM_CACHE[key] = slot
    if str(chat_id or "").strip():
        _PREWARM_CACHE[str(chat_id).strip()] = slot

    def _warm() -> None:
        try:
            from transplant import engine, ir
            c = _resolve(chat_id, "")
            root, rec = engine.conversation_for(chat_id)
            rec = rec or {}
            root = root or chat_id
            project_dir = _clean_project_dir(rec.get("project_dir") or (c or {}).get("_project_path")
                                             or (c or {}).get("cwd") or "")
            hdr = git_header(project_dir)
            turns, full = _readback_settings()
            try:
                engine.hop_budget(to_provider, model, turns, full)
            except Exception:
                pass
            try:
                mconv = ir.from_manifest(root, k=turns, full=full, target_provider=to_provider,
                                         target_model=model) or {}
            except Exception:
                mconv = {}
            if str(to_provider or "").strip().lower() == "antigravity":
                try:
                    from providers import lines as _fl
                    _fl._agy_ide_hub_env(project_dir)
                except Exception:
                    pass
            slot.update({"ts": time.time(), "root": str(root), "project_dir": project_dir,
                         "chat": c if isinstance(c, dict) else None, "hdr": hdr, "mconv": mconv})
        except Exception:
            pass

    threading.Thread(target=_warm, daemon=True, name="subway-prewarm").start()
    return {"ok": True, "warming": True}


def preview_swap(chat_id: str, to_provider: str = "") -> Dict[str, Any]:
    """Read-only dry run of Stages 1-4 for chat_id -> to_provider without launching any CLI."""
    from transplant import engine

    turns, full = _readback_settings()
    c = _resolve(chat_id, "")
    resolved_source = str((c or {}).get("source") or (c or {}).get("provider") or "")
    root, rec = engine.conversation_for(chat_id)
    if rec is None:
        rec = {
            "id": root or chat_id,
            "segments": [{"session_id": chat_id, "provider": resolved_source, "method": "native"}],
        }
    project_dir = str(rec.get("project_dir") or (c or {}).get("_project_path") or (c or {}).get("cwd") or "")
    selected_turns = tail_turns(rec, c, turns, full=full)
    all_turns = full_turns(rec, c) if not full else selected_turns
    source_conv = {
        "id": root or chat_id,
        "source": resolved_source,
        "project_dir": project_dir,
        "title": str((c or {}).get("title") or ""),
        "turns": all_turns,
        "git": {},
    }
    stats = build_handoff_stats(source_conv, selected_turns, to_provider, turns, full, method="transplant")
    return {
        "ok": True,
        "chat_id": chat_id,
        "to_provider": to_provider,
        "handoff_stats": stats,
        "turns": selected_turns,
    }


def _send_to_segment(c, cid, root, target, msg, resolved_source, clean_target, model, effort, project_dir, n_delta, stay=False,
                     transcript_chars=0, transcript_full_chars=0, transcript_clipped=False):
    """Deliver into an existing segment. None when its session is gone (segment dropped).

    stay: the conversation is already on this segment, so this is a plain send: no principal
    change and no handoff entry (a Devin chat sent to Devin is not a handoff)."""
    import time
    from providers import lines as fl
    from transplant import engine
    started = time.time()
    if target.get("method") == engine.TRANSPLANT:
        # The provider may have deleted the transplanted session (its store file is gone, or
        # its CLI says "not found"): drop the segment so the caller transplants afresh.
        store_path = str(target.get("path") or "")
        if store_path and not os.path.exists(store_path):
            engine.drop_segment(root, target["session_id"])
            return None
        res = engine.continue_segment(root, target, msg, cwd=project_dir, model=model, effort=effort, finder=fl._find_headless_bin)
        ok, detail, method = bool(res.get("ok")), res.get("detail", ""), "switch_back"
        if not ok and "not found" in str(detail).lower():
            engine.drop_segment(root, target["session_id"])
            return None
    elif clean_target in fl.HEADLESS_CONTINUE and not fl.is_online({"source": clean_target, "chat_id": target["session_id"]}):
        # No open window: a live push would only queue. Resume the session headless so it replies now.
        h_ok, h_detail, _info = fl._continue_headless(clean_target, target["session_id"], msg, project_dir, model=model, effort=effort)
        if not h_ok and target.get("method") != engine.NATIVE and "not found" in h_detail.lower():
            engine.drop_segment(root, target["session_id"])
            return None
        ok, detail, method = h_ok, h_detail, "headless"
        if h_ok and target.get("method") != engine.NATIVE and (_info or {}).get("log"):
            engine.note_sent(root, target["session_id"], msg, _info["log"], _info.get("offset") or 0)
    else:
        res = fl.send_to_chat(
            target["session_id"], msg, source=clean_target, model=model, effort=effort,
            _skip_engine_routing=target.get("method") == engine.NATIVE,
        )
        if res.get("method") == "unresolved" and target.get("method") != engine.NATIVE:
            engine.drop_segment(root, target["session_id"])
            return None
        ok, detail, method = bool(res.get("delivered") or res.get("ok")), res.get("detail", ""), res.get("method", "switch_back")
    if ok and stay:
        engine.activate(root, target["session_id"], at=started)
        return _result(ok, clean_target, target["session_id"], method, detail)
    if ok:
        engine.activate(root, target["session_id"], at=started)
        _set_principal(c, cid, target["session_id"], f"Cross-provider switch-back from {resolved_source} to {clean_target}")
        thread_id = (c or {}).get("thread_root") or (c or {}).get("thread") or root or cid
        handoff_stats = {"n_delta": n_delta, "transcript_chars": transcript_chars,
                         "transcript_full_chars": transcript_full_chars,
                         "transcript_clipped": bool(transcript_clipped)}
        _emit_handoff_entry(
            thread_id=thread_id,
            from_provider=resolved_source,
            from_model="",
            to_provider=clean_target,
            to_model=model,
            method="away_delta" if n_delta else "native_model",
            segment_id=target.get("session_id", ""),
            stats=handoff_stats,
        )
    _note = f"back on its {clean_target} session, {n_delta} new turns" if n_delta else ""
    if transcript_clipped:
        _note = (_note + ", older away turns clipped to the target budget") if _note else "older away turns clipped to the target budget"
    return _result(ok, clean_target, target["session_id"], method, detail, note=_note)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fork_cut(turns: List[dict], cut_ts, tid: str = "") -> List[dict]:
    """Turns up to and including the fork turn, cut by position.

    The turn whose id matches `tid` wins; otherwise the last turn with a numeric ts <= cut_ts. Turns
    after the cut are dropped even when they share its ts or have no ts."""
    if tid:
        try:
            from cli_tools.chats import turn_id
            for i in range(len(turns) - 1, -1, -1):
                t = turns[i]
                if turn_id(t.get("role", ""), t.get("ts"), t.get("text") or "") == tid:
                    return turns[:i + 1]
        except Exception:
            pass
    cut = _num(cut_ts)
    if cut is None:
        return []
    idx = -1
    for i, t in enumerate(turns):
        ts = _num(t.get("ts"))
        if ts is not None and ts <= cut:
            idx = i
    return turns[:idx + 1]


def fork_chat(c, cid, resolved_source, target, text, cut_ts, tid="", model="", effort="", project_dir="") -> dict:
    """Start a real new chat carrying this conversation up to cut_ts (inclusive)."""
    from providers import lines as fl
    from transplant import engine

    root, rec = engine.conversation_for(cid)
    if rec is None:  # read-only view of the plain chat; nothing is persisted unless the fork launches
        rec = {"segments": [{"session_id": cid, "provider": resolved_source, "method": "native"}]}
    project_dir = project_dir or (rec or {}).get("project_dir") or str((c or {}).get("_project_path") or (c or {}).get("cwd") or "")
    all_turns = full_turns(rec, c)
    turns = fork_cut(all_turns, cut_ts, tid)
    if not turns:
        return _result(False, target, cid, "fork", "nothing to fork before that turn")

    NATIVE = ("claude", "pi", "opencode")
    if target.lower() == resolved_source.lower() and target.lower() in NATIVE and len(turns) == len(all_turns):
        _r2, conv0 = engine.conversation_for(cid)
        if conv0 is None or len((conv0 or {}).get("segments") or []) == 1:
            ok, ncid, info = fl._launch_handoff_session(target, target_model=model, project_dir=project_dir, seed_prompt=text, effort=effort, fork_from=cid)
            if ok:
                fid = engine.fork_conversation(cid, tid, target)
                engine.add_segment(fid, target, ncid, ncid, "native")
                engine.note_sent(fid, ncid, text, (info or {}).get("log") or "", (info or {}).get("offset") or 0)
                return _result(True, target, ncid, "native", f"{target} native fork", fork_id=fid)

    # Claude forks natively at any turn: --resume <sid> --fork-session --resume-session-at <uuid>.
    if target.lower() == resolved_source.lower() == "claude" and len(turns) < len(all_turns) and (c or {}).get("path"):
        _r2, conv0 = engine.conversation_for(cid)
        if conv0 is None or len((conv0 or {}).get("segments") or []) == 1:
            import forks
            last = turns[-1]
            at = forks.claude_fork_point(str(c["path"]), cut_ts, str(last.get("role") or "assistant"), str(last.get("text") or ""))
            if at:
                ok, ncid, info = fl._launch_handoff_session(target, target_model=model, project_dir=project_dir, seed_prompt=text,
                                                            effort=effort, fork_from=cid, fork_at=at)
                if ok:
                    fid = engine.fork_conversation(cid, tid, target)
                    engine.add_segment(fid, target, ncid, ncid, "native")
                    engine.note_sent(fid, ncid, text, (info or {}).get("log") or "", (info or {}).get("offset") or 0)
                    return _result(True, target, ncid, "native", f"{target} native fork at that turn", fork_id=fid)

    # Every other provider: copy its own stored session up to that turn under a new id, then resume it.
    if target.lower() == resolved_source.lower():
        _r3, conv1 = engine.conversation_for(cid)
        if conv1 is None or len((conv1 or {}).get("segments") or []) == 1:
            import forks_store
            last = turns[-1]
            new_id = forks_store.fork_at(target, cid, cut_ts, str(last.get("role") or "assistant"), str(last.get("text") or ""), c)
            if new_id:
                ok, detail, info = fl._continue_headless(target.lower(), new_id, text, project_dir=project_dir, model=model, effort=effort)
                if ok:
                    fid = engine.fork_conversation(cid, tid, target)
                    engine.add_segment(fid, target, new_id, new_id, "native")
                    engine.note_sent(fid, new_id, text, (info or {}).get("log") or "", (info or {}).get("offset") or 0)
                    return _result(True, target, new_id, "native", f"{target} native fork at that turn", fork_id=fid)

    hdr = git_header(project_dir)
    preface = (f"[SUBWAY: this chat is a FORK of a {resolved_source} conversation, branched at an earlier turn. "
               "Read the repo for current state; later turns of the original are not included.]")
    if hdr:
        preface += "\n" + hdr

    fid = engine.fork_conversation(cid, tid, target)
    conv = {"id": fid, "source": resolved_source, "project_dir": project_dir,
            "title": str((c or {}).get("title") or ""), "turns": turns, "git": {}}
    turns_k, full = _readback_settings()
    res = engine.transplant(c, target, text, model=model, effort=effort, project_dir=project_dir,
                            preface=preface, root=fid, finder=fl._find_headless_bin, conv=conv, turns=turns_k, full=full)
    if res.get("method") == engine.TRANSPLANT and res.get("ok"):
        if engine.conversation_for(res.get("chat_id", ""))[0] is None:
            engine.add_segment(fid, target, res["chat_id"], res["chat_id"], engine.TRANSPLANT)
        return _result(True, target, res["chat_id"], "transplant", res.get("detail", ""),
                       note=res.get("note", ""), fork_id=fid, exchanges=res.get("exchanges"))

    # Primer fallback: seed with full context up to the fork point.
    seed = preface + "\n\nConversation so far:\n" + engine.delta_text(turns) + "\n\n----------------------------------------\n\nUser message: " + text
    ok, target_cid, info = fl._launch_handoff_session(target, target_model=model, project_dir=project_dir,
                                                      seed_prompt=seed, effort=effort)
    if not ok:
        engine.discard_fork(fid)
        return _result(False, target, cid, "primer", f"fork launch failed: {target_cid}")
    engine.add_segment(fid, target, target_cid, target_cid, engine.PRIMER, reason=res.get("reason", ""))
    engine.note_sent(fid, target_cid, text, (info or {}).get("log") or "", (info or {}).get("offset") or 0)
    return _result(True, target, target_cid, "primer", res.get("detail", ""),
                   note=res.get("note", ""), fork_id=fid)


def native_revert_available(c, cid, source=""):
    """Whether a pending cut can be continued in this chat's own provider session.

    A provider with neither a fork point nor a copies store has no native path;
    its next send keeps the disregard notice instead of dropping any turns.
    """
    try:
        from transplant import engine
        cut = engine.cut_for(cid)
        if not cut or cut.get("sent"):
            return False
        src = str(source or (c or {}).get("source") or "").lower()
        if src == "claude":
            return bool((c or {}).get("path"))
        import forks_store
        return forks_store.fork_fn(src) is not None
    except Exception:
        return False


def revert_native(c, cid, source, text, model="", effort="", project_dir=""):
    """Send into a reverted chat natively: the provider's own session cut at the revert turn.

    None only when the cut has no native path (the caller keeps today's notice).
    When a native path exists but fails, the cut stays pending and an error result
    is returned: falling back to the notice would hide rows without dropping them.
    """
    from providers import lines as fl
    from transplant import engine
    cut = engine.cut_for(cid)
    if not cut or cut.get("sent"):
        return None
    root, rec = engine.conversation_for(cid)
    if not rec or len(rec.get("segments") or []) > 1:
        return None
    src = str(source or "").lower()
    if not native_revert_available(c, cid, src):
        return None

    def failed(detail):
        return {"delivered": False, "ok": False, "method": "revert", "source": src,
                "chat_id": cid, "detail": str(detail or "native revert did not start")}

    try:
        from cli_tools import chats as _chats
        rows = (_chats.chat_turns(cid, turns=100, apply_cut=False) or {}).get("turns") or []
        tids = [r.get("tid") for r in rows]
        if cut.get("tid") not in tids:
            return failed("reverted turn not found in this chat")
        i = tids.index(cut["tid"])
        row = rows[i]
        role, rtext = str(row.get("role") or "assistant"), str(row.get("text") or "")
        try:
            ts = float(row.get("ts") or cut.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if not ts:
            return failed("reverted turn has no timestamp")
        project_dir = project_dir or str((c or {}).get("_project_path") or (c or {}).get("cwd") or "")
        if src == "claude":
            import forks
            at = forks.claude_fork_point(str((c or {}).get("path") or ""), ts, role, rtext)
            if not at:
                return failed("no fork point at the reverted turn")
            ok, new_id, info = fl._launch_handoff_session("claude", target_model=model, project_dir=project_dir, seed_prompt=text, effort=effort, fork_from=cid, fork_at=at)
        else:
            import forks_store
            new_id = forks_store.fork_at(src, cid, ts, role, rtext, c)
            if not new_id:
                return failed("could not copy this session at the reverted turn")
            ok, detail, info = fl._continue_headless(src, new_id, text, project_dir=project_dir, model=model, effort=effort)
            if not ok:
                return failed(detail)
    except Exception as e:
        return failed(str(e))
    if not ok or not new_id:
        return failed("native revert did not start")
    engine.add_segment(root, src, new_id, new_id, "revert")
    engine.note_sent(root, new_id, text, (info or {}).get("log") or "", (info or {}).get("offset") or 0)
    engine.mark_cut_sent(cid, tids[i + 1:])
    return {"delivered": True, "ok": True, "method": "revert", "source": src, "chat_id": new_id, "detail": f"{src} continued natively from the reverted turn"}


def continue_engine_session(root: str, seg: dict, text: str, model: str = "", effort: str = "") -> Dict[str, Any]:
    """A plain send into a session the engine made (it may have no chat reader)."""
    from providers import lines as fl
    from transplant import engine
    _r, rec = engine.conversation_for(seg["session_id"])
    cwd = seg.get("cwd") or (rec or {}).get("project_dir") or ""
    res = engine.continue_segment(root, seg, text, cwd=cwd, model=model, effort=effort, finder=fl._find_headless_bin)
    if res.get("ok"):
        if model or effort:
            engine.set_segment_model(root, seg["session_id"], model=model, effort=effort)
        engine.activate(root, seg["session_id"])
        if not _is_current_principal(root, seg["session_id"]):
            _set_principal(None, root, seg["session_id"], f"Continued engine session on {seg.get('provider', '')}")
    return _result(bool(res.get("ok")), seg.get("provider", ""), seg["session_id"], "headless", res.get("detail", ""),
                   source=seg.get("provider", ""), pid=res.get("pid"))


def switch_pi_session_model(session_id: str, model: str, session_path: str = "", cwd: str = "",
                            effort: str = "", rpc_send=None, runner=None, text: str = "") -> Dict[str, Any]:
    """Same-session pi model switch (manifest 4.1): set_model over RPC when available,
    else `pi --session <id> --model <model>`."""
    from models import local as local_models
    model = (model or "").strip()
    effort = (effort or "").strip()
    text = (text or "").strip()
    if not model and not effort:
        return _result(False, "pi", session_id, "same_session", "model or effort is required")
    if model:
        try:
            ids = local_models._discovered_model_ids("pi", block=False)
        except Exception:
            ids = []
        if ids:
            ok, _eff, detail = local_models._validate_model_for_provider("pi", model)
            if not ok:
                return _result(False, "pi", session_id, "same_session", detail or f"model is required: {model}")
    if callable(rpc_send):
        if model:
            if "/" in model:
                p, m = model.split("/", 1)
                payload = {"type": "set_model", "provider": p, "modelId": m}
            else:
                payload = {"type": "set_model", "model": model}
            rpc_send(payload)
        if effort:
            rpc_send({"type": "set_thinking_level", "level": effort})
        detail_model = model or "current model"
        return _result(True, "pi", session_id, "rpc_set_model", f"switched to {detail_model}", model=model)
    cmd = list(local_models._pi_cmd()) + ["--session", session_path or session_id]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--thinking", effort]
    if text:
        cmd += ["-p", text]
    if callable(runner):
        proc = runner(cmd, env=local_models.pi_env(), cwd=cwd or None)
    else:
        try:
            proc = subprocess.run(cmd, env=local_models.pi_env(), cwd=cwd or None, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            return _result(False, "pi", session_id, "cli_model_switch", f"pi model switch failed: {e}", model=model)
    ok = bool(getattr(proc, "returncode", 0) == 0)
    if ok:
        detail = (getattr(proc, "stdout", "") or "").strip() or f"switched to {model or effort}"
    else:
        detail = (getattr(proc, "stderr", "") or "").strip() or f"pi model switch failed (exit {getattr(proc, 'returncode', '?')})"
    return _result(ok, "pi", session_id, "cli_model_switch", detail, model=model)


def switch_claude_session_model(session_id: str, model: str, cwd: str = "", effort: str = "",
                                text: str = "", binary: str = "", runner=None) -> Dict[str, Any]:
    """Same-session Claude model switch (manifest 4.2): `claude -p --resume <id> --model <model>`."""
    import shutil
    from models import local as local_models
    session_id = (session_id or "").strip()
    model = (model or "").strip()
    if not session_id:
        return _result(False, "claude", session_id, "same_session", "session_id is required")
    if not model:
        return _result(False, "claude", session_id, "same_session", "model is required")
    try:
        ids = local_models._discovered_model_ids("claude", block=False)
    except Exception:
        ids = []
    if ids:
        ok, _eff, detail = local_models._validate_model_for_provider("claude", model)
        if not ok:
            return _result(False, "claude", session_id, "same_session", detail or f"model is required: {model}")
    cl_bin = binary or shutil.which("claude") or "claude"
    cmd = [cl_bin, "-p", "--resume", session_id, "--model", model]
    if effort:
        cmd += ["--effort", effort]
    if text:
        cmd += [text]
    if text and not callable(runner):  # 4.2: detached resume (streams to the transcript) instead of a 60 s blocking run
        from providers import lines as fl
        h_ok, h_detail, info = fl._continue_headless("claude", session_id, text, cwd, model=model, effort=effort)
        if h_ok:
            from transplant import engine
            root, _rec = engine.conversation_for(session_id, "claude")
            engine.note_sent(
                root or session_id,
                session_id,
                text,
                (info or {}).get("log") or "",
                (info or {}).get("offset") or 0,
            )
        return _result(bool(h_ok), "claude", session_id, "headless_model_switch", h_detail, model=model)
    if callable(runner):
        proc = runner(cmd, cwd=cwd or None)
    else:
        try:
            proc = subprocess.run(cmd, cwd=cwd or None, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            return _result(False, "claude", session_id, "cli_model_switch", f"claude model switch failed: {e}", model=model)
    ok = bool(getattr(proc, "returncode", 0) == 0)
    if ok:
        detail = (getattr(proc, "stdout", "") or "").strip() or f"switched to {model}"
    else:
        detail = (getattr(proc, "stderr", "") or "").strip() or f"claude model switch failed (exit {getattr(proc, 'returncode', '?')})"
    return _result(ok, "claude", session_id, "cli_model_switch", detail, model=model)


def switch_opencode_session_model(session_id: str, model: str = "", cwd: str = "", effort: str = "",
                                   text: str = "", binary: str = "", runner=None) -> Dict[str, Any]:
    """Same-session OpenCode model/effort switch via `opencode run --session ...`."""
    import shutil
    session_id = (session_id or "").strip()
    model = (model or "").strip()
    effort = (effort or "").strip()
    text = (text or "").strip()
    if not session_id:
        return _result(False, "opencode", session_id, "same_session", "session_id is required")
    oc_bin = binary or shutil.which("opencode") or "opencode"
    cmd = [oc_bin, "run", "--session", session_id]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--thinking", effort]
    if text:
        cmd += [text]
    if callable(runner):
        proc = runner(cmd, cwd=cwd or None)
    else:
        try:
            proc = subprocess.run(cmd, cwd=cwd or None, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            return _result(False, "opencode", session_id, "cli_model_switch", f"opencode model switch failed: {e}", model=model)
    ok = bool(getattr(proc, "returncode", 0) == 0)
    detail = ((getattr(proc, "stdout", "") or "").strip() or (getattr(proc, "stderr", "") or "").strip()
              or (f"switched to {model or effort}" if ok else f"opencode model switch failed (exit {getattr(proc, 'returncode', '?')})"))
    return _result(ok, "opencode", session_id, "cli_model_switch", detail, model=model)


def switch_antigravity_session_model(session_id: str, model: str = "", cwd: str = "", effort: str = "",
                                     text: str = "", binary: str = "", runner=None) -> Dict[str, Any]:
    """Same-session Antigravity model/effort switch via `agy --conversation <id> --print ...`."""
    import shutil
    session_id = (session_id or "").strip()
    model = (model or "").strip()
    effort = (effort or "").strip()
    text = (text or "").strip()
    if not session_id:
        return _result(False, "antigravity", session_id, "same_session", "session_id is required")
    if text and not callable(runner):
        from providers import lines as fl
        h_ok, h_detail, _info = fl._continue_headless("antigravity", session_id, text, cwd, model=model, effort=effort)
        return _result(bool(h_ok), "antigravity", session_id, "headless_model_switch", h_detail, model=model)
    ag_bin = binary
    if not ag_bin:
        try:
            from system import binary_discovery
            ag_bin = binary_discovery.find_agy_binary() or ""
        except Exception:
            ag_bin = ""
    ag_bin = ag_bin or shutil.which("agy") or "agy"
    cmd = [ag_bin, "--conversation", session_id]
    if text:
        cmd += ["--print", text, "--output-format", "text", "--print-timeout", "0"]
    from providers.lines import agy_model_effort_args
    cmd += agy_model_effort_args(model, effort)
    if callable(runner):
        proc = runner(cmd, cwd=cwd or None)
    else:
        try:
            proc = subprocess.run(cmd, cwd=cwd or None, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            return _result(False, "antigravity", session_id, "cli_model_switch", f"antigravity model switch failed: {e}", model=model)
    ok = bool(getattr(proc, "returncode", 0) == 0)
    detail = ((getattr(proc, "stdout", "") or "").strip() or (getattr(proc, "stderr", "") or "").strip()
              or (f"switched to {model or effort}" if ok else f"antigravity model switch failed (exit {getattr(proc, 'returncode', '?')})"))
    return _result(ok, "antigravity", session_id, "cli_model_switch", detail, model=model)


def switch_copilot_session_model(session_id: str, model: str = "", cwd: str = "", effort: str = "",
                                 text: str = "", binary: str = "", runner=None) -> Dict[str, Any]:
    """Same-session Copilot model/effort switch."""
    import shutil
    session_id = (session_id or "").strip()
    model = (model or "").strip()
    effort = (effort or "").strip()
    text = (text or "").strip()
    if not session_id:
        return _result(False, "copilot", session_id, "same_session", "session_id is required")
    cp_bin = binary or shutil.which("copilot") or "copilot"
    cmd = [cp_bin, "--resume", session_id]
    if model:
        cmd += ["--model", model]
    from workers.spawn import _copilot_effort_supported
    if _copilot_effort_supported(model, effort):
        cmd += ["--reasoning-effort", effort]
    if text:
        cmd += ["-p", text, "--output-format", "json"]
    if callable(runner):
        proc = runner(cmd, cwd=cwd or None)
    else:
        try:
            proc = subprocess.run(cmd, cwd=cwd or None, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            return _result(False, "copilot", session_id, "cli_model_switch", f"copilot model switch failed: {e}", model=model)
    ok = bool(getattr(proc, "returncode", 0) == 0)
    detail = ((getattr(proc, "stdout", "") or "").strip() or (getattr(proc, "stderr", "") or "").strip()
              or (f"switched to {model or effort}" if ok else f"copilot model switch failed (exit {getattr(proc, 'returncode', '?')})"))
    return _result(ok, "copilot", session_id, "cli_model_switch", detail, model=model)


def swap(chat_id: str, to_provider: str, text: str = "", model: str = "", effort: str = "") -> Dict[str, Any]:
    from providers import lines as fl
    return fl.send_to_chat(chat_id, text or "Continue this conversation from where it left off.", target_provider=to_provider, model=model, effort=effort, swap=True)
