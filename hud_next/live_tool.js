/* Subway Live Tool streaming renderer.
 *
 * `window.SubwayLiveTool`:
 *   - renderPartialTool(doc, ev)  -> create a live streaming tool card node
 *   - updatePartialTool(node, ev) -> update an existing card node in place
 *
 * Partial events look like:
 *   { type:"tool_call", id, tool, args_partial, input, streaming:true, raw_input }
 *
 * Edit/Write tools render an incremental live diff; shell tools stream the
 * command line.  On a final committed `tool_call` (streaming not true) the
 * streaming flag is cleared; no duplicate card is produced.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  } else {
    root.SubwayLiveTool = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const EDIT_TOOLS = new Set([
    "edit_file", "Edit", "edit",
    "write_file", "Write", "write",
    "replace_file_content", "replace", "apply_patch", "str_replace",
    "str_replace_editor", "create_file", "NotebookEdit",
  ]);
  const WRITE_TOOLS = new Set(["write_file", "Write", "write", "create_file", "replace_file_content"]);
  const SHELL_TOOLS = new Set(["Bash", "run_command", "shell", "exec", "execute", "run_shell", "terminal", "CommandLine"]);

  function esc(s) {
    if (s == null) return "";
    return String(s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function str(v) { return v == null ? "" : String(v); }

  function toolName(ev) {
    return str(ev.tool || ev.name || (ev.block && (ev.block.tool || ev.block.name)) || ev.tool_name || "tool");
  }

  function isEditTool(tool) { return EDIT_TOOLS.has(tool); }
  function isWriteTool(tool) { return WRITE_TOOLS.has(tool); }
  function isShellTool(tool) { return SHELL_TOOLS.has(tool); }

  /* JS mirror of backend extract_partial_tool_args for raw (possibly incomplete) JSON. */
  function extractPartialArgs(raw) {
    const out = {};
    if (raw == null) return out;
    if (typeof raw === "object") return argsOf({ input: raw });
    let s = String(raw);
    if (!s) return out;
    try { const p = JSON.parse(s); if (p && typeof p === "object") return argsOf({ input: p }); } catch (_) {}
    const KEYS = {
      path: ["path", "file_path", "filePath", "file", "filename"],
      old_string: ["old_string", "old_str", "old", "Target", "target", "oldText", "old_text"],
      new_string: ["new_string", "new_str", "new", "Replacement", "replacement", "newText", "new_text"],
      content: ["content", "Content", "contents", "body"],
      command: ["command", "CommandLine", "command_line", "cmd", "script"],
    };
    function readStr(str, start) {
      let i = start + 1, buf = "";
      while (i < str.length) {
        const c = str[i];
        if (c === '"') return { value: buf, terminated: true };
        if (c === "\\") {
          if (i + 1 < str.length) {
            const e = str[i + 1]; i += 2;
            if (e === "n") buf += "\n"; else if (e === "t") buf += "\t"; else if (e === "r") buf += "\r";
            else if (e === "b") buf += "\b"; else if (e === "f") buf += "\f"; else if (e === "/") buf += "/";
            else if (e === "\\") buf += "\\"; else if (e === '"') buf += '"';
            else if (e === "u") { const h = str.substr(i, 4); if (/^[0-9a-fA-F]{4}$/.test(h)) { buf += String.fromCharCode(parseInt(h, 16)); i += 4; } }
            else buf += e;
            continue;
          }
          break;
        }
        buf += c; i++;
      }
      return { value: buf, terminated: false };
    }
    for (const canon in KEYS) {
      for (const alias of KEYS[canon]) {
        const needle = JSON.stringify(alias);
        let pos = 0, idx;
        let found = null;
        while ((idx = s.indexOf(needle, pos)) >= 0) {
          let j = idx + needle.length;
          while (j < s.length && /\s/.test(s[j])) j++;
          if (j < s.length && s[j] === ":") {
            let k = j + 1; while (k < s.length && /\s/.test(s[k])) k++;
            if (k < s.length && s[k] === '"') { found = readStr(s, k); break; }
          }
          pos = idx + needle.length;
        }
        if (found) { out[canon] = found.value; if (alias !== canon) out[alias] = found.value; break; }
      }
    }
    return out;
  }

  function argsOf(ev) {
    const a = {};
    if (ev.input && typeof ev.input === "object") Object.assign(a, ev.input);
    if (ev.args_partial && typeof ev.args_partial === "object") Object.assign(a, ev.args_partial);
    if (ev.args && typeof ev.args === "object") Object.assign(a, ev.args);
    if (ev.block) {
      const b = ev.block;
      if (b.input && typeof b.input === "object") Object.assign(a, b.input);
      if (b.args && typeof b.args === "object") Object.assign(a, b.args);
    }
    // raw (possibly incomplete) JSON input string -> recover partial args
    if (ev.raw_input != null) { const rp = extractPartialArgs(ev.raw_input); for (const k in rp) { if (a[k] == null) a[k] = rp[k]; } }
    // scalar aliases
    const pick = (k, aliases) => {
      if (a[k] != null) return;
      for (const al of aliases) { if (a[al] != null) { a[k] = a[al]; return; } }
    };
    pick("path", ["file_path", "filePath", "file", "filename"]);
    pick("old_string", ["old_str", "old", "Target", "target", "oldText", "old_text"]);
    pick("new_string", ["new_str", "new", "Replacement", "replacement", "newText", "new_text"]);
    pick("content", ["Content", "contents", "body"]);
    pick("command", ["CommandLine", "command_line", "cmd", "script"]);
    return a;
  }

  /* Minimal line-based unified diff. Returns array of {type, text}.
   * type: "add" | "del" | "ctx".  Incremental & safe on partial strings. */
  function diffLines(oldText, newText) {
    const a = splitLines(oldText);
    const b = splitLines(newText);
    // simple LCS on lines for small inputs; naive fallback for big ones
    const n = a.length, m = b.length;
    const lines = [];
    if (n * m > 250000) {
      for (const l of a) lines.push({ type: "del", text: l });
      for (const l of b) lines.push({ type: "add", text: l });
      return lines;
    }
    const dp = [];
    for (let i = 0; i <= n; i++) { dp[i] = new Array(m + 1).fill(0); }
    for (let i = n - 1; i >= 0; i--) {
      for (let j = m - 1; j >= 0; j--) {
        dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    let i = 0, j = 0;
    while (i < n && j < m) {
      if (a[i] === b[j]) { lines.push({ type: "ctx", text: a[i] }); i++; j++; }
      else if (dp[i + 1][j] >= dp[i][j + 1]) { lines.push({ type: "del", text: a[i] }); i++; }
      else { lines.push({ type: "add", text: b[j] }); j++; }
    }
    while (i < n) { lines.push({ type: "del", text: a[i] }); i++; }
    while (j < m) { lines.push({ type: "add", text: b[j] }); j++; }
    return lines;
  }

  function splitLines(s) {
    s = str(s);
    if (s === "") return [];
    return s.split("\n");
  }

  function diffHtml(lines) {
    const out = [];
    for (const ln of lines) {
      let sign = " ";
      let cls = "diff-ctx";
      if (ln.type === "add") { sign = "+"; cls = "diff-add"; }
      else if (ln.type === "del") { sign = "-"; cls = "diff-del"; }
      out.push(`<span class="${cls}">${esc(sign + ln.text)}</span>`);
    }
    return out.join("\n");
  }

  function pathOf(args) { return str(args.path || args.file_path || args.file || args.filename); }

  /* Build the inner HTML for a streaming card body. */
  function bodyHtml(tool, args, rawInput) {
    if (isShellTool(tool)) {
      const cmd = str(args.command != null ? args.command : (args.CommandLine != null ? args.CommandLine : args.cmd));
      return `<div class="live-tool-row live-tool-cmd"><span class="live-tool-label">cmd</span>` +
        `<pre class="live-tool-command">${esc(cmd)}</pre></div>`;
    }
    if (isEditTool(tool)) {
      const path = esc(pathOf(args));
      let diff;
      if (isWriteTool(tool)) {
        const content = str(args.content != null ? args.content : (args.Content != null ? args.Content : args.new_string));
        diff = diffLines("", content);
      } else {
        diff = diffLines(str(args.old_string != null ? args.old_string : (args.Target != null ? args.Target : "")),
                         str(args.new_string != null ? args.new_string : (args.Replacement != null ? args.Replacement : "")));
      }
      return `<div class="live-tool-row live-tool-path" data-path="${path}">${path}</div>` +
        `<pre class="live-diff" data-streaming-diff="true">${diffHtml(diff)}</pre>`;
    }
    const raw = str(rawInput);
    return `<pre class="live-tool-args">${esc(raw)}</pre>`;
  }

  function rawInputOf(ev) {
    if (ev.raw_input != null) return str(ev.raw_input);
    if (ev.raw != null) return str(ev.raw);
    // reconstruct from args
    try { return JSON.stringify(argsOf(ev)); } catch (_) { return ""; }
  }

  function streamingOf(ev) { return !(ev.streaming === false); }

  function applyCard(node, ev) {
    const tool = toolName(ev);
    const args = argsOf(ev);
    const streaming = streamingOf(ev);
    node.classList.add("blk-card", "blk-tool-call", "live-tool-card");
    node.setAttribute("data-streaming", streaming ? "true" : "false");
    node.setAttribute("data-tool", tool);
    if (ev.id != null) node.setAttribute("data-event-id", str(ev.id));
    node.dataset.streaming = streaming ? "true" : "false";
    node.dataset.tool = tool;
    if (ev.id != null) node.dataset.eventId = str(ev.id);
    node.dataset.blockType = "tool_call";
    const kind = isEditTool(tool) ? "edit" : (isShellTool(tool) ? "shell" : "tool");
    node.setAttribute("data-live-kind", kind);

    const header = `<div class="live-tool-head">` +
      `<span class="blk-status-dot live-tool-dot" aria-hidden="true"></span>` +
      `<span class="live-tool-name">${esc(tool)}</span>` +
      (pathOf(args) ? `<span class="live-tool-path-head">${esc(pathOf(args))}</span>` : "") +
      `<span class="live-tool-streaming">${streaming ? "streaming" : ""}</span>` +
      `</div>`;
    const body = `<div class="live-tool-body">${bodyHtml(tool, args, rawInputOf(ev))}</div>`;
    node.innerHTML = header + body;
    return node;
  }

  function renderPartialTool(doc, ev) {
    doc = doc || (typeof document !== "undefined" ? document : null);
    if (!doc) throw new Error("renderPartialTool requires a DOM document");
    ev = ev || {};
    const node = doc.createElement("article");
    node.className = "";
    return applyCard(node, Object.assign({}, ev, { streaming: ev.streaming !== false }));
  }

  function updatePartialTool(node, ev) {
    if (!node) return node;
    ev = ev || {};
    return applyCard(node, ev);
  }

  /* Clear the streaming state when a final committed `tool_call` arrives.
   * Returns true if `node` was a live streaming card for the same id. */
  function reconcileCommittedTool(node, ev) {
    if (!node) return false;
    if (ev && ev.id != null && node.getAttribute && node.getAttribute("data-event-id") != null) {
      if (str(ev.id) !== str(node.getAttribute("data-event-id"))) return false;
    }
    updatePartialTool(node, Object.assign({}, ev, { streaming: false }));
    return true;
  }

  return {
    renderPartialTool,
    updatePartialTool,
    reconcileCommittedTool,
    extractDiffLines: diffLines,
    isEditTool,
    isShellTool,
    isWriteTool,
    EDIT_TOOLS: Array.from(EDIT_TOOLS),
    SHELL_TOOLS: Array.from(SHELL_TOOLS),
  };
});
