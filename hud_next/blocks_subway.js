(function (root, attach) {
  if (typeof module === "object" && module.exports) {
    module.exports = attach;
  } else if (root && root.SubwayBlocks) {
    attach(root.SubwayBlocks);
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function (api) {
  "use strict";

  const escapeHtml =
    typeof api?.escapeHtml === "function"
      ? api.escapeHtml
      : function (s) {
          if (s == null) return "";
          return String(s)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
        };

  // ---------------------------------------------------------------------------
  // Shared helpers
  // ---------------------------------------------------------------------------

  function applyClasses(el, classes) {
    const list = tokenList(classes);
    if (typeof api?.applyClasses === "function") {
      return api.applyClasses(el, list);
    }
    el.className = list.join(" ");
    if (el.classList && typeof el.classList.add === "function") {
      el.classList.add(...list);
    }
  }

  function asArray(value) {
    return Array.isArray(value) ? value : [];
  }

  function tokenList(value) {
    const out = [];
    const items = Array.isArray(value) ? value : value != null ? [value] : [];
    items.forEach((entry) => {
      String(entry == null ? "" : entry)
        .split(/\s+/)
        .forEach((part) => {
          if (part) out.push(part);
        });
    });
    return out;
  }

  function text(value) {
    return value == null ? "" : String(value);
  }

  function firstText() {
    for (let i = 0; i < arguments.length; i += 1) {
      const value = arguments[i];
      if (value != null && String(value).trim() !== "") return String(value);
    }
    return "";
  }

  function shortId(value, len) {
    const raw = text(value);
    if (!raw) return "";
    const max = len || 8;
    return raw.length > max ? raw.slice(0, max) : raw;
  }

  function basename(path) {
    const raw = text(path);
    if (!raw) return "";
    const parts = raw.split(/[\\/]/).filter(Boolean);
    return parts.length ? parts[parts.length - 1] : raw;
  }

  function personName(who) {
    if (who == null) return "";
    if (typeof who === "object") {
      return firstText(who.id, who.name, who.label, who.kind);
    }
    return text(who);
  }

  function clock(ts) {
    const num = Number(ts);
    if (!Number.isFinite(num) || num <= 0) return "";
    const date = new Date(num > 1e12 ? num : num * 1000);
    if (Number.isNaN(date.getTime())) return "";
    const hh = String(date.getUTCHours()).padStart(2, "0");
    const mm = String(date.getUTCMinutes()).padStart(2, "0");
    return `${hh}:${mm} UTC`;
  }

  function formatMs(ms) {
    const num = Number(ms);
    if (!Number.isFinite(num) || num < 0) return "";
    if (num < 1000) return `${Math.round(num)}ms`;
    return `${Math.round(num / 100) / 10}s`;
  }

  function statusKey(value) {
    const raw = text(value).trim().toLowerCase();
    if (!raw) return "pending";
    const alias = {
      pass: "ok",
      ok: "ok",
      success: "ok",
      done: "ok",
      delivered: "ok",
      replied: "ok",
      allow: "ok",
      signed: "ok",
      fail: "err",
      failed: "err",
      error: "err",
      denied: "err",
      deny: "err",
      conflict: "err",
      blocked: "err",
      sent: "pending",
      queued: "pending",
      pending: "pending",
    };
    return alias[raw] || raw;
  }

  function el(tag, classes, value) {
    const node = document.createElement(tag || "div");
    if (classes) applyClasses(node, classes);
    if (value != null) node.textContent = String(value);
    return node;
  }

  function setStandardAttrs(node, ev, rawType, label) {
    if (ev?.id) node.dataset.eventId = String(ev.id);
    node.dataset.blockType = String(rawType);
    if (ev?.seq != null) node.dataset.seq = String(ev.seq);
    if (node.setAttribute) {
      node.setAttribute("role", "region");
      if (label) node.setAttribute("aria-label", label);
    }
  }

  function makeButton(label, className, onClick, attrs) {
    const btn = document.createElement("button");
    applyClasses(btn, [className]);
    if (btn.setAttribute) btn.setAttribute("type", "button");
    if (attrs && typeof attrs === "object") {
      Object.keys(attrs).forEach((key) => btn.setAttribute(key, String(attrs[key])));
    }
    btn.textContent = label;
    if (typeof onClick === "function" && typeof btn.addEventListener === "function") {
      btn.addEventListener("click", (e) => {
        if (e && typeof e.stopPropagation === "function") e.stopPropagation();
        onClick(e);
      });
    }
    return btn;
  }

  // A rail card: every Subway block sits on a `rail-track` and is either live
  // (streak animation) or settled (static track).
  function railCard(rawType, options) {
    const opts = options || {};
    const live = opts.live === true;
    const node = document.createElement(opts.tag || "article");
    applyClasses(node, [
      "blk-card",
      `blk-${rawType}`,
      "rail-track",
      live ? "blk-live" : "blk-settled",
      ...tokenList(opts.tokens),
      ...tokenList(opts.extra),
    ]);
    if (live) node.dataset.streaming = "true";
    return node;
  }

  function pillHeader(extra) {
    return el("header", ["blk-pill-header", ...tokenList(extra)]);
  }

  function pillTitle(value, extra) {
    return el("span", ["blk-pill-title", ...tokenList(extra)], value);
  }

  function pillBadge(value, extra) {
    return el("span", ["blk-pill-badge", ...tokenList(extra)], value);
  }

  function statusDot(status) {
    const key = statusKey(status);
    const dot = el("span", ["blk-status-dot", `blk-status-${key}`]);
    dot.dataset.status = key;
    if (dot.setAttribute) dot.setAttribute("title", text(status) || key);
    return dot;
  }

  function statusBadge(status, label) {
    const key = statusKey(status);
    const badge = el("span", ["blk-status-badge", `blk-status-${key}`], label || status || key);
    badge.dataset.status = key;
    return badge;
  }

  function pillBody(value, extra) {
    const bodyText = text(value);
    if (!bodyText.trim()) return null;
    return el("div", ["blk-pill-body", ...tokenList(extra)], bodyText);
  }

  function metaRow(entries) {
    const row = el("div", ["blk-subway-meta"]);
    asArray(entries).forEach((entry) => {
      if (!entry) return;
      if (Array.isArray(entry)) {
        const [classes, value] = entry;
        const label = text(value);
        if (label.trim()) row.appendChild(el("span", classes, label));
        return;
      }
      row.appendChild(entry);
    });
    return row.children.length ? row : null;
  }

  function chipList(values, className, limit) {
    const items = asArray(values).filter((value) => value != null && text(value).trim() !== "");
    if (!items.length) return null;
    const max = limit || 8;
    const wrap = el("div", ["blk-chip-list"]);
    items.slice(0, max).forEach((value) => {
      const label =
        typeof value === "object"
          ? firstText(value.label, value.name, value.id, value.thread_id, value.tool, JSON.stringify(value))
          : text(value);
      wrap.appendChild(el("span", className || "blk-chip", label));
    });
    if (items.length > max) {
      wrap.appendChild(el("span", "blk-chip blk-chip-more", `+${items.length - max}`));
    }
    return wrap;
  }

  function appendAll(parent, children) {
    asArray(children).forEach((child) => {
      if (child) parent.appendChild(child);
    });
    return parent;
  }

  function routeLabel(from, to) {
    return [firstText(from), firstText(to)].filter(Boolean).join(" → ");
  }

  // ---------------------------------------------------------------------------
  // 6.4b task — SmoothUI ai-task-list (smoothui-ai-task-list.tsx). One list per
  // run of task entries: the home panel folds consecutive task entries into one
  // `task_list` event holding the latest state of each task; a lone `task`
  // entry renders as a one-row list. Header counts are derived from the rows.
  // ---------------------------------------------------------------------------

  const SVG_NS = "http://www.w3.org/2000/svg";
  const CHECK_PATH = "M 3.5 7.5 L 6 10 L 10.5 4.5";
  const CROSS_PATH = "M 5 5 L 9 9 M 9 5 L 5 9";

  function svgNode(tag, attrs) {
    const node = document.createElementNS ? document.createElementNS(SVG_NS, tag) : document.createElement(tag);
    Object.keys(attrs || {}).forEach((k) => node.setAttribute && node.setAttribute(k, String(attrs[k])));
    return node;
  }

  // Board words -> the source's four states (pending | running | done | failed).
  function taskState(status) {
    const s = text(status).toLowerCase();
    if (s === "done" || s === "completed") return "done";
    if (s === "doing" || s === "running" || s === "research" || s === "handoff" || s === "migrate") return "running";
    if (s === "dropped" || s === "failed" || s === "stalled") return "failed";
    return "pending";
  }

  function taskBox(state) {
    const box = el("span", ["blk-task-box"]);
    const svg = svgNode("svg", { viewBox: "0 0 14 14", "aria-hidden": "true" });
    svg.appendChild(svgNode("rect", { x: 1, y: 1, width: 12, height: 12, rx: 3.5, "stroke-width": 1.4 }));
    if (state === "done" || state === "failed") {
      const path = svgNode("path", {
        d: state === "done" ? CHECK_PATH : CROSS_PATH, fill: "none", pathLength: 1,
        "stroke-dasharray": "1 1", "stroke-linecap": "round", "stroke-linejoin": "round", "stroke-width": 1.8,
      });
      if (path.classList && typeof path.classList.add === "function") path.classList.add("ai-task-draw"); // SVG className is read-only
      svg.appendChild(path);
    }
    box.appendChild(svg);
    return box;
  }

  function taskNote(block) {
    const s = text(block.status).toLowerCase();
    if (s === "blocked" || s === "dropped" || s === "stalled") return s;
    return firstText(block.note);
  }

  function taskItems(block) {
    const items = Array.isArray(block.items) ? block.items : [block];
    return items.filter((b) => b && typeof b === "object" && firstText(b.title, b.name, b.label));
  }

  function renderTaskList(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "task";
    const items = taskItems(block);
    const states = items.map((b) => taskState(b.status));
    const live = states.includes("running");
    const node = railCard(rawType, { live, extra: ["blk-tasks"] });
    setStandardAttrs(node, ev, rawType, `Tasks ${states.filter((s) => s === "done").length} of ${items.length} done`);
    if (items.length === 1 && items[0].entity_id) node.dataset.entityId = text(items[0].entity_id);
    if (items.length === 1) node.dataset.status = text(items[0].status) || "todo";

    const head = el("div", ["blk-tasks-head"]);
    head.appendChild(el("p", ["blk-tasks-label"], firstText(block.label, "Tasks")));
    head.appendChild(el("p", ["blk-tasks-count"], `${states.filter((s) => s === "done").length}/${items.length}`));
    node.appendChild(head);

    const list = el("ul", ["blk-task-list"]);
    items.forEach((b, i) => {
      const state = states[i];
      const li = el("li", ["blk-task-item"]);
      li.dataset.status = state;
      if (b.entity_id) li.dataset.entityId = text(b.entity_id);
      const row = el("span", ["blk-task-row"]);
      row.dataset.status = state;
      row.appendChild(taskBox(state));
      row.appendChild(el("span", ["blk-task-label"], firstText(b.title, b.name, b.label)));
      const note = taskNote(b);
      if (note) row.appendChild(el("span", ["blk-task-note"], note));
      if (state === "running") row.appendChild(el("span", ["blk-task-underline"]));
      li.appendChild(row);
      list.appendChild(li);
    });
    node.appendChild(list);
    return node;
  }

  // ---------------------------------------------------------------------------
  // 6.5b queue — Kokonut ai-message-queue QueueList / QueueRow, read-only. The
  // home panel folds a run of queue entries into one `queue_list` holding the
  // latest action per item. Rows that left the queue stay, quieted, with what
  // happened to them; the header counts only what is still waiting.
  // ---------------------------------------------------------------------------

  const QUEUE_OPEN = ["queued", "edited", "waiting"];

  function renderQueueList(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "queue_item";
    const items = (Array.isArray(block.items) ? block.items : [block])
      .filter((b) => b && typeof b === "object" && firstText(b.text, b.title, b.name));
    const open = items.filter((b) => QUEUE_OPEN.includes(text(b.action || "queued").toLowerCase()));
    const paused = items.some((b) => b.paused === true);
    const node = railCard(rawType, { live: open.length > 0 && !paused, extra: ["blk-queue"] });
    setStandardAttrs(node, ev, rawType, `${paused ? "Queue paused" : "Queued"} ${open.length}`);
    if (items.length === 1 && items[0].entity_id) node.dataset.entityId = text(items[0].entity_id);
    if (items.length === 1) node.dataset.action = text(items[0].action || "queued");

    const inner = el("div", ["blk-queue-inner"]);
    const head = el("div", ["blk-queue-head"]);
    const label = el("span", ["blk-queue-label"], paused ? "Queue paused" : "Queued");
    label.appendChild(el("span", ["blk-queue-count"], String(open.length)));
    head.appendChild(label);
    inner.appendChild(head);

    const rows = el("div", ["blk-queue-rows"]);
    let n = 0;
    items.forEach((b) => {
      const action = text(b.action || "queued").toLowerCase();
      const waiting = QUEUE_OPEN.includes(action);
      const row = el("div", ["blk-queue-row"]);
      row.dataset.action = action;
      if (b.entity_id) row.dataset.entityId = text(b.entity_id);
      const index = el("span", ["blk-queue-index"], waiting ? String(++n) : "");
      row.appendChild(index);
      row.appendChild(el("p", ["blk-queue-text"], firstText(b.text, b.title, b.name)));
      if (!waiting) row.appendChild(el("span", ["blk-queue-note"], action.replace(/_/g, " ")));
      const progress = Number(b.progress);
      if (waiting && n === 1 && progress > 0 && !paused) {
        const bar = el("span", ["blk-queue-progress"]);
        if (bar.setAttribute) bar.setAttribute("style", `transform: scaleX(${Math.min(1, progress)})`);
        row.appendChild(bar);
      }
      rows.appendChild(row);
    });
    inner.appendChild(rows);
    node.appendChild(inner);
    return node;
  }
  // ---------------------------------------------------------------------------
  // 6.14b stack — steering pill on a worker card
  // ---------------------------------------------------------------------------

  function renderStack(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "stack";
    const delivered = block.delivered === true;
    const mode = firstText(block.mode, "stack");
    const label = delivered
      ? "Delivered"
      : mode === "recall"
        ? "Recall queued"
        : "Stacked for next tool call";
    const node = railCard(rawType, { live: !delivered, extra: ["ai-tool-call"] });
    setStandardAttrs(node, ev, rawType, label);
    if (block.entity_id) node.dataset.entityId = text(block.entity_id);
    if (block.worker_id) node.dataset.workerId = text(block.worker_id);

    const header = pillHeader();
    appendAll(header, [
      statusDot(delivered ? "delivered" : "queued"),
      pillTitle(firstText(block.title, block.name, mode === "recall" ? "Recall" : "Stacked")),
      pillBadge(mode),
      statusBadge(delivered ? "delivered" : "queued", label),
    ]);
    node.appendChild(header);

    const worker = firstText(block.worker_id);
    const deliveredAt = clock(block.delivered_at);
    const meta = metaRow([
      worker ? ["blk-stack-worker blk-enamel", shortId(worker)] : null,
      deliveredAt ? ["blk-stack-delivered-at", deliveredAt] : null,
    ]);
    if (meta) node.appendChild(meta);

    const body = pillBody(firstText(block.text, block.detail, block.summary), ["blk-stack-text"]);
    if (body) node.appendChild(body);
    return node;
  }

  // ---------------------------------------------------------------------------
  // Shared pieces for the Kokonut "frame" family (ai-post, ai-schedule): a tinted
  // 22px frame with a 32px header line and a white 18px card inside it.
  // ---------------------------------------------------------------------------

  const ICON_PATHS = {
    terminal: ["M4 5h16a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1z", "M7 10l3 2-3 2", "M12 15h5"],
    file: ["M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h4", "M14 3l5 5h-5z", "M19 13l-5 5-3 1 1-3 5-5z"],
    web: ["M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z", "M3 12h18", "M12 3c2.5 2.6 3.8 5.6 3.8 9s-1.3 6.4-3.8 9c-2.5-2.6-3.8-5.6-3.8-9S9.5 5.6 12 3z"],
    send: ["M21 3L10 14", "M21 3l-7 18-4-7-7-4z"],
    inbox: ["M3 13l3-8h12l3 8v5a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z", "M3 13h5l1 2h6l1-2h5"],
    tool: ["M14.7 6.3a4 4 0 0 0-5.4 5.4L4 17l3 3 5.3-5.3a4 4 0 0 0 5.4-5.4l-2.5 2.5-2.4-.6-.6-2.4z"],
    clock: ["M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z", "M12 7v5l3 2"],
    check: ["M5 12.5l4.5 4.5L19 7.5"],
    chevron: ["M9 6l6 6-6 6"],
    headset: ["M3 11h3a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-5a9 9 0 0 1 18 0v5a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3", "M21 16v2a4 4 0 0 1-4 4h-5"],
  };

  function strokeIcon(name, size, extra) {
    const svg = svgNode("svg", {
      viewBox: "0 0 24 24", width: size || 16, height: size || 16, fill: "none", stroke: "currentColor",
      "stroke-width": 1.8, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true",
    });
    (ICON_PATHS[name] || ICON_PATHS.tool).forEach((d) => svg.appendChild(svgNode("path", { d })));
    if (extra && svg.classList && typeof svg.classList.add === "function") svg.classList.add(...tokenList(extra));
    return svg;
  }

  function frameHead(left, right) {
    const head = el("div", ["blk-frame-head"]);
    const l = el("span", ["blk-frame-label"]);
    asArray(left).forEach((part) => {
      if (part == null || part === "") return;
      if (typeof part === "string") l.appendChild(el("span", null, part));
      else l.appendChild(part);
    });
    head.appendChild(l);
    if (right) head.appendChild(right);
    return head;
  }

  // The header's right side: a 6px dot plus a short word (ai-post Header).
  function frameStatus(tone, label) {
    const wrap = el("span", ["blk-frame-status"]);
    wrap.dataset.tone = tone;
    wrap.appendChild(el("span", ["blk-frame-dot"]));
    wrap.appendChild(el("span", null, label));
    return wrap;
  }

  function hhmm(ts) {
    const num = Number(ts);
    if (!Number.isFinite(num) || num <= 0) return null;
    const d = new Date(num > 1e12 ? num : num * 1000);
    if (Number.isNaN(d.getTime())) return null;
    const pad = (n) => String(n).padStart(2, "0");
    return {
      month: d.toLocaleString("en-US", { month: "short", timeZone: "UTC" }),
      day: d.getUTCDate(),
      weekday: d.toLocaleString("en-US", { weekday: "short", timeZone: "UTC" }),
      time: `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`,
    };
  }

  // ---------------------------------------------------------------------------
  // 6.6b mail — Kokonut ai-post (kokonut-ai-post.tsx). The message is the
  // caption; the recipient is the one target row with its delivery state.
  // ---------------------------------------------------------------------------

  const MAIL_LIVE = ["sent", "queued"];

  function mailTone(state) {
    const s = text(state).toLowerCase();
    if (["delivered", "read", "replied", "acked", "ack"].includes(s)) return "done";
    if (["failed", "expired", "cancelled", "bounced"].includes(s)) return "failed";
    return "waiting";
  }

  function renderMail(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "mail";
    const state = firstText(block.state, "sent");
    const tone = mailTone(state);
    const inbound = text(block.direction).toLowerCase() === "inbound";
    const from = firstText(block.from_chat, block.from, "unknown");
    const to = firstText(block.to_chat, block.to, "unknown");
    const node = railCard(rawType, { live: MAIL_LIVE.includes(state), extra: ["blk-frame", "blk-mail"] });
    setStandardAttrs(node, ev, rawType, `Mail ${from} to ${to}`);
    if (block.entity_id) node.dataset.entityId = text(block.entity_id);
    node.dataset.state = state;
    if (block.direction) node.dataset.direction = text(block.direction);

    const word = state.charAt(0).toUpperCase() + state.slice(1);
    const summary = tone === "failed" ? "Needs a look" : word;
    node.appendChild(frameHead([firstText(block.title, block.name, block.fast === true ? "Fast mail" : "Mail")], frameStatus(tone, summary)));

    const card = el("div", ["blk-frame-card"]);
    const body = firstText(block.text, block.detail, block.summary);
    if (body.trim()) card.appendChild(el("p", ["blk-mail-text"], body));

    const rows = el("ul", ["blk-mail-rows"]);
    const row = el("li", ["blk-mail-row"]);
    const line = el("div", ["blk-mail-line"]);
    const tile = el("span", ["blk-mail-tile"]);
    tile.appendChild(strokeIcon(inbound ? "inbox" : "send", 14));
    const who = el("span", ["blk-mail-who"]);
    who.appendChild(el("span", ["blk-mail-to"], to));
    const sub = el("span", ["blk-mail-sub"]);
    sub.appendChild(el("span", null, "from "));
    sub.appendChild(el("span", ["blk-mail-from"], from));
    const replyTo = firstText(block.reply_to);
    if (replyTo) {
      sub.appendChild(el("span", null, " · "));
      sub.appendChild(el("span", ["blk-mail-reply-to"], `reply to ${shortId(replyTo)}`));
    }
    if (block.fast === true) {
      sub.appendChild(el("span", null, " · "));
      sub.appendChild(el("span", ["blk-mail-fast"], "fast"));
    }
    who.appendChild(sub);
    const status = el("span", ["blk-mail-status"]);
    status.dataset.tone = tone;
    if (tone === "done") status.appendChild(strokeIcon("check", 14, "blk-mail-check"));
    status.appendChild(el("span", null, tone === "failed" ? "Failed" : word));
    appendAll(line, [tile, who, status]);
    row.appendChild(line);
    if (tone === "failed" && firstText(block.error)) row.appendChild(el("p", ["blk-mail-error"], firstText(block.error)));
    rows.appendChild(row);
    card.appendChild(rows);
    node.appendChild(card);
    return node;
  }

  // ---------------------------------------------------------------------------
  // 6.11b permission — Kokonut ai-tool-approval ApprovalCard for the request
  // (tinted tool icon, plain-words title, mono tool, `$` input, reason, "Don't
  // ask again" check, Deny / Allow, hold-to-allow when destructive); SmoothUI
  // ai-approval's resolved row once decided (the choice fills, the rest go).
  // ---------------------------------------------------------------------------

  const TERMINAL_TOOL = /bash|shell|terminal|exec|command/;
  const FILE_TOOL = /write|edit|file|patch/;
  const WEB_TOOL = /fetch|web|browse|http|search/;
  const SEND_TOOL = /mail|send|message|post/;
  const DESTRUCTIVE = /\brm\s+-[a-z]*[rf]|\bgit\s+(reset\s+--hard|push\s+.*--force|clean\s+-[a-z]*f)|\bdrop\s+(table|database)\b|\bmkfs\b|\bdd\s+if=/i;
  const HOLD_MS = 900;

  function toolKind(tool) {
    const name = text(tool).toLowerCase();
    if (TERMINAL_TOOL.test(name)) return "terminal";
    if (FILE_TOOL.test(name)) return "file";
    if (WEB_TOOL.test(name)) return "web";
    if (SEND_TOOL.test(name)) return "send";
    return "tool";
  }

  const KIND_TITLE = { terminal: "Run a command", file: "Edit a file", web: "Fetch from the web", send: "Send a message", tool: "Use a tool" };

  function resolvedRow(answer, detail) {
    const deny = answer === "deny";
    const row = el("div", ["blk-approval-resolved"]);
    row.dataset.tone = deny ? "deny" : "allow";
    const mark = el("span", ["blk-approval-resolved-mark"]);
    mark.appendChild(strokeIcon("check", 14));
    row.appendChild(mark);
    row.appendChild(el("span", ["blk-approval-resolved-label"], deny ? "Denied" : answer === "always" ? "Always allowed" : "Allowed"));
    if (detail) row.appendChild(el("span", ["blk-approval-resolved-detail"], detail));
    return row;
  }

  function holdToAllow(onConfirm) {
    const btn = makeButton("", ["blk-approval-hold"], null, { "aria-label": "Allow. Press and hold to confirm" });
    btn.appendChild(el("span", null, "Hold to allow"));
    btn.appendChild(el("span", ["blk-approval-hold-fill"], "Hold to allow"));
    let timer = null;
    const stop = () => { btn.classList.remove("is-holding"); if (timer) clearTimeout(timer); timer = null; };
    const start = () => { stop(); btn.classList.add("is-holding"); timer = setTimeout(() => { stop(); onConfirm(); }, HOLD_MS); };
    if (typeof btn.addEventListener === "function") {
      btn.addEventListener("pointerdown", (e) => { if (!e || e.button === 0 || e.button == null) start(); });
      ["pointerup", "pointerleave", "pointercancel", "blur"].forEach((t) => btn.addEventListener(t, stop));
      btn.addEventListener("keydown", (e) => { if ((e.key === " " || e.key === "Enter") && !e.repeat) { e.preventDefault && e.preventDefault(); start(); } });
      btn.addEventListener("keyup", (e) => { if (e.key === " " || e.key === "Enter") stop(); });
      btn.addEventListener("contextmenu", (e) => e.preventDefault && e.preventDefault());
    }
    return btn;
  }

  function renderPermission(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "permission";
    const action = firstText(block.action, "request");
    const tool = firstText(block.tool, block.name, "tool");
    const decision = firstText(block.decision);
    const who = personName(block.who);
    const mode = firstText(block.mode, "ask");
    const command = firstText(block.command);
    const kind = toolKind(tool);
    const destructive = block.destructive === true || DESTRUCTIVE.test(command);
    const node = railCard(rawType, { live: action === "request", tokens: ["blk-red-door"], extra: ["blk-approval"] });
    setStandardAttrs(node, ev, rawType, `Permission: ${tool}`);
    if (block.entity_id) node.dataset.entityId = text(block.entity_id);
    node.dataset.action = action;
    node.dataset.mode = mode;
    if (decision) node.dataset.decision = decision;
    if (destructive) node.dataset.destructive = "true";

    const head = el("header", ["blk-approval-head"]);
    const icon = el("span", ["blk-approval-icon"]);
    icon.dataset.kind = destructive ? "danger" : kind;
    icon.appendChild(strokeIcon(kind, 16));
    appendAll(head, [
      icon,
      el("h3", ["blk-approval-title"], firstText(block.title, KIND_TITLE[kind])),
      el("code", ["blk-approval-tool"], tool),
      destructive ? el("span", ["blk-approval-danger"], "Destructive") : null,
      !destructive && mode !== "ask" ? el("span", ["blk-permission-mode"], mode.replace(/_/g, " ")) : null,
    ]);
    node.appendChild(head);

    if (command) node.appendChild(el("pre", ["blk-permission-command"], command));
    const reason = firstText(block.reason, block.detail !== command ? block.detail : "", block.summary);
    if (reason) node.appendChild(el("p", ["blk-approval-reason"], reason));
    const asker = shortId(block.target_id, 14);
    if (asker && action === "request") node.appendChild(el("p", ["blk-approval-asker"], `Asked by ${asker}`));

    const foot = el("div", ["blk-approval-foot"]);
    if (action === "answer") {
      foot.appendChild(resolvedRow(decision || "allow", who ? `by ${who}` : ""));
      node.appendChild(foot);
      return node;
    }

    foot.classList.add("blk-permission-actions");
    let always = false;
    let decided = false;
    const decide = (answer) => {
      if (decided) return;
      decided = true;
      dispatchPermissionAnswer(ev, answer);
      foot.textContent = "";
      foot.classList.remove("blk-permission-actions");
      foot.appendChild(resolvedRow(answer, ""));
      node.classList.remove("blk-live");
      node.classList.add("blk-settled");
    };
    if (destructive) {
      foot.appendChild(el("span", ["blk-approval-note"], "Asks every time"));
    } else {
      const check = makeButton("", ["blk-approval-always"], () => {
        always = !always;
        check.setAttribute("aria-checked", String(always));
      }, { role: "checkbox", "aria-checked": "false" });
      const box = el("span", ["blk-approval-box"]);
      const svg = svgNode("svg", { viewBox: "0 0 12 12", fill: "none", "aria-hidden": "true" });
      svg.appendChild(svgNode("path", { d: "M2.5 6.2 5 8.5l4.5-5", pathLength: 1, stroke: "currentColor", "stroke-dasharray": 1, "stroke-linecap": "round", "stroke-linejoin": "round", "stroke-width": 1.6 }));
      box.appendChild(svg);
      check.appendChild(box);
      check.appendChild(el("span", null, "Don't ask again for "));
      check.appendChild(el("code", null, tool));
      foot.appendChild(check);
    }
    const btns = el("div", ["blk-approval-btns"]);
    btns.appendChild(makeButton("Deny", ["blk-approval-deny"], () => decide("deny"), { "data-answer": "deny" }));
    btns.appendChild(destructive
      ? holdToAllow(() => decide("allow"))
      : makeButton("Allow", ["blk-approval-allow"], () => decide(always ? "always" : "allow"), { "data-answer": "allow" }));
    foot.appendChild(btns);
    node.appendChild(foot);
    if (typeof node.addEventListener === "function") {
      node.addEventListener("keydown", (e) => { if (e && e.key === "Escape") decide("deny"); });
    }
    return node;
  }

  // ---------------------------------------------------------------------------
  // 6.12b guard — SmoothUI ai-tool-call (smoothui-ai-tool-call.tsx): one row,
  // collapsed by default — ring badge (cross when enforced, open ring for a
  // notice), mono tool name, right note, chevron; the reason opens below.
  // ---------------------------------------------------------------------------

  function guardBadge(enforced) {
    const wrap = el("span", ["blk-toolcall-badge"]);
    wrap.dataset.status = enforced ? "error" : "notice";
    const svg = svgNode("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" });
    svg.appendChild(svgNode("circle", { cx: 12, cy: 12, r: 8, fill: "none", pathLength: 1, "stroke-linecap": "round", "stroke-width": 2 }));
    if (enforced) {
      ["M 9 9 L 15 15", "M 15 9 L 9 15"].forEach((d) => {
        const p = svgNode("path", { d, fill: "none", pathLength: 1, "stroke-dasharray": "1 1", "stroke-linecap": "round", "stroke-width": 2.2 });
        if (p.classList && typeof p.classList.add === "function") p.classList.add("ai-task-draw");
        svg.appendChild(p);
      });
    } else {
      svg.appendChild(svgNode("path", { d: "M12 8.5v4", fill: "none", "stroke-linecap": "round", "stroke-width": 2.2 }));
      svg.appendChild(svgNode("path", { d: "M12 15.6v.01", fill: "none", "stroke-linecap": "round", "stroke-width": 2.6 }));
    }
    wrap.appendChild(svg);
    return wrap;
  }

  function renderGuard(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "guard";
    const kind = firstText(block.kind, "guard");
    const tool = firstText(block.tool, block.name, "tool");
    const enforced = block.enforced === true;
    const node = railCard(rawType, {
      live: false,
      tokens: ["blk-red-door", enforced ? "blk-buffer-stop" : ""],
      extra: ["blk-toolcall"],
    });
    setStandardAttrs(node, ev, rawType, `Guard ${kind}`);
    node.dataset.kind = kind;
    node.dataset.enforced = enforced ? "true" : "false";

    const limit = block.limit != null ? text(block.limit) : "";
    const used = block.used != null ? text(block.used) : "";
    const budget = limit || used ? `${used || "?"} / ${limit || "∞"}` : "";
    const reason = firstText(block.reason, block.detail, block.summary);
    const hint = enforced ? "Override with an allow decision or delegate the step." : "";
    const hasDetail = Boolean(reason || hint);

    const head = makeButton("", ["blk-toolcall-head"], null, hasDetail ? { "aria-expanded": "false" } : { disabled: "true" });
    const name = el("span", ["blk-toolcall-name"]);
    name.appendChild(el("span", ["blk-guard-tool"], tool));
    name.appendChild(el("span", ["blk-toolcall-kind"], kind.replace(/_/g, " ")));
    appendAll(head, [
      guardBadge(enforced),
      name,
      budget ? el("span", ["blk-toolcall-summary", "blk-guard-budget"], budget) : null,
      el("span", ["blk-sr-only"], enforced ? "Blocked" : "Notice"),
    ]);
    if (hasDetail) {
      const chev = el("span", ["blk-toolcall-chevron"]);
      chev.appendChild(strokeIcon("chevron", 14));
      head.appendChild(chev);
    }
    node.appendChild(head);

    if (hasDetail) {
      const detail = el("div", ["blk-toolcall-detail"]);
      detail.hidden = true;
      if (reason) {
        const sec = el("div");
        sec.appendChild(el("p", ["blk-toolcall-label"], "Reason"));
        sec.appendChild(el("div", ["blk-guard-reason"], reason));
        detail.appendChild(sec);
      }
      if (hint) {
        const sec = el("div");
        sec.appendChild(el("p", ["blk-toolcall-label"], "Next"));
        sec.appendChild(el("div", ["blk-guard-hint"], hint));
        detail.appendChild(sec);
      }
      node.appendChild(detail);
      if (typeof head.addEventListener === "function") {
        head.addEventListener("click", () => {
          const open = detail.hidden;
          detail.hidden = !open;
          head.setAttribute("aria-expanded", String(open));
          node.dataset.open = open ? "true" : "false";
        });
      }
    }
    return node;
  }

  // ---------------------------------------------------------------------------
  // 6.17b schedule — Kokonut ai-schedule (kokonut-ai-schedule.tsx), read-only:
  // tinted frame, header (cadence · "Your time · UTC"), one slot row with the
  // calendar tile (month band + day of the next run), title, sub line and a
  // state pill; a footer line says what just happened to it.
  // ---------------------------------------------------------------------------

  const SCHEDULE_DONE = { add: "Scheduled", remove: "Removed", toggle: "" };

  function renderSchedule(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "schedule";
    const action = firstText(block.action, "add");
    const enabled = block.enabled !== false;
    const removed = action === "remove";
    const cron = firstText(block.cron);
    const condition = firstText(block.condition);
    const next = hhmm(block.next_run_ts);
    const live = enabled && !removed && ["add", "toggle", "queued_cond"].includes(action);
    const node = railCard(rawType, { live, tokens: [next ? "blk-departure" : ""], extra: ["blk-frame", "blk-schedule"] });
    setStandardAttrs(node, ev, rawType, `Schedule ${action}`);
    if (block.entity_id) node.dataset.entityId = text(block.entity_id);
    node.dataset.action = action;
    node.dataset.enabled = enabled ? "true" : "false";

    const right = el("span", ["blk-frame-aside"]);
    right.appendChild(strokeIcon("clock", 12));
    right.appendChild(el("span", ["blk-schedule-next"], next ? `next ${next.time} UTC` : "Your time · UTC"));
    node.appendChild(frameHead([
      cron ? el("strong", ["blk-schedule-cron"], cron) : el("strong", null, condition ? "When" : "Once"),
      cron ? " recurring" : condition ? " a condition holds" : "",
    ], right));

    const card = el("div", ["blk-frame-card"]);
    const row = el("div", ["blk-schedule-row"]);
    row.dataset.state = removed ? "removed" : enabled ? "on" : "paused";
    const tileEl = el("span", ["blk-date-tile"]);
    tileEl.appendChild(el("span", ["blk-date-month"], next ? next.month : "—"));
    tileEl.appendChild(el("span", ["blk-date-day"], next ? String(next.day) : "··"));
    const body = el("span", ["blk-schedule-body"]);
    body.appendChild(el("span", ["blk-schedule-title"], firstText(block.title, block.name, block.prompt, "Scheduled run")));
    const sub = el("span", ["blk-schedule-sub"]);
    if (condition) sub.appendChild(el("span", ["blk-schedule-condition"], condition));
    else sub.appendChild(el("span", null, next ? `${next.weekday} · ${next.time}` : "No next run"));
    body.appendChild(sub);
    const pill = el("span", ["blk-schedule-pill"], removed ? "Removed" : enabled ? "On" : "Paused");
    appendAll(row, [tileEl, body, pill]);
    card.appendChild(row);
    node.appendChild(card);

    const doneWord = action === "toggle" ? (enabled ? "Resumed" : "Paused") : SCHEDULE_DONE[action] || action.replace(/_/g, " ");
    const foot = el("div", ["blk-schedule-foot"]);
    if (!removed && enabled) foot.appendChild(strokeIcon("check", 14, "blk-schedule-check"));
    foot.appendChild(el("span", null, doneWord));
    const detail = firstText(block.detail, block.summary);
    if (detail) foot.appendChild(el("span", ["blk-schedule-detail"], ` · ${detail}`));
    node.appendChild(foot);
    return node;
  }

  // ---------------------------------------------------------------------------
  // 6.14b wake — muted system row
  // ---------------------------------------------------------------------------

  function renderWake(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "wake";
    const delivered = block.delivered === true;
    const kind = firstText(block.kind, "wake");
    const source = firstText(block.source_id, block.worker_id, block.source, "unknown");
    const target = firstText(block.target_chat, block.target, "principal");
    const node = railCard(rawType, { live: !delivered, extra: ["ai-conversation"] });
    setStandardAttrs(node, ev, rawType, `Wake from ${source}`);
    if (block.entity_id) node.dataset.entityId = text(block.entity_id);
    node.dataset.kind = kind;

    const header = pillHeader();
    appendAll(header, [
      statusDot(delivered ? "delivered" : "queued"),
      pillTitle(firstText(block.title, block.name, `Wake from ${source}`)),
      pillBadge(kind.replace(/_/g, " ")),
      statusBadge(delivered ? "delivered" : "queued", delivered ? "delivered" : "pending"),
    ]);
    node.appendChild(header);

    const packets = asArray(block.packets);
    const meta = metaRow([
      ["blk-wake-target blk-enamel", `@${target}`],
      packets.length ? ["blk-wake-count", `${packets.length} packet${packets.length === 1 ? "" : "s"}`] : null,
    ]);
    if (meta) node.appendChild(meta);

    const packetList = chipList(packets, "blk-chip blk-wake-packet", 4);
    if (packetList) {
      applyClasses(packetList, ["blk-wake-packets"]);
      node.appendChild(packetList);
    }

    const body = pillBody(firstText(block.text, block.detail, block.summary));
    if (body) node.appendChild(body);
    return node;
  }

  // ---------------------------------------------------------------------------
  // Permission answers leave the card as a DOM event the host turns into a call.
  // ---------------------------------------------------------------------------

  function dispatchPermissionAnswer(ev, answer) {
    const block = ev?.block || {};
    const detail = {
      eventId: ev?.id,
      requestId: block.request_id || block.entity_id || block.id || ev?.id,
      answer: answer,
    };
    if (typeof document !== "undefined" && typeof document.dispatchEvent === "function") {
      let evt;
      try {
        evt = new CustomEvent("subway:permission-answer", { detail: detail, bubbles: true });
      } catch (_e) {
        evt = document.createEvent("CustomEvent");
        evt.initCustomEvent("subway:permission-answer", true, false, detail);
      }
      document.dispatchEvent(evt);
    }
    return detail;
  }


  // ---------------------------------------------------------------------------
  // 6.16b land — merge / conflict card
  // ---------------------------------------------------------------------------

  const LAND_LIVE = ["merge", "conflict"];

  function renderLand(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "land";
    const action = firstText(block.action, "merge");
    const branch = firstText(block.branch, "branch");
    const target = firstText(block.target_branch, "main");
    const files = asArray(block.files);
    const conflicts = asArray(block.conflicts);
    const node = railCard(rawType, {
      live: LAND_LIVE.includes(action),
      tokens: [conflicts.length ? "blk-buffer-stop" : ""],
      extra: ["ai-land"],
    });
    setStandardAttrs(node, ev, rawType, `Land ${branch} to ${target}`);
    if (block.entity_id) node.dataset.entityId = text(block.entity_id);
    node.dataset.action = action;

    const header = pillHeader();
    appendAll(header, [
      statusDot(conflicts.length ? "conflict" : action),
      pillTitle(firstText(block.title, block.name, "Land")),
      pillBadge(action.replace(/_/g, " ")),
      conflicts.length ? statusBadge("conflict", `${conflicts.length} conflict${conflicts.length === 1 ? "" : "s"}`) : null,
    ]);
    node.appendChild(header);

    const route = el("div", ["blk-land-route"]);
    appendAll(route, [
      el("span", ["blk-land-branch", "blk-enamel"], branch),
      el("span", ["blk-land-arrow"], " → "),
      el("span", ["blk-land-target"], target),
    ]);
    node.appendChild(route);

    const meta = metaRow([
      files.length ? ["blk-land-files-count", `${files.length} file${files.length === 1 ? "" : "s"}`] : null,
      block.commit_sha ? ["blk-land-commit", shortId(block.commit_sha)] : null,
    ]);
    if (meta) node.appendChild(meta);

    const fileList = chipList(files.map((file) => basename(file)), "blk-chip blk-land-file", 6);
    if (fileList) node.appendChild(fileList);

    const conflictList = chipList(conflicts.map((file) => basename(file)), "blk-chip blk-land-conflict", 6);
    if (conflictList) node.appendChild(conflictList);

    const body = pillBody(firstText(block.detail, block.summary));
    if (body) node.appendChild(body);
    return node;
  }

  // ---------------------------------------------------------------------------
  // 6.17b code_mode — grouped tool-call accordion
  // ---------------------------------------------------------------------------

  function renderCodeMode(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "code_mode";
    const calls = asArray(block.calls);
    const refused = asArray(block.refused);
    const count = calls.length || Number(block.nested_count) || 0;
    const node = railCard(rawType, {
      live: block.status === "running" || block.live === true,
      extra: ["ai-tool-calls"],
    });
    setStandardAttrs(node, ev, rawType, `Code Mode: ${count} calls`);
    if (block.script_id) node.dataset.scriptId = text(block.script_id);
    node.dataset.callCount = String(count);

    const header = pillHeader();
    appendAll(header, [
      statusDot(block.status === "running" ? "running" : "ok"),
      pillTitle(firstText(block.title, block.name, `Code Mode: ${count} call${count === 1 ? "" : "s"}`)),
      pillBadge("code"),
      block.turns_saved != null ? statusBadge("ok", `${block.turns_saved} turns saved`) : null,
    ]);
    node.appendChild(header);

    if (calls.length) {
      const list = el("div", ["blk-code-calls"]);
      calls.forEach((call) => {
        const ok = call?.ok !== false;
        const row = el("div", ["blk-code-call", ok ? "blk-code-call-ok" : "blk-code-call-err"]);
        appendAll(row, [
          statusDot(ok ? "ok" : "err"),
          el("span", ["blk-code-tool"], firstText(call?.tool, call?.name, "tool")),
          call?.duration_ms != null
            ? el("span", ["blk-code-duration"], formatMs(call.duration_ms))
            : null,
        ]);
        list.appendChild(row);
      });
      node.appendChild(list);
    }

    if (refused.length) {
      const refusedList = chipList(
        refused.map((entry) => (typeof entry === "object" ? firstText(entry.tool, entry.name) : entry)),
        "blk-chip blk-code-refused",
        6,
      );
      if (refusedList) node.appendChild(refusedList);
    }

    const body = pillBody(firstText(block.detail, block.summary));
    if (body) node.appendChild(body);
    return node;
  }

  // ---------------------------------------------------------------------------
  // 6.19b room — dispatch card
  // ---------------------------------------------------------------------------

  function renderRoom(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "room";
    const action = firstText(block.action, "ask_room");
    const participants = asArray(block.participants);
    const collected = block.collected != null ? Number(block.collected) : 0;
    const pending = (action === "ask_room" || action === "collab_sync") && !collected;
    const node = railCard(rawType, { live: pending, extra: ["ai-room"] });
    setStandardAttrs(node, ev, rawType, `Room ${action}`);
    if (block.entity_id) node.dataset.entityId = text(block.entity_id);
    node.dataset.action = action;

    const header = pillHeader();
    appendAll(header, [
      statusDot(pending ? "running" : "ok"),
      pillTitle(firstText(block.title, block.name, "Room")),
      pillBadge(action.replace(/_/g, " ")),
      statusBadge(pending ? "running" : "ok", `${collected} repl${collected === 1 ? "y" : "ies"}`),
    ]);
    node.appendChild(header);

    const chips = chipList(participants, "blk-chip blk-room-participant");
    if (chips) {
      applyClasses(chips, ["blk-room-participants"]);
      node.appendChild(chips);
    }

    const meta = metaRow([
      block.window_s != null ? ["blk-room-window", `${block.window_s}s window`] : null,
    ]);
    if (meta) node.appendChild(meta);

    const body = pillBody(firstText(block.summary, block.detail, block.text));
    if (body) node.appendChild(body);
    return node;
  }

  // ---------------------------------------------------------------------------
  // 6.15b lane_ship — track switch & ship gate bar (also `lanes` alias)
  // ---------------------------------------------------------------------------

  const LANE_LIVE_ACTIONS = ["preflight", "ship_start", "ship_advance"];

  function gateToken(gate) {
    const key = statusKey(gate);
    if (key === "ok") return "blk-enamel";
    if (key === "err") return "blk-buffer-stop";
    return "blk-departure";
  }

  function renderLaneShip(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "lane_ship";
    const lane = firstText(block.lane, block.name, "lane");
    const action = firstText(block.action, "switch");
    const gate = firstText(block.gate_status, "pending");
    const version = firstText(block.version);
    const live = gate === "pending" || LANE_LIVE_ACTIONS.includes(action);
    const node = railCard(rawType, {
      live,
      tokens: [gateToken(gate)],
      extra: ["ai-lane", rawType === "lanes" ? "blk-lane-ship" : ""],
    });
    setStandardAttrs(node, ev, rawType, `Lane ${lane} ${action}`);
    node.dataset.lane = lane;
    node.dataset.action = action;
    node.dataset.gateStatus = gate;

    const header = pillHeader();
    appendAll(header, [
      statusDot(gate),
      el("span", ["blk-pill-title", "blk-lane-name", "blk-enamel"], lane),
      pillBadge(action.replace(/_/g, " "), ["blk-lane-action"]),
      statusBadge(gate, `gate ${gate}`),
    ]);
    node.appendChild(header);

    const meta = metaRow([
      version ? ["blk-lane-version", `v${version.replace(/^v/, "")}`] : null,
    ]);
    if (meta) node.appendChild(meta);

    const body = pillBody(firstText(block.detail, block.summary));
    if (body) node.appendChild(body);
    return node;
  }

  // ---------------------------------------------------------------------------
  // 6.23b lock — track occupancy chip
  // ---------------------------------------------------------------------------

  const LOCK_LABELS = {
    claim: "Claimed",
    claim_symbol: "Claimed symbol",
    signoff: "Signed off",
    release: "Released",
    migrate: "Migrated",
  };

  function renderLock(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "lock";
    const action = firstText(block.action, "claim");
    const entity = firstText(block.entity_id, block.path, "lock");
    const holder = personName(block.holder);
    const fromHolder = personName(block.from_holder);
    const live = action === "claim" || action === "claim_symbol";
    const node = railCard(rawType, {
      live,
      tokens: [live ? "blk-departure" : "blk-enamel"],
      extra: ["ai-lock"],
    });
    setStandardAttrs(node, ev, rawType, `Lock ${entity}`);
    node.dataset.entityId = entity;
    node.dataset.action = action;
    if (holder) node.dataset.holder = holder;

    const header = pillHeader();
    appendAll(header, [
      statusDot(live ? "running" : "ok"),
      el("span", ["blk-pill-title", "blk-lock-entity"], entity),
      pillBadge(LOCK_LABELS[action] || action.replace(/_/g, " "), ["blk-lock-action"]),
    ]);
    node.appendChild(header);

    const route = el("div", ["blk-lock-route"]);
    if (fromHolder && action === "migrate") {
      appendAll(route, [
        el("span", ["blk-lock-from"], fromHolder),
        el("span", ["blk-lock-arrow"], " → "),
      ]);
    }
    appendAll(route, [
      el("span", ["blk-lock-holder", "blk-enamel"], holder || "unclaimed"),
    ]);
    node.appendChild(route);

    if (block.ttl_s != null) {
      node.appendChild(el("div", ["blk-lock-ttl"], `TTL ${block.ttl_s}s`));
    }

    const body = pillBody(firstText(block.detail, block.summary));
    if (body) node.appendChild(body);
    return node;
  }

  // ---------------------------------------------------------------------------
  // 6.20b borrow — skill / MCP lend pill
  // ---------------------------------------------------------------------------

  function renderBorrow(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "borrow";
    const kind = firstText(block.kind, "skill");
    const name = firstText(block.name, "borrowed");
    const tool = firstText(block.tool);
    const ok = block.ok !== false;
    const label = kind === "mcp_server" ? `+${name}${tool ? `:${tool}` : ""}` : `$${name}`;
    const node = railCard(rawType, {
      live: false,
      tokens: [ok ? "" : "blk-buffer-stop"],
      extra: ["ai-borrow"],
    });
    setStandardAttrs(node, ev, rawType, `Borrow ${name}`);
    node.dataset.kind = kind;
    node.dataset.ok = ok ? "true" : "false";

    const header = pillHeader();
    appendAll(header, [
      statusDot(ok ? "ok" : "err"),
      el("span", ["blk-pill-title", "blk-borrow-name"], label),
      pillBadge(kind.replace(/_/g, " ")),
      statusBadge(ok ? "ok" : "err", ok ? "lent" : "unavailable"),
    ]);
    node.appendChild(header);

    const host = firstText(block.host_provider, block.station);
    const meta = metaRow([
      host ? ["blk-borrow-host blk-enamel", host] : null,
      tool ? ["blk-borrow-tool", tool] : null,
    ]);
    if (meta) node.appendChild(meta);

    const body = pillBody(firstText(block.detail, block.summary));
    if (body) node.appendChild(body);
    return node;
  }


  // ---------------------------------------------------------------------------
  // 6.22b thread_lifecycle — station closed banner
  // ---------------------------------------------------------------------------

  const LIFECYCLE_LABELS = {
    close: "Closed",
    archive: "Archived",
    unarchive: "Reopened",
    park: "Parked",
  };

  function renderThreadLifecycle(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "thread_lifecycle";
    const action = firstText(block.action, "close");
    const target = firstText(block.target_thread, block.thread, "thread");
    const label = LIFECYCLE_LABELS[action] || action.replace(/_/g, " ");
    const node = railCard(rawType, {
      live: false,
      tokens: [action === "unarchive" ? "" : "blk-buffer-stop"],
      extra: ["ai-lifecycle"],
    });
    setStandardAttrs(node, ev, rawType, `${label} ${target}`);
    node.dataset.action = action;
    node.dataset.targetThread = target;

    const header = pillHeader();
    appendAll(header, [
      statusDot(action === "unarchive" ? "ok" : "pending"),
      pillTitle(firstText(block.title, block.name, label)),
      el("span", ["blk-lifecycle-target"], target),
      pillBadge(label),
    ]);
    node.appendChild(header);

    const archivedAt = clock(block.archived_at);
    const meta = metaRow([archivedAt ? ["blk-lifecycle-at", archivedAt] : null]);
    if (meta) node.appendChild(meta);

    const body = pillBody(firstText(block.reason, block.detail, block.summary), ["blk-lifecycle-reason"]);
    if (body) node.appendChild(body);
    return node;
  }

  // ---------------------------------------------------------------------------
  // 6.25b budget_mark — telemetry / governor warning pill
  // ---------------------------------------------------------------------------

  const GOVERNOR_LABELS = {
    warn: "warned",
    warning: "warned",
    throttle: "throttled",
    throttled: "throttled",
    block: "blocked",
    blocked: "blocked",
    stop: "stopped",
    stopped: "stopped",
  };

  function renderBudgetMark(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "budget_mark";
    const scope = firstText(block.scope, "thread");
    const tokensIn = Number(block.tokens_in) || 0;
    const tokensOut = Number(block.tokens_out) || 0;
    const used = tokensIn + tokensOut;
    const limit = block.limit_tokens != null ? Number(block.limit_tokens) : null;
    const pct = limit && limit > 0 ? Math.round((used / limit) * 100) : null;
    const governor = firstText(block.governor_action);
    const governorLabel = GOVERNOR_LABELS[governor] || governor;
    const hard = ["block", "blocked", "stop", "stopped"].includes(governor);
    const soft = ["warn", "warning", "throttle", "throttled"].includes(governor);
    const node = railCard(rawType, {
      live: false,
      tokens: [hard ? "blk-buffer-stop" : soft ? "blk-departure" : ""],
      extra: ["ai-response"],
    });
    setStandardAttrs(node, ev, rawType, `Budget ${scope}`);
    node.dataset.scope = scope;
    if (governor) node.dataset.governorAction = governor;

    const header = pillHeader();
    appendAll(header, [
      statusDot(hard ? "blocked" : soft ? "warn" : "ok"),
      pillTitle(firstText(block.title, block.name, "Budget")),
      pillBadge(scope),
      governorLabel ? statusBadge(governor, governorLabel) : null,
    ]);
    node.appendChild(header);

    const pctLabel = pct != null ? `${pct}% ${scope} token budget` : `${used} tokens · ${scope}`;
    node.appendChild(el("div", ["blk-budget-pct"], pctLabel));

    const meta = metaRow([
      ["blk-budget-tokens", `${tokensIn} in / ${tokensOut} out`],
      block.cost_usd != null ? ["blk-budget-cost", `$${Number(block.cost_usd).toFixed(2)}`] : null,
      block.elapsed_s != null ? ["blk-budget-elapsed", `${block.elapsed_s}s`] : null,
      limit != null ? ["blk-budget-limit", `limit ${limit}`] : null,
      block.limit_seconds != null ? ["blk-budget-limit-s", `${block.limit_seconds}s cap`] : null,
    ]);
    if (meta) node.appendChild(meta);

    const body = pillBody(firstText(block.reason, block.detail, block.summary), ["blk-budget-reason"]);
    if (body) node.appendChild(body);
    return node;
  }

  // ---------------------------------------------------------------------------
  // split — compaction wave separator
  // ---------------------------------------------------------------------------

  function splitChips(block) {
    const highlights = asArray(block.highlights);
    if (highlights.length) {
      return highlights.map((item) => ({
        id: firstText(item?.child_thread_id, item?.id, item?.goal),
        label: firstText(item?.goal, item?.label, item?.id, item?.child_thread_id, "child"),
        detail: firstText(item?.decisions, item?.files),
      }));
    }
    const children = asArray(block.children).length ? block.children : asArray(block.child_threads);
    return children.map((child) => {
      if (child && typeof child === "object") {
        return {
          id: firstText(child.thread_id, child.id, child.name),
          label: firstText(child.label, child.name, child.thread_id, child.id, "child"),
          detail: "",
        };
      }
      return { id: text(child), label: text(child), detail: "" };
    });
  }

  function renderSplit(ev, opts) {
    const block = ev?.block || {};
    const rawType = block.type || "split";
    const action = firstText(block.action, block.subtype, block.trigger, block.reason);
    const era = block.era_to != null ? text(block.era_to) : firstText(block.era);
    const title = firstText(
      block.title,
      era
        ? `${action ? action.replace(/_/g, " ") : "Compacted"} · Era ${era}`
        : rawType === "compact" || rawType === "compaction"
          ? "Context compacted"
          : "Split",
    );
    const node = railCard(rawType, { live: false, extra: ["blk-split"] });
    setStandardAttrs(node, ev, rawType, title);
    if (block.era_from != null) node.dataset.eraFrom = text(block.era_from);
    if (block.era_to != null) node.dataset.eraTo = text(block.era_to);
    if (action) node.dataset.action = action;

    const header = pillHeader();
    appendAll(header, [
      pillTitle(title),
      action ? pillBadge(action.replace(/_/g, " ")) : null,
    ]);
    node.appendChild(header);

    const summaryText = firstText(block.summary, block.detail, block.text);
    if (summaryText) {
      if (summaryText.length > 180) {
        const det = el("details", ["blk-split-summary"]);
        const sum = el("summary", ["blk-split-summary-toggle"], summaryText.replace(/\s+/g, " ").trim().slice(0, 110) + "…");
        const body = el("div", ["blk-split-summary-body"]);
        if (typeof opts?.renderMarkdown === "function") body.innerHTML = opts.renderMarkdown(summaryText);
        else body.textContent = summaryText;
        appendAll(det, [sum, body]);
        node.appendChild(det);
      } else {
        const body = pillBody(summaryText);
        if (body) node.appendChild(body);
      }
    }

    const divider = el("div", ["blk-split-wave"]);
    if (divider.setAttribute) divider.setAttribute("aria-hidden", "true");
    node.appendChild(divider);

    const chips = splitChips(block);
    if (chips.length) {
      const wrap = el("div", ["blk-split-chips"]);
      chips.forEach((chip) => {
        const btn = el("button", ["blk-split-chip"], chip.label);
        if (btn.setAttribute) btn.setAttribute("type", "button");
        btn.dataset.childThread = text(chip.id || chip.label);
        if (chip.detail) {
          btn.dataset.detail = chip.detail;
          if (btn.setAttribute) btn.setAttribute("title", chip.detail);
        }
        wrap.appendChild(btn);
      });
      node.appendChild(wrap);
    }
    return node;
  }

  function renderSummary(ev, opts) {
    const block = ev?.block || {};
    const title = firstText(block.title, "Summary");
    const bodyText = firstText(block.text, block.summary, block.content, block.message);
    const provider = firstText(block.provider, ev?.provider, ev?.source);
    const node = railCard("summary", { live: false, extra: ["blk-frame", "blk-summary"] });
    setStandardAttrs(node, ev, "summary", title);

    const right = provider ? el("span", ["blk-frame-aside"], provider) : null;
    node.appendChild(frameHead([el("strong", null, title)], right));

    const det = el("details", ["blk-frame-card", "blk-summary-card"]);
    const preview = bodyText ? bodyText.replace(/\s+/g, " ").trim().slice(0, 120) : "Empty summary";
    const sum = el("summary", ["blk-summary-toggle"], preview);
    det.appendChild(sum);
    if (bodyText) {
      const body = el("div", ["blk-summary-body"]);
      if (typeof opts?.renderMarkdown === "function") body.innerHTML = opts.renderMarkdown(bodyText);
      else body.textContent = bodyText;
      det.appendChild(body);
    }
    det.open = false;
    node.appendChild(det);
    return node;
  }

  // ---------------------------------------------------------------------------
  // principal — handover wave separator
  // ---------------------------------------------------------------------------

  function renderPrincipal(ev) {
    const block = ev?.block || {};
    const rawType = block.type || "principal";
    const fromId = firstText(block.from_id, block.from);
    const toId = firstText(block.to_id, block.to);
    const toProvider = firstText(block.to_provider);
    const toModel = firstText(block.to_model);
    const reason = firstText(block.reason, block.detail, block.summary);
    const node = railCard(rawType, { live: false, extra: ["blk-principal"] });
    setStandardAttrs(node, ev, rawType, firstText(block.title, "Principal"));
    node.dataset.fromId = fromId;
    node.dataset.toId = toId;

    const header = pillHeader();
    header.appendChild(pillTitle(firstText(block.title, "Principal")));
    if (toProvider) header.appendChild(pillBadge(toProvider));
    if (toModel) header.appendChild(pillBadge(toModel));
    node.appendChild(header);

    const body = pillBody(reason);
    if (body) node.appendChild(body);

    const separator = el("div", ["blk-principal-separator"]);
    separator.appendChild(el("span", ["blk-principal-crown"], "♛ "));

    const wave = el("span", ["blk-principal-wave"]);
    const route = [shortId(fromId), shortId(toId)].filter(Boolean).join(" → ");
    wave.textContent = route || "principal wave";
    separator.appendChild(wave);
    node.appendChild(separator);

    const moves = block.moves && typeof block.moves === "object" ? block.moves : null;
    if (moves) {
      const parts = [];
      if (moves.spools_rebound != null) parts.push(`${moves.spools_rebound} spools`);
      if (moves.permissions_rerouted != null) parts.push(`${moves.permissions_rerouted} permissions`);
      if (moves.leases_migrated != null) parts.push(`${moves.leases_migrated} leases`);
      if (parts.length) {
        const moveRow = el("div", ["blk-principal-moves"], parts.join(" · "));
        if (moveRow.setAttribute) moveRow.setAttribute("title", parts.join(" · "));
        node.appendChild(moveRow);
      }
    }
    return node;
  }

  // ---------------------------------------------------------------------------
  // handoff — Kokonut ai-handoff (kokonut-ai-handoff.tsx), settled: the tinted
  // frame with a "Handing over to <agent>" header and a state on the right, the
  // white card captioned "They'll see this…" listing what was carried over (a
  // drawn check per item), the avatar row (receiving agent first, ringed), then
  // the "<agent> joined" divider under the frame.
  // ---------------------------------------------------------------------------

  // The shared list in plain words: what the receiving agent got with the chat.
  function handoffShared(block) {
    const out = asArray(block.shared).map((x) => text(x)).filter(Boolean);
    if (out.length) return out;
    const stats = block.stats && typeof block.stats === "object" ? block.stats : {};
    if (stats.raw_tokens != null && stats.normalized_tokens != null) {
      out.push(`Context of ${stats.raw_tokens} → ${stats.normalized_tokens} tokens`);
    } else if (stats.raw_tokens != null) {
      out.push(`Context of ${stats.raw_tokens} tokens`);
    }
    if (stats.reduction_pct != null) out.push(`${stats.reduction_pct}% smaller than the original`);
    if (stats.k != null) out.push(`Last ${stats.k} turns kept word for word`);
    if (stats.transcript_clipped && stats.transcript_chars != null && stats.transcript_full_chars != null) {
      out.push(`Bridge transcript clipped to ${stats.transcript_chars} of ${stats.transcript_full_chars} chars`);
    }
    const stages = asArray(stats.stages).length;
    if (stages) out.push(`${stages} preparation stage${stages === 1 ? "" : "s"}`);
    const detail = firstText(block.detail, block.summary);
    if (detail) out.push(detail);
    return out;
  }

  // Provider marks come from the composer's logo table (window.SubwayProviderStyle); a provider without
  // one keeps its initial. "antigravity/gemini-3" looks up "antigravity".
  function handoffAvatar(name, cls) {
    const raw = String(name || "").trim();
    const key = raw.split("/")[0].toLowerCase();
    const S = (typeof window !== "undefined" && window.SubwayProviderStyle) || {};
    const style = S[key];
    const a = el("span", ["blk-handoff-avatar", cls || ""]);
    a.title = (style && style.label) || raw;
    if (style && style.src) {
      const img = el("img", ["blk-handoff-logo"]);
      img.src = style.src;
      img.alt = "";
      if (img.setAttribute) img.setAttribute("aria-hidden", "true");
      a.appendChild(img);
      a.dataset.logo = "true";
    } else {
      a.textContent = (raw[0] || "?").toUpperCase();
    }
    return a;
  }

  // Source timings (ai-handoff): a place in line per step, the picked agent held for
  // PICK_MS, then the card folds and the joined line comes in.
  const HANDOFF_STEP_MS = 1300;
  const HANDOFF_PICK_MS = 900;
  const HANDOFF_FRESH_S = 20;

  function handoffIsFresh(ev) {
    const ts = Number(ev?.ts);
    if (!Number.isFinite(ts) || ts <= 0) return false;
    const ms = ts > 1e12 ? ts : ts * 1000;
    return Date.now() - ms < HANDOFF_FRESH_S * 1000;
  }

  function reducedMotion() {
    try { return !!(typeof window !== "undefined" && window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches); }
    catch (_e) { return false; }
  }

  function renderHandoff(ev, opts) {
    const block = ev?.block || {};
    const rawType = block.type || "handoff";
    const fromProvider = firstText(block.from_provider, block.from);
    const toProvider = firstText(block.to_provider, block.to);
    const fromModel = firstText(block.from_model);
    const toModel = firstText(block.to_model);
    const method = firstText(block.method, block.mode);
    const failed = block.ok === false || firstText(block.status) === "failed";
    const crossProvider = Boolean(fromProvider && toProvider && fromProvider !== toProvider);
    const node = railCard(rawType, { live: false, extra: ["blk-frame", "blk-handoff"] });
    setStandardAttrs(node, ev, rawType, firstText(block.title, "Handoff"));
    node.dataset.fromProvider = fromProvider;
    node.dataset.toProvider = toProvider;
    if (crossProvider) node.dataset.crossProvider = "true";
    if (method) node.dataset.method = method;

    const fromLabel = fromProvider && fromModel ? `${fromProvider}/${fromModel}` : fromProvider || "unknown";
    const toLabel = toProvider && toModel ? `${toProvider}/${toModel}` : toProvider || "unknown";
    const agentName = toModel || toProvider || "Agent";
    const shared = handoffShared(block);

    // Open card (waiting / picking): header, shared list, team row.
    const lead = el("span", ["blk-handoff-lead"]);
    lead.appendChild(strokeIcon("headset", 14, "blk-handoff-icon"));
    lead.appendChild(el("span", null, "Handing over to "));
    lead.appendChild(el("span", ["blk-handoff-to"], toLabel));
    const place = el("span", ["blk-frame-aside", "blk-handoff-place"], failed ? "Failed" : "Joined");
    node.appendChild(frameHead([lead], place));

    const card = el("div", ["blk-frame-card"]);
    if (shared.length) {
      card.appendChild(el("p", ["blk-handoff-caption"], "They\u2019ll see this, so nothing is asked twice"));
      const list = el("ul", ["blk-handoff-shared", "blk-handoff-stats"]);
      shared.forEach((item, idx) => {
        const li = el("li", ["blk-handoff-item"]);
        if (li.style && typeof li.style.setProperty === "function") li.style.setProperty("--i", String(idx));
        li.appendChild(strokeIcon("check", 14, "blk-handoff-check"));
        li.appendChild(el("span", null, item));
        list.appendChild(li);
      });
      card.appendChild(list);
    }
    const team = el("div", ["blk-handoff-team"]);
    // One seat: the agent handing over sits in it until the new one is picked, then fades out as the
    // new agent's mark fades in and takes the ring. Settled history shows the new agent only.
    const avatars = el("span", ["blk-handoff-avatars", "blk-handoff-swap"]);
    if (fromProvider) avatars.appendChild(handoffAvatar(fromProvider, "is-from"));
    avatars.appendChild(handoffAvatar(toProvider || toLabel, "is-picked"));
    team.appendChild(avatars);
    const hint = el("span", ["blk-handoff-hint"]);
    const hintLead = el("span", null, "from ");
    hint.appendChild(hintLead);
    hint.appendChild(el("span", ["blk-handoff-from"], fromLabel));
    if (method) hint.appendChild(el("span", ["blk-handoff-method"], ` · ${method}`));
    team.appendChild(hint);
    card.appendChild(team);
    node.appendChild(card);

    // Folded line (joined / failed): the source's settled state. It opens the card again.
    const folded = el("button", ["blk-handoff-folded"]);
    folded.type = "button";
    folded.setAttribute("aria-expanded", "false");
    folded.appendChild(strokeIcon("headset", 14, "blk-handoff-icon"));
    folded.appendChild(el("span", ["blk-handoff-folded-text"], failed
      ? `Handoff to ${toLabel} failed`
      : `Handed over to ${toLabel}${shared.length ? ` with ${shared.length} detail${shared.length === 1 ? "" : "s"}` : ""}`));
    if (typeof folded.addEventListener === "function") {
      folded.addEventListener("click", () => {
        const open = node.dataset.open !== "true";
        node.dataset.open = open ? "true" : "false";
        folded.setAttribute("aria-expanded", String(open));
      });
    }
    // A cross-provider hop settles like a model switch: one joined pill, no second
    // "Handed over to …" line. The folded summary stays in the DOM for assistive
    // tech and tests, but the joined pill below is the visible toggle. Failures keep
    // the folded line because it is the only visible explanation of what went wrong.
    if (crossProvider && !failed && folded.style && typeof folded.style.setProperty === "function") {
      folded.style.setProperty("display", "none", "important");
    }
    node.appendChild(folded);

    if (!failed) {
      const joined = el("div", ["blk-handoff-joined"]);
      joined.appendChild(el("span", ["blk-handoff-rule"]));
      const who = el("span", ["blk-handoff-who"]);
      who.appendChild(handoffAvatar(toProvider || toLabel, "is-small"));
      who.appendChild(el("span", ["blk-handoff-name"], agentName));
      who.appendChild(el("span", null, toModel && toProvider ? ` from ${toProvider} joined` : " joined"));
      joined.appendChild(who);
      joined.appendChild(el("span", ["blk-handoff-rule"]));
      if (crossProvider) {
        // The pill is the summary; clicking it unveils the full handoff card.
        joined.dataset.toggle = "true";
        if (joined.setAttribute) {
          joined.setAttribute("role", "button");
          joined.setAttribute("tabindex", "0");
          joined.setAttribute("aria-expanded", "false");
          joined.setAttribute("aria-label", `${agentName}${toProvider ? ` from ${toProvider}` : ""} joined. Show handoff details`);
        }
        if (joined.style) joined.style.cursor = "pointer";
        const toggle = () => {
          const open = node.dataset.open !== "true";
          node.dataset.open = open ? "true" : "false";
          if (joined.setAttribute) joined.setAttribute("aria-expanded", String(open));
        };
        if (typeof joined.addEventListener === "function") {
          joined.addEventListener("click", toggle);
          joined.addEventListener("keydown", (e) => {
            if (!e || (e.key !== "Enter" && e.key !== " " && e.key !== "Spacebar")) return;
            if (typeof e.preventDefault === "function") e.preventDefault();
            toggle();
          });
        }
      }
      node.appendChild(joined);
    }

    // History renders settled. A handoff that just happened plays the source's demo:
    // next in line → "<agent> is joining" (held PICK_MS) → fold + joined line.
    const play = !failed && (opts?.demo === true || (opts?.demo !== false && handoffIsFresh(ev) && !reducedMotion()));
    node.dataset.state = failed ? "failed" : play ? "waiting" : "joined";
    node.dataset.open = "false";
    if (play) {
      place.textContent = "Next in line";
      hintLead.textContent = "Usually joins in a moment · from ";
      setTimeout(() => {
        node.dataset.state = "picking";
        place.textContent = `${agentName} is joining`;
        hintLead.textContent = `${agentName} picked it up · from `;
        setTimeout(() => {
          node.dataset.state = "joined";
          place.textContent = "Joined";
          hintLead.textContent = "from ";
        }, HANDOFF_PICK_MS);
      }, HANDOFF_STEP_MS);
    }
    return node;
  }

  function renderTerminalRemote(ev) {
    const block = ev?.block || {};
    const station = firstText(block.station, block.station_name, block.station_id, "Unknown station");
    const command = firstText(block.command, block.cmd);
    const rawOutput = block.output ?? block.result ?? block.text ?? "";
    let output = "";
    if (typeof rawOutput === "string") {
      output = rawOutput;
    } else if (rawOutput != null) {
      try { output = JSON.stringify(rawOutput, null, 2); } catch (_) { output = text(rawOutput); }
    }

    const node = railCard("terminal_remote", { extra: ["blk-tool-result"] });
    setStandardAttrs(node, ev, "terminal_remote", `Remote terminal at ${station}`);

    const header = pillHeader(["blk-tool-summary"]);
    header.appendChild(statusDot(block.ok === false || block.exit_code > 0 ? "err" : "ok"));
    header.appendChild(el("span", ["blk-tool-name"], station));
    node.appendChild(header);

    if (command) {
      const commandRow = el("div", ["blk-tool-row"]);
      commandRow.appendChild(el("span", ["blk-tool-lbl"], "CMD"));
      commandRow.appendChild(el("pre", ["blk-tool-args"], command));
      node.appendChild(commandRow);
    }
    if (output) {
      const outputRow = el("div", ["blk-tool-row"]);
      outputRow.appendChild(el("span", ["blk-tool-lbl"], "OUT"));
      outputRow.appendChild(el("pre", ["blk-tool-output"], output));
      node.appendChild(outputRow);
    }

    const media = Array.isArray(block.media) ? block.media : block.media == null ? [] : [block.media];
    if (media.length) {
      const mediaRow = el("div", ["blk-tool-row", "blk-terminal-remote-media"]);
      mediaRow.appendChild(el("span", ["blk-tool-lbl"], "MEDIA"));
      const mediaBody = el("div", ["blk-tool-body"]);
      media.forEach((item) => {
        const details = item && typeof item === "object" ? item : {};
        const rawUrl = typeof item === "string" ? item : firstText(details.url, details.src, details.href);
        const caption = typeof item === "string" ? item : firstText(details.caption, details.name, details.filename, details.path, rawUrl);
        const url = /^(https?:\/\/|\/(?!\/)|\.{1,2}\/|data:image\/(?:png|gif|jpe?g|webp);base64,)/i.test(rawUrl)
          ? rawUrl
          : "";
        if (!url) {
          mediaBody.appendChild(el("span", ["blk-tool-desc"], caption || text(item)));
          return;
        }

        const link = document.createElement("a");
        applyClasses(link, ["blk-tool-name"]);
        link.setAttribute("href", url);
        link.setAttribute("target", "_blank");
        link.setAttribute("rel", "noopener noreferrer");
        const isImage = /^image\//i.test(text(details.mime || details.type)) ||
          /\.(?:png|jpe?g|gif|webp|svg)(?:[?#]|$)/i.test(url);
        if (isImage) {
          const image = document.createElement("img");
          image.src = url;
          image.alt = caption || "Remote terminal media";
          link.appendChild(image);
        } else {
          link.textContent = caption || url;
        }
        mediaBody.appendChild(link);
      });
      mediaRow.appendChild(mediaBody);
      node.appendChild(mediaRow);
    }
    return node;
  }

  // ---------------------------------------------------------------------------
  // Registration
  // ---------------------------------------------------------------------------

  const RENDERERS = {
    task: renderTaskList,
    task_list: renderTaskList,
    queue_item: renderQueueList,
    queue_list: renderQueueList,
    stack: renderStack,
    mail: renderMail,
    wake: renderWake,
    permission: renderPermission,
    guard: renderGuard,
    land: renderLand,
    code_mode: renderCodeMode,
    room: renderRoom,
    lane_ship: renderLaneShip,
    lanes: renderLaneShip,
    borrow: renderBorrow,
    schedule: renderSchedule,
    thread_lifecycle: renderThreadLifecycle,
    budget_mark: renderBudgetMark,
    lock: renderLock,
    split: renderSplit,
    compact: renderSplit,
    compaction: renderSplit,
    summary: renderSummary,
    principal: renderPrincipal,
    handoff: renderHandoff,
    terminal_remote: renderTerminalRemote,
  };

  Object.keys(RENDERERS).forEach((type) => {
    api.registerRenderer(type, RENDERERS[type]);
  });

  Object.assign(api, {
    renderTaskBlock: renderTaskList,
    renderQueueItemBlock: renderQueueList,
    renderStackBlock: renderStack,
    renderMailBlock: renderMail,
    renderWakeBlock: renderWake,
    renderPermissionBlock: renderPermission,
    renderGuardBlock: renderGuard,
    renderLandBlock: renderLand,
    renderCodeModeBlock: renderCodeMode,
    renderRoomBlock: renderRoom,
    renderLaneShipBlock: renderLaneShip,
    renderLanesBlock: renderLaneShip,
    renderBorrowBlock: renderBorrow,
    renderScheduleBlock: renderSchedule,
    renderThreadLifecycleBlock: renderThreadLifecycle,
    renderBudgetMarkBlock: renderBudgetMark,
    renderLockBlock: renderLock,
    renderSplitBlock: renderSplit,
    renderPrincipalBlock: renderPrincipal,
    renderHandoffBlock: renderHandoff,
  });

  return api;
});
