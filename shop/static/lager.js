// Paper stock («Lager») panel, shared by /admin and /admin/anlaesse.
// The printer PC owns the numbers; outside test mode a change reaches it with its next run.
const STOCK_LABEL = { ok: 'ok', knapp: 'knapp', reserve: 'Reserve', leer: 'leer', unbekannt: 'nicht eingetragen', blatt: 'nur Einzelblätter' };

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
      const sheets = p.sheets.length ? p.sheets.map((s) => `${esc(s.name)} <strong>${s.count}</strong>`).join(' · ') : '<span class="muted">keine</span>';
      return `<div class="stock-row" data-paper="${esc(p.paper)}">
        <div class="stock-head"><strong>${esc(p.name)}</strong> <span class="muted small">${p.has_roll ? `Rolle ${p.roll_width_mm} mm` : ''}</span>
          <span class="stock-tag st-${p.state}">${STOCK_LABEL[p.state] || p.state}</span>
          <span class="stock-m">${r ? stockMeters(r.remaining_mm) : '–'}</span></div>
        ${r ? `<div class="stock-bar"><i style="width:${Math.min(100, r.remaining_mm / 300)}%"></i><b style="width:${Math.min(100, st.reserve_mm / 300)}%"></b></div>` : ''}
        ${r && r.checked_mm != null ? `<p class="small" style="color:var(--warn);margin:2px 0">Rest geprüft: ${stockMeters(r.checked_mm)}, der nächste Druck darf in die Reserve.</p>` : ''}
        <p class="small" style="margin:2px 0">Einzelblätter: ${sheets}</p>
        <details><summary class="small">Ändern</summary>
          ${p.has_roll ? `<div class="stock-form">Rolle <input type="number" data-k="m" min="0" step="0.01" placeholder="Meter"> m
            <label class="check"><input type="checkbox" data-k="new_roll"> neue Rolle</label>
            <label class="check" title="Rest von Hand gemessen: erlaubt einen Druck in die Reserve"><input type="checkbox" data-k="checked"> Rest gemessen (geprüft)</label>
            <button type="button" class="btn" data-stock="roll">Eintragen</button></div>` : ''}
          <div class="stock-form">Blätter <select data-k="format">${st.formats.map((f) => `<option value="${esc(f.id)}">${esc(f.name)}</option>`).join('')}</select>
            <input type="number" data-k="count" step="1" placeholder="Anzahl">
            <label class="check"><input type="checkbox" data-k="add" checked> dazuzählen</label>
            <button type="button" class="btn" data-stock="sheets">Eintragen</button></div>
        </details></div>`;
    }).join('')}`;
  el.onclick = async (ev) => {
    const b = ev.target.closest('[data-stock]');
    if (!b) return;
    const row = b.closest('[data-paper]');
    const v = (k) => row.querySelector(`[data-k="${k}"]`);
    const body = { kind: b.dataset.stock, paper: row.dataset.paper };
    if (body.kind === 'roll') Object.assign(body, { m: v('m').value, new_roll: v('new_roll').checked, checked: v('checked').checked });
    else Object.assign(body, { format: v('format').value, count: v('count').value, add: v('add').checked });
    if ((body.kind === 'roll' && body.m === '') || (body.kind === 'sheets' && body.count === '')) return toast('Bitte eine Zahl eingeben.');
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
