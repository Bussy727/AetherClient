/* AetherClient - ventana principal. Toda la logica de negocio vive en Python (desktop_ui/bridge.py);
   aqui solo se pinta y se filtra en cliente. */
(function () {
  'use strict';
  const { el, call, S, champIcon, itemIcon, profileIcon, toast, copyText, ago, mmss } = window.AE;
  const $ = (id) => document.getElementById(id);

  const A = {
    view: 'accounts', status: {}, platforms: [], games: [], settings: {}, boot: null,
    accounts: [], editing: null,
    tracker: { res: null, queue: 'all', lane: 'all', lpQueue: 'soloq', platform: '', loading: false, riotId: '' },
    tier: { role: 'MID', minPr: 0, sort: 'tier', dir: -1, q: '', rows: null, meta: null },
  };

  /* ================= splash de arranque =================
     La coreografia visual es CSS puro (index.html/styles.css); aqui solo se sincroniza con los hitos REALES de init():
     lcu (esperando bridge/bootstrap) -> vault (bootstrap ok, estado de la boveda/desbloqueo) -> ready (vista inicial pintada).
     Las etiquetas respetan un dwell minimo para ser legibles; la salida llega a los 4.1 s (fundido hasta 4.5 s) o al estar listo (lo que ocurra despues). */
  const Splash = (() => {
    const root = $('splash');
    const noop = { stage() {}, fail() {}, setVersion() {} };
    if (!root) return noop;
    const RM = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
    const T_LABELS = RM ? 80 : 1500, DWELL = RM ? 60 : 700, T_EXIT = RM ? 400 : 4100, T_MAX = 11000;
    const STAGES = [['Conectando LCU...', 0.3], ['Verificando bóveda...', 0.72], ['Sistema listo', 1]];
    const NAMES = { lcu: 0, vault: 1, ready: 2 };
    const label = $('sp-label'), fill = $('sp-fill');
    const t0 = performance.now();
    const now = () => performance.now() - t0;
    let reached = -1, shown = -1, lastAt = T_LABELS - DWELL, exiting = false, pumpT = 0;

    function exit(fast) {
      if (exiting) return;
      exiting = true;
      clearTimeout(pumpT);
      document.removeEventListener('keydown', onKey);
      document.body.classList.add('enter');                       // micro-animacion de entrada de los paneles
      root.classList.add('out');
      if (fast) root.classList.add('fast');
      let gone = false;
      const remove = () => { if (gone) return; gone = true; root.remove(); setTimeout(() => document.body.classList.remove('enter'), 900); };
      root.addEventListener('transitionend', (e) => { if (e.target === root && e.propertyName === 'opacity') remove(); });
      setTimeout(remove, fast ? 320 : 700);                       // red de seguridad si transitionend no llega
    }
    function onKey(e) { if (e.key === 'Escape') exit(true); }

    function pump() {
      clearTimeout(pumpT);
      if (exiting || shown >= reached) return;
      const wait = Math.max(T_LABELS, lastAt + DWELL) - now();
      if (wait > 8) { pumpT = setTimeout(pump, wait); return; }
      shown += 1; lastAt = now();
      label.textContent = STAGES[shown][0];
      if (label.animate) label.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 160, easing: 'ease-out' });
      fill.style.transform = 'scaleX(' + STAGES[shown][1] + ')';
      if (shown === STAGES.length - 1) pumpT = setTimeout(() => exit(false), Math.max(T_EXIT - now(), 200));
      else pump();
    }
    root.addEventListener('click', () => exit(true));
    document.addEventListener('keydown', onKey);
    setTimeout(() => exit(false), T_MAX);                         // tope: nunca deja la app tapada
    return {
      stage(name) { const i = NAMES[name]; if (i > reached) { reached = i; pump(); } },
      fail() { exit(true); },
      setVersion(v) { const s = $('sp-sub'); if (s && v) s.textContent = 'v' + v + ' // CORE SYSTEM'; },
    };
  })();

  /* ================= overlays ================= */
  function openModal(node, { dismissible = true } = {}) {
    const ov = el('div', { class: 'overlay', onmousedown: (e) => { if (dismissible && e.target === ov) close(); } }, node);
    $('overlay-root').append(ov);
    const close = () => ov.remove();
    const first = node.querySelector('input,select,button.primary');
    if (first) setTimeout(() => first.focus(), 30);
    return { close, ov };
  }

  function confirmDialog({ title, text, ok = 'Aceptar', danger = false }) {
    return new Promise((resolve) => {
      let m;
      const done = (v) => { m.close(); resolve(v); };
      m = openModal(el('div', { class: 'modal' },
        el('h3', { text: title }), el('div', { class: 'sub', text: text }),
        el('div', { class: 'actions' },
          el('button', { class: 'btn', text: 'Cancelar', onclick: () => done(false) }),
          el('button', { class: 'btn ' + (danger ? 'danger' : 'primary'), text: ok, onclick: () => done(true) }))));
    });
  }

  /* Formulario modal generico: fields = [{name,label,type,placeholder,value,options}] -> {values} | null */
  function formDialog({ title, text, fields, ok = 'Guardar', validate }) {
    return new Promise((resolve) => {
      const err = el('div', { class: 'err' });
      const inputs = {};
      const form = el('div', { class: 'form' });
      for (const f of fields) {
        const ctl = f.options
          ? el('select', {}, f.options.map((o) => el('option', { value: o.value, text: o.label, selected: o.value === f.value })))
          : el('input', { type: f.type || 'text', placeholder: f.placeholder || '', value: f.value || '', autocomplete: 'off' });
        inputs[f.name] = ctl;
        form.append(el('label', { class: 'field' }, el('span', { text: f.label }), ctl));
      }
      let m;
      const submit = async () => {
        const values = Object.fromEntries(Object.entries(inputs).map(([k, c]) => [k, c.value]));
        const msg = validate ? await validate(values) : null;
        if (msg) { err.textContent = msg; return; }
        m.close(); resolve(values);
      };
      form.addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
      m = openModal(el('div', { class: 'modal' },
        el('h3', { text: title }), text ? el('div', { class: 'sub', text }) : null, form, err,
        el('div', { class: 'actions' },
          el('button', { class: 'btn', text: 'Cancelar', onclick: () => { m.close(); resolve(null); } }),
          el('button', { class: 'btn primary', text: ok, onclick: submit }))));
    });
  }

  /* ================= puerta: crear / desbloquear boveda ================= */
  function gateModal(node) { return openModal(node, { dismissible: false }); }

  async function runGate(boot) {
    if (boot.vault === 'unlocked') return;
    if (boot.vault === 'setup') return gateSetup(boot);
    if (boot.vault === 'password') return gateUnlock(boot);
    if (boot.vault === 'windows_failed') return gateWindowsFailed();
    return gateCorrupt();
  }

  function gateSetup(boot) {
    return new Promise((resolve) => {
      let m;
      const finish = async (r) => {
        m.close();
        if (r.migrated_legacy) {
          const del = await confirmDialog({
            title: 'Cuentas migradas',
            text: 'Las cuentas del archivo antiguo accounts.json se han guardado cifradas. ¿Borrar el archivo en texto plano?',
            ok: 'Borrar archivo', danger: true,
          });
          if (del) await call('remove_legacy_accounts');
        }
        resolve();
      };
      const choose = (mode) => {
        if (mode === 'windows') {
          call('setup_vault', 'windows').then((r) => (r.ok ? finish(r) : toast(r.message || 'No se pudo configurar la protección.', 'err')));
          return;
        }
        m.close();
        formDialog({
          title: 'Crea tu contraseña maestra',
          text: `Mínimo ${boot.min_password} caracteres. Si la olvidas, tendrás que borrar los datos guardados.`,
          fields: [{ name: 'a', label: 'Contraseña', type: 'password' }, { name: 'b', label: 'Repetir contraseña', type: 'password' }],
          ok: 'Crear',
          validate: async (v) => {
            if (v.a !== v.b) return 'Las contraseñas no coinciden.';
            const r = await call('setup_vault', 'password', v.a);
            if (!r.ok) return r.message || 'No se pudo configurar la protección.';
            v._r = r; return null;
          },
        }).then((v) => (v ? finish({ migrated_legacy: v._r && v._r.migrated_legacy }) : gateSetup(boot).then(resolve)));
      };
      const opts = [];
      if (boot.windows_protection) {
        opts.push(el('button', { onclick: () => choose('windows') }, el('b', { text: 'Protección de Windows (recomendada)' }),
          el('small', { text: 'Cifrado ligado a tu usuario de Windows. Sin contraseña que recordar.' })));
      }
      opts.push(el('button', { onclick: () => choose('password') }, el('b', { text: 'Contraseña maestra' }),
        el('small', { text: 'Se te pedirá cada vez que abras AetherClient.' })));
      m = gateModal(el('div', { class: 'modal' }, el('h3', { text: 'Protege tus cuentas' }),
        el('div', { class: 'sub', text: 'Tus cuentas se guardan cifradas en este equipo. Elige cómo protegerlas.' }),
        el('div', { class: 'choice' }, opts)));
    });
  }

  function gateUnlock() {
    return new Promise((resolve) => {
      const pw = el('input', { type: 'password', placeholder: 'Contraseña maestra', autocomplete: 'off' });
      const err = el('div', { class: 'err' });
      let m;
      const go = async () => {
        if (!pw.value) return;
        err.textContent = '';
        const r = await call('unlock', pw.value);
        if (r.ok) { pw.value = ''; m.close(); resolve(); } else { err.textContent = r.error === 'wrong_password' ? 'Contraseña incorrecta.' : 'No se pudo abrir el archivo de cuentas.'; pw.select(); }
      };
      pw.addEventListener('keydown', (e) => { if (e.key === 'Enter') go(); });
      m = gateModal(el('div', { class: 'modal' }, el('h3', { text: 'Desbloquear cuentas' }),
        el('div', { class: 'sub', text: 'Introduce tu contraseña maestra.' }),
        el('div', { class: 'form' }, pw), err,
        el('div', { class: 'actions' },
          el('button', { class: 'btn danger sm', text: 'Olvidé la contraseña', onclick: async () => { if (await eraseFlow()) return; } }),
          el('button', { class: 'btn', text: 'Salir', onclick: () => call('close') }),
          el('button', { class: 'btn primary', text: 'Desbloquear', onclick: go }))));
    });
  }

  function gateWindowsFailed() {
    return new Promise((resolve) => {
      let m;
      const err = el('div', { class: 'err' });
      m = gateModal(el('div', { class: 'modal' }, el('h3', { text: 'No se pudieron abrir las cuentas' }),
        el('div', { class: 'sub', text: 'La protección de Windows no se pudo abrir (¿otro usuario de Windows o el archivo cambió de equipo?).' }), err,
        el('div', { class: 'actions' },
          el('button', { class: 'btn danger sm', text: 'Borrar datos guardados', onclick: () => eraseFlow() }),
          el('button', { class: 'btn', text: 'Salir', onclick: () => call('close') }),
          el('button', { class: 'btn primary', text: 'Reintentar', onclick: async () => { const r = await call('retry_windows_unlock'); if (r.ok) { m.close(); resolve(); } else err.textContent = 'Sigue sin abrirse.'; } }))));
    });
  }

  function gateCorrupt() {
    return new Promise(() => {
      gateModal(el('div', { class: 'modal' }, el('h3', { text: 'Archivo de cuentas ilegible' }),
        el('div', { class: 'sub', text: 'accounts.enc no se puede leer. Restaura una copia o borra los datos guardados.' }),
        el('div', { class: 'actions' },
          el('button', { class: 'btn danger sm', text: 'Borrar datos guardados', onclick: () => eraseFlow() }),
          el('button', { class: 'btn', text: 'Salir', onclick: () => call('close') }))));
    });
  }

  async function eraseFlow() {
    const info = await call('get_settings');
    const word = info.erase_word || 'BORRAR';
    const v = await formDialog({
      title: 'Borrar todos los datos',
      text: `Esto borra tus cuentas, la contraseña maestra, los ajustes y el registro. No se puede deshacer. Escribe ${word} para confirmar.`,
      fields: [{ name: 'w', label: 'Confirmación', placeholder: word }], ok: 'Borrar todo',
      validate: async (x) => ((x.w || '').trim().toUpperCase() === word.toUpperCase() ? null : `Escribe ${word}.`),
    });
    if (!v) return false;
    const r = await call('erase_all', v.w);
    if (!r.ok) toast('No se pudo borrar todo; revisa los permisos de la carpeta.', 'err');
    return true;
  }

  /* ================= barra superior / dock ================= */
  const PHASE = { 'champ-select': 'CHAMP SELECT', lobby: 'LOBBY', matchmaking: 'EN COLA', 'ready-check': 'PARTIDA ENCONTRADA',
    'in-progress': 'EN PARTIDA', 'reconnect': 'RECONECTAR', 'end-of-game': 'FIN DE PARTIDA', none: 'CLIENTE LISTO' };

  async function pollStatus() {
    const s = await call('get_status');
    if (!s.ok) return;
    A.status = s;
    const riot = $('chip-riot'), lol = $('chip-lol');
    riot.className = 'chip ' + (s.riot_running ? 'on' : '');
    riot.lastChild.textContent = s.riot_running ? 'RIOT · ABIERTO' : 'RIOT · CERRADO';
    const connected = s.phase && s.phase !== 'no-client';
    lol.className = 'chip ' + (connected ? 'on' : (s.lcu_started ? 'warn' : ''));
    lol.lastChild.textContent = connected ? 'LOL · ' + (PHASE[s.phase] || String(s.phase).toUpperCase())
      : (s.lcu_started ? 'LOL · SIN CLIENTE' : 'LOL · —');
    $('dock-txt').textContent = s.text || (s.tracker_only ? 'Modo solo tracker: sin automatización de entrada.' : 'Listo.');
    $('dock').classList.toggle('busy', !!s.busy);
    $('dock-spin').classList.toggle('hidden', !s.busy);
    const cancel = $('dock-cancel');
    cancel.classList.toggle('hidden', !s.cancellable);
    cancel.disabled = !!s.cancelling;
    cancel.textContent = s.cancelling ? 'Cancelando…' : 'Cancelar inicio';
    document.querySelectorAll('[data-login]').forEach((b) => { b.disabled = !!s.busy || !!s.tracker_only; });
    handleBuildsUpdate(s.builds_update);
  }

  /* Actualizacion de builds en segundo plano: aviso discreto al terminar (o al fallar si la pidió el usuario) */
  function buildsLine(bu) {
    if (!bu) return '';
    if (bu.status === 'updating') return `${bu.message || 'Actualizando builds…'} ${Math.round((bu.progress || 0) * 100)}%`;
    return bu.message || '';
  }
  function handleBuildsUpdate(bu) {
    if (!bu) return;
    if (A.buildsSeq === undefined) A.buildsSeq = bu.seq;
    else if (bu.seq !== A.buildsSeq) {
      A.buildsSeq = bu.seq;
      if (bu.notify && bu.message) toast(bu.message, bu.status === 'error' ? 'err' : 'ok');
      if (bu.status === 'done') { A.tier.rows = null; if (A.view === 'tierlist') renderTier(); }
    }
    const line = $('builds-status'), btn = $('builds-btn');
    if (line) line.textContent = buildsLine(bu);
    if (btn) btn.disabled = !!bu.running;
    const patch = $('builds-patch');
    if (patch && bu.patch_local) patch.textContent = 'Parche ' + bu.patch_local;
  }

  /* ================= navegacion ================= */
  function show(view) {
    A.view = view;
    document.querySelectorAll('.nav').forEach((n) => n.classList.toggle('active', n.dataset.view === view));
    document.querySelectorAll('.view').forEach((v) => v.classList.toggle('hidden', v.id !== 'view-' + view));
    if (view === 'accounts') return renderAccounts();
    if (view === 'tracker') return renderTracker();
    if (view === 'tierlist') return renderTier();
    if (view === 'settings') return renderSettings();
  }

  /* ================= cuentas ================= */
  async function renderAccounts() {
    const r = await call('get_accounts');
    const root = $('view-accounts');
    if (!r.ok) return;
    A.accounts = r.accounts; A.games = r.games;
    const list = r.accounts.length
      ? el('div', { class: 'acc-list' }, r.accounts.map(accountCard))
      : el('div', { class: 'empty' }, 'Aún no hay cuentas.', el('br'), 'Añade la primera para iniciar sesión con un clic.');
    root.replaceChildren(
      el('div', { class: 'view-head' },
        el('div', {}, el('h1', { text: 'Cuentas' }),
          el('div', { class: 'sub', text: r.protection === 'windows' ? 'Cifradas con la protección de Windows.' : 'Cifradas con tu contraseña maestra.' })),
        el('button', { class: 'btn primary', text: '+ Añadir cuenta', onclick: () => editAccount(null) })),
      list);
    pollStatus();
  }

  function accountCard(a) {
    return el('div', { class: 'acc' },
      el('div', { class: 'avatar', text: (a.name[0] || '?').toUpperCase() }),
      el('div', {},
        el('div', { class: 'nm', text: a.name }),
        el('div', { class: 'meta' }, el('span', { text: a.username }), a.game ? el('span', { class: 'tag acc-t', text: a.game }) : el('span', { class: 'tag', text: 'Solo login' }))),
      el('div', { class: 'row' },
        el('button', { class: 'btn primary', 'data-login': '1', text: 'Iniciar sesión', disabled: !!A.status.busy || !!A.status.tracker_only, onclick: () => startLogin(a.name) }),
        el('button', { class: 'btn', text: 'Editar', onclick: () => editAccount(a) }),
        el('button', { class: 'btn danger', text: 'Eliminar', onclick: () => deleteAccount(a) })));
  }

  async function startLogin(name) {
    const r = await call('start_login', name);
    if (!r.ok && r.message) toast(r.message, 'err');
    pollStatus();
  }

  async function editAccount(acc) {
    const v = await formDialog({
      title: acc ? `Editar ${acc.name}` : 'Añadir cuenta',
      text: acc ? 'Deja la contraseña vacía para conservar la actual.' : null,
      fields: [
        { name: 'name', label: 'Nombre de la cuenta', value: acc ? acc.name : '' },
        { name: 'username', label: 'Usuario de Riot', value: acc ? acc.username : '' },
        { name: 'password', label: 'Contraseña', type: 'password', placeholder: acc ? '(sin cambios)' : '' },
        { name: 'game', label: 'Juego a lanzar', value: acc ? acc.game : '',
          options: [{ value: '', label: 'Solo iniciar sesión' }, ...A.games.map((g) => ({ value: g, label: g }))] },
      ],
      ok: acc ? 'Guardar cambios' : 'Añadir',
      validate: async (x) => {
        const r = await call('save_account', acc ? acc.name : null, x.name, x.username, x.password, x.game);
        return r.ok ? null : (r.message || 'No se pudo guardar.');
      },
    });
    if (v) renderAccounts();
  }

  async function deleteAccount(a) {
    if (!(await confirmDialog({ title: 'Eliminar cuenta', text: `¿Eliminar la cuenta "${a.name}"? No se puede deshacer.`, ok: 'Eliminar', danger: true }))) return;
    await call('delete_account', a.name);
    renderAccounts();
  }

  /* ================= tracker ================= */
  const QUEUES = [['all', 'Todas'], ['soloq', 'SoloQ'], ['flex', 'Flex'], ['normal', 'Reclutamiento']];
  const LANES = [['all', 'Todas'], ['TOP', 'TOP'], ['JUNGLE', 'JUNGLE'], ['MID', 'MID'], ['ADC', 'ADC'], ['SUPPORT', 'SUPPORT']];
  const TIER_ES = ['Hierro', 'Bronce', 'Plata', 'Oro', 'Platino', 'Esmeralda', 'Diamante'];
  const DIV = ['IV', 'III', 'II', 'I'];
  const TIER_COLOR = { IRON: '#8a8478', BRONZE: '#b0805a', SILVER: '#9db0c2', GOLD: '#e0b84f', PLATINUM: '#3cc4bc', EMERALD: '#2fb870',
    DIAMOND: '#7b97ff', MASTER: '#b36ad1', GRANDMASTER: '#f0506a', CHALLENGER: '#ffd479' };
  const TIER_NAME = { IRON: 'Hierro', BRONZE: 'Bronce', SILVER: 'Plata', GOLD: 'Oro', PLATINUM: 'Platino', EMERALD: 'Esmeralda',
    DIAMOND: 'Diamante', MASTER: 'Maestro', GRANDMASTER: 'Gran Maestro', CHALLENGER: 'Aspirante' };

  function absLabel(v) {
    if (v >= 2800) return `Maestro+ · ${Math.round(v - 2800)} LP`;
    const t = Math.floor(v / 400), d = Math.floor((v % 400) / 100), lp = Math.round(v % 100);
    return `${TIER_ES[t] || '?'} ${DIV[d]} · ${lp} LP`;
  }

  function segment(items, current, onPick) {
    return el('div', { class: 'segment' }, items.map(([val, label]) =>
      el('button', { class: val === current ? 'on' : '', text: label, onclick: () => onPick(val) })));
  }

  function renderTracker() {
    const T = A.tracker, root = $('view-tracker');
    if (!T.platform) T.platform = (A.boot && A.boot.platforms.find((p) => p.id === 'euw1') ? 'euw1' : A.platforms[0] && A.platforms[0].id) || 'euw1';
    const input = el('input', { type: 'text', id: 'tr-id', placeholder: 'Nombre#TAG', value: T.riotId, autocomplete: 'off' });
    const sel = el('select', { id: 'tr-plat' }, A.platforms.map((p) => el('option', { value: p.id, text: p.label, selected: p.id === T.platform })));
    const go = (force) => search(input.value, sel.value, force);
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') go(false); });
    const head = el('div', { class: 'view-head' }, el('div', {}, el('h1', { text: 'Tracker' }),
      el('div', { class: 'sub', text: 'Rango, historial y evolución de LP de cualquier invocador.' })));
    const bar = el('div', { class: 'search' }, input, sel,
      el('button', { class: 'btn primary', id: 'tr-go', text: 'Buscar', disabled: T.loading, onclick: () => go(false) }),
      el('button', { class: 'btn', id: 'tr-refresh', text: '⟳ Refrescar', title: 'Ignora la caché y consulta de nuevo', disabled: T.loading || !T.res, onclick: () => go(true) }));
    const body = el('div', { id: 'tr-body' });
    root.replaceChildren(head, el('div', { id: 'tr-api' }), bar, body);
    paintRiotBanner();
    loadRiotStatus();
    renderTrackerBody();
  }

  /* estado del origen de datos: proxy (riot_proxy_url) / API Key local / nada configurado */
  async function loadRiotStatus() {
    const r = await call('get_riot_api_status');
    const prev = A.riotApi && A.riotApi.mode + '|' + A.riotApi.error;
    A.riotApi = r.ok ? r : null;
    if (A.riotApi && prev !== A.riotApi.mode + '|' + A.riotApi.error) paintRiotBanner();
  }

  function paintRiotBanner() {
    const box = $('tr-api'), r = A.riotApi;
    if (!box) return;
    const toSettings = el('button', { class: 'btn sm', style: 'margin-left:10px', text: 'Ir a Ajustes', onclick: () => show('settings') });
    if (r && r.mode === 'none') {
      box.replaceChildren(el('div', { class: 'callout', style: 'margin-top:12px' },
        el('b', { text: 'Tracker sin origen de datos. ' }),
        'No hay URL de proxy ni API Key local configuradas: solo se mostrarán datos de la caché o leídos de tu cliente de League. Configura la URL del proxy en Ajustes → Tracker (Riot API).', toSettings));
    } else if (r && r.error) {
      const msg = r.error === 'forbidden' ? (r.mode === 'proxy' ? 'El proxy rechazó la consulta. Revisa la URL o el despliegue del proxy.' : 'La API Key local es inválida o ha caducado (las de desarrollo duran 24 h).')
        : r.error === 'rate_limited' ? 'Límite de peticiones alcanzado. Espera un momento y vuelve a intentarlo.'
        : 'No se pudo contactar con el origen de datos (' + (r.mode === 'proxy' ? 'proxy' : 'API de Riot') + ').';
      box.replaceChildren(el('div', { class: 'callout', style: 'margin-top:12px', text: msg }, toSettings));
    } else box.replaceChildren();
  }

  async function search(riotId, platform, force) {
    const T = A.tracker;
    if (!riotId.trim() || T.loading) return;
    T.riotId = riotId; T.platform = platform; T.loading = true;
    renderTracker();
    const r = await call('search_player', riotId, platform, !!force);
    T.loading = false;
    if (r.ok) { T.res = r; T.queue = 'all'; T.lane = 'all'; } else {
      T.res = null;
      toast(r.error === 'not_found' ? 'Invocador no encontrado.' : r.error === 'empty' ? 'Escribe un Riot ID (Nombre#TAG).'
        : r.error === 'no_api' ? 'Tracker sin proxy ni API Key: configúralo en Ajustes.'
        : r.error === 'api_error' ? 'El origen de datos no respondió correctamente.' : 'No se pudo consultar. Inténtalo de nuevo.', 'err');
    }
    A.riotApi = null;                                  // fuerza a releer el estado tras la consulta
    renderTracker();
  }

  function renderTrackerBody() {
    const T = A.tracker, body = $('tr-body');
    if (T.loading) { body.replaceChildren(el('div', { class: 'empty' }, el('span', { class: 'spin' }), el('div', { style: 'margin-top:10px', text: 'Consultando datos…' }))); return; }
    if (!T.res) { body.replaceChildren(el('div', { class: 'empty', text: 'Busca un invocador para ver su perfil.' })); return; }
    const r = T.res;
    const src = r.source === 'cache' ? `Datos en caché (hace ${r.age_min} min). Pulsa Refrescar para consultar de nuevo.`
      : r.source === 'lcu' ? 'Datos leídos del cliente de League (local, sin usar la API de Riot).' : '';
    const filters = el('div', { class: 'filters' },
      el('div', {}, el('span', { class: 'eyebrow', text: 'Cola' }), segment(QUEUES, T.queue, (v) => { T.queue = v; renderMatches(); })),
      el('div', {}, el('span', { class: 'eyebrow', text: 'Línea' }), segment(LANES, T.lane, (v) => { T.lane = v; renderMatches(); })));
    body.replaceChildren(
      src ? el('div', { class: 'sub', style: 'margin:10px 0 0', text: src }) : null,
      el('div', { class: 'card', style: 'margin-top:12px' }, profileBlock(r)),
      el('div', { class: 'grid2', style: 'margin-top:12px' }, rankCard('solo', 'RANKED SOLO/DUO', r.ranked.solo), rankCard('flex', 'RANKED FLEX', r.ranked.flex)),
      lpCard(r),
      r.masteries.length ? el('div', { class: 'card' }, el('h2', { text: 'Campeones con más maestría' }),
        el('div', { class: 'masteries' }, r.masteries.map((m) => el('div', { class: 'mast' }, champIcon(m.champion_id, 'ico lg', ''),
          el('b', { text: S.champions[String(m.champion_id)] || '#' + m.champion_id }), el('span', { class: 'lv', text: 'M' + m.level }),
          el('span', { class: 'muted mono', text: m.points >= 1000 ? (m.points / 1000).toFixed(1) + 'K' : String(m.points) }))))) : null,
      el('div', { class: 'card' }, el('h2', { text: 'Historial de partidas' }), filters, el('div', { id: 'tr-summary', style: 'margin:12px 0' }), el('div', { id: 'tr-matches' })));
    drawLP();
    renderMatches();
  }

  function profileBlock(r) {
    const p = r.profile;
    return el('div', { class: 'profile' },
      el('div', { class: 'pf-icon' }, (p.name[0] || '?').toUpperCase(), profileIcon(p.icon_id, 'pfi')),
      el('div', {}, el('div', { class: 'pf-name' }, p.name, el('span', { text: ' #' + p.tag })), el('div', { class: 'muted', text: 'Nivel ' + p.level })));
  }

  function rankCard(key, title, e) {
    if (!e) return el('div', { class: 'card rank' }, el('span', { class: 'eyebrow', text: title }), el('div', { class: 'tier muted', text: 'Sin clasificar' }));
    const wr = e.winrate || 0;
    return el('div', { class: 'card rank' },
      el('span', { class: 'eyebrow', text: title }),
      el('div', { class: 'tier', style: 'color:' + (TIER_COLOR[e.tier] || 'inherit'), text: `${TIER_NAME[e.tier] || e.tier} ${e.rank || ''}`.trim() }),
      el('div', { class: 'muted mono', text: `${e.lp} LP · ${e.wins}V ${e.losses}D · ${e.games} partidas` }),
      el('div', { class: 'bar' }, el('i', { style: `width:${Math.max(wr, 2)}%` })),
      el('div', { class: wr >= 50 ? 'wr-good mono' : 'wr-bad mono', text: `${wr}% WR` }));
  }

  /* ---- gráfica de LP (canvas, 7 días, abs_lp) ---- */
  function lpCard(r) {
    const T = A.tracker;
    const wrap = el('div', { class: 'chart-wrap', id: 'lp-wrap' }, el('canvas', { id: 'lp-canvas' }), el('div', { class: 'chart-tip hidden', id: 'lp-tip' }));
    return el('div', { class: 'card' },
      el('div', { class: 'row', style: 'justify-content:space-between;margin-bottom:10px' }, el('h2', { style: 'margin:0', text: 'Evolución de LP · 7 días' }),
        segment([['soloq', 'SoloQ'], ['flex', 'Flex']], T.lpQueue, (v) => { T.lpQueue = v; refreshLP(); })),
      wrap);
  }

  async function refreshLP() {
    const T = A.tracker;
    const r = await call('get_lp_series', T.res.player_hash, T.lpQueue, 7);
    if (r.ok) T.res.lp[T.lpQueue] = r.series;
    renderTrackerBody();
  }

  function drawLP() {
    const T = A.tracker, canvas = $('lp-canvas'), wrap = $('lp-wrap');
    if (!canvas || !T.res) return;
    const pts = (T.res.lp[T.lpQueue] || []).filter((p) => typeof p.abs_lp === 'number');
    const dpr = window.devicePixelRatio || 1;
    const W = wrap.clientWidth, H = wrap.clientHeight;
    canvas.width = W * dpr; canvas.height = H * dpr;
    const ctx = canvas.getContext('2d');
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, W, H);
    ctx.font = '11px "Cascadia Mono", Consolas, monospace';
    if (!pts.length) {
      ctx.fillStyle = '#8a84a3'; ctx.textAlign = 'center';
      ctx.fillText('Sin datos de LP en los últimos 7 días (se guardan cada vez que consultas el perfil).', W / 2, H / 2);
      return;
    }
    const L = 92, R = 26, Tp = 10, B = 24;
    const now = Date.now() / 1000, t0 = now - 7 * 86400;
    let lo = Math.min(...pts.map((p) => p.abs_lp)), hi = Math.max(...pts.map((p) => p.abs_lp));
    if (hi - lo < 60) { lo -= 40; hi += 40; }
    const pad = (hi - lo) * 0.12; lo -= pad; hi += pad;
    const x = (t) => L + ((Math.max(t, t0) - t0) / (now - t0)) * (W - L - R);
    const y = (v) => Tp + (1 - (v - lo) / (hi - lo)) * (H - Tp - B);
    const step = (hi - lo) <= 450 ? 100 : (hi - lo) <= 900 ? 200 : 400;
    ctx.strokeStyle = '#262138'; ctx.fillStyle = '#8a84a3'; ctx.lineWidth = 1; ctx.textAlign = 'right';
    for (let v = Math.ceil(lo / step) * step; v <= hi; v += step) {
      const yy = Math.round(y(v)) + .5;
      ctx.beginPath(); ctx.moveTo(L, yy); ctx.lineTo(W - R, yy); ctx.stroke();
      ctx.fillText(absLabel(v).replace(' · 0 LP', ''), L - 8, yy + 4);
    }
    ctx.textAlign = 'center';
    for (let d = 0; d <= 7; d += 1) {
      const t = t0 + d * 86400, dt = new Date(t * 1000);
      ctx.fillText(`${dt.getDate()}/${dt.getMonth() + 1}`, x(t), H - 6);
    }
    const series = [...pts.map((p) => ({ x: x(p.t), y: y(p.abs_lp), p })), { x: x(now), y: y(pts[pts.length - 1].abs_lp), p: pts[pts.length - 1], tail: true }];
    const grad = ctx.createLinearGradient(0, Tp, 0, H - B);
    grad.addColorStop(0, 'rgba(139,92,246,.35)'); grad.addColorStop(1, 'rgba(139,92,246,0)');
    ctx.beginPath(); series.forEach((s, i) => (i ? ctx.lineTo(s.x, s.y) : ctx.moveTo(s.x, s.y)));
    ctx.lineTo(series[series.length - 1].x, H - B); ctx.lineTo(series[0].x, H - B); ctx.closePath(); ctx.fillStyle = grad; ctx.fill();
    ctx.beginPath(); series.forEach((s, i) => (i ? ctx.lineTo(s.x, s.y) : ctx.moveTo(s.x, s.y)));
    ctx.strokeStyle = '#a855f7'; ctx.lineWidth = 2; ctx.lineJoin = 'round'; ctx.stroke();
    ctx.fillStyle = '#ece9f7';
    series.filter((s) => !s.tail).forEach((s) => { ctx.beginPath(); ctx.arc(s.x, s.y, 3, 0, 7); ctx.fill(); });
    const tip = $('lp-tip');
    canvas.onmousemove = (e) => {
      const rect = canvas.getBoundingClientRect(), mx = e.clientX - rect.left;
      const near = series.filter((s) => !s.tail).reduce((a, b) => (Math.abs(b.x - mx) < Math.abs(a.x - mx) ? b : a));
      if (Math.abs(near.x - mx) > 24) { tip.classList.add('hidden'); return; }
      const dt = new Date(near.p.t * 1000);
      tip.textContent = `${dt.getDate()}/${dt.getMonth() + 1} ${String(dt.getHours()).padStart(2, '0')}:${String(dt.getMinutes()).padStart(2, '0')} · ${absLabel(near.p.abs_lp)}`;
      tip.style.left = near.x + 'px'; tip.style.top = near.y + 'px'; tip.classList.remove('hidden');
    };
    canvas.onmouseleave = () => tip.classList.add('hidden');
  }

  /* ---- historial (filtros instantáneos en cliente) ---- */
  function filteredMatches() {
    const T = A.tracker;
    return T.res.matches.filter((m) => (T.queue === 'all' || m.queue === T.queue) && (T.lane === 'all' || m.lane === T.lane));
  }

  function renderMatches() {
    const T = A.tracker, list = $('tr-matches'), sum = $('tr-summary');
    if (!list || !T.res) return;
    document.querySelectorAll('#tr-body .filters .segment').forEach((seg, i) => {
      const items = i === 0 ? QUEUES : LANES, cur = i === 0 ? T.queue : T.lane;
      seg.querySelectorAll('button').forEach((b, j) => b.classList.toggle('on', items[j][0] === cur));
    });
    const ms = filteredMatches();
    if (!ms.length) { sum.replaceChildren(); list.replaceChildren(el('div', { class: 'empty', text: 'No hay partidas con estos filtros.' })); return; }
    const wins = ms.filter((m) => m.win).length;
    const k = ms.reduce((a, m) => a + m.kills + m.assists, 0), d = ms.reduce((a, m) => a + m.deaths, 0);
    const csm = ms.reduce((a, m) => a + m.cs_min, 0) / ms.length;
    const scored = ms.filter((m) => typeof m.score === 'number');
    const avg = scored.length ? Math.round(scored.reduce((a, m) => a + m.score, 0) / scored.length) : null;
    const stat = (label, val, cls) => el('div', { class: 'stat' }, el('span', { class: 'eyebrow', text: label }), el('b', { class: cls || '', text: val }));
    sum.replaceChildren(el('div', { class: 'stats' },
      stat('Winrate', `${Math.round((wins / ms.length) * 100)}%  (${wins}V ${ms.length - wins}D)`, wins * 2 >= ms.length ? 'wr-good' : 'wr-bad'),
      stat('KDA medio', (k / Math.max(d, 1)).toFixed(2)), stat('CS/min', csm.toFixed(1)), stat('AI-Score medio', avg == null ? '—' : String(avg))));
    list.replaceChildren(...ms.map(matchRow));
  }

  function matchRow(m) {
    const gradeCls = 'g-' + (m.grade || '').replace('+', 'p');
    const items = el('div', { class: 'items' });
    for (let i = 0; i < 7; i++) items.append(itemIcon(m.items[i] || 0, 'ico xs'));
    const lane = m.lane ? el('span', { class: 'tag', text: m.lane }) : null;
    const q = { soloq: 'SoloQ', flex: 'Flex', normal: 'Normal', aram: 'ARAM' }[m.queue] || 'Otra';
    return el('div', { class: 'match ' + (m.win ? 'win' : '') },
      el('div', { class: 'edge' }),
      el('div', { class: 'champ' }, champIcon(m.champion_id, 'ico lg', m.champion), el('div', { style: 'min-width:0' },
        el('b', { text: m.champion || '#' + m.champion_id }), el('div', { class: 'row', style: 'gap:6px;margin-top:3px' }, el('span', { class: 'tag', text: q }), lane))),
      el('div', {}, el('div', { class: 'res', text: m.win ? 'VICTORIA' : 'DERROTA' }), el('div', { class: 'muted mono', text: `${mmss(m.duration)} · ${ago(m.created)}` })),
      el('div', { class: 'row', style: 'gap:22px' },
        el('div', { class: 'kda' }, el('b', { text: `${m.kills}/${m.deaths}/${m.assists}` }), el('div', { class: 'muted mono', text: `${m.kda} KDA` })),
        el('div', { class: 'kda' }, el('b', { text: `${m.cs_min}` }), el('div', { class: 'muted mono', text: `CS/min · ${m.cs}` })),
        items),
      el('div', { class: 'score', title: 'AI-Score: rendimiento 0-100 ajustado a la línea' },
        el('span', { class: 'grade ' + gradeCls, text: m.grade || '–' }), el('span', { class: 'muted mono', text: m.score == null ? '' : String(m.score) })));
  }

  /* ================= tier list ================= */
  const ROLES = ['TOP', 'JUNGLE', 'MID', 'ADC', 'SUPPORT'];
  const ROLE_ALIAS = { MIDDLE: 'MID', BOTTOM: 'ADC', BOT: 'ADC', UTILITY: 'SUPPORT', SUP: 'SUPPORT', JNG: 'JUNGLE', JG: 'JUNGLE' };
  const normRole = (v) => { const k = String(v || '').trim().toUpperCase().replace(/[\s-]+/g, '_'); return ROLE_ALIAS[k] || k; };

  async function renderTier() {
    const R = A.tier, root = $('view-tierlist');
    const q = el('input', { type: 'text', placeholder: 'Filtrar campeón…', value: R.q, autocomplete: 'off', oninput: (e) => { R.q = e.target.value; drawTierRows(); } });
    const pr = el('select', { onchange: (e) => { R.minPr = parseFloat(e.target.value) || 0; loadTierMeta(); drawTierRows(); } },
      [[0, 'Todos'], [30, 'PR ≥ 30%'], [45, 'PR ≥ 45%'], [60, 'PR ≥ 60%']].map(([v, l]) => el('option', { value: v, text: l, selected: v === R.minPr })));
    root.replaceChildren(
      el('div', { class: 'view-head' }, el('div', {}, el('h1', { text: 'Tier List' }), el('div', { class: 'sub', id: 'tl-meta', text: '' })),
        el('div', { class: 'row' }, q, pr)),
      segment(ROLES.map((r) => [r, r]), normRole(R.role), (v) => { R.role = normRole(v); renderTier(); }),
      el('div', { id: 'tl-body', style: 'margin-top:14px' }));
    await loadTier();
  }

  async function loadTier() {
    const R = A.tier, r = await call('get_tierlist', normRole(R.role), 0);
    const body = $('tl-body');
    if (!body) return;
    if (!r.ok) { body.replaceChildren(el('div', { class: 'empty', text: 'No hay datos de builds. Regenera champion_builds.json.' })); return; }
    R.rows = r.rows;
    R.meta = `Parche ${r.patch} · actualizado ${r.updated}`;
    loadTierMeta();
    drawTierRows();
  }

  const TIER_SORT = { tier: ['Tier', (r) => -r.order], wr: ['Win Rate', (r) => r.wr], pr: ['Pick Rate', (r) => r.pr] };

  function drawTierRows() {
    const R = A.tier, body = $('tl-body');
    if (!body || !R.rows) return;
    const q = R.q.trim().toLowerCase(), val = TIER_SORT[R.sort][1];
    const rows = R.rows.filter((r) => (!q || r.name.toLowerCase().includes(q)) && r.pr >= R.minPr)
      .sort((a, b) => (val(a) - val(b)) * R.dir || a.order - b.order);
    const th = (label, key) => el('th', { class: key ? 'sortable' + (R.sort === key ? ' sorted' : '') : '', text: label + (R.sort === key ? (R.dir < 0 ? ' ▼' : ' ▲') : ''),
      onclick: key ? () => { R.dir = R.sort === key ? -R.dir : -1; R.sort = key; loadTierMeta(); drawTierRows(); } : null });
    const why = (r) => r.off_meta
      ? `Off-Meta: ${r.low_sample ? 'muestra baja (~' + r.games + ' partidas)' : 'presencia marginal en el rol'}`
      : `Score ${r.tier_score.toFixed(2)} · ≥${r.games} partidas`;
    const tbl = el('table', { class: 'tl' },
      el('thead', {}, el('tr', {}, th('#'), th('Campeón'), th('Tier', 'tier'), th('Arquetipo'), th('Win Rate', 'wr'), th('Pick Rate', 'pr'))),
      el('tbody', {}, rows.map((r, i) => el('tr', { class: r.off_meta ? 'off' : '' },
        el('td', { class: 'muted mono', text: String(i + 1) }),
        el('td', {}, el('div', { class: 'c' }, champIcon(r.champion_id, 'ico sm', r.name), r.name)),
        el('td', {}, el('span', { class: 'tier-pill t-' + r.tier, title: why(r), text: r.tier || '–' }),
          r.off_meta ? el('span', { class: 'tag-off', text: 'OFF-META' }) : null),
        el('td', { class: 'muted', text: r.archetype }),
        el('td', { class: 'mono ' + (r.wr >= 50 ? 'wr-good' : 'wr-bad'), text: r.wr.toFixed(2) + '%' }),
        el('td', { class: 'mono', text: r.pr.toFixed(1) + '%' })))));
    body.replaceChildren(rows.length ? tbl : el('div', { class: 'empty', text: 'Sin resultados.' }));
  }
  function loadTierMeta() {
    const R = A.tier, m = $('tl-meta');
    if (m && R.meta) m.textContent = `${R.meta} · ordenado por ${TIER_SORT[R.sort][0]}`;
  }

  /* ================= ajustes ================= */
  function toggle(checked, onChange) {
    const input = el('input', { type: 'checkbox', checked });
    input.addEventListener('change', () => onChange(input.checked, input));
    return el('span', { class: 'switch' }, input);
  }

  async function setSetting(key, value, revert) {
    const r = await call('set_setting', key, value);
    if (!r.ok) {
      if (revert) revert();
      toast(r.message || (r.error === 'bad_url' ? 'URL no válida: usa un enlace https de Google Forms.' : 'No se pudo guardar el ajuste.'), 'err');
      return r;
    }
    if (r.settings) A.settings = r.settings;
    return r;
  }

  const setting = (label, help, ctl) => el('div', { class: 'setting' }, el('div', { class: 'lbl' }, el('b', { text: label }), help ? el('small', { text: help }) : null), el('div', { class: 'ctl' }, ctl));

  async function renderSettings() {
    const info = await call('get_settings');
    const root = $('view-settings');
    if (!info.ok) return;
    A.settings = info.settings;
    const s = info.settings, mob = info.mobile || { running: false };
    const bi = await call('get_builds_info');
    const ra = await call('get_riot_api_status');
    const riotOfficial = !!(ra.ok && ra.is_default && ra.mode === 'proxy');
    const riotHelp = !ra.ok ? null : ra.error ? 'El último intento falló: pulsa Probar para comprobar la conexión.'
      : riotOfficial ? null : ra.mode === 'proxy' ? 'Usando un proxy propio.' : ra.mode === 'key' ? 'Usando tu API Key local.'
      : 'Sin proxy ni API Key: el Tracker solo usa la caché y el cliente de League.';
    const proxyInput = el('input', { type: 'text', placeholder: 'https://tu-proxy.workers.dev', value: s.riot_proxy_url || '', style: 'width:290px', autocomplete: 'off', spellcheck: 'false' });
    const flash = el('select', { onchange: (e) => setSetting('flash_key', e.target.value, () => { e.target.value = s.flash_key; }) },
      [['D', 'D'], ['F', 'F']].map(([v, l]) => el('option', { value: v, text: l, selected: s.flash_key === v })));

    const lang = el('select', { onchange: (e) => setSetting('language', e.target.value) },
      [['es', 'Español'], ['en', 'English']].map(([v, l]) => el('option', { value: v, text: l, selected: s.language === v })));
    const method = el('select', { onchange: (e) => setSetting('input_method', e.target.value) },
      [['images', 'Reconocimiento de imagen'], ['keyboard', 'Teclado (posición estándar)']].map(([v, l]) => el('option', { value: v, text: l, selected: s.input_method === v })));
    const wait = el('input', { type: 'number', min: 10, max: 180, value: s.client_wait_seconds, style: 'width:80px', onchange: (e) => setSetting('client_wait_seconds', parseInt(e.target.value, 10), () => { e.target.value = s.client_wait_seconds; }) });
    const jitter = el('input', { type: 'number', min: 0, max: 0.6, step: 0.05, value: s.timing_jitter, style: 'width:80px', onchange: (e) => setSetting('timing_jitter', parseFloat(e.target.value), () => { e.target.value = s.timing_jitter; }) });
    const port = el('input', { type: 'number', min: 1024, max: 65535, value: s.mobile_port, style: 'width:90px', onchange: (e) => setSetting('mobile_port', parseInt(e.target.value, 10), () => { e.target.value = s.mobile_port; }) });

    root.replaceChildren(
      el('div', { class: 'view-head' }, el('div', {}, el('h1', { text: 'Ajustes' }), el('div', { class: 'sub', text: 'Los cambios se guardan al instante.' }))),

      el('div', { class: 'card' }, el('h2', { text: 'General' }),
        setting('Idioma de los mensajes del sistema', 'Textos de estado del inicio de sesión y avisos.', lang),
        setting('Abrir el Riot Client automáticamente', 'Si está cerrado al iniciar sesión, se abre solo.', toggle(!!s.auto_open_client, (v, i) => setSetting('auto_open_client', v, () => { i.checked = !v; }))),
        setting('Iniciar AetherClient con Windows', s.tray_available
          ? 'Arranca oculto en la bandeja del sistema al iniciar sesión en Windows. Con la X la ventana se oculta en la bandeja; «Salir completamente» está en su menú.'
          : 'Arranca minimizado al iniciar sesión en Windows. (Instala pystray para usar la bandeja del sistema.)',
          toggle(!!s.start_with_windows, (v, i) => setSetting('start_with_windows', v, () => { i.checked = !v; }))),
        setting('Ruta del Riot Client', info.client_path || 'No encontrado todavía.', el('span'))),

      el('div', { class: 'card' }, el('h2', { text: 'Inicio de sesión' }),
        setting('Modo solo tracker', 'Cero inputs simulados: desactiva auto-login y macros. Solo lectura de estadísticas.', toggle(!!s.tracker_only_mode, (v, i) => setSetting('tracker_only_mode', v, () => { i.checked = !v; }).then(pollStatus))),
        setting('Método de reconocimiento', 'Imágenes busca los campos en pantalla; teclado hace clic en la posición estándar y escribe.', method),
        setting('Espera máxima del cliente (s)', 'Tiempo que se espera a que aparezca la ventana del Riot Client.', wait),
        setting('Variación de tiempos', 'Fracción aleatoria (0–0.6) sobre las pausas entre acciones.', jitter),
        setting('Capturar plantillas de login', 'Guarda imágenes del Riot Client actual para tu idioma.', el('button', { class: 'btn sm', text: 'Capturar', onclick: async () => { await call('capture_templates'); } })),
        setting('Diagnóstico', 'Guarda autologger_report.txt y una captura del Riot Client (sin credenciales).', el('button', { class: 'btn sm', text: 'Ejecutar', onclick: async () => { await call('run_diagnostics'); } }))),

      el('div', { class: 'card' }, el('h2', { text: 'Champ Select' }),
        setting('Abrir el panel al entrar en champ select', 'Ventana flotante con equipos, baneos y tu build. Lee el cliente de League directamente: no abre ningún puerto.',
          toggle(!!s.desktop_panel_auto, (v, i) => setSetting('desktop_panel_auto', v, () => { i.checked = !v; }))),
        setting('Tecla para Destello (Flash)', 'Al importar los hechizos de la build, el Destello se coloca en la tecla que elijas (D o F).', flash),
        setting('Abrir el panel ahora', null, el('button', { class: 'btn sm', text: 'Abrir', onclick: () => call('open_champ_select') }))),

      el('div', { class: 'card' }, el('h2', { text: 'Builds y matchups' }),
        setting('Datos actuales', 'Al arrancar se comprueba si hay un parche nuevo y los datos se actualizan solos en segundo plano.',
          el('span', { class: 'mono', id: 'builds-patch', text: bi.ok && bi.patch ? 'Parche ' + bi.patch : 'Sin datos' })),
        setting('Actualizar builds ahora', 'Descarga builds y matchups del último parche. El archivo solo se sustituye cuando los datos nuevos están completos y son válidos.',
          el('span', { class: 'row', style: 'gap:10px;align-items:center' },
            el('span', { class: 'muted', id: 'builds-status' }),
            el('button', { class: 'btn sm', id: 'builds-btn', text: 'Actualizar builds ahora', onclick: async () => {
              const r = await call('update_builds_now');
              if (r.ok && r.busy) toast('Ya hay una actualización en curso.', 'ok');
              else if (r.ok) toast('Actualizando builds en segundo plano…', 'ok');
              else toast('No se pudo iniciar la actualización.', 'err');
              pollStatus();
            } })))),

      el('div', { class: 'card' }, el('h2', { text: 'Tracker (Riot API)' }),
        setting('Estado', riotHelp,
          el('span', { class: 'row', style: 'gap:10px;flex-wrap:wrap;justify-content:flex-end' },
            el('span', { class: 'status-pill ' + (riotOfficial ? 'ok' : 'custom'), text: '● ' + (!ra.ok ? 'No disponible' : riotOfficial ? 'Servidor oficial activo' : 'Configuración personalizada') }),
            el('button', { class: 'btn sm', text: 'Probar', disabled: !(ra.ok && ra.proxy_url), onclick: async () => {
              const r = await call('check_riot_proxy');
              toast(r.ok ? 'El servidor responde correctamente.' : 'No se pudo contactar con el servidor.', r.ok ? 'ok' : 'err');
            } }),
            ra.ok && !ra.is_default ? el('button', { class: 'btn sm', text: 'Restaurar oficial', onclick: async () => {
              const r = await call('restore_riot_official');
              toast(r.ok ? 'Servidor oficial restaurado.' : 'No se pudo restaurar.', r.ok ? 'ok' : 'err');
              if (r.ok) renderSettings();
            } }) : null)),
        el('details', { style: 'margin-top:8px' }, el('summary', { class: 'muted', text: 'Avanzado (Proxy personalizado / API Key local)' }),
          el('div', { class: 'callout', style: 'margin:10px 0', text: 'Solo para desarrolladores. AetherClient no incluye ninguna API Key de Riot: el Tracker usa el servidor oficial o, si lo prefieres, un proxy propio o tu API Key local (se usa solo con la URL del proxy vacía).' }),
          setting('URL del proxy', 'Endpoint https de tu propio Proxy Backend (p. ej. un Cloudflare Worker). Vacío = sin proxy.',
            el('span', { class: 'row', style: 'gap:8px;align-items:center' }, proxyInput,
              el('button', { class: 'btn sm', text: 'Guardar', onclick: async () => {
                const r = await call('set_riot_proxy_url', proxyInput.value);
                toast(r.ok ? (proxyInput.value.trim() ? 'Proxy guardado.' : 'Proxy desactivado.') : (r.message || 'URL no válida.'), r.ok ? 'ok' : 'err');
                if (r.ok) renderSettings();
              } }))),
          setting('API Key local', ra.ok && ra.proxy_url ? 'Se ignora mientras haya una URL de proxy.' : (ra.ok && ra.key_saved ? 'Hay una clave guardada en este equipo (no se muestra).' : 'Solo se usa si la URL del proxy está vacía. Las claves de desarrollo caducan cada 24 h.'),
            el('span', { class: 'row', style: 'gap:8px' },
              el('button', { class: 'btn sm', text: ra.ok && ra.key_saved ? 'Cambiar' : 'Introducir', onclick: async () => {
                const v = await formDialog({ title: 'API Key local', text: 'Se guarda cifrada solo en este equipo. Nunca se envía a ningún proxy.',
                  fields: [{ name: 'k', label: 'API Key', type: 'password', placeholder: 'RGAPI-…' }], ok: 'Guardar',
                  validate: async (x) => { const r = await call('set_riot_api_key', x.k); return r.ok ? null : (r.message || 'No se pudo guardar.'); } });
                if (v) { toast('API Key guardada.', 'ok'); renderSettings(); }
              } }),
              ra.ok && ra.key_saved ? el('button', { class: 'btn sm danger', text: 'Quitar', onclick: async () => { await call('set_riot_api_key', ''); toast('API Key eliminada.', 'ok'); renderSettings(); } }) : null)))),

      el('div', { class: 'card' }, el('h2', { text: 'Servidor móvil (Wi-Fi, opcional)' }),
        el('div', { class: 'callout', text: 'Desactivado por defecto. Al activarlo se abre un servidor local para ver el estado del cliente e importar builds desde el móvil en tu red Wi-Fi.' }),
        setting('Activar servidor móvil', 'enable_remote', toggle(!!s.enable_remote, async (v, i) => {
          const r = await setSetting('enable_remote', v, () => { i.checked = !v; });
          if (r.ok) renderSettings();
        })),
        setting('Puerto', null, port),
        setting('Modo demo', 'Datos de ejemplo, sin cliente real.', toggle(!!s.mobile_demo, (v, i) => setSetting('mobile_demo', v, () => { i.checked = !v; }))),
        mob.running ? mobileBlock(mob) : null),

      el('div', { class: 'card' }, el('h2', { text: 'Seguridad de las cuentas' }),
        setting('Protección actual', info.protection === 'windows' ? 'Cifrado con Windows (DPAPI), ligado a tu usuario.' : 'Cifrado con contraseña maestra (scrypt + Fernet).', el('span', { class: 'tag acc-t', text: info.protection === 'windows' ? 'WINDOWS' : 'CONTRASEÑA' })),
        info.protection === 'windows'
          ? setting('Usar contraseña maestra', 'Pasa de la protección de Windows a una contraseña tuya.', el('button', { class: 'btn sm', text: 'Configurar', onclick: () => changePassword(info, false) }))
          : setting('Cambiar contraseña maestra', null, el('button', { class: 'btn sm', text: 'Cambiar', onclick: () => changePassword(info, true) })),
        info.protection !== 'windows' && info.windows_protection
          ? setting('Usar protección de Windows', 'Sin contraseña que recordar; solo este usuario de Windows podrá abrir las cuentas.', el('button', { class: 'btn sm', text: 'Cambiar', onclick: useWindows }))
          : null),

      el('div', { class: 'card' }, el('h2', { text: 'Datos' }),
        setting('Borrar caché', 'Caché del tracker (tracker_cache.json) e iconos antiguos.', el('button', { class: 'btn sm', text: 'Borrar caché', onclick: async () => { const r = await call('clear_cache'); toast(r.ok ? 'Caché borrada.' : 'No se pudo borrar la caché.', r.ok ? 'ok' : 'err'); } })),
        setting('Borrar registros', 'Vacía autologger.log y el informe de diagnóstico.', el('button', { class: 'btn sm', text: 'Borrar logs', onclick: async () => { const r = await call('clear_logs'); toast(r.ok ? 'Registros borrados.' : 'No se pudieron borrar.', r.ok ? 'ok' : 'err'); } })),
        setting('Restaurar ajustes', 'Vuelve a los valores por defecto. Las cuentas no se tocan.', el('button', { class: 'btn sm', text: 'Restaurar', onclick: async () => {
          if (await confirmDialog({ title: 'Restaurar ajustes', text: '¿Volver a los ajustes por defecto? Tus cuentas no se tocan.', ok: 'Restaurar' })) { await call('reset_settings'); renderSettings(); }
        } })),
        setting('Borrar todo', 'Cuentas, contraseña maestra, ajustes y registro. No se puede deshacer.', el('button', { class: 'btn sm danger', text: 'Borrar todo', onclick: eraseFlow }))),
      el('div', { class: 'ver', style: 'margin-top:16px', text: 'AetherClient ' + info.version }));
  }

  function mobileBlock(mob) {
    const wrap = el('div', { style: 'padding:14px 0' });
    const main = el('div', { style: 'display:flex;gap:22px;align-items:center;flex-wrap:wrap' });
    if (mob.lan_ok && mob.qr) {
      main.append(el('div', { style: 'text-align:center' },
        el('img', { class: 'qr', src: mob.qr, alt: 'QR para conectar el móvil' }),
        el('div', { class: 'muted', style: 'margin-top:6px;font-size:11px', text: 'Escanéalo con la cámara del móvil' })));
    }
    main.append(el('div', {},
      el('div', { class: 'eyebrow', text: 'Dirección' }),
      el('div', { class: 'row', style: 'gap:8px;flex-wrap:wrap' },
        el('a', { class: 'mono link', href: '#', title: 'Abrir en el navegador de este PC', text: mob.url, onclick: (e) => { e.preventDefault(); call('open_mobile_url'); } }),
        el('button', { class: 'btn sm', text: 'Copiar', onclick: async () => { toast(await copyText(mob.url) ? 'Dirección copiada.' : 'No se pudo copiar.', 'ok'); } })),
      el('div', { class: 'eyebrow', style: 'margin-top:10px', text: 'PIN' }), el('div', { class: 'pin', text: mob.pin || '—' }),
      el('div', { class: 'muted', style: 'margin-top:6px', text: `${mob.devices || 0} dispositivo(s) emparejado(s)` }),
      el('div', { class: 'row', style: 'margin-top:10px' },
        el('button', { class: 'btn sm', text: 'Nuevo PIN', onclick: async () => { await call('mobile_new_pin'); renderSettings(); } }),
        el('button', { class: 'btn sm danger', text: 'Revocar dispositivos', onclick: async () => { const r = await call('mobile_revoke'); toast(r.ok ? 'Dispositivos revocados.' : 'No se pudo revocar.', r.ok ? 'ok' : 'err'); renderSettings(); } }))));
    wrap.append(main);
    wrap.append(el('div', { class: 'callout', style: 'margin-top:12px', text: mob.lan_ok
      ? 'El móvil debe estar en la misma red Wi-Fi que este PC. Al primer arranque, Windows pedirá permiso en el Firewall: pulsa «Permitir acceso» (redes privadas) o el móvil no podrá conectarse.'
      : 'No se detectó una red local (Wi-Fi o Ethernet), así que el móvil no podría conectarse. Conecta el PC a tu red y vuelve a activar el servidor.' }));
    return wrap;
  }

  async function changePassword(info, isChange) {
    const v = await formDialog({
      title: isChange ? 'Cambiar contraseña maestra' : 'Crear contraseña maestra',
      text: `Mínimo ${A.boot.min_password} caracteres.`,
      fields: [{ name: 'a', label: 'Nueva contraseña', type: 'password' }, { name: 'b', label: 'Repetir', type: 'password' }], ok: 'Aplicar',
      validate: async (x) => { const r = await call('change_protection', 'password', x.a, x.b); return r.ok ? null : (r.message || 'No se pudo cambiar.'); },
    });
    if (v) { toast('Protección actualizada.', 'ok'); renderSettings(); }
  }

  async function useWindows() {
    if (!(await confirmDialog({ title: 'Usar protección de Windows', text: 'Las cuentas se cifrarán con tu usuario de Windows y dejarás de usar la contraseña maestra. ¿Continuar?', ok: 'Continuar' }))) return;
    const r = await call('change_protection', 'windows');
    toast(r.ok ? 'Protección actualizada.' : (r.message || 'No se pudo cambiar.'), r.ok ? 'ok' : 'err');
    renderSettings();
  }

  /* ================= arranque ================= */
  async function init() {
    Splash.stage('lcu');
    const boot = await call('bootstrap');
    if (!boot.ok) { Splash.fail(); document.body.append(el('div', { class: 'empty', style: 'margin:40px', text: 'No se pudo iniciar el puente con Python.' })); return; }
    A.boot = boot; A.platforms = boot.platforms; A.games = boot.games; A.settings = boot.settings;
    $('ver').textContent = 'v' + boot.version;
    Splash.setVersion(boot.version);
    Splash.stage('vault');

    $('win-min').onclick = () => call('minimize');
    $('win-close').onclick = () => call('close');
    window.AE.bindDrag(document.querySelector('.titlebar'), 'main');        // arrastre nativo (sigue funcionando tras perder el foco)
    $('tb-client').onclick = () => call('open_riot_client');
    $('tb-discord').onclick = () => call('open_link', 'discord');
    $('tb-bug').onclick = () => call('open_link', 'bug');
    $('open-cs').onclick = () => call('open_champ_select');
    $('dock-cancel').onclick = async () => { await call('cancel_login'); pollStatus(); };
    document.querySelectorAll('.nav').forEach((n) => { n.onclick = () => show(n.dataset.view); });
    window.addEventListener('resize', () => { if (A.view === 'tracker') drawLP(); });
    document.addEventListener('static-ready', () => { if (A.view === 'tracker' && A.tracker.res) renderTrackerBody(); if (A.view === 'tierlist') drawTierRows(); });
    document.addEventListener('contextmenu', (e) => { if (!/INPUT|TEXTAREA/.test(e.target.tagName)) e.preventDefault(); });

    if (boot.vault !== 'unlocked') Splash.stage('ready');   // la propia pantalla de desbloqueo es la UI: no retener el splash
    await runGate(boot);
    window.AE.loadStatic();
    await show('accounts');
    Splash.stage('ready');
    pollStatus();
    setInterval(pollStatus, 1000);
  }

  window.AE_APP = { A, show, init };   // expuesto solo para pruebas en el navegador
  init();
})();
