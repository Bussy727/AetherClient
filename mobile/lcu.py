"""
League Client (LCU) connection.

Real path (``RealLCU``):
    1. Find the "lockfile" the League Client writes next to its install.
    2. Parse it to get the local port + auth password.
    3. Open the WebSocket on https://127.0.0.1:<port> with Basic auth "riot:<password>".
    4. Subscribe to the few events we care about, map them into the shape the mobile app expects.

Mock path (``MockLCU``):
    Cycles idle → in-queue → match-found → champ-select → in-game → idle on a timer so the
    mobile UI can be tested end-to-end before a real League install is reachable from here.

Scope: this module only READS the client state and imports builds / rune pages / item sets /
summoner spells. It never accepts, declines, queues, picks or bans on the user's behalf.

The outside world only sees ``LCUManager``, which picks real or mock automatically and emits
"snapshot" / "patch" / "event" payloads through an async callback.
"""

import asyncio
import json
import logging
import os
import re
import ssl
import sys
import threading
import time
import urllib.request
from typing import Awaitable, Callable, Optional

logger = logging.getLogger("autologger.mobile.lcu")
# Force INFO level on this logger so we always get the LCU trace lines in autologger.log, even if
# some other library reconfigured root to a stricter level.
logger.setLevel(logging.INFO)

# One-stop shop of what the mobile app sees.
EMPTY_STATE: dict = {
    "client": "disconnected",
    "account": None,
    "phase": "no-client",
    "queue": None,
    "match": None,
    "champSelect": None,
}

Callback = Callable[[dict], Awaitable[None]]


class LCUManager:
    def __init__(self, emit: Callback, mock: bool = False):
        self.emit = emit
        self.state: dict = dict(EMPTY_STATE)
        self._impl: Optional[_LCUBase] = None
        self._task: Optional[asyncio.Task] = None
        self._force_mock = mock

    async def start(self) -> None:
        if self._task:
            return
        # If the user explicitly asked for demo mode (mock=True), cycle through the demo states
        # forever. Otherwise always use RealLCU — it is responsible for waiting for the League
        # Client to show up, and for emitting a "no-client" state while there's nothing there.
        # The old "fall back to mock whenever we can't find the lockfile right now" logic was a
        # bug: a user who opened the companion before League was running saw the demo cycle and
        # could not act on any button because the state kept changing.
        if self._force_mock:
            self._impl = MockLCU(self._on_state)
            logger.info("Starting LCU manager (demo mode)")
        else:
            self._impl = RealLCU(self._on_state)
            logger.info("Starting LCU manager (real)")
        self._task = asyncio.create_task(self._impl.run())

    async def stop(self) -> None:
        if self._impl:
            await self._impl.stop()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        self._impl = None

    async def set_mock(self, mock: bool) -> None:
        """Switch between demo cycle and real League Client at runtime (used by Settings)."""
        if self._force_mock == mock and self._task:
            return
        self._force_mock = mock
        await self.stop()
        self.state = dict(EMPTY_STATE)
        await self.start()

    async def dispatch(self, action: str, payload: Optional[dict] = None) -> None:
        if self._impl:
            await self._impl.dispatch(action, payload or {})

    async def _on_state(self, patch: dict, event_text: Optional[str] = None) -> None:
        self.state.update(patch)
        await self.emit({"type": "patch", "state": patch})
        if event_text:
            await self.emit({"type": "event", "at": int(time.time()), "text": event_text})


class _LCUBase:
    def __init__(self, on_state: Callable[..., Awaitable[None]]):
        self._on_state = on_state
        self._stopped = False

    async def run(self) -> None:
        raise NotImplementedError

    async def stop(self) -> None:
        self._stopped = True

    async def dispatch(self, action: str, payload: dict) -> None:
        pass


# ---------------------------------------------------------------------------
# Mock LCU: cycles through states so the mobile UI can be tested end-to-end.
# ---------------------------------------------------------------------------
class MockLCU(_LCUBase):
    CYCLE = [
        ("idle",         6, "Cliente conectado. Fuera de cola."),
        ("in-queue",     8, "Cola iniciada para Soloranked."),
        ("match-found",  10, "¡Partida encontrada!"),
        ("champ-select", 12, "Entras a selección."),
        ("in-game",      6, "Partida iniciada."),
    ]

    def __init__(self, on_state):
        super().__init__(on_state)

    async def run(self) -> None:
        # Initial snapshot: client connected, no cola yet
        await self._on_state(
            {"client": "connected", "account": {"name": "Mock Summoner"}, "phase": "idle",
             "queue": None, "match": None, "champSelect": None},
            "Mock LCU conectado.",
        )
        while not self._stopped:
            for phase, duration, msg in self.CYCLE:
                if self._stopped:
                    return
                patch: dict = {"phase": phase}
                if phase == "in-queue":
                    patch["queue"] = {"started_at": time.time()}
                    patch["match"] = None
                elif phase == "match-found":
                    patch["match"] = {"deadline": time.time() + 12}
                    patch["queue"] = None
                elif phase == "champ-select":
                    patch["champSelect"] = {
                        "action_deadline": time.time() + 28,
                        "slots": [
                            {"role": "top", "summoner": "Teemo4Ever", "champion": "Darius", "action": "pick", "in_progress": False},
                            {"role": "jg",  "summoner": "GrassOnly",  "champion": "Vi",     "action": "pick", "in_progress": False},
                            {"role": "mid", "summoner": "Tú", "is_me": True, "champion": "Ahri", "action": "pick", "in_progress": True},
                            {"role": "adc", "summoner": "Nami4Me",    "champion": "Jinx",   "action": "pick", "in_progress": False},
                            {"role": "sup", "summoner": "Thresh4U",   "champion": "—",      "action": "pick", "in_progress": False},
                        ],
                    }
                    patch["match"] = None
                elif phase == "in-game":
                    patch["champSelect"] = None
                else:  # idle
                    patch["queue"] = None
                    patch["match"] = None
                    patch["champSelect"] = None
                await self._on_state(patch, msg)
                # Sleep in small chunks so stop() is responsive
                for _ in range(duration * 2):
                    if self._stopped:
                        return
                    await asyncio.sleep(0.5)

    async def dispatch(self, action: str, payload: dict) -> None:
        # The demo cycle is read-only: there is nothing to dispatch.
        logger.info("[mock] dispatch ignored: %s", action)


# ---------------------------------------------------------------------------
# Real LCU: talks to the actual League Client.
# This v1 handles the common events; champ-select and ban/pick are in a next iteration.
# ---------------------------------------------------------------------------
class RealLCU(_LCUBase):
    def __init__(self, on_state):
        super().__init__(on_state)
        self._lock = None
        self._ws = None

    async def run(self) -> None:
        # Outer loop: watch for the lockfile forever, so the companion survives League being
        # closed and opened again later. While there's no League, the mobile app sees a stable
        # "SIN LEAGUE" screen — no demo cycling, no accidental actions.
        try:
            import httpx
        except ImportError:
            await self._on_state({"client": "disconnected", "phase": "no-client"},
                                 "httpx no está instalado en el PC.")
            return

        announced_no_client = False
        last_lockfile = None
        logger.info("LCU watcher loop started; polling for lockfile")
        try:
            while not self._stopped:
                lock_path = _find_lockfile()
                if not lock_path:
                    self._lock = None
                    if not announced_no_client:
                        logger.info("LCU: no lockfile found; waiting for League Client")
                        await self._on_state(
                            {"client": "disconnected", "phase": "no-client",
                             "account": None, "queue": None, "match": None, "champSelect": None},
                            "No se detectó League Client. Abre League cuando quieras.",
                        )
                        announced_no_client = True
                    # Check again every 3 s — cheap, and the user doesn't see anything flicker.
                    for _ in range(6):
                        if self._stopped:
                            return
                        await asyncio.sleep(0.5)
                    continue

                # Found a lockfile — read it. If it moved (League restarted), announce reconnection.
                logger.info("LCU: lockfile found at %s", lock_path)
                try:
                    lock = _read_lockfile()
                except Exception as e:
                    # The lockfile is created before being fully written; a short retry is normal.
                    logger.warning("LCU: cannot read lockfile (will retry): %s", e)
                    await asyncio.sleep(2)
                    continue
                self._lock = lock
                announced_no_client = False
                new_connection = last_lockfile != (lock_path, lock["port"])
                last_lockfile = (lock_path, lock["port"])
                if new_connection:
                    logger.info("LCU: new League Client detected on port %s", lock["port"])
                    await self._on_state({"client": "connecting", "phase": "no-client"},
                                         "Detectando League Client…")

                try:
                    await self._talk_to_client(httpx, lock)
                except Exception:
                    logger.exception("LCU session crashed; reconnecting shortly")
                # If _talk_to_client returned, League is likely gone. Loop around and wait again.
                self._lock = None
                if not self._stopped:
                    logger.info("LCU: client session ended; back to waiting")
                    await self._on_state(
                        {"client": "disconnected", "phase": "no-client",
                         "account": None, "queue": None, "match": None, "champSelect": None},
                        "League Client cerrado.",
                    )
                    announced_no_client = True
        except asyncio.CancelledError:
            raise
        except Exception:
            # Protect the task from silently dying: log and keep the companion alive in no-client
            # state. Otherwise a single bug here means the server is "running" but the loop is dead.
            logger.exception("LCU watcher loop crashed")
            await self._on_state({"client": "disconnected", "phase": "no-client"},
                                 "Error interno del detector de League; reinicia la app móvil del PC.")

    async def _talk_to_client(self, httpx, lock) -> None:
        """One session against a running League Client. Returns when the client goes away."""
        base = f"https://127.0.0.1:{lock['port']}"
        auth = ("riot", lock["password"])
        try:
            async with httpx.AsyncClient(verify=False, auth=auth, base_url=base, timeout=5) as client:
                # Wait until the client is responsive; its HTTP port exists before the UI is ready.
                for _ in range(20):
                    if self._stopped:
                        return
                    try:
                        me = await client.get("/lol-summoner/v1/current-summoner")
                        if me.status_code == 200:
                            data = me.json()
                            await self._on_state(
                                {"client": "connected",
                                 "account": {"name": data.get("displayName") or data.get("gameName") or "League"},
                                 "phase": "idle"},
                                f"Conectado a League como {data.get('displayName') or data.get('gameName') or 'League'}",
                            )
                            break
                    except Exception:
                        pass
                    await asyncio.sleep(1)
                else:
                    return  # never became reachable; give up on this lockfile

                consecutive_errors = 0
                rune_pages_cache = {"when": 0.0, "data": None}
                while not self._stopped:
                    try:
                        phase = await client.get("/lol-gameflow/v1/gameflow-phase")
                        if phase.status_code != 200:
                            raise RuntimeError(f"phase {phase.status_code}")
                        phase_name = (phase.text or "").strip().strip('"')
                        patch = {"phase": _map_phase(phase_name)}
                        if phase_name == "ReadyCheck":
                            rc = await client.get("/lol-matchmaking/v1/ready-check")
                            if rc.status_code == 200:
                                data = rc.json()
                                patch["match"] = {"deadline": time.time() + data.get("timer", 12)}
                            patch["champSelect"] = None
                        elif phase_name == "Matchmaking":
                            patch["queue"] = {"started_at": time.time() - 1}
                            patch["champSelect"] = None
                        elif phase_name == "ChampSelect":
                            cs = await self._fetch_champ_select(client)
                            if cs is not None:
                                # Our runes depend on which champ we have hovered/locked (because
                                # the recommended pages are per-champion). Cache by champion so we
                                # don't hit LCU 1-2x/second — only re-read when the champ changes
                                # or 20 s pass.
                                my_champ = 0
                                for s in cs.get("slots", []):
                                    if s.get("is_me"):
                                        my_champ = int(s.get("champion_id") or 0)
                                        break
                                cache_key = my_champ
                                if (rune_pages_cache.get("key") != cache_key
                                        or time.time() - rune_pages_cache["when"] > 20
                                        or rune_pages_cache["data"] is None):
                                    pages = await self._fetch_rune_pages(client, my_champ)
                                    rune_pages_cache = {"when": time.time(), "data": pages, "key": cache_key}
                                cs["rune_pages"] = rune_pages_cache["data"] or []
                                patch["champSelect"] = cs
                            patch["match"] = None
                            patch["queue"] = None
                        else:
                            # Clear stale sub-state so the phone doesn't keep an old timer
                            patch["match"] = None
                            patch["champSelect"] = None
                            if phase_name != "Matchmaking":
                                patch["queue"] = None
                        await self._on_state(patch, None)
                        consecutive_errors = 0
                    except Exception as e:
                        consecutive_errors += 1
                        if consecutive_errors >= 4:
                            logger.warning("LCU unreachable 4 times in a row (%s); assuming client closed", e)
                            return
                    for _ in range(2):
                        if self._stopped:
                            return
                        await asyncio.sleep(0.5)
        except Exception as e:
            logger.exception("LCU session failed: %s", e)

    async def _fetch_champ_select(self, client) -> Optional[dict]:
        """Read the champ-select session and transform it into the shape the mobile app expects."""
        try:
            r = await client.get("/lol-champ-select/v1/session")
            if r.status_code != 200:
                logger.info("champ_select session HTTP %s", r.status_code)
                return None
            data = r.json()
        except Exception as e:
            logger.warning("champ_select fetch: %s", e)
            return None
        my_cell = data.get("localPlayerCellId")
        my_team = data.get("myTeam") or []
        their_team = data.get("theirTeam") or []
        actions_groups = data.get("actions") or []
        actions_flat = [a for group in actions_groups for a in group]
        timer = data.get("timer") or {}
        time_left_ms = timer.get("adjustedTimeLeftInPhase", 0) or 0
        time_left = max(time_left_ms / 1000.0, 0.0)
        tphase = (timer.get("phase") or "").upper()  # PLANNING | BAN_PICK | FINALIZATION
        # Very loud trace once every ~20 ticks so we can see what Riot is actually giving us.
        if not hasattr(self, "_cs_log_tick"):
            self._cs_log_tick = 0
        self._cs_log_tick += 1
        if self._cs_log_tick % 20 == 1:
            logger.info("champ_select: phase=%s time_left=%.1fs my_cell=%s myTeam=%s actions_groups=%s "
                        "in_progress=%s",
                        tphase, time_left, my_cell, len(my_team), len(actions_groups),
                        [{"id": a.get("id"), "type": a.get("type"), "actor": a.get("actorCellId"),
                          "champ": a.get("championId"), "completed": a.get("completed")}
                         for a in actions_flat if a.get("isInProgress")])

        def role_short(role: str) -> str:
            r = (role or "").upper()
            return {"TOP": "TOP", "JUNGLE": "JG", "MIDDLE": "MID",
                    "BOTTOM": "ADC", "UTILITY": "SUP"}.get(r, "—")

        # --- Summoner name lookup via LCU (local, no rate limits) ----------------
        # Collect all summoner IDs from both teams so we can batch-resolve display
        # names and PUUIDs from the League Client itself — avoids burning Riot API
        # calls on something the client already knows.
        all_members = my_team + their_team
        summoner_names: dict = {}   # summonerId → display name
        summoner_puuids: dict = {}  # summonerId → puuid
        raw_sids = [m.get("summonerId") for m in all_members
                    if m.get("summonerId") and int(m.get("summonerId", 0)) > 0]
        if raw_sids:
            try:
                ids_param = ",".join(str(s) for s in raw_sids)
                sr = await client.get(f"/lol-summoner/v2/summoners?ids=[{ids_param}]")
                if sr.status_code == 200:
                    for s in sr.json():
                        sid = s.get("summonerId")
                        name = s.get("gameName") or s.get("displayName") or ""
                        tag = s.get("tagLine") or ""
                        summoner_names[sid] = f"{name}#{tag}" if tag else name
                        if s.get("puuid"):
                            summoner_puuids[sid] = s["puuid"]
                else:
                    # Fallback: try v1 single-lookup for each (slower but broader compat)
                    for sid in raw_sids[:10]:
                        try:
                            sr2 = await client.get(f"/lol-summoner/v1/summoners/{sid}")
                            if sr2.status_code == 200:
                                s2 = sr2.json()
                                name2 = s2.get("gameName") or s2.get("displayName") or ""
                                tag2 = s2.get("tagLine") or ""
                                summoner_names[sid] = f"{name2}#{tag2}" if tag2 else name2
                                if s2.get("puuid"):
                                    summoner_puuids[sid] = s2["puuid"]
                        except Exception:
                            pass
            except Exception as e:
                logger.warning("summoner batch lookup: %s", e)

        slots = []
        for member in all_members:
            cell_id = member.get("cellId")
            is_me = (cell_id == my_cell)
            is_ally = member in my_team
            picks = [a for a in actions_flat if a.get("actorCellId") == cell_id and a.get("type") == "pick"]
            bans = [a for a in actions_flat if a.get("actorCellId") == cell_id and a.get("type") == "ban"]
            current = next((a for a in actions_flat if a.get("actorCellId") == cell_id and a.get("isInProgress")), None)
            champ_id = member.get("championId") or member.get("championPickIntent") or 0
            # What this player is banning: either an in-progress ban (hover) or a completed ban
            ban_hover = 0
            ban_locked = 0
            for a in bans:
                cid = a.get("championId") or 0
                if not cid:
                    continue
                if a.get("completed"):
                    ban_locked = cid
                elif a.get("isInProgress"):
                    ban_hover = cid
            action_kind = None
            if current:
                action_kind = current.get("type")
            elif any(p.get("completed") for p in picks):
                action_kind = "pick"

            # Resolve summoner identity
            sid = member.get("summonerId") or 0
            puuid = member.get("puuid") or summoner_puuids.get(sid, "")
            display_name = summoner_names.get(sid, "")
            if is_me:
                label = "Tú"
            elif display_name:
                label = display_name
            elif is_ally:
                label = "Aliado"
            else:
                label = "Enemigo"

            slots.append({
                "cell_id": cell_id,
                "role": role_short(member.get("assignedPosition") or ""),
                "summoner": label,
                "summoner_id": str(sid) if sid else "",
                "puuid": puuid,
                "is_me": is_me,
                "is_ally": is_ally,
                "champion_id": champ_id,
                "ban_hover_id": ban_hover,
                "ban_locked_id": ban_locked,
                "action": action_kind,
                "in_progress": bool(current),
            })

        bans = data.get("bans") or {}

        # Figure out my assigned role so we can offer ban suggestions by lane
        my_role = ""
        my_champ_hover = 0
        for m in my_team:
            if m.get("cellId") == my_cell:
                my_role = (m.get("assignedPosition") or "").upper()
                my_champ_hover = int(m.get("championId") or m.get("championPickIntent") or 0)
                break

        data_dir = getattr(self, "_data_dir", ".")
        suggested_bans = _bans_for_lane(my_role, data_dir)
        # Fallback if Riot hasn't given us a role yet (blind pick, Practice Tool, early phase): use
        # a mix of the most contested picks across lanes so the client always has something to show.
        if not suggested_bans:
            tl = _load_bans_tierlist(data_dir).get("lanes") or {}
            # Take the top 2 of each lane → 10 champs
            seen = set()
            fallback = []
            for lane in ("MIDDLE", "TOP", "JUNGLE", "BOTTOM", "UTILITY"):
                for cid in (tl.get(lane) or [])[:2]:
                    if cid not in seen:
                        seen.add(cid); fallback.append(cid)
            suggested_bans = fallback
        # Also hand the full lane map to the client — lets the phone/desktop pick a different lane
        # on demand (e.g., "ver top 10 de MID" aunque yo juegue SUP).
        tierlist_all = (_load_bans_tierlist(data_dir).get("lanes") or {})

        champ_builds = _build_info_for_champion(my_champ_hover, data_dir)

        # Locked bans from Riot's bans payload (what was already committed)
        my_locked = list(bans.get("myTeamBans") or [])
        their_locked = list(bans.get("theirTeamBans") or [])
        # Live hovers: a ban action that's in progress carries the championId the player is hovering
        my_team_cells = {m.get("cellId") for m in my_team}
        their_team_cells = {m.get("cellId") for m in their_team}
        my_hover_bans = []
        their_hover_bans = []
        for a in actions_flat:
            if a.get("type") != "ban" or a.get("completed"):
                continue
            cid = a.get("championId") or 0
            if cid <= 0:
                continue
            actor = a.get("actorCellId")
            if actor in my_team_cells and cid not in my_locked:
                my_hover_bans.append(cid)
            elif actor in their_team_cells and cid not in their_locked:
                their_hover_bans.append(cid)

        return {
            "action_deadline": time.time() + time_left,
            "timer_phase": tphase,
            "slots": slots,
            "my_role": my_role,
            "my_champ_id": my_champ_hover,
            "my_champ_builds": champ_builds,
            "my_team_bans": my_locked,
            "their_team_bans": their_locked,
            "my_team_hover_bans": my_hover_bans,
            "their_team_hover_bans": their_hover_bans,
            "suggested_bans": suggested_bans,
            "tierlist_by_lane": tierlist_all,
        }

    async def _fetch_rune_pages(self, client, current_champ_id: int = 0) -> list:
        """List of rune pages the user can apply right now. Mix of:
          - Pages the user saved (current=True on whichever is active)
          - Riot's recommended pages for the champion the user picked (if any)
        Each entry is {id, name, current, source ('mine' or 'recommended'), champ_id?}."""
        pages: list = []

        # --- Bussy Scripts rune templates (local JSON file, user-editable) ---
        #
        # Since Riot made the in-client "recommended" pages hard to get from the LCU, we offer the
        # same idea from a file the user curates: rune_templates.json next to AutoLogger. Each
        # template declares which champions it applies to, and we feed matching ones to the phone
        # as pages the user can tap to apply.
        for tpl in _load_rune_templates(getattr(self, "_data_dir", ".")):
            try:
                ok = (not current_champ_id
                      or current_champ_id in [int(c) for c in (tpl.get("champion_ids") or [])])
                if not ok:
                    continue
                pages.append({
                    "id": 0,
                    "name": tpl.get("name") or "Plantilla",
                    "current": False,
                    "source": "template",
                    "champ_id": current_champ_id,
                    "primary_style_id": tpl.get("primary_style_id"),
                    "sub_style_id": tpl.get("sub_style_id"),
                    "selected_perk_ids": tpl.get("selected_perk_ids") or [],
                })
            except Exception as e:
                logger.warning("skipping bad rune template %s: %s", tpl.get("name"), e)

        # --- User-saved pages ---
        try:
            r = await client.get("/lol-perks/v1/pages")
            if r.status_code == 200:
                raw = r.json()
                logger.info("Runes: LCU returned %s pages (champ_id=%s)", len(raw), current_champ_id)
                for p in raw:
                    # We used to require isEditable=True, but some League builds set that False on
                    # perfectly valid user pages. Keep anything that has the perk payload fields.
                    if not p.get("primaryStyleId"):
                        continue
                    pages.append({
                        "id": p.get("id"),
                        "name": p.get("name") or "Página sin nombre",
                        "current": bool(p.get("current")),
                        "source": "mine",
                    })
            else:
                logger.info("Runes: /lol-perks/v1/pages returned %s", r.status_code)
        except Exception as e:
            logger.warning("user rune pages fetch: %s", e)

        # --- Riot-recommended pages for the current champion ---
        # Try a long list of endpoint shapes because Riot has moved this a lot between patches.
        # In 2024/2025 builds, the surviving candidates use the lol-champ-select path, a v2 of
        # lol-perks, or a per-position+map+mode compound endpoint. If all of them 404, the client
        # is on a very recent build where the recommendation UI is populated from Riot's remote
        # data service (not the LCU), and there's nothing we can pull locally.
        if current_champ_id:
            candidates = [
                # Newer v2 endpoints
                f"/lol-perks/v2/recommended-pages-by-champion/{current_champ_id}",
                f"/lol-perks/v2/perks/recommended-pages/{current_champ_id}",
                f"/lol-perks/v2/recommended-pages/{current_champ_id}",
                # Champ-select-scoped paths added in 2023+
                "/lol-champ-select/v1/perk-page-recommendations",
                f"/lol-champ-select/v1/perk-page-recommendations/by-champion/{current_champ_id}",
                # Build-intel and misc.
                f"/lol-build-intel/v1/recommended-pages/{current_champ_id}",
                f"/lol-perks/v1/perks/recommended-perks-for-champion/{current_champ_id}",
                f"/lol-perks/v1/perks/recommend-perks-by-champion/{current_champ_id}",
                # Older URLs kept as a safety net
                "/lol-perks/v1/recommended-pages",
                f"/lol-perks/v1/perks/recommended-pages-by-champion/{current_champ_id}",
                f"/lol-perks/v1/recommended-pages/champion/{current_champ_id}",
                f"/lol-perks/v1/perks/recommended-pages/{current_champ_id}",
                f"/lol-perks/v1/champions/{current_champ_id}/recommended-pages",
            ]
            for url in candidates:
                try:
                    r = await client.get(url)
                    logger.info("Runes recommended probe %s -> %s", url, r.status_code)
                    if r.status_code != 200:
                        continue
                    data = r.json()
                    if not isinstance(data, list):
                        continue
                    added = 0
                    for p in data:
                        rec_champ = (p.get("champion") or p.get("championId")
                                     or p.get("championKey") or 0)
                        if rec_champ and int(rec_champ) != int(current_champ_id):
                            continue
                        name = p.get("name") or p.get("title") or "Recomendada"
                        pos = p.get("position") or p.get("role") or ""
                        label = name + (f" · {pos}" if pos else "")
                        pages.append({
                            "id": p.get("id") or p.get("pageId") or 0,
                            "name": label,
                            "current": False,
                            "source": "recommended",
                            "champ_id": current_champ_id,
                            "primary_style_id": p.get("primaryStyleId"),
                            "sub_style_id": p.get("subStyleId"),
                            "selected_perk_ids": p.get("selectedPerkIds") or p.get("perkIds") or [],
                        })
                        added += 1
                    if added:
                        logger.info("Runes: got %s recommended pages from %s", added, url)
                        break
                except Exception as e:
                    logger.warning("recommended rune pages fetch (%s): %s", url, e)

        logger.info("Runes: returning %s pages total (mine=%s, recommended=%s, template=%s)",
                    len(pages),
                    sum(1 for p in pages if p["source"] == "mine"),
                    sum(1 for p in pages if p["source"] == "recommended"),
                    sum(1 for p in pages if p["source"] == "template"))
        return pages

    async def _current_champ_for_me(self, data: dict) -> int:
        """Returns the champion ID the user currently has hovered or locked, if any."""
        me = (data.get("localPlayerCellId"),)
        for m in (data.get("myTeam") or []):
            if m.get("cellId") == me[0]:
                return int(m.get("championId") or m.get("championPickIntent") or 0)
        return 0

    async def dispatch(self, action: str, payload: dict) -> None:
        # One LOUD line per dispatch so you can see in autologger.log exactly what arrived from the
        # phone and whether the server even picked it up.
        logger.info("=== LCU dispatch received: action=%r payload_keys=%s ===", action, sorted(payload.keys()))
        if not self._lock:
            logger.info("LCU dispatch ignored (no lockfile): %s", action)
            await self._on_state({}, "No hay un cliente de League al que enviar la orden.")
            return
        try:
            import httpx
        except ImportError:
            return

        async def expect_ok(resp, nice_action: str) -> bool:
            """Log and return True if the LCU accepted the call, False otherwise. Non-2xx responses
            carry a JSON body like {"httpStatus": 404, "message": "..."}; we forward it to the phone."""
            if 200 <= resp.status_code < 300:
                logger.info("LCU %s %s -> %s OK", nice_action, resp.request.url, resp.status_code)
                return True
            body = None
            try:
                body = resp.json()
            except Exception:
                body = {"message": resp.text[:200]}
            msg = body.get("message") if isinstance(body, dict) else None
            logger.warning("LCU %s %s -> %s (%s)", nice_action, resp.request.url, resp.status_code, body)
            await self._on_state({}, f"No se pudo {nice_action}: {msg or resp.status_code}")
            return False

        async def _cleanup_bussy_pages(client) -> int:
            """Delete all editable rune pages whose name starts with 'Bussy'. Returns count deleted."""
            deleted = 0
            try:
                existing = await client.get("/lol-perks/v1/pages")
                if existing.status_code == 200:
                    for ex in existing.json():
                        ename = str(ex.get("name") or "")
                        if ex.get("isEditable") and (ename.startswith("Bussy ") or ename.startswith("Bussy·") or ename.startswith("Bussy ·")):
                            await client.delete(f"/lol-perks/v1/pages/{ex['id']}")
                            deleted += 1
                            logger.info("Deleted old Bussy rune page: %s (id=%s)", ename, ex.get("id"))
            except Exception:
                logger.exception("Error cleaning old Bussy rune pages")
            return deleted

        async def _create_bussy_rune_page(client, name: str, primary: int, sub: int, perks: list) -> bool:
            """Create a rune page with validation and auto-fix.  Returns True on success."""
            if not primary or not sub or not perks:
                logger.warning("_create_bussy_rune_page: missing data primary=%s sub=%s perks=%s", primary, sub, perks)
                return False

            perk_ints = [int(p) for p in perks]
            logger.info("_create_bussy_rune_page called: primary=%s sub=%s perks=%s", primary, sub, perk_ints)

            # --- Fetch rune tree structure from LCU ---
            # Build a map: perk_id -> (style_id, slot_index) so we can validate
            # that we have exactly 1 keystone + 3 minor primary + 2 secondary + 3 shards
            perk_to_slot: dict[int, tuple[int, int]] = {}  # perk_id -> (style_id, slot_idx)
            stat_shard_ids = {5001, 5002, 5003, 5005, 5007, 5008, 5010, 5011, 5013}
            try:
                styles_resp = await client.get("/lol-perks/v1/styles")
                if styles_resp.status_code == 200:
                    for style in styles_resp.json():
                        style_id = style.get("id", 0)
                        for slot_idx, slot in enumerate(style.get("slots", [])):
                            for pid in slot.get("perks", []):
                                perk_to_slot[int(pid)] = (style_id, slot_idx)
                    logger.info("Loaded rune tree structure: %d perks mapped across %d styles",
                                len(perk_to_slot), len(styles_resp.json()))
                else:
                    logger.warning("Could not fetch /lol-perks/v1/styles (%s)", styles_resp.status_code)
            except Exception:
                logger.exception("Error fetching rune tree structure")

            # --- Structural validation & auto-fix ---
            if perk_to_slot:
                # Separate stat shards from regular perks
                input_shards = [p for p in perk_ints if p in stat_shard_ids]
                input_regular = [p for p in perk_ints if p not in stat_shard_ids]

                # Group regular perks by (style_id, slot_idx), keeping order
                from collections import OrderedDict
                slot_groups: dict[tuple[int, int], list[int]] = OrderedDict()
                for pid in input_regular:
                    key = perk_to_slot.get(pid)
                    if key:
                        slot_groups.setdefault(key, []).append(pid)
                    else:
                        logger.warning("Perk %d not found in any tree/slot — skipping", pid)

                # Check if we have duplicates in the same slot (the scraper bug)
                has_duplicates = any(len(v) > 1 for v in slot_groups.values())
                if has_duplicates:
                    logger.warning("DETECTED multiple perks in same row — scraper extracted ALL options instead of selected. Fixing...")
                    for key, pids in slot_groups.items():
                        if len(pids) > 1:
                            logger.warning("  Tree %d slot %d: %s — keeping first: %d", key[0], key[1], pids, pids[0])

                # Pick 1 per slot: primary tree gets keystone (slot 0) + 3 minor rows
                primary_picks = []
                for slot_idx in range(4):  # slot 0=keystone, 1-3=minor rows
                    key = (primary, slot_idx)
                    candidates = slot_groups.get(key, [])
                    if candidates:
                        primary_picks.append(candidates[0])
                    else:
                        logger.warning("No perk found for primary tree %d slot %d", primary, slot_idx)

                # Secondary tree: 2 picks from different minor rows (slots 1-3, NOT keystone)
                secondary_picks = []
                for slot_idx in range(1, 4):  # minor rows only
                    key = (sub, slot_idx)
                    candidates = slot_groups.get(key, [])
                    if candidates:
                        secondary_picks.append(candidates[0])
                    if len(secondary_picks) >= 2:
                        break

                # Stat shards: exactamente 1 legal por fila (Offense / Flex / Defense)
                shard_picks = _normalize_shards(input_shards[:3])

                fixed_perks = primary_picks + secondary_picks + shard_picks

                if fixed_perks != perk_ints:
                    logger.info("RUNE AUTO-FIX applied:")
                    logger.info("  Original:  %s (%d perks)", perk_ints, len(perk_ints))
                    logger.info("  Fixed:     %s (%d perks)", fixed_perks, len(fixed_perks))
                    logger.info("  Primary picks (%d, slots 0-3): %s", primary, primary_picks)
                    logger.info("  Secondary picks (%d, slots 1-3): %s", sub, secondary_picks)
                    logger.info("  Stat shards: %s", shard_picks)
                    perk_ints = fixed_perks
                else:
                    logger.info("Rune structure validated OK — no fix needed: %s", perk_ints)

                # Final check: we need exactly 9 perks (4+2+3)
                if len(primary_picks) < 4 or len(secondary_picks) < 2:
                    logger.error("Could not build valid rune page: primary=%d picks, secondary=%d picks",
                                 len(primary_picks), len(secondary_picks))
                    await self._on_state({}, "⚠ Datos de runas incompletos. Actualiza champion_builds.json.")
                    return False

            # Garantia final (tambien si /lol-perks/v1/styles fallo): shards legales por fila
            if len(perk_ints) == 9:
                perk_ints = perk_ints[:6] + _normalize_shards(perk_ints[6:])

            # Ensure exactly 9 perks
            if len(perk_ints) != 9:
                logger.warning("Expected 9 perk IDs, got %d: %s", len(perk_ints), perk_ints)

            # --- Clean up old Bussy pages ---
            await _cleanup_bussy_pages(client)

            # --- Create new page ---
            body = {
                "name": f"Bussy · {name}"[:30],
                "primaryStyleId": primary,
                "subStyleId": sub,
                "selectedPerkIds": perk_ints,
                "current": True,
            }
            logger.info("Creating rune page: %s", json.dumps(body))
            rr = await client.post("/lol-perks/v1/pages", json=body)
            if 200 <= rr.status_code < 300:
                logger.info("Rune page created OK: %s", body["name"])
                return True
            else:
                err_body = {}
                try:
                    err_body = rr.json()
                except Exception:
                    pass
                err_msg = err_body.get("message", rr.text[:200]) if isinstance(err_body, dict) else rr.text[:200]
                logger.error("Rune page creation FAILED (%s): %s  — body sent: %s",
                             rr.status_code, err_msg, json.dumps(body))

                # If max pages reached, try deleting ANY editable page and retry
                if rr.status_code == 400 and "max" in str(err_msg).lower():
                    logger.info("Max pages limit — deleting oldest editable page and retrying")
                    try:
                        all_pages = await client.get("/lol-perks/v1/pages")
                        if all_pages.status_code == 200:
                            for pg in all_pages.json():
                                if pg.get("isEditable"):
                                    await client.delete(f"/lol-perks/v1/pages/{pg['id']}")
                                    logger.info("Deleted page '%s' to make room", pg.get("name"))
                                    break
                        rr2 = await client.post("/lol-perks/v1/pages", json=body)
                        if 200 <= rr2.status_code < 300:
                            logger.info("Rune page created OK on retry: %s", body["name"])
                            return True
                        logger.error("Retry also failed: %s", rr2.status_code)
                    except Exception:
                        logger.exception("Error during max-pages retry")

                await self._on_state({}, f"⚠ No se pudieron importar las runas ({err_msg}).")
                return False

        base = f"https://127.0.0.1:{self._lock['port']}"
        auth = ("riot", self._lock["password"])
        async with httpx.AsyncClient(verify=False, auth=auth, base_url=base, timeout=5) as client:
            try:
                if action == "apply_rune_page":
                    page_id = int(payload.get("page_id") or 0)
                    # Recommended pages carry the raw perks so we can rebuild them, because the
                    # LCU won't let you "activate" a built-in recommendation like a saved page.
                    primary = int(payload.get("primary_style_id") or 0)
                    sub = int(payload.get("sub_style_id") or 0)
                    perks = payload.get("selected_perk_ids") or []
                    name = str(payload.get("name") or "")[:40]

                    if page_id and not primary:
                        # Simple case: the user tapped one of their saved pages.
                        r = await client.put("/lol-perks/v1/currentpage", json=page_id)
                        if await expect_ok(r, "aplicar la página de runas"):
                            await self._on_state({}, "Página de runas aplicada desde el móvil.")
                    elif primary and sub and perks:
                        ok = await _create_bussy_rune_page(client, name or "runes", primary, sub, perks)
                        if ok:
                            await self._on_state({}, "Página recomendada aplicada desde el móvil.")
                    else:
                        await self._on_state({}, "Falta la página de runas o sus perks.")
                elif action == "apply_build":
                    # Full build: runes + summoner spells + item set in one go.
                    name = str(payload.get("name") or "build")[:40]
                    champ_id_build = int(payload.get("champion_id") or 0)
                    perks = payload.get("selected_perk_ids") or []
                    primary = int(payload.get("primary_style_id") or 0)
                    sub = int(payload.get("sub_style_id") or 0)

                    # 1) runas — SOLO los 9 perks de la build elegida (la UI manda la variante seleccionada)
                    page_name = str(payload.get("rune_page_name") or name)[:40]
                    if primary and sub and perks:
                        await _create_bussy_rune_page(client, page_name, primary, sub, perks)
                    else:
                        logger.warning("apply_build: missing rune data primary=%s sub=%s perks=%s", primary, sub, perks)

                    # 2) summoner spells — PATCH my-selection. Riot only accepts this in champ select.
                    spells = payload.get("summoner_spells") or []
                    if len(spells) >= 2:
                        try:
                            msel = {"spell1Id": int(spells[0]), "spell2Id": int(spells[1])}
                            rs = await client.patch("/lol-champ-select/v1/session/my-selection", json=msel)
                            await expect_ok(rs, "poner los summoner spells")
                        except Exception:
                            logger.exception("apply_build: spells")

                    # 3) item set — UN SOLO set: el de la build elegida (payload["item_blocks"]).
                    # Se ignora payload["item_sets"] (clientes antiguos enviaban todas las variantes).
                    items_blocks = payload.get("item_blocks") or []
                    variant_sets = ([{"title": name, "item_blocks": items_blocks}]
                                    if items_blocks else [])
                    if variant_sets:
                        try:
                            me = await client.get("/lol-summoner/v1/current-summoner")
                            if me.status_code == 200:
                                acct = me.json().get("accountId")
                                if acct:
                                    sets_resp = await client.get(f"/lol-item-sets/v1/item-sets/{acct}/sets")
                                    if sets_resp.status_code == 200:
                                        all_sets = sets_resp.json() or {"accountId": acct, "itemSets": [], "timestamp": 0}
                                    else:
                                        all_sets = {"accountId": acct, "itemSets": [], "timestamp": 0}
                                    # Reemplaza los sets propios de ESTE campeon (prefijo "Bussy " o
                                    # "[Arquetipo] ... (Most Played|Best WR)"); los de otros campeones y los
                                    # del usuario no se tocan.
                                    def _own_for_champ(s):
                                        if not _is_bussy_item_set(s.get("title")):
                                            return False
                                        ac = s.get("associatedChampions") or []
                                        return (champ_id_build in ac) if champ_id_build else not ac
                                    kept = [s for s in (all_sets.get("itemSets") or [])
                                            if not _own_for_champ(s)]
                                    new_sets = _build_item_sets(acct, champ_id_build, variant_sets)
                                    kept = new_sets + kept
                                    payload_sets = {"accountId": acct, "itemSets": kept,
                                                    "timestamp": all_sets.get("timestamp", 0)}
                                    ri = await client.put(f"/lol-item-sets/v1/item-sets/{acct}/sets",
                                                          json=payload_sets)
                                    await expect_ok(ri, "crear set de objetos")
                        except Exception:
                            logger.exception("apply_build: item set")

                    await self._on_state({}, f"Build '{name}' aplicada desde el móvil.")
                else:
                    logger.info("LCU: dispatch action %r is not supported (read-only + build import)", action)
            except Exception as e:
                logger.exception("LCU dispatch failed")
                await self._on_state({}, f"Error ejecutando {action}: {e}")


# ---------------------------------------------------------------------------
# Lockfile discovery
# ---------------------------------------------------------------------------
# Default install directories; the real path is also read from Riot's own install JSON below.
# -----------------------------------------------------------------------------------------------
# Champion builds — "Blitz / Itero-style" builds per champion curated by hand.
# -----------------------------------------------------------------------------------------------
# One JSON next to AutoLogger holds everything. Each champion entry has:
#   name:  display name
#   tier:  "S" / "A" / "B" rough classification
#   matchups: {counters: [champion_ids], strong_against: [champion_ids]}
#   builds: list, each with:
#     name:                 "Keystone Flavor"
#     role:                 "JUNGLE" / "TOP" / "MIDDLE" / "BOTTOM" / "UTILITY"
#     tier:                 per-build tier label
#     build_url:            link to the source page (blitz / pros.lol / lolalytics) to refresh
#     runes:                primary_style_id, sub_style_id, selected_perk_ids (6+3)
#     summoner_spells:      [id, id]
#     starting_items:       [id, …]
#     core_items:           [id, id, id]
#     situational_items:    [id, …]
#     skill_order:          text
#     notes:                text
#
# Patches sometimes remove or rename items. When that happens, just edit the JSON.
CHAMPION_BUILDS_FILE = "champion_builds.json"
_builds_cache = {"path": None, "mtime": 0.0, "data": None}

# Tanda 1: 12 Junglas meta (seeded 2026-11-24). Verifica contra blitz/pros.lol.
_SEED_BUILDS = {
    "updated": "2026-11-24",
    "notes": ("Tanda 1 · Junglas meta. Perk IDs son estables entre parches salvo cuando Riot "
              "rehace runas; item IDs cambian más a menudo. Verifica contra tus sites y edita "
              "lo que haga falta. Para añadir campeones nuevos, copia un bloque y edita."),
    "champions": {
        "200": {
            "name": "Bel'Veth", "tier": "S",
            "matchups": {"counters": [254, 2, 64], "strong_against": [102, 32, 60]},
            "builds": [{
                "name": "Hail of Blades Bruiser", "role": "JUNGLE", "tier": "S",
                "build_url": "https://blitz.gg/lol/champions/belveth/build/jungle",
                "runes": {"primary_style_id": 8100, "sub_style_id": 8000,
                          "selected_perk_ids": [9923, 8139, 8138, 8135, 9111, 8014, 5005, 5008, 5001]},
                "summoner_spells": [4, 11],
                "starting_items": [1041, 2031, 2031],
                "core_items": [3153, 6672, 3814],
                "situational_items": [3031, 3094, 3156, 3072, 6695],
                "skill_order": "Q > W > E",
                "notes": "Spam Q on-hit. Full build: BotRK + Kraken + Edge of Night + IE."
            }]
        },
        "64": {
            "name": "Lee Sin", "tier": "A",
            "matchups": {"counters": [203, 254, 56], "strong_against": [102, 32, 72]},
            "builds": [
                {"name": "Conqueror Bruiser", "role": "JUNGLE", "tier": "A",
                 "build_url": "https://blitz.gg/lol/champions/leesin/build/jungle",
                 "runes": {"primary_style_id": 8000, "sub_style_id": 8100,
                           "selected_perk_ids": [8010, 9111, 9104, 8014, 8139, 8135, 5005, 5008, 5001]},
                 "summoner_spells": [4, 11],
                 "starting_items": [1041, 2031, 2031],
                 "core_items": [6701, 3814, 3156],
                 "situational_items": [6695, 3074, 3156, 3053],
                 "skill_order": "Q > E > W",
                 "notes": "Lee Sin clásico. Youmuu's para early ganks, Edge of Night contra CC key."},
                {"name": "Lethality Dive", "role": "JUNGLE", "tier": "A",
                 "build_url": "https://pros.lol/champions/leesin",
                 "runes": {"primary_style_id": 8100, "sub_style_id": 8000,
                           "selected_perk_ids": [8128, 8139, 8138, 8135, 9111, 8014, 5005, 5008, 5001]},
                 "summoner_spells": [4, 11],
                 "starting_items": [1041, 2031, 2031],
                 "core_items": [6701, 6676, 3814],
                 "situational_items": [6694, 3156, 3814],
                 "skill_order": "Q > E > W",
                 "notes": "Lee burstero. Collector + Youmuu's para oneshot squishies."}
            ]
        },
        "104": {
            "name": "Graves", "tier": "S",
            "matchups": {"counters": [19, 59, 120], "strong_against": [200, 64, 131]},
            "builds": [{
                "name": "Fleet Crit", "role": "JUNGLE", "tier": "S",
                "build_url": "https://blitz.gg/lol/champions/graves/build/jungle",
                "runes": {"primary_style_id": 8000, "sub_style_id": 8100,
                          "selected_perk_ids": [8021, 9111, 9104, 8014, 8139, 8135, 5005, 5008, 5001]},
                "summoner_spells": [4, 11],
                "starting_items": [1041, 2031, 2031],
                "core_items": [3031, 6676, 3072],
                "situational_items": [3094, 6695, 3814, 6672],
                "skill_order": "Q > E > W",
                "notes": "Infinity Edge + Collector + Bloodthirster. Berserker boots."
            }]
        },
        "59": {
            "name": "Jarvan IV", "tier": "A",
            "matchups": {"counters": [254, 64], "strong_against": [200, 234, 121]},
            "builds": [{
                "name": "Conqueror Bruiser", "role": "JUNGLE", "tier": "A",
                "build_url": "https://blitz.gg/lol/champions/jarvaniv/build/jungle",
                "runes": {"primary_style_id": 8000, "sub_style_id": 8200,
                          "selected_perk_ids": [8010, 9111, 9104, 8014, 8275, 8236, 5005, 5008, 5002]},
                "summoner_spells": [4, 11],
                "starting_items": [1041, 2031, 2031],
                "core_items": [3074, 3053, 3156],
                "situational_items": [3742, 3193, 3075, 3065],
                "skill_order": "Q > E > W",
                "notes": "Ravenous Hydra + Sterak's + Maw. Teamfight engage con R."
            }]
        },
        "234": {
            "name": "Viego", "tier": "A",
            "matchups": {"counters": [254, 19], "strong_against": [200, 64, 131]},
            "builds": [{
                "name": "Conqueror On-Hit", "role": "JUNGLE", "tier": "A",
                "build_url": "https://blitz.gg/lol/champions/viego/build/jungle",
                "runes": {"primary_style_id": 8000, "sub_style_id": 8100,
                          "selected_perk_ids": [8010, 9111, 9104, 8014, 8139, 8135, 5005, 5008, 5001]},
                "summoner_spells": [4, 11],
                "starting_items": [1041, 2031, 2031],
                "core_items": [3153, 6673, 3814],
                "situational_items": [3031, 3156, 3053, 6676],
                "skill_order": "Q > E > W",
                "notes": "BotRK + Shieldbow + Edge. Possession + ult oneshot."
            }]
        },
        "56": {
            "name": "Nocturne", "tier": "S",
            "matchups": {"counters": [254, 19, 2], "strong_against": [103, 131, 157]},
            "builds": [{
                "name": "PtA Lethality", "role": "JUNGLE", "tier": "S",
                "build_url": "https://blitz.gg/lol/champions/nocturne/build/jungle",
                "runes": {"primary_style_id": 8000, "sub_style_id": 8200,
                          "selected_perk_ids": [8005, 9111, 9104, 8014, 8275, 8210, 5005, 5008, 5001]},
                "summoner_spells": [4, 11],
                "starting_items": [1041, 2031, 2031],
                "core_items": [6701, 3814, 6676],
                "situational_items": [6695, 6694, 3156, 3053],
                "skill_order": "Q > W > E",
                "notes": "Ult global gank. Youmuu's + Collector + Edge para oneshot adc."
            }]
        },
        "121": {
            "name": "Kha'Zix", "tier": "A",
            "matchups": {"counters": [254, 19, 56], "strong_against": [131, 103, 157]},
            "builds": [{
                "name": "Electrocute Assassin", "role": "JUNGLE", "tier": "A",
                "build_url": "https://blitz.gg/lol/champions/khazix/build/jungle",
                "runes": {"primary_style_id": 8100, "sub_style_id": 8000,
                          "selected_perk_ids": [8112, 8139, 8138, 8135, 9111, 8014, 5005, 5008, 5001]},
                "summoner_spells": [4, 11],
                "starting_items": [1041, 2031, 2031],
                "core_items": [6701, 6676, 3814],
                "situational_items": [6694, 3156, 3053, 6695],
                "skill_order": "Q > W > E",
                "notes": "Evolve Q primero. Ganks con W slow + R invis."
            }]
        },
        "19": {
            "name": "Warwick", "tier": "A",
            "matchups": {"counters": [254, 64, 203], "strong_against": [131, 200, 103]},
            "builds": [{
                "name": "PtA Bruiser", "role": "JUNGLE", "tier": "A",
                "build_url": "https://blitz.gg/lol/champions/warwick/build/jungle",
                "runes": {"primary_style_id": 8000, "sub_style_id": 8100,
                          "selected_perk_ids": [8005, 9111, 9103, 8014, 8139, 8135, 5005, 5008, 5001]},
                "summoner_spells": [4, 11],
                "starting_items": [1041, 2031, 2031],
                "core_items": [3153, 3074, 3053],
                "situational_items": [3156, 3065, 3742, 3193],
                "skill_order": "Q > W > E",
                "notes": "Gank fácil con Q + R. Bloodline para sustain, items sustain."
            }]
        },
        "131": {
            "name": "Diana", "tier": "A",
            "matchups": {"counters": [19, 254, 64], "strong_against": [103, 157, 203]},
            "builds": [{
                "name": "Electrocute Burst", "role": "JUNGLE", "tier": "A",
                "build_url": "https://blitz.gg/lol/champions/diana/build/jungle",
                "runes": {"primary_style_id": 8100, "sub_style_id": 8200,
                          "selected_perk_ids": [8112, 8139, 8138, 8135, 8226, 8210, 5008, 5008, 5001]},
                "summoner_spells": [4, 11],
                "starting_items": [1039, 2031, 2031],
                "core_items": [6655, 3157, 3135],
                "situational_items": [3089, 4645, 3165, 3116],
                "skill_order": "Q > W > E",
                "notes": "Luden's + Zhonya + Void. R engage 5 man."
            }]
        },
        "120": {
            "name": "Hecarim", "tier": "A",
            "matchups": {"counters": [254, 2], "strong_against": [19, 131, 234]},
            "builds": [{
                "name": "Conqueror Bruiser", "role": "JUNGLE", "tier": "A",
                "build_url": "https://blitz.gg/lol/champions/hecarim/build/jungle",
                "runes": {"primary_style_id": 8000, "sub_style_id": 8200,
                          "selected_perk_ids": [8010, 9111, 9104, 8014, 8275, 8234, 5005, 5008, 5001]},
                "summoner_spells": [4, 11],
                "starting_items": [1041, 2031, 2031],
                "core_items": [3074, 3053, 3156],
                "situational_items": [3742, 3065, 3193, 3075],
                "skill_order": "E > Q > W",
                "notes": "Movement speed stack. R engage global."
            }]
        },
        "254": {
            "name": "Vi", "tier": "A",
            "matchups": {"counters": [203, 19], "strong_against": [64, 234, 121]},
            "builds": [{
                "name": "PtA Fighter", "role": "JUNGLE", "tier": "A",
                "build_url": "https://blitz.gg/lol/champions/vi/build/jungle",
                "runes": {"primary_style_id": 8000, "sub_style_id": 8200,
                          "selected_perk_ids": [8005, 9111, 9104, 8014, 8275, 8236, 5005, 5008, 5001]},
                "summoner_spells": [4, 11],
                "starting_items": [1041, 2031, 2031],
                "core_items": [3153, 3156, 3053],
                "situational_items": [3074, 3742, 3065, 3193],
                "skill_order": "Q > E > W",
                "notes": "R siempre al carry. BotRK + Maw + Sterak's."
            }]
        },
        "203": {
            "name": "Kindred", "tier": "A",
            "matchups": {"counters": [254, 19, 64], "strong_against": [200, 234, 56]},
            "builds": [{
                "name": "Hail of Blades Marksman", "role": "JUNGLE", "tier": "A",
                "build_url": "https://blitz.gg/lol/champions/kindred/build/jungle",
                "runes": {"primary_style_id": 8100, "sub_style_id": 8000,
                          "selected_perk_ids": [9923, 8139, 8138, 8135, 9111, 8014, 5005, 5008, 5001]},
                "summoner_spells": [4, 11],
                "starting_items": [1041, 2031, 2031],
                "core_items": [6672, 3031, 3094],
                "situational_items": [3072, 3031, 6695, 3814],
                "skill_order": "Q > W > E",
                "notes": "Stack jg marks. Kraken + IE + RFC."
            }]
        }
    }
}


_BUILDS_REFRESH_MIN_AGE = 6 * 3600          # no re-descargar si el archivo local es mas reciente
_BUILDS_MAX_BYTES = 16 * 1024 * 1024
_builds_refresh = {"started": False}
_META_LABEL_RE = re.compile(r"op\.?gg(?:\s*\(emerald\+[^)]*\)|\s+emerald\+)?", re.IGNORECASE)


def _sanitize_builds(data: dict) -> dict:
    """Etiquetas neutras para archivos antiguos o descargados: sin marca de terceros ni enlaces de origen."""
    if not isinstance(data, dict):
        return data
    label = f"Meta · Parche {data.get('patch') or '?'}"
    for key in ("source", "notes"):
        if isinstance(data.get(key), str):
            data[key] = _META_LABEL_RE.sub(label, data[key])
    champs = data.get("champions")
    for champ in (champs.values() if isinstance(champs, dict) else ()):
        for b in (champ.get("builds") or []) if isinstance(champ, dict) else ():
            if not isinstance(b, dict):
                continue
            url = b.get("build_url")
            if isinstance(url, str) and _META_LABEL_RE.search(url):
                b.pop("build_url", None)
            if isinstance(b.get("notes"), str):
                b["notes"] = _META_LABEL_RE.sub(label, b["notes"])
    return data


def _refresh_builds_from_url(data_dir: str) -> None:
    """Descarga opcional de champion_builds.json desde `builds_url` (builds_config.json, https, vacia por
    defecto). Se ejecuta en un hilo daemon; valida el JSON y lo escribe de forma atomica."""
    tmp = None
    try:
        with open(os.path.join(data_dir, "builds_config.json"), "r", encoding="utf-8") as f:
            url = str((json.load(f) or {}).get("builds_url") or "").strip()
        if not url.lower().startswith("https://"):
            return
        path = os.path.join(data_dir, CHAMPION_BUILDS_FILE)
        if os.path.exists(path) and time.time() - os.stat(path).st_mtime < _BUILDS_REFRESH_MIN_AGE:
            return
        req = urllib.request.Request(url, headers={"User-Agent": "AetherClient-builds/1"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read(_BUILDS_MAX_BYTES + 1)
        if len(raw) > _BUILDS_MAX_BYTES:
            logger.warning("builds_url: respuesta demasiado grande, descartada")
            return
        data = json.loads(raw.decode("utf-8"))
        champs = data.get("champions") if isinstance(data, dict) else None
        if not isinstance(champs, dict) or not champs:
            logger.warning("builds_url: JSON sin 'champions', descartado")
            return
        data = _sanitize_builds(data)
        tmp = f"{path}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)               # atomico: nunca queda un JSON a medias
        tmp = None
        logger.info("Builds actualizadas desde builds_url (patch=%s, champs=%d)", data.get("patch"), len(champs))
    except Exception as e:
        logger.warning("builds_url: no se pudo actualizar (%s)", type(e).__name__)
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _start_builds_refresh(data_dir: str) -> None:
    """Una sola vez por proceso y sin bloquear: no hace nada si `builds_url` esta vacia."""
    if _builds_refresh["started"]:
        return
    _builds_refresh["started"] = True
    threading.Thread(target=_refresh_builds_from_url, args=(data_dir,), name="builds-refresh",
                     daemon=True).start()


def _load_champion_builds(data_dir: str) -> dict:
    """Read champion_builds.json. Creates it with the seeded jungle set the first time."""
    path = os.path.join(data_dir, CHAMPION_BUILDS_FILE)
    try:
        if not os.path.exists(path):
            import json as _json
            try:
                with open(path, "w", encoding="utf-8") as f:
                    _json.dump(_SEED_BUILDS, f, indent=2, ensure_ascii=False)
                logger.info("Created seeded champion_builds.json at %s", path)
            except OSError:
                return {}
        _start_builds_refresh(data_dir)        # no-op si builds_config.json no define builds_url
        st = os.stat(path)
        if (_builds_cache["path"] == path and _builds_cache["mtime"] == st.st_mtime
                and _builds_cache["data"] is not None):
            return _builds_cache["data"]
        import json as _json
        with open(path, "r", encoding="utf-8") as f:
            data = _sanitize_builds(_json.load(f))
        _builds_cache.update(path=path, mtime=st.st_mtime, data=data)
        logger.info("Loaded champion builds from %s (updated=%s, champs=%d)",
                    path, data.get("updated"), len(data.get("champions") or {}))
        return data
    except Exception as e:
        logger.warning("Could not load champion builds: %s", e)
        return {}


def _build_info_for_champion(champ_id: int, data_dir: str) -> dict:
    """Return the full build info dict for a champion, or empty dict if not in the file."""
    if not champ_id:
        return {}
    data = _load_champion_builds(data_dir)
    champs = data.get("champions") or {}
    return champs.get(str(champ_id)) or {}


# Filas legales de stat shards en el cliente (Offense / Flex / Defense)
SHARD_ROW_1 = {5008, 5005, 5007}   # Adaptive Force, Attack Speed, Ability Haste
SHARD_ROW_2 = {5008, 5010, 5001}   # Adaptive Force, Move Speed, Health Scaling
SHARD_ROW_3 = {5011, 5001, 5013}   # Health, Health Scaling, Tenacity & Slow Resist
_SHARD_ROWS = (SHARD_ROW_1, SHARD_ROW_2, SHARD_ROW_3)
_SHARD_DEFAULTS = (5008, 5008, 5001)
_ALL_SHARDS = SHARD_ROW_1 | SHARD_ROW_2 | SHARD_ROW_3 | {5002, 5003}


def _normalize_shards(candidates) -> list:
    """Exactamente [fila1, fila2, fila3], cada uno legal en su fila (si no, default seguro).
    Primero respeta la posicion; despues rellena huecos con candidatos sin usar."""
    cands = []
    for c in candidates or []:
        try:
            c = int(c)
        except (TypeError, ValueError):
            c = 0
        cands.append(c if c in _ALL_SHARDS else 0)
    out = [None, None, None]
    used = set()
    for i, row in enumerate(_SHARD_ROWS):
        if i < len(cands) and cands[i] in row:
            out[i] = cands[i]
            used.add(i)
    for i in (2, 0, 1):
        if out[i] is not None:
            continue
        for j, c in enumerate(cands):
            if j not in used and c in _SHARD_ROWS[i]:
                out[i] = c
                used.add(j)
                break
        else:
            out[i] = _SHARD_DEFAULTS[i]
    return [int(x) for x in out]


# Item Sets propios: "[Bruiser] Aatrox TOP (Most Played)" / "... (Best WR)" (formato del scraper)
# y el prefijo antiguo "Bussy · ...". Sirve para reemplazarlos sin tocar los sets del usuario.
_BUSSY_SET_RE = re.compile(r"^\[[^\]]+\] .+ \((?:Most Played|Best WR)\)$")


def _is_bussy_item_set(title) -> bool:
    t = str(title or "")
    return t.startswith("Bussy ") or bool(_BUSSY_SET_RE.match(t))


def _item_set_title(name: str) -> str:
    name = str(name or "build")
    return (name if _BUSSY_SET_RE.match(name) else f"Bussy · {name}")[:50]


def _build_item_sets(acct, champ_id: int, variants: list) -> list:
    """Un Item Set INDEPENDIENTE por variante de build (nunca se fusionan bloques de varias
    builds en un mismo set). variants: [{title|name, item_blocks:[{label, items:[id]}]}]."""
    import uuid as _uuid
    sets = []
    for v in variants or []:
        blocks = [
            {"type": str(blk.get("label") or "Items"),
             "items": [{"count": 1, "id": str(i)} for i in blk["items"]],
             "hideIfSummonerSpell": "", "showIfSummonerSpell": "",
             "maxSummonerSpells": 0, "minSummonerSpells": 0,
             "recMath": False}
            for blk in (v.get("item_blocks") or []) if blk.get("items")
        ]
        if not blocks:
            continue
        sets.append({
            "accountId": acct,
            "associatedChampions": [champ_id] if champ_id else [],
            "associatedMaps": [11, 12],
            "blocks": blocks,
            "map": "any",
            "mode": "any",
            "preferredItemSlots": [],
            "sortrank": 0,
            "startedFrom": "blank",
            "title": _item_set_title(v.get("title") or v.get("name")),
            "type": "custom",
            "uid": str(_uuid.uuid4()),
        })
    return sets


# -----------------------------------------------------------------------------------------------
# Ban tier list — top champions per lane to suggest banning
# -----------------------------------------------------------------------------------------------
# Users edit bans_tierlist.json by hand or, in a future version, with a refresh script that pulls
# from Lolalytics/Blitz. For now this is a seeded list — stale after a few patches, but at least
# gives you something while champ select burns.
BANS_TIERLIST_FILE = "bans_tierlist.json"
_bans_cache = {"path": None, "mtime": 0.0, "data": None}
_SEED_BANS = {
    "updated": "2026-11-24",
    "source": "seeded manually; replace with your own from lolalytics/blitz",
    # Champion IDs, ordered by how often they get banned in that lane. Edit as you like.
    "lanes": {
        "TOP":     [122, 24, 23, 54, 56, 157, 266, 69, 84, 92],
        "JUNGLE":  [64, 76, 60, 234, 20, 2, 59, 104, 11, 102],
        "MIDDLE":  [103, 157, 61, 7, 45, 517, 141, 90, 134, 92],
        "BOTTOM":  [222, 51, 429, 110, 81, 15, 145, 202, 21, 67],
        "UTILITY": [412, 25, 143, 44, 497, 201, 89, 117, 53, 16],
    },
}


def _load_bans_tierlist(data_dir: str) -> dict:
    """Read bans_tierlist.json. Creates it with a seed the first time."""
    path = os.path.join(data_dir, BANS_TIERLIST_FILE)
    try:
        if not os.path.exists(path):
            import json as _json
            try:
                with open(path, "w", encoding="utf-8") as f:
                    _json.dump(_SEED_BANS, f, indent=2, ensure_ascii=False)
                logger.info("Created seeded bans_tierlist.json at %s", path)
            except OSError:
                return {}
        st = os.stat(path)
        if _bans_cache["path"] == path and _bans_cache["mtime"] == st.st_mtime and _bans_cache["data"] is not None:
            return _bans_cache["data"]
        import json as _json
        with open(path, "r", encoding="utf-8") as f:
            data = _json.load(f)
        _bans_cache.update(path=path, mtime=st.st_mtime, data=data)
        logger.info("Loaded bans tier list from %s (updated=%s)", path, data.get("updated"))
        return data
    except Exception as e:
        logger.warning("Could not load bans tier list: %s", e)
        return {}


def _bans_for_lane(lane: str, data_dir: str) -> list:
    """Return the suggested ban champion IDs for a given lane. Lane strings are uppercase
    from the LCU (TOP, JUNGLE, MIDDLE, BOTTOM, UTILITY). Normalises simple variants."""
    data = _load_bans_tierlist(data_dir)
    lanes = data.get("lanes") or {}
    lane_u = (lane or "").upper()
    normal = {"MID": "MIDDLE", "ADC": "BOTTOM", "BOT": "BOTTOM", "SUP": "UTILITY",
              "SUPPORT": "UTILITY", "JG": "JUNGLE", "JUNGLER": "JUNGLE"}
    lane_u = normal.get(lane_u, lane_u)
    return list(lanes.get(lane_u) or [])


# -----------------------------------------------------------------------------------------------
# Rune templates — Bussy's local "Blitz-style" rune presets
# -----------------------------------------------------------------------------------------------
# Users curate their own by editing rune_templates.json next to the app. Each entry carries the
# raw perk IDs so they can be applied in one tap from the phone. The server loads the file lazily
# and re-reads it when the file's mtime changes, so the user doesn't need to restart AutoLogger
# after editing.
RUNE_TEMPLATES_FILE = "rune_templates.json"
_tpl_cache = {"path": None, "mtime": 0.0, "data": None}
_EXAMPLE_TEMPLATES = [
    {
        "name": "Ahri Mid · Comet",
        "champion_ids": [103],
        "position": "MID",
        "primary_style_id": 8200,
        "sub_style_id": 8100,
        "selected_perk_ids": [8229, 8226, 8210, 8237, 8139, 8135, 5008, 5008, 5001],
    },
    {
        "name": "Darius Top · Conqueror",
        "champion_ids": [122],
        "position": "TOP",
        "primary_style_id": 8100,
        "sub_style_id": 8400,
        "selected_perk_ids": [8010, 9111, 9104, 8014, 8446, 8453, 5005, 5002, 5001],
    },
    {
        "name": "Jinx ADC · Hail of Blades",
        "champion_ids": [222],
        "position": "ADC",
        "primary_style_id": 8100,
        "sub_style_id": 8000,
        "selected_perk_ids": [9923, 8139, 8138, 8135, 8009, 8014, 5005, 5008, 5002],
    },
]


def _load_rune_templates(data_dir: str) -> list:
    """Read rune_templates.json. Creates it with a few examples the first time."""
    path = os.path.join(data_dir, RUNE_TEMPLATES_FILE)
    try:
        if not os.path.exists(path):
            import json as _json
            try:
                with open(path, "w", encoding="utf-8") as f:
                    _json.dump(_EXAMPLE_TEMPLATES, f, indent=2, ensure_ascii=False)
                logger.info("Created example rune_templates.json at %s", path)
            except OSError:
                return []
        st = os.stat(path)
        if _tpl_cache["path"] == path and _tpl_cache["mtime"] == st.st_mtime and _tpl_cache["data"] is not None:
            return _tpl_cache["data"]
        import json as _json
        with open(path, "r", encoding="utf-8") as f:
            data = _json.load(f)
        if not isinstance(data, list):
            logger.warning("rune_templates.json must be a list; got %s", type(data).__name__)
            return []
        _tpl_cache.update(path=path, mtime=st.st_mtime, data=data)
        logger.info("Loaded %d rune templates from %s", len(data), path)
        return data
    except Exception as e:
        logger.warning("Could not load rune templates: %s", e)
        return []


_STATIC_CANDIDATES = [
    r"C:\Riot Games\League of Legends\lockfile",
    r"C:\Program Files\Riot Games\League of Legends\lockfile",
    r"C:\Program Files (x86)\Riot Games\League of Legends\lockfile",
    r"D:\Riot Games\League of Legends\lockfile",
    r"D:\Program Files\Riot Games\League of Legends\lockfile",
    r"E:\Riot Games\League of Legends\lockfile",
]

# Cache the dynamic paths we found so we don't re-read RiotClientInstalls.json / scan processes
# every 3 seconds. A single miss is cheap; this just avoids repeating it forever.
_dynamic_candidates_cache: list = []
_last_candidate_scan: float = 0.0


def _candidates_from_riot_installs() -> list:
    """Read %PROGRAMDATA%\\Riot Games\\RiotClientInstalls.json and return League lockfile paths
    that can be deduced from it. AutoLogger already uses this JSON to find the Riot Client; the
    same file also lists product install folders in its "associated_client" map."""
    import json as _json
    installs = os.path.join(
        os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "Riot Games", "RiotClientInstalls.json")
    out = []
    if not os.path.exists(installs):
        return out
    try:
        with open(installs, "r", encoding="utf-8") as f:
            data = _json.load(f)
    except (OSError, ValueError) as e:
        logger.warning("Could not read RiotClientInstalls.json: %s", e)
        return out
    # The "associated_client" map pairs a product folder with the matching Riot Client installation.
    assoc = data.get("associated_client") or {}
    for product_dir in assoc.keys():
        # product_dir looks like "C:/Riot Games/League of Legends/" — unify slashes
        lf = os.path.normpath(os.path.join(product_dir, "lockfile"))
        if lf not in out:
            out.append(lf)
    # Some versions also store the explicit path under "rc_live" or "rc_default" — that is the
    # Riot Client itself, not League, so we skip those.
    return out


def _candidates_from_running_process() -> list:
    """Best-effort fallback: if LeagueClient.exe is already running, look it up in the Windows
    tasklist and build the lockfile path from its image path."""
    if sys.platform != "win32":
        return []
    import subprocess
    out = []
    try:
        # WMIC is deprecated but still present on Windows 10/11 and gives us the full ExecutablePath
        res = subprocess.run(
            ["wmic", "process", "where", "name='LeagueClient.exe'", "get", "ExecutablePath", "/format:list"],
            capture_output=True, text=True, timeout=4,
        )
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line.lower().startswith("executablepath="):
                continue
            exe = line.split("=", 1)[1].strip()
            if exe:
                lf = os.path.normpath(os.path.join(os.path.dirname(exe), "lockfile"))
                if lf not in out:
                    out.append(lf)
    except Exception:
        # wmic can be missing on newer Windows; silently skip. Users can always set LEAGUE_LOCKFILE.
        pass
    return out


def _all_candidates() -> list:
    global _dynamic_candidates_cache, _last_candidate_scan
    env_path = os.environ.get("LEAGUE_LOCKFILE")
    paths = list(_STATIC_CANDIDATES)
    if env_path:
        paths.insert(0, env_path)
    # Re-scan the install JSON and running processes every 30 s so a fresh install is picked up.
    if time.time() - _last_candidate_scan > 30 or not _dynamic_candidates_cache:
        found = _candidates_from_riot_installs() + _candidates_from_running_process()
        _dynamic_candidates_cache = found
        _last_candidate_scan = time.time()
    for p in _dynamic_candidates_cache:
        if p not in paths:
            paths.append(p)
    return paths


def _find_lockfile() -> Optional[str]:
    for p in _all_candidates():
        if os.path.exists(p):
            return p
    return None


def _read_lockfile() -> dict:
    path = _find_lockfile()
    if not path:
        raise FileNotFoundError("lockfile not found")
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read().strip()
    parts = raw.split(":")
    if len(parts) < 5:
        raise ValueError("lockfile has unexpected shape")
    return {"name": parts[0], "pid": parts[1], "port": int(parts[2]),
            "password": parts[3], "protocol": parts[4]}


def _map_phase(name: str) -> str:
    name = (name or "").lower()
    return {
        "none": "idle", "lobby": "idle",
        "matchmaking": "in-queue",
        "readycheck": "match-found",
        "champselect": "champ-select",
        "ingame": "in-game", "inprogress": "in-game",
        "endofgame": "idle", "waitingforstats": "idle",
    }.get(name, "idle")


# ---------------------------------------------------------------------------------------------------
#  Tracker: lectura del jugador LOCAL desde el cliente (127.0.0.1). No gasta cuota de la API de Riot.
#  Nada de esto escribe puuid, contrasena del lockfile ni nombres en el log.
# ---------------------------------------------------------------------------------------------------
def _lcu_position(timeline: Optional[dict]) -> str:
    """lane/role del historial del cliente -> teamPosition de match-v5 (TOP/JUNGLE/MIDDLE/BOTTOM/UTILITY)."""
    lane = str((timeline or {}).get("lane") or "").upper()
    role = str((timeline or {}).get("role") or "").upper()
    if lane == "TOP":
        return "TOP"
    if lane == "JUNGLE":
        return "JUNGLE"
    if lane in ("MIDDLE", "MID"):
        return "MIDDLE"
    if lane in ("BOTTOM", "BOT"):
        return "UTILITY" if "SUPPORT" in role else "BOTTOM"
    return ""


def _lcu_game_to_record(game: dict) -> Optional[dict]:
    """Una partida del historial local -> el mismo registro por partida que usa la UI del Tracker."""
    parts = game.get("participants") or []
    if not parts:
        return None
    p = parts[0]                     # en el historial local, el participante 0 es siempre el jugador local
    st = p.get("stats") or {}
    if "win" not in st:
        return None
    platform = str(game.get("platformId") or "").upper()
    game_id = game.get("gameId")
    return {
        "_match_id": f"{platform}_{game_id}" if platform and game_id else "",
        "champion_id": p.get("championId", 0),
        "champion_name": "",
        "win": bool(st.get("win", False)),
        "kills": st.get("kills", 0), "deaths": st.get("deaths", 0), "assists": st.get("assists", 0),
        "cs": st.get("totalMinionsKilled", 0) + st.get("neutralMinionsKilled", 0),
        "gold": st.get("goldEarned", 0),
        "damage": st.get("totalDamageDealtToChampions", 0),
        "damage_taken": st.get("totalDamageTaken", 0),
        "magic_damage": st.get("magicDamageDealtToChampions", 0),
        "physical_damage": st.get("physicalDamageDealtToChampions", 0),
        "true_damage": st.get("trueDamageDealtToChampions", 0),
        "vision_score": st.get("visionScore", 0),
        "wards_placed": st.get("wardsPlaced", 0),
        "wards_killed": st.get("wardsKilled", 0),
        "control_wards": st.get("visionWardsBoughtInGame", 0),
        "healing": st.get("totalHeal", 0),
        "healing_teammates": st.get("totalHealsOnTeammates", 0),
        "shielding": st.get("totalDamageShieldedOnTeammates", 0),
        "double_kills": st.get("doubleKills", 0), "triple_kills": st.get("tripleKills", 0),
        "quadra_kills": st.get("quadraKills", 0), "penta_kills": st.get("pentaKills", 0),
        "largest_multi_kill": st.get("largestMultiKill", 0),
        "killing_spree": st.get("largestKillingSpree", 0),
        "first_blood": bool(st.get("firstBloodKill", False)),
        "turret_kills": st.get("turretKills", 0), "inhibitor_kills": st.get("inhibitorKills", 0),
        "items": [st.get(f"item{i}", 0) for i in range(7)],
        "spell1": p.get("spell1Id", 0), "spell2": p.get("spell2Id", 0),
        "position": _lcu_position(p.get("timeline")), "role": "",
        "champ_level": st.get("champLevel", 0),
        "duration": game.get("gameDuration", 0), "queue_id": game.get("queueId", 0),
        "game_mode": game.get("gameMode", ""), "game_creation": game.get("gameCreation", 0),
    }


def _lcu_ranked_entry(raw: Optional[dict]) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    tier = str(raw.get("tier") or "").upper()
    if tier in ("", "NONE", "UNRANKED"):
        return None
    wins, losses = int(raw.get("wins") or 0), int(raw.get("losses") or 0)
    total = wins + losses
    return {"tier": tier, "rank": raw.get("division") or raw.get("rank") or "",
            "lp": raw.get("leaguePoints", 0), "wins": wins, "losses": losses,
            "winrate": round(wins / max(total, 1) * 100), "games": total}


async def fetch_local_player_stats(game_name: str, tag_line: str, match_count: int = 20,
                                   timeout: float = 4.0) -> Optional[dict]:
    """Stats del jugador local leidas del cliente de League abierto (lockfile + 127.0.0.1).

    Devuelve None -sin ruido y sin gastar cuota- si el cliente no esta abierto, no responde, o la cuenta
    conectada NO es el Riot ID pedido; quien llama recurre entonces a la API externa. El resultado tiene la
    forma de la tarjeta del Tracker (+ "puuid" local, que el llamador debe retirar antes de guardarlo)."""
    try:
        import httpx
        lock = _read_lockfile()
    except Exception:
        return None
    want = ((game_name or "").strip().lower(), (tag_line or "").strip().lstrip("#").lower())
    base = f"https://127.0.0.1:{lock['port']}"
    try:
        async with httpx.AsyncClient(verify=False, auth=("riot", lock["password"]), base_url=base,
                                     timeout=timeout) as client:
            me = await client.get("/lol-summoner/v1/current-summoner")
            if me.status_code != 200:
                return None
            me = me.json()
            have = (str(me.get("gameName") or "").strip().lower(), str(me.get("tagLine") or "").strip().lower())
            if have != want or not me.get("puuid"):
                return None                      # otra cuenta: eso solo lo sabe la API de Riot

            end = max(1, min(int(match_count), 20)) * 2
            ranked_r, mastery_r, games_r = await asyncio.gather(
                client.get("/lol-ranked/v1/current-ranked-stats"),
                client.get("/lol-champion-mastery/v1/local-player/champion-mastery"),
                client.get(f"/lol-match-history/v1/products/lol/current-summoner/matches?begIndex=0&endIndex={end}"),
                return_exceptions=True)

            def body(r):
                return r.json() if (not isinstance(r, Exception) and r.status_code == 200) else None

            ranked = {}
            queue_map = (body(ranked_r) or {}).get("queueMap") or {}
            for key, label in (("RANKED_SOLO_5x5", "solo"), ("RANKED_FLEX_SR", "flex")):
                entry = _lcu_ranked_entry(queue_map.get(key))
                if entry:
                    ranked[label] = entry

            masteries = body(mastery_r)
            top = []
            if isinstance(masteries, list):
                top = [{"championId": m.get("championId", 0), "championLevel": m.get("championLevel", 0),
                        "championPoints": m.get("championPoints", 0)}
                       for m in sorted(masteries, key=lambda m: m.get("championPoints", 0), reverse=True)[:7]]

            games_body = body(games_r)
            if games_body is None and end > 20:      # some clients cap the range: ask for one page
                retry = await client.get("/lol-match-history/v1/products/lol/current-summoner/matches"
                                         f"?begIndex=0&endIndex={end // 2}")
                games_body = retry.json() if retry.status_code == 200 else None
            games = ((games_body or {}).get("games") or {}).get("games") or []
            records = [r for r in (_lcu_game_to_record(g) for g in games) if r]
            solo = [r for r in records if r.get("queue_id") == 420]
            records = (solo or records)[:max(1, int(match_count))]
    except Exception as e:
        logger.info("Tracker: local LCU read failed (%s); the Riot API will be used", type(e).__name__)
        return None

    logger.info("Tracker: local player read from the League client (%d matches)", len(records))
    return {
        "puuid": me.get("puuid", ""), "summoner_id": str(me.get("summonerId") or ""),
        "riot_id": {"game_name": me.get("gameName", ""), "tag_line": me.get("tagLine", "")},
        "ranked": ranked, "mastery": None,
        "recent_matches": [{"champion_id": r["champion_id"], "win": r["win"], "kills": r["kills"],
                            "deaths": r["deaths"], "assists": r["assists"]} for r in records[:5]],
        "summoner_level": me.get("summonerLevel", 0), "profile_icon_id": me.get("profileIconId", 0),
        "top_masteries": top, "extended_matches": records, "fetched_at": time.time(),
    }
