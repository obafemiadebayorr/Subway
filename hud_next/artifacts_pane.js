/* Artifacts Side-Pane with highlight-to-comment inline annotations.
   Exposes window.SubwayArtifactsPane: { mount(container, opts), setThread(threadId, items), destroy(), ...helpers }.
   Backend: GET/POST /api/artifacts/comments, POST /api/artifacts/comments/resolve, DELETE /api/artifacts/comments. */
(function () {
  "use strict";

  var API_COMMENTS = "/api/artifacts/comments";
  var API_RESOLVE = "/api/artifacts/comments/resolve";

  /* ---------- small utils ---------- */
  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  function oneLine(s) { return String(s == null ? "" : s).replace(/\s+/g, " ").trim(); }
  function normalizeQuote(q) { return oneLine(q); }

  /* ---------- artifact normalization ---------- */
  var MD_RE = /\.(md|markdown|mdx)$/i;
  var DIFF_RE = /\.(diff|patch)$/i;
  var CODE_RE = /\.(js|jsx|ts|tsx|mjs|cjs|py|pyw|rb|rs|go|java|kt|kts|c|h|cc|cpp|hpp|cs|php|swift|sh|bash|zsh|fish|json|ya?ml|toml|ini|cfg|conf|sql|css|scss|sass|less|html?|xml|vue|svelte|lua|pl|r|jl|scala|clj|ex|exs|erl|hs|ml|fs|dart|proto|gradle|cmake|tf|hcl)$/i;

  function basename(p) {
    var s = String(p || "");
    var i = Math.max(s.lastIndexOf("/"), s.lastIndexOf("\\"));
    return i >= 0 ? s.slice(i + 1) : s;
  }

  function kindOf(item) {
    if (!item || typeof item !== "object") return "artifact";
    var k = String(item.kind || item.type || item.format || "").toLowerCase();
    var name = String(item.name || item.title || item.path || item.file || "").toLowerCase();
    if (k === "plan" || k === "planning" || /(^|[\s_\-/])plan(\b|[\s_\-.])/.test(name) || name === "plan.md") return "plan";
    if (k === "diff" || k === "patch" || DIFF_RE.test(name)) return "diff";
    if (k === "markdown" || k === "md" || k === "doc" || k === "document" || MD_RE.test(name)) return "markdown";
    if (k === "code" || k === "code_preview" || k === "snippet" || CODE_RE.test(name)) return "code";
    if (k === "media" || k === "image" || k === "video" || k === "audio") return "media";
    if (k === "link" || k === "url") return "link";
    if (k === "file") return "file";
    return k || "artifact";
  }

  function artifactId(a, i) {
    return String(a.id || a.key || a.name || a.title || a.path || a.file || ("artifact-" + i));
  }

  function artifactTitle(a) {
    return String(a.title || a.name || (a.path ? basename(a.path) : "") || a.id || "Artifact");
  }

  function artifactText(a) {
    if (typeof a.content === "string") return a.content;
    if (typeof a.text === "string") return a.text;
    if (typeof a.markdown === "string") return a.markdown;
    if (typeof a.body === "string") return a.body;
    if (typeof a.diff === "string") return a.diff;
    if (typeof a.code === "string") return a.code;
    if (typeof a.snippet === "string") return a.snippet;
    return "";
  }

  /* Flatten thread manifest output into artifact entries. */
  function normalizeArtifacts(input) {
    var out = [];
    if (!input) return out;
    if (Array.isArray(input)) { input.forEach(function (x) { pushItem(x); }); return out; }
    if (typeof input !== "object") return out;
    ["artifacts", "items", "blocks", "files", "media", "plans"].forEach(function (k) {
      var v = input[k];
      if (Array.isArray(v)) v.forEach(function (x) { pushItem(x, k); });
    });
    if (input.links && Array.isArray(input.links)) {
      input.links.forEach(function (l) {
        pushItem(typeof l === "string" ? { kind: "link", name: l, url: l } : Object.assign({ kind: "link" }, l));
      });
    }
    return out;

    function pushItem(x, bucket) {
      if (x == null) return;
      if (typeof x === "string") { out.push({ id: x, title: basename(x), kind: kindOf({ name: x }), name: x, path: x }); return; }
      if (typeof x !== "object") return;
      var a = Object.assign({}, x);
      if (bucket && !a.kind && !a.type) a.kind = bucket === "plans" ? "plan" : bucket === "media" ? "media" : bucket === "files" ? "file" : a.kind;
      a.id = artifactId(a, out.length);
      a.title = artifactTitle(a);
      a.kind = kindOf(a);
      out.push(a);
    }
  }

  /* ---------- anchoring ---------- */
  /* Pure: locate a quoted string inside artifact text, return 1-based line range. */
  function findQuoteLineRange(text, quote) {
    var lines = String(text == null ? "" : text).split(/\r?\n/);
    var needle = normalizeQuote(quote);
    if (!needle) return { line_start: null, line_end: null };
    var norm = lines.map(function (l) { return oneLine(l); });
    var i, j;
    // 1) contiguous block match: find first line containing needle
    for (i = 0; i < norm.length; i++) {
      if (norm[i].indexOf(needle) !== -1) return { line_start: i + 1, line_end: i + 1 };
    }
    // 2) multi-line quote match across normalized whole text
    var flat = norm.join(" ");
    var at = flat.indexOf(needle);
    if (at !== -1) {
      var before = flat.slice(0, at).split(" ").length; // approximate
      // find line containing start token
      var startTok = needle.split(" ")[0];
      for (i = 0; i < norm.length; i++) {
        if (norm[i].indexOf(startTok) !== -1) {
          var endTok = needle.split(" ").slice(-1)[0];
          for (j = i; j < norm.length; j++) {
            if (norm[j].indexOf(endTok) !== -1) return { line_start: i + 1, line_end: j + 1 };
          }
          return { line_start: i + 1, line_end: i + 1 };
        }
      }
      return { line_start: Math.max(1, before), line_end: Math.max(1, before) };
    }
    // 3) fuzzy: token overlap
    var tokens = needle.toLowerCase().split(/\s+/).filter(Boolean);
    if (tokens.length) {
      var best = -1, bestScore = 0;
      for (i = 0; i < norm.length; i++) {
        var hay = norm[i].toLowerCase(); var score = 0;
        for (j = 0; j < tokens.length; j++) if (hay.indexOf(tokens[j]) !== -1) score++;
        if (score > bestScore) { bestScore = score; best = i; }
      }
      if (bestScore > 0) return { line_start: best + 1, line_end: best + 1 };
    }
    return { line_start: null, line_end: null };
  }

  /* Build an anchor for a user selection inside `root`. */
  function anchorFromSelection(root, artifactTextFallback) {
    var sel = (typeof window !== "undefined" && window.getSelection) ? window.getSelection() : null;
    if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return null;
    var range = sel.getRangeAt(0);
    if (root && !root.contains(range.commonAncestorContainer)) return null;
    var quote = normalizeQuote(sel.toString());
    if (!quote) return null;
    var lineInfo = { line_start: null, line_end: null };
    var startLine = lineNumberOf(root, range.startContainer, range.startOffset);
    var endLine = lineNumberOf(root, range.endContainer, range.endOffset);
    if (startLine != null) lineInfo.line_start = startLine;
    if (endLine != null) lineInfo.line_end = endLine;
    if (lineInfo.line_start != null && lineInfo.line_end == null) lineInfo.line_end = lineInfo.line_start;
    if (lineInfo.line_start != null && lineInfo.line_end != null && lineInfo.line_end < lineInfo.line_start) {
      var t = lineInfo.line_start; lineInfo.line_start = lineInfo.line_end; lineInfo.line_end = t;
    }
    if (lineInfo.line_start == null) {
      var fallback = findQuoteLineRange(artifactTextFallback, quote);
      lineInfo = fallback;
    }
    return { quote: quote.slice(0, 4000), line_start: lineInfo.line_start, line_end: lineInfo.line_end, rect: range.getBoundingClientRect() };
  }

  function lineNumberOf(root, node, offset) {
    if (!root || !node) return null;
    var el = node.nodeType === 1 ? node : node.parentNode;
    while (el && el !== root) {
      if (el.classList && el.classList.contains("sa-line")) {
        var n = parseInt(el.getAttribute("data-line"), 10);
        return isNaN(n) ? null : n;
      }
      el = el.parentNode;
    }
    return null;
  }

  /* Anchor for clicking a line gutter. */
  function anchorFromLine(root, lineEl) {
    var n = parseInt(lineEl && lineEl.getAttribute("data-line"), 10);
    if (isNaN(n)) return null;
    var textEl = lineEl.querySelector ? lineEl.querySelector(".sa-text") : null;
    var quote = textEl ? oneLine(textEl.textContent || "") : "";
    return { quote: quote.slice(0, 4000), line_start: n, line_end: n, rect: lineEl.getBoundingClientRect ? lineEl.getBoundingClientRect() : null };
  }

  /* ---------- Send comments to chat formatting ---------- */
  /* Requirement format: Re: <artifact> ("<quote>"): <comment> */
  function formatComment(c) {
    var name = oneLine(c && (c.artifact || c.artifactName || "artifact")) || "artifact";
    var body = String((c && (c.body || c.comment || c.text)) || "").trim();
    var quote = c && c.quote ? normalizeQuote(c.quote) : "";
    var anchor;
    if (quote) {
      anchor = ' ("' + quote + '")';
    } else if (c && c.line_start != null) {
      var range = "line " + c.line_start + (c.line_end != null && c.line_end !== c.line_start ? "-" + c.line_end : "");
      anchor = " (" + range + ")";
    } else {
      anchor = "";
    }
    return "Re: " + name + anchor + ": " + body;
  }

  function isAnchored(c) {
    return !!(c && (normalizeQuote(c.quote) || c.line_start != null || c.line_end != null));
  }

  /* Unresolved anchored comments, formatted for the chat composer. */
  function formatCommentsForChat(comments) {
    return (comments || [])
      .filter(function (c) { return c && !c.resolved && isAnchored(c); })
      .map(formatComment)
      .join("\n");
  }

  /* ---------- pane ---------- */
  var KIND_LABEL = { plan: "Plan", markdown: "Markdown", diff: "Diff", code: "Code", media: "Media", link: "Link", file: "File", artifact: "Artifact" };

  function createPane(container, opts) {
    opts = opts || {};
    var state = {
      container: container,
      opts: opts,
      threadId: null,
      artifacts: [],
      activeId: null,
      pinned: {},           // artifact id -> true
      comments: {},          // artifact id -> [comment]
      anchor: null,          // pending selection anchor
      destroyed: false,
      floatingEl: null,
      popEl: null,
    };

    var root = document.createElement("div");
    root.className = "sa-pane";
    container.appendChild(root);

    /* restore pinned per thread */
    function pinKey() { return "sa-pinned:" + (state.threadId || ""); }
    function loadPinned() {
      try { var v = JSON.parse((window.localStorage && localStorage.getItem(pinKey())) || "{}"); return v && typeof v === "object" ? v : {}; }
      catch (_) { return {}; }
    }
    function savePinned() {
      try { if (window.localStorage) localStorage.setItem(pinKey(), JSON.stringify(state.pinned)); } catch (_) {}
    }

    function apiFetch(method, url, body) {
      var init = { method: method, headers: {} };
      if (body !== undefined) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
      return fetch(url, init).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (j) {
          if (!r.ok) throw new Error((j && j.error) || ("HTTP " + r.status));
          return j;
        });
      });
    }

    function currentArtifact() {
      for (var i = 0; i < state.artifacts.length; i++) if (state.artifacts[i].id === state.activeId) return state.artifacts[i];
      return null;
    }

    /* fetch comments for active artifact */
    function loadComments(aid) {
      if (!state.threadId || !aid) return Promise.resolve();
      return apiFetch("GET", API_COMMENTS + "?thread=" + encodeURIComponent(state.threadId) + "&artifact=" + encodeURIComponent(aid))
        .then(function (j) { state.comments[aid] = (j && j.comments) || []; render(); })
        .catch(function () { state.comments[aid] = state.comments[aid] || []; render(); });
    }

    /* ---- rendering ---- */
    function renderLines(a) {
      var text = artifactText(a);
      var lines = text.split(/\r?\n/);
      if (lines.length === 1 && lines[0] === "") lines = [];
      var html = lines.map(function (l, i) {
        return '<div class="sa-line" data-line="' + (i + 1) + '">' +
          '<span class="sa-gutter" data-line="' + (i + 1) + '" title="Comment on line ' + (i + 1) + '" role="button" tabindex="0" aria-label="Comment on line ' + (i + 1) + '">' + (i + 1) + '</span>' +
          '<span class="sa-text">' + (l ? esc(l) : "&nbsp;") + "</span></div>";
      }).join("");
      return html || '<div class="sa-empty">No inline content — see source.</div>';
    }

    function renderComments(a) {
      var list = (state.comments[a.id] || []).slice();
      if (!list.length) return '<div class="sa-comments"><div class="sa-none">No comments yet.</div></div>';
      var cards = list.map(function (c) {
        var anchorTxt = c.quote ? '“' + esc(oneLine(c.quote).slice(0, 120)) + '”'
          : (c.line_start != null ? "line " + c.line_start + (c.line_end != null && c.line_end !== c.line_start ? "–" + c.line_end : "") : "whole artifact");
        return '<div class="sa-card' + (c.resolved ? " is-resolved" : "") + '" data-comment-id="' + esc(c.id) + '">' +
          '<div class="sa-card-anchor">' + anchorTxt + "</div>" +
          '<div class="sa-card-body">' + esc(c.body) + "</div>" +
          (c.author ? '<div class="sa-card-meta">' + esc(c.author) + "</div>" : "") +
          '<div class="sa-card-actions">' +
            '<button type="button" class="sa-btn" data-act="resolve" data-id="' + esc(c.id) + '">' + (c.resolved ? "Reopen" : "Resolve") + "</button>" +
            '<button type="button" class="sa-btn sa-danger" data-act="delete" data-id="' + esc(c.id) + '">Delete</button>' +
          "</div></div>";
      }).join("");
      return '<div class="sa-comments">' + cards + "</div>";
    }

    function artifactItem(a, i) {
      var pinned = !!state.pinned[a.id];
      var active = a.id === state.activeId;
      return '<div class="sa-artifact' + (active ? " is-active" : "") + (pinned ? " is-pinned" : "") + '" data-artifact-id="' + esc(a.id) + '">' +
        '<div class="sa-art-head">' +
          '<button type="button" class="sa-art-open" data-act="open" data-id="' + esc(a.id) + '">' +
            '<span class="sa-kind sa-kind-' + esc(a.kind) + '">' + esc(KIND_LABEL[a.kind] || a.kind) + "</span>" +
            '<span class="sa-art-title">' + esc(a.title) + "</span>" +
          "</button>" +
          '<button type="button" class="sa-pin" data-act="pin" data-id="' + esc(a.id) + '" aria-pressed="' + pinned + '" title="' + (pinned ? "Unpin" : "Pin") + ' artifact" aria-label="' + (pinned ? "Unpin" : "Pin") + ' artifact">' +
            (pinned ? "★" : "☆") + "</button>" +
        "</div>" +
        (active || pinned
          ? '<div class="sa-art-body sa-md" data-artifact-body="' + esc(a.id) + '">' + renderLines(a) + renderComments(a) + "</div>"
          : "") +
        "</div>";
    }

    function render() {
      if (state.destroyed) return;
      var unresolved = 0;
      Object.keys(state.comments).forEach(function (k) {
        (state.comments[k] || []).forEach(function (c) { if (!c.resolved && isAnchored(c)) unresolved++; });
      });
      var pinnedFirst = state.artifacts.slice().sort(function (a, b) {
        return (state.pinned[b.id] ? 1 : 0) - (state.pinned[a.id] ? 1 : 0);
      });
      root.innerHTML =
        '<div class="sa-bar">' +
          '<span class="sa-title">Artifacts</span>' +
          '<button type="button" class="sa-btn sa-send" data-act="send-to-chat" title="Send unresolved anchored comments to chat">Send comments to chat' +
            (unresolved ? " (" + unresolved + ")" : "") + "</button>" +
        "</div>" +
        (pinnedFirst.length
          ? '<div class="sa-list">' + pinnedFirst.map(artifactItem).join("") + "</div>"
          : '<div class="sa-empty">No artifacts for this thread yet.</div>');
    }

    /* ---- interactions ---- */
    root.addEventListener("click", function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest("[data-act]") : null;
      if (btn) {
        var act = btn.getAttribute("data-act");
        var id = btn.getAttribute("data-id");
        if (act === "open") { state.activeId = id; render(); loadComments(id); return; }
        if (act === "pin") {
          if (state.pinned[id]) delete state.pinned[id]; else state.pinned[id] = true;
          savePinned(); render(); return;
        }
        if (act === "resolve") { doResolve(id, null); return; }
        if (act === "delete") { doDelete(id); return; }
        if (act === "send-to-chat") { sendCommentsToChat(); return; }
      }
      var gutter = ev.target && ev.target.closest ? ev.target.closest(".sa-gutter") : null;
      if (gutter) { showCommentPopover(anchorFromLine(gutter.closest(".sa-line") || gutter.parentNode, gutter)); }
    });

    var selTimer = null;
    root.addEventListener("mouseup", function () { scheduleSelectionCheck(); });
    root.addEventListener("keyup", function () { scheduleSelectionCheck(); });
    root.addEventListener("touchend", function () { scheduleSelectionCheck(); });
    function scheduleSelectionCheck() {
      if (selTimer) clearTimeout(selTimer);
      selTimer = setTimeout(onSelectionMaybe, 10);
    }
    function onSelectionMaybe() {
      var a = currentArtifact();
      if (!a) return;
      var body = root.querySelector('[data-artifact-body="' + cssEsc(a.id) + '"]');
      if (!body) return;
      var anchor = anchorFromSelection(body, artifactText(a));
      if (!anchor) { hideFloating(); return; }
      state.anchor = anchor;
      showFloating(anchor);
    }

    /* floating Comment button */
    var floating = document.createElement("button");
    floating.type = "button";
    floating.className = "sa-floating";
    floating.textContent = "Comment";
    floating.hidden = true;
    document.body.appendChild(floating);
    state.floatingEl = floating;
    floating.addEventListener("mousedown", function (ev) { ev.preventDefault(); });
    floating.addEventListener("click", function () { if (state.anchor) showCommentPopover(state.anchor); });

    function showFloating(anchor) {
      var rect = anchor.rect || { left: 0, top: 0, bottom: 0, right: 0 };
      floating.style.left = Math.max(4, (rect.left || 0) + (rect.width || 0) / 2 - 44) + "px";
      floating.style.top = Math.max(4, (rect.top || rect.bottom || 0) - 34) + "px";
      floating.hidden = false;
    }
    function hideFloating() { floating.hidden = true; }

    /* inline comment box */
    var pop = document.createElement("div");
    pop.className = "sa-pop";
    pop.hidden = true;
    document.body.appendChild(pop);
    state.popEl = pop;
    pop.innerHTML =
      '<div class="sa-pop-quote"></div>' +
      '<textarea class="sa-pop-input" rows="3" placeholder="Add a comment…"></textarea>' +
      '<div class="sa-pop-actions"><button type="button" class="sa-btn" data-pop="cancel">Cancel</button>' +
      '<button type="button" class="sa-btn sa-primary" data-pop="save">Comment</button></div>';
    pop.addEventListener("click", function (ev) {
      var b = ev.target && ev.target.closest ? ev.target.closest("[data-pop]") : null;
      if (!b) return;
      if (b.getAttribute("data-pop") === "cancel") { hidePop(); return; }
      if (b.getAttribute("data-pop") === "save") { saveComment(); return; }
    });

    function showCommentPopover(anchor) {
      if (!anchor) return;
      state.anchor = anchor;
      hideFloating();
      var rect = anchor.rect || { left: 8, top: 8, bottom: 8 };
      var q = pop.querySelector(".sa-pop-quote");
      q.textContent = anchor.quote ? "“" + oneLine(anchor.quote).slice(0, 160) + "”"
        : (anchor.line_start != null ? "Line " + anchor.line_start : "Whole artifact");
      var left = Math.min(Math.max(4, rect.left || 8), (window.innerWidth || 800) - 300);
      var top = Math.max(4, (rect.bottom != null ? rect.bottom : (rect.top || 8)) + 6);
      pop.style.left = left + "px";
      pop.style.top = top + "px";
      pop.hidden = false;
      var input = pop.querySelector(".sa-pop-input");
      input.value = "";
      setTimeout(function () { input.focus(); }, 0);
    }
    function hidePop() { pop.hidden = true; state.anchor = null; }

    function saveComment() {
      var a = currentArtifact();
      var input = pop.querySelector(".sa-pop-input");
      var body = String(input.value || "").trim();
      if (!a || !body || !state.threadId) { hidePop(); return; }
      var anchor = state.anchor || {};
      var payload = {
        thread: state.threadId,
        artifact: a.id,
        quote: anchor.quote || "",
        line_start: anchor.line_start == null ? null : anchor.line_start,
        line_end: anchor.line_end == null ? null : anchor.line_end,
        body: body,
        author: (opts.author || "hud"),
      };
      apiFetch("POST", API_COMMENTS, payload)
        .then(function () { hidePop(); return loadComments(a.id); })
        .catch(function (err) { console.warn("artifacts-pane: save comment failed", err); });
    }

    function doResolve(commentId, resolved) {
      var a = currentArtifact();
      if (!a || !state.threadId) return;
      var list = state.comments[a.id] || [];
      var cur = list.filter(function (c) { return c.id === commentId; })[0];
      var next = resolved == null ? !(cur && cur.resolved) : !!resolved;
      apiFetch("POST", API_RESOLVE, { thread: state.threadId, id: commentId, resolved: next })
        .then(function () { return loadComments(a.id); })
        .catch(function (err) { console.warn("artifacts-pane: resolve failed", err); });
    }

    function doDelete(commentId) {
      var a = currentArtifact();
      if (!a || !state.threadId) return;
      apiFetch("DELETE", API_COMMENTS + "?thread=" + encodeURIComponent(state.threadId) + "&id=" + encodeURIComponent(commentId))
        .then(function () { return loadComments(a.id); })
        .catch(function (err) { console.warn("artifacts-pane: delete failed", err); });
    }

    /* ---- Send comments to chat ---- */
    function sendCommentsToChat() {
      // ensure latest comments for visible artifacts are considered
      var all = [];
      Object.keys(state.comments).forEach(function (k) {
        (state.comments[k] || []).forEach(function (c) { all.push(c); });
      });
      var text = formatCommentsForChat(all);
      if (!text) return "";
      if (typeof opts.onSendToChat === "function") { opts.onSendToChat(text); return text; }
      insertIntoComposer(text, opts.composer);
      return text;
    }

    function insertIntoComposer(text, composer) {
      var ta = null;
      if (composer) {
        ta = typeof composer === "string" ? document.querySelector(composer) : composer;
      }
      if (!ta) ta = document.getElementById("cmpText");
      if (!ta) ta = document.querySelector(".cmp textarea");
      if (!ta) ta = document.querySelector("textarea");
      if (!ta) return false;
      var existing = String(ta.value || "");
      var addition = (existing && !existing.endsWith("\n") ? "\n" : "") + text;
      ta.value = existing + addition;
      try { ta.dispatchEvent(new Event("input", { bubbles: true })); } catch (_) {}
      try { ta.focus(); } catch (_) {}
      return true;
    }

    /* ---------- public API ---------- */
    return {
      setThread: function (threadId, items) {
        state.threadId = threadId == null ? null : String(threadId);
        state.pinned = loadPinned();
        state.comments = {};
        state.anchor = null;
        hidePop(); hideFloating();
        if (items !== undefined && items !== null) {
          state.artifacts = normalizeArtifacts(items);
          state.activeId = state.artifacts.length ? state.artifacts[0].id : null;
          render();
          // hydrate comments for visible artifacts
          state.artifacts.forEach(function (a) { loadComments(a.id); });
        } else {
          state.artifacts = [];
          state.activeId = null;
          render();
          fetchThreadArtifacts();
        }
      },
      mountRoot: root,
      _state: state,
      cleanup: function () {
        try { if (state.floatingEl) state.floatingEl.remove(); } catch (_) {}
        try { if (state.popEl) state.popEl.remove(); } catch (_) {}
        try { root.remove(); } catch (_) {}
      },
    };

    function fetchThreadArtifacts() {
      if (!state.threadId) return;
      var tid = encodeURIComponent(state.threadId);
      var manifestP = apiFetch("GET", "/api/manifest?thread=" + tid).catch(function () { return null; });
      var taP = apiFetch("GET", "/api/thread_artifacts?id=" + tid).catch(function () { return null; });
      Promise.all([taP, manifestP]).then(function (res) {
        var merged = [].concat(normalizeArtifacts(res[0]), normalizeArtifacts(res[1]));
        // dedupe by id
        var seen = {}; var out = [];
        merged.forEach(function (a) { if (!seen[a.id]) { seen[a.id] = 1; out.push(a); } });
        state.artifacts = out;
        state.activeId = out.length ? out[0].id : null;
        render();
        state.artifacts.forEach(function (a) { loadComments(a.id); });
      });
    }
  }

  function cssEsc(s) { return String(s).replace(/["\\]/g, "\\$&"); }

  /* ---------- module API ---------- */
  var mounted = null;

  function mount(container, opts) {
    if (!container) throw new Error("SubwayArtifactsPane.mount: container required");
    destroy();
    mounted = createPane(container, opts || {});
    if (opts && opts.threadId) mounted.setThread(opts.threadId, opts.items);
    return mounted;
  }

  function setThread(threadId, items) {
    if (!mounted) throw new Error("SubwayArtifactsPane.setThread: call mount() first");
    mounted.setThread(threadId, items);
  }

  function destroy() {
    if (!mounted) return;
    mounted._state.destroyed = true;
    try { mounted.cleanup(); } catch (_) {}
    mounted = null;
  }

  var api = {
    mount: mount,
    setThread: setThread,
    destroy: destroy,
    // pure helpers (also used by tests)
    formatComment: formatComment,
    formatCommentsForChat: formatCommentsForChat,
    isAnchored: isAnchored,
    normalizeQuote: normalizeQuote,
    findQuoteLineRange: findQuoteLineRange,
    anchorFromSelection: anchorFromSelection,
    anchorFromLine: anchorFromLine,
    normalizeArtifacts: normalizeArtifacts,
    kindOf: kindOf,
    esc: esc,
  };

  if (typeof window !== "undefined") window.SubwayArtifactsPane = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
