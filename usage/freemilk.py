"""FreeMilk allowance, read from the answer the app itself last got from api.milq.ai/auth/me/balance.

FreeMilk keeps that response in its HTTP cache (Cache.db, read-only here); Subway never holds the
user's FreeMilk sign-in. Shape:
  {daily_allowance, periodic_free_balance, initial_free_balance, subscription_balance,
   purchased_balance, next_refill_at, limits: [{key: "thirsty", daily, left}]}
The daily allowance and every per-model-group limit (e.g. "thirsty") refill at next_refill_at
(midnight UTC). Subscription and purchased sips do not reset daily.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import sqlite3
import sys
from typing import Any, Dict, Optional

BALANCE_URL = "https://api.milq.ai/auth/me/balance"


def cache_dir() -> str:
    custom = os.environ.get("SUBWAY_FREEMILK_CACHE")
    if custom:
        return os.path.expanduser(custom)
    if sys.platform == "darwin":
        return os.path.expanduser(os.path.join("~", "Library", "Caches", "ai.milq.mobile"))
    return ""  # only the Mac app exists today


def _ts(text: Any) -> Optional[float]:
    if not text:
        return None
    try:
        return _dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def read_balance(base: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The newest cached balance answer, plus when the app fetched it; None when there is none."""
    base = base or cache_dir()
    db = os.path.join(base, "Cache.db") if base else ""
    if not db or not os.path.isfile(db):
        return None
    for uri in (f"file:{db}?mode=ro", f"file:{db}?immutable=1"):
        try:
            con = sqlite3.connect(uri, uri=True, timeout=1.0)
        except sqlite3.Error:
            continue
        try:
            row = con.execute(
                "select r.time_stamp, d.isDataOnFS, d.receiver_data from cfurl_cache_response r "
                "join cfurl_cache_receiver_data d on d.entry_ID = r.entry_ID "
                "where r.request_key like ? order by r.time_stamp desc limit 1",
                (BALANCE_URL + "%",)).fetchone()
        except sqlite3.Error:
            row = None
        finally:
            con.close()
        if not row:
            continue
        stamp, on_fs, data = row
        if on_fs:
            name = data.decode() if isinstance(data, bytes) else str(data)
            try:
                with open(os.path.join(base, "fsCachedData", os.path.basename(name)), "rb") as f:
                    data = f.read()
            except OSError:
                return None
        try:
            body = json.loads(data)
        except (TypeError, ValueError):
            return None
        if not isinstance(body, dict):
            return None
        fetched = _ts(str(stamp).replace(" ", "T") + "+00:00") if stamp else None
        return {"balance": body, "fetched_at": fetched}
    return None


def _pct(left: Any, total: Any) -> Optional[float]:
    try:
        left_f, total_f = float(left), float(total)
    except (TypeError, ValueError):
        return None
    if total_f <= 0:
        return None
    return round(max(0.0, min(100.0, left_f / total_f * 100.0)), 2)


def pools(balance: Dict[str, Any]) -> list:
    """Gauges: the daily allowance, each per-model-group daily limit, then any sips that don't reset."""
    out = []
    resets = _ts(balance.get("next_refill_at"))
    daily = balance.get("daily_allowance")
    left_pct = _pct(balance.get("periodic_free_balance"), daily)
    if left_pct is not None:
        out.append({"key": "daily", "name": "Daily allowance", "windows": [{
            "key": "day", "label": "Daily allowance", "left_pct": left_pct,
            "used_pct": round(100.0 - left_pct, 2), "resets_at": resets, "disabled": False,
            "note": f"{float(balance.get('periodic_free_balance') or 0):g} of {float(daily):g} sips left"}]})
    for lim in balance.get("limits") or []:
        if not isinstance(lim, dict):
            continue
        pct = _pct(lim.get("left"), lim.get("daily"))
        if pct is None:
            continue
        key = str(lim.get("key") or "limit")
        name = f"{key.replace('_', ' ').title()} models"
        out.append({"key": key, "name": name, "windows": [{
            "key": "day", "label": f"{name}, daily", "left_pct": pct, "used_pct": round(100.0 - pct, 2),
            "resets_at": resets, "disabled": False,
            "note": f"{float(lim.get('left') or 0):g} of {float(lim.get('daily') or 0):g} sips left"}]})
    for key, name in (("subscription_balance", "Subscription sips"), ("purchased_balance", "Top-up sips"),
                      ("initial_free_balance", "Welcome sips")):
        amount = float(balance.get(key) or 0)
        if amount > 0:
            out.append({"key": key, "name": name, "windows": [{
                "key": "balance", "label": name, "left_pct": None, "used_pct": None, "resets_at": None,
                "disabled": False, "note": f"{amount:g} sips, no daily reset"}]})
    return out
