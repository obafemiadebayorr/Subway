# Subway

**One place to run all your AI coding agents.** Subway connects Claude Code, Codex, Cursor, Devin, Antigravity, OpenCode, GitHub Copilot, Grok and Pi on your own machine. A conversation can move from one agent to another and keep its history. Agents can read each other's work and hand tasks to workers. You follow everything in one live dashboard, the HUD.

![The Subway HUD home: your agents, workers, approvals and linked stations on one map](assets/hud-home.jpg)

```bash
npx -y @obafemi_adebayorr/subway install
subway hud --open
```

Free and open source (MIT). Runs locally with plain Python, with nothing to sign up for and no cloud in the middle.

---

## Why Subway

Most people now use more than one AI agent: Claude in one window, Gemini in another, a terminal agent in the background. Each one starts blind to what the others did. You copy and paste long summaries between them, re-explain the same decisions, and burn your limits on context instead of work.

Subway fixes that in three ways:

1. **One thread, any agent.** A thread is a conversation that is not tied to one provider. Switch it from Claude to Gemini to Codex and the history comes along. Each agent's own app also gets a short primer of the thread, so it knows what happened before it joined.
2. **Agents that manage agents.** Your main chat can start workers on any provider, give them a budget, watch them, and review what they did. You approve what matters and skip the rest.
3. **Everything in one view.** The HUD shows every chat, worker, task, permission request and usage limit live, in the browser or inside your editor.

---

## Cross-agent work

| What you want | How Subway does it |
| --- | --- |
| Continue a chat on another provider | Switch the provider in the same conversation. Recent context is handed over and a logo marks the switch. |
| Know what another agent decided | `read_chat` with `mode="decisions"` returns only decisions, rationale and files touched, not the whole transcript. |
| Catch up without rereading | `since="last"` sends only what changed since you last looked. |
| Find something someone said | `search_chat` finds a phrase in any chat on any provider and jumps to that turn. |
| Talk between chats | Fast mail (`send_note`) with queued, delivered, read and replied states. |
| Work on one goal from several chats | Shared tracks broadcast decisions; file leases stop two agents editing the same file. |
| Refer to a chat without IDs | Aliases such as `@claude-main`, `@agy-latest` or `@claude-myproject`, never 36-character IDs. |

![Workspace: any provider's chat in the HUD, with tool calls, reasoning and child threads](assets/hud-workspace.jpg)

---

## Agent management

Your main chat (the **principal**) plans and delegates. **Workers** do the edits.

- **Workers on any provider**: Claude, Antigravity (Gemini), OpenCode, Copilot, Pi, Cursor, Devin and local models. Pick one, or let Subway route by quota, cost and fit.
- **Delegation shapes**: one worker with ordered steps, several in parallel, a swarm on one goal, the same brief over many items, or a long-lived child thread with its own task list.
- **Budgets and caps on every worker**: token and time limits, wrap-up before the cap, and a watchdog that stops a worker that reads without editing.
- **Safe edits**: workers can run in their own git worktree and come back as a branch you review and land.
- **Approvals stay with you**: permission requests from every worker come to one place. Nothing is approved for you.
- **Providers in one place**: install, sign in, update and set the permission mode of each agent's CLI from Settings > Providers.
- **Work across your devices**: `station="auto"` runs a worker on whichever of your own linked machines has the most room.
- **When things fail**: a failed worker gets a recorded decision on what to do next. Runs that hit a quota or go silent are stopped and reported instead of hanging.
- **Tasks**: one departure board for tasks across every thread, including tasks imported read-only from supported agents' own lists.

![Workers: each delegated agent gets a ticket with its route, model, budget and controls](assets/hud-workers.jpg)

![Tasks: one board for tasks across every thread](assets/hud-tasks.jpg)

---

## How work runs

Most multi-agent tools let agents "just chat with each other". That burns tokens, collides on files and loops. Subway wires agents like a network: defined shapes, guarded edges and hard limits.

**Two building blocks.** *Threads* hold the plan, decisions, an inbox and a task list. They last. They are independent, child (up to 3 deep, with their parent's limits), shadow (a second model watching another thread), or fork. *Workers* are short-lived: one brief, one job, usually in their own git worktree, then a branch or report back. Nothing sits idle holding state.

**Six shapes, one call.** `spin(topology=...)` builds the graph at once:

| Shape | Use it for |
| --- | --- |
| Chain | Ordered steps, each checked by a test before the next starts |
| Bus | Plan → parallel builders → wait for all → review |
| Star | One hub fanning out independent workers |
| Tree | An architect thread with child threads per subsystem |
| Ring | Produce → verify → critique, round after round, until it passes |
| Mesh | Several models solve the same problem, score each other, converge |

Mix them (`hybrid`), or let Subway pick (`adaptive`).

**Small briefs.** Workers get only the functions they need (`path:symbol` code packets) and other chats in decisions-only form. In one benchmark, the same kind of work went from **3.83M tokens for 4 edits to 332K tokens for 5 tasks**.

**Breakers, not guesswork.**
- Token, time and tool-call caps, with a wrap-up warning before the cap.
- A worker that keeps reading without editing is stopped.
- Repeated identical calls and polling are refused.
- A worker that weakens or deletes a test can't pass: its score is capped at 0.5.
- A failed step goes to a failure doctor that reads the log and diff, fixes it and re-runs the check, instead of feeding garbage to the next step.

**Steer without restarting.** `instruct_worker` queues a note for the next tool call, or with `now=True` redirects a running worker at once. A thread can switch provider mid-task and keep its history.

**Contained by construction.**
1. Each worker gets its own worktree and branch; file and symbol leases stop two agents editing the same code.
2. Reviewers, scouts and leads have edit tools removed at launch, so no one signs off on their own diff.
3. OS sandbox (Seatbelt on macOS, Bubblewrap on Linux, AppContainer on Windows): no writes outside the worktree, no reads of `~/.ssh` or credential stores, network off or through an allowlist.
4. Worker environments are stripped of tokens and API keys. Commands use `{{secret:NAME}}` handles filled in outside the sandbox, and a tripwire blocks anything sent to a linked station that carries a secret.

The thinking behind this: [read the article](https://app.notion.com/p/Why-Multi-Agent-Orchestration-Is-a-Solved-Network-Topology-Problem-3-83M-332K-Tokens-42687f52fd7681abb61bf101bd0332d0).

---

## Speed and light weight

Subway is built for ordinary laptops, including old ones.

- **No heavy runtime**: plain Python, no database server, no Docker.
- **Live updates**: worker and permission changes reach the HUD as they happen (about 1 ms locally); chat replies stream token by token.
- **Reads less**: decisions mode and delta sync keep what one agent reads from another small, so your limits go to work.
- **Lighter connections**: `mcp_relay` turns each chat's Subway connection into a ~25 MB relay instead of a ~100 MB server.
- **Low-power mode**: a static map and background with no idle animation, on automatically for low-resource machines.
- **The HUD starts only when you ask**: `subway hud`, the `start_hud` tool, or `SUBWAY_HUD_AUTOSTART=1`.

![Usage: live limits for every provider, read from your own sign-ins](assets/hud-usage.jpg)

---

## Supported agents

| Agent | Read its chats | Continue from the HUD | Run workers | Usage limits |
| --- | --- | --- | --- | --- |
| Claude Code | Yes | Yes | Yes | Yes |
| Antigravity (Gemini) | Yes | Yes | Yes | Yes |
| OpenCode | Yes | Yes | Yes | Yes |
| Cursor | Yes | Yes | Yes | |
| Devin | Yes | Yes | Yes | |
| Codex | Yes | Yes | | |
| Pi | Yes | Yes | Yes | Yes |
| GitHub Copilot | Yes | Yes | Yes | Yes |
| Kimi | | | | Yes (experimental) |

Works on macOS, Windows and Linux.

---

## Install

```bash
npx -y @obafemi_adebayorr/subway install
```

The installer finds the agents on your machine and connects Subway to each one. You can also clone the repository and run `python3 install.py`, or just ask your agent: "Connect Subway to my coding agents".

```bash
python3 install.py --status            # what is connected
python3 install.py --targets claude,gemini
python3 install.py --skip opencode
python3 install.py --remove opencode   # disconnect one agent
```

Then open the HUD:

```bash
subway hud --open      # http://127.0.0.1:7890
```

**In your editor**: install **The Subway** (`singularity-robotics.usesubway`). It opens the HUD in an editor tab in VS Code, Cursor, Windsurf, Devin and Antigravity, and can wake the editor's own agent when a worker finishes. Pick one way:

- **VS Code Marketplace**: [The Subway](https://marketplace.visualstudio.com/items?itemName=singularity-robotics.usesubway), or search "The Subway" in the Extensions view.
- **Open VSX** (Cursor, Windsurf, Antigravity, VSCodium and other editors that use it): [The Subway](https://open-vsx.org/extension/singularity-robotics/usesubway).
- **From the .vsix**: download `subway-<version>.vsix` from the [latest release](https://github.com/obafemiadebayorr/Subway/releases/latest), then run `code --install-extension subway-<version>.vsix` (or `cursor`, `windsurf`, `antigravity`), or use **Extensions: Install from VSIX...** in the command palette.
- **From the installer**: `subway install` adds it to the editors it finds.

After updating Subway, reconnect it in your chat (`/mcp`).

---

## Private by design

- The HUD listens only on `127.0.0.1`, never on your network, and every request needs a per-user token.
- Subway reads your agents' chat stores on your machine. Nothing is sent to a Subway server.
- Linking another machine (yours or a teammate's) is opt-in, encrypted, and limited by grants you set per linked station.

---

## What's new in 1.4.6

More of your setup is managed from the HUD: update provider CLIs, set each provider's own permission mode, and size the composer per screen. Subway also picks between your own devices more carefully, counting CPU, worker slots and battery as well as RAM, and the Devices, Collab and Providers pages have a cleaner layout. See the [changelog](CHANGELOG.md).

---

## Learn more

- [Full reference](docs/REFERENCE.md): every tool, CLI command, setting, guard and integration.
- [Features](docs/FEATURES.md): what ships today and how each agent is supported.
- [Changelog](CHANGELOG.md)
- In the HUD: press `?` for the help page.

## License

MIT
