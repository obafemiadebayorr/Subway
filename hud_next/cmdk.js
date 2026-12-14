/* Global command palette (Cmd-K / Ctrl-K, or "/" outside inputs). */
(function () {
  "use strict";

  var CACHE_TTL = 60000;
  var MAX_ROWS = 50;
  var KIND_ORDER = { Pages: 0, Chats: 1, Tasks: 2, Workers: 3, Schedules: 4, Search: 5 };
  var PAGES = [
    { id: "home", title: "Home", hash: "#home" },
    { id: "threads", title: "Threads", hash: "#threads" },
    { id: "devices", title: "Devices", hash: "#devices" },
    { id: "workers", title: "Workers", hash: "#workers" },
    { id: "tasks", title: "Tasks", hash: "#tasks" },
    { id: "settings", title: "Settings", hash: "#settings" },
    { id: "usage", title: "Usage", hash: "#usage" },
    { id: "collab", title: "Collab", hash: "#collab" },
    { id: "landing", title: "Landing", hash: "#landing" },
    { id: "help", title: "Help", hash: "#help" },
    { id: "stats", title: "Stats", hash: "#stats" }
  ];

  var cache = { ts: 0, items: null };
  var isOpen = false;
  var prevFocus = null;
  var activeIdx = 0;
  var currentRows = [];
  var searchState = { q: "", loading: false, results: null, text: "", error: "" };

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function injectStyle() {
    if (document.getElementById("cmdk-css")) return;
    var st = document.createElement("style");
    st.id = "cmdk-css";
    st.textContent = [
      ".cmdk-backdrop{position:fixed;inset:0;z-index:9999;background:rgba(0,0,0,.36);display:none}",
      ".cmdk-backdrop.open{display:block}",
      ".cmdk-panel{position:fixed;left:50%;top:12vh;transform:translateX(-50%);width:calc(100% - 32px);max-width:640px;max-height:72vh;display:flex;flex-direction:column;background:var(--paper,var(--surface,#fff));color:var(--ink,#111);border:1px solid var(--hair,#ddd);border-radius:12px;box-shadow:0 16px 48px rgba(0,0,0,.22);overflow:hidden;transition:opacity 120ms ease}",
      ".cmdk-head{display:flex;align-items:center;padding:10px 14px;border-bottom:1px solid var(--hair,#ddd);gap:8px}",
      ".cmdk-input{flex:1;min-width:0;border:0;outline:0;background:transparent;color:var(--ink,#111);font:inherit;font-size:15px}",
      ".cmdk-input::placeholder{color:var(--muted,#666)}",
      ".cmdk-esc{font-size:11px;color:var(--muted,#666);border:1px solid var(--hair,#ddd);border-radius:5px;padding:2px 6px;flex-shrink:0}",
      ".cmdk-list{overflow-y:auto;padding:6px;margin:0;list-style:none;flex:1}",
      ".cmdk-item{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 10px;border-radius:8px;cursor:pointer;font-size:14px;line-height:1.35}",
      ".cmdk-item[aria-selected=\"true\"]{background:color-mix(in srgb,var(--ink,#111) 8%,transparent)}",
      ".cmdk-item[data-static=\"1\"]{cursor:default;display:block;white-space:pre-wrap;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:var(--muted,#666);background:color-mix(in srgb,var(--ink,#111) 3%,transparent)}",
      ".cmdk-main{min-width:0;flex:1}",
      ".cmdk-title{font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}",
      ".cmdk-sub{font-size:12px;color:var(--muted,#666);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}",
      ".cmdk-kind{font-size:11px;color:var(--muted,#666);border:1px solid var(--hair,#ddd);border-radius:999px;padding:1px 7px;flex-shrink:0}",
      ".cmdk-empty{padding:18px 12px;text-align:center;font-size:13px;color:var(--muted,#666)}",
      "@media (max-width:639px){.cmdk-panel{left:0;top:0;transform:none;width:100%;max-width:none;height:100%;max-height:100vh;border-radius:0;border:0}}",
      "@media (prefers-reduced-motion:reduce){.cmdk-panel,.cmdk-item{transition:none!important;animation:none!important}}"
    ].join("\n");
    document.head.appendChild(st);
  }

  var backdrop = null;
  var inputEl = null;
  var listEl = null;

  function ensureDom() {
    if (backdrop) return;
    injectStyle();
    backdrop = document.createElement("div");
    backdrop.className = "cmdk-backdrop";
    backdrop.innerHTML =
      '<div class="cmdk-panel" role="dialog" aria-modal="true" aria-label="Search">' +
        '<div class="cmdk-head">' +
          '<input class="cmdk-input" type="text" autocomplete="off" aria-label="Search" placeholder="Search pages, chats, tasks, workers, schedules\u2026">' +
          '<span class="cmdk-esc">Esc</span>' +
        "</div>" +
        '<div class="cmdk-list" role="listbox" aria-label="Search results"></div>' +
      "</div>";
    document.body.appendChild(backdrop);
    inputEl = backdrop.querySelector(".cmdk-input");
    listEl = backdrop.querySelector(".cmdk-list");

    backdrop.addEventListener("pointerdown", function (e) {
      if (e.target === backdrop) close();
    });
    inputEl.addEventListener("input", function () {
      searchState = { q: "", loading: false, results: null, text: "", error: "" };
      activeIdx = 0;
      render();
    });
    inputEl.addEventListener("keydown", onPaletteKey);
    listEl.addEventListener("click", function (e) {
      var row = e.target.closest("[data-idx]");
      if (!row) return;
      var idx = Number(row.getAttribute("data-idx"));
      if (currentRows[idx] && !currentRows[idx].nonClickable) {
        activeIdx = idx;
        activate(currentRows[idx]);
      }
    });
  }

  function fetchJson(url) {
    return fetch(url, { credentials: "same-origin" }).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    });
  }

  function buildIndex() {
    var now = Date.now();
    if (cache.items && now - cache.ts < CACHE_TTL) {
      return Promise.resolve(cache.items);
    }
    var base = PAGES.map(function (p) {
      return { kind: "Pages", title: p.title, sub: p.hash, hash: p.hash };
    });
    return Promise.allSettled([
      fetchJson("/api/chats?limit=200&lite=1"),
      fetchJson("/api/tasks"),
      fetchJson("/api/status?view=next"),
      fetchJson("/api/schedules")
    ]).then(function (res) {
      var items = base.slice();
      if (res[0].status === "fulfilled" && res[0].value && Array.isArray(res[0].value.chats)) {
        res[0].value.chats.forEach(function (c) {
          var id = c.id || "";
          if (!id) return;
          items.push({
            kind: "Chats",
            title: c.title || c.name || c.alias || id,
            sub: [c.alias ? "@" + c.alias : "", c.source || "", c.uninstalled ? "uninstalled" : ""].filter(Boolean).join(" \u00b7 "),
            hash: "#threads/" + encodeURIComponent(id)
          });
        });
      }
      if (res[1].status === "fulfilled" && res[1].value && Array.isArray(res[1].value.tasks)) {
        res[1].value.tasks.forEach(function (t) {
          items.push({
            kind: "Tasks",
            title: t.title || t.id || "Task",
            sub: [t.status || "", t.thread || ""].filter(Boolean).join(" \u00b7 "),
            hash: "#tasks"
          });
        });
      }
      if (res[2].status === "fulfilled" && res[2].value && Array.isArray(res[2].value.workers)) {
        res[2].value.workers.forEach(function (w) {
          items.push({
            kind: "Workers",
            title: w.role || w.id || "Worker",
            sub: [w.id || "", w.status || ""].filter(Boolean).join(" \u00b7 "),
            hash: "#workers"
          });
        });
      }
      if (res[3].status === "fulfilled" && res[3].value && Array.isArray(res[3].value.schedules)) {
        res[3].value.schedules.forEach(function (s) {
          items.push({
            kind: "Schedules",
            title: s.name || s.goal || s.id || "Schedule",
            sub: s.cron || "",
            hash: "#tasks"
          });
        });
      }
      cache = { ts: Date.now(), items: items };
      return items;
    });
  }

  function scoreItem(item, q) {
    if (!q) return 0;
    var text = (item.title + " " + (item.sub || "")).toLowerCase();
    var title = item.title.toLowerCase();
    if (title.indexOf(q) === 0 || text.indexOf(q) === 0) return 0;
    var words = text.split(/[\s\-_/:.@]+/);
    for (var i = 0; i < words.length; i++) {
      if (words[i].indexOf(q) === 0) return 1;
    }
    if (text.indexOf(q) !== -1) return 2;
    var qi = 0;
    for (var ti = 0; ti < text.length && qi < q.length; ti++) {
      if (text.charCodeAt(ti) === q.charCodeAt(qi)) qi++;
    }
    return qi === q.length ? 3 : -1;
  }

  function rankItems(items, rawQ) {
    var q = rawQ.trim().toLowerCase();
    var out = [];
    for (var i = 0; i < items.length; i++) {
      var s = scoreItem(items[i], q);
      if (s >= 0) out.push({ item: items[i], score: s });
    }
    out.sort(function (a, b) {
      if (a.score !== b.score) return a.score - b.score;
      var ka = KIND_ORDER[a.item.kind] != null ? KIND_ORDER[a.item.kind] : 99;
      var kb = KIND_ORDER[b.item.kind] != null ? KIND_ORDER[b.item.kind] : 99;
      return ka - kb;
    });
    return out.slice(0, MAX_ROWS).map(function (x) { return x.item; });
  }

  function runTextSearch(q) {
    searchState = { q: q, loading: true, results: null, text: "", error: "" };
    render();
    fetchJson("/api/search?q=" + encodeURIComponent(q))
      .then(function (data) {
        if (!isOpen || inputEl.value.trim() !== q) return;
        searchState = {
          q: q,
          loading: false,
          results: Array.isArray(data && data.results) ? data.results : [],
          text: (data && data.text) || "",
          error: ""
        };
        render();
      })
      .catch(function (err) {
        if (!isOpen) return;
        searchState = { q: q, loading: false, results: [], text: "", error: String(err && err.message || "Search failed") };
        render();
      });
  }

  function activate(row) {
    if (!row || row.nonClickable) return;
    if (row.action === "search") {
      runTextSearch(row.q);
      return;
    }
    if (row.hash) {
      close();
      location.hash = row.hash;
    }
  }

  function render() {
    if (!listEl) return;
    var rawQ = inputEl ? inputEl.value : "";
    var q = rawQ.trim();
    var items = cache.items || PAGES.map(function (p) { return { kind: "Pages", title: p.title, sub: p.hash, hash: p.hash }; });
    var rows = rankItems(items, q);

    if (q.length >= 3) {
      if (searchState.q === q && searchState.loading) {
        rows.push({ kind: "Search", title: 'Searching chat text for \u201c' + q + '\u201d\u2026', sub: "", nonClickable: true });
      } else if (searchState.q === q && (searchState.results || searchState.text || searchState.error)) {
        if (searchState.error) {
          rows.push({ kind: "Search", title: searchState.error, sub: "", nonClickable: true });
        } else if (searchState.results && searchState.results.length) {
          searchState.results.forEach(function (r) {
            rows.push({
              kind: "Chats",
              title: r.title || r.chat_id || "Chat match",
              sub: r.snippet || "",
              hash: r.chat_id ? "#threads/" + encodeURIComponent(r.chat_id) : "#threads"
            });
          });
        } else if (searchState.text) {
          rows.push({ kind: "Search", title: searchState.text, sub: "", nonClickable: true, staticBlock: true });
        } else {
          rows.push({ kind: "Search", title: "No chat text matches.", sub: "", nonClickable: true });
        }
      } else {
        rows.push({ kind: "Search", title: 'Search chat text for \u201c' + q + '\u201d', sub: "Press Enter", action: "search", q: q });
      }
    }

    currentRows = rows;
    if (!rows.length) {
      listEl.innerHTML = '<div class="cmdk-empty">No matches</div>';
      return;
    }
    if (activeIdx >= rows.length) activeIdx = 0;
    if (activeIdx < 0) activeIdx = rows.length - 1;

    listEl.innerHTML = rows.map(function (r, idx) {
      if (r.staticBlock) {
        return '<div class="cmdk-item" data-idx="' + idx + '" data-static="1" role="option" aria-disabled="true" aria-selected="false">' + esc(r.title) + "</div>";
      }
      var sel = idx === activeIdx && !r.nonClickable ? "true" : "false";
      return (
        '<div class="cmdk-item" data-idx="' + idx + '" role="option" aria-selected="' + sel + '"' +
        (r.nonClickable ? ' aria-disabled="true"' : "") + ">" +
          '<div class="cmdk-main">' +
            '<div class="cmdk-title">' + esc(r.title) + "</div>" +
            (r.sub ? '<div class="cmdk-sub">' + esc(r.sub) + "</div>" : "") +
          "</div>" +
          '<span class="cmdk-kind">' + esc(r.kind) + "</span>" +
        "</div>"
      );
    }).join("");

    var selEl = listEl.querySelector('[aria-selected="true"]');
    if (selEl && selEl.scrollIntoView) selEl.scrollIntoView({ block: "nearest" });
  }

  function moveSelection(delta) {
    if (!currentRows.length) return;
    var n = currentRows.length;
    for (var step = 1; step <= n; step++) {
      var next = (activeIdx + delta * step + n) % n;
      if (!currentRows[next].nonClickable) {
        activeIdx = next;
        render();
        return;
      }
    }
  }

  function onPaletteKey(e) {
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      close();
      return;
    }
    if (e.key === "ArrowDown") {
      e.preventDefault();
      moveSelection(1);
      return;
    }
    if (e.key === "ArrowUp") {
      e.preventDefault();
      moveSelection(-1);
      return;
    }
    if (e.key === "Enter") {
      e.preventDefault();
      if (currentRows[activeIdx] && !currentRows[activeIdx].nonClickable) {
        activate(currentRows[activeIdx]);
      }
    }
  }

  function open() {
    ensureDom();
    if (isOpen) return;
    prevFocus = document.activeElement;
    isOpen = true;
    activeIdx = 0;
    searchState = { q: "", loading: false, results: null, text: "", error: "" };
    inputEl.value = "";
    backdrop.classList.add("open");
    render();
    inputEl.focus({ preventScroll: true });
    buildIndex().then(function () {
      if (isOpen) render();
    });
  }

  function close() {
    if (!isOpen || !backdrop) return;
    isOpen = false;
    backdrop.classList.remove("open");
    if (prevFocus && typeof prevFocus.focus === "function") {
      try { prevFocus.focus({ preventScroll: true }); } catch (_) {}
    }
    prevFocus = null;
  }

  var isMac = typeof navigator !== "undefined" && /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent || "");

  document.addEventListener("keydown", function (e) {
    var k = (e.key || "").toLowerCase();
    var mod = isMac ? e.metaKey && !e.ctrlKey : e.ctrlKey && !e.metaKey;
    if ((mod || e.metaKey || e.ctrlKey) && k === "k" && !e.altKey) {
      e.preventDefault();
      if (isOpen) close(); else open();
      return;
    }
    var ae = document.activeElement || {};
    var typing = /^(INPUT|TEXTAREA|SELECT)$/.test(ae.tagName || "") || ae.isContentEditable;
    if (e.key === "/" && !typing && !e.metaKey && !e.ctrlKey && !e.altKey) {
      e.preventDefault();
      open();
    }
  });
})();
