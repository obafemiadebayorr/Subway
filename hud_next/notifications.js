/* Persistent Notification & Activity Drawer for hud_next.
   Subscribes to /api/events SSE and /api/status so worker completions, permission prompts,
   wakes, landings, and errors stay inspectable after ephemeral toasts fade. */
(function () {
  // Embedded tab iframes do not own the top-level notification bell.
  if (document.documentElement.classList.contains("embed")) return;
  const STORE_KEY = "subway:notifs:v1";
  const MAX_ITEMS = 80;
  const CSS = `
.nt-wrap{position:fixed;top:12px;right:14px;z-index:54;font-family:inherit}
.nt-btn{position:relative;display:grid;place-items:center;width:34px;height:34px;border-radius:999px;border:1px solid var(--hair);
  background:color-mix(in srgb,var(--surface) 88%,transparent);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);
  color:var(--ink);cursor:pointer;box-shadow:0 4px 16px -6px rgba(17,17,17,.22);transition:background 140ms,transform 120ms}
.nt-btn:hover{background:var(--surface);transform:translateY(-1px)}
.nt-btn:focus-visible{outline:2px solid var(--ochre);outline-offset:2px}
.nt-btn svg{width:16px;height:16px}
.nt-badge{position:absolute;top:-3px;right:-3px;min-width:16px;height:16px;padding:0 4px;border-radius:999px;background:var(--ochre,#D4A64A);
  color:#fff;font-size:10px;font-weight:700;display:grid;place-items:center;line-height:1}
.nt-badge[hidden]{display:none}
.nt-drawer{position:fixed;top:54px;right:14px;width:min(360px,calc(100vw - 28px));max-height:min(520px,calc(100vh - 96px));
  display:flex;flex-direction:column;background:var(--surface);border:1px solid var(--hair);border-radius:14px;
  box-shadow:0 18px 48px -18px rgba(17,17,17,.36);color:var(--ink);overflow:hidden;z-index:55}
.nt-drawer[hidden]{display:none}
.nt-head{display:flex;align-items:center;gap:8px;padding:10px 12px;border-bottom:1px solid var(--hair);background:var(--cloud)}
.nt-head b{font-size:13px;font-weight:650;margin-right:auto}
.nt-act{border:0;background:transparent;color:var(--muted);font:inherit;font-size:11.5px;cursor:pointer;padding:3px 7px;border-radius:6px}
.nt-act:hover{background:var(--surface);color:var(--ink)}
.nt-tabs{display:flex;gap:4px;padding:6px 10px;border-bottom:1px solid var(--hair);background:var(--ground)}
.nt-tab{border:0;background:transparent;color:var(--muted);font:inherit;font-size:11.5px;font-weight:500;padding:4px 9px;border-radius:999px;cursor:pointer}
.nt-tab[aria-pressed="true"]{background:var(--sky-chip-hi);color:var(--sky-ink);font-weight:600}
.nt-list{flex:1;min-height:0;overflow-y:auto;display:flex;flex-direction:column}
.nt-item{display:flex;flex-direction:column;gap:3px;padding:10px 12px;border:0;border-bottom:1px solid var(--hair);background:transparent;
  text-align:left;font:inherit;color:inherit;cursor:pointer;width:100%}
.nt-item:last-child{border-bottom:0}
.nt-item:hover{background:var(--ground)}
.nt-item.unread{background:color-mix(in srgb,var(--sky-chip) 38%,transparent)}
.nt-item-top{display:flex;align-items:center;gap:6px;font-size:12.5px;font-weight:600}
.nt-dot{width:7px;height:7px;border-radius:50%;flex-shrink:0;background:var(--sky-ink)}
.nt-dot.warn{background:var(--ochre,#D4A64A)}
.nt-dot.err{background:#B42318}
.nt-dot.ok{background:#22A06B}
.nt-time{margin-left:auto;font-size:11px;font-weight:400;color:var(--muted);font-variant-numeric:tabular-nums}
.nt-body{font-size:12px;color:var(--muted);line-height:1.4;overflow:hidden;text-overflow:ellipsis;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.nt-empty{padding:28px 16px;text-align:center;font-size:12.5px;color:var(--muted)}
`;
  if (!document.getElementById("nt-css")) {
    document.head.append(Object.assign(document.createElement("style"), { id: "nt-css", textContent: CSS }));
  }
  const BELL = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>';
  const esc = (s) => String(s || "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  let items = [];
  let filter = "all";
  let open = false;
  try {
    const raw = JSON.parse(sessionStorage.getItem(STORE_KEY) || "[]");
    if (Array.isArray(raw)) items = raw.slice(0, MAX_ITEMS);
  } catch (_) {}

  const save = () => { try { sessionStorage.setItem(STORE_KEY, JSON.stringify(items.slice(0, MAX_ITEMS))); } catch (_) {} };

  const wrap = document.createElement("div");
  wrap.className = "nt-wrap";
  wrap.innerHTML = `<button type="button" class="nt-btn" aria-label="Notifications" title="Activity & notifications" aria-expanded="false">${BELL}<span class="nt-badge" hidden>0</span></button><div class="nt-drawer" role="dialog" aria-label="Notifications" hidden></div>`;
  document.body.append(wrap);
  const btn = wrap.querySelector(".nt-btn");
  const badge = wrap.querySelector(".nt-badge");
  const drawer = wrap.querySelector(".nt-drawer");

  const relTime = (ts) => {
    const s = Math.max(0, Math.floor((Date.now() - ts) / 1000));
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m`;
    return `${Math.floor(s / 3600)}h`;
  };

  function render() {
    const unread = items.filter((x) => !x.read).length;
    badge.hidden = unread === 0;
    badge.textContent = unread > 99 ? "99+" : String(unread);
    btn.setAttribute("aria-expanded", String(open));
    drawer.hidden = !open;
    if (!open) return;
    const shown = filter === "all" ? items : items.filter((x) => x.cat === filter);
    drawer.innerHTML =
      `<div class="nt-head"><b>Activity</b><button type="button" class="nt-act" data-nt-read>Mark read</button><button type="button" class="nt-act" data-nt-clear>Clear</button></div>` +
      `<div class="nt-tabs">${[["all", "All"], ["perm", "Permissions"], ["worker", "Workers"], ["event", "Events"]].map(([k, l]) =>
        `<button type="button" class="nt-tab" data-nt-tab="${k}" aria-pressed="${String(filter === k)}">${l}</button>`).join("")}</div>` +
      `<div class="nt-list">${shown.length ? shown.map((x) =>
        `<button type="button" class="nt-item${x.read ? "" : " unread"}" data-nt-go="${esc(x.href || "")}" data-nt-id="${esc(x.id)}">` +
        `<div class="nt-item-top"><span class="nt-dot ${esc(x.tone || "")}"></span><span>${esc(x.title)}</span><span class="nt-time">${relTime(x.ts)}</span></div>` +
        `${x.body ? `<div class="nt-body">${esc(x.body)}</div>` : ""}</button>`).join("") : `<div class="nt-empty">No recent activity yet.</div>`}</div>`;
  }

  function push({ id, title, body = "", cat = "event", tone = "", href = "" }) {
    const key = id || `${cat}:${title}:${body}`.slice(0, 120);
    if (items.some((x) => x.id === key && Date.now() - x.ts < 15000)) return;
    items.unshift({ id: key, title: String(title || "Event"), body: String(body || ""), cat, tone, href, ts: Date.now(), read: open });
    if (items.length > MAX_ITEMS) items.length = MAX_ITEMS;
    save();
    render();
  }

  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    open = !open;
    if (open) { items.forEach((x) => { x.read = true; }); save(); }
    render();
  });

  drawer.addEventListener("click", (e) => {
    e.stopPropagation();
    const tab = e.target.closest("[data-nt-tab]");
    if (tab) { filter = tab.dataset.ntTab; render(); return; }
    if (e.target.closest("[data-nt-read]")) { items.forEach((x) => { x.read = true; }); save(); render(); return; }
    if (e.target.closest("[data-nt-clear]")) { items = []; save(); render(); return; }
    const row = e.target.closest("[data-nt-go]");
    if (row) {
      const href = row.dataset.ntGo;
      open = false; render();
      if (href) location.hash = href;
    }
  });

  document.addEventListener("click", (e) => { if (open && !wrap.contains(e.target)) { open = false; render(); } });
  document.addEventListener("keydown", (e) => { if (open && e.key === "Escape") { open = false; render(); btn.focus(); } });

  // Seed from current /api/status pending permissions & recent workers
  fetch("/api/status?view=next", { cache: "no-store" }).then((r) => (r.ok ? r.json() : null)).then((d) => {
    if (!d || typeof d !== "object") return;
    const perms = Array.isArray(d.permission_requests) ? d.permission_requests : [];
    for (const p of perms.slice(0, 6)) {
      push({ id: `perm:${p.id}`, title: `Permission needed · ${p.tool || p.worker_id || "worker"}`, body: p.summary || p.command || p.path || "", cat: "perm", tone: "warn", href: "#workers/permissions" });
    }
  }).catch(() => {});

  // Subscribe to live events re-emitted by push.js on window (single shared /api/events SSE).
  const onEv = (ev) => {
    const detail = ev && ev.detail ? ev.detail : {};
    let d = detail.data !== undefined ? detail.data : detail;
    if (typeof d === "string") { try { d = JSON.parse(d || "{}"); } catch (_) { return; } }
    if (!d || typeof d !== "object") return;
    const t = String(detail.name || d.type || d.event || ev.type || "").toLowerCase();
    if (t.includes("permission")) {
      push({ id: `perm:${d.id || Date.now()}`, title: `Permission · ${d.tool || d.worker_id || "worker"}`, body: d.summary || d.command || "", cat: "perm", tone: "warn", href: "#workers/permissions" });
    } else if (t.includes("worker")) {
      const st = String(d.status || t).toLowerCase();
      const tone = st.includes("fail") || st.includes("err") ? "err" : st.includes("done") || st.includes("complete") ? "ok" : "";
      push({ id: `wk:${d.worker_id || d.id || ""}:${st}`, title: `Worker ${d.role || d.worker_id || ""} · ${st}`, body: d.summary || d.error || "", cat: "worker", tone, href: "#workers" });
    } else if (t.includes("wake") || t.includes("mail") || t.includes("land") || t.includes("guard")) {
      push({ title: d.title || t.replace(/_/g, " "), body: d.message || d.summary || d.text || "", cat: "event", tone: t.includes("guard") ? "warn" : "", href: t.includes("land") ? "#landing" : "#workspace" });
    }
  };
  window.addEventListener("subway:event", onEv);

  window.SubwayNotifications = { push, open: () => { open = true; render(); }, close: () => { open = false; render(); }, clear: () => { items = []; save(); render(); } };
  render();
})();
