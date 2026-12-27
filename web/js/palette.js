const COMMANDS = {
  agy: [
    {cmd: '/artifact', desc: 'Review generated artifacts or plan', common: true},
    {cmd: '/compact', desc: 'Compact conversation context', common: true},
    {cmd: '/new', desc: 'Start a fresh session', common: true, danger: true},
    {cmd: '/model', desc: 'Switch model', common: true},
    {cmd: '/status', desc: 'Show session status', common: true},
    {cmd: '/help', desc: 'Show all commands', common: false},
  ],
  claude: [
    {cmd: '/compact', desc: 'Summarize context to free tokens', common: true},
    {cmd: '/clear', desc: 'Start fresh conversation', common: true, danger: true},
    {cmd: '/model', desc: 'Switch model', common: true},
    {cmd: '/status', desc: 'Show version and connectivity', common: true},
    {cmd: '/context', desc: 'Visualize context-window usage', common: true},
    {cmd: '/review', desc: 'Review a pull request', common: true},
    {cmd: '/diff', desc: 'Show uncommitted changes', common: false},
    {cmd: '/resume', desc: 'Resume previous conversation', common: false},
    {cmd: '/help', desc: 'Show all commands', common: false},
  ],
  codex: [
    {cmd: '/new', desc: 'Start a fresh conversation', common: true, danger: true},
    {cmd: '/compact', desc: 'Summarize history to free context', common: true},
    {cmd: '/diff', desc: 'Show git diff of working tree', common: true},
    {cmd: '/model', desc: 'Switch model', common: true},
    {cmd: '/status', desc: 'Show model and token usage', common: true},
    {cmd: '/permissions', desc: 'Change approval and sandbox mode', common: true},
    {cmd: '/review', desc: 'Code review working tree', common: false},
    {cmd: '/plan', desc: 'Enter plan mode', common: false},
    {cmd: '/resume', desc: 'Resume a previous session', common: false},
    {cmd: '/fork', desc: 'Fork current session', common: false},
    {cmd: '/mcp', desc: 'Inspect MCP servers', common: false},
    {cmd: '/undo', desc: 'Undo last change', common: false, danger: true},
  ],
  pi: [
    {cmd: '/compact', desc: 'Compact context', common: true},
    {cmd: '/new', desc: 'Start new session', common: true, danger: true},
    {cmd: '/model', desc: 'Switch model', common: true},
    {cmd: '/session', desc: 'Show session info', common: true},
    {cmd: '/tree', desc: 'Jump to earlier point', common: true},
    {cmd: '/share', desc: 'Share session as gist', common: true},
    {cmd: '/copy', desc: 'Copy last response', common: false},
    {cmd: '/reload', desc: 'Reload extensions and skills', common: false},
  ],
  opencode: [
    {cmd: '/new', desc: 'Start new session', common: true, danger: true},
    {cmd: '/sessions', desc: 'List and switch sessions', common: true},
    {cmd: '/models', desc: 'List and switch models', common: true},
    {cmd: '/compact', desc: 'Compact current session', common: true},
    {cmd: '/undo', desc: 'Undo last turn and revert', common: true, danger: true},
    {cmd: '/redo', desc: 'Redo last undone turn', common: true},
    {cmd: '/share', desc: 'Share session', common: true},
    {cmd: '/diff', desc: 'Show working changes', common: false},
    {cmd: '/export', desc: 'Export to Markdown', common: false},
    {cmd: '/help', desc: 'Show all commands', common: false},
  ],
  cursor: [
    {cmd: '/new', desc: 'Start a fresh conversation', common: true, danger: true},
    {cmd: '/compress', desc: 'Compress context to free tokens', common: true},
    {cmd: '/model', desc: 'Switch model', common: true},
    {cmd: '/mode', desc: 'Switch agent mode', common: true},
    {cmd: '/clear', desc: 'Clear current conversation', common: true, danger: true},
  ],
  gemini: [
    {cmd: '/clear', desc: 'Clear conversation and start fresh', common: true, danger: true},
    {cmd: '/compress', desc: 'Compress chat history to save context', common: true},
    {cmd: '/chat', desc: 'Save or resume a chat checkpoint', common: true},
    {cmd: '/model', desc: 'Switch model', common: true},
    {cmd: '/stats', desc: 'Show session token and usage stats', common: true},
    {cmd: '/help', desc: 'Show all commands', common: true},
  ],
};

const SNIPPETS_STORAGE_KEY = 'omni_snippets';
const DEFAULT_SNIPPETS = [
  'Continue',
  'Run full test suite and report results',
  'Summarize conclusions and changed files only',
  'Investigate root cause only — do not edit code yet',
];
let paletteTab = 'commands';

function getSavedSnippets() {
  try {
    const raw = localStorage.getItem(SNIPPETS_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) {
        return parsed.filter(s => typeof s === 'string' && s.trim()).slice(0, 30);
      }
    }
  } catch (e) {}
  return DEFAULT_SNIPPETS.map(s => tr(s));
}

function saveSnippets(list) {
  try {
    localStorage.setItem(SNIPPETS_STORAGE_KEY, JSON.stringify(list.slice(0, 30)));
  } catch (e) {}
}

function switchPaletteTab(tab) {
  paletteTab = tab === 'snippets' ? 'snippets' : 'commands';
  const cmdBtn = document.getElementById('paletteTabCommands');
  const snipBtn = document.getElementById('paletteTabSnippets');
  if (cmdBtn) cmdBtn.setAttribute('aria-selected', String(paletteTab === 'commands'));
  if (snipBtn) snipBtn.setAttribute('aria-selected', String(paletteTab === 'snippets'));
  const search = document.getElementById('cmdSearch');
  if (search) {
    search.placeholder = tr(paletteTab === 'snippets' ? 'Search snippets…' : 'Search commands…');
  }
  const addRow = document.getElementById('snippetAddRow');
  if (addRow) addRow.hidden = paletteTab !== 'snippets';
  filterCommands();
}

function addCustomSnippet() {
  const input = document.getElementById('snippetNewInput');
  if (!input) return;
  const text = input.value.trim();
  if (!text) return;
  const list = getSavedSnippets();
  if (!list.includes(text)) list.unshift(text);
  saveSnippets(list);
  input.value = '';
  filterCommands();
}

function deleteCustomSnippet(index) {
  const list = getSavedSnippets();
  if (index < 0 || index >= list.length) return;
  list.splice(index, 1);
  saveSnippets(list);
  filterCommands();
}

function insertSnippet(text) {
  closePalette();
  const input = document.getElementById('termInput');
  if (!input) return;
  input.value = input.value ? `${input.value.trimEnd()} ${text}` : text;
  if (typeof rememberReplyDraft === 'function') rememberReplyDraft('inline');
  input.focus();
}

function sendSnippet(text) {
  closePalette();
  if (typeof sendReply === 'function') sendReply(null, text);
}

function getAgentCommands() {
  const a = agents.find(x => x.pane_id === activePane);
  if (!a) return [];
  const key = (a.agent || '').toLowerCase();
  if (COMMANDS[key]) return COMMANDS[key];
  if (key.startsWith('agy') || key.startsWith('antigravity')) return COMMANDS.agy;
  if (key.startsWith('claude')) return COMMANDS.claude;
  if (key.startsWith('codex')) return COMMANDS.codex;
  if (key.startsWith('pi') || key === 'kiro') return COMMANDS.pi;
  if (key.startsWith('opencode')) return COMMANDS.opencode;
  if (key.startsWith('cursor')) return COMMANDS.cursor;
  if (key.startsWith('gemini')) return COMMANDS.gemini;
  return COMMANDS.claude;
}

function openCommandPalette() {
  if(window.cue) cue('page');
  document.getElementById('cmdPalette').style.display = '';
  navPush('palette', hidePalette);
  document.getElementById('cmdSearch').value = '';
  switchPaletteTab(paletteTab);
  document.getElementById('cmdSearch').focus();
}
function closePalette() { navClose('palette', hidePalette); }
function hidePalette() { document.getElementById('cmdPalette').style.display = 'none'; }

function filterCommands() {
  const q = (document.getElementById('cmdSearch').value || '').toLowerCase();
  const el = document.getElementById('cmdList');
  if (paletteTab === 'snippets') {
    const all = getSavedSnippets();
    const matched = all
      .map((text, idx) => ({text, idx}))
      .filter(item => !q || item.text.toLowerCase().includes(q));
    if (!matched.length) {
      const empty = document.createElement('div');
      empty.style.cssText = 'padding:20px;text-align:center;color:var(--muted);font-size:0.8rem';
      empty.textContent = tr('No snippets match');
      el.replaceChildren(empty);
      return;
    }
    el.replaceChildren(...matched.map(({text, idx}) => {
      const row = document.createElement('div');
      row.className = 'snippet-row';
      const body = document.createElement('button');
      body.type = 'button';
      body.className = 'snippet-insert';
      body.textContent = text;
      body.title = tr('Insert');
      body.addEventListener('click', () => insertSnippet(text));
      const sendBtn = document.createElement('button');
      sendBtn.type = 'button';
      sendBtn.className = 'snippet-send';
      sendBtn.textContent = tr('Send');
      sendBtn.addEventListener('click', () => sendSnippet(text));
      const delBtn = document.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'snippet-del';
      delBtn.setAttribute('aria-label', tr('Delete'));
      delBtn.textContent = '×';
      delBtn.addEventListener('click', () => deleteCustomSnippet(idx));
      row.append(body, sendBtn, delBtn);
      return row;
    }));
    return;
  }
  const cmds = getAgentCommands();
  const filtered = q ? cmds.filter(c => c.cmd.includes(q) || c.desc.toLowerCase().includes(q)) : cmds.filter(c => c.common);
  if (!filtered.length) {
    const empty = document.createElement('div');
    empty.style.cssText = 'padding:20px;text-align:center;color:var(--muted);font-size:0.8rem';
    empty.textContent = 'No commands match';
    el.replaceChildren(empty);
    return;
  }
  el.replaceChildren(...filtered.map(c => {
    const row = document.createElement('div');
    row.setAttribute('role', 'button');
    row.tabIndex = 0;
    row.style.cssText = 'padding:10px 12px;border-radius:8px;cursor:pointer;display:flex;align-items:center;gap:8px;margin-bottom:2px;transition:background 0.15s';
    row.addEventListener('click', () => runCommand(c.cmd));
    row.addEventListener('keydown', e => { if (e.key === 'Enter') runCommand(c.cmd); });
    row.addEventListener('mouseover', () => { row.style.background = 'var(--border)'; });
    row.addEventListener('mouseout', () => { row.style.background = ''; });
    const name = document.createElement('span');
    name.style.cssText = `font-family:monospace;font-weight:600;font-size:0.85rem;${c.danger ? 'color:var(--red)' : 'color:var(--blue)'}`;
    name.textContent = c.cmd;
    const desc = document.createElement('span');
    desc.style.cssText = 'flex:1;font-size:0.75rem;color:var(--muted)';
    desc.textContent = c.desc;
    row.append(name, desc);
    return row;
  }));
}

function runCommand(cmd) {
  closePalette();
  if (!ws || !activePane) return;
  ws.send(JSON.stringify({type:'send_text', pane_id: activePane, text: cmd}));
  ws.send(JSON.stringify({type:'send_keys', pane_id: activePane, keys:['Enter']}));
  setTimeout(refreshPane, 500);
}

