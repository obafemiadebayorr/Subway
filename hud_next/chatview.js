/* chatview.js: lays rendered Manifest blocks out as a conversation.
   User messages sit right, agent replies left under a small provider avatar, and the steps between
   (tools, thinking, Subway actions) sit in a narrow middle column, grouped per turn into one
   collapsible trace. Spawn/mail/wake blocks stay visible as badges. Pure DOM; node-testable. */
(function () {
  "use strict";

  const BADGE_TYPES = new Set(["worker", "thread_spawn", "delegation", "mail", "wake", "report", "routing",
    "iteration", "thread_lifecycle", "land", "permission", "question", "plan", "tasks", "task"]);
  /* Full-width conversation events: a compaction boundary, a continuation summary, a spawned
     child thread, and a principal/handoff turn keep their own row instead of folding into the
     collapsible steps trace. A cross-provider handoff then reads as one joined pill, not a
     "2 steps principal, handoff" accordion. */
  const EVENT_TYPES = new Set(["compact", "summary", "child_thread", "thread_digest",
    "decision", "patch", "citations", "media_preview", "timeline_marker", "principal", "handoff"]);
  const SPAWN_TOOLS = /^(spin_worker|spin_thread|spin_batch|spin_swarm|spin|run_concurrent|send_note|thread_send|post_mail|instruct_worker|reply_note)$/;

  function mk(doc, tag, cls, text) {
    const n = doc.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = String(text);
    return n;
  }

  function formatEventTime(ts) {
    const sec = tsSec(ts);
    if (sec == null || sec <= 0) return "";
    const d = new Date(sec * 1000);
    if (isNaN(d.getTime())) return "";
    try {
      return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    } catch (_e) {
      return "";
    }
  }
  function dayKey(sec) {
    const d = new Date(sec * 1000);
    if (isNaN(d.getTime())) return "";
    const y = d.getFullYear(), m = String(d.getMonth() + 1).padStart(2, "0"), day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }
  function dayLabel(sec) {
    const d = new Date(sec * 1000);
    if (isNaN(d.getTime())) return "";
    const now = new Date();
    const key = dayKey(sec);
    if (key === dayKey(now.getTime() / 1000)) return "Today";
    const yest = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
    if (key === dayKey(yest.getTime() / 1000)) return "Yesterday";
    try {
      const opts = { weekday: "short", month: "short", day: "numeric" };
      if (d.getFullYear() !== now.getFullYear()) opts.year = "numeric";
      return d.toLocaleDateString([], opts);
    } catch (_e) {
      return key;
    }
  }
  function dateSep(doc, sec) {
    const sep = mk(doc, "div", "cv-date-sep");
    sep.setAttribute("role", "separator");
    const k = dayKey(sec);
    if (k) sep.setAttribute("data-day", k);
    sep.appendChild(mk(doc, "span", "", dayLabel(sec)));
    return sep;
  }
  function maybeDateSep(doc, wrap, st, ev) {
    const sec = tsSec(ev && ev.ts);
    if (sec == null || sec <= 0) return false;
    const k = dayKey(sec);
    if (!k || k === st.lastDay) return false;
    st.lastDay = k;
    wrap.appendChild(dateSep(doc, sec));
    return true;
  }

  const COPY_TEXT = new Map();
  const COPIED = new Set();
  // In-IDE browsers (webviews) often refuse the async clipboard API, and a fallback run after
  // its rejection has lost the click's user activation. So copy synchronously inside the click
  // first; the async API is the second try; if both are refused, select the message so the
  // user's own Cmd/Ctrl+C copies it.
  function execCopy(text) {
    const d = globalThis.document;
    if (!d || !d.body || typeof d.execCommand !== "function") return false;
    const ta = d.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "0";
    ta.style.opacity = "0";
    d.body.appendChild(ta);
    ta.focus();
    ta.select();
    let ok = false;
    try { ok = !!d.execCommand("copy"); } catch (_e) { ok = false; }
    ta.remove();
    return ok;
  }
  function selectMessage(btn) {
    try {
      const row = btn.closest(".cv-reply, .cv-row");
      const msg = row && row.querySelector(".hp-msg");
      const sel = globalThis.getSelection && globalThis.getSelection();
      if (!msg || !sel) return false;
      const r = globalThis.document.createRange();
      r.selectNodeContents(msg);
      sel.removeAllRanges();
      sel.addRange(r);
      return true;
    } catch (_e) { return false; }
  }
  function copyText(text) {
    if (execCopy(text)) return Promise.resolve(true);
    const nav = globalThis.navigator;
    if (nav && nav.clipboard && typeof nav.clipboard.writeText === "function") {
      try { return nav.clipboard.writeText(text).then(() => true, () => false); } catch (_e) { /* fall through */ }
    }
    return Promise.resolve(false);
  }
  function onCopyClick(e) {
    const btn = e.target && e.target.closest ? e.target.closest(".cv-footer-copy[data-copy-key]") : null;
    if (!btn) return;
    e.preventDefault();
    const key = btn.getAttribute("data-copy-key");
    copyText(COPY_TEXT.get(key) || "").then((ok) => {
      const label = ok ? "Copied" : (selectMessage(btn) ? "Selected: press \u2318C / Ctrl+C" : "Copy failed");
      COPIED.add(key);
      for (const b of globalThis.document.querySelectorAll(".cv-footer-copy[data-copy-key]")) {
        if (b.getAttribute("data-copy-key") === key) b.textContent = label;
      }
      setTimeout(() => {
        COPIED.delete(key);
        for (const b of globalThis.document.querySelectorAll(".cv-footer-copy[data-copy-key]")) {
          if (b.getAttribute("data-copy-key") === key) b.textContent = "Copy";
        }
      }, ok ? 1500 : 4000);
    });
  }
  if (globalThis.document && typeof globalThis.document.addEventListener === "function" && !globalThis.__cvCopyBound) {
    globalThis.__cvCopyBound = true;
    globalThis.document.addEventListener("click", onCopyClick);
  }
  function footer(doc, ev, isUser, copyText) {
    const f = mk(doc, "div", "cv-footer");
    f.setAttribute("data-slot", "message-footer");
    f.setAttribute("data-align", isUser ? "end" : "start");
    if (ev && ev.thread) f.setAttribute("data-thread", String(ev.thread));
    const fmt = (globalThis.SubwayBlocksText || {}).formatEventTime || formatEventTime;
    const tsText = fmt(ev && ev.ts);
    if (tsText) {
      const t = mk(doc, "time", "cv-footer-time", tsText);
      const sec = tsSec(ev && ev.ts);
      if (sec != null && sec > 0) {
        const d = new Date(sec * 1000);
        if (!isNaN(d.getTime())) {
          try { t.setAttribute("datetime", d.toISOString()); } catch (_e) {}
          try { t.setAttribute("title", d.toLocaleString()); } catch (_e) {}
        }
      }
      f.appendChild(t);
    }
    if (!isUser && ev && ev.model) {
      f.appendChild(mk(doc, "span", "cv-footer-model", ev.model));
    }
    // The chat re-renders on every streamed write, so a listener on this node would be lost
    // and its "Copied" label reset: one delegated handler reads the text by event id instead.
    const key = String((ev && (ev.id || ev.seq)) || "");
    COPY_TEXT.set(key, copyText != null ? String(copyText) : String((ev && ev.block && ev.block.text) || ""));
    const copy = mk(doc, "button", "cv-footer-copy", COPIED.has(key) ? "Copied" : "Copy");
    copy.type = "button";
    copy.setAttribute("aria-label", "Copy message");
    copy.setAttribute("data-copy-key", key);
    f.appendChild(copy);
    return f;
  }
  // Injected system turns (task notifications, Stop-hook relays, system reminders) are not the
  // user's words: show them as one small muted notice row instead of a user bubble.
  const SYS_TURN = /^\s*(<task-notification>|<system-reminder>|&lt;task-notification&gt;|\[SYSTEM NOTIFICATION|Stop hook blocking error)/;
  // Claude's compaction summary and Devin's internal "Conversation to summarize:" prompt arrive as user records.
  const COMPACT_SUMMARY = /^\s*(This session is being continued from a previous conversation|Conversation to summarize:\s*\n===\s*MESSAGE\s+\d+)/;
  function compactNotice(doc, raw) {
    const isDevinDump = /^\s*Conversation to summarize:/i.test(raw);
    let body = raw.replace(/<system-reminder>[\s\S]*?<\/system-reminder>/g, "")
      .replace(/^\s*This session is being continued[^\n]*\n?/, "").replace(/\n{3,}/g, "\n\n").trim();
    if (body.length > 16000) body = body.slice(0, 16000) + "\n\n… (truncated — internal compaction transcript)";
    const d = mk(doc, "details", "cv-notice cv-notice-compact");
    const s = mk(doc, "summary", "cv-notice-sum");
    s.appendChild(mk(doc, "span", "cv-notice-kind", "summary"));
    s.appendChild(mk(doc, "span", "cv-notice-text", isDevinDump
      ? "Internal compaction prompt · collapsed transcript"
      : "Compaction summary · continued from the earlier conversation"));
    d.appendChild(s);
    if (body) d.appendChild(mk(doc, "div", "cv-notice-body", body));
    return d;
  }
  // A provider switch sends the new provider a seed: a "[SUBWAY: this conversation ...]" preamble
  // (repo state, the turns it missed) and the user's own message last. Show the preamble as a
  // collapsible notice and the user's message as their bubble.
  // A primer handoff (providers without a transplant adapter) opens "[SUBWAY CONTEXT HANDOFF from X (id)]".
  const HANDOFF_SEED = /^\s*\[SUBWAY(?:: this conversation ([^\]]*)| CONTEXT HANDOFF from ([^\]]*?)(?: \([^)\]]*\))?)\]/;
  function handoffNotice(doc, raw) {
    const m = raw.match(HANDOFF_SEED) || [];
    const head = m[1] || (m[2] ? "moved here from " + m[2] : "moved");
    const um = raw.lastIndexOf("\nUser message: ");
    let pre = raw, msg = "";
    if (um >= 0) { pre = raw.slice(0, um); msg = raw.slice(um + 15); }
    else { const cut = raw.lastIndexOf("\n\n"); if (cut > 0) { pre = raw.slice(0, cut); msg = raw.slice(cut + 2); } }
    const d = mk(doc, "details", "cv-notice cv-notice-compact");
    const s = mk(doc, "summary", "cv-notice-sum");
    s.appendChild(mk(doc, "span", "cv-notice-kind", "handoff"));
    s.appendChild(mk(doc, "span", "cv-notice-text", "This conversation " + head));
    d.appendChild(s);
    const body = pre.replace(HANDOFF_SEED, "").replace(/\n{3,}/g, "\n\n").trim();
    if (body) d.appendChild(mk(doc, "div", "cv-notice-body", body));
    d._userText = msg.trim();
    return d;
  }
  function userAfterNotice(doc, sn, ev) {
    if (!sn || !sn._userText) return null;
    const row = mk(doc, "div", "cv-row cv-user");
    row.appendChild(mk(doc, "div", "hp-msg cv-user-text", sn._userText));
    row.appendChild(footer(doc, ev, true, sn._userText));
    return row;
  }
  // An agent's own system message, e.g. "[Message] timestamp=... sender=system ... content=[Notice] ...".
  const AGENT_SYS_MSG = /^\s*\[Message\][^\n]*?content=/;
  function sysNotice(doc, b, isSystem) {
    let raw = String((b && b.text) || "");
    if (COMPACT_SUMMARY.test(raw)) return compactNotice(doc, raw);
    if (HANDOFF_SEED.test(raw)) return handoffNotice(doc, raw);
    if (AGENT_SYS_MSG.test(raw)) raw = "[SUBWAY SYSTEM] " + raw.replace(AGENT_SYS_MSG, "").replace(/^\[(Notice|[A-Za-z]+)\]\s*/, "");
    else if (isSystem && !SYS_TURN.test(raw)) raw = "[SUBWAY SYSTEM] " + raw;
    if (!SYS_TURN.test(raw) && !/^\[SUBWAY [A-Z]+\]/.test(raw)) return null;
    const plain = raw.replace(/&lt;/g, "<").replace(/&gt;/g, ">")
      .replace(/<summary>[\s\S]*?<\/summary>/g, "").replace(/<\/?[a-z_-]+>/gi, "")
      .replace(/\[SYSTEM NOTIFICATION[^\]]*\][^\n]*\n?/g, "")
      .replace(/Stop hook blocking error from command "[^"]*":\s*/g, "")
      .replace(/^(This is an automated|Do NOT|No human input|Any statement).*$/gm, "")
      .replace(/\n{2,}/g, "\n").trim();
    const kind = (plain.match(/^\[(SUBWAY [A-Z]+)\]/) || [])[1] || "System";
    const body = plain.replace(/^\[SUBWAY [A-Z]+\]\s*/, "");
    const d = mk(doc, "details", "cv-notice");
    const s = mk(doc, "summary", "cv-notice-sum");
    s.appendChild(mk(doc, "span", "cv-notice-kind", kind.replace(/^SUBWAY /, "").toLowerCase()));
    s.appendChild(mk(doc, "span", "cv-notice-text", body.split("\n")[0]));
    d.appendChild(s);
    if (body.includes("\n")) d.appendChild(mk(doc, "div", "cv-notice-body", body));
    return d;
  }
  function hasClass(node, c) {
    if (!node) return false;
    if (node.classList && typeof node.classList.contains === "function") return node.classList.contains(c);
    return typeof node.className === "string" && new RegExp("\\b" + c + "\\b").test(node.className);
  }
  function tsSec(ts) {
    if (ts == null || ts === "") return null;
    const n = Number(ts);
    if (Number.isFinite(n)) return n > 1e12 ? n / 1000 : n;
    const d = Date.parse(ts);
    return Number.isNaN(d) ? null : d / 1000;
  }
  function fmtDur(s) {
    if (!(s >= 1)) return "";
    if (s < 60) return Math.round(s) + "s";
    const m = Math.floor(s / 60), r = Math.round(s % 60);
    return m < 60 ? m + "m" + (r ? " " + r + "s" : "") : Math.floor(m / 60) + "h " + (m % 60) + "m";
  }
  function argsOf(block) {
    const a = (block && (block.args || block.input || block.arguments)) || {};
    if (typeof a === "string") { try { return JSON.parse(a) || {}; } catch (_) { return {}; } }
    return a;
  }
  /* Canonical tool name aliases: map provider-specific names to HUD canonical names (case-insensitive). */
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
    grep: 'Grep',
    glob: 'Glob',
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
  /* A provider's own notice (usage limit, API error, Claude's "<synthetic>" turns) is not a
     reply from the model: it renders as a system notice, like Subway's own. */
  const NOTICE_TEXT = /^(You've hit your|API Error|Request timed out|Credit balance is too low|ActionRequiredError|usage limit)/i;
  function providerNotice(ev, b) {
    const meta = ev.meta || {};
    return ev.model === "<synthetic>" || !!(b.notice || b.is_error || b.isApiErrorMessage || meta.is_error || meta.isApiErrorMessage)
      || NOTICE_TEXT.test(String(b.text || "").trim());
  }
  /* Other providers' own block types, mapped once onto the shapes both layout paths draw:
     error / config_change -> a system notice, task_list -> the todo card, meta -> hidden. */
  const HIDDEN_BLOCKS = new Set(["session_meta", "meta", "step_start", "step_finish", "step-start", "step-finish"]);
  function providerBlock(b) {
    if (!b || !b.type) return b;
    if (HIDDEN_BLOCKS.has(b.type)) return null;
    if (b.type === "compaction" || b.type === "compact_boundary") return Object.assign({}, b, { type: "compact" });
    if (b.type === "error") {
      const msg = String(b.message || b.error || b.text || b.stop_reason || "The provider reported an error");
      return { type: "text", text: "Error: " + msg, notice: true };
    }
    if (b.type === "config_change") {
      const bits = [b.model && "model " + b.model, (b.effort || b.level) && "effort " + (b.effort || b.level)].filter(Boolean);
      const what = String(b.kind || "settings").replace(/[_-]+/g, " ");
      return { type: "text", text: "Changed " + what + (bits.length ? ": " + bits.join(", ") : ""), notice: true };
    }
    if (b.type === "system" && b.text) return { type: "text", text: String(b.text), notice: true };
    if (b.type === "task_list") {
      const todos = b.items || b.todos || b.plan || [];
      return { type: "tool_call", tool: "TodoWrite", origin_tool: "native", args: { todos: Array.isArray(todos) ? todos : [] } };
    }
    return b;
  }
/* ---------- defense-in-depth: raw attachment trailer cleanup ----------
   A user text event from an older cached manifest may still carry a raw
   `=== ATTACHMENTS (read these files by absolute path) ===` trailer. Strip it from
   the displayed text bubble and render inline fallback file chips for any listed
   paths when no sibling `attachment` block is already present. */
  const ATTACH_MARK = "=== ATTACHMENTS (read these files by absolute path) ===";
  const ATTACH_IMG_EXT = /\.(png|jpe?g|gif|webp|bmp|tiff?|heic|svg)$/i;
  const MIME_BY_EXT = { png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", webp: "image/webp", bmp: "image/bmp", tif: "image/tiff", tiff: "image/tiff", heic: "image/heic", svg: "image/svg+xml" };
  function isAbsPath(p) { return /^\//.test(p) || /^[A-Za-z]:[\\/]/.test(p) || /^\\\\/.test(p) || /^~\//.test(p); }
  function baseName(p) { const s = String(p || ""); const parts = s.split(/[\\/]/); return parts[parts.length - 1] || s; }
  /* Split a raw attachment trailer off `text`. Returns {text, paths}. No marker -> {text, [], }. */
  function splitAttachmentTrailer(text) {
    const s = String(text == null ? "" : text);
    const idx = s.lastIndexOf(ATTACH_MARK);  // rpartition: last marker wins
    if (idx < 0) return { text: s, paths: [] };
    const head = s.slice(0, idx);
    const tail = s.slice(idx + ATTACH_MARK.length);
    const paths = [];
    for (const raw of tail.split(/\r?\n/)) {
      let l = raw.trim(); if (!l) continue;
      if (l.startsWith("- ") || l.startsWith("* ")) l = l.slice(2).trim();
      let p = l; const m = p.match(/^(.*?)\s+\(([^()]*)\)\s*$/); if (m) p = m[1].trim();  // drop a trailing " (note)"
      if (p) paths.push(p);  // listed path -> inline fallback chip
    }
    return { text: head.replace(/\s+$/, ""), paths };
  }
  /* synthetic `attachment` block for a listed path when no real sibling attachment exists */
  function synthAttachment(it, path) {
    const name = baseName(path);
    const ext = (name.match(/\.([a-z0-9]{1,5})$/i) || [])[1] || "";
    const image = ATTACH_IMG_EXT.test(name);
    const mime = image ? (MIME_BY_EXT[ext.toLowerCase()] || ("image/" + ext.toLowerCase())) : "";
    const ev = Object.assign({}, it.ev, { block: { type: "attachment", kind: image ? "image" : "file", mime, name, size: 0, blob: "", path } });
    return { ev, node: null, result: null, key: (it.key || "") + ":attach-trailer:" + path, __syntheticAttachment: true };
  }
  function hasSiblingAttachmentBlock(items, i) {
    const list = items || []; const blockOf = (x) => (x && x.ev && x.ev.block) || {};
    const isAttachment = (x) => blockOf(x).type === "attachment";
    const isStub = (x) => { const b = blockOf(x); return b.type === "text" && x.ev && x.ev.role === "user" && IMAGE_STUB.test(String(b.text || "")); };
    const isTextBoundary = (x) => { const b = blockOf(x); return b.type === "text" && !isStub(x); };
    for (let j = i - 1; j >= 0; j--) { if (isAttachment(list[j])) return true; if (isTextBoundary(list[j])) break; }
    for (let j = i + 1; j < list.length; j++) { if (isAttachment(list[j])) return true; if (isTextBoundary(list[j])) break; }
    return false;
  }
  function setBubbleText(node, text) {
    if (!node) return;
    const body = node.querySelector ? node.querySelector(".blk-text-body") : null;
    if (body) { body.textContent = text; body._rawText = text; return; }
    if (hasClass(node, "hp-msg")) {  // homepanel fallback bubble: keep trailing controls (menu)
      const menu = node.querySelector ? node.querySelector(".hp-mmenu") : null;
      node.textContent = text; if (menu) node.appendChild(menu); return;
    }
    if (node.querySelector && node.children && node.children.length === 0) node.textContent = text;
  }
  /* normalize raw-trailer user text events: strip trailer + append synthetic fallback chips */
  function normalizeAttachmentTrailers(items) {
    const list = items || [];
    const out = [];
    for (let i = 0; i < list.length; i++) {
      const it = list[i]; const b = (it && it.ev && it.ev.block) || {};
      if (it && it.ev && it.ev.role === "user" && b.type === "text" && String(b.text || "").indexOf(ATTACH_MARK) >= 0) {
        const split = splitAttachmentTrailer(b.text);
        if (split.paths.length || split.text !== String(b.text || "")) {
          const ev = Object.assign({}, it.ev, { block: Object.assign({}, b, { text: split.text }) });
          const cleaned = Object.assign({}, it, { ev });
          setBubbleText(cleaned.node, split.text);
          if (split.paths.length && !hasSiblingAttachmentBlock(list, i)) {
            for (const path of split.paths) out.push(synthAttachment(it, path));
          }
          out.push(cleaned);
          continue;
        }
      }
      out.push(it);
    }
    return reorderUserAttachmentsBeforeText(out);
  }

  /* Attachments belong above the user message bubble. If a user `text` item is
     immediately followed by one or more user `attachment` items from the same
     user turn, move those attachments immediately BEFORE that user text.
     Never reorders across turns or across non-user items. */
  function isUserTextItem(it) { const b = (it && it.ev && it.ev.block) || {}; return !!it && !!it.ev && it.ev.role === "user" && b.type === "text"; }
  function isUserAttachmentItem(it) { const b = (it && it.ev && it.ev.block) || {}; return !!it && !!it.ev && it.ev.role === "user" && b.type === "attachment"; }
  function reorderUserAttachmentsBeforeText(items) {
    const list = items || [];
    const out = [];
    let i = 0;
    while (i < list.length) {
      const it = list[i];
      if (isUserTextItem(it)) {
        let j = i + 1;
        const atts = [];
        while (j < list.length && isUserAttachmentItem(list[j])) { atts.push(list[j]); j++; }
        if (atts.length) { for (const a of atts) out.push(a); out.push(it); i = j; continue; }
      }
      out.push(it); i++;
    }
    return out;
  }

  function providerItems(items) {
    const out = [];
    for (const it of items || []) {
      const b = it && it.ev && it.ev.block;
      const nb = providerBlock(b);
      if (nb === b) { out.push(it); continue; }
      if (!nb) continue;
      out.push(Object.assign({}, it, { ev: Object.assign({}, it.ev, { block: nb }) }));
    }
    return out;
  }
  /* Tool name as people read it: Subway [restart_hud], github [create_issue], Bash. */
  function toolParts(block) {
    const b = block || {};
    const raw = String(b.tool || b.name || "tool").trim().replace(/:+$/, "") || "tool";
    const args = argsOf(b);
    if (raw.toLowerCase() === "call_mcp_tool" && args && typeof args.ToolName === "string") {
      const srv = String(args.ServerName || "mcp");
      return { server: srv, tool: args.ToolName, subway: /^subway/.test(srv), raw };
    }
    const m = raw.match(/^mcp__(.+?)__(.+)$/);
    if (m) return { server: m[1], tool: m[2], subway: /^subway/.test(m[1]), raw };
    if (raw === "subway" && args && args.tool) return { server: "subway", tool: String(args.tool), subway: true, raw };
    const alias = TOOL_ALIAS[raw.toLowerCase()] || raw;
    return { server: '', tool: alias, subway: false, raw };
  }
  function toolLabel(block) {
    const p = toolParts(block);
    if (p.subway) return "Subway [" + p.tool + "]";
    return p.server ? p.server + " [" + p.tool + "]" : p.tool;
  }
  function provStyle(provider) {
    const S = (typeof window !== "undefined" && window.SubwayProviderStyle) || {};
    return S[provider] || null;
  }
  function avatar(doc, provider, model) {
    const s = provStyle(provider);
    const a = mk(doc, "div", "cv-avatar");
    const face = mk(doc, "span", "cv-avatar-face");
    if (s && s.src) {
      const img = doc.createElement("img");
      img.src = s.src; img.alt = ""; img.width = 16; img.height = 16;
      face.appendChild(img);
    } else {
      face.textContent = String(provider || "?").charAt(0).toUpperCase();
    }
    a.appendChild(face);
    a.appendChild(mk(doc, "span", "cv-avatar-name", (s && s.label) || provider || "Agent"));
    if (model) a.appendChild(mk(doc, "span", "cv-avatar-model", String(model)));
    return a;
  }
  const CV_WORKER_STATUS = new Map();
  let CV_WORKER_PUSH_BOUND = false;

  function cvWorkerIdFromResult(result) {
    const rb = result && result.block;
    if (!rb) return "";
    let out = rb.output;
    if (Array.isArray(out)) out = out.map((x) => (x && (x.text || x.content || "")) || "").join("\n");
    else if (out && typeof out === "object") out = out.text || out.content || JSON.stringify(out);
    if (typeof out !== "string") out = String(out || "");
    const m = out.match(/worker_[0-9a-f]{6}/i);
    return m ? m[0].toLowerCase() : "";
  }

  function cvSpawnFailed(result) {
    const rb = result && result.block;
    if (!rb) return false;
    if (rb.ok === false || rb.is_error || rb.isError) return true;
    let out = rb.output;
    if (Array.isArray(out)) out = out.map((x) => (x && (x.text || x.content || "")) || "").join("\n");
    else if (out && typeof out === "object") out = out.text || out.content || "";
    return /^\s*(<tool_use_error>|Error\b)/.test(String(out || ""));
  }

  function cvWorkerStatus(result, id) {
    if (id && CV_WORKER_STATUS.has(id)) return CV_WORKER_STATUS.get(id);
    const rb = result && result.block;
    if (!result) return "starting";
    if (rb && (rb.ok === false || rb.is_error)) return "failed";
    return "running";
  }

  function cvBindWorkerPush(doc) {
    if (CV_WORKER_PUSH_BOUND) return;
    CV_WORKER_PUSH_BOUND = true;
    if (typeof globalThis.addEventListener !== "function" || typeof globalThis.fetch !== "function") return;
    globalThis.addEventListener("subway:push", () => {
      fetch("/api/status?view=next", { cache: "no-store" })
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => {
          const workers = d ? [].concat(d.workers || [], d.history || []) : []; // finished workers move to history
          for (const w of workers) {
            if (w && w.id) CV_WORKER_STATUS.set(String(w.id).toLowerCase(), String(w.status || "running").toLowerCase());
          }
          doc.querySelectorAll(".cv-ticket[data-worker-id]").forEach((el) => {
            const id = String(el.getAttribute("data-worker-id") || "").toLowerCase();
            const st = CV_WORKER_STATUS.get(id);
            if (!st) return;
            el.dataset.status = st;
            const pill = el.querySelector(".cv-ticket-st");
            if (pill) { pill.textContent = st; pill.className = "cv-ticket-st cv-st-" + st; }
          });
        })
        .catch(() => {});
    });
  }

  /* A task event that names a worker (a worker started inside run_script, or a board update)
     shows that worker's own ticket from the Workers page, once per chat; later updates of the
     same worker are skipped (the ticket refreshes itself). undefined = not a worker task. */
  function workerTicketFor(doc, wrap, b) {
    if (!b || b.type !== "task") return undefined;
    const w = b.worker_id || b.worker || (/^worker_/.test(String(b.owner || "")) ? b.owner : "");
    const id = String((w && typeof w === "object" ? w.id : w) || "");
    const WT = typeof globalThis !== "undefined" && globalThis.SubwayWorkerTicket;
    if (!/^worker_/.test(id) || !WT || typeof WT.mount !== "function") return undefined;
    const seen = wrap.__cvTicketIds || (wrap.__cvTicketIds = new Set());
    if (seen.has(id) || (wrap.querySelector && wrap.querySelector('[data-worker-id="' + id + '"]'))) return null;
    seen.add(id);
    const host = mk(doc, "div", "cv-wq");
    WT.mount(host, { id, role: String(b.title || b.name || "Worker"), status: String(b.status || "") });
    return host;
  }
  function miniTicket(doc, block, result, evTs) {
    const a = argsOf(block);
    const id = cvWorkerIdFromResult(result);
    // A call that came back without starting a worker (an argument error, a refusal) gets no
    // ticket: the plain tool card above already shows its error.
    if (result && !id && cvSpawnFailed(result)) return null;
    const st = cvWorkerStatus(result, id);
    // The Workers page's own ticket, unchanged (hud_next/workers.js); the compact card below is
    // only for when that page's module isn't loaded (tests, other hosts).
    const WT = typeof globalThis !== "undefined" && globalThis.SubwayWorkerTicket;
    if (WT && typeof WT.mount === "function") {
      // A ticket a task event drew first moves here, to the call that started the worker.
      const prior = id && doc.querySelector ? doc.querySelector('.cv-wq[data-worker-id="' + id + '"]') : null;
      if (prior) { const row = prior.closest ? prior.closest(".cv-event") : null; (row || prior).remove(); }
      const host = mk(doc, "div", "cv-wq");
      WT.mount(host, { id: id || "", role: a.role || a.title || "Worker", provider: a.provider || "", model: a.model || "",
        effort: a.effort || "", status: st, track: a.track || "" });
      return host;
    }
    if (id) CV_WORKER_STATUS.set(id, st);
    cvBindWorkerPush(doc);

    const card = mk(doc, "div", "cv-ticket" + (id ? "" : " cv-ticket-pending"));
    if (id) card.dataset.workerId = id;
    // Lets the Workers page module swap in its own ticket once it loads.
    card.dataset.wqSeed = JSON.stringify({ id: id || "", role: a.role || a.title || "Worker", provider: a.provider || "",
      model: a.model || "", effort: a.effort || "", status: st, track: a.track || "" });
    card.dataset.status = st;
    card.setAttribute("role", "button");
    card.tabIndex = 0;
    card.setAttribute("aria-label", "Open worker " + (a.role || "worker") + " in Workers");
    const open = () => {
      if (globalThis.location) globalThis.location.hash = "#workers";
      if (id && typeof globalThis.dispatchEvent === "function" && typeof CustomEvent === "function") {
        globalThis.dispatchEvent(new CustomEvent("subway:open-worker", { detail: { id } }));
      }
    };
    if (typeof card.addEventListener === "function") card.addEventListener("click", open);
    if (typeof card.addEventListener === "function") card.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } });

    const band = mk(doc, "div", "cv-ticket-band");
    const glyph = mk(doc, "i", "cv-train");
    glyph.setAttribute("aria-hidden", "true");
    band.appendChild(glyph);
    band.appendChild(mk(doc, "span", "cv-ticket-band-label", "Worker ticket"));
    const pill = mk(doc, "span", "cv-ticket-st cv-st-" + st, st);
    band.appendChild(pill);
    card.appendChild(band);

    const body = mk(doc, "div", "cv-ticket-body");
    body.appendChild(mk(doc, "b", "cv-ticket-role", String(a.role || a.title || "Worker").slice(0, 48)));

    const modelLine = mk(doc, "span", "cv-ticket-model");
    const s = provStyle(a.provider || "");
    if (s && s.src) {
      const img = doc.createElement("img");
      img.src = s.src; img.alt = ""; img.width = 12; img.height = 12;
      modelLine.appendChild(img);
    }
    const prov = a.provider ? String(a.provider) : "";
    const model = a.model ? String(a.model) : "";
    modelLine.appendChild(mk(doc, "span", "cv-ticket-model-text", [prov, model].filter(Boolean).join(" · ")));
    body.appendChild(modelLine);

    const rail = mk(doc, "div", "cv-ticket-rail");
    rail.setAttribute("aria-hidden", "true");
    const from = mk(doc, "span", "cv-ticket-end cv-ticket-from");
    from.appendChild(mk(doc, "i", "cv-ticket-dot"));
    from.appendChild(mk(doc, "span", "cv-ticket-label", "this chat"));
    const line = mk(doc, "span", "cv-ticket-line");
    const to = mk(doc, "span", "cv-ticket-end cv-ticket-to");
    to.appendChild(mk(doc, "i", "cv-ticket-dot"));
    to.appendChild(mk(doc, "span", "cv-ticket-label", String(a.track || "main")));
    rail.appendChild(from); rail.appendChild(line); rail.appendChild(to);
    body.appendChild(rail);

    const ts = evTs || (block && block.ts) || (result && result.block && result.block.ts);
    if (ts) {
      const d = new Date(typeof ts === "number" && ts < 1e12 ? ts * 1000 : ts);
      if (!isNaN(d.getTime())) {
        body.appendChild(mk(doc, "span", "cv-ticket-meta", "Departed " + d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })));
      }
    }
    card.appendChild(body);
    return card;
  }

  /* Badge row for a call that starts or messages another agent. */
  function spawnBadge(doc, block, result, evTs) {
    const p = toolParts(block);
    if (!p.subway || !SPAWN_TOOLS.test(p.tool)) return null;
    const kind = /^spin/.test(p.tool) || p.tool === "run_concurrent" ? "spawned" : /note|mail|send|reply/.test(p.tool) ? "mail" : "steer";
    if (kind === "spawned") return miniTicket(doc, block, result, evTs);
    const a = argsOf(block);
    const row = mk(doc, "div", "cv-badges");
    const who = a.role || a.title || a.to || a.worker_id || a.chat || a.thread || "";
    const s = provStyle(a.provider || "");
    const badge = mk(doc, "span", "cv-badge");
    if (s && s.src) {
      const img = doc.createElement("img");
      img.src = s.src; img.alt = ""; img.width = 12; img.height = 12;
      badge.appendChild(img);
    }
    badge.appendChild(mk(doc, "span", "cv-badge-kind", kind));
    if (who) badge.appendChild(mk(doc, "span", "cv-badge-who", String(who).slice(0, 48)));
    if (a.model) badge.appendChild(mk(doc, "span", "cv-badge-model", String(a.model)));
    const rb = result && result.block;
    const st = !result ? "running" : (rb && (rb.ok === false || rb.is_error)) ? "failed" : "done";
    badge.appendChild(mk(doc, "span", "cv-badge-st cv-st-" + st, st));
    row.appendChild(badge);
    return row;
  }
  /* A Subway action: the card rides a short rail line; a train runs to the station while the call is live,
     and stands at the station once it returns. */
  function station(doc, node, live) {
    const w = mk(doc, "div", "cv-station" + (live ? " is-live" : ""));
    const track = mk(doc, "span", "cv-track");
    track.setAttribute("aria-hidden", "true");
    const run = mk(doc, "b", "cv-run");
    run.appendChild(mk(doc, "i", "cv-train"));
    track.appendChild(run);
    w.appendChild(track);
    const stop = mk(doc, "i", "cv-stop");
    stop.setAttribute("aria-hidden", "true");
    w.appendChild(stop);
    w.appendChild(node);
    return w;
  }

  /* SVG renders in <img> without executing scripts; the blob route serves it with a strict CSP. */
  const IMG_MIME = /^image\/(png|jpe?g|gif|webp|bmp|heic|tiff|svg\+xml)$/i;
  const IMAGE_STUB = /^\s*(\[Image[^\]]*\]\s*)+$/;
  /* Attachment preview: images as a small thumbnail (opens full size), user files as a chip. */
  function attachNode(doc, ev) {
    const b = ev.block || {};
    const mime = String(b.mime || "");
    if (!b.blob) {
      /* No stored blob (file unreadable, provider-native attachment, optimistic send):
         a clean muted chip naming the file instead of silently dropping it. */
      const name = String(b.name || "Attachment");
      const chip = mk(doc, "span", "cv-file cv-file-muted cv-file-missing", name);
      chip.setAttribute("title", name);
      chip.setAttribute("style", "color: var(--muted)");  // muted: nothing stored behind it
      return chip;
    }
    const url = "/api/manifest/blob?thread=" + encodeURIComponent(ev.thread || "") + "&sha=" + encodeURIComponent(b.blob) + "&mime=" + encodeURIComponent(mime);
    if (IMG_MIME.test(mime)) {
      const a = mk(doc, "a", "cv-thumb");
      a.href = url; a.target = "_blank"; a.rel = "noopener";
      const img = doc.createElement("img");
      img.src = url; img.alt = b.name || "Image"; img.loading = "lazy"; img.decoding = "async";
      a.appendChild(img);
      return a;
    }
    if (ev.role !== "user") return null;
    return fileChip(doc, ev, b, url);
  }
  /* Kokonut ai-attachment FileChip: w-60 rounded-2xl surface p-2 pr-3 ring; a h-10 w-8 document tile with a
     folded corner and the type in 7.5px bold; name 13px medium; "<type> · 1.2 MB" in 11.5px muted. A file that
     was just sent plays the source's upload: the ring fills as the size counts up, then goes. */
  const FILE_UP_MS = 900;
  function fileSize(n) {
    const v = Number(n);
    if (!Number.isFinite(v) || v < 0) return "";
    if (v >= 1e6) return (v / 1e6).toFixed(1) + " MB";
    if (v >= 1e3) return Math.round(v / 1e3) + " KB";
    return v + " B";
  }
  function fileType(b) {
    const name = String(b.name || ""), mime = String(b.mime || "");
    const ext = (name.match(/\.([a-z0-9]{1,5})$/i) || [])[1];
    if (ext) return ext.toUpperCase();
    const sub = mime.split("/")[1] || b.kind || "file";
    return String(sub).replace(/^x-/, "").split(/[.+;-]/)[0].toUpperCase().slice(0, 4) || "FILE";
  }
  function fileChip(doc, ev, b, url) {
    const type = fileType(b);
    const chip = mk(doc, "a", "cv-file");
    chip.href = url; chip.target = "_blank"; chip.rel = "noopener";
    chip.dataset.type = type.toLowerCase();
    const tile = mk(doc, "span", "cv-file-tile");
    tile.appendChild(mk(doc, "span", "cv-file-fold"));
    tile.appendChild(mk(doc, "span", "cv-file-ext", type));
    const body = mk(doc, "span", "cv-file-body");
    body.appendChild(mk(doc, "span", "cv-file-name", b.name || b.kind || "file"));
    const size = fileSize(b.size);
    const sub = mk(doc, "span", "cv-file-sub", size ? type + " · " + size : type);
    body.appendChild(sub);
    chip.appendChild(tile);
    chip.appendChild(body);
    const ts = Number(ev.ts), ms = ts > 1e12 ? ts : ts * 1000;
    const fresh = Number.isFinite(ms) && ms > 0 && Date.now() - ms < 20000 && Number(b.size) > 0;
    let reduce = false;
    try { reduce = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches); } catch (_) { /* no media queries */ }
    if (fresh && !reduce && typeof requestAnimationFrame === "function") {
      const NS = "http://www.w3.org/2000/svg";
      const ring = doc.createElementNS(NS, "svg");
      ring.setAttribute("viewBox", "0 0 16 16"); ring.setAttribute("aria-hidden", "true"); ring.setAttribute("class", "cv-file-ring");
      const track = doc.createElementNS(NS, "circle"), fill = doc.createElementNS(NS, "circle");
      [track, fill].forEach((c) => { c.setAttribute("cx", "8"); c.setAttribute("cy", "8"); c.setAttribute("r", "7"); c.setAttribute("fill", "none"); c.setAttribute("stroke-width", "1.75"); ring.appendChild(c); });
      track.setAttribute("class", "cv-file-ring-track"); fill.setAttribute("class", "cv-file-ring-fill");
      fill.setAttribute("pathLength", "1"); fill.setAttribute("stroke-dasharray", "1"); fill.setAttribute("stroke-linecap", "round");
      chip.appendChild(ring);
      chip.dataset.phase = "uploading";
      const total = Number(b.size), start = performance.now();
      const step = (now) => {
        const p = Math.min(1, (now - start) / FILE_UP_MS), e = 1 - Math.pow(1 - p, 3);
        fill.setAttribute("stroke-dashoffset", String(1 - e));
        sub.textContent = fileSize(total * e) + " of " + fileSize(total);
        if (p < 1) { requestAnimationFrame(step); return; }
        chip.dataset.phase = "done";
        sub.textContent = type + " · " + fileSize(total);
      };
      requestAnimationFrame(step);
    }
    return chip;
  }
  function resultText(result) {
    const b = result && result.block;
    if (!b) return "";
    const o = b.output != null ? b.output : b.content;
    if (typeof o === "string") return o;
    if (Array.isArray(o)) return o.map(x => (x && x.text) || "").join(" ").trim();
    return o ? JSON.stringify(o) : "";
  }
  /* P5 ports (source-first): aielements-question, aielements-plan, aielements-task,
     smoothui-ai-task-list. The conversation shows the question/plan/todos an agent
     raised as cards, not folded away as steps. All visual chrome is HUD tokens only. */

  /* QuestionResponse may arrive as JSON ({selectedValues,text}), a bare label, or a
     plain string; mirror the source's selectedValues without trusting the shape. */
  function answerValues(out) {
    if (!out) return [];
    const s = String(out).trim();
    try {
      const v = JSON.parse(s);
      if (Array.isArray(v)) return v.map(String);
      if (typeof v === "string") return [v];
      if (v && Array.isArray(v.selectedValues)) return v.selectedValues.map(String);
    } catch (_) { /* plain-text answer */ }
    return [s];
  }

  /* smoothui-ai-task-list TaskBox (L52-120): 14px box, check/X drawn with
     pathLength=1 + dash 1 1. currentColor is tinted per status in CSS, so no
     literal success/danger colours are needed in the renderer. */
  function taskBoxHtml(status) {
    const done = status === "done", failed = status === "failed";
    let svg = '<svg class="cv-task-box" viewBox="0 0 14 14" aria-hidden="true">' +
      '<rect x="1" y="1" width="12" height="12" rx="3.5" fill="currentColor" fill-opacity="' +
      (done ? "0.12" : "0") + '" stroke="currentColor" stroke-width="1.4"/>';
    if (done) {
      svg += '<path class="ai-task-draw" d="M 3.5 7.5 L 6 10 L 10.5 4.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" pathLength="1" stroke-dasharray="1 1"/>';
    }
    if (failed) {
      svg += '<path class="ai-task-draw" d="M 5 5 L 9 9 M 9 5 L 5 9" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" pathLength="1" stroke-dasharray="1 1"/>';
    }
    return svg + "</svg>";
  }

  /* smoothui flatten() (L36-37): recursive, so the header count can never drift
     from the rows. HUD statuses map pending/in_progress/completed -> pending/running/done. */
  const TASK_STATUS = { pending: "pending", in_progress: "running", completed: "done", done: "done", cancelled: "failed", canceled: "failed", failed: "failed" };
  function flattenTodos(todos) {
    const out = [];
    for (const t of todos) {
      if (!t || typeof t !== "object") continue;
      out.push(t);
      if (Array.isArray(t.children)) out.push(...flattenTodos(t.children));
    }
    return out;
  }
  function taskRow(doc, t, depth) {
    const st = String((t && t.status) || "pending").toLowerCase();
    const mapped = TASK_STATUS[st] || "pending";
    const li = mk(doc, "li", "cv-todo cv-todo-" + st + (mapped === "running" ? " is-running" : "") + (depth ? " is-child" : ""));
    li.setAttribute("data-status", mapped);
    li.setAttribute("data-slot", "task-row");
    const mark = mk(doc, "i", "cv-todo-mark");
    mark.setAttribute("aria-hidden", "true");
    mark.innerHTML = taskBoxHtml(mapped);
    li.appendChild(mark);
    /* The label stays the first <span> child (answer text lives in a later note). */
    const label = st === "in_progress" && t.activeForm ? t.activeForm : (t.content || t.text || t.title || "");
    li.appendChild(mk(doc, "span", "cv-todo-label", String(label)));
    if (t.note) li.appendChild(mk(doc, "span", "cv-todo-note", String(t.note)));
    if (mapped === "running") {
      const underline = mk(doc, "span", "cv-todo-underline");
      underline.setAttribute("aria-hidden", "true");
      li.appendChild(underline);
    }
    return li;
  }

  function card(doc, block, result) {
    const p = toolParts(block);
    const name = p.server ? "" : p.tool.toLowerCase();
    const a = argsOf(block), out = resultText(result);
    if (name === "askuserquestion") {
      const qs = Array.isArray(a.questions) ? a.questions : [];
      if (!qs.length) return null;
      const live = !out;
      const c = mk(doc, "div", "cv-card cv-question" + (live ? " cv-question-live" : ""));
      const chosen = answerValues(out);
      c.setAttribute("data-slot", "question");
      c.appendChild(mk(doc, "div", "cv-card-h", qs.length > 1 ? qs.length + " questions" : "Question"));
      const groups = [];
      for (const q of qs) {
        if (!q || typeof q !== "object") continue;
        const box = mk(doc, "div", "cv-q");
        box.setAttribute("data-slot", "question-group");
        const mode = (q.selectionMode === "multiple" || q.multiSelect || q.is_multi_select) ? "multiple" : "single";
        if (q.header) box.appendChild(mk(doc, "span", "cv-q-tag", String(q.header)));
        const prompt = mk(doc, "p", "cv-q-text", String(q.question || ""));
        prompt.setAttribute("data-slot", "question-prompt");
        box.appendChild(prompt);
        if (q.description) box.appendChild(mk(doc, "p", "cv-q-description", String(q.description)));
        const ul = mk(doc, "ul", "cv-q-opts");
        ul.setAttribute("role", mode === "single" ? "radiogroup" : "group");
        ul.setAttribute("data-slot", "question-options");
        const optNodes = [];
        for (const o of (Array.isArray(q.options) ? q.options : [])) {
          if (o == null) continue;
          const label = (o && o.label) || String(o);
          const li = mk(doc, "li", "cv-q-opt");
          li.setAttribute("role", mode === "single" ? "radio" : "checkbox");
          const isChosen = chosen.indexOf(label) >= 0 || chosen.indexOf(String(o.value)) >= 0;
          li.setAttribute("aria-checked", isChosen ? "true" : "false");
          li.setAttribute("data-slot", "question-option");
          li.setAttribute("data-q-val", label);
          if (live) {
            li.setAttribute("tabindex", "0");
            const toggle = () => {
              if (c.getAttribute("data-answered") === "1") return;
              if (mode === "single") {
                for (const other of optNodes) other.setAttribute("aria-checked", other === li ? "true" : "false");
              } else {
                const cur = li.getAttribute("aria-checked") === "true";
                li.setAttribute("aria-checked", cur ? "false" : "true");
              }
            };
            if (typeof li.addEventListener === "function") {
              li.addEventListener("click", (e) => { if (e && e.stopPropagation) e.stopPropagation(); toggle(); });
              li.addEventListener("keydown", (e) => {
                if (e && (e.key === "Enter" || e.key === " ")) { if (e.preventDefault) e.preventDefault(); toggle(); }
              });
            }
          }
          li.appendChild(mk(doc, "b", "", label));
          if (o && o.description) li.appendChild(mk(doc, "span", "", String(o.description)));
          optNodes.push(li);
          ul.appendChild(li);
        }
        groups.push({ question: String(q.question || ""), mode, optNodes });
        box.appendChild(ul);
        c.appendChild(box);
      }
      if (live) {
        const bar = mk(doc, "div", "cv-q-bar");
        const inp = mk(doc, "input", "cv-q-custom");
        inp.type = "text";
        inp.placeholder = "Or type a reply…";
        inp.setAttribute("aria-label", "Custom answer");
        const btn = mk(doc, "button", "cv-q-send", "Send answer");
        btn.type = "button";
        const foot = mk(doc, "div", "cv-card-foot", "Waiting for an answer");
        const submit = () => {
          if (c.getAttribute("data-answered") === "1") return;
          const parts = [];
          const answers = {};
          for (const g of groups) {
            const picked = g.optNodes.filter((n) => n.getAttribute("aria-checked") === "true").map((n) => n.getAttribute("data-q-val"));
            if (picked.length) {
              answers[g.question] = g.mode === "multiple" ? picked : picked[0];
              parts.push(groups.length > 1 ? (g.question + ": " + picked.join(", ")) : picked.join(", "));
            }
          }
          const custom = String(inp.value || "").trim();
          if (custom) parts.push(custom);
          const text = parts.join("\n").trim();
          if (!text) return;
          c.setAttribute("data-answered", "1");
          btn.disabled = true;
          btn.textContent = "Sent";
          inp.disabled = true;
          foot.textContent = "Answered: " + text.slice(0, 240);
          if (typeof globalThis.dispatchEvent === "function" && typeof CustomEvent === "function") {
            globalThis.dispatchEvent(new CustomEvent("subway:question-answer", { detail: { text, answers } }));
          } else if (typeof doc.dispatchEvent === "function" && typeof CustomEvent === "function") {
            doc.dispatchEvent(new CustomEvent("subway:question-answer", { detail: { text, answers } }));
          }
        };
        if (typeof btn.addEventListener === "function") {
          btn.addEventListener("click", (e) => { if (e && e.stopPropagation) e.stopPropagation(); submit(); });
        }
        if (typeof inp.addEventListener === "function") {
          inp.addEventListener("keydown", (e) => { if (e && e.key === "Enter") { if (e.preventDefault) e.preventDefault(); submit(); } });
        }
        bar.appendChild(inp);
        bar.appendChild(btn);
        c.appendChild(bar);
        c.appendChild(foot);
      } else {
        c.appendChild(mk(doc, "div", "cv-card-foot", "Answered: " + out.slice(0, 240)));
      }
      return c;
    }
    if (name === "exitplanmode") {
      if (!a.plan) return null;
      const c = mk(doc, "details", "cv-card cv-plan");
      c.setAttribute("data-slot", "plan");
      c.open = !result;
      const verdict = !result ? "awaiting approval" : /reject|denied|declin/i.test(out) ? "declined" : "approved";
      /* aielements-plan: Collapsible + Card (L42-63); the native <summary> is the
         PlanTrigger (L129-142). aria-label carries the sr-only "Toggle plan" so the
         summary's text stays exactly "Plan · <verdict>". */
      const sum = mk(doc, "summary", "cv-card-h", "Plan · " + verdict);
      sum.setAttribute("data-slot", "plan-header");
      sum.setAttribute("aria-label", "Toggle plan");
      c.appendChild(sum);
      const body = mk(doc, "div", "cv-plan-body", String(a.plan));
      body.setAttribute("data-slot", "plan-content");
      c.appendChild(body);
      if (result) c.appendChild(mk(doc, "div", "cv-plan-foot", verdict === "declined" ? "Declined" : "Approved"));
      return c;
    }
    if (name === "todowrite" || name === "todo_write") {
      const todos = Array.isArray(a.todos) ? a.todos : Array.isArray(a.items) ? a.items : [];
      if (!todos.length) return null;
      const all = flattenTodos(todos);
      const done = all.filter(t => {
        const s = String((t && t.status) || "pending").toLowerCase();
        return s === "completed" || s === "done";
      }).length;
      const c = mk(doc, "div", "cv-card cv-todos");
      c.setAttribute("data-slot", "task-list");
      c.appendChild(mk(doc, "div", "cv-card-h", "Tasks · " + done + "/" + all.length + " done"));
      const ul = mk(doc, "ul", "cv-todo-list");
      ul.setAttribute("data-slot", "task-rows");
      for (const t of todos) {
        if (!t || typeof t !== "object") continue;
        ul.appendChild(taskRow(doc, t, 0));
        for (const child of (Array.isArray(t.children) ? t.children : [])) {
          if (child && typeof child === "object") ul.appendChild(taskRow(doc, child, 1));
        }
      }
      c.appendChild(ul);
      return c;
    }
    return null;
  }

  /* items: [{ev, node, result}] in seq order. state: {open:Set, closed:Set} kept by the caller. */
  function isLiveStep(s, isTail) {
    const b = s.ev.block || {};
    return hasClass(s.node, "blk-live") || (isTail && b.type === "tool_call" && !s.result);
  }
  function kidsOf(el) { return (el && el.children) ? Array.from(el.children) : []; }
  function isStepsContainer(el) { return !!el && (hasClass(el, "cv-single") || hasClass(el, "cv-steps")); }
  function domRemoveChild(parent, child) {
    if (!parent || !child) return;
    if (typeof parent.removeChild === "function") { try { parent.removeChild(child); return; } catch (_) {} }
    const kids = parent.children; const i = kids ? kids.indexOf(child) : -1; if (i >= 0) kids.splice(i, 1);
  }
  function lastTurn(wrap) {
    const kids = kidsOf(wrap);
    for (let i = kids.length - 1; i >= 0; i--) if (hasClass(kids[i], "cv-turn")) return kids[i];
    return null;
  }
  /* A `[Image: …]` user stub is only hidden when a sibling attachment actually
     accompanies that turn (a thumbnail or chip stands in for it); a native
     provider image stub with no attachment blob must not vanish. */
  function hasSiblingAttachment(items, i) {
    const list = items || [];
    const blockOf = (it) => (it && it.ev && it.ev.block) || {};
    const isAttachment = (it) => blockOf(it).type === "attachment";
    const isStub = (it) => { const b = blockOf(it); return b.type === "text" && it.ev.role === "user" && IMAGE_STUB.test(String(b.text || "")); };
    const isTextBoundary = (it) => { const b = blockOf(it); return b.type === "text" && !isStub(it); };  // another message ends the turn
    for (let j = i - 1; j >= 0; j--) { if (isAttachment(list[j])) return true; if (isTextBoundary(list[j])) break; }
    for (let j = i + 1; j < list.length; j++) { if (isAttachment(list[j])) return true; if (isTextBoundary(list[j])) break; }
    return false;
  }
  /* Classify an item exactly the way layout() routes it. */
  function kindOf(doc, it, items, index) {
    const b = (it.ev && it.ev.block) || {};
    if (b.type === "attachment") {
      const an = attachNode(doc, it.ev);
      if (!an) return "attach-skip";
      return it.ev.role === "user" ? "attach-user" : "attach-agent";
    }
    if (b.type === "text" && it.ev.role === "user" && IMAGE_STUB.test(String(b.text || "")) && hasSiblingAttachment(items, index)) return "user-img-stub";
    if (b.type === "tool_call") {
      if (card(doc, b, it.result)) return "card";
      if (toolParts(b).subway) return "subway";
      return "step";
    }
    if (b.type === "text" && it.ev.role === "system") return "system";
    if (b.type === "text" && it.ev.role === "user") return "user";
    if (b.type === "text") return providerNotice(it.ev, b) ? "notice" : "reply";
    if (EVENT_TYPES.has(b.type)) return "event";
    if (BADGE_TYPES.has(b.type)) return "badge";
    return "step";
  }
  /* Build one steps container (.cv-single or .cv-steps); does not attach it. */
  function renderSteps(doc, steps, isTail, st) {
    const first = steps[0].ev, last = steps[steps.length - 1].ev;
    if (steps.length === 1) {  /* one step: its own card is the row, same frame as a group */
      const one = mk(doc, "div", "cv-mid cv-single" + (isLiveStep(steps[0], isTail) ? " is-live" : ""));
      one.appendChild(steps[0].node);
      one.__steps = steps.slice();
      return one;
    }
    const key = String(first.id || first.seq || "");
    const live = steps.some(s => isLiveStep(s, isTail));
    const det = mk(doc, "details", "cv-mid cv-steps" + (live ? " is-live" : ""));
    det.dataset.groupKey = key;
    if (st.open.has(key) || (live && !st.closed.has(key))) det.open = true;
    const sum = mk(doc, "summary", "cv-steps-sum");
    const names = [];
    let subway = 0;
    for (const s of steps) {
      const b = s.ev.block || {};
      const label = b.type === "tool_call" ? toolLabel(b) : b.type === "thinking" ? "Thought" : String(b.type || "step").replace(/_/g, " ");
      if (b.type === "tool_call" && toolParts(b).subway) subway++;
      if (!names.includes(label)) names.push(label);
    }
    const dur = fmtDur((tsSec(last.ts) || 0) - (tsSec(first.ts) || 0));
    sum.appendChild(mk(doc, "span", "cv-steps-dot" + (live ? " is-live" : "")));
    sum.appendChild(mk(doc, "span", "cv-steps-count", steps.length + (steps.length === 1 ? " step" : " steps")));
    const namesEl = mk(doc, "span", "cv-steps-names", names.slice(0, 3).join(", ") + (names.length > 3 ? " +" + (names.length - 3) : ""));
    // Shimmer only while a step is running; when it settles the duration speaks.
    if (live && !(typeof window !== "undefined" && window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches)) {
      namesEl.setAttribute("data-shimmer", "true");
    }
    sum.appendChild(namesEl);
    if (subway) sum.appendChild(mk(doc, "span", "cv-steps-subway", subway + " Subway"));
    if (dur) sum.appendChild(mk(doc, "span", "cv-steps-dur", dur));
    det.appendChild(sum);
    const body = mk(doc, "div", "cv-steps-body");
    for (let i = 0; i < steps.length; i++) {
      const s = steps[i];
      const b = s.ev.block || {};
      let n = s.node;
      // ChainOfThoughtStep status: active while live, complete once settled.
      if (n && n.dataset) n.dataset.status = isLiveStep(s, isTail) ? "active" : "complete";
      if (b.type === "thinking" && n && typeof n.querySelector === "function") {
        /* No duration in the record (Claude): time it to the next step. */
        const lab = n.querySelector(".blk-reason-label"), nx = steps[i + 1];
        const d = nx ? fmtDur((tsSec(nx.ev.ts) || 0) - (tsSec(s.ev.ts) || 0)) : "";
        if (lab && lab.textContent === "Thought" && d) lab.textContent = "Thought for " + d;
      }
      if (b.type === "tool_call" && toolParts(b).subway) n = station(doc, n, isLiveStep(s, isTail));
      body.appendChild(n);
      if (b.type === "tool_call") {
        const badge = spawnBadge(doc, b, s.result, s.ev && s.ev.ts);
        if (badge) body.appendChild(badge);
      }
    }
    det.appendChild(body);
    if (typeof det.addEventListener === "function") {
      det.addEventListener("toggle", () => {
        if (det.open) { st.open.add(key); st.closed.delete(key); } else { st.open.delete(key); st.closed.add(key); }
      });
    }
    det.__steps = steps.slice();
    return det;
  }

  function layout(wrap, items, state) {
    items = normalizeAttachmentTrailers(providerItems(items));
    wrap.__cvTicketIds = new Set();  // a full render draws each worker's ticket afresh
    const doc = wrap.ownerDocument || document;
    const st = state || {};
    if (!st.open) st.open = new Set();
    if (!st.closed) st.closed = new Set();
    st.lastDay = null;
    let turn = null, steps = [];
    const turns = [];

    function ensureTurn(ev) {
      if (turn) return turn;
      maybeDateSep(doc, wrap, st, ev);
      turn = mk(doc, "section", "cv-turn");
      turn.appendChild(avatar(doc, ev.provider, ev.model));
      wrap.appendChild(turn);
      turns.push(turn);
      return turn;
    }
    function flush(isTail) {
      if (!steps.length) return;
      const first = steps[0].ev;
      ensureTurn(first).appendChild(renderSteps(doc, steps, isTail, st));
      steps = [];
    }

    let lastUser = -1;
    items.forEach((it, i) => { const b = (it.ev && it.ev.block) || {}; if (b.type === "text" && it.ev.role === "user") lastUser = i; });
    let attachRow = null;
    for (let i = 0; i < items.length; i++) {
      const it = items[i];
      const b = (it.ev && it.ev.block) || {};
      if (b.type === "attachment") {
        const an = attachNode(doc, it.ev);
        if (!an) continue;
        flush(false);
        if (it.ev.role === "user") {
          turn = null;
          if (!attachRow) { maybeDateSep(doc, wrap, st, it.ev); attachRow = mk(doc, "div", "cv-row cv-user cv-attach"); wrap.appendChild(attachRow); }
          attachRow.appendChild(an);
        } else {
          const row = mk(doc, "div", "cv-mid cv-event");
          row.appendChild(an);
          ensureTurn(it.ev).appendChild(row);
        }
        continue;
      }
      attachRow = null;
      if (b.type === "text" && it.ev.role === "user" && IMAGE_STUB.test(String(b.text || "")) && hasSiblingAttachment(items, i)) continue;  // the thumbnail stands in for it
      const cardNode = b.type === "tool_call" ? card(doc, b, it.result) : null;
      if (b.type === "tool_call" && !cardNode && toolParts(b).subway) {
        /* Subway actions ride their own full-width line, never folded into the steps. */
        flush(false);
        const row = mk(doc, "div", "cv-subway");
        row.appendChild(station(doc, it.node, hasClass(it.node, "blk-live") || (!it.result && i > lastUser)));
        const badge = spawnBadge(doc, b, it.result, it.ev && it.ev.ts);
        if (badge) row.appendChild(badge);
        ensureTurn(it.ev).appendChild(row);
      } else if (cardNode) {
        flush(false);
        const row = mk(doc, "div", "cv-mid cv-event");
        if (it.ev.id) row.dataset.eventId = String(it.ev.id);
        if (it.ev.seq != null) row.dataset.seq = String(it.ev.seq);
        row.appendChild(cardNode);
        ensureTurn(it.ev).appendChild(row);
      } else if (b.type === "text" && it.ev.role === "system") {
        flush(false);
        maybeDateSep(doc, wrap, st, it.ev);
        wrap.appendChild(sysNotice(doc, b, true));
      } else if (b.type === "text" && it.ev.role === "user") {
        flush(false);
        const sn = sysNotice(doc, b);
        if (sn) { wrap.appendChild(sn); const ur = userAfterNotice(doc, sn, it.ev); if (ur) { wrap.appendChild(ur); turn = null; } continue; }
        turn = null;
        maybeDateSep(doc, wrap, st, it.ev);
        const row = mk(doc, "div", "cv-row cv-user");
        row.appendChild(it.node);
        row.appendChild(footer(doc, it.ev, true));
        wrap.appendChild(row);
      } else if (b.type === "text") {
        flush(false);
        if (providerNotice(it.ev, b)) {
          wrap.appendChild(sysNotice(doc, b, true));
        } else {
          const row = mk(doc, "div", "cv-reply");
          row.appendChild(it.node);
          row.appendChild(footer(doc, it.ev, false));
          ensureTurn(it.ev).appendChild(row);
        }
      } else if (BADGE_TYPES.has(b.type)) {
        const tk = workerTicketFor(doc, wrap, b);
        if (tk === null) continue;
        flush(false);
        const row = mk(doc, "div", "cv-mid cv-event");
        row.appendChild(tk || it.node);
        ensureTurn(it.ev).appendChild(row);
      } else if (EVENT_TYPES.has(b.type)) {
        flush(false);
        if (b.type === "compact") {
          wrap.appendChild(it.node);
          turn = null;  // a compaction boundary ends the current turn
        } else {
          const row = mk(doc, "div", "cv-mid cv-event");
          if (it.ev.id) row.dataset.eventId = String(it.ev.id);
          if (it.ev.seq != null) row.dataset.seq = String(it.ev.seq);
          row.appendChild(it.node);
          ensureTurn(it.ev).appendChild(row);
        }
      } else {
        steps.push(it);
      }
    }
    flush(true);
    st.turn = turn;
    st.attachRow = attachRow;
    return turns.length;
  }

  /* append path: lay out ONLY new items (seq order, all after the last rendered seq) into the last
     turn or new turns, preserving grouping. A new step joins the open steps group; a new user
     message starts a new turn. Reuses the same rendering as layout(); never resets `wrap`. */
  function append(wrap, items, state) {
    items = normalizeAttachmentTrailers(providerItems(items));
    const doc = wrap.ownerDocument || document;
    const st = state || {};
    if (!st.open) st.open = new Set();
    if (!st.closed) st.closed = new Set();
    if (!items || !items.length) return 0;
    if (!st.lastDay) {
      const wkids = kidsOf(wrap);
      for (let wi = wkids.length - 1; wi >= 0; wi--) {
        const wd = wkids[wi] && wkids[wi].getAttribute && wkids[wi].getAttribute("data-day");
        if (wd) { st.lastDay = wd; break; }
      }
    }
    let turn = ("turn" in st) ? st.turn : lastTurn(wrap);
    if (turn && kidsOf(wrap).indexOf(turn) < 0) turn = lastTurn(wrap);  // detached: re-scan
    let steps = [];
    let attachRow = st.attachRow || null;
    let added = 0;

    function ensureTurn(ev) {
      if (turn) return turn;
      if (maybeDateSep(doc, wrap, st, ev)) added++;
      turn = mk(doc, "section", "cv-turn");
      turn.appendChild(avatar(doc, ev.provider, ev.model));
      wrap.appendChild(turn);
      added++;
      return turn;
    }
    function flush(isTail) {
      if (!steps.length) return;
      const first = steps[0].ev;
      ensureTurn(first).appendChild(renderSteps(doc, steps, isTail, st));
      steps = [];
    }

    let lastUser = -1;
    for (let j = 0; j < items.length; j++) { const b = (items[j].ev && items[j].ev.block) || {}; if (b.type === "text" && items[j].ev.role === "user") lastUser = j; }

    // boundary: a new step merges into a trailing open steps group
    if (kindOf(doc, items[0], items, 0) === "step" && turn) {
      const kids = kidsOf(turn); const last = kids[kids.length - 1];
      if (last && isStepsContainer(last)) { const base = (last.__steps || []).slice(); domRemoveChild(turn, last); steps = base; }
    }

    for (let i = 0; i < items.length; i++) {
      const it = items[i];
      const b = (it.ev && it.ev.block) || {};
      const kind = kindOf(doc, it, items, i);
      if (kind === "attach-skip") continue;
      if (kind === "attach-user" || kind === "attach-agent") {
        const an = attachNode(doc, it.ev);
        flush(false);
        if (kind === "attach-user") {
          turn = null;
          if (!attachRow) { if (maybeDateSep(doc, wrap, st, it.ev)) added++; attachRow = mk(doc, "div", "cv-row cv-user cv-attach"); wrap.appendChild(attachRow); added++; }
          attachRow.appendChild(an);
        } else {
          const row = mk(doc, "div", "cv-mid cv-event");
          row.appendChild(an);
          ensureTurn(it.ev).appendChild(row);
        }
        continue;
      }
      attachRow = null;
      if (kind === "user-img-stub") continue;  // the thumbnail stands in for it
      if (kind === "subway") {
        flush(false);
        const row = mk(doc, "div", "cv-subway");
        row.appendChild(station(doc, it.node, hasClass(it.node, "blk-live") || (!it.result && i > lastUser)));
        const badge = spawnBadge(doc, b, it.result, it.ev && it.ev.ts);
        if (badge) row.appendChild(badge);
        ensureTurn(it.ev).appendChild(row);
      } else if (kind === "card") {
        flush(false);
        const row = mk(doc, "div", "cv-mid cv-event");
        if (it.ev.id) row.dataset.eventId = String(it.ev.id);
        if (it.ev.seq != null) row.dataset.seq = String(it.ev.seq);
        row.appendChild(card(doc, b, it.result));
        ensureTurn(it.ev).appendChild(row);
      } else if (kind === "system") {
        flush(false);
        if (maybeDateSep(doc, wrap, st, it.ev)) added++;
        wrap.appendChild(sysNotice(doc, b, true));
        added++;
      } else if (kind === "notice") {
        flush(false);
        if (maybeDateSep(doc, wrap, st, it.ev)) added++;
        wrap.appendChild(sysNotice(doc, b, true));
        added++;
      } else if (kind === "user") {
        flush(false);
        const sn = sysNotice(doc, b);
        if (sn) { wrap.appendChild(sn); const ur = userAfterNotice(doc, sn, it.ev); if (ur) { wrap.appendChild(ur); turn = null; } added++; continue; }
        turn = null;
        if (maybeDateSep(doc, wrap, st, it.ev)) added++;
        const row = mk(doc, "div", "cv-row cv-user");
        row.appendChild(it.node);
        row.appendChild(footer(doc, it.ev, true));
        wrap.appendChild(row);
        added++;
      } else if (kind === "reply") {
        flush(false);
        const row = mk(doc, "div", "cv-reply");
        row.appendChild(it.node);
        row.appendChild(footer(doc, it.ev, false));
        ensureTurn(it.ev).appendChild(row);
      } else if (kind === "badge") {
        const tk = workerTicketFor(doc, wrap, b);
        if (tk === null) continue;
        flush(false);
        const row = mk(doc, "div", "cv-mid cv-event");
        row.appendChild(tk || it.node);
        ensureTurn(it.ev).appendChild(row);
      } else if (kind === "event") {
        flush(false);
        if (b.type === "compact") {
          wrap.appendChild(it.node);
          turn = null;  // a compaction boundary ends the current turn
          added++;
        } else {
          const row = mk(doc, "div", "cv-mid cv-event");
          if (it.ev.id) row.dataset.eventId = String(it.ev.id);
          if (it.ev.seq != null) row.dataset.seq = String(it.ev.seq);
          row.appendChild(it.node);
          ensureTurn(it.ev).appendChild(row);
        }
      } else {
        steps.push(it);
      }
    }
    flush(true);
    st.turn = turn;
    st.attachRow = attachRow;
    return added;
  }


  function copyTextFor(key) { return COPY_TEXT.get(String(key)); }
  const api = { layout, append, toolLabel, toolParts, fmtDur, tsSec, card, copyTextFor, TOOL_ALIAS, splitAttachmentTrailer, normalizeAttachmentTrailers, ATTACH_MARK };
  if (typeof window !== "undefined") { window.SubwayChatView = api; window.SubwayToolAlias = TOOL_ALIAS; }
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
