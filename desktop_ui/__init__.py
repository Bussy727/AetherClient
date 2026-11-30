"""
desktop_ui - interfaz de AetherClient (pywebview, ventanas sin bordes).

    import desktop_ui
    desktop_ui.run(core)        # core = el modulo "aetherclient.py" (backend sin UI)

Estructura: bridge.py (DesktopAPI / ChampSelectAPI expuestas a window.pywebview.api) y assets/ (HTML, CSS, JS).
pywebview sirve assets/ con su servidor estatico interno (solo 127.0.0.1, puerto aleatorio; http_server=True);
la pagina habla con Python solo por pywebview. La CSP de los HTML usa 'self' porque el origen es http://127.0.0.1.
"""

import os
import sys
import threading

import paths as app_paths

__all__ = ["run", "asset_url", "apply_window_icon"]

# Assets estaticos (solo lectura): sys._MEIPASS empaquetado / raiz del proyecto en desarrollo (ver paths.py)
ASSETS_DIR = app_paths.resource_path(os.path.join("desktop_ui", "assets"))


APP_USER_MODEL_ID = "bussy.aetherclient.desktop.v1"
ICON_PATH = app_paths.icon_path()   # assets/aetherclient.ico (va en --add-data "assets;assets")


def _set_app_user_model_id():
    """Windows: identidad propia para la barra de tareas (agrupa y fija AetherClient, no 'python.exe')."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        fn = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        fn.argtypes, fn.restype = [ctypes.c_wchar_p], ctypes.c_long
        fn(APP_USER_MODEL_ID)
    except Exception:
        pass


def apply_window_icon(window):
    """Windows: pywebview ignora start(icon=...) con WinForms, asi que se envia WM_SETICON (grande y pequeno) al HWND."""
    if sys.platform != "win32" or not os.path.isfile(ICON_PATH):
        return
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.SendMessageW.restype = wintypes.LPARAM
        user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        try:
            hwnd = int(window.native.Handle.ToInt64())
        except Exception:
            hwnd = user32.FindWindowW(None, window.title)
        if not hwnd:
            return
        # (ICON_BIG, SM_CXICON/SM_CYICON) y (ICON_SMALL, SM_CXSMICON/SM_CYSMICON); LR_LOADFROMFILE; el .ico trae 16-256 px
        for kind, cx, cy in ((1, 11, 12), (0, 49, 50)):
            hicon = user32.LoadImageW(None, ICON_PATH, 1, user32.GetSystemMetrics(cx), user32.GetSystemMetrics(cy), 0x10)
            if hicon:
                user32.SendMessageW(hwnd, 0x80, kind, hicon)   # WM_SETICON
    except Exception:
        pass


def asset_url(name):
    """Ruta absoluta de un archivo de assets/ (pywebview la carga como archivo local)."""
    return os.path.join(ASSETS_DIR, name)


def run(core):
    import webview
    from desktop_ui.bridge import DesktopAPI

    import tray as tray_mod

    _set_app_user_model_id()          # antes de crear ninguna ventana
    api = DesktopAPI(core)
    # --minimized (arranque con Windows): la ventana nace oculta en la bandeja. Sin bandeja (pystray ausente) no se
    # oculta nunca del todo: arranca minimizada en la barra de tareas para que el usuario pueda recuperarla.
    tray_ok = tray_mod.available()
    start_minimized = bool(getattr(core, "START_MINIMIZED", False))
    window = webview.create_window(
        "AetherClient", asset_url("index.html"), js_api=api,
        width=1180, height=760, min_size=(980, 620),
        frameless=True, easy_drag=False,            # solo se arrastra por .pywebview-drag-region
        background_color="#0b0a10",
        hidden=start_minimized and tray_ok,
        minimized=start_minimized and not tray_ok,
    )
    api._attach(window)
    window.events.closed += api._shutdown
    window.events.shown += lambda: apply_window_icon(window)

    def _after_start():
        threading.Thread(target=api._watch_phase, daemon=True, name="phase-watch").start()

    # http_server=True: assets servidos por http://127.0.0.1 (fiable en WebView2; evita rutas file:// rotas).
    # Tambien sirve champ_select.html (mismo directorio) cuando se abre la ventana secundaria.
    webview.start(_after_start, http_server=True)
