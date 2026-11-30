"""
desktop_ui/bridge.py - API expuesta a JavaScript (window.pywebview.api) para AetherClient.

DesktopAPI      -> ventana principal (cuentas, tracker, tier list, ajustes).
ChampSelectAPI  -> ventana flotante de champ select.

Todo el estado y la logica viven en el "core" (aetherclient.py, pasado por inyeccion), en
tracker_core.py, lcu_service.py y ai_score.py. Este modulo solo traduce llamadas JS -> core y devuelve
diccionarios JSON.

Reglas de seguridad:
  * Los servicios van en atributos con prefijo "_": pywebview solo expone los metodos y atributos
    publicos, asi que JS nunca ve ni el core, ni las claves, ni el `puuid`.
  * Ninguna respuesta incluye contrasenas (ni la maestra ni las de las cuentas) ni `puuid`; nada de eso
    se escribe en autologger.log (los errores se registran con logging.exception, que pasa por el
    SensitiveLogFilter del core).
  * enable_remote solo cambia desde set_setting("enable_remote", ...) por accion explicita del usuario.
"""

import base64
import bisect
import functools
import json
import logging
import math
import os
import re
import shutil
import threading
import time
import urllib.parse
import urllib.request
import webbrowser

import autostart
import builds_updater
import paths as app_paths
import tracker_core as TC
import tray as tray_mod
from ai_score import compute_ai_score

logger = logging.getLogger("autologger.desktop")

DISCORD_URL = "https://discord.gg/cDp6xd2vuY"
BUG_REPORT_URL = "https://docs.google.com/forms/d/e/1FAIpQLSe5qzwIRVfoSLRkiunNdLlSDDlMN26PHQ5jd3KEBQoKti_cXA/viewform?usp=publish-editor"
_ALLOWED_HOSTS = {"discord.gg", "docs.google.com", "forms.gle", "forms.google.com"}
ROLES = ("TOP", "JUNGLE", "MID", "ADC", "SUPPORT")
_QUEUES = ("soloq", "flex")

# Tier List: fraccion acumulada (por tier_score, dentro de los campeones "en meta" de CADA rol) que cubre cada tier;
# el resto es D. Ver _score_tier_rows.
_TL_TIERS = (("S+", 0.04), ("S", 0.12), ("A", 0.28), ("B", 0.55), ("C", 0.80))
_TL_W_WR, _TL_W_PR = 0.7, 0.3     # pesos de los z-score (WR ajustado / PR) dentro del rol
_TL_PR_GATE_WR = 50.0             # el PR solo suma si el WR ajustado supera max(media del rol, este valor)
_ROLE_ALIASES = {
    "TOP": "TOP", "TOPLANE": "TOP", "TOP_LANE": "TOP",
    "JUNGLE": "JUNGLE", "JNG": "JUNGLE", "JG": "JUNGLE", "JUNGLER": "JUNGLE",
    "MID": "MID", "MIDDLE": "MID", "MIDLANE": "MID", "MID_LANE": "MID",
    "ADC": "ADC", "BOTTOM": "ADC", "BOT": "ADC", "BOT_LANE": "ADC", "CARRY": "ADC", "DUO_CARRY": "ADC", "MARKSMAN": "ADC",
    "SUPPORT": "SUPPORT", "SUP": "SUPPORT", "UTILITY": "SUPPORT", "SUPP": "SUPPORT", "DUO_SUPPORT": "SUPPORT",
}
_TL_MIN_GAMES = 60        # con "games" ESTIMADO (JSON sin ese campo): por debajo el dato es anecdotico -> D / Off-Meta
_TL_MIN_GAMES_REAL = 200  # con "games" REAL (scrape_builds.py): minimo de partidas en el rol para entrar en S+..C
_TL_MIN_GAMES_SHARE = 0.05  # ...y minimo como fraccion de la media de partidas de la linea (solo roles viables)
_TL_MIN_PRESENCE = 0.25   # percentil de PR dentro del rol por debajo del cual la presencia es marginal -> D / Off-Meta
_TL_PRIOR_GAMES = 100     # peso del prior: cuanto menor la muestra, mas se encoge el WR hacia el 50 %
_TL_WR_KEYS = ("win_rate", "winrate", "wr")
_TL_PR_KEYS = ("pick_rate", "pickrate", "pr")
_TL_GAMES_KEYS = ("games", "sample", "sample_size", "matches")

# Ajustes editables desde la UI: clave -> (tipo, parametros). Cualquier otra clave se rechaza.
_SETTINGS_SCHEMA = {
    "language": ("choice", ("es", "en")),
    "auto_open_client": ("bool", None),
    "input_method": ("choice", ("images", "keyboard")),
    "client_wait_seconds": ("int", (10, 180)),
    "timing_jitter": ("float", (0.0, 0.6)),
    "desktop_panel_auto": ("bool", None),
    "tracker_only_mode": ("bool", None),
    "enable_remote": ("bool", None),
    "mobile_port": ("int", (1024, 65535)),
    "mobile_demo": ("bool", None),
    "start_with_windows": ("bool", None),
    "flash_key": ("choice", ("D", "F")),
}


def _json_safe(value):
    """Garantiza que lo que sale hacia JS es JSON (sin objetos raros) y sin claves sensibles."""
    clean = json.loads(json.dumps(value, default=str))
    return _strip_sensitive(clean)


def _strip_sensitive(value):
    if isinstance(value, dict):
        return {k: _strip_sensitive(v) for k, v in value.items() if k not in ("puuid", "summoner_id")}
    if isinstance(value, list):
        return [_strip_sensitive(v) for v in value]
    return value


def _neutral(text):
    """La interfaz nunca muestra el nombre de la fuente de datos."""
    return re.sub(r"(?i)op\.?gg", "Meta", str(text or ""))


def _norm_role(value):
    """Cualquier variante de Riot/scraper ('MIDDLE', 'bottom', 'Utility', 'bot lane'...) -> TOP/JUNGLE/MID/ADC/SUPPORT, o None."""
    return _ROLE_ALIASES.get(re.sub(r"[\s\-]+", "_", str(value or "").strip().upper()))


def _to_float(value):
    """50.12 / '50,12%' -> 50.12. None si no es numerico (bool y NaN/inf incluidos)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(value))
    return float(m.group(0).replace(",", ".")) if m else None


def _build_stat(build, keys, tag):
    """% de una build: campo numerico (win_rate / pick_rate...) o 'WR: 50.12%' dentro de notes.
    Prefiere el primer valor > 0 (campo y luego notes); solo devuelve 0.0 si todos los origenes dicen 0."""
    found = [v for v in (_to_float(build.get(k)) for k in keys) if v is not None]
    m = re.search(r"(?<![A-Za-z])" + tag + r"\s*[:=]\s*(\d+(?:[.,]\d+)?)\s*%", str(build.get("notes") or ""))
    if m:
        found.append(float(m.group(1).replace(",", ".")))
    positive = [v for v in found if v > 0]
    return positive[0] if positive else (0.0 if found else None)


@functools.lru_cache(maxsize=4096)
def _min_games(wr):
    """Cota inferior de partidas: menor n tal que algun k/n redondea a ese WR con 2 decimales
    (54.55 % -> 6/11 -> 11). Solo discrimina bien muestras pequenas; para muestras grandes satura (~100-300)."""
    target = round(wr, 2)
    for n in range(1, 3001):
        k = round(wr * n / 100)
        if any(0 <= kk <= n and round(kk * 100 / n, 2) == target for kk in (k - 1, k, k + 1)):
            return n
    return 3000


def _score_tier_rows(rows):
    """Calcula (in situ) presence, tier_score, tier, off_meta y order sobre las filas de UN rol y las devuelve ordenadas.
    Todo es relativo al propio rol, asi las 5 lineas reparten los tiers igual aunque tengan distinto nº de campeones/WR medio:
    - presence: percentil de PR dentro del rol (0-1).
    - Off-Meta (tier D, siempre al final). Con "games" real: viable_role False, o games < _TL_MIN_GAMES_REAL,
      o games < _TL_MIN_GAMES_SHARE * media de partidas de la linea. Con games estimado: muestra < _TL_MIN_GAMES
      o presence < _TL_MIN_PRESENCE.
    - Grupo de referencia = filas en meta del rol. WR ajustado = media + (WR - media) * games/(games+prior).
    - tier_score = 0.7 * z(WR ajustado) + 0.3 * z(PR), z respecto al grupo de referencia y acotado a +-3.
      Si el WR ajustado no supera max(media del rol, _TL_PR_GATE_WR), el PR solo puede restar: una pick muy jugada pero perdedora no sube de tier.
    - Tier por posicion en el ranking del grupo: S+ 4 %, S 8 %, A 16 %, B 27 %, C 25 %, D 20 %."""
    n = len(rows)
    prs = sorted(r["pr"] for r in rows)
    real = [r["games"] for r in rows if r["games_exact"] and r["viable_role"] is not False]
    avg_games = sum(real) / len(real) if real else 0.0
    for r in rows:
        lo, hi = bisect.bisect_left(prs, r["pr"]), bisect.bisect_right(prs, r["pr"])
        r["presence"] = ((lo + hi - 1) / 2) / (n - 1) if n > 1 else 1.0
        if r["games_exact"]:
            r["low_sample"] = r["games"] < _TL_MIN_GAMES_REAL or r["games"] < _TL_MIN_GAMES_SHARE * avg_games
            r["off_meta"] = r["viable_role"] is False or r["low_sample"]
        else:
            r["low_sample"] = r["games"] < _TL_MIN_GAMES
            r["off_meta"] = r["low_sample"] or r["presence"] < _TL_MIN_PRESENCE
    ref = [r for r in rows if not r["off_meta"]]
    if len(ref) < 8:                       # rol casi vacio: no hay base estadistica, se usa todo el rol
        ref = rows

    def mean_sd(values, floor):
        mu = sum(values) / len(values)
        return mu, max(floor, math.sqrt(sum((v - mu) ** 2 for v in values) / len(values)))

    mu_wr, sd_wr = mean_sd([r["wr"] for r in ref], 0.5)
    mu_pr, sd_pr = mean_sd([r["pr"] for r in ref], 1.0)
    clip = lambda z: max(-3.0, min(3.0, z))
    for r in rows:
        conf = r["games"] / (r["games"] + _TL_PRIOR_GAMES)
        wr_adj = mu_wr + (r["wr"] - mu_wr) * conf
        z_wr, z_pr = clip((wr_adj - mu_wr) / sd_wr), clip((r["pr"] - mu_pr) / sd_pr)
        pr_term = z_pr if wr_adj >= max(mu_wr, _TL_PR_GATE_WR) else min(0.0, z_pr)
        r["tier_score"] = round(_TL_W_WR * z_wr + _TL_W_PR * pr_term, 3)
        r["presence"] = round(r["presence"], 3)
        r["tier"] = "D"
    ranked = sorted((r for r in rows if not r["off_meta"]) or rows, key=lambda r: (-r["tier_score"], -r["pr"], r["name"]))
    for i, r in enumerate(ranked):
        frac = (i + 0.5) / len(ranked)
        r["tier"] = "D" if r["off_meta"] else next((t for t, cut in _TL_TIERS if frac <= cut), "D")
    rows.sort(key=lambda r: (r["off_meta"], -r["tier_score"], -r["pr"], r["name"]))
    for i, r in enumerate(rows):
        r["order"] = i
    return rows


def _validate_url(url):
    """https y host de la lista permitida (Discord / Google Forms). Devuelve la URL limpia o None."""
    try:
        parsed = urllib.parse.urlparse((url or "").strip())
    except ValueError:
        return None
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in _ALLOWED_HOSTS:
        return None
    return parsed.geturl()


def _fail(error, **extra):
    return {"ok": False, "error": error, **extra}


GAME_WINDOW_CLASS = "RiotWindowClass"
WM_NCLBUTTONDOWN, HTCAPTION = 0x00A1, 2


def _game_window_exists():
    """Hay una ventana del juego (RiotWindowClass), tambien durante la pantalla de carga."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.FindWindowW.restype, user32.FindWindowW.argtypes = wintypes.HWND, [wintypes.LPCWSTR, wintypes.LPCWSTR]
        return bool(user32.FindWindowW(GAME_WINDOW_CLASS, None))
    except Exception:
        return False


def _window_handle(window):
    """HWND de una ventana pywebview (WinForms) o 0."""
    try:
        return int(window.native.Handle.ToInt64())
    except Exception:
        pass
    if os.name != "nt":
        return 0
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.FindWindowW.restype, user32.FindWindowW.argtypes = wintypes.HWND, [wintypes.LPCWSTR, wintypes.LPCWSTR]
        return int(user32.FindWindowW(None, getattr(window, "title", "")) or 0)
    except Exception:
        return 0


def _run_on_ui_thread(window, fn):
    """Ejecuta fn en el hilo de UI de una ventana WinForms (BeginInvoke). False si no se pudo encolar (el llamante la ejecuta
    directamente). fn nunca propaga excepciones al bucle de mensajes."""
    def safe():
        try:
            fn()
        except Exception:
            logger.debug("ui-thread call failed", exc_info=True)
    try:
        from System import Action
        window.native.BeginInvoke(Action(safe))
        return True
    except Exception:
        return False


def _native_window_drag(window, user32=None):
    """Arrastre de una ventana sin bordes en Windows: ReleaseCapture() + SendMessageW(hwnd, WM_NCLBUTTONDOWN, HTCAPTION, 0).
    Se ejecuta en el hilo de UI de la ventana (donde vive la captura del raton); si no se puede encolar, en el hilo actual.
    Funciona aunque la ventana haya perdido el foco: no depende del manejador de pywebview-drag-region."""
    if window is None:
        return False
    if user32 is None:
        if os.name != "nt":
            return False
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.SendMessageW.restype = wintypes.LPARAM
        user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    hwnd = _window_handle(window)
    if not hwnd:
        return False

    def drag():
        user32.ReleaseCapture()
        user32.SendMessageW(hwnd, WM_NCLBUTTONDOWN, HTCAPTION, 0)

    if not _run_on_ui_thread(window, drag):
        drag()
    return True


# =====================================================================================================
#  Datos estaticos compartidos (Data Dragon): version + mapa id -> key de campeon
# =====================================================================================================
def static_data():
    return {
        "ddragon": TC._get_ddragon_version(),
        "champions": {str(k): v for k, v in TC._get_champion_data().items()},
        "spells": {str(k): v for k, v in TC.SUMMONER_SPELL_NAMES.items()},
        "spell_names": {str(k): v for k, v in TC.SUMMONER_SPELL_DISPLAY.items()},
    }


class _AppTrackerAPI(TC.TrackerAPI):
    """TrackerAPI con datos en %APPDATA%\\AetherClient (config_dir) y el codigo de mobile/ importado del paquete (en el
    .exe no existe un mobile/riot_api.py en disco: va dentro del ejecutable). tracker_core.py queda intacto."""

    def _load_client(self):
        try:
            import importlib
            mod = importlib.import_module("mobile.riot_api")
        except ImportError:
            return super()._load_client()          # desarrollo sin paquete importable: carga por ruta de archivo
        try:
            # riot_proxy_url (settings.json) tiene prioridad; si no, la API Key local opcional; si no, sin cliente
            self._client = mod.build_client(self.config_dir)
            if self._client:
                logger.info("Tracker API client loaded (mode=%s, platform=%s)", self._client.mode, self._client.platform)
            else:
                logger.warning("No Riot proxy URL or API key configured")
        except Exception:
            logger.exception("Could not load riot_api module")


# =====================================================================================================
#  Ventana principal
# =====================================================================================================
class DesktopAPI:
    def __init__(self, core):
        self._core = core
        self._window = None
        self._tracker = None
        self._tracker_lock = threading.Lock()
        self._tierlist = {"mtime": None, "data": None}
        self._conn = {"t": 0.0, "riot": False}
        self._champ_window = None
        self._champ_lock = threading.Lock()
        self._stop = threading.Event()
        self._last_phase = None
        self._hidden_by_phase = False     # la ventana principal esta oculta por champ select / partida (hide() propio)
        self._cs_suppressed = False       # el usuario cerro el panel de champ select a mano: no volver a ocultar en esta cola
        self._login_watch = None
        self._quitting = False            # True = salida real (bandeja "Salir completamente", Borrar todo): la X ya no oculta
        self._tray = None                 # tray.TrayIcon (None si pystray no esta disponible)
        self._updater = builds_updater.BuildsUpdater(
            app_paths.user_path("champion_builds.json"),
            on_reloaded=self._on_builds_reloaded, on_notice=self._on_updater_notice)

    # ---- ciclo de vida (lo usa desktop_ui/__init__.py; el prefijo "_" lo oculta a JS) ------------------
    def _attach(self, window):
        self._window = window
        self._core.ui_hooks["hide"] = self._hide_main
        self._core.ui_hooks["show"] = self._show_main
        autostart.sync(bool(self._core.settings.get("start_with_windows", False)))
        if tray_mod.available():
            self._tray = tray_mod.TrayIcon(self._restore_from_tray, self._check_patch_from_tray, self._quit)
            if not self._tray.start():
                self._tray = None
        try:
            window.events.closing += self._on_closing         # X / Alt+F4: ocultar en la bandeja en lugar de cerrar
        except Exception:
            logger.debug("closing event not available", exc_info=True)
        self._updater.start_startup_check()                   # 5 s despues de arrancar: parche nuevo -> actualiza en segundo plano

    # ---- bandeja del sistema ---------------------------------------------------------------------------------
    def _on_closing(self):
        """Evento 'closing' de pywebview: devolver False cancela el cierre. Con bandeja activa solo se oculta."""
        if self._quitting or self._tray is None:
            return True
        self._to_tray()
        return False

    def _to_tray(self):
        try:
            self._window.hide()
        except Exception:
            logger.debug("could not hide main window to tray", exc_info=True)

    def _restore_from_tray(self):
        try:
            self._window.show()
            self._window.restore()
            from desktop_ui import apply_window_icon
            apply_window_icon(self._window)
        except Exception:
            logger.debug("could not restore main window from tray", exc_info=True)

    def _check_patch_from_tray(self):
        self._updater.check_async(manual=True, force=False)

    def _on_updater_notice(self, text, kind="info"):
        if self._tray is not None:
            self._tray.notify(text)

    def _on_builds_reloaded(self):
        """Tras sustituir champion_builds.json: descarta lo cacheado en memoria (se relee en la siguiente consulta)."""
        self._tierlist.update(mtime=None, data=None)
        try:
            import mobile.lcu as _mobile_lcu
            _mobile_lcu._builds_cache.update(data=None)
        except Exception:
            logger.debug("lcu builds cache not reset", exc_info=True)

    def _quit(self):
        """Salida real de la aplicacion (cierra tambien la bandeja)."""
        self._quitting = True
        self._shutdown()
        try:
            for w in list(__import__("webview").windows):
                w.destroy()
        except Exception:
            pass

    def _hide_main(self):
        try:
            self._window.minimize()
        except Exception:
            logger.debug("could not minimize main window")

    def _show_main(self):
        try:
            self._window.show()
            self._window.restore()
        except Exception:
            logger.debug("could not restore main window")

    def _shutdown(self):
        self._stop.set()
        self._updater.cancel()
        if self._tray is not None:
            self._tray.stop()
        try:
            self._core.stop_mobile_server()
        except Exception:
            pass
        self._core.stop_lcu_service()

    # ---- arranque ---------------------------------------------------------------------------------------
    def bootstrap(self):
        core = self._core
        status = core.vault_status()
        if status == "windows":                       # DPAPI: sin contrasena, se abre solo
            status = "unlocked" if core.unlock_with_windows() else "windows_failed"
        return {
            "ok": True,
            "version": core.APP_VERSION,
            "vault": status,
            "windows_protection": bool(core.windows_protection_available()),
            "min_password": core.MIN_PASSWORD_LENGTH,
            "legacy_file": os.path.exists(core.ACCOUNTS_FILE),
            "games": list((core.games or {}).keys()),
            "platforms": [{"id": p, "label": TC.PLATFORM_DISPLAY.get(p, p.upper())} for p in TC.PLATFORMS],
            "discord": DISCORD_URL,
            "settings": self._settings_view(),
        }

    def get_static(self):
        try:
            return {"ok": True, **static_data()}
        except Exception:
            logger.exception("static data failed")
            return _fail("static")

    # ---- boveda / contrasena maestra ----------------------------------------------------------------
    def unlock(self, password):
        core = self._core
        try:
            if core.unlock_with_password(password or ""):
                return {"ok": True}
            return _fail("wrong_password")
        except Exception:
            logger.exception("unlock failed")
            return _fail("unlock_failed")

    def retry_windows_unlock(self):
        return {"ok": bool(self._core.unlock_with_windows())}

    def setup_vault(self, mode, password=None):
        core = self._core
        if mode not in ("password", "windows") or (mode == "windows" and not core.windows_protection_available()):
            return _fail("bad_mode")
        if mode == "password":
            err = core.validate_master_password(password)
            if err:
                return _fail(err, message=core.tr(err, min=core.MIN_PASSWORD_LENGTH))
        try:
            migrated = core.setup_protection(mode, password)
            return {"ok": True, "migrated_legacy": bool(migrated)}
        except Exception as e:
            logger.exception("setup failed")
            return _fail("setup_failed", message=type(e).__name__)

    def remove_legacy_accounts(self):
        try:
            self._core.remove_legacy_accounts()
            return {"ok": True}
        except OSError:
            return _fail("remove_failed")

    def change_protection(self, mode, password=None, repeat=None):
        """Cambiar la contrasena maestra o pasar de DPAPI a contrasena (mode='password') / a DPAPI ('windows')."""
        core = self._core
        if mode == "password":
            if password != repeat:
                return _fail("pw_mismatch", message=core.tr("pw_mismatch"))
            err = core.validate_master_password(password)
            if err:
                return _fail(err, message=core.tr(err, min=core.MIN_PASSWORD_LENGTH))
        elif mode != "windows" or not core.windows_protection_available():
            return _fail("bad_mode")
        try:
            core.switch_protection(mode, password)
            core.notify("protect_changed")
            return {"ok": True, "mode": mode}
        except Exception as e:
            logger.exception("protection change failed")
            return _fail("protect_failed", message=type(e).__name__)

    # ---- cuentas ---------------------------------------------------------------------------------------
    def get_accounts(self):
        """Lista para pintar: NUNCA incluye contrasenas."""
        core = self._core
        return {
            "ok": True,
            "accounts": [{"name": n, "username": a.get("username", ""), "game": a.get("game", "")}
                         for n, a in core.accounts.items()],
            "protection": core._store["mode"],
            "games": list((core.games or {}).keys()),
        }

    def save_account(self, old_name, name, username, password, game):
        core = self._core
        old_name = old_name or None
        if game and game not in (core.games or {}):
            game = ""
        if old_name and not (password or "").strip() and old_name in core.accounts:
            password = core.accounts[old_name]["password"]          # campo vacio al editar = conservar
        core.register_log_secret(password)
        err = core.upsert_account(name, username, password, game, old_name)
        if err:
            return _fail(err, message=core.tr(err))
        core.set_status(core.tr("account_saved", name=name.strip()))
        return {"ok": True}

    def delete_account(self, name):
        core = self._core
        if core.remove_account(name):
            core.set_status(core.tr("account_deleted", name=name))
            return {"ok": True}
        return _fail("not_found")

    def start_login(self, name):
        core = self._core
        creds = core.accounts.get(name)
        if not creds:
            return _fail("not_found")
        if core.tracker_only_blocked():
            return _fail("tracker_only", message=core.status_state["text"])
        if core.login_busy.is_set():
            core.notify("login_running")
            return _fail("busy", message=core.status_state["text"])
        self._hide_main()                           # la ventana de Riot debe quedar libre para los clics
        threading.Thread(target=self._login_thread, args=(dict(creds),), daemon=True, name="ui-login").start()
        return {"ok": True}

    def _login_thread(self, creds):
        core = self._core
        try:
            core.start_login(creds)
            while core.login_busy.is_set():
                time.sleep(0.3)
        except Exception:
            logger.exception("login failed")
            core.notify("login_cancelled")
        finally:
            self._show_main()

    def cancel_login(self):
        self._core.cancel_login()
        return {"ok": True}

    def open_riot_client(self):
        threading.Thread(target=self._core.open_riot_client, daemon=True, name="ui-open-client").start()
        return {"ok": True}

    # ---- estado global (barra superior) --------------------------------------------------------------
    def get_status(self):
        core = self._core
        now = time.time()
        if now - self._conn["t"] > 4.0:             # el escaneo de procesos no hace falta cada 1 s
            try:
                self._conn["riot"] = bool(core.riot_client_running())
            except Exception:
                self._conn["riot"] = False
            self._conn["t"] = now
        service = core.lcu_state.get("service")
        phase = None
        if service is not None:
            try:
                phase = service.phase()
            except Exception:
                phase = None
        return {
            "ok": True,
            "text": core.status_state["text"],
            "seq": core.status_state["seq"],
            "busy": core.login_busy.is_set(),
            "cancellable": bool(core.cancel_ui_state["active"]),
            "cancelling": core.cancel_event.is_set(),
            "tracker_only": bool(core.settings.get("tracker_only_mode", False)),
            "riot_running": self._conn["riot"],
            "lcu_started": service is not None,
            "phase": phase,
            "protection": core._store["mode"],
            "builds_update": self._updater.state(),
        }

    # ---- tracker -------------------------------------------------------------------------------------
    def _tracker_api(self):
        with self._tracker_lock:
            if self._tracker is None:
                self._tracker = _AppTrackerAPI(app_paths.user_dir())
            return self._tracker

    def search_player(self, riot_id, platform=None, force_refresh=False):
        """Bloqueante (cache -> LCU -> API de Riot); pywebview la ejecuta en su propio hilo."""
        riot_id = (riot_id or "").strip()
        platform = platform if platform in TC.PLATFORMS else None
        name, _, tag = riot_id.partition("#")
        name, tag = name.strip(), tag.strip()
        if not name:
            return _fail("empty")
        if not tag:
            tag = (platform or "euw1").upper()
        try:
            api = self._tracker_api()
            data = api.search_player(name, tag, platform=platform, match_count=20,
                                     force_refresh=bool(force_refresh))
        except Exception:
            logger.exception("tracker search failed")
            return _fail("search_failed")
        if not data:
            if api.api_mode == "none":
                return _fail("no_api", message="Tracker sin origen de datos: configura la URL del proxy o una API Key local en Ajustes.")
            if api.api_error:
                return _fail("api_error", reason=api.api_error)
            return _fail("not_found")
        return {"ok": True, **self._player_view(data)}

    def _player_view(self, data):
        riot_id = data.get("riot_id") or {}
        matches = []
        for m in data.get("extended_matches") or []:
            matches.append(self._match_view(m))
        phash = data.get("player_hash", "")
        return _json_safe({
            "profile": {"name": riot_id.get("game_name", ""), "tag": riot_id.get("tag_line", ""),
                        "level": data.get("summoner_level", 0), "icon_id": data.get("profile_icon_id", 0)},
            "ranked": data.get("ranked") or {},
            "masteries": [{"champion_id": x.get("championId", 0), "level": x.get("championLevel", 0),
                           "points": x.get("championPoints", 0)} for x in (data.get("top_masteries") or [])[:7]],
            "matches": matches,
            "source": data.get("_source", ""),
            "age_min": int((data.get("_age") or 0) // 60),
            "player_hash": phash,
            "lp": {q: (self._tracker_api().get_lp_series(phash, q, 7) if phash else []) for q in _QUEUES},
        })

    @staticmethod
    def _match_view(m):
        k, d, a = int(m.get("kills", 0)), int(m.get("deaths", 0)), int(m.get("assists", 0))
        dur = int(m.get("duration", 0) or 0)
        cs = int(m.get("cs", 0))
        lane = m.get("lane") or TC.normalize_lane(m.get("position"))
        try:
            ai = compute_ai_score(m, dur, lane)
        except Exception:
            ai = {"score": None, "grade": ""}
        return {
            "champion_id": m.get("champion_id", 0),
            "champion": m.get("champion_name", ""),
            "win": bool(m.get("win")),
            "kills": k, "deaths": d, "assists": a,
            "kda": round((k + a) / max(d, 1), 2),
            "cs": cs,
            "cs_min": round(cs / (dur / 60), 1) if dur >= 60 else 0.0,
            "items": [int(i or 0) for i in (m.get("items") or [])][:7],
            "queue": m.get("queue", "other"),
            "lane": lane,
            "duration": dur,
            "created": m.get("game_creation", 0),
            "score": ai.get("score"),
            "grade": ai.get("grade", ""),
        }

    def get_lp_series(self, player_hash, queue="soloq", days=7):
        if queue not in _QUEUES:
            return _fail("bad_queue")
        try:
            days = max(1, min(int(days), 30))
            return {"ok": True, "series": _json_safe(self._tracker_api().get_lp_series(player_hash or "", queue, days))}
        except Exception:
            logger.exception("lp series failed")
            return _fail("lp_failed")

    # ---- tier list -----------------------------------------------------------------------------------
    def _builds_file(self):
        path = app_paths.user_path("champion_builds.json")
        if not os.path.exists(path):
            path = app_paths.resource_path("champion_builds.json")      # solo lectura: nunca se escribe en _MEIPASS
        return path

    def _load_builds(self):
        path = self._builds_file()
        mtime = os.path.getmtime(path)
        if self._tierlist["mtime"] != mtime:
            with open(path, "r", encoding="utf-8") as f:
                self._tierlist.update(mtime=mtime, data=json.load(f))
        return self._tierlist["data"]

    def get_tierlist(self, role="MID", min_pr=0.0):
        role = _norm_role(role)
        if role not in ROLES:
            return _fail("bad_role")
        try:
            data = self._load_builds()
        except (OSError, ValueError):
            return _fail("no_data")
        try:
            min_pr = max(0.0, float(min_pr))
        except (TypeError, ValueError):
            min_pr = 0.0
        rows = []
        for cid, champ in (data.get("champions") or {}).items():
            # Una sola entrada por (campeon, rol): solo "most_played"; "highest_winrate" nunca entra en la Tier List.
            best = None
            for b in champ.get("builds") or []:
                if _norm_role(b.get("role")) != role or (b.get("build_type") or "most_played") != "most_played":
                    continue
                wr, pr = _build_stat(b, _TL_WR_KEYS, "WR"), _build_stat(b, _TL_PR_KEYS, "PR")
                if wr is not None and pr is not None and (best is None or pr > best[2]):
                    best = (b, wr, pr)
            if best is None:
                continue
            b, wr, pr = best
            games = next((g for g in (_to_float(b.get(k)) for k in _TL_GAMES_KEYS) if g and g > 0), None)
            viable = b.get("viable_role")
            rows.append({"champion_id": int(cid), "name": champ.get("name", ""), "archetype": b.get("archetype", ""),
                         "wr": wr, "pr": pr, "games": int(games) if games else _min_games(wr), "games_exact": games is not None,
                         "viable_role": viable if isinstance(viable, bool) else None})
        # El tier se calcula sobre todo el rol; min_pr solo recorta lo que se devuelve.
        rows = [r for r in _score_tier_rows(rows) if r["pr"] >= min_pr]
        return {"ok": True, "role": role, "rows": rows, "patch": _neutral(data.get("patch")),
                "updated": _neutral(data.get("updated"))}

    # ---- ajustes -------------------------------------------------------------------------------------
    def _settings_view(self):
        core = self._core
        s = core.settings
        view = {k: s.get(k) for k in _SETTINGS_SCHEMA}
        view["enable_remote"] = bool(s.get("enable_remote", False))
        view["tracker_only_mode"] = bool(s.get("tracker_only_mode", False))
        view["start_with_windows"] = autostart.is_enabled()          # estado real del registro
        view["flash_key"] = s.get("flash_key") if s.get("flash_key") in ("D", "F") else "D"
        view["riot_proxy_url"] = s.get("riot_proxy_url") if isinstance(s.get("riot_proxy_url"), str) else ""
        view["tray_available"] = self._tray is not None
        return view

    def get_settings(self):
        core = self._core
        client = None
        try:
            client = core.riot_client_path()
        except Exception:
            pass
        return {
            "ok": True, "settings": self._settings_view(), "version": core.APP_VERSION,
            "protection": core._store["mode"], "windows_protection": bool(core.windows_protection_available()),
            "client_path": client or "", "erase_word": core.tr("erase_word"),
            "mobile": self._mobile_info(include_qr=True),
        }

    def set_setting(self, key, value):
        core = self._core
        spec = _SETTINGS_SCHEMA.get(key)
        if spec is None:
            return _fail("unknown_setting")
        kind, param = spec
        try:
            if kind == "bool":
                if not isinstance(value, bool):
                    return _fail("bad_value")
            elif kind == "choice":
                if value not in param:
                    return _fail("bad_value")
            elif kind == "int":
                value = int(value)
                if not param[0] <= value <= param[1]:
                    return _fail("bad_value")
            elif kind == "float":
                value = float(value)
                if not param[0] <= value <= param[1]:
                    return _fail("bad_value")
            elif kind == "url":
                value = (value or "").strip()
                if value and _validate_url(value) is None:
                    return _fail("bad_url")
        except (TypeError, ValueError):
            return _fail("bad_value")

        if key == "enable_remote":
            return self._set_remote(value)
        if key == "start_with_windows":
            if not autostart.set_enabled(value):
                return _fail("autostart_failed", message="No se pudo cambiar el inicio con Windows.")
        core.settings[key] = value
        core.save_settings()
        if key == "tracker_only_mode":
            handle = core.mobile_state.get("handle")
            if handle is not None:
                handle.tracker_only = value
        elif key == "mobile_demo" and core.mobile_server_running():
            core.stop_mobile_server()
            core.start_mobile_server(silent=True)
        elif key == "desktop_panel_auto" and not value:
            self._close_champ_window()
        return {"ok": True, "settings": self._settings_view()}

    def _set_remote(self, enabled):
        core = self._core
        if not enabled:
            core.settings["enable_remote"] = False
            core.save_settings()
            core.stop_mobile_server()
            return {"ok": True, "settings": self._settings_view(), "mobile": self._mobile_info(include_qr=False)}
        core.settings["enable_remote"] = True          # opt-in explicito desde Ajustes
        core.save_settings()
        try:
            handle = core.start_mobile_server(silent=True)
        except Exception:
            logger.exception("mobile server start failed")
            handle = None
        if handle is None:
            core.settings["enable_remote"] = False
            core.save_settings()
            return _fail("remote_failed", message=core.tr("mobile_missing_deps"))
        return {"ok": True, "settings": self._settings_view(), "mobile": self._mobile_info(include_qr=True)}

    def _mobile_info(self, include_qr):
        core = self._core
        handle = core.mobile_state.get("handle")
        if handle is None:
            return {"running": False}
        info = {"running": True, "url": f"http://{handle.ip}:{handle.port}", "pin": getattr(handle, "pin", "") or "",
                # sin IP de red local (solo 127.x) el QR no serviria al movil: la UI lo sustituye por un aviso
                "lan_ok": not str(handle.ip).startswith("127.")}
        try:
            info["devices"] = len(handle.store.paired_devices())
        except Exception:
            info["devices"] = 0
        if include_qr and getattr(handle, "qr_png_bytes", None):
            info["qr"] = "data:image/png;base64," + base64.b64encode(handle.qr_png_bytes).decode("ascii")
        return info

    def get_mobile_info(self):
        return {"ok": True, "mobile": self._mobile_info(include_qr=True)}

    def open_mobile_url(self):
        """Abre en el navegador del PC la URL del servidor movil (la del propio servidor; no admite otra)."""
        handle = self._core.mobile_state.get("handle")
        if handle is None:
            return _fail("not_running")
        webbrowser.open(f"http://{handle.ip}:{handle.port}")
        return {"ok": True}

    def mobile_new_pin(self):
        self._core.refresh_mobile_pin()
        return {"ok": True, "mobile": self._mobile_info(include_qr=True)}

    def mobile_revoke(self):
        core = self._core
        handle = core.mobile_state.get("handle")
        try:
            store = handle.store if handle else None
            if store is None:
                if core._mobile_module() is None:
                    return _fail("remote_missing")
                from mobile.pairing import PairingStore
                store = PairingStore(os.path.abspath("."), crypto=core.mobile_token_crypto())
            store.revoke_all()
            core.notify("mobile_devices_cleared")
            return {"ok": True}
        except Exception:
            logger.exception("revoke failed")
            return _fail("revoke_failed")

    # ---- origen de datos del Tracker: Proxy Backend (riot_proxy_url) o API Key local (avanzado) -----------
    @staticmethod
    def _riot_module():
        import importlib
        try:
            return importlib.import_module("mobile.riot_api")
        except ImportError:
            return None

    def _reload_tracker_client(self):
        with self._tracker_lock:
            tracker = self._tracker
        if tracker is not None:
            tracker.reload_config()

    def get_riot_api_status(self):
        """Estado del Tracker: mode = proxy | key | none. Nunca devuelve la API Key."""
        mod = self._riot_module()
        if mod is None:
            return _fail("unavailable")
        folder = app_paths.user_dir()
        c = mod.resolve_config(folder)
        raw = mod.load_config(folder)
        with self._tracker_lock:
            err = self._tracker.api_error if self._tracker is not None else ""
        return {"ok": True, "mode": c["mode"], "proxy_url": c["proxy_url"], "platform": c["platform"], "error": err,
                "key_saved": bool(raw.get("api_key_enc") or raw.get("api_key")),
                # True = ajuste por defecto (proxy oficial); la UI muestra "Servidor oficial activo" y oculta "Restaurar oficial"
                "is_default": mod.load_proxy_url(folder) == mod.DEFAULT_PROXY_URL}

    def set_riot_proxy_url(self, url):
        mod = self._riot_module()
        if mod is None:
            return _fail("unavailable")
        url = (url or "").strip()
        clean = mod.normalize_proxy_url(url) if url else ""
        if url and not clean:
            return _fail("bad_url", message="Usa una URL https:// (p. ej. https://aether-proxy.tu-cuenta.workers.dev).")
        self._core.settings["riot_proxy_url"] = clean
        self._core.save_settings()
        self._reload_tracker_client()
        return {"ok": True, "status": self.get_riot_api_status(), "settings": self._settings_view()}

    def restore_riot_official(self):
        """Vuelve al proxy oficial (valor por defecto de riot_proxy_url). No borra la API Key local guardada."""
        mod = self._riot_module()
        if mod is None:
            return _fail("unavailable")
        self._core.settings["riot_proxy_url"] = mod.DEFAULT_PROXY_URL
        self._core.save_settings()
        self._reload_tracker_client()
        return {"ok": True, "status": self.get_riot_api_status(), "settings": self._settings_view()}

    def set_riot_api_key(self, key):
        """API Key local opcional (avanzado). Vacia = quitarla. Solo se usa si no hay URL de proxy."""
        mod = self._riot_module()
        if mod is None:
            return _fail("unavailable")
        key = (key or "").strip()
        if key and not mod.is_valid_api_key(key):
            return _fail("bad_key", message="Formato de API Key no válido.")
        if not mod.store_api_key(app_paths.user_dir(), key):
            return _fail("save_failed")
        self._reload_tracker_client()
        return {"ok": True, "status": self.get_riot_api_status()}

    def check_riot_proxy(self):
        """Comprueba que el proxy responde (GET <proxy>/health). Bloqueante: pywebview usa su propio hilo."""
        mod = self._riot_module()
        url = mod.load_proxy_url(app_paths.user_dir()) if mod else ""
        if not url:
            return _fail("no_proxy")
        try:
            req = urllib.request.Request(url + "/health", headers={"User-Agent": "AetherClient/1.0"})
            with urllib.request.urlopen(req, timeout=6) as r:
                body = json.loads(r.read(2048).decode("utf-8", "replace") or "{}")
            return {"ok": bool(body.get("ok")), "service": str(body.get("service", ""))[:40]}
        except Exception as e:
            logger.info("proxy health check failed (%s)", type(e).__name__)
            return _fail("unreachable")

    # ---- mantenimiento -------------------------------------------------------------------------------
    def clear_cache(self):
        """Borra tracker_cache.json y los iconos descargados por versiones anteriores (assets/cache)."""
        removed = 0
        try:
            with self._tracker_lock:
                self._tracker = None            # la proxima busqueda recarga una cache vacia
            path = app_paths.user_path(TC.CACHE_FILE)
            if os.path.exists(path):
                os.remove(path)
                removed += 1
            cache_dir = app_paths.user_path(os.path.join("assets", "cache"))
            if os.path.isdir(cache_dir):
                for sub in os.listdir(cache_dir):
                    full = os.path.join(cache_dir, sub)
                    if os.path.isdir(full):
                        shutil.rmtree(full, ignore_errors=True)
                        removed += 1
            return {"ok": True, "removed": removed}
        except OSError:
            logger.exception("clear cache failed")
            return _fail("clear_failed")

    def clear_logs(self):
        """Vacia autologger.log (y borra el informe de diagnostico) sin cerrar el logger."""
        core = self._core
        try:
            for handler in logging.getLogger().handlers:
                if isinstance(handler, logging.FileHandler) and handler.stream:
                    handler.acquire()
                    try:
                        handler.stream.seek(0)
                        handler.stream.truncate()
                    finally:
                        handler.release()
            if os.path.exists(core.REPORT_FILE):
                os.remove(core.REPORT_FILE)
            return {"ok": True}
        except OSError:
            logger.exception("clear logs failed")
            return _fail("clear_failed")

    def reset_settings(self):
        self._core.reset_settings()
        self._core.notify("settings_reset_done")
        return {"ok": True, "settings": self._settings_view()}

    def erase_all(self, word):
        """Borra cuentas, contrasena maestra, ajustes y log. Exige escribir la palabra de confirmacion."""
        core = self._core
        if (word or "").strip().upper() != core.tr("erase_word").upper():
            return _fail("bad_word")
        removed, errors = core.erase_all_data()
        threading.Timer(0.8, self._quit).start()
        return {"ok": not errors, "errors": len(errors)}

    def run_diagnostics(self):
        self._core.start_diagnostics()
        return {"ok": True}

    def capture_templates(self):
        self._core.start_capture_templates()
        return {"ok": True}

    # ---- ventana / navegador -------------------------------------------------------------------------
    def minimize(self):
        self._hide_main()
        return {"ok": True}

    def start_window_drag(self, window_name="main"):
        """mousedown de la barra superior (index.html / champ_select.html): arrastre nativo. window_name: 'main' | 'champ_select'."""
        window = {"main": self._window, "champ_select": self._champ_window}.get(window_name)
        return {"ok": _native_window_drag(window)}

    def close(self):
        """Boton X de la ventana principal: con bandeja disponible solo oculta la app; sin ella, cierra."""
        if self._tray is not None and not self._quitting:
            self._to_tray()
            return {"ok": True, "hidden": True}
        self._quit()
        return {"ok": True}

    # ---- builds: actualizacion automatica / manual ---------------------------------------------------------
    def update_builds_now(self):
        """Ajustes > "Actualizar builds ahora": fuerza la actualizacion en un hilo daemon (no bloquea)."""
        return self._updater.check_async(manual=True, force=True)

    def check_builds_patch(self):
        """Busca un parche nuevo y actualiza solo si lo hay."""
        return self._updater.check_async(manual=True, force=False)

    def get_builds_info(self):
        path = self._builds_file()
        patch = builds_updater.read_local_patch(path)
        return {"ok": True, "patch": _neutral(patch), "state": self._updater.state()}

    def open_link(self, which):
        """'discord' | 'bug' -> navegador del sistema (URL validada contra la lista permitida)."""
        if which == "discord":
            url = DISCORD_URL
        elif which == "bug":
            url = BUG_REPORT_URL
        else:
            return _fail("unknown_link")
        webbrowser.open(url)
        return {"ok": True}

    # ---- ventana flotante de champ select ------------------------------------------------------------
    def open_champ_select(self):
        self._open_champ_window(manual=True)
        return {"ok": True}

    def _open_champ_window(self, manual=False):
        import webview
        from desktop_ui import asset_url
        with self._champ_lock:
            if self._champ_window is not None:
                try:
                    self._champ_window.show()
                    return
                except Exception:
                    self._champ_window = None
            try:
                service = self._core.lcu_service()
            except Exception:
                logger.exception("lcu service could not start")
                return
            api = ChampSelectAPI(self._core, service, on_close=self._on_champ_closed)
            self._champ_window = webview.create_window(
                "AetherClient · Champ Select", asset_url("champ_select.html"), js_api=api,
                width=1120, height=720, min_size=(900, 560), frameless=True, easy_drag=False,
                on_top=True, background_color="#0b0a10")
            api._window = self._champ_window
            self._champ_window.events.closed += lambda: self._on_champ_closed()
            from desktop_ui import apply_window_icon
            self._champ_window.events.shown += lambda w=self._champ_window: apply_window_icon(w)

    def _on_champ_closed(self):
        """El panel se cerro. Si lo cerro el usuario a mano (self._champ_window sigue asignada) la ventana principal vuelve y no
        se vuelve a ocultar durante esta champ select; si lo cerro el vigilante (ya desasignada antes de destruirlo) o es la
        segunda notificacion del mismo cierre, no se hace nada: la ventana principal la gestiona el vigilante."""
        if self._champ_window is None:
            return
        self._champ_window = None
        if self._core.settings.get("desktop_panel_auto", True):
            self._cs_suppressed = True
            self._show_after_phase()
            self._show_main()

    def _close_champ_window(self):
        w, self._champ_window = self._champ_window, None
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass

    # ---- visibilidad de la ventana principal segun la fase del cliente ------------------------------------
    def _hide_for_phase(self):
        """Champ select / partida: se oculta la ventana principal (hide) para no gastar recursos visuales."""
        if self._hidden_by_phase or self._window is None:
            return
        try:
            self._window.hide()
            self._hidden_by_phase = True
        except Exception:
            logger.debug("could not hide main window", exc_info=True)

    def _show_after_phase(self):
        """La partida acabo (None / Lobby / EndOfGame): la ventana principal vuelve. Solo si la ocultamos nosotros."""
        if not self._hidden_by_phase or self._window is None:
            return
        self._hidden_by_phase = False
        try:
            self._window.show()
            self._window.restore()
        except Exception:
            logger.debug("could not show main window", exc_info=True)

    # ---- vigilante de fase (sustituye al tick de Tk de 2 s) ------------------------------------------
    def _watch_phase(self):
        """Fases internas del servicio LCU: "champ-select" (ChampSelect) y "in-game" (InProgress). Cualquier otra
        ("idle" = None / Lobby / EndOfGame / WaitingForStats, "no-client", ...) devuelve la ventana principal.
        "idle" tambien cubre GameStart (pantalla de carga): por eso no se muestra mientras exista la ventana del juego
        ni hasta que pasen 2 ciclos seguidos fuera de champ select / partida (evita parpadeos)."""
        core = self._core
        calm = 0
        while not self._stop.wait(1.0):
            try:
                auto = core.settings.get("desktop_panel_auto", True)
                phase = core.lcu_service().phase()
                prev, self._last_phase = self._last_phase, phase
                if auto:
                    if phase == "champ-select" and prev != "champ-select":
                        self._open_champ_window()
                    elif prev == "champ-select" and phase != "champ-select":
                        self._close_champ_window()
                if phase != "champ-select":
                    self._cs_suppressed = False
                # en champ select solo se oculta si el panel lo sustituye (desktop_panel_auto); en partida siempre
                hide = phase == "in-game" or (phase == "champ-select" and auto and not self._cs_suppressed)
                if hide:
                    calm = 0
                    self._hide_for_phase()
                elif self._hidden_by_phase:
                    calm += 1
                    if calm >= 2 and not _game_window_exists():
                        self._show_after_phase()
            except Exception:
                logger.exception("phase watcher failed")
                if self._hidden_by_phase and not _game_window_exists():
                    self._show_after_phase()      # ante un fallo del vigilante la ventana nunca se queda oculta sin partida


# =====================================================================================================
#  Ventana flotante de Champ Select
# =====================================================================================================
class ChampSelectAPI:
    def __init__(self, core, service, on_close=None):
        self._core = core
        self._service = service
        self._window = None
        self._on_close = on_close
        self._sel = {}                  # champ_id -> {"role", "type"}

    def get_static(self):
        try:
            return {"ok": True, **static_data()}
        except Exception:
            return _fail("static")

    def minimize(self):
        try:
            self._window.minimize()
        except Exception:
            pass
        return {"ok": True}

    def start_window_drag(self, window_name="champ_select"):
        """Esta pagina solo puede llamar a su propio js_api: el arrastre siempre es de esta ventana."""
        return {"ok": _native_window_drag(self._window)}

    def close(self):
        try:
            self._window.destroy()
        except Exception:
            pass
        if self._on_close:
            self._on_close()
        return {"ok": True}

    # ---- estado ----------------------------------------------------------------------------------------
    def get_state(self):
        from lcu_service import LCU_TO_BUILD_ROLE
        svc = self._service
        st = svc.state or {}
        phase = st.get("phase")
        cs = st.get("champSelect") or {}
        active = phase == "champ-select" and bool(cs)
        _, event = svc.last_event()
        text = (event or "").replace("desde el móvil", "desde el panel") or "Esperando al cliente de League…"
        if svc.error:
            text = "No se pudo iniciar la conexión con el cliente: " + svc.error
        out = {"ok": True, "phase": phase, "active": active, "status": text, "timer": 0}
        if not active:
            return out
        role = (cs.get("my_role") or "").upper()
        my_id = int(cs.get("my_champ_id") or 0)
        out["timer"] = max(0, int((cs.get("action_deadline") or 0) - time.time()))
        out["me"] = {"champion_id": my_id, "role": LCU_TO_BUILD_ROLE.get(role, role)}
        slots = [self._slot(s) for s in cs.get("slots") or []]
        out["ally"] = [s for s in slots if s["ally"]]
        out["enemy"] = [s for s in slots if not s["ally"]]
        ids = lambda key: [int(i) for i in (cs.get(key) or []) if int(i or 0) > 0]
        out["bans"] = {"mine": ids("my_team_bans") + ids("my_team_hover_bans"),
                       "theirs": ids("their_team_bans") + ids("their_team_hover_bans"),
                       "suggested": ids("suggested_bans")[:8]}
        out["build"] = self._build_view(cs, my_id, LCU_TO_BUILD_ROLE.get(role, ""))
        return _json_safe(out)

    @staticmethod
    def _slot(s):
        return {"ally": bool(s.get("is_ally")), "me": bool(s.get("is_me")),
                "champion_id": int(s.get("champion_id") or 0), "role": s.get("role") or "",
                "summoner": s.get("summoner") or "", "in_progress": bool(s.get("in_progress")),
                "action": s.get("action") or "",
                "ban_id": int(s.get("ban_locked_id") or s.get("ban_hover_id") or 0)}

    # ---- builds ----------------------------------------------------------------------------------------
    @staticmethod
    def _role_of(b):
        return (b.get("role") or "").upper()

    @staticmethod
    def _type_of(b):
        return b.get("build_type") or "most_played"

    def _variants(self, builds, build_role):
        pool = builds
        if build_role:
            pool = [b for b in builds if self._role_of(b) == build_role] or builds
        seen_keys, seen_sigs, variants = set(), set(), []
        for b in pool:
            key = (self._role_of(b), self._type_of(b))
            sig = repr((self._role_of(b), (b.get("runes") or {}).get("selected_perk_ids"), b.get("core_items"),
                        b.get("starting_items"), b.get("situational_items")))
            if key in seen_keys or sig in seen_sigs:
                continue
            seen_keys.add(key)
            seen_sigs.add(sig)
            variants.append(b)
        return variants

    def _pick(self, cs, champ_id, build_role=None, role=None, type_=None):
        """(variante elegida, roles, rol elegido, variantes del rol) para el campeon actual."""
        from lcu_service import LCU_TO_BUILD_ROLE
        if build_role is None:
            build_role = LCU_TO_BUILD_ROLE.get((cs.get("my_role") or "").upper(), "")
        info = cs.get("my_champ_builds") or {}
        variants = self._variants(info.get("builds") or [], build_role)
        if not variants:
            return None, [], "", []
        roles = list(dict.fromkeys(self._role_of(b) for b in variants))
        sel = self._sel.get(champ_id) or {}
        want_role = role or sel.get("role")
        sel_role = want_role if want_role in roles else (build_role if build_role in roles else roles[0])
        role_variants = [b for b in variants if self._role_of(b) == sel_role]
        want_type = type_ or sel.get("type")
        chosen = next((b for b in role_variants if self._type_of(b) == want_type), role_variants[0])
        return chosen, roles, sel_role, role_variants

    def _build_view(self, cs, champ_id, build_role):
        from lcu_service import SPELL_NAMES, _archetype_of, _stat_of, apply_flash_key, matchups_for
        if not champ_id:
            return {"state": "no_champion"}
        info = cs.get("my_champ_builds") or {}
        chosen, roles, sel_role, role_variants = self._pick(cs, champ_id, build_role)
        if chosen is None:
            return {"state": "no_builds", "champion_id": champ_id}
        variants = []
        for b in role_variants:
            arch = _archetype_of(b)
            variants.append({"type": self._type_of(b),
                             "label": ("MEJOR WR" if self._type_of(b) == "highest_winrate" else "MÁS JUGADA")
                                      + (f" · {arch}" if arch else "")})
        mu = matchups_for(info, champ_id, sel_role)
        items = lambda key: [int(i) for i in (chosen.get(key) or []) if int(i or 0) > 0][:12]
        return {
            "state": "ok", "champion_id": champ_id, "roles": roles, "role": sel_role,
            "variants": variants, "type": self._type_of(chosen),
            "name": _neutral(chosen.get("name") or "Build"), "tier": chosen.get("tier") or "",
            "archetype": _archetype_of(chosen), "notes": _neutral(chosen.get("notes") or ""),
            "wr": _stat_of(chosen, "WR"), "pr": _stat_of(chosen, "PR"),
            "spells": [{"id": int(s), "name": SPELL_NAMES.get(int(s), f"#{s}")}
                       for s in apply_flash_key(chosen.get("summoner_spells"), self._core.settings.get("flash_key", "D"))],
            "starting": items("starting_items"), "core": items("core_items"), "situational": items("situational_items"),
            "skill_order": chosen.get("skill_order") or "",
            "weak_against": mu["weak_against"], "strong_against": mu["strong_against"],
        }

    def select_build(self, champ_id, role, type_=None):
        self._sel[int(champ_id)] = {"role": str(role or "").upper(), "type": type_}
        return {"ok": True}

    def _current(self, champ_id, role, type_):
        st = self._service.state or {}
        cs = st.get("champSelect") or {}
        if st.get("phase") != "champ-select" or int(cs.get("my_champ_id") or 0) != int(champ_id):
            return None
        chosen, _, _, _ = self._pick(cs, int(champ_id), role=str(role or "").upper() or None, type_=type_)
        return chosen

    @staticmethod
    def _blocks(b):
        return [blk for blk in (
            {"label": "Inicio", "items": b.get("starting_items") or []},
            {"label": "Core", "items": b.get("core_items") or []},
            {"label": "Situacional", "items": b.get("situational_items") or []},
        ) if blk["items"]]

    def apply_build(self, champ_id, role, type_):
        """Importa SOLO la build elegida (9 runas + hechizos + su item set) por el LCU. La build se
        resuelve aqui a partir del estado real del cliente: JS solo manda (campeon, rol, tipo)."""
        from lcu_service import _archetype_of, apply_flash_key
        b = self._current(champ_id, role, type_)
        if b is None:
            return _fail("no_build", message="No hay build para el campeón actual.")
        runes = b.get("runes") or {}
        typ = "WR" if (b.get("build_type") or "") == "highest_winrate" else "PR"
        payload = {
            "name": b.get("name") or "build",
            "rune_page_name": " ".join(x for x in (_archetype_of(b), (b.get("role") or "").upper(), typ) if x),
            "champion_id": int(champ_id),
            "primary_style_id": runes.get("primary_style_id"),
            "sub_style_id": runes.get("sub_style_id"),
            "selected_perk_ids": runes.get("selected_perk_ids") or [],
            # Destello en la tecla elegida por el usuario en Ajustes (D = slot 1, F = slot 2)
            "summoner_spells": apply_flash_key(b.get("summoner_spells"), self._core.settings.get("flash_key", "D")),
            "item_blocks": self._blocks(b),
        }
        if self._service.dispatch("apply_build", payload) is None:
            return _fail("no_client", message="No hay conexión con el cliente de League.")
        return {"ok": True, "message": "Aplicando build…"}

    def copy_items(self, champ_id, role, type_):
        """Devuelve los IDs ('1055, 2003, ...') para que JS los copie al portapapeles."""
        b = self._current(champ_id, role, type_)
        if b is None:
            return _fail("no_build")
        ids = [*(b.get("starting_items") or []), *(b.get("core_items") or []), *(b.get("situational_items") or [])]
        return {"ok": True, "text": ", ".join(str(i) for i in ids)}
