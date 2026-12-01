(function (root, attach) {
  if (typeof module === "object" && module.exports) {
    module.exports = attach;
  } else if (root && root.SubwayBlocks) {
    attach(root.SubwayBlocks);
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function (api) {
  "use strict";

  const escapeHtml = api.escapeHtml;

  const WORD_TRANSITION_MS = 220;
  const WORD_BLUR_PX = 4;
  const EASE_OUT = "cubic-bezier(0.23, 1, 0.32, 1)";
  const AUTO_COLLAPSE_DELAY_MS = 600;
  const MS_PER_SECOND = 1000;
  const SHIMMER_SECONDS = 1.8;

  const HAS_WORD_CHARACTER = /[\p{L}\p{N}]/u;

  function _prefersReducedMotion() {
    try {
      return typeof window !== "undefined" &&
        window.matchMedia &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    } catch (_) {
      return false;
    }
  }

  /* smoothui ai-citation pill + source card, same markup and CSS as the chat markdown (.cv-cite in rail.css). */
  let _citeSeq = 0;
  function citePill(n, c) {
    const url = String(c.url || "");
    const host = ((url.match(/^https?:\/\/(?:www\.)?([^/?#:]+)/i) || [])[1]) || url;
    const id = "blkc" + (++_citeSeq);
    const desc = c.description || c.snippet || c.cited_text || "";
    return `<span class="cv-cite blk-citation-wrap"><a class="cv-cite-pill" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer" aria-describedby="${id}">${escapeHtml(n)}</a>` +
      `<span class="cv-cite-card" role="tooltip" id="${id}"><span class="cv-cite-head"><span class="cv-cite-icon"><svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="12" r="10"/><path d="M2 12h20M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg></span>` +
      `<span class="cv-cite-host">${escapeHtml(host)}</span><svg class="cv-cite-go" viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M7 7h10v10M7 17 17 7"/></svg></span>` +
      `<span class="cv-cite-title">${escapeHtml(c.title || host)}</span>${desc ? `<span class="cv-cite-desc">${escapeHtml(String(desc).slice(0, 240))}</span>` : ""}</span></span>`;
  }

  function _renderPlainTextBody(body, text, isLive, citations) {
    const reduceMotion = _prefersReducedMotion();
    const parts = String(text).split(/(\[\d+\])/g);
    let html = "";
    for (let i = 0; i < parts.length; i++) {
      const part = parts[i];
      if (!part) continue;
      const cite = part.match(/^\[(\d+)\]$/);
      if (cite) {
        // Render citation with link or span based on citations metadata
        const citationIndex = cite[1];
        const citation = citations && citations[citationIndex];
        if (citation && citation.url) {
          html += citePill(citationIndex, citation);
        } else if (citation) {
          html += `<span class="blk-citation" title="${escapeHtml(citationIndex || '')}">${escapeHtml(citationIndex)}</span>`;
        } else {
          // Fall back to existing [n] span when no citations metadata is provided
          html += `<span class="blk-citation" data-citation="${escapeHtml(cite[1])}">[${escapeHtml(cite[1])}]</span>`;
        }
        continue;
      }
      if (isLive && !reduceMotion) {
        // Wrap words in spans, preserve whitespace
        // Only wrap tokens matching HAS_WORD_CHARACTER in <span class="blk-word">
        // Leave bare punctuation and whitespace as raw text nodes
        const tokens = part.split(/(\s+)/);
        for (let j = 0; j < tokens.length; j++) {
          const tok = tokens[j];
          if (!tok) continue;
          if (/^\s+$/.test(tok)) {
            html += escapeHtml(tok);
          } else if (HAS_WORD_CHARACTER.test(tok)) {
            html += `<span class="blk-word">${escapeHtml(tok)}</span>`;
          } else {
            // Bare punctuation: leave as raw text node
            html += escapeHtml(tok);
          }
        }
      } else {
        html += escapeHtml(part);
      }
    }
    if (isLive) {
      html += '<span class="blk-caret" aria-hidden="true"></span>';
    }
    body.innerHTML = html;
  }

  function formatThinkingLabel(kind, durationMs, isLive) {
    // SmoothUI ai-reasoning summary: "Thinking" while live, "Thought for 1.2s" once timed, else "Reasoning".
    if (isLive) return "Thinking";
    if (kind === "redacted") return "Reasoning (redacted)";
    if (durationMs != null && !isNaN(durationMs)) {
      return `Thought for ${(Number(durationMs) / MS_PER_SECOND).toFixed(1)}s`;
    }
    return "Reasoning";
  }

  function renderTextBody(body, text, opts) {
    const streaming = opts?.streaming;
    const reduceMotion = _prefersReducedMotion();
    const citations = opts?.citations;
    body._rawText = String(text);  // deltas append to this, not to the rendered (markdown-stripped) textContent

    // Initialize _paintedCount if not present (for painted-token bookkeeping)
    if (!body._paintedCount) {
      body._paintedCount = 0;
    }

    const parts = String(text).split(/(\[\d+\])/g);
    let html = "";
    let newlyPainted = 0;

    for (let i = 0; i < parts.length; i++) {
      const part = parts[i];
      if (!part) continue;
      const cite = part.match(/^\[(\d+)\]$/);
      if (cite) {
        const citationIndex = cite[1];
        const citation = citations && citations[citationIndex];
        if (citation && citation.url) {
          html += citePill(citationIndex, citation);
        } else {
          html += `<span class="blk-citation" title="${escapeHtml(citationIndex || '')}">${escapeHtml(citationIndex)}</span>`;
        }
        continue;
      }
      if (streaming && !reduceMotion) {
        // Wrap words in spans, preserve whitespace
        // Only wrap tokens matching HAS_WORD_CHARACTER in <span class="blk-word">
        // Leave bare punctuation and whitespace as raw text nodes
        // Track newly painted tokens for animation
        const tokens = part.split(/(\s+)/);
        for (let j = 0; j < tokens.length; j++) {
          const tok = tokens[j];
          if (!tok) continue;
          if (/^\s+$/.test(tok)) {
            html += escapeHtml(tok);
          } else if (HAS_WORD_CHARACTER.test(tok)) {
            // New word token - track for .blk-word-new animation
            const wasPreviouslyPainted = body._paintedCount > 0;
            html += `<span class="blk-word${wasPreviouslyPainted ? " blk-word-new" : ""}">${escapeHtml(tok)}</span>`;
            if (wasPreviouslyPainted) {
              newlyPainted++;
            }
            // Increment painted count for this token
            body._paintedCount++;
          } else {
            // Bare punctuation: leave as raw text node
            html += escapeHtml(tok);
          }
        }
      } else {
        html += escapeHtml(part);
      }
    }
    if (streaming) {
      html += '<span class="blk-caret" aria-hidden="true"></span>';
    }
    body.innerHTML = html;
    return { html, newlyPainted };
  }

  // ev.ts is epoch seconds or ms; show a short local time ("9:50 PM"), "" when unparsable.
  function formatEventTime(ts) {
    const n = Number(ts);
    if (!isFinite(n) || n <= 0) return "";
    const d = new Date(n < 1e11 ? n * 1000 : n);
    if (isNaN(d.getTime())) return "";
    try {
      return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    } catch (_e) {
      return "";
    }
  }
  api.formatEventTime = formatEventTime;
  // Thinking with no text and no signature has nothing to show; callers skip it.
  api.isEmptyThinking = (ev) => {
    const b = ev?.block || {};
    return b.type === "thinking" && !String(b.text || "").trim() && !b.signature && b.kind !== "redacted";
  };

  function renderTextBlock(ev, opts) {
    const role = ev?.role || "assistant";
    const isLive = Boolean(opts?.streaming);
    const block = ev?.block || {};
    const text = block.text != null ? String(block.text) : "";

    const el = document.createElement("article");
    const roleClass = `blk-${escapeHtml(role)}`;
    const statusClass = isLive ? "blk-live" : "blk-settled";
    const hpRoleClass = (role === "user") ? "user" : "assistant";
    el.className = `blk-card blk-text rail-track ${roleClass} ${statusClass} hp-msg ${hpRoleClass}`;
    if (el.classList && typeof el.classList.add === "function") {
      el.classList.add("blk-card", "blk-text", "rail-track", roleClass, statusClass, "hp-msg", hpRoleClass);
    }
    if (isLive) el.setAttribute("aria-busy", "true");
    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = "text";
    el.dataset.streaming = isLive ? "true" : "false";
    el.setAttribute("data-streaming", isLive ? "true" : "false");
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);

    const meta = document.createElement("div");
    meta.className = "blk-meta";
    if (meta.classList && typeof meta.classList.add === "function") {
      meta.classList.add("blk-meta");
    }
    if (ev?.ts && formatEventTime(ev.ts)) {
      const tsEl = document.createElement("time");
      tsEl.className = "blk-ts";
      if (tsEl.classList && typeof tsEl.classList.add === "function") {
        tsEl.classList.add("blk-ts");
      }
      const tsText = formatEventTime(ev.ts);
      tsEl.textContent = tsText;
      if (tsText && typeof tsEl.setAttribute === "function") tsEl.setAttribute("datetime", String(ev.ts));
      meta.appendChild(tsEl);
    }
    const mmenuBtn = document.createElement("button");
    mmenuBtn.type = "button";
    mmenuBtn.className = "hp-mmenu";
    if (mmenuBtn.classList && typeof mmenuBtn.classList.add === "function") {
      mmenuBtn.classList.add("hp-mmenu");
    }
    mmenuBtn.setAttribute("data-hp-mmenu", "");
    mmenuBtn.setAttribute("aria-label", "Message actions");
    mmenuBtn.textContent = "⋯";
    if (ev?.id) mmenuBtn.dataset.eventId = String(ev.id);
    if (ev?.seq != null) mmenuBtn.dataset.seq = String(ev.seq);
    if (typeof mmenuBtn.addEventListener === "function") {
      mmenuBtn.addEventListener("click", (ev2) => {
        if (typeof opts?.onMenu === "function") opts.onMenu(ev2, el);
      });
    } else {
      mmenuBtn.onclick = (ev2) => {
        if (typeof opts?.onMenu === "function") opts.onMenu(ev2, el);
      };
    }
    meta.appendChild(mmenuBtn);
    el.appendChild(meta);

    const body = document.createElement("div");
    body.className = "blk-text-body ai-response";
    if (body.classList && typeof body.classList.add === "function") {
      body.classList.add("blk-text-body", "ai-response");
    }
    body.textContent = text;
    if ((block.format === "markdown" || (role === "assistant" && !isLive)) && typeof opts?.renderMarkdown === "function") {
      body.innerHTML = opts.renderMarkdown(text);
    } else {
      _renderPlainTextBody(body, text, isLive, opts?.citations);
    }
    el.appendChild(body);

    return el;
  }

  function renderThinkingBlock(ev, opts) {
    const isLive = Boolean(opts?.streaming);
    const block = ev?.block || {};
    const kind = block.kind || (block.signature && !block.text ? "redacted" : "text");
    const durationMs = block.duration_ms;
    const text = block.text != null ? String(block.text) : "";

    const el = document.createElement("details");
    const statusClass = isLive ? "blk-live" : "blk-settled";
    el.className = `blk-card blk-reason blk-steam rail-track ${statusClass}`;
    if (el.classList && typeof el.classList.add === "function") {
      el.classList.add("blk-card", "blk-reason", "blk-steam", "rail-track", statusClass);
    }
    el.open = isLive;
    // Self-timing (both sources): record when a live trace starts; on settle the
    // duration is measured here when the manifest carries no duration_ms.
    if (isLive) {
      el._reasoningStartedAt = Date.now();
      el.setAttribute("aria-busy", "true");
    }
    el.setAttribute("data-state", isLive ? "open" : "closed");
    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = "thinking";
    el.dataset.streaming = isLive ? "true" : "false";
    el.setAttribute("data-streaming", isLive ? "true" : "false");
    if (durationMs != null && !isNaN(durationMs)) {
      el.dataset.durationMs = String(Number(durationMs));
    }
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);

    const summary = document.createElement("summary");
    summary.className = "blk-reason-summary";
    if (summary.classList && typeof summary.classList.add === "function") {
      summary.classList.add("blk-reason-summary");
    }

    summary.setAttribute("aria-expanded", String(el.open));

    const labelSpan = document.createElement("span");
    labelSpan.className = "blk-reason-label";
    if (labelSpan.classList && typeof labelSpan.classList.add === "function") {
      labelSpan.classList.add("blk-reason-label");
    }
    labelSpan.textContent = formatThinkingLabel(kind, durationMs, isLive);
    // Leading 14px chevron in a 16px box that turns 90° when open (source ChevronRight).
    const chev = document.createElement("span");
    chev.className = "blk-reason-chev";
    if (chev.classList && typeof chev.classList.add === "function") chev.classList.add("blk-reason-chev");
    chev.setAttribute("aria-hidden", "true");
    chev.innerHTML = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 6l6 6-6 6"/></svg>';
    summary.appendChild(chev);
    const reduceMotion = _prefersReducedMotion();
    if (isLive && !reduceMotion) {
      summary.setAttribute("data-shimmer", "true");
      labelSpan.setAttribute("data-shimmer", "true");
    }
    summary.appendChild(labelSpan);

    if (ev?.model && typeof summary.setAttribute === "function") summary.setAttribute("title", String(ev.model));
    el.appendChild(summary);

    const body = document.createElement("div");
    body.className = "blk-reason-body";
    if (body.classList && typeof body.classList.add === "function") {
      body.classList.add("blk-reason-body");
    }
    body.textContent = text;
    // Signature is NEVER rendered in body
    el.appendChild(body);

    // User control lock (smoothui L55, L99–101): once toggled by hand, no timer
    // decides for the reader again.
    if (summary && typeof summary.addEventListener === "function") {
      summary.dataset.userToggled = "false";
      summary.addEventListener("click", (ev) => {
        if (summary.dataset.userToggled === "true") {
          ev.stopPropagation();
          return;
        }
        summary.dataset.userToggled = "true";
        summary.setAttribute("aria-expanded", String(!el.open));
        if (el._collapseTimer) { clearTimeout(el._collapseTimer); el._collapseTimer = null; }
      });
    }

    return el;
  }

  function scheduleThinkingAutoCollapse(node, opts) {
    const delay = (opts && opts.delay != null) ? Number(opts.delay) : AUTO_COLLAPSE_DELAY_MS;
    const collapseWhenDone = opts && opts.collapseWhenDone != null ? Boolean(opts.collapseWhenDone) : true;
    const isLive = Boolean(opts && opts.streaming);
    if (!node || !collapseWhenDone || isLive) return null;
    const summary = node.querySelector ? node.querySelector("summary") : null;
    if (summary && summary.dataset && summary.dataset.userToggled === "true") return null;
    if (node._collapseTimer) clearTimeout(node._collapseTimer);
    const timer = setTimeout(() => {
      node._collapseTimer = null;
      node.open = false;
      node.setAttribute("data-state", "closed");
    }, delay);
    node._collapseTimer = timer;
    return timer;
  }

  // Wire scheduleThinkingAutoCollapse on finalization of thinking blocks
  function onThinkingFinalize(node, opts) {
    if (!node) return;
    const collapseTimer = scheduleThinkingAutoCollapse(node, opts);
    // Store reference so it can be cleared if user toggles
    node._collapseTimer = collapseTimer;
    return collapseTimer;
  }

  api.registerRenderer("text", renderTextBlock);
  api.registerRenderer("thinking", renderThinkingBlock);

  // Export renderTextBody on api with painted-token bookkeeping
  api.renderTextBody = renderTextBody;

  Object.assign(api, {
    WORD_TRANSITION_MS,
    WORD_BLUR_PX,
    EASE_OUT,
    AUTO_COLLAPSE_DELAY_MS,
    MS_PER_SECOND,
    SHIMMER_SECONDS,
    formatThinkingLabel,
    renderTextBlock,
    renderThinkingBlock,
    scheduleThinkingAutoCollapse,
    onThinkingFinalize,
  });

  return api;
});
