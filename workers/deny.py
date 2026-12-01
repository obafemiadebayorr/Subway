import os


def lists(cfg=None):
    try:
        from hud_server import settings_api as sa
        dp = str(sa.value("spin_deny_providers", cfg) or "")
        dm = str(sa.value("spin_deny_models", cfg) or "")
    except Exception:
        cfg = cfg or {}
        dp = str(cfg.get("spin_deny_providers", "copilot") or "")
        dm = str(cfg.get("spin_deny_models", "gemma4,argon") or "")
    return ({p.strip().lower() for p in dp.split(",") if p.strip()},
            [m.strip().lower() for m in dm.split(",") if m.strip()])


def is_denied(provider="", model="", cfg=None):
    dp, dm = lists(cfg)
    return str(provider or "").lower() in dp or any(m in str(model or "").lower() for m in dm)
