// Events («Anlässe»): photos, roll pool, single sheets on a grid, releases to the printer.
'use strict';

let V = null;            // view of the open event (from the server)
let jobId = null;
let curSheet = null;     // id of the sheet in the editor
let selected = null;     // id of the selected print on the sheet
let tab = localStorage.getItem('anlass.tab') || 'roll';   // roll | sheet | asks
let kind = 'roll';
const STATE = { pool: 'wartet', unterwegs: 'unterwegs', wartet: 'wartet am Drucker', 'bestätigt': 'bestätigt',
  druckt: 'druckt', gedruckt: 'gedruckt', fehler: 'Fehler', unklar: 'unklar', abgebrochen: 'abgebrochen' };

async function req(method, path, body) {
  const res = await fetch(path, { method, headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body) });
  const data = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
  if (res.status === 401 && data.login) location.href = '/admin/login?next=/admin/anlaesse';
  if (res.status === 409) { toast(data.error); if (jobId) openJob(jobId); throw new Error(data.error); }
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}
const thumb = (pid, job = jobId) => `/admin-event-thumb/${encodeURIComponent(job)}/${encodeURIComponent(pid)}`;
const paperName = (id) => (V?.papers || []).find((p) => p.id === id)?.name || id;
const photoOf = (pid) => V.job.photos.find((p) => p.id === pid);
const busy = (sid) => V.busy_sheets.includes(sid);
const meters = (mm) => (mm / 1000).toLocaleString('de-CH', { maximumFractionDigits: 2 }) + ' m';
// The papers to choose from: those switched on for this event, and the one already chosen.
const papersOn = (current) => V.papers.filter((p) => p.active || p.id === current);
const look = (it) => { const ph = photoOf(it.photo) || it; return Crop.picture(thumb(ph.id || it.photo), it, ph); };
function warnAll(list) { if (list && list.length) toast(list.join(' · ')); }

// ------------------------------------------------------------ list, pool, stock
async function loadList() {
  const d = await api('/api/admin/events');
  $('protoBar').innerHTML = `Admin-Prototyp · ${d.backend === 'dryrun' ? 'Testmodus: die Druckstation am Drucker-PC (Port 8700) zeigt die Freigaben' : 'Freigaben gehen an den Drucker-PC'} · <a href="/">zum Shop</a>`;
  renderJobs(d.jobs);
  fill($('newPreset'), [['', 'ohne Voreinstellung'], ...d.presets.map((n) => [n, n])]);
  $('newPreset').hidden = !d.presets.length;
  renderPool(d.pool, d.stock);
  renderCapacity(d.capacity);
}

function renderJobs(jobs) {
  $('jobs').innerHTML = jobs.length ? jobs.map((j) => `<a href="#${j.id}" class="${j.id === jobId ? 'active' : ''}">
      <strong>${esc(j.name)}</strong>${j.open ? ' <span class="tag">Einreichen offen</span>' : ''}
      <small>${j.photos} Fotos · ${j.pool} auf Rolle · ${j.sheets} Blätter${j.waiting ? ` · <b class="warn">${j.waiting} offen</b>` : ''} · ${date(j.updated_at)}</small></a>`).join('')
    : '<p class="muted small">Noch kein Anlass.</p>';
}

function rollFor(stock, paper) {
  return stock?.papers?.find((p) => p.paper === paper);
}

// The roll as it would be printed now, unrolled from right to left (turned by 90° so that it fits the page).
// Prints of the open event have a dark frame, those of other events are paler.
function rollSvg(p, b, n) {
  const W = p.roll_width_mm, L = b.length_mm, key = `${p.paper}-${n}`;
  const parts = b.items.map((it, k) => {
    const w = it.rot ? it.h : it.w, h = it.rot ? it.w : it.h, m = it.border_mm || 0, c = it.crop, mine = !jobId || it.job === jobId;
    const src = esc(thumb(it.photo, it.job)), size = `x="${m}" y="${m}" width="${w - 2 * m}" height="${h - 2 * m}"`;
    const img = c && it.fit !== 'fit'
      ? `<svg ${size} viewBox="${c.x} ${c.y} ${c.w} ${c.h}" preserveAspectRatio="none"><image href="${src}" width="1" height="1" preserveAspectRatio="none"/></svg>`
      : `<image href="${src}" ${size} preserveAspectRatio="xMidYMid ${it.fit === 'fit' ? 'meet' : 'slice'}"/>`;
    const place = it.rot ? `translate(${it.x} ${it.y + it.h}) rotate(-90)` : `translate(${it.x} ${it.y})`;
    const name = p.jobs.find((j) => j.id === it.job)?.name || '';
    return `<g opacity="${mine ? 1 : 0.55}"><title>${esc(`${cm(w)} × ${cm(h)} cm · ${name}`)}</title><clipPath id="r${esc(key)}-${k}"><rect width="${w}" height="${h}"/></clipPath>
      <g transform="${place}"><g clip-path="url(#r${esc(key)}-${k})"><rect width="${w}" height="${h}" fill="#fff"/>${img}</g>
      <rect width="${w}" height="${h}" fill="none" stroke="${mine ? '#2f4a3e' : '#999'}" stroke-width="${mine ? 4 : 2}"/></g></g>`;
  }).join('');
  return `<svg viewBox="0 0 ${L} ${W}" style="width:${(100 * L) / Math.max(1600, ...p.layout.map((x) => x.length_mm))}%" role="img" aria-label="Anordnung auf der Rolle, ${Math.round(b.used * 100)} % genutzt">
    <g transform="translate(${L} 0) rotate(90)">${parts}</g></svg>`;
}
let rollOpen = localStorage.getItem('anlass.rolle') !== '0';
function rollView(p) {
  if (p.problem) return `<p class="small q-bad">${esc(p.problem)}</p>`;
  const free = p.layout.reduce((a, b) => a + (1 - b.used) * b.length_mm * p.roll_width_mm, 0) / 1e6;
  return `<details class="roll-view" ${rollOpen ? 'open' : ''}><summary>Anordnung auf der Rolle: <strong>${Math.round(p.efficiency * 100)} % genutzt</strong>
      <span class="muted">· ${free.toLocaleString('de-CH', { maximumFractionDigits: 2 })} m² bleiben leer</span></summary>
    ${p.layout.map((b, n) => `<figure>${rollSvg(p, b, n)}<figcaption class="small muted">${p.layout.length > 1 ? `Bogen ${n + 1}: ` : ''}${cm(p.roll_width_mm)} cm breit, ${meters(b.length_mm)} lang, ${b.items.length} Druck${b.items.length === 1 ? '' : 'e'}, ${Math.round(b.used * 100)} % genutzt</figcaption></figure>`).join('')}
    <p class="small muted">Schraffiert = leeres Papier (samt Rändern und Schnittabstand). ${p.exact ? 'So wird gedruckt, wenn ihr jetzt startet.' : 'Vorläufig: Beim Druck wird bei so vielen Drucken noch genauer angeordnet.'}${p.jobs.some((j) => j.id !== jobId) && jobId ? ' Blasse Bilder gehören zu anderen Anlässen.' : ''}</p></details>`;
}
$('pool').addEventListener('toggle', (ev) => {
  if (!ev.target.matches('.roll-view')) return;
  rollOpen = ev.target.open;
  localStorage.setItem('anlass.rolle', rollOpen ? '1' : '0');
}, true);

function renderPool(pool, stock) {
  $('pool').innerHTML = pool.length ? pool.map((p) => {
    const s = rollFor(stock, p.paper);
    let fit = '';
    if (s && s.roll) {
      const usable = s.roll.remaining_mm - (stock.reserve_mm || 0);
      fit = usable >= p.length_mm
        ? `<span class="small q-good">Rolle: ${meters(s.roll.remaining_mm)}, reicht</span>`
        : `<span class="small q-bad">Rolle: nur ${meters(s.roll.remaining_mm)} (davon ${meters(stock.reserve_mm)} Reserve): neue Rolle nötig</span>`;
    } else if (s) fit = '<span class="small q-bad">Restlänge der Rolle nicht eingetragen</span>';
    const others = p.jobs.filter((j) => j.id !== jobId);
    return `<div class="pool-row"><div><strong>${esc(p.paper_name)}</strong> <span class="muted small">${p.roll_width_mm} mm</span><br>
      <span class="small">${p.prints} Druck${p.prints === 1 ? '' : 'e'}, ${p.exact ? '' : 'etwa '}${meters(p.length_mm)} Rolle</span> · ${fit}
      ${others.length ? `<br><span class="small muted">inbegriffen: wartende Drucke aus ${others.map((j) => esc(j.name)).join(', ')}</span>` : ''}</div>
      <button type="button" class="btn primary" data-roll="${esc(p.paper)}">Rollendruck starten</button>${rollView(p)}</div>`;
  }).join('') : '';
}

$('pool').onclick = async (ev) => {
  const b = ev.target.closest('[data-roll]');
  if (!b) return;
  if (!confirm(`Alle wartenden Rollendrucke auf «${b.closest('.pool-row').querySelector('strong').textContent}» jetzt an die Druckstation schicken? Dort muss jemand die Rolle bestätigen.`)) return;
  try {
    const d = await req('POST', `/api/admin/pool/${encodeURIComponent(b.dataset.roll)}/release`, {});
    toast(d.message);
    renderPool(d.pool, d.stock);
    if (jobId) openJob(jobId);
  } catch (e) { toast(e.message); }
};

$('newJob').onsubmit = async (ev) => {
  ev.preventDefault();
  try {
    const v = await api('/api/admin/events', { name: $('newName').value, preset: $('newPreset').value });
    $('newName').value = '';
    location.hash = v.job.id;
  } catch (e) { toast(e.message); }
};

// ------------------------------------------------------------ open event
let seenBefore = '';
async function openJob(id) {
  if (jobId !== id || !seenBefore) {                  // what came in since the last visit is marked «neu»
    seenBefore = localStorage.getItem(`anlass.${id}`) || new Date().toISOString();
    localStorage.setItem(`anlass.${id}`, new Date().toISOString());
  }
  jobId = id;
  try { setView(await req('GET', `/api/admin/events/${encodeURIComponent(id)}`)); }
  catch (e) { toast(e.message); jobId = null; $('jobView').hidden = true; $('noJob').hidden = false; }
}

function setView(v) {
  V = v;
  jobId = v.job.id;
  $('noJob').hidden = true;
  $('jobView').hidden = false;
  if (document.activeElement !== $('jobName')) $('jobName').value = v.job.name;
  const sheets = v.job.sheets.length, pool = v.pool.filter((p) => p.state === 'pool').length;
  $('jobInfo').textContent = `${v.job.photos.length} Fotos · ${pool} auf Rolle · ${sheets} Blätter · geändert ${date(v.job.updated_at)}`;
  if (!v.job.sheets.some((s) => s.id === curSheet)) curSheet = v.job.sheets[0]?.id || null;
  renderDefaults(); renderTray(); renderInbox(); renderPapers(); renderSubmit(); renderPay(); renderMoney(); renderRollItems(); renderSheets(); renderReleases();
  renderPool(v.pool_all, v.stock);
  renderTab();
  renderCapacity(v.capacity);
  for (const a of $('jobs').querySelectorAll('a')) a.classList.toggle('active', a.getAttribute('href') === '#' + jobId);
}

$('jobName').onchange = async () => {
  try { setView(await req('PUT', `/api/admin/events/${jobId}`, { name: $('jobName').value })); loadList(); }
  catch (e) { toast(e.message); }
};
$('deleteJob').onclick = async () => {
  if (!confirm(`Anlass «${V.job.name}» mit allen Fotos löschen?`)) return;
  try { await req('DELETE', `/api/admin/events/${jobId}`); jobId = null; location.hash = ''; $('jobView').hidden = true; $('noJob').hidden = false; loadList(); }
  catch (e) { toast(e.message); }
};

// ------------------------------------------------------------ defaults and upload
function fill(sel, options, keep = true) {
  const old = sel.value;
  sel.innerHTML = options.map(([v, t]) => `<option value="${esc(v)}">${esc(t)}</option>`).join('');
  if (keep && [...sel.options].some((o) => o.value === old)) sel.value = old;
}

function renderDefaults() {
  kind = tab === 'sheet' ? 'sheet' : 'roll';
  fill($('dSize'), [...V.sizes.map((s) => [`${s[0]}x${s[1]}`, `${cm(s[0])} × ${cm(s[1])} cm`]), ['custom', 'eigene Grösse …']]);
  fill($('dPaper'), papersOn().filter((p) => kind === 'sheet' || p.roll)
    .map((p) => [p.id, p.roll ? `${p.name} (Rolle ${p.roll_width_mm} mm)` : `${p.name} (nur Einzelblätter)`]));
  const st = (V.stock?.papers || []).find((x) => x.paper === $('dPaper').value);
  const count = (id) => st?.sheets.find((x) => x.format === id)?.count;
  fill($('dFormat'), V.sheet_formats.map((f) => [f.id, `${f.name} (${f.width_mm}×${f.height_mm}) · `
    + (count(f.id) ? `${count(f.id)} an Lager` : 'nicht an Lager')]));
  $('dCustomBox').hidden = $('dSize').value !== 'custom';
  $('dFormatBox').hidden = kind !== 'sheet';
  const paper = V.papers.find((p) => p.id === $('dPaper').value);
  const canBorderless = kind === 'sheet' ? V.sheet_borderless : !!paper?.borderless_roll;
  $('dBorderless').disabled = !canBorderless;
  if (!canBorderless) $('dBorderless').checked = false;
  $('dBorderlessBox').title = canBorderless ? '' : (kind === 'sheet' ? 'Dieser Drucker druckt Einzelblätter nicht randlos' : 'Randlos geht auf dieser Rollenbreite nicht');
}
// ------------------------------------------------------------ what the stock is still good for (read only)
let capSize = localStorage.getItem('anlass.size') || '', capData = [];
function renderCapacity(list) {
  capData = list || [];
  const sizes = capData[0]?.sizes || [];
  if (!sizes.length) { $('capacity').innerHTML = '<p class="muted small">Noch kein Papier an Lager eingetragen (<a href="/admin#papier">Papier &amp; Lager</a>).</p>'; return; }
  const key = (s) => `${s.w}x${s.h}`;
  if (!sizes.some((s) => key(s) === capSize)) capSize = key(sizes.find((s) => s.w === 200 && s.h === 300) || sizes[0]);
  $('capacity').innerHTML = `<label class="field">Grösse <select id="capSel">${sizes.map((s) => `<option value="${key(s)}" ${key(s) === capSize ? 'selected' : ''}>${cm(s.w)} × ${cm(s.h)} cm</option>`).join('')}</select></label>
    ${capData.map((p) => {
      const s = p.sizes.find((x) => key(x) === capSize), usable = Math.max(p.roll_mm - p.planned_mm, 0);
      return `<div class="cap"><strong>${esc(p.name)}</strong><br>
        <span class="big ${s.roll + s.sheet ? '' : 'q-bad'}">${s.roll + s.sheet ? `ca. ${s.roll + s.sheet}` : 'keine'}</span> Drucke
        ${s.roll && s.sheet ? `<span class="muted small">(${s.roll} Rolle, ${s.sheet} Blattware)</span>` : ''}
        ${p.has_roll ? `<br><span class="small muted">Rolle: noch ${meters(usable)} frei${p.planned_mm ? ` (${meters(p.planned_mm)} schon verplant)` : ''}${p.state === 'reserve' || p.state === 'leer' ? ' · <span class="q-bad">neue Rolle nötig</span>' : ''}</span>` : ''}
        ${p.sheets.length ? `<br><span class="small muted">Blätter: ${p.sheets.map((x) => `${x.count} × ${esc(x.name)}`).join(', ')}</span>` : ''}</div>`;
    }).join('')}
    <p class="muted small">Geschätzt, wenn nur diese Grösse gedruckt wird. Einkauf und Zählung unter <a href="/admin#papier">Papier &amp; Lager</a>.</p>`;
}
$('capacity').onchange = () => { capSize = $('capSel').value; localStorage.setItem('anlass.size', capSize); renderCapacity(capData); };

// ------------------------------------------------------------ what guests pay, and the settlement
const chf = (c) => (c == null ? '–' : money(Math.round(c)));
function renderPay() {
  if ($('pay').contains(document.activeElement) && document.activeElement.type === 'range') return;
  const s = V.job.submit, row = V.money.samples, open = $('pay').querySelector('details')?.open;
  $('pay').innerHTML = `<p class="muted small">Community-Mitglieder melden sich auf der Gästeseite mit ihrem Konto an und drucken an Anlässen immer gratis. Das zählt nicht zu ihren Gratisdrucken im Shop.</p>
    <div class="field">Andere Teilnehmer <span class="seg" id="paySeg" style="align-self:start"><button type="button" data-pay="0" class="${s.pay ? '' : 'on'}">drucken gratis</button><button type="button" data-pay="1" class="${s.pay ? 'on' : ''}">bezahlen</button></span></div>
    ${s.pay ? `<div class="margin-row"><span>kostendeckend</span><input type="range" id="margin" min="0" max="100" step="5" value="${s.margin}" aria-label="Marge: 0 kostendeckend, 100 normaler Preis"><span>normaler Preis</span></div>
      <p><strong id="marginText">${marginText(s.margin)}</strong></p>
      <details ${open ? 'open' : ''}><summary>Preise ansehen (inkl. MWST)</summary><div class="scroll-x">${row.map((p) => `<h3>${esc(p.name)}</h3><table class="data"><thead><tr><th>Grösse</th><th>kostendeckend</th><th>an diesem Anlass</th><th>normal</th></tr></thead>
        <tbody>${p.rows.map((r) => `<tr><td>${cm(r.w)} × ${cm(r.h)} cm</td><td class="muted">${chf(r.cost_cents)}</td><td><strong>${chf(r.price_cents)}</strong></td><td class="muted">${chf(r.normal_cents)}</td></tr>`).join('')}</tbody></table>`).join('')}</div>
        <p class="muted small">Fehlt der Einkaufspreis eines Papiers, gilt der normale Preis; fehlt der Verkaufspreis, der kostendeckende.</p></details>
      <p class="muted small">Wer schon eingereicht hat, behält den Preis, den er gesehen hat.</p>` : ''}`;
}
const marginText = (m) => (Number(m) === 0 ? 'Kostendeckend: nur Papier und Tinte' : Number(m) === 100 ? 'Normaler Preis wie im Shop' : `${m} % der normalen Marge`);
$('pay').oninput = (ev) => { if (ev.target.id === 'margin') $('marginText').textContent = marginText(ev.target.value); };
$('pay').onchange = async (ev) => {
  if (ev.target.id !== 'margin') return;
  const v = ev.target.value;
  ev.target.blur();
  try { setView(await req('POST', `/api/admin/events/${jobId}/submit`, { margin: v })); toast('Gespeichert'); } catch (e) { toast(e.message); }
};
$('pay').onclick = async (ev) => {
  const b = ev.target.closest('[data-pay]');
  if (!b) return;
  try { setView(await req('POST', `/api/admin/events/${jobId}/submit`, { pay: b.dataset.pay === '1' })); toast('Gespeichert'); } catch (e) { toast(e.message); }
};

function renderMoney() {
  if ($('money').contains(document.activeElement) && document.activeElement.matches('input')) return;
  const m = V.money, guests = m.guests.filter((g) => g.prints || g.paid_cents), free = guests.filter((g) => g.member), result = m.result_cents;
  $('money').innerHTML = `<div class="stats"><div><span>Einnahmen (ohne MWST)</span><strong>${chf(m.net_cents || 0)}</strong></div>
      <div><span>Ausgaben</span><strong>${chf(m.paper_cents + m.ink_cents + m.expense_cents)}</strong></div>
      <div><span>${result < 0 ? 'Verlust' : 'Gewinn'} bisher</span><strong class="${result < 0 ? 'q-bad' : 'q-good'}">${chf(result)}</strong></div>
      ${m.open_cents > 0 ? `<div><span>noch zu bezahlen</span><strong class="warn">${chf(m.open_cents)}</strong></div>` : ''}</div>
    <table class="data settle"><tbody>
      <tr><td>Von Gästen bezahlt</td><td class="n">${chf(m.guest_cents || 0)}</td></tr>
      <tr><td>Weitere Einnahmen, z. B. Kasse, Spenden (inkl. MWST)</td><td class="n"><input type="number" id="mIncome" min="0" step="0.05" value="${m.hand_cents == null ? '' : m.hand_cents / 100}" placeholder="0.00" aria-label="Weitere Einnahmen in CHF"></td></tr>
      ${m.vat_percent ? `<tr><td class="muted">davon MWST ${m.vat_percent} %</td><td class="n muted">−${chf((m.gross_cents || 0) - (m.net_cents || 0))}</td></tr>` : ''}
      <tr><td>Papier (${m.prints} gedruckt)</td><td class="n">−${chf(m.paper_cents)}</td></tr>
      <tr><td>Tinte</td><td class="n">−${chf(m.ink_cents)}</td></tr>
      <tr><td>Weitere Ausgaben, z. B. Miete (ohne MWST)</td><td class="n"><input type="number" id="mExpense" min="0" step="0.05" value="${m.expense_cents ? m.expense_cents / 100 : ''}" placeholder="0.00" aria-label="Weitere Ausgaben in CHF"></td></tr>
      <tr class="sum"><td>${result < 0 ? 'Verlust' : 'Gewinn'}</td><td class="n ${result < 0 ? 'q-bad' : 'q-good'}">${chf(result)}</td></tr></tbody></table>
    ${m.planned_prints ? `<p class="small muted">Noch nicht gedruckt: ${m.planned_prints} Drucke, etwa ${chf(m.planned_cents)} Material. Das kommt noch dazu.</p>` : ''}
    ${m.unpriced ? `<p class="small warn">Bei ${m.unpriced} Drucken fehlt der Einkaufspreis des Papiers, die Ausgaben sind also höher. Nachtragen unter <a href="/admin#papier">Papier &amp; Lager</a>.</p>` : ''}
    ${m.without_price ? `<p class="small warn">Für ${m.without_price} eingereichte Drucke lässt sich kein Preis rechnen: Einkaufs- oder Verkaufspreis des Papiers eintragen.</p>` : ''}
    ${guests.length ? `<h3>Teilnehmer</h3><p class="small muted">${guests.length} mit Drucken, davon ${free.length} Community (gratis)</p>
      <div class="scroll-x"><table class="data"><thead><tr><th>Name</th><th>Drucke</th><th>Betrag</th><th></th></tr></thead><tbody>${guests.map((g) => `<tr data-sub="${esc(g.id)}"><td>${esc(g.name)}${g.member ? ' <span class="tag">Community</span>' : ''}</td><td>${g.prints}</td>
        <td>${g.due_cents ? chf(g.due_cents) : 'gratis'}</td><td>${g.open_cents > 0 ? `${g.paid_cents ? `<span class="warn small">${chf(g.open_cents)} offen</span> ` : ''}<button type="button" class="btn" data-paid="1">bezahlt</button>`
          : g.paid_cents ? `<span class="q-good">bezahlt ✓</span>${g.open_cents < 0 ? ` <span class="warn small">${chf(-g.open_cents)} zu viel</span>` : ''} <button type="button" class="link small" data-paid="0">zurücknehmen</button>` : ''}</td></tr>`).join('')}</tbody></table></div>` : ''}`;
}
$('money').onclick = async (ev) => {
  const b = ev.target.closest('[data-paid]');
  if (!b || (b.dataset.paid === '0' && !confirm('Zahlung zurücknehmen?'))) return;
  try { setView(await req('POST', `/api/admin/events/${jobId}/submissions/${b.closest('[data-sub]').dataset.sub}/paid`, { paid: b.dataset.paid === '1' })); } catch (e) { toast(e.message); }
};
$('money').onchange = async (ev) => {
  const key = { mIncome: 'chf', mExpense: 'expense' }[ev.target.id], v = ev.target.value;
  if (!key) return;
  ev.target.blur();
  try { setView(await req('POST', `/api/admin/events/${jobId}/money`, { [key]: v })); toast('Gespeichert'); } catch (e) { toast(e.message); }
};

// The two pools (roll, sheets) and the requests share one place; own photos go to the pool shown.
function renderTab() {
  const n = { Roll: V.pool.filter((p) => p.state === 'pool').reduce((a, p) => a + p.copies, 0),
    Sheet: V.job.sheets.filter((s) => !busy(s.id)).reduce((a, s) => a + s.items.length, 0), Asks: V.inbox.filter((x) => x.ask !== 'no').length };
  for (const [k, v] of Object.entries(n)) $(`n${k}`).textContent = v || '';
  $('nAsks').classList.toggle('warn', n.Asks > 0);
  for (const b of $('pools').children) b.setAttribute('aria-selected', b.dataset.pool === tab);
  $('paneRoll').hidden = tab !== 'roll'; $('paneSheet').hidden = tab !== 'sheet'; $('paneAsks').hidden = tab !== 'asks';
  $('uploadPanel').hidden = tab === 'asks';
  $('uploadHead').textContent = tab === 'sheet' ? 'Eigene Fotos auf Blattware' : 'Eigene Fotos auf Rolle';
}
$('pools').onclick = (ev) => {
  const b = ev.target.closest('[data-pool]');
  if (!b) return;
  tab = b.dataset.pool; selected = null;
  localStorage.setItem('anlass.tab', tab);
  renderDefaults(); renderSheets(); renderTab();
};
for (const id of ['dSize', 'dPaper']) $(id).onchange = renderDefaults;

function planRequest() {
  let w, h;
  if ($('dSize').value === 'custom') { w = $('dW').value; h = $('dH').value; }
  else [w, h] = $('dSize').value.split('x');
  const r = { kind, w, h, paper: $('dPaper').value, fit: $('dFit').value, copies: $('dCopies').value || 1,
    borderless: $('dBorderless').checked };
  if (kind === 'sheet') { r.format = $('dFormat').value; if (curSheet && !busy(curSheet)) r.sheet = curSheet; }
  if (!w || !h) throw new Error('Bitte eine Grösse angeben');
  if (r.borderless && kind === 'roll') {
    const p = V.papers.find((x) => x.id === r.paper);
    if (p && Number(w) !== p.roll_width_mm && Number(h) !== p.roll_width_mm) {
      if (confirm(`Randlos auf der Rolle braucht eine Seite = Rollenbreite ${p.roll_width_mm} mm. Grösse anpassen?`)) {
        const ratio = Number(h) / Number(w);
        r.w = p.roll_width_mm; r.h = Math.round(p.roll_width_mm * ratio);
      }
    }
  }
  return r;
}

async function upload(files) {
  let r;
  try { r = planRequest(); } catch (e) { return toast(e.message); }
  const msg = $('uploadMsg');
  msg.hidden = false; msg.className = 'small';
  const warnings = [];
  let n = 0;
  for (const f of files) {
    n += 1;
    msg.textContent = `Lade ${n} von ${files.length}: ${f.name} …`;
    const fd = new FormData();
    fd.append('file', f);
    for (const [k, v] of Object.entries(r)) fd.append(k, v === true ? '1' : v === false ? '' : v);
    try {
      const res = await fetch(`/api/admin/events/${jobId}/photos`, { method: 'POST', body: fd });
      const d = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
      if (!res.ok) { warnings.push(`${f.name}: ${d.error}`); continue; }
      warnings.push(...(d.warnings || []));
      setView(d);
    } catch (e) { warnings.push(`${f.name}: ${e.message}`); }
  }
  msg.className = warnings.length ? 'small warn' : 'small q-good';
  msg.textContent = warnings.length ? warnings.join(' · ') : `${files.length} Foto(s) hochgeladen und eingeplant.`;
  loadList();
}
$('drop').onclick = () => $('fileInput').click();
$('fileInput').onchange = () => { upload([...$('fileInput').files]); $('fileInput').value = ''; };
$('drop').ondragover = (e) => { e.preventDefault(); $('drop').classList.add('over'); };
$('drop').ondragleave = () => $('drop').classList.remove('over');
$('drop').ondrop = (e) => { e.preventDefault(); $('drop').classList.remove('over'); upload([...e.dataTransfer.files]); };

function uses(pid) {
  const roll = V.job.pool.filter((p) => p.photo === pid).reduce((n, p) => n + p.copies, 0);
  const sheet = V.job.sheets.reduce((n, s) => n + s.items.filter((i) => i.photo === pid).length, 0);
  return roll + sheet;
}

function renderTray() {
  const subs = Object.fromEntries(V.job.submissions.map((s) => [s.id, s.name]));
  $('tray').innerHTML = V.job.photos.map((p) => {
    const n = uses(p.id);
    return `<div class="photo" data-photo="${esc(p.id)}"><img loading="lazy" src="${thumb(p.id)}" alt="" title="Mit den Einstellungen oben einplanen">
      ${n ? `<span class="tag used">${n}×</span>` : '<span class="tag warn used">offen</span>'}
      <button type="button" class="x" title="Foto löschen">×</button>
      <div class="cap"><span title="${esc(p.name)}">${esc(p.name)}</span><span class="muted">${p.px_w}×${p.px_h}${p.submission ? ' · ' + esc(subs[p.submission] || 'Gast') : ''}</span></div></div>`;
  }).join('') || '<p class="muted small">Noch keine Fotos.</p>';
}
$('tray').onclick = async (ev) => {
  const box = ev.target.closest('[data-photo]');
  if (!box) return;
  const pid = box.dataset.photo;
  try {
    if (ev.target.closest('.x')) {
      if (!confirm('Foto und alle seine Drucke dieses Anlasses entfernen?')) return;
      setView(await req('DELETE', `/api/admin/events/${jobId}/photos/${pid}`));
    } else if (ev.target.tagName === 'IMG') {
      setView(await req('POST', `/api/admin/events/${jobId}/plan`, { photo: pid, ...planRequest() }));
      toast(kind === 'roll' ? 'Zur Rolle gelegt' : 'Zur Blattware gelegt');
    }
    loadList();
  } catch (e) { toast(e.message); }
};

// ------------------------------------------------------------ guest submissions
function renderSubmit() {
  const s = V.job.submit;
  const link = s.code ? `${location.origin}/e/${s.code}` : '';
  const sizes = (s.sizes || V.shop_sizes).map((x) => `${x[0]}x${x[1]}`).join(', ');
  $('submit').innerHTML = `
    <p class="muted small">Gäste laden ihre Fotos mit dem Code vom eigenen Handy hoch und gestalten sie wie im Shop
      (Papier, Grösse, Ausschnitt, Rand, Anzahl). Angeboten wird nur, was an Lager ist; ausgeschaltete Papiere auf Anfrage. Was eindeutig ist, kommt von selbst
      zur Rolle oder zur Blattware; der Rest wartet unter «Anträge» auf euch.</p>
    <label class="check"><input type="checkbox" id="subOpen" ${s.open ? 'checked' : ''}> Einreichen offen</label>
    ${s.code ? `<p>Code <span class="code">${esc(s.code)}</span> · <a href="${esc(link)}" target="_blank">${esc(link)}</a>
      <button type="button" class="link" id="subCopy">Link kopieren</button> · <button type="button" class="link" id="subNewCode">neuer Code</button></p>` : ''}
    <div class="defaults">
      <div class="field">Wenn beides geht <span class="seg" id="subKind"><button type="button" data-k="roll" class="${s.kind === 'roll' ? 'on' : ''}">Rolle</button><button type="button" data-k="sheet" class="${s.kind === 'sheet' ? 'on' : ''}">Blattware</button><button type="button" data-k="ask" class="${s.kind === 'ask' ? 'on' : ''}">nachfragen</button></span></div>
      <label class="field" style="flex:1">Grössen (mm, kurz×lang) <input id="subSizes" value="${esc(sizes)}"></label>
    </div>
    <div class="buttons"><button type="button" class="btn" id="subSave">Grössen speichern</button></div>`;
}

// ------------------------------------------------------------ papers of this event
function renderPapers() {
  const stockOf = (p) => {
    const row = V.stock?.papers?.find((x) => x.paper === p.id), sheets = (row?.sheets || []).filter((x) => x.count > 0);
    const parts = [];
    if (p.roll) parts.push(row?.roll ? `Rolle ${meters(row.roll.remaining_mm)}` : 'Rolle nicht eingetragen');
    if (sheets.length) parts.push(sheets.map((x) => `${x.count}× ${x.name || x.format}`).join(', '));
    return parts.join(' · ') || 'keine Blätter an Lager';
  };
  const at = $('papers').contains(document.activeElement) ? document.activeElement : null, a = at?.dataset;   // keep the focus on a slider
  const key = at?.closest('.limit-box') ? `[data-pid="${at.closest('[data-pid]').dataset.pid}"] [data-${a.l !== undefined ? `l="${a.l}` : `n="${a.n}`}"]` : null;
  $('papers').innerHTML = V.papers.map((p) => `<div class="pp ${p.active ? 'on' : ''}" data-pid="${esc(p.id)}"><label><input type="checkbox" data-paper="${esc(p.id)}" ${p.active ? 'checked' : ''}>
      <strong>${esc(p.name)}</strong><span class="muted">${esc(stockOf(p))}</span>
      <span>${!p.active ? (p.guest_sizes.length ? 'aus, Gäste können anfragen' : 'aus') : p.guest_sizes.length ? `Gäste: ${p.guest_sizes.map((s) => `${cm(s[0])}×${cm(s[1])}`).join(', ')} cm`
        : '<span class="warn">Keine der Grössen passt oder ist an Lager</span>'}</span></label>
      ${p.active ? `<div class="limit"><span class="muted">Grösster Druck an diesem Anlass</span>${LimitBox.html(p.limit, p.largest, p.name)}</div>` : ''}</div>`).join('');
  if (key) $('papers').querySelector(key)?.focus();
  $('freeSize').checked = V.job.submit.free_size;
  renderPresets();
}
$('papers').onchange = async (ev) => {
  if (!ev.target.matches('[data-paper]')) return;
  const boxes = [...$('papers').querySelectorAll('[data-paper]')], on = boxes.filter((b) => b.checked).map((b) => b.dataset.paper);
  try { setView(await req('POST', `/api/admin/events/${jobId}/submit`, { papers: on.length === boxes.length ? null : on })); toast('Gespeichert'); }
  catch (e) { toast(e.message); renderPapers(); }
};

LimitBox.bind($('papers'), async (box, size) => {
  const pid = box.closest('[data-pid]').dataset.pid, max = LimitBox.max(box);
  const none = size.every((v, i) => v >= max[i] - 1);              // all the way: only the general limit
  try { setView(await req('POST', `/api/admin/events/${jobId}/submit`, { limits: { [pid]: none ? null : size } })); toast('Gespeichert'); }
  catch (e) { toast(e.message); }
});
$('freeSize').onchange = async () => {
  try { setView(await req('POST', `/api/admin/events/${jobId}/submit`, { free_size: $('freeSize').checked })); toast('Gespeichert'); }
  catch (e) { toast(e.message); }
};

// Presets: papers, largest sizes, sizes and medium of an event, for the next one.
function renderPresets() {
  const old = $('presetSel')?.value;
  $('presetRow').innerHTML = `<strong>Voreinstellung</strong>${V.presets.length ? `<select id="presetSel" aria-label="Voreinstellung">${V.presets.map((n) => `<option ${n === old ? 'selected' : ''}>${esc(n)}</option>`).join('')}</select>
      <button type="button" class="btn" data-preset="apply">Anwenden</button><button type="button" class="link" data-preset="delete">löschen</button>` : '<span class="muted small">Noch keine.</span>'}
    <button type="button" class="link" data-preset="save">Diese Einstellungen speichern …</button>`;
}
$('presetRow').onclick = async (ev) => {
  const action = ev.target.closest('[data-preset]')?.dataset.preset;
  if (!action) return;
  let name = $('presetSel')?.value;
  if (action === 'save') name = prompt('Name der Voreinstellung. Gespeichert werden Papiere, Obergrenzen, Grössen, «Rolle / Blattware» und Preise für Teilnehmer. Ein vorhandener Name wird überschrieben.', name || V.job.name);
  if (!name || (action === 'delete' && !confirm(`Voreinstellung «${name}» löschen? Anlässe behalten ihre Einstellungen.`))) return;
  if (action === 'apply' && !confirm(`«${name}» anwenden? Papiere, Obergrenzen und Grössen dieses Anlasses werden ersetzt.`)) return;
  try {
    setView(await req('POST', `/api/admin/events/${jobId}/preset`, { name, action }));
    toast({ save: 'Voreinstellung gespeichert', apply: 'Angewendet', delete: 'Gelöscht' }[action]);
    loadList();
  } catch (e) { toast(e.message); }
};

// ------------------------------------------------------------ inbox: what guests handed in
const sizeOf = (r) => `${cm(r.w)} × ${cm(r.h)} cm`;
const isNew = (ph) => (ph.at || '') !== '' && new Date(ph.at) > new Date(seenBefore);

function renderInbox() {
  const all = V.inbox || [], list = all.filter((x) => x.ask !== 'no'), asks = list.filter((x) => x.ask === 'open').length, subs = V.job.submissions;
  document.title = `${list.length ? `(${list.length}) ` : ''}${V.job.name} · Anlässe`;
  if (!subs.length) {
    $('inbox').innerHTML = `<p class="muted small">Noch nichts eingereicht.${V.job.submit.open ? ' Die Seite aktualisiert sich von selbst.' : ' Unten «Einreichen offen» einschalten, dann können Gäste Fotos schicken.'}</p>`;
    return;
  }
  const sums = new Map();
  for (const x of list) {
    const k = `${x.paper_name}, ${sizeOf({ w: Math.min(x.request.w, x.request.h), h: Math.max(x.request.w, x.request.h) })}`;
    sums.set(k, (sums.get(k) || 0) + x.request.copies);
  }
  const total = list.reduce((n, x) => n + x.request.copies, 0);
  const card = (x) => {
    const r = x.request, ph = photoOf(x.photo), sheet = x.targets.find((t) => t.id !== 'roll');
    return `<div class="card ${x.ask === 'open' ? 'ask' : isNew(ph) ? 'new' : ''}" data-inbox="${esc(x.photo)}"><div class="view">${look({ ...r, photo: x.photo })}${isNew(ph) ? '<span class="tag">neu</span>' : ''}</div>
      <div class="text"><strong>${r.copies} × ${sizeOf(r)}</strong><span>${esc(x.paper_name)}${x.ask === 'yes' ? ' (zugesagt)' : ''}</span>
        <span class="muted">${r.border_mm ? `${cm(r.border_mm)} cm Rand` : 'ohne Rand'} · ${r.fit === 'fit' ? 'ganzes Bild' : 'zugeschnitten'}</span>
        <span class="${x.quality.level === 'bad' ? 'q-bad' : x.quality.optimal ? 'muted' : 'q-ok'}">${x.dpi} dpi, ${esc(x.quality.word)}${x.quality.note ? `: ${esc(x.quality.note)}` : ''}</span>
        <span class="muted">${esc(x.name)}</span>
        ${x.ask === 'open' ? `<strong class="warn">Papier angefragt</strong>${x.targets.length ? '' : '<span class="warn">Zurzeit nicht an Lager</span>'}
          <div class="acts"><button type="button" class="btn small" data-answer="1">Ja</button><button type="button" class="btn small" data-answer="0">Nein</button></div>`
          : x.targets.length ? `<div class="acts">${x.targets.some((t) => t.id === 'roll') ? '<button type="button" class="btn small" data-to="roll">Rolle</button>' : ''}
            ${sheet ? `<button type="button" class="btn small" data-to="${esc(sheet.id)}" title="${esc(sheet.label)}">Blattware</button>` : ''}</div>`
          : '<span class="warn">Papier dafür nicht an Lager</span>'}
        <div class="acts">${r.fit === 'fit' ? '' : `<button type="button" class="link" data-crop="${esc(x.photo)}">Ausschnitt</button>`}
          <button type="button" class="link" data-reject="${esc(x.photo)}">entfernen</button></div></div></div>`;
  };
  const guests = [...subs].reverse().map((sub) => {
    const open = list.filter((x) => x.submission === sub.id);
    const no = all.filter((x) => x.submission === sub.id && x.ask === 'no');
    const placed = V.job.photos.filter((p) => p.submission === sub.id && p.placed && p.request);
    return { open: open.length, html: `<div class="guest"><div class="guest-head"><strong>${esc(sub.name)}</strong><span class="muted small">${date(sub.at)}</span>
        ${open.length ? `<span class="tag warn">${open.length} offen</span>` : placed.length ? '<span class="tag gedruckt">alles zugeordnet</span>' : no.length ? '<span class="tag">abgelehnt</span>' : '<span class="muted small">keine Fotos angekommen</span>'}
        ${sub.note ? `<span class="small">«${esc(sub.note)}»</span>` : ''}
        <span class="end small"><button type="button" class="link" data-subdel="${esc(sub.id)}">Einreichung löschen</button></span></div>
      ${open.length ? `<div class="prints">${open.map(card).join('')}</div>` : ''}
      ${no.map((x) => `<p class="small muted" data-inbox="${esc(x.photo)}">Abgelehnt: ${x.request.copies} × ${sizeOf(x.request)} auf ${esc(x.paper_name)} (${esc(x.name)})
        <button type="button" class="link" data-answer="1">doch zusagen</button> · <button type="button" class="link" data-reject="${esc(x.photo)}">entfernen</button></p>`).join('')}
      ${placed.length ? `<details class="small" data-placed="${esc(sub.id)}"><summary>${placed.length} schon zugeordnet</summary><div class="prints small-cards">${placed.map((p) => `<div class="card">
        <div class="view">${look({ ...p.request, photo: p.id })}</div><div class="text"><strong>${p.request.copies} × ${sizeOf(p.request)}</strong><span class="muted">${esc(paperName(p.request.paper))}</span></div></div>`).join('')}</div></details>` : ''}</div>` };
  });
  const opened = new Set([...$('inbox').querySelectorAll('details[open]')].map((d) => d.dataset.placed));
  const ready = list.filter((x) => x.ask !== 'open' && x.targets.length).length;
  $('inbox').innerHTML = `${list.length ? `<p><strong>${total} Druck${total === 1 ? '' : 'e'}</strong> warte${total === 1 ? 't' : 'n'} auf euch${asks ? `, davon <strong class="warn">${asks} mit angefragtem Papier</strong>` : ''}:</p>
      <div class="sums">${[...sums].map(([k, n]) => `<span class="tag">${n} × ${esc(k)}</span>`).join('')}</div>
      ${ready > 1 ? `<div class="buttons"><button type="button" class="btn primary" id="assignAll">Alle ${ready} zuordnen</button>
        <span class="muted small">Zur Rolle, wo es geht, sonst auf das kleinste passende Blatt an Lager.</span></div>` : ''}`
    : '<p class="muted small">Nichts offen: Alles ist der Rolle oder der Blattware zugeordnet.</p>'}
    ${guests.sort((a, b) => Boolean(b.open) - Boolean(a.open)).map((g) => g.html).join('')}`;
  for (const d of $('inbox').querySelectorAll('details')) d.open = opened.has(d.dataset.placed);
}
// The crop editor for a print: from the inbox (its photo), the roll prints or a sheet.
async function editCrop(id, it) {
  const ph = photoOf(it.photo), b = Number(it.border_mm) || 0;
  const r = await Crop.open({ src: thumb(ph.id), title: ph.name, photo: ph, w: it.w, h: it.h, border_mm: b,
    look: Crop.lookOf(it.crop, ph.px_w, ph.px_h, it.w - 2 * b, it.h - 2 * b),
    judge: (dpi, w, h) => { const q = printQuality(V.quality, dpi, w, h); return [q.cls, `${Math.round(dpi)} dpi, ${q.word}. ${q.note}`]; } });
  if (!r) return;
  try { setView(await req('POST', `/api/admin/events/${jobId}/crop`, { item: id, crop: r.crop, w: r.w, h: r.h })); toast('Ausschnitt gespeichert'); }
  catch (e) { toast(e.message); }
}

const submitClick = async (ev) => {
  const t = ev.target;
  const post = (path, body) => req('POST', `/api/admin/events/${jobId}${path}`, body);
  try {
    if (t.dataset.crop) { const x = V.inbox.find((i) => i.photo === t.dataset.crop); await editCrop(x.photo, { ...x.request, photo: x.photo }); }
    else if (t.dataset.reject) { if (confirm('Diesen Druck entfernen? Das Foto wird gelöscht.')) setView(await req('DELETE', `/api/admin/events/${jobId}/photos/${t.dataset.reject}`)); }
    else if (t.dataset.answer) { setView(await post('/answer', { photo: t.closest('[data-inbox]').dataset.inbox, yes: t.dataset.answer === '1' })); loadList(); }
    else if (t.id === 'subOpen') setView(await post('/submit', { open: t.checked }));
    else if (t.id === 'subNewCode') { if (confirm('Neuer Code? Der alte gilt dann nicht mehr.')) setView(await post('/submit', { new_code: true })); }
    else if (t.id === 'subCopy') { await navigator.clipboard.writeText(`${location.origin}/e/${V.job.submit.code}`); toast('Link kopiert'); }
    else if (t.closest('#subKind [data-k]')) setView(await post('/submit', { kind: t.closest('[data-k]').dataset.k }));
    else if (t.id === 'subSave') {
      const sizes = $('subSizes').value.split(',').map((x) => x.trim().toLowerCase().split(/[x×*]/).map(Number)).filter((x) => x.length === 2 && x.every((n) => n > 0));
      setView(await post('/submit', { sizes }));
      toast('Gespeichert');
    } else if (t.dataset.to || t.id === 'assignAll') {
      const choices = t.dataset.to ? { [t.closest('[data-inbox]').dataset.inbox]: t.dataset.to }
        : Object.fromEntries(V.inbox.filter((x) => !['open', 'no'].includes(x.ask) && x.targets.length).map((x) => [x.photo, 'auto']));
      const d = await post('/assign', { choices });
      setView(d); warnAll(d.warnings); if (!d.warnings?.length) toast('Zugeordnet');
      loadList();
    } else if (t.dataset.subdel) {
      if (confirm('Diese Einreichung mit allen Fotos löschen?')) setView(await req('DELETE', `/api/admin/events/${jobId}/submissions/${t.dataset.subdel}`));
    }
  } catch (e) { toast(e.message); }
};
$('submit').onclick = $('inbox').onclick = submitClick;

// ------------------------------------------------------------ roll prints of this event
const guestOf = (ph) => V.job.submissions.find((s) => s.id === ph.submission)?.name;
function qualityOf(it, ph) {
  const b = Number(it.border_mm) || 0, w = it.w - 2 * b, h = it.h - 2 * b, c = it.crop || { w: 1, h: 1 };
  const x = (ph.px_w * c.w) / (w / 25.4), y = (ph.px_h * c.h) / (h / 25.4), dpi = it.fit === 'fit' ? Math.max(x, y) : Math.min(x, y);
  const q = printQuality(V.quality, dpi, it.w, it.h);
  return `<span class="${q.cls === 'q-good' ? 'muted' : q.cls}">${Math.round(dpi)} dpi, ${esc(q.word)}</span>`;
}

function renderRollItems() {
  if (!V.pool.length) { $('rollItems').innerHTML = '<p class="muted small">Keine Rollendrucke. Unten eigene Fotos hochladen; Drucke von Gästen kommen von selbst.</p>'; return; }
  $('rollItems').innerHTML = `<div class="prints">${V.pool.map((p) => {
    const ph = photoOf(p.photo) || {}, fixed = p.state !== 'pool', dis = fixed ? 'disabled' : '';
    return `<div class="card ${!fixed && isNew(ph) ? 'new' : ''}" data-item="${esc(p.id)}"><div class="view">${look(p)}${fixed ? `<span class="tag ${esc(p.state)}">${STATE[p.state] || esc(p.state)}</span>` : isNew(ph) ? '<span class="tag">neu</span>' : ''}</div>
      <div class="text"><strong>${esc(guestOf(ph) || ph.name || p.photo)}</strong>${guestOf(ph) ? `<span class="muted">${esc(ph.name)}</span>` : ''}
        <span><input type="number" data-k="w" aria-label="Breite in mm" value="${p.w}" ${dis}> × <input type="number" data-k="h" aria-label="Höhe in mm" value="${p.h}" ${dis}> mm</span>
        <select data-k="paper" aria-label="Papier" ${dis}>${papersOn(p.paper).map((x) => `<option value="${esc(x.id)}" ${x.id === p.paper ? 'selected' : ''}>${esc(x.name)}</option>`).join('')}</select>
        <select data-k="fit" aria-label="Bild" ${dis}><option value="fill" ${p.fit === 'fill' ? 'selected' : ''}>füllend</option><option value="fit" ${p.fit === 'fit' ? 'selected' : ''}>ganzes Bild</option></select>
        <span><input type="number" data-k="copies" aria-label="Anzahl" min="1" max="100" value="${p.copies}" ${dis}> Stück
          <label><input type="checkbox" data-k="borderless" ${p.borderless ? 'checked' : ''} ${dis}> randlos</label></span>
        ${p.border_mm ? `<span class="muted">${cm(p.border_mm)} cm Rand</span>` : ''}${qualityOf(p, ph)}
        ${p.cost_cents == null ? '' : `<span class="muted">Kosten ${money(p.cost_cents)}${p.copies > 1 ? ` pro Stück, ${money(p.cost_cents * p.copies)} zusammen` : ''}</span>`}
        ${!fixed && V.switches[p.id] ? `<div class="acts switch" title="${esc(V.switches[p.id])}"><button type="button" class="btn small" data-tosheet>${p.copies > 1 ? `Alle ${p.copies} auf Blatt` : 'Auf Blatt'}</button>
          ${p.copies > 1 ? '<button type="button" class="btn small" data-tosheet="1">nur 1</button>' : ''}</div>` : ''}
        ${fixed ? '' : `<div class="acts">${p.fit === 'fit' ? '' : '<button type="button" class="link" data-cropitem>Ausschnitt</button>'}
          <button type="button" class="link" data-del>entfernen</button></div>`}</div></div>`;
  }).join('')}</div>`;
}
async function savePool(card, remove = false) {
  const g = (k) => card.querySelector(`[data-k="${k}"]`);
  const row = { id: card.dataset.item, w: g('w').value, h: g('h').value, paper: g('paper').value, copies: g('copies').value,
    fit: g('fit').value, borderless: g('borderless').checked };
  try { setView(await req('PUT', `/api/admin/events/${jobId}`, { pool: remove ? [] : [row], pool_remove: remove ? [row.id] : [] })); loadList(); }
  catch (e) { toast(e.message); renderRollItems(); }
}
$('rollItems').onchange = (ev) => { if (ev.target.closest('[data-k]')) savePool(ev.target.closest('[data-item]')); };
$('rollItems').onclick = async (ev) => {
  const tr = ev.target.closest('[data-item]');
  if (!tr) return;
  if (ev.target.closest('[data-del]')) savePool(tr, true);
  if (ev.target.closest('[data-cropitem]')) editCrop(tr.dataset.item, V.pool.find((p) => p.id === tr.dataset.item));
  if (ev.target.closest('[data-tosheet]')) {
    try {
      setView(await req('POST', `/api/admin/events/${jobId}/move`, { item: tr.dataset.item, kind: 'sheet', copies: ev.target.closest('[data-tosheet]').dataset.tosheet || null }));
      toast('Zur Blattware verschoben'); loadList();
    } catch (e) { toast(e.message); }
  }
};

// ------------------------------------------------------------ single sheets
function sheetCheck(sid) { return V.check.find((c) => c.id === sid); }
function releaseOf(sid) { return V.releases.find((r) => r.kind === 'sheet' && r.sheet_id === sid); }

// Are there enough sheets of this paper and format for all sheets still open?
function stockNote(m) {
  if (m.format === 'custom') return '';
  const have = rollFor(V.stock, m.paper)?.sheets.find((x) => x.format === m.format)?.count || 0;
  const need = V.job.sheets.filter((x) => x.items.length && !busy(x.id) && x.medium.paper === m.paper && x.medium.format === m.format).length;
  return have >= Math.max(need, 1) ? '' : `<p class="q-bad">${have ? `Nur ${have} Blatt an Lager, ${need} nötig` : 'Dieses Blatt ist nicht an Lager'}</p>`;
}

function renderSheets() {
  const sheets = V.job.sheets;
  $('sheetTabs').innerHTML = sheets.map((s, i) => {
    const c = sheetCheck(s.id);
    const r = busy(s.id) ? releaseOf(s.id) : null;
    return `<button type="button" data-sheet="${esc(s.id)}" class="${s.id === curSheet ? 'on' : ''} ${c?.errors.length ? 'err' : ''}">
      Bogen ${i + 1} · ${esc(c?.page.label || '')} (${s.items.length})${r ? ` <span class="tag ${esc(r.status)}">${STATE[r.status] || esc(r.status)}</span>` : ''}</button>`;
  }).join('') + '<button type="button" id="addSheet">+ leerer Bogen</button>'
    + (sheets.filter((s) => s.items.length && !busy(s.id)).length > 1 ? ' <button type="button" id="releaseAll">Alle bereiten Bogen freigeben</button>' : '');
  const s = sheets.find((x) => x.id === curSheet);
  if (!s) {
    $('sheetEditor').innerHTML = '<p class="muted small">Keine Blattware. Unten eigene Fotos hochladen oder Rollendrucke hierher verschieben.</p>';
    return;
  }
  const c = sheetCheck(s.id);
  const locked = busy(s.id);
  const m = s.medium;
  const it = s.items.find((i) => i.id === selected);
  const ph = it ? photoOf(it.photo) : null;
  $('sheetEditor').innerHTML = `<div class="editor">
    <div class="stage-wrap">${sheetSvg(s, c, locked)}
      <p class="small muted" style="margin:8px 0 0">${esc(c.page.label)} · ${c.page.w}×${c.page.h} mm · Raster ${V.job.options.snap_mm} mm${locked ? ' · freigegeben, nicht mehr änderbar' : ' · ziehen zum Verschieben, Pfeiltasten, R = drehen, Entf = entfernen'}</p></div>
    <div class="side-box">
      ${s.items.length ? `<div class="on-sheet">${s.items.map((i) => `<div class="${i.id === selected ? 'on' : ''}" data-pick="${esc(i.id)}">${look(i)}
        <span>${cm(i.w)} × ${cm(i.h)} cm</span>${V.switches[i.id] ? `<button type="button" class="btn small" data-toroll="${esc(i.id)}">Auf Rolle</button>` : ''}</div>`).join('')}</div>` : ''}
      <label class="field">Blatt <select id="sFormat" ${locked ? 'disabled' : ''}>${V.sheet_formats.map((f) => `<option value="${esc(f.id)}" ${m.format === f.id ? 'selected' : ''}>${esc(f.name)}</option>`).join('')}<option value="custom" ${m.format === 'custom' ? 'selected' : ''}>eigene Grösse</option></select></label>
      ${m.format === 'custom' ? `<span><input id="sW" type="number" value="${m.width_mm}" style="width:70px" ${locked ? 'disabled' : ''}> × <input id="sH" type="number" value="${m.height_mm}" style="width:70px" ${locked ? 'disabled' : ''}> mm</span>` : ''}
      <label class="field">Papier <select id="sPaper" ${locked ? 'disabled' : ''}>${papersOn(m.paper).map((p) => `<option value="${esc(p.id)}" ${m.paper === p.id ? 'selected' : ''}>${esc(p.name)}</option>`).join('')}</select></label>
      <label class="check"><input type="checkbox" id="sBorderless" ${m.borderless ? 'checked' : ''} ${locked || !V.sheet_borderless ? 'disabled' : ''}> randlos</label>
      ${it ? `<div class="panel" style="padding:10px"><strong class="small">${esc(ph?.name || '')}</strong>
        <div class="small">${it.w}×${it.h} mm${it.rot ? ', gedreht' : ''}</div>
        <span><input id="iW" type="number" value="${it.w}" style="width:64px" ${locked ? 'disabled' : ''}> × <input id="iH" type="number" value="${it.h}" style="width:64px" ${locked ? 'disabled' : ''}></span>
        <select id="iFit" ${locked ? 'disabled' : ''}><option value="fill" ${it.fit === 'fill' ? 'selected' : ''}>füllend</option><option value="fit" ${it.fit === 'fit' ? 'selected' : ''}>ganz</option></select>
        ${locked ? '' : `<div class="buttons">${it.fit === 'fit' ? '' : '<button type="button" class="btn" id="iCrop">Ausschnitt</button>'}<button type="button" class="btn" id="iRot">Drehen</button><button type="button" class="btn" id="iDel">Entfernen</button></div>`}</div>` : ''}
      <div class="msgs">${c.errors.map((e) => `<p class="q-bad">${esc(e)}</p>`).join('')}${c.warnings.map((w) => `<p class="q-ok">${esc(w)}</p>`).join('')}${locked ? '' : stockNote(m)}</div>
      ${locked ? `<p class="small">Freigegeben: <span class="tag ${esc(releaseOf(s.id)?.status)}">${STATE[releaseOf(s.id)?.status] || ''}</span></p>` : `
      <div class="buttons" style="flex-direction:column;align-items:stretch">
        <button type="button" class="btn" id="sArrange">Automatisch anordnen</button>
        <button type="button" class="btn" id="sPreview">Vorschau-PDF</button>
        <button type="button" class="btn primary" id="sRelease" ${c.errors.length || !s.items.length ? 'disabled' : ''}>Freigeben zum Drucken</button>
        ${s.items.length ? '' : '<button type="button" class="btn" id="sDelete">Bogen entfernen</button>'}
      </div>`}
    </div></div>`;
  bindEditor(s, locked);
}

function sheetSvg(s, c, locked) {
  const pg = c.page;
  const flags = c.flags || {};
  const items = s.items.map((it) => {
    const w = it.rot ? it.h : it.w, h = it.rot ? it.w : it.h;
    const img = Crop.content(thumb(it.photo), it, photoOf(it.photo));
    const inner = it.rot ? `<g transform="translate(${w} 0) rotate(90)">${img}</g>` : img;
    const color = flags[it.id] === 'error' ? '#b3261e' : flags[it.id] === 'warn' ? '#c77700' : it.id === selected ? '#2f4a3f' : '#999';
    return `<g class="it" data-item="${esc(it.id)}" transform="translate(${it.x} ${it.y})">
      <clipPath id="cl-${esc(it.id)}"><rect width="${w}" height="${h}"/></clipPath>
      <g clip-path="url(#cl-${esc(it.id)})">${inner}</g>
      <rect width="${w}" height="${h}" fill="none" stroke="${color}" stroke-width="${it.id === selected ? 1.4 : 0.6}"/></g>`;
  }).join('');
  const scale = Math.min(620 / pg.w, 560 / pg.h);
  return `<svg id="stage" viewBox="0 0 ${pg.w} ${pg.h}" width="${Math.round(pg.w * scale)}" height="${Math.round(pg.h * scale)}" ${locked ? 'class="locked"' : ''}>
    <rect x="${pg.x0}" y="${pg.y0}" width="${pg.x1 - pg.x0}" height="${pg.y1 - pg.y0}" fill="none" stroke="#9bb" stroke-dasharray="2 2" stroke-width="0.4"/>
    ${items}</svg>`;
}

let saveTimer = null;
function saveSheets(now = false) {
  clearTimeout(saveTimer);
  const go = async () => {
    try { setView(await req('PUT', `/api/admin/events/${jobId}`, { sheets: V.job.sheets, layout_rev: V.job.layout_rev })); }
    catch (e) { toast(e.message); }
  };
  if (now) return go();
  saveTimer = setTimeout(go, 250);
}

function bindEditor(s, locked) {
  for (const b of $('sheetTabs').querySelectorAll('[data-sheet]')) b.onclick = () => { curSheet = b.dataset.sheet; selected = null; renderSheets(); };
  $('addSheet').onclick = () => {
    const old = V.job.sheets.find((x) => x.id === curSheet)?.medium;
    const base = old && papersOn().some((p) => p.id === old.paper) ? old : { kind: 'sheet', format: $('dFormat').value, paper: $('dPaper').value, borderless: false };
    V.job.sheets.push({ id: '', medium: { ...base }, items: [] });
    saveSheets(true).then(() => { curSheet = V.job.sheets[V.job.sheets.length - 1]?.id; renderSheets(); });
  };
  if ($('releaseAll')) $('releaseAll').onclick = () => release(V.job.sheets.filter((x) => x.items.length && !busy(x.id)).map((x) => x.id));
  const svg = $('stage');
  if (!svg) return;
  const pt = (ev) => { const p = svg.createSVGPoint(); p.x = ev.clientX; p.y = ev.clientY; return p.matrixTransform(svg.getScreenCTM().inverse()); };
  const pg = sheetCheck(s.id).page;
  const snap = V.job.options.snap_mm;
  const snapTo = (v, o) => o + Math.round((v - o) / snap) * snap;
  svg.onpointerdown = (ev) => {
    const g = ev.target.closest('.it');
    selected = g ? g.dataset.item : null;
    if (!g) { renderSheets(); return; }
    const it = s.items.find((i) => i.id === selected);
    if (locked) { renderSheets(); return; }
    const start = pt(ev), ox = it.x, oy = it.y;
    let moved = false;
    svg.setPointerCapture(ev.pointerId);
    svg.onpointermove = (e) => {
      const p = pt(e);
      it.x = Math.round(snapTo(ox + p.x - start.x, pg.x0) * 10) / 10;
      it.y = Math.round(snapTo(oy + p.y - start.y, pg.y0) * 10) / 10;
      moved = moved || it.x !== ox || it.y !== oy;
      g.setAttribute('transform', `translate(${it.x} ${it.y})`);
    };
    svg.onpointerup = () => { svg.onpointermove = null; svg.onpointerup = null; if (moved) saveSheets(true); else renderSheets(); };
  };
  if (locked) return;
  const medium = () => {
    s.medium = { ...s.medium, format: $('sFormat').value, paper: $('sPaper').value, borderless: $('sBorderless').checked,
      width_mm: $('sW') ? $('sW').value : s.medium.width_mm || 300, height_mm: $('sH') ? $('sH').value : s.medium.height_mm || 400 };
    saveSheets(true);
  };
  for (const id of ['sFormat', 'sPaper', 'sBorderless', 'sW', 'sH']) if ($(id)) $(id).onchange = medium;
  const it = s.items.find((i) => i.id === selected);
  if (it) {
    $('iW').onchange = () => { it.w = Number($('iW').value); saveSheets(true); };
    $('iH').onchange = () => { it.h = Number($('iH').value); saveSheets(true); };
    $('iFit').onchange = () => { it.fit = $('iFit').value; saveSheets(true); };
    if ($('iCrop')) $('iCrop').onclick = () => editCrop(it.id, it);
    $('iRot').onclick = () => { it.rot = !it.rot; saveSheets(true); };
    $('iDel').onclick = () => { s.items = s.items.filter((x) => x !== it); selected = null; saveSheets(true); };
  }
  const strip = $('sheetEditor').querySelector('.on-sheet');
  if (strip) strip.onclick = async (ev) => {
    const roll = ev.target.closest('[data-toroll]'), pick = ev.target.closest('[data-pick]');
    if (!roll) { if (pick) { selected = pick.dataset.pick; renderSheets(); } return; }
    try {
      setView(await req('POST', `/api/admin/events/${jobId}/move`, { item: roll.dataset.toroll, kind: 'roll' }));
      selected = null; toast('Zur Rolle verschoben'); loadList();
    } catch (e) { toast(e.message); }
  };
  $('sArrange').onclick = async () => {
    try { setView(await req('POST', `/api/admin/events/${jobId}/arrange`, { sheet: s.id })); } catch (e) { toast(e.message); }
  };
  $('sPreview').onclick = async () => {
    try { const d = await req('POST', `/api/admin/events/${jobId}/preview`, { sheet: s.id }); window.open(d.pdf_url, '_blank'); }
    catch (e) { toast(e.message); }
  };
  $('sRelease').onclick = () => release([s.id]);
  if ($('sDelete')) $('sDelete').onclick = () => { V.job.sheets = V.job.sheets.filter((x) => x !== s); saveSheets(true); };
}

async function release(ids) {
  const what = ids.length === 1 ? 'diesen Bogen' : `${ids.length} Bogen`;
  if (!confirm(`${what} zum Drucken freigeben? Er erscheint an der Druckstation und wird gedruckt, sobald dort jemand das Blatt einlegt und bestätigt.`)) return;
  try { const d = await req('POST', `/api/admin/events/${jobId}/release`, { sheets: ids }); setView(d); toast(d.message); }
  catch (e) { toast(e.message); }
}

document.addEventListener('keydown', (ev) => {
  if (!V || !selected || document.querySelector('dialog[open]') || ev.target.matches('input, select, textarea')) return;
  const s = V.job.sheets.find((x) => x.id === curSheet);
  const it = s?.items.find((i) => i.id === selected);
  if (!it || busy(s.id)) return;
  const step = V.job.options.snap_mm * (ev.shiftKey ? 5 : 1);
  const moves = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] };
  if (moves[ev.key]) { it.x += moves[ev.key][0]; it.y += moves[ev.key][1]; ev.preventDefault(); renderSheets(); saveSheets(); }
  else if (ev.key === 'r' || ev.key === 'R') { it.rot = !it.rot; saveSheets(true); }
  else if (ev.key === 'Delete' || ev.key === 'Backspace') { s.items = s.items.filter((x) => x !== it); selected = null; ev.preventDefault(); saveSheets(true); }
});

// ------------------------------------------------------------ releases
function renderReleases() {
  const rel = V.releases;
  $('releases').innerHTML = rel.length ? rel.map((r) => `<div class="rel"><span class="tag ${esc(r.status)}">${STATE[r.status] || esc(r.status)}</span>
      <strong>${r.kind === 'roll' ? 'Rollendruck' : `Bogen ${r.sheet_no}`}</strong> <span class="muted">${esc(r.label)} · ${r.count} Drucke · ${date(r.at)}</span>
      ${r.message ? `<span class="small ${r.status === 'gedruckt' ? 'muted' : 'q-bad'}">${esc(r.message)}</span>` : ''}
      ${r.kind === 'roll' && ['fehler', 'abgebrochen', 'unklar'].includes(r.status) ? `<button type="button" class="link" data-back="${esc(r.id)}">zurück zur Rolle</button>` : ''}</div>`).join('')
    : '<p class="muted small">Noch nichts freigegeben.</p>';
}
$('releases').onclick = async (ev) => {
  const b = ev.target.closest('[data-back]');
  if (!b) return;
  if (!confirm('Die Drucke dieses Rollendrucks wieder zur Rolle legen? Vorher an der Druckstation prüfen, dass nichts davon gedruckt wurde.')) return;
  try { setView(await req('POST', `/api/admin/events/${jobId}/back-to-pool`, { release: b.dataset.back })); loadList(); }
  catch (e) { toast(e.message); }
};

// ------------------------------------------------------------ start
function route() {
  const id = location.hash.slice(1);
  if (id) openJob(id); else { jobId = null; $('jobView').hidden = true; $('noJob').hidden = false; }
  loadList();
}
window.addEventListener('hashchange', route);
$('reload').onclick = route;
route();
setInterval(() => {   // status from the printer, new submissions (not while typing)
  if (!jobId || document.activeElement?.matches('input, select, textarea') || document.querySelector('dialog[open]')) return;
  req('GET', `/api/admin/events/${encodeURIComponent(jobId)}`).then(setView).catch(() => {});
}, 20000);
api('/api/config').then((c) => { $('fileInput').accept = c.extensions.join(','); $('formats').textContent = c.formats; }).catch(() => {});
