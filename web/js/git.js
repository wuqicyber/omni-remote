// ---- Read-only Git Changes Drawer & @file Autocomplete ---------------------
//
// Queries git status / single-file diff / workspace files on demand through the
// active relay (zero background polling). All text is rendered via DOM nodes so
// repository paths and diffs can never inject markup.

let gitReqSeq = 0;
let gitStatusReqId = 0;
let gitDiffReqId = 0;
let gitStatusState = null;
let gitSelectedFile = null;
let gitDiffWrap = true;
const gitDiffCache = new Map();

let fileMentionReqId = 0;
let fileMentionTimer = null;
let fileMentionInput = null;
let fileMentionRange = null; // {start, end}
let fileMentionItems = [];
let fileMentionIndex = 0;

function syncGitWrapBtn() {
  const btn = document.getElementById('gitWrapBtn');
  if (!btn) return;
  btn.setAttribute('aria-pressed', String(gitDiffWrap));
  btn.textContent = tr(gitDiffWrap ? 'Wrap' : 'Scroll');
}

function toggleGitDiffWrap() {
  gitDiffWrap = !gitDiffWrap;
  syncGitWrapBtn();
  renderGitDrawer();
}

function openGitDrawer() {
  const dialog = document.getElementById('gitDrawer');
  if (!dialog || !activePane) return;
  gitSelectedFile = null;
  gitDiffCache.clear();
  syncGitWrapBtn();
  if (!dialog.open) {
    dialog.showModal();
    dialog.focus({ preventScroll: true });
  }
  refreshGitStatus();
}

function closeGitDrawer() {
  const dialog = document.getElementById('gitDrawer');
  if (dialog && dialog.open) dialog.close();
}

function refreshGitStatus() {
  const body = document.getElementById('gitDrawerBody');
  const branchEl = document.getElementById('gitDrawerBranch');
  if (!body || !activePane) return;
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    body.replaceChildren(gitNoteEl(tr('Not connected.')));
    return;
  }
  gitDiffCache.clear();
  gitSelectedFile = null;
  gitStatusReqId = ++gitReqSeq;
  if (branchEl) branchEl.textContent = tr('Loading…');
  body.replaceChildren(gitNoteEl(tr('Loading git status…')));
  ws.send(JSON.stringify({
    type: 'get_git_status',
    pane_id: activePane,
    request_id: gitStatusReqId,
  }));
}

function gitNoteEl(text, isError = false) {
  const div = document.createElement('div');
  div.className = isError ? 'git-empty git-error' : 'git-empty';
  div.textContent = text;
  return div;
}

function receiveGitStatus(msg) {
  if (!msg || msg.pane_id !== activePane) return;
  if (msg.request_id && msg.request_id !== gitStatusReqId) return;
  gitStatusState = msg;
  renderGitDrawer();
}

function requestGitDiff(path, staged) {
  if (!activePane || !ws || ws.readyState !== WebSocket.OPEN) return;
  const key = `${path}|${staged ? '1' : '0'}`;
  if (gitSelectedFile === key) {
    gitSelectedFile = null;
    renderGitDrawer();
    return;
  }
  gitSelectedFile = key;
  renderGitDrawer();
  if (gitDiffCache.has(key)) return;
  gitDiffReqId = ++gitReqSeq;
  ws.send(JSON.stringify({
    type: 'get_git_diff',
    pane_id: activePane,
    path,
    staged: Boolean(staged),
    request_id: gitDiffReqId,
  }));
}

function receiveGitDiff(msg) {
  if (!msg || msg.pane_id !== activePane) return;
  if (msg.request_id && msg.request_id !== gitDiffReqId) return;
  const key = `${msg.path}|${msg.staged ? '1' : '0'}`;
  gitDiffCache.set(key, {
    diff: msg.diff || '',
    truncated: Boolean(msg.truncated),
    error: msg.error || '',
  });
  renderGitDrawer();
}

function gitLineDiffParts(oldStr, newStr) {
  if (!oldStr || !newStr || oldStr === newStr) return null;
  const maxLen = Math.max(oldStr.length, newStr.length);
  const minLen = Math.min(oldStr.length, newStr.length);
  let p = 0;
  while (p < minLen && oldStr.charCodeAt(p) === newStr.charCodeAt(p)) p++;
  let s = 0;
  while (s < minLen - p && oldStr.charCodeAt(oldStr.length - 1 - s) === newStr.charCodeAt(newStr.length - 1 - s)) s++;
  if (p + s === 0 || (p + s) / maxLen < 0.25) return null;
  return {
    oldParts: [oldStr.slice(0, p), oldStr.slice(p, oldStr.length - s), s ? oldStr.slice(oldStr.length - s) : ''],
    newParts: [newStr.slice(0, p), newStr.slice(p, newStr.length - s), s ? newStr.slice(newStr.length - s) : ''],
  };
}

function parseGitDiffLines(diffText) {
  const rawLines = diffText.split('\n');
  if (rawLines.length && rawLines[rawLines.length - 1] === '') rawLines.pop();
  const rows = [];
  let inHunk = false;
  let oldLn = null;
  let newLn = null;
  const hunkRe = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$/;
  for (const line of rawLines) {
    if (line.startsWith('diff ')) {
      inHunk = false;
      continue;
    }
    if (!inHunk) {
      if (line.startsWith('index ') || line.startsWith('+++ ') || line.startsWith('--- ')) {
        continue;
      }
      if (line.startsWith('new file ') || line.startsWith('deleted file ')
          || line.startsWith('rename ') || line.startsWith('similarity ')
          || line.startsWith('Binary files ')) {
        rows.push({ kind: 'meta', raw: line });
        continue;
      }
    }
    const hm = hunkRe.exec(line);
    if (hm) {
      inHunk = true;
      oldLn = parseInt(hm[1], 10);
      newLn = parseInt(hm[2], 10);
      rows.push({ kind: 'hunk', raw: line, range: line.slice(0, line.length - hm[3].length), ctx: hm[3] });
      continue;
    }
    if (line.startsWith('@@')) {
      inHunk = true;
      rows.push({ kind: 'hunk', raw: line, range: line, ctx: '' });
      continue;
    }
    if (line.startsWith('+')) {
      rows.push({ kind: 'add', sign: '+', body: line.slice(1), ln: newLn !== null ? newLn++ : null });
      continue;
    }
    if (line.startsWith('-')) {
      rows.push({ kind: 'del', sign: '-', body: line.slice(1), ln: oldLn !== null ? oldLn++ : null });
      continue;
    }
    const hasLead = line.startsWith(' ');
    if (hasLead) {
      if (oldLn !== null) oldLn++;
      rows.push({ kind: 'ctx', sign: ' ', body: line.slice(1), ln: newLn !== null ? newLn++ : null });
    } else {
      rows.push({ kind: 'ctx', sign: ' ', body: line, ln: null });
    }
  }
  for (let i = 0; i < rows.length; ) {
    if (rows[i].kind !== 'del') { i++; continue; }
    const delStart = i;
    while (i < rows.length && rows[i].kind === 'del') i++;
    const addStart = i;
    while (i < rows.length && rows[i].kind === 'add') i++;
    const pairs = Math.min(addStart - delStart, i - addStart);
    for (let k = 0; k < pairs; k++) {
      const d = rows[delStart + k];
      const a = rows[addStart + k];
      const parts = gitLineDiffParts(d.body, a.body);
      if (parts) {
        d.parts = parts.oldParts;
        a.parts = parts.newParts;
      }
    }
  }
  return rows;
}

function renderGitDiffNode(entry) {
  const wrap = document.createElement('div');
  wrap.className = 'git-diff-box';
  if (!entry) {
    wrap.append(gitNoteEl(tr('Loading diff…')));
    return wrap;
  }
  if (entry.error) {
    wrap.append(gitNoteEl(entry.error, true));
    return wrap;
  }
  if (!entry.diff || !entry.diff.trim()) {
    wrap.append(gitNoteEl(tr('No diff to display.')));
    return wrap;
  }
  const pre = document.createElement('pre');
  pre.className = gitDiffWrap ? 'git-diff-pre wrapped' : 'git-diff-pre';
  for (const item of parseGitDiffLines(entry.diff)) {
    const row = document.createElement('div');
    if (item.kind === 'meta') {
      row.className = 'git-diff-row git-diff-meta';
      row.textContent = item.raw;
      pre.append(row);
      continue;
    }
    if (item.kind === 'hunk') {
      row.className = 'git-diff-row hist-diff-hunk';
      const rangeSpan = document.createElement('span');
      rangeSpan.className = 'git-hunk-range';
      rangeSpan.textContent = item.range;
      row.append(rangeSpan);
      if (item.ctx) {
        const ctxSpan = document.createElement('span');
        ctxSpan.className = 'git-hunk-ctx';
        ctxSpan.textContent = item.ctx;
        row.append(ctxSpan);
      }
      pre.append(row);
      continue;
    }
    const kindCls = item.kind === 'add' ? 'hist-diff-add' : item.kind === 'del' ? 'hist-diff-del' : 'hist-diff-ctx';
    row.className = `git-diff-row git-diff-code-row ${kindCls}`;
    if (Number.isFinite(item.ln)) row.dataset.ln = String(item.ln);
    const mark = document.createElement('span');
    mark.className = 'git-diff-mark';
    mark.textContent = item.sign;
    const text = document.createElement('span');
    text.className = 'git-diff-text';
    if (item.parts) {
      const [prefix, mid, suffix] = item.parts;
      if (prefix) text.append(document.createTextNode(prefix));
      if (mid) {
        const m = document.createElement('mark');
        m.className = item.kind === 'add' ? 'git-diff-chg-add' : 'git-diff-chg-del';
        m.textContent = mid;
        text.append(m);
      }
      if (suffix) text.append(document.createTextNode(suffix));
    } else {
      text.textContent = item.body;
    }
    row.append(mark, text);
    pre.append(row);
  }
  wrap.append(pre);
  if (entry.truncated) {
    const note = document.createElement('div');
    note.className = 'git-trunc-note';
    note.textContent = tr('Diff clipped to preview size.');
    wrap.append(note);
  }
  return wrap;
}

function insertPathMentionFromGit(path) {
  closeGitDrawer();
  const composeOpen = document.getElementById('composeDrawer')?.style.display !== 'none';
  const input = document.getElementById(composeOpen ? 'composeInput' : 'termInput');
  if (!input) return;
  const token = `@${path} `;
  input.value = input.value ? `${input.value.trimEnd()} ${token}` : token;
  if (typeof rememberReplyDraft === 'function') rememberReplyDraft(composeOpen ? 'compose' : 'inline');
  input.focus();
}

function renderGitDrawer() {
  const body = document.getElementById('gitDrawerBody');
  const branchEl = document.getElementById('gitDrawerBranch');
  syncGitWrapBtn();
  if (!body) return;
  const st = gitStatusState;
  if (!st) return;
  if (st.error) {
    if (branchEl) branchEl.textContent = '';
    body.replaceChildren(gitNoteEl(st.error, true));
    return;
  }
  if (!st.is_repo) {
    if (branchEl) branchEl.textContent = '';
    body.replaceChildren(gitNoteEl(tr('Not a Git repository.')));
    return;
  }
  const metaParts = [st.branch || 'HEAD'];
  if (st.ahead) metaParts.push(`↑${st.ahead}`);
  if (st.behind) metaParts.push(`↓${st.behind}`);
  if (branchEl) branchEl.textContent = metaParts.join(' ');

  const files = Array.isArray(st.files) ? st.files : [];
  if (!files.length) {
    body.replaceChildren(gitNoteEl(tr('Working tree clean.')));
    return;
  }
  const frag = document.createDocumentFragment();
  for (const f of files) {
    const useStaged = Boolean(f.staged && !f.unstaged);
    const key = `${f.path}|${useStaged ? '1' : '0'}`;
    const open = gitSelectedFile === key;
    const item = document.createElement('div');
    item.className = open ? 'git-file-item open' : 'git-file-item';
    const row = document.createElement('div');
    row.className = 'git-file-row';

    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'git-file-btn';
    btn.setAttribute('aria-expanded', String(open));
    const badge = document.createElement('span');
    badge.className = `git-code git-code-${f.status === '?' ? 'u' : String(f.status || 'M').toLowerCase()}`;
    badge.textContent = f.status || 'M';
    const pathSpan = document.createElement('span');
    pathSpan.className = 'git-file-path';
    pathSpan.title = f.path;
    const slash = String(f.path || '').lastIndexOf('/');
    if (slash >= 0) {
      const dirSpan = document.createElement('span');
      dirSpan.className = 'git-file-dir';
      dirSpan.textContent = f.path.slice(0, slash + 1);
      const nameSpan = document.createElement('span');
      nameSpan.className = 'git-file-name';
      nameSpan.textContent = f.path.slice(slash + 1);
      pathSpan.append(dirSpan, nameSpan);
    } else {
      const nameSpan = document.createElement('span');
      nameSpan.className = 'git-file-name';
      nameSpan.textContent = f.path;
      pathSpan.append(nameSpan);
    }
    btn.append(badge, pathSpan);
    if (f.additions || f.deletions) {
      const statSpan = document.createElement('span');
      statSpan.className = 'git-file-stat';
      if (f.additions) {
        const a = document.createElement('span');
        a.className = 'git-add';
        a.textContent = `+${f.additions}`;
        statSpan.append(a);
      }
      if (f.deletions) {
        const d = document.createElement('span');
        d.className = 'git-del';
        d.textContent = `-${f.deletions}`;
        statSpan.append(d);
      }
      btn.append(statSpan);
    }
    btn.addEventListener('click', () => requestGitDiff(f.path, useStaged));

    const mentionBtn = document.createElement('button');
    mentionBtn.type = 'button';
    mentionBtn.className = 'git-mention-btn';
    mentionBtn.textContent = '@';
    mentionBtn.title = tr('Insert @path');
    mentionBtn.setAttribute('aria-label', `${tr('Insert @path')}: ${f.path}`);
    mentionBtn.addEventListener('click', () => insertPathMentionFromGit(f.path));

    row.append(btn, mentionBtn);
    item.append(row);
    if (open) item.append(renderGitDiffNode(gitDiffCache.get(key)));
    frag.append(item);
  }
  if (st.truncated) {
    const more = document.createElement('div');
    more.className = 'git-trunc-note';
    more.textContent = tr('Showing first 200 changed files.');
    frag.append(more);
  }
  body.replaceChildren(frag);
}

// ---- @file Autocomplete ----------------------------------------------------

function findMentionAtCaret(el) {
  if (!el || typeof el.value !== 'string') return null;
  const pos = typeof el.selectionStart === 'number' ? el.selectionStart : el.value.length;
  const before = el.value.slice(0, pos);
  const m = /(?:^|\s)@([^\s@]{0,80})$/.exec(before);
  if (!m) return null;
  const token = m[1];
  const start = pos - token.length - 1;
  return { query: token, start, end: pos };
}

function hideFileMentionMenu() {
  if (fileMentionTimer) {
    clearTimeout(fileMentionTimer);
    fileMentionTimer = null;
  }
  fileMentionInput = null;
  fileMentionRange = null;
  fileMentionItems = [];
  fileMentionIndex = 0;
  const menu = document.getElementById('fileMentionMenu');
  if (menu) {
    menu.hidden = true;
    menu.replaceChildren();
  }
  if (typeof positionHistoryPanel === 'function') positionHistoryPanel();
}

function renderFileMentionMenu() {
  const menu = document.getElementById('fileMentionMenu');
  if (!menu) return;
  if (!fileMentionInput || !fileMentionItems.length) {
    menu.hidden = true;
    menu.replaceChildren();
    return;
  }
  if (fileMentionIndex >= fileMentionItems.length) fileMentionIndex = 0;
  if (fileMentionIndex < 0) fileMentionIndex = fileMentionItems.length - 1;
  const nodes = fileMentionItems.map((path, idx) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'file-mention-item' + (idx === fileMentionIndex ? ' active' : '');
    btn.setAttribute('role', 'option');
    btn.setAttribute('aria-selected', String(idx === fileMentionIndex));
    btn.textContent = path;
    btn.addEventListener('mousedown', (e) => {
      e.preventDefault();
      pickFileMention(path);
    });
    btn.addEventListener('click', () => pickFileMention(path));
    return btn;
  });
  menu.replaceChildren(...nodes);
  menu.hidden = false;
  if (typeof positionHistoryPanel === 'function') positionHistoryPanel();
}

function pickFileMention(path) {
  const el = fileMentionInput;
  const range = fileMentionRange;
  hideFileMentionMenu();
  if (!el || !range) return;
  const val = el.value;
  const replacement = `@${path} `;
  el.value = val.slice(0, range.start) + replacement + val.slice(range.end);
  const caret = range.start + replacement.length;
  try { el.setSelectionRange(caret, caret); } catch (e) {}
  if (typeof rememberReplyDraft === 'function') {
    rememberReplyDraft(el.id === 'composeInput' ? 'compose' : 'inline');
  }
  el.focus();
}

function receiveFileList(msg) {
  if (!msg || msg.pane_id !== activePane) return;
  if (msg.request_id && msg.request_id !== fileMentionReqId) return;
  if (!fileMentionInput) return;
  fileMentionItems = Array.isArray(msg.files) ? msg.files.slice(0, 12) : [];
  fileMentionIndex = 0;
  renderFileMentionMenu();
}

function handleFileMentionInput(el, e) {
  if (e && e.isComposing) return;
  if (!activePane || !ws || ws.readyState !== WebSocket.OPEN) {
    hideFileMentionMenu();
    return;
  }
  const hit = findMentionAtCaret(el);
  if (!hit) {
    hideFileMentionMenu();
    return;
  }
  fileMentionInput = el;
  fileMentionRange = { start: hit.start, end: hit.end };
  if (fileMentionTimer) clearTimeout(fileMentionTimer);
  fileMentionTimer = setTimeout(() => {
    fileMentionTimer = null;
    if (!activePane || !ws || ws.readyState !== WebSocket.OPEN || fileMentionInput !== el) return;
    fileMentionReqId = ++gitReqSeq;
    ws.send(JSON.stringify({
      type: 'list_files',
      pane_id: activePane,
      query: hit.query,
      request_id: fileMentionReqId,
    }));
  }, 110);
}

function handleFileMentionKeydown(el, e) {
  if (e.isComposing || !fileMentionItems.length || fileMentionInput !== el) return;
  if (e.key === 'ArrowDown') {
    e.preventDefault();
    e.stopImmediatePropagation();
    fileMentionIndex = (fileMentionIndex + 1) % fileMentionItems.length;
    renderFileMentionMenu();
  } else if (e.key === 'ArrowUp') {
    e.preventDefault();
    e.stopImmediatePropagation();
    fileMentionIndex = (fileMentionIndex - 1 + fileMentionItems.length) % fileMentionItems.length;
    renderFileMentionMenu();
  } else if (e.key === 'Enter' || e.key === 'Tab') {
    e.preventDefault();
    e.stopImmediatePropagation();
    pickFileMention(fileMentionItems[fileMentionIndex]);
  } else if (e.key === 'Escape') {
    e.preventDefault();
    e.stopImmediatePropagation();
    hideFileMentionMenu();
  }
}

function initFileMentionAutocomplete() {
  for (const id of ['termInput', 'composeInput']) {
    const el = document.getElementById(id);
    if (!el || el.dataset.fileMentionBound) continue;
    el.dataset.fileMentionBound = '1';
    el.addEventListener('input', (e) => handleFileMentionInput(el, e));
    // Capture phase so Enter/Arrow/Esc pick from the mention menu before reply send runs.
    el.addEventListener('keydown', (e) => handleFileMentionKeydown(el, e), true);
  }
  document.addEventListener('click', (e) => {
    const menu = document.getElementById('fileMentionMenu');
    if (menu && !menu.hidden && !menu.contains(e.target) && e.target !== fileMentionInput) {
      hideFileMentionMenu();
    }
  });
}

document.addEventListener('DOMContentLoaded', initFileMentionAutocomplete);
