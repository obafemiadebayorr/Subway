"""Unified provider and account registry for Subway.

Seeds from ``providers/install_catalog.json``, merges passive discovery from
``providers/discover.py`` and user profiles from ``providers/profiles.py``,
and caches results using a filesystem stat stamp (no background polling).
"""

from __future__ import annotations

import copy
import hashlib
import json
import glob
import os
from pathlib import Path
import re
import shutil
import threading
from typing import Any

from providers import discover, profiles

CATALOG_PATH: Path = Path(__file__).resolve().with_name("install_catalog.json")
USAGE_DIR: Path = Path(__file__).resolve().parent.parent / "usage"
SUBWAY_DIR: Path | str | None = None

_LOCK = threading.RLock()
_CACHE: dict[tuple[str, str, str, str], dict[str, Any]] = {}

_GENERIC_DIR_NAMES = frozenset(
    {
        "config",
        "share",
        "local",
        "agent",
        "bin",
        "library",
        "application support",
        "roaming",
        "appdata",
    }
)
_NON_READER_USAGE_MODULES = frozenset({"__init__", "budget"})
_SELF_IDS = frozenset({"subway", "subway-context"})


def _is_self(name: str) -> bool:
    """Subway's own folders (subway, subway-context, subway-mp, ...) are never a provider."""
    n = str(name or "").strip().lower().lstrip(".")
    return n in _SELF_IDS or n.startswith(("subway-", "subway_"))
_DISCOVERED_SKILL_FOLDERS: tuple[tuple[str, str], ...] = (
    ("skills", "skill"),
    ("agents", "agent"),
    ("commands", "command"),
    ("rules", "rule"),
    ("plugins", "plugin"),
)
_DISCOVERED_AUTH_FILENAMES: tuple[str, ...] = (
    "auth.json",
    "credentials.json",
    ".credentials.json",
    "credentials",
    "oauth_creds.json",
)


def _abspath_str(path: str | Path) -> str:
    return os.path.abspath(str(path))


def _normkey(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _resolve_home(home_dir: str | Path | None = None) -> Path:
    if home_dir is not None and str(home_dir).strip():
        return Path(_abspath_str(home_dir))
    env_home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
    if env_home and env_home.strip():
        return Path(_abspath_str(env_home))
    return Path(_abspath_str(Path.home()))


def _resolve_subway_dir(
    subway_dir: str | Path | None = None,
    home: Path | None = None,
) -> Path:
    if subway_dir is not None and str(subway_dir).strip():
        return Path(_abspath_str(subway_dir))
    if SUBWAY_DIR is not None and str(SUBWAY_DIR).strip():
        return Path(_abspath_str(SUBWAY_DIR))
    prof_dir = getattr(profiles, "SUBWAY_DIR", None)
    prof_import = getattr(profiles, "_IMPORT_SUBWAY_DIR", None)
    if prof_dir is not None and prof_dir != prof_import:
        return Path(_abspath_str(prof_dir))
    env_dir = os.environ.get("SUBWAY_DIR")
    if env_dir and env_dir.strip():
        return Path(_abspath_str(env_dir))
    resolved_home = home if home is not None else _resolve_home(None)
    return Path(_abspath_str(resolved_home / ".subway"))


def _expand_path(raw: str, home: Path) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if s == "~":
        return _abspath_str(home)
    if s.startswith("~/") or s.startswith("~\\"):
        parts = [p for p in re.split(r"[\\/]+", s[2:]) if p]
        return _abspath_str(home.joinpath(*parts))
    if os.path.isabs(s) or re.match(r"^[A-Za-z]:[\\/]", s):
        return _abspath_str(s)
    parts = [p for p in re.split(r"[\\/]+", s) if p]
    return _abspath_str(home.joinpath(*parts))


def _expand_auth_candidates(
    auth_paths: list[str],
    provider_homes: list[str],
    home: Path,
    extra_homes: list[str] | None = None,
) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()
    all_homes = list(provider_homes)
    if extra_homes:
        for eh in extra_homes:
            if eh and eh not in all_homes:
                all_homes.append(eh)

    default_primary = provider_homes[0] if provider_homes else ""
    norm_primary = _normkey(default_primary) if default_primary else ""

    def _add(p: str) -> None:
        if not p:
            return
        nk = _normkey(p)
        if nk not in seen:
            seen.add(nk)
            candidates.append(p)

    for raw in auth_paths:
        s = str(raw or "").strip()
        if not s or s.lower() == "keychain":
            continue
        if s.startswith("~/") or s.startswith("~\\") or os.path.isabs(s) or re.match(r"^[A-Za-z]:[\\/]", s):
            expanded = _expand_path(s, home)
            _add(expanded)
            if norm_primary and extra_homes:
                norm_exp = _normkey(expanded)
                prefix = norm_primary + os.sep
                if norm_exp.startswith(prefix):
                    rel_tail = expanded[len(default_primary) :].lstrip("/\\")
                    rel_parts = [pt for pt in re.split(r"[\\/]+", rel_tail) if pt]
                    for eh in extra_homes:
                        if eh:
                            _add(_abspath_str(Path(eh).joinpath(*rel_parts)))
            if extra_homes and (s.startswith("~/") or s.startswith("~\\")):
                for eh in extra_homes:
                    if eh:
                        _add(_expand_path(s, Path(eh)))
        else:
            rel_parts = [pt for pt in re.split(r"[\\/]+", s) if pt]
            bases = all_homes if all_homes else [_abspath_str(home)]
            for base in bases:
                _add(_abspath_str(Path(base).joinpath(*rel_parts)))
    return candidates


def _hue_for_id(provider_id: str, raw_hue: Any = None) -> int:
    if isinstance(raw_hue, (int, float)) and not isinstance(raw_hue, bool):
        return max(0, min(360, int(round(raw_hue))))
    digest = hashlib.sha256(provider_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:2], "big") % 360


def _display_name(provider_id: str) -> str:
    parts = [p for p in re.split(r"[-_.]+", provider_id.strip()) if p]
    return " ".join(p.capitalize() for p in parts) or provider_id


def _usage_spec(provider_id: str, catalog_entry: dict[str, Any] | None = None) -> dict[str, Any]:
    reader: str | None = None
    if catalog_entry and isinstance(catalog_entry.get("usage_reader"), str):
        val = catalog_entry["usage_reader"].strip()
        reader = val or None
    elif (
        provider_id
        and provider_id not in _NON_READER_USAGE_MODULES
        and re.match(r"^[A-Za-z0-9_]+$", provider_id)
        and (USAGE_DIR / f"{provider_id}.py").is_file()
    ):
        reader = provider_id
    return {"reader": reader, "windows": ["5h", "week"]}


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _dir_mtime(path: Path) -> int | None:
    try:
        st = path.stat()
        return int(st.st_mtime_ns)
    except OSError:
        return None


def _home_tree_stamp(home: Path, extra_dirs: tuple[str, ...] = ()) -> tuple[tuple[str, int | None], ...]:
    roots = [
        home,
        home / ".config",
        home / ".local" / "share",
        home / ".local" / "bin",
    ]
    seen = {_normkey(p) for p in roots}
    for d in extra_dirs:
        if d:
            nk = _normkey(d)
            if nk not in seen:
                seen.add(nk)
                roots.append(Path(d))
    return tuple((_normkey(p), _dir_mtime(p)) for p in roots)


def cache_stamp(
    home_dir: str | Path | None = None,
    subway_dir: str | Path | None = None,
) -> tuple[Any, ...]:
    """Return the current stat stamp for (catalog, profiles, discovered_providers)."""
    home = _resolve_home(home_dir)
    sdir = _resolve_subway_dir(subway_dir, home)
    cat_path = Path(_abspath_str(CATALOG_PATH))
    prof_path = sdir / "providers.profiles.json"
    disc_path = sdir / "discovered_providers.json"
    return (
        _file_stamp(cat_path),
        _file_stamp(prof_path),
        _file_stamp(disc_path),
    )


def clear_cache() -> None:
    """Clear the in-memory registry cache."""
    with _LOCK:
        _CACHE.clear()


def _load_catalog(cat_path: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads(cat_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = raw.get("providers") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return []
    return [dict(item) for item in items if isinstance(item, dict) and str(item.get("key") or "").strip()]


def _read_discovered_file(disc_path: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads(disc_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(raw, dict):
        items = raw.get("providers")
    elif isinstance(raw, list):
        items = raw
    else:
        items = None
    if not isinstance(items, list):
        return []
    return [dict(d) for d in items if isinstance(d, dict) and str(d.get("id") or "").strip()]


def _run_live_discover(home: Path, sdir: Path, effective_path: str) -> list[dict[str, Any]]:
    with discover._LOCK:
        orig_subway_dir = discover._subway_dir
        try:
            discover._subway_dir = lambda: sdir  # type: ignore[assignment]
            return discover.discover_providers(
                force=True,
                home_dir=home,
                path_env=effective_path,
            )
        except Exception:
            return []
        finally:
            discover._subway_dir = orig_subway_dir  # type: ignore[assignment]


def _collect_discovered(
    home: Path,
    sdir: Path,
    effective_path: str,
    *,
    force: bool,
    had_cached_entry: bool,
    home_changed: bool,
) -> list[dict[str, Any]]:
    disc_path = sdir / "discovered_providers.json"
    existed_before = disc_path.is_file()
    file_items = _read_discovered_file(disc_path) if existed_before else []

    if not force and existed_before and had_cached_entry and not home_changed:
        return file_items

    if not existed_before:
        return _run_live_discover(home, sdir, effective_path)

    # disc_path existed before (e.g. pre-seeded or prior run) and either this is
    # our first build, home changed, or force=True. Merge live discovery without
    # discarding pre-seeded entries when force is False.
    if force:
        return _run_live_discover(home, sdir, effective_path)

    # Probe live roots without clobbering pre-seeded disc_path if live scan adds nothing.
    with discover._LOCK:
        orig_save = discover._save_registry
        try:
            discover._save_registry = lambda _data: None  # type: ignore[assignment]
            live_items = discover.discover_providers(
                force=True,
                home_dir=home,
                path_env=effective_path,
            )
        except Exception:
            live_items = []
        finally:
            discover._save_registry = orig_save  # type: ignore[assignment]

    merged_by_id: dict[str, dict[str, Any]] = {
        str(d["id"]).strip(): dict(d) for d in file_items if str(d.get("id") or "").strip()
    }
    added_live = False
    for item in live_items:
        did = str(item.get("id") or "").strip()
        if not did:
            continue
        if did not in merged_by_id:
            added_live = True
        merged_by_id[did] = dict(item)

    merged = sorted(merged_by_id.values(), key=lambda d: str(d.get("id") or ""))
    if added_live:
        with discover._LOCK:
            orig_subway_dir = discover._subway_dir
            try:
                discover._subway_dir = lambda: sdir  # type: ignore[assignment]
                discover._save_registry(merged)
            except Exception:
                pass
            finally:
                discover._subway_dir = orig_subway_dir  # type: ignore[assignment]
    return merged


def _load_profiles_safe(sdir: Path) -> list[dict[str, Any]]:
    try:
        return profiles.list_profiles(subway_dir=sdir)
    except Exception:
        return []


def _binary_installed(bin_name: str, home: Path, effective_path: str) -> bool:
    b = str(bin_name or "").strip()
    if not b:
        return False
    if os.path.isabs(b) or re.match(r"^[A-Za-z]:[\\/]", b):
        return os.path.isfile(b)
    # Same override the binary finders honour (CLAUDE_BIN, AGY_BIN, CURSOR_AGENT_BIN ...): a program
    # pointed to explicitly is installed even when it isn't on PATH.
    env_bin = os.environ.get(re.sub(r"[^A-Za-z0-9]", "_", b).upper() + "_BIN")
    if env_bin and os.path.isfile(env_bin):
        return True
    if effective_path:
        if shutil.which(b, path=effective_path) is not None:
            return True
    local_bin = home / ".local" / "bin"
    if local_bin.is_dir():
        if shutil.which(b, path=str(local_bin)) is not None:
            return True
    return False


def _bundle_installed(patterns: Any, home: Path) -> bool:
    """A CLI bundled inside another program (the Claude Code editor extension ships `claude`, or
    `claude.exe` on Windows) counts as installed. Patterns are globs under ~ (the given home)."""
    for raw in patterns or []:
        pat = str(raw or "").strip()
        if not pat:
            continue
        pat = str(home) + pat[1:] if pat.startswith("~") else pat
        for cand in (pat, pat + ".exe"):
            if any(os.path.isfile(p) for p in glob.glob(cand)):
                return True
    return False


def _app_installed(apps: Any, dirs: Any, home: Path, system: str | None = None) -> bool:
    """A desktop app counts as installed: macOS app bundles, Windows Programs folders, Linux /opt or share.

    System-wide folders are checked only for the real home; a sandboxed home (tests, another user) sees
    just the app folders under it."""
    import platform
    system = system or platform.system()
    try:  # the account's home from the user database; $HOME may point at a sandbox
        import pwd
        account_home = pwd.getpwuid(os.getuid()).pw_dir
    except Exception:  # Windows: no pwd module
        account_home = str(Path.home())
    real_home = os.path.realpath(str(home)) == os.path.realpath(account_home)
    app_names = [str(a) for a in (apps or []) if str(a or "").strip()]
    dir_names = [str(d) for d in (dirs or []) if str(d or "").strip()]
    roots: list[str] = []
    if system == "Darwin":
        for a in app_names:
            roots += ([os.path.join("/Applications", a)] if real_home else []) + [str(home / "Applications" / a)]
    elif system == "Windows":
        for d in dir_names:
            for env in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
                base = os.environ.get(env) if real_home else None
                if base:
                    roots.append(os.path.join(base, "Programs", d) if env == "LOCALAPPDATA" else os.path.join(base, d))
    else:
        for d in dir_names:
            roots += ([os.path.join("/opt", d), os.path.join("/usr/share", d)] if real_home else []) + [
                str(home / ".local" / "share" / d)]
    return any(os.path.isdir(r) for r in roots)


def _slug_dir_name(path_str: str) -> str:
    name = os.path.basename(path_str.rstrip("/\\")).lstrip(".")
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug or slug in _GENERIC_DIR_NAMES:
        return ""
    return slug


def _dedupe_paths(paths: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for p in paths:
        if not p:
            continue
        nk = _normkey(p)
        if nk not in seen:
            seen.add(nk)
            out.append(p)
    return out


def _dedupe_skill_dirs(pairs: list[list[str]]) -> list[list[str]]:
    out: list[list[str]] = []
    seen: set[tuple[str, str]] = set()
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            continue
        d = str(pair[0] or "").strip()
        k = str(pair[1] or "").strip()
        if not d or not k:
            continue
        key = (_normkey(d), k)
        if key not in seen:
            seen.add(key)
            out.append([d, k])
    return out


def _build_registry(
    home: Path,
    sdir: Path,
    effective_path: str,
    cat_path: Path,
    *,
    force: bool,
    had_cached_entry: bool,
    home_changed: bool,
) -> tuple[list[dict[str, Any]], dict[str, str], tuple[str, ...]]:
    catalog_entries = _load_catalog(cat_path)
    discovered_entries = _collect_discovered(
        home,
        sdir,
        effective_path,
        force=force,
        had_cached_entry=had_cached_entry,
        home_changed=home_changed,
    )
    profile_entries = _load_profiles_safe(sdir)

    by_id: dict[str, dict[str, Any]] = {}
    catalog_raw_by_id: dict[str, dict[str, Any]] = {}
    alias_to_id: dict[str, str] = {}
    home_norm_to_id: dict[str, str] = {}
    ordered_catalog_ids: list[str] = []

    for raw in catalog_entries:
        pid = str(raw["key"]).strip().lower()
        if not pid or pid in by_id:
            continue
        ordered_catalog_ids.append(pid)
        catalog_raw_by_id[pid] = raw
        alias_to_id[pid] = pid

        raw_homes = [str(h) for h in (raw.get("homes") or []) if str(h or "").strip()]
        homes = _dedupe_paths([_expand_path(h, home) for h in raw_homes])

        raw_skills = raw.get("skills_dirs") or []
        skills_dirs = _dedupe_skill_dirs(
            [
                [_expand_path(str(item[0]), home), str(item[1]).strip()]
                for item in raw_skills
                if isinstance(item, (list, tuple)) and len(item) >= 2 and str(item[0] or "").strip()
            ]
        )

        raw_mcp = [str(m) for m in (raw.get("mcp_files") or []) if str(m or "").strip()]
        mcp_files = _dedupe_paths([_expand_path(m, home) for m in raw_mcp])

        for h in homes:
            nh = _normkey(h)
            home_norm_to_id.setdefault(nh, pid)

        primary_home = homes[0] if homes else ""
        accounts: list[dict[str, Any]] = [
            {
                "id": "default",
                "name": "Default",
                "home_dir": primary_home,
                "profile_id": None,
                "default": True,
            }
        ]

        by_id[pid] = {
            "id": pid,
            "name": str(raw.get("name") or _display_name(pid)),
            "kind": "catalog",
            "hue": _hue_for_id(pid, raw.get("hue")),
            "installed": False,
            "signed_in": False,
            "homes": homes,
            "skills_dirs": skills_dirs,
            "mcp_files": mcp_files,
            "usage": _usage_spec(pid, raw),
            "accounts": accounts,
            "bin": str(raw.get("bin") or "").strip(),
            "tier": str(raw.get("tier") or "").strip(),
            "needs_account": bool(raw.get("needs_account", True)),
        }

    # Register non-colliding secondary aliases from bin, optional aliases field, and home slugs.
    for pid in ordered_catalog_ids:
        raw = catalog_raw_by_id[pid]
        entry = by_id[pid]
        cand_aliases: list[str] = []
        bin_slug = re.sub(r"[^a-z0-9]+", "-", os.path.basename(entry["bin"]).lower()).strip("-")
        if bin_slug:
            cand_aliases.append(bin_slug)
        for a in raw.get("aliases") or []:
            sa = str(a or "").strip().lower()
            if sa:
                cand_aliases.append(sa)
        for h in entry["homes"]:
            h_slug = _slug_dir_name(h)
            if h_slug:
                cand_aliases.append(h_slug)
        for alias in cand_aliases:
            if alias not in by_id:
                alias_to_id.setdefault(alias, pid)

    # Track discovered evidence attached to catalog entries.
    discovered_evidence: dict[str, dict[str, bool]] = {}
    ordered_discovered_ids: list[str] = []

    def _match_catalog_for_discovered(did: str, root_abs: str) -> str | None:
        if did in by_id:
            return did
        if did in alias_to_id:
            return alias_to_id[did]
        # A variant folder of a known provider (kimi-code -> kimi) is that provider, not a new one.
        for cid in by_id:
            if did.startswith(cid + "-") or did.startswith(cid + "_"):
                return cid
        if root_abs:
            nr = _normkey(root_abs)
            if nr in home_norm_to_id:
                return home_norm_to_id[nr]
            for nh, owner_id in home_norm_to_id.items():
                if nr.startswith(nh + os.sep):
                    return owner_id
        return None

    for d in discovered_entries:
        did = str(d.get("id") or "").strip().lower()
        if not did or _is_self(did):
            continue
        raw_root = str(d.get("root") or "").strip()
        root_abs = _expand_path(raw_root, home) if raw_root else ""
        if root_abs and _is_self(os.path.basename(root_abs.rstrip("/\\"))):
            continue

        matched_id = _match_catalog_for_discovered(did, root_abs)
        mcp_info = d.get("mcp") if isinstance(d.get("mcp"), dict) else None
        mcp_cfg = _expand_path(str(mcp_info["config"]), home) if mcp_info and mcp_info.get("config") else ""
        has_active_session = bool(d.get("store") or d.get("loopback"))

        if matched_id is not None:
            target = by_id[matched_id]
            if root_abs:
                target["homes"] = _dedupe_paths(target["homes"] + [root_abs])
                if not target["accounts"][0]["home_dir"]:
                    target["accounts"][0]["home_dir"] = root_abs
            if mcp_cfg:
                target["mcp_files"] = _dedupe_paths(target["mcp_files"] + [mcp_cfg])
            ev = discovered_evidence.setdefault(matched_id, {"installed": False, "active": False})
            ev["installed"] = True
            if has_active_session:
                ev["active"] = True
            alias_to_id.setdefault(did, matched_id)
            continue

        if did in by_id:
            continue

        ordered_discovered_ids.append(did)
        alias_to_id[did] = did
        disc_homes = [root_abs] if root_abs else []
        if root_abs:
            home_norm_to_id.setdefault(_normkey(root_abs), did)
        disc_skills = (
            [[_abspath_str(Path(root_abs) / folder), kind] for folder, kind in _DISCOVERED_SKILL_FOLDERS]
            if root_abs
            else []
        )
        disc_mcp_cands = [mcp_cfg] if mcp_cfg else []
        if root_abs:
            disc_mcp_cands.append(_abspath_str(Path(root_abs) / "mcp.json"))
        disc_mcp = _dedupe_paths(disc_mcp_cands)

        disc_auth_exists = False
        if root_abs and os.path.isdir(root_abs):
            disc_auth_exists = any((Path(root_abs) / fn).is_file() for fn in _DISCOVERED_AUTH_FILENAMES)

        by_id[did] = {
            "id": did,
            "name": str(d.get("name") or _display_name(did)),
            "kind": "discovered",
            "hue": _hue_for_id(did),
            "installed": True,
            "signed_in": bool(has_active_session or disc_auth_exists),
            "homes": disc_homes,
            "skills_dirs": _dedupe_skill_dirs(disc_skills),
            "mcp_files": disc_mcp,
            "usage": _usage_spec(did),
            "accounts": [
                {
                    "id": "default",
                    "name": "Default",
                    "home_dir": root_abs,
                    "profile_id": None,
                    "default": True,
                }
            ],
            "bin": "",
            "tier": "",
            "needs_account": True,
        }

    # Merge enabled user profiles from providers/profiles.py.
    ordered_profile_ids: list[str] = []
    profile_signed_in_by_provider: dict[str, bool] = {}
    profile_installed_by_provider: dict[str, bool] = {}

    for prof in profile_entries:
        if not isinstance(prof, dict):
            continue
        if not bool(prof.get("enabled", True)):
            continue
        prof_id = str(prof.get("id") or "").strip()
        if not prof_id:
            continue
        prof_name = str(prof.get("name") or prof_id).strip() or prof_id
        raw_base = str(prof.get("base_provider") or "custom").strip().lower() or "custom"
        raw_prof_home = str(prof.get("home_dir") or "").strip() or str(prof.get("shadow_home_dir") or "").strip()
        prof_home = _expand_path(raw_prof_home, home) if raw_prof_home else ""
        prof_bin = str(prof.get("binary_path") or "").strip()
        prof_bin_expanded = _expand_path(prof_bin, home) if (prof_bin.startswith("~") or os.path.isabs(prof_bin)) else prof_bin
        auth_mode = str(prof.get("auth_mode") or "").strip().lower()
        has_api_key = bool(prof.get("has_api_key", False))
        base_url = str(prof.get("base_url") or "").strip()

        target_pid = None if raw_base == "custom" else alias_to_id.get(raw_base)
        if target_pid is not None and target_pid in by_id:
            target = by_id[target_pid]
            acct_home = prof_home or (target["homes"][0] if target["homes"] else "")
            if prof_home:
                target["homes"] = _dedupe_paths(target["homes"] + [prof_home])
            target["accounts"].append(
                {
                    "id": prof_id,
                    "name": prof_name,
                    "home_dir": acct_home,
                    "profile_id": prof_id,
                    "default": False,
                }
            )
            if (
                has_api_key
                or auth_mode == "none"
                or bool(base_url)
                or (prof_bin_expanded and _binary_installed(prof_bin_expanded, home, effective_path))
                or (prof_home and os.path.isdir(prof_home))
            ):
                profile_installed_by_provider[target_pid] = True
            if has_api_key or auth_mode == "none":
                profile_signed_in_by_provider[target_pid] = True
        else:
            custom_pid = prof_id.lower()
            if custom_pid in by_id:
                if by_id[custom_pid]["kind"] == "profile":
                    by_id[custom_pid]["accounts"].append(
                        {
                            "id": prof_id,
                            "name": prof_name,
                            "home_dir": prof_home,
                            "profile_id": prof_id,
                            "default": False,
                        }
                    )
                    if prof_home:
                        by_id[custom_pid]["homes"] = _dedupe_paths(by_id[custom_pid]["homes"] + [prof_home])
                    continue
                custom_pid = f"profile-{custom_pid}"

            ordered_profile_ids.append(custom_pid)
            alias_to_id[custom_pid] = custom_pid
            alias_to_id.setdefault(prof_id.lower(), custom_pid)
            custom_homes = [prof_home] if prof_home else []
            custom_skills = (
                [[_abspath_str(Path(prof_home) / folder), kind] for folder, kind in _DISCOVERED_SKILL_FOLDERS]
                if prof_home
                else []
            )
            custom_mcp = [_abspath_str(Path(prof_home) / "mcp.json")] if prof_home else []
            prof_auth_exists = bool(
                prof_home
                and os.path.isdir(prof_home)
                and any((Path(prof_home) / fn).is_file() for fn in _DISCOVERED_AUTH_FILENAMES)
            )
            if auth_mode == "api_key":
                custom_signed_in = has_api_key or prof_auth_exists
            else:
                custom_signed_in = bool(has_api_key or auth_mode in ("none", "") or base_url or prof_auth_exists)

            by_id[custom_pid] = {
                "id": custom_pid,
                "name": prof_name,
                "kind": "profile",
                "hue": _hue_for_id(custom_pid),
                "installed": True,
                "signed_in": custom_signed_in,
                "homes": custom_homes,
                "skills_dirs": _dedupe_skill_dirs(custom_skills),
                "mcp_files": _dedupe_paths(custom_mcp),
                "usage": _usage_spec(custom_pid),
                "accounts": [
                    {
                        "id": prof_id,
                        "name": prof_name,
                        "home_dir": prof_home,
                        "profile_id": prof_id,
                        "default": True,
                    }
                ],
                "bin": prof_bin_expanded,
                "tier": "custom",
                "needs_account": auth_mode not in ("none", ""),
            }

    # Compute installed and signed_in for catalog entries.
    watched_dirs: list[str] = []
    for pid in ordered_catalog_ids:
        entry = by_id[pid]
        raw = catalog_raw_by_id[pid]
        raw_auth_paths = [str(p) for p in (raw.get("auth_paths") or []) if str(p or "").strip()]
        acct_homes = [str(a.get("home_dir") or "") for a in entry["accounts"] if a.get("home_dir")]
        auth_candidates = _expand_auth_candidates(raw_auth_paths, entry["homes"], home, extra_homes=acct_homes)

        has_auth_file = any(os.path.isfile(p) for p in auth_candidates)
        has_home_dir = any(os.path.isdir(h) for h in entry["homes"])
        has_bin = (_binary_installed(entry["bin"], home, effective_path)
                   or _app_installed(raw.get("apps"), raw.get("app_dirs"), home)
                   or _bundle_installed(raw.get("bundles"), home))
        ev = discovered_evidence.get(pid) or {}
        has_prof_inst = profile_installed_by_provider.get(pid, False)
        has_prof_auth = profile_signed_in_by_provider.get(pid, False)

        # On the ground means the program (CLI or desktop app) is there. A leftover home folder or session store after an
        # uninstall is not an install.
        installed = bool(has_bin or has_prof_inst)
        needs_account = entry["needs_account"]
        signed_in = bool(
            has_auth_file
            or has_prof_auth
            or ev.get("active")
            or (installed and not needs_account)
        )
        entry["installed"] = installed
        entry["signed_in"] = signed_in
        watched_dirs.extend(entry["homes"])

    for did in ordered_discovered_ids:
        watched_dirs.extend(by_id[did]["homes"])
    for cpid in ordered_profile_ids:
        watched_dirs.extend(by_id[cpid]["homes"])

    all_ids = ordered_catalog_ids + sorted(ordered_discovered_ids) + ordered_profile_ids
    result = [by_id[pid] for pid in all_ids]
    return result, alias_to_id, tuple(_dedupe_paths(watched_dirs))


def _load_or_cached(
    *,
    home_dir: str | Path | None = None,
    subway_dir: str | Path | None = None,
    path_env: str | None = None,
    force: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    home = _resolve_home(home_dir)
    sdir = _resolve_subway_dir(subway_dir, home)
    effective_path = os.environ.get("PATH", "") if path_env is None else str(path_env)
    cat_path = Path(_abspath_str(CATALOG_PATH))
    prof_path = sdir / "providers.profiles.json"
    disc_path = sdir / "discovered_providers.json"

    cache_key = (
        _normkey(home),
        _normkey(sdir),
        effective_path,
        _normkey(cat_path),
    )

    with _LOCK:
        cached = _CACHE.get(cache_key)
        watched_dirs: tuple[str, ...] = cached["watched_dirs"] if cached else ()
        current_core = (
            _file_stamp(cat_path),
            _file_stamp(prof_path),
            _file_stamp(disc_path),
        )
        current_home = _home_tree_stamp(home, watched_dirs)

        if (
            not force
            and cached is not None
            and cached["core_stamp"] == current_core
            and cached["home_stamp"] == current_home
        ):
            return cached["data"], cached["aliases"]

        home_changed = cached is None or cached["home_stamp"] != current_home
        data, aliases, new_watched = _build_registry(
            home,
            sdir,
            effective_path,
            cat_path,
            force=force,
            had_cached_entry=cached is not None,
            home_changed=home_changed,
        )
        # Re-read stamps after build because live discovery may write discovered_providers.json.
        final_core = (
            _file_stamp(cat_path),
            _file_stamp(prof_path),
            _file_stamp(disc_path),
        )
        final_home = _home_tree_stamp(home, new_watched)
        _CACHE[cache_key] = {
            "core_stamp": final_core,
            "home_stamp": final_home,
            "watched_dirs": new_watched,
            "data": data,
            "aliases": aliases,
        }
        return data, aliases


def providers(
    home_dir: str | Path | None = None,
    subway_dir: str | Path | None = None,
    path_env: str | None = None,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Return all registered, discovered, and profile providers with accounts."""
    data, _ = _load_or_cached(
        home_dir=home_dir,
        subway_dir=subway_dir,
        path_env=path_env,
        force=force,
    )
    return copy.deepcopy(data)


def get(
    provider_id: str,
    home_dir: str | Path | None = None,
    subway_dir: str | Path | None = None,
    path_env: str | None = None,
    force: bool = False,
) -> dict[str, Any] | None:
    """Return a single provider dict by ID or alias, or None if unknown."""
    key = str(provider_id or "").strip().lower()
    if not key:
        return None
    data, aliases = _load_or_cached(
        home_dir=home_dir,
        subway_dir=subway_dir,
        path_env=path_env,
        force=force,
    )
    target_id = aliases.get(key, key)
    for entry in data:
        if entry["id"] == target_id:
            return copy.deepcopy(entry)
    return None


def accounts_for(
    provider_id: str,
    home_dir: str | Path | None = None,
    subway_dir: str | Path | None = None,
    path_env: str | None = None,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Return the list of accounts for ``provider_id``, or ``[]`` if unknown."""
    entry = get(
        provider_id,
        home_dir=home_dir,
        subway_dir=subway_dir,
        path_env=path_env,
        force=force,
    )
    if entry is None:
        return []
    return list(entry.get("accounts") or [])
