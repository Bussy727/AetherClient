"""
paths.py - gestor centralizado de rutas de AetherClient.

* user_dir()   -> %APPDATA%\\AetherClient: UNICO sitio donde la app escribe (settings.json, accounts.enc, games.json,
                  riot_api_config.json, mobile_tokens.json, tracker_cache.json, champion_builds.json, logs...).
* resource_path() / asset_path() -> solo LECTURA: sys._MEIPASS cuando corre empaquetado (PyInstaller) o la raiz del
                  proyecto en desarrollo. El .exe nunca intenta escribir dentro de _MEIPASS.
* ensure_user_data() -> primer arranque: copia los archivos base a user_dir() si aun no existen allí.

Sin dependencias externas: se importa lo primero de todo (antes de configurar el log).
"""

import os
import shutil
import sys

APP_NAME = "AetherClient"
MIGRATION_MARKER = ".migrated_v1"

# Archivos que el usuario modifica (o que contienen sus datos): se migran UNA sola vez desde la ubicacion antigua
# (carpeta del .exe / cwd / raiz del proyecto) y despues NUNCA mas (si el usuario usa "Borrar todo", no reaparecen).
USER_DATA_FILES = (
    "settings.json", "accounts.enc", "accounts.json", "games.json", "riot_api_config.json",
    "mobile_tokens.json", "tracker_cache.json",
)
# Datos de la app (no sensibles): se siembran siempre que falten, desde la ubicacion antigua o desde lo empaquetado.
SEED_DATA_FILES = ("champion_builds.json", "bans_tierlist.json", "rune_templates.json", "builds_config.json")

IS_FROZEN = bool(getattr(sys, "frozen", False))
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))


def resource_dir() -> str:
    """Carpeta de solo lectura con el codigo y los assets: _MEIPASS (empaquetado) o la raiz del proyecto."""
    return getattr(sys, "_MEIPASS", None) or PROJECT_ROOT


def user_dir() -> str:
    """%APPDATA%\\AetherClient (se crea si no existe). Fuera de Windows: ~/.config/AetherClient."""
    base = os.environ.get("APPDATA")
    if not base:
        base = os.path.join(os.path.expanduser("~"), ".config")
    path = os.path.join(base, APP_NAME)
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        # Ultimo recurso para no tumbar la app: una carpeta junto al usuario
        path = os.path.join(os.path.expanduser("~"), "." + APP_NAME.lower())
        os.makedirs(path, exist_ok=True)
    return path


def user_path(name: str) -> str:
    """Ruta absoluta de un archivo mutable dentro de user_dir()."""
    return os.path.join(user_dir(), name)


def resource_path(relative: str) -> str:
    """Ruta absoluta de un recurso empaquetado (solo lectura)."""
    return os.path.join(resource_dir(), relative)


def asset_path(relative: str) -> str:
    """Un archivo puesto por el usuario en user_dir() gana al empaquetado (p. ej. plantillas de login capturadas)."""
    local = os.path.join(user_dir(), relative)
    return local if os.path.exists(local) else resource_path(relative)


def icon_path() -> str:
    return resource_path(os.path.join("assets", "aetherclient.ico"))


# ---------------------------------------------------------------------------------------------------------
#  Primer arranque: migracion / siembra
# ---------------------------------------------------------------------------------------------------------
def _legacy_dirs() -> list:
    """Donde pudo guardar datos una version anterior: carpeta del .exe, carpeta de trabajo y raiz del proyecto."""
    candidates = []
    if IS_FROZEN:
        candidates.append(os.path.dirname(os.path.abspath(sys.executable)))
    candidates.append(os.path.abspath(os.getcwd()))
    candidates.append(PROJECT_ROOT)
    out, seen, target = [], set(), os.path.normcase(os.path.abspath(user_dir()))
    for c in candidates:
        key = os.path.normcase(os.path.abspath(c))
        if key not in seen and key != target and os.path.isdir(c):
            seen.add(key)
            out.append(c)
    return out


def _copy_atomic(src: str, dst: str) -> bool:
    tmp = dst + ".tmp"
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
        return True
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False


def ensure_user_data() -> dict:
    """Idempotente y barato. Devuelve {"copied": [...], "failed": [...]} (solo informativo)."""
    udir = user_dir()
    copied, failed = [], []
    legacy = _legacy_dirs()
    marker = os.path.join(udir, MIGRATION_MARKER)
    first_migration = not os.path.exists(marker)

    def first_existing(name, dirs):
        for d in dirs:
            p = os.path.join(d, name)
            if os.path.isfile(p):
                return p
        return None

    if first_migration:
        for name in USER_DATA_FILES:
            dst = os.path.join(udir, name)
            src = None if os.path.exists(dst) else first_existing(name, legacy)
            if src:
                (copied if _copy_atomic(src, dst) else failed).append(name)
        try:
            with open(marker, "w", encoding="utf-8") as f:
                f.write("1\n")
        except OSError:
            pass

    for name in SEED_DATA_FILES:
        dst = os.path.join(udir, name)
        if os.path.exists(dst):
            continue
        src = first_existing(name, legacy + [resource_dir()])
        if src:
            (copied if _copy_atomic(src, dst) else failed).append(name)
    return {"copied": copied, "failed": failed}
