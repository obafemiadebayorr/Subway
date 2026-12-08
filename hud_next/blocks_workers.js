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

  function applyClasses(el, classes) {
    if (typeof api?.applyClasses === "function") {
      return api.applyClasses(el, classes);
    }
    if (el.classList && typeof el.classList.add === "function") {
      el.classList.add(...classes);
    } else {
      el.className = [el.className, ...classes].filter(Boolean).join(" ");
    }
  }

  function setStandardAttrs(el, ev, rawType, label) {
    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = String(rawType);
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);
    if (el.setAttribute) {
      el.setAttribute("role", "region");
      if (label) el.setAttribute("aria-label", label);
    }
  }

  function makeButton(text, className, onClick) {
    const btn = document.createElement("button");
    applyClasses(btn, [className]);
    if (btn.setAttribute) btn.setAttribute("type", "button");
    btn.innerHTML = escapeHtml(text);
    if (typeof onClick === "function" && typeof btn.addEventListener === "function") {
      btn.addEventListener("click", (e) => {
        if (e && typeof e.stopPropagation === "function") e.stopPropagation();
        onClick(e);
      });
    }
    return btn;
  }

  function signalClass(status) {
    if (status === "ok" || status === "done" || status === "complete" || status === "completed" || status === "passed") return "blk-signal-ok";
    if (status === "warn" || status === "warning" || status === "approval" || status === "blocked") return "blk-signal-warn";
    if (status === "err" || status === "error" || status === "failed" || status === "stopped" || status === "cancelled") return "blk-signal-err";
    if (status === "running" || status === "launching" || status === "live") return "blk-signal-ok";
    return "blk-signal-warn";
  }

  // 6.1b: worker
  function renderWorkerBlock(ev, opts) {
    const block = ev?.block || {};
    const status = block.status || "pending";
    const entityId = block.entity_id || block.id || "";
    const isLive = status === "running" || status === "launching" || status === "approval";
    const role = block.role || "worker";

    const el = document.createElement("article");
    applyClasses(el, [
      "blk-card",
      "blk-worker",
      "ai-tool-call",
      "rail-track",
      isLive ? "blk-live" : "blk-settled",
    ]);
    if (isLive) applyClasses(el, ["blk-departure"]);

    setStandardAttrs(el, ev, "worker", `Worker ${entityId || role}`);
    if (entityId) el.dataset.entityId = String(entityId);

    const provider = block.provider || "";
    const model = block.model || "";
    const tokens = block.tokens != null ? Number(block.tokens) : null;
    const elapsedS = block.elapsed_s != null ? Number(block.elapsed_s) : null;
    const branch = block.branch || "";
    const stepSummary = block.step_summary || "";
    const report = block.report || "";
    const reason = block.reason || "";

    const header = document.createElement("header");
    applyClasses(header, ["blk-worker-header"]);

    const dot = document.createElement("span");
    applyClasses(dot, ["blk-status-dot", `blk-status-${status}`, signalClass(status)]);
    dot.dataset.status = status;
    if (dot.setAttribute) dot.setAttribute("title", status);
    header.appendChild(dot);

    const roleEl = document.createElement("span");
    applyClasses(roleEl, ["blk-worker-role"]);
    roleEl.innerHTML = escapeHtml(role);
    header.appendChild(roleEl);

    const badge = document.createElement("span");
    applyClasses(badge, ["blk-status-badge", `blk-status-${status}`, signalClass(status)]);
    badge.innerHTML = escapeHtml(status);
    header.appendChild(badge);

    if (provider || model) {
      const plate = document.createElement("span");
      applyClasses(plate, ["blk-worker-plate", "blk-enamel"]);
      const plateText = provider && model ? `${provider}/${model}` : provider || model;
      plate.innerHTML = escapeHtml(plateText);
      header.appendChild(plate);
    }

    el.appendChild(header);

    const meta = document.createElement("div");
    applyClasses(meta, ["blk-worker-meta"]);

    if (tokens != null || elapsedS != null) {
      const metrics = document.createElement("span");
      applyClasses(metrics, ["blk-worker-metrics"]);
      const parts = [];
      if (tokens != null && !Number.isNaN(tokens)) parts.push(`${tokens} tokens`);
      if (elapsedS != null && !Number.isNaN(elapsedS)) parts.push(`${elapsedS}s`);
      metrics.innerHTML = escapeHtml(parts.join(" · "));
      meta.appendChild(metrics);
    }

    if (branch) {
      const branchEl = document.createElement("span");
      applyClasses(branchEl, ["blk-worker-branch"]);
      branchEl.innerHTML = escapeHtml(branch);
      meta.appendChild(branchEl);
    }
    el.appendChild(meta);

    if (stepSummary || report || reason) {
      const body = document.createElement("div");
      applyClasses(body, ["blk-worker-body"]);
      if (stepSummary) {
        const stepEl = document.createElement("div");
        applyClasses(stepEl, ["blk-worker-step"]);
        stepEl.innerHTML = escapeHtml(stepSummary);
        body.appendChild(stepEl);
      }
      if (report) {
        const repEl = document.createElement("div");
        applyClasses(repEl, ["blk-worker-report"]);
        repEl.innerHTML = escapeHtml(report);
        body.appendChild(repEl);
      } else if (reason) {
        const reasonEl = document.createElement("div");
        applyClasses(reasonEl, ["blk-worker-reason"]);
        reasonEl.innerHTML = escapeHtml(reason);
        body.appendChild(reasonEl);
      }
      el.appendChild(body);
    }

    // Optional Action buttons when callbacks in opts exist
    const hasApprove = status === "approval" && typeof opts?.onApproveWorker === "function";
    const hasStop = (status === "running" || status === "launching" || status === "approval") && typeof opts?.onStopWorker === "function";
    const hasOpen = typeof opts?.onOpenWorker === "function";

    if (hasApprove || hasStop || hasOpen) {
      const actions = document.createElement("div");
      applyClasses(actions, ["blk-worker-actions"]);
      if (hasApprove) {
        actions.appendChild(makeButton("Approve", "blk-worker-btn-approve", () => {
          opts.onApproveWorker(entityId, block.approval_code);
        }));
      }
      if (hasStop) {
        actions.appendChild(makeButton("Stop", "blk-worker-btn-stop", () => {
          opts.onStopWorker(entityId);
        }));
      }
      if (hasOpen) {
        actions.appendChild(makeButton("Open", "blk-worker-btn-open", () => {
          opts.onOpenWorker(entityId);
        }));
      }
      el.appendChild(actions);
    }

    return el;
  }

  // 6.2b: thread_spawn & child_thread (unified across all providers)
  function renderThreadSpawnBlock(ev, opts) {
    const block = ev?.block || {};
    const entityId = block.entity_id || block.thread_id || block.thread || block.id || "";
    const kind = block.kind || "child";
    const name = block.name || block.title || block.role || "";
    const goal = block.goal || block.summary || block.prompt || "";
    const provider = block.provider || "";
    const model = block.model || "";
    const status = block.status || "spawned";

    const isLive = status === "running" || status === "launching";
    const el = document.createElement("article");
    applyClasses(el, [
      "blk-card",
      "blk-thread-spawn",
      "ai-connect",
      "rail-track",
      isLive ? "blk-live" : "blk-settled",
    ]);
    if (isLive) applyClasses(el, ["blk-departure"]);
    setStandardAttrs(el, ev, "thread_spawn", `Thread spawn ${name || entityId}`);
    if (entityId) el.dataset.entityId = String(entityId);

    const header = document.createElement("header");
    applyClasses(header, ["blk-thread-spawn-header"]);

    const kindBadge = document.createElement("span");
    applyClasses(kindBadge, ["blk-kind-badge", `blk-kind-${kind}`]);
    kindBadge.innerHTML = escapeHtml(kind);
    header.appendChild(kindBadge);

    if (name) {
      const nameEl = document.createElement("span");
      applyClasses(nameEl, ["blk-thread-spawn-name"]);
      nameEl.innerHTML = escapeHtml(name);
      header.appendChild(nameEl);
    }

    if (status) {
      const statusEl = document.createElement("span");
      applyClasses(statusEl, ["blk-status-badge", `blk-status-${status}`]);
      statusEl.innerHTML = escapeHtml(status);
      header.appendChild(statusEl);
    }

    if (provider || model) {
      const plate = document.createElement("span");
      applyClasses(plate, ["blk-thread-plate"]);
      const plateText = provider && model ? `${provider}/${model}` : provider || model;
      plate.innerHTML = escapeHtml(plateText);
      header.appendChild(plate);
    }

    el.appendChild(header);

    if (goal) {
      const goalEl = document.createElement("div");
      applyClasses(goalEl, ["blk-thread-spawn-goal"]);
      goalEl.innerHTML = escapeHtml(goal);
      el.appendChild(goalEl);
    }

    const footer = document.createElement("footer");
    applyClasses(footer, ["blk-thread-spawn-footer"]);
    footer.appendChild(makeButton("Open thread", "blk-thread-open", () => {
      if (typeof opts?.onOpenThread === "function") {
        opts.onOpenThread(entityId);
      }
    }));
    el.appendChild(footer);

    return el;
  }

  // 6.3b: delegation
  function renderDelegationBlock(ev, opts) {
    const block = ev?.block || {};
    const entityId = block.entity_id || "";
    const shape = block.shape || "delegation";
    const topology = block.topology || "";
    const members = Array.isArray(block.members) ? block.members : [];
    const links = Array.isArray(block.links) ? block.links : [];

    const isLive = block.status && (block.status === "running" || block.status === "launching");
    const el = document.createElement("article");
    applyClasses(el, [
      "blk-card",
      "blk-delegation",
      "ai-connect",
      "rail-track",
      isLive ? "blk-live" : "blk-settled",
    ]);
    if (isLive) applyClasses(el, ["blk-departure"]);
    setStandardAttrs(el, ev, "delegation", `Delegation ${shape}`);
    if (entityId) el.dataset.entityId = String(entityId);

    const header = document.createElement("header");
    applyClasses(header, ["blk-delegation-header"]);

    const shapeBadge = document.createElement("span");
    applyClasses(shapeBadge, ["blk-shape-badge"]);
    shapeBadge.innerHTML = escapeHtml(shape);
    header.appendChild(shapeBadge);

    if (topology) {
      const topoBadge = document.createElement("span");
      applyClasses(topoBadge, ["blk-topology-badge"]);
      topoBadge.innerHTML = escapeHtml(topology);
      header.appendChild(topoBadge);
    }

    const linksBadge = document.createElement("span");
    applyClasses(linksBadge, ["blk-links-count"]);
    linksBadge.innerHTML = escapeHtml(`${links.length} links`);
    header.appendChild(linksBadge);

    el.appendChild(header);

    if (members.length > 0) {
      const memberContainer = document.createElement("div");
      applyClasses(memberContainer, ["blk-delegation-members"]);
      for (const m of members) {
        const chip = document.createElement("div");
        applyClasses(chip, ["blk-member-chip"]);
        const mId = m?.id || "";
        const mRole = m?.role || "";
        const mStatus = m?.status || "";
        let chipHtml = `<span class="blk-member-id">${escapeHtml(mId)}</span>`;
        if (mRole) chipHtml += ` <span class="blk-member-role">${escapeHtml(mRole)}</span>`;
        if (mStatus) chipHtml += ` <span class="blk-member-status blk-status-${escapeHtml(mStatus)}">${escapeHtml(mStatus)}</span>`;
        chip.innerHTML = chipHtml;
        memberContainer.appendChild(chip);
      }
      el.appendChild(memberContainer);
    }

    return el;
  }

  // 6.13b: routing
  function renderRoutingBlock(ev, opts) {
    const block = ev?.block || {};
    const chosenProvider = block.chosen_provider || "";
    const chosenModel = block.chosen_model || "";
    const reason = block.reason || "";
    const complexity = block.complexity;
    const quotaLeft = block.quota_left_pct;

    const isLive = block.status && (block.status === "running" || block.status === "launching");
    const el = document.createElement("article");
    applyClasses(el, [
      "blk-card",
      "blk-routing",
      "ai-routing",
      "rail-track",
      isLive ? "blk-live" : "blk-settled",
    ]);
    if (isLive) applyClasses(el, ["blk-departure"]);
    setStandardAttrs(el, ev, "routing", "Routing decision");

    const header = document.createElement("header");
    applyClasses(header, ["blk-routing-header"]);

    const dispatchBadge = document.createElement("span");
    applyClasses(dispatchBadge, ["blk-routing-dispatch"]);
    const pair = chosenProvider && chosenModel ? `${chosenProvider}/${chosenModel}` : chosenProvider || chosenModel || "routed";
    dispatchBadge.innerHTML = escapeHtml(pair);
    header.appendChild(dispatchBadge);

    if (reason) {
      const reasonChip = document.createElement("span");
      applyClasses(reasonChip, ["blk-routing-reason"]);
      reasonChip.innerHTML = escapeHtml(reason);
      header.appendChild(reasonChip);
    }
    el.appendChild(header);

    const meta = document.createElement("div");
    applyClasses(meta, ["blk-routing-meta"]);

    if (complexity != null) {
      const compEl = document.createElement("span");
      applyClasses(compEl, ["blk-routing-complexity"]);
      let compText = "";
      if (typeof complexity === "object") {
        const parts = [];
        if (complexity.tier) parts.push(complexity.tier);
        if (complexity.effort) parts.push(complexity.effort);
        compText = parts.join(" · ") || JSON.stringify(complexity);
      } else {
        compText = String(complexity);
      }
      compEl.innerHTML = escapeHtml(`Complexity: ${compText}`);
      meta.appendChild(compEl);
    }

    if (quotaLeft != null && quotaLeft !== "") {
      const quotaEl = document.createElement("span");
      applyClasses(quotaEl, ["blk-routing-quota"]);
      const num = Number(quotaLeft);
      const formatted = !Number.isNaN(num) ? `${Math.round(num * 10) / 10}%` : String(quotaLeft);
      quotaEl.innerHTML = escapeHtml(`Quota: ${formatted}`);
      meta.appendChild(quotaEl);
    }

    if (meta.childNodes.length > 0 || meta.children?.length > 0) {
      el.appendChild(meta);
    }

    return el;
  }

  // 6.18b: iteration
  function renderIterationBlock(ev, opts) {
    const block = ev?.block || {};
    const entityId = block.entity_id || "";
    const roundNum = block.round ?? block.round_num ?? 1;
    const maxRounds = block.max_rounds ?? 1;
    const scorePct = block.score_pct != null ? Number(block.score_pct) : null;
    const thresholdPct = block.threshold_pct != null ? Number(block.threshold_pct) : null;
    const status = block.status || "running";
    const isRunning = status === "running";

    const el = document.createElement("article");
    applyClasses(el, [
      "blk-card",
      "blk-iteration",
      "ai-iteration",
      "rail-track",
      isRunning ? "blk-live" : "blk-settled",
    ]);
    setStandardAttrs(el, ev, "iteration", `Iteration ${roundNum}/${maxRounds}`);
    if (entityId) el.dataset.entityId = String(entityId);

    const header = document.createElement("header");
    applyClasses(header, ["blk-iteration-header"]);

    const roundEl = document.createElement("span");
    applyClasses(roundEl, ["blk-iteration-round"]);
    roundEl.innerHTML = escapeHtml(`Round ${roundNum}/${maxRounds}`);
    header.appendChild(roundEl);

    const statusChip = document.createElement("span");
    applyClasses(statusChip, ["blk-status-chip", `blk-status-${status}`]);
    statusChip.innerHTML = escapeHtml(status);
    header.appendChild(statusChip);

    el.appendChild(header);

    if (scorePct != null || thresholdPct != null) {
      const scoreBar = document.createElement("div");
      applyClasses(scoreBar, ["blk-iteration-score-bar"]);
      const scoreValid = scorePct != null && !Number.isNaN(scorePct);
      const threshValid = thresholdPct != null && !Number.isNaN(thresholdPct);
      let barText = "";
      if (scoreValid && threshValid) {
        barText = `Score: ${scorePct}% / Target: ${thresholdPct}%`;
      } else if (scoreValid) {
        barText = `Score: ${scorePct}%`;
      } else {
        barText = `Target: ${thresholdPct}%`;
      }
      scoreBar.innerHTML = escapeHtml(barText);
      el.appendChild(scoreBar);
    }

    if (isRunning && typeof opts?.onStopIteration === "function") {
      const actions = document.createElement("div");
      applyClasses(actions, ["blk-iteration-actions"]);
      actions.appendChild(makeButton("Stop", "blk-iteration-btn-stop", () => {
        opts.onStopIteration(entityId);
      }));
      el.appendChild(actions);
    }

    return el;
  }

  // 6.24b: report
  function renderReportBlock(ev, opts) {
    const block = ev?.block || {};
    const entityId = block.entity_id || "";
    const kind = block.kind || "report";
    const workerIds = Array.isArray(block.worker_ids) ? block.worker_ids : [];
    const summary = block.summary || "";
    const filesChanged = Array.isArray(block.files_changed) ? block.files_changed : [];
    const testsPassed = block.tests_passed;

    const isLive = block.status && (block.status === "running" || block.status === "launching");
    const el = document.createElement("details");
    applyClasses(el, [
      "blk-card",
      "blk-report",
      "ai-report",
      "rail-track",
      isLive ? "blk-live" : "blk-settled",
    ]);
    if (isLive) applyClasses(el, ["blk-departure"]);
    setStandardAttrs(el, ev, "report", `Report ${kind}`);
    if (entityId) el.dataset.entityId = String(entityId);

    const summaryEl = document.createElement("summary");
    applyClasses(summaryEl, ["blk-report-summary-header"]);

    const kindEl = document.createElement("span");
    applyClasses(kindEl, ["blk-report-kind"]);
    kindEl.innerHTML = escapeHtml(kind);
    summaryEl.appendChild(kindEl);

    if (testsPassed != null) {
      const testBadge = document.createElement("span");
      const passed = Boolean(testsPassed);
      applyClasses(testBadge, ["blk-report-tests", passed ? "blk-tests-pass" : "blk-tests-fail"]);
      testBadge.innerHTML = escapeHtml(passed ? "Tests Passed" : "Tests Failed");
      summaryEl.appendChild(testBadge);
    }

    el.appendChild(summaryEl);

    const body = document.createElement("div");
    applyClasses(body, ["blk-report-body"]);

    if (workerIds.length > 0) {
      const workersWrap = document.createElement("div");
      applyClasses(workersWrap, ["blk-report-workers"]);
      for (const wid of workerIds) {
        const chip = document.createElement("span");
        applyClasses(chip, ["blk-worker-chip"]);
        chip.innerHTML = escapeHtml(wid);
        workersWrap.appendChild(chip);
      }
      body.appendChild(workersWrap);
    }

    if (summary) {
      const sumText = document.createElement("p");
      applyClasses(sumText, ["blk-report-text"]);
      sumText.innerHTML = escapeHtml(summary);
      body.appendChild(sumText);
    }

    if (filesChanged.length > 0) {
      const filesList = document.createElement("ul");
      applyClasses(filesList, ["blk-report-files"]);
      for (const file of filesChanged) {
        const li = document.createElement("li");
        li.innerHTML = escapeHtml(file);
        filesList.appendChild(li);
      }
      body.appendChild(filesList);
    }

    el.appendChild(body);
    return el;
  }

  api.registerRenderer("worker", renderWorkerBlock);
  api.registerRenderer("thread_spawn", renderThreadSpawnBlock);
  api.registerRenderer("child_thread", renderThreadSpawnBlock);
  api.registerRenderer("delegation", renderDelegationBlock);
  api.registerRenderer("routing", renderRoutingBlock);
  api.registerRenderer("iteration", renderIterationBlock);
  api.registerRenderer("report", renderReportBlock);

  Object.assign(api, {
    renderWorkerBlock,
    renderThreadSpawnBlock,
    renderDelegationBlock,
    renderRoutingBlock,
    renderIterationBlock,
    renderReportBlock,
  });

  return api;
});
