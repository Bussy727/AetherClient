@echo off
REM AetherClient - empaquetado con python -m PyInstaller (interfaz pywebview + bandeja del sistema).
REM Genera dist\AetherClient.exe autocontenido:
REM   * Codigo: paths.py, tray.py, autostart.py y mobile.* van
REM     DENTRO del ejecutable como modulos (hidden-import), sin scripts .bat ni subprocesos externos.
REM   * Solo lectura (sys._MEIPASS): desktop_ui\assets, mobile\static, assets\ (sin assets\cache ni assets\templates\captured;
REM     incluye aetherclient.ico) y champion_builds.json, que paths.ensure_user_data() copia a %APPDATA%\AetherClient en el
REM     primer arranque. bans_tierlist.json, rune_templates.json y builds_config.json se generan solos si faltan.
REM   * NO se empaquetan: proxy\ (Worker de Cloudflare), docs\ (landing), scripts\, README, ajustes, cuentas, logs ni caches.
REM   * Todo lo mutable (ajustes, cuentas cifradas, cache, builds) vive en %APPDATA%\AetherClient: el .exe nunca escribe
REM     dentro de _MEIPASS.
REM Requiere WebView2 Runtime en el equipo de destino (viene con Windows 11 y con Edge actual).
setlocal
set "CLEAN=build\assets_clean"

REM 1) Auditoria de secretos (siempre lo primero): aborta si hay una clave RGAPI, un token o un archivo local sensible publicable
python scripts\audit_secrets.py
if errorlevel 1 (
  echo Auditoria de secretos fallida: no se genera el ejecutable.
  exit /b 1
)

REM 2) Comprobacion previa de dependencias de ejecucion (falla pronto y con un mensaje claro)
python -c "import webview, pystray, PIL, fastapi, starlette, anyio, uvicorn, h11, wsproto, qrcode, httpx" 2>nul
if errorlevel 1 (
  echo Faltan dependencias. Ejecuta:  pip install -r requirements.txt
  exit /b 1
)

REM 3) Copia limpia de assets (sin caches descargadas ni capturas locales del Riot Client)
if exist "%CLEAN%" rmdir /s /q "%CLEAN%"
robocopy "assets" "%CLEAN%" /E /XD cache captured /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 (
  echo Error copiando assets
  exit /b 1
)

REM 4) Compilacion. --exclude-module: modulos pesados que la app no usa (menos tamano y arranque algo mas rapido)
python -m PyInstaller --noconfirm --clean --noconsole --onefile --name AetherClient ^
  --icon=assets\aetherclient.ico ^
  --add-data "desktop_ui\assets;desktop_ui\assets" ^
  --add-data "%CLEAN%;assets" ^
  --add-data "champion_builds.json;." ^
  --add-data "mobile\static;mobile\static" ^
  --collect-all webview ^
  --collect-submodules uvicorn --collect-submodules starlette --collect-submodules fastapi ^
  --collect-submodules anyio --collect-submodules wsproto --collect-submodules h11 ^
  --collect-submodules pystray ^
  --hidden-import paths --hidden-import securebox ^
  --hidden-import tray --hidden-import autostart --hidden-import pystray._win32 ^
  --hidden-import desktop_ui.bridge --hidden-import tracker_core --hidden-import lcu_service --hidden-import ai_score ^
  --hidden-import mobile.lcu --hidden-import mobile.riot_api --hidden-import mobile.pairing ^
  --hidden-import mobile.panel_launcher --hidden-import mobile.server ^
  --exclude-module tkinter --exclude-module pydoc ^
  --exclude-module matplotlib --exclude-module scipy --exclude-module pandas ^
  --exclude-module notebook --exclude-module IPython ^
  aetherclient.py
set "RC=%errorlevel%"
if exist "%CLEAN%" rmdir /s /q "%CLEAN%"
endlocal & exit /b %RC%
