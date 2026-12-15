/**
 * OpenCode plugin adapter for Subway Governor.
 *
 * OpenCode 2 loads `export default { id, setup(ctx) }` and runs
 * ctx.tool.hook("execute.before", fn) before every tool call; a rejected
 * promise stops the call. OpenCode 1 hook maps (a function export returning
 * { 'tool.execute.before': fn }) are no longer accepted.
 */
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

function getLatestUserMessageId(sessionId) {
  if (!sessionId) return null;
  try {
    const dbPath = path.join(os.homedir(), '.local', 'share', 'opencode', 'opencode.db');
    if (!fs.existsSync(dbPath)) return null;

    const res = spawnSync(
      'sqlite3',
      [
        dbPath,
        `SELECT id FROM session_message WHERE session_id='${sessionId.replace(/'/g, "''")}' AND type='user' ORDER BY seq DESC LIMIT 1;`,
      ],
      { windowsHide: true, encoding: 'utf8', timeout: 1000 }
    );
    if (res.status === 0 && res.stdout) {
      const val = res.stdout.trim();
      return val || null;
    }
  } catch (_e) {}
  return null;
}

// The installed copy lives in ~/.config/opencode/plugin, away from the repo:
// prefer SUBWAY_CLI, then the repo layout, then recorded server_py/python, then `subway` on PATH.
function governorCommand() {
  if (process.env.SUBWAY_CLI) return ['node', [process.env.SUBWAY_CLI]];
  const here = path.dirname(fileURLToPath(import.meta.url));
  const repoCli = path.join(path.dirname(here), 'bin', 'subway.js');
  if (fs.existsSync(repoCli)) return ['node', [repoCli]];
  try {
    const sdir = process.env.SUBWAY_DIR || (fs.existsSync(path.join(os.homedir(), '.subway')) ? path.join(os.homedir(), '.subway') : path.join(os.homedir(), '.subway-context'));
    const cfg = JSON.parse(fs.readFileSync(path.join(sdir, 'pi_budget_guard.json'), 'utf8'));
    if (cfg && cfg.server_py && fs.existsSync(String(cfg.server_py))) {
      const py = (cfg.python && fs.existsSync(String(cfg.python))) ? String(cfg.python) : 'python3';
      return [py, [String(cfg.server_py)]];
    }
  } catch (_e) {}
  if (process.platform === 'win32') return [process.env.ComSpec || 'cmd.exe', ['/d', '/s', '/c', 'subway']];
  return ['subway', []];
}

function hookGuard(sessionId, toolName, toolInput, cwd) {
  const [cmd, prefix] = governorCommand();
  const ev = JSON.stringify({ provider: 'opencode', tool_name: String(toolName||''), tool_input: toolInput||{}, session_id: String(sessionId||''), cwd: cwd || process.cwd() });
  const r = spawnSync(cmd, [...prefix, 'hook-guard'], { input: ev, encoding: 'utf8', timeout: 5000, shell: false, windowsHide: true });
  try { const o = JSON.parse(String(r.stdout||'{}')); const h = o.hookSpecificOutput||{}; if (h.permissionDecision==='deny') return h.permissionDecisionReason||'Blocked by Subway guard'; if (o.decision==='deny'||o.decision==='block') return o.reason||'Blocked by Subway guard'; } catch (_e) {}
  return null;
}

function checkTool(sessionId, toolName, toolInput) {
  let blockErr = null;
  try {
    let turnKey = null;
    try {
      turnKey = getLatestUserMessageId(sessionId);
    } catch (_e) {
      turnKey = null;
    }

    const [cmd, prefix] = governorCommand();
    const args = [...prefix, 'governor', 'check', '--provider', 'opencode', '--session', String(sessionId)];
    if (turnKey !== null && turnKey !== undefined) {
      args.push('--turn-key', String(turnKey));
    }

    const res = spawnSync(cmd, args, { windowsHide: true,
      input: JSON.stringify({ tool: toolName, input: toolInput }),
      encoding: 'utf8',
      timeout: 5000,
    });

    if (res && res.status === 2) {
      let reason = 'Blocked by governor';
      try {
        const out = JSON.parse(res.stdout || '{}');
        if (out.reason) reason = out.reason;
      } catch (_e) {}
      blockErr = new Error(reason);
    }
  } catch (_err) {
    // Any other failure allows the call: the governor must never break the agent.
  }
  if (blockErr) throw blockErr;
}

export default {
  id: 'subway.governor',
  setup(ctx) {
    // Subway workers have their own budgets and guards; the governor limits principals only.
    const independent = process.env.SUBWAY_THREAD_KIND === 'independent';
    if (process.env.SUBWAY_WORKER === '1' && !independent) return;
    ctx?.tool?.hook?.('execute.before', async (evt) => {
      const sessionId = evt?.sessionID || evt?.sessionId || '';
      const toolName = evt?.tool || evt?.name || '';
      const toolInput = evt?.input || evt?.args || {};
      if (independent) {
        const reason = hookGuard(sessionId, toolName, toolInput, process.cwd());
        if (reason) throw new Error(reason);
      }
      checkTool(sessionId, toolName, toolInput);
    });
  },
};
