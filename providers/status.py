"""Provider health/sign-in status for the HUD Providers page.

Pure-ish: the binary lookup (``which``), command runner, and clock are
injectable so tests never touch real CLIs, network, or the real home dir
beyond files a test itself creates under a temp HOME.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from providers.setup import find_cli, load_catalog, update_command

DEFAULT_HEALTH_INTERVAL = 300
_KEYCHAIN = "keychain"

_LOCK = threading.RLock()
_CACHE: dict[str, dict[str, Any]] = {}


def _health_interval() -> float:
    """Cache TTL in seconds: settings key ``provider_health_interval`` or 300."""
    try:
        from hud_server import settings_api

        raw = settings_api.value("provider_health_interval")
    except Exception:
        return float(DEFAULT_HEALTH_INTERVAL)
    if isinstance(raw, bool) or raw is None:
        return float(DEFAULT_HEALTH_INTERVAL)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(DEFAULT_HEALTH_INTERVAL)
    return max(0.0, value)


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def _entry_for(key: str) -> dict[str, Any] | None:
    return next((e for e in load_catalog() if str(e.get("key") or "") == key), None)


def _resolve_auth_paths(raw: Any, home: str = "", homes: Any = None) -> list[str]:
    """Expand catalog auth_paths; remap ``~`` onto ``home`` when given (profiles).

    Relative auth paths (e.g. Vibe's ``auth.json``) are resolved against the
    provider's catalog ``homes`` plus the profile ``home``, matching how
    ``providers.registry`` expands them.
    """
    out: list[str] = []
    if not isinstance(raw, (list, tuple)):
        return out
    home = str(home or "")
    bases: list[str] = []
    if isinstance(homes, (list, tuple)):
        for h in homes:
            s = str(h or "").strip()
            if s:
                expanded = os.path.expanduser(s)
                if expanded not in bases:
                    bases.append(expanded)
    if home and home not in bases:
        bases.append(home)
    for item in raw:
        p = str(item or "")
        if not p:
            continue
        if p == _KEYCHAIN:
            out.append(p)
        elif home and (p == "~" or p.startswith("~/") or p.startswith("~\\")):
            rest = p[1:].lstrip("/\\")
            out.append(str(Path(home) / rest) if rest else home)
        elif not os.path.isabs(p) and not p.startswith("~"):
            for base in (bases or [os.path.expanduser("~")]):
                out.append(str(Path(base) / p))
        else:
            out.append(os.path.expanduser(p))
    return out


def _signed_in(auth_paths: list[str], has_api_key: bool = False) -> bool | None:
    if has_api_key:
        return True
    files = [p for p in auth_paths if p != _KEYCHAIN]
    if any(Path(p).exists() for p in files):
        return True
    if not files:
        return None  # no file signal (empty paths, or keychain-only)
    if _KEYCHAIN in auth_paths:
        return None  # credentials may live in the macOS Keychain; cannot rule out
    return False


def _run_version(path: str, version_args: list[str], runner: Callable) -> tuple[str, str]:
    """Return (version_first_line, failure_reason). Empty reason == success."""
    if not version_args:
        return "", ""
    try:
        result = runner(
            [path, *version_args],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return "", "version check timed out"
    except Exception:
        return "", "version check failed"
    if getattr(result, "returncode", None) not in (0, None):
        # A fake/model result without returncode is tolerated; a real nonzero is not.
        if getattr(result, "returncode", 0) != 0:
            return "", "version check failed"
    out = getattr(result, "stdout", "") or ""
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    lines = str(out).splitlines()
    return (lines[0].strip() if lines else ""), ""


def _status_for(
    *,
    cache_key: str,
    key: str,
    name: str,
    bin_name: str,
    version_args: Any,
    auth_paths: list[str],
    tier: str = "",
    needs_account: bool = False,
    login: str = "",
    login_command: Any = None,
    can_uninstall: bool = False,
    can_update: bool = False,
    docs: str = "",
    binary_path: str = "",
    has_api_key: bool = False,
    extra: dict[str, Any] | None = None,
    which: Callable[[str], str | None],
    runner: Callable,
    now_t: float,
    force: bool,
) -> dict[str, Any]:
    interval = _health_interval()
    if not force and interval > 0:
        with _LOCK:
            hit = _CACHE.get(cache_key)
            if hit is not None and now_t - float(hit.get("checked_at") or 0.0) < interval:
                return dict(hit)

    # Resolve the binary: an explicit profile binary_path wins.
    path: str | None = None
    installed = False
    explicit = str(binary_path or "").strip()
    if explicit:
        expanded = os.path.expanduser(explicit)
        if "/" in expanded or "\\" in expanded:
            path = expanded
            installed = Path(expanded).exists()
        else:
            path = which(expanded)
            installed = bool(path)
            if not installed:
                path = expanded
    else:
        found = find_cli(bin_name, which)
        path = found
        installed = bool(found)

    signed = _signed_in(auth_paths, has_api_key=has_api_key)
    version = ""
    health = "ok"
    reason = ""
    if not installed:
        health = "not_installed"
        reason = f"{name or key} is not installed"
        path = path if explicit else path  # which() result (None when missing)
    else:
        args = [str(a) for a in version_args] if isinstance(version_args, (list, tuple)) else []
        version, fail = _run_version(str(path), args, runner)
        if fail:
            health = "unavailable"
            reason = fail

    result: dict[str, Any] = {
        "key": key,
        "id": key,
        "name": name or key,
        "bin": bin_name,
        "tier": tier,
        "needs_account": bool(needs_account),
        "login": login,
        "login_command": [str(a) for a in login_command] if isinstance(login_command, (list, tuple)) else [],
        "can_uninstall": bool(can_uninstall),
        "can_update": bool(can_update),
        "docs": docs,
        "installed": bool(installed),
        "path": path,
        "version": version,
        "signed_in": signed,
        "health": health,
        "reason": reason,
        "checked_at": float(now_t),
    }
    if extra:
        result.update(extra)
    if interval > 0:
        with _LOCK:
            _CACHE[cache_key] = dict(result)
    return dict(result)


def provider_status(
    key: str,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable = subprocess.run,
    now: Callable[[], float] = time.time,
    *,
    force: bool = False,
    refresh: bool = False,
) -> dict[str, Any]:
    """Status for one catalog provider key, cached per key for the health interval."""
    name_key = str(key or "").strip()
    now_t = float(now())
    entry = _entry_for(name_key)
    if entry is None:
        return {
            "key": name_key,
            "id": name_key,
            "name": name_key,
            "bin": "",
            "tier": "",
            "needs_account": False,
            "login": "",
            "login_command": [],
            "can_uninstall": False,
            "can_update": False,
            "docs": "",
            "installed": False,
            "path": None,
            "version": "",
            "signed_in": None,
            "health": "not_installed",
            "reason": "unknown provider",
            "checked_at": now_t,
        }
    return _status_for(
        cache_key=f"provider:{name_key}",
        key=name_key,
        name=str(entry.get("name") or name_key),
        bin_name=str(entry.get("bin") or name_key),
        version_args=entry.get("version_args") or ["--version"],
        auth_paths=_resolve_auth_paths(entry.get("auth_paths"), homes=entry.get("homes")),
        tier=str(entry.get("tier") or ""),
        needs_account=bool(entry.get("needs_account")),
        login=str(entry.get("login") or ""),
        login_command=entry.get("login_command"),
        can_uninstall=bool(entry.get("uninstall")),
        can_update=bool(update_command(entry)),
        docs=str(entry.get("docs") or ""),
        which=which,
        runner=runner,
        now_t=now_t,
        force=bool(force or refresh),
    )


def _profile_status(
    profile: dict[str, Any],
    *,
    which: Callable,
    runner: Callable,
    now_t: float,
    force: bool,
) -> dict[str, Any]:
    pid = str(profile.get("id") or "").strip()
    base = str(profile.get("base_provider") or "custom").strip() or "custom"
    entry = _entry_for(base)
    home = str(profile.get("shadow_home_dir") or profile.get("home_dir") or "").strip()
    home = os.path.expanduser(home) if home else ""
    raw_paths = entry.get("auth_paths") if entry else []
    return _status_for(
        cache_key=f"profile:{pid}",
        key=base,
        name=str(profile.get("name") or pid or base),
        bin_name=str((entry or {}).get("bin") or base),
        version_args=(entry or {}).get("version_args") or ["--version"],
        auth_paths=_resolve_auth_paths(raw_paths, home=home, homes=(entry or {}).get("homes")),
        tier=str((entry or {}).get("tier") or ""),
        needs_account=bool((entry or {}).get("needs_account")),
        login=str((entry or {}).get("login") or ""),
        login_command=(entry or {}).get("login_command"),
        docs=str((entry or {}).get("docs") or ""),
        binary_path=str(profile.get("binary_path") or ""),
        has_api_key=bool(profile.get("has_api_key")),
        extra={
            "id": pid,
            "profile_id": pid,
            "base_provider": base,
            "kind": "profile",
            "source": "profile",
            "enabled": bool(profile.get("enabled", True)),
            "home_dir": str(profile.get("home_dir") or ""),
            "shadow_home_dir": str(profile.get("shadow_home_dir") or ""),
        },
        which=which,
        runner=runner,
        now_t=now_t,
        force=force,
    )


def all_status(
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable = subprocess.run,
    now: Callable[[], float] = time.time,
    *,
    refresh: bool = False,
    force: bool = False,
    profiles: Any = None,
) -> list[dict[str, Any]]:
    """Every catalog provider, plus each provider profile (instance).

    Catalog entries carry ``kind="catalog"``; profiles carry their own
    ``id``/``name`` and ``kind="profile"``, resolved through their
    ``binary_path`` and ``home_dir``/``shadow_home_dir``.
    """
    now_t = float(now())
    force = bool(force or refresh)
    out: list[dict[str, Any]] = []
    for entry in load_catalog():
        key = str(entry.get("key") or "")
        if not key:
            continue
        item = provider_status(key, which=which, runner=runner, now=lambda: now_t, force=force)
        item["kind"] = "catalog"
        item["source"] = "catalog"
        item["id"] = key
        item["approval"] = __import__("providers.approval", fromlist=["safe_get"]).safe_get(key)
        out.append(item)

    profs = profiles
    if profs is None:
        try:
            from providers import profiles as _profiles

            profs = _profiles.list_profiles()
        except Exception:
            profs = []
    if callable(profs):
        try:
            profs = profs()
        except Exception:
            profs = []
    for prof in profs or []:
        if not isinstance(prof, dict):
            continue
        out.append(
            _profile_status(prof, which=which, runner=runner, now_t=now_t, force=force)
        )
    return out
