/* AetherClient - ventana flotante de Champ Select. Lee el estado del LCU a traves de ChampSelectAPI
   (pywebview, sin HTTP). Se consulta cada 500 ms y solo se repinta lo que cambia. */
(function () {
  'use strict';
  const { el, call, S, champIcon, itemIcon, spellIcon, toast, copyText, mmss } = window.AE;
  const root = document.getElementById('cs');
  const sig = { idle: null, teams: null, bans: null, build: null, head: null };
  let last = null;
  let timerEl = null, statusEl = null, leftEl = null, rightEl = null, centerEl = null, bansEl = null;

  const nameOf = (id) => S.champions[String(id)] || (id ? '#' + id : '—');

  function frame() {
    timerEl = el('span', { class: 'cs-timer' });
    statusEl = el('span', { class: 'st', text: 'Esperando al cliente de League…' });
    leftEl = el('div', { class: 'cs-col' });
    rightEl = el('div', { class: 'cs-col' });
    centerEl = el('div', { class: 'cs-col' });
    bansEl = el('div', { class: 'cs-bans' });
    root.replaceChildren(
      el('div', { class: 'cs-head' }, statusEl, timerEl),
      el('div', { class: 'cs-cols' }, leftEl, centerEl, rightEl),
      bansEl);
  }

  function teamBlock(title, slots) {
    return [el('div', { class: 'eyebrow', style: 'margin:4px 2px 2px', text: title }),
      ...slots.map((s) => {
        const flag = s.in_progress ? (s.action === 'ban' ? ' · BAN AHORA' : ' · PICK AHORA') : '';
        return el('div', { class: 'slot ' + (s.me ? 'me' : '') },
          champIcon(s.champion_id, 'ico lg', ''),
          el('div', { style: 'min-width:0' },
            el('div', { class: 'nm', text: `${s.role || '—'} · ${s.summoner || ''}` }),
            el('div', { class: 'ch ' + (flag ? 'now' : ''), text: nameOf(s.champion_id) + flag })),
          s.ban_id ? champIcon(s.ban_id, 'ico sm', '') : null);
      })];
  }

  function banGroup(title, ids) {
    return el('div', {}, el('div', { class: 'eyebrow', text: title }),
      el('div', { class: 'strip' }, ids.length ? ids.map((i) => champIcon(i, 'ico sm', '')) : el('span', { class: 'muted', text: '—' })));
  }

  function idle(phase) {
    if (sig.idle === phase) return;
    Object.assign(sig, { idle: phase, teams: null, bans: null, build: null });
    leftEl.replaceChildren(); rightEl.replaceChildren(); bansEl.replaceChildren();
    centerEl.replaceChildren(el('div', { class: 'empty', style: 'margin-top:60px' },
      phase && phase !== 'no-client' ? 'Entra en champ select y verás aquí tu build, los equipos y los baneos.' : 'No se detecta el cliente de League.'));
  }

  function seg(items, current, onPick) {
    return el('div', { class: 'segment', style: 'margin:6px 0' }, items.map(([v, l]) =>
      el('button', { class: v === current ? 'on' : '', text: l, onclick: () => onPick(v) })));
  }

  async function pick(role, type) {
    await call('select_build', last.me.champion_id, role, type);
    sig.build = null; poll();
  }

  function buildPane(b, me) {
    if (b.state === 'no_champion') return el('div', { class: 'empty', text: 'Pasa el ratón sobre un campeón para ver su build.' });
    const head = el('div', { style: 'font-size:18px;font-weight:700;margin:2px 2px 8px', text: nameOf(b.champion_id).toUpperCase() });
    if (b.state === 'no_builds') return el('div', {}, head, el('div', { class: 'empty', text: 'No hay builds guardadas para este campeón en champion_builds.json.' }));
    const rows = [];
    const itemRow = (label, ids, big) => (ids.length ? el('div', { class: 'build-row' }, el('span', { class: 'eyebrow', text: label }),
      el('div', { class: 'items-row' }, ids.map((i) => itemIcon(i, big ? 'ico' : 'ico sm')))) : null);
    const stats = [b.wr ? `WR ${b.wr}` : '', b.pr ? `PR ${b.pr}` : ''].filter(Boolean).join(' · ');
    rows.push(head);
    if (b.roles.length > 1) rows.push(seg(b.roles.map((r) => [r, r]), b.role, (r) => pick(r, null)));
    if (b.variants.length > 1) rows.push(seg(b.variants.map((v) => [v.type, v.label]), b.type, (t) => pick(b.role, t)));
    rows.push(el('div', { class: 'card' },
      el('div', { style: 'font-weight:700;font-size:14px', text: b.name }),
      el('div', { style: 'color:var(--accent-2);font-size:11px', text: [b.role, b.tier, b.archetype].filter(Boolean).join(' · ') }),
      stats ? el('div', { class: 'muted mono', style: 'margin:3px 0', text: stats }) : null,
      el('div', { class: 'build-row' }, el('span', { class: 'eyebrow', text: 'Spells' }),
        el('div', { class: 'items-row' }, b.spells.map((s) => el('span', { class: 'row', style: 'gap:5px' }, spellIcon(s.id, 'ico sm'), el('span', { class: 'spell', text: s.name }))))),
      itemRow('Inicio', b.starting, false), itemRow('Core', b.core, true), itemRow('Situa', b.situational, false),
      b.skill_order ? el('div', { class: 'muted', style: 'margin-top:6px', text: 'Habilidades: ' + b.skill_order }) : null,
      el('div', { class: 'row', style: 'margin-top:12px' },
        el('button', { class: 'btn primary', text: 'Aplicar Build', onclick: async (e) => {
          const r = await call('apply_build', b.champion_id, b.role, b.type);
          toast(r.message || (r.ok ? 'Aplicando build…' : 'No se pudo aplicar.'), r.ok ? 'ok' : 'err');
        } }),
        el('button', { class: 'btn', text: 'Copiar Ítems', onclick: async () => {
          const r = await call('copy_items', b.champion_id, b.role, b.type);
          const ok = r.ok && (await copyText(r.text));
          toast(ok ? 'Ítems copiados al portapapeles.' : 'No se pudieron copiar.', ok ? 'ok' : 'err');
        } }))));
    rows.push(...matchupBlocks(b));
    return el('div', {}, rows);
  }

  /* Matchups reales (rival + WR del campeon contra el). Nunca se rellena con el campeon propio: si no hay datos
     validos se muestra el estado vacio. */
  const EMPTY_MATCHUPS = 'Sin datos de matchups aún — actualiza builds';
  function matchupList(title, entries, own, kind) {
    const valid = (Array.isArray(entries) ? entries : []).filter((m) => m && Number(m.id) > 0 && Number(m.id) !== Number(own) && Number.isFinite(Number(m.wr)));
    if (!valid.length) return null;
    return el('div', { class: 'mu-block' }, el('div', { class: 'eyebrow', text: title }),
      el('div', { class: 'mu-strip' }, valid.map((m) => {
        const nm = m.name || nameOf(m.id);
        const games = Number(m.games) > 0 ? ` · ${Number(m.games).toLocaleString('es-ES')} partidas` : '';
        return el('div', { class: 'mu-item', title: `${nm} — tu WR contra él: ${Number(m.wr).toFixed(1)}%${games}` },
          champIcon(m.id, 'ico sm', ''), el('span', { class: 'mu-wr ' + kind, text: Number(m.wr).toFixed(1) + '%' }));
      })));
  }
  function matchupBlocks(b) {
    const weak = matchupList('DÉBIL CONTRA', b.weak_against, b.champion_id, 'dn');
    const strong = matchupList('FUERTE CONTRA', b.strong_against, b.champion_id, 'up');
    return weak || strong ? [weak, strong].filter(Boolean) : [el('div', { class: 'mu-empty', text: EMPTY_MATCHUPS })];
  }

  function render(st) {
    last = st;
    const head = JSON.stringify([st.status, st.phase]);
    if (sig.head !== head) { sig.head = head; statusEl.textContent = st.status; }
    timerEl.textContent = st.active && st.timer ? st.timer + 's' : '';
    if (!st.active) { idle(st.phase); return; }
    sig.idle = 'champ-select';
    const teams = JSON.stringify([st.ally, st.enemy]);
    if (sig.teams !== teams) { sig.teams = teams; leftEl.replaceChildren(...teamBlock('TU EQUIPO', st.ally)); rightEl.replaceChildren(...teamBlock('ENEMIGO', st.enemy)); }
    const bans = JSON.stringify(st.bans);
    if (sig.bans !== bans) { sig.bans = bans; bansEl.replaceChildren(banGroup('BANEOS TUYOS', st.bans.mine), banGroup('BANEOS ENEMIGOS', st.bans.theirs), banGroup('SUGERIDOS', st.bans.suggested)); }
    const build = JSON.stringify(st.build);
    if (sig.build !== build) { sig.build = build; centerEl.replaceChildren(buildPane(st.build, st.me)); }
  }

  let busy = false;
  async function poll() {
    if (busy) return;
    busy = true;
    try { const st = await call('get_state'); if (st.ok) render(st); } finally { busy = false; }
  }

  document.getElementById('win-min').onclick = () => call('minimize');
  document.getElementById('win-close').onclick = () => call('close');
  window.AE.bindDrag(document.querySelector('.titlebar'), 'champ_select');   // arrastre nativo (sigue funcionando tras perder el foco)
  document.addEventListener('contextmenu', (e) => e.preventDefault());
  document.addEventListener('static-ready', () => { Object.assign(sig, { teams: null, bans: null, build: null }); if (last) render(last); });
  frame();
  window.AE.loadStatic();
  poll();
  setInterval(poll, 500);
})();
