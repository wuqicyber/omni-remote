// The approval options whose labels were designed to be cut at the first comma. They mirror
// TOOL_OPTIONS and SUBAGENT_OPTIONS in herdr_relay.py -- keep the two lists in step. Every other
// option (notably Claude's numbered permission menu) keeps its full label; see the render below.
const SHORT_LABEL_OPTIONS = new Set([
  'yes, single permission', 'trust, always allow', 'no (tab to edit)',
  'approve all pending', 'configure individually', 'exit (cancel subagents)',
]);

// The free-text row of a question menu. Mirrors QUESTION_FREE_TEXT_LABELS in herdr_relay.py:
// there it is kept out of the prompt_id, here out of "still selected", because choosing it is
// how you open the text box, not one of the answers you picked.
const FREE_TEXT_LABELS = new Set([
  'type something', 'type something.', 'other (type your own)',
]);

// The operator's label is still the label used when renaming a pane.
function paneName(p) { return p.label || p.pane_id; }

function sessionTaskTitle(p) {
  const title = (p.title || '').trim();
  if (title && title.toLowerCase() !== (p.agent || '').toLowerCase()) return title;
  return (p.label || '').trim() || p.pane_id;
}

function sessionStatusLabel(p) {
  const bucket = bucketOf(p);
  if (bucket === 'needs') {
    if (p.interaction === 'omp_question' || p.interaction === 'multi_question') return tr('Answer required');
    if (Array.isArray(p.options) && p.options.some(option =>
      typeof option === 'string' && SHORT_LABEL_OPTIONS.has(option.trim().toLowerCase()))) {
      return tr('Approval required');
    }
  }
  return tr(TRIAGE_META[bucket].label);
}

function shortCwd(p) { return p.cwd ? p.cwd.split('/').slice(-2).join('/') : null; }
function baseName(path) { return (path || '').split('/').filter(Boolean).pop() || ''; }

/** Tab scope: prefer a pane label, live agent title, or shell directory over an opaque id. */
function paneTitleInTab(p) {
  const dir = shortCwd(p);
  if (!p.agent && p.pane_id.startsWith('rex:block:')) {
    return {primary: dir || p.label || 'Terminal', secondary: dir ? p.label : null};
  }
  if (p.agent && !p.label && p.title) {
    return {primary: p.title, secondary: [dir, p.pane_id].filter(Boolean).join(' · ')};
  }
  return {primary: paneName(p), secondary: dir};
}

function hostHtml(p) {
  return p.host && p.host !== 'local'
    ? `<span class="pane-host" style="color:var(--orange);font-size:0.6rem">@${escapeHtml(p.host)}</span>` : '';
}

function agentCard(a, scope) {
  const bucket = bucketOf(a);
  const pulseClass = a.status === 'working' ? ' pulse' : '';
  const named = paneName(a);
  const title = sessionTaskTitle(a);
  const status = sessionStatusLabel(a);
  const source = sourceOf(a);
  const workspace = agentWorkspaceKey(a);
  const space = spaceNameByKey.get(workspace) || a.workspace_label || a.project || a.workspace_id;
  const tab = meaningfulTabLabel(tabLabelByKey.get(agentTabKey(a)), tabCountBySpace.get(workspace) || 0);
  const host = a.host && a.host !== 'local' ? '@' + a.host : '';
  const context = (scope === 'tab' ? [shortCwd(a), host] : [space, tab, host])
    .filter(Boolean).join(' · ');
  const handle = title === named ? '' : named;
  const contextHtml = context ? '<span class="card-context">' + escapeHtml(context)
    + '</span><span class="pane-sep"> · </span>' : '';
  const identityHtml = '<span class="card-identity">' + agentBadgeHtml(a, true)
    + (typeof modelBadgeHtml === 'function' ? modelBadgeHtml(a, true) : '')
    + sourceBadgeHtml({source}, true) + '</span>';
  const handleHtml = handle ? `<span class="card-handle"> · ${escapeHtml(handle)}</span>` : '';
  const accessibleLabel = [title, context, agentDisplayLabel(a), a.model, SOURCE_META[source].label, handle, status]
    .filter(Boolean).join(', ');
  const age = formatAge(a.last_active_at);
  const ageLabel = age && (age === tr('now') ? tr('Status updated just now') : tr('Status updated {age} ago', {age}));
  const ageHtml = ageLabel ? '<span class="card-age">' + escapeHtml(ageLabel) + '</span>' : '';
  const showStatus = scope === 'tab' || (bucket === 'needs' && status !== tr('Needs you'));
  const statusHtml = showStatus ? '<span class="card-status">' + escapeHtml(status) + '</span>' : '';
  const timingHtml = statusHtml || ageHtml ? '<span class="card-timing">' + statusHtml + ageHtml + '</span>' : '';
  // No handler is written into this markup. `pane_id` is the agent's, and an id carrying a quote
  // escapes any JS string it is interpolated into -- HTML-escaping it does not help, because the
  // browser decodes the attribute before it parses the handler. The id travels as data only, and
  // bindRowHandlers wires the click and the Enter/Space from the dataset.
  const fleetAttr = a._fleetUrl ? ` data-fleet-url="${escapeAttr(a._fleetUrl)}"` : '';
  return `<div class="agent${bucket === 'needs' ? ' blocked' : ''}${bucket === 'ready' ? ' ready' : ''}${a.focused ? ' focused' : ''}" role="button" tabindex="0"${!a._fleetUrl && a.pane_id === activePane ? ' aria-current="true"' : ''}${fleetAttr} aria-label="${escapeAttr(accessibleLabel)}${a.focused ? ', focused in herdr' : ''}" data-pane-id="${escapeAttr(a.pane_id)}" data-agent-name="${escapeAttr(named)}" data-bucket="${bucket}" data-source="${escapeAttr(source)}">
    <span class="dot status-${bucket}${pulseClass}" style="background:${TRIAGE_COLOR[bucket]}" aria-hidden="true"></span>
    <div class="info"><div class="project"><span class="pane-project">${escapeHtml(title)}</span></div><div class="meta">${contextHtml}${identityHtml}${handleHtml}</div></div>
    <div class="card-right">${timingHtml}<span class="card-chevron" aria-hidden="true">›</span></div>
  </div>`;
}

function shellCard(p) {
  // Same shape as an agent card so the list reads as one list, but a hollow dot rather than a fourth
  // shade of grey competing with Recent -- a terminal has no status to colour, and worstTriage says
  // the same thing by returning null for a set that holds only these.
  const named = paneName(p);
  const {primary, secondary} = paneTitleInTab(p);
  // Rex block IDs are UUIDs. Keep a short discriminator in the UI and the full ID in the action.
  const handle = p.pane_id.startsWith('rex:block:') ? `#${p.pane_id.slice(-8)}`
    : named === p.pane_id ? '' : p.pane_id;
  const meta = [secondary, handle].filter(Boolean).map(escapeHtml).join(' · ');
  const srcBadge = typeof sourceBadgeHtml === 'function' ? sourceBadgeHtml(p) : '';
  return `<div class="agent shell${p.focused ? ' focused' : ''}" role="button" tabindex="0" data-shell="1"${p.pane_id === activePane ? ' aria-current="true"' : ''}
    aria-label="${escapeAttr(named)}, terminal${p.focused ? ', focused in herdr' : ''}"
    data-pane-id="${escapeAttr(p.pane_id)}" data-agent-name="${escapeAttr(named)}" data-source="${escapeAttr(typeof sourceOf === 'function' ? sourceOf(p) : 'herdr')}">
    <span class="dot dot-hollow" aria-hidden="true"></span>
    <div class="info"><div class="project">${srcBadge}<span class="pane-project">${escapeHtml(primary)}</span>${hostHtml(p)}</div><div class="meta">${meta}</div></div>
    <div class="card-right"><span class="card-chevron" aria-hidden="true">›</span></div>
  </div>`;
}

// The row under the session header: every pane in this space, in herdr's order, grouped by tab.
//
// What replaced what, twice. It was one flat row of the OTHER panes in the workspace, tagged `Tab`
// and `Space`, each chip named `label || pane_id` -- and on the host this was measured against, 28
// of the 30 panes carry no operator label, so that row read `w6:pH  w6:pQ  w6:pR`: three chips whose
// names differ by one character, no mark for the pane you were standing in, and no way to reach a
// tab by name. That became herdr's own two levels, the tabs of the space beside the panes of the
// current tab -- which put a WIDTH FIGHT in a 370px row. Two tabs cost 135px of it and three cost
// 253px, 68%, against a pane chip that can be 178px on its own, so a multi-tab space starved the
// level the reader actually came for. Splitting the row into two scrollers to keep the tab level
// from scrolling away only moved the fight; capping the tabs at 45% only rationed it.
//
// So there is ONE list and one scroller, read left to right the way a multiplexer's own status line
// is: the panes of tab 1, then the panes of tab 2, in tab order, each group led by its tab's name.
// Every pane in the space is one tap away instead of two (a tab chip, then whatever pane it decided
// to land you on), and a pane chip gets the whole row's width when it needs it.
//
// THE TAB'S NAME IS STICKY, which is what makes one row safe. The names sit inside the flow, so at
// rest the row simply reads `Tab 1  p1 p2 | ble-dev  p3 p4`; once a group's panes scroll under the
// left edge its name stays pinned there, and the next group's name replaces it on the way past. That
// is the bug the two-scroller version existed to fix -- in one shared scroller the scroll that
// reveals the open pane drove the tab level off the left edge, and at 390px in a 3-tab space what
// was left standing there was a SIBLING tab, `ble-verify` while you were in `ble-dev`, reading as
// the breadcrumb of the tab you were in. A pinned name cannot be the wrong one: it belongs to the
// panes beside it.
//
// Colour is deliberately NOT the channel. The dot is the triage bucket (red -> orange -> green ->
// grey) and a filled chip is the selection, everywhere on this page; a third scale keyed to "which
// tab" would collide with both. The name says it, the 1px rule between groups says where one ends,
// and both cost less than a hue.
//
// The row is rebuilt from EVERY `agents` snapshot -- that is how a terminal appearing beside the
// open pane shows up without a reopen -- and a rebuild costs it its scroll position:
// `replaceChildren` empties it, its scrollWidth collapses, and the browser answers by clamping
// scrollLeft to 0. Then the auto-scroll pulled the open chip back into view from there. So a reader
// who scrolled sideways to read the name of a pane at the far end was snapped back to their own pane
// every two seconds, which reads as a row that refuses to be moved.
//
// The offset is the reader's, so it survives a rebuild they did not ask for, and the auto-scroll
// fires only when the row is NEW to this pane. `sibsAnchoredTo` is what tells that apart from a
// refresh, and it is dropped in the two places that mean "new": openTerminal's real-switch branch
// (which covers entering a session from the list, since activePane is null there) and the row
// disappearing entirely. A re-entry -- openTerminal on the pane already in front of you, which
// every `blocked` event does -- clears nothing, so a question arriving cannot drag the row back.
let sibsAnchoredTo = null;

function renderSiblings() {
  renderTermPanePicker();
  const me = paneById(activePane);
  // No workspace id means this relay reports no hierarchy at all, and every pane would look like a
  // sibling of every other one. Nothing is better than a wrong neighbourhood.
  const wsKey = me && me.workspace_id ? agentWorkspaceKey(me) : null;
  const row = document.getElementById('termSibs');
  const strip = document.getElementById('termSiblings');
  // Read BEFORE the rebuild: the strip is about to be emptied and the number goes with it. 0 while
  // the session view is still display:none, where the assignment below is a no-op and openTerminal's
  // own call is what places the row.
  const kept = strip ? strip.scrollLeft : 0;
  const drew = renderSibStrip(me, wsKey);
  if (row) row.style.display = drew ? 'flex' : 'none';
  if (!drew) { sibsAnchoredTo = null; return; }
  if (!strip) return;
  strip.scrollLeft = kept;
  anchorSibsToOpenPane();
}

/** Every pane in the space, grouped by tab. Returns whether it drew anything, which is what tells
 *  the row whether it has to exist at all.
 *
 *  Two panes is the threshold, and it is about the SPACE rather than the tab: with one pane in the
 *  space there is nothing to switch to, and the row would cost the output 33px to say so. A tab with
 *  no pane this client can name draws no group -- there is no CLI for pointing the web client at an
 *  empty tab -- which is also what keeps the row honest with HERDR_SHELL_PANES off, where it becomes
 *  the tabs that hold agents. */
function renderSibStrip(me, wsKey) {
  const strip = document.getElementById('termSiblings');
  if (!strip) return false;
  strip.replaceChildren();
  const all = panesInSpace(wsKey);
  if (all.length < 2) return false;
  const groups = groupPanesByTab(wsKey).filter(g => g.panes.length);
  // One tab is not a choice, and 6 of the 10 agent panes measured sit in a single-tab space -- they
  // would each have paid a chip, and a rule, to be told the name of the only tab there is.
  if (groups.length < 2) {
    strip.append(...all.map(p => siblingChip(p, p.pane_id === activePane)));
    return true;
  }
  const mine = me && me.tab_id ? agentTabKey(me) : null;
  for (const g of groups) strip.append(sibGroup(g, g.key === mine));
  return true;
}

// One tab's panes, behind its name. A group is a box of its own so the name can stick INSIDE it: a
// sticky element is held by its containing block, so each name is pinned only while its own panes
// are on screen and is pushed out by the next group rather than stacking up at the edge.
function sibGroup(g, current) {
  const box = document.createElement('div');
  box.className = 'sib-group';
  box.dataset.sibGroup = g.key;
  box.append(tabChip(g, g.panes, current),
             ...g.panes.map(p => siblingChip(p, p.pane_id === activePane)));
  return box;
}

// Places the row on the pane you are in, ONCE per pane. `sibsAnchoredTo` is what tells entering a
// session apart from the refresh that follows it every two seconds -- the first is allowed to move
// the row, the second is the reader's own scroll and is not. A row with no box cannot be measured,
// so it is left unanchored for the next caller that has one (openTerminal, after the view is shown).
function anchorSibsToOpenPane() {
  const row = document.getElementById('termSibs');
  if (!row || !row.clientWidth || sibsAnchoredTo === activePane) return;
  sibsAnchoredTo = activePane;
  scrollSibsToOpenPane();
}

/** Puts the pane you are in on the screen, with its tab's name if the two fit.
 *
 *  Computed rather than scrollIntoView(), which on a fixed-position ancestor also scrolls the
 *  document and takes the header with it. Two things make it more than a reveal:
 *
 *  - A stuck name is PAINTED at the left edge rather than where it sits in the row, so its rect is
 *    no use as a flow position. The group box never sticks, and that is what the arithmetic uses.
 *  - A pane placed hard against the left edge would sit UNDER the stuck name. So either the group's
 *    name fits in the flow beside it -- the common case, since a name leads its own tab's panes
 *    rather than following every tab in the space -- or the pane is placed to the right of the name's
 *    own width. */
function scrollSibsToOpenPane() {
  const strip = document.getElementById('termSiblings');
  if (!strip || !strip.clientWidth) return;
  const pane = strip.querySelector('[data-sib-id][aria-current="true"]');
  if (!pane) return;
  const group = pane.closest('.sib-group');
  const label = group && group.querySelector('.sib-tab');
  const box = strip.getBoundingClientRect(), view = strip.clientWidth;
  const at = el => el.getBoundingClientRect().left - box.left + strip.scrollLeft;
  const start = at(pane), end = start + pane.getBoundingClientRect().width;
  const lead = label ? label.getBoundingClientRect().width + 6 : 0;
  const together = group && end - at(group) <= view;
  // The window of offsets that satisfies both, and the reader's own offset is left alone inside it.
  const lo = end - view + 8;
  const hi = together ? at(group) - 8 : start - lead - 8;
  strip.scrollLeft = Math.max(0, Math.min(Math.max(strip.scrollLeft, lo), Math.max(lo, hi)));
}

/** Where a pane sits in herdr's own `pane list`, which is the order it sits in on the screen the
 *  operator is looking at -- the same split-tree walk `pane layout` returns, top-left first.
 *
 * Neither of the two things this page could compute for itself is that order. The relay splits ONE
 * `pane list` into `agents` and `panes`, so the array a pane arrives in says nothing about where it
 * is: merging them puts every agent ahead of every terminal, which misplaces the terminal sitting
 * between two agents. And sorting the ids -- what this did -- is worse, because the suffix is a
 * creation counter in a base wider than ten: measured live, `w6:t1` reads pH, p15, p12 at the desk
 * and sorted to p12, p15, pH, while `w6:tC` reads p16, p18, p17 and sorted to p16, p17, p18. Even a
 * correct creation order would not be it, since `pane swap` and `pane move` exist.
 *
 * Missing means last, and the sort is stable: a relay older than `order` sends none at all, so
 * every pane ties and both strips keep the order the relay sent. The one pane that can lack it on a
 * relay that does send it is an agent a `blocked` push appended, and the next snapshot -- two
 * seconds -- puts it back where it belongs. */
function paneOrder(p) {
  return typeof p.order === 'number' ? p.order : Number.MAX_SAFE_INTEGER;
}

// Every pane in one space, in herdr's order. By pane_id, not by array: the two lists are disjoint in
// a snapshot, but a `blocked` push can add an agent record for a pane still sitting in shellPanes,
// and that pane would draw two chips.
function panesInSpace(wsKey) {
  if (!wsKey) return [];
  const seen = new Set(), list = [];
  for (const p of [...agents, ...shellPanes]) {
    if (seen.has(p.pane_id) || agentWorkspaceKey(p) !== wsKey) continue;
    seen.add(p.pane_id);
    list.push(p);
  }
  return list.sort((a, b) => paneOrder(a) - paneOrder(b));
}

// Where a tab chip lands you: the neediest agent in it, and failing that its first terminal. Ranked
// through `bucketOf` like everything else on this page, so the tap goes to the pane that would have
// been highest in the herd list -- if something in there is blocked, that is what you meant.
function tabLandingPane(list) {
  const rank = p => (p.agent ? TRIAGE_ORDER.indexOf(bucketOf(p)) : TRIAGE_ORDER.length);
  // Ties go to whichever comes first at the desk, not to whichever id sorts first -- the same
  // question the strip's own order asks, so the tap lands on the chip a reader would have picked.
  return [...list].sort((a, b) => rank(a) - rank(b) || paneOrder(a) - paneOrder(b))[0];
}

function tabChip(row, list, current) {
  const chip = document.createElement('button');
  chip.className = 'term-sib sib-tab';
  // Absent rather than the string "undefined" for the trailing `…` group, whose panes name a tab
  // `tab list` has not caught up with -- the poll race right after a create.
  if (row.id) chip.dataset.sibTab = row.id;
  if (current) chip.setAttribute('aria-current', 'true');
  // The same dot the space and tab chips in the herd carry, from the same classifier -- so a tab
  // says what is going on inside it before you open it. Null for a tab holding only terminals,
  // which is `worstTriage` declining to invent a fifth shade for a pane that has no status.
  const bucket = worstTriage(list.filter(p => p.agent));
  const dot = document.createElement('span');
  dot.className = bucket ? 'dot' : 'dot dot-hollow';
  if (bucket) dot.style.background = TRIAGE_COLOR[bucket];
  const name = document.createElement('span');
  name.className = 'sib-name';
  name.textContent = row.name;
  chip.append(dot, name);
  chip.setAttribute('aria-label', `Tab ${row.name}, ${list.length} pane${list.length === 1 ? '' : 's'}`);
  // Tapping the tab you are already in would be a no-op switch; leave it inert rather than
  // re-entering openTerminal and closing the panels you have open.
  if (!current) chip.onclick = () => openTerminal(tabLandingPane(list).pane_id);
  return chip;
}

/** What a chip is called.
 *
 * `label || pane_id` degenerated to the pane id for 28 of the 30 panes on the measured host, so this
 * falls through Collie's order (paneDisplayName) instead: the operator's label, then what the pane
 * itself is saying it is doing, then what it is. The pane id's suffix rides along as a tag either
 * way, because a name that repeats across tabmates -- three shells in `herdr`, three claudes in one
 * tab -- still needs something that does not. `project` is never in here: the relay sets it to
 * basename(cwd), which by construction every pane in one worktree shares. */
function paneChipName(p) {
  // `title` is herdr's terminal title with the harness banner stripped (activity_title), so it is
  // there while an agent is working -- 2 of the 10 agent panes measured, both saying something real
  // -- and empty when it is idle or done. A `panes` entry has no such field at all.
  return p.label || (p.agent ? (p.title || p.agent) : (baseName(p.cwd) || 'shell'));
}

function siblingChip(p, current) {
  // A `panes` entry has no `agent` field at all; an agent entry always does. Same test the card
  // renderers use, one array apart.
  const shell = !p.agent;
  const chip = document.createElement('button');
  chip.className = 'term-sib';
  chip.dataset.sibId = p.pane_id;
  chip.dataset.sibShell = shell ? '1' : '0';
  if (current) chip.setAttribute('aria-current', 'true');
  const dot = document.createElement('span');
  dot.className = shell ? 'dot dot-hollow' : 'dot';
  // The bucket's colour, not the status's -- the same thing the card and the section header say,
  // through the same classifier, so the strip needs no legend of its own.
  if (!shell) dot.style.background = TRIAGE_COLOR[bucketOf(p)];
  const name = document.createElement('span');
  name.className = 'sib-name';
  name.textContent = paneChipName(p);
  name.title = name.textContent;   // the CSS clips it at 32vw; this is where the rest of it lives
  const tail = document.createElement('span');
  tail.className = 'sib-tag';
  tail.textContent = p.pane_id.split(':').pop();
  chip.append(dot, name, tail);
  chip.setAttribute('aria-label',
    `${shell ? 'Terminal' : 'Agent'} ${name.textContent} ${tail.textContent}${current ? ', open' : ''}`);
  if (!current) chip.onclick = () => openTerminal(p.pane_id);
  return chip;
}

// A switch is not a refresh. The read for the pane you just picked is a relay round trip away --
// milliseconds on this host, an SSH hop and up to seconds on a remote one -- and until it lands the
// mirror on screen is the output of the pane you LEFT, under the new pane's title and beside its
// filled chip. That is the reported lag: the labels moved and the content did not, with nothing
// saying it was stale. So a switch empties the mirror and says so, and the first read fills it.
function clearPaneMirror() {
  resetPaneReadWindow();
  const el = document.getElementById('termContent');
  if (!el) return;
  // A range left inside the old output would make the `pane_content` handler refuse to render the
  // new pane's first read -- selectionInside guards the mirror and cannot tell a stale range from a
  // live one -- and a caret would survive into a buffer it never pointed at. Both are anchored in
  // text that is about to stop existing, so both go. Only ever OUR text: a selection anywhere else
  // on the page is the reader's and is none of this function's business.
  const sel = window.getSelection && window.getSelection();
  if (sel && sel.rangeCount && el.contains(sel.anchorNode)) sel.removeAllRanges();
  el.__mirror = null;   // mirrorPatch reconciles against this, and it now describes another pane
  el.replaceChildren(document.createTextNode(tr('Loading…')));
  el.scrollTop = 0;
}

// The approval dock is built by openTerminal, which is only re-entered on a `blocked` message --
// so nothing emptied it when the pane stopped being blocked. Pressing Submit left the option
// buttons on screen over a question that had already been answered, and the same was true of an
// approval answered at the desk or by another client. `respond` cleared the dock itself, which
// covered its own path and hid the gap for everything else.
//
// Driven from render(), which runs on every snapshot, so the dock's lifetime is tied to the
// pane's status rather than to which message happened to arrive.
// Submit clears the dock the way respond() does: the round trip is long enough that leaving the
// buttons live invites a second press on a question already being submitted. A refusal re-broadcasts
// the pane's real state, which draws them straight back.
function submitQuestion(promptId) {
  if (!ws || !activePane) return;
  if (window.cue) cue('success');
  ws.send(JSON.stringify({type:'question_submit', pane_id:activePane, prompt_id:promptId||''}));
  document.getElementById('quickActions').replaceChildren();
  document.getElementById('actionKeys').replaceChildren();
  if (typeof positionHistoryPanel === 'function') positionHistoryPanel();
  setTimeout(refreshPane, 500);
}


// A refusal the relay attributed to this pane, while it is still recent, or null. The relay
// re-sends the pane's true state right after refusing, so by the time this renders the controls
// beside it are already correct -- this says WHY one of them sprang back.
//
// Drawn by BOTH dock branches. Submit exists in typing mode too, so a refusal there would
// otherwise be a sound and nothing else -- which is the exact failure this notice was added to
// end, reappearing on the one path that came with it.
function questionErrorHint(paneId) {
  if (!questionError || questionError.pane_id !== paneId) return null;
  if (Date.now() - questionError.at >= QUESTION_ERROR_MS) return null;
  const failed = document.createElement('div');
  failed.className = 'qa-hint qa-error';
  failed.textContent = questionError.option
    ? `\u26a0 ${questionError.option}: ${questionError.message}`
    : `\u26a0 ${questionError.message}`;
  return failed;
}


function clearDockIfAnswered() {
  if (!activePane) return;
  const a = agents.find(x => x.pane_id === activePane);
  if (a && a.status === 'blocked') return;
  const qa = document.getElementById('quickActions');
  const ak = document.getElementById('actionKeys');
  let cleared = false;
  if (qa && qa.firstChild) { qa.replaceChildren(); cleared = true; }
  if (ak && ak.firstChild) { ak.replaceChildren(); cleared = true; }
  if (cleared && typeof positionHistoryPanel === 'function') positionHistoryPanel();
  // Re-arm the one-shot keyboard focus, so the next question on this pane gets it again.
  if (textFieldFocusedFor === activePane) textFieldFocusedFor = null;
}

function renderSessionModes(pane) {
  document.getElementById('sessionModes').hidden = !pane;
  const history = paneHasConversationHistory(pane);
  if (!history && paneContentMode() === 'chat') {
    if (pane) {
      const reason = !pane.agent ? 'shell' : (pane.chat_unavailable || 'no-session');
      if (!history_.unsupportedPanel || history_.unavailable !== reason) showUnsupportedChat(reason);
    } else {
      showTerminalMode();
    }
  }
  if (typeof renderChatActivity === 'function') renderChatActivity();
}

function renderTerminalTitle(pane, paneId) {
  const name = pane?.label || (pane?.agent && pane.workspace_label) || pane?.project || paneId;
  const kind = pane?.agent || (pane && (paneProcess[paneId]?.name || paneId));
  document.getElementById('termTitle').textContent = kind ? `${name} · ${kind}` : name;
  document.getElementById('terminalView').dataset.runtime = sourceOf(pane);
  updateTermSourceBadge(pane);
  if (typeof updateTermAgentBadge === 'function') updateTermAgentBadge(pane);
  if (typeof updateTermModelBadge === 'function') updateTermModelBadge(pane);
}

function syncActiveCard() {
  for (const el of document.querySelectorAll('#agentListView .agent[data-pane-id]')) {
    if (activePane && el.dataset.paneId === activePane) el.setAttribute('aria-current', 'true');
    else el.removeAttribute('aria-current');
  }
}

function openTerminal(paneId) {
  // Re-entered on every blocked event for the pane already open, so only a real switch closes these
  // -- the history panel belongs to one conversation, and the search holds the OTHER pane's output
  // in `originalContent`. Leaving the search open across a switch (which the sibling chips made a
  // one-tap move) meant the next keystroke restored pane A's output into pane B's session.
  // The reading state goes with them, for the same reason: a re-entry is a title refresh, and
  // resetting it on one would drop a reader who had paged back to the live screen the moment
  // their agent asked a question -- the one moment they are most likely to be reading.
  const entering = activePane !== paneId;
  if (entering) {
    terminalViewPinned = false;
    navClose('history', hideHistory);
    resetHistoryDisclosures();
    hideSearch(); clearPaneMirror(); hideSendError();
    closeTermDisplay();
    closeTermPanePicker();
    showDock(null);
    if (typeof hideComposeDrawer === 'function') hideComposeDrawer();
    // The path an upload returns belongs in THIS pane's reply, and the box serves every pane. Back
    // cancels nothing, so a file still going up for this pane goes on, and one that landed while
    // the reader was away goes into the box now -- after hideSendError, so its notice stays.
    cancelUploadsExcept(paneId);
    paneLines = PANE_LINES_BASE; paneFollowing = true; userScrolledUp = false;
    // A real switch is one of the two moments the sibling row may place itself; dropping the anchor
    // here is what asks for it, and what keeps a re-entry from asking again.
    sibsAnchoredTo = null;
  }
  activePane = paneId;
  syncActiveCard();
  if (entering) {
    resetPaneSync();
    activateReplyPane(paneId);
    releaseHeldUploads(paneId);
  }
  const a = agents.find(x => x.pane_id===paneId);
  const shell = shellPane(paneId);
  renderTerminalTitle(a || shell, paneId);
  applyTerminalLayout(a || shell);
  renderSessionModes(a || shell);
  renderSiblings();
  document.getElementById('agentListView').style.display = 'none';
  if (refreshInterval) clearInterval(refreshInterval);
  setSessionViewVisible(true);
  // AFTER the view is displayed: renderSiblings ran while it was still display:none, where every
  // rect is zero, no chip can be found to be off screen, and scrollLeft cannot be written either --
  // so it deliberately left the row unanchored for this call to place. Guarded the same way, since
  // openTerminal is re-entered on every `blocked` event for the pane already in front of you and a
  // question arriving must not drag the row back under the reader's thumb.
  anchorSibsToOpenPane();
  navPush('terminal', hideTerminal);
  const qa = document.getElementById('quickActions');
  const ak = document.getElementById('actionKeys');
  qa.replaceChildren();
  ak.replaceChildren();
  if (a && a.status === 'blocked') {
    const promptText = (a.prompt || '').trim();
    if (promptText) {
      const promptEl = document.createElement('div');
      promptEl.className = 'qa-prompt';
      promptEl.setAttribute('aria-label', tr('Approval required'));
      promptEl.textContent = promptText;
      qa.appendChild(promptEl);
    }
  }
  if (a&&a.status==='blocked'&&a.text_field) {
    // A text field on the pane has focus, which the relay reports because nothing else in the
    // message says so: Claude's "Type something." turns one of the menu's own rows into an input
    // rather than opening a second screen, so the option list is still there and still parses.
    // Buttons drawn from it cannot work -- the field takes a digit as a character, and the arrow
    // keys are the only way back to the list -- so say what is wanted instead of offering taps
    // that would type their own label into the box. No focus() here: this card is rebuilt from
    // every snapshot, and pulling up the keyboard twice a second is worse than not pulling it up.
    const typed = (a.text_value || '').trim();
    const hint = document.createElement('div');
    hint.className = 'qa-hint';
    // Show what is already in the row. Sending replaces it rather than appending -- `send-text`
    // appends, so before that a typo made on a phone could not be corrected at all -- but the
    // reader still cannot see the row without scrolling the mirror, and a reply box that silently
    // overwrites something invisible is its own trap.
    hint.textContent = typed
      ? `Answer: ${typed} \u2014 type below to replace it`
      : 'Type your answer below, then Send';
    qa.appendChild(hint);
    // Tapping "Type something" is a request for somewhere to type, so give them the keyboard --
    // once, on the way in. The relay has already walked the pane's cursor onto that row, which is
    // what opens the input; before that change the tap lit a button and produced no box at all.
    if (textFieldFocusedFor !== paneId) {
      textFieldFocusedFor = paneId;
      const input = document.getElementById('termInput');
      if (input && !entering) setTimeout(() => { if (activePane === paneId) input.focus(); }, 0);
    }
    // What you had already ticked is still ticked on the pane, but choosing the free-text row
    // replaces the whole dock -- so without this the selection you spent four taps on is simply
    // gone from the screen while you type, and there is no way to check it before submitting.
    const kept = Array.isArray(a.selected_options) ? a.selected_options.filter(
      o => o && !FREE_TEXT_LABELS.has(o.toLowerCase())) : [];
    if (kept.length) {
      const chosen = document.createElement('div');
      chosen.className = 'qa-hint';
      chosen.textContent = 'Still selected: ' + kept.join(', ');
      qa.appendChild(chosen);
    }
    const refused = questionErrorHint(paneId);
    if (refused) qa.appendChild(refused);
    // The only way off the input row is an arrow key -- Escape cancels the entire question and
    // throws the selection away, which is not what "go back" means. Without a control for it a
    // reader who taps the free-text row by accident is stuck in a text box with no exit.
    // Submit belongs here too. It was only drawn on the options branch, so typing an answer took
    // the one control that finishes the question off the screen -- the reader was left holding a
    // typed reply and no way to send it. The relay steps the pane's cursor off the input on its
    // own, so this is the same button it is over there.
    const submitText = document.createElement('button');
    submitText.className = 'btn-yes';
    submitText.textContent = 'Submit';
    submitText.addEventListener('click',()=>submitQuestion(a.prompt_id));
    qa.appendChild(submitText);
    // Emptying the row is the one edit Send cannot express, since an empty message sends nothing.
    // Backspace reaches that row (measured), and the relay reports how much is in it, so this
    // needs no new message -- it is the keys the reader would press if they were at the desk.
    if (typed) {
      const clear = document.createElement('button');
      clear.className = 'btn-no';
      clear.textContent = 'Clear';
      // One Backspace per CHARACTER: [...typed], not typed.length, which counts an emoji as
      // two and would eat the character before it. The relay counts that row in code points.
      clear.addEventListener('click',()=>sendKeys(Array([...typed].length).fill('Backspace')));
      qa.appendChild(clear);
    }
    const back = document.createElement('button');
    back.className = 'btn-no';
    back.textContent = '\u2190 Back to options';
    // Down, not Up: the free-text row is the LAST of the menu's checkboxes, so Down steps off it
    // onto "Chat about this" while Up would walk back up into the options -- and Escape, the other
    // obvious candidate, cancels the whole question and discards everything already ticked.
    back.addEventListener('click',()=>sendKey('Down'));
    qa.appendChild(back);
  } else if (a&&a.status==='blocked') {
    if (textFieldFocusedFor === paneId) textFieldFocusedFor = null;
    // Two interactions carry a checkbox list: omp's own question grammar, and the numbered
    // checkbox menu every other harness draws (claude's AskUserQuestion with multiSelect). They
    // differ only in the keys the RELAY presses; the protocol shape a client sees is identical,
    // so both route here rather than one of them falling through to the plain-options branch,
    // where a tap would report an answer the agent never received.
    const multiQuestion = (a.interaction==='omp_question'||a.interaction==='multi_question')&&a.multi;
    const opts = multiQuestion
      ? (Array.isArray(a.multi_options)?a.multi_options:[])
      : (Array.isArray(a.options)?a.options:[]);
    for (const option of opts) {
      const button = document.createElement('button');
      const lower = option.toLowerCase();
      button.className = lower.includes('yes')||lower.includes('approve')?'btn-yes':lower.includes('trust')?'btn-trust':'btn-no';
      // Codex's fixed option set reads well cut at the first comma ("yes, single permission" ->
      // "yes"). Claude's numbered menu is all "Yes, and ..." variants, so the same cut collapsed
      // every option to Yes/Yes/Yes/No and the menu became unusable. Only the options the cut was
      // designed for get it; anything else keeps its full label and wraps onto its own row.
      button.textContent = SHORT_LABEL_OPTIONS.has(lower) ? option.split(',')[0] : option;
      if (button.textContent.length > 18) button.classList.add('opt-long');
      if (multiQuestion) {
        button.dataset.selected=String((a.selected_options||[]).includes(option));
        button.classList.toggle('selected',button.dataset.selected==='true');
        button.addEventListener('click',()=>{
          const selected=button.dataset.selected!=='true';
          button.dataset.selected=String(selected);
          button.classList.toggle('selected',selected);
          ws.send(JSON.stringify({type:'question_toggle',pane_id:activePane,prompt_id:a.prompt_id,option}));
        });
      } else {
        button.addEventListener('click',()=>respond(option, a.prompt_id));
      }
      qa.appendChild(button);
    }
    const refused = questionErrorHint(paneId);
    if (refused) qa.appendChild(refused);
    if (multiQuestion) {
      const submit=document.createElement('button');
      submit.className='btn-yes';
      submit.textContent='Submit';
      submit.addEventListener('click',()=>submitQuestion(a.prompt_id));
      qa.appendChild(submit);
    } else if (!multiQuestion&&opts.includes('yes, single permission')) {
      for (const [label,cls,response] of [
        ['y','key-green','yes, single permission'],
        ['a','key-blue','trust, always allow'],
        ['n','key-red','no (tab to edit)'],
      ]) {
        const button = document.createElement('button');
        button.className = cls;
        button.textContent = label;
        button.addEventListener('click',()=>respond(response, a.prompt_id));
        ak.appendChild(button);
      }
    }
  }
  if (entering && preferChatView && a?.has_session === true && !shell && ws?.readyState === WebSocket.OPEN) {
    openHistory(true);
  } else if (document.getElementById('termHistory').style.display === 'none') {
    refreshPane();
  }
  if (typeof positionHistoryPanel === 'function') positionHistoryPanel();
  lastMirrorTickAt = Date.now();
  refreshInterval = setInterval(() => mirrorTick(true), 1000);
  updateScrollFab();
}

