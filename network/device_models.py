"""On-device model capability probing. Apple via apple_llm/shortcut; stubs elsewhere. Never raises."""
from __future__ import annotations
import json, os, subprocess, sys, time
from typing import Any, Dict, List, Optional

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # repo root (this file lives in network/)
_TTL = 7 * 86400

def _dir():
    d = os.environ.get("SUBWAY_DIR") or os.path.join(os.path.expanduser("~"), ".subway")
    os.makedirs(d, exist_ok=True); return d
def _cache_path(): return os.path.join(_dir(), "network.device_models.json")
def _load():
    try:
        with open(_cache_path(), "r", encoding="utf-8") as f: d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception: return {}
def _save(d):
    try:
        p = _cache_path(); tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f: json.dump(d, f)
        os.replace(tmp, p)
    except Exception: pass
def _build():
    if sys.platform != "darwin": return None
    try:
        r = subprocess.run(["sw_vers","-buildVersion"], capture_output=True, text=True, timeout=5)
        return (r.stdout or "").strip() or None
    except Exception: return None
def _bin():
    for p in (os.environ.get("APPLE_LLM_BIN"), os.path.join(_REPO,"tools","apple_llm","apple_llm")):
        if p and os.path.isfile(p): return p
    return None

def detect() -> Dict[str, Any]:
    try:
        if sys.platform == "darwin":
            if _bin(): return {"provider":"apple","available":True,"reason":"apple_llm binary found","backend":"binary"}
            try:
                r = subprocess.run(["shortcuts","list"], capture_output=True, text=True, timeout=5)
                if "Siri AI Model" in (r.stdout or ""): return {"provider":"apple","available":True,"reason":"Siri AI Model shortcut found","backend":"shortcut"}
            except Exception: pass
            return {"provider":"apple","available":False,"reason":"no Apple on-device model found","backend":None}
        if sys.platform == "win32": return {"provider":None,"available":False,"reason":"Phi Silica (Copilot+ NPU) not wired yet","backend":None}
        return {"provider":None,"available":False,"reason":"no vendor on-device model; use local","backend":None}
    except Exception as e: return {"provider":None,"available":False,"reason":f"detection error: {e}","backend":None}

def _run(prompt: str, timeout: int = 60):
    b = _bin()
    if not b: return "", "no binary", 1
    env = dict(os.environ, APPLE_LLM_NO_LOG="1")
    try:
        r = subprocess.run([b, prompt], capture_output=True, text=True, timeout=timeout, env=env)
        return r.stdout or "", r.stderr or "", r.returncode
    except Exception as e: return "", str(e), 1

def _probe() -> Dict[str, Any]:
    n, maxc = 1500, 1500
    while n <= 64000:
        out, err, _ = _run("x " * (n // 2))
        if "context size" in (out+" "+err).lower(): break
        maxc = n
        if n == 64000: break
        n = min(n * 2, 64000)
    lo, hi = max(1500, maxc // 2), min(64000, max(maxc, 1500) * 2)
    for _ in range(3):
        mid = (lo + hi) // 2
        out, err, _ = _run("x " * (mid // 2))
        if "context size" in (out+" "+err).lower(): hi = mid
        else: lo, maxc = mid, mid
    out, _, _ = _run("Reply with exactly one word: hello")
    one = len((out or "").split()) == 1
    out, _, _ = _run('Reply with only valid JSON: {"a":1}')
    js = "{" in (out or "") and "}" in (out or "")
    t0 = time.time(); _run("x" * 1000); spk = time.time() - t0
    return {"max_input_chars":int(maxc),"secs_per_1k_chars":float(spk),"follows_one_word":bool(one),"follows_json":bool(js),"os_build":_build(),"probed_at":time.time()}

def capabilities(refresh: bool = False) -> Dict[str, Any]:
    try:
        c = _load(); now = time.time(); ob = _build(); cb = c.get("os_build"); ca = c.get("probed_at", 0)
        stale = (not isinstance(ca, (int, float))) or (now - float(ca)) > _TTL
        if not refresh and c and not stale and not (cb is not None and cb != ob) and "max_input_chars" in c: return dict(c)
        caps = _probe(); _save(caps); return dict(caps)
    except Exception:
        return {"max_input_chars":4800,"secs_per_1k_chars":1.0,"follows_one_word":False,"follows_json":False,"os_build":_build(),"probed_at":time.time()}

def chunk(text: str, limit: Optional[int] = None) -> List[str]:
    try:
        maxc = limit if limit is not None else (_load().get("max_input_chars") or 4800)
    except Exception: maxc = limit if limit is not None else 4800
    cap = int(0.8 * (maxc or 4800)) or 4800
    pieces: List[str] = []
    for block in (text or "").split("\n\n"):
        if len(block) <= cap: pieces.append(block); continue
        cur = ""
        for line in block.split("\n"):
            if len(cur) + len(line) + 1 > cap and cur: pieces.append(cur); cur = line
            else: cur = (cur + "\n" + line) if cur else line
        if cur: pieces.append(cur)
    out: List[str] = []
    for p in pieces:
        if len(p) <= cap: out.append(p)
        else: out.extend(p[i:i+cap] for i in range(0, len(p), cap))
    return out

def run(prompt: str) -> str:
    try:
        maxc = (_load().get("max_input_chars") or 4800)
        cap = int(0.8 * maxc) or 4800
        if len(prompt or "") <= cap:
            out, err, _ = _run(prompt); return out.strip() or err.strip()
        chunks = chunk(prompt)
        sums = []
        for c in chunks:
            out, _, _ = _run("Summarize concisely:\n" + c); sums.append(out.strip())
        out, _, _ = _run("Summarize concisely:\n" + "\n".join(sums))
        return out.strip()
    except Exception as e: return f"error: {e}"


def route_prompt(prompt: str, *, fallback_provider: Optional[str] = None) -> Dict[str, Any]:
    try:
        det = detect()
        if not det.get("available"):
            return {
                "ok": False,
                "provider": "apple",
                "available": False,
                "error": det.get("reason") or "Apple on-device model unavailable",
                "route": "fallback" if fallback_provider else "unavailable",
                "fallback_provider": fallback_provider,
            }
        try:
            cached = _load().get("max_input_chars")
            max_input_chars = cached or 4800
        except Exception:
            max_input_chars = 4800
        cap = int(0.8 * max_input_chars) or 4800
        prompt_str = prompt or ""
        if len(prompt_str) <= cap:
            reply = run(prompt_str)
            return {
                "ok": True,
                "provider": "apple",
                "model": "apple-on-device",
                "reply": reply,
                "chunked": False,
                "chunks": 1,
                "max_input_chars": max_input_chars,
                "route": "direct",
            }
        if fallback_provider:
            chunks = chunk(prompt_str, limit=max_input_chars)
            return {
                "ok": True,
                "provider": fallback_provider,
                "route": "fallback",
                "reason": "exceeds_max_input_chars",
                "max_input_chars": max_input_chars,
                "input_chars": len(prompt_str),
                "chunks": len(chunks),
            }
        chunks = chunk(prompt_str, limit=max_input_chars)
        reply = run(prompt_str)
        return {
            "ok": True,
            "provider": "apple",
            "model": "apple-on-device",
            "reply": reply,
            "chunked": True,
            "chunks": len(chunks),
            "max_input_chars": max_input_chars,
            "route": "chunked",
        }
    except Exception as e:
        return {
            "ok": False,
            "provider": "apple",
            "available": False,
            "error": f"route_prompt error: {e}",
            "route": "fallback" if fallback_provider else "unavailable",
            "fallback_provider": fallback_provider,
        }

