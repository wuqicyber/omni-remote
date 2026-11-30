import { randomUUID } from 'node:crypto';
import { lstatSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { isAbsolute, join } from 'node:path';

// Opt-in for local Core and Rex; never changes terminal restore rules or connects to Omni.
export default function ompChat(pi) {
  const core = process.env.HC_TERMINAL_ID, rex = process.env.REX_BLOCK;
  const isRex = typeof rex === 'string' && /^block:[A-Za-z0-9_.-]{1,108}$/.test(rex);
  const terminal = isRex ? rex : core;
  if ((!isRex && !/^[A-Za-z0-9_.-]{1,115}$/.test(terminal ?? '')) || typeof process.getuid !== 'function') return;
  const dir = join(homedir(), '.cache', 'omni-remote', isRex ? 'rex-chat' : 'core-chat');
  const nonce = randomUUID();
  const destination = join(dir, `${terminal}.json`);
  const temporary = join(dir, `${terminal}-${nonce}.tmp`);
  let current;
  let timer;

  function privateDirectory() {
    const info = lstatSync(dir);
    return info.isDirectory() && info.uid === process.getuid() && !(info.mode & 0o077);
  }

  function clear() {
    try {
      if (!privateDirectory()) return;
      const file = lstatSync(destination);
      if (file.isFile() && file.uid === process.getuid() && file.size <= 4096
          && JSON.parse(readFileSync(destination, 'utf8')).nonce === nonce) {
        rmSync(destination);
      }
    } catch { /* Absent or no longer ours. */ }
  }

  function publish() {
    try {
      let path = current?.sessionManager.getSessionFile();
      if (typeof path !== 'string' || !isAbsolute(path) || !path.endsWith('.jsonl')) {
        if (!isRex) { clear(); return; }
        path = null;  // Do not briefly reuse an older Rex restore record during /new.
      }
      mkdirSync(dir, { recursive: true, mode: 0o700 });
      if (!privateDirectory()) return;
      try {
        writeFileSync(temporary, JSON.stringify({ pid: process.pid, nonce, path }), { mode: 0o600, flag: 'wx' });
        renameSync(temporary, destination);
      } finally {
        rmSync(temporary, { force: true });
      }
    } catch { /* Keep the terminal usable if the local bridge is unavailable. */ }
  }

  function adopt(ctx) {
    if (!ctx.hasUI) return;
    current = ctx;
    publish();
    if (timer == null) {
      timer = setInterval(publish, 4_000);
      timer.unref();
    }
  }

  function pause() { current = undefined; if (isRex) publish(); else clear(); }
  pi.on('session_start', (_, ctx) => adopt(ctx));
  pi.on('session_before_switch', pause);
  pi.on('session_before_branch', pause);
  pi.on('session_switch', (_, ctx) => adopt(ctx));
  pi.on('session_branch', (_, ctx) => adopt(ctx));
  // After an interrupted/cancelled switch, the next real turn reasserts its session.
  pi.on('message_end', (_, ctx) => { if (!current) adopt(ctx); });
  pi.on('session_shutdown', () => { clearInterval(timer); timer = undefined; current = undefined; clear(); });
}
