"""Run an Apple on-device prompt and append session lines for the Manifest apple reader."""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path

# Run as a script (python apple/session.py) the repo root is not on sys.path; the
# package imports below (network, ...) need it.
_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def _log_dir() -> Path:
    return Path(os.environ.get("APPLE_LLM_HOME") or Path.home()) / ".apple_llm"


def _append(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def run_session(sid: str, text: str, run_fn=None) -> dict:
    if run_fn is None:
        from network import device_models as device_models
        run_fn = device_models._run
    out, err, rc = run_fn(text)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    # One line per exchange, the shape the Manifest apple reader maps to user + assistant.
    record = {
        "id": uuid.uuid4().hex,
        "session_id": sid,
        "ts": ts,
        "cwd": os.getcwd(),
        "prompt": text,
        "reply": out if rc == 0 else None,
        "error": (err or out or f"exit {rc}") if rc != 0 else None,
    }
    path = _log_dir() / f"{sid}.jsonl"
    _append(path, record)
    return {"path": str(path), "record": record}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2:
        print("Usage: python -m apple_session <sid> <text>", file=sys.stderr)
        return 2
    sid = args[0]
    text = args[1]
    run_session(sid, text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
