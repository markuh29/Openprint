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
