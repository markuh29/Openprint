// Events («Anlässe»): photos, roll pool, single sheets on a grid, releases to the printer.
'use strict';

let V = null;            // view of the open event (from the server)
let jobId = null;
let curSheet = null;     // id of the sheet in the editor
let selected = null;     // id of the selected print on the sheet
let kind = 'roll';
const STATE = { pool: 'im Pool', unterwegs: 'unterwegs', wartet: 'wartet am Drucker', 'bestätigt': 'bestätigt',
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
function warnAll(list) { if (list && list.length) toast(list.join(' · ')); }

// ------------------------------------------------------------ list, pool, stock
async function loadList() {
  const d = await api('/api/admin/events');
  $('protoBar').innerHTML = `Admin-Prototyp · ${d.backend === 'dryrun' ? 'Testmodus: die Druckstation am Drucker-PC (Port 8700) zeigt die Freigaben' : 'Freigaben gehen an den Drucker-PC'} · <a href="/">zum Shop</a>`;
  renderJobs(d.jobs);
  renderPool(d.pool, d.stock);
  renderStock($('stockPanel'), d.stock, () => loadList());
}

function renderJobs(jobs) {
  $('jobs').innerHTML = jobs.length ? jobs.map((j) => `<a href="#${j.id}" class="${j.id === jobId ? 'active' : ''}">
      <strong>${esc(j.name)}</strong>${j.open ? ' <span class="tag">Einreichen offen</span>' : ''}
      <small>${j.photos} Fotos · ${j.pool} im Rollen-Pool · ${j.sheets} Einzelblätter · ${date(j.updated_at)}</small></a>`).join('')
    : '<p class="muted small">Noch kein Anlass.</p>';
}

function rollFor(stock, paper) {
  return stock?.papers?.find((p) => p.paper === paper);
}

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
    return `<div class="pool-row"><strong>${esc(p.paper_name)}</strong> <span class="muted small">${p.roll_width_mm} mm</span><br>
      <span class="small">${p.prints} Drucke aus ${p.jobs.map((j) => esc(j.name)).join(', ')}</span><br>
      <span class="small muted">etwa ${meters(p.length_mm)} Rolle${p.efficiency ? `, ${Math.round(p.efficiency * 100)} % genutzt` : ''}</span><br>${fit}
      <div class="buttons" style="margin:6px 0 0"><button type="button" class="btn primary" data-roll="${esc(p.paper)}">Rollendruck starten</button></div></div>`;
  }).join('') : '<p class="muted small">Keine Rollendrucke offen.</p>';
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
    const v = await api('/api/admin/events', { name: $('newName').value });
    $('newName').value = '';
    location.hash = v.job.id;
  } catch (e) { toast(e.message); }
};

// ------------------------------------------------------------ open event
async function openJob(id) {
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
  $('jobInfo').textContent = `${v.job.photos.length} Fotos · ${pool} Rollendrucke im Pool · ${sheets} Einzelblätter · geändert ${date(v.job.updated_at)}`;
  if (!v.job.sheets.some((s) => s.id === curSheet)) curSheet = v.job.sheets[0]?.id || null;
  renderDefaults(); renderTray(); renderSubmit(); renderRollItems(); renderSheets(); renderReleases();
  renderPool(v.pool_all, v.stock);
  renderStock($('stockPanel'), v.stock, () => openJob(jobId));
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
  for (const b of $('kindSeg').children) b.classList.toggle('on', b.dataset.kind === kind);
  fill($('dSize'), [...V.sizes.map((s) => [`${s[0]}x${s[1]}`, `${cm(s[0])} × ${cm(s[1])} cm`]), ['custom', 'eigene Grösse …']]);
  fill($('dPaper'), V.papers.filter((p) => kind === 'sheet' || p.roll)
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
$('kindSeg').onclick = (ev) => { const b = ev.target.closest('[data-kind]'); if (b) { kind = b.dataset.kind; renderDefaults(); } };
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
      toast(kind === 'roll' ? 'In den Rollen-Pool gelegt' : 'Auf ein Einzelblatt gelegt');
    }
    loadList();
  } catch (e) { toast(e.message); }
};

// ------------------------------------------------------------ guest submissions
function renderSubmit() {
  const s = V.job.submit;
  const link = s.code ? `${location.origin}/e/${s.code}` : '';
  const sizes = (s.sizes || V.shop_sizes).map((x) => `${x[0]}x${x[1]}`).join(', ');
  const papers = new Set(s.papers || V.papers.map((p) => p.id));
  const subs = V.job.submissions;
  const open = (sub) => V.job.photos.filter((p) => p.submission === sub.id && !p.placed).length;
  $('submit').innerHTML = `
    <p class="muted small">Gäste laden ihre Fotos mit dem Code vom eigenen Handy hoch und gestalten sie wie im Shop
      (Papier, Grösse, Ausschnitt, Rand, Anzahl). Angeboten wird nur, was an Lager ist. Im Eingang ordnet ihr jeden Druck
      der Rolle oder einem Blattformat zu.</p>
    <label class="check"><input type="checkbox" id="subOpen" ${s.open ? 'checked' : ''}> Einreichen offen</label>
    ${s.code ? `<p>Code <span class="code">${esc(s.code)}</span> · <a href="${esc(link)}" target="_blank">${esc(link)}</a>
      <button type="button" class="link" id="subCopy">Link kopieren</button> · <button type="button" class="link" id="subNewCode">neuer Code</button></p>` : ''}
    <div class="defaults">
      <div class="field">Vorschlag, wenn beides geht <span class="seg" id="subKind"><button type="button" data-k="roll" class="${s.kind === 'roll' ? 'on' : ''}">Rolle</button><button type="button" data-k="sheet" class="${s.kind === 'sheet' ? 'on' : ''}">Einzelblatt</button></span></div>
      <label class="field" style="flex:1">Grössen (mm, kurz×lang) <input id="subSizes" value="${esc(sizes)}"></label>
    </div>
    <div class="buttons">${V.papers.map((p) => `<label class="check"><input type="checkbox" data-subpaper="${esc(p.id)}" ${papers.has(p.id) ? 'checked' : ''}> ${esc(p.name)}</label>`).join('')}
      <button type="button" class="btn" id="subSave">Einstellungen speichern</button></div>
    ${subs.length ? `<table class="data"><thead><tr><th>Von</th><th>Fotos</th><th>Eingereicht</th><th>Notiz</th><th></th></tr></thead><tbody>
      ${subs.map((sub) => `<tr><td><strong>${esc(sub.name)}</strong></td><td>${sub.photos.length}${open(sub) ? ` <span class="tag warn">${open(sub)} offen</span>` : ''}</td>
        <td>${date(sub.at)}</td><td>${esc(sub.note)}</td>
        <td>${open(sub) ? `<button type="button" class="link" data-subplan="${esc(sub.id)}">wie vorgeschlagen zuordnen</button> · ` : ''}<button type="button" class="link" data-subdel="${esc(sub.id)}">löschen</button></td></tr>`).join('')}
      </tbody></table>
      ` : '<p class="muted small">Noch keine Einreichungen.</p>'}
    ${renderInbox()}`;
}

function renderInbox() {
  const list = V.inbox || [];
  if (!list.length) return V.job.submissions.length ? '<p class="muted small">Eingang leer: alle eingereichten Drucke sind zugeordnet.</p>' : '';
  const what = (r) => `${cm(r.w)} × ${cm(r.h)} cm${r.border_mm ? ` · ${cm(r.border_mm)} cm Rand` : ''}${r.fit === 'fit' ? ' · ganzes Bild' : ''}`;
  return `<h3>Eingang: ${list.length} Druck(e) zuordnen</h3>
    <table class="data inbox"><thead><tr><th></th><th>Von</th><th>Druck</th><th>Papier</th><th>Anz.</th><th>Qualität</th><th>Wohin</th><th></th></tr></thead><tbody>
    ${list.map((x) => `<tr data-inbox="${esc(x.photo)}">
      <td><img src="${thumb(x.photo)}" alt="" style="width:48px;height:48px;object-fit:cover;border-radius:4px"></td>
      <td><strong>${esc(x.who)}</strong><br><span class="muted small">${esc(x.name)}</span></td>
      <td>${what(x.request)}</td><td>${esc(x.paper_name)}</td><td>${x.request.copies}×</td>
      <td class="${x.dpi < V.warn_dpi ? 'warn' : ''}">${x.dpi} dpi</td>
      <td>${x.targets.length ? `<select data-target>${x.targets.map((t) => `<option value="${esc(t.id)}" ${t.id === x.default ? 'selected' : ''}>${esc(t.label)}</option>`).join('')}</select>`
        : '<span class="warn small">nicht an Lager</span>'}</td>
      <td>${x.targets.length ? '<button type="button" class="link" data-assign>zuordnen</button>' : ''}</td></tr>`).join('')}
    </tbody></table>
    <div class="buttons"><button type="button" class="btn primary" id="assignAll">Alle zuordnen</button>
      <span class="muted small">Papiere ohne Rolle bekommen automatisch das kleinste passende Blatt an Lager.</span></div>`;
}
$('submit').onclick = async (ev) => {
  const t = ev.target;
  const post = (path, body) => req('POST', `/api/admin/events/${jobId}${path}`, body);
  try {
    if (t.id === 'subOpen') setView(await post('/submit', { open: t.checked }));
    else if (t.id === 'subNewCode') { if (confirm('Neuer Code? Der alte gilt dann nicht mehr.')) setView(await post('/submit', { new_code: true })); }
    else if (t.id === 'subCopy') { await navigator.clipboard.writeText(`${location.origin}/e/${V.job.submit.code}`); toast('Link kopiert'); }
    else if (t.closest('#subKind [data-k]')) setView(await post('/submit', { kind: t.closest('[data-k]').dataset.k }));
    else if (t.id === 'subSave') {
      const sizes = $('subSizes').value.split(',').map((x) => x.trim().toLowerCase().split(/[x×*]/).map(Number)).filter((x) => x.length === 2 && x.every((n) => n > 0));
      const papers = [...$('submit').querySelectorAll('[data-subpaper]')].filter((c) => c.checked).map((c) => c.dataset.subpaper);
      setView(await post('/submit', { sizes, papers }));
      toast('Gespeichert');
    } else if (t.dataset.subplan) {
      const d = await post(`/submissions/${t.dataset.subplan}/plan`, {});
      setView(d); warnAll(d.warnings); if (!d.warnings?.length) toast('Wie vorgeschlagen zugeordnet');
      loadList();
    } else if (t.dataset.assign !== undefined || t.id === 'assignAll') {
      const rows = t.id === 'assignAll' ? [...$('submit').querySelectorAll('tr[data-inbox]')] : [t.closest('tr')];
      const choices = {};
      for (const row of rows) {
        const sel = row.querySelector('[data-target]');
        if (sel) choices[row.dataset.inbox] = sel.value;
      }
      if (!Object.keys(choices).length) return toast('Nichts an Lager zum Zuordnen');
      const d = await post('/assign', { choices });
      setView(d); warnAll(d.warnings); if (!d.warnings?.length) toast('Zugeordnet');
      loadList();
    } else if (t.dataset.subdel) {
      if (confirm('Diese Einreichung mit allen Fotos löschen?')) setView(await req('DELETE', `/api/admin/events/${jobId}/submissions/${t.dataset.subdel}`));
    }
  } catch (e) { toast(e.message); }
};

// ------------------------------------------------------------ roll prints of this event
function renderRollItems() {
  const rows = V.pool;
  if (!rows.length) { $('rollItems').innerHTML = '<p class="muted small">Keine.</p>'; return; }
  $('rollItems').innerHTML = `<table class="data"><thead><tr><th></th><th>Foto</th><th>Grösse (mm)</th><th>Papier</th><th>Anzahl</th><th>Bild</th><th>randlos</th><th>Status</th><th></th></tr></thead><tbody>
    ${rows.map((p) => {
      const ph = photoOf(p.photo) || {};
      const fixed = p.state !== 'pool';
      const dis = fixed ? 'disabled' : '';
      return `<tr data-item="${esc(p.id)}"><td><img src="${thumb(p.photo)}" alt=""></td><td>${esc(ph.name || p.photo)}</td>
        <td><input type="number" data-k="w" value="${p.w}" ${dis}> × <input type="number" data-k="h" value="${p.h}" ${dis}></td>
        <td><select data-k="paper" ${dis}>${V.papers.map((x) => `<option value="${esc(x.id)}" ${x.id === p.paper ? 'selected' : ''}>${esc(x.name)}</option>`).join('')}</select></td>
        <td><input type="number" data-k="copies" min="1" max="100" value="${p.copies}" ${dis}></td>
        <td><select data-k="fit" ${dis}><option value="fill" ${p.fit === 'fill' ? 'selected' : ''}>füllend</option><option value="fit" ${p.fit === 'fit' ? 'selected' : ''}>ganz</option></select></td>
        <td><input type="checkbox" data-k="borderless" ${p.borderless ? 'checked' : ''} ${dis}></td>
        <td><span class="tag ${esc(p.state)}">${STATE[p.state] || esc(p.state)}</span></td>
        <td>${fixed ? '' : `<button type="button" class="link" data-tosheet>auf Einzelblatt</button> · <button type="button" class="link" data-del>entfernen</button>`}</td></tr>`;
    }).join('')}</tbody></table>`;
}
async function savePool(removeId) {
  const pool = [...$('rollItems').querySelectorAll('tr[data-item]')].filter((tr) => tr.dataset.item !== removeId).map((tr) => {
    const g = (k) => tr.querySelector(`[data-k="${k}"]`);
    return { id: tr.dataset.item, w: g('w').value, h: g('h').value, paper: g('paper').value, copies: g('copies').value,
      fit: g('fit').value, borderless: g('borderless').checked };
  });
  try { setView(await req('PUT', `/api/admin/events/${jobId}`, { pool, layout_rev: V.job.layout_rev })); loadList(); }
  catch (e) { toast(e.message); renderRollItems(); }
}
$('rollItems').onchange = (ev) => { if (ev.target.closest('[data-k]')) savePool(); };
$('rollItems').onclick = async (ev) => {
  const tr = ev.target.closest('tr[data-item]');
  if (!tr) return;
  if (ev.target.closest('[data-del]')) savePool(tr.dataset.item);
  if (ev.target.closest('[data-tosheet]')) {
    try {
      setView(await req('POST', `/api/admin/events/${jobId}/move`, { item: tr.dataset.item, kind: 'sheet', format: $('dFormat').value || undefined }));
      toast('Auf ein Einzelblatt verschoben');
    } catch (e) { toast(e.message); }
  }
};

// ------------------------------------------------------------ single sheets
function sheetCheck(sid) { return V.check.find((c) => c.id === sid); }
function releaseOf(sid) { return V.releases.find((r) => r.kind === 'sheet' && r.sheet_id === sid); }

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
    $('sheetEditor').innerHTML = '<p class="muted small">Keine Einzelblätter. Oben «Einzelblatt» wählen und Fotos hochladen oder anklicken.</p>';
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
      <label class="field">Blatt <select id="sFormat" ${locked ? 'disabled' : ''}>${V.sheet_formats.map((f) => `<option value="${esc(f.id)}" ${m.format === f.id ? 'selected' : ''}>${esc(f.name)}</option>`).join('')}<option value="custom" ${m.format === 'custom' ? 'selected' : ''}>eigene Grösse</option></select></label>
      ${m.format === 'custom' ? `<span><input id="sW" type="number" value="${m.width_mm}" style="width:70px" ${locked ? 'disabled' : ''}> × <input id="sH" type="number" value="${m.height_mm}" style="width:70px" ${locked ? 'disabled' : ''}> mm</span>` : ''}
      <label class="field">Papier <select id="sPaper" ${locked ? 'disabled' : ''}>${V.papers.map((p) => `<option value="${esc(p.id)}" ${m.paper === p.id ? 'selected' : ''}>${esc(p.name)}</option>`).join('')}</select></label>
      <label class="check"><input type="checkbox" id="sBorderless" ${m.borderless ? 'checked' : ''} ${locked || !V.sheet_borderless ? 'disabled' : ''}> randlos</label>
      ${it ? `<div class="panel" style="padding:10px"><strong class="small">${esc(ph?.name || '')}</strong>
        <div class="small">${it.w}×${it.h} mm${it.rot ? ', gedreht' : ''}</div>
        <span><input id="iW" type="number" value="${it.w}" style="width:64px" ${locked ? 'disabled' : ''}> × <input id="iH" type="number" value="${it.h}" style="width:64px" ${locked ? 'disabled' : ''}></span>
        <select id="iFit" ${locked ? 'disabled' : ''}><option value="fill" ${it.fit === 'fill' ? 'selected' : ''}>füllend</option><option value="fit" ${it.fit === 'fit' ? 'selected' : ''}>ganz</option></select>
        ${locked ? '' : `<div class="buttons"><button type="button" class="btn" id="iRot">Drehen</button><button type="button" class="btn" id="iPool">in den Rollen-Pool</button><button type="button" class="btn" id="iDel">Entfernen</button></div>`}</div>` : ''}
      <div class="msgs">${c.errors.map((e) => `<p class="q-bad">${esc(e)}</p>`).join('')}${c.warnings.map((w) => `<p class="q-ok">${esc(w)}</p>`).join('')}</div>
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
    const img = `<image href="${thumb(it.photo)}" width="${it.w}" height="${it.h}" preserveAspectRatio="${it.fit === 'fit' ? 'xMidYMid meet' : 'xMidYMid slice'}"/>`;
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
    const base = V.job.sheets.find((x) => x.id === curSheet)?.medium || { kind: 'sheet', format: $('dFormat').value, paper: $('dPaper').value, borderless: false };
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
    $('iRot').onclick = () => { it.rot = !it.rot; saveSheets(true); };
    $('iDel').onclick = () => { s.items = s.items.filter((x) => x !== it); selected = null; saveSheets(true); };
    $('iPool').onclick = async () => {
      try { setView(await req('POST', `/api/admin/events/${jobId}/move`, { item: it.id, kind: 'roll', paper: s.medium.paper })); selected = null; loadList(); toast('In den Rollen-Pool gelegt'); }
      catch (e) { toast(e.message); }
    };
  }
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
  if (!V || !selected || ev.target.matches('input, select, textarea')) return;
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
      ${r.kind === 'roll' && ['fehler', 'abgebrochen', 'unklar'].includes(r.status) ? `<button type="button" class="link" data-back="${esc(r.id)}">zurück in den Pool</button>` : ''}</div>`).join('')
    : '<p class="muted small">Noch nichts freigegeben.</p>';
}
$('releases').onclick = async (ev) => {
  const b = ev.target.closest('[data-back]');
  if (!b) return;
  if (!confirm('Die Drucke dieses Rollendrucks wieder in den Pool legen? Vorher an der Druckstation prüfen, dass nichts davon gedruckt wurde.')) return;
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
  if (!jobId || document.activeElement?.matches('input, select, textarea')) return;
  req('GET', `/api/admin/events/${encodeURIComponent(jobId)}`).then(setView).catch(() => {});
}, 20000);
