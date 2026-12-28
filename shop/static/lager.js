// Paper stock and purchases («Lager»): /admin, /admin/anlaesse and the printer PC (served there as /lager.js).
// The printer PC owns the numbers; outside test mode an online change reaches it with its next run.
// Needs toast(text) and api(path, body) of the page; everything else, styles included, is in here.
window.renderStock = (() => {
  'use strict';
  const LABEL = { ok: 'ok', knapp: 'knapp', reserve: 'Reserve', leer: 'leer', unbekannt: 'nicht eingetragen', blatt: 'nur Einzelblätter' };
  const CSS = `
    .stock-row { border-top: 1px solid var(--line); padding: 10px 0; display: block; }
    .stock-head { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
    .stock-m { margin-left: auto; font-weight: 600; }
    .stock-tag { font-size: 11px; font-weight: 600; padding: 0 7px; border-radius: 99px; background: #e6f2ea; color: var(--good); }
    .stock-tag.st-knapp, .stock-tag.st-reserve { background: #fbf1e6; color: var(--warn); }
    .stock-tag.st-leer, .stock-tag.st-unbekannt { background: #fbeaea; color: var(--bad); }
    .tanks { display: flex; flex-wrap: wrap; gap: 10px 12px; margin: 10px 0 8px; }
    .tank { width: 66px; text-align: center; font-size: 11px; line-height: 1.35; color: var(--muted); }
    .tank .glass { display: block; position: relative; width: 40px; height: 84px; margin: 0 auto 5px; border: 2px solid #b9b4a8; border-top-width: 5px; border-radius: 5px 5px 9px 9px; background: #fff; overflow: hidden; }
    .tank .level { position: absolute; inset: auto 0 0 0; background: var(--accent); }
    .tank.low .level { background: #d98a1f; } .tank.empty .level { background: var(--bad); }
    .tank .reserve { position: absolute; inset: auto 0 0 0; border-top: 2px dashed var(--bad); }
    .tank.unknown .glass { border-style: dashed; }
    .tank strong { display: block; font-size: 13px; color: var(--ink); } .tank.low strong { color: var(--warn); } .tank.empty strong { color: var(--bad); }
    .stock-form, .stock-line { display: flex; gap: 6px 10px; flex-wrap: wrap; align-items: center; font-size: 13px; margin-top: 6px; }
    .stock-line .m { flex: 1; min-width: 120px; }
    .stock-panel input, .stock-panel select { font: inherit; font-size: 13px; padding: 5px 7px; border: 1px solid var(--line); border-radius: 6px; background: #fff; }
    .stock-panel input[type=number] { width: 84px; } .stock-panel input[type=checkbox] { width: auto; }
    .stock-panel .btn { padding: 5px 13px; font-size: 13px; }
    .stock-panel details { margin-top: 6px; } .stock-panel summary { cursor: pointer; font-size: 13px; color: var(--accent); }
    .stock-panel label.check { display: inline-flex; gap: 6px; align-items: center; font-size: 13px; margin: 0; }
    .stock-panel .red { color: var(--bad); }
    .stock-buy { border: 1px solid var(--accent); border-radius: 10px; padding: 10px 12px; margin: 0 0 12px !important; background: var(--accent-soft); }
    .stock-buy summary { font-weight: 600; font-size: 14px !important; }
    .stock-kinds { display: flex; gap: 4px; margin: 10px 0; }
    .stock-kinds button { flex: 1; font: inherit; font-size: 13px; padding: 7px 4px; border: 1px solid var(--line); border-radius: 8px; background: #fff; color: inherit; cursor: pointer; }
    .stock-kinds button[aria-pressed=true] { background: var(--accent); border-color: var(--accent); color: #fff; }
    .stock-fields { display: grid; grid-template-columns: repeat(auto-fill, minmax(118px, 1fr)); gap: 8px; align-items: end; }
    .stock-fields label:not(.check) { display: grid; gap: 3px; font-size: 12px; }
    .stock-fields .wide { grid-column: 1 / -1; } .stock-fields input:not([type=checkbox]), .stock-fields select { width: 100% !important; box-sizing: border-box; }
    .sheet-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 4px 16px; margin: 6px 0; }
    .sheet-grid label { display: flex; align-items: center; gap: 6px; font-size: 13px; color: var(--muted); }
    .sheet-grid label span { flex: 1; } .sheet-grid label small { white-space: nowrap; }
    .sheet-grid label.has { color: var(--ink); font-weight: 600; }
    .sheet-grid label.changed input { border-color: var(--accent); background: var(--accent-soft); }
    .sheet-grid input { width: 64px; text-align: right; }`;
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const m = (mm) => (mm / 1000).toLocaleString('de-CH', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + ' m';
  const chf = (cents) => 'CHF ' + (cents / 100).toLocaleString('de-CH', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const day = (iso) => new Date(iso + 'T00:00').toLocaleDateString('de-CH', { day: 'numeric', month: 'numeric', year: 'numeric' });
  const open = new Map();              // which parts are folded open, kept across reloads
  const today = () => { const d = new Date(); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10); };

  // Papers of the catalogue not added yet (only where the page offers them: renderStock.catalog, see
  // admin.js). A roll: every width the printer takes; sheets: the paper once.
  function fromCatalog(kind) {
    const groups = {};
    for (const c of renderStock.catalog?.papers || []) {
      const widths = kind === 'buy_roll' ? c.widths.filter((w) => w && !c.have.includes(w)) : c.have.length ? [] : [c.widths[0]];
      for (const w of widths) (groups[c.brand] ||= []).push(`<option value="+${esc(c.id)}|${w}">${esc(c.name)}${kind === 'buy_roll' ? ` (${w} mm)` : ''}</option>`);
    }
    return Object.entries(groups).map(([brand, options]) => `<optgroup label="Katalog: ${esc(brand)}">${options.join('')}</optgroup>`).join('');
  }

  // ---------- purchase form: built once, so a reload of the numbers never empties it ----------
  function buyForm(p) {
    p.buy.innerHTML = `<summary>Einkauf erfassen</summary>
      <div class="stock-kinds"><button type="button" data-kind="buy_roll">Rolle</button><button type="button" data-kind="buy_sheets">Blattware</button><button type="button" data-kind="buy_ink">Tinte</button></div>
      <div class="stock-fields">
        <label class="wide" data-for="buy_roll buy_sheets">Papier <select data-b="paper"></select></label>
        <label data-for="buy_sheets" class="wide">Blattgrösse <select data-b="format"></select></label>
        <label data-for="custom">Breite (cm) <input type="number" data-b="wcm" min="5" step="0.1"></label>
        <label data-for="custom">Höhe (cm) <input type="number" data-b="hcm" min="5" step="0.1"></label>
        <label data-for="buy_roll">Länge pro Rolle (m) <input type="number" data-b="m" min="0.1" step="0.1" placeholder="30"></label>
        <label data-for="buy_ink">Inhalt pro Patrone (ml) <input type="number" data-b="ml" min="1" step="1" placeholder="700" list="tankSizes"></label><datalist id="tankSizes"></datalist>
        <label><span data-count></span> <input type="number" data-b="count" min="1" step="1"></label>
        <label data-for="buy_sheets">Blatt pro Packung <input type="number" data-b="pack" min="1" step="1"></label>
        <label><span data-price></span> <input type="number" data-b="chf" min="0" step="0.05" placeholder="0.00"></label>
        <label>Gekauft am <input type="date" data-b="bought_on"></label>
        <label>Lieferant <input data-b="supplier" maxlength="80"></label>
        <label><span data-note></span> <input data-b="note" maxlength="200"></label>
        <label class="check wide" data-for="buy_roll"><input type="checkbox" data-b="start"> (eine davon) ist jetzt im Drucker</label>
        <label class="check wide" data-for="start"><input type="checkbox" data-b="keep_old"> die alte Rolle geht zurück ins Regal (sonst gilt sie als aufgebraucht)</label>
      </div>
      <div class="stock-form"><button type="button" class="btn primary" data-buy>Eintragen</button><span data-sum class="muted"></span></div>
      <p class="muted small" style="margin:6px 0 0">Preise ohne MWST, Versand anteilig dazurechnen.</p>`;
    const v = (k) => p.buy.querySelector(`[data-b="${k}"]`);
    let kind = 'buy_roll', packKey = null, packFrom = '';
    // Boxes always hold the same number of sheets: as at the last purchase, else what the maker says.
    // Only a new paper or format changes the field, so a number typed in stays.
    const suggestPack = () => {
      if (kind !== 'buy_sheets') return;
      const picked = v('paper').value, size = [v('wcm').value, v('hcm').value].map((x) => Math.round(x * 100) / 10).sort((a, b) => a - b);
      const format = v('format').value === 'custom' ? size.join('x') : v('format').value, key = `${picked}|${format}`;
      if (key === packKey) { if (v('pack').value !== v('pack').dataset.hint) packFrom = ''; return; }
      packKey = key;
      const packs = picked.startsWith('+') ? { maker: renderStock.catalog?.papers.find((c) => c.id === picked.slice(1).split('|')[0])?.packs }
        : p.st.papers.find((x) => x.paper === picked)?.packs;
      const own = packs?.own?.[format], n = own || packs?.maker?.[format] || '';
      v('pack').value = v('pack').dataset.hint = n;
      v('pack').placeholder = n ? '' : 'steht auf der Packung';
      packFrom = own ? 'Packung wie beim letzten Einkauf' : n ? 'Packung laut Hersteller' : '';
    };
    v('bought_on').value = today(); v('count').value = 1;
    const show = () => {
      const on = { buy_roll: kind === 'buy_roll', buy_sheets: kind === 'buy_sheets', buy_ink: kind === 'buy_ink',
        custom: kind === 'buy_sheets' && v('format').value === 'custom', start: kind === 'buy_roll' && v('start').checked };
      for (const x of p.buy.querySelectorAll('[data-for]')) x.style.display = x.dataset.for.split(' ').some((k) => on[k]) ? '' : 'none';
      for (const b of p.buy.querySelectorAll('[data-kind]')) b.setAttribute('aria-pressed', b.dataset.kind === kind);
      p.buy.querySelector('[data-count]').textContent = { buy_roll: 'Anzahl Rollen', buy_sheets: 'Anzahl Packungen', buy_ink: 'Anzahl Patronen' }[kind];
      suggestPack();
      p.buy.querySelector('[data-price]').textContent = { buy_roll: 'Preis pro Rolle (CHF)', buy_sheets: 'Preis pro Packung (CHF)', buy_ink: 'Preis pro Patrone (CHF)' }[kind];
      p.buy.querySelector('[data-note]').textContent = kind === 'buy_ink' ? 'Farbe / Notiz' : 'Notiz';
      const tanks = p.st.costs?.ink?.model?.tanks || [], tank = kind === 'buy_ink' && tanks.find((t) => t.ml === Number(v('ml').value));
      p.buy.querySelector('#tankSizes').innerHTML = tanks.map((t) => `<option value="${t.ml}">${esc(t.name)}</option>`).join('');
      v('chf').placeholder = tank ? `Richtwert ${tank.chf.toFixed(2)}` : '0.00';
      const price = Number(v('chf').value) * 100, n = Number(v('count').value) || 1, picked = v('paper').value,
        paper = picked.startsWith('+') ? { roll_width_mm: Number(picked.split('|')[1]) } : p.st.papers.find((x) => x.paper === picked);
      let sum = '';
      if (kind === 'buy_sheets') {
        const per = Number(v('pack').value);
        sum = [per > 0 ? `= ${n * per} Blatt` : '', price > 0 && per > 0 ? `${chf(price / per)} pro Blatt` : '', price > 0 && n > 1 ? `zusammen ${chf(price * n)}` : '', packFrom].filter(Boolean).join(' · ');
      }
      if (price > 0 && kind === 'buy_ink' && v('ml').value > 0) sum = `${chf(price / v('ml').value)} pro ml`;
      if (price > 0 && kind === 'buy_roll' && v('m').value > 0 && paper) sum = `${chf(price / v('m').value)} pro m · ${chf(price / (v('m').value * paper.roll_width_mm / 1000))} pro m²`;
      p.buy.querySelector('[data-sum]').textContent = sum;
    };
    const papers = () => {
      const old = v('paper').value, list = p.st.papers.filter((x) => kind !== 'buy_roll' || x.has_roll);
      v('paper').innerHTML = list.map((x) => `<option value="${esc(x.paper)}">${esc(x.name)}${kind === 'buy_roll' ? ` (${x.roll_width_mm} mm)` : ''}</option>`).join('') + fromCatalog(kind);
      if ([...v('paper').options].some((o) => o.value === old)) v('paper').value = old;
      const f = v('format').value;
      v('format').innerHTML = p.st.formats.map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join('') + '<option value="custom">eigene Grösse …</option>';
      if (f) v('format').value = f; else if (p.st.formats.some((x) => x.id === 'a4')) v('format').value = 'a4';
      show();
    };
    p.papers = papers;
    p.buy.oninput = show;
    p.buy.onclick = async (ev) => {
      const k = ev.target.closest('[data-kind]');
      if (k) { kind = k.dataset.kind; papers(); return; }
      if (!ev.target.closest('[data-buy]')) return;
      const body = { kind, chf: v('chf').value, count: v('count').value, bought_on: v('bought_on').value, supplier: v('supplier').value, note: v('note').value };
      if (kind !== 'buy_ink') body.paper = v('paper').value;
      if (kind === 'buy_roll') Object.assign(body, { m: v('m').value, start: v('start').checked, keep_old: v('keep_old').checked });
      if (kind === 'buy_ink') body.ml = v('ml').value;
      if (kind === 'buy_sheets') Object.assign(body, { format: v('format').value, width_mm: v('wcm').value * 10, height_mm: v('hcm').value * 10 });
      if (body.chf === '') return toast('Bitte den Einkaufspreis angeben.');
      if (kind === 'buy_sheets') {                   // stored as sheets and the price for all of them
        const per = Number(v('pack').value), boxes = Number(body.count);
        if (!Number.isInteger(per) || per < 1) return toast('Bitte angeben, wie viele Blatt in einer Packung sind.');
        if (!Number.isInteger(boxes) || boxes < 1) return toast('Bitte die Anzahl Packungen angeben.');
        Object.assign(body, { pack: per, count: per * boxes, chf: (Number(body.chf) * boxes).toFixed(2) });
      }
      if (kind === 'buy_roll' && !body.m) return toast('Bitte die Länge der Rolle angeben.');
      if (body.paper?.startsWith('+')) {             // not added yet: do that first
        const [id, width] = body.paper.slice(1).split('|');
        try { body.paper = await renderStock.catalog.add(id, width); } catch (e) { return toast(e.message, true); }
      }
      if (await p.send(body)) { for (const f of ['chf', 'note']) v(f).value = ''; v('count').value = 1; v('start').checked = v('keep_old').checked = false; packKey = null; show(); }
    };
    papers();
  }

  // ---------- one paper ----------
  function sheetList(st, p, unit, fold) {
    const have = Object.fromEntries(p.sheets.map((s) => [s.format, s]));
    const fmts = [...st.formats, ...p.sheets.filter((s) => !st.formats.some((f) => f.id === s.format)).map((s) => ({ id: s.format, name: s.name }))];
    const summary = p.sheets.filter((s) => s.count > 0).map((s) => `${esc(s.name)} <strong>${s.count}</strong>`).join(' · ') || '<span class="muted">keine</span>';
    const bare = p.sheets.filter((s) => s.without_price > 0);
    const fix = bare.length ? `<details ${fold('sheetprice')}><summary class="red">Blattware ohne Einkaufspreis: ${bare.map((s) => `${s.without_price} × ${esc(s.name)}`).join(', ')}</summary>
      ${bare.map((s) => `<div class="stock-form" data-sheet="${esc(s.format)}">${esc(s.name)}: <input type="number" data-k="n" min="1" step="1" value="${s.without_price}" aria-label="Anzahl Blätter"> Blatt gekauft für zusammen CHF <input type="number" data-k="total" min="0" step="0.05" placeholder="0.00" aria-label="Preis">
        <button type="button" class="btn" data-stock="sheet_price">Speichern</button></div>`).join('')}
      <p class="muted small" style="margin:2px 0 6px">Schon einige verbraucht? Die gekaufte Menge eintragen; der Preis gilt dann auch für die letzten Drucke darauf.</p></details>` : '';
    return `${fix}<details ${fold('sheets')}><summary>Blattware: ${summary}</summary>
      <div class="sheet-grid">${fmts.map((f) => {
        const n = have[f.id]?.count || 0, u = unit?.[f.id];
        return `<label class="${n ? 'has' : ''}"><span>${esc(f.name)}</span>${n ? `<small class="muted">${u != null ? chf(u) : 'ohne Preis'}</small>` : ''}
          <input inputmode="numeric" data-fmt="${esc(f.id)}" data-old="${n}" value="${n || ''}" placeholder="0" aria-label="${esc(f.name)}, Anzahl Blätter"></label>`;
      }).join('')}</div>
      <div class="stock-form"><button type="button" class="btn" data-stock="sheet_counts">Zählung speichern</button>
        <span class="muted small">Zahl = gezählter Bestand · +10 / −3 = dazu / weg. Neu Gekauftes oben als Einkauf erfassen.</span></div></details>`;
  }
  // What changed in a paper's sheet list: {format: {count, add}}; null if an entry is not a number.
  function sheetChanges(row) {
    const out = {};
    for (const input of row.querySelectorAll('[data-fmt]')) {
      const text = input.value.trim().replace('−', '-'), old = Number(input.dataset.old);
      if (text === '' ? old === 0 : text === String(old)) continue;
      const x = /^([+-]?)(\d+)$/.exec(text || '0');
      if (!x) { input.focus(); return null; }
      out[input.dataset.fmt] = x[1] ? { count: Number(x[1] + x[2]), add: true } : { count: Number(x[2]), add: false };
    }
    return out;
  }
  // Levels like those of ink tanks. Full = the roll as long as it was new, or one whole box of sheets.
  function tank(name, amount, share, cls, about, extra = '') {
    const level = share == null ? 0 : Math.max(0, Math.min(1, share)) * 100;
    return `<div class="tank ${cls}" title="${esc(about)}"><span class="glass" role="img" aria-label="${esc(`${name}: ${about}`)}"><span class="level" style="height:${level}%"></span>${extra}</span><strong>${amount}</strong>${esc(name)}</div>`;
  }
  function tanks(st, p, active, spare) {
    const out = [], r = p.roll, all = st.costs?.lots || [];
    if (p.has_roll) {
      const full = Math.max(active?.amount || 30000, r?.remaining_mm || 0), share = r ? r.remaining_mm / full : null;
      const cls = !r ? 'unknown' : p.state === 'leer' || p.state === 'reserve' ? 'empty' : p.state === 'knapp' ? 'low' : '';
      out.push(tank('Rolle', r ? m(r.remaining_mm) : '?', share, cls,
        r ? `${m(r.remaining_mm)} von ${m(full)}${active ? '' : ' (Länge der neuen Rolle nicht eingetragen, 30 m angenommen)'}, darunter ${m(st.reserve_mm)} Reserve` : 'Restlänge nicht eingetragen',
        r ? `<span class="reserve" style="height:${Math.min(100, (st.reserve_mm / full) * 100)}%"></span>` : ''));
      if (spare.length) out.push(tank('im Regal', `+ ${spare.length}`, spare.reduce((a, l) => a + l.remaining, 0) / spare.reduce((a, l) => a + l.amount, 0), '',
        `${spare.length} ${spare.length === 1 ? 'Rolle' : 'Rollen'}, zusammen ${m(spare.reduce((a, l) => a + l.remaining, 0))}`));
    }
    for (const s of p.sheets) {
      const lots = all.filter((l) => l.kind === 'sheet' && l.paper_id === p.paper && l.format === s.format);     // newest first
      if (!s.count && !lots.length) continue;
      const known = p.packs?.own?.[s.format] || p.packs?.maker?.[s.format] || lots[0]?.amount, full = known || 25;
      out.push(tank(s.name.replace(/ \(.*\)$/, ''), String(s.count), s.count / full, !s.count ? 'empty' : s.count <= full * 0.2 ? 'low' : '',
        `${s.count} Blatt, voll = ${full} Blatt${known ? '' : ' (Packungsgrösse unbekannt, 25 angenommen)'}`));
    }
    return out.length ? `<div class="tanks">${out.join('')}</div>` : '';
  }
  function paperRow(st, p) {
    const r = p.roll, lots = (st.costs?.lots || []).filter((l) => l.kind === 'roll' && l.paper_id === p.paper);
    const active = lots.find((l) => l.state === 'active'), spare = lots.filter((l) => l.state === 'spare');
    const fold = (k) => `data-fold="${esc(p.paper)}-${k}" ${open.get(`${p.paper}-${k}`) ? 'open' : ''}`;
    return `<div class="stock-row" data-paper="${esc(p.paper)}">
      <div class="stock-head"><strong>${esc(p.name)}</strong> <span class="muted small">${p.has_roll ? `Rolle ${p.roll_width_mm} mm` : ''}</span>
        <span class="stock-tag st-${p.state}">${LABEL[p.state] || p.state}</span><span class="stock-m">${r ? m(r.remaining_mm) : p.has_roll ? '–' : ''}</span></div>
      ${tanks(st, p, active, spare)}
      ${r && r.checked_mm != null ? `<p class="small" style="color:var(--warn);margin:2px 0">Rest geprüft: ${m(r.checked_mm)}, der nächste Druck darf in die Reserve.</p>` : ''}
      ${active ? `<div class="stock-line muted"><span class="m">${chf(active.price_cents)} für ${m(active.amount)} · ${chf(active.price_cents / (active.amount * p.roll_width_mm / 1e6))} pro m²${active.supplier ? ` · ${esc(active.supplier)}` : ''}</span></div>
        <details ${fold('fix')} data-lot="${active.id}"><summary>Einkaufspreis korrigieren</summary>
          <div class="stock-form">Neu war sie <input type="number" data-k="len" min="0.1" step="0.01" value="${active.amount / 1000}"> m lang und kostete CHF <input type="number" data-k="chf" min="0" step="0.05" value="${active.price_cents / 100}">
            <button type="button" class="btn" data-stock="lot_price">Speichern</button></div></details>`
        : p.has_roll && r ? `<details ${fold('price')}><summary class="red">Einkaufspreis dieser Rolle fehlt</summary>
          <div class="stock-form">Neu war sie <input type="number" data-k="len" min="0.1" step="0.1" placeholder="30"> m lang und kostete CHF <input type="number" data-k="chf" min="0" step="0.05" placeholder="0.00">
            <button type="button" class="btn" data-stock="roll_price">Speichern</button></div></details>` : ''}
      ${spare.map((l) => `<div class="stock-line" data-lot="${l.id}"><span class="m">Im Regal: ${m(l.remaining)}${l.remaining < l.amount ? ' (angebraucht)' : ''} · ${chf(l.price_cents)} · ${day(l.bought_on)}</span>
        <button type="button" class="btn" data-stock="start_roll">einlegen</button></div>`).join('')}
      ${p.has_roll ? `<details ${fold('rest')}><summary>Restlänge korrigieren</summary>
        <div class="stock-form">Rest <input type="number" data-k="m" min="0" step="0.01" placeholder="Meter"> m
          <label class="check" title="Rest von Hand gemessen: erlaubt einen Druck in die Reserve"><input type="checkbox" data-k="checked"> gemessen (geprüft)</label>
          <button type="button" class="btn" data-stock="roll">Speichern</button></div></details>` : ''}
      ${sheetList(st, p, st.costs?.papers?.[p.paper]?.sheets, fold)}</div>`;
  }

  return function renderStock(el, st, onChange, url = '/api/admin/stock') {
    if (!el) return;
    if (!document.getElementById('stockCss')) document.head.insertAdjacentHTML('beforeend', `<style id="stockCss">${CSS}</style>`);
    if (!st) {
      el.innerHTML = '<p class="muted small">Noch kein Lagerstand vom Drucker-PC (status/lager.json). Er schreibt ihn bei jedem Lauf.</p>';
      el.stock = null;
      return;
    }
    let p = el.stock;
    if (!p) {
      el.classList.add('stock-panel');
      el.innerHTML = '<details class="stock-buy"></details><div class="stock-rows"></div>';
      p = el.stock = { buy: el.firstChild, rows: el.lastChild, st };
      p.send = async (body) => {
        try {
          const d = await api(p.url, body);
          toast(d.message);
          document.activeElement?.blur();
          if (d.stock) renderStock(el, d.stock, p.onChange, p.url);
          if (p.onChange) p.onChange(d.stock);
          return true;
        } catch (e) { toast(e.message, true); return false; }
      };
      buyForm(p);
    }
    Object.assign(p, { st, onChange, url });
    if (el.contains(document.activeElement) && document.activeElement.matches('input, select')) return;   // not while typing
    p.papers();
    const value = (st.costs?.lots || []).filter((l) => l.state !== 'used').reduce((s, l) => s + (l.price_cents * l.remaining) / l.amount, 0);
    p.rows.innerHTML = `
      ${value ? `<p class="small" style="margin:0 0 6px">Wert an Lager: <strong>${chf(value)}</strong> (Einkauf, ohne MWST, inkl. Tinte)</p>` : ''}
      ${st.blocked ? `<p class="small red">Wartet auf Papier: ${esc(st.blocked.message)}</p>` : ''}
      ${(st.pending || []).length ? `<p class="small" style="color:var(--warn)">${st.pending.length} Änderung(en) unterwegs zum Drucker-PC.</p>` : ''}
      ${st.papers.map((x) => paperRow(st, x)).join('')}
      <p class="muted small">Voll = eine neue Rolle oder eine ganze Packung; gestrichelt = Reserve der Rolle. Jeder Druck wird abgezogen. Die letzten ${st.reserve_mm / 1000} m einer Rolle werden nur bedruckt, wenn jemand den Rest gemessen
        und als «geprüft» eingetragen hat (gilt für einen Druck).</p>`;
    for (const d of p.rows.querySelectorAll('[data-fold]')) d.ontoggle = () => open.set(d.dataset.fold, d.open);
    p.rows.onkeydown = (ev) => {
      if (ev.key === 'Enter' && ev.target.matches('input')) { ev.preventDefault(); (ev.target.closest('[data-sheet]') || ev.target.closest('details'))?.querySelector('[data-stock]')?.click(); }
    };
    p.rows.oninput = (ev) => {
      if (ev.target.matches('[data-fmt]')) ev.target.closest('label').classList.toggle('changed', ev.target.value.trim() !== (ev.target.dataset.old === '0' ? '' : ev.target.dataset.old));
    };
    p.rows.onclick = (ev) => {
      const b = ev.target.closest('[data-stock]');
      if (!b) return;
      const row = b.closest('[data-paper]'), v = (k) => row.querySelector(`[data-k="${k}"]`), body = { kind: b.dataset.stock, paper: row.dataset.paper };
      if (body.kind === 'roll') {
        Object.assign(body, { m: v('m').value, checked: v('checked').checked });
        if (body.m === '') return toast('Bitte eine Zahl eingeben.');
        if (body.checked && !confirm(`Rest von ${body.m} m wirklich gemessen? Der nächste Druck darf dann in die Reserve.`)) return;
      } else if (body.kind === 'roll_price') {
        Object.assign(body, { m: v('len').value, chf: v('chf').value });
        if (!body.m || body.chf === '') return toast('Bitte Länge und Preis angeben.');
      } else if (body.kind === 'sheet_price') {
        const f = b.closest('[data-sheet]'), x = (k) => f.querySelector(`[data-k="${k}"]`).value;
        Object.assign(body, { format: f.dataset.sheet, count: x('n'), chf: x('total') });
        if (!body.count || body.chf === '') return toast('Bitte Menge und Preis angeben.');
      } else if (body.kind === 'lot_price') {
        Object.assign(body, { lot: Number(b.closest('[data-lot]').dataset.lot), m: v('len').value, chf: v('chf').value });
        if (!body.m || body.chf === '') return toast('Bitte Länge und Preis angeben.');
      } else if (body.kind === 'start_roll') {
        body.lot = Number(b.closest('[data-lot]').dataset.lot);
        const rest = p.st.papers.find((x) => x.paper === body.paper).roll?.remaining_mm || 0;
        if (!confirm('Ist diese Rolle jetzt im Drucker?')) return;
        body.keep_old = rest > 0 && confirm(`Von der alten Rolle sind noch ${m(rest)} da. Geht sie zurück ins Regal?\n\nOK = zurück ins Regal · Abbrechen = sie ist fertig, der Rest wird weggeworfen`);
      } else {
        body.counts = sheetChanges(row);
        if (body.counts === null) return toast('Bitte ganze Zahlen eingeben, z. B. 25, +10 oder −3.');
        if (!Object.keys(body.counts).length) return toast('Nichts geändert.');
      }
      p.send(body);
    };
  };
})();
