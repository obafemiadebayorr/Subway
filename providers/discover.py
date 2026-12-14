"""Passive provider discovery: no provider-name allowlist, no LLM tokens.

Stage 1 probes host config roots for MCP client configs and loopback files.
Stage 2 fingerprints session stores (.jsonl/.json/.db) into a schema descriptor.
Stage 3 persists descriptors to <SUBWAY_DIR>/discovered_providers.json.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from manifest.canonical import normalize_block

_LOCK = threading.RLock()
_CACHE: dict[str, Any] = {"at": 0.0, "key": None, "data": []}
_CONFIG_NAMES = ("mcp.json", "mcp_config.json", "settings.json")
_STORE_HINTS = ("session", "chat", "conversation", "thread", "history", "transcript")
_ROLE_KEYS = ("role", "type", "author", "sender", "speaker")
_CONTENT_KEYS = ("content", "text", "message", "body", "parts")
_TS_KEYS = ("ts", "timestamp", "time", "created_at", "createdAt", "date")
_TOOL_KEYS = ("tool_call", "tool_calls", "toolCall", "tool_use", "function_call", "tool")
_SKIP_DOT = {".config", ".local", ".cache", ".Trash", ".ssh", ".subway", ".git", ".npm"}
_EXTS = (".jsonl", ".json", ".db", ".sqlite", ".sqlite3")


def _subway_dir() -> Path:
    env = os.environ.get("SUBWAY_DIR")
    if env:
        return Path(env)
    from core import subway_home
    return Path(subway_home.subway_dir())


def _registry_path() -> Path:
    return _subway_dir() / "discovered_providers.json"


def _roots(home: Path) -> list[Path]:
    roots: list[Path] = []
    for parent in (home / ".config", home / ".local" / "share", home / "Library" / "Application Support"):
        with contextlib.suppress(OSError):
            if parent.is_dir():
                roots.extend(sorted(p for p in parent.iterdir() if p.is_dir()))
    with contextlib.suppress(OSError):
        roots.extend(sorted(p for p in home.iterdir() if p.is_dir() and p.name.startswith(".") and p.name not in _SKIP_DOT))
    return roots


def _read_json(path: Path) -> Any:
    try:
        if path.stat().st_size > 2_000_000:
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _pid_alive(pid: Any) -> bool:
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower().lstrip(".")).strip("-")
    return s or "unknown"


def _session_files(store: Path) -> list[Path]:
    if store.is_file():
        return [store] if store.suffix in _EXTS else []
    found: list[Path] = []
    with contextlib.suppress(OSError):
        for base, dirs, files in os.walk(store):
            if len(Path(base).relative_to(store).parts) > 3:
                dirs[:] = []
                continue
            found.extend(Path(base) / f for f in files if f.endswith(_EXTS))
            if len(found) > 400:
                break

    def _mt(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    found.sort(key=_mt, reverse=True)
    return found


def _store_candidates(root: Path) -> list[Path]:
    """Shallow search for dirs/files that look like session stores, best first."""
    cands: list[Path] = []
    with contextlib.suppress(OSError):
        for p in sorted(root.iterdir()):
            low = p.name.lower()
            if p.is_dir() and any(h in low for h in _STORE_HINTS):
                cands.append(p)
            elif p.is_file() and p.suffix in (".db", ".sqlite", ".sqlite3") and not low.startswith("."):
                cands.append(p)
            elif p.is_dir() and low in ("projects", "data", "state"):
                cands.append(p)
    return [c for c in cands if _session_files(c)]


def _find_store(root: Path) -> Path | None:
    cands = _store_candidates(root)
    return cands[0] if cands else None


def _pick(d: dict, keys: tuple) -> str:
    for k in keys:
        if k in d:
            return k
    return ""


def _schema_from_rows(rows: list[dict]) -> dict[str, str]:
    schema = {"role": "", "content": "", "ts": "", "tool_call": ""}
    for r in rows:
        if not isinstance(r, dict):
            continue
        nested = r.get("message") if isinstance(r.get("message"), dict) else None
        for name, keys in (("role", _ROLE_KEYS), ("content", _CONTENT_KEYS), ("ts", _TS_KEYS), ("tool_call", _TOOL_KEYS)):
            if schema[name]:
                continue
            k = _pick(r, keys)
            if k:
                schema[name] = k
            elif nested is not None:
                k = _pick(nested, keys)
                if k:
                    schema[name] = "message." + k
    return schema


def _rows_from_json(data: Any) -> list[dict]:
    if isinstance(data, dict):
        for k in ("messages", "events", "entries", "history", "items"):
            if isinstance(data.get(k), list):
                return [x for x in data[k] if isinstance(x, dict)]
        return [data]
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    return []


def fingerprint_store(store_dir_or_file: Any) -> dict:
    """Infer {kind, glob, schema} from up to 3 recent sessions. Never raises."""
    empty = {"kind": "", "glob": "", "schema": {"role": "", "content": "", "ts": "", "tool_call": ""}}
    try:
        files = _session_files(Path(store_dir_or_file))
    except (TypeError, ValueError):
        return empty
    if not files:
        return empty
    suffix = files[0].suffix.lower()
    rows: list[dict] = []
    table = ""
    for f in [x for x in files if x.suffix.lower() == suffix][:3]:
        if suffix == ".jsonl":
            with contextlib.suppress(OSError):
                with open(f, "r", encoding="utf-8", errors="replace") as fh:
                    for i, line in enumerate(fh):
                        if i >= 20:
                            break
                        with contextlib.suppress(ValueError):
                            obj = json.loads(line)
                            if isinstance(obj, dict):
                                rows.append(obj)
        elif suffix == ".json":
            rows.extend(_rows_from_json(_read_json(f))[:20])
        else:
            with contextlib.suppress(sqlite3.Error, OSError):
                con = sqlite3.connect(f"file:{f}?mode=ro", uri=True, timeout=1)
                try:
                    tabs = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                    tabs.sort(key=lambda t: (not any(h in t.lower() for h in ("message", "event", "turn", "entry")), t))
                    if tabs and not table:
                        table = tabs[0]
                    if table:
                        cur = con.execute('SELECT * FROM "%s" LIMIT 20' % table.replace('"', ""))
                        cols = [c[0] for c in cur.description]
                        rows.extend(dict(zip(cols, r)) for r in cur.fetchall())
                finally:
                    con.close()
    kind = {".jsonl": "jsonl", ".json": "json"}.get(suffix, "sqlite")
    out: dict[str, Any] = {"kind": kind, "glob": "*" + suffix, "schema": _schema_from_rows(rows)}
    if table:
        out["table"] = table
    return out


def _dig(row: dict, key: str) -> Any:
    cur: Any = row
    for part in key.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _load_rows(store: dict, path: Path) -> list[dict]:
    kind = store.get("kind")
    rows: list[dict] = []
    if kind == "jsonl":
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                with contextlib.suppress(ValueError):
                    o = json.loads(line)
                    if isinstance(o, dict):
                        rows.append(o)
    elif kind == "json":
        rows = _rows_from_json(_read_json(path))
    elif kind == "sqlite":
        table = str(store.get("table") or "").replace('"', "")
        if table:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
            try:
                cur = con.execute('SELECT * FROM "%s"' % table)
                cols = [c[0] for c in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            finally:
                con.close()
    return rows


def _json_loads(s: str) -> Any:
    try:
        return json.loads(s)
    except ValueError:
        return None


def read_discovered_session(descriptor: dict, session_path: Any) -> list[dict]:
    """Read a session via an inferred schema, emitting canonical blocks."""
    descriptor = descriptor if isinstance(descriptor, dict) else {}
    store = descriptor.get("store") if isinstance(descriptor.get("store"), dict) else descriptor
    schema = store.get("schema") or {}
    pid = str(descriptor.get("id") or descriptor.get("provider") or "")
    try:
        rows = _load_rows(store, Path(session_path))
    except (OSError, sqlite3.Error, ValueError):
        return []

    def get(row: dict, name: str) -> Any:
        return _dig(row, schema[name]) if schema.get(name) else None

    blocks: list[dict] = []
    for row in rows:
        tool = get(row, "tool_call")
        if isinstance(tool, str):
            tool = _json_loads(tool)
        if isinstance(tool, dict) and tool:
            blocks.append(normalize_block(dict(tool, type=tool.get("type") or "tool_call"), pid))
            continue
        role, content, ts = get(row, "role"), get(row, "content"), get(row, "ts")
        if isinstance(content, str) and role in ("user", "assistant", "system", "human", "ai", "model"):
            b = normalize_block({"type": "text", "text": content, "role": str(role)}, pid)
            if ts is not None:
                b["ts"] = ts
            blocks.append(b)
        elif isinstance(row.get("type"), str):
            blocks.append(normalize_block(row, pid))
        else:
            blocks.append(normalize_block(dict(row, type="unknown", raw_type=str(role or "row")), pid))
    return blocks


def _probe_mcp(root: Path) -> dict | None:
    for name in _CONFIG_NAMES:
        p = root / name
        data = _read_json(p) if p.is_file() else None
        if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict):
            return {"config": str(p), "mcp_servers": sorted(data["mcpServers"].keys())}
    return None


def _probe_loopback(root: Path) -> dict | None:
    with contextlib.suppress(OSError):
        for p in sorted(root.glob("*.json"))[:20]:
            data = _read_json(p)
            if isinstance(data, dict):
                port = data.get("port") or data.get("httpPort")
                if isinstance(port, int) and _pid_alive(data.get("pid")):
                    return {"file": str(p), "port": port, "pid": data.get("pid")}
    return None


def _store_is_chat(fp: dict) -> bool:
    """A session store must fingerprint to *something*: any app's .db (FaceTime,
    Shazam, token caches, ...) otherwise reads as a 'provider'. Stores whose rows
    match none of the chat keys can't be read as conversations anyway."""
    schema = fp.get("schema") or {}
    return bool(fp.get("kind")) and any(schema.get(k) for k in ("role", "content", "ts", "tool_call"))


def discover_providers(force: bool = False, home_dir: Any = None, path_env: Any = None, cache_ttl: float = 60.0) -> list[dict]:
    home = Path(home_dir) if home_dir else Path.home()
    key = (str(home), str(path_env or ""))
    with _LOCK:
        now = time.time()
        if not force and _CACHE["key"] == key and now - _CACHE["at"] < cache_ttl:
            return [dict(d) for d in _CACHE["data"]]
        found: dict[str, dict] = {}
        for root in _roots(home):
            pid = _slug(root.name)
            if pid in found:
                continue
            mcp, loop = _probe_mcp(root), _probe_loopback(root)
            store, store_fp = None, None
            for cand in _store_candidates(root):
                fp = fingerprint_store(cand)
                if _store_is_chat(fp):
                    store, store_fp = cand, fp
                    break
            if not (mcp or loop or store):
                continue
            found[pid] = {
                "id": pid,
                "root": str(root),
                "mcp": mcp,
                "loopback": loop,
                "store_path": str(store) if store else "",
                "store": store_fp,
            }
        data = sorted(found.values(), key=lambda d: d["id"])
        _CACHE.update(at=now, key=key, data=data)
        _save_registry(data)
        return [dict(d) for d in data]


def _save_registry(data: list[dict]) -> None:
    path = _registry_path()
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".discovered_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"providers": data, "updated": time.time()}, fh, indent=1)
            os.replace(tmp, path)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def get_discovered_providers() -> list[dict]:
    with _LOCK:
        data = _read_json(_registry_path())
    items = data.get("providers") if isinstance(data, dict) else None
    return [d for d in items if isinstance(d, dict)] if isinstance(items, list) else []


def descriptor_for(provider_id: str) -> dict | None:
    pid = _slug(str(provider_id or ""))
    return next((d for d in get_discovered_providers() if d.get("id") == pid), None)


def delete_provider_session(provider_id: str, session_id: str, chat: Any = None) -> bool:
    """Delete one session file of a discovered provider; confined to its store."""
    d = descriptor_for(provider_id)
    sid = str(session_id or "")
    if not d or not d.get("store_path") or not sid or "/" in sid or "\\" in sid or sid.startswith("."):
        return False
    store = Path(d["store_path"])
    if store.is_file():
        return False
    for f in _session_files(store):
        if f.stem == sid or f.name == sid:
            try:
                f.resolve().relative_to(store.resolve())
                f.unlink()
                return True
            except (OSError, ValueError):
                return False
    return False
