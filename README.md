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
- **Chat and Terminal:** default to Chat only when the relay can identify the pane's transcript.
  Use Terminal for raw output and native prompts. The web app supports configurable keys,
  multi-line replies, and approvals where the current prompt supports them.
  Chat shows **Working** when the live agent reports it; a send receipt only confirms a write
  to the terminal.
- **Weak connections:** unchanged Chat and Terminal updates send short confirmations instead of
  repeating the content. Background tabs stop requesting these reads. The last visible content
  stays on screen during a disconnect; the cache notice clears when that view syncs.
  Reply drafts are kept by destination, and Omni never automatically resends a reply.
- **Phone and tablet layout:** hide the app bar by default inside sessions, including in the wide
  two-column layout. The session header keeps a **Settings** button. The editor uses the visible
  viewport to stay above a docked software keyboard when the browser reports its bounds.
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
| **Herdr TUI (`TUI`)** | Local and configured SSH workspaces, tabs, panes, agent events, terminal access, supported transcripts, and file uploads. [`herdr-push`](https://github.com/dcolinmorgan/herdr-push) is optional. |
| **Herdr.app / herdr-core (`CORE`)** | Live `hc` terminals and reported agent state. When Herdr.app is running, the relay also reads its Spaces, tabs, and focus. Views without verified layout or transcript data fall back to a pane list or Terminal. |
| **Rex (`REX`)** | Sessions, windows, and terminal blocks on the running local Rex server, including tiled pane maps, terminal input, and tab management. Chat requires an explicit, verified session binding. The relay does not start Rex for you. |

The relay discovers `hc` and `rex` automatically. Use `OMNI_HC_BIN` or `OMNI_REX_BIN` to select a
binary, or set `OMNI_ENABLE_HC=0` or `OMNI_ENABLE_REX=0` to disable an adapter.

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
