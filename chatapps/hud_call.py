"""Run the HUD's own route handlers in-process for the chat-app backend.

A chat app must do exactly what a HUD thread does, so the backend does not
re-implement chat send, new chat, spawn or manifest reads: it calls the same
route functions with a stand-in request object and captures the JSON they
send. The stand-in is the station owner (full scope, no paired device),
matching the owner-only /api/chatapps/mcp route.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Tuple


class _Headers(dict):
    def get(self, key: str, default: Any = None) -> Any:  # case-insensitive like http.client
        for k, v in self.items():
            if k.lower() == str(key).lower():
                return v
        return default


class RouteCall:
    """Minimal stand-in for SubwayHUDHandler: captures send_json / _deny."""

    def __init__(self, path: str, headers: Dict[str, str] | None = None) -> None:
        self.path = path
        self.command = "POST"
        self.headers = _Headers(headers or {})
        self._scope = "full"
        self._device_id = ""
        self._audited = True  # the outer /api/chatapps/mcp request is the audited one
        self.status: int = 0
        self.body: Any = None

    def send_json(self, body: Any, status: int = 200, *_a: Any, **_k: Any) -> None:
        if not self.status:
            self.status, self.body = int(status), body

    def _deny(self, status: int, message: str) -> None:
        if not self.status:
            self.status, self.body = int(status), {"error": str(message)}


def _run(fn: Callable[..., Any], path: str, *args: Any, headers: Dict[str, str] | None = None) -> Tuple[int, Any]:
    call = RouteCall(path, headers)
    handled = fn(call, path, *args)
    if handled is False and not call.status:
        return 404, {"error": f"no route for {path}"}
    return (call.status or 200), call.body


def post_chat(path: str, payload: Dict[str, Any], idempotency_key: str = "") -> Tuple[int, Any]:
    """POST /api/chat or /api/chat/new through the HUD's chat routes."""
    from hud_server.routes.chat_routes import handle_post_chat_routes
    headers = {"X-Idempotency-Key": idempotency_key} if idempotency_key else None
    return _run(handle_post_chat_routes, path, payload, headers=headers)


def post_worker(path: str, payload: Dict[str, Any]) -> Tuple[int, Any]:
    """POST /api/spawn, /api/answer_permission, ... through the HUD's worker routes."""
    from hud_server.routes.worker_routes import handle_post_worker_routes
    return _run(handle_post_worker_routes, path, payload)


def get_manifest(query: Dict[str, List[str]]) -> Tuple[int, Any]:
    """GET /api/manifest?thread=... (the HUD chat view's message source)."""
    from hud_server.routes.manifest_routes import handle_get_manifest
    call = RouteCall("/api/manifest")
    call.command = "GET"
    handle_get_manifest(call, query)
    return (call.status or 200), call.body


def chats(limit: int) -> Dict[str, Any]:
    """The payload GET /api/chats?limit=N returns."""
    from hud_server.routes import threads_routes
    return threads_routes._build_threads_payload("/api/chats", "all", "", False, "", False, int(limit))
