// Paper stock («Lager») panel, shared by /admin and /admin/anlaesse.
// The printer PC owns the numbers; outside test mode a change reaches it with its next run.
const STOCK_LABEL = { ok: 'ok', knapp: 'knapp', reserve: 'Reserve', leer: 'leer', unbekannt: 'nicht eingetragen', blatt: 'nur Einzelblätter' };

const stockClosed = new Set();   // papers whose sheet list was folded away (kept across reloads of the panel)

// All sheet formats of the printer plus own sizes in stock, each with an input for the count.
function sheetList(st, p) {
  const have = Object.fromEntries(p.sheets.map((s) => [s.format, s]));
  const fmts = [...st.formats, ...p.sheets.filter((s) => !st.formats.some((f) => f.id === s.format)).map((s) => ({ id: s.format, name: s.name }))];
  const summary = p.sheets.filter((s) => s.count > 0).map((s) => `${esc(s.name)} <strong>${s.count}</strong>`).join(' · ') || '<span class="muted">keine</span>';
  return `<details class="sheet-list" ${stockClosed.has(p.paper) ? '' : 'open'}>
    <summary class="small">Einzelblätter: ${summary}</summary>
    <div class="sheet-grid">${fmts.map((f) => {
      const n = have[f.id]?.count || 0;
      return `<label class="${n ? 'has' : ''}"><span>${esc(f.name)}</span>
        <input inputmode="numeric" data-fmt="${esc(f.id)}" data-old="${n}" value="${n || ''}" placeholder="0" aria-label="${esc(f.name)}, Anzahl Blätter"></label>`;
    }).join('')}</div>
    <div class="stock-form"><button type="button" class="btn" data-stock="sheet_counts">Blätter speichern</button>
      <span class="muted small">Zahl = gezählter Bestand · +10 / −3 = dazu / weg</span></div>
  </details>`;
}

// What changed in a paper's sheet list: {format: {count, add}}; null if an entry is not a number.
function sheetChanges(row) {
  const out = {};
  for (const input of row.querySelectorAll('[data-fmt]')) {
    const text = input.value.trim().replace('−', '-');
    const old = Number(input.dataset.old);
    if (text === '' ? old === 0 : text === String(old)) continue;
    const m = /^([+-]?)(\d+)$/.exec(text || '0');
    if (!m) { input.focus(); return null; }
    out[input.dataset.fmt] = m[1] ? { count: Number(m[1] + m[2]), add: true } : { count: Number(m[2]), add: false };
  }
  return out;
}

function stockMeters(mm) { return (mm / 1000).toLocaleString('de-CH', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + ' m'; }

function renderStock(el, st, onChange) {
  if (!el) return;
  if (!st) {
    el.innerHTML = '<p class="muted small">Noch kein Lagerstand vom Drucker-PC (status/lager.json). Er schreibt ihn bei jedem Lauf.</p>';
    return;
  }
  if (el.contains(document.activeElement) && document.activeElement.matches('input, select')) return;
  const pending = (st.pending || []).length
    ? `<p class="small" style="color:var(--warn)">${st.pending.length} Änderung(en) unterwegs zum Drucker-PC.</p>` : '';
  el.innerHTML = `
    <p class="muted small">Jeder Druck wird abgezogen. Die letzten ${st.reserve_mm / 1000} m einer Rolle werden nur bedruckt,
      wenn jemand den Rest gemessen und als «geprüft» eingetragen hat (gilt für einen Druck). Stand ${date(st.at)}.</p>
    ${st.blocked ? `<p class="small warn">Wartet auf Papier: ${esc(st.blocked.message)}</p>` : ''}${pending}
    ${st.papers.map((p) => {
      const r = p.roll;
      return `<div class="stock-row" data-paper="${esc(p.paper)}">
        <div class="stock-head"><strong>${esc(p.name)}</strong> <span class="muted small">${p.has_roll ? `Rolle ${p.roll_width_mm} mm` : ''}</span>
          <span class="stock-tag st-${p.state}">${STOCK_LABEL[p.state] || p.state}</span>
          <span class="stock-m">${r ? stockMeters(r.remaining_mm) : '–'}</span></div>
        ${r ? `<div class="stock-bar"><i style="width:${Math.min(100, r.remaining_mm / 300)}%"></i><b style="width:${Math.min(100, st.reserve_mm / 300)}%"></b></div>` : ''}
        ${r && r.checked_mm != null ? `<p class="small" style="color:var(--warn);margin:2px 0">Rest geprüft: ${stockMeters(r.checked_mm)}, der nächste Druck darf in die Reserve.</p>` : ''}
        ${p.has_roll ? `<details><summary class="small">Rolle ändern</summary>
          <div class="stock-form">Rolle <input type="number" data-k="m" min="0" step="0.01" placeholder="Meter"> m
            <label class="check"><input type="checkbox" data-k="new_roll"> neue Rolle</label>
            <label class="check" title="Rest von Hand gemessen: erlaubt einen Druck in die Reserve"><input type="checkbox" data-k="checked"> Rest gemessen (geprüft)</label>
            <button type="button" class="btn" data-stock="roll">Eintragen</button></div></details>` : ''}
        ${sheetList(st, p)}</div>`;
    }).join('')}`;
  for (const d of el.querySelectorAll('.sheet-list')) {
    d.ontoggle = () => { const id = d.closest('[data-paper]').dataset.paper; if (d.open) stockClosed.delete(id); else stockClosed.add(id); };
  }
  el.onkeydown = (ev) => {
    if (ev.key === 'Enter' && ev.target.matches('[data-fmt]')) ev.target.closest('.sheet-list').querySelector('[data-stock]').click();
  };
  el.oninput = (ev) => {
    if (ev.target.matches('[data-fmt]')) ev.target.closest('label').classList.toggle('changed', ev.target.value.trim() !== (ev.target.dataset.old === '0' ? '' : ev.target.dataset.old));
  };
  el.onclick = async (ev) => {
    const b = ev.target.closest('[data-stock]');
    if (!b) return;
    const row = b.closest('[data-paper]');
    const v = (k) => row.querySelector(`[data-k="${k}"]`);
    const body = { kind: b.dataset.stock, paper: row.dataset.paper };
    if (body.kind === 'roll') {
      Object.assign(body, { m: v('m').value, new_roll: v('new_roll').checked, checked: v('checked').checked });
      if (body.m === '') return toast('Bitte eine Zahl eingeben.');
    } else {
      body.counts = sheetChanges(row);
      if (body.counts === null) return toast('Bitte ganze Zahlen eingeben, z. B. 25, +10 oder −3.');
      if (!Object.keys(body.counts).length) return toast('Nichts geändert.');
    }
    if (body.checked && !confirm(`Rest von ${body.m} m wirklich gemessen? Der nächste Druck darf dann in die Reserve.`)) return;
    try {
      const d = await api('/api/admin/stock', body);
      toast(d.message);
      document.activeElement.blur();
      renderStock(el, d.stock, onChange);
      if (onChange) onChange(d.stock);
    } catch (e) { toast(e.message); }
  };
}
