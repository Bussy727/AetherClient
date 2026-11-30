<div align="center">

<img src="assets/logo.png" alt="AetherClient" width="120">

# AetherClient

**A local-first companion for the Riot Games client: encrypted account vault, champion select assistant and match tracker.**

[Download](https://github.com/Bussy727/AetherClient/releases) · [Report a bug](https://github.com/Bussy727/AetherClient/issues) · [Proxy backend](proxy/README.md)

</div>

---

## Overview

AetherClient is a Windows desktop application written in Python (UI built with [pywebview](https://pywebview.flowrl.com/) / Microsoft Edge WebView2). Everything runs on your machine: your accounts are encrypted locally, the champion select panel reads the local League client, and the match tracker talks to a Riot API proxy so that **no Riot API key is ever shipped with the app**.

## Features

- **Champion select assistant** – a floating panel opens when you enter champion select and shows teams, bans, builds, runes and matchups for your pick. Items, runes and summoner spells are imported into the client **only when you press the button** – nothing is picked, banned, locked or accepted for you.
- **Match tracker** – look up summoners, ranks and recent matches. Data comes from the official AetherClient proxy, which is preconfigured so the Tracker works from the first launch.
- **Encrypted account vault** – save multiple Riot accounts protected by a master password (or Windows data protection) and launch League of Legends or VALORANT after an assisted login.
- **Patch-based tier list** – builds, runes and matchups bundled with each release (`champion_builds.json`).
- **System tray and autostart** – optional; closing the window keeps AetherClient in the tray.
- **Optional mobile companion (off by default)** – a small local web server lets your phone import a build or rune page. Pair it by scanning a QR code (same Wi-Fi network; allow the Windows Firewall prompt on first launch).
- **Advanced settings (optional)** – *Settings → Tracker (Riot API) → Advanced* lets you point the Tracker to your own proxy or use a local API key. The card shows *Official server active* or *Custom configuration*, with a *Restore official* button.

## Getting started

### Download the executable

1. Go to the [Releases](https://github.com/Bussy727/AetherClient/releases) page and download `AetherClient.exe`.
2. Run it and complete the master password setup.

The executable needs the Microsoft Edge WebView2 Runtime, included in Windows 11 and in current versions of Edge. Settings and data are stored in `%APPDATA%\AetherClient`.

### Run from source

Requires Windows and Python 3.10 or newer.

```bash
git clone https://github.com/Bussy727/AetherClient.git
cd AetherClient
pip install -r requirements.txt
py aetherclient.py
```

To build the executable yourself run `build_exe.bat`. It first runs `scripts/audit_secrets.py` and aborts if anything sensitive would be packaged.

## Project structure

```text
aetherclient.py        Application core and entry point
desktop_ui/            pywebview interface (bridge.py + HTML/CSS/JS in assets/)
mobile/                Optional local server for the mobile companion, LCU and Riot API clients
tracker_core.py        Tracker logic and local cache
lcu_service.py         Read-only access to the local League client
ai_score.py            Performance scoring helpers
paths.py               User data locations (%APPDATA%\AetherClient) and first-run setup
tray.py, autostart.py  System tray icon and Windows autostart
champion_builds.json   Bundled builds, runes and matchups
assets/                Icons and login recognition templates
proxy/                 Cloudflare Worker used as the Riot API proxy
docs/                  Landing page (GitHub Pages)
scripts/               audit_secrets.py – pre-publish secret scanner
build_exe.bat          PyInstaller build script
```

## Privacy and security

- **No Riot API key is embedded** in the source code, the executable or the repository. The official proxy keeps the key as a server-side secret; the app sends none. If you provide your own key it is stored encrypted on your PC, never in the project folder.
- Account credentials and mobile pairing tokens are encrypted locally and are never written to logs.
- The mobile companion is disabled by default and can only import builds and rune pages. It cannot accept matches, queue, pick or ban.
- AetherClient draws no overlay in game and does not read game memory.
- The project is open source so you can inspect exactly what runs on your machine. Run `python scripts/audit_secrets.py` before publishing a fork.

## Limitations

- Windows only.
- Assisted login uses image recognition, so it depends on the Riot Client language, display scaling and resolution. Login templates for English and Spanish are included; other languages can be captured from *Settings*.
- Riot Client updates may change the login screen and require new templates.

## Disclaimer

AetherClient is an independent, community-developed project. Assisted login simulates mouse and keyboard input in the Riot Client, and using third-party tools can carry risk for your accounts. You use AetherClient at your own risk and the authors are not responsible for any penalty or consequence arising from its use.

*AetherClient isn't endorsed by Riot Games and doesn't reflect the views or opinions of Riot Games or anyone officially involved in producing or managing Riot Games properties. Riot Games, and all associated properties are trademarks or registered trademarks of Riot Games, Inc.*

## License

Released under the [MIT License](LICENSE).
