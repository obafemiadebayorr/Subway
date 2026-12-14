"""Antigravity PreInvocation hook: deliver queued Subway messages to a running worker.

agy --print has no stdin channel, so the progress guard's "make your edit now" lines
used to land only in the worker log. This hook runs before every model call, takes the
worker's queue (worker_supervision/nudges.py) and injects it as a system message.
Outside a Subway worker it prints {} and does nothing. Never fails the turn."""
import importlib.util
import json
import os
import sys

_NUDGES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "worker_supervision", "nudges.py")


def _load_nudges():
    # Load the file alone: importing the worker_supervision package pulls in the whole server.
    spec = importlib.util.spec_from_file_location("subway_nudges", _NUDGES)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    out = {}
    try:
        nudges = _load_nudges()
        wid = nudges.worker_for(str(payload.get("conversationId") or ""))
        texts = nudges.take(wid) if wid else []
        if texts:
            msg = "[SUBWAY SUPERVISOR] " + "\n".join(texts)
            out = {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}
    except Exception:
        out = {}
    sys.stdout.write(json.dumps(out))


if __name__ == "__main__":
    main()
