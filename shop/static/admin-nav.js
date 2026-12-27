// The head of every admin page: navigation, who is logged in. /admin itself has tabs (#druck, …).
const ADMIN_NAV = [
  ['/admin#bestellungen', 'Bestellungen'], ['/admin#druck', 'Druck'], ['/admin#papier', 'Papier & Lager'], ['/admin#kosten', 'Preise & Kosten'],
  ['/admin#termine', 'Abholtermine'], ['/admin/anlaesse', 'Anlässe'], ['/admin/abgeschlossen', 'Abgeschlossen'],
  ['/admin/personen', 'Personen'], ['/admin/emails', 'E-Mails'],
];

$('adminHead').innerHTML = `
  <a class="logo" href="/admin#bestellungen"><img src="/static/logo-mark.png" alt="" width="48" height="40">Admin</a>
  <nav aria-label="Admin">${ADMIN_NAV.map(([href, text]) => `<a href="${href}">${esc(text)}</a>`).join('')}</nav>
  <span class="who small muted" id="adminWho"></span>
  <button type="button" class="btn small-btn" id="reload">Aktualisieren</button>`;

function showTab() {
  const tabs = [...document.querySelectorAll('[data-tab]')];
  const names = tabs.map((t) => t.dataset.tab), wanted = location.hash.slice(1);
  const tab = names.includes(wanted) ? wanted : names[0];
  for (const t of tabs) t.hidden = t.dataset.tab !== tab;
  const here = location.pathname + (tab ? `#${tab}` : '');
  for (const a of $('adminHead').querySelectorAll('nav a')) {
    const on = a.getAttribute('href') === here;
    a.classList.toggle('active', on);
    if (on) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  }
}
window.addEventListener('hashchange', () => { showTab(); window.scrollTo(0, 0); });
showTab();

api('/api/admin/me').then((me) => {
  if (me.dev) {
    $('adminWho').innerHTML = '<span class="warn" title="Gestartet mit «python -m shop dev»: auf diesem Computer ohne Anmeldung">Dev-Modus</span>';
    return;
  }
  if (me.open) {
    $('adminWho').innerHTML = '<a class="warn" href="/admin/personen">Ohne Login offen</a>';
    return;
  }
  $('adminWho').innerHTML = `${esc(me.name)} · <button type="button" class="link">Abmelden</button>`;
  $('adminWho').querySelector('button').onclick = async () => {
    await api('/api/admin/logout', {});
    location.href = '/admin/login';
  };
}).catch(() => {});
