"""
securebox.py - local encryption with the Python standard library only (no third-party packages).

Replaces `cryptography.fernet` so the packaged .exe never needs the Rust extension (`_rust`) of that package.

* seal / open_      authenticated encryption: HMAC-SHA256 in counter mode (keystream) + encrypt-then-MAC.
                    Token format:  "AE1." + urlsafe-base64( nonce[16] | ciphertext | mac[32] )
* derive_key        master password -> 32-byte key with scrypt (hashlib.scrypt, same RFC 7914 output as before).
* obfuscation_key   key derived from a public seed (optional Riot API key at rest: NOT a secret, only keeps it
                    out of plain sight in %APPDATA%).
* Legacy tokens     "gAAAA..." Fernet tokens written by earlier builds are still READ (pure-Python AES-128-CBC +
                    HMAC check, decrypt only) so existing accounts.enc / mobile_tokens.json / riot_api_config.json
                    keep working. Everything new is written in the AE1 format.
"""
import base64
import hashlib
import hmac
import os

PREFIX = "AE1."
_NONCE_LEN = 16
_MAC_LEN = 32


class InvalidToken(Exception):
    """Wrong key, corrupted data or unknown format."""


# ---------------------------------------------------------------------------------------------------------
#  Keys
# ---------------------------------------------------------------------------------------------------------
def derive_key(password, salt, n, r, p):
    """32-byte key from a master password (scrypt is deliberately slow). Same bytes as the old Scrypt KDF."""
    if not (isinstance(n, int) and isinstance(r, int) and isinstance(p, int)) or not (2 <= n <= 2 ** 20 and n & (n - 1) == 0):
        raise ValueError("invalid scrypt parameters")
    if not (1 <= r <= 32 and 1 <= p <= 16):
        raise ValueError("invalid scrypt parameters")
    maxmem = 128 * r * (n + p + 2) + (1 << 20)
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=maxmem, dklen=32)


def obfuscation_key(seed):
    """Key from a fixed public seed (same raw bytes the old Fernet key was made of)."""
    return hashlib.sha256(seed).digest()


# ---------------------------------------------------------------------------------------------------------
#  AE1: HMAC-SHA256 counter-mode keystream + encrypt-then-MAC
# ---------------------------------------------------------------------------------------------------------
def _subkeys(key):
    if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
        raise ValueError("the key must be 32 bytes")
    return (hashlib.sha256(b"AetherClient/enc/" + bytes(key)).digest(),
            hashlib.sha256(b"AetherClient/mac/" + bytes(key)).digest())


def _keystream(enc_key, nonce, length):
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(enc_key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def _xor(data, stream):
    return (int.from_bytes(data, "big") ^ int.from_bytes(stream, "big")).to_bytes(len(data), "big") if data else b""


def seal(key, plaintext):
    """bytes -> 'AE1.…' token (str)."""
    enc_key, mac_key = _subkeys(key)
    nonce = os.urandom(_NONCE_LEN)
    ciphertext = _xor(plaintext, _keystream(enc_key, nonce, len(plaintext)))
    mac = hmac.new(mac_key, PREFIX.encode() + nonce + ciphertext, hashlib.sha256).digest()
    return PREFIX + base64.urlsafe_b64encode(nonce + ciphertext + mac).decode("ascii")


def open_(key, token):
    """'AE1.…' (or legacy Fernet) token -> bytes. Raises InvalidToken for anything that does not verify."""
    if isinstance(token, (bytes, bytearray)):
        token = bytes(token).decode("ascii", "ignore")
    if not isinstance(token, str):
        raise InvalidToken("not a token")
    token = token.strip()
    try:
        if token.startswith(PREFIX):
            raw = base64.urlsafe_b64decode(token[len(PREFIX):].encode("ascii"))
            if len(raw) < _NONCE_LEN + _MAC_LEN:
                raise InvalidToken("token too short")
            nonce, ciphertext, mac = raw[:_NONCE_LEN], raw[_NONCE_LEN:-_MAC_LEN], raw[-_MAC_LEN:]
            enc_key, mac_key = _subkeys(key)
            expected = hmac.new(mac_key, PREFIX.encode() + nonce + ciphertext, hashlib.sha256).digest()
            if not hmac.compare_digest(mac, expected):
                raise InvalidToken("wrong key or corrupted data")
            return _xor(ciphertext, _keystream(enc_key, nonce, len(ciphertext)))
        if token.startswith("gAAAA"):
            return _fernet_open(key, token)
    except InvalidToken:
        raise
    except Exception as exc:                       # bad base64, bad padding, wrong key length...
        raise InvalidToken(str(exc)) from None
    raise InvalidToken("unknown token format")


def is_legacy(token):
    return isinstance(token, str) and token.strip().startswith("gAAAA")


def seal_text(key, text):
    return seal(key, text.encode("utf-8"))


def open_text(key, token):
    return open_(key, token).decode("utf-8")


# ---------------------------------------------------------------------------------------------------------
#  Legacy Fernet (decrypt only): version 0x80 | timestamp[8] | IV[16] | AES-128-CBC ciphertext | HMAC-SHA256[32]
#  Fernet key (32 bytes) = signing key [0:16] + encryption key [16:32].
# ---------------------------------------------------------------------------------------------------------
def _fernet_open(key, token):
    raw = base64.urlsafe_b64decode(token.encode("ascii"))
    if len(raw) < 1 + 8 + 16 + 16 + 32 or raw[0] != 0x80:
        raise InvalidToken("not a Fernet token")
    signing_key, encryption_key = bytes(key[:16]), bytes(key[16:])
    if not hmac.compare_digest(hmac.new(signing_key, raw[:-32], hashlib.sha256).digest(), raw[-32:]):
        raise InvalidToken("wrong key or corrupted data")
    iv, body = raw[9:25], raw[25:-32]
    if not body or len(body) % 16:
        raise InvalidToken("bad ciphertext length")
    plain = _aes128_cbc_decrypt(encryption_key, iv, body)
    pad = plain[-1]
    if not 1 <= pad <= 16 or plain[-pad:] != bytes([pad]) * pad:
        raise InvalidToken("bad padding")
    return plain[:-pad]


def _build_aes_tables():
    sbox = [0] * 256
    p = q = 1
    while True:
        p = (p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)) & 0xFF      # p *= 3
        q ^= (q << 1) & 0xFF
        q ^= (q << 2) & 0xFF
        q ^= (q << 4) & 0xFF                                                # q /= 3
        if q & 0x80:
            q ^= 0x09
        rot = lambda v, s: ((v << s) | (v >> (8 - s))) & 0xFF
        sbox[p] = (q ^ rot(q, 1) ^ rot(q, 2) ^ rot(q, 3) ^ rot(q, 4) ^ 0x63) & 0xFF
        if p == 1:
            break
    sbox[0] = 0x63
    inv = [0] * 256
    for i, v in enumerate(sbox):
        inv[v] = i

    def mul(a, b):
        r = 0
        while b:
            if b & 1:
                r ^= a
            a = ((a << 1) ^ 0x11B) & 0x1FF if a & 0x80 else a << 1
            b >>= 1
        return r & 0xFF
    return sbox, inv, [[mul(i, m) for i in range(256)] for m in (9, 11, 13, 14)]


_SBOX, _INV_SBOX, (_M9, _M11, _M13, _M14) = _build_aes_tables()


def _expand_key_128(key):
    words = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        w = list(words[i - 1])
        if i % 4 == 0:
            w = w[1:] + w[:1]
            w = [_SBOX[b] for b in w]
            w[0] ^= rcon
            rcon = ((rcon << 1) ^ 0x11B) & 0xFF if rcon & 0x80 else rcon << 1
        words.append([a ^ b for a, b in zip(words[i - 4], w)])
    return [sum(words[r * 4:r * 4 + 4], []) for r in range(11)]


def _aes128_decrypt_block(round_keys, block):
    s = [b ^ k for b, k in zip(block, round_keys[10])]
    for rnd in range(9, -1, -1):
        s = [s[(i % 4) + 4 * (((i // 4) - (i % 4)) % 4)] for i in range(16)]    # InvShiftRows
        s = [_INV_SBOX[b] for b in s]                                           # InvSubBytes
        s = [b ^ k for b, k in zip(s, round_keys[rnd])]                         # AddRoundKey
        if rnd:
            t = []
            for c in range(0, 16, 4):                                           # InvMixColumns
                a0, a1, a2, a3 = s[c:c + 4]
                t += [_M14[a0] ^ _M11[a1] ^ _M13[a2] ^ _M9[a3],
                      _M9[a0] ^ _M14[a1] ^ _M11[a2] ^ _M13[a3],
                      _M13[a0] ^ _M9[a1] ^ _M14[a2] ^ _M11[a3],
                      _M11[a0] ^ _M13[a1] ^ _M9[a2] ^ _M14[a3]]
            s = t
    return bytes(s)


def _aes128_cbc_decrypt(key, iv, data):
    round_keys = _expand_key_128(key)
    out, prev = bytearray(), iv
    for i in range(0, len(data), 16):
        block = data[i:i + 16]
        out += bytes(a ^ b for a, b in zip(_aes128_decrypt_block(round_keys, block), prev))
        prev = block
    return bytes(out)
