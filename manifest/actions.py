"""Manifest Phase 7 Actions (7.1-7.10).

Provides high-level actions for manifest event stream and thread lifecycle:
- action_send (Task 7.1)
- action_fork (Tasks 7.2, 7.3, 7.4)
- action_revert (Task 7.5)
- action_swap (Task 7.6)
- action_spin (Task 7.7)
- action_queue (Task 7.8)
- action_mail (Task 7.9)
- action_stack (Task 7.10)
- dispatch_action
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Callable, Mapping

from manifest.envelope import ManifestEvent, generate_event_id
from manifest.state import load_state, save_state, update_state
from manifest.store import append_event, thread_lock


def action_send(
    payload: Mapping[str, Any],
    *,
    base_dir: str | None = None,
    dispatcher: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute send action (Task 7.1).

    Required: thread (non-empty str), text (str, or non-empty attachments list).
    Optional: provider, model, effort, attachments, skills, code, apps, swap.
    """
    if not isinstance(payload, Mapping):
        return {"ok": False, "error": "payload must be a mapping", "status": 400}

    thread = payload.get("thread")
    if not isinstance(thread, str) or not thread.strip():
        return {"ok": False, "error": "thread must be a non-empty string", "status": 400}
    thread = thread.strip()

    text = payload.get("text")
    attachments = payload.get("attachments")

    has_text = isinstance(text, str) and bool(text.strip())
    has_attachments = isinstance(attachments, list) and len(attachments) > 0

    if not has_text and not has_attachments:
        return {
            "ok": False,
            "error": "text must be a non-empty string or non-empty attachments list must be provided",
            "status": 400,
        }

    provider = payload.get("provider") or "subway"
    model = payload.get("model", "")
    effort = payload.get("effort", "")
    skills = payload.get("skills")
    code = payload.get("code")
    apps = payload.get("apps")
    swap = payload.get("swap")

    block: dict[str, Any] = {
        "type": "text",
        "text": text if isinstance(text, str) else "",
    }
    if attachments is not None:
        block["attachments"] = attachments

    meta: dict[str, Any] = {}
    if effort:
        meta["effort"] = effort
    if skills is not None:
        meta["skills"] = skills
    if code is not None:
        meta["code"] = code
    if apps is not None:
        meta["apps"] = apps
    if swap is not None:
        meta["swap"] = swap
    if attachments is not None:
        meta["attachments"] = attachments

    ev = ManifestEvent(
        id=generate_event_id("ev"),
        thread=thread,
        provider=str(provider),
        model=str(model),
        origin="subway",
        role="user",
        ts=time.time(),
        block=block,
        meta=meta if meta else None,
    )

    ev = append_event(thread, ev, base_dir=base_dir)
    update_state(thread, ev, base_dir=base_dir)

    delivery: Any = None
    if dispatcher is not None and callable(dispatcher):
        try:
            delivery = dispatcher(payload)
        except Exception as exc:
            delivery = {"ok": False, "error": str(exc)}
    elif payload.get("deliver") is True:
        # Lazy dispatch hook if requested without custom dispatcher
        delivery = {"ok": True, "status": "queued"}

    return {
        "ok": True,
        "action": "send",
        "thread": thread,
        "seq": ev.seq,
        "event": ev.to_dict(),
        "delivery": delivery,
    }


def action_fork(
    payload: Mapping[str, Any],
    *,
    base_dir: str | None = None,
    git_checkpoint_fn: Callable[[str, int], str] | None = None,
    fork_dispatcher: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    rewind_fn: Callable[[str, int], Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute fork / rewind action (Tasks 7.2, 7.3, 7.4).

    Required: thread (non-empty str), at_seq (int >= 0), mode in ("fork_chat", "rewind_code", "fork_and_rewind") (default "fork_chat").
    Optional: provider, model, text, child_thread.
    """
    if not isinstance(payload, Mapping):
        return {"ok": False, "error": "payload must be a mapping", "status": 400}

    thread = payload.get("thread")
    if not isinstance(thread, str) or not thread.strip():
        return {"ok": False, "error": "thread must be a non-empty string", "status": 400}
    thread = thread.strip()

    at_seq = payload.get("at_seq")
    if at_seq is None or isinstance(at_seq, bool) or not isinstance(at_seq, int) or at_seq < 0:
        return {"ok": False, "error": "at_seq must be an integer >= 0", "status": 400}

    mode = payload.get("mode", "fork_chat")
    if mode not in ("fork_chat", "rewind_code", "fork_and_rewind"):
        return {
            "ok": False,
            "error": f"mode must be one of 'fork_chat', 'rewind_code', 'fork_and_rewind', got {mode!r}",
            "status": 400,
        }

    provider = str(payload.get("provider", ""))
    model = str(payload.get("model", ""))
    text = payload.get("text", "")

    ckpt: str | None = None
    if mode in ("rewind_code", "fork_and_rewind"):
        if git_checkpoint_fn is not None and callable(git_checkpoint_fn):
            try:
                checkpoint = git_checkpoint_fn(thread, at_seq)
                if isinstance(checkpoint, Mapping):
                    if checkpoint.get("error"):
                        return {"ok": False, "error": str(checkpoint["error"]), "status": 502}
                    checkpoint = checkpoint.get("checkpoint_id") or checkpoint.get("checkpoint")
                if not checkpoint:
                    return {"ok": False, "error": "checkpoint creation failed", "status": 502}
                ckpt = str(checkpoint)
            except Exception as exc:
                return {"ok": False, "error": f"checkpoint creation failed: {exc}", "status": 502}

    fork_result: Mapping[str, Any] | None = None
    child_thread = payload.get("child_thread")
    if mode in ("fork_chat", "fork_and_rewind"):
        if not (isinstance(child_thread, str) and child_thread.strip()):
            child_thread = f"thread_{uuid.uuid4().hex[:8]}"
        else:
            child_thread = child_thread.strip()
        if fork_dispatcher is None or not callable(fork_dispatcher):
            return {"ok": False, "error": "provider fork dispatcher is not configured", "status": 503}
        fork_payload = dict(payload)
        fork_payload["child_thread"] = child_thread
        try:
            dispatched = fork_dispatcher(fork_payload)
        except Exception as exc:
            return {"ok": False, "error": f"provider fork failed: {exc}", "status": 502}
        if not isinstance(dispatched, Mapping) or not dispatched.get("ok"):
            error = dispatched.get("error") if isinstance(dispatched, Mapping) else None
            return {
                "ok": False,
                "error": str(error or "provider fork failed"),
                "status": 502,
                "fork": dict(dispatched) if isinstance(dispatched, Mapping) else None,
            }
        fork_result = dispatched
        child_thread = str(dispatched.get("fork_id") or child_thread)

    rewind_result: Any = None
    if mode in ("rewind_code", "fork_and_rewind"):
        if rewind_fn is None or not callable(rewind_fn):
            return {"ok": False, "error": "code rewind dispatcher is not configured", "status": 503}
        try:
            rewind_result = rewind_fn(thread, at_seq)
        except Exception as exc:
            return {"ok": False, "error": f"code rewind failed: {exc}", "status": 502}
        if rewind_result is False or (
            isinstance(rewind_result, Mapping)
            and (rewind_result.get("ok") is False or rewind_result.get("error"))
        ):
            error = rewind_result.get("error") if isinstance(rewind_result, Mapping) else None
            return {"ok": False, "error": str(error or "code rewind failed"), "status": 502}
        if isinstance(rewind_result, Mapping):
            ckpt = str(
                rewind_result.get("checkpoint_id")
                or rewind_result.get("checkpoint")
                or ckpt
                or ""
            ) or None

    if mode == "rewind_code":
        revert_block: dict[str, Any] = {
            "type": "revert",
            "mode": "rewind_code",
            "at_seq": at_seq,
            "checkpoint": ckpt,
        }
        if text:
            revert_block["text"] = text

        ev = ManifestEvent(
            id=generate_event_id("ev"),
            thread=thread,
            provider=provider,
            model=model,
            origin="subway",
            role="subway",
            ts=time.time(),
            block=revert_block,
        )
        ev = append_event(thread, ev, base_dir=base_dir)
        update_state(thread, ev, base_dir=base_dir)

        return {
            "ok": True,
            "action": "fork",
            "mode": mode,
            "thread": thread,
            "seq": ev.seq,
            "event": ev.to_dict(),
            "checkpoint": ckpt,
        }

    # mode in ("fork_chat", "fork_and_rewind")
    parent_block: dict[str, Any] = {
        "type": "fork_to",
        "to_thread": child_thread,
        "at_seq": at_seq,
        "mode": mode,
    }
    if ckpt is not None:
        parent_block["checkpoint"] = ckpt
    if text:
        parent_block["text"] = text

    parent_ev = ManifestEvent(
        id=generate_event_id("ev"),
        thread=thread,
        provider=provider,
        model=model,
        origin="subway",
        role="subway",
        ts=time.time(),
        block=parent_block,
    )
    parent_ev = append_event(thread, parent_ev, base_dir=base_dir)
    update_state(thread, parent_ev, base_dir=base_dir)

    child_block: dict[str, Any] = {
        "type": "forked_from",
        "from_thread": thread,
        "at_seq": at_seq,
        "mode": mode,
    }
    if ckpt is not None:
        child_block["checkpoint"] = ckpt
    if text:
        child_block["text"] = text

    child_ev = ManifestEvent(
        id=generate_event_id("ev"),
        thread=child_thread,
        provider=provider,
        model=model,
        origin="subway",
        role="subway",
        ts=time.time(),
        block=child_block,
    )
    child_ev = append_event(child_thread, child_ev, base_dir=base_dir)
    update_state(child_thread, child_ev, base_dir=base_dir)

    return {
        "ok": True,
        "action": "fork",
        "mode": mode,
        "thread": thread,
        "child_thread": child_thread,
        "seq": parent_ev.seq,
        "event": parent_ev.to_dict(),
        "child_event": child_ev.to_dict(),
        "checkpoint": ckpt,
        "fork": dict(fork_result) if fork_result is not None else None,
        "rewind": dict(rewind_result) if isinstance(rewind_result, Mapping) else rewind_result,
    }


def action_revert(
    payload: Mapping[str, Any],
    *,
    base_dir: str | None = None,
    rewind_fn: Callable[..., Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute revert / undo action (Task 7.5).

    Required: thread (non-empty str).
    For revert (undo=False): cut_seq (int >= 0).
    For undo (undo=True): clears cut_seq.
    Optional: rewind_code (bool, default False), undo (bool, default False), reason (str).
    """
    if not isinstance(payload, Mapping):
        return {"ok": False, "error": "payload must be a mapping", "status": 400}

    thread = payload.get("thread")
    if not isinstance(thread, str) or not thread.strip():
        return {"ok": False, "error": "thread must be a non-empty string", "status": 400}
    thread = thread.strip()

    undo = bool(payload.get("undo", False))
    rewind_code = bool(payload.get("rewind_code", False))
    reason = str(payload.get("reason", ""))

    cut_seq = payload.get("cut_seq")
    if not undo:
        if cut_seq is None or isinstance(cut_seq, bool) or not isinstance(cut_seq, int) or cut_seq < 0:
            return {"ok": False, "error": "cut_seq must be an integer >= 0 when undo is False", "status": 400}
    else:
        cut_seq = None

    # Update state.json under lock
    with thread_lock(thread, base_dir=base_dir):
        state = load_state(thread, base_dir=base_dir)
        if undo:
            state["cut_seq"] = None
        else:
            state["cut_seq"] = cut_seq
        save_state(thread, state, base_dir=base_dir)

    if rewind_code and rewind_fn is not None and callable(rewind_fn):
        try:
            rewind_fn(thread, cut_seq, undo=undo)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    block: dict[str, Any] = {
        "type": "revert",
        "cut_seq": cut_seq,
        "undone": bool(undo),
        "rewind_code": bool(rewind_code),
        "reason": reason,
    }

    ev = ManifestEvent(
        id=generate_event_id("ev"),
        thread=thread,
        origin="subway",
        role="subway",
        ts=time.time(),
        block=block,
    )
    ev = append_event(thread, ev, base_dir=base_dir)
    update_state(thread, ev, base_dir=base_dir)

    return {
        "ok": True,
        "action": "revert",
        "thread": thread,
        "seq": ev.seq,
        "event": ev.to_dict(),
        "cut_seq": None if undo else cut_seq,
        "undone": bool(undo),
    }


def action_swap(
    payload: Mapping[str, Any],
    *,
    base_dir: str | None = None,
    dispatcher: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute swap action (Task 7.6).

    Required: thread, and to_provider or to_model.
    Invokes dispatcher (or conversation_swap.swap) and appends a handoff ManifestEvent.
    """
    if not isinstance(payload, Mapping):
        return {"ok": False, "error": "payload must be a mapping", "status": 400}

    thread = payload.get("thread")
    if not isinstance(thread, str) or not thread.strip():
        return {"ok": False, "error": "thread must be a non-empty string", "status": 400}
    thread = thread.strip()

    to_provider = payload.get("to_provider")
    to_model = payload.get("to_model")
    has_to_provider = isinstance(to_provider, str) and bool(to_provider.strip())
    has_to_model = isinstance(to_model, str) and bool(to_model.strip())
    if not has_to_provider and not has_to_model:
        return {"ok": False, "error": "to_provider or to_model must be provided", "status": 400}

    delivery: Any = None
    if dispatcher is not None and callable(dispatcher):
        try:
            delivery = dispatcher(payload)
        except Exception as exc:
            delivery = {"ok": False, "error": str(exc)}
    else:
        try:
            from chat.swap import swap as conversation_swap  # type: ignore
            delivery = conversation_swap(payload)
        except Exception as exc:
            delivery = {"ok": False, "error": str(exc)}

    if isinstance(delivery, Mapping):
        from_provider = delivery.get("from_provider", payload.get("from_provider", ""))
        from_model = delivery.get("from_model", payload.get("from_model", ""))
        out_to_provider = delivery.get("to_provider", to_provider or "")
        out_to_model = delivery.get("to_model", to_model or "")
        method = delivery.get("method", payload.get("method", ""))
        segment_id = delivery.get("segment_id", payload.get("segment_id", ""))
        stats = delivery.get("stats", payload.get("stats"))
    else:
        from_provider = payload.get("from_provider", "")
        from_model = payload.get("from_model", "")
        out_to_provider = to_provider or ""
        out_to_model = to_model or ""
        method = payload.get("method", "")
        segment_id = payload.get("segment_id", "")
        stats = payload.get("stats")

    block: dict[str, Any] = {
        "type": "handoff",
        "from_provider": from_provider,
        "from_model": from_model,
        "to_provider": out_to_provider,
        "to_model": out_to_model,
        "method": method,
        "segment_id": segment_id,
        "stats": stats,
    }

    ev = ManifestEvent(
        id=generate_event_id("ev"),
        thread=thread,
        provider=str(out_to_provider or payload.get("provider") or "subway"),
        model=str(out_to_model or payload.get("model") or ""),
        origin="subway",
        role="subway",
        ts=time.time(),
        block=block,
    )
    ev = append_event(thread, ev, base_dir=base_dir)
    update_state(thread, ev, base_dir=base_dir)

    return {
        "ok": True,
        "action": "swap",
        "thread": thread,
        "seq": ev.seq,
        "event": ev.to_dict(),
        "delivery": delivery,
    }


def action_spin(
    payload: Mapping[str, Any],
    *,
    base_dir: str | None = None,
    dispatcher: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute spin action (Task 7.7).

    Required: thread and role/prompt.
    Invokes dispatcher (or spin_worker) and appends a worker ManifestEvent.
    """
    if not isinstance(payload, Mapping):
        return {"ok": False, "error": "payload must be a mapping", "status": 400}

    thread = payload.get("thread")
    if not isinstance(thread, str) or not thread.strip():
        return {"ok": False, "error": "thread must be a non-empty string", "status": 400}
    thread = thread.strip()

    role = payload.get("role")
    prompt = payload.get("prompt")
    has_role = isinstance(role, str) and bool(role.strip())
    has_prompt = isinstance(prompt, str) and bool(prompt.strip())
    if not has_role and not has_prompt:
        return {"ok": False, "error": "role or prompt must be provided", "status": 400}

    delivery: Any = None
    if dispatcher is not None and callable(dispatcher):
        try:
            delivery = dispatcher(payload)
        except Exception as exc:
            delivery = {"ok": False, "error": str(exc)}
    else:
        try:
            from spin_worker import spin_worker  # type: ignore
            delivery = spin_worker(payload)
        except Exception as exc:
            delivery = {"ok": False, "error": str(exc)}

    if isinstance(delivery, Mapping):
        entity_id = delivery.get("entity_id", payload.get("entity_id", ""))
        out_role = delivery.get("role", role or "")
        status = delivery.get("status", "launching")
        out_provider = delivery.get("provider", payload.get("provider", ""))
        out_model = delivery.get("model", payload.get("model", ""))
    else:
        entity_id = payload.get("entity_id", "")
        out_role = role or ""
        status = "launching"
        out_provider = payload.get("provider", "")
        out_model = payload.get("model", "")

    block: dict[str, Any] = {
        "type": "worker",
        "entity_id": entity_id,
        "role": out_role,
        "status": status or "launching",
        "provider": out_provider,
        "model": out_model,
    }

    ev = ManifestEvent(
        id=generate_event_id("ev"),
        thread=thread,
        provider=str(out_provider or "subway"),
        model=str(out_model or ""),
        origin="subway",
        role="subway",
        ts=time.time(),
        block=block,
    )
    ev = append_event(thread, ev, base_dir=base_dir)
    update_state(thread, ev, base_dir=base_dir)

    return {
        "ok": True,
        "action": "spin",
        "thread": thread,
        "seq": ev.seq,
        "event": ev.to_dict(),
        "delivery": delivery,
    }


def action_queue(
    payload: Mapping[str, Any],
    *,
    base_dir: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute queue action (Task 7.8).

    Required: thread, action (queued/edited/cancelled/dispatched), text.
    Appends a queue_item ManifestEvent.
    """
    if not isinstance(payload, Mapping):
        return {"ok": False, "error": "payload must be a mapping", "status": 400}

    thread = payload.get("thread")
    if not isinstance(thread, str) or not thread.strip():
        return {"ok": False, "error": "thread must be a non-empty string", "status": 400}
    thread = thread.strip()

    queue_action = payload.get("action")
    if queue_action not in ("queued", "edited", "cancelled", "dispatched"):
        return {
            "ok": False,
            "error": "action must be one of 'queued', 'edited', 'cancelled', 'dispatched'",
            "status": 400,
        }

    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "error": "text must be a non-empty string", "status": 400}

    block: dict[str, Any] = {
        "type": "queue_item",
        "entity_id": payload.get("entity_id", ""),
        "action": queue_action,
        "text": text,
        "when": payload.get("when"),
        "target_lane": payload.get("target_lane"),
    }

    ev = ManifestEvent(
        id=generate_event_id("ev"),
        thread=thread,
        origin="subway",
        role="subway",
        ts=time.time(),
        block=block,
    )
    ev = append_event(thread, ev, base_dir=base_dir)
    update_state(thread, ev, base_dir=base_dir)

    return {
        "ok": True,
        "action": "queue",
        "thread": thread,
        "seq": ev.seq,
        "event": ev.to_dict(),
    }


def action_mail(
    payload: Mapping[str, Any],
    *,
    base_dir: str | None = None,
    dispatcher: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute mail action (Task 7.9).

    Required: thread, to_chat, text.
    Invokes dispatcher (if provided) and appends a mail ManifestEvent.
    """
    if not isinstance(payload, Mapping):
        return {"ok": False, "error": "payload must be a mapping", "status": 400}

    thread = payload.get("thread")
    if not isinstance(thread, str) or not thread.strip():
        return {"ok": False, "error": "thread must be a non-empty string", "status": 400}
    thread = thread.strip()

    to_chat = payload.get("to_chat")
    if not isinstance(to_chat, str) or not to_chat.strip():
        return {"ok": False, "error": "to_chat must be a non-empty string", "status": 400}

    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "error": "text must be a non-empty string", "status": 400}

    delivery: Any = None
    dispatch_attempted = dispatcher is not None and callable(dispatcher)
    if dispatcher is not None and callable(dispatcher):
        try:
            delivery = dispatcher(payload)
        except Exception as exc:
            delivery = {"ok": False, "error": str(exc)}

    if not dispatch_attempted:
        delivery_state = "queued"
        delivery_reason = "No dispatcher configured"
    elif isinstance(delivery, Mapping) and (
        delivery.get("ok") or delivery.get("delivered")
    ):
        delivery_state = "sent"
        delivery_reason = ""
    else:
        delivery_state = "failed"
        delivery_reason = (
            str(
                delivery.get("error")
                or delivery.get("reason")
                or delivery.get("detail")
                or "Dispatcher did not confirm delivery"
            )
            if isinstance(delivery, Mapping)
            else "Dispatcher did not confirm delivery"
        )

    block: dict[str, Any] = {
        "type": "mail",
        "entity_id": payload.get("entity_id", ""),
        "direction": "outbound",
        "from_chat": payload.get("from_chat", thread),
        "to_chat": to_chat,
        "state": delivery_state,
        "fast": bool(payload.get("fast", False)),
        "text": text,
    }
    if delivery_reason:
        block["reason"] = delivery_reason

    ev = ManifestEvent(
        id=generate_event_id("ev"),
        thread=thread,
        origin="subway",
        role="subway",
        ts=time.time(),
        block=block,
    )
    ev = append_event(thread, ev, base_dir=base_dir)
    update_state(thread, ev, base_dir=base_dir)

    return {
        "ok": True,
        "action": "mail",
        "thread": thread,
        "seq": ev.seq,
        "event": ev.to_dict(),
        "delivery": delivery,
    }


def action_stack(
    payload: Mapping[str, Any],
    *,
    base_dir: str | None = None,
    dispatcher: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute stack action (Task 7.10).

    Required: thread, worker_id, text.
    Invokes dispatcher (if provided) and appends a stack ManifestEvent.
    """
    if not isinstance(payload, Mapping):
        return {"ok": False, "error": "payload must be a mapping", "status": 400}

    thread = payload.get("thread")
    if not isinstance(thread, str) or not thread.strip():
        return {"ok": False, "error": "thread must be a non-empty string", "status": 400}
    thread = thread.strip()

    worker_id = payload.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip():
        return {"ok": False, "error": "worker_id must be a non-empty string", "status": 400}

    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "error": "text must be a non-empty string", "status": 400}

    delivery: Any = None
    if dispatcher is not None and callable(dispatcher):
        try:
            delivery = dispatcher(payload)
        except Exception as exc:
            delivery = {"ok": False, "error": str(exc)}

    block: dict[str, Any] = {
        "type": "stack",
        "entity_id": payload.get("entity_id", ""),
        "worker_id": worker_id,
        "mode": payload.get("mode", ""),
        "text": text,
        "delivered": bool(
            isinstance(delivery, Mapping)
            and (delivery.get("delivered") or delivery.get("ok"))
        ),
    }

    ev = ManifestEvent(
        id=generate_event_id("ev"),
        thread=thread,
        origin="subway",
        role="subway",
        ts=time.time(),
        block=block,
    )
    ev = append_event(thread, ev, base_dir=base_dir)
    update_state(thread, ev, base_dir=base_dir)

    return {
        "ok": True,
        "action": "stack",
        "thread": thread,
        "seq": ev.seq,
        "event": ev.to_dict(),
        "delivery": delivery,
    }


def dispatch_action(
    action: str,
    payload: Mapping[str, Any],
    *,
    base_dir: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Helper to dispatch manifest actions.

    Maps:
      "send" -> action_send
      "fork" -> action_fork
      "rewind" -> action_fork with default mode="rewind_code"
      "fork_and_rewind" -> action_fork with default mode="fork_and_rewind"
      "revert" -> action_revert
      "swap" -> action_swap
      "spin" -> action_spin
      "queue" -> action_queue
      "mail" -> action_mail
      "stack" -> action_stack
    """
    if not isinstance(action, str):
        return {"ok": False, "error": f"action must be a string, got {type(action).__name__}", "status": 400}

    act = action.strip().lower()
    if act == "send":
        return action_send(payload, base_dir=base_dir, **kwargs)
    elif act == "fork":
        return action_fork(payload, base_dir=base_dir, **kwargs)
    elif act == "rewind":
        p = dict(payload) if isinstance(payload, Mapping) else payload
        if isinstance(p, dict) and "mode" not in p:
            p["mode"] = "rewind_code"
        return action_fork(p, base_dir=base_dir, **kwargs)
    elif act == "fork_and_rewind":
        p = dict(payload) if isinstance(payload, Mapping) else payload
        if isinstance(p, dict) and "mode" not in p:
            p["mode"] = "fork_and_rewind"
        return action_fork(p, base_dir=base_dir, **kwargs)
    elif act == "revert":
        return action_revert(payload, base_dir=base_dir, **kwargs)
    elif act == "swap":
        return action_swap(payload, base_dir=base_dir, **kwargs)
    elif act == "spin":
        return action_spin(payload, base_dir=base_dir, **kwargs)
    elif act == "queue":
        return action_queue(payload, base_dir=base_dir, **kwargs)
    elif act == "mail":
        return action_mail(payload, base_dir=base_dir, **kwargs)
    elif act == "stack":
        return action_stack(payload, base_dir=base_dir, **kwargs)
    else:
        return {"ok": False, "error": f"unknown action: {action}", "status": 400}
