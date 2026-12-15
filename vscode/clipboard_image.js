'use strict';
/* Read the OS clipboard image on the extension host. vscode.env.clipboard is text-only, so each
   platform gets its own reader writing a PNG to a temp file. Returns null when there is no image. */
const { execFile } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const MAX_BYTES = 15 * 1024 * 1024;
const TIMEOUT_MS = 5000;
const _deps = { execFile };

function run(file, args, opts) {
  return new Promise((resolve, reject) => {
    _deps.execFile(file, args, { timeout: TIMEOUT_MS, windowsHide: true, ...(opts || {}) }, (err, stdout, stderr) => {
      if (err) {
        err.stdout = stdout;
        err.stderr = stderr;
        reject(err);
        return;
      }
      resolve({ stdout, stderr });
    });
  });
}

function tempPng() {
  const name = `subway-clip-${process.pid}-${Date.now()}-${Math.random().toString(36).slice(2)}.png`;
  return path.join(os.tmpdir(), name);
}

function isFile(file) {
  try {
    return fs.statSync(file).isFile() && fs.statSync(file).size > 0;
  } catch (e) {
    return false;
  }
}

const IMG_EXT_RE = /\.(png|jpe?g|webp|gif|bmp|tiff?|heic)$/i;
const MIME_BY_EXT = {
  '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
  '.webp': 'image/webp', '.gif': 'image/gif', '.bmp': 'image/bmp',
  '.tif': 'image/tiff', '.tiff': 'image/tiff', '.heic': 'image/heic',
};

// macOS: cheap clipboard-info check first; only write a temp PNG when an image or file-url is present.
async function darwinHasImage() {
  try {
    const { stdout } = await run('osascript', ['-e', 'clipboard info']);
    return /PNGf|TIFF|«class PNGf»|«class TIFF»|furl|«class furl»/.test(String(stdout || ''));
  } catch (e) {
    return false; // unknown: let the caller fall through to no image
  }
}

async function readDarwin(file) {
  if (!(await darwinHasImage())) return false;
  try {
    await run('osascript', [
      '-e', `set f to open for access POSIX file "${file}" with write permission`,
      '-e', 'write (the clipboard as «class PNGf») to f',
      '-e', 'close access f',
    ]);
    if (isFile(file)) return true;
  } catch (e) { /* fall through to furl check (e.g. Finder / PasteboardHistory image file) */ }
  try {
    const { stdout } = await run('osascript', ['-e', 'POSIX path of (the clipboard as «class furl»)']);
    const src = String(stdout || '').trim();
    if (src && IMG_EXT_RE.test(src) && isFile(src)) {
      if (/\.png$/i.test(src)) {
        fs.copyFileSync(src, file);
        if (isFile(file)) return true;
      }
      try {
        await run('sips', ['-s', 'format', 'png', src, '--out', file]);
        if (isFile(file)) return true;
      } catch (e) {
        fs.copyFileSync(src, file);
        return isFile(file);
      }
    }
  } catch (e) { /* not a file URL */ }
  return false;
}

function readImageFileUrl(text) {
  const s = String(text || '').trim();
  if (!/^file:\/\//i.test(s) || s.includes('\n')) return null;
  let fsPath = '';
  try { fsPath = decodeURIComponent(new URL(s).pathname); } catch (e) { return null; }
  if (!fsPath || !IMG_EXT_RE.test(fsPath) || !isFile(fsPath)) return null;
  try {
    const stat = fs.statSync(fsPath);
    if (stat.size <= 0 || stat.size > MAX_BYTES) return null;
    const buf = fs.readFileSync(fsPath);
    const ext = path.extname(fsPath).toLowerCase();
    return {
      name: path.basename(fsPath),
      mime: MIME_BY_EXT[ext] || 'image/png',
      size: buf.length,
      data: buf.toString('base64'),
    };
  } catch (e) {
    return null;
  }
}

// Windows: cheap ContainsImage check first; only save a temp PNG when an image is present.
async function win32HasImage() {
  const script = "Add-Type -AssemblyName System.Windows.Forms; " +
    "if([System.Windows.Forms.Clipboard]::ContainsImage()){[Console]::Out.Write('1')}else{[Console]::Out.Write('0')}";
  try {
    const { stdout } = await run('powershell', ['-NoProfile', '-STA', '-Command', script]);
    return String(stdout || '').trim() === '1';
  } catch (e) {
    return false;
  }
}

async function readWin32(file) {
  if (!(await win32HasImage())) return false;
  const script = "Add-Type -AssemblyName System.Windows.Forms; " +
    "$i=[System.Windows.Forms.Clipboard]::GetImage(); " +
    `if($i){$i.Save('${String(file).replace(/'/g, "''")}',[System.Drawing.Imaging.ImageFormat]::Png)}`;
  await run('powershell', ['-NoProfile', '-STA', '-Command', script]);
  return isFile(file);
}

// Linux: Wayland first, then X11 via xclip. Cheap type checks avoid unnecessary reads.
async function linuxHasImage(cmd, args) {
  try {
    const { stdout } = await run(cmd, args);
    return /image\//i.test(String(stdout || ''));
  } catch (e) {
    return false;
  }
}

async function readLinux(file) {
  try {
    if (await linuxHasImage('wl-paste', ['--list-types'])) {
      const { stdout } = await run('wl-paste', ['--type', 'image/png'], { encoding: 'buffer', maxBuffer: MAX_BYTES });
      if (stdout && stdout.length) {
        fs.writeFileSync(file, stdout);
        return isFile(file);
      }
    }
  } catch (e) { /* wl-paste missing or no Wayland image */ }
  try {
    if (await linuxHasImage('xclip', ['-selection', 'clipboard', '-t', 'TARGETS', '-o'])) {
      const { stdout } = await run('xclip', ['-selection', 'clipboard', '-t', 'image/png', '-o'], { encoding: 'buffer', maxBuffer: MAX_BYTES });
      if (stdout && stdout.length) {
        fs.writeFileSync(file, stdout);
        return isFile(file);
      }
    }
  } catch (e) { /* xclip missing or no X11 image */ }
  return false;
}

async function capture(platform, file) {
  if (platform === 'darwin') return readDarwin(file);
  if (platform === 'win32') return readWin32(file);
  if (platform === 'linux') return readLinux(file);
  return false;
}

async function readClipboardImage(opts) {
  const platform = (opts && opts.platform) || process.platform;
  const file = tempPng();
  try {
    if (!(await capture(platform, file))) return null;
    let buf;
    try { buf = fs.readFileSync(file); } catch (e) { return null; }
    if (!buf || !buf.length) return null;
    return {
      name: path.basename(file),
      mime: 'image/png',
      size: buf.length,
      data: buf.toString('base64'),
    };
  } catch (e) {
    return null;
  } finally {
    try { fs.unlinkSync(file); } catch (e) { /* already gone */ }
  }
}

module.exports = { readClipboardImage, readImageFileUrl, MAX_BYTES, _deps };
