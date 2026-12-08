"""Runtime source discovery, atomic caching, and single-flight background refresh."""

from __future__ import annotations

import fnmatch
import glob
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

CACHE_FILENAME = "manifest_sources.json"
DEFAULT_MAX_AGE_S = 300.0

_ENV_PLACEHOLDER_RE = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")
_WINENV_PLACEHOLDER_RE = re.compile(r"%([A-Za-z_][A-Za-z0-9_]*)%")
_ANY_PLACEHOLDER_RE = re.compile(r"\{[^{}]+\}")

_refresh_lock = threading.Lock()
_refresh_in_flight: set[str] = set()
_refresh_threads: dict[str, threading.Thread] = {}


def _resolve_base_dir(base_dir: str | None = None) -> str:
    if base_dir:
        return os.path.expanduser(base_dir)
    env_dir = os.environ.get("SUBWAY_DIR")
    if env_dir:
        return os.path.expanduser(env_dir)
    return os.path.expanduser("~/.subway")


def default_adapters_dir() -> str:
    """Return the path to <repo_root>/transplant/adapters relative to this module."""
    repo_root = Path(__file__).resolve().parent.parent
    return str(repo_root / "transplant" / "adapters")


def sources_cache_path(base_dir: str | None = None) -> str:
    """Return <root>/manifest_sources.json using base_dir or SUBWAY_DIR (fallback ~/.subway)."""
    return os.path.join(_resolve_base_dir(base_dir), CACHE_FILENAME)


def load_descriptors(
    adapters_dir: str | None = None,
    base_dir: str | None = None,
) -> list[dict[str, Any]]:
    """Load declarative adapter JSON descriptors from adapters_dir and <root>/manifest_sources.d."""
    dirs: list[Path] = [Path(adapters_dir) if adapters_dir else Path(default_adapters_dir())]
    user_dir = Path(_resolve_base_dir(base_dir)) / "manifest_sources.d"
    dirs.append(user_dir)

    descriptors: list[dict[str, Any]] = []
    for d in dirs:
        if not d.is_dir():
            continue
        for json_file in sorted(d.glob("*.json")):
            if not json_file.is_file():
                continue
            try:
                raw = json.loads(json_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(raw, dict):
                descriptors.append(raw)
    return descriptors


def expand_store_patterns(
    templates: Sequence[str],
    *,
    home: str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Expand {home}, {xdg_data}, {xdg_config}, {env:VAR}, and replace remaining {placeholder} with *."""
    env_map: Mapping[str, str] = os.environ if env is None else env
    home_dir = home if home is not None else (env_map.get("HOME") or os.path.expanduser("~"))
    xdg_data = env_map.get("XDG_DATA_HOME") or os.path.join(home_dir, ".local", "share")
    xdg_config = env_map.get("XDG_CONFIG_HOME") or os.path.join(home_dir, ".config")

    expanded: list[str] = []
    for tpl in templates:
        if not isinstance(tpl, str) or not tpl:
            continue
        s = tpl.replace("{home}", home_dir)
        s = s.replace("{xdg_data}", xdg_data)
        s = s.replace("{xdg_config}", xdg_config)
        s = _ENV_PLACEHOLDER_RE.sub(lambda m: env_map.get(m.group(1), ""), s)
        s = _WINENV_PLACEHOLDER_RE.sub(lambda m: env_map.get(m.group(1), ""), s)
        s = s.replace("\\", "/")
        s = _ANY_PLACEHOLDER_RE.sub("*", s)
        expanded.append(s)
    return expanded


def _introspect_jsonl(
    path: str,
    fields_seen: set[str],
    kinds_seen: set[str],
    *,
    max_lines: int = 20,
) -> None:
    sampled = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if sampled >= max_lines:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                sampled += 1
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    for k in obj.keys():
                        if isinstance(k, str):
                            fields_seen.add(k)
                    for kind_key in ("type", "kind"):
                        val = obj.get(kind_key)
                        if isinstance(val, str) and val:
                            kinds_seen.add(val)
    except OSError:
        return


def _introspect_sqlite(
    path: str,
    tables_seen: set[str],
    fields_seen: set[str],
) -> None:
    uri = f"file:{path}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        table_names = [row[0] for row in cur.fetchall() if isinstance(row[0], str)]
        for tbl in table_names:
            tables_seen.add(tbl)
            escaped = tbl.replace('"', '""')
            try:
                cur.execute(f'PRAGMA table_info("{escaped}")')
                for col_row in cur.fetchall():
                    if len(col_row) > 1 and isinstance(col_row[1], str):
                        fields_seen.add(f"{tbl}.{col_row[1]}")
            except sqlite3.Error:
                continue
    except sqlite3.Error:
        return
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _introspect_json(
    path: str,
    fields_seen: set[str],
    kinds_seen: set[str],
) -> None:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            obj = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return
    if isinstance(obj, dict):
        for k in obj.keys():
            if isinstance(k, str):
                fields_seen.add(k)
        for kind_key in ("type", "kind"):
            val = obj.get(kind_key)
            if isinstance(val, str) and val:
                kinds_seen.add(val)


def probe_descriptor(
    desc: Mapping[str, Any],
    *,
    home: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Probe a single adapter descriptor on disk and return a source record."""
    source_id = str(desc.get("id") or "")
    store = desc.get("store") if isinstance(desc.get("store"), Mapping) else {}
    if not store:
        # support user-defined top-level spec
        store = {"kind": desc.get("format"), "path": desc.get("path", desc.get("paths"))}
    store_kind = str(store.get("kind") or "").lower()

    raw_paths = store.get("path", [])
    if isinstance(raw_paths, str):
        templates: list[str] = [raw_paths]
    elif isinstance(raw_paths, Sequence):
        templates = [p for p in raw_paths if isinstance(p, str)]
    else:
        templates = []

    patterns = expand_store_patterns(templates, home=home, env=env)
    matched_paths: list[str] = []
    seen_paths: set[str] = set()
    for pat in patterns:
        recursive = "**" in pat
        try:
            hits = glob.glob(pat, recursive=recursive)
        except OSError:
            hits = []
        for hit in sorted(hits):
            if os.path.isfile(hit) and hit not in seen_paths:
                seen_paths.add(hit)
                matched_paths.append(hit)

    detect = desc.get("detect") if isinstance(desc.get("detect"), Mapping) else {}
    raw_bins = detect.get("binary", [])
    if isinstance(raw_bins, str):
        bin_candidates = [raw_bins]
    elif isinstance(raw_bins, Sequence):
        bin_candidates = [b for b in raw_bins if isinstance(b, str) and b]
    else:
        bin_candidates = []

    found_binary: str | None = None
    for b in bin_candidates:
        resolved = shutil.which(b)
        if resolved:
            found_binary = resolved
            break

    tables_seen: set[str] = set()
    fields_seen: set[str] = set()
    kinds_seen: set[str] = set()
    roots_seen: set[str] = set()
    max_mtime = 0.0

    for p in matched_paths:
        parent = os.path.dirname(p)
        if parent:
            roots_seen.add(parent)
        try:
            st = os.stat(p)
            if st.st_mtime > max_mtime:
                max_mtime = float(st.st_mtime)
        except OSError:
            pass

        lower_p = p.lower()
        if store_kind == "jsonl" or lower_p.endswith(".jsonl"):
            _introspect_jsonl(p, fields_seen, kinds_seen)
        elif store_kind == "sqlite" or lower_p.endswith((".db", ".sqlite", ".vscdb")):
            _introspect_sqlite(p, tables_seen, fields_seen)
        elif store_kind == "json" or lower_p.endswith(".json"):
            _introspect_json(p, fields_seen, kinds_seen)

    raw_caps = desc.get("capabilities", [])
    capabilities = [str(c) for c in raw_caps] if isinstance(raw_caps, Sequence) and not isinstance(raw_caps, str) else []

    status = "active" if matched_paths else "missing"
    user_defined = desc.get("user_defined", ("format" in desc or "path" in desc or "paths" in desc))
    user_defined = bool(user_defined)
    field_map = desc.get("field_map") if isinstance(desc.get("field_map"), Mapping) else {}
    return {
        "id": source_id,
        "status": status,
        "store_kind": store_kind,
        "paths": matched_paths,
        "roots": sorted(roots_seen),
        "binary": found_binary,
        "tables": sorted(tables_seen),
        "fields_seen": sorted(fields_seen),
        "kinds_seen": sorted(kinds_seen),
        "unknown_kinds": {},
        "capabilities": capabilities,
        "user_defined": user_defined,
        "field_map": dict(field_map) if isinstance(field_map, Mapping) else {},
        "mtime": max_mtime,
        "discovered_at": time.time(),
    }


def _safe_mtime(path: Path | str) -> float:
    try:
        return float(os.stat(path).st_mtime)
    except OSError:
        return 0.0


def discovery_stamp(
    adapters_dir: str | None = None,
    base_dir: str | None = None,
    roots: Sequence[str] = (),
) -> list[float]:
    """Compute an mtime stamp list across descriptor dirs/files and known store roots."""
    stamp: list[float] = []
    dirs = [
        Path(adapters_dir) if adapters_dir else Path(default_adapters_dir()),
        Path(_resolve_base_dir(base_dir)) / "manifest_sources.d",
    ]
    for d in dirs:
        stamp.append(_safe_mtime(d))
        if d.is_dir():
            for json_file in sorted(d.glob("*.json")):
                stamp.append(_safe_mtime(json_file))

    for root in sorted(set(roots)):
        stamp.append(_safe_mtime(root))
    return stamp


def load_sources_cache(base_dir: str | None = None) -> dict[str, Any] | None:
    """Load the cached manifest_sources.json payload, or return None if missing/corrupt."""
    path = sources_cache_path(base_dir)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def save_sources_cache(payload: Mapping[str, Any], base_dir: str | None = None) -> str:
    """Atomically write payload to manifest_sources.json using mkstemp + fsync + os.replace."""
    target = sources_cache_path(base_dir)
    target_dir = os.path.dirname(target)
    os.makedirs(target_dir, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".manifest_sources.", suffix=".tmp", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return target


# ---- reader-declared sources (manifest.readers.SOURCES / a reader's own SOURCE) ----
_READER_PKG = "manifest.readers"
_MAX_GLOB_HITS = 20000
_INTROSPECT_NEWEST = 25
_NOREADER_MARKERS = ("sessions", "conversations", "projects", "history", "transcripts")







def reader_specs() -> dict[str, dict[str, Any]]:
    """Reader declarations: manifest.readers.SOURCES plus any module-level SOURCE (module wins)."""
    import importlib
    import pkgutil

    specs: dict[str, dict[str, Any]] = {}
    try:
        pkg = importlib.import_module(_READER_PKG)
    except Exception:
        return specs
    table = getattr(pkg, "SOURCES", {})
    for name, src in (table.items() if isinstance(table, Mapping) else []):
        specs[name] = dict(src, module=f"{_READER_PKG}.{name}")
    for info in pkgutil.iter_modules(getattr(pkg, "__path__", [])):
        try:
            mod = importlib.import_module(f"{_READER_PKG}.{info.name}")
        except Exception:
            continue
        src = getattr(mod, "SOURCE", None)
        if isinstance(src, Mapping) and src.get("read"):
            specs[info.name] = dict(src, module=f"{_READER_PKG}.{info.name}")
    return {n: s for n, s in specs.items() if s.get("read")}


def _spec_roots(spec: Mapping[str, Any], home: str | None, env: Mapping[str, str] | None) -> list[str]:
    return expand_store_patterns(list(spec.get("roots") or []), home=home, env=env)


def probe_reader_spec(name: str, spec: Mapping[str, Any], *, home=None, env=None) -> dict[str, Any]:
    """Probe the roots a reader declares; sample only the newest files for fields/kinds."""
    root_dirs: list[str] = []
    for pat in _spec_roots(spec, home, env):
        try:
            hits = glob.glob(pat)
        except OSError:
            hits = []
        root_dirs.extend(h for h in sorted(hits) if os.path.isdir(h) and h not in root_dirs)
    uniq: dict[str, float] = {}
    for rd in root_dirs:
        for g in spec.get("globs") or ["*"]:
            try:
                for hit in glob.iglob(os.path.join(glob.escape(rd), g), recursive=True):
                    if os.path.isfile(hit):
                        uniq[hit] = _safe_mtime(hit)
                    if len(uniq) >= _MAX_GLOB_HITS:
                        break
            except OSError:
                continue
    newest = sorted(uniq, key=lambda p: uniq[p], reverse=True)[:_INTROSPECT_NEWEST]
    tables: set[str] = set()
    fields: set[str] = set()
    kinds: set[str] = set()
    kind = str(spec.get("store_kind") or "").lower()
    for p in newest:
        if kind == "jsonl" or p.lower().endswith(".jsonl"):
            _introspect_jsonl(p, fields, kinds)
        elif kind == "sqlite" or p.lower().endswith((".db", ".sqlite", ".sqlite3", ".vscdb")):
            _introspect_sqlite(p, tables, fields)
    return {
        "id": name, "status": "active" if uniq else "missing", "store_kind": kind, "paths": [],
        "roots": sorted(root_dirs), "file_count": len(uniq), "tables": sorted(tables),
        "fields_seen": sorted(fields), "kinds_seen": sorted(kinds), "unknown_kinds": {}, "capabilities": [],
        "mtime": max(uniq.values()) if uniq else 0.0, "reader": spec.get("module"),
        "read_fn": spec.get("read"), "cursor_kind": spec.get("cursor"),
        "globs": list(spec.get("globs") or []), "has_reader": True, "discovered_at": time.time(),
    }


def probe_unread_agents(covered_roots: Sequence[str], descriptors: Sequence[Mapping[str, Any]],
                        *, home: str | None = None, env: Mapping[str, str] | None = None,
                        skip_ids: Sequence[str] = ()) -> dict[str, dict[str, Any]]:
    """Agents present on this machine that no reader handles: discovered-without-reader."""
    out: dict[str, dict[str, Any]] = {}
    home_dir = expand_store_patterns(["{home}"], home=home, env=env)[0]
    covered = [os.path.abspath(r) for r in covered_roots]

    def _is_covered(d: str) -> bool:
        d = os.path.abspath(d)
        return any(c == d or c.startswith(d + os.sep) or d.startswith(c + os.sep) for c in covered)

    for desc in descriptors:
        sid = str(desc.get("id") or "")
        if not sid or sid in skip_ids:
            continue
        rec = probe_descriptor(desc, home=home, env=env)
        if rec["status"] == "active":
            rec["status"] = "discovered-without-reader"
            rec["has_reader"] = False
            out[sid] = rec
    try:
        entries = sorted(os.listdir(home_dir))
    except OSError:
        entries = []
    for ent in entries:
        sid = ent.lstrip(".")
        if not ent.startswith(".") or not sid or sid in skip_ids or sid in out:
            continue
        d = os.path.join(home_dir, ent)
        if not os.path.isdir(d) or _is_covered(d):
            continue
        try:
            subs = os.listdir(d)
        except OSError:
            continue
        stores = [os.path.join(d, m) for m in _NOREADER_MARKERS if m in subs and os.path.isdir(os.path.join(d, m))]
        if not stores:
            continue
        out[sid] = {
            "id": sid, "status": "discovered-without-reader", "store_kind": "", "paths": [],
            "roots": [], "candidate_roots": stores, "tables": [], "fields_seen": [], "kinds_seen": [],
            "unknown_kinds": {}, "capabilities": [], "user_defined": False, "field_map": {},
            "mtime": max((_safe_mtime(s) for s in stores), default=0.0), "has_reader": False,
            "discovered_at": time.time(),
        }
    return out


def _under_root(path: str, root_pattern: str) -> str | None:
    cur = os.path.dirname(os.path.abspath(path))
    while True:
        if fnmatch.fnmatch(cur, root_pattern):
            return cur
        nxt = os.path.dirname(cur)
        if nxt == cur:
            return None
        cur = nxt


def _glob_ok(rel: str, globs: Sequence[str]) -> bool:
    for g in globs or ["*"]:
        if fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(rel, g.replace("**/", "")):
            return True
    return False


def detect_reader(path: str, root_providers: Mapping[str, str] | None = None,
                  *, specs: Mapping[str, Mapping[str, Any]] | None = None,
                  home: str | None = None, env: Mapping[str, str] | None = None) -> str | None:
    """Name of the reader whose declared roots/globs cover path; longest root wins."""
    specs = reader_specs() if specs is None else specs
    norm = os.path.abspath(path)
    if root_providers:
        best, best_len = None, -1
        for root, name in root_providers.items():
            nr = os.path.abspath(root).rstrip(os.sep)
            if name in specs and (norm == nr or norm.startswith(nr + os.sep)) and len(nr) > best_len:
                best, best_len = name, len(nr)
        if best:
            return best
    best, best_len = None, -1
    for name, spec in specs.items():
        for pat in _spec_roots(spec, home, env):
            root = _under_root(norm, pat)
            if root and len(root) > best_len and _glob_ok(os.path.relpath(norm, root), spec.get("globs") or []):
                best, best_len = name, len(root)
    return best


def reader_function(name: str, specs: Mapping[str, Mapping[str, Any]] | None = None):
    """Resolve the declared read function of reader `name`; None when absent."""
    import importlib
    specs = reader_specs() if specs is None else specs
    spec = specs.get(name)
    if not spec:
        return None
    try:
        return getattr(importlib.import_module(spec["module"]), str(spec["read"]), None)
    except Exception:
        return None


def call_reader(fn, path: str, *, thread: str, cursor: Any):
    """Call a reader generically: extra required keyword-only ids receive the thread id."""
    import inspect
    kwargs: dict[str, Any] = {"thread": thread, "cursor": cursor}
    try:
        for pname, prm in inspect.signature(fn).parameters.items():
            if pname not in kwargs and prm.kind is prm.KEYWORD_ONLY and prm.default is prm.empty:
                kwargs[pname] = thread
    except (TypeError, ValueError):
        pass
    return fn(path, **kwargs)


_LEARN_LOCK = threading.Lock()
_LEARNED: dict[str, tuple[set, set]] = {}


def learn_from_events(name: str, events: Sequence[Any], *, base_dir: str | None = None) -> None:
    """Record block kinds and unknown kinds from a read; persists only when something new appears."""
    kinds: set[str] = set()
    unknown: dict[str, int] = {}
    for ev in events:
        blk = getattr(ev, "block", None)
        if not isinstance(blk, Mapping):
            continue
        t = str(blk.get("type") or "")
        if t:
            kinds.add(t)
        if t == "unknown":
            rk = str(blk.get("raw_kind") or "?")
            unknown[rk] = unknown.get(rk, 0) + 1
    if not kinds:
        return
    key = f"{os.path.abspath(_resolve_base_dir(base_dir))}::{name}"
    with _LEARN_LOCK:
        seen_k, seen_u = _LEARNED.setdefault(key, (set(), set()))
        fresh = (kinds - seen_k) or (set(unknown) - seen_u)
        seen_k |= kinds
        seen_u |= set(unknown)
    if not fresh:
        return
    try:
        record_read(name, kinds_seen=sorted(kinds), unknown_kinds=unknown, base_dir=base_dir)
    except Exception:
        pass


def discover_sources(
    *,
    adapters_dir: str | None = None,
    base_dir: str | None = None,
    home: str | None = None,
    env: Mapping[str, str] | None = None,
    save: bool = True,
) -> dict[str, Any]:
    """Probe all descriptors, detect schema/path changes against previous cache, and optionally save."""
    prev_cache = load_sources_cache(base_dir)
    prev_sources = (
        prev_cache.get("sources")
        if isinstance(prev_cache, dict) and isinstance(prev_cache.get("sources"), dict)
        else {}
    )

    descriptors = load_descriptors(adapters_dir=adapters_dir, base_dir=base_dir)
    sources: dict[str, dict[str, Any]] = {}
    all_roots: list[str] = []

    for desc in descriptors:
        rec = probe_descriptor(desc, home=home, env=env)
        sid = rec["id"]
        if not sid:
            continue
        all_roots.extend(rec.get("roots", []))

        prev_rec = prev_sources.get(sid)
        if isinstance(prev_rec, dict):
            if prev_rec.get("status") == "missing" and rec["status"] == "active":
                rec["status"] = "missing"
            if rec["status"] == "active" and prev_rec.get("status") in ("active", "changed"):
                if (
                    prev_rec.get("tables") != rec["tables"]
                    or prev_rec.get("fields_seen") != rec["fields_seen"]
                    or prev_rec.get("paths") != rec["paths"]
                ):
                    rec["status"] = "changed"

        sources[sid] = rec

    specs = reader_specs() if adapters_dir is None else {}  # custom adapters_dir: descriptors only
    for name, spec in specs.items():
        rrec = probe_reader_spec(name, spec, home=home, env=env)
        base = sources.get(name)
        if base:
            merged = dict(base)
            merged.update({k: rrec[k] for k in ("reader", "read_fn", "cursor_kind", "globs", "has_reader", "file_count")})
            merged["roots"] = sorted(set(base.get("roots", [])) | set(rrec["roots"]))
            merged["kinds_seen"] = sorted(set(base.get("kinds_seen", [])) | set(rrec["kinds_seen"]))
            merged["fields_seen"] = sorted(set(base.get("fields_seen", [])) | set(rrec["fields_seen"]))
            if rrec["status"] == "active" and merged.get("status") == "missing":
                merged["status"] = "active"
            rrec = merged
        prev_rec = prev_sources.get(name)
        if isinstance(prev_rec, dict):
            rrec["unknown_kinds"] = dict(prev_rec.get("unknown_kinds") or {})
            rrec["kinds_seen"] = sorted(set(rrec.get("kinds_seen", [])) | set(prev_rec.get("kinds_seen") or []))
        sources[name] = rrec
        all_roots.extend(rrec.get("roots", []))
    if adapters_dir is None:
        sources.update(probe_unread_agents(all_roots, descriptors, home=home, env=env, skip_ids=list(specs)))

    stamp = discovery_stamp(adapters_dir=adapters_dir, base_dir=base_dir, roots=all_roots)
    payload: dict[str, Any] = {
        "version": 1,
        "stamp": stamp,
        "updated_at": time.time(),
        "sources": sources,
    }
    if save:
        save_sources_cache(payload, base_dir=base_dir)
    return payload


def refresh_sources_background(
    *,
    adapters_dir: str | None = None,
    base_dir: str | None = None,
    home: str | None = None,
    env: Mapping[str, str] | None = None,
) -> threading.Thread | None:
    """Launch a single-flight daemon thread to refresh sources for the given cache path."""
    if os.environ.get("SUBWAY_NO_BG_REFRESH") == "1":
        return None

    cache_key = os.path.abspath(sources_cache_path(base_dir))
    with _refresh_lock:
        if cache_key in _refresh_in_flight:
            return None
        _refresh_in_flight.add(cache_key)

    def _run() -> None:
        try:
            discover_sources(
                adapters_dir=adapters_dir,
                base_dir=base_dir,
                home=home,
                env=env,
                save=True,
            )
        finally:
            with _refresh_lock:
                _refresh_in_flight.discard(cache_key)
                _refresh_threads.pop(cache_key, None)

    t = threading.Thread(target=_run, name="subway-manifest-sources-refresh", daemon=True)
    with _refresh_lock:
        _refresh_threads[cache_key] = t
    t.start()
    return t


def _cached_roots(cache: Mapping[str, Any]) -> list[str]:
    roots: list[str] = []
    sources = cache.get("sources")
    if isinstance(sources, Mapping):
        for rec in sources.values():
            if isinstance(rec, Mapping):
                rec_roots = rec.get("roots")
                if isinstance(rec_roots, Sequence) and not isinstance(rec_roots, str):
                    roots.extend(str(r) for r in rec_roots)
    return roots


def get_sources(
    *,
    adapters_dir: str | None = None,
    base_dir: str | None = None,
    home: str | None = None,
    env: Mapping[str, str] | None = None,
    block: bool = False,
    max_age_s: float = DEFAULT_MAX_AGE_S,
) -> dict[str, Any]:
    """Return discovered sources, using cache when fresh and refreshing in background when stale."""
    cached = load_sources_cache(base_dir)
    if cached is not None:
        updated_at = float(cached.get("updated_at") or 0.0)
        age = time.time() - updated_at
        current_stamp = discovery_stamp(
            adapters_dir=adapters_dir,
            base_dir=base_dir,
            roots=_cached_roots(cached),
        )
        cached_stamp = cached.get("stamp")
        is_fresh = (cached_stamp == current_stamp) and (age <= max_age_s)
        if is_fresh:
            return cached
        if not block:
            refresh_sources_background(
                adapters_dir=adapters_dir,
                base_dir=base_dir,
                home=home,
                env=env,
            )
            return cached
        return discover_sources(
            adapters_dir=adapters_dir,
            base_dir=base_dir,
            home=home,
            env=env,
            save=True,
        )

    if block:
        return discover_sources(
            adapters_dir=adapters_dir,
            base_dir=base_dir,
            home=home,
            env=env,
            save=True,
        )

    refresh_sources_background(
        adapters_dir=adapters_dir,
        base_dir=base_dir,
        home=home,
        env=env,
    )
    return {
        "version": 1,
        "stamp": [],
        "updated_at": 0.0,
        "sources": {},
    }


VALID_STATUSES = ("active", "changed", "missing", "discovered-without-reader")


class UnknownSourceError(ValueError):
    def __init__(self, source_id: str, available: list[str] | None = None):
        self.source_id = source_id
        self.available = list(available or [])
        super().__init__(
            f"Unknown source {source_id!r}. Available sources: {', '.join(self.available) if self.available else '(none)'}"
        )


def _live_sources(*, base_dir=None, adapters_dir=None, block=False):
    payload = get_sources(adapters_dir=adapters_dir, base_dir=base_dir, block=block)
    sources = payload.get("sources", {}) if isinstance(payload, dict) else {}
    if not isinstance(sources, dict):
        sources = {}
    return sources


def list_source_ids(*, base_dir=None, adapters_dir=None, status=None, block=False):
    sources = _live_sources(base_dir=base_dir, adapters_dir=adapters_dir, block=block)
    ids = []
    for sid, rec in sources.items():
        if status is not None and rec.get("status") != status:
            continue
        ids.append(sid)
    return sorted(ids)


def get_source(source_id, *, base_dir=None, adapters_dir=None, block=False):
    sources = _live_sources(base_dir=base_dir, adapters_dir=adapters_dir, block=block)
    if source_id not in sources:
        raise UnknownSourceError(source_id, available=sorted(sources.keys()))
    return dict(sources[source_id])


def mark_status(source_id, status, *, base_dir=None, adapters_dir=None, save=True):
    if status not in VALID_STATUSES:
        raise ValueError(f"invalid status {status!r}")
    sources = _live_sources(base_dir=base_dir, adapters_dir=adapters_dir, block=False)
    # prefer cache loaded mutably
    payload = get_sources(adapters_dir=adapters_dir, base_dir=base_dir, block=False)
    srcs = payload.get("sources", {}) if isinstance(payload, dict) else {}
    if source_id not in srcs:
        raise UnknownSourceError(source_id, available=sorted(srcs.keys()))
    rec = srcs[source_id]
    rec["status"] = status
    if save:
        save_sources_cache(payload, base_dir=base_dir)
    return dict(rec)


def _merge_unique(existing, new):
    return sorted(set(existing or []) | set(new or []))


def record_read(source_id, *, status=None, fields_seen=(), kinds_seen=(), unknown_kinds=(), capabilities=(), base_dir=None, adapters_dir=None, save=True):
    payload = get_sources(adapters_dir=adapters_dir, base_dir=base_dir, block=False)
    srcs = payload.get("sources", {}) if isinstance(payload, dict) else {}
    if source_id not in srcs:
        raise UnknownSourceError(source_id, available=sorted(srcs.keys()))
    rec = srcs[source_id]
    prior_fields = list(rec.get("fields_seen", []) or [])
    new_fields = list(fields_seen or [])
    rec["fields_seen"] = _merge_unique(prior_fields, new_fields)
    rec["kinds_seen"] = _merge_unique(rec.get("kinds_seen", []), kinds_seen)
    rec["capabilities"] = _merge_unique(rec.get("capabilities", []), capabilities)

    uk = rec.get("unknown_kinds", {})
    if not isinstance(uk, dict):
        uk = {}
    if isinstance(unknown_kinds, Mapping):
        for k, v in unknown_kinds.items():
            uk[k] = uk.get(k, 0) + int(v)
    else:
        for k in unknown_kinds:
            uk[k] = uk.get(k, 0) + 1
    rec["unknown_kinds"] = uk

    if status is not None:
        if status not in VALID_STATUSES:
            raise ValueError(f"invalid status {status!r}")
        rec["status"] = status
    else:
        if new_fields and prior_fields and not set(new_fields).issubset(set(prior_fields)):
            rec["status"] = "changed"
        elif not prior_fields:
            rec["status"] = "active"
        else:
            if rec.get("status") not in VALID_STATUSES:
                rec["status"] = "active"

    if save:
        save_sources_cache(payload, base_dir=base_dir)
    return dict(rec)


def query_sources(*, base_dir=None, adapters_dir=None, block=False, status=None, store_kind=None, **capabilities):
    sources = _live_sources(base_dir=base_dir, adapters_dir=adapters_dir, block=block)
    out = []
    for sid, rec in sources.items():
        r = dict(rec)
        r.setdefault("id", sid)
        if status is not None and r.get("status") != status:
            continue
        if store_kind is not None and r.get("store_kind") != store_kind:
            continue
        ok = True
        for cap, want in capabilities.items():
            caps_list = r.get("capabilities", []) or []
            if isinstance(want, bool):
                present = cap in caps_list
                if want and not present:
                    ok = False
                    break
                if (not want) and present:
                    ok = False
                    break
            else:
                field = r.get(cap)
                if isinstance(field, list):
                    if not (want in field):
                        ok = False
                        break
                else:
                    if field != want:
                        ok = False
                        break
        if ok:
            out.append(r)
    out.sort(key=lambda x: x.get("id", ""))
    return out


def user_sources_dir(base_dir: str | None = None) -> str:
    return os.path.join(_resolve_base_dir(base_dir), "manifest_sources.d")


def _atomic_write_json(path: str, data: Any) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def normalize_user_source(spec: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(spec, Mapping):
        raise ValueError("spec must be a mapping")
    sid = spec.get("id")
    if not isinstance(sid, str) or not sid.strip():
        raise ValueError("id must be a non-empty string")
    sid = sid.strip()

    fmt = spec.get("format")
    store = spec.get("store") if isinstance(spec.get("store"), Mapping) else {}
    if fmt is None and isinstance(store, Mapping):
        fmt = store.get("kind")
    if not isinstance(fmt, str) or fmt.lower() not in ("jsonl", "json", "sqlite"):
        raise ValueError("format must be jsonl, json, or sqlite")
    fmt = fmt.lower()

    path_raw = spec.get("path")
    if path_raw is None:
        path_raw = spec.get("paths")
    if path_raw is None and isinstance(store, Mapping):
        path_raw = store.get("path")
    if isinstance(path_raw, str):
        if not path_raw.strip():
            raise ValueError("path must be non-empty")
        paths = [path_raw]
    elif isinstance(path_raw, Sequence) and not isinstance(path_raw, (str, bytes)):
        paths = [p for p in path_raw if isinstance(p, str) and p.strip()]
        if not paths or len(paths) != len([p for p in path_raw if isinstance(p, str)]):
            # require all entries non-empty strings
            pass
        if not path_raw or not all(isinstance(p, str) and p.strip() for p in path_raw):
            raise ValueError("path must be non-empty str or list of non-empty strs")
        paths = [p for p in path_raw if isinstance(p, str)]
    else:
        raise ValueError("path must be non-empty str or list of strs")

    field_map_raw = spec.get("field_map", {})
    if field_map_raw is None:
        field_map_raw = {}
    if not isinstance(field_map_raw, Mapping):
        raise ValueError("field_map must be a dict")
    field_map: dict[str, str] = {}
    for k, v in field_map_raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError("field_map keys and values must be strings")
        field_map[k] = v

    caps_raw = spec.get("capabilities", [])
    if caps_raw is None:
        caps_raw = []
    if isinstance(caps_raw, str):
        caps = [caps_raw]
    elif isinstance(caps_raw, Sequence):
        caps = [str(c) for c in caps_raw]
    else:
        caps = []

    table = spec.get("table", store.get("table") if isinstance(store, Mapping) else None)
    query = spec.get("query", store.get("query") if isinstance(store, Mapping) else None)

    descriptor: dict[str, Any] = {
        "id": sid,
        "user_defined": True,
        "store": {"kind": fmt, "path": paths},
        "field_map": field_map,
        "capabilities": caps,
    }
    if table is not None:
        descriptor["table"] = table
    if query is not None:
        descriptor["query"] = query
    return descriptor


def register_user_source(spec: Mapping[str, Any], *, base_dir: str | None = None) -> dict[str, Any]:
    desc = normalize_user_source(spec)
    sid = desc["id"]
    if "/" in sid or "\\" in sid or ".." in sid or os.path.basename(sid) != sid:
        raise ValueError("id must not contain path separators or '..'")
    if not sid or sid in (".", ".."):
        raise ValueError("invalid id")
    d = user_sources_dir(base_dir)
    os.makedirs(d, exist_ok=True)
    target = os.path.join(d, sid + ".json")
    _atomic_write_json(target, desc)
    return desc


def remove_user_source(source_id: str, *, base_dir: str | None = None) -> bool:
    if not isinstance(source_id, str) or not source_id.strip():
        return False
    # guard traversal
    if "/" in source_id or "\\" in source_id or ".." in source_id or os.path.basename(source_id) != source_id:
        return False
    target = os.path.join(user_sources_dir(base_dir), source_id + ".json")
    if os.path.isfile(target):
        try:
            os.remove(target)
            return True
        except OSError:
            return False
    return False


def extract_dotted(record: Mapping[str, Any], dotted_path: str, default: Any = None) -> Any:
    cur: Any = record
    for part in str(dotted_path).split("."):
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            return default
    return cur


def map_record_fields(record: Mapping[str, Any], field_map: Mapping[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not isinstance(record, Mapping) or not isinstance(field_map, Mapping):
        return out
    for canon, dotted in field_map.items():
        if not isinstance(dotted, str):
            continue
        # only include present fields (extract_dotted can't distinguish missing vs None well;
        # spec says skip missing optional paths cleanly -> use sentinel)
        sentinel = object()
        val = extract_dotted(record, dotted, default=sentinel)
        if val is not sentinel:
            out[canon] = val
    return out



class SourceCatalog:
    def __init__(self, base_dir=None, adapters_dir=None):
        self.base_dir = base_dir
        self.adapters_dir = adapters_dir

    def discover(self, save=True):
        return discover_sources(adapters_dir=self.adapters_dir, base_dir=self.base_dir, save=save)

    def list_ids(self, status=None, block=False):
        return list_source_ids(base_dir=self.base_dir, adapters_dir=self.adapters_dir, status=status, block=block)

    def get(self, source_id, block=False):
        return get_source(source_id, base_dir=self.base_dir, adapters_dir=self.adapters_dir, block=block)

    def mark_status(self, source_id, status, save=True):
        return mark_status(source_id, status, base_dir=self.base_dir, adapters_dir=self.adapters_dir, save=save)

    def record_read(self, source_id, **kwargs):
        kwargs.setdefault("base_dir", self.base_dir)
        kwargs.setdefault("adapters_dir", self.adapters_dir)
        return record_read(source_id, **kwargs)

    def query(self, *, block=False, status=None, store_kind=None, **capabilities):
        return query_sources(base_dir=self.base_dir, adapters_dir=self.adapters_dir, block=block, status=status, store_kind=store_kind, **capabilities)
