/* Settings > Shared MCP: the sign-in list (port of hud/mcp_signin.js) and the servers Subway lends to workers.
   Fills the [data-mcp-slot] placeholders that settings.js renders, and refills them whenever settings re-renders.
   Never shows a server's env or headers: those can hold secrets. */
import { api } from "./lib.js";

const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const say = (m, k = "info") => { try { (window.toast?.[k] || window.toast || console.log)(m); } catch (_) {} };
let pushBound = false;
const S = { signin: null, signinErr: "", hub: null, hubErr: "", busy: {}, notes: {}, urls: {}, loading: false, poll: 0, skills: null, skillsErr: "", skQ: "", skAll: false, skBy: "line", skOpen: {}, rail: null, railErr: "", railQ: "", railOpen: {}, apps: null, appsErr: "" };

async function loadApps() {
  try { S.apps = await api("/api/apps"); S.appsErr = ""; }
  catch (e) { S.appsErr = String(e.message || e); }
}

function appRows() {
  if (S.appsErr) return msgRow("Couldn't load connected apps", S.appsErr, `<button type="button" class="st-act" data-mcp-do="reload">Retry</button>`);
  if (!S.apps) return msgRow("Loading connected apps…");
  const list = Array.isArray(S.apps.apps) ? S.apps.apps : (Array.isArray(S.apps) ? S.apps : []);
  if (!list.length) return msgRow("No local app connectors available on this device.");
  return list.map((a) => {
    const id = a.id || a.name || "";
    const st = String(a.status || "");
    const connected = st === "connected";
    const unsupported = st === "unsupported";
    const dotCls = connected ? "on" : unsupported ? "" : "wait";
    const actBtn = unsupported
      ? `<span class="mcp-tag">Unsupported</span>`
      : `<button type="button" class="st-act" data-mcp-do="${connected ? "app_disconnect" : "app_connect"}" data-mcp-key="${esc(id)}"${S.busy["app:" + id] ? " disabled" : ""}>${connected ? "Disconnect" : "Connect"}</button>`;
    return `<div class="st-row"><span class="mcp-dot ${dotCls}" aria-hidden="true"></span><div class="st-body"><div class="st-label">${esc(a.name || id)}</div><div class="st-detail">${esc(a.reason || st.replace(/_/g, " ") || "Ready")}</div></div>${actBtn}</div>`;
  }).join("");
}

async function load() {
  if (S.loading) return;
  S.loading = true;
  const [a, b] = await Promise.allSettled([api("/api/mcp/connect"), api("/api/mcp/hub/servers")]);
  if (a.status === "fulfilled") { S.signin = a.value; S.signinErr = ""; } else S.signinErr = String(a.reason?.message || a.reason);
  if (b.status === "fulfilled") { S.hub = b.value; S.hubErr = ""; } else S.hubErr = String(b.reason?.message || b.reason);
  S.loading = false;
  clearTimeout(S.poll);
  if ((S.signin?.servers || []).some((s) => s.pending === "waiting") && onPage()) S.poll = setTimeout(() => load().then(fill), 8000);
}

if (!pushBound) {
  pushBound = true;
  window.addEventListener("subway:push", () => {
    if (onPage() && (S.signin?.servers || []).some((s) => s.pending === "waiting")) load().then(fill);
  });
}

async function loadSkills() {
  try { S.skills = await api("/api/skills" + (S.skAll ? "?all=1" : "")); S.skillsErr = ""; }
  catch (e) { S.skillsErr = String(e.message || e); }
}

async function loadRail() {
  try { S.rail = await api("/api/railyard?q=" + encodeURIComponent(S.railQ)); S.railErr = ""; }
  catch (e) { S.railErr = String(e.message || e); }
}

const LINE = { claude: "Claude Code", "claude-desktop": "Claude desktop", agy: "Antigravity", opencode: "OpenCode", codex: "Codex", cursor: "Cursor", copilot: "Copilot", pi: "pi", code: "VS Code", "kimi-desktop": "Kimi" };
function skillRows() {
  if (S.skillsErr) return msgRow("Couldn't load skills", S.skillsErr, `<button type="button" class="st-act" data-mcp-do="reload">Retry</button>`);
  if (!S.skills) return msgRow("Finding skills…");
  const q = S.skQ.trim().toLowerCase();
  const list = (S.skills.skills || []).filter((k) => !q || `${k.name} ${k.description}`.toLowerCase().includes(q));
  const subs = list.filter((k) => k.subway), nonSubs = list.filter((k) => !k.subway), groups = {};
  const byCat = S.skBy === "category";
  const byUseThenName = (a, b) => (Number(b.uses || 0) - Number(a.uses || 0)) || String(a.name || "").localeCompare(String(b.name || ""));
  for (const k of nonSubs) {
    const key = byCat ? (k.category || "Other") : (k.line || "other");
    (groups[key] ||= []).push(k);
  }
  for (const key of Object.keys(groups)) groups[key].sort(byUseThenName);
  const order = Object.keys(groups).sort((a, b) => groups[b].length - groups[a].length || a.localeCompare(b));
  const mostUsed = !q ? nonSubs.filter((k) => Number(k.uses || 0) > 0).sort(byUseThenName).slice(0, 8) : [];
  const skRow = (k) => {
    const uses = Number(k.uses || 0);
    const also = Array.isArray(k.also_lines) ? k.also_lines : [];
    const tags = `${k.installed ? "" : ` <span class="mcp-tag">Catalog</span>`}${k.kind && k.kind !== "skill" ? ` <span class="mcp-tag">${esc(k.kind)}</span>` : ""}${k.subway ? ` <span class="mcp-tag">${esc(LINE[k.line] || k.line || "")}</span>` : ""}${uses > 0 ? ` <span class="mcp-tag">${uses} uses</span>` : ""}${also.length ? ` <span class="mcp-tag">Also in ${esc(also.map((l) => LINE[l] || l).join(", "))}</span>` : ""}`;
    const tryBtn = k.subway ? "" : `<button type="button" class="st-act" data-mcp-do="sktry" data-mcp-key="${esc(k.name)}">Try</button>`;
    return `<div class="st-row"><span class="st-txt"><span class="st-label">${esc(k.name)}${tags}</span>${k.description ? `<span class="st-detail sk-d">${esc(k.description)}</span>` : ""}</span>${tryBtn}</div>`;
  };
  const mostGrp = mostUsed.length ? `<div class="sk-grp"><div class="sk-gh"><b>Most used</b><span class="mcp-tag">${mostUsed.length}</span></div>
      ${mostUsed.map(skRow).join("")}</div>` : "";
  const subOpen = !!S.skOpen.__subway || !!q;
  const subGrp = subs.length ? `<div class="sk-grp"><div class="sk-gh"><b>Subway</b><span class="mcp-tag">1 skill</span></div>
      <div class="st-row"><span class="st-txt"><span class="st-label">Subway <span class="mcp-tag">Native</span></span><span class="st-detail sk-d">Multi-agent transit: read other chats, mail, workers, threads and tasks. ${subs.length} connector${subs.length === 1 ? "" : "s"} in ${new Set(subs.map((k) => k.line)).size} agent${new Set(subs.map((k) => k.line)).size === 1 ? "" : "s"}.</span></span></div>
      ${subOpen ? subs.map(skRow).join("") : `<button type="button" class="st-act sk-more" data-mcp-do="skopen" data-mcp-key="__subway">Show ${subs.length} connectors</button>`}</div>` : "";
  const head = `<div class="sk-bar"><input type="search" data-sk-q placeholder="Search ${(S.skills.skills || []).length} skills" value="${esc(S.skQ)}" aria-label="Search skills">
    <div class="sk-seg" role="group" aria-label="Group skills"><button type="button" class="st-act" data-mcp-do="skby" data-mcp-key="line" aria-pressed="${String(!byCat)}">By agent</button><button type="button" class="st-act" data-mcp-do="skby" data-mcp-key="category" aria-pressed="${String(byCat)}">By category</button></div>
    <label class="sk-all"><input type="checkbox" data-sk-all${S.skAll ? " checked" : ""}> Include marketplace catalog</label></div>`;
  if (!order.length && !subGrp && !mostGrp) return head + msgRow(q ? "No skills match" : "No skills found", q ? "Try another word." : "Install a skill in any agent and it appears here.");
  return head + mostGrp + subGrp + order.map((key) => {
    const items = groups[key], open = !!S.skOpen[key] || !!q, shown = open ? items : items.slice(0, 4);
    const title = byCat ? key : (LINE[key] || key);
    return `<div class="sk-grp"><div class="sk-gh"><b>${esc(title)}</b><span class="mcp-tag">${items.length}</span></div>
      ${shown.map(skRow).join("")}
      ${items.length > shown.length ? `<button type="button" class="st-act sk-more" data-mcp-do="skopen" data-mcp-key="${esc(key)}">Show all ${items.length}</button>` : ""}</div>`;
  }).join("");
}

function railRows() {
  if (S.railErr) return msgRow("Couldn't load features", S.railErr, `<button type="button" class="st-act" data-mcp-do="reload">Retry</button>`);
  if (!S.rail) return msgRow("Reading provider features…");
  const q = S.railQ.trim().toLowerCase();
  const list = (S.rail.features || []).filter((f) => !q || `${f.name} ${f.description || ""}`.toLowerCase().includes(q));
  const groups = {};
  for (const f of list) (groups[f.provider || "other"] ||= []).push(f);
  const order = Object.keys(groups).sort((a, b) => groups[b].length - groups[a].length || a.localeCompare(b));
  const statuses = S.rail.status ? Object.values(S.rail.status) : [];
  const allStale = statuses.length > 0 && statuses.every((s) => s && s.stale);
  const staleTag = allStale ? ` <span class="mcp-tag">stale</span>` : "";
  const head = `<div class="sk-bar"><input type="search" data-rail-q placeholder="Search ${(S.rail.features || []).length} features" value="${esc(S.railQ)}" aria-label="Search features">${staleTag}</div>`;
  if (!order.length) return head + msgRow(q ? "No features match" : "No features found", q ? "Try another word." : "Install a skill, agent or MCP server in any provider and it appears here.");
  return head + order.map((p) => {
    const items = groups[p], open = !!S.railOpen[p] || !!q, shown = open ? items : items.slice(0, 4);
    return `<div class="sk-grp"><div class="sk-gh"><b>${esc(LINE[p] || p)}</b><span class="mcp-tag">${items.length}</span></div>
      ${shown.map((f) => `<div class="st-row"><span class="st-txt"><span class="st-label">${esc(f.name)}${f.kind ? ` <span class="mcp-tag">${esc(f.kind)}</span>` : ""} <span class="mcp-tag">${f.feature_native ? "Native" : "Portable only"}</span></span>${f.description ? `<span class="st-detail sk-d">${esc(f.description)}</span>` : ""}</span></div>`).join("")}
      ${items.length > shown.length ? `<button type="button" class="st-act sk-more" data-mcp-do="railopen" data-mcp-key="${esc(p)}">Show all ${items.length}</button>` : ""}</div>`;
  }).join("");
}

async function act(key, action) {
  S.busy[key] = true; S.notes[key] = ""; fill();
  try {
    const res = await api("/api/mcp/connect", action === "github_app" ? { action, key } : { action, server: key });
    if (res?.error) S.notes[key] = res.error;
    else if (res?.authorize_url) { S.urls[key] = res.authorize_url; try { window.open(res.authorize_url, "_blank", "noopener"); } catch (_) {} }
    if (action !== "connect") delete S.urls[key];
    if (!res?.error) say({ connect: "Sign-in started", disconnect: "Disconnected", cancel: "Sign-in cancelled", github_app: "Finish on GitHub" }[action] || "Done", "success");
  } catch (e) { S.notes[key] = e.message || String(e); }
  S.busy[key] = false;
  await load(); fill();
}

const needsOwnApp = (s) => s.key === "github" && (!s.own_client || /register themselves/i.test(String(s.error || s.github_app_error || S.notes[s.key] || "")));
function detail(s) {
  if (S.notes[s.key]) return S.notes[s.key];
  if (s.github_app_pending) return "Finish on GitHub, then install the app";
  if (s.github_app_error) return `GitHub App failed: ${s.github_app_error}`;
  if (s.pending === "waiting") return s.user_code ? `Enter code ${s.user_code} on the page that opened` : "Sign in on the page that opened in your browser";
  if (s.pending === "error") return `Sign-in failed: ${s.pending_error || "unknown error"}`;
  if (s.key === "github" && s.github_app_slug && s.source !== "subway") return "GitHub App created. Install it, then connect.";
  if (s.source === "subway") {
    const mins = typeof s.expires_at === "number" ? Math.round((s.expires_at * 1000 - Date.now()) / 60000) : null;
    return "Subway token" + (mins == null ? "" : mins >= 0 ? ` · expires in ${mins} min` : " · refreshes on next use");
  }
  if (s.source === "borrowed") return "Borrowed from Claude Code";
  return s.status === "disconnected" ? "Signed out by the server. Connect again." : "Not signed in";
}
const btn = (label, key, action, busy) => `<button type="button" class="st-act" data-mcp-key="${esc(key)}" data-mcp-do="${action}"${busy ? ' disabled aria-busy="true"' : ""}>${esc(busy ? "Working…" : label)}</button>`;
const link = (label, href) => `<a class="st-act" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>`;
const msgRow = (label, d = "", trailing = "") => `<div class="st-row"><span class="st-txt"><span class="st-label">${esc(label)}</span>${d ? `<span class="st-detail">${esc(d)}</span>` : ""}</span>${trailing}</div>`;
const dot = (s) => `<span class="mcp-dot ${s.source === "subway" ? "on" : s.source === "borrowed" ? "lent" : s.pending === "waiting" ? "wait" : ""}" aria-hidden="true"></span>`;

function signinRows() {
  if (S.signinErr) return msgRow("Couldn't load sign-ins", S.signinErr, `<button type="button" class="st-act" data-mcp-do="reload">Retry</button>`);
  if (!S.signin) return msgRow("Loading sign-ins…");
  const list = S.signin.servers || [];
  if (!list.length) return msgRow("No HTTP MCP servers found", "Add one in Claude Code, Antigravity or OpenCode and it appears here.");
  return list.map((s) => {
    const action = s.pending === "waiting" ? "cancel" : s.source === "subway" ? "disconnect" : "connect";
    const text = { cancel: "Cancel", disconnect: "Disconnect", connect: "Connect" }[action];
    const busy = !!S.busy[s.key];
    let trailing;
    if (s.github_app_pending) trailing = `<span class="st-detail">Waiting for GitHub…</span>`;
    else if (needsOwnApp(s)) trailing = btn("Create my own GitHub App", s.key, "github_app", busy);
    else if (s.pending === "waiting" && S.urls[s.key]) trailing = `<span class="mcp-acts">${link("Open page", S.urls[s.key])}${btn(text, s.key, action, busy)}</span>`;
    else if (s.key === "github" && s.github_app_slug && s.source !== "subway") trailing = `<span class="mcp-acts">${link("Install app", `https://github.com/apps/${encodeURIComponent(s.github_app_slug)}/installations/new`)}${btn(text, s.key, action, busy)}</span>`;
    else trailing = btn(text, s.key, action, busy);
    return `<div class="st-row">${dot(s)}<span class="st-txt"><span class="st-label">${esc(s.name || s.key)}</span><span class="st-detail">${esc(detail(s) + (s.host ? ` · ${s.host}` : ""))}</span></span>${trailing}</div>`;
  }).join("");
}

const OWNER = { claude: "Claude Code", antigravity: "Antigravity", opencode: "OpenCode", codex: "Codex", gemini: "Gemini CLI", copilot: "Copilot" };
const ago = (ts) => { const s = Date.now() / 1000 - Number(ts || 0); if (!ts) return ""; return s < 60 ? "just now" : s < 3600 ? Math.round(s / 60) + "m ago" : s < 86400 ? Math.round(s / 3600) + "h ago" : Math.round(s / 86400) + "d ago"; };
function serverRows() {
  if (S.hubErr) return msgRow("Couldn't load servers", S.hubErr, `<button type="button" class="st-act" data-mcp-do="reload">Retry</button>`);
  if (!S.hub) return msgRow("Loading servers…");
  const run = new Map((S.hub.running || []).map((r) => [r.key, r]));
  const list = (S.hub.servers || []).slice().sort((a, b) => (run.get(b.key)?.alive ? 1 : 0) - (run.get(a.key)?.alive ? 1 : 0) || String(a.name).localeCompare(String(b.name)));
  if (!list.length) return msgRow("No MCP servers configured", "Servers set up in your agents are lent to workers automatically.");
  return list.map((s) => {
    const r = run.get(s.key) || {};
    const kind = s.transport === "http" ? "Remote" : "Local";
    const from = (s.owners || []).map((o) => OWNER[o] || o).join(", ");
    const state = r.alive ? `Running${r.tool_count ? ` · ${r.tool_count} tools` : ""}` : r.last_used ? `Idle · used ${ago(r.last_used)}` : "Idle";
    return `<div class="st-row"><span class="mcp-dot ${r.alive ? "on" : ""}" aria-hidden="true"></span><span class="st-txt"><span class="st-label">${esc(s.name || s.key)}</span><span class="st-detail">${esc(`${kind} · from ${from || "unknown"} · ${state}`)}</span></span>${s.supported === false ? `<span class="mcp-tag">Not supported</span>` : `<span class="mcp-tag">${esc(kind)}</span>`}</div>`;
  }).join("");
}

const CSS = `
[data-mcp-slot] .st-row+.st-row{box-shadow:inset 0 1px 0 var(--hair)}
[data-mcp-slot] .st-row{min-width:0}
[data-mcp-slot] .st-txt{min-width:0;flex:1}
[data-mcp-slot] .st-detail{overflow-wrap:anywhere}
.mcp-dot{width:var(--dot);height:var(--dot);border-radius:50%;background:var(--hair);flex-shrink:0}
.mcp-dot.on{background:#3E9C6B;box-shadow:0 0 0 3px rgba(62,156,107,.15)}
.mcp-dot.lent{background:var(--sky)}
.mcp-dot.wait{background:var(--ochre)}
.mcp-acts{display:inline-flex;gap:8px;flex-wrap:wrap}
a.st-act{text-decoration:none}
.sk-bar{display:flex;flex-direction:column;gap:8px;padding:10px 0;max-width:100%}
.sk-bar input[type=search]{min-height:40px;width:100%;min-width:0;padding:0 12px;border-radius:10px;border:1px solid var(--hair);background:var(--ground);font:inherit}
.sk-seg{display:inline-flex;gap:6px;flex-wrap:wrap}
.sk-seg .st-act[aria-pressed="true"]{background:var(--ink,#1a1a1a);color:var(--surface,#fff);border-color:transparent}
.sk-all{display:flex;gap:8px;align-items:center;font-size:13px;color:var(--muted);cursor:pointer}
.sk-grp{padding:8px 0}
.sk-gh{display:flex;gap:8px;align-items:center;padding:6px 0;font-size:13px}
.sk-d{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.sk-more{margin:6px 0 0}
@media (min-width:768px){.sk-bar{flex-direction:row;flex-wrap:wrap;align-items:center}.sk-bar input[type=search]{flex:1 1 200px}}
.mcp-tag{font-size:11px;font-weight:600;padding:3px 8px;border-radius:99px;background:var(--ground);color:var(--muted);white-space:nowrap}
@media (max-width:639px){[data-mcp-slot] .st-row>.st-act,[data-mcp-slot] .st-row>.mcp-acts,[data-mcp-slot] .st-row>.mcp-tag{margin-left:auto}}
`;

const onPage = () => location.hash.slice(1).split("/")[0] === "settings" && location.hash.slice(1).split("/")[1] === "mcp";
function fill() {
  document.querySelectorAll('[data-mcp-slot="signin"]').forEach((n) => { n.innerHTML = signinRows(); });
  document.querySelectorAll('[data-mcp-slot="servers"]').forEach((n) => { n.innerHTML = serverRows(); });
  fillSkills();
}
function fillSkills() {
  document.querySelectorAll('[data-mcp-slot="skills"]').forEach((n) => {
    const fSk = document.activeElement && document.activeElement.matches("[data-sk-q]") ? document.activeElement.selectionStart : null;
    const fRail = document.activeElement && document.activeElement.matches("[data-rail-q]") ? document.activeElement.selectionStart : null;
    n.innerHTML = skillRows() + `<h3 style="margin:24px 0 8px">Connected apps</h3>` + appRows() + `<h3 style="margin:24px 0 8px">Native features (Railyard)</h3>` + railRows();
    if (fSk != null) { const i = n.querySelector("[data-sk-q]"); if (i) { i.focus(); i.setSelectionRange(fSk, fSk); } }
    if (fRail != null) { const i = n.querySelector("[data-rail-q]"); if (i) { i.focus(); i.setSelectionRange(fRail, fRail); } }
  });
}
function onClick(e) {
  const b = e.target.closest("[data-mcp-do]");
  if (!b || b.disabled) return;
  e.stopPropagation();
  if (b.dataset.mcpDo === "reload") { Promise.all([load(), loadSkills(), loadApps(), loadRail()]).then(fill); return; }
  if (b.dataset.mcpDo === "app_connect" || b.dataset.mcpDo === "app_disconnect") {
    const id = b.dataset.mcpKey || "";
    const ep = b.dataset.mcpDo === "app_connect" ? "/api/apps/connect" : "/api/apps/disconnect";
    S.busy["app:" + id] = true; fillSkills();
    api(ep, { app: id, id }).then(() => { say(b.dataset.mcpDo === "app_connect" ? `Connected ${id}` : `Disconnected ${id}`, "success"); })
      .catch((err) => { say(err.message || "App action failed", "error"); })
      .finally(() => { delete S.busy["app:" + id]; loadApps().then(fillSkills); });
    return;
  }
  if (b.dataset.mcpDo === "skopen") { S.skOpen[b.dataset.mcpKey] = true; fillSkills(); return; }
  if (b.dataset.mcpDo === "skby") { S.skBy = b.dataset.mcpKey === "category" ? "category" : "line"; fillSkills(); return; }
  if (b.dataset.mcpDo === "sktry") {
    const name = b.dataset.mcpKey || "";
    window.__subwayComposeSkills = [name];
    window.dispatchEvent(new CustomEvent("subway:compose", { detail: { skills: [name] } }));
    location.hash = "threads";
    return;
  }
  if (b.dataset.mcpDo === "railopen") { S.railOpen[b.dataset.mcpKey] = true; fillSkills(); return; }
  act(b.dataset.mcpKey, b.dataset.mcpDo);
}

if (!document.getElementById("mcp-css")) document.head.append(Object.assign(document.createElement("style"), { id: "mcp-css", textContent: CSS }));
document.addEventListener("click", onClick, true);
let skT = 0;
let railT = 0;
document.addEventListener("input", (e) => {
  if (e.target.matches?.("[data-sk-q]")) {
    S.skQ = e.target.value; clearTimeout(skT); skT = setTimeout(fillSkills, 120);
    return;
  }
  if (e.target.matches?.("[data-rail-q]")) {
    S.railQ = e.target.value; clearTimeout(railT); railT = setTimeout(() => { loadRail().then(fillSkills); }, 120);
    return;
  }
});
document.addEventListener("change", (e) => {
  if (!e.target.matches?.("[data-sk-all]")) return;
  S.skAll = e.target.checked; S.skills = null; fillSkills(); loadSkills().then(fillSkills);
});
/* settings.js rebuilds the page on every change: refill empty slots as they appear. */
new MutationObserver(() => {
  const empty = [...document.querySelectorAll("[data-mcp-slot]")].some((n) => !n.dataset.filled || !n.firstElementChild);
  if (!empty) return;
  document.querySelectorAll("[data-mcp-slot]").forEach((n) => { n.dataset.filled = "1"; });
  fill();
}).observe(document.getElementById("page") || document.body, { childList: true, subtree: true });
function mount() {
  if (onPage()) {
    load().then(fill);
    if (!S.skills) loadSkills().then(fillSkills);
    if (!S.apps) loadApps().then(fillSkills);
    if (!S.rail) loadRail().then(fillSkills);
  } else clearTimeout(S.poll);
}
document.addEventListener("page:render", mount);
window.addEventListener("hashchange", mount);
mount();
