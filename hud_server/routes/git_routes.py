"""HTTP wiring for the chat git bar (hud_server/git_bar.py)."""
from hud_server import git_bar

_GET = {"/api/git/info", "/api/git/refs", "/api/project/scripts", "/api/project/script_log"}
_POST = {"/api/git/switch", "/api/git/commit_push", "/api/project/scripts/add",
         "/api/project/scripts/remove", "/api/project/scripts/run"}


def _base():
    import server as _s
    return _s.SUBWAY_DIR


def _answer(handler, fn):
    try:
        handler.send_json(fn())
    except git_bar.GitBarError as e:
        handler.send_json({"error": e.code, "detail": e.detail}, status=e.status)
    return True


def handle_get_git_routes(handler, path, query) -> bool:
    if path not in _GET:
        return False
    if not handler._gate(api=True):
        return True
    q = lambda k, d="": (query.get(k) or [d])[0]
    if path == "/api/git/info":
        return _answer(handler, lambda: git_bar.info(q("dir")))
    if path == "/api/git/refs":
        return _answer(handler, lambda: git_bar.refs(q("dir"), q("q"), int(q("limit", "100") or 100)))
    if path == "/api/project/scripts":
        return _answer(handler, lambda: {"scripts": git_bar.list_scripts(_base(), q("dir"))})
    return _answer(handler, lambda: {"log": git_bar.script_log(_base(), q("run"))})


def handle_post_git_routes(handler, path, payload) -> bool:
    if path not in _POST:
        return False
    if getattr(handler, "_device_id", ""):
        handler._deny(403, "Master station only")
        return True
    p = payload if isinstance(payload, dict) else {}
    d = p.get("dir", "")
    if path == "/api/git/switch":
        return _answer(handler, lambda: git_bar.switch(d, p.get("ref", "")))
    if path == "/api/git/commit_push":
        return _answer(handler, lambda: git_bar.commit_push(d, p.get("message", ""), bool(p.get("push", True))))
    if path == "/api/project/scripts/add":
        return _answer(handler, lambda: {"scripts": git_bar.add_script(_base(), d, p.get("name", ""), p.get("command", ""))})
    if path == "/api/project/scripts/remove":
        return _answer(handler, lambda: {"scripts": git_bar.remove_script(_base(), d, p.get("id", ""))})
    return _answer(handler, lambda: git_bar.run_script(_base(), d, p.get("id", "")))
