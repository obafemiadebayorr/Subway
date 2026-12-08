"""Railyard unit F1/F8: provider feature registry probe.

Data-driven discovery and version-keyed caching for CLI help flags/subcommands
and config directory features (skills, agents, commands, hooks, plugins, etc.).
Includes §6.3 cache invalidation, snapshot diff, ACP cache merge, and query helpers.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import tomllib  # py3.11+
except Exception:  # pragma: no cover
    try:
        import tomli as tomllib  # type: ignore
    except Exception:
        tomllib = None  # type: ignore


class _PiConfigDirs(list):
    """Dynamically resolves Pi agent / config directory on demand."""

    def _dirs(self) -> List[str]:
        env_dir = os.environ.get("PI_CODING_AGENT_DIR")
        if env_dir:
            return [os.path.expanduser(env_dir)]
        cand = os.path.expanduser(os.path.join("~", ".subway-context", "pi"))
        if os.path.exists(cand):
            return [cand]
        return [os.path.expanduser(os.path.join("~", ".pi", "agent"))]

    def __iter__(self):
        return iter(self._dirs())

    def __len__(self) -> int:
        return len(self._dirs())

    def __getitem__(self, idx: int):
        return self._dirs()[idx]


_PROVIDER_ALIASES: Dict[str, str] = {"agy": "antigravity"}  # learned MCP clientInfo names live in learned_clients.json

_BASE_PROVIDERS: Dict[str, Dict[str, Any]] = {
    "claude": {
        "bins": ["claude"],
        "help_args": ["--help"],
        "config_dirs": [os.path.join("~", ".claude")],
    },
    "antigravity": {
        "bins": ["agy", "antigravity", os.path.join("~", ".gemini", "bin", "agy")],
        "help_args": ["--help"],
        "config_dirs": [
            os.path.join("~", ".gemini"),
            os.path.join("~", ".gemini", "config"),
            os.path.join("~", ".gemini", "antigravity-cli"),
            os.path.join("~", ".gemini", "antigravity-cli", "builtin"),
        ],
    },
    "pi": {
        "bins": ["pi"],
        "help_args": ["--help"],
        "config_dirs": _PiConfigDirs(),
    },
    "opencode": {
        "bins": ["opencode"],
        "help_args": ["--help"],
        "config_dirs": [
            os.path.join("~", ".config", "opencode"),
            os.path.join("~", ".local", "share", "opencode"),
        ],
    },
    "copilot": {
        "bins": ["copilot"],
        "help_args": ["--help"],
        "config_dirs": [
            os.path.join("~", ".copilot"),
            os.path.join("~", ".config", "github-copilot"),
        ],
    },
    "codex": {
        "bins": ["codex"],
        "help_args": ["--help"],
        "config_dirs": [os.path.join("~", ".codex")],
    },
    "cursor": {
        "bins": ["cursor", "cursor-agent", "agent"],
        "help_args": ["--help"],
        "config_dirs": [os.path.join("~", ".cursor")],
    },
    "devin": {
        "bins": ["devin"],
        "help_args": ["--help"],
        "config_dirs": [os.path.join("~", ".devin")],
    },
}


class _ProvidersDict(dict):
    """Dict that preserves legacy 'agy' key and aliases access."""

    def _ensure(self) -> None:
        for k, v in _BASE_PROVIDERS.items():
            super().__setitem__(k, v)
        # legacy alias key - same spec object for compatibility
        super().__setitem__("agy", _BASE_PROVIDERS["antigravity"])

    def __getitem__(self, key: str):
        self._ensure()
        k = _PROVIDER_ALIASES.get(key, key)
        return super().__getitem__(k)

    def get(self, key: str, default: Any = None) -> Any:
        self._ensure()
        k = _PROVIDER_ALIASES.get(key, key)
        return super().get(k, default)

    def __contains__(self, key: object) -> bool:
        self._ensure()
        if not isinstance(key, str):
            return super().__contains__(key)
        k = _PROVIDER_ALIASES.get(key, key)
        return super().__contains__(k)

    def keys(self):
        self._ensure()
        return super().keys()

    def items(self):
        self._ensure()
        return super().items()

    def values(self):
        self._ensure()
        return super().values()

    def __iter__(self):
        self._ensure()
        return super().__iter__()


PROVIDERS: Dict[str, Dict[str, Any]] = _ProvidersDict()


def _learned_clients_path() -> Optional[str]:
    try:
        import server
        return os.path.join(server.SUBWAY_DIR, "railyard", "learned_clients.json")
    except Exception:
        return None


def _load_learned_clients() -> Dict[str, str]:
    path = _learned_clients_path()
    if not path or not os.path.isfile(path):
        return {}
    data = _safe_read_json(path)
    if not isinstance(data, dict):
        return {}
    return {
        str(k).strip().lower(): str(v).strip().lower()
        for k, v in data.items()
        if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
    }


def _parent_cmdlines(max_depth: int = 3) -> List[str]:
    """Return up to max_depth ancestor process command lines starting from os.getppid()."""
    cmdlines: List[str] = []
    ppid = os.getppid()
    if not ppid or ppid <= 0:
        return cmdlines
    try:
        import psutil  # type: ignore
        proc = psutil.Process(ppid)
        for _ in range(max_depth):
            if proc is None:
                break
            try:
                cmd = proc.cmdline()
                if cmd:
                    cmdlines.append(" ".join(cmd))
                proc = proc.parent()
            except Exception:
                break
        return cmdlines
    except Exception:
        pass

    if os.name == "posix":
        pid = ppid
        for _ in range(max_depth):
            if not pid or pid <= 1:
                break
            try:
                res = subprocess.run(
                    ["ps", "-o", "ppid=,command=", "-p", str(pid)],
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                line = (res.stdout or "").strip()
                if not line:
                    break
                parts = line.split(None, 1)
                if len(parts) == 2:
                    cmdlines.append(parts[1].strip())
                try:
                    pid = int(parts[0])
                except ValueError:
                    break
            except Exception:
                break
    return cmdlines


def _match_provider_in_cmdline(cmdline: str) -> Optional[str]:
    """Match a command line against known providers' binary names; first match wins."""
    if not cmdline:
        return None
    try:
        tokens = shlex.split(cmdline)
    except ValueError:
        tokens = cmdline.split()
    token_bases = [
        os.path.basename(t).lower().removesuffix(".exe")
        for t in tokens
        if t and not t.startswith("-")
    ]
    if not token_bases:
        return None

    candidates: List[Tuple[str, List[str]]] = []
    for p, spec in _BASE_PROVIDERS.items():
        bins = [os.path.basename(b).lower().removesuffix(".exe") for b in spec.get("bins", [])]
        candidates.append((p, bins))
    for p in _dynamic_providers():
        if p not in _BASE_PROVIDERS:
            candidates.append((p, [p.lower()]))

    for provider, bins in candidates:
        for base in token_bases:
            if base in bins:
                return provider
    return None


def learn_client(name: str) -> Optional[str]:
    """Learn an MCP clientInfo name -> provider mapping from ancestor process cmdlines."""
    client_key = (name or "").strip().lower()
    if not client_key or client_key in _PROVIDER_ALIASES:
        return _PROVIDER_ALIASES.get(client_key)

    matched: Optional[str] = None
    for cmdline in _parent_cmdlines(max_depth=3):
        matched = _match_provider_in_cmdline(cmdline)
        if matched:
            break
    if not matched:
        return None

    path = _learned_clients_path()
    if path:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        existing = _load_learned_clients()
        if existing.get(client_key) != matched:
            existing[client_key] = matched
            try:
                tmp = f"{path}.tmp.{os.getpid()}"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(existing, f, indent=2)
                os.replace(tmp, path)
            except Exception:
                try:
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(existing, f, indent=2)
                except Exception:
                    pass
    return matched


def normalize_provider(provider: str) -> str:
    """Normalize provider alias (agy -> antigravity) and learned MCP client names."""
    p = (provider or "").strip().lower()
    if p in _PROVIDER_ALIASES:
        return _PROVIDER_ALIASES[p]
    return _load_learned_clients().get(p, p)


def _dynamic_providers() -> List[str]:
    """Providers from provider_lines delivery coverage, excluding local, plus base."""
    try:
        from providers.lines import delivery_coverage
        cov = delivery_coverage()
        dyn = [normalize_provider(p) for p in cov.keys() if normalize_provider(p) != "local"]
    except Exception:
        dyn = []
    base = list(_BASE_PROVIDERS.keys())
    out: List[str] = []
    for p in base + dyn:
        pn = normalize_provider(p)
        if pn and pn not in out and pn != "local":
            out.append(pn)
    return out

FOLDER_TO_KIND: Dict[str, str] = {
    "skills": "skill",
    "skills-cursor": "skill",
    "builtin/skills": "skill",
    "config/skills": "skill",
    "agents": "agent",
    "commands": "command",
    "hooks": "hook",
    "plugins": "plugin",
    "installed-plugins": "plugin",
    "config/plugins": "plugin",
    "extensions": "extension",
    "workflows": "workflow",
    "output-styles": "output_style",
    "output_styles": "output_style",
    "prompts": "command",
    "rules": "rule",
    "themes": "theme",
    "mcp": "mcp",
}

SECRET_NAME_RE = re.compile(r"auth|token|key|secret|credential", re.IGNORECASE)

# Registered pluggable sources: name -> fn(provider) -> list[feature dict]
_SOURCE_REGISTRY: Dict[str, Callable[[str], List[Dict[str, Any]]]] = {}

# Last computed diff per provider
_LAST_DIFF: Dict[str, Dict[str, Any]] = {}

# Module-level status tracking: SOURCE_STATUS[provider][source] -> "available" | "unavailable"
SOURCE_STATUS: Dict[str, Dict[str, str]] = {}


class FeatureList(list):
    """List of Feature dicts with convenient attribute and dict-like access for source_status."""

    def __init__(self, items=(), source_status: Any = None, **kwargs):
        super().__init__(items)
        if isinstance(source_status, str):
            self.source_status = {"help": source_status}
        elif isinstance(source_status, dict):
            self.source_status = dict(source_status)
        else:
            self.source_status = {}
        self._extra = dict(kwargs)

    def get(self, key: str, default: Any = None) -> Any:
        if key == "source_status":
            return self.source_status.get("help") or self.source_status
        return self._extra.get(key, default)

    def __getitem__(self, item):
        if isinstance(item, str):
            if item == "source_status":
                return self.source_status.get("help") or self.source_status
            return self._extra[item]
        return super().__getitem__(item)


def get_source_status(provider: str, source: str = "help") -> str:
    """Return status of given provider and source ('available' or 'unavailable')."""
    return SOURCE_STATUS.get(provider, {}).get(source, "available")


def resolve_binary(provider: str) -> Optional[Tuple[List[str], str]]:
    """Resolve executable command argv and target file for mtime tracking."""
    spec = PROVIDERS.get(provider, {})
    bins = spec.get("bins", [])
    for b in bins:
        if isinstance(b, (list, tuple)):
            cmd = list(b)
            target = cmd[-1]
            if os.path.isfile(target) or shutil.which(cmd[0]):
                return cmd, target
        elif isinstance(b, str):
            # Check if command string starts with python executable
            if " " in b and b.startswith(sys.executable):
                parts = shlex.split(b)
                target = parts[-1]
                if os.path.isfile(target):
                    return parts, target
            expanded = os.path.expanduser(b)
            if os.path.isfile(expanded):
                if expanded.endswith(".py"):
                    return [sys.executable, expanded], expanded
                if os.access(expanded, os.X_OK) or os.name == "nt":
                    return [expanded], expanded
            which = shutil.which(b)
            if which:
                if which.endswith(".py"):
                    return [sys.executable, which], which
                return [which], which
    return None


def get_version(argv: List[str]) -> str:
    """Run argv + ['--version'] with 5s timeout and return stripped output."""
    try:
        proc = subprocess.run(
            argv + ["--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        return out.splitlines()[0] if out else ""
    except Exception:
        return ""


def parse_help_text(text: str) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """Parse CLI --help text into flag definitions and subcommand definitions."""
    flags: List[Dict[str, str]] = []
    subcommands: List[Dict[str, str]] = []

    lines = text.splitlines()
    in_command_section = False
    in_option_section = False

    section_header_re = re.compile(r"^\s*([A-Za-z0-9_\- ]+):\s*$")

    flag_re = re.compile(
        r"^\s*(?:(-[a-zA-Z0-9]),?\s+)?(--[a-zA-Z0-9][-a-zA-Z0-9_]*)(?:[=\s]+(?:<[^>]+>|\[[^\]]+\]|[A-Z0-9_\-]+))?(?:\s{2,}|\t+|$)(.*)$"
    )
    short_flag_re = re.compile(r"^\s*(-[a-zA-Z0-9])(?:\s{2,}|\t+|$)(.*)$")

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue

        header_m = section_header_re.match(line)
        if header_m:
            header_name = header_m.group(1).lower()
            if any(k in header_name for k in ("command", "subcommand")):
                in_command_section = True
                in_option_section = False
                continue
            elif any(k in header_name for k in ("option", "flag")):
                in_option_section = True
                in_command_section = False
                continue
            else:
                in_command_section = False
                in_option_section = False
                continue

        # Check for flag lines
        m_flag = flag_re.match(line)
        if m_flag:
            short_f = m_flag.group(1)
            long_f = m_flag.group(2)
            desc = (m_flag.group(3) or "").strip()
            chosen_flag = long_f or short_f
            flags.append({
                "flag": chosen_flag,
                "name": chosen_flag.lstrip("-"),
                "description": desc,
            })
            continue

        m_short = short_flag_re.match(line)
        if m_short:
            f = m_short.group(1)
            desc = (m_short.group(2) or "").strip()
            flags.append({
                "flag": f,
                "name": f.lstrip("-"),
                "description": desc,
            })
            continue

        # Check for subcommand lines
        if in_command_section and (line.startswith("  ") or line.startswith("\t")):
            # Matches:   subname   description
            sub_m = re.match(r"^\s+([a-zA-Z0-9_\-]+)(?:\s+\[[^\]]+\])?(?:\s{2,}|\t+|$)(.*)$", line)
            if sub_m:
                sub_name = sub_m.group(1)
                if not sub_name.startswith("-"):
                    desc = (sub_m.group(2) or "").strip()
                    subcommands.append({
                        "name": sub_name,
                        "description": desc,
                    })

    return flags, subcommands


def _slug(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "unknown"


def _portable_id(kind: str, name: str) -> str:
    return f"{_slug(kind)}:{_slug(name)}"


def _normalize_feature(feat: Dict[str, Any], provider: str) -> Dict[str, Any]:
    """Ensure portable schema fields on a feature dict."""
    f = dict(feat)
    f.setdefault("id", f"{provider}:{f.get('kind','feature')}:{f.get('name','unknown')}")
    f.setdefault("provider", provider)
    f.setdefault("kind", "feature")
    f.setdefault("name", "unknown")
    f.setdefault("description", "")
    f.setdefault("source", "unknown")
    f.setdefault("invoke", {})
    f.setdefault("version", None)
    f["provider"] = normalize_provider(str(f.get("provider") or provider))
    kind = str(f.get("kind") or "feature")
    name = str(f.get("name") or "unknown")
    f["portable_id"] = f.get("portable_id") or _portable_id(kind, name)
    inv = f.get("invoke")
    if not isinstance(inv, dict):
        inv = {"value": inv} if inv is not None else {}
    f["invoke"] = inv
    # args: list/dict of invoke args
    args = f.get("args")
    if args is None:
        # derive from invoke
        if "args" in inv and isinstance(inv["args"], (list, dict)):
            args = inv["args"]
        elif "flag" in inv:
            args = [inv["flag"]]
        elif "subcommand" in inv:
            args = [inv["subcommand"]] + ([inv["flag"]] if "flag" in inv else [])
        else:
            args = []
    f["args"] = args if isinstance(args, (list, dict)) else []
    needs = f.get("needs")
    f["needs"] = needs if isinstance(needs, list) else ([] if needs is None else [needs])
    f["feature_native"] = bool(f.get("feature_native", f.get("source") in ("help", "config", "acp")))
    return f


def register_source(name: str, fn: Callable[[str], List[Dict[str, Any]]]) -> None:
    """Register a pluggable feature source."""
    if name and callable(fn):
        _SOURCE_REGISTRY[name] = fn


def _safe_read_json(path: str) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _safe_read_toml(path: str) -> Any:
    if tomllib is None:
        return None
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except Exception:
        return None


def _extract_mcp_servers(data: Any) -> List[str]:
    """Extract MCP server names only; never return secret values."""
    names: List[str] = []
    if not isinstance(data, dict):
        return names
    candidates = []
    for key in ("mcpServers", "mcp_servers", "servers"):
        v = data.get(key)
        if isinstance(v, dict):
            candidates.append(v)
    mcp = data.get("mcp")
    if isinstance(mcp, dict):
        for key in ("servers", "mcpServers", "mcp_servers"):
            v = mcp.get(key)
            if isinstance(v, dict):
                candidates.append(v)
    for c in candidates:
        for k in c.keys():
            if isinstance(k, str) and k and k not in names:
                names.append(k)
    return names


def _extract_settings_keys(data: Any, prefix: str = "") -> List[str]:
    """Extract key names only from settings/hooks objects (no values)."""
    keys: List[str] = []
    if isinstance(data, dict):
        for k, v in data.items():
            if not isinstance(k, str):
                continue
            if SECRET_NAME_RE.search(k):
                continue
            full = f"{prefix}.{k}" if prefix else k
            keys.append(full)
            if isinstance(v, dict) and len(keys) < 50:
                keys.extend(_extract_settings_keys(v, full)[:20])
    return keys[:50]


def _scan_mcp_config(path: str, provider: str) -> List[Dict[str, Any]]:
    data = _safe_read_toml(path) if path.endswith(".toml") else _safe_read_json(path)
    if data is None and path.endswith(".toml"):
        data = _safe_read_json(path)
    servers = _extract_mcp_servers(data)
    feats: List[Dict[str, Any]] = []
    for name in servers:
        if SECRET_NAME_RE.search(name):
            continue
        feats.append(_normalize_feature({
            "id": f"{provider}:mcp:{name}",
            "provider": provider,
            "kind": "mcp",
            "name": name,
            "description": f"MCP server {name}",
            "source": "config",
            "invoke": {"config": path, "server": name},
            "version": None,
        }, provider))
    return feats


def _scan_hooks_settings(path: str, provider: str, kind: str) -> List[Dict[str, Any]]:
    data = _safe_read_toml(path) if path.endswith(".toml") else _safe_read_json(path)
    if data is None and path.endswith(".toml"):
        data = _safe_read_json(path)
    keys = _extract_settings_keys(data)
    if not keys:
        return []
    name = os.path.splitext(os.path.basename(path))[0]
    return [_normalize_feature({
        "id": f"{provider}:{kind}:{name}",
        "provider": provider,
        "kind": kind,
        "name": name,
        "description": f"{kind} keys: {', '.join(keys[:12])}",
        "source": "config",
        "invoke": {"path": path, "keys": keys},
        "version": None,
    }, provider)]


def _scan_output_style(path: str, provider: str) -> Optional[Dict[str, Any]]:
    try:
        if os.path.isdir(path):
            # dir with style files
            return None
        name = os.path.splitext(os.path.basename(path))[0]
        desc = ""
        if path.endswith(".md"):
            _, desc = _read_frontmatter(path)
        return _normalize_feature({
            "id": f"{provider}:output_style:{name}",
            "provider": provider,
            "kind": "output_style",
            "name": name,
            "description": desc,
            "source": "config",
            "invoke": {"path": path},
            "version": None,
        }, provider)
    except Exception:
        return None


def probe_help(provider: str) -> FeatureList:
    """Probe binary help flags and subcommands."""
    provider = normalize_provider(provider)
    resolved = resolve_binary(provider)
    if not resolved:
        SOURCE_STATUS.setdefault(provider, {})["help"] = "unavailable"
        return FeatureList([], source_status="unavailable")

    argv, _ = resolved
    spec = PROVIDERS.get(provider, {})
    help_args = spec.get("help_args", ["--help"])
    version_str = get_version(argv)

    try:
        proc = subprocess.run(
            argv + help_args,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0 and not proc.stdout:
            SOURCE_STATUS.setdefault(provider, {})["help"] = "unavailable"
            return FeatureList([], source_status="unavailable")
        stdout = proc.stdout or proc.stderr or ""
    except (PermissionError, subprocess.TimeoutExpired, OSError):
        SOURCE_STATUS.setdefault(provider, {})["help"] = "unavailable"
        return FeatureList([], source_status="unavailable")

    parsed_flags, parsed_subs = parse_help_text(stdout)
    features: List[Dict[str, Any]] = []

    for f in parsed_flags:
        features.append(_normalize_feature({
            "id": f"{provider}:flag:{f['name']}",
            "provider": provider,
            "kind": "flag",
            "name": f["name"],
            "description": f["description"],
            "source": "help",
            "invoke": {"flag": f["flag"]},
            "version": version_str,
        }, provider))

    for s in parsed_subs:
        features.append(_normalize_feature({
            "id": f"{provider}:subcommand:{s['name']}",
            "provider": provider,
            "kind": "subcommand",
            "name": s["name"],
            "description": s["description"],
            "source": "help",
            "invoke": {"subcommand": s["name"]},
            "version": version_str,
        }, provider))

    for s in parsed_subs[:12]:
        sub_name = s["name"]
        try:
            sub_proc = subprocess.run(
                argv + [sub_name] + help_args,
                capture_output=True,
                text=True,
                timeout=5,
            )
            sub_stdout = sub_proc.stdout or sub_proc.stderr or ""
            sub_flags, _ = parse_help_text(sub_stdout)
            for sf in sub_flags:
                features.append(_normalize_feature({
                    "id": f"{provider}:flag:{sub_name}:{sf['name']}",
                    "provider": provider,
                    "kind": "flag",
                    "name": f"{sub_name}:{sf['name']}",
                    "description": sf["description"],
                    "source": "help",
                    "invoke": {"subcommand": sub_name, "flag": sf["flag"]},
                    "version": version_str,
                }, provider))
        except Exception:
            continue

    SOURCE_STATUS.setdefault(provider, {})["help"] = "available"
    return FeatureList(features, source_status="available")


def parse_builtin_tools_event(
    event: Any,
    provider: str = "claude",
    version: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Parse a stream-json init event into builtin_tool feature dicts."""
    if not isinstance(event, dict):
        return []
    if event.get("type") != "system" or event.get("subtype") != "init":
        return []
    tools = event.get("tools")
    if not isinstance(tools, list):
        return []

    p = normalize_provider(provider)
    features: List[Dict[str, Any]] = []
    seen: set = set()
    for raw in tools:
        if not isinstance(raw, str):
            continue
        name = raw.strip()
        if not name or name.startswith("mcp__"):
            continue
        pid = name.lower()
        if pid in seen:
            continue
        seen.add(pid)
        features.append(_normalize_feature({
            "id": f"{p}:builtin_tool:{pid}",
            "provider": p,
            "kind": "builtin_tool",
            "name": name,
            "portable_id": pid,
            "description": f"Built-in tool {name}",
            "source": "builtin_tools",
            "invoke": {"tool": name},
            "version": version,
            "feature_native": True,
        }, p))
    return features


def parse_builtin_tools_output(
    stdout: str,
    provider: str = "claude",
    version: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Parse stream-json CLI output for an init event containing built-in tools."""
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        feats = parse_builtin_tools_event(obj, provider=provider, version=version)
        if feats:
            return feats
    return []


def _make_builtin_tool_features(
    names: List[str],
    provider: str,
    version: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Build deduplicated, normalized builtin_tool feature dicts from tool names."""
    p = normalize_provider(provider)
    features: List[Dict[str, Any]] = []
    seen: set = set()
    for raw in names:
        if not isinstance(raw, str):
            continue
        name = raw.strip()
        if not name or name.startswith("mcp__"):
            continue
        pid = name.lower()
        if pid in seen:
            continue
        seen.add(pid)
        features.append(_normalize_feature({
            "id": f"{p}:builtin_tool:{pid}",
            "provider": p,
            "kind": "builtin_tool",
            "name": name,
            "portable_id": pid,
            "description": f"Built-in tool {name}",
            "source": "builtin_tools",
            "invoke": {"tool": name},
            "version": version,
            "feature_native": True,
        }, p))
    return features


def parse_codex_builtin_tools_output(
    stdout: str,
    provider: str = "codex",
    version: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Parse `codex debug prompt-input` JSON output into builtin_tool feature dicts."""
    try:
        data = json.loads(stdout or "")
    except Exception:
        return []
    items = data if isinstance(data, list) else [data]
    names: List[str] = []

    def _collect(tool_list: Any) -> None:
        if not isinstance(tool_list, list):
            return
        for entry in tool_list:
            if not isinstance(entry, dict):
                continue
            if entry.get("type") == "namespace" and isinstance(entry.get("tools"), list):
                _collect(entry["tools"])
                continue
            tname = entry.get("name")
            if isinstance(tname, str) and tname.strip():
                names.append(tname.strip())
            desc = entry.get("description")
            if isinstance(desc, str) and "declare const tools:" in desc:
                names.extend(re.findall(r"declare const tools:\s*\{\s*([A-Za-z0-9_]+)\s*\(", desc))

    for item in items:
        if isinstance(item, dict) and "tools" in item:
            _collect(item.get("tools"))

    return _make_builtin_tool_features(names, provider=provider, version=version)


def parse_pi_builtin_tools_output(
    stdout: str,
    provider: str = "pi",
    version: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Parse `pi --help` output into builtin_tool feature dicts."""
    if not stdout:
        return []
    m = re.search(r"\bwith\s+([a-z0-9_,\s]+?)\s+tools\b", stdout, re.IGNORECASE)
    if not m:
        return []
    names = [part.strip() for part in m.group(1).split(",") if part.strip()]
    return _make_builtin_tool_features(names, provider=provider, version=version)


def probe_builtin_tools(provider: str) -> FeatureList:
    """Probe built-in tools for providers that expose a CLI tool list."""
    p = normalize_provider(provider)
    if p not in ("claude", "codex", "pi"):
        return FeatureList([])

    resolved = resolve_binary(p)
    if not resolved:
        SOURCE_STATUS.setdefault(p, {})["builtin_tools"] = "unavailable"
        return FeatureList([], source_status="unavailable")

    # Never invoke real agent CLIs from unrelated pytest runs unless subprocess.run is mocked.
    if os.environ.get("PYTEST_CURRENT_TEST") and getattr(subprocess.run, "__module__", "") == "subprocess":
        return FeatureList([])

    argv, _ = resolved
    version_str = get_version(argv)
    cwd = "/private/tmp" if os.path.isdir("/private/tmp") else None

    if p == "claude":
        cmd = argv + [
            "-p",
            "--model",
            "haiku",
            "--output-format",
            "stream-json",
            "--verbose",
            "Reply OK",
        ]
        env = __import__("subway_env").headless_env()  # SUBWAY_HEADLESS: without it Subway's SessionStart hook holds claude -p forever
        parser = parse_builtin_tools_output
        timeout = 60
    elif p == "codex":
        cmd = argv + ["debug", "prompt-input"]
        env = None
        parser = parse_codex_builtin_tools_output
        timeout = 15
    else:  # pi
        cmd = argv + ["--help"]
        env = __import__("subway_env").headless_env()
        parser = parse_pi_builtin_tools_output
        timeout = 15

    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd,
            env=env,
        )
        stdout = proc.stdout or ""
    except (PermissionError, subprocess.TimeoutExpired, OSError):
        SOURCE_STATUS.setdefault(p, {})["builtin_tools"] = "unavailable"
        return FeatureList([], source_status="unavailable")

    features = parser(stdout, provider=p, version=version_str)
    if not features:
        SOURCE_STATUS.setdefault(p, {})["builtin_tools"] = "unavailable"
        return FeatureList([], source_status="unavailable")

    SOURCE_STATUS.setdefault(p, {})["builtin_tools"] = "available"
    return FeatureList(features, source_status="available")


def _read_frontmatter(file_path: str) -> Tuple[str, str]:
    """Read first 40 lines of markdown and extract name and description frontmatter."""
    name = ""
    description = ""
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            lines = [f.readline() for _ in range(40)]
    except Exception:
        return name, description

    in_fm = False
    for line in lines:
        stripped = line.strip()
        if stripped == "---":
            if not in_fm:
                in_fm = True
                continue
            else:
                break
        if in_fm:
            if not name and stripped.startswith("name:"):
                name = stripped[len("name:"):].strip().strip("\"'")
            elif not description and stripped.startswith("description:"):
                description = stripped[len("description:"):].strip().strip("\"'")
    return name, description


def _config_scan_targets(provider: str) -> List[Tuple[str, str]]:
    """Return list of (absolute_path, kind_or_special) to scan for provider."""
    p = normalize_provider(provider)
    home = os.path.expanduser("~")
    targets: List[Tuple[str, str]] = []
    def add(base: str, rel: str, kind: str) -> None:
        targets.append((os.path.join(base, rel), kind))

    if p == "claude":
        b = os.path.join(home, ".claude")
        for rel, k in [("skills","skill"),("agents","agent"),("commands","command"),("output-styles","output_style"),("plugins","plugin")]:
            add(b, rel, k)
        add(b, "settings.json", "settings")
        add(b, ".mcp.json", "mcp")
    elif p == "antigravity":
        g = os.path.join(home, ".gemini")
        for rel, k in [("config/skills","skill"),("config/plugins","plugin"),("antigravity/builtin/skills","skill"),("antigravity/skills","skill")]:
            add(g, rel, k)
        add(g, "config/hooks.json", "hooks")
        add(g, "config/mcp_config.json", "mcp")
    elif p == "pi":
        # _PiConfigDirs + .pi
        bases = list(_PiConfigDirs()) + [os.path.join(home, ".pi")]
        seen = set()
        for b in bases:
            b = os.path.expanduser(b)
            if b in seen: 
                continue
            seen.add(b)
            for rel, k in [("skills","skill"),("prompts","command"),("extensions","plugin"),("themes","theme")]:
                add(b, rel, k)
            add(b, "mcp.json", "mcp")
            add(b, "settings.json", "settings")
            add(b, "models.json", "settings")
    elif p == "opencode":
        b = os.path.join(home, ".config", "opencode")
        for rel, k in [("agents","agent"),("plugin","plugin"),("plugins","plugin"),("commands","command"),("skills","skill")]:
            add(b, rel, k)
        add(b, "opencode.json", "mcp_settings")
    elif p == "copilot":
        b = os.path.join(home, ".copilot")
        for rel, k in [("agents","agent"),("skills","skill"),("installed-plugins","plugin")]:
            add(b, rel, k)
        add(b, "mcp-config.json", "mcp")
        add(b, "settings.json", "settings")
        add(b, "config.json", "settings")
    elif p == "codex":
        b = os.path.join(home, ".codex")
        for rel, k in [("skills", "skill"), ("prompts", "skill"), ("agents", "agent"), ("commands", "command"), ("plugins", "plugin")]:
            add(b, rel, k)
        add(b, "config.toml", "mcp_settings")
        add(b, "config.json", "settings")
        add(b, "mcp.json", "mcp")
    elif p == "cursor":
        b = os.path.join(home, ".cursor")
        for rel, k in [("skills","skill"),("skills-cursor","skill"),("rules","rule"),("commands","command")]:
            add(b, rel, k)
        add(b, "mcp.json", "mcp")
    elif p == "devin":
        b = os.path.join(home, ".devin")
        for rel, k in [("skills","skill"),("agents","agent"),("commands","command"),("plugins","plugin")]:
            add(b, rel, k)
        add(b, "mcp.json", "mcp")
        add(b, "settings.json", "settings")
    else:
        # generic fallback: scan known config dirs
        spec = PROVIDERS.get(p, {})
        for cdir in spec.get("config_dirs", []):
            exp = os.path.expanduser(cdir)
            for folder_name, kind in FOLDER_TO_KIND.items():
                targets.append((os.path.join(exp, folder_name), kind))
    # dedupe preserving order
    seen_t = set()
    out = []
    for t in targets:
        if t not in seen_t:
            seen_t.add(t)
            out.append(t)
    return out


def _scan_config_dir(folder_path: str, kind: str, provider: str) -> List[Dict[str, Any]]:
    features: List[Dict[str, Any]] = []
    if not os.path.isdir(folder_path):
        return features
    try:
        entries = sorted(os.listdir(folder_path))
    except Exception:
        return features
    for entry in entries:
        if SECRET_NAME_RE.search(entry):
            continue
        entry_path = os.path.join(folder_path, entry)
        # Skip anything .json except plugin manifests
        if entry.endswith(".json"):
            if not (kind == "plugin" and entry in ("manifest.json", "plugin.json")):
                continue
        name = ""
        description = ""
        if kind == "skill":
            if os.path.isdir(entry_path):
                skill_md = os.path.join(entry_path, "SKILL.md")
                if os.path.isfile(skill_md):
                    fm_name, fm_desc = _read_frontmatter(skill_md)
                    name = fm_name or entry
                    description = fm_desc
                else:
                    continue
            elif entry.endswith(".md"):
                fm_name, fm_desc = _read_frontmatter(entry_path)
                name = fm_name or os.path.splitext(entry)[0]
                description = fm_desc
            else:
                continue
        elif kind == "agent":
            if os.path.isdir(entry_path):
                agent_md = os.path.join(entry_path, "AGENT.md")
                if os.path.isfile(agent_md):
                    fm_name, fm_desc = _read_frontmatter(agent_md)
                    name = fm_name or entry
                    description = fm_desc
                else:
                    name = entry
            elif entry.endswith(".md"):
                fm_name, fm_desc = _read_frontmatter(entry_path)
                name = fm_name or os.path.splitext(entry)[0]
                description = fm_desc
            else:
                name = entry
        elif os.path.isfile(entry_path) and entry.endswith(".md"):
            fm_name, fm_desc = _read_frontmatter(entry_path)
            name = fm_name or os.path.splitext(entry)[0]
            description = fm_desc
        elif os.path.isdir(entry_path):
            manifest_file = os.path.join(entry_path, "manifest.json")
            plugin_json = os.path.join(entry_path, "plugin.json")
            mpath = manifest_file if os.path.isfile(manifest_file) else (plugin_json if os.path.isfile(plugin_json) else None)
            if mpath:
                try:
                    with open(mpath, "r", encoding="utf-8") as mf:
                        mdata = json.load(mf)
                        if isinstance(mdata, dict):
                            name = mdata.get("name") or entry
                            description = mdata.get("description") or ""
                        else:
                            name = entry
                except Exception:
                    name = entry
            else:
                name = entry
        else:
            name = os.path.splitext(entry)[0] if "." in entry else entry
        if not name:
            name = entry
        features.append(_normalize_feature({
            "id": f"{provider}:{kind}:{name}",
            "provider": provider,
            "kind": kind,
            "name": name,
            "description": description,
            "source": "config",
            "invoke": {"path": entry_path},
            "version": None,
        }, provider))
    return features


def probe_config(provider: str) -> FeatureList:
    """Scan config dirs for features. Extract MCP server names only and hooks/settings keys only."""
    provider = normalize_provider(provider)
    features: List[Dict[str, Any]] = []
    seen_ids: set = set()

    for path, kind in _config_scan_targets(provider):
        path = os.path.expanduser(path)
        if kind in ("mcp", "mcp_settings"):
            if os.path.isfile(path):
                for f in _scan_mcp_config(path, provider):
                    if f["id"] not in seen_ids:
                        seen_ids.add(f["id"]); features.append(f)
                # opencode.json may also contain settings-like keys
                if kind == "mcp_settings":
                    for f in _scan_hooks_settings(path, provider, "settings"):
                        # avoid duplicating if same id
                        fid = f["id"]
                        if fid not in seen_ids:
                            seen_ids.add(fid); features.append(f)
            continue
        if kind in ("hooks", "settings"):
            if os.path.isfile(path):
                for f in _scan_hooks_settings(path, provider, kind if kind != "hooks" else "hook"):
                    if f["id"] not in seen_ids:
                        seen_ids.add(f["id"]); features.append(f)
            elif os.path.isdir(path):
                for f in _scan_config_dir(path, "hook" if kind == "hooks" else "settings", provider):
                    if f["id"] not in seen_ids:
                        seen_ids.add(f["id"]); features.append(f)
            continue
        if kind == "output_style":
            if os.path.isdir(path):
                try:
                    for entry in sorted(os.listdir(path)):
                        if SECRET_NAME_RE.search(entry):
                            continue
                        ep = os.path.join(path, entry)
                        feat = _scan_output_style(ep, provider)
                        if feat and feat["id"] not in seen_ids:
                            seen_ids.add(feat["id"]); features.append(feat)
                except Exception:
                    pass
            elif os.path.isfile(path):
                feat = _scan_output_style(path, provider)
                if feat and feat["id"] not in seen_ids:
                    seen_ids.add(feat["id"]); features.append(feat)
            continue
        # directory kinds
        for f in _scan_config_dir(path, kind, provider):
            if f["id"] not in seen_ids:
                seen_ids.add(f["id"]); features.append(f)

    # Also scan generic config_dirs for FOLDER_TO_KIND (compat with existing tests)
    spec = PROVIDERS.get(provider, {})
    for cdir in spec.get("config_dirs", []):
        exp_dir = os.path.expanduser(cdir)
        if not os.path.isdir(exp_dir):
            continue
        for folder_name, kind in FOLDER_TO_KIND.items():
            folder_path = os.path.join(exp_dir, folder_name)
            for f in _scan_config_dir(folder_path, kind, provider):
                if f["id"] not in seen_ids:
                    seen_ids.add(f["id"]); features.append(f)

    return FeatureList(features, source_status="available")


# --- F8: ACP cache, invalidation, diff, query helpers ---

_CHANGELOG_MARKERS = (
    "last-update-result.json", "last_check.timestamp", "last_check.json",
    "update.json", "changelog.json", "CHANGELOG.md", ".update-timestamp",
)

def _marker_mtimes(provider: str) -> float:
    """Max mtime of update/changelog markers in config dirs and bin dir."""
    mt = 0.0
    spec = PROVIDERS.get(normalize_provider(provider), {})
    paths = []
    for cdir in spec.get("config_dirs", []):
        paths.append(os.path.expanduser(cdir))
    resolved = resolve_binary(normalize_provider(provider))
    if resolved:
        paths.append(os.path.dirname(resolved[1]))
    for base in paths:
        for marker in _CHANGELOG_MARKERS:
            p = os.path.join(base, marker)
            try:
                if os.path.exists(p):
                    mt = max(mt, os.path.getmtime(p))
            except OSError:
                pass
    return mt


def _cache_key(provider: str) -> Tuple[str, Dict[str, Any]]:
    p = normalize_provider(provider)
    resolved = resolve_binary(p)
    if resolved:
        cmd, target = resolved
        bin_path = target
        try:
            mtime = os.path.getmtime(target)
        except OSError:
            mtime = 0.0
        version_out = get_version(cmd)
    else:
        bin_path = ""
        mtime = 0.0
        version_out = ""
        cmd = None
    marker_mt = _marker_mtimes(p)
    key = f"{bin_path}:{mtime}:{version_out}:{marker_mt}"
    meta = {"bin_path": bin_path, "mtime": mtime, "version": version_out, "marker_mtime": marker_mt}
    return key, meta


def _load_cache(provider: str) -> Optional[Dict[str, Any]]:
    import server
    p = normalize_provider(provider)
    cache_file = os.path.join(server.SUBWAY_DIR, "railyard", f"{p}.json")
    if not os.path.isfile(cache_file):
        # legacy agy cache
        if p == "antigravity":
            alt = os.path.join(server.SUBWAY_DIR, "railyard", "agy.json")
            if os.path.isfile(alt):
                cache_file = alt
            else:
                return None
        else:
            return None
    return _safe_read_json(cache_file)


def _save_cache(provider: str, data: Dict[str, Any]) -> None:
    import server
    p = normalize_provider(provider)
    cache_dir = os.path.join(server.SUBWAY_DIR, "railyard")
    os.makedirs(cache_dir, exist_ok=True)
    cache_file = os.path.join(cache_dir, f"{p}.json")
    try:
        tmp = f"{cache_file}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, cache_file)
    except Exception:
        try:
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass


def _diff_features(old: List[Dict[str, Any]], new: List[Dict[str, Any]]) -> Dict[str, Any]:
    old_map = {f.get("id"): f for f in old if isinstance(f, dict)}
    new_map = {f.get("id"): f for f in new if isinstance(f, dict)}
    added = [nid for nid in new_map if nid not in old_map]
    removed = [oid for oid in old_map if oid not in new_map]
    changed = []
    for fid in new_map:
        if fid in old_map:
            o, n = old_map[fid], new_map[fid]
            keys = ("name","description","kind","source","invoke","version","portable_id","args","needs","feature_native")
            if any(o.get(k) != n.get(k) for k in keys):
                changed.append(fid)
    return {"added": added, "removed": removed, "changed": changed}


def last_diff(provider: str) -> Dict[str, Any]:
    """Return last snapshot diff for provider."""
    p = normalize_provider(provider)
    return dict(_LAST_DIFF.get(p) or {"added": [], "removed": [], "changed": []})


def _read_acp_cache(provider: str) -> List[Dict[str, Any]]:
    import server
    p = normalize_provider(provider)
    path = os.path.join(server.SUBWAY_DIR, "railyard", f"acp_{p}.json")
    data = _safe_read_json(path)
    if data is None:
        return []
    items = []
    if isinstance(data, dict):
        # accept {"modes":[...],"commands":[...]} or {"features":[...]}
        if isinstance(data.get("features"), list):
            raw = data["features"]
        else:
            raw = []
            for k, kind in (("modes","mode"),("commands","command"),("tools","tool")):
                v = data.get(k)
                if isinstance(v, list):
                    for it in v:
                        if isinstance(it, str):
                            raw.append({"name": it, "kind": kind})
                        elif isinstance(it, dict):
                            d = dict(it); d.setdefault("kind", kind); raw.append(d)
    elif isinstance(data, list):
        raw = data
    else:
        raw = []
    for it in raw:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or it.get("id") or "unknown")
        kind = str(it.get("kind") or "command")
        feat = _normalize_feature({
            "id": it.get("id") or f"{p}:{kind}:{name}",
            "provider": p,
            "kind": kind,
            "name": name,
            "description": it.get("description") or "",
            "source": "acp",
            "invoke": it.get("invoke") or {},
            "version": it.get("version"),
            "args": it.get("args"),
            "needs": it.get("needs"),
            "feature_native": True,
        }, p)
        items.append(feat)
    return items


def _probe_sources(provider: str) -> List[Dict[str, Any]]:
    feats: List[Dict[str, Any]] = []
    for name, fn in list(_SOURCE_REGISTRY.items()):
        try:
            out = fn(provider) or []
            for f in out:
                if isinstance(f, dict):
                    feats.append(_normalize_feature(dict(f, source=f.get("source") or name), provider))
            SOURCE_STATUS.setdefault(provider, {})[f"source:{name}"] = "available"
        except Exception:
            SOURCE_STATUS.setdefault(provider, {})[f"source:{name}"] = "unavailable"
    return feats


def probe(provider: str, force: bool = False) -> FeatureList:
    """Probe provider features with cache invalidation, diff, ACP merge, and fallback."""
    p = normalize_provider(provider)
    cache_key, meta = _cache_key(p)
    prev = _load_cache(p) or {}
    prev_feats = prev.get("features", []) if isinstance(prev.get("features"), list) else []

    if not force and prev.get("cache_key") == cache_key:
        status = prev.get("source_status") or {}
        if isinstance(status, dict):
            SOURCE_STATUS[p] = status
        if "diff" in prev and isinstance(prev["diff"], dict):
            _LAST_DIFF[p] = prev["diff"]
        return FeatureList(prev_feats, source_status=status)

    # Probe help; on failure, fall back to config/docs/previous snapshot
    help_features = probe_help(p)
    help_status = get_source_status(p, "help")
    if help_status == "unavailable" and prev_feats:
        # fallback: keep previous help features, mark fallback
        help_features = [f for f in prev_feats if isinstance(f, dict) and f.get("source") == "help"]
        SOURCE_STATUS.setdefault(p, {})["help"] = "fallback"

    config_features = probe_config(p)
    acp_features = _read_acp_cache(p)
    source_features = _probe_sources(p)

    # Built-in tools: only probe paid model when cache is missing (never more than once per probe)
    prev_status = prev.get("source_status") if isinstance(prev.get("source_status"), dict) else {}
    if prev and prev_status.get("builtin_tools") == "available":  # a cached failure is retried; a success is never re-paid
        builtin_features = [
            f for f in prev_feats
            if isinstance(f, dict) and f.get("kind") == "builtin_tool"
        ]
        SOURCE_STATUS.setdefault(p, {})["builtin_tools"] = prev_status["builtin_tools"]
    else:
        builtin_features = probe_builtin_tools(p)

    # merge by id, later sources override? Keep first, but ACP explicit merge
    merged: List[Dict[str, Any]] = []
    seen: set = set()
    for f in list(help_features) + list(config_features) + list(builtin_features) + acp_features + source_features:
        if not isinstance(f, dict):
            continue
        f = _normalize_feature(f, p)
        fid = f.get("id")
        if fid in seen:
            # merge ACP/override fields into existing
            for i, ex in enumerate(merged):
                if ex.get("id") == fid:
                    # prefer richer description/invoke/args
                    for k in ("description","invoke","args","needs","version","portable_id","feature_native"):
                        if f.get(k) and not ex.get(k):
                            ex[k] = f[k]
                    if f.get("source") == "acp":
                        ex["source"] = "acp"
                    merged[i] = _normalize_feature(ex, p)
                    break
            continue
        seen.add(fid)
        merged.append(f)

    diff = _diff_features(prev_feats, merged)
    _LAST_DIFF[p] = diff

    status_dict = dict(SOURCE_STATUS.get(p, {}))
    cache_data = {
        "provider": p,
        "cache_key": cache_key,
        "bin_path": meta.get("bin_path", ""),
        "mtime": meta.get("mtime", 0.0),
        "version": meta.get("version", ""),
        "marker_mtime": meta.get("marker_mtime", 0.0),
        "source_status": status_dict,
        "features": merged,
        "diff": diff,
        "cached_at": time.time(),
    }
    _save_cache(p, cache_data)
    return FeatureList(merged, source_status=status_dict)


def probe_all(force: bool = False) -> Dict[str, FeatureList]:
    """Probe all known providers sequentially."""
    results: Dict[str, FeatureList] = {}
    canon_cache: Dict[str, FeatureList] = {}
    for p in PROVIDERS.keys():
        pn = normalize_provider(p)
        if pn not in canon_cache:
            canon_cache[pn] = probe(pn, force=force)
        results[p] = canon_cache[pn]
    # also include any dynamic providers not in PROVIDERS
    for p in _dynamic_providers():
        if p not in results:
            results[p] = probe(p, force=force)
    return results


def registry(force: bool = False) -> List[Dict[str, Any]]:
    """Merge every provider's cached features into a single list."""
    all_feats: List[Dict[str, Any]] = []
    for provider in _dynamic_providers():
        p = normalize_provider(provider)
        cache = _load_cache(p)
        if not force and isinstance(cache, dict) and isinstance(cache.get("features"), list):
            all_feats.extend(cache.get("features") or [])
            continue
        feats = probe(p, force=force)
        all_feats.extend(feats)
    # dedupe by id
    seen = set()
    out = []
    for f in all_feats:
        fid = f.get("id") if isinstance(f, dict) else None
        if fid and fid in seen:
            continue
        if fid:
            seen.add(fid)
        out.append(f)
    return out


def find_features(query: str = "", kind: str = "", provider: str = "", portable_id: str = "", force: bool = False) -> List[Dict[str, Any]]:
    """Return thin index dicts matching filters."""
    provs = [normalize_provider(provider)] if provider else _dynamic_providers()
    q = (query or "").lower().strip()
    k = (kind or "").lower().strip()
    pid = (portable_id or "").lower().strip()
    out: List[Dict[str, Any]] = []
    for p in provs:
        feats = probe(p, force=force) if force else ( _load_cache(p) or {} ).get("features")
        if feats is None:
            feats = probe(p, force=False)
        for f in feats or []:
            if not isinstance(f, dict):
                continue
            f = _normalize_feature(f, p)
            if k and str(f.get("kind","")).lower() != k:
                continue
            if pid and str(f.get("portable_id","")).lower() != pid:
                continue
            if q:
                hay = " ".join([str(f.get("name","")), str(f.get("description","")), str(f.get("portable_id",""))]).lower()
                if q not in hay:
                    continue
            out.append({
                "portable_id": f.get("portable_id"),
                "kind": f.get("kind"),
                "name": f.get("name"),
                "provider": f.get("provider"),
                "description": f.get("description"),
                "feature_native": bool(f.get("feature_native")),
                "source": f.get("source"),
            })
    return out


def describe_feature(feature_id: str, provider: str = "") -> Optional[Dict[str, Any]]:
    """Return full feature entry by id or portable_id."""
    provs = [normalize_provider(provider)] if provider else _dynamic_providers()
    fid = (feature_id or "").strip()
    for p in provs:
        feats = ( _load_cache(p) or {} ).get("features")
        if feats is None:
            feats = probe(p, force=False)
        for f in feats or []:
            if not isinstance(f, dict):
                continue
            f = _normalize_feature(f, p)
            if f.get("id") == fid or f.get("portable_id") == fid or f.get("name") == fid:
                return {
                    "id": f.get("id"),
                    "provider": f.get("provider"),
                    "kind": f.get("kind"),
                    "name": f.get("name"),
                    "description": f.get("description"),
                    "source": f.get("source"),
                    "invoke": f.get("invoke"),
                    "version": f.get("version"),
                    "portable_id": f.get("portable_id"),
                    "args": f.get("args"),
                    "needs": f.get("needs"),
                    "feature_native": bool(f.get("feature_native")),
                }
    return None


TOOL_SEARCH_NAMES: List[str] = [
    "tool_search",
    "tool-search",
    "toolsearch",
    "search_tools",
    "search-tools",
]


def best_method_for(provider: str, capability: str = "tool_retrieval") -> Dict[str, Any]:
    """Data-driven method selection from probed features."""
    p = normalize_provider(provider)
    feats = ( _load_cache(p) or {} ).get("features")
    if feats is None:
        feats = probe(p, force=False)
    norm = [_normalize_feature(f, p) for f in (feats or []) if isinstance(f, dict)]
    names = {str(f.get("name","")).lower() for f in norm}
    kinds = {str(f.get("kind","")).lower() for f in norm}
    portable = {str(f.get("portable_id","")).lower() for f in norm}
    cap = (capability or "").lower().strip()

    def has(*tokens):
        return any(any(t in n for n in names) or any(t in pid for pid in portable) for t in tokens)

    if cap in ("tool_retrieval", "tool_search", "search"):
        if has(*TOOL_SEARCH_NAMES):
            return {"method": "tool_search", "feature_native": True, "reason": "provider exposes native tool_search"}
        if has("codemode", "code-mode"):
            return {"method": "codemode", "feature_native": True, "reason": "provider exposes codemode"}
        if has("use_feature", "use-feature"):
            return {"method": "use_feature", "feature_native": True, "reason": "provider exposes use_feature"}
        return {"method": "subway_layer", "feature_native": False, "reason": "no native tool retrieval feature probed; use Subway layer"}
    if cap in ("native_knob", "knob", "config"):
        if kinds & {"settings","hook","mcp","output_style","rule"}:
            return {"method": "native_knob", "feature_native": True, "reason": "native config/hook/mcp features detected"}
        return {"method": "subway_layer", "feature_native": False, "reason": "no native knob detected"}
    if cap in ("reroute", "fallback"):
        return {"method": "reroute", "feature_native": False, "reason": "reroute requested or no native capability"}
    # generic
    if norm:
        return {"method": "native_knob", "feature_native": True, "reason": "features detected"}
    return {"method": "subway_layer", "feature_native": False, "reason": "no features probed"}


def registry_status() -> Dict[str, Any]:
    """Per-provider cache timestamp, stale bool, source_status, counts."""
    status: Dict[str, Any] = {}
    for p in _dynamic_providers():
        cache = _load_cache(p) or {}
        cache_key, _ = _cache_key(p)
        stale = (cache.get("cache_key") != cache_key) if cache else True
        feats = cache.get("features") if isinstance(cache.get("features"), list) else []
        counts: Dict[str, int] = {}
        for f in feats:
            if isinstance(f, dict):
                k = str(f.get("kind","unknown"))
                counts[k] = counts.get(k, 0) + 1
        status[p] = {
            "cached_at": cache.get("cached_at"),
            "stale": bool(stale),
            "source_status": cache.get("source_status") or SOURCE_STATUS.get(p, {}),
            "counts": counts,
            "total": len(feats),
            "cache_key": cache.get("cache_key"),
        }
    return status
