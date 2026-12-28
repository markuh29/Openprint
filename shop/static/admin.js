// Admin: orders, print side, papers, pickup dates (the tabs of /admin, see admin-nav.js).
const PRINT_STATUS = { queued: 'wartet', station: 'wartet an der Druckstation (Einzelblatt)', batched: 'im Batch', printed: 'gedruckt', held: 'zurückgestellt' };

let allOrders = [], queueCounts = {}, nextRun = null, loadedName = '';

const isPrinted = (o) => o.lines.every((l) => ['printed', 'ready', 'picked_up'].includes(l.state));
const stage = (o) => (o.status === 'paid' ? (isPrinted(o) ? 'pack' : 'todo') : o.status);

function showTiles() {
  const n = (s) => allOrders.filter((o) => stage(o) === s).length;
  const tiles = [
    ['zu drucken', n('todo'), 'todo'], ['schneiden, verpacken', n('pack'), 'pack'], ['abholbereit', n('ready'), 'ready'],
    ['wartende Drucke', queueCounts.waiting ?? '–', '#druck'],
    ['nächster Drucklauf', nextRun ? new Date(nextRun).toLocaleDateString('de-CH', { weekday: 'short', day: 'numeric', month: 'numeric' }) : '–', '#druck'],
    ['eingelegt', esc(loadedName || '–'), '#papier'],
  ];
  $('tiles').innerHTML = tiles.map(([label, value, to]) => (to.startsWith('#')
    ? `<a href="${to}"><strong>${value}</strong><span>${label}</span></a>`
    : `<button type="button" data-stage="${to}"><strong>${value}</strong><span>${label}</span></button>`)).join('');
}
$('tiles').onclick = (e) => {
  const b = e.target.closest('[data-stage]');
  if (b) { $('orderFilter').value = b.dataset.stage; showOrders(); }
};
$('orderSearch').oninput = $('orderFilter').onchange = () => showOrders();

async function loadOrders() {
  allOrders = await api('/api/admin/orders');
  showOrders();
}

function showOrders() {
  showTiles();
  const q = $('orderSearch').value.trim().toLowerCase(), f = $('orderFilter').value;
  const orders = allOrders.filter((o) => (!f || stage(o) === f)
    && (!q || `${o.order_no} ${o.name} ${o.email}`.toLowerCase().includes(q)));
  $('orders').innerHTML = orders.map((o) => {
    const printed = isPrinted(o);
    const count = o.lines.reduce((s, l) => s + l.copies, 0);
    let status = esc(o.status_text), action = '';
    if (o.status === 'paid' && printed) {
      status = '<span class="ok-tag">alles gedruckt</span><br><span class="muted">schneiden, verpacken</span>';
      action = `<button type="button" class="link" data-to="ready" data-no="${o.order_no}">abholbereit melden</button>`;
    } else if (o.status === 'paid') {
      status = `${status}<br><span class="muted">${o.lines.filter((l) => ['printed'].includes(l.state)).length} von ${o.lines.length} Positionen gedruckt</span>`;
      const other = forcedOther.filter((w) => w.order_id === o.order_no).map((w) => w.paper_id);
      action = orderRequests.includes(o.order_no)
        ? `<span class="ok-tag small">wird sofort gedruckt</span>${other.length ? `<br><span class="warn small">Papier wechseln: ${other.map(esc).join(', ')}</span>` : ''}
           <br><button type="button" class="link" data-unforce="${o.order_no}">zurückziehen</button>`
        : `<button type="button" class="link" data-force="${o.order_no}">sofort drucken</button>`;
    } else if (o.status === 'ready') {
      action = `<button type="button" class="link" data-to="picked_up" data-no="${o.order_no}">abgeholt</button>`;
    }
    return `<tr>
      <td><a href="/#/bestellung/${o.order_no}/${o.token}" target="_blank">${esc(o.order_no)}</a></td>
      <td>${pickupCell(o)}
        <br><span class="muted small">bestellt ${date(o.created_at)}</span></td>
      <td>${esc(o.name)}${o.role ? ` <span class="role role-${o.role}">${o.role === 'admin' ? 'Admin' : 'Community'}</span>` : ''}<br><span class="muted">${esc(o.email)}${o.phone ? `<br>${esc(o.phone)}` : ''}</span></td>
      <td><div class="mini-thumbs">${o.lines.map((l) => `<img src="${l.thumb}" title="${l.copies} × ${sizeText(l)} · ${esc(l.state_text)}" alt="">`).join('')}</div>
        <span class="muted">${count} Stück</span></td>
      <td>${money(o.total_cents)}${o.discount_cents ? `<br><span class="muted small">Vorteil ${money(o.discount_cents)}</span>` : ''}</td>
      <td>${status}</td>
      <td>${action}</td>
    </tr>`;
  }).join('') || `<tr><td colspan="7" class="muted">${allOrders.length ? 'Keine passende Bestellung' : 'Keine offenen Bestellungen'}</td></tr>`;
  for (const b of $('orders').querySelectorAll('[data-force]')) {
    b.onclick = () => {
      if (!confirm(`Bestellung ${b.dataset.force} sofort drucken, auch wenn der Bogen schlecht ausgenutzt ist?`)) return;
      printSide(`/api/admin/orders/${b.dataset.force}/print-now`, {});
    };
  }
  for (const b of $('orders').querySelectorAll('[data-unforce]')) {
    b.onclick = async () => {
      await fetch(`/api/admin/orders/${b.dataset.unforce}/print-now`, { method: 'DELETE' });
      await loadQueue(); loadOrders();
    };
  }
  for (const sel of $('orders').querySelectorAll('.pickup-sel')) {
    sel.onchange = async () => {
      const [d, w] = sel.value.split('|');
      try {
        await api(`/api/admin/orders/${sel.dataset.no}/pickup`, { pickup: d ? { date: d, window: w } : null });
        toast(`Termin von ${sel.dataset.no} geändert. Kunde informieren!`);
      } catch (err) { alert(err.message); }
      loadOrders(); loadPickup();
    };
  }
  for (const b of $('orders').querySelectorAll('[data-to]')) {
    b.onclick = async () => {
      const text = b.dataset.to === 'ready' ? 'als abholbereit melden?' : 'als abgeholt markieren? Sie wandert dann zu «Abgeschlossen».';
      if (!confirm(`Bestellung ${b.dataset.no} ${text}`)) return;
      try {
        await api(`/api/admin/orders/${b.dataset.no}/status`, { status: b.dataset.to });
        if (b.dataset.to === 'picked_up') toast(`Bestellung ${b.dataset.no} ist jetzt unter «Abgeschlossen».`);
        loadOrders(); loadQueue();
      }
      catch (err) { alert(err.message); }
    };
  }
}

let orderRequests = [], forcedOther = [];

async function loadQueue() {
  const q = await api('/api/queue');
  orderRequests = q.order_requests || [];
  forcedOther = q.forced_other_paper || [];
  if (!$('loadedSel').options.length) {
    $('loadedSel').innerHTML = q.papers.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join('');
  }
  $('loadedSel').value = q.loaded_paper;
  loadedName = $('loadedSel').selectedOptions[0]?.textContent || q.loaded_paper;
  queueCounts = { waiting: q.inbox.length + q.items.filter((i) => i.status === 'queued' || i.status === 'station').length };
  showTiles();
  $('runBtn').hidden = q.backend !== 'dryrun';
  $('printerName').textContent = q.printer ? `· ${q.printer.name}${q.backend === 'dryrun' ? ' (Testmodus)' : ''}` : '';
  const req = q.print_request;
  $('requestBox').hidden = !req;
  if (req) {
    $('requestBox').innerHTML = `<strong>Druck angefordert</strong>${req.requested_at ? ` am ${date(req.requested_at)}` : ''}: Der Drucker-PC druckt beim nächsten Lauf.
      <button type="button" class="link" id="cancelRequest">zurückziehen</button>`;
    $('cancelRequest').onclick = async () => { await fetch('/api/print-request', { method: 'DELETE' }); loadQueue(); };
  }
  const inbox = q.inbox.map((n) => `<tr><td>${esc(n.replace('.json', ''))}</td><td colspan="4" class="muted">in der Inbox</td><td>Inbox</td></tr>`);
  const shown = q.items.filter((i) => i.status !== 'printed' || $('showPrinted').checked);
  const rows = shown.map((i) => `<tr title="${esc(i.note || '')}">
    <td>${esc(i.item_id)}</td><td>${cm(i.width_mm)} × ${cm(i.height_mm)}</td>
    <td>${i.border_mm ? cm(i.border_mm) : '–'}</td><td>${esc(i.paper_id)}</td>
    <td>${Math.round(i.source_dpi || 0)}${i.quality && !i.quality.optimal ? ` <span class="q-ok small" title="${esc(i.quality.note)}">${esc(i.quality.word)}</span>` : ''}</td><td>${PRINT_STATUS[i.status] || esc(i.status)}</td></tr>`);
  const rejected = q.rejected.map((n) => `<tr><td colspan="6" class="warn">Abgelehnt: ${esc(n.replace('.reason.txt', ''))}</td></tr>`);
  $('queueBody').innerHTML = rejected.concat(inbox, rows).join('') || '<tr><td colspan="6" class="muted">Keine offenen Drucke</td></tr>';
}

async function printSide(path, body) {
  const buttons = document.querySelectorAll('.buttons button');
  buttons.forEach((b) => (b.disabled = true));
  location.hash = '#druck';                       // the result shows there
  $('resultPanel').hidden = $('result').hidden = false;
  $('decision').className = 'decision';
  $('decision').textContent = 'Arbeite … (Bilder werden zugeschnitten und ins Papierprofil umgerechnet)';
  $('stats').innerHTML = $('rejected').innerHTML = $('sorting').innerHTML = '';
  try {
    show(await api(path, body));
  } catch (err) {
    $('decision').className = 'decision wait';
    $('decision').textContent = `Fehler: ${err.message}`;
  } finally {
    buttons.forEach((b) => (b.disabled = false));
    loadQueue();
    loadOrders();
    loadBatches();
    loadDateFiles();
  }
}

let lastPlan = null;

const runDay = (iso) => new Date(iso).toLocaleDateString('de-CH', { weekday: 'short', day: 'numeric', month: 'numeric', year: 'numeric' });
const metres = (mm) => `${(mm / 1000).toLocaleString('de-CH', { maximumFractionDigits: 2 })} m`;

// Clickable print fields over a sheet picture (positions in % of the page).
// Every print is reprinted at most once (a failed reprint can be reprinted from its own batch).
function reprintBlock(p) {
  if (p.reprinted.length) return `schon nachgedruckt (${p.reprinted.join(', ')}); misslingt auch der, im Batch des Nachdrucks wählen`;
  if (p.requested) return 'Nachdruck schon angefordert';
  return '';
}

function pickFields(layout, prints, attr = 'data-id', text = false) {
  if (!layout) return '';
  const info = Object.fromEntries(prints.map((p) => [p.id, p]));
  return layout.items.filter((it) => info[it.id]).map((it) => {
    const p = info[it.id];
    const done = reprintBlock(p);
    const tip = `${p.id} ${p.label || ''} · ${p.w / 10}×${p.h / 10} cm · ${done || 'anklicken für Nachdruck'}`;
    return `<button type="button" class="pick${done ? ' done' : ''}" ${attr}="${esc(it.id)}" title="${esc(tip)}"
      ${done ? 'aria-disabled="true"' : ''}
      style="left:${it.x / layout.page_w * 100}%;top:${it.y / layout.page_h * 100}%;width:${it.w / layout.page_w * 100}%;height:${it.h / layout.page_h * 100}%">${
      text ? `<span class="pick-text">${esc(p.id)}<br>${esc(p.label || '')}</span>` : ''}</button>`;
  }).join('');
}

function batchCard({ title, sub, status, url, pdf, note, actions, picks }) {
  const img = url ? `<img src="${esc(url)}?t=${Date.now()}" alt="${esc(title)}" loading="lazy">` : '';
  return `<figure class="batch-card${status ? ' st-' + status : ''}">
      ${!url ? '<div class="batch-img empty">kein Bild mehr</div>'
        : picks ? `<div class="batch-img"><div class="pick-sheet">${img}${picks}</div></div>`
        : `<a href="${esc(url)}" target="_blank" rel="noopener" class="batch-img">${img}</a>`}
      <figcaption><strong>${esc(title)}</strong><span>${sub}</span>${note ? `<span class="muted">${note}</span>` : ''}
        ${picks ? `<a href="${esc(url)}" target="_blank" rel="noopener">Bild öffnen</a>` : ''}
        ${pdf ? `<a href="${esc(pdf)}" target="_blank" rel="noopener">PDF öffnen</a>` : ''}${actions || ''}</figcaption>
    </figure>`;
}

function showPlanned(p) {
  const runs = (p && p.forecast) || [];
  $('plannedBatches').innerHTML = runs.map((f, i) => f.count ? batchCard({
    title: runDay(f.at) + (i ? '' : ' · dieser Lauf'),
    sub: `${f.count} Drucke · ${Math.round(f.efficiency * 100)} % · ${metres(f.length_mm || 0)}`,
    url: f.preview_url, pdf: f.pdf_url,
    note: f.left_over ? `+ ${f.left_over} im zweiten Batch` : '',
  }) : batchCard({ title: runDay(f.at), sub: 'nichts geplant: Düsenpflege-Farbstreifen' })).join('')
    || '<p class="muted small">Nichts geplant.</p>';
}

let madeBatches = [];

async function loadBatches() {
  const list = await api('/api/admin/batches');
  madeBatches = list;
  $('madeBatches').innerHTML = list.map((b) => batchCard({
    title: `${date(b.created_at)} · ${b.status_text}`,
    status: b.status,
    sub: b.items ? `${b.items} Drucke · ${Math.round((b.efficiency || 0) * 100)} % · ${metres(b.length_mm)} · ${esc(b.paper)}`
                 : `Düsenpflege · ${metres(b.length_mm)} · ${esc(b.paper)}`,
    note: esc([b.orders.length ? 'Bestellungen ' + b.orders.join(', ') : '', b.reason || '', b.error || ''].filter(Boolean).join(' · ')),
    url: b.preview_url, pdf: b.pdf_url,
    picks: b.status === 'sent' && b.layout && b.preview_url
      ? pickFields(b.layout, b.prints, `data-batch="${esc(b.batch_id)}" data-print`) : '',
    actions: b.status === 'sent' && b.layout && b.prints.length
      ? `<button type="button" class="link" data-reprint="${esc(b.batch_id)}">Nachdruck…</button>`
        + (b.prints.some((p) => p.reprinted.length || p.requested) ? ` <span class="muted">(${b.prints.filter((p) => p.reprinted.length || p.requested).length} nachgedruckt)</span>` : '')
      : '',
  })).join('') || '<p class="muted small">Noch keine Batches.</p>';
  $('madeBatches').querySelectorAll('[data-reprint]').forEach((btn) => {
    btn.onclick = () => openReprint(madeBatches.find((b) => b.batch_id === btn.dataset.reprint));
  });
  $('madeBatches').querySelectorAll('.pick[data-print]').forEach((el) => {   // a click in the sheet: reprint this one
    el.onclick = () => {
      const b = madeBatches.find((x) => x.batch_id === el.dataset.batch);
      const block = reprintBlock(b.prints.find((p) => p.id === el.dataset.print));
      if (block) toast(`${el.dataset.print}: ${block}`);
      else openReprint(b, [el.dataset.print]);
    };
  });
}

// ---------- reprint after a misprint: pick the prints in the batch picture ----------
function openReprint(b, preselect = []) {
  const dlg = $('reprintDialog');
  const chosen = new Set(preselect.filter((id) => !reprintBlock(b.prints.find((p) => p.id === id) || { reprinted: [] })));
  const lay = b.layout;
  const info = Object.fromEntries(b.prints.map((p) => [p.id, p]));
  $('reprintTitle').textContent = `Nachdruck aus dem Batch vom ${date(b.created_at)}`;
  // the sheet picture; once the cleanup has deleted it, the fields are drawn as a plan of the sheet
  $('reprintSheet').innerHTML = b.preview_url
    ? `<div class="pick-sheet"><img src="${esc(b.preview_url)}" alt="Bogen">${pickFields(lay, b.prints)}</div>`
    : `<div class="pick-sheet plan" style="aspect-ratio:${lay.page_w}/${lay.page_h}">${pickFields(lay, b.prints, 'data-id', true)}</div>`;
  const sync = () => {
    $('reprintSheet').querySelectorAll('.pick').forEach((el) => el.classList.toggle('on', chosen.has(el.dataset.id)));
    $('reprintChosen').innerHTML = chosen.size
      ? [...chosen].map((id) => { const p = info[id]; return `<li><strong>${esc(id)}</strong> ${esc(p.label || '')} · ${p.w / 10}×${p.h / 10} cm</li>`; }).join('')
      : '<li class="muted">Noch nichts gewählt: fehlgedruckte Bilder im Bogen anklicken.</li>';
    $('reprintGo').disabled = !chosen.size;
    $('reprintGo').textContent = chosen.size ? `${chosen.size} ${chosen.size === 1 ? 'Druck' : 'Drucke'} nachdrucken` : 'Drucke auswählen';
  };
  const toggle = (id) => {
    const block = reprintBlock(info[id]);
    if (block) {                                     // already reprinted: cannot be chosen again
      $('reprintMsg').className = 'small warn';
      $('reprintMsg').textContent = `${id}: ${block}`;
      $('reprintMsg').hidden = false;
      return;
    }
    $('reprintMsg').hidden = true;
    chosen.has(id) ? chosen.delete(id) : chosen.add(id);
    sync();
  };
  $('reprintSheet').querySelectorAll('.pick').forEach((el) => { el.onclick = () => toggle(el.dataset.id); });
  $('reprintReason').value = '';
  $('reprintNow').checked = false;
  $('reprintMsg').hidden = true;
  sync();
  $('reprintGo').onclick = async () => {
    $('reprintGo').disabled = true;
    try {
      const r = await api('/api/admin/reprint', { item_ids: [...chosen], reason: $('reprintReason').value, now: $('reprintNow').checked });
      $('reprintMsg').className = 'small q-good';
      $('reprintMsg').textContent = r.message;
      $('reprintMsg').hidden = false;
      loadBatches(); loadQueue(); loadOrders(); loadDateFiles();
      setTimeout(() => dlg.close(), 1800);
    } catch (err) {
      $('reprintMsg').className = 'small warn';
      $('reprintMsg').textContent = err.message;
      $('reprintMsg').hidden = false;
      $('reprintGo').disabled = false;
    }
  };
  dlg.showModal();
}
$('reprintCancel').onclick = () => $('reprintDialog').close();

function show(r) {
  const p = r.plan;
  lastPlan = p || null;
  if (p) {
    $('stats').innerHTML = [
      ['Drucke', p.items.length],
      ['Rollenlänge', `${(p.length_mm / 1000).toLocaleString('de-CH', { maximumFractionDigits: 2 })} m`],
      ['Ausnutzung', `${Math.round(p.efficiency * 100)} %`],
      ['Aufgehoben', p.deferred || 0],
    ].map(([k, v]) => `<div><span>${k}</span><strong>${v}</strong></div>`).join('');
    $('decision').className = 'decision wait';
    $('decision').textContent = `Nächster Drucklauf ${date(p.run_at)}: ${p.reason}`;
    showPlanned(p);
    if ((p.forecast || []).length > 1) {
      $('decision').insertAdjacentHTML('beforeend', `<table class="forecast"><thead><tr><th>Drucklauf</th><th>Drucke</th><th>Ausnutzung</th></tr></thead><tbody>${
        p.forecast.map((f, i) => `<tr class="${i ? '' : 'now'}"><td>${new Date(f.at).toLocaleDateString('de-CH', { weekday: 'short', day: 'numeric', month: 'numeric', year: 'numeric' })}${i ? '' : ' (dieser)'}</td>
          <td title="${esc(f.items.join(', '))}">${f.count || '– (Farbstreifen)'}</td><td>${f.count ? Math.round(f.efficiency * 100) + ' %' : ''}</td></tr>`).join('')
      }</tbody></table><span class="muted small">Vorschau: Bei jedem Drucklauf wird mit den neuen Bestellungen neu verteilt.
        <a href="#batchPanel">Alle geplanten Bögen ansehen</a></span>`);
    }
  } else if (r.message) {
    $('decision').className = `decision ${r.message.includes('Batch ') ? 'go' : 'wait'}`;
    $('decision').textContent = r.message;
  } else {
    $('decision').className = 'decision wait';
    const other = (r.waiting_other_paper || []).map((w) => `${w.n} Druck(e) warten auf ${w.paper_id}`).join(', ');
    $('decision').textContent = 'Nichts in der Warteschlange für das eingelegte Papier.' + (other ? ` ${other}.` : '');
  }
  $('rejected').innerHTML = (r.paper_change || []).map((x) => `<li class="warn"><strong>Papier wechseln:</strong> ${esc(x.paper_id)} wird für die Abholung am ${shortDay(x.due)} gebraucht</li>`).join('')
    + (r.rejected || []).map((x) => `<li>Abgelehnt ${esc(x.file)}: ${esc(x.reason)}</li>`).join('');
  $('sorting').innerHTML = (r.sorting || []).map((s) => `<div>
      <strong>${esc(s.order_id)}</strong>: ${s.items.map(esc).join(', ')}
      ${s.complete ? '<span class="ok-tag">· danach komplett</span>' : `<span class="muted">· fehlt noch: ${s.missing.map(esc).join(', ')}</span>`}
    </div>`).join('') || '<span class="muted">–</span>';
  if (r.preview_url) {
    $('sheet').src = `${r.preview_url}?t=${Date.now()}`;
    $('sheetWrap').hidden = false;
    $('pdfLink').href = r.pdf_url;
    $('pdfLink').hidden = false;
  } else {
    $('sheetWrap').hidden = true;
    $('pdfLink').hidden = true;
  }
}

// ---------- print file for one pickup date ----------
let dateFiles = { dates: [], requested: [] };

async function loadDateFiles() {
  dateFiles = await api('/api/admin/date-files');
  const sel = $('dateSel');
  const keep = sel.value;
  sel.innerHTML = dateFiles.dates.map((d) => `<option value="${d.due}">${shortDay(d.due)} · ${d.loaded} Drucke`
    + `${d.other ? ` (+ ${d.other} auf anderem Papier)` : ''}${d.requested ? ' · angefordert' : ''}</option>`).join('')
    || '<option value="">keine offenen Drucke mit Abholtermin</option>';
  if (keep && dateFiles.dates.some((d) => d.due === keep)) sel.value = keep;
  $('dateFileBtn').disabled = !dateFiles.dates.length;
}

function showDateFile(r) {
  const requested = dateFiles.requested.includes(r.due);
  const box = $('dateFileResult');
  box.hidden = false;
  box.innerHTML = `
    <div class="stats">
      <div><span>Drucke</span><strong>${r.count}</strong></div>
      <div><span>Rollenlänge</span><strong>${metres(r.length_mm)}</strong></div>
      <div><span>Ausnutzung</span><strong>${Math.round(r.efficiency * 100)} %</strong></div>
      <div><span>Termin</span><strong>${shortDay(r.due)}</strong></div>
    </div>
    ${r.too_long ? `<p class="warn small">Länger als die eingestellte Höchstlänge (${metres(r.max_length_mm)}): prüfen, ob Drucker und Rolle das schaffen.</p>` : ''}
    ${r.other ? `<p class="warn small">${r.other} weitere Drucke für diesen Termin brauchen ein anderes Papier: dafür das Papier wechseln und nochmals erstellen.</p>` : ''}
    <div class="sorting">${(r.sorting || []).map((s) => `<div><strong>${esc(s.order_id)}</strong>: ${s.items.map(esc).join(', ')}
      ${s.complete ? '<span class="ok-tag">· danach komplett</span>' : `<span class="muted">· fehlt noch: ${s.missing.map(esc).join(', ')}</span>`}</div>`).join('')}</div>
    <div class="batch-grid">${batchCard({ title: `Druckfile ${shortDay(r.due)}`, sub: `${r.count} Drucke · ${Math.round(r.efficiency * 100)} % · ${metres(r.length_mm)}`, url: r.preview_url, pdf: r.pdf_url })}</div>
    <div class="buttons">
      ${requested
        ? `<span class="request-box">Angefordert: Der Drucker-PC druckt es beim nächsten Lauf. <button type="button" class="link" id="dateCancel">zurückziehen</button></span>`
        : '<button type="button" class="btn primary" id="datePrint">Diesen Druckfile drucken</button>'}
    </div>
    <p id="dateMsg" class="small" hidden></p>`;
  const msg = (text, cls) => { $('dateMsg').className = `small ${cls}`; $('dateMsg').textContent = text; $('dateMsg').hidden = false; };
  if (!requested) {
    $('datePrint').onclick = async () => {
      if (!confirm(`Alle ${r.count} Drucke für den ${shortDay(r.due)} als ein Druckfile (${metres(r.length_mm)}) drucken?`)) return;
      $('datePrint').disabled = true;
      try {
        const res = await api(`/api/admin/date-files/${r.due}/print`, {});
        await loadDateFiles();
        msg(res.message, res.message.includes('Batch ') ? 'q-good' : '');
        loadQueue(); loadOrders(); loadBatches();
      } catch (err) {
        msg(err.message, 'warn');
        $('datePrint').disabled = false;
      }
    };
  } else {
    $('dateCancel').onclick = async () => {
      await fetch(`/api/admin/date-files/${r.due}/print`, { method: 'DELETE' });
      await loadDateFiles();
      showDateFile(r);
    };
  }
}

$('dateFileBtn').onclick = async () => {
  const due = $('dateSel').value;
  if (!due) return;
  const btn = $('dateFileBtn');
  btn.disabled = true;
  $('dateFileResult').hidden = false;
  $('dateFileResult').innerHTML = '<p class="muted small">Arbeite … (alle Bilder werden zugeschnitten und ins Papierprofil umgerechnet)</p>';
  try {
    showDateFile(await api(`/api/admin/date-files/${due}/preview`, {}));
  } catch (err) {
    $('dateFileResult').innerHTML = `<p class="warn small">${esc(err.message)}</p>`;
  } finally {
    btn.disabled = false;
  }
};

// ---------- pickup days ----------
let pickup = { days: [], bookable: [], bookings: {}, lead_days: 7 };
const shortDay = (d) => new Date(d + 'T00:00').toLocaleDateString('de-CH', { weekday: 'short', day: 'numeric', month: 'numeric', year: '2-digit' });

function dayRow(d = { date: '', windows: [], note: '' }) {
  const row = document.createElement('div');
  row.className = 'day-row';
  const booked = pickup.bookings[d.date] || 0;
  const state = !d.date ? '' : !pickup.bookable.includes(d.date)
    ? '<span class="muted">nicht mehr wählbar (Vorlaufzeit)</span>' : '<span class="ok-tag">wählbar</span>';
  row.innerHTML = `<input type="date" data-k="date" value="${esc(d.date)}" aria-label="Datum">
    <input data-k="windows" value="${esc(d.windows.join(', '))}" placeholder="10:00-14:00" aria-label="Zeitfenster">
    <input data-k="note" value="${esc(d.note || '')}" placeholder="Notiz (nur intern)" aria-label="Notiz">
    <span class="small state">${state}${booked ? ` · <strong>${booked} Bestellung${booked > 1 ? 'en' : ''}</strong>` : ''}</span>
    <button type="button" class="link" aria-label="Termin entfernen">entfernen</button>`;
  row.querySelector('button').onclick = () => {
    if (booked && !confirm(`Für diesen Tag gibt es ${booked} Bestellung(en). Trotzdem entfernen?\nSie behalten ihren Termin, bis du sie in der Liste oben verschiebst.`)) return;
    row.remove();
  };
  $('pickupDays').append(row);
  return row;
}

function showPickup(p) {
  pickup = p;
  $('pickupDays').innerHTML = '';
  p.days.forEach(dayRow);
  if (!p.days.length) dayRow({ date: '', windows: ['10:00-14:00'], note: '' });
  $('leadDays').value = p.lead_days;
  $('pickupPreview').innerHTML = p.bookable.length
    ? 'Kunden sehen zurzeit: ' + p.bookable.map(shortDay).join(', ')
    : '<span class="warn">Kunden können zurzeit keinen Termin wählen. Bestellungen kommen mit «Termin folgt» herein.</span>';
}

async function loadPickup() { showPickup(await api('/api/admin/pickup')); }

$('addDay').onclick = () => {
  const rows = [...$('pickupDays').children];
  const last = rows.at(-1);
  const windows = last ? last.querySelector('[data-k=windows]').value.split(',') : ['10:00-14:00'];
  dayRow({ date: '', windows: windows.map((w) => w.trim()), note: '' }).querySelector('input').focus();
};
$('savePickup').onclick = async () => {
  const days = [...$('pickupDays').children].map((row) => Object.fromEntries(
    [...row.querySelectorAll('input')].map((i) => [i.dataset.k, i.value])))
    .filter((d) => d.date || d.note);
  const msg = $('pickupMsg');
  try {
    showPickup(await api('/api/admin/pickup', { days, lead_days: $('leadDays').value }));
    msg.className = 'small q-good'; msg.textContent = 'Gespeichert.';
    loadOrders();
  } catch (err) {
    msg.className = 'small warn'; msg.textContent = err.message;
  }
  msg.hidden = false;
};

function pickupCell(o) {
  const current = o.pickup_date ? `${o.pickup_date}|${o.pickup_window}` : '';
  if (!['paid', 'ready', 'pending'].includes(o.status)) {
    return o.pickup_date ? `${shortDay(o.pickup_date)}<br><span class="muted">${esc(o.pickup_window || '')}</span>` : '–';
  }
  const optDay = (d) => new Date(d + 'T00:00').toLocaleDateString('de-CH', { weekday: 'short', day: 'numeric', month: 'numeric' });
  const opts = pickup.days.flatMap((d) => d.windows.map((w) => [`${d.date}|${w}`, `${optDay(d.date)} ${w}`]));
  const gone = current && !opts.some(([v]) => v === current);
  if (gone) opts.unshift([current, `${optDay(o.pickup_date)} ${o.pickup_window} (gestrichen)`]);
  return `<select class="pickup-sel${gone ? ' bad' : ''}${current ? '' : ' open'}" data-no="${o.order_no}" aria-label="Abholtermin">
      <option value="">Termin folgt</option>
      ${opts.map(([v, t]) => `<option value="${esc(v)}" ${v === current ? 'selected' : ''}>${esc(t)}</option>`).join('')}
    </select>${gone ? '<br><span class="warn small">Termin gestrichen, bitte verschieben</span>' : ''}${current ? '' : '<br><span class="warn small">Termin vereinbaren</span>'}`;
}

// ---------- papers in the shop ----------
// as store.size_in_range (1 mm slack)
const inRange = ([a, b], p) => (!p.min_size || (a >= p.min_size[0] - 1 && b >= p.min_size[1] - 1))
  && (!p.max_size || (a <= p.max_size[0] + 1 && b <= p.max_size[1] + 1));
function showPapers({ papers, sizes }) {
  $('paperList').innerHTML = sizeList(sizes) + papers.map((p) => `
    <div class="paper-row" data-id="${esc(p.id)}">
      <select data-k="use" aria-label="Verwendung">
        <option value="shop" ${p.use === 'shop' ? 'selected' : ''}>im Shop bestellbar</option>
        <option value="intern" ${p.use === 'intern' ? 'selected' : ''}>nur intern (Anlässe)</option>
        <option value="off" ${p.use === 'off' ? 'selected' : ''}>nicht verwendet</option>
      </select>
      <input data-k="name" value="${esc(p.name)}" aria-label="Name">
      <textarea data-k="description" rows="2" aria-label="Beschreibung">${esc(p.description || '')}</textarea>
      <div class="size-range small"><span>Grössen im Shop</span>
        <label>von <input data-k="min_size" list="sizeList" value="${sizeInput(p.min_size)}" placeholder="egal" aria-label="${esc(p.name)}: kleinste Grösse"></label>
        <label>bis <input data-k="max_size" list="sizeList" value="${sizeInput(p.max_size)}" placeholder="egal" aria-label="${esc(p.name)}: grösste Grösse"></label>
        <span class="muted">z.&nbsp;B. 13 x 18 (cm) oder A3; leer = keine Grenze</span></div>
      <div class="paper-limit small"><span>Obergrenze überall <span class="muted">(Shop, Gäste, Anlässe, Einlesen; Regler ganz rechts = was der Drucker kann)</span></span>
        ${LimitBox.html(p.largest, p.physical, p.name)}</div>
      <p class="sale-prices small">${p.sale_cents
        ? '<span class="muted">Ergibt im Shop:</span> ' + sizes.map((s, i) => (inRange(s, p) ? `${cm(s[0])}×${cm(s[1])}&nbsp;<strong>${money(p.sale_cents[i])}</strong>` : '')).filter(Boolean).join(' · ')
        : (p.use === 'shop' ? '<span class="warn small">Keine Preise: so nicht im Shop</span>' : '<span class="muted">Ohne Preise.</span>')} <a href="#kosten">Preise ändern</a>
        ${p.roll ? '' : '<br><span class="muted">Nur Einzelblätter: Kunden sehen nur Grössen, für die ein Blatt an Lager ist. Bestellungen warten an der Druckstation, bis jemand das Blatt einlegt.</span>'}</p>
      <div class="icc-row small">
        <span>ICC-Profil: ${p.icc
          ? `<strong>${esc(p.icc.name)}</strong> <span class="muted">(${p.icc.source === 'upload' ? 'hochgeladen' : 'aus papers.toml'}, ${esc(p.icc.file)})</span>`
          : '<span class="warn small">keines, es wird sRGB gedruckt</span>'}</span>
        <label class="link">${p.icc ? 'ersetzen' : 'hochladen'}<input type="file" accept=".icc,.icm" data-icc="${esc(p.id)}" hidden></label>
        ${p.icc && p.icc.source === 'upload' ? `<button type="button" class="link" data-icc-remove="${esc(p.id)}">entfernen</button>` : ''}
      </div>
      ${mediaBox(p)}
      <span class="muted small">${esc(p.id)} · ${p.roll ? `Rolle ${p.roll_width_mm} mm` : 'nur Einzelblätter'}
        ${p.source === 'online' ? ` · online angelegt · <button type="button" class="link" data-edit-paper="${esc(p.id)}">Art, Breite, Warteschlangen ändern</button>` : ''}</span>
    </div>`).join('');
  paperData = papers;
  for (const box of $('paperList').querySelectorAll('.media-box')) bindMedia(box);
  for (const b of $('paperList').querySelectorAll('[data-edit-paper]')) b.onclick = () => editPaper(b.dataset.editPaper);
  for (const input of $('paperList').querySelectorAll('[data-icc]')) {
    input.onchange = async () => {
      const fd = new FormData();
      fd.append('file', input.files[0]);
      const msg = $('paperMsg');
      const r = await fetch(`/api/admin/papers/${input.dataset.icc}/icc`, { method: 'POST', body: fd });
      const data = await r.json();
      msg.hidden = false;
      if (!r.ok) { msg.className = 'small warn'; msg.textContent = data.error; return; }
      showPapers(data);
      msg.className = 'small q-good';
      msg.textContent = `Profil «${data.name}» gespeichert. Der Drucker-PC rechnet ab dem nächsten Lauf damit um.`;
    };
  }
  for (const b of $('paperList').querySelectorAll('[data-icc-remove]')) {
    b.onclick = async () => {
      if (!confirm('Hochgeladenes Profil entfernen? Dann gilt wieder papers.toml oder sRGB.')) return;
      const r = await fetch(`/api/admin/papers/${b.dataset.iccRemove}/icc`, { method: 'DELETE' });
      showPapers(await r.json());
    };
  }
}

async function loadPapers() {
  const data = await api('/api/admin/papers');
  mediaOptions = data.media;
  showPapers(data);
}

// ---------- paper properties (a record for the printer's set-up, see autoprint/media.py) ----------
// Saved on their own: unsaved changes in the rest of the list stay.
let mediaOptions = { ext: '', tool: '', types: [] };
const MEDIA_CHOICES = {
  black_ink: [['', '–'], ['PBK', 'Photo Black (PBK)'], ['MBK', 'Matte Black (MBK)']],
  cut: [['', '–'], ['auto', 'automatisch'], ['eject', 'erst auf Knopfdruck am Drucker'], ['user', 'von Hand (Messer aus)']],
  core: [['', '–'], ['2', '2 Zoll'], ['3', '3 Zoll']],
};
function mediaBox(p, open = false) {
  const { values: v, file, summary } = p.media;
  const num = (k, label, attrs) => `<label class="field">${label}<input data-m="${k}" type="number" ${attrs} value="${v[k] ?? ''}"></label>`;
  const sel = (k, label) => `<label class="field">${label}<select data-m="${k}">${MEDIA_CHOICES[k].map(([id, name]) =>
    `<option value="${id}" ${id === (v[k] || '') ? 'selected' : ''}>${name}</option>`).join('')}</select></label>`;
  const url = `/api/admin/papers/${encodeURIComponent(p.id)}/media-file`;
  const { ext, tool, types } = mediaOptions;
  return `<details class="media-box small" ${open ? 'open' : ''}>
    <summary>Papiereigenschaften <span class="muted">${esc(summary) || 'noch nicht erfasst'}${file ? ` · ${esc(ext)} vorhanden` : ''}</span></summary>
    <div class="media-grid">
      ${num('weight_gsm', 'Gewicht (g/m²)', 'min="20" max="2000" step="1"')}
      ${num('thickness_mm', 'Dicke (mm)', 'min="0.02" max="3" step="0.001"')}
      ${num('drying_min', 'Trocknungszeit (Minuten)', 'min="0" max="1440" step="0.5"')}
      ${sel('black_ink', 'Schwarztinte')}${sel('cut', 'Schnitt')}${p.roll ? sel('core', 'Rollenkern') : ''}
      <label class="field wide">Medientyp im Treiber<input data-m="media_type" maxlength="80" list="types-${esc(p.id)}" value="${esc(v.media_type || '')}"></label>
      <datalist id="types-${esc(p.id)}">${types.map((t) => `<option value="${esc(t)}">`).join('')}</datalist>
      <label class="field wide">Notiz<textarea data-m="note" rows="2" maxlength="500">${esc(v.note || '')}</textarea></label>
    </div>
    ${ext ? `<div class="icc-row"><span>Mediendatei (${esc(ext)}): ${file
      ? `<a href="${url}" download>${esc(file.name)}</a> <span class="muted">(${file.kb} KB)</span>` : '<span class="muted">keine</span>'}</span>
      <label class="link">${file ? 'ersetzen' : 'hochladen'}<input type="file" accept="${esc(ext)}" data-media-file hidden></label>
      ${file ? '<button type="button" class="link" data-media-remove>entfernen</button>' : ''}</div>
      ${file && file.foreign ? '<p class="warn">Der Dateiname nennt ein anderes Druckermodell. Mediendateien gelten nur für ihr Modell: beim Papierhersteller die passende Datei holen.</p>' : ''}` : ''}
    <p class="muted">Nur zum Nachschlagen: Am Drucker ändert sich dadurch nichts. Die Werte stellt ihr im Treiber
      ${ext ? `und am Drucker ein, die ${esc(ext)}-Datei installiert ihr mit dem ${esc(tool)}.` : 'und am Drucker ein.'}</p>
    <div class="buttons"><button type="button" class="btn" data-media-save>Eigenschaften speichern</button><span class="media-msg" role="status"></span></div>
  </details>`;
}
function bindMedia(box) {
  const id = box.closest('.paper-row').dataset.id;
  const url = `/api/admin/papers/${encodeURIComponent(id)}`;
  const typed = () => Object.fromEntries([...box.querySelectorAll('[data-m]')].map((el) => [el.dataset.m, el.value]));
  const send = async (path, options, done, keep) => {
    const inputs = typed();
    let msg = box.querySelector('.media-msg');
    try {
      const r = await fetch(url + path, options);
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
      const p = paperData.find((x) => x.id === id);
      p.media = data.media;
      box.outerHTML = mediaBox(p, true);
      box = document.querySelector(`.paper-row[data-id="${CSS.escape(id)}"] .media-box`);
      if (keep) for (const el of box.querySelectorAll('[data-m]')) el.value = inputs[el.dataset.m];   // not saved yet
      bindMedia(box);
      msg = box.querySelector('.media-msg');
      msg.className = 'media-msg q-good'; msg.textContent = done;
    } catch (err) { msg.className = 'media-msg warn'; msg.textContent = err.message; }
  };
  box.querySelector('[data-media-save]').onclick = () => {
    if (box.querySelector('[data-m]:invalid')) { box.querySelector('[data-m]:invalid').reportValidity(); return; }
    send('/media', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(typed()) }, 'Gespeichert.');
  };
  const file = box.querySelector('[data-media-file]');
  if (file) file.onchange = () => {
    const fd = new FormData();
    fd.append('file', file.files[0]);
    send('/media-file', { method: 'POST', body: fd }, 'Mediendatei gespeichert.', true);
  };
  const remove = box.querySelector('[data-media-remove]');
  if (remove) remove.onclick = () => {
    if (confirm('Mediendatei entfernen?')) send('/media-file', { method: 'DELETE' }, 'Mediendatei entfernt.', true);
  };
}

// ---------- papers of the makers to choose from (autoprint/catalog.py) ----------
async function loadCatalog() { showCatalog((await api('/api/admin/papers/catalog')).papers); }
function showCatalog(papers) {
  renderStock.catalog = { papers, add: async (id, width) => (await addFromCatalog([{ id, roll_width_mm: width }])).ids[0] };
  $('stockPanel').stock?.papers();                      // the purchase form lists them as well
  const brands = [...new Set(papers.map((p) => p.brand))];
  $('catalogList').innerHTML = brands.map((brand) => `<h3>${esc(brand)}</h3>${papers.filter((p) => p.brand === brand).map((p) => {
    const left = p.widths.filter((w) => !p.have.includes(w) || p.fill.includes(w));
    const label = (w) => (w ? `Rolle ${w} mm` : 'nur Einzelblätter') + (p.fill.includes(w) ? ' · Fehlendes ergänzen' : '');
    const about = `${p.weight_gsm} g/m² · ${p.thickness_mm} mm · ${p.surface} · ${p.material}${p.icc ? ' · ICC-Profil dabei' : ''}`;
    return `<div class="catalog-row" data-id="${esc(p.id)}" data-find="${esc(`${p.name} ${about}`.toLowerCase())}">
      <label><input type="checkbox" ${left.length ? '' : 'disabled'}> <span><strong>${esc(p.name)}</strong>${p.have.length ? ' <span class="q-good">angelegt</span>' : ''}<br><span class="muted">${esc(about)}</span></span></label>
      ${left.length ? `<select aria-label="${esc(p.name)}: Rolle oder Blatt">${left.map((w) => `<option value="${w}">${label(w)}</option>`).join('')}</select>` : ''}</div>`;
  }).join('')}`).join('');
  catalogCount();
}
function catalogCount() {
  const n = $('catalogList').querySelectorAll('input:checked').length;
  $('catalogAdd').disabled = !n;
  $('catalogAdd').textContent = n ? `${n} ${n === 1 ? 'Papier' : 'Papiere'} anlegen` : 'Papiere anlegen';
}
async function addFromCatalog(papers) {
  const data = await api('/api/admin/papers/catalog', { papers });
  showPapers(data);
  showCatalog(data.catalog);
  return data;
}
$('catalogList').onchange = catalogCount;
$('catalogFind').oninput = () => {
  const words = $('catalogFind').value.toLowerCase().split(/\s+/).filter(Boolean);
  for (const row of $('catalogList').querySelectorAll('.catalog-row')) row.hidden = !words.every((w) => row.dataset.find.includes(w));
};
$('catalogAdd').onclick = async () => {
  const papers = [...$('catalogList').querySelectorAll('.catalog-row')].filter((r) => r.querySelector('input').checked)
    .map((r) => ({ id: r.dataset.id, roll_width_mm: r.querySelector('select').value }));
  const msg = $('catalogMsg');
  try {
    const { ids } = await addFromCatalog(papers);
    msg.className = 'small q-good';
    msg.textContent = `${ids.length} ${ids.length === 1 ? 'Papier' : 'Papiere'} übernommen (neue sind «nur intern»). Jetzt den Einkauf im «Lager» erfassen.`;
    loadStock();
  } catch (err) { msg.className = 'small warn'; msg.textContent = err.message; }
  msg.hidden = false;
};
loadCatalog();

// ---------- add a paper (or change one added here) ----------
let paperData = [], editingPaper = null;
const QUEUES = ['windows_queue', 'windows_queue_borderless', 'windows_queue_sheet', 'windows_queue_sheet_borderless'];
function paperForm(p) {
  const f = $('newPaper');
  editingPaper = p ? p.id : null;
  f.reset();
  if (p) {
    f.name.value = p.name; f.description.value = p.description || ''; f.intent.value = p.intent || 'relative';
    f.kind.value = p.roll ? 'roll' : 'sheet'; f.roll_width_mm.value = p.roll ? p.roll_width_mm : '';
    for (const k of QUEUES) f[k].value = p.queues?.[k] || '';
  }
  $('newPaperTitle').textContent = p ? `${p.name} ändern` : 'Papier hinzufügen';
  $('npSave').textContent = p ? 'Speichern' : 'Hinzufügen';
  $('npCancel').hidden = !p;
  npKind();
}
function editPaper(id) {
  paperForm(paperData.find((p) => p.id === id));
  $('newPaperBox').open = true;
  $('newPaperBox').scrollIntoView({ behavior: 'smooth', block: 'center' });
}
function npKind() { $('npWidthBox').hidden = $('newPaper').kind.value !== 'roll'; }
for (const radio of $('newPaper').querySelectorAll('[name=kind]')) radio.onchange = npKind;
$('npCancel').onclick = () => paperForm(null);
$('newPaper').onsubmit = async (ev) => {
  ev.preventDefault();
  const f = $('newPaper');
  const body = { name: f.name.value, kind: f.kind.value, roll_width_mm: f.roll_width_mm.value,
    description: f.description.value, intent: f.intent.value };
  for (const k of QUEUES) body[k] = f[k].value;
  const msg = $('paperMsg');
  try {
    let data;
    if (editingPaper) {
      const r = await fetch(`/api/admin/papers/${encodeURIComponent(editingPaper)}/details`,
        { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
      msg.textContent = 'Gespeichert. Der Drucker-PC übernimmt es beim nächsten Lauf.';
    } else {
      data = await api('/api/admin/papers/new', body);
      msg.textContent = `«${body.name}» angelegt (nur intern). Jetzt ICC-Profil hochladen und im «Lager» den Bestand eintragen.`;
    }
    showPapers(data);
    paperForm(null);
    $('newPaperBox').open = false;
    msg.className = 'small q-good';
    if (typeof loadStock === 'function') loadStock();
  } catch (err) { msg.className = 'small warn'; msg.textContent = err.message; }
  msg.hidden = false;
};

LimitBox.bind($('paperList'), () => {});
$('savePapers').onclick = async () => {
  const papers = [...$('paperList').querySelectorAll('.paper-row')].map((row) => {
    const get = (k) => row.querySelector(`[data-k=${k}]`);
    return { id: row.dataset.id, use: get('use').value, name: get('name').value,
      min_size: get('min_size').value, max_size: get('max_size').value, largest: LimitBox.value(row.querySelector('.limit-box')),
      description: get('description').value };
  });
  const msg = $('paperMsg');
  try {
    showPapers(await api('/api/admin/papers', { papers }));
    msg.className = 'small q-good'; msg.textContent = 'Gespeichert. Der Shop zeigt die Änderung beim nächsten Laden.';
  } catch (err) {
    msg.className = 'small warn'; msg.textContent = err.message;
  }
  msg.hidden = false;
};

// ---------- print planning ----------
function showPlan(s) {
  const v = s.values;
  nextRun = s.next_run_at;
  showTiles();
  $('psInterval').value = v.print_interval_days;
  $('psTimes').value = (v.check_times || []).join(', ');
  $('psFinal').value = v.final_check_minutes;
  $('psDue').value = v.due_margin_days;
  $('psMaint').checked = v.maintenance;
  $('psGutter').value = v.gutter_mm;
  $('psGutterDefault').textContent = s.defaults.gutter_mm;
  $('planSummary').textContent = `· alle ${v.print_interval_days} Tage um ${(v.check_times || [])[0] || '–'} · ${v.gutter_mm} mm Zwischenraum`
    + (s.next_run_at ? ` · nächster Drucklauf ${date(s.next_run_at)}` : ' · Rhythmus startet mit der ersten Prüfung')
    + (s.planned_at ? ` · Druck geplant ${date(s.planned_at)}` : '');
}

async function loadPlan() { showPlan(await api('/api/admin/print-settings')); }

$('savePlan').onclick = async () => {
  const msg = $('planMsg');
  try {
    showPlan(await api('/api/admin/print-settings', {
      print_interval_days: $('psInterval').value, check_times: $('psTimes').value,
      final_check_minutes: $('psFinal').value, due_margin_days: $('psDue').value, maintenance: $('psMaint').checked,
      gutter_mm: $('psGutter').value,
    }));
    msg.className = 'small q-good'; msg.textContent = 'Gespeichert. Gilt ab dem nächsten Lauf des Drucker-PCs.';
  } catch (err) {
    msg.className = 'small warn'; msg.textContent = err.message;
  }
  msg.hidden = false;
};

// ---------- printer model ----------
let printerNow = '';
async function loadPrinter() {
  const r = await api('/api/admin/printer'), now = r.models.find((m) => m.id === r.model);
  printerNow = r.model;
  $('printerSel').innerHTML = r.models.map((m) => `<option value="${esc(m.id)}" ${m.problem ? 'disabled' : ''}>${esc(m.name)}${m.problem ? ' (nicht möglich)' : ''}</option>`).join('');
  $('printerSel').value = r.model;
  $('printerInfo').textContent = [now?.roll_max_mm ? `Rollen bis ${cm(now.roll_max_mm)} cm` : '', now?.sheets ? 'Einzelblätter' : '',
    r.models.length === 1 ? 'zurzeit das einzige Modell' : '', ...r.models.filter((m) => m.problem).map((m) => `${m.name}: ${m.problem}`)].filter(Boolean).join(' · ');
}
$('printerSel').onchange = async (e) => {
  const name = e.target.selectedOptions[0].textContent;
  if (!confirm(`Auf «${name}» umstellen? Ränder, Papiere und Tinten-Richtwerte kommen dann von diesem Modell. Danach die Papiere und Preise prüfen.`)) { e.target.value = printerNow; return; }
  try { await api('/api/admin/printer', { model: e.target.value }); location.reload(); } catch (err) { e.target.value = printerNow; toast(err.message); }
};
loadPrinter();

$('loadedSel').onchange = async (e) => { await api('/api/loaded-paper', { paper: e.target.value }); loadQueue(); };
$('showPrinted').onchange = () => loadQueue();
$('layoutBtn').onclick = () => printSide('/api/layout', {});
$('runBtn').onclick = () => printSide('/api/run', { force: false });
$('forceBtn').onclick = () => {
  const p = lastPlan;
  const detail = p
    ? `\n\n${p.items.length} Drucke, ${(p.length_mm / 1000).toLocaleString('de-CH', { maximumFractionDigits: 2 })} m Papier, Ausnutzung ${Math.round(p.efficiency * 100)} %.`
    : '\n\nTipp: Mit «PDF-Layout bauen» siehst du vorher, was auf den Bogen kommt.';
  if (!confirm(`Jetzt drucken, auch wenn die Ausnutzung noch tief ist?${detail}`)) return;
  printSide('/api/print-request', {});
};
$('reload').onclick = () => { loadOrders(); loadQueue(); loadPlan(); loadBatches(); loadDateFiles(); loadStock(); };
Promise.all([loadPickup(), loadQueue()]).then(loadOrders);
loadPapers();
loadPlan();
loadBatches();
loadDateFiles();
async function loadStock() { renderStock($('stockPanel'), (await api('/api/admin/stock')).stock, loadStock); }
loadStock();
