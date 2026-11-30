"""
lcu_service.py - Lector local del cliente de League (antes dentro de champ_select_panel.py).

LocalLCUService ejecuta mobile.lcu.LCUManager en un hilo daemon con su propio bucle asyncio y solo hace
llamadas SALIENTES al cliente de League en 127.0.0.1: no abre ningun puerto y funciona con enable_remote
en false. La ventana Champ Select (desktop_ui/) lee este mismo servicio.
"""

import asyncio
import collections
import logging
import re
import threading
from typing import Optional

logger = logging.getLogger("autologger.champ_panel")


class LocalLCUService:
    """Runs LCUManager on a daemon thread with its own asyncio loop."""

    def __init__(self, data_dir: str = "."):
        self.data_dir = data_dir
        self.error: Optional[str] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._lcu = None
        self._ready = threading.Event()
        self._events = collections.deque(maxlen=30)   # (seq, text)
        self._seq = 0

    # ---- lifecycle -----------------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="LocalLCU")
        self._thread.start()
        self._ready.wait(5)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            from mobile.lcu import LCUManager   # package __init__ is lazy: this does NOT load server.py
            self._lcu = LCUManager(self._emit, mock=False)
            loop.run_until_complete(self._lcu.start())
            impl = getattr(self._lcu, "_impl", None)
            if impl is not None:
                impl._data_dir = self.data_dir      # where champion_builds.json / bans_tierlist.json live
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            logger.exception("Local LCU service could not start")
            self._ready.set()
            return
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            loop.close()

    def stop(self) -> None:
        loop, lcu = self._loop, self._lcu
        if loop is None or lcu is None or loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(lcu.stop(), loop).result(3)
        except Exception:
            logger.debug("Local LCU service did not stop cleanly")
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass
        self._lcu = None

    # ---- state ---------------------------------------------------------------------------
    async def _emit(self, message: dict) -> None:
        if message.get("type") == "event" and message.get("text"):
            self._seq += 1
            self._events.append((self._seq, str(message["text"])))

    @property
    def state(self) -> dict:
        return self._lcu.state if self._lcu is not None else {}

    def phase(self) -> Optional[str]:
        return (self.state or {}).get("phase")

    def last_event(self):
        return self._events[-1] if self._events else (0, "")

    def dispatch(self, action: str, payload: Optional[dict] = None):
        """Thread-safe: schedule an LCU action. Returns a concurrent future (or None)."""
        if self._lcu is None or self._loop is None or self._loop.is_closed():
            return None
        return asyncio.run_coroutine_threadsafe(self._lcu.dispatch(action, payload or {}), self._loop)


LCU_TO_BUILD_ROLE = {"TOP": "TOP", "JUNGLE": "JUNGLE", "MIDDLE": "MID", "BOTTOM": "ADC", "UTILITY": "SUPPORT"}
SPELL_NAMES = {1: "Cleanse", 3: "Exhaust", 4: "Flash", 6: "Ghost", 7: "Heal", 11: "Smite",
               12: "Teleport", 13: "Clarity", 14: "Ignite", 21: "Barrier", 32: "Mark"}


FLASH_ID = 4


def apply_flash_key(spells, key) -> list:
    """Orden [slot D, slot F] de los summoner spells segun la tecla de Destello elegida ("D" o "F").

    Solo recoloca el Destello (id 4) cuando la build lo trae junto a otro hechizo; el resto queda como esta.
    spell1Id es la tecla D y spell2Id la tecla F del cliente."""
    ids = []
    for s_ in spells or []:
        try:
            ids.append(int(s_))
        except (TypeError, ValueError):
            continue
    if len(ids) < 2 or FLASH_ID not in ids[:2] or ids[0] == ids[1]:
        return ids
    other = ids[1] if ids[0] == FLASH_ID else ids[0]
    return [FLASH_ID, other] if str(key or "D").upper() != "F" else [other, FLASH_ID]


MATCHUP_LIST_MAX = 5


def matchups_for(info: dict, champ_id, role: str) -> dict:
    """Matchups saneados del campeon + rol: {"weak_against": [...], "strong_against": [...]}.

    Cada entrada: {"id": championId, "name": nombre visible, "wr": WR del campeon contra ese rival (0-100), "games": N}.
    Solo lee el formato nuevo de champion_builds.json (matchups.roles[ROL]); el formato antiguo (listas de ids
    `counters`/`strong_against` sin WR, que incluian al propio campeon) se ignora a proposito. Un rival
    desconocido, repetido o igual al campeon seleccionado se descarta; NUNCA se rellena con el campeon propio ni
    con datos de otro rol: sin datos validos devuelve listas vacias para que la UI muestre el estado vacio.
    """
    out = {"weak_against": [], "strong_against": []}
    try:
        own = int(champ_id or 0)
    except (TypeError, ValueError):
        own = 0
    roles = ((info or {}).get("matchups") or {}).get("roles")
    block = roles.get(str(role or "").upper()) if isinstance(roles, dict) else None
    if not isinstance(block, dict):
        return out
    seen = {own}
    for key in ("weak_against", "strong_against"):
        entries = block.get(key)
        for e in entries if isinstance(entries, list) else []:
            if not isinstance(e, dict):
                continue
            try:
                cid = int(e.get("champion_id") or 0)
                wr = float(e.get("win_rate"))
            except (TypeError, ValueError):
                continue
            if cid <= 0 or cid in seen or not 0.0 <= wr <= 100.0:
                continue
            seen.add(cid)
            try:
                games = int(e.get("games") or 0)
            except (TypeError, ValueError):
                games = 0
            out[key].append({"id": cid, "name": str(e.get("name") or ""), "wr": round(wr, 1), "games": games})
            if len(out[key]) >= MATCHUP_LIST_MAX:
                break
    return out


def _stat_of(build: dict, tag: str) -> str:
    m = re.search(tag + r":\s*([\d.]+)%", str(build.get("notes") or ""))
    return f"{m.group(1)}%" if m else ""


def _archetype_of(build: dict) -> str:
    if build.get("archetype"):
        return str(build["archetype"])
    m = re.match(r"^\[([^\]]+)\]", str(build.get("name") or ""))
    return m.group(1) if m else ""

