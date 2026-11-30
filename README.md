# Omni Remote

Omni Remote is a self-hosted dashboard for coding agents and terminals. Its mobile web app brings
**Herdr TUI**, **Herdr.app / herdr-core**, and **Rex** into one Inbox without merging their sessions.
It runs in the browser and can open from the home screen on iPhone, iPad, and Android.

[Try the demo](https://herdr-demo.pages.dev) · [Screenshots](#screenshots) · [Run the relay](#run-the-relay) · [Remote access](REMOTE_ACCESS.md)

## Mobile dashboard

- **Inbox and search:** see which agents need you, pin important panes, mark completed work as read,
  and search across agents, terminals, projects, hosts, and runtimes.
- **Projects and panes:** open a project's tabs and panes, or switch within the current tab by
  swiping the session title. **Tab panes** opens a map where the runtime supplies geometry and a
  list otherwise. A left-edge swipe goes back.
- **Chat and Terminal:** switch between them in any open pane. Chat shows recorded messages and
  tool cards when available; otherwise it shows the same live terminal output with long lines
  wrapped and the reply box ready. Neither showing live output nor replying needs an agent hook.
  Switch to Terminal for its saved layout and configurable keys. Structured Chat shows **Working**
  when the live agent reports it; a send receipt only confirms a write to the terminal.
- **Weak connections:** unchanged Chat and Terminal updates send short confirmations instead of
  repeating the content. Background tabs stop requesting these reads. The last visible content
  stays on screen during a disconnect; the cache notice clears when that view syncs.
  Reply drafts are kept by destination, and Omni never automatically resends a reply.
- **Phone and tablet layout:** hide the app bar by default inside sessions, including in the wide
  two-column layout, with Settings still in the session header. On phones, terminal controls
  sit above a wider text field. In **⋯ → Terminal layout**, **Auto** wraps ordinary shells and
  Antigravity CLI panes, keeping the original columns for other agents. Choose
  **Original layout** to scroll sideways or **Phone reading** to wrap long lines. Core has a one-tap switch and remembers its
  layout separately from the other runtimes. Neither mode resizes the desktop pane.
  The editor stays above a docked software keyboard when the browser reports its bounds.
- **Language and appearance:** choose System, English, or 简体中文. Themes can follow the device or
  use a custom palette. Messages, project names, and terminal output stay in their original form.

### Screenshots

Captured from the current Omni web app with sample projects and terminal output.

**Phone Inbox**

<img src="public/omni-mobile-inbox.png" alt="Phone Inbox showing Herdr TUI, Herdr Core, and Rex agents" width="390">

**Tablet session**

The compact session keeps the project sidebar and session controls without showing the app bar.

<img src="public/omni-tablet-session.png" alt="Tablet terminal session with a project sidebar, session controls, and no global Omni app bar" width="900">

## Supported runtimes

Enable one or more runtimes on the relay host. Omni labels them separately so a Herdr TUI pane is
never mistaken for a Herdr.app terminal.

| Runtime | What the relay can see and do |
|---|---|
| **Herdr TUI (`TUI`)** | Local and configured SSH workspaces, tabs, panes, agent events, terminal access, supported transcripts (Claude Code, Codex, Pi, OMP, Kimi Code, and Antigravity CLI), and file uploads. [`herdr-push`](https://github.com/dcolinmorgan/herdr-push) is optional. |
| **Herdr.app / herdr-core (`CORE`)** | Live `hc` terminals and agent state. With Herdr.app open, Omni can read its Spaces and tabs and create a terminal in a local Space without stealing desktop focus. Local agent screens use a read-only color snapshot when available. Structured Chat automatically follows local Claude Code, Codex, OMP, Pi, Kimi Code, and Antigravity CLI panes without requiring hooks. |
| **Rex (`REX`)** | Sessions, tabs, terminal blocks and tiled pane maps. Structured Chat automatically binds local Claude Code, Codex, OMP, Pi, Kimi Code, and Antigravity CLI panes from live process state without requiring hooks, and also honors live hooks, trusted Rex resume records, or the bundled OMP bridge. Omni does not start Rex or change its restore settings. |

The relay discovers `hc` and `rex` automatically. Use `OMNI_HC_BIN` or `OMNI_REX_BIN` to select a
binary, or set `OMNI_ENABLE_HC=0` or `OMNI_ENABLE_REX=0` to disable an adapter.

### Start a local session

Open a **Project** from **Spaces**. **New terminal** opens a shell; **Start OMP** launches OMP when
it is installed on the relay host. **Run a command…** opens a shell with the command in the editor.
Check it and tap **Send** to run it. This works with commands such as `claude`, `codex`, and your own
scripts and shell aliases. Omni uses the Core Space folder or the directory of the focused local
terminal in the selected Rex tab (the active Rex tab when none is selected). It does not guess a
directory or switch to a different host. The relay looks for `omp` on its PATH and in
`~/.local/bin` and `~/.bun/bin`; set `OMNI_OMP_BIN` for a different installation.

### Structured Chat in local Core and Rex panes

Use Terminal, live Chat, or structured Chat bubbles without installing any plugin or hook. For
local macOS/Linux panes, Omni verifies the live foreground process and inspects only that exact
process's active session index or open transcript/lock handles (Claude Code's
`~/.claude/sessions/<pid>.json`, Antigravity CLI's presence lock/conversation handles, and open
local session files for OMP, Pi, Codex, and Kimi Code). It never guesses a log from the working
directory, and re-verifies the live process before reading or sending.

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

**OMP:** **Start OMP** loads the bundled bridge automatically. If launching OMP yourself, use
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

The web terminal's **History** panel reads Claude, Codex, Pi and Kimi transcripts.
Codex history is located by session UUID under `$CODEX_HOME/sessions` (default
`~/.codex/sessions`), including dated `YYYY/MM/DD/rollout-*.jsonl` files.
Set `HERDR_CODEX_ROOTS` to override the local session roots (comma-separated).
For Codex panes on an SSH host, set `HERDR_REMOTE_CODEX_ROOTS` when the remote
sessions are not under `$HOME/.codex/sessions`; the relay's local `CODEX_HOME`
is not used on the remote host. Only Claude and Codex currently support SSH
transcript reads. `HERDR_TRANSCRIPT=0` disables history for every agent.

## Architecture

```
                    ┌──────────────────────────────┐
                    │  macOS Menu Bar (Herdi.app)   │ <- zero config
                    └──────────────────────────────┘

┌──────────────┐  ┌──────────────┐  ┌──────────────┐
│  Web App     │  │  Telegram    │  │  TUI         │
│  (phone)     │  │  Bot         │  │  (terminal)  │
└──────┬───────┘  └──────┬───────┘  └──────┬───────┘
       │                  │                  │
       └───── WebSocket ──┴──────────────────┘
                   │
        ┌──────────┴──────────┐
        │   relay (:8375)     │  <- Cloudflare tunnel
        └──────────┬──────────┘
                   │
     ┌─────────────┼─────────────┐
     │ local poll  │ herdr-push  │
     │ (herdr CLI) │ (HTTP POST) │
     └──────┬──────┘──────┬──────┘
         ┌──┴──┐     ┌────┴────┐
         │herdr│     │herdr    │
         │local│     │remote   │
         └─────┘     └─────────┘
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
