/* Gallery page — Artifact gallery across all threads.
   Data: GET /api/artifacts?limit=30
   Tabs: Media | Files | Links with counts; search box; provider filter chips.
   Media: responsive lazy thumbnail grid (2/3/5 cols) + accessible lightbox.
   Files: click-to-copy rows. Links: external links. Load once + Refresh button; no polling. */
import { api } from "./lib.js";

const ROUTE = "gallery";

const CSS = `
.gl-wrap{display:flex;flex-direction:column;gap:14px;max-width:100%;box-sizing:border-box;margin-top:16px;min-width:0}
.gl-head{display:flex;flex-wrap:wrap;align-items:center;gap:10px;justify-content:space-between}
.gl-heading{font-size:16px;font-weight:500;letter-spacing:-.01em;color:var(--ink);margin:0}
.gl-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.gl-btn{height:32px;border:0;border-radius:8px;padding:6px 12px;font:inherit;font-size:13px;font-weight:600;background:var(--surface,var(--ground));box-shadow:0 0 0 1px var(--hair);color:var(--ink);cursor:pointer;box-sizing:border-box}
.gl-btn:hover,.gl-btn:focus-visible{box-shadow:0 0 0 1px var(--ink);outline:none}
.gl-controls{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.gl-search{flex:1 1 200px;min-width:0;height:32px;padding:6px 12px;border:0;border-radius:8px;background:var(--surface,var(--ground));box-shadow:0 0 0 1px var(--hair);font:inherit;font-size:13px;color:var(--ink);box-sizing:border-box}
.gl-search:focus{box-shadow:0 0 0 1px var(--ink);outline:none}
.gl-tabs{display:flex;gap:6px;flex-wrap:wrap;border-bottom:1px solid var(--hair);padding-bottom:8px}
.gl-tab{border:0;background:transparent;color:var(--muted);font:inherit;font-size:13px;font-weight:600;padding:6px 12px;border-radius:8px;cursor:pointer;display:inline-flex;align-items:center;gap:6px}
.gl-tab:hover,.gl-tab:focus-visible{color:var(--ink);outline:none}
.gl-tab.is-active{background:var(--surface,var(--ground));color:var(--ink);box-shadow:0 0 0 1px var(--hair)}
.gl-count{font-size:11px;font-weight:600;color:var(--muted);font-variant-numeric:tabular-nums}
.gl-chips{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.gl-chip{border:0;background:var(--ground);color:var(--muted);box-shadow:0 0 0 1px var(--hair);font:inherit;font-size:12px;font-weight:500;padding:4px 10px;border-radius:99px;cursor:pointer}
.gl-chip:hover,.gl-chip:focus-visible{color:var(--ink);outline:none}
.gl-chip.is-active{background:var(--ink);color:var(--ground);box-shadow:0 0 0 1px var(--ink)}
.gl-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
@media(min-width:640px){.gl-grid{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media(min-width:1024px){.gl-grid{grid-template-columns:repeat(5,minmax(0,1fr))}}
.gl-card{position:relative;border:0;padding:0;background:var(--surface,var(--ground));box-shadow:0 0 0 1px var(--hair);border-radius:10px;overflow:hidden;cursor:pointer;display:flex;flex-direction:column;text-align:left;color:var(--ink)}
.gl-card:hover,.gl-card:focus-visible{box-shadow:0 0 0 1px var(--ink);outline:none}
.gl-thumb{width:100%;aspect-ratio:1/1;object-fit:cover;display:block;background:var(--ground)}
.gl-thumb-badge{width:100%;aspect-ratio:1/1;display:flex;align-items:center;justify-content:center;background:var(--ground);color:var(--muted);font-size:12px;font-weight:600;text-transform:uppercase}
.gl-card-meta{padding:6px 8px;display:flex;flex-direction:column;gap:2px;min-width:0}
.gl-card-name{font-size:12px;font-weight:500;color:var(--ink);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.gl-card-chat{font-size:11px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.gl-list{display:flex;flex-direction:column;gap:6px;min-width:0}
.gl-row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 12px;border-radius:10px;background:var(--surface,var(--ground));box-shadow:0 0 0 1px var(--hair);color:var(--ink);text-decoration:none;cursor:pointer;min-width:0;border:0;font:inherit;text-align:left;width:100%;box-sizing:border-box}
.gl-row:hover,.gl-row:focus-visible{box-shadow:0 0 0 1px var(--ink);outline:none}
.gl-row-main{display:flex;flex-direction:column;gap:2px;min-width:0;flex:1}
.gl-row-title{font-size:13px;font-weight:500;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gl-row-sub{font-size:12px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gl-row-right{display:flex;flex-direction:column;align-items:flex-end;gap:2px;flex-shrink:0;max-width:40%}
.gl-row-chat{font-size:12px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:100%}
.gl-row-ts{font-size:11px;color:var(--muted);white-space:nowrap}
.gl-empty{padding:32px 16px;text-align:center;color:var(--muted);font-size:13px;border-radius:10px;box-shadow:0 0 0 1px var(--hair)}
`;

function relTime(ts) {
  if (ts == null) return "";
  let sec = typeof ts === "number" ? ts : Date.parse(String(ts)) / 1000;
  if (!Number.isFinite(sec) || sec <= 0) return "";
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - sec));
  if (diff < 60) return "just now";
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  return `${Math.floor(diff / 86400)}d ago`;
}

function artifactUrl(item) {
  const id = item.chat_id ? item.chat_id : (item.worker_id ? `worker:${item.worker_id}` : "");
  return `/api/artifact_file?id=${encodeURIComponent(id)}&${item.ref ? `ref=${encodeURIComponent(item.ref)}` : `path=${encodeURIComponent(item.path || "")}`}`;
}

function formatUrlHostPath(raw) {
  try {
    const u = new URL(raw);
    return u.host + (u.pathname === "/" && !u.search ? "" : u.pathname + u.search);
  } catch {
    return raw;
  }
}

let wrap = null;

function mount() {
  const route = (location.hash.slice(1) || "home").split("/")[0];
  if (route !== ROUTE) {
    if (wrap) { wrap.remove(); wrap = null; }
    return;
  }
  const page = document.getElementById("page");
  if (!page) return;
  if (wrap?.isConnected) return;

  let styleEl = document.getElementById("gallery-css");
  if (!styleEl) {
    styleEl = document.createElement("style");
    styleEl.id = "gallery-css";
    styleEl.textContent = CSS;
    document.head.appendChild(styleEl);
  }

  const state = {
    data: { media: [], files: [], links: [] },
    tab: "media",
    query: "",
    source: "all",
    loading: false,
    lbIndex: -1,
    lbItems: [],
  };

  wrap = document.createElement("div");
  wrap.className = "gl-wrap";

  const head = document.createElement("div");
  head.className = "gl-head";
  const h1 = document.createElement("h1");
  h1.className = "gl-heading";
  h1.textContent = "Gallery";
  const actions = document.createElement("div");
  actions.className = "gl-actions";
  const refreshBtn = document.createElement("button");
  refreshBtn.type = "button";
  refreshBtn.className = "gl-btn";
  refreshBtn.textContent = "Refresh";
  actions.append(refreshBtn);
  head.append(h1, actions);

  const controls = document.createElement("div");
  controls.className = "gl-controls";
  const search = document.createElement("input");
  search.type = "search";
  search.className = "gl-search";
  search.placeholder = "Filter by name, URL, or thread...";
  search.setAttribute("aria-label", "Filter gallery");
  controls.append(search);

  const chipsEl = document.createElement("div");
  chipsEl.className = "gl-chips";

  const tabsEl = document.createElement("div");
  tabsEl.className = "gl-tabs";
  tabsEl.setAttribute("role", "tablist");

  const bodyEl = document.createElement("div");

  wrap.append(head, controls, chipsEl, tabsEl, bodyEl);
  page.append(wrap);

  function filterItems(items, kind) {
    const q = state.query.trim().toLowerCase();
    return (items || []).filter((it) => {
      if (state.source !== "all" && (it.source || "") !== state.source) return false;
      if (!q) return true;
      const hay = [
        it.name || "",
        it.url || "",
        it.chat_title || "",
        kind === "files" ? (it.path || "") : "",
      ].join(" ").toLowerCase();
      return hay.includes(q);
    });
  }

  function renderChips() {
    chipsEl.innerHTML = "";
    const sources = new Set();
    for (const k of ["media", "files", "links"]) {
      for (const it of state.data[k] || []) {
        if (it.source) sources.add(it.source);
      }
    }
    const all = ["all", ...Array.from(sources).sort()];
    for (const src of all) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "gl-chip" + (state.source === src ? " is-active" : "");
      btn.textContent = src === "all" ? "All" : src;
      btn.addEventListener("click", () => {
        state.source = src;
        render();
      });
      chipsEl.append(btn);
    }
  }

  function renderTabs(counts) {
    tabsEl.innerHTML = "";
    const defs = [
      ["media", "Media", counts.media],
      ["files", "Files", counts.files],
      ["links", "Links", counts.links],
    ];
    for (const [id, label, count] of defs) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.role = "tab";
      btn.className = "gl-tab" + (state.tab === id ? " is-active" : "");
      btn.setAttribute("aria-selected", String(state.tab === id));
      const spanLabel = document.createElement("span");
      spanLabel.textContent = label;
      const spanCount = document.createElement("span");
      spanCount.className = "gl-count";
      spanCount.textContent = String(count);
      btn.append(spanLabel, spanCount);
      btn.addEventListener("click", () => {
        state.tab = id;
        render();
      });
      tabsEl.append(btn);
    }
  }

  function render() {
    const media = filterItems(state.data.media, "media");
    const files = filterItems(state.data.files, "files");
    const links = filterItems(state.data.links, "links");

    renderChips();
    renderTabs({ media: media.length, files: files.length, links: links.length });
    bodyEl.innerHTML = "";

    if (state.loading && !media.length && !files.length && !links.length) {
      const empty = document.createElement("div");
      empty.className = "gl-empty";
      empty.textContent = "Loading artifacts...";
      bodyEl.append(empty);
      return;
    }

    if (state.tab === "media") {
      if (!media.length) {
        const empty = document.createElement("div");
        empty.className = "gl-empty";
        empty.textContent = "No media found.";
        bodyEl.append(empty);
        return;
      }
      const grid = document.createElement("div");
      grid.className = "gl-grid";
      media.forEach((it, idx) => {
        const card = document.createElement("button");
        card.type = "button";
        card.className = "gl-card";
        if (it.kind === "image" || !it.kind) {
          const img = document.createElement("img");
          img.className = "gl-thumb";
          img.loading = "lazy";
          img.src = artifactUrl(it);
          img.alt = it.name || "";
          card.append(img);
        } else {
          const badge = document.createElement("div");
          badge.className = "gl-thumb-badge";
          badge.textContent = it.kind;
          card.append(badge);
        }
        const meta = document.createElement("div");
        meta.className = "gl-card-meta";
        const name = document.createElement("div");
        name.className = "gl-card-name";
        name.textContent = it.name || "";
        const chat = document.createElement("div");
        chat.className = "gl-card-chat";
        chat.textContent = it.chat_title || (it.worker_id ? `worker:${it.worker_id}` : "");
        meta.append(name, chat);
        card.append(meta);
        card.addEventListener("click", () => {
          if (window.SubwayLightbox) {
            window.SubwayLightbox.open(media.map((m) => ({
              src: artifactUrl(m),
              name: m.name || m.path || "",
              path: m.path,
              chat_id: m.chat_id,
              kind: m.kind,
            })), idx);
          }
        });
        grid.append(card);
      });
      bodyEl.append(grid);
      return;
    }

    if (state.tab === "files") {
      if (!files.length) {
        const empty = document.createElement("div");
        empty.className = "gl-empty";
        empty.textContent = "No files found.";
        bodyEl.append(empty);
        return;
      }
      const list = document.createElement("div");
      list.className = "gl-list";
      for (const it of files) {
        const row = document.createElement("button");
        row.type = "button";
        row.className = "gl-row";
        const main = document.createElement("div");
        main.className = "gl-row-main";
        const title = document.createElement("div");
        title.className = "gl-row-title";
        title.textContent = it.name || it.path || "";
        const sub = document.createElement("div");
        sub.className = "gl-row-sub";
        sub.textContent = it.path || "";
        main.append(title, sub);
        const right = document.createElement("div");
        right.className = "gl-row-right";
        const chat = document.createElement("div");
        chat.className = "gl-row-chat";
        chat.textContent = it.chat_title || "";
        const ts = document.createElement("div");
        ts.className = "gl-row-ts";
        ts.textContent = relTime(it.ts);
        right.append(chat, ts);
        row.append(main, right);
        row.addEventListener("click", () => {
          if (it.path && navigator.clipboard?.writeText) {
            navigator.clipboard.writeText(it.path).then(() => {
              const prev = ts.textContent;
              ts.textContent = "Copied";
              setTimeout(() => { if (ts.isConnected) ts.textContent = prev; }, 1200);
            }).catch(() => {});
          }
        });
        list.append(row);
      }
      bodyEl.append(list);
      return;
    }

    if (!links.length) {
      const empty = document.createElement("div");
      empty.className = "gl-empty";
      empty.textContent = "No links found.";
      bodyEl.append(empty);
      return;
    }
    const list = document.createElement("div");
    list.className = "gl-list";
    for (const it of links) {
      const row = document.createElement("a");
      row.className = "gl-row";
      row.href = it.url || "#";
      row.target = "_blank";
      row.rel = "noopener noreferrer";
      const main = document.createElement("div");
      main.className = "gl-row-main";
      const title = document.createElement("div");
      title.className = "gl-row-title";
      title.textContent = formatUrlHostPath(it.url || "");
      main.append(title);
      const right = document.createElement("div");
      right.className = "gl-row-right";
      const chat = document.createElement("div");
      chat.className = "gl-row-chat";
      chat.textContent = it.chat_title || "";
      right.append(chat);
      row.append(main, right);
      list.append(row);
    }
    bodyEl.append(list);
  }

  async function load() {
    state.loading = true;
    render();
    try {
      const res = await api("/api/artifacts?limit=30");
      if (res && typeof res === "object") {
        state.data = {
          media: Array.isArray(res.media) ? res.media : [],
          files: Array.isArray(res.files) ? res.files : [],
          links: Array.isArray(res.links) ? res.links : [],
        };
      }
    } catch {
      // Keep existing data on error
    } finally {
      state.loading = false;
      if (wrap?.isConnected) render();
    }
  }

  search.addEventListener("input", () => {
    state.query = search.value;
    render();
  });
  refreshBtn.addEventListener("click", load);

  load();
}

document.addEventListener("page:render", mount);
