/**
 * OpenCode plugin: first-hand live Manifest push for chats Subway does not start.
 *
 * On OpenCode bus events for a session it runs `python -m manifest.hook_push`
 * with {"provider":"opencode","session_id":...}; that reads only rows past the
 * session's cursor from OpenCode's own store and commits them to the Manifest,
 * so the HUD updates without the file watcher. Event-driven: one trailing
 * timer per burst, no polling. Subway workers are skipped (their pump streams them).
 */
import { spawn, execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const ROOT_PLACEHOLDER = '__SUBWAY_ROOT__';
const DEBOUNCE_MS = 600;

function subwayRoot() {
  const fromEnv = process.env.SUBWAY_ROOT;
  if (fromEnv && fs.existsSync(path.join(fromEnv, 'manifest', 'hook_push.py'))) return fromEnv;
  const baked = ROOT_PLACEHOLDER;
  if (!baked.startsWith('__') && fs.existsSync(path.join(baked, 'manifest', 'hook_push.py'))) return baked;
  return '';
}

function pythonCmd() {
  if (process.env.SUBWAY_PYTHON) return process.env.SUBWAY_PYTHON;
  return process.platform === 'win32' ? 'python' : 'python3';
}

function push(root, sessionID) {
  try {
    const child = spawn(pythonCmd(), ['-m', 'manifest.hook_push'], {
      cwd: root, stdio: ['pipe', 'ignore', 'ignore'], windowsHide: true, detached: false,
    });
    child.on('error', () => {});
    child.stdin.on('error', () => {});
    child.stdin.end(JSON.stringify({ provider: 'opencode', session_id: sessionID }));
    if (typeof child.unref === 'function') child.unref();
  } catch (_e) {
    // A Manifest push must never break the agent.
  }
}

function cutNotice(sessionID) {
  if (!sessionID) return '';
  try {
    const cmd = process.platform === 'win32' ? 'subway.cmd' : 'subway';
    const out = execFileSync(cmd, ['cut-notice', String(sessionID)], {
      timeout: 5000,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      shell: false,
      windowsHide: true,
    });
    return String(out || '').trim();
  } catch (_e) {
    return '';
  }
}

export default {
  id: 'subway.manifest',
  // OpenCode chat.message hook (signature unverified against installed OpenCode version).
  'chat.message': async (input, output) => {
    try {
      const sessionID = input?.sessionID || input?.sessionId || input?.session?.id || '';
      const notice = cutNotice(sessionID);
      if (notice && output && Array.isArray(output.parts)) {
        output.parts.push({ type: 'text', text: notice, synthetic: true });
      }
    } catch (_e) {
      // Revert notice must never break the agent.
    }
  },
  setup(ctx) {
    if (process.env.SUBWAY_WORKER === '1') return;
    const root = subwayRoot();
    if (!root) return;
    const timers = new Map();
    const schedule = (sessionID) => {
      const prev = timers.get(sessionID);
      if (prev) clearTimeout(prev);
      const t = setTimeout(() => { timers.delete(sessionID); push(root, sessionID); }, DEBOUNCE_MS);
      if (t && typeof t.unref === 'function') t.unref();
      timers.set(sessionID, t);
    };
    let unsubscribe = null;
    try {
      if (ctx && ctx.event && typeof ctx.event.subscribe === 'function') {
        unsubscribe = ctx.event.subscribe((evt) => {
          try {
            const type = String((evt && (evt.type || evt.name)) || '');
            if (type && !/^(message\.|session\.(idle|status|updated))/.test(type)) return;
            const data = (evt && (evt.data || evt.properties)) || {};
            const sessionID = data.sessionID || data.sessionId || (data.info && data.info.sessionID) || (data.part && data.part.sessionID);
            if (sessionID) schedule(String(sessionID));
          } catch (_e) {
            // ignore malformed events
          }
        });
      }
    } catch (_e) {
      unsubscribe = null;
    }
    return () => {
      for (const t of timers.values()) clearTimeout(t);
      timers.clear();
      if (typeof unsubscribe === 'function') { try { unsubscribe(); } catch (_e) {} }
    };
  },
};
