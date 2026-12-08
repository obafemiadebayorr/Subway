"""Topology T1: ring runner with clean-context critic and test_guard gate."""

from __future__ import annotations

from typing import Callable

RING_MAX_ROUNDS = 5
MIN_TOKENS_LEFT = 1000


def critic_prompt(spec: str, diff: str) -> str:
    """Build a clean critic prompt containing only spec and diff."""
    return (
        "You are reviewing a proposed patch.\n\n"
        "## Spec\n"
        f"{spec}\n\n"
        "## Diff\n"
        f"{diff}\n\n"
        "Reply with a line `VERDICT: APPROVE` or `VERDICT: REJECT` plus reasons."
    )


def parse_verdict(text: str) -> str:
    """Return 'APPROVE' or 'REJECT' based on verdict line."""
    if "VERDICT: APPROVE" in text.upper():
        # case-insensitive search for the exact token sequence
        upper = text.upper()
        if "VERDICT: APPROVE" in upper:
            return "APPROVE"
    return "REJECT"


def ring_gate(verify_rc: int | None, patch: str, verdict: str) -> tuple[bool, list[str]]:
    """Check verify result, test_guard weakening, and critic verdict."""
    import security.test_guard as test_guard

    reasons: list[str] = []
    if verify_rc not in (0, None):
        reasons.append(f"verify failed (exit {verify_rc})")
    weakened = test_guard.weakened(patch)
    for item in weakened:
        reasons.append(f"test weakened: {item}")
    if verdict != "APPROVE":
        reasons.append("critic rejected")
    return (len(reasons) == 0, reasons)


def run_ring(
    spec: str,
    produce: Callable[[str, str], dict],
    critique: Callable[[str], dict],
    verify: Callable[[str], int | None] | None = None,
    max_rounds: int = RING_MAX_ROUNDS,
    pool_tokens: int = 0,
) -> dict:
    """Run produce/critique/verify loop with ring gate."""
    rounds_limit = min(max_rounds, RING_MAX_ROUNDS)
    spent = 0
    feedback = ""
    last_patch = ""
    last_green_patch = ""
    reasons: list[str] = []
    rounds_done = 0

    for round_num in range(1, rounds_limit + 1):
        if pool_tokens > 0 and (pool_tokens - spent) < MIN_TOKENS_LEFT:
            return {
                "ok": False,
                "rounds": rounds_done,
                "patch": last_patch,
                "last_green_patch": last_green_patch,
                "reasons": ["budget"],
                "stopped": "budget",
                "spent": spent,
            }
        try:
            prod_result = produce(spec, feedback)
            patch = str(prod_result.get("patch", ""))
            spent += int(prod_result.get("tokens", 0))
            last_patch = patch
            rounds_done = round_num

            verify_rc: int | None = None
            if verify is not None:
                verify_rc = verify(patch)

            # Track green patch (passed verify + test_guard, independent of critic)
            import security.test_guard as test_guard

            verify_ok = verify_rc in (0, None)
            weakened = test_guard.weakened(patch)
            if verify_ok and not weakened:
                last_green_patch = patch

            prompt = critic_prompt(spec, patch)
            crit_result = critique(prompt)
            spent += int(crit_result.get("tokens", 0))
            verdict = parse_verdict(str(crit_result.get("text", "")))

            ok, reasons = ring_gate(verify_rc, patch, verdict)
            if ok:
                return {
                    "ok": True,
                    "rounds": rounds_done,
                    "patch": last_patch,
                    "last_green_patch": last_green_patch,
                    "reasons": [],
                    "stopped": "approved",
                    "spent": spent,
                }
            feedback = "; ".join(reasons)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "rounds": rounds_done,
                "patch": last_patch,
                "last_green_patch": last_green_patch,
                "reasons": [str(exc)],
                "stopped": "error",
                "spent": spent,
            }

    return {
        "ok": False,
        "rounds": rounds_done,
        "patch": last_patch,
        "last_green_patch": last_green_patch,
        "reasons": reasons,
        "stopped": "max_rounds",
        "spent": spent,
    }

KNOWN_TOPOLOGIES = {
    "star",
    "bus",
    "tree",
    "chain",
    "ring",
    "mesh",
    "point-to-point",
    "point_to_point",
    "hybrid",
    "pipeline",
    "adaptive",
}


def compile_hybrid(spec: dict) -> dict:
    """Compile and validate a hybrid topology specification."""
    if not isinstance(spec, dict):
        raise ValueError("Hybrid spec must be a dictionary")

    raw_nodes = spec.get("nodes")
    if raw_nodes is None or not isinstance(raw_nodes, list) or len(raw_nodes) == 0:
        raise ValueError("Hybrid spec must contain a non-empty 'nodes' list")

    node_ids: list[str] = []
    compiled_nodes: list[dict] = []
    for idx, node in enumerate(raw_nodes):
        if not isinstance(node, dict):
            raise ValueError(f"Subnet node at index {idx} must be a dictionary")

        nid = str(node.get("id") or node.get("name") or f"subnet_{idx}")
        if nid in node_ids:
            raise ValueError(f"Duplicate node id: '{nid}'")

        topo = str(node.get("topology") or "").lower()
        if not topo or topo not in KNOWN_TOPOLOGIES:
            raise ValueError(f"Unknown topology '{node.get('topology')}' in subnet '{nid}'")

        c_node = dict(node)
        c_node["id"] = nid
        c_node["topology"] = topo
        node_ids.append(nid)
        compiled_nodes.append(c_node)

    raw_links = spec.get("links", [])
    if raw_links is None:
        raw_links = []
    if not isinstance(raw_links, list):
        raise ValueError("'links' must be a list")

    compiled_links: list[dict] = []
    adj: dict[str, list[str]] = {nid: [] for nid in node_ids}
    in_degree: dict[str, int] = {nid: 0 for nid in node_ids}
    external_endpoints = {"principal", "coordinator", "user", "root", "hub"}

    for idx, link in enumerate(raw_links):
        if isinstance(link, dict):
            src = link.get("from") or link.get("source")
            dst = link.get("to") or link.get("target")
        elif isinstance(link, (list, tuple)) and len(link) >= 2:
            src, dst = link[0], link[1]
        else:
            raise ValueError(f"Invalid link structure at index {idx}: {link}")

        src_str = str(src or "")
        dst_targets = dst if isinstance(dst, (list, tuple)) else [dst]

        for target in dst_targets:
            dst_str = str(target or "")

            if src_str not in adj and src_str not in external_endpoints:
                raise ValueError(f"Outer link references unknown source node: '{src_str}'")
            if dst_str not in adj and dst_str not in external_endpoints:
                raise ValueError(f"Outer link references unknown target node: '{dst_str}'")
            if src_str == dst_str:
                raise ValueError(f"Cycle detected in hybrid outer links: self-loop on '{src_str}'")

            if src_str in adj and dst_str in adj:
                adj[src_str].append(dst_str)
                in_degree[dst_str] += 1
            compiled_links.append({"from": src_str, "to": dst_str})

    # Kahn's algorithm for topological sorting and cycle detection
    queue = [nid for nid in node_ids if in_degree[nid] == 0]
    topo_order: list[str] = []
    while queue:
        curr = queue.pop(0)
        topo_order.append(curr)
        for neighbor in adj[curr]:
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    if len(topo_order) != len(node_ids):
        raise ValueError("Cycle detected in hybrid outer links")

    # Split budget tokens
    budget_spec = spec.get("budget") or {}
    if isinstance(budget_spec, (int, float)):
        budget_spec = {"tokens": int(budget_spec)}
    elif not isinstance(budget_spec, dict):
        budget_spec = {}

    total_tokens = int(
        budget_spec.get("tokens")
        or budget_spec.get("total")
        or budget_spec.get("total_tokens")
        or budget_spec.get("pool_tokens")
        or budget_spec.get("max_tokens")
        or spec.get("pool_tokens")
        or spec.get("tokens")
        or 0
    )

    split_spec = budget_spec.get("split")
    allocations: dict[str, int] = {}
    n_nodes = len(node_ids)

    if total_tokens <= 0:
        allocations = {nid: 0 for nid in node_ids}
    elif isinstance(split_spec, dict):
        total_weight = sum(float(split_spec.get(nid, 0)) for nid in node_ids)
        if total_weight <= 0:
            total_weight = float(n_nodes)
            weights = {nid: 1.0 for nid in node_ids}
        else:
            weights = {nid: float(split_spec.get(nid, 0)) for nid in node_ids}

        allocated_sum = 0
        for i, nid in enumerate(node_ids):
            if i == n_nodes - 1:
                allocations[nid] = max(0, total_tokens - allocated_sum)
            else:
                alloc = int(total_tokens * (weights[nid] / total_weight))
                allocations[nid] = alloc
                allocated_sum += alloc
    elif isinstance(split_spec, (list, tuple)):
        weights = [float(w) for w in split_spec]
        while len(weights) < n_nodes:
            weights.append(1.0)
        total_weight = sum(weights[:n_nodes])
        if total_weight <= 0:
            total_weight = float(n_nodes)
            weights = [1.0] * n_nodes
        allocated_sum = 0
        for i, nid in enumerate(node_ids):
            if i == n_nodes - 1:
                allocations[nid] = max(0, total_tokens - allocated_sum)
            else:
                alloc = int(total_tokens * (weights[i] / total_weight))
                allocations[nid] = alloc
                allocated_sum += alloc
    else:
        # Equal split
        per_node = total_tokens // n_nodes
        remainder = total_tokens % n_nodes
        for i, nid in enumerate(node_ids):
            allocations[nid] = per_node + (1 if i < remainder else 0)

    for node in compiled_nodes:
        nid = node["id"]
        alloc = allocations.get(nid, 0)
        node_b = dict(node.get("budget") or {}) if isinstance(node.get("budget"), dict) else {}
        node_b["tokens"] = alloc
        node["budget"] = node_b
        node["tokens"] = alloc

    compiled_budget = dict(budget_spec)
    compiled_budget["tokens"] = total_tokens
    compiled_budget["allocations"] = allocations

    compiled = dict(spec)
    compiled["topology"] = "hybrid"
    compiled["nodes"] = compiled_nodes
    compiled["links"] = compiled_links
    compiled["execution_order"] = topo_order
    compiled["budget"] = compiled_budget
    return compiled


def run_hybrid(spec: dict, **kw) -> dict:
    """Execute a compiled hybrid topology spec, propagating outputs across outer links."""
    compiled = compile_hybrid(spec)
    nodes_by_id = {node["id"]: node for node in compiled["nodes"]}

    incoming_sources: dict[str, list[str]] = {node["id"]: [] for node in compiled["nodes"]}
    for link in compiled["links"]:
        dst = link.get("to")
        if dst in incoming_sources:
            incoming_sources[dst].append(link.get("from"))

    outputs: dict[str, Any] = {}
    total_spent = 0
    all_ok = True

    executor = kw.get("executor") or kw.get("spin_fn") or kw.get("execute_fn")

    for nid in compiled["execution_order"]:
        node = nodes_by_id[nid]
        topo = node.get("topology", "star")

        incoming = {src: outputs[src] for src in incoming_sources[nid] if src in outputs}
        node_kwargs = dict(kw)
        node_kwargs.update(node)
        node_kwargs["incoming"] = incoming
        node_kwargs["upstream_outputs"] = incoming

        try:
            if callable(executor):
                import inspect
                try:
                    sig = inspect.signature(executor)
                    if "node" in sig.parameters:
                        res = executor(node=node, incoming=incoming, **kw)
                    elif "topology" in sig.parameters:
                        res = executor(topology=topo, incoming=incoming, **node_kwargs)
                    else:
                        res = executor(**node_kwargs)
                except (TypeError, ValueError):
                    try:
                        res = executor(topology=topo, incoming=incoming, **node_kwargs)
                    except TypeError:
                        res = executor(node, incoming)
            else:
                res = spin(
                    topology=topo,
                    nodes=node.get("nodes"),
                    links=node.get("links"),
                    budget=node.get("budget"),
                    **node_kwargs,
                )

            outputs[nid] = res
            if isinstance(res, dict):
                spent_tokens = int(res.get("spent") or res.get("tokens") or 0)
                total_spent += spent_tokens
                if res.get("ok") is False:
                    all_ok = False
        except Exception as exc:
            outputs[nid] = {"ok": False, "error": str(exc)}
            all_ok = False

    return {
        "ok": all_ok,
        "topology": "hybrid",
        "compiled": compiled,
        "outputs": outputs,
        "results": outputs,
        "execution_order": compiled["execution_order"],
        "spent": total_spent,
    }


from hud_server import settings_api as _shapes


_INTERNAL_KW = ("spec", "produce", "critique", "verify_fn", "executor", "spin_fn", "execute_fn", "action",
                "incoming", "upstream_outputs", "policy")
_KNOWN = ("star", "bus", "chain", "pipeline", "tree", "ring", "mesh", "hybrid", "adaptive")


def _pick_topology(nodes, kw) -> str:
    """Empty topology: let the router choose from the task text (workers/routing.recommend_topology)."""
    text = str((nodes[0].get("prompt") if nodes and isinstance(nodes[0], dict) else "") or kw.get("prompt") or "")
    try:
        from workers.routing import recommend_topology
        rec = str(recommend_topology(text, str(kw.get("role") or "")).get("topology") or "")
    except Exception:
        rec = ""
    return rec if rec in _KNOWN else "star"


def _flatten_hybrid(nodes, links):
    """Outer nodes are tasks or subnets ({id, topology, nodes, links}). An outer link A->B makes every
    root of B wait for every sink of A."""
    flat, pairs, ends = [], [], {}
    for i, n in enumerate(nodes or []):
        if not isinstance(n, dict):
            continue
        oid = str(n.get("id") or f"n{i + 1}")
        inner = [dict(x) for x in (n.get("nodes") or []) if isinstance(x, dict)]
        if not inner:
            flat.append({**n, "id": oid})
            ends[oid] = ([oid], [oid])
            continue
        ids = [f"{oid}/{x.get('id') or f'n{j + 1}'}" for j, x in enumerate(inner)]
        for x, nid in zip(inner, ids):
            flat.append({**x, "id": nid})
        sub = [(f"{oid}/{l.get('from')}", f"{oid}/{l.get('to')}") for l in (n.get("links") or []) if isinstance(l, dict)]
        topo = str(n.get("topology") or "star").lower()
        if not sub and topo in ("chain", "pipeline"):
            sub = list(zip(ids, ids[1:]))
        elif not sub and topo == "tree" and len(ids) > 1:
            sub = [(ids[0], c) for c in ids[1:]]
        elif not sub and topo == "bus" and len(ids) > 1:
            sub = [(u, ids[-1]) for u in ids[:-1]]
        pairs += sub
        has_in, has_out = {b for _, b in sub}, {a for a, _ in sub}
        ends[oid] = ([x for x in ids if x not in has_in], [x for x in ids if x not in has_out])
    for l in links or []:
        if isinstance(l, dict) and str(l.get("from")) in ends and str(l.get("to")) in ends:
            for a in ends[str(l["from"])][1]:
                for b in ends[str(l["to"])][0]:
                    pairs.append((a, b))
    return flat, [{"from": a, "to": b} for a, b in pairs]


def _live_ring(nodes, verify, budget, kw):
    """Producer + critic rounds on real workers, through spin_iteration."""
    nodes = [n for n in (nodes or []) if isinstance(n, dict)]
    task = str((nodes[0].get("prompt") if nodes else "") or kw.get("prompt") or kw.get("spec") or "").strip()
    if len(nodes) < 2 or not task:
        return "Error: ring needs nodes=[producer, critic, ...] (2-4) with the task as the first node's prompt."
    parts = [{k: n[k] for k in ("provider", "model", "effort", "role") if n.get(k)} for n in nodes[:4]]
    import workers.iteration as iteration
    return iteration.t_spin_iteration(task=task, participants=parts, max_rounds=(budget or {}).get("max_rounds"),
                                      rubric=f"Pass only when this check passes: {verify}" if verify else "",
                                      track=str(kw.get("track") or "main"),
                                      round_tokens=(budget or {}).get("max_tokens"))


def _live_graph(topo, nodes, links, verify, budget, kw):
    """Run nodes as real workers. A node starts only after every upstream node finished (workers/dag.py)."""
    import workers.spawn as _sp
    base = {k: v for k, v in kw.items() if k not in _INTERNAL_KW}
    nodes = [dict(n) for n in (nodes or []) if isinstance(n, dict)]
    if topo == "hybrid":
        nodes, links = _flatten_hybrid(nodes, links)
    if not nodes:
        return _sp.t_spin_worker(**base)
    ids = [str(n.get("id") or f"n{i + 1}") for i, n in enumerate(nodes)]
    if len(set(ids)) != len(ids):
        return "Error: node ids must be unique."
    idx = {nid: i for i, nid in enumerate(ids)}
    pairs = [(str(l.get("from")), str(l.get("to"))) for l in (links or []) if isinstance(l, dict)]
    if not pairs and len(ids) > 1:
        if topo in ("chain", "pipeline"):
            pairs = list(zip(ids, ids[1:]))
        elif topo == "tree":
            pairs = [(ids[0], c) for c in ids[1:]]
        elif topo == "bus":
            pairs = [(u, ids[-1]) for u in ids[:-1]]
    deps = {}
    for a, b in pairs:
        if a not in idx or b not in idx:
            return f"Error: link {a}->{b} names an unknown node."
        deps.setdefault(idx[b], []).append(idx[a])
    caps = {k: v for k, v in (budget or {}).items() if k in ("max_tokens", "max_seconds", "max_tool_calls") and v}
    track = str(kw.get("track") or "main")
    sinks = {i for i in range(len(ids)) if not any(a == ids[i] for a, _ in pairs)}
    tasks = []
    for i, n in enumerate(nodes):
        t = {k: v for k, v in n.items() if k not in ("id", "nodes", "links", "topology")}
        for k, v in caps.items():
            t.setdefault(k, v)
        t.setdefault("route_reason", f"topology {topo}")
        if topo == "mesh":
            t["prompt"] = (f"{t.get('prompt') or ''}\n\nYou are one of {len(nodes)} peers on track '{track}'. Share progress "
                           f"with track(action=\"broadcast\") and claim shared items with spin(topology=\"mesh\", "
                           f"action=\"claim\") so no two peers do the same item.")
        if verify and i in sinks:
            t["prompt"] = f"{t.get('prompt') or ''}\n\nBefore you finish, run `{verify}` and report its result."
        tasks.append(t)
    if len(tasks) == 1:
        return _sp.t_spin_worker(**{**base, **tasks[0], "track": track})
    from workers import dag as _dag
    policy = str((budget or {}).get("policy") or kw.get("policy") or "all_completed")
    dag, launched, waiting = _dag.schedule(tasks, deps, track=track, topology=topo, policy=policy)
    lines = [f"Topology {topo}: {len(tasks)} nodes, {len(pairs)} links (DAG {dag['id']})."]
    for w in launched:
        lines.append(f"- [{w['status']}] {w.get('worker_id') or '-'} ({w['role']})"
                     + ("" if w["status"] == "spawned" else f": {str(w['message'])[:200]}"))
    lines += [f"- [waiting] {w['role']}: {w['message']}" for w in waiting]
    return "\n".join(lines)


def spin(
    topology: str = "",
    nodes: list[dict] | None = None,
    links: list[dict] | None = None,
    verify: dict | str | None = None,
    budget: dict | None = None,
    **kw,
) -> dict | str:
    topo = str(topology or "").lower() or _pick_topology(nodes, kw)
    from workers import shapes as _shp
    if not _shp.enabled(topo):
        return f"Error: {topo} shape is turned off in Settings > Workers > Delegation."
    if topo == "hybrid" and not kw.get("spec") and not callable(kw.get("executor") or kw.get("spin_fn") or kw.get("execute_fn")):
        return _live_graph(topo, nodes, links, verify, budget, kw)
    if topo == "hybrid":
        spec = kw.get("spec")
        if not isinstance(spec, dict):
            spec = {
                "nodes": nodes or [],
                "links": links or [],
                "budget": budget or {},
            }
        else:
            spec = dict(spec)
            if "nodes" not in spec and nodes:
                spec["nodes"] = nodes
            if "links" not in spec and links:
                spec["links"] = links
            if "budget" not in spec and budget:
                spec["budget"] = budget
        return run_hybrid(spec=spec, **kw)
    if topo == "ring":
        if callable(kw.get("produce")) and callable(kw.get("critique")):  # injected runners (tests, in-process callers)
            spec = str(kw.get("spec") or (nodes[0].get("prompt") if nodes else ""))
            return run_ring(spec=spec, produce=kw["produce"], critique=kw["critique"], verify=kw.get("verify_fn"))
        return _live_ring(nodes, verify, budget, kw)
    if topo == "mesh" and not nodes:
        import cli_tools.blackboard as bb
        action = kw.get("action", "items")
        track = kw.get("track", "main")
        if action == "post":
            return bb.post(track=track, title=kw.get("title", ""), by=kw.get("by", ""))
        if action == "claim":
            return bb.claim(track=track, item_id=kw.get("item_id", ""), owner=kw.get("owner", ""))
        if action == "complete":
            return bb.complete(track=track, item_id=kw.get("item_id", ""), owner=kw.get("owner", ""))
        if action == "release":
            return bb.release(track=track, item_id=kw.get("item_id", ""), owner=kw.get("owner", ""))
        return bb.items(track=track)
    # star, bus, chain, pipeline, tree, adaptive, and mesh with nodes: real workers
    return _live_graph(topo, nodes, links, verify, budget, kw)
