"""Shared chat-send path: used by the HUD POST /api/chat route and the
server-side mail queue (postmail), so queued messages get the same
attachment/cut/swap handling as direct sends."""
from __future__ import annotations

import contextlib
import os
import sys
from typing import Any, Dict, Tuple

import server as _s

try:
    from hud_server import attachments
except Exception:
    import attachments


def _canonical_chat_id(chat_id: str) -> str:
    """Resolve a spawned thread_<hex> ID to its native conversation ID when available."""
    cid = str(chat_id or "").strip()
    if not cid.startswith("thread_"):
        return cid
    try:
        from threads import spawn as spawn_thread
        reg = spawn_thread.registry() or {}
        ent = reg.get(cid)
        if ent is None:
            low = cid.lower()
            for k, v in reg.items():
                if str(k).lower() == low:
                    ent = v
                    break
        if isinstance(ent, dict):
            conv = str(ent.get("conversation") or "").strip()
            if conv:
                return conv
            wids = list(reversed(list(ent.get("runs") or [])))
            if ent.get("worker_id"):
                wids.append(ent.get("worker_id"))
            for wid in wids:
                ws = str(wid or "").strip()
                if not ws:
                    continue
                meta = _s._load_worker(ws) or {}
                conv = str(meta.get("conversation") or "").strip()
                if conv:
                    return conv
        elif ent:
            meta = _s._load_worker(str(ent).strip()) or {}
            conv = str(meta.get("conversation") or "").strip()
            if conv:
                return conv
    except Exception:
        pass
    return cid



def manifest_thread(chat_id: str) -> str:
    """The manifest thread a HUD send is logged in: the conversation root when the
    chat is one segment of a swapped conversation, else the chat itself. The send's
    user turn and its delivery receipt must land in the same thread."""
    try:
        from transplant import engine as _eng
        root, _rec = _eng.conversation_for(chat_id)
        if root:
            return str(root)
    except Exception:
        pass
    return chat_id

def send(payload: dict) -> Tuple[int, Dict[str, Any]]:
    """Send a message into a chat exactly as POST /api/chat does.

    Returns (http_status, json_body) exactly as the route responds today.
    The scope check (pairing full-access) stays in the route, not here.
    """
    chat_id = _canonical_chat_id(str(payload.get("chat_id") or "").strip())
    raw_text = str(payload.get("text") or payload.get("message") or "").strip()
    text = str(payload.get("text") or "").strip()
    client_key = str(payload.get("_client_key") or "").strip()
    source = str(payload.get("source") or "").strip().lower()
    model = str(payload.get("model") or "").strip()
    effort = str(payload.get("effort") or "").strip()
    provider = str(payload.get("provider") or "").strip().lower()
    atts_in = payload.get("attachments")
    if atts_in is not None and not isinstance(atts_in, list):
        return 400, {"error": "attachments must be a list of file paths"}
    att_paths = [str(p) for p in (atts_in or []) if str(p or "").strip()]
    valid_atts, att_err = attachments.validate(att_paths or None)
    if att_err:
        return 400, {"error": att_err}
    if valid_atts:
        text += attachments.section(valid_atts)
    for key in ("skills", "needs", "code"):
        val = payload.get(key)
        if val is None:
            continue
        if not isinstance(val, list):
            return 400, {"error": f"{key} must be a list of strings"}
        for item in val:
            if not isinstance(item, str) or not item.strip():
                return 400, {"error": f"{key} must be a list of strings"}
    skills_in = [s.strip() for s in (payload.get("skills") or []) if isinstance(s, str) and s.strip()][:20]
    if skills_in:
        text += f"\n\n[Skills attached: {', '.join(skills_in)} — load each with borrow_skill(name)]"
    needs_in = [n.strip() for n in (payload.get("needs") or []) if isinstance(n, str) and n.strip()][:20]
    if needs_in:
        text += f"\n\n[MCP servers: {', '.join(needs_in)} — call them through hub_tools(server) / hub_call(server, tool, args)]"
    code_in = [c.strip() for c in (payload.get("code") or []) if isinstance(c, str) and c.strip()][:20]
    if code_in:
        cwd = payload.get("project_dir") or ""
        if not cwd:  # the chat's own project, not the HUD's cwd
            with contextlib.suppress(Exception):
                import server as _srv
                cwd = (_srv.resolve(chat_id, strict=False) or {}).get("_project_path") or ""
        cwd = cwd or os.getcwd()
        try:
            from worker_supervision import code_items
            extract_fn = code_items._extract_code_item
        except Exception:
            extract_fn = None
        total_code_chars = 0
        for item in code_in:
            res = None
            if extract_fn is not None:
                try:
                    res = extract_fn(item, cwd)
                except Exception:
                    res = None
            if not res:
                text += f"\n\n[Code packet not found: {item}]"
            else:
                code_text = res[3]
                remaining = max(0, 20000 - total_code_chars)
                chunk = code_text[:remaining]
                total_code_chars += len(chunk)
                text += f"\n\n[Code packet {res[0]}:{res[1]}-{res[2]}]\n```\n{chunk}\n```"
    apps_in = payload.get("apps")
    if isinstance(apps_in, list) and apps_in:
        labels = [
            f"{a.get('name') or a.get('id')} ({a.get('station') or 'here'})" if isinstance(a, dict) else str(a)
            for a in apps_in if a
        ]
        if labels:
            text += "\n\n[Attached apps: " + ", ".join(labels) + " — use Subway MCP tool app_action]"
    if not chat_id or not text:
        return 400, {"error": "chat_id and text are required"}
    from providers import lines as provider_lines
    # Tests patch fastmail_lines.send_to_chat; honour that patched function.
    send_to_chat = provider_lines.send_to_chat
    if "fastmail_lines" in sys.modules:
        _patched = getattr(sys.modules["fastmail_lines"], "send_to_chat", None)
        if _patched is not None and _patched is not provider_lines.send_to_chat:
            send_to_chat = _patched
    notice = ""
    try:
        from transplant import engine as _eng
        cut = _eng.cut_for(chat_id)
        if cut and not cut.get("sent"):
            import chat.swap as _cs
            native_c = None
            try:
                native_c = _s.resolve(chat_id, strict=True, source=source) if source else _s.resolve(chat_id, strict=True)
            except TypeError:
                native_c = _s.resolve(chat_id, strict=True)
            except Exception:
                native_c = None
            native_src = str((native_c or {}).get("source") or source or "").lower()
            # Threads and provider swaps keep the notice: only a plain send can
            # continue the provider's own session at the reverted turn.
            plain = not chat_id.startswith("thread_") and not (bool(payload.get("swap")) and provider)
            if not (plain and _cs.native_revert_available(native_c, chat_id, native_src)):
                notice = _eng.take_cut_notice(chat_id)
    except Exception:
        notice = ""
    if notice:
        text = notice + "\n\n" + text
    if client_key and chat_id and (raw_text or valid_atts):
        # Write the optimistic user turn (and any attachments) before launching the
        # provider so its seq precedes any streamed assistant events emitted by stream_tee/LiveWriter.
        try:
            import time as _time
            from manifest import store as _manifest_store
            _mthread = manifest_thread(chat_id)
            _now_ts = _time.time()
            _base_dir = getattr(_s, "SUBWAY_DIR", None)
            if raw_text:
                _manifest_store.append_event(_mthread, {
                    "thread": _mthread,
                    "id": "hud-" + client_key,
                    "origin": "hud",
                    "client_id": client_key,
                    "awaiting_transcript": True,
                    "provider": provider or source,
                    "model": model,
                    "type": "message",
                    "kind": "message",
                    "role": "user",
                    "ts": _now_ts,
                    "block": {"type": "text", "text": raw_text},
                }, base_dir=_base_dir)
            if valid_atts:
                from manifest import attach_section as _attach_section
                for _idx, _att_path in enumerate(valid_atts):
                    _blk = _attach_section.block(_att_path, _mthread)
                    _manifest_store.append_event(_mthread, {
                        "thread": _mthread,
                        "id": f"hud-{client_key}:att:{_idx}",
                        "origin": "hud",
                        "client_id": client_key,
                        "awaiting_transcript": True,
                        "provider": provider or source,
                        "model": model,
                        "type": "attachment",
                        "kind": "attachment",
                        "role": "user",
                        "ts": _now_ts,
                        "block": _blk,
                    }, base_dir=_base_dir)
            try:
                from manifest.live import LiveWriter
                LiveWriter(thread=_mthread, provider=provider or source).commit([])
            except Exception:
                pass
        except Exception:
            pass
    if chat_id.startswith("thread_") and not bool(payload.get("swap")):
        from threads import spawn as spawn_thread
        detail = str(spawn_thread.t_thread_send(chat_id, text) or "")
        if detail.startswith("Error:"):
            status = 409 if "closed" in detail.lower() else 502
            return status, {"error": detail}
        _s.mark_hud_cache_stale()
        return 200, {
            "ok": True,
            "delivered": True,
            "method": "thread_send",
            "chat_id": chat_id,
            "detail": detail,
        }
    if bool(payload.get("swap")) and provider:
        from chat import swap as conversation_swap
        res = conversation_swap.swap(chat_id, provider, text=text, model=model, effort=effort)
    else:
        res = send_to_chat(
            chat_id, text, source=source, model=model, effort=effort, target_provider=provider,
            swap=False,
        )
    if not isinstance(res, dict):
        res = {"delivered": False, "detail": str(res)}
    if not res.get("delivered") and not res.get("ok"):
        status = 409 if res.get("method") == "unsupported" else 502
        return status, {"error": str(res.get("detail") or "not delivered")}
    _s.mark_hud_cache_stale()
    return 200, res
