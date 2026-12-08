/* Automations page (#automations): unified Schedules (cron/once), Event Triggers (/api/mail/triggers), and Wake Rules (/api/wake_rules). */
import { api } from "./lib.js";

const ROUTE = "automations";
const TABS = [
  ["all", "All"],
  ["schedules", "Schedules"],
  ["triggers", "Triggers"],
  ["wake", "Wake rules"],
];

const CSS = `
.au-wrap{display:flex;flex-direction:column;gap:16px;margin-top:16px;max-width:980px;min-width:0}
.au-bar{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.au-tabs{display:flex;gap:4px;padding:4px;border:1px solid var(--hair);border-radius:var(--radius);background:var(--surface)}
.au-tabs button{border:0;background:transparent;padding:6px 12px;border-radius:8px;font:inherit;font-size:13px;font-weight:500;color:var(--muted);cursor:pointer}
.au-tabs button:hover{color:var(--ink)}
.au-tabs button[aria-selected="true"]{background:var(--sky-chip-hi);color:var(--sky-ink);font-weight:600}
.au-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.au-btn{display:inline-flex;align-items:center;gap:6px;height:34px;padding:0 13px;border:1px solid var(--hair);border-radius:10px;background:var(--surface);color:var(--ink);font:inherit;font-size:13px;font-weight:500;cursor:pointer}
.au-btn:hover{background:var(--cloud)}
.au-btn.primary{background:var(--ink);border-color:var(--ink);color:var(--surface)}
.au-btn.primary:hover{opacity:.92}
.au-btn.danger{color:#B42318}
.au-btn.danger:hover{background:#FEECEC;border-color:#F5C2C0}
.au-btn.sm{height:28px;padding:0 10px;font-size:12px;border-radius:8px}
.au-list{display:flex;flex-direction:column;gap:10px}
.au-card{background:var(--surface);border:1px solid var(--hair);border-radius:var(--radius);padding:14px 16px;display:flex;flex-direction:column;gap:8px}
.au-card-h{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;flex-wrap:wrap}
.au-title{margin:0;font-size:14.5px;font-weight:600;color:var(--ink)}
.au-meta{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;color:var(--muted)}
.au-chip{display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:999px;background:var(--ground);border:1px solid var(--hair);font-size:11.5px;color:var(--ink)}
.au-chip.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.au-chip.on{background:var(--sky-chip);color:var(--sky-ink);border-color:transparent}
.au-prompt{margin:0;font-size:13px;line-height:1.5;color:var(--muted);white-space:pre-wrap;overflow-wrap:anywhere}
.au-empty{background:var(--surface);border:1px solid var(--hair);border-radius:var(--radius);padding:28px 20px;display:flex;flex-direction:column;gap:8px;align-items:flex-start}
.au-empty b{font-size:15px;color:var(--ink)}
.au-empty p{margin:0;font-size:13px;color:var(--muted);max-width:520px;line-height:1.5}
.au-form{background:var(--surface);border:1px solid var(--hair);border-radius:var(--radius);padding:16px;display:flex;flex-direction:column;gap:12px}
.au-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px}
.au-field{display:flex;flex-direction:column;gap:5px;font-size:12px;color:var(--muted)}
.au-field input,.au-field select,.au-field textarea{padding:8px 10px;border:1px solid var(--hair);border-radius:9px;background:var(--ground);color:var(--ink);font:inherit;font-size:13px}
.au-field textarea{min-height:72px;resize:vertical}
.au-wake-row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 0;border-bottom:1px solid var(--hair)}
.au-wake-row:last-child{border-bottom:0}
.au-sw{position:relative;width:36px;height:20px;border-radius:999px;border:0;background:var(--hair);cursor:pointer;flex-shrink:0;transition:background 150ms}
.au-sw::after{content:"";position:absolute;top:2px;left:2px;width:16px;height:16px;border-radius:50%;background:var(--surface);transition:transform 150ms}
.au-sw[aria-checked="true"]{background:var(--sky-ink)}
.au-sw[aria-checked="true"]::after{transform:translateX(16px)}
`;

const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const say = (m, k = "info") => { try { (window.toast?.[k] || window.toast || console.log)(m); } catch (_) {} };
const fmtTime = (ts) => {
  if (!ts) return "—";
  const d = new Date(typeof ts === "number" ? (ts > 1e12 ? ts : ts * 1000) : Date.parse(ts));
  return Number.isNaN(d.getTime()) ? String(ts) : d.toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
};

let wrap = null;
const S = {
  tab: "all",
  creating: false,
  kind: "schedule",
  schedules: [],
  triggers: [],
  catalog: [],
  wake: {},
  loading: false,
  err: "",
};

function ensureCss() {
  if (!document.getElementById("au-css")) {
    document.head.append(Object.assign(document.createElement("style"), { id: "au-css", textContent: CSS }));
  }
}

async function loadAll() {
  S.loading = true;
  S.err = "";
  paint();
  try {
    const [sc, ml, tc, wk] = await Promise.allSettled([
      fetch("/api/schedules", { cache: "no-store" }).then((r) => (r.ok ? r.json() : { schedules: [] })),
      fetch("/api/mail?state=pending&limit=100", { cache: "no-store" }).then((r) => (r.ok ? r.json() : { items: [] })),
      fetch("/api/mail/triggers", { cache: "no-store" }).then((r) => (r.ok ? r.json() : { triggers: [] })),
      fetch("/api/wake_rules", { cache: "no-store" }).then((r) => (r.ok ? r.json() : {})),
    ]);
    S.schedules = sc.status === "fulfilled" && Array.isArray(sc.value?.schedules) ? sc.value.schedules : [];
    const mailRaw = ml.status === "fulfilled" ? ml.value : {};
    S.triggers = Array.isArray(mailRaw?.items) ? mailRaw.items : (Array.isArray(mailRaw?.mail) ? mailRaw.mail : []);
    S.catalog = tc.status === "fulfilled" && Array.isArray(tc.value?.triggers) ? tc.value.triggers : [];
    S.wake = wk.status === "fulfilled" && wk.value?.universal ? wk.value.universal : {};
  } catch (e) {
    S.err = String(e.message || e);
  } finally {
    S.loading = false;
    paint();
  }
}

function renderForm() {
  if (!S.creating) return "";
  const providers = (window.SubwayComposer?.PROVIDERS || []).map((p) => p.id);
  const provOpts = ["auto", ...providers.filter((id) => id && id !== "auto")];
  const trigOpts = S.catalog.length
    ? S.catalog.map((t) => `<option value="${esc(t.kind || t.id)}">${esc(t.label || t.kind || t.id)}</option>`).join("")
    : `<option value="worker_done">Worker finished</option><option value="time">Specific time</option>`;
  return `<form class="au-form" data-au-form>
    <div class="au-bar">
      <b style="font-size:14px">New automation</b>
      <div class="au-tabs" role="tablist">
        <button type="button" data-au-kind="schedule" aria-selected="${String(S.kind === "schedule")}">Schedule (cron)</button>
        <button type="button" data-au-kind="trigger" aria-selected="${String(S.kind === "trigger")}">Event trigger</button>
      </div>
    </div>
    ${S.kind === "schedule" ? `
    <div class="au-grid">
      <label class="au-field">Name<input name="name" required placeholder="e.g. Morning landing summary"></label>
      <label class="au-field">Cron (5-field)<input name="cron" required placeholder="0 9 * * 1-5" value="0 9 * * *"></label>
      <label class="au-field">Provider<select name="provider">${provOpts.map((p) => `<option value="${esc(p)}">${esc(p)}</option>`).join("")}</select></label>
      <label class="au-field">Target chat / @alias (optional)<input name="to" placeholder="Leave blank for new worker"></label>
    </div>
    <label class="au-field">Prompt<textarea name="prompt" required placeholder="Summarize yesterday's worker landings, open overlaps, and failing tests…"></textarea></label>
    <label style="display:inline-flex;align-items:center;gap:8px;font-size:12.5px;color:var(--muted)"><input type="checkbox" name="once"> Run once and disable</label>
    ` : `
    <div class="au-grid">
      <label class="au-field">Trigger<select name="trigger_kind">${trigOpts}</select></label>
      <label class="au-field">Match / value (optional)<input name="trigger_val" placeholder="e.g. worker_id, track, or HH:MM"></label>
      <label class="au-field">Target chat / @alias<input name="to" required placeholder="@claude-main or chat id"></label>
    </div>
    <label class="au-field">Prompt / note to deliver<textarea name="prompt" required placeholder="What should happen when this trigger fires…"></textarea></label>
    `}
    <div class="au-actions" style="justify-content:flex-end">
      <button type="button" class="au-btn" data-au-cancel>Cancel</button>
      <button type="submit" class="au-btn primary">Save automation</button>
    </div>
  </form>`;
}

function renderSchedules() {
  if (!S.schedules.length) return "";
  return S.schedules.map((s) => {
    const on = s.enabled !== false;
    return `<article class="au-card">
      <div class="au-card-h">
        <div>
          <h3 class="au-title">${esc(s.name || s.id)}</h3>
          <div class="au-meta" style="margin-top:4px">
            <span class="au-chip mono">${esc(s.cron || "once")}</span>
            <span class="au-chip ${on ? "on" : ""}">${on ? "Active" : "Paused"}</span>
            ${s.provider ? `<span class="au-chip">${esc(s.provider)}</span>` : ""}
            ${s.to ? `<span class="au-chip">→ ${esc(s.to)}</span>` : ""}
            <span>Next: ${esc(fmtTime(s.next_run))}</span>
          </div>
        </div>
        <div class="au-actions">
          <button type="button" class="au-sw" role="switch" aria-checked="${String(on)}" aria-label="Toggle ${esc(s.name || s.id)}" data-au-toggle="${esc(s.id)}" data-on="${on ? "1" : "0"}"></button>
          <button type="button" class="au-btn sm danger" data-au-rm="${esc(s.id)}">Remove</button>
        </div>
      </div>
      ${s.prompt ? `<p class="au-prompt">${esc(s.prompt)}</p>` : ""}
    </article>`;
  }).join("");
}

function renderTriggers() {
  if (!S.triggers.length) return "";
  return S.triggers.map((t) => {
    const id = t.id || t.msg_id || "";
    const cond = t.trigger?.kind || t.condition || t.kind || "trigger";
    const to = t.to || t.target || "";
    const text = t.text || t.body || t.prompt || "";
    return `<article class="au-card">
      <div class="au-card-h">
        <div>
          <h3 class="au-title">${esc(cond)}${to ? ` → ${esc(to)}` : ""}</h3>
          <div class="au-meta" style="margin-top:4px">
            <span class="au-chip on">Pending</span>
            ${t.deliver_at ? `<span>At: ${esc(fmtTime(t.deliver_at))}</span>` : ""}
            ${id ? `<span class="au-chip mono">${esc(id)}</span>` : ""}
          </div>
        </div>
        ${id ? `<button type="button" class="au-btn sm danger" data-au-cancel-mail="${esc(id)}">Cancel</button>` : ""}
      </div>
      ${text ? `<p class="au-prompt">${esc(text)}</p>` : ""}
    </article>`;
  }).join("");
}

function renderWakeRules() {
  const entries = Object.entries(S.wake || {});
  if (!entries.length) return `<div class="au-empty"><b>No wake rules loaded</b><p>Wake rules control which events automatically wake an idle chat.</p></div>`;
  return `<div class="au-card">${entries.map(([k, v]) => {
    const on = !!(v && v.wake);
    const label = k.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
    return `<div class="au-wake-row">
      <div><b style="font-size:13.5px">${esc(label)}</b><div class="au-meta">${esc(v?.desc || v?.description || "Wake idle chats on this event")}</div></div>
      <button type="button" class="au-sw" role="switch" aria-checked="${String(on)}" aria-label="Wake on ${esc(label)}" data-au-wake="${esc(k)}" data-on="${on ? "1" : "0"}"></button>
    </div>`;
  }).join("")}</div>`;
}

function paint() {
  if (!wrap) return;
  let body = "";
  if (S.loading && !S.schedules.length && !S.triggers.length && !Object.keys(S.wake).length) {
    body = `<div class="au-empty"><b>Loading automations…</b></div>`;
  } else if (S.tab === "wake") {
    body = renderWakeRules();
  } else {
    const parts = [];
    if (S.tab === "all" || S.tab === "schedules") {
      const h = renderSchedules();
      if (h) parts.push(h);
    }
    if (S.tab === "all" || S.tab === "triggers") {
      const h = renderTriggers();
      if (h) parts.push(h);
    }
    if (S.tab === "all" && Object.keys(S.wake).length && !parts.length) {
      parts.push(`<div class="au-empty"><b>No automations yet</b><p>Run a prompt on a schedule (cron/once) or when an event fires — like a morning landing summary, a post-worker review, or resuming tasks after a quota reset.</p><div class="au-actions" style="margin-top:4px"><button type="button" class="au-btn primary" data-au-new>+ New automation</button><button type="button" class="au-btn" data-au-prompt>Create with prompt</button></div></div>`);
    } else if (!parts.length) {
      parts.push(`<div class="au-empty"><b>No ${S.tab === "triggers" ? "pending triggers" : "schedules"} yet</b><p>Create one with + New or schedule directly from the composer's clock menu.</p></div>`);
    }
    body = `<div class="au-list">${parts.join("")}</div>`;
  }

  wrap.innerHTML = `
    <div class="au-bar">
      <div class="au-tabs" role="tablist" aria-label="Automation views">
        ${TABS.map(([id, lbl]) => `<button type="button" role="tab" data-au-tab="${id}" aria-selected="${String(S.tab === id)}">${lbl}</button>`).join("")}
      </div>
      <div class="au-actions">
        <button type="button" class="au-btn" data-au-prompt>Create with prompt</button>
        <button type="button" class="au-btn primary" data-au-new>+ New</button>
      </div>
    </div>
    ${S.err ? `<div class="au-card" style="color:#B42318">${esc(S.err)}</div>` : ""}
    ${renderForm()}
    ${body}`;
}

async function onClick(e) {
  const tab = e.target.closest("[data-au-tab]");
  if (tab) { S.tab = tab.dataset.auTab; paint(); return; }
  const kind = e.target.closest("[data-au-kind]");
  if (kind) { S.kind = kind.dataset.auKind; paint(); return; }
  if (e.target.closest("[data-au-new]")) { S.creating = !S.creating; paint(); return; }
  if (e.target.closest("[data-au-cancel]")) { S.creating = false; paint(); return; }
  if (e.target.closest("[data-au-prompt]")) {
    location.hash = "#home";
    setTimeout(() => { window.SubwayComposer?.open?.(); }, 80);
    return;
  }
  const tog = e.target.closest("[data-au-toggle]");
  if (tog) {
    const id = tog.dataset.auToggle, next = tog.dataset.on !== "1";
    try {
      await api("/api/schedules/toggle", { id, enabled: next });
      say(next ? "Schedule enabled" : "Schedule paused", "success");
      loadAll();
    } catch (err) { say(err.message || "Toggle failed", "error"); }
    return;
  }
  const rm = e.target.closest("[data-au-rm]");
  if (rm) {
    if (rm.dataset.armed !== "1") {
      rm.dataset.armed = "1"; rm.textContent = "Confirm?";
      setTimeout(() => { if (rm.isConnected) { rm.dataset.armed = "0"; rm.textContent = "Remove"; } }, 3000);
      return;
    }
    try {
      await api("/api/schedules/remove", { id: rm.dataset.auRm });
      say("Schedule removed", "success");
      loadAll();
    } catch (err) { say(err.message || "Remove failed", "error"); }
    return;
  }
  const cm = e.target.closest("[data-au-cancel-mail]");
  if (cm) {
    try {
      await api("/api/mail/cancel", { id: cm.dataset.auCancelMail });
      say("Trigger cancelled", "success");
      loadAll();
    } catch (err) { say(err.message || "Cancel failed", "error"); }
    return;
  }
  const wk = e.target.closest("[data-au-wake]");
  if (wk) {
    const key = wk.dataset.auWake, next = wk.dataset.on !== "1";
    try {
      await api("/api/wake_rules", { rules: { [key]: { wake: next } } });
      say("Wake rule updated", "success");
      loadAll();
    } catch (err) { say(err.message || "Update failed", "error"); }
  }
}

async function onSubmit(e) {
  const form = e.target.closest("[data-au-form]");
  if (!form) return;
  e.preventDefault();
  const fd = new FormData(form);
  try {
    if (S.kind === "schedule") {
      await api("/api/schedules/add", {
        name: String(fd.get("name") || "").trim(),
        cron: String(fd.get("cron") || "").trim(),
        prompt: String(fd.get("prompt") || "").trim(),
        provider: String(fd.get("provider") || "auto"),
        to: String(fd.get("to") || "").trim(),
        once: fd.get("once") === "on",
      });
      say("Schedule created", "success");
    } else {
      const tk = String(fd.get("trigger_kind") || "worker_done");
      const tv = String(fd.get("trigger_val") || "").trim();
      await api("/api/mail", {
        to: String(fd.get("to") || "").trim(),
        text: String(fd.get("prompt") || "").trim(),
        trigger: tv ? { kind: tk, value: tv } : { kind: tk },
      });
      say("Triggered automation queued", "success");
    }
    S.creating = false;
    loadAll();
  } catch (err) {
    say(err.message || "Failed to save automation", "error");
  }
}

function mount() {
  const r = (location.hash.slice(1) || "home").split("/")[0];
  if (r !== ROUTE) { wrap = null; return; }
  ensureCss();
  const page = document.getElementById("page");
  if (!page) return;
  wrap = document.createElement("div");
  wrap.className = "au-wrap";
  wrap.addEventListener("click", onClick);
  wrap.addEventListener("submit", onSubmit);
  page.append(wrap);
  loadAll();
}

document.addEventListener("page:render", mount);
mount();
