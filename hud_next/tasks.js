/* Tasks page — HUD departure board.
   Data: GET /api/tasks, POST /api/tasks (add/update), POST /api/tasks/archive ({ids}),
   GET /api/status?view=next (once on load for the running-workers chip).
   Groups by status in STATUSES order with counts; client-side filters:
   thread, status, owner, track, flags. Tablet/desktop-first table with
   <640px stacked card fallback. No polling; refreshes on subway:push;
   clock ticks every 15 s and stops on unmount. */
import { api } from "./lib.js";

const ROUTE = "tasks";
const STATUSES = ["doing", "research", "todo", "blocked", "stalled", "handoff", "migrate", "done", "dropped", "scrapped"];
const LABEL = {
  doing: "Doing",
  research: "Research",
  todo: "Todo",
  blocked: "Blocked",
  stalled: "Stalled",
  handoff: "Handoff",
  migrate: "Migrate",
  done: "Done",
  dropped: "Dropped",
  scrapped: "Scrapped",
};
const DIM_STATUSES = new Set(["done", "dropped", "scrapped"]);

const CSS = `
.tb-wrap{display:flex;flex-direction:column;gap:16px;max-width:100%;box-sizing:border-box;margin-top:16px;min-width:0}
.tb-head{display:flex;flex-wrap:wrap;align-items:center;gap:12px;justify-content:space-between}
.tb-heading{font-size:16px;font-weight:500;letter-spacing:-.01em;color:var(--ink);margin:0}
.tb-head-meta{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.tb-share-btn{height:28px;border:0;border-radius:8px;padding:4px 10px;background:var(--surface);box-shadow:0 0 0 1px var(--hair);font:inherit;font-size:12px;font-weight:500;color:var(--ink);box-sizing:border-box;cursor:pointer;white-space:nowrap}
.tb-share-btn:hover,.tb-share-btn:focus-visible{box-shadow:0 0 0 1px var(--ink);outline:none}
.tb-share-toast{font-size:12px;color:var(--sky-ink);font-weight:500;white-space:nowrap}
.tb-workers{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:99px;background:var(--sky-chip-hi);box-shadow:0 0 0 1px var(--hair);color:var(--sky-ink);font-size:12px;font-weight:600;text-decoration:none;white-space:nowrap;transition:box-shadow 140ms}
.tb-workers:hover,.tb-workers:focus-visible{box-shadow:0 0 0 1px var(--sky-ink);outline:none}
.tb-workers[hidden]{display:none}
.tb-workers-dot{width:var(--dot);height:var(--dot);border-radius:50%;background:var(--sky-ink);flex-shrink:0}
.tb-workers.is-idle .tb-workers-dot{background:var(--muted);opacity:.6}
.tb-clock{font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;color:var(--muted);font-variant-numeric:tabular-nums;white-space:nowrap}

.tb-add{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.tb-add input{height:32px;padding:6px 12px;border:0;border-radius:8px;background:var(--surface);box-shadow:0 0 0 1px var(--hair);font:inherit;font-size:13px;color:var(--ink);box-sizing:border-box}
.tb-add input:focus{box-shadow:0 0 0 1px var(--ink);outline:none}
.tb-add input[name=title]{flex:1 1 220px;min-width:0}
.tb-add input[name=thread]{flex:0 1 160px;min-width:0}
.tb-add button{height:32px;border:0;border-radius:8px;padding:6px 12px;font:inherit;font-size:13px;font-weight:600;background:var(--surface);box-shadow:0 0 0 1px var(--hair);color:var(--ink);box-sizing:border-box;cursor:pointer}
.tb-add button:hover,.tb-add button:focus-visible{box-shadow:0 0 0 1px var(--ink);outline:none}

.tb-tools{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:10px 12px;background:var(--surface);border-radius:var(--radius);box-shadow:0 0 0 1px var(--hair)}
.tb-field{display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--muted)}
.tb-field select{height:32px;padding:6px 12px;border:0;border-radius:8px;background:var(--ground);box-shadow:0 0 0 1px var(--hair);font:inherit;font-size:12.5px;color:var(--ink);min-width:112px;max-width:190px;box-sizing:border-box;cursor:pointer}
.tb-field select:focus-visible{box-shadow:0 0 0 1px var(--ink);outline:none}
.tb-flags-wrap{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-left:4px}
.tb-flags-wrap[hidden]{display:none}
.tb-flags-lbl{font-size:12px;color:var(--muted)}
.tb-flag-f{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.tb-flag-opt{display:inline-flex;align-items:center;gap:5px;height:32px;padding:6px 12px;border-radius:8px;background:var(--ground);box-shadow:0 0 0 1px var(--hair);font-size:11.5px;color:var(--ink);box-sizing:border-box;cursor:pointer;user-select:none}
.tb-flag-opt:has(input:checked){background:var(--sky-chip-hi);color:var(--sky-ink);box-shadow:0 0 0 1px var(--sky-ink)}
.tb-flag-opt input{margin:0;accent-color:var(--sky-ink);cursor:pointer}

.tb-err{color:var(--ochre);font-size:13px;padding:8px 12px;border-radius:var(--radius);background:var(--surface);box-shadow:0 0 0 1px var(--ochre)}
.tb-err:empty{display:none}

.tb-bulk{display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:8px 12px;background:var(--surface);border-radius:var(--radius);box-shadow:0 0 0 1px var(--hair)}
.tb-bulk-all{display:inline-flex;align-items:center;gap:7px;font-size:13px;font-weight:500;color:var(--ink);cursor:pointer;user-select:none}
.tb-bulk-all input,.tb-sel{margin:0;width:15px;height:15px;accent-color:var(--ink);cursor:pointer}
.tb-archive-btn{height:32px;border:0;border-radius:8px;padding:6px 12px;background:var(--ground);box-shadow:0 0 0 1px var(--hair);font:inherit;font-size:13px;font-weight:500;color:var(--ink);box-sizing:border-box;cursor:pointer}
.tb-archive-btn:hover:not([disabled]),.tb-archive-btn:focus-visible:not([disabled]){box-shadow:0 0 0 1px var(--ink);outline:none}
.tb-archive-btn[disabled]{opacity:.45;cursor:default}

.tb-groups{display:flex;flex-direction:column;gap:16px;min-width:0}
.tb-group{display:flex;flex-direction:column;gap:8px;min-width:0}
.tb-ghead{display:flex;align-items:baseline;gap:8px;padding:0 2px}
.tb-gname{font-weight:500;font-size:16px;color:var(--ink);margin:0}
.tb-gcount{font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:var(--muted);padding:1px 7px;border-radius:99px;background:var(--surface);box-shadow:0 0 0 1px var(--hair);font-variant-numeric:tabular-nums}

.tb-card{background:var(--surface);border-radius:var(--radius);box-shadow:0 0 0 1px var(--hair),0 1px 2px rgba(17,17,17,.03);overflow-x:auto;min-width:0}
.tb-table{width:100%;border-collapse:collapse;font-size:13px;color:var(--ink)}
.tb-table thead th{text-align:left;padding:8px 12px;font-size:11px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;color:var(--muted);border-bottom:1px solid var(--hair);white-space:nowrap}
.tb-table tbody tr{min-height:40px;border-bottom:1px solid var(--hair)}
.tb-table tbody tr.tb-row{cursor:pointer}
.tb-table tbody tr:last-child{border-bottom:0}
.tb-table tbody tr:hover{background:color-mix(in srgb,var(--ink) 2.5%,transparent)}
.tb-table tbody tr.tb-detail-row{background:var(--ground)}
.tb-table tbody tr.tb-detail-row:hover{background:var(--ground)}
.tb-table tbody td{padding:10px 12px;vertical-align:middle}
.tb-table tbody td.tb-detail-cell{padding:12px 16px}
.tb-title-wrap{display:flex;align-items:center;gap:6px;min-width:0}
.tb-has-detail{display:inline-block;width:6px;height:6px;border-radius:50%;background:var(--sky-ink);flex-shrink:0}
.tb-detail-box{display:flex;flex-direction:column;gap:10px;min-width:0}
.tb-detail-text{font-size:13px;line-height:1.45;color:var(--ink);white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word;margin:0}
.tb-detail-empty{font-size:12.5px;color:var(--muted);font-style:italic}
.tb-detail-actions{display:flex;gap:8px;flex-wrap:wrap}
.tb-detail-btn{height:28px;border:0;border-radius:8px;padding:4px 10px;background:var(--surface);box-shadow:0 0 0 1px var(--hair);font:inherit;font-size:12px;font-weight:500;color:var(--ink);box-sizing:border-box;cursor:pointer}
.tb-detail-btn:hover,.tb-detail-btn:focus-visible{box-shadow:0 0 0 1px var(--ink);outline:none}
.tb-edit-form{display:flex;flex-direction:column;gap:8px;min-width:0}
.tb-edit-form input,.tb-edit-form textarea{width:100%;padding:7px 10px;border:0;border-radius:8px;background:var(--surface);box-shadow:0 0 0 1px var(--hair);font:inherit;font-size:13px;color:var(--ink);box-sizing:border-box}
.tb-edit-form textarea{min-height:88px;resize:vertical;line-height:1.4;white-space:pre-wrap}
.tb-edit-form input:focus,.tb-edit-form textarea:focus{box-shadow:0 0 0 1px var(--ink);outline:none}

.tb-c-cb{text-align:center}
.tb-c-time{font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--muted);white-space:nowrap;font-variant-numeric:tabular-nums}
.tb-c-title{min-width:160px;font-size:13px;color:var(--ink);word-break:break-word;line-height:1.35}
.tb-row.is-dim .tb-c-title{color:var(--muted)}
.tb-row.is-struck .tb-c-title{text-decoration:line-through}
.tb-c-no{font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--muted);white-space:nowrap;font-variant-numeric:tabular-nums}
.tb-c-thread{max-width:136px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tb-c-owner{max-width:130px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tb-c-status{white-space:nowrap}
.tb-c-flags{max-width:220px}

.tb-chip{appearance:none;-webkit-appearance:none;display:inline-block;max-width:100%;font-size:11px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;padding:3px 22px 3px 9px;border:0;border-radius:99px;background:var(--surface) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6' viewBox='0 0 10 6'%3E%3Cpath d='M1 1l4 4 4-4' fill='none' stroke='%235E7275' stroke-width='1.5' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") no-repeat right 8px center;box-shadow:0 0 0 1px var(--hair);color:var(--muted);cursor:pointer;line-height:1.35}
.tb-chip:hover,.tb-chip:focus-visible{box-shadow:0 0 0 1px var(--ink);outline:none}
.tb-chip.chip-doing{color:var(--ink)}
.tb-chip.chip-research{color:var(--sky-ink)}
.tb-chip.chip-todo{color:var(--muted)}
.tb-chip.chip-blocked{color:var(--ochre)}
.tb-chip.chip-stalled{color:var(--ochre)}
.tb-chip.chip-handoff{color:var(--sky-ink)}
.tb-chip.chip-migrate{color:var(--sky-ink)}
.tb-chip.chip-done{color:var(--sky-ink);background:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6' viewBox='0 0 10 6'%3E%3Cpath d='M1 1l4 4 4-4' fill='none' stroke='%231F6E86' stroke-width='1.5' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") no-repeat right 8px center,var(--sky-chip-hi)}
.tb-chip.chip-dropped,.tb-chip.chip-scrapped{color:var(--muted);background-color:var(--ground);text-decoration:line-through}

.tb-flags{display:flex;flex-wrap:wrap;gap:4px}
.tb-flag{display:inline-flex;align-items:center;font-size:10.5px;font-weight:600;padding:2px 7px;border-radius:99px;background:var(--sky-chip-hi);color:var(--sky-ink);white-space:nowrap;max-width:100%;overflow:hidden;text-overflow:ellipsis}
.tb-flag.is-snoozed{background:var(--ground);color:var(--muted);box-shadow:0 0 0 1px var(--hair)}

.tb-empty{padding:28px;border:1px dashed var(--hair);border-radius:var(--radius);color:var(--muted);text-align:center;font-size:14px}

.tb-sched-actions{display:flex;flex-wrap:wrap;gap:6px}
.tb-sched-btn{height:28px;border:0;border-radius:8px;padding:4px 10px;background:var(--ground);box-shadow:0 0 0 1px var(--hair);font:inherit;font-size:12px;font-weight:500;color:var(--ink);box-sizing:border-box;cursor:pointer;white-space:nowrap}
.tb-sched-btn:hover,.tb-sched-btn:focus-visible{box-shadow:0 0 0 1px var(--ink);outline:none}
.tb-sched-goal{max-width:280px;word-break:break-word;line-height:1.35}
.tb-sched-status{display:inline-block;margin-left:6px;padding:1px 7px;border-radius:99px;font-size:10.5px;font-weight:600;background:var(--sky-chip-hi);color:var(--sky-ink);white-space:nowrap}
.tb-sched-status.is-gave-up{background:var(--ground);color:var(--ochre);box-shadow:0 0 0 1px var(--hair)}
.tb-sched-status.is-open{background:var(--ground);color:var(--muted);box-shadow:0 0 0 1px var(--hair)}

:root[data-theme="dark"] .tb-chip.chip-blocked,:root[data-theme="dark"] .tb-err{color:var(--ochre)}
:root[data-theme="dark"] .tb-err{box-shadow:0 0 0 1px var(--ochre)}
:root[data-theme="dark"] .tb-chip.chip-stalled{color:var(--ochre)}
:root[data-theme="dark"] .tb-chip.chip-migrate{color:var(--sky-ink)}
@media (prefers-color-scheme:dark){
  :root:not([data-theme="light"]) .tb-chip.chip-blocked,:root:not([data-theme="light"]) .tb-err{color:var(--ochre)}
  :root:not([data-theme="light"]) .tb-err{box-shadow:0 0 0 1px var(--ochre)}
  :root:not([data-theme="light"]) .tb-chip.chip-stalled{color:var(--ochre)}
  :root:not([data-theme="light"]) .tb-chip.chip-migrate{color:var(--sky-ink)}
}

@media (max-width:640px){
  .tb-tools{flex-direction:column;align-items:stretch}
  .tb-field{justify-content:space-between;width:100%}
  .tb-field select{flex:1 1 auto;max-width:none;width:100%}
  .tb-flags-wrap{margin-left:0}
  .tb-card{background:transparent;box-shadow:none;overflow:visible}
  .tb-table,.tb-table tbody{display:block;width:100%}
  .tb-table thead{display:none}
  .tb-table tbody{display:flex;flex-direction:column;gap:8px}
  .tb-table tbody tr{display:flex;flex-direction:column;gap:6px;padding:12px;background:var(--surface);border:0;border-radius:var(--radius);box-shadow:0 0 0 1px var(--hair)}
  .tb-table tbody tr:hover{background:var(--surface)}
  .tb-table tbody td{display:flex;align-items:center;gap:8px;padding:0;width:100%;max-width:none;min-width:0;white-space:normal;overflow:visible;text-overflow:clip}
  .tb-table tbody td[data-label]::before{content:attr(data-label);font-size:11px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;color:var(--muted);flex:0 0 62px}
  .tb-c-cb{justify-content:flex-start}
  .tb-c-title{font-size:14px;font-weight:500}
  .tb-c-thread,.tb-c-owner{overflow-wrap:anywhere}
  .tb-c-status{flex-direction:column;align-items:stretch;gap:4px}
  .tb-c-status[data-label]::before{flex:none}
  .tb-chip{width:100%;padding:6px 26px 6px 10px;border-radius:99px;font-size:12px}
  .tb-c-flags:empty{display:none}
  .tb-flag{white-space:normal}
  .tb-flag[data-val]::after{content:": " attr(data-val);font-weight:400;opacity:.85}
  .tb-table tbody tr.tb-detail-row{padding:10px 12px}
  .tb-table tbody td.tb-detail-cell{display:block;width:100%;padding:0}
}
`;

let wrap = null;
let tick = 0;
let onPush = null;
let filter = "";
let statusFilter = "";
let ownerFilter = "";
let trackFilter = "";
let flagFilter = new Set();
let bulkIds = new Set();
let expandedIds = new Set();
let editingIds = new Set();
let archiveBusy = false;
let currentTasks = [];

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

function hhmm(ts) {
  let d;
  if (ts instanceof Date) d = ts;
  else if (ts !== undefined && ts !== null && ts !== "") {
    const n = Number(ts);
    d = Number.isFinite(n) ? new Date(n > 1e12 ? n : n * 1000) : new Date(ts);
  } else {
    d = new Date();
  }
  return isNaN(d) ? "--:--" : d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", hour12: true });
}

function formatSnoozedTime(val) {
  const s = String(val || "").trim();
  if (!s) return "";
  if (/^\d{1,2}:\d{2}(\s*[AP]M)?$/i.test(s)) return s;
  if (/^\d+(\.\d+)?$/.test(s)) {
    const n = Number(s);
    const d = new Date(n > 1e12 ? n : n * 1000);
    if (!isNaN(d)) return hhmm(d);
  }
  const d = new Date(s);
  if (!isNaN(d)) return hhmm(d);
  return s;
}

function shortThread(t) {
  const s = String(t || "");
  return s.length > 18 ? s.slice(0, 17) + "…" : (s || "—");
}

function statusOf(task) {
  return STATUSES.includes(task && task.status) ? task.status : "todo";
}

function parseFlagEntry(entry) {
  if (entry === null || entry === undefined) return null;
  let name = "";
  let value = "";
  if (typeof entry === "object") {
    name = String(entry.name || entry.key || entry.label || "").trim();
    if (entry.value !== undefined && entry.value !== null && entry.value !== true) {
      value = String(entry.value).trim();
    }
  } else {
    const raw = String(entry).trim();
    if (!raw) return null;
    const idx = raw.indexOf(":");
    if (idx > 0) {
      name = raw.slice(0, idx).trim();
      value = raw.slice(idx + 1).trim();
    } else {
      name = raw;
    }
  }
  if (!name) return null;
  if (!value) {
    const idx = name.indexOf(":");
    if (idx > 0) {
      value = name.slice(idx + 1).trim();
      name = name.slice(0, idx).trim();
    }
  }
  return name ? { name, value } : null;
}

function flagsOf(task) {
  const raw = task && task.flags;
  if (!raw) return [];
  const out = [];
  if (Array.isArray(raw)) {
    for (const item of raw) {
      const parsed = parseFlagEntry(item);
      if (parsed) out.push(parsed);
    }
  } else if (typeof raw === "object") {
    for (const [k, v] of Object.entries(raw)) {
      if (v === false || v === null || v === undefined) continue;
      const parsed = parseFlagEntry({ name: k, value: v === true ? "" : v });
      if (parsed) out.push(parsed);
    }
  }
  return out;
}

function showErr(e) {
  const box = wrap && wrap.querySelector(".tb-err");
  if (box) box.textContent = e ? (e.message || String(e)) : "";
}

async function setStatus(task, status) {
  try {
    await api("/api/tasks", { id: task.id, status });
    showErr("");
  } catch (e) {
    showErr(e);
  }
  await load();
}

async function archiveSelected() {
  const shownIds = new Set(currentTasks.filter(matchesFilters).map((t) => t.id).filter(Boolean));
  const ids = [...bulkIds].filter((id) => shownIds.has(id));
  if (!ids.length || archiveBusy) return;
  archiveBusy = true;
  paint();
  try {
    await api("/api/tasks/archive", { ids });
    for (const id of ids) bulkIds.delete(id);
    showErr("");
  } catch (e) {
    showErr(e);
  } finally {
    archiveBusy = false;
  }
  await load();
}

function matchesFilters(task) {
  if (filter && (task.thread || "") !== filter) return false;
  if (statusFilter && statusOf(task) !== statusFilter) return false;
  if (ownerFilter && (task.owner || "") !== ownerFilter) return false;
  if (trackFilter && (task.track || "") !== trackFilter) return false;
  if (flagFilter.size) {
    const names = new Set(flagsOf(task).map((f) => f.name));
    for (const k of flagFilter) {
      if (!names.has(k)) return false;
    }
  }
  return true;
}

function flagChip(flag) {
  const isSnoozed = flag.name.toLowerCase() === "snoozed";
  let text = flag.name;
  if (isSnoozed) {
    const until = formatSnoozedTime(flag.value);
    text = until ? `snoozed until ${until}` : "snoozed";
  }
  const chip = el("span", isSnoozed ? "tb-flag is-snoozed" : "tb-flag", text);
  if (flag.value) {
    chip.title = flag.value;
    if (!isSnoozed) chip.dataset.val = flag.value;
  } else {
    chip.title = flag.name;
  }
  return chip;
}

function buildRow(task) {
  const st = statusOf(task);
  const tid = String(task.id || "");
  const shortId = tid.replace(/^task_/, "").slice(0, 6).toUpperCase() || "—";
  const owner = task.owner ? String(task.owner) : "—";
  const flags = flagsOf(task);

  const cls = ["tb-row"];
  if (DIM_STATUSES.has(st)) cls.push("is-dim");
  if (st === "dropped" || st === "scrapped") cls.push("is-struck");
  const tr = el("tr", cls.join(" "));
  if (tid) {
    tr.dataset.id = tid;
    tr.setAttribute("aria-expanded", expandedIds.has(tid) ? "true" : "false");
    tr.addEventListener("click", (e) => {
      if (e.target.closest("input, select, button, a, textarea, label")) return;
      if (expandedIds.has(tid)) {
        expandedIds.delete(tid);
        editingIds.delete(tid);
      } else {
        expandedIds.add(tid);
      }
      paint();
    });
  }

  const tdCb = el("td", "tb-c-cb");
  const cb = el("input", "tb-sel");
  cb.type = "checkbox";
  cb.checked = !!tid && bulkIds.has(tid);
  cb.disabled = !tid;
  cb.setAttribute("aria-label", "Select " + (task.title || tid || "task"));
  cb.addEventListener("change", () => {
    if (!tid) return;
    if (cb.checked) bulkIds.add(tid);
    else bulkIds.delete(tid);
    updateBulkControls(currentTasks.filter(matchesFilters));
  });
  tdCb.append(cb);
  tr.append(tdCb);

  tr.append(el("td", "tb-c-time", hhmm(task.created)));

  const tdTitle = el("td", "tb-c-title");
  const titleWrap = el("div", "tb-title-wrap");
  if (task.detail) {
    const dot = el("span", "tb-has-detail");
    dot.title = "Has detail";
    titleWrap.append(dot);
  }
  titleWrap.append(el("span", "", task.title || ""));
  tdTitle.append(titleWrap);
  tr.append(tdTitle);

  const tdNo = el("td", "tb-c-no", shortId);
  tdNo.dataset.label = "No.";
  if (tid) tdNo.title = tid;
  tr.append(tdNo);

  const tdThread = el("td", "tb-c-thread", shortThread(task.thread));
  tdThread.dataset.label = "Thread";
  if (task.thread) tdThread.title = String(task.thread);
  tr.append(tdThread);

  const tdOwner = el("td", "tb-c-owner", owner);
  tdOwner.dataset.label = "Owner";
  if (task.owner) tdOwner.title = String(task.owner);
  tr.append(tdOwner);

  const tdStatus = el("td", "tb-c-status");
  tdStatus.dataset.label = "Status";
  const sel = el("select", "tb-chip chip-" + st);
  sel.setAttribute("aria-label", "Status for " + (task.title || shortId));
  for (const s of STATUSES) {
    const o = el("option", "", LABEL[s] || s);
    o.value = s;
    sel.append(o);
  }
  sel.value = st;
  sel.addEventListener("change", () => { setStatus(task, sel.value); });
  tdStatus.append(sel);
  tr.append(tdStatus);

  const tdFlags = el("td", "tb-c-flags");
  tdFlags.dataset.label = "Flags";
  if (flags.length) {
    const box = el("div", "tb-flags");
    for (const f of flags) box.append(flagChip(f));
    tdFlags.append(box);
  }
  tr.append(tdFlags);

  return tr;
}

function buildDetailRow(task) {
  const tid = String(task.id || "");
  const tr = el("tr", "tb-detail-row");
  const td = el("td", "tb-detail-cell");
  td.colSpan = 8;

  if (editingIds.has(tid)) {
    const form = el("form", "tb-edit-form");
    const titleInput = el("input");
    titleInput.name = "title";
    titleInput.value = task.title || "";
    titleInput.placeholder = "Task title";
    titleInput.setAttribute("aria-label", "Task title");

    const detailInput = el("textarea");
    detailInput.name = "detail";
    detailInput.maxLength = 4000;
    detailInput.value = task.detail || "";
    detailInput.placeholder = "Plan notes or details (max 4000 chars)";
    detailInput.setAttribute("aria-label", "Task detail");

    const actions = el("div", "tb-detail-actions");
    const saveBtn = el("button", "tb-detail-btn", "Save");
    saveBtn.type = "submit";
    const cancelBtn = el("button", "tb-detail-btn", "Cancel");
    cancelBtn.type = "button";
    cancelBtn.addEventListener("click", () => {
      editingIds.delete(tid);
      paint();
    });
    actions.append(saveBtn, cancelBtn);
    form.append(titleInput, detailInput, actions);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const nextTitle = titleInput.value.trim() || task.title || "";
        await api("/api/tasks", { id: tid, title: nextTitle, detail: detailInput.value });
        editingIds.delete(tid);
        showErr("");
      } catch (err) {
        showErr(err);
      }
      await load();
    });
    td.append(form);
  } else {
    const box = el("div", "tb-detail-box");
    if (task.detail) {
      box.append(el("div", "tb-detail-text", String(task.detail)));
    } else {
      box.append(el("div", "tb-detail-empty", "No detail."));
    }
    const actions = el("div", "tb-detail-actions");
    const editBtn = el("button", "tb-detail-btn", "Edit");
    editBtn.type = "button";
    editBtn.addEventListener("click", () => {
      editingIds.add(tid);
      paint();
    });
    actions.append(editBtn);
    box.append(actions);
    td.append(box);
  }

  tr.append(td);
  return tr;
}

function fillSelect(sel, allLabel, values, current, format = (v) => v) {
  sel.textContent = "";
  const a = el("option", "", allLabel);
  a.value = "";
  sel.append(a);
  for (const v of values) {
    const o = el("option", "", format(v));
    o.value = v;
    if (format(v) !== v) o.title = v;
    sel.append(o);
  }
  sel.value = values.includes(current) ? current : "";
  return sel.value;
}

function updateBulkControls(shown) {
  if (!wrap) return;
  const selAllCb = wrap.querySelector(".tb-sel-all");
  const archBtn = wrap.querySelector(".tb-archive-btn");
  const shownIds = shown.map((t) => t.id).filter(Boolean);
  let selectedCount = 0;
  for (const id of shownIds) {
    if (bulkIds.has(id)) selectedCount++;
  }
  selAllCb.disabled = shownIds.length === 0;
  selAllCb.checked = shownIds.length > 0 && selectedCount === shownIds.length;
  selAllCb.indeterminate = selectedCount > 0 && selectedCount < shownIds.length;
  archBtn.disabled = archiveBusy || selectedCount === 0;
  archBtn.textContent = archiveBusy ? "Archiving…" : `Archive selected (${selectedCount})`;
}

function render(tasks) {
  if (!wrap) return;
  const groups = wrap.querySelector(".tb-groups");
  const pick = wrap.querySelector(".tb-filter");
  const statusP = wrap.querySelector(".tb-status");
  const ownerP = wrap.querySelector(".tb-owner-f");
  const trackP = wrap.querySelector(".tb-track-f");
  const flagsWrap = wrap.querySelector(".tb-flags-wrap");
  const flagBox = wrap.querySelector(".tb-flag-f");

  const threads = [...new Set(tasks.map((t) => t.thread).filter(Boolean))].sort();
  filter = fillSelect(pick, "All threads", threads, filter, shortThread);

  const presentStatuses = [...new Set(tasks.map((t) => statusOf(t)))];
  const orderedStatuses = STATUSES.filter((s) => presentStatuses.includes(s));
  const statusOpts = orderedStatuses.length ? orderedStatuses : STATUSES;
  statusFilter = fillSelect(statusP, "All statuses", statusOpts, statusFilter, (s) => LABEL[s] || s);

  const owners = [...new Set(tasks.map((t) => t.owner).filter(Boolean))].sort();
  ownerFilter = fillSelect(ownerP, "All owners", owners, ownerFilter);

  const tracks = [...new Set(tasks.map((t) => t.track).filter(Boolean))].sort();
  trackFilter = fillSelect(trackP, "All tracks", tracks, trackFilter);

  const allFlagNames = new Set();
  for (const t of tasks) {
    for (const f of flagsOf(t)) allFlagNames.add(f.name);
  }
  for (const k of [...flagFilter]) {
    if (!allFlagNames.has(k)) flagFilter.delete(k);
  }
  flagBox.textContent = "";
  const sortedFlags = [...allFlagNames].sort();
  flagsWrap.hidden = sortedFlags.length === 0;
  for (const name of sortedFlags) {
    const lbl = el("label", "tb-flag-opt");
    const cb = el("input");
    cb.type = "checkbox";
    cb.value = name;
    cb.checked = flagFilter.has(name);
    cb.addEventListener("change", () => {
      if (cb.checked) flagFilter.add(name);
      else flagFilter.delete(name);
      paint();
    });
    lbl.append(cb, document.createTextNode(name));
    flagBox.append(lbl);
  }

  const shown = tasks.filter(matchesFilters);
  updateBulkControls(shown);

  groups.textContent = "";
  if (!shown.length) {
    const msg = tasks.length
      ? "No tasks match the current filters."
      : "No departures. Add a task, or agents add them with task_add.";
    groups.append(el("div", "tb-empty", msg));
    return;
  }

  const byStatus = Object.create(null);
  for (const st of STATUSES) byStatus[st] = [];
  for (const t of shown) byStatus[statusOf(t)].push(t);

  for (const st of STATUSES) {
    const rows = byStatus[st];
    if (!rows.length) continue;

    const section = el("section", "tb-group");
    section.dataset.status = st;

    const head = el("div", "tb-ghead");
    head.append(el("h3", "tb-gname", LABEL[st] || st));
    head.append(el("span", "tb-gcount", String(rows.length)));
    section.append(head);

    const card = el("div", "tb-card");
    const table = el("table", "tb-table");
    const thead = el("thead");
    const hrow = el("tr");
    const thCb = el("th", "tb-c-cb");
    thCb.setAttribute("aria-label", "Select");
    hrow.append(
      thCb,
      el("th", "tb-c-time", "Time"),
      el("th", "tb-c-title", "Title"),
      el("th", "tb-c-no", "No."),
      el("th", "tb-c-thread", "Thread"),
      el("th", "tb-c-owner", "Owner"),
      el("th", "tb-c-status", "Status"),
      el("th", "tb-c-flags", "Flags"),
    );
    thead.append(hrow);
    table.append(thead);

    const tbody = el("tbody");
    for (const t of rows) {
      tbody.append(buildRow(t));
      if (t.id && expandedIds.has(t.id)) tbody.append(buildDetailRow(t));
    }
    table.append(tbody);

    card.append(table);
    section.append(card);
    groups.append(section);
  }
}

function paint() {
  if (wrap) render(currentTasks);
}

async function load() {
  if (!wrap) return;
  try {
    const d = await api("/api/tasks");
    if (!wrap || !wrap.isConnected) return;
    showErr("");
    currentTasks = Array.isArray(d && d.tasks) ? d.tasks : [];
    const alive = new Set(currentTasks.map((t) => t.id).filter(Boolean));
    for (const id of [...bulkIds]) {
      if (!alive.has(id)) bulkIds.delete(id);
    }
    render(currentTasks);
  } catch (e) {
    if (wrap && wrap.isConnected) showErr(e);
  }
}

async function loadWorkersChip() {
  const chip = wrap && wrap.querySelector(".tb-workers");
  if (!chip) return;
  try {
    const d = await api("/api/status?view=next");
    if (!wrap || !wrap.isConnected) return;
    const workers = Array.isArray(d && d.workers) ? d.workers : [];
    const running = workers.filter(
      (w) => w && !w.archived && (!w.status || /^(running|starting|launching)/i.test(String(w.status))),
    ).length;
    chip.textContent = "";
    chip.append(
      el("span", "tb-workers-dot"),
      document.createTextNode(`${running} ${running === 1 ? "worker" : "workers"} running`),
    );
    chip.classList.toggle("is-idle", running === 0);
    chip.hidden = false;
  } catch (_) {
    if (chip) chip.hidden = true;
  }
}

function fieldWrap(labelText, control) {
  const f = el("label", "tb-field");
  f.append(el("span", "", labelText), control);
  return f;
}

function build() {
  wrap = el("div", "tb-wrap");

  const head = el("div", "tb-head");
  head.append(el("h2", "tb-heading", "Task departures"));
  const meta = el("div", "tb-head-meta");
  const shareBtn = el("button", "tb-share-btn", "Share");
  shareBtn.type = "button";
  shareBtn.setAttribute("aria-label", "Share task board");
  const shareToast = el("span", "tb-share-toast");
  shareToast.hidden = true;
  let shareTimer = null;
  shareBtn.addEventListener("click", async () => {
    try {
      const q = filter ? `?thread=${encodeURIComponent(filter)}` : "";
      const res = await api(`/api/tasks/share${q}`);
      const md = (res && res.markdown) || "";
      let copied = false;
      if (navigator?.clipboard?.writeText) {
        try {
          await navigator.clipboard.writeText(md);
          copied = true;
        } catch (_) {
          copied = false;
        }
      }
      if (copied) {
        if (window.toast?.success) window.toast.success("Copied");
        else if (typeof window.toast === "function") window.toast("Copied");
        shareToast.textContent = "Copied";
        shareToast.hidden = false;
        if (shareTimer) clearTimeout(shareTimer);
        shareTimer = setTimeout(() => { shareToast.hidden = true; }, 2000);
      } else {
        const dlg = el("dialog", "tb-share-dialog");
        const box = el("div");
        box.style.cssText = "display:flex;flex-direction:column;gap:8px;min-width:280px;max-width:90vw;";
        const ta = el("textarea");
        ta.readOnly = true;
        ta.value = md;
        ta.rows = 12;
        ta.style.cssText = "width:100%;font-family:monospace;font-size:12px;box-sizing:border-box;resize:vertical;";
        const closeBtn = el("button", "tb-share-btn", "Close");
        closeBtn.type = "button";
        closeBtn.addEventListener("click", () => { dlg.close(); dlg.remove(); });
        box.append(ta, closeBtn);
        dlg.append(box);
        document.body.append(dlg);
        if (typeof dlg.showModal === "function") dlg.showModal();
        else dlg.setAttribute("open", "");
        ta.select();
      }
    } catch (err) {
      showErr(err);
    }
  });

  const workersChip = el("a", "tb-workers");
  workersChip.href = "#workers";
  workersChip.hidden = true;
  const clock = el("div", "tb-clock", hhmm());
  clock.setAttribute("aria-label", "Current time");
  meta.append(shareBtn, shareToast, workersChip, clock);
  head.append(meta);
  wrap.append(head);

  const add = el("form", "tb-add");
  const title = el("input");
  title.name = "title";
  title.placeholder = "New task";
  title.setAttribute("aria-label", "New task title");
  const thread = el("input");
  thread.name = "thread";
  thread.placeholder = "Thread (optional)";
  thread.setAttribute("aria-label", "Thread");
  const addBtn = el("button", "", "Add");
  addBtn.type = "submit";
  add.append(title, thread, addBtn);
  add.addEventListener("submit", async (e) => {
    e.preventDefault();
    const val = title.value.trim();
    if (!val) return;
    try {
      await api("/api/tasks", { title: val, thread: thread.value.trim(), status: "todo" });
      title.value = "";
      showErr("");
    } catch (err) {
      showErr(err);
    }
    await load();
  });
  wrap.append(add);

  const tools = el("div", "tb-tools");
  const pick = el("select", "tb-filter");
  pick.setAttribute("aria-label", "Filter by thread");
  pick.addEventListener("change", () => { filter = pick.value; paint(); });

  const statusP = el("select", "tb-status");
  statusP.setAttribute("aria-label", "Filter by status");
  statusP.addEventListener("change", () => { statusFilter = statusP.value; paint(); });

  const ownerP = el("select", "tb-owner-f");
  ownerP.setAttribute("aria-label", "Filter by owner");
  ownerP.addEventListener("change", () => { ownerFilter = ownerP.value; paint(); });

  const trackP = el("select", "tb-track-f");
  trackP.setAttribute("aria-label", "Filter by track");
  trackP.addEventListener("change", () => { trackFilter = trackP.value; paint(); });

  const flagsWrap = el("div", "tb-flags-wrap");
  flagsWrap.hidden = true;
  flagsWrap.append(el("span", "tb-flags-lbl", "Flags"), el("div", "tb-flag-f"));

  tools.append(
    fieldWrap("Thread", pick),
    fieldWrap("Status", statusP),
    fieldWrap("Owner", ownerP),
    fieldWrap("Track", trackP),
    flagsWrap,
  );
  wrap.append(tools);

  const errBox = el("div", "tb-err");
  errBox.setAttribute("role", "alert");
  wrap.append(errBox);

  const bulk = el("div", "tb-bulk");
  const selAllLbl = el("label", "tb-bulk-all");
  const selAllCb = el("input", "tb-sel-all");
  selAllCb.type = "checkbox";
  selAllCb.addEventListener("change", () => {
    const shown = currentTasks.filter(matchesFilters);
    if (selAllCb.checked) {
      for (const t of shown) if (t.id) bulkIds.add(t.id);
    } else {
      for (const t of shown) if (t.id) bulkIds.delete(t.id);
    }
    paint();
  });
  selAllLbl.append(selAllCb, document.createTextNode("Select all"));
  const archBtn = el("button", "tb-archive-btn", "Archive selected (0)");
  archBtn.type = "button";
  archBtn.disabled = true;
  archBtn.addEventListener("click", () => { archiveSelected().catch(() => {}); });
  bulk.append(selAllLbl, archBtn);
  wrap.append(bulk);

  wrap.append(el("div", "tb-groups"));
  wrap.append(el("section", "tb-group tb-schedules"));

  tick = setInterval(() => {
    if (!document.hidden && wrap && wrap.isConnected) clock.textContent = hhmm();
  }, 15000);
}

function unmount() {
  if (tick) { clearInterval(tick); tick = 0; }
  if (onPush) { window.removeEventListener("subway:push", onPush); onPush = null; }
  wrap?.remove();
  wrap = null;
  currentTasks = [];
  bulkIds.clear();
  expandedIds.clear();
  editingIds.clear();
  archiveBusy = false;
  filter = "";
  statusFilter = "";
  ownerFilter = "";
  trackFilter = "";
  flagFilter = new Set();
}

function formatNextRun(ts) {
  if (ts === undefined || ts === null || ts === "") return "—";
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return "—";
  const d = new Date(n > 1e12 ? n : n * 1000);
  if (isNaN(d)) return "—";
  return d.toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

function goalStatusLabel(st) {
  if (st === "met") return "Met";
  if (st === "gave_up") return "Gave up";
  return "Open";
}

function renderSchedules(schedules) {
  if (!wrap) return;
  const sec = wrap.querySelector(".tb-schedules");
  if (!sec) return;
  sec.textContent = "";

  const head = el("div", "tb-ghead");
  head.append(el("h3", "tb-gname", "Schedules"));
  head.append(el("span", "tb-gcount", String(schedules.length)));
  sec.append(head);

  if (!schedules.length) {
    sec.append(el("div", "tb-empty", "No schedules. Add one with schedule_add."));
    return;
  }

  const card = el("div", "tb-card");
  const table = el("table", "tb-table");
  const thead = el("thead");
  const hrow = el("tr");
  hrow.append(
    el("th", "", "Name"),
    el("th", "", "Every"),
    el("th", "", "Next"),
    el("th", "", "Goal"),
    el("th", "", "Runs"),
    el("th", "", "Actions"),
  );
  thead.append(hrow);
  table.append(thead);

  const tbody = el("tbody");
  for (const s of schedules) {
    const tr = el("tr", s.enabled ? "tb-row" : "tb-row is-dim");

    const tdName = el("td", "tb-c-title", s.name || "");
    tdName.dataset.label = "Name";
    tr.append(tdName);

    const tdEvery = el("td", "tb-c-no", s.cron || "");
    tdEvery.dataset.label = "Every";
    tr.append(tdEvery);

    const tdNext = el("td", "tb-c-time", s.enabled ? formatNextRun(s.next_run) : "Paused");
    tdNext.dataset.label = "Next";
    tr.append(tdNext);

    const tdGoal = el("td", "tb-sched-goal");
    tdGoal.dataset.label = "Goal";
    if (s.goal) {
      tdGoal.append(document.createTextNode(String(s.goal)));
      const st = String(s.goal_status || "open");
      const stCls = st === "met" ? "tb-sched-status" : (st === "gave_up" ? "tb-sched-status is-gave-up" : "tb-sched-status is-open");
      tdGoal.append(el("span", stCls, goalStatusLabel(st)));
    } else {
      tdGoal.textContent = "—";
    }
    tr.append(tdGoal);

    const runsText = `${Number(s.runs || 0)}${s.max_runs ? "/" + s.max_runs : ""}`;
    const tdRuns = el("td", "tb-c-no", runsText);
    tdRuns.dataset.label = "Runs";
    tr.append(tdRuns);

    const tdAct = el("td", "");
    tdAct.dataset.label = "Actions";
    const actBox = el("div", "tb-sched-actions");
    const toggleBtn = el("button", "tb-sched-btn", s.enabled ? "Pause" : "Resume");
    toggleBtn.type = "button";
    toggleBtn.addEventListener("click", async () => {
      try {
        await api("/api/schedules/toggle", { id: s.id, enabled: !s.enabled });
        showErr("");
      } catch (e) {
        showErr(e);
      }
      await loadSchedules();
    });
    const rmBtn = el("button", "tb-sched-btn", "Remove");
    rmBtn.type = "button";
    rmBtn.addEventListener("click", async () => {
      try {
        await api("/api/schedules/remove", { id: s.id });
        showErr("");
      } catch (e) {
        showErr(e);
      }
      await loadSchedules();
    });
    actBox.append(toggleBtn, rmBtn);
    tdAct.append(actBox);
    tr.append(tdAct);

    tbody.append(tr);
  }
  table.append(tbody);
  card.append(table);
  sec.append(card);
}

async function loadSchedules() {
  if (!wrap) return;
  try {
    const d = await api("/api/schedules");
    if (!wrap || !wrap.isConnected) return;
    renderSchedules(Array.isArray(d && d.schedules) ? d.schedules : []);
  } catch (e) {
    if (wrap && wrap.isConnected) showErr(e);
  }
}

function mount() {
  unmount();
  const [r] = (location.hash.slice(1) || "home").split("/");
  if (r !== ROUTE) return;
  const page = document.getElementById("page");
  if (!page) return;
  let styleEl = document.getElementById("tb-css");
  if (!styleEl) {
    styleEl = document.createElement("style");
    styleEl.id = "tb-css";
    document.head.append(styleEl);
  }
  styleEl.textContent = CSS;
  build();
  page.append(wrap);
  load();
  loadSchedules();
  loadWorkersChip();
  onPush = () => { if (wrap?.isConnected && !document.hidden) { load(); loadSchedules(); } };
  window.addEventListener("subway:push", onPush);
}

document.addEventListener("page:render", mount);
mount();
