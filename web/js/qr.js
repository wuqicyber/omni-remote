// ---- Offline Local SVG QR Code Pairing (ISO/IEC 18004, Versions 1-10, ECC L) ----
//
// Encodes the pairing URL locally in the browser so the relay token never
// touches any third-party QR image service.

const QR_VER_TABLE = [
  null,
  // [totalDataCw, ecPerBlock, blocksG1, dataG1, blocksG2, dataG2, alignCoords]
  [19, 7, 1, 19, 0, 0, []],
  [34, 10, 1, 34, 0, 0, [6, 18]],
  [55, 15, 1, 55, 0, 0, [6, 22]],
  [80, 20, 1, 80, 0, 0, [6, 26]],
  [108, 26, 1, 108, 0, 0, [6, 30]],
  [136, 18, 2, 68, 0, 0, [6, 34]],
  [156, 20, 2, 78, 0, 0, [6, 22, 38]],
  [194, 24, 2, 97, 0, 0, [6, 24, 42]],
  [232, 30, 2, 116, 0, 0, [6, 26, 46]],
  [274, 18, 2, 68, 2, 69, [6, 28, 50]],
];

const QR_GF_EXP = new Uint8Array(512);
const QR_GF_LOG = new Uint8Array(256);
(() => {
  let x = 1;
  for (let i = 0; i < 255; i++) {
    QR_GF_EXP[i] = x;
    QR_GF_LOG[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11d;
  }
  for (let i = 255; i < 512; i++) QR_GF_EXP[i] = QR_GF_EXP[i - 255];
})();

function qrGfMul(a, b) {
  return (a === 0 || b === 0) ? 0 : QR_GF_EXP[QR_GF_LOG[a] + QR_GF_LOG[b]];
}

function qrRsPoly(degree) {
  let poly = [1];
  for (let i = 0; i < degree; i++) {
    const next = new Array(poly.length + 1).fill(0);
    const factor = QR_GF_EXP[i];
    for (let j = 0; j < poly.length; j++) {
      next[j] ^= poly[j];
      next[j + 1] ^= qrGfMul(poly[j], factor);
    }
    poly = next;
  }
  return poly;
}

function qrRsRemainder(data, ecCount) {
  const gen = qrRsPoly(ecCount);
  const rem = new Uint8Array(ecCount);
  for (const b of data) {
    const factor = b ^ rem[0];
    rem.copyWithin(0, 1);
    rem[ecCount - 1] = 0;
    if (factor !== 0) {
      for (let i = 0; i < ecCount; i++) rem[i] ^= qrGfMul(gen[i + 1], factor);
    }
  }
  return rem;
}

function qrFormatBits(mask) {
  // ECC Level L = 01
  const data = (0b01 << 3) | (mask & 7);
  let rem = data << 10;
  for (let i = 4; i >= 0; i--) {
    if (rem & (1 << (i + 10))) rem ^= 0x537 << i;
  }
  return ((data << 10) | rem) ^ 0x5412;
}

function qrVersionBits(version) {
  let rem = version << 12;
  for (let i = 5; i >= 0; i--) {
    if (rem & (1 << (i + 12))) rem ^= 0x1f25 << i;
  }
  return (version << 12) | rem;
}

function qrEncodeMatrix(text) {
  const bytes = new TextEncoder().encode(String(text || ''));
  let version = 0;
  for (let v = 1; v < QR_VER_TABLE.length; v++) {
    const ccBits = v >= 10 ? 16 : 8;
    const capBytes = Math.floor((QR_VER_TABLE[v][0] * 8 - 4 - ccBits) / 8);
    if (bytes.length <= capBytes) { version = v; break; }
  }
  if (!version) return null;

  const [totalDataCw, ecPerBlock, b1, d1, b2, d2, align] = QR_VER_TABLE[version];
  const bits = [];
  const pushBits = (val, count) => {
    for (let i = count - 1; i >= 0; i--) bits.push((val >> i) & 1);
  };
  pushBits(0b0100, 4); // Byte mode
  pushBits(bytes.length, version >= 10 ? 16 : 8);
  for (const b of bytes) pushBits(b, 8);
  const capBits = totalDataCw * 8;
  pushBits(0, Math.min(4, capBits - bits.length));
  while (bits.length % 8 !== 0) bits.push(0);
  const codewords = [];
  for (let i = 0; i < bits.length; i += 8) {
    let cw = 0;
    for (let j = 0; j < 8; j++) cw = (cw << 1) | bits[i + j];
    codewords.push(cw);
  }
  for (let pad = 0; codewords.length < totalDataCw; pad++) {
    codewords.push(pad % 2 === 0 ? 0xec : 0x11);
  }

  // Split into RS blocks and interleave data + ECC codewords.
  const dataBlocks = [];
  const ecBlocks = [];
  let off = 0;
  for (let i = 0; i < b1; i++) {
    const blk = codewords.slice(off, off + d1);
    off += d1;
    dataBlocks.push(blk);
    ecBlocks.push(qrRsRemainder(blk, ecPerBlock));
  }
  for (let i = 0; i < b2; i++) {
    const blk = codewords.slice(off, off + d2);
    off += d2;
    dataBlocks.push(blk);
    ecBlocks.push(qrRsRemainder(blk, ecPerBlock));
  }
  const stream = [];
  const maxData = Math.max(d1, d2);
  for (let i = 0; i < maxData; i++) {
    for (const blk of dataBlocks) if (i < blk.length) stream.push(blk[i]);
  }
  for (let i = 0; i < ecPerBlock; i++) {
    for (const ec of ecBlocks) stream.push(ec[i]);
  }

  const size = 17 + version * 4;
  const grid = Array.from({ length: size }, () => new Uint8Array(size));
  const reserved = Array.from({ length: size }, () => new Uint8Array(size));
  const setFunc = (r, c, dark) => {
    if (r < 0 || c < 0 || r >= size || c >= size) return;
    grid[r][c] = dark ? 1 : 0;
    reserved[r][c] = 1;
  };

  // Finder patterns + separators
  for (const [fr, fc] of [[0, 0], [0, size - 7], [size - 7, 0]]) {
    for (let dr = -1; dr <= 7; dr++) {
      for (let dc = -1; dc <= 7; dc++) {
        const r = fr + dr, c = fc + dc;
        if (r < 0 || c < 0 || r >= size || c >= size) continue;
        const inOuter = dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6;
        const dark = inOuter && (
          dr === 0 || dr === 6 || dc === 0 || dc === 6 || (dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4)
        );
        setFunc(r, c, dark);
      }
    }
  }
  // Timing patterns
  for (let i = 8; i < size - 8; i++) {
    setFunc(6, i, i % 2 === 0);
    setFunc(i, 6, i % 2 === 0);
  }
  // Alignment patterns (skip only the three finder-pattern corners; timing line centers are valid)
  for (const ar of align) {
    for (const ac of align) {
      if ((ar <= 8 && ac <= 8) || (ar <= 8 && ac >= size - 9) || (ar >= size - 9 && ac <= 8)) continue;
      for (let dr = -2; dr <= 2; dr++) {
        for (let dc = -2; dc <= 2; dc++) {
          const dark = Math.max(Math.abs(dr), Math.abs(dc)) !== 1;
          setFunc(ar + dr, ac + dc, dark);
        }
      }
    }
  }
  // Reserve format info + dark module
  for (let i = 0; i < 9; i++) {
    if (i !== 6) { reserved[8][i] = 1; reserved[i][8] = 1; }
  }
  for (let i = 0; i < 8; i++) {
    reserved[8][size - 1 - i] = 1;
    reserved[size - 1 - i][8] = 1;
  }
  setFunc(size - 8, 8, true);

  // Version info for V7+
  if (version >= 7) {
    const vbits = qrVersionBits(version);
    for (let i = 0; i < 18; i++) {
      const bit = (vbits >> i) & 1;
      const a = Math.floor(i / 3), b = size - 11 + (i % 3);
      setFunc(a, b, bit);
      setFunc(b, a, bit);
    }
  }

  // Place data bits in zigzag columns (mask 0: (r + c) % 2 === 0)
  const mask = 0;
  let bitIdx = 0;
  const totalBits = stream.length * 8;
  let up = true;
  for (let col = size - 1; col >= 1; col -= 2) {
    if (col === 6) col--;
    for (let step = 0; step < size; step++) {
      const r = up ? size - 1 - step : step;
      for (let dx = 0; dx < 2; dx++) {
        const c = col - dx;
        if (reserved[r][c]) continue;
        let bit = 0;
        if (bitIdx < totalBits) {
          bit = (stream[bitIdx >> 3] >> (7 - (bitIdx & 7))) & 1;
          bitIdx++;
        }
        if ((r + c) % 2 === 0) bit ^= 1;
        grid[r][c] = bit;
      }
    }
    up = !up;
  }

  // Write format info
  const fmt = qrFormatBits(mask);
  for (let i = 0; i < 15; i++) {
    const bit = (fmt >> i) & 1;
    if (i < 6) grid[i][8] = bit;
    else if (i < 8) grid[i + 1][8] = bit;
    else grid[size - 15 + i][8] = bit;
    if (i < 8) grid[8][size - 1 - i] = bit;
    else if (i < 9) grid[8][15 - i] = bit;
    else grid[8][14 - i] = bit;
  }

  return grid;
}

function qrSvgMarkup(text) {
  const grid = qrEncodeMatrix(text);
  if (!grid) return '';
  const size = grid.length;
  const quiet = 4;
  const total = size + quiet * 2;
  let d = '';
  for (let r = 0; r < size; r++) {
    for (let c = 0; c < size; c++) {
      if (grid[r][c]) d += `M${c + quiet},${r + quiet}h1v1h-1z`;
    }
  }
  return `<svg class="qr-svg" viewBox="0 0 ${total} ${total}" width="200" height="200" role="img" aria-label="${escapeAttr(tr('Pairing QR code'))}" shape-rendering="crispEdges"><rect width="${total}" height="${total}" fill="#ffffff"/><path d="${d}" fill="#000000"/></svg>`;
}

function buildPairingUrl() {
  const rawUrl = (document.getElementById('relayUrl')?.value || wsRelayUrl || savedUrl || '').trim();
  const token = (document.getElementById('relayToken')?.value || localStorage.getItem('herdr_relay_token') || '').trim();
  let httpBase = '';
  if (rawUrl) {
    try {
      const u = new URL(rawUrl);
      const proto = u.protocol === 'wss:' ? 'https:' : (u.protocol === 'ws:' ? 'http:' : u.protocol);
      httpBase = `${proto}//${u.host}${u.pathname === '/' ? '/' : u.pathname}`;
    } catch (e) {}
  }
  if (!httpBase && (location.protocol === 'http:' || location.protocol === 'https:')) {
    httpBase = location.origin + location.pathname;
  }
  if (!httpBase) return '';
  if (!token) return httpBase;
  const sep = httpBase.includes('?') ? '&' : '?';
  return `${httpBase}${sep}token=${encodeURIComponent(token)}`;
}

function renderPairingQr() {
  const box = document.getElementById('pairingQrBox');
  const urlEl = document.getElementById('pairingQrHost');
  if (!box) return;
  const url = buildPairingUrl();
  if (!url) {
    box.innerHTML = `<div class="hint">${escapeHtml(tr('Configure a Relay URL first.'))}</div>`;
    if (urlEl) urlEl.textContent = '';
    return;
  }
  const svg = qrSvgMarkup(url);
  if (!svg) {
    box.innerHTML = `<div class="hint">${escapeHtml(tr('Pairing URL is too long for a QR code.'))}</div>`;
    return;
  }
  box.innerHTML = svg;
  if (urlEl) {
    try {
      const parsed = new URL(url);
      urlEl.textContent = `${parsed.origin}${parsed.pathname}${parsed.searchParams.has('token') ? ' (token embedded)' : ''}`;
    } catch (e) {
      urlEl.textContent = '';
    }
  }
}

function togglePairingQr() {
  const panel = document.getElementById('pairingQrPanel');
  const btn = document.getElementById('pairingQrBtn');
  if (!panel) return;
  const open = panel.hidden;
  panel.hidden = !open;
  if (btn) btn.setAttribute('aria-expanded', String(open));
  if (open) renderPairingQr();
}

function copyPairingUrl() {
  const url = buildPairingUrl();
  if (!url) return;
  if (typeof copyTextWithFeedback === 'function') {
    copyTextWithFeedback(url, document.getElementById('copyPairingUrlBtn'));
  }
}
