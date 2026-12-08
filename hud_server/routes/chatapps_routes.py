"""POST /api/chatapps/mcp: local-only MCP endpoint for the in-app chat contract.

Step 2 of plan/in-app-chat-platforms.md. Only the station owner's HUD token may
call it: paired devices (phones, tunnel clients) are refused, and peers have
their own /api/peer/* routes, so nothing outside this machine reaches it yet.
Account linking and the remote gateway come later.
"""
from __future__ import annotations

from typing import Any, Optional

PATH = "/api/chatapps/mcp"


def _backend() -> Any:
    from chatapps.station_backend import LocalStationBackend
    return LocalStationBackend()


def handle_post_chatapps_routes(self, path, payload, backend: Optional[Any] = None) -> bool:
    """Answer the chat-app MCP route; return True if this request was handled here."""
    if path != PATH:
        return False
    if getattr(self, "_device_id", ""):
        self._deny(403, "the chat-app endpoint is for the station owner only")
        return True
    from chatapps import mcp_contract
    from chatapps.station_backend import LOCAL_PRINCIPAL
    try:
        reply = mcp_contract.handle_jsonrpc(backend or _backend(), LOCAL_PRINCIPAL, payload)
    except Exception as exc:  # the contract already maps tool errors; this is a backend fault
        reply = {"jsonrpc": "2.0", "id": payload.get("id") if isinstance(payload, dict) else None,
                 "error": {"code": -32603, "message": f"internal error: {type(exc).__name__}"}}
    if reply is None:  # a JSON-RPC notification: accepted, nothing to return
        self.send_json({}, status=202)
    else:
        self.send_json(reply, status=200)
    return True
