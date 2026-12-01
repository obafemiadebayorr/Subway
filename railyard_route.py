"""Railyard feature resolution and routing (F3 / F9)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple


def default_features(provider: str, pattern: str = "", role: str = "", prompt: str = "") -> List[str]:
    """Default features for a workflow pattern or role. Never raises; returns [] on any error."""
    try:
        import server as _s
        cfg = _s._load_json("config.json")
        if not isinstance(cfg, dict):
            cfg = {}
        if cfg.get("railyard_auto", True) is False:
            return []
        feature_map = cfg.get("railyard_default_features")
        if not isinstance(feature_map, dict):
            feature_map = {
                "deep_refactor": ["context_slice"],
                "parallel_audit": ["context_slice"],
                "explore": ["context_slice"],
                "ordered_pipeline": ["context_slice"],
            }
        pat_key = str(pattern or "").strip()
        features = feature_map.get(pat_key)
        if features and isinstance(features, list):
            return [str(f) for f in features if f]
        return []
    except Exception:
        return []


def resolve_features(features: List[str], provider: str) -> Dict[str, Any]:
    """Resolve features against provider via railyard and skills.

    Returns:
        {"provider": str, "prompt_text": str, "notes": List[str]}
    """
    try:
        import railyard
    except Exception:
        railyard = None

    try:
        import skills
    except Exception:
        skills = None

    curr_provider = provider or ""
    prompt_blocks: List[str] = []
    notes: List[str] = []

    for f in features:
        if not f:
            continue
        f_str = str(f).strip()
        if not f_str:
            continue

        if railyard is None:
            notes.append(f"{f_str}: unknown feature")
            continue

        target_p = curr_provider if curr_provider not in ("", "auto") else ""
        d = None
        try:
            d = railyard.describe_feature(f_str, provider=target_p)
        except Exception:
            d = None

        # Case (a): native on target provider (d and d['feature_native']) -> note 'f: native on <p>'; nothing appended.
        if d and d.get("feature_native"):
            p_found = d.get("provider") or curr_provider
            notes.append(f"{f_str}: native on {p_found}")
            continue

        # Case (b): provider=='auto' and railyard.find_features(portable_id=f) has an entry with feature_native True on another provider P -> reroute: provider=P, note 'f: rerouted to P'.
        rerouted = False
        if curr_provider == "auto":
            try:
                entries = railyard.find_features(portable_id=f_str)
            except Exception:
                entries = []
            for entry in entries or []:
                if entry and entry.get("feature_native"):
                    p_target = entry.get("provider")
                    if p_target:
                        curr_provider = p_target
                        notes.append(f"{f_str}: rerouted to {p_target}")
                        rerouted = True
                        break
        if rerouted:
            continue

        # Case (c): otherwise portable translation (F9):
        # if skills.find_skill(name) returns an entry e, append skills.borrow_block(e) to prompt_text, note 'f: portable text (feature_native=false)';
        # else if d exists append '=== FEATURE f === <description>';
        # else note 'f: unknown feature' (never raise, never drop silently).
        translated = False
        if skills is not None:
            try:
                e = skills.find_skill(f_str)
            except Exception:
                e = None
            if e:
                try:
                    block = skills.borrow_block(e)
                    prompt_blocks.append(block)
                    notes.append(f"{f_str}: portable text (feature_native=false)")
                    translated = True
                except Exception:
                    pass

        if not translated:
            if d:
                desc = d.get("description") or ""
                prompt_blocks.append(f"=== FEATURE {f_str} ===\n{desc}".strip())
                notes.append(f"{f_str}: portable text (feature_native=false)")
            else:
                notes.append(f"{f_str}: unknown feature")

    prompt_text = "\n\n".join(prompt_blocks)
    return {
        "provider": curr_provider,
        "prompt_text": prompt_text,
        "notes": notes,
    }


def select_route(
    features: List[str],
    provider: str,
    *,
    context_tokens: int = 0,
    explicit_provider: bool = False,
    budget: Optional[float] = None,
    max_tokens: int = 0,
    max_seconds: int = 0,
    permission_mode: str = "",
    launcher: str = "",
    identity: str = "",
) -> Dict[str, Any]:
    """Select route according to §6.2 three-route preference.

    1. subway_layer for Subway-layer optimizations (tool index / decisions slicing / compaction).
    2. reroute cross-provider when provider in ("", "auto") or not explicit_provider on context-heavy step,
       strictly preserving max_tokens, max_seconds, budget, permission_mode, launcher, identity in preserved
       (NEVER moving secrets).
    3. native_knob: emit cli_flags ONLY if railyard.describe_feature / railyard.probe proves the flag exists
       on that provider; else portable_text emulation with feature_native=False and an explicit warning note.

    Returns:
        {
            "provider": str,
            "rerouted": bool,
            "route": str,
            "cli_flags": List[str],
            "prompt_text": str,
            "feature_native": bool,
            "notes": List[str],
            "preserved": Dict[str, Any],
        }
    """
    try:
        import railyard
    except Exception:
        railyard = None

    try:
        import skills
    except Exception:
        skills = None

    preserved: Dict[str, Any] = {
        "max_tokens": max_tokens,
        "max_seconds": max_seconds,
        "budget": budget,
        "permission_mode": permission_mode,
        "launcher": launcher,
        "identity": identity,
    }

    curr_provider = provider or ""
    rerouted = False
    notes: List[str] = []
    cli_flags: List[str] = []
    prompt_blocks: List[str] = []
    feature_native = False

    cleaned_features = [str(f).strip() for f in (features or []) if f and str(f).strip()]

    # Subway-layer optimization feature tokens
    subway_layer_tokens = {
        "tool_index", "tool-index", "tool_search", "tool-search",
        "decisions_slicing", "decisions-slicing", "decisions",
        "compaction", "context_slice", "slice", "subway_layer"
    }

    has_subway_layer = any(
        any(tok in f.lower() for tok in subway_layer_tokens)
        for f in cleaned_features
    )

    # 1. subway_layer preference
    if has_subway_layer:
        route = "subway_layer"
        for f in cleaned_features:
            notes.append(f"{f}: subway_layer optimization")
        return {
            "provider": curr_provider,
            "rerouted": False,
            "route": route,
            "cli_flags": [],
            "prompt_text": "",
            "feature_native": False,
            "notes": notes,
            "preserved": preserved,
        }

    # 2. reroute cross-provider
    # When provider in ("", "auto") or not explicit_provider on context-heavy step (e.g. context_tokens > 64000 or feature requires native provider)
    is_context_heavy = context_tokens >= 64000 or (context_tokens > 0 and curr_provider in ("", "auto"))
    can_reroute = curr_provider in ("", "auto") or not explicit_provider

    if can_reroute and (is_context_heavy or curr_provider in ("", "auto")):
        # Check if features suggest a specific native provider
        target_p = ""
        if railyard is not None:
            for f in cleaned_features:
                try:
                    entries = railyard.find_features(portable_id=f)
                except Exception:
                    entries = []
                for entry in entries or []:
                    if entry and entry.get("feature_native"):
                        target_p = entry.get("provider") or ""
                        if target_p and target_p != curr_provider:
                            break
                if target_p:
                    break

        # If context-heavy without explicit feature target, pick high-capacity provider (e.g. claude or antigravity)
        if not target_p and is_context_heavy:
            if curr_provider in ("opencode", "local", "pi"):
                target_p = "antigravity"
            elif curr_provider in ("", "auto"):
                target_p = "claude"

        if target_p and target_p != curr_provider:
            old_p = curr_provider or "auto"
            curr_provider = target_p
            rerouted = True
            notes.append(f"rerouted from {old_p} to {target_p} (context_tokens={context_tokens})")
            return {
                "provider": curr_provider,
                "rerouted": True,
                "route": "reroute",
                "cli_flags": [],
                "prompt_text": "",
                "feature_native": True,
                "notes": notes,
                "preserved": preserved,
            }

    # 3. native_knob vs portable_text
    # Emit cli_flags ONLY if railyard.describe_feature / railyard.probe proves the flag exists on that provider;
    # else portable_text emulation with feature_native=False and an explicit warning note.
    all_native = True if cleaned_features else False

    for f in cleaned_features:
        d = None
        if railyard is not None:
            try:
                d = railyard.describe_feature(f, provider=curr_provider)
            except Exception:
                d = None

        is_native = bool(d and d.get("feature_native"))
        flag_found = None

        if is_native and d:
            invoke = d.get("invoke") or {}
            raw_flag = None
            if isinstance(invoke, dict) and not invoke.get("subcommand"):
                raw_flag = invoke.get("cli_flag") or invoke.get("flag")
            elif isinstance(invoke, str) and invoke.startswith("-"):
                raw_flag = invoke
            elif d.get("kind") == "flag" and f.startswith("-"):
                raw_flag = f
            else:
                raw_flag = None

            if raw_flag and isinstance(raw_flag, str):
                tokens = [t.strip() for t in raw_flag.replace(",", " ").split() if t.strip()]
                long_flags = [t for t in tokens if t.startswith("--")]
                short_flags = [t for t in tokens if t.startswith("-")]
                chosen = long_flags[0] if long_flags else (short_flags[0] if short_flags else None)
                if chosen and chosen.startswith("-"):
                    flag_found = chosen

        if flag_found:
            cli_flags.append(flag_found)
            notes.append(f"{f}: native flag {flag_found} on {curr_provider}")
        elif is_native:
            notes.append(f"{f}: native on {curr_provider}")
        else:
            all_native = False
            notes.append(f"WARNING: {f} not native on {curr_provider}; falling back to portable_text emulation")
            # Portable text emulation
            translated = False
            if skills is not None:
                try:
                    e = skills.find_skill(f)
                except Exception:
                    e = None
                if e:
                    try:
                        block = skills.borrow_block(e)
                        prompt_blocks.append(block)
                        translated = True
                    except Exception:
                        pass
            if not translated:
                if d and d.get("description"):
                    prompt_blocks.append(f"=== FEATURE {f} ===\n{d.get('description')}".strip())
                else:
                    prompt_blocks.append(f"=== FEATURE {f} ===\nEmulated portable feature.")

    prompt_text = "\n\n".join(prompt_blocks)
    route = "native_knob" if (cli_flags or (all_native and cleaned_features)) else "portable_text"
    feature_native = bool(all_native and cleaned_features)

    return {
        "provider": curr_provider,
        "rerouted": rerouted,
        "route": route,
        "cli_flags": cli_flags,
        "prompt_text": prompt_text,
        "feature_native": feature_native,
        "notes": notes,
        "preserved": preserved,
    }


def apply_feature_args(
    cmd: List[str],
    provider: str,
    feature_route: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Apply feature CLI flags to command invocation.

    - Replaces value in place if a --flag already exists in cmd.
    - Inserts new flags right before "-p" for claude if "-p" is in cmd.
    - Appends new flags for other providers.
    - Dedupes boolean flags if already present.
    - Never mutates input cmd.
    """
    if not feature_route:
        return list(cmd)

    if "feature_native" in feature_route and not feature_route.get("feature_native"):
        return list(cmd)

    prov = (provider or "").strip().lower()
    if prov == "agy":
        prov = "antigravity"
    route_prov = (feature_route.get("provider") or "").strip().lower()
    if route_prov == "agy":
        route_prov = "antigravity"

    if route_prov and route_prov != "auto" and prov and route_prov != prov:
        return list(cmd)

    cli_flags_raw = feature_route.get("cli_flags") or []
    cli_flags = [str(x) for x in cli_flags_raw if str(x)]
    if not cli_flags:
        return list(cmd)

    out = list(cmd)

    # Parse cli_flags into (flag, value) pairs and boolean flags
    parsed_items: List[Tuple[str, Optional[str]]] = []
    i = 0
    n = len(cli_flags)
    while i < n:
        item = cli_flags[i]
        if item.startswith("-"):
            if i + 1 < n and not cli_flags[i + 1].startswith("-"):
                parsed_items.append((item, cli_flags[i + 1]))
                i += 2
            else:
                parsed_items.append((item, None))
                i += 1
        else:
            if ":" in item:
                resolved_flag = None
                try:
                    import railyard
                    d = railyard.describe_feature(item, provider=prov) or {}
                except Exception:
                    d = {}
                if d.get("feature_native"):
                    invoke = d.get("invoke") or {}
                    if not invoke.get("subcommand"):
                        raw_flag = invoke.get("cli_flag") or invoke.get("flag") or ""
                        import re
                        flags = [f.strip() for f in re.split(r"[,\s]+", str(raw_flag)) if f.strip().startswith("-")]
                        long_flags = [f for f in flags if f.startswith("--")]
                        if long_flags:
                            resolved_flag = long_flags[0]
                        elif flags:
                            resolved_flag = flags[0]
                if resolved_flag:
                    parsed_items.append((resolved_flag, None))
            i += 1

    for flag, val in parsed_items:
        if val is not None:
            if flag in out:
                idx = out.index(flag)
                if idx + 1 < len(out) and not out[idx + 1].startswith("-"):
                    out[idx + 1] = val
                else:
                    out.insert(idx + 1, val)
            else:
                if prov == "claude" and "-p" in out:
                    p_idx = out.index("-p")
                    out.insert(p_idx, flag)
                    out.insert(p_idx + 1, val)
                else:
                    out.extend([flag, val])
        else:
            if flag not in out:
                if prov == "claude" and "-p" in out:
                    p_idx = out.index("-p")
                    out.insert(p_idx, flag)
                else:
                    out.append(flag)

    return out

