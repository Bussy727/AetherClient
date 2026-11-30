"""
tray.py - icono en la bandeja de Windows (pystray) para AetherClient.

Menu: Abrir AetherClient · Buscar nuevo parche · Salir completamente. Doble clic sobre el icono = restaurar.
Si pystray no esta instalado (o no es Windows) available() devuelve False y la app se comporta como siempre
(la X cierra de verdad): nunca se oculta una ventana que el usuario no podria recuperar.
"""

import logging
import sys
import threading
import time

import paths as app_paths

logger = logging.getLogger("autologger.tray")

TITLE = "AetherClient"


def available() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import pystray  # noqa: F401
        from PIL import Image  # noqa: F401
        return True
    except Exception:
        return False


def _double_click_seconds() -> float:
    try:
        import ctypes
        return max(0.2, ctypes.windll.user32.GetDoubleClickTime() / 1000.0)
    except Exception:
        return 0.5


class TrayIcon:
    """on_open(): restaurar ventana · on_check_patch(): buscar parche · on_quit(): salir de verdad."""

    def __init__(self, on_open, on_check_patch, on_quit):
        self._on_open, self._on_check, self._on_quit = on_open, on_check_patch, on_quit
        self._icon = None
        self._last_click = 0.0

    # ---- acciones (siempre fuera del hilo de UI de pywebview) ----
    def _safe(self, fn):
        def run(icon=None, item=None):
            try:
                fn()
            except Exception:
                logger.exception("tray action failed")
        return run

    def _on_default(self, icon=None, item=None):
        """pystray llama a la accion por defecto con UN clic: se exige un segundo clic dentro del tiempo de doble clic."""
        now = time.monotonic()
        if now - self._last_click <= _double_click_seconds():
            self._last_click = 0.0
            self._safe(self._on_open)()
        else:
            self._last_click = now

    def start(self) -> bool:
        if self._icon is not None:
            return True
        try:
            import pystray
            from PIL import Image
            image = Image.open(app_paths.icon_path())
            menu = pystray.Menu(
                pystray.MenuItem("Abrir AetherClient", self._safe(self._on_open)),
                pystray.MenuItem("Buscar nuevo parche", self._safe(self._on_check)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Salir completamente", self._safe(self._on_quit)),
                # Elemento por defecto invisible: gestiona el doble clic sobre el icono
                pystray.MenuItem("", self._on_default, default=True, visible=False),
            )
            self._icon = pystray.Icon("AetherClient", image, TITLE, menu)
            self._icon.run_detached()          # hilo propio; no bloquea el bucle de pywebview
            return True
        except Exception:
            logger.exception("tray could not start")
            self._icon = None
            return False

    def notify(self, message: str, title: str = TITLE):
        icon = self._icon
        if icon is None:
            return
        try:
            icon.notify(message, title)
        except Exception:
            logger.debug("tray notify failed", exc_info=True)

    def stop(self):
        icon, self._icon = self._icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                logger.debug("tray stop failed", exc_info=True)
