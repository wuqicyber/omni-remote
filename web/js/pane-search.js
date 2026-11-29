// The jump dialog searches the last snapshot, not the filtered Inbox or Spaces list.
const paneSearchDialog = document.getElementById('paneSearchDialog');
const paneSearchInput = document.getElementById('paneSearchInput');
const paneSearchResults = document.getElementById('paneSearchResults');
let paneSearchSignature = '';
let paneSearchBackdropDown = false;
let paneSearchComposing = false;
let paneSearchImeEndedAt = -Infinity;

function openPaneSearch() {
  if (paneSearchDialog.open) return;
  paneSearchDialog.returnValue = '';
  paneSearchBackdropDown = false;
  paneSearchComposing = false;
  paneSearchImeEndedAt = -Infinity;
  paneSearchInput.value = '';
  paneSearchDialog.showModal();
  paneSearchInput.focus();
  renderPaneSearch();
}

function closePaneSearch() {
  if (paneSearchDialog.open) paneSearchDialog.close();
}

function paneSearchSource(key) {
  return Object.hasOwn(SOURCE_META, key) ? SOURCE_META[key] : SOURCE_META.herdr;
}

function paneSearchGroups(terms) {
  const rows = workspaceRows();
  const names = new Map(rows.map(row => [row.key, row.name]));
  const workspaces = new Map(spaces.workspaces.map(w => [spaceKey(w.host, w.workspace_id), w]));
  const homes = new Map(), ambiguous = new Set(), members = new Map();
  // Detect collisions before filtering by the query. Even a hidden/nonmatching twin makes the
  // bare ID unsafe to hand to openTerminal. Workspace actions already use host-qualified keys.
  for (const pane of [...agents, ...shellPanes]) {
    const host = pane.host || 'local';
    const id = pane.pane_id;
    if (id && homes.has(id) && homes.get(id) !== host) ambiguous.add(id);
    homes.set(id, host);
    const key = agentWorkspaceKey(pane);
    if (!members.has(key)) members.set(key, []);
    members.get(key).push(pane);
  }

  const hostLabel = host => host === 'local' ? tr('Local') : host;
  const matches = fields => {
    const text = fields.filter(Boolean).join(' ').toLowerCase();
    return terms.every(term => text.includes(term));
  };
  const panes = (records, group) => {
    const results = [], seen = new Set();
    for (const pane of records) {
      const id = pane.pane_id;
      if (!id) continue;
      const host = pane.host || 'local';
      const source = sourceOf(pane);
      const {label, short} = paneSearchSource(source);
      const project = names.get(agentWorkspaceKey(pane)) || pane.workspace_label || pane.project;
      const name = pane.label || pane.title || (!pane.agent && shortCwd(pane)) || id;
      if (!matches([name, pane.title, project, pane.workspace_label, pane.project, pane.agent,
        pane.cwd, id, host, hostLabel(host), source, label, short])) continue;
      const key = JSON.stringify([group, host, id]);
      if (seen.has(key)) continue;
      seen.add(key);
      const unavailable = ambiguous.has(id);
      const meta = [label, hostLabel(host), unavailable && tr('Several hosts use this pane ID.'),
        project !== name && project, pane.agent, name !== id && id].filter(Boolean).join(' · ');
      results.push({key, id, host, name, meta, unavailable});
    }
    return results;
  };

  const projects = [];
  for (const row of rows) {
    if (!row.id) continue;
    const workspace = workspaces.get(row.key);
    const panesInProject = members.get(row.key) || [];
    const inferredSource = sourceOf({workspace_id: row.id});
    const source = workspace?.source ? sourceOf(workspace)
      : inferredSource !== 'herdr' ? inferredSource : sourceOf(panesInProject[0]);
    const {label, short} = paneSearchSource(source);
    const name = row.name || row.id;
    const host = hostLabel(row.host);
    const fields = [name, row.id, workspace?.project, workspace?.cwd, row.host, host, source, label, short];
    for (const pane of panesInProject) fields.push(pane.project, pane.cwd);
    if (matches(fields)) projects.push({key: row.key, id: row.key, source, name, meta: `${label} · ${host}`});
  }
  return [
    ['agents', tr('Agents'), panes(agents, 'agents')],
    ['terminals', tr('Terminals'), panes(shellPanes, 'terminals')],
    ['projects', tr('Projects'), projects],
  ].filter(([, , entries]) => entries.length);
}

function activatePaneSearchResult(group, entry) {
  if (!paneSearchDialog.open || entry.unavailable) return;
  if (group === 'projects') {
    if (!workspaceRows().some(row => row.key === entry.id)) { renderPaneSearch(); return; }
  } else {
    // Recheck routing against the current snapshot; a stale visible row must never open a twin.
    const sameId = [...agents, ...shellPanes].filter(pane => pane.pane_id === entry.id);
    if (!sameId.length || sameId.some(pane => (pane.host || 'local') !== entry.host)) {
      renderPaneSearch();
      return;
    }
  }
  // The modal does not own a navigation entry. Dismiss it before opening the real destination.
  paneSearchDialog.close('selected');
  if (group === 'projects') {
    if (activeSource !== 'all' && activeSource !== entry.source) activeSource = 'all';
    selectWorkspace(entry.id);
    document.querySelector('#agents .space-location button')?.focus({preventScroll: true});
  } else {
    openTerminal(entry.id);
    document.querySelector('#terminalView .back')?.focus({preventScroll: true});
  }
}

function renderPaneSearch() {
  if (!paneSearchDialog.open) return;
  const query = paneSearchInput.value.trim().toLowerCase();
  const groups = query ? paneSearchGroups(query.split(/\s+/)) : [];
  const empty = groups.length ? '' : tr(query
    ? 'No matching agents, terminals or projects.' : 'Search agents, terminals and projects.');
  const signature = JSON.stringify([groups, empty]);
  if (signature === paneSearchSignature) return;
  paneSearchSignature = signature;

  const active = document.activeElement;
  const focusedKey = paneSearchResults.contains(active) && active.dataset.paneSearchKey;
  let refocus = null;
  const content = document.createDocumentFragment();
  for (const [group, title, entries] of groups) {
    const section = document.createElement('section');
    section.className = 'pane-search-group';
    const heading = document.createElement('h3');
    heading.className = 'pane-search-heading';
    heading.id = `paneSearch-heading-${group}`;
    heading.textContent = title;
    section.setAttribute('aria-labelledby', heading.id);
    section.append(heading);
    for (const entry of entries) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'pane-search-result';
      button.dataset.paneSearchKey = entry.key;
      button.disabled = !!entry.unavailable;
      const name = document.createElement('span'), meta = document.createElement('span');
      name.className = 'pane-search-name';
      name.textContent = entry.name;
      meta.className = 'pane-search-meta';
      meta.textContent = entry.meta;
      button.append(name, meta);
      button.addEventListener('click', () => activatePaneSearchResult(group, entry));
      if (entry.key === focusedKey && !button.disabled) refocus = button;
      section.append(button);
    }
    content.append(section);
  }
  if (empty) {
    const notice = document.createElement('p');
    notice.className = 'pane-search-empty';
    notice.setAttribute('role', 'status');
    notice.textContent = empty;
    content.append(notice);
  }
  const scrollTop = paneSearchResults.scrollTop;
  paneSearchResults.replaceChildren(content);
  paneSearchResults.scrollTop = scrollTop;
  if (focusedKey) (refocus || paneSearchInput).focus({preventScroll: true});
}

function paneSearchOutside(event) {
  if (event.target !== paneSearchDialog) return false;
  const {left, right, top, bottom} = paneSearchDialog.getBoundingClientRect();
  return event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom;
}

paneSearchDialog.addEventListener('pointerdown', event => {
  paneSearchBackdropDown = paneSearchOutside(event);
});
paneSearchDialog.addEventListener('click', event => {
  if (paneSearchBackdropDown && paneSearchOutside(event)) closePaneSearch();
  paneSearchBackdropDown = false;
});
paneSearchDialog.addEventListener('close', () => {
  // Escape uses the dialog's native cancel path. Restore the list trigger only on dismissal;
  // the browser delivers close asynchronously and by then a selected pane may already be open.
  if (!paneSearchDialog.open && paneSearchDialog.returnValue !== 'selected') {
    document.getElementById('paneSearchButton').focus({preventScroll: true});
  }
});
paneSearchInput.addEventListener('input', renderPaneSearch);
paneSearchInput.addEventListener('compositionstart', () => { paneSearchComposing = true; });
paneSearchInput.addEventListener('compositionend', () => {
  paneSearchComposing = false;
  paneSearchImeEndedAt = Date.now();
});
paneSearchInput.addEventListener('keydown', event => {
  if (paneSearchComposing || event.isComposing || event.keyCode === 229) return;
  if (event.key === 'Escape') {
    // Some browsers clear a type=search field on Escape. Use the dialog's cancel path instead.
    event.preventDefault();
    if (paneSearchDialog.requestClose) paneSearchDialog.requestClose();
    else closePaneSearch();
    return;
  }
  if (event.key !== 'Enter' || Date.now() - paneSearchImeEndedAt < 80) return;
  event.preventDefault();
  if (paneSearchInput.value.trim()) paneSearchResults.querySelector('button:enabled')?.click();
});
