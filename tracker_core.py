"""
tracker_core.py - Logica del Tracker sin interfaz (antes dentro de tracker_ui.py).

Contiene TrackerAPI / TrackerCache, la normalizacion de colas y lineas, lp_abs() y el acceso a Data Dragon
(version y mapa id -> key de campeon). No importa customtkinter ni Tk: la usa desktop_ui/bridge.py.
Las funciones se movieron tal cual desde tracker_ui.py; no hay logica duplicada.
"""

import asyncio
import copy
import hashlib
import json
import logging
import os
import threading
import time
import urllib.request
from typing import Optional

from ai_score import normalize_role

logger = logging.getLogger("autologger.tracker")


TIER_COLORS = {
    "IRON": "#6B655B",
    "BRONZE": "#A0714E",
    "SILVER": "#8899AA",
    "GOLD": "#D4A843",
    "PLATINUM": "#2EA8A1",
    "EMERALD": "#249B5E",
    "DIAMOND": "#6F8CF5",
    "MASTER": "#9B59B6",
    "GRANDMASTER": "#E84057",
    "CHALLENGER": "#F4C874",
    "UNRANKED": "#9A90B5",
}

TIER_ORDER = {
    "CHALLENGER": 0, "GRANDMASTER": 1, "MASTER": 2, "DIAMOND": 3,
    "EMERALD": 4, "PLATINUM": 5, "GOLD": 6, "SILVER": 7,
    "BRONZE": 8, "IRON": 9, "UNRANKED": 10,
}

# Summoner spell names (ID -> internal DDragon key)
SUMMONER_SPELL_NAMES = {
    1: "SummonerBoost", 3: "SummonerExhaust", 4: "SummonerFlash",
    6: "SummonerHaste", 7: "SummonerHeal", 11: "SummonerSmite",
    12: "SummonerTeleport", 13: "SummonerMana", 14: "SummonerDot",
    21: "SummonerBarrier", 30: "SummonerPoroRecall", 31: "SummonerPoroThrow",
    32: "SummonerSnowball", 39: "SummonerSnowURFSnowball_Mark",
    54: "Summoner_UltBookPlaceholder", 55: "Summoner_UltBookSmitePlaceholder",
}

# Friendly display names for summoner spells
SUMMONER_SPELL_DISPLAY = {
    1: "Cleanse", 3: "Exhaust", 4: "Flash", 6: "Ghost", 7: "Heal",
    11: "Smite", 12: "Teleport", 13: "Clarity", 14: "Ignite",
    21: "Barrier", 32: "Snowball",
}

# Role/position display
ROLE_DISPLAY = {
    "TOP": "TOP", "JUNGLE": "JG", "MIDDLE": "MID",
    "BOTTOM": "ADC", "UTILITY": "SUP",
}
ROLE_ICONS = {
    "TOP": "⚔", "JUNGLE": "\U0001F332", "MIDDLE": "✨",
    "BOTTOM": "\U0001F3AF", "UTILITY": "\U0001F6E1",
}

# Platform-to-region mapping (duplicated here to avoid importing from mobile package)
PLATFORM_TO_REGION = {
    "br1": "americas", "la1": "americas", "la2": "americas",
    "na1": "americas", "oc1": "americas",
    "eun1": "europe", "euw1": "europe", "tr1": "europe", "ru": "europe",
    "jp1": "asia", "kr": "asia",
    "ph2": "asia", "sg2": "asia", "th2": "asia", "tw2": "asia", "vn2": "asia",
}

PLATFORMS = ["br1", "eun1", "euw1", "jp1", "kr", "la1", "la2", "na1", "oc1",
             "ph2", "ru", "sg2", "th2", "tr1", "tw2", "vn2"]

PLATFORM_DISPLAY = {
    "br1": "BR", "eun1": "EUNE", "euw1": "EUW", "jp1": "JP", "kr": "KR",
    "la1": "LAN", "la2": "LAS", "na1": "NA", "oc1": "OCE",
    "ph2": "PH", "ru": "RU", "sg2": "SG", "th2": "TH", "tr1": "TR",
    "tw2": "TW", "vn2": "VN",
}


# ---------------------------------------------------------------------------
#  DDragon helpers — version & champion map (the icons are loaded by the web UI)
# ---------------------------------------------------------------------------
_ddragon_version_cache: Optional[str] = None
_ddragon_version_fail_ts = 0.0                  # evita reintentar (y bloquear) en cada llamada si falla
_champion_data_cache: Optional[dict] = None
_champion_data_ver: Optional[str] = None        # version de DDragon con la que se construyo el mapa
_champion_data_fail_ts = 0.0
_DDRAGON_FALLBACK_VERSION = "14.23.1"
_RETRY_COOLDOWN = 30.0



def _get_ddragon_version() -> str:
    global _ddragon_version_cache, _ddragon_version_fail_ts
    if _ddragon_version_cache:
        return _ddragon_version_cache
    if time.time() - _ddragon_version_fail_ts < _RETRY_COOLDOWN:
        return _DDRAGON_FALLBACK_VERSION
    try:
        req = urllib.request.Request("https://ddragon.leagueoflegends.com/api/versions.json")
        with urllib.request.urlopen(req, timeout=8) as resp:
            versions = json.loads(resp.read())
            _ddragon_version_cache = versions[0]
            return _ddragon_version_cache
    except Exception:
        _ddragon_version_fail_ts = time.time()
        logger.warning("Could not fetch DDragon version, using fallback")
        return _DDRAGON_FALLBACK_VERSION


def _get_champion_data() -> dict:
    """Return {champion_id_int: champion_key_str} mapping from DDragon.
    El valor es el `id` oficial de DDragon (p. ej. "MonkeyKing", "Kaisa", "RekSai"). Se llama desde
    hilos de fondo; nunca desde el render de widgets."""
    global _champion_data_cache, _champion_data_ver, _champion_data_fail_ts
    if _champion_data_cache and (not _ddragon_version_cache
                                 or _champion_data_ver == _ddragon_version_cache):
        return _champion_data_cache
    if time.time() - _champion_data_fail_ts < _RETRY_COOLDOWN:
        return _champion_data_cache or {}
    try:
        ver = _get_ddragon_version()
        url = f"https://ddragon.leagueoflegends.com/cdn/{ver}/data/en_US/champion.json"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        mapping = {}
        for champ in data.get("data", {}).values():
            cid = int(champ.get("key", 0))
            mapping[cid] = champ.get("id", "")  # e.g. "Ahri", "MissFortune"
        _champion_data_cache = mapping
        _champion_data_ver = ver
        return mapping
    except Exception:
        _champion_data_fail_ts = time.time()
        logger.warning("Failed to load DDragon champion data", exc_info=True)
        return _champion_data_cache or {}


_champ_map_thread: Optional[threading.Thread] = None


def _warm_champion_data():
    """Carga el mapa id->key en un hilo de fondo (idempotente)."""
    global _champ_map_thread
    if _champ_map_thread is None or not _champ_map_thread.is_alive():
        _champ_map_thread = threading.Thread(target=_get_champion_data, daemon=True, name="champ-map")
        _champ_map_thread.start()


def _champion_name_from_id(champion_id: int) -> str:
    """Solo texto. NO bloquea: lee la cache y, si aun no hay mapa, lo pide en segundo plano."""
    if not _champion_data_cache:
        _warm_champion_data()
        return f"Champ{champion_id}"
    return _champion_data_cache.get(champion_id, f"Champ{champion_id}")


def _fmt_number(n: int) -> str:
    """Format a number to K/M shorthand."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    elif n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


# ---------------------------------------------------------------------------
#  Riot API client (sync wrapper around the async riot_api module)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
#  Persistent cache (tracker_cache.json)
# ---------------------------------------------------------------------------
CACHE_FILE = "tracker_cache.json"
PROFILE_TTL = 900                 # profile / rank / recent-match list: 15 minutes
MATCH_TTL = 7 * 24 * 3600         # a finished match never changes: keep it 7 days...
MATCH_MAX = 100                   # ...or the last 100 matches used, whichever limit is hit first
PROFILE_MAX = 40
LP_RETENTION = 30 * 24 * 3600     # LP snapshots: keep the last 30 days...
LP_MAX_POINTS = 500               # ...at most this many points per player and queue...
LP_MAX_PLAYERS = 100              # ...for the most recently seen players
LP_QUEUES = {"solo": "soloq", "flex": "flex"}      # key in card["ranked"] -> series key

_QUEUE_BY_ID = {420: "soloq", 440: "flex", 400: "normal", 430: "normal", 480: "normal", 490: "normal",
                450: "aram", 2400: "aram"}
_LP_TIERS = {"IRON": 0, "BRONZE": 1, "SILVER": 2, "GOLD": 3, "PLATINUM": 4, "EMERALD": 5, "DIAMOND": 6,
             "MASTER": 7, "GRANDMASTER": 7, "CHALLENGER": 7}       # apex tiers share one LP ladder
_LP_DIVISIONS = {"IV": 0, "III": 1, "II": 2, "I": 3}


def normalize_queue(queue_id, game_mode: str = "") -> str:
    """queueId (match-v5 / LCU) -> "soloq" | "flex" | "normal" | "aram" | "other"."""
    try:
        q = _QUEUE_BY_ID.get(int(queue_id))
    except (TypeError, ValueError):
        q = None
    if q:
        return q
    return "aram" if str(game_mode or "").upper() == "ARAM" else "other"


def normalize_lane(position) -> str:
    """teamPosition / LCU lane -> "TOP" | "JUNGLE" | "MID" | "ADC" | "SUPPORT" ("" if unknown, e.g. ARAM)."""
    r = normalize_role(position)
    return "" if r == "DEFAULT" else r


def _enrich_record(rec: dict) -> dict:
    """Adds the normalized `queue` and `lane` to a match record (derived from queue_id / position)."""
    rec["queue"] = normalize_queue(rec.get("queue_id"), rec.get("game_mode"))
    rec["lane"] = normalize_lane(rec.get("position"))
    return rec


def lp_abs(tier: str, rank: str, lp) -> int:
    """Rank -> one continuous number (Iron IV 0 LP = 0; each division +100; Master+ = 2800 + LP) for charts."""
    t = _LP_TIERS.get(str(tier or "").upper())
    if t is None:
        return 0
    try:
        lp = int(lp or 0)
    except (TypeError, ValueError):
        lp = 0
    if t >= 7:
        return 7 * 400 + lp
    return t * 400 + _LP_DIVISIONS.get(str(rank or "").upper(), 0) * 100 + lp


class TrackerCache:
    """tracker_cache.json next to the other config files (relative to config_dir: works with PyInstaller).

    * profiles: key -> {"ts", "data"}  (TTL PROFILE_TTL). `data` never holds the puuid / summonerId.
    * matches:  match_id -> {"ts", "used", "p": {player_hash: record}}  (immutable once finished).
      Players are stored under a SHA-256 prefix of their puuid, never the puuid itself.
      Every record carries the normalized `queue` ("soloq"/"flex"/"normal"/"aram"/"other") and
      `lane` ("TOP"/"JUNGLE"/"MID"/"ADC"/"SUPPORT", "" if unknown).
    * lp_history: player_hash -> {"soloq": [{"t","tier","rank","lp"}...], "flex": [...]}  (30 days, only
      changes; read it with get_lp_series()).
    Thread-safe. load()/save() do disk I/O: call them from worker threads only, never from Tk's thread."""

    VERSION = 2          # v1 files are migrated on load (queue/lane are derived from queue_id/position)

    def __init__(self, config_dir: str, clock=time.time):
        self.path = os.path.join(config_dir or ".", CACHE_FILE)
        self._clock = clock
        self._lock = threading.RLock()
        self._profiles: dict = {}
        self._matches: dict = {}
        self._lp: dict = {}
        self._dirty = False

    @staticmethod
    def profile_key(platform: str, game_name: str, tag_line: str, count: int) -> str:
        raw = f"{platform}|{game_name.strip().lower()}#{tag_line.strip().lstrip('#').lower()}|{int(count)}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def player_hash(puuid: str) -> str:
        return hashlib.sha256(str(puuid).encode("utf-8")).hexdigest()[:16]

    # -- disk -------------------------------------------------------------------------------------
    def load(self) -> None:
        with self._lock:
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except FileNotFoundError:
                return
            except (OSError, ValueError):
                logger.warning("tracker_cache.json is unreadable: starting with an empty cache")
                return
            if not isinstance(raw, dict) or raw.get("version") not in (1, self.VERSION):
                return
            migrating = raw.get("version") != self.VERSION
            profiles, matches = raw.get("profiles"), raw.get("matches")
            if isinstance(profiles, dict):
                self._profiles = {k: v for k, v in profiles.items() if isinstance(v, dict)
                                  and isinstance(v.get("ts"), (int, float)) and isinstance(v.get("data"), dict)}
            if isinstance(matches, dict):
                self._matches = {k: v for k, v in matches.items() if isinstance(v, dict)
                                 and isinstance(v.get("ts"), (int, float)) and isinstance(v.get("p"), dict)}
                for e in self._matches.values():
                    e["p"] = {h: _enrich_record(r) for h, r in e["p"].items() if isinstance(r, dict)}
            if isinstance(raw.get("lp_history"), dict):
                self._lp = self._clean_lp(raw["lp_history"])
            self._dirty = self._dirty or migrating
            self._prune()
            logger.info("Tracker cache loaded (%d profiles, %d matches)", len(self._profiles), len(self._matches))

    def save(self) -> None:
        with self._lock:
            if not self._dirty:
                return
            self._prune()
            payload = {"version": self.VERSION, "profiles": self._profiles, "matches": self._matches,
                       "lp_history": self._lp}
            tmp = f"{self.path}.{threading.get_ident()}.tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(payload, f, separators=(",", ":"), ensure_ascii=False)
                os.replace(tmp, self.path)          # atomic: never a half-written cache
                self._dirty = False
            except OSError as e:
                logger.warning("Could not write tracker_cache.json (%s)", type(e).__name__)
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def _prune(self) -> None:
        now = self._clock()
        self._profiles = {k: v for k, v in self._profiles.items() if 0 <= now - v["ts"] < PROFILE_TTL}
        if len(self._profiles) > PROFILE_MAX:
            keep = sorted(self._profiles, key=lambda k: self._profiles[k]["ts"], reverse=True)[:PROFILE_MAX]
            self._profiles = {k: self._profiles[k] for k in keep}
        self._matches = {k: v for k, v in self._matches.items() if now - v["ts"] < MATCH_TTL}
        if len(self._matches) > MATCH_MAX:
            keep = sorted(self._matches, key=lambda k: self._matches[k].get("used", self._matches[k]["ts"]),
                          reverse=True)[:MATCH_MAX]
            self._matches = {k: self._matches[k] for k in keep}
        cutoff = now - LP_RETENTION
        lp = {}
        for ph, queues in self._lp.items():
            kept = {}
            for q, pts in queues.items():
                pts = [pt for pt in pts if pt["t"] >= cutoff][-LP_MAX_POINTS:]
                if pts:
                    kept[q] = pts
            if kept:
                lp[ph] = kept
        if len(lp) > LP_MAX_PLAYERS:
            newest = sorted(lp, key=lambda h: max(pt["t"] for pts in lp[h].values() for pt in pts), reverse=True)
            lp = {h: lp[h] for h in newest[:LP_MAX_PLAYERS]}
        self._lp = lp

    @staticmethod
    def _clean_lp(raw: dict) -> dict:
        """Validates lp_history read from disk: unknown shapes are dropped, never trusted."""
        out = {}
        for ph, queues in raw.items():
            if not isinstance(ph, str) or not isinstance(queues, dict):
                continue
            for q in ("soloq", "flex"):
                pts = []
                for pt in queues.get(q) or []:
                    if (isinstance(pt, dict) and isinstance(pt.get("t"), (int, float))
                            and isinstance(pt.get("tier"), str) and isinstance(pt.get("lp"), (int, float))):
                        pts.append({"t": int(pt["t"]), "tier": pt["tier"].upper(),
                                    "rank": str(pt.get("rank") or "").upper(), "lp": int(pt["lp"])})
                if pts:
                    pts.sort(key=lambda x: x["t"])
                    out.setdefault(ph, {})[q] = pts
        return out

    # -- LP snapshots (30 days, only when the rank/LP changed) -----------------------------------------
    def record_ranked(self, player_hash: str, ranked) -> int:
        """Stores a point per queue (`ranked` = card["ranked"]: {"solo": {...}, "flex": {...}}) when
        (tier, rank, lp) differs from the last stored one. Keyed by the hashed player, never the puuid.
        Returns how many points were added. Call it only with a freshly fetched rank."""
        if not player_hash or not isinstance(ranked, dict):
            return 0
        added = 0
        with self._lock:
            now = int(self._clock())
            for src, q in LP_QUEUES.items():
                e = ranked.get(src)
                if not isinstance(e, dict):
                    continue
                tier = str(e.get("tier") or "").upper()
                if tier in ("", "UNRANKED", "NONE"):
                    continue
                try:
                    lp = int(e.get("lp") or 0)
                except (TypeError, ValueError):
                    continue
                rank = str(e.get("rank") or "").upper()
                series = self._lp.setdefault(player_hash, {}).setdefault(q, [])
                last = series[-1] if series else None
                if last and (last["tier"], last["rank"], last["lp"]) == (tier, rank, lp):
                    continue
                series.append({"t": max(now, last["t"]) if last else now, "tier": tier, "rank": rank, "lp": lp})
                added += 1
            if added:
                self._dirty = True
        return added

    def get_lp_series(self, player_hash: str, queue: str = "soloq", days: int = 7,
                      include_baseline: bool = True) -> list:
        """Points of the last `days` days (oldest first): [{"t","tier","rank","lp","abs_lp"}].
        Points are stored only on change, so with include_baseline the last point BEFORE the window is
        prepended (real timestamp): the chart then knows the rank the window started at."""
        q = {"solo": "soloq", "soloq": "soloq", "flex": "flex"}.get(str(queue).lower())
        if not q:
            return []
        with self._lock:
            now = self._clock()
            keep_from = now - LP_RETENTION          # retention also holds between saves (save() skips pruning when clean)
            pts = sorted((pt for pt in self._lp.get(player_hash, {}).get(q, []) if pt["t"] >= keep_from),
                         key=lambda x: x["t"])
            cutoff = now - max(0.0, float(days)) * 86400
            inside = [pt for pt in pts if pt["t"] >= cutoff]
            before = [pt for pt in pts if pt["t"] < cutoff]
            out = ([before[-1]] if include_baseline and before else []) + inside
            return [{**pt, "abs_lp": lp_abs(pt["tier"], pt["rank"], pt["lp"])} for pt in out]

    # -- profiles (TTL 15 min) -----------------------------------------------------------------------
    def get_profile(self, key: str):
        """(data copy, age in seconds) if still fresh, else None."""
        with self._lock:
            e = self._profiles.get(key)
            if not e:
                return None
            age = self._clock() - e["ts"]
            if age < 0 or age >= PROFILE_TTL:
                return None
            return copy.deepcopy(e["data"]), age

    def put_profile(self, key: str, data: dict) -> None:
        with self._lock:
            self._profiles[key] = {"ts": self._clock(), "data": copy.deepcopy(data)}
            self._dirty = True

    # -- finished matches (immutable) -------------------------------------------------------------
    def get_match_record(self, match_id: str, player_hash: str):
        with self._lock:
            e = self._matches.get(match_id)
            if not e or self._clock() - e["ts"] >= MATCH_TTL:
                return None
            rec = e["p"].get(player_hash)
            if rec is None:
                return None
            if "queue" not in rec or "lane" not in rec:
                _enrich_record(rec)
            e["used"] = self._clock()
            self._dirty = True
            return copy.deepcopy(rec)

    def put_match(self, match_id: str, records: dict) -> None:
        if not match_id or not records:
            return
        with self._lock:
            now = self._clock()
            e = self._matches.setdefault(match_id, {"ts": now, "used": now, "p": {}})
            fresh = copy.deepcopy(records)
            for r in fresh.values():
                if isinstance(r, dict):
                    _enrich_record(r)
            e["p"].update(fresh)
            e["used"] = now
            self._dirty = True


def _extended_record(p: dict, info: dict) -> dict:
    """One participant of a finished match -> the compact record the Tracker UI renders."""
    team = p.get("teamId")
    team_kills = (sum(x.get("kills", 0) for x in info.get("participants", []) if x.get("teamId") == team)
                  if team is not None else 0)
    rec = {
        # Basic
        "champion_id": p.get("championId", 0),
        "champion_name": p.get("championName", ""),
        "win": p.get("win", False),
        "kills": p.get("kills", 0),
        "deaths": p.get("deaths", 0),
        "assists": p.get("assists", 0),
        "team_kills": team_kills,
        # CS & economy
        "cs": p.get("totalMinionsKilled", 0) + p.get("neutralMinionsKilled", 0),
        "gold": p.get("goldEarned", 0),
        # Damage
        "damage": p.get("totalDamageDealtToChampions", 0),
        "damage_taken": p.get("totalDamageTaken", 0),
        "magic_damage": p.get("magicDamageDealtToChampions", 0),
        "physical_damage": p.get("physicalDamageDealtToChampions", 0),
        "true_damage": p.get("trueDamageDealtToChampions", 0),
        # Vision
        "vision_score": p.get("visionScore", 0),
        "wards_placed": p.get("wardsPlaced", 0),
        "wards_killed": p.get("wardsKilled", 0),
        "control_wards": p.get("visionWardsBoughtInGame", 0),
        # Healing
        "healing": p.get("totalHeal", 0),
        "healing_teammates": p.get("totalHealsOnTeammates", 0),
        "shielding": p.get("totalDamageShieldedOnTeammates", 0),
        # Multi-kills
        "double_kills": p.get("doubleKills", 0),
        "triple_kills": p.get("tripleKills", 0),
        "quadra_kills": p.get("quadraKills", 0),
        "penta_kills": p.get("pentaKills", 0),
        "largest_multi_kill": p.get("largestMultiKill", 0),
        "killing_spree": p.get("largestKillingSpree", 0),
        "first_blood": p.get("firstBloodKill", False),
        # Objectives
        "turret_kills": p.get("turretKills", 0),
        "inhibitor_kills": p.get("inhibitorKills", 0),
        # Items
        "items": [p.get(f"item{i}", 0) for i in range(7)],
        # Summoner spells
        "spell1": p.get("summoner1Id", 0),
        "spell2": p.get("summoner2Id", 0),
        # Role / position
        "position": p.get("teamPosition", ""),
        "role": p.get("role", ""),
        # Level
        "champ_level": p.get("champLevel", 0),
        # Game info
        "duration": info.get("gameDuration", 0),
        "queue_id": info.get("queueId", 0),
        "game_mode": info.get("gameMode", ""),
        "game_creation": info.get("gameCreation", 0),
    }
    return _enrich_record(rec)


class TrackerAPI:
    """Thin synchronous bridge to the async RiotAPIClient from riot_api.py."""

    def __init__(self, config_dir: str):
        self.config_dir = config_dir
        self._client = None
        self._lcu = None                       # module mobile.lcu (None until first needed)
        self._lcu_failed = False
        self._cache = TrackerCache(config_dir)
        self._cache.load()                     # TrackerAPI is built in a worker thread: disk I/O is fine here
        self._load_client()

    @staticmethod
    def _decrypt_api_key(encrypted: str) -> str:
        """Decrypt an api_key_enc value using the same Fernet key as the main app."""
        try:
            import base64, hashlib
            from cryptography.fernet import Fernet
            seed = b"AutoLogger by Gasson - Riot API Tracker"
            key = base64.urlsafe_b64encode(hashlib.sha256(seed).digest())
            return Fernet(key).decrypt(encrypted.encode()).decode()
        except Exception:
            logger.warning("Could not decrypt api_key_enc")
            return ""

    def _load_client(self):
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "riot_api", os.path.join(self.config_dir, "mobile", "riot_api.py"))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                # riot_proxy_url (settings.json) first; else the optional local key; else None
                self._client = mod.build_client(self.config_dir)
                if self._client:
                    logger.info("Tracker API client loaded (mode=%s, platform=%s)",
                                self._client.mode, self._client.platform)
                else:
                    logger.warning("No Riot proxy URL or API key configured")
        except Exception:
            logger.exception("Could not load riot_api module")

    def reload_config(self):
        self._close()
        self._load_client()

    def _close(self):
        if self._client:
            try:
                loop = asyncio.new_event_loop()
                loop.run_until_complete(self._client._http.aclose())
                loop.close()
            except Exception:
                pass
        self._client = None

    @property
    def is_ready(self) -> bool:
        return self._client is not None

    @property
    def api_mode(self) -> str:
        """"proxy" | "key" | "none": where the Riot API data comes from."""
        return getattr(self._client, "mode", "none") if self._client else "none"

    @property
    def api_error(self) -> str:
        """Last API failure kind ("forbidden" / "rate_limited" / "unavailable") or ""."""
        return getattr(self._client, "last_error", "") if self._client else ""

    def _lcu_module(self):
        """mobile.lcu (the League client reader), loaded lazily; None if it cannot be loaded."""
        if self._lcu is None and not self._lcu_failed:
            try:
                import importlib.util
                try:
                    self._lcu = importlib.import_module("mobile.lcu")
                except ImportError:
                    spec = importlib.util.spec_from_file_location(
                        "autologger_tracker_lcu", os.path.join(self.config_dir, "mobile", "lcu.py"))
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    self._lcu = mod
            except Exception:
                self._lcu_failed = True
                logger.warning("Local League client reader not available")
        return self._lcu

    def search_player(self, game_name: str, tag_line: str, platform: str = None,
                      match_count: int = 15, force_refresh: bool = False) -> Optional[dict]:
        """Cache (15 min) -> local League client (LCU) -> Riot API. Blocking: call from a worker thread.
        force_refresh=True (the Refresh button) skips the profile cache and the API's in-memory cache;
        finished matches are immutable, so they are still served from tracker_cache.json."""
        platform = platform or (self._client.platform if self._client else "euw1")
        key = TrackerCache.profile_key(platform, game_name, tag_line, match_count)

        if not force_refresh:
            hit = self._cache.get_profile(key)
            if hit:
                data, age = hit
                data["_source"], data["_age"] = "cache", age
                return data

        result = self._search_local(game_name, tag_line, match_count)
        source = "lcu"
        if result is None:
            if force_refresh and self._client:
                self._client.clear_cache()
            result = self._search_riot(game_name, tag_line, platform, match_count)
            source = "api"
        if result is None:
            return None
        if result.get("puuid"):                        # LP snapshots: keyed by the hash, never by the puuid
            phash = TrackerCache.player_hash(result["puuid"])
            self._cache.record_ranked(phash, result.get("ranked"))
            result["player_hash"] = phash              # lets the UI call get_lp_series() without the puuid
        result.pop("puuid", None)                      # neither the UI nor the cache needs them
        result.pop("summoner_id", None)
        self._cache.put_profile(key, result)
        self._cache.save()
        result["_source"], result["_age"] = source, 0.0
        return result

    def get_lp_series(self, player_hash: str, queue: str = "soloq", days: int = 7) -> list:
        """LP points of the last `days` days for result["player_hash"] (see TrackerCache.get_lp_series)."""
        return self._cache.get_lp_series(player_hash, queue, days)

    def _search_local(self, game_name: str, tag_line: str, match_count: int) -> Optional[dict]:
        """Stats of the logged-in League client account, if it is the requested Riot ID."""
        lcu = self._lcu_module()
        if lcu is None:
            return None
        loop = asyncio.new_event_loop()
        try:
            result = loop.run_until_complete(lcu.fetch_local_player_stats(game_name, tag_line, match_count))
        except Exception as e:
            logger.info("Local League client read failed (%s)", type(e).__name__)
            return None
        finally:
            loop.close()
        if not result:
            return None
        phash = TrackerCache.player_hash(result.get("puuid", ""))
        for rec in result.get("extended_matches", []):
            mid = rec.pop("_match_id", "")
            if mid and result.get("puuid"):
                self._cache.put_match(mid, {phash: dict(rec)})   # the Riot API path will not re-download it
        return result

    def _search_riot(self, game_name: str, tag_line: str, platform: str, match_count: int) -> Optional[dict]:
        if not self._client:
            return None
        orig_platform = self._client.platform
        orig_region = self._client.region
        if platform and platform != orig_platform:
            self._client.platform = platform
            self._client.region = PLATFORM_TO_REGION.get(platform, "europe")
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(self._search_async(game_name, tag_line, match_count))
        except Exception:
            logger.exception("search_player failed")
            return None
        finally:
            loop.close()
            self._client.platform = orig_platform
            self._client.region = orig_region

    async def _search_async(self, game_name: str, tag_line: str,
                             match_count: int) -> Optional[dict]:
        client = self._client
        if not client:
            return None

        # 1) Look up account by Riot ID
        acct = await client.get_account_by_riot_id(game_name, tag_line)
        if not acct or not acct.get("puuid"):
            return None

        puuid = acct["puuid"]
        phash = TrackerCache.player_hash(puuid)

        # 2) Get summoner for summoner_id
        summoner = await client.get_summoner_by_puuid(puuid)
        summoner_id = (summoner or {}).get("id", "")
        summoner_level = (summoner or {}).get("summonerLevel", 0)
        profile_icon_id = (summoner or {}).get("profileIconId", 0)

        # 3) Build the player card (rank, mastery, matches)
        card = await client.fetch_player_card(puuid, summoner_id, champion_id=0)

        # 4) Get top masteries
        top_masteries = await client.get_top_masteries(puuid, count=7) or []

        # 5) Extended matches. A finished match never changes: tracker_cache.json is read first and
        #    only matches never seen before are downloaded (then stored with all 10 participants).
        extended_matches = []
        match_ids = await client.get_match_ids(puuid, count=match_count, queue=420)
        if not match_ids:
            match_ids = await client.get_match_ids(puuid, count=match_count)
        for mid in (match_ids or [])[:match_count]:
            rec = self._cache.get_match_record(mid, phash)
            if rec is None:
                mdata = await client.get_match(mid)
                if not mdata or not mdata.get("info"):
                    continue
                info = mdata["info"]
                records = {TrackerCache.player_hash(p["puuid"]): _extended_record(p, info)
                           for p in info.get("participants", []) if p.get("puuid")}
                self._cache.put_match(mid, records)
                rec = copy.deepcopy(records.get(phash))
            if rec:
                extended_matches.append(rec)

        card["summoner_level"] = summoner_level
        card["profile_icon_id"] = profile_icon_id
        card["top_masteries"] = top_masteries
        card["extended_matches"] = extended_matches
        return card


# ---------------------------------------------------------------------------
#  Tracker page (customtkinter UI)
# ---------------------------------------------------------------------------
