(function (root, attach) {
  if (typeof module === "object" && module.exports) {
    module.exports = attach;
  } else if (root && root.SubwayBlocks) {
    attach(root.SubwayBlocks);
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function (api) {
  "use strict";

  const escapeHtml = api.escapeHtml;

  const SPIN_SECONDS = 0.9;
  const PENDING_PULSE_SECONDS = 1.6;
  const RING_RADIUS = 8;
  const STATUS_LABEL = { pending: "Queued", running: "Running", success: "Done", error: "Failed" };

  function formatToolArgs(args) {
    if (args == null) return "";
    let raw = typeof args === "string" ? args : "";
    if (typeof args !== "string") {
      try {
        raw = JSON.stringify(args);
      } catch (_e) {
        raw = String(args);
      }
    }
    return raw.length > 160 ? `${raw.slice(0, 157)}…` : raw;
  }

  function _basename(p) {
    return String(p || "").replace(/[\\/]+$/, "").split(/[\\/]/).pop();
  }
  function _clip(v, n) {
    const t = String(v == null ? "" : v);
    return t.length > n ? `${t.slice(0, n - 1)}…` : t;
  }
  function _isObj(v) {
    return v && typeof v === "object" && !Array.isArray(v);
  }

  // Who ran the tool: Subway (mcp__subway*__x, or tool "subway" + args.tool), another MCP server, or native.
  // Alias map: map provider-specific tool names to HUD canonical names (case-insensitive).
// Keep in sync with hud_next/chatview.js TOOL_ALIAS.
const TOOL_ALIAS = {
  update_todos: 'TodoWrite',
  todo_write: 'TodoWrite',
  todowrite: 'TodoWrite',
  todo: 'TodoWrite',
  create_plan: 'ExitPlanMode',
  shell: 'Bash',
  run_terminal_cmd: 'Bash',
  bash: 'Bash',
  exec_command: 'Bash',
  read_file: 'Read',
  read: 'Read',
  view: 'Read',
  apply_patch: 'Edit',
  str_replace: 'Edit',
  strreplace: 'Edit',
  edit_file: 'Edit',
  write: 'Write',
  create_file: 'Write',
  run_command: 'Bash',
  execute: 'Bash',
  glob_file_search: 'Glob',
  web_fetch: 'WebFetch',
  webfetch: 'WebFetch',
  web_search: 'WebSearch',
  search_web: 'WebSearch',
  websearch: 'WebSearch',
  invoke_subagent: 'Agent',
  subagent: 'Agent',
  update_steps: 'TodoWrite',
  update_current_step: 'TodoWrite',
  // Ask-the-user tools, folded onto the canonical name the "question" block renders.
  ask_question: 'AskUserQuestion',
  askuserquestion: 'AskUserQuestion',
  ask_user_question: 'AskUserQuestion',
  ask_user: 'AskUserQuestion',
  askuser: 'AskUserQuestion',
  ask_followup_question: 'AskUserQuestion',
  request_user_input: 'AskUserQuestion',
  ask_human: 'AskUserQuestion',
  question: 'AskUserQuestion',
  exec: 'Bash',
  grep: 'Grep',
  glob: 'Glob',
  // Antigravity
  write_file: 'Write',
  update_focus: 'Status',
  manage_task: 'Agent',
  call_mcp_tool: 'McpCall',
  // Claude
  toolsearch: 'Grep',
  monitor: 'Bash',
  taskstop: 'Agent',
  artifact: 'Write',
  sendmessage: 'Agent',
  croncreate: 'Write',
  skill: 'Read',
  subagenthandback: 'Agent',
  // Cursor
  get_mcp_tools: 'Grep',
  getdynamictools: 'Grep',
  task_v2: 'Agent'
};
function parseToolName(name, args) {
    // Transplanted sessions can carry "Bash:"-style names; the colon is not part of the tool.
    const n = String(name || "tool").trim().replace(/:+$/, "") || "tool";
    // Antigravity wraps MCP calls: call_mcp_tool {ServerName, ToolName, Arguments}.
    if (n.toLowerCase() === "call_mcp_tool" && _isObj(args) && typeof args.ToolName === "string") {
      const srv = String(args.ServerName || "mcp");
      const inner = _isObj(args.Arguments) ? args.Arguments : (args.Arguments == null ? {} : { input: args.Arguments });
      return parseToolName(`mcp__${srv}__${args.ToolName}`, inner);
    }
    const m = n.match(/^mcp__(.+?)__(.+)$/);
    if (m) {
      const subway = /^subway/i.test(m[1]);
      return { kind: subway ? "subway" : "mcp", label: subway ? "Subway" : m[1], tool: m[2], args };
    }
    if (n.toLowerCase() === "subway" && _isObj(args) && typeof args.tool === "string") {
      const inner = _isObj(args.args) ? args.args : (() => { const r = Object.assign({}, args); delete r.tool; return r; })();
      return { kind: "subway", label: "Subway", tool: args.tool, args: inner };
    }
    const canonical = TOOL_ALIAS[n.toLowerCase()] || n;
    return { kind: "native", label: canonical, tool: "", args, canonical };
  }

  function _canonical(name) {
    const n = String(name || "").trim().replace(/:+$/, "").toLowerCase();
    return (TOOL_ALIAS[n] || name || "").toString();
  }

  function shortToolDesc(name, args) {
    if (!_isObj(args)) return "";
    const n = _canonical(name).toLowerCase();
    if (n === "bash") {
      const cmd = args.command ?? args.cmd;
      const cmdStr = Array.isArray(cmd) ? cmd.join(" ") : String(cmd || "");
      return _clip(String(args.description || cmdStr || "").split("\n")[0], 100);
    }
    if (/^(read|edit|write|multiedit|notebookedit)$/.test(n)) return _basename(args.file_path || args.path || args.target_file || args.filepath);
    if (n === "grep" || n === "glob") return _clip(args.pattern || args.query || "", 100);
    if (n === "webfetch") return _clip(args.url || "", 100);
    if (n === "websearch") return _clip(args.query || "", 100);
    return "";
  }

  // IN row text: the command for shell tools, otherwise "key: value" lines (never raw JSON).
  function formatToolIn(name, args) {
    if (args == null) return "";
    if (typeof args === "string") return _clip(args, 400);
    if (!_isObj(args)) return _clip(JSON.stringify(args), 400);
    const n = _canonical(name).toLowerCase();
    if (n === "bash") {
      const cmd = args.command ?? args.cmd;
      if (cmd != null) {
        const cmdStr = Array.isArray(cmd) ? cmd.join(" ") : String(cmd);
        return _clip(cmdStr, 400);
      }
    }
    return Object.keys(args).slice(0, 8).map((k) => {
      const v = args[k];
      const t = typeof v === "string" ? v : JSON.stringify(v);
      return `${k}: ${_clip(String(t).replace(/\s*\n\s*/g, " "), 160)}`;
    }).join("\n");
  }

  // Edit / MultiEdit / Write IN row as a diff: removed lines red, added lines green.
  function formatToolDiff(name, args) {
    const n = _canonical(name).toLowerCase();
    if (!_isObj(args) || !/^(edit|multiedit|write)$/.test(n)) return "";
    // apply_patch: render patch text as unified diff
    if (n === "edit" && typeof args.patch === "string" && !args.old_string && !args.oldString && !args.old_str && !args.new_string && !args.newString && !args.new_str) {
      const line = (cls, sign, t) => `<span class="blk-diff-ln ${cls}"><span class="blk-diff-sign">${sign}</span>${escapeHtml(t)}</span>`;
      const parts = [];
      for (const raw of args.patch.split("\n").slice(0, 120)) {
        if (raw.startsWith("@@") || raw.startsWith("---") || raw.startsWith("+++")) {
          parts.push(`<span class="blk-diff-ln"><span class="blk-diff-sign"> </span>${escapeHtml(raw)}</span>`);
        } else if (raw.startsWith("-")) {
          parts.push(line("is-del", "-", raw.slice(1)));
        } else if (raw.startsWith("+")) {
          parts.push(line("is-add", "+", raw.slice(1)));
        } else {
          parts.push(`<span class="blk-diff-ln"><span class="blk-diff-sign"> </span>${escapeHtml(raw.startsWith(" ") ? raw.slice(1) : raw)}</span>`);
        }
      }
      return parts.join("");
    }
    const edits = Array.isArray(args.edits) ? args.edits : [args];
    const line = (cls, sign, t) => `<span class="blk-diff-ln ${cls}"><span class="blk-diff-sign">${sign}</span>${escapeHtml(t)}</span>`;
    const parts = [];
    for (const e of edits.slice(0, 8)) {
      if (!_isObj(e)) continue;
      const oldS = e.old_string ?? e.oldString ?? e.old_str ?? "";
      const newS = e.new_string ?? e.newString ?? e.new_str ?? e.content ?? "";
      if (typeof oldS !== "string" || typeof newS !== "string" || (!oldS && !newS)) continue;
      if (oldS) for (const t of oldS.split("\n").slice(0, 40)) parts.push(line("is-del", "-", t));
      if (newS) for (const t of newS.split("\n").slice(0, 40)) parts.push(line("is-add", "+", t));
    }
    return parts.join("");
  }

  /* An MCP tool name carries its server: mcp__<server>__<tool>. Antigravity can also wrap the
     same call as call_mcp_tool {ServerName, ToolName, Arguments}. Both land on one clean card. */
  const MCP_NAME = /^mcp__(.+)__(.+)$/i;
  function mcpParts(name, args) {
    const raw = String(name || "").trim();
    const m = raw.match(MCP_NAME);
    if (m) return { server: m[1], tool: m[2], args: _isObj(args) ? args : {} };
    const looked = _isObj(args) ? args : {};
    const srv = looked.ServerName ?? looked.server ?? looked.server_name;
    const tool = looked.ToolName ?? looked.tool_name ?? looked.tool;
    if (typeof srv === "string" && typeof tool === "string") {
      return {
        server: srv,
        tool,
        args: _isObj(looked.Arguments) ? looked.Arguments : _isObj(looked.arguments) ? looked.arguments : {},
      };
    }
    return null;
  }
  // "paper", "subway-context", "chrome-devtools": the server pill stays lowercase and quiet.
  function mcpServerLabel(server) {
    return String(server || "mcp").trim().toLowerCase();
  }
  // "get_basic_info" -> "Get basic info"; "writeHtml" -> "Write html".
  function humanizeToolName(name) {
    const s = String(name || "")
      .replace(/[_-]+/g, " ")
      .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
      .replace(/\s+/g, " ")
      .trim();
    if (!s) return "tool";
    return s.charAt(0).toUpperCase() + s.slice(1).toLowerCase();
  }
  const MCP_KEY_ORDER = ["path", "file_path", "file", "filename", "name", "query", "url", "command",
    "cmd", "pattern", "worker_id", "worker", "thread_id", "chat_id", "id", "title", "message", "channel"];
  // The keys a reader scans for first, up to three, inline: "path: src/a.js · force: true".
  function mcpArgSummary(args) {
    if (args == null || args === "") return "";
    if (typeof args === "string") return _clip(args.replace(/\s+/g, " ").trim(), 80);
    if (!_isObj(args)) return "";
    const keys = Object.keys(args).sort((a, b) => {
      const ia = MCP_KEY_ORDER.indexOf(a), ib = MCP_KEY_ORDER.indexOf(b);
      return (ia < 0 ? MCP_KEY_ORDER.length : ia) - (ib < 0 ? MCP_KEY_ORDER.length : ib);
    });
    const parts = [];
    for (const k of keys) {
      if (parts.length >= 3) break;
      const v = args[k];
      if (v == null || typeof v === "object") continue;
      const t = String(v).replace(/\s+/g, " ").trim();
      if (!t) continue;
      parts.push(`${k}: ${_clip(t, 48)}`);
    }
    return parts.join(" · ");
  }

  const OUT_COLLAPSE_LINES = 6;
  /* IN/OUT rows the reader opened, by call id: a re-render (result pairing, live update) keeps them open */
  const OPEN_ROWS = new Set();
  if (typeof document !== "undefined" && document.addEventListener && !globalThis.__blkRowToggle) {
    globalThis.__blkRowToggle = true;
    const flip = (target) => {
      const box = target && target.closest ? target.closest(".blk-tool-args, .blk-tool-output") : null;
      if (!box) return false;
      const sel = globalThis.getSelection ? String(globalThis.getSelection()) : "";
      if (sel) return false;  // selecting text to copy is not a toggle
      const row = box.closest(".blk-tool-row"), card = box.closest("[data-call-id]");
      if (!row) return false;
      const kind = row.classList.contains("blk-tool-in") ? "in" : "out";
      const key = (card ? card.dataset.callId : "") + ":" + kind;
      if (kind === "in") {
        const open = row.dataset.open !== "true";
        row.dataset.open = open ? "true" : "false";
        if (open) OPEN_ROWS.add(key); else OPEN_ROWS.delete(key);
      } else {
        const more = row.querySelector(".blk-out-more");
        if (!more || more.hidden) return false;  // short output: nothing to open
        const open = row.dataset.collapsed === "true";
        row.dataset.collapsed = open ? "false" : "true";
        if (more) more.textContent = open ? "Show less" : "Show all";
        if (open) OPEN_ROWS.add(key); else OPEN_ROWS.delete(key);
      }
      return true;
    };
    document.addEventListener("click", (e) => { if (!e.target.closest || !e.target.closest(".blk-out-more")) flip(e.target); });
    document.addEventListener("keydown", (e) => { if ((e.key === "Enter" || e.key === " ") && flip(e.target)) e.preventDefault(); });
  }

  function applyClasses(el, classes) {
    el.className = classes.join(" ");
    if (el.classList && typeof el.classList.add === "function") {
      el.classList.add(...classes);
    }
  }

  function setToolStatusDot(dot, state) {
    if (!dot) return;
    const statusKey =
      state === "ok" ? "success" : state === "err" ? "error" : state === "pending" ? "pending" : "running";
    const nextClass =
      statusKey === "success"
        ? "blk-status-ok"
        : statusKey === "error"
          ? "blk-status-err"
          : statusKey === "pending"
            ? "blk-status-pending"
            : "blk-status-running";
    if (dot.classList && typeof dot.classList.remove === "function") {
      dot.classList.remove("blk-status-running", "blk-status-ok", "blk-status-err", "blk-status-pending");
      dot.classList.add("blk-status-dot", nextClass);
    }
    dot.className = `blk-status-dot ${nextClass}`;
    const label = STATUS_LABEL[statusKey] || "";
    dot.dataset.status = statusKey;
    if (typeof dot.setAttribute === "function") {
      dot.setAttribute("data-status", statusKey);
      dot.setAttribute("aria-label", label);
      dot.setAttribute("title", label);
    }
    dot.innerHTML =
      '<svg class="blk-ring-svg" viewBox="0 0 20 20" aria-hidden="true">' +
      '<circle class="blk-ring-track" cx="10" cy="10" r="8" fill="none" stroke="currentColor" stroke-width="1.5"/>' +
      '<circle class="blk-ring-arc" cx="10" cy="10" r="8" fill="none" stroke="currentColor" stroke-width="1.5"/>' +
      (statusKey === "success"
        ? '<path class="blk-ring-check" d="M6 10.5l2.5 2.5L14 7.5" fill="none" stroke="currentColor" stroke-width="1.6"/>'
        : statusKey === "error"
          ? '<path class="blk-ring-cross" d="M7 7l6 6M13 7l-6 6" fill="none" stroke="currentColor" stroke-width="1.6"/>'
          : "") +
      "</svg>";
  }

  function extractBlobSha(resBlock, resultEv) {
    const ref = resBlock?.blob_ref ?? resultEv?.blob_ref;
    if (!ref) return "";
    if (typeof ref === "string") return ref;
    return String(ref.sha256 || ref.sha || ref.id || "");
  }

  function pairToolResult(callNode, resultEv) {
    if (!callNode || !resultEv) return callNode;
    const resBlock = resultEv.block || resultEv;
    const isErr = resBlock.ok === false || resBlock.is_error === true;
    const statusKey = isErr ? "error" : "success";
    const dot = callNode.querySelector ? callNode.querySelector(".blk-status-dot") : null;
    setToolStatusDot(dot, isErr ? "err" : "ok");
    callNode.dataset.status = statusKey;
    if (typeof callNode.setAttribute === "function") callNode.setAttribute("data-status", statusKey);
    const statusLabel = callNode.querySelector ? callNode.querySelector(".blk-status-label") : null;
    if (statusLabel) statusLabel.textContent = STATUS_LABEL[statusKey];

    if (callNode.classList && typeof callNode.classList.replace === "function") {
      callNode.classList.replace("blk-live", "blk-settled");
    } else if (callNode.classList) {
      callNode.classList.remove("blk-live");
      callNode.classList.add("blk-settled");
    }
    if (callNode.className && typeof callNode.className === "string") {
      callNode.className = callNode.className.replace(/\bblk-live\b/g, "blk-settled");
    }
    if (callNode.setAttribute) callNode.setAttribute("aria-busy", "false");
    if (resultEv.id) callNode.dataset.resultEventId = String(resultEv.id);
    if (resultEv.seq != null) callNode.dataset.seq = String(resultEv.seq);

    const rawOut = resBlock.output ?? resBlock.content ?? resBlock.text ?? resBlock.error ?? "";
    const isParts = Array.isArray(rawOut) && rawOut.length && rawOut.every((p) => p && typeof p === "object" && typeof p.text === "string");
    const outText = typeof rawOut === "string" ? rawOut : isParts ? rawOut.map((p) => p.text).join("\n") : JSON.stringify(rawOut, null, 2);  // MCP content parts read as text
    const outEl = callNode.querySelector ? callNode.querySelector(".blk-tool-output") : null;
    if (outEl) {
      outEl.textContent = outText;
      outEl.innerHTML = escapeHtml(outText);
      const row = callNode.querySelector(".blk-tool-out");
      if (row) {
        row.hidden = !outText;
        const long = outText.split("\n").length > OUT_COLLAPSE_LINES;
        let more = row.querySelector ? row.querySelector(".blk-out-more") : null;
        if (long && !more) {
          more = document.createElement("button");
          more.type = "button";
          applyClasses(more, ["blk-out-more"]);
          const toggle = () => {
            const c = row.dataset.collapsed !== "true";
            row.dataset.collapsed = c ? "true" : "false";
            more.textContent = c ? "Show all" : "Show less";
            const k = String(callNode.dataset.callId || "") + ":out";
            if (c) OPEN_ROWS.delete(k); else OPEN_ROWS.add(k);
          };
          if (typeof more.addEventListener === "function") more.addEventListener("click", toggle); else more.onclick = toggle;
          row.appendChild(more);
        }
        if (long) {
          const keep = OPEN_ROWS.has(String(callNode.dataset.callId || "") + ":out");
          row.dataset.collapsed = keep ? "false" : "true"; more.textContent = keep ? "Show less" : "Show all";
          if (outEl.setAttribute) { outEl.setAttribute("tabindex", "0"); outEl.setAttribute("role", "button"); outEl.setAttribute("aria-label", "Show or hide the full output"); }
        }
        else { row.dataset.collapsed = "false"; if (more) more.hidden = true; }
      }
    }

    const blobSha = extractBlobSha(resBlock, resultEv);
    if (blobSha) {
      let btn = callNode.querySelector ? callNode.querySelector(".blk-load-blob") : null;
      if (!btn) {
        btn = document.createElement("button");
        btn.type = "button";
        applyClasses(btn, ["blk-load-blob"]);
        const container = (callNode.querySelector && callNode.querySelector(".blk-tool-body")) || callNode;
        container.appendChild(btn);
      }
      btn.dataset.blobSha = blobSha;
      if (typeof btn.setAttribute === "function") {
        btn.setAttribute("data-blob-sha", blobSha);
      }
      btn.textContent = "Load full blob";
    }

    const groupNode = (callNode.closest && callNode.closest(".blk-tool-calls")) ||
      (callNode.parentNode && (callNode.parentNode.classList?.contains?.("blk-tool-calls") ? callNode.parentNode :
        (callNode.parentNode.parentNode && callNode.parentNode.parentNode.classList?.contains?.("blk-tool-calls") ? callNode.parentNode.parentNode : null)));
    if (groupNode) {
      updateToolGroup(groupNode);
    }

    return callNode;
  }

  // ---------------------------------------------------------------------------
  // Question block: every provider ships its own ask-the-user tool (Claude
  // AskUserQuestion, Antigravity ask_question, ACP/OpenCode ask_user, Copilot
  // ask_followup_question). TOOL_ALIAS folds those names onto AskUserQuestion and
  // questionBlockFrom() turns the call payload plus its tool result into one
  // provider-agnostic block: {type:"question", questions:[{question, header,
  // options:[{label, description}], multiSelect}], answers?, skipped?}.
  // Headless runs answer every question with "User Skipped" (A1/A2/A3 lines);
  // the card says so and keeps the options clickable so the user can answer.
  function _jsonValue(raw) {
    if (typeof raw !== "string") return raw;
    const t = raw.trim();
    if (!t) return raw;
    if (!/^[\[{]/.test(t)) return raw;
    try { return JSON.parse(t); } catch (_e) { return raw; }
  }

  function _questionList(raw) {
    const v = _jsonValue(raw);
    if (Array.isArray(v)) return v;
    if (v && typeof v === "object") return [v];
    return [];
  }

  function _optionLabel(o) {
    if (o == null) return "";
    if (typeof o === "string") return o;
    if (typeof o !== "object") return String(o);
    return String(o.label ?? o.title ?? o.text ?? o.value ?? "");
  }

  function normalizeQuestion(q) {
    const item = q && typeof q === "object" ? q : { question: q == null ? "" : String(q) };
    const options = [];
    for (const o of _questionList(item.options ?? item.choices ?? [])) {
      const label = _optionLabel(o);
      if (!label) continue;
      const opt = { label };
      const desc = o && typeof o === "object" ? (o.description ?? o.desc ?? o.detail) : null;
      if (desc != null && String(desc).trim()) opt.description = String(desc);
      if (o && typeof o === "object" && o.value != null) opt.value = String(o.value);
      options.push(opt);
    }
    return {
      question: String(item.question ?? item.prompt ?? item.text ?? item.title ?? ""),
      header: String(item.header ?? item.tag ?? item.title ?? ""),
      options,
      multiSelect: Boolean(item.multiSelect || item.is_multi_select || item.multiple || item.selectionMode === "multiple"),
    };
  }

  function _resultText(result) {
    if (!result) return "";
    const b = result.block || result;
    const raw = b.output ?? b.content ?? b.text ?? b.error ?? "";
    if (Array.isArray(raw)) {
      return raw.map((p) => (p && typeof p === "object" ? String(p.text ?? "") : String(p))).join("\n");
    }
    if (raw && typeof raw === "object") return String(raw.text ?? raw.output ?? "");
    return raw == null ? "" : String(raw);
  }

  /* Antigravity writes "A1: <answer>" (or "A1: User Skipped"); Claude returns
     {selectedValues:[...]} or a bare label. Both become a sparse answers array. */
  function answersFromText(out) {
    const text = String(out || "");
    const answers = [];
    let skipped = false;
    const re = /^\s*A\s*(\d+)\s*:\s*(.*)$/i;
    for (const line of text.split(/\r?\n/)) {
      const m = line.match(re);
      if (!m) continue;
      const value = m[2].trim();
      answers[Number(m[1]) - 1] = value;
      if (/skipped/i.test(value)) skipped = true;
    }
    if (!answers.length && text.trim()) {
      const parsed = _jsonValue(text.trim());
      const picked = parsed && !Array.isArray(parsed) && typeof parsed === "object"
        ? (parsed.selectedValues || parsed.selected || parsed.answers || parsed.selection)
        : null;
      if (Array.isArray(picked)) picked.forEach((v, i) => { answers[i] = String(v); });
      else if (Array.isArray(parsed)) parsed.forEach((v, i) => { answers[i] = String(v); });
      else answers[0] = text.trim();
    }
    if (answers.some((a) => /skipped/i.test(String(a)))) skipped = true;
    return { answers, skipped };
  }

  function questionBlockFrom(block, result) {
    const b = block && typeof block === "object" ? block : {};
    if (b.type === "question" && Array.isArray(b.questions)) {
      const fromResult = answersFromText(_resultText(result));
      const answers = fromResult.answers.length
        ? fromResult.answers
        : (Array.isArray(b.answers) ? b.answers.map(String) : []);
      return {
        type: "question",
        questions: b.questions.map(normalizeQuestion),
        answers,
        skipped: Boolean(b.skipped) || fromResult.skipped || answers.some((a) => /skipped/i.test(String(a))),
      };
    }
    let args = b.args ?? b.input ?? b.arguments ?? {};
    args = _jsonValue(args);
    if (!args || typeof args !== "object") args = {};
    const questions = [];
    for (const q of _questionList(args.questions ?? args.question ?? args.items ?? [])) {
      const nq = normalizeQuestion(q);
      if (nq.question || nq.options.length) questions.push(nq);
    }
    const parsed = answersFromText(_resultText(result));
    return {
      type: "question",
      questions,
      answers: parsed.answers,
      skipped: parsed.skipped,
    };
  }

  function _markQuestionChoice(btn, on) {
    btn.setAttribute("aria-checked", on ? "true" : "false");
    btn.setAttribute("aria-pressed", on ? "true" : "false");
  }

  function renderQuestionBlock(ev, opts) {
    const block = ev?.block || {};
    const data = questionBlockFrom(block, opts?.result);
    const questions = Array.isArray(data.questions) ? data.questions : [];
    const answers = Array.isArray(data.answers) ? data.answers : [];

    const el = document.createElement("article");
    applyClasses(el, ["blk-card", "cv-card", "cv-question", "blk-question", "rail-track", "blk-settled"]);
    if (ev?.id) el.dataset.eventId = String(ev.id);
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);
    el.dataset.blockType = "question";
    if (typeof el.setAttribute === "function") {
      el.setAttribute("data-slot", "question");
      el.setAttribute("data-block-type", "question");
    }

    const head = document.createElement("div");
    applyClasses(head, ["cv-card-h", "blk-q-head"]);
    head.textContent = questions.length === 1 ? "1 question" : questions.length + " questions";
    el.appendChild(head);

    if (data.skipped) {
      const note = document.createElement("p");
      applyClasses(note, ["blk-q-note"]);
      note.textContent = "Skipped (headless) — answer below";
      if (typeof note.setAttribute === "function") note.setAttribute("data-slot", "question-skipped");
      el.appendChild(note);
    }

    // Per-question selection state, pre-filled from the recorded answers.
    const selected = new Map();
    questions.forEach((q, qi) => {
      selected.set(qi, new Set());
      const picked = answers[qi] == null ? "" : String(answers[qi]);
      if (!picked || /skipped/i.test(picked)) return;
      for (const opt of q.options) {
        if (picked === opt.label || picked.split(/\s*[,;]\s*/).indexOf(opt.label) >= 0) {
          selected.get(qi).add(opt.label);
        }
      }
    });

    const groupButtons = [];
    questions.forEach((q, qi) => {
      const box = document.createElement("div");
      applyClasses(box, ["blk-q-group"]);
      if (typeof box.setAttribute === "function") box.setAttribute("data-slot", "question-group");
      if (q.header) {
        const tag = document.createElement("span");
        applyClasses(tag, ["cv-q-tag", "blk-q-tag"]);
        tag.textContent = q.header;
        box.appendChild(tag);
      }
      if (q.question) {
        const prompt = document.createElement("p");
        applyClasses(prompt, ["cv-q-text", "blk-q-prompt"]);
        prompt.textContent = q.question;
        box.appendChild(prompt);
      }
      const list = document.createElement("div");
      applyClasses(list, ["cv-q-opts", "blk-q-opts"]);
      if (typeof list.setAttribute === "function") {
        list.setAttribute("data-slot", "question-options");
        list.setAttribute("role", q.multiSelect ? "group" : "radiogroup");
      }
      const buttons = [];
      for (const opt of q.options) {
        const btn = document.createElement("button");
        btn.type = "button";
        applyClasses(btn, ["cv-q-opt", "blk-q-opt"]);
        const on = selected.get(qi).has(opt.label);
        _markQuestionChoice(btn, on);
        if (typeof btn.setAttribute === "function") {
          btn.setAttribute("data-slot", "question-option");
          btn.setAttribute("data-label", opt.label);
          btn.setAttribute("role", q.multiSelect ? "checkbox" : "radio");
        }
        const label = document.createElement("b");
        label.textContent = opt.label;
        btn.appendChild(label);
        if (opt.description) {
          const desc = document.createElement("span");
          desc.textContent = opt.description;
          btn.appendChild(desc);
        }
        if (typeof btn.addEventListener === "function") {
          btn.addEventListener("click", () => {
            const set = selected.get(qi);
            const now = !set.has(opt.label);
            if (!q.multiSelect) {
              set.clear();
              for (const other of buttons) _markQuestionChoice(other, false);
            }
            if (now) set.add(opt.label); else set.delete(opt.label);
            _markQuestionChoice(btn, now);
          });
        }
        buttons.push(btn);
        list.appendChild(btn);
      }
      groupButtons.push(buttons);
      box.appendChild(list);
      el.appendChild(box);
    });

    const foot = document.createElement("div");
    applyClasses(foot, ["cv-card-foot", "blk-q-foot"]);
    const send = document.createElement("button");
    send.type = "button";
    applyClasses(send, ["blk-q-send"]);
    send.textContent = "Send answers";
    if (typeof send.setAttribute === "function") {
      send.setAttribute("data-slot", "question-send");
      send.setAttribute("aria-label", "Send these answers to the chat");
    }

    const composeAnswers = () => {
      const lines = ["Answers:"];
      questions.forEach((q, qi) => {
        const picked = Array.from(selected.get(qi) || []);
        lines.push("");
        lines.push((qi + 1) + ". " + (q.question || q.header || "Question " + (qi + 1)));
        lines.push("   " + (picked.length ? picked.join(", ") : "(no choice)"));
      });
      return lines.join("\n");
    };

    const thread = String(ev?.thread || block.thread || data.thread || opts?.thread || opts?.chatId || "");
    const finish = (ok) => {
      send.disabled = ok;
      send.textContent = ok ? "Answers sent" : "Send failed — retry";
    };
    const sendAnswers = () => {
      const text = composeAnswers();
      send.disabled = true;
      send.textContent = "Sending…";
      try {
        const chat = globalThis.SubwayChat;
        if (chat && typeof chat.send === "function" && thread) {
          Promise.resolve(chat.send(thread, { text }))
            .then((r) => finish(!r || r.ok !== false), () => finish(false));
          return;
        }
        if (typeof globalThis.fetch !== "function" || !thread) { finish(false); return; }
        globalThis.fetch("/api/chat", {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ chat_id: thread, text }),
        }).then((r) => finish(Boolean(r && r.ok)), () => finish(false));
      } catch (_e) {
        finish(false);
      }
    };
    if (typeof send.addEventListener === "function") send.addEventListener("click", sendAnswers);
    else send.onclick = sendAnswers;
    foot.appendChild(send);
    el.appendChild(foot);

    return el;
  }

  /* A compact, generic MCP card: a quiet server pill, the humanized tool name, the key arguments
     inline, and the full args/result in the card's collapsible body. Works for every mcp__* tool
     and for call_mcp_tool / McpCall — no per-server or per-tool switches. */
  function renderMcpToolCall(ev, opts, parsed) {
    const block = ev?.block || {};
    const hasResult = Boolean(opts?.result);
    const callId = block.call_id ?? block.id ?? ev?.id ?? "";
    const server = mcpServerLabel(parsed.server || parsed.label);
    const toolName = String(parsed.tool || "");
    const rawArgs = parsed.args;
    const statusKey = hasResult
      ? ((opts.result?.block || opts.result)?.ok === false || (opts.result?.block || opts.result)?.is_error === true ? "error" : "success")
      : "running";

    const el = document.createElement("details");
    const isSubway = /^subway(-context)?$/i.test(server);
    applyClasses(el, [
      "blk-card", "blk-tool-call", "blk-mcp-call", "blk-mcp-card", "ai-tool-call", "rail-track",
      hasResult ? "blk-settled" : "blk-live",
      ...(isSubway ? ["blk-tool-subway"] : []),
    ]);
    if (typeof el.setAttribute === "function") el.setAttribute("aria-busy", hasResult ? "false" : "true");
    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = "tool_call";
    el.dataset.toolKind = "mcp";
    if (callId) el.dataset.callId = String(callId);
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);
    el.dataset.status = statusKey;
    if (typeof el.setAttribute === "function") el.setAttribute("data-status", statusKey);

    const summary = document.createElement("summary");
    applyClasses(summary, ["blk-tool-summary"]);

    const dot = document.createElement("span");
    setToolStatusDot(dot, "running");
    summary.appendChild(dot);

    const statusLabel = document.createElement("span");
    applyClasses(statusLabel, ["blk-status-label", "blk-sr"]);
    statusLabel.textContent = STATUS_LABEL[statusKey] || STATUS_LABEL.running;
    summary.appendChild(statusLabel);

    const pill = document.createElement("span");
    applyClasses(pill, ["blk-tool-badge", "blk-mcp-server", "blk-mcp-server-pill"]);
    pill.textContent = isSubway ? "Subway" : server;
    if (typeof pill.setAttribute === "function") pill.setAttribute("title", "MCP server: " + server);
    summary.appendChild(pill);

    const nameEl = document.createElement("span");
    applyClasses(nameEl, ["blk-tool-name", "blk-mcp-tool", "blk-mcp-name"]);
    nameEl.textContent = humanizeToolName(toolName);
    if (typeof nameEl.setAttribute === "function") nameEl.setAttribute("title", toolName);
    summary.appendChild(nameEl);

    const argText = mcpArgSummary(rawArgs);
    if (argText) {
      const descEl = document.createElement("span");
      applyClasses(descEl, ["blk-tool-desc", "blk-mcp-args"]);
      descEl.textContent = argText;
      summary.appendChild(descEl);
    }
    el.appendChild(summary);

    const body = document.createElement("div");
    applyClasses(body, ["blk-tool-body"]);

    const inRow = document.createElement("div");
    applyClasses(inRow, ["blk-tool-row", "blk-tool-in"]);
    const inLbl = document.createElement("span");
    applyClasses(inLbl, ["blk-tool-lbl"]);
    inLbl.textContent = "IN";
    inRow.appendChild(inLbl);
    const argsEl = document.createElement("code");
    applyClasses(argsEl, ["blk-tool-args"]);
    const inText = formatToolIn(toolName, rawArgs);
    argsEl.textContent = inText;
    argsEl.innerHTML = escapeHtml(inText);
    inRow.dataset.open = OPEN_ROWS.has(String(callId) + ":in") ? "true" : "false";
    if (typeof argsEl.setAttribute === "function") {
      argsEl.setAttribute("tabindex", "0");
      argsEl.setAttribute("role", "button");
      argsEl.setAttribute("aria-label", "Show or hide the full input");
    }
    inRow.appendChild(argsEl);
    body.appendChild(inRow);

    const outRow = document.createElement("div");
    applyClasses(outRow, ["blk-tool-row", "blk-tool-out"]);
    const outLbl = document.createElement("span");
    applyClasses(outLbl, ["blk-tool-lbl"]);
    outLbl.textContent = "OUT";
    outRow.appendChild(outLbl);
    const outEl = document.createElement("pre");
    applyClasses(outEl, ["blk-tool-output"]);
    outRow.appendChild(outEl);
    outRow.hidden = true;
    body.appendChild(outRow);
    el.appendChild(body);
    // Compact by default: the summary carries the call, the body opens for the full args/result.
    el.open = false;

    if (hasResult) pairToolResult(el, opts.result);
    return el;
  }

  function renderToolCallBlock(ev, opts) {
    const block = ev?.block || {};
    const callToolName = block.name || block.tool || "";
    const canonicalTool = TOOL_ALIAS[String(callToolName).trim().replace(/:+$/, "").toLowerCase()] || callToolName;
    if (String(canonicalTool).toLowerCase() === "askuserquestion") {
      return renderQuestionBlock(ev, opts);
    }
    const hasResult = Boolean(opts?.result);
    const callId = block.call_id ?? block.id ?? ev?.id ?? "";
    const toolName = block.name || block.tool || "tool";
    const origin = block.origin_tool ?? ev?.origin_tool ?? "";
    const argsPreview = formatToolArgs(block.args ?? block.input ?? block.arguments);
    const rawArgs = block.args ?? block.input ?? block.arguments;
    const parsed = parseToolName(toolName, rawArgs);
    const canonicalName = parsed.canonical || (TOOL_ALIAS[String(toolName || "").toLowerCase()] || String(toolName || ""));
    // MCP tools (mcp__server__tool) and Antigravity's call_mcp_tool/McpCall share one compact card.
    if (parsed.kind === "mcp" || /^call_mcp_tool$/i.test(String(toolName).trim()) ||
        (parsed.kind === "native" && /^mcpcall$/i.test(String(canonicalName)))) {
      const mcp = parsed.kind === "mcp" ? parsed : (mcpParts(toolName, rawArgs) || { server: "mcp", tool: canonicalName, args: rawArgs });
      return renderMcpToolCall(ev, opts, mcp);
    }

    const el = document.createElement("details");
    const statusClass = hasResult ? "blk-settled" : "blk-live";
    applyClasses(el, ["blk-card", "blk-tool-call", "ai-tool-call", "rail-track", statusClass]);
    if (typeof el.setAttribute === "function") el.setAttribute("aria-busy", hasResult ? "false" : "true");
    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = "tool_call";
    if (callId) el.dataset.callId = String(callId);
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);
    const initialStatus = hasResult ? ((opts.result?.block || opts.result)?.ok === false || (opts.result?.block || opts.result)?.is_error === true ? "error" : "success") : "running";
    el.dataset.status = initialStatus;
    if (typeof el.setAttribute === "function") el.setAttribute("data-status", initialStatus);

    const summary = document.createElement("summary");
    applyClasses(summary, ["blk-tool-summary"]);

    const dot = document.createElement("span");
    setToolStatusDot(dot, "running");
    summary.appendChild(dot);

    const statusLabel = document.createElement("span");
    applyClasses(statusLabel, ["blk-status-label", "blk-sr"]);
    statusLabel.textContent = STATUS_LABEL[initialStatus] || STATUS_LABEL.running;
    summary.appendChild(statusLabel);

    el.dataset.toolKind = parsed.kind;
    if (parsed.kind === "subway") applyClasses(el, ["blk-card", "blk-tool-call", "ai-tool-call", "rail-track", statusClass, "blk-tool-subway"]);

    if (origin === "our_tool" || origin === "subway") {
      const badge = document.createElement("span");
      applyClasses(badge, ["blk-badge", "blk-badge-subway"]);
      badge.textContent = "Subway";
      if (typeof badge.setAttribute === "function") badge.setAttribute("title", "Subway tool");
      summary.appendChild(badge);
    } else if (origin === "their_tool" || origin === "native") {
      const badge = document.createElement("span");
      applyClasses(badge, ["blk-badge", "blk-badge-native"]);
      badge.textContent = "Native";
      if (typeof badge.setAttribute === "function") badge.setAttribute("title", "Native tool");
      summary.appendChild(badge);
    }

    const nameEl = document.createElement("span");
    applyClasses(nameEl, ["blk-tool-name"]);
    nameEl.textContent = parsed.kind === "native" ? String(canonicalName) : parsed.label;
    summary.appendChild(nameEl);
    const descText = parsed.kind === "native" ? shortToolDesc(canonicalName, rawArgs) : `[${parsed.tool}]`;
    if (descText) {
      const descEl = document.createElement("span");
      applyClasses(descEl, ["blk-tool-desc"]);
      descEl.textContent = descText;
      summary.appendChild(descEl);
    }
    el.appendChild(summary);

    const body = document.createElement("div");
    applyClasses(body, ["blk-tool-body"]);
    const inText = formatToolIn(parsed.kind === "native" ? canonicalName : parsed.tool, parsed.args);
    const inRow = document.createElement("div");
    applyClasses(inRow, ["blk-tool-row", "blk-tool-in"]);
    const inLbl = document.createElement("span");
    applyClasses(inLbl, ["blk-tool-lbl"]);
    inLbl.textContent = "IN";
    inRow.appendChild(inLbl);
    const argsEl = document.createElement("code");
    applyClasses(argsEl, ["blk-tool-args"]);
    argsEl.textContent = inText;
    argsEl.innerHTML = escapeHtml(inText);
    const diffHtml = parsed.kind === "native" ? formatToolDiff(canonicalName, rawArgs) : "";
    if (diffHtml) {
      applyClasses(argsEl, ["blk-tool-args", "blk-tool-diff"]);
      argsEl.innerHTML = diffHtml;
    }
    inRow.dataset.open = OPEN_ROWS.has(String(callId) + ":in") ? "true" : "false";
    if (typeof argsEl.setAttribute === "function") {
      argsEl.setAttribute("tabindex", "0");
      argsEl.setAttribute("role", "button");
      argsEl.setAttribute("aria-label", "Show or hide the full input");
    }
    inRow.appendChild(argsEl);
    body.appendChild(inRow);

    // B4: artifact card for Write/create of HTML/Markdown/SVG files — SmoothUI ai-artifact
    // (smoothui-ai-artifact.tsx): rounded-xl bordered frame; header border-b px-2 py-1.5 with the
    // titled file, a Preview|Code tablist whose indicator slides between tabs, and a copy icon;
    // panes travel 24px along one axis (preview left of code) over 0.2s EASE_OUT.
    {
      const tLower = String(canonicalName || "").toLowerCase();
      if (tLower === "write" || tLower === "create" || tLower === "write_file") {
        const a = rawArgs && typeof rawArgs === "object" ? rawArgs : {};
        const filePath = String(a.file_path || a.filePath || a.path || a.target_file || "");
        const m = filePath.toLowerCase().match(/\.(html?|md|svg|mdx)$/);
        if (m) {
          const ext = m[1];
          const kind = (ext === "svg") ? "SVG" : (ext === "md" || ext === "mdx") ? "Markdown" : "HTML";
          const parts = filePath.split(/[\\/]/);
          const basename = parts.pop() || filePath;
          const dirPath = parts.join("/");
          const content = typeof a.content === "string" ? a.content : typeof a.file_text === "string" ? a.file_text : "";

          const art = document.createElement("div");
          applyClasses(art, ["cv-artifact"]);
          const hdr = document.createElement("div");
          applyClasses(hdr, ["cv-artifact-header"]);
          const titleEl = document.createElement("span");
          applyClasses(titleEl, ["cv-artifact-title"]);
          titleEl.textContent = basename;
          if (typeof titleEl.setAttribute === "function") titleEl.setAttribute("title", filePath);
          hdr.appendChild(titleEl);
          const kindEl = document.createElement("span");
          applyClasses(kindEl, ["cv-artifact-kind"]);
          kindEl.textContent = kind;
          hdr.appendChild(kindEl);
          if (dirPath) {
            const pathEl = document.createElement("span");
            applyClasses(pathEl, ["cv-artifact-path"]);
            pathEl.textContent = dirPath;
            hdr.appendChild(pathEl);
          }

          // Panes: the rendered form and the raw form. Preview never runs the file's scripts.
          const panes = {};
          if (content) {
            const prev = document.createElement("div");
            applyClasses(prev, ["cv-artifact-pane", "cv-artifact-preview"]);
            if (kind === "SVG") {
              const img = document.createElement("img");
              img.alt = basename;
              img.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(content);
              prev.appendChild(img);
            } else if (kind === "Markdown" && typeof opts?.renderMarkdown === "function") {
              prev.innerHTML = opts.renderMarkdown(content);
            } else if (kind === "HTML") {
              const fr = document.createElement("iframe");
              if (typeof fr.setAttribute === "function") {
                fr.setAttribute("sandbox", "");
                fr.setAttribute("title", basename);
                fr.setAttribute("srcdoc", content);
              }
              prev.appendChild(fr);
            } else {
              prev.textContent = content;
            }
            panes.preview = prev;
            const code = document.createElement("pre");
            applyClasses(code, ["cv-artifact-pane", "cv-artifact-code"]);
            code.textContent = content;
            panes.code = code;
          }
          const names = Object.keys(panes);
          const stage = document.createElement("div");
          applyClasses(stage, ["cv-artifact-stage"]);
          let current = names[0] || "";
          const show = (name) => {
            const dir = names.indexOf(name) > names.indexOf(current) ? 1 : -1;
            current = name;
            names.forEach((n) => { panes[n].hidden = n !== name; });
            stage.dataset.pane = name;
            stage.dataset.dir = String(dir);
            art.dataset.pane = name;
          };
          if (names.length > 1) {
            const tabs = document.createElement("div");
            applyClasses(tabs, ["cv-artifact-tabs"]);
            if (typeof tabs.setAttribute === "function") { tabs.setAttribute("role", "tablist"); tabs.setAttribute("aria-label", "Artifact view"); }
            const ind = document.createElement("span");
            applyClasses(ind, ["cv-artifact-ind"]);
            if (typeof ind.setAttribute === "function") ind.setAttribute("aria-hidden", "true");
            tabs.appendChild(ind);
            const btns = names.map((name) => {
              const b = document.createElement("button");
              applyClasses(b, ["cv-artifact-tab"]);
              b.type = "button";
              b.textContent = name === "preview" ? "Preview" : "Code";
              b.dataset.pane = name;
              if (typeof b.setAttribute === "function") { b.setAttribute("role", "tab"); b.setAttribute("aria-selected", String(name === current)); }
              tabs.appendChild(b);
              return b;
            });
            const select = (name) => {
              show(name);
              btns.forEach((b) => { if (typeof b.setAttribute === "function") b.setAttribute("aria-selected", String(b.dataset.pane === name)); });
              tabs.dataset.at = String(names.indexOf(name));
            };
            btns.forEach((b) => { if (typeof b.addEventListener === "function") b.addEventListener("click", (e) => { e.stopPropagation(); select(b.dataset.pane); }); });
            tabs.dataset.at = "0";
            hdr.appendChild(tabs);
          }

          const actions = document.createElement("div");
          applyClasses(actions, ["cv-artifact-actions"]);
          const copyBtn = document.createElement("button");
          applyClasses(copyBtn, ["cv-artifact-btn", "cv-artifact-copy"]);
          copyBtn.type = "button";
          const copyLabel = content ? "Copy" : "Copy path";
          if (typeof copyBtn.setAttribute === "function") copyBtn.setAttribute("aria-label", copyLabel);
          copyBtn.title = copyLabel;
          copyBtn.innerHTML = '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/></svg>';
          if (content) {
            if (typeof copyBtn.addEventListener === "function") copyBtn.addEventListener("click", (e) => {
              e.stopPropagation();
              try {
                navigator.clipboard.writeText(content).then(() => {
                  copyBtn.dataset.copied = "true";
                  if (typeof copyBtn.setAttribute === "function") copyBtn.setAttribute("aria-label", "Copied");
                  setTimeout(() => { copyBtn.dataset.copied = "false"; if (typeof copyBtn.setAttribute === "function") copyBtn.setAttribute("aria-label", copyLabel); }, 1600);
                }, () => {});
              } catch (_e) { /* a blocked clipboard is not worth an error state */ }
            });
          } else {
            copyBtn.dataset.cvCopy = filePath;
            if (typeof copyBtn.setAttribute === "function") copyBtn.setAttribute("data-cv-copy", filePath);
          }
          actions.appendChild(copyBtn);
          // Full size: a modal dialog with a fresh copy of the preview (Esc, the close button or the
          // backdrop closes it). The sandboxed iframe swallows clicks, so the button is the way in for HTML.
          const expand = () => {
            const prev = panes.preview;
            if (!prev || typeof document.body?.appendChild !== "function") return;
            const dlg = document.createElement("dialog");
            applyClasses(dlg, ["cv-artifact-full"]);
            if (typeof dlg.setAttribute === "function") dlg.setAttribute("aria-label", basename);
            const bar = document.createElement("div");
            applyClasses(bar, ["cv-artifact-full-bar"]);
            const t = document.createElement("span");
            applyClasses(t, ["cv-artifact-title"]);
            t.textContent = basename;
            const x = document.createElement("button");
            applyClasses(x, ["cv-artifact-btn"]);
            x.type = "button";
            x.textContent = "Close";
            bar.appendChild(t);
            bar.appendChild(x);
            const view = prev.cloneNode(true);
            applyClasses(view, ["cv-artifact-full-view"]);
            view.hidden = false;
            dlg.appendChild(bar);
            dlg.appendChild(view);
            const shut = () => { try { dlg.close(); } catch (_e) { /* already closed */ } };
            x.addEventListener("click", shut);
            dlg.addEventListener("click", (e) => { if (e.target === dlg) shut(); });
            dlg.addEventListener("close", () => { dlg.remove(); expandBtn?.focus?.(); });
            document.body.appendChild(dlg);
            if (typeof dlg.showModal === "function") dlg.showModal(); else dlg.setAttribute("open", "");
            x.focus();
          };
          let expandBtn = null;
          if (panes.preview) {
            expandBtn = document.createElement("button");
            applyClasses(expandBtn, ["cv-artifact-btn", "cv-artifact-expand"]);
            expandBtn.type = "button";
            expandBtn.title = "Full size";
            if (typeof expandBtn.setAttribute === "function") expandBtn.setAttribute("aria-label", "Show full size");
            expandBtn.innerHTML = '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></svg>';
            if (typeof expandBtn.addEventListener === "function") expandBtn.addEventListener("click", (e) => { e.stopPropagation(); expand(); });
            actions.appendChild(expandBtn);
            if (kind !== "HTML" && typeof panes.preview.addEventListener === "function") {
              panes.preview.dataset.expandable = "true";
              panes.preview.addEventListener("click", (e) => { if (!e.target.closest?.("a")) expand(); });
            }
          }
          const openBtn = document.createElement("button");
          applyClasses(openBtn, ["cv-artifact-btn"]);
          openBtn.type = "button";
          openBtn.textContent = "Open";
          openBtn.title = "Open with the default app";
          openBtn.dataset.cvOpenFile = filePath;
          if (typeof openBtn.setAttribute === "function") openBtn.setAttribute("data-cv-open-file", filePath);
          if (typeof openBtn.addEventListener === "function") openBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            fetch("/api/open_file", { method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: filePath }) })
              .then(async (r) => { const d = await r.json().catch(() => ({})); if (!r.ok) throw new Error(d.error || ("HTTP " + r.status)); })
              .catch((err) => { const say = globalThis.toast?.error || globalThis.toast; if (typeof say === "function") say("Couldn't open " + basename + ": " + (err.message || err)); });
          });
          actions.appendChild(openBtn);
          hdr.appendChild(actions);
          art.appendChild(hdr);

          if (names.length) {
            names.forEach((n) => stage.appendChild(panes[n]));
            show(current);
            art.appendChild(stage);
          }
          body.appendChild(art);
        }
      }
    }

    const outRow = document.createElement("div");
    applyClasses(outRow, ["blk-tool-row", "blk-tool-out"]);
    const outLbl = document.createElement("span");
    applyClasses(outLbl, ["blk-tool-lbl"]);
    outLbl.textContent = "OUT";
    outRow.appendChild(outLbl);
    const outEl = document.createElement("pre");
    applyClasses(outEl, ["blk-tool-output"]);
    outRow.appendChild(outEl);
    outRow.hidden = true;
    body.appendChild(outRow);
    el.appendChild(body);
    el.open = true;

    if (hasResult) {
      pairToolResult(el, opts.result);
    }
    return el;
  }

  function renderToolResultBlock(ev, opts) {
    if (opts?.callNode) {
      return pairToolResult(opts.callNode, ev);
    }
    const block = ev?.block || {};
    const statusKey = block.ok === false || block.is_error === true ? "error" : "success";
    const el = document.createElement("details");
    applyClasses(el, ["blk-card", "blk-tool-result", "rail-track", "blk-settled"]);
    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = "tool_result";
    if (block.call_id) el.dataset.callId = String(block.call_id);
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);
    el.dataset.status = statusKey;
    if (typeof el.setAttribute === "function") el.setAttribute("data-status", statusKey);

    const summary = document.createElement("summary");
    applyClasses(summary, ["blk-tool-summary"]);
    const dot = document.createElement("span");
    setToolStatusDot(dot, block.ok === false || block.is_error === true ? "err" : "ok");
    summary.appendChild(dot);
    const statusLabel = document.createElement("span");
    applyClasses(statusLabel, ["blk-status-label"]);
    statusLabel.textContent = STATUS_LABEL[statusKey];
    summary.appendChild(statusLabel);

    const toolName = String(block.name || block.tool || "").trim();
    if (toolName) {
      const nameEl = document.createElement("span");
      applyClasses(nameEl, ["blk-tool-name"]);
      nameEl.textContent = humanizeToolName(toolName);
      summary.appendChild(nameEl);
    }
    const rawPreview = String(block.output ?? block.text ?? block.content ?? block.error ?? "").replace(/\s+/g, " ").trim();
    if (rawPreview) {
      const descEl = document.createElement("span");
      applyClasses(descEl, ["blk-tool-desc"]);
      descEl.textContent = rawPreview.slice(0, 120);
      summary.appendChild(descEl);
    }
    el.appendChild(summary);

    const body = document.createElement("div");
    applyClasses(body, ["blk-tool-body"]);
    const outEl = document.createElement("pre");
    applyClasses(outEl, ["blk-tool-output"]);
    body.appendChild(outEl);
    el.appendChild(body);

    return pairToolResult(el, ev);
  }

  function updateToolGroup(groupNode) {
    if (!groupNode) return groupNode;
    const callNodes = groupNode.querySelectorAll ? groupNode.querySelectorAll(".blk-tool-call") : [];
    const total = callNodes.length;
    let runningCount = 0;
    let errCount = 0;

    for (let i = 0; i < callNodes.length; i++) {
      const node = callNodes[i];
      const isRunning = (node.classList && (node.classList.contains("blk-live") || node.querySelector?.(".blk-status-running"))) ||
        (typeof node.className === "string" && node.className.includes("blk-live"));
      const isErr = (node.querySelector && node.querySelector(".blk-status-err")) || false;

      if (isRunning) runningCount++;
      if (isErr) errCount++;
    }

    const summaryEl = groupNode.querySelector ? groupNode.querySelector(".blk-tool-calls-summary") : null;
    if (summaryEl) {
      if (runningCount > 0) {
        summaryEl.textContent = `Running ${runningCount} ${runningCount === 1 ? "tool" : "tools"}…`;
      } else {
        summaryEl.textContent = `Ran ${total} ${total === 1 ? "tool" : "tools"}`;
      }
    }

    const groupStatus = runningCount > 0 ? "running" : (errCount > 0 ? "error" : "success");
    groupNode.dataset.status = groupStatus;
    if (typeof groupNode.setAttribute === "function") groupNode.setAttribute("data-status", groupStatus);

    if (typeof groupNode.setAttribute === "function") groupNode.setAttribute("aria-busy", runningCount > 0 ? "true" : "false");
    if (runningCount > 0 || errCount > 0) {
      groupNode.open = true;
    } else {
      groupNode.open = false;
    }

    if (runningCount === 0) {
      if (groupNode.classList && typeof groupNode.classList.replace === "function") {
        groupNode.classList.replace("blk-live", "blk-settled");
      } else if (groupNode.classList) {
        groupNode.classList.remove("blk-live");
        groupNode.classList.add("blk-settled");
      }
      if (groupNode.className && typeof groupNode.className === "string") {
        groupNode.className = groupNode.className.replace(/\bblk-live\b/g, "blk-settled");
      }
    } else {
      if (groupNode.classList && typeof groupNode.classList.replace === "function") {
        groupNode.classList.replace("blk-settled", "blk-live");
      } else if (groupNode.classList) {
        groupNode.classList.remove("blk-settled");
        groupNode.classList.add("blk-live");
      }
      if (groupNode.className && typeof groupNode.className === "string") {
        groupNode.className = groupNode.className.replace(/\bblk-settled\b/g, "blk-live");
      }
    }

    return groupNode;
  }

  function renderToolGroup(items, opts) {
    const list = Array.isArray(items) ? items : [];
    const el = document.createElement("details");
    applyClasses(el, ["blk-card", "blk-tool-calls", "ai-tool-calls", "rail-track", "blk-live"]);
    if (typeof el.setAttribute === "function") el.setAttribute("aria-busy", "true");
    el.dataset.blockType = "tool_calls";

    const summary = document.createElement("summary");
    applyClasses(summary, ["blk-tool-calls-summary"]);
    el.appendChild(summary);

    const bodyList = document.createElement("div");
    applyClasses(bodyList, ["blk-tool-calls-list"]);
    el.appendChild(bodyList);

    for (let i = 0; i < list.length; i++) {
      const item = list[i];
      let node;
      if (item && item.tagName) {
        node = item;
      } else {
        node = renderToolCallBlock(item, opts);
      }
      bodyList.appendChild(node);
    }

    updateToolGroup(el);
    return el;
  }

  function groupToolSteps(elements) {
    if (!Array.isArray(elements)) return [];
    const result = [];
    let currentGroup = [];

    function flushGroup() {
      if (currentGroup.length === 1) {
        result.push(currentGroup[0]);
      } else if (currentGroup.length > 1) {
        result.push(renderToolGroup(currentGroup));
      }
      currentGroup = [];
    }

    for (let i = 0; i < elements.length; i++) {
      const el = elements[i];
      const isToolCall = el && ((el.classList && el.classList.contains("blk-tool-call")) ||
        (el.dataset && el.dataset.blockType === "tool_call"));

      if (isToolCall) {
        currentGroup.push(el);
      } else {
        flushGroup();
        result.push(el);
      }
    }
    flushGroup();
    return result;
  }

  function renderToolCallsBlock(ev, opts) {
    const block = ev?.block || {};
    const steps = block.steps || block.calls || [];
    const group = renderToolGroup(steps, opts);
    if (ev?.id) group.dataset.eventId = String(ev.id);
    group.dataset.blockType = "tool_calls";
    if (ev?.seq != null) group.dataset.seq = String(ev.seq);
    return group;
  }

  function collapseOneLine(value, maxLen) {
    const text = String(value == null ? "" : value).replace(/\s+/g, " ").trim();
    const limit = maxLen > 0 ? maxLen : 120;
    return text.length > limit ? `${text.slice(0, limit - 1)}…` : text;
  }

  function pathBasename(value) {
    const parts = String(value == null ? "" : value).split(/[\\/]/);
    return parts.length ? parts[parts.length - 1] : "";
  }

  function summarizeStep(ev) {
    const block = ev && ev.block ? ev.block : (ev || {});
    const type = String(block.type || "unknown");
    let summary;
    if (type === "thinking") {
      const redacted = block.kind === "redacted" || (block.signature && !block.text);
      if (redacted) {
        summary = "Thinking (redacted)";
      } else if (block.duration_ms != null && !isNaN(block.duration_ms)) {
        summary = `Thought for ${Math.round(Number(block.duration_ms) / 1000)}s`;
      } else {
        summary = "Thinking";
      }
    } else if (type === "tool_call") {
      const name = collapseOneLine(block.name || block.tool || "tool", 40) || "tool";
      const rawArgs = formatToolArgs(block.args ?? block.input ?? block.arguments)
        .replace(/\\r/g, " ").replace(/\\n/g, " ");
      const args = collapseOneLine(rawArgs, 60);
      summary = args ? `${name}(${args})` : name;
    } else if (type === "tool_calls") {
      const calls = Array.isArray(block.steps) ? block.steps : (Array.isArray(block.calls) ? block.calls : []);
      const count = calls.length || 1;
      summary = count === 1 ? "Ran 1 tool" : `Ran ${count} tools`;
    } else if (type === "edit") {
      const file = pathBasename(block.path ?? block.file ?? block.filename ?? "");
      const added = block.added ?? block.additions ?? block.insertions ?? 0;
      const removed = block.removed ?? block.deletions ?? 0;
      summary = file ? `${file} +${added}/-${removed}` : `+${added}/-${removed}`;
    } else if (type === "text") {
      const lines = String(block.text == null ? "" : block.text).split(/\r?\n/);
      let first = "";
      for (let i = 0; i < lines.length; i++) {
        if (lines[i].trim()) {
          first = lines[i];
          break;
        }
      }
      summary = collapseOneLine(first, 80) || "text";
    } else {
      summary = type;
    }
    return collapseOneLine(summary, 120);
  }

  function summarizeTurnSteps(stepsOrTurn) {
    let steps = stepsOrTurn;
    if (!Array.isArray(steps)) {
      const block = steps && steps.block ? steps.block : (steps || {});
      steps = Array.isArray(block.steps) ? block.steps : (Array.isArray(block.calls) ? block.calls : []);
    }
    if (!steps.length) return "";
    const counts = Object.create(null);
    const order = ["thought", "tool", "edit", "message", "other"];
    const labels = {
      thought: ["Thought", "Thoughts"],
      tool: ["tool", "tools"],
      edit: ["edit", "edits"],
      message: ["message", "messages"],
      other: ["other", "others"],
    };
    for (let i = 0; i < steps.length; i++) {
      const step = steps[i];
      const block = step && step.block ? step.block : (step || {});
      const domType = step && step.dataset ? step.dataset.blockType : null;
      const type = String(block.type || domType || "unknown");
      let key = "other";
      let weight = 1;
      if (type === "thinking") {
        key = "thought";
      } else if (type === "tool_call") {
        key = "tool";
      } else if (type === "tool_calls") {
        key = "tool";
        const calls = Array.isArray(block.steps) ? block.steps : (Array.isArray(block.calls) ? block.calls : []);
        weight = calls.length || 1;
      } else if (type === "edit") {
        key = "edit";
      } else if (type === "text") {
        key = "message";
      }
      counts[key] = (counts[key] || 0) + weight;
    }
    const parts = [];
    for (let i = 0; i < order.length; i++) {
      const key = order[i];
      const count = counts[key] || 0;
      if (!count) continue;
      if (key === "thought" && count === 1) {
        parts.push("Thought");
      } else {
        parts.push(`${count} ${count === 1 ? labels[key][0] : labels[key][1]}`);
      }
    }
    return collapseOneLine(parts.join(" · "), 120);
  }

  api.registerRenderer("tool_call", renderToolCallBlock);
  api.registerRenderer("tool_result", renderToolResultBlock);
  api.registerRenderer("tool_calls", renderToolCallsBlock);
  api.registerRenderer("question", renderQuestionBlock);

  Object.assign(api, {
    SPIN_SECONDS,
    PENDING_PULSE_SECONDS,
    RING_RADIUS,
    STATUS_LABEL,
    formatToolArgs,
    parseToolName,
    mcpParts,
    mcpServerLabel,
    humanizeToolName,
    mcpArgSummary,
    shortToolDesc,
    formatToolIn,
    applyClasses,
    setToolStatusDot,
    extractBlobSha,
    pairToolResult,
    renderToolCallBlock,
    renderMcpToolCall,
    renderToolResultBlock,
    renderQuestionBlock,
    questionBlockFrom,
    normalizeQuestion,
    answersFromText,
    updateToolGroup,
    renderToolGroup,
    groupToolSteps,
    renderToolCallsBlock,
    collapseOneLine,
    pathBasename,
    summarizeStep,
    summarizeTurnSteps,
  });

  return api;
});
