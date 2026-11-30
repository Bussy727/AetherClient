import pyautogui
import pygetwindow as gw
from PIL import Image
import subprocess
import threading
import time
import json
import os
import sys
import base64
import ctypes
import logging
import re
import random
import tempfile

import paths as app_paths   # rutas persistentes: todo lo mutable vive en %APPDATA%\AetherClient (nunca dentro de sys._MEIPASS)
import securebox            # cifrado local con la libreria estandar (HMAC-SHA256 + scrypt); sin paquetes externos

APP_VERSION = "1.0.0"
START_MINIMIZED = "--minimized" in sys.argv[1:]   # arranque con Windows: la ventana nace oculta en la bandeja
app_paths.ensure_user_data()          # primer arranque: migra/copia los archivos base a %APPDATA%\AetherClient
LOG_FILE = app_paths.user_path("autologger.log")              # diagnostic log (window positions, steps, errors; no credentials)
REPORT_FILE = app_paths.user_path("autologger_report.txt")    # written by Settings > Diagnostics (no credentials)
SETTINGS_FILE = app_paths.user_path("settings.json")          # app settings (language, options). Contains no secrets
ACCOUNTS_FILE = app_paths.user_path("accounts.json")          # OLD plain-text file; only read once to migrate it
ENCRYPTED_FILE = app_paths.user_path("accounts.enc")          # protected accounts (usernames, passwords, games)
GAMES_FILE = app_paths.user_path("games.json")                # JSON file that describes how to launch each game
KDF_PARAMS = {"n": 2 ** 15, "r": 8, "p": 1}  # scrypt cost (makes guessing the master password slow)
MIN_PASSWORD_LENGTH = 8
MIN_WINDOW_SIZE = 300             # a real Riot Client window is never smaller than this (pixels)
RIOT_WINDOW_TITLE = "Riot Client"
RIOT_UI_PROCESSES = ("riotclientux.exe",)  # the Riot Client window belongs to this program, in any language
DPAPI_ENTROPY = b"AutoLogger by Gasson"

# ---------------------------------------------------------------------------
#  Riot API key encryption (keeps the production key out of plaintext)
# ---------------------------------------------------------------------------
_RIOT_API_SEED = b"AutoLogger by Gasson - Riot API Tracker"
_RIOT_API_KEY = securebox.obfuscation_key(_RIOT_API_SEED)

# No Riot API key is embedded in the program. The Tracker uses riot_proxy_url (Proxy Backend) or, as an advanced
# option, a key the user types locally (stored obfuscated in %APPDATA%\\AetherClient\\riot_api_config.json).


def riot_api_encrypt(plaintext_key: str) -> str:
    """Encrypt a Riot API key for storage in riot_api_config.json."""
    return securebox.seal_text(_RIOT_API_KEY, plaintext_key)


def riot_api_decrypt(encrypted_key: str) -> str:
    """Decrypt a locally stored Riot API key."""
    try:
        return securebox.open_text(_RIOT_API_KEY, encrypted_key)   # also reads tokens written by older versions
    except Exception:
        # If decryption fails, return empty (key may be corrupt)
        return ""


def riot_api_get_key() -> str:
    """Return the locally stored Riot API key (decrypted), or "" when none is configured."""
    cfg_path = app_paths.user_path("riot_api_config.json")
    try:
        if os.path.exists(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            enc = cfg.get("api_key_enc", "")
            if enc:
                return riot_api_decrypt(enc)
            # Legacy: plaintext key in config (migrate it)
            plain = cfg.get("api_key", "")
            if plain:
                # Migrate to encrypted form
                cfg["api_key_enc"] = riot_api_encrypt(plain)
                cfg.pop("api_key", None)
                with open(cfg_path, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, indent=2, ensure_ascii=False)
                return plain
    except Exception:
        logging.exception("Could not read riot_api_config.json")
    return ""


def riot_api_ensure_config():
    """Create an empty riot_api_config.json (no key) if it doesn't exist."""
    cfg_path = app_paths.user_path("riot_api_config.json")
    if not os.path.exists(cfg_path):
        cfg = {
            "api_key_enc": "",
            "platform": "euw1",
            "region": "europe",
        }
        try:
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2, ensure_ascii=False)
        except Exception:
            logging.exception("Could not create riot_api_config.json")


# Games available the first time the app runs (games.json is created from this).
# Supported "type" values:
#   riot  -> launches a Riot product through RiotClientServices.exe; add "play_image" (a PNG of the
#            Play button) if the client only selects the game and you need to click Play as well
#   image -> waits for one or more PNGs to appear on screen and clicks them in order
#   exe   -> runs any executable ("target", optional "args")
#   uri   -> opens any URI/path with Windows (e.g. steam://rungameid/730)
# Optional on every type: "delay" = seconds to wait after the login finishes (default 3)
DEFAULT_GAMES = {
    "Valorant": {"type": "riot", "product": "valorant", "patchline": "live"},
    "League of Legends": {"type": "riot", "product": "league_of_legends", "patchline": "live",
                          "play_image": "assets/play_lol.png"},
}

# Play button that is clicked for each Riot product when a game in games.json has no "play_image" of its
# own (so deleting games.json, or an old games.json, still starts the game). Write "play_image": "" in a
# game to turn this off for it.
DEFAULT_PLAY_IMAGES = {"league_of_legends": "assets/play_lol.png"}

# Copies of the Play button (English and Spanish clients) inside the program, used only when the file is
# not found in assets/ or assets/templates/<language>/. Files you put in those folders always win.
BUILTIN_IMAGES = {
    "assets/play_lol.png": (
    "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"
    ),
    "assets/templates/es/play_lol.png": (
    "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"
    "N9J6yweV5adkIT8xLiorjWsn7D8tyYfw3KnTF9/cfryru0doUltH93PrD2am+LUjQSdPSoJvZEYQbjl+vblE2APsX9tZ/NmH"
    "JTVuF4kFoH+NGB3W2dXb06v1r31a0fhhyWd0Ub3/3EphreKOHe8SRae8IxaI4weKd+SLHI6+Wbq+kbu2/vO+x+TRwX+6f3x2"
    "ekBGT6pNFPz3QPPvYMCbf2v6K28fERv44+6qkmNNq+4YFRvj2bqneu8hpab5t2YMHRKN/akGYyMz4rJSA6fOyCrWf71dum3P"
    "qSk5ya3tXbuKawIxkV9bkrOzmOCm8P1YtDdi+fxRxYDGlFY0rf63wm/97eTpE9I7urrffK9847aylQvG7jhQrZB2oGR6sj82"
    "JvJCSwdj7P2PT77y1sFVC8cHY6Nb2jr/su/UM+v25E/P3ry9DOlp+X7MouZapHYl/NzivwkzFRc09A37w6WnJF8o2qNiHKlD"
    "vN+5J2felGQS7SvZHJj/xthY7GFlfvaf99dW1koDXttw+dk3Siy0GZUR+7UlYx1O026hPUyI8y67feRz/6Pg7pqGlpoGaVfz"
    "p2dmpJgyKgbmSyL+yLslc8aE1I8OnxF365pbn3z5Q3x4SDD6jlnZOw5Uk23Ijr/M1Ni8qcMwfHt5U9HLm4rwsRkT028Zl0pZ"
    "TnqENGsKuAX2r8nuF+KbCc4o37XG53Yc0wn14yt/P+bzKthBjMgI57dWjP7ftXPnTUm+Tvi5yL/jA94XHps7d7JKZy1j2rik"
    "X37vtuQEnxAxaeR4fH7vwjEr5o+0m6ic4fEFS8ZTwAt7pYX1jon2/OSRvBkTh9rfdTjY49+YkZGsQjxi2xwRbtd3C2bOzE23"
    "vxjnj3rk/uk+r4owEMOR3c0ka7P579D173D5Nz+EzEFEFCICFXe/v/9meZOT3t2jsotFM4c+tHLMkKB3QN9/X3X+nRD0PrNm"
    "9qeVZ3/3fuXBow31Z9t6eozkeO/UcclfWTByfHa80G9EPbE2FeF2Pf71qQtmZP5686FDx5sMg8UHopbelv3A8gk+r+do1Tmr"
    "lpMe2Ti/9/nHv7Tnk9pXtxwqPdHIWyTcU8enPnr/tBHpwUaI0cSgFYQ4f+SL31+8u7jq1S2flJ9sauvojo/1Lpk7avWySYnx"
    "MTvMuE8NouUaxoBdwpidh9LvsPl3iC/OTR1gjuLX70TNEOZN+6JADlNgzrd0PrehfM/hxilj4gsWjRiXHQeeQ76ICkbfgklp"
    "Ro7r4PcZ6gp9FzyFmp+uqCHSZH59/yQckhG1zNP0U0u7ruPK6iAQyGuzNZ5rLfj+FuHLUxJ8rz+1XHbFqEOIGJ64RYJbq++/"
    "1X1FpZArCjKRx61UJfvXuCCLZfx9zMvRf4ftP4+L8Tz5YK7Cp7BvkqBdQo4GxX9r2aQdH7zO/ecVNeefeH7nhUsmUJqaGLP2"
    "4by0pADBGMxDFpfV1ZnplvnvtOSAN9LN/x3y9x1Apq+h/5zGcRJT6rf/FnwR+5dfq9z8/tuC/6cl+pMTfMeqzjLG6s+2rnrs"
    "7YI7J9x+a1ZcTBRzsNqGS7/bfqRw5wmMar88e0RMtOz4u8bvv1UO1Xd8rmI90s8axn+jvzN9X/Hrd1nic0v/F2Lj1Fcp/32l"
    "/nPVia1wK2tGgCva8fMw+L+IWWg3ONmn6qgJn4P08X0JWJTahkvf/vG26jqF84QbsyalP71mgd/nucrfb7m6/nPNxvSh31ih"
    "EWe09T047fm3kBSJNGkd0TLqE4Zb2vPBy7+/AN+PKS9pGCwtyf+bJxfdPi0zLKv5KLhz4rP/vNBvwnyD8/331da/VQUPKmTA"
    "O+uXCHLm4je4lgPqJLwRuPs+vy/Rft8IcTqqqTKzNL+eAtEI179G9BtswA333/qpZZdOr2FU110s3HF8R1F1xWfnBJbojXSP"
    "yAiuWDB23tSs+FiO4Ib5vkTij3oN0I5K0a5D0T/Td/9aGPwc8f/Q+i1kwnFw/TLiFWgwCN0jKDsE5UfrRzRA/VuLG2ltQP5+"
    "C9QZSWgr42ds2kTrpCJ4a+wNe7DEm/iCjGzJ/jH3lVP1EZ8LU0bMpyANoUnIHERpDsRrZP8aJZHUEEyru9q7JObX6C8IZqe/"
    "zJsEISG7w5DDvGt2xdz8/ptKMHy6g9kwGL7Qv98y+N9/S15a8XOaf0t+W36RS6vBkG/kpOEGqwm/CGVOYvXfUu4UUCs7h8gF"
    "mhcOav37r+D31war/g34hMLXaCej6qMSVsoQvxVDrKiIhJWMAHQJvEWfjeZHZKKa3MloQEEz6vcdvpi/36LrB+mWhHro9fj9"
    "Nfr7LVhrlx3GSGdJfxljSS7A78DAj0WE0G+uM/CbdGo2/n258jUUrRT+WzoE8y8L/oyebBD717T+c63/7v/n769d9/wbbLBQ"
    "T8xd/w/c34OvUIn6PAAAAABJRU5ErkJggg=="
    ),
}

# Settings saved in settings.json
#   language          "en" or "es" (empty = same as Windows)
#   auto_open_client  open the Riot Client when it is closed and you press Log in
#   input_method      "images" (look for the login boxes on screen) or "keyboard" (any language)
#   template_set      folder of login images that worked last time (set automatically)
#   client_args       extra arguments for RiotClientServices.exe when the app opens the client
#   client_wait_seconds  how long to wait for the Riot Client window after opening it
#   keyboard_field_offset / keyboard_reference_width  where the keyboard method clicks to select the
#                     username box: this many pixels from the window's top-left corner when the window
#                     is 1280 px wide (it scales with the window). Only change it if that click misses.
#   keyboard_wait_seconds  (optional) how long the keyboard method waits for the login form before typing
DEFAULT_SETTINGS = {
    "language": "",
    "auto_open_client": True,
    "input_method": "images",
    "template_set": "",
    "client_args": [],
    "client_wait_seconds": 45,
    "keyboard_field_offset": [165, 216],
    "keyboard_reference_width": 1280,
    "mobile_port": 8787,
    "mobile_demo": False,
    "desktop_panel_auto": True,       # abre el panel de champ select en el PC solo al entrar
    "enable_remote": False,           # servidor /mobile (app movil + panel): OFF hasta que el usuario lo active
    "tracker_only_mode": False,       # True = cero inputs: sin auto-login, macros ni clicks de pyautogui
    "timing_jitter": 0.25,            # +-fraccion aleatoria sobre las pausas entre acciones del login (0 = sin jitter)
    "start_with_windows": False,      # HKCU\\...\\Run\\AetherClient con --minimized (arranca oculto en la bandeja)
    "flash_key": "D",                 # tecla de Destello al importar spells en champ select: "D" (slot 1) o "F" (slot 2)
    "riot_proxy_url": "https://aetherclient-proxy.aetherclient-riot.workers.dev",  # Proxy oficial del Tracker (Cloudflare Worker): funciona sin configurar. "" = usar API Key local
}  # optional: "keyboard_wait_seconds" = how long the keyboard method waits for the login form

try:
    logging.basicConfig(filename=LOG_FILE, filemode="w", level=logging.INFO,
                        format="%(asctime)s %(message)s", encoding="utf-8")
except OSError:
    pass  # folder not writable: just run without a log file


# ---- Log sanitising --------------------------------------------------------------------------------
# Nothing secret may reach autologger.log, not even inside a traceback or an exception text that a
# third-party library builds (a URL with ?token=..., a Fernet blob, an API key...). The filter sits on
# the root handlers, so it also covers every logger of the mobile package.
_LOG_SECRETS = set()   # literal values registered while the app runs (master password/key, passwords)
_LOG_PATTERNS = (
    (re.compile(r"(?i)(\b(?:token|pin|pass(?:word|wd)?|pwd|secret|api[_-]?key|master[_-]?key|authorization"
                r"|x-riot-token)[\"']?\s*[:=]\s*[\"']?(?:Bearer\s+|Basic\s+)?)[^\s&\"'<>,;)}\]]+"),
     r"\1<redacted>"),
    (re.compile(r"(?i)(\b(?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1<redacted>"),
    (re.compile(r"gAAAA[A-Za-z0-9_=-]{20,}"), "<redacted-fernet>"),
    (re.compile(r"AE1\.[A-Za-z0-9_=-]{20,}"), "<redacted-token>"),
    (re.compile(r"RGAPI-[0-9A-Fa-f-]{20,}"), "<redacted-riot-key>"),
    (re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"), "<redacted-token>"),
)


def register_log_secret(value):
    # Remember a literal secret so it is masked wherever it shows up in the log
    if isinstance(value, bytes):
        value = value.decode("utf-8", "ignore")
    if isinstance(value, str) and len(value) >= 4:
        _LOG_SECRETS.add(value)


def redact_log_text(text):
    if not text:
        return text
    for secret in sorted(_LOG_SECRETS, key=len, reverse=True):
        text = text.replace(secret, "<redacted>")
    for pattern, replacement in _LOG_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class SensitiveLogFilter(logging.Filter):
    def filter(self, record):
        try:
            record.msg, record.args = redact_log_text(record.getMessage()), ()
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = redact_log_text(record.exc_text)
                record.exc_info = None   # the formatter prints exc_text instead
            if record.stack_info:
                record.stack_info = redact_log_text(record.stack_info)
        except Exception:
            record.msg, record.args, record.exc_info, record.exc_text = "<log record dropped by sanitiser>", (), None, None
        return True


for _handler in logging.getLogger().handlers:
    _handler.addFilter(SensitiveLogFilter())
logging.info("AetherClient %s starting", APP_VERSION)

# pyautogui >= 0.9.41 raises an exception when an image is not found instead of returning None
_NeverRaised = type("_NeverRaised", (Exception,), {})
ImageNotFound = getattr(pyautogui, "ImageNotFoundException", _NeverRaised)


def resource_path(relative_path):
    # Read-only resources: sys._MEIPASS when frozen (PyInstaller), the project root otherwise
    return app_paths.resource_path(relative_path)


def asset_path(relative_path):
    # Images added by the user (in %APPDATA%\AetherClient) win over the ones bundled inside the exe
    return app_paths.asset_path(relative_path)


# ======================================================================================
#  Languages (English / Spanish)
# ======================================================================================
STRINGS = {
    "en": {
        "app_title": "AetherClient",
        "app_tagline": "Log in to your Riot accounts and start your game in one click",
        "pill_encrypted": "Encrypted",
        "pill_windows": "Windows protection",
        "btn_open_client": "Open Riot Client",
        "btn_settings": "Settings",
        "your_accounts": "Your accounts",
        "count_one": "{n} account",
        "count_many": "{n} accounts",
        "empty_accounts": "No accounts yet.\nAdd your first one below.",
        "login_only": "Login only",
        "btn_login_play": "Log in & play",
        "btn_login": "Log in",
        "btn_edit": "Edit",
        "btn_delete": "Delete",
        "form_add": "Add account",
        "form_edit": "Edit account \u00B7 {name}",
        "lbl_account_name": "Account name",
        "lbl_username": "Username",
        "lbl_password": "Password",
        "lbl_game": "Game",
        "ph_account_name": "e.g. Main account",
        "ph_username": "Riot username",
        "ph_password": "Password",
        "btn_show": "Show",
        "btn_hide": "Hide",
        "btn_cancel": "Cancel",
        "btn_save_changes": "Save changes",
        "btn_ok": "OK",
        "btn_unlock": "Unlock",
        "btn_close": "Close",
        "btn_erase": "Erase",
        "status_ready": "Ready",
        "fill_fields": "Please fill in the account name, username and password.",
        "name_exists": "An account with that name already exists.",
        "account_saved": "Account '{name}' saved.",
        "account_deleted": "Account '{name}' deleted.",
        "delete_title": "Delete account",
        "delete_confirm": "Delete '{name}'? This cannot be undone.",
        "starting_login": "Starting login...",
        "riot_not_found": "Riot Client window not found. Open the Riot Client first (or turn on automatic opening in Settings).",
        "riot_opening": "Opening the Riot Client...",
        "riot_waiting": "Waiting for the Riot Client window...",
        "riot_wait_timeout": "The Riot Client did not open in time.",
        "riot_ready": "The Riot Client is open.",
        "client_in_front": "The Riot Client is already open.",
        "riot_exe_missing": "RiotClientServices.exe not found.",
        "riot_launch_failed": "Could not open the Riot Client: {error}",
        "foreground_failed": "Windows would not bring the Riot Client to the front. Click it in the taskbar and try again.",
        "no_usable_position": "The Riot Client window has no usable position on screen (see autologger.log).",
        "not_on_screen": "The Riot Client window is not on the screen (see autologger.log).",
        "fields_not_found": "Could not recognise the login boxes. If your Riot Client is not in English, choose the Keyboard method in Settings, or run Settings > Diagnostics.",
        "login_button_missing": "Login button not found, pressing Enter instead.",
        "using_keyboard": "Typing the login with the keyboard method...",
        "error_login": "Error during login (see autologger.log).",
        "waiting_login": "Waiting for the login to finish...",
        "login_not_finished": "Login did not seem to finish, the game was not launched.",
        "logged_in": "Logged in.",
        "game_undefined": "Game '{name}' is not defined in games.json.",
        "image_not_found": "Could not find {name} on screen.",
        "play_not_found": "Could not find the Play button on screen. The image {name} has to be captured in your Riot Client's language: save it in assets/templates/<language>/. Settings > Diagnostics shows how close the match was.",
        "unknown_game_type": "Unknown game type '{kind}' for {name}.",
        "launched": "Launched {name}.",
        "launch_failed": "Could not launch {name}: {error}",
        "login_running": "A login is already running, please wait.",
        "btn_cancel_login": "Cancel login",
        "login_cancelling": "Cancelling...",
        "login_cancelled": "Login cancelled.",
        "focus_lost": "The Riot Client lost the focus, so nothing more was typed or clicked. Click it in the taskbar and try again.",
        "choose_title": "Protect your accounts",
        "choose_text": "Choose how AetherClient keeps your accounts safe. You can change this later in Settings.",
        "choose_password_title": "Master password",
        "choose_password_desc": "You type it every time you open the app. The most secure option. It cannot be recovered if you forget it.",
        "choose_password_btn": "Use a master password",
        "choose_windows_title": "No master password",
        "choose_windows_desc": "The app opens straight away. Your accounts stay encrypted and only your Windows user can read them.",
        "choose_windows_btn": "Continue without a master password",
        "create_master_title": "Create master password",
        "create_master_text": "Create a master password (at least {min} characters). It encrypts your accounts and CANNOT be recovered if you forget it.",
        "repeat_master_text": "Repeat the master password.",
        "change_master_title": "Change master password",
        "pw_too_short": "Use at least {min} characters.",
        "pw_mismatch": "The passwords do not match.",
        "unlock_title": "Welcome back",
        "unlock_text": "Enter your master password to unlock your accounts.",
        "wrong_password": "Wrong master password.",
        "forgot_password": "Forgot your password?",
        "migrated_ask": "Your accounts are now protected in accounts.enc.\n\nDelete the old plain-text accounts.json now?",
        "legacy_warning": "Warning: the old plain-text accounts.json still exists. Delete it when you are done.",
        "windows_open_failed_title": "Cannot open your accounts",
        "windows_open_failed": "These accounts were saved by another Windows user or on another PC, so they cannot be opened here.\n\nYou can erase all data and start from scratch. Do you want to do that?",
        "setup_failed": "Could not set up the protection: {error}",
        "settings_title": "Settings",
        "sec_language": "Language",
        "sec_security": "Security",
        "sec_riot": "Riot Client",
        "sec_recognition": "Login recognition",
        "sec_diagnostics": "Diagnostics",
        "sec_mobile": "Mobile companion",
        "mobile_help": "Pair an Android phone on the same wifi so you can see what the League Client is doing and import builds into the League client. The phone sees nothing while the server is stopped.",
        "btn_mobile_enable": "Enable mobile companion",
        "btn_mobile_disable": "Disable mobile companion",
        "btn_mobile_show_qr": "Show pairing QR",
        "btn_mobile_revoke": "Unlink all paired phones",
        "mobile_running": "Mobile companion is running on {url}",
        "mobile_stopped": "Mobile companion is stopped.",
        "mobile_remote_off": "Mobile companion is OFF by default. Nothing listens on the network until you enable it here.",
        "tracker_only_label": "Tracker-only mode (zero inputs)",
        "tracker_only_help": "Blocks auto-login, macros and every simulated click or keystroke. Only the Tracker, the tier list and importing builds/runes through the League Client stay available.",
        "tracker_only_blocked": "Tracker-only mode is ON: login automation is disabled. Turn it off in Settings to use it.",
        "mobile_qr_title": "Pair your phone",
        "mobile_qr_text": "Scan this QR with your phone\u2019s camera, or open a browser and enter the URL and PIN manually. The PIN expires in {seconds}s.",
        "mobile_pin_label": "PIN",
        "mobile_url_label": "URL",
        "mobile_devices_label": "Paired phones: {count}",
        "mobile_missing_deps": "The mobile companion needs the \"fastapi\", \"uvicorn\", \"qrcode\", \"wsproto\" and \"httpx\" packages. Install them and try again.",
        "mobile_new_pin": "Generate a new PIN",
        "mobile_devices_cleared": "All paired phones removed.",
        "btn_mobile_demo_on": "Enable demo mode (no League needed)",
        "btn_mobile_demo_off": "Disable demo mode",
        "mobile_demo_help": "Demo mode cycles the phone through idle → queue → match-found → champ-select so you can try the companion when the League Client isn’t open. Leave this OFF for real use.",
        "mobile_demo_on_banner": "DEMO MODE: the phone is seeing a fake session, not the real League Client.",
        "diag_help": "If something does not work, open the Riot Client on the screen where it fails (the login screen, or the League screen with its Play button) and press the button. The app hides for a moment and saves autologger_report.txt and a picture of the Riot Client window. Look at the picture before sharing it.",
        "btn_diagnostics": "Run diagnostics",
        "diag_running": "Running diagnostics... the window hides for a moment.",
        "diag_done": "Diagnostics saved: {report} and {picture}.",
        "diag_failed": "Diagnostics failed: {error}",
        "version_label": "Version {version}",
        "sec_data": "Data",
        "protect_now_password": "Protection: master password",
        "protect_now_windows": "Protection: no master password (Windows account)",
        "btn_change_master": "Change master password",
        "btn_use_windows": "Switch to no master password",
        "btn_use_password": "Switch to a master password",
        "protect_changed": "Protection updated.",
        "protect_failed": "Could not change the protection: {error}",
        "windows_mode_note": "Without a master password, anyone using your Windows account can open the app.",
        "switch_windows_confirm": "Switch to no master password? Your accounts stay encrypted, but the app will open without asking for it.",
        "auto_open_label": "Open the Riot Client automatically when it is closed",
        "client_path": "Detected client: {path}",
        "client_path_none": "Riot Client not found on this PC.",
        "method_images": "Images (default)",
        "method_keyboard": "Keyboard (any language)",
        "method_help": "Images look for the login boxes on screen. Keyboard clicks where the username box is in a standard Riot Client window and types the login, so it works in any language.",
        "templates_help": "More languages: put the 3 login images in assets/templates/<name>/ and they are tried automatically.",
        "btn_capture_templates": "Recapture login images",
        "capture_running": "Open the Riot Client login screen and press OK. The app will hide, take a screenshot, and try to extract the login fields automatically.",
        "capture_done": "Login images saved in {folder}. They will be used for the next login.",
        "capture_failed": "Could not capture the login images: {error}",
        "capture_instructions": "Could not auto-detect the fields. Please draw a rectangle around the username box, password box, and login button in the screenshot that was saved.",
        "btn_reset_settings": "Restore default settings",
        "reset_settings_confirm": "Restore the default settings and game list? Your accounts are not touched.",
        "settings_reset_done": "Settings restored to defaults.",
        "btn_erase_all": "Erase all data...",
        "erase_title": "Erase all data",
        "erase_text": "This deletes your accounts, master password, settings and log. It cannot be undone.\n\nType {word} to confirm.",
        "erase_word": "DELETE",
        "erase_done": "All data was erased. Open the app again to start from scratch.",
        "erase_failed": "Some files could not be deleted: {error}",
        "sec_riot_api": "Riot API Tracker",
        "riot_api_help": "During champ select, shows real-time stats for all 10 players: rank, winrate, champion mastery, and recent match history. Requires a Riot Games API key.",
        "riot_api_key_label": "API Key",
        "riot_api_key_placeholder": "RGAPI-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
        "riot_api_platform_label": "Platform",
        "riot_api_region_label": "Region (auto)",
        "riot_api_saved": "Riot API config saved.",
        "riot_api_key_note": "Development keys expire every 24 hours. Get one at developer.riotgames.com.",
        "riot_api_status_enabled": "API Tracker: enabled",
        "riot_api_status_disabled": "API Tracker: no key set",
        "btn_riot_api_save": "Save Riot API config",
        # Sidebar tabs
        "tab_accounts": "Accounts",
        "tab_tracker": "Tracker",
        "tab_settings": "Settings",
        # Tracker tab
        "tracker_title": "Player Tracker",
        "tracker_riot_id": "RIOT ID",
        "tracker_search": "Search",
        "tracker_searching": "Searching...",
        "tracker_loading": "Loading...",
        "tracker_loading_data": "Searching player data...",
        "tracker_placeholder": "Search a player by their Riot ID\nto see their stats, rank and match history.",
        "tracker_api_ready": "API connected",
        "tracker_api_no_key": "No API key — set one in Settings",
        "tracker_not_found": "Player '{name}' not found.\nCheck the name, tag and region.",
        "tracker_unranked": "No ranked data this season",
        "tracker_top_champions": "Top Champions",
        "tracker_match_history": "Recent Matches",
        "tracker_games": "games",
        "tracker_victory": "Victory",
        "tracker_defeat": "Defeat",
    },
    "es": {
        "app_title": "AetherClient",
        "app_tagline": "Inicia sesi\u00F3n en tus cuentas de Riot y abre tu juego con un clic",
        "pill_encrypted": "Cifrado",
        "pill_windows": "Protecci\u00F3n de Windows",
        "btn_open_client": "Abrir Riot Client",
        "btn_settings": "Ajustes",
        "your_accounts": "Tus cuentas",
        "count_one": "{n} cuenta",
        "count_many": "{n} cuentas",
        "empty_accounts": "A\u00FAn no hay cuentas.\nA\u00F1ade la primera aqu\u00ED abajo.",
        "login_only": "Solo iniciar sesi\u00F3n",
        "btn_login_play": "Entrar y jugar",
        "btn_login": "Entrar",
        "btn_edit": "Editar",
        "btn_delete": "Eliminar",
        "form_add": "A\u00F1adir cuenta",
        "form_edit": "Editar cuenta \u00B7 {name}",
        "lbl_account_name": "Nombre de la cuenta",
        "lbl_username": "Usuario",
        "lbl_password": "Contrase\u00F1a",
        "lbl_game": "Juego",
        "ph_account_name": "p. ej. Cuenta principal",
        "ph_username": "Usuario de Riot",
        "ph_password": "Contrase\u00F1a",
        "btn_show": "Mostrar",
        "btn_hide": "Ocultar",
        "btn_cancel": "Cancelar",
        "btn_save_changes": "Guardar cambios",
        "btn_ok": "Aceptar",
        "btn_unlock": "Desbloquear",
        "btn_close": "Cerrar",
        "btn_erase": "Borrar",
        "status_ready": "Listo",
        "fill_fields": "Rellena el nombre de la cuenta, el usuario y la contrase\u00F1a.",
        "name_exists": "Ya existe una cuenta con ese nombre.",
        "account_saved": "Cuenta '{name}' guardada.",
        "account_deleted": "Cuenta '{name}' eliminada.",
        "delete_title": "Eliminar cuenta",
        "delete_confirm": "\u00BFEliminar '{name}'? No se puede deshacer.",
        "starting_login": "Iniciando sesi\u00F3n...",
        "riot_not_found": "No se encuentra la ventana del Riot Client. \u00C1brelo primero (o activa la apertura autom\u00E1tica en Ajustes).",
        "riot_opening": "Abriendo el Riot Client...",
        "riot_waiting": "Esperando a la ventana del Riot Client...",
        "riot_wait_timeout": "El Riot Client no se abri\u00F3 a tiempo.",
        "riot_ready": "El Riot Client est\u00E1 abierto.",
        "client_in_front": "El Riot Client ya est\u00E1 abierto.",
        "riot_exe_missing": "No se encuentra RiotClientServices.exe.",
        "riot_launch_failed": "No se pudo abrir el Riot Client: {error}",
        "foreground_failed": "Windows no quiso poner el Riot Client delante. Haz clic en \u00E9l en la barra de tareas e int\u00E9ntalo de nuevo.",
        "no_usable_position": "La ventana del Riot Client no tiene una posici\u00F3n v\u00E1lida en pantalla (mira autologger.log).",
        "not_on_screen": "La ventana del Riot Client no est\u00E1 en la pantalla (mira autologger.log).",
        "fields_not_found": "No se reconocen las casillas de inicio de sesi\u00F3n. Si tu Riot Client no est\u00E1 en ingl\u00E9s, elige el m\u00E9todo de Teclado en Ajustes o ejecuta Ajustes > Diagn\u00F3stico.",
        "login_button_missing": "No se encuentra el bot\u00F3n de entrar, se pulsa Enter.",
        "using_keyboard": "Escribiendo el inicio de sesi\u00F3n con el m\u00E9todo de teclado...",
        "error_login": "Error durante el inicio de sesi\u00F3n (mira autologger.log).",
        "waiting_login": "Esperando a que termine el inicio de sesi\u00F3n...",
        "login_not_finished": "El inicio de sesi\u00F3n no parece haber terminado, no se abri\u00F3 el juego.",
        "logged_in": "Sesi\u00F3n iniciada.",
        "game_undefined": "El juego '{name}' no est\u00E1 definido en games.json.",
        "image_not_found": "No se encuentra {name} en pantalla.",
        "play_not_found": "No se encuentra el bot\u00F3n de jugar en pantalla. La imagen {name} hay que capturarla en el idioma de tu Riot Client: gu\u00E1rdala en assets/templates/<idioma>/. Ajustes > Diagn\u00F3stico muestra lo cerca que estuvo.",
        "unknown_game_type": "Tipo de juego desconocido '{kind}' para {name}.",
        "launched": "{name} iniciado.",
        "launch_failed": "No se pudo iniciar {name}: {error}",
        "login_running": "Ya hay un inicio de sesi\u00F3n en curso, espera un momento.",
        "btn_cancel_login": "Cancelar inicio",
        "login_cancelling": "Cancelando...",
        "login_cancelled": "Inicio de sesi\u00F3n cancelado.",
        "focus_lost": "El Riot Client perdi\u00F3 el foco, as\u00ED que no se escribi\u00F3 ni se hizo clic en nada m\u00E1s. Haz clic en \u00E9l en la barra de tareas e int\u00E9ntalo de nuevo.",
        "choose_title": "Protege tus cuentas",
        "choose_text": "Elige c\u00F3mo guarda AetherClient tus cuentas. Podr\u00E1s cambiarlo despu\u00E9s en Ajustes.",
        "choose_password_title": "Contrase\u00F1a maestra",
        "choose_password_desc": "La escribes cada vez que abres la app. Es la opci\u00F3n m\u00E1s segura. No se puede recuperar si la olvidas.",
        "choose_password_btn": "Usar contrase\u00F1a maestra",
        "choose_windows_title": "Sin contrase\u00F1a maestra",
        "choose_windows_desc": "La app se abre directamente. Tus cuentas siguen cifradas y solo tu usuario de Windows puede leerlas.",
        "choose_windows_btn": "Continuar sin contrase\u00F1a maestra",
        "create_master_title": "Crea la contrase\u00F1a maestra",
        "create_master_text": "Crea una contrase\u00F1a maestra (m\u00EDnimo {min} caracteres). Cifra tus cuentas y NO se puede recuperar si la olvidas.",
        "repeat_master_text": "Repite la contrase\u00F1a maestra.",
        "change_master_title": "Cambiar contrase\u00F1a maestra",
        "pw_too_short": "Usa al menos {min} caracteres.",
        "pw_mismatch": "Las contrase\u00F1as no coinciden.",
        "unlock_title": "Bienvenido de nuevo",
        "unlock_text": "Escribe tu contrase\u00F1a maestra para desbloquear tus cuentas.",
        "wrong_password": "Contrase\u00F1a maestra incorrecta.",
        "forgot_password": "\u00BFHas olvidado la contrase\u00F1a?",
        "migrated_ask": "Tus cuentas ya est\u00E1n protegidas en accounts.enc.\n\n\u00BFBorrar ahora el accounts.json antiguo, que est\u00E1 en texto plano?",
        "legacy_warning": "Aviso: todav\u00EDa existe el accounts.json antiguo en texto plano. B\u00F3rralo cuando termines.",
        "windows_open_failed_title": "No se pueden abrir tus cuentas",
        "windows_open_failed": "Estas cuentas se guardaron con otro usuario de Windows o en otro PC, as\u00ED que no se pueden abrir aqu\u00ED.\n\nPuedes borrar todos los datos y empezar de cero. \u00BFQuieres hacerlo?",
        "setup_failed": "No se pudo configurar la protecci\u00F3n: {error}",
        "settings_title": "Ajustes",
        "sec_language": "Idioma",
        "sec_security": "Seguridad",
        "sec_riot": "Riot Client",
        "sec_recognition": "Reconocimiento del inicio de sesi\u00F3n",
        "sec_diagnostics": "Diagn\u00F3stico",
        "sec_mobile": "App m\u00F3vil",
        "mobile_help": "Vincula un m\u00F3vil Android en tu misma wifi para ver qu\u00E9 est\u00E1 haciendo el cliente de League e importar builds en el cliente de League. Mientras el servidor est\u00E9 parado el m\u00F3vil no ve nada.",
        "btn_mobile_enable": "Activar app m\u00F3vil",
        "btn_mobile_disable": "Desactivar app m\u00F3vil",
        "btn_mobile_show_qr": "Mostrar QR de vinculaci\u00F3n",
        "btn_mobile_revoke": "Desvincular todos los m\u00F3viles",
        "mobile_running": "App m\u00F3vil activa en {url}",
        "mobile_stopped": "App m\u00F3vil detenida.",
        "mobile_remote_off": "La app m\u00F3vil est\u00E1 DESACTIVADA por defecto. Nada escucha en la red hasta que la actives aqu\u00ED.",
        "tracker_only_label": "Modo solo Tracker (cero inputs)",
        "tracker_only_help": "Bloquea el auto-login, las macros y cualquier clic o tecla simulados. Solo quedan el Tracker, la tier list y la importaci\u00F3n de builds/runas por el cliente de League.",
        "tracker_only_blocked": "Modo solo Tracker ACTIVO: la automatizaci\u00F3n del inicio de sesi\u00F3n est\u00E1 desactivada. Desact\u00EDvalo en Ajustes para usarla.",
        "mobile_qr_title": "Vincula tu m\u00F3vil",
        "mobile_qr_text": "Escanea este QR con la c\u00E1mara del m\u00F3vil, o abre un navegador e introduce la URL y el PIN a mano. El PIN caduca en {seconds}s.",
        "mobile_pin_label": "PIN",
        "mobile_url_label": "URL",
        "mobile_devices_label": "M\u00F3viles vinculados: {count}",
        "mobile_missing_deps": "La app m\u00F3vil necesita los paquetes \"fastapi\", \"uvicorn\", \"qrcode\", \"wsproto\" y \"httpx\". Inst\u00E1lalos y vuelve a intentarlo.",
        "mobile_new_pin": "Generar un PIN nuevo",
        "mobile_devices_cleared": "Se han desvinculado todos los m\u00F3viles.",
        "btn_mobile_demo_on": "Activar modo demo (sin necesidad de League)",
        "btn_mobile_demo_off": "Desactivar modo demo",
        "mobile_demo_help": "El modo demo pasa el m\u00F3vil por idle \u2192 cola \u2192 partida encontrada \u2192 champ select para que puedas probar la app sin tener el cliente de League abierto. D\u00E9jalo APAGADO en uso normal.",
        "mobile_demo_on_banner": "MODO DEMO: el m\u00F3vil est\u00E1 viendo una sesi\u00F3n inventada, no el cliente real.",
        "diag_help": "Si algo no funciona, abre el Riot Client en la pantalla donde falla (el inicio de sesi\u00F3n, o la pantalla de League con su bot\u00F3n de jugar) y pulsa el bot\u00F3n. La app se oculta un momento y guarda autologger_report.txt y una imagen de la ventana del Riot Client. Mira la imagen antes de compartirla.",
        "btn_diagnostics": "Ejecutar diagn\u00F3stico",
        "diag_running": "Ejecutando el diagn\u00F3stico... la ventana se oculta un momento.",
        "diag_done": "Diagn\u00F3stico guardado: {report} y {picture}.",
        "diag_failed": "El diagn\u00F3stico fall\u00F3: {error}",
        "version_label": "Versi\u00F3n {version}",
        "sec_data": "Datos",
        "protect_now_password": "Protecci\u00F3n: contrase\u00F1a maestra",
        "protect_now_windows": "Protecci\u00F3n: sin contrase\u00F1a maestra (cuenta de Windows)",
        "btn_change_master": "Cambiar contrase\u00F1a maestra",
        "btn_use_windows": "Pasar a sin contrase\u00F1a maestra",
        "btn_use_password": "Pasar a contrase\u00F1a maestra",
        "protect_changed": "Protecci\u00F3n actualizada.",
        "protect_failed": "No se pudo cambiar la protecci\u00F3n: {error}",
        "windows_mode_note": "Sin contrase\u00F1a maestra, cualquiera que use tu cuenta de Windows puede abrir la app.",
        "switch_windows_confirm": "\u00BFPasar a sin contrase\u00F1a maestra? Tus cuentas siguen cifradas, pero la app se abrir\u00E1 sin pedirla.",
        "auto_open_label": "Abrir el Riot Client autom\u00E1ticamente si est\u00E1 cerrado",
        "client_path": "Cliente detectado: {path}",
        "client_path_none": "No se encuentra el Riot Client en este PC.",
        "method_images": "Im\u00E1genes (por defecto)",
        "method_keyboard": "Teclado (cualquier idioma)",
        "method_help": "Im\u00E1genes busca las casillas de inicio de sesi\u00F3n en pantalla. Teclado hace clic donde est\u00E1 la casilla de usuario en una ventana est\u00E1ndar del Riot Client y escribe el inicio de sesi\u00F3n, as\u00ED que funciona en cualquier idioma.",
        "templates_help": "M\u00E1s idiomas: guarda las 3 im\u00E1genes de inicio de sesi\u00F3n en assets/templates/<nombre>/ y se probar\u00E1n autom\u00E1ticamente.",
        "btn_capture_templates": "Recapturar im\u00E1genes de login",
        "capture_running": "Abre la pantalla de inicio de sesi\u00F3n del Riot Client y pulsa Aceptar. La app se ocultar\u00E1 un momento, har\u00E1 una captura de pantalla e intentar\u00E1 extraer los campos de login autom\u00E1ticamente.",
        "capture_done": "Im\u00E1genes de login guardadas en {folder}. Se usar\u00E1n en el pr\u00F3ximo inicio de sesi\u00F3n.",
        "capture_failed": "No se pudieron capturar las im\u00E1genes de login: {error}",
        "capture_instructions": "No se pudieron detectar los campos autom\u00E1ticamente. Dibuja un rect\u00E1ngulo alrededor de la casilla de usuario, la casilla de contrase\u00F1a y el bot\u00F3n de login en la captura que se ha guardado.",
        "btn_reset_settings": "Restaurar ajustes predeterminados",
        "reset_settings_confirm": "\u00BFRestaurar los ajustes y la lista de juegos? Tus cuentas no se tocan.",
        "settings_reset_done": "Ajustes restaurados.",
        "btn_erase_all": "Borrar todos los datos...",
        "erase_title": "Borrar todos los datos",
        "erase_text": "Esto borra tus cuentas, la contrase\u00F1a maestra, los ajustes y el registro. No se puede deshacer.\n\nEscribe {word} para confirmar.",
        "erase_word": "BORRAR",
        "erase_done": "Se borraron todos los datos. Abre la app de nuevo para empezar de cero.",
        "erase_failed": "No se pudieron borrar algunos archivos: {error}",
        "sec_riot_api": "Riot API Tracker",
        "riot_api_help": "Durante el champ select, muestra estad\u00EDsticas en tiempo real de los 10 jugadores: rango, winrate, maestr\u00EDa de campe\u00F3n e historial de partidas reciente. Requiere una API key de Riot Games.",
        "riot_api_key_label": "API Key",
        "riot_api_key_placeholder": "RGAPI-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
        "riot_api_platform_label": "Plataforma",
        "riot_api_region_label": "Regi\u00F3n (auto)",
        "riot_api_saved": "Config de Riot API guardada.",
        "riot_api_key_note": "Las claves de desarrollo caducan cada 24 horas. Obt\u00E9n una en developer.riotgames.com.",
        "riot_api_status_enabled": "API Tracker: activado",
        "riot_api_status_disabled": "API Tracker: sin clave",
        "btn_riot_api_save": "Guardar config de Riot API",
        # Sidebar tabs
        "tab_accounts": "Cuentas",
        "tab_tracker": "Tracker",
        "tab_settings": "Ajustes",
        # Tracker tab
        "tracker_title": "Tracker de Jugadores",
        "tracker_riot_id": "RIOT ID",
        "tracker_search": "Buscar",
        "tracker_searching": "Buscando...",
        "tracker_loading": "Cargando...",
        "tracker_loading_data": "Buscando datos del jugador...",
        "tracker_placeholder": "Busca un jugador por su Riot ID\npara ver sus estadísticas, rango e historial de partidas.",
        "tracker_api_ready": "API conectada",
        "tracker_api_no_key": "Sin API key — configura una en Ajustes",
        "tracker_not_found": "Jugador '{name}' no encontrado.\nComprueba el nombre, tag y región.",
        "tracker_unranked": "Sin datos de ranked esta temporada",
        "tracker_top_champions": "Mejores Campeones",
        "tracker_match_history": "Últimas Partidas",
        "tracker_games": "partidas",
        "tracker_victory": "Victoria",
        "tracker_defeat": "Derrota",
    },
}
LANGUAGE_NAMES = {"en": "English", "es": "Espa\u00F1ol"}  # shown in the language menu, never translated


def detect_system_language():
    # Spanish if Windows (or the environment) is in Spanish, otherwise English
    try:
        if sys.platform == "win32":
            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return "es" if (lang_id & 0x3FF) == 0x0A else "en"  # 0x0A = Spanish
    except Exception:
        pass
    for variable in ("LC_ALL", "LC_MESSAGES", "LANG"):
        if os.environ.get(variable, "").lower().startswith("es"):
            return "es"
    return "en"


def load_settings():
    data = {}
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            logging.warning("settings.json could not be read, using defaults")
    merged = {**DEFAULT_SETTINGS, **{k: v for k, v in data.items() if k in DEFAULT_SETTINGS}}
    if merged["language"] not in STRINGS:
        merged["language"] = detect_system_language()
    for flag in ("enable_remote", "tracker_only_mode", "start_with_windows"):
        merged[flag] = merged[flag] is True   # anything but a real JSON true (e.g. "false", 1) stays OFF
    if merged["flash_key"] not in ("D", "F"):
        merged["flash_key"] = "D"
    if not isinstance(merged["riot_proxy_url"], str):
        merged["riot_proxy_url"] = DEFAULT_SETTINGS["riot_proxy_url"]      # "" explicito = el usuario desactivo el proxy
    return merged


def save_settings():
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=4, ensure_ascii=False)
    except OSError:
        logging.exception("Could not save settings.json")


_first_run = {"on": not os.path.exists(SETTINGS_FILE)}
settings = load_settings()


def tr(key, **values):
    # Text in the current language (falls back to English)
    text = STRINGS.get(settings["language"], STRINGS["en"]).get(key) or STRINGS["en"][key]
    return text.format(**values) if values else text


def load_games():
    # Read the game definitions, creating the file with defaults on first run
    if os.path.exists(GAMES_FILE):
        try:
            with open(GAMES_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            logging.warning("games.json could not be read, using defaults")
            return dict(DEFAULT_GAMES)
    with open(GAMES_FILE, "w", encoding="utf-8") as f:
        json.dump(DEFAULT_GAMES, f, indent=4)
    return dict(DEFAULT_GAMES)


games = load_games()

# Saved accounts; filled by unlock_accounts() at start-up
accounts = {}


# ======================================================================================
#  Protecting the saved accounts
#    "password": encrypted with a key made from the master password (scrypt + HMAC-SHA256, see securebox.py)
#    "windows" : encrypted by Windows itself (DPAPI) for the current Windows user, no password needed
# ======================================================================================
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _make_blob(data):
    buffer = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer


def _dpapi(function_name, data):
    crypt32 = ctypes.WinDLL("crypt32")
    kernel32 = ctypes.WinDLL("kernel32")
    blob_pointer = ctypes.POINTER(_DATA_BLOB)
    function = getattr(crypt32, function_name)
    function.restype = ctypes.c_int
    if function_name == "CryptProtectData":
        function.argtypes = [blob_pointer, ctypes.c_wchar_p, blob_pointer, ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.c_uint32, blob_pointer]
    else:
        function.argtypes = [blob_pointer, ctypes.c_void_p, blob_pointer, ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.c_uint32, blob_pointer]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    blob_in, keep_alive_1 = _make_blob(data)
    entropy, keep_alive_2 = _make_blob(DPAPI_ENTROPY)
    blob_out = _DATA_BLOB()
    description = "AutoLogger" if function_name == "CryptProtectData" else None
    # 1 = CRYPTPROTECT_UI_FORBIDDEN: never show a Windows prompt
    if not function(ctypes.byref(blob_in), description, ctypes.byref(entropy), None, None, 1,
                    ctypes.byref(blob_out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def dpapi_protect(data):
    return _dpapi("CryptProtectData", data)


def dpapi_unprotect(data):
    return _dpapi("CryptUnprotectData", data)


def windows_protection_available():
    return sys.platform == "win32"


_store = {"mode": None, "key": None, "salt": None}  # how accounts.enc is protected right now


def derive_vault_key(master_password, salt, n, r, p):
    # Turn the master password into a 32-byte encryption key (scrypt is deliberately slow)
    key = securebox.derive_key(master_password, salt, n, r, p)
    register_log_secret(master_password)
    register_log_secret(base64.urlsafe_b64encode(key))
    return key


def build_record():
    payload = json.dumps(accounts).encode("utf-8")
    if _store["mode"] == "windows":
        return {"version": 2, "mode": "windows",
                "data": base64.b64encode(dpapi_protect(payload)).decode("ascii")}
    return {
        "version": 3, "mode": "password", "kdf": "scrypt", **KDF_PARAMS,
        "salt": base64.b64encode(_store["salt"]).decode("ascii"),
        "data": securebox.seal(_store["key"], payload),
    }


def save_accounts():
    # Protect the whole accounts dictionary and write it to accounts.enc
    record = build_record()
    # Write to a temp file first so a crash can never leave a half-written accounts file
    temp_file = ENCRYPTED_FILE + ".tmp"
    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(record, f, indent=4)
    os.replace(temp_file, ENCRYPTED_FILE)


def read_record():
    with open(ENCRYPTED_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def encrypted_file_matches(expected):
    # Read accounts.enc back and check it opens to exactly what we meant to save
    record = read_record()
    if record.get("mode", "password") == "windows":
        data = dpapi_unprotect(base64.b64decode(record["data"]))
    else:
        data = securebox.open_(_store["key"], record["data"])
    return json.loads(data.decode("utf-8")) == expected


def mobile_token_crypto():
    # mobile_tokens.json is sealed exactly like accounts.enc: securebox (key from the master password)
    # or Windows DPAPI, depending on the current protection mode.
    class _TokenCrypto:
        @staticmethod
        def seal(raw):
            if _store["mode"] == "windows":
                return {"version": 2, "mode": "windows",
                        "data": base64.b64encode(dpapi_protect(raw)).decode("ascii")}
            if _store["mode"] == "password" and _store["key"] is not None:
                return {"version": 3, "mode": "password", "data": securebox.seal(_store["key"], raw)}
            raise RuntimeError("the accounts protection is not unlocked yet")

        @staticmethod
        def unseal(record):
            if record.get("mode") == "windows":
                return dpapi_unprotect(base64.b64decode(record["data"]))
            if _store["key"] is None:
                raise RuntimeError("the accounts protection is not unlocked yet")
            return securebox.open_(_store["key"], record["data"])
    return _TokenCrypto


def _open_mobile_tokens():
    # The pairings currently on disk, opened with the CURRENT protection (None if there are none)
    if not os.path.exists(app_paths.user_path("mobile_tokens.json")):
        return None
    try:
        from mobile.pairing import PairingStore
        return PairingStore(app_paths.user_dir(), crypto=mobile_token_crypto())
    except Exception:
        logging.warning("mobile_tokens.json could not be read before changing the protection")
        return None


def _reseal_mobile_tokens(store):
    # After the protection changed: write the pairings again with the new key so they are not lost
    if store is None:
        return
    try:
        store.resave()
    except Exception:
        logging.warning("mobile_tokens.json could not be re-sealed; phones will have to pair again")


def apply_protection(mode, password=None):
    # Switch how accounts.enc is protected. The new file is read back to make sure it really opens;
    # if anything goes wrong the previous protection is put back, so the accounts are never lost.
    previous = dict(_store)
    token_store = _open_mobile_tokens()
    try:
        if mode == "windows":
            _store.update(mode="windows", salt=None, key=None)
        else:
            salt = os.urandom(16)
            _store.update(mode="password", salt=salt, key=derive_vault_key(password, salt, **KDF_PARAMS))
        save_accounts()
        if not encrypted_file_matches(accounts):
            raise RuntimeError("the saved file does not match the accounts")
    except Exception:
        _store.update(previous)
        if previous["mode"]:
            try:
                save_accounts()
            except Exception:
                logging.exception("Could not restore the previous protection")
        raise
    _reseal_mobile_tokens(token_store)


# ---- Headless unlock / setup / accounts (the dialogs of the old UI are gone; desktop_ui drives these) --
def validate_master_password(password):
    """None if the password is acceptable, else the tr() key that explains why not."""
    if len(password or "") < MIN_PASSWORD_LENGTH:
        return "pw_too_short"
    return None


def vault_status():
    """'setup' (no accounts.enc yet) | 'password' | 'windows' (locked, needs unlocking) | 'unlocked' | 'corrupt'"""
    if _store["mode"]:
        return "unlocked"
    if not os.path.exists(ENCRYPTED_FILE):
        return "setup"
    try:
        return read_record().get("mode", "password")
    except (OSError, ValueError):
        return "corrupt"


def unlock_with_password(password):
    """True if the master password opened accounts.enc (accounts is filled), False if it is wrong."""
    record = read_record()
    salt = base64.b64decode(record["salt"])
    try:
        key = derive_vault_key(password, salt, record["n"], record["r"], record["p"])
        data = securebox.open_(key, record["data"])
    except securebox.InvalidToken:
        return False
    accounts.clear()
    accounts.update(json.loads(data.decode("utf-8")))
    _store.update(mode="password", salt=salt, key=key)
    if securebox.is_legacy(record["data"]):
        # accounts.enc was written by an older build (Fernet): rewrite it once in the current format
        try:
            save_accounts()
            logging.info("accounts.enc migrated to the current format")
        except Exception:
            logging.exception("Could not migrate accounts.enc; the old file is left untouched")
    return True


def unlock_with_windows():
    try:
        data = dpapi_unprotect(base64.b64decode(read_record()["data"]))
        accounts.clear()
        accounts.update(json.loads(data.decode("utf-8")))
        _store.update(mode="windows", salt=None, key=None)
        return True
    except Exception:
        logging.exception("Could not open the Windows-protected accounts")
        return False


def setup_protection(mode, password=None):
    """First run: protect accounts.enc. An old plain-text accounts.json is migrated. Returns True when a
    legacy file was migrated (the caller may then offer remove_legacy_accounts()). Raises on failure."""
    if mode == "password" and validate_master_password(password):
        raise ValueError(tr("pw_too_short", min=MIN_PASSWORD_LENGTH))
    legacy = None
    if os.path.exists(ACCOUNTS_FILE):
        with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            legacy = json.load(f)
    if legacy:
        accounts.update(legacy)
    apply_protection(mode, password)
    return legacy is not None


def remove_legacy_accounts():
    if os.path.exists(ACCOUNTS_FILE):
        os.remove(ACCOUNTS_FILE)


def switch_protection(mode, password=None):
    """Settings > protection: 'password' (new master password; also used to change it) or 'windows'."""
    if mode == "password" and validate_master_password(password):
        raise ValueError(tr("pw_too_short", min=MIN_PASSWORD_LENGTH))
    apply_protection(mode, password)


def upsert_account(name, username, password, game="", old_name=None):
    """Add an account, or save the one being edited (keeps its position). Returns None or a tr() key."""
    name, username, password = (name or "").strip(), (username or "").strip(), (password or "").strip()
    if not name or not username or not password:
        return "fill_fields"
    if name != old_name and name in accounts:
        return "name_exists"
    entry = {"username": username, "password": password, "game": game or ""}
    if old_name is None or old_name not in accounts:
        accounts[name] = entry
    else:
        items = [(name, entry) if key == old_name else (key, value) for key, value in accounts.items()]
        accounts.clear()
        accounts.update(items)
    save_accounts()
    return None


def remove_account(name):
    if name in accounts:
        del accounts[name]
        save_accounts()
        return True
    return False
























def erase_all_data():
    # Delete everything the app saved: accounts, master password, settings, games list and log
    logging.shutdown()  # releases autologger.log so Windows lets us delete it
    removed, errors = [], []
    for path in (ENCRYPTED_FILE, ENCRYPTED_FILE + ".tmp", ACCOUNTS_FILE, SETTINGS_FILE, GAMES_FILE, LOG_FILE):
        try:
            if os.path.exists(path):
                os.remove(path)
                removed.append(path)
        except OSError as error:
            errors.append(f"{path}: {error}")
    return removed, errors






def reset_settings():
    # Back to the default settings and game list; the accounts are not touched
    for path in (SETTINGS_FILE, GAMES_FILE):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            logging.exception("Could not delete %s", path)
    settings.clear()
    settings.update(load_settings())
    games.clear()
    games.update(load_games())


status_state = {"text": "", "seq": 0}   # last message for the user; desktop_ui polls it (get_status)


def set_status(message):
    # Thread-safe enough for a str + int swap; the web UI reads it with get_status()
    status_state["text"] = str(message)
    status_state["seq"] += 1


def notify(key, **values):
    # A message for the user (in the current language). The log file always gets the English text.
    english = STRINGS["en"][key].format(**values) if values else STRINGS["en"][key]
    print(english)
    logging.info(english)
    set_status(tr(key, **values))


# ---- Cancellation, focus guard and human-like input ------------------------------------------------
cancel_event = threading.Event()   # set by the "Cancel" button; every wait and search of the login checks it


class LoginCancelled(Exception):
    # Raised inside the login thread when the user pressed Cancel. It is not an error.
    pass


def check_cancel():
    if cancel_event.is_set():
        raise LoginCancelled()


def jittered(seconds):
    # The configured pause with a small random variation (settings "timing_jitter", 0 = off)
    try:
        spread = min(max(float(settings.get("timing_jitter", 0.25)), 0.0), 0.5)
    except (TypeError, ValueError):
        spread = 0.25
    return max(0.0, seconds * random.uniform(1 - spread, 1 + spread)) if spread else seconds


def pause(seconds, jitter=True):
    # Replacement of time.sleep() for the login: wakes up at once (raising LoginCancelled) when the
    # user cancels. jitter=False for polling intervals, which are not "actions".
    seconds = max(0.0, float(seconds))
    end = time.monotonic() + (jittered(seconds) if jitter else seconds)
    while True:
        check_cancel()
        left = end - time.monotonic()
        if left <= 0:
            return
        if cancel_event.wait(timeout=min(left, 0.25)):
            raise LoginCancelled()


def riot_has_focus(rc_window):
    # True only when the window in front is the very Riot Client window we are working with
    if rc_window is None:
        return False
    try:
        active = gw.getActiveWindow()
        return active is not None and (int(active._hWnd) & 0xFFFFFFFF) == (int(rc_window._hWnd) & 0xFFFFFFFF)
    except Exception:
        return False


def ensure_riot_focus(rc_window, step=""):
    # Guard to call before ANY click or typing. If the Riot Client is not in front, try once to bring
    # it back; if that fails, tell the user and return None (the caller must stop). Returns the window
    # to use (the Riot Client can re-create its window). Window titles and credentials are never logged.
    check_cancel()
    if riot_has_focus(rc_window):
        return rc_window
    logging.info("Riot Client is not in front before '%s': trying once to bring it back", step)
    try:
        candidate = get_riot_window() or rc_window
        if candidate is not None and force_foreground(candidate):
            pause(0.1, jitter=False)
            if riot_has_focus(candidate):
                return candidate
    except LoginCancelled:
        raise
    except Exception:
        logging.exception("Could not bring the Riot Client back to the front")
    logging.info("Focus not recovered, stopping before '%s'", step)
    notify("focus_lost")
    return None


class MatchPoint(tuple):
    # (x, y) centre of an image match. .box = (left, top, width, height) of the match on screen.
    box = None


CLICK_CORE = 0.6   # humanised clicks land inside the central 60 % of the matched area


def humanized_point(point):
    # Gaussian sample centred on the middle of the matched box, clamped to its central 60 %.
    # Without a box (keyboard method, no OpenCV) the exact point is used.
    box = getattr(point, "box", None)
    if not box:
        return int(point[0]), int(point[1])
    left, top, width, height = box

    def pick(start, size):
        centre, half = start + size / 2.0, size * CLICK_CORE / 2.0
        if half < 1:
            return int(round(centre))
        return int(round(min(max(random.gauss(centre, half / 2.5), centre - half), centre + half)))

    return pick(left, width), pick(top, height)


def human_click(point, name="target"):
    # Click a match the way a person would: not always on the exact centre, with a short mouse move
    check_cancel()
    x, y = humanized_point(point)
    if not pyautogui.onScreen(x, y):
        x, y = int(point[0]), int(point[1])
    pyautogui.moveTo(x, y, duration=random.uniform(0.05, 0.15))
    check_cancel()
    pyautogui.click(x, y)
    logging.info("Clicked %s at (%s, %s)", name, x, y)


# --- Typing text with SendInput (Windows) --------------------------------------------------------
# pyautogui.write() only knows ASCII keys and assumes a US layout, so characters such as the euro
# sign are skipped and @ # ~ can come out wrong on other layouts. SendInput with KEYEVENTF_UNICODE
# sends the character itself, whatever the keyboard layout is.
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
INPUT_KEYBOARD = 1


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_int32), ("dy", ctypes.c_int32), ("mouseData", ctypes.c_uint32),
                ("dwFlags", ctypes.c_uint32), ("time", ctypes.c_uint32), ("dwExtraInfo", ctypes.c_size_t)]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_uint16), ("wScan", ctypes.c_uint16), ("dwFlags", ctypes.c_uint32),
                ("time", ctypes.c_uint32), ("dwExtraInfo", ctypes.c_size_t)]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", ctypes.c_uint32), ("wParamL", ctypes.c_uint16), ("wParamH", ctypes.c_uint16)]


class _INPUTUNION(ctypes.Union):
    # MOUSEINPUT must be in the union: it is the largest member and sets the size SendInput expects
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("u", _INPUTUNION)]


def utf16_units(text):
    # SendInput takes UTF-16 code units (characters outside the BMP become two units)
    data = text.encode("utf-16-le")
    return [int.from_bytes(data[i:i + 2], "little") for i in range(0, len(data), 2)]


def type_text(text, interval=0.01, guard=None):
    # Type text exactly as given, including @ # ~ and the euro sign, on any keyboard layout.
    # guard() is checked before every character: if it says the window in front is not the right one,
    # typing stops (returns False) so the rest of a password never goes to another window.
    if sys.platform != "win32":
        check_cancel()
        if guard is not None and not guard():
            return False
        pyautogui.write(text, interval=interval)  # fallback, only for testing outside Windows
        return True
    for unit in utf16_units(text):
        check_cancel()
        if guard is not None and not guard():
            return False
        events = (_INPUT * 2)()
        for event, flags in zip(events, (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)):
            event.type = INPUT_KEYBOARD
            event.u.ki = _KEYBDINPUT(0, unit, flags, 0, 0)
        if ctypes.windll.user32.SendInput(2, events, ctypes.sizeof(_INPUT)) != 2:
            raise ctypes.WinError()
        if cancel_event.wait(jittered(interval)):
            raise LoginCancelled()
    return True


def find_image(path, confidence=0.55, region=None):
    # Return the center of the BEST match of the image on screen, or None if no match reaches
    # the confidence. pyautogui alone returns the FIRST match above the threshold, which can be a
    # false positive over busy background art. "region" = (left, top, width, height) limits the search.
    #
    # Multi-scale + grayscale matching: if the colour match at 1× scale misses, the function
    # converts both images to grayscale and also tries ±10 % scales (90 %, 95 %, 100 %, 105 %,
    # 110 %).  This makes it resilient to small UI changes in the Riot Client.
    check_cancel()
    try:
        import cv2
        import numpy as np
    except ImportError:
        cv2 = None

    if cv2 is not None:
        needle_bgr = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
        if needle_bgr is None:
            raise FileNotFoundError(path)
        haystack_bgr = cv2.cvtColor(np.array(pyautogui.screenshot(region=region)), cv2.COLOR_RGB2BGR)

        # --- pass 1: original colour, 1× scale (fast path) ----------------------------------
        if needle_bgr.shape[0] <= haystack_bgr.shape[0] and needle_bgr.shape[1] <= haystack_bgr.shape[1]:
            scores = cv2.matchTemplate(haystack_bgr, needle_bgr, cv2.TM_CCOEFF_NORMED)
            _, best_score, _, best_loc = cv2.minMaxLoc(scores)
        else:
            best_score, best_loc = 0.0, (0, 0)
        best_needle_w, best_needle_h = needle_bgr.shape[1], needle_bgr.shape[0]

        # --- pass 2: grayscale + multiple scales (if the fast path missed) -------------------
        if best_score < confidence:
            needle_gray = cv2.cvtColor(needle_bgr, cv2.COLOR_BGR2GRAY)
            haystack_gray = cv2.cvtColor(haystack_bgr, cv2.COLOR_BGR2GRAY)
            for scale in (1.0, 0.95, 1.05, 0.90, 1.10):
                check_cancel()
                if scale == 1.0:
                    n = needle_gray
                else:
                    new_w = max(1, int(needle_gray.shape[1] * scale))
                    new_h = max(1, int(needle_gray.shape[0] * scale))
                    n = cv2.resize(needle_gray, (new_w, new_h), interpolation=cv2.INTER_AREA)
                if n.shape[0] > haystack_gray.shape[0] or n.shape[1] > haystack_gray.shape[1]:
                    continue
                res = cv2.matchTemplate(haystack_gray, n, cv2.TM_CCOEFF_NORMED)
                _, s, _, loc = cv2.minMaxLoc(res)
                if s > best_score:
                    best_score, best_loc = s, loc
                    best_needle_w, best_needle_h = n.shape[1], n.shape[0]
                    if best_score >= confidence:
                        break  # good enough

        find_image.last_score = best_score
        if best_score < confidence:
            return None
        offset_x, offset_y = (region[0], region[1]) if region else (0, 0)
        point = MatchPoint((offset_x + best_loc[0] + best_needle_w // 2,
                            offset_y + best_loc[1] + best_needle_h // 2))
        point.box = (offset_x + best_loc[0], offset_y + best_loc[1], best_needle_w, best_needle_h)
        return point

    # Fallback if OpenCV is not installed
    try:
        return pyautogui.locateCenterOnScreen(path, confidence=confidence, region=region)
    except ImageNotFound:
        return None


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int32), ("y", ctypes.c_int32)]


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_int32), ("top", ctypes.c_int32),
                ("right", ctypes.c_int32), ("bottom", ctypes.c_int32)]


class _WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("flags", ctypes.c_uint32), ("showCmd", ctypes.c_uint32),
                ("ptMinPosition", _POINT), ("ptMaxPosition", _POINT), ("rcNormalPosition", _RECT)]


def _win32():
    # Private user32/kernel32 handles with explicit argument types (window handles are pointers)
    user32 = ctypes.WinDLL("user32")
    kernel32 = ctypes.WinDLL("kernel32")
    hwnd = ctypes.c_void_p
    user32.GetForegroundWindow.restype = hwnd
    user32.GetWindowThreadProcessId.argtypes = [hwnd, ctypes.c_void_p]
    user32.GetWindowThreadProcessId.restype = ctypes.c_uint32
    user32.AttachThreadInput.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int]
    for name in ("BringWindowToTop", "SetForegroundWindow", "IsIconic"):
        getattr(user32, name).argtypes = [hwnd]
    user32.ShowWindow.argtypes = [hwnd, ctypes.c_int]
    user32.GetWindowPlacement.argtypes = [hwnd, ctypes.POINTER(_WINDOWPLACEMENT)]
    kernel32.GetCurrentThreadId.restype = ctypes.c_uint32
    return user32, kernel32


def size_when_restored(candidate):
    # Size the window has when it is not minimized; also works while it sits in the taskbar
    try:
        user32, _ = _win32()
        placement = _WINDOWPLACEMENT()
        placement.length = ctypes.sizeof(_WINDOWPLACEMENT)
        if user32.GetWindowPlacement(candidate._hWnd, ctypes.byref(placement)):
            rect = placement.rcNormalPosition
            return rect.right - rect.left, rect.bottom - rect.top
    except Exception:
        pass
    return candidate.width, candidate.height


def windows_by_process(executables):
    # Visible top-level windows that belong to one of the given programs. This finds the Riot Client
    # whatever language its window title is in.
    if sys.platform != "win32":
        return []
    try:
        user32 = ctypes.WinDLL("user32")
        kernel32 = ctypes.WinDLL("kernel32")
        handle, dword = ctypes.c_void_p, ctypes.c_uint32
        user32.IsWindowVisible.argtypes = [handle]
        user32.GetWindowThreadProcessId.argtypes = [handle, ctypes.POINTER(dword)]
        user32.GetWindowThreadProcessId.restype = dword
        kernel32.OpenProcess.argtypes = [dword, ctypes.c_int, dword]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.QueryFullProcessImageNameW.argtypes = [handle, dword, ctypes.c_wchar_p, ctypes.POINTER(dword)]
        kernel32.CloseHandle.argtypes = [handle]
        found = []

        def on_window(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                pid = dword()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                process = kernel32.OpenProcess(0x1000, 0, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
                if process:
                    try:
                        buffer = ctypes.create_unicode_buffer(1024)
                        size = dword(1024)
                        if kernel32.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
                            if os.path.basename(buffer.value).lower() in executables:
                                found.append(hwnd)
                    finally:
                        kernel32.CloseHandle(process)
            return True

        user32.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_int, handle, handle)(on_window), 0)
        window_class = getattr(gw, "Win32Window", None) or gw.Window
        return [window_class(hwnd) for hwnd in found]
    except Exception:
        logging.exception("Could not look for the Riot Client by program name")
        return []


def get_riot_window():
    # Several visible windows can have "Riot Client" in their title (helpers, overlays...).
    # The real client is the biggest one, so pick that instead of simply the first match.
    candidates = gw.getWindowsWithTitle(RIOT_WINDOW_TITLE)
    if not candidates:
        # Not found by title (for example a translated title): look for the program that owns it
        candidates = windows_by_process(RIOT_UI_PROCESSES)
        if candidates:
            logging.info("Riot Client found by program name, not by window title")
    best, best_area = None, -1
    for candidate in candidates:
        width, height = size_when_restored(candidate)
        logging.info("Window candidate hwnd=%s title=%r minimized=%s restored_size=%sx%s",
                     candidate._hWnd, candidate.title, candidate.isMinimized, width, height)
        if width * height > best_area:
            best, best_area = candidate, width * height
    return best


def window_rect_if_ready(rc_window):
    # (left, top, width, height) if the window is restored, on screen and a sane size; else None
    try:
        if rc_window.isMinimized:
            return None
        left, top, width, height = rc_window.left, rc_window.top, rc_window.width, rc_window.height
    except Exception:
        return None
    screen_w, screen_h = pyautogui.size()
    if width < MIN_WINDOW_SIZE or height < MIN_WINDOW_SIZE:
        return None
    if left >= screen_w or top >= screen_h or left + width <= 0 or top + height <= 0:
        return None
    return left, top, width, height


def wait_for_window_rect(rc_window, timeout=3):
    # Windows needs a moment to finish restoring a window from the taskbar
    end = time.time() + timeout
    while True:
        rect = window_rect_if_ready(rc_window)
        if rect or time.time() >= end:
            if not rect:
                logging.info("Window not ready: minimized=%s rect=%s", rc_window.isMinimized,
                             (rc_window.left, rc_window.top, rc_window.width, rc_window.height))
            return rect
        pause(0.1, jitter=False)


def login_panel_region(rc_window):
    # The login form lives in the left part of the Riot Client window. Searching only there
    # avoids false matches on the artwork and the profile icon (top right).
    if rc_window is None:
        return None
    screen_w, screen_h = pyautogui.size()
    panel_width = min(max(int(rc_window.width * 0.35), 420), rc_window.width)
    left, top = max(rc_window.left, 0), max(rc_window.top, 0)
    right = min(rc_window.left + panel_width, screen_w)
    bottom = min(rc_window.top + rc_window.height, screen_h)
    if right - left < 1 or bottom - top < 1:
        return None
    return (left, top, right - left, bottom - top)


def wait_for_image(path, timeout=60, confidence=0.8):
    # Poll the screen until the image shows up (or the timeout runs out)
    end = time.time() + timeout
    while time.time() < end:
        position = find_image(path, confidence)
        if position:
            return position
        pause(0.5, jitter=False)
    return None


def force_foreground(rc_window, attempts=3):
    # Bring the window to the front and check that it really got there. Windows only lets the
    # foreground process do this, so we briefly attach our input queue to the current foreground
    # window's thread, which is the standard way around that restriction.
    if sys.platform != "win32":
        rc_window.activate()
        return True

    user32, kernel32 = _win32()
    hwnd = rc_window._hWnd

    for _ in range(attempts):
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE: bring it back from the taskbar
        foreground_thread = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
        this_thread = kernel32.GetCurrentThreadId()
        attached = bool(
            foreground_thread and foreground_thread != this_thread
            and user32.AttachThreadInput(this_thread, foreground_thread, True)
        )
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(this_thread, foreground_thread, False)
        pause(0.15, jitter=False)
        if ((user32.GetForegroundWindow() or 0) & 0xFFFFFFFF) == (hwnd & 0xFFFFFFFF):
            return True
    return False


def prepare_riot_window(rc_window=None):
    # Find the Riot Client window (also when it is minimized in the taskbar), bring it to the front
    # and wait until it has a usable position. Returns the window, or None (with a message).
    if rc_window is None:
        rc_window = get_riot_window()
    if rc_window is None:
        notify("riot_not_found")
        return None
    logging.info("Using window hwnd=%s", rc_window._hWnd)
    try:
        rc_window.minimize()    # Minimize to force window refresh
        pause(0.1, jitter=False)
        rc_window.restore()     # Restore it back
    except Exception:
        logging.exception("minimize/restore failed")
    if not force_foreground(rc_window):
        # Never type credentials if we are not sure the Riot Client is the window in front
        notify("foreground_failed")
        return None
    rect = wait_for_window_rect(rc_window)
    if rect is None:
        notify("no_usable_position")
        return None
    logging.info("Window ready at %s", rect)
    return rc_window


def riot_client_path():
    # Riot writes the path of the installed client here; fall back to the default folder
    installs = os.path.join(
        os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "Riot Games", "RiotClientInstalls.json"
    )
    try:
        with open(installs, "r") as f:
            data = json.load(f)
        for key in ("rc_live", "rc_default"):
            path = data.get(key)
            if path and os.path.exists(path):
                return path
    except (OSError, ValueError):
        pass
    fallback = r"C:\Riot Games\Riot Client\RiotClientServices.exe"
    return fallback if os.path.exists(fallback) else None


def riot_client_running():
    return get_riot_window() is not None


def launch_riot_client():
    # Start the Riot Client. Returns True if it was started.
    client = riot_client_path()
    if not client:
        notify("riot_exe_missing")
        return False
    try:
        subprocess.Popen([client] + [str(argument) for argument in settings.get("client_args", [])])
    except OSError as error:
        logging.exception("Could not start the Riot Client")
        notify("riot_launch_failed", error=error)
        return False
    logging.info("Started %s", client)
    return True


def wait_for_riot_window(timeout):
    # Wait until the Riot Client window shows up (after launching it)
    end = time.time() + timeout
    while True:
        rc_window = get_riot_window()
        if rc_window is not None or time.time() >= end:
            return rc_window
        pause(0.5, jitter=False)


# ---- Recognising the login screen ----------------------------------------------------------------
def template_sets():
    # Folders with the three login images, one set per Riot Client language: the default set in
    # assets/ and any assets/templates/<name>/ folder. The set that worked last time goes first.
    default_dir = os.path.dirname(asset_path("assets/username_field.png"))
    sets = [("default", default_dir)]
    for base in (app_paths.user_path(os.path.join("assets", "templates")),
                 resource_path(os.path.join("assets", "templates"))):
        if os.path.isdir(base):
            for name in sorted(os.listdir(base)):
                folder = os.path.join(base, name)
                known = [existing for existing, _ in sets]
                if name not in known and os.path.isfile(os.path.join(folder, "username_field.png")):
                    sets.append((name, folder))
    preferred = settings.get("template_set")
    sets.sort(key=lambda item: item[0] != preferred)
    return sets


def login_button_path(folder=None):
    # The red arrow has no text, so it looks the same in every language
    folders = ([folder] if folder else []) + [directory for _, directory in template_sets()]
    for directory in folders:
        path = os.path.join(directory, "login_button.png")
        if os.path.isfile(path):
            return path
    return asset_path("assets/login_button.png")


def locate_login_fields(region):
    # Look for the username and password boxes with each set of images. Returns
    # (set name, folder, username position, password position) or None.
    for name, folder in template_sets():
        username_image = os.path.join(folder, "username_field.png")
        password_image = os.path.join(folder, "password_field.png")
        if not (os.path.isfile(username_image) and os.path.isfile(password_image)):
            continue
        username_field = find_image(username_image, region=region)
        logging.info("[%s] username_field: %s score=%s", name, username_field, getattr(find_image, "last_score", None))
        if not username_field:
            continue
        # The password box is below the username box
        below = region
        if region:
            top = username_field[1] + 10
            height = region[1] + region[3] - top
            if height < 1:
                continue
            below = (region[0], top, region[2], height)
        password_field = find_image(password_image, region=below)
        logging.info("[%s] password_field: %s score=%s", name, password_field, getattr(find_image, "last_score", None))
        if password_field and password_field[1] > username_field[1]:
            return name, folder, username_field, password_field
    return None


def wait_for_login_fields(region, patience):
    # A freshly opened client needs a few seconds to draw the login form, so keep looking for a while
    end = time.time() + patience
    while True:
        found = locate_login_fields(region)
        if found or time.time() >= end:
            return found
        pause(0.5, jitter=False)


def keyboard_field_position(rect):
    # Where the username box is, worked out from the window's position and size. The Riot Client
    # login screen has a fixed layout, so the box is always in the same place relative to the window
    # (this does not depend on the language).
    left, top, width, _height = rect
    scale = width / settings.get("keyboard_reference_width", 1280)
    offset_x, offset_y = settings.get("keyboard_field_offset", [165, 216])
    return round(left + offset_x * scale), round(top + offset_y * scale)


def type_with_keyboard(username, password, rc_window=None):
    # Language independent: type the username, Tab to the password, type it and press Enter.
    # Ctrl+A first, so anything already in a box is replaced instead of added to.
    # The Riot Client must be in front before every step; returns False if it was not.
    def focus_guard():
        return riot_has_focus(rc_window)

    pause(0.3)
    rc_window = ensure_riot_focus(rc_window, "keyboard username")
    if rc_window is None:
        return False
    pyautogui.hotkey("ctrl", "a")
    if not type_text(username, guard=focus_guard):
        notify("focus_lost")
        return False
    pause(0.2)
    rc_window = ensure_riot_focus(rc_window, "keyboard tab")
    if rc_window is None:
        return False
    pyautogui.press("tab")
    pause(0.2)
    rc_window = ensure_riot_focus(rc_window, "keyboard password")
    if rc_window is None:
        return False
    pyautogui.hotkey("ctrl", "a")
    if not type_text(password, guard=focus_guard):
        notify("focus_lost")
        return False
    pause(0.2)
    rc_window = ensure_riot_focus(rc_window, "keyboard submit")
    if rc_window is None:
        return False
    pyautogui.press("enter")
    return True


def login_with_keyboard(username, password, rect, region=None, patient=False, rc_window=None):
    # Click the username box (so it really has the keyboard focus), then type the login.
    # First wait for the login form to be on screen: a client that was just opened needs several
    # seconds to draw it, and typing before that goes nowhere. The images tell us when it is there;
    # in a language without images nothing matches, so we simply wait the full time.
    patience = settings.get("keyboard_wait_seconds", 12 if patient else 3)
    if region is not None and patience > 0:
        started = time.time()
        found = wait_for_login_fields(region, patience)
        logging.info("Keyboard method: login form %s after %.1f s", "seen" if found else "not recognised (typing anyway)",
                     time.time() - started)
    x, y = keyboard_field_position(rect)
    logging.info("Keyboard method: window rect=%s, clicking the username box at (%s, %s)", rect, x, y)
    if not pyautogui.onScreen(x, y):
        notify("not_on_screen")
        return False
    rc_window = ensure_riot_focus(rc_window, "username box click")
    if rc_window is None:
        return False
    human_click((x, y), "username_field")
    pause(0.4)
    return type_with_keyboard(username, password, rc_window)


login_state = {"box_image": None}  # username-box image that matched in the last login (None: keyboard method)


def tracker_only_blocked():
    # Guardian for tracker_only_mode: True (after telling the user) when simulated input is not allowed
    if settings.get("tracker_only_mode", False):
        notify("tracker_only_blocked")
        return True
    return False


def inject_credentials(username, password, rc_window=None, patient=False):
    # Automate Riot Client login. Returns True when the login was sent, False otherwise.
    # patient=True waits longer for the login form (used right after the client was opened).
    if tracker_only_blocked():
        return False
    register_log_secret(password)   # never let this password reach the log, even inside a traceback
    try:
        notify("starting_login")

        # Normally start_login has already brought the window to the front
        if rc_window is None:
            rc_window = prepare_riot_window()
            if rc_window is None:
                return False

        pause(0.1)

        # Get window position to calculate relative click positions (and make sure it is valid)
        rect = wait_for_window_rect(rc_window, timeout=1)
        if rect is None:
            notify("no_usable_position")
            return False
        riot_x, riot_y = rect[0], rect[1]
        region = login_panel_region(rc_window)
        logging.info("Window rect=%s search region=%s", rect, region)

        login_state["box_image"] = None
        if settings.get("input_method") == "keyboard":
            notify("using_keyboard")
            return login_with_keyboard(username, password, rect, region, patient, rc_window)

        # Click inside the window to ensure focus (only if the Riot Client really is in front)
        rc_window = ensure_riot_focus(rc_window, "window click")
        if rc_window is None:
            return False
        if not pyautogui.onScreen(riot_x + 50, riot_y + 50):
            notify("not_on_screen")
            return False
        pyautogui.click(riot_x + 50, riot_y + 50)
        pause(0.1)

        found = wait_for_login_fields(region, 30 if patient else 3)
        if not found:
            # Auto-fallback: if template matching failed, try the keyboard method instead of giving up
            logging.info("Image matching failed, falling back to keyboard method")
            notify("using_keyboard")
            return login_with_keyboard(username, password, rect, region, patient, rc_window)
        set_name, folder, username_field, password_field = found
        login_state["box_image"] = os.path.join(folder, "username_field.png")
        if settings.get("template_set") != set_name:
            settings["template_set"] = set_name  # remember which language set worked
            save_settings()

        def focus_guard():
            return riot_has_focus(rc_window)

        rc_window = ensure_riot_focus(rc_window, "username_field")
        if rc_window is None:
            return False
        human_click(username_field, "username_field")
        pause(0.3)
        rc_window = ensure_riot_focus(rc_window, "username text")
        if rc_window is None:
            return False
        if not type_text(username, guard=focus_guard):  # Type username slowly
            notify("focus_lost")
            return False

        rc_window = ensure_riot_focus(rc_window, "password_field")
        if rc_window is None:
            return False
        human_click(password_field, "password_field")
        pause(0.3)
        rc_window = ensure_riot_focus(rc_window, "password text")
        if rc_window is None:
            return False
        if not type_text(password, guard=focus_guard):  # Type password slowly
            notify("focus_lost")
            return False

        # Locate and click the login button
        login_button = find_image(login_button_path(folder), region=region)
        logging.info("login_button: %s score=%s", login_button, getattr(find_image, "last_score", None))
        pause(0.3)
        rc_window = ensure_riot_focus(rc_window, "login_button")
        if rc_window is None:
            return False
        if login_button:
            human_click(login_button, "login_button")
            print("Login sequence complete.")
        else:
            # The password field still has focus, so Enter submits the form
            notify("login_button_missing")
            pyautogui.press("enter")
        return True

    except LoginCancelled:
        raise
    except Exception:
        import traceback
        print("Error during injection:")
        traceback.print_exc()
        logging.exception("Error during login")
        set_status(tr("error_login"))
        return False


def wait_login_finished(timeout=30):
    # The login button disappears from the screen once the Riot Client moves past the login form.
    # The red arrow can also be matched by mistake on the next screen (another red button), so the
    # username box going away for a moment also counts as "finished" (only when it was seen at login).
    pause(1.5)
    box = login_state.get("box_image")
    box_missing = 0
    end = time.time() + timeout
    while time.time() < end:
        region = login_panel_region(get_riot_window())
        if find_image(login_button_path(), region=region) is None:
            return True
        if box and os.path.isfile(box):
            box_missing = box_missing + 1 if find_image(box, region=region) is None else 0
            if box_missing >= 3:
                logging.info("The username box is gone, so the login finished (the arrow still looked present)")
                return True
        pause(0.5, jitter=False)
    logging.info("Login button still seen after %s s (score %s)", timeout, getattr(find_image, "last_score", None))
    return False


def play_image_for(game):
    # The Play button image of a game: the one in games.json, or the built-in default of its Riot product
    if "play_image" in game:
        return game["play_image"] or ""
    if game.get("type") == "riot":
        return DEFAULT_PLAY_IMAGES.get(game.get("product"), "")
    return ""


BUILTIN_NAMES = {relative.replace("/", "_"): relative for relative in BUILTIN_IMAGES}


def builtin_image_paths(name):
    # The copies kept inside the program for this file name, written (once) to a temporary folder
    paths = []
    for relative, data in BUILTIN_IMAGES.items():
        if os.path.basename(relative) != name:
            continue
        path = os.path.join(tempfile.gettempdir(), "autologger_builtin", relative.replace("/", "_"))
        try:
            content = base64.b64decode("".join(data))
            if not os.path.isfile(path) or os.path.getsize(path) != len(content):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as f:
                    f.write(content)
            paths.append(path)
        except OSError:
            logging.warning("Could not write the built-in image %s", relative)
    return paths


def play_image_candidates(image):
    # Buttons such as Play have text, so they look different in each Riot Client language. Besides
    # the file named in games.json, the same file name is looked for in every language folder
    # (assets/templates/<name>/), starting with the one that worked for the login. The copies built
    # into the program come last, so they only matter when no file of yours exists.
    name = os.path.basename(image)
    candidates = []
    for _, folder in template_sets():
        path = os.path.join(folder, name)
        if os.path.isfile(path) and path not in candidates:
            candidates.append(path)
    given = asset_path(image)
    if os.path.isfile(given) and given not in candidates:
        candidates.append(given)
    for path in builtin_image_paths(name):
        if path not in candidates:
            candidates.append(path)
    return candidates


def wait_for_any_image(paths, timeout, confidence):
    # Poll the screen until one of the images shows up. Returns (position, path) or None.
    end = time.time() + timeout
    while True:
        for path in paths:
            position = find_image(path, confidence)
            if position:
                return position, path
        if time.time() >= end:
            return None
        pause(0.5, jitter=False)


def click_image_step(image, timeout, confidence, require_riot=False):
    # Wait for the image (in any of the language sets) and click it. Returns False, after telling
    # the user why, if it never shows up.
    if tracker_only_blocked():
        return False
    candidates = play_image_candidates(image)
    if not candidates:
        notify("image_not_found", name=image)
        return False
    found = wait_for_any_image(candidates, timeout, confidence)
    if not found:
        logging.info("None of these images matched on screen: %s", candidates)
        notify("play_not_found", name=os.path.basename(image))
        return False
    logging.info("Clicking %s at %s", found[1], found[0])
    if require_riot and ensure_riot_focus(get_riot_window(), "play button") is None:
        return False   # the Play button belongs to the Riot Client: never click it from another window
    human_click(found[0], os.path.basename(image))
    return True


def run_diagnostics():
    # Writes autologger_report.txt and a picture of the Riot Client window next to the app: where the
    # window is, how well each image matches and where the keyboard method would click.
    # Usernames and passwords are never written.
    import platform
    from PIL import ImageDraw
    lines = []

    def add(text=""):
        lines.append(text)
        logging.info("[diagnostics] %s", text)

    def best_match(path, region=None):
        # (position, score) of the best match, whatever the score is
        find_image.last_score = None
        try:
            position = find_image(path, confidence=0.0, region=region)
        except Exception as error:
            return None, f"error: {error}"
        score = getattr(find_image, "last_score", None)
        best_match.last = float(score) if score is not None else 0.0
        return position, (f"{score:.2f}" if score is not None else "?")

    best_match.last = 0.0

    def shown_path(path):
        # Short name for the report; "built-in copy" = the image kept inside the program
        if os.path.abspath(path).startswith(os.path.join(tempfile.gettempdir(), "autologger_builtin")):
            return "built-in copy of " + BUILTIN_NAMES.get(os.path.basename(path), path)
        try:
            return os.path.relpath(path)
        except ValueError:  # another drive than the app
            return path

    add("=" * 60)
    add(f"AetherClient {APP_VERSION} diagnostics, {time.strftime('%Y-%m-%d %H:%M:%S')}")
    add(f"System: {platform.platform()} | Python {platform.python_version()} | screen {tuple(pyautogui.size())}")
    add(f"Settings: language={settings['language']} input_method={settings['input_method']} "
        f"template_set={settings['template_set']!r} auto_open_client={settings['auto_open_client']}")

    rc_window = get_riot_window()
    rect = region = None
    marks = []  # things to draw on the picture
    if rc_window is None:
        add("Riot Client window: NOT FOUND (is it open, and not hidden in the system tray?)")
    else:
        rect = window_rect_if_ready(rc_window)
        add(f"Riot Client window: title={rc_window.title!r} minimized={rc_window.isMinimized} "
            f"position/size={(rc_window.left, rc_window.top, rc_window.width, rc_window.height)} usable={rect is not None}")
        region = login_panel_region(rc_window)
        add(f"Login search region: {region}")

    add("Login images (a good match scores 0.55 or more; they only match on the login screen):")
    set_scores = {}
    for name, folder in template_sets():
        set_scores[name] = []
        for image in ("username_field.png", "password_field.png", "login_button.png"):
            path = os.path.join(folder, image)
            if not os.path.isfile(path):
                add(f"  [{name}] {image}: file missing")
                continue
            position, score = best_match(path, region)
            add(f"  [{name}] {image}: best score {score} at {position}")
            if image != "login_button.png":  # the red arrow looks like other red buttons
                set_scores[name].append(best_match.last)
            if position:
                marks.append(("box", position, Image.open(path).size))
    on_login = [name for name, scores in set_scores.items() if scores and min(scores) >= 0.55]
    if on_login:
        add(f"LOGIN SCREEN: yes (recognised with the images of: {', '.join(on_login)})")
    else:
        add("LOGIN SCREEN: NOT recognised. Low scores are normal if the Riot Client is NOT showing the "
            "login form (for example you are already signed in). To test the login, sign out first.")

    add("Game buttons (needed score = \"confidence\" in games.json, default 0.8):")
    for game_name, game in games.items():
        play = play_image_for(game)
        images = ([play] if play else []) + list(
            game.get("images") or ([game["image"]] if game.get("image") else []))
        if not images:
            add(f"  {game_name}: no button to click (the client starts it by itself)")
        for image in images:
            candidates = play_image_candidates(image)
            if not candidates:
                add(f"  {game_name}: {image}: file missing")
            needed = game.get("confidence", 0.8)
            seen = False
            for path in candidates:
                position, score = best_match(path)
                shown = shown_path(path)
                add(f"  {game_name}: {shown}: best score {score} (needs {needed}) at {position}")
                if position:
                    marks.append(("box", position, Image.open(path).size))
                if position and best_match.last >= needed:
                    seen = True
            if candidates:
                add(f"  {game_name}: button {os.path.basename(image)} {'SEEN on screen' if seen else 'not seen on screen (normal if the game list is not showing)'}")

    if rect:
        x, y = keyboard_field_position(rect)
        add(f"Keyboard method would click at ({x}, {y})")
        marks.append(("cross", (x, y), None))

    picture = "autologger_screenshot_" + time.strftime("%H%M%S") + ".png"
    screenshot = pyautogui.screenshot().convert("RGB")
    draw = ImageDraw.Draw(screenshot)
    if region:
        draw.rectangle([region[0], region[1], region[0] + region[2], region[1] + region[3]], outline=(0, 200, 0), width=3)
    for kind, position, size in marks:
        px, py = position
        if kind == "box":
            draw.rectangle([px - size[0] // 2, py - size[1] // 2, px + size[0] // 2, py + size[1] // 2],
                           outline=(0, 120, 255), width=2)
        else:
            draw.line([px - 25, py - 25, px + 25, py + 25], fill=(255, 0, 0), width=4)
            draw.line([px - 25, py + 25, px + 25, py - 25], fill=(255, 0, 0), width=4)
    if rect:  # only the Riot Client window is saved, not the rest of the screen
        screenshot = screenshot.crop((max(rect[0] - 20, 0), max(rect[1] - 20, 0),
                                      min(rect[0] + rect[2] + 20, screenshot.width),
                                      min(rect[1] + rect[3] + 20, screenshot.height)))
    screenshot.save(picture)
    add(f"Picture: {picture} (green frame = where the login boxes are searched, blue frames = best match of "
        "each image, red cross = where the keyboard method clicks)")
    with open(REPORT_FILE, "a", encoding="utf-8") as report:
        report.write("\n".join(lines) + "\n")
    return REPORT_FILE, picture


def capture_login_templates():
    # Take a screenshot of the Riot Client's login screen and extract the username field,
    # password field and login button as new template images.  The images are saved in
    # assets/templates/captured/ so the existing sets are not overwritten.
    import cv2
    import numpy as np

    rc_window = get_riot_window()
    if rc_window is None:
        raise RuntimeError("Riot Client window not found")
    prepare_riot_window(rc_window)
    time.sleep(1.0)

    rect = window_rect_if_ready(rc_window)
    if rect is None:
        raise RuntimeError("Riot Client window has no usable position")

    # Screenshot only the Riot Client window
    left, top, width, height = rect
    screenshot = pyautogui.screenshot(region=(left, top, width, height))
    img = cv2.cvtColor(np.array(screenshot), cv2.COLOR_RGB2BGR)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

    # The Riot Client login form has a known layout: the left ~35% contains the login form.
    # Within that panel, there are two text input fields (username and password) and a login button.
    # We use edge detection + contour analysis to find rectangular input fields.
    panel_w = min(max(int(width * 0.40), 420), width)
    panel = gray[:, :panel_w]
    panel_bgr = img[:, :panel_w]

    # Find text input fields: they appear as dark rounded rectangles on a darker background
    # Apply adaptive threshold to find UI elements
    blurred = cv2.GaussianBlur(panel, (5, 5), 0)
    edges = cv2.Canny(blurred, 30, 120)

    # Dilate edges to close gaps in rectangles
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 3))
    dilated = cv2.dilate(edges, kernel, iterations=2)

    contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    # Look for rectangular contours that look like input fields:
    # - Width between 55% and 85% of the panel width
    # - Height between 25 and 60 pixels (at the typical 600×600 window size, scaled)
    # - Aspect ratio between 4:1 and 15:1
    scale = height / 600.0
    min_field_w = int(panel_w * 0.45)
    max_field_w = int(panel_w * 0.90)
    min_field_h = int(22 * scale)
    max_field_h = int(65 * scale)

    field_rects = []
    for c in contours:
        x, y, w, h = cv2.boundingRect(c)
        if min_field_w <= w <= max_field_w and min_field_h <= h <= max_field_h:
            aspect = w / max(h, 1)
            if 3.5 <= aspect <= 16:
                field_rects.append((x, y, w, h))

    # Sort by Y position (top to bottom) — the username field is above the password field
    field_rects.sort(key=lambda r: r[1])

    # Also look for a round/square login button below the fields
    min_btn = int(28 * scale)
    max_btn = int(80 * scale)
    button_rects = []
    for c in contours:
        x, y, w, h = cv2.boundingRect(c)
        if min_btn <= w <= max_btn and min_btn <= h <= max_btn:
            aspect = w / max(h, 1)
            if 0.6 <= aspect <= 1.8:
                button_rects.append((x, y, w, h))
    button_rects.sort(key=lambda r: r[1])

    # Save output folder
    out_folder = app_paths.user_path(os.path.join("assets", "templates", "captured"))
    os.makedirs(out_folder, exist_ok=True)

    saved = []
    pad = int(4 * scale)  # a small padding around the detected area

    if len(field_rects) >= 2:
        # Take the first two fields as username and password
        for i, name in enumerate(["username_field.png", "password_field.png"]):
            x, y, w, h = field_rects[i]
            x1 = max(x - pad, 0)
            y1 = max(y - pad, 0)
            x2 = min(x + w + pad, panel_bgr.shape[1])
            y2 = min(y + h + pad, panel_bgr.shape[0])
            crop = panel_bgr[y1:y2, x1:x2]
            path = os.path.join(out_folder, name)
            cv2.imencode(".png", crop)[1].tofile(path)
            saved.append(name)
            logging.info("Captured %s: (%d,%d,%d,%d) in panel", name, x, y, w, h)

        # Try to find login button: look for button-like shapes below the password field
        pw_bottom = field_rects[1][1] + field_rects[1][3]
        candidates = [r for r in button_rects if r[1] > pw_bottom]
        if candidates:
            x, y, w, h = candidates[0]
            x1 = max(x - pad, 0)
            y1 = max(y - pad, 0)
            x2 = min(x + w + pad, panel_bgr.shape[1])
            y2 = min(y + h + pad, panel_bgr.shape[0])
            crop = panel_bgr[y1:y2, x1:x2]
            path = os.path.join(out_folder, "login_button.png")
            cv2.imencode(".png", crop)[1].tofile(path)
            saved.append("login_button.png")
            logging.info("Captured login_button.png: (%d,%d,%d,%d) in panel", x, y, w, h)

    if len(saved) < 2:
        # Fallback: save the full Riot Client panel as a reference screenshot so the user
        # can crop the templates manually
        ref_path = os.path.join(out_folder, "riot_login_reference.png")
        cv2.imencode(".png", panel_bgr)[1].tofile(ref_path)
        logging.info("Auto-detection found %d fields; saved reference screenshot to %s", len(field_rects), ref_path)
        raise RuntimeError(tr("capture_instructions") + f"\n\n{ref_path}")

    # Set this as the preferred template set
    settings["template_set"] = "captured"
    save_settings()
    return out_folder, saved


def capture_templates_worker():
    try:
        time.sleep(1.2)  # let our window disappear
        folder, saved = capture_login_templates()
        notify("capture_done", folder=folder)
    except Exception as e:
        logging.exception("Template capture failed")
        notify("capture_failed", error=str(e))
    finally:
        ui_hooks["show"]()


def start_capture_templates():
    if tracker_only_blocked():
        return
    ui_hooks["hide"]()
    threading.Thread(target=capture_templates_worker, daemon=True).start()


def diagnostics_worker():
    try:
        time.sleep(1.2)  # let our own window disappear
        rc_window = get_riot_window()
        if rc_window is not None:
            prepare_riot_window(rc_window)  # bring it to the front, as a login would
        report, picture = run_diagnostics()
        notify("diag_done", report=report, picture=picture)
    except Exception as error:
        logging.exception("Diagnostics failed")
        notify("diag_failed", error=error)
    finally:
        login_busy.clear()
        ui_hooks["show"]()




ui_hooks = {"hide": lambda: None, "show": lambda: None}   # desktop_ui: minimize / restore its window


def start_diagnostics():
    if tracker_only_blocked():
        return
    if login_busy.is_set():
        notify("login_running")
        return
    login_busy.set()
    notify("diag_running")
    ui_hooks["hide"]()  # so the Riot Client is fully visible
    threading.Thread(target=diagnostics_worker, daemon=True).start()


def launch_game(name, game):
    # Start the game described in games.json
    if tracker_only_blocked():
        return
    kind = game.get("type")
    try:
        if kind == "riot":
            client = riot_client_path()
            if not client:
                notify("riot_exe_missing")
                return
            subprocess.Popen([
                client,
                f"--launch-product={game['product']}",
                f"--launch-patchline={game.get('patchline', 'live')}",
            ])

            # The client only selects some games (League of Legends) and waits for a click on Play,
            # so wait for that button on screen and click it. League has a built-in default.
            play_image = play_image_for(game)
            if play_image:
                pause(game.get("play_delay", 2))
                if not click_image_step(play_image, game.get("timeout", 30), game.get("confidence", 0.8),
                                        require_riot=True):
                    return

        elif kind == "image":
            # One image, or a list of images that are clicked in order (e.g. game tab, then Play)
            steps = game.get("images") or [game["image"]]
            for step in steps:
                if not click_image_step(step, game.get("timeout", 60), game.get("confidence", 0.8)):
                    return
                pause(0.5)

        elif kind == "exe":
            subprocess.Popen([game["target"]] + game.get("args", []))

        elif kind == "uri":
            os.startfile(game["target"])  # Windows only

        else:
            notify("unknown_game_type", kind=kind, name=name)
            return

        notify("launched", name=name)

    except LoginCancelled:
        raise
    except Exception as e:
        notify("launch_failed", name=name, error=e)


def run_login_flow(creds, rc_window=None, patient=False):
    # Full flow: log in, wait for the client to finish, then launch the assigned game
    if not inject_credentials(creds["username"], creds["password"], rc_window, patient):
        return

    game_name = creds.get("game", "")
    if not game_name:
        notify("logged_in")
        return

    game = games.get(game_name)
    if not game:
        notify("game_undefined", name=game_name)
        return

    set_status(tr("waiting_login"))
    if not wait_login_finished():
        notify("login_not_finished")
        return

    pause(game.get("delay", 3))
    launch_game(game_name, game)


login_busy = threading.Event()  # set while a login (or the opening of the client) is running
cancel_ui_state = {"active": False}               # True while the "Cancel" button must be visible






def begin_login_ui():
    # A cancellable login starts: mark busy and rearm the cancel event
    cancel_event.clear()
    login_busy.set()
    cancel_ui_state["active"] = True


def finish_login_ui():
    # Always called when the login thread ends (finished, failed or cancelled)
    login_busy.clear()
    cancel_event.clear()
    cancel_ui_state["active"] = False


def cancel_login():
    # The "Cancel" button: every wait and image search of the login checks cancel_event (<= 0.25 s)
    if not cancel_ui_state["active"]:
        return
    cancel_event.set()
    logging.info("Login cancelled by the user")
    set_status(tr("login_cancelling"))


def login_worker(creds, rc_window, fresh=False):
    # fresh=True: the Riot Client was just launched, so wait for its window first
    try:
        if fresh:
            notify("riot_waiting")
            rc_window = wait_for_riot_window(settings.get("client_wait_seconds", 45))
            if rc_window is None:
                notify("riot_wait_timeout")
                return
            pause(2)  # let the login screen finish drawing
            rc_window = prepare_riot_window(rc_window)
            if rc_window is None:
                return
        run_login_flow(creds, rc_window, patient=fresh)
    except LoginCancelled:
        notify("login_cancelled")
    finally:
        finish_login_ui()


def start_login(creds):
    if tracker_only_blocked():
        return
    if login_busy.is_set():
        notify("login_running")
        return
    rc_window = get_riot_window()
    if rc_window is None:
        # The Riot Client is closed: open it first, if the user allows that in Settings
        if not settings.get("auto_open_client", True):
            notify("riot_not_found")
            return
        if not launch_riot_client():
            return
        notify("riot_opening")
        begin_login_ui()
        threading.Thread(target=login_worker, args=(creds, None, True), daemon=True).start()
        return
    # Bring the Riot Client to the front HERE, in the thread that just received the user's click:
    # Windows only lets the process that just got input change the foreground window.
    rc_window = prepare_riot_window(rc_window)
    if rc_window is None:
        return
    # The rest runs in a thread so the window does not freeze while we wait for the client
    begin_login_ui()
    threading.Thread(target=login_worker, args=(creds, rc_window), daemon=True).start()


def open_riot_client_worker():
    try:
        rc_window = wait_for_riot_window(settings.get("client_wait_seconds", 45))
        if rc_window is None:
            notify("riot_wait_timeout")
            return
        pause(1)
        if prepare_riot_window(rc_window) is not None:
            notify("riot_ready")
    except LoginCancelled:
        notify("login_cancelled")
    finally:
        finish_login_ui()


def open_riot_client():
    # The "Open Riot Client" button: bring it to the front if it is open, start it if it is not
    if login_busy.is_set():
        notify("login_running")
        return
    rc_window = get_riot_window()
    if rc_window is not None:
        if prepare_riot_window(rc_window) is not None:
            notify("client_in_front")
        return
    if not launch_riot_client():
        return
    notify("riot_opening")
    begin_login_ui()
    threading.Thread(target=open_riot_client_worker, daemon=True).start()


# ======================================================================================
#  Mobile companion
#  Starts a tiny FastAPI server (see the ``mobile/`` folder) that talks to a PWA on your
#  phone. The server runs in a daemon thread, so stopping AetherClient stops the server too.
# ======================================================================================
mobile_state = {"handle": None, "import_error": None}


def _mobile_module():
    """Return the ``mobile`` package or None if its dependencies are not installed."""
    if "_cached" not in mobile_state:
        try:
            import mobile as _m
            import importlib
            importlib.import_module("mobile.server")   # package __init__ is lazy: fails here if fastapi/uvicorn are missing
            mobile_state["_cached"] = _m
        except Exception as e:
            mobile_state["_cached"] = None
            mobile_state["import_error"] = str(e)
            logging.exception("Mobile companion dependencies are missing")
    return mobile_state["_cached"]


def mobile_server_running() -> bool:
    return mobile_state.get("handle") is not None


def start_mobile_server(silent=False):
    """Start the mobile server. On failure, pop a message (unless silent) and leave state unchanged."""
    if mobile_server_running():
        return mobile_state["handle"]
    if not settings.get("enable_remote", False):
        # Remote module isolated by default: no server, thread or socket unless the user enabled it
        logging.info("Mobile server not started: enable_remote is off")
        return None
    m = _mobile_module()
    if m is None:
        if not silent:
            set_status(tr("mobile_missing_deps"))
        return None
    port = int(settings.get("mobile_port", 8787))
    data_dir = app_paths.user_dir()
    demo = bool(settings.get("mobile_demo", False))
    handle = m.start_server(data_dir=data_dir, mock=demo, port=port,
                            tracker_only=bool(settings.get("tracker_only_mode", False)),
                            token_crypto=mobile_token_crypto())
    mobile_state["handle"] = handle
    if not silent:
        notify_text("mobile_running", url=f"http://{handle.ip}:{handle.port}")
    return handle


def stop_mobile_server():
    handle = mobile_state.get("handle")
    if handle is None:
        return
    try:
        handle.stop()
    except Exception:
        logging.exception("Could not stop the mobile server")
    mobile_state["handle"] = None


def refresh_mobile_pin():
    handle = mobile_state.get("handle")
    if handle is None:
        return
    handle.new_pin()


def notify_text(key, **values):
    # Like notify() but only sets the desktop status line (no English dup in the log)
    set_status(tr(key, **values))


# ======================================================================================
#  Local League client service (feeds the champ-select window of desktop_ui)
#  LocalLCUService (lcu_service.py) only makes outgoing calls to the local League client:
#  no web server, no open port, independent of enable_remote.
# ======================================================================================
lcu_state = {"service": None}

BUNDLED_DATA_FILES = ("champion_builds.json", "bans_tierlist.json", "rune_templates.json", "builds_config.json")


def _seed_bundled_data():
    """Garantiza que los datos base existen en la carpeta de datos del usuario (ya se hizo al importar; es idempotente)."""
    result = app_paths.ensure_user_data()
    for name in result["failed"]:
        logging.warning("Could not seed %s", name)


def lcu_service():
    """Started on first use (daemon thread); the champ-select window and the header badge share it."""
    if lcu_state["service"] is None:
        from lcu_service import LocalLCUService
        _seed_bundled_data()
        service = LocalLCUService(data_dir=app_paths.user_dir())
        service.start()
        lcu_state["service"] = service
    return lcu_state["service"]


def stop_lcu_service():
    service = lcu_state.get("service")
    lcu_state["service"] = None
    if service is not None:
        try:
            service.stop()
        except Exception:
            logging.debug("Could not stop the local LCU service")


def _on_main_exit():
    try:
        stop_mobile_server()
    except Exception:
        pass
    stop_lcu_service()


import atexit
atexit.register(_on_main_exit)


def main():
    # Everything above is the headless core; the whole interface lives in desktop_ui (pywebview).
    riot_api_ensure_config()
    if _first_run["on"]:
        settings["language"] = detect_system_language()
        save_settings()
    import desktop_ui
    desktop_ui.run(sys.modules[__name__])


if __name__ == "__main__":
    main()