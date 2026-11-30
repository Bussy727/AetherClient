"""
autostart.py - "Iniciar AetherClient con Windows".

Gestiona la clave AetherClient en HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run (solo el usuario actual,
sin permisos de administrador). El comando lleva --minimized: la app arranca directamente oculta en la bandeja.
"""

import os
import sys

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "AetherClient"
FLAG = "--minimized"


def supported() -> bool:
    return sys.platform == "win32"


def build_command() -> str:
    """Comando que se registra: el .exe empaquetado, o pythonw + este script en desarrollo (sin consola)."""
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}" {FLAG}'
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.isfile(pyw):
        exe = pyw
    script = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    return f'"{exe}" "{script}" {FLAG}'


def _read():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, VALUE_NAME)
            return str(value)
    except OSError:
        return None


def is_enabled() -> bool:
    if not supported():
        return False
    return _read() is not None


def set_enabled(enabled: bool) -> bool:
    """True si el registro quedo como se pidio."""
    if not supported():
        return False
    import winreg
    try:
        if enabled:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, build_command())
        else:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                    winreg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass
        return is_enabled() == bool(enabled)
    except OSError:
        return False


def sync(enabled: bool) -> None:
    """Al arrancar con la opcion activa: si el .exe cambio de sitio, reescribe la ruta del registro."""
    if enabled and supported():
        try:
            if _read() != build_command():
                set_enabled(True)
        except Exception:
            pass
