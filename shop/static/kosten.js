// «Kosten» in the admin: what each print costs and earns, ink use, purchases. Needs common.js.
'use strict';
let K = null, lotFilter = 'now', lotEdit = null;
const kn = (x, d = 2) => Number(x).toLocaleString('de-CH', { minimumFractionDigits: d, maximumFractionDigits: d });
const dash = (c) => (c == null ? '–' : money(c));
const LOT_STATE = { active: 'im Drucker', spare: 'im Regal', open: 'an Lager', used: 'aufgebraucht' };
const marginCell = (r) => (r.margin_cents == null ? '–'
  : `<strong class="${r.margin_cents < 0 ? 'q-bad' : 'q-good'}">${money(r.margin_cents)}</strong> <span class="muted">${r.margin_percent == null ? '' : `${kn(r.margin_percent, 0)} %`}</span>`);

async function loadCosts() {
  try { K = await api('/api/admin/costs'); } catch (e) { $('costHint').hidden = false; $('costHint').textContent = e.message; return; }
  if (edits.size && $('calc').children.length) return;              // prices being entered
  const typing = $('costTab').contains(document.activeElement) && document.activeElement.matches('input, select');
  renderCalc(); if (!typing) { renderInk(); renderFill(); renderRolls(); renderOthers(); renderLots(); }
  const old = $('ccPaper').value;
  $('ccPaper').innerHTML = K.papers.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
  if (K.papers.some((p) => p.id === old)) $('ccPaper').value = old;
  $('ccBorder').innerHTML = K.borders_mm.map((b) => `<option value="${b}">${b ? `${cm(b)} cm` : 'ohne'}</option>`).join('');
}

function renderCalc() {
  const noPaper = K.papers.filter((p) => p.rows.length && p.rows.every((r) => r.paper_cents == null)).map((p) => p.name);
  const ink = K.stock.costs.ink, hints = [];
  if (noPaper.length) hints.push(`Noch ohne Einkaufspreis: ${noPaper.join(', ')}. Unter «Papier & Lager» den Einkauf erfassen.`);
  if (ink.ml_a4 == null) hints.push('Tintenverbrauch pro A4 fehlt (bei «Tinte» eintragen).');
  if (ink.cents_ml == null) hints.push('Tintenpreis fehlt (unten eintragen oder als Einkauf erfassen).');
  if (hints.length) hints.push('Bis dahin sind die Kosten unvollständig und die Marge ist zu hoch oder fehlt.');
  $('costHint').hidden = !hints.length;
  $('costHint').innerHTML = hints.map(esc).join('<br>');
  const wasOpen = new Map([...$('calc').querySelectorAll('details[data-paper]')].map((d) => [d.dataset.paper, d.open]));
  $('calc').innerHTML = K.papers.map((p) => `<details class="calc-paper" data-paper="${esc(p.id)}" ${wasOpen.get(p.id) ?? p.in_shop ? 'open' : ''}></details>`).join('')
    || '<p class="muted">Keine Papiere.</p>';
  for (const p of K.papers) paintPaper(p.id);
}

// ---------- prices: own price per size, everything else is calculated by area on the server ----------
const edits = new Map();             // paper id -> [[w, h, CHF], …] not saved yet
const boxOf = (id) => $('calc').querySelector(`details[data-paper="${CSS.escape(id)}"]`);
const keyOf = (r) => `${r.w}x${r.h}`;
function fillText(p) {
  if (!p.roll || !p.fill) return '';
  const f = p.fill, from = { paper: `gemessen aus den letzten ${f.batches} Bogen dieses Papiers`, all: `gemessen aus den letzten ${f.batches} Bogen aller Rollen`, start: 'Startwert, wird ab 5 gedruckten Bogen gemessen' }[f.source];
  return `Platzausnutzung ${kn(f.value * 100, 0)} % (${from})`;
}
function cells(r) {
  return { sale: dash(r.sale_cents), paper: dash(r.paper_cents), ink: dash(r.ink_cents),
    cost: `<strong>${dash(r.cents)}</strong>${r.cents != null && r.missing.length ? '<span class="q-ok" title="ohne Tinte gerechnet">*</span>' : ''}`,
    margin: marginCell(r), alone: dash(r.alone_cents) };
}
function paintPaper(id) {
  const p = K.papers.find((x) => x.id === id), dirty = edits.has(id);
  const bad = p.rows.filter((r) => r.margin_cents != null && r.margin_cents < 0).length;
  boxOf(id).innerHTML = `<summary><strong>${esc(p.name)}</strong> <span class="muted small">bis ${cm(p.largest[0])} × ${cm(p.largest[1])} cm${p.in_shop ? '' : ' · nicht im Shop'}</span>
      ${bad ? `<span class="q-bad small">${bad} Grösse(n) mit Verlust</span>` : ''}</summary>
    <p class="muted small" style="margin:6px 0">${fillText(p)}</p>
    <table class="data costs"><thead><tr><th>Grösse</th><th class="n">Preis ohne MWST</th><th class="n">im Shop inkl. MWST</th><th class="n">Papier</th><th class="n">Tinte</th><th class="n">Kosten</th><th class="n">Marge</th>
      <th class="n" title="Wenn der Druck allein auf der Rolle liegt oder allein ein Blatt braucht">einzeln gedruckt</th></tr></thead>
    <tbody>${p.rows.map((r) => { const c = cells(r); return `<tr data-size="${keyOf(r)}"><td>${cm(r.w)} × ${cm(r.h)} cm${r.too_large ? '<br><span class="q-ok">über der Obergrenze</span>' : ''}${r.medium && r.medium !== 'roll' ? `<br><span class="muted">Blatt${r.per_sheet > 1 ? `, bis ${r.per_sheet} pro Blatt` : ''}</span>` : ''}</td>
      <td class="n"><input type="number" data-price min="0.1" step="0.05" value="${r.own_chf ?? ''}" placeholder="${r.list_cents == null ? 'CHF' : (r.list_cents / 100).toFixed(2)}" class="${r.own_chf == null ? '' : 'own'}" aria-label="Preis ${cm(r.w)} × ${cm(r.h)} cm in CHF"></td>
      ${['sale', 'paper', 'ink', 'cost', 'margin', 'alone'].map((x) => `<td class="n ${x === 'alone' ? 'muted' : ''}" data-c="${x}">${c[x]}</td>`).join('')}</tr>`; }).join('')}</tbody></table>
    ${p.rows.some((r) => r.cents != null && r.missing.length) ? '<p class="muted small">* ohne Tinte gerechnet, weil Verbrauch oder Tintenpreis fehlt.</p>' : ''}
    <form class="price-add"><span class="small">Weitere Grösse</span> <input type="number" name="w" min="2" step="0.1" placeholder="Breite" aria-label="Breite in cm" required> × <input type="number" name="h" min="2" step="0.1" placeholder="Höhe" aria-label="Höhe in cm" required> cm
      <input type="number" name="chf" min="0.1" step="0.05" placeholder="CHF" aria-label="Preis in CHF" required> <button class="btn small-btn">Hinzufügen</button></form>
    <div class="buttons price-save"><button type="button" class="btn primary" data-saveprices ${dirty ? '' : 'disabled'}>Preise speichern</button>
      <button type="button" class="link" data-undo ${dirty ? '' : 'hidden'}>Verwerfen</button><span class="small warn" data-msg>${dirty ? 'Noch nicht gespeichert' : ''}</span></div>`;
}
function readPrices(id) {
  return [...boxOf(id).querySelectorAll('tr[data-size]')].map((tr) => [...tr.dataset.size.split('x').map(Number), tr.querySelector('[data-price]').value]).filter((r) => r[2] !== '');
}
const askTimers = {};
let askNo = 0;
async function preview(id, repaint = false) {
  const no = ++askNo, box = boxOf(id), msg = box.querySelector('[data-msg]');
  box.querySelector('[data-saveprices]').disabled = false; box.querySelector('[data-undo]').hidden = false;
  try {
    const d = await api('/api/admin/prices', { paper: id, prices: edits.get(id), preview: true });
    if (no !== askNo || !edits.has(id)) return;
    K.papers[K.papers.findIndex((p) => p.id === id)] = d;
    if (repaint) return paintPaper(id);
    for (const r of d.rows) {                       // keep the fields: someone is typing in them
      const tr = box.querySelector(`tr[data-size="${keyOf(r)}"]`), c = cells(r);
      if (!tr) continue;
      for (const [k, v] of Object.entries(c)) tr.querySelector(`[data-c="${k}"]`).innerHTML = v;
      const input = tr.querySelector('[data-price]');
      input.placeholder = r.list_cents == null ? 'CHF' : (r.list_cents / 100).toFixed(2);
      input.classList.toggle('own', r.own_chf != null);
    }
    const drop = d.rows.find((r, i) => i && r.own_chf != null && d.rows.slice(0, i).some((x) => x.own_chf > r.own_chf));
    msg.textContent = drop ? `Noch nicht gespeichert. ${cm(drop.w)} × ${cm(drop.h)} cm ist billiger als eine kleinere Grösse.` : 'Noch nicht gespeichert';
  } catch (e) { if (no === askNo) msg.textContent = e.message; }
}
$('calc').addEventListener('input', (ev) => {
  if (!ev.target.matches('[data-price]')) return;
  const id = ev.target.closest('[data-paper]').dataset.paper;
  edits.set(id, readPrices(id));
  clearTimeout(askTimers[id]);
  askTimers[id] = setTimeout(() => preview(id), 350);
});
$('calc').addEventListener('submit', (ev) => {
  ev.preventDefault();
  const id = ev.target.closest('[data-paper]').dataset.paper, f = ev.target;
  const [a, b] = [Number(f.w.value) * 10, Number(f.h.value) * 10].map((x) => Math.round(x * 10) / 10).sort((x, y) => x - y);
  edits.set(id, [...readPrices(id).filter((r) => !(r[0] === a && r[1] === b)), [a, b, f.chf.value]]);
  preview(id, true);
});
$('calc').addEventListener('click', async (ev) => {
  const box = ev.target.closest('[data-paper]'), id = box?.dataset.paper;
  if (ev.target.closest('[data-undo]')) { edits.delete(id); clearTimeout(askTimers[id]); askNo++; return loadCosts(); }
  if (!ev.target.closest('[data-saveprices]')) return;
  clearTimeout(askTimers[id]); askNo++;
  try {
    const d = await api('/api/admin/prices', { paper: id, prices: edits.get(id) });
    edits.delete(id);
    K.papers[K.papers.findIndex((p) => p.id === id)] = d;
    paintPaper(id);
    toast('Preise gespeichert. Sie gelten im Shop ab sofort.');
    loadPapers();
  } catch (e) { box.querySelector('[data-msg]').textContent = e.message; }
});
window.addEventListener('beforeunload', (ev) => { if (edits.size) ev.preventDefault(); });

$('ccForm').onsubmit = async (ev) => {
  ev.preventDefault();
  const q = new URLSearchParams({ paper: $('ccPaper').value, w: $('ccW').value * 10, h: $('ccH').value * 10, border: $('ccBorder').value });
  try {
    const r = await api(`/api/admin/costs?${q}`);
    $('ccOut').innerHTML = `<div class="stats">
      <div><span>Papier${r.roll_mm ? ` (${cm(r.roll_mm)} cm Rolle)` : ''}</span><strong>${dash(r.paper_cents)}</strong></div>
      <div><span>Tinte${r.ink_ml != null ? ` (${kn(r.ink_ml, 1)} ml)` : ''}</span><strong>${dash(r.ink_cents)}</strong></div>
      <div><span>Kosten</span><strong>${dash(r.cents)}</strong></div><div><span>einzeln gedruckt</span><strong>${dash(r.alone_cents)}</strong></div>
      <div><span>im Shop inkl. MWST</span><strong>${dash(r.sale_cents)}</strong></div><div><span>Marge</span>${marginCell(r)}</div></div>
      ${r.safe_mm2 ? `<p class="muted small">Druck ${kn(r.print_mm2 / 100, 0)} cm² → mit Sicherheitsrand ${kn(r.safe_mm2 / 100, 0)} cm² → bei ${kn(r.fill * 100, 0)} % Platzausnutzung ${kn(r.used_mm2 / 100, 0)} cm² Papier${r.paper_cents != null && r.paper_cents >= r.alone_paper_cents ? ' (so viel wie einzeln gedruckt, mehr braucht er nie)' : ''}</p>` : ''}
      ${r.missing.length ? `<p class="small warn">Es fehlt: ${r.missing.map(esc).join(', ')}.</p>` : ''}`;
  } catch (e) { $('ccOut').innerHTML = `<p class="small warn">${esc(e.message)}</p>`; }
};

async function change(body) {
  try { toast((await api('/api/admin/stock', body)).message); document.activeElement?.blur(); lotEdit = rollEdit = null; await loadCosts(); loadStock(); }
  catch (e) { toast(e.message); }
}

function renderFill() {
  $('fill').innerHTML = `<p class="small">${K.papers.filter((p) => p.roll).map((p) => `<strong>${esc(p.name)}</strong>: ${fillText(p).replace('Platzausnutzung ', '')}`).join('<br>')}</p>
    <label class="field" style="max-width:260px">Startwert (%) <input type="number" id="fillStart" min="20" max="100" step="1" value="${Math.round((K.stock.costs.fill_start ?? 0.7) * 100)}"></label>
    <button type="button" class="btn" id="fillSave">Speichern</button>
    <p class="muted small">Anteil der Rolle, den Drucke samt Sicherheitsrand wirklich füllen. Ab 5 gedruckten Bogen rechnet OpenPrint
      mit dem Durchschnitt der letzten 30. Der Startwert gilt bis dahin, und bei Blattware immer.</p>`;
  $('fillSave').onclick = () => change({ kind: 'fill_start', percent: $('fillStart').value });
}

function renderInk() {
  const ink = K.stock.costs.ink, model = ink.model || { name: 'Drucker', ml_a4: null, tanks: [] };
  const guide = model.tanks[model.tanks.length - 1];
  const tank = ink.tank_chf != null ? { ml: ink.tank_ml, chf: ink.tank_chf } : guide || { ml: '', chf: '' };
  const from = { bought: 'aus euren Einkäufen', own: 'euer Wert', model: 'Richtwert' }[ink.price_source] || '';
  $('ink').innerHTML = `<div class="stats"><div><span>Preis pro ml${from ? ` (${from})` : ''}</span><strong>${dash(ink.cents_ml)}</strong></div>
      <div><span>Tinte pro A4</span><strong>${ink.ml_a4 == null || ink.cents_ml == null ? '–' : money(ink.ml_a4 * ink.cents_ml)}</strong></div>
      <div><span>Tinte an Lager</span><strong>${kn(ink.left_ml, 0)} ml</strong></div></div>
    <h3>Preis</h3>
    ${ink.price_source === 'bought' ? '<p class="small">Es zählt der Durchschnitt eurer erfassten Einkäufe. Der Preis hier gilt nur ohne Einkäufe.</p>' : ''}
    ${model.tanks.length ? `<div class="tanks">${model.tanks.map((t, n) => `<button type="button" class="btn small-btn" data-tank="${n}">${kn(t.ml, 0)} ml</button>`).join('')}</div>` : ''}
    <div class="form-row"><label class="field">Patrone (ml) <input type="number" id="tankMl" min="1" max="5000" step="1" value="${tank.ml}"></label>
      <label class="field">Preis (CHF ohne MWST) <input type="number" id="tankChf" min="0" step="0.05" value="${tank.chf}"></label></div>
    <h3>Verbrauch</h3>
    <label class="field" style="max-width:260px">Durchschnitt pro A4 (ml) <input type="number" id="inkMl" min="0" max="50" step="0.01" value="${ink.ml_a4 ?? ''}"></label>
    ${model.ml_a4 == null ? '' : `<p class="muted small">${ink.ml_own ? 'Euer Wert.' : 'Richtwert, geschätzt.'} ${esc(model.name)}: ${kn(model.ml_a4, 2)} ml mit Düsenreinigung.</p>`}
    <details class="how"><summary>Eigener Wert pro Papier</summary><div class="ink-papers">${K.papers.map((p) => `<label class="field">${esc(p.name)}
      <input type="number" data-ink="${esc(p.id)}" min="0" max="50" step="0.01" value="${ink.ml_papers[p.id] ?? ''}" placeholder="wie oben"></label>`).join('')}</div></details>
    <button type="button" class="btn primary" id="inkSave">Speichern</button>
    ${ink.ml_own || ink.tank_chf != null ? '<button type="button" class="link" id="inkReset">Zurück zu den Richtwerten</button>' : ''}
    <p class="muted small">Am genausten: über einige Wochen die gekauften ml durch die gedruckte Fläche teilen (Druckbuch, 1 m² = 16 A4).
      Dann sind Düsenreinigung und Düsenpflege schon drin.</p>`;
  for (const b of $('ink').querySelectorAll('[data-tank]')) b.onclick = () => { const t = model.tanks[b.dataset.tank]; $('tankMl').value = t.ml; $('tankChf').value = t.chf; };
  const perPaper = () => Object.fromEntries([...$('ink').querySelectorAll('[data-ink]')].map((i) => [i.dataset.ink, i.value]));
  $('inkSave').onclick = () => {
    // values left at the guide value are not stored: they follow the printer model
    const ml = $('inkMl').value, tankMl = $('tankMl').value, chf = $('tankChf').value;
    const sameTank = guide && Number(tankMl) === guide.ml && chf !== '' && Number(chf) === guide.chf;
    change({ kind: 'ink_use', ml_a4: ml !== '' && Number(ml) === model.ml_a4 ? '' : ml, ml_papers: perPaper(),
      tank_ml: sameTank ? '' : tankMl, tank_chf: sameTank ? '' : chf });
  };
  if ($('inkReset')) $('inkReset').onclick = () => change({ kind: 'ink_use', ml_a4: '', ml_papers: perPaper(), tank_ml: '', tank_chf: '' });
}

// ---------- paper book: every roll and pack of sheets with its price, what was printed on it and what it earned ----------
let rollEdit = null, bookFilter = 'all';
const rollsOpen = new Set();
const dayOf = (iso) => (iso ? new Date(iso.length > 10 ? iso : `${iso}T00:00`).toLocaleDateString('de-CH') : '–');
const gain = (c) => `<strong class="${c < 0 ? 'q-bad' : 'q-good'}">${money(c)}</strong>`;
const formatName = (l) => K.stock.formats.find((f) => f.id === l.format)?.name || `${l.format.split('x').map((v) => cm(Number(v))).join(' × ')} cm`;
function renderRolls() {
  const all = K.book.lots, list = all.filter((r) => ({ all: true, now: r.state !== 'used', used: r.state === 'used' })[bookFilter] ?? r.kind === bookFilter);
  const qty = (r, x) => (r.kind === 'roll' ? `${kn(x / 1000)} m` : `${kn(x, 0)} Blatt`), cell = (r, cents, x) => (x ? `${money(cents)}<br><span class="muted">${qty(r, x)}</span>` : '–');
  const title = (r) => (r.kind === 'roll' ? esc(r.name) : `${esc(r.name)} · ${esc(formatName(r))}`);
  const years = new Map();
  for (const r of list) {
    const y = r.bought_on.slice(0, 4), s = years.get(y) || { price: 0, used: 0, waste: 0, left: 0, ink: 0, income: 0, profit: 0 };
    s.price += r.price_cents; s.used += r.used_cents; s.waste += r.waste_cents; s.left += r.left_cents; s.ink += r.ink_cents; s.income += r.income_cents; s.profit += r.profit_cents;
    years.set(y, s);
  }
  const editRow = (r) => `<tr data-roll="${r.id}"><td>${r.id}</td><td colspan="10"><div class="roll-edit"><strong>${title(r)}</strong>
      <label class="field">EKP (CHF ohne MWST) <input type="number" data-k="chf" min="0" step="0.05" value="${r.price_cents / 100}"></label>
      ${r.kind === 'roll' ? `<label class="field">Länge neu (m) <input type="number" data-k="m" min="0.1" step="0.01" value="${r.amount / 1000}"></label>` : ''}
      <label class="field">Gekauft am <input type="date" data-k="bought_on" value="${esc(r.bought_on)}"></label>
      <label class="field">Lieferant <input data-k="supplier" maxlength="80" value="${esc(r.supplier)}"></label>
      <label class="field">Notiz <input data-k="note" maxlength="200" value="${esc(r.note)}"></label>
      <button type="button" class="btn primary" data-save>Speichern</button> <button type="button" class="link" data-cancel>Abbrechen</button></div>
      <p class="muted small">Die Korrektur gilt auch für alles, was schon darauf gedruckt ist.</p></td></tr>`;
  const detail = (r) => `<tr class="roll-detail"><td></td><td colspan="10">
      <p class="small">${[`gekauft ${dayOf(r.bought_on)}`, r.supplier && esc(r.supplier), r.note && esc(r.note), r.opened_at && `eingelegt ${dayOf(r.opened_at)}`, r.finished_at && `fertig ${dayOf(r.finished_at)}`].filter(Boolean).join(' · ')}</p>
      <p class="small">${r.prints} Drucke, ${kn(r.area_mm2 / 1e6)} m² Druckfläche · Papier ${dash(r.cents_m2)} pro m² Druck (mit Verschnitt)</p>
      <p class="small">Einnahmen ${money(r.income_cents)} − Papier ${money(r.used_cents)}${r.waste ? ` − Abfall ${money(r.waste_cents)}` : ''} − Tinte ${money(r.ink_cents)} = Gewinn ${gain(r.profit_cents)}</p>
      ${r.income_open ? `<p class="small warn">Bei ${r.income_open} Bogen fehlen Einnahmen (Anlass oder Druck-PC): unten eintragen.</p>` : ''}
      ${r.unexplained > 0.9 ? `<p class="small muted">${qty(r, r.unexplained)} (${money((r.unexplained * r.price_cents) / r.amount)}) ohne Druckauftrag: vor der Erfassung verbraucht oder beim Zählen korrigiert.</p>` : ''}
      ${r.unexplained < -0.9 ? `<p class="small muted">Laut Bestand ${qty(r, -r.unexplained)} weniger verbraucht als gedruckt: Der Bestand wurde nach oben korrigiert.</p>` : ''}
      ${r.batches.length ? `<table class="data costs"><thead><tr><th>Gedruckt</th><th>Bogen</th><th class="n">Drucke</th><th class="n">Menge</th><th class="n">Papier</th><th class="n">Tinte</th><th class="n">Einnahmen</th></tr></thead><tbody>${r.batches.map((b) => `<tr><td>${dayOf(b.at)}</td><td>${esc(b.batch)}</td><td class="n">${b.prints}</td><td class="n">${qty(r, b.amount)}</td><td class="n">${dash(b.cents)}</td><td class="n">${dash(b.ink_cents)}</td><td class="n">${b.income_open ? '<span class="q-ok">fehlt</span>' : money(b.income_cents)}</td></tr>`).join('')}</tbody></table>` : '<p class="small muted">Noch nichts darauf gedruckt.</p>'}</td></tr>`;
  $('rolls').innerHTML = !list.length ? '<p class="muted">Nichts erfasst. Einkäufe erfassen unter «Papier &amp; Lager».</p>' : `
    <div class="table-wide"><table class="data costs"><thead><tr><th>Nr.</th><th>Papier</th><th>Stand</th><th class="n">EKP</th><th class="n">pro Einheit</th><th class="n">Verbraucht</th><th class="n">Abfall</th><th class="n">Rest</th><th class="n">Einnahmen</th><th class="n">Gewinn</th><th></th></tr></thead>
    <tbody>${list.map((r) => (rollEdit === r.id ? editRow(r) : `<tr data-roll="${r.id}"><td>${r.id}</td><td>${title(r)}<br><span class="muted">${r.kind === 'roll' ? 'Rolle ' : ''}${qty(r, r.amount)} · ${dayOf(r.bought_on)}${r.supplier ? ` · ${esc(r.supplier)}` : ''}</span></td>
      <td>${r.state === 'used' ? 'fertig' : LOT_STATE[r.state]}</td><td class="n"><strong>${money(r.price_cents)}</strong></td>
      <td class="n muted">${r.kind === 'roll' ? `${money((r.price_cents / r.amount) * 1000)}/m` : `${money(r.price_cents / r.amount)}/Blatt`}</td>
      <td class="n">${cell(r, r.used_cents, r.used)}</td><td class="n">${cell(r, r.waste_cents, r.waste)}</td><td class="n">${cell(r, r.left_cents, r.remaining)}</td>
      <td class="n">${r.prints ? money(r.income_cents) : '–'}${r.income_open ? '<span class="q-ok" title="Einnahmen von Anlässen fehlen noch">*</span>' : ''}</td><td class="n">${r.used || r.waste ? gain(r.profit_cents) : '–'}</td>
      <td class="row-acts"><button type="button" class="link" data-more aria-expanded="${rollsOpen.has(r.id)}">Details</button> <button type="button" class="link" data-edit>korrigieren</button>${(r.state === 'spare' || r.state === 'open') && r.remaining === r.amount ? ' <button type="button" class="link" data-remove>löschen</button>' : ''}</td></tr>`
      + (rollsOpen.has(r.id) ? detail(r) : ''))).join('')}</tbody></table>
    <h3>Pro Kaufjahr</h3><table class="data costs"><thead><tr><th>Jahr</th><th class="n">Einkauf</th><th class="n">noch da</th><th class="n">Verbraucht</th><th class="n">Abfall</th><th class="n">Tinte</th><th class="n">Einnahmen</th><th class="n">Gewinn</th></tr></thead>
    <tbody>${[...years].map(([y, s]) => `<tr><td>${y}</td><td class="n"><strong>${money(s.price)}</strong></td><td class="n">${money(s.left)}</td><td class="n">${money(s.used)}</td><td class="n">${money(s.waste)}</td><td class="n">${money(s.ink)}</td><td class="n">${money(s.income)}</td><td class="n">${gain(s.profit)}</td></tr>`).join('')}</tbody></table></div>
    <p class="muted small">Alles ohne MWST. Gewinn = Einnahmen − verbrauchtes Papier − Abfall − Tinte; was noch da ist, zählt nicht als Kosten. Arbeit, Strom, Druckkopf und Porto sind nicht drin.
      Abfall = Rest einer Rolle, der beim Wechsel weggeworfen wurde.${list.some((r) => r.income_open) ? ' * = Einnahmen von Anlässen fehlen noch.' : ''}</p>`;
}
$('bookFilter').onchange = () => { bookFilter = $('bookFilter').value; renderRolls(); };
$('rolls').onclick = (ev) => {
  const row = ev.target.closest('[data-roll]');
  if (!row || !ev.target.closest('button')) return;
  const lot = Number(row.dataset.roll), v = (k) => row.querySelector(`[data-k="${k}"]`)?.value;
  if (ev.target.closest('[data-more]')) { if (!rollsOpen.delete(lot)) rollsOpen.add(lot); renderRolls(); }
  if (ev.target.closest('[data-edit]')) { rollEdit = lot; renderRolls(); }
  if (ev.target.closest('[data-cancel]')) { rollEdit = null; renderRolls(); }
  if (ev.target.closest('[data-save]')) change({ kind: 'lot_price', lot, chf: v('chf'), m: v('m'), supplier: v('supplier'), note: v('note'), bought_on: v('bought_on') });
  if (ev.target.closest('[data-remove]') && confirm('Diesen Einkauf löschen? Nur, wenn er falsch erfasst wurde.')) change({ kind: 'lot_remove', lot });
};

function renderOthers() {
  $('others').innerHTML = !K.book.others.length ? '<p class="muted">Noch nichts gedruckt.</p>' : `<div class="table-wide"><table class="data costs"><thead><tr><th>Gedruckt</th><th>Was</th><th class="n">Drucke</th><th class="n">nach Preisliste</th><th class="n">von Gästen bezahlt</th><th class="n">weitere Einnahmen (CHF inkl. MWST)</th><th class="n">Total ohne MWST</th><th class="n">Ausgaben</th><th class="n">Gewinn</th></tr></thead>
    <tbody>${K.book.others.map((o) => `<tr data-order="${esc(o.order_id)}"><td>${dayOf(o.at)}</td><td>${esc(o.name)}</td><td class="n">${o.prints}</td>
      <td class="n">${o.list_cents ? `<button type="button" class="link" data-take="${o.list_cents / 100}" title="übernehmen">${money(o.list_cents)}</button>` : '–'}</td>
      <td class="n">${dash(o.guest_cents)}</td>
      <td class="n"><input type="number" min="0" step="0.05" data-price value="${o.hand_cents == null ? '' : o.hand_cents / 100}" placeholder="${o.guest_cents == null ? 'fehlt' : '0'}" aria-label="Einnahmen ${esc(o.name)}"> <button type="button" class="link" data-ok>speichern</button></td>
      <td class="n">${dash(o.net_cents)}</td><td class="n">${money(o.cost_cents + o.expense_cents)}${o.unpriced ? '<span class="q-ok" title="Einkaufspreis fehlt bei einem Teil">*</span>' : ''}</td><td class="n">${o.profit_cents == null ? '–' : gain(o.profit_cents)}</td></tr>`).join('')}</tbody></table></div>
    ${K.book.others.some((o) => o.unpriced) ? '<p class="small muted">* Bei einem Teil fehlt der Einkaufspreis des Papiers. Unter «Papier &amp; Lager» nachtragen.</p>' : ''}`;
}
$('others').onclick = async (ev) => {
  const row = ev.target.closest('[data-order]'), take = ev.target.closest('[data-take]');
  if (!row) return;
  const input = row.querySelector('input');
  if (take) input.value = take.dataset.take;
  if (!take && !ev.target.closest('[data-ok]')) return;
  try { toast((await api('/api/admin/income', { order_id: row.dataset.order, chf: input.value })).message); document.activeElement?.blur(); await loadCosts(); } catch (e) { toast(e.message); }
};
$('others').onkeydown = (ev) => { if (ev.key === 'Enter' && ev.target.matches('input')) ev.target.closest('tr').querySelector('[data-ok]').click(); };

function renderLots() {
  const st = K.stock, all = st.costs.lots.filter((l) => l.kind === 'ink'), list = all.filter((l) => lotFilter === 'all' || (lotFilter === 'used') === (l.state === 'used'));
  const name = (l) => (l.kind === 'ink' ? 'Tinte' : (st.papers.find((p) => p.paper === l.paper_id)?.name || l.paper_id));
  const amount = (l, x) => (l.kind === 'roll' ? `${kn(x / 1000)} m` : l.kind === 'ink' ? `${kn(x, 0)} ml` : `${kn(x, 0)} Blatt`);
  const unit = (l) => { const u = l.price_cents / l.amount; return l.kind === 'roll' ? `${money(u * 1000)}/m` : l.kind === 'ink' ? `${money(u)}/ml` : `${money(u)}/Blatt`; };
  const fmt = (l) => (l.kind === 'sheet' ? ` ${esc(st.formats.find((f) => f.id === l.format)?.name || l.format.split('x').map((v) => cm(Number(v))).join(' × ') + ' cm')}` : '');
  $('lots').innerHTML = `<table class="data costs"><thead><tr><th>Gekauft</th><th>Was</th><th class="n">Menge</th><th class="n">Rest</th><th class="n">Preis</th><th class="n">pro Einheit</th><th>Stand</th><th></th></tr></thead>
    <tbody>${list.map((l) => (lotEdit === l.id ? `<tr data-lot="${l.id}"><td><input type="date" data-k="bought_on" value="${esc(l.bought_on)}" aria-label="Kaufdatum"></td>
        <td colspan="3">${esc(name(l))}${fmt(l)}<br><input data-k="supplier" value="${esc(l.supplier)}" placeholder="Lieferant" aria-label="Lieferant"> <input data-k="note" value="${esc(l.note)}" placeholder="Notiz" aria-label="Notiz"></td>
        <td class="n"><input type="number" data-k="chf" min="0" step="0.05" value="${l.price_cents / 100}" aria-label="Preis in CHF" style="width:90px"></td>
        <td colspan="3"><button type="button" class="btn small-btn" data-save>Speichern</button> <button type="button" class="link" data-cancel>Abbrechen</button></td></tr>`
      : `<tr data-lot="${l.id}"><td>${new Date(`${l.bought_on}T00:00`).toLocaleDateString('de-CH')}</td><td>${esc(name(l))}${fmt(l)}<br><span class="muted">${esc([l.supplier, l.note].filter(Boolean).join(' · '))}</span></td>
        <td class="n">${amount(l, l.amount)}</td><td class="n">${amount(l, l.remaining)}</td><td class="n">${money(l.price_cents)}</td><td class="n muted">${unit(l)}</td>
        <td>${LOT_STATE[l.state]}</td>
        <td><button type="button" class="link" data-edit>ändern</button>${l.state === 'used' || l.state === 'active' ? '' : ' <button type="button" class="link" data-remove>löschen</button>'}</td></tr>`)).join('')
      || '<tr><td colspan="8" class="muted">Keine Einkäufe. Erfassen unter «Papier &amp; Lager».</td></tr>'}</tbody></table>`;
}
$('lotFilter').onchange = () => { lotFilter = $('lotFilter').value; renderLots(); };
$('lots').onclick = (ev) => {
  const row = ev.target.closest('[data-lot]');
  if (!row || !ev.target.closest('button')) return;
  const lot = Number(row.dataset.lot), v = (k) => row.querySelector(`[data-k="${k}"]`).value;
  if (ev.target.closest('[data-edit]')) { lotEdit = lot; renderLots(); }
  if (ev.target.closest('[data-cancel]')) { lotEdit = null; renderLots(); }
  if (ev.target.closest('[data-save]')) change({ kind: 'lot_price', lot, chf: v('chf'), supplier: v('supplier'), note: v('note'), bought_on: v('bought_on') });
  if (ev.target.closest('[data-remove]') && confirm('Diesen Einkauf löschen? Nur, wenn er falsch erfasst wurde.')) change({ kind: 'lot_remove', lot });
};
const showCosts = () => { if (location.hash === '#kosten') loadCosts(); };
window.addEventListener('hashchange', showCosts);
$('reload').addEventListener('click', showCosts);
showCosts();
