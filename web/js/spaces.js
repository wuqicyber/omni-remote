// ---- Naming lookups, built once per render ---------------------------------
//
// Per pane these were spaces x panes each time, and this page re-renders on every snapshot. One
// pass, then map lookups.
let spaceNameByKey = new Map();
let tabLabelByKey = new Map();
let tabCountBySpace = new Map();

function rebuildNameMaps(rows) {
  spaceNameByKey = new Map(rows.map(r => [r.key, r.name]));
  tabLabelByKey = new Map();
  tabCountBySpace = new Map();
  for (const t of spaces.tabs) {
    const wsKey = spaceKey(t.host, t.workspace_id);
    tabLabelByKey.set(spaceKey(t.host, t.tab_id), t.label || '');
    tabCountBySpace.set(wsKey, (tabCountBySpace.get(wsKey) || 0) + 1);
  }
}

/** A tab label worth putting on screen.
 *
 * herdr labels an unlabelled tab POSITIONALLY -- it returns "1", "2" -- so a naive join renders
 * `herdr-remote-dev · 1`, which reads as a bug rather than as a name. With one tab in the space
 * there is nothing to disambiguate, so the positional default is dropped. With two or more the
 * number stays: it is weak, but it is the only thing telling two panes in the same project apart,
 * and it is what the desk shows. */
function meaningfulTabLabel(label, tabCount) {
  const trimmed = (label || '').trim();
  if (!trimmed) return null;
  if (tabCount <= 1 && /^\d+$/.test(trimmed)) return null;
  return trimmed;
}

// A rebuild drops the selection the reader is holding. Both containers that carry selectable text
// are rewritten on a timer -- the mirror every 3s from `pane_content`, the herd list on every 2s
// `agents` snapshot -- and `replaceChildren`/`innerHTML` detach the very text nodes the range's
// endpoints live in, so the browser has nothing left to anchor it to and the highlight vanishes
// mid-copy. A selection could therefore not survive three seconds, which is less than it takes to
// reach the copy button on a phone.
//
// So a tick that would rewrite a container the reader is selecting inside does not run. Nothing is
// queued: the tick repeats, so what it skipped arrives on the next one once the selection is
// released. The pause explains itself -- the highlight is on screen -- and it is the only honest
// option, since there is no way to re-anchor a range to nodes that no longer exist.
function selectionInside(el) {
  if (!el) return false;
  const sel = window.getSelection && window.getSelection();
  if (!sel || !sel.rangeCount || sel.isCollapsed) return false;
  for (let i = 0; i < sel.rangeCount; i++) {
    const range = sel.getRangeAt(i);
    // The endpoints are TEXT nodes, and `Node.contains` takes any node -- comparing elements would
    // miss the common case, where both ends sit inside one text node.
    if (el.contains(range.startContainer) || el.contains(range.endContainer)) return true;
  }
  return false;
}

function render({fromRelay = false} = {}) {
  const fAgents = typeof filteredAgents === 'function' ? filteredAgents() : agents;
  const peerAgents = typeof fleetExtraAgents === 'function' ? fleetExtraAgents() : [];
  const allInboxAgents = peerAgents.length ? [...fAgents, ...peerAgents] : fAgents;
  const fShells = typeof filteredShellPanes === 'function' ? filteredShellPanes() : shellPanes;
  const countAgents = (!activeWorkspace && activeNavMode === 'inbox') ? allInboxAgents : fAgents;
  document.getElementById('agentCount').textContent = countAgents.length
    ? tr(countAgents.length === 1 ? '{count} session' : '{count} sessions', {count: countAgents.length})
    : fShells.length ? tr(fShells.length === 1 ? '{count} terminal' : '{count} terminals', {count: fShells.length}) : '';
  const rows = workspaceRows();
  const visiblePanes = [...fAgents, ...fShells];
  const projects = spaceDirectoryRows(rows, visiblePanes);
  renderOmniBar(rows, projects.length, allInboxAgents);
  if (typeof renderFleetHostBar === 'function') renderFleetHostBar();
  rebuildNameMaps(rows);
  // A terminal that appears or goes away beside the open pane changes the strips, and this is every
  // path a snapshot arrives by. Cheap: two arrays already in hand, at most eight chips. After the
  // name maps, not before, because the tabs row is named out of the same hierarchy they are.
  renderSiblings();
  clearDockIfAnswered();
  renderChatActivity();
  renderPaneSearch();
  const occupied = new Set(visiblePanes.map(agentWorkspaceKey).filter(k => !k.endsWith('|')));
  const list = document.getElementById('agents');
  // Checked here rather than at the top of render(), so the name maps and the sibling strips still
  // track the truth while the list itself holds still.
  if (selectionInside(list)) return;
  if (fromRelay && !activeWorkspace && activeNavMode === 'inbox' && inboxInteractionActive()) {
    inboxRenderPending = true;
    return;
  }
  inboxRenderPending = false;
  const focusedAction = document.activeElement?.dataset.inboxAction;
  const focusedRow = focusedAction && document.activeElement.closest('[data-inbox-row]')?.dataset.inboxRow;
  const strips = chipStripScroll(list);
  if (activeWorkspace) {
    list.innerHTML = renderSpaceView();
  } else if (activeNavMode === 'spaces') {
    list.innerHTML = renderSpacesDirectory(projects);
  } else {
    list.innerHTML = renderHerd(rows, occupied);
  }
  restoreChipStripScroll(list, strips);
  bindRowHandlers();
  if (focusedRow) {
    const row = list.querySelector(`[data-inbox-row="${CSS.escape(focusedRow)}"]`);
    if (row) (row.querySelector(`[data-inbox-action="${focusedAction}"]`) || row.querySelector('.inbox-more'))?.focus({preventScroll: true});
  }
}

// A rebuild is not a gesture, and this list rebuilds on every `agents` snapshot -- every two
// seconds, forever. The chip strips scroll SIDEWAYS (ten spaces do not fit across a phone), and
// `innerHTML` throws away the very elements that hold the offset, so a reader who had scrolled the
// Spaces row to reach the space at the far end watched it snap back to the beginning mid-reach.
// That is the reported bug, and it is the same one the sibling row has (see renderSiblings): the
// offset is the reader's, so it survives a rebuild it did not ask for.
//
// Keyed by WHAT the strip is (`data-strip`), not its position. Inbox shows a space strip;
// a project shows a tab strip. Neither forgets its offset on a refresh of that same view.
function chipStripScroll(list) {
  const kept = new Map();
  for (const strip of list.querySelectorAll('.chip-strip')) {
    if (strip.scrollLeft) kept.set(strip.dataset.strip, strip.scrollLeft);
  }
  return kept;
}

function restoreChipStripScroll(list, kept) {
  if (!kept.size) return;
  for (const strip of list.querySelectorAll('.chip-strip')) {
    const x = kept.get(strip.dataset.strip);
    // Assigned, not clamped by hand: a strip that lost chips since the last snapshot is put at its
    // own new end by the browser rather than left pointing past it.
    if (x) strip.scrollLeft = x;
  }
}

// The herd, in the one order the app agrees on. AGENTS only: two thirds of the panes on a real host
// are bare shells with no status at all, and triaging them would bury ten agents under twenty rows
// that can never be anything but Recent. They are reached through the space view, which groups by
// tab, and through the sibling strip inside a session.
function renderHerd(rows, occupied) {
  const fAgents = typeof filteredAgents === 'function' ? filteredAgents() : agents;
  const peerAgents = typeof fleetExtraAgents === 'function' ? fleetExtraAgents() : [];
  const herdAgents = peerAgents.length ? [...fAgents, ...peerAgents] : fAgents;
  const fShells = typeof filteredShellPanes === 'function' ? filteredShellPanes() : shellPanes;
  let html = occupied.size > 1 ? spaceStrip(rows) : '';
  const sections = triage(herdAgents, recentDir);
  for (const s of sections) {
    if (!s.panes.length) continue;
    html += `<section class="inbox-section" aria-label="${escapeAttr(tr(s.label))}">${sectionHeader(s)}`;
    if (s.key !== 'recent' || recentOpen) {
      html += `<div class="inbox-group">${inboxGroupRows(s.panes)}</div>`;
    }
    html += '</section>';
  }
  if (!herdAgents.length) {
    html += fShells.length
      ? `<div class="empty">${tr('No agents running.')} ${tr(fShells.length === 1 ? '{count} terminal' : '{count} terminals', {count: fShells.length})} — <button type="button" class="empty-cta" onclick="setNavMode('spaces')">${tr('open Spaces →')}</button></div>`
      // Nothing at all is the case that has a REASON worth printing -- mid-switch, or pointed at
      // a session that is not running -- so it goes through emptyStateHtml rather than repeating
      // its default here.
      : activeWorkspaceFilter || activeSource !== 'all'
        ? `<div class="empty">${tr('No sessions match these filters.')}</div>`
        : spaces.workspaces.length ? `<div class="empty">${tr('No agents running.')}</div>` : emptyStateHtml();
  }
  return html;
}

function sectionHeader(s) {
  const tint = s.accent ? ` style="color:${TRIAGE_COLOR[s.key]}"` : '';
  let controls = '';
  if (s.collapsible) {
    // Direction reaches Recent and nothing else: an attention section is ordered by urgency, and
    // urgency does not invert.
    controls =
      `<button class="sec-btn" onclick="flipRecentDir()" aria-label="${tr(recentDir === 'newest' ? 'Sort oldest first' : 'Sort newest first')}">`
      + `${recentDir === 'newest' ? '↓' : '↑'}</button>`
      + `<button class="sec-btn" onclick="toggleRecentOpen()" aria-expanded="${recentOpen}"`
      + ` aria-label="${tr(recentOpen ? 'Collapse {section}' : 'Expand {section}', {section: tr(s.label)})}">${recentOpen ? '⌃' : '⌄'}</button>`;
  }
  return `<div class="section-header"${tint}><span class="dot" style="background:${TRIAGE_COLOR[s.key]}"></span>`
    + `<span class="sec-label">${escapeHtml(tr(s.label))}</span> <span class="sec-count">(${s.panes.length})</span>${controls}</div>`;
}

// One space's panes, grouped by tab -- agents AND bare shells, which is the only view that shows
// both together and the only one where "what is in this tab" is the question being asked.
function renderSpaceView() {
  const name = spaceNameByKey.get(activeWorkspace) || splitKey(activeWorkspace).id;
  const place = spaces.workspaces.find(w => spaceKey(w.host, w.workspace_id) === activeWorkspace);
  let html = `<nav class="space-location" aria-label="${tr('Project location')}">`
    + `<button type="button" onclick="setNavMode('spaces')"><span aria-hidden="true">‹</span> ${tr('Spaces')}</button>`
    + `<span class="space-location-title" aria-current="page">${sourceBadgeHtml(place)}${escapeHtml(name)}</span></nav>`
    + tabStrip(place) + renderTabLaunch(place);
  const groups = groupPanesByTab(activeWorkspace);
  const shown = activeTab ? groups.filter(g => g.key === activeTab) : groups;
  if (!activeTab && !groups.some(g => g.panes.length)) {
    const hiddenPanes = Number(place?.pane_count) > 0;
    return html + `<div class="empty">${tr('No sessions or terminals to display in this space.')}`
      + (hiddenPanes ? ` <span>${tr('The relay is not listing the panes in this space.')}</span>` : '') + '</div>';
  }
  for (const g of shown) {
    if (!activeTab) html += tabHeading(g);
    html += renderTabMap(g);
    html += g.panes.length
      ? g.panes.map(p => p.agent ? agentCard(p, 'tab') : shellCard(p)).join('')
      // A freshly created tab holds one shell the relay may not have listed yet, and an empty tab is
      // a real thing to see rather than an absence to hide.
      : `<div class="empty-tab">${tr('(empty tab)')}</div>`;
  }
  if (!shown.length) {
    html += `<div class="empty">${tr(activeTab ? 'This tab has no panes.' : 'This space has no panes.')}</div>`;
  }
  return html;
}

function tabHeading(g) {
  const dot = worstTriage(g.panes.filter(p => p.agent));
  return `<div class="tab-heading">`
    + (dot ? `<span class="dot" style="background:${TRIAGE_COLOR[dot]}"></span>` : '')
    + `${escapeHtml(g.name)} <span class="sec-count">(${g.panes.length})</span></div>`;
}

// Rex includes its tiled geometry. TUI is queried only when a map is opened.
let tabMapSelection = null;
let termPaneSelection = null;
let tabMapRequest = 0;

function requestedTabMap(tab, pane) {
  const selection = {key: agentTabKey(pane), request: ++tabMapRequest, rects: []};
  if (tab?.pane_map && !tab.pane_rects?.length && ws?.readyState === WebSocket.OPEN
      && relayConnection !== 'syncing') {
    selection.rects = null;
    ws.send(JSON.stringify({type: 'get_pane_layout', pane_id: pane.pane_id, host: pane.host || 'local',
      tab_id: tab.tab_id, request_id: selection.request}));
    setTimeout(() => {
      if (selection.rects === null) finishTabMap(selection.request, []);
    }, 16_000);
  }
  return selection;
}

function toggleTabMap(key) {
  if (tabMapSelection?.key === key) {
    tabMapSelection = null;
  } else {
    const tab = spaces.tabs.find(t => spaceKey(t.host, t.tab_id) === key);
    const pane = panesInSpace(activeWorkspace).find(p => agentTabKey(p) === key);
    if (!tab || !pane) return;
    tabMapSelection = requestedTabMap(tab, pane);
  }
  render();
}

function finishTabMap(request, rects) {
  if (termPaneSelection?.request === request) {
    termPaneSelection.rects = rects;
    renderTermPanePicker();
  } else if (tabMapSelection?.request === request) {
    tabMapSelection.rects = rects;
    render();
  }
}

function receiveTabMap(msg) {
  if (typeof msg.request_id === 'number') {
    finishTabMap(msg.request_id, Array.isArray(msg.pane_rects) ? msg.pane_rects : []);
  }
}

function renderTabMap(group) {
  if (group.panes.length < 2) return '';
  const tab = spaces.tabs.find(t => spaceKey(t.host, t.tab_id) === group.key);
  if (!tab?.pane_map && !tab?.pane_rects?.length) return '';
  const open = tabMapSelection?.key === group.key;
  const toggle = `<div class="tab-map-control"><button type="button" class="tab-map-toggle" data-tab-map="${escapeAttr(group.key)}" aria-expanded="${open}">${tr(open ? 'Hide pane map' : 'Pane map')}</button></div>`;
  if (!open) return toggle;
  const rects = tab.pane_rects?.length ? tab.pane_rects : tabMapSelection.rects;
  if (rects === null) return toggle + paneMapStatus('Loading pane layout…');
  return toggle + (renderPaneGeometry(group.panes, rects, group.name).html
    || paneMapStatus('Layout unavailable. Use the pane list.'));
}

function paneMapStatus(message) {
  return `<div class="pane-map-status" role="status">${tr(message)}</div>`;
}

function renderPaneGeometry(group, rects, name, current) {
  const panes = new Map(group.map(p => [p.pane_id, p]));
  const buttons = [];
  for (const entry of rects) {
    const pane = panes.get(entry?.pane_id);
    const rect = entry?.rect;
    if (!pane || !Array.isArray(rect) || rect.length !== 4 || !rect.every(n => Number.isFinite(n) && n >= 0)) continue;
    const [x, y, width, height] = rect;
    if (!width || !height || x + width > 1.000001 || y + height > 1.000001) continue;
    panes.delete(entry.pane_id);
    const label = paneTitleInTab(pane).primary;
    const state = pane.agent ? bucketOf(pane) : null;
    const color = state ? `--pane-state:${TRIAGE_COLOR[state]};` : '';
    buttons.push(`<button type="button" class="pane-map-item"${state ? ` data-status="${state}"` : ''}`
      + (pane.pane_id === current ? ' aria-current="true"' : '')
      + ` style="${color}left:${x * 100}%;top:${y * 100}%;width:${width * 100}%;height:${height * 100}%"`
      + ` data-map-pane="${escapeAttr(pane.pane_id)}" aria-label="${escapeAttr(paneName(pane))}" title="${escapeAttr(label)}">${escapeHtml(label)}</button>`);
  }
  if (buttons.length < 2) return {html: '', unmapped: group};
  return {html: `<div class="pane-map" role="group" aria-label="${escapeAttr(tr('Pane layout: {tab}', {tab: name}))}">${buttons.join('')}</div>`,
          unmapped: [...panes.values()]};
}

function tabPanes(pane) {
  if (!pane?.workspace_id || !pane.tab_id) return [];
  return panesInSpace(agentWorkspaceKey(pane)).filter(p => p.tab_id === pane.tab_id);
}

function closeTermPanePicker() {
  document.getElementById('termPanePicker').open = false;
  termPaneSelection = null;
  const box = document.getElementById('termPaneChoices');
  if (box.paneMarkup) {
    box.replaceChildren();
    box.paneMarkup = '';
  }
}

function renderTermPanePicker() {
  const picker = document.getElementById('termPanePicker');
  const me = paneById(activePane);
  const panes = tabPanes(me);
  picker.hidden = panes.length < 2;
  if (!picker.open) return;
  if (picker.hidden || termPaneSelection?.key !== agentTabKey(me)) { closeTermPanePicker(); return; }
  const tab = spaces.tabs.find(t => spaceKey(t.host, t.tab_id) === termPaneSelection.key);
  const rects = tab?.pane_rects?.length ? tab.pane_rects : termPaneSelection.rects;
  const {html, unmapped} = renderPaneGeometry(panes, rects || [], tab?.label || tr('Tab panes'), activePane);
  const content = (rects === null ? paneMapStatus('Loading pane layout…') : '') + html
    + unmapped.map(p => `<button type="button" class="term-pane-choice" data-map-pane="${escapeAttr(p.pane_id)}"`
      + (p.pane_id === activePane ? ' aria-current="true"' : '')
      + `>${escapeHtml(paneChipName(p))} · ${escapeHtml(p.pane_id.split(':').pop().slice(-8))}</button>`).join('');
  const box = document.getElementById('termPaneChoices');
  if (box.paneMarkup === content) return;
  const focused = box.contains(document.activeElement) ? document.activeElement.dataset.mapPane : null;
  box.innerHTML = box.paneMarkup = content;
  if (focused) box.querySelector(`[data-map-pane="${CSS.escape(focused)}"]`)?.focus({preventScroll: true});
}

function openTabPane(pane) {
  if (!pane || pane.pane_id === activePane) return false;
  if ([...agents, ...shellPanes].some(p => p.pane_id === pane.pane_id
      && (p.host || 'local') !== (pane.host || 'local'))) {
    showOmniToast(tr('Several hosts use this pane ID.'));
    return false;
  }
  openTerminal(pane.pane_id);
  return true;
}

function initTermPanePicker() {
  const picker = document.getElementById('termPanePicker');
  picker.querySelector('summary').addEventListener('click', e => {
    e.preventDefault();
    if (picker.open) { closeTermPanePicker(); return; }
    const me = paneById(activePane);
    if (tabPanes(me).length < 2) return;
    closeTermDisplay();
    const tab = spaces.tabs.find(t => spaceKey(t.host, t.tab_id) === agentTabKey(me));
    termPaneSelection = requestedTabMap(tab, me);
    picker.open = true;
    renderTermPanePicker();
  });
  picker.addEventListener('toggle', () => {
    if (!picker.open) closeTermPanePicker();
  });
  picker.addEventListener('click', e => {
    const id = e.target.closest('[data-map-pane]')?.dataset.mapPane;
    if (!id) return;
    if (id === activePane) { closeTermPanePicker(); return; }
    const pane = tabPanes(paneById(activePane)).find(p => p.pane_id === id);
    if (openTabPane(pane)) picker.querySelector('summary').focus({preventScroll: true});
  });
}

/** A workspace's panes by tab, in tab order, including empty tabs. Panes whose tab is not in the
 *  tab list yet -- a brief poll race after a create -- fall into a trailing group so they are never
 *  lost -- the list is the panes, and the hierarchy only names and orders them.
 *
 *  Through panesInSpace, so this view and the session strip put two panes of one tab in the same
 *  order: herdr's own. Merging the two arrays here, which is what this did, put every agent ahead of
 *  every terminal -- so a terminal split between two agents was drawn last, in a view whose whole
 *  claim is that it shows what is in a tab. */
function groupPanesByTab(workspaceKey) {
  const panes = panesInSpace(workspaceKey);
  const tabs = tabRows(workspaceKey);
  const groups = tabs.map(t => ({
    // `id` is the bare tab id the relay wants, `key` the host-qualified one this page compares on.
    // The session strip needs both: it marks the group holding the open pane by key and puts the id
    // on the chip.
    key: t.key, id: t.id, name: t.name, focused: t.focused,
    panes: panes.filter(p => agentTabKey(p) === t.key),
  }));
  const known = new Set(tabs.map(t => t.key));
  const orphans = panes.filter(p => !known.has(agentTabKey(p)));
  if (orphans.length) {
    groups.push({key: `${workspaceKey}|other`, id: '', name: '…', panes: orphans});
  }
  return groups;
}

function spaceStrip(rows) {
  const fAgents = typeof filteredAgents === 'function' ? filteredAgents() : agents;
  const fShells = typeof filteredShellPanes === 'function' ? filteredShellPanes() : shellPanes;
  const heldBySpace = new Map();
  for (const pane of [...fAgents, ...fShells]) {
    const key = agentWorkspaceKey(pane);
    if (!heldBySpace.has(key)) heldBySpace.set(key, []);
    heldBySpace.get(key).push(pane);
  }
  // Spaces with no listed panes are still reachable in the Spaces directory.
  const visibleRows = rows.filter(w => heldBySpace.has(w.key) || w.key === activeWorkspace);
  let html = `<div class="chip-strip" data-strip="spaces"><span class="chip-label">${tr('Spaces')}</span>`;
  html += `<button class="chip${activeWorkspace === null ? ' active' : ''}" onclick="backToWorkspaces()">${tr('All')}</button>`;
  for (const w of visibleRows) {
    const held = heldBySpace.get(w.key) || [];
    const wsObj = spaces.workspaces.find(s => spaceKey(s.host, s.workspace_id) === w.key);
    // One dot from the one classifier, so this chip and the row it stands for cannot disagree. No
    // dot at all when the space holds no agent -- see worstTriage.
    const bucket = worstTriage(held.filter(p => p.agent));
    // herdr's own count, shown whenever it exceeds what this client can serve: with
    // HERDR_SHELL_PANES off, a space of five panes drew one card and said nothing about the other four.
    const hint = w.paneCount > held.length ? ` (${w.paneCount})` : '';
    const badge = typeof sourceBadgeHtml === 'function' ? sourceBadgeHtml(wsObj || held[0], true) : '';
    html += `<button class="chip${activeWorkspace === w.key ? ' active' : ''}${w.focused ? ' focused' : ''}"
      data-ws-key="${escapeAttr(w.key)}" data-ws-name="${escapeAttr(w.name)}"
      title="${escapeAttr(w.focused ? w.name + ' — herdr is here' : w.name)}">`
      + (bucket ? `<span class="dot chip-dot" style="background:${TRIAGE_COLOR[bucket]}"></span>` : '')
      + `${badge}${escapeHtml(w.name)}${hint}</button>`;
  }
  return html + `</div>`;
}

function tabStrip(space) {
  const wsTabs = tabRows(activeWorkspace);
  let html = `<div class="chip-strip" data-strip="tabs"><span class="chip-label">${tr('Tabs')}</span>`;
  if (wsTabs.length > 1) {
    html += `<button class="chip${!activeTab ? ' active' : ''}" onclick="selectTab(null)">${tr('All')}</button>`;
  }
  for (const t of wsTabs) {
    const bucket = worstTriage(agents.filter(a => agentTabKey(a) === t.key));
    html += `<button class="chip${activeTab === t.key ? ' active' : ''}${t.focused ? ' focused' : ''}"
      data-tab-key="${escapeAttr(t.key)}" data-tab-name="${escapeAttr(t.name)}"
      title="${escapeAttr(t.focused ? t.name + ' — herdr is here' : t.name)}">`
      + (bucket ? `<span class="dot chip-dot" style="background:${TRIAGE_COLOR[bucket]}"></span>` : '')
      + `${escapeHtml(t.name)}</button>`;
  }
  if (allowsSpaceAction('workspace', activeWorkspace, 'manage') && !space?.launch_programs) {
    html += `<button type="button" class="chip chip-add" onclick="createTab()" aria-label="${tr('New tab here')}" title="${tr('New tab here')}">+</button>`;
  }
  return html + `</div>`;
}

function emptyStateHtml() {
  if (switchingSession) return '<div class="empty">switching…</div>';
  // Only meaningful with exactly one source: with remotes configured,
  // "local" being idle says nothing about why the list is empty overall.
  const sources = sessionState?.sources || [];
  if (sources.length === 1) {
    const local = sources[0];
    const active = local.active || 'default';
    const entry = local.sessions.find(s => s.name === active);
    // Same wording herdr-remote-session prints, so CLI and UI agree.
    if (entry && !entry.running) {
      return `<div class="empty">${escapeHtml(tr("session '{name}' is not running", {name: active}))}</div>`;
    }
  }
  return `<div class="empty">${tr('Waiting for agents…')}</div>`;
}

// Everything a rendered row reacts to, wired from its dataset after the HTML is in the DOM.
//
// The activation handlers used to be `onclick="openTerminal('<id>')"` written into the markup. An
// id is the agent's, and a quote in one closes that JS string -- escaping it for HTML does not
// help, because the browser decodes the attribute before it parses the handler, so the payload
// ran in the page that holds the relay token. Nothing agent-supplied is written into code here.
function bindRowHandlers() {
  // Bind to spaces and tabs
  document.querySelectorAll('[data-ws-key]').forEach(el => {
    const key = el.dataset.wsKey;
    activateOn(el, () => selectWorkspace(key));
    setupLongPress(el, 'workspace', key, el.dataset.wsName);
  });
  document.querySelectorAll('[data-tab-key]').forEach(el => {
    const key = el.dataset.tabKey;
    activateOn(el, () => selectTab(key));
    setupLongPress(el, 'tab', key, el.dataset.tabName);
  });
  // Bind to agents
  document.querySelectorAll('[data-pane-id]').forEach(el => {
    const id = el.dataset.paneId;
    const name = el.dataset.agentName;
    const fleetUrl = el.dataset.fleetUrl;
    const inboxRow = el.closest('[data-inbox-row]');
    activateOn(el, () => {
      if (fleetUrl && typeof openFleetPane === 'function') {
        closeInboxActions();
        openFleetPane(fleetUrl, id);
        return;
      }
      if (!inboxRow) { openTerminal(id); return; }
      const pane = agents.find(a => inboxKey(a) === inboxRow.dataset.inboxRow);
      closeInboxActions();
      openTabPane(pane);
    });
    if (!fleetUrl) setupLongPress(el, 'agent', id, name);
  });
  document.querySelectorAll('[data-tab-map]').forEach(el => activateOn(el, () => {
    const {tabMap} = el.dataset;
    toggleTabMap(tabMap);
    document.querySelector(`[data-tab-map="${CSS.escape(tabMap)}"]`)?.focus({preventScroll: true});
  }));
  document.querySelectorAll('#agents [data-map-pane]').forEach(el => activateOn(el, () => openTerminal(el.dataset.mapPane)));
}

// Click, plus the Enter and Space a `role="button"` owes the keyboard. A `<button>` gets those from
// the browser, so it only needs the click; a div dressed as a button needs both.
function activateOn(el, run) {
  el.addEventListener('click', run);
  if (el.tagName === 'BUTTON') return;
  el.addEventListener('keydown', e => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    e.preventDefault();
    run();
  });
}

function selectWorkspace(key) {
  activeNavMode = 'spaces';
  if (activeWorkspaceFilter && activeWorkspaceFilter !== key) activeWorkspaceFilter = '';
  activeWorkspace = key; activeTab = null; tabMapSelection = null; inboxOpenKey = null;
  render();
}

let sessionState = null;

function renderSessionSelector() {
  const btn = document.getElementById('sessionSelector');
  const menu = document.getElementById('sessionMenu');
  const picker = document.getElementById('sessionPicker');
  const sources = sessionState?.sources || [];
  const total = sources.reduce((n, s) => n + s.sessions.length, 0);
  // Nothing to switch between: stay out of the way. Hide the wrapper, not just
  // the button, or the header's flex gap leaves a stray space behind.
  if (total < 2) { picker.style.display = 'none'; menu.style.display = 'none'; return; }
  picker.style.display = '';

  const multiSource = sources.length > 1;
  if (multiSource) {
    // The trigger used to show local's session unconditionally, so with
    // remotes configured switching a remote looked like it did nothing.
    // Stay neutral instead of naming one specific source's session.
    btn.textContent = tr('sessions ▾');
  } else {
    const local = sources[0];
    const active = local.active || 'default';
    const entry = local.sessions.find(s => s.name === active);
    // Fall back to the raw active value when nothing matches, so a
    // mismatch (e.g. herdr's default session not literally named
    // "default") degrades to a correct-but-unticked label rather than a
    // confidently wrong one.
    btn.textContent = (entry ? entry.name : local.active) + ' ▾';
  }

  const rowTargets = [];
  menu.innerHTML = sources.map(src => {
    const header = multiSource
      ? `<div class="chip-label" style="padding:4px 8px">${escapeHtml(src.host)}</div>`
      : '';
    const rows = src.sessions.map(s => {
      const active = (src.active || 'default') === s.name;
      const dim = s.running ? '' : 'opacity:0.55;';
      rowTargets.push({ host: src.host, session: s.name });
      // The tick lives in a fixed-width span so ticked and unticked names
      // start at the same x. A bare space would collapse in HTML.
      return `<div role="option" aria-selected="${active}" tabindex="0" style="${dim}"`
           + `><span class="session-mark">${active ? '✓' : ''}</span>`
           + `${escapeHtml(s.name)}${s.running ? '' : ' ·'}</div>`;
    }).join('');
    return header + rows;
  }).join('');

  // Host/session go on via the dataset property setter, not string
  // interpolation, so a name or host containing quotes or markup can't
  // break out of an attribute or inject JS. Wired after innerHTML is set,
  // since the rows above carry no onclick/onkeydown of their own.
  menu.querySelectorAll('[role="option"]').forEach((row, i) => {
    row.dataset.host = rowTargets[i].host;
    row.dataset.session = rowTargets[i].session;
    const activate = () => switchHerdrSession(row.dataset.host, row.dataset.session);
    row.addEventListener('click', activate);
    row.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); activate(); }
    });
  });
}

function toggleSessionMenu() {
  const menu = document.getElementById('sessionMenu');
  // Read the computed style, not the inline one: the menu starts hidden via
  // the stylesheet, so menu.style.display is '' on the first click and an
  // inline-only check would silently "close" an already-closed menu.
  const show = getComputedStyle(menu).display === 'none';
  menu.style.display = show ? 'block' : 'none';
  document.getElementById('sessionSelector').setAttribute('aria-expanded', String(show));
}

let switchingSession = false;

function switchHerdrSession(host, session) {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  document.getElementById('sessionMenu').style.display = 'none';
  document.getElementById('sessionSelector').setAttribute('aria-expanded', 'false');
  // A switch clears relay state and re-polls; a bare empty list would read as
  // breakage. Routed through the existing render path, not by poking the DOM —
  // there is no #agentList element. Mutate local state only after we know
  // the send will happen, so a dead socket can't leave the UI stuck showing
  // "switching…" forever.
  switchingSession = true;
  resetPaneReadWindow();
  agents = [];
  tabMapSelection = null;
  inboxOpenKey = null;
  render();
  ws.send(JSON.stringify({ type: 'session_switch', host, session }));
}

function backToWorkspaces() { activeWorkspace = null; activeTab = null; tabMapSelection = null; render(); }
function selectTab(key) { activeTab = key; tabMapSelection = null; render(); }

// A key is `host|id`; the relay wants those apart, since the id alone does not say which machine.
function splitKey(key) {
  const cut = (key || '').indexOf('|');
  return cut < 0 ? {host: 'local', id: key || ''} : {host: key.slice(0, cut), id: key.slice(cut + 1)};
}

function allowsSpaceAction(type, key, action) {
  if (!key) return false;
  const source = sourceOf({pane_id: splitKey(key).id});
  if (source === 'herdr-core') return false;
  return action !== 'focus' || type !== 'workspace' || source !== 'rex';
}

function createTab() {
  if (ws?.readyState !== WebSocket.OPEN || !allowsSpaceAction('workspace', activeWorkspace, 'manage')) return;
  const {host, id} = splitKey(activeWorkspace);
  ws.send(JSON.stringify({type:'create_tab', workspace_id: id, host}));
}

let tabLaunch = null;
let tabLaunchSequence = 0;

function tabLaunchSource(space) {
  if (sourceOf(space) !== 'rex' || !activeTab) return space;
  return spaces.tabs.find(t => spaceKey(t.host, t.tab_id) === activeTab
    && spaceKey(t.host, t.workspace_id) === activeWorkspace);
}

function renderTabLaunch(space) {
  const supported = tabLaunchSource(space)?.launch_programs;
  const pending = tabLaunch?.workspace === activeWorkspace ? tabLaunch : null;
  if (!supported?.includes('shell') && !pending) return '';
  return '<div class="space-launch">'
    + (supported?.includes('shell') ? `<button type="button" onclick="launchTab('shell')"${tabLaunch ? ' disabled' : ''}>${tr('New terminal')}</button>` : '')
    + (supported?.includes('shell') ? `<button type="button" onclick="openLaunchCommand()"${tabLaunch ? ' disabled' : ''}>${tr('Run a command…')}</button>` : '')
    + (pending ? `<span class="space-launch-status" role="status">${tr(pending.receipt ? 'Waiting for the new pane…' : 'Creating tab…')}</span>` : '')
    + '</div>';
}

function openLaunchCommand() {
  const dialog = document.getElementById('launchCommandDialog');
  if (dialog.open) return;
  if (dialog.showModal) dialog.showModal(); else dialog.setAttribute('open', '');
  document.getElementById('launchCommandInput').focus();
}

function closeLaunchCommand() {
  const dialog = document.getElementById('launchCommandDialog');
  if (dialog.close) dialog.close(); else dialog.removeAttribute('open');
}

function prepareLaunchCommand(event) {
  event.preventDefault();
  const input = document.getElementById('launchCommandInput');
  if (input.value.trim() && launchTab('shell', input.value)) closeLaunchCommand();
}

function launchTab(program, command = '') {
  const space = spaces.workspaces.find(w => spaceKey(w.host, w.workspace_id) === activeWorkspace);
  const source = tabLaunchSource(space);
  if (program !== 'shell' || !source?.launch_programs?.includes(program) || tabLaunch) return false;
  if (ws?.readyState !== WebSocket.OPEN || relayConnection !== 'connected') {
    showOmniToast(tr('Not connected'));
    return false;
  }
  const request_id = `omni-tab-${Date.now()}-${++tabLaunchSequence}`;
  const intent = {request_id, workspace: activeWorkspace, tab: activeTab, pane: activePane, command, receipt: null};
  tabLaunch = intent;
  intent.timer = setTimeout(() => cancelTabLaunch(), 45_000);
  render();
  try {
    ws.send(JSON.stringify({type: 'create_tab', request_id, workspace_id: space.workspace_id,
      host: space.host || 'local', tab_id: source.tab_id || '', program}));
    return true;
  } catch {
    cancelTabLaunch();
    return false;
  }
}

function cancelTabLaunch(label) {
  if (!tabLaunch) return;
  const receipt = tabLaunch.receipt;
  clearTimeout(tabLaunch.timer);
  tabLaunch = null;
  render();
  showOmniToast(tr(label || (receipt ? 'Tab created. Open it from the project.'
    : 'Could not confirm creation. Check the project before trying again.')));
}

function settleTabLaunch(msg) {
  if (msg.type !== 'tab_created' || typeof msg.request_id !== 'string'
      || !msg.request_id.startsWith('omni-tab-')) return false;
  if (msg.request_id !== tabLaunch?.request_id || tabLaunch.receipt) return true;
  if (msg.ok === true && msg.pane_id && msg.tab_id) {
    tabLaunch.receipt = msg;
    if (!openLaunchedPane()) render();
  } else {
    const label = {'target-unavailable': 'The target project or tab is unavailable.',
      'program-unavailable': 'This program is not available on the relay host.'}[msg.reason];
    cancelTabLaunch(label);
  }
  return true;
}

function openLaunchedPane() {
  const launch = tabLaunch;
  if (!launch?.receipt) return false;
  if (activeWorkspace !== launch.workspace || activeTab !== launch.tab
      || activePane !== launch.pane || panelIsOpen()) {
    cancelTabLaunch();
    return true;
  }
  const {tab_id, pane_id} = launch.receipt;
  const pane = paneById(pane_id);
  if (!pane || pane.tab_id !== tab_id || agentWorkspaceKey(pane) !== launch.workspace) return false;
  if (launch.command && pane.agent) {
    cancelTabLaunch('The new pane is not a shell. Your command was not sent.');
    return true;
  }
  clearTimeout(launch.timer);
  tabLaunch = null;
  selectTab(agentTabKey(pane));
  if (openTabPane(pane) && launch.command) {
    const input = replyEditor('inline');
    if (!input.value) {
      input.value = launch.command;
      rememberReplyDraft('inline', true);
      const original = document.getElementById('launchCommandInput');
      if (original.value === launch.command) original.value = '';
      showOmniToast(tr('Command ready. Check it and tap Send to run.'));
    }
  }
  return true;
}

// Move herdr's own focus to whatever was long-pressed. Which id field is sent tells the relay what
// to focus, so a pane, a tab and a space all go through the one message.
function focusItem() {
  if (!contextTarget || ws?.readyState !== WebSocket.OPEN
      || !allowsSpaceAction(contextTarget.type, contextTarget.id, 'focus')) return;
  const {type, id} = contextTarget;
  const {host, id: bare} = type === 'agent' ? {host: '', id} : splitKey(id);
  const field = type === 'agent' ? 'pane_id' : type === 'tab' ? 'tab_id' : 'workspace_id';
  ws.send(JSON.stringify({type: 'focus', [field]: bare, ...(host ? {host} : {})}));
  hideContextMenu();
}

