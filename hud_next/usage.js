/* Usage page: provider limits and Stats come from the HUD's own modules (rendered in a shadow root with the
   HUD stylesheet, re-themed to the prototype); Diagnostics is new UI built here. */
import { h, api, toast, providerColour } from "./lib.js";
import { providerCard } from "./provider_card.js";
import { statsPage } from "./stats.js";
import { barChart } from "./charts.js";

const ROUTE = "usage";
const RANK = { live: 0, stale: 1, detected: 2, unavailable: 3 };
const STEP = 5;               // seconds between diagnostics samples
const WINDOWS = [["5m", 300], ["15m", 900], ["30m", 1800], ["1h", 3600]];
const GROUP = { backend: ["Backend + agents", "#2C86B0"], workers: ["Workers", "#D4A64A"], hud: ["HUD + monitor", "#74A5A9"] };
const GROUP_KEY = { "Backend + agents": "backend", "Workers": "workers", "HUD + monitor": "hud" };
let tlRows = [], tlMax = 100;

/* ---------- icons: 24px stroke set, same weight as the composer's ---------- */
const P = {
  cpu: '<rect x="6" y="6" width="12" height="12" rx="2"/><rect x="9.5" y="9.5" width="5" height="5" rx="1"/><path d="M9 3v3M15 3v3M9 18v3M15 18v3M3 9h3M3 15h3M18 9h3M18 15h3"/>',
  memory: '<rect x="3" y="7" width="18" height="10" rx="2"/><path d="M7 11v2M11 11v2M15 11v2M6 17v3M10 17v3M14 17v3M18 17v3"/>',
  stack: '<path d="m12 3 9 5-9 5-9-5 9-5Z"/><path d="m3 13 9 5 9-5"/>',
  read: '<path d="M12 4v10m0 0-4-4m4 4 4-4"/><path d="M4 16v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>',
  write: '<path d="M12 14V4m0 0-4 4m4-4 4 4"/><path d="M4 16v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>',
  gauge: '<path d="M4.9 18a9 9 0 1 1 14.2 0"/><path d="m12 13 4-5"/><circle cx="12" cy="13" r="1.4"/>',
  plug: '<path d="M9 3v5M15 3v5M6 8h12v3a6 6 0 0 1-12 0V8ZM12 17v4"/>',
  thermo: '<path d="M14 14.8V5a2 2 0 1 0-4 0v9.8a4 4 0 1 0 4 0Z"/><path d="M12 11v6"/>',
  leaf: '<path d="M5 19c0-8 5-14 15-15-1 10-7 15-15 15Z"/><path d="M5 19 13 11"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  pulse: '<path d="M3 12h4l2-6 4 12 2-6h6"/>',
  check: '<circle cx="12" cy="12" r="9"/><path d="m8.5 12.3 2.4 2.4 4.6-5"/>',
  warn: '<path d="M10.3 4.2 2.8 17.5A2 2 0 0 0 4.5 20.5h15a2 2 0 0 0 1.7-3L13.7 4.2a2 2 0 0 0-3.4 0Z"/><path d="M12 9.5v4M12 17h.01"/>',
  x: '<circle cx="12" cy="12" r="9"/><path d="m9 9 6 6M15 9l-6 6"/>',
  minus: '<circle cx="12" cy="12" r="9"/><path d="M8.5 12h7"/>',
  refresh: '<path d="M20 11a8 8 0 0 0-14.6-4.5L4 8"/><path d="M4 4v4h4"/><path d="M4 13a8 8 0 0 0 14.6 4.5L20 16"/><path d="M20 20v-4h-4"/>',
  tree: '<path d="M6 4v14a2 2 0 0 0 2 2h3M6 9h5"/><rect x="13" y="6" width="7" height="6" rx="1.5"/><rect x="13" y="16" width="7" height="6" rx="1.5" transform="translate(0 -1)"/>',
  table: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M3 15h18M9 10v10"/>',
  probe: '<path d="M9 3h6M10 3v6l-5 9a2 2 0 0 0 1.8 3h10.4a2 2 0 0 0 1.8-3l-5-9V3"/><path d="M7.5 15h9"/>',
  bolt: '<path d="M13 2 4 14h7l-1 8 9-12h-7l1-8Z"/>',
};
const ic = (n, s = 16) => `<svg class="dg-i" width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${P[n]}</svg>`;
const esc = (v) => String(v ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

/* ---------- formatting ---------- */
const gb = (b) => b == null ? "—" : b >= 1073741824 ? (b / 1073741824).toFixed(1) + " GB" : (b / 1048576).toFixed(0) + " MB";
const rate = (b) => b == null ? "—" : b >= 1048576 ? (b / 1048576).toFixed(1) + " MB/s" : b >= 1024 ? (b / 1024).toFixed(0) + " KB/s" : Math.round(b) + " B/s";
const cpu = (v) => v == null ? "—" : (v >= 100 ? Math.round(v) : v.toFixed(1)) + "%";
const ago = (t) => { if (!t) return "never"; const s = Math.max(0, Math.round(Date.now() / 1000 - t)); return s < 5 ? "just now" : s < 60 ? s + "s ago" : Math.round(s / 60) + "m ago"; };

/* ---------- shared HUD stylesheet in a shadow root ---------- */
let hudCss = null, hudOver = "";
export async function hudSheet() {
  if (hudCss) return hudCss;
  const [a, b] = await Promise.all(["./hud_shadow.css", "./stats.css"].map((u) => fetch(u, { cache: "no-store" }).then((r) => r.text())));
  // One <style> per file: each HUD stylesheet ends inside an unclosed block, which would swallow the next file.
  const host = (css) => css
    .replace(/:root\[data-theme="dark"\]|:root:not\(\[data-theme="light"\]\)/g, ":host(.never)")
    .replace(/:root\[data-theme="light"\]|:root:not\(\[data-theme="dark"\]\)/g, ":host")
    .replace(/:root/g, ":host");
  hudCss = [host(a), host(b)];
  hudOver = `:host{display:block;color-scheme:light;--bg:transparent;--surface:var(--surface);--raised:var(--cloud);--hover:var(--cloud);--line:var(--hair);--line-soft:var(--hair);
      --text:var(--ink);--strong:var(--ink);--muted:var(--muted);--accent:var(--accent);--accent-strong:var(--sky-ink);--accent-ink:#fff;
      --accent-soft:color-mix(in srgb,var(--accent) 12%,transparent);--accent-line:color-mix(in srgb,var(--accent) 40%,transparent);--radius:12px;
      --font-sans:"Instrument Sans",system-ui,sans-serif;--font-mono:"JetBrains Mono",ui-monospace,monospace;--font-display:var(--font-sans);
      font-family:var(--font-sans);color:var(--text);font-size:14px;line-height:1.45}
      .card{box-shadow:none;border-color:var(--line)}
      /* Limits: pack cards of uneven height into columns instead of rows of the tallest card. */
      .providers{display:flex;gap:14px;align-items:flex-start}
      .prov-col{flex:1 1 0;min-width:0;display:flex;flex-direction:column;gap:14px}
      .legend>.gauge-wrap{max-width:170px;max-height:170px;margin-inline:auto}
      .pool{grid-template-columns:150px minmax(0,1fr);gap:20px;align-items:center}
      .pool .gauge-chart{width:150px;max-width:150px}
      .pool .gauge-chart .gauge-value{transform:translateY(14px)}
      .pool .legend{gap:4px}
      .pool .pool-cap{font-size:12px;color:var(--muted);margin-bottom:4px}
      .pool .legend-row{font-size:13px}
      .pool .legend-row+.row-sub{margin:-2px 0 6px 14px}
      .accounts{display:flex;flex-direction:column;gap:10px}
      .account{border-top:1px solid var(--line-soft);padding-top:10px;min-width:0}
      .account:first-child{border-top:0;padding-top:0}
      .account-head{display:flex;align-items:center;gap:8px;font-size:13px;font-weight:600;color:var(--text);min-width:0}
      .account-head .tag{margin-left:auto}
      .account .pool{grid-template-columns:120px minmax(0,1fr);gap:14px}
      .account .gauge-chart{width:120px;max-width:120px}
      .account .gauge-chart .gauge-value{font-size:40px}
      @media (max-width:640px){
        .pool{grid-template-columns:110px minmax(0,1fr);gap:12px}
        .pool .gauge-chart{width:110px;max-width:110px}
        .bd-row{grid-template-columns:minmax(0,1fr) auto}
        .bd-form{grid-column:1/-1;justify-self:start}
      }
      :host(.dg-bars) .bc-v{--bc-h:150px}
      .pool .gauge-chart .gauge-value{font-size:52px}
      .stats-head .card-title{display:none}
      .icon-btn{border-radius:var(--radius)}
      @media (min-width:1100px){
        .stats-body{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;align-items:start}
        .stats-body>*{grid-column:1/-1}
        .stats-body>.stats-breakdown{grid-column:auto;max-height:340px;overflow:auto}
        .stats-body>.stats-totals-row{grid-column:1}.stats-body>.bc{grid-column:2}
      }`;
  return hudCss;
}
/* charts.js puts its CSS in document.head the first time a chart draws; shadow roots don't see it, so mirror it. */
const chartRoots = new Set();
const chartCss = () => document.getElementById("subway-chart-style")?.textContent || "";
new MutationObserver(() => {
  const t = chartCss();
  for (const c of chartRoots) { if (!c.isConnected) chartRoots.delete(c); else if (c.textContent !== t) c.textContent = t; }
}).observe(document.head, { childList: true });
export function shadowHost(cls) {
  const host = document.createElement("div");
  host.className = cls;
  const root = host.attachShadow({ mode: "open" });
  const style = document.createElement("style");
  root.append(style);
  const style2 = document.createElement("style"), chart = document.createElement("style"), over = document.createElement("style");
  root.append(style2, chart, over);
  chart.textContent = chartCss();
  chartRoots.add(chart);
  hudSheet().then(([css, css2]) => { style.textContent = css; style2.textContent = css2; over.textContent = hudOver; host.classList.add("ready"); });
  return { host, root };
}

/* ---------- Usage (the HUD's provider cards) ---------- */
const cssId = (id) => String(id || "").toLowerCase().replace(/[^a-z0-9_-]+/g, "-");
/* Provider colours come from the registry's hue, never a name table. Light theme is darker,
   dark theme lighter; data-theme on :root wins, otherwise the OS preference decides. */
function applyProviderHues(providers) {
  const light = [], dark = [];
  for (const p of providers || []) {
    const id = cssId(p && p.id);
    const hue = Number(p && p.hue);
    if (!id || !Number.isFinite(hue)) continue;
    const h = ((hue % 360) + 360) % 360;
    light.push(`--pv-${id}:oklch(0.52 0.15 ${h});--series-${id}:var(--pv-${id})`);
    dark.push(`--pv-${id}:oklch(0.76 0.12 ${h});--series-${id}:var(--pv-${id})`);
  }
  if (!light.length) return;
  let style = document.getElementById("subway-provider-hues");
  if (!style) { style = document.createElement("style"); style.id = "subway-provider-hues"; document.head.append(style); }
  style.textContent = `:root{${light.join(";")}}\n`
    + `:root[data-theme="dark"]{${dark.join(";")}}\n`
    + `@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){${dark.join(";")}}}`;
}
function masonry(box, cards) {
  const w = box.clientWidth || 1200;
  const n = Math.max(1, Math.min(4, Math.floor((w + 14) / 314)));
  if (box._n === n && box._cards === cards) return;
  box._n = n; box._cards = cards;
  const cols = Array.from({ length: n }, () => h("div", { class: "prov-col" }));
  box.replaceChildren(...cols);
  for (const { el } of cards) {
    cols.reduce((m, c) => (c.offsetHeight < m.offsetHeight ? c : m)).append(el);
  }
}
async function usageSection(slot) {
  const { host, root } = shadowHost("us-hud");
  slot.replaceChildren(host);
  const body = h("div", { class: "providers" }, h("div", { class: "empty" }, "Loading limits…"));
  root.append(body);
  /* The ring's caption ("Weekly left") moves out of the ring to the top of the text column beside it. */
  const capsBeside = (card) => {
    for (const pool of card.querySelectorAll(".pool")) {
      const cap = pool.querySelector(".gauge-caption"), leg = pool.querySelector(".legend");
      if (!cap || !leg || !cap.textContent) continue;
      const el = h("div", { class: "pool-cap" }, `Ring: ${cap.textContent}`);
      const name = leg.querySelector(".pool-name");
      name ? name.after(el) : leg.prepend(el);
      cap.textContent = "";
    }
    return card;
  };
  try {
    const [d] = await Promise.all([fetch("/api/status?view=next", { cache: "no-store" }).then((r) => r.json()), hudSheet()]);
    const ps = d?.quotas?.providers || [];
    if (!ps.length) { body.replaceChildren(h("div", { class: "empty" }, "No LLM tools found on this machine.")); return; }
    applyProviderHues(ps);
    const cards = [...ps].sort((a, b) => (RANK[a.state] ?? 2) - (RANK[b.state] ?? 2)).map((p) => ({ id: p.id, el: capsBeside(providerCard(p, d.timestamp)) }));
    await new Promise(requestAnimationFrame);   // the stylesheet is in; measure with real heights
    masonry(body, cards);
    new ResizeObserver(() => masonry(body, cards)).observe(body);
  } catch (e) {
    body.replaceChildren(h("div", { class: "empty" }, `Couldn't load limits: ${e.message || e}`));
  }
}

/* ---------- Stats (the HUD's stats page) ---------- */
/* ---------- Models: native leaderboard over /api/status?view=next&models=1 ---------- */
const md = { metric: "overall", filter: "", dir: "best", refreshing: false };
const MD_LABEL = {
  arena_agent: "Agent index", arena_capability: "Capability", arena_steerability: "Steerability",
  arena_task_outcome: "Task outcome", arena_tool_efficiency: "Tool efficiency", arena_webdev: "Web dev",
  arena_search: "Search", arena_vision: "Vision",
};
const mdLabel = (k) => MD_LABEL[k] || String(k).replace(/^arena_/, "").replace(/[_-]+/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
const mdNum = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
const mdUsd = (v) => (v == null ? "—" : "$" + Number(v).toFixed(2));
const mdProviders = (d) => {
  const map = new Map(((d.quotas || {}).providers || []).map((p) => [String(p.id || "").toLowerCase(), p.name || ""]));
  return (id) => {
    const k = String(id || "").toLowerCase();
    return map.get(k) || (k ? k.charAt(0).toUpperCase() + k.slice(1) : "");
  };
};

/* One tab per axis the payload actually carries, so an axis that stopped arriving
   disappears instead of showing an empty chart. */
function mdAxes(models) {
  const axes = {
    overall: { label: "Overall", value: (f) => f.overall, fmt: (v) => String(Math.round(v * 10) / 10) },
    coding: { label: "Coding", value: (f) => f.coding, fmt: (v) => String(v) },
    reasoning: { label: "Reasoning", value: (f) => f.reasoning, fmt: (v) => String(v) },
    writing: { label: "Writing", value: (f) => f.writing, fmt: (v) => String(v) },
  };
  const keys = new Set();
  for (const m of models) {
    for (const [k, v] of Object.entries(m.axes && typeof m.axes === "object" ? m.axes : {})) {
      if (mdNum(v) != null) keys.add(k);
    }
  }
  for (const k of [...keys].sort()) axes[k] = { label: mdLabel(k), value: (f) => (f.axes || {})[k], fmt: (v) => String(v) };
  if (models.some((m) => mdNum(m.cost_per_task) != null)) {
    axes.cost_per_task = { label: "$/task", asc: true, value: (f) => f.cost, fmt: mdUsd };
  }
  if (models.some((m) => mdNum(m.tokens_per_task) != null)) {
    axes.tokens_per_task = { label: "Tokens/task", asc: true, value: (f) => f.tokens, fmt: (v) => tnum(v) };
  }
  axes.track = { label: "Track record", value: (f) => (f.track ? f.track.rate : null), fmt: (v) => Math.round(v) + "%" };
  return axes;
}

function mdFacts(m, d) {
  const axes = {};
  for (const [k, v] of Object.entries(m.axes && typeof m.axes === "object" ? m.axes : {})) {
    const n = mdNum(v);
    if (n != null) axes[k] = n;
  }
  const coding = mdNum(m.coding), reasoning = mdNum(m.reasoning), writing = mdNum(m.writing);
  const trio = [coding, reasoning, writing].filter((v) => v != null);
  const overall = trio.length ? trio.reduce((a, b) => a + b, 0) / trio.length : null;
  const tracks = (d.models_track || []).filter((t) => t && t.model && m.model
    && String(t.model).toLowerCase() === String(m.model).toLowerCase()
    && (!t.provider || !m.provider || String(t.provider).toLowerCase() === String(m.provider).toLowerCase()));
  let track = null;
  if (tracks.length) {
    const sum = (k) => tracks.reduce((a, x) => a + (Number(x[k]) || 0), 0);
    const landed = sum("landed");
    const runs = landed + sum("no_change") + sum("failed") + sum("budget_stopped");
    track = { rate: runs > 0 ? (landed / runs) * 100 : 0, landed, runs };
  }
  const exhausted = (d.exhausted_models || []).find((x) => x && x.model && m.model
    && String(x.model).toLowerCase() === String(m.model).toLowerCase());
  return { axes, coding, reasoning, writing, overall, cost: mdNum(m.cost_per_task), tokens: mdNum(m.tokens_per_task), track, exhausted };
}

async function modelsSection(slot) {
  ensureCss("md-css", MD_CSS);
  slot.innerHTML = `<h2>Models</h2><p class="us-note">Loading model rankings…</p>`;
  let d;
  try {
    const r = await fetch("/api/status?view=next&models=1", { cache: "no-store" });
    d = await r.json();
    if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
  } catch (e) {
    slot.innerHTML = `<h2>Models</h2><p class="us-note">Couldn't load models: ${esc(e.message || e)}</p>`;
    return;
  }
  applyProviderHues((d.quotas && d.quotas.providers) || []);
  const models = Array.isArray(d.settings?.models) ? d.settings.models : [];
  if (!models.length) {
    slot.innerHTML = `<h2>Models</h2><p class="us-note">No models are configured on this station yet.</p>`;
    return;
  }
  const axes = mdAxes(models);
  if (!axes[md.metric]) md.metric = "overall";
  const provName = mdProviders(d);

  const sub = h("p", { class: "md-sub" });
  const refresh = h("button", {
    class: "md-btn", type: "button",
    title: "Recalibrate every leaderboard axis now (about 10 seconds)",
    on: { click: async () => {
      if (md.refreshing) return;
      md.refreshing = true;
      refresh.disabled = true;
      refresh.setAttribute("aria-busy", "true");
      refresh.textContent = "Calibrating…";
      try {
        const res = await api("/api/benchmarks/refresh", {});
        const failed = res && res.error && !res.ok;
        toast(failed ? `Calibration failed: ${res.error}` : `Calibrated ${res.rows || 0} benchmark rows`);
        if (!failed) {
          document.dispatchEvent(new CustomEvent("subway:benchmarks-refreshed", { detail: res }));
          modelsSection(slot);
        }
      } catch (e) {
        toast(`Calibration failed: ${e.message || e}`);
      } finally {
        md.refreshing = false;
        if (refresh.isConnected) {
          refresh.disabled = false;
          refresh.removeAttribute("aria-busy");
          refresh.textContent = "Refresh";
        }
      }
    } },
  }, "Refresh");
  const head = h("div", { class: "md-head" }, h("div", {}, h("h2", {}, "Model rankings"), sub), refresh);

  const axisBar = h("div", { class: "md-axes", role: "group", "aria-label": "Leaderboard axis" });
  const search = h("input", {
    type: "search", class: "md-search", placeholder: "Filter by model or provider",
    "aria-label": "Filter models", value: md.filter,
    on: { input: (e) => { md.filter = e.target.value; draw(); } },
  });
  const sortBtn = h("button", {
    class: "md-btn", type: "button", title: "Reverse the ranking order",
    on: { click: () => { md.dir = md.dir === "best" ? "worst" : "best"; draw(); } },
  });
  const count = h("span", { class: "md-note" });
  const scroll = h("div", { class: "md-scroll" });
  const foot = h("p", { class: "md-note" });
  slot.replaceChildren(h("div", { class: "md" }, head, axisBar,
    h("div", { class: "md-filter" }, search, sortBtn, count), scroll, foot));

  const draw = () => {
    const metric = axes[md.metric] || axes.overall;
    const q = md.filter.trim().toLowerCase();
    const shown = models.filter((m) => !q
      || String(m.model || "").toLowerCase().includes(q)
      || String(m.provider || "").toLowerCase().includes(q)
      || provName(m.provider).toLowerCase().includes(q));
    const entries = shown.map((m) => ({ m, f: mdFacts(m, d) })).map((x) => ({ ...x, v: metric.value(x.f) }));
    const sign = (metric.asc ? 1 : -1) * (md.dir === "worst" ? -1 : 1);
    entries.sort((a, b) => (a.v == null && b.v == null ? 0 : a.v == null ? 1 : b.v == null ? -1 : (a.v - b.v) * sign)
      || String(a.m.model || "").localeCompare(String(b.m.model || "")));

    axisBar.replaceChildren(...Object.entries(axes).map(([id, ax]) => h("button", {
      type: "button", "aria-pressed": String(id === md.metric),
      title: ax.asc ? "Lower is better" : "Higher is better",
      on: { click: () => { md.metric = id; draw(); } },
    }, ax.label)));
    sortBtn.textContent = md.dir === "worst" ? "Reversed" : "Best first";
    sortBtn.setAttribute("aria-pressed", String(md.dir === "worst"));
    count.textContent = `${entries.length} of ${models.length} models · ${metric.label}`;

    const th = (label, cls, title) => h("th", { class: cls || null, title: title || null }, label);
    const thead = h("thead", {}, h("tr", {},
      th("#", "md-rank"),
      th("Model"),
      th("Provider"),
      th(metric.label, "num", metric.asc ? "Lower is better" : "Higher is better"),
      th("$/task", "num md-hide-sm", "Median cost per successful task (p50), from benchmark calibration"),
      th("Tokens/task", "num md-hide-sm", "Median output tokens per task (p50), from benchmark calibration"),
      th("Track", "num md-hide-sm", "Share of routed workers that landed a change"),
      th("Source", "md-hide-sm")));
    const body = h("tbody");
    if (!entries.length) {
      body.append(h("tr", {}, h("td", { colspan: "8", class: "md-empty" },
        q ? `No model matches “${md.filter.trim()}”.` : `No model carries a ${metric.label} value yet.`)));
    }
    entries.forEach(({ m, f, v }, i) => {
      const color = providerColour(m.provider);
      const badges = [];
      if (m.exhausted || f.exhausted) badges.push(h("span", { class: "md-badge md-bad", title: f.exhausted?.until ? `Out of quota until ${new Date(Number(f.exhausted.until) * 1000).toLocaleTimeString()}` : "Out of quota" }, "Out of quota"));
      if (m.scarce) badges.push(h("span", { class: "md-badge md-warn", title: "Low remaining allowance" }, "Scarce"));
      body.append(h("tr", {},
        h("td", { class: "md-rank" }, String(i + 1)),
        h("td", {}, h("div", { class: "md-model" },
          h("span", { class: "md-swatch", style: `background:${color}`, "aria-hidden": "true" }),
          h("b", { title: m.model || "" }, m.model || "Default"),
          badges.length ? h("span", { class: "md-cell-badges" }, badges) : null)),
        h("td", { class: "md-prov" }, provName(m.provider) || "—"),
        h("td", { class: "num md-val", style: `color:${color}` }, v == null ? "—" : metric.fmt(v)),
        h("td", { class: "num md-hide-sm", title: f.cost == null ? "No cost calibration for this model" : `${m.model || "Default"} · median $${Number(f.cost).toFixed(2)} per task` }, mdUsd(f.cost)),
        h("td", { class: "num md-hide-sm", title: f.tokens == null ? "No token calibration for this model" : `${m.model || "Default"} · median ${tnum(f.tokens)} tokens per task` }, f.tokens == null ? "—" : tnum(f.tokens)),
        h("td", { class: "num md-hide-sm", title: f.track ? `${f.track.landed} of ${f.track.runs} routed workers landed a change` : "No routed runs yet" }, f.track ? `${Math.round(f.track.rate)}%` : "—"),
        h("td", { class: "md-hide-sm" }, h("span", { class: "md-tag" },
          m.source === "benchmark" ? "Benchmark" : m.source === "measured" ? "Measured" : m.source === "owner" ? "Yours" : "Default"))));
    });
    scroll.replaceChildren(h("table", { class: "md-table" }, thead, body));

    const bm = d.settings?.benchmarks || {};
    const age = bm.fetched_at ? (Date.now() / 1000 - Number(bm.fetched_at)) / 86400 : null;
    const stale = age != null && age > 7;
    sub.replaceChildren(...[
      h("span", {}, `${entries.length} model${entries.length === 1 ? "" : "s"}`),
      h("span", {}, `· ${metric.asc ? "lowest" : "highest"} first`),
      bm.fetched_at
        ? h("span", { class: "md-badge" + (stale ? " md-stale" : ""), title: stale ? `Calibration is ${Math.round(age)} days old — refresh overdue` : "Calibration age" },
            stale ? `Calibration stale · ${Math.round(age)}d` : `Calibrated ${bm.fetched_at_iso || new Date(Number(bm.fetched_at) * 1000).toLocaleDateString()}`)
        : h("span", { class: "md-badge md-stale", title: "No calibration recorded yet" }, "Not calibrated"),
      bm.error ? h("span", { class: "md-badge md-bad", title: String(bm.error) }, "Calibration error") : null,
    ].filter(Boolean));

    const missing = entries.filter((x) => x.v == null).length;
    foot.textContent = "Rankings measure model strength from the weekly benchmark refresh, not remaining allowance. $/task and tokens/task are medians across calibrated tasks."
      + (missing ? ` ${missing} model${missing === 1 ? "" : "s"} without a ${metric.label} value are listed last.` : "");
  };
  draw();
}

/* Combined budget across own linked devices (GET /api/peers/allowance). */
const CB_CSS = `.cb-card{background:var(--surface);border:1px solid var(--hair);border-radius:var(--radius);padding:14px 16px;margin-bottom:14px;display:grid;gap:12px;min-width:0}
.cb-head{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:8px}
.cb-head h3{margin:0;font-size:14px;font-weight:600;color:var(--ink)}
.cb-sub{margin:0;font-size:12px;color:var(--muted)}
.cb-totals{display:flex;flex-wrap:wrap;gap:12px 20px;align-items:baseline}
.cb-stat{display:flex;flex-direction:column;gap:2px;min-width:0}
.cb-stat b{font:600 18px/1.2 "JetBrains Mono",monospace;color:var(--ink);font-variant-numeric:tabular-nums}
.cb-stat span{font-size:12px;color:var(--muted)}
.cb-bar{height:8px;border-radius:999px;background:var(--cloud);overflow:hidden}
.cb-fill{height:100%;background:var(--accent);border-radius:999px;transition:width .25s ease}
.cb-list{display:grid;gap:8px}
.cb-row{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px 12px;padding-top:8px;border-top:1px solid var(--hair);font-size:13px;min-width:0}
.cb-dev{display:flex;align-items:center;gap:8px;min-width:0;font-weight:500;color:var(--ink)}
.cb-vals{font:12px "JetBrains Mono",monospace;color:var(--muted);font-variant-numeric:tabular-nums;text-align:right}
.cb-badge{display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.04em}
.cb-stale{color:#8A6100;background:#FBF0D6}`;

function cbEl(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = String(text);
  return n;
}

function fmtUsd(v) {
  const n = Number(v || 0);
  return "$" + (n >= 10 ? n.toFixed(2) : n.toFixed(4).replace(/0+$/, "").replace(/\.$/, ".00"));
}

async function combinedBudgetSection(hostSlot) {
  if (!document.getElementById("cb-css")) document.head.append(Object.assign(document.createElement("style"), { id: "cb-css", textContent: CB_CSS }));
  const card = cbEl("section", "cb-card");
  card.setAttribute("aria-label", "Combined budget");
  const head = cbEl("div", "cb-head");
  head.append(cbEl("h3", "", "Combined budget"), cbEl("p", "cb-sub", "Across own linked devices"));
  const body = cbEl("div", "", "");
  body.append(cbEl("div", "empty", "Loading combined budget…"));
  card.append(head, body);
  hostSlot.replaceChildren(card);
  try {
    const r = await fetch("/api/peers/allowance", { cache: "no-store" });
    const d = await r.json();
    if (!r.ok) throw new Error((d && d.error) || `HTTP ${r.status}`);
    const peers = Array.isArray(d && d.peers) ? d.peers : [];
    if (!peers.length) {
      body.replaceChildren(cbEl("p", "cb-sub", "No own devices linked yet."));
      return;
    }
    const tok = (d && d.tokens) || {};
    const usd = (d && d.usd) || {};
    const hasTok = (tok.limit || 0) > 0 || (tok.used || 0) > 0 || (tok.remaining || 0) > 0;
    const hasUsd = (usd.limit || 0) > 0 || (usd.used || 0) > 0 || (usd.remaining || 0) > 0;

    const totals = cbEl("div", "cb-totals");
    if (hasTok || !hasUsd) {
      const s = cbEl("div", "cb-stat");
      s.append(
        cbEl("b", "", tok.limit > 0 ? `${tnum(tok.remaining)} left` : `${tnum(tok.used)} used`),
        cbEl("span", "", tok.limit > 0 ? `${tnum(tok.used)} / ${tnum(tok.limit)} tokens` : "no daily token cap"),
      );
      totals.append(s);
    }
    if (hasUsd) {
      const s = cbEl("div", "cb-stat");
      s.append(
        cbEl("b", "", usd.limit > 0 ? `${fmtUsd(usd.remaining)} left` : `${fmtUsd(usd.used)} used`),
        cbEl("span", "", usd.limit > 0 ? `${fmtUsd(usd.used)} / ${fmtUsd(usd.limit)} USD` : "USD budget"),
      );
      totals.append(s);
    }
    if (d.stale_count > 0) {
      totals.append(cbEl("span", "cb-badge cb-stale", `${d.stale_count} stale`));
    }

    const frac = tok.limit > 0
      ? Math.min(100, Math.max(0, Math.round((tok.used / tok.limit) * 100)))
      : (usd.limit > 0 ? Math.min(100, Math.max(0, Math.round((usd.used / usd.limit) * 100))) : 0);
    const bar = cbEl("div", "cb-bar");
    bar.setAttribute("role", "progressbar");
    bar.setAttribute("aria-valuenow", String(frac));
    bar.setAttribute("aria-valuemin", "0");
    bar.setAttribute("aria-valuemax", "100");
    const fill = cbEl("div", "cb-fill");
    fill.style.width = `${frac}%`;
    bar.append(fill);

    const list = cbEl("div", "cb-list");
    for (const peer of peers) {
      const row = cbEl("div", "cb-row");
      const dev = cbEl("div", "cb-dev");
      dev.append(cbEl("span", "", peer.station || peer.name || peer.peer_id || "device"));
      if (peer.stale) dev.append(cbEl("span", "cb-badge cb-stale", "stale"));

      const pt = peer.tokens || {};
      const pu = peer.usd || {};
      const parts = [];
      if (peer.error) parts.push(peer.error);
      if ((pt.limit || 0) > 0) parts.push(`${tnum(pt.used)} / ${tnum(pt.limit)} tok (${tnum(pt.remaining)} left)`);
      else if ((pt.used || 0) > 0) parts.push(`${tnum(pt.used)} tok used`);
      if ((pu.limit || 0) > 0) parts.push(`${fmtUsd(pu.used)} / ${fmtUsd(pu.limit)} (${fmtUsd(pu.remaining)} left)`);
      else if ((pu.used || 0) > 0) parts.push(`${fmtUsd(pu.used)} used`);
      if (!parts.length) parts.push("no cap");

      row.append(dev, cbEl("div", "cb-vals", parts.join(" · ")));
      list.append(row);
    }

    const frag = document.createDocumentFragment();
    frag.append(totals);
    if ((tok.limit || 0) > 0 || (usd.limit || 0) > 0) frag.append(bar);
    frag.append(list);
    body.replaceChildren(frag);
  } catch (e) {
    body.replaceChildren(cbEl("div", "empty", `Couldn't load combined budget: ${(e && e.message) || e}`));
  }
}

/* ---------- Budgets: native scope editor, hourly spend and Copilot inline estimate ---------- */
const bdJson = async (url) => {
  const r = await fetch(url, { cache: "no-store" });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
  return d;
};
const BD_WINDOWS = [["5h", "5 hours"], ["week", "Week"]];
const bdWindowName = (w) => (BD_WINDOWS.find(([k]) => k === w) || BD_WINDOWS[0])[1];
const bdFallbackName = (id) => String(id || "").replace(/[_-]+/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
const bdProviderInfo = (d) => new Map(((d && d.quotas && d.quotas.providers) || [])
  .map((p) => [String(p.id || "").toLowerCase(), p]));
const bdWindow = (row, win) => (row && row.windows && row.windows[win]) || row || {};
function bdLabel(row, info) {
  const provider = String(row.provider || row.scope || "").toLowerCase();
  if (provider === "chat" || row.scope === "chat") return "Chat";
  const p = info.get(provider);
  const base = (p && p.name) || bdFallbackName(provider);
  if (!row.account) return base;
  const acct = ((p && p.accounts) || []).find((a) => String(a.id) === String(row.account));
  return `${base} · ${(acct && acct.name) || row.name || row.account}`;
}
function bdSort(rows, info) {
  const provRank = new Map([...info.values()].map((p, i) => [String(p.id || "").toLowerCase(), i]));
  const acctRank = new Map();
  for (const p of info.values()) {
    ((p && p.accounts) || []).forEach((a, i) => acctRank.set(`${String(p.id).toLowerCase()}:${a.id}`, i));
  }
  return [...rows].sort((a, b) => {
    if (a.scope === "chat" || b.scope === "chat") return a.scope === "chat" ? -1 : 1;
    const ap = String(a.provider || a.scope || "").toLowerCase();
    const bp = String(b.provider || b.scope || "").toLowerCase();
    return (provRank.get(ap) ?? 1e6) - (provRank.get(bp) ?? 1e6)
      || (a.account ? 1 : 0) - (b.account ? 1 : 0)
      || (acctRank.get(`${ap}:${a.account}`) ?? 1e6) - (acctRank.get(`${bp}:${b.account}`) ?? 1e6);
  });
}

function budgetCard(rows, slot, info = new Map()) {
  const card = h("section", { class: "bd-card", "aria-labelledby": "bd-budgets-title" },
    h("div", { class: "bd-head" }, h("h3", { id: "bd-budgets-title" }, "Token budgets"), h("p", { class: "bd-note" }, "Per provider and account · 5-hour or weekly window")));
  if (!rows.length) {
    card.append(h("p", { class: "bd-note" }, "No budget scopes are available."));
    return card;
  }
  const list = h("div", { class: "bd-list" });
  for (const b of bdSort(rows, info)) {
    const scope = String(b.scope || "");
    const provider = String(b.provider || scope.split(":")[0] || "").toLowerCase();
    const label = bdLabel(b, info);
    const color = provider && provider !== "chat" ? providerColour(provider) : "var(--accent)";
    let win = b.window === "week" ? "week" : "5h";

    const input = h("input", {
      type: "number", min: "0", step: "1000", class: "bd-input", inputmode: "numeric",
      placeholder: "Tokens", "aria-label": `${label} budget in tokens`,
    });
    const select = h("select", { class: "bd-select", "aria-label": `${label} budget window` },
      BD_WINDOWS.map(([k, name]) => h("option", { value: k }, name)));
    const usedEl = h("small");
    const pctEl = h("span", { class: "bd-pct" });
    const tagEl = h("span");
    const fill = h("div", { class: "bd-fill", style: `background:${color}` });
    const bar = h("div", { class: "bd-bar", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100" }, fill);

    const sync = () => {
      const w = bdWindow(b, win);
      const limit = Number(w.limit || 0), used = Number(w.used || 0);
      const pct = limit > 0 ? Math.min(100, Math.max(0, w.pct != null ? Number(w.pct) : (used / limit) * 100)) : 0;
      select.value = win;
      input.value = limit > 0 ? String(limit) : "";
      usedEl.textContent = limit > 0 ? `${tnum(used)} of ${tnum(limit)} tokens · ${bdWindowName(win)}` : `${tnum(used)} used · no ${bdWindowName(win).toLowerCase()} limit`;
      pctEl.textContent = Math.round(pct) + "%";
      bar.setAttribute("aria-valuenow", String(Math.round(pct)));
      bar.setAttribute("aria-label", `${label} ${bdWindowName(win)} budget used`);
      fill.style.width = pct + "%";
      tagEl.replaceChildren(...(w.status === "reached" ? [h("span", { class: "md-badge md-bad" }, "Reached")]
        : w.status === "warning" ? [h("span", { class: "md-badge md-warn" }, "Almost gone")]
        : limit > 0 ? [h("span", { class: "bd-note" }, "Within budget")] : []));
    };
    select.addEventListener("change", () => { win = select.value === "week" ? "week" : "5h"; sync(); });
    sync();

    const btn = h("button", { class: "bd-btn", type: "submit" }, "Set");
    const form = h("form", { class: "bd-form", on: { submit: async (e) => {
      e.preventDefault();
      const raw = input.value.trim();
      if (!/^\d+$/.test(raw)) { toast("Enter a token number"); input.focus(); return; }
      const tokens = parseInt(raw, 10);
      btn.disabled = true;
      input.disabled = true;
      try {
        const res = await api("/api/budget", { scope, tokens, window: win });
        toast(res.result || `${label} budget ${tokens > 0 ? "set" : "cleared"}`);
        document.dispatchEvent(new Event("subway:refresh"));
        budgetsSection(slot);
      } catch (err) {
        toast(err.message || String(err));
      } finally {
        btn.disabled = false;
        input.disabled = false;
      }
    } } }, select, input, btn);

    let switchForm = null;
    if (provider && provider !== "chat" && !b.account) {
      const swInput = h("input", {
        type: "number", min: "0", max: "100", step: "1", class: "bd-input bd-switch-input", inputmode: "numeric",
        placeholder: "N", value: b.switch_at_pct != null ? String(b.switch_at_pct) : "",
        "aria-label": `${label} weekly switch threshold`,
      });
      const swBtn = h("button", { class: "bd-btn", type: "submit" }, "Switch");
      switchForm = h("form", { class: "bd-form bd-switch", on: { submit: async (e) => {
        e.preventDefault();
        const raw = swInput.value.trim();
        if (raw && !/^\d+$/.test(raw)) { toast("Enter a percentage"); swInput.focus(); return; }
        const pct = raw ? Math.min(100, parseInt(raw, 10)) : 0;
        swBtn.disabled = true;
        try {
          const res = await api("/api/budget", { scope: provider, switch_at_pct: pct });
          toast(res.result || (pct ? `Switching ${label} at ${pct}% weekly` : `Cleared ${label} switch threshold`));
          document.dispatchEvent(new Event("subway:refresh"));
          budgetsSection(slot);
        } catch (err) {
          toast(err.message || String(err));
        } finally {
          swBtn.disabled = false;
        }
      } } }, h("span", { class: "bd-note" }, "Switch to next account at"), swInput,
        h("span", { class: "bd-note" }, "% weekly"), swBtn);
    }

    list.append(h("div", { class: "bd-row" },
      h("div", { class: "bd-name" },
        h("b", {}, label),
        usedEl,
        bar),
      h("div", { class: "bd-status" }, pctEl, tagEl),
      form,
      switchForm));
  }
  card.append(list, h("p", { class: "bd-note" }, "Enter 0 to clear a budget. Tokens are counted over the chosen window."));
  return card;
}

function hourlyCard(d) {
  const series = Array.isArray(d?.series) ? d.series.filter((s) => s && Array.isArray(s.values)) : [];
  const hours = Math.max(1, Number(d?.hours) || 24);
  const totals = Array.from({ length: hours }, (_, i) => series.reduce((n, s) => n + (Number(s.values[i]) || 0), 0));
  const max = Math.max(0, ...totals);
  const card = h("section", { class: "bd-card", "aria-labelledby": "bd-spend-title" },
    h("div", { class: "bd-head" }, h("h3", { id: "bd-spend-title" }, "Hourly token spend"), h("p", { class: "bd-note" }, `Last ${hours} hours`)));
  if (!series.length || !max) {
    card.append(h("p", { class: "bd-note" }, `No token usage recorded in the last ${hours} hours.`));
    return card;
  }
  const bars = h("div", { class: "bd-bars", role: "img", "aria-label": `Tokens per hour over the last ${hours} hours` });
  totals.forEach((v, i) => {
    const when = i === hours - 1 ? "this hour" : `${hours - 1 - i}h ago`;
    const parts = series.map((s) => `${s.name || s.id}: ${tnum(Number(s.values[i]) || 0)}`).join(" · ");
    bars.append(h("div", { class: "bd-col", title: `${when} · ${tnum(v)} tokens · ${parts}` },
      h("i", { style: `height:${Math.max(1, Math.round((v / max) * 100))}%` })));
  });
  const legend = h("div", { class: "bd-legend" }, series.map((s) => {
    const total = s.values.reduce((n, v) => n + (Number(v) || 0), 0);
    return h("span", { class: "bd-lg" },
      h("i", { style: `background:${providerColour(s.id)}`, "aria-hidden": "true" }),
      h("b", {}, s.name || s.id), ` ${tnum(total)}`);
  }));
  card.append(bars,
    h("div", { class: "bd-axis" }, h("span", {}, `${hours - 1}h ago`), h("span", {}, `peak ${tnum(max)}/h`), h("span", {}, "now")),
    legend);
  return card;
}

/* A reader may attach any extra card to its provider view as {title, note, rows}. */
function extraCard(x) {
  const title = x.title || x.name || "Extra";
  const note = x.note || x.subtitle || "";
  const rows = Array.isArray(x.rows) ? x.rows : [];
  const card = h("section", { class: "bd-card", "aria-labelledby": `bd-extra-${cssId(x.id || title)}` },
    h("div", { class: "bd-head" }, h("h3", { id: `bd-extra-${cssId(x.id || title)}` }, title), note ? h("p", { class: "bd-note" }, note) : null));
  if (!rows.length) {
    card.append(h("p", { class: "bd-note" }, x.empty || "Nothing to show yet."));
    return card;
  }
  const list = h("div", { class: "bd-list" });
  for (const row of rows) {
    const r = typeof row === "string" ? { label: row } : (row || {});
    const tags = (Array.isArray(r.tags) ? r.tags : []).map((t) => h("span", { class: "md-tag", title: String(t && t.title || t) },
      String(t && t.label || t)));
    list.append(h("div", { class: "bd-cop-row" },
      h("span", { class: "bd-cop-day" }, String(r.label || r.name || r.day || "")),
      h("span", { class: "bd-cop-n" }, String(r.value != null ? r.value : r.total != null ? r.total : "")),
      h("span", { class: "bd-cop-files" }, tags)));
  }
  card.append(list, x.foot ? h("p", { class: "bd-note" }, x.foot) : null);
  return card;
}
function extraCards(d) {
  const out = [];
  const push = (x) => { if (x && typeof x === "object" && !Array.isArray(x)) out.push(x); };
  for (const p of (d && d.quotas && d.quotas.providers) || []) {
    for (const x of [].concat(p.extra || [], p.extras || [])) push({ id: `${p.id}-${x.id || x.title || ""}`, provider: p.id, ...x });
  }
  for (const x of [].concat((d && d.extras) || [])) push(x);
  return out;
}

async function budgetsSection(slot) {
  ensureCss("md-css", MD_CSS);
  const cbSlot = document.createElement("div");
  const cards = h("div", { class: "bd-cards" }, h("p", { class: "bd-note" }, "Loading budgets…"));
  slot.replaceChildren(
    h("h2", {}, "Budgets"),
    h("p", { class: "us-note" }, "Token caps per provider and account, hourly spend, and reader extras."),
    cbSlot, cards);
  combinedBudgetSection(cbSlot);
  const [st, hist] = await Promise.allSettled([
    bdJson("/api/status?view=next"),
    bdJson("/api/token_history?hours=24"),
  ]);
  const blocks = [];
  if (st.status === "fulfilled") {
    const info = bdProviderInfo(st.value);
    applyProviderHues([...info.values()]);
    blocks.push(budgetCard(Array.isArray(st.value?.settings?.budgets) ? st.value.settings.budgets : [], slot, info));
    for (const x of extraCards(st.value)) blocks.push(extraCard(x));
  } else {
    blocks.push(h("section", { class: "bd-card" }, h("p", { class: "bd-note" }, `Couldn't load budgets: ${esc(st.reason?.message || st.reason)}`)));
  }
  if (hist.status === "fulfilled") blocks.push(hourlyCard(hist.value));
  else blocks.push(h("section", { class: "bd-card" }, h("p", { class: "bd-note" }, `Couldn't load token history: ${esc(hist.reason?.message || hist.reason)}`)));
  cards.replaceChildren(...blocks);
}

/* Stats: token savings first (its own shadow host), then the HUD's stats page. */
function statsSection(slot) {
  const tok = document.createElement("div"), rest = document.createElement("div");
  rest.style.marginTop = "16px";
  slot.replaceChildren(tok, rest);
  tokensSection(tok);
  const { host, root } = shadowHost("us-hud");
  rest.replaceChildren(host);
  root.append(statsPage({}));
}

/* ---------- Diagnostics: new UI ---------- */
const dg = { data: null, digest: null, error: "", loading: false, local: [], win: 900, view: "tree", live: true, timer: 0, es: null, tl: null, tick: 0,
  gov: undefined, budgets: undefined, weights: undefined, extrasAt: 0, weightsOpen: false };

async function loadDiagExtras(force = false) {
  const now = Date.now();
  if (!force && now - dg.extrasAt < 30000) return false;   // governor/weights move slowly; one fetch per 30 s is plenty
  dg.extrasAt = now;
  const get = async (url) => {
    const r = await fetch(url, { cache: "no-store" });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
    return d;
  };
  const [g, w, b] = await Promise.allSettled([
    get("/api/governor_status"),
    get("/api/routing_weights"),
    get("/api/status?view=next"),
  ]);
  dg.gov = g.status === "fulfilled" && Array.isArray(g.value?.sessions) ? g.value.sessions : null;
  dg.weights = w.status === "fulfilled" && w.value && typeof w.value === "object" ? w.value : null;
  dg.budgets = b.status === "fulfilled" && Array.isArray(b.value?.settings?.budgets) ? b.value.settings.budgets : null;
  return true;
}

async function loadDiag(force = false) {
  dg.loading = true; paintDiag();
  try {
    const r = await fetch("/api/diagnostics", { cache: "no-store" });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || `Request failed (${r.status})`);
    dg.data = d; dg.error = "";
    if (!Array.isArray(d.history)) {   // until the HUD keeps history itself, keep this page's own samples
      const g = {}; for (const x of d.groups || []) g[GROUP_KEY[x.name] || x.name] = x.cpu;
      dg.local.push({ t: d.sampled_at, cpu: d.cpu_pct, rss: d.rss_bytes, read_bps: d.read_bps, write_bps: d.write_bps, procs: d.process_count, groups: g });
      if (dg.local.length > 720) dg.local.shift();
    }
  } catch (e) { dg.error = e.message || String(e); }
  await loadDiagExtras(force);
  dg.loading = false; paintDiag();
}
async function loadDigest() {
  try { const r = await fetch("/api/worker_digest", { cache: "no-store" }); dg.digest = (await r.json()).items || []; }
  catch { dg.digest = []; }
  paintDiag();
}
const history = () => (Array.isArray(dg.data?.history) ? dg.data.history : dg.local);

const sparkSeen = new Map();
function liveSpark(key, vals, color) {
  const v = vals.filter((x) => x != null);
  if (v.length < 2) return `<div class="dg-spark-wrap"><svg class="dg-spark" viewBox="0 0 100 36" preserveAspectRatio="none" aria-hidden="true"><path d="M0 34H100" stroke="#E1E5DB" stroke-width="2" fill="none" vector-effect="non-scaling-stroke"/></svg></div>`;
  const max = Math.max(...v) || 1, min = Math.min(...v), span = max - min || max || 1;
  const pts = v.map((x, i) => [(i / (v.length - 1)) * 100, 34 - ((x - min) / span) * 30]);
  /* monotone-X cubic (Fritsch–Carlson) tangents */
  const n = pts.length, dx = [], ms = [], t = [];
  for (let i = 0; i < n - 1; i++) { dx.push(pts[i + 1][0] - pts[i][0]); ms.push((pts[i + 1][1] - pts[i][1]) / dx[i]); }
  t.push(ms[0]);
  for (let i = 1; i < n - 1; i++) t.push(ms[i - 1] * ms[i] <= 0 ? 0 : 2 / (1 / ms[i - 1] + 1 / ms[i]));
  t.push(ms[n - 2]);
  let line = `M${pts[0][0].toFixed(1)} ${pts[0][1].toFixed(1)}`;
  for (let i = 0; i < n - 1; i++) {
    const h = dx[i];
    line += `C${(pts[i][0] + h / 3).toFixed(2)} ${(pts[i][1] + t[i] * h / 3).toFixed(2)} ${(pts[i + 1][0] - h / 3).toFixed(2)} ${(pts[i + 1][1] - t[i + 1] * h / 3).toFixed(2)} ${pts[i + 1][0].toFixed(1)} ${pts[i + 1][1].toFixed(1)}`;
  }
  const gid = `dg-grad-${key}`;
  const grow = v.length > (sparkSeen.get(key) || 0);
  sparkSeen.set(key, v.length);
  const [ex, ey] = pts[n - 1];
  return `<div class="dg-spark-wrap"><svg class="dg-spark" viewBox="0 0 100 36" preserveAspectRatio="none" aria-hidden="true"><defs><linearGradient id="${gid}" x1="0" x2="0" y1="0" y2="1"><stop offset="0%" stop-color="${color}" stop-opacity=".18"/><stop offset="100%" stop-color="${color}" stop-opacity="0"/></linearGradient></defs><g${grow ? ' class="dg-slide"' : ""}><path d="${line}L100 36L0 36Z" fill="url(#${gid})"/><path d="${line}" stroke="${color}" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round" vector-effect="non-scaling-stroke"/></g></svg><span class="dg-dot" style="left:${ex.toFixed(2)}%;top:${(ey / 36 * 100).toFixed(2)}%;color:${color}"></span></div>`;
}

function tiles(d, hist) {
  const last = hist.slice(-36);
  const t = [
    ["cpu", "CPU", cpu(d.cpu_pct), d.cpu_pct != null ? `${(d.cpu_pct / 100).toFixed(1)} cores busy` : "", last.map((x) => x.cpu), "#2C86B0"],
    ["memory", "Memory", gb(d.rss_bytes), "resident, all processes", last.map((x) => x.rss), "#296A7F"],
    ["stack", "Processes", d.process_count ?? "—", "on this Mac", last.map((x) => x.procs), "#74A5A9"],
    ["read", "Disk read", rate(d.read_bps), d.read_bps == null ? "needs a second sample" : "per second", last.map((x) => x.read_bps), "#2692A6"],
    ["write", "Disk write", rate(d.write_bps), d.write_bps == null ? "needs a second sample" : "per second", last.map((x) => x.write_bps), "#D4A64A"],
    ["gauge", "CPU speed limit", d.cpu_speed_limit != null ? d.cpu_speed_limit + "%" : "Unknown", "not reported on this Mac", [], "#5E7275"],
  ];
  return `<div class="dg-tiles">${t.map(([i, l, v, s, h, c]) => `<div class="dg-tile">
    <div class="dg-tile-h"><span class="dg-ico" style="--c:${c}">${ic(i)}</span><span>${l}</span></div>
    <div class="dg-big">${esc(v)}</div><div class="dg-sub">${esc(s)}</div>${h.length ? liveSpark(l, h, c) : ""}</div>`).join("")}</div>`;
}

function overhead(d) {
  const gs = (d.groups || []).map((g) => ({ ...g, key: GROUP_KEY[g.name] || "backend" }));
  const tc = d.cpu_pct || 0, tr = d.rss_bytes || 0;
  const bar = (field, total, fmt) => {
    const used = gs.reduce((n, g) => n + (g[field] || 0), 0);
    return `<div class="dg-split" role="img" aria-label="${field === "cpu" ? "CPU" : "Memory"} split">${gs.map((g) => `<span style="flex:${Math.max(g[field] || 0, 0)};background:${GROUP[g.key][1]}" title="${esc(g.name)}: ${fmt(g[field])}"></span>`).join("")}<span class="rest" style="flex:${Math.max(total - used, 0)}"></span></div>`;
  };
  return `<div class="dg-card dg-c-over"><div class="dg-head"><h3>Subway's own overhead</h3><span class="dg-note">share of this Mac's total</span></div>
    <div class="dg-row2"><div><div class="dg-lab">CPU</div>${bar("cpu", tc, cpu)}</div><div><div class="dg-lab">Memory</div>${bar("rss", tr, gb)}</div></div>
    <div class="dg-legend">${gs.map((g) => `<div class="dg-lg"><i style="background:${GROUP[g.key][1]}"></i><b>${esc(g.name)}</b>
      <span>${g.processes} proc · ${cpu(g.cpu)} · ${gb(g.rss)}</span></div>`).join("")}</div></div>`;
}

function timeline(hist) {
  const now = hist.length ? hist[hist.length - 1].t : Date.now() / 1000;
  const pts = hist.filter((x) => x.t > now - dg.win);
  const cols = 40, span = dg.win / cols, bins = Array.from({ length: cols }, () => null);
  for (const p of pts) { const i = Math.min(cols - 1, Math.floor((p.t - (now - dg.win)) / span)); const b = bins[i] || (bins[i] = { cpu: 0, n: 0, g: {} }); b.cpu += p.cpu || 0; b.n++; for (const [k, v] of Object.entries(p.groups || {})) b.g[k] = (b.g[k] || 0) + (v || 0); }
  const max = Math.max(1, ...bins.filter(Boolean).map((b) => b.cpu / b.n));
  const seg = WINDOWS.map(([l, s]) => `<button type="button" data-win="${s}" aria-pressed="${s === dg.win}">${l}</button>`).join("");
  tlMax = Math.ceil(max / 50) * 50;
  tlRows = bins.map((b, i) => {
    if (!b) return null;
    const tot = b.cpu / b.n;
    const when = new Date((now - dg.win + (i + 1) * span) * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    return { id: "b" + i, label: when, value: tot, display: cpu(tot), color: "#2C86B0",
      sub: `Backend ${Math.round((b.g.backend || 0) / b.n)}% · Workers ${Math.round((b.g.workers || 0) / b.n)}% · HUD ${Math.round((b.g.hud || 0) / b.n)}%` };
  }).filter(Boolean);
  const src = Array.isArray(dg.data?.history) ? `one sample every ${dg.data.history_step || STEP}s, kept by the HUD` : `sampled by this page every ${STEP}s while it is open`;
  return `<div class="dg-card dg-c-time"><div class="dg-head"><h3>Resource timeline</h3><div class="dg-seg" role="group" aria-label="Window">${seg}</div></div>
    <div aria-label="CPU over the last ${WINDOWS.find((w) => w[1] === dg.win)[0]}">${pts.length ? `<div class="dg-chart-slot"></div>` : `<div class="dg-empty">${ic("pulse", 18)}<span>Collecting samples…</span></div>`}</div>
    <div class="dg-axis"><span>${WINDOWS.find((w) => w[1] === dg.win)[0]} ago</span><span>peak ${cpu(max)}</span><span>now</span></div>
    <div class="dg-note">${pts.length} samples · ${src}. Colours are Subway's share; grey is everything else.</div></div>`;
}

function processes(d) {
  const rows = Array.isArray(d.processes) ? d.processes : null;
  const toggle = `<div class="dg-seg" role="group" aria-label="View">${[["tree", "Tree"], ["table", "Table"]].map(([k, l]) => `<button type="button" data-view="${k}" aria-pressed="${dg.view === k}">${ic(k, 14)}${l}</button>`).join("")}</div>`;
  if (!rows) return `<div class="dg-card dg-c-proc"><div class="dg-head"><h3>Live processes</h3>${toggle}</div><div class="dg-empty">${ic("tree", 18)}<span>The HUD doesn't list processes yet. They show up here once the diagnostics update lands.</span></div></div>`;
  const byPid = new Map(rows.map((r) => [r.pid, r]));
  let list = rows;
  if (dg.view === "tree") {
    const kids = new Map(); const roots = [];
    for (const r of rows) (byPid.has(r.ppid) ? (kids.get(r.ppid) || kids.set(r.ppid, []).get(r.ppid)) : roots).push(r);
    list = []; const walk = (r, depth) => { list.push({ ...r, depth }); for (const k of kids.get(r.pid) || []) walk(k, depth + 1); };
    for (const r of roots) walk(r, 0);
  }
  const maxCpu = Math.max(1, ...rows.map((r) => r.cpu || 0));
  return `<div class="dg-card dg-c-proc"><div class="dg-head"><h3>Live processes</h3><span class="dg-note">${rows.length} Subway processes</span>${toggle}</div>
    <div class="dg-table" role="table"><div class="dg-tr dg-th" role="row"><span>Process</span><span>Group</span><span>CPU</span><span>Memory</span><span>PID</span></div>
    ${list.map((r) => `<div class="dg-tr" role="row"><span class="dg-proc" style="--d:${r.depth || 0}" title="${esc(r.cmd)}">${r.depth ? '<i class="dg-elbow"></i>' : ""}<b>${esc(r.name)}</b><small>${esc(r.worker_id || r.cmd)}</small></span>
      <span><em class="dg-chip" style="--c:${(GROUP[r.group] || GROUP.backend)[1]}">${esc((GROUP[r.group] || [r.group])[0])}</em></span>
      <span class="dg-num"><i class="dg-meter"><b style="width:${((r.cpu || 0) / maxCpu) * 100}%"></b></i>${cpu(r.cpu)}</span><span class="dg-num">${gb(r.rss)}</span><span class="dg-num dim">${r.pid}</span></div>`).join("")}</div></div>`;
}

function pill(status) {
  const m = { ok: ["Healthy", "check"], warn: ["Warning", "warn"], fail: ["Failing", "x"], unsupported: ["Not reported", "minus"] }[status] || ["Unknown", "minus"];
  return `<span class="dg-pill" data-s="${status}">${ic(m[1], 13)}${m[0]}</span>`;
}
function hostCard(d) {
  const hst = d.host || {};
  const therm = hst.thermal && /no thermal warning/i.test(hst.thermal) ? "nominal" : hst.thermal;
  const up = (hst.uptime || "").match(/up\s+([^,]+(?:,\s*\d+:\d+)?)/);
  const rows = [
    ["plug", "Power", hst.power_source || "Unknown", hst.power_source ? "ok" : "unsupported"],
    ["leaf", "Low power mode", hst.low_power == null ? "Unknown" : hst.low_power ? "On" : "Off", hst.low_power ? "warn" : hst.low_power == null ? "unsupported" : "ok"],
    ["thermo", "Thermal", therm === "nominal" ? "Nominal" : therm || "Unknown", !therm ? "unsupported" : therm === "nominal" ? "ok" : "warn"],
    ["pulse", "Load average", (hst.load_avg || "—").replace(/[{}]/g, "").trim(), hst.load_avg ? "ok" : "unsupported"],
    ["clock", "Uptime", up ? up[1].trim() : "—", hst.uptime ? "ok" : "unsupported"],
  ];
  return `<div class="dg-card dg-c-host"><div class="dg-head"><h3>Host state</h3></div><div class="dg-list">${rows.map(([i, l, v, s]) =>
    `<div class="dg-li"><span class="dg-ico">${ic(i)}</span><span class="dg-li-l">${l}</span><span class="dg-li-v">${esc(v)}</span>${pill(s)}</div>`).join("")}</div></div>`;
}
function collectionCard(d) {
  const cs = (d.collection?.collectors || []).map((c) => ({ ...c, s: c.status || (c.ok ? "ok" : c.name === "cpu_speed_limit" ? "unsupported" : "fail") }));
  const LABEL = { ps: "Process list", "top-disks": "Disk throughput", "pmset-batt": "Power source", "pmset-therm": "Thermal state", "pmset-lowpower": "Low power mode", loadavg: "Load average", uptime: "Uptime", cpu_speed_limit: "CPU speed limit" };
  return `<div class="dg-card dg-c-coll"><div class="dg-head"><h3>Collection health</h3><span class="dg-note">${d.collection?.ms ?? "—"} ms per sample</span></div><div class="dg-list">${cs.map((c) =>
    `<div class="dg-li"><span class="dg-ico">${ic("probe")}</span><span class="dg-li-l">${esc(LABEL[c.name] || c.name)}<small>${esc(c.detail || c.error || c.name)}</small></span>${pill(c.s)}</div>`).join("")}</div></div>`;
}
function failuresCard() {
  const items = dg.digest;
  const body = items == null ? `<div class="dg-empty">${ic("pulse", 18)}<span>Loading…</span></div>`
    : !items.length ? `<div class="dg-empty">${ic("check", 18)}<span>No repeated worker failures.</span></div>`
    : `<div class="dg-list">${items.map((x) => `<div class="dg-li dg-fail"><span class="dg-ico" data-s="${/stall|time/.test(x.pattern) ? "warn" : "fail"}">${ic(/stall|time/.test(x.pattern) ? "clock" : "bolt")}</span>
        <span class="dg-li-l"><b>${esc(x.pattern)}</b> on ${esc(x.provider)}/${esc(x.model)}<small>${(x.files || []).slice(0, 3).map(esc).join(" · ") || "no files touched"}${x.example_id ? ` · e.g. ${esc(x.example_id)}` : ""}</small></span>
        <span class="dg-count">${x.count}×</span></div>`).join("")}</div>`;
  return `<div class="dg-card dg-c-fail"><div class="dg-head"><h3>Latest failures</h3><span class="dg-note">workers, grouped by pattern</span></div>${body}</div>`;
}

function governorCard() {
  const sessions = dg.gov, budgets = dg.budgets;
  const loading = `<div class="dg-empty">${ic("pulse", 18)}<span>Loading governor status…</span></div>`;
  let body;
  if (sessions === undefined) body = loading;
  else if (sessions === null) body = `<div class="dg-empty">${ic("warn", 18)}<span>Governor status unavailable.</span></div>`;
  else if (!sessions.length) body = `<div class="dg-empty">${ic("check", 18)}<span>No principal is holding a governor allowance right now.</span></div>`;
  else body = `<div class="dg-list">${sessions.map((x) => {
    const used = Number(x.used) || 0, limit = Number(x.limit) || 0;
    const pct = limit > 0 ? Math.min(100, Math.round((used / limit) * 100)) : 0;
    const tone = pct >= 100 ? "#A23A2C" : pct >= 80 ? "#D4A64A" : "var(--accent)";
    return `<div class="dg-li"><span class="dg-ico">${ic("gauge")}</span>
      <span class="dg-li-l"><b>${esc(x.key || "session")}</b><small>${used} of ${limit || "—"} probe calls this turn${x.at ? ` · ${ago(Number(x.at))}` : ""}</small></span>
      <span class="dg-gov"><i class="dg-meter"><b style="width:${pct}%;background:${tone}"></b></i><em>${limit ? pct + "%" : "—"}</em></span></div>`;
  }).join("")}</div>`;
  let guard;
  if (budgets === undefined) guard = loading;
  else if (budgets === null) guard = `<div class="dg-empty">${ic("warn", 18)}<span>Budget guard unavailable.</span></div>`;
  else if (!budgets.length) guard = `<div class="dg-empty">${ic("minus", 18)}<span>No token budgets set.</span></div>`;
  else guard = `<div class="dg-list">${budgets.map((b) => {
    const used = Number(b.used) || 0, limit = Number(b.limit) || 0;
    const pct = limit > 0 ? Math.round(b.pct != null ? Number(b.pct) : (used / limit) * 100) : 0;
    const tone = b.status === "reached" ? "fail" : b.status === "warning" ? "warn" : "ok";
    const text = b.status === "reached" ? "Reached" : b.status === "warning" ? "Almost gone" : limit > 0 ? "Within budget" : "No limit";
    return `<div class="dg-li"><span class="dg-ico">${ic("bolt")}</span>
      <span class="dg-li-l"><b>${esc(b.scope || "budget")}</b><small>${limit > 0 ? `${used} of ${limit} tokens (${pct}%)` : `${used} used · no limit`}</small></span>
      <span class="dg-pill" data-s="${tone}">${text}</span></div>`;
  }).join("")}</div>`;
  return `<div class="dg-card dg-c-gov"><div class="dg-head"><h3>Governor & budget guard</h3><span class="dg-note">per-turn probe allowance and token caps</span></div>
    ${body}<div class="dg-subhead">Budget guard</div>${guard}</div>`;
}

function weightsCard() {
  const w = dg.weights;
  const loading = `<div class="dg-card dg-c-weights"><div class="dg-head"><h3>Learned routing weights</h3></div><div class="dg-empty">${ic("pulse", 18)}<span>Loading routing weights…</span></div></div>`;
  if (w === undefined) return loading;
  const edges = w && w.edges && typeof w.edges === "object" ? w.edges : {};
  const seen = new Set();
  const rows = [];
  for (const e of Object.values(edges)) {
    if (!e || typeof e !== "object") continue;
    const sig = [e.role_category || e.role || "", e.complexity || e.tier || "", e.provider || "", e.model || ""].join("|");
    if (seen.has(sig)) continue;   // slash and arrow keys can point at the same learned edge
    seen.add(sig);
    rows.push(e);
  }
  rows.sort((a, b) => (Number(b.weight) || 0) - (Number(a.weight) || 0));
  const updated = w && w.updated_at ? ago(Number(w.updated_at)) : "never";
  const toggle = `<button type="button" class="dg-btn" data-wg aria-pressed="${dg.weightsOpen}" aria-label="${dg.weightsOpen ? "Hide" : "Show"} learned routing weights">${ic(dg.weightsOpen ? "minus" : "tree", 14)}${dg.weightsOpen ? "Hide" : "Show"} table</button>`;
  const head = `<div class="dg-head"><h3>Learned routing weights</h3><span class="dg-note">${rows.length} route${rows.length === 1 ? "" : "s"} · updated ${esc(updated)}</span>${toggle}</div>`;
  if (w === null) return `<div class="dg-card dg-c-weights">${head}<div class="dg-empty">${ic("warn", 18)}<span>Routing weights unavailable.</span></div></div>`;
  if (!rows.length) return `<div class="dg-card dg-c-weights">${head}<div class="dg-empty">${ic("minus", 18)}<span>No routed workers have recorded an outcome yet. Weights appear after the first landed or failed run.</span></div></div>`;
  if (!dg.weightsOpen) return `<div class="dg-card dg-c-weights">${head}<div class="dg-empty">${ic("tree", 18)}<span>Weights are learned from worker outcomes. Open the table to inspect every route.</span></div></div>`;
  const table = `<div class="dg-wt-scroll"><table class="dg-wt"><thead><tr>
      <th scope="col">Route</th><th scope="col">Model</th><th scope="col" class="num">Weight</th><th scope="col" class="num">Runs</th>
      <th scope="col" class="num">Landed</th><th scope="col" class="num">Avg tokens</th><th scope="col">Updated</th></tr></thead><tbody>${rows.map((e) => {
    const runs = Number(e.runs ?? e.run_count ?? 0) || 0;
    const landed = Number(e.successes) || 0;
    const rate = runs > 0 ? Math.round((landed / runs) * 100) : null;
    const weight = Number(e.weight);
    const route = `${e.role_category || e.role || "*"}/${e.complexity || e.tier || "*"}`;
    const handoff = e.from_role && e.to_role && e.from_role !== "*" ? `${e.from_role} → ${e.to_role}` : "handoff";
    return `<tr><td><span class="dg-wt-route"><b>${esc(route)}</b><small>${esc(handoff)}</small></span></td>
      <td>${esc(`${e.provider || "—"}/${e.model || "—"}`)}</td>
      <td class="num">${Number.isFinite(weight) ? weight.toFixed(2) : "—"}</td>
      <td class="num">${runs}</td>
      <td class="num">${rate == null ? "—" : rate + "%"}</td>
      <td class="num">${e.ema_tokens != null ? tnum(Number(e.ema_tokens)) : "—"}</td>
      <td>${e.updated_at ? esc(ago(Number(e.updated_at))) : "—"}</td></tr>`;
  }).join("")}</tbody></table></div>`;
  return `<div class="dg-card dg-c-weights">${head}${table}</div>`;
}

function tempBadge(val) {
  if (val == null) return `<span class="dg-pill" data-s="unsupported">Not reported</span>`;
  const c = +val;
  const cls = c >= 85 ? "fail" : c >= 65 ? "warn" : "ok";
  return `<span class="dg-pill" data-s="${cls}"><span class="dg-mono" style="font-family:var(--mono-font,monospace)">${c.toFixed(1)}°C</span></span>`;
}

function rpmBadge(val) {
  if (val == null) return `<span class="dg-pill" data-s="unsupported">Not reported</span>`;
  return `<span class="dg-pill" data-s="ok"><span class="dg-mono" style="font-family:var(--mono-font,monospace)">${Math.round(+val)} RPM</span></span>`;
}

function thermalsCard(d) {
  const t = d.thermals || d.host?.thermals;
  if (!t) return "";
  const un = t.unsupported || [];
  const rows = [];
  if (t.cpu_cores && t.cpu_cores.length) {
    const coreStr = t.cpu_cores.map(c => `${c.core}: ${c.c.toFixed(1)}°C`).join(" · ");
    rows.push([
      "cpu",
      "CPU Cores",
      coreStr,
      tempBadge(Math.max(...t.cpu_cores.map(c => c.c)))
    ]);
  } else if (!un.includes("cpu")) {
    rows.push(["cpu", "CPU Cores", "—", `<span class="dg-pill" data-s="unsupported">Not reported</span>`]);
  }

  const COMP = [
    ["gpu", "GPU", "gpu"],
    ["soc", "SoC / Chipset", "soc"],
    ["skin", "Skin / Palm rest", "skin"],
    ["display", "Display", "display"],
    ["battery", "Battery", "battery"],
    ["ssd", "SSD", "ssd"],
  ];
  for (const [key, label, icon] of COMP) {
    const val = t[key];
    if (val != null) {
      rows.push([icon, label, `${val.toFixed(1)}°C`, tempBadge(val)]);
    } else if (!un.includes(key)) {
      rows.push([icon, label, "—", `<span class="dg-pill" data-s="unsupported">Not reported</span>`]);
    }
  }

  if (t.fans && t.fans.length) {
    for (const f of t.fans) {
      rows.push(["fan", f.name || "Fan", `${f.rpm} RPM`, rpmBadge(f.rpm)]);
    }
  } else if (!un.includes("fans")) {
    rows.push(["fan", "Fans", "Fanless", `<span class="dg-pill" data-s="ok">Passive</span>`]);
  }

  return `<div class="dg-card dg-c-therm"><div class="dg-head"><h3>Thermals & Fans</h3><span class="dg-note">${esc(t.source || "probes")}</span></div><div class="dg-list">${rows.map(([i, l, v, badge]) =>
    `<div class="dg-li"><span class="dg-ico">${ic(i === "fan" ? "pulse" : "thermo")}</span><span class="dg-li-l">${l}<small>${esc(v)}</small></span>${badge}</div>`).join("")}</div></div>`;
}

let diagEl = null;
function paintDiag() {
  if (!diagEl) return;
  const d = dg.data;
  if (!dg.tick) dg.tick = setInterval(() => { if (!diagEl?.isConnected) { clearInterval(dg.tick); dg.tick = 0; return; } if (document.hidden || !dg.data) return; const s = diagEl.querySelector(".dg-stamp"); if (s) s.textContent = `Sampled ${ago(dg.data.sampled_at)}`; }, 1000);
  const head = `<div class="dg-top"><div><p>What Subway costs this Mac, and whether the probes behind these numbers are working.</p></div>
    <div class="dg-actions">${d ? `<span class="dg-pill big" data-s="${d.healthy ? "ok" : "fail"}">${ic(d.healthy ? "check" : "x", 14)}${d.healthy ? "Healthy" : "Issues found"}</span>` : ""}
    <button type="button" class="dg-btn" data-live aria-pressed="${dg.live}"><span class="dg-dot"></span>${dg.live ? "Live" : "Paused"}</button>
    <button type="button" class="dg-btn" data-refresh aria-busy="${dg.loading}" ${dg.loading ? "disabled" : ""}>${ic("refresh", 14)}Refresh</button></div></div>
    <div class="dg-stamp">${d ? `Sampled ${ago(d.sampled_at)}` : ""}</div>`;
  if (!d) {
    diagEl.innerHTML = head + (dg.error ? `<div class="dg-card dg-err" role="alert">${ic("warn", 18)}<span>Couldn't run diagnostics: ${esc(dg.error)}</span></div>`
      : `<div class="dg-card dg-empty">${ic("pulse", 18)}<span>Running the probes…</span></div>`);
    return;
  }
  const hist = history();
  diagEl.innerHTML = head + (dg.error ? `<div class="dg-card dg-err" role="alert">${ic("warn", 18)}<span>Last refresh failed: ${esc(dg.error)}. Showing the previous sample.</span></div>` : "")
    + tiles(d, hist) + overhead(d) + timeline(hist) + processes(d) + hostCard(d) + thermalsCard(d) + collectionCard(d) + failuresCard()
    + governorCard() + weightsCard();
  const slot = diagEl.querySelector(".dg-chart-slot");
  if (slot && tlRows.length) {
    if (!dg.tl) dg.tl = shadowHost("us-hud dg-bars");
    const { host, root } = dg.tl;
    if (host.parentNode !== slot) slot.replaceChildren(host);
    [...root.children].forEach((n) => { if (n.tagName !== "STYLE") n.remove(); });  // :scope matches nothing in a shadow root, so old charts piled up.
    root.append(barChart({ id: "dg-tl", orientation: "vertical", rows: tlRows, max: tlMax, format: (v) => cpu(v), animateKey: String(dg.win), tooltip: (r) => h("div", {}, h("b", {}, r.label + " · " + r.display), h("div", {}, r.sub)), emptyText: "Collecting samples…" }));
  }
}
function onDiagClick(e) {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.win) { dg.win = +b.dataset.win; paintDiag(); }
  else if (b.dataset.view) { dg.view = b.dataset.view; paintDiag(); }
  else if ("wg" in b.dataset) { dg.weightsOpen = !dg.weightsOpen; paintDiag(); }
  else if ("refresh" in b.dataset) loadDiag(true);
  else if ("live" in b.dataset) { dg.live = !dg.live; schedule(); paintDiag(); }
}
function schedule() {
  clearInterval(dg.timer); dg.timer = 0;
  if (dg.es) { dg.es.close(); dg.es = null; }
  if (!dg.live || !diagEl?.isConnected) return;
  if (typeof EventSource === "undefined") {
    dg.timer = setInterval(() => { if (!diagEl?.isConnected) { clearInterval(dg.timer); dg.timer = 0; return; } if (!document.hidden) loadDiag(); }, STEP * 1000);
    return;
  }
  const es = new EventSource("/api/diagnostics/stream");
  dg.es = es;
  es.addEventListener("diag", (ev) => {
    if (!diagEl?.isConnected) { schedule(); return; }
    try {
      const d = JSON.parse(ev.data);
      dg.data = d; dg.error = ""; dg.loading = false;
      const hist = Array.isArray(d?.history) ? d.history : null;
      if (!hist && d && !dg.local.some((x) => x?.t === d.t)) { dg.local.push(d); if (dg.local.length > 720) dg.local.shift(); }
      paintDiag();
      loadDiagExtras().then((fresh) => { if (fresh && diagEl?.isConnected) paintDiag(); });
    } catch { /* malformed sample: ignore */ }
  });
  es.onerror = () => {
    if (es.readyState === 2 && diagEl?.isConnected) { // closed: fall back to polling
      dg.es = null;
      dg.timer = setInterval(() => { if (!diagEl?.isConnected) { clearInterval(dg.timer); dg.timer = 0; return; } if (!document.hidden) loadDiag(); }, STEP * 1000);
    }
  };
}

let pushBound = false;
function bindPush() {
  if (pushBound) return;
  pushBound = true;
  window.addEventListener("subway:push", (e) => {
    const types = Array.isArray(e?.detail?.types) ? e.detail.types : e?.detail?.type ? [e.detail.type] : [];
    const [r, sub1] = (location.hash.slice(1) || "home").split("/");
    if (r !== ROUTE) return;
    const sub = sub1 === "tokens" ? "stats" : sub1;
    if (sub === "diagnostics") {
      if (types.includes("worker") || types.includes("workers") || types.includes("worker_status")) loadDigest();
      return;
    }
    if (sub === "limits" || sub === "models" || sub === "budgets" || sub === "ledger") {
      if (types.includes("usage") || types.includes("status")) mount();
    }
  });
}
bindPush();

/* ---------- page ---------- */
const CSS = `
:root{--ring-session:#F5C518;--ring-weekly:#5BB8E8;--series-2:#1c1c1e;--series-3:#9a9aa0}
.us-wrap{display:flex;flex-direction:column;gap:16px;margin-top:16px;min-width:0}
.us-tabs{display:flex;gap:4px;padding:4px;border:1px solid var(--hair);border-radius:var(--radius);background:var(--surface);width:max-content;max-width:100%;overflow-x:auto;position:sticky;top:8px;z-index:3}
.us-tabs a{padding:7px 14px;border-radius:8px;color:var(--muted);text-decoration:none;font-size:13px;font-weight:500;white-space:nowrap}
.us-tabs a:hover{color:var(--ink)}
.us-tabs a[aria-current="page"]{background:var(--sky-chip-hi);color:var(--sky-ink)}
.us-sec{scroll-margin-top:64px;min-width:0}
.us-sec>h2{font:500 22px/1.2 "Newsreader",Georgia,serif;color:var(--ink);margin:0 0 4px}
.us-sec>p{margin:0 0 14px;color:var(--muted);font-size:14px}
.us-hud{min-height:120px;opacity:0;transition:opacity .2s}.us-hud.ready{opacity:1}
#dg{display:flex;flex-direction:column;gap:14px;color:var(--ink)}
.dg-i{flex:none;display:block}
.dg-top{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;justify-content:space-between}
.dg-top h2{font:500 22px/1.2 "Newsreader",Georgia,serif;margin:0 0 4px}.dg-top p{margin:0;color:var(--muted);font-size:14px;max-width:56ch}
.dg-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.dg-stamp{font:12px "JetBrains Mono",monospace;color:var(--muted);margin-top:-6px}
.dg-btn{display:inline-flex;align-items:center;gap:6px;height:34px;padding:0 12px;border:1px solid var(--hair);border-radius:var(--radius);background:var(--surface);color:var(--ink);font:500 13px "Instrument Sans",sans-serif;cursor:pointer}
.dg-btn:hover{background:var(--cloud)}.dg-btn:focus-visible,.dg-seg button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.dg-btn[aria-busy="true"] .dg-i{animation:dgspin 1s linear infinite}@keyframes dgspin{to{transform:rotate(360deg)}}
.dg-dot{width:var(--dot);height:var(--dot);border-radius:50%;background:#9AA8A9}.dg-btn[aria-pressed="true"] .dg-dot{background:#2E9E6A;box-shadow:0 0 0 3px rgba(46,158,106,.18)}
.dg-card{background:var(--surface);border:1px solid var(--hair);border-radius:var(--radius);padding:16px;min-width:0}
.dg-head{display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;margin-bottom:12px}
.dg-head h3{margin:0;font:600 14px "Instrument Sans",sans-serif;margin-right:auto}
.dg-note{color:var(--muted);font-size:12px}
.dg-head .dg-note{order:2;width:100%}
.dg-tiles{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.dg-tile{background:var(--surface);border:1px solid var(--hair);border-radius:var(--radius);padding:12px 12px 8px;display:flex;flex-direction:column;gap:2px;min-width:0}
.dg-tile-h{display:flex;align-items:center;gap:8px;color:var(--muted);font-size:12px;font-weight:500}
.dg-ico{display:inline-grid;place-items:center;width:28px;height:28px;border-radius:8px;background:var(--sky-chip);color:var(--sky-ink);flex:none}
.dg-tile .dg-ico{color:var(--c);background:color-mix(in srgb,var(--c) 12%,var(--surface))}
.dg-big{font:500 22px/1.15 "JetBrains Mono",monospace;margin-top:8px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dg-sub{color:var(--muted);font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dg-spark-wrap{position:relative;width:100%;height:36px;margin-top:6px}
.dg-spark{width:100%;height:36px;display:block}
.dg-dot{position:absolute;width:var(--dot);height:var(--dot);border-radius:50%;background:currentColor;transform:translate(-50%,-50%);box-shadow:0 0 0 2px var(--surface)}
.dg-dot::after{content:"";position:absolute;inset:0;border-radius:50%;border:1.5px solid currentColor;animation:dgpulse 1.5s ease-out infinite}
@keyframes dgpulse{from{transform:scale(1);opacity:.5}to{transform:scale(2.4);opacity:0}}
.dg-slide{animation:dgslide .6s cubic-bezier(.2,.8,.2,1)} @keyframes dgslide{from{transform:translateX(calc(100% / 36))}to{transform:none}}
@media (prefers-reduced-motion: reduce){.dg-dot::after{animation:none}.dg-slide{animation:none}}
.dg-row2{display:grid;gap:12px}
.dg-lab{font-size:12px;color:var(--muted);margin-bottom:6px}
.dg-split{display:flex;height:12px;border-radius:999px;overflow:hidden;background:var(--cloud);gap:2px}
.dg-split span{min-width:0}.dg-split .rest{background:var(--hair)}
.dg-legend{display:grid;gap:8px;margin-top:14px}
.dg-lg{display:flex;align-items:center;gap:8px;font-size:13px;min-width:0}
.dg-lg i{width:10px;height:10px;border-radius:3px;flex:none}.dg-lg b{font-weight:500}
.dg-lg span{margin-left:auto;font:12px "JetBrains Mono",monospace;color:var(--muted);white-space:nowrap}
.dg-seg{display:inline-flex;padding:3px;gap:2px;border:1px solid var(--hair);border-radius:10px;background:var(--cloud)}
.dg-seg button{display:inline-flex;align-items:center;gap:5px;border:0;background:none;padding:5px 10px;border-radius:8px;font:500 12px "Instrument Sans",sans-serif;color:var(--muted);cursor:pointer;min-height:28px}
.dg-seg button[aria-pressed="true"]{background:var(--surface);color:var(--ink);box-shadow:0 1px 2px color-mix(in srgb,var(--ink) 8%,transparent)}
.dg-bars{min-height:180px}
.dg-empty{display:flex;align-items:center;gap:10px;color:var(--muted);font-size:13px;padding:18px 4px;justify-content:center;text-align:left;width:100%}
.dg-err{display:flex;gap:10px;align-items:center;color:#9A3B2E;border-color:#EBC9C0;background:#FBF3F0}
.dg-table{display:flex;flex-direction:column;font-size:13px;overflow-x:auto}
.dg-tr{display:grid;grid-template-columns:minmax(0,1fr) 72px 64px;gap:10px;align-items:center;padding:8px 4px;border-top:1px solid var(--cloud);min-width:0}
.dg-tr>span:nth-child(2),.dg-tr>span:nth-child(5){display:none}
.dg-th{border-top:0;color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.06em;padding-top:0}
.dg-proc{display:flex;flex-direction:column;min-width:0;padding-left:calc(var(--d) * 16px);position:relative}
.dg-proc b{font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dg-proc small{color:var(--muted);font:11px "JetBrains Mono",monospace;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dg-elbow{position:absolute;left:calc(var(--d) * 16px - 12px);top:2px;width:8px;height:10px;border-left:1.5px solid var(--hair);border-bottom:1.5px solid var(--hair);border-bottom-left-radius:4px}
.dg-chip{font-style:normal;font-size:11px;padding:2px 8px;border-radius:999px;color:var(--c);background:color-mix(in srgb,var(--c) 12%,var(--surface));white-space:nowrap}
.dg-num{font:12px "JetBrains Mono",monospace;text-align:right;white-space:nowrap;display:flex;align-items:center;gap:6px;justify-content:flex-end}
.dg-num.dim{color:var(--muted)}
.dg-meter{display:none;width:44px;height:4px;border-radius:2px;background:var(--cloud);overflow:hidden}.dg-meter b{display:block;height:100%;background:var(--accent)}
.dg-pair{display:grid;gap:14px}
.dg-list{display:flex;flex-direction:column}
.dg-li{display:flex;align-items:center;gap:10px;padding:9px 0;border-top:1px solid var(--cloud);min-width:0}.dg-li:first-child{border-top:0}
.dg-li-l{display:flex;flex-direction:column;min-width:0;flex:1;font-size:13px}
.dg-li-l small{color:var(--muted);font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dg-li-v{font:12px "JetBrains Mono",monospace;color:var(--ink);text-align:right;max-width:40%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.dg-pill{display:inline-flex;align-items:center;gap:4px;padding:3px 8px;border-radius:999px;font:600 10.5px "Instrument Sans",sans-serif;letter-spacing:.05em;text-transform:uppercase;white-space:nowrap;flex:none}
.dg-pill.big{font-size:12px;padding:6px 12px;letter-spacing:.03em}
.dg-pill[data-s="ok"]{color:#1E7A52;background:#E3F3EA}.dg-pill[data-s="warn"]{color:#8A6100;background:#FBF0D6}
.dg-pill[data-s="fail"]{color:#A23A2C;background:#F9E3DE}.dg-pill[data-s="unsupported"]{color:#5E7275;background:var(--cloud)}
.dg-fail .dg-ico[data-s="fail"]{color:#A23A2C;background:#F9E3DE}.dg-fail .dg-ico[data-s="warn"]{color:#8A6100;background:#FBF0D6}
.dg-li-l b{font-weight:600}
.dg-count{font:500 13px "JetBrains Mono",monospace;color:var(--ink)}
@media (min-width:640px){
  .dg-tiles{grid-template-columns:repeat(3,minmax(0,1fr))}
  .dg-row2{grid-template-columns:1fr 1fr}
  .dg-legend{grid-template-columns:repeat(3,minmax(0,1fr))}.dg-lg{flex-wrap:wrap}.dg-lg span{margin-left:18px;width:100%}
  .dg-head .dg-note{order:0;width:auto}
  .dg-tr{grid-template-columns:minmax(0,1fr) 120px 110px 80px 64px}
  .dg-tr>span:nth-child(2),.dg-tr>span:nth-child(5){display:block}.dg-tr>span.dg-num:nth-child(5){display:flex}
  .dg-meter{display:block}
}
@media (min-width:1024px){
  .dg-tiles{grid-template-columns:repeat(6,minmax(0,1fr))}
  /* One viewport: tiles; overhead + timeline; processes + host + probes; failures in two columns. */
  #dg{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:14px}
  #dg>*{grid-column:1/-1}
  #dg>.dg-c-over{grid-column:span 4}#dg>.dg-c-time{grid-column:span 8}
  #dg>.dg-c-proc{grid-column:span 6}#dg>.dg-c-host,#dg>.dg-c-coll{grid-column:span 3}
  .dg-c-over .dg-row2{grid-template-columns:1fr}.dg-c-over .dg-legend{grid-template-columns:1fr}.dg-c-over .dg-lg{flex-wrap:nowrap}.dg-c-over .dg-lg span{margin-left:auto;width:auto}
  .dg-c-proc .dg-table{max-height:280px;overflow:auto}
  .dg-c-proc .dg-th{position:sticky;top:0;background:var(--surface);z-index:1}
  .dg-c-fail .dg-list{display:grid;grid-template-columns:1fr 1fr;column-gap:28px}
  .dg-c-fail .dg-li:nth-child(2){border-top:0}
}
body.on-usage .us-sec{min-height:0}
@media (prefers-reduced-motion:reduce){.dg-btn[aria-busy="true"] .dg-i{animation:none}.us-hud{transition:none}}
`;

/* Models leaderboard + budget editor: plain hud_next DOM, same tokens as the rest of the page. */
const MD_CSS = `.md{display:flex;flex-direction:column;gap:12px;min-width:0}
.md-head{display:flex;flex-wrap:wrap;align-items:flex-end;justify-content:space-between;gap:10px}
.md-head h2{margin:0;font:500 22px/1.2 "Newsreader",Georgia,serif;color:var(--ink)}
.md-sub{margin:2px 0 0;font-size:12px;color:var(--muted);display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.md-badge{display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;font-size:10.5px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;white-space:nowrap}
.md-stale{color:#8A6100;background:#FBF0D6}
.md-warn{color:#8A6100;background:#FBF0D6}
.md-bad{color:#A23A2C;background:#F9E3DE}
.md-tag{display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;font-size:11px;color:var(--muted);background:var(--cloud);white-space:nowrap}
.md-note{margin:0;font-size:12px;color:var(--muted)}
.md-btn{display:inline-flex;align-items:center;gap:6px;height:34px;padding:0 12px;border:1px solid var(--hair);border-radius:var(--radius);background:var(--surface);color:var(--ink);font:500 13px "Instrument Sans",system-ui,sans-serif;cursor:pointer}
.md-btn:hover{background:var(--cloud)}
.md-btn:focus-visible,.md-axes button:focus-visible,.bd-input:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.md-btn[aria-busy="true"]{opacity:.7;cursor:progress}
.md-btn[aria-pressed="true"]{background:var(--sky-chip-hi);color:var(--sky-ink)}
.md-axes{display:flex;gap:4px;padding:4px;border:1px solid var(--hair);border-radius:var(--radius);background:var(--surface);overflow-x:auto;max-width:100%}
.md-axes button{border:0;background:none;padding:6px 10px;border-radius:8px;font:500 12px "Instrument Sans",system-ui,sans-serif;color:var(--muted);cursor:pointer;white-space:nowrap}
.md-axes button:hover{color:var(--ink)}
.md-axes button[aria-pressed="true"]{background:var(--sky-chip-hi);color:var(--sky-ink)}
.md-filter{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.md-search{height:34px;min-width:160px;flex:1 1 220px;max-width:320px;padding:0 10px;border:1px solid var(--hair);border-radius:var(--radius);background:var(--surface);color:var(--ink);font:400 13px "Instrument Sans",system-ui,sans-serif}
.md-scroll{overflow:auto;border:1px solid var(--hair);border-radius:var(--radius);background:var(--surface);max-width:100%}
.md-table{width:100%;border-collapse:collapse;font-size:13px;min-width:760px}
.md-table th,.md-table td{padding:8px 10px;border-bottom:1px solid var(--hair);text-align:left;white-space:nowrap}
.md-table thead th{position:sticky;top:0;z-index:1;background:var(--surface);font-size:10.5px;font-weight:600;letter-spacing:.05em;text-transform:uppercase;color:var(--muted)}
.md-table tbody tr:last-child td{border-bottom:0}
.md-table .num{text-align:right;font:12px "JetBrains Mono",ui-monospace,monospace;font-variant-numeric:tabular-nums}
.md-rank{width:34px;color:var(--muted);font:12px "JetBrains Mono",ui-monospace,monospace}
.md-val{font-weight:600}
.md-model{display:flex;align-items:center;gap:8px;min-width:0}
.md-swatch{width:8px;height:8px;border-radius:2px;flex:none}
.md-model b{font-weight:500;max-width:280px;overflow:hidden;text-overflow:ellipsis}
.md-cell-badges{display:inline-flex;gap:4px;flex-wrap:wrap}
.md-prov{color:var(--muted);font-size:12px}
.md-empty{padding:18px;text-align:center;color:var(--muted);font-size:13px}
@media (max-width:700px){.md-table .md-hide-sm{display:none}}

.bd{display:grid;gap:14px;min-width:0}
.bd-cards{display:grid;gap:14px;min-width:0}
.bd-card{background:var(--surface);border:1px solid var(--hair);border-radius:var(--radius);padding:14px 16px;min-width:0}
.bd-head{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:8px;margin-bottom:10px}
.bd-head h3{margin:0;font-size:14px;font-weight:600;color:var(--ink)}
.bd-note{margin:0;font-size:12px;color:var(--muted)}
.bd-list{display:grid;gap:12px}
.bd-row{display:grid;grid-template-columns:minmax(130px,1.2fr) minmax(80px,auto) minmax(150px,auto);gap:10px 12px;align-items:center;padding-top:10px;border-top:1px solid var(--hair);min-width:0}
.bd-row:first-child{border-top:0;padding-top:0}
.bd-name{display:flex;flex-direction:column;min-width:0}
.bd-name b{font-size:13px;font-weight:500;color:var(--ink)}
.bd-name small{font:11px "JetBrains Mono",ui-monospace,monospace;color:var(--muted);font-variant-numeric:tabular-nums}
.bd-bar{height:6px;margin-top:5px;border-radius:999px;background:var(--cloud);overflow:hidden}
.bd-fill{height:100%;border-radius:999px;background:var(--accent);transition:width .2s ease}
.bd-status{display:flex;flex-direction:column;gap:4px;align-items:flex-start;min-width:0}
.bd-pct{font:600 13px "JetBrains Mono",ui-monospace,monospace;color:var(--ink);font-variant-numeric:tabular-nums}
.bd-form{display:flex;gap:6px;align-items:center;justify-self:end;flex-wrap:wrap}
.bd-input{height:32px;width:112px;padding:0 8px;border:1px solid var(--hair);border-radius:8px;background:var(--ground);color:var(--ink);font:12px "JetBrains Mono",ui-monospace,monospace;font-variant-numeric:tabular-nums}
.bd-select{height:32px;padding:0 6px;border:1px solid var(--hair);border-radius:8px;background:var(--ground);color:var(--ink);font:12px "Instrument Sans",system-ui,sans-serif}
.bd-switch{grid-column:1/-1;justify-self:start;gap:4px}
.bd-switch-input{width:64px}
.bd-btn{height:32px;padding:0 11px;border:1px solid var(--hair);border-radius:8px;background:var(--surface);color:var(--ink);font:500 12px "Instrument Sans",system-ui,sans-serif;cursor:pointer}
.bd-btn:hover{background:var(--cloud)}
.bd-bars{display:flex;align-items:flex-end;gap:2px;height:110px;padding-top:4px}
.bd-col{flex:1 1 0;display:flex;flex-direction:column;justify-content:flex-end;height:100%;min-width:0}
.bd-col i{display:block;background:var(--accent);border-radius:2px 2px 0 0;min-height:1px}
.bd-col:hover i{background:var(--sky-ink)}
.bd-axis{display:flex;justify-content:space-between;gap:8px;margin-top:6px;font:11px "JetBrains Mono",ui-monospace,monospace;color:var(--muted)}
.bd-legend{display:flex;flex-wrap:wrap;gap:6px 16px;margin-top:10px}
.bd-lg{display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--muted);white-space:nowrap}
.bd-lg i{width:8px;height:8px;border-radius:2px;flex:none}
.bd-lg b{color:var(--ink);font-weight:500}
.bd-cop-row{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:baseline;padding-top:8px;border-top:1px solid var(--hair);min-width:0}
.bd-cop-row:first-child{border-top:0;padding-top:0}
.bd-cop-day{font:12px "JetBrains Mono",ui-monospace,monospace;color:var(--ink);font-variant-numeric:tabular-nums}
.bd-cop-n{font-size:12px;color:var(--muted)}
.bd-cop-files{display:flex;flex-wrap:wrap;gap:4px;min-width:0}
.bd-cop-files .md-tag{font:11px "JetBrains Mono",ui-monospace,monospace;overflow:hidden;text-overflow:ellipsis;max-width:100%}
@media (min-width:900px){
  .bd-cards{grid-template-columns:minmax(0,3fr) minmax(0,2fr)}
  .bd-cards>.bd-card:first-child{grid-row:span 2}
}
@media (prefers-reduced-motion:reduce){.bd-fill{transition:none}}`;

/* Diagnostics cards added natively: governor/budget guard and learned routing weights. */
const DGX_CSS = `.dg-gov{display:flex;align-items:center;gap:8px;min-width:110px;flex:none}
.dg-gov .dg-meter{display:block;width:64px;height:4px;border-radius:2px;background:var(--cloud);overflow:hidden}
.dg-gov em{font:11px "JetBrains Mono",ui-monospace,monospace;color:var(--muted);font-style:normal;font-variant-numeric:tabular-nums}
.dg-subhead{font-size:10.5px;font-weight:600;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:14px 0 0}
.dg-wt-scroll{overflow:auto;max-height:320px;margin-top:2px}
.dg-wt{width:100%;border-collapse:collapse;font-size:12px;min-width:560px}
.dg-wt th,.dg-wt td{padding:7px 8px;text-align:left;white-space:nowrap;border-bottom:1px solid var(--cloud)}
.dg-wt thead th{position:sticky;top:0;background:var(--surface);z-index:1;font-size:10.5px;font-weight:600;letter-spacing:.05em;text-transform:uppercase;color:var(--muted)}
.dg-wt tbody tr:last-child td{border-bottom:0}
.dg-wt td.num,.dg-wt th.num{text-align:right;font-family:"JetBrains Mono",ui-monospace,monospace;font-variant-numeric:tabular-nums}
.dg-wt-route{display:flex;flex-direction:column;min-width:0}
.dg-wt-route small{font-size:11px;color:var(--muted)}
@media (min-width:1024px){
  #dg>.dg-c-gov{grid-column:span 5}
  #dg>.dg-c-weights{grid-column:span 7}
}`;

function ensureCss(id, css) {
  if (document.getElementById(id)) return;
  document.head.append(Object.assign(document.createElement("style"), { id, textContent: css }));
}
ensureCss("md-css", MD_CSS);
ensureCss("dgx-css", DGX_CSS);

let wrap = null;
function closeDiagStream() {
  if (dg.es) { try { dg.es.close(); } catch (_) {} dg.es = null; }
  clearInterval(dg.timer); dg.timer = 0;
}
function unmount() {
  document.body.classList.remove("on-usage");
  closeDiagStream();
  wrap?.remove(); wrap = null; diagEl = null; schedule();
}
/* ---------- Tokens: what code packets, skeletons and symbol reads saved ---------- */
const TK_KINDS = { packet: ["Code packets", "#D4A64A"], skel: ["Skeletons", "#B8892E"], read_symbol: ["read_symbol", "#74A5A9"], read_outline: ["read_outline", "#2C86B0"] };
const TK_RANGES = [[7, "7 days"], [30, "30 days"], [90, "90 days"]];
const tk = { days: 7 };
const tnum = (n) => { n = Number(n) || 0; return n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e4 ? Math.round(n / 1e3) + "K" : n >= 1e3 ? (n / 1e3).toFixed(1) + "K" : String(n); };
const TK_CSS = `.tk{display:grid;gap:16px}
.tk-head{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px}
.tk-head h2{margin:0;font-size:15px;font-weight:600;color:var(--ink)}
.tk-head p{margin:2px 0 0;font-size:12px;color:var(--muted)}
.tk-range{display:flex;gap:4px;padding:3px;border:1px solid var(--hair);border-radius:10px}
.tk-range button{all:unset;cursor:pointer;padding:5px 11px;border-radius:7px;font-size:12px;color:var(--muted)}
.tk-range button[aria-pressed="true"]{background:color-mix(in srgb,var(--ochre) 16%,transparent);color:var(--ochre)}
.tk-range button:focus-visible{outline:2px solid var(--ochre);outline-offset:1px}
.tk-tiles{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.tk-tile{border:1px solid var(--hair);border-radius:12px;padding:12px 14px;background:var(--surface);min-width:0}
.tk-tile b{display:block;font-size:22px;font-weight:600;color:var(--ink);font-variant-numeric:tabular-nums}
.tk-tile.gold b{color:var(--ochre)}
.tk-tile span{font-size:12px;color:var(--muted)}
.tk-card{border:1px solid var(--hair);border-radius:12px;padding:14px;background:var(--surface);min-width:0}
.tk-card h3{margin:0 0 10px;font-size:13px;font-weight:600;color:var(--ink)}
.tk-note{font-size:12px;color:var(--muted);margin:0}
@media (min-width:768px){.tk-tiles{grid-template-columns:repeat(4,minmax(0,1fr))}.tk-two{display:grid;grid-template-columns:3fr 2fr;gap:16px}}`;

async function tokensSection(slot) {
  const { host, root } = shadowHost("us-hud");
  slot.replaceChildren(host);
  root.append(h("style", {}, TK_CSS));
  const box = h("div", { class: "tk" }, h("div", { class: "empty" }, "Loading token savings…"));
  root.append(box);
  let d;
  try {
    const r = await fetch(`/api/token_savings?days=${tk.days}`, { cache: "no-store" });
    if (!r.ok) throw new Error(r.status === 404 ? "the HUD doesn't have /api/token_savings yet (restart it)" : "HTTP " + r.status);
    d = await r.json();
  } catch (e) {
    box.replaceChildren(h("div", { class: "empty" }, `Couldn't load token savings: ${e.message || e}`));
    return;
  }
  const today = d.today || {}, range = d.range || {};
  const uses = Object.values(range.kinds || {}).reduce((s, k) => s + (k.uses || 0), 0);
  const rangeBtns = h("div", { class: "tk-range", role: "group", "aria-label": "Range" },
    ...TK_RANGES.map(([n, l]) => h("button", { type: "button", "aria-pressed": String(n === tk.days), on: { click: () => { tk.days = n; tokensSection(slot); } } }, l)));
  const tile = (v, l, gold) => h("div", { class: "tk-tile" + (gold ? " gold" : "") }, h("b", {}, v), h("span", {}, l));
  const tiles = h("div", { class: "tk-tiles" },
    tile(tnum(today.saved_tokens), "saved today", true),
    tile(tnum(range.saved_tokens), `saved, last ${tk.days} days`),
    tile((range.saved_pct || 0) + "%", "less than reading whole files"),
    tile(tnum(uses), "packets and reads"));
  const series = Array.isArray(range.series) ? range.series : null;
  const daily = h("div", { class: "tk-card" }, h("h3", {}, "Saved per day"),
    !series ? h("p", { class: "tk-note" }, "The per-day chart appears once the backend sends a daily series.")
      : barChart({ id: "tk-daily", orientation: "vertical", animateKey: String(tk.days),
          rows: series.map((p) => ({ id: p.day, label: p.day.slice(5), value: p.saved_tokens, display: tnum(p.saved_tokens) + " saved", color: "#D4A64A", sub: tnum(p.sent_tokens) + " sent" })),
          format: tnum, tooltip: (row) => h("div", {}, h("b", {}, row.id + " · " + row.display), h("div", {}, row.sub)),
          emptyText: "Nothing counted yet.", ariaLabel: "Tokens saved per day" }));
  const kinds = Object.entries(range.kinds || {}).sort((a, b) => (b[1].saved_tokens || 0) - (a[1].saved_tokens || 0));
  const byKind = h("div", { class: "tk-card" }, h("h3", {}, "By kind"),
    !kinds.length ? h("p", { class: "tk-note" }, "Nothing counted yet. Savings show up as workers get code packets and chats use read_symbol or read_outline.")
      : barChart({ id: "tk-kinds", orientation: "horizontal", animateKey: String(tk.days),
          rows: kinds.map(([k, v]) => ({ id: k, label: (TK_KINDS[k] || [k])[0], value: v.saved_tokens || 0, display: tnum(v.saved_tokens) + " saved", color: (TK_KINDS[k] || [0, "#D4A64A"])[1], sub: `${v.uses} uses · ${tnum(v.sent_tokens)} sent of ${tnum(v.raw_tokens)}` })),
          format: tnum, tooltip: (row) => h("div", {}, h("b", {}, row.label + " · " + row.display), h("div", {}, row.sub)),
          ariaLabel: "Tokens saved by kind" }));
  box.replaceChildren(
    h("div", { class: "tk-head" }, h("div", {}, h("h2", {}, "Token savings"), h("p", {}, "Estimated as characters ÷ 4, versus reading the whole files.")), rangeBtns),
    tiles, h("div", { class: "tk-two" }, daily, byKind));
}

/* Paid by: who asked for cross-station work and whose account ran it (GET /api/usage/ledger). */
async function ledgerSection(slot) {
  slot.innerHTML = `<p class="us-note">Loading…</p>`;
  let d;
  try {
    const r = await fetch("/api/usage/ledger", { cache: "no-store" });
    d = await r.json();
    if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
  } catch (e) { slot.innerHTML = `<p class="us-note">Couldn't load the ledger: ${esc(e.message || e)}</p>`; return; }
  const rows = (d.groups || []).slice().sort((a, b) => (b.tokens || 0) - (a.tokens || 0));
  const head = `<h2>Paid by</h2><p class="us-note">Who asked for each piece of work, and whose account ran it.</p>`;
  if (!rows.length) { slot.innerHTML = head + `<p class="us-note">No cross-station work recorded yet. Workers run for or on linked stations show here.</p>`; return; }
  const n = (v) => Number(v || 0).toLocaleString();
  slot.innerHTML = head + `<div class="lg-scroll"><table class="lg-table"><thead><tr><th scope="col">Requested by</th><th scope="col">Paid by</th><th scope="col">Provider</th><th scope="col" class="num">Workers</th><th scope="col" class="num">Tokens</th></tr></thead><tbody>${
    rows.map((g) => `<tr><td>${esc(g.requested_by || "—")}</td><td>${esc(g.paid_by || "—")}</td><td>${esc(g.provider || "—")}</td><td class="num">${n(g.count)}</td><td class="num">${n(g.tokens)}</td></tr>`).join("")
  }</tbody><tfoot><tr><th scope="row" colspan="3">Total</th><td class="num">${n(d.count)}</td><td class="num">${n(d.total_tokens)}</td></tr></tfoot></table></div>`;
}
const LG_CSS = `.lg-scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
.lg-table{width:100%;min-width:520px;border-collapse:collapse;font-size:14px}
.lg-table th,.lg-table td{text-align:left;padding:10px 12px;border-bottom:1px solid var(--hair);white-space:nowrap}
.lg-table thead th{font-size:12px;font-weight:600;color:var(--muted)}
.lg-table .num{text-align:right;font-variant-numeric:tabular-nums}
.lg-table tfoot th,.lg-table tfoot td{font-weight:600;border-bottom:0}`;
if (!document.getElementById("lg-css")) document.head.append(Object.assign(document.createElement("style"), { id: "lg-css", textContent: LG_CSS }));

/* Work: what got done, as numbers (GET /api/usage/work?days=N). Computed from git and worker records on open. */
async function workSection(slot, days = 1) {
  slot.innerHTML = `<p class="us-note">Loading…</p>`;
  let d;
  try {
    const r = await fetch(`/api/usage/work?days=${days}`, { cache: "no-store" });
    d = await r.json();
    if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
  } catch (e) { slot.innerHTML = `<p class="us-note">Couldn't load work metrics: ${esc(e.message || e)}</p>`; return; }
  const n = (v) => Number(v || 0).toLocaleString();
  const w = d.workers || {};
  const tile = (label, value, note) => `<div class="wk-tile"><div class="wk-v">${value}</div><div class="wk-l">${esc(label)}</div>${note ? `<div class="wk-n">${esc(note)}</div>` : ""}</div>`;
  const ranges = [[1, "Today"], [7, "7 days"], [30, "30 days"]].map(([v, l]) =>
    `<button type="button" class="wk-r" data-days="${v}" aria-pressed="${String(v === days)}">${l}</button>`).join("");
  const prov = Object.entries(d.by_provider || {}).sort((a, b) => (b[1].added || 0) - (a[1].added || 0));
  const types = Object.entries(d.by_type || {}).sort((a, b) => (b[1].lines || 0) - (a[1].lines || 0));
  slot.innerHTML = `<div class="wk-head"><div><h2>Work done</h2><p class="us-note">From git and worker records, worked out when you open this page.</p></div><div class="wk-rs" role="group" aria-label="Range">${ranges}</div></div>
<div class="wk-tiles">${tile("Commits", n(d.commits), `${n(d.merges)} merges`)}${tile("Lines", `+${n(d.lines_added)} <span class="wk-minus">−${n(d.lines_removed)}</span>`)}${tile("Files touched", n(d.files_touched))}${tile("Tasks done", n(d.tasks_done), `${n(d.tasks_open)} open`)}${tile("Workers finished", n(w.completed), `${n(w.stopped)} stopped · ${n(w.failed)} failed`)}${tile("Builders with no edits", n(w.no_edit_builders), "wasted runs")}</div>
${prov.length ? `<div class="lg-scroll"><table class="lg-table"><thead><tr><th scope="col">Who</th><th scope="col" class="num">Commits</th><th scope="col" class="num">Added</th><th scope="col" class="num">Removed</th></tr></thead><tbody>${
    prov.map(([p, v]) => `<tr><td>${esc(p)}</td><td class="num">${n(v.commits)}</td><td class="num">${n(v.added)}</td><td class="num">${n(v.removed)}</td></tr>`).join("")}</tbody></table></div>` : `<p class="us-note">No commits in this range.</p>`}${types.length ? `<h3 class="wk-sub">By type of work</h3><div class="lg-scroll"><table class="lg-table"><thead><tr><th scope="col">Type of work</th><th scope="col" class="num">Workers</th><th scope="col" class="num">Lines</th><th scope="col" class="num">Landed</th><th scope="col" class="num">Not landed</th></tr></thead><tbody>${
    types.map(([t, v]) => `<tr><td>${esc(t)}</td><td class="num">${n(v.workers)}</td><td class="num">${n(v.lines)}</td><td class="num">${n(v.landed_lines)}</td><td class="num">${n(v.unlanded_lines)}</td></tr>`).join("")}</tbody></table></div>` : ""}`;
  slot.querySelectorAll(".wk-r").forEach((b) => b.addEventListener("click", () => workSection(slot, Number(b.dataset.days))));
}
const WK_CSS = `.wk-head{display:flex;flex-wrap:wrap;gap:12px;justify-content:space-between;align-items:flex-end;margin-bottom:16px}
.wk-sub{font-size:15px;margin:18px 0 8px}
.wk-rs{display:flex;gap:6px}.wk-r{font:inherit;font-size:13px;padding:6px 12px;border-radius:999px;border:1px solid var(--hair);background:transparent;color:inherit;cursor:pointer}
.wk-r[aria-pressed="true"]{background:var(--ink,#1c2b33);color:var(--paper,#fff);border-color:transparent}
.wk-tiles{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-bottom:18px}
@media (min-width:768px){.wk-tiles{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media (min-width:1200px){.wk-tiles{grid-template-columns:repeat(6,minmax(0,1fr))}}
.wk-tile{border:1px solid var(--hair);border-radius:12px;padding:12px 14px;min-width:0}
.wk-v{font-size:22px;font-weight:600;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}.wk-minus{font-size:15px;color:var(--muted)}
.wk-l{font-size:13px;margin-top:2px}.wk-n{font-size:12px;color:var(--muted);margin-top:2px}`;
if (!document.getElementById("wk-css")) document.head.append(Object.assign(document.createElement("style"), { id: "wk-css", textContent: WK_CSS }));

const TABS = [["limits", "Limits"], ["models", "Models"], ["stats", "Stats"], ["work", "Work"], ["diagnostics", "Diagnostics"], ["budgets", "Budgets"], ["ledger", "Paid by"]];
function mount() {
  unmount();
  const [r, sub1] = (location.hash.slice(1) || "home").split("/");
  if (r !== ROUTE) return;
  const sub0 = sub1 === "tokens" ? "stats" : sub1;   // old #usage/tokens links land on Stats
  const sub = TABS.some(([k]) => k === sub0) ? sub0 : "limits";
  document.body.classList.add("on-usage");
  if (!document.getElementById("us-css")) document.head.append(Object.assign(document.createElement("style"), { id: "us-css", textContent: CSS }));
  wrap = document.createElement("div");
  wrap.className = "us-wrap";
  const body = {
    limits: `<section class="us-sec"><div class="slot"></div></section>`,
    stats: `<section class="us-sec"><div class="slot"></div></section>`,
    models: `<section class="us-sec"><div class="slot"></div></section>`,
    budgets: `<section class="us-sec"><div class="slot"></div></section>`,
    tokens: `<section class="us-sec"><div class="slot"></div></section>`,
    ledger: `<section class="us-sec"><div class="slot"></div></section>`,
    work: `<section class="us-sec"><div class="slot"></div></section>`,
    diagnostics: `<section class="us-sec"><div id="dg" aria-live="polite"></div></section>`,
  }[sub];
  wrap.innerHTML = `<nav class="us-tabs" aria-label="Usage sections">${TABS.map(([k, l]) =>
    `<a href="#usage/${k}"${k === sub ? ' aria-current="page"' : ""}>${l}</a>`).join("")}</nav>${body}`;
  document.getElementById("page").append(wrap);
  if (sub === "limits") usageSection(wrap.querySelector(".slot"));
  else if (sub === "stats") statsSection(wrap.querySelector(".slot"));
  else if (sub === "models") modelsSection(wrap.querySelector(".slot"));
  else if (sub === "budgets") budgetsSection(wrap.querySelector(".slot"));
  else if (sub === "tokens") tokensSection(wrap.querySelector(".slot"));
  else if (sub === "ledger") ledgerSection(wrap.querySelector(".slot"));
  else if (sub === "work") workSection(wrap.querySelector(".slot"));
  else {
    diagEl = wrap.querySelector("#dg");
    diagEl.addEventListener("click", onDiagClick);
    paintDiag();
    loadDiag();
    if (dg.digest == null) loadDigest();
    schedule();
  }
}
document.addEventListener("page:render", mount);
// Ensure the secondary diagnostics SSE stream is closed on navigation away and on unload.
window.addEventListener("pagehide", closeDiagStream);
window.addEventListener("beforeunload", closeDiagStream);
mount();
