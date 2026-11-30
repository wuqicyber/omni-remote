// Delivery state and drafts belong to a destination, not to the shared editor DOM.
const REPLY_DRAFT_KEY = 'omni_reply_drafts';
const replyDrafts = new Map();
const replyReceipts = new Map();
const replyRequests = new Map();
let replyTarget = null;
let replySequence = 0;
try {
  for (const [key, draft] of JSON.parse(localStorage.getItem(REPLY_DRAFT_KEY) || '[]')) {
    if (typeof key === 'string' && draft && typeof draft.inline === 'string' && typeof draft.compose === 'string') {
      replyDrafts.set(key, draft);
    }
  }
} catch (e) {}

function replyEditor(kind) {
  return document.getElementById(kind === 'compose' ? 'composeInput' : 'termInput');
}

function replyDraft(key) {
  return replyDrafts.get(key) || {inline: '', compose: '', unconfirmed: false};
}

function storeReplyDraft(key, draft) {
  replyDrafts.delete(key);
  if (draft.inline || draft.compose || draft.unconfirmed) replyDrafts.set(key, draft);
  while (replyDrafts.size > 50) replyDrafts.delete(replyDrafts.keys().next().value);
  try { localStorage.setItem(REPLY_DRAFT_KEY, JSON.stringify([...replyDrafts])); } catch (e) {}
}

function getReplyTarget(id) {
  const pane = paneById(id);
  if (!pane) return null;
  const chatTarget = pane.chat_target;
  const scope = inboxKey(pane);
  const kind = pane.agent ? 'agent' : 'shell';
  const native = sourceOf(pane) !== 'herdr';
  return {id, scope, key: chatTarget ? JSON.stringify([scope, chatTarget])
    : native ? JSON.stringify([scope, kind]) : scope,
    host: pane.host || 'local', session: inboxSession(pane), chatTarget, kind};
}

function activateReplyPane(id, migrateLegacy = true) {
  replyTarget = getReplyTarget(id);
  // An explicit open can import an old unbound draft; a role change must never
  // copy the old program's draft or receipt to the new one.
  if (migrateLegacy && replyTarget && !replyTarget.chatTarget && replyTarget.key !== replyTarget.scope
      && !replyDrafts.has(replyTarget.key) && replyDrafts.has(replyTarget.scope)) {
    const legacy = replyDrafts.get(replyTarget.scope);
    replyDrafts.delete(replyTarget.scope);
    storeReplyDraft(replyTarget.key, legacy);
  }
  const draft = replyTarget ? replyDraft(replyTarget.key) : {inline: '', compose: ''};
  replyEditor('inline').value = draft.inline;
  replyEditor('compose').value = draft.compose;
  renderReplyStatus();
}

function adoptNativeReplyTarget(previous, pane) {
  // Scope is the same terminal on the same runtime and host. Never replace an established
  // chat destination; separate shell and agent drafts even before a transcript is available.
  if (!previous || !pane || !replyTarget || replyTarget.chatTarget || sourceOf(pane) === 'herdr'
      || inboxKey(previous) !== replyTarget.scope || inboxKey(pane) !== replyTarget.scope) return;
  const firstBinding = pane.chat_target && pane.has_session === true
    && (!previous.agent || previous.agent === pane.agent);
  if (pane.chat_target ? !firstBinding : Boolean(pane.agent) === (replyTarget.kind === 'agent')) return;
  hideComposeDrawer();
  hideSendError();
  cancelUploads(tr('The destination changed. The upload stopped.'));
  activateReplyPane(pane.pane_id, false);
  return true;
}

function followNativeChatTarget(pane) {
  if (!pane || !replyTarget?.chatTarget || inboxKey(pane) !== replyTarget.scope
      || !pane.agent || sourceOf(pane) === 'herdr') return false;
  const draft = replyDraft(replyTarget.key);
  if (draft.inline || draft.compose || draft.unconfirmed
      || replyEditor('inline').value || replyEditor('compose').value) return false;
  hideComposeDrawer();
  hideSendError();
  cancelUploads(tr('The destination changed. The upload stopped.'));
  activateReplyPane(pane.pane_id, false);
  return true;
}

function rememberReplyDraft(kind, requireShell = false) {
  if (!replyTarget) return;
  const draft = replyDraft(replyTarget.key);
  draft[kind] = replyEditor(kind).value;
  if (requireShell) draft.requireShell = true;
  storeReplyDraft(replyTarget.key, draft);
}

function renderReplyStatus() {
  const line = document.getElementById('replyStatus');
  const receipt = replyTarget && replyReceipts.get(replyTarget.key);
  const state = receipt?.phase || (replyTarget && replyDraft(replyTarget.key).unconfirmed ? 'unconfirmed' : '');
  const label = {
    sending: 'Sending…', sent: 'Written to terminal', rejected: 'Not sent. Your draft is kept.',
    unconfirmed: 'Delivery not confirmed. Check the terminal before resending.',
  }[state];
  line.hidden = !label;
  line.dataset.state = state;
  const message = label ? tr(label) : '';
  if (line.textContent !== message) line.textContent = message;
  for (const id of ['termSendBtn', 'composeSendBtn']) document.getElementById(id).disabled = state === 'sending';
  positionHistoryPanel();
}

function finishReply(request, phase) {
  if (replyRequests.get(request.id) !== request) return;
  replyRequests.delete(request.id);
  clearTimeout(request.timer);
  replyReceipts.set(request.target.key, {phase});
  const draft = replyDraft(request.target.key);
  draft.unconfirmed = phase === 'unconfirmed';
  const clearEditor = phase === 'sent' && request.editor && draft[request.editor] === request.text;
  if (clearEditor) draft[request.editor] = '';
  if (phase === 'sent' && request.requireShell) delete draft.requireShell;
  storeReplyDraft(request.target.key, draft);
  if (replyTarget?.key !== request.target.key) return;
  if (clearEditor && replyEditor(request.editor).value === request.text) {
    replyEditor(request.editor).value = '';
    if (request.editor === 'compose') hideComposeDrawer();
  }
  renderReplyStatus();
  if (phase === 'sent') {
    if (document.getElementById('termHistory').style.display === 'none') refreshPane();
    else loadHistory(null, true);
  }
}

function settleReplyMessage(msg) {
  if ((msg.type !== 'command_result' && msg.type !== 'error') || typeof msg.request_id !== 'string'
      || !msg.request_id.startsWith('omni-reply-')) return false;
  const request = replyRequests.get(msg.request_id);
  if (!request) return true; // late result after disconnect or timeout; never clear a newer draft
  if (msg.type === 'command_result' && msg.command !== request.command) return true;
  const phase = msg.type === 'command_result' && msg.ok === true && msg.delivery === 'written' ? 'sent'
    : msg.type === 'error' && msg.delivery !== 'unconfirmed' ? 'rejected' : 'unconfirmed';
  finishReply(request, phase);
  if (phase === 'rejected' && replyTarget?.key === request.target.key && msg.message) showSendError(msg.message);
  return true;
}

function disconnectReplies(socket) {
  for (const request of replyRequests.values()) {
    if (request.socket === socket) finishReply(request, 'unconfirmed');
  }
}

function sendReply(editor, text = replyEditor(editor).value) {
  if (!text.trim() || !activePane || !replyTarget) return false;
  const target = getReplyTarget(activePane);
  if (target?.key !== replyTarget.key || target?.kind !== replyTarget.kind || switchingSession) {
    showSendError(tr('The destination changed. Reopen the pane before sending.'));
    return false;
  }
  if ([...agents, ...shellPanes].some(p => p.pane_id === target.id && (p.host || 'local') !== target.host)) {
    showSendError(tr('Several hosts use this pane ID.'));
    return false;
  }
  if (editor) rememberReplyDraft(editor);
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    showSendError(tr('Not connected. Your text is still here.'));
    return false;
  }
  if (relayConnection === 'syncing') {
    showSendError(tr('Wait for the relay to sync. Your text is still here.'));
    return false;
  }
  if (replyReceipts.get(target.key)?.phase === 'sending') return false;
  const pane = paneById(target.id);
  const blocked = pane.status === 'blocked';
  if (blocked && !editor) {
    showSendError(tr('Answer the current prompt first.'));
    return false;
  }
  hideSendError();
  const id = `omni-reply-${Date.now()}-${++replySequence}`;
  const command = blocked || target.kind === 'shell' ? 'respond' : 'agent_prompt';
  const draft = replyDraft(target.key);
  const requireShell = !!(editor && target.kind === 'shell' && draft.requireShell);
  const request = {id, command, target, editor, text, socket: ws, requireShell};
  draft.unconfirmed = true; // a reload cannot tell whether the pending request reached the relay
  storeReplyDraft(target.key, draft);
  replyReceipts.set(target.key, {phase: 'sending'});
  replyRequests.set(id, request);
  request.timer = setTimeout(() => finishReply(request, 'unconfirmed'), 45_000);
  renderReplyStatus();
  try {
    ws.send(JSON.stringify({type: command, pane_id: target.id, text, request_id: id, host: target.host,
      session: target.session, chat_target: target.chatTarget, pane_kind: target.kind,
      require_shell: requireShell || undefined,
      prompt_id: blocked ? pane.prompt_id : undefined}));
  } catch (e) {
    finishReply(request, 'rejected');
    return false;
  }
  return true;
}

function sendText() {
  if (!imeComposing) sendReply('inline');
}

function sendComposedText() {
  sendReply('compose');
}
