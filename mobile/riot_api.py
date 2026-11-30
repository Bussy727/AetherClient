"""
Riot Games API client for AutoLogger.

Handles rate limiting, caching, and regional routing for the Riot API endpoints
used during champ select to show player stats (rank, mastery, match history).

Regional routing:
  - Platform routes (euw1, na1, kr…): summoner-v4, league-v4, champion-mastery-v4
  - Region routes (europe, americas, asia): account-v1, match-v5

Rate limits (development key):
  - 20 requests / 1 second
  - 100 requests / 2 minutes

Data source (never bundled in the executable):
  1. ``riot_proxy_url`` (settings.json) -> a Proxy Backend (see proxy/worker.js). The app sends NO key.
  2. A local API key typed by the user (advanced, riot_api_config.json) -> only if no proxy URL is set.
  3. Neither -> ``build_client`` returns None and the Tracker shows a clear "not configured" state.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import time
import urllib.parse
from typing import Optional

logger = logging.getLogger("autologger.mobile.riot_api")
logger.setLevel(logging.INFO)

# Config file lives next to champion_builds.json, bans_tierlist.json, etc.
CONFIG_FILE = "riot_api_config.json"

_DEFAULT_CONFIG = {
    "api_key_enc": "",
    "platform": "euw1",
    "region": "europe",
}

SETTINGS_FILE = "settings.json"        # holds "riot_proxy_url" (same folder as riot_api_config.json)
# Official AetherClient proxy (Cloudflare Worker, holds the Riot key server-side). Used when settings.json has no
# "riot_proxy_url" key at all; an explicit "" means the user turned the proxy off (-> optional local API Key).
DEFAULT_PROXY_URL = "https://aetherclient-proxy.aetherclient-riot.workers.dev"
USER_AGENT = "AetherClient/1.0"

# Local obfuscation of the optional manual key at rest (NOT a secret: the seed is public). It keeps the key
# out of plain sight in %APPDATA% and stays compatible with config files written by older versions.
_KEY_SEED = b"AutoLogger by Gasson - Riot API Tracker"
_KEY_RE = re.compile(r"^RGAPI-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")

# Map platform → region for automatic routing
PLATFORM_TO_REGION = {
    "br1": "americas", "la1": "americas", "la2": "americas",
    "na1": "americas", "oc1": "americas",
    "eun1": "europe", "euw1": "europe", "tr1": "europe", "ru": "europe",
    "jp1": "asia", "kr": "asia",
    "ph2": "asia", "sg2": "asia", "th2": "asia", "tw2": "asia", "vn2": "asia",
}


# A puuid / summonerId / API key is a long run of [A-Za-z0-9_-]. Never let one reach autologger.log:
# the URLs of this API carry the puuid in their path.
_LONG_ID = re.compile(r"[A-Za-z0-9_-]{30,}")


def _safe_url(url: str) -> str:
    """URL for the log: no query string and every long identifier (puuid, summonerId...) masked."""
    return _LONG_ID.sub("<id>", str(url).split("?", 1)[0])


def load_config(data_dir: str) -> dict:
    """Read riot_api_config.json from the data directory."""
    path = os.path.join(data_dir, CONFIG_FILE)
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            # Merge with defaults for any missing keys
            merged = dict(_DEFAULT_CONFIG)
            merged.update(cfg)
            return merged
    except Exception as e:
        logger.warning("Could not read riot_api_config.json: %s", e)
    return dict(_DEFAULT_CONFIG)


def save_config(data_dir: str, config: dict) -> bool:
    """Write riot_api_config.json to the data directory."""
    path = os.path.join(data_dir, CONFIG_FILE)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        logger.info("Saved Riot API config to %s", path)
        return True
    except Exception as e:
        logger.exception("Could not save riot_api_config.json: %s", e)
        return False


# ---------------------------------------------------------------------------
# Key at rest + proxy URL + client factory
# ---------------------------------------------------------------------------
def _box_key() -> bytes:
    import securebox            # standard library only; reads tokens written by older versions too
    return securebox.obfuscation_key(_KEY_SEED)


def encrypt_key(plain: str) -> str:
    import securebox
    return securebox.seal_text(_box_key(), plain)


def decrypt_key(enc: str) -> str:
    try:
        import securebox
        return securebox.open_text(_box_key(), enc)
    except Exception:
        logger.warning("Could not decrypt api_key_enc")
        return ""


def is_valid_api_key(key: str) -> bool:
    return bool(_KEY_RE.match((key or "").strip()))


def normalize_proxy_url(url: str) -> str:
    """Clean https://host[/base] URL (no trailing slash, query, fragment or credentials); "" if not acceptable.
    Plain http is only accepted for localhost (``wrangler dev``)."""
    try:
        u = urllib.parse.urlparse((url or "").strip())
    except ValueError:
        return ""
    host = (u.hostname or "").lower()
    if not host or u.username or u.password or u.query or u.fragment:
        return ""
    if not (u.scheme == "https" or (u.scheme == "http" and host in _LOCAL_HOSTS)):
        return ""
    if u.scheme == "https" and host in _LOCAL_HOSTS:
        return ""
    try:
        u.port
    except ValueError:
        return ""
    return urllib.parse.urlunparse((u.scheme, u.netloc, u.path.rstrip("/"), "", "", ""))


def load_proxy_url(data_dir: str) -> str:
    """``riot_proxy_url`` from settings.json. Missing file / missing key -> the official default proxy;
    an explicit empty string (or an invalid URL) -> "" (no proxy)."""
    try:
        with open(os.path.join(data_dir, SETTINGS_FILE), "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return DEFAULT_PROXY_URL
    if not isinstance(data, dict) or "riot_proxy_url" not in data:
        return DEFAULT_PROXY_URL
    return normalize_proxy_url(str(data.get("riot_proxy_url") or ""))


def resolve_config(data_dir: str) -> dict:
    """{"mode": "proxy" | "key" | "none", "proxy_url", "api_key", "platform", "region"}. The proxy wins."""
    cfg = load_config(data_dir)
    proxy = load_proxy_url(data_dir)
    key = ""
    if not proxy:
        if cfg.get("api_key_enc"):
            key = decrypt_key(cfg["api_key_enc"])
        elif cfg.get("api_key"):
            key = str(cfg["api_key"]).strip()
    mode = "proxy" if proxy else ("key" if key else "none")
    return {"mode": mode, "proxy_url": proxy, "api_key": key,
            "platform": cfg.get("platform", "euw1"), "region": cfg.get("region", "europe")}


def build_client(data_dir: str) -> Optional["RiotAPIClient"]:
    """Client for the configured source, or None when there is neither a proxy URL nor a local key."""
    c = resolve_config(data_dir)
    if c["mode"] == "none":
        return None
    return RiotAPIClient(api_key=c["api_key"], platform=c["platform"], region=c["region"],
                         proxy_url=c["proxy_url"])


def store_api_key(data_dir: str, key: str) -> bool:
    """Save (or, with an empty key, remove) the optional local key. Atomic; the key is never logged."""
    cfg = load_config(data_dir)
    cfg.pop("api_key", None)
    cfg["api_key_enc"] = encrypt_key(key.strip()) if key and key.strip() else ""
    path = os.path.join(data_dir, CONFIG_FILE)
    try:
        os.makedirs(data_dir, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except Exception as e:
        logger.warning("Could not save riot_api_config.json (%s)", type(e).__name__)
        return False


class RiotAPIClient:
    """Async client for the Riot Games API with rate limiting and caching."""

    def __init__(self, api_key: str = "", platform: str = "euw1", region: str = "europe", proxy_url: str = ""):
        self.proxy_url = normalize_proxy_url(proxy_url)
        # With a proxy the app never holds or sends a key: the proxy adds it server-side.
        self.api_key = "" if self.proxy_url else (api_key or "")
        self.platform = platform
        self.region = region or PLATFORM_TO_REGION.get(platform, "europe")
        self.last_error = ""         # "" | "forbidden" | "rate_limited" | "unavailable" (for the Tracker status)
        self._cache: dict = {}      # cache_key → (data, expires_at_monotonic)
        self._cache_ttl = 300        # 5 minutes
        self._last_request = 0.0
        self._request_lock = asyncio.Lock()
        self._enabled = bool(self.proxy_url or self.api_key)

    @property
    def mode(self) -> str:
        return "proxy" if self.proxy_url else ("key" if self.api_key else "none")

    @property
    def platform_url(self) -> str:
        # Proxy routes are /<host-label>/<riot path>, e.g. https://proxy.example/euw1/lol/summoner/v4/...
        return f"{self.proxy_url}/{self.platform}" if self.proxy_url else f"https://{self.platform}.api.riotgames.com"

    @property
    def region_url(self) -> str:
        return f"{self.proxy_url}/{self.region}" if self.proxy_url else f"https://{self.region}.api.riotgames.com"

    def _headers(self) -> dict:
        if self.proxy_url:
            return {"User-Agent": USER_AGENT}
        return {"X-Riot-Token": self.api_key}

    def update_key(self, api_key: str):
        """Hot-swap the local API key (dev keys expire every 24 h). No effect while a proxy URL is in use."""
        if not self.proxy_url:
            self.api_key = api_key
            self._enabled = bool(api_key)
        self.clear_cache()

    async def _rate_limit(self):
        """Simple rate limiter — ~16 req/s to stay safely under the 20/s dev-key cap."""
        async with self._request_lock:
            now = time.monotonic()
            elapsed = now - self._last_request
            if elapsed < 0.065:
                await asyncio.sleep(0.065 - elapsed)
            self._last_request = time.monotonic()

    def _cache_get(self, key: str):
        entry = self._cache.get(key)
        if entry and entry[1] > time.monotonic():
            return entry[0]
        return None

    def _cache_set(self, key: str, data, ttl: int = None):
        self._cache[key] = (data, time.monotonic() + (ttl or self._cache_ttl))

    async def _get(self, url: str, cache_key: str = None, retries: int = 1):
        """HTTP GET with caching, rate limiting, and retry on 429."""
        if not self._enabled:
            return None

        if cache_key:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached

        await self._rate_limit()
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(url, headers=self._headers())
                if r.status_code == 200:
                    data = r.json()
                    self.last_error = ""
                    if cache_key:
                        self._cache_set(cache_key, data)
                    return data
                elif r.status_code == 429 and retries > 0:
                    retry_after = int(r.headers.get("Retry-After", "2"))
                    logger.warning("Riot API rate limited on %s; waiting %ds", _safe_url(url), retry_after)
                    await asyncio.sleep(retry_after)
                    return await self._get(url, cache_key, retries - 1)
                elif r.status_code in (401, 403):
                    self.last_error = "forbidden"
                    logger.error("Riot API %d on %s — %s", r.status_code, _safe_url(url),
                                 "proxy refused the route or its key is invalid" if self.proxy_url
                                 else "key may be expired or invalid")
                    return None
                elif r.status_code == 429:
                    self.last_error = "rate_limited"
                    logger.warning("Riot API rate limited on %s", _safe_url(url))
                    return None
                elif r.status_code == 404:
                    # Player not found, unranked, etc. — normal, cache the miss
                    if cache_key:
                        self._cache_set(cache_key, {}, ttl=120)
                    return {}
                else:
                    if r.status_code >= 500:
                        self.last_error = "unavailable"
                    logger.warning("Riot API GET %s → %d", _safe_url(url), r.status_code)
                    return None
        except Exception as e:
            self.last_error = "unavailable"
            # No traceback / exception text: httpx errors can repeat the URL (puuid) or headers (key)
            logger.warning("Riot API request failed (%s) on %s", type(e).__name__, _safe_url(url))
            return None

    # -----------------------------------------------------------------------
    # Account-v1  (regional routing)
    # -----------------------------------------------------------------------
    async def get_account_by_puuid(self, puuid: str) -> Optional[dict]:
        """Return {puuid, gameName, tagLine} or None."""
        url = f"{self.region_url}/riot/account/v1/accounts/by-puuid/{puuid}"
        return await self._get(url, f"account:{puuid}")

    async def get_account_by_riot_id(self, game_name: str, tag_line: str) -> Optional[dict]:
        url = f"{self.region_url}/riot/account/v1/accounts/by-riot-id/{game_name}/{tag_line}"
        return await self._get(url, f"account:{game_name}#{tag_line}")

    # -----------------------------------------------------------------------
    # Summoner-v4  (platform routing)
    # -----------------------------------------------------------------------
    async def get_summoner_by_puuid(self, puuid: str) -> Optional[dict]:
        """Return {id (encrypted summonerId), puuid, accountId, …}."""
        url = f"{self.platform_url}/lol/summoner/v4/summoners/by-puuid/{puuid}"
        return await self._get(url, f"summoner:{puuid}")

    # -----------------------------------------------------------------------
    # League-v4  (platform routing)
    # -----------------------------------------------------------------------
    async def get_ranked_entries(self, summoner_id: str) -> Optional[list]:
        """Return list of ranked queue entries for a summoner."""
        url = f"{self.platform_url}/lol/league/v4/entries/by-summoner/{summoner_id}"
        data = await self._get(url, f"ranked:{summoner_id}")
        # Riot returns a list; _get returns {} on 404 (unranked)
        if isinstance(data, dict) and not data:
            return []
        return data

    # -----------------------------------------------------------------------
    # Champion-Mastery-v4  (platform routing)
    # -----------------------------------------------------------------------
    async def get_champion_mastery(self, puuid: str, champion_id: int) -> Optional[dict]:
        """Single champion mastery entry."""
        url = (f"{self.platform_url}/lol/champion-mastery/v4/champion-masteries"
               f"/by-puuid/{puuid}/by-champion/{champion_id}")
        return await self._get(url, f"mastery:{puuid}:{champion_id}")

    async def get_top_masteries(self, puuid: str, count: int = 3) -> Optional[list]:
        url = (f"{self.platform_url}/lol/champion-mastery/v4/champion-masteries"
               f"/by-puuid/{puuid}/top?count={count}")
        data = await self._get(url, f"mastery_top:{puuid}:{count}")
        if isinstance(data, dict) and not data:
            return []
        return data

    # -----------------------------------------------------------------------
    # Match-v5  (regional routing)
    # -----------------------------------------------------------------------
    async def get_match_ids(self, puuid: str, count: int = 5, queue: int = None) -> Optional[list]:
        params = f"?start=0&count={count}"
        if queue:
            params += f"&queue={queue}"
        url = f"{self.region_url}/lol/match/v5/matches/by-puuid/{puuid}/ids{params}"
        data = await self._get(url, f"match_ids:{puuid}:{count}:{queue}")
        if isinstance(data, dict) and not data:
            return []
        return data

    async def get_match(self, match_id: str) -> Optional[dict]:
        url = f"{self.region_url}/lol/match/v5/matches/{match_id}"
        return await self._get(url, f"match:{match_id}")

    # -----------------------------------------------------------------------
    # Aggregate lookups
    # -----------------------------------------------------------------------
    async def fetch_player_card(self, puuid: str, summoner_id: str,
                                champion_id: int = 0) -> dict:
        """
        Fetch the stats card for one player:
          - Riot ID (gameName#tagLine)
          - Solo/Duo + Flex ranked data
          - Mastery on their current champion pick
          - Last 5 ranked match results (W/L + KDA)

        Returns a dict ready to send to the frontend.
        """
        card: dict = {
            "puuid": puuid,
            "summoner_id": summoner_id,
            "riot_id": None,
            "ranked": {},
            "mastery": None,
            "recent_matches": [],
            "fetched_at": time.time(),
        }

        # 1) Riot ID
        try:
            acct = await self.get_account_by_puuid(puuid)
            if acct and acct.get("gameName"):
                card["riot_id"] = {
                    "game_name": acct["gameName"],
                    "tag_line": acct.get("tagLine", ""),
                }
        except Exception as e:
            logger.warning("fetch_player_card: account lookup failed (%s)", type(e).__name__)

        # 2) If we don't have a summoner_id yet, look it up
        if not summoner_id and puuid:
            try:
                summoner = await self.get_summoner_by_puuid(puuid)
                if summoner and summoner.get("id"):
                    summoner_id = summoner["id"]
                    card["summoner_id"] = summoner_id
            except Exception:
                pass

        # 3) Ranked stats
        if summoner_id:
            try:
                entries = await self.get_ranked_entries(summoner_id)
                if entries:
                    for e in entries:
                        qt = e.get("queueType", "")
                        wins = e.get("wins", 0)
                        losses = e.get("losses", 0)
                        total = wins + losses
                        entry = {
                            "tier": e.get("tier", "UNRANKED"),
                            "rank": e.get("rank", ""),
                            "lp": e.get("leaguePoints", 0),
                            "wins": wins,
                            "losses": losses,
                            "winrate": round(wins / max(total, 1) * 100),
                            "games": total,
                        }
                        if qt == "RANKED_SOLO_5x5":
                            card["ranked"]["solo"] = entry
                        elif qt == "RANKED_FLEX_SR":
                            card["ranked"]["flex"] = entry
            except Exception as e:
                logger.warning("fetch_player_card: ranked lookup failed (%s)", type(e).__name__)

        # 4) Champion mastery on the current pick
        if champion_id and puuid:
            try:
                m = await self.get_champion_mastery(puuid, champion_id)
                if m and m.get("championLevel"):
                    card["mastery"] = {
                        "champion_id": champion_id,
                        "level": m.get("championLevel", 0),
                        "points": m.get("championPoints", 0),
                    }
            except Exception as e:
                logger.warning("fetch_player_card: mastery lookup failed (%s)", type(e).__name__)

        # 5) Last 5 matches
        if puuid:
            try:
                # Try ranked solo first, fall back to any queue
                match_ids = await self.get_match_ids(puuid, count=5, queue=420)
                if not match_ids:
                    match_ids = await self.get_match_ids(puuid, count=5)
                if match_ids:
                    for mid in match_ids[:5]:
                        mdata = await self.get_match(mid)
                        if not mdata or not mdata.get("info"):
                            continue
                        for p in mdata["info"].get("participants", []):
                            if p.get("puuid") == puuid:
                                card["recent_matches"].append({
                                    "champion_id": p.get("championId", 0),
                                    "win": p.get("win", False),
                                    "kills": p.get("kills", 0),
                                    "deaths": p.get("deaths", 0),
                                    "assists": p.get("assists", 0),
                                })
                                break
            except Exception as e:
                logger.warning("fetch_player_card: match history failed (%s)", type(e).__name__)

        return card

    async def fetch_all_players(self, players: list[dict],
                                on_player_ready=None) -> dict[str, dict]:
        """
        Fetch stats for multiple players in parallel (bounded concurrency).

        ``players`` is a list of {puuid, summoner_id, champion_id}.
        ``on_player_ready`` is an optional async callback(puuid, card) called as
        each player's data arrives — allows the server to push incremental updates.

        Returns {puuid: card} for every player that had a valid puuid.
        """
        results: dict = {}
        sem = asyncio.Semaphore(3)  # max 3 concurrent API chains

        async def _fetch_one(p: dict):
            puuid = p.get("puuid") or ""
            if not puuid:
                return
            async with sem:
                card = await self.fetch_player_card(
                    puuid=puuid,
                    summoner_id=p.get("summoner_id") or "",
                    champion_id=int(p.get("champion_id") or 0),
                )
                results[puuid] = card
                if on_player_ready:
                    try:
                        await on_player_ready(puuid, card)
                    except Exception:
                        logger.exception("on_player_ready callback failed")

        tasks = [asyncio.create_task(_fetch_one(p)) for p in players]
        await asyncio.gather(*tasks, return_exceptions=True)
        return results

    def clear_cache(self):
        """Drop all cached entries (call on new champ select or key change)."""
        self._cache.clear()
        logger.info("Riot API cache cleared")
