(function (root, attach) {
  if (typeof module === "object" && module.exports) {
    module.exports = attach;
  } else if (root && root.SubwayBlocks) {
    attach(root.SubwayBlocks);
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function (api) {
  "use strict";

  function applyClasses(el, classes) {
    if (typeof api.applyClasses === "function") {
      return api.applyClasses(el, classes);
    }
    el.className = classes.join(" ");
    if (el.classList && typeof el.classList.add === "function") {
      el.classList.add(...classes);
    }
  }

  function formatTurnDuration(ms) {
    if (ms == null || isNaN(ms)) return "";
    const totalSec = Math.floor(Number(ms) / 1000);
    if (totalSec < 1) return "<1s";
    const minutes = Math.floor(totalSec / 60);
    const seconds = totalSec % 60;
    if (minutes > 0) {
      return `${minutes}m ${seconds}s`;
    }
    return `${seconds}s`;
  }

  function refreshTurnSummary(node) {
    if (!node || typeof node.querySelector !== "function") return;
    const summaryEl = node.querySelector(".blk-turn-summary");
    if (!summaryEl) return;
    if (!Array.isArray(node._summarySteps)) {
      const container = node.querySelector(".blk-turn-steps");
      const children = container && container.children ? Array.from(container.children) : [];
      node._summarySteps = children.map((child) => ({
        block: { type: (child && child.dataset && child.dataset.blockType) || "unknown" },
      }));
    }
    if (typeof api.summarizeTurnSteps === "function") {
      summaryEl.textContent = api.summarizeTurnSteps(node._summarySteps);
    }
  }

  function renderTurnBlock(ev, opts) {
    const block = ev?.block || {};
    const el = document.createElement("section");
    const isLive = block.status === "running" || opts?.streaming === true;
    applyClasses(el, [
      "blk-card",
      "blk-turn",
      "ai-turn",
      "rail-track",
      isLive ? "blk-live" : "blk-settled",
    ]);

    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = "turn";
    if (block.turn_id) el.dataset.turnId = String(block.turn_id);
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);

    if (el.setAttribute) {
      el.setAttribute("role", "group");
      el.setAttribute("aria-label", "AI turn");
    }

    const header = document.createElement("header");
    applyClasses(header, ["blk-turn-header"]);

    const durationEl = document.createElement("span");
    applyClasses(durationEl, ["blk-turn-duration"]);
    if (durationEl.setAttribute) {
      durationEl.setAttribute("role", "status");
      durationEl.setAttribute("aria-live", "polite");
    }

    let durationMs = block.duration_ms;
    const startedAt = block.started_ts ?? block.started_at;
    const endedAt = block.ended_ts ?? block.ended_at;
    if (durationMs == null && startedAt != null && endedAt != null) {
      durationMs = endedAt - startedAt;
    }

    if (isLive) {
      durationEl.textContent = "Working…";
    } else if (durationMs != null) {
      const formatted = formatTurnDuration(durationMs);
      durationEl.textContent = formatted ? `Worked for ${formatted}` : "Done";
    } else {
      durationEl.textContent = "Done";
    }

    header.appendChild(durationEl);

    const summaryEl = document.createElement("span");
    applyClasses(summaryEl, ["blk-turn-summary"]);
    const rawSteps = Array.isArray(block.steps) ? block.steps : [];
    el._summarySteps = rawSteps.slice();
    summaryEl.textContent = typeof api.summarizeTurnSteps === "function"
      ? api.summarizeTurnSteps(rawSteps)
      : "";
    header.appendChild(summaryEl);
    el.appendChild(header);

    if (!isLive && typeof api.renderChangeSummary === "function") {
      const changesEl = api.renderChangeSummary(ev, opts);
      if (changesEl) el.appendChild(changesEl);
    }

    const stepsContainer = document.createElement("div");
    applyClasses(stepsContainer, ["blk-turn-steps"]);

    const stepNodes = [];
    for (let i = 0; i < rawSteps.length; i++) {
      const stepItem = rawSteps[i];
      let stepEl;
      if (stepItem && stepItem.tagName) {
        stepEl = stepItem;
      } else {
        stepEl = api.renderBlock(stepItem, opts);
      }
      stepNodes.push(stepEl);
    }

    const groupedNodes = typeof api.groupToolSteps === "function"
      ? api.groupToolSteps(stepNodes)
      : stepNodes;
    for (let i = 0; i < groupedNodes.length; i++) {
      stepsContainer.appendChild(groupedNodes[i]);
    }

    el.appendChild(stepsContainer);
    return el;
  }

  function renderForkBanner(ev, opts) {
    const block = ev?.block || {};
    const rawType = block.type === "fork_to" ? "fork_to" : "forked_from";
    const peerThread =
      block.peer_thread != null
        ? String(block.peer_thread)
        : block.thread != null
          ? String(block.thread)
          : "";
    const hasSeq = block.at_seq != null && block.at_seq !== "";
    const atSeq = hasSeq ? block.at_seq : null;
    const method =
      block.method != null && String(block.method).trim() !== ""
        ? String(block.method)
        : "";
    const checkpoint =
      block.git_checkpoint != null && String(block.git_checkpoint).trim() !== ""
        ? String(block.git_checkpoint)
        : "";

    const escape =
      typeof api.escapeHtml === "function"
        ? api.escapeHtml
        : (s) =>
            String(s == null ? "" : s)
              .replace(/&/g, "&amp;")
              .replace(/</g, "&lt;")
              .replace(/>/g, "&gt;")
              .replace(/"/g, "&quot;");

    const el = document.createElement("aside");
    applyClasses(el, [
      "blk-card",
      "blk-fork-banner",
      "rail-switch-banner",
      "rail-track",
      "blk-settled",
      rawType === "fork_to" ? "blk-fork-to" : "blk-forked-from",
    ]);

    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = rawType;
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);
    if (peerThread) el.dataset.peerThread = peerThread;
    if (hasSeq) el.dataset.atSeq = String(atSeq);

    if (el.setAttribute) {
      el.setAttribute("role", "region");
      el.setAttribute(
        "aria-label",
        rawType === "fork_to" ? "Forked to branch" : "Forked from branch"
      );
    }

    const jumpBtn = document.createElement("button");
    applyClasses(jumpBtn, ["blk-fork-jump"]);
    if (jumpBtn.setAttribute) {
      jumpBtn.setAttribute("type", "button");
    }

    let labelHtml;
    if (rawType === "fork_to") {
      labelHtml = peerThread
        ? `Forked to <span class="blk-fork-thread">${escape(peerThread)}</span>`
        : "Forked to";
    } else if (peerThread && hasSeq) {
      labelHtml = `Forked from <span class="blk-fork-thread">${escape(peerThread)}</span> @ <span class="blk-fork-seq">#${escape(atSeq)}</span>`;
    } else if (peerThread) {
      labelHtml = `Forked from <span class="blk-fork-thread">${escape(peerThread)}</span>`;
    } else {
      labelHtml = "Forked from";
    }
    jumpBtn.innerHTML = labelHtml;
    el.appendChild(jumpBtn);

    if (method || checkpoint) {
      const metaEl = document.createElement("div");
      applyClasses(metaEl, ["blk-fork-meta"]);

      if (method) {
        const methodEl = document.createElement("span");
        applyClasses(methodEl, ["blk-fork-method"]);
        methodEl.innerHTML = escape(method);
        metaEl.appendChild(methodEl);
      }

      if (checkpoint) {
        const checkpointEl = document.createElement("span");
        applyClasses(checkpointEl, ["blk-fork-checkpoint"]);
        checkpointEl.innerHTML = escape(checkpoint);
        metaEl.appendChild(checkpointEl);
      }

      el.appendChild(metaEl);
    }

    if (typeof el.addEventListener === "function") {
      el.addEventListener("click", () => {
        if (opts && typeof opts.onJumpThread === "function" && peerThread) {
          opts.onJumpThread(peerThread, atSeq);
        }
      });
    }

    return el;
  }

  function renderRevertBanner(ev, opts) {
    const block = ev?.block || {};
    const escape =
      typeof api.escapeHtml === "function"
        ? api.escapeHtml
        : (s) =>
            String(s == null ? "" : s)
              .replace(/&/g, "&amp;")
              .replace(/</g, "&lt;")
              .replace(/>/g, "&gt;")
              .replace(/"/g, "&quot;");

    const count = block.count;
    const hasCount = count != null && count !== "" && !Number.isNaN(Number(count));
    const n = hasCount ? Number(count) : null;
    let label;
    if (n == null) {
      label = "Reverted";
    } else if (n === 1) {
      label = "Reverted 1 message";
    } else {
      label = `Reverted ${n} messages`;
    }

    const el = document.createElement("aside");
    applyClasses(el, ["blk-card", "blk-revert-banner", "rail-buffer-stop", "blk-settled"]);

    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = "revert";
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);

    if (el.setAttribute) {
      el.setAttribute("role", "region");
      el.setAttribute("aria-label", "Revert boundary");
    }

    const labelEl = document.createElement("span");
    applyClasses(labelEl, ["blk-revert-label"]);
    labelEl.innerHTML = escape(label);
    el.appendChild(labelEl);

    if (!block.sent) {
      const undoBtn = document.createElement("button");
      applyClasses(undoBtn, ["blk-revert-undo"]);
      if (undoBtn.setAttribute) undoBtn.setAttribute("type", "button");
      undoBtn.innerHTML = "Undo";
      if (typeof undoBtn.addEventListener === "function") {
        undoBtn.addEventListener("click", (e) => {
          if (e && typeof e.stopPropagation === "function") e.stopPropagation();
          if (opts && typeof opts.onUndoRevert === "function") {
            opts.onUndoRevert(ev);
          }
        });
      }
      el.appendChild(undoBtn);
    }

    if (block.rewind_code === true) {
      const restoreBtn = document.createElement("button");
      applyClasses(restoreBtn, ["blk-revert-restore"]);
      if (restoreBtn.setAttribute) restoreBtn.setAttribute("type", "button");
      restoreBtn.innerHTML = "Restore checkpoint";
      if (typeof restoreBtn.addEventListener === "function") {
        restoreBtn.addEventListener("click", (e) => {
          if (e && typeof e.stopPropagation === "function") e.stopPropagation();
          if (opts && typeof opts.onRestoreCheckpoint === "function") {
            opts.onRestoreCheckpoint(ev);
          }
        });
      }
      el.appendChild(restoreBtn);
    }

    return el;
  }

  /* A compaction boundary: a quiet horizontal rule with a one-line label, no card frame. When the
     provider attached a compaction summary, the rule becomes a collapsible notice holding it. */
  function renderCompactBlock(ev, opts) {
    const block = ev?.block || {};
    const summaryText = String(block.summary || block.text || "").trim();
    const el = document.createElement(summaryText ? "details" : "section");
    applyClasses(el, ["blk-compact", "blk-compact-divider", "blk-settled"]);
    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = "compact";
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);
    if (el.setAttribute) {
      el.setAttribute("role", summaryText ? "group" : "separator");
      el.setAttribute("aria-label", "Compaction boundary");
    }

    const head = summaryText ? document.createElement("summary") : el;
    if (summaryText) {
      applyClasses(head, ["blk-compact-sum"]);
      el.appendChild(head);
    }
    head.setAttribute?.("style",
      "display:flex;align-items:center;gap:10px;margin:12px 0;color:var(--muted);" +
      "font-size:11px;letter-spacing:0.04em;text-transform:uppercase;list-style:none;");

    const rule = (side) => {
      const r = document.createElement("span");
      applyClasses(r, ["blk-compact-rule"]);
      if (side) r.dataset.side = side;
      r.setAttribute?.("aria-hidden", "true");
      r.setAttribute?.("style", "flex:1;height:0;border-top:1px solid var(--hair);");
      return r;
    };
    head.appendChild(rule("start"));

    const label = document.createElement("span");
    applyClasses(label, ["blk-compact-label"]);
    const trigger = block.subtype || block.trigger || block.reason || block.kind || "";
    label.textContent = trigger ? "Context compacted · " + String(trigger) : "Context compacted";
    head.appendChild(label);
    head.appendChild(rule("end"));

    if (summaryText) {
      const body = document.createElement("div");
      applyClasses(body, ["blk-compact-body", "blk-tool-body"]);
      if (typeof opts?.renderMarkdown === "function") body.innerHTML = opts.renderMarkdown(summaryText);
      else body.textContent = summaryText;
      el.appendChild(body);
      el.open = false;
    }
    return el;
  }

  /* A provider's continuation summary: collapsed by default, body readable when opened. */
  function renderSummaryBlock(ev, opts) {
    const block = ev?.block || {};
    const text = String(block.text || block.summary || block.content || block.message || "");
    const el = document.createElement("details");
    applyClasses(el, ["blk-card", "blk-summary", "rail-track", "blk-settled"]);
    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = "summary";
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);

    const summary = document.createElement("summary");
    applyClasses(summary, ["blk-tool-summary"]);
    const nameEl = document.createElement("span");
    applyClasses(nameEl, ["blk-tool-name"]);
    nameEl.textContent = String(block.title || "Summary");
    summary.appendChild(nameEl);
    if (text) {
      const descEl = document.createElement("span");
      applyClasses(descEl, ["blk-tool-desc"]);
      descEl.textContent = text.replace(/\s+/g, " ").trim().slice(0, 120);
      summary.appendChild(descEl);
    }
    el.appendChild(summary);

    if (text) {
      const body = document.createElement("div");
      applyClasses(body, ["blk-tool-body", "blk-summary-body"]);
      if (typeof opts?.renderMarkdown === "function") body.innerHTML = opts.renderMarkdown(text);
      else body.textContent = text;
      el.appendChild(body);
    }
    el.open = false;
    return el;
  }

  /* A spawned child thread: id, title and status at a glance. */
  function renderChildThreadBlock(ev) {
    const block = ev?.block || {};
    const threadId = String(block.thread_id || block.thread || block.id || "");
    const title = String(block.title || block.name || block.role || "Child thread");
    const status = String(block.status || "").toLowerCase();
    const el = document.createElement("section");
    applyClasses(el, ["blk-card", "blk-thread-spawn", "blk-child-thread", "rail-track", "blk-settled"]);
    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = "child_thread";
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);
    if (threadId) el.dataset.threadId = threadId;

    const header = document.createElement("div");
    applyClasses(header, ["blk-worker-header", "blk-thread-spawn-header"]);

    const pill = document.createElement("span");
    applyClasses(pill, ["blk-pill-badge"]);
    pill.textContent = "thread";
    header.appendChild(pill);

    const titleEl = document.createElement("span");
    applyClasses(titleEl, ["blk-pill-title"]);
    titleEl.textContent = title;
    header.appendChild(titleEl);

    if (threadId) {
      const idEl = document.createElement("code");
      applyClasses(idEl, ["blk-thread-id"]);
      idEl.textContent = threadId;
      idEl.title = threadId;
      header.appendChild(idEl);
    }

    if (status) {
      const chip = document.createElement("span");
      const tone = /^(error|failed|fail|cancelled|stopped)$/.test(status) ? "err"
        : /^(done|complete|completed|success|closed)$/.test(status) ? "ok"
          : /^(running|live|active|working)$/.test(status) ? "live" : "warn";
      applyClasses(chip, ["blk-status-chip", "blk-status-" + tone]);
      chip.textContent = status.replace(/[_-]+/g, " ");
      header.appendChild(chip);
    }
    el.appendChild(header);

    const bodyText = String(block.prompt || block.task || block.text || "");
    if (bodyText) {
      const body = document.createElement("div");
      applyClasses(body, ["blk-pill-body"]);
      body.textContent = bodyText;
      el.appendChild(body);
    }
    return el;
  }

  api.registerRenderer("turn", renderTurnBlock);
  api.registerRenderer("fork_to", renderForkBanner);
  api.registerRenderer("forked_from", renderForkBanner);
  api.registerRenderer("revert", renderRevertBanner);

  Object.assign(api, {
    formatTurnDuration,
    refreshTurnSummary,
    renderTurnBlock,
    renderForkBanner,
    renderRevertBanner,
  });

  return api;
});
