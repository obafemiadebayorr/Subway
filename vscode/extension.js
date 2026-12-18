const vscode = require('vscode');
const fs = require('fs');
const path = require('path');
const os = require('os');
const http = require('http');
const net = require('net');
const crypto = require('crypto');
const cp = require('child_process');
const EXT_VERSION = require('./package.json').version;
// Must live inside the extension folder: a path like ../extensions/inline-estimate
// resolves outside the installed extension and stops activate() from running at all.
const est = require('./inline-estimate');
const clipboardImage = require('./clipboard_image');

const terminalStates = new WeakMap();
const activeTerminals = new Set();
const eventRetryBuffer = [];
let eventPostChain = Promise.resolve();
let pollInterval = null;
let probeWatcher = null;
let runsWatcher = null;
const PROBE_REQUEST_FILE = 'inline_probe_request.json';
const AGY_REGISTRY_REFRESH_MS = 30000;
const AGY_FALLBACK_POLL_MS = 1000;
let heartbeatInterval = null;
let notificationWatcher = null;
let probeRunning = false;
let hudSharingEnabled = false;
let sharingPollInterval = null;
let hudPanel = null;
// The HUD keeps its place when its tab or sidebar is hidden; low-memory machines can release it instead.
function keepHudAlive() {
  return vscode.workspace.getConfiguration('subway').get('hud.keepAliveWhenHidden', true) !== false;
}
const hudReloaders = new Set();  // one per open HUD tab/sidebar: the Reload button re-sets each
let extensionUri = null;
let globalStorageDir = null;
let lastStartMissingPython = false;

function isTerminalSharingActive() {
  const vsSetting = vscode.workspace.getConfiguration('subway').get('terminalSharing.enabled', false);
  return !!(hudSharingEnabled || vsSetting);
}

async function updateHudSharingStatus() {
  const data = await getJson('/api/terminals');
  if (data && typeof data.sharing === 'boolean') {
    hudSharingEnabled = data.sharing;
  }
}

function getHudPort() {
  try {
    const hudPath = path.join(subwayHomeFile(), 'hud.json');
    if (fs.existsSync(hudPath)) {
      const data = JSON.parse(fs.readFileSync(hudPath, 'utf8'));
      if (data && data.port) {
        return Number(data.port);
      }
    }
  } catch (e) {}
  return 7890;
}

async function hudWebUri(port) {
  const wf = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || '';
  const local = vscode.Uri.parse(`http://127.0.0.1:${port}/` + (wf ? `?folder=${encodeURIComponent(wf)}` : ''));
  return (await vscode.env.asExternalUri(local)).toString(true);  // forwards the port in SSH/WSL/containers
}

function hudHtml(src, cspSource) {
  const origin = new URL(src).origin;
  return `<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; frame-src ${origin} http://127.0.0.1:* http://localhost:*; style-src 'unsafe-inline' ${cspSource}; script-src 'unsafe-inline';">
<style>html,body,iframe{margin:0;padding:0;border:0;width:100%;height:100%;overflow:hidden;background:transparent}</style>
</head><body><iframe src="${src}" allow="clipboard-read; clipboard-write; microphone; autoplay"></iframe>
<script>(()=>{const vs=acquireVsCodeApi(),fr=document.querySelector('iframe'),o=${JSON.stringify(origin)};
window.addEventListener('message',e=>{const d=e.data||{};
if(e.source===fr.contentWindow&&e.origin===o&&d.type==='subway-clipboard-read'){vs.postMessage({type:'clipboard-read',id:String(d.id||''),image:!!d.image});}
else if(e.source===fr.contentWindow&&e.origin===o&&d.type==='subway-clipboard-write'){vs.postMessage({type:'clipboard-write',text:String(d.text||'')});}
else if(e.source!==fr.contentWindow&&d.type==='clipboard-text'){fr.contentWindow.postMessage({type:'subway-clipboard-text',id:d.id,text:d.text},o);}
else if(e.source!==fr.contentWindow&&d.type==='clipboard-image'){fr.contentWindow.postMessage({type:'subway-clipboard-image',id:d.id,name:d.name,mime:d.mime,data:d.data,error:d.error},o);}});})();</script>
</body></html>`;
}

function hudDownHtml(cspSource, remoteName) {
  const remoteMsg = remoteName
    ? `<p>Subway runs on the machine with your code. Start it there with: <code>subway hud --no-open</code></p>`
    : `<p>The Subway HUD is not running on this machine.</p>`;
  return `<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline' ${cspSource}; script-src 'unsafe-inline';">
<style>body{font-family:var(--vscode-font-family,sans-serif);color:var(--vscode-foreground);background:var(--vscode-editor-background);padding:16px;line-height:1.4}
button{color:var(--vscode-button-foreground);background:var(--vscode-button-background);border:0;padding:6px 12px;border-radius:2px;cursor:pointer}
button:hover{background:var(--vscode-button-hoverBackground)}code{font-family:var(--vscode-editor-font-family,monospace)}</style>
</head><body><h3>Subway HUD</h3>${remoteMsg}
<p><button id="start">Start Subway</button></p>
<script>const vscode=acquireVsCodeApi();document.getElementById('start').addEventListener('click',()=>vscode.postMessage({type:'start'}));</script>
</body></html>`;
}

async function resolveHudHtml(webview) {
  const port = getHudPort();
  const ok = await checkHealth(port);
  if (!ok) return { html: hudDownHtml(webview.cspSource, vscode.env.remoteName), ok: false, port };
  const src = await hudWebUri(port);
  return { html: hudHtml(src, webview.cspSource), ok: true, port };
}

async function attachHudWebview(webview, owner, onRefresh) {
  webview.options = { enableScripts: true };
  let silent = false;
  const set = async () => {
    const res = await resolveHudHtml(webview);
    // A changed document makes the webview reload the HUD page (new shims, fresh state).
    webview.html = res.html + `<!-- ${Date.now()} -->`;
    if (silent) return;
    if (!res.ok && vscode.env.remoteName) {
      vscode.window.showInformationMessage(
        'Subway runs on the machine with your code. Start it there with: subway hud --no-open',
        'Start Subway'
      ).then((pick) => { if (pick === 'Start Subway') vscode.commands.executeCommand('subway.runServer'); });
    }
  };
  webview.onDidReceiveMessage(async (msg) => {
    if (msg && msg.type === 'clipboard-write') {  // copy/cut from the HUD iframe, which can't reach the clipboard itself
      try { await vscode.env.clipboard.writeText(String(msg.text || '').slice(0, 1000000)); } catch (e) {}
      return;
    }
    if (msg && msg.type === 'clipboard-read') {  // the HUD iframe gets no paste event inside a webview
      if (msg.image) {  // the webview clipboard is text-only: read the OS image on this host
        let img = null;
        try { img = await clipboardImage.readClipboardImage(); } catch (e) {}
        if (!img && typeof clipboardImage.readImageFileUrl === 'function') {
          try { img = clipboardImage.readImageFileUrl(await vscode.env.clipboard.readText()); } catch (e) {}
        }
        if (img && img.data && img.size <= clipboardImage.MAX_BYTES) {
          webview.postMessage({ type: 'clipboard-image', id: msg.id, name: img.name, mime: img.mime || 'image/png', data: img.data });
        } else {
          webview.postMessage({ type: 'clipboard-image', id: msg.id, error: img && img.size > clipboardImage.MAX_BYTES ? 'too large' : 'no image' });
        }
        return;
      }
      let text = '';
      try { text = await vscode.env.clipboard.readText(); } catch (e) {}
      webview.postMessage({ type: 'clipboard-text', id: msg.id, text });
      return;
    }
    if (msg && msg.type === 'start') {
      await vscode.commands.executeCommand('subway.runServer');
      // Give the server a moment to come up, then reload.
      for (let i = 0; i < 20; i++) {
        await new Promise((r) => setTimeout(r, 250));
        if (await checkHealth(getHudPort())) break;
      }
      await set();
      if (onRefresh) onRefresh();
    }
  });
  const reload = () => { silent = true; return set().finally(() => { silent = false; }); };
  hudReloaders.add(reload);
  if (owner && owner.onDidDispose) owner.onDidDispose(() => hudReloaders.delete(reload));
  await set();
}

// Fill the window with the HUD tab. Commands differ by editor and version, so each is tried and a
// missing one is skipped: the newer single command first, then the older pieces.
async function maximizeHud() {
  if (!vscode.workspace.getConfiguration('subway').get('hud.openMaximized', true)) return;
  const run = async (id) => { try { await vscode.commands.executeCommand(id); return true; } catch (_) { return false; } };
  const ids = await vscode.commands.getCommands(true).catch(() => []);
  const has = (id) => ids.includes(id);
  if (has('workbench.action.maximizeEditorHideSidebar')) await run('workbench.action.maximizeEditorHideSidebar');
  else {
    if (has('workbench.action.closeSidebar')) await run('workbench.action.closeSidebar');
    // Not toggleMaximizeEditorGroup: a second open would un-maximize.
    if (has('workbench.action.minimizeOtherEditors')) await run('workbench.action.minimizeOtherEditors');
  }
  if (has('workbench.action.closeAuxiliaryBar')) await run('workbench.action.closeAuxiliaryBar');
  if (has('workbench.action.closePanel')) await run('workbench.action.closePanel');
}

function openHudPanel() {
  if (hudPanel) {
    hudPanel.reveal(vscode.ViewColumn.Active);
    maximizeHud();
    return hudPanel;
  }
  const panel = vscode.window.createWebviewPanel('subway.hud', 'Subway', vscode.ViewColumn.Active, {
    enableScripts: true,
    retainContextWhenHidden: keepHudAlive(),
  });
  hudPanel = panel;
  if (extensionUri) panel.iconPath = vscode.Uri.joinPath(extensionUri, 'media', 'subway.svg');
  panel.onDidDispose(() => { if (hudPanel === panel) hudPanel = null; });
  attachHudWebview(panel.webview, panel);
  maximizeHud();
  return panel;
}

function checkHealth(port) {
  return new Promise((resolve) => {
    const req = http.get(`http://127.0.0.1:${port}/healthz`, { timeout: 2000 }, (res) => {
      resolve(res.statusCode >= 200 && res.statusCode < 400);
    });
    req.on('error', () => resolve(false));
    req.on('timeout', () => {
      req.destroy();
      resolve(false);
    });
  });
}

function getHudToken() {
  try {
    const tokenPath = path.join(subwayHomeFile(), 'hud_token');
    return fs.readFileSync(tokenPath, 'utf8').trim();
  } catch (e) {
    return '';
  }
}

function postJson(pathStr, bodyObj) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (result) => {
      if (!settled) {
        settled = true;
        resolve(result);
      }
    };
    try {
      const req = http.request({
        hostname: '127.0.0.1',
        port: getHudPort(),
        path: pathStr,
        method: 'POST',
        timeout: 2000,
        headers: {
          'X-Subway-Token': getHudToken(),
          'Content-Type': 'application/json'
        }
      }, (res) => {
        res.resume();
        finish(res.statusCode >= 200 && res.statusCode < 300);
      });
      req.on('error', () => finish(false));
      req.on('timeout', () => {
        req.destroy();
        finish(false);
      });
      req.end(JSON.stringify(bodyObj));
    } catch (e) {
      finish(false);
    }
  });
}

function getJson(pathStr) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (result) => {
      if (!settled) {
        settled = true;
        resolve(result);
      }
    };
    try {
      const req = http.request({
        hostname: '127.0.0.1',
        port: getHudPort(),
        path: pathStr,
        method: 'GET',
        timeout: 2000,
        headers: {
          'X-Subway-Token': getHudToken(),
          'Content-Type': 'application/json'
        }
      }, (res) => {
        let response = '';
        res.setEncoding('utf8');
        res.on('data', (chunk) => { response += chunk; });
        res.on('end', () => {
          if (res.statusCode < 200 || res.statusCode >= 300) {
            finish(null);
            return;
          }
          try {
            finish(JSON.parse(response));
          } catch (e) {
            finish(null);
          }
        });
      });
      req.on('error', () => finish(null));
      req.on('timeout', () => {
        req.destroy();
        finish(null);
      });
      req.end();
    } catch (e) {
      finish(null);
    }
  });
}

function getTerminalState(terminal) {
  let entry = terminalStates.get(terminal);
  if (!entry) {
    entry = {
      id: crypto.randomUUID(),
      windowId: vscode.env.sessionId,
      sharing: false,
      allowCommands: false,
      runInFlight: false
    };
    terminalStates.set(terminal, entry);
    activeTerminals.add(terminal);
  }
  return entry;
}

function terminalOptInBody(terminal, entry) {
  return {
    terminal_id: entry.id,
    name: terminal.name,
    window_id: entry.windowId,
    folder: (vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || ''),
    share_enabled: entry.sharing,
    allow_commands: entry.allowCommands,
    shell_integration: !!terminal.shellIntegration
  };
}

function bufferTerminalEvent(pathStr, body) {
  if (eventRetryBuffer.length >= 50) eventRetryBuffer.shift();
  eventRetryBuffer.push({ path: pathStr, body });
}

function postTerminalEvent(body) {
  if (!isTerminalSharingActive()) return;
  eventPostChain = eventPostChain.then(async () => {
    if (!isTerminalSharingActive()) {
      eventRetryBuffer.length = 0;
      return;
    }
    while (eventRetryBuffer.length) {
      if (!isTerminalSharingActive()) {
        eventRetryBuffer.length = 0;
        return;
      }
      const queued = eventRetryBuffer[0];
      if (!(await postJson(queued.path, queued.body))) break;
      eventRetryBuffer.shift();
    }
    if (!(await postJson('/api/terminal_event', body))) {
      if (isTerminalSharingActive()) {
        bufferTerminalEvent('/api/terminal_event', body);
      }
    }
  });
}

async function readExecutionOutput(execution) {
  let output = '';
  try {
    for await (const chunk of execution.read()) {
      output += chunk;
      if (output.length > 65536) {
        output = output.slice(0, 65536);
        break;
      }
    }
  } catch (err) {
    // Some shells and terminals do not support reading execution output.
  }
  return output;
}

async function pollTerminalRuns(terminal, entry) {
  if (entry.pollInFlight || entry.runInFlight) return;
  entry.pollInFlight = true;
  try {
    const data = await getJson(`/api/pending_runs?terminal_id=${encodeURIComponent(entry.id)}`);
    if (terminalStates.get(terminal) !== entry || !data || !Array.isArray(data.runs)) return;
    const run = data.runs.find((candidate) => candidate.status === 'pending');
    if (!run) return;

    entry.runInFlight = true;
    if (!terminal.shellIntegration) {
      await postJson('/api/run_result', {
        run_id: run.id, output: '', exit_code: null, error: 'no shell integration'
      });
      entry.runInFlight = false;
      return;
    }

    const pendingRun = { runId: run.id, execution: null };
    entry.pendingRun = pendingRun;
    try {
      pendingRun.execution = terminal.shellIntegration.executeCommand(run.command);
    } catch (err) {
      await postJson('/api/run_result', {
        run_id: run.id, output: '', exit_code: null, error: 'execution failed'
      });
      entry.pendingRun = null;
      entry.runInFlight = false;
    }
  } finally {
    entry.pollInFlight = false;
  }
}

function sendProbeResultOverTcp(port, data, log) {
  const p = Number(port);
  if (!Number.isFinite(p) || p <= 0) return;
  try {
    const sock = net.createConnection({ host: '127.0.0.1', port: p }, () => {
      const payload = JSON.stringify({
        nonce: data.nonce || '',
        text: data.text || '',
        method: data.method || 'extension',
        duration_ms: typeof data.ms === 'number' ? data.ms : 0,
      }) + '\n';
      sock.end(payload, 'utf8');
    });
    sock.on('error', (err) => {
      if (typeof log === 'function') log(`Inline probe TCP send failed: ${err && err.message ? err.message : String(err)}`);
    });
    sock.setTimeout(3000, () => { try { sock.destroy(); } catch (_) {} });
  } catch (err) {
    if (typeof log === 'function') log(`Inline probe TCP send failed: ${err && err.message ? err.message : String(err)}`);
  }
}

// Nothing reads inline_probe.json anymore; Subway blocks on the TCP listener instead.
function emitProbeResult(data, log, opts) {
  if (opts && opts.port) sendProbeResultOverTcp(opts.port, data, log);
}

function claimProbeRequest() {
  const reqPath = path.join(subwayHomeFile(), PROBE_REQUEST_FILE);
  let req = null;
  try {
    req = JSON.parse(fs.readFileSync(reqPath, 'utf8'));
  } catch (_) {
    return null;
  }

  if (
    !req ||
    typeof req.nonce !== 'string' ||
    req.nonce.length < 16 ||
    typeof req.expires_at !== 'number' ||
    Date.now() >= req.expires_at * 1000 ||
    req.used
  ) {
    return null;
  }

  const claimedPath = reqPath + '.claimed-' + process.pid;
  try {
    fs.renameSync(reqPath, claimedPath);
  } catch (_) {
    return null;
  }

  try {
    const updated = {
      ...req,
      used: true,
      claimed_by: process.pid,
      claimed_version: EXT_VERSION
    };
    const tmpPath = `${reqPath}.tmp-${process.pid}`;
    fs.writeFileSync(tmpPath, JSON.stringify(updated, null, 2), 'utf8');
    fs.renameSync(tmpPath, reqPath);
  } catch (_) {}

  try {
    fs.unlinkSync(claimedPath);
  } catch (_) {}

  return req;
}

function playNotificationChime() {
  try {
    const cp = require('child_process');
    if (process.platform === 'darwin') {
      cp.exec('afplay /System/Library/Sounds/Glass.aiff', () => {});
    } else if (process.platform === 'win32') {
      cp.exec('powershell -NoProfile -Command "(New-Object Media.SoundPlayer \'C:\\Windows\\Media\\notify.wav\').PlaySync()"', { windowsHide: true }, () => {});
    } else if (process.platform === 'linux') {
      cp.exec('paplay /usr/share/sounds/freedesktop/stereo/complete.oga || aplay /usr/share/sounds/alsa/Front_Center.wav', () => {});
    }
  } catch (_) {}
}

function checkNotifications() {
  try {
    const dir = path.join(subwayHomeFile(), 'editor_windows');
    const notifyFile = path.join(dir, `${process.pid}.notify.json`);
    if (fs.existsSync(notifyFile)) {
      const raw = fs.readFileSync(notifyFile, 'utf8');
      try { fs.unlinkSync(notifyFile); } catch (_) {}
      const event = JSON.parse(raw);
      if (event && (event.message || event.title)) {
        const text = event.title ? `${event.title}: ${event.message}` : event.message;
        playNotificationChime();
        vscode.window.showInformationMessage(text);
      }
    }
  } catch (_) {}
}

function startNotificationListener() {
  const dir = path.join(subwayHomeFile(), 'editor_windows');
  try { fs.mkdirSync(dir, { recursive: true }); } catch (_) {}

  try {
    if (!notificationWatcher) {
      notificationWatcher = fs.watch(dir, (eventType, filename) => {
        if (!filename || (filename.includes(String(process.pid)) && filename.endsWith('.notify.json'))) {
          checkNotifications();
        }
      });
    }
  } catch (_) {}

  checkNotifications();
}

function writeWindowHeartbeat() {
  try {
    const dir = path.join(subwayHomeFile(), 'editor_windows');
    fs.mkdirSync(dir, { recursive: true });
    const targetFile = path.join(dir, `${process.pid}.json`);
    const tmpFile = `${targetFile}.tmp-${process.pid}`;
    const data = {
      version: EXT_VERSION,
      pid: process.pid,
      app: vscode.env.appName,
      uri_scheme: vscode.env.uriScheme,
      workspace: (vscode.workspace.workspaceFolders || []).map(f => f.name),
      probe: true,
      at: new Date().toISOString()
    };
    fs.writeFileSync(tmpFile, JSON.stringify(data, null, 2), 'utf8');
    fs.renameSync(tmpFile, targetFile);

    checkNotifications();
  } catch (_) {}
}

async function handleProbeUri(uri) {
  let nonce = '';
  try {
    nonce = new URLSearchParams(uri.query).get('nonce') || '';
  } catch (_) {
    nonce = '';
  }

  if (probeRunning) {
    vscode.window.showInformationMessage('Subway inline probe is already running.');
    return;
  }

  const req = claimProbeRequest();
  const preapproved = Boolean(req && req.nonce === nonce);
  probeRunning = true;
  try {
    await probeInlineCompletion({ preapproved, nonce, port: req ? req.port : undefined, request: req || undefined });
  } finally {
    probeRunning = false;
  }
}

function languageIdFromPath(filepath) {
  const ext = path.extname(String(filepath || '')).slice(1).toLowerCase();
  return {
    py: 'python', js: 'javascript', ts: 'typescript', tsx: 'typescriptreact', jsx: 'javascriptreact',
    go: 'go', rs: 'rust', java: 'java', rb: 'ruby', c: 'c', cpp: 'cpp', h: 'c', hpp: 'cpp',
    cs: 'csharp', php: 'php', sh: 'shellscript', json: 'json', yaml: 'yaml', yml: 'yaml',
    md: 'markdown', html: 'html', css: 'css', sql: 'sql'
  }[ext] || 'plaintext';
}

async function probeInlineCompletion(opts = {}) {
  let method = 'none';
  let ms = 0;
  let text = '';
  let found = [];

  if (opts.preapproved === true) {
    // Preapproved via valid request nonce: skip modal confirm
  } else {
    const ok = await vscode.window.showWarningMessage(
      'This asks Copilot for one inline completion in a scratch file. It uses about one of your monthly Copilot completions.',
      { modal: true },
      'Request one completion'
    );
    if (ok !== 'Request one completion') {
      emitProbeResult({
        version: EXT_VERSION,
        pid: process.pid,
        at: new Date().toISOString(),
        status: 'cancelled',
        method: 'none',
        ms: 0,
        chars: 0,
        text: '',
        found: [],
        error: '',
        nonce: opts.nonce || ''
      }, null, opts);
      return;
    }
  }

  const out = vscode.window.createOutputChannel('Subway Inline Probe');
  out.show(true);

  const log = (msg) => {
    out.appendLine(`[${new Date().toISOString()}] ${msg}`);
  };

  try {
    log('Listing candidate inline completion commands...');
    const all = await vscode.commands.getCommands(true);
    found = all.filter(c => /inline(completion|suggest)/i.test(c));
    for (const c of found) {
      log(c);
    }

    // Build a virtual document from the request's prefix + suffix; cursor sits at the end of the prefix.
    const req = opts.request || {};
    const prefix = typeof opts.prefix === 'string' ? opts.prefix : (typeof req.prefix === 'string' ? req.prefix : '');
    const suffix = typeof opts.suffix === 'string' ? opts.suffix : (typeof req.suffix === 'string' ? req.suffix : '');
    const filepath = typeof opts.filepath === 'string' ? opts.filepath : (typeof req.filepath === 'string' ? req.filepath : '');
    const language = languageIdFromPath(filepath);
    log(`Virtual doc language=${language}, prefix=${prefix.length} chars, suffix=${suffix.length} chars`);
    const doc = await vscode.workspace.openTextDocument({ language, content: prefix + suffix });
    const position = doc.positionAt(prefix.length);
    log(`Virtual doc open at position line ${position.line}, character ${position.character}`);

    let summary = '';
    let gotText = false;

    // Method A (API, no editor)
    const methodANames = [
      'vscode.executeInlineCompletionItemProvider',
      'vscode.executeInlineCompletionProvider'
    ];
    for (const name of methodANames) {
      if (!all.includes(name)) {
        continue;
      }
      try {
        const t0 = Date.now();
        const res = await vscode.commands.executeCommand(name, doc.uri, position);
        const duration = Date.now() - t0;
        const items = Array.isArray(res) ? res : (res && res.items) || [];
        let itemText = '';
        if (items.length > 0) {
          const it = items[0];
          itemText = typeof it.insertText === 'string' ? it.insertText : (it.insertText && it.insertText.value) || '';
        }
        log(`${name}: ${duration} ms, ${items.length} items, text: ${itemText.slice(0, 300)}`);
        if (itemText) {
          gotText = true;
          method = 'extension';
          ms = duration;
          text = itemText.slice(0, 2000);
          const countLabel = items.length === 1 ? '1 suggestion' : `${items.length} suggestions`;
          summary = `Inline probe: ${name} returned ${countLabel} in ${duration} ms`;
          break;
        }
      } catch (e) {
        log(`${name} error: ${e && e.message ? e.message : String(e)}`);
      }
    }

    if (!summary) {
      summary = 'Inline probe: no suggestion came back. See the Subway Inline Probe output.';
    }

    log(summary);
    log('Check the Copilot completions quota in the Subway HUD to see whether it moved.');
    vscode.window.showInformationMessage(summary);

    const status = gotText ? 'ok' : 'none';
    emitProbeResult({
      version: EXT_VERSION,
      pid: process.pid,
      at: new Date().toISOString(),
      status,
      method,
      ms,
      chars: text.length,
      text,
      found,
      error: '',
      nonce: opts.nonce || ''
    }, log, opts);
  } catch (err) {
    const errorMsg = err && err.message ? err.message : String(err);
    log(`Probe error: ${errorMsg}`);
    vscode.window.showErrorMessage(`Subway inline probe error: ${errorMsg}`);
    emitProbeResult({
      version: EXT_VERSION,
      pid: process.pid,
      at: new Date().toISOString(),
      status: 'error',
      method,
      ms,
      chars: text.length,
      text,
      found,
      error: errorMsg,
      nonce: opts.nonce || ''
    }, log, opts);
  }
}

function hasCommand(cmd, args = ['--version']) {
  try {
    const r = cp.spawnSync(cmd, args, {
      stdio: 'ignore',
      windowsHide: true,
      shell: process.platform === 'win32' && /\.(cmd|bat)$/i.test(cmd)
    });
    return Boolean(r && r.status === 0);
  } catch (_) {
    return false;
  }
}

function pythonCommand() {
  const candidates = process.platform === 'win32' ? ['py', 'python', 'python3'] : ['python3', 'python'];
  for (const cmd of candidates) {
    try {
      const r = cp.spawnSync(cmd, ['--version'], {
        encoding: 'utf8',
        windowsHide: true,
        stdio: ['ignore', 'pipe', 'pipe'],
        shell: process.platform === 'win32' && cmd === 'py'
      });
      if (r && r.status === 0) {
        const out = `${r.stdout || ''}${r.stderr || ''}`.trim();
        if (!out || /Python\s+3(?:\.|\b)/i.test(out)) return cmd;
      }
    } catch (_) {}
  }
  return null;
}

function resolveCommandOnPath(name, platform = process.platform, pathEnv = process.env.PATH) {
  const sep = platform === 'win32' && String(pathEnv || '').includes(';') ? ';' : path.delimiter;
  const dirs = String(pathEnv || '').split(sep).filter(Boolean);
  const names = platform === 'win32'
    ? [`${name}.exe`, `${name}.cmd`, `${name}.bat`, name]
    : [name];
  for (const rawDir of dirs) {
    const dir = rawDir.replace(/^"+|"+$/g, '');
    if (!dir) continue;
    for (const base of names) {
      const full = path.join(dir, base);
      try {
        if (!fs.statSync(full).isFile()) continue;
        if (platform !== 'win32') fs.accessSync(full, fs.constants.X_OK);
        return path.resolve(full);
      } catch (_) {}
    }
  }
  return null;
}

function getNodeShimDir(contextOrDir) {
  if (typeof contextOrDir === 'string' && contextOrDir) return contextOrDir;
  if (contextOrDir && typeof contextOrDir === 'object') {
    if (contextOrDir.globalStorageUri && contextOrDir.globalStorageUri.fsPath) {
      return contextOrDir.globalStorageUri.fsPath;
    }
    if (contextOrDir.globalStoragePath) return contextOrDir.globalStoragePath;
  }
  if (globalStorageDir) return globalStorageDir;
  return path.join(subwayHomeFile(), 'vscode-shim');
}

function writeNodeShim(contextOrDir) {
  const dir = getNodeShimDir(contextOrDir);
  fs.mkdirSync(dir, { recursive: true });
  const execPath = process.execPath;
  if (process.platform === 'win32') {
    const shimPath = path.join(dir, 'subway-node.cmd');
    const safeExec = String(execPath).replace(/"/g, '');
    const content = [
      '@echo off',
      'setlocal',
      'set "ELECTRON_RUN_AS_NODE=1"',
      `"${safeExec}" %*`,
      'exit /b %ERRORLEVEL%',
      ''
    ].join('\r\n');
    fs.writeFileSync(shimPath, content, 'utf8');
    return shimPath;
  }
  const shimPath = path.join(dir, 'subway-node');
  const safeExec = String(execPath).replace(/'/g, "'\\''");
  const content = [
    '#!/bin/sh',
    `ELECTRON='${safeExec}'`,
    'export ELECTRON_RUN_AS_NODE=1',
    'exec "$ELECTRON" "$@"',
    ''
  ].join('\n');
  fs.writeFileSync(shimPath, content, { encoding: 'utf8', mode: 0o755 });
  try { fs.chmodSync(shimPath, 0o755); } catch (_) {}
  return shimPath;
}

function resolveSubwayNode(contextOrDir) {
  try {
    const r = cp.spawnSync('node', ['--version'], { stdio: 'ignore', windowsHide: true });
    if (r && r.status === 0) {
      return resolveCommandOnPath('node') || 'node';
    }
  } catch (_) {}
  return writeNodeShim(contextOrDir);
}

function fetchJson(url, timeoutMs) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (v) => { if (!done) { done = true; resolve(v); } };
    try {
      const https = require('https');
      const req = https.get(url, { timeout: timeoutMs, headers: { 'User-Agent': 'subway-extension' } }, (res) => {
        if (res.statusCode !== 200) { res.resume(); return finish(null); }
        let data = '';
        res.setEncoding('utf8');
        res.on('data', (c) => { data += c; if (data.length > 1000000) { try { req.destroy(); } catch (_) {} } });
        res.on('end', () => { try { finish(JSON.parse(data)); } catch (_) { finish(null); } });
      });
      req.on('error', () => finish(null));
      req.on('timeout', () => { try { req.destroy(); } catch (_) {} finish(null); });
    } catch (_) { finish(null); }
  });
}

// Latest STABLE CPython 3.x minor ("3.13"), resolved dynamically. Falls back offline.
async function latestStablePython() {
  const FALLBACK = '3.13';
  const data = await fetchJson('https://endoflife.date/api/python.json', 2500);
  if (!Array.isArray(data)) return FALLBACK;
  let best = null;
  const today = new Date();
  for (const e of data) {
    const m = String((e && e.cycle) || '').match(/^3\.(\d+)$/);
    if (!m) continue;
    const minor = parseInt(m[1], 10);
    if (!Number.isFinite(minor)) continue;
    const rd = e && e.releaseDate ? new Date(e.releaseDate) : null;
    if (rd && !isNaN(rd.getTime()) && rd > today) continue; // skip not-yet-released (pre-release) cycles
    if (best === null || minor > best) best = minor;
  }
  return best === null ? FALLBACK : `3.${best}`;
}

function notifyRerunServer(message) {
  const p = vscode.window.showInformationMessage(message, 'Subway: Run / Restart Server');
  if (p && typeof p.then === 'function') {
    p.then((pick) => {
      if (pick === 'Subway: Run / Restart Server') {
        vscode.commands.executeCommand('subway.runServer');
      }
    });
  }
}

async function showPythonInstallInstructions(platform = process.platform) {
  let url = 'https://www.python.org/downloads/';
  let message = "Install Python 3 with your package manager (for example 'sudo apt-get install -y python3') or from python.org/downloads, then re-run 'Subway: Run / Restart Server'.";
  if (platform === 'darwin') {
    url = 'https://www.python.org/downloads/macos/';
    message = "Install Python 3 with 'brew install python3' or from python.org/downloads/macos, then re-run 'Subway: Run / Restart Server'.";
  } else if (platform === 'win32') {
    url = 'https://www.python.org/downloads/windows/';
    const pyVer = await latestStablePython();
    message = `Install Python 3 with 'winget install -e --id Python.Python.${pyVer}' or from python.org/downloads/windows (check 'Add python.exe to PATH'), then re-run 'Subway: Run / Restart Server'.`;
  }
  try {
    await vscode.env.openExternal(vscode.Uri.parse(url));
  } catch (_) {}
  notifyRerunServer(message);
}

function launchPythonInstallTerminal(installCmd) {
  const terminal = vscode.window.createTerminal({ name: 'Subway Python Install' });
  terminal.show(false);
  terminal.sendText(installCmd, true);
  notifyRerunServer("Installing Python 3 in the terminal. Once it finishes, re-run 'Subway: Run / Restart Server'.");
}

async function offerPythonInstall(platform = process.platform) {
  const choice = await vscode.window.showErrorMessage(
    'Subway needs Python 3 to run its server, and Python 3 was not found on PATH.',
    { modal: true },
    'Install Python for me',
    'Show instructions',
    'Not now'
  );
  if (choice === 'Show instructions') {
    await showPythonInstallInstructions(platform);
    return false;
  }
  if (choice !== 'Install Python for me') {
    return false;
  }
  if (platform === 'darwin') {
    if (hasCommand('brew', ['--version'])) {
      launchPythonInstallTerminal('brew install python3');
    } else {
      try {
        await vscode.env.openExternal(vscode.Uri.parse('https://www.python.org/downloads/macos/'));
      } catch (_) {}
      notifyRerunServer("Homebrew was not found. Install Python 3 from python.org/downloads/macos, then re-run 'Subway: Run / Restart Server'.");
    }
    return false;
  }
  if (platform === 'win32') {
    const pyVer = await latestStablePython();
    launchPythonInstallTerminal(`winget install -e --id Python.Python.${pyVer}`);
    return false;
  }
  if (platform === 'linux' && hasCommand('apt-get', ['--version'])) {
    launchPythonInstallTerminal('sudo apt-get install -y python3');
    return false;
  }
  await showPythonInstallInstructions(platform);
  return false;
}

function buildServerCandidates() {
  const args = ['hud', String(arguments[0]), '--no-open'];
  return [];
}

function serverCandidates(port) {
  const hudArgs = ['hud', String(port), '--no-open'];
  const candidates = [];
  const bundledServerPy = path.join(__dirname, 'server', 'server.py');
  const serverPy = path.join(__dirname, '..', 'server.py');
  const py = pythonCommand();
  if (py && fs.existsSync(bundledServerPy)) {
    candidates.push({ cmd: py, args: [bundledServerPy, ...hudArgs], shell: process.platform === 'win32' && py === 'py' });
  }
  if (fs.existsSync(serverPy)) {
    if (py) {
      candidates.push({ cmd: py, args: [serverPy, ...hudArgs], shell: process.platform === 'win32' && py === 'py' });
    }
  }
  candidates.push({ cmd: 'subway', args: hudArgs, shell: process.platform === 'win32' });
  const npxCmd = process.platform === 'win32' ? 'npx.cmd' : 'npx';
  candidates.push({ cmd: npxCmd, args: ['-y', '@obafemi_adebayorr/subway', ...hudArgs], shell: process.platform === 'win32' });
  if (py) {
    candidates.push({ cmd: py, args: ['-m', 'server', ...hudArgs], shell: process.platform === 'win32' && py === 'py' });
  }
  return { candidates, py };
}

function spawnDetached(candidate, env) {
  return new Promise((resolve, reject) => {
    let child;
    try {
      child = cp.spawn(candidate.cmd, candidate.args, {
        detached: true,
        stdio: 'ignore',
        windowsHide: true,
        env,
        shell: !!candidate.shell
      });
    } catch (err) {
      reject(err);
      return;
    }
    let settled = false;
    const done = (err) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (err) reject(err);
      else resolve(child);
    };
    child.once('error', done);
    child.once('spawn', () => done(null));
    const timer = setTimeout(() => done(null), 500);
  });
}

async function startOrRestartServer(port) {
  const env = Object.assign({}, process.env, { SUBWAY_HUD_NO_OPEN: '1' });
  delete env.ELECTRON_RUN_AS_NODE;
  try {
    const subwayNode = resolveSubwayNode();
    if (subwayNode) env.SUBWAY_NODE = subwayNode;
  } catch (_) {}
  const { candidates, py } = serverCandidates(port);
  lastStartMissingPython = !py;
  if (!py) {
    await offerPythonInstall();
    return false;
  }
  for (const candidate of candidates) {
    try {
      const child = await spawnDetached(candidate, env);
      try { child.unref(); } catch (_) {}
      return true;
    } catch (_) {
      // Missing program or spawn failure: try next candidate.
    }
  }
  return false;
}


/* ---- Antigravity GUI chat wake ---------------------------------------------
   Antigravity is a VS Code fork, and its bundle registers an internal command:
     id: "antigravity.sendPromptToAgentPanel"
     run(id, text) { this.sendMessageToChatPanel?.(text) }
   That is the GUI equivalent of pi.sendMessage(..., {triggerTurn:true}): it puts text
   into the agent panel and the panel runs a turn. We call it for spooled events.

   Why a spool: the MCP server and the GUI are different processes, so they cannot share
   memory. Same mechanism as the pi extension (wake_spools/<station>.jsonl).          */

const AGY_WAKE_COMMAND = 'antigravity.sendPromptToAgentPanel';
let agyWakeWatcher = null;
const agyWakeOffsets = new Map();

function subwayHomeFile() {
  if (process.env.SUBWAY_DIR) return process.env.SUBWAY_DIR;
  const fresh = path.join(os.homedir(), ".subway");
  const legacy = path.join(os.homedir(), ".subway-context");
  try { if (fs.lstatSync(legacy).isDirectory()) return legacy; } catch (_) {}
  return fresh;
}

let editorUriKey = '';

function ensureEditorUriKey() {
  if (editorUriKey) return editorUriKey;
  // Every editor window shares one key: reuse the station's key so a second window doesn't lock out the first.
  try {
    const existing = fs.readFileSync(path.join(subwayHomeFile(), 'editor_uri_key'), 'utf8').trim();
    if (/^[0-9a-f]{32}$/.test(existing)) { editorUriKey = existing; return editorUriKey; }
  } catch (_) {}
  editorUriKey = crypto.randomBytes(16).toString('hex');
  try {
    const keyPath = path.join(subwayHomeFile(), 'editor_uri_key');
    fs.mkdirSync(path.dirname(keyPath), { recursive: true });
    fs.writeFileSync(keyPath, editorUriKey, { mode: 0o600 });
    try { fs.chmodSync(keyPath, 0o600); } catch (_) {}
  } catch (_) {}
  return editorUriKey;
}

function editorUriKeyValid(key) {
  const expected = ensureEditorUriKey();
  const a = Buffer.from(String(key || ''), 'utf8');
  const b = Buffer.from(String(expected || ''), 'utf8');
  if (a.length !== b.length || b.length === 0) return false;
  try {
    return crypto.timingSafeEqual(a, b);
  } catch (_) {
    return false;
  }
}

function agyLog(line) {
  try {
    fs.appendFileSync(path.join(subwayHomeFile(), 'extension.log'),
      `[agy-wake ${new Date().toISOString()}] ${line}\n`);
  } catch (_) {}
}

function agyWakeDir() {
  return path.join(subwayHomeFile(), 'agy_wake');
}

/* Tell the Python side which windows exist, so it can address this one by pid. */
function writeAgyWindowRegistration() {
  try {
    const dir = path.join(subwayHomeFile(), 'agy_windows');
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, `${process.pid}.json`), JSON.stringify({
      pid: process.pid,
      app: vscode.env.appName,
      workspace: (vscode.workspace.workspaceFolders || []).map((f) => f.uri.fsPath),
      updated_at: new Date().toISOString(),
    }));
  } catch (_) {}
}

async function antigravityAvailableCommands() {
  try {
    const commands = await vscode.commands.getCommands(true);
    return commands.filter((c) => c.startsWith("antigravity."));
  } catch (_) {
    return [];
  }
}

/* The panel must exist before the send action can be consumed: sendMessageToChatPanel
   calls openPanel() then fires a chat action, and a window with no mounted chat view
   drops the action silently. So open the view, let it mount, then send. */
async function antigravityWake(text, tries = 2) {
  const body = String(text || "").trim();
  if (!body) return false;
  const available = await antigravityAvailableCommands();
  if (!available.includes(AGY_WAKE_COMMAND)) {
    agyLog(`command missing: ${AGY_WAKE_COMMAND} (have ${available.length} antigravity.*)`);
    return false;
  }
  for (let attempt = 1; attempt <= tries; attempt += 1) {
    try {
      // openAgent starts a session when there is none; openChatView only reveals the view,
      // and a revealed-but-sessionless panel drops the send action.
      for (const opener of ["antigravity.openAgent", "antigravity.openChatView"]) {
        if (!available.includes(opener)) continue;
        try { await vscode.commands.executeCommand(opener); } catch (_) {}
        await new Promise((r) => setTimeout(r, 600));
      }
      await vscode.commands.executeCommand(AGY_WAKE_COMMAND, body);
      agyLog(`delivered (attempt ${attempt}): ${body.slice(0, 120)}`);
      return true;
    } catch (err) {
      agyLog(`execute failed (attempt ${attempt}): ${err && err.message ? err.message : err}`);
      await new Promise((r) => setTimeout(r, 600));
    }
  }
  return false;
}

function drainAgySpool() {
  const dir = agyWakeDir();
  let names = [];
  try { names = fs.readdirSync(dir).filter((n) => n.endsWith('.jsonl')); } catch (_) { return; }
  // This window only takes its own file: one window must not eat another's events.
  for (const name of names) {
    if (!name.startsWith(`${process.pid}-`)) continue;
    const file = path.join(dir, name);
    let size = 0;
    try { size = fs.statSync(file).size; } catch (_) { continue; }
    const seen = agyWakeOffsets.get(file) || 0;
    if (size <= seen) continue;
    let chunk = '';
    try {
      const fd = fs.openSync(file, 'r');
      const buf = Buffer.alloc(size - seen);
      fs.readSync(fd, buf, 0, buf.length, seen);
      fs.closeSync(fd);
      chunk = buf.toString('utf8');
    } catch (_) { continue; }
    agyWakeOffsets.set(file, size);
    for (const line of chunk.split('\n')) {
      const text = line.trim();
      if (!text) continue;
      let payload;
      try { payload = JSON.parse(text); } catch (_) { payload = { text }; }
      antigravityWake(payload.text || payload.message || '');
    }
  }
}

function startAgyWakeListener(context) {
  // Only Antigravity exposes this command; other forks simply never have a spool.
  try {
    fs.mkdirSync(agyWakeDir(), { recursive: true });
  } catch (_) {}
  writeAgyWindowRegistration();
  drainAgySpool();
  // Wake files arrive through fs.watch; the registry only needs refreshing well inside the
  // wake driver's 120s staleness window, and on focus so the newest entry is the active window.
  let watching = false;
  try {
    if (!agyWakeWatcher) {
      agyWakeWatcher = fs.watch(agyWakeDir(), () => drainAgySpool());
    }
    watching = true;
  } catch (_) {}
  const timer = setInterval(() => {
    writeAgyWindowRegistration();
    drainAgySpool();
  }, watching ? AGY_REGISTRY_REFRESH_MS : AGY_FALLBACK_POLL_MS);
  if (vscode.window.onDidChangeWindowState) {
    context.subscriptions.push(vscode.window.onDidChangeWindowState((s) => {
      if (s && s.focused) writeAgyWindowRegistration();
    }));
  }
  context.subscriptions.push({
    dispose() {
      clearInterval(timer);
      try { if (agyWakeWatcher) agyWakeWatcher.close(); } catch (_) {}
      agyWakeWatcher = null;
    },
  });
  agyLog(`listener armed for pid ${process.pid} (${vscode.env.appName})`);
}

/* ── Other editor forks: same spool idea, one driver per host ──────────────────────────
   The wake driver writes ~/.subway/<dir>/<pid>-events.jsonl; the window whose pid it is
   drains its own file and hands each line to the host's own chat command. A host is
   recognised by the command it exposes, never by its name, so a renamed or new fork that
   ships the same command works unchanged. */

function pbVarint(n) {
  const out = [];
  while (n > 127) { out.push((n & 127) | 128); n >>>= 7; }
  out.push(n);
  return Buffer.from(out);
}

function pbField(no, buf) {  // length-delimited protobuf field
  return Buffer.concat([pbVarint((no << 3) | 2), pbVarint(buf.length), buf]);
}

/* Windsurf-family hosts take chat actions as SendActionToChatPanelRequest JSON
   {actionType, payload: [base64 bytes]}. A TextOrScopeItem is field 1 = text; a
   SendCascadeInputRequest wraps items in field 1. */
async function cascadeActionSend(command, text) {
  // Outside agent mode an action with no mounted chat client is dropped silently, and the
  // host's own open-chat commands toggle. A view's generated `.focus` command only opens.
  try {
    const all = await vscode.commands.getCommands(true);
    const focus = all.find((c) => /cascade(Main)?Panel\.focus$/i.test(c));
    if (focus) {
      await vscode.commands.executeCommand(focus);
      await new Promise((r) => setTimeout(r, 1200));
    } else {
      hostWakeLog('devin_wake', 'no cascade panel focus command; sending blind');
    }
  } catch (_) {}
  const item = pbField(1, Buffer.from(text, 'utf8'));
  const current = JSON.stringify({ actionType: 'sendToDevinLocal', payload: [item.toString('base64')] });
  try {
    await vscode.commands.executeCommand(command, current);
    return 'current conversation';
  } catch (_) {
    const fresh = JSON.stringify({
      actionType: 'sendCascadeInputNewConversation',
      payload: [pbField(1, item).toString('base64')],
    });
    await vscode.commands.executeCommand(command, fresh);
    return 'new conversation';
  }
}

/* Composer hosts: createComposer takes {partialState:{text}, autoSubmit} and submits.
   Sending into an existing thread needs the host's token-gated bridge, which we do not use. */
async function composerCreateSend(command, text) {
  await vscode.commands.executeCommand(command, { partialState: { text, unifiedMode: 'agent' }, autoSubmit: true });
  return 'new chat';
}

const HOST_WAKES = [
  { dir: 'devin_wake', command: 'devin.sendChatActionMessage', send: cascadeActionSend },
  { dir: 'cursor_wake', command: 'composer.createNew', send: composerCreateSend },
];
const hostWakeOffsets = new Map();

function hostWakeLog(dir, line) {
  try {
    fs.appendFileSync(path.join(subwayHomeFile(), 'extension.log'),
      `[${dir} ${new Date().toISOString()}] ${line}\n`);
  } catch (_) {}
}

function drainHostSpool(host) {
  const dir = path.join(subwayHomeFile(), host.dir);
  let names = [];
  try { names = fs.readdirSync(dir).filter((n) => n.endsWith('.jsonl')); } catch (_) { return; }
  for (const name of names) {
    if (!name.startsWith(`${process.pid}-`)) continue;  // this window's file only
    const file = path.join(dir, name);
    let size = 0;
    try { size = fs.statSync(file).size; } catch (_) { continue; }
    const seen = hostWakeOffsets.get(file) || 0;
    if (size <= seen) continue;
    let chunk = '';
    try {
      const fd = fs.openSync(file, 'r');
      const buf = Buffer.alloc(size - seen);
      fs.readSync(fd, buf, 0, buf.length, seen);
      fs.closeSync(fd);
      chunk = buf.toString('utf8');
    } catch (_) { continue; }
    hostWakeOffsets.set(file, size);
    for (const line of chunk.split('\n')) {
      if (!line.trim()) continue;
      let payload;
      try { payload = JSON.parse(line); } catch (_) { payload = { text: line }; }
      const text = String(payload.text || payload.message || '').trim();
      if (!text) continue;
      host.send(host.command, text)
        .then((where) => hostWakeLog(host.dir, `delivered to ${where}: ${text.slice(0, 120)}`))
        .catch((err) => hostWakeLog(host.dir, `failed: ${err && err.message ? err.message : err}`));
    }
  }
}

async function startHostWakeListeners(context) {
  let commands = [];
  try { commands = await vscode.commands.getCommands(true); } catch (_) { return; }
  for (const host of HOST_WAKES) {
    if (!commands.includes(host.command)) continue;
    const dir = path.join(subwayHomeFile(), host.dir);
    try { fs.mkdirSync(dir, { recursive: true }); } catch (_) {}
    writeAgyWindowRegistration();  // the same pid registry addresses every host's windows
    drainHostSpool(host);
    let watcher = null;
    try { watcher = fs.watch(dir, () => drainHostSpool(host)); } catch (_) {}
    const timer = setInterval(() => {
      writeAgyWindowRegistration();
      if (!watcher) drainHostSpool(host);
    }, watcher ? AGY_REGISTRY_REFRESH_MS : AGY_FALLBACK_POLL_MS);
    context.subscriptions.push({
      dispose() {
        clearInterval(timer);
        try { if (watcher) watcher.close(); } catch (_) {}
      },
    });
    hostWakeLog(host.dir, `listener armed for pid ${process.pid} (${vscode.env.appName})`);
  }
}

function activate(context) {
  extensionUri = context.extensionUri;
  if (context && context.globalStorageUri && context.globalStorageUri.fsPath) {
    globalStorageDir = context.globalStorageUri.fsPath;
  } else if (context && context.globalStoragePath) {
    globalStorageDir = context.globalStoragePath;
  }
  if (globalStorageDir) {
    try { writeNodeShim(globalStorageDir); } catch (_) {}
  }
  ensureEditorUriKey();
  const runServerCommand = vscode.commands.registerCommand('subway.runServer', async () => {
    const port = getHudPort();
    let reloaded = false;
    const isHealthy = await checkHealth(port);
    if (isHealthy) {
      const reloadData = await postJson('/api/reload', {});
      if (reloadData && reloadData.ok) {
        reloaded = true;
      }
    }
    if (!reloaded) {
      const started = await startOrRestartServer(port);
      if (!started && lastStartMissingPython) return;
    }
    let ok = await checkHealth(port);
    if (!ok) {
      for (let i = 0; i < 15; i++) {
        await new Promise((resolve) => setTimeout(resolve, 200));
        ok = await checkHealth(port);
        if (ok) break;
      }
    }
    if (ok) {
      vscode.window.showInformationMessage(`Subway server is running at http://127.0.0.1:${port}`);
    } else {
      vscode.window.showErrorMessage(`Failed to start Subway server on port ${port}.`);
    }
  });
  context.subscriptions.push(runServerCommand);

  const openHudCommand = vscode.commands.registerCommand('subway.openHud', () => {
    openHudPanel();
  });
  context.subscriptions.push(openHudCommand);

  context.subscriptions.push(vscode.commands.registerCommand('subway.reloadHud', async () => {
    if (!hudReloaders.size) { openHudPanel(); return; }
    await Promise.all([...hudReloaders].map((r) => r()));
  }));

  const openHudInBrowserCommand = vscode.commands.registerCommand('subway.openHudInBrowser', () => {
    const port = getHudPort();
    const wf = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || '';
    const url = `http://127.0.0.1:${port}` + (wf ? `/?folder=${encodeURIComponent(wf)}` : '');
    vscode.commands.executeCommand('simpleBrowser.show', url);
  });
  context.subscriptions.push(openHudInBrowserCommand);

  const hudStatusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 90);
  hudStatusBar.text = 'Subway';
  hudStatusBar.tooltip = 'Open Subway HUD in an editor tab';
  hudStatusBar.command = 'subway.openHud';
  hudStatusBar.show();
  context.subscriptions.push(hudStatusBar);

  context.subscriptions.push(vscode.window.registerWebviewViewProvider('subway.hudView', {
    resolveWebviewView(webviewView) {
      attachHudWebview(webviewView.webview, webviewView);
      const promoteToEditor = () => {
        if (vscode.workspace.getConfiguration('subway').get('hud.openMaximized', true)) {
          openHudPanel();
        }
      };
      promoteToEditor();
      webviewView.onDidChangeVisibility(() => {
        if (webviewView.visible) promoteToEditor();
      });
    }
  }, { webviewOptions: { retainContextWhenHidden: keepHudAlive() } }));

  const probeInlineCompletionCommand = vscode.commands.registerCommand('subway.probeInlineCompletion', async () => {
    if (probeRunning) {
      vscode.window.showInformationMessage('Subway inline probe is already running.');
      return;
    }
    probeRunning = true;
    try {
      await probeInlineCompletion();
    } finally {
      probeRunning = false;
    }
  });
  context.subscriptions.push(probeInlineCompletionCommand);

  try {
    context.subscriptions.push(vscode.commands.registerCommand('subway.agyWake', async (text) => {
      const body = text || await vscode.window.showInputBox({ prompt: 'Text to deliver to the Antigravity agent panel' });
      if (!body) return false;
      return antigravityWake(body);
    }));
  } catch (_) {}
  startAgyWakeListener(context);
  startHostWakeListeners(context);

  const uriHandler = vscode.window.registerUriHandler({
    handleUri(uri) {
      let params;
      try { params = new URLSearchParams(uri.query || ''); } catch (_) { params = new URLSearchParams(); }
      const mutating = uri.path === '/probe-inline' || uri.path === '/agy-wake';
      if (mutating && !editorUriKeyValid(params.get('key') || '')) {
        return;
      }
      if (uri.path === '/probe-inline') { handleProbeUri(uri); return; }
      if (uri.path === '/agy-wake') {
        const text = params.get('text') || '';
        antigravityWake(text).then(async (ok) => {
          try {
            const cmds = await antigravityAvailableCommands();
            fs.writeFileSync(path.join(subwayHomeFile(), 'agy_wake_result.json'), JSON.stringify({
              ok, text, at: new Date().toISOString(), app: vscode.env.appName, pid: process.pid,
              has_send: cmds.includes(AGY_WAKE_COMMAND),
              has_open_chat: cmds.includes('antigravity.openChatView'),
              commands: cmds,
            }));
          } catch (_) {}
        });
        return;
      }
      let port = getHudPort();
      const p = params.get('port');
      if (p && !isNaN(Number(p))) {
        port = Number(p);
      }
      openHudPanel();
    }
  });
  context.subscriptions.push(uriHandler);

  const shareTerminalCommand = vscode.commands.registerCommand('subway.shareTerminal', async () => {
    const terminal = vscode.window.activeTerminal;
    if (!terminal) {
      vscode.window.showWarningMessage('No active terminal.');
      return;
    }
    const entry = getTerminalState(terminal);
    entry.sharing = true;
    entry.allowCommands = false;
    await postJson('/api/terminal_opt_in', terminalOptInBody(terminal, entry));
    const message = terminal.shellIntegration
      ? 'Terminal sharing enabled.'
      : 'Terminal shared, but nothing will be captured until shell integration is available for this terminal.';
    vscode.window.showInformationMessage(message);
  });
  context.subscriptions.push(shareTerminalCommand);

  const stopSharingTerminalCommand = vscode.commands.registerCommand('subway.stopSharingTerminal', async () => {
    const terminal = vscode.window.activeTerminal;
    if (!terminal) {
      vscode.window.showWarningMessage('No active terminal.');
      return;
    }
    const entry = terminalStates.get(terminal);
    if (!entry || !entry.sharing) {
      vscode.window.showInformationMessage('Terminal is not shared.');
      return;
    }
    entry.sharing = false;
    await postJson('/api/terminal_opt_in', terminalOptInBody(terminal, entry));
    vscode.window.showInformationMessage('Terminal sharing stopped.');
  });
  context.subscriptions.push(stopSharingTerminalCommand);

  const allowTerminalCommandsCommand = vscode.commands.registerCommand('subway.allowTerminalCommands', async () => {
    const terminal = vscode.window.activeTerminal;
    if (!terminal) {
      vscode.window.showWarningMessage('No active terminal.');
      return;
    }
    const entry = terminalStates.get(terminal);
    if (!entry || !entry.sharing) {
      vscode.window.showWarningMessage('Share this terminal first.');
      return;
    }
    entry.allowCommands = !entry.allowCommands;
    await postJson('/api/terminal_opt_in', terminalOptInBody(terminal, entry));
    if (entry.allowCommands) void pollTerminalRuns(terminal, entry);  // runs queued before the toggle
    vscode.window.showInformationMessage(
      `Commands from the HUD ${entry.allowCommands ? 'allowed' : 'blocked'} for this terminal.`
    );
  });
  context.subscriptions.push(allowTerminalCommandsCommand);

  const startExecutionListener = vscode.window.onDidStartTerminalShellExecution((e) => {
    if (!isTerminalSharingActive()) return;
    const entry = terminalStates.get(e.terminal);
    if (!entry || !entry.sharing) return;
    entry.pendingCommand = {
      command: e.execution.commandLine.value,
      startTs: Date.now() / 1000
    };
  });
  const endExecutionListener = vscode.window.onDidEndTerminalShellExecution(async (e) => {
    const entry = terminalStates.get(e.terminal);
    if (!entry) return;
    const pendingRun = entry.pendingRun && entry.pendingRun.execution === e.execution
      ? entry.pendingRun
      : null;
    if (!entry.sharing && !pendingRun) return;
    const pendingCommand = (entry.sharing && isTerminalSharingActive()) ? entry.pendingCommand : null;
    if (!pendingCommand && !pendingRun) return;
    entry.pendingCommand = null;
    const output = await readExecutionOutput(e.execution);
    if (terminalStates.get(e.terminal) !== entry) return;
    if (pendingCommand && isTerminalSharingActive()) {
      postTerminalEvent({
        terminal_id: entry.id,
        command: pendingCommand.command,
        exit_code: (typeof e.exitCode === 'number' ? e.exitCode : null),
        start_ts: pendingCommand.startTs,
        end_ts: Date.now() / 1000,
        output,
        caller_id: 'editor',
        name: e.terminal.name,
        window_id: entry.windowId,
        folder: (vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || '')
      });
    }
    if (pendingRun) {
      await postJson('/api/run_result', {
        run_id: pendingRun.runId,
        output,
        exit_code: (typeof e.exitCode === 'number' ? e.exitCode : null),
        error: ''
      });
      if (entry.pendingRun === pendingRun) {
        entry.pendingRun = null;
        entry.runInFlight = false;
      }
    }
  });
  context.subscriptions.push(startExecutionListener, endExecutionListener);

  const closeTerminalListener = vscode.window.onDidCloseTerminal((terminal) => {
    terminalStates.delete(terminal);
    activeTerminals.delete(terminal);
  });
  context.subscriptions.push(closeTerminalListener);

  let estState = { days: {} }, estDirty = false, estLastBulkMs = 0;
  const estDoc = vscode.workspace.onDidChangeTextDocument((e) => {
    const isUndo = vscode.TextDocumentChangeReason && e.reason === vscode.TextDocumentChangeReason.Undo;
    const isRedo = vscode.TextDocumentChangeReason && e.reason === vscode.TextDocumentChangeReason.Redo;
    const bulk = !!(isUndo || isRedo);
    if (bulk) estLastBulkMs = Date.now();
    const ctx = {
      changes: e.contentChanges,
      now: Date.now(),
      lastBulkMs: estLastBulkMs,
      undo: isUndo,
      redo: isRedo,
      uri: e.document && e.document.uri && e.document.uri.toString(),
      docSize: e.document ? Buffer.byteLength(e.document.getText(), 'utf8') : 0
    };
    for (const ch of (e.contentChanges || [])) {
      if (est.classifyChange(ch, ctx)) {
        const day = new Date().toISOString().slice(0, 10);
        const rel = vscode.workspace && typeof vscode.workspace.asRelativePath === 'function' && e.document && e.document.uri
          ? vscode.workspace.asRelativePath(e.document.uri)
          : (e.document && e.document.fileName ? e.document.fileName : 'unknown');
        estState = est.aggregate(estState, rel, day);
        estDirty = true;
        break;
      }
    }
  });
  const estTimer = setInterval(() => {
    if (!estDirty) return;
    estDirty = false;
    const dir = subwayHomeFile();
    try {
      fs.mkdirSync(dir, { recursive: true });
      const f = path.join(dir, 'copilot_inline_estimate.json');
      const tmp = f + `.tmp-${process.pid}`;
      fs.writeFileSync(tmp, JSON.stringify(estState, null, 2), 'utf8');
      fs.renameSync(tmp, f);
    } catch (_) {}
  }, 30000);
  context.subscriptions.push(estDoc, { dispose() { clearInterval(estTimer); } });

  const checkTerminalRuns = () => {
    if (!isTerminalSharingActive()) return;
    for (const terminal of activeTerminals) {
      const entry = terminalStates.get(terminal);
      if (entry && entry.sharing && entry.allowCommands && !entry.runInFlight) {
        void pollTerminalRuns(terminal, entry);
      }
    }
  };
  // Queued commands are files under terminals/_runs: watch them, and poll only if watching fails.
  try {
    const runsDir = path.join(subwayHomeFile(), 'terminals', '_runs');
    fs.mkdirSync(runsDir, { recursive: true });
    runsWatcher = fs.watch(runsDir, () => checkTerminalRuns());
  } catch (_) {
    runsWatcher = null;
    pollInterval = setInterval(checkTerminalRuns, 3000);
  }
  checkTerminalRuns();

  void updateHudSharingStatus();

  writeWindowHeartbeat();
  heartbeatInterval = setInterval(writeWindowHeartbeat, 30000);
  startNotificationListener();

  const runProbeIfRequested = async () => {
    if (probeRunning) return;
    const req = claimProbeRequest();
    if (!req) return;
    probeRunning = true;
    try { await probeInlineCompletion({ preapproved: true, nonce: req.nonce, port: req.port, request: req }); }
    finally { probeRunning = false; }
  };
  // Probe requests (PROBE_REQUEST_FILE) and the sharing flag (config.json) are files in the
  // Subway home: react to filesystem events, never poll. A missed event is picked up on the
  // next event or activation; Subway's own TCP listener carries the completion back.
  try {
    fs.mkdirSync(subwayHomeFile(), { recursive: true });
    probeWatcher = fs.watch(subwayHomeFile(), (_evt, name) => {
      const n = name ? String(name) : '';
      if (!n || n === PROBE_REQUEST_FILE) void runProbeIfRequested();
      if (!n || n === 'config.json') void updateHudSharingStatus().then(checkTerminalRuns);
    });
  } catch (_) {
    probeWatcher = null;
    sharingPollInterval = setInterval(updateHudSharingStatus, 30000);
  }
  void runProbeIfRequested();

  /* ── IDE state reporter: push windows/tabs/active file/terminals to the HUD so
        linked stations can see this editor via /api/peer/ide (Item 77). ── */
  const collectIdeState = () => {
    const state = { editor: vscode.env.appName || 'vscode', windows: [], tabs: [], active: { file: '', selection: null }, terminals: [], agents: [] };
    try {
      const folders = vscode.workspace.workspaceFolders || [];
      const ws = folders.length ? folders.map((f) => f.uri.fsPath).join(',') : '';
      for (const g of (vscode.window.tabGroups && vscode.window.tabGroups.all) || []) {
        const win = { id: String(g.viewColumn != null ? g.viewColumn : ''), title: '', workspace: ws, focused: !!(g.activeTab), tabs: [] };
        for (const t of g.tabs || []) {
          const fpath = (t.input && t.input.uri && t.input.uri.scheme === 'file') ? t.input.uri.fsPath : '';
          const tab = { file: fpath, title: t.label || '', active: t === g.activeTab, dirty: !!t.isDirty };
          win.tabs.push(tab);
          state.tabs.push(tab);
        }
        state.windows.push(win);
      }
    } catch (_) {}
    try {
      const ed = vscode.window.activeTextEditor;
      if (ed && ed.document && ed.document.uri && ed.document.uri.scheme === 'file') {
        const sel = ed.selection;
        state.active = {
          file: ed.document.uri.fsPath,
          selection: sel ? {
            start_line: sel.start.line + 1, start_col: sel.start.character + 1,
            end_line: sel.end.line + 1, end_col: sel.end.character + 1,
            text: String(ed.document.getText(sel) || '').slice(0, 400)
          } : null
        };
      }
    } catch (_) {}
    try {
      for (const term of vscode.window.terminals || []) {
        state.terminals.push({
          id: String(term.processId || ''),
          name: term.name || 'terminal',
          cwd: '',
          active: term === vscode.window.activeTerminal
        });
      }
    } catch (_) {}
    return state;
  };
  const reportIdeState = () => { void postJson('/api/ide/state', { state: collectIdeState(), ttl_seconds: 90 }); };
  let ideReportTimer = null;
  const scheduleIdeReport = () => {
    if (ideReportTimer) return;
    ideReportTimer = setTimeout(() => { ideReportTimer = null; reportIdeState(); }, 1500);
  };
  reportIdeState();
  const ideReportInterval = setInterval(reportIdeState, 20000);
  context.subscriptions.push(
    { dispose() { clearInterval(ideReportInterval); if (ideReportTimer) clearTimeout(ideReportTimer); } },
    vscode.window.onDidChangeActiveTextEditor(scheduleIdeReport),
    vscode.window.onDidChangeVisibleTextEditors(scheduleIdeReport),
    vscode.window.onDidChangeTabGroups(scheduleIdeReport),
    vscode.window.onDidOpenTerminal(scheduleIdeReport),
    vscode.window.onDidCloseTerminal(scheduleIdeReport)
  );

  // Activation onStartupFinished: if the HUD answers /healthz, do nothing more, never auto-open.
  const port = getHudPort();
  checkHealth(port).then((isHealthy) => {
    if (isHealthy) {
      // HUD is running; do nothing more and never auto-open.
    }
  });
}

function deactivate() {
  if (pollInterval) {
    clearInterval(pollInterval);
    pollInterval = null;
  }
  if (sharingPollInterval) {
    clearInterval(sharingPollInterval);
    sharingPollInterval = null;
  }
  try { if (probeWatcher) probeWatcher.close(); } catch (_) {}
  probeWatcher = null;
  try { if (runsWatcher) runsWatcher.close(); } catch (_) {}
  runsWatcher = null;
  if (heartbeatInterval) {
    clearInterval(heartbeatInterval);
    heartbeatInterval = null;
  }
  if (notificationWatcher) {
    try { notificationWatcher.close(); } catch (_) {}
    notificationWatcher = null;
  }
  try {
    const file = path.join(subwayHomeFile(), 'editor_windows', `${process.pid}.json`);
    fs.unlinkSync(file);
  } catch (_) {}
}

module.exports = {
  activate,
  deactivate,
  probeInlineCompletion,
  handleProbeUri,
  claimProbeRequest,
  writeWindowHeartbeat,
  pythonCommand,
  serverCandidates,
  startOrRestartServer,
  offerPythonInstall,
  resolveSubwayNode,
  writeNodeShim
};
