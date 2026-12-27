// Crop editor for one print, in a dialog. Used by the events page of the admin and by «Einlesen» on
// the printer PC (served there as /crop.js), so it needs nothing else. The shop has its own (editor.js).
//
// A look = {cx, cy, zoom}: centre of the picture shown (0..1) and zoom (1 = as much as fits). It stays
// valid when the size or the border changes; cropFor turns it into the crop {x, y, w, h} of the print.
window.Crop = (() => {
  'use strict';
  const MAX_ZOOM = 4;
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
  const attr = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  // Largest part (fractions of the picture) with the shape of the picture area aw x ah.
  function whole(pw, ph, aw, ah) {
    const r = aw / ah;
    return pw / ph > r ? [(ph * r) / pw, 1] : [1, pw / r / ph];
  }
  function cropFor(look, pw, ph, aw, ah) {
    const [bw, bh] = whole(pw, ph, aw, ah), z = clamp(look?.zoom || 1, 1, MAX_ZOOM), w = bw / z, h = bh / z;
    return { x: clamp((look?.cx ?? 0.5) - w / 2, 0, 1 - w), y: clamp((look?.cy ?? 0.5) - h / 2, 0, 1 - h), w, h };
  }
  function lookOf(crop, pw, ph, aw, ah) {
    if (!crop) return { cx: 0.5, cy: 0.5, zoom: 1 };
    const [bw, bh] = whole(pw, ph, aw, ah);
    return { cx: crop.x + crop.w / 2, cy: crop.y + crop.h / 2, zoom: clamp(Math.max(bw / crop.w, bh / crop.h), 1, MAX_ZOOM) };
  }

  // SVG content of a print (mm) exactly as it is printed: white paper, border, chosen part.
  // it: {w, h, border_mm, fit, crop}, photo: {px_w, px_h}
  function content(src, it, photo) {
    const b = Number(it.border_mm) || 0, pw = photo.px_w, ph = photo.px_h, c = it.crop || { x: 0, y: 0, w: 1, h: 1 };
    return `<rect width="${it.w}" height="${it.h}" fill="#fff"/><svg x="${b}" y="${b}" width="${it.w - 2 * b}" height="${it.h - 2 * b}"
      viewBox="${c.x * pw} ${c.y * ph} ${c.w * pw} ${c.h * ph}" preserveAspectRatio="xMidYMid ${it.fit === 'fit' ? 'meet' : 'slice'}" overflow="hidden"><image
      href="${attr(src)}" width="${pw}" height="${ph}" preserveAspectRatio="none"/></svg>`;
  }
  const picture = (src, it, photo) => `<svg class="print" viewBox="0 0 ${it.w} ${it.h}" role="img" aria-label="So wird gedruckt">${content(src, it, photo)}</svg>`;

  const CSS = `.crop-dlg { border: 0; border-radius: 14px; padding: 18px; width: min(680px, calc(100vw - 24px)); max-height: calc(100vh - 24px); color: inherit; font: inherit; }
    .crop-dlg::backdrop { background: rgba(28,28,26,.55); }
    .crop-dlg h2 { margin: 0 0 10px; font-size: 17px; overflow-wrap: anywhere; }
    .crop-stage { background: #e6e2d9; border-radius: 10px; height: min(54vh, 460px); display: grid; place-items: center; overflow: hidden; }
    .crop-paper { position: relative; background: #fff; box-shadow: 0 6px 20px rgba(0,0,0,.2); }
    .crop-area { position: absolute; overflow: hidden; cursor: grab; touch-action: none; }
    .crop-area:focus-visible { outline: 3px solid #2f4a3f; }
    .crop-area.drag { cursor: grabbing; }
    .crop-area img { position: absolute; max-width: none; user-select: none; -webkit-user-drag: none; pointer-events: none; }
    .crop-row { display: flex; flex-wrap: wrap; gap: 10px 14px; align-items: center; margin-top: 12px; font-size: 14px; }
    .crop-row input { flex: 1; min-width: 120px; accent-color: #2f4a3f; }
    .crop-row .end { margin-left: auto; display: flex; gap: 8px; }`;

  // Opens the dialog. o: {src, title, photo: {px_w, px_h}, w, h, border_mm, look, judge(dpi, w, h) -> [class, text]}
  // Resolves to {look, crop, w, h} (w and h swapped if turned) or null when cancelled.
  function open(o) {
    if (!document.getElementById('cropCss')) {
      document.head.insertAdjacentHTML('beforeend', `<style id="cropCss">${CSS}</style>`);
    }
    const { px_w: pw, px_h: ph } = o.photo, b = Number(o.border_mm) || 0;
    const look = { cx: 0.5, cy: 0.5, zoom: 1, ...o.look };
    let { w, h } = o, crop;
    const d = document.createElement('dialog');
    d.className = 'crop-dlg';
    d.innerHTML = `<h2>${attr(o.title)}</h2>
      <div class="crop-stage"><div class="crop-paper"><div class="crop-area" tabindex="0" role="group"
        aria-label="Ausschnitt: mit der Maus oder den Pfeiltasten verschieben, mit Plus und Minus zoomen"><img src="${attr(o.src)}" alt="" draggable="false"></div></div></div>
      <div class="crop-row"><label for="cropZoom">Zoom</label><input id="cropZoom" type="range" min="1" max="${MAX_ZOOM}" step="0.01">
        <button type="button" class="link" data-a="centre">Zentrieren</button>
        ${w === h ? '' : '<button type="button" class="link" data-a="turn">Hoch-/Querformat wechseln</button>'}</div>
      <div class="crop-row"><span data-q role="status"></span><span class="end"><button type="button" class="btn" data-a="cancel">Abbrechen</button>
        <button type="button" class="btn primary" data-a="ok">Übernehmen</button></span></div>`;
    document.body.append(d);
    const stage = d.querySelector('.crop-stage'), paper = d.querySelector('.crop-paper'), area = d.querySelector('.crop-area');
    const img = d.querySelector('img'), zoom = d.querySelector('input'), info = d.querySelector('[data-q]');

    function draw() {
      const iw = w - 2 * b, ih = h - 2 * b;
      crop = cropFor(look, pw, ph, iw, ih);
      look.cx = crop.x + crop.w / 2; look.cy = crop.y + crop.h / 2;        // stay inside the picture
      const k = Math.min((stage.clientWidth - 32) / w, (stage.clientHeight - 32) / h);
      Object.assign(paper.style, { width: `${w * k}px`, height: `${h * k}px` });
      Object.assign(area.style, { left: `${b * k}px`, top: `${b * k}px`, width: `${iw * k}px`, height: `${ih * k}px` });
      const dw = (iw * k) / crop.w, dh = (ih * k) / crop.h;
      Object.assign(img.style, { width: `${dw}px`, height: `${dh}px`, left: `${-crop.x * dw}px`, top: `${-crop.y * dh}px` });
      zoom.value = look.zoom;
      const [cls, text] = o.judge(Math.min((pw * crop.w) / (iw / 25.4), (ph * crop.h) / (ih / 25.4)), w, h);
      info.className = cls;
      info.textContent = `${w / 10} × ${h / 10} cm · ${text}`;
      return { dw, dh };
    }
    const setZoom = (z) => { look.zoom = clamp(z, 1, MAX_ZOOM); draw(); };
    let from = null;
    area.onpointerdown = (e) => { area.setPointerCapture(e.pointerId); area.classList.add('drag'); from = { x: e.clientX, y: e.clientY, ...look }; };
    area.onpointermove = (e) => {
      if (!from) return;
      const { dw, dh } = draw();
      look.cx = from.cx - (e.clientX - from.x) / dw; look.cy = from.cy - (e.clientY - from.y) / dh;
      draw();
    };
    area.onpointerup = area.onpointercancel = () => { from = null; area.classList.remove('drag'); };
    area.addEventListener('wheel', (e) => { e.preventDefault(); setZoom(look.zoom * Math.exp(-e.deltaY * 0.0015)); }, { passive: false });
    area.onkeydown = (e) => {
      const move = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key];
      if (move) { look.cx += move[0] * 0.01; look.cy += move[1] * 0.01; draw(); }
      else if (e.key === '+' || e.key === '-') setZoom(look.zoom * (e.key === '+' ? 1.05 : 1 / 1.05));
      else return;
      e.preventDefault(); e.stopPropagation();
    };
    zoom.oninput = () => setZoom(Number(zoom.value));
    window.addEventListener('resize', draw);
    return new Promise((resolve) => {
      let result = null;
      d.onclick = (e) => {
        const a = e.target.dataset.a;
        if (a === 'centre') { Object.assign(look, { cx: 0.5, cy: 0.5, zoom: 1 }); draw(); }
        else if (a === 'turn') { [w, h] = [h, w]; draw(); }
        else if (a === 'cancel') d.close();
        else if (a === 'ok') { result = { look: { ...look }, crop, w, h }; d.close(); }
      };
      d.onclose = () => { window.removeEventListener('resize', draw); d.remove(); resolve(result); };
      d.showModal();
      area.focus({ preventScroll: true });
      draw();
    });
  }
  return { cropFor, lookOf, content, picture, open };
})();
