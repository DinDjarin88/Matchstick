"""The login for the web page: accounts with their own devices, signed session cookies, a brake on guessing.

Off until the admin password is set (``matchstick web password``). After that there is always an
account called ``admin``, which sees every device and manages the other accounts. Any other account
sees and backs up only the devices the admin has given it; a device belongs to one account at most.
The admin can also cap the storage an account's backups may take (``Account.quota``); the web page
enforces it, see `web.WebApp`.

Everything is kept in ``paths.web_accounts_file()`` (readable by its owner only): per account a
scrypt hash of the password, whether it is an admin, and its devices; plus the secret that signs
session cookies. Sessions are stateless: the cookie carries the account's name, its own expiry and
a signature, so they survive a restart of the service. The signature also covers the account's
password salt, so a new password signs that account out everywhere, and nobody else.

If the file is there but cannot be read, the login stays on and nobody can sign in, until
``matchstick web password`` writes a fresh one: a damaged file must not open the page.

The page is plain HTTP. On a tailnet the traffic is encrypted by the tailnet; on an ordinary home
network passwords cross it unencrypted, so use ones that are not used anywhere else.
Standard library only.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional

from matchstick import paths, store

ADMIN = "admin"  # the default account: it exists whenever the login is on, and cannot be removed
COOKIE_NAME = "matchstick_session"
SESSION_SECONDS = 30 * 24 * 3600
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 1024  # scrypt of a megabyte-long guess is a cheap way to keep a server busy
NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
MAX_ACCOUNTS = 100

SCRYPT_N, SCRYPT_R, SCRYPT_P, KEY_LENGTH = 2**14, 8, 1, 32

FREE_ATTEMPTS = 5  # wrong passwords from one address before it has to wait
MAX_WAIT_SECONDS = 300.0
FORGET_AFTER_SECONDS = 3600.0
TRACKED_ADDRESSES = 1024


class AuthError(Exception):
    """Something about an account that cannot be accepted; the message is plain language."""


@dataclass(frozen=True)
class Account:
    name: str
    salt: bytes
    digest: bytes
    admin: bool = False
    devices: tuple[str, ...] = ()
    quota: Optional[int] = None  # bytes the backups of this account's devices may take; None: no limit
    n: int = SCRYPT_N
    r: int = SCRYPT_R
    p: int = SCRYPT_P

    def may_use(self, udid: str) -> bool:
        """An admin may use every device; anyone else only their own."""
        return self.admin or any(_same(udid, mine) for mine in self.devices)


@dataclass(frozen=True)
class Book:
    """Every account, and the secret that signs sessions."""

    secret: bytes
    accounts: dict[str, Account] = field(default_factory=dict)

    def get(self, name: str) -> Optional[Account]:
        return self.accounts.get(clean_name(name))

    def owner_of(self, udid: str) -> str:
        """The name of the account a device belongs to, or '' when it belongs to nobody."""
        for account in self.accounts.values():
            if any(_same(udid, mine) for mine in account.devices):
                return account.name
        return ""


def _same(a: str, b: str) -> bool:
    return a.replace("-", "").lower() == b.replace("-", "").lower()


def clean_name(name: str) -> str:
    return str(name or "").strip().lower()


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=KEY_LENGTH, maxmem=64 * 1024 * 1024)


def _check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(f"Use a password of at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AuthError(f"Use a password of at most {MAX_PASSWORD_LENGTH} characters.")


def _check_name(name: str) -> str:
    name = clean_name(name)
    if not NAME_PATTERN.fullmatch(name):
        raise AuthError("An account name is 1 to 32 characters: small letters, digits, '-' and '_', starting with a letter or digit.")
    return name


def _hashed(name: str, password: str, admin: bool, devices: tuple[str, ...] = (), quota: Optional[int] = None) -> Account:
    _check_password(password)
    salt = secrets.token_bytes(16)
    digest = _derive(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return Account(name=name, salt=salt, digest=digest, admin=admin, devices=devices, quota=quota)


# -- the file ------------------------------------------------------------------------


def _account_from(name: str, data: Any) -> Account:
    return Account(
        name=name, salt=bytes.fromhex(data["salt"]), digest=bytes.fromhex(data["hash"]),
        admin=bool(data.get("admin", False)), devices=tuple(str(u) for u in data.get("devices", []) if u),
        quota=int(data["quota"]) if isinstance(data.get("quota"), (int, float)) and data["quota"] > 0 else None,
        n=int(data.get("n", SCRYPT_N)), r=int(data.get("r", SCRYPT_R)), p=int(data.get("p", SCRYPT_P)),
    )


def _parse(data: Any) -> Book:
    """The book in a parsed file. Raises on anything that is not a usable one."""
    secret = bytes.fromhex(data["secret"])
    accounts = {}
    for name, entry in data["accounts"].items():
        if not NAME_PATTERN.fullmatch(name):
            raise ValueError(name)
        accounts[name] = _account_from(name, entry)
    if not secret or ADMIN not in accounts or not accounts[ADMIN].salt or not accounts[ADMIN].digest:
        raise ValueError("no admin")
    return Book(secret=secret, accounts=accounts)


def _from_single_password_file() -> Optional[Book]:
    """The file an earlier version wrote, with one password and no accounts: that password is the admin's."""
    data = store.read_json(paths.web_auth_file(), None)
    try:
        admin = _account_from(ADMIN, {**data, "admin": True})
        book = Book(secret=bytes.fromhex(data["secret"]), accounts={ADMIN: admin})
    except (KeyError, TypeError, ValueError):
        return None
    return book if book.secret and admin.salt and admin.digest else None


def load() -> Optional[Book]:
    """Every account, or None while the login is off.

    A file that is there but unusable gives a book with no accounts: the login is on and nobody
    gets in.
    """
    path = paths.web_accounts_file()
    if not path.exists():
        return _from_single_password_file()
    try:
        return _parse(store.read_json(path, None))
    except (KeyError, TypeError, ValueError, AttributeError):
        return Book(secret=secrets.token_bytes(32))


def _save(book: Book) -> None:
    path = paths.web_accounts_file()
    store.write_json(path, {
        "version": 1,
        "secret": book.secret.hex(),
        "accounts": {
            a.name: {"salt": a.salt.hex(), "hash": a.digest.hex(), "n": a.n, "r": a.r, "p": a.p,
                     "admin": a.admin, "devices": list(a.devices), "quota": a.quota}
            for a in book.accounts.values()
        },
    })
    os.chmod(path, 0o600)
    with_old = paths.web_auth_file()
    if with_old.exists():  # carried over into the accounts file; one source of truth
        with_old.unlink()


def _change(edit: Callable[[Optional[Book]], Book]) -> Book:
    """Read, change and write the accounts under a lock, so two changes at once cannot lose one."""
    with store.file_lock(paths.web_accounts_file().with_suffix(".lock")):
        book = load()
        if book is not None and not book.accounts:
            book = None  # an unusable file: start again rather than build on it
        changed = edit(book)
        _save(changed)
        return changed


def has_password() -> bool:
    """Is the login on?"""
    return load() is not None


# -- changing accounts -----------------------------------------------------------------


def set_password(password: str, name: str = ADMIN) -> None:
    """Give an account a new password; whoever was signed in to it has to sign in again.

    Setting the admin's password while the login is off is what switches the login on.
    """
    name = clean_name(name)
    _check_password(password)

    def edit(book: Optional[Book]) -> Book:
        if book is None:
            if name != ADMIN:
                raise AuthError(f"Set the admin password first (matchstick web password); then add '{name}'.")
            return Book(secret=secrets.token_bytes(32), accounts={ADMIN: _hashed(ADMIN, password, admin=True)})
        old = book.accounts.get(name)
        if old is None:
            raise AuthError(f"There is no account called '{name}'.")
        return replace(book, accounts={**book.accounts, name: _hashed(name, password, old.admin, old.devices, old.quota)})

    _change(edit)


def add_account(name: str, password: str, admin: bool = False) -> None:
    name = _check_name(name)
    _check_password(password)

    def edit(book: Optional[Book]) -> Book:
        if book is None:
            raise AuthError("Set the admin password first (matchstick web password); then add other accounts.")
        if name in book.accounts:
            raise AuthError(f"There is already an account called '{name}'.")
        if len(book.accounts) >= MAX_ACCOUNTS:
            raise AuthError(f"There are already {MAX_ACCOUNTS} accounts.")
        return replace(book, accounts={**book.accounts, name: _hashed(name, password, admin)})

    _change(edit)


def remove_account(name: str) -> None:
    """Remove an account. Its devices go back to belonging to nobody (the admin still sees them)."""
    name = clean_name(name)

    def edit(book: Optional[Book]) -> Book:
        if book is None or name not in book.accounts:
            raise AuthError(f"There is no account called '{name}'.")
        if name == ADMIN:
            raise AuthError("The admin account cannot be removed. To switch the login off: matchstick web password --remove")
        return replace(book, accounts={k: v for k, v in book.accounts.items() if k != name})

    _change(edit)


def set_quota(name: str, quota: Optional[int]) -> None:
    """Limit the storage the backups of an account's devices may take, in bytes. None lifts the limit."""
    name = clean_name(name)
    if quota is not None and (isinstance(quota, bool) or not isinstance(quota, int) or quota <= 0):
        raise AuthError("A quota is a size greater than zero, or nothing for no limit.")

    def edit(book: Optional[Book]) -> Book:
        if book is None or name not in book.accounts:
            raise AuthError(f"There is no account called '{name}'.")
        return replace(book, accounts={**book.accounts, name: replace(book.accounts[name], quota=quota)})

    _change(edit)


def assign(udid: str, name: str) -> None:
    """Give a device to an account, taking it from whoever had it."""
    name = clean_name(name)
    udid = str(udid or "").strip()
    if not udid:
        raise AuthError("Say which device.")

    def edit(book: Optional[Book]) -> Book:
        if book is None or name not in book.accounts:
            raise AuthError(f"There is no account called '{name}'.")
        accounts = {
            k: replace(v, devices=tuple(u for u in v.devices if not _same(u, udid)) + ((udid,) if k == name else ()))
            for k, v in book.accounts.items()
        }
        return replace(book, accounts=accounts)

    _change(edit)


def unassign(udid: str) -> bool:
    """Take a device away from its account. True when it belonged to one."""
    had = False

    def edit(book: Optional[Book]) -> Book:
        nonlocal had
        if book is None:
            raise AuthError("There are no accounts.")
        had = bool(book.owner_of(udid))
        return replace(book, accounts={
            k: replace(v, devices=tuple(u for u in v.devices if not _same(u, udid))) for k, v in book.accounts.items()
        })

    _change(edit)
    return had


def clear() -> bool:
    """Remove every account, which switches the login off. True when it was on."""
    was_on = False
    for path in (paths.web_accounts_file(), paths.web_auth_file()):
        try:
            path.unlink()
            was_on = True
        except FileNotFoundError:
            pass
    return was_on


# -- signing in ------------------------------------------------------------------------


def password_matches(account: Account, password: str) -> bool:
    if not password or len(password) > MAX_PASSWORD_LENGTH:
        return False
    try:
        digest = _derive(password, account.salt, account.n, account.r, account.p)
    except ValueError:  # parameters in the file that scrypt refuses
        return False
    return hmac.compare_digest(digest, account.digest)


_NOBODY = Account(name="", salt=b"\0" * 16, digest=b"\0" * KEY_LENGTH)


def check_login(book: Book, name: str, password: str) -> Optional[Account]:
    """The account these credentials belong to, or None. Takes as long for an unknown name as for a wrong password."""
    account = book.get(name or ADMIN)
    if account is None:
        password_matches(_NOBODY, password)
        return None
    return account if password_matches(account, password) else None


def _sign(book: Book, account: Account, payload: str) -> str:
    return hmac.new(book.secret + account.salt, payload.encode("ascii"), hashlib.sha256).hexdigest()


def new_session(book: Book, account: Account, now: Optional[float] = None) -> str:
    expires = int((time.time() if now is None else now) + SESSION_SECONDS)
    payload = f"{expires}.{account.name}.{secrets.token_hex(8)}"
    return f"{payload}.{_sign(book, account, payload)}"


def session_account(book: Book, token: str, now: Optional[float] = None) -> Optional[Account]:
    """The account a session cookie signs in, or None when it is forged, expired or outdated."""
    parts = token.split(".")
    if len(parts) != 4 or not token.isascii():
        return None
    expires, name, _nonce, signature = parts
    account = book.accounts.get(name)
    if account is None:
        return None
    if not hmac.compare_digest(_sign(book, account, token.rpartition(".")[0]), signature):
        return None
    try:
        alive = (time.time() if now is None else now) < int(expires)
    except ValueError:
        return None
    return account if alive else None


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
