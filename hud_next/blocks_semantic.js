(function (root, attach) {
  if (typeof module === "object" && module.exports) {
    module.exports = attach;
  } else if (root && root.SubwayBlocks) {
    attach(root.SubwayBlocks);
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function (api) {
  "use strict";

  const ICONS = {
    globe: '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><circle cx="8" cy="8" r="6"/><path d="M2 8h12M8 2c2 2 2 10 0 12M8 2c-2 2-2 10 0 12"/></svg>',
    file: '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><path d="M4 2h5l3 3v9H4z"/><path d="M9 2v3h3"/></svg>',
    symbol: '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><path d="M6 3 3 8l3 5M10 3l3 5-3 5"/></svg>',
    fork: '<svg viewBox="0 0 24 12" width="24" height="12" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M1 6h6c4 0 5-4 9-4h7M7 6c4 0 5 4 9 4h7"/></svg>',
    switch: '<svg viewBox="0 0 24 12" width="24" height="12" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M1 3h8l6 6h8M1 9h8l6-6h8"/></svg>',
    loop: '<svg viewBox="0 0 24 12" width="24" height="12" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M5 6a4 4 0 0 1 4-4h6a4 4 0 0 1 0 8H9a4 4 0 0 1-4-4z"/><path d="m16 8 2 2-2 2" /></svg>',
    bookmark: '<svg viewBox="0 0 24 12" width="24" height="12" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M1 6h7M16 6h7M9 1h6v10l-3-2.5L9 11z"/></svg>',
    chev: '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="m6 4 4 4-4 4"/></svg>',
  };

  function str(v) { return v == null ? "" : String(v); }
  function first() {
    for (let i = 0; i < arguments.length; i += 1) {
      const v = arguments[i];
      if (v != null && String(v).trim() !== "") return String(v);
    }
    return "";
  }
  function arr(v) { return Array.isArray(v) ? v : []; }
  function base(p) {
    const parts = str(p).split(/[\\/]/).filter(Boolean);
    return parts.length ? parts[parts.length - 1] : str(p);
  }
  function safeUrl(u) { return /^(https?:\/\/|data:image\/|blob:|\/(?!\/))/i.test(str(u).trim()); }

  function mk(tag, cls, text) {
    const n = document.createElement(tag);
    n.className = cls || "";
    if (text != null) n.textContent = String(text);
    return n;
  }
  function icon(cls, svg) {
    const s = mk("span", cls);
    s.innerHTML = svg;
    return s;
  }
  function btn(cls, text, onClick) {
    const b = mk("button", cls, text);
    b.setAttribute("type", "button");
    b.addEventListener("click", function (e) {
      if (e && e.stopPropagation) e.stopPropagation();
      onClick(e);
    });
    return b;
  }
  function frame(ev, type, cls, label) {
    const card = mk("article", "blk-card sem-card rail-track " + cls);
    if (ev && ev.id) card.dataset.eventId = String(ev.id);
    card.dataset.blockType = type;
    if (ev && ev.seq != null) card.dataset.seq = String(ev.seq);
    card.setAttribute("role", "region");
    card.setAttribute("aria-label", label);
    return card;
  }
  function blockOf(ev) {
    return ev && ev.block && typeof ev.block === "object" ? ev.block : {};
  }

  function emit(el, detail) {
    let event;
    try {
      event = typeof CustomEvent === "function"
        ? new CustomEvent("subway:block-reply", { detail: detail, bubbles: true, cancelable: true })
        : { type: "subway:block-reply", detail: detail, bubbles: true };
    } catch (_) {
      event = { type: "subway:block-reply", detail: detail, bubbles: true };
    }
    const t = el && typeof el.dispatchEvent === "function" ? el : document;
    // Detached nodes do not bubble to document, so fall back to it.
    const target = el && el.isConnected === false ? document : t;
    try { target.dispatchEvent(event); } catch (_) { /* noop */ }
    return event;
  }

  // ---- decision -----------------------------------------------------------
  const SETTLED = /^(decided|answered|resolved|done|ok|approved|denied|allow|deny|complete|completed|rejected)$/i;
  const DISMISS = /^(cancel|deny|reject|decline|dismiss|skip|no|not now)\b/i;

  function normOption(o, i) {
    if (o && typeof o === "object") {
      const label = first(o.label, o.title, o.name, o.value, "Option " + (i + 1));
      return { label: label, value: first(o.value, o.id, label), description: str(o.description || o.desc) };
    }
    return { label: str(o), value: str(o), description: "" };
  }

  function renderDecision(ev) {
    const b = blockOf(ev);
    const opts = arr(b.options || b.choices || b.actions).map(normOption);
    const title = first(b.title, b.label, "Decision needed");
    const card = frame(ev, "decision", "sem-decision", "Decision: " + title);
    card.setAttribute("tabindex", "0");
    let chosen = first(b.chosen, b.selected, b.decision, b.answer);
    const settled0 = SETTLED.test(str(b.status).trim()) || !!chosen;

    const head = mk("header", "sem-head");
    const dot = mk("span", "sem-dot");
    const state = mk("span", "sem-state");
    head.appendChild(dot);
    head.appendChild(state);
    head.appendChild(mk("span", "sem-title", title));
    card.appendChild(head);
    const bodyText = first(b.text, b.body, b.context, b.message);
    if (bodyText) card.appendChild(mk("p", "sem-body", bodyText));

    const row = mk("div", "sem-choices");
    const stamp = mk("div", "sem-stamp");
    const keys = [];
    opts.forEach(function (o, i) {
      const dismiss = DISMISS.test(o.label);
      const hint = dismiss ? "Esc" : String(i + 1);
      const bt = btn("sem-choice " + (i === 0 && !dismiss ? "sem-primary" : "sem-secondary"), "", function () { pick(i); });
      bt.appendChild(mk("span", "sem-choice-label", o.label));
      bt.appendChild(mk("kbd", "sem-kbd", hint));
      if (o.description) bt.title = o.description;
      keys.push({ hint: hint, i: i });
      row.appendChild(bt);
    });
    card.appendChild(row);
    card.appendChild(stamp);

    function paint(done) {
      card.className = card.className.replace(/\s*sem-(waiting|decided)/g, "") + (done ? " sem-decided" : " sem-waiting");
      card.dataset.state = done ? "decided" : "waiting";
      dot.className = "sem-dot " + (done ? "sem-dot-done" : "sem-dot-wait");
      state.textContent = done ? "DECIDED" : "WAITING";
      stamp.textContent = done ? "Chose → " + chosen : "";
      row.hidden = done;
      stamp.hidden = !done;
    }
    function pick(i) {
      const o = opts[i];
      if (!o || card.dataset.state === "decided") return;
      chosen = o.label;
      paint(true);
      emit(card, {
        blockType: "decision", eventId: ev && ev.id ? String(ev.id) : "", index: i,
        label: o.label, value: o.value, reply: o.value, text: o.value, message: o.value,
      });
    }
    card.addEventListener("keydown", function (e) {
      if (!e || card.dataset.state === "decided") return;
      const k = e.key === "Escape" ? "Esc" : e.key;
      const hit = keys.find(function (x) { return x.hint === k; });
      if (hit) { if (e.preventDefault) e.preventDefault(); pick(hit.i); }
    });
    paint(settled0);
    if (settled0 && !chosen) stamp.textContent = "Decided";
    return card;
  }

  // ---- patch --------------------------------------------------------------
  const EXT = { js: "JS", mjs: "JS", jsx: "JS", ts: "TS", tsx: "TS", py: "PY", css: "CSS", html: "HTML", json: "JSON", md: "MD", rs: "RS", go: "GO", sh: "SH" };
  function extTag(path) {
    const m = /\.([A-Za-z0-9]+)$/.exec(str(path));
    return m ? (EXT[m[1].toLowerCase()] || m[1].slice(0, 4).toUpperCase()) : "TXT";
  }
  function statPill(added, removed) {
    const s = mk("span", "sem-stat");
    s.appendChild(mk("span", "sem-add", "+" + added));
    s.appendChild(mk("span", "sem-del", "−" + removed));
    return s;
  }

  function renderPatch(ev) {
    const b = blockOf(ev);
    const files = arr(b.files).map(function (f) {
      return {
        path: str(f && f.path), diff: str(f && f.diff),
        added: Number(f && f.added) || 0, removed: Number(f && f.removed) || 0,
      };
    });
    const card = frame(ev, "patch", "sem-patch", "Patch: " + files.length + " files");
    const ta = files.reduce(function (n, f) { return n + f.added; }, 0);
    const tr = files.reduce(function (n, f) { return n + f.removed; }, 0);
    const head = mk("header", "sem-head");
    head.appendChild(mk("span", "sem-title", files.length + (files.length === 1 ? " file changed" : " files changed")));
    head.appendChild(statPill(ta, tr));
    card.appendChild(head);
    if (!files.length) card.appendChild(mk("p", "sem-muted", "No file details."));

    files.forEach(function (f, idx) {
      const item = mk("div", "sem-file");
      const row = mk("button", "sem-file-row");
      row.setAttribute("type", "button");
      row.setAttribute("aria-expanded", "false");
      const tile = mk("span", "sem-doc", extTag(f.path));
      row.appendChild(tile);
      row.appendChild(mk("span", "sem-path", f.path || "(unnamed)"));
      row.appendChild(statPill(f.added, f.removed));
      row.appendChild(icon("sem-chev", ICONS.chev));
      const drawer = mk("div", "sem-drawer");
      const inner = mk("pre", "sem-diff");
      f.diff.split("\n").slice(0, 400).forEach(function (line) {
        if (line === "" ) return;
        const kind = line.startsWith("+++") || line.startsWith("---") ? "meta"
          : line[0] === "+" ? "add" : line[0] === "-" ? "del" : line[0] === "@" ? "hunk" : "ctx";
        const ln = mk("span", "sem-ln sem-ln-" + kind);
        ln.appendChild(mk("span", "sem-gut", kind === "add" ? "+" : kind === "del" ? "−" : ""));
        ln.appendChild(mk("span", "sem-code", kind === "add" || kind === "del" ? line.slice(1) : line));
        inner.appendChild(ln);
      });
      if (!inner.children || !inner.children.length) inner.appendChild(mk("span", "sem-muted", "No diff body."));
      drawer.appendChild(inner);
      function toggle(open) {
        item.className = "sem-file" + (open ? " is-open" : "");
        row.setAttribute("aria-expanded", open ? "true" : "false");
      }
      row.addEventListener("click", function () { toggle(item.className.indexOf("is-open") < 0); });
      item.appendChild(row);
      item.appendChild(drawer);
      if (b.expanded === true && idx === 0) toggle(true);
      card.appendChild(item);
    });
    return card;
  }

  // ---- citations ----------------------------------------------------------
  function host(url) {
    try { return new URL(url).hostname.replace(/^www\./, ""); } catch (_) { return url; }
  }

  function renderCitations(ev) {
    const b = blockOf(ev);
    const items = arr(b.items);
    const card = frame(ev, "citations", "sem-citations", "Citations: " + items.length);
    const strip = mk("div", "sem-strip");
    items.forEach(function (it) {
      it = it && typeof it === "object" ? it : { label: str(it) };
      const url = str(it.url), path = str(it.path);
      const kind = url ? "web" : it.kind === "symbol" || it.kind === "ref" ? "symbol" : "file";
      const label = url ? host(url) : path ? base(path) : first(it.label, "source");
      const wrap = mk("span", "sem-cite-wrap");
      const pill = mk("button", "sem-cite sem-cite-" + kind);
      pill.setAttribute("type", "button");
      pill.appendChild(icon("sem-cite-ico", ICONS[kind === "web" ? "globe" : kind]));
      pill.appendChild(mk("span", "sem-cite-label", label));
      const pop = mk("span", "sem-pop");
      pop.setAttribute("role", "tooltip");
      pop.appendChild(mk("span", "sem-pop-title", first(it.label, label)));
      if (it.snippet) pop.appendChild(mk("span", "sem-pop-snip", it.snippet));
      pop.appendChild(mk("span", "sem-pop-src", url || path || ""));
      pill.addEventListener("click", function (e) {
        if (e && e.stopPropagation) e.stopPropagation();
        if (url && /^https?:\/\//i.test(url)) {
          try { window.open(url, "_blank", "noopener,noreferrer"); } catch (_) { /* noop */ }
        } else if (path || it.label) {
          const val = path || str(it.label);
          try { navigator.clipboard.writeText(val); } catch (_) { /* noop */ }
          pill.dataset.copied = "1";
          setTimeout(function () { delete pill.dataset.copied; }, 1400);
        }
        emit(card, { blockType: "citations", action: url ? "open" : "copy", value: url || path || str(it.label) });
      });
      wrap.appendChild(pill);
      wrap.appendChild(pop);
      strip.appendChild(wrap);
    });
    if (!items.length) strip.appendChild(mk("span", "sem-muted", "No sources."));
    card.appendChild(strip);
    return card;
  }

  // ---- media_preview ------------------------------------------------------
  const MEDIA_LABEL = { image: "SCREENSHOT", screenshot: "SCREENSHOT", browser: "BROWSER", document: "PDF", pdf: "PDF", audio: "AUDIO", video: "MEDIA" };

  function renderMedia(ev) {
    const b = blockOf(ev);
    const mkind = str(b.media_kind || "media").toLowerCase();
    const card = frame(ev, "media_preview", "sem-media", "Media preview");
    const chrome = mk("header", "sem-chrome");
    chrome.appendChild(mk("span", "sem-kind", MEDIA_LABEL[mkind] || "MEDIA"));
    chrome.appendChild(mk("span", "sem-cap", first(b.caption, base(b.path), base(b.url), "Preview")));
    const url = str(b.url);
    const canOpen = safeUrl(url);
    if (canOpen) {
      chrome.appendChild(btn("sem-act", "Open", function () {
        try { window.open(url, "_blank", "noopener,noreferrer"); } catch (_) { /* noop */ }
        emit(card, { blockType: "media_preview", action: "open", value: url });
      }));
    }
    chrome.appendChild(btn("sem-act sem-act-pin", "Pin to Artifacts", function () {
      card.dataset.pinned = "1";
      emit(card, { blockType: "media_preview", action: "pin", value: url || str(b.path), label: first(b.caption) });
    }));
    card.appendChild(chrome);
    const view = mk("div", "sem-viewport");
    function tile() {
      view.textContent = "";
      const t = mk("div", "sem-tile");
      t.appendChild(mk("span", "sem-doc sem-doc-lg", extTag(b.path || b.url) === "TXT" ? (MEDIA_LABEL[mkind] || "MEDIA").slice(0, 3) : extTag(b.path || b.url)));
      t.appendChild(mk("span", "sem-tile-name", first(base(b.path), base(b.url), b.caption, "No preview")));
      if (b.mime) t.appendChild(mk("span", "sem-muted", b.mime));
      view.appendChild(t);
    }
    if (canOpen && (mkind === "image" || /^image\//.test(str(b.mime)))) {
      const img = mk("img", "sem-img");
      img.setAttribute("alt", first(b.caption, "preview"));
      img.setAttribute("loading", "lazy");
      img.setAttribute("src", url);
      img.addEventListener("error", tile);
      view.appendChild(img);
    } else {
      tile();
    }
    card.appendChild(view);
    return card;
  }

  // ---- timeline_marker ----------------------------------------------------
  function markerIcon(kind) {
    if (/branch/.test(kind)) return "fork";
    if (/retry/.test(kind)) return "loop";
    if (/switch|model|config/.test(kind)) return "switch";
    return "bookmark";
  }

  function renderTimeline(ev) {
    const b = blockOf(ev);
    const kind = str(b.marker_kind || "marker").toLowerCase();
    const label = first(b.label, kind);
    const card = frame(ev, "timeline_marker", "sem-marker", "Timeline marker: " + label);
    card.dataset.markerKind = kind;
    const line = mk("div", "sem-mline");
    line.appendChild(mk("span", "sem-rule"));
    const pill = mk("button", "sem-mpill");
    pill.setAttribute("type", "button");
    pill.appendChild(icon("sem-mico", ICONS[markerIcon(kind)]));
    pill.appendChild(mk("span", "sem-mlabel", label));
    line.appendChild(pill);
    line.appendChild(mk("span", "sem-rule"));
    card.appendChild(line);
    const detail = str(b.detail);
    if (detail) {
      const note = mk("div", "sem-note", detail);
      note.hidden = true;
      pill.setAttribute("aria-expanded", "false");
      pill.addEventListener("click", function () {
        note.hidden = !note.hidden;
        pill.setAttribute("aria-expanded", note.hidden ? "false" : "true");
      });
      card.appendChild(note);
    } else {
      pill.setAttribute("tabindex", "-1");
    }
    return card;
  }

  // ---- delegation ---------------------------------------------------------
  const LIVE = /^(running|launching|live|pending|working|started)$/i;

  const prevDelegation = api.renderers && typeof api.renderers.delegation === "function" ? api.renderers.delegation : null;

  function renderDelegation(ev, opts) {
    const b = blockOf(ev);
    if (prevDelegation && ((Array.isArray(b.members) && b.members.length) || b.topology || (b.shape && !b.target_id))) {
      return prevDelegation(ev, opts);
    }
    const status = first(b.status, "running").toLowerCase();
    const live = LIVE.test(status);
    const role = first(b.role, "sub-agent");
    const card = frame(ev, "delegation", "sem-ticket " + (live ? "blk-live" : "blk-settled"), "Delegation: " + role);
    if (b.target_id) card.dataset.entityId = str(b.target_id);
    const stub = mk("div", "sem-stub");
    const top = mk("div", "sem-stub-top");
    top.appendChild(mk("span", "sem-tdot" + (live ? " is-live" : "")));
    top.appendChild(mk("span", "sem-role", role));
    if (b.provider) top.appendChild(mk("span", "sem-plate", str(b.provider)));
    top.appendChild(mk("span", "sem-spill sem-s-" + status.replace(/[^a-z]/g, ""), status));
    stub.appendChild(top);
    if (b.title) stub.appendChild(mk("div", "sem-ttitle", b.title));
    card.appendChild(stub);
    card.appendChild(mk("span", "sem-tear"));
    const tail = mk("div", "sem-stub-tail");
    tail.appendChild(mk("span", "sem-tid", b.target_id ? "#" + str(b.target_id).slice(0, 8) : "no thread"));
    const go = btn("sem-go", "Open thread", function () {
      emit(card, { blockType: "delegation", action: "open_thread", value: str(b.target_id), target_id: str(b.target_id) });
    });
    if (!b.target_id) go.disabled = true;
    tail.appendChild(go);
    card.appendChild(tail);
    return card;
  }

  const reg = {
    decision: renderDecision, patch: renderPatch, citations: renderCitations,
    media_preview: renderMedia, timeline_marker: renderTimeline, delegation: renderDelegation,
  };
  Object.keys(reg).forEach(function (t) { api.registerRenderer(t, reg[t]); });
  return reg;
});
