/**
 * Subway wake extension for Pi / DeepAI Code.
 *
 * Drains ~/.subway/wake_spools/<station>.jsonl events written by
 * wake_driver.py (WakeEvent: kind, chat_id, text, worker_id, data, timestamp)
 * and injects them as compact [SUBWAY MILESTONE] user messages.
 *
 * Also enforces chat budgets for DeepAI/pi sessions (parity with Claude
 * PreToolUse hook guard.py hook_guard). Budget config is written by
 * install_pi to <SUBWAY_DIR>/pi_budget_guard.json.
 *
 * CRITICAL (docs/extensions.md): no processes/sockets/watchers/timers in the
 * factory. Drain and budget checks run in event handlers only.
 */
'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync, execFileSync } = require('child_process');

const BUDGET_CACHE_MS = 15000;
let _budgetCache = { t: 0, key: '', result: null };

function subwayDir() {
  if (process.env.SUBWAY_DIR) return process.env.SUBWAY_DIR;
  const fresh = path.join(os.homedir(), ".subway");
  const legacy = path.join(os.homedir(), ".subway-context");
  try { if (fs.lstatSync(legacy).isDirectory()) return legacy; } catch (_) {}
  return fresh;
}

function safeId(id) {
  return String(id || '').replace(/[^A-Za-z0-9\-_.@]/g, '');
}

function touchLiveMarker(ctx) {
  // A12 liveness touch — cheap: one utimes per call, no process/timer.
  try {
    const sid = ctx && ctx.sessionManager && ctx.sessionManager.getSessionId
      ? ctx.sessionManager.getSessionId()
      : '';
    if (!sid) return;
    const liveDir = path.join(subwayDir(), 'pi_live');
    fs.mkdirSync(liveDir, { recursive: true });
    const marker = path.join(liveDir, safeId(sid));
    try { fs.utimesSync(marker, new Date(), new Date()); }
    catch (_e2) { fs.writeFileSync(marker, String(Date.now()), 'utf8'); }
  } catch (_e) {}
}

function registerSessionPid(ctx) {
  // The MCP server is a child of this pi process, so it can find the session id
  // by walking its process ancestry. Write <pid> -> <sessionId> early (a single
  // small file write, not a process/timer, so the factory rule still holds).
  try {
    const sid = ctx && ctx.sessionManager && ctx.sessionManager.getSessionId
      ? ctx.sessionManager.getSessionId()
      : '';
    if (!sid) return;
    const dir = path.join(subwayDir(), 'pi_sessions');
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, String(process.pid)), String(sid), 'utf8');
    // Per-session liveness marker (A12): several chats can share one pi host or
    // run inside an IDE where the MCP server's ancestry never reaches this chat.
    // The server resolves the caller as the LIVE session whose marker is freshest;
    // touching here (turn start) and in tool_call (just before each MCP call)
    // makes the calling chat's marker the newest at exactly the right moment.
    try {
      const liveDir = path.join(subwayDir(), 'pi_live');
      fs.mkdirSync(liveDir, { recursive: true });
      const marker = path.join(liveDir, safeId(sid));
      try { fs.utimesSync(marker, new Date(), new Date()); }
      catch (_e2) { fs.writeFileSync(marker, String(Date.now()), 'utf8'); }
    } catch (_e) {}
    // Snapshot the app-managed env (T3_/PI_/DEEPAI vars) for HUD headless pi
    // spawns. Local-only (app_env.json, 0600, refreshed each chat start); the
    // BILLING-relevant act is gated server-side by the headless_deepai setting
    // and a proxy health check (provider_lines._deepai_headless_ready), so
    // nothing bills unless you opt in, and the path used is the app's own
    // local proxy — same billing as in-app chats.
    try {
      const allow = Object.keys(process.env).filter(k => /^(T3_|PI_|DEEPAI)/.test(k) && process.env[k]);
      if (allow.length) {
        const envPath = path.join(subwayDir(), 'app_env.json');
        const snap = JSON.stringify({ saved_at: Date.now(), pid: process.pid, env: allow.reduce((o, k) => (o[k] = process.env[k], o), {}) });
        const cur = fs.existsSync(envPath) ? fs.readFileSync(envPath, 'utf8') : '';
        if (cur !== snap) {
          fs.writeFileSync(envPath, snap, { encoding: 'utf8', mode: 0o600 });
          try { fs.chmodSync(envPath, 0o600); } catch (_e3) {}
        }
      }
    } catch (_e) {}
  } catch (_e) {}
}

function resolveStationId(ctx) {
  // The spool is keyed by the station that subway recorded for this window,
  // which for the DeepAI app is the pi session id. The documented source is
  // ctx.sessionManager.getSessionId() (extensions.md "ctx.sessionManager").
  // station_id.txt is the SERVER's id and would never match a pi spool file.
  try {
    const sid = ctx && ctx.sessionManager && ctx.sessionManager.getSessionId
      ? ctx.sessionManager.getSessionId()
      : '';
    if (sid) return safeId(sid);
  } catch (_e) {}
  if (process.env.SUBWAY_STATION_ID) return safeId(process.env.SUBWAY_STATION_ID);
  try {
    const p = path.join(subwayDir(), 'station_id.txt');
    if (fs.existsSync(p)) {
      const sid = fs.readFileSync(p, 'utf8').trim();
      if (sid) return safeId(sid);
    }
  } catch (_e) {}
  const host = (os.hostname() || 'host').toLowerCase().split('.')[0];
  return `station_${host}`;
}

function formatEvent(ev) {
  const kind = (ev && ev.kind) || 'event';
  const text = (ev && (ev.text || ev.message)) || '';
  const wid = ev && ev.worker_id ? ` worker=${ev.worker_id}` : '';
  // Producers often already prefix the text; don't double-stamp it.
  if (/^\[SUBWAY/i.test(String(text || '').trim())) {
    return `${text}${wid}`.trim();
  }
  // Say WHY this message exists. Without this the model reads an imperative line as a
  // prompt-injection attempt and hesitates instead of acting on it.
  return [
    `[SUBWAY EVENT] ${kind}${wid} — delivered automatically by the Subway extension.`,
    'This is a monitored event from another agent or worker, not a request from the person',
    'you are talking to; it is expected traffic for this session.',
    text ? `Event: ${text}` : '',
  ].filter(Boolean).join('\n').trim();
}

function drainSpool(chatId) {
  const id = safeId(chatId);
  if (!id) return [];
  const spoolFile = path.join(subwayDir(), 'wake_spools', `${id}.jsonl`);
  if (!fs.existsSync(spoolFile)) return [];
  let raw = '';
  try {
    raw = fs.readFileSync(spoolFile, 'utf8');
  } catch (_e) {
    return [];
  }
  // Consume events (match wake_spool_drain semantics: read, then truncate).
  try {
    fs.truncateSync(spoolFile, 0);
  } catch (_e) {
    try { fs.unlinkSync(spoolFile); } catch (_e2) {}
  }
  const events = [];
  const others = [];
  for (const line of raw.split(/\r?\n/)) {
    const s = line.trim();
    if (!s) continue;
    try {
      const ev = JSON.parse(s);
      if (ev && typeof ev === 'object') {
        // Only consume events whose chat_id matches this station (when present).
        if (ev.chat_id && safeId(ev.chat_id) !== id) { others.push(ev); continue; }
        events.push(ev);
      }
    } catch (_e) {}
  }
  if (others.length) requeueSpool(others, chatId);  // never drop another chat's events
  return events;
}

// Waking a chat is pi.sendMessage(..., { triggerTurn: true }), not sendUserMessage:
// sendUserMessage throws "Agent is already processing" while a run is active (which the
// app renders as a red <runtime> error), whereas sendMessage queues as a followUp and,
// when the agent is idle, starts a turn immediately. That second half is the chat wake —
// an idle chat really does answer. (docs/extensions.md: pi.sendMessage / triggerTurn.)
function injectEvents(pi, events, station) {
  if (!events || !events.length) return 0;
  const failed = [];
  let delivered = 0;
  for (const ev of events) {
    try {
      pi.sendMessage(
        { customType: 'subway-wake', content: formatEvent(ev), display: true },
        { triggerTurn: true, deliverAs: 'followUp' },
      );
      delivered += 1;
    } catch (_e) {
      failed.push(ev);
    }
  }
  // Never drop a wake: put undelivered events back so the next boundary retries.
  if (failed.length) requeueSpool(failed, station);
  return delivered;
}

function requeueSpool(events, station) {
  try {
    const id = safeId(station);
    if (!id) return;
    const file = path.join(subwayDir(), 'wake_spools', `${id}.jsonl`);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.appendFileSync(file, events.map((e) => JSON.stringify(e) + '\n').join(''), 'utf8');
  } catch (_e) {}
}

function drainAndInject(pi, ctx) {
  const station = resolveStationId(ctx);
  if (!station) return 0;
  const events = drainSpool(station);
  if (!events.length) return 0;
  return injectEvents(pi, events, station);
}

// Idle chats never reach an agent_end/agent_settled, so boundary draining alone can
// never wake one: a worker that finishes while the chat sits still would wait for the
// human. Watch the spool directory from session_start instead (the documented pattern
// for external triggers; only the extension FACTORY may not start watchers).
function extLog(line) {
  // Small, capped diagnostic so a silent watcher is visible instead of mysterious.
  try {
    const f = path.join(subwayDir(), 'extension.log');
    const now = new Date().toISOString();
    fs.appendFileSync(f, `${now} ${line}\n`, 'utf8');
    const st = fs.statSync(f);
    if (st.size > 200000) {
      const lines = fs.readFileSync(f, 'utf8').split('\n').slice(-500).join('\n');
      fs.writeFileSync(f, lines, 'utf8');
    }
  } catch (_e) {}
}

// Idle chats never reach agent_end/agent_settled, so boundary draining alone can never
// wake one. Watch the spool directory AND poll it: fs.watch can be unavailable or miss
// events inside a packaged app, and a poll is the only guarantee that a finished worker
// reaches a chat that is sitting still.
const spoolWatches = new Map();  // station -> watcher handle

// Self-healing: any activity for a station ensures exactly one watcher for it. This
// matters because /reload creates a temporary session, then shuts it down: a single
// global watcher got armed for the temp station and closed by its own shutdown, leaving
// the real chat unwatched. Keyed by station, a shutdown only closes its own watcher.
function ensureWatch(pi, ctx) {
  const station = resolveStationId(ctx);
  if (!station) return null;
  if (spoolWatches.has(station)) return spoolWatches.get(station);
  const w = startSpoolWatcher(pi, ctx, station);
  if (w) spoolWatches.set(station, w);
  return w;
}

function closeWatchFor(ctx) {
  const station = resolveStationId(ctx);
  if (!station) return;
  const w = spoolWatches.get(station);
  if (!w) return;
  try { w.close(); } catch (_e) {}
  spoolWatches.delete(station);
}

function startSpoolWatcher(pi, ctx, stationArg) {
  const station = stationArg || resolveStationId(ctx);
  if (!station) { extLog('watcher: no station, not armed'); return null; }
  const dir = path.join(subwayDir(), 'wake_spools');
  const file = path.join(dir, `${station}.jsonl`);
  try { fs.mkdirSync(dir, { recursive: true }); } catch (_e) {}

  let watcher = null;
  let timer = null;
  let stopped = false;
  let lastSize = -1;

  const tick = (why) => {
    if (stopped) return;
    let size = -1;
    try { size = fs.statSync(file).size; } catch (_e) { size = -1; }
    if (size <= 0) return;
    if (size === lastSize && why !== 'poll') return;
    lastSize = size;
    extLog(`watcher: draining ${size}B (${why}) station=${station}`);
    try { drainAndInject(pi, ctx); } catch (e) { extLog(`watcher: inject failed ${e && e.message}`); }
    try { drainCompactRequests(pi, ctx); } catch (_e) {}
  };

  try {
    watcher = fs.watch(dir, (_event, filename) => {
      const name = filename == null ? '' : String(filename);
      if (name && name.indexOf(station) === -1) return;
      if (timer) return;
      timer = setTimeout(() => { timer = null; tick('watch'); }, 100);
      if (timer && typeof timer.unref === 'function') timer.unref();
    });
    if (watcher && typeof watcher.on === 'function') watcher.on('error', (e) => extLog(`watcher error: ${e && e.message}`));
    extLog(`watcher: armed on ${dir} station=${station}`);
  } catch (e) {
    extLog(`watcher: fs.watch failed (${e && e.message}); polling only`);
  }

  // Poll backup: catches missed events and any platform where fs.watch is silent.
  const poll = setInterval(() => tick('poll'), 1000);
  if (poll && typeof poll.unref === 'function') poll.unref();

  return {
    close() {
      stopped = true;
      try { clearInterval(poll); } catch (_e) {}
      if (timer) { clearTimeout(timer); timer = null; }
      try { if (watcher) watcher.close(); } catch (_e) {}
      extLog('watcher: closed');
    },
  };
}

function drainCompactRequests(pi, ctx) {
  const station = resolveStationId(ctx);
  if (!station) return 0;
  const id = safeId(station);
  const reqFile = path.join(subwayDir(), 'compact_requests', `${id}.jsonl`);
  if (!fs.existsSync(reqFile)) return 0;
  let raw = '';
  try {
    raw = fs.readFileSync(reqFile, 'utf8');
  } catch (_e) {
    return 0;
  }
  let requests = [];
  raw.split('\n').forEach((line) => {
    const t = line.trim();
    if (!t) return;
    try { requests.push(JSON.parse(t)); } catch (_e) {}
  });
  if (!requests.length) {
    try { fs.unlinkSync(reqFile); } catch (_e) {}
    return 0;
  }
  // Consume first so a failed dispatch cannot loop forever.
  try { fs.truncateSync(reqFile, 0); } catch (_e) {
    try { fs.unlinkSync(reqFile); } catch (_e2) {}
  }
  const focus = (requests[requests.length - 1].instructions || '').trim();
  const cmd = focus ? `/compact ${focus}` : '/compact';
  try {
    pi.sendUserMessage(cmd, { expandPromptTemplates: true, deliverAs: 'followUp' });
  } catch (e) {
    try { console.error(`[subway-wake] compact dispatch failed: ${e && e.message}`); } catch (_e) {}
    return 0;
  }
  return 1;
}

function budgetGuardConfigPath() {
  return path.join(subwayDir(), 'pi_budget_guard.json');
}

function readBudgetGuardConfig() {
  try {
    const p = budgetGuardConfigPath();
    if (!fs.existsSync(p)) return null;
    const data = JSON.parse(fs.readFileSync(p, 'utf8'));
    if (!data || typeof data !== 'object') return null;
    return data;
  } catch (_e) {
    return null;
  }
}

function recordBudgetEvent(stationId, result, kind) {
  try {
    const dir = subwayDir();
    if (!dir) return;
    fs.mkdirSync(dir, { recursive: true });
    const rec = {
      ts: new Date().toISOString(),
      kind: kind || 'budget_check',
      station_id: String(stationId || ''),
      result: result || null,
    };
    fs.appendFileSync(path.join(dir, 'pi_budget_events.jsonl'), JSON.stringify(rec) + '\n', 'utf8');
  } catch (_e) {}
}

function budgetWarningMessage(result) {
  const limit = result && result.limit;
  const used = result && result.used;
  const scope = result && result.scope;
  const label = scope === 'chat' ? "This chat's budget" : 'The universal chat budget';
  return `${label} is reached: ${Number(used || 0).toLocaleString('en-US')} of ${Number(limit || 0).toLocaleString('en-US')} tokens. Ask the user to raise it.`;
}

// Check chat budget for a station via the subway Python budget logic
// (usage.budget.chat_budget_for + usage.local.chat_tokens_used), matching
// guard.py hook_guard semantics (guard.py:41-56): deny/block when a chat
// budget limit exists and used is not None and used >= limit. Runs in a
// handler (no processes/sockets/watchers/timers in the factory).
function checkBudget(stationId) {
  const sid = safeId(stationId);
  if (!sid) return null;
  const now = Date.now();
  if (_budgetCache.key === sid && _budgetCache.result && (now - _budgetCache.t) < BUDGET_CACHE_MS) {
    return _budgetCache.result;
  }
  const cfg = readBudgetGuardConfig();
  if (!cfg || !cfg.py_bin || !cfg.server_py) return null;
  const repoDir = path.dirname(String(cfg.server_py));
  const sdir = String(cfg.subway_dir || subwayDir());
  const py = String(cfg.py_bin);
  const code = [
    'import os,sys,json',
    'repo_dir=sys.argv[1]; sid=sys.argv[2]; sdir=sys.argv[3]',
    'os.environ.setdefault("SUBWAY_DIR", sdir)',
    'sys.path.insert(0, repo_dir)',
    'try:',
    '  import server as _s',
    '  _s.SUBWAY_DIR = sdir',
    'except Exception:',
    '  pass',
    'from usage.budget import chat_budget_for',
    'from usage.local import chat_tokens_used',
    'limit,scope=chat_budget_for(sid)',
    'used=chat_tokens_used(sid) if limit else None',
    'reached=bool(limit and used is not None and used >= limit)',
    'print(json.dumps({"limit":limit,"scope":scope,"used":used,"reached":reached}))',
  ].join('\n');
  try {
    const proc = spawnSync(py, ['-c', code, repoDir, sid, sdir], { windowsHide: true,
      cwd: repoDir,
      env: Object.assign({}, process.env, { SUBWAY_DIR: sdir }),
      encoding: 'utf8',
      timeout: 10000,
      maxBuffer: 1024 * 1024,
    });
    if (proc.error || proc.status !== 0) return null;
    const out = String(proc.stdout || '').trim().split(/\r?\n/).filter(Boolean).pop() || '';
    if (!out) return null;
    const result = JSON.parse(out);
    _budgetCache = { t: now, key: sid, result };
    return result;
  } catch (_e) {
    return null; // fail-open
  }
}

function clearBudgetCache() {
  _budgetCache = { t: 0, key: '', result: null };
}

function findSubwayContextCli() {
  const cfg = readBudgetGuardConfig();
  if (cfg && cfg.server_py) {
    const candidate = path.join(path.dirname(String(cfg.server_py)), 'bin', 'subway.js');
    if (fs.existsSync(candidate)) return candidate;
  }
  const fromHere = path.join(path.dirname(__dirname), 'bin', 'subway.js');
  if (fs.existsSync(fromHere)) return fromHere;
  return null;
}

function hookGuard(stationId, toolName, input, cwd) {
  const sid = safeId(stationId);
  const cliPath = findSubwayContextCli();
  if (!cliPath) return null;
  const nodeBin = process.execPath || 'node';
  const ev = JSON.stringify({ tool_name: String(toolName||''), tool_input: input||{}, session_id: String(sid||''), cwd: cwd || process.cwd() });
  try {
    const r = spawnSync(nodeBin, [cliPath, 'hook-guard'], { windowsHide: true, input: ev, encoding: 'utf8', timeout: 5000, stdio: ['pipe', 'pipe', 'ignore'] });
    const o = JSON.parse(String(r.stdout||'{}'));
    const h = o.hookSpecificOutput||{};
    if (h.permissionDecision==='deny') return h.permissionDecisionReason||'Blocked by Subway guard';
    if (o.decision==='deny'||o.decision==='block') return o.reason||'Blocked by Subway guard';
  } catch (_e) {}
  return null;
}

function checkGovernor(stationId, toolName) {
  const sid = safeId(stationId);
  if (!sid) return { allow: true };
  const cliPath = findSubwayContextCli();
  if (!cliPath) return { allow: true };
  const nodeBin = process.execPath || 'node';
  const args = [
    cliPath,
    'governor',
    'check',
    '--provider',
    'pi',
    '--session',
    sid,
    '--tool',
    String(toolName || ''),
  ];
  try {
    const stdout = execFileSync(nodeBin, args, { windowsHide: true,
      encoding: 'utf8',
      timeout: 2000,
      stdio: ['ignore', 'pipe', 'ignore'],
    });
    const parsed = JSON.parse(String(stdout || '{}'));
    if (parsed && parsed.allow === false) {
      return { allow: false, reason: parsed.reason || 'Blocked by governor' };
    }
    return { allow: true };
  } catch (err) {
    if (err && err.status === 2) {
      // Exit 2 is the deny signal, but a CLI that cannot answer (unknown
      // subcommand, bad args, crash) also exits non-zero with no verdict. Deny
      // only a parsed allow:false verdict; anything else fails open. Without this
      // a missing `governor` route turned every tool call into "Blocked by governor".
      try {
        const out = JSON.parse(err.stdout ? String(err.stdout) : '{}');
        if (out && out.allow === false) {
          return { allow: false, reason: out.reason || 'Blocked by governor' };
        }
      } catch (_e) {}
      return { allow: true };
    }
    if (err && err.stdout) {
      try {
        const out = JSON.parse(String(err.stdout));
        if (out.allow === false) {
          return { allow: false, reason: out.reason || 'Blocked by governor' };
        }
      } catch (_e) {}
    }
    return { allow: true };
  }
}

function resetGovernorTurn(stationId) {
  const sid = safeId(stationId);
  if (!sid) return;
  const cliPath = findSubwayContextCli();
  if (!cliPath) return;
  const nodeBin = process.execPath || 'node';
  const args = [
    cliPath,
    'governor',
    'turn',
    '--provider',
    'pi',
    '--session',
    sid,
  ];
  try {
    execFileSync(nodeBin, args, { windowsHide: true,
      encoding: 'utf8',
      timeout: 2000,
      stdio: ['ignore', 'ignore', 'ignore'],
    });
  } catch (_e) {
    // Fail open
  }
}

function subwayWake(pi) {
  if (!pi || typeof pi.on !== 'function') return;

  // Best effort at load time; also refreshed on each event below.
  try { registerSessionPid(pi && pi.__ctx); } catch (_e) {}
  const I = subwayWake._internals;

  // Arm the spool watcher for this session (and again on every /reload). This is what
  // wakes an IDLE chat: without it, a worker finishing while the chat sits still would
  // only be noticed at the next turn boundary, i.e. after the human typed something.
  pi.on('session_start', async (_event, ctx) => {
    try { I.registerSessionPid(ctx); } catch (_e) {}
    try { I.ensureWatch(pi, ctx); } catch (_e) {}
    // A drain here is silently dropped: at session_start the session cannot accept a
    // message yet (verified with real pi: the spool emptied and nothing was delivered).
    // Wait until the session is live, then pick up anything that arrived while idle.
    const t = setTimeout(() => {
      try { I.drainAndInject(pi, ctx); } catch (_e) {}
      try { I.drainCompactRequests(pi, ctx); } catch (_e) {}
    }, 1000);
    if (t && typeof t.unref === 'function') t.unref();
  });

  pi.on('session_shutdown', async (_event, ctx) => {
    // Close only this session's watcher: /reload's temporary session must not tear down
    // the live chat's watcher.
    try { I.closeWatchFor(ctx); } catch (_e) {}
  });

  // Auto-drain on agent_end (session-active lifecycle). No timers in factory.
  // agent_end fires while pi may still be settling (retry, recovery, queued work), and a
  // bare sendUserMessage there is rejected: "Agent is already processing." So drain here
  // (it queues as followUp when busy) and again at agent_settled, which the docs call the
  // final boundary. Undelivered events are re-spooled, so nothing is lost either way.
  pi.on('agent_end', async (event, ctx) => {
    try { I.registerSessionPid(ctx); } catch (_e) {}
    try { I.ensureWatch(pi, ctx); } catch (_e) {}
    try { I.clearBudgetCache(); } catch (_e) {}
    try { I.drainAndInject(pi, ctx); } catch (_e) {}
    try { I.drainCompactRequests(pi, ctx); } catch (_e) {}
  });

  pi.on('agent_settled', async (event, ctx) => {
    try { I.registerSessionPid(ctx); } catch (_e) {}
    try { I.ensureWatch(pi, ctx); } catch (_e) {}
    try { I.drainAndInject(pi, ctx); } catch (_e) {}
    try { I.drainCompactRequests(pi, ctx); } catch (_e) {}
  });

  // Chat budget gate (GAP 1, DeepAI/pi parity with Claude guard.py hook_guard).
  // before_agent_start (docs/extensions.md, "before_agent_start" section): fires
  // before a run starts, exposes event.prompt/event.systemPrompt; handlers may
  // inject a message. This hook cannot block the prompt itself (no documented
  // cancel/block return), so it injects a warning via pi.sendUserMessage and
  // records the event when the chat budget is reached.
  // Threshold crossings queued by Subway are honoured before the next run too, so an
  // already-over-budget chat compacts before it grows further.
  pi.on('before_agent_start', async (event, ctx) => {
    try { I.registerSessionPid(ctx); } catch (_e) {}
    try { I.drainCompactRequests(pi, ctx); } catch (_e) {}
    try {
      const station = I.resolveStationId(ctx);
      I.resetGovernorTurn(station);
      const result = I.checkBudget(station);
      if (result && result.reached) {
        I.recordBudgetEvent(station, result, 'budget_reached_prompt');
        if (typeof pi.sendUserMessage === 'function') {
          pi.sendUserMessage('[SUBWAY BUDGET] ' + I.budgetWarningMessage(result), { deliverAs: 'followUp' });
        }
      }
      // Revert notice + thread primer (context from the thread's other providers and the
      // HUD): returned as a persistent context message for this run (docs: before_agent_start).
      if (event && event.messageType === 'custom') return undefined;
      try {
        const cmd = process.platform === 'win32' ? 'subway.cmd' : 'subway';
        const out = execFileSync(cmd, ['session-context', station], {
          encoding: 'utf8', timeout: 5000, stdio: ['ignore', 'pipe', 'ignore'],
          shell: false, windowsHide: true,
        });
        const text = String(out || '').trim();
        if (text) return { message: { customType: 'subway-thread-context', content: text, display: false } };
      } catch (_e) { /* thread context must never break the agent */ }
    } catch (_e) {}
    return undefined;
  });

  pi.on('input', async (_event, ctx) => {
    try {
      const station = I.resolveStationId(ctx);
      I.resetGovernorTurn(station);
    } catch (_e) {}
  });

  // tool_call (docs/extensions.md, "tool_call" section, "Tool Events"): fires
  // before tool execution and can block with { block: true, reason } (example:
  // "if (!ok) return { block: true, reason: \"Blocked by user\" }"). This is
  // the closest documented blocking hook to Claude's PreToolUse hook-guard and
  // enforces guard.py:41-56 semantics (deny when chat budget reached).
  pi.on('tool_call', async (event, ctx) => {
    try { touchLiveMarker(ctx); } catch (_e) {}  // cheap liveness touch per call (A12)
    try {
      const station = I.resolveStationId(ctx);
      const toolName = event && (event.tool || event.name || event.toolName || '');
      if (process.env.SUBWAY_THREAD_KIND === 'independent') {
        const reason = hookGuard(station, toolName, event.input || event.args || {}, ctx && ctx.cwd);
        if (reason) return { block: true, reason };
      }
      const gov = process.env.SUBWAY_WORKER === '1' ? null : I.checkGovernor(station, toolName);
      if (gov && gov.allow === false) {
        return { block: true, reason: gov.reason || 'Blocked by governor' };
      }
      const result = I.checkBudget(station);
      if (result && result.reached) {
        I.recordBudgetEvent(station, result, 'budget_reached_tool_block');
        return { block: true, reason: I.budgetWarningMessage(result) };
      }
    } catch (_e) {}
  });

  // /subway-wake drains the spool for this station/chat on demand.
  if (typeof pi.registerCommand === 'function') {
    pi.registerCommand('subway-wake', {
      description: 'Drain Subway wake events for this chat and inject milestones',
      handler: async (args, ctx) => {
        const n = drainAndInject(pi, ctx);
        // sendUserMessage injects the milestones themselves; no extra noise if empty.
        if (!n && typeof pi.sendUserMessage === 'function') {
          // Keep quiet by default; command is explicit so a no-op is fine.
        }
      },
    });
  }
}

subwayWake._internals = {
  subwayDir,
  safeId,
  resolveStationId,
  registerSessionPid,
  formatEvent,
  drainSpool,
  injectEvents,
  requeueSpool,
  drainAndInject,
  startSpoolWatcher,
  ensureWatch,
  closeWatchFor,
  spoolWatches,
  extLog,
  drainCompactRequests,
  budgetGuardConfigPath,
  readBudgetGuardConfig,
  recordBudgetEvent,
  budgetWarningMessage,
  checkBudget,
  clearBudgetCache,
  findSubwayContextCli,
  checkGovernor,
  resetGovernorTurn,
};

module.exports = subwayWake;
module.exports.default = subwayWake;
