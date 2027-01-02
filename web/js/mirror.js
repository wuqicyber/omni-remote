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
const TERM_FRAME_PAD_RE = /^([ \t]*[│┃║](?:[^│┃║]*?\S)?)([ \t]{3,})([│┃║][ \t]*)$/;
const TERM_COL_PAD_RE = /^([^│┃║]*\S)([ \t]{5,})([│┃║][^│┃║]*?\S?)([ \t]*)$/;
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
function mirrorSameRunAttrs(a, b) {
  return a.nodeName === b.nodeName
    && (a.nodeType !== 1 || (a.getAttribute('style') === b.getAttribute('style')
      && a.getAttribute('href') === b.getAttribute('href')));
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
    if (!mirrorSameRunAttrs(a, b)) break;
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

let lastMirrorTickAt = 0;

function mirrorTickIntervalMs() {
  const histPanel = document.getElementById('termHistory');
  if (histPanel && histPanel.style.display !== 'none') {
    return paneById(activePane)?.status === 'working' ? 1000 : 5000;
  }
  return 3000;
}

function mirrorTick(scheduled = false) {
  if (document.visibilityState === 'hidden' || relayConnection === 'syncing') return;
  if (scheduled === true && Date.now() - lastMirrorTickAt < mirrorTickIntervalMs() - 50) return;
  const histPanel = document.getElementById('termHistory');
  if (histPanel && histPanel.style.display !== 'none') {
    if (history_.unsupportedPanel && !(history_.unavailable === 'target-changed' && history_.canRetry)) return;
    const histEl = document.getElementById('historyContent');
    if (!selectionInside(histEl)) {
      if (typeof flushPendingHistoryRender === 'function') flushPendingHistoryRender();
      const findInput = document.getElementById('historyFind');
      const filtering = findInput && findInput.value.trim();
      if (!filtering) {
        lastMirrorTickAt = Date.now();
        loadHistory(null, true);
      }
    }
    return;
  }
  if (!paneFollowing) return;
  if (mirrorFrozen(document.getElementById('termContent'))) return;
  lastMirrorTickAt = Date.now();
  refreshPane();
}

function closeTerminal() { navClose('terminal', hideTerminal); }

function hideTerminal() {
  if (typeof hideFileMentionMenu === 'function') hideFileMentionMenu();
  if (typeof closeGitDrawer === 'function') closeGitDrawer();
  activePane = null; clearInterval(refreshInterval);
  paneAltScreen = false; paneAltScrolledUp = false;
  resetAltScrollQueue();
  if (typeof syncActiveCard === 'function') syncActiveCard();
  if (typeof stopChatActivityTimer === 'function') stopChatActivityTimer();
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
  if (paneAltScreen || paneScrollback() === 0) return false;
  return paneLines < PANE_LINES_MAX;
}
// Following the live screen, as opposed to holding a page of scrollback the reader asked for.
// Only this mode auto-refreshes -- see mirrorTick.
let paneFollowing = true;
let paneAltScreen = false;
let paneAltScrolledUp = false;
const ALT_SCROLLED_BANNER_RE = /Jump to bottom|\d+\s+new messages?\s*\(ctrl\+End\)/i;
const ALT_SCROLL_THROTTLE_MS = 85;
let altScrollAcc = 0;
let altScrollCol = 0.5;
let altScrollRow = 0.4;
let altScrollTimer = null;
let altScrollLastAt = 0;

function resetAltScrollQueue() {
  altScrollAcc = 0;
  if (altScrollTimer) {
    clearTimeout(altScrollTimer);
    altScrollTimer = null;
  }
}

function terminalSearchActive() {
  const bar = document.getElementById('termSearch');
  const input = document.getElementById('searchInput');
  return Boolean(bar && bar.style.display !== 'none' && input && input.value.trim().length >= 2);
}

function mirrorFrozen(el) {
  return selectionInside(el) || terminalSearchActive();
}

function scrollAltPane(direction, steps = 3, colRatio = 0.5, rowRatio = 0.4) {
  if (!ws || ws.readyState !== WebSocket.OPEN || !activePane || !paneAltScreen
      || relayConnection === 'syncing' || switchingSession) return false;
  const pane = paneById(activePane);
  const source = pane?.agent && sourceOf(pane) === 'herdr-core' ? 'visible'
    : terminalShouldWrap(pane) ? 'recent-unwrapped' : 'recent';
  const view = `${activePane}|${source}|${paneLines}`;
  if (view !== paneReadView) {
    resetPaneReadWindow();
    paneReadView = view;
  }
  const readId = ++paneReadSequence;
  if (direction === 'up') paneAltScrolledUp = true;
  else if (direction === 'bottom') paneAltScrolledUp = false;
  ws.send(JSON.stringify({
    type: 'scroll_pane',
    pane_id: activePane,
    direction,
    steps: Math.max(1, Math.min(20, Math.round(steps) || 1)),
    col_ratio: Math.max(0, Math.min(1, Number.isFinite(colRatio) ? colRatio : 0.5)),
    row_ratio: Math.max(0, Math.min(1, Number.isFinite(rowRatio) ? rowRatio : 0.4)),
    lines: paneLines,
    format: 'ansi',
    source,
    read_id: readId,
  }));
  updateScrollFab();
  return true;
}

function flushAltPaneScroll() {
  altScrollTimer = null;
  if (!altScrollAcc || !paneAltScreen || !activePane) {
    altScrollAcc = 0;
    return;
  }
  const delta = altScrollAcc;
  altScrollAcc = 0;
  altScrollLastAt = Date.now();
  const direction = delta < 0 ? 'up' : 'down';
  const steps = Math.max(1, Math.min(12, Math.round(Math.abs(delta) / 28)));
  scrollAltPane(direction, steps, altScrollCol, altScrollRow);
}

function queueAltPaneScroll(deltaY, colRatio = 0.5, rowRatio = 0.4) {
  if (!paneAltScreen || !activePane || !deltaY) return;
  if (altScrollAcc && Math.sign(altScrollAcc) !== Math.sign(deltaY)) altScrollAcc = 0;
  altScrollAcc += deltaY;
  altScrollCol = colRatio;
  altScrollRow = rowRatio;
  const elapsed = Date.now() - altScrollLastAt;
  if (!altScrollTimer && elapsed >= ALT_SCROLL_THROTTLE_MS) {
    flushAltPaneScroll();
  } else if (!altScrollTimer) {
    altScrollTimer = setTimeout(flushAltPaneScroll, Math.max(16, ALT_SCROLL_THROTTLE_MS - elapsed));
  }
}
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
  if (typeof msg.alt_screen === 'boolean') {
    paneAltScreen = msg.alt_screen;
    if (!paneAltScreen) {
      paneAltScrolledUp = false;
      resetAltScrollQueue();
    }
  }
  if (msg.not_modified === true) {
    if (id !== undefined && typeof msg.revision === 'string' && msg.revision === displayedPaneRevision(el)) {
      notePaneSynced('terminal');
    }
    if (typeof updateScrollFab === 'function') updateScrollFab();
    return;
  }
  if (typeof msg.content !== 'string') return;
  // Some backends return "" on capture failure as well as for empty output.
  if (!msg.content && paneSyncPending && paneCached.terminal) return;
  if (mirrorFrozen(el)) return;
  const prevHeight = el.scrollHeight;
  const prevScroll = el.scrollTop;
  const hadAltBanner = paneAltScreen && ALT_SCROLLED_BANNER_RE.test(el.textContent || '');
  const changed = mirrorPatch(el, msg.content || '(empty)');
  el.__paneTag = id !== undefined && typeof msg.revision === 'string'
    ? {view: paneReadView, revision: msg.revision} : null;
  notePaneSynced('terminal');
  if (paneAltScreen) {
    const hasAltBanner = ALT_SCROLLED_BANNER_RE.test(el.textContent || '');
    if (hasAltBanner) paneAltScrolledUp = true;
    else if (msg.from_scroll === 'bottom') paneAltScrolledUp = false;
    else if (msg.from_scroll === 'up' && changed) paneAltScrolledUp = true;
    else if (msg.from_scroll === 'down' && (!changed || hadAltBanner)) paneAltScrolledUp = false;
  }
  if (changed) {
    const keepPos = msg.from_scroll !== 'bottom'
      && (userScrolledUp || (paneAltScreen && (paneAltScrolledUp || msg.from_scroll === 'up')));
    el.scrollTop = keepPos ? prevScroll + el.scrollHeight - prevHeight : el.scrollHeight;
  }
  if (typeof updateScrollFab === 'function') updateScrollFab();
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
  const wasOpen = document.getElementById('termSearch').style.display !== 'none';
  document.getElementById('termSearch').style.display = 'none';
  document.getElementById('searchInput').value = '';
  setPressed('searchBtn', false);
  clearSearch();
  if (wasOpen && paneFollowing && activePane && paneContentMode() === 'terminal') refreshPane();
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

function centerInScroller(scroller, target) {
  if (!scroller || !target) return;
  const sr = scroller.getBoundingClientRect();
  const tr = target.getBoundingClientRect();
  if (!sr.height) return;
  const top = Math.max(0, scroller.scrollTop + (tr.top - sr.top) - (sr.height - tr.height) / 2);
  scroller.scrollTo({ top, behavior: 'smooth' });
}

function scrollToMatch() {
  const current = document.querySelector('.search-current');
  if (current) centerInScroller(document.getElementById('termContent'), current);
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
  flushInboxRender();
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
function sendKey(k, opts){sendKeys([k], opts);}
function sendKeys(k, opts){
  if(!ws||!activePane||!Array.isArray(k)||!k.length)return;
  const payload = {type:'send_keys',pane_id:activePane,keys:k};
  if (opts?.direct === true || k.some(x => /^\d$/.test(String(x)))) payload.direct = true;
  ws.send(JSON.stringify(payload));
  setTimeout(refreshPane,300);
}
function sendRawText(text){
  if(!ws||!activePane||!text)return;
  ws.send(JSON.stringify({type:'send_text',pane_id:activePane,text}));
  setTimeout(refreshPane,300);
}

