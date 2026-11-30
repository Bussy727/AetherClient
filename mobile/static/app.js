// =====================================================
//  AetherClient companion — mobile PWA
//  - Hash routing (pair / status / settings)
//  - WebSocket to the local server inside AetherClient
//  - Build / rune-page import into the League client (no queue, ready-check, pick or ban control)
// =====================================================

(() => {
  const STORAGE_KEY = "bussy.session.v1";
  const SETTINGS_KEY = "bussy.settings.v1";

  // ---- settings persistence ----
  const defaultSettings = {
    notify: { queue: true }
  };
  function loadSettings() {
    try { return { ...defaultSettings, ...JSON.parse(localStorage.getItem(SETTINGS_KEY) || "{}") }; }
    catch { return { ...defaultSettings }; }
  }
  function saveSettings(s) { try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(s)); } catch {} }

  // ---- session (paired PC) ----
  function loadSession() {
    try { return JSON.parse(localStorage.getItem(STORAGE_KEY) || "null"); } catch { return null; }
  }
  function saveSession(s) { try { localStorage.setItem(STORAGE_KEY, JSON.stringify(s)); } catch {} }
  function clearSession() { try { localStorage.removeItem(STORAGE_KEY); } catch {} }

  // ---- state ----
  let settings = loadSettings();
  let session = loadSession();
  let ws = null;
  let wsReconnect = null;
  // Variante de build elegida por campeon: {champKey: {role, type}} (sobrevive a los re-render)
  const buildSelection = {};
  let remoteState = {
    client: "disconnected",
    account: null,
    phase: "idle",
    queue: null,
    match: null,
    champSelect: null
  };
  let playerStatsCache = {}; // puuid → stats card from Riot API

  // ---- view switch ----
  const views = document.querySelectorAll(".view");
  function showView(name) {
    views.forEach(v => v.classList.toggle("active", v.dataset.view === name));
  }
  function showPage(name) {
    document.querySelectorAll(".page").forEach(p => p.hidden = p.dataset.page !== name);
    document.querySelectorAll(".tab").forEach(t => t.classList.toggle("active", t.dataset.page === name));
  }
  document.querySelectorAll(".tab").forEach(t => t.addEventListener("click", () => showPage(t.dataset.page)));

  // =====================================================
  //  Pairing view
  // =====================================================
  const pinInputs = [...document.querySelectorAll(".pin-digit")];
  const hostInput = document.getElementById("pair-host-input");
  const pairBtn = document.getElementById("pair-submit");
  const pairStatus = document.getElementById("pair-status");

  // Pre-fill host from the URL (QR scan opens /?host=192.168.1.42:8787 or we use location.host)
  const params = new URLSearchParams(location.search);
  if (params.get("host")) hostInput.value = params.get("host");
  else if (location.host && !location.host.startsWith("file:")) hostInput.value = location.host;
  // If the QR brought a PIN, pre-fill it
  const prefillPin = params.get("pin");
  if (prefillPin && /^\d{6}$/.test(prefillPin)) {
    [...prefillPin].forEach((d, i) => { pinInputs[i].value = d; pinInputs[i].classList.add("filled"); });
  }

  pinInputs.forEach((inp, idx) => {
    inp.addEventListener("input", () => {
      inp.value = inp.value.replace(/\D/g, "").slice(0, 1);
      inp.classList.toggle("filled", inp.value.length === 1);
      if (inp.value && idx < pinInputs.length - 1) pinInputs[idx + 1].focus();
      refreshPairBtn();
    });
    inp.addEventListener("keydown", (e) => {
      if (e.key === "Backspace" && !inp.value && idx > 0) pinInputs[idx - 1].focus();
    });
    inp.addEventListener("paste", (e) => {
      const txt = (e.clipboardData || window.clipboardData).getData("text").replace(/\D/g, "").slice(0, 6);
      if (txt.length === 6) {
        e.preventDefault();
        [...txt].forEach((d, i) => { pinInputs[i].value = d; pinInputs[i].classList.add("filled"); });
        refreshPairBtn();
        pairBtn.focus();
      }
    });
  });
  hostInput.addEventListener("input", refreshPairBtn);

  function refreshPairBtn() {
    const pin = pinInputs.map(i => i.value).join("");
    pairBtn.disabled = !(pin.length === 6 && hostInput.value.trim().length > 0);
  }

  pairBtn.addEventListener("click", async () => {
    const pin = pinInputs.map(i => i.value).join("");
    const host = hostInput.value.trim().replace(/^https?:\/\//, "");
    pairStatus.textContent = "Conectando con el PC…";
    pairStatus.className = "status-line";
    try {
      const url = `http://${host}/api/pair`;
      const resp = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pin, device: navigator.userAgent.slice(0, 80) })
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || "PIN incorrecto o caducado");
      }
      const data = await resp.json();
      session = { host, token: data.token, pcName: data.pc_name || host };
      saveSession(session);
      pairStatus.textContent = "Vinculado. Entrando…";
      pairStatus.className = "status-line ok";
      setTimeout(bootApp, 400);
    } catch (err) {
      pairStatus.textContent = String(err.message || err);
      pairStatus.className = "status-line err";
    }
  });

  // =====================================================
  //  Main app wiring
  // =====================================================
  function bootApp() {
    showView("app");
    showPage("status");
    document.getElementById("acct-host").textContent = session.pcName || session.host;
    document.getElementById("set-host").textContent = session.pcName || session.host;
    document.getElementById("about-ver").textContent = "v0.1";

    // Settings UI wiring
    ["queue"].forEach(k => {
      const el = document.getElementById("n-" + k);
      if (!el) return;
      el.checked = settings.notify[k];
      el.addEventListener("change", (e) => {
        settings.notify[k] = e.target.checked; saveSettings(settings);
      });
    });
    document.getElementById("btn-unpair").addEventListener("click", unpair);

    connectWS();
    loadChampCatalog();   // fire-and-forget; re-renders champ-select once it's ready
    loadItemCatalog();    // fire-and-forget; item icons render once catalog is loaded
  }

  function unpair() {
    if (!confirm("¿Desvincular del PC? Tendrás que escanear el QR de nuevo.")) return;
    clearSession();
    session = null;
    closeWS();
    location.reload();
  }

  // =====================================================
  //  WebSocket to the PC
  // =====================================================
  function connectWS() {
    closeWS();
    const url = `ws://${session.host}/ws?token=${encodeURIComponent(session.token)}`;
    try {
      ws = new WebSocket(url);
    } catch (e) {
      setConn(false, "Error de conexión");
      scheduleReconnect();
      return;
    }
    ws.onopen = () => setConn(true, "");
    ws.onclose = (ev) => {
      setConn(false, ev.code === 4001 ? "Sesión caducada" : "");
      if (ev.code === 4001) { clearSession(); location.reload(); return; }
      scheduleReconnect();
    };
    ws.onerror = () => { setConn(false, "Error de conexión"); };
    ws.onmessage = (ev) => {
      try { handleServerEvent(JSON.parse(ev.data)); }
      catch (e) { console.warn("bad ws payload", e); }
    };
  }
  function closeWS() {
    if (wsReconnect) { clearTimeout(wsReconnect); wsReconnect = null; }
    if (ws) { try { ws.close(); } catch {}; ws = null; }
  }
  function scheduleReconnect() {
    if (wsReconnect) return;
    wsReconnect = setTimeout(() => { wsReconnect = null; connectWS(); }, 2500);
  }
  function setConn(on, note) {
    const dot = document.getElementById("conn-dot");
    dot.classList.toggle("conn-on", on);
    dot.classList.toggle("conn-off", !on);
    dot.title = on ? "Conectado al PC" : (note || "Sin conexión");
  }

  function send(payload) {
    if (ws && ws.readyState === 1) {
      ws.send(JSON.stringify(payload));
      return true;
    }
    return false;
  }

  function handleServerEvent(ev) {
    switch (ev.type) {
      case "snapshot":
        Object.assign(remoteState, ev.state);
        // Load bulk player stats from snapshot if available
        if (ev.player_stats) {
          Object.assign(playerStatsCache, ev.player_stats);
        }
        renderAll();
        break;
      case "patch":
        Object.assign(remoteState, ev.state);
        // If phase left champ-select, clear stats cache
        if (ev.state && ev.state.phase && ev.state.phase !== "champ-select") {
          playerStatsCache = {};
        }
        renderAll();
        break;
      case "player_stats":
        // Incremental: one player's stats arrived
        if (ev.puuid && ev.stats) {
          playerStatsCache[ev.puuid] = ev.stats;
          renderChampSelect();  // re-render to show the new stats
        }
        break;
      case "event":    logEvent(ev.at, ev.text); break;
      case "pong": break;
    }
  }

  // =====================================================
  //  Rendering
  // =====================================================
  function renderAll() {
    renderAccount();
    renderStatusCard();
    renderChampSelect();
  }
  function renderAccount() {
    const n = remoteState.account && remoteState.account.name || "Sin cuenta";
    document.getElementById("acct-name").textContent = n;
    document.getElementById("acct-avatar").textContent = n.slice(0, 1).toUpperCase() || "—";
    document.getElementById("set-account").textContent = n;
  }

  function renderStatusCard() {
    const card = document.getElementById("status-card");
    const phase = remoteState.phase || "idle";
    card.dataset.phase = phase;

    // Desktop panel: hide the status card entirely when not in relevant phases
    if (isDesktopMode && phase !== "champ-select" && phase !== "match-found") {
      card.hidden = true;
      return;
    }
    card.hidden = false;

    const pts = {
      idle: { tag: "FUERA DE COLA", title: "LISTO", sub: "El cliente no está en cola." },
      "in-queue": { tag: "EN COLA", title: "BUSCANDO PARTIDA", sub: "Tiempo en cola abajo." },
      "match-found": { tag: "¡ACCIÓN!", title: "PARTIDA ENCONTRADA", sub: "Acepta antes de que se acabe el tiempo." },
      "champ-select": { tag: "SELECCIÓN", title: "EN CHAMP SELECT", sub: "Mira abajo quién actúa ahora." },
      "in-game": { tag: "PARTIDA", title: "EN JUEGO", sub: "Nada que hacer desde aquí ahora mismo." },
      "no-client": { tag: "SIN CLIENTE", title: "SIN LEAGUE", sub: "AetherClient no detecta el League Client en el PC." }
    };
    const p = pts[phase] || pts.idle;
    document.getElementById("phase-label").textContent = p.tag;
    document.getElementById("phase-title").textContent = p.title;
    document.getElementById("phase-sub").textContent = p.sub;

    // Update titlebar status (desktop only)
    const tbStatus = document.getElementById("titlebar-status");
    if (tbStatus) {
      const acctName = (remoteState.account && remoteState.account.name) || "AetherClient";
      tbStatus.textContent = phase === "idle" ? acctName : acctName + " · " + p.tag;
    }

    // Timer
    const timerChip = document.getElementById("phase-timer-chip");
    const t = computeTimer(phase);
    if (t) { timerChip.hidden = false; document.getElementById("phase-timer").textContent = t; }
    else   { timerChip.hidden = true; }

    // The companion is read-only for matchmaking: no queue controls.
    const row = document.getElementById("action-row");
    row.innerHTML = "";
  }

  // Only importing a build / rune page into the League client is sent to the PC.
  // There is no queue, ready-check, pick or ban control (Riot ToS).
  function triggerAction(kind, payload) {
    if (kind !== "apply_build" && kind !== "apply_rune_page") return;
    send({type:"action", kind, payload});
  }

  function computeTimer(phase) {
    if (phase === "in-queue" && remoteState.queue && remoteState.queue.started_at) {
      return formatSec(Date.now()/1000 - remoteState.queue.started_at);
    }
    if (phase === "match-found" && remoteState.match && remoteState.match.deadline) {
      return formatSec(remoteState.match.deadline - Date.now()/1000) + " RESTAN";
    }
    if (phase === "champ-select" && remoteState.champSelect && remoteState.champSelect.action_deadline) {
      return formatSec(remoteState.champSelect.action_deadline - Date.now()/1000) + " PARA ACTUAR";
    }
    return null;
  }
  function formatSec(s) {
    s = Math.max(0, Math.round(s));
    const m = Math.floor(s/60), r = s % 60;
    return m ? `${m}:${String(r).padStart(2,"0")}` : `${r}s`;
  }

  // Re-render timers once a second
  setInterval(() => {
    if (document.hidden) return;
    const t = computeTimer(remoteState.phase);
    if (t) {
      document.getElementById("phase-timer-chip").hidden = false;
      document.getElementById("phase-timer").textContent = t;
    }
  }, 1000);

  // ============ Champion catalog (fetched once; cdragon primary, PC server fallback) ============
  let champsById = {};
  let champsLoaded = false;
  let iconBase = null;   // final icon URL base chosen below
  const CDRAGON_BASE = "https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/v1";
  async function loadChampCatalog() {
    if (champsLoaded) return;
    const tried = [];
    // Try cdragon first (fast CDN, cached by browser)
    try {
      const resp = await fetch(CDRAGON_BASE + "/champion-summary.json", {cache: "default"});
      if (resp.ok) {
        const arr = await resp.json();
        arr.forEach(c => { if (c.id > 0) champsById[c.id] = { name: c.name, alias: c.alias }; });
        champsLoaded = true;
        iconBase = CDRAGON_BASE + "/champion-icons";
        renderChampSelect();
        return;
      }
      tried.push("cdragon=" + resp.status);
    } catch (e) { tried.push("cdragon=" + e.message); }

    // Fall back to the PC proxy (works even on wifis that block cdragon)
    try {
      const url = `http://${session.host}/api/champions?token=${encodeURIComponent(session.token)}`;
      const resp = await fetch(url);
      if (resp.ok) {
        const arr = await resp.json();
        arr.forEach(c => { if (c.id > 0) champsById[c.id] = { name: c.name, alias: c.alias }; });
        champsLoaded = true;
        iconBase = `http://${session.host}/api/champ-icon`;  // icons proxied too
        renderChampSelect();
        return;
      }
      tried.push("proxy=" + resp.status);
    } catch (e) { tried.push("proxy=" + e.message); }
    console.warn("champion catalog failed to load:", tried.join(", "));
  }

  function champName(id) {
    if (!id) return "—";
    return (champsById[id] && champsById[id].name) || `#${id}`;
  }
  // Summoner spell ID → short name (so item/build cards don't just show "#4")
  const SUMMONERS = {
    1: "Cleanse", 3: "Exhaust", 4: "Flash", 6: "Ghost", 7: "Heal",
    11: "Smite", 12: "Teleport", 13: "Clarity", 14: "Ignite",
    21: "Barrier", 32: "Mark"
  };
  function summonerName(id) { return SUMMONERS[id] || `#${id}`; }
  function champIcon(id) {
    if (!id || !iconBase) return null;
    return `${iconBase}/${id}${iconBase.includes("/api/") ? `?token=${encodeURIComponent(session.token)}` : ".png"}`;
  }

  // ============ Item catalog (fetched once; DDragon via PC proxy) ============
  let itemsById = {};
  let itemsLoaded = false;
  async function loadItemCatalog() {
    if (itemsLoaded) return;
    try {
      const url = `http://${session.host}/api/items?token=${encodeURIComponent(session.token)}`;
      const resp = await fetch(url);
      if (resp.ok) {
        itemsById = await resp.json();     // { "1001": {name, gold}, ... }
        itemsLoaded = true;
      }
    } catch (e) { console.warn("item catalog failed:", e.message); }
  }
  function itemName(id) {
    if (!id) return "—";
    const info = itemsById[String(id)];
    return info ? info.name : `#${id}`;
  }
  function itemIconUrl(id) {
    if (!id) return null;
    return `http://${session.host}/api/item-icon/${id}?token=${encodeURIComponent(session.token)}`;
  }
  /** Render an item icon <img> + tooltip with name. Falls back to text chip if icon fails. */
  function itemChip(id, extraClass) {
    const cls = extraClass ? `cs-item-chip ${extraClass}` : "cs-item-chip";
    const name = itemName(id);
    const safeName = name.replace(/'/g, "\\'");
    const iconUrl = itemIconUrl(id);
    if (iconUrl) {
      // On img error: swap parent from icon-chip to text-chip
      const fallback = `this.parentElement.className='cs-chip ${extraClass||""}';this.parentElement.textContent='${safeName}';`;
      return `<span class="${cls}" title="${name}"><img src="${iconUrl}" alt="${name}" onerror="${fallback}"></span>`;
    }
    return `<span class="cs-chip ${extraClass || ''}">${name}</span>`;
  }

  // ============ Player stats helpers ============
  const TIER_SHORT = {
    IRON: "I", BRONZE: "B", SILVER: "S", GOLD: "G", PLATINUM: "P",
    EMERALD: "E", DIAMOND: "D", MASTER: "M", GRANDMASTER: "GM", CHALLENGER: "C"
  };
  const TIER_ORDER = ["IRON","BRONZE","SILVER","GOLD","PLATINUM","EMERALD","DIAMOND","MASTER","GRANDMASTER","CHALLENGER"];

  function formatRank(entry) {
    if (!entry) return null;
    const tier = entry.tier || "UNRANKED";
    if (tier === "UNRANKED") return null;
    const abbr = TIER_SHORT[tier] || tier.charAt(0);
    // Master+ has no division
    const div = ["MASTER","GRANDMASTER","CHALLENGER"].includes(tier) ? "" : (entry.rank || "");
    return { abbr, div, lp: entry.lp || 0, tier: tier.toLowerCase(), full: `${tier} ${div} ${entry.lp}LP`.trim() };
  }

  function buildPlayerStatsHTML(stats) {
    const parts = [];

    // Rank badge (solo queue priority, fallback to flex)
    const soloRank = formatRank(stats.ranked && stats.ranked.solo);
    const flexRank = formatRank(stats.ranked && stats.ranked.flex);
    const rank = soloRank || flexRank;
    const queueLabel = soloRank ? "" : (flexRank ? "F" : "");
    if (rank) {
      parts.push(`<span class="cs-stat-rank tier-${rank.tier}" title="${rank.full}${queueLabel ? ' (Flex)' : ' (Solo/Duo)'}">${rank.abbr}${rank.div}</span>`);
    }

    // Winrate
    const wr = stats.ranked && (stats.ranked.solo || stats.ranked.flex);
    if (wr && wr.winrate !== undefined && wr.games > 0) {
      const wrClass = wr.winrate >= 55 ? "high" : (wr.winrate < 48 ? "low" : "mid");
      parts.push(`<span class="cs-stat-wr ${wrClass}" title="${wr.wins}W ${wr.losses}L (${wr.games})">${wr.winrate}%</span>`);
    }

    // Mastery level on current champ
    if (stats.mastery && stats.mastery.level) {
      const pts = stats.mastery.points >= 1000 ? Math.round(stats.mastery.points / 1000) + "k" : stats.mastery.points;
      parts.push(`<span class="cs-stat-mastery" title="Maestría ${stats.mastery.level} · ${stats.mastery.points} pts">M${stats.mastery.level}</span>`);
    }

    // Mini match history (last 5 — W/L dots)
    if (stats.recent_matches && stats.recent_matches.length > 0) {
      const dots = stats.recent_matches.slice(0, 5).map(m => {
        const cls = m.win ? "win" : "loss";
        const kda = `${m.kills}/${m.deaths}/${m.assists}`;
        return `<span class="cs-match-dot ${cls}" title="${kda}"></span>`;
      }).join("");
      parts.push(`<span class="cs-stat-history">${dots}</span>`);
    }

    if (parts.length === 0) return "";
    return `<div class="cs-slot-stats">${parts.join("")}</div>`;
  }

  // ============ Champ-select rendering ============
  function renderChampSelect() {
    const panel = document.getElementById("cs-list");
    const cs = remoteState.champSelect;
    if (!cs || !cs.slots || cs.slots.length === 0) {
      panel.innerHTML = '<div class="cs-empty">Sin champ select activo.</div>';
      return;
    }

    panel.innerHTML = "";

    // Three-column layout wrappers. In mobile CSS these are display:contents (invisible to the
    // layout), so children stack vertically like before. In desktop CSS the panel becomes a
    // CSS Grid and each wrapper becomes an actual column.
    const leftCol = document.createElement("div");
    leftCol.className = "cs-grid-left";
    const centerCol = document.createElement("div");
    centerCol.className = "cs-grid-center";
    const rightCol = document.createElement("div");
    rightCol.className = "cs-grid-right";
    // Append these containers up front so children that get appended later actually land in them
    panel.appendChild(leftCol);
    panel.appendChild(centerCol);
    panel.appendChild(rightCol);
    // Shim: for the rest of this function, redefine panel to be centerCol so existing appendChild
    // calls go there; teams append explicitly to leftCol/rightCol.
    const centerPanel = centerCol;

    // Phase banner + my-action callout (center column)
    const header = document.createElement("div");
    header.className = "cs-header";
    const phaseLabel = { PLANNING: "PLANIFICACIÓN", BAN_PICK: "BAN / PICK", FINALIZATION: "FINAL" }[cs.timer_phase] || cs.timer_phase || "—";
    header.innerHTML = `<div class="cs-phase">${phaseLabel}</div>`;
    centerPanel.appendChild(header);

    // Bans strip — show both locked bans (solid) and in-progress hovers (dashed) so you can see
    // live what every ally and enemy is about to ban as it happens.
    const bansRow = document.createElement("div");
    bansRow.className = "cs-bans";
    const addBans = (label, locked, hovers, side) => {
      const line = document.createElement("div");
      line.className = "cs-bans-line " + side;
      line.innerHTML = `<span class="cs-bans-label">${label}</span>`;
      const grid = document.createElement("div");
      grid.className = "cs-bans-grid";
      // Merge: completed first, then hovers in order, pad to 5
      const entries = [];
      (locked || []).forEach(id => entries.push({id, state: "locked"}));
      (hovers || []).forEach(id => entries.push({id, state: "hover"}));
      while (entries.length < 5) entries.push({id: 0, state: "empty"});
      entries.slice(0, 5).forEach(({id, state}) => {
        const cell = document.createElement("div");
        cell.className = "cs-ban-cell " + state;
        if (id) {
          const icon = champIcon(id);
          if (icon) cell.innerHTML = `<img src="${icon}" alt="${champName(id)}">`;
          else cell.textContent = String(id);
        }
        grid.appendChild(cell);
      });
      line.appendChild(grid);
      bansRow.appendChild(line);
    };
    addBans("BANS", cs.my_team_bans, cs.my_team_hover_bans, "ally");
    addBans("BANS", cs.their_team_bans, cs.their_team_hover_bans, "enemy");
    centerPanel.appendChild(bansRow);

    // Team grids
    const addTeamBlock = (title, slots, sideClass) => {
      const box = document.createElement("div");
      box.className = "cs-team " + sideClass;
      box.innerHTML = `<div class="cs-team-title">${title}</div>`;
      const grid = document.createElement("div");
      grid.className = "cs-team-grid";
      slots.forEach(s => {
        const row = document.createElement("div");
        const classes = ["cs-slot-v2"];
        if (s.is_me) classes.push("me");
        if (s.in_progress) classes.push("active");
        row.className = classes.join(" ");
        const icon = champIcon(s.champion_id);
        const banId = s.ban_locked_id || s.ban_hover_id;
        const banIcon = banId ? champIcon(banId) : null;
        const banState = s.ban_locked_id ? "locked" : "hover";

        // Build player stats HTML if available
        const stats = s.puuid ? playerStatsCache[s.puuid] : null;
        let statsHTML = "";
        if (stats) {
          statsHTML = buildPlayerStatsHTML(stats);
        } else if (s.puuid && Object.keys(playerStatsCache).length > 0) {
          // Stats are loading for other players but not this one yet
          statsHTML = `<div class="cs-slot-stats loading"><span class="cs-stats-loading">⏳</span></div>`;
        }

        row.innerHTML = `
          <div class="cs-slot-avatar">${icon ? `<img src="${icon}" alt="">` : `<span>${s.role}</span>`}</div>
          <div class="cs-slot-body">
            <div class="cs-slot-top"><span class="cs-slot-role">${s.role}</span><span class="cs-slot-name">${s.summoner}</span></div>
            <div class="cs-slot-champ">${champName(s.champion_id)}</div>
            ${statsHTML}
          </div>
          ${banId ? `<div class="cs-slot-ban ${banState}" title="${s.ban_locked_id ? "Baneó" : "Baneando"} ${champName(banId)}">${banIcon ? `<img src="${banIcon}" alt="">` : "✕"}</div>` : ""}
          <div class="cs-slot-flag">${s.in_progress ? (s.action === "ban" ? "BAN" : "PICK") + " · AHORA" : ""}</div>
        `;
        grid.appendChild(row);
      });
      box.appendChild(grid);
      return box;
    };
    const allies = (cs.slots || []).filter(s => s.is_ally);
    const enemies = (cs.slots || []).filter(s => !s.is_ally);
    // Teams go to the side columns (ally = left, enemy = right). On mobile these columns are
    // display:contents so the teams just stack vertically below the center stuff.
    leftCol.appendChild(addTeamBlock("TU EQUIPO", allies, "ally"));
    if (enemies.length) rightCol.appendChild(addTeamBlock("ENEMIGO", enemies, "enemy"));

    // ============= Champion builds (Itero-style cards) =============
    const info = cs.my_champ_builds || {};
    if (info.builds && info.builds.length > 0) {
      // Filter builds by detected lane/role when available. LCU position names differ from build
      // role names, so we map them: MIDDLE→MID, BOTTOM→ADC, UTILITY→SUPPORT. If no role is
      // detected (Practice Tool, blind pick, early phase) we fall back to showing all builds.
      const LCU_TO_BUILD_ROLE = {TOP:"TOP", JUNGLE:"JUNGLE", MIDDLE:"MID", BOTTOM:"ADC", UTILITY:"SUPPORT"};
      const myRole = (cs.my_role || "").toUpperCase();
      const buildRole = LCU_TO_BUILD_ROLE[myRole] || "";
      let filteredBuilds = info.builds;
      if (buildRole) {
        const matched = info.builds.filter(b => (b.role || "").toUpperCase() === buildRole);
        if (matched.length > 0) filteredBuilds = matched;
        // If no builds match the role, show all as fallback (champion may only have off-role builds)
      }

      // ---- Variantes: cada build es una opcion independiente identificada por (role, build_type) ----
      // build_type cae a "most_played" si falta. Se descartan duplicados: misma clave (role,build_type)
      // o contenido identico (p.ej. "Mejor WR" igual que "Mas jugada") -> si solo hay una, sin selector.
      const roleOf = b => (b.role || "").toUpperCase();
      const typeOf = b => b.build_type || "most_played";
      const seenKeys = new Set(), seenSigs = new Set();
      const variants = [];
      filteredBuilds.forEach(b => {
        const k = roleOf(b) + "|" + typeOf(b);
        const sig = JSON.stringify([roleOf(b), (b.runes || {}).selected_perk_ids, b.core_items, b.starting_items, b.situational_items]);
        if (seenKeys.has(k) || seenSigs.has(sig)) return;
        seenKeys.add(k); seenSigs.add(sig);
        variants.push(b);
      });
      const roles = [...new Set(variants.map(roleOf))];
      const champKey = String(cs.my_champ_id || info.name || "champ");
      const sel = buildSelection[champKey] || {};
      const selRole = roles.includes(sel.role) ? sel.role : (roles.includes(buildRole) ? buildRole : roles[0]);
      const roleVariants = variants.filter(b => roleOf(b) === selRole);
      const selectedBuild = roleVariants.find(b => typeOf(b) === sel.type) || roleVariants[0];
      const statOf = (b, tag) => {
        const m = String(b.notes || "").match(new RegExp(tag + ":\\s*([\\d.]+)%"));
        return m ? m[1] + "%" : "";
      };
      const archOf = b => b.archetype || ((String(b.name || "").match(/^\[([^\]]+)\]/) || [])[1] || "");

      const box = document.createElement("div");
      box.className = "cs-builds";
      const tierBadge = info.tier ? `<span class="cs-build-tier tier-${info.tier}">${info.tier}</span>` : "";
      box.innerHTML = `
        <div class="cs-builds-head">
          <div class="cs-builds-title">BUILDS · ${info.name || ""}</div>
          ${tierBadge}
        </div>
      `;
      const addTabs = (items, isActive, onPick, labelOf, subOf) => {
        const row = document.createElement("div");
        row.className = "cs-build-tabs";
        items.forEach(it => {
          const t = document.createElement("button");
          t.type = "button";
          t.className = "cs-build-tab" + (isActive(it) ? " active" : "");
          t.textContent = labelOf(it);
          const subTxt = subOf ? subOf(it) : "";
          if (subTxt) {
            const s = document.createElement("small");
            s.textContent = subTxt;
            t.appendChild(s);
          }
          t.addEventListener("click", () => { onPick(it); renderChampSelect(); });
          row.appendChild(t);
        });
        box.appendChild(row);
      };
      // Selector de rol (solo si no se detecto el rol y hay builds de varios roles)
      if (roles.length > 1) {
        addTabs(roles, r => r === selRole,
          r => { buildSelection[champKey] = {role: r, type: ""}; },
          r => r, null);
      }
      // Selector de variante: Mas jugada (PR) vs Mejor Win Rate (WR), solo si hay mas de una
      if (roleVariants.length > 1) {
        addTabs(roleVariants, b => b === selectedBuild,
          b => { buildSelection[champKey] = {role: selRole, type: typeOf(b)}; },
          b => (typeOf(b) === "highest_winrate" ? "MEJOR WR" : "MÁS JUGADA") + (archOf(b) ? " · " + archOf(b) : ""),
          b => [statOf(b, "PR") && ("PR " + statOf(b, "PR")), statOf(b, "WR") && ("WR " + statOf(b, "WR"))].filter(Boolean).join(" · "));
      }
      [selectedBuild].forEach(b => {
        const card = document.createElement("div");
        card.className = "cs-build-card";
        const summaryItems = (b.core_items || []).concat(b.situational_items || []).slice(0, 6);
        card.innerHTML = `
          <div class="cs-build-head">
            <div>
              <div class="cs-build-name">${b.name || "Build"}</div>
              <div class="cs-build-sub">${b.role || ""}${b.tier ? ` · ${b.tier}` : ""}${archOf(b) ? ` · ${archOf(b)}` : ""}</div>
            </div>
            ${b.build_url ? `<a class="cs-build-src" href="${b.build_url}" target="_blank" rel="noopener">fuente</a>` : ""}
          </div>
          ${b.notes ? `<div class="cs-build-notes">${b.notes}</div>` : ""}
          <div class="cs-build-row">
            <div class="cs-build-label">SPELLS</div>
            <div class="cs-build-items">
              ${(b.summoner_spells || []).map(id => `<span class="cs-chip">${summonerName(id)}</span>`).join("")}
            </div>
          </div>
          <div class="cs-build-row">
            <div class="cs-build-label">INICIO</div>
            <div class="cs-build-items">
              ${(b.starting_items || []).map(id => itemChip(id, "")).join("")}
            </div>
          </div>
          <div class="cs-build-row">
            <div class="cs-build-label">CORE</div>
            <div class="cs-build-items">
              ${(b.core_items || []).map(id => itemChip(id, "core")).join("")}
            </div>
          </div>
          ${(b.situational_items || []).length ? `
          <div class="cs-build-row">
            <div class="cs-build-label">SITUA</div>
            <div class="cs-build-items">
              ${b.situational_items.map(id => itemChip(id, "dim")).join("")}
            </div>
          </div>` : ""}
          <div class="cs-build-actions">
            <button class="cs-build-btn primary">APLICAR BUILD</button>
            <button class="cs-build-btn ghost">COPIAR ITEMS</button>
          </div>
        `;
        const [applyBtn, copyBtn] = card.querySelectorAll(".cs-build-btn");
        applyBtn.addEventListener("click", () => {
          // Equipa SOLO la build elegida: runas (9 perks), hechizos y un unico Item Set.
          const blocksOf = v => [
            {label: "Inicio",       items: v.starting_items || []},
            {label: "Core",         items: v.core_items || []},
            {label: "Situacional",  items: v.situational_items || []},
          ].filter(blk => blk.items.length > 0);
          triggerAction("apply_build", {
            name: b.name,
            rune_page_name: [archOf(b), roleOf(b), typeOf(b) === "highest_winrate" ? "WR" : "PR"].filter(Boolean).join(" "),
            champion_id: info.builds && info === remoteState.champSelect.my_champ_builds
              ? remoteState.champSelect.my_champ_id
              : 0,
            primary_style_id: b.runes.primary_style_id,
            sub_style_id: b.runes.sub_style_id,
            selected_perk_ids: b.runes.selected_perk_ids,
            summoner_spells: b.summoner_spells || [],
            item_blocks: blocksOf(b),
          });
        });
        copyBtn.addEventListener("click", async () => {
          const all = [
            ...(b.starting_items || []),
            ...(b.core_items || []),
            ...(b.situational_items || []),
          ];
          try {
            await navigator.clipboard.writeText(all.join(", "));
            copyBtn.textContent = "✓ COPIADO";
            setTimeout(() => copyBtn.textContent = "COPIAR ITEMS", 1500);
          } catch (e) {
            copyBtn.textContent = "ERROR";
          }
        });
        box.appendChild(card);
      });
      // Matchups
      const mu = info.matchups || {};
      if ((mu.counters && mu.counters.length) || (mu.strong_against && mu.strong_against.length)) {
        const muBox = document.createElement("div");
        muBox.className = "cs-matchups";
        const row = (label, ids, cls) => ids && ids.length ? `
          <div class="cs-mu-row">
            <span class="cs-mu-label ${cls}">${label}</span>
            <div class="cs-mu-grid">
              ${ids.map(id => {
                const icon = champIcon(id);
                return `<span class="cs-mu-cell" title="${champName(id)}">${icon ? `<img src="${icon}" alt="">` : `#${id}`}</span>`;
              }).join("")}
            </div>
          </div>` : "";
        muBox.innerHTML = row("TE COUNTEREAN", mu.counters, "bad") + row("CUENTEREAS A", mu.strong_against, "good");
        box.appendChild(muBox);
      }
      centerPanel.appendChild(box);
    }

    // Rune pages — only show Riot's recommended ones. User's own pages and Bussy Script
    // templates are redundant since the build card already auto-imports the correct runes.
    if (cs.rune_pages && cs.rune_pages.length > 0) {
      const rec = cs.rune_pages.filter(p => p.source === "recommended");

      const makeRow = (title, pages) => {
        if (!pages.length) return;
        const runes = document.createElement("div");
        runes.className = "cs-runes";
        runes.innerHTML = `<div class="cs-runes-title">${title}</div>`;
        const grid = document.createElement("div");
        grid.className = "cs-runes-grid";
        pages.forEach(p => {
          const btn = document.createElement("button");
          btn.className = "cs-rune-chip" + (p.current ? " current" : "") + " recommended";
          const flag = p.current ? '<span class="cs-rune-flag">ACTUAL</span>' : '<span class="cs-rune-flag">RIOT</span>';
          btn.innerHTML = `<span class="cs-rune-name">${p.name}</span>${flag}`;
          btn.addEventListener("click", () => triggerAction("apply_rune_page", {
            page_id: p.id,
            primary_style_id: p.primary_style_id,
            sub_style_id: p.sub_style_id,
            selected_perk_ids: p.selected_perk_ids,
            name: p.name,
          }));
          grid.appendChild(btn);
        });
        runes.appendChild(grid);
        centerPanel.appendChild(runes);
      };
      if (rec.length) {
        makeRow("RECOMENDADAS POR RIOT", rec);
      }
    }
  }

  function logEvent(at, text) {
    const list = document.getElementById("event-list");
    if (list.querySelector(".muted-event")) list.innerHTML = "";
    const row = document.createElement("div");
    row.className = "event";
    const d = at ? new Date(at * 1000) : new Date();
    row.innerHTML = `<span class="ev-time">${String(d.getHours()).padStart(2,"0")}:${String(d.getMinutes()).padStart(2,"0")}</span><span>${text}</span>`;
    list.prepend(row);
    while (list.children.length > 20) list.lastChild.remove();
  }

  // =====================================================
  //  Boot
  // =====================================================
  // Desktop sub-app mode: the Chrome --app window runs on 127.0.0.1 next to the server, so we
  // skip the pairing screen, grab a local-only token automatically, and drop the user straight
  // into the live champ-select view. Same features as mobile, zero pair friction.
  const isDesktopMode = new URLSearchParams(location.search).get("desktop") === "1";

  async function tryLocalAutoPair() {
    try {
      const resp = await fetch("/api/local-token", {cache: "no-store"});
      if (!resp.ok) return false;
      const data = await resp.json();
      session = { host: location.host, token: data.token, pcName: data.pc_name || "PC" };
      saveSession(session);
      return true;
    } catch (e) {
      console.warn("local-token fetch failed", e);
      return false;
    }
  }

  if (isDesktopMode) {
    document.body.classList.add("desktop-mode");

    // ---- Custom titlebar (replaces the Windows chrome) ----
    const titlebar = document.createElement("div");
    titlebar.className = "desktop-titlebar";
    titlebar.innerHTML = `
      <div class="titlebar-brand">
        <span class="titlebar-mark"></span>
        <span class="titlebar-name">BUSSY SCRIPTS</span>
      </div>
      <span class="titlebar-sep">|</span>
      <span class="titlebar-status" id="titlebar-status">AetherClient</span>
      <div class="titlebar-spacer"></div>
      <div class="titlebar-controls">
        <button class="titlebar-btn minimize" title="Minimizar">
          <svg viewBox="0 0 24 24"><line x1="5" y1="12" x2="19" y2="12"/></svg>
        </button>
        <button class="titlebar-btn close" title="Cerrar">
          <svg viewBox="0 0 24 24"><line x1="6" y1="6" x2="18" y2="18"/><line x1="6" y1="18" x2="18" y2="6"/></svg>
        </button>
      </div>`;
    document.body.prepend(titlebar);

    // Wire titlebar buttons — use pywebview API if available, fallback to window methods
    titlebar.querySelector(".minimize").addEventListener("click", () => {
      if (window.pywebview && pywebview.api) { pywebview.api.minimize(); }
      else { window.blur(); }
    });
    titlebar.querySelector(".close").addEventListener("click", () => {
      if (window.pywebview && pywebview.api) { pywebview.api.close_window(); }
      else { window.close(); }
    });

    // Fresh token every open so stale localStorage from a previous server never blocks us.
    (async () => {
      const ok = await tryLocalAutoPair();
      if (ok) bootApp();
      else {
        // Last resort — if the server moved or isn't reachable, show pair as a fallback but hint.
        showView("pair");
        const st = document.getElementById("pair-status");
        if (st) { st.textContent = "No se pudo autenticar localmente. El servidor del PC no responde."; st.className = "status-line err"; }
      }
    })();
  } else if (session && session.token && session.host) {
    bootApp();
  } else {
    showView("pair");
    refreshPairBtn();
    if (hostInput.value) pinInputs[0].focus();
  }

  // Register service worker (lets the user "install" the page as an app on Android)
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }

  // Dev-only: ?demo=1 lets the host preview UI states without a real server.
  if (new URLSearchParams(location.search).get("demo") === "1") {
    window.__bussyDemo = (state) => { Object.assign(remoteState, state); renderAll(); };
    window.__bussyEvent = (payload) => handleServerEvent(payload);
  }
})();
