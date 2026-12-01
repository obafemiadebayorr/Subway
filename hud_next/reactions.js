/* hud_next/reactions.js — IIFE; exposes globalThis.SubwayReactions */
(function () {
  "use strict";

  const ALLOWED = ["👍", "✅", "👀", "❤️", "❓"];
  const cache = new Map(); // thread -> reactions map

  async function fetchReactions(thread) {
    const resp = await fetch("/api/manifest/reactions?thread=" + encodeURIComponent(thread), {
      credentials: "same-origin",
    });
    if (!resp.ok) throw new Error("reactions fetch failed");
    const data = await resp.json();
    cache.set(thread, data && typeof data === "object" ? data : {});
    return cache.get(thread);
  }

  function ensureReactionDiv(row, footer, align) {
    let div = row.querySelector('.cv-reactions[data-slot="bubble-reactions"]');
    if (div) return div;
    div = document.createElement("div");
    div.className = "cv-reactions";
    div.setAttribute("data-slot", "bubble-reactions");
    div.setAttribute("data-side", "bottom");
    div.setAttribute("data-align", align);
    footer.appendChild(div);
    return div;
  }

  function renderRow(row, thread, reactionsMap) {
    const msg = row.querySelector(".hp-msg");
    if (!msg) return;
    const eventId = msg.dataset.eventId || msg.getAttribute("data-event-id") || "";
    if (!eventId) return;
    const footer = row.querySelector(".cv-footer");
    if (!footer) return;

    const align = footer.getAttribute("data-align") || (row.classList.contains("cv-user") ? "end" : "start");
    const div = ensureReactionDiv(row, footer, align);
    div.innerHTML = "";

    const entry = (reactionsMap && reactionsMap[eventId]) || {};
    const mine = Array.isArray(entry.mine) ? entry.mine : [];

    ALLOWED.forEach((emoji) => {
      const count = Number(entry[emoji] || 0);
      if (!count) return;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "cv-react";
      btn.dataset.emoji = emoji;
      btn.dataset.eventId = eventId;
      btn.setAttribute("aria-pressed", mine.includes(emoji) ? "true" : "false");
      btn.title = emoji;
      btn.textContent = emoji + " " + count;
      btn.addEventListener("click", () => toggle(row, thread, eventId, emoji, !mine.includes(emoji)));
      div.appendChild(btn);
    });

    const add = document.createElement("button");
    add.type = "button";
    add.className = "cv-react-add";
    add.setAttribute("aria-label", "Add reaction");
    add.title = "Add reaction";
    add.textContent = "React";
    add.addEventListener("click", (e) => openPick(e, row, thread, eventId));
    div.appendChild(add);
  }

  async function toggle(row, thread, eventId, emoji, on) {
    try {
      const resp = await fetch("/api/manifest/reaction", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ thread, event_id: eventId, emoji, on }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || "reaction failed");
      const map = await fetchReactions(thread);
      renderRow(row, thread, map);
    } catch (err) {
      console.error("[SubwayReactions] toggle failed", err);
    }
  }

  function closePick() {
    const old = document.querySelector(".cv-react-pick");
    if (old) old.remove();
  }

  function openPick(event, row, thread, eventId) {
    event.preventDefault();
    event.stopPropagation();
    closePick();
    const pick = document.createElement("div");
    pick.className = "cv-react-pick";
    pick.setAttribute("role", "dialog");
    ALLOWED.forEach((emoji) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "cv-react-pick-btn";
      btn.textContent = emoji;
      btn.addEventListener("click", async () => {
        closePick();
        const map = cache.get(thread) || {};
        const mine = Array.isArray((map[eventId] || {}).mine) ? map[eventId].mine : [];
        await toggle(row, thread, eventId, emoji, !mine.includes(emoji));
      });
      pick.appendChild(btn);
    });
    document.body.appendChild(pick);
    const rect = event.currentTarget.getBoundingClientRect();
    const pw = 240;
    let left = Math.max(8, Math.min(rect.left, window.innerWidth - pw - 8));
    let top = rect.bottom + 8;
    if (top + 60 > window.innerHeight) top = Math.max(8, rect.top - 56);
    pick.style.left = left + "px";
    pick.style.top = top + "px";
  }

  // Each footer carries its event's thread (chatview.js footer()). One fetch per thread,
  // then rows render from the cache; no observers, so decorating never re-triggers itself.
  const pending = new Set();
  function decorate(root) {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll(".cv-reply, .cv-row.cv-user").forEach((row) => {
      const footer = row.querySelector(".cv-footer[data-thread]");
      const t = footer && footer.getAttribute("data-thread");
      if (!t) return;
      const map = cache.get(t);
      if (map) { renderRow(row, t, map); return; }
      if (pending.has(t)) return;
      pending.add(t);
      fetchReactions(t).catch(() => cache.set(t, {})).finally(() => { pending.delete(t); decorate(root); });
    });
  }

  // close pick on outside click
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".cv-react-pick") && !e.target.closest(".cv-react-add")) closePick();
  });

  function hookChatView() {
    const CV = window.SubwayChatView;
    if (!CV || CV.__reactionsHooked) return;
    CV.__reactionsHooked = true;
    const wrap = (fn, name) => {
      const orig = CV[name];
      if (typeof orig !== "function") return;
      CV[name] = function (...args) {
        const out = orig.apply(this, args);
        decorate(args[0]);
        return out;
      };
    };
    wrap(CV.layout, "layout");
    wrap(CV.append, "append");
  }

  // auto-init: hook now and on load
  hookChatView();
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", hookChatView);
  else setTimeout(hookChatView, 0);

  window.SubwayReactions = { decorate, _cache: cache, _fetchReactions: fetchReactions };
})();