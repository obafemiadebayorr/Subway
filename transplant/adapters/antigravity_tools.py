"""Tool call / result steps for the protobuf store; every field number comes from adapter write.tool."""

import uuid

from transplant.adapters import antigravity_store as store


def _text(value):
    return str(value or "").encode("utf-8")


def _call_id(action):
    return str(action.get("call_id") or "toolu_" + uuid.uuid4().hex[:24])


def with_calls(payload, spec, actions):
    """Reply payload with one call message appended per action; returns (payload, [(id, action)])."""
    if not spec or not actions:
        return payload, []
    f = spec["call"]
    pairs = [(_call_id(a), a) for a in actions]
    msg = store.parse(payload)
    for item in msg:
        if item[0] == spec["call_path"][0] and item[1] == 2:
            inner = store.parse(item[2])
            for cid, a in pairs:
                body = [[f["id"], 2, _text(cid)], [f["name"], 2, _text(a.get("tool") or "tool")],
                        [f["args"], 2, _text(a.get("args"))]]
                inner.append([spec["call_path"][1], 2, store.encode(body)])
            item[2] = store.encode(inner)
    return store.encode(msg), pairs


def result_step(spec, cid, action, ts):
    """(payload, meta) for one tool result step; the call identity rides in metadata."""
    r, f = spec["result"], spec["call"]
    call = store.encode([[f["id"], 2, _text(cid)], [f["name"], 2, _text(action.get("tool") or "tool")]])
    meta = store.encode([[1, 2, store._ts(ts)], [r["meta_call"], 2, call]])
    field = r["output"] if action.get("ok", True) else r["error"]
    body = store.encode([[r["text"], 2, _text(action.get("result"))]])
    return store.encode([[1, 0, r["step_type"]], [5, 2, meta], [field, 2, body]]), meta
