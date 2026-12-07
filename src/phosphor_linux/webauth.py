"""The login for the web page: one password, a signed session cookie, and a brake on guessing.

Off until a password is set (``phosphor-linux web password``). The password is kept as a scrypt
hash in ``paths.web_auth_file()`` (readable by its owner only), beside the secret that signs
session cookies. Sessions are stateless: the cookie carries its own expiry and a signature, so
they survive a restart of the service, and setting a new password replaces the secret, which
signs everybody out. Standard library only.

The page is plain HTTP. On a tailnet the traffic is encrypted by the tailnet; on an ordinary home
network the password crosses it unencrypted, so use one that is not used anywhere else.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from phosphor_linux import paths, store

COOKIE_NAME = "phosphor_session"
SESSION_SECONDS = 30 * 24 * 3600
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 1024  # scrypt of a megabyte-long guess is a cheap way to keep a server busy

SCRYPT_N, SCRYPT_R, SCRYPT_P, KEY_LENGTH = 2**14, 8, 1, 32

FREE_ATTEMPTS = 5  # wrong passwords from one address before it has to wait
MAX_WAIT_SECONDS = 300.0
FORGET_AFTER_SECONDS = 3600.0
TRACKED_ADDRESSES = 1024


class AuthError(Exception):
    """A password that cannot be accepted; the message is plain language."""


@dataclass(frozen=True)
class Record:
    salt: bytes
    digest: bytes
    secret: bytes
    n: int = SCRYPT_N
    r: int = SCRYPT_R
    p: int = SCRYPT_P


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=KEY_LENGTH, maxmem=64 * 1024 * 1024)


def load() -> Optional[Record]:
    """The stored password record, or None when no password is set (or the file is unusable)."""
    data = store.read_json(paths.web_auth_file(), None)
    if not isinstance(data, dict):
        return None
    try:
        record = Record(
            salt=bytes.fromhex(data["salt"]), digest=bytes.fromhex(data["hash"]), secret=bytes.fromhex(data["secret"]),
            n=int(data.get("n", SCRYPT_N)), r=int(data.get("r", SCRYPT_R)), p=int(data.get("p", SCRYPT_P)),
        )
    except (KeyError, TypeError, ValueError):
        return None
    return record if record.salt and record.digest and record.secret else None


def has_password() -> bool:
    return load() is not None


def set_password(password: str) -> None:
    """Store a new password. Everyone who was signed in has to sign in again."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(f"Use a password of at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AuthError(f"Use a password of at most {MAX_PASSWORD_LENGTH} characters.")
    salt = secrets.token_bytes(16)
    path = paths.web_auth_file()
    store.write_json(path, {
        "salt": salt.hex(), "hash": _derive(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P).hex(),
        "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P, "secret": secrets.token_bytes(32).hex(),
    })
    os.chmod(path, 0o600)


def clear_password() -> bool:
    """Remove the password, which switches the login off. True when there was one."""
    try:
        paths.web_auth_file().unlink()
    except FileNotFoundError:
        return False
    return True


def password_matches(record: Record, password: str) -> bool:
    if not password or len(password) > MAX_PASSWORD_LENGTH:
        return False
    try:
        digest = _derive(password, record.salt, record.n, record.r, record.p)
    except ValueError:  # parameters in the file that scrypt refuses
        return False
    return hmac.compare_digest(digest, record.digest)


# -- sessions ------------------------------------------------------------------------


def _sign(secret: bytes, payload: str) -> str:
    return hmac.new(secret, payload.encode("ascii"), hashlib.sha256).hexdigest()


def new_session(record: Record, now: Optional[float] = None) -> str:
    expires = int((time.time() if now is None else now) + SESSION_SECONDS)
    payload = f"{expires}.{secrets.token_hex(8)}"
    return f"{payload}.{_sign(record.secret, payload)}"


def session_valid(record: Record, token: str, now: Optional[float] = None) -> bool:
    payload, _, signature = token.rpartition(".")
    if not payload or not signature or not payload.isascii():
        return False
    if not hmac.compare_digest(_sign(record.secret, payload), signature):
        return False
    try:
        expires = int(payload.split(".", 1)[0])
    except ValueError:
        return False
    return (time.time() if now is None else now) < expires


def session_from_cookie_header(header: str) -> str:
    """Our cookie's value out of a Cookie request header ('' when it is not there)."""
    for part in header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE_NAME:
            return value.strip()
    return ""


def session_cookie(token: str) -> str:
    """The Set-Cookie value that signs a browser in. Not readable by scripts, never sent cross-site."""
    return f"{COOKIE_NAME}={token}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; SameSite=Strict"


def expired_cookie() -> str:
    return f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"


# -- a brake on guessing -------------------------------------------------------------


class Throttle:
    """Makes each address wait longer and longer after a handful of wrong passwords.

    Counted per address so that somebody guessing from one machine cannot lock the owner out
    from another. Memory is bounded: the oldest entries go first.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[str, tuple[int, float]] = {}  # address -> (wrong guesses, time of the last)

    def wait_seconds(self, address: str) -> float:
        """How long this address still has to wait before its next try; 0 when it may try now."""
        with self._lock:
            count, last = self._failures.get(address, (0, 0.0))
            now = self._clock()
            if count and now - last > FORGET_AFTER_SECONDS:
                del self._failures[address]
                return 0.0
            if count < FREE_ATTEMPTS:
                return 0.0
            penalty = min(MAX_WAIT_SECONDS, 2.0 ** (count - FREE_ATTEMPTS + 1))
            return max(0.0, last + penalty - now)

    def failed(self, address: str) -> None:
        with self._lock:
            count, _ = self._failures.pop(address, (0, 0.0))
            self._failures[address] = (count + 1, self._clock())
            while len(self._failures) > TRACKED_ADDRESSES:
                del self._failures[next(iter(self._failures))]

    def succeeded(self, address: str) -> None:
        with self._lock:
            self._failures.pop(address, None)
