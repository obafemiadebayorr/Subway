"""Layered settings: device > project > chat. The narrowest layer that sets a key wins.

- device:  SUBWAY_DIR/config.json                 {key: value}
- project: SUBWAY_DIR/project_settings.json       {abs project dir: {key: value}}
- chat:    SUBWAY_DIR/thread_settings.json        {chat id: {key: value}}  (existing per-chat overrides)
"""
import os
from typing import Any, Dict

import server as _s

LAYERED_KEYS = ("permission_mode", "terminal_mode", "default_provider", "default_model", "split_at_compaction", "worker_budget", "auto_handoff", "work_mode", "thread_wake")
WORK_MODES = ("plan", "explore", "build")
_PROJECT_FILE = "project_settings.json"


def norm_project(project_dir: str) -> str:
    p = str(project_dir or "").strip()
    if not p:
        return ""
    return os.path.normcase(os.path.realpath(os.path.expanduser(p)))


def valid(key: str, value: Any) -> bool:
    if value is None:
        return False
    if key in ("permission_mode", "terminal_mode"):
        return value in _s.PERMISSION_MODES
    if key == "work_mode":
        return value in WORK_MODES
    if key == "thread_wake":
        return value in ("off", "ask", "auto")
    if key in ("auto_handoff", "split_at_compaction"):
        return isinstance(value, bool)
    if key == "worker_budget":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
    if key in ("default_provider", "default_model"):
        return isinstance(value, str) and bool(value.strip())
    return True


_PROJECT_OF: Dict[str, str] = {}


def project_for_chat(chat_id: str) -> str:
    """The project folder of a worker (its meta) or a chat (Subway's resolver), else "". Remembered per
    id: a chat or worker never changes project, and permission checks ask often."""
    cid = str(chat_id or "").strip()
    if not cid:
        return ""
    if cid in _PROJECT_OF:
        return _PROJECT_OF[cid]
    proj = ""
    try:
        w = _s._load_worker(cid) if cid.startswith("worker_") else None
        if isinstance(w, dict):
            proj = str(w.get("project_dir") or w.get("cwd") or "")
        else:
            c = _s.resolve(cid, "", "") or {}
            proj = str(c.get("project_dir") or c.get("cwd") or "")
    except Exception:
        proj = ""
    if proj:
        _PROJECT_OF[cid] = proj
    return proj


def _layer_value(data: Any, ident: str, key: str) -> Any:
    if not ident or not isinstance(data, dict):
        return None
    row = data.get(ident)
    if isinstance(row, dict) and valid(key, row.get(key)):
        return row.get(key)
    return None


def effective(key: str, chat_id: str = "", project_dir: str = "") -> Dict[str, Any]:
    """{"value", "source"} where source is chat | project | device | default (value None)."""
    cid = str(chat_id or "").strip()
    v = _layer_value(_s._load_json("thread_settings.json"), cid, key)
    if v is not None:
        return {"value": v, "source": "chat"}
    pdata = _s._load_json(_PROJECT_FILE)
    v = None
    if pdata:  # resolve the chat's project only when some project has settings at all
        proj = norm_project(project_dir) if project_dir else (norm_project(project_for_chat(cid)) if cid else "")
        v = _layer_value(pdata, proj, key)
    if v is not None:
        return {"value": v, "source": "project"}
    cfg = _s._load_json("config.json")
    if isinstance(cfg, dict) and valid(key, cfg.get(key)):
        return {"value": cfg.get(key), "source": "device"}
    return {"value": None, "source": "default"}


def get_setting(key: str, chat_id: str = "", project_dir: str = "", default: Any = None) -> Any:
    v = effective(key, chat_id, project_dir)["value"]
    return default if v is None else v


def project_values(project_dir: str) -> Dict[str, Dict[str, Any]]:
    """Every layered key as seen from this project (no chat layer): {key: {value, source}}."""
    return {k: effective(k, "", project_dir) for k in LAYERED_KEYS}


def set_project(project_dir: str, key: str, value: Any) -> Dict[str, Any]:
    proj = norm_project(project_dir)
    if not proj:
        return {"ok": False, "error": "project is required"}
    if key not in LAYERED_KEYS:
        return {"ok": False, "error": f"not a project setting: {key}"}
    if value is not None and not valid(key, value):
        return {"ok": False, "error": f"invalid value for {key}"}
    with _s._state_lock("project_settings"):
        data = _s._load_json(_PROJECT_FILE)
        data = data if isinstance(data, dict) else {}
        row = dict(data.get(proj) or {})
        if value is None:
            row.pop(key, None)
        else:
            row[key] = value
        if row:
            data[proj] = row
        else:
            data.pop(proj, None)
        _s._save_json(_PROJECT_FILE, data)
    return {"ok": True, "project": proj, "key": key, "value": value}


def clear_project(project_dir: str, key: str) -> Dict[str, Any]:
    return set_project(project_dir, key, None)
