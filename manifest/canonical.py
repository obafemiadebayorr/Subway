"""Provider-agnostic canonical block normalization.

Every provider speaks its own dialect: Claude emits ``tool_use`` + ``TodoWrite`` +
``AskUserQuestion`` + ``ExitPlanMode``, Antigravity emits ``ask_question`` +
``update_steps`` + ``update_current_step``, Codex emits ``request_user_input`` +
``update_plan``, OpenCode emits ``todowrite`` + ``question``, and future providers
will emit block types nobody has named yet. ``normalize_block`` maps any inbound
block into ONE canonical schema so renderers and downstream consumers never need
provider-specific switches.

Canonical block types (``CANONICAL_TYPES``)::

    text, thinking, tool_call, tool_result, question, tasks, plan,
    attachment, notice, unknown

Provider-specific tool calls are translated WITHOUT losing ``origin_tool`` /
``provider``: a ``TodoWrite`` tool call becomes ``{"type": "tasks", ...}`` but
still carries ``origin_tool="TodoWrite"`` + ``provider=...``.

Anything unrecognized (or ``type == "unknown"``) is normalized to::

    {"type": "unknown", "raw_type": ..., "title": ..., "text": ...,
     "fields": {...flat key-value...}, "options": [...], "raw": {...original...}}
"""

from __future__ import annotations

import copy
import json
from typing import Any, Mapping

CANONICAL_TYPES = (
    "text",
    "thinking",
    "tool_call",
    "tool_result",
    "question",
    "tasks",
    "plan",
    "attachment",
    "notice",
    "unknown",
)

# --- provider-specific tool names -------------------------------------------------

# Ask-the-user tools across providers -> canonical "question".
#   Claude      AskUserQuestion
#   Antigravity ask_question / ask_user / ask_followup_question / ask_human
#   Codex       request_user_input
#   OpenCode    question
#   generic     ask_question / ask_user / ask_user_question / question ...
QUESTION_TOOLS = frozenset(
    name.lower()
    for name in (
        "AskUserQuestion",
        "ask_question",
        "ask_user",
        "ask_user_question",
        "ask_followup_question",
        "request_user_input",
        "ask_human",
        "question",
        # spelling/casing variants seen in the wild
        "askuserquestion",
        "askuser",
        "ask-followup-question",
        "ask-user-question",
        "ask-question",
        "ask_user_question_tool",
        "prompt_user",
    )
)

# Task / step tools across providers -> canonical "tasks".
#   Claude      TodoWrite
#   Antigravity update_steps / update_current_step
#   Codex       update_todos / update_plan
#   OpenCode    todowrite (= TodoWrite case-folded)
#   generic     todo_write / update_todos / todo ...
TASK_TOOLS = frozenset(
    name.lower()
    for name in (
        "TodoWrite",
        "todo_write",
        "update_todos",
        "update_steps",
        "update_current_step",
        "todo",
        # spelling/casing variants seen in the wild
        "todowrite",
        "todo-write",
        "write_todos",
        "set_todos",
        "update_todo",
        "update_plan",
        "update_tasks",
        "update_task",
        "task_update",
        "todoread",
        "todo_read",
    )
)

# Plan tools across providers -> canonical "plan".
#   Claude      ExitPlanMode
#   Codex       exit_plan_mode
#   generic     create_plan / exit_plan_mode ...
PLAN_TOOLS = frozenset(
    name.lower()
    for name in (
        "ExitPlanMode",
        "create_plan",
        "exit_plan_mode",
        # spelling/casing variants seen in the wild
        "exitplanmode",
        "exit-plan-mode",
        "enterplanmode",
        "enter_plan_mode",
        "createplan",
        "create-plan",
        "submit_plan",
        "propose_plan",
        "plan_mode",
    )
)

# Provider-specific *block type* names that mean "this is a tool call".
TOOL_CALL_TYPES = frozenset(
    {
        "tool_call",
        "tool_use",
        "function_call",
        "function_invocation",
        "tool_invocation",
        "tool",
        "mcp_tool_call",
        "server_tool_use",
        "custom_tool_call",
    }
)

# Semantic kinds for generic tool calls.
TOOL_KINDS = ("edit", "shell", "read", "search", "mcp", "generic")

_EDIT_TOOLS = frozenset(
    {
        "edit",
        "multiedit",
        "multi_edit",
        "multi-edit",
        "write",
        "notebookedit",
        "notebook_edit",
        "apply_patch",
        "applypatch",
        "apply_diff",
        "applydiff",
        "str_replace",
        "str_replace_editor",
        "str_replace_based_edit_tool",
        "replace",
        "replace_in_file",
        "edit_file",
        "edit_file_search_replace",
        "write_file",
        "write_to_file",
        "create_file",
        "new_file",
        "insert",
        "insert_text",
        "append",
        "patch",
        "save",
        "save_file",
        "update_file",
        "rename_file",
        "move_file",
        "delete_file",
        "remove_file",
        "create",
        "overwrite",
    }
)

_SHELL_TOOLS = frozenset(
    {
        "bash",
        "shell",
        "sh",
        "zsh",
        "cmd",
        "powershell",
        "pwsh",
        "exec",
        "execute",
        "exec_command",
        "execute_command",
        "execute_bash",
        "execute_shell",
        "run",
        "run_command",
        "run_shell_command",
        "run_terminal_command",
        "run_bash",
        "shell_exec",
        "shell_command",
        "terminal",
        "console",
        "bash_command",
        "command",
        "subprocess",
    }
)

_READ_TOOLS = frozenset(
    {
        "read",
        "read_file",
        "readfile",
        "readmanyfiles",
        "read_many_files",
        "cat",
        "view",
        "view_file",
        "open",
        "open_file",
        "ls",
        "list",
        "listdir",
        "list_dir",
        "list_directory",
        "list_files",
        "read_directory",
        "get_file",
        "get_file_contents",
        "show",
        "print",
        "fetch_file",
        "read_chunk",
        "read_line",
    }
)

_SEARCH_TOOLS = frozenset(
    {
        "grep",
        "glob",
        "find",
        "search",
        "rg",
        "ripgrep",
        "ag",
        "ack",
        "search_file",
        "search_files",
        "search_code",
        "code_search",
        "find_files",
        "find_in_files",
        "find_text",
        "locate",
        "toolsearch",
        "glob_file_search",
        "file_search",
        "text_search",
        "semantic_search",
        "web_search",
        "websearch",
        "search_web",
        "web_fetch",
        "webfetch",
        "fetch",
        "http_get",
    }
)

_MCP_TOOLS = frozenset(
    {
        "mcp",
        "mcp_tool",
        "mcp_call",
        "mcpcall",
        "call_mcp_tool",
        "callmcptool",
        "mcp_invoke",
        "use_mcp_tool",
        "invoke_mcp_tool",
    }
)

# keys searched, in order, for readable title / text on unknown blocks
_TITLE_KEYS = ("title", "name", "heading", "summary", "label", "header", "subject")
_TEXT_KEYS = (
    "text",
    "body",
    "message",
    "content",
    "description",
    "detail",
    "details",
    "summary",
    "prompt",
    "question",
    "markdown",
    "title",
    "output",
)
_OPTION_KEYS = ("options", "choices", "actions")
_ARGS_KEYS = ("args", "input", "arguments", "params", "parameters", "properties", "tool_input", "toolInput")
_TASK_LIST_KEYS = ("todos", "items", "tasks", "steps", "entries", "list", "plan")
_TOOL_NAME_KEYS = ("tool", "name", "tool_name", "toolName", "tool_name_snake", "function_name", "command_name")
# keys never copied into flat `fields`
_FIELD_SKIP_KEYS = {
    "type",
    "raw_type",
    "raw_kind",
    "raw",
    "raw_json",
    "title",
    "text",
    "body",
    "message",
    "content",
    "description",
    "detail",
    "details",
    "options",
    "choices",
    "actions",
    "fields",
}


# --- semantic primitives (decision / patch / citations / media_preview /
# timeline_marker / delegation) -----------------------------------------------------

SEMANTIC_TYPES = ("decision", "patch", "citations", "media_preview", "timeline_marker", "delegation")

_SEMANTIC_TYPE_ALIASES = {
    "decision": ("decision", "approval", "approval_request", "escalation", "confirmation", "confirm", "permission_request", "dialog", "extension_dialog"),
    "patch": ("patch", "apply_patch", "diff", "snapshot", "code_block_data", "codeblockdata", "diff_history", "diffhistory", "file_edit"),
    "citations": ("citations", "citation", "web_search_result", "references", "symbol_refs", "sources"),
    "media_preview": ("media_preview", "screenshot", "browser_screenshot", "image_generation", "generated_media", "document", "pdf", "media"),
    "timeline_marker": ("timeline_marker", "branch_summary", "label", "model_change", "model_switch", "retry", "step", "step_start", "step_finish", "summary", "config_change", "session_meta"),
    "delegation": ("delegation", "child_thread", "subagent", "sub_agent", "agent", "subagent_start", "spawn_agent"),
}
_SEMANTIC_BY_TYPE = {a: k for k, v in _SEMANTIC_TYPE_ALIASES.items() for a in v}
# tool names unambiguous enough to map without clashing with edit/search tool classes
_SEMANTIC_BY_TOOL = {"notify_user": "decision", "request_approval": "decision", "spawn_agent": "delegation", "task_subagent": "delegation"}


def _first(block: Mapping[str, Any], keys: tuple, default: Any = "") -> Any:
    for k in keys:
        v = block.get(k)
        if v not in (None, "", [], {}):
            return v
    return default


def _normalize_semantic(kind: str, block: Mapping[str, Any], provider: str, raw_type: str) -> dict[str, Any]:
    src = {k: _json_safe(v) for k, v in block.items() if k != "type"}
    out: dict[str, Any] = dict(src)
    out.update({"type": kind, "provider": provider, "origin_tool": str(block.get("origin_tool") or raw_type or "")})
    args = _json_value(_extract_args(block)) if _extract_args(block) else {}
    args = args if isinstance(args, Mapping) else {}
    title = _extract_title(block)
    text = _extract_text(block, title=title)
    if kind == "decision":
        opts = _extract_options(block, args)
        out.update({"title": title, "text": text or _clean_text(_first(args, _TEXT_KEYS, "")), "options": opts,
                    "status": str(block.get("status") or "pending")})
    elif kind == "patch":
        files = block.get("files") or args.get("files")
        norm = []
        if isinstance(files, list):
            for f in files:
                f = f if isinstance(f, Mapping) else {"path": str(f)}
                diff = str(_first(f, ("diff", "patch", "unified_diff"), ""))
                added = f.get("added", f.get("additions"))
                removed = f.get("removed", f.get("deletions"))
                if added is None:
                    added = sum(1 for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
                if removed is None:
                    removed = sum(1 for ln in diff.splitlines() if ln.startswith("-") and not ln.startswith("---"))
                norm.append({"path": str(_first(f, ("path", "file", "filePath", "file_path", "uri"), "")),
                             "added": int(added or 0), "removed": int(removed or 0), "diff": diff})
        else:
            diff = str(_first(block, ("diff", "patch", "input", "content", "text"), "") or _first(args, ("diff", "patch", "input"), ""))
            path = str(_first(block, ("path", "file", "filePath", "file_path"), "") or _first(args, ("path", "file", "file_path", "filePath"), ""))
            norm.append({"path": path, "added": sum(1 for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++")),
                         "removed": sum(1 for ln in diff.splitlines() if ln.startswith("-") and not ln.startswith("---")), "diff": diff})
        out["files"] = norm
    elif kind == "citations":
        raw_items = _first(block, ("items", "citations", "sources", "references", "results"), [])
        raw_items = raw_items if isinstance(raw_items, list) else [raw_items]
        items = []
        for it in raw_items:
            it = it if isinstance(it, Mapping) else {"label": str(it)}
            url = str(_first(it, ("url", "uri", "href", "link"), ""))
            path = str(_first(it, ("path", "file", "filePath"), ""))
            items.append({"label": str(_first(it, ("label", "title", "name", "symbol"), url or path)), "url": url, "path": path,
                          "kind": str(it.get("kind") or ("web" if url else "file" if path else "ref")),
                          "snippet": str(_first(it, ("snippet", "text", "quote", "excerpt"), ""))})
        out["items"] = items
    elif kind == "media_preview":
        url = str(_first(block, ("url", "uri", "src", "href"), "") or _first(args, ("url", "uri"), ""))
        path = str(_first(block, ("path", "file", "file_path"), ""))
        mime = str(_first(block, ("mime", "mime_type", "mediaType", "media_type"), ""))
        mk = str(block.get("media_kind") or "")
        if not mk:
            mk = "image" if mime.startswith("image") or raw_type in ("screenshot", "browser_screenshot", "image_generation") else \
                "video" if mime.startswith("video") else "document" if (mime or raw_type) in ("application/pdf", "document", "pdf") else (mime.split("/")[0] if "/" in mime else "media")
        out.update({"media_kind": mk, "url": url, "path": path, "mime": mime, "caption": str(_first(block, ("caption", "title", "alt", "text"), ""))})
    elif kind == "timeline_marker":
        mk = str(block.get("marker_kind") or raw_type or "marker")
        out.update({"marker_kind": mk, "label": str(_first(block, ("label", "title", "name", "summary"), mk)),
                    "detail": str(_first(block, ("detail", "details", "text", "message", "summary"), ""))})
    elif kind == "delegation":
        out.update({"target_id": str(_first(block, ("target_id", "thread_id", "child_id", "session_id", "sessionID", "id", "agent_id"), "") or _first(args, ("target_id", "thread_id", "session_id"), "")),
                    "role": str(_first(block, ("role", "agent", "agent_type", "subagent_type"), "") or _first(args, ("agent", "subagent_type", "role"), "")),
                    "status": str(block.get("status") or "running"),
                    "title": title or str(_first(args, ("description", "title", "prompt"), ""))})
    return out


# --- small helpers ----------------------------------------------------------------


def _json_value(value: Any) -> Any:
    """Parse JSON strings (providers ship args/options as JSON strings); pass through."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped[0] in "[{":
            try:
                return json.loads(stripped)
            except (ValueError, TypeError):
                return value
    return value


def _json_safe(value: Any) -> Any:
    """Deep-copy into JSON-safe primitives; never raise on weird payloads."""
    try:
        json.dumps(value)
        return copy.deepcopy(value)
    except (TypeError, ValueError):
        if isinstance(value, Mapping):
            return {str(k): _json_safe(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [_json_safe(v) for v in value]
        return str(value)


def _clean_text(value: Any) -> str:
    """Readable plain text from a scalar / nested content payload."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, Mapping):
        # Claude-style content blocks: {"type":"text","text":...}; Antigravity strings.
        for key in _TEXT_KEYS:
            if key in value:
                out = _clean_text(value.get(key))
                if out:
                    return out
        return ""
    if isinstance(value, (list, tuple)):
        parts = [_clean_text(v) for v in value]
        return "\n".join(p for p in parts if p).strip()
    return str(value).strip()


def _extract_title(block: Mapping[str, Any]) -> str:
    for key in _TITLE_KEYS:
        v = block.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return str(v)
    return ""


def _extract_text(block: Mapping[str, Any], title: str = "") -> str:
    for key in _TEXT_KEYS:
        if key not in block:
            continue
        out = _clean_text(block.get(key))
        if out:
            return out
    if title:
        return title
    return ""


def _norm_tool_name(name: Any) -> str:
    """Fold provider spellings onto one comparison key (lowercase, no trailing colon,
    ``mcp__server__`` prefix unwrapped)."""
    n = str(name or "").strip().rstrip(":").strip()
    if not n:
        return ""
    lower = n.lower()
    # Antigravity wraps MCP calls: call_mcp_tool {ServerName, ToolName, Arguments}
    if lower == "call_mcp_tool":
        return "call_mcp_tool"
    if lower.startswith("mcp__"):
        parts = [p for p in n.split("__") if p]
        if len(parts) >= 3:
            return parts[-1].lower()
    return lower


def _is_mcp(tool_lower: str, block: Mapping[str, Any], origin_tool: str = "") -> bool:
    if tool_lower in _MCP_TOOLS:
        return True
    if tool_lower.startswith("mcp__") or tool_lower.startswith("mcp_"):
        return True
    raw = str(block.get("tool") or block.get("name") or "").strip().lower()
    if raw.startswith("mcp__") or raw.startswith("mcp_"):
        return True
    if origin_tool and origin_tool.strip().lower() in ("mcp", "subway"):
        return True
    if isinstance(block.get("mcp"), Mapping) or block.get("server") or block.get("mcp_server"):
        return True
    return False


def _extract_tool_name(block: Mapping[str, Any]) -> str:
    for key in _TOOL_NAME_KEYS:
        v = block.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip().rstrip(":").strip()
    fn = block.get("function")
    if isinstance(fn, Mapping):
        for key in ("name", "tool_name"):
            v = fn.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip().rstrip(":").strip()
    return ""


def _extract_args(block: Mapping[str, Any]) -> Any:
    for key in _ARGS_KEYS:
        v = block.get(key)
        if v is not None:
            parsed = _json_value(v)
            return parsed
    fn = block.get("function")
    if isinstance(fn, Mapping):
        for key in ("arguments", "parameters", "input"):
            if fn.get(key) is not None:
                return _json_value(fn.get(key))
    return {}


def _extract_mcp_inner_args(tool_raw: str, args: Any, block: Mapping[str, Any]) -> Any:
    """Antigravity `call_mcp_tool {ServerName, ToolName, Arguments}` unwrapping."""
    if tool_raw.strip().lower() == "call_mcp_tool" and isinstance(args, Mapping):
        inner = args.get("Arguments")
        if isinstance(inner, Mapping):
            return inner
        if inner is None:
            return {}
        return inner
    return args


def classify_tool_kind(tool_name: Any, block: Mapping[str, Any] | None = None, origin_tool: str = "") -> str:
    """Semantic kind for a generic tool call: edit | shell | read | search | mcp | generic."""
    block = block if isinstance(block, Mapping) else {}
    existing = str(block.get("kind") or "").strip().lower()
    if existing in TOOL_KINDS:
        return existing
    tool_raw = str(tool_name or _extract_tool_name(block) or "")
    lower = _norm_tool_name(tool_raw)
    # mcp first: mcp__server__tool, call_mcp_tool, mcp, subway MCP, server-prefixed
    if _is_mcp(lower, block, origin_tool):
        return "mcp"
    if lower in _MCP_TOOLS:
        return "mcp"
    # unwrap mcp inner name for kind fallback
    inner = lower
    raw_lower = tool_raw.strip().lower()
    if raw_lower.startswith("mcp__"):
        parts = [p for p in tool_raw.split("__") if p]
        if len(parts) >= 3:
            inner = parts[-1].lower()
    elif raw_lower == "call_mcp_tool":
        inner = ""
    # `mcp__server__edit` etc: kind of the wrapped tool; still mcp wins per above.
    hay = {lower, inner}
    for kind_set, kind in ((_EDIT_TOOLS, "edit"), (_SHELL_TOOLS, "shell"), (_READ_TOOLS, "read"), (_SEARCH_TOOLS, "search")):
        if hay & kind_set:
            return kind
    return "generic"


# --- question / tasks / plan extraction -------------------------------------------


def _normalize_option(option: Any) -> dict[str, Any]:
    """One interactive choice -> {label, value, description}; never drops raw."""
    if isinstance(option, str):
        return {"label": option, "value": option}
    if isinstance(option, Mapping):
        label = (
            option.get("label")
            or option.get("title")
            or option.get("text")
            or option.get("name")
            or option.get("value")
            or option.get("key")
            or ""
        )
        label = "" if label is None else str(label)
        out: dict[str, Any] = {"label": label}
        value = option.get("value")
        if value is not None:
            out["value"] = value
        else:
            out["value"] = label
        desc = option.get("description") or option.get("desc") or option.get("detail")
        if desc is not None and str(desc).strip():
            out["description"] = str(desc)
        for k, v in option.items():
            if k not in out and k not in ("label", "title", "text", "name", "key"):
                out.setdefault(k, _json_safe(v))
        return out
    if option is None:
        return {"label": "", "value": ""}
    return {"label": str(option), "value": str(option)}


def _extract_options(source: Mapping[str, Any], fallback: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    for key in _OPTION_KEYS:
        v = _json_value(source.get(key))
        if isinstance(v, list):
            return [_normalize_option(o) for o in v if o is not None and o != ""]
    if fallback is not None:
        for key in _OPTION_KEYS:
            v = _json_value(fallback.get(key))
            if isinstance(v, list):
                return [_normalize_option(o) for o in v if o is not None and o != ""]
    return []


def _normalize_question(q: Any, parent_args: Mapping[str, Any] | None = None) -> dict[str, Any]:
    parent_args = parent_args if isinstance(parent_args, Mapping) else {}
    if isinstance(q, str):
        return {
            "question": q,
            "header": "",
            # ask_followup_question-style: question string + sibling options list
            "options": _extract_options(parent_args, None) if parent_args else [],
            "multiSelect": bool(
                parent_args
                and (
                    parent_args.get("multiSelect")
                    or parent_args.get("is_multi_select")
                    or parent_args.get("multiple")
                )
            ),
        }
    if not isinstance(q, Mapping):
        return {"question": str(q), "header": "", "options": [], "multiSelect": False}
    question = (
        q.get("question")
        or q.get("prompt")
        or q.get("text")
        or q.get("title")
        or q.get("label")
        or q.get("header")
        or ""
    )
    header = q.get("header") or q.get("tag") or ""
    if header == question:
        header = ""
    multi = bool(
        q.get("multiSelect")
        or q.get("is_multi_select")
        or q.get("multiple")
        or q.get("selectionMode") == "multiple"
        or q.get("selection_mode") == "multiple"
    )
    out: dict[str, Any] = {
        "question": str(question),
        "header": str(header or ""),
        "options": _extract_options(q, parent_args),
        "multiSelect": multi,
    }
    for k, v in q.items():
        if k in ("options", "choices"):
            continue
        out.setdefault(k, _json_safe(v))
    return out


def _extract_questions(args: Any, block: Mapping[str, Any]) -> list[dict[str, Any]]:
    src = args if isinstance(args, Mapping) else {}
    raw_list: list[Any] = []
    for key in ("questions", "items", "prompts"):
        v = _json_value(src.get(key))
        if isinstance(v, list):
            raw_list = v
            break
        if isinstance(v, Mapping):
            raw_list = [v]
            break
    if not raw_list:
        # canonical block payload at top level
        for key in ("questions", "items", "prompts"):
            v = _json_value(block.get(key))
            if isinstance(v, list):
                raw_list = v
                break
            if isinstance(v, Mapping):
                raw_list = [v]
                break
    if not raw_list:
        for key in ("question", "prompt", "text", "query", "title"):
            v = src.get(key) if isinstance(src, Mapping) else None
            if isinstance(v, Mapping):
                raw_list = [v]
                break
            if isinstance(v, str) and v.strip():
                raw_list = [v]
                break
            # ask_followup_question-style: question text + sibling options
            if isinstance(v, str) and not v.strip():
                continue
    if not raw_list:
        for key in ("question", "prompt"):
            v = block.get(key)
            if isinstance(v, str) and v.strip():
                raw_list = [v]
                break
            if isinstance(v, Mapping):
                raw_list = [v]
                break
    questions = [_normalize_question(q, src) for q in raw_list]
    # keep questions that carry anything meaningful
    return [q for q in questions if q.get("question") or q.get("options") or q.get("header")]


def _normalize_item(item: Any) -> dict[str, Any]:
    if isinstance(item, str):
        return {"content": item}
    if isinstance(item, Mapping):
        out = {str(k): _json_safe(v) for k, v in item.items()}
        content = (
            out.get("content")
            or out.get("text")
            or out.get("title")
            or out.get("name")
            or out.get("step")
            or out.get("task")
            or out.get("description")
            or ""
        )
        out["content"] = "" if content is None else str(content)
        return out
    if item is None:
        return {"content": ""}
    return {"content": str(item)}


def _extract_items(args: Any, block: Mapping[str, Any]) -> list[dict[str, Any]]:
    src = args if isinstance(args, Mapping) else {}
    raw_list: list[Any] = []
    for key in _TASK_LIST_KEYS:
        v = _json_value(src.get(key))
        if isinstance(v, list):
            raw_list = v
            break
        if isinstance(v, Mapping):
            raw_list = [v]
            break
        if isinstance(v, str) and v.strip() and key in ("step", "current_step", "task"):
            raw_list = [v]
            break
    if not raw_list:
        for key in _TASK_LIST_KEYS:
            v = _json_value(block.get(key))
            if isinstance(v, list):
                raw_list = v
                break
            if isinstance(v, Mapping):
                raw_list = [v]
                break
    if not raw_list:
        # update_current_step / update_steps style: a single current step,
        # preserving sibling keys (status, index, ...) on the synthesized item.
        for key in ("step", "current_step", "task", "content", "text", "title", "name"):
            if key in src:
                v = src.get(key)
                if isinstance(v, list):
                    raw_list = v
                elif isinstance(v, Mapping):
                    raw_list = [v]
                elif isinstance(v, str) and v.strip():
                    item = {k: _json_safe(val) for k, val in src.items() if k != "type"}
                    raw_list = [item]
                elif isinstance(v, (int, float)) and not isinstance(v, bool):
                    item = {k: _json_safe(val) for k, val in src.items() if k != "type"}
                    raw_list = [item]
                break
        # status-only update (e.g. update_current_step {index, status})
        if not raw_list:
            single = {k: _json_safe(v) for k, v in src.items() if k not in ("type",)}
            if single:
                raw_list = [single]
    return [_normalize_item(x) for x in raw_list]


def _extract_plan(args: Any, block: Mapping[str, Any]) -> tuple[str, Any]:
    src = args if isinstance(args, Mapping) else {}
    title = (
        src.get("title")
        or src.get("name")
        or src.get("plan_title")
        or block.get("title")
        or block.get("name")
        or ""
    )
    title = "" if title is None else str(title).strip()
    body_keys = ("plan", "body", "content", "text", "description", "markdown", "steps", "detail", "details")
    body: Any = ""
    for key in body_keys:
        if key in src and src.get(key) is not None:
            body = src.get(key)
            break
    if body == "" or body is None:
        for key in body_keys:
            if key in block and block.get(key) is not None:
                body = block.get(key)
                break
    body = _json_value(body)
    return title, _json_safe(body)


# --- flat fields ------------------------------------------------------------------


def _flatten_fields(value: Any, prefix: str = "", out: dict[str, Any] | None = None, depth: int = 0) -> dict[str, Any]:
    if out is None:
        out = {}
    if depth > 6:
        return out
    if isinstance(value, Mapping):
        for k, v in value.items():
            key = str(k)
            if not prefix and key in _FIELD_SKIP_KEYS:
                continue
            full = f"{prefix}.{key}" if prefix else key
            if isinstance(v, Mapping):
                if not v:
                    out[full] = {}
                _flatten_fields(v, full, out, depth + 1)
            elif isinstance(v, (list, tuple)):
                scalars = all(not isinstance(x, (Mapping, list, tuple)) for x in v)
                if scalars:
                    out[full] = [_json_safe(x) for x in v]
                else:
                    _flatten_fields(list(v), full, out, depth + 1)
            else:
                out[full] = _json_safe(v)
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            full = f"{prefix}.{i}" if prefix else str(i)
            if isinstance(v, (Mapping, list, tuple)):
                _flatten_fields(v, full, out, depth + 1)
            else:
                out[full] = _json_safe(v)
    return out


def _extract_flat_fields(block: Mapping[str, Any]) -> dict[str, Any]:
    fields = _flatten_fields(block)
    # scalars only at top level ordering stays insertion order; keep it flat + simple
    return fields


# --- unknown normalization --------------------------------------------------------


def _unknown_block(block: Mapping[str, Any], raw_type: str, provider: str) -> dict[str, Any]:
    title = _extract_title(block)
    text = _extract_text(block, title=title)
    options: list[Any] = []
    for key in _OPTION_KEYS:
        v = _json_value(block.get(key))
        if isinstance(v, list):
            options = _json_safe(v)
            break
    nested = block.get("fields")
    fields = _extract_flat_fields(block)
    if isinstance(nested, Mapping):
        # provider shipped its own `fields` map; keep those entries
        for k, v in nested.items():
            fields.setdefault(str(k), _json_safe(v))
    out: dict[str, Any] = {
        "type": "unknown",
        "raw_type": raw_type or "unknown",
        "title": title,
        "text": text,
        "fields": fields,
        "options": options,
        "raw": _json_safe(dict(block)),
        "provider": provider,
    }
    # alias used by older readers
    if block.get("raw_kind") and not block.get("raw_type"):
        out["raw_kind"] = str(block.get("raw_kind"))
    return out


# --- main entry point -------------------------------------------------------------


def normalize_block(block: Any, provider: str = "") -> dict[str, Any]:
    """Normalize any provider block into a canonical dict.

    provider-specific tool calls are translated to canonical ``question`` /
    ``tasks`` / ``plan`` blocks (or classified generic ``tool_call`` with a
    semantic ``kind``) WITHOUT losing ``origin_tool`` / ``provider``.

    Anything unrecognized or ``type == "unknown"`` becomes a canonical
    ``unknown`` block preserving ``raw_type`` / ``title`` / ``text`` /
    flat ``fields`` / interactive ``options`` / full ``raw`` payload.
    """
    provider = "" if provider is None else str(provider)
    if not isinstance(block, Mapping):
        # garbage in -> canonical unknown out, raw preserved
        raw = _json_safe(block)
        return {
            "type": "unknown",
            "raw_type": "unknown",
            "title": "",
            "text": _clean_text(block),
            "fields": {},
            "options": [],
            "raw": raw,
            "provider": provider,
        }

    block = dict(block)
    btype = str(block.get("type") or "").strip()
    input_provider = str(block.get("provider") or block.get("provider_id") or block.get("source_provider") or "")
    provider_value = input_provider or provider
    input_origin_tool = str(block.get("origin_tool") or "")

    # --- already-canonical blocks: keep shape, guarantee origin_tool/provider -------
    if btype in CANONICAL_TYPES and btype not in TOOL_CALL_TYPES:
        out = {k: _json_safe(v) for k, v in block.items()}
        out["type"] = btype
        out["provider"] = provider_value
        out.setdefault("origin_tool", input_origin_tool)
        if btype == "question":
            questions = out.get("questions")
            if not isinstance(questions, list):
                out["questions"] = _extract_questions(out, out)
            else:
                out["questions"] = [_normalize_question(q) for q in questions]
            origin = out.get("origin_tool") or ""
            if not origin:
                out["origin_tool"] = str(out.get("origin_tool_name") or block.get("tool") or block.get("name") or "")
        elif btype == "tasks":
            items = out.get("items")
            if not isinstance(items, list):
                out["items"] = _extract_items(out, out)
            else:
                out["items"] = [_normalize_item(x) for x in items]
        elif btype == "unknown":
            rebuilt = _unknown_block(block, str(block.get("raw_type") or block.get("raw_kind") or "unknown"), provider_value)
            rebuilt.update({k: v for k, v in out.items() if k not in ("type", "provider")})
            rebuilt["provider"] = provider_value
            return rebuilt
        return out

    # --- semantic primitives ---------------------------------------------------------
    _sem = _SEMANTIC_BY_TYPE.get(btype.lower())
    if btype in SEMANTIC_TYPES:
        _sem = btype
    if _sem is None and (btype.lower() in TOOL_CALL_TYPES or not btype):
        _sem = _SEMANTIC_BY_TOOL.get(_norm_tool_name(_extract_tool_name(block)))
    if _sem and not (btype.lower() in TOOL_CALL_TYPES and _sem != _SEMANTIC_BY_TOOL.get(_norm_tool_name(_extract_tool_name(block)))):
        return _normalize_semantic(_sem, block, provider_value, input_origin_tool if btype.lower() in TOOL_CALL_TYPES else btype)

    # --- provider-specific tool calls ----------------------------------------------
    btype_lower = btype.lower()
    is_tool_call = btype in TOOL_CALL_TYPES or btype_lower in TOOL_CALL_TYPES
    # provider type-name carrying a tool name inside (e.g. Claude "tool_use")
    tool_name = _extract_tool_name(block)
    if is_tool_call or (not tool_name and btype_lower in TOOL_CALL_TYPES):
        is_tool_call = True
    # blocks typed directly as provider tool names
    if not is_tool_call and not btype and tool_name:
        is_tool_call = True

    if is_tool_call:
        tool_raw = tool_name or btype
        tool_key = _norm_tool_name(tool_raw)
        args = _extract_args(block)
        args = _extract_mcp_inner_args(tool_raw, args, block)
        origin_tool = tool_raw or input_origin_tool
        provider_final = provider_value

        # Antigravity call_mcp_tool wraps another tool: surface the inner name too
        mcp_inner_tool = ""
        if tool_raw.strip().lower() == "call_mcp_tool" and isinstance(args, Mapping):
            mcp_inner_tool = str(args.get("ToolName") or "")

        base = {k: _json_safe(v) for k, v in block.items() if k not in ("type",)}
        base.update(
            {
                "origin_tool": origin_tool,
                "provider": provider_final,
            }
        )
        if input_origin_tool and input_origin_tool != origin_tool:
            base["origin_tool_source"] = input_origin_tool
        if tool_name:
            base["origin_tool_name"] = tool_name

        if tool_key in QUESTION_TOOLS:
            out = {k: v for k, v in base.items()}
            out.update(
                {
                    "type": "question",
                    "questions": _extract_questions(args, block),
                }
            )
            return out
        if tool_key in TASK_TOOLS:
            out = {k: v for k, v in base.items()}
            out.update(
                {
                    "type": "tasks",
                    "items": _extract_items(args, block),
                }
            )
            return out
        if tool_key in PLAN_TOOLS:
            title, body = _extract_plan(args, block)
            out = {k: v for k, v in base.items()}
            out.update(
                {
                    "type": "plan",
                    "title": title,
                    "body": body,
                }
            )
            return out

        # generic tool call: canonical shape + semantic kind
        kind_tool = mcp_inner_tool or tool_raw
        kind = classify_tool_kind(kind_tool, block, origin_tool=input_origin_tool)
        out = {k: v for k, v in base.items()}
        out.update(
            {
                "type": "tool_call",
                "tool": tool_name or base.get("tool") or tool_raw,
                "args": _json_safe(args),
                "kind": kind,
            }
        )
        return out

    # --- canonical renames for provider-specific TYPES ------------------------------
    # Codex emits type "task_list"; fold onto canonical "tasks".
    if btype_lower in ("task_list", "tasklist", "todo_list", "todos"):
        out = {k: _json_safe(v) for k, v in block.items() if k != "type"}
        out.update(
            {
                "type": "tasks",
                "items": _extract_items(block, block),
                "origin_tool": input_origin_tool or btype,
                "provider": provider_value,
            }
        )
        return out

    # --- anything unrecognized -> canonical unknown --------------------------------
    return _unknown_block(block, btype or "unknown", provider_value)
