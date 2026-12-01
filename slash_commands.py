from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import server

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

CLAUDE = "claude"
CACHE_REL = os.path.join("cache", "slash_commands.json")

TUI_ROUTES: dict[str, str] = {
    "mcp": "mcp",
    "model": "models",
    "permissions": "chat-settings",
    "config": "settings",
    "settings": "settings",
    "login": "providers",
    "logout": "providers",
}

_LEARN_MEMO: dict[tuple[str, str], list[dict[str, str]]] = {}
_SCAN_CACHE: dict[tuple[str, str], tuple[float, list[dict[str, str]]]] = {}


def normalize_provider(provider: Any) -> str:
    p = str(provider or "").strip().lower()
    if not p:
        return ""
    if p in ("claude", "claude-code", "claude_code", "anthropic"):
        return "claude"
    if p in ("antigravity", "agy", "gemini", "gemini-cli", "gemini_cli", "google"):
        return "antigravity"
    if p in ("opencode", "open-code", "open_code"):
        return "opencode"
    if p in ("cursor", "cursor-agent", "cursor_agent"):
        return "cursor"
    if p in ("pi", "pi-coding-agent", "pi_coding_agent"):
        return "pi"
    return p


def _normalize_cmd_items(cmds: Any) -> list[dict[str, str]]:
    if not isinstance(cmds, (list, tuple, set)):
        return []
    seen: dict[str, str] = {}
    for item in cmds:
        name = ""
        desc = ""
        if isinstance(item, str):
            name = item.strip().lstrip("/")
        elif isinstance(item, dict):
            raw_name = item.get("name") or item.get("command") or ""
            if isinstance(raw_name, str):
                name = raw_name.strip().lstrip("/")
            raw_desc = item.get("description") or item.get("summary") or ""
            if isinstance(raw_desc, str):
                desc = raw_desc.strip()[:120]
        if not name:
            continue
        if name not in seen or (desc and not seen[name]):
            seen[name] = desc
    return [{"name": k, "description": seen[k]} for k in sorted(seen)]


def learn(provider: Any, cmds: Any) -> bool:
    prov = normalize_provider(provider)
    if not prov:
        return False
    norm = _normalize_cmd_items(cmds)
    if not norm:
        return False
    subway_dir = str(server.SUBWAY_DIR)
    memo_key = (subway_dir, prov)
    if _LEARN_MEMO.get(memo_key) == norm:
        return False

    with server._state_lock("slash_commands"):
        data = server._load_json(CACHE_REL)
        if not isinstance(data, dict):
            data = {}
        existing_entry = data.get(prov)
        existing_learned = (
            existing_entry.get("learned")
            if isinstance(existing_entry, dict)
            else None
        )
        merged_map: dict[str, str] = {}
        if isinstance(existing_learned, list):
            for it in existing_learned:
                if isinstance(it, dict) and isinstance(it.get("name"), str):
                    merged_map[it["name"].strip().lstrip("/")] = str(
                        it.get("description") or ""
                    ).strip()[:120]
                elif isinstance(it, str) and it.strip():
                    merged_map[it.strip().lstrip("/")] = ""

        new_map: dict[str, str] = {}
        for it in norm:
            n = it["name"]
            d = it["description"] or merged_map.get(n, "")
            new_map[n] = d[:120]
        final_list = [{"name": k, "description": new_map[k]} for k in sorted(new_map)]
        if existing_learned == final_list:
            _LEARN_MEMO[memo_key] = norm
            return False

        cache_dir = Path(subway_dir) / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        data[prov] = {"learned": final_list, "stamp": time.time()}
        server._save_json(CACHE_REL, data)
        _LEARN_MEMO[memo_key] = norm
        return True


def _load_learned(prov: str) -> tuple[list[dict[str, str]], float]:
    data = server._load_json(CACHE_REL)
    if not isinstance(data, dict):
        return [], 0.0
    entry = data.get(prov)
    if not isinstance(entry, dict):
        return [], 0.0
    raw = entry.get("learned")
    stamp = entry.get("stamp")
    st = float(stamp) if isinstance(stamp, (int, float)) else 0.0
    if not isinstance(raw, list):
        return [], st
    out: list[dict[str, str]] = []
    for it in raw:
        if isinstance(it, dict) and isinstance(it.get("name"), str) and it["name"].strip():
            out.append({
                "name": it["name"].strip().lstrip("/"),
                "description": str(it.get("description") or "").strip()[:120],
            })
        elif isinstance(it, str) and it.strip():
            out.append({"name": it.strip().lstrip("/"), "description": ""})
    return out, st


def _clean_desc(text: str) -> str:
    s = text.strip()
    if len(s) >= 2 and ((s[0] == s[-1] == '"') or (s[0] == s[-1] == "'")):
        s = s[1:-1].strip()
    return s[:120]


def _extract_md_description(path: Path) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = content.splitlines()
    if not lines:
        return ""
    idx = 0
    if lines[0].strip() == "---":
        end_idx = -1
        for i in range(1, len(lines)):
            if lines[i].strip() in ("---", "..."):
                end_idx = i
                break
        if end_idx != -1:
            fm_lines = lines[1:end_idx]
            for i, fl in enumerate(fm_lines):
                stripped = fl.strip()
                if stripped.lower().startswith("description:"):
                    val = stripped.split(":", 1)[1].strip()
                    if val in ("|", ">", "|-", ">-", "|+", ">+"):
                        parts: list[str] = []
                        for nxt in fm_lines[i + 1 :]:
                            if nxt.startswith((" ", "\t")) and nxt.strip():
                                parts.append(nxt.strip())
                            elif not nxt.strip():
                                continue
                            else:
                                break
                        if parts:
                            return _clean_desc(" ".join(parts))
                        return ""
                    if val:
                        return _clean_desc(val)
            idx = end_idx + 1

    for line in lines[idx:]:
        s = line.strip()
        if not s:
            continue
        s = s.lstrip("#").strip()
        if s:
            return _clean_desc(s)
    return ""


def _extract_toml_description(path: Path) -> str:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if tomllib is not None:
        try:
            parsed = tomllib.loads(raw)
            if isinstance(parsed, dict):
                desc = parsed.get("description")
                if isinstance(desc, str) and desc.strip():
                    return _clean_desc(desc)
        except Exception:
            pass
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("description") and "=" in s:
            _, rhs = s.split("=", 1)
            rhs = rhs.strip()
            if rhs.startswith(('"""', "'''")):
                delim = rhs[:3]
                rest = rhs[3:]
                if delim in rest:
                    return _clean_desc(rest.split(delim, 1)[0])
                return _clean_desc(rest)
            return _clean_desc(rhs)
    for line in raw.splitlines():
        s = line.strip()
        if s and not s.startswith("#") and not s.startswith("["):
            return _clean_desc(s)
    return ""


def _stat_mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _walk_cmd_tree(
    root: Path,
    ext: str,
    source: str,
    *,
    recursive: bool = True,
    mtimes: list[float],
) -> list[dict[str, str]]:
    mtimes.append(_stat_mtime(root))
    if not root.is_dir():
        return []
    results: list[dict[str, str]] = []
    try:
        if not recursive:
            for entry in sorted(root.iterdir(), key=lambda p: p.name):
                if entry.is_file() and entry.suffix.lower() == ext:
                    mtimes.append(_stat_mtime(entry))
                    desc = (
                        _extract_toml_description(entry)
                        if ext == ".toml"
                        else _extract_md_description(entry)
                    )
                    results.append({
                        "name": entry.stem,
                        "description": desc,
                        "source": source,
                    })
            return results

        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            dp = Path(dirpath)
            mtimes.append(_stat_mtime(dp))
            rel_dir = dp.relative_to(root)
            prefix_parts = list(rel_dir.parts)
            for fn in sorted(filenames):
                fp = dp / fn
                if fp.suffix.lower() != ext:
                    continue
                mtimes.append(_stat_mtime(fp))
                name = ":".join([*prefix_parts, fp.stem]) if prefix_parts else fp.stem
                desc = (
                    _extract_toml_description(fp)
                    if ext == ".toml"
                    else _extract_md_description(fp)
                )
                results.append({
                    "name": name,
                    "description": desc,
                    "source": source,
                })
    except OSError:
        return results
    return results


def _scan_claude_plugins(root: Path, mtimes: list[float]) -> list[dict[str, str]]:
    mtimes.append(_stat_mtime(root))
    if not root.is_dir():
        return []
    out: list[dict[str, str]] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            dp = Path(dirpath)
            mtimes.append(_stat_mtime(dp))
            if "commands" in dp.relative_to(root).parts:
                rel_parts = list(dp.relative_to(root).parts)
                cmd_idx = len(rel_parts) - 1 - rel_parts[::-1].index("commands")
                sub_parts = rel_parts[cmd_idx + 1 :]
                for fn in sorted(filenames):
                    fp = dp / fn
                    if fp.suffix.lower() == ".md" and fp.is_file():
                        mtimes.append(_stat_mtime(fp))
                        name = ":".join([*sub_parts, fp.stem]) if sub_parts else fp.stem
                        out.append({
                            "name": name,
                            "description": _extract_md_description(fp),
                            "source": "plugin",
                        })
    except OSError:
        return out
    return out


def _scan_opencode_json(path: Path, mtimes: list[float]) -> list[dict[str, str]]:
    mtimes.append(_stat_mtime(path))
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    cmd_obj = raw.get("command")
    if not isinstance(cmd_obj, dict):
        return []
    out: list[dict[str, str]] = []
    for k in sorted(cmd_obj.keys()):
        if not isinstance(k, str) or not k.strip():
            continue
        val = cmd_obj[k]
        desc = ""
        if isinstance(val, dict):
            d = val.get("description") or val.get("template") or ""
            if isinstance(d, str):
                lines = [ln.strip() for ln in d.splitlines() if ln.strip()]
                desc = _clean_desc(lines[0] if lines else "")
        elif isinstance(val, str):
            lines = [ln.strip() for ln in val.splitlines() if ln.strip()]
            desc = _clean_desc(lines[0] if lines else "")
        out.append({
            "name": k.strip().lstrip("/"),
            "description": desc,
            "source": "custom",
        })
    return out


def _home_dir() -> Path:
    env_home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
    if env_home:
        return Path(env_home)
    return Path.home()


def _provider_watch_targets(prov: str, proj: Path | None) -> list[Path]:
    home = _home_dir()
    targets: list[Path] = []
    if prov == "claude":
        targets.extend([
            home / ".claude" / "commands",
            home / ".claude" / "plugins",
        ])
        if proj is not None:
            targets.extend([
                proj / ".claude" / "commands",
            ])
    elif prov == "antigravity":
        targets.append(home / ".gemini" / "commands")
        if proj is not None:
            targets.append(proj / ".gemini" / "commands")
    elif prov == "opencode":
        oc_global = home / ".config" / "opencode"
        targets.extend([
            oc_global / "command",
            oc_global / "commands",
            oc_global / "opencode.json",
        ])
        if proj is not None:
            targets.extend([
                proj / ".opencode" / "command",
                proj / ".opencode" / "commands",
                proj / ".opencode" / "opencode.json",
                proj / "opencode.json",
            ])
    elif prov == "cursor":
        targets.append(home / ".cursor" / "commands")
        if proj is not None:
            targets.append(proj / ".cursor" / "commands")
    elif prov == "pi":
        targets.append(home / ".pi" / "agent" / "prompts")
        if proj is not None:
            targets.append(proj / ".pi" / "prompts")
    return targets


def _compute_targets_max_mtime(targets: list[Path]) -> float:
    best = 0.0
    for t in targets:
        try:
            st = t.stat()
        except OSError:
            continue
        if st.st_mtime > best:
            best = st.st_mtime
        if t.is_dir():
            try:
                for dirpath, _, filenames in os.walk(t):
                    dp = Path(dirpath)
                    dm = _stat_mtime(dp)
                    if dm > best:
                        best = dm
                    for fn in filenames:
                        fm = _stat_mtime(dp / fn)
                        if fm > best:
                            best = fm
            except OSError:
                continue
    return best


def scan(provider: Any, project_dir: str | os.PathLike[str] | None = None) -> list[dict[str, str]]:
    prov = normalize_provider(provider)
    proj_path: Path | None = None
    proj_key = ""
    if project_dir:
        try:
            proj_path = Path(project_dir)
            proj_key = str(proj_path)
        except Exception:
            proj_path = None
            proj_key = ""

    if prov not in ("claude", "antigravity", "opencode", "cursor", "pi"):
        return []

    home = _home_dir()
    cache_key = (prov, f"{home}::{proj_key}")
    targets = _provider_watch_targets(prov, proj_path)
    cur_mtime = _compute_targets_max_mtime(targets)

    cached = _SCAN_CACHE.get(cache_key)
    if cached is not None and cached[0] == cur_mtime:
        return [dict(item) for item in cached[1]]

    mtimes: list[float] = []
    items: list[dict[str, str]] = []

    if prov == "claude":
        items.extend(_scan_claude_plugins(home / ".claude" / "plugins", mtimes))
        items.extend(_walk_cmd_tree(home / ".claude" / "commands", ".md", "custom", recursive=True, mtimes=mtimes))
        if proj_path is not None:
            items.extend(_walk_cmd_tree(proj_path / ".claude" / "commands", ".md", "custom", recursive=True, mtimes=mtimes))

    elif prov == "antigravity":
        items.extend(_walk_cmd_tree(home / ".gemini" / "commands", ".toml", "custom", recursive=True, mtimes=mtimes))
        if proj_path is not None:
            items.extend(_walk_cmd_tree(proj_path / ".gemini" / "commands", ".toml", "custom", recursive=True, mtimes=mtimes))

    elif prov == "opencode":
        oc_global = home / ".config" / "opencode"
        items.extend(_scan_opencode_json(oc_global / "opencode.json", mtimes))
        items.extend(_walk_cmd_tree(oc_global / "command", ".md", "custom", recursive=True, mtimes=mtimes))
        items.extend(_walk_cmd_tree(oc_global / "commands", ".md", "custom", recursive=True, mtimes=mtimes))
        if proj_path is not None:
            items.extend(_scan_opencode_json(proj_path / ".opencode" / "opencode.json", mtimes))
            items.extend(_scan_opencode_json(proj_path / "opencode.json", mtimes))
            items.extend(_walk_cmd_tree(proj_path / ".opencode" / "command", ".md", "custom", recursive=True, mtimes=mtimes))
            items.extend(_walk_cmd_tree(proj_path / ".opencode" / "commands", ".md", "custom", recursive=True, mtimes=mtimes))

    elif prov == "cursor":
        items.extend(_walk_cmd_tree(home / ".cursor" / "commands", ".md", "custom", recursive=True, mtimes=mtimes))
        if proj_path is not None:
            items.extend(_walk_cmd_tree(proj_path / ".cursor" / "commands", ".md", "custom", recursive=True, mtimes=mtimes))

    elif prov == "pi":
        items.extend(_walk_cmd_tree(home / ".pi" / "agent" / "prompts", ".md", "custom", recursive=True, mtimes=mtimes))
        if proj_path is not None:
            items.extend(_walk_cmd_tree(proj_path / ".pi" / "prompts", ".md", "custom", recursive=True, mtimes=mtimes))

    stamp = max([cur_mtime, *mtimes]) if mtimes else cur_mtime
    _SCAN_CACHE[cache_key] = (stamp, [dict(x) for x in items])
    return items


def _skill_key(name: str) -> str:
    return name.strip().lstrip("/._").replace(":", "-").lower()


def _skill_keys(project_dir: str | os.PathLike[str] | None) -> set[str]:
    """Skills have their own `$name` trigger in the composer, so the "/" menu leaves them out.
    Providers report them among their commands (Claude's init list, MCP prompts over ACP)."""
    try:
        import skills
        return {_skill_key(e.get("name", "")) for e in skills.index_skills(str(project_dir or ""))}
    except Exception:
        return set()


def _is_skill(name: str, keys: set[str], described: bool = False) -> bool:
    if not keys:
        return False
    # A bare name is a skill only when it came without a description (Claude's init list is bare
    # names); described entries are the provider's own commands, kept even if a skill shares the name.
    if not described and _skill_key(name) in keys:
        return True
    # MCP prompts arrive as "<server>:<skill>"; Subway's own server re-exposes every skill that way.
    _, sep, rest = name.partition(":")
    return bool(sep) and _skill_key(rest) in keys


def commands_with_stamp(
    provider: Any, project_dir: str | os.PathLike[str] | None = None
) -> tuple[list[dict[str, Any]], float]:
    prov = normalize_provider(provider)
    learned_list, learned_stamp = _load_learned(prov) if prov else ([], 0.0)
    scanned_list = scan(prov, project_dir) if prov else []

    home = _home_dir()
    proj_key = str(Path(project_dir)) if project_dir else ""
    scan_cached = _SCAN_CACHE.get((prov, f"{home}::{proj_key}"))
    scan_stamp = scan_cached[0] if scan_cached is not None else 0.0
    stamp = max(learned_stamp, scan_stamp)

    learned_source = "builtin" if prov == "claude" else "learned"
    by_name: dict[str, dict[str, Any]] = {}

    skill_keys = _skill_keys(project_dir) if learned_list else set()
    for item in learned_list:
        name = item.get("name", "").strip().lstrip("/")
        if not name or _is_skill(name, skill_keys, bool(item.get("description"))):
            continue
        by_name[name] = {
            "name": name,
            "description": item.get("description", ""),
            "source": learned_source,
        }

    for item in scanned_list:
        name = item.get("name", "").strip().lstrip("/")
        if not name:
            continue
        existing = by_name.get(name)
        scan_desc = item.get("description", "")
        scan_source = item.get("source", "custom")
        if existing is None:
            by_name[name] = {
                "name": name,
                "description": scan_desc,
                "source": scan_source,
            }
        else:
            by_name[name] = {
                "name": name,
                "description": scan_desc if scan_desc else existing.get("description", ""),
                "source": scan_source,
            }

    # Terminal-only screens always appear, so /mcp, /model, /permissions... open their HUD page even
    # before a provider has reported its own command list.
    for name in TUI_ROUTES:
        by_name.setdefault(name, {"description": f"Open {TUI_ROUTES[name].replace('-', ' ')} in the HUD", "source": "subway"})
    out: list[dict[str, Any]] = []
    for name in sorted(by_name.keys()):
        entry = by_name[name]
        route = TUI_ROUTES.get(name, "")
        out.append({
            "name": name,
            "description": entry.get("description", ""),
            "source": entry.get("source", learned_source),
            "headless": False if route else True,
            "route": route,
        })
    return out, stamp


def commands(
    provider: Any, project_dir: str | os.PathLike[str] | None = None
) -> list[dict[str, Any]]:
    cmds, _ = commands_with_stamp(provider, project_dir)
    return cmds


def clear_caches() -> None:
    _LEARN_MEMO.clear()
    _SCAN_CACHE.clear()
