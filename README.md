# Omni Remote

Omni Remote is a self-hosted mobile and tablet dashboard for coding agents and terminals. Its web app brings **Herdr TUI (`TUI`)**, **Herdr.app / herdr-core (`CORE`)**, and **Rex (`REX`)** into one unified Inbox — turning running CLI coding agents into a **structured Chat Bubble experience** with inline code diffs, tool cards, and one-tap Terminal fallback, without merging or disturbing your desktop sessions.

It runs in any browser and installs cleanly to the home screen (PWA full-screen) on iPhone, iPad, and Android.

[Try the demo](https://herdr-demo.pages.dev) · [Screenshots](#screenshots) · [Chat Bubble Mode](#chat-bubble-mode) · [Supported Runtimes](#supported-runtimes) · [Run the relay](#run-the-relay) · [Remote access](REMOTE_ACCESS.md)

## Screenshots

Captured from the current Omni web app in dark mode using synthetic data (`390 × 844` mobile and `1024 × 740` tablet viewports at 2× DPI).

### Mobile (`390 × 844`)

| Unified Inbox (`TUI` · `CORE` · `REX`) | Chat Bubble Mode (Diffs & Working State) | Spaces, Pane Map & Launch |
|:--:|:--:|:--:|
| <img src="public/omni-mobile-inbox.png" alt="Phone Inbox showing Herdr TUI, Herdr Core, and Rex agents grouped by Needs You, Ready Unseen, Working, and Recent" width="260"> | <img src="public/omni-mobile-chat.png" alt="Phone Chat Bubble Mode showing user prompt bubble, collapsed tool group, expanded edit_file code diff, assistant markdown reply with code copy header, and live Working indicator" width="260"> | <img src="public/omni-mobile-spaces.png" alt="Phone Spaces view showing Rex project tabs, local New terminal and Run a command buttons, and interactive tiled pane map" width="260"> |
| Triage **Needs You**, **Ready · Unseen**, **Working**, and **Recent** across all runtimes with source badges and space filter chips. | Switch between **Chat** and **Terminal** on any pane. Read structured bubbles, collapsible tool groups, inline `+`/`−` diffs, and live **Working** status. | Drill into projects by tab, tap panes in the live **Pane map**, and start local terminals or custom commands without stealing desktop focus. |

### Tablet (`1024 × 740` two-column layout)

The compact session hides the global app bar while keeping the Spaces sidebar, session switcher, and Settings directly accessible.

**Structured Chat Bubbles (Rex `omp` pane with sidebar & inline diff)**

<img src="public/omni-tablet-chat.png" alt="Tablet two-column session showing Spaces sidebar on the left and Rex OMP structured chat bubbles with expanded diff on the right" width="900">

**Live Terminal & Quick-Key Controls (Rex shell pane with tab/pane strip)**

<img src="public/omni-tablet-session.png" alt="Tablet two-column session showing Spaces sidebar on the left and live ANSI terminal output with tab strip, Chat/Terminal toggle, and customizable quick-key strip on the right" width="900">

## Features

### Chat Bubble Mode

Omni turns terminal coding agents into a mobile-native chat interface without requiring third-party proxies or spawning duplicate agent processes:

- **Structured bubbles & rich Markdown:** renders user prompts and assistant replies as clean chat bubbles with syntax-labeled code blocks and a sticky top-bar **Copy** button that stays clear of horizontally scrolled code.
- **Collapsible tool activity & interactive diffs:** routine tool calls (`read_file`, `run_command`, `Bash`, `Grep`, etc.) automatically fold into expandable `{count} tool actions` groups, while file edits (`Edit`, `MultiEdit`, `Write`, `edit_file`, `replace_file_content`, `write_file`) surface directly as expandable inline `+added / −removed` diffs. Failed tool calls highlight their error reason immediately.
- **Zero-hook local session binding:** on macOS and Linux, Omni verifies the pane's live foreground/same-TTY process and binds directly to that exact process's active session index or open file handles (never guessing a log from the working directory, and never leaking across two agents in the same folder). Switching conversations via `/clear`, `/new`, `/resume`, or `/fork` invalidates the old target automatically.
- **Local read-only transcript safety:** bubble reading only opens local transcript files on disk (`O_RDONLY`) and inspects local process handles owned by your user. It never reads OAuth tokens or provider credentials, never calls model APIs, and never modifies agent binaries or configs.
- **Instant Chat ↔ Terminal switching & live fallback:** every pane exposes a top-bar **Chat / Terminal** toggle. Switching views keeps your active session and unsent reply draft intact. If a pane has not saved a transcript yet (for example, before its first prompt or on an unsupported CLI), **Chat** smoothly shows the same pane's wrapped live terminal output with the reply composer ready, and upgrades automatically to structured bubbles once a transcript is bound.
- **Live Working indicator, search & pagination:** displays a live **Working** indicator when the agent reports active work, supports in-conversation filtering (**Find**), toggling tool rows (**Tools**), and reverse pagination (**Load older turns**) with byte-budgeted pages for mobile links.

#### Chat Bubble Support Matrix

| Agent CLI | Herdr TUI (`TUI`) | Herdr.app / Core (`CORE`) | Rex (`REX`) | How local sessions bind |
|---|:---:|:---:|:---:|---|
| **Antigravity CLI (`agy`)** | ✅ | ✅ | ✅ | Herdr TUI integration ID; local Core/Rex bind immediately before the first turn via `presence/<uuid>.lock` / conversation handles (walking subagent `sender=` chains back to the parent conversation). SSH remote transcripts supported in Herdr TUI. |
| **Oh My Pi (`omp`)** | ✅ | ✅ | ✅ | Herdr TUI session path; local Core/Rex bind directly from open `.jsonl` / `session-owners` lock (also honors bundled `omp_core_chat.mjs` bridge and trusted Rex resume rules). SSH remote transcripts supported in Herdr TUI. |
| **Pi (`pi`)** | ✅ | ✅ | ✅ | Herdr TUI session path; local Core/Rex bind from open `~/.pi/agent/sessions/*.jsonl` handles or trusted Rex resume records. SSH remote transcripts supported in Herdr TUI. |
| **Claude Code (`claude`)** | ✅ | ✅ | ✅ | Herdr TUI session ID; local Core/Rex bind automatically via `~/.claude/sessions/<pid>.json` (optional Omni hook also supported). SSH remote transcripts supported in Herdr TUI. |
| **Codex (`codex`)** | ✅ | ✅\* | ✅\* | Herdr TUI session ID (works with or without daemon); local Core/Rex bind from open `rollout-*.jsonl` handles, optional hooks, trusted Rex resume records, or idle managed-daemon `state_5.sqlite` title / process-lifetime fallback with multi-pane safety. SSH remote transcripts supported in Herdr TUI. |
| **Kimi Code (`kimi`)** | ✅ | ✅ | ✅ | Herdr TUI `session_<uuid>` ID; local Core/Rex bind from open `~/.kimi-code/sessions` handles. SSH remote transcripts supported in Herdr TUI. |
| **OpenCode (`opencode`)** | ✅ | ✅ | ✅ | Local read-only SQLite binding against `~/.local/share/opencode/opencode.db` by session ID or verified pane process/folder matching with multi-pane safety. |
| **Cursor (`cursor` / `cursor-agent`)** | ✅ | ✅ | ✅ | Herdr TUI session ID; local Core/Rex bind against `~/.cursor/projects` transcripts with multi-pane safety. SSH remote transcripts supported in Herdr TUI. |
| **Gemini CLI (`gemini`)** | ✅ | ✅ | ✅ | Herdr TUI session ID; local Core/Rex bind against `~/.gemini/tmp` session logs with multi-pane safety. SSH remote transcripts supported in Herdr TUI. |

> **\*Note on Codex shared daemon & multi-pane safety:** newer Codex versions enable `daemon_auto_start` by default (`codex app-server --managed-daemon`), where one background process owns the rollout files for all terminals. In local Core/Rex, Omni binds idle managed-daemon panes safely via Codex's `state_5.sqlite` title / process-lifetime fallback when unambiguous; if multiple panes of the same agent share a folder and cannot be distinguished safely, Omni keeps them in Terminal until named or opened in **Herdr TUI** (or launched with `codex --disable daemon_auto_start` / the optional hook).

### Unified Multi-Runtime Inbox & Triage

- **Priority buckets:** surfaces agents in **Needs You** (blocked on approval or question), **Ready · Unseen** (finished work you haven't viewed), **Working**, and **Recent** order.
- **Runtime clarity:** every card and session header carries a `TUI`, `CORE`, or `REX` source badge so panes from different multiplexers are never confused. Filter by runtime from the **Sources** menu or by project from the **Spaces** chip strip.
- **Quick actions:** pin important panes (`★`), mark completed runs as read, search across agents, projects, hosts, and runtimes, or swipe a row to reveal **Send Esc** (confirmation-safe — swiping only reveals the button and never interrupts accidentally).

### Spaces, Tiled Pane Map & Local Launch

- **Project directory & tab navigation:** browse all workspaces by project, switch tabs inside a space, or swipe the session title to jump between panes in the current tab.
- **Interactive Pane Map:** when Herdr TUI or Rex supplies tiled pane coordinates, **Pane map** draws a clickable split-layout mini-map of the active tab; otherwise Omni falls back cleanly to a structured pane list.
- **Start local sessions remotely:** inside any local Herdr.app/Core Space or Rex project, tap **New terminal** or **Run a command…** (for `claude`, `codex`, `omp`, `agy`, shell aliases, or custom scripts) without stealing desktop window focus.

### Mobile & Tablet Ergonomics

- **Phone-first session layout:** hides the global app bar inside open sessions by default (including in the wide two-column tablet layout) while keeping Settings one tap away. On phones, terminal controls sit above a wider text composer, and the editor tracks software keyboard bounds on iOS/iPadOS.
- **Smart terminal wrapping:** in **⋯ → Terminal layout**, **Auto** wraps ordinary shells and Antigravity CLI (`agy`) panes to fit the phone width while keeping original columns for other full-screen TUIs. Switch anytime to **Phone reading** (wrap all lines) or **Original layout** (horizontal scroll). Herdr Core keeps its own one-tap layout toggle and memory. Neither mode resizes the desktop terminal.
- **Customizable Quick Keys & Multi-line Compose:** Chat view hides terminal keys to maximize reading space; switching to Terminal reveals a customizable quick-key bar (`Esc`, `Tab`, `Ctrl+C`, arrows, `Enter`, `PgUp`/`PgDn`, `Home`/`End`), slash-command drawer, and multi-line Compose drawer.
- **Weak-connection resilience & draft safety:** unchanged Chat and Terminal polls return compact `not_modified` confirmations instead of re-sending buffers; background tabs pause polling; cached views stay visible during brief disconnects; unsent reply drafts are stored per destination and never auto-resent.
- **File uploads, i18n & theming:** upload attachments to supported panes, switch language between **System**, **English**, and **简体中文**, and choose **Auto**, **Light**, **Dark**, or a validated 10-color **Custom** palette.

## Supported runtimes

Enable one or more runtimes on the relay host. Omni labels them separately so a Herdr TUI pane is
never mistaken for a Herdr.app terminal.

| Runtime | What the relay can see and do |
|---|---|
| **Herdr TUI (`TUI`)** | Local and configured SSH workspaces, tabs, panes, agent events, terminal access, supported transcripts (Claude Code, Codex, Pi, OMP, Kimi Code, Antigravity CLI, OpenCode, Cursor, and Gemini CLI), and file uploads. [`herdr-push`](https://github.com/dcolinmorgan/herdr-push) is optional. |
| **Herdr.app / herdr-core (`CORE`)** | Live `hc` terminals and agent state. With Herdr.app open, Omni can read its Spaces and tabs and create a terminal in a local Space without stealing desktop focus. Local agent screens use a read-only color snapshot when available. Structured Chat automatically follows local Claude Code, Codex, OMP, Pi, Kimi Code, Antigravity CLI, OpenCode, Cursor, and Gemini CLI panes without requiring hooks. |
| **Rex (`REX`)** | Sessions, tabs, terminal blocks and tiled pane maps. Structured Chat automatically binds local Claude Code, Codex, OMP, Pi, Kimi Code, Antigravity CLI, OpenCode, Cursor, and Gemini CLI panes from live process state without requiring hooks, and also honors live hooks, trusted Rex resume records, or the bundled OMP bridge. Omni does not start Rex or change its restore settings. |

The relay discovers `hc` and `rex` automatically. Use `OMNI_HC_BIN` or `OMNI_REX_BIN` to select a
binary, or set `OMNI_ENABLE_HC=0` or `OMNI_ENABLE_REX=0` to disable an adapter.

### Start a local session

Open a **Project** from **Spaces**. **New terminal** opens a shell; **Run a command…** opens a shell
with the command in the editor. Check it and tap **Send** to run it. This works with commands such
as `claude`, `codex`, `omp`, `agy`, and your own scripts and shell aliases. Omni uses the Core Space
folder or the directory of the focused local terminal in the selected Rex tab (the active Rex tab
when none is selected). It does not guess a directory or switch to a different host.

### Structured Chat in local Core and Rex panes

Use Terminal, live Chat, or structured Chat bubbles without installing any plugin or hook. For
local macOS/Linux panes, Omni verifies the live foreground process and inspects only that exact
process's active session index or open transcript/lock handles (Claude Code's
`~/.claude/sessions/<pid>.json`, Antigravity CLI's immediate pre-first-turn `presence/<uuid>.lock`
and conversation handles, open local session files for OMP, Pi, Codex, and Kimi Code, idle Codex
managed-daemon `state_5.sqlite` title/process-lifetime fallback, and local session stores for
OpenCode, Cursor, and Gemini CLI). When multiple panes of the same agent share a folder and cannot
be separated safely, Omni refuses to guess and asks you to name the session or open it in Herdr TUI,
and always re-verifies the live process before reading or sending.

Optional explicit hooks and bridges remain supported and take precedence when present:

**Claude Code and Codex (optional hooks):** On macOS or Linux, generate the settings for the hook
bundled in this checkout (useful if you run Codex with its shared background app-server daemon).
These commands only print JSON:

```sh
python3 relay/agent_chat.py claude --print-config
python3 relay/agent_chat.py codex --print-config
```

Merge the desired `hooks` entries into your existing settings. Append to event arrays rather than
replacing other hooks. For [Claude Code](https://code.claude.com/docs/en/hooks), use
`~/.claude/settings.json` (or `.claude/settings.local.json` for one project). For
[Codex](https://developers.openai.com/codex/hooks), use `~/.codex/hooks.json` (or `.codex/hooks.json`
in a trusted project). Use the respective config directory if you changed it. Review and trust the
Omni entries in Codex with `/hooks`. Open or resume an Agent in the same terminal as usual;
shell aliases and scripts do not need to call Omni. If the Agent has not loaded the new settings yet,
restart that Agent after finishing your turn.

The hook records only local session identity and optional transcript location, never the prompt or
the message contents. Omni checks the current process before reading or sending. A detached or shared
Codex app-server cannot reliably identify the pane; it stays in Terminal unless Rex already supplies
a valid identity. On versions with `daemon_auto_start`, you can opt out for a single launch with
`codex --disable daemon_auto_start`. Omni never changes or stops the daemon for you.

**OMP (optional bridge):** local Core and Rex panes bind OMP automatically from live process handles.
If you prefer the explicit bridge extension, launch OMP with
`omp --extension /path/to/omni-remote/relay/omp_core_chat.mjs`. Chat appears after OMP saves a
conversation, or when Rex supplies a valid [resume record](https://www.superlogical.com/rex/docs/customize/resume-rules).

Chat follows the conversation in the open pane without opening a second Agent. When the conversation
changes, Omni doesn't move an unsent draft to the new destination. Without a verifiable ID (including
other scripts and unconfigured remote hosts), Chat uses the live terminal output, not a guessed log.

## Run the relay

Install [uv](https://docs.astral.sh/uv/) and at least one supported runtime, then run:

```bash
git clone https://github.com/wuqicyber/omni-remote.git
cd omni-remote
uv run relay/herdr_relay.py
```

1. Open `http://127.0.0.1:8375/` on the relay host to check that its agents and terminals appear.
2. For a phone or tablet, use the relay address provided by your private tunnel or authenticated
   reverse proxy. Surge Ponte, Tailscale, and Cloudflare Tunnel are connection options, not
   requirements. Use [the remote access guide](REMOTE_ACCESS.md) for a stable URL and authentication.
3. Open that address on the device. To use a separate app window, choose **Share → Add to Home Screen**
   and launch from the new icon. On Apple devices, choose **Open as Web App** if offered.

The relay binds to loopback by default. Set `HERDR_RELAY_TOKEN` **before** putting it behind a
tunnel or exposing it on a network: an authorized client can read and type into terminals.
Keep the token private. See [Token Auth](#token-auth) and [SECURITY.md](SECURITY.md).

For a persistent macOS or Linux service, see [the service installer](#telegram-bot).
On Windows, the relay can also be started with `.\relay\start.ps1`.

## Other clients

Omni builds on [upstream Herdr Remote](https://github.com/dcolinmorgan/herdr-remote).
This repository also includes the native Herdi clients, a terminal dashboard, a Telegram bot,
and an optional Iris client. Client capabilities differ; the runtime table above describes the
relay with the mobile web app.

- **macOS:** the [upstream Herdi releases](https://github.com/dcolinmorgan/herdr-remote/releases/latest)
  provide the native menu-bar client. Use the Omni relay and web app for the dashboard described here.
- **Windows:** [build and run the native tray client](herdi-win/README.md) with the .NET 8 SDK.
- **Other interfaces:** [Terminal TUI](#terminal-tui), [Telegram](#telegram-bot), and [Iris Chat](#iris-chat).

## Web appearance

In **Settings → Appearance**, Auto follows the system; Light and Dark pin the existing palette.
For a different palette, expand **Customize colors**, edit or paste the prefilled JSON, and choose
**Apply custom colors**. The Custom option then becomes available alongside the original choices.
Switching back to Auto, Light or Dark keeps the saved custom palette; **Reset custom colors**
removes it and returns to Auto if Custom was selected.

A palette contains a fixed native color scheme and exactly ten semantic colors, for example:

```json
{
  "colorScheme": "light",
  "colors": {
    "bg": "#f5f5f5", "surface": "#ffffff", "border": "#e5e5e5",
    "text": "#0a0a0a", "muted": "#5d5d5d",
    "green": "#006a29", "red": "#ac0010", "blue": "#005bb5",
    "orange": "#804a00", "on-accent": "#ffffff"
  }
}
```

Use `light` or `dark` for `colorScheme`, and `#RRGGBB` for every color. Text, muted text and
status colors must have at least 4.5:1 contrast against both backgrounds; `on-accent` is the text
on the four accent-colored buttons and must also meet that ratio. Invalid palettes leave the
active appearance unchanged. CSS, remote theme URLs and terminal color tokens are not accepted.

Custom colors apply to the web interface, including Conversation History, **not** the live terminal's
ANSI/truecolor output. Preferences stay in this browser, not on the relay or in the agent's settings.
If browser storage is unavailable, changes work for the current tab and a notice explains that they
cannot be saved. Copy the palette JSON to reuse it in another browser.

<details>
<summary>Color-theme examples</summary>

| Built-in Light (unchanged) | Custom warm light example | Custom cool dark example |
|:--:|:--:|:--:|
| <img src="public/web-theme-history-light.png" alt="Synthetic conversation history using the built-in Light palette" width="220"> | <img src="public/web-theme-history-custom.png" alt="The same synthetic history using a custom warm light palette" width="220"> | <img src="public/web-theme-history-custom-dark.png" alt="The same synthetic history using a custom cool dark palette" width="220"> |

<img src="public/web-theme-settings-custom.png" alt="Mobile Settings showing the Custom palette editor with synthetic preview data" width="300">

Browser-rendered previews using synthetic English data in a 390 × 844 viewport, not original
phone screenshots. The history comparisons use identical content and layout. The palettes are
configuration examples, not built-in presets; live terminal colors are unchanged.

</details>

## Telegram Bot

For an automatically restarting relay and Telegram bot:

```bash
cd relay
./install-service.sh
```

Choose Telegram setup when prompted. Create the bot with `@BotFather` using `/newbot`, send `/start` to the bot (or `/start@your_bot` in a private group), and select the discovered chat. Telegram connects to the relay over localhost, so this setup does **not** require Cloudflare Tunnel; the Mac only needs outbound internet access to Telegram.

The installer creates user services on macOS or Linux, enables relay authentication for new installs, and stores credentials in `~/.config/herdr-remote/secrets.env` with mode `0600`. On macOS:

```bash
launchctl print "gui/$(id -u)/com.herdr-remote.relay"
launchctl print "gui/$(id -u)/com.herdr-remote.telegram"
```

Manual foreground setup remains available:

```bash
export HERDR_TG_TOKEN="your-token"
export HERDR_TG_CHAT_ID="your-chat-id"
uv run relay/herdr_telegram.py
```

| Command | Action |
|---------|--------|
| `/start` | Show the clickable agent dashboard |
| `/agents` | List all with status |
| `/read` | Read agent output |
| `/reply` | Read + respond in one flow |
| `/send` | Send text to an agent |
| `/trust` | Trust all tools for blocked agent |
| `/interrupt` | Send Ctrl+C |
| `/digest` | Today's activity summary |

The `/start`, `/read`, `/reply`, `/send`, `/interrupt`, and `/trust` pickers keep every eligible agent reachable. Normal herds appear in one list; larger herds include Previous and Next buttons. Selecting an agent opens a reply prompt containing its recent output; reply to that prompt to send text safely to the pane.

Finished and blocked notifications include **Open output & reply**. You can also reply directly to the notification to send a follow-up without returning to the agent list. Blocked notifications retain their one-tap approval controls.

## Iris Chat

Use [Iris Chat](https://irischat.org) for end-to-end encrypted agent notifications
and remote commands without signup, a phone number or email.
[Set up the optional Iris client](relay/IRIS.md).

## Conversation history

The web app's **Chat** panel reads structured local transcripts from **Claude Code**, **Codex**, **Antigravity CLI (`agy`)**, **Oh My Pi (`omp`)**, **Pi**, **Kimi Code**, **OpenCode (`opencode`)**, **Cursor (`cursor` / `cursor-agent`)**, and **Gemini CLI (`gemini`)**:

- **Claude Code:** `$CLAUDE_CONFIG_DIR/projects` (default `~/.claude/projects`), override with `HERDR_CLAUDE_ROOTS` (or `HERDR_REMOTE_CLAUDE_ROOTS` over SSH).
- **Codex:** `$CODEX_HOME/sessions` (default `~/.codex/sessions`), including dated `YYYY/MM/DD/rollout-*.jsonl` files and idle managed-daemon `state_5.sqlite` title / process-lifetime fallback with multi-pane safety; override with `HERDR_CODEX_ROOTS` (or `HERDR_REMOTE_CODEX_ROOTS` over SSH).
- **Antigravity CLI (`agy`):** `~/.gemini/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript_full.jsonl` (fallback `transcript.jsonl`), with pre-first-turn immediate binding via `presence/<uuid>.lock`; override with `HERDR_AGY_ROOTS`.
- **Oh My Pi (`omp`) & Pi (`pi`):** `~/.omp/agent/sessions` and `~/.pi/agent/sessions`, override with `HERDR_OMP_ROOTS` / `HERDR_PI_ROOTS`.
- **Kimi Code (`kimi`):** `~/.kimi-code/sessions`, override with `HERDR_KIMI_ROOTS`.
- **OpenCode (`opencode`):** `~/.local/share/opencode/opencode.db` (read-only SQLite).
- **Cursor (`cursor` / `cursor-agent`):** `~/.cursor/projects`.
- **Gemini CLI (`gemini`):** `~/.gemini/tmp`.

SSH remote transcript reads (Herdr TUI) support `claude`, `codex`, `agy`, `cursor`, `kimi`, `gemini`, `omp`, and `pi`. Set `HERDR_TRANSCRIPT=0` to disable transcript reading for every agent.

## Architecture

```
                    ┌──────────────────────────────┐
                    │  macOS Menu Bar (Herdi.app)   │ <- zero config
                    └──────────────────────────────┘

┌──────────────┐  ┌──────────────┐  ┌──────────────┐
│  Omni Web    │  │  Telegram    │  │  TUI         │
│  (phone/iPad)│  │  Bot         │  │  (terminal)  │
└──────┬───────┘  └──────┬───────┘  └──────┬───────┘
       │                  │                  │
       └───── WebSocket ──┴──────────────────┘
                   │
        ┌──────────┴──────────┐
        │   relay (:8375)     │  <- Tunnel / reverse proxy
        └───┬──────┬──────┬───┘
            │      │      │
   ┌────────┴──┐ ┌─┴────┐ └──────────────┐
   │ Herdr TUI │ │ Core │ ┌──────────┐   │
   │ + push    │ │ (hc) │ │   Rex    │   │  + read-only local
   │ local/SSH │ │ App  │ │  (rex)   │   │    transcript reader
   └───────────┘ └──────┘ └──────────┘   └─────────────────────
```

## Terminal TUI

```bash
uv run relay/herdr_tui.py
```

## Token Auth

`install-service.sh` generates and persists a relay token for new managed installs. For foreground use:

```bash
export HERDR_RELAY_TOKEN="$(openssl rand -hex 32)"
uv run relay/herdr_relay.py
```

On Windows PowerShell:

```powershell
$env:HERDR_RELAY_TOKEN = [guid]::NewGuid().ToString("N")
uv run relay/herdr_relay.py
```

## Requirements

- macOS 14+ (menu bar app)
- Windows 10 1809+ (tray app, relay/web/TUI/Telegram)
- Python 3.10+ with [uv](https://docs.astral.sh/uv/) (relay/TUI/bot)
- A runtime from [Supported runtimes](#supported-runtimes)
- Optional `cloudflared` when using Cloudflare Tunnel
- Optional [`herdr-push`](https://github.com/dcolinmorgan/herdr-push) for Herdr TUI events

## Changelog

### v0.7.0

- **Notch panel** — Dynamic Island-style agent status in the MacBook notch; see working/waiting/blocked at a glance without switching windows

### v0.6.0

- **Workspace drill-down** — agents grouped by workspace/space; blocked "Needs you" agents hoisted to top of dashboard before workspace cards
- **Prettier cards** — shadcn-style: 12px radius, subtle borders, hover lift/shadow, `active:scale(0.99)`, cwd display, chevron navigation
- **Web Push (VAPID)** — subscribe in Settings; get notified when agents block even with tab closed; auto-clears when agent unblocks
- **Structured audit log** — all write actions (respond, send_text, send_keys) logged as JSONL to `~/Library/Logs/herdr-remote/audit.log`
- **Push collapse + TTL** — offline devices get only the latest notification (Topic: `herdr-herd`, TTL: 6h), not a burst of stale alerts
- **Count pills** — workspace cards show pane/tab counts at a glance

### v0.5.0

Telegram bot (`/agents /read /send /reply /trust /interrupt`), demo bot, linux setup script.
