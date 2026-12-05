# Herdr Remote — WebSocket Protocol

> Extracted from `CLAUDE.md` for on-demand loading. Load when editing WebSocket frames, relay broadcasts, or client protocol handlers.

## WebSocket Protocol

Messages are JSON with a `type` field:

**Server → Client:** `agents` (complete state snapshot, plus the `spaces` hierarchy), `agent_update` (single-pane state merge), `blocked` (approval prompt), `pane_content` (terminal read), `sessions` (per-source herdr session lists and the active selection), `history` (transcript turns, or `unavailable` with a reason), `command_result` / `tab_created` (did the mutation land), `upload_ack` / `upload_result` (see File uploads), `error`
**Server → Client:** `agents` (complete state snapshot, plus the `spaces` hierarchy and the `panes` list), `agent_update` (single-pane state merge), `blocked` (approval prompt), `pane_content` (terminal read), `history` (transcript turns, or `unavailable` with a reason), `command_result` / `tab_created` (did the mutation land), `upload_ack` / `upload_result` (see File uploads), `error`

**Client → Server:** `respond` (send text to agent), `read_pane` (request terminal content), `send_keys` (send key sequences), `send_text` (raw text without newline), `agent_prompt` (submit free-form text via `herdr agent prompt`), `session_switch` (point one source at a herdr session; `session: null` follows herdr's default), `get_history`, `focus`, `create_tab`, `rename_tab`, `close_tab`, `rename_agent`, `push_subscribe`/`push_unsubscribe`, `upload_start` / `upload_chunk` / `upload_end` / `upload_cancel`

An `agents` entry carries, per pane: `pane_id`, `agent`, `label`, `workspace_label`, `title` (herdr's terminal title —
live activity, not a session name: a working claude sets it to what it is doing, and
`activity_title` drops the harness's own banner, which is all an idle or done pane leaves there.
The durable title comes back from `get_history`), `status`, `cwd`, `project`, `host`, `remote`,
`workspace_id`, `tab_id`, `focused` (the one pane per host herdr itself has in front),
`scrollback` + `viewport_rows` (from herdr's `scroll`), `has_session` (this pane names an agent
transcript), `order` (see below), and `last_active_at` / `last_seen_at` (epoch **milliseconds**,
because every client that will compare them is JavaScript). The session ref itself stays
server-side in `pane_session_map`. The message itself also carries `upload_max_bytes` when the
relay takes uploads, and omits it when `HERDR_UPLOADS=0`.

**`order` is the pane's index in its host's own `pane list`, and it is the only thing that says
where a pane sits on the operator's screen.** herdr answers `pane list` in the order the panes are
laid out — verified against `pane layout` on every tab of this host, the same split-tree walk, top
left first — and nothing else in the record implies it. The ids will not do: `pane swap` and
`pane move` rearrange panes, and the suffix is a creation counter in a base wider than ten, so
`w6:t1` reads pH, p15, p12 at the desk and sorts to p12, p15, pH. Splitting one `pane list` into
`agents` + `panes` also throws away the interleaving, which is how a terminal split between two
agents ends up drawn last. Per host, since a client only ever orders panes within one tab of one
machine. A relay older than this sends none, and a client must then keep the arrays as they
arrived rather than invent an order — the web app sorts missing last, stably, which is the same
thing. An `agent_update` carries no `order` (it is a merge, and the snapshot beside it has one),
and an agent a `blocked` push appends before its first snapshot has none for one poll.

The same `agents` message carries `spaces` — `{workspaces: [...], tabs: [...]}` from
`herdr workspace list` and `herdr tab list`. `pane list` gives every pane a `workspace_id` and a
`tab_id`, but only the ids; the operator's label, their numbering, which one is focused, and the
**total** pane count live in those two lists alone. Each entry is tagged with `host`/`remote`.
Refreshed every `SPACES_POLL_INTERVAL` pane polls, immediately on connect, and immediately after
any message that moves the hierarchy — two extra CLI calls per host (4ms each locally, one SSH
round trip each remotely) against something that only changes when someone creates, closes,
renames or focuses. A failed read keeps the last good hierarchy rather than blanking clients.

The same message carries **`panes`** — the panes with no agent in them, which is most of them:
30 panes on this host, 10 of which hold an agent. They are a separate array rather than `agents`
entries because six clients render that array and every one of them assumes its entries are
agents; a shell pane would show up in all of them as a card with an empty harness name. Each entry
is `pane_id`, `label`, `cwd`, `project`, `host`, `remote`, `workspace_id`, `tab_id`, `focused`,
`scrollback`, `viewport_rows`, `order` — no `status` (herdr reports `agent_status: "unknown"` for
all of them), no `title` (there is no such field on a non-agent pane) and no `has_session`. They
come out of the **same `pane list`** the poll already runs, so listing them costs nothing — which
is also why their `order` is comparable with an agent entry's: the two arrays are one list, indexed
before it was split.

Two things are true of a shell pane and not of an agent pane:

- **It has a real scrollback ring, and reading it is cheap.** Shell panes here report 0 to 9258.
  A 400-line `recent` read on one measured **10ms end to end through the relay**, against the
  multi-second harvest the same request triggers on an idle agent pane. Scrollback is worth
  offering here. It is no longer what *distinguishes* the two kinds — on herdr 0.8.2 most agent
  panes report a ring too (see the read-semantics section) — but the cost of reading it still is.
- **Writing to it is a command.** `respond` on a shell pane skips the question detector entirely —
  there is nothing to detect — and sends `pane send-text` followed by `Enter`. No harness stands
  between the text and the shell. That is why the whole feature is behind `HERDR_SHELL_PANES` and
  why the audit line is `respond_shell` rather than `respond`.

**`focus` on a shell pane is a walk, not a command.** `agent focus` climbs to the tab and
workspace holding an agent pane; there is no equivalent for a pane without one, and `pane focus`
only steps to a *neighbour* by `--direction`. So `focus_shell_pane` focuses the tab, then reads
`pane layout` (every pane's rect plus `focused_pane_id`) and steps one neighbour at a time,
re-reading after each step — herdr's notion of "the pane to the right" is its own, and a route
plotted from the first layout would land elsewhere and report success. A step that changes nothing
stops the walk instead of looping, and `PANE_WALK_LIMIT` (6) bounds it either way. Measured on a
throwaway two-pane tab: **32ms** end to end through the relay, about six CLI calls.

`walk_direction` picks its axis by **row overlap, not by comparing dx to dy**: rects are in
terminal cells, a cell is about twice as tall as it is wide, and the raw comparison calls a
side-by-side pair a vertical move on splits that look square on screen.

**`pane process-info` is fetched on request, never on a timer.** 20 shell panes here share only 12
distinct `cwd` basenames, so eight of them are indistinguishable from a sibling by directory alone
— `process-info` separates zsh from vim from the build that has been running an hour. It costs
2.5ms locally but it is **one call per pane**, which is one SSH round trip per pane, so it never
enters the poll. `read_pane` takes an optional `process: true` and answers with
`process: {name, cmdline}`; a client asks when it *opens* a pane, not on every mirror refresh.

