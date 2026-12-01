"""Read-only thin tools for the railyard provider feature registry."""
from __future__ import annotations

from typing import Any


def _safe(fn, default):
    try:
        return fn()
    except Exception:
        return default


def _status_header() -> str:
    import railyard

    status = _safe(railyard.registry_status, {}) or {}
    if not isinstance(status, dict) or not status:
        return "railyard: no registry status"
    parts = []
    total = 0
    for provider, info in sorted(status.items()):
        if not isinstance(info, dict):
            continue
        n = info.get("total", 0)
        try:
            n = int(n)
        except Exception:
            n = 0
        total += n
        stale = "stale" if info.get("stale") else "fresh"
        parts.append(f"{provider}={n}({stale})")
    return f"railyard: {total} features across {len(parts)} providers" + (
        ": " + ", ".join(parts) if parts else ""
    )


def t_railyard(query: str = "", kind: str = "", provider: str = "", limit: int = 50) -> str:
    """Read-only thin index of registry features."""
    try:
        import railyard

        try:
            limit = int(limit)
        except Exception:
            limit = 50
        if limit < 0:
            limit = 0

        if str(kind or "").lower() == "capability":
            import railyard_capabilities

            g = railyard_capabilities.grid(force=False)
            providers = g.get("providers") or []
            classes = g.get("classes") or []
            lines = []
            stale_sources = g.get("stale_sources") or {}
            if stale_sources:
                stale_bits = []
                for prov, srcs in sorted(stale_sources.items()):
                    if srcs:
                        stale_bits.append(f"{prov}:stale({','.join(srcs)})")
                if stale_bits:
                    lines.append("stale: " + "; ".join(stale_bits))
            shown = classes[:limit]
            for cls in shown:
                if not isinstance(cls, dict):
                    continue
                cid = str(cls.get("id") or "")
                prov_map = cls.get("providers") or {}
                parts = []
                for p in providers:
                    info = prov_map.get(p) or {}
                    native = bool(info.get("native"))
                    how = str(info.get("how") or "").strip()
                    if native:
                        parts.append(f"{p}=yes({how})" if how else f"{p}=yes")
                    else:
                        parts.append(f"{p}=no")
                lines.append(f"{cid}: " + " ".join(parts))
            hidden = len(classes) - len(shown)
            if hidden > 0:
                lines.append(f"... {hidden} more hidden (limit={limit}, total={len(classes)})")
            if not shown:
                lines.append("(no capabilities)")
            return "\n".join(lines)

        rows = railyard.find_features(query=query, kind=kind, provider=provider) or []
        header = _status_header()
        lines = [header]
        shown = rows[:limit]
        for f in shown:
            if not isinstance(f, dict):
                continue
            portable_id = f.get("portable_id", "")
            fkind = f.get("kind", "")
            prov = f.get("provider", "")
            native = "yes" if f.get("feature_native") else "no"
            desc = str(f.get("description") or "").replace("\n", " ").strip()[:80]
            lines.append(f"{portable_id} | {fkind} | {prov} | native {native} | {desc}")
        hidden = len(rows) - len(shown)
        if hidden > 0:
            lines.append(f"... {hidden} more hidden (limit={limit}, total={len(rows)})")
        if not shown:
            lines.append("(no features)")
        return "\n".join(lines)
    except Exception as e:
        return f"Error: railyard unavailable: {e}"


def t_use_feature(name: str, provider: str = "") -> str:
    """Describe how to use a feature; portable fallback when not native."""
    try:
        import railyard

        d = railyard.describe_feature(name, provider=provider)
        if d is None:
            return f"Error: unknown feature {name}. Call railyard to list them."
        if d.get("feature_native"):
            desc = str(d.get("description") or "").strip()
            invoke = str(d.get("invoke") or "").strip()
            if desc and invoke:
                return f"{desc}\n{invoke}"
            return invoke or desc or str(d.get("name") or name)
        prov = d.get("provider") or provider or "provider"
        fname = d.get("name") or name
        prefix = f"feature_native=false: no native {fname} on {prov}; following portable text."
        try:
            import skills

            entry = skills.find_skill(str(fname))
            if entry:
                block = skills.borrow_block(entry)
                return f"{prefix}\n{block}"
        except Exception:
            pass
        desc = str(d.get("description") or "").strip()
        return f"{prefix}\n{desc}" if desc else prefix
    except Exception as e:
        return f"Error: use_feature failed: {e}"
