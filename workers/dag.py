"""DAG runner for scheduled tasks (run_concurrent waves, spin(topology=...)).

Tasks with no upstream launch at once. Every other task launches from the trigger pass of its last
finished upstream, at any depth, so fan-in really waits for all of its upstreams. A task whose
upstream did not complete is skipped, and so is everything below it. State lives in
SUBWAY_DIR/dags/<id>.json under one state lock, so it is shared by every Subway process.
"""
import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

TERMINAL = {"completed", "failed", "budget_stopped", "timed_out", "stopped", "rejected", "cancelled", "error"}
_DROP = {"files", "target_files", "id", "depends_on", "after_worker", "wait_for", "after", "parent_task",
         "requires", "policy"}


def _s():
    import server
    return server


def _path(gid: str) -> str:
    d = os.path.join(_s().SUBWAY_DIR, "dags")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{gid}.json")


def _load(gid: str) -> Optional[Dict[str, Any]]:
    try:
        with open(_path(gid)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save(dag: Dict[str, Any]) -> None:
    _s()._write_json_atomic(_path(dag["id"]), dag)


def _worker_id(res: Any) -> str:
    for word in str(res).replace("`", " ").replace("'", " ").replace('"', " ").split():
        if word.startswith("worker_"):
            return word.rstrip(".,;:)")
    return ""


def _launch(dag: Dict[str, Any], i: int, spin_fn=None) -> Dict[str, Any]:
    t = dag["tasks"][i]
    kw = {k: v for k, v in t.items() if k not in _DROP}
    kw["role"] = t.get("role") or f"Worker #{i + 1}"
    d = dag.get("defaults") or {}
    kw.setdefault("provider", d.get("provider") or "auto")
    if d.get("model"):
        kw.setdefault("model", d["model"])
    if d.get("effort") and d["effort"] != "auto":
        kw.setdefault("effort", d["effort"])
    kw["track"] = dag.get("track") or "main"
    kw.setdefault("isolate", True)
    ups = dag["deps"].get(str(i), [])
    if ups:  # like a then-step's include: the node sees what its upstreams reported
        parts = []
        for u in ups:
            wid = dag["workers"].get(str(u), "")
            meta = _s()._load_worker(wid) or {}
            rep = (dag.get("reports") or {}).get(wid) or str(meta.get("response") or meta.get("report") or "")
            parts.append(f"--- {dag['tasks'][u].get('role') or wid} ({wid}) ---\n{rep.strip()[:2000] or '(no report)'}")
        kw["prompt"] = f"{kw.get('prompt') or ''}\n\nUpstream reports:\n" + "\n\n".join(parts)
    try:
        res = (spin_fn or _s().t_spin_worker)(**kw)
    except Exception as e:  # a bad task must not stop the rest of the graph
        res = f"Error: failed to spin worker: {e}"
    wid = "" if str(res).startswith("Error") else _worker_id(res)
    if wid:
        dag["workers"][str(i)] = wid
        with _s()._state_lock("workers"):
            meta = _s()._load_worker(wid)
            if meta:
                meta["dag"], meta["dag_task"] = dag["id"], i
                if dag.get("topology"):
                    meta["topology"] = dag["topology"]
                _s()._save_worker(meta)
    else:
        dag["skipped"][str(i)] = f"launch failed: {str(res)[:200]}"
    return {"task_index": i, "role": kw["role"], "worker_id": wid or None,
            "status": "spawned" if wid else "error", "message": res,
            "target_files": list(t.get("files") or t.get("target_files") or [])}


def _step(dag: Dict[str, Any], done: Dict[str, str], spin_fn=None) -> List[Dict[str, Any]]:
    """Launch or skip every task whose upstreams have all finished. Loops so skips cascade."""
    launched: List[Dict[str, Any]] = []
    changed = True
    while changed:
        changed = False
        for i in range(len(dag["tasks"])):
            key = str(i)
            if key in dag["workers"] or key in dag["skipped"]:
                continue
            ups = [str(u) for u in dag["deps"].get(key, [])]
            if any(u in dag["skipped"] for u in ups):
                dag["skipped"][key] = "upstream skipped"
                changed = True
                continue
            if not all(u in dag["workers"] for u in ups):
                continue
            states = []
            for u in ups:
                wid = dag["workers"][u]
                states.append(done.get(wid) or str((_s()._load_worker(wid) or {}).get("status") or ""))
            if any(st not in TERMINAL for st in states):
                continue
            if dag.get("policy", "all_completed") == "all_completed" and any(st != "completed" for st in states):
                dag["skipped"][key] = "an upstream did not complete"
                changed = True
                continue
            launched.append(_launch(dag, i, spin_fn))
            changed = True
    return launched


def schedule(tasks: List[Dict[str, Any]], deps_map: Dict[Any, List[Any]], track: str = "main",
             defaults: Optional[Dict[str, str]] = None, topology: str = "",
             policy: str = "all_completed", spin_fn=None) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Create a DAG and launch its roots. Returns (dag, launched, waiting)."""
    dag = {"id": "dag_" + uuid.uuid4().hex[:8], "created": time.time(), "track": track,
           "topology": topology, "policy": policy if policy in ("all_completed", "allow_partial") else "all_completed",
           "defaults": defaults or {}, "tasks": tasks,
           "deps": {str(k): [int(u) for u in v] for k, v in (deps_map or {}).items() if v},
           "workers": {}, "skipped": {}}
    with _s()._state_lock("dags"):
        _save(dag)
        launched = _step(dag, {}, spin_fn)
        _save(dag)
    waiting = [{"task_index": i, "role": t.get("role") or f"Worker #{i + 1}", "status": "waiting",
                "depends_on": dag["deps"].get(str(i), []), "dag": dag["id"],
                "message": f"starts when task(s) {dag['deps'].get(str(i), [])} finish"}
               for i, t in enumerate(tasks) if str(i) not in dag["workers"] and str(i) not in dag["skipped"]]
    return dag, launched, waiting


def advance(gid: str, worker_id: str = "", status: str = "", report: str = "") -> List[Dict[str, Any]]:
    """Called from a worker's trigger pass: launch whatever its finish unblocked."""
    if not gid:
        return []
    with _s()._state_lock("dags"):
        dag = _load(gid)
        if not dag:
            return []
        if worker_id and report:
            dag.setdefault("reports", {})[worker_id] = str(report)[:4000]
        launched = _step(dag, {worker_id: status} if worker_id and status else {})
        _save(dag)
    return launched
