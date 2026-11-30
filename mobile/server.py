"""
Local FastAPI server that lets the phone PWA talk to the PC.

Public surface:
  POST /api/pair       — exchange a 6-digit PIN for a session token
  GET  /api/status     — snapshot of what's happening on the PC
  WS   /ws             — live stream of events, and action commands from the phone
  GET  /                — the PWA itself (served from mobile/static/)

The server is started by `start_server()` on a background thread from AetherClient. That function
returns a handle with ``pin``, ``url``, ``qr_png_bytes`` and ``stop()`` so the desktop UI can show
the pairing code.

In v1 the server binds to 0.0.0.0 on the user's wifi only. No TLS; no Internet exposure. This is
documented in the desktop Ajustes panel.
"""

import asyncio
import io
import json
import logging
import os
import socket
import sys
import threading
import time
from typing import Optional

from .lcu import LCUManager
from .pairing import PairingStore
from .riot_api import (RiotAPIClient, build_client as build_riot_client, is_valid_api_key, load_config as load_riot_config,
                       resolve_config as resolve_riot_config, save_config as save_riot_config, store_api_key)

logger = logging.getLogger("autologger.mobile.server")
# Force INFO on this logger so startup messages always reach autologger.log.
logger.setLevel(logging.INFO)

APP_VERSION = "0.3"


def _find_lan_ip() -> str:
    # Pick an IPv4 that is reachable on the LAN. Falls back to localhost.
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return "127.0.0.1"


def _make_qr_png(payload: str) -> bytes:
    import qrcode
    from qrcode.image.pil import PilImage
    img = qrcode.make(payload, box_size=8, border=2, image_factory=PilImage)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# The only remote actions the companion accepts: importing a build / rune page through the LCU.
# There is no queue / ready-check / pick / ban control of any kind.
_ALLOWED_ACTIONS = frozenset({"apply_build", "apply_rune_page"})


class ServerHandle:
    """Everything the desktop UI needs to show a QR code and stop the server later."""

    def __init__(self, store: PairingStore, data_dir: str, mock: bool = False, port: int = 8787,
                 tracker_only: bool = False):
        self.store = store
        self.data_dir = data_dir
        self.port = port
        self.mock = mock
        # tracker_only_mode is kept for settings compatibility; the remote channel is build import only.
        self.tracker_only = tracker_only
        self.ip = _find_lan_ip()
        self._pin: Optional[str] = None
        self._pin_png: Optional[bytes] = None
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._should_stop = threading.Event()

    # The pairing URL embedded in the QR
    @property
    def pairing_url(self) -> str:
        host = f"{self.ip}:{self.port}"
        return f"http://{host}/?host={host}&pin={self._pin or ''}"

    @property
    def pin(self) -> Optional[str]:
        return self._pin

    @property
    def qr_png_bytes(self) -> Optional[bytes]:
        return self._pin_png

    def new_pin(self) -> str:
        self._pin = self.store.generate_pin()
        self._pin_png = _make_qr_png(self.pairing_url)
        return self._pin

    def start(self) -> None:
        if self._thread:
            return
        self._thread = threading.Thread(target=self._serve, name="MobileServer", daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        # Everything runs inside try/except: an exception on a daemon thread is otherwise lost (the windowed
        # .exe has no stderr), which left the port closed with nothing in the log.
        try:
            self._serve_forever()
        except SystemExit as exc:      # uvicorn calls sys.exit(1) when it cannot bind the port or load the app
            logger.error("Fallo al iniciar el servidor móvil: uvicorn terminó con código %s "
                         "(puerto %s ocupado o configuración inválida)", exc.code, self.port)
        except Exception:
            logger.exception("Fallo al iniciar el servidor móvil")

    def _serve_forever(self) -> None:
        _ensure_std_streams()          # windowed builds: sys.stdout / sys.stderr are None
        import uvicorn
        app = build_app(self)          # the app object itself, never an "module:app" import string
        ws_impl = _pick_ws_backend()
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        # wsproto is the preferred WebSocket backend; the "websockets" one is deprecated in modern uvicorn and
        # causes spurious 403s with some client versions, so it is only a fallback when wsproto is not installed.
        # log_config=None keeps the main AetherClient's log handler alive (uvicorn's default log dict would
        # reconfigure the root logger, detach our file handler and call isatty() on a None stream).
        config = uvicorn.Config(app, host="0.0.0.0", port=self.port, log_level="warning",
                                loop="asyncio", ws=ws_impl, log_config=None)
        config.load()                  # import errors surface here, inside our try/except
        self._server = uvicorn.Server(config)

        async def _announce() -> None:
            for _ in range(100):       # up to 10 s
                if self._server.started:
                    logger.info("Mobile companion server listening on 0.0.0.0:%s (ws=%s)", self.port, ws_impl)
                    return
                await asyncio.sleep(0.1)
            logger.warning("Mobile companion server is not listening on port %s after 10 s", self.port)

        async def _run() -> None:
            asyncio.ensure_future(_announce())
            await self._server.serve()

        try:
            self._loop.run_until_complete(_run())
        finally:
            pending = asyncio.all_tasks(self._loop)
            for t in pending:
                t.cancel()
            try:
                self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            self._loop.close()

    def stop(self) -> None:
        if hasattr(self, "_server"):
            self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout=4)
            self._thread = None


def _ensure_std_streams() -> None:
    """PyInstaller --noconsole leaves sys.stdout / sys.stderr as None; libraries that call .isatty() or .write()
    on them would fail. Point them at the null device (only when missing; the log goes to autologger.log)."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            try:
                setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
            except OSError:
                pass


def _pick_ws_backend() -> str:
    """'wsproto' when installed (preferred), else 'websockets'; a clear error if neither is available."""
    for name in ("wsproto", "websockets"):
        try:
            __import__(name)
            return name
        except ImportError:
            logger.warning("WebSocket backend %r is not available in this build", name)
    raise RuntimeError("no WebSocket backend: install wsproto (pip install wsproto) and rebuild")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
def build_app(handle: ServerHandle):
    from fastapi import FastAPI, HTTPException, Body, WebSocket, WebSocketDisconnect
    from fastapi.responses import FileResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles

    static_dir = os.path.join(os.path.dirname(__file__), "static")

    app = FastAPI(title="AetherClient Companion", version=APP_VERSION)
    clients: set = set()   # connected WebSockets

    # Coroutines on the same event loop don't preempt each other between awaits of regular code,
    # so we don't need an asyncio.Lock to keep the set consistent. An asyncio.Lock here would be
    # a bug anyway: it binds to the loop it's first awaited on, and this app is built on the main
    # thread but run on the uvicorn thread's loop.
    async def broadcast(payload: dict) -> None:
        text = json.dumps(payload)
        dead = []
        for ws in list(clients):   # snapshot so .discard during iteration is safe
            try:
                await ws.send_text(text)
            except Exception:
                dead.append(ws)
        for d in dead:
            clients.discard(d)

    lcu = LCUManager(broadcast, mock=handle.mock)
    # Make lcu accessible from outside the server thread (used by the desktop auto-panel to read
    # the current phase and pop the Chrome window into champ select).
    app.state.lcu = lcu
    handle._lcu_ref = lcu

    # --- Riot API tracker -------------------------------------------------
    # Data source: riot_proxy_url (settings.json) or the optional local key (riot_api_config.json).
    # The client is re-created whenever the user changes the key via the settings endpoint.
    def _new_riot_client():
        return build_riot_client(handle.data_dir) or RiotAPIClient()      # disabled client when unconfigured
    _riot: dict = {"client": _new_riot_client()}
    # Player-stats cache: { puuid: card_dict } — cleared when champ select ends.
    _player_stats: dict = {}
    # Track the last champ-select "generation" so we know when to re-fetch.
    _cs_gen: dict = {"id": None, "task": None}

    async def _on_lcu_patch_hook(patch: dict) -> None:
        """Called AFTER every LCU state patch. Detects champ-select transitions and
        kicks off background Riot API lookups for the 10 players."""
        phase = patch.get("phase")
        cs = patch.get("champSelect")

        # Phase left champ-select → clear cached stats
        if phase and phase != "champ-select":
            if _player_stats:
                _player_stats.clear()
                logger.info("Player stats cache cleared (left champ select)")
            _cs_gen["id"] = None
            if _cs_gen["task"] and not _cs_gen["task"].done():
                _cs_gen["task"].cancel()
                _cs_gen["task"] = None
            return

        if not cs or not cs.get("slots"):
            return

        # Build a generation key from the set of puuids — if unchanged, skip re-fetch
        puuids = tuple(sorted(s.get("puuid", "") for s in cs["slots"] if s.get("puuid")))
        if not puuids:
            return  # no resolvable players
        gen_id = hash(puuids)
        if gen_id == _cs_gen["id"]:
            return  # same player set, already fetching / fetched
        _cs_gen["id"] = gen_id

        # Cancel any in-flight fetch from a previous set
        if _cs_gen["task"] and not _cs_gen["task"].done():
            _cs_gen["task"].cancel()

        riot = _riot["client"]
        if not riot._enabled:
            return

        logger.info("Champ select detected %d players with PUUIDs — starting Riot API lookups",
                    len(puuids))

        async def _do_fetch():
            players = []
            for s in cs["slots"]:
                puuid = s.get("puuid", "")
                if puuid:
                    players.append({
                        "puuid": puuid,
                        "summoner_id": s.get("summoner_id", ""),
                        "champion_id": s.get("champion_id", 0),
                    })

            async def _on_ready(puuid, card):
                _player_stats[puuid] = card
                # Push incremental update to all connected clients
                await broadcast({
                    "type": "player_stats",
                    "puuid": puuid,
                    "stats": card,
                })

            try:
                await riot.fetch_all_players(players, on_player_ready=_on_ready)
                logger.info("Riot API lookups complete for %d players", len(players))
            except asyncio.CancelledError:
                logger.info("Riot API fetch cancelled (champ select changed)")
            except Exception:
                logger.exception("Riot API bulk fetch failed")

        _cs_gen["task"] = asyncio.create_task(_do_fetch())

    # Monkey-patch the LCU state callback to also run our hook.
    _original_on_state = lcu._on_state

    async def _hooked_on_state(patch, event_text=None):
        await _original_on_state(patch, event_text)
        try:
            await _on_lcu_patch_hook(patch)
        except Exception:
            logger.exception("riot api hook failed")

    lcu._on_state = _hooked_on_state

    @app.on_event("startup")
    async def _startup() -> None:
        await lcu.start()

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        await lcu.stop()

    # ---- static PWA -------------------------------------------------------
    app.mount("/icons", StaticFiles(directory=os.path.join(static_dir, "icons")), name="icons")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(os.path.join(static_dir, "index.html"))

    @app.get("/app.css")
    async def css() -> FileResponse:
        return FileResponse(os.path.join(static_dir, "app.css"))

    @app.get("/app.js")
    async def js() -> FileResponse:
        return FileResponse(os.path.join(static_dir, "app.js"))

    @app.get("/manifest.json")
    async def manifest() -> FileResponse:
        return FileResponse(os.path.join(static_dir, "manifest.json"))

    @app.get("/sw.js")
    async def sw() -> FileResponse:
        return FileResponse(os.path.join(static_dir, "sw.js"))

    # ---- pairing ----------------------------------------------------------
    @app.post("/api/pair")
    async def pair(body: dict = Body(...)) -> JSONResponse:
        pin = str(body.get("pin", "")).strip()
        device = str(body.get("device", "unknown"))[:120]
        if not handle.store.consume_pin(pin):
            raise HTTPException(status_code=401, detail="PIN inválido o caducado.")
        token = handle.store.new_token(device)
        import platform
        return JSONResponse({"token": token, "pc_name": platform.node() or handle.ip})

    # Local-only token: the Chrome desktop panel on the SAME machine as the server skips the
    # QR/PIN flow entirely. We only trust connections coming from 127.0.0.1 / ::1 / localhost;
    # anything else gets 403. This is what the desktop sub-app uses on startup.
    from fastapi import Request
    @app.get("/api/local-token")
    async def local_token(request: Request) -> JSONResponse:
        host = (request.client.host if request.client else "") or ""
        if host not in ("127.0.0.1", "::1", "localhost"):
            logger.info("local-token refused: request host %r is not localhost", host)
            raise HTTPException(status_code=403, detail="Only available on the local machine.")
        token = handle.store.new_token("desktop-local")
        import platform
        return JSONResponse({"token": token, "pc_name": platform.node() or "desktop"})

    # ---- snapshot ---------------------------------------------------------
    @app.get("/api/status")
    async def status(token: Optional[str] = None) -> JSONResponse:
        if not handle.store.is_valid_token(token):
            raise HTTPException(status_code=401, detail="Token no válido.")
        return JSONResponse(lcu.state)

    # ---- Champion & item catalog + icon proxy ------------------------------------------------
    _cdragon_cache: dict = {"catalog": None, "icons": {}}
    _item_cache: dict = {"catalog": None, "icons": {}, "ddragon_ver": None}
    CDRAGON_BASE = "https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/v1"
    DDRAGON_VERSIONS = "https://ddragon.leagueoflegends.com/api/versions.json"

    async def _ddragon_version() -> str:
        """Get the latest Data Dragon version (cached)."""
        if _item_cache["ddragon_ver"]:
            return _item_cache["ddragon_ver"]
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(DDRAGON_VERSIONS)
                if r.status_code == 200:
                    versions = r.json()
                    _item_cache["ddragon_ver"] = versions[0]
                    return versions[0]
        except Exception:
            logger.exception("Could not fetch DDragon versions")
        return "14.24.1"  # hardcoded fallback

    @app.get("/api/champions")
    async def champions(token: Optional[str] = None) -> JSONResponse:
        if not handle.store.is_valid_token(token):
            raise HTTPException(status_code=401)
        if _cdragon_cache["catalog"] is None:
            try:
                import httpx
                async with httpx.AsyncClient(timeout=10) as c:
                    r = await c.get(CDRAGON_BASE + "/champion-summary.json")
                    if r.status_code == 200:
                        _cdragon_cache["catalog"] = r.json()
            except Exception:
                logger.exception("Could not fetch champion catalog from Community Dragon")
        return JSONResponse(_cdragon_cache["catalog"] or [])

    @app.get("/api/champ-icon/{champ_id}")
    async def champ_icon(champ_id: int, token: Optional[str] = None):
        if not handle.store.is_valid_token(token):
            raise HTTPException(status_code=401)
        if champ_id in _cdragon_cache["icons"]:
            from fastapi.responses import Response
            return Response(content=_cdragon_cache["icons"][champ_id], media_type="image/png")
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(f"{CDRAGON_BASE}/champion-icons/{champ_id}.png")
                if r.status_code == 200:
                    _cdragon_cache["icons"][champ_id] = r.content
                    from fastapi.responses import Response
                    return Response(content=r.content, media_type="image/png")
        except Exception:
            logger.exception("Could not fetch champion icon %s", champ_id)
        raise HTTPException(status_code=404)

    # ---- Item catalog + icon proxy (CDragon primary for catalog; DDragon + CDragon for icons) ----
    CDRAGON_ASSETS = "https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default"

    @app.get("/api/items")
    async def items(token: Optional[str] = None) -> JSONResponse:
        """Return {id: {name, gold}} for every item. Uses CDragon (has ALL items incl. jungle
        starters, special items, etc.) as primary, with DDragon as fallback."""
        if not handle.store.is_valid_token(token):
            raise HTTPException(status_code=401)
        if _item_cache["catalog"] is None:
            slim: dict = {}
            # 1) Try CDragon first — it has every item including special ones
            try:
                import httpx
                async with httpx.AsyncClient(timeout=15) as c:
                    r = await c.get(CDRAGON_BASE + "/items.json")
                    if r.status_code == 200:
                        arr = r.json()
                        icon_paths = {}
                        for info in arr:
                            iid = str(info.get("id", 0))
                            if iid == "0":
                                continue
                            slim[iid] = {
                                "name": info.get("name", ""),
                                "gold": info.get("priceTotal", 0),
                            }
                            # Store icon paths for CDragon icon fallback
                            icon_path = info.get("iconPath", "")
                            if icon_path:
                                icon_paths[iid] = icon_path
                        _item_cache["cdragon_icon_paths"] = icon_paths
            except Exception:
                logger.exception("Could not fetch item catalog from Community Dragon")
            # 2) Fill in from DDragon if CDragon didn't work
            if not slim:
                try:
                    import httpx
                    ver = await _ddragon_version()
                    url = f"https://ddragon.leagueoflegends.com/cdn/{ver}/data/en_US/item.json"
                    async with httpx.AsyncClient(timeout=15) as c:
                        r = await c.get(url)
                        if r.status_code == 200:
                            raw = r.json().get("data", {})
                            for item_id, info in raw.items():
                                slim[item_id] = {
                                    "name": info.get("name", ""),
                                    "gold": info.get("gold", {}).get("total", 0),
                                }
                except Exception:
                    logger.exception("Could not fetch item catalog from Data Dragon")
            if slim:
                _item_cache["catalog"] = slim
        return JSONResponse(_item_cache["catalog"] or {})

    @app.get("/api/item-icon/{item_id}")
    async def item_icon(item_id: int, token: Optional[str] = None):
        """Proxy an item icon. Tries DDragon first (clean square icons), falls back to CDragon
        (has icons for ALL items including jungle starters, special items, etc.)."""
        if not handle.store.is_valid_token(token):
            raise HTTPException(status_code=401)
        if item_id in _item_cache["icons"]:
            from fastapi.responses import Response
            return Response(content=_item_cache["icons"][item_id], media_type="image/png")
        import httpx
        # 1) Try DDragon (deterministic URL, clean icons)
        try:
            ver = await _ddragon_version()
            url = f"https://ddragon.leagueoflegends.com/cdn/{ver}/img/item/{item_id}.png"
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(url)
                if r.status_code == 200:
                    _item_cache["icons"][item_id] = r.content
                    from fastapi.responses import Response
                    return Response(content=r.content, media_type="image/png")
        except Exception:
            pass
        # 2) Fallback: CDragon (transform iconPath → CDragon URL)
        icon_paths = _item_cache.get("cdragon_icon_paths", {})
        raw_path = icon_paths.get(str(item_id), "")
        if raw_path:
            # "/lol-game-data/assets/ASSETS/Items/Icons2D/Foo.png"
            # → "https://raw.communitydragon.org/.../assets/items/icons2d/foo.png"
            suffix = raw_path.split("/assets/", 1)[-1].lower() if "/assets/" in raw_path else ""
            if suffix:
                cdr_url = f"{CDRAGON_ASSETS}/assets/{suffix}"
                try:
                    async with httpx.AsyncClient(timeout=10) as c:
                        r = await c.get(cdr_url)
                        if r.status_code == 200:
                            _item_cache["icons"][item_id] = r.content
                            from fastapi.responses import Response
                            return Response(content=r.content, media_type="image/png")
                except Exception:
                    logger.exception("Could not fetch item icon %s from CDragon", item_id)
        raise HTTPException(status_code=404)

    # ---- Riot API config + player stats --------------------------------------
    @app.get("/api/riot-config")
    async def get_riot_config(token: Optional[str] = None) -> JSONResponse:
        if not handle.store.is_valid_token(token):
            raise HTTPException(status_code=401)
        c = resolve_riot_config(handle.data_dir)
        # Never send the key (or a mask of it) to the client: only the state.
        return JSONResponse({"mode": c["mode"], "proxy_url": c["proxy_url"], "platform": c["platform"],
                             "region": c["region"], "api_key_set": c["mode"] == "key"})

    @app.post("/api/riot-config")
    async def set_riot_config(body: dict = Body(...), token: Optional[str] = None) -> JSONResponse:
        """Update the Riot API config (optional local key, platform, region). The proxy URL lives in settings.json."""
        if not handle.store.is_valid_token(token):
            raise HTTPException(status_code=401)
        cfg = load_riot_config(handle.data_dir)
        if "platform" in body:
            cfg["platform"] = str(body["platform"]).strip().lower()
        if "region" in body:
            cfg["region"] = str(body["region"]).strip().lower()
        ok = save_riot_config(handle.data_dir, cfg)
        if ok and "api_key" in body:
            key = str(body["api_key"]).strip()
            if key and not is_valid_api_key(key):
                raise HTTPException(status_code=400, detail="Formato de API Key no válido.")
            ok = store_api_key(handle.data_dir, key)
        if ok:
            _riot["client"] = _new_riot_client()      # hot-swap
            _player_stats.clear()
            return JSONResponse({"ok": True})
        raise HTTPException(status_code=500, detail="No se pudo guardar la configuración.")

    @app.get("/api/player-stats")
    async def get_all_player_stats(token: Optional[str] = None) -> JSONResponse:
        """Return all cached player stats for the current champ select."""
        if not handle.store.is_valid_token(token):
            raise HTTPException(status_code=401)
        return JSONResponse({"stats": _player_stats, "api_enabled": _riot["client"]._enabled})

    # ---- WebSocket --------------------------------------------------------
    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        token = ws.query_params.get("token")
        if not handle.store.is_valid_token(token):
            await ws.close(code=4001)
            return
        await ws.accept()
        clients.add(ws)
        # Push snapshot right away, including any cached player stats
        try:
            snapshot = {"type": "snapshot", "state": lcu.state}
            if _player_stats:
                snapshot["player_stats"] = _player_stats
            await ws.send_text(json.dumps(snapshot))
            while True:
                msg = await ws.receive_text()
                try:
                    data = json.loads(msg)
                except ValueError:
                    continue
                kind = data.get("type")
                if kind == "action":
                    action = data.get("kind") or ""
                    if action not in _ALLOWED_ACTIONS:
                        logger.info("blocked unsupported remote command %r", action)
                        continue
                    await lcu.dispatch(action, data.get("payload") or {})
                elif kind == "ping":
                    await ws.send_text(json.dumps({"type": "pong"}))
        except WebSocketDisconnect:
            pass
        finally:
            clients.discard(ws)

    return app


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------
def start_server(data_dir: str, mock: bool = False, port: int = 8787,
                 tracker_only: bool = False, token_crypto=None) -> ServerHandle:
    """Start the mobile server on a background thread and return a handle."""
    logger.info("Mobile companion server %s starting (mock=%s, port=%s, tracker_only=%s)",
                APP_VERSION, mock, port, tracker_only)
    store = PairingStore(data_dir, crypto=token_crypto)   # None -> pairings are kept in memory only
    handle = ServerHandle(store, data_dir, mock=mock, port=port, tracker_only=tracker_only)
    handle.new_pin()
    handle.start()
    return handle
