SHAPES = ["star", "bus", "chain", "pipeline", "tree", "ring", "mesh", "hybrid", "adaptive"]

GATE = {
    "chain": "pipeline",
    "pipeline": "pipeline",
    "point-to-point": "pipeline",
    "point_to_point": "pipeline",
    "ring": "ring",
    "mesh": "mesh",
    "tree": "tree",
    "adaptive": "adaptive",
    "star": "star",
    "bus": "bus",
    "hybrid": "hybrid",
}


def gate_name(topo) -> str:
    key = str(topo).lower()
    return GATE.get(key, key)


def enabled(topo) -> bool:
    key = str(topo).lower()
    if key not in GATE:
        return True
    from hud_server import settings_api as _sa
    return _sa.shape_enabled(gate_name(key))


def _nonempty(val) -> bool:
    if val is None:
        return False
    if isinstance(val, (list, tuple, dict, set)):
        return len(val) > 0
    s = str(val).strip()
    return s not in ("", "[]", "{}", "()", "set()")


def shape_for(meta_or_kwargs: dict) -> str:
    d = meta_or_kwargs or {}
    topo = d.get("topology")
    if topo:
        return str(topo)
    if _nonempty(d.get("units")):
        return "chain"
    if _nonempty(d.get("then")):
        return "chain"
    if d.get("swarm_id"):
        return "mesh"
    if d.get("iteration_id"):
        return "ring"
    if d.get("batch_id"):
        return "star"
    if d.get("concurrent_group"):
        return "star"
    if d.get("thread_kind") == "child" or (d.get("thread") and d.get("thread_kind") == "child"):
        return "tree"
    return ""
