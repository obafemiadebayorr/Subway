"""Provider-neutral, least-privilege MCP contract for in-app chat clients."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Protocol

MAX_RESULT_BYTES = 16 * 1024
MAX_MESSAGE_CHARS = 10_000
MAX_PROMPT_CHARS = 12_000
MAX_SUMMARY_CHARS = 6_000
MAX_REQUEST_KEY_CHARS = 128
PROTOCOL_VERSION = "2025-03-26"


class ChatAppPrincipal(Protocol):
    provider: str
    subject: str


class ChatAppBackend(Protocol):
    """Backend methods must enforce the principal's station/thread membership."""

    def authorize(
        self, principal: ChatAppPrincipal, operation: str, station_id: Optional[str] = None,
        thread_id: Optional[str] = None, task_id: Optional[str] = None,
    ) -> None: ...

    def list_stations(self, principal: ChatAppPrincipal) -> Any: ...

    def list_threads(self, principal: ChatAppPrincipal, station_id: str, limit: int) -> Any: ...

    def read_thread_summary(
        self, principal: ChatAppPrincipal, station_id: str, thread_id: str, max_chars: int,
    ) -> Any: ...

    def send_thread_message(
        self, principal: ChatAppPrincipal, station_id: str, thread_id: str,
        message: str, request_key: str,
    ) -> Any: ...

    def start_task(
        self, principal: ChatAppPrincipal, station_id: str, thread_id: str,
        prompt: str, request_key: str,
    ) -> Any: ...

    def get_task_status(
        self, principal: ChatAppPrincipal, station_id: str, task_id: str,
    ) -> Any: ...

    def create_thread(
        self, principal: ChatAppPrincipal, station_id: str, provider: str,
        message: str, request_key: str,
        model: Optional[str] = None, project: Optional[str] = None,
    ) -> Any: ...

    def read_thread_messages(
        self, principal: ChatAppPrincipal, station_id: str, thread_id: str,
        limit: int, before: Optional[str] = None,
    ) -> Any: ...

    def stop_thread(
        self, principal: ChatAppPrincipal, station_id: str, thread_id: str,
        request_key: str,
    ) -> Any: ...

    def list_approvals(self, principal: ChatAppPrincipal, station_id: str) -> Any: ...

    def answer_approval(
        self, principal: ChatAppPrincipal, station_id: str, approval_id: str,
        decision: str, request_key: str,
    ) -> Any: ...

    def list_providers(self, principal: ChatAppPrincipal, station_id: str) -> Any: ...


TOOLS: List[Dict[str, Any]] = [
    {
        "name": "list_stations",
        "description": "List Subway stations available to the authenticated user. Use this before selecting a station; it does not reveal other users' stations.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "list_threads",
        "description": "List recent threads the authenticated user may access on one Subway station. Use an explicit station_id from list_stations.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "station_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
            },
            "required": ["station_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_thread_summary",
        "description": "Read a bounded summary and current status for an authorized thread. Returns no raw transcript or tool-call history.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "station_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "thread_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "max_chars": {"type": "integer", "minimum": 100, "maximum": MAX_SUMMARY_CHARS, "default": 2000},
            },
            "required": ["station_id", "thread_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "send_thread_message",
        "description": "Send a user-attributed message to an authorized Subway thread. This is a mutating action; use an idempotency key and do not send without the user's request.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "station_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "thread_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "message": {"type": "string", "minLength": 1, "maxLength": MAX_MESSAGE_CHARS},
                "request_key": {"type": "string", "minLength": 1, "maxLength": MAX_REQUEST_KEY_CHARS},
            },
            "required": ["station_id", "thread_id", "message", "request_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "start_task",
        "description": "Queue work on an authorized Subway station and thread. Returns promptly with a task ID; use get_task_status instead of waiting for a long-running call. This is a mutating action.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "station_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "thread_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "prompt": {"type": "string", "minLength": 1, "maxLength": MAX_PROMPT_CHARS},
                "request_key": {"type": "string", "minLength": 1, "maxLength": MAX_REQUEST_KEY_CHARS},
            },
            "required": ["station_id", "thread_id", "prompt", "request_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_task_status",
        "description": "Get the concise status and report for a task the authenticated user may access. Does not return worker transcripts or tool-call logs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "station_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "task_id": {"type": "string", "minLength": 1, "maxLength": 200},
            },
            "required": ["station_id", "task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "create_thread",
        "description": "Create a new thread on an authorized Subway station with an initial user-attributed message. This is a mutating action; use an idempotency key and do not create without the user's request.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "station_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "provider": {"type": "string", "minLength": 1, "maxLength": 80},
                "message": {"type": "string", "minLength": 1, "maxLength": MAX_MESSAGE_CHARS},
                "request_key": {"type": "string", "minLength": 1, "maxLength": MAX_REQUEST_KEY_CHARS},
                "model": {"type": "string", "minLength": 1, "maxLength": 100},
                "project": {"type": "string", "minLength": 1, "maxLength": 500},
            },
            "required": ["station_id", "provider", "message", "request_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_thread_messages",
        "description": "Read recent messages from an authorized Subway thread with optional pagination cursor. Long messages are bounded and oldest messages may be omitted to stay within the result size limit.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "station_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "thread_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "before": {"type": "string", "minLength": 1, "maxLength": 200},
            },
            "required": ["station_id", "thread_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "stop_thread",
        "description": "Stop active work on an authorized Subway thread. This is a mutating action; use an idempotency key and do not stop without the user's request.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "station_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "thread_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "request_key": {"type": "string", "minLength": 1, "maxLength": MAX_REQUEST_KEY_CHARS},
            },
            "required": ["station_id", "thread_id", "request_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_approvals",
        "description": "List pending approval requests on an authorized Subway station. Returns at most 50 concise approval summaries.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "station_id": {"type": "string", "minLength": 1, "maxLength": 200},
            },
            "required": ["station_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "answer_approval",
        "description": "Record the user's own answer (allow or deny) to a pending approval request on an authorized Subway station. This is a mutating action and must only be called when the user explicitly chose the decision.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "station_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "approval_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "decision": {"type": "string", "enum": ["allow", "deny"]},
                "request_key": {"type": "string", "minLength": 1, "maxLength": MAX_REQUEST_KEY_CHARS},
            },
            "required": ["station_id", "approval_id", "decision", "request_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_providers",
        "description": "List AI providers and models available on an authorized Subway station.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "station_id": {"type": "string", "minLength": 1, "maxLength": 200},
            },
            "required": ["station_id"],
            "additionalProperties": False,
        },
    },
]

_TOOL_BY_NAME = {tool["name"]: tool for tool in TOOLS}


def _text_arg(args: Dict[str, Any], name: str, maximum: int, required: bool = True) -> str:
    value = args.get(name)
    if not isinstance(value, str):
        if not required and value is None:
            return ""
        raise ValueError(f"{name} must be a string")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{name} is required")
    if len(value) > maximum:
        raise ValueError(f"{name} exceeds {maximum} characters")
    return value


def _int_arg(args: Dict[str, Any], name: str, default: int, minimum: int, maximum: int) -> int:
    value = args.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    return value


def _validate_principal(principal: Optional[ChatAppPrincipal]) -> ChatAppPrincipal:
    if not principal or not str(getattr(principal, "provider", "")).strip() or not str(
        getattr(principal, "subject", "")
    ).strip():
        raise PermissionError("An authenticated chat-app identity is required")
    return principal


def _tool_result(value: Any) -> Dict[str, Any]:
    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(serialized.encode("utf-8")) > MAX_RESULT_BYTES:
        raise ValueError("Subway response exceeds the chat-app result limit")
    return {
        "structuredContent": value,
        "content": [{"type": "text", "text": serialized}],
    }


def _record(value: Any, label: str, fields: Dict[str, int]) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} response must be an object")
    result: Dict[str, Any] = {}
    for field, maximum in fields.items():
        if field not in value:
            continue
        item = value[field]
        if item is not None and (not isinstance(item, str) or len(item) > maximum):
            raise ValueError(f"{label}.{field} has an invalid value")
        if item is not None:
            result[field] = item.strip()
    return result


def _thread_record(value: Any) -> Dict[str, Any]:
    row = _record(value, "thread", {
        "thread_id": 200, "title": 300, "provider": 80,
        "updated_at": 80, "status": 80,
    })
    if "thread_id" not in row:
        raise ValueError("thread response must include thread_id")
    return row


def _clean_result(name: str, value: Any, summary_limit: int = 2000) -> Any:
    if name == "list_stations":
        rows = value.get("stations") if isinstance(value, dict) else value
        if not isinstance(rows, list) or len(rows) > 50:
            raise ValueError("station list response must contain at most 50 stations")
        stations = []
        for row in rows:
            clean = _record(row, "station", {"station_id": 200, "name": 200, "route": 40})
            if "station_id" not in clean:
                raise ValueError("station response must include station_id")
            if isinstance(row, dict) and "online" in row:
                if not isinstance(row["online"], bool):
                    raise ValueError("station.online has an invalid value")
                clean["online"] = row["online"]
            stations.append(clean)
        return {"stations": stations}
    if name == "list_threads":
        rows = value.get("threads") if isinstance(value, dict) else value
        if not isinstance(rows, list) or len(rows) > 50:
            raise ValueError("thread list response must contain at most 50 threads")
        return {"threads": [
            _thread_record(row)
            for row in rows
        ]}
    if name == "read_thread_summary":
        row = _record(value, "summary", {"summary": summary_limit, "status": 80})
        if "summary" not in row:
            raise ValueError("summary response must include a summary")
        return row
    if name in ("send_thread_message", "start_task"):
        row = _record(value, name, {"request_id": 200, "task_id": 200, "status": 80})
        if not isinstance(value, dict) or not isinstance(value.get("accepted"), bool):
            raise ValueError(f"{name} response must include accepted")
        return {"accepted": value["accepted"], **row}
    if name == "create_thread":
        row = _record(value, name, {"thread_id": 200, "request_id": 200, "status": 80})
        if not isinstance(value, dict) or not isinstance(value.get("accepted"), bool):
            raise ValueError("create_thread response must include accepted")
        return {"accepted": value["accepted"], **row}
    if name == "read_thread_messages":
        if isinstance(value, dict):
            rows = value.get("messages")
            next_before = value.get("next_before")
        elif isinstance(value, list):
            rows = value
            next_before = None
        else:
            raise ValueError("messages response must be an object or list")
        if not isinstance(rows, list) or len(rows) > 50:
            raise ValueError("messages response must contain at most 50 messages")
        if next_before is not None:
            if not isinstance(next_before, str) or len(next_before) > 200:
                raise ValueError("messages.next_before has an invalid value")
            next_before = next_before.strip() or None
        messages = []
        for row in rows:
            clean = _record(row, "message", {
                "message_id": 200, "role": 20, "ts": 80, "provider": 80,
            })
            if clean.get("role") not in ("user", "assistant", "system"):
                raise ValueError("message.role must be one of user, assistant, system")
            if "text" in row and row["text"] is not None:
                if not isinstance(row["text"], str):
                    raise ValueError("message.text has an invalid value")
                clean["text"] = row["text"].strip()[:4000]
            messages.append(clean)
        result: Dict[str, Any] = {"messages": messages, "next_before": next_before}
        while messages and len(
            json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ) > MAX_RESULT_BYTES:
            messages.pop(0)
        return result
    if name in ("stop_thread", "answer_approval"):
        row = _record(value, name, {"status": 80})
        if not isinstance(value, dict) or not isinstance(value.get("accepted"), bool):
            raise ValueError(f"{name} response must include accepted")
        return {"accepted": value["accepted"], **row}
    if name == "list_approvals":
        rows = value.get("approvals") if isinstance(value, dict) else value
        if not isinstance(rows, list) or len(rows) > 50:
            raise ValueError("approval list response must contain at most 50 approvals")
        approvals = []
        for row in rows:
            clean = _record(row, "approval", {
                "approval_id": 200, "thread_id": 200, "worker_id": 200,
                "tool": 200, "summary": 500, "created_at": 80,
            })
            if "approval_id" not in clean:
                raise ValueError("approval response must include approval_id")
            approvals.append(clean)
        return {"approvals": approvals}
    if name == "list_providers":
        rows = value.get("providers") if isinstance(value, dict) else value
        if not isinstance(rows, list) or len(rows) > 30:
            raise ValueError("provider list response must contain at most 30 providers")
        providers = []
        for row in rows:
            clean = _record(row, "provider", {"provider": 80})
            if "provider" not in clean:
                raise ValueError("provider response must include provider")
            models_raw = row.get("models") if isinstance(row, dict) else None
            if models_raw is None:
                models: List[str] = []
            else:
                if not isinstance(models_raw, list) or len(models_raw) > 50:
                    raise ValueError("provider.models must contain at most 50 models")
                models = []
                for model in models_raw:
                    if not isinstance(model, str) or len(model) > 100:
                        raise ValueError("provider.models has an invalid value")
                    models.append(model.strip())
            clean["models"] = models
            if not isinstance(row, dict) or not isinstance(row.get("available"), bool):
                raise ValueError("provider response must include available")
            clean["available"] = row["available"]
            providers.append(clean)
        return {"providers": providers}
    row = _record(value, "task_status", {
        "task_id": 200, "status": 80, "summary": summary_limit,
    })
    if isinstance(value, dict) and isinstance(value.get("needs_approval"), bool):
        row["needs_approval"] = value["needs_approval"]
    if "task_id" not in row or "status" not in row:
        raise ValueError("task status response must include task_id and status")
    return row


def list_tools() -> List[Dict[str, Any]]:
    return [dict(tool) for tool in TOOLS]


def call_tool(
    backend: ChatAppBackend,
    principal: Optional[ChatAppPrincipal],
    name: str,
    arguments: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Authorize and dispatch one bounded in-app operation.

    Authentication is deliberately injected by a trusted host adapter. The
    backend remains responsible for checking access to the selected object.
    """
    principal = _validate_principal(principal)
    if name not in _TOOL_BY_NAME:
        raise ValueError(f"Unknown chat-app tool: {name}")
    args = {} if arguments is None else arguments
    if not isinstance(args, dict):
        raise ValueError("tool arguments must be an object")
    allowed = set(_TOOL_BY_NAME[name]["inputSchema"]["properties"])
    extra = set(args) - allowed
    if extra:
        raise ValueError(f"unexpected argument(s): {', '.join(sorted(extra))}")

    station_id = _text_arg(args, "station_id", 200, required=name != "list_stations")
    thread_id = _text_arg(args, "thread_id", 200, required=name in {
        "read_thread_summary", "send_thread_message", "start_task",
        "read_thread_messages", "stop_thread",
    })
    task_id = _text_arg(args, "task_id", 200, required=name == "get_task_status")
    decision = None
    if name == "answer_approval":
        decision = args.get("decision")
        if not isinstance(decision, str) or decision not in ("allow", "deny"):
            raise ValueError("decision must be 'allow' or 'deny'")
    backend.authorize(principal, name, station_id or None, thread_id or None, task_id or None)

    if name == "list_stations":
        value = backend.list_stations(principal)
    elif name == "list_threads":
        value = backend.list_threads(
            principal, station_id, _int_arg(args, "limit", 20, 1, 50)
        )
    elif name == "read_thread_summary":
        max_chars = _int_arg(args, "max_chars", 2000, 100, MAX_SUMMARY_CHARS)
        value = backend.read_thread_summary(
            principal, station_id, thread_id, max_chars,
        )
        return _tool_result(_clean_result(name, value, max_chars))
    elif name == "send_thread_message":
        value = backend.send_thread_message(
            principal, station_id, thread_id,
            _text_arg(args, "message", MAX_MESSAGE_CHARS),
            _text_arg(args, "request_key", MAX_REQUEST_KEY_CHARS),
        )
    elif name == "start_task":
        value = backend.start_task(
            principal, station_id, thread_id,
            _text_arg(args, "prompt", MAX_PROMPT_CHARS),
            _text_arg(args, "request_key", MAX_REQUEST_KEY_CHARS),
        )
    elif name == "create_thread":
        value = backend.create_thread(
            principal, station_id,
            _text_arg(args, "provider", 80),
            _text_arg(args, "message", MAX_MESSAGE_CHARS),
            _text_arg(args, "request_key", MAX_REQUEST_KEY_CHARS),
            model=_text_arg(args, "model", 100, required=False) or None,
            project=_text_arg(args, "project", 500, required=False) or None,
        )
    elif name == "read_thread_messages":
        value = backend.read_thread_messages(
            principal, station_id, thread_id,
            _int_arg(args, "limit", 20, 1, 50),
            _text_arg(args, "before", 200, required=False) or None,
        )
    elif name == "stop_thread":
        value = backend.stop_thread(
            principal, station_id, thread_id,
            _text_arg(args, "request_key", MAX_REQUEST_KEY_CHARS),
        )
    elif name == "list_approvals":
        value = backend.list_approvals(principal, station_id)
    elif name == "answer_approval":
        value = backend.answer_approval(
            principal, station_id,
            _text_arg(args, "approval_id", 200),
            decision,
            _text_arg(args, "request_key", MAX_REQUEST_KEY_CHARS),
        )
    elif name == "list_providers":
        value = backend.list_providers(principal, station_id)
    else:
        value = backend.get_task_status(principal, station_id, task_id)
    return _tool_result(_clean_result(name, value))


def handle_jsonrpc(
    backend: ChatAppBackend,
    principal: Optional[ChatAppPrincipal],
    request: Any,
) -> Optional[Dict[str, Any]]:
    """Handle the MCP JSON-RPC methods needed by a stateless host adapter."""
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return {
            "jsonrpc": "2.0",
            "id": request.get("id") if isinstance(request, dict) else None,
            "error": {"code": -32600, "message": "Invalid JSON-RPC request"},
        }

    method = request.get("method")
    request_id = request.get("id")
    if request_id is None:
        if method in ("notifications/initialized", "notifications/cancelled"):
            return None
        return None
    if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid JSON-RPC request id"},
        }

    params = request.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32602, "message": "params must be an object"},
        }
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "subway-chat-app", "version": "0.1.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": list_tools()}}
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": "tools/call requires a tool name"},
            }
        try:
            result = call_tool(backend, principal, name, params.get("arguments"))
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except (PermissionError, ValueError) as exc:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": str(exc)[:500]}],
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }
