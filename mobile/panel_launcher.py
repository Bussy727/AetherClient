"""
Frameless desktop panel using pywebview (WebView2 on Windows).
Launched as a subprocess by AetherClient to show the champ-select overlay
without the Windows title bar — same look as Itero / Blitz.

Usage:  python panel_launcher.py <url>
   e.g. python panel_launcher.py http://127.0.0.1:8787/?desktop=1
"""

import ctypes
import os
import sys
import webview


def _resolve_icon() -> str | None:
    """Find the AetherClient icon (.ico preferred, .png fallback) relative to the repo root."""
    # panel_launcher.py lives in mobile/; the icon is in assets/ at the repo root.
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in ("youricon.ico", "youricon.png"):
        p = os.path.join(repo_root, "assets", name)
        if os.path.isfile(p):
            return p
    return None


def _set_taskbar_icon():
    """Set a custom AppUserModelID so Windows shows our .ico in the taskbar instead of python.exe's.
    Must be called BEFORE any window is created."""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Gasson.AutoLogger.ChampSelect.1")
    except Exception:
        pass


class Api:
    """Exposed to JavaScript as window.pywebview.api"""

    def __init__(self):
        self._window = None

    def set_window(self, w):
        self._window = w

    def minimize(self):
        if self._window:
            self._window.minimize()

    def close_window(self):
        if self._window:
            self._window.destroy()



def main():
    if len(sys.argv) < 2:
        print("Usage: panel_launcher.py <url>")
        sys.exit(1)

    url = sys.argv[1]
    api = Api()
    icon = _resolve_icon()

    # Set AppUserModelID so our custom icon shows in the Windows taskbar
    _set_taskbar_icon()

    window = webview.create_window(
        "AetherClient",
        url=url,
        width=1280,
        height=720,
        x=100,
        y=80,
        frameless=True,          # <-- removes the Windows title bar entirely
        easy_drag=True,          # enables native drag on the frameless window
        js_api=api,
        min_size=(800, 400),
        background_color="#0B0716",
    )
    api.set_window(window)

    # icon param goes on start(), not create_window() — sets taskbar + alt-tab icon
    try:
        webview.start(**( {"icon": icon} if icon else {} ))
    except Exception:
        # Icon format unsupported on this system — launch without it
        webview.start()


if __name__ == "__main__":
    main()
