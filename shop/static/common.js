// Shared helpers for storefront and admin.
const $ = (id) => document.getElementById(id);
const cm = (mm) => (Math.round(mm) / 10).toLocaleString('de-CH', { maximumFractionDigits: 1 });
const money = (cents, currency = 'CHF') =>
  (cents / 100).toLocaleString('de-CH', { style: 'currency', currency, minimumFractionDigits: 2 });
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const date = (iso) => (iso ? new Date(iso).toLocaleString('de-CH', { dateStyle: 'medium', timeStyle: 'short' }) : '–');

async function api(path, body, isForm) {
  const opts = body === undefined ? {} : {
    method: 'POST',
    body: isForm ? body : JSON.stringify(body),
    headers: isForm ? {} : { 'Content-Type': 'application/json' },
  };
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
  if (res.status === 401 && data.login) location.href = '/admin/login?next=' + encodeURIComponent(location.pathname);
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

// A size limit as typed in the admin: [297, 420] (mm) -> «29.7 x 42».
const sizeInput = (s) => (s ? s.map((mm) => String(mm / 10)).join(' x ') : '');
const sizeList = (sizes) => `<datalist id="sizeList">${sizes.map((s) => `<option value="${sizeInput(s)}">`).join('')}${['A4', 'A3', 'A2', 'A1'].map((a) => `<option value="${a}">`).join('')}</datalist>`;
const rangeText = (lo, hi) => {
  const t = (s) => `${cm(s[0])} × ${cm(s[1])} cm`;
  return lo && hi ? `von ${t(lo)} bis ${t(hi)}` : lo ? `ab ${t(lo)}` : hi ? `bis ${t(hi)}` : '';
};

// Resolution judged by viewing distance, as autoprint/quality.py (explained there). q: the rules from
// the server; distance: where the print will be looked at from in cm, 0 = usual for its size.
const distanceText = (c) => (c < 97.5 ? `${Math.round(c / 5) * 5} cm` : `${Math.round(c / 10) / 10} m`);
function printQuality(q, dpi, w, h, distance = 0) {
  const diagonal = Math.hypot(w, h) / 10, usual = Math.max(q.near_cm, diagonal), sharp = q.sharp / Math.max(dpi, 1);
  const min = Math.round(Math.min(q.max_min_dpi, Math.max(q.min_far_dpi, q.sharp / (1.5 * diagonal))));
  const from = distance || usual, fits = sharp <= from;
  const seen = distance ? `aus ${distanceText(distance)}` : `aus dem üblichen Abstand für dieses Format (ca. ${distanceText(usual)})`;
  const r = { min, usual, sharp, note: '' };
  if (dpi < min) return { ...r, level: 'bad', cls: 'q-bad', word: 'zu gering' };
  if (dpi >= q.good_dpi) return { ...r, level: dpi >= q.best_dpi ? 'best' : 'good', cls: 'q-good', word: dpi >= q.best_dpi ? 'sehr gut' : 'gut' };
  r.note = fits ? `Wirkt ${seen} scharf, näher als ca. ${distanceText(sharp)} weich.`
    : `Wirkt ${seen} etwas weich, scharf erst ab ca. ${distanceText(sharp)}.`;
  return { ...r, level: fits ? 'far' : 'weak', cls: 'q-ok', word: 'nicht optimal' };
}

const dayText = (iso) => new Date(`${iso}T00:00:00`).toLocaleDateString('de-CH', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
const windowText = (w) => (w || '').replace('-', '–') + ' Uhr';

const COUNTRY = { CH: 'Schweiz', LI: 'Liechtenstein', DE: 'Deutschland', AT: 'Österreich' };

function sizeText(item) {
  return `${cm(item.width_mm)} × ${cm(item.height_mm)} cm`;
}

function detailText(item, papers) {
  const paper = papers.find((p) => p.id === item.paper);
  const parts = [paper ? paper.name : item.paper];
  parts.push(item.border_mm ? `${cm(item.border_mm)} cm weisser Rand` : 'randlos');
  parts.push(item.fit === 'fit' ? 'ganzes Bild' : 'zugeschnitten');
  return parts.join(' · ');
}

function toast(text) {
  let t = document.querySelector('.toast');
  if (!t) { t = document.createElement('div'); t.className = 'toast'; document.body.append(t); }
  t.textContent = text;
  t.classList.add('show');
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove('show'), 2600);
}

// Two sliders for the largest print of a paper (short × long side, mm), each with a field in cm.
// At the end of the slider there is no own limit. LimitBox.bind(el, done) calls done(box, [a, b]).
const LimitBox = {
  html(value, max, name) {
    const top = (m) => 50 + Math.ceil((m - 50) / 10) * 10;
    const row = (i, label) => `<label>${label}</label>
      <input type="range" data-l="${i}" min="50" max="${top(max[i])}" step="10" value="${value[i]}" aria-label="${esc(name)}: ${label} höchstens">
      <span><input type="number" data-n="${i}" min="5" max="${max[i] / 10}" step="0.1" value="${Math.round(value[i]) / 10}" aria-label="${esc(name)}: ${label} höchstens, in cm"> cm</span>`;
    return `<div class="limit-box" data-max="${max.join('x')}">${row(0, 'kurze Seite')}${row(1, 'lange Seite')}</div>`;
  },
  max: (box) => box.dataset.max.split('x').map(Number),
  value: (box) => [0, 1].map((i) => Math.round(Number(box.querySelector(`[data-n="${i}"]`).value) * 100) / 10),
  bind(el, done) {
    const timers = new WeakMap();
    el.addEventListener('input', (ev) => {
      const box = ev.target.closest('.limit-box');
      if (!box) return;
      const max = LimitBox.max(box), i = Number(ev.target.dataset.l ?? ev.target.dataset.n), get = (a, k) => box.querySelector(`[data-${a}="${k}"]`);
      const mm = ev.target.dataset.l !== undefined ? Math.min(Number(ev.target.value), max[i]) : Number(ev.target.value) * 10;
      const put = (k, v, typed) => { get('l', k).value = v; if (!typed) get('n', k).value = Math.round(v) / 10; };
      put(i, mm, ev.target.dataset.n !== undefined);
      if (mm >= 50) {                                    // the short side is never longer than the long one
        const other = LimitBox.value(box)[1 - i];
        if (i === 0 && other < mm) put(1, Math.min(mm, max[1]));
        if (i === 1 && other > mm) put(0, mm);
      }
      clearTimeout(timers.get(box));
      timers.set(box, setTimeout(() => {
        const v = LimitBox.value(box).map((x, k) => Math.min(x, max[k]));
        if (v[0] >= 50 && v[1] >= v[0]) done(box, v);
      }, 700));
    });
  },
};
