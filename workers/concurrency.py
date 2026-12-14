"""Concurrency tool: run_concurrent for running independent tasks in parallel with isolated workers."""

from __future__ import annotations

import ast
import json
import os
import uuid
from collections import deque
from typing import Any, Dict, List, Optional, Set, Tuple

import server as _s
from cli_tools import locks as _locks


def _extract_task_files(task: Dict[str, Any]) -> List[str]:
    """Extract and canonicalize target files declared for a task."""
    files_val = task.get("files") or task.get("target_files") or []
    if isinstance(files_val, str):
        files_val = [files_val]
    elif not isinstance(files_val, list):
        files_val = []

    proj_dir = task.get("project_dir")
    if isinstance(proj_dir, str) and proj_dir.strip():
        proj_dir = os.path.expanduser(proj_dir.strip())
    else:
        proj_dir = ""

    canon_files = []
    for f in files_val:
        if isinstance(f, str) and f.strip():
            canon_files.append(_locks._canon_path(f.strip(), project_dir=proj_dir))
    return canon_files


def _task_index_resolve(ref: Any, tasks: List[Dict[str, Any]], by_id: Dict[str, int]) -> Optional[int]:
    """Resolve a dependency reference to a task index."""
    if ref is None:
        return None
    # by id
    if isinstance(ref, str):
        if ref in by_id:
            return by_id[ref]
        # try int string
        try:
            iv = int(ref)
        except Exception:
            return None
    elif isinstance(ref, int):
        iv = ref
    else:
        return None
    # iv could be 0-based or 1-based
    if 0 <= iv < len(tasks):
        return iv
    if 1 <= iv <= len(tasks):
        return iv - 1
    return None


def _resolve_dep_indices(val: Any, tasks: List[Dict[str, Any]], by_id: Dict[str, int]) -> List[int]:
    if val is None:
        return []
    if isinstance(val, list):
        out = []
        for v in val:
            idx = _task_index_resolve(v, tasks, by_id)
            if idx is not None:
                out.append(idx)
        return out
    idx = _task_index_resolve(val, tasks, by_id)
    return [idx] if idx is not None else []


def _local_module_candidates_from_import(name: str) -> List[str]:
    """Return plausible local .py file/module bases for an import name."""
    parts = name.split(".")
    cands = []
    # try progressively
    for i in range(len(parts), 0, -1):
        base = "/".join(parts[:i])
        cands.append(base)
    return cands


def analyze_coupling(tasks: List[Dict[str, Any]], project_dir: str = "") -> Dict[str, Any]:
    """Analyze task coupling and produce topological waves."""
    if not tasks or not isinstance(tasks, list):
        return {
            "ok": False,
            "error": "tasks must be a non-empty list of task dicts.",
            "waves": [],
            "edges": [],
            "independent": [],
            "coupled_chains": [],
            "deps": {},
        }
    for i, t in enumerate(tasks):
        if not isinstance(t, dict):
            return {
                "ok": False,
                "error": f"task #{i+1} is not a valid task dict.",
                "waves": [],
                "edges": [],
                "independent": [],
                "coupled_chains": [],
                "deps": {},
            }
        if not t.get("prompt"):
            return {
                "ok": False,
                "error": f"task #{i+1} missing required 'prompt'.",
                "waves": [],
                "edges": [],
                "independent": [],
                "coupled_chains": [],
                "deps": {},
            }

    n = len(tasks)
    by_id: Dict[str, int] = {}
    for i, t in enumerate(tasks):
        tid = t.get("id")
        if isinstance(tid, str) and tid.strip():
            by_id[tid.strip()] = i

    edges_set: Set[Tuple[int, int]] = set()  # (u,v): u before v
    deps_map: Dict[int, List[int]] = {i: [] for i in range(n)}

    # (a) Explicit dependency keys
    dep_keys = ["depends_on", "after", "requires", "after_worker", "wait_for", "parent_task"]
    for v in range(n):
        t = tasks[v]
        for k in dep_keys:
            if k in t and t.get(k) not in (None, "", [], {}):
                refs = _resolve_dep_indices(t.get(k), tasks, by_id)
                for u in refs:
                    if u == v:
                        continue
                    edges_set.add((u, v))
        # also check task keys that might be single
        pass

    # (b) Overlapping target files: if task j > i targets a file already targeted by an earlier task i, add edge (i,j)
    file_to_tasks: Dict[str, List[int]] = {}
    task_files_list: List[List[str]] = []
    for i in range(n):
        files = _extract_task_files(tasks[i])
        task_files_list.append(files)
        for f in files:
            for u in file_to_tasks.get(f, []):
                if u != i:
                    edges_set.add((u, i))
            file_to_tasks.setdefault(f, []).append(i)

    # (c) Optional local Python import coupling when project_dir provided and target .py files exist
    if project_dir:
        proj_dir = os.path.expanduser(str(project_dir).strip())
    else:
        # try to infer from tasks
        proj_dir = ""
        for t in tasks:
            pd = t.get("project_dir")
            if isinstance(pd, str) and pd.strip():
                proj_dir = os.path.expanduser(pd.strip())
                break

    if proj_dir and os.path.isdir(proj_dir):
        # Map module base (relative, no .py) -> task index that edits it
        module_to_editor: Dict[str, int] = {}
        for i in range(n):
            for f in task_files_list[i]:
                # Only consider .py files under proj_dir
                try:
                    if f.endswith(".py"):
                        # compute rel path from proj_dir
                        if os.path.isabs(f):
                            try:
                                rel = os.path.relpath(f, proj_dir)
                            except Exception:
                                rel = os.path.basename(f)
                        else:
                            rel = f
                        rel = rel.replace("\\", "/")
                        if rel.endswith(".py"):
                            modbase = rel[:-3].replace("/", ".")
                            # also map by file base
                            module_to_editor[modbase] = i
                            module_to_editor[os.path.basename(f)[:-3]] = i
                except Exception:
                    pass
        # For each task j, parse its .py target files for imports
        for j in range(n):
            for f in task_files_list[j]:
                if not f.endswith(".py"):
                    continue
                # resolve full path
                fullp = f
                if not os.path.isabs(fullp):
                    fullp = os.path.join(proj_dir, f)
                if not os.path.exists(fullp):
                    continue
                try:
                    src = open(fullp, "r", encoding="utf-8", errors="replace").read()
                    tree = ast.parse(src)
                except Exception:
                    continue
                imported_names: List[str] = []
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            imported_names.append(alias.name)
                    elif isinstance(node, ast.ImportFrom):
                        if node.module:
                            imported_names.append(node.module)
                for iname in imported_names:
                    for cand in _local_module_candidates_from_import(iname):
                        cand_norm = cand.replace("/", ".")
                        if cand_norm in module_to_editor:
                            u = module_to_editor[cand_norm]
                            if u != j:
                                edges_set.add((u, j))
                        # also try basename
                        base = cand_norm.split(".")[-1]
                        if base in module_to_editor:
                            u = module_to_editor[base]
                            if u != j:
                                edges_set.add((u, j))

    # Build deps_map from edges
    for (u, v) in edges_set:
        if u not in deps_map:
            deps_map[u] = []
        if v not in deps_map:
            deps_map[v] = []
        deps_map[v].append(u)
    # dedupe
    for k in deps_map:
        deps_map[k] = sorted(list(set(deps_map[k])))

    edges = sorted(list(edges_set))

    # Kahn's topological sort
    indeg = {i: 0 for i in range(n)}
    adj: Dict[int, List[int]] = {i: [] for i in range(n)}
    for (u, v) in edges:
        adj[u].append(v)
        indeg[v] = indeg.get(v, 0) + 1
        if u not in indeg:
            indeg[u] = 0

    q = deque([i for i in range(n) if indeg.get(i, 0) == 0])
    waves: List[List[int]] = []
    visited_count = 0
    # Process in waves
    temp_indeg = dict(indeg)
    while q:
        wave = []
        for _ in range(len(q)):
            node = q.popleft()
            wave.append(node)
        wave.sort()
        waves.append(wave)
        # reduce indeg for neighbors
        next_q = []
        for node in wave:
            visited_count += 1
            for nb in sorted(adj.get(node, [])):
                temp_indeg[nb] -= 1
                if temp_indeg[nb] == 0:
                    next_q.append(nb)
        q = deque(sorted(next_q))

    if visited_count != n:
        return {
            "ok": False,
            "error": "Dependency cycle detected among tasks",
            "waves": [],
            "edges": edges,
            "independent": [],
            "coupled_chains": [],
            "deps": deps_map,
        }

    # independent: indices with 0 in-degree and 0 out-degree
    outdeg = {i: 0 for i in range(n)}
    for (u, v) in edges:
        outdeg[u] = outdeg.get(u, 0) + 1
    independent = [i for i in range(n) if indeg.get(i, 0) == 0 and outdeg.get(i, 0) == 0]
    # coupled_chains: simple heuristic — tasks that appear in edges (non-isolated in terms of deps)
    coupled = [i for i in range(n) if indeg.get(i, 0) > 0 or outdeg.get(i, 0) > 0]
    # group into chains roughly (connected components by undirected edges) — keep simple
    coupled_chains = [coupled] if coupled else []

    return {
        "ok": True,
        "waves": waves,
        "independent": independent,
        "coupled_chains": coupled_chains,
        "deps": deps_map,
        "edges": edges,
    }


def schedule_tasks(
    tasks: List[Dict[str, Any]],
    track: str = "main",
    project_dir: str = "",
    default_provider: str = "auto",
    default_model: str = "",
    default_effort: str = "auto",
) -> Dict[str, Any]:
    """Schedule tasks using coupling analysis: launch waves with deps handled via triggers."""
    analysis = analyze_coupling(tasks, project_dir=project_dir)
    if not analysis.get("ok"):
        return {
            "status": "refused",
            "error": analysis.get("error", "unknown error"),
            "workers": [],
            "chained_tasks": [],
            "waves": [],
            "edges": analysis.get("edges", []),
        }

    waves = analysis.get("waves") or []
    edges = analysis.get("edges") or []
    deps_map = analysis.get("deps") or {}
    independent = analysis.get("independent") or []

    # Roots launch now; every later task launches when all its upstreams finished (workers/dag.py).
    from workers import dag as _dag
    ext = [str(r) for t in tasks for k in ("after_worker", "wait_for")
           for r in ([t.get(k)] if isinstance(t.get(k), str) else (t.get(k) or [])) if str(r).startswith("worker_")]
    if ext:  # a running worker is not part of this graph: chain onto it with on_worker_done
        return {"status": "refused", "error": f"Error: tasks wait on existing worker(s) {', '.join(ext)}; "
                "chain those with on_worker_done(worker_id, then=...).", "workers": [], "chained_tasks": [],
                "waves": waves, "edges": edges}
    _d, launched, chained = _dag.schedule(tasks, deps_map, track=track, spin_fn=_s.t_spin_worker, defaults={
        "provider": default_provider, "model": default_model, "effort": default_effort})

    # Determine mode
    if not waves:
        mode = "parallel"
    elif len(waves) == 1:
        mode = "parallel"
    elif all(len(w) == 1 for w in waves) and len(waves) == len(tasks):
        mode = "sequential"
    else:
        mode = "mixed"

    return {
        "status": "scheduled",
        "mode": mode,
        "waves": waves,
        "edges": edges,
        "workers": launched,
        "chained_tasks": chained,
        "independent_count": len(independent),
    }


def _emit_delegation_manifest(entity_id, shape, members, topology=None, links=None, thread_id="main"):
    try:
        from manifest.envelope import make_envelope
        from manifest.store import append_event

        block = {
            "type": "delegation",
            "entity_id": str(entity_id),
            "shape": str(shape),
            "topology": topology,
            "members": list(members or []),
            "links": list(links or []),
        }
        tid = str(thread_id or "main")
        ev = make_envelope(
            thread=tid,
            provider="subway",
            origin="subway",
            role="subway",
            block=block,
            actor={"kind": "station", "id": tid, "verified": True},
        )
        base_dir = getattr(_s, "SUBWAY_DIR", None)
        append_event(tid, ev, base_dir=base_dir)
    except Exception:
        pass


def run_concurrent(tasks: List[Dict[str, Any]], track: str = "main", auto_schedule: Optional[bool] = None) -> Dict[str, Any]:
    """Execute multiple independent tasks concurrently using isolated workers.
    
    Validates that:
    1. tasks is a non-empty list of task dicts.
    2. No task declares dependencies (depends_on, after_worker, wait_for).
    3. No two tasks declare overlapping target files.
    4. None of the declared files are currently locked by another agent.
    
    If valid, acquires file leases and spawns each worker with isolate=True.
    """
    if auto_schedule:
        return schedule_tasks(tasks, track=track)
    if auto_schedule is None:  # default: plain fan-out; coupled tasks get waves instead of a refusal
        out = run_concurrent(tasks, track=track, auto_schedule=False)
        err = str(out.get("error") or "")
        if out.get("status") == "refused" and ("specifies dependencies" in err or "overlapping target file" in err):
            return schedule_tasks(tasks, track=track)
        return out
    if not tasks or not isinstance(tasks, list):
        return {
            "error": "Error: tasks must be a non-empty list of task specifications.",
            "status": "refused",
            "workers": [],
            "tasks": tasks or []
        }

    # 1. Validate task structure and check for dependency specifications
    for i, t in enumerate(tasks):
        if not isinstance(t, dict):
            return {
                "error": f"Error: dependent or conflicting tasks cannot use run_concurrent: task #{i+1} is not a valid task dict.",
                "status": "refused",
                "workers": [],
                "tasks": tasks
            }
        
        # Check explicit dependency keys
        dep_keys = ["depends_on", "after_worker", "wait_for", "after", "parent_task", "requires"]
        found_deps = [k for k in dep_keys if t.get(k)]
        if found_deps:
            return {
                "error": f"Error: dependent or conflicting tasks cannot use run_concurrent: task #{i+1} specifies dependencies ({', '.join(found_deps)}). Use sequential execution instead.",
                "status": "refused",
                "workers": [],
                "tasks": tasks
            }
        
        # Prompt must be specified
        if not t.get("prompt"):
            return {
                "error": f"Error: dependent or conflicting tasks cannot use run_concurrent: task #{i+1} missing required 'prompt'.",
                "status": "refused",
                "workers": [],
                "tasks": tasks
            }

    # 2. Check for overlapping target files across tasks in the batch
    claimed_in_batch: Dict[str, int] = {}
    task_files_map: List[List[str]] = []
    
    for i, t in enumerate(tasks):
        files = _extract_task_files(t)
        task_files_map.append(files)
        for f in files:
            if f in claimed_in_batch:
                first_idx = claimed_in_batch[f]
                return {
                    "error": f"Error: dependent or conflicting tasks cannot use run_concurrent: tasks #{first_idx+1} and #{i+1} declare overlapping target file '{f}'. Parallel execution would cause collisions.",
                    "status": "refused",
                    "workers": [],
                    "tasks": tasks
                }
            claimed_in_batch[f] = i

    # 3. Check for active existing locks held by another agent
    active_locks_data = _locks.load_locks()
    active_locks = active_locks_data.get("locks", {})
    
    # Identify self / caller
    caller_det = _s._detected_chat()
    caller_id = caller_det["id"] if caller_det else _s._self_id()
    
    for f in claimed_in_batch:
        if f in active_locks:
            lock_info = active_locks[f]
            holder = lock_info.get("holder", "unknown")
            # If held by someone else, refuse
            if not _s._id_matches(holder, caller_id):
                return {
                    "error": f"Error: dependent or conflicting tasks cannot use run_concurrent: target file '{f}' is already leased by '{holder}'.",
                    "status": "refused",
                    "workers": [],
                    "tasks": tasks
                }

    # 4. Acquire file leases for all declared files
    group_id = f"conc_{uuid.uuid4().hex[:8]}"
    for i, t in enumerate(tasks):
        files = task_files_map[i]
        role = str(t.get("role") or "").strip() or str(t.get("title") or "").strip() or "Worker"
        proj_dir = t.get("project_dir") or ""
        for f in files:
            # Lease each target file for the caller / group
            _locks.t_claim_file(
                filepath=f,
                purpose=f"run_concurrent [{group_id}] task {i+1}: {role}",
                duration_seconds=t.get("max_seconds", 600) + 120,
                project_dir=proj_dir,
            )

    # 5. Launch each task with isolate=True
    workers = []
    drop_keys = {
        "files", "target_files", "id",
        "depends_on", "after_worker", "wait_for", "after", "parent_task", "requires",
    }
    for i, t in enumerate(tasks):
        role_raw = str(t.get("role") or "").strip()
        title_raw = str(t.get("title") or "").strip()
        role = role_raw or title_raw or f"Worker #{i+1}"

        # Build kwargs for t_spin_worker forwarding task parameters
        spin_kwargs: Dict[str, Any] = {k: v for k, v in t.items() if k not in drop_keys}
        spin_kwargs["role"] = role
        if title_raw:
            spin_kwargs["title"] = title_raw
        else:
            spin_kwargs.pop("title", None)
        spin_kwargs.setdefault("provider", "auto")
        spin_kwargs["track"] = track
        spin_kwargs.setdefault("isolate", True)
        if spin_kwargs.get("verify"):  # spin_worker has no verify=: a verified task is a one-unit chain
            spin_kwargs["units"] = [{"title": title_raw or role, "prompt": spin_kwargs.pop("prompt", ""), "verify": spin_kwargs.pop("verify"),
                                     **({"code": spin_kwargs.pop("code")} if spin_kwargs.get("code") else {})}]
        spin_kwargs.pop("verify", None)

        # Call t_spin_worker
        try:
            res_str = _s.t_spin_worker(**spin_kwargs)
        except Exception as e:
            res_str = f"Error: failed to spin worker: {e}"

        # Extract worker id from result string if possible
        worker_id = None
        if "worker_" in str(res_str):
            for word in str(res_str).replace("`", "").replace("'", "").replace('"', "").split():
                if word.startswith("worker_"):
                    worker_id = word.rstrip(".,;:)")
                    break

        try:
            if worker_id:
                wmeta = _s._load_worker(worker_id)
                if wmeta and wmeta.get("shape") != "star":
                    wmeta["shape"] = "star"
                    _s._save_worker(wmeta)
        except Exception:
            pass

        workers.append({
            "task_index": i,
            "role": role,
            "worker_id": worker_id,
            "status": "spawned" if (worker_id and _s._load_worker(worker_id)) else "error",  # a refused spawn has no saved worker
            "message": res_str,
            "target_files": task_files_map[i],
            "isolate": spin_kwargs.get("isolate", True)
        })

    members = [
        {"id": w.get("worker_id"), "role": w.get("role"), "status": w.get("status")}
        for w in workers
    ]
    _emit_delegation_manifest(
        entity_id=group_id,
        shape="run_concurrent",
        members=members,
        thread_id=caller_id or track or "main",
    )

    return {
        "result": f"Launched {sum(w['status'] == 'spawned' for w in workers)} of {len(workers)} concurrent worker(s) in group {group_id}."
        + ("" if all(w["status"] == "spawned" for w in workers) else " FAILED spawns are marked [error]; read their Details."),
        "group_id": group_id,
        "status": "launched",
        "workers": workers,
        "tasks": tasks
    }


def t_run_concurrent(tasks: List[Dict[str, Any]], track: str = "main", auto_schedule: Optional[bool] = None) -> str:
    """Tool wrapper returning formatted string summary for run_concurrent."""
    out = run_concurrent(tasks=tasks, track=track, auto_schedule=auto_schedule)
    if out.get("error"):
        return str(out["error"])
    
    lines = [f"{out.get('result')}\nGroup ID: {out.get('group_id')}\nWorkers:"]
    for w in out.get("workers", []):
        wid = w.get("worker_id") or "pending"
        status = w.get("status")
        role = w.get("role")
        files = ", ".join(w.get("target_files", [])) or "none"
        lines.append(f"- [{status}] {wid} ({role}) | Target files: {files}")
        if w.get("message") and w.get("message") != wid:
            lines.append(f"  Details: {w.get('message')}")
    return "\n".join(lines)
