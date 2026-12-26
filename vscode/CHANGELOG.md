# Changelog

## 0.1.18 - 2026-12-21

- **Bundled server 1.4.6**: update provider CLIs and set each provider's permission mode from Settings > Providers, size the composer per screen, and use the cleaner Devices, Collab and Providers pages. Claude's permission mode set in Subway now also applies to the Claude extension in this editor.

## 0.1.17 - 2026-12-18

- **Remote IDE view**: the extension reports open windows, tabs, the active file and selection, and terminals to the HUD, so linked stations with the "See my IDE" grant can see what this editor is doing and preview shared files.

## 0.1.16 - 2026-12-15

- **Fix**: the tunnel works on extension installs (peer calls no longer fail with `ERR_MODULE_NOT_FOUND`), Windows no longer opens pop-up console windows, and the Windows OS sandbox lets remote commands and workers run there.

## 0.1.15 - 2026-12-15

- **Fix**: the bundled server now includes `wake_wait.py`, so Claude's SessionStart wake hook no longer fails with "could not open wake_wait.py"; the Devices card lists only installed providers.

## 0.1.14 - 2026-12-14

- **Fix**: the bundled server crashed loading session hand-off (transplant) on Python 3.13 and older, the usual Python on Windows and Linux.

## 0.1.13 - 2026-12-14

- **Bundled server 1.4.3**: Buttons that ask first (Install, Uninstall, Stop worker, Commit and others) work inside the editor, agents found on this machine (Claude Code included) get the Subway MCP server without running `subway install`, and Claude hooks on Windows no longer need Git Bash.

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
