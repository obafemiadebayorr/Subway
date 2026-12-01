(function (root, attach) {
  if (typeof module === "object" && module.exports) {
    module.exports = attach;
  } else if (root && root.SubwayBlocks) {
    attach(root.SubwayBlocks);
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function (api) {
  "use strict";

  const TRAVEL_PX = 24;
  const COPIED_RESET_MS = 1600;
  const EASE_OUT = "cubic-bezier(0.23, 1, 0.32, 1)";

  function applyClasses(el, classes) {
    if (typeof api.applyClasses === "function") {
      return api.applyClasses(el, classes);
    }
    el.className = classes.join(" ");
    if (el.classList && typeof el.classList.add === "function") {
      el.classList.add(...classes);
    }
  }

  function pathBasename(value) {
    if (typeof api.pathBasename === "function") {
      return api.pathBasename(value);
    }
    const parts = String(value == null ? "" : value).split(/[\\/]/);
    return parts.length ? parts[parts.length - 1] : "";
  }

  function toChangeCount(value) {
    const n = Number(value);
    return isFinite(n) ? n : 0;
  }

  function summarizeChanges(stepsOrTurn) {
    const empty = { files: [], total_added: 0, total_removed: 0 };
    if (!stepsOrTurn) return empty;
    const block = stepsOrTurn.block ? stepsOrTurn.block : stepsOrTurn;
    if (block && block.change_summary && typeof block.change_summary === "object") {
      const cs = block.change_summary;
      const src = Array.isArray(cs.files) ? cs.files : [];
      const files = [];
      for (let i = 0; i < src.length; i++) {
        const f = src[i] || {};
        files.push({
          path: String(f.path ?? ""),
          added: toChangeCount(f.added),
          removed: toChangeCount(f.removed),
        });
      }
      return {
        files,
        total_added: toChangeCount(cs.total_added),
        total_removed: toChangeCount(cs.total_removed),
      };
    }
    let steps = stepsOrTurn;
    if (!Array.isArray(steps)) {
      steps = Array.isArray(block.steps) ? block.steps : (Array.isArray(block.calls) ? block.calls : []);
    }
    const byPath = Object.create(null);
    const order = [];
    let totalAdded = 0;
    let totalRemoved = 0;
    for (let i = 0; i < steps.length; i++) {
      const step = steps[i];
      const b = step && step.block ? step.block : (step || {});
      if (String(b.type || "") !== "edit") continue;
      const path = pathBasename(b.path ?? b.file ?? b.filename ?? "");
      if (!path) continue;
      const added = toChangeCount(b.added ?? b.additions ?? b.insertions ?? 0);
      const removed = toChangeCount(b.removed ?? b.deletions ?? 0);
      if (!byPath[path]) {
        byPath[path] = { path, added: 0, removed: 0 };
        order.push(path);
      }
      byPath[path].added += added;
      byPath[path].removed += removed;
      totalAdded += added;
      totalRemoved += removed;
    }
    if (!order.length) return empty;
    const files = [];
    for (let i = 0; i < order.length; i++) files.push(byPath[order[i]]);
    return { files, total_added: totalAdded, total_removed: totalRemoved };
  }

  function renderChangeSummary(ev, opts) {
    const summary = summarizeChanges(ev);
    if (!summary.total_added && !summary.total_removed) return null;
    const el = document.createElement("div");
    applyClasses(el, ["blk-turn-changes"]);
    const stat = document.createElement("span");
    applyClasses(stat, ["blk-changes-stat"]);
    const count = summary.files.length;
    stat.textContent = `+${summary.total_added}/-${summary.total_removed}` +
      (count === 1 ? " · 1 file" : ` · ${count} files`);
    el.appendChild(stat);
    const block = ev && ev.block ? ev.block : (ev || {});
    const cs = block.change_summary || {};
    if (cs.diff_ref != null) {
      const btn = document.createElement("button");
      applyClasses(btn, ["blk-open-diff"]);
      btn.setAttribute("type", "button");
      btn.textContent = "Open diff";
      btn.dataset.diffRef = String(cs.diff_ref);
      const handler = opts && typeof opts.onOpenDiff === "function" ? opts.onOpenDiff : null;
      if (handler) {
        const ref = cs.diff_ref;
        if (typeof btn.addEventListener === "function") {
          btn.addEventListener("click", function () { handler(ref); });
        } else {
          btn.onclick = function () { handler(ref); };
        }
      }
      el.appendChild(btn);
    }
    return el;
  }



  function escapeHtml(s) {
    if (typeof api.escapeHtml === "function") return api.escapeHtml(s);
    if (s == null) return "";
    return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
  }

  function renderDiffCard(ev, opts) {
    opts = opts || {};
    const block = ev && ev.block ? ev.block : (ev || {});
    const diffText = block.diff == null ? "" : String(block.diff);
    const added = Number(block.lines_added || 0);
    const removed = Number(block.lines_removed || 0);
    const sum = (isFinite(added)?added:0) + (isFinite(removed)?removed:0);

    const el = document.createElement("details");
    applyClasses(el, ["blk-diff-card", "rail-track"]);
    if (ev && ev.id != null) el.dataset.eventId = String(ev.id);
    if (ev && ev.seq != null) el.dataset.seq = String(ev.seq);
    el.dataset.blockType = "edit";
    el.open = !(sum > 120);

    // header
    const summary = document.createElement("summary");

    const pathEl = document.createElement("span");
    applyClasses(pathEl, ["blk-diff-path"]);
    pathEl.innerHTML = escapeHtml(block.path);
    pathEl.setAttribute("title", block.path == null ? "" : String(block.path));
    summary.appendChild(pathEl);

    const sha = document.createElement("span");
    applyClasses(sha, ["blk-diff-sha"]);
    const pre = block.pre_sha ? String(block.pre_sha) : "";
    const post = block.post_sha ? String(block.post_sha) : "";
    if (pre && post) sha.textContent = pre.slice(0,7) + ".." + post.slice(0,7);
    else if (pre) sha.textContent = pre.slice(0,7);
    else if (post) sha.textContent = post.slice(0,7);
    summary.appendChild(sha);

    const stat = document.createElement("span");
    applyClasses(stat, ["blk-diff-stat"]);
    stat.textContent = "+" + (isFinite(added)?added:0) + " -" + (isFinite(removed)?removed:0);
    summary.appendChild(stat);

    const openBtn = document.createElement("button");
    applyClasses(openBtn, ["blk-open-file"]);
    openBtn.setAttribute("type", "button");
    openBtn.textContent = "Open file";
    openBtn.dataset.path = block.path == null ? "" : String(block.path);
    if (typeof openBtn.addEventListener === "function") {
      openBtn.addEventListener("click", function (e) {
        if (e && typeof e.stopPropagation === "function") e.stopPropagation();
        if (opts && typeof opts.onOpenFile === "function") opts.onOpenFile(block.path);
      });
    } else {
      openBtn.onclick = function (e) {
        if (e && typeof e.stopPropagation === "function") e.stopPropagation();
        if (opts && typeof opts.onOpenFile === "function") opts.onOpenFile(block.path);
      };
    }
    summary.appendChild(openBtn);

    const tabsWrapper = document.createElement("div");
    applyClasses(tabsWrapper, ["blk-diff-tabs"]);
    tabsWrapper.setAttribute("role", "tablist");
    tabsWrapper.setAttribute("aria-label", "Artifact view");

    const inlineBtn = document.createElement("button");
    inlineBtn.setAttribute("type", "button");
    inlineBtn.setAttribute("role", "tab");
    inlineBtn.setAttribute("data-diff-mode", "inline");
    inlineBtn.dataset.diffMode = "inline";
    inlineBtn.textContent = "Inline";

    const splitBtn = document.createElement("button");
    splitBtn.setAttribute("type", "button");
    splitBtn.setAttribute("role", "tab");
    splitBtn.setAttribute("data-diff-mode", "split");
    splitBtn.dataset.diffMode = "split";
    splitBtn.textContent = "Split";

    tabsWrapper.appendChild(inlineBtn);
    tabsWrapper.appendChild(splitBtn);
    summary.appendChild(tabsWrapper);

    const copyText = block.copy_text != null ? String(block.copy_text) : diffText;
    let copyBtn = null;
    let copyResetTimer = null;
    if (copyText) {
      copyBtn = document.createElement("button");
      applyClasses(copyBtn, ["blk-diff-copy"]);
      copyBtn.setAttribute("type", "button");
      copyBtn.setAttribute("aria-label", "Copy");
      function handleCopy(e) {
        if (e && typeof e.stopPropagation === "function") e.stopPropagation();
        if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
          try {
            const p = navigator.clipboard.writeText(copyText);
            if (p && typeof p.then === "function" && typeof p.catch === "function") {
              p.catch(function () {});
            }
          } catch (_) {}
        }
        copyBtn.dataset.copied = "true";
        copyBtn.setAttribute("aria-label", "Copied");
        if (copyResetTimer) {
          clearTimeout(copyResetTimer);
          copyResetTimer = null;
        }
        copyResetTimer = setTimeout(function () {
          if (copyBtn) {
            delete copyBtn.dataset.copied;
            copyBtn.setAttribute("aria-label", "Copy");
          }
          copyResetTimer = null;
        }, COPIED_RESET_MS);
      }
      if (typeof copyBtn.addEventListener === "function") {
        copyBtn.addEventListener("click", handleCopy);
      } else {
        copyBtn.onclick = handleCopy;
      }
      summary.appendChild(copyBtn);
    }

    el.appendChild(summary);

    const body = document.createElement("div");
    applyClasses(body, ["blk-diff-body"]);
    el.appendChild(body);

    let mode = "inline";
    el.dataset.pane = "inline";
    body.dataset.pane = "inline";

    function syncModeButtons() {
      const isInline = mode === "inline";
      const isSplit = mode === "split";
      inlineBtn.setAttribute("aria-pressed", isInline ? "true" : "false");
      inlineBtn.setAttribute("aria-selected", isInline ? "true" : "false");
      splitBtn.setAttribute("aria-pressed", isSplit ? "true" : "false");
      splitBtn.setAttribute("aria-selected", isSplit ? "true" : "false");
    }
    function renderBody() {
      const diffHelper = opts && opts.diff ? opts.diff : (globalThis.SubwayDiff || {});
      const renderFn = diffHelper && typeof diffHelper.renderDiffHtml === "function" ? diffHelper.renderDiffHtml : null;
      if (renderFn) {
        try { body.innerHTML = renderFn(diffText, mode); } catch (e) { body.innerHTML = "<pre class=\"blk-diff-plain\">" + escapeHtml(diffText) + "</pre>"; }
      } else {
        body.innerHTML = "<pre class=\"blk-diff-plain\">" + escapeHtml(diffText) + "</pre>";
      }
      try { el._innerHTML = "<span class=\"blk-diff-path\">" + escapeHtml(block.path) + "</span>" + (body.innerHTML || ""); } catch (_) {}
    }
    function switchMode(m) {
      if (m === mode) return;
      const prevMode = mode;
      mode = m;
      const dir = (m === "split" && prevMode === "inline") ? 1 : -1;
      el.dataset.pane = m;
      body.dataset.pane = m;
      body.dataset.paneDir = String(dir);

      const prefersReduced = typeof window !== "undefined" &&
        window.matchMedia &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches;

      if (!prefersReduced && body.style) {
        body.style.transition = "transform 200ms " + EASE_OUT + ", opacity 200ms " + EASE_OUT;
        body.style.transform = "translateX(" + (dir * TRAVEL_PX) + "px)";
        body.style.opacity = "0";
        if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
          window.requestAnimationFrame(function () {
            body.style.transform = "translateX(0)";
            body.style.opacity = "1";
          });
        } else {
          setTimeout(function () {
            body.style.transform = "translateX(0)";
            body.style.opacity = "1";
          }, 0);
        }
      } else if (body.style) {
        body.style.transition = "none";
        body.style.transform = "none";
        body.style.opacity = "1";
      }

      syncModeButtons();
      renderBody();
    }
    syncModeButtons();
    if (typeof inlineBtn.addEventListener === "function") {
      inlineBtn.addEventListener("click", function (e) { if (e && e.stopPropagation) e.stopPropagation(); switchMode("inline"); });
      splitBtn.addEventListener("click", function (e) { if (e && e.stopPropagation) e.stopPropagation(); switchMode("split"); });
    } else {
      inlineBtn.onclick = function (e) { if (e && e.stopPropagation) e.stopPropagation(); switchMode("inline"); };
      splitBtn.onclick = function (e) { if (e && e.stopPropagation) e.stopPropagation(); switchMode("split"); };
    }
    renderBody();
    return el;
  }

  if (typeof api.registerRenderer === "function") {
    api.registerRenderer("edit", renderDiffCard);
  }

  Object.assign(api, {
    TRAVEL_PX,
    COPIED_RESET_MS,
    EASE_OUT,
    renderDiffCard,
    toChangeCount,
    summarizeChanges,
    renderChangeSummary,
  });

  return api;
});
