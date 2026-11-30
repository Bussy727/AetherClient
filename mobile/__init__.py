"""
Bussy Scripts mobile companion — server side.

A lightweight FastAPI server that exposes a PWA (served from mobile/static/) and a WebSocket
channel so an Android phone on the same wifi can see what the League Client on the PC is doing
and import builds / rune pages into the League client (read-only otherwise).

Usage from the main AutoLogger app::

    from mobile import start_server
    handle = start_server(data_dir=".", mock=True)
    print("PIN:", handle.pin, "URL:", handle.pairing_url)
    # ... later, when the user wants to stop it:
    handle.stop()
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # static analysis / PyInstaller still see the import; nothing is loaded at runtime
    from .server import start_server, ServerHandle  # noqa: F401

__all__ = ["start_server", "ServerHandle"]


def __getattr__(name):
    # Lazy: ``import mobile`` / ``from mobile.lcu import LCUManager`` must NOT load fastapi/uvicorn or
    # touch the network. The web server module is imported only when start_server is really used.
    if name in __all__:
        from . import server
        return getattr(server, name)
    raise AttributeError(f"module 'mobile' has no attribute {name!r}")
