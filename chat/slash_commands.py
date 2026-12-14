from __future__ import annotations

import json
import fnmatch
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import server

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

CLAUDE = "claude"
CACHE_REL = os.path.join("cache", "chat.slash_commands.json")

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
    skillnames = _skill_names()
    if skillnames:
        norm = [it for it in norm if not _is_skill_name(it["name"], skillnames)]
    if not norm:
        return False
    subway_dir = str(server.SUBWAY_DIR)
    memo_key = (subway_dir, prov)
    if _LEARN_MEMO.get(memo_key) == norm:
        return False

    with server._state_lock("chat.slash_commands"):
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


_SKILLS_MEMO: dict[tuple[str, str], tuple[float, set[str]]] = {}
_SKILLS_TTL = 60.0
_BUILTIN_CACHE: dict[tuple[str, str], tuple[float, list[dict[str, str]]]] = {}

# Words a CLI's own command description uses when the command only exists in its terminal UI
# (it opens a picker/menu/screen). Signal comes from the source text, never from a name list.
_TERMINAL_ONLY_MARKERS = (
    "opens selector",
    "selector ui",
    "opens a picker",
    "picker",
    "menu",
    "keyboard shortcut",
    "terminal only",
    "interactive",
    "open a screen",
    "opens a screen",
    "opens the settings",
)


def _skill_key(name: str) -> str:
    return str(name or "").strip().replace("\\", "/").lstrip("/._").replace(":", "-").lower()


def _skill_names(project_dir: str | os.PathLike[str] | None = None) -> set[str]:
    """Skill names from Subway's own discovery, so learned command lists can drop skills."""
    key = (str(_home_dir()), str(project_dir or ""))
    now = time.time()
    hit = _SKILLS_MEMO.get(key)
    if hit is not None and (now - hit[0]) < _SKILLS_TTL:
        return hit[1]
    names: set[str] = set()
    try:
        import skills as _skills

        entries = _skills.index_skills(str(project_dir or "")) or []
    except Exception:
        entries = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        n = str(e.get("name") or "").strip()
        if not n:
            continue
        low = n.lower()
        names.add(low)
        names.add(_skill_key(n))
        short = low.rsplit(":", 1)[-1]
        if short:
            names.add(short)
    _SKILLS_MEMO[key] = (now, names)
    return names


def _is_skill_name(name: str, skillnames: set[str]) -> bool:
    """True for a skill entry, including the "<x>:<skill>" and "<x>-<skill>" forms."""
    n = str(name or "").strip().replace("\\", "/").lstrip("/")
    if not n or not skillnames:
        return False
    low = n.lower()
    if low in skillnames or _skill_key(n) in skillnames:
        return True
    return ":" in low and _skill_key(low.rsplit(":", 1)[-1]) in skillnames


def _looks_like_mcp_prompt(name: str) -> bool:
    low = str(name or "").strip().lstrip("/").lower()
    return low.startswith("mcp__") or low.startswith("mcp:")


def _is_terminal_only(description: str) -> bool:
    low = str(description or "").lower()
    return any(marker in low for marker in _TERMINAL_ONLY_MARKERS)


def _which_bin(name: str) -> str | None:
    variants = [name]
    if os.name == "nt":
        variants = [name, f"{name}.cmd", f"{name}.bat", f"{name}.exe"]
    for v in variants:
        try:
            p = shutil.which(v)
        except Exception:
            p = None
        if p:
            return p
    return None


def _binary_discovery():
    try:
        from system import binary_discovery as bd

        return bd
    except Exception:  # pragma: no cover
        return None


def _resolve_cli(prov: str) -> str | None:
    """Locate a provider CLI the same way workers/spawn.py does (env, then dynamic discovery)."""
    env_name = {
        "claude": "CLAUDE_BIN",
        "antigravity": "AGY_BIN",
        "pi": "PI_BIN",
        "cursor": "CURSOR_AGENT_BIN",
        "opencode": "OPENCODE_BIN",
    }.get(prov)
    if env_name:
        v = os.environ.get(env_name)
        if v and os.path.exists(v):
            return v
    if prov == "cursor":
        # The editor app ignores -p, so the CLI is always cursor-agent.
        found = _which_bin("cursor-agent")
        if found:
            return found
        local = _home_dir() / ".local" / "bin" / "cursor-agent"
        return str(local) if local.exists() else None
    bd = _binary_discovery()
    fn = getattr(bd, f"find_{'agy' if prov == 'antigravity' else prov}_binary", None) if bd else None
    if callable(fn):
        try:
            p = fn()
        except Exception:
            p = None
        if p and os.path.exists(p):
            return p
    for name in ({"antigravity": ("agy", "antigravity"), "opencode": ("opencode", "open-code")}.get(prov, (prov,))):
        found = _which_bin(name)
        if found:
            return found
    return None


def _resolve_path(bin_path: str) -> Path:
    p = Path(bin_path)
    try:
        return p.resolve()
    except OSError:
        return p


def _install_root(bin_path: str) -> Path:
    """Nearest install dir above a CLI binary (package.json/dist/node_modules marker)."""
    resolved = _resolve_path(bin_path)
    cur = resolved.parent if resolved.is_file() else resolved
    probe = cur
    for _ in range(5):
        if any((probe / m).exists() for m in ("package.json", "dist", "node_modules")):
            return probe
        if probe.parent == probe:
            break
        probe = probe.parent
    return cur


def _iter_install_files(root: Path, patterns: list[str], depth: int = 3, limit: int = 400) -> list[Path]:
    if not root.is_dir():
        return []
    found: list[Path] = []
    base = len(root.parts)
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dp = Path(dirpath)
            if len(dp.parts) - base >= depth:
                dirnames[:] = []
            dirnames[:] = [d for d in sorted(dirnames) if d not in {"node_modules", ".git", "__pycache__", ".cache"}]
            for fn in sorted(filenames):
                low = fn.lower()
                if any(fnmatch.fnmatch(low, pat.lower()) for pat in patterns):
                    found.append(dp / fn)
                    if len(found) >= limit:
                        return found
    except OSError:
        return found
    return found


def _read_install_text(path: Path, cap: int = 4_000_000) -> str:
    try:
        if path.stat().st_size > cap:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# {name: "/x" | "x", description: "..."} - the shape CLIs ship their command registry in
# (pi's dist/core/slash-commands.js, ACP availableCommands tables, TUI bundles).
_NAME_DESC_RE = re.compile(
    r"""name\s*:\s*["'`](/[A-Za-z0-9:_-]{1,60}|[A-Za-z0-9:_-]{1,60})["'`]\s*,\s*description\s*:\s*"""
    r"""(?:"((?:[^"\\]|\\.){0,220})"|'((?:[^'\\]|\\.){0,220})'|`([^`]{0,220})`)"""
)
_SUB_RE = re.compile(r"\$\{[^}]*\}")


def _parse_registry(text: str, anchor: str | None = None, window: int = 60_000) -> list[dict[str, str]]:
    if not text:
        return []
    if anchor:
        i = text.find(anchor)
        if i < 0:
            return []
        text = text[i : i + window]
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for m in _NAME_DESC_RE.finditer(text):
        name = m.group(1).strip().lstrip("/")
        desc = (m.group(2) or m.group(3) or m.group(4) or "").strip()
        desc = _SUB_RE.sub("", desc).strip()[:120]
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({"name": name, "description": desc})
    return out


def _parse_json_commands(path: Path) -> list[dict[str, str]]:
    text = _read_install_text(path, cap=2_000_000)
    if not text:
        return []
    try:
        data = json.loads(text)
    except Exception:
        return []
    raw: Any = data
    if isinstance(data, dict):
        for key in ("commands", "chat.slash_commands", "slashCommands", "availableCommands"):
            if isinstance(data.get(key), list):
                raw = data[key]
                break
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, str):
            name, desc = item.strip().lstrip("/"), ""
        elif isinstance(item, dict):
            name = str(item.get("name") or item.get("command") or "").strip().lstrip("/")
            desc = str(item.get("description") or "").strip()[:120]
        else:
            continue
        if name:
            out.append({"name": name, "description": desc})
    return out


def _parse_toml_commands(path: Path) -> list[dict[str, str]]:
    key = path.stem
    return [{"name": key, "description": _extract_toml_description(path)}] if key else []


def _parse_help_text(text: str) -> list[dict[str, str]]:
    """Lines like "  /name   description" from `<bin> --help` or a commands subcommand."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in str(text or "").splitlines():
        m = re.match(r"^\s{0,6}/([A-Za-z][A-Za-z0-9:_-]{0,40})\s{1,}(?:\s{1,})?(.*)$", line)
        if not m:
            continue
        name = m.group(1)
        desc = m.group(2).strip()[:120]
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({"name": name, "description": desc})
    return out


def _parse_help_subcommands(text: str) -> list[dict[str, str]]:
    """The "Available subcommands:" block of a `<bin> --help` screen (name + description)."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    in_block = False
    for line in str(text or "").splitlines():
        low = line.strip().lower()
        if low.startswith("available subcommands") or low.startswith("commands:"):
            in_block = True
            continue
        if not in_block:
            continue
        if not low:
            in_block = False
            continue
        m = re.match(r"^\s{2,6}([A-Za-z][A-Za-z0-9:_-]{0,40})\s{2,}(.+)$", line)
        if not m:
            continue
        name = m.group(1)
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({"name": name, "description": m.group(2).strip()[:120]})
    return out


def _run_help(bin_path: str, args: tuple[str, ...] = ("--help",)) -> str:
    """Only ever a help/listing call: never a prompt, never a paid turn."""
    if not bin_path or not os.path.exists(bin_path):
        return ""
    try:
        proc = subprocess.run(
            [bin_path, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=8,
            cwd=str(_home_dir()),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (proc.stdout or "") + (proc.stderr or "")


def _stamp_of(paths: list[Path]) -> float:
    best = 0.0
    for p in paths:
        m = _stat_mtime(p)
        if m > best:
            best = m
    return best


def _cached_builtin(prov: str, bin_path: str, files: list[Path], parse) -> tuple[list[dict[str, str]], float]:
    stamp = _stamp_of([_resolve_path(bin_path), *files])
    key = (prov, bin_path)
    hit = _BUILTIN_CACHE.get(key)
    if hit is not None and hit[0] == stamp:
        return [dict(x) for x in hit[1]], stamp
    try:
        items = parse()
    except Exception:
        items = []
    clean: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items or []:
        name = str(item.get("name") or "").strip().lstrip("/")
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        clean.append({
            "name": name,
            "description": str(item.get("description") or "").strip()[:120],
            "source": "builtin",
        })
    _BUILTIN_CACHE[key] = (stamp, [dict(x) for x in clean])
    return clean, stamp


def _builtin_claude() -> tuple[list[dict[str, str]], float]:
    bin_path = _resolve_cli("claude")
    if not bin_path:
        return [], 0.0
    root = _install_root(bin_path)
    files = _iter_install_files(root, ["cli.js"], depth=2)
    if not files:
        # Single native binary install: the learned init list is the only source.
        return _cached_builtin("claude", bin_path, [], list)
    return _cached_builtin(
        "claude",
        bin_path,
        files,
        lambda: _parse_registry(_read_install_text(files[0]), "availableCommands"),
    )


def _builtin_antigravity() -> tuple[list[dict[str, str]], float]:
    bin_path = _resolve_cli("antigravity")
    if not bin_path:
        return [], 0.0
    root = _install_root(bin_path)
    files = _iter_install_files(
        root,
        ["commands.json", "command-registry.json", "slash-commands*.js", "slash-commands*.ts", "commands.toml"],
        depth=3,
    )

    def parse() -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for f in files:
            suffix = f.suffix.lower()
            if suffix == ".json":
                out.extend(_parse_json_commands(f))
            elif suffix == ".toml":
                out.extend(_parse_toml_commands(f))
            else:
                out.extend(_parse_registry(_read_install_text(f)))
        if not out:
            out.extend(_parse_help_text(_run_help(bin_path)))
            out.extend(_parse_help_text(_run_help(bin_path, ("commands",))))
        return out

    return _cached_builtin("antigravity", bin_path, files, parse)


def _builtin_pi() -> tuple[list[dict[str, str]], float]:
    bin_path = _resolve_cli("pi")
    if not bin_path:
        return [], 0.0
    # pi may resolve to a wrapper (bin/pi-deep) that is not inside the npm package, so also
    # consider the package that `pi` on PATH resolves to.
    roots: list[Path] = []
    for cand in (bin_path, _which_bin("pi"), str(_home_dir() / ".local" / "bin" / "pi")):
        if not cand or not os.path.exists(cand):
            continue
        root = _install_root(cand)
        if root not in roots:
            roots.append(root)
    files: list[Path] = []
    for root in roots:
        for f in _iter_install_files(root, ["slash-commands*.js", "slash-commands*.ts"], depth=5):
            if f not in files:
                files.append(f)

    def parse() -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for f in files:
            out.extend(_parse_registry(_read_install_text(f)))
        return out

    return _cached_builtin("pi", bin_path, files, parse)


def _builtin_cursor() -> tuple[list[dict[str, str]], float]:
    bin_path = _resolve_cli("cursor")
    if not bin_path:
        return [], 0.0
    root = _install_root(bin_path)
    files = _iter_install_files(root, ["*.index.js", "index.js"], depth=2, limit=300)

    def parse() -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for f in files:
            text = _read_install_text(f, cap=3_500_000)
            if "availableCommands" not in text:
                continue
            out.extend(_parse_registry(text, "availableCommands", window=4_000))
        return out

    return _cached_builtin("cursor", bin_path, files, parse)


def _builtin_opencode() -> tuple[list[dict[str, str]], float]:
    bin_path = _resolve_cli("opencode")
    if not bin_path:
        return [], 0.0
    root = _install_root(bin_path)
    files = _iter_install_files(root, ["commands.json", "command.json", "slash-commands*.js"], depth=3)

    def parse() -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for f in files:
            out.extend(_parse_json_commands(f) if f.suffix.lower() == ".json" else _parse_registry(_read_install_text(f)))
        return out

    return _cached_builtin("opencode", bin_path, files, parse)


_BUILTIN_FINDERS = {
    "claude": _builtin_claude,
    "antigravity": _builtin_antigravity,
    "pi": _builtin_pi,
    "cursor": _builtin_cursor,
    "opencode": _builtin_opencode,
}


def builtins(provider: Any) -> tuple[list[dict[str, str]], float]:
    """Statically parsed built-in commands for a provider; fails soft to ([], 0.0)."""
    prov = normalize_provider(provider)
    finder = _BUILTIN_FINDERS.get(prov)
    if finder is None:
        return [], 0.0
    try:
        items, stamp = finder()
    except Exception:
        return [], 0.0
    return items, stamp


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


def commands_with_stamp(
    provider: Any, project_dir: str | os.PathLike[str] | None = None
) -> tuple[list[dict[str, Any]], float]:
    prov = normalize_provider(provider)
    learned_list, learned_stamp = _load_learned(prov) if prov else ([], 0.0)
    scanned_list = scan(prov, project_dir) if prov else []
    builtin_list, builtin_stamp = builtins(prov) if prov else ([], 0.0)

    home = _home_dir()
    proj_key = str(Path(project_dir)) if project_dir else ""
    scan_cached = _SCAN_CACHE.get((prov, f"{home}::{proj_key}"))
    scan_stamp = scan_cached[0] if scan_cached is not None else 0.0
    stamp = max(learned_stamp, scan_stamp, builtin_stamp)

    learned_source = "builtin" if prov == "claude" else "learned"
    skillnames = _skill_names(project_dir) if (prov and learned_list) else set()
    by_name: dict[str, dict[str, Any]] = {}

    def _put(name: Any, description: Any, source: Any, terminal_only: bool = False) -> None:
        clean = str(name or "").strip().lstrip("/")
        if not clean:
            return
        by_name[clean] = {
            "name": clean,
            "description": str(description or ""),
            "source": str(source or "custom"),
            "terminal_only": terminal_only,
        }

    for item in builtin_list:
        desc = item.get("description", "")
        _put(item.get("name", ""), desc, item.get("source", "builtin"), _is_terminal_only(desc))

    for item in learned_list:
        name = item.get("name", "").strip().lstrip("/")
        if not name or _is_skill_name(name, skillnames):
            continue
        prev = by_name.get(name) or {}
        source = "mcp" if _looks_like_mcp_prompt(name) else learned_source
        _put(name, item.get("description", ""), source, bool(prev.get("terminal_only")))

    for item in scanned_list:
        name = item.get("name", "").strip().lstrip("/")
        if not name:
            continue
        prev = by_name.get(name) or {}
        desc = item.get("description", "")
        _put(name, desc or prev.get("description", ""), item.get("source", "custom"), bool(prev.get("terminal_only")))

    # Terminal-only screens always appear, so /mcp, /model, /permissions... open their HUD page even
    # before a provider has reported its own command list.
    for name in TUI_ROUTES:
        by_name.setdefault(name, {
            "name": name,
            "description": f"Open {TUI_ROUTES[name].replace('-', ' ')} in the HUD",
            "source": "subway",
            "terminal_only": False,
        })
    out: list[dict[str, Any]] = []
    for name in sorted(by_name.keys()):
        entry = by_name[name]
        route = TUI_ROUTES.get(name, "")
        terminal_only = bool(entry.get("terminal_only")) and not route
        desc = entry.get("description", "")
        if terminal_only:
            desc = f"{desc} (terminal only)" if desc else "(terminal only)"
        out.append({
            "name": name,
            "description": desc,
            "source": entry.get("source", learned_source),
            "headless": False if (route or terminal_only) else True,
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
    _BUILTIN_CACHE.clear()
    _SKILLS_MEMO.clear()
