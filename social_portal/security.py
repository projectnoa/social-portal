"""Passwords, key files, encryption of stored secrets, setup codes and login throttling."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**15, 8, 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024
MIN_PASSWORD_LENGTH = 10


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
                            maxmem=_SCRYPT_MAXMEM, dklen=32)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = _unb64(digest)
        actual = hashlib.scrypt(password.encode(), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
                                maxmem=_SCRYPT_MAXMEM, dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def load_or_create_key(path: Path, factory) -> bytes:
    """Read a key file, creating it (mode 0600) with factory() on first use."""
    try:
        return path.read_bytes().strip()
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    key = factory()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:  # created by another process in the meantime
        return path.read_bytes().strip()
    with os.fdopen(fd, "wb") as fh:
        fh.write(key + b"\n")
    return key


class SecretBox:
    """Encrypts secrets (tokens, passwords) before they go into the database."""

    def __init__(self, key: bytes):
        self._fernet = Fernet(key)

    @classmethod
    def from_keyfile(cls, path: Path) -> SecretBox:
        return cls(load_or_create_key(path, Fernet.generate_key))

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken as exc:
            raise ValueError("stored secret can't be decrypted (was the key file replaced?)") from exc


_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I


def new_setup_code() -> str:
    raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(12))
    return "-".join(raw[i:i + 4] for i in range(0, 12, 4))


def normalize_code(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch.isalnum())


def codes_match(given: str, expected: str) -> bool:
    return hmac.compare_digest(normalize_code(given).encode(), normalize_code(expected).encode())


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


class LoginThrottle:
    """After a few wrong passwords from one address, make it wait (doubling, max 15 min)."""

    FREE_ATTEMPTS = 5
    MAX_WAIT = 15 * 60

    def __init__(self) -> None:
        self._failures: dict[str, tuple[int, float]] = {}

    def wait_seconds(self, key: str, now: float | None = None) -> int:
        now = time.time() if now is None else now
        count, last = self._failures.get(key, (0, 0.0))
        if count < self.FREE_ATTEMPTS:
            return 0
        wait = min(self.MAX_WAIT, 2 ** (count - self.FREE_ATTEMPTS) * 15)
        return max(0, int(last + wait - now))

    def failed(self, key: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        count, _ = self._failures.get(key, (0, 0.0))
        self._failures[key] = (count + 1, now)

    def succeeded(self, key: str) -> None:
        self._failures.pop(key, None)
