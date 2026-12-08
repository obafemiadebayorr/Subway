(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
    const attachText = require("./blocks_text.js");
    const attachTools = require("./blocks_tools.js");
    const attachDiff = require("./blocks_diff.js");
    const attachCards = require("./blocks_cards.js");
    const attachSemantic = require("./blocks_semantic.js");
    if (typeof attachText === "function") attachText(api);
    if (typeof attachTools === "function") attachTools(api);
    if (typeof attachDiff === "function") attachDiff(api);
    if (typeof attachCards === "function") attachCards(api);
    if (typeof attachSemantic === "function") attachSemantic(api);
    try { root.SubwayLiveTool = require("./live_tool.js"); } catch (_) { /* optional */ }
    try { require("./generic_block.js"); } catch (_) { /* optional */ }
  } else {
    root.SubwayBlocks = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const renderers = Object.create(null);

  function escapeHtml(s) {
    if (s == null) return "";
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function registerRenderer(type, fn) {
    if (type && typeof fn === "function") {
      renderers[type] = fn;
    }
  }

  // renderFallback: HUD-internal card for unknown/future block types (no UI source).
  // Same shape as a tool row: dot + type label + one-line preview, then a collapsed
  // Details section with the scalar fields and the escaped raw JSON. Never throws.
  const FALLBACK_PREVIEW_KEYS = ["text", "message", "summary", "title", "content", "status", "name"];
  function fallbackPreview(block) {
    for (const k of FALLBACK_PREVIEW_KEYS) {
      const v = block[k];
      if (typeof v === "string" && v.trim()) {
        const one = v.replace(/\s+/g, " ").trim();
        return { key: k, text: one.length > 140 ? one.slice(0, 139) + "\u2026" : one };
      }
    }
    return { key: "", text: "" };
  }
  function renderFallback(ev) {
    const block = (ev && ev.block && typeof ev.block === "object") ? ev.block : {};
    const rawType = block.type || "unknown";
    const el = document.createElement("article");
    if (el.classList && typeof el.classList.add === "function") {
      el.classList.add("blk-card", "blk-fallback", "rail-track", "blk-settled");
    } else {
      el.className = "blk-card blk-fallback rail-track blk-settled";
    }
    if (ev?.id) el.dataset.eventId = String(ev.id);
    el.dataset.blockType = String(rawType);
    if (ev?.seq != null) el.dataset.seq = String(ev.seq);
    const preview = fallbackPreview(block);
    const fields = Object.keys(block)
      .filter((k) => k !== "type" && k !== preview.key)
      .filter((k) => ["string", "number", "boolean"].includes(typeof block[k]))
      .slice(0, 8)
      .map((k) => {
        const v = String(block[k]);
        const short = v.length > 200 ? v.slice(0, 199) + "\u2026" : v;
        return `<dt>${escapeHtml(k)}</dt><dd>${escapeHtml(short)}</dd>`;
      }).join("");
    let json = "";
    try { json = JSON.stringify(block, null, 2); } catch (_) { json = String(block); }
    el.innerHTML =
      `<div class="blk-fallback-head"><span class="blk-status-dot blk-fallback-dot" aria-hidden="true"></span>` +
      `<span class="blk-unknown-type">${escapeHtml(rawType)} event</span>` +
      (preview.text ? `<span class="blk-fallback-preview" title="${escapeHtml(preview.text)}">${escapeHtml(preview.text)}</span>` : "") +
      `</div>` +
      `<details class="blk-raw-details"><summary>Details</summary>` +
      (fields ? `<dl class="blk-fallback-fields">${fields}</dl>` : "") +
      `<div class="blk-raw-wrap"><pre class="blk-raw">${escapeHtml(json)}</pre>` +
      `<button type="button" class="blk-raw-copy" aria-label="Copy raw JSON">Copy</button></div></details>`;
    const copy = typeof el.querySelector === "function" ? el.querySelector(".blk-raw-copy") : null;
    if (copy && typeof copy.addEventListener === "function") {
      copy.addEventListener("click", (e) => {
        if (e && e.preventDefault) e.preventDefault();
        const done = () => { copy.textContent = "Copied"; setTimeout(() => { copy.textContent = "Copy"; }, 1600); };
        try { navigator.clipboard.writeText(json).then(done, () => {}); } catch (_) {}
      });
    }
    return el;
  }

  function renderBlock(ev, opts) {
    // Live streaming tool-call hook: partial `tool_call` events render via SubwayLiveTool.
    const streaming = ev && (ev.streaming === true || ev.partial === true);
    const toolType = (ev && (ev.type === "tool_call" || (ev.block && ev.block.type === "tool_call")));
    const _g = typeof window !== "undefined" ? window : globalThis;
    const LT = _g.SubwayLiveTool;
    if (streaming && toolType && LT && typeof LT.renderPartialTool === "function" && typeof document !== "undefined") {
      try { return LT.renderPartialTool(document, ev); } catch (_) { /* fall through */ }
    }
    const type = ev?.block?.type || (ev?.type === "tool_call" ? "tool_call" : undefined);
    const renderer = renderers[type];
    if (typeof renderer === "function") {
      return renderer(ev, opts);
    }
    // Unified self-styling fallback: window.SubwayGenericBlock renders canonical
    // question/tasks/plan + `unknown` + any unrecognized future block type.
    const GB = _g.SubwayGenericBlock;
    const block = (ev && ev.block && typeof ev.block === "object") ? ev.block : (ev && typeof ev === "object" ? ev : {});
    if (GB && typeof GB.render === "function" && typeof GB.canRender === "function" && block.type) {
      let ok = false;
      try { ok = GB.canRender(block); } catch (_) { ok = false; }
      if (ok) {
        try {
          const doc = typeof document !== "undefined" ? document : undefined;
          const node = GB.render(doc, block, opts);
          if (node) return node;
        } catch (_) { /* fall through to legacy fallback */ }
      }
    }
    return renderFallback(ev);
  }

  // Register generic-block fallback renderers (SubwayGenericBlock at call time).
  registerRenderer("unknown", genericBlockRender);
  registerRenderer("tasks", genericBlockRender);
  registerRenderer("plan", genericBlockRender);
  registerRenderer("thread_digest", genericBlockRender);

  // patchBlock: Intentionally HUD-internal streaming delta dispatcher (no §4.1 UI source).
  // Applies incremental SSE patches (tool_args, tool_result, append_step,
  // thinking_delta, delta_text, final) to live block DOM nodes.
  function patchBlock(node, patch) {
    if (!node || !patch) return;
    if (patch.op === "tool_args") {
      const argsEl = node.querySelector ? node.querySelector(".blk-tool-args") : null;
      if (argsEl) {
        const formatArgs = typeof api.formatToolArgs === "function"
          ? api.formatToolArgs
          : (v) => (v == null ? "" : String(v));
        const nextText =
          patch.delta != null
            ? (argsEl.textContent || "") + String(patch.delta)
            : formatArgs(patch.args ?? patch.text);
        argsEl.textContent = nextText;
        argsEl.innerHTML = escapeHtml(nextText);
      }
      if (patch.seq != null) node.dataset.seq = String(patch.seq);
      return;
    }
    if (patch.op === "tool_result") {
      if (typeof api.pairToolResult === "function") {
        api.pairToolResult(node, patch.result || patch);
      }
      if (patch.seq != null) node.dataset.seq = String(patch.seq);
      return;
    }

    const isTurn =
      (node.classList && typeof node.classList.contains === "function" && node.classList.contains("blk-turn")) ||
      (node.className && typeof node.className === "string" && node.className.includes("blk-turn"));

    if (isTurn) {
      if (patch.op === "append_step" && patch.step) {
        const stepsContainer = node.querySelector ? node.querySelector(".blk-turn-steps") : null;
        if (stepsContainer) {
          const rendered = renderBlock(patch.step);
          stepsContainer.appendChild(rendered);
        }
        if (!Array.isArray(node._summarySteps)) node._summarySteps = [];
        node._summarySteps.push(patch.step);
        if (typeof api.refreshTurnSummary === "function") {
          api.refreshTurnSummary(node);
        }
      }

      if (patch.seq != null) {
        node.dataset.seq = String(patch.seq);
      }

      if (patch.final) {
        if (node.classList && typeof node.classList.replace === "function") {
          node.classList.replace("blk-live", "blk-settled");
        } else if (node.classList) {
          node.classList.remove("blk-live");
          node.classList.add("blk-settled");
        }
        if (node.className && typeof node.className === "string") {
          node.className = node.className.replace(/\bblk-live\b/g, "blk-settled");
        }

        const durationEl = node.querySelector ? node.querySelector(".blk-turn-duration") : null;
        if (durationEl) {
          const duration =
            patch.duration_ms != null && typeof api.formatTurnDuration === "function"
              ? api.formatTurnDuration(patch.duration_ms)
              : null;
          durationEl.textContent = duration ? `Worked for ${duration}` : "Done";
        }
      }
      return;
    }
    const isReason =
      (node.classList && typeof node.classList.contains === "function" && node.classList.contains("blk-reason")) ||
      (node.className && typeof node.className === "string" && node.className.includes("blk-reason"));

    if (isReason) {
      const body = node.querySelector ? node.querySelector(".blk-reason-body") : null;
      if (patch.op === "thinking_delta" && patch.delta != null) {
        if (body) {
          body.textContent = (body.textContent || "") + String(patch.delta);
        }
      } else if (patch.text != null) {
        if (body) {
          body.textContent = String(patch.text);
        }
      }

      if (patch.seq != null) {
        node.dataset.seq = String(patch.seq);
      }

      if (patch.final) {
        node.open = false;
        node.setAttribute("data-state", "closed");
        // Self-timing fallback: use the live start recorded at render time when
        // the inbound record has no duration_ms (both reasoning sources).
        let durationMs = patch.duration_ms;
        if (durationMs == null && node._reasoningStartedAt != null) {
          durationMs = Date.now() - node._reasoningStartedAt;
        }
        if (durationMs != null && node.dataset && node._reasoningStartedAt != null) {
          node.dataset.durationMs = String(Number(durationMs));
        }
        const label =
          typeof api.formatThinkingLabel === "function"
            ? api.formatThinkingLabel(patch.kind || "text", durationMs, false)
            : "Thought";
        const summary = node.querySelector ? node.querySelector("summary") : null;
        const labelSpan = node.querySelector ? node.querySelector(".blk-reason-label") : null;
        if (labelSpan) {
          labelSpan.textContent = label;
        } else if (summary) {
          summary.textContent = label;
        }
        // Shimmer belongs only to the running trace; settle it to plain text.
        const unshimmer = (el) => {
          if (!el) return;
          if (typeof el.removeAttribute === "function") el.removeAttribute("data-shimmer");
          if (el.dataset) delete el.dataset.shimmer;
        };
        unshimmer(summary);
        unshimmer(labelSpan);
        if (summary) summary.setAttribute("aria-expanded", "false");
        if (node.classList && typeof node.classList.replace === "function") {
          node.classList.replace("blk-live", "blk-settled");
        } else if (node.classList) {
          node.classList.remove("blk-live");
          node.classList.add("blk-settled");
        }
        if (node.className && typeof node.className === "string") {
          node.className = node.className.replace(/\bblk-live\b/g, "blk-settled");
        }
        if (node.dataset) node.dataset.streaming = "false";
        // Wire the source's collapse-when-done behavior; a hand-toggled summary
        // is protected by scheduleThinkingAutoCollapse's user-control lock.
        if (typeof api.onThinkingFinalize === "function") {
          api.onThinkingFinalize(node, { streaming: false, collapseWhenDone: true, delay: api.AUTO_COLLAPSE_DELAY_MS });
        }
      }
      return;
    }

    const body = node.querySelector ? node.querySelector(".blk-text-body") : null;

    if (patch.op === "delta_text" && patch.delta != null && api.renderTextBody) {
      if (body) {
        api.renderTextBody(body, (body._rawText != null ? body._rawText : (body.textContent || "")) + String(patch.delta), {
          streaming: !patch.final,
          citations: patch.citations,
        });
      }
    } else if (patch.text != null && api.renderTextBody) {
      if (body) {
        api.renderTextBody(body, String(patch.text), {
          streaming: !patch.final,
          citations: patch.citations,
        });
      }
    } else if (patch.op === "delta_text" && patch.delta != null) {
      if (body) {
        body.textContent = (body.textContent || "") + String(patch.delta);
      }
    } else if (patch.text != null) {
      if (body) {
        body.textContent = String(patch.text);
      }
    }

    if (patch.seq != null) {
      node.dataset.seq = String(patch.seq);
    }

    if (patch.final) {
      if (node.classList && typeof node.classList.replace === "function") {
        node.classList.replace("blk-live", "blk-settled");
      } else if (node.classList) {
        node.classList.remove("blk-live");
        node.classList.add("blk-settled");
      }
      if (node.className && typeof node.className === "string") {
        node.className = node.className.replace(/\bblk-live\b/g, "blk-settled");
      }
      if (node.dataset) node.dataset.streaming = "false";
    }
  }

  // groupEventsByTurn: bundles consecutive manifest events that share a non-empty
  // ev.turn (and whose block is not itself a turn) into turn groups. Everything
  // else stays as a standalone single-event group. Grouping only runs across
  // consecutive events: the same turn resuming later starts a new group.
  function groupEventsByTurn(events) {
    const list = Array.isArray(events) ? events : [];
    const groups = [];
    let current = null;

    function flush() {
      if (current) {
        groups.push(current.events);
        current = null;
      }
    }

    for (let i = 0; i < list.length; i++) {
      const ev = list[i];
      const block = ev && ev.block ? ev.block : {};
      const turn = ev && ev.turn ? ev.turn : "";
      const isTurnBlock = block.type === "turn";
      if (turn && !isTurnBlock) {
        if (current && current.turn === turn) {
          current.events.push(ev);
        } else {
          flush();
          current = { turn, events: [ev] };
        }
      } else {
        flush();
        groups.push([ev]);
      }
    }
    flush();
    return groups;
  }

  // renderEvents: renders a flat list of manifest events, collapsing consecutive
  // same-turn events into one turn envelope (rendered via renderBlock) and
  // pairing consecutive standalone tool_call / tool_result events via
  // pairToolResult / groupToolSteps when those attachers are present. Returns an
  // array of DOM nodes (empty array for empty/missing input).
  function renderEvents(events, opts) {
    const list = Array.isArray(events) ? events : [];
    const nodes = [];
    const groups = groupEventsByTurn(list);

    for (let g = 0; g < groups.length; g++) {
      const group = groups[g];
      if (!group || !group.length) continue;
      const first = group[0];
      const isTurnGroup = first && first.turn && !(first.block && first.block.type === "turn");
      if (isTurnGroup) {
        const status = group.some((ev) => ev && ev.block && ev.block.status === "running")
          ? "running"
          : "settled";
        const node = renderBlock(
          {
            id: "turn_" + String(first.turn),
            seq: first.seq,
            block: {
              type: "turn",
              turn_id: String(first.turn),
              status: status,
              steps: group,
            },
          },
          opts
        );
        if (node) nodes.push(node);
        continue;
      }
      // Standalone events: pair a tool_call with the immediately following
      // standalone tool_result so the result renders inside the call node.
      for (let i = 0; i < group.length; i++) {
        const ev = group[i];
        if (!ev || !ev.block) continue;
        const nextGroup = groups[g + 1];
        const next =
          i + 1 < group.length
            ? group[i + 1]
            : nextGroup && nextGroup.length === 1 && !(nextGroup[0] && nextGroup[0].turn)
              ? nextGroup[0]
              : null;
        if (
          ev.block.type === "tool_call" &&
          typeof api.pairToolResult === "function" &&
          next &&
          next.block &&
          next.block.type === "tool_result"
        ) {
          const node = api.renderBlock(ev, opts);
          if (node) {
            api.pairToolResult(node, next);
            nodes.push(node);
          }
          if (i + 1 < group.length) {
            i++;
          } else {
            g++;
          }
          continue;
        }
        const node = api.renderBlock(ev, opts);
        if (node) nodes.push(node);
      }
    }

    if (typeof api.groupToolSteps === "function") {
      return api.groupToolSteps(nodes);
    }
    return nodes;
  }

  // Unified self-styling generic fallback (window.SubwayGenericBlock), looked up
  // at call time so generic_block.js can load in any order. Registered for
  // canonical question-adjacent `tasks`, `plan`, and `unknown` + unrecognized
  // types still fall through `renderBlock`'s SubwayGenericBlock hook.
  function genericBlockRender(ev, opts) {
    const GB = (typeof window !== "undefined" ? window : globalThis).SubwayGenericBlock;
    if (GB && typeof GB.render === "function") {
      try {
        const block = (ev && ev.block && typeof ev.block === "object") ? ev.block : (ev && typeof ev === "object" ? ev : {});
        const doc = typeof document !== "undefined" ? document : undefined;
        const node = GB.render(doc, block, opts);
        if (node) return node;
      } catch (_) { /* fall through */ }
    }
    return renderFallback(ev);
  }

  const api = {
    renderers,
    registerRenderer,
    renderBlock,
    renderFallback,
    renderGenericBlock: genericBlockRender,
    patchBlock,
    escapeHtml,
    groupEventsByTurn,
    renderEvents,
  };

  return api;
});
