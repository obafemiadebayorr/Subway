# Changelog

## 1.4.6 - 2026-12-21

### Added
- **Update provider CLIs from Settings > Providers**: each installed CLI shows its version and an Update button, with Update all at the top. Subway runs the provider's own updater (`claude update`, `codex update`, `agy update`, `opencode upgrade`, `pi update self` and so on), or npm's latest version where there is none. Ollama, Cursor and Devin have no updater here.
- **Permission mode per provider**: set each provider's own permission mode in Settings > Providers, or from the new Permissions chip in the composer. Claude, Codex, OpenCode, Antigravity, Grok, Vibe and Devin keep it in their own settings file, so their CLI sessions start in it too. Cursor, Copilot, Kiro, Kimi and Qwen only take a launch flag, so Subway stores the choice and passes it when it starts them. For Claude, the mode also reaches the extension in VS Code-family editors; Auto and Don't ask have to be picked once in the editor.
- **Composer size**: Settings > Appearance > Composer sets the composer's width and height separately for phone, tablet and desktop, with a scaled live preview. Its text, chips and spacing shrink as it gets narrower.
- **Your name and device names**: your display name is shared with your own linked stations and used in the greeting, and each device has its own name (Rename on the Devices page).
- **Limits per account for every provider**: the Usage card shows each signed-in account's own limits, not only Claude's, and providers with several pools keep them separate.
- **Clean-up settings**: Settings > Storage > Clean-up at start sets how long thread records are kept and how many backups to keep. Both were `config.json` only.

### Changed
- **Picking a station for a worker** (`station="auto"`): the choice now counts CPU load per core, free worker slots and battery as well as free RAM and remaining limits. This station is scored too, and keeps the work when it has the most room. Linked stations push their resources when their workers change instead of being polled, and the Fleet card shows free RAM and CPU.
- **Devices, Collab and Providers pages**: aligned rows and real switches in place of pills and tables, and the pages fill the window at every width. Virtual machines and nearby stations load after the page is shown.

### Fixed
- **"Only controller" on the Collab page never saved**, and Mode C showed On when it was off.
- **Landing on older git**: merge checks work on git 2.38 and 2.39 (Debian 12), which lack `merge-tree --merge-base`. Older versions get a clear message.
- **Mistral Vibe shown as signed out** after signing in with Vibe 3.x.
- **Doctor and compaction notices** come from Subway itself, not from whichever chat's server ran the job, and a doctor worker reports to the chat that launched the worker it is fixing.
- **A model id that names its effort** (such as `gemini-helium-high`) keeps that effort instead of being overridden by the automatic workflow pattern.
- **Settings opened in a tab** no longer jumps from Appearance back to General.

## 1.4.5 - 2026-12-18

### Added
- **Remote IDE view**: linked stations can see what your editor is doing — open windows, tabs, the active file and selection, and terminals — through the new "See my IDE" permission on the station's People card. The Devices page shows the station's IDE state and can preview files inside its shared folders. The editor extension reports state every 20 seconds and on editor events. (The `ide` grant existed in presets but was silently dropped before it could be set, so this also fixes that.)
- **Linked-station chats in the Thread Atlas**: chats running on your other devices now appear under "Linked stations", grouped per station with offline and denied states; clicking one opens an inline decisions-mode transcript. The backend aggregation existed but nothing in the HUD consumed it.
- **Live screen share without a browser tab**: for your own devices, "Watch live" now streams JPEG frames captured by the sharer's HUD server (~4 fps, long-poll) through the encrypted tunnel — no screen-picker prompt and no open browser tab on the sharer needed, so headless stations work. Partner sessions keep the WebRTC + approve flow.
- **Screen share auto-accept for own devices**: live-share requests between your own devices skip the approve prompt and go live immediately; partners and strangers still get asked. View-only — remote control still needs the `control` grant. A "Watch" slideshow mode on the still viewer re-polls snapshots for stations that can't stream.
- **`subway daemon --install` without admin on Windows**: when the Scheduled Task can't be created (no elevation, or a sandboxed session), Subway installs a Startup-folder launcher instead, so the HUD and tunnel come up at every logon.
- **Terminal grant on the People card**: the terminal permission was accepted by the grant schema but never rendered, so it couldn't be seen or changed there.

### Fixed
- **Station stayed offline until a manual connector restart (Windows)**: two connectors could trade the station socket every ~60s because the lock's pid check (`process.kill(pid, 0)`) is unreliable on Windows — the lock is now a heartbeat the owner rewrites every 20s, and a contender only yields to a fresh beat. The HUD supervisor applies the same freshness window, so a dead connector whose pid got recycled no longer blocks respawns.
- **Relay kept dead station sockets**: a newly authenticated station now closes its other sockets (hibernation kept zombies that made hub status lie), and at capacity the oldest client sockets are reaped instead of refusing new clients forever.
- **Remote commands ignored the granted sandbox on own stations**: remote exec and station-spawned workers were always forced to the strictest sandbox floor — on Windows the AppContainer, which couldn't even read the user profile despite `terminal: on`. Own devices now keep their granted level (`worktree`/`off` run unsandboxed, `os` stays AppContainer); partner and stranger links remain floored.
- **Antigravity CLI not found on Windows**: binary discovery now checks `agy.exe`/`.cmd`/`.bat` variants, so `~/.gemini/bin/agy.exe` is detected.
- **Windows console pop-ups from agent grandchildren**: a console-less Subway process now gives children a *hidden* console instead of none, so programs the agent itself starts (python hooks, node MCP servers, git) inherit it silently instead of each opening a Windows Terminal window.
- **Windows screen snapshots install Pillow on demand**: the first snapshot attempt installs Pillow when missing instead of only erroring.

## 1.4.4 - 2026-12-15

### Fixed
- **Devin session hooks**: the hook command put a relative `.` on the Python path, so it failed with "could not run" whenever Devin ran it outside the Subway repo (every worker worktree). It is now an absolute path.
- **station_term on linked stations**: it passed the station's name where a peer id was needed and read the reply outside its `data` envelope, so it always failed with "missing job id". It now resolves the name, refuses non-own stations, unwraps the reply and reports offline/unknown stations plainly. Remote commands on a station with no OS sandbox (Windows) now return a clear error instead of a server error.
- **Tunnel on npm and extension installs**: `bin/subway-peer.mjs` imported `tunnel/initiator/client.ts`, which the package never shipped, so every peer call failed with `ERR_MODULE_NOT_FOUND` ("offline: node:internal/modules/esm/resolve" on the Devices card). The tunnel's route check uses that call, so the connector dropped its relay connection every 2 minutes and the station showed offline to linked stations. It now imports a shipped plain-JS `client.mjs`, and a test checks that every relative import in the shipped Node scripts is in the package.

### Added
- **Windows OS sandbox (AppContainer)**: Windows now has an OS sandbox like Seatbelt on macOS and bubblewrap on Linux (`security/win_sandbox.py`). Sandboxed commands and workers, including remote commands and workers from linked stations, run in a Windows AppContainer. They can write only to their worktree or shared folders (`.git/hooks` and `.git/config` stay read-only) and can't read the user profile beyond the toolchains they need. Network access is off unless the policy allows it, and the whole process tree is killed when the run ends. Before this, every remote command or worker sent to a Windows station was refused. The egress allowlist proxy and local model ports need a one-time administrator loopback exemption (`CheckNetIsolation.exe LoopbackExempt -a -n=subway.sandbox`); without it the run stops with that command. A Windows CI job runs the real AppContainer tests.
- **Windows: no more pop-up windows.** A Subway server without a console of its own (started by the VS Code extension, a service or pythonw) now starts every child program hidden (git, node, PowerShell, py). Before, each one opened a new console or Windows Terminal window, and the tunnel connector and its process checks did this every minute or two. A program Subway opens on purpose in a new console still opens. Opt out with `SUBWAY_SHOW_CONSOLES=1`. The extension's own checks (`node --version`, `py --version`), the server launch and the done sound are hidden too. The tunnel connector and its process scan start hidden explicitly, every Node spawn Subway ships (CLI, setup, tunnel route check, OpenCode/pi hook adapters, extension) passes `windowsHide`, and a static test keeps it that way. The tunnel's route check no longer acts on a result that arrives after its socket was replaced, which logged false "route check failed" lines right after a reconnect.
- **Disk hygiene at HUD start**: once per HUD start, off the request path, Subway sweeps orphaned temp files, clears dead worktree entries and keeps the newest 10 backups. Merged `subway/*` branches, worker records and research notes are deleted only after the windows chosen in Settings > Archive ("Delete finished worker branches after", "Delete archived workers after"), which default to off. Running workers and mobile trees are never touched. Opt out with `SUBWAY_NO_HYGIENE=1` or `"disk_hygiene": false`.

## 1.4.3 - 2026-12-15

### Added
- **Start tunnel button**: When a station isn't on the tunnel yet, Devices → Show my link and the pairing QR offer a Start tunnel button that sets up the tunnel identity and starts the connector, so nobody has to run `subway tunnel --url …` in a terminal. Missing Node.js or `tunnel_autostart: false` are explained in plain words.

### Fixed
- **"SessionStart hook could not open wake_wait.py"**: npm and editor-extension installs left `wake_wait.py` out of the package, so the Claude wake hook pointed at a missing file. It ships now, and a test checks that every top-level module is in the package.
- **Devices card listed providers that aren't installed**: the Providers row came from the model catalog; it now lists the providers installed on that station.
- **Crash on Python 3.13 and older**: `transplant/engine.py` used `Optional` without importing it. Python 3.14 never evaluates that annotation, so only Windows and Linux machines on older Pythons failed, with `NameError: name 'Optional' is not defined`. A new test checks every module for typing names used without an import.
- **Claude Code on Windows without Git Bash blocked every tool after `subway install`**: Subway's Claude hooks were shell strings with POSIX quotes; Claude falls back to PowerShell when Git Bash is missing, PowerShell can't run them, and each failed hook blocked the tool. On Windows the hooks are now written as a program plus arguments (no shell), and the HUD rewrites old ones when it starts. The Antigravity guard hook uses Windows quoting too.
- **Agents weren't connected after an editor-extension install**: the extension only starts the HUD, so Claude Code (and any agent installed later, including from Settings → Providers) never got the Subway MCP server unless `subway install` was run in a terminal. The HUD now connects agents it finds at start and after a provider install. Anything you disconnect stays disconnected, and paths left dead by an extension update are repaired. Opt out with `"auto_connect_agents": false` in config.json. Claude Code bundled inside an editor extension (or in `~/.local/bin`) is now detected, and `subway install` prints what it connected.
- **Buttons that asked first did nothing inside the editor**: Install, Uninstall, Delete data, Stop/Reject worker, Discard branch, lane, ship and session actions, and the composer's Commit and Add script, used the browser's confirm and prompt boxes, which VS Code-style webviews block (it answers "no" at once). They now ask in an in-page dialog.
- **Tunnel connectors no longer fight**: Only one connector runs per station identity (`tunnel/connector.json`). A second one, such as `subway tunnel` in a terminal while the HUD already runs one, or two HUDs on different ports, exits instead of knocking the first off the relay every 60 seconds ("replaced by another connector").
- **HUD 501 "Unsupported method ('{}GET')"**: A request whose route answered without reading its body left that body on the keep-alive connection, where it was glued to the next request. Unread bodies are now drained.
- **Fewer worker permission prompts**: Workers no longer ask once per read-only shell command when it chains steps (`ls; wc -l a | head`, `cd src && grep -n x f 2>/dev/null`, `dir /s & type a.txt`, `Get-ChildItem | Select-String x`, `bash -lc '…'`). Every step must be a plain reader, nothing may write to a file, and protected commands still ask, on macOS, Linux and Windows.
- **Claude Code found on Windows**: Claude Code installed only as the editor extension (VS Code, Cursor, Windsurf, Antigravity), or by the native installer as `claude.exe`, now counts as installed, so it shows in the composer and can run workers. Before, a signed-in Windows machine showed only Copilot.
- **Linked station wrongly shown offline on Windows**: Calls to a linked station read the reply in Windows' default codepage, so a reply holding a curly quote failed to decode and a live station showed as offline. Replies are read as UTF-8, and "offline" messages now say why the call failed (no Node.js, relay refused, timed out).
- **Composer fits short screens**: On short windows (laptops, editor panes) the composer tightens its spacing, and the message box grows to at most about a fifth of the window, so the chat stays visible. The collapsed composer's restore pill no longer sits on top of the provider chips.
- **No traceback when the browser drops a connection**: Client disconnects (WinError 10053/10054 on Windows, broken pipes elsewhere) are no longer printed as errors.

## 1.4.2 - 2026-12-14

### Added
- **Provider registry**: Every provider is now described in one install catalog. Install, uninstall and sign in from the HUD, with per-provider usage, budgets (per provider, account and window) and account switching all read from the registry instead of being hard-coded.
- **More providers**: Grok Build (installed with xAI's official script), the Antigravity CLI (`agy`, free with a Google account) in place of the Gemini CLI whose free sign-in ended, DevEco Code (an OpenCode-family terminal agent), and FreeMilk (read-only: its chats and daily/Thirsty sip allowance show in Threads and Usage). Kimi, Qwen, Kiro and Vibe get discovered model lists and can be launched from the composer.
- **Claude desktop app**: An install target registers Subway as a local MCP server in the Claude desktop app on macOS, Windows and Linux. The app is named as the Code chat that makes a call, and its Code chats are listed under the titles the app shows.
- **HUD composer**: A git bar under the composer (checkout, changes, branch switch including worktrees, commit & push, project scripts), voice notes with a visualizer, per-thread drafts with a Mat-trans stash that carries attachments, and arrow-key recall of sent messages.
- **Short pairing**: Link a station with a 6-character code over the relay, or discover nearby stations on the same LAN over UDP.
- **Configurable depth**: Child thread depth and worker lineage depth are settings, not fixed constants.
- **Compact tool catalog**: `subway(tool='list')` returns a ~20k compact catalog (name, summary, when to use, arg names) so chat apps can read it; ask for one tool's full schema by name.

### Changed
- **100x faster provider swap**: Handoffs launch asynchronously from the manifest only, with a context cache and speculative prewarm, and show a clean joined pill.
- **Zero-polling file watching**: A kqueue/`fs.watch` watcher replaces the remaining polls in the manifest watcher and the editor extension; the old intervals stay only as a fallback.
- **Uninstalled providers are read-only**: Their chats are labelled read-only with an opt-in "Delete local data" in Settings, desktop apps count as installed, and usage meters show only for providers that are both installed and used.
- **pi lane**: Only paid (Theos) requests queue; free models run in parallel.
- **Public mirror**: `publish_mirror --push` also copies the dev repo's GitHub release (title, notes, `.tgz`, `.vsix`) to the public repo.

### Fixed
- **Installed but unused providers**: Budget checks and routing see every installed provider again; only the HUD usage meters hide providers with no usage yet. A fresh install no longer reads as "isn't detected" or "no agent available".
- **Usage meters**: A provider whose live limit window is partly used (Claude, Antigravity) counts as used, so its meter is no longer hidden.
- **quota_status**: No longer fails with KeyError 'cache_read' when a provider reports only input/output tokens.
- **Manifest state**: Writes made less than 0.5s apart are no longer dropped on the next update.
- **Composer providers**: The model picker lists only providers installed on this machine; Claude, Antigravity, OpenCode and Local no longer appear from built-in defaults when they aren't installed.
- **Load older on busy chats**: One click keeps paging until it finds real messages, and paged-in history is no longer evicted as soon as it arrives.
- **Handoff history**: The first user prompt carries across a swap, tool calls and thinking stream while a segment continues, and cross-provider and pre-compaction turns are preserved.
- **Worker reliability**: Every finished worker writes a report file, isolated workers see the main checkout's git-ignored folders (`data/`, `venv/` …), and OpenCode plan/explore workers start again.
- **npm packaging**: Ship the package directories 1.4.1 left out, and block publishing when an imported module isn't packed.
- **Subway's own mail**: Replying to a worker digest or schedule notice is an acknowledgement and no longer prefix-matches every `subway-*` chat.
- **Smaller HUD fixes**: The composer git bar is styled, Home's Terminal card counts only open terminals, and saving your name no longer hangs.

## 1.4.1 - 2026-12-07

### Added
- **Thread primer in every agent's own app**: Claude Code, Codex, Copilot CLI, Cursor, Pi, Antigravity and OpenCode hooks give each chat a short digest of its thread before it replies, so an agent that joins mid-thread knows what came before. Turn it on and size it in Settings → Context (Outside the HUD).
- **Failure decisions**: A failed worker gets a recorded decision on what to do next, shown on its card and in a recent-decisions list, with its own settings. Acting on it automatically stays off unless you enable it.
- **Worker digests wake the right chat**: Batched worker reports wake the chat that launched them, including IDE chats, and supervisors flush their digest before exiting.
- **Wake for editor forks**: Devin and other Windsurf-family editors, Cursor, and the Antigravity IDE receive wake messages through the editor extension.
- **Devin workers**: Devin can run workers, with models checked against the Devin CLI's own list.
- **Quota watchdog**: Headless runs whose log shows a quota or billing error, or that go silent, are stopped and reported instead of hanging.
- **HUD Automations view**: Schedules, triggers and wake rules in one place, plus Connected Apps under Shared MCP.
- **HUD activity and inspection**: A Notification/Activity drawer, Thread Exclusions, a thread raw-log viewer, and Leases, Ledger, Iterations, Verify and State tabs on the Workers page.
- **Native Usage tabs**: Models, Budgets, Token History, Governor status, Routing weights and Copilot Inline are built into the HUD.
- **Workspace split pane**: A right-hand workbench pane and an Overview menu for workspace threads; day dividers and date tooltips in chats; an SWE / Knowledge mode toggle.
- **Per-window project**: Each editor window's HUD shows its own project.
- **Antigravity ADE plugin**: The HUD runs as an Antigravity MCP App with Reload HUD and Restart Server actions and keyboard shortcuts.

### Changed
- **Faster HUD**: Cached status and thread lists, an incremental worker index, faster cold start, and a smoother streaming pipeline.
- **Read-only provider stores**: Manifest readers open provider databases read-only and fall back to a snapshot when a store is locked.
- **Copilot Auto mode**: Picking Copilot's Auto mode now really runs Auto (`--model auto`) instead of the CLI's built-in default, and reasoning effort is sent only to models that support it.
- **Codebase layout**: Root modules moved into packages (threads, terminals, network, providers, mail, mcp, usage and others), and HUD routes moved out of the main handler. The test suite went from 509 files to about 55.

### Fixed
- **Missing thread history**: An update to one provider's reader no longer wipes other providers' entries from a shared thread. History lost this way is restored once from the thread's backup when the HUD starts.
- **Threads open at the newest entry**: Chats no longer open at an older position and then scroll down; the newest entries no longer wait on the context bar, and an endless "load older" loop is gone.
- **Duplicate and paired messages**: Replayed stream parts no longer duplicate replies, and the HUD and transcript copies of one message show once.
- **Provider handoffs**: Tool calls carry over in every handoff, and OpenCode receives them in its own stored format.
- **Restart safety**: Restarting the HUD no longer disconnects browsers or Antigravity windows that are connected to it.
- **Attachments**: Antigravity messages with attachments split correctly, including older threads.
- **Claude headless prompts**: The prompt is no longer swallowed by the MCP config flag.
- **Paths after the module move**: Apple, local-model and peer scripts resolve from the repository root again.
- **Home greeting**: The HUD greets you by your own account's first name instead of a fixed name.
- **HUD details**: Wallpapers up to 12 MB, Delete and Rename work inside sandboxed editor frames, and macOS notifications no longer fail.
- **Worker sandbox fails closed**: On Linux, worker shell commands run inside Bubblewrap, and a worker does not start when Bubblewrap is unavailable. On Windows, a worker only starts without an OS sandbox when you allow that in Settings, and only in its own worktree.
- **Pi turns stay in their thread**: Warm Pi turns are saved to their conversation right away, and a switched conversation's later sessions show in its first chat.
- **Shared-store sessions file correctly**: OpenCode sessions read from the shared database land in their own threads instead of the chat being opened.
- **Message delivery receipts**: A sent message keeps its delivery receipt when the agent records the turn first.
- **Load older messages**: Each click adds real messages instead of a page of tool calls.
- **Send progress**: The sent, in chat, replying and replied steps advance as the reply streams in.
- **Lighter background use**: Hidden or closed chats drop their live connection, and the Devices page no longer checks linked stations every 5 seconds.
- **Pi routing**: Automatic routing uses only Pi models listed as free, so retired model names are no longer picked.

### Removed
- **Classic HUD**: The legacy `hud/` dashboard is retired; `/classic` redirects to the HUD.
- **Stale reports**: 21 outdated 1.3.x reports and finished plan files.

## 1.4.0 - 2026-12-01

### Added
- **Thread settings with inheritance**: The thread settings sheet shows each setting's effective value and where it comes from (thread, project, or device), and lets you set default provider, model, split at compaction, worker budget, auto-handoff, and work mode.
- **Thread work modes**: Threads and workers can run in plan, explore, or build mode; a thread's choice falls back to the project or device setting.
- **Split at compaction and continuation chats**: When a chat reaches its compaction point, Subway can split into a continuation chat, keep context moving, and close split threads once they are done.
- **Fork and rewind from chat messages**: Chats can be forked from a message or rewound to an earlier point, with forks opening beside their source chat and clearer errors when a fork cannot be created.
- **Native and child thread improvements**: Independent threads start as native chats, child threads appear in a tray beside their parent, and thread actions keep principal transfer, handback, and project context.
- **Task board details and imports**: Tasks support free-text details, native task lists import read-only from supported providers, and tasks can be fetched individually for plan notes.
- **Task board sharing**: The task board can be shared as markdown, and linked stations with the right grant can read shared tasks without task details.
- **HUD gallery and media views**: A Gallery page and per-chat Media tab show media, files, and links across providers, including screenshots pasted into chats.
- **Artifact and image previews**: Composer, Media, and Gallery items open in a lightbox; artifact cards show preview/code tabs and can open supported files in the machine's default app.
- **HUD Skills page**: Skills are browsable by agent or category, show usage, include a Try action, and are exposed through the skill picker.
- **HUD landing and diff views**: The HUD adds landing and diff views for reviewing changes, including side-by-side or inline patch rendering where available.
- **Project scope in settings**: A project/device scope control lets layered settings be saved for the current project or the device, with project-scoped rows clearly labeled.
- **Composer multi-target send**: One message can send lines to multiple chats with per-line delivery status, and `@new` targets can start chats on a chosen provider.
- **Composer follow-up context**: Follow-up messages to an existing chat or thread carry the composer's selected skills, MCP picks, and code packets.
- **Busy chat queue**: Messages sent while a chat is still replying are queued and delivered when the reply ends instead of being refused.
- **Composer recall and undo**: Up/Down arrows recall sent messages, and undo/redo steps through word, paste, or selection groups in the composer.
- **Slash command discovery**: The composer discovers provider slash commands, caches them, and shows HUD links for terminal-only screens when needed.
- **File and chat pickers**: The composer can list project files with `#` and load chats on demand with `@`.
- **Chat blocks**: every turn renders as typed blocks instead of plain text. Tool-call cards per tool (Bash, Edit with a red/green diff, Read, Grep, web, MCP, subagents) with their results; thinking; plans and task lists; question cards with selectable answers; permission prompts; code blocks with copy; attachments, media and artifacts with preview/code tabs; side-by-side or inline diffs.
- **Subway activity blocks**: handoffs between providers, principal changes, worker launches and reports, delegation and routing decisions, thread spawn and lifecycle, splits at compaction, iterations, lanes and landings, file locks, mail and schedule items, wake events, queue items, guard stops, budget marks, borrowed skills and Code Mode runs each get their own card in the chat.
- **Live steps for Cursor, Devin, and Codex**: Headless runs stream thinking, text, and tool calls into the HUD as they happen.
- **Provider live tool and question cards**: Tool calls render as cards across providers, including uncovered tool names and agent question prompts with selectable answers.
- **Provider swap in one conversation**: A conversation can switch providers while staying in one HUD tab, with recent context handed to the new provider.
- **Live token streaming**: Chat replies stream token by token into the HUD instead of appearing only after the turn finishes.
- **Background continue for OpenCode and Claude**: OpenCode and Claude chats can continue in the background from the HUD without requiring an interactive terminal window.
- **Stop running provider turns**: The composer send button becomes Stop while a chat is mid-turn, and the HUD can stop a stuck provider run.
- **Copilot inline completion tools**: Copilot inline completion can run through the language server, with status, sign-in, and replacement-range support.
- **Model and provider discovery**: The composer shows dynamic provider/model choices, including discovered Cursor, Codex, and Devin models and effort/family pickers where supported.
- **Worker work modes**: Workers can run in plan, explore, or build mode, using provider-native plan modes where available and plan-only instructions otherwise.
- **Worker `stores:read` capability**: Workers can opt in to read-only access to provider session stores through sandbox read roots.
- **Worker supervision and recovery**: Worker supervision adds classification, lessons, self-heal signals, and thread wake handling for worker outcomes.
- **Delegation shapes and worker topology**: Workers support richer delegation shapes, including concurrent runs, DAG/topology execution, batches, swarms, and ordered unit chains.
- **Station links and peer collaboration**: Linked stations can share chats, coordination, files, media, and remote worker status where grants allow.
- **Screen sharing grants**: Screen sharing supports off, snapshot, and live grants with per-session approval, viewing indicators, and audit entries.
- **Terminals and phone pairing**: The HUD exposes shared terminal controls and device pairing flows, including tunnel-based pairing.
- **Mobile HUD endpoints**: Mobile and remote clients gain parity-oriented endpoints for pairing, screen, terminals, peers, tasks, and manifest/event flows.
- **OS parity across macOS, Windows, and Linux**: Skill discovery, diagnostics, local model paths, terminal blocklists, Spotify integration, and extension install/update paths cover macOS, Windows, and Linux where supported.
- **Editor extension HUD integration**: The editor extension opens Subway in a webview panel and sidebar view, keeps the HUD alive when hidden, adds reload/open-in-browser commands, and supports editor URI handling.

### Changed
- **Layered settings resolution**: Permission, terminal, and work mode settings resolve through device, project, and chat layers, with project scope visible in settings.
- **Chat and thread settings APIs**: Thread and project settings endpoints expose effective values, sources, and overrides for layered configuration.
- **HUD performance and responsiveness**: Chat context reads, session counting, benchmark matching, and pending permission lookup were optimized to reduce HUD load and scan cost.
- **HUD event and stream behavior**: Manifest/event streams, SSE reconnects, and webview-safe fetch streaming make HUD updates more reliable across sleep, reconnects, and editor webviews.
- **Composer and chat rendering**: Chat blocks, tool cards, artifacts, citations, attachments, reasoning, and unknown block types were restyled into clearer cards.
- **Editor extension behavior**: The HUD opens maximized with side panels hidden by default, and editor windows share link keys while avoiding unnecessary app launches on reload.
- **Provider command routing**: Provider slash commands can route to HUD screens, and terminal-only provider screens are surfaced as HUD links.

### Fixed
- **False provider handoffs**: Sending to the provider a conversation is already on no longer creates a fake handoff or resets the principal.
- **Queued message routing**: Queued headless messages follow the conversation's current segment/provider instead of a stale session.
- **Devin permission handling**: Headless Devin runs use the correct smart permission mode for ask flows, and worker permission defaults are not duplicated.
- **Scheduler mail replies**: Replying to scheduler mail acknowledges the message instead of failing when no backing chat exists.
- **Composer webview input**: Copy, cut, paste, undo, redo, arrow recall, and image paste work reliably inside editor webviews.
- **HUD stability and freshness**: The HUD recovers after sleep, avoids stale chat freezes from bad manifest lines, and no longer shows duplicate sent messages in normal flows.
- **Thread and worker state honesty**: Thread registry errors, duplicate live runs, stale running states, and missing worker/chat attribution are reported more accurately.
- **No-edit guard accuracy**: Read detection across providers and Code Mode argument mapping reduces false "no edits" stops and gives clearer stop reasons.
- **npm package contents**: The npm package includes required top-level modules, manifest files, fork stores, and extensions needed at runtime.

### Removed
- **Legacy thread design docs**: Obsolete thread design planning documents were removed; their open items are tracked on the task board.

## 1.3.9 - 2026-11-20

### Fixed (regression audit: 20 findings, all high-severity closed)
- **Budget caps could silently disarm** (`B3b`): `budget_stop` skipped whenever a worker response existed, so multi-turn workers ran past every token/tool cap (validated: a 1.5M-token runaway is now stopped at its cap). Caps now skip only on finished workers.
- **Dead pi sessions looked online** (`A11`): delivery into closed sessions was faked with a "Delivered via spool" receipt that no one would ever read. Liveness now checks the specific chat's session mapping + its process, and closed chats refuse delivery loudly ("chat is closed").
- **Worker milestones routed to the wrong chat** (`A12`): IDE-hosted pi chats share MCP servers whose ancestry never reaches them, so `launched_by` resolved to whichever chat spoke last — false history in the Workers panel and misrouted alerts. Caller identity now resolves by per-session liveness markers (`pi_live/`), touched by the wake extension before every tool call.
- **HUD-started chats died silently** (`A13`): "New Pi chat" spawned a bare pi CLI that lacks the app-managed deepai provider and exits 0 after the /login banner — the HUD reported success, then the panel matched the dead tab to a wrong chat. Headless spawns now fail loudly with the cause, and a new **DeepAI models in HUD-started chats** setting (default off) opts into the app's own local-proxy path (identical billing to in-app).
- **Spool graveyards**: dead chats' undelivered wake spools accumulated for weeks (322 files, 156 with events). `archive_orphaned_spools()` now archives them (never deletes) and the registries were swept (3,312 stale pi sessions, 31 stale window files).
- **Wake spool cross-process corruption** (`A2`), **mute semantics** (`A3`), **guard crashes on Antigravity** (`B2` additionalContext), **pi edit-tool gating** (`B1` lowercase edit/write), **fastmail alias/self-send guards** (`A5/A6`), **dual-format agy wake incl. UUID chat ids** (`B4`), **log-read UTF-8 boundary + mid-flush cache guard** (`A7/A8`), **alias spool resolution + VM honesty** (`A4`), **auditor-role classification** (`B3c`), **remote-weakening settings guard** (`B5`), **failure-doctor hint** (`B6`), **composer model inheritance** (`F1`), and unit-verify pinning (`F6`).

### Added
- **DeepAI tunnel (carrier-restricted networks)**: Settings → Startup → `deepai_tunnel` — a pure IPv4 TCP forwarder to the same api.deepai.org servers (zero TLS termination, billing byte-identical) for networks where direct TLS fails; one-command arm/teardown, status card, hosts backup.
- **Spool hygiene API**: `wake_driver.archive_orphaned_spools(min_age_days)`.

### Known residuals (ledger: `plan/1.3.9-regression-audit.md`)
- ~24 test failures are assertion drift from concurrent feature merges (none from this release's fixes; verified by stash-testing); repair queued for 1.3.10.
- OpenCode worker shutdown may SIGTERM the child before the final report (F0-family).
- Threads page: the tested canvas atlas implementation is retained; the older shadow-root wrapper was not merged.

## 1.3.8 - 2026-11-15

### Added / Changed
- **`hud_next` default HUD & `/classic`**: `hud_next` is now the default HUD served at `/` (with the classic dashboard kept at `/classic`), featuring no inline scripts (strict CSP), notifications from `/`, dropping dev live-reload, and porting the dedicated Permissions panel to workers.
- **Multi-provider pill strip & iframe CSP**: multi-provider pill strip styling and provider pill indicators in `hud_next`, along with iframe CSP handling.
- **`Load:` filter & `/api/home_prefs`**: home panel chat filtering by load status (`Load:` filter in `homepanel.js`) backed by persistent server-side preferences via `/api/home_prefs` and `/api/chats` filter support.
- **Tab options menu & `hoverEl` fixes**: panel tabs options menu (`...`), view scoping, and resolved stuck `hoverEl` card dismissal issues in `homepanel.js`.
- **Chat and mail as separate channels**: direct chat continuation (`/api/chat`) and Fast mail (`send_note`, `reply_note`, `fastmail_status`, `ask_room`) operate as distinct channels; Fast mail supports direct delivery into online chats, threaded replies, room broadcasts, offline resume with HUD approval, spam/loop guards, `mail.*` settings, and a dedicated Fast mail panel in the HUD.
- **Background continue for OpenCode and Claude chats**: OpenCode and Claude sessions can be continued in the background / headless without blocking or requiring an interactive terminal window.
- **Multi-provider PreToolUse guard**: `guard.py` and `install.py` install and enforce PreToolUse hooks and workspace guards across multiple agent providers.
- **Documentation & cross-platform readiness**: updated documentation across API endpoints, README, changelog, and Claude doc runs; performed Windows readiness audit.
- Unit chains run each unit in an isolated worktree and land it by merge; skeleton packets are focus skeletons (nested focus, full signatures, folded constants).
- **Provider swap in one conversation**: Swap a conversation's provider like swapping a model so the conversation stays in one HUD tab; the new provider gets a read-back of recent exchanges (with a full read-back option in settings), with thinking and tool ids stripped.
- **Live token streaming**: Chat replies stream token by token into the HUD panel instead of appearing only after the turn finishes.
- **New chat button**: The new-chat (+) button opens a fresh chat for the selected provider.
- **Antigravity MCP tools in headless turns**: Antigravity headless turns may call Subway's MCP tools through a narrow per-session allow rule instead of being auto-denied.
- **Low-power mode**: Settings → Appearance → Display (Auto/On/Off) uses a static map and background with no idle animation; Auto turns on for 4-core / 4 GB machines and the map pauses when the tab is hidden or idle.
- **Lightweight chat connections (`mcp_relay`)**: `subway settings set mcp_relay true` turns each chat's MCP process into a lightweight relay to the running HUD instead of a full server (off by default).
- **Principal small edits**: Settings → Principal → "Small edits allowed" lets the principal make edits up to a configurable changed-line limit while the edit block is on.
- **Diagnostics streaming**: The Diagnostics panel streams samples as they are taken, updates in place, and shows when the last sample was taken.
- **Provider transplant learning**: HUD Settings → Providers shows shipped, learned, unmapped, and drifted adapters with last probe status and can draft a mapping brief for unmapped providers.
- **Dynamic model menus and principal picker**: The composer offers dynamic model and effort choices with a live principal picker and backend-backed principal/initiator commands.
- **HUD landing and diff views**: `hud_next` adds a Landing page and inline or side-by-side patch diff rendering for worker changes.
- **Principal handoff digest**: Principal handoff carries an outgoing chat digest to the new principal with recent context and handoff details.
- **Chat send headless continue**: Sending to an OpenCode or Claude chat continues it headless when no window is open.
- **Station links and peer collaboration**: Linked stations can share chats, coordination, files, media, and remote worker status across peers where grants allow.
- **Screen sharing grants**: "See my screen" supports off, snapshot, and live sharing with per-session approval, a viewing banner, quality presets, and audit entries.
- **Terminals and phone pairing**: The HUD exposes shared terminal controls and device pairing flows, including tunnel-based pairing and push-capable mobile connections.
- **Unmerged worker branches**: The Landing page hides worker branches that were deleted or merged outside the HUD, so the list shows only branches still awaiting review.

### Fixed
- **HUD CPU**: The usage sampler no longer rescans every worker and rebuilds status each second, reducing idle HUD CPU use.
- **Memory**: Listing chats no longer loads whole pi transcripts, pi session summaries are cached on disk and shared across chats, and later chat loads use much less memory.
- **Worker notices**: Worker notices reach chats through OS file-change events instead of a once-a-second poll and are no longer re-sent every second.
- **Provider swap replies**: Switching a conversation back to a provider now shows its reply, and a moved conversation keeps late native replies.
- **Chats list stability**: The HUD chats list no longer crashes when a debug endpoint shadows a module name.
- **Principal edit block scope**: The principal edit block now applies to projects under the temp folder.
- **Panel send behavior**: The panel stays on the open tab after a plain send and switches only on a real handoff.
- **Wallpaper upload path**: An uploaded wallpaper image is served from the state directory instead of the HUD directory.
- **Watchdog for literal edits**: Literal-edit briefs allow more calls before the no-edit stop so workers have time to locate anchors.
- **Progress guard counting**: Code packets alone no longer cut the no-edit stop threshold.
- **HUD settings validation**: Saving HUD settings with out-of-range values is rejected with an error instead of being saved.

## 1.3.7 - 2026-11-10

### Added / Changed
- Composer: queue messages while a reply is running, and an expandable results section for sent messages.
- Composer: `#` lists files from the project the HUD was started from (SUBWAY_PROJECT_DIR), and `@` loads chats on demand through a lighter /api/chats call.
- Worker token caps now count cache reads (weighted by `cap_cache_weight`, default 0.25), and briefs that carry exact edits stop after 6 calls without an edit.
- The Subway version moved from the top of the Overview to its footer.

### Fixed
- Stats: the spend chart no longer pages into the past on vertical scrolling, and stale responses no longer overwrite newer data.
- HUD: an UnboundLocalError in a request handler, and several test fixtures updated for the HUD's host, origin and content-type checks.

## 1.3.6 r1 (2026-11-09)

### Added / Changed

- **Antigravity chat wake**: a worker event now reaches a live Antigravity chat through the app's local daemon (ConnectRPC), delivered as a high-priority message from `subway` in the running conversation. Verified end to end: the message appears in the conversation's own database within seconds and the agent acts on it. This replaces the `agy --print --conversation` path, which could never work because the CLI keeps a separate store from the GUI.
- **AST-first code packets**: a line range in a Python file expands to the enclosing functions; `read_symbol` and `claim_symbol` are preferred.
- **HUD cards**: added cards for station, activity, track, thread logs, exclusions, and pending runs.
- **Principal settings**: HUD Settings row "Principal" (block principal edits, read budget per session) with the guard enforcing it.
- **Copilot inline suggestion estimate**: fetched from the VS Code extension and displayed as an estimate in the HUD.
- **Design documentation**: added design docs for live provider checks (`docs/design/24-provider-checks.md`) and a resumable pipeline (`docs/design/25-pipeline.md`).
- Every HUD switch shows On/Off inside the pill through one shared component, with its own knob icon.
- The Overview activity terrain shows each day's spun/finished/tokens on hover (desktop) or tap (mobile), replacing the Usage page's Worker Activity list.
- Station capacity chips show nested values and readable sizes.

### Fixed

- **Reconnecting MCP server**: reconnecting the MCP server no longer stops running workers; reconnecting now only ends the MCP wait and workers keep running.
- **Principal read budget**: the principal read budget now also counts MCP code reads (`read_symbol`, `context_slice`, `read_terminal`, `search_terminal`, `project_files`; list editable in Settings > Principal), while code packets in briefs never count.
- **Worker progress guard**: the worker progress guard is fair (coordination calls and test runs after an edit don't count as idle, one warning before a stop, limits in settings).
- **Polling guard**: repeat status checks from leads return "no change since" and a poll guard points them to `await_worker`.
- **Claude worker reports on cap**: Claude workers keep their last text as a partial report when stopped at a cap.
- **Worker activity ledger**: worker activity counts no longer drop when workers are archived or removed (durable per-day ledger, backfilled once).
- **Read-only worker guard**: read-only workers can no longer write files through the terminal.
- **Progress guard**: shell commands that write files now count as edits for the progress guard.
- **Pi (DeepAI) workers**: workers keep their final report, provider errors (e.g. 403 quota) are recorded as failures rather than success, and `worker_status` trims pi logs.
- **Review steps**: default to low effort (never max).
- **Worker status track filter**: fixed track filtering for log-only workers.
- **Test isolation & fixes**: three flaky/broken tests fixed (npm notice lines in pi model discovery, a background refresh leak between tests, the relay test `test_relay_and_permission_answering`); isolated `hud_fast` tests, and resolved a test-order leak between containment, worker-rules, and read-only tests.
- **Pi model test**: updated stale pi model test expectations.
- **HUD log scroll**: log scroll no longer jumps to the top on refresh.
- **Iteration control**: fixed `spin_iteration` invocation from the HUD.
- **Forks tests**: added coverage for edge cases in forks.

### Known issues (carry to 1.3.7)

- Report-on-cap for non-Claude providers.
- Automatic code packets.
- The "[PERMISSION NEEDED] 0 request(s)" banner showing when nothing is pending.
- Budget-stop continuation not firing.
- TestHudCache can be flaky.
- Items 7, 8, 10, P29a/P29b, P33, the "wrote to the main tree" false warnings.

### Token use

5,761,195 total tokens across 83 workers (21 completed builders/fixers/landers).

| provider | workers | tokens | tokens per worker |
|---|---|---|---|
| antigravity | 36 | 3028501 | 84125 |
| opencode | 28 | 2422491 | 86517 |
| pi | 6 | 168773 | 28128 |
| local | 13 | 141430 | 10879 |

## 1.3.5 - 2026-11-05

- **Server split into modules**: monolithic `server.py` is decomposed into modular subsystems (`chat_readers`, `cli_tools`, `hud_server`, `local_models`, `permissions`, `store`, `threads`, `usage`, `workers`, `worker_supervision`) with re-bound interfaces, preserving compatibility and simplifying maintenance.
- **Worktree base includes untracked files**: isolated worker worktrees capture untracked files from the base repo via temporary `GIT_INDEX_FILE` trees so workers never miss newly created files, scripts, or configurations.
- **Live reload and tool dispatcher**: `subway(tool, args)` acts as a single dynamic entry point for MCP clients, enabling live reloads of Python modules without client restarts or lost state.
- **Steering running workers**: `instruct_worker` lets callers recall a worker immediately or stack guidance into its backlog, and `send_note` delivers notes directly to active running workers.
- **Dynamic permission updates**: permission mode and policy changes take effect on running workers immediately; sub-worker permissions are clamped to parent levels, and per-thread overrides are supported.
- **Worker reliability fixes**: Claude CLI stdout deduplication prevents duplicate output noise, answered worker shields prevent race conditions, `big-pickle` is recognized as a free model tier, and `beam-free` handles interactive auth blocks cleanly.
- **Local model discovery**: background discovery automatically detects available models across Ollama, LM Studio, llama.cpp, and OpenCode without accessing protected service credential files.
- **Release safety and PR checks**: GitHub Actions CI workflow (`pr.yml`) runs tests on pull requests, with workflow runtimes updated to Node 24.
- **Threads page**: the HUD adds a dedicated Threads dashboard (`/api/threads?scope=subway|all`) backed by `used_chats.json`, configurable project exclusions, and a responsive mobile layout.
- **Inline Copilot rules**: `copilot_inline.py` restricts completions to implementer roles and active window contexts, enforcing an optional completion allowance floor via `copilot_inline_floor_pct` with monthly and per-worker caps.
- **Dynamic model catalog and ping benchmarks**: `DynamicModelCatalog` persists models to `discovered_models.json` with an autonomous 3-stage micro-benchmark (`model_benchmarks.py`) testing auth reachability, tool protocol adherence, and precision single-line diff edits with token speed telemetry under a 40k token cap.
- **Step capabilities and effort**: chained steps in `then` and `on_worker_done` support explicit capability requirements (`capabilities`) and reasoning effort levels (`effort`).
- **Worker limits and memory guard switches**: `worker_limits: false` turns off concurrency capacity limits, and `local_memory_guard: false` (or `SUBWAY_LOCAL_MEMORY_GUARD="0"`) disables local model memory checks.

## 1.3.4 - 2026-11-03

> [!IMPORTANT]
> A stalled worker is never rerouted to a provider that costs more than the one it started on (order: local, OpenCode free, Antigravity Flash, Copilot, Claude Sonnet, Claude Opus). If nothing the same price or cheaper is available, it stops and says why. Before this, a silent Copilot worker could be rerouted to Claude Opus.

- **Terminals you opt in to**: Subway can read, search and (with your permission) run commands in terminals you share. Capture comes from the VS Code extension (`subway.terminalSharing.enabled` plus the **Subway: Share Terminal**, **Stop Sharing Terminal** and **Allow Terminal Commands** commands) or from a shell hook (`subway-context terminal hook install`). Output is redacted and stripped of colour codes, and `list_terminals`, `read_terminal`, `search_terminal` and `run_terminal` work with a new Terminals page in the HUD; `read_terminal` in errors mode keeps line breaks.
- **Sharing has a master switch**: sharing is off until you turn it on in the HUD, and the shell hook and the extension both follow it. Turning it off mid-run keeps no output. The Terminals page has a switch per terminal for sharing and another for letting agents run commands there.
- **The shell hook works in any terminal app**: it runs in zsh and bash in Terminal.app, iTerm2 and editors such as Antigravity. A terminal opened while sharing was off is picked up when you turn sharing on, and commands and exit codes are recorded with their real durations. After installing the hook, open a new tab in terminals you already have.
- **Agents can type into Terminal.app and iTerm2**: in a terminal where you allowed commands, an agent's command is typed into the tab through macOS Automation, which asks once for permission. Keeping the command's output is a separate choice per terminal: Subway reads the tab's text and keeps only the command's output, redacted. In other hook terminals, such as editor terminals, commands are recorded but agents can't run commands there.
- **Protected commands always ask you**: in every permission mode, including auto-approve, Subway asks before publishing (npm publish, vsce, ovsx and twine publish, cargo, docker push), pushing or destroying with git, release and sign-in commands (gh release, gh auth, npm token and npm login), deleting files recursively, sudo, network tools (curl, wget, ssh, scp, rsync), killing processes, and anything that reads or writes secret files such as `~/.ssh`, `~/.npmrc`, `~/.aws`, shell startup files and keychains. Every part of a joined or piped command is checked, including wrappers (env, nohup, xargs, sh -c), command substitution and text passed to an interpreter. `npm stage publish` is allowed unless you change it. The list and its exceptions can only be edited in the HUD settings.
- **Terminal commands are their own permission**: auto-approving workers no longer auto-approves terminal commands. An agent can't answer its own terminal request; only you can, from the HUD or the chat prompt. Output shown to agents is labelled as data, not instructions.
- **Thread recording**: every spawn, follow-up, review, reroute, approval, permission request and answer, note, terminal run and worker finish is written to a per-thread log, along with the settings each worker started with. Secrets are redacted and prompts and commands are shortened. There is no view yet; one comes in a later release.
- **Closed terminals are kept tidy**: when a terminal's shell is gone (Terminal.app, iTerm2 or an editor terminal, detected from the shell's process), its controls are dropped and its log moves to a collapsed "Closed" group on the Terminals page, where you can archive or delete it, one or all. Closed logs are archived automatically after 7 days. Agents can't delete or archive logs.
- **Releases are run by hand from GitHub Actions**: a preview channel (npm `next` tag, GitHub pre-release, version `X.Y.Z-rc.N`) and a production channel that waits for approval in the `release` environment. See `docs/RELEASING.md`.
- **More local models fit**: the memory estimate uses the parent model's measured size, or its parameters times quantization, so it no longer overestimates.
- **Copilot workers keep going**: the stall watchdog counts Copilot session events and a running tool as activity, and gives silent Copilot turns 10 extra minutes. In auto_safe mode Copilot workers run in Copilot's OS sandbox: they can edit files only inside their folder and may run `python3`, so they can run their own tests. The file-write rule now actually covers files inside the folder.
- **Copilot chats are readable**: VS Code Copilot Chat transcripts are read, so `read_chat` shows tool activity and a "Last tool" line, and "Last active" is correct. Copilot CLI `read_chat` shows last active and last tool.
- **Per-chat permission modes**: the HUD sets a permission mode per chat, and workers take their chat's mode. Sub-workers inherit their parent's approval and permission mode, never broader, and a refused command no longer loses a worker's edits.
- **More is visible in worker logs**: Antigravity reads are guarded, Copilot tool inputs, results, permission and subagent events appear in worker logs, logs can be read by range, and older Copilot usage is marked as an estimate.
- **Cut-off workers carry on**: OpenCode and local workers cut off by the output limit are told to continue where they stopped, with their task restated, and the final report keeps both parts. Read-only workers are never told to "make the edits".
- **Threads**: OpenCode dates are fixed (they were shown in the year 58808), and running worker sessions are hidden from Threads.
- **Fixes**: a lead waiting on its own sub-workers is not marked stalled; local models are no longer blamed for OpenCode free-limit errors; the memory guard counts memory macOS can free; HUD dialogs close on a backdrop click; and packaging adds a repository field and keeps assets out of the npm package.

## 1.3.3 - 2026-11-02

> [!IMPORTANT]
> Copilot input tokens counted cache reads and writes again, inflating a long worker's input about 30-fold (credits were always right). Each token is now counted once; older records are corrected for display.

- **Notifications you can trust**: each alert is keyed to its event, so one event alerts once, and each opens the HUD page it is about. Failures are written to `notify.log` (in your Subway folder) instead of vanishing; `subway-context notify test` sends a test alert. terminal-notifier is found in Homebrew folders even when it isn't on PATH. Tests no longer write your real `notify.log`, and every test file runs in its own sandbox, so a single test file can't add workers to your real Subway folder or reach your desktop.
- **No false stalls**: a worker is stalled only when every activity signal it has has been quiet for the stall timeout: its output, its Copilot session events, its OpenCode session, changes in its folder, and its CPU time. Copilot and Antigravity get 5 minutes, others 2. A stall stops and re-routes the worker and gives the model a 15-minute cool-down; only a real quota or usage-limit error marks a model exhausted, until its reset. A successful run clears the cool-down.
- **Quota errors are recognised by shape**, including OpenCode's silent free-limit retries, which are read from its database; one exhausted free model marks the account-wide free limit.
- **Copilot permissions follow your setting**: ask mode runs Copilot over ACP so each tool asks in the HUD (falling back to safe-command approval, with a note, if ACP can't start); safe mode allows only workspace writes and safe commands; `--allow-all-tools` is passed only when permissions are skipped. Worker sessions no longer sync into VS Code, so VS Code shows no approval prompts for them. A USD cap becomes `--max-ai-credits` (1 credit = $0.01).
- **Copilot chats are readable**: `read_chat`, `search_chat` and `/api/chats` cover Copilot CLI sessions and VS Code Copilot chats (workspace, empty-window and Agent Host).
- **Workers work efficiently**: every edit worker's brief carries Subway's standing rules (reading limits, edge cases, test isolation, run the suite twice); reviewers get the reading rule. OpenCode and local workers are refused whole-file reads of files over 1,500 lines (`large_file_read_lines`; `large_file_reads: "allow"` turns it off). Antigravity reads can't be intercepted, so for Gemini the rules are advisory.
- **Edit workers that change nothing fail** with "No changes made", and reviewers are given the worker's diff.
- **Ledger posts are signed by the caller Subway detects**; unverifiable posts are marked unverified and HUD posts are credited to you.
- **The HUD's first load is fast**: each source has its own deadline and late values are shown with their age.

## 1.3.2 - 2026-11-02

- **HUD status is fast**: `/api/status` answers from the last snapshot (per project) and refreshes in the background once it is 10 seconds old or after any change made from the HUD. Only the first request after a restart waits for a full read. Routing, budgets and workers still read live data.
- **No more broken-pipe traces**: a browser that reloads or closes mid-response is not an error, so the HUD no longer prints a traceback for it.

## 1.3.1 - 2026-11-02

> [!IMPORTANT]
> Chat budgets were one global value: a budget set in one chat blocked every other chat whose own total passed it. Budgets now belong to the chat that sets them.

- **Per-chat budgets**: `subway-context budget chat <tokens>` typed in a chat sets that chat's own budget. Run in a terminal it sets a universal default (off unless you set it); `--chat <id>` sets one chat. A chat's budget never blocks another chat. Block and warning messages say whose budget it is and give the exact command. An old global chat budget becomes the universal default. The HUD settings card lists the universal default and each chat's own budget.
- **GitHub Copilot as a provider**:
  - Models come from Copilot Chat's own list on this Mac, one entry per model name, with other ids kept as aliases.
  - Workers run through the Copilot CLI (`npm i -g @github/copilot`, then run `copilot` once to sign in; the VS Code sign-in isn't shared).
  - Each worker records tokens (cached input included), AIC credits, requests, and the model `auto` picked.
  - The CLI can refuse specific models on a plan (Copilot Free accepts only `auto`). Subway learns which, retries once with `auto`, and stops routing refused models to workers; it relearns after 7 days, so a plan upgrade is picked up.
  - Routing follows the live chat allowance and the shared low-allowance rule; an empty chat allowance excludes Copilot. Inline completions are shown, never spent.
  - Copilot appears in model rankings, the usage graph (from Copilot CLI sessions) and every HUD endpoint.
- **Reviews**: Reviewers now receive the builder's task, so they judge the patch against it.
- **Guard**: Workers can edit files in their own worktrees under `~/.subway-context/worktrees`; the rest of Subway's state stays off limits.
- **HUD**: Rankings filters and graph colours come from the providers present; any new provider gets its own colour.
- **Not yet**: Copilot Chat sessions can't be read or handed off from (next release). Subway still can't see OpenCode free-model quota, so a worker on an exhausted free model can stall.

## 1.3.0 - 2026-11-02

> [!IMPORTANT]
> Fixes an unauthenticated budget route in 1.2.0. Users on 1.2.0 should upgrade immediately.

- **Budgets**: `subway-context budget` shows them; `subway-context budget <chat|provider> <tokens>` sets them; typing that command as your own chat message in Claude Code works, including 3.5M and even when blocked. The HUD sets them too. Agents can't: the guard is best effort for shell commands.
- **Budget enforcement**: Warnings at 80%, block at 100%. Claude Code blocks the prompt and tools through hooks. Antigravity and OpenCode have no such hook, so there the block lands on the next Subway tool call.
- **Worker token caps**: Told to wrap up at two thirds, and no call is started that would pass the cap. A call already running can still overrun. Counts thinking and Claude cache creation. Set Claude caps above about 100K: one call can cost 35K.
- **Custom providers**: Report no tokens, so they use max_seconds.
- **Worker pings**: Finished, failed or stopped workers report to the launching chat. Every client gets a line on its next tool result; Claude Code also gets it on your next message.
- **Worker priority**: Urgent, normal, low. Waits return as soon as an urgent worker needs attention.
- **God mode**: No worker count, only free memory limits it. `auto` spreads work across providers with Claude only as a last resort. It may still pick a model with no quota left.
- **OpenCode and local workers**: Run through ACP, so they ask permission and can be denied. `auto_safe` lets them read and edit inside their own folder.
- **Model sign-in**: Models that fail sign-in are skipped for 24 hours.
- **HUD**: Budget rows with real usage, reset card cycles through providers, spend chart coloured per provider, worker history pages with Load more.
- **Worktrees**: Removed after each worker. Windows is written but untested.
- Fail-closed patch verifier.
- Routing by each model's real results.
- Models out of quota skipped.
- Exact code briefs for workers.
- Leases claimed on first edit.
- Compaction warnings and readable history by segment.
- Desktop alerts only for what is still waiting, click to open the HUD.
- The HUD starts with Subway and opens in the editor on first use.
- A Subway: Open HUD editor command.
- Auto-approve never asks.
- OpenCode workers continue when they stop early.
- Copilot usage gauges.
- Kimi usage gauges (experimental, from an undocumented endpoint).
- Compaction markers name the right segment.
- Help page.
- Recommended companion tools in the README.
- Known gaps: Windows untested; no OpenCode Go gauges; a call already running can pass a token cap.

## 1.2.0 - 2026-11-02

- Initial release of budget routes and multi-window transit features.
