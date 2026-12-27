// Storefront: hash router, cart (localStorage), pages. Prices always come from the server.
let C = null;
let editor = null;
let editingLine = null; // cart line id while editing from the cart

const Cart = {
  key: 'cart.v1',
  lines() { try { return JSON.parse(localStorage.getItem(this.key)) || []; } catch { return []; } },
  save(lines) { localStorage.setItem(this.key, JSON.stringify(lines)); badge(); },
  add(line) { this.save([...this.lines(), line]); },
  replace(id, line) { this.save(this.lines().map((l) => (l.id === id ? { ...line, id } : l))); },
  remove(id) { this.save(this.lines().filter((l) => l.id !== id)); },
  setCopies(id, n) {
    this.save(this.lines().map((l) => (l.id === id ? { ...l, item: { ...l.item, copies: n }, state: { ...l.state, copies: n } } : l)));
  },
  clear() { this.save([]); },
};

function badge() {
  const n = Cart.lines().reduce((sum, l) => sum + (l.item.copies || 1), 0);
  $('cartCount').textContent = n;
  $('cartCount').hidden = n === 0;
}

// ---------------------------------------------------------------- router
const ROUTES = {
  '': home, preise: () => home('preise'), gestalten: design, warenkorb: cart, kasse: checkout,
  zahlung: pay, bestellung: order, verfolgen: track, konto: account, passwort: setPassword, bestaetigen: confirmEmail, agb: legal, impressum: legal, datenschutz: legal,
};
const VIEW_OF = { '': 'home', preise: 'home', gestalten: 'design', warenkorb: 'cart', kasse: 'checkout',
  zahlung: 'pay', bestellung: 'order', verfolgen: 'track',
  konto: 'account', passwort: 'setpw', bestaetigen: 'confirm', agb: 'legal', impressum: 'legal', datenschutz: 'legal' };

function route() {
  const [name, ...args] = location.hash.replace(/^#\/?/, '').split('?')[0].split('/');
  const key = name in ROUTES ? name : '';
  for (const v of document.querySelectorAll('.view')) v.hidden = v.dataset.view !== VIEW_OF[key];
  for (const a of document.querySelectorAll('header nav a')) a.classList.toggle('active', a.getAttribute('href') === `#/${key}`);
  if (key !== 'preise') window.scrollTo(0, 0);
  ROUTES[key](...args.map(decodeURIComponent), key);
}

// ---------------------------------------------------------------- home
let homeDone = false;
function home(anchor) {
  if (!homeDone) {
    homeDone = true;
    const cheapest = Math.min(...C.papers.map((p) => p.from_cents));
    $('heroFrom').textContent = `Ab ${money(cheapest)} pro Druck, inkl. MWST`;
    const delivery = 'Wir sind an einzelnen Tagen im Monat vor Ort. Beim Bestellen wählst du einen dieser Abholtermine, und wir drucken dein Bild rechtzeitig davor. Gedruckt wird gesammelt, damit möglichst wenig Papier verloren geht.';
    $('faqTime').textContent = `${delivery} Ob dein Druck abholbereit ist, siehst du jederzeit unter «Bestellung verfolgen», und du bekommst eine E-Mail. ${C.pickup_info}`;
    $('paperCards').innerHTML = C.papers.map((p) => `
      <article class="paper-card">
        <div class="swatch swatch-${esc(p.id)}"></div>
        <h3>${esc(p.name)}</h3>
        <p>${esc(p.description)}</p>
        <p class="from">ab ${money(p.from_cents)}</p>
        <a class="btn ghost" href="#/gestalten" data-paper="${esc(p.id)}">Mit diesem Papier gestalten</a>
      </article>`).join('');
    for (const a of $('paperCards').querySelectorAll('[data-paper]')) {
      a.onclick = () => sessionStorage.setItem('preferPaper', a.dataset.paper);
    }
    $('priceTable').innerHTML = `<thead><tr><th>Format</th>${C.papers.map((p) => `<th>${esc(p.name)}</th>`).join('')}</tr></thead>
      <tbody>${C.sizes.map((s, i) => `<tr><td>${cm(s[0])} × ${cm(s[1])} cm</td>${C.papers.map((p) => `<td>${!p.sizes || p.sizes.includes(i) ? money(p.prices[i]) : '–'}</td>`).join('')}</tr>`).join('')}</tbody>`;
    const ship = C.shipping.map((s) => `${s.name}${s.cents ? ` ${money(s.cents)}` : ' kostenlos'}${s.free_from_cents ? `, gratis ab ${money(s.free_from_cents)}` : ''}`).join(' · ');
    $('priceNote').textContent = `Preise pro Druck${C.vat_percent ? `, inkl. ${C.vat_percent} % MWST` : ''}. Eigene Grössen sind möglich, der Preis richtet sich nach der Fläche. ${ship}.`;
  }
  if (anchor === 'preise') $('preise').scrollIntoView({ behavior: 'smooth' });
}

// ---------------------------------------------------------------- design
let priceTimer = null;
let designClean = true;   // true: nothing in the editor worth keeping (empty, or already in the cart)
const DROP_HTML = '<strong>Bild hierher ziehen</strong> oder <button type="button" class="link" data-pick>Datei wählen</button>';

function design() {
  if (!editor) {
    editor = new Editor(C, onEditorChange);
    const drop = $('drop');
    drop.addEventListener('click', (e) => { if (e.target.closest('[data-pick]')) $('file').click(); });
    $('file').onchange = (e) => {
      const file = e.target.files[0];
      e.target.value = ''; // so the same file can be chosen again
      if (file) upload(file);
    };
    drop.ondragover = (e) => { e.preventDefault(); drop.classList.add('over'); };
    drop.ondragleave = () => drop.classList.remove('over');
    drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove('over'); e.dataTransfer.files[0] && upload(e.dataTransfer.files[0]); };
    $('addBtn').onclick = addToCart;
    $('addMore').onclick = () => { resetDesign(); $('file').click(); };
    $('variant').onclick = () => {
      designClean = false;
      showAdded(false);
      $('addBtn').textContent = 'Variante in den Warenkorb';
    };
  }
  const params = new URLSearchParams(location.hash.split('?')[1] || '');
  const editId = params.get('edit');
  const line = editId && Cart.lines().find((l) => l.id === editId);
  if (line) {
    editingLine = line.id;
    designClean = true; // the picture belongs to the cart line; a later visit starts fresh
    $('designTitle').textContent = 'Druck bearbeiten';
    $('designBack').hidden = false;
    showAdded(false);
    $('addBtn').textContent = 'Änderungen speichern';
    showEditor(line.upload, line.state);
    return;
  }
  if (designClean) resetDesign();
  const preferred = sessionStorage.getItem('preferPaper');
  if (preferred) { editor.s.paper = preferred; sessionStorage.removeItem('preferPaper'); if (editor.up) editor.update(); }
}

function resetDesign() {
  editingLine = null;
  designClean = true;
  editor.reset();
  $('editor').hidden = true;
  $('dropText').innerHTML = DROP_HTML;
  $('designTitle').textContent = 'Druck gestalten';
  $('designBack').hidden = true;
  $('addBtn').textContent = 'In den Warenkorb';
  showAdded(false);
  window.scrollTo(0, 0);
}

function showAdded(added) {
  $('added').hidden = !added;
  $('addBtn').hidden = added;
  if (added) {
    const n = Cart.lines().reduce((sum, l) => sum + (l.item.copies || 1), 0);
    $('goCart').textContent = `Zum Warenkorb (${n})`;
  }
}

async function upload(file) {
  $('dropText').textContent = `Lade ${file.name} hoch …`;
  try {
    const fd = new FormData();
    fd.append('file', file);
    const up = await api('/api/upload', fd, true);
    editingLine = null;
    designClean = false;
    $('designTitle').textContent = 'Druck gestalten';
    $('designBack').hidden = true;
    $('addBtn').textContent = 'In den Warenkorb';
    showAdded(false);
    showEditor(up);
  } catch (err) {
    $('dropText').innerHTML = `<span class="warn">${esc(err.message)}</span> · <button type="button" class="link" data-pick>nochmals versuchen</button>`;
  }
}

function showEditor(up, state) {
  $('dropText').innerHTML = `<strong>${esc(up.filename)}</strong> · ${up.width_px} × ${up.height_px} px${up.color ? ` · ${esc(up.color)}` : ''} · <button type="button" class="link" data-pick>anderes Bild</button>`;
  $('editor').hidden = false;
  requestAnimationFrame(() => editor.load(up, state));
}

function onEditorChange(ed) {
  $('addBtn').disabled = !ed.ok;
  clearTimeout(priceTimer);
  if (!ed.ok) { $('price').textContent = '–'; $('priceSub').textContent = ''; return; }
  priceTimer = setTimeout(async () => {
    try {
      const q = await api('/api/quote', { lines: [ed.item()] });
      const l = q.lines[0];
      if (!l.ok) { $('price').textContent = '–'; $('priceSub').textContent = l.error; return; }
      $('price').textContent = money(l.total_cents);
      $('priceSub').textContent = (q.discount_cents ? `mit deinen Vorteilen ${money(l.total_cents - q.discount_cents)} · ` : '') + (ed.s.copies > 1 ? `${ed.s.copies} × ${money(l.unit_cents)} · ` : '')
        + (q.vat_percent ? `inkl. ${q.vat_percent} % MWST` : '') + (onlyPickup() ? '' : ', zzgl. Versand');
    } catch (err) { $('priceSub').textContent = err.message; }
  }, 150);
}

function addToCart() {
  if (!editor.ok) return;
  const line = { id: editingLine || crypto.randomUUID(), upload: editor.up, state: editor.state(),
                 item: editor.item(), thumb: editor.thumb() };
  designClean = true;
  if (editingLine) {
    Cart.replace(editingLine, line);
    location.hash = '#/warenkorb';
  } else {
    Cart.add(line);
    showAdded(true);
  }
}

// ---------------------------------------------------------------- cart
async function cart() {
  const lines = Cart.lines();
  $('cartEmpty').hidden = lines.length > 0;
  $('cartFull').hidden = lines.length === 0;
  if (!lines.length) return;
  let q;
  try { q = await api('/api/quote', { lines: lines.map((l) => l.item) }); }
  catch (err) { $('cartSummary').innerHTML = `<p class="warn">${esc(err.message)}</p>`; return; }
  $('cartLines').innerHTML = lines.map((l, i) => {
    const p = q.lines[i];
    return `<div class="line" data-id="${l.id}">
      <img class="thumb" src="${l.thumb}" alt="">
      <div class="line-main">
        <h3>Fine-Art-Druck ${sizeText(l.item)}</h3>
        <p class="muted">${esc(detailText(l.item, C.papers))}</p>
        <p class="muted small">${esc(l.upload.filename)}</p>
        ${p.ok && !p.quality.optimal ? `<p class="q-ok small">Druckqualität ${esc(p.quality.word)}: ${esc(p.quality.note)}</p>` : ''}
        ${p.ok ? '' : `<p class="warn">${esc(p.error)}</p>`}
        <div class="line-actions">
          <a href="#/gestalten?edit=${l.id}">Bearbeiten</a>
          <button type="button" class="link" data-remove>Entfernen</button>
        </div>
      </div>
      <div class="qty">
        <button type="button" data-step="-1" aria-label="weniger">−</button>
        <span>${l.item.copies}</span>
        <button type="button" data-step="1" aria-label="mehr">+</button>
      </div>
      <div class="line-price">${p.ok ? money(p.total_cents) : '–'}${p.ok && l.item.copies > 1 ? `<span class="muted small">${money(p.unit_cents)} / Stück</span>` : ''}</div>
    </div>`;
  }).join('');
  for (const el of $('cartLines').querySelectorAll('.line')) {
    const id = el.dataset.id;
    el.querySelector('[data-remove]').onclick = () => { Cart.remove(id); cart(); };
    for (const b of el.querySelectorAll('[data-step]')) {
      b.onclick = () => {
        const line = Cart.lines().find((x) => x.id === id);
        const n = Math.max(1, Math.min(100, line.item.copies + Number(b.dataset.step)));
        Cart.setCopies(id, n);
        cart();
      };
    }
  }
  $('cartSummary').innerHTML = summaryHtml(q, false);
  $('toCheckout').classList.toggle('disabled', !q.ok);
}

function onlyPickup() {
  return C.shipping.length === 1 && C.shipping[0].cents === 0;
}

function summaryHtml(q, withShipping) {
  const ship = onlyPickup()
    ? `<div><span>${esc(C.shipping[0].name)}</span><span>kostenlos</span></div>`
    : withShipping
      ? `<div><span>Versand</span><span>${q.shipping_cents ? money(q.shipping_cents) : 'gratis'}</span></div>`
      : `<div><span>Versand</span><span class="muted">${shippingHint(q)}</span></div>`;
  const total = withShipping ? q.total_cents : q.subtotal_cents - q.discount_cents;
  return `<div class="sum-rows">
      <div><span>Zwischensumme</span><span>${money(q.subtotal_cents)}</span></div>
      ${discountRow(q)}${ship}
      <div class="total"><span>Total</span><span>${money(total)}</span></div>
      ${q.vat_percent ? `<div class="muted small"><span>inkl. ${q.vat_percent} % MWST</span><span>${money(withShipping ? q.vat_cents : Math.round(total * q.vat_percent / (100 + q.vat_percent)))}</span></div>` : ''}
    </div>`;
}

function shippingHint(q) {
  const post = q.shipping.find((s) => s.cents > 0) || q.shipping[0];
  if (!post) return '';
  const base = C.shipping.find((s) => s.id === post.id);
  if (base && base.free_from_cents && q.subtotal_cents < base.free_from_cents) {
    return `ab ${money(base.cents)} · gratis ab ${money(base.free_from_cents)}`;
  }
  return q.shipping.some((s) => s.cents === 0) ? 'gratis' : `ab ${money(post.cents)}`;
}

// ---------------------------------------------------------------- checkout
const FORM_KEY = 'checkout.v1';
let checkoutQuote = null;
async function checkout() {
  prefillCheckout();
  const lines = Cart.lines();
  if (!lines.length) { location.hash = '#/warenkorb'; return; }
  const form = $('checkoutForm');
  if (!form.dataset.ready) {
    form.dataset.ready = '1';
    $('countrySel').innerHTML = C.countries.map((c) => `<option value="${c}">${COUNTRY[c] || c}</option>`).join('');
    const saved = JSON.parse(localStorage.getItem(FORM_KEY) || '{}');
    for (const [k, v] of Object.entries(saved)) if (form.elements[k] && k !== 'terms') form.elements[k].value = v;
    form.addEventListener('input', () => {
      const data = Object.fromEntries(new FormData(form));
      delete data.terms;
      localStorage.setItem(FORM_KEY, JSON.stringify(data));
    });
    form.addEventListener('change', (e) => {
      if (e.target.name === 'shipping') refreshCheckout();
    });
    form.onsubmit = submitOrder;
  }
  await loadPickupDates();
  $('checkoutError').hidden = true;
  await refreshCheckout();
}

let pickupDays = [];
async function loadPickupDates() {
  const box = $('pickupDates');
  const saved = JSON.parse(localStorage.getItem(FORM_KEY) || '{}');
  const keep = box.querySelector('input:checked')?.value || saved.pickup_date;
  pickupDays = (await api('/api/pickup/dates')).dates;
  const chosen = pickupDays.some((d) => d.date === keep) ? keep : pickupDays[0]?.date;
  box.innerHTML = pickupDays.map((d) => {
    const dt = new Date(d.date + 'T00:00');
    return `<label class="date-chip ${d.date === chosen ? 'on' : ''}">
      <input type="radio" name="pickup_date" value="${d.date}" ${d.date === chosen ? 'checked' : ''}>
      <span class="dow">${dt.toLocaleDateString('de-CH', { weekday: 'short' })}</span>
      <strong>${dt.getDate()}.</strong>
      <span class="mon">${dt.toLocaleDateString('de-CH', { month: 'short' })}</span></label>`;
  }).join('');
  for (const input of box.querySelectorAll('input')) {
    input.onchange = () => {
      for (const l of box.querySelectorAll('.date-chip')) l.classList.toggle('on', l.contains(input));
      renderWindows();
    };
  }
  box.closest('.field').hidden = !pickupDays.length;
  $('pickupWindowField').hidden = !pickupDays.length;
  $('noPickup').hidden = pickupDays.length > 0;
  renderWindows();
}

function renderWindows() {
  const date = $('pickupDates').querySelector('input:checked')?.value;
  const day = pickupDays.find((d) => d.date === date);
  const keep = $('pickupWindows').querySelector('input:checked')?.value
    || JSON.parse(localStorage.getItem(FORM_KEY) || '{}').pickup_window;
  const windows = day ? day.windows : [];
  const chosen = windows.includes(keep) ? keep : windows[0];
  $('pickupWindows').innerHTML = windows.map((w) => `
    <label class="radio ${w === chosen ? 'on' : ''}"><input type="radio" name="pickup_window" value="${w}" ${w === chosen ? 'checked' : ''}> ${windowText(w)}</label>`).join('');
  for (const input of $('pickupWindows').querySelectorAll('input')) {
    input.onchange = () => {
      for (const l of $('pickupWindows').querySelectorAll('.radio')) l.classList.toggle('on', l.contains(input) && input.checked);
    };
  }
}

async function refreshCheckout() {
  const lines = Cart.lines();
  const form = $('checkoutForm');
  const chosen = form.elements.shipping ? form.elements.shipping.value : undefined;
  const q = await api('/api/quote', { lines: lines.map((l) => l.item), shipping_id: chosen });
  checkoutQuote = q;
  $('shipOptions').innerHTML = q.shipping.length === 1
    ? `<input type="hidden" name="shipping" value="${q.shipping[0].id}">
       <div class="info-box"><strong>${esc(q.shipping[0].name)}</strong>${q.shipping[0].cents ? ` · ${money(q.shipping[0].cents)}` : ' · kostenlos'}
       <p>${esc(C.pickup_info)}</p></div>`
    : q.shipping.map((s) => `
    <label class="radio ${s.id === q.shipping_id ? 'on' : ''}">
      <input type="radio" name="shipping" value="${s.id}" ${s.id === q.shipping_id ? 'checked' : ''}>
      ${esc(s.name)} <span class="muted">${s.cents ? money(s.cents) : 'gratis'}</span>
    </label>`).join('');
  $('checkoutLines').innerHTML = lines.map((l, i) => `
    <div class="mini"><img src="${l.thumb}" alt=""><div><strong>${l.item.copies} × ${sizeText(l.item)}</strong>
    <span class="muted small">${esc(detailText(l.item, C.papers))}</span>${q.lines[i].ok ? '' : `<span class="warn small">${esc(q.lines[i].error)}</span>`}</div>
    <span>${q.lines[i].ok ? money(q.lines[i].total_cents) : '–'}</span></div>`).join('');
  $('checkoutSummary').innerHTML = summaryHtml(q, true);
  $('payBtn').disabled = !q.ok;
  $('payBtn').textContent = q.total_cents ? 'Kostenpflichtig bestellen' : 'Gratis bestellen';
  $('payMethods').hidden = q.total_cents === 0;
  $('nothingToPay').hidden = q.total_cents > 0;
}

async function submitOrder(e) {
  e.preventDefault();
  const form = $('checkoutForm');
  const data = Object.fromEntries(new FormData(form));
  const err = $('checkoutError');
  err.hidden = true;
  $('payBtn').disabled = true;
  try {
    const r = await api('/api/checkout', {
      lines: Cart.lines().map((l) => l.item),
      customer: { email: data.email, name: data.name, street: data.street, zip: data.zip, city: data.city,
                  country: data.country, phone: data.phone, note: data.note },
      shipping_id: data.shipping, terms: Boolean(data.terms),
      pickup: data.pickup_date ? { date: data.pickup_date, window: data.pickup_window } : null,
    });
    if (r.paid) Cart.clear();
    location.href = r.pay_url;
  } catch (ex) {
    err.textContent = ex.message;
    err.hidden = false;
    $('payBtn').disabled = false;
  }
}

// ---------------------------------------------------------------- test payment
async function pay(orderNo, token) {
  $('payMsg').hidden = true;
  let o;
  try { o = await api(`/api/orders/${encodeURIComponent(orderNo)}?token=${encodeURIComponent(token)}`); }
  catch (err) { $('payAmount').textContent = 'Bestellung nicht gefunden'; return; }
  if (o.status !== 'pending_payment') { location.hash = `#/bestellung/${orderNo}/${token}`; return; }
  $('payAmount').textContent = money(o.total_cents, o.currency);
  $('payOrder').textContent = `Bestellung ${o.order_no} · ${o.customer.email}`;
  const send = async (success) => {
    try {
      const r = await api(`/api/orders/${encodeURIComponent(orderNo)}/pay`, { token, success });
      if (success) Cart.clear();
      if (r.status === 'cancelled') {
        $('payMsg').innerHTML = 'Zahlung abgebrochen. Dein Warenkorb ist noch da: <a href="#/warenkorb">zum Warenkorb</a>';
        $('payMsg').hidden = false;
        return;
      }
      location.hash = `#/bestellung/${orderNo}/${token}`;
    } catch (err) { $('payMsg').textContent = err.message; $('payMsg').hidden = false; }
  };
  $('paySuccess').onclick = () => send(true);
  $('payCancel').onclick = () => send(false);
}

// ---------------------------------------------------------------- order view
async function order(orderNo, token) {
  try {
    const o = await api(`/api/orders/${encodeURIComponent(orderNo)}?token=${encodeURIComponent(token)}`);
    $('orderBox').innerHTML = orderHtml(o, true);
    offerClaim(o);
  } catch (err) {
    $('orderBox').innerHTML = `<p class="warn">${esc(err.message)}</p>`;
  }
}

function orderHtml(o, fresh) {
  const allPrinted = o.lines.every((l) => ['printed', 'ready', 'picked_up'].includes(l.state));
  const steps = [
    ['Bestellt', true, date(o.created_at)],
    ['Bezahlt', Boolean(o.paid_at), date(o.paid_at)],
    ['Gedruckt', allPrinted, ''],
    ['Abholbereit', Boolean(o.ready_at), date(o.ready_at)],
    ['Abgeholt', Boolean(o.picked_up_at), date(o.picked_up_at)],
  ];
  const c = o.customer;
  const head = fresh && o.status !== 'pending_payment' && o.status !== 'cancelled'
    ? `<p class="eyebrow">Vielen Dank!</p><h1>Bestellung ${esc(o.order_no)}</h1>
       <p class="lead">Wir haben deine Bestellung erhalten. ${o.status === 'paid' ? (o.pickup_date ? 'Wir drucken sie rechtzeitig vor deinem Abholtermin.' : 'Wir melden uns per E-Mail mit einem Abholtermin.') : ''} Speichere diesen Link, um den Stand zu sehen.</p>`
    : `<h1>Bestellung ${esc(o.order_no)}</h1><p class="lead">${esc(o.status_text)}</p>`;
  const when = o.pickup_date ? `${dayText(o.pickup_date)}, ${windowText(o.pickup_window)}` : 'Termin folgt, wir melden uns per E-Mail';
  const pickup = o.status === 'ready'
    ? `<div class="info-box ready"><strong>Dein Druck ist abholbereit.</strong><p>Abholtermin: ${esc(when)}</p><p>${esc(o.pickup_info)}</p></div>`
    : (['paid', 'pending_payment'].includes(o.status)
      ? `<div class="info-box"><strong>Abholtermin: ${esc(when)}</strong><p>${esc(o.pickup_info)} Wir melden uns per E-Mail, sobald alles bereit ist.</p></div>`
      : (o.status === 'picked_up' ? `<div class="info-box"><strong>Abgeholt am ${date(o.picked_up_at)}</strong></div>` : ''));
  return `${head}
    ${pickup}
    <ol class="timeline">${steps.map(([t, done, d]) => `<li class="${done ? 'done' : ''}"><span></span><strong>${t}</strong>${done && d !== '–' ? `<em>${d}</em>` : ''}</li>`).join('')}</ol>
    <div class="two-col">
      <div class="lines">${o.lines.map((l) => `
        <div class="line">
          <img class="thumb" src="${l.thumb}" alt="">
          <div class="line-main"><h3>${l.copies} × Fine-Art-Druck ${sizeText(l)}</h3>
            <p class="muted">${esc(detailText(l, C.papers))}</p>
            <p><span class="state state-${l.state}">${esc(l.state_text)}</span></p></div>
          <div class="line-price">${money(l.unit_cents * l.copies, o.currency)}</div>
        </div>`).join('')}</div>
      <aside class="summary">
        <h2>Rechnungsadresse</h2>
        <p>${esc(c.name)}<br>${esc(c.street)}<br>${esc(c.zip)} ${esc(c.city)}<br>${esc(COUNTRY[c.country] || c.country)}</p>
        <div class="sum-rows">
          <div><span>Zwischensumme</span><span>${money(o.subtotal_cents, o.currency)}</span></div>
          ${discountRow(o)}<div><span>${esc(o.shipping_name)}</span><span>${o.shipping_cents ? money(o.shipping_cents, o.currency) : 'kostenlos'}</span></div>
          <div class="total"><span>Total</span><span>${money(o.total_cents, o.currency)}</span></div>
          ${o.vat_percent ? `<div class="muted small"><span>inkl. ${o.vat_percent} % MWST</span><span>${money(o.vat_cents, o.currency)}</span></div>` : ''}
        </div>
      </aside>
    </div>`;
}

// ---------------------------------------------------------------- track
function track() {
  const form = $('trackForm');
  form.onsubmit = async (e) => {
    e.preventDefault();
    const d = Object.fromEntries(new FormData(form));
    $('trackError').hidden = true;
    try {
      const o = await api(`/api/orders/${encodeURIComponent(d.order_no.trim())}?email=${encodeURIComponent(d.email.trim())}`);
      $('trackBox').innerHTML = orderHtml(o, false);
    } catch (err) {
      $('trackBox').innerHTML = '';
      $('trackError').textContent = 'Keine Bestellung mit dieser Nummer und E-Mail gefunden.';
      $('trackError').hidden = false;
    }
  };
}

function legal(...args) {
  const key = args[args.length - 1];
  $('legalTitle').textContent = { agb: 'AGB', impressum: 'Impressum', datenschutz: 'Datenschutz' }[key];
}

// ---------------------------------------------------------------- start
(async () => {
  try { C = await api('/api/config'); }
  catch (err) { document.body.insertAdjacentHTML('afterbegin', `<p class="warn">Start fehlgeschlagen: ${esc(err.message)}</p>`); return; }
  $('shopName').textContent = $('footName').textContent = C.name;
  document.title = `${C.name} · Fine-Art-Drucke`;
  $('file').accept = C.extensions.join(',');
  for (const el of document.querySelectorAll('[data-formats]')) el.textContent = C.formats;
  badge();
  await loadAccount();
  window.addEventListener('hashchange', route);
  route();
})();
