"""Small, deterministic-first decision adapters for worker supervision."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Mapping
from urllib.request import Request, urlopen

DecisionAdapter = Callable[[str, dict[str, Any], list[str]], Any]
ADAPTERS: dict[str, DecisionAdapter] = {}
_LOG_LOCK = threading.Lock()
_HTTP_TIMEOUT_SEC = 3.0
_MAX_RESPONSE_BYTES = 64 * 1024


class AdapterUnavailable(RuntimeError):
    """Raised when an adapter is configured but its credential or backend is absent."""


def register_adapter(name: str, adapter: DecisionAdapter) -> None:
    key = str(name or "").strip().lower()
    if not key or not callable(adapter):
        raise ValueError("adapter registration requires a name and callable")
    ADAPTERS[key] = adapter


def _subway_dir() -> Path:
    configured = os.environ.get("SUBWAY_DIR")
    if configured:
        return Path(configured)
    try:
        import server as _s
        configured = getattr(_s, "SUBWAY_DIR", None)
    except Exception:
        configured = None
    return Path(configured) if configured else Path.home() / ".subway"


def _config() -> dict[str, Any]:
    try:
        with (_subway_dir() / "config.json").open(encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _api_key(env_name: str, profile_id: str) -> str | None:
    value = (os.environ.get(env_name) or "").strip()
    if value:
        return value
    try:
        from providers import profiles
        value = profiles.resolve_api_key(profile_id, subway_dir=_subway_dir())
    except Exception:
        return None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _request_json(url: str, payload: dict[str, Any], headers: dict[str, str]) -> Any:
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with urlopen(request, timeout=_HTTP_TIMEOUT_SEC) as response:
        raw = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ValueError("decision response exceeded size limit")
    return json.loads(raw.decode("utf-8"))


def _decision_prompt(question: str, context: dict[str, Any], options: list[str]) -> str:
    context_json = json.dumps(context, ensure_ascii=False, separators=(",", ":"), default=str)
    encoded = context_json.encode("utf-8")
    if len(encoded) > 2048:
        context_json = encoded[:2048].decode("utf-8", errors="ignore")
    return (
        "Choose exactly one supplied option. Return only a JSON object with exactly "
        'the keys "choice" and "confidence"; confidence must be a number from 0 to 1. '
        "Do not return markdown or other text.\n"
        + json.dumps(
            {"question": question, "context": context_json, "options": options},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )


def _local_adapter(question: str, context: dict[str, Any], options: list[str]) -> Any:
    try:
        from worker_supervision import thread_digest
        llm_fn = thread_digest.get_sidecar()._llm_fn
    except Exception as exc:
        raise AdapterUnavailable("tier1 digest model is unavailable") from exc
    if not callable(llm_fn):
        raise AdapterUnavailable("tier1 digest model is unavailable")
    response = llm_fn(_decision_prompt(question, context, options))
    if not isinstance(response, str):
        raise ValueError("invalid local decision response")
    return json.loads(response)


def _gemini_adapter(question: str, context: dict[str, Any], options: list[str]) -> Any:
    key = _api_key("GEMINI_API_KEY", "gemini_decision")
    if not key:
        raise AdapterUnavailable("decision credential is unavailable")
    prompt = _decision_prompt(question, context, options)
    response = _request_json(
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent",
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0,
                "maxOutputTokens": 128,
                "responseMimeType": "application/json",
            },
        },
        {"x-goog-api-key": key},
    )
    text = response["candidates"][0]["content"]["parts"][0]["text"]
    if not isinstance(text, str):
        raise ValueError("invalid decision response")
    return json.loads(text)


def _jev_adapter(question: str, context: dict[str, Any], options: list[str]) -> Any:
    key = _api_key("JEV_API_KEY", "jev")
    if not key:
        raise AdapterUnavailable("decision credential is unavailable")
    response = _request_json(
        "https://api.typesafe.ai/v1/systemone",
        {
            "model": "jev-latest",
            "state": context,
            "questions": {
                "decision": {
                    "type": "choice",
                    "instructions": question,
                    "criteria": {option: None for option in options},
                },
            },
        },
        {"Authorization": f"Bearer {key}"},
    )
    answer = response["answers"]["decision"]
    if not isinstance(answer, Mapping):
        raise ValueError("invalid decision response")
    return {"choice": answer.get("choice"), "confidence": answer.get("confidence")}


register_adapter("local", _local_adapter)
register_adapter("gemini_decision", _gemini_adapter)
register_adapter("jev", _jev_adapter)


def _parse_answer(answer: Any, options: list[str]) -> tuple[str, float]:
    if not isinstance(answer, Mapping) or set(answer) != {"choice", "confidence"}:
        raise ValueError("invalid decision response shape")
    choice = answer["choice"]
    confidence = answer["confidence"]
    if not isinstance(choice, str) or choice not in options:
        raise ValueError("decision choice is not an allowed option")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError("decision confidence is not numeric")
    score = float(confidence)
    if not math.isfinite(score) or not 0 <= score <= 1:
        raise ValueError("decision confidence is out of range")
    return choice, score


def _log_decision(question: str, result: dict[str, Any]) -> None:
    record = {
        "question": question,
        "choice": result["choice"],
        "confidence": result["confidence"],
        "source": result["source"],
        "latency": result["latency_ms"],
    }
    line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    path = _subway_dir() / "decisions.jsonl"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _LOG_LOCK:
            descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            try:
                os.write(descriptor, line)
            finally:
                os.close(descriptor)
    except OSError:
        pass


def decide(
    question: str,
    context: dict,
    options: list[str],
    *,
    default: str,
) -> dict[str, Any]:
    """Choose an option without ever raising; deterministic defaults win on errors."""
    started = time.monotonic()
    selected = default
    confidence = 1.0
    source = "rules"
    try:
        if not isinstance(question, str):
            raise TypeError("question must be a string")
        if not isinstance(options, list) or not all(isinstance(item, str) for item in options):
            raise TypeError("options must be a list of strings")
        if not isinstance(context, dict):
            raise TypeError("context must be a dict")
        if default not in options:
            raise ValueError("default must be one of the options")
        if context.get("ambiguous") is True:
            cfg = _config()
            backend = str(cfg.get("decision_backend") or "none").strip().lower()
            adapter = ADAPTERS.get(backend) if backend not in ("", "none") else None
            if adapter is not None:
                answer = adapter(question, context, options)
                candidate, score = _parse_answer(answer, options)
                minimum = cfg.get("decision_min_confidence", 0.7)
                if isinstance(minimum, bool) or not isinstance(minimum, (int, float)):
                    minimum = 0.7
                minimum = float(minimum)
                if not math.isfinite(minimum) or not 0 <= minimum <= 1:
                    minimum = 0.7
                confidence = score
                if score >= minimum:
                    selected = candidate
                    source = backend
    except Exception:
        selected = default
        confidence = 0.0
        source = "rules"

    latency_ms = max(0, round((time.monotonic() - started) * 1000))
    result = {
        "choice": selected,
        "confidence": confidence,
        "source": source,
        "latency_ms": latency_ms,
    }
    try:
        _log_decision(question if isinstance(question, str) else "", result)
    except Exception:
        pass
    return result
