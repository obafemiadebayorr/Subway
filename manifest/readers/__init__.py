"""Manifest readers.

SOURCES declares, per reader module, where its store lives and how to call it:
  roots       directory templates ({home}, {xdg_data}, {xdg_config}; * wildcards allowed)
  globs       file patterns under a root
  read        name of the module's read function
  cursor      cursor kind (bytes, line, rowid, ordinal)
  store_kind  jsonl | sqlite
  thread_from how to derive the HUD thread id from the source path:
              "stem" (default) = filename stem; "parent" = parent directory name;
              "stem_tail" = text after the last "_" in the stem (whole stem if none);
              "row" = one shared store fans out into many threads (ingest scans all matching files)
manifest.sources discovers what is installed from these (a reader module may also
declare its own module-level SOURCE with the same keys; it wins over this table).
"""

from collections.abc import Mapping
from typing import Any


def is_transplanted(record: Any) -> bool:
    """True when *record* is history copied in from another session (transplant).

    transplant/writer.py stamps every record it writes into a provider's native
    session with ``subwayTransplant``: top level for most record shapes, and on
    the nested ``message`` dict for message-shaped records.  A transplant is not
    a new turn, so readers must drop these records before turning them into
    events, whichever provider's store holds them.
    """
    if not isinstance(record, Mapping):
        return False
    if record.get("subwayTransplant"):
        return True
    message = record.get("message")
    return isinstance(message, Mapping) and bool(message.get("subwayTransplant"))


SOURCES = {
    "claude": {"roots": ["{home}/.claude/projects"], "globs": ["**/*.jsonl"],
               "read": "read_new_bytes", "cursor": "bytes", "store_kind": "jsonl"},
    "pi": {"roots": ["{home}/.pi/agent/sessions", "{home}/.deepai-code/userdata/*/pi/*/sessions",
                    "{home}/.subway-context/pi/sessions"], "globs": ["**/*.jsonl"],
           "read": "read_new_bytes", "cursor": "bytes", "store_kind": "jsonl", "thread_from": "stem_tail"},
    "apple": {"roots": ["{home}/.apple_llm"], "globs": ["*.jsonl"],
              "read": "read_new_bytes", "cursor": "bytes", "store_kind": "jsonl"},
    "siri": {"roots": ["{home}/Library/Biome/databases/IntelligenceFlow.Transcript.Datastream.Indexes",
                       "{home}/Library/Biome/streams/restricted/IntelligenceFlow.Transcript.Datastream/local"],
             "globs": ["*.sqlite3", "*"], "read": "read_new_bytes", "cursor": "bytes", "store_kind": "sqlite"},
    "antigravity": {"roots": ["{home}/.gemini/antigravity*/conversations"], "globs": ["*.db"],
                    "read": "read_new_rows", "cursor": "rowid", "store_kind": "sqlite"},  # one .db per conversation: stem
    "opencode": {"roots": ["{xdg_data}/opencode"], "globs": ["*.db"],
                 "read": "read_new_rows", "cursor": "rowid", "store_kind": "sqlite", "thread_from": "row"},
    "copilot": {"roots": ["{home}/.copilot/session-state"], "globs": ["**/events.jsonl"],
                "read": "read_new_lines", "cursor": "line", "store_kind": "jsonl", "thread_from": "parent"},
    "codex": {"roots": ["{home}/.codex"], "globs": ["thread_history_*.sqlite"],
              "read": "read_new_ordinals", "cursor": "ordinal", "store_kind": "sqlite", "thread_from": "row"},
    "cursor": {"roots": ["{home}/Library/Application Support/Cursor/User/globalStorage",
                         "{xdg_config}/Cursor/User/globalStorage", "{home}/.cursor/chats"],
               "globs": ["state.vscdb", "*/*/store.db"],  # editor state + the CLI's per-chat stores
               "read": "read_new_bubbles", "cursor": "rowid", "store_kind": "sqlite", "thread_from": "row"},
    "devin": {"roots": ["{xdg_data}/devin/cli"], "globs": ["sessions.db"],
              "read": "read_new_rows", "cursor": "rowid", "store_kind": "sqlite", "thread_from": "row"},
    "kimi": {"roots": ["{home}/.kimi-code/sessions"], "globs": ["**/agents/main/wire.jsonl"],
             "read": "read_new_lines", "cursor": "line", "store_kind": "jsonl",
             "thread_from": "ancestor", "thread_ancestor": 3},
    "kiro": {"roots": ["{home}/.kiro/sessions/cli"], "globs": ["*.jsonl"],
             "read": "read_new_lines", "cursor": "line", "store_kind": "jsonl"},
    "qwen": {"roots": ["{home}/.qwen/projects"], "globs": ["*/chats/*.jsonl"],
             "read": "read_new_lines", "cursor": "line", "store_kind": "jsonl"},
    "vibe": {"roots": ["{home}/.vibe/logs/session/unified"], "globs": ["*/journal/*.jsonl"],
             "read": "read_new_lines", "cursor": "line", "store_kind": "jsonl",
             "thread_from": "ancestor", "thread_ancestor": 2},
}
