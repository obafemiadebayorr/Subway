"""Model lists for providers whose CLI reports its own models (Devin, Cursor, Codex).

Each CLI is asked live and a good list is cached for a day; a failed or empty answer is
never cached. The account's default model goes first, because the composer picks the
first untagged model when the user switches to a provider: Cursor marks its default,
Codex reads `model` from its config or ranks by priority, and Devin is learned from the
model its own sessions last ran (a model the plan refuses never gets a session row).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from typing import Any, Callable, Optional

CACHE_SECONDS = 86400

_DEVIN_LINE = re.compile(r"^\s{2,}(\S+)\s{2,}(.+?)(?:\s+\[(.*)\])?\s*$")
_DEVIN_FAMILY = re.compile(r"^(\S.*?) \(([^)\s]+)\)\s*$")
_CURSOR_LINE = re.compile(r"^\s*([A-Za-z0-9][\w.\-:/]*)\s+-\s+(.+?)\s*$")


def _model(mid: str, name: str, hint: str = "", efforts: Optional[list] = None) -> dict:
    return {"id": mid, "name": name, "efforts": efforts, "hint": hint, "tag": ""}


def _first(models: list, mid: str) -> list:
    """Move the model whose id (or one of its concrete variants) is *mid* to the front."""
    if not mid:
        return models
    hit = [m for m in models if m["id"] == mid or mid in (m.get("variants") or {}).values()]
    if not hit:
        return models
    m = hit[0]
    for eff, cid in (m.get("variants") or {}).items():
        if cid == mid and eff:
            m["default_effort"] = eff  # the level the account last ran
    return [m] + [x for x in models if x is not m]


# ---- families: one composer model per family, efforts pick the concrete CLI id ----

EFFORT_MEANING = {
    "default": "The family's own default level",
    "none": "No extra reasoning",
    "minimal": "Barely any reasoning, fastest",
    "low": "Light reasoning, fast and cheap",
    "medium": "Balanced speed and depth",
    "high": "Deeper reasoning, slower",
    "xhigh": "Extra-deep reasoning for hard problems",
    "max": "Maximum reasoning, slowest and costliest",
}
# Speed/context modifiers are not effort levels; rows differing only by them stay separate families.
_MODIFIER_WORDS = {"fast", "lightning", "priority", "1m", "ultrafast"}
_EFFORT_VOCAB_CACHE = "cli_effort_vocab.json"
_EFF_KEY = {"extra high": "xhigh", "extra-high": "xhigh", "x-high": "xhigh"}


def _norm_eff_word(w: str) -> str:
    k = str(w or "").strip().lower().replace("_", "-")
    return _EFF_KEY.get(k, k)


def _effort_key(words: list) -> str:
    keys = [_norm_eff_word(w) for w in words]
    return "+".join(keys) if keys else "default"


def _id_tokens(mid: str) -> list:
    return [t for t in re.split(r"[-_]+", str(mid or "").lower()) if t]


def _family_learn_key(m: dict) -> str:
    """Grouping key for learning effort words: family slug, else name with one word removed."""
    fam = str(m.get("family") or "").strip().lower()
    if fam:
        return "fam:" + fam
    name = str(m.get("name") or m.get("id") or "")
    words = [w for w in re.split(r"\s+", name.strip()) if w]
    # Cursor-style: rows sharing the same name once one word is removed.
    if len(words) >= 2:
        return "name:" + " ".join(words[:-1]).lower()
    return "name:" + name.lower()


def learn_effort_vocab(models: list, *, load: Callable[[str], Any] = None) -> dict:
    """Learn effort words from model ids: tokens that vary between otherwise-identical ids
    within a family, counted as effort when varying in >=2 families. Order comes from Codex's
    live supported_reasoning_levels when cached, else median position across families."""
    groups: dict[str, list[list[str]]] = {}
    for m in models or []:
        k = _family_learn_key(m)
        groups.setdefault(k, []).append(_id_tokens(m.get("id") or ""))
    # varying token -> set of family keys where it varied
    varies: dict[str, set] = {}
    positions: dict[str, list[int]] = {}
    for fk, toks_list in groups.items():
        seen = set()
        for i, a in enumerate(toks_list):
            for b in toks_list[i + 1:]:
                if len(a) != len(b):
                    continue
                diffs = [j for j, (ta, tb) in enumerate(zip(a, b)) if ta != tb]
                if len(diffs) != 1:
                    continue
                j = diffs[0]
                for tok in (a[j], b[j]):
                    t = _norm_eff_word(tok)
                    if not t or t in _MODIFIER_WORDS or t.isdigit():
                        continue
                    seen.add((t, j, len(a)))
        # Also count known effort words present in ids (handles single-row families).
        for a in toks_list:
            for j, tok in enumerate(a):
                t = _norm_eff_word(tok)
                if t in EFFORT_MEANING and t not in _MODIFIER_WORDS:
                    seen.add((t, j, len(a)))
        for t, j, n in seen:
            varies.setdefault(t, set()).add(fk)
            # relative position from end is stable across different id prefixes
            positions.setdefault(t, []).append(n - j)
    # Known effort words are accepted when they vary in >=1 family; unknown words need >=2 families.
    learned = {w for w, fks in varies.items() if len(fks) >= 2 or (len(fks) >= 1 and w in EFFORT_MEANING)}
    # merge with previously learned vocab, never shrink silently
    prev = {}
    if load:
        try:
            prev = load(_EFFORT_VOCAB_CACHE) or {}
        except Exception:
            prev = {}
    if isinstance(prev, dict):
        for w in prev.get("words") or []:
            if isinstance(w, str) and w:
                learned.add(_norm_eff_word(w))
    order = _effort_order(learned, positions, load=load)
    return {"words": order, "timestamp": time.time(), "known": sorted(learned)}


def _effort_order(words: set, positions: dict[str, list[int]], *, load=None) -> list:
    if not words:
        return []
    # Prefer Codex's live supported_reasoning_levels order when that cache exists.
    codex_order = []
    if load:
        try:
            for m in cached_models("codex", load) or []:
                for e in (m.get("efforts") or []):
                    e = _norm_eff_word(e)
                    if e and e not in codex_order:
                        codex_order.append(e)
        except Exception:
            codex_order = []
    ranked = [w for w in codex_order if w in words]
    rest = [w for w in words if w not in ranked]
    # Remaining words: median position across families, then canonical known order, then alpha.
    canonical = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
    canon_rank = {w: i for i, w in enumerate(canonical)}

    def med_pos(w):
        ps = sorted(positions.get(w) or [999])
        return ps[len(ps) // 2]
    rest.sort(key=lambda w: (med_pos(w), canon_rank.get(w, 999), w))
    return ranked + rest


def _effort_vocab(load=None, save=None, models=None, vocab=None) -> dict:
    if isinstance(vocab, dict) and vocab.get("words"):
        return vocab
    if models is not None:
        v = learn_effort_vocab(models, load=load)
        if save and models:
            try:
                save(_EFFORT_VOCAB_CACHE, v)
            except Exception:
                pass
        return v
    if load:
        try:
            v = load(_EFFORT_VOCAB_CACHE)
            if isinstance(v, dict) and v.get("words"):
                return v
        except Exception:
            pass
    return {"words": [], "timestamp": 0}


def _effort_rank(key: str, vocab_words: list) -> tuple:
    order = {w: i for i, w in enumerate(vocab_words or [])}
    parts = [_norm_eff_word(k) for k in key.split("+")]
    return tuple(order.get(k, 999) if k != "default" else -1 for k in parts)


def _effort_hint(key: str, vocab_words: list = None) -> str:
    parts = [_norm_eff_word(k) for k in key.split("+")]
    if len(parts) == 1:
        return EFFORT_MEANING.get(parts[0], "")
    a, b = parts[0], parts[1]
    ha = EFFORT_MEANING.get(a, a.capitalize())
    hb = EFFORT_MEANING.get(b, b)
    return f"{ha} for the main model, {hb} for its sidekick"


def _name_effort_words(name: str, vocab_words: list) -> list:
    """Effort words found in a display name, in order of appearance."""
    if not vocab_words:
        return []
    # Match longer phrases first (extra high) then single words.
    pats = sorted({_norm_eff_word(w) for w in vocab_words}, key=len, reverse=True)
    found = []
    lower = str(name or "")
    for p in pats:
        # match word-boundary in name; allow space/hyphen in name for multi-token normalized forms
        name_pat = re.escape(p).replace(r"\-", r"[\s\-]")
        rx = re.compile(r"\b(" + name_pat + r")\b", re.I)
        for m in rx.finditer(lower):
            found.append((m.start(), _norm_eff_word(m.group(1))))
    found.sort(key=lambda x: x[0])
    # dedupe overlapping spans by start
    out, last = [], -1
    for pos, w in found:
        if pos < last:
            continue
        out.append(w)
        last = pos + len(w)
    return out


def _strip_effort_words(name: str, vocab_words: list) -> str:
    if not vocab_words:
        return str(name or "")
    pats = sorted({_norm_eff_word(w) for w in vocab_words}, key=len, reverse=True)
    s = str(name or "")
    for p in pats:
        name_pat = re.escape(p).replace(r"\-", r"[\s\-]")
        s = re.compile(r"\b" + name_pat + r"\b", re.I).sub("", s)
    s = re.sub(r"\s{2,}", " ", s).replace("( ", "(").replace(" )", ")").replace(" +", " +").strip()
    return s


def _parse_fusion_row(m: dict, vocab_words: list) -> Optional[dict]:
    """Parse a fusion row into lead/sidekick components. Returns None if not parseable."""
    mid = str(m.get("id") or "")
    if "-sidekick-" not in mid:
        return None
    left, right = mid.split("-sidekick-", 1)
    if left.startswith("fusion-"):
        left = left[len("fusion-"):]
    def split_effort(part: str):
        toks = _id_tokens(part)
        # find effort token (learned vocab word) - prefer the one closest to end but before modifiers?
        # Per contract: "lead 'claude-opus-5-5-fast' (Fast stays part of the lead), leadEffort 'medium'"
        # so effort token is removed, modifiers like fast stay. Effort can be anywhere; pick last learned-effort token.
        eff_idx = None
        for i, t in enumerate(toks):
            if _norm_eff_word(t) in set(vocab_words or []) and _norm_eff_word(t) not in _MODIFIER_WORDS:
                eff_idx = i
        if eff_idx is None:
            return part, "default"
        eff = _norm_eff_word(toks[eff_idx])
        slug = "-".join(t for i, t in enumerate(toks) if i != eff_idx)
        return slug, eff
    lead, lead_eff = split_effort(left)
    sidekick, side_eff = split_effort(right)
    # Names from row name: "Fusion (Claude Opus 5.5 Medium Fast + SWE-2.1 Medium)"
    name = str(m.get("name") or "")
    lead_name, side_name = lead, sidekick
    nm = re.match(r"^Fusion\s*\((.+)\s*\+\s*(.+)\)\s*$", name)
    if nm:
        lead_name_raw, side_name_raw = nm.group(1).strip(), nm.group(2).strip()
        lead_name = _strip_effort_words(lead_name_raw, vocab_words).strip() or lead_name_raw
        side_name = _strip_effort_words(side_name_raw, vocab_words).strip() or side_name_raw
    return {
        "lead": lead, "leadEffort": lead_eff, "leadName": lead_name,
        "sidekick": sidekick, "sidekickEffort": side_eff, "sidekickName": side_name,
        "id": mid, "price": str(m.get("hint") or ""),
    }


def _build_fusion_model(rows: list, vocab_words: list) -> Optional[dict]:
    parsed = [p for p in (_parse_fusion_row(m, vocab_words) for m in rows) if p]
    if not parsed:
        return None
    leads: dict[str, dict] = {}
    sidekicks: dict[str, dict] = {}
    pairs: dict[str, str] = {}
    prices: dict[str, str] = {}
    for p in parsed:
        lk, sk = p["lead"], p["sidekick"]
        leads.setdefault(lk, {"id": lk, "name": p["leadName"], "efforts": []})
        sidekicks.setdefault(sk, {"id": sk, "name": p["sidekickName"], "efforts": []})
        if p["leadEffort"] not in leads[lk]["efforts"]:
            leads[lk]["efforts"].append(p["leadEffort"])
        if p["sidekickEffort"] not in sidekicks[sk]["efforts"]:
            sidekicks[sk]["efforts"].append(p["sidekickEffort"])
        pair_key = f"{p['lead']}|{p['leadEffort']}|{p['sidekick']}|{p['sidekickEffort']}"
        pairs[pair_key] = p["id"]
        if p["price"]:
            prices[p["id"]] = p["price"]
    # stable order: preserve first-seen
    def sort_efforts(effs):
        return sorted(effs, key=lambda k: _effort_rank(k, vocab_words))
    for v in leads.values():
        v["efforts"] = sort_efforts(v["efforts"])
    for v in sidekicks.values():
        v["efforts"] = sort_efforts(v["efforts"])
    # default: first parsed row's components
    d = parsed[0]
    default = {"lead": d["lead"], "leadEffort": d["leadEffort"],
               "sidekick": d["sidekick"], "sidekickEffort": d["sidekickEffort"]}
    variants = {"default": d["id"]}
    variants.update(pairs)
    fam = _model("fusion", "Fusion",
                 "Lead model plans and reviews; a cheaper sidekick writes code and runs tests", [])
    fam["variants"] = variants
    fam["fusion"] = {
        "leads": list(leads.values()),
        "sidekicks": list(sidekicks.values()),
        "pairs": pairs,
        "prices": prices,
        "default": default,
    }
    return fam


def collapse_families(models: list, *, load: Callable[[str], Any] = None,
                      save: Callable[[str, Any], None] = None, vocab: dict = None) -> list:
    """One composer model per family; the efforts pick the concrete CLI id.

    Rows are grouped by their CLI family (Devin's `Name (slug)` headers, when known) and by
    their display name with the effort words taken out, so "SWE-2 Flash High" and "SWE-2
    Flash Medium" become "SWE-2 Flash" with efforts, while "... Fast", "... Ultrafast" and
    Fusion pairings ("Opus 5.5 Medium + SWE-2 High" -> effort "medium+high") stay their own
    models.  Each family keeps `variants` {effort: concrete id}; "default" is the row with no
    effort word, or the family slug itself when the CLI accepts one (Devin picks the level)."""
    v = _effort_vocab(load=load, save=save, models=models, vocab=vocab)
    vocab_words = list(v.get("words") or [])
    groups: dict = {}
    order: list = []
    fusion_rows: list = []
    fusion_seen = False
    for m in models:
        if str(m.get("family") or "") == "fusion":
            if not fusion_seen:
                order.append(("__fusion__", ""))
                fusion_seen = True
            fusion_rows.append(m)
            continue
        name = str(m.get("name") or m["id"])
        words = _name_effort_words(name, vocab_words)
        stripped = _strip_effort_words(name, vocab_words)
        key = (m.get("family") or "", stripped)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append((_effort_key(words), m))
    out = []
    for key in order:
        family, stripped = key
        if family == "__fusion__":
            fm = _build_fusion_model(fusion_rows, vocab_words)
            if fm:
                out.append(fm)
            continue
        rows = groups[key]
        variants: dict = {}
        extra = []
        for eff, m in rows:
            if eff in variants:
                extra.append(m)  # same name twice (e.g. a 1M-context twin): keep it as its own model
            else:
                variants[eff] = m["id"]
        if len(variants) == 1 and "default" in variants:
            plain = rows[0][1]
            if plain.get("efforts") is None:
                plain["efforts"] = []  # the CLI has no effort setting for it: say so, don't call it unknown
            out.append(plain)
            out.extend(extra)
            continue
        fam_name = rows[0][1].get("family_name") or ""
        use_slug = bool(family) and stripped == fam_name
        if use_slug and "default" not in variants:
            variants["default"] = family  # the CLI resolves its own default level for the slug
        efforts = sorted(variants, key=lambda k: _effort_rank(k, vocab_words))
        mid = family if use_slug else variants.get("default") or rows[0][1]["id"]
        first = dict((e, m) for e, m in rows).get("default") or rows[0][1]
        fam = _model(mid, stripped or mid, first.get("hint", ""), efforts)
        fam["variants"] = variants
        fam["effort_hints"] = {e: _effort_hint(e, vocab_words) for e in efforts}
        out.append(fam)
        out.extend(extra)
    return out


def resolve_variant(model: str, effort: str, models: list) -> str:
    """The concrete CLI id for a composer (family, effort) pick; *model* itself otherwise."""
    for m in models or []:
        if m.get("id") == model and m.get("variants"):
            v = m["variants"]
            return v.get(effort or "") or v.get("default") or v.get(m.get("default_effort") or "") or next(iter(v.values()))
    return model


# ---- Devin -----------------------------------------------------------------

def parse_devin(out: str) -> list:
    """`devin models` prints family headers, then indented `id   Name  [price]` rows."""
    models = []
    family, family_name = "", ""
    for line in str(out or "").splitlines():
        h = _DEVIN_FAMILY.match(line)
        if h:
            family_name, family = h.group(1).strip(), h.group(2).strip()
            continue
        m = _DEVIN_LINE.match(line)
        if m:
            row = _model(m.group(1), m.group(2).strip(), (m.group(3) or "").strip())
            if family:
                row["family"], row["family_name"] = family, family_name
            models.append(row)
    return models


def devin_last_used(db_path: str = "") -> str:
    """The model Devin's newest session ran; refused (plan-gated) models never get a row."""
    db_path = db_path or os.path.join(
        os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share"),
        "devin", "cli", "sessions.db")
    if not os.path.isfile(db_path):
        return ""
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute("SELECT model FROM sessions WHERE model != '' "
                              "ORDER BY created_at DESC LIMIT 1").fetchone()
        finally:
            con.close()
    except Exception:
        return ""
    return str(row[0]) if row and row[0] else ""


def _devin_order(models: list) -> list:
    return _first(models, devin_last_used())


# ---- Cursor ----------------------------------------------------------------

def parse_cursor(out: str) -> list:
    """`agent models` prints `id - Name` rows; the default row ends with "(default)"."""
    models, default = [], ""
    for line in str(out or "").splitlines():
        m = _CURSOR_LINE.match(line)
        if not m:
            continue
        name = m.group(2)
        tag = re.search(r"\s*\(([^)]*)\)\s*$", name)
        if tag and re.search(r"\b(default|current)\b", tag.group(1)):
            name = name[:tag.start()]
            if "default" in tag.group(1) or not default:
                default = m.group(1)
        models.append(_model(m.group(1), name))
    return _first(models, default)


# ---- Codex -----------------------------------------------------------------

def _codex_config_model(home: str = "") -> str:
    path = os.path.join(home or os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex"),
                        "config.toml")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.lstrip().startswith("["):
                    break  # only the top-level key, not a profile's
                m = re.match(r'\s*model\s*=\s*"([^"]+)"', line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return ""


def parse_codex(out: str, configured: str = "") -> list:
    """`codex debug models` prints JSON; listed models only, ranked by priority."""
    try:
        data = json.loads(out)
    except Exception:
        return []
    rows = data.get("models") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []
    rows = [r for r in rows if isinstance(r, dict) and r.get("slug") and r.get("visibility", "list") == "list"]
    rows.sort(key=lambda r: (r.get("priority") is None, r.get("priority") or 0))
    models = []
    for r in rows:
        effs = [e.get("effort") for e in (r.get("supported_reasoning_levels") or []) if isinstance(e, dict) and e.get("effort")]
        m = _model(str(r["slug"]), str(r.get("display_name") or r["slug"]), str(r.get("description") or ""), effs or None)
        # Codex describes each level itself; fall back to the shared meanings.
        m["effort_hints"] = {e.get("effort"): str(e.get("description") or EFFORT_MEANING.get(e.get("effort"), ""))
                             for e in (r.get("supported_reasoning_levels") or []) if isinstance(e, dict) and e.get("effort")}
        if r.get("default_reasoning_level"):
            m["default_effort"] = str(r["default_reasoning_level"])
        models.append(m)
    if configured:
        return _first(models, configured)
    # Which models an account may use depends on its sign-in (a ChatGPT plan refuses some
    # listed ones), so the first pick lets the CLI choose its own default.
    return ([_model("", "Account default", "Codex picks the model your sign-in allows", [])] + models) if models else models


# ---- shared ----------------------------------------------------------------

def _find_bin(name: str) -> Optional[str]:
    try:
        from providers import lines as _pl
        return _pl._find_headless_bin(name)
    except Exception:
        return None


# provider id -> (label, headless binary name, argv after the binary, parser)
SPECS: dict[str, tuple[str, str, list, Callable[..., list]]] = {
    "devin": ("Devin", "devin", ["models"],
              lambda out, load=None, save=None: _devin_order(collapse_families(parse_devin(out), load=load, save=save))),
    "cursor": ("Cursor", "agent", ["models"],
               lambda out, load=None, save=None: collapse_families(parse_cursor(out), load=load, save=save)),
    "codex": ("Codex", "codex", ["debug", "models"],
              lambda out, load=None, save=None: parse_codex(out, _codex_config_model())),
}


def entry(pid: str, *, load: Callable[[str], Any], save: Callable[[str, Any], None],
          run: Callable[..., Any] = subprocess.run, find_bin: Callable[[str], Optional[str]] = _find_bin) -> Optional[dict]:
    """Provider entry for /api/models, or None when that CLI is not installed."""
    spec = SPECS.get(pid)
    if not spec:
        return None
    label, bin_name, argv, parse = spec
    binary = find_bin(bin_name)
    if not binary:
        return None
    cache_name = f"{pid}_cli_models_v5.json"
    cache = load(cache_name)
    if isinstance(cache, dict) and cache.get("models") and time.time() - float(cache.get("timestamp") or 0) < CACHE_SECONDS:
        models = cache["models"]
        if pid == "devin":
            models = _devin_order(list(models))  # the learned default can change within a day
        return {"id": pid, "label": label, "models": mark_refused(pid, models, load)}
    note = ""
    try:
        r = run([binary, *argv], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        try:
            models = parse(r.stdout or "", load, save)
        except TypeError:
            models = parse(r.stdout or "")
        if not models:
            tail = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-1:]
            note = tail[0] if tail else "no models listed"
    except Exception as e:
        models, note = [], str(e)
    if models:
        save(cache_name, {"timestamp": time.time(), "models": models})
    out = {"id": pid, "label": label, "models": mark_refused(pid, models, load)}
    if note:
        out["note"] = note
    return out



_REFUSAL = re.compile(r"upgrade to|not available (?:on|for) your plan|requires? (?:a )?(?:pro|paid)|not supported when using", re.I)


def note_refusal(pid: str, argv: list, detail: str, load: Callable[[str], Any], save: Callable[[str, Any], None]) -> str:
    """Remember a model the account's plan refused (learned, since no CLI lists plan gates)."""
    if not _REFUSAL.search(str(detail or "")):
        return ""
    argv = [str(a) for a in (argv or [])]
    model = ""
    for i, a in enumerate(argv[:-1]):
        if a in ("--model", "-m"):
            model = argv[i + 1]
    if not model:
        return ""
    data = load(f"{pid}_refused_models.json")
    ids = list((data or {}).get("ids") or []) if isinstance(data, dict) else []
    if model not in ids:
        save(f"{pid}_refused_models.json", {"ids": ids + [model], "timestamp": time.time()})
    return model


def mark_refused(pid: str, models: list, load: Callable[[str], Any]) -> list:
    """Flag the efforts / models this account was refused before, so the picker says so."""
    try:
        data = load(f"{pid}_refused_models.json")
    except Exception:
        data = None
    ids = set((data or {}).get("ids") or []) if isinstance(data, dict) else set()
    if not ids:
        return models
    note = "Your plan refused this last time"
    for m in models:
        if m.get("id") in ids and not m.get("variants"):
            m["hint"], m["refused"] = note, True
        for eff, cid in (m.get("variants") or {}).items():
            if cid in ids:
                m.setdefault("effort_hints", {})[eff] = note
                m["refused_efforts"] = sorted(set(m.get("refused_efforts") or []) | {eff})
    return models


def cached_models(pid: str, load: Callable[[str], Any]) -> list:
    """The last good list for *pid* (any age), for resolving a pick at launch time."""
    try:
        cache = load(f"{pid}_cli_models_v5.json")
    except Exception:
        return []
    return list(cache.get("models") or []) if isinstance(cache, dict) else []


__all__ = ["SPECS", "entry", "note_refusal", "mark_refused", "collapse_families", "resolve_variant", "cached_models", "parse_devin", "parse_cursor", "parse_codex", "devin_last_used"]
