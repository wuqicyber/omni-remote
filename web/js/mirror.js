// ---- the mirror's reconciler -------------------------------------------------------------------
//
// Measured in chromium, on every way there is to update text under a selection:
//
//   el.replaceChildren(...)  -> every range inside collapses to (el, 0)
//   node.data = next         -> every range inside collapses to (node, 0)   [spec: replaceData]
//   node.appendData(extra)   -> ranges are untouched
//
// So a node cannot be rewritten without moving what is anchored in it, and what decides whether the
// reader notices is the BLAST RADIUS. `ansiFragment` emits one span per styled RUN and a run spans
// newlines, so a pane with no colour in it is ONE text node holding the whole buffer: a change on
// the last line moved a caret sitting on line 3 to the top of the output. That is the reported bug.
// A touch drag leaves a CARET behind -- and the freeze deliberately ignores carets, because
// freezing on the collapsed range every tap leaves behind would stop the mirror for good -- so the
// tick rebuilt the buffer, the caret came back at (el, 0), and the reader's next drag highlighted
// the FIRST LINE. Collie polls the same mirror every few seconds with no selection code at all,
// because React renders one keyed node per line: a change on line 7 never touches line 3's node.
//
// So the mirror is a line per span from here on, and an update is a reconcile:
//   - identical content              -> no DOM at all (most ticks: an idle pane repeats itself)
//   - the buffer scrolled by k lines -> the lines that stayed keep their NODES (mirrorShift)
//   - a line that only grew          -> appendData, the one range-safe mutation
//   - a line rewritten              -> that LINE rebuilds; the rest of the buffer is not touched
//
// The newline between two lines is a text node BETWEEN the spans rather than inside one, so
// `el.textContent` is byte-identical to the old flat render -- doSearch counts offsets in it.

const TERM_RULE_LINE_RE = /^(?=.*[─━═┄┅┈┉╌╍▔▁\-=_])[ \t\u2500-\u257f\u2581\u2594+\-=_]{4,}$/;
const TERM_BOX_RULE_RE = /^([ \t]*[╭╰┌└├╞╟╔╚╠][─━═]{2,})([╮╯┐┘┤╡╢╗╝╣][ \t]*)$/;
const TERM_TITLED_RULE_RE = /^([ \t]*[╭╰┌└├╞╟╔╚╠]?[─━═]{3,}[ \t]*)(\S.*?)([ \t]*[─━═]+)([╮╯┐┘┤╡╢╗╝╣]?[ \t]*)$/;
const TERM_FRAME_PAD_RE = /^([ \t]*[│┃║](?:.*?\S)?)([ \t]{3,})([│┃║][ \t]*)$/;
const TERM_COL_PAD_RE = /^(.+?\S)([ \t]{5,})([│┃║](?:.*?\S)?)([ \t]*)$/;
const TERM_TRAILING_PAD_RE = /^(.*?\S)([ \t]{3,})$/;
const TERM_BLANK_PAD_RE = /^[ \t]{4,}$/;
const TERM_BOX_PARTS = ['term-rule-tail', 'term-right-rail'];
const TERM_TITLE_PARTS = ['term-rule-lead', 'term-rule-title', ...TERM_BOX_PARTS];
const TERM_FRAME_PARTS = ['term-frame-body', 'term-frame-pad', 'term-right-rail'];
const TERM_COL_PARTS = ['term-col-left', 'term-frame-pad', 'term-col-right', 'term-trailing-pad'];
const TERM_TRAILING_PARTS = ['term-line-body', 'term-trailing-pad'];

// Split at display boundaries, not ANSI boundaries. Preserve all text (including the rails)
// for search and copying, and keep the original ANSI styles on both sides of each split.
function segmentTermLine(line, parts, classes) {
  line.classList.add('term-segmented');
  const segments = parts.map((_, i) => {
    const span = document.createElement('span');
    span.className = classes[i];
    return span;
  });
  let offset = 0, index = 0, end = parts[0].length;
  for (const run of [...line.childNodes]) {
    const text = run.textContent;
    for (let start = 0; start < text.length;) {
      const next = Math.min(text.length, end - offset);
      if (!start && next === text.length) {
        segments[index].appendChild(run);
      } else {
        const piece = run.cloneNode(false);
        piece.textContent = text.slice(start, next);
        segments[index].appendChild(piece);
      }
      if (offset + next === end && ++index < parts.length) end += parts[index].length;
      start = next;
    }
    offset += text.length;
  }
  line.replaceChildren(...segments);
}

function tagTermLine(line) {
  const text = line.textContent;
  if (TERM_RULE_LINE_RE.test(text)) {
    line.classList.add('term-rule');
    const box = TERM_BOX_RULE_RE.exec(text);
    if (box) {
      line.classList.add('term-box-rule');
      segmentTermLine(line, box.slice(1), TERM_BOX_PARTS);
    }
  } else {
    const title = TERM_TITLED_RULE_RE.exec(text);
    if (title) {
      line.classList.add('term-rule', 'term-titled-rule');
      segmentTermLine(line, title.slice(1), TERM_TITLE_PARTS);
    } else {
      const frame = TERM_FRAME_PAD_RE.exec(text);
      if (frame) {
        line.classList.add('term-framed-line');
        segmentTermLine(line, frame.slice(1), TERM_FRAME_PARTS);
      } else {
        const col = TERM_COL_PAD_RE.exec(text);
        if (col) {
          line.classList.add('term-col-line');
          segmentTermLine(line, col.slice(1), TERM_COL_PARTS);
        } else {
          const tail = TERM_TRAILING_PAD_RE.exec(text);
          if (tail) {
            line.classList.add('term-padded-line');
            segmentTermLine(line, tail.slice(1), TERM_TRAILING_PARTS);
          } else if (TERM_BLANK_PAD_RE.test(text)) {
            line.classList.add('term-blank-pad');
          }
        }
      }
    }
  }
  return line;
}

function mirrorLineNodes(content) {
  const lines = [];
  let line = document.createElement('span');
  line.className = 'term-line';
  // Snapshotted, because appendChild MOVES a node out of the live NodeList being walked.
  for (const run of [...ansiFragment(content).childNodes]) {
    const text = run.textContent;
    // A run that does not straddle a newline -- almost all of them -- is adopted whole rather than
    // cloned. Measured on a 1000-line coloured buffer, that is the difference between building 5000
    // nodes a tick and 3000.
    if (!text.includes('\n')) { line.appendChild(run); continue; }
    const parts = text.split('\n');
    for (let i = 0; i < parts.length; i++) {
      if (i > 0) {
        lines.push(tagTermLine(line));
        line = document.createElement('span');
        line.className = 'term-line';
      }
      if (!parts[i]) continue;
      const piece = run.cloneNode(false);   // same tag, same inline style, no children
      piece.textContent = parts[i];
      line.appendChild(piece);
    }
  }
  lines.push(tagTermLine(line));
  return lines;
}
// Same run, meaning the same box with the same styling -- its TEXT is compared separately, because
// text is the part that can sometimes be healed instead of replaced.
function mirrorSameRun(a, b) {
  return a.nodeName === b.nodeName
    && (a.nodeType !== 1 || a.getAttribute('style') === b.getAttribute('style'));
}

function mirrorTextNode(node) {
  if (node.nodeType === 3) return node;
  return node.childNodes.length === 1 && node.firstChild.nodeType === 3 ? node.firstChild : null;
}

// Keep text nodes in individual segments when padding or rails change.
function mirrorPatchLine(line, want) {
  if (line.className !== want.className || line.children.length !== want.children.length) {
    line.className = want.className;
    line.replaceChildren(...want.childNodes);
    return true;
  }
  if (!line.classList.contains('term-segmented')) {
    return mirrorPatchRuns(line, want);
  }
  let changed = false;
  for (let i = 0; i < want.children.length; i++) {
    if (mirrorPatchRuns(line.children[i], want.children[i])) changed = true;
  }
  return changed;
}

function mirrorPatchRuns(line, want) {
  const have = [...line.childNodes], next = [...want.childNodes];
  let i = 0, changed = false;
  for (; i < have.length && i < next.length; i++) {
    const a = have[i], b = next[i];
    if (!mirrorSameRun(a, b)) break;
    const was = a.textContent, now = b.textContent;
    if (was === now) continue;
    const text = mirrorTextNode(a);
    if (!text || !now.startsWith(was)) break;
    text.appendData(now.slice(was.length));
    changed = true;
  }
  if (i < have.length) {
    line.replaceChildren(...next);
    return true;
  }
  for (; i < next.length; i++) { line.appendChild(next[i]); changed = true; }
  return changed;
}

// How far the buffer scrolled between two reads, or 0. A terminal that printed k lines reports the
// same text k rows up, and every line that stayed is a node that can stay with it -- which is the
// only way a range survives a pane that is actually working. Verified in FULL before it is acted on,
// since a wrong k would delete lines that are still on screen, and capped because a jump of more
// than a screenful is a repaint rather than a scroll.
const MIRROR_SHIFT_MAX = 64;
function mirrorShift(have, want) {
  if (have.length !== want.length) return 0;
  for (let k = 1; k <= Math.min(MIRROR_SHIFT_MAX, have.length - 1); k++) {
    let all = true;
    for (let i = 0; i + k < have.length; i++) {
      if (have[i + k] !== want[i]) { all = false; break; }
    }
    if (all) return k;
  }
  return 0;
}

// A caret in a line that is about to be deleted is DROPPED, not left to fall back to (el, 0) --
// which is precisely where the reader's next drag would extend from, highlighting the first line of
// the output. Only ever a caret: a real selection stops the whole patch before it starts.
function mirrorDropCaretIn(node) {
  const sel = window.getSelection && window.getSelection();
  if (!sel || !sel.rangeCount || !sel.isCollapsed) return;
  if (node.contains(sel.anchorNode)) sel.removeAllRanges();
}

// Returns whether anything changed, because the scroll fix-up above -- which pins an unscrolled
// mirror to the bottom -- is only owed on a change.
function mirrorPatch(el, content) {
  if (el.__mirror === content) return false;
  const want = mirrorLineNodes(content);
  const lines = [...el.children];
  // n spans with the n-1 newlines between them is the structure this function builds. Anything else
  // -- the initial "Loading…", a search rewrite, a pane opened before any of this ran -- is built
  // from scratch rather than reconciled against.
  if (el.__mirror == null || !lines.length || el.childNodes.length !== 2 * lines.length - 1) {
    el.__mirror = content;
    const flat = [];
    want.forEach((node, i) => { if (i) flat.push(document.createTextNode('\n')); flat.push(node); });
    el.replaceChildren(...flat);
    return true;
  }
  el.__mirror = content;
  let changed = false;
  const shift = mirrorShift(lines.map(l => l.textContent), want.map(l => l.textContent));
  for (let i = 0; i < shift; i++) {
    const gap = lines[i].nextSibling;          // the newline that followed it
    mirrorDropCaretIn(lines[i]);
    lines[i].remove();
    if (gap && gap.nodeType === 3) gap.remove();
    changed = true;
  }
  lines.splice(0, shift);
  const shared = Math.min(lines.length, want.length);
  for (let i = 0; i < shared; i++) if (mirrorPatchLine(lines[i], want[i])) changed = true;
  for (let i = lines.length - 1; i >= want.length; i--) {
    const gap = lines[i].previousSibling;
    mirrorDropCaretIn(lines[i]);
    lines[i].remove();
    if (gap && gap.nodeType === 3) gap.remove();
    changed = true;
  }
  for (let i = lines.length; i < want.length; i++) {
    if (el.childNodes.length) el.appendChild(document.createTextNode('\n'));
    el.appendChild(want[i]);
    changed = true;
  }
  return changed;
}

// The interval's whole body, named so the rule can be measured rather than read. The read is not
// even sent while a selection is held: it would cost the relay a herdr call -- an SSH round trip
// for a remote host -- to fetch content this tick has already decided it may not render.
function mirrorTick() {
  if (document.visibilityState === 'hidden' || relayConnection === 'syncing') return;
  // When Chat/History is visible, keep it live-synced silently instead of letting it go stale.
  const histPanel = document.getElementById('termHistory');
  if (histPanel && histPanel.style.display !== 'none') {
    if (history_.unsupportedPanel) return;
    const findInput = document.getElementById('historyFind');
    const filtering = findInput && findInput.value.trim();
    if (!filtering && !selectionInside(document.getElementById('historyContent'))) {
      loadHistory(null, true);
    }
    return;
  }
  // History does not change under you. Once the reader has paged back, the live screen is no
  // longer what is on display, so there is nothing for a tick to keep up to date.
  if (!paneFollowing) return;
  if (selectionInside(document.getElementById('termContent'))) return;
  refreshPane();
}

function closeTerminal() { navClose('terminal', hideTerminal); }

function hideTerminal() {
  activePane = null; clearInterval(refreshInterval);
  activateReplyPane(null);
  if (typeof hideComposeDrawer === 'function') hideComposeDrawer();
  closeTermDisplay();
  closeTermPanePicker();
  hideHistory();
  resetPaneSync();
  setSessionViewVisible(false);
  document.getElementById('agentListView').style.display = '';
}

// The mirror's scrollback window. herdr clamps pane.read at ~1000 lines and doesn't say so --
// 1000, 1500 and 5000 all come back with the same 1000 rows -- so the old 5000 ceiling only ever
// bought bigger requests that fetched nothing new.
const PANE_LINES_BASE = 200, PANE_LINES_STEP = 400, PANE_LINES_MAX = 1000;
let paneLines = PANE_LINES_BASE;

// How deep a scrollback read on the open pane could ever go (relay: `scrollback`, from herdr's
// scroll.max_offset_from_bottom). 0 means herdr retained nothing behind the viewport, so "load
// older" can never return a line it doesn't already have. undefined means an older relay that
// doesn't report it: stay permissive.
//
// This is NOT a way to tell an agent pane from a terminal, and the mirror must not read it as one.
// It used to: an agent TUI runs on the alternate screen, so every agent pane herdr 0.8.0 reported
// answered 0, and the read source was picked off that. On 0.8.2 the number is not even stable for
// one pane: an earlier measurement on this host had 9 of 10 agent panes reporting a ring (151, 434,
// 594, 938, 1262, 1267, 1400, 1662, 8439), a later one had all 9 reporting 0 -- same host, same
// herdr, and w5:p1 is in both sets.
function paneScrollback() {
  const a = paneById(activePane);
  return a ? a.scrollback : undefined;
}
function canLoadMore() {
  if (paneScrollback() === 0) return false;
  return paneLines < PANE_LINES_MAX;
}
// Following the live screen, as opposed to holding a page of scrollback the reader asked for.
// Only this mode auto-refreshes -- see mirrorTick.
let paneFollowing = true;
// A read ID serves two purposes: older representations (Wrap, scrollback window,
// pane or socket) can't repaint this one, and late replies after a newer frame
// was accepted aren't applied. A newer request alone doesn't invalidate a slow read.
let paneReadSequence = 0;
let paneReadFloor = 1;
let paneReadView = null;

function resetPaneReadWindow() {
  paneReadFloor = paneReadSequence + 1;
  paneReadView = null;
}

function displayedPaneRevision(el) {
  return el.__mirror != null && el.__paneTag?.view === paneReadView ? el.__paneTag.revision : undefined;
}

function refreshPane() {
  if (!ws || ws.readyState !== WebSocket.OPEN || !activePane
      || relayConnection === 'syncing' || switchingSession) return;
  // Core agents use a non-interactive screen capture; text history may make the
  // native app scroll. Other panes can keep their ordinary scrollback read.
  const pane = paneById(activePane);
  const source = pane?.agent && sourceOf(pane) === 'herdr-core' ? 'visible'
    : terminalShouldWrap(pane) ? 'recent-unwrapped' : 'recent';
  const view = `${activePane}|${source}|${paneLines}`;
  if (view !== paneReadView) {
    resetPaneReadWindow();
    paneReadView = view;
  }
  const revision = displayedPaneRevision(document.getElementById('termContent'));
  const request = {
    type: 'read_pane',
    pane_id: activePane,
    lines: paneLines,
    format: 'ansi',
    source,
    read_id: ++paneReadSequence,
    if_revision: revision,
  };
  // One extra CLI call on the relay -- one SSH round trip for a remote host -- so it is asked
  // once per terminal, not on the 3s mirror tick. A directory does not identify a shell pane;
  // "zsh" versus "vim" versus an hour-old build does.
  if (shellPane(activePane) && !paneProcess[activePane]) request.process = true;
  ws.send(JSON.stringify(request));
}

function receivePaneRead(msg) {
  if (relayConnection === 'syncing' || switchingSession) return;
  const id = msg.read_id;
  if (id !== undefined) {
    if (!Number.isSafeInteger(id) || !paneReadView || id < paneReadFloor || id > paneReadSequence) return;
    paneReadFloor = id + 1;
  }
  if (msg.process?.name) {
    paneProcess[msg.pane_id] = msg.process;
    const shell = shellPane(msg.pane_id);
    if (shell) {
      document.getElementById('termTitle').textContent =
        `${shell.label||shell.project||shell.pane_id} · ${msg.process.name}`;
    }
  }
  const el = document.getElementById('termContent');
  if (msg.not_modified === true) {
    if (id !== undefined && typeof msg.revision === 'string' && msg.revision === displayedPaneRevision(el)) {
      notePaneSynced('terminal');
    }
    return;
  }
  if (typeof msg.content !== 'string') return;
  // Some backends return "" on capture failure as well as for empty output.
  if (!msg.content && paneSyncPending && paneCached.terminal) return;
  // A timer, manual read or response already in flight must not destroy a selection.
  if (selectionInside(el)) return;
  const prevHeight = el.scrollHeight;
  const prevScroll = el.scrollTop;
  const changed = mirrorPatch(el, msg.content || '(empty)');
  el.__paneTag = id !== undefined && typeof msg.revision === 'string'
    ? {view: paneReadView, revision: msg.revision} : null;
  notePaneSynced('terminal');
  if (changed) el.scrollTop = userScrolledUp ? prevScroll + el.scrollHeight - prevHeight : el.scrollHeight;
}

// Back to the live screen, and the only way back once the reader has paged into scrollback. The
// refresh button is this rather than a bare re-read, because in held mode a re-read would fetch
// the same page of history again -- a button that visibly does nothing.
function followPane() {
  paneFollowing = true;
  paneLines = PANE_LINES_BASE;
  refreshPane();
}
function loadMore() {
  if (!canLoadMore()) return;
  // A bigger read answers with a DIFFERENT content -- hundreds of lines arriving in FRONT of what
  // is on screen -- so it is the one update mirrorPatch cannot make non-destructively. It waits,
  // like the tick does, rather than collapsing the selection to the top of the output.
  if (selectionInside(document.getElementById('termContent'))) return;
  // Paging back stops the follow. Two reasons, and either alone is enough: the tick would replace
  // the page under the reader on its next pass, and until it did it would be re-fetching whatever
  // paneLines had grown to -- 125.7KB per tick at the 1000-line ceiling, 42KB/s down a tunnel, for
  // output the reader has already scrolled away from.
  paneFollowing = false;
  paneLines = Math.min(paneLines + PANE_LINES_STEP, PANE_LINES_MAX);
  refreshPane();
}

// Every toggle in the session view says whether its panel is open through `aria-pressed`, and the
// CSS fills the chip off that attribute alone. One helper, so a new toggle cannot be added that
// looks pressed without being pressed.
function setPressed(id, on) {
  const el = document.getElementById(id);
  if (el) el.setAttribute('aria-pressed', String(!!on));
}

// Find in output
let searchMatches = [];
let searchIndex = 0;
let originalContent = '';

function toggleSearch() {
  closeTermDisplay();
  const bar = document.getElementById('termSearch');
  const input = document.getElementById('searchInput');
  if (bar.style.display === 'none') {
    bar.style.display = 'flex';
    setPressed('searchBtn', true);
    // Through navClose, not by hiding the panel: history pushed a history entry, and dropping the
    // element without dropping the entry left the next Back press with nothing to close.
    if (document.getElementById('termHistory').style.display !== 'none') {
      navClose('history', hideHistory);
    }
    input.focus();
  } else {
    hideSearch();
  }
}

function hideSearch() {
  document.getElementById('termSearch').style.display = 'none';
  document.getElementById('searchInput').value = '';
  setPressed('searchBtn', false);
  clearSearch();
}

let historyPanelObserver = null;

// Keep the history panel between the session header and whichever composer is visible.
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
  if (!panel || panel.style.display === 'none') return;
  if (header) panel.style.top = header.offsetHeight + 'px';
  if (view && term) {
    const vr = view.getBoundingClientRect();
    const tr = term.getBoundingClientRect();
    const bottomDock = Math.max(0, Math.round(vr.bottom - tr.bottom));
    panel.style.bottom = bottomDock + 'px';
  }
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
    if (paneHasConversationHistory(pane) && ws?.readyState === WebSocket.OPEN) {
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
  renderConversationChrome();
  applyTerminalLayout();
  paneCached.chat = false;
  waitForPaneSync();
  positionHistoryPanel();
  // Chat opened as the default is the pane itself, not another Back step.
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

function renderChatActivity() {
  const indicator = document.getElementById('historyWorking');
  const visible = Boolean(activePane && paneContentMode() === 'chat' && !history_.unsupportedPanel
    && !history_.unavailable && relayConnection === 'connected'
    && ws?.readyState === WebSocket.OPEN && paneById(activePane)?.status === 'working');
  if (visible === !indicator.hidden) return;
  const scroller = document.getElementById('historyContent');
  // Do not pull people away from older messages just because the agent starts working.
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

// The conversation, read from the agent's own transcript rather than the terminal. The relay keeps
// the session reference server-side; all we ever send is the pane and a cursor it gave us.
const HISTORY_PAGE = 200;
let historyRequestSequence = 0;
// `tools: true` by default. A tool call is most of what an agent's turn actually consists of -- on
// the largest session here 674 of 794 turns were tool calls -- so a history that hides them reads
// as a conversation with holes in it. The cost is real and known: tool turns spend page slots and
// characters from the same budget as the prose, so a page reaches less far back. The Tools chip
// turns them off for exactly that case.
let history_ = { turns: [], total: 0, hasMore: false, fileTruncated: false,
                 tools: true, loading: false, silent: false, unavailable: null,
                 unsupportedPanel: false, canRetry: false };

function loadHistory(before, silent = false) {
  if (!ws || ws.readyState !== WebSocket.OPEN || !activePane || relayConnection === 'syncing') return;
  if (history_.loading) return;
  if (!before && !silent) {
    history_ = { turns: [], total: 0, hasMore: false, fileTruncated: false,
                 tools: history_.tools, loading: true, silent: false, unavailable: null,
                 unsupportedPanel: false, canRetry: false };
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
  ws.send(JSON.stringify({
    type: 'get_history', pane_id: activePane, limit: HISTORY_PAGE, request_id: requestId,
    chat_target: paneById(activePane)?.chat_target,
    include_tools: history_.tools, ...(before ? { before } : {}),
    ...(silent && history_.revision ? {if_revision: history_.revision} : {}),
  }));
}

function loadOlderHistory() {
  if (history_.loading || !history_.hasMore || !history_.turns.length) return;
  loadHistory(history_.turns[0].uuid);
}

// Closing Find clears the filter so hidden input cannot silently hide turns.
function toggleHistoryFind() {
  const input = document.getElementById('historyFind');
  const on = input.style.display === 'none';
  input.style.display = on ? '' : 'none';
  setPressed('historyFindBtn', on);
  if (on) { input.focus(); return; }
  const had = !!input.value;
  closeHistoryFind();
  if (had) renderHistory();
}

// Drop the previous filter when a fresh conversation loads.
function closeHistoryFind() {
  const input = document.getElementById('historyFind');
  input.value = '';
  input.style.display = 'none';
  setPressed('historyFindBtn', false);
}

function toggleHistoryTools() {
  history_.tools = !history_.tools;
  setPressed('historyToolsBtn', history_.tools);
  loadHistory();  // the server pages with tools filtered out, so the whole view has to be refetched
}

// Merge a page in. `before` pages arrive as the turns immediately older than what we have, so they
// go on the front; anything already held wins, in case a cursor was resolved loosely server-side.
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
  const older = !silent && history_.turns.length > 0;
  const previous = history_.turns;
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
  const incoming = (msg.messages || []).filter(Boolean);
  if (Array.isArray(msg.messages) && !older) notePaneSynced('chat');
  const el = document.getElementById('historyContent');
  const nearBottom = el ? (el.scrollHeight - el.scrollTop - el.clientHeight < 96) : true;
  if (silent) {
    // Merge newest turns on top of any older paged turns without discarding scrolled-back history.
    if (!history_.turns.length) {
      history_.turns = incoming;
    } else if (incoming.length) {
      const incomingIds = new Set(incoming.map(t => t.uuid));
      const keptOlder = history_.turns.filter(t => !incomingIds.has(t.uuid));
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
  // A result can flag an earlier tool as failed without changing the last message.
  if (silent && samePage && previous.length === history_.turns.length
      && previous.every((turn, i) => sameHistoryTurn(turn, history_.turns[i]))
      && !(replyTarget?.key && pendingQueuedTurns.has(replyTarget.key))) {
    return;
  }
  // Anchor on content, not on offset: prepending older turns would otherwise yank the page out
  // from under the reader's thumb.
  const previousHeight = el.scrollHeight, previousTop = el.scrollTop;
  renderHistory();
  if (older) el.scrollTop = previousTop + (el.scrollHeight - previousHeight);
  else if (!silent || nearBottom) el.scrollTop = el.scrollHeight;
  if (typeof updateScrollFab === 'function') updateScrollFab();
}

// Why the history panel is unavailable, in the user's terms. Each is an ordinary state, not an error.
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
  'chat-other-host': 'Chat bubbles are not available for panes on another host.',
  'no-log': 'No transcript file was found for this pane\'s session yet.',
  'target-changed': 'Waiting for the terminal to report the current conversation.',
  'unsupported': 'This relay cannot read this agent\'s transcript format yet.',
  'disabled': 'Transcript history is switched off on this relay.',
  'error': 'Could not read the transcript. Pull back and try again.',
};

const HISTORY_ROLE_CLASS = { user: 'msg-user', assistant: 'msg-assistant' };

// A tool call the relay could turn into a diff opens on tap. Kept by turn uuid rather than in the
// DOM, because typing in the filter re-renders the whole list on every keystroke and an open diff
// snapping shut under you is worse than the state it saves.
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
  // Verbatim -- this is a path or a shell command, and markdown would eat the asterisks in a
  // glob. Paths are shortened here rather than by `direction: rtl`, which does keep the
  // interesting end visible but reorders the punctuation at both ends of a path or a quoted
  // command. The whole value stays in the tooltip.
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
    // The counts are the whole change; the body below may be only its head (see diff_clipped).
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

function historyToolGroup(turns, start, end) {
  const group = document.createElement('details');
  group.className = 'history-tool-group';
  const heading = document.createElement('summary');
  heading.textContent = tr('{count} tool actions', {count: end - start});
  group.appendChild(heading);
  const ids = turns.slice(start, end).map(t => t.uuid).filter(Boolean);
  const renderRows = () => {
    if (group.childElementCount > 1) return;
    for (let i = start; i < end; i++) group.appendChild(historyToolNode(turns[i], true));
  };
  group.open = ids.some(id => historyToolGroupsOpen.has(id));
  if (group.open) renderRows();
  group.addEventListener('toggle', () => {
    if (!group.isConnected) return;
    if (group.open) {
      if (ids.length) historyToolGroupsOpen.add(ids[0]);
      renderRows();
    } else {
      for (const id of ids) historyToolGroupsOpen.delete(id);
    }
    updateScrollFab();
  });
  return group;
}

function appendHistoryTurns(out, turns, groupTools) {
  for (let i = 0; i < turns.length;) {
    let next = i + 1;
    if (groupTools && routineHistoryTool(turns[i])) {
      while (next < turns.length && routineHistoryTool(turns[next])) next++;
    }
    out.appendChild(next - i > 1 ? historyToolGroup(turns, i, next) : historyTurnNode(turns[i]));
    i = next;
  }
}

// The last few segments of a path, which is the part that identifies the file. Anything without
// a separator (a shell command, a search pattern) is left alone for CSS to ellipsize.
function shortenPath(text) {
  if (!text.includes('/') || text.includes(' ')) return text;
  const parts = text.split('/').filter(Boolean);
  return parts.length > 3 ? '…/' + parts.slice(-3).join('/') : text;
}

const HISTORY_ROLE_LABEL = { user: 'you', assistant: 'agent', note: 'note' };

/** A turn's time, in the reader's own zone.
 *
 *  Claude writes every transcript timestamp in UTC -- all 4,450 sampled rows on this machine end in
 *  `Z` -- and this used to be `ts.slice(11, 16)`, five characters lifted straight out of that
 *  string. So a turn made at 17:08 in UTC+8 was stamped 09:08, silently, and only for a reader
 *  whose zone was not UTC.
 *
 *  The date rides along when the turn is not from today, because paging back is the whole point of
 *  the panel and `09:08` alone cannot say which day it belongs to. A string the platform will not
 *  parse falls back to the old slice: wrong by an offset still beats blank. */
function turnStamp(ts) {
  if (!ts) return null;
  const at = new Date(ts);
  const stamp = document.createElement('span');
  stamp.className = 'msg-time';
  if (isNaN(at.getTime())) {
    // Not a date this platform knows. The old five characters are still the best guess, and an
    // empty one means the string had nothing there at all -- no span rather than a blank one.
    const raw = String(ts).slice(11, 16);
    if (!raw) return null;
    stamp.textContent = raw;
    return stamp;
  }
  const time = at.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
  const sameDay = at.toDateString() === new Date().toDateString();
  stamp.textContent = sameDay ? time
    : `${at.toLocaleDateString([], {month: 'numeric', day: 'numeric'})} ${time}`;
  // The full local date and time, for the one case the short form cannot answer.
  stamp.title = at.toLocaleString();
  return stamp;
}

function mergedHistoryTurns() {
  const base = history_.turns || [];
  const key = replyTarget?.key;
  const local = key && typeof pendingQueuedTurns !== 'undefined' ? pendingQueuedTurns.get(key) : null;
  if (!local || !local.length) return {turns: base, extraCount: 0};
  const materialized = base
    .filter(t => t && t.role === 'user' && !t.queued)
    .map(t => ({uuid: t.uuid, norm: normPromptText(t.text)}));
  const relayQueued = new Map();
  for (const t of base) {
    if (t && t.role === 'user' && t.queued) {
      const n = normPromptText(t.text);
      relayQueued.set(n, (relayQueued.get(n) || 0) + 1);
    }
  }
  const claimed = new Set();
  const kept = [];
  const extra = [];
  for (const item of local) {
    const match = materialized.find(u =>
      !claimed.has(u.uuid) && u.norm === item.norm
      && (!item.baselineUuids || !item.baselineUuids.has(u.uuid))
    );
    if (match) {
      claimed.add(match.uuid);
      continue;
    }
    kept.push(item);
    const rCount = relayQueued.get(item.norm) || 0;
    if (rCount > 0) {
      relayQueued.set(item.norm, rCount - 1);
      continue;
    }
    extra.push(item);
  }
  if (kept.length) pendingQueuedTurns.set(key, kept);
  else pendingQueuedTurns.delete(key);
  return {turns: extra.length ? base.concat(extra) : base, extraCount: extra.length};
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
  block.appendChild(head);
  const body = document.createElement('div');
  body.className = 'msg-text';
  // Agent prose is markdown, and so is much of what a person pastes into the composer. The
  // renderer builds nodes, so nothing in a transcript can become markup on the way through.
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
  title.textContent = tr('Chat bubble mode is not supported yet');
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

function renderHistory() {
  const el = document.getElementById('historyTurns');
  const count = document.getElementById('historyCount');
  document.getElementById('termHistory').classList.toggle('unsupported', Boolean(history_.unavailable));
  if (history_.unavailable) {
    el.replaceChildren(renderUnsupportedChatNode(history_.unavailable, !!history_.canRetry));
    count.textContent = '';
    return;
  }
  const {turns, extraCount} = mergedHistoryTurns();
  const totalCount = (history_.total || 0) + extraCount;
  const needle = document.getElementById('historyFind').value.trim().toLowerCase();
  const shown = needle
    ? turns.filter(t => (t.text || '').toLowerCase().includes(needle))
    : turns;
  // Say what the filter covers: turns not yet paged in are not searched, and pretending otherwise
  // would read as "no matches in this conversation".
  count.textContent = needle
    ? tr('{shown} in {loaded} loaded', {shown: shown.length, loaded: turns.length})
    : (totalCount ? tr('{loaded} of {total}', {loaded: turns.length, total: totalCount}) : '');
  if (!turns.length) {
    el.replaceChildren(histEdge(tr('This conversation has no turns yet.')));
    return;
  }
  const out = document.createDocumentFragment();
  if (history_.loading) out.appendChild(histEdge(tr('Loading older…')));
  else if (history_.hasMore) {
    const more = document.createElement('button');
    more.className = 'hist-more';
    more.textContent = tr('Load older turns');
    more.addEventListener('click', loadOlderHistory);
    out.appendChild(more);
  }
  else if (history_.fileTruncated) out.appendChild(histEdge(tr('Older turns were not fetched from this host.')));
  else out.appendChild(histEdge(tr('Start of the conversation.')));
  if (shown.length) appendHistoryTurns(out, shown, !needle);
  else out.appendChild(histEdge(tr('No loaded turn matches that.')));
  el.replaceChildren(out);
}

function histEdge(text) {
  const edge = document.createElement('div');
  edge.className = 'hist-edge';
  edge.textContent = text;
  return edge;
}

function escapeHtml(text) {
  const div = document.createElement('div');
  div.textContent = text;
  return div.innerHTML;
}

// For attribute values, which escapeHtml is not safe for: textContent leaves quotes alone, so a
// name carrying one closes the attribute early. Names are herdr's, and herdr's are the operator's
// -- a tab or agent can be renamed to anything from this very UI.
function escapeAttr(text) {
  return String(text ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function doSearch() {
  const query = document.getElementById('searchInput').value.toLowerCase();
  const el = document.getElementById('termContent');
  const countEl = document.getElementById('searchCount');
  
  // Restore original content first
  if (!originalContent) originalContent = el.innerHTML;
  el.innerHTML = originalContent;
  // Written behind mirrorPatch's back, so its record of what the DOM says is void: the next tick
  // reconciles against the live text instead of trusting a string that predates the marks.
  el.__mirror = null;
  
  if (!query || query.length < 2) {
    countEl.textContent = '';
    searchMatches = [];
    return;
  }
  
  // Find and highlight matches
  const text = el.textContent;
  const regex = new RegExp(query.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'gi');
  let match;
  searchMatches = [];
  
  while ((match = regex.exec(text)) !== null) {
    searchMatches.push(match.index);
  }
  
  if (searchMatches.length === 0) {
    countEl.textContent = '0/0';
    return;
  }
  
  // Highlight all matches in HTML
  let html = originalContent;
  const tempDiv = document.createElement('div');
  tempDiv.innerHTML = html;
  const walker = document.createTreeWalker(tempDiv, NodeFilter.SHOW_TEXT);
  const textNodes = [];
  while (walker.nextNode()) textNodes.push(walker.currentNode);
  
  let matchIdx = 0;
  textNodes.forEach(node => {
    const nodeText = node.textContent;
    const parts = nodeText.split(regex);
    if (parts.length > 1) {
      const frag = document.createDocumentFragment();
      const matches = nodeText.match(regex) || [];
      parts.forEach((part, i) => {
        frag.appendChild(document.createTextNode(part));
        if (matches[i]) {
          const mark = document.createElement('mark');
          mark.className = matchIdx === searchIndex ? 'search-current' : 'search-highlight';
          mark.textContent = matches[i];
          mark.dataset.matchIndex = matchIdx++;
          frag.appendChild(mark);
        }
      });
      node.parentNode.replaceChild(frag, node);
    }
  });
  
  el.innerHTML = tempDiv.innerHTML;
  searchIndex = 0;
  countEl.textContent = `1/${searchMatches.length}`;
  scrollToMatch();
}

function searchNav(dir) {
  if (!searchMatches.length) return;
  searchIndex = (searchIndex + dir + searchMatches.length) % searchMatches.length;
  document.getElementById('searchCount').textContent = `${searchIndex + 1}/${searchMatches.length}`;
  
  // Update highlight classes
  document.querySelectorAll('.search-highlight, .search-current').forEach((el, i) => {
    el.className = i === searchIndex ? 'search-current' : 'search-highlight';
  });
  scrollToMatch();
}

function scrollToMatch() {
  const current = document.querySelector('.search-current');
  if (current) current.scrollIntoView({ behavior: 'smooth', block: 'center' });
}

function clearSearch() {
  const el = document.getElementById('termContent');
  if (originalContent) {
    el.innerHTML = originalContent;
    el.__mirror = null;
    originalContent = '';
  }
  searchMatches = [];
  searchIndex = 0;
  document.getElementById('searchCount').textContent = '';
}

// Long-press context menu
let longPressTimer = null;
let contextTarget = null;

function showContextMenu(e, type, id, name) {
  e.preventDefault();
  const menu = document.getElementById('contextMenu');
  const items = document.getElementById('contextMenuItems');
  const focus = allowsSpaceAction(type, id, 'focus');
  const manage = type === 'tab' && allowsSpaceAction(type, id, 'manage');
  if (!focus && !manage && type !== 'agent') {
    hideContextMenu();
    return;
  }
  contextTarget = { type, id, name };

  const focusItemHtml = focus ? `
      <button type="button" class="ctx-item" onclick="focusItem()">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/></svg>
        ${tr(sourceOf({pane_id: splitKey(id).id}) === 'rex' ? 'Focus in Rex' : 'Focus in Herdr')}
      </button>` : '';
  let html = focusItemHtml;
  if (manage) {
    html = `${focusItemHtml}
      <button type="button" class="ctx-item" onclick="renameItem()">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/></svg>
        ${tr('Rename Tab')}
      </button>
      <button type="button" class="ctx-item danger" onclick="closeItem()">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 6 6 18M6 6l12 12"/></svg>
        ${tr('Close Tab')}
      </button>
    `;
  } else if (type === 'agent') {
    html = `${focusItemHtml}
      <button type="button" class="ctx-item" onclick="renameItem()">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/></svg>
        ${tr('Rename Agent')}
      </button>
      <button type="button" class="ctx-item" onclick="interruptAgent()">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>
        ${tr('Interrupt (Esc)')}
      </button>
    `;
  }
  items.innerHTML = html;
  
  // Position menu
  const x = Math.min(e.clientX || e.touches?.[0]?.clientX || 100, window.innerWidth - 180);
  const y = Math.min(e.clientY || e.touches?.[0]?.clientY || 100, window.innerHeight - 120);
  menu.style.left = x + 'px';
  menu.style.top = y + 'px';
  menu.style.display = 'block';
  navPush('ctxmenu', hideMenu);
  
  if (window.cue) cue('tick');
}

function hideContextMenu() { navClose('ctxmenu', hideMenu); }

function hideMenu() {
  document.getElementById('contextMenu').style.display = 'none';
  contextTarget = null;
}

function renameItem() {
  if (!contextTarget || ws?.readyState !== WebSocket.OPEN) return;
  if (contextTarget.type === 'tab' && !allowsSpaceAction('tab', contextTarget.id, 'manage')) return;
  const newName = prompt(`Rename ${contextTarget.type}:`, contextTarget.name || '');
  if (newName && ws) {
    if (contextTarget.type === 'tab') {
      const {host, id} = splitKey(contextTarget.id);
      ws.send(JSON.stringify({ type: 'rename_tab', tab_id: id, host, label: newName }));
    } else if (contextTarget.type === 'agent') {
      // `herdr agent rename`, which sets the label every client shows. The old path typed
      // `/rename <name>` into the pane, and claude has no such command -- it landed in the
      // composer as literal text for the operator to clear by hand.
      ws.send(JSON.stringify({ type: 'rename_agent', pane_id: contextTarget.id, label: newName }));
    }
  }
  hideContextMenu();
}

function closeItem() {
  if (contextTarget?.type !== 'tab' || ws?.readyState !== WebSocket.OPEN
      || !allowsSpaceAction('tab', contextTarget.id, 'manage')) return;
  if (confirm(`Close tab "${contextTarget.name || contextTarget.id}"?`)) {
    const {host, id} = splitKey(contextTarget.id);
    ws.send(JSON.stringify({ type: 'close_tab', tab_id: id, host }));
  }
  hideContextMenu();
}

function interruptAgent() {
  if (!contextTarget || contextTarget.type !== 'agent') return;
  if (ws) ws.send(JSON.stringify({ type: 'send_keys', pane_id: contextTarget.id, keys: ['Escape'] }));
  if (window.cue) cue('toggle');
  hideContextMenu();
}

// Close context menu on click outside
document.addEventListener('click', (e) => {
  if (!e.target.closest('#contextMenu')) hideContextMenu();
});

// Long press handler for touch
function setupLongPress(el, type, id, name) {
  el.addEventListener('touchstart', (e) => {
    longPressTimer = setTimeout(() => showContextMenu(e, type, id, name), 500);
  }, { passive: true });
  el.addEventListener('touchend', () => clearTimeout(longPressTimer));
  el.addEventListener('touchmove', () => clearTimeout(longPressTimer));
  // Right-click for desktop
  el.addEventListener('contextmenu', (e) => showContextMenu(e, type, id, name));
}

// A one-line notice above the input for text that did not reach the pane. Cleared by typing,
// by the next send, and by switching panes.
function showSendError(message){
  if(window.cue)cue('error');
  const el=document.getElementById('sendError');
  el.classList.add('qa-error');
  el.textContent='\u26a0 '+tr(message);
  el.hidden=false;
  positionHistoryPanel();
}
function hideSendError(){document.getElementById('sendError').hidden=true; positionHistoryPanel();}
function sendKey(k){if(!ws||!activePane)return;ws.send(JSON.stringify({type:'send_keys',pane_id:activePane,keys:[k]}));setTimeout(refreshPane,300);}
function sendKeys(k){if(!ws||!activePane)return;ws.send(JSON.stringify({type:'send_keys',pane_id:activePane,keys:k}));setTimeout(refreshPane,300);}

