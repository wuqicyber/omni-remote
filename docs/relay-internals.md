# Herdr Remote — Relay Internals, Constraints & Env Vars

> Extracted from `CLAUDE.md` for on-demand loading. Load when editing `relay/`, uploads, transcripts, or client/relay boundary constraints.

## Key Environment Variables

| Variable | Purpose |
|----------|---------|
| `HERDR_RELAY_PORT` | Relay WebSocket port (default: 8375) |
| `HERDR_RELAY_TOKEN` | Optional shared secret for auth |
| `HERDR_REMOTES` | Comma-separated SSH targets to poll |
| `HERDR_SSH_CONTROL_PATH` | Override the SSH multiplexing control socket (default `<log dir>/ssh-%C`; skipped on Windows, or when the path would exceed the AF_UNIX limit) |
| `HERDR_BIN` | Path to herdr binary (default: `/opt/homebrew/bin/herdr`) |
| `HERDR_RELAY` | Relay URL used by clients (default: `ws://127.0.0.1:8375`) |
| `HERDR_SESSION` | Boot-time default herdr session; a client can override it per source at runtime via `session_switch` |
| `HERDR_SHELL_PANES` | Set to `1` to list, read and **write** the panes with no agent in them (default off — writing to one is arbitrary command execution; see SECURITY.md) |
| `HERDR_TRANSCRIPT` | Set to `0` to refuse every `get_history` with `unavailable: "disabled"` |
| `HERDR_QUESTION_PROBE` | Set to `0` to stop reading idle panes for questions herdr's own detection missed |
| `HERDR_QUESTION_PROBE_POLLS` | Poll ticks between full sweeps of the idle panes (default 5) |
| `HERDR_CLAUDE_ROOTS` | Comma-separated roots to search for claude transcripts (default `~/.claude/projects`) |
| `HERDR_CODEX_ROOTS` | Local Codex session roots (default `$CODEX_HOME/sessions`, or `~/.codex/sessions`) |
| `HERDR_REMOTE_CODEX_ROOTS` | Remote Codex roots as shell words (default `$HOME/.codex/sessions`) |
| `HERDR_PI_ROOTS` | Comma-separated roots holding pi session logs; a pane's path ref must sit inside one (default `~/.pi/agent/sessions`) |
| `HERDR_REMOTE_CLAUDE_ROOTS` | Same, as remote shell words (default `$HOME/.claude/projects`) |
| `HERDR_TRANSCRIPT_MAX_BYTES` / `HERDR_TRANSCRIPT_TAIL_BYTES` | Read only the last N bytes of a transcript past this size (default 64MB / 8MB) |
| `HERDR_TRANSCRIPT_REMOTE_TAIL_BYTES` | Bytes of a remote transcript to fetch per read (default 4MB) |
| `HERDR_UPLOADS` | Set to `0` to refuse every upload and stop advertising `upload_max_bytes` (default on, see SECURITY.md) |
| `HERDR_UPLOAD_MAX_BYTES` | Largest file a client may upload (default 20971520, 20 MiB) |
| `HERDR_UPLOAD_TTL_HOURS` | Age past which the hourly sweep deletes any upload, recorded or not (default 72) |
| `HERDI_RENDER` | Windows client only: `hardware` restores WPF's GPU path (default is software — see `herdi-win/README.md#memory`) |

Runtime session overrides (per source) are persisted to `active_sessions.json` inside `HERDR_LOG_DIR`, so they survive relay restarts.


### The relay is single-threaded; every herdr call is not

Nothing that blocks may be awaited inline. A herdr call is a subprocess — a few ms locally, but a
read past the viewport runs to seconds and an SSH call to the 15s timeout — and for its whole
duration an inline caller serves no other client, runs no poll tick and sends no broadcast. The
same applies to `send_web_push`, whose `pywebpush` POSTs are `requests` under the hood against
endpoints the relay does not control.

So the boundary is explicit at each call site: `await asyncio.to_thread(read_pane, …)`, not
`read_pane(…)`. Measured with eight clients each reading a different pane at the same instant,
against a herdr stand-in whose every read costs 0.5s: **4050ms of wall clock in a clean 506ms
staircase before, 513ms after** — the eighth client used to wait four seconds for a half-second
call. On real local reads (3ms each) the staircase is still exactly there, just cheap; it is the
SSH and scrollback-harvest paths that make it hurt.

Two tests hold the boundary, because the failure is silent — everything still works, the relay
just stops answering anyone else while it runs:

- `test_a_slow_herdr_call_does_not_stall_the_event_loop` puts a 0.3s subprocess under `_poll_once`
  and counts how many times a 5ms ticker got scheduled. Inline it is exactly 0.
- `test_no_blocking_call_is_awaited_inline_from_async_code` builds the call graph over the relay's
  own sync functions, seeds it with `subprocess.run` / `transcript.history` / `transcript_ssh`, and
  fails on any of them called straight from an `async def` — naming file, line and holder. It
  unwraps `asyncio.to_thread(fn, …)` for `fn` only, so `to_thread(f, read_pane(x))` is still caught.

`_invoke_herdr`'s SSH branch is the only shared state involved (`_remote_locks`, behind
`_remote_locks_guard`), so the worker threads need no further synchronising. `_deliver_push` works
off a snapshot of `push_subscriptions` and drops dead ones **by value**, since a `push_subscribe`
arriving mid-flight would invalidate an index computed before it.

### Pane activity: what moved, and what you have looked at

herdr's pane records carry **no timestamps at all**, so the relay derives and owns two per pane and
ships them on every `agents` entry *and* every `panes` entry:

| field | meaning |
|-------|---------|
| `last_active_at` | the last agent status transition this relay observed |
| `last_seen_at` | the last time a client opened or drove the pane through this relay |

They exist so a client can answer the one question a status alone cannot: **did this finish while I
wasn't looking?** That is a *comparison*, not a stored flag — `status == "done" && last_active_at >
last_seen_at` — which is why opening the pane clears it with no bookkeeping on either side: the read
bumps `last_seen_at` and the row leaves that section on the next snapshot.

The rules are all rules about not lying to the operator:

- **A first sighting seeds `active_at == seen_at`.** Only transitions observed *after* the relay
  first saw a pane may mark it unread, so a fresh client never opens on a wall of alerts for work
  already dealt with at the desk — the same rule the blocked-push path already follows by never
  firing on a first sighting.
- **Only a status change bumps `active_at`,** tracked against the ledger's *own* status memory rather
  than `last_statuses` (which the blocked-push logic owns and updates on its own schedule; two
  features reading one dict would be coupled by call order).
- **`SEEN_ON` is the single chokepoint** for `seen_at`, applied ahead of every handler so a new one
  cannot forget: `read_pane`, `get_history`, `respond`, `send_keys`, `send_text`, `agent_prompt`,
  `question_toggle`, `question_submit`. **`focus` is deliberately absent** — it moves herdr's own
  cursor at the desk without the client reading anything, and `seen` is about what *you* looked at
  through the relay. An unknown pane id is ignored rather than seeded, so bogus ids cannot grow the
  file.
- **Keyed by `(host, pane_id)`,** unlike the other pane maps: every herdr numbers its own panes, and
  this is the one such map written to disk, where a collision would stick.
- **Forgetting rides the existing stale sweep** in `update_pane_maps` rather than a second reconcile
  policy beside it — that sweep already decides when a caller's picture is complete enough to drop
  anything, and it covers **shell panes**, which a removal event derived from an agent status map
  never would.
- **`activity.json` in `LOG_DIR`**, written temp-file-plus-rename (a half file would parse as nothing
  and silently cost everyone's unread column), pruned at 30 days on load, and **debounced 10s**: an
  open pane's 3s mirror tick marks it seen every tick, which is free in memory and one write per tick
  forever on disk. Every field is re-validated on load, including that `True` is not a timestamp —
  it is an `int` in python and would sort a pane unread for good.
- **Both fields absent reads as "nothing known".** A relay older than this ships neither and a client
  must treat that as "no unseen section", not as "everything is unread".

### Static assets: the relay serves `web/` as a directory

`web_asset()` resolves a request path to a file under `web/` by **extension**, replacing a
hand-maintained `path -> (filename, mime)` table. The table was a standing bug rather than a list:
a file committed to `web/` is public on Cloudflare Pages immediately, but over the relay it 404s
until someone remembers two more lines in two different places — so a missing asset only ever
appeared for the people on a tunnel.

- **Cache-Control is split by extension, deliberately.** `.woff2/.png/.svg/.txt` get a year
  immutable; `.css/.js/.webmanifest` get `no-cache`, because they change under a fixed name on
  every deploy and a year of immutable would pin returning browsers to whatever they saw first.
- **`.html` is absent from the table on purpose.** `index.html` is served further up, behind
  `HERDR_RELAY_TOKEN` when one is set. Static assets are exempt from that token — a browser fetches
  the stylesheet and the scripts before it can authenticate — so putting `.html` here would turn
  that exemption into a way past the token.
- **It cannot be talked out of `web/`.** Every path segment must be a plain name (rejecting `""`,
  `.`, `..` and anything holding a separator — the server has already percent-decoded, so `%2e%2e`
  is covered), and the resolved path is re-checked to be inside `web/`, which is what stops a
  symlink pointing out of the tree. `tests/test_web_assets.py` covers both halves.

### File uploads: a file from the phone, onto the agent's machine

The web app can attach a file to a reply. The relay writes the file beside the agent and answers
with an absolute path. The web app puts that path into the reply box as ordinary text, and the
reader sends it like any other reply, so `send_text` did not change. `relay/uploads.py` holds the
naming and placement rules, and `SECURITY.md#what-the-relay-can-write` lists every limit.

- **The bytes ride the WebSocket, in acked chunks.** The relay's HTTP handler (`process_request`)
  sees headers only, so it has no request body to take a file from. A chunk holds 256 KiB of raw
  bytes, about 342 KiB as base64. The client sends the next chunk only after the `upload_ack` for
  the last one. Every frame stays under the `websockets` default of 1 MiB, and `serve()` still
  sets no `max_size`. A higher limit for uploads would also apply to every other message from
  every client.
- **A folder is one conversation, not one pane.** The relay names it `s-<16 hex>` from the SHA-256
  of the pane's `agent_session` ref, or `p-<16 hex>` from the pane id when the pane has no ref. The
  ref and the herdr session come from `pane_refs_by_host`. The sweep compares against that same
  read, so a folder name and its `uploads.json` entry always describe one `pane list`.
- **The sweep deletes only what this relay wrote, and judges each host apart.** Pane ids collide
  across hosts, so `pane_refs_by_host` is keyed by host. A `w1:p1` that closes on one machine must
  not delete the uploads of its namesake on another. The relay judges an entry only against the
  herdr session it read the pane list under. A `session_switch` therefore cannot make session B's
  panes end session A's uploads.
- **A failed read is not an empty host.** `list_panes_from_host` returns `([], [])` for both. herdr
  also prints its errors to stdout as JSON, and before `pane_list_ok` the relay parsed an
  `{"error": …}` reply as a host with no panes. The sweep now skips a host whose last read failed.
  Only the 72-hour rule (`expire_uploads`) touches folders the relay did not record, and only
  folders of the exact `s-`/`p-` 16-hex shape.
- **A remote upload does not take the host's `_remote_lock`.** It is one SSH session that pipes the
  spool file into `cat`, and ControlMaster carries it beside the poll on the one connection. Under
  the lock, a 20 MiB transfer on a slow link would stall that host's polls until it ends, and every
  read a client asks for with them. The upload script never calls herdr, so the lock has nothing
  to protect. It has its own 120s timeout (`UPLOAD_SSH_TIMEOUT`) in place of the 15s a herdr call
  gets. The sweep's delete and expire scripts move no file and run inside the poll, so they keep
  15s (`UPLOAD_SWEEP_SSH_TIMEOUT`). The expire script runs only on a remote host whose last
  `pane list` read clean.
- **The web client** (`web/js/upload.js`) shows a paperclip between `/` and the input. It shows it
  only when the `agents` message carries `upload_max_bytes`. A paste of files into the reply box
  uploads them too, and a paste of plain text behaves as before. The client sends at most 5 files
  from one pick or paste, one at a time. It puts each path at the caret, in double quotes when the
  path holds whitespace. A refusal keeps the typed text and shows the relay's reason in
  `#sendError`.
- **A real pane switch cancels the uploads of every other pane, in flight or queued.** The path
  belongs to that pane's reply, and the box serves every pane. Back cancels nothing. A file that
  lands while the reader is on the herd list waits in `uploadHeld`. When its pane opens again, the
  path goes into the box and `#sendError` shows `Attached <name>.` without the error tint. A
  refusal waits the same way. A re-entry of `openTerminal` for the same pane cancels nothing.
- **A dropped socket pauses the uploads. A relay switch cancels them.** Android puts the browser in
  the background for the file picker. The relay drops a socket that stops answering pings, so the
  picked file returns to a socket that is closed or still reconnecting. A file picked while the
  socket is not open waits in the queue. An upload cut by a drop returns to the head of the queue.

  Each one starts from its first byte when a socket to the same relay opens. The relay discards a
  half-sent upload when its connection closes. The notice in `#sendError` has no error tint, and it
  hides when the socket opens. The function `connect()` uses the relay URL to tell a reconnect from
  a switch. A switch cancels every upload and drops every held result. A pane id on the next relay
  can name a different pane.
- **The native clients did not change.** macOS, iOS, Windows, the TUI and Telegram send none of the
  new messages and ignore `upload_max_bytes`. `demo-worker` acks every chunk and answers with a
  placeholder path, so the demo shows the button.

Measured live on 2026-10-20, with herdr on macOS and Claude Code 2.1.305 on Haiku, through a test
relay beside the live one:

- **A path is enough for Claude Code to read the file.** A 12,788-byte PNG went up in one chunk. It
  landed at `~/.cache/herdr-remote/uploads/s-<16 hex>/<8 hex>-Screenshot_20261020-163500.png`, with
  the folder at 0700 and the file at 0600. The path went to the pane as plain text through
  `send_text` + `Enter`. Claude Code read the image ("Read 1 file") and quoted the text in it.
  Every `agents` message carried `upload_max_bytes: 20971520`. No other harness was tested.
- **`/clear` ends a conversation for the sweep.** It gives the pane a new `agent_session` value in
  `herdr pane list` (`235e2ff5-…` became `4a680b2e-…`). The relay deleted the old conversation's
  folder within about 5 seconds. A file uploaded before a `/clear` therefore does not survive into
  the new conversation.
- **`/exit` ends it too.** The pane drops back to a shell, and `agent` and `agent_session` both
  become null. The relay deleted the folder within about 8 seconds.

### Relay-side constraints clients must respect

- **`respond` is allowlisted.** Only the 12 values in `SAFE_RESPONSES` (`herdr_relay.py:90`) are accepted; anything else returns `response not in allowlist`. Free-form replies must use `agent_prompt` (≤10000 chars) or `send_text` (≤1000). The mac/iOS approval cards send custom text as `respond`, so their custom-reply box does not work against the relay.
- **`send_text` answers, and a refused text names its pane.** It replies `command_result
  {command: "send_text", ok: true}` or an `error` with `scope: "send_text"` when herdr did not take
  the text; `respond` refusals carry `scope: "respond"` the same way, both with `pane_id`. The web
  app clears its input on send, so these are what put the reader's text back
  (`restoreUnsentText`): a refusal used to be an error cue with the words already gone. It also
  refuses to clear the box on a socket that is not OPEN, since `send()` there drops silently.
- **Keys use herdr's `+` grammar, validated by `key_is_allowed`, and `keys` must be a non-empty array.** Bare specials (`Enter` `Escape` `Tab` `Space` `Backspace` `Up`…`F12`), single characters, and `ctrl+`/`shift+`/`alt+` chords all pass — special names case-insensitively, so `esc` and `shift+tab` are fine. `C-c` also passes: live-verified as the one tmux-style spelling herdr 0.8.0 still aliases to interrupt (`C-u`, `M-x`, `BTab` do not). `BSpace`, `Insert` and `Delete` are rejected by herdr in any spelling.
- **`PageUp`, `PageDown`, `Home` and `End` are sent as bytes, not as keys.** herdr's own validator refuses every spelling of them (re-probed on 0.8.2: `PgUp`, `pageup`, `Page_Up` and `ctrl+Home` all answer `unsupported key`), so `key_escape_sequence` turns them into the CSI bytes a terminal emits and the relay ships that through `pane send-text` instead — `pane send-text` is a byte channel and passes ESC verbatim. Modified forms are computed, not enumerated: xterm's `1 + shift(1) + alt(2) + ctrl(4)`, so `ctrl+Home` is `ESC[1;5H` and `shift+PageUp` is `ESC[5;2~`. A mixed `keys` array keeps its order — consecutive keys of one kind travel in one CLI call, so `[Escape, PageUp, PageDown, Enter]` becomes send-keys / send-text / send-keys, in that order. Clients still just send the key name.
- **`question_toggle`/`question_submit` drive a checkbox list, and `interaction` says with which
  keys.** Both have handlers (`herdr_relay.py`), both take `{pane_id, prompt_id, option?}`, and
  both are refused with `question changed; refresh and try again` when the `prompt_id` no longer
  matches the screen. Two menus reach clients in this shape:
  - `interaction: "omp_question"` — omp's own question grammar, driven by moving its cursor
    (`Down`×n, `Enter`) and submitted on its `Done selecting` row.
  - `interaction: "multi_question"` — **the numbered checkbox menu every other harness draws**
    (Claude's `AskUserQuestion` with `multiSelect`). Live-probed on claude 2.1.269 / herdr 0.9.0:
    a row's **digit** toggles its own box and leaves the menu up, and `Right` walks to a Submit
    tab that is an ordinary numbered menu (`1. Submit answers`, `2. Cancel`). Digits are
    absolute, so no cursor arithmetic is involved.

  A client needs none of that: it renders `multi_options` / `selected_options` and sends a label.
  `herdi-mac`, `herdi-ios` and `herdi-win` switch on `multi` alone and needed no change; the web
  app and the TUI check `interaction` and accept both values.

  Three things about this are load-bearing, and each was its own bug:
  - **`detect_numbered_options` cannot see a checkbox menu at all.** Every option carries a
    description line indented to *exactly* the number column — `[ ] ` shifts the label right,
    so the description lands where the digits are rather than past them — and that is neither
    the next number nor a deeper-indented continuation, so the run resets on the first
    description and never reaches the two options a menu needs. Measured against a live pane it
    returns `[]`, which is why a multi-select question reached **every** client as
    `interaction: "prompt"` with no options and nothing to tap. `detect_checkbox_options` is a
    separate detector rather than a widening of that rule, which is what keeps the single-select
    and approval menus — whose rows carry no `[ ]` — byte-identical.
  - **Every reader of the menu goes through `checkbox_rows`.** It returns the last contiguous
    run, the way `detect_numbered_options` does, and the options, the free-text row, its value
    and the focus test are all derived from that one list. Three of them used to take `max()`
    over the whole screen instead, so an agent that had printed its own numbered checklist above
    the question pointed them at a row of the *checklist*: measured on such a screen the options
    read 1..3 correctly while the free-text row read 7, typing mode was never detected, and the
    reader's text was walked six rows down a four-row menu before being sent.
  - **The `prompt_id` hashes the labels, never the markers.** A tap flips `[ ]` to `[✔]` *in
    place*; an id computed over the screen would move on every toggle and the **second** tap
    would be refused as stale, so the feature would work exactly once per question.
  - **Submit reads the review screen's number instead of assuming it.** It is the one screen
    where a wrong digit answers `Cancel` and throws the selection away. The checkbox list is
    what says the walk has not arrived yet: when the options carry no descriptions
    `detect_numbered_options` *can* read the menu, and it glues the `Submit` line beneath
    `Type something` onto that row — so looking for the word alone would press that row's digit
    and open a text field.

  **`respond` is still the wrong message for one of these.** A digit here toggles; nothing
  reaches the agent until Submit, so `options` is sent empty and a client that fell through to
  the plain-options branch would report an answer the agent never received.

  Three more, all found by a reader actually using it on a phone and all of them failures that
  looked like success:
  - **A `--source visible` read does not see a menu claude has scrolled off its own viewport.**
    New output above the question pushes it below the fold and claude draws
    `1 new message (ctrl+End)` where the footer was. Every handler then read that screen as "the
    question is gone": measured, toggling Push, Widgets and Telegram on a scrolled pane all
    returned False and changed nothing, and the same three succeeded once it was at the bottom.
    `question_screen` now sends claude's own ctrl+End — as CSI bytes, since herdr's validator
    refuses every spelling of End — and re-reads, but only when the menu is missing *and*
    `pane_scrolled_away` says why. `prompt_matches` goes through it too: a menu that merely
    scrolled away is still the same question, and answering `question changed` to it sent the
    reader back to a card that was already correct.
  - **The free-text row being TICKED is not the input having focus.** `custom_editor_active`
    reads the footer gaining `ctrl+g to edit in <editor>`, which is true of claude's single-select
    menu — where it was verified — but on a checkbox menu that footer appears the moment the row
    is ticked and stays while the cursor sits anywhere else. So one tap on `Type something` put
    every client into its text-only branch **for the rest of the question**: all four checkboxes
    and the Submit button gone, no way back, and the relay refusing every further toggle. The
    checkbox path now asks `checkbox_field_focused`, which is the cursor being on the **last**
    checkbox row — claude puts the free-text row under the real options, and reading that row's
    *label* does not work because it is empty only until the first keystroke.
  - **A refusal must be attributable.** Clients tick a button the instant it is tapped, because a
    round trip is too long to leave a control dead, and the web app's only reaction to an `error`
    was a sound cue. A refused toggle therefore left the tick standing over a pane where nothing
    had happened — and no correction was coming, because the screen had not changed and the
    poll's fingerprint was identical, so no `blocked` re-broadcast fired. The reader submitted an
    answer believing an option was in it. Refusals on this path now carry `scope`, `pane_id` and
    `option`, and **every toggle — and every refusal of either message — re-broadcasts the pane's
    real state immediately** (`rebroadcast_blocked`) rather than waiting out `POLL_INTERVAL` —
    which also updates `last_blocked_prompts`, so the poll does not re-fire the web push for it.
    A *successful* `question_submit` is the one outcome that does not: the question is over, and
    re-drawing its dock is the thing `clearDockIfAnswered` exists to undo.

  **"Type something" is four keys, not one, and every one of them was wrong to omit.** It is the
  menu's free-text row, and a client taps it like any other option — but it is a request for
  somewhere to type, not an answer. Measured, one step at a time:
  - **Its digit only ticks the box.** The cursor stayed on row 1, no input opened,
    `custom_editor_active` was False — the reader got a lit button, no text box, and a Send the
    relay then refused outright with *"free-text response requires a detected question"*.
  - **The input opens when the CURSOR reaches the row**, so `focus_menu_row` walks it there.
  - **The tick still matters**, and it has to come first: with the box left clear the row
    submitted as `[ ] and dark mode please`, and a digit pressed once the input has focus is
    typed *into* it. The cursor does not move on a digit press, so one read serves both keys.
  - **No Enter after the text.** Enter on this row toggles its checkbox:
    `[✔] Type something` → type → Enter → `[ ] and dark mode please`, the answer present and the
    option unselected. The text sits in the row until Submit takes it.
  - **Submit cannot start from inside the input** — `Right` there moves the text caret, not the
    tab, and submitting simply failed. `Down` steps off onto the menu's own `Submit` line
    (`INLINE_SUBMIT_RE`, which carries no number), and Enter there opens the same review screen
    the tab walk reaches. Verified end to end: the agent recorded *"Push, Watch, plus the
    write-in dark mode"*.

  **The dock's lifetime is the pane's status, not the message that built it.** `openTerminal`
  builds the approval dock and is only re-entered on a `blocked` message, so nothing emptied it
  when the pane stopped being blocked: pressing Submit left the option buttons standing over a
  question already answered, and so did answering at the desk or from another client. `respond`
  cleared the dock itself, which covered its own path and hid the gap for every other one.
  `clearDockIfAnswered` now runs from `render()` — every snapshot — and `submitQuestion` clears
  optimistically the way `respond` does, since the round trip is long enough to invite a second
  press. Measured: the pane leaves `blocked` **0.5s** after a submit, so the snapshot that clears
  it arrives well inside one poll.

  **Submit is drawn in typing mode too.** It was only on the options branch, so typing an answer
  took the one control that finishes the question off the screen — the reader was left holding a
  typed reply and no way to send it. The relay steps the cursor off the input itself, so it is
  the same button — and because it is, the refusal notice is drawn in both branches too
  (`questionErrorHint`). Drawing it only beside the options would have left the one control this
  paragraph adds able to fail with nothing but a sound behind it.

  **Send REPLACES the row, it does not add to it.** `pane send-text` appends — measured, "helo"
  then "XYZ" became "helo XYZ" — so a typo made on a phone could not be corrected at all: there
  is no cursor to place in that row from a client, and no way to see it except the mirror.
  Backspace does reach it (same measurement), so the row is emptied before the new text goes in
  and Send means "this is my answer". The card carries `text_value`, what is already typed, for
  two reasons: a reply box that silently overwrites something the reader cannot see is its own
  trap, and emptying the row is the one edit Send cannot express — an empty message sends
  nothing — so the web app's `Clear` sends `Backspace` × that length through plain `send_keys`.

  `deliver_checkbox_free_text` does all of it server-side, so a client only has to send the text
  — "type your answer and press Send" works from whatever state the menu happens to be in.

  **The relay decides for itself that a pane is waiting**, because herdr's own detection misses
  this at narrow widths. herdr reads `blocked` off the dialog's footer: `live_blocked_form`
  (priority 980) needs `esc to cancel` as a literal after the last horizontal rule, and claude's
  question footer — `Enter to select · ↑/↓ to navigate · Esc to cancel`, **49 cells** — wraps
  below that and splits the literal across two lines. Detection falls through to
  `live_prompt_box` (950, **idle**). Measured on one pane and one question: **103 columns →
  `blocked`, 46 columns → `idle`**. The control is claude's own trust dialog — footer 32 cells,
  no wrap — which herdr reports blocked at 46 columns.

  A pane's width is not a setting; it follows whatever terminal is attached, so **connecting to
  the host from a phone shrinks every pane to the handset's width**. The question was therefore
  least likely to be noticed in exactly the situation where a remote client is the only way to
  answer it. Hence:

  - **A live question owns the bottom of its pane; a picture of one does not.**
    `question_footer_at_bottom` is checked first and is the only thing separating the two — shape
    never was, since the same rows read identically either way. Without it a pane merely
    *displaying* a menu (an agent that printed one, a transcript read back, the session testing
    this feature) was promoted to `blocked` and served **another pane's option list**, and the
    checkbox dock then replaced the reply box, so the reader could not type to the agent whose
    pane it actually was. Reported from the phone and reproduced exactly: the live menu and the
    same menu with a composer under it both answered True.
  - `pane_awaiting_answer` matches on **whitespace-normalised** text — it is the wrap, not the
    words, that herdr's rule loses — and a checkbox menu short-circuits it, since `N. [ ] Label`
    twice over is an AskUserQuestion and nothing else.
  - `probe_idle_questions` reads as few panes as it can, because every read is a herdr call and an
    SSH round trip on a remote host: a pane whose **status just changed** (an agent that stops
    working is exactly when a question appears), one already **known** to hold a question (its
    screen is what the card renders from, so it may not go stale), and otherwise the whole set
    once every `QUESTION_PROBE_INTERVAL` ticks, for panes already waiting when the relay started.
    The poll hands the screen it read to the blocked branch rather than reading twice.
  - **The skipped statuses are named, not the allowed ones** — `working` (the agent is running)
    and `blocked` (already handled). `done` is not a curiosity: `pane list` reports **`done`** for
    the very pane this was built for, while `agent explain` says `idle` about the same pane at the
    same moment, and it is `pane list` the relay ships.
  - `send_current_snapshot` promotes from the flag the poll already set, without reading again.
    Without it a connecting client got the raw herdr status — `done` for the pane waiting on it —
    and no card until something changed, which for a question sitting still is never.
  - `HERDR_QUESTION_PROBE=0` turns it off and takes herdr's status at face value.

- **Workspace and tab ids are only unique within one host.** Every herdr numbers its own spaces
  w1, w2, … so a client that watches more than one host must send `host` alongside
  `workspace_id`/`tab_id`. `resolve_space` serves an id with no host while it is unambiguous and
  refuses it when two hosts share it, rather than mutating a tab on the wrong machine. The relay
  also refuses ids it has never listed — `create_tab` used to hand whatever the client sent
  straight to the CLI, and always to the local host.
- **`focus` says what to focus by which id it carries.** `{pane_id}` → `herdr agent focus`, which
  walks up to the tab and workspace holding it; `{tab_id}` → `tab focus`; `{workspace_id}` →
  `workspace focus`. There is no CLI for focusing an arbitrary *non-agent* pane — `pane focus`
  only steps to a neighbour by `--direction` — so a shell pane will need `tab focus` plus a walk.
- **Labels a client writes into herdr's UI are cleaned, not trusted.** `rename_tab` and
  `rename_agent` (and `create_tab`'s optional `label`) go through `clean_label`: control
  characters collapse to spaces, and an empty, over-64-char, or leading-dash label is refused
  rather than handed to a CLI that would read it as a flag. `rename_agent` calls
  `herdr agent rename`; typing `/rename x` at the pane instead just lands literal text in the
  agent's composer.
- **`read_pane` picks its own source.** `source` ∈ `visible | recent | recent-unwrapped | detection`
  (default `recent`), `lines` is clamped to 1000, `format` ∈ `text | ansi`. Optional
  `process: true` adds `process: {name, cmdline}` to the reply at the cost of one extra CLI call
  — ask on open, not on every refresh.
- **A shell pane is addressable only when `HERDR_SHELL_PANES` is on.** With it off they are not in
  `known_panes`, so every message naming one is refused as an unknown pane — that is the whole
  gate, there is no second check per message. With it on, `respond` takes free text there (it
  becomes a command), and `focus` walks instead of calling `agent focus`.
- **`get_history` reads the agent's own transcript, not the terminal.** Request:
  `{pane_id, limit?, before?, include_tools?}` — `limit` defaults to 200 and is capped at 2000,
  `before` is a turn `uuid` from an earlier response (page towards older), `include_tools` defaults
  to false. Response: `{messages, total, has_more, title, agent, file_truncated, unavailable}`,
  where each message is `{uuid, role, text, ts, truncated}` and `role` ∈
  `user | assistant | note | tool`. Turns come back oldest-first.
  - A `tool` turn carries more: `tool` (the name), `target` (the one argument worth showing —
    `command` for Bash, `file_path` for Edit/Read/Write, else the first of `TOOL_TARGET_KEYS`),
    and on a failure `error: true` plus `result` (the first line of the tool_result). `text` is
    unchanged and still the whole one-line summary, because the macOS, iOS, Windows and TUI
    clients render that string and know none of these fields.
  - **A file edit carries its diff.** `Edit`, `MultiEdit` and `Write` ship `diff` plus `added` /
    `removed` counts, and `diff_clipped` when the body is only the head of the change. Both sides
    were always in the transcript — an Edit's input holds them verbatim — they just never survived
    parsing. **The diff has no `@@` header and no line numbers**: `old_string` is a *fragment* of
    the file, so every number difflib produces counts from the fragment and would not match the
    editor the reader is about to open. A jump between hunks is a bare `...` row. The counts are
    of the whole change even when the body is clipped, so a client can say "+200, showing 40".
  - Ceilings are `DIFF_MAX_LINES` (40) and `DIFF_MAX_CHARS` (2000). Measured over the 1,840 Edit
    calls in the 25 largest transcripts here: median 10 lines / 494 chars, p90 40 lines / 1.9KB,
    max 321 lines / 14KB. A `Write`'s content is one side only — median 90 lines, up to 1,529 —
    so it is always the head of the file. A diff spends from the same `PAGE_TEXT_BUDGET` as the
    prose, which is why `include_tools: false` (the default) costs nothing.
  - The session uuid never crosses the wire. Clients send a `pane_id`; the relay resolves it
    through `pane_session_map` and validates the ref before it touches a path.
  - A page is bounded by turn count **and** by ~128K characters, whichever bites first — measured
    200-turn pages ranged from 97KB to 324KB of JSON. Whatever the budget cuts is still reachable
    through `has_more`.
  - `include_tools: false` filters tool turns out *before* pagination, so they neither show nor
    consume a slot; on the biggest session here 674 of 794 turns were tool calls.
  - An unknown `before` degrades to the newest page rather than an empty one.
  - `unavailable` ∈ `no-session | no-log | unsupported | disabled | error`; clients must render the
    reason rather than "no history for this pane". `file_truncated` means only the tail of the file
    was read (a remote host, or a file past `HERDR_TRANSCRIPT_MAX_BYTES`) — say so instead of
    implying the conversation starts there.
- **An upload is one file at a time per connection, and every step waits for an answer.** The
  client sends `upload_start {pane_id, upload_id, name, size}` and gets `upload_ack {received: 0}`.
  It then sends `upload_chunk {upload_id, seq, data}`, with `seq` counting from 0 and `data` as
  base64 of at most 256 KiB, and waits for each `upload_ack {received}`. Last comes `upload_end`,
  answered by `upload_result {ok: true, path}`. `upload_cancel` gets no reply.
  - `upload_id` must match `^[A-Za-z0-9_-]{8,64}$`. The relay keys it to the connection, so no
    client can name or cancel another client's upload.
  - Every refusal is `upload_result {ok: false, error}`, and it ends only the upload it names. The
    relay refuses a `size` over `upload_max_bytes`, a second upload while one is open, a chunk out
    of `seq` order, bytes past the declared `size`, and an `upload_end` that arrives early. An
    upload with no chunk for 60 seconds ends with `error: "upload timed out"`.
  - The gate is `known_panes`, with no second check. `upload_start` is in `SEEN_ON`, because an
    upload drives the pane.

### herdr read semantics the relay is built on (live-probed on herdr 0.8.0 / protocol 19; re-probed on 0.8.2 where a bullet says so)

- **`pane.read` is clamped at ~1000 lines, silently.** 1000, 1500 and 5000 all return the same 1000
  rows with `truncated` unchanged. There is no offset/paging parameter, so 1000 lines back from the
  bottom is the deepest any single read can reach.
- **An agent pane may or may not have scrollback, and no client may assume either way.** This
  said the opposite — every agent pane reports 0, because its TUI runs on the alternate screen —
  and it was true of herdr 0.8.0. Re-probed on **0.8.2: 9 of the 10 agent panes on this host
  report a ring** (151, 434, 594, 938, 1262, 1267, 1400, 1662, 8439) and exactly one reports 0.
  The field is still the right thing to read instead of probing; what it answers is "could a
  scrollback read return anything here", which is all `canLoadMore` wants. It is **not** a way to
  tell an agent pane from a terminal, and the web mirror's read source used to be picked off it
  believing otherwise — see the follow/held rule in the Web App section.
- **`recent` + `format: text` on an idle agent pane HARVESTS**: herdr walks the agent's own
  mouse-scroll interface, which measured 6.2s for 200 lines and 12.7s for 400 (~31ms/line), only
  works while the agent is idle, isn't deterministic, and visibly scrolls the operator's terminal up
  and back. `format: ansi` and `source: visible|detection` never harvest and return instantly.
  **Anything on a timer must therefore read `visible`** (`PROMPT_READ_SOURCE`); a scrollback read has to be user-initiated.
- **The hierarchy commands exist and are separate from `pane list`** (checked on herdr 0.8.2):
  `workspace list|create|get|focus|rename|close`, `tab list|create|get|focus|rename|close`, and
  `agent … focus|rename`. `workspace list` reports `label`, `number`, `focused`, `tab_count`,
  `pane_count`, `active_tab_id` and, for a git workspace, a `worktree` block; `tab list` reports
  `label` (the tab's number as a string until someone renames it), `number`, `focused` and
  `pane_count`. Measured on this host: 10 workspaces and 26 panes, of which 9 are agent panes —
  so `pane list` alone hides two thirds of the panes and three workspaces entirely.
- **`herdr agent history` does not exist.** `herdr agent` has
  list/get/read/send-keys/prompt/rename/focus/wait/attach/start/explain. Conversation history comes
  from the agent's own transcript (`~/.claude/projects/<mangled-cwd>/<session-uuid>.jsonl` for
  Claude), keyed by the `agent_session` ref on the pane record.

### Transcript reader (`relay/transcript.py`)

Claude, Codex, Pi and Kimi JSONL are understood; adding a harness is a locate+parse pair plus one
line in `HARNESSES`. Codex uses UUID refs to find dated or legacy flat `rollout-*.jsonl` files.
Only its canonical `response_item` messages and tool calls/results are read: `event_msg` mirrors,
reasoning, and developer/system context are dropped. Id-less items use a row hash for stable
pagination cursors across tail reads. SSH reads currently have path shapes for Claude and Codex;
other harnesses explicitly report `unsupported` remotely rather than probing Claude's tree.

Claude measurements on the 196 transcripts on this machine (327MB, largest file 33.4MB):

- **Found by uuid, not by deriving the path.** `glob(<root>/*/<uuid>.jsonl)` measured 0.7ms. The
  `cwd → directory` mangling rule is real (`/`, `.` and `_` all become `-`) but the pane's cwd is
  the *shell's*, while claude's project directory is fixed at *its* startup cwd; they drift.
- **Cost:** largest file cold 227ms (read + parse), warm 1ms — the cache holds parsed turns
  (0.25MB for that session), never the raw 33MB, and is invalidated on size (+mtime locally).
- **Rows are dropped generously.** `thinking` blocks, `attachment`/`file-history-*`/`mode` rows,
  `isMeta` envelopes, `isSidechain` subagent traffic, and any unknown `type`. A format drift in
  claude costs a few turns, not the panel.
- **Replayed rows are deduped by row uuid.** One real transcript here writes 591 of its 2602 rows
  twice (a resumed session re-appending what it loaded); without the dedupe those turns render
  twice and a turn uuid is not a usable cursor.
- **A `tool_result` folds into the `tool_use` turn it answers** instead of becoming its own turn:
  683 of one session's 724 `user` rows were tool_result traffic.
- **Remote panes are read over SSH in one round trip** (`ls`/`wc`/`tail`/`head`, no python needed on
  the far side), framed as `NOFILE` / `CACHED` / `SIZE <n>` + the file's tail. The relay offers the
  size it already has, so paging a remote pane usually moves no bytes. Remote history is therefore
  **recency-bounded** (`HERDR_TRANSCRIPT_REMOTE_TAIL_BYTES`, default 4MB) and says so through
  `file_truncated`.

## Deployment

- Web app: Cloudflare Pages (push to main deploys `web/`)
- Demo worker: `npx wrangler deploy` from `demo-worker/`
- macOS app: `herdi-mac/build.sh` produces `dist/Herdi.app`
