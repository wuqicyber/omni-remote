// --- Nav Tray (collie-style) ---
let keyQueue = [], armedMod = null, ctrlConfirm = null;
const CTRL_PRESETS = [
  {label:'Ctrl C', keys:['ctrl+c']},
  {label:'Ctrl D', keys:['ctrl+d'], danger:true},
  {label:'Ctrl U', keys:['ctrl+u']},
  {label:'Ctrl R', keys:['ctrl+r']},
  {label:'Ctrl L', keys:['ctrl+l']},
  {label:'Ctrl Z', keys:['ctrl+z'], danger:true},
  // herdr's key validator refuses Home/End in every spelling; the relay turns these two into the
  // CSI bytes a terminal sends (ESC[1;5H / ESC[1;5F) and delivers them as text instead.
  {label:'Ctrl Home', keys:['ctrl+Home']},
  {label:'Ctrl End', keys:['ctrl+End']},
];
const DANGER_KEYS = new Set(['ctrl+c','ctrl+d','ctrl+z']);

function fireKey(k) {
  if(window.cue) cue('tick');
  const composed = armedMod ? `${armedMod}+${k}` : k;
  if (keyQueue.length > 0 || armedMod) {
    keyQueue.push(composed);
    armedMod = null;
    if(window.cue) cue('droplet');
    renderKeyQueue();
    renderMods();
  } else {
    sendKeys([composed]);
  }
}

function armMod(m) {
  armedMod = armedMod === m ? null : m;
  if(window.cue) cue('toggle');
  renderMods();
}

const FN_KEYS = [
  ['F1', 'F1'], ['F2', 'F2'], ['F3', 'F3'], ['F4', 'F4'], ['F5', 'F5'], ['F6', 'F6'],
  ['F7', 'F7'], ['F8', 'F8'], ['F9', 'F9'], ['F10', 'F10'], ['F11', 'F11'], ['F12', 'F12'],
  ['Backspace', 'Bksp', 'Backspace'], ['Delete', 'Del', 'Delete'], ['Home', 'Home'],
  ['End', 'End'], ['__alt__', 'Alt', 'Alt modifier'], ['?', '?', 'Shortcuts (?)'],
  ['ctrl+o', '^O', 'Ctrl+O'], ['ctrl+g', '^G', 'Ctrl+G'], ['ctrl+t', '^T', 'Ctrl+T'],
  ['ctrl+p', '^P', 'Ctrl+P'], ['ctrl+n', '^N', 'Ctrl+N'], ['ctrl+w', '^W', 'Ctrl+W'],
];
const DOM_KEY_TO_RELAY = Object.freeze({
  Enter: 'Enter', Escape: 'Escape', Tab: 'Tab', Backspace: 'Backspace', Delete: 'Delete',
  ArrowUp: 'Up', ArrowDown: 'Down', ArrowLeft: 'Left', ArrowRight: 'Right',
  PageUp: 'PageUp', PageDown: 'PageDown', Home: 'Home', End: 'End', ' ': 'Space',
  F1: 'F1', F2: 'F2', F3: 'F3', F4: 'F4', F5: 'F5', F6: 'F6',
  F7: 'F7', F8: 'F8', F9: 'F9', F10: 'F10', F11: 'F11', F12: 'F12',
});
let kbdCaptureActive = false;

function renderMods() {
  const s = document.getElementById('modShift');
  const c = document.getElementById('modCtrl');
  const a = document.getElementById('modAlt');
  if (s) s.classList.toggle('armed', armedMod === 'shift');
  if (c) c.classList.toggle('armed', armedMod === 'ctrl');
  if (a) a.classList.toggle('armed', armedMod === 'alt');
}

function renderKeyQueue() {
  const strip = document.getElementById('keyQueueStrip');
  if (!keyQueue.length && !armedMod) { strip.style.display = 'none'; return; }
  strip.style.display = 'flex';
  let html = keyQueue.map((k,i) => {
    const isDanger = DANGER_KEYS.has(k.toLowerCase());
    const label = k.includes('+')
      ? k.replace('ctrl+','Ctrl ').replace('shift+','\u21e7 ').replace('alt+','Alt ')
      : k;
    return `<span class="queue-chip${isDanger?' danger':''}" onclick="removeQueueKey(${i})">${label} \u00d7</span>`;
  }).join('');
  if (armedMod) {
    const modLabel = armedMod === 'shift' ? '\u21e7' : armedMod === 'alt' ? 'Alt' : 'Ctrl';
    html += `<span style="color:var(--muted);font-size:12px;padding:4px">${modLabel} + \u2026</span>`;
  }
  html += `<span style="margin-left:auto;display:flex;gap:4px">`;
  html += `<button onclick="sendQueuedKeys()" style="padding:6px 12px;border-radius:6px;border:none;background:${keyQueue.some(k=>DANGER_KEYS.has(k.toLowerCase()))?'var(--red)':'var(--blue)'};color:var(--on-accent);font-size:12px;font-weight:600;cursor:pointer">Send</button>`;
  html += `<button onclick="clearKeyQueue()" style="padding:6px 8px;border-radius:6px;border:1px solid var(--border);background:var(--bg);color:var(--muted);font-size:12px;cursor:pointer">✕</button>`;
  html += `</span>`;
  strip.innerHTML = html;
}

function removeQueueKey(i) { keyQueue.splice(i,1); renderKeyQueue(); }
function clearKeyQueue() { keyQueue=[]; armedMod=null; renderKeyQueue(); renderMods(); }
function sendQueuedKeys() {
  if (!keyQueue.length) return;
  if(window.cue) cue('success');
  sendKeys(keyQueue);
  keyQueue=[]; armedMod=null; renderKeyQueue(); renderMods();
}

// The two docks are mutually exclusive, so both buttons are restated on every change -- opening one
// has to un-light the other, and that is easy to forget when only the opened one is touched.
function showDock(which) {
  const keys = which === 'keys';
  document.getElementById('termKeys').style.display = keys ? '' : 'none';
  document.getElementById('quickDock').style.display = which === 'quick' ? '' : 'none';
  setPressed('keysDockBtn', keys);
  setPressed('quickDockBtn', which === 'quick');
  if (typeof positionHistoryPanel === 'function') positionHistoryPanel();
  if(window.cue) cue(which ? 'page' : 'tick');
}

function toggleKeysDock() {
  showDock(document.getElementById('termKeys').style.display === 'none' ? 'keys' : null);
}

function toggleQuickDock() {
  showDock(document.getElementById('quickDock').style.display === 'none' ? 'quick' : null);
}

function quickSend(text) {
  if (sendReply(null, text)) showDock(null);
}

function switchKeyTab(tab) {
  setPressed('tabKeys', tab==='keys');
  setPressed('tabDigits', tab==='digits');
  setPressed('tabFn', tab==='fn');
  document.getElementById('presetsBtn').style.display = tab==='keys' ? '' : 'none';
  document.getElementById('keysPad').style.display = tab==='keys' ? '' : 'none';
  const dp = document.getElementById('digitsPad');
  dp.style.display = tab==='digits' ? 'grid' : 'none';
  if (tab==='digits' && !dp.innerHTML) {
    dp.innerHTML = [1,2,3,4,5,6,7,8,9].map(d => `<button class="digit-key" onclick="fireKey('${d}')">${d}</button>`).join('');
  }
  const fp = document.getElementById('fnPad');
  if (fp) {
    fp.style.display = tab==='fn' ? 'grid' : 'none';
    if (tab==='fn' && !fp.children.length) {
      const nodes = FN_KEYS.map(([key, label, accessible = label]) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = key === '__alt__' ? 'nav-key mod-key' : 'nav-key';
        if (key === '__alt__') btn.id = 'modAlt';
        btn.setAttribute('aria-label', tr(accessible));
        btn.title = tr(accessible);
        btn.textContent = label;
        btn.addEventListener('click', () => key === '__alt__' ? armMod('alt') : fireKey(key));
        return btn;
      });
      fp.replaceChildren(...nodes);
      renderMods();
    }
  }
}

function toggleKeyboardCapture(force) {
  kbdCaptureActive = typeof force === 'boolean' ? force : !kbdCaptureActive;
  setPressed('kbdCaptureBtn', kbdCaptureActive);
  const term = document.getElementById('termContent');
  if (term) {
    term.classList.toggle('kbd-captured', kbdCaptureActive);
    if (kbdCaptureActive) term.focus({preventScroll: true});
  }
  const banner = document.getElementById('kbdCaptureBanner');
  if (banner) banner.hidden = !kbdCaptureActive;
  if (typeof positionHistoryPanel === 'function') positionHistoryPanel();
  if (window.cue) cue('toggle');
}

function isEditableElement(el) {
  if (!el) return false;
  if (el.isContentEditable) return true;
  return Boolean(el.closest && el.closest('input, textarea, select, dialog[open]'));
}

function handleTerminalKeydown(e) {
  if (!kbdCaptureActive || !activePane || !ws || ws.readyState !== WebSocket.OPEN) return;
  const view = document.getElementById('terminalView');
  if (!view || !view.classList.contains('active')) return;
  if (paneContentMode() !== 'terminal') return;
  if (e.metaKey || e.isComposing || e.keyCode === 229) return;
  const palette = document.getElementById('cmdPalette');
  if (palette && palette.style.display !== 'none') return;
  if (isEditableElement(e.target)) return;
  if (['Shift', 'Control', 'Alt', 'Meta', 'CapsLock'].includes(e.key)) return;

  const special = DOM_KEY_TO_RELAY[e.key];
  const mods = [];
  if (e.ctrlKey) mods.push('ctrl');
  if (e.altKey) mods.push('alt');
  if (e.shiftKey && special) mods.push('shift');

  if (special) {
    e.preventDefault();
    const token = mods.length ? `${mods.join('+')}+${special}` : special;
    sendKeys([token], {direct: true});
    return;
  }
  if (e.key.length === 1) {
    e.preventDefault();
    if (mods.length) {
      const base = e.key.toLowerCase();
      sendKeys([`${mods.join('+')}+${base}`], {direct: true});
    } else if (/^\d$/.test(e.key) || e.key === '?') {
      sendKeys([e.key], {direct: true});
    } else {
      sendRawText(e.key);
    }
  }
}

document.addEventListener('keydown', handleTerminalKeydown);
document.getElementById('termContent')?.addEventListener('click', () => {
  if (!kbdCaptureActive) return;
  if (selectionInside(document.getElementById('termContent'))) return;
  document.getElementById('termContent')?.focus({preventScroll: true});
});

function toggleCtrlPresets() {
  const el = document.getElementById('ctrlPresets');
  const chevron = document.getElementById('ctrlChevron');
  const show = el.style.display === 'none';
  el.style.display = show ? 'grid' : 'none';
  setPressed('presetsBtn', show);
  chevron.textContent = show ? '\u25be' : '\u25b8';
  if (show && !el.innerHTML) {
    el.innerHTML = CTRL_PRESETS.map(p => {
      const cls = p.danger ? 'ctrl-key danger' : 'ctrl-key';
      return `<button class="${cls}" onclick="pressCtrl('${p.label}')">${p.label}</button>`;
    }).join('');
  }
}

function pressCtrl(label) {
  const preset = CTRL_PRESETS.find(p => p.label === label);
  if (!preset) return;
  // If composing (queue has items), just stage it
  if (keyQueue.length > 0) { keyQueue.push(...preset.keys); renderKeyQueue(); return; }
  // Two-tap confirm for danger keys
  if (preset.danger && ctrlConfirm !== label) {
    ctrlConfirm = label;
    if(window.cue) cue('error');
    const el = document.getElementById('ctrlPresets');
    el.innerHTML = CTRL_PRESETS.map(p => {
      const cls = p.danger ? (p.label===label?'ctrl-key confirm':'ctrl-key danger') : 'ctrl-key';
      const txt = p.label===label ? 'Confirm?' : p.label;
      return `<button class="${cls}" onclick="pressCtrl('${p.label}')">${txt}</button>`;
    }).join('');
    setTimeout(() => { ctrlConfirm=null; toggleCtrlPresets(); toggleCtrlPresets(); }, 3000);
    return;
  }
  ctrlConfirm = null;
  sendKeys(preset.keys);
}

function toggleArrows(){}
function hideArrows(){}
// The relay refuses any respond whose prompt_id does not match what is on the pane right now
// (herdr_relay.py, "prompt changed; refresh and try again"). This path sent none at all, so every
// quick-action button was rejected server-side while the UI cleared itself and looked like nothing
// had happened -- the pane stayed blocked and the buttons reappeared on the next broadcast. The
// caller passes the prompt_id of the agent card it drew the button from; mirror.js already did.
function respond(t, promptId){
  if(!ws||!activePane)return;
  if(window.cue)cue('success');
  ws.send(JSON.stringify({type:'respond',pane_id:activePane,prompt_id:promptId||agents.find(a=>a.pane_id===activePane)?.prompt_id||'',text:t}));
  document.getElementById('quickActions').innerHTML='';
  setTimeout(refreshPane,500);
}
let imeComposing = false, imeEndedAt = 0;
{
  const ti = document.getElementById('termInput');
  ti.addEventListener('compositionstart',()=>{imeComposing=true;});
  ti.addEventListener('compositionend',()=>{
    imeComposing=false;
    imeEndedAt=Date.now();
    rememberReplyDraft('inline');
  });
  ti.addEventListener('blur',()=>{imeComposing=false;});
  ti.addEventListener('input',()=>{
    rememberReplyDraft('inline');
    if(!document.getElementById('sendError').hidden)hideSendError();
  });
  ti.addEventListener('keydown',e=>{
    if(e.key!=='Enter')return;
    // Enter belongs to the IME while composing - intercepting it drops the preedit
    if(imeComposing||e.isComposing||e.keyCode===229)return;
    // Some Chinese IMEs emit a stray Enter right after compositionend
    if(Date.now()-imeEndedAt<80)return;
    e.preventDefault();sendText();
  });
}
// `scroll` says nothing about which axis moved, and a long line is exactly when the reader moves
// the other one. `scrollTop === 0` is true for the whole of a horizontal drag -- and permanently
// true whenever the output is shorter than the box -- so this fired loadMore on every scroll event
// sideways: measured, one wheel right took the read from 200 lines to 600 and the next to 1000,
// each answer a different content that replaced the mirror under the reader's hands. Only a
// vertical move that ARRIVES at the top is a request for more.
let mirrorScrollTop = 0;
document.getElementById('termContent').addEventListener('scroll', function() {
  const el = this;
  userScrolledUp = (el.scrollHeight - el.scrollTop - el.clientHeight) > 50;
  const moved = el.scrollTop !== mirrorScrollTop;
  mirrorScrollTop = el.scrollTop;
  if (moved && el.scrollTop === 0 && el.scrollHeight > el.clientHeight) loadMore();
});
{
  const tc = document.getElementById('termContent');
  const clampRowRatio = (el, clientY) => {
    const r = el.getBoundingClientRect();
    const raw = r.height > 0 ? (clientY - r.top) / r.height : 0.4;
    return Math.max(0.15, Math.min(0.72, raw));
  };
  const clampColRatio = (el, clientX) => {
    const r = el.getBoundingClientRect();
    const raw = r.width > 0 ? (clientX - r.left) / r.width : 0.5;
    return Math.max(0.05, Math.min(0.95, raw));
  };
  tc.addEventListener('wheel', function(e) {
    if (!paneAltScreen || !activePane || e.ctrlKey || selectionInside(this)) return;
    if (!e.deltaY || Math.abs(e.deltaY) < Math.abs(e.deltaX)) return;
    const atTop = this.scrollTop <= 1;
    const atBottom = this.scrollTop + this.clientHeight >= this.scrollHeight - 1;
    if ((e.deltaY < 0 && atTop) || (e.deltaY > 0 && atBottom)) {
      e.preventDefault();
      const px = e.deltaMode === 1 ? e.deltaY * 28 : e.deltaMode === 2 ? e.deltaY * this.clientHeight : e.deltaY;
      queueAltPaneScroll(px, clampColRatio(this, e.clientX), clampRowRatio(this, e.clientY));
    }
  }, { passive: false });
  tc.addEventListener('keydown', function(e) {
    if (kbdCaptureActive || !paneAltScreen || !activePane || isEditableElement(e.target)) return;
    if (e.key === 'PageUp' && this.scrollTop <= 1) {
      e.preventDefault();
      scrollAltPane('up', 8);
    } else if (e.key === 'PageDown' && this.scrollTop + this.clientHeight >= this.scrollHeight - 1) {
      e.preventDefault();
      scrollAltPane('down', 8);
    } else if (e.ctrlKey && e.key === 'End') {
      e.preventDefault();
      scrollAltPane('bottom', 1);
    }
  });
  let altTouch = null;
  tc.addEventListener('touchstart', function(e) {
    altTouch = null;
    if (!paneAltScreen || !activePane || e.touches.length !== 1 || selectionInside(this)) return;
    const t = e.touches[0];
    if (t.clientX <= 28) return;
    altTouch = { id: t.identifier, x: t.clientX, y: t.clientY, lastY: t.clientY, active: false };
  }, { passive: true });
  tc.addEventListener('touchmove', function(e) {
    if (!altTouch || !paneAltScreen || !activePane || e.touches.length !== 1 || selectionInside(this)) return;
    const t = Array.from(e.touches).find(x => x.identifier === altTouch.id);
    if (!t) return;
    const totalDx = t.clientX - altTouch.x;
    const totalDy = t.clientY - altTouch.y;
    if (!altTouch.active) {
      if (Math.abs(totalDy) < 6 || Math.abs(totalDy) < Math.abs(totalDx) * 1.25) return;
      const atTop = this.scrollTop <= 1;
      const atBottom = this.scrollTop + this.clientHeight >= this.scrollHeight - 1;
      if ((totalDy > 0 && atTop) || (totalDy < 0 && atBottom)) {
        altTouch.active = true;
        altTouch.lastY = t.clientY;
        if (e.cancelable) e.preventDefault();
      } else {
        return;
      }
    }
    const stepDy = t.clientY - altTouch.lastY;
    if (Math.abs(stepDy) >= 24) {
      if (e.cancelable) e.preventDefault();
      altTouch.lastY = t.clientY;
      queueAltPaneScroll(-stepDy * 1.6, clampColRatio(this, t.clientX), clampRowRatio(this, t.clientY));
    } else if (e.cancelable) {
      e.preventDefault();
    }
  }, { passive: false });
  const endAltTouch = () => { altTouch = null; };
  tc.addEventListener('touchend', endAltTouch, { passive: true });
  tc.addEventListener('touchcancel', endAltTouch, { passive: true });
}
document.getElementById('historyContent').addEventListener('scroll', function() {
  if (this.scrollTop <= 4) loadOlderHistory();
});
{
  // A keyboard can shrink and pan the visual viewport without resizing the
  // layout viewport. Leave the usual layout alone when not editing or zoomed.
  const viewport = window.visualViewport;
  const view = document.getElementById('terminalView');
  const body = document.body;
  const names = ['--term-vp-top', '--term-vp-bottom-gap', '--term-vp-page-bottom', '--term-vp-height'];
  let frame = 0;
  function fitSessionEditor() {
    frame = 0;
    const editor = document.activeElement;
    const editing = view.classList.contains('active') && view.contains(editor)
      && editor.matches('textarea, input:not([type="file"]):not([type="hidden"])');
    const layoutHeight = document.documentElement.clientHeight;
    const fit = Boolean(editing && viewport && Math.abs(viewport.scale - 1) < 0.01
      && viewport.height > 0 && viewport.height < layoutHeight - 1);
    if (fit) {
      const top = Math.max(0, viewport.offsetTop);
      const values = [top, Math.max(0, layoutHeight - top - viewport.height),
        viewport.pageTop + viewport.height, viewport.height];
      for (let i = 0; i < names.length; i++) body.style.setProperty(names[i], `${Math.floor(values[i])}px`);
    } else if (body.classList.contains('term-editor-fit')) {
      for (const name of names) body.style.removeProperty(name);
    }
    body.classList.toggle('term-editor-fit', fit);
    positionHistoryPanel();
  }
  function scheduleSessionFit() {
    if (!frame) frame = requestAnimationFrame(fitSessionEditor);
  }
  window.addEventListener('resize', scheduleSessionFit);
  if (viewport) {
    viewport.addEventListener('resize', scheduleSessionFit);
    viewport.addEventListener('scroll', scheduleSessionFit);
    view.addEventListener('focusin', scheduleSessionFit);
    view.addEventListener('focusout', scheduleSessionFit);
    view.addEventListener('pointerdown', e => {
      // Blurring the editor here can move Send out from under the pointer before click.
      if (e.button === 0 && body.classList.contains('term-editor-fit')
          && e.target.closest('#termSendBtn, #composeSendBtn')) e.preventDefault();
    });
  }
}

if (savedUrl) setTimeout(connect, 100); else showSetup();

