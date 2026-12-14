# Changelog

## 0.1.12 - 2026-12-14

- **Bundled server**: Runs the Subway server packaged inside the extension with no npm or GitHub trip, keeping a local checkout or global install as fallbacks.
- **Node features without system Node**: AST parsing and Subway Tunnel work out of the box using a cross-platform Electron Node shim when `node` is not on `PATH`.
- **Python 3 install helper**: When Python 3 is missing, offers a visible terminal install (`brew`, `winget`, or `apt-get`) or platform install instructions.

## 0.1.11 - 2026-12-07

- **Wake for editor agents**: The extension delivers Subway wake messages to the agent panel in Devin and other Windsurf-family editors (current conversation, else a new one) and to Cursor's composer, picking the window that has a folder open.
- **Native composer input**: Copy, cut, paste, grouped undo/redo, arrow recall of sent messages and faster image paste inside the editor webview, on macOS, Windows and Linux.
- **Open from the status bar**: The status bar item and sidebar open the HUD in an editor tab.
- **Fixes**: Thread settings clicks in Overview no longer bubble, and macOS file-URL image paste works.

## 0.1.10 - 2026-12-01

- HUD in an editor tab or sidebar, maximized by default, kept alive when hidden; terminal sharing commands; reload and Antigravity wake commands.
