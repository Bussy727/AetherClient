"""
builds_updater.py - auto-actualizacion interna y ATOMICA de champion_builds.json por cambio de parche.

Flujo:
  1. 5 s despues de arrancar (no frena el inicio) consulta el ultimo parche oficial en Data Dragon.
  2. Lo compara con el campo "patch" del champion_builds.json guardado en %APPDATA%\\AetherClient.
  3. Si hay parche nuevo (o el usuario pulsa "Actualizar builds ahora"), un hilo daemon ejecuta
     scrape_builds.run_build_update() escribiendo en champion_builds.json.tmp.
  4. Solo cuando termina Y el JSON valida se sustituye el archivo con os.replace() (atomico en Windows y POSIX);
     despues se recargan los datos en memoria (on_reloaded) y se avisa en la interfaz (get_state()).
  Si algo falla, champion_builds.json queda intacto y el .tmp se borra.

No lanza subprocesos ni .bat. No toca ninguna otra cosa que los builds.
"""

import json
import logging
import os
import re
import threading
import urllib.request

logger = logging.getLogger("autologger.builds_updater")

VERSIONS_URL = "https://ddragon.leagueoflegends.com/api/versions.json"
STARTUP_DELAY = 5.0          # segundos tras arrancar antes de consultar el parche
MIN_CHAMPIONS = 100          # un catalogo con menos campeones no se considera valido
MIN_FRACTION_OF_PREVIOUS = 0.8
_PATCH_RE = re.compile(r"^\d+(?:\.\d+){1,3}$")


# ---------------------------------------------------------------------------------------------------------
#  Parches
# ---------------------------------------------------------------------------------------------------------
def version_key(value) -> tuple:
    """'16.23.1' -> (16, 23, 1). Texto no valido -> () (siempre menor que cualquier version real)."""
    text = str(value or "").strip()
    return tuple(int(p) for p in text.split(".")) if _PATCH_RE.match(text) else ()


def fetch_latest_patch(timeout: float = 10.0):
    """Ultimo parche oficial de Data Dragon, o None si no hay red / respuesta invalida."""
    try:
        req = urllib.request.Request(VERSIONS_URL, headers={"User-Agent": "AetherClient-Updater/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for v in data if isinstance(data, list) else []:
            if _PATCH_RE.match(str(v)):
                return str(v)
    except Exception as exc:
        logger.info("No se pudo consultar el parche actual (%s)", type(exc).__name__)
    return None


def read_local_patch(path: str) -> str:
    """Campo "patch" del JSON guardado ('' si falta, esta corrupto o no existe)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return str(json.load(f).get("patch") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def needs_update(local_patch: str, latest_patch: str) -> bool:
    return bool(latest_patch) and version_key(latest_patch) > version_key(local_patch)


# ---------------------------------------------------------------------------------------------------------
#  Validacion del JSON generado (antes de sustituir el bueno)
# ---------------------------------------------------------------------------------------------------------
def validate_builds_data(data, previous_count: int = 0):
    """(ok, motivo). Comprueba estructura, tamaño razonable y que ningun campeon aparece en sus propios matchups."""
    if not isinstance(data, dict):
        return False, "el JSON no es un objeto"
    if version_key(data.get("patch")) == ():
        return False, "falta el campo 'patch'"
    champs = data.get("champions")
    if not isinstance(champs, dict):
        return False, "falta 'champions'"
    minimum = max(MIN_CHAMPIONS, int(previous_count * MIN_FRACTION_OF_PREVIOUS))
    if len(champs) < minimum:
        return False, f"solo {len(champs)} campeones (minimo {minimum})"
    bad = 0
    for cid, entry in champs.items():
        builds = entry.get("builds") if isinstance(entry, dict) else None
        if not isinstance(builds, list) or not builds:
            bad += 1
            continue
        if any(len((b.get("runes") or {}).get("selected_perk_ids") or []) != 9 for b in builds if isinstance(b, dict)):
            bad += 1
            continue
        roles = ((entry.get("matchups") or {}).get("roles"))
        if not isinstance(roles, dict):
            bad += 1
            continue
        for block in roles.values():
            for key in ("weak_against", "strong_against"):
                for e in (block or {}).get(key) or []:
                    if str(e.get("champion_id")) == str(cid):
                        return False, f"campeon {cid} aparece en sus propios matchups"
    if bad > len(champs) * 0.05:
        return False, f"{bad} campeones con datos incompletos"
    return True, ""


def validate_builds_file(path: str, previous_count: int = 0):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        return False, f"JSON ilegible ({type(exc).__name__})"
    return validate_builds_data(data, previous_count)


def _count_champions(path: str) -> int:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return len(json.load(f).get("champions") or {})
    except (OSError, ValueError, AttributeError):
        return 0


# ---------------------------------------------------------------------------------------------------------
#  Actualizador
# ---------------------------------------------------------------------------------------------------------
class BuildsUpdater:
    """Un unico hilo de actualizacion a la vez. Todo el trabajo (red, scrape, validacion) va en hilos daemon."""

    def __init__(self, builds_path: str, on_reloaded=None, on_notice=None, fetch_patch=fetch_latest_patch,
                 run_update=None):
        self.builds_path = builds_path
        self._on_reloaded = on_reloaded      # se llama tras os.replace(): recargar datos en memoria
        self._on_notice = on_notice          # on_notice(texto, tipo) p. ej. para la bandeja del sistema
        self._fetch_patch = fetch_patch
        self._run_update = run_update        # inyectable en tests; por defecto scrape_builds.run_build_update
        self._lock = threading.Lock()
        self._running = False
        self._cancel = threading.Event()
        self._timer = None
        self._state = {"status": "idle", "message": "", "progress": 0.0, "seq": 0, "notify": False,
                       "patch_local": "", "patch_latest": ""}

    # ---- estado (lo lee la UI) ----
    def state(self) -> dict:
        with self._lock:
            return dict(self._state, running=self._running)

    def _set(self, terminal: bool = False, **fields):
        with self._lock:
            self._state.update(fields)
            if terminal:
                self._state["seq"] += 1

    # ---- API publica ----
    def start_startup_check(self, delay: float = STARTUP_DELAY):
        """Programa la comprobacion de parche `delay` segundos despues del arranque (hilo daemon)."""
        self._timer = threading.Timer(delay, self._check_and_update, kwargs={"manual": False, "force": False})
        self._timer.daemon = True
        self._timer.name = "builds-startup-check"
        self._timer.start()

    def check_async(self, manual: bool = True, force: bool = False) -> dict:
        """Lanza (sin bloquear) la comprobacion. force=True actualiza aunque el parche sea el mismo."""
        with self._lock:
            if self._running:
                return {"ok": True, "started": False, "busy": True}
        t = threading.Thread(target=self._check_and_update, kwargs={"manual": manual, "force": force},
                             daemon=True, name="builds-update")
        t.start()
        return {"ok": True, "started": True}

    def cancel(self):
        self._cancel.set()
        if self._timer is not None:
            self._timer.cancel()

    # ---- implementacion ----
    def _begin(self) -> bool:
        with self._lock:
            if self._running:
                return False
            self._running = True
            return True

    def _end(self):
        with self._lock:
            self._running = False

    def _notice(self, text: str, kind: str = "info"):
        if self._on_notice:
            try:
                self._on_notice(text, kind)
            except Exception:
                logger.debug("on_notice fallo", exc_info=True)

    def _check_and_update(self, manual: bool, force: bool):
        if not self._begin():
            return
        try:
            self._cancel.clear()
            local = read_local_patch(self.builds_path)
            self._set(status="checking", message="Buscando parche nuevo…", notify=False, patch_local=local)
            latest = self._fetch_patch()
            if latest is None:
                self._set(True, status="error", notify=manual, message="No se pudo consultar el parche (sin conexión).")
                if manual:
                    self._notice("No se pudo consultar el parche (sin conexión).", "error")
                return
            self._set(patch_latest=latest)
            if not force and not needs_update(local, latest):
                self._set(True, status="uptodate", notify=manual, message=f"Builds al día · Parche {local or latest}")
                if manual:
                    self._notice(f"Builds al día (parche {local or latest}).", "ok")
                return
            self._do_update(latest, manual)
        except Exception:
            logger.exception("builds update crashed")
            self._set(True, status="error", notify=manual, message="Error inesperado al actualizar los builds.")
        finally:
            self._end()

    def _do_update(self, latest: str, manual: bool):
        path = self.builds_path
        tmp = path + ".tmp"
        previous = _count_champions(path)
        for stale in (tmp, tmp + ".part"):
            try:
                if os.path.exists(stale):
                    os.remove(stale)
            except OSError:
                pass
        self._set(status="updating", message=f"Actualizando builds al parche {latest}…", progress=0.0, notify=False)
        logger.info("Actualizando builds al parche %s", latest)
        try:
            run = self._run_update
            if run is None:
                import scrape_builds
                run = scrape_builds.run_build_update
            result = run(tmp, on_progress=self._on_progress, cancel_event=self._cancel)
            ok, reason = validate_builds_file(tmp, previous)
            if not ok:
                raise ValueError(f"datos generados no validos: {reason}")
            os.replace(tmp, path)                      # sustitucion atomica: o el archivo viejo o el nuevo, nunca a medias
        except Exception as exc:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            cancelled = type(exc).__name__ == "UpdateCancelled"
            if not cancelled:
                logger.warning("Actualizacion de builds fallida: %s", exc)
            self._set(True, status="error", notify=manual and not cancelled,
                      message="Actualización cancelada." if cancelled else "No se pudieron actualizar los builds; se mantienen los anteriores.")
            if manual and not cancelled:
                self._notice("No se pudieron actualizar los builds; se mantienen los anteriores.", "error")
            return
        patch = (result or {}).get("patch") or latest
        logger.info("Builds actualizados al parche %s", patch)
        if self._on_reloaded:
            try:
                self._on_reloaded()
            except Exception:
                logger.debug("on_reloaded fallo", exc_info=True)
        self._set(True, status="done", notify=True, progress=1.0, patch_local=patch,
                  message=f"Builds actualizados · Parche {patch}")
        self._notice(f"Builds actualizados al parche {patch}.", "ok")

    def _on_progress(self, info: dict):
        total = int(info.get("total") or 0)
        done = int(info.get("done") or 0)
        frac = (done / total) if total else 0.0
        self._set(progress=round(min(frac, 0.99), 3), message=str(info.get("message") or ""))
