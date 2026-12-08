/* generic_block.js — unified, self-styling renderer for canonical + unknown blocks.

   window.SubwayGenericBlock:
     render(doc, block, opts) -> DOM node
     canRender(block)         -> bool

   Renders canonical provider-agnostic `question`, `tasks`, `plan` blocks with
   Subway's unified card styling, and renders ANY `type: "unknown"` (or any
   unrecognized future `block.type`) using ONE unified self-styling fallback
   card styled strictly with Subway CSS variables:
     var(--surface) var(--border) var(--hair) var(--text) var(--ink)
     var(--muted) var(--accent)

   Unknown cards: header pill (raw_type + optional title), clean text body or
   key-value table for `fields`, clickable choice buttons for
   `options`/`choices`/`actions` (click dispatches a `subway:block-reply`
   CustomEvent AND inserts a formatted reply into the `#cmpText` composer),
   and a collapsible <details> raw JSON inspector.

   hud_next/blocks.js hooks this in as the fallback renderer. Node-testable:
   builds plain DOM via `doc`, never throws. */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  root.SubwayGenericBlock = api;
  /* also expose on `window` explicitly when present */
  if (typeof root.window === "object" && root.window && root.window !== root) {
    root.window.SubwayGenericBlock = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function (root) {
  "use strict";

  const CANONICAL_TYPES = [
    "text", "thinking", "tool_call", "tool_result", "question", "tasks",
    "plan", "attachment", "notice", "unknown",
  ];
  /* canonical types that renderQuestionBlock/tool renderers already cover in
     blocks.js; SubwayGenericBlock renders them too when called directly. */
  const GENERIC_TYPES = ["question", "tasks", "plan", "unknown", "thread_digest"];

  const TITLE_KEYS = ["title", "name", "heading", "summary", "label", "header", "subject"];
  const TEXT_KEYS = [
    "text", "body", "message", "content", "description", "detail", "details",
    "summary", "prompt", "question", "markdown", "output",
  ];
  const OPTION_KEYS = ["options", "choices", "actions"];
  const FIELD_SKIP_KEYS = [
    "type", "raw_type", "raw_kind", "raw", "raw_json", "fields",
    "options", "choices", "actions", "title", "text", "body",
    "message", "content", "description", "detail", "details",
  ];

  // ---------- tiny DOM helpers (never throw) ----------

  function escapeHtml(s) {
    if (s == null) return "";
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function addClasses(el, cls) {
    if (!el) return el;
    const list = String(cls || "").split(/\s+/).filter(Boolean);
    if (el.classList && typeof el.classList.add === "function") {
      try { el.classList.add.apply(el.classList, list); return el; } catch (_) { /* fall through */ }
    }
    const cur = String(el.className || "").split(/\s+/).filter(Boolean);
    for (const c of list) if (cur.indexOf(c) < 0) cur.push(c);
    el.className = cur.join(" ");
    return el;
  }

  function setAttr(el, k, v) {
    if (el && typeof el.setAttribute === "function") {
      try { el.setAttribute(k, String(v)); } catch (_) { /* noop */ }
    }
    return el;
  }

  function append(parent, child) {
    if (parent && child && typeof parent.appendChild === "function") {
      try { parent.appendChild(child); } catch (_) { /* noop */ }
    }
    return child;
  }

  function mk(doc, tag, cls, text) {
    const n = doc.createElement(tag);
    if (cls) addClasses(n, cls);
    if (text != null) n.textContent = String(text);
    return n;
  }

  // ---------- value extraction ----------

  function isObj(v) { return v != null && typeof v === "object" && !Array.isArray(v); }

  function jsonValue(raw) {
    if (typeof raw !== "string") return raw;
    const t = raw.trim();
    if (!t || (t[0] !== "[" && t[0] !== "{")) return raw;
    try { return JSON.parse(t); } catch (_) { return raw; }
  }

  function cleanText(value) {
    if (value == null) return "";
    if (typeof value === "string") return value.trim();
    if (typeof value === "boolean") return value ? "true" : "false";
    if (typeof value === "number") return String(value);
    if (Array.isArray(value)) {
      return value.map(cleanText).filter(Boolean).join("\n").trim();
    }
    if (isObj(value)) {
      for (const k of TEXT_KEYS) {
        if (k in value) {
          const out = cleanText(value[k]);
          if (out) return out;
        }
      }
      return "";
    }
    return String(value).trim();
  }

  function extractTitle(block) {
    for (const k of TITLE_KEYS) {
      const v = block[k];
      if (typeof v === "string" && v.trim()) return v.trim();
      if (typeof v === "number" && !Number.isNaN(v)) return String(v);
    }
    return "";
  }

  function extractText(block, title) {
    for (const k of TEXT_KEYS) {
      if (!(k in block)) continue;
      const out = cleanText(block[k]);
      if (out) return out;
    }
    return title || "";
  }

  function rawTypeOf(block) {
    if (!block || typeof block !== "object") return "unknown";
    return String(
      block.raw_type || block.raw_kind || block.rawType || block.type || "unknown"
    ) || "unknown";
  }

  // ---------- interactive options ----------

  function optionLabel(o) {
    if (o == null) return "";
    if (typeof o === "string") return o;
    if (typeof o !== "object") return String(o);
    const v = o.label ?? o.title ?? o.text ?? o.name ?? o.value ?? o.key ?? o.action ?? o.id ?? "";
    return v == null ? "" : String(v);
  }

  function optionValue(o) {
    if (o == null) return "";
    if (typeof o !== "object") return String(o);
    const v = o.value ?? o.label ?? o.title ?? o.text ?? o.name ?? o.key ?? o.action ?? o.id ?? "";
    return v == null ? "" : v;
  }

  function optionDescription(o) {
    if (!isObj(o)) return "";
    const v = o.description ?? o.desc ?? o.detail ?? o.summary ?? "";
    return v == null ? "" : String(v);
  }

  function extractOptions(block) {
    for (const k of OPTION_KEYS) {
      let v = jsonValue(block[k]);
      if (Array.isArray(v)) return v.filter((x) => x != null && x !== "");
    }
    /* nested `fields.options` / `raw.options` shapes */
    for (const nestKey of ["fields", "raw"]) {
      const nest = block[nestKey];
      if (isObj(nest)) {
        for (const k of OPTION_KEYS) {
          let v = jsonValue(nest[k]);
          if (Array.isArray(v)) return v.filter((x) => x != null && x !== "");
        }
      }
    }
    return [];
  }

  // ---------- formatted reply ----------

  function formatReply(block, option) {
    const rawType = rawTypeOf(block);
    const title = extractTitle(block);
    const label = optionLabel(option);
    const head = title || rawType || "";
    const tail = label || String(optionValue(option) ?? "");
    return head ? head + ": " + tail : tail;
  }

  function emitReply(doc, el, block, option) {
    const reply = formatReply(block, option);
    const detail = {
      block: block || null,
      raw_type: rawTypeOf(block),
      title: extractTitle(block),
      option: option == null ? null : option,
      label: optionLabel(option),
      value: optionValue(option),
      /* formatted reply text, under every common key name */
      reply: reply,
      text: reply,
      message: reply,
      formatted: reply,
      formattedReply: reply,
    };
    let event = null;
    const CE =
      (root && typeof root.CustomEvent === "function" && root.CustomEvent) ||
      (typeof CustomEvent === "function" ? CustomEvent : null);
    try {
      event = CE
        ? new CE("subway:block-reply", { detail, bubbles: true, cancelable: true })
        : { type: "subway:block-reply", detail, bubbles: true, cancelable: true, preventDefault() {}, stopPropagation() {} };
    } catch (_) {
      event = { type: "subway:block-reply", detail, bubbles: true, cancelable: true, preventDefault() {}, stopPropagation() {} };
    }
    /* dispatch once: on the document (bubbles up), else on the element */
    const target =
      doc && typeof doc.dispatchEvent === "function" ? doc :
      (el && typeof el.dispatchEvent === "function" ? el : null);
    if (target) {
      try { target.dispatchEvent(event); } catch (_) { /* noop */ }
    }
    /* `subway:block-reply` also surfaces on window in the browser */
    if (root && typeof root.dispatchEvent === "function" && root !== target && !target) {
      try { root.dispatchEvent(event); } catch (_) { /* noop */ }
    }
    insertIntoComposer(doc, reply);
    return reply;
  }

  function insertIntoComposer(doc, text) {
    if (!text) return false;
    let ta = null;
    try {
      const d = doc || (root && root.document);
      if (d && typeof d.getElementById === "function") ta = d.getElementById("cmpText");
      if (!ta && root && root.document && typeof root.document.getElementById === "function") {
        ta = root.document.getElementById("cmpText");
      }
    } catch (_) { ta = null; }
    if (!ta) return false;
    try {
      const dd = doc || (root && root.document);
      const body = dd && dd.body;
      if (body && body.classList && body.classList.contains("hp-cmp-collapsed")) {
        body.classList.remove("hp-cmp-collapsed");
        try { root.sessionStorage.setItem("hp-cmp-collapsed", "0"); } catch (_) { /* noop */ }
      }
    } catch (_) { /* noop */ }
    try {
      const cur = ta.value == null ? "" : String(ta.value);
      ta.value = cur.trim() ? cur.replace(/\s*$/, "") + "\n" + text : text;
      /* notify the app without submitting */
      const ev = { type: "input", bubbles: true };
      if (typeof ta.dispatchEvent === "function") {
        try { ta.dispatchEvent(ta._makeEvent ? ta._makeEvent("input") : ev); } catch (_) { /* noop */ }
      }
      if (typeof ta.focus === "function") { try { ta.focus(); } catch (_) { /* noop */ } }
    } catch (_) { /* noop */ }
    return true;
  }

  // ---------- flat fields ----------

  function scalarValue(v) {
    if (v == null) return "";
    if (typeof v === "string") return v;
    if (typeof v === "number" || typeof v === "boolean") return v;
    return null;
  }

  function flatFields(block) {
    const out = {};
    const flatten = (value, prefix, depth) => {
      if (depth > 6) return;
      if (isObj(value)) {
        for (const k of Object.keys(value)) {
          const key = String(k);
          if (!prefix && FIELD_SKIP_KEYS.indexOf(key) >= 0) continue;
          const full = prefix ? prefix + "." + key : key;
          const v = value[k];
          if (isObj(v)) { flatten(v, full, depth + 1); }
          else if (Array.isArray(v)) {
            const scalars = v.every((x) => !isObj(x) && !Array.isArray(x));
            if (scalars) out[full] = v.slice();
            else flatten(v, full, depth + 1);
          } else {
            const s = scalarValue(v);
            out[full] = s == null ? "" : s;
          }
        }
      } else if (Array.isArray(value)) {
        value.forEach((v, i) => {
          const full = prefix ? prefix + "." + i : String(i);
          if (isObj(v) || Array.isArray(v)) flatten(v, full, depth + 1);
          else { const s = scalarValue(v); out[full] = s == null ? "" : s; }
        });
      }
    };
    /* explicit `fields` map first (Python-normalized canonical unknown) */
    const extra = {};
    flatten(block, "", 0);
    if (isObj(block.fields)) {
      for (const k of Object.keys(block.fields)) extra[k] = block.fields[k];
    }
    const merged = Object.assign({}, out);
    for (const k of Object.keys(extra)) {
      if (merged[k] == null || merged[k] === "") merged[k] = extra[k];
    }
    delete merged.type;
    return merged;
  }

  function jsonInspectorPayload(block) {
    try {
      if (isObj(block) && "raw" in block && block.raw != null) return block.raw;
      return block;
    } catch (_) { return block; }
  }

  function safeJson(v) {
    try { return JSON.stringify(v, null, 2); } catch (_) { return String(v); }
  }

  // ---------- canRender ----------

  function canRender(block) {
    if (!isObj(block)) return false;
    const t = String(block.type || "").trim();
    if (!t) return false;
    if (GENERIC_TYPES.indexOf(t) >= 0) return true;
    /* any unrecognized future block type */
    return CANONICAL_TYPES.indexOf(t) < 0;
  }

  // ---------- canonical: question ----------

  function normalizeQuestion(q) {
    const item = isObj(q) ? q : { question: q == null ? "" : String(q) };
    const options = [];
    const rawOpts = jsonValue(item.options ?? item.choices ?? []);
    for (const o of (Array.isArray(rawOpts) ? rawOpts : [])) {
      if (o == null) continue;
      const label = optionLabel(o);
      if (!label) continue;
      const opt = { label };
      const desc = optionDescription(o);
      if (desc) opt.description = desc;
      if (isObj(o) && o.value != null) opt.value = String(o.value);
      options.push(opt);
    }
    return {
      question: String(item.question ?? item.prompt ?? item.text ?? item.title ?? ""),
      header: String(item.header ?? item.tag ?? item.title ?? ""),
      options,
      multiSelect: Boolean(item.multiSelect || item.is_multi_select || item.multiple || item.selectionMode === "multiple"),
    };
  }

  function renderQuestion(doc, block, opts, el) {
    const rawQ = jsonValue(block.questions ?? block.items ?? []);
    let questions = Array.isArray(rawQ) ? rawQ.map(normalizeQuestion) : [];
    if (!questions.length && (block.question || block.prompt)) {
      questions = [normalizeQuestion({
        question: block.question ?? block.prompt,
        header: block.header ?? "",
        options: jsonValue(block.options ?? block.choices ?? []),
        multiSelect: block.multiSelect,
      })];
    }
    addClasses(el, "sbg-question");
    setAttr(el, "data-slot", "question");
    append(el, mk(doc, "div", "sbg-head sbg-card-h",
      questions.length === 1 ? "Question" : questions.length + " questions"));
    questions.forEach((q, qi) => {
      const box = mk(doc, "div", "sbg-q-group");
      setAttr(box, "data-slot", "question-group");
      if (q.header) append(box, mk(doc, "span", "sbg-tag", q.header));
      if (q.question) append(box, mk(doc, "p", "sbg-q-text", q.question));
      const list = mk(doc, "div", "sbg-q-opts");
      setAttr(list, "data-slot", "question-options");
      setAttr(list, "role", q.multiSelect ? "group" : "radiogroup");
      for (const opt of q.options) {
        const btn = mk(doc, "button", "sbg-q-opt");
        btn.type = "button";
        setAttr(btn, "data-slot", "question-option");
        setAttr(btn, "data-label", opt.label);
        setAttr(btn, "role", q.multiSelect ? "checkbox" : "radio");
        append(btn, mk(doc, "b", "", opt.label));
        if (opt.description) append(btn, mk(doc, "span", "sbg-muted", opt.description));
        if (typeof btn.addEventListener === "function") {
          btn.addEventListener("click", () => {
            emitReply(doc, btn, block, { label: opt.label, value: opt.value ?? opt.label, question: q.question });
          });
        }
        append(list, btn);
      }
      append(box, list);
      append(el, box);
    });
    if (block.origin_tool) append(el, mk(doc, "span", "sbg-origin", String(block.origin_tool)));
    return el;
  }

  // ---------- canonical: tasks ----------

  function taskStatus(t) {
    const s = String((t && (t.status || t.state)) || "pending").toLowerCase();
    if (s === "completed" || s === "done" || s === "complete" || s === "success") return "done";
    if (s === "in_progress" || s === "in-progress" || s === "running" || s === "active") return "in_progress";
    if (s === "failed" || s === "error" || s === "cancelled" || s === "canceled") return "failed";
    return "pending";
  }

  function renderTasks(doc, block, opts, el) {
    const items = Array.isArray(block.items) ? block.items
      : Array.isArray(block.tasks) ? block.tasks
      : Array.isArray(block.steps) ? block.steps : [];
    addClasses(el, "sbg-tasks");
    setAttr(el, "data-slot", "task-list");
    const done = items.filter((t) => taskStatus(t) === "done").length;
    append(el, mk(doc, "div", "sbg-head sbg-card-h",
      "Tasks · " + done + "/" + items.length + " done"));
    const ul = mk(doc, "ul", "sbg-task-list");
    setAttr(ul, "data-slot", "task-rows");
    for (const t of items) {
      if (t == null) continue;
      const st = taskStatus(t);
      const li = mk(doc, "li", "sbg-task sbg-task-" + st);
      setAttr(li, "data-status", st);
      setAttr(li, "data-slot", "task-row");
      append(li, mk(doc, "span", "sbg-task-mark", st === "done" ? "✓" : st === "in_progress" ? "◐" : st === "failed" ? "✕" : "○"));
      const label = st === "in_progress" && (t.activeForm || t.active_form)
        ? String(t.activeForm || t.active_form)
        : String((t && (t.content || t.text || t.title || t.step || t.name)) || (typeof t === "string" ? t : ""));
      append(li, mk(doc, "span", "sbg-task-label", label));
      if (t && t.note) append(li, mk(doc, "span", "sbg-task-note", String(t.note)));
      append(ul, li);
    }
    append(el, ul);
    if (block.origin_tool) append(el, mk(doc, "span", "sbg-origin", String(block.origin_tool)));
    return el;
  }

  // ---------- canonical: plan ----------

  function renderPlan(doc, block, opts, el) {
    addClasses(el, "sbg-plan");
    setAttr(el, "data-slot", "plan");
    append(el, mk(doc, "div", "sbg-head sbg-card-h", block.title || "Plan"));
    const body = block.body ?? block.plan ?? block.content ?? block.text ?? "";
    const bodyText = Array.isArray(body)
      ? body.map((s) => (isObj(s) ? String(s.step || s.title || s.content || s.text || "") : String(s))).filter(Boolean).join("\n")
      : (isObj(body) ? safeJson(body) : String(body));
    const bodyEl = mk(doc, "div", "sbg-plan-body", bodyText);
    setAttr(bodyEl, "data-slot", "plan-content");
    append(el, bodyEl);
    if (block.origin_tool) append(el, mk(doc, "span", "sbg-origin", String(block.origin_tool)));
    return el;
  }

  // ---------- unified unknown fallback card ----------

  function renderUnknown(doc, block, opts, el) {
    const rawType = rawTypeOf(block);
    const title = extractTitle(block);
    const text = extractText(block, title === rawType ? "" : title);
    const fields = flatFields(block);
    const options = extractOptions(block);

    addClasses(el, "sbg-unknown blk-fallback");
    setAttr(el, "data-raw-type", rawType);
    setAttr(el, "data-slot", "unknown-block");

    /* ---- innerHTML-string static core (works in real DOM + light shims) ----
       Also keeps hud_next/blocks.js' legacy `blk-fallback` contract intact. */
    const preview = (text && text !== title) ? text.replace(/\s+/g, " ").trim() : "";
    const rawJson = safeJson(jsonInspectorPayload(block));
    /* skip preview duplicate in fields like blocks.js renderFallback does */
    const previewKey = (() => {
      for (const k of ["text", "message", "summary", "title", "content", "status", "name"]) {
        if (typeof block[k] === "string" && block[k].trim()) return k;
      }
      return "";
    })();
    const fieldRowsFiltered = Object.keys(fields)
      .filter((k) => k !== previewKey && k !== "title" && k !== "text" && k !== "message" && k !== "summary" && k !== "content" && k !== "status" && k !== "name")
      .slice(0, 12)
      .map((k) => {
        let v = fields[k];
        let s;
        if (Array.isArray(v)) s = v.map(String).join(", ");
        else if (typeof v === "object" && v != null) { try { s = JSON.stringify(v); } catch (_) { s = String(v); } }
        else s = String(v == null ? "" : v);
        if (s.length > 200) s = s.slice(0, 199) + "\u2026";
        return "<dt>" + escapeHtml(k) + "</dt><dd>" + escapeHtml(s) + "</dd>";
      }).join("");

    const clippedPreview = preview.length > 140 ? preview.slice(0, 139) + "\u2026" : preview;

    const html =
      '<div class="sbg-head blk-fallback-head">' +
        '<span class="sbg-pill sbg-raw-type blk-unknown-type">' + escapeHtml(rawType) + " event</span>" +
        (title ? '<span class="sbg-title">' + escapeHtml(title) + "</span>" : "") +
        (clippedPreview && clippedPreview !== title
          ? '<span class="sbg-preview blk-fallback-preview" title="' + escapeHtml(clippedPreview) + '">' + escapeHtml(clippedPreview) + "</span>"
          : "") +
      "</div>" +
      ((text && text !== title)
        ? '<div class="sbg-body">' + escapeHtml(text) + "</div>"
        : (title ? '<div class="sbg-body">' + escapeHtml(title) + "</div>" : "")) +
      (fieldRowsFiltered
        ? '<dl class="sbg-fields sbg-kv blk-fallback-fields">' + fieldRowsFiltered + "</dl>"
        : "") +
      '<details class="sbg-raw blk-raw-details"><summary>Raw JSON</summary>' +
        '<div class="sbg-raw-wrap blk-raw-wrap"><pre class="sbg-raw-json blk-raw">' + escapeHtml(rawJson) + "</pre>" +
        '<button type="button" class="sbg-raw-copy blk-raw-copy" aria-label="Copy raw JSON">Copy</button></div></details>';

    el.innerHTML = html;

    /* wire copy button in real DOM (shims leave it inert) */
    if (typeof el.querySelector === "function") {
      const copy = el.querySelector(".sbg-raw-copy");
      if (copy && typeof copy.addEventListener === "function") {
        copy.addEventListener("click", (e) => {
          if (e && e.preventDefault) e.preventDefault();
          try {
            if (root && root.navigator && root.navigator.clipboard) {
              root.navigator.clipboard.writeText(rawJson).then(() => { copy.textContent = "Copied"; }, () => {});
            }
          } catch (_) { /* noop */ }
        });
      }
    }

    /* ---- interactive fallback: clickable choice buttons ---- */
    if (options.length) {
      const box = mk(doc, "div", "sbg-options");
      setAttr(box, "data-slot", "unknown-options");
      setAttr(box, "role", "group");
      for (const option of options) {
        const label = optionLabel(option);
        const btn = mk(doc, "button", "sbg-option");
        btn.type = "button";
        setAttr(btn, "data-slot", "unknown-option");
        setAttr(btn, "data-label", label);
        append(btn, mk(doc, "span", "sbg-option-label", label || "Choose"));
        const desc = optionDescription(option);
        if (desc) append(btn, mk(doc, "span", "sbg-option-desc", desc));
        if (typeof btn.addEventListener === "function") {
          btn.addEventListener("click", () => { emitReply(doc, btn, block, option); });
        } else {
          btn.onclick = () => { emitReply(doc, btn, block, option); };
        }
        append(box, btn);
      }
      append(el, box);
    }

    return el;
  }

  // ---------- thread_digest: orchestration rollup card ----------

  function renderThreadDigest(doc, block, opts, el) {
    addClasses(el, "sbg-thread-digest");
    setAttr(el, "data-slot", "thread-digest");
    const attn = !!block.needs_attention;
    if (attn) setAttr(el, "data-needs-attention", "true");
    el.style.cssText = "padding:10px 12px;border:1px solid " + (attn ? "var(--accent)" : "var(--border)") +
      ";border-radius:10px;background:var(--surface);color:var(--text);display:flex;flex-direction:column;gap:6px;min-width:0;max-width:100%";
    const num = (v) => { const n = Number(v); return isFinite(n) ? n : 0; };
    const len = (v) => Array.isArray(v) ? v.length : num(v);
    const head = mk(doc, "div", "sbg-td-head", null);
    head.style.cssText = "display:flex;flex-wrap:wrap;align-items:center;gap:6px;font-size:12px;color:var(--muted)";
    head.appendChild(mk(doc, "strong", "sbg-td-title", "Thread digest"));
    const chip = (t, hot) => {
      const c = mk(doc, "span", "sbg-td-chip", t);
      c.style.cssText = "padding:1px 8px;border-radius:999px;border:1px solid " + (hot ? "var(--accent)" : "var(--hair)") + ";font-size:11px";
      return c;
    };
    const workers = num(block.n_workers != null ? block.n_workers : block.workers);
    if (workers) head.appendChild(chip(workers + (workers === 1 ? " worker" : " workers")));
    const fails = len(block.failures);
    if (fails) head.appendChild(chip(fails + " failed", true));
    if (num(block.pending_permissions)) head.appendChild(chip(num(block.pending_permissions) + " permission", true));
    if (num(block.stalls)) head.appendChild(chip(num(block.stalls) + " stalled", true));
    if (num(block.conflicts)) head.appendChild(chip(num(block.conflicts) + " conflicts", true));
    const tok = num(block.total_tokens != null ? block.total_tokens : block.tokens);
    if (tok) head.appendChild(chip(tok.toLocaleString() + " tok"));
    const cost = num(block.total_cost_usd != null ? block.total_cost_usd : block.cost_usd);
    if (cost) head.appendChild(chip("$" + cost.toFixed(cost < 1 ? 3 : 2)));
    if (attn) head.appendChild(chip("needs attention", true));
    append(el, head);
    const text = String(block.tier1 || block.summary || "").trim();
    if (text) {
      const body = mk(doc, "div", "sbg-td-body", text);
      body.style.cssText = "font-size:13px;line-height:1.45;white-space:pre-wrap;overflow-wrap:anywhere";
      append(el, body);
    }
    return el;
  }

  // ---------- main render ----------

  function render(doc, block, opts) {
    const d = doc || (root && root.document);
    if (!d || typeof d.createElement !== "function") {
      throw new Error("SubwayGenericBlock.render requires a document");
    }
    const b = isObj(block) ? block : { type: "unknown", raw: block };
    const type = String(b.type || "unknown");
    const el = mk(d, "article", "sbg-card blk-card rail-track blk-settled sbg-" + (type.replace(/[^a-zA-Z0-9_-]/g, "") || "unknown"));
    if (el.dataset) {
      try { el.dataset.blockType = type; el.dataset.rawType = rawTypeOf(b); } catch (_) { /* noop */ }
    }
    setAttr(el, "data-block-type", type);
    setAttr(el, "data-raw-type", rawTypeOf(b));
    if (b.provider) setAttr(el, "data-provider", String(b.provider));
    if (b.origin_tool) setAttr(el, "data-origin-tool", String(b.origin_tool));

    try {
      if (type === "question") return renderQuestion(d, b, opts || {}, el);
      if (type === "tasks") return renderTasks(d, b, opts || {}, el);
      if (type === "plan") return renderPlan(d, b, opts || {}, el);
      if (type === "thread_digest") return renderThreadDigest(d, b, opts || {}, el);
      /* `unknown` + any unrecognized future type -> ONE unified fallback card */
      return renderUnknown(d, b, opts || {}, el);
    } catch (_) {
      /* never throw: render a bare card */
      try { el.textContent = extractTitle(b) || rawTypeOf(b); } catch (__) { /* noop */ }
      return el;
    }
  }

  const api = {
    CANONICAL_TYPES,
    GENERIC_TYPES,
    canRender,
    render,
    formatReply,
    insertIntoComposer,
    escapeHtml,
    /* `subway:block-reply` event name */
    REPLY_EVENT: "subway:block-reply",
  };

  return api;
});
