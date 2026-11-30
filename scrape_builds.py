#!/usr/bin/env python3
"""
scrape_builds.py — Generador de champion_builds.json (builds, runas y matchups).

El cliente solo lee champion_builds.json en local; la actualizacion se hace en segundo plano
(builds_updater.py) escribiendo en champion_builds.json.tmp y sustituyendo el archivo con os.replace().

Descarga las builds mas populares (runas, items, hechizos, skill order) y los matchups
(strong_against / weak_against con win_rate) de TODOS los campeones en TODOS sus roles
(Emerald+) y genera champion_builds.json compatible con lcu.py.

Modulo importable (sin efectos secundarios al importar): la app llama a
run_build_update(output_path, on_progress=None) desde un hilo daemon para la
auto-actualizacion por parche. El CLI de abajo sigue funcionando igual.

Requisitos:
  pip install requests beautifulsoup4

Uso:
  python scrape_builds.py                       # Scrape completo
  python scrape_builds.py --test Aatrox         # Probar con un campeon
  python scrape_builds.py --resume              # Reanudar scrape anterior
  python scrape_builds.py --output builds.json  # Ruta personalizada

Autor: AutoLogger by Gasson
"""

import json
import re
import sys
import time
import argparse
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

# ─── Dependency check ────────────────────────────────────────────────
# Importable desde la app: nada de sys.exit() ni print() al importar; el CLI (main) muestra el aviso.
try:
    import requests
    from bs4 import BeautifulSoup
except ImportError as _exc:
    raise ImportError("scrape_builds necesita 'requests' y 'beautifulsoup4' (pip install requests beautifulsoup4)") from _exc


# ─── Constants ───────────────────────────────────────────────────────
DDRAGON_VERSIONS = "https://ddragon.leagueoflegends.com/api/versions.json"
DDRAGON_CHAMPIONS = "https://ddragon.leagueoflegends.com/cdn/{v}/data/en_US/champion.json"
DDRAGON_RUNES     = "https://ddragon.leagueoflegends.com/cdn/{v}/data/en_US/runesReforged.json"
DDRAGON_SPELLS    = "https://ddragon.leagueoflegends.com/cdn/{v}/data/en_US/summoner.json"
DDRAGON_ITEMS     = "https://ddragon.leagueoflegends.com/cdn/{v}/data/en_US/item.json"

SOURCE_BASE = "https://www.op.gg"   # unica referencia tecnica a la fuente de datos (dev tool)

ROLES = ["top", "jungle", "mid", "adc", "support"]
ROLE_UPPER = {"top": "TOP", "jungle": "JUNGLE", "mid": "MID", "adc": "ADC", "support": "SUPPORT"}

# Matchups: partidas minimas por enfrentamiento para fiarse del WR y cuantos rivales se guardan por lista
MATCHUP_MIN_GAMES = 300
MATCHUP_TOP_N = 5

# Rune tree style IDs
RUNE_TREES = {8000, 8100, 8200, 8300, 8400}

# Stat shard IDs
STAT_SHARDS = {5001, 5002, 5003, 5005, 5007, 5008, 5010, 5011, 5013}

# Filas legales de stat shards en el cliente (Offense / Flex / Defense)
SHARD_ROW_1 = {5008, 5005, 5007}   # Adaptive Force, Attack Speed, Ability Haste
SHARD_ROW_2 = {5008, 5010, 5001}   # Adaptive Force, Move Speed, Health Scaling
SHARD_ROW_3 = {5011, 5001, 5013}   # Health, Health Scaling, Tenacity & Slow Resist
SHARD_ROWS = (SHARD_ROW_1, SHARD_ROW_2, SHARD_ROW_3)
SHARD_DEFAULTS = (5008, 5008, 5001)  # valores seguros por fila si falta alguno


def normalize_shards(candidates) -> list[int]:
    """Devuelve exactamente [shard_fila1, shard_fila2, shard_fila3], todos legales.

    Primero respeta la posicion (candidato i -> fila i) si es legal en esa fila;
    luego rellena filas libres con el primer candidato sin usar que sea legal
    en ella; si no hay, usa SHARD_DEFAULTS. Nunca devuelve un ID fuera de su fila.
    """
    cands: list[int] = []  # los invalidos se conservan como 0 para no desplazar posiciones
    for c in candidates or []:
        try:
            c = int(c)
        except (TypeError, ValueError):
            c = 0
        cands.append(c if c in STAT_SHARDS else 0)

    out: list[int | None] = [None, None, None]
    used: set[int] = set()
    for i, row in enumerate(SHARD_ROWS):  # pasada 1: por posicion
        if i < len(cands) and cands[i] in row:
            out[i] = cands[i]
            used.add(i)
    for i in (2, 0, 1):  # pasada 2: fila mas restrictiva primero
        if out[i] is not None:
            continue
        for j, c in enumerate(cands):
            if j not in used and c in SHARD_ROWS[i]:
                out[i] = c
                used.add(j)
                break
        else:
            out[i] = SHARD_DEFAULTS[i]
    return [int(x) for x in out]

# Summoner spell name → ID mapping (DDragon key → game ID)
SPELL_KEY_TO_ID = {
    "SummonerFlash":    4,   "SummonerIgnite":   14,  "SummonerTeleport": 12,
    "SummonerExhaust":  3,   "SummonerHeal":     7,   "SummonerBarrier":  21,
    "SummonerSmite":    11,  "SummonerCleanse":  1,   "SummonerGhost":    6,
    "SummonerDot":      14,  "SummonerHaste":    6,   "SummonerBoost":    1,
    "SummonerMana":     13,  "SummonerSnowball": 32,
}

SPELL_FRAGMENT_TO_ID = {
    "flash": 4, "ignite": 14, "teleport": 12, "exhaust": 3,
    "heal": 7, "barrier": 21, "smite": 11, "cleanse": 1,
    "ghost": 6, "dot": 14, "haste": 6, "boost": 1,
    "snowball": 32, "mark": 32,
}

# Known starting item IDs (for classification)
STARTER_ITEM_IDS = {
    1054, 1055, 1056,  # Doran's Shield, Blade, Ring
    1082,              # Dark Seal
    1083,              # Cull
    1036,              # Long Sword
    1058,              # Needlessly Large Rod
    1039, 1041,        # Jungle items
    1101, 1102, 1103,  # Jungle pets
    2003, 2010, 2031, 2033,  # Potions
    2051, 2055,        # Guardian's Horn, Control Ward
    3850, 3851, 3854, 3855, 3858, 3859, 3860, 3862, 3863, 3864,  # Support items
    1037, 1038, 1042, 1043,  # Component starters
    3070,              # Tear
    2022,              # Glowing Mote
}

# Known boot IDs
BOOT_IDS = {3006, 3009, 3020, 3047, 3111, 3117, 3158}

PROGRESS_FILE = ".scrape_progress.json"

# ─── Logging ─────────────────────────────────────────────────────────
# Sin basicConfig al importar (pisaria el log de la app): lo configura main() solo en modo CLI.
log = logging.getLogger("scraper")


# ─── DDragon loader ─────────────────────────────────────────────────
class DDragon:
    """Static game data from Riot's DDragon CDN."""

    def __init__(self):
        self.version: str = ""
        self.champions: dict = {}       # lowercase_key -> {id, name, key}
        self.champ_by_id: dict = {}     # int_id -> {name, key}
        self.rune_lookup: dict = {}     # perk_id -> {name, tree_id, slot_idx}
        self.rune_trees: dict = {}      # tree_id -> tree_name
        self.rune_tree_slots: dict = {} # tree_id -> [[slot0_perk_ids], [slot1_perk_ids], ...]
        self.spell_lookup: dict = {}    # spell_id -> name
        self.item_lookup: dict = {}     # item_id -> {tags:set, stats:set, lethality:bool}
        self._sess = requests.Session()
        self._sess.headers["User-Agent"] = "AutoLogger-Scraper/2.0"
        self._norm_index: dict = {}     # clave/nombre normalizado -> {id, name, key} (se construye en resolve())

    @staticmethod
    def _norm(text) -> str:
        """'Wukong' / "Kai'Sa" / 'Dr. Mundo' / 'Nunu & Willump' -> solo [a-z0-9] en minusculas."""
        return re.sub(r"[^a-z0-9]", "", str(text or "").lower())

    def resolve(self, key=None, name=None) -> dict | None:
        """Campeon de Data Dragon {id, name, key} a partir de la clave de la fuente y/o su nombre visible.

        Prioriza la clave ('monkeyking' -> MonkeyKing/Wukong) y cae al nombre ('Wukong', "Kha'Zix").
        Devuelve None si no hay coincidencia exacta: NUNCA se sustituye por otro campeon.
        """
        if not self._norm_index or len(self._norm_index) < len(self.champions):
            idx: dict = {}
            for rec in self.champions.values():
                idx[self._norm(rec["name"])] = rec
            for rec in self.champions.values():     # el id de DDragon gana si un nombre colisionara
                idx[self._norm(rec["key"])] = rec
            self._norm_index = idx
        for cand in (key, name):
            n = self._norm(cand)
            if n and n in self._norm_index:
                return self._norm_index[n]
        return None

    def load(self):
        log.info("📦 Cargando datos de DDragon...")
        # Version
        r = self._sess.get(DDRAGON_VERSIONS, timeout=15)
        r.raise_for_status()
        self.version = r.json()[0]
        log.info(f"   Parche: {self.version}")

        # Champions
        r = self._sess.get(DDRAGON_CHAMPIONS.format(v=self.version), timeout=15)
        r.raise_for_status()
        for _k, info in r.json()["data"].items():
            cid = int(info["key"])
            rec = {"id": cid, "name": info["name"], "key": info["id"]}
            self.champions[info["id"].lower()] = rec
            self.champ_by_id[cid] = rec
        log.info(f"   {len(self.champions)} campeones")

        # Runes (with tree slot structure)
        r = self._sess.get(DDRAGON_RUNES.format(v=self.version), timeout=15)
        r.raise_for_status()
        for tree in r.json():
            tid = tree["id"]
            self.rune_trees[tid] = tree["name"]
            slots = []
            for slot_idx, slot in enumerate(tree["slots"]):
                slot_perk_ids = []
                for rune in slot["runes"]:
                    self.rune_lookup[rune["id"]] = {"name": rune["name"], "tree_id": tid, "slot_idx": slot_idx}
                    slot_perk_ids.append(rune["id"])
                slots.append(slot_perk_ids)
            self.rune_tree_slots[tid] = slots

        # Summoner spells
        r = self._sess.get(DDRAGON_SPELLS.format(v=self.version), timeout=15)
        r.raise_for_status()
        for _k, info in r.json()["data"].items():
            sid = int(info["key"])
            self.spell_lookup[sid] = info["name"]

        # Items (tags/stats para clasificar arquetipos). Si falla, el scrape sigue sin arquetipo.
        try:
            r = self._sess.get(DDRAGON_ITEMS.format(v=self.version), timeout=15)
            r.raise_for_status()
            for k, info in r.json()["data"].items():
                self.item_lookup[int(k)] = {
                    "tags": set(info.get("tags") or []),
                    "stats": set((info.get("stats") or {}).keys()),
                    "lethality": "lethality" in (info.get("description") or "").lower(),
                }
        except Exception as exc:
            log.warning(f"   ⚠️  No se pudo cargar item.json ({exc}) — arquetipo = Mixed")

        log.info(f"   {len(self.rune_lookup)} runas, {len(self.spell_lookup)} hechizos, "
                 f"{len(self.item_lookup)} items\n")


# ─── Meta Scraper ───────────────────────────────────────────────────
class MetaScraper:
    """Scrapes the meta champion build pages (HTML parsing)."""

    def __init__(self, ddragon: DDragon, delay: float = 2.0):
        self.dd = ddragon
        self.delay = delay
        self._sess = requests.Session()
        self._sess.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        self._last_req = 0.0
        self.viable: dict[str, set[str]] = {}       # champ_key -> {ROLES con fila real en la tier list}
        self._viability_loaded = False

    # ── rate limiting ──
    def _wait(self):
        elapsed = time.time() - self._last_req
        if elapsed < self.delay:
            time.sleep(self.delay - elapsed)
        self._last_req = time.time()

    def _get(self, path: str, params: dict | None = None) -> str | None:
        """GET a source page with rate limiting and retries."""
        self._wait()
        url = SOURCE_BASE + path
        if params is None:
            params = {}
        params.setdefault("region", "global")
        params.setdefault("tier", "emerald_plus")

        for attempt in range(3):
            try:
                r = self._sess.get(url, params=params, timeout=(5, 15))
                if r.status_code == 404:
                    return None
                if r.status_code == 429:
                    wait = 8 * (attempt + 1)
                    log.warning(f"   ⚠️  Rate limited — esperando {wait}s...")
                    time.sleep(wait)
                    continue
                if r.status_code == 403:
                    log.warning(f"   ⚠️  403 Forbidden en {path} — posible WAF. Esperando 3s...")
                    time.sleep(3)
                    continue
                r.raise_for_status()
                return r.text
            except requests.RequestException as exc:
                log.warning(f"   ⚠️  Request error (intento {attempt+1}): {exc}")
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
        return None

    # ── presencia real por rol (tier list de la fuente) ──
    @staticmethod
    def _tierlist_rows_from_rsc(text: str) -> list[dict]:
        """Filas {key, role, win_rate, pick_rate, role_rate} del payload RSC de una tier list por posicion
        (objetos con positionName / positionWinRate / positionPickRate / positionRoleRate)."""
        rows: list[dict] = []
        for m in re.finditer(r'"positionName":"([A-Z]+)"', text):
            keys = list(re.finditer(r'"key":"([a-z0-9]+)"', text[max(0, m.start() - 400):m.start()]))
            if not keys:
                continue
            tail = text[m.end():m.end() + 400]

            def num(name: str):
                nm = re.search(r'"%s":([\d.]+)' % name, tail)
                return float(nm.group(1)) if nm else None

            rows.append({"key": keys[-1].group(1), "role": m.group(1), "win_rate": num("positionWinRate"),
                         "pick_rate": num("positionPickRate"), "role_rate": num("positionRoleRate")})
        return rows

    def load_viability(self) -> bool:
        """Lee la tier list de los 5 roles y guarda en self.viable los roles con presencia real de cada campeon.
        Un campeon sin fila en la tier list de un rol = pagina de relleno -> viable_role False.
        Devuelve True solo si pudo leer los 5 roles (si no, se ignora y viable_role sale de la cabecera de cada pagina)."""
        if self._viability_loaded:
            return bool(self.viable)
        self._viability_loaded = True
        viable: dict[str, set[str]] = {}
        for role in ROLES:
            html = self._get("/champions", {"position": role})
            rows = []
            if html:
                text = self._rsc_text(BeautifulSoup(html, "html.parser"))
                rows = [r for r in self._tierlist_rows_from_rsc(text) if r["role"] == ROLE_UPPER[role]]
            if not rows:
                log.warning(f"   ⚠️  Tier list de {role}: sin filas — viabilidad por rol desactivada")
                return False
            for r in rows:
                viable.setdefault(r["key"], set()).add(r["role"])
            log.info(f"   {role}: {len(rows)} campeones con presencia real")
        self.viable = viable
        return True

    def is_viable(self, champ_key: str, role_upper: str, page_positions=None) -> bool | None:
        """True/False si hay informacion de presencia real del campeon en ese rol; None si no la hay."""
        known = self.viable.get(champ_key.lower())
        if known is not None:
            return role_upper in known
        if page_positions:                       # sin tier list: posiciones activas de la cabecera de la pagina
            return role_upper in page_positions
        return None

    # ── champion tier list (discover roles) ──
    def discover_champion_roles(self) -> dict[str, list[str]]:
        """
        Fetch the meta tier list page to discover which roles each champion
        is played in. Returns {champion_key_lower: [role1, role2, ...]}.
        """
        log.info("🔍 Descubriendo roles de cada campeon desde la tier list de meta...")
        if self.load_viability():
            roles_map = {k: [r for r in ROLES if ROLE_UPPER[r] in v]
                         for k, v in self.viable.items() if k in self.dd.champions}
            log.info(f"   Total: {len(roles_map)} campeones con presencia real en algun rol\n")
            return roles_map
        roles_map: dict[str, list[str]] = {}

        for role in ROLES:
            html = self._get(f"/champions", {"position": role})
            if not html:
                log.warning(f"   No se pudo cargar tier list para {role}")
                continue

            soup = BeautifulSoup(html, "html.parser")

            # Method 1: __NEXT_DATA__
            nd = soup.find("script", id="__NEXT_DATA__")
            if nd:
                try:
                    data = json.loads(nd.string)
                    champs = self._champs_from_next_data(data)
                    if champs:
                        for c in champs:
                            key = c.lower()
                            if key not in roles_map:
                                roles_map[key] = []
                            if role not in roles_map[key]:
                                roles_map[key].append(role)
                        log.info(f"   {role}: {len(champs)} campeones (via __NEXT_DATA__)")
                        continue
                except Exception:
                    pass

            # Method 2: parse champion links from HTML
            links = soup.find_all("a", href=re.compile(r"/champions/\w+", re.I))
            seen = set()
            for a in links:
                m = re.search(r"/champions/([a-z]+)", a["href"], re.I)
                if m:
                    key = m.group(1).lower()
                    if key not in seen and key in self.dd.champions:
                        seen.add(key)
                        if key not in roles_map:
                            roles_map[key] = []
                        if role not in roles_map[key]:
                            roles_map[key].append(role)
            log.info(f"   {role}: {len(seen)} campeones (via HTML links)")

        log.info(f"   Total: {len(roles_map)} campeones con roles detectados\n")
        return roles_map

    @staticmethod
    def _champs_from_next_data(data: dict) -> list[str]:
        """Try to extract champion key list from __NEXT_DATA__."""
        # Walk the JSON tree looking for champion arrays
        def _walk(obj, depth=0):
            if depth > 8:
                return []
            if isinstance(obj, dict):
                # Look for champion list keys
                for k in ("champions", "championList", "data", "pageProps"):
                    if k in obj:
                        result = _walk(obj[k], depth + 1)
                        if result:
                            return result
                # Check if this is a champion entry
                if "id" in obj and "name" in obj:
                    return []
            elif isinstance(obj, list):
                names = []
                for item in obj:
                    if isinstance(item, dict):
                        # champion entry with id/name/key
                        name = item.get("key") or item.get("id") or item.get("name")
                        if name and isinstance(name, str) and len(name) < 30:
                            names.append(name)
                if len(names) > 20:  # likely a champion list
                    return names
                for item in obj:
                    result = _walk(item, depth + 1)
                    if result:
                        return result
            return []
        return _walk(data)

    @staticmethod
    def _positions_from_rsc(text: str) -> list[str]:
        """Posiciones activas del campeon segun la cabecera de la pagina: "positions":[{"name":"TOP","percentage":"100%"}]."""
        m = re.search(r'"positions":\[((?:\{"name":"[A-Z]+","percentage":"[^"]*"\},?)+)\],"position":"', text)
        return re.findall(r'"name":"([A-Z]+)"', m.group(1)) if m else []

    @staticmethod
    def _role_games(pages: list[dict]) -> int:
        """Partidas totales del campeon en el rol = play / pick_rate de la opcion mas jugada (pick_rate en %)."""
        for p in pages:
            games, pick = int(p.get("games") or 0), float(p.get("pick_rate") or 0)
            if games > 0 and pick > 0:
                return int(round(games / (pick / 100.0)))
        return 0

    # ── build scraping ──
    def scrape_build(self, champ_key: str, role: str) -> list[dict]:
        """Scrape the build page for a champion+role.

        Returns a list of builds (up to 2):
          [0] = most played (highest pick rate) — the default the source shows first
          [1] = highest win rate (if different from [0])

        Each build has: runes, starting_items, core_items, boots, situational_items,
        skill_order, summoner_spells, stats, role, build_type. (Los matchups van aparte: scrape_counters().)
        """
        html = self._get(f"/champions/{champ_key.lower()}/build/{role}")
        if not html:
            return []

        soup = BeautifulSoup(html, "html.parser")
        builds: list[dict] = []

        # ─ Try __NEXT_DATA__ first (single build, used as "most played") ─
        nd = soup.find("script", id="__NEXT_DATA__")
        if nd:
            try:
                data = json.loads(nd.string)
                build = self._build_from_next_data(data, role)
                if build and build.get("runes") and build["runes"].get("selected_perk_ids"):
                    build["build_type"] = "most_played"
                    builds.append(build)
            except Exception as exc:
                log.debug(f"   __NEXT_DATA__ parse fallo: {exc}")

        # ─ HTML parsing: extract multiple rune pages + core builds with stats ─
        all_rune_pages = self._extract_all_rune_pages_html(soup)
        all_core_builds = self._extract_all_core_builds_html(soup)
        base_skills = self._skills_from_html(soup)
        base_spells = self._spells_from_html(soup)
        base_items = self._items_from_html(soup)

        if not builds and all_rune_pages:
            # No __NEXT_DATA__ build — use first rune page as "most played"
            rp = all_rune_pages[0]
            core = all_core_builds[0]["items"] if all_core_builds else base_items.get("core", [])
            core_stats = all_core_builds[0] if all_core_builds else {}
            builds.append({
                "runes": rp["runes"],
                "starting_items": base_items.get("starting", []),
                "core_items": core,
                "boots": base_items.get("boots", []),
                "situational_items": base_items.get("situational", []),
                "skill_order": base_skills or "Q > W > E",
                "summoner_spells": base_spells or [4, 14],
                "stats": {
                    "win_rate": rp.get("win_rate", core_stats.get("win_rate", 0)),
                    "pick_rate": rp.get("pick_rate", core_stats.get("pick_rate", 0)),
                },
                "role": ROLE_UPPER.get(role, role.upper()),
                "build_type": "most_played",
            })

        hw_page = None   # opcion (runas o items) de la build highest_winrate, para su nº de partidas

        # ─ Find the highest WR build (may differ in runes, items or both) ─
        if all_rune_pages or all_core_builds:
            best_wr_runes = None
            best_wr_runes_rate = 0
            for rp in all_rune_pages:
                if rp.get("win_rate", 0) > best_wr_runes_rate:
                    best_wr_runes_rate = rp["win_rate"]
                    best_wr_runes = rp

            best_wr_core = None
            best_wr_core_rate = 0
            for cb in all_core_builds:
                if cb.get("win_rate", 0) > best_wr_core_rate:
                    best_wr_core_rate = cb["win_rate"]
                    best_wr_core = cb

            # Only add if it's actually different from the most-played build
            is_different = False
            if builds:
                mp = builds[0]
                if best_wr_runes and best_wr_runes["runes"] != mp["runes"]:
                    is_different = True
                if best_wr_core and best_wr_core["items"] != mp["core_items"]:
                    is_different = True
            else:
                is_different = bool(best_wr_runes or best_wr_core)

            if is_different:
                wr_runes = best_wr_runes["runes"] if best_wr_runes else (builds[0]["runes"] if builds else {})
                wr_core = best_wr_core["items"] if best_wr_core else base_items.get("core", [])
                wr_stats = {
                    "win_rate": best_wr_runes_rate if best_wr_runes else (best_wr_core_rate if best_wr_core else 0),
                    "pick_rate": best_wr_runes.get("pick_rate", 0) if best_wr_runes else 0,
                }
                hw_page = best_wr_runes or best_wr_core
                builds.append({
                    "runes": wr_runes,
                    "starting_items": base_items.get("starting", []),
                    "core_items": wr_core,
                    "boots": base_items.get("boots", []),
                    "situational_items": base_items.get("situational", []),
                    "skill_order": base_skills or "Q > W > E",
                    "summoner_spells": base_spells or [4, 14],
                    "stats": wr_stats,
                    "role": ROLE_UPPER.get(role, role.upper()),
                    "build_type": "highest_winrate",
                })
        elif not builds:
            # Absolute fallback: old single-build HTML parser
            fb = self._build_from_html(soup, role)
            if fb:
                fb["build_type"] = "most_played"
                builds.append(fb)

        # Muestra real: "games" = partidas del campeon en ESTE rol; "build_games" = partidas de esa build concreta.
        role_games = self._role_games(all_rune_pages) or self._role_games(all_core_builds)
        page_positions = self._positions_from_rsc(self._rsc_text(soup))
        main_page = (all_rune_pages or all_core_builds or [None])[0]
        for b in builds:
            page = hw_page if b.get("build_type") == "highest_winrate" else main_page
            b["games"] = role_games
            b["build_games"] = int((page or {}).get("games") or 0)
            b["page_positions"] = page_positions
        return builds

    # ── __NEXT_DATA__ parser ──
    def _build_from_next_data(self, data: dict, role: str) -> dict | None:
        """Extract build from Next.js embedded JSON."""
        props = data.get("props", {}).get("pageProps", {})

        # Walk JSON looking for rune/item data
        runes = self._find_runes_in_json(props)
        items = self._find_items_in_json(props)
        skills = self._find_skills_in_json(props)
        spells = self._find_spells_in_json(props)
        stats = self._find_stats_in_json(props)

        if runes and runes.get("selected_perk_ids"):
            return {
                "runes": runes,
                "starting_items": items.get("starting", []),
                "core_items": items.get("core", []),
                "boots": items.get("boots", []),
                "situational_items": items.get("situational", []),
                "skill_order": skills or "Q > W > E",
                "summoner_spells": spells or [4, 14],
                "stats": stats,
                "role": ROLE_UPPER.get(role, role.upper()),
            }
        return None

    def _find_runes_in_json(self, obj, depth=0) -> dict | None:
        """Recursively search JSON for rune page data."""
        if depth > 10 or obj is None:
            return None
        if isinstance(obj, dict):
            # Direct match patterns
            # Pattern 1: {primaryStyleId, subStyleId, selectedPerkIds}
            for pkey in ("primaryStyleId", "primary_style_id", "primaryPage"):
                if pkey in obj:
                    primary = obj[pkey]
                    if isinstance(primary, int) and primary in RUNE_TREES:
                        sub_key = pkey.replace("primary", "sub").replace("Primary", "Sub").replace("Page", "Page")
                        sub_key2 = pkey.replace("primaryStyle", "subStyle").replace("primary_style", "sub_style")
                        sub = obj.get(sub_key, obj.get(sub_key2, obj.get("subStyleId", obj.get("sub_style_id", 0))))
                        perks = (
                            obj.get("selectedPerkIds")
                            or obj.get("selected_perk_ids")
                            or obj.get("perks")
                            or obj.get("perkIds")
                            or []
                        )
                        if isinstance(perks, list) and len(perks) >= 4:
                            return {
                                "primary_style_id": primary,
                                "sub_style_id": sub if isinstance(sub, int) else 0,
                                "selected_perk_ids": [int(p) for p in perks if isinstance(p, (int, float))],
                            }
            # Pattern 2: {styles: [{style, selections}]}
            if "styles" in obj and isinstance(obj["styles"], list):
                return self._runes_from_styles(obj["styles"], obj.get("statPerks", {}))

            # Recurse into keys that might contain rune data
            for key in ("rune", "runes", "runePages", "perks", "build",
                        "data", "champion", "analysis", "pageProps",
                        "summary", "meta", "overview", "recommendedRunes"):
                if key in obj:
                    result = self._find_runes_in_json(obj[key], depth + 1)
                    if result:
                        return result
            # Try all dict values
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    result = self._find_runes_in_json(v, depth + 1)
                    if result:
                        return result

        elif isinstance(obj, list):
            for item in obj:
                result = self._find_runes_in_json(item, depth + 1)
                if result:
                    return result
        return None

    def _runes_from_styles(self, styles: list, stat_perks: dict) -> dict | None:
        """Parse Riot-style {styles: [{style, selections}]} format."""
        primary_tree = 0
        sub_tree = 0
        primary_perks = []
        secondary_perks = []

        for style in styles:
            if not isinstance(style, dict):
                continue
            desc = style.get("description", "")
            tree_id = style.get("style", 0)
            sels = style.get("selections", [])
            perk_ids = [s.get("perk", 0) for s in sels if isinstance(s, dict)]

            if "primary" in desc.lower():
                primary_tree = tree_id
                primary_perks = perk_ids
            elif "sub" in desc.lower():
                sub_tree = tree_id
                secondary_perks = perk_ids

        if primary_tree and primary_perks:
            shards = normalize_shards(self._stat_perk_candidates(stat_perks))
            return {
                "primary_style_id": primary_tree,
                "sub_style_id": sub_tree,
                "selected_perk_ids": primary_perks + secondary_perks + shards,
            }
        return None

    @staticmethod
    def _stat_perk_candidates(stat_perks) -> list:
        """IDs de shards desde statPerks en cualquiera de sus formatos (dict
        offense/flex/defense, dict statPerk0..2, lista de ints o de {id|perk}).
        Conserva la posicion (hueco = 0) y NO inventa defaults: eso lo hace
        normalize_shards solo para filas realmente vacias o ilegales."""
        def _as_id(v):
            if isinstance(v, dict):
                v = v.get("id", v.get("perk", v.get("perkId")))
            try:
                return int(v)
            except (TypeError, ValueError):
                return 0

        if isinstance(stat_perks, dict):
            for keys in (("offense", "flex", "defense"),
                         ("statPerk0", "statPerk1", "statPerk2"),
                         ("perk0", "perk1", "perk2")):
                if any(k in stat_perks for k in keys):
                    return [_as_id(stat_perks.get(k)) for k in keys]
            return []
        if isinstance(stat_perks, (list, tuple)):
            return [_as_id(v) for v in stat_perks[:3]]
        return []

    def _find_items_in_json(self, obj, depth=0) -> dict:
        """Find item build data in JSON."""
        result = {"starting": [], "core": [], "boots": [], "situational": []}
        if depth > 10 or obj is None:
            return result

        if isinstance(obj, dict):
            # Look for item arrays
            for key in ("startingItems", "starting_items", "starterItems"):
                if key in obj and isinstance(obj[key], list):
                    result["starting"] = [int(x) for x in obj[key] if isinstance(x, (int, float, str)) and str(x).isdigit()]
            for key in ("coreItems", "core_items", "coreBuilds", "coreBuild"):
                if key in obj and isinstance(obj[key], list):
                    items = []
                    for x in obj[key]:
                        if isinstance(x, (int, float)):
                            items.append(int(x))
                        elif isinstance(x, dict) and "id" in x:
                            items.append(int(x["id"]))
                    result["core"] = items
            for key in ("boots",):
                if key in obj and isinstance(obj[key], list):
                    result["boots"] = [int(x) for x in obj[key] if isinstance(x, (int, float, str)) and str(x).isdigit()]
            for key in ("situationalItems", "situational_items", "optionalItems"):
                if key in obj and isinstance(obj[key], list):
                    result["situational"] = [int(x) for x in obj[key] if isinstance(x, (int, float, str)) and str(x).isdigit()]

            if any(result.values()):
                return result

            # Recurse
            for key in ("items", "build", "data", "champion", "analysis",
                        "overview", "recommendedItems", "itemBuilds"):
                if key in obj:
                    sub = self._find_items_in_json(obj[key], depth + 1)
                    if any(sub.values()):
                        return sub

        elif isinstance(obj, list):
            # Could be a list of item build entries
            for item in obj:
                sub = self._find_items_in_json(item, depth + 1)
                if any(sub.values()):
                    return sub

        return result

    def _find_skills_in_json(self, obj, depth=0) -> str | None:
        """Find skill order in JSON."""
        if depth > 10 or obj is None:
            return None
        if isinstance(obj, str):
            if re.match(r'^[QWER]\s*[>→]\s*[QWER]\s*[>→]\s*[QWER]$', obj.strip()):
                return obj.strip()
        if isinstance(obj, dict):
            for key in ("skillOrder", "skill_order", "skills", "maxOrder"):
                if key in obj:
                    val = obj[key]
                    if isinstance(val, str):
                        return val
                    if isinstance(val, list) and len(val) >= 3:
                        # Could be ["Q", "W", "E"] or [1,2,3]
                        skill_map = {1: "Q", 2: "W", 3: "E", 4: "R", "Q": "Q", "W": "W", "E": "E"}
                        mapped = [skill_map.get(s, str(s)) for s in val[:3]]
                        if all(s in "QWER" for s in mapped):
                            return " > ".join(mapped)
            for v in obj.values():
                r = self._find_skills_in_json(v, depth + 1)
                if r:
                    return r
        elif isinstance(obj, list):
            for item in obj:
                r = self._find_skills_in_json(item, depth + 1)
                if r:
                    return r
        return None

    def _find_spells_in_json(self, obj, depth=0) -> list | None:
        """Find summoner spells in JSON."""
        if depth > 10 or obj is None:
            return None
        if isinstance(obj, dict):
            for key in ("summonerSpells", "summoner_spells", "spells", "summonerSpellIds"):
                if key in obj and isinstance(obj[key], list):
                    spells = []
                    for s in obj[key]:
                        if isinstance(s, (int, float)):
                            spells.append(int(s))
                        elif isinstance(s, dict) and "id" in s:
                            spells.append(int(s["id"]))
                    if len(spells) == 2:
                        return spells
            for v in obj.values():
                r = self._find_spells_in_json(v, depth + 1)
                if r:
                    return r
        elif isinstance(obj, list):
            for item in obj:
                r = self._find_spells_in_json(item, depth + 1)
                if r:
                    return r
        return None

    def _find_stats_in_json(self, obj, depth=0) -> dict:
        """Find win/pick rates."""
        stats = {}
        if depth > 8 or obj is None:
            return stats
        if isinstance(obj, dict):
            for wr_key in ("winRate", "win_rate", "winrate"):
                if wr_key in obj:
                    try:
                        stats["win_rate"] = round(float(obj[wr_key]), 2)
                    except (ValueError, TypeError):
                        pass
            for pr_key in ("pickRate", "pick_rate", "pickrate"):
                if pr_key in obj:
                    try:
                        stats["pick_rate"] = round(float(obj[pr_key]), 2)
                    except (ValueError, TypeError):
                        pass
            if stats:
                return stats
            for key in ("summary", "overview", "data", "champion", "analysis"):
                if key in obj:
                    sub = self._find_stats_in_json(obj[key], depth + 1)
                    if sub:
                        return sub
        return stats

    # ── HTML fallback parser ──
    def _build_from_html(self, soup: BeautifulSoup, role: str) -> dict | None:
        """Extract build data from raw HTML using image URL patterns."""
        runes = self._runes_from_html(soup)
        items = self._items_from_html(soup)
        skills = self._skills_from_html(soup)
        spells = self._spells_from_html(soup)
        stats = self._stats_from_html(soup)

        if not runes or not runes.get("selected_perk_ids"):
            return None

        return {
            "runes": runes,
            "starting_items": items.get("starting", []),
            "core_items": items.get("core", []),
            "boots": items.get("boots", []),
            "situational_items": items.get("situational", []),
            "skill_order": skills or "Q > W > E",
            "summoner_spells": spells or [4, 14],
            "stats": stats,
            "role": ROLE_UPPER.get(role, role.upper()),
        }

    def _runes_from_html(self, soup: BeautifulSoup) -> dict | None:
        """Extract rune IDs from <img> src URLs.

        the source shows ALL rune options in each tree row, with the selected ones
        highlighted (via CSS class like 'active', 'perk-page__item--active',
        or by being inside a container with an 'active'/'selected' class).
        We first try to extract only selected/active runes. If that fails,
        we fall back to extracting all runes and then use DDragon's rune tree
        structure to pick exactly 1 per row (the first one, which the source
        typically renders as the most popular / selected).
        """
        # la fuente sirve los shards como /perkShard/<id>.png (no /perk/<id>.png)
        perk_re = re.compile(r'/perk(?:Shard)?/(\d+)')
        style_re = re.compile(r'/perkStyle/(\d+)|/perkstyle/(\d+)', re.I)

        all_style_ids: list[int] = []
        active_perk_ids: list[int] = []   # perks from "active"/"selected" elements
        all_perk_ids: list[int] = []      # ALL perks found on page
        active_shard_ids: list[int] = []  # shards activos, en orden de documento (fila 1,2,3)
        all_shard_ids: list[int] = []     # TODOS los shards (sin dedupe: un ID puede repetirse entre filas)

        # ── Strategy 1: Look for active/selected rune elements ──
        # la fuente marca la runa elegida con la clase 'opacity-100' en el propio <img>
        # (las no elegidas llevan 'opacity-50 grayscale'); otros skins usan
        # 'active', 'is-active', 'perk-page__item--active', etc.
        active_selectors = [
            "img[class*='opacity-100']",
            "[class*='active'] img",
            "[class*='Active'] img",
            "[class*='selected'] img",
            "[class*='Selected'] img",
            ".perk-page__item--active img",
            ".is-active img",
        ]
        seen_active_imgs: set[int] = set()
        for selector in active_selectors:
            try:
                for img in soup.select(selector):
                    if id(img) in seen_active_imgs:
                        continue
                    seen_active_imgs.add(id(img))
                    src = img.get("src", "") or img.get("data-src", "") or ""
                    m = perk_re.search(src)
                    if m:
                        pid = int(m.group(1))
                        if pid in STAT_SHARDS:
                            active_shard_ids.append(pid)
                        elif pid not in RUNE_TREES and pid not in active_perk_ids:
                            active_perk_ids.append(pid)
                    m = style_re.search(src)
                    if m:
                        sid = int(m.group(1) or m.group(2))
                        if sid in RUNE_TREES and sid not in all_style_ids:
                            all_style_ids.append(sid)
            except Exception:
                pass

        # ── Strategy 2: Collect ALL perk images (fallback) ──
        for img in soup.find_all("img"):
            src = img.get("src", "") or img.get("data-src", "") or ""
            m = style_re.search(src)
            if m:
                sid = int(m.group(1) or m.group(2))
                if sid in RUNE_TREES and sid not in all_style_ids:
                    all_style_ids.append(sid)
                continue
            m = perk_re.search(src)
            if m:
                pid = int(m.group(1))
                if pid in RUNE_TREES:
                    if pid not in all_style_ids:
                        all_style_ids.append(pid)
                elif pid in STAT_SHARDS:
                    all_shard_ids.append(pid)
                elif pid not in all_perk_ids:
                    all_perk_ids.append(pid)

        # Decide which perk list to use
        # If we found 6+ active perks, prefer those (selected runes)
        source_perks = active_perk_ids if len(active_perk_ids) >= 6 else all_perk_ids
        if active_perk_ids and len(active_perk_ids) >= 6:
            log.debug(f"   Using {len(active_perk_ids)} active/selected perks (CSS selector)")
        else:
            if active_perk_ids:
                log.debug(f"   Only {len(active_perk_ids)} active perks found — falling back to all {len(all_perk_ids)}")
            log.debug(f"   Using DDragon tree structure to pick 1 per row from {len(all_perk_ids)} perks")

        if not source_perks:
            return None

        # Separate stat shards from regular perks
        regular_perks = [p for p in source_perks if p not in STAT_SHARDS]
        # Shards: los activos (fila 1,2,3) si hay 3+, si no los primeros de la pagina;
        # normalize_shards garantiza 1 ID legal por fila.
        stat_shards = active_shard_ids[:3] if len(active_shard_ids) >= 3 else all_shard_ids[:3]

        # Determine trees
        primary_tree = all_style_ids[0] if len(all_style_ids) >= 1 else 0
        sub_tree = all_style_ids[1] if len(all_style_ids) >= 2 else 0

        # If no tree IDs found in images, infer from perk IDs
        if not primary_tree and regular_perks:
            first_perk = regular_perks[0]
            info = self.dd.rune_lookup.get(first_perk)
            if info:
                primary_tree = info["tree_id"]

        # ── Use DDragon rune tree structure to pick 1 per row ──
        # Build slot map from DDragon data (loaded at startup with slot_idx)
        perk_slot_map: dict[int, tuple[int, int]] = {}
        for pid, info in self.dd.rune_lookup.items():
            slot_idx = info.get("slot_idx", -1)
            perk_slot_map[pid] = (info["tree_id"], slot_idx)

        # Group extracted perks by (tree_id, slot_idx), keeping extraction order
        slot_groups: dict[tuple[int, int], list[int]] = {}
        for pid in regular_perks:
            key = perk_slot_map.get(pid)
            if key and key[1] >= 0:  # has proper slot index
                slot_groups.setdefault(key, []).append(pid)

        # Pick 1 per slot: primary keystone + 3 minor rows + 2 secondary
        if slot_groups:
            primary_picks = []
            for slot_idx in range(4):  # 0=keystone, 1-3=minor
                candidates = slot_groups.get((primary_tree, slot_idx), [])
                if candidates:
                    primary_picks.append(candidates[0])

            secondary_picks = []
            for slot_idx in range(1, 4):  # minor rows only
                candidates = slot_groups.get((sub_tree, slot_idx), [])
                if candidates:
                    secondary_picks.append(candidates[0])
                if len(secondary_picks) >= 2:
                    break

            if len(primary_picks) >= 4 and len(secondary_picks) >= 2:
                selected = primary_picks + secondary_picks
                log.debug(f"   DDragon slot-fix: primary={primary_picks} secondary={secondary_picks}")
            else:
                # Fallback: just take first 6 regular perks (old behavior)
                selected = regular_perks[:6]
                log.warning(f"   Slot-based selection incomplete (primary={len(primary_picks)}, "
                            f"secondary={len(secondary_picks)}). Falling back to first 6 perks.")
        else:
            # No slot data available — use first 6 (old fallback)
            selected = regular_perks[:6]

        # Exactamente 1 shard legal por fila: [fila1, fila2, fila3]
        selected.extend(normalize_shards(stat_shards))

        return {
            "primary_style_id": primary_tree,
            "sub_style_id": sub_tree,
            "selected_perk_ids": selected,
        }

    # ── Multi-option extractors (rune pages + core builds with stats) ──

    @staticmethod
    def _rsc_text(soup: BeautifulSoup) -> str:
        """Concatena los chunks self.__next_f.push([n,"..."]) de Next App Router, ya des-escapados."""
        decoder = json.JSONDecoder()
        chunks: list[str] = []
        for sc in soup.find_all("script"):
            t = sc.string or sc.get_text() or ""
            i = t.find("__next_f.push([")
            if i < 0:
                continue
            j = t.find(",", i)
            if j < 0:
                continue
            try:
                val, _end = decoder.raw_decode(t[j + 1:].lstrip())
            except ValueError:
                continue
            if isinstance(val, str):
                chunks.append(val)
        return "".join(chunks)

    @staticmethod
    def _balanced(s: str, start: int, open_ch: str, close_ch: str) -> str | None:
        """Subcadena balanceada s[start:...] (respeta strings JSON) o None."""
        depth = 0
        in_str = False
        i = start
        n = len(s)
        while i < n:
            c = s[i]
            if in_str:
                if c == "\\":
                    i += 1
                elif c == '"':
                    in_str = False
            elif c == '"':
                in_str = True
            elif c == open_ch:
                depth += 1
            elif c == close_ch:
                depth -= 1
                if depth == 0:
                    return s[start:i + 1]
            i += 1
        return None

    def _rune_pages_from_rsc(self, soup: BeautifulSoup) -> list[dict]:
        """Paginas de runas desde el payload RSC de la fuente (sin __NEXT_DATA__).

        Cada pagina trae importClientData.selectedPerkIds = [4 primarias, 2 secundarias,
        3 shards] ya elegidas por la fuente, junto con pick_rate / win_rate / play.
        Los 3 shards finales se validan por fila (normalize_shards).
        Devuelve [] si el formato no se reconoce (se usa entonces el parser HTML).
        """
        try:
            text = self._rsc_text(soup)
            key = '"rune_pages":['
            pos = text.find(key)
            while pos >= 0:
                arr = self._balanced(text, pos + len(key) - 1, "[", "]")
                pages = json.loads(arr) if arr else []
                out: list[dict] = []
                for p in pages if isinstance(pages, list) else []:
                    icd = (p or {}).get("importClientData") or {}
                    ids = icd.get("selectedPerkIds") or []
                    primary = int(icd.get("primaryStyleId") or 0)
                    sub = int(icd.get("subStyleId") or 0)
                    if (len(ids) != 9 or primary not in RUNE_TREES or sub not in RUNE_TREES
                            or not all(isinstance(x, int) for x in ids)):
                        continue
                    pr = float(p.get("pick_rate") or 0)
                    wr = float(p.get("win_rate") or 0)
                    out.append({
                        "runes": {
                            "primary_style_id": primary,
                            "sub_style_id": sub,
                            "selected_perk_ids": list(ids[:6]) + normalize_shards(ids[6:9]),
                        },
                        "pick_rate": round(pr * 100 if pr <= 1 else pr, 2),
                        "win_rate": round(wr * 100 if wr <= 1 else wr, 2),
                        "games": int(p.get("play") or 0),
                    })
                if out:
                    out.sort(key=lambda x: x.get("pick_rate", 0), reverse=True)
                    return out
                pos = text.find(key, pos + len(key))
        except Exception as exc:
            log.debug(f"   RSC rune pages: {exc}")
        return []

    def _extract_all_rune_pages_html(self, soup: BeautifulSoup) -> list[dict]:
        """Extract multiple rune page options from the HTML, each with pick/win rates.

        the source shows rune pages as separate sections/blocks, each with:
          - A primary tree (keystone + 3 minor rows)
          - A secondary tree (2 minor rows)
          - Stat shards
          - Pick rate and win rate percentages

        Returns a list of dicts: [{runes: {primary_style_id, sub_style_id,
        selected_perk_ids}, pick_rate, win_rate, games}, ...]
        sorted by pick_rate descending (the source default order).
        """
        # Fuente principal: payload RSC de la fuente (importClientData con las 9 IDs ya elegidas)
        rsc_pages = self._rune_pages_from_rsc(soup)
        if rsc_pages:
            return rsc_pages

        # la fuente sirve los shards como /perkShard/<id>.png (no /perk/<id>.png)
        perk_re = re.compile(r'/perk(?:Shard)?/(\d+)')
        style_re = re.compile(r'/perkStyle/(\d+)|/perkstyle/(\d+)', re.I)
        pct_re = re.compile(r'(\d+\.?\d*)\s*%')

        rune_pages: list[dict] = []

        # Strategy: find all rune "sections" on the page.
        # the source wraps each rune page option in a container element.
        # We look for sections that contain both perkStyle and perk images.
        # Common patterns: table rows, divs with rune data, list items.

        # Bottom-up O(N): desde cada <img> de perkStyle subimos por .parent
        # (max. 8 niveles) hasta el primer contenedor con 6+ imgs /perk/.
        container_tags = {'tbody', 'tr', 'li', 'div'}
        perk_count_cache: dict[int, int] = {}

        def _perk_count(el) -> int:
            key = id(el)
            cnt = perk_count_cache.get(key)
            if cnt is None:
                cnt = 0
                for im in el.find_all('img'):
                    if perk_re.search(im.get('src', '') or im.get('data-src', '') or ''):
                        cnt += 1
                perk_count_cache[key] = cnt
            return cnt

        style_count_cache: dict[int, int] = {}

        def _style_count(el) -> int:  # arboles distintos (perkStyle) dentro del contenedor
            key = id(el)
            cnt = style_count_cache.get(key)
            if cnt is None:
                ids = set()
                for im in el.find_all('img'):
                    sm = style_re.search(im.get('src', '') or im.get('data-src', '') or '')
                    if sm:
                        ids.add(int(sm.group(1) or sm.group(2)))
                cnt = style_count_cache[key] = len(ids)
            return cnt

        seen_ids: set[int] = set()
        candidates = []
        for img in soup.find_all('img'):
            src = img.get('src', '') or img.get('data-src', '') or ''
            if not style_re.search(src):
                continue
            parent = img.parent
            best = None  # primer contenedor con 6+ perks; se mejora si un padre cercano trae los 2 arboles
            for _ in range(8):
                if parent is None:
                    break
                if parent.name in container_tags:
                    cnt = _perk_count(parent)
                    if cnt > 45:  # wrapper de toda la pagina: no seguir subiendo
                        break
                    if cnt >= 6:
                        n_styles = _style_count(parent)
                        if best is None:
                            best = parent
                        if n_styles == 2:  # pagina completa (arbol primario + secundario)
                            best = parent
                            break
                        if n_styles > 2:   # ya mezcla varias paginas: quedarse con el anterior
                            break
                parent = parent.parent
            if best is not None and id(best) not in seen_ids:
                seen_ids.add(id(best))
                candidates.append(best)

        # Descartar contenedores que contienen a otro candidato (se queda el hijo)
        if len(candidates) > 1:
            ancestor_ids: set[int] = set()
            for c in candidates:
                p = c.parent
                while p is not None:
                    ancestor_ids.add(id(p))
                    p = p.parent
            candidates = [c for c in candidates if id(c) not in ancestor_ids]

        if not candidates:
            # Fallback: get the single rune page from the old method
            single = self._runes_from_html(soup)
            if single:
                return [{"runes": single, "pick_rate": 0, "win_rate": 0, "games": 0}]
            return []

        # perk_slot_map se calcula una sola vez (no por contenedor)
        perk_slot_map: dict[int, tuple[int, int]] = {}
        for pid, info in self.dd.rune_lookup.items():
            perk_slot_map[pid] = (info["tree_id"], info.get("slot_idx", -1))

        for container in candidates:
            # Extract tree IDs
            primary_tree = 0
            sub_tree = 0
            for img in container.find_all('img'):
                src = img.get('src', '') or img.get('data-src', '') or ''
                m = style_re.search(src)
                if m:
                    tid = int(m.group(1) or m.group(2))
                    if tid in RUNE_TREES:
                        if not primary_tree:
                            primary_tree = tid
                        elif tid != primary_tree:
                            sub_tree = tid

            # Extract all perk IDs in order
            all_perks = []
            for img in container.find_all('img'):
                src = img.get('src', '') or img.get('data-src', '') or ''
                m = perk_re.search(src)
                if m:
                    pid = int(m.group(1))
                    if pid > 0:
                        all_perks.append(pid)

            if not all_perks or not primary_tree:
                continue

            # Try to identify active/selected perks first (the source highlights them)
            active_perks = []
            for img in container.find_all('img'):
                src = img.get('src', '') or img.get('data-src', '') or ''
                m = perk_re.search(src)
                if not m:
                    continue
                pid = int(m.group(1))
                # Check the <img> itself (the source: 'opacity-100') and up to 3 parents
                parent = img
                is_active = False
                for _ in range(4):  # img + up to 3 levels
                    if not parent:
                        break
                    classes = ' '.join(parent.get('class', []))
                    if any(kw in classes.lower() for kw in ('active', 'selected', 'is-active', 'checked', 'opacity-100')):
                        is_active = True
                        break
                    parent = parent.parent
                if is_active and pid > 0:
                    active_perks.append(pid)

            # Use active perks if we got a good set, otherwise use DDragon slot-fixing
            stat_shard_ids = {5001, 5002, 5003, 5005, 5007, 5008, 5010, 5011, 5013}
            active_regular = [p for p in active_perks if p not in stat_shard_ids]
            perks_to_use = active_perks if len(active_regular) >= 6 else all_perks

            # Separate stat shards from regular perks
            regular = [p for p in perks_to_use if p not in stat_shard_ids]
            shards = [p for p in perks_to_use if p in stat_shard_ids]
            if len(shards) < 3:  # sin shards activos suficientes: primeros shards del contenedor
                shards = [p for p in all_perks if p in stat_shard_ids]

            # Use DDragon tree slot structure to pick 1 per row
            slot_groups: dict[tuple[int, int], list[int]] = {}
            for pid in regular:
                key = perk_slot_map.get(pid)
                if key and key[1] >= 0:
                    slot_groups.setdefault(key, []).append(pid)

            # Primary: 4 picks (keystone slot_0 + minor slots 1-3)
            primary_picks = []
            for si in range(4):
                cands = slot_groups.get((primary_tree, si), [])
                if cands:
                    primary_picks.append(cands[0])

            # Secondary: 2 picks from minor rows (1-3)
            secondary_picks = []
            for si in range(1, 4):
                cands = slot_groups.get((sub_tree, si), [])
                if cands:
                    secondary_picks.append(cands[0])
                if len(secondary_picks) >= 2:
                    break

            if len(primary_picks) < 4 or len(secondary_picks) < 2:
                continue  # incomplete page, skip

            # Orden final estricto: 4 primarias + 2 secundarias + shard fila1/fila2/fila3
            selected = primary_picks + secondary_picks + normalize_shards(shards[:3])

            # Extract pick/win rate from nearby text
            pick_rate = 0.0
            win_rate = 0.0
            games = 0
            text = container.get_text(separator=' ', strip=True)
            pcts = pct_re.findall(text)
            # the source typically shows: pick_rate% games win_rate%
            if len(pcts) >= 2:
                pick_rate = float(pcts[0])
                win_rate = float(pcts[1]) if len(pcts) >= 2 else 0
            # Try to extract game count
            games_m = re.search(r'([\d,]+)\s*(?:games?|partidas?|Games)', text)
            if games_m:
                games = int(games_m.group(1).replace(',', ''))

            rune_pages.append({
                "runes": {
                    "primary_style_id": primary_tree,
                    "sub_style_id": sub_tree,
                    "selected_perk_ids": selected,
                },
                "pick_rate": pick_rate,
                "win_rate": win_rate,
                "games": games,
            })

        # Sort by pick rate descending (the source default)
        rune_pages.sort(key=lambda x: x.get("pick_rate", 0), reverse=True)
        return rune_pages

    def _extract_all_core_builds_html(self, soup: BeautifulSoup) -> list[dict]:
        """Extract multiple core item build paths from HTML, each with pick/win rates.

        the source shows ~5 core build combinations as rows, each showing 3 items
        with pick rate and win rate. Returns a list of dicts:
        [{items: [id, id, id], pick_rate, win_rate, games}, ...]
        sorted by pick_rate descending.
        """
        item_re = re.compile(r'/item/(\d+)')
        pct_re = re.compile(r'(\d+\.?\d*)\s*%')

        core_builds: list[dict] = []

        # Find rows/containers that show a set of 3 core items + stats.
        # Heuristic: look for elements containing 3+ item images and % stats
        # that are NOT starter items or boots.

        # Bottom-up O(N): desde cada <img> /item/ valida subimos por .parent
        # hasta el primer contenedor (tr/li/div/a) con exactamente 3 items
        # validos y algun porcentaje. Si ya tiene >3 items, paramos.
        container_tags = {'tr', 'li', 'div', 'a'}
        items_cache: dict[int, list[int]] = {}
        seen_ids: set[int] = set()
        seen_combos: set[tuple[int, ...]] = set()

        def _valid_items(el) -> list[int]:
            key = id(el)
            ids = items_cache.get(key)
            if ids is None:
                ids = []
                for im in el.find_all('img'):
                    m = item_re.search(im.get('src', '') or im.get('data-src', '') or '')
                    if m:
                        iid = int(m.group(1))
                        if iid > 0 and iid not in STARTER_ITEM_IDS and iid not in BOOT_IDS:
                            ids.append(iid)
                items_cache[key] = ids
            return ids

        for img in soup.find_all('img'):
            m = item_re.search(img.get('src', '') or img.get('data-src', '') or '')
            if not m:
                continue
            iid = int(m.group(1))
            if iid <= 0 or iid in STARTER_ITEM_IDS or iid in BOOT_IDS:
                continue

            parent = img.parent
            for _ in range(8):
                if parent is None:
                    break
                if parent.name in container_tags:
                    if id(parent) in seen_ids:
                        break
                    item_ids = _valid_items(parent)
                    if len(item_ids) > 3:
                        break
                    # A core build row typically shows exactly 3 items
                    if len(item_ids) == 3:
                        text = parent.get_text(separator=' ', strip=True)
                        pcts = pct_re.findall(text)
                        if pcts:  # Has at least one percentage (pick rate)
                            seen_ids.add(id(parent))
                            # Dedup: skip if this exact combo already found
                            combo = tuple(item_ids)
                            if combo not in seen_combos:
                                seen_combos.add(combo)
                                pick_rate = float(pcts[0])
                                win_rate = float(pcts[1]) if len(pcts) >= 2 else 0
                                games = 0
                                games_m = re.search(r'([\d,]+)\s*(?:games?|partidas?|Games)', text)
                                if games_m:
                                    games = int(games_m.group(1).replace(',', ''))
                                core_builds.append({
                                    "items": item_ids,
                                    "pick_rate": pick_rate,
                                    "win_rate": win_rate,
                                    "games": games,
                                })
                            break
                parent = parent.parent

        # Sort by pick rate descending
        core_builds.sort(key=lambda x: x.get("pick_rate", 0), reverse=True)
        return core_builds

    def _items_from_html(self, soup: BeautifulSoup) -> dict:
        """Extract item IDs from <img> src URLs."""
        items = {"starting": [], "core": [], "boots": [], "situational": []}
        item_re = re.compile(r'/item/(\d+)')

        all_item_ids: list[int] = []
        for img in soup.find_all("img"):
            src = img.get("src", "") or img.get("data-src", "") or ""
            m = item_re.search(src)
            if m:
                iid = int(m.group(1))
                if iid > 0 and iid not in all_item_ids:
                    all_item_ids.append(iid)

        # Classify items
        for iid in all_item_ids:
            if iid in STARTER_ITEM_IDS:
                if iid not in items["starting"]:
                    items["starting"].append(iid)
            elif iid in BOOT_IDS:
                if iid not in items["boots"]:
                    items["boots"].append(iid)
            elif len(items["core"]) < 3:
                items["core"].append(iid)
            else:
                items["situational"].append(iid)

        return items

    def _skills_from_html(self, soup: BeautifulSoup) -> str | None:
        """Extract skill max order from HTML text."""
        # Look for skill order patterns in text
        for el in soup.find_all(string=re.compile(r'[QWER]\s*[>→►]\s*[QWER]\s*[>→►]\s*[QWER]')):
            text = el.strip()
            m = re.search(r'([QWER])\s*[>→►]\s*([QWER])\s*[>→►]\s*([QWER])', text)
            if m:
                return f"{m.group(1)} > {m.group(2)} > {m.group(3)}"

        # Try data attributes
        for el in soup.find_all(attrs={"data-skill-order": True}):
            return el["data-skill-order"]

        return None

    def _spells_from_html(self, soup: BeautifulSoup) -> list | None:
        """Extract summoner spell IDs from <img> src URLs."""
        spell_re = re.compile(r'/spell/Summoner(\w+)', re.I)
        spells = []

        for img in soup.find_all("img"):
            src = img.get("src", "") or img.get("data-src", "") or ""
            m = spell_re.search(src)
            if m:
                name_frag = m.group(1).lower()
                sid = SPELL_FRAGMENT_TO_ID.get(name_frag)
                if sid and sid not in spells:
                    spells.append(sid)
                    if len(spells) == 2:
                        break

        return spells if len(spells) == 2 else None

    def _stats_from_html(self, soup: BeautifulSoup) -> dict:
        """Extract win/pick rates from HTML."""
        stats = {}
        # Look for percentage patterns near "win" or "pick"
        for el in soup.find_all(string=re.compile(r'\d+\.\d+\s*%')):
            text = el.strip()
            parent_text = ""
            p = el.parent
            while p and len(parent_text) < 200:
                parent_text = p.get_text(separator=" ", strip=True)
                p = p.parent

            m = re.search(r'(\d+\.\d+)\s*%', text)
            if m:
                val = float(m.group(1))
                lower = parent_text.lower()
                if "win" in lower and "win_rate" not in stats:
                    stats["win_rate"] = val
                elif "pick" in lower and "pick_rate" not in stats:
                    stats["pick_rate"] = val
        return stats

    # ── counter matchup scraping ──
    @staticmethod
    def _counter_rows_from_rsc(rsc: str) -> list[dict]:
        """Filas de la tabla de enfrentamientos desde el payload RSC de la pagina de counters.

        Cada fila real es {"play": N, "win": N, "win_rate": X, "champion": {"name": .., "key": ..}} y `win_rate` es
        el WR del RIVAL contra el campeon de la pagina (rival > 50 -> el rival lo counterea). La pagina nunca
        incluye al propio campeon en esa tabla; aun asi se filtra despues en build_matchups().
        """
        marker = '"data":[{"play":'
        pos = rsc.find(marker)
        while pos >= 0:
            start = pos + len('"data":')
            raw = MetaScraper._balanced(rsc, start, "[", "]")
            if raw:
                try:
                    arr = json.loads(raw)
                except ValueError:
                    arr = []
                rows = []
                for it in arr if isinstance(arr, list) else []:
                    ch = it.get("champion") if isinstance(it, dict) else None
                    if not isinstance(ch, dict) or "win_rate" not in it:
                        continue
                    try:
                        rows.append({"key": ch.get("key"), "name": ch.get("name"),
                                     "play": int(it.get("play") or 0), "win_rate": float(it["win_rate"])})
                    except (TypeError, ValueError):
                        continue
                if rows:
                    return rows
            pos = rsc.find(marker, pos + len(marker))
        return []

    def build_matchups(self, rows: list[dict], self_id: int,
                       min_games: int = MATCHUP_MIN_GAMES, top_n: int = MATCHUP_TOP_N) -> dict:
        """Filas del rival -> {"weak_against": [...], "strong_against": [...]} normalizado a Data Dragon.

        - `win_rate` de cada entrada es el WR del campeon de la pagina CONTRA ese rival (100 - WR del rival):
          en weak_against queda < 50 (te ganan) y en strong_against > 50 (les ganas).
        - Nunca incluye al propio campeon ni rivales que Data Dragon no reconozca (no hay sustitutos).
        - Descarta enfrentamientos con menos de `min_games` partidas (WR sin significado estadistico).
        """
        weak: list[dict] = []
        strong: list[dict] = []
        seen: set[int] = set()
        for r in rows or []:
            rec = self.dd.resolve(key=r.get("key"), name=r.get("name"))
            if rec is None:
                log.debug(f"   matchup ignorado (sin equivalencia en Data Dragon): {r.get('key')!r} / {r.get('name')!r}")
                continue
            if rec["id"] == self_id or rec["id"] in seen:
                continue
            games = int(r.get("play") or 0)
            if games < min_games:
                continue
            rival_wr = float(r["win_rate"])
            seen.add(rec["id"])
            entry = {"champion_id": rec["id"], "key": rec["key"], "name": rec["name"],
                     "win_rate": round(100.0 - rival_wr, 2), "games": games}
            if rival_wr > 50.0:
                weak.append(entry)
            elif rival_wr < 50.0:
                strong.append(entry)
        weak.sort(key=lambda e: (e["win_rate"], -e["games"]))       # los que mas te ganan primero
        strong.sort(key=lambda e: (-e["win_rate"], -e["games"]))    # a los que mas les ganas primero
        return {"weak_against": weak[:top_n], "strong_against": strong[:top_n]}

    def scrape_counters(self, champ_key: str, role: str) -> dict:
        """Matchups de un campeon+rol: {"weak_against": [...], "strong_against": [...]} (listas de dicts con
        champion_id, key, name, win_rate, games). Vacio si la pagina no trae datos; no hay fallback a enlaces HTML
        (ese fallback metia al propio campeon como 'counter')."""
        empty = {"weak_against": [], "strong_against": []}
        self_rec = self.dd.resolve(key=champ_key)
        if self_rec is None:
            return empty

        html = self._get(f"/champions/{champ_key.lower()}/counters/{role}")
        if not html:
            return empty

        rows = self._counter_rows_from_rsc(self._rsc_text(BeautifulSoup(html, "html.parser")))
        if not rows:
            log.warning(f"   ⚠️  {champ_key} {role}: la pagina de counters no trae tabla de enfrentamientos")
            return empty
        return self.build_matchups(rows, self_rec["id"])


# ─── Tier estimator ──────────────────────────────────────────────────
def estimate_tier(win_rate: float, pick_rate: float) -> str:
    """Estimate a tier letter from win/pick rates."""
    if win_rate <= 0 or pick_rate <= 0:
        return "B"

    # Simple heuristic
    score = (win_rate - 50) * 2 + pick_rate * 0.5
    if score >= 8:
        return "S"
    elif score >= 4:
        return "A"
    elif score >= 0:
        return "B"
    elif score >= -5:
        return "C"
    return "D"


# ─── Archetype classifier ───────────────────────────────────────────
# Orden = prioridad en caso de empate de votos.
ARCHETYPE_PRIORITY = ["Support", "Tank", "On-Hit", "Crit", "Lethality", "AP", "Bruiser"]
# Pista de la runa clave: solo desempata (o decide si ningun item es conocido).
KEYSTONE_HINT = {
    8010: "Bruiser",                    # Conqueror
    8437: "Tank", 8439: "Tank",         # Grasp, Aftershock
    8465: "Support", 8214: "Support",   # Guardian, Summon Aery
    8229: "AP", 8230: "AP",             # Arcane Comet, Phase Rush
}


def classify_archetype(core_items, dd: "DDragon", keystone_id: int = 0, role: str = "") -> str:
    """Arquetipo legible de una build a partir de los tags/stats de sus core_items (item.json).

    Cada item vota por las categorias a las que pertenece; gana la de mas votos
    (empate: ARCHETYPE_PRIORITY y, antes, la pista de la runa clave).
    Devuelve 'Mixed' si no hay datos de items ni pista de runa.
    """
    votes = dict.fromkeys(ARCHETYPE_PRIORITY, 0.0)
    is_support_role = (role or "").upper() == "SUPPORT"

    for iid in core_items or []:
        it = dd.item_lookup.get(int(iid)) if dd and dd.item_lookup else None
        if not it:
            continue
        tags = it["tags"]
        dmg = "Damage" in tags
        ap = "SpellDamage" in tags
        crit = "CriticalStrike" in tags
        aspd = "AttackSpeed" in tags
        defensive = bool(tags & {"Health", "Armor", "SpellBlock"})

        # Items de utilidad (cura/escudo/aura activa): solo cuentan como Support en rol SUPPORT
        support_item = (("ManaRegen" in tags and not (dmg or aspd or crit))
                        or ("Aura" in tags and "Active" in tags))
        if support_item and is_support_role:
            votes["Support"] += 1
            continue

        lethality = it["lethality"] or (
            "ArmorPenetration" in tags and dmg
            and not (crit or aspd or "Health" in tags or "OnHit" in tags))

        if crit:
            votes["Crit"] += 1
        if "OnHit" in tags and aspd and "Health" not in tags:
            votes["On-Hit"] += 1
        if lethality:
            votes["Lethality"] += 1
        if ap:
            votes["AP"] += 1
        if defensive and not (dmg or ap or aspd or crit):
            votes["Tank"] += 1
        elif dmg and defensive:
            votes["Bruiser"] += 1
        elif dmg and not (crit or lethality or aspd):
            votes["Bruiser"] += 0.5  # AD generico (Eclipse, Hydra...): leve sesgo a bruiser

    best = max(votes.values())
    hint = KEYSTONE_HINT.get(int(keystone_id or 0))
    if best <= 0:
        return hint or "Mixed"
    tied = [a for a in ARCHETYPE_PRIORITY if votes[a] == best]
    if len(tied) > 1 and hint in tied:
        return hint
    return tied[0]


# ─── Progress management ────────────────────────────────────────────
def save_progress(output_dir: str, done: dict, partial: dict):
    """Save scraping progress for resume."""
    path = os.path.join(output_dir, PROGRESS_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"done": done, "partial": partial, "ts": datetime.now(timezone.utc).isoformat()}, f)
    os.replace(tmp, path)  # escritura atomica: un kill a mitad no corrompe el progreso


def load_progress(output_dir: str) -> tuple[dict, dict]:
    """Load scraping progress."""
    path = os.path.join(output_dir, PROGRESS_FILE)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data.get("done", {}), data.get("partial", {})
    return {}, {}


# ─── Main scraper logic ─────────────────────────────────────────────
def build_matchups_payload(primary_role: str, role_matchups: dict) -> dict:
    """Formato guardado en champion_builds.json -> campeon.matchups.

    roles[ROL] = {weak_against, strong_against} con dicts {champion_id, key, name, win_rate, games}.
    `counters` / `strong_against` (listas de ids del rol principal) se mantienen para clientes antiguos.
    """
    prim = role_matchups.get(primary_role) or {"weak_against": [], "strong_against": []}
    return {
        "primary_role": primary_role,
        "roles": {r: {"weak_against": m["weak_against"], "strong_against": m["strong_against"]}
                  for r, m in role_matchups.items()},
        "counters": [e["champion_id"] for e in prim["weak_against"]],
        "strong_against": [e["champion_id"] for e in prim["strong_against"]],
    }


def roles_of_entry(entry: dict) -> dict:
    """{ROL: viable_role} de las builds ya guardadas de un campeon (None si la fuente no lo indicaba)."""
    out: dict = {}
    for b in entry.get("builds") or []:
        r = b.get("role")
        if r and r not in out:
            out[r] = b.get("viable_role")
    return out


def needs_matchups(entry: dict) -> bool:
    """True si la entrada no tiene matchups en el formato nuevo (matchups.roles)."""
    return not isinstance((entry.get("matchups") or {}).get("roles"), dict)


def collect_matchups(scraper: "MetaScraper", champ_key: str, role_viable: dict) -> dict:
    """Matchups por rol: solo roles con builds y presencia real; si ninguno es viable, el primero con builds."""
    built_roles = list(role_viable)
    counter_roles = [r for r in built_roles if role_viable[r] is not False] or built_roles[:1]
    role_matchups: dict[str, dict] = {}
    for r_up in counter_roles:
        role_key = next((k for k, v in ROLE_UPPER.items() if v == r_up), r_up.lower())
        mu = scraper.scrape_counters(champ_key, role_key)
        role_matchups[r_up] = mu
        log.info(f"   ⚔️  {r_up}: fuerte contra {[e['name'] for e in mu['strong_against']]} · "
                 f"débil contra {[e['name'] for e in mu['weak_against']]}")
    return build_matchups_payload(counter_roles[0] if counter_roles else "", role_matchups)


def run_from_progress(output_path: Path, dd: "DDragon", scraper: "MetaScraper"):
    """--from-progress: toma los campeones del progreso guardado (.scrape_progress.json junto al output), rehace SOLO
    sus matchups con el extractor nuevo y los fusiona en champion_builds.json conservando el resto del catalogo.
    Sirve para probar en una partida real sin esperar al scrape completo. No borra el progreso (se puede seguir
    despues con --resume)."""
    output_dir = str(output_path.parent)
    done, _ = load_progress(output_dir)
    if not done:
        log.error(f"❌ No hay progreso en {os.path.join(output_dir, PROGRESS_FILE)} (¿lo has copiado junto a {output_path.name}?)")
        return
    catalog: dict = {}
    meta: dict = {}
    if output_path.exists():
        with open(output_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        catalog = dict(meta.get("champions") or {})
    log.info(f"📂 Progreso: {len(done)} campeones · catálogo actual: {len(catalog)}\n")
    for cid, entry in done.items():
        rec = dd.champ_by_id.get(int(cid))
        if rec is None or not entry.get("builds"):
            log.warning(f"   ⚠️  {cid}: sin equivalencia en Data Dragon o sin builds — se omite")
            continue
        log.info(f"🏆 {entry.get('name', rec['name'])}")
        entry["matchups"] = collect_matchups(scraper, rec["key"], roles_of_entry(entry))
        catalog[str(cid)] = entry
    meta.update({
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "patch": dd.version,
        "source": f"Datos de Meta · Parche {dd.version}",
        "notes": f"Datos de Meta generados el {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}. "
                 f"Parche {dd.version}. {len(catalog)} campeones.",
        "champions": catalog,
    })
    tmp = str(output_path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)
    os.replace(tmp, output_path)      # atomico: un corte no deja el catalogo a medias
    save_progress(output_dir, done, {})
    log.info(f"\n✅ {len(done)} campeones con matchups nuevos fusionados en {output_path}")
    log.info(f"   Pruebalos en champ select con: {', '.join(e.get('name', '?') for e in done.values())}\n")


def run_matchups_probe(specs: list[str], dd: "DDragon", scraper: "MetaScraper"):
    """--matchups Ahri:mid Garen:top -> imprime las listas strong/weak que se guardarian (no escribe ficheros)."""
    for spec in specs:
        name, _, role = spec.partition(":")
        rec = dd.resolve(key=name, name=name)
        role = (role or "").lower()
        if rec is None or role not in ROLES:
            log.error(f"❌ '{spec}' no valido (usa Campeon:rol con rol en {', '.join(ROLES)})")
            continue
        mu = scraper.scrape_counters(rec["key"], role)
        print(f"\n=== {rec['name']} · {ROLE_UPPER[role]} (id {rec['id']}) ===")
        for title, key in (("strong_against", "strong_against"), ("weak_against", "weak_against")):
            print(f"{title}:")
            for e in mu[key]:
                print(f"   {e['name']:<14} id={e['champion_id']:<4} key={e['key']:<12} WR del pick {e['win_rate']:>5}%  ({e['games']} partidas)")
            if not mu[key]:
                print("   (vacío)")
        own = any(e["champion_id"] == rec["id"] for k in ("strong_against", "weak_against") for e in mu[k])
        print(f"propio campeón en las listas: {'SÍ ❌' if own else 'no ✅'}")


class UpdateCancelled(Exception):
    """run_build_update() detenido por cancel_event (el progreso queda guardado para --resume)."""


def _emit(on_progress, **info):
    """Notifica el avance sin que un fallo del callback pare el scrape."""
    if on_progress is None:
        return
    try:
        on_progress(info)
    except Exception:
        log.debug("on_progress fallo", exc_info=True)


def _open_session(delay: float):
    """(DDragon cargado, MetaScraper). Lanza RuntimeError si Data Dragon no responde."""
    dd = DDragon()
    try:
        dd.load()
    except Exception as exc:
        raise RuntimeError(f"No se pudo cargar Data Dragon: {exc}") from exc
    return dd, MetaScraper(dd, delay=delay)


def _close_session(dd, scraper):
    for obj in (scraper, dd):
        try:
            obj._sess.close()          # evita que el proceso se cuelgue al salir en Windows
        except Exception:
            pass


def _write_json_atomic(path: Path, payload: dict):
    """Escribe payload en `path` sin dejar nunca un archivo a medias (tmp + os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = str(path) + ".part"
    with open(part, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(part, path)


def run_build_update(output_path, on_progress=None, *, delay: float = 2.0, resume: bool = False,
                     viable_only: bool = False, only_champion: str | None = None,
                     only_roles: list[str] | None = None, cancel_event=None) -> dict:
    """Scrape completo -> champion_builds.json en `output_path`. Sin subprocesos ni .bat: se llama desde la app
    (hilo daemon) o desde el CLI. NO toca ningun otro archivo salvo el progreso (.scrape_progress.json junto al
    output, que se borra al terminar bien).

    on_progress(info) recibe dicts: {"stage": "ddragon"|"discover"|"champion"|"save"|"done", "done": n, "total": N,
    "champion": nombre, "message": texto}. cancel_event: threading.Event; si se activa se lanza UpdateCancelled
    despues de guardar el progreso. Devuelve {"patch", "champions", "builds", "errors", "output"}.
    """
    output_path = Path(output_path).resolve()
    output_dir = str(output_path.parent)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    log.info("╔══════════════════════════════════════════════════════╗")
    log.info("║   AetherClient Build Scraper — Datos de Meta         ║")
    log.info("╚══════════════════════════════════════════════════════╝\n")

    _emit(on_progress, stage="ddragon", done=0, total=0, message="Cargando Data Dragon")
    dd, scraper = _open_session(delay)
    try:
        # ── Roles a scrapear ──
        _emit(on_progress, stage="discover", done=0, total=0, message=f"Parche {dd.version}: descubriendo roles")
        if only_champion:
            test_key = only_champion.lower()
            if test_key not in dd.champions:
                test_key = next((k for k, v in dd.champions.items() if v["name"].lower() == test_key), None)
            if test_key is None:
                raise ValueError(f"Campeon '{only_champion}' no encontrado")
            roles_map = {test_key: list(only_roles) if only_roles else list(ROLES)}
            log.info(f"🧪 Modo test: {dd.champions[test_key]['name']} — roles: {roles_map[test_key]}\n")
            scraper.load_viability()
        else:
            roles_map = scraper.discover_champion_roles()
            if not roles_map:
                log.warning("⚠️  No se detectaron roles — probando todos los campeones con todos los roles")
                roles_map = {k: list(ROLES) for k in dd.champions}
            elif not viable_only:
                # Por defecto se scrapean los 5 roles de cada campeon (hay builds para champ select aunque el pick sea
                # off-role); viable_role marca los que no tienen presencia real. Con viable_only solo los viables.
                roles_map = {k: list(ROLES) for k in roles_map}

        done_builds: dict = {}
        if resume:
            done_builds, _ = load_progress(output_dir)
            log.info(f"📂 Reanudando — {len(done_builds)} campeones ya procesados\n" if done_builds
                     else "📂 No hay progreso anterior guardado\n")

        champions_data: dict = {}
        total_champs = len(roles_map)
        errors: list[str] = []

        for idx, (champ_key, champ_roles) in enumerate(sorted(roles_map.items()), 1):
            if cancel_event is not None and cancel_event.is_set():
                save_progress(output_dir, champions_data, {})
                raise UpdateCancelled()
            info = dd.champions.get(champ_key)
            if not info:
                continue
            champ_id, champ_name = str(info["id"]), info["name"]
            _emit(on_progress, stage="champion", done=idx - 1, total=total_champs, champion=champ_name,
                  message=f"{champ_name} ({idx}/{total_champs})")

            if champ_id in done_builds:                       # ya hecho en una ejecucion anterior
                champions_data[champ_id] = done_builds[champ_id]
                if needs_matchups(champions_data[champ_id]):  # progreso hecho con el extractor antiguo
                    log.info(f"[{idx}/{total_champs}] ⚔️  {champ_name}: rehaciendo matchups (formato antiguo)")
                    champions_data[champ_id]["matchups"] = collect_matchups(
                        scraper, champ_key, roles_of_entry(champions_data[champ_id]))
                    save_progress(output_dir, champions_data, {})
                continue

            log.info(f"[{idx}/{total_champs}] 🏆 {champ_name} — roles: {', '.join(champ_roles)}")
            builds_list: list[dict] = []
            role_viable: dict[str, bool | None] = {}     # ROL -> viable_role (None si la fuente no lo indica)
            best_tier = "C"

            for role in champ_roles:
                role_builds = scraper.scrape_build(champ_key, role)
                if not role_builds:
                    log.info(f"   ❌ {role}: sin datos")
                    continue
                for build in role_builds:
                    runes = build.get("runes", {})
                    stats = build.get("stats", {})
                    wr = stats.get("win_rate", 0)
                    pr = stats.get("pick_rate", 0)
                    tier = estimate_tier(wr, pr)
                    build_type = build.get("build_type", "most_played")
                    role_upper = ROLE_UPPER.get(role, role.upper())
                    viable = scraper.is_viable(champ_key, role_upper, build.get("page_positions"))

                    perf_label = "Best WR" if build_type == "highest_winrate" else "Most Played"
                    perks_sel = list(runes.get("selected_perk_ids", []))
                    if len(perks_sel) == 9:  # garantia final: 1 shard legal por fila, sea cual sea la fuente
                        perks_sel = perks_sel[:6] + normalize_shards(perks_sel[6:])
                    archetype = classify_archetype(build.get("core_items", []), dd,
                                                   perks_sel[0] if perks_sel else 0, role_upper)

                    entry = {
                        "name": f"[{archetype}] {champ_name} {role_upper} ({perf_label})",
                        "role": role_upper,
                        "tier": tier,
                        "build_type": build_type,
                        "archetype": archetype,
                        "runes": {
                            "primary_style_id": runes.get("primary_style_id", 0),
                            "sub_style_id": runes.get("sub_style_id", 0),
                            "selected_perk_ids": perks_sel,
                        },
                        "summoner_spells": build.get("summoner_spells", [4, 14]),
                        "starting_items": build.get("starting_items", []),
                        "core_items": build.get("core_items", []),
                        "situational_items": build.get("situational_items", []) + build.get("boots", []),
                        "skill_order": build.get("skill_order", "Q > W > E"),
                        "games": int(build.get("games") or 0),
                        "build_games": int(build.get("build_games") or 0),
                        "notes": f"WR: {wr}% · PR: {pr}% — Meta · Parche {dd.version} ({build_type})",
                    }
                    if viable is not None:
                        entry["viable_role"] = viable
                    role_viable[role_upper] = viable
                    builds_list.append(entry)

                    tier_rank = {"S": 0, "A": 1, "B": 2, "C": 3, "D": 4}
                    if tier_rank.get(tier, 9) < tier_rank.get(best_tier, 9):
                        best_tier = tier

                    type_label = "👑" if build_type == "highest_winrate" else "🔥"
                    log.info(f"   ✅ {role} {type_label}: {len(runes.get('selected_perk_ids', []))} perks, "
                             f"{len(build.get('core_items', []))} core items, WR {wr}%, PR {pr}%, "
                             f"games {entry['games']} (build {entry['build_games']}), viable_role {entry.get('viable_role')}")

            if not builds_list:
                errors.append(champ_name)
                log.info(f"   ⚠️  Sin builds validas para {champ_name}")
                continue

            champions_data[champ_id] = {
                "name": champ_name,
                "tier": best_tier,
                "matchups": collect_matchups(scraper, champ_key, role_viable),
                "builds": builds_list,
            }
            save_progress(output_dir, champions_data, {})     # tras CADA campeon: un corte no pierde nada

        # ── JSON final ──
        _emit(on_progress, stage="save", done=total_champs, total=total_champs, message="Guardando datos")
        now = datetime.now(timezone.utc)
        output = {
            "updated": now.strftime("%Y-%m-%d"),
            "patch": dd.version,
            "source": f"Datos de Meta · Parche {dd.version}",
            "notes": (f"Datos de Meta generados el {now.strftime('%Y-%m-%d %H:%M UTC')}. "
                      f"Parche {dd.version}. {len(champions_data)} campeones."),
            "champions": champions_data,
        }
        _write_json_atomic(output_path, output)
        progress_path = os.path.join(output_dir, PROGRESS_FILE)
        if os.path.exists(progress_path):
            os.remove(progress_path)

        total_builds = sum(len(c["builds"]) for c in champions_data.values())
        log.info(f"\n{'='*55}\n✅ ¡Completado! {len(champions_data)} campeones, {total_builds} builds → {output_path}")
        if errors:
            log.info(f"   ⚠️  {len(errors)} campeones sin datos: {', '.join(errors[:10])}")
        log.info(f"{'='*55}\n")
        _emit(on_progress, stage="done", done=total_champs, total=total_champs, message="Completado")
        return {"patch": dd.version, "champions": len(champions_data), "builds": total_builds,
                "errors": errors, "output": str(output_path)}
    finally:
        _close_session(dd, scraper)


def run_scraper(args):
    """Entrada del CLI: sondas de matchups / --from-progress y, si no, run_build_update()."""
    # El modo test no debe pisar el champion_builds.json real: salida propia salvo que se indique --output.
    output_path = Path(args.output or ("champion_builds_test.json" if args.test else "champion_builds.json")).resolve()

    if args.matchups or args.from_progress:
        try:
            dd, scraper = _open_session(args.delay)
        except RuntimeError as exc:
            log.error(f"❌ {exc}")
            sys.exit(1)
        try:
            if args.matchups:
                run_matchups_probe(args.matchups, dd, scraper)
            else:
                run_from_progress(output_path, dd, scraper)
        finally:
            _close_session(dd, scraper)
        return

    try:
        run_build_update(output_path, delay=args.delay, resume=args.resume, viable_only=args.viable_only,
                         only_champion=args.test, only_roles=args.roles.split(",") if args.roles else None)
    except (RuntimeError, ValueError) as exc:
        log.error(f"❌ {exc}")
        sys.exit(1)
    log.info("📌 Copia champion_builds.json a %APPDATA%\\AetherClient (o deja que la app se actualice sola).\n")


# ─── CLI ─────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Herramienta de desarrollo: genera champion_builds.json (datos de Meta)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Ejemplos:
  python scrape_builds.py                        # Scrape completo
  python scrape_builds.py --test Aatrox          # Solo un campeon (test)
  python scrape_builds.py --test Aatrox --roles top,mid
  python scrape_builds.py --matchups Ahri:mid Garen:top   # Probar solo matchups (no escribe ficheros)
  python scrape_builds.py --from-progress        # Matchups nuevos de los campeones del progreso -> champion_builds.json
  python scrape_builds.py --resume               # Reanudar scrape anterior
  python scrape_builds.py --delay 3              # Mas lento (evitar ban)
  python scrape_builds.py --output builds.json   # Ruta personalizada
        """,
    )
    parser.add_argument("--output", "-o", default=None,
                        help="Ruta del archivo de salida (default: champion_builds.json; en --test: champion_builds_test.json)")
    parser.add_argument("--test", "-t", default=None,
                        help="Modo test: scrapear solo un campeon")
    parser.add_argument("--roles", default=None,
                        help="Roles a scrapear, separados por coma (default: todos)")
    parser.add_argument("--delay", "-d", type=float, default=2.0,
                        help="Segundos entre requests (default: 2.0)")
    parser.add_argument("--matchups", nargs="+", metavar="CAMPEON:ROL", default=None,
                        help="Solo prueba la extraccion de matchups, p. ej. --matchups Ahri:mid Garen:top (no escribe nada)")
    parser.add_argument("--from-progress", action="store_true",
                        help="Rehace solo los matchups de los campeones del progreso guardado y los fusiona en "
                             "champion_builds.json (conserva el resto). Para probar en una partida sin el scrape completo")
    parser.add_argument("--viable-only", action="store_true",
                        help="Scrapear solo los roles con presencia real en la tier list (default: los 5 roles)")
    parser.add_argument("--resume", "-r", action="store_true",
                        help="Reanudar desde el ultimo progreso guardado")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Mostrar logs de debug")

    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s",
                        handlers=[logging.StreamHandler(sys.stdout)])

    try:
        run_scraper(args)
    except KeyboardInterrupt:
        log.info("\n\n⏹️  Scrape interrumpido. Usa --resume para reanudar.\n")
    except Exception as exc:
        log.error(f"\n❌ Error fatal: {exc}")
        log.info("   El progreso se ha guardado. Usa --resume para reanudar.\n")
        raise
    finally:
        # Force-exit to prevent lingering connection pool threads on Windows
        sys.exit(0)


if __name__ == "__main__":
    main()
