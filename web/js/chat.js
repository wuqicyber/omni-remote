let historyPanelObserver = null;

function positionHistoryPanel() {
  const panel = document.getElementById('termHistory');
  const view = document.getElementById('terminalView');
  const header = document.querySelector('.term-header');
  const term = document.getElementById('termContent');
  if (!historyPanelObserver && typeof ResizeObserver !== 'undefined' && view && term) {
    historyPanelObserver = new ResizeObserver(() => positionHistoryPanel());
    historyPanelObserver.observe(view);
    historyPanelObserver.observe(term);
  }
  let bottomDock = 0;
  if (view && term) {
    const vr = view.getBoundingClientRect();
    const tr = term.getBoundingClientRect();
    if (vr.height > 0 && tr.bottom > 0) {
      bottomDock = Math.max(0, Math.round(vr.bottom - tr.bottom));
      view.style.setProperty('--term-bottom-dock', `${bottomDock}px`);
    }
  }
  if (!panel || panel.style.display === 'none') return;
  if (header) panel.style.top = header.offsetHeight + 'px';
  if (view && term) panel.style.bottom = bottomDock + 'px';
}

function showTerminalMode(explicit = false) {
  if (explicit) terminalViewPinned = true;
  if (!isConversationView()) return;
  navClose('history', hideHistory);
  applyTerminalLayout();
  if (paneFollowing) refreshPane();
}

function showUnsupportedChat(reason, {canRetry = false} = {}) {
  if (!activePane) return;
  closeTermDisplay();
  hideSearch();
  showDock(null);
  closeHistoryFind();
  document.getElementById('historyTitle').textContent = document.getElementById('termTitle').textContent;
  const wasClosed = document.getElementById('termHistory').style.display === 'none';
  document.getElementById('termHistory').style.display = 'flex';
  autoHistoryPending = false;
  history_ = {
    turns: [], total: 0, hasMore: false, fileTruncated: false,
    tools: history_.tools, loading: false, silent: false,
    unavailable: reason || 'unsupported', unsupportedPanel: true, canRetry,
    pendingRender: false, pendingNearBottom: false, lastRenderedTurns: null,
  };
  renderConversationChrome();
  positionHistoryPanel();
  if (wasClosed) navPush('history', hideHistory);
  notePaneSynced('chat');
  renderHistory();
}

function toggleHistory() {
  if (isConversationView()) {
    showTerminalMode(true);
  } else {
    terminalViewPinned = false;
    const pane = paneById(activePane);
    if (paneHasConversationHistory(pane)) {
      openHistory();
    } else {
      const reason = !pane?.agent ? 'shell' : (pane.chat_unavailable || 'no-session');
      showUnsupportedChat(reason);
    }
  }
}

let autoHistoryPending = false;

function openHistory(automatic = false) {
  if (!activePane || ws?.readyState !== WebSocket.OPEN) {
    if (!automatic) showOmniToast(tr('Not connected. History is unavailable.'));
    return;
  }
  closeTermDisplay();
  hideSearch();
  showDock(null);
  document.getElementById('historyTitle').textContent = document.getElementById('termTitle').textContent;
  const wasClosed = document.getElementById('termHistory').style.display === 'none';
  document.getElementById('termHistory').style.display = 'flex';
  history_.unsupportedPanel = false;
  history_.canRetry = false;
  history_.pendingRender = false;
  history_.pendingNearBottom = false;
  history_.lastRenderedTurns = null;
  renderConversationChrome();
  applyTerminalLayout();
  paneCached.chat = false;
  waitForPaneSync();
  positionHistoryPanel();
  if (!automatic && wasClosed) navPush('history', hideHistory);
  autoHistoryPending = automatic;
  history_.loading = false;
  loadHistory();
}

function hideHistory() {
  autoHistoryPending = false;
  history_.loading = false;
  history_.requestId = null;
  history_.unsupportedPanel = false;
  history_.canRetry = false;
  history_.pendingRender = false;
  history_.pendingNearBottom = false;
  history_.lastRenderedTurns = null;
  const panel = document.getElementById('termHistory');
  panel.style.display = 'none';
  panel.classList.remove('unsupported');
  renderConversationChrome();
  waitForPaneSync();
}

function renderConversationChrome() {
  document.getElementById('terminalView').classList.toggle('chat-view', paneContentMode() === 'chat');
  const conversation = isConversationView();
  renderUploadBusy();
  setPressed('historyBtn', conversation);
  setPressed('terminalModeBtn', !conversation);
  renderChatActivity();
  updateScrollFab();
}

let chatActivityTimer = null;

function stopChatActivityTimer() {
  if (chatActivityTimer) {
    clearInterval(chatActivityTimer);
    chatActivityTimer = null;
  }
}

function formatWorkingElapsed(sinceMs) {
  if (typeof sinceMs !== 'number' || !Number.isFinite(sinceMs) || sinceMs <= 0) return '';
  const sec = Math.max(0, Math.floor((Date.now() - sinceMs) / 1000));
  if (sec < 60) return `${sec}s`;
  const min = Math.floor(sec / 60);
  const remSec = sec % 60;
  if (min < 60) return `${min}m ${String(remSec).padStart(2, '0')}s`;
  const hr = Math.floor(min / 60);
  const remMin = min % 60;
  return `${hr}h ${String(remMin).padStart(2, '0')}m`;
}

function latestWorkingStep(title) {
  if (!Array.isArray(history_.turns) || !history_.turns.length) return '';
  for (let i = history_.turns.length - 1; i >= Math.max(0, history_.turns.length - 6); i--) {
    const turn = history_.turns[i];
    if (turn.role === 'user') break;
    if (turn.role === 'tool' && turn.tool) {
      const target = (turn.target || '').trim();
      const shortTarget = target.length > 32 ? '…' + target.slice(-31) : target;
      const summary = shortTarget ? `${turn.tool} · ${shortTarget}` : turn.tool;
      return summary === title ? '' : summary;
    }
  }
  return '';
}

function renderChatActivity() {
  const indicator = document.getElementById('historyWorking');
  if (!indicator) return;
  const pane = activePane ? paneById(activePane) : null;
  const visible = Boolean(activePane && paneContentMode() === 'chat' && !history_.unsupportedPanel
    && !history_.unavailable && relayConnection === 'connected'
    && ws?.readyState === WebSocket.OPEN && pane?.status === 'working');
  const label = document.getElementById('historyWorkingLabel');
  const title = (pane?.title || '').trim();
  if (label) {
    const nextText = title ? `${tr('Working')} · ${title}` : tr('Working');
    if (label.textContent !== nextText) label.textContent = nextText;
  }
  const meta = document.getElementById('historyWorkingMeta');
  if (meta) {
    const parts = [];
    if (visible) {
      const elapsed = formatWorkingElapsed(pane?.last_active_at);
      if (elapsed) parts.push(elapsed);
      const step = latestWorkingStep(title);
      if (step) parts.push(step);
    }
    const nextMeta = parts.join(' · ');
    if (meta.textContent !== nextMeta) meta.textContent = nextMeta;
    meta.hidden = !nextMeta;
  }
  if (visible && pane?.last_active_at && !document.hidden) {
    if (!chatActivityTimer) chatActivityTimer = setInterval(renderChatActivity, 1000);
  } else {
    stopChatActivityTimer();
  }
  if (visible === !indicator.hidden) return;
  const scroller = document.getElementById('historyContent');
  const atTail = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 96;
  indicator.hidden = !visible;
  if (atTail) scroller.scrollTop = scroller.scrollHeight;
  updateScrollFab();
}

function sameHistoryTurn(a, b) {
  return a.uuid === b.uuid && a.role === b.role && a.ts === b.ts && a.text === b.text
    && Boolean(a.queued) === Boolean(b.queued) && Boolean(a.dismissible) === Boolean(b.dismissible)
    && a.tool === b.tool && a.target === b.target && a.error === b.error && a.result === b.result
    && a.output === b.output
    && a.diff === b.diff && a.added === b.added && a.removed === b.removed
    && a.diff_clipped === b.diff_clipped && a.truncated === b.truncated;
}

function resetHistoryDisclosures() {
  historyOpen.clear();
  historyToolGroupsOpen.clear();
}

const HISTORY_PAGE = 200;
let historyRequestSequence = 0;
let historyFilterKind = 'all'; // 'all' | 'user' | 'diff' | 'error'
let historyMatchIndex = -1;
let historyLastFilterSig = '';
let history_ = {
  turns: [], total: 0, hasMore: false, fileTruncated: false,
  tools: true, loading: false, silent: false, unavailable: null,
  unsupportedPanel: false, canRetry: false,
  pendingRender: false, pendingNearBottom: false, lastRenderedTurns: null,
};

function loadHistory(before, silent = false) {
  if (!ws || ws.readyState !== WebSocket.OPEN || !activePane || relayConnection === 'syncing') return;
  if (history_.loading) return;
  if (!before && !silent) {
    history_ = {
      turns: [], total: 0, hasMore: false, fileTruncated: false,
      tools: history_.tools, loading: true, silent: false, unavailable: null,
      unsupportedPanel: false, canRetry: false,
      pendingRender: false, pendingNearBottom: false, lastRenderedTurns: null,
    };
    closeHistoryFind();
    document.getElementById('historyTurns').replaceChildren(histEdge(tr('Loading…')));
  } else if (silent) {
    history_.loading = true;
    history_.silent = true;
  } else {
    history_.loading = true;
    history_.silent = false;
    renderHistory();
  }
  const requestId = history_.requestId = ++historyRequestSequence;
  const sendRevision = silent && history_.revision;
  ws.send(JSON.stringify({
    type: 'get_history', pane_id: activePane, limit: HISTORY_PAGE, request_id: requestId,
    chat_target: paneById(activePane)?.chat_target,
    include_tools: history_.tools,
    ...(before ? { before } : {}),
    ...(sendRevision ? { if_revision: history_.revision, delta: true } : {}),
  }));
}

function loadOlderHistory() {
  if (history_.loading || !history_.hasMore || !history_.turns.length) return;
  loadHistory(history_.turns[0].uuid);
}

function toggleHistoryFind() {
  const input = document.getElementById('historyFind');
  const chips = document.getElementById('historyFilterBar');
  const on = input.style.display === 'none';
  input.style.display = on ? '' : 'none';
  if (chips) chips.hidden = !on;
  setPressed('historyFindBtn', on);
  if (on) { input.focus(); return; }
  const had = !!input.value || historyFilterKind !== 'all';
  closeHistoryFind();
  if (had) renderHistory();
}

function closeHistoryFind() {
  const input = document.getElementById('historyFind');
  const chips = document.getElementById('historyFilterBar');
  input.value = '';
  input.style.display = 'none';
  historyFilterKind = 'all';
  historyMatchIndex = -1;
  if (chips) {
    chips.hidden = true;
    for (const btn of chips.querySelectorAll('[data-hist-filter]')) {
      btn.setAttribute('aria-pressed', String(btn.dataset.histFilter === 'all'));
    }
  }
  setPressed('historyFindBtn', false);
}

function setHistoryFilterKind(kind) {
  const next = ['all', 'user', 'diff', 'error'].includes(kind) ? kind : 'all';
  historyFilterKind = next;
  historyMatchIndex = -1;
  const chips = document.getElementById('historyFilterBar');
  if (chips) {
    for (const btn of chips.querySelectorAll('[data-hist-filter]')) {
      btn.setAttribute('aria-pressed', String(btn.dataset.histFilter === next));
    }
  }
  if ((next === 'diff' || next === 'error') && !history_.tools) {
    history_.tools = true;
    setPressed('historyToolsBtn', true);
    loadHistory();
    return;
  }
  renderHistory();
}

function jumpHistoryMatch(delta) {
  const container = document.getElementById('historyTurns');
  if (!container) return;
  const targets = [...container.querySelectorAll(':scope > .msg, :scope > .history-tool-group')];
  if (!targets.length) return;
  if (historyMatchIndex < 0) historyMatchIndex = delta > 0 ? 0 : targets.length - 1;
  else historyMatchIndex = (historyMatchIndex + delta + targets.length) % targets.length;
  for (const node of container.querySelectorAll('.hist-jump-focus')) node.classList.remove('hist-jump-focus');
  const picked = targets[historyMatchIndex];
  picked.classList.add('hist-jump-focus');
  centerInScroller(document.getElementById('historyContent'), picked);
}

function toggleHistoryTools() {
  history_.tools = !history_.tools;
  setPressed('historyToolsBtn', history_.tools);
  loadHistory();
}

function reconcileLocalQueuedTurns(serverTurns) {
  const key = replyTarget?.key;
  if (!key || typeof pendingQueuedTurns === 'undefined' || !pendingQueuedTurns.has(key)) return [];
  const local = pendingQueuedTurns.get(key);
  if (!local || !local.length) { pendingQueuedTurns.delete(key); return []; }
  const serverIds = new Set(serverTurns.map(t => t && t.uuid).filter(Boolean));
  const materialized = serverTurns
    .filter(t => t && t.role === 'user' && !t.queued)
    .map(t => ({uuid: t.uuid, norm: normPromptText(t.text)}));
  const relayQueued = new Map();
  for (const t of serverTurns) {
    if (t && t.role === 'user' && t.queued) {
      const n = normPromptText(t.text);
      relayQueued.set(n, (relayQueued.get(n) || 0) + 1);
    }
  }
  const claimed = new Set();
  const kept = [];
  for (const item of local) {
    if (item.uuid && serverIds.has(item.uuid)) {
      const rCount = relayQueued.get(item.norm) || 0;
      if (rCount > 0) relayQueued.set(item.norm, rCount - 1);
      continue;
    }
    const match = materialized.find(u =>
      !claimed.has(u.uuid) && u.norm === item.norm
      && (!item.baselineUuids || !item.baselineUuids.has(u.uuid))
    );
    if (match) {
      claimed.add(match.uuid);
      continue;
    }
    const rCount = relayQueued.get(item.norm) || 0;
    if (rCount > 0) {
      relayQueued.set(item.norm, rCount - 1);
      continue;
    }
    kept.push(item);
  }
  if (kept.length) pendingQueuedTurns.set(key, kept);
  else pendingQueuedTurns.delete(key);
  return kept;
}

function flushPendingHistoryRender() {
  if (!history_.pendingRender) return false;
  const panel = document.getElementById('termHistory');
  if (!panel || panel.style.display === 'none') {
    history_.pendingRender = false;
    history_.pendingNearBottom = false;
    return false;
  }
  const el = document.getElementById('historyContent');
  if (selectionInside(el)) return false;
  const nearBottom = history_.pendingNearBottom
    || (el ? (el.scrollHeight - el.scrollTop - el.clientHeight < 96) : true);
  history_.pendingRender = false;
  history_.pendingNearBottom = false;
  renderHistory();
  if (el && nearBottom) el.scrollTop = el.scrollHeight;
  if (typeof updateScrollFab === 'function') updateScrollFab();
  return true;
}

document.addEventListener('selectionchange', () => {
  flushPendingHistoryRender();
});

function receiveHistory(msg) {
  if (document.getElementById('termHistory').style.display === 'none') return;
  if (msg.request_id != null && msg.request_id !== history_.requestId) return;
  history_.requestId = null;
  if (msg.not_modified === true) {
    history_.loading = history_.silent = false;
    notePaneSynced('chat');
    return;
  }
  if (msg.unavailable === 'target-changed') {
    const pane = paneById(activePane);
    if (!pane?.chat_target) showSendError(tr('The destination changed. Reopen the pane before sending.'));
    showUnsupportedChat('target-changed', {canRetry: paneHasConversationHistory(pane)});
    return;
  }
  const initial = autoHistoryPending;
  autoHistoryPending = false;
  const silent = !!history_.silent;
  if (silent && msg.unavailable === 'error' && paneCached.chat) {
    history_.loading = history_.silent = false;
    waitForPaneSync();
    return;
  }
  if (msg.unavailable) {
    if (initial) {
      showTerminalMode();
      return;
    }
    const canRetry = msg.unavailable === 'no-log' || msg.unavailable === 'error';
    showUnsupportedChat(msg.unavailable, {canRetry});
    return;
  }
  let incoming;
  let isDelta = false;
  if (msg.delta === true && Array.isArray(msg.order) && Array.isArray(msg.upserts)) {
    isDelta = true;
    const byUuid = new Map();
    for (const t of history_.turns) {
      if (t && t.uuid) byUuid.set(t.uuid, t);
    }
    for (const t of msg.upserts) {
      if (t && t.uuid) byUuid.set(t.uuid, t);
    }
    const rebuilt = [];
    for (const u of msg.order) {
      const hit = byUuid.get(u);
      if (!hit) {
        history_.revision = undefined;
        history_.loading = false;
        history_.silent = false;
        loadHistory(null, true);
        return;
      }
      rebuilt.push(hit);
    }
    incoming = rebuilt;
  } else {
    incoming = (msg.messages || []).filter(Boolean);
  }
  const older = !silent && history_.turns.length > 0;
  if (!older) history_.revision = msg.revision;
  const samePage = !history_.unavailable && !msg.unavailable && history_.total === (msg.total || 0)
    && history_.hasMore === !!msg.has_more && history_.fileTruncated === !!msg.file_truncated;
  history_.loading = false;
  history_.silent = false;
  history_.unavailable = null;
  history_.unsupportedPanel = false;
  history_.canRetry = false;
  history_.total = msg.total || 0;
  history_.hasMore = !!msg.has_more;
  history_.fileTruncated = !!msg.file_truncated;
  if ((Array.isArray(msg.messages) || isDelta) && !older) notePaneSynced('chat');
  const el = document.getElementById('historyContent');
  const nearBottom = el ? (el.scrollHeight - el.scrollTop - el.clientHeight < 96) : true;
  if (silent) {
    if (!history_.turns.length || (!incoming.length && (msg.total || 0) === 0)) {
      history_.turns = incoming;
    } else if (incoming.length) {
      const incomingIds = new Set(incoming.map(t => t.uuid));
      // Only the latest reply represents the current queue.
      const keptOlder = history_.turns.filter(t => !t.queued && !incomingIds.has(t.uuid));
      history_.turns = keptOlder.concat(incoming);
    }
  } else if (older) {
    const held = new Set(history_.turns.map(t => t.uuid));
    history_.turns = incoming.filter(t => !held.has(t.uuid)).concat(history_.turns);
  } else {
    history_.turns = incoming;
  }
  renderChatActivity();
  const title = (msg.title || '').trim();
  document.getElementById('historyTitle').textContent = title || document.getElementById('termTitle').textContent;
  const merged = mergedHistoryTurns().turns;
  const rendered = history_.lastRenderedTurns;
  if (silent && samePage && rendered && rendered.length === merged.length
      && rendered.every((turn, i) => sameHistoryTurn(turn, merged[i]))) {
    return;
  }
  if (silent && selectionInside(el)) {
    history_.pendingRender = true;
    history_.pendingNearBottom = nearBottom;
    return;
  }
  const previousHeight = el.scrollHeight, previousTop = el.scrollTop;
  renderHistory();
  if (older) el.scrollTop = previousTop + (el.scrollHeight - previousHeight);
  else if (!silent || nearBottom) el.scrollTop = el.scrollHeight;
  if (typeof updateScrollFab === 'function') updateScrollFab();
}

const HISTORY_UNAVAILABLE = {
  'shell': 'Ordinary terminals only support Terminal view.',
  'no-session': 'This session is not bound to a readable transcript yet.',
  'agent-hook-needed': 'This session is not bound to a readable transcript yet.',
  'core-no-binding': 'This session is not bound to a readable transcript yet.',
  'core-omp-binding': 'This session is not bound to a readable transcript yet.',
  'rex-no-rule': 'This session is not bound to a readable transcript yet.',
  'rex-resume-missing': 'This session is not bound to a readable transcript yet.',
  'rex-resume-untrusted': 'This session is not bound to a readable transcript yet.',
  'rex-resume-invalid': 'This session is not bound to a readable transcript yet.',
  'rex-resume-unavailable': 'This session is not bound to a readable transcript yet.',
  'rex-omp-waiting': 'This session is not bound to a readable transcript yet.',
  'multi-pane-ambiguous': 'Multiple panes for this agent share the same folder. Name the session or open it in Herdr TUI to bind chat bubbles safely.',
  'chat-other-host': 'Chat bubbles are not available for panes on another host.',
  'no-log': 'No transcript file was found for this pane\'s session yet.',
  'target-changed': 'Waiting for the terminal to report the current conversation.',
  'unsupported': 'This relay cannot read this agent\'s transcript format yet.',
  'disabled': 'Transcript history is switched off on this relay.',
  'error': 'Could not read the transcript. Pull back and try again.',
};

const HISTORY_ROLE_CLASS = { user: 'msg-user', assistant: 'msg-assistant' };

const historyOpen = new Set();

function historyToolNode(turn, expanded = false) {
  const expandable = Boolean(turn.diff || turn.output);
  const row = document.createElement(expandable ? 'details' : 'div');
  row.className = 'msg tool' + (turn.error ? ' failed' : '');
  const head = document.createElement(expandable ? 'summary' : 'div');
  head.className = 'tool-head';
  const name = document.createElement('span');
  name.className = 'tool-name';
  name.textContent = turn.tool || 'tool';
  head.appendChild(name);
  const target = document.createElement('span');
  target.className = 'tool-target';
  const full = turn.target || turn.text || '';
  // Paths are shortened here rather than via `direction: rtl`, which reorders punctuation at both ends.
  target.textContent = expanded ? full : shortenPath(full);
  if (target.textContent !== full) target.title = full;
  head.appendChild(target);
  if (turn.error && turn.result) {
    const why = document.createElement('span');
    why.className = 'tool-error';
    why.textContent = turn.result;
    head.appendChild(why);
  }
  if (turn.diff) {
    const stat = document.createElement('span');
    stat.className = 'tool-stat';
    const added = document.createElement('span');
    added.className = 'stat-add'; added.textContent = `+${turn.added || 0}`;
    const removed = document.createElement('span');
    removed.className = 'stat-del'; removed.textContent = `\u2212${turn.removed || 0}`;
    stat.append(added, removed);
    head.appendChild(stat);
  }
  row.appendChild(head);
  if (expanded && turn.result && !turn.output) {
    const result = document.createElement('div');
    result.className = 'tool-result';
    result.textContent = turn.result;
    row.appendChild(result);
  }
  if (expandable) {
    row.open = historyOpen.has(turn.uuid);
    row.addEventListener('toggle', () => {
      if (!row.isConnected) return;
      if (row.open) historyOpen.add(turn.uuid); else historyOpen.delete(turn.uuid);
    });
    if (turn.diff) {
      row.appendChild(diffFragment(turn.diff));
      if (turn.diff_clipped) {
        const edge = document.createElement('div');
        edge.className = 'diff-edge';
        edge.textContent = tr('showing the first {count} lines', {count: turn.diff.split('\n').length});
        row.appendChild(edge);
      }
    } else if (turn.output) {
      if (!expanded && full && target.textContent !== full) {
        const cmd = document.createElement('div');
        cmd.className = 'tool-full-target';
        cmd.textContent = full;
        row.appendChild(cmd);
      }
      const out = document.createElement('pre');
      out.className = 'tool-output';
      out.textContent = turn.output;
      row.appendChild(out);
    }
  }
  return row;
}

const historyToolGroupsOpen = new Set();

function routineHistoryTool(turn) {
  return turn.role === 'tool' && !turn.error && !turn.diff
    && !/ask|approval|permission|confirm|request[_-]?user[_-]?input/i.test(turn.tool || '');
}

function formatToolGroupSummary(turns) {
  const counts = new Map();
  for (const t of turns) {
    const name = (t.tool || 'tool').trim() || 'tool';
    counts.set(name, (counts.get(name) || 0) + 1);
  }
  return [...counts.entries()]
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .slice(0, 3)
    .map(([name, count]) => count > 1 ? `${name} \u00d7${count}` : name)
    .join(', ');
}

function updateToolGroupSummary(heading, turns) {
  const countSpan = document.createElement('span');
  countSpan.className = 'tool-group-count';
  countSpan.textContent = tr('{count} tool actions', {count: turns.length});
  const summaryText = formatToolGroupSummary(turns);
  if (summaryText) {
    const summarySpan = document.createElement('span');
    summarySpan.className = 'tool-group-summary';
    summarySpan.textContent = ` · ${summaryText}`;
    heading.replaceChildren(countSpan, summarySpan);
  } else {
    heading.replaceChildren(countSpan);
  }
}

function historyToolGroup(turns, start, end) {
  const slice = turns.slice(start, end).map(t => ({...t}));
  const group = document.createElement('details');
  group.className = 'history-tool-group';
  group.__histTurns = slice;
  const heading = document.createElement('summary');
  updateToolGroupSummary(heading, slice);
  group.appendChild(heading);
  const renderRows = () => {
    const list = group.__histTurns || [];
    const rendered = group.childElementCount - 1;
    for (let i = rendered; i < list.length; i++) group.appendChild(historyToolNode(list[i], true));
  };
  const ids = slice.map(t => t.uuid).filter(Boolean);
  group.open = ids.some(id => historyToolGroupsOpen.has(id));
  if (group.open) renderRows();
  group.addEventListener('toggle', () => {
    if (!group.isConnected) return;
    const currentIds = (group.__histTurns || []).map(t => t.uuid).filter(Boolean);
    if (group.open) {
      if (currentIds.length) historyToolGroupsOpen.add(currentIds[0]);
      renderRows();
    } else {
      for (const id of currentIds) historyToolGroupsOpen.delete(id);
    }
    updateScrollFab();
  });
  return group;
}

function shortenPath(text) {
  if (!text.includes('/') || text.includes(' ')) return text;
  const parts = text.split('/').filter(Boolean);
  return parts.length > 3 ? '…/' + parts.slice(-3).join('/') : text;
}

const HISTORY_ROLE_LABEL = { user: 'you', assistant: 'agent', note: 'note' };

function turnStamp(ts) {
  if (!ts) return null;
  const at = new Date(ts);
  const stamp = document.createElement('span');
  stamp.className = 'msg-time';
  if (isNaN(at.getTime())) {
    const raw = String(ts).slice(11, 16);
    if (!raw) return null;
    stamp.textContent = raw;
    return stamp;
  }
  const time = at.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
  const sameDay = at.toDateString() === new Date().toDateString();
  stamp.textContent = sameDay ? time
    : `${at.toLocaleDateString([], {month: 'numeric', day: 'numeric'})} ${time}`;
  stamp.title = at.toLocaleString();
  return stamp;
}

let agyQueueKey = null;
const agyQueueEvidence = new Map();

function reconcileAgyQueue(turns, local) {
  const inferred = t => t.role === 'user' && t.queued && t.dismissible === true
    && typeof t.uuid === 'string' && t.uuid.startsWith('pending-');
  const loadedIds = new Set(turns.map(t => t.uuid).filter(Boolean));
  for (const [uuid, evidence] of agyQueueEvidence) {
    if (!loadedIds.has(uuid) && !loadedIds.has(evidence.acceptedUuid)) agyQueueEvidence.delete(uuid);
  }
  const baselines = new Map(local.map(t => [t.uuid, t.baselineUuids]));
  const claimed = new Set([...agyQueueEvidence.values()].map(e => e.acceptedUuid).filter(Boolean));
  const pending = [];
  for (const t of turns) {
    if (!inferred(t)) continue;
    const held = agyQueueEvidence.get(t.uuid);
    if (held?.acceptedUuid) continue;
    const baseline = baselines.get(t.uuid) || held?.baseline;
    if (baseline && !held) agyQueueEvidence.set(t.uuid, {baseline});
    pending.push({uuid: t.uuid, text: t.truncated ? '' : normPromptText(t.text), ts: Date.parse(t.ts), baseline});
  }
  const canMatch = pending.length > 1 && pending.every(part => Number.isFinite(part.ts));
  if (canMatch) pending.sort((a, b) => a.ts - b.ts);
  for (const t of turns) {
    if (!canMatch) break;
    if (t.role !== 'user' || t.queued || t.truncated || !t.uuid || claimed.has(t.uuid)) continue;
    const ts = Date.parse(t.ts);
    if (!Number.isFinite(ts)) continue;
    const text = normPromptText(t.text);
    for (let start = 0; start + 1 < pending.length; start++) {
      let combined = '';
      for (let end = start; end < pending.length; end++) {
        const part = pending[end];
        if (!part.text || ts < part.ts - 5000
            || part.baseline?.has(t.uuid) || agyQueueEvidence.get(part.uuid)?.acceptedUuid) break;
        combined = combined ? `${combined} ${part.text}` : part.text;
        if (combined === text && end > start) {
          for (const entry of pending.slice(start, end + 1)) {
            agyQueueEvidence.set(entry.uuid, {acceptedUuid: t.uuid});
          }
          claimed.add(t.uuid);
          break;
        }
        if (!text.startsWith(`${combined} `)) break;
      }
      if (claimed.has(t.uuid)) break;
    }
  }
  return turns.filter(t => !inferred(t) || !agyQueueEvidence.get(t.uuid)?.acceptedUuid);
}

function mergedHistoryTurns() {
  const base = history_.turns || [];
  const key = paneById(activePane)?.agent === 'agy' ? replyTarget?.key : null;
  if (key !== agyQueueKey) {
    agyQueueKey = key;
    agyQueueEvidence.clear();
  }
  const local = key ? pendingQueuedTurns.get(key) || [] : [];
  const extra = reconcileLocalQueuedTurns(base);
  let turns = extra.length ? base.concat(extra) : base;
  if (key) {
    turns = reconcileAgyQueue(turns, local);
    if (extra.length) {
      const remaining = extra.filter(t => !agyQueueEvidence.get(t.uuid)?.acceptedUuid);
      if (!remaining.length) pendingQueuedTurns.delete(key);
      else if (remaining.length !== extra.length) pendingQueuedTurns.set(key, remaining);
    }
  }
  return {turns, turnCountDelta: turns.length - base.length};
}

function historyTurnNode(turn) {
  const role = turn.role || 'note';
  if (role === 'tool') return historyToolNode(turn);
  const block = document.createElement('div');
  block.className = `msg ${role}${turn.queued ? ' queued' : ''}`;
  const head = document.createElement('div');
  head.className = `msg-role ${HISTORY_ROLE_CLASS[role] || ''}`;
  head.textContent = tr(HISTORY_ROLE_LABEL[role] || role);
  if (turn.queued) {
    const badge = document.createElement('span');
    badge.className = 'msg-queued-badge';
    badge.textContent = tr('Queued');
    head.appendChild(badge);
    if (turn.dismissible) {
      const dismiss = document.createElement('button');
      dismiss.type = 'button';
      dismiss.className = 'msg-queued-dismiss';
      dismiss.textContent = '×';
      dismiss.setAttribute('aria-label', tr('Dismiss queued message'));
      dismiss.addEventListener('click', () => dismissQueuedTurn(turn.uuid));
      head.appendChild(dismiss);
    }
  }
  const stamp = turnStamp(turn.ts);
  if (stamp) head.appendChild(stamp);
  if (role === 'assistant' && (turn.text || '').trim()) {
    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'msg-copy';
    copyBtn.textContent = tr('Copy');
    copyBtn.setAttribute('aria-label', tr('Copy message'));
    copyBtn.addEventListener('click', () => copyTextWithFeedback(turn.text, copyBtn));
    head.appendChild(copyBtn);
  }
  block.appendChild(head);
  const body = document.createElement('div');
  body.className = 'msg-text';
  body.appendChild(mdFragment(turn.text || ''));
  body.querySelectorAll('pre > code').forEach(code => {
    const pre = code.parentElement;
    const codeBlock = document.createElement('div');
    codeBlock.className = 'history-code';
    const header = document.createElement('div');
    header.className = 'code-header';
    const language = document.createElement('span');
    language.textContent = code.dataset.lang || tr('Code');
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'code-copy';
    btn.textContent = tr('Copy');
    btn.setAttribute('aria-label', tr('Copy code'));
    btn.addEventListener('click', () => copyTextWithFeedback(code.textContent, btn));
    header.append(language, btn);
    pre.replaceWith(codeBlock);
    codeBlock.append(header, pre);
  });
  if (turn.truncated) {
    const clip = document.createElement('span');
    clip.className = 'msg-clip';
    clip.textContent = tr(' …clipped');
    body.appendChild(clip);
  }
  block.appendChild(body);
  return block;
}

function renderUnsupportedChatNode(reason, canRetry) {
  const card = document.createElement('div');
  card.className = 'hist-unsupported';
  card.setAttribute('role', 'status');
  const title = document.createElement('div');
  title.className = 'hist-unsupported-title';
  title.textContent = tr(reason === 'target-changed' ? 'Reconnecting to the conversation' : 'Chat bubble mode is not supported yet');
  const desc = document.createElement('p');
  desc.className = 'hist-unsupported-desc';
  desc.textContent = tr(HISTORY_UNAVAILABLE[reason] || 'Conversation history is unavailable.');
  const actions = document.createElement('div');
  actions.className = 'hist-unsupported-actions';
  const toTerm = document.createElement('button');
  toTerm.type = 'button';
  toTerm.className = 'hist-unsupported-btn primary';
  toTerm.textContent = tr('Switch to Terminal');
  toTerm.addEventListener('click', () => showTerminalMode(true));
  actions.appendChild(toTerm);
  if (canRetry) {
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.className = 'hist-unsupported-btn';
    retry.textContent = tr('Retry');
    retry.addEventListener('click', () => openHistory());
    actions.appendChild(retry);
  }
  card.append(title, desc, actions);
  return card;
}

function buildHistoryRenderItems(shown, groupTools) {
  const items = [];
  if (history_.loading) items.push({ key: '__edge__', kind: 'edge', text: tr('Loading older…') });
  else if (history_.hasMore) items.push({ key: '__edge__', kind: 'more', text: tr('Load older turns') });
  else if (history_.fileTruncated) items.push({ key: '__edge__', kind: 'edge', text: tr('Older turns were not fetched from this host.') });
  else items.push({ key: '__edge__', kind: 'edge', text: tr('Start of the conversation.') });

  if (!shown.length) {
    items.push({ key: '__nomatch__', kind: 'edge', text: tr('No loaded turn matches that.') });
    return items;
  }

  const seenKeys = new Set(['__edge__', '__nomatch__']);
  const uniqueKey = (base, idx) => {
    let k = base;
    if (seenKeys.has(k)) k = `${base}#${idx}`;
    seenKeys.add(k);
    return k;
  };

  for (let i = 0; i < shown.length;) {
    let next = i + 1;
    if (groupTools && routineHistoryTool(shown[i])) {
      while (next < shown.length && routineHistoryTool(shown[next])) next++;
    }
    if (next - i > 1) {
      const slice = shown.slice(i, next);
      const anchor = slice[0].uuid || `idx-${i}`;
      items.push({ key: uniqueKey('group:' + anchor, i), kind: 'group', turns: slice });
    } else {
      const turn = shown[i];
      const uid = turn.uuid || `idx-${i}`;
      items.push({ key: uniqueKey('turn:' + uid, i), kind: 'turn', turn });
    }
    i = next;
  }
  return items;
}

function resolveHistoryItemNode(item, existing, lang) {
  if (item.kind === 'edge') {
    if (existing && existing.__histKind === 'edge') {
      if (existing.textContent !== item.text) existing.textContent = item.text;
      existing.__histLang = lang;
      return existing;
    }
    const edge = histEdge(item.text);
    edge.__histKey = item.key;
    edge.__histKind = 'edge';
    edge.__histLang = lang;
    return edge;
  }
  if (item.kind === 'more') {
    if (existing && existing.__histKind === 'more') {
      if (existing.textContent !== item.text) existing.textContent = item.text;
      existing.__histLang = lang;
      return existing;
    }
    const more = document.createElement('button');
    more.className = 'hist-more';
    more.textContent = item.text;
    more.addEventListener('click', loadOlderHistory);
    more.__histKey = item.key;
    more.__histKind = 'more';
    more.__histLang = lang;
    return more;
  }
  if (item.kind === 'turn') {
    if (existing && existing.__histKind === 'turn' && existing.__histLang === lang
        && existing.__histSnap && sameHistoryTurn(existing.__histSnap, item.turn)) {
      return existing;
    }
    const node = historyTurnNode(item.turn);
    node.__histKey = item.key;
    node.__histKind = 'turn';
    node.__histSnap = {...item.turn};
    node.__histLang = lang;
    return node;
  }
  if (existing && existing.__histKind === 'group' && existing.__histLang === lang
      && Array.isArray(existing.__histTurns)) {
    const prev = existing.__histTurns;
    if (prev.length === item.turns.length
        && prev.every((t, idx) => sameHistoryTurn(t, item.turns[idx]))) {
      return existing;
    }
    if (item.turns.length > prev.length
        && prev.every((t, idx) => sameHistoryTurn(t, item.turns[idx]))) {
      const nextSlice = item.turns.map(t => ({...t}));
      existing.__histTurns = nextSlice;
      if (existing.firstElementChild) updateToolGroupSummary(existing.firstElementChild, nextSlice);
      if (existing.open) {
        const rendered = existing.childElementCount - 1;
        for (let idx = rendered; idx < nextSlice.length; idx++) {
          existing.appendChild(historyToolNode(nextSlice[idx], true));
        }
      }
      return existing;
    }
  }
  const group = historyToolGroup(item.turns, 0, item.turns.length);
  group.__histKey = item.key;
  group.__histKind = 'group';
  group.__histLang = lang;
  return group;
}

function renderHistory() {
  const el = document.getElementById('historyTurns');
  const count = document.getElementById('historyCount');
  history_.pendingRender = false;
  document.getElementById('termHistory').classList.toggle('unsupported', Boolean(history_.unavailable));
  if (history_.unavailable) {
    history_.lastRenderedTurns = null;
    el.replaceChildren(renderUnsupportedChatNode(history_.unavailable, !!history_.canRetry));
    count.textContent = '';
    return;
  }
  const {turns, turnCountDelta} = mergedHistoryTurns();
  const totalCount = (history_.total || 0) + turnCountDelta;
  const needle = document.getElementById('historyFind').value.trim().toLowerCase();
  const filterSig = `${historyFilterKind}|${needle}`;
  if (filterSig !== historyLastFilterSig) {
    historyLastFilterSig = filterSig;
    historyMatchIndex = -1;
    for (const node of el.querySelectorAll('.hist-jump-focus')) node.classList.remove('hist-jump-focus');
  }
  const filtering = Boolean(needle) || historyFilterKind !== 'all';
  const shown = turns.filter(t => {
    if (historyFilterKind === 'user' && t.role !== 'user') return false;
    if (historyFilterKind === 'diff' && !t.diff) return false;
    if (historyFilterKind === 'error' && !t.error) return false;
    if (!needle) return true;
    return [t.text, t.target, t.result, t.output, t.diff]
      .filter(Boolean).join('\n').toLowerCase().includes(needle);
  });
  history_.lastRenderedTurns = filtering ? null : turns.map(t => ({...t}));
  count.textContent = filtering
    ? tr('{shown} in {loaded} loaded', {shown: shown.length, loaded: turns.length})
    : (totalCount ? tr('{loaded} of {total}', {loaded: turns.length, total: totalCount}) : '');
  if (!turns.length) {
    el.replaceChildren(histEdge(tr('This conversation has no turns yet.')));
    return;
  }
  const lang = resolvedAppLanguage();
  const items = buildHistoryRenderItems(shown, !filtering);
  const existingByKey = new Map();
  for (const child of [...el.children]) {
    if (child.__histKey) existingByKey.set(child.__histKey, child);
  }
  const desiredNodes = items.map(item => resolveHistoryItemNode(item, existingByKey.get(item.key), lang));
  const desiredSet = new Set(desiredNodes);
  for (const child of [...el.children]) {
    if (!desiredSet.has(child)) child.remove();
  }
  let cursor = el.firstChild;
  for (const node of desiredNodes) {
    if (node === cursor) {
      cursor = cursor.nextSibling;
    } else {
      el.insertBefore(node, cursor);
    }
  }
}

function histEdge(text) {
  const edge = document.createElement('div');
  edge.className = 'hist-edge';
  edge.textContent = text;
  return edge;
}
