# The Subway

The Subway editor extension brings the Subway HUD into VS Code, Cursor, Windsurf, and Antigravity IDE.

## Features

- **HUD in your editor**: Open Subway as an editor webview panel or use the Subway sidebar view.
- **Maximized HUD tab**: The HUD tab can open maximized, with editor side panels hidden until you bring them back.
- **Keep HUD state**: Keep the HUD where you left it when switching tabs or panels, or disable keep-alive on low-memory machines.
- **Browser fallback**: Open the HUD in your system/browser view when you want it outside the editor webview.
- **Terminal sharing controls**: Share a terminal with Subway, stop sharing it, or allow HUD-driven commands in that terminal.
- **Reload and wake commands**: Reload the HUD webview and deliver text to the Antigravity agent panel from the command palette.
- **Wakes your editor's own agent**: When a worker finishes or a thread needs it, Subway can wake the agent panel in Antigravity, Devin and other Windsurf-family editors, and Cursor, starting or continuing the chat there.
- **Composer that behaves like a native input**: Copy, cut, paste, undo/redo, arrow recall of sent messages and image paste all work inside the editor webview.
- **Open from the status bar**: The Subway status bar item and the sidebar open the HUD in an editor tab.

## Commands

- **Subway: Run / Restart Server** (`subway.runServer`) - Start or restart the local Subway HUD server.
- **Subway: Open HUD** (`subway.openHud`) - Open the HUD in an editor webview panel. When `subway.hud.openMaximized` is enabled, Subway maximizes the HUD editor group and hides side panels.
- **Subway: Open HUD in Browser** (`subway.openHudInBrowser`) - Open the HUD in the editor's built-in browser view.
- **Subway: Share This Terminal** (`subway.shareTerminal`) - Opt the active terminal into Subway terminal capture.
- **Subway: Stop Sharing This Terminal** (`subway.stopSharingTerminal`) - Stop sharing the active terminal.
- **Subway: Allow Commands From HUD In This Terminal** (`subway.allowTerminalCommands`) - Allow HUD-requested commands in the active shared terminal.
- **Subway: Probe Inline Completion** (`subway.probeInlineCompletion`) - Run the Subway inline completion probe.
- **Subway: Deliver text to the Antigravity agent panel** (`subway.agyWake`) - Send text to the Antigravity agent panel.
- **Reload HUD** (`subway.reloadHud`) - Reload open Subway HUD webviews.

## Settings

- **`subway.terminalSharing.enabled`** (boolean, default `false`) - Enable capturing commands from terminals you explicitly share with Subway.
- **`subway.hud.openMaximized`** (boolean, default `true`) - Open the HUD tab maximized. Subway fills the editor group and hides side panels until you restore them.
- **`subway.hud.keepAliveWhenHidden`** (boolean, default `true`) - Keep the HUD where you left it when you switch to another tab or panel. Turn off on low-memory machines; the HUD reloads when you return.

## Installation

Install from the editor marketplace as **The Subway** (publisher: Singularity Robotics and Systems, extension ID `singularity-robotics.usesubway`), or install with the Subway CLI:

```bash
subway install
```

To rebuild and install the latest local extension build into detected editors:

```bash
subway update-extension
```

### The server

This extension is the HUD front-end; the HUD itself runs on a small local Python server that is the shared backend for every Subway front-end (this editor, the desktop app, terminals and the CLI). The extension does **not** bundle the server — it starts one for you when you open the HUD, trying the repo `server.py` (dev checkout), then a `subway` command on PATH, then `npx -y @obafemi_adebayorr/subway`, then `python -m server`. So the one-time requirement is Python 3 (for an installed `subway`) or Node (so `npx` can fetch it). If none is found the HUD shows "Subway runs on the machine with your code" with a Start button; you can also run **Subway: Run / Restart Server** from the Command Palette.

## Usage

1. Start or connect Subway.
2. Run **Subway: Open HUD** from the Command Palette (`Cmd+Shift+P` / `Ctrl+Shift+P`).
3. Use the HUD editor tab or the Subway sidebar view to work with chats, threads, workers, and settings.

The extension also handles Subway editor URIs such as `vscode://singularity-robotics.usesubway/open?port=7890` (and equivalent `cursor://`, `windsurf://`, and `antigravity-ide://` URIs) to open the HUD.
