// Accounts in the storefront: login, own orders, address, benefits. Used by store.js.
let ME = { user: null };

function showAccount(data) {
  ME = data;
  $('accountBtn').textContent = ME.user ? ME.user.name.split(' ')[0] : 'Anmelden';
  $('loginHint').hidden = Boolean(ME.user);
}

async function loadAccount() {
  try { showAccount(await api('/api/account')); } catch { /* the shop works without */ }
}

// Sends a form to the server; errors show below its button.
function bindForm(id, send) {
  const form = $(id), msg = form.querySelector('[data-msg]'), button = form.querySelector('.btn');
  form.onsubmit = async (e) => {
    e.preventDefault();
    msg.hidden = true;
    button.disabled = true;
    try { await send(Object.fromEntries(new FormData(form)), form); }
    catch (err) { msg.textContent = err.message; msg.hidden = false; }
    finally { button.disabled = false; }
  };
}

function afterLogin(data) {
  showAccount(data);
  location.hash = Cart.lines().length ? '#/kasse' : '#/konto';
  route();
}

function benefitText(b) {
  const parts = [];
  if (b.free_prints) {
    parts.push(`noch ${b.free_left} von ${b.free_prints} Gratisdrucken in diesem Monat`
      + (b.free_max_chf ? ` (bis ${money(b.free_max_chf * 100)} pro Druck)` : '')
      + (b.free_min_size || b.free_max_size ? ` für Drucke ${rangeText(b.free_min_size, b.free_max_size)}` : ''));
  }
  if (b.discount_percent) parts.push(`${b.discount_percent} % Rabatt${b.free_prints ? ' auf alles Weitere' : ''}`);
  return parts.join(', dazu ');
}

function discountRow(q) {
  if (!q.discount_cents) return '';
  const free = q.free_prints ? ` (${q.free_prints} Gratisdruck${q.free_prints > 1 ? 'e' : ''})` : '';
  return `<div class="q-good"><span>Vorteile${free}</span><span>−${money(q.discount_cents)}</span></div>`;
}

async function account() {
  $('accountGuest').hidden = Boolean(ME.user);
  $('accountUser').hidden = !ME.user;
  if (!ME.user) return;
  await loadAccount();                                  // the free prints left may have changed
  if (!ME.user) return account();                       // logged out meanwhile
  const u = ME.user, form = $('profileForm');
  $('accountTitle').textContent = `Hallo ${u.name}`;
  $('accountConfirm').hidden = u.confirmed;
  $('accountBenefit').hidden = !ME.benefit && u.role === 'customer';
  $('accountBenefit').innerHTML = `<strong>${esc(u.role_name)}</strong>`
    + (ME.benefit ? `<br>Deine Vorteile: ${esc(benefitText(ME.benefit))}.` : '')
    + (u.role === 'admin' ? ' · <a href="/admin">zum Admin</a>' : '');
  $('profileCountry').innerHTML = C.countries.map((c) => `<option value="${c}">${COUNTRY[c] || c}</option>`).join('');
  form.elements.name.value = u.name;
  for (const [k, v] of Object.entries(u.address)) if (form.elements[k] && v) form.elements[k].value = v;
  const box = $('accountOrders');
  try {
    const { orders } = await api('/api/account/orders');
    box.innerHTML = orders.map((o) => {
      const open = o.status === 'pending_payment';
      const count = o.lines.reduce((n, l) => n + l.copies, 0);
      return `<a class="order-card" href="#/${open ? 'zahlung' : 'bestellung'}/${o.order_no}/${o.token}">
        <span class="mini-thumbs">${o.lines.slice(0, 5).map((l) => `<img src="${l.thumb}" alt="" loading="lazy">`).join('')}</span>
        <span><strong>${esc(o.order_no)}</strong> · ${new Date(o.created_at).toLocaleDateString('de-CH')}<br>
          <span class="muted small">${count} Druck${count === 1 ? '' : 'e'}${o.pickup_date ? ` · Abholung ${dayText(o.pickup_date)}` : ''}</span></span>
        <span class="state state-${open ? 'pending' : o.status}">${open ? 'Jetzt bezahlen' : esc(o.status_text)}</span>
        <strong>${money(o.total_cents, o.currency)}</strong></a>`;
    }).join('') || '<p class="muted">Noch keine Bestellungen. <a href="#/gestalten">Erstes Bild hochladen</a></p>';
  } catch (err) { box.innerHTML = `<p class="warn">${esc(err.message)}</p>`; }
}

let linkToken = '';
function setPassword(token) { linkToken = token; }

// The link from the confirmation mail.
async function confirmEmail(token) {
  const text = $('confirmText');
  try {
    const data = await api('/api/account/confirm', { token });
    if (data.user) showAccount(data);
    text.textContent = 'Danke, deine E-Mail-Adresse ist bestätigt.';
  } catch (err) { text.textContent = err.message; }
}

const TEST_MAIL = ' (Testbetrieb: Es wird nichts verschickt, die E-Mail steht im Admin unter «E-Mails».)';
$('confirmAgain').onclick = async () => {
  try { const r = await api('/api/account/confirm/send', {}); toast(`E-Mail unterwegs${r.test ? TEST_MAIL : ''}`); }
  catch (err) { toast(err.message); }
};
function showForgot(on) {
  $('loginForm').hidden = on;
  $('forgotForm').hidden = !on;
  $('forgotDone').hidden = true;
  if (on) $('forgotForm').elements.email.value = $('loginForm').elements.email.value;
}
$('forgotOpen').onclick = () => showForgot(true);
$('forgotBack').onclick = () => showForgot(false);

// Empty fields of the checkout are filled from the account; what was typed stays.
function prefillCheckout() {
  if (!ME.user) return;
  const el = $('checkoutForm').elements, saved = JSON.parse(localStorage.getItem('checkout.v1') || '{}');
  for (const [k, v] of Object.entries({ email: ME.user.email, name: ME.user.name, ...ME.user.address })) {
    if (v && k !== 'country' && el[k] && !el[k].value && !saved[k]) el[k].value = v;
  }
}

// An order placed without a login: put it into the account (its secret link proves whose it is).
function offerClaim(o) {
  if (!ME.user || o.has_account) return;
  $('orderBox').insertAdjacentHTML('beforeend', '<p><button type="button" class="btn ghost" id="claimBtn">In mein Konto übernehmen</button></p>');
  $('claimBtn').onclick = async () => {
    try {
      await api('/api/account/claim', { order_no: o.order_no, token: o.token });
      $('claimBtn').remove();
      toast('Steht jetzt unter «Meine Bestellungen»');
    } catch (err) { toast(err.message); }
  };
}

bindForm('loginForm', async (d, form) => { afterLogin(await api('/api/account/login', d)); form.reset(); });
bindForm('forgotForm', async (d) => {
  const r = await api('/api/account/forgot', d);
  $('forgotDone').textContent = `Falls es zu dieser Adresse ein Konto gibt, ist jetzt eine E-Mail unterwegs. Der Link gilt 2 Stunden.${r.test ? TEST_MAIL : ''}`;
  $('forgotDone').hidden = false;
});
bindForm('registerForm', async (d, form) => { afterLogin(await api('/api/account/register', d)); form.reset(); });
bindForm('profileForm', async (d) => { showAccount(await api('/api/account/profile', d)); toast('Gespeichert'); });
bindForm('passwordForm', async (d, form) => {
  await api('/api/account/password', d);
  form.reset();
  toast('Passwort geändert. Andere Geräte sind abgemeldet.');
});
bindForm('setpwForm', async (d) => {
  showAccount(await api('/api/account/set-password', { token: linkToken, password: d.password }));
  location.hash = '#/konto';
});
$('accountLogout').onclick = async () => {
  await api('/api/account/logout', {});
  localStorage.removeItem('checkout.v1');              // shared computers: no address left behind
  $('checkoutForm').reset();
  $('profileForm').reset();
  showAccount({ user: null });
  account();
};
