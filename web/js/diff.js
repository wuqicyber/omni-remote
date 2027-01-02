// ---------------------------------------------------------------- diffs
//
// The relay ships a file edit as `-`/`+`/context lines with no `@@` header, because Edit's two
// sides are fragments of a file and any line number would be relative to the fragment (see
// transcript.py). A jump between hunks arrives as a bare `...` row.
function diffFragment(diff) {
  const block = document.createElement('div');
  block.className = 'diff';
  for (const line of String(diff ?? '').split('\n')) {
    const row = document.createElement('div');
    if (line === '...') { row.className = 'diff-line gap'; row.textContent = '⋯'; }
    else if (line.startsWith('=== ')) {
      row.className = 'diff-line file';
      row.textContent = line.slice(4);
    } else {
      const mark = line[0];
      row.className = 'diff-line ' + (mark === '+' ? 'add' : mark === '-' ? 'del' : 'ctx');
      // The leading marker is carried by the row's colour and its own gutter cell, so the text
      // keeps its real indentation instead of being shifted one column by a `+`.
      row.textContent = (mark === '+' || mark === '-' || mark === ' ') ? line.slice(1) : line;
      // The gutter is a fixed-width cell fed by `content: attr(data-mark)`, so a context
      // line leaves it empty rather than carrying a space character in the source.
      row.dataset.mark = mark === '+' ? '+' : mark === '-' ? '-' : '';
    }
    block.appendChild(row);
  }
  return block;
}

function handleMessage(msg) {
  if (handleUploadMessage(msg)) return;
  if (settleReplyMessage(msg)) return;
  if (settleTabLaunch(msg)) return;
  if (msg.type === 'sessions') {
    if (sessionState && JSON.stringify(sessionState.sources) !== JSON.stringify(msg.sources)) {
      inboxOpenKey = null;
      tabMapSelection = null;
    }
    sessionState = msg;
    renderSessionSelector();
    return;
  }
  if ((msg.type === 'error' || msg.type === 'command_result')
      && typeof msg.request_id === 'string' && msg.request_id.startsWith('inbox-esc-')) {
    showOmniToast(msg.ok ? 'Esc sent' : `Esc not sent: ${msg.message || 'request failed'}`);
    return;
  }
  if (msg.type === 'command_result' && msg.command === 'scroll_pane') {
    if (msg.pane_id === activePane && typeof msg.alt_screen === 'boolean') {
      paneAltScreen = msg.alt_screen;
      if (!paneAltScreen) {
        paneAltScrolledUp = false;
        if (typeof resetAltScrollQueue === 'function') resetAltScrollQueue();
      }
      if (typeof updateScrollFab === 'function') updateScrollFab();
    }
    return;
  }
  const spaceCommand = msg.type === 'tab_created' || (msg.type === 'command_result'
    && ['focus', 'rename_tab', 'close_tab', 'rename_agent'].includes(msg.command));
  if (spaceCommand) {
    if (msg.ok === true) {
      if (window.cue) cue('success');
    } else {
      showOmniToast(tr('The action was not confirmed.'));
    }
    return;
  }
  if (msg.type === 'error' && msg.request_id === history_.requestId && history_.loading) {
    receiveHistory({request_id: msg.request_id, unavailable: 'error'});
    return;
  }
  if (msg.type === 'error') {
    if ((msg.scope === 'send_text' || msg.scope === 'respond' || msg.scope === 'send_keys')
        && (!msg.pane_id || msg.pane_id === activePane)) {
      showSendError(msg.message || (msg.scope === 'send_keys' ? 'Key could not be sent.' : 'Not sent. Your draft is kept.'));
    } else if (window.cue) cue('error');
    // A question refusal is attributable -- the relay names the scope, the pane and the option --
    // so it can be shown against the control that caused it instead of only being heard. The
    // relay re-broadcasts the pane's real state straight after, and that rebuild is what draws
    // this; nothing here needs to touch the DOM.
    if (msg.scope === 'question_toggle' || msg.scope === 'question_submit') {
      questionError = {pane_id: msg.pane_id, option: msg.option || '', message: msg.message || '', at: Date.now()};
    }
    switchingSession = false;
    render({fromRelay: true});
    return;
  }
  if (msg.type === 'agents') {
    const reconnectingPane = relayConnection === 'syncing' ? activePane : null;
    const previous = activePane ? paneById(activePane) : null;
    switchingSession = false;
    if (msg.spaces) spaces = msg.spaces;
    if (Array.isArray(msg.panes)) shellPanes = msg.panes;
    // Absent from an older relay and demo-worker, which is what keeps the attach button hidden.
    uploadMaxBytes = Number(msg.upload_max_bytes) > 0 ? Number(msg.upload_max_bytes) : 0;
    updateAttachButton();
    // Track timeline on status changes
    for (const a of msg.agents) {
      const prev = prevStatuses[a.pane_id];
      if (prev && prev !== a.status) {
        timeline.unshift({project: a.project, agent: a.agent, status: a.status, time: new Date()});
        if (timeline.length > 100) timeline.pop();
      }
      prevStatuses[a.pane_id] = a.status;
    }
    const previousAgents = new Map(agents.map(agent => [agent.pane_id, agent]));
    agents = msg.agents.map(agent => {
      const previous = previousAgents.get(agent.pane_id);
      if (agent.status !== 'blocked' || !previous) return agent;
      return {
        ...agent,
        prompt: previous.prompt,
        options: previous.options,
        multi_options: previous.multi_options,
        interaction: previous.interaction,
        text_field: previous.text_field,
        text_value: previous.text_value,
        multi: previous.multi,
        prompt_id: previous.prompt_id,
        selected_options: previous.selected_options,
        question_meta: previous.question_meta,
      };
    });
    const pane = activePane && paneById(activePane);
    const wasConversation = isConversationView();
    let openBoundChat = false;
    if (previous?.chat_target && pane?.chat_target !== previous.chat_target) {
      if (followNativeChatTarget(pane)) {
        openBoundChat = !!pane.chat_target && wasConversation;
      } else {
        showTerminalMode();
        showSendError(tr('The destination changed. Reopen the pane before sending.'));
      }
    } else if (pane?.agent !== previous?.agent || (!previous?.chat_target && pane?.chat_target)) {
      openBoundChat = !!adoptNativeReplyTarget(previous, pane) && !!pane?.chat_target
        && !terminalViewPinned && (wasConversation || preferChatView);
    } else if (pane?.has_session === true && wasConversation && history_.unsupportedPanel
        && (previous?.has_session === false || history_.unavailable === 'target-changed')) {
      openBoundChat = true;
    }
    if (activePane && (pane || previous?.chat_target)) {
      if (pane?.agent !== previous?.agent || pane?.model !== previous?.model) {
        renderTerminalTitle(pane, activePane);
        if (pane && pane?.agent !== previous?.agent) refreshForLayoutChange(pane);
      }
      renderSessionModes(pane);
    }
    if (relayConnection === 'syncing') setStatus('connected');
    if (openBoundChat) {
      resetHistoryDisclosures();
      openHistory(!wasConversation);
    }
    render({fromRelay: true});
    openPendingPane();
    openLaunchedPane();
    if (reconnectingPane && activePane === reconnectingPane && pane) mirrorTick();
  }
  else if (msg.type === 'agent_update') {
    const update = msg.agent;
    if (!update || !update.pane_id) return;
    const existing = agents.find(a => a.pane_id === update.pane_id);
    const previousStatus = existing?.status || prevStatuses[update.pane_id];
    if (existing) Object.assign(existing, update);
    else agents.push({...update});
    if (previousStatus && previousStatus !== update.status) {
      timeline.unshift({project: update.project, agent: update.agent, status: update.status, time: new Date()});
      if (timeline.length > 100) timeline.pop();
    }
    prevStatuses[update.pane_id] = update.status;
    if (update.pane_id === activePane) refreshForLayoutChange(paneById(activePane));
    render({fromRelay: true});
  }
  else if (msg.type === 'blocked') {
    const a = agents.find(x => x.pane_id === msg.pane_id);
    if (a) {
      a.status='blocked';
      a.prompt=msg.prompt;
      a.prompt_id=msg.prompt_id;
      a.options=msg.options;
      a.selected_options=msg.selected_options||[];
      a.multi_options=msg.multi_options||[];
      a.interaction=msg.interaction;
      a.text_field=!!msg.text_field;
      a.text_value=msg.text_value||'';
      a.multi=msg.multi;
      a.question_meta=msg.question_meta||null;
    }
    else agents.push({...msg, status:'blocked'});
    // Only for a block the reader has not been told about. `update` marks a re-broadcast of a
    // pane already announced -- which now includes the one the relay sends after every toggle, so
    // an unguarded chime sounded the agent-needs-you alert on each of the reader's own taps. The
    // same flag already gates the timeline entry below and the web push on the relay's side.
    if(window.cue && !msg.update) cue('chime');
    if (!msg.update) {
      timeline.unshift({project: msg.project, agent: msg.agent, status: 'blocked', time: new Date()});
      if (timeline.length > 100) timeline.pop();
    }
    render({fromRelay: true});
    if (msg.pane_id===activePane) openTerminal(activePane);
  } else if (msg.type === 'pane_content' && msg.pane_id === activePane) {
    receivePaneRead(msg);
  } else if (msg.type === 'pane_layout') {
    receiveTabMap(msg);
  } else if (msg.type === 'history' && msg.pane_id === activePane) {
    if (relayConnection === 'syncing') return;
    receiveHistory(msg);
  } else if (msg.type === 'git_status') {
    if (typeof receiveGitStatus === 'function') receiveGitStatus(msg);
  } else if (msg.type === 'git_diff') {
    if (typeof receiveGitDiff === 'function') receiveGitDiff(msg);
  } else if (msg.type === 'file_list') {
    if (typeof receiveFileList === 'function') receiveFileList(msg);
  }
}

// A missing id must NOT reach the key as the string "undefined". It did, and everything downstream
// read `local|undefined` as a real space: splitKey handed back the truthy "undefined", render()'s
// `!k.endsWith('|')` guard let it through, and a relay that reports no hierarchy at all -- the demo
// worker, any relay older than `spaces` -- got one fabricated group per host, named after whichever
// project happened to be first, with its blocked agent buried inside it.
function spaceKey(host, id) { return `${host || 'local'}|${id || ''}`; }
function agentWorkspaceKey(a) { return spaceKey(a.host, a.workspace_id); }
function agentTabKey(a) { return spaceKey(a.host, a.tab_id); }

function workspaceRows() {
  if (spaces.workspaces.length) {
    // herdr's own list: the label the operator gave the space, the number they see on it, and the
    // full pane count -- including the shell panes the relay does not list, which is how a space
    // can legitimately show up here holding no agents at all.
    return spaces.workspaces.map(w => ({
      key: spaceKey(w.host, w.workspace_id), id: w.workspace_id, host: w.host || 'local',
      name: w.label || w.workspace_id, number: w.number || 0,
      focused: !!w.focused, paneCount: w.pane_count || 0,
    })).sort((a, b) => a.number - b.number);
  }
  // No hierarchy from this relay: group by the ids on the agents and name each space after a
  // pane's project, which is the best guess available.
  const seen = new Map();
  for (const a of agents) {
    if (!a.workspace_id) continue;
    const key = agentWorkspaceKey(a);
    if (!seen.has(key)) {
      seen.set(key, {key, id: a.workspace_id, host: a.host || 'local',
                     name: a.project || a.workspace_id, number: 0, focused: false, paneCount: 0});
    }
  }
  return [...seen.values()];
}

function tabRows(workspaceKey) {
  if (spaces.tabs.length) {
    return spaces.tabs
      .filter(t => spaceKey(t.host, t.workspace_id) === workspaceKey)
      .map(t => ({
        key: spaceKey(t.host, t.tab_id), id: t.tab_id, host: t.host || 'local',
        // A rename is a label that is not a bare integer -- NOT one that differs from `number`.
        // Live on this host: `wT:t4` has label "2" and number 4, because herdr's label is the tab's
        // POSITION in its space while the number is a separate counter. Comparing the two called
        // that a rename and rendered a heading reading `2` beside one reading `Tab 1`. And the
        // position is the right thing to show: it is what the desk shows.
        name: /^\d+$/.test((t.label || '').trim()) || !t.label ? tr('Tab {number}', {number: t.label || t.number}) : t.label,
        number: t.number || 0, focused: !!t.focused, paneCount: t.pane_count || 0,
      }))
      .sort((a, b) => a.number - b.number);
  }
  const seen = new Map();
  agents.filter(a => agentWorkspaceKey(a) === workspaceKey).forEach((a) => {
    if (!a.tab_id || seen.has(agentTabKey(a))) return;
    seen.set(agentTabKey(a), {key: agentTabKey(a), id: a.tab_id, host: a.host || 'local',
                              name: a.label || tr('Tab {number}', {number: seen.size + 1}), number: seen.size + 1,
                              focused: false, paneCount: 0});
  });
  return [...seen.values()];
}

