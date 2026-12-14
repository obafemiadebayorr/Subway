from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
from typing import Any, Dict, List, Optional, Union

import threads

import server as _s
def _t_list_chats_local(source: str = "all", project: str = "", query: str = "", limit: int = 15,
                        include_subagents: bool = False) -> str:
    chats = _s.all_chats(source, include_subagents)
    aliases = _s.load_aliases()
    id_to_aliases: Dict[str, List[str]] = {}
    for a, cid in aliases.items():
        id_to_aliases.setdefault(cid, []).append(a)

    if project:
        chats = [c for c in chats if project.lower() in (c.get("project") or "").lower()]
    if query:
        q = query.lower()
        chats = [c for c in chats if q in " ".join(str(c.get(k) or "") for k in
                                                   ("title", "first_prompt", "last_prompt", "tab_name")).lower()]
    chats.sort(key=lambda c: (bool(c.get("open")), _s.sort_key_ts(c.get("updated"))), reverse=True)
    chats = chats[: max(1, int(limit))]
    if not chats:
        return "No chats found across Antigravity, Claude Code, OpenCode, or GitHub Copilot."
    me = _s.detect_self()
    from core.tables import table, truncate_text
    cols = ["line", "id", "alias", "project", "active", "tokens", "highlight"]
    rows = []
    for c in chats:
        labels = []
        if c.get("open"):
            labels.append(c.get("tab_name") or "open")
        if c.get("subagent"):
            parent_short = c.get('parent')[:8] if c.get('parent') else '?'
            labels.append(f"↳ {'worker' if c.get('worker') else 'child'} of `{parent_short}`")
        if c["id"] in id_to_aliases:
            labels.extend(f"@{a}" for a in id_to_aliases[c["id"]])
        else:
            # Show readable auto-alias hint if no explicit pin
            slug = _s.slugify_topic(c.get("title") or "")
            prefix = {"antigravity": "agy", "pi": "deep"}.get(c["source"], c["source"])
            if slug and slug != "chat":
                labels.append(f"(@{prefix}-{slug})")
        if me and me.get("id") == c["id"]:
            labels.append("(current line)")
        label_str = ", ".join(labels)
        highlight = _s._get_last_entry_preview(c)
        token_count = c.get("tokens")
        token_label = f"{int(token_count):,}" if isinstance(token_count, (int, float)) else ""
        rows.append([
            c["source"],
            c["id"][:8],
            truncate_text(label_str, 40),
            truncate_text(os.path.basename(c.get("project") or ""), 40),
            _s.fmt_ts(c.get("updated")),
            token_label,
            truncate_text(_s.one_line(highlight, 160).replace("|", "/"), 40),
        ])
    tbl = table(f"chats {len(chats)}", cols, rows)
    try:
        _s._sync_opencode_agent_stubs()
    except Exception:
        pass
    return tbl + "\n\nTip: Board any chat by ID, prefix, @pinned-alias, dynamic workspace head (e.g. @agy-dziner), or topic slug (e.g. @agy-subway)."


def t_list_chats(source: str = "all", project: str = "", query: str = "", limit: int = 15,
                 include_subagents: bool = False) -> str:
    out = _t_list_chats_local(source, project, query, limit, include_subagents)
    from network import peers as _peers
    if not _peers.list_peers():
        return out
    from core.tables import table
    rows = []
    for r in _peers.remote_chats(query, limit):
        if r.get("offline"):
            rows.append([r["station"], "-", "not granted" if r.get("denied") else "offline", "-"])
        else:
            rows.append([r["station"], f"{r['alias'] or r['id'][:12]}@{r['station']}", r["title"][:60], r["source"]])
    if not rows:
        return out
    linked = table(f"linked stations {len(rows)}", ["Station", "ID", "Title", "Source"], rows)
    if out.startswith("No chats found"):
        out = ""
    return (out + "\n\n" if out else "") + linked + "\n\nRead a chat on a linked station with read_chat('@alias@station')."


def _t_search_chat_local(quote: str = "", query: str = "", source: str = "all", project: str = "", limit: int = 5,
                         include_subagents: bool = True, segment: Union[str, int] = "all") -> str:
    target = (quote or query or "").strip()
    if not target:
        return "Please provide a quote or snippet to search for."
    q_low = target.lower()
    needles = list({q_low.encode("utf-8"), json.dumps(q_low, ensure_ascii=False)[1:-1].encode("utf-8"),
                    json.dumps(q_low)[1:-1].encode("utf-8")})
    chats = _s.all_chats(source, include_subagents=include_subagents)
    if project:
        chats = [c for c in chats if project.lower() in (c.get("project") or "").lower()]
    chats.sort(key=lambda c: _s.sort_key_ts(c.get("updated")), reverse=True)  # Newest windows answer first.

    matches = []
    for c in chats:
        try:
            if c["source"] == "claude" and not _s._file_may_contain(c["path"], needles):
                continue
            data, seg_label, total_segments = _s.chat_segments_info(c, segment)
            ex = _s.to_exchanges(data)
        except OSError as e:
            _s.log("search skipped", c.get("id"), e)
            continue
        for i, e in enumerate(ex):
            corpus = " ".join([e["user"]] + e["assistant"] + e["thoughts"] + e["tools"])
            if q_low in corpus.lower():
                matches.append({
                    "chat": c,
                    "exchange_index": i,
                    "total_exchanges": len(ex),
                    "segment": seg_label,
                    "total_segments": total_segments,
                    "ts": e.get("ts"),
                    "sample": _s.one_line(e["user"] or (e["assistant"][0] if e["assistant"] else ""), 120),
                })
                break
        if len(matches) >= limit:
            break

    if not matches:
        return f"No matches found across active agents for: '{target}'."

    lines = [f"# Subway: Search results for '{target}':"]
    for m in matches:
        c = m["chat"]
        idx = m["exchange_index"]
        rem = m["total_exchanges"] - idx
        sub_tag = f" [Subagent of `{c['parent'][:8]}`]" if c.get("subagent") else ""
        seg_tag = f" [Segment {m['segment']} of {m['total_segments']}]"
        lines.append(
            f"- **{c['source'].upper()}** `{c['id'][:8]}`{sub_tag}{seg_tag} ({c.get('title')})\n"
            f"  Matched at Station `[{idx}]` of {m['total_exchanges']} ({_s.fmt_ts(m['ts'])})\n"
            f"  Snippet: \"{m['sample']}\"\n"
            f"  -> Transit forward: `read_chat(chat_id='{c['id'][:8]}', start={idx})` ({rem} stops left)"
        )
    return "\n".join(lines)


def _manifest_search_lines(target: str, limit: int = 5, thread: str = "") -> List[str]:
    if not target:
        return []
    try:
        from manifest.search import search_manifest
        hits = search_manifest(target, limit=limit, thread=thread)
    except Exception:
        return []
    lines: List[str] = []
    for hit in hits:
        tid = hit.get("thread") or ""
        seq = hit.get("seq")
        role = hit.get("role") or ""
        snippet = " ".join((hit.get("snippet") or "").split())
        lines.append(f"thread {tid} · seq {seq} · {role} · {snippet}")
        lines.append(f'  read with read_chat(chat_id="thread:{tid}", ...)')
    return lines


def t_search_chat(quote: str = "", query: str = "", source: str = "all", project: str = "", limit: int = 5,
                  include_subagents: bool = True, segment: Union[str, int] = "all", peers_too: bool = True) -> str:
    target = (quote or query or "").strip()
    if source == "manifest":
        lines = _manifest_search_lines(target, limit)
        if not lines:
            return f"No matches found in the Subway manifest for: '{target}'."
        return "Subway manifest\n" + "\n".join(lines)
    out = _t_search_chat_local(quote, query, source, project, limit, include_subagents, segment)
    if target:
        lines = _manifest_search_lines(target, limit)
        if lines:
            out = out + "\n\nSubway manifest\n" + "\n".join(lines)
    if peers_too and target:
        from network import peers as _peers
        extra = []
        for p in _peers.list_peers():
            peer = _peers.get(p["peer_id"])
            if not peer:
                continue
            res = _peers.remote_get(peer, "/api/peer/search_chat", {"quote": target, "limit": limit})
            if res.get("status") == 200:
                st = _peers.slug(peer)
                extra.append(f"--- on {st} (ids end with @{st}) ---\n" + str((res.get("data") or {}).get("text") or ""))
        if extra:
            out = out + "\n\nLinked stations\n" + "\n\n".join(extra)
    return out


def t_tag_chat(alias: str, chat_id: str = "") -> str:
    """Assign a memorable sticky alias to a chat. If chat_id is omitted, tags the current active session."""
    det = _s._detected_chat()
    if det is not None:
        det_id = det["id"]
        if chat_id and not _s._id_matches(chat_id, det_id):
            return f"Error: caller is '{det_id}', cannot tag chat '{chat_id}'."
        target_id = chat_id or (det_id if not det.get("synthetic") else "latest")
    else:
        target_id = chat_id
        if not target_id:
            me = _s.detect_self()
            target_id = me["id"] if me and not me.get("synthetic") else "latest"
    c = _s.resolve(target_id)
    _s.save_alias(alias, c["id"])
    return f"Station alias '@{alias.lower().lstrip('@')}' now points to {c['source'].upper()} `{c['id'][:8]}` ({c.get('title')})."


def resolve_include_thoughts(arg: Optional[bool] = None) -> bool:
    """An explicit include_thoughts wins; otherwise the thoughts_mode setting decides (default: include)."""
    if arg is not None:
        return bool(arg)
    try:
        from hud_server import settings_api
        return settings_api.value("thoughts_mode") != "exclude"
    except Exception:
        return True


def t_read_chat(chat_id: str, mode: str = "recent", turns: int = 6, start: Optional[int] = None,
                since: str = "", anchor_text: str = "",
                max_chars: int = _s.DEFAULT_MAX_CHARS, include_tools: bool = False,
                include_thoughts: Optional[bool] = None, source: str = "all", project: str = "",
                segment: Union[str, int] = "all", local_only: bool = False) -> str:
    if chat_id.startswith("thread:"):
        from manifest.search import read_manifest_thread
        return read_manifest_thread(chat_id[7:], turns, start)
    if not local_only:
        from network import peers as _peers
        r = _peers.split_remote(chat_id)
        if r:
            head, peer = r
            st = _peers.slug(peer)
            res = _peers.call(peer["peer_id"], "GET", "/api/peer/read_chat?" + __import__("urllib.parse").parse.urlencode(
                {"chat_id": head, "mode": mode, "turns": turns, "since": since or "", "anchor_text": anchor_text or ""}))
            if res.get("status") == 200:
                return f"[on {st}] " + str((res.get("data") or {}).get("text") or "")
            if res.get("status") == 403:
                return f"{st} has not granted reading chats to this station."
            return f"{st} is offline."
    if mode not in ("recent", "outline", "full", "decisions"):
        raise ValueError("mode must be 'recent', 'outline', 'full', or 'decisions'")
    include_thoughts = resolve_include_thoughts(include_thoughts)
    since_spec = (since or "").strip().lower()
    bridge = re.fullmatch(r"bridge\s*-\s*(\d+)", since_spec)
    if since_spec and since_spec != "last" and not bridge:
        raise ValueError("since must be 'last' or 'bridge -N'")

    c = _s.resolve(chat_id, source, project)
    with contextlib.suppress(Exception):
        if c is not None:
            import task_import; task_import.sync_chat(c)
    if threads.is_chat_excluded(c, base_dir=_s.SUBWAY_DIR):
        raise ValueError(f"Chat {chat_id} is excluded by app/project exclusion rules")
    c["mode"] = mode
    info = _s.chat_segments_info(c, segment)
    data, seg_label, total_segments = info[0], info[1], info[2]
    note = getattr(info, "note", None)
    last_tool = _s._last_tool_line(data) if mode == "recent" else ""
    ex = _s.to_exchanges(data)
    explicit_start = start is not None
    start_idx = max(0, int(start or 0))
    anchor_info = None

    if anchor_text:
        a_low = anchor_text.strip().lower()
        found_idx = None
        for i, e in enumerate(ex):
            corpus = " ".join([e["user"]] + e["assistant"] + e["thoughts"] + e["tools"])
            if a_low in corpus.lower():
                found_idx = i
                break
        if found_idx is not None:
            start_idx = found_idx
            explicit_start = True
            anchor_info = f"Boarding at quote '{anchor_text}' (station [{found_idx}])"
        else:
            anchor_info = f"Quote '{anchor_text}' not found; using default turn range."

    target_id = c["id"]
    my_id = _s._self_id()
    advance = False

    seg_notice = f"Segment {seg_label} of {total_segments}"
    if note:
        seg_notice += f" ({note})"

    if since_spec:
        cps = _s.get_checkpoints(my_id, target_id)
        if not cps:
            shown = min(max(1, int(turns)), len(ex))
            skipped = len(ex) - shown
            anchor_info = f"First transit between these two windows: showing the latest {shown} of {len(ex)} stations."
            if skipped and mode != "full":
                anchor_info += f" Stations 0-{skipped - 1} were not delivered; read them with start=0."
            advance = True
        else:
            offset = int(bridge.group(1)) if bridge else 1
            last_cp = cps[max(0, len(cps) - max(1, offset))]
            start_idx = min(int(last_cp.get(target_id, 0)), len(ex))
            explicit_start = True
            advance = not bridge  # A look back through history must not rewind the live position.
            anchor_info = f"Transit delta since watermark ({_s.fmt_ts(last_cp.get('ts'))}); boarding at station [{start_idx}]"
            if start_idx >= len(ex):
                result = (f"# Subway: {c['source'].upper()} `{target_id}`\n"
                          f"Segment: {seg_notice}\n"
                          f"No new stations since your last transit ({len(ex)} stations, watermark {_s.fmt_ts(last_cp.get('ts'))}).")
                return f"{result}\n{last_tool}" if last_tool else result

    anchor_info = f"[{seg_notice}] {anchor_info}" if anchor_info else f"[{seg_notice}]"

    delivery: Dict[str, Any] = {}
    text = _s.render_chat(c, data, mode, int(turns), start_idx, int(max_chars),
                       include_thoughts, include_tools, anchor_info,
                       explicit_start=explicit_start, delivery=delivery)
    if last_tool:
        text = f"{text}\n\n{last_tool}"

    # The watermark only moves on since='last' reads, and only as far as what was really delivered.
    last = delivery.get("last")
    if advance and last is not None:
        _s.record_checkpoint(my_id, target_id, 0, int(last) + 1)
    return text


def _emit_split_manifest(thread_id, era_from, era_to, action, highlights=None, summary="") -> None:
    """Best-effort manifest entry for a compaction-split transition; never raises."""
    try:
        from manifest.envelope import make_envelope
        from manifest.state import update_state
        from manifest.store import append_event

        tid = str(thread_id or "main")
        base = getattr(_s, "SUBWAY_DIR", None)
        block = {
            "type": "split",
            "era_from": int(era_from),
            "era_to": int(era_to),
            "action": str(action),
            "highlights": list(highlights or []),
            "summary": str(summary or "")[:500],
        }
        ev = make_envelope(
            thread=tid,
            provider="subway",
            origin="subway",
            role="subway",
            block=block,
            actor={"kind": "station", "id": tid, "verified": True},
        )
        ev = append_event(tid, ev, base_dir=base)
        update_state(tid, ev, base_dir=base)
    except Exception:
        pass


def _split_manifest_era(thread_id) -> int:
    """Current manifest era for a thread; 0 when state is missing or corrupt."""
    try:
        from manifest.state import load_state
        return int(load_state(str(thread_id or "main"), base_dir=getattr(_s, "SUBWAY_DIR", None)).get("era", 0))
    except Exception:
        return 0


def t_split_compaction(chat_id: str, action: str = "status", track: str = "main", ids=None) -> str:
    """R17 split view & selection: 'status' shows saved plan, 'plan' proposes (never spawns), 'spin'/'park' act on chosen highlight ids."""
    import json as _json
    import time as _time
    from usage import compaction as _c
    action = (action or "status").strip().lower()
    if action not in ("status", "plan", "spin", "park", "continue"):
        return "Error: action must be 'status', 'plan', 'spin', 'park' or 'continue'."
    plan_highlights = []
    plan_thread_id = ""
    try:
        if action == "plan":
            data = _c.plan_compaction_split(chat_id, track=track)
            plan_highlights = [h for h in (data.get("highlights") or []) if isinstance(h, dict)] if isinstance(data, dict) else []
            plan_thread_id = str(data.get("thread_id") or "") if isinstance(data, dict) else ""
        elif action == "status":
            data = _c._load_split_plan(chat_id) or {"status": "none"}
        else:
            if not isinstance(ids, (list, tuple)) or not ids or any(not isinstance(i, str) or not i.strip() for i in ids):
                return "Error: ids must be a non-empty list of highlight ids."
            plan = _c._load_split_plan(chat_id) or {}
            plan_thread_id = str(plan.get("thread_id") or "")
            plan_highlights = [h for h in (plan.get("highlights") or []) if isinstance(h, dict)]
            known = {h.get("id") for h in plan_highlights}
            unknown = [i for i in ids if i not in known]
            if unknown:
                return f"Error: unknown highlight id(s): {', '.join(unknown)}"
            if action in ("spin", "continue"):
                res = _c.execute_compaction_split(chat_id, choose=list(ids), track=track,
                                                  continue_ids=list(ids) if action == "continue" else None)
                # The result rides on the saved plan so a caller can redraw every topic's state.
                data = {**(_c._load_split_plan(chat_id) or {}), **res}
            else:
                id_set = set(ids)
                for h in plan_highlights:
                    if h.get("id") in id_set:
                        h["status"] = "parked"
                        h["disposition"] = "user"
                plan["compact_index_markdown"] = _c._render_compact_index(plan)
                plan["updated_at"] = _time.time()
                _c._save_split_plan(str(plan.get("thread_id") or chat_id), plan)
                data = plan
    except Exception as e:
        return f"Error: {e}"

    # Split manifest entries are best effort: they must never change the tool result.
    try:
        tid = str(plan_thread_id or (data.get("thread_id") if isinstance(data, dict) else None) or chat_id)
        era = _split_manifest_era(tid)
        emit_action = {"plan": "proposed", "spin": "spun", "park": "parked", "continue": "spun"}.get(action)
        id_set = set(str(i) for i in ids) if isinstance(ids, (list, tuple)) else set()
        highlights = ([h for h in plan_highlights if h.get("id") in id_set]
                      if action in ("spin", "park", "continue") else plan_highlights)
        summary = str((data.get("compact_index_markdown") or data.get("index") or "") if isinstance(data, dict) else "")
        if emit_action:
            _emit_split_manifest(thread_id=tid, era_from=era, era_to=era, action=emit_action,
                                 highlights=highlights, summary=summary)
        if action in ("spin", "continue") and isinstance(data, dict) and data.get("status") == "executed" and (data.get("spun") or data.get("continued")):
            _emit_split_manifest(thread_id=tid, era_from=era, era_to=era + 1, action="compacted",
                                 highlights=highlights, summary=summary)
    except Exception:
        pass
    return _json.dumps(data, default=str, indent=1)


def _chat_exchanges(chat_id: str, source: str) -> tuple:
    """Resolve a chat (honouring exclusions) and return (chat dict, exchanges)."""
    c = _s.resolve(chat_id, source, "")
    if threads.is_chat_excluded(c, base_dir=_s.SUBWAY_DIR):
        raise ValueError(f"Chat {chat_id} is excluded by app/project exclusion rules")
    info = _s.chat_segments_info(c, "all")
    return c, _s.to_exchanges(info[0])


_HUD_TAIL = 8 << 20
_HUD_TAIL_MAX = 64 << 20


def _chat_exchanges_tail(chat_id: str, source: str, want: int) -> tuple:
    """Like _chat_exchanges, but a Claude transcript is read from its tail only (8 MB, x4 up to 64 MB
    until `want` exchanges are found). Returns (chat, exchanges, partial)."""
    c = _s.resolve(chat_id, source, "")
    if threads.is_chat_excluded(c, base_dir=_s.SUBWAY_DIR):
        raise ValueError(f"Chat {chat_id} is excluded by app/project exclusion rules")
    path = str(c.get("path") or "")
    try:
        size = os.path.getsize(path) if (c.get("source") or "").lower() == "claude" and path else 0
    except OSError:
        size = 0
    tb = _HUD_TAIL if size > _HUD_TAIL else None
    while True:
        info = _s.chat_segments_info(c, "all", tail_bytes=tb) if tb else _s.chat_segments_info(c, "all")
        ex = _s.to_exchanges(info[0])
        if not tb or len(ex) > want or tb >= _HUD_TAIL_MAX or tb * 4 >= size:
            break
        tb *= 4
    if tb and tb < size and len(ex) <= want:
        info = _s.chat_segments_info(c, "all", tail_bytes=_HUD_TAIL_MAX) if size > _HUD_TAIL_MAX else _s.chat_segments_info(c, "all")
        ex = _s.to_exchanges(info[0])
        tb = _HUD_TAIL_MAX if size > _HUD_TAIL_MAX else None
    return c, ex, bool(tb and tb < size)


def turn_id(role: str, ts: Any, text: str) -> str:
    """Stable id for one panel row, used by revert/fork."""
    return hashlib.sha1(f"{role}|{ts}|{(text or '')[:200]}".encode()).hexdigest()[:12]


def _norm_ts_seconds(v: Any) -> float:
    """Normalise a timestamp to seconds; ms values (>1e12) are scaled down."""
    try:
        t = float(v)
    except (TypeError, ValueError):
        return 0.0
    if t != t or t in (float("inf"), float("-inf")):  # NaN / inf
        return 0.0
    if t > 1e12:
        t /= 1000.0
    return t


def _norm_ws(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def resolve_turn(rows: List[Dict[str, Any]], at: Any) -> Optional[str]:
    """Match a manifest `at` hint (role/ts/text[/seq]) to a chat row `tid`.

    Same role; whitespace-normalised text where one side is a prefix of the other
    (compare first 200 chars; Claude can join several assistant blocks into one row).
    Among text matches pick the row whose ts is nearest `at.ts` (ts in seconds or ms;
    values >1e12 are treated as ms). Fallback when no text matches: the last row of
    that role with ts <= at.ts (+2s slack). Returns None when `at` is not a dict or
    there are no rows.
    """
    if not isinstance(at, dict):
        return None
    cands = [r for r in (rows or []) if isinstance(r, dict) and r.get("tid")]
    if not cands:
        return None
    role = "user" if str(at.get("role") or "").strip().lower() == "user" else "assistant"
    same = [r for r in cands if str(r.get("role") or "").strip().lower() == role]
    if not same:
        return None
    at_ts = _norm_ts_seconds(at.get("ts"))
    at_text = _norm_ws(at.get("text"))[:200]

    def _text_match(r: Dict[str, Any]) -> bool:
        rt = _norm_ws(r.get("text"))[:200]
        if not at_text or not rt:
            return False
        return rt.startswith(at_text) or at_text.startswith(rt)

    matches = [r for r in same if _text_match(r)]
    if matches:
        best = min(enumerate(matches), key=lambda p: (abs(_norm_ts_seconds(p[1].get("ts")) - at_ts), p[0]))
        return str(best[1].get("tid"))

    threshold = at_ts + 2.0
    eligible = [(i, r) for i, r in enumerate(same) if _norm_ts_seconds(r.get("ts")) <= threshold]
    if eligible:
        best = max(eligible, key=lambda p: (_norm_ts_seconds(p[1].get("ts")), p[0]))
        return str(best[1].get("tid"))
    return None


def _thread_for_conversation(chat_id: str) -> Optional[str]:
    """Return the thread_ registry key whose worker's conversation matches chat_id."""
    cid = str(chat_id or "").strip()
    if not cid or cid.startswith("thread_"):
        return None
    try:
        from threads import spawn as spawn_thread
        reg = spawn_thread.registry() or {}
    except Exception:
        return None
    if not isinstance(reg, dict):
        return None
    for tid, ent in reg.items():
        if not isinstance(ent, dict):
            continue
        wid = str(ent.get("worker_id") or "")
        rec = _s._load_worker(wid) if wid else None
        if not isinstance(rec, dict):
            continue
        if not (rec.get("spawned_thread") or rec.get("thread_kind") or ent.get("kind")):
            continue
        if str(rec.get("conversation") or "").strip() == cid:
            return str(tid)
    return None


def _spawned_thread_turns(chat_id: str, turns: int, max_chars: int, follow: bool = True) -> Optional[dict]:
    """Render a spawned thread tab (thread_<6hex>) as a worker transcript."""
    if not str(chat_id).startswith("thread_"):
        return None
    try:
        from threads import spawn as spawn_thread
        reg = spawn_thread.registry()
    except Exception:
        return None
    entry = reg.get(chat_id)
    if not isinstance(entry, dict):
        return None
    worker_id = str(entry.get("worker_id") or "")
    rec = _s._load_worker(worker_id) if worker_id else None
    if not isinstance(rec, dict):
        rec = {}
    conversation = str(rec.get("conversation") or "").strip()
    if conversation and follow:
        return {"_redirect": conversation}

    limit = max(1, int(turns))
    limit_chars = max(0, int(max_chars))

    def _ts(v: Any) -> Optional[float]:
        if isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > 0:
            return float(v)
        if isinstance(v, str) and v:
            try:
                from transplant.ir import norm_ts
                n = norm_ts(v)
                if isinstance(n, (int, float)) and float(n) > 0:
                    return float(n)
            except Exception:
                pass
        return None

    created = _ts(rec.get("created_at"))
    completed = _ts(rec.get("completed_at"))
    log_file = str(rec.get("log_file") or (os.path.join(_s.WORKERS_DIR, f"{worker_id}.log") if worker_id else ""))
    mtime = None
    if log_file and os.path.exists(log_file):
        try:
            mtime = float(os.path.getmtime(log_file))
        except OSError:
            mtime = None
    now = float(__import__("time").time())
    first_ts = created or mtime or completed or now
    last_ts = completed or mtime or created or now
    mid_ts = mtime or created or completed or now

    out: List[Dict[str, Any]] = []
    prompt = str(rec.get("prompt") or "").strip()
    if prompt:
        out.append({"role": "user", "text": prompt[:limit_chars], "ts": first_ts, "tid": turn_id("user", first_ts, prompt)})

    # Condense worker log: skip [cap], collapse [tool]/[denied or failed] to 160 chars,
    # group consecutive kept lines into assistant turns.
    lines: List[str] = []
    if log_file and os.path.exists(log_file):
        try:
            with open(log_file, "rb") as f:  # Tail only: the HUD refreshes this often, logs grow to MBs.
                f.seek(max(0, os.path.getsize(log_file) - 262144))
                lines = f.read().decode("utf-8", "replace").splitlines()
        except OSError:
            lines = []
    group: List[str] = []
    for raw in lines:
        line = str(raw)
        if line.startswith("[cap]"):
            if group:
                text = "\n".join(group).strip()
                if text:
                    out.append({"role": "assistant", "text": text[:limit_chars], "ts": mid_ts, "tid": turn_id("assistant", mid_ts, text)})
                group = []
            continue
        if line.startswith("[tool]") or line.startswith("[denied or failed]"):
            line = line[:160]
        group.append(line)
    if group:
        text = "\n".join(group).strip()
        if text:
            out.append({"role": "assistant", "text": text[:limit_chars], "ts": mid_ts, "tid": turn_id("assistant", mid_ts, text)})

    report = str(rec.get("report") or "").strip()
    if report:
        out.append({"role": "assistant", "text": report[:limit_chars], "ts": last_ts, "tid": turn_id("assistant", last_ts, report)})

    out = out[-limit:]
    # Never emit 0 timestamps.
    for r in out:
        ts = r.get("ts")
        if not isinstance(ts, (int, float)) or isinstance(ts, bool) or float(ts) <= 0:
            r["ts"] = now

    title = str(entry.get("name") or rec.get("role") or rec.get("label") or chat_id)
    status = str(rec.get("status") or entry.get("status") or "")
    return {
        "id": chat_id,
        "source": str(entry.get("provider") or rec.get("provider") or "thread"),
        "title": title,
        "turns": out,
        "total": len(out),
        "more": False,
        "_thread_status": status,
    }


def chat_turns(chat_id: str, source: str = "all", turns: int = 20, max_chars: int = 4000, _pre: Optional[tuple] = None, apply_cut: bool = True) -> dict:
    """Recent user/assistant turns for the HUD: user text plus the assistant's final text only.
    Huge Claude transcripts are read from the tail; `more` says older turns exist beyond what was read."""
    limit = max(1, int(turns))
    st = _spawned_thread_turns(chat_id, limit, max_chars)
    if isinstance(st, dict):
        if "_redirect" in st:
            r = chat_turns(str(st["_redirect"]), source=source, turns=turns, max_chars=max_chars, _pre=None, apply_cut=apply_cut)
            if r.get("turns"):
                return r
            st = _spawned_thread_turns(chat_id, limit, max_chars, follow=False) or {}
        if st:
            st.pop("_thread_status", None)
            return st
    c, ex, partial = _pre if _pre is not None else _chat_exchanges_tail(chat_id, source, limit)
    if not ex and _pre is None:
        tk = _thread_for_conversation(c.get("id", chat_id)) or _thread_for_conversation(chat_id)
        if tk:
            st = _spawned_thread_turns(tk, limit, max_chars, follow=False)
            if isinstance(st, dict) and st:
                st.pop("_thread_status", None)
                st["id"] = c.get("id", chat_id)
                return st
    limit_chars = max(0, int(max_chars))
    out: List[Dict[str, Any]] = []
    for e in ex[-limit:]:
        ts = e.get("ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            ts = float(ts)
        elif isinstance(ts, str) and ts:
            # Claude transcripts carry ISO timestamps; without them a moved conversation sorts these turns first.
            try:
                from transplant.ir import norm_ts
                ts = norm_ts(ts)
            except Exception:
                ts = None
        else:
            ts = None
        user_text = str(e.get("user") or "").strip()
        user_images = [str(p).strip() for p in (e.get("images") or []) if isinstance(p, str) and str(p).strip()]
        if user_text or user_images:
            row: Dict[str, Any] = {"role": "user", "text": user_text[:limit_chars], "ts": ts, "tid": turn_id("user", ts, user_text)}
            if user_images:
                row["images"] = user_images
            out.append(row)
        asst = e.get("assistant") or []
        # Each break marks a reply that ended before a hook/Subway event started the next one.
        for b in sorted(set(e.get("breaks") or [])):
            if 0 < b < len(asst) and str(asst[b - 1]).strip():
                out.append({"role": "assistant", "text": str(asst[b - 1])[:limit_chars], "ts": ts, "tid": turn_id("assistant", ts, str(asst[b - 1]))})
        final = str(asst[-1]) if asst else ""
        if final.strip():
            out.append({"role": "assistant", "text": final[:limit_chars], "ts": ts, "tid": turn_id("assistant", ts, final), **({"event": True} if e.get("breaks") else {})})
    extra: Dict[str, Any] = {}
    try:
        from transplant import engine as _eng
        cut = _eng.cut_for(c.get("id", chat_id)) if apply_cut else None
    except Exception:
        cut = None
    if cut and cut.get("hidden"):
        # Rows reverted by an earlier cut that was already continued stay hidden.
        hidden = set(cut["hidden"])
        kept = [r for r in out if r["tid"] not in hidden]
        if len(kept) != len(out):
            extra = {"reverted": len(out) - len(kept), "cut": cut.get("tid"), "cut_sent": True}
        out = kept
    if cut and cut.get("sent"):
        pass
    elif cut:
        tids = [r["tid"] for r in out]
        if cut.get("tid") in tids:
            keep = tids.index(cut["tid"]) + 1
            extra = {"reverted": len(out) - keep, "cut": cut["tid"], "cut_sent": False}
            out = out[:keep]
        else:
            extra.update({"cut_unresolved": True})
    return {
        "id": c.get("id", chat_id),
        "source": c.get("source", source),
        "title": str(c.get("title") or ""),
        "turns": out,
        "total": len(ex),
        "more": bool(partial or len(ex) > limit),
        **extra,
    }


def _tool_line(t: Any) -> str:
    """One short line describing a tool step: 'Name: arg' (<=120 chars)."""
    if isinstance(t, dict):
        name = str(t.get("name") or t.get("tool") or "tool")
        inp = t.get("input") if isinstance(t.get("input"), dict) else {}
        arg = ""
        for k in ("command", "file_path", "path", "pattern", "url", "query", "description"):
            v = inp.get(k) or t.get(k)
            if v:
                arg = str(v)
                break
        s = f"{name}: {arg}" if arg else name
    else:
        s = str(t)
    return " ".join(s.split())[:120]


def chat_live(chat_id: str, source: str = "all", turns: int = 8, max_chars: int = 6000) -> dict:
    """chat_turns plus the in-progress tail: what the agent is doing right now."""
    limit = max(1, int(turns))
    st = _spawned_thread_turns(chat_id, limit, max_chars)
    if isinstance(st, dict):
        if "_redirect" in st:
            r = chat_live(str(st["_redirect"]), source=source, turns=turns, max_chars=max_chars)
            if r.get("turns"):
                return r
            st = _spawned_thread_turns(chat_id, limit, max_chars, follow=False) or {}
        if st:
            status = str(st.pop("_thread_status", "") or "")
            st["live"] = {
                "working": status in ("running", "starting", "pending", "approved"),
                "activity": [],
                "text": "",
                "user": "",
            }
            st["path"] = ""
            return st
    pre = _chat_exchanges_tail(chat_id, source, limit)
    if not pre[1]:
        c_res = pre[0] if isinstance(pre[0], dict) else {}
        tk = _thread_for_conversation(c_res.get("id", chat_id)) or _thread_for_conversation(chat_id)
        if tk:
            st = _spawned_thread_turns(tk, limit, max_chars, follow=False)
            if isinstance(st, dict) and st:
                status = str(st.pop("_thread_status", "") or "")
                st["id"] = c_res.get("id", chat_id)
                st["live"] = {
                    "working": status in ("running", "starting", "pending", "approved"),
                    "activity": [],
                    "text": "",
                    "user": "",
                }
                st["path"] = str(c_res.get("path") or "")
                return st
    out = chat_turns(chat_id, source, turns=turns, max_chars=max_chars, _pre=pre)
    c, ex = pre[0], pre[1]
    last = ex[-1] if ex else {}
    user = str(last.get("user") or "").strip()
    assistant = [str(a) for a in (last.get("assistant") or [])]
    tools = list(last.get("tools") or [])
    limit_chars = max(0, int(max_chars))
    latest = next((a for a in reversed(assistant) if a.strip()), "")
    out["live"] = {
        "working": bool(user) and not any(a.strip() for a in assistant),
        "activity": [_tool_line(t) for t in tools[-5:]],
        "text": latest[-limit_chars:] if limit_chars else "",
        "user": user[:300],
    }
    out["path"] = str(c.get("path") or "")
    return out
