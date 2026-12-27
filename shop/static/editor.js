// Crop editor: shows the print (paper, white border, picture area) and lets the customer
// move and zoom the picture. Produces the order item: size, border, fit and crop fractions.
class Editor {
  constructor(C, onChange) {
    this.C = C;
    this.onChange = onChange;
    this.up = null;
    this.s = this.defaults();
    this.crop = null;
    this.dpi = 0;
    this.problems = [];
    this.fill();
    this.bind();
  }

  defaults() {
    return { paper: this.C.papers[0].id, sizeIdx: Math.min(1, this.C.sizes.length - 1), custom: null,
             orient: 'hoch', mode: 'fill', border: 0, zoom: 1, cx: 0.5, cy: 0.5, copies: 1, distance: 0 };
  }

  // Clean slate: no picture, all choices back to the defaults.
  reset() {
    this.up = null;
    this.s = this.defaults();
    this.crop = null;
    this.dpi = 0;
    $('photo').removeAttribute('src');
    $('customW').value = $('customH').value = '';
  }

  // ---------- setup ----------
  fill() {
    const C = this.C;
    $('paperSel').innerHTML = C.papers.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join('');
    this.fillSizes();
    $('borderSel').innerHTML = C.borders_mm.map((b) => `<option value="${b}">${b ? cm(b) + ' cm' : 'Ohne (randlos)'}</option>`).join('');
  }

  // Sizes of the chosen paper: all, or only those the paper lists (paper.sizes = indexes into
  // C.sizes, e.g. what is in stock at an event). paper.custom, else C.custom === false: no own size.
  // paper.largest = [short, long]: the upper limit for this paper.
  fillSizes() {
    const paper = this.C.papers.find((p) => p.id === this.s.paper) || this.C.papers[0];
    const allowed = paper.sizes || this.C.sizes.map((_, i) => i);
    const custom = paper.custom ?? this.C.custom !== false;
    if (this.s.sizeIdx === -1 ? !custom : !allowed.includes(this.s.sizeIdx)) {
      this.s.sizeIdx = allowed.length ? allowed[0] : -1;
      this.s.custom = null;
    }
    $('sizeSel').innerHTML = allowed.map((i) => `<option value="${i}">${cm(this.C.sizes[i][0])} × ${cm(this.C.sizes[i][1])} cm</option>`).join('')
      + (custom ? `<option value="custom">Eigene Grösse${paper.largest ? ` (bis ${cm(paper.largest[0])} × ${cm(paper.largest[1])} cm)` : ' …'}</option>` : '');
    this.sizesFor = paper.id;
  }

  bind() {
    const set = (key, value) => { this.s[key] = value; this.update(); };
    $('paperSel').onchange = (e) => set('paper', e.target.value);
    $('sizeSel').onchange = (e) => {
      if (e.target.value === 'custom') { this.s.sizeIdx = -1; this.s.custom = this.readCustom(); }
      else { this.s.sizeIdx = Number(e.target.value); this.s.custom = null; }
      this.update();
    };
    $('customW').oninput = $('customH').oninput = () => { this.s.custom = this.readCustom(); this.update(); };
    $('borderSel').onchange = (e) => set('border', Number(e.target.value));
    $('distanceSel').onchange = (e) => set('distance', Number(e.target.value));
    $('orient').onclick = (e) => e.target.dataset.v && set('orient', e.target.dataset.v);
    $('mode').onclick = (e) => e.target.dataset.v && set('mode', e.target.dataset.v);
    $('zoom').oninput = (e) => set('zoom', Number(e.target.value));
    $('center').onclick = () => { Object.assign(this.s, { cx: 0.5, cy: 0.5, zoom: 1 }); this.update(); };
    $('copies').oninput = (e) => set('copies', Math.max(1, Math.min(100, Math.round(Number(e.target.value) || 1))));
    window.addEventListener('resize', () => this.up && this.update());

    const area = $('area');
    let drag = null;
    area.addEventListener('pointerdown', (e) => {
      if (this.s.mode !== 'fill' || !this.up) return;
      area.setPointerCapture(e.pointerId);
      drag = { x: e.clientX, y: e.clientY, cx: this.s.cx, cy: this.s.cy };
      area.classList.add('dragging');
    });
    area.addEventListener('pointermove', (e) => {
      if (!drag) return;
      const g = this.geometry();
      this.s.cx = drag.cx - (e.clientX - drag.x) / g.dw;
      this.s.cy = drag.cy - (e.clientY - drag.y) / g.dh;
      this.update();
    });
    const stop = () => { drag = null; area.classList.remove('dragging'); };
    area.addEventListener('pointerup', stop);
    area.addEventListener('pointercancel', stop);
    area.addEventListener('wheel', (e) => {
      if (this.s.mode !== 'fill' || !this.up) return;
      e.preventDefault();
      this.s.zoom = Math.min(4, Math.max(1, this.s.zoom * Math.exp(-e.deltaY * 0.0015)));
      this.update();
    }, { passive: false });
  }

  readCustom() {
    const w = Number($('customW').value) * 10, h = Number($('customH').value) * 10;
    return w > 0 && h > 0 ? [Math.min(w, h), Math.max(w, h)] : null;
  }

  // Load a picture; with `state` (from the cart) restore all choices.
  load(upload, state) {
    this.up = upload;
    $('photo').src = upload.preview_url;
    if (state) Object.assign(this.s, state);
    else Object.assign(this.s, { orient: upload.width_px > upload.height_px ? 'quer' : 'hoch',
                                 cx: 0.5, cy: 0.5, zoom: 1, copies: 1 });
    this.update();
  }

  // ---------- geometry ----------
  printSize() {
    const base = this.s.sizeIdx === -1 ? this.s.custom : this.C.sizes[this.s.sizeIdx];
    if (!base) return null;
    const [a, b] = base;
    return this.s.orient === 'quer' ? { W: b, H: a } : { W: a, H: b };
  }

  geometry() {
    const size = this.printSize();
    if (!size || !this.up) return null;
    const { W, H } = size;
    const stage = $('stage');
    const k = Math.min((stage.clientWidth - 56) / W, (stage.clientHeight - 56) / H); // px per mm
    const b = Math.max(0, Math.min(this.s.border, Math.min(W, H) / 2 - 1));
    const aw = (W - 2 * b) * k, ah = (H - 2 * b) * k;
    const iw = this.up.width_px, ih = this.up.height_px;
    let s, left, top;
    if (this.s.mode === 'fill') {
      s = Math.max(aw / iw, ah / ih) * this.s.zoom;
      const dw = iw * s, dh = ih * s;
      left = Math.min(0, Math.max(aw - dw, aw / 2 - this.s.cx * dw));
      top = Math.min(0, Math.max(ah - dh, ah / 2 - this.s.cy * dh));
    } else {
      s = Math.min(aw / iw, ah / ih);
      left = (aw - iw * s) / 2; top = (ah - ih * s) / 2;
    }
    return { W, H, k, b, aw, ah, iw, ih, dw: iw * s, dh: ih * s, left, top };
  }

  update() {
    const s = this.s;
    if (this.sizesFor !== s.paper) this.fillSizes();
    $('paperSel').value = s.paper;
    $('sizeSel').value = s.sizeIdx === -1 ? 'custom' : String(s.sizeIdx);
    $('customRow').hidden = s.sizeIdx !== -1;
    if (s.sizeIdx === -1 && s.custom && document.activeElement !== $('customW') && document.activeElement !== $('customH')) {
      $('customW').value = s.custom[0] / 10; $('customH').value = s.custom[1] / 10;
    }
    $('borderSel').value = String(s.border);
    $('distanceSel').value = String(s.distance || 0);
    $('zoom').value = s.zoom;
    if (document.activeElement !== $('copies')) $('copies').value = s.copies;
    for (const id of ['orient', 'mode']) {
      for (const btn of $(id).querySelectorAll('button')) btn.classList.toggle('on', btn.dataset.v === s[id]);
    }
    const g = this.geometry();
    if (g) {
      $('paper').style.width = `${g.W * g.k}px`;
      $('paper').style.height = `${g.H * g.k}px`;
      Object.assign($('area').style, { left: `${g.b * g.k}px`, top: `${g.b * g.k}px`, width: `${g.aw}px`, height: `${g.ah}px` });
      $('area').classList.toggle('fit', s.mode !== 'fill');
      Object.assign($('photo').style, { width: `${g.dw}px`, height: `${g.dh}px`, transform: `translate(${g.left}px, ${g.top}px)` });
      if (s.mode === 'fill') {
        s.cx = (g.aw / 2 - g.left) / g.dw;
        s.cy = (g.ah / 2 - g.top) / g.dh;
        this.crop = { x: -g.left / g.dw, y: -g.top / g.dh, w: g.aw / g.dw, h: g.ah / g.dh };
        this.dpi = (this.crop.w * g.iw) / ((g.W - 2 * g.b) / 25.4);
      } else {
        this.crop = null;
        this.dpi = g.iw / ((g.dw / g.k) / 25.4);
      }
    }
    $('zoomRow').style.visibility = s.mode === 'fill' ? 'visible' : 'hidden';
    $('hint').textContent = s.mode === 'fill'
      ? 'Bild mit der Maus verschieben, mit dem Regler oder Mausrad zoomen.'
      : 'Das ganze Bild wird gedruckt. Wo das Seitenverhältnis nicht passt, bleibt das Papier weiss.';
    this.check(g);
    this.onChange && this.onChange(this);
  }

  check(g) {
    const C = this.C, out = [];
    let quality = '–', note = '';
    if (!g) out.push('Bitte eine Grösse angeben.');
    else {
      const paper = C.papers.find((p) => p.id === this.s.paper);
      const dpi = Math.round(this.dpi);
      const q = printQuality(C.quality, this.dpi, g.W, g.H, this.s.distance);
      if (q.level === 'bad') out.push(`Die Auflösung reicht für diese Grösse nicht (mindestens ${q.min} dpi). Kleiner wählen oder weniger zoomen.`);
      note = q.note;
      $('distanceSel').options[0].textContent = `üblich (ca. ${distanceText(q.usual)})`;
      quality = `<span class="${q.cls}">${q.word}</span> <span class="muted">(${dpi} dpi)</span>`;
      const top = paper.largest;
      if (top && (Math.min(g.W, g.H) > top[0] + 1 || Math.max(g.W, g.H) > top[1] + 1)) out.push(`Zu gross: ${paper.name} gibt es bis ${cm(top[0])} × ${cm(top[1])} cm.`);
      else if (Math.min(g.W, g.H) > paper.usable_width_mm) out.push(`Zu gross: höchstens ${cm(paper.usable_width_mm)} cm an der kurzen Seite.`);
      const lo = paper.min_size, hi = paper.max_size, a = Math.min(g.W, g.H), b = Math.max(g.W, g.H);
      if ((lo && (a < lo[0] - 1 || b < lo[1] - 1)) || (hi && (a > hi[0] + 1 || b > hi[1] + 1))) out.push(`Dieses Papier gibt es nur ${paper.range_text}.`);
      if (Math.min(g.W, g.H) < 50) out.push('Mindestens 5 cm an der kurzen Seite.');
      if (Math.max(g.W, g.H) > C.max_length_mm) out.push('Zu lang.');
      if (Math.min(g.W, g.H) - 2 * this.s.border < 20) out.push('Der weisse Rand ist zu breit für dieses Format.');
      $('factSize').textContent = `${cm(g.W)} × ${cm(g.H)} cm`;
      $('factArea').textContent = g.b ? `${cm(g.W - 2 * g.b)} × ${cm(g.H - 2 * g.b)} cm` : 'randlos';
    }
    $('factDpi').innerHTML = quality;
    $('dpiNote').textContent = note;
    $('dpiNote').hidden = !note;
    this.problems = out;
    $('warn').hidden = out.length === 0;
    $('warn').textContent = out.join(' ');
  }

  get ok() { return Boolean(this.up) && this.problems.length === 0; }

  state() { return JSON.parse(JSON.stringify(this.s)); }

  item() {
    const g = this.geometry();
    return { upload_id: this.up.upload_id, paper: this.s.paper, width_mm: g.W, height_mm: g.H,
             border_mm: g.b, fit: this.s.mode, crop: this.s.mode === 'fill' ? this.crop : null, copies: this.s.copies };
  }

  // Small picture of the print for the cart.
  thumb(maxPx = 240) {
    const g = this.geometry();
    const img = $('photo');
    const k = maxPx / Math.max(g.W, g.H);
    const c = document.createElement('canvas');
    c.width = Math.round(g.W * k); c.height = Math.round(g.H * k);
    const x = c.getContext('2d');
    x.fillStyle = '#fff'; x.fillRect(0, 0, c.width, c.height);
    const ax = g.b * k, ay = g.b * k, aw = (g.W - 2 * g.b) * k, ah = (g.H - 2 * g.b) * k;
    const nw = img.naturalWidth, nh = img.naturalHeight;
    if (this.s.mode === 'fill') {
      const cr = this.crop;
      x.drawImage(img, cr.x * nw, cr.y * nh, cr.w * nw, cr.h * nh, ax, ay, aw, ah);
    } else {
      const sc = Math.min(aw / nw, ah / nh);
      x.drawImage(img, ax + (aw - nw * sc) / 2, ay + (ah - nh * sc) / 2, nw * sc, nh * sc);
    }
    return c.toDataURL('image/jpeg', 0.8);
  }
}
