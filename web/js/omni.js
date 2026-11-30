// ---- Omni Multi-Source UI Helpers (Herdr TUI + Herdr App / Core + Rex) -----
//
// Keeps multi-backend filtering, source badges, relative timestamps, Spaces overview,
// quick key bar, and multi-line Compose drawer cleanly separated from the core
// herdr-remote modules so existing contracts and tests stay intact.

const SOURCE_META = {
  rex: { short: 'REX', label: 'Rex', cls: 'src-rex' },
  'herdr-core': { short: 'CORE', label: 'Herdr App', cls: 'src-core' },
  herdr: { short: 'TUI', label: 'Herdr TUI', cls: 'src-tui' },
};

const SOURCE_ORDER = ['rex', 'herdr-core', 'herdr'];

let activeSource = 'all';   // 'all' | 'rex' | 'herdr-core' | 'herdr'
let activeNavMode = 'inbox'; // 'inbox' | 'spaces'

const INBOX_PREFS_KEY = 'omni_inbox';
let inboxOpenKey = null;
const inboxPins = new Set();
let inboxEscRequest = 0;
const inboxRead = new Map();
try {
  const saved = JSON.parse(localStorage.getItem(INBOX_PREFS_KEY) || '{}');
  for (const key of saved.pins || []) if (typeof key === 'string') inboxPins.add(key);
  for (const [key, at] of saved.read || []) if (typeof key === 'string' && Number.isFinite(at)) inboxRead.set(key, at);
} catch (e) {}

function inboxSession(pane) {
  if (sourceOf(pane) !== 'herdr') return undefined;
  return sessionState?.sources?.find(src => src.host === (pane.host || 'local'))?.active;
}

function inboxKey(pane) {
  const host = pane.host || 'local';
  let relay = '';
  try {
    const url = new URL(wsRelayUrl || savedUrl);
    relay = url.origin + url.pathname;
  } catch (e) {}
  return JSON.stringify([relay, host, sourceOf(pane), inboxSession(pane) || 'default', pane.pane_id]);
}

function saveInboxPrefs() {
  try {
    localStorage.setItem(INBOX_PREFS_KEY, JSON.stringify({
      pins: [...inboxPins].slice(-200), read: [...inboxRead].slice(-200),
    }));
  } catch (e) {}
}

function inboxCompletionRead(pane) {
  return inboxRead.size > 0 && inboxRead.get(inboxKey(pane)) === pane.last_active_at;
}

function inboxGroupRows(panes) {
  const pinned = [], other = [];
  for (const pane of panes) {
    const key = inboxKey(pane), pin = inboxPins.has(key), open = inboxOpenKey === key;
    const row = `<div class="inbox-row" data-inbox-row="${escapeAttr(key)}">`
      + agentCard(pane, 'herd')
      + `<button type="button" class="inbox-more" aria-expanded="${open}" aria-label="${tr(pin ? 'Agent actions (pinned)' : 'Agent actions')}" data-inbox-action="toggle">${pin ? '★' : '⋯'}</button>`
      + (open ? `<div class="inbox-actions" role="group" aria-label="${tr('Agent actions')}">`
        + `<button type="button" data-inbox-action="pin">${tr(pin ? 'Unpin' : 'Pin')}</button>`
        + (isUnseen(pane) ? `<button type="button" data-inbox-action="read">${tr('Mark read')}</button>` : '')
        + `<button type="button" class="inbox-esc" data-inbox-action="escape">${tr('Send Esc')}</button></div>` : '')
      + `</div>`;
    (pin ? pinned : other).push(row);
  }
  return pinned.join('') + other.join('');
}

function actOnInbox(key, action) {
  const pane = agents.find(a => inboxKey(a) === key);
  if (!pane) return;
  if (action === 'toggle' || action === 'reveal') {
    inboxOpenKey = action === 'reveal' || inboxOpenKey !== key ? key : null;
  } else {
    if (action === 'pin') {
      if (!inboxPins.delete(key)) inboxPins.add(key);
      saveInboxPrefs();
    } else if (action === 'read' && isUnseen(pane)) {
      inboxRead.set(key, pane.last_active_at);
      saveInboxPrefs();
    } else if (action === 'escape') {
      if (!ws || ws.readyState !== WebSocket.OPEN || switchingSession) {
        showOmniToast('Not connected. Esc was not sent.');
        return;
      }
      if (agents.some(a => a !== pane && a.pane_id === pane.pane_id && a.host !== pane.host)
          || shellPanes.some(p => p.pane_id === pane.pane_id && p.host !== pane.host)) {
        showOmniToast('More than one host uses that pane ID. Esc was not sent.');
        return;
      }
      ws.send(JSON.stringify({type: 'send_keys', pane_id: pane.pane_id, keys: ['Escape'],
        host: pane.host || 'local', session: inboxSession(pane), request_id: `inbox-esc-${++inboxEscRequest}`}));
    }
    inboxOpenKey = null;
  }
  render();
}

function sourceOf(item) {
  if (!item) return 'herdr';
  if (item.source && SOURCE_META[item.source]) return item.source;
  const id = String(item.pane_id || item.workspace_id || item.tab_id || '');
  if (id.startsWith('rex:')) return 'rex';
  if (id.startsWith('hc:')) return 'herdr-core';
  return 'herdr';
}

function sourceBadgeHtml(item, compact) {
  if (!item) return '';
  const hasExplicit = Boolean(item.source) || /^(rex|hc):/.test(String(item.pane_id || item.workspace_id || ''));
  if (!hasExplicit) return '';
  const key = sourceOf(item);
  const meta = SOURCE_META[key] || SOURCE_META.herdr;
  return `<span class="src-badge ${meta.cls}${compact ? ' compact' : ''}" title="${escapeAttr(meta.label)}">${escapeHtml(meta.short)}</span>`;
}

function formatAge(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return '';
  const diff = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  if (diff < 60) return tr('now');
  const mins = Math.floor(diff / 60);
  if (mins < 60) return tr('{count}m', {count: mins});
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return tr('{count}h', {count: hrs});
  return tr('{count}d', {count: Math.floor(hrs / 24)});
}

function cardAgeText(p) {
  return formatAge(p.last_active_at || p.last_seen_at);
}

function matchesOmniFilter(item) {
  return activeSource === 'all' || sourceOf(item) === activeSource;
}

function filteredAgents() {
  return agents.filter(matchesOmniFilter);
}

function filteredShellPanes() {
  return shellPanes.filter(matchesOmniFilter);
}

function setSourceFilter(src) {
  activeSource = SOURCE_ORDER.includes(src) ? src : 'all';
  inboxOpenKey = null;
  if (activeSource !== 'all' && activeWorkspace) {
    const space = spaces.workspaces.find(w => spaceKey(w.host, w.workspace_id) === activeWorkspace)
      || [...agents, ...shellPanes].find(p => agentWorkspaceKey(p) === activeWorkspace);
    if (space && sourceOf(space) !== activeSource) {
      activeWorkspace = null;
      activeTab = null;
      tabMapSelection = null;
    }
  }
  render();
}

function setNavMode(mode) {
  activeNavMode = mode === 'spaces' ? 'spaces' : 'inbox';
  activeWorkspace = null;
  activeTab = null;
  inboxOpenKey = null;
  tabMapSelection = null;
  render();
}


function renderOmniBar(projectCount, visibleAgents) {
  const bar = document.getElementById('omniBar');
  if (!bar) return;
  const filter = document.getElementById('sourceFilter');
  const sources = new Set([...agents, ...shellPanes, ...spaces.workspaces].map(sourceOf));
  filter.hidden = activeSource === 'all' && !sources.has('rex') && !sources.has('herdr-core');
  filter.value = activeSource;
  for (const option of filter.options) {
    option.hidden = option.value !== 'all' && option.value !== activeSource && !sources.has(option.value);
  }

  // Update Inbox / Spaces mode tabs and urgent badge.
  const needsCount = visibleAgents.filter(a => bucketOf(a) === 'needs').length;
  const inboxBtn = document.getElementById('navModeInbox');
  const spacesBtn = document.getElementById('navModeSpaces');
  if (inboxBtn) {
    inboxBtn.setAttribute('aria-pressed', String(activeNavMode === 'inbox' && !activeWorkspace));
    const badge = inboxBtn.querySelector('.mode-badge');
    if (badge) {
      badge.textContent = needsCount ? String(needsCount) : '';
      badge.style.display = needsCount ? '' : 'none';
    }
  }
  if (spacesBtn) {
    spacesBtn.setAttribute('aria-pressed', String(activeNavMode === 'spaces' || Boolean(activeWorkspace)));
    const countEl = spacesBtn.querySelector('.mode-count');
    if (countEl) countEl.textContent = projectCount || '';
  }
}

function spaceDirectoryRows(rows, visiblePanes) {
  const records = new Map(spaces.workspaces.map(w => [spaceKey(w.host, w.workspace_id), w]));
  const bySpace = new Map();
  for (const pane of visiblePanes) {
    const key = agentWorkspaceKey(pane);
    if (!bySpace.has(key)) bySpace.set(key, []);
    bySpace.get(key).push(pane);
  }
  const results = [];
  for (const row of rows) {
    const panes = bySpace.get(row.key) || [];
    const space = records.get(row.key) || panes[0];
    if (activeSource !== 'all' && sourceOf(space) !== activeSource) continue;
    results.push({row, space, members: panes.filter(p => p.agent)});
  }
  return results;
}

function renderSpacesDirectory(projects) {
  if (!projects.length) return `<div class="empty">${tr('No matching spaces or terminals.')}</div>`;
  return `<div class="spaces-directory">${projects.map(({row, space, members}) => {
    const worst = worstTriage(members);
    const needs = members.filter(a => a.status === 'blocked').length;
    const live = members.filter(a => a.status === 'working').length;
    return `<button type="button" class="space-group-head" data-ws-key="${escapeAttr(row.key)}" data-ws-name="${escapeAttr(row.name)}">`
      + (worst ? `<span class="dot" style="background:${TRIAGE_COLOR[worst]}" aria-hidden="true"></span>` : '')
      + sourceBadgeHtml(space)
      + `<span class="space-group-name">${escapeHtml(row.name)}</span>`
      + (row.host !== 'local' ? `<span class="pane-host">@${escapeHtml(row.host)}</span>` : '')
      + `<span class="space-group-stats">`
      + (needs ? `<span class="stat-pill stat-needs">${tr('{count} needs', {count: needs})}</span>` : '')
      + (live ? `<span class="stat-pill stat-working">${tr('{count} live', {count: live})}</span>` : '')
      + `</span><span class="space-chevron" aria-hidden="true">›</span></button>`;
  }).join('')}</div>`;
}

// ---- Multi-line Compose Drawer (Herdr Mobile inspired) ---------------------

function toggleComposeDrawer(forceOpen) {
  const drawer = document.getElementById('composeDrawer');
  const btn = document.getElementById('composeToggleBtn');
  if (!drawer) return;
  const open = typeof forceOpen === 'boolean' ? forceOpen : drawer.style.display === 'none';
  drawer.style.display = open ? 'flex' : 'none';
  if (btn) btn.setAttribute('aria-pressed', String(open));
  if (typeof positionHistoryPanel === 'function') positionHistoryPanel();
  if (!open && voiceActive) voiceRec?.abort();
  if (open) {
    showDock(null);
    const area = replyEditor('compose');
    const inline = replyEditor('inline');
    if (!area.value && inline.value && replyReceipts.get(replyTarget?.key)?.phase !== 'sending') {
      area.value = inline.value;
      inline.value = '';
      rememberReplyDraft('inline');
      rememberReplyDraft('compose');
    }
    area.focus();
  }
}

function hideComposeDrawer() {
  toggleComposeDrawer(false);
}

function clearComposeDraft() {
  replyEditor('compose').value = '';
  rememberReplyDraft('compose');
}

function updateTermSourceBadge(pane) {
  const el = document.getElementById('termSourceBadge');
  if (!el) return;
  if (!pane) {
    el.style.display = 'none';
    el.className = 'src-badge';
    el.textContent = '';
    return;
  }
  const key = sourceOf(pane);
  const meta = SOURCE_META[key] || SOURCE_META.herdr;
  const hasExplicit = Boolean(pane.source) || /^(rex|hc):/.test(String(pane.pane_id || ''));
  if (!hasExplicit) {
    el.style.display = 'none';
    return;
  }
  el.className = `src-badge ${meta.cls}`;
  el.textContent = meta.short;
  el.title = meta.label;
  el.style.display = 'inline-flex';
}

// ---- Terminal Display Controls -------------------------------------------

const TERM_LAYOUT_KEY = 'omni_terminal_layout';
const CORE_TERM_LAYOUT_KEY = 'omni_core_terminal_layout';
const TERM_LAYOUTS = ['auto', 'original', 'reading'];
const TERM_SIZE_KEY = 'omni_term_size';
const TERM_KEYS = [
  ['Escape', 'Esc'], ['Tab', 'Tab'], ['ctrl+c', 'Ctrl+C'], ['Up', '↑', 'Up arrow'],
  ['Down', '↓', 'Down arrow'], ['Enter', '⏎', 'Enter'], ['Left', '←', 'Left arrow'],
  ['Right', '→', 'Right arrow'], ['PageUp', 'PgUp'], ['PageDown', 'PgDn'],
  ['Home', 'Home'], ['End', 'End'],
];
const TERM_KEYS_DEFAULT = TERM_KEYS.slice(0, 6).map(([key]) => key);
const TERM_KEYS_PREF = 'omni_quick_keys';
let chosenQuickKeys = new Set(TERM_KEYS_DEFAULT);

function renderQuickKeys() {
  const strip = document.getElementById('quickKeyStrip');
  const keys = [];
  for (const [key, label, accessible = label] of TERM_KEYS) {
    if (!chosenQuickKeys.has(key)) continue;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = key === 'ctrl+c' ? 'qk-btn qk-danger' : 'qk-btn';
    btn.setAttribute('aria-label', tr(accessible));
    btn.textContent = label;
    btn.addEventListener('click', () => sendKey(key));
    keys.push(btn);
  }
  strip.replaceChildren(...keys);
  strip.hidden = !keys.length;
}

function saveQuickKeys() {
  try { localStorage.setItem(TERM_KEYS_PREF, JSON.stringify([...chosenQuickKeys])); } catch (e) {}
  renderQuickKeys();
}

function resetQuickKeys() {
  chosenQuickKeys = new Set(TERM_KEYS_DEFAULT);
  for (const input of document.querySelectorAll('#quickKeyChoices input')) {
    input.checked = chosenQuickKeys.has(input.value);
  }
  saveQuickKeys();
}

function initQuickKeys() {
  const choices = document.getElementById('quickKeyChoices');
  for (const [key, label, accessible = label] of TERM_KEYS) {
    const option = document.createElement('label');
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.value = key;
    input.checked = chosenQuickKeys.has(key);
    input.addEventListener('change', () => {
      if (input.checked) chosenQuickKeys.add(key);
      else chosenQuickKeys.delete(key);
      saveQuickKeys();
    });
    const caption = document.createElement('span');
    caption.dataset.i18n = accessible;
    caption.textContent = tr(accessible);
    option.append(input, caption);
    choices.appendChild(option);
  }
  renderQuickKeys();
}

function closeTermDisplay() {
  document.getElementById('termDisplay').open = false;
}
let termLayout = 'auto';
let coreTermLayout = null;
let termFontPx = null;

try {
  const layout = localStorage.getItem(TERM_LAYOUT_KEY);
  if (TERM_LAYOUTS.includes(layout)) termLayout = layout;
  else {
    // The old switch was global. Keep an explicit choice without carrying over its default.
    const wrap = localStorage.getItem('omni_term_wrap');
    if (wrap === '0') termLayout = 'original';
    else if (wrap === '1') termLayout = 'reading';
  }
  const coreLayout = localStorage.getItem(CORE_TERM_LAYOUT_KEY);
  if (TERM_LAYOUTS.includes(coreLayout)) coreTermLayout = coreLayout;
  const savedPx = parseFloat(localStorage.getItem(TERM_SIZE_KEY) || '');
  if (savedPx >= 10 && savedPx <= 18) termFontPx = savedPx;
  const keys = JSON.parse(localStorage.getItem(TERM_KEYS_PREF) || 'null');
  if (Array.isArray(keys)) chosenQuickKeys = new Set(keys);
} catch (e) {}

function terminalLayoutFor(pane) {
  return sourceOf(pane) === 'herdr-core' ? (coreTermLayout || termLayout) : termLayout;
}

function terminalShouldWrap(pane = paneById(activePane)) {
  if (isLiveConversation()) return true;
  const layout = terminalLayoutFor(pane);
  if (layout !== 'auto') return layout === 'reading';
  return !pane?.agent || /^(?:agy|antigravity(?:[ _-]cli)?)$/i.test(pane.agent);
}

function applyTerminalLayout(pane = paneById(activePane)) {
  const el = document.getElementById('termContent');
  const wrapped = terminalShouldWrap(pane);
  const changed = wrapped !== el.classList.contains('wrapped');
  if (changed) {
    el.classList.toggle('wrapped', wrapped);
    el.scrollLeft = 0;
  }
  const layout = terminalLayoutFor(pane);
  for (const button of document.querySelectorAll('#termDisplay [data-term-layout]')) {
    const pressed = String(button.dataset.termLayout === layout);
    if (button.getAttribute('aria-pressed') !== pressed) button.setAttribute('aria-pressed', pressed);
  }
  const hint = document.getElementById('termLayoutHint');
  const text = tr(wrapped ? 'Lines wrap to fit the screen.' : 'Swipe sideways to see all columns.');
  if (hint.textContent !== text) hint.textContent = text;
  const core = pane && sourceOf(pane) === 'herdr-core';
  const bar = document.getElementById('coreScreenBar');
  bar.hidden = !core;
  if (core) {
    const title = tr(pane.agent ? 'Live terminal screen' : 'Terminal output');
    const caption = document.getElementById('coreScreenLabel');
    if (caption.textContent !== title) caption.textContent = title;
    const button = document.getElementById('coreScreenLayout');
    button.dataset.nextLayout = wrapped ? 'original' : 'reading';
    const action = tr(wrapped ? 'Original layout' : 'Phone reading');
    if (button.textContent !== action) button.textContent = action;
  }
  return changed;
}

function refreshForLayoutChange(pane) {
  if (!applyTerminalLayout(pane)) return;
  resetPaneReadWindow();  // A slow response for the other layout must not repaint this one.
  if (paneContentMode() === 'terminal') refreshPane();
}

function applyTermDisplayPrefs() {
  applyTerminalLayout();
  const el = document.getElementById('termContent');
  if (termFontPx !== null) el.style.setProperty('--term-size', `${termFontPx}px`);
  document.getElementById('termFontValue').textContent = getComputedStyle(el).fontSize;
}

function setTerminalLayout(layout) {
  const pane = paneById(activePane);
  if (!TERM_LAYOUTS.includes(layout) || layout === terminalLayoutFor(pane)) return;
  const core = sourceOf(pane) === 'herdr-core';
  if (core) coreTermLayout = layout; else termLayout = layout;
  try { localStorage.setItem(core ? CORE_TERM_LAYOUT_KEY : TERM_LAYOUT_KEY, layout); } catch (e) {}
  hideSearch();  // Search keeps a DOM snapshot of the previous representation.
  refreshForLayoutChange(pane);
}

function stepTermFontSize(delta) {
  const size = parseFloat(getComputedStyle(document.getElementById('termContent')).fontSize);
  termFontPx = Math.max(10, Math.min(18, Math.round((size + delta) * 2) / 2));
  try { localStorage.setItem(TERM_SIZE_KEY, String(termFontPx)); } catch (e) {}
  applyTermDisplayPrefs();
}

document.addEventListener('DOMContentLoaded', applyTermDisplayPrefs);
applyTermDisplayPrefs();

// ---- Native App Polish: Toast, Copy, Scroll FAB, Voice, Gestures, Prefs ----

const PREF_CHAT_KEY = 'omni_prefer_chat';
const PREF_COMPACT_KEY = 'omni_compact_header';
let preferChatView = true;
let compactTermHeader = true;
let _toastTimer = null;

try {
  preferChatView = localStorage.getItem(PREF_CHAT_KEY) !== '0';
  compactTermHeader = localStorage.getItem(PREF_COMPACT_KEY) !== '0';
} catch (e) {}

function showOmniToast(message) {
  const el = document.getElementById('omniToast');
  if (!el || !message) return;
  el.textContent = message;
  el.style.display = 'block';
  el.classList.add('show');
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => {
    el.classList.remove('show');
    setTimeout(() => { el.style.display = 'none'; }, 180);
  }, 1800);
}

function copyTextWithFeedback(text, btn) {
  const done = () => {
    if (btn) {
      const orig = btn.textContent;
      btn.textContent = tr('Copied ✓');
      btn.classList.add('copied');
      setTimeout(() => { btn.textContent = orig; btn.classList.remove('copied'); }, 1400);
    }
    showOmniToast(tr('Copied to clipboard'));
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text, done));
  } else {
    fallbackCopy(text, done);
  }
}

function fallbackCopy(text, onDone) {
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.cssText = 'position:fixed;opacity:0;left:-9999px';
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand('copy'); onDone(); } catch (e) {}
  ta.remove();
}

function applyNativePrefs() {
  document.body.classList.toggle('compact-term', compactTermHeader);
  const chatBtn = document.getElementById('prefChatToggle');
  if (chatBtn) {
    chatBtn.setAttribute('aria-checked', String(preferChatView));
    chatBtn.textContent = tr(preferChatView ? 'On' : 'Off');
  }
  const compactBtn = document.getElementById('prefCompactToggle');
  if (compactBtn) {
    compactBtn.setAttribute('aria-checked', String(compactTermHeader));
    compactBtn.textContent = tr(compactTermHeader ? 'On' : 'Off');
  }
}

function togglePreferChat() {
  preferChatView = !preferChatView;
  try { localStorage.setItem(PREF_CHAT_KEY, preferChatView ? '1' : '0'); } catch (e) {}
  applyNativePrefs();
}

function toggleCompactHeader() {
  compactTermHeader = !compactTermHeader;
  try { localStorage.setItem(PREF_COMPACT_KEY, compactTermHeader ? '1' : '0'); } catch (e) {}
  applyNativePrefs();
  if (typeof positionHistoryPanel === 'function') positionHistoryPanel();
}

// Floating scroll-to-bottom FAB for both Terminal and Chat views
function activeScrollContainer() {
  const hist = document.getElementById('termHistory');
  if (hist && hist.style.display !== 'none') return document.getElementById('historyContent');
  return document.getElementById('termContent');
}

function updateScrollFab() {
  const fab = document.getElementById('scrollBottomFab');
  const view = document.getElementById('terminalView');
  if (!fab || !view || !view.classList.contains('active')) {
    if (fab) fab.style.display = 'none';
    return;
  }
  const scroller = activeScrollContainer();
  if (!scroller) { fab.style.display = 'none'; return; }
  const gap = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
  fab.style.display = gap > 120 ? 'flex' : 'none';
}

function scrollToBottomNow() {
  const scroller = activeScrollContainer();
  if (!scroller) return;
  scroller.scrollTo({ top: scroller.scrollHeight, behavior: 'smooth' });
  const hist = document.getElementById('termHistory');
  if (!hist || hist.style.display === 'none') {
    userScrolledUp = false;
    if (typeof paneFollowing !== 'undefined' && !paneFollowing && typeof followPane === 'function') {
      followPane();
    }
  }
  setTimeout(updateScrollFab, 250);
}

// Voice dictation in Compose drawer (Web Speech API, Herdr Mobile inspired)
let voiceRec = null;
let voiceActive = false;

function initVoiceButton() {
  const btn = document.getElementById('composeVoiceBtn');
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (btn && SR) btn.style.display = 'inline-flex';
}

function toggleVoiceInput() {
  const btn = document.getElementById('composeVoiceBtn');
  const area = document.getElementById('composeInput');
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR || !area) return;
  if (voiceActive && voiceRec) {
    voiceRec.stop();
    return;
  }
  const rec = new SR();
  const target = replyTarget;
  rec.lang = resolvedAppLanguage();
  rec.continuous = true;
  rec.interimResults = false;
  voiceRec = rec;
  voiceActive = true;
  if (btn) { btn.setAttribute('aria-pressed', 'true'); btn.textContent = tr('⏹ Stop'); }
  rec.onresult = (e) => {
    if (replyTarget !== target || document.getElementById('composeDrawer').style.display === 'none') return;
    let added = '';
    for (let i = e.resultIndex; i < e.results.length; i++) {
      if (e.results[i].isFinal) added += e.results[i][0].transcript;
    }
    if (added) {
      area.value = area.value ? `${area.value.trimEnd()} ${added.trim()}` : added.trim();
      rememberReplyDraft('compose');
    }
  };
  rec.onerror = () => { showOmniToast(tr('Voice dictation unavailable')); };
  rec.onend = () => {
    voiceActive = false;
    if (btn) { btn.setAttribute('aria-pressed', 'false'); btn.textContent = tr('🎤 Dictate'); }
  };
  try { rec.start(); } catch (e) { voiceActive = false; }
}

// Native mobile gestures:
// 1. Left-edge swipe right in terminalView -> back to list
// 2. Swipe left/right on .term-header -> switch sibling pane
// 3. Side swipes on Inbox rows reveal actions; they never send terminal input.
function stepSiblingPane(delta) {
  const list = tabPanes(paneById(activePane));
  if (list.length < 2) return;
  const idx = list.findIndex(p => p.pane_id === activePane);
  if (idx < 0) return;
  const next = list[(idx + delta + list.length) % list.length];
  if (openTabPane(next)) showOmniToast(paneChipName(next));
}

function initNativeGestures() {
  const termView = document.getElementById('terminalView');
  const header = termView.querySelector('.term-header');
  let swipe = null;
  termView.addEventListener('touchstart', e => {
    swipe = null;
    if (e.touches.length !== 1 || !activePane) return;
    const t = e.touches[0];
    const edge = t.clientX <= 28;
    const control = e.target.closest('button, input, textarea, summary, a, [contenteditable]');
    if (control && !(edge && control.matches('.term-header .back'))) return;
    if (edge || header.contains(e.target)) {
      swipe = {edge, pane: activePane, finger: t.identifier, x: t.clientX, y: t.clientY};
    }
  }, {passive: true});
  termView.addEventListener('touchcancel', () => { swipe = null; }, {passive: true});
  termView.addEventListener('touchend', e => {
    const start = swipe;
    swipe = null;
    if (!start || start.pane !== activePane || e.touches.length) return;
    const t = Array.from(e.changedTouches).find(t => t.identifier === start.finger);
    if (!t) return;
    const dx = t.clientX - start.x, dy = Math.abs(t.clientY - start.y);
    if (start.edge ? dx <= 68 || dy >= 48 : Math.abs(dx) <= 56 || dy >= 36) return;
    if (selectionInside(termView)) return;
    if (e.cancelable) e.preventDefault();
    if (start.edge) closeTerminal();
    else stepSiblingPane(dx < 0 ? 1 : -1);
  }, {passive: false});

  const listEl = document.getElementById('agents');
  let cardStart = null;
  listEl.addEventListener('click', e => {
    const action = e.target.closest('[data-inbox-action]');
    if (!action) return;
    actOnInbox(action.closest('[data-inbox-row]').dataset.inboxRow, action.dataset.inboxAction);
  });
  listEl.addEventListener('touchstart', e => {
    const row = e.target.closest('[data-inbox-row]');
    cardStart = null;
    if (!row || e.touches.length !== 1 || e.target.closest('[data-inbox-action]')) return;
    const t = e.touches[0];
    cardStart = {x: t.clientX, y: t.clientY, key: row.dataset.inboxRow};
  }, {passive: true});
  listEl.addEventListener('touchcancel', () => { cardStart = null; }, {passive: true});
  listEl.addEventListener('touchend', e => {
    const start = cardStart;
    cardStart = null;
    if (!start || e.touches.length || !e.changedTouches.length) return;
    const t = e.changedTouches[0];
    if (Math.abs(t.clientX - start.x) > 70 && Math.abs(t.clientY - start.y) < 35) {
      if (e.cancelable) e.preventDefault();
      actOnInbox(start.key, 'reveal');
    }
  }, {passive: false});

  for (const id of ['termDisplay', 'termPanePicker']) {
    const details = document.getElementById(id);
    document.addEventListener('click', e => {
      if (details.open && !details.contains(e.target)) details.open = false;
    });
    details.addEventListener('keydown', e => {
      if (e.key !== 'Escape' || !details.open) return;
      details.open = false;
      details.querySelector('summary').focus();
    });
  }

  const tc = document.getElementById('termContent');
  const hc = document.getElementById('historyContent');
  if (tc) tc.addEventListener('scroll', updateScrollFab, { passive: true });
  if (hc) hc.addEventListener('scroll', updateScrollFab, { passive: true });
}

document.addEventListener('DOMContentLoaded', () => {
  applyNativePrefs();
  initQuickKeys();
  initVoiceButton();
  initTermPanePicker();
  initNativeGestures();
});
applyNativePrefs();
