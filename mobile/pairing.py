"""
Simple PIN + token pairing for the mobile companion.

Flow:
1. The desktop UI calls ``generate_pin()`` to get a fresh PIN (6 digits), valid for 90 seconds.
   The PIN is shown on screen (and inside the QR code).
2. The phone POSTs ``{"pin": "123456", "device": "<ua>"}`` to ``/api/pair``.
3. On success, the server returns a long-lived session token, which the phone stores.
4. Every later request / WebSocket carries this token; the server checks it with ``is_valid_token``.

Tokens are kept in a small file so pairings survive AutoLogger restarts. The file is ENCRYPTED with
the same protection as accounts.enc (the app passes a ``crypto`` object with ``seal(bytes) -> dict`` and
``unseal(dict) -> bytes``). Without ``crypto`` nothing is written to disk: pairings live in memory only.
A legacy plain-text file is migrated to the encrypted format the first time it is read.
"""

import json
import logging
import os
import secrets
import string
import time
import threading
from typing import Optional

PIN_LIFETIME_SECONDS = 90
TOKEN_FILE_NAME = "mobile_tokens.json"
logger = logging.getLogger("autologger.mobile.pairing")   # never log tokens, PINs or file contents here


class PairingStore:
    def __init__(self, directory: str, crypto=None):
        self.path = os.path.join(directory, TOKEN_FILE_NAME)
        self._crypto = crypto
        self._unreadable = False                # the file exists but could not be opened
        self._lock = threading.Lock()
        self._pins: dict[str, dict] = {}        # pin -> {expires_at}
        self._tokens: dict[str, dict] = {}      # token -> {device, paired_at, last_seen}
        self._load()

    # ---- disk --------------------------------------------------------------
    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("unexpected content")
        except (OSError, ValueError):
            self._tokens = {}
            self._unreadable = True
            logger.warning("mobile_tokens.json is unreadable; phones will have to pair again")
            return
        if "tokens" in data and "data" not in data:
            # Legacy plain-text file: keep the pairings working and re-save them encrypted right away
            self._tokens = {k: v for k, v in data.get("tokens", {}).items() if isinstance(v, dict)}
            if self._crypto is not None and self._save():
                logger.info("mobile_tokens.json migrated to the encrypted format")
            return
        if self._crypto is None:
            self._unreadable = True
            logger.warning("mobile_tokens.json is encrypted and no key is available; pairings not loaded")
            return
        try:
            inner = json.loads(self._crypto.unseal(data).decode("utf-8"))
            self._tokens = {k: v for k, v in inner.get("tokens", {}).items() if isinstance(v, dict)}
        except Exception:
            # Deliberately no exc_info / no message: a decryption error must not echo any content
            self._tokens = {}
            self._unreadable = True
            logger.warning("mobile_tokens.json could not be decrypted (protection changed?); "
                           "phones will have to pair again")

    def _save(self) -> bool:
        if self._crypto is None:
            return False                        # never write tokens in clear text
        tmp = self.path + ".tmp"
        try:
            record = self._crypto.seal(json.dumps({"tokens": self._tokens}).encode("utf-8"))
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(record, f, indent=2)
            os.replace(tmp, self.path)          # atomic: never a half-written file
            self._unreadable = False
            return True
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            logger.warning("mobile_tokens.json could not be saved; pairings last until the app closes")
            return False

    def resave(self) -> None:
        """Write the pairings again with the current key (after the accounts protection changed)."""
        with self._lock:
            if not self._unreadable:
                self._save()

    # ---- PIN side ----------------------------------------------------------
    def generate_pin(self) -> str:
        """Generate a one-shot 6-digit PIN that expires in PIN_LIFETIME_SECONDS."""
        with self._lock:
            # Trim expired PINs opportunistically
            now = time.time()
            self._pins = {p: v for p, v in self._pins.items() if v["expires_at"] > now}
            # Generate until we get a non-colliding one (near-zero collision risk)
            while True:
                pin = "".join(secrets.choice(string.digits) for _ in range(6))
                if pin not in self._pins:
                    break
            self._pins[pin] = {"expires_at": now + PIN_LIFETIME_SECONDS}
            return pin

    def consume_pin(self, pin: str) -> bool:
        """Spend a PIN: returns True if it was valid, False otherwise. Each PIN works only once."""
        with self._lock:
            entry = self._pins.pop(pin, None)
            if entry is None:
                return False
            return entry["expires_at"] > time.time()

    def clear_pins(self) -> None:
        with self._lock:
            self._pins.clear()

    # ---- Token side --------------------------------------------------------
    def new_token(self, device: str) -> str:
        with self._lock:
            token = secrets.token_urlsafe(32)
            self._tokens[token] = {
                "device": device[:120],
                "paired_at": time.time(),
                "last_seen": time.time(),
            }
            self._save()
            return token

    def is_valid_token(self, token: Optional[str]) -> bool:
        if not token:
            return False
        with self._lock:
            entry = self._tokens.get(token)
            if entry is None:
                return False
            entry["last_seen"] = time.time()
            return True

    def revoke_token(self, token: str) -> None:
        with self._lock:
            self._tokens.pop(token, None)
            self._save()

    def revoke_all(self) -> None:
        with self._lock:
            self._tokens.clear()
            if not self._save():
                try:
                    os.remove(self.path)        # could not seal an empty file: just drop the old one
                except OSError:
                    pass

    def paired_devices(self) -> list[dict]:
        with self._lock:
            return [
                {"device": v["device"], "paired_at": v["paired_at"], "last_seen": v["last_seen"]}
                for v in self._tokens.values()
            ]
