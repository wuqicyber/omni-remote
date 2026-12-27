// ---- Multi-host Fleet Aggregation & Quick Host Switcher --------------------
//
// Lets operators monitor multiple saved relays simultaneously in one Inbox and
// switch hosts in a single tap. Zero extra sockets are opened when fewer than
// two relays are saved or when aggregation is turned off.

const FLEET_AGG_KEY = 'omni_fleet_aggregate';
let fleetAggregate = false;
try {
  fleetAggregate = localStorage.getItem(FLEET_AGG_KEY) === '1';
} catch (e) {}

const fleetPeers = new Map(); // normalizedUrl -> peer state

function normalizeRelayUrl(raw) {
  if (!raw || typeof raw !== 'string') return '';
  try {
    const u = new URL(raw);
    return (u.origin + u.pathname).replace(/\/+$/, '');
  } catch (e) {
    return raw.trim().replace(/\/+$/, '');
  }
}

function fleetHostLabel(url, fallback) {
  if (fallback) return fallback;
  try { return new URL(url).hostname || url; } catch (e) { return url || 'Host'; }
}

function fleetWsUrlFor(url, token) {
  let wsUrl = url;
  if (wsUrl.startsWith('http://')) wsUrl = 'ws://' + wsUrl.slice(7);
  else if (wsUrl.startsWith('https://')) wsUrl = 'wss://' + wsUrl.slice(8);
  let sameOriginHttp = false;
  try {
    const parsed = new URL(wsUrl);
    sameOriginHttp = (location.protocol === 'http:' || location.protocol === 'https:') && parsed.host === location.host;
  } catch (e) {}
  if (token && !sameOriginHttp) {
    wsUrl += (wsUrl.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(token);
  }
  return wsUrl;
}

function closeFleetPeer(key) {
  const peer = fleetPeers.get(key);
  if (!peer) return;
  if (peer.reconnectTimer) {
    clearTimeout(peer.reconnectTimer);
    peer.reconnectTimer = null;
  }
  if (peer.ws) {
    peer.ws.onopen = peer.ws.onclose = peer.ws.onerror = peer.ws.onmessage = null;
    try { peer.ws.close(); } catch (e) {}
    peer.ws = null;
  }
  fleetPeers.delete(key);
}

function closeAllFleetPeers() {
  for (const key of [...fleetPeers.keys()]) closeFleetPeer(key);
}

function connectFleetPeer(key) {
  const peer = fleetPeers.get(key);
  if (!peer || !fleetAggregate) return;
  if (peer.ws && peer.ws.readyState <= WebSocket.OPEN) return;
  if (peer.reconnectTimer) {
    clearTimeout(peer.reconnectTimer);
    peer.reconnectTimer = null;
  }
  peer.status = 'connecting';
  let sock;
  try {
    sock = new WebSocket(fleetWsUrlFor(peer.url, peer.token));
  } catch (e) {
    peer.status = 'disconnected';
    renderFleetHostBar();
    return;
  }
  peer.ws = sock;
  sock.onopen = () => {
    if (peer.ws !== sock) return;
    peer.delay = 3000;
    peer.status = 'connected';
    renderFleetHostBar();
  };
  sock.onclose = () => {
    if (peer.ws !== sock) return;
    peer.ws = null;
    peer.status = 'disconnected';
    renderFleetHostBar();
    if (!fleetAggregate || !fleetPeers.has(key)) return;
    const wait = peer.delay;
    peer.delay = Math.min(peer.delay * 2, 60000);
    peer.reconnectTimer = setTimeout(() => {
      peer.reconnectTimer = null;
      connectFleetPeer(key);
    }, wait);
  };
  sock.onerror = () => {
    if (peer.ws !== sock) return;
    peer.status = 'disconnected';
    renderFleetHostBar();
  };
  sock.onmessage = (e) => {
    if (peer.ws !== sock) return;
    let msg;
    try { msg = JSON.parse(e.data); } catch (err) { return; }
    handleFleetPeerMessage(peer, msg);
  };
  renderFleetHostBar();
}

function decorateFleetAgent(peer, raw) {
  return {
    ...raw,
    host: peer.name,
    _fleetUrl: peer.url,
    _fleetName: peer.name,
  };
}

function handleFleetPeerMessage(peer, msg) {
  if (!msg || typeof msg !== 'object') return;
  if (msg.type === 'agents' && Array.isArray(msg.agents)) {
    const prev = new Map(peer.agents.map(a => [a.pane_id, a]));
    peer.agents = msg.agents.map(a => {
      const old = prev.get(a.pane_id);
      const merged = (a.status === 'blocked' && old) ? { ...old, ...a } : a;
      return decorateFleetAgent(peer, merged);
    });
    renderFleetHostBar();
    if (typeof render === 'function') render({ fromRelay: true });
  } else if (msg.type === 'agent_update' && msg.agent?.pane_id) {
    const idx = peer.agents.findIndex(a => a.pane_id === msg.agent.pane_id);
    const updated = decorateFleetAgent(peer, msg.agent);
    if (idx >= 0) peer.agents[idx] = { ...peer.agents[idx], ...updated };
    else peer.agents.push(updated);
    renderFleetHostBar();
    if (typeof render === 'function') render({ fromRelay: true });
  } else if (msg.type === 'blocked' && msg.pane_id) {
    const existing = peer.agents.find(a => a.pane_id === msg.pane_id);
    if (existing) {
      Object.assign(existing, msg, { status: 'blocked', host: peer.name, _fleetUrl: peer.url, _fleetName: peer.name });
    } else {
      peer.agents.push(decorateFleetAgent(peer, { ...msg, status: 'blocked' }));
    }
    if (!msg.update) {
      if (window.cue) cue('chime');
      if (typeof showOmniToast === 'function') {
        showOmniToast(`${peer.name}: ${msg.project || msg.pane_id} ${tr('Needs you')}`);
      }
    }
    renderFleetHostBar();
    if (typeof render === 'function') render({ fromRelay: true });
  }
}

function toggleFleetAggregate(forceValue) {
  fleetAggregate = typeof forceValue === 'boolean' ? forceValue : !fleetAggregate;
  try { localStorage.setItem(FLEET_AGG_KEY, fleetAggregate ? '1' : '0'); } catch (e) {}
  syncFleetConnections();
  if (typeof renderSessions === 'function') renderSessions();
  if (typeof render === 'function') render();
}

function syncFleetConnections() {
  const sessions = typeof getSessions === 'function' ? getSessions() : [];
  const primaryNorm = normalizeRelayUrl(wsRelayUrl || savedUrl || localStorage.getItem('herdr_relay_url') || '');
  if (!fleetAggregate || sessions.length < 2) {
    closeAllFleetPeers();
    renderFleetHostBar();
    return;
  }
  const desired = new Map();
  for (const s of sessions) {
    const norm = normalizeRelayUrl(s.url);
    if (!norm || norm === primaryNorm) continue;
    desired.set(norm, s);
  }
  for (const key of [...fleetPeers.keys()]) {
    if (!desired.has(key)) closeFleetPeer(key);
  }
  for (const [norm, s] of desired.entries()) {
    const existing = fleetPeers.get(norm);
    if (existing) {
      existing.name = fleetHostLabel(s.url, s.name);
      existing.token = s.token || '';
      if (!existing.ws && !existing.reconnectTimer) connectFleetPeer(norm);
    } else {
      fleetPeers.set(norm, {
        name: fleetHostLabel(s.url, s.name),
        url: s.url,
        token: s.token || '',
        ws: null,
        status: 'connecting',
        agents: [],
        reconnectTimer: null,
        delay: 3000,
      });
      connectFleetPeer(norm);
    }
  }
  renderFleetHostBar();
}

function fleetExtraAgents() {
  if (!fleetAggregate || activeNavMode !== 'inbox' || activeWorkspace) return [];
  const out = [];
  for (const peer of fleetPeers.values()) {
    for (const a of peer.agents) {
      if (typeof matchesOmniFilter === 'function' && !matchesOmniFilter(a)) continue;
      out.push(a);
    }
  }
  return out;
}

function switchFleetHost(idx) {
  const sessions = typeof getSessions === 'function' ? getSessions() : [];
  const s = sessions[idx];
  if (!s) return;
  const targetNorm = normalizeRelayUrl(s.url);
  const currentNorm = normalizeRelayUrl(wsRelayUrl || savedUrl || '');
  if (targetNorm === currentNorm) return;
  if (typeof closeTerminal === 'function' && activePane) closeTerminal();
  document.getElementById('relayUrl').value = s.url;
  document.getElementById('relayToken').value = s.token || '';
  localStorage.setItem('herdr_relay_url', s.url);
  localStorage.setItem('herdr_relay_token', s.token || '');
  connect();
  syncFleetConnections();
  if (typeof renderSessions === 'function') renderSessions();
}

function openFleetPane(peerUrl, paneId) {
  const sessions = typeof getSessions === 'function' ? getSessions() : [];
  const targetNorm = normalizeRelayUrl(peerUrl);
  const idx = sessions.findIndex(s => normalizeRelayUrl(s.url) === targetNorm);
  if (idx < 0) return;
  pendingPane = paneId;
  herdSnapshotSeen = false;
  switchFleetHost(idx);
}

function renderFleetHostBar() {
  const bar = document.getElementById('fleetHostBar');
  if (!bar) return;
  const sessions = typeof getSessions === 'function' ? getSessions() : [];
  if (sessions.length < 2) {
    bar.hidden = true;
    bar.replaceChildren();
    return;
  }
  bar.hidden = false;
  const primaryNorm = normalizeRelayUrl(wsRelayUrl || savedUrl || localStorage.getItem('herdr_relay_url') || '');
  const primaryNeeds = agents.filter(a => typeof bucketOf === 'function' && bucketOf(a) === 'needs').length;
  const primaryWork = agents.filter(a => a.status === 'working').length;
  let totalNeeds = primaryNeeds;
  for (const peer of fleetPeers.values()) {
    totalNeeds += peer.agents.filter(a => typeof bucketOf === 'function' && bucketOf(a) === 'needs').length;
  }

  const pills = [];
  const aggBtn = document.createElement('button');
  aggBtn.type = 'button';
  aggBtn.className = 'fleet-pill fleet-all';
  aggBtn.id = 'fleetAggregateBtn';
  aggBtn.setAttribute('aria-pressed', String(fleetAggregate));
  aggBtn.innerHTML = `<span>${escapeHtml(tr('All Hosts'))}</span>`
    + (totalNeeds ? `<span class="fleet-pill-badge needs">${totalNeeds}</span>` : '');
  aggBtn.addEventListener('click', () => toggleFleetAggregate());
  pills.push(aggBtn);

  sessions.forEach((s, idx) => {
    const norm = normalizeRelayUrl(s.url);
    const isPrimary = norm === primaryNorm;
    const peer = fleetPeers.get(norm);
    const status = isPrimary ? (relayConnection === 'connected' ? 'connected' : 'connecting')
      : (peer ? peer.status : 'idle');
    const list = isPrimary ? agents : (peer ? peer.agents : []);
    const needs = list.filter(a => typeof bucketOf === 'function' && bucketOf(a) === 'needs').length;
    const work = list.filter(a => a.status === 'working').length;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'fleet-pill';
    btn.dataset.fleetHost = norm;
    if (isPrimary) btn.setAttribute('aria-current', 'true');
    const countBadge = needs
      ? `<span class="fleet-pill-badge needs">${needs}</span>`
      : work ? `<span class="fleet-pill-badge working">${work}</span>` : '';
    btn.innerHTML = `<span class="fleet-dot ${status}" aria-hidden="true"></span>`
      + `<span>${escapeHtml(fleetHostLabel(s.url, s.name))}</span>${countBadge}`;
    btn.addEventListener('click', () => switchFleetHost(idx));
    pills.push(btn);
  });
  bar.replaceChildren(...pills);
}

document.addEventListener('DOMContentLoaded', () => {
  syncFleetConnections();
});
