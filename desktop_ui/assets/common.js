/* Utilidades compartidas por index.html y champ_select.html. Sin dependencias, sin CDN de scripts.
   Todo el texto dinamico entra con textContent (nombres de invocador, errores, etc.: nada va por innerHTML). */
(function () {
  'use strict';

  function el(tag, props, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v == null || v === false) continue;
      if (k === 'class') n.className = v;
      else if (k === 'text') n.textContent = v;
      else if (k.startsWith('on') && typeof v === 'function') n.addEventListener(k.slice(2), v);
      else if (k === 'value') n.value = v;
      else if (k === 'checked') n.checked = !!v;
      else if (k === 'disabled') n.disabled = !!v;
      else n.setAttribute(k, v === true ? '' : v);
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid == null || kid === false) continue;
      n.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
    }
    return n;
  }

  /* ---- puente con Python ---- */
  const ready = new Promise((resolve) => {
    if (window.pywebview && window.pywebview.api) resolve();
    else window.addEventListener('pywebviewready', () => resolve(), { once: true });
  });

  async function call(name, ...args) {
    await ready;
    try {
      const fn = window.pywebview.api[name];
      if (typeof fn !== 'function') return { ok: false, error: 'missing_api', message: name };
      const r = await fn(...args);
      return r && typeof r === 'object' ? r : { ok: true, value: r };
    } catch (e) {
      return { ok: false, error: 'bridge', message: String(e && e.message || e) };
    }
  }

  /* ---- Data Dragon (iconos desde el CDN publico de Riot; si no hay red el icono se oculta) ---- */
  const CDN = 'https://ddragon.leagueoflegends.com/cdn/';
  const S = { ddragon: '14.23.1', champions: {}, spells: {}, spellNames: {}, loaded: false };

  async function loadStatic() {
    const r = await call('get_static');
    if (r.ok) {
      S.ddragon = r.ddragon || S.ddragon;
      S.champions = r.champions || {};
      S.spells = r.spells || {};
      S.spellNames = r.spell_names || {};
    }
    S.loaded = true;
    document.dispatchEvent(new CustomEvent('static-ready'));
  }

  function img(url, cls, alt) {
    const i = el('img', { class: cls || 'ico', alt: alt || '', draggable: 'false' });
    i.addEventListener('error', () => i.replaceWith(blank(cls)), { once: true });   // sin red: queda el recuadro vacio
    i.src = url;
    return i;
  }
  function blank(cls) { return el('span', { class: cls || 'ico' }); }
  const champKey = (id, fallback) => S.champions[String(id)] || fallback || '';

  function champIcon(id, cls, fallbackName) {
    const key = champKey(id, fallbackName);
    if (!id && !key) return blank(cls);
    return key ? img(`${CDN}${S.ddragon}/img/champion/${encodeURIComponent(key)}.png`, cls, key) : blank(cls);
  }
  const itemIcon = (id, cls) => (id > 0 ? img(`${CDN}${S.ddragon}/img/item/${id}.png`, cls || 'ico sm', '') : blank(cls || 'ico sm'));
  function spellIcon(id, cls) {
    const key = S.spells[String(id)];
    return key ? img(`${CDN}${S.ddragon}/img/spell/${encodeURIComponent(key)}.png`, cls || 'ico sm', '') : blank(cls || 'ico sm');
  }
  const profileIcon = (id, cls) => (id > 0 ? img(`${CDN}${S.ddragon}/img/profileicon/${id}.png`, cls, '') : blank(cls));

  /* ---- varios ---- */
  function toast(message, kind) {
    let box = document.querySelector('.toasts');
    if (!box) { box = el('div', { class: 'toasts' }); document.body.append(box); }
    const t = el('div', { class: 'toast ' + (kind || ''), text: message });
    box.append(t);
    setTimeout(() => t.remove(), 4200);
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (_) {
      const ta = el('textarea', { style: 'position:fixed;opacity:0;left:-999px' });
      ta.value = text;
      document.body.append(ta);
      ta.select();
      let ok = false;
      try { ok = document.execCommand('copy'); } catch (_) { /* sin permiso */ }
      ta.remove();
      return ok;
    }
  }

  function ago(ms) {
    if (!ms) return '';
    const s = Math.max(0, (Date.now() - ms) / 1000);
    if (s < 3600) return `hace ${Math.max(1, Math.round(s / 60))} min`;
    if (s < 86400) return `hace ${Math.round(s / 3600)} h`;
    return `hace ${Math.round(s / 86400)} d`;
  }
  const mmss = (sec) => `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, '0')}`;

  /* ---- arrastre de ventanas sin bordes ----
     pywebview-drag-region deja de arrastrar cuando la ventana pierde el foco; en su lugar, el mousedown (boton izquierdo, fuera
     de botones/campos) de la barra superior pide a Python el arrastre nativo de Windows (ReleaseCapture + WM_NCLBUTTONDOWN). */
  const NO_DRAG = 'button, input, select, textarea, a, label, [role=button], .nodrag';
  function bindDrag(bar, windowName) {
    if (!bar) return;
    bar.addEventListener('mousedown', (e) => {
      if (e.button !== 0 || e.target.closest(NO_DRAG)) return;
      e.preventDefault();
      call('start_window_drag', windowName);
    });
  }

  window.AE = { el, call, ready, S, loadStatic, img, blank, champKey, champIcon, itemIcon, spellIcon, profileIcon, toast, copyText, ago, mmss, bindDrag };
})();
