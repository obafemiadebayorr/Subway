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
    _deps.execFile(file, args, { timeout: TIMEOUT_MS, ...(opts || {}) }, (err, stdout, stderr) => {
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

// macOS: cheap clipboard-info check first; only write a temp PNG when an image is present.
async function darwinHasImage() {
  try {
    const { stdout } = await run('osascript', ['-e', 'clipboard info']);
    return /PNGf|TIFF|«class PNGf»|«class TIFF»/.test(String(stdout || ''));
  } catch (e) {
    return false; // unknown: let the caller fall through to no image
  }
}

async function readDarwin(file) {
  if (!(await darwinHasImage())) return false;
  await run('osascript', [
    '-e', `set f to open for access POSIX file "${file}" with write permission`,
    '-e', 'write (the clipboard as «class PNGf») to f',
    '-e', 'close access f',
  ]);
  return isFile(file);
}

// Windows: System.Windows.Forms clipboard image, saved as PNG.
async function readWin32(file) {
  const script = "Add-Type -AssemblyName System.Windows.Forms; " +
    "$i=[System.Windows.Forms.Clipboard]::GetImage(); " +
    `if($i){$i.Save('${String(file).replace(/'/g, "''")}',[System.Drawing.Imaging.ImageFormat]::Png)}`;
  await run('powershell', ['-NoProfile', '-STA', '-Command', script]);
  return isFile(file);
}

// Linux: Wayland first, then X11 via xclip. Both print the PNG bytes on stdout.
async function readLinux(file) {
  try {
    const { stdout } = await run('wl-paste', ['--type', 'image/png'], { encoding: 'buffer', maxBuffer: MAX_BYTES });
    if (stdout && stdout.length) {
      fs.writeFileSync(file, stdout);
      return isFile(file);
    }
  } catch (e) { /* wl-paste missing or no Wayland image */ }
  try {
    const { stdout } = await run('xclip', ['-selection', 'clipboard', '-t', 'image/png', '-o'], { encoding: 'buffer', maxBuffer: MAX_BYTES });
    if (stdout && stdout.length) {
      fs.writeFileSync(file, stdout);
      return isFile(file);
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

module.exports = { readClipboardImage, MAX_BYTES, _deps };
