"""A web page for servers: see devices and backups, start a backup, follow it from a phone.

Meant for a headless machine reached over a private network such as a tailnet: bind it to that
network's address (``matchstick web serve --tailscale``) and open it from any device on the
network. A password can be set (``matchstick web password``, see `webauth`); until one is,
there is no login and whoever can reach the port can start or cancel a backup and read device
names. Either way, bind it only to an address that is private to you; never to a public one.

Standard library only (``http.server`` plus an asyncio loop on a thread), so the server has no
dependency the command line does not already have. The page polls ``/api/state`` every couple of
seconds; starting and cancelling a backup are JSON POSTs. Backups run the usual way, in their own
process through `backup_job.spawn_backup`, so a run outlives nothing but itself.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import datetime as dt
import json
import os
import secrets
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlsplit

from matchstick import (
    __version__, backup_job, backups, device, homescreen, known_devices, notify, schedule, settings, webauth,
)
from matchstick.backup_job import BackupOutcome, BackupRequest
from matchstick.models import NETWORK, Device

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
SCAN_INTERVAL = 60.0  # seconds between device scans while no backup runs
LOG_LIMIT = 40  # lines kept per run
HISTORY_LIMIT = 20
RATE_WINDOW = 30.0  # seconds of write samples behind the transfer rate shown
ETA_MIN_SECONDS = 120.0  # how long the percentage must have been moving before an estimate is shown
ETA_MIN_PERCENT = 0.5
MAX_BODY = 64 * 1024
QUOTA_CHECK_SECONDS = 30.0  # how often a running backup is held against its account's storage quota
STORAGE = "the backup storage"  # what an account that is not an admin reads in place of the folder's path

Runner = Callable[..., Awaitable[BackupOutcome]]
Discoverer = Callable[[], Awaitable[device.Discovery]]


class WebError(Exception):
    pass


# ---------------------------------------------------------------------------
# One backup run as the page sees it
# ---------------------------------------------------------------------------


@dataclass
class Run:
    udid: str
    name: str
    mode: str
    route: str
    started: float = field(default_factory=time.time)
    status: str = "Starting…"
    percent: float = 0.0
    route_used: str = ""
    full: Optional[bool] = None
    log: list[str] = field(default_factory=list)
    pid: Optional[int] = None
    written: int = 0
    passcode_wanted: bool = False
    waiting: bool = False  # the link dropped; waiting for the device before continuing
    outcome: Optional[BackupOutcome] = None
    finished: Optional[float] = None
    samples: collections.deque = field(default_factory=lambda: collections.deque(maxlen=64))
    # The account the device belongs to and its storage quota when the run began (None: no limit),
    # what the account's backups took then, and how much of that was this device's.
    owner: str = ""
    quota: Optional[int] = None
    quota_base: int = 0
    size_before: int = 0
    over_quota: bool = False
    _baseline: Optional[int] = None
    _future: Any = None
    # For the estimate: the device's percentage when this connection first reported one, and its
    # latest, each with the time it arrived. Reset whenever the backup reconnects.
    _eta_first: Optional[tuple[float, float]] = None
    _eta_last: Optional[tuple[float, float]] = None

    @property
    def active(self) -> bool:
        return self.finished is None

    def note(self, text: str) -> None:
        text = text.strip()
        if text and (not self.log or self.log[-1] != text):
            self.log.append(text)
            del self.log[:-LOG_LIMIT]

    def sample_written(self) -> None:
        """Bytes the backup process has written so far: the only live number while the device's
        own percentage sits at zero through the first large files."""
        if self.pid is None or not self.active:
            return
        total = process_written(self.pid)
        if total is None:
            return
        if self._baseline is None:
            self._baseline = total
        self.written = max(0, total - self._baseline)
        now = time.monotonic()
        self.samples.append((now, self.written))
        while len(self.samples) > 2 and now - self.samples[0][0] > RATE_WINDOW:
            self.samples.popleft()

    @property
    def rate(self) -> Optional[float]:
        if len(self.samples) < 2:
            return None
        (t0, b0), (t1, b1) = self.samples[0], self.samples[-1]
        return (b1 - b0) / (t1 - t0) if t1 > t0 else None

    def note_percent(self, percent: float, now: Optional[float] = None) -> None:
        now = time.monotonic() if now is None else now
        if self._eta_first is None or percent < self._eta_first[1]:
            self._eta_first = (now, percent)
        self._eta_last = (now, percent)

    def reset_estimate(self) -> None:
        self._eta_first = self._eta_last = None

    def seconds_left(self, now: Optional[float] = None) -> Optional[float]:
        """A rough time to finish, from how fast the device's percentage has moved on this
        connection. None until there is enough to go on, and while the run is not moving."""
        if not self.active or self.waiting or self.passcode_wanted:
            return None
        if self._eta_first is None or self._eta_last is None:
            return None
        (t0, p0), (t1, p1) = self._eta_first, self._eta_last
        if t1 - t0 < ETA_MIN_SECONDS or p1 - p0 < ETA_MIN_PERCENT:
            return None
        now = time.monotonic() if now is None else now
        return max(0.0, (100.0 - p1) * (t1 - t0) / (p1 - p0) - (now - t1))

    def to_dict(self) -> dict[str, Any]:
        end = self.finished or time.time()
        left = self.seconds_left()
        return {
            "eta_seconds": None if left is None else round(left),
            "eta_at": None if left is None else _iso(time.time() + left),
            "udid": self.udid,
            "name": self.name,
            "mode": self.mode,
            "route": self.route,
            "route_used": self.route_used,
            "full": self.full,
            "started": _iso(self.started),
            "finished": _iso(self.finished) if self.finished else None,
            "elapsed": round(end - self.started),
            "active": self.active,
            "status": self.status,
            "percent": self.percent,
            "written": self.written,
            "rate": self.rate,
            "passcode_wanted": self.passcode_wanted,
            "waiting": self.waiting,
            "log": list(self.log),
            "ok": self.outcome.ok if self.outcome else None,
            "title": self.outcome.title if self.outcome else "",
            "message": self.outcome.message if self.outcome else "",
            "details": self.outcome.details if self.outcome else "",
            "cancelled": self.outcome.cancelled if self.outcome else False,
        }


def process_written(pid: int) -> Optional[int]:
    """Bytes a process has written (Linux I/O accounting), or None when it cannot be read."""
    try:
        with open(f"/proc/{pid}/io", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("wchar:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def _size(count: int) -> str:
    """A byte count the way the page writes it (decimal units)."""
    value, units = float(count), ["B", "KB", "MB", "GB", "TB"]
    while value >= 1000 and len(units) > 1:
        value /= 1000
        units.pop(0)
    return f"{value:.0f} {units[0]}" if units[0] == "B" or value >= 100 else f"{value:.1f} {units[0]}"


def _hide_storage(value: Any, root: str) -> Any:
    """A copy of a run's details with the backup folder's path taken out, for accounts that may not see it."""
    if isinstance(value, str):
        return value.replace(root, STORAGE) if root else value
    if isinstance(value, list):
        return [_hide_storage(item, root) for item in value]
    if isinstance(value, dict):
        return {key: _hide_storage(item, root) for key, item in value.items()}
    return value


def _iso(stamp: float) -> str:
    return dt.datetime.fromtimestamp(stamp).astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# The application: state shared between the HTTP threads and the asyncio thread
# ---------------------------------------------------------------------------


async def default_discover() -> device.Discovery:
    with contextlib.suppress(Exception):
        await device.adopt_remote_records()
    return await device.discover(include_wifi=True)


class WebApp:
    def __init__(
        self,
        runner: Optional[Runner] = None,
        discoverer: Optional[Discoverer] = None,
        scan_interval: float = SCAN_INTERVAL,
        measure_sizes: bool = True,
    ) -> None:
        self._runner = runner or backup_job.spawn_backup
        self._discoverer = discoverer or default_discover
        self._scan_interval = scan_interval
        self._measure_sizes = measure_sizes
        self._lock = threading.Lock()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="matchstick-web-loop", daemon=True)
        self.discovery: Optional[device.Discovery] = None
        self.scanned_at: float = 0.0
        self.scanning = False
        self.scan_error = ""
        self.run: Optional[Run] = None
        self.history: list[Run] = []
        self._sizes: dict[str, tuple[str, int]] = {}
        self._sizing: set[str] = set()
        self._stopping = False
        self.throttle = webauth.Throttle()

    # -- lifecycle --------------------------------------------------------------

    def start(self) -> None:
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self._scan_loop(), self._loop)

    def stop(self) -> None:
        self._stopping = True
        run = self.run
        if run is not None and run.active and run._future is not None:
            run._future.cancel()
            with contextlib.suppress(Exception):
                run._future.result(timeout=15)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)

    # -- devices --------------------------------------------------------------------

    async def _scan_loop(self) -> None:
        while not self._stopping:
            busy = self.run is not None and self.run.active
            # Never scan while a backup runs: a Bonjour browse and a probe of the device's
            # port can disturb the connection the backup is using.
            if not busy and time.monotonic() - self.scanned_at >= self._scan_interval:
                await self._scan()
            await asyncio.sleep(2)

    async def _scan(self) -> None:
        if self.scanning:
            return
        self.scanning = True
        try:
            found = await self._discoverer()
            with self._lock:
                self.discovery, self.scan_error = found, ""
        except Exception as exc:
            with self._lock:
                self.scan_error = device.describe_exception(exc)[0]
        finally:
            self.scanned_at = time.monotonic()
            self.scanning = False

    def request_scan(self) -> tuple[bool, str]:
        if self.run is not None and self.run.active:
            return False, "Scanning is paused while a backup runs, so the connection is not disturbed."
        if self.scanning:
            return True, "Already scanning."
        self.scanned_at = 0.0  # the loop picks it up within two seconds
        return True, "Scanning…"

    # -- backups --------------------------------------------------------------------

    def start_backup(
        self, udid: str, mode: str = backup_job.MODE_AUTO, route: str = device.ROUTE_AUTO, discard_incomplete: bool = False
    ) -> tuple[bool, str]:
        udid = device.canonical_udid(str(udid or "").strip())
        if not device.looks_like_udid(udid):
            return False, "That is not a device identifier."
        if mode not in backup_job.MODES:
            return False, f"Unknown backup mode '{mode}'."
        if route not in (device.ROUTE_AUTO, device.ROUTE_USB, device.ROUTE_WIFI):
            return False, f"Unknown route '{route}'."
        with self._lock:
            if self.run is not None and self.run.active:
                return False, "A backup is already running. Wait for it or cancel it first."
            name = self._name_for(udid)
            config = settings.load()
            request = BackupRequest(
                udid=udid, root=config.active_backup_dir, mode=mode, route=route,
                discard_incomplete=discard_incomplete, stall_timeout=config.stall_timeout_minutes * 60,
            )
            run = Run(udid=udid, name=name, mode=mode, route=route)
            book = webauth.load()
            owner = book.get(book.owner_of(udid)) if book is not None else None
            if owner is not None and owner.quota:
                root = config.active_backup_dir
                on_disk, incomplete, _problem = self._on_disk(root)
                if discard_incomplete:
                    incomplete.discard(udid)  # about to be thrown away, so it does not count
                used, known = self._usage(owner, root, on_disk, incomplete, None)
                if not known:
                    return False, f"Still measuring how much storage the account '{owner.name}' uses. Try again in a minute."
                if used >= owner.quota:
                    return False, (
                        f"The account '{owner.name}' has used {_size(used)} of its {_size(owner.quota)} of storage, so "
                        "no further backup can start. The admin of this server can raise the quota or remove backups."
                    )
                mine, _ = self._usage(replace(owner, devices=(udid,)), root, on_disk, incomplete, None)
                run.owner, run.quota, run.quota_base, run.size_before = owner.name, owner.quota, used, mine
            self.run = run
            run._future = asyncio.run_coroutine_threadsafe(self._run(run, request), self._loop)
        return True, f"Backing up {name}."

    def cancel(self, viewer: Optional[webauth.Account] = None) -> tuple[bool, str]:
        with self._lock:
            run = self.run
            if run is None or not run.active or run._future is None:
                return False, "No backup is running."
            if viewer is not None and not viewer.may_use(run.udid):
                return False, "The backup that is running is not of one of your devices."
            run.status = "Stopping…"
            run._future.cancel()
        return True, "Stopping the backup."

    async def _run(self, run: Run, request: BackupRequest) -> None:
        def on_event(event: dict[str, Any]) -> None:
            kind = event.get("event")
            with self._lock:
                if kind == "status":
                    run.status = str(event.get("text", ""))
                    run.note(run.status)
                    if "backing up" in run.status.lower():
                        run.passcode_wanted = False
                elif kind == "waiting":
                    run.passcode_wanted = False
                    run.waiting = True
                    run.reset_estimate()
                elif kind == "progress":
                    with contextlib.suppress(TypeError, ValueError):
                        run.note_percent(float(event.get("percent", 0)))
                        run.percent = max(run.percent, float(event.get("percent", 0)))
                    if run.percent > 0:
                        run.passcode_wanted = False
                elif kind == "connected":
                    run.waiting = False
                    run.reset_estimate()
                    run.route_used = str(event.get("route", ""))
                    run.full = bool(event.get("full", False))

        def on_stderr(text: str) -> None:
            lower = text.lower()
            with self._lock:
                if "enter the device passcode" in lower:
                    run.passcode_wanted = True
                    run.note("The device is asking for its passcode. Unlock it and enter the passcode to let the backup start.")
                    return
                if "passcode prompt dismissed" in lower:
                    run.passcode_wanted = False
                    run.note("Passcode accepted.")
                    return
                if lower.startswith(("warning", "error", "critical")) or " - warning - " in lower or " - error - " in lower:
                    run.note(text.split(" - ", 2)[-1] if " - " in text else text)

        def on_process(process: Any) -> None:
            with self._lock:
                run.pid = getattr(process, "pid", None)

        task = asyncio.ensure_future(self._runner(request, on_event, on_stderr=on_stderr, on_process=on_process))
        watcher = asyncio.ensure_future(self._watch_quota(run, request.root, task)) if run.quota else None
        try:
            outcome = await task
        except asyncio.CancelledError:
            if run.over_quota:
                outcome = BackupOutcome(
                    ok=False, title="Storage Quota Reached", udid=run.udid,
                    message=f"The backup was stopped: the account '{run.owner}' reached its storage quota of "
                            f"{_size(run.quota or 0)}. What was saved is kept. The admin of this server can raise the "
                            "quota or remove backups.",
                )
            else:
                outcome = BackupOutcome(ok=False, title="Backup Cancelled", message="Cancelled", cancelled=True, udid=run.udid)
        except Exception as exc:  # the runner itself broke, not the backup
            outcome = BackupOutcome(
                ok=False, title="Backup Failed", message=device.describe_exception(exc)[0],
                details=f"{type(exc).__name__}: {exc}", udid=run.udid,
            )
        finally:
            if watcher is not None:
                watcher.cancel()
        with self._lock:
            run.outcome = outcome
            run.finished = time.time()
            run.passcode_wanted = False
            run.status = outcome.title if not outcome.ok else "Backup complete"
            run.note(outcome.summary if not outcome.ok else "Backup complete")
            if outcome.ok:
                run.percent = 100.0
            self.history.insert(0, run)
            del self.history[HISTORY_LIMIT:]
            self._sizes.pop(run.udid, None)
        self.scanned_at = 0.0  # the device list may have changed; look again soon
        if not outcome.cancelled:
            with contextlib.suppress(Exception):
                notify.send(
                    outcome.title, outcome.message if not outcome.ok else f"{run.name} is backed up.",
                    urgent=not outcome.ok, event="completed" if outcome.ok else "failed", device=run.name, udid=run.udid,
                )

    async def _watch_quota(self, run: Run, root: Any, task: "asyncio.Future[Any]") -> None:
        """Stop a running backup once its account's backups really take more than the quota.

        The cheap check is what the account used at the start plus what this run has written. That
        runs ahead of the truth for an incremental backup, so before stopping anything the folders
        are measured; when they turn out to be within the quota the estimate is corrected instead.
        """
        loop = asyncio.get_running_loop()
        while not task.done():
            await asyncio.sleep(QUOTA_CHECK_SECONDS)
            book = webauth.load()
            owner = book.get(run.owner) if book is not None else None
            if owner is None or not owner.quota:
                return  # the limit was lifted, or the account is gone
            with self._lock:
                run.sample_written()
                estimate = run.quota_base + run.written
            if estimate <= owner.quota:
                continue

            def measured(devices: tuple[str, ...] = owner.devices) -> int:
                folders = [backups.backup_path(device.canonical_udid(udid), root) for udid in devices]
                return sum(backups.directory_size(folder) for folder in folders if folder.is_dir())

            real = await loop.run_in_executor(None, measured)
            if real > owner.quota and not task.done():
                with self._lock:
                    run.over_quota, run.quota = True, owner.quota
                    run.note(f"Stopped: the account '{run.owner}' reached its storage quota of {_size(owner.quota)}.")
                task.cancel()
                return
            with self._lock:
                run.quota_base = real - run.written

    # -- what the page shows ------------------------------------------------------------

    def _name_for(self, udid: str) -> str:
        if self.discovery is not None:
            found = self.discovery.find(udid)
            if found is not None:
                return found.display_name
        known = known_devices.load().get(udid)
        if known is not None and known.name:
            return known.name
        with contextlib.suppress(backups.BackupError):
            for info in backups.discover(settings.load().active_backup_dir):
                if device.same_udid(info.udid or info.id, udid):
                    return info.device_name
        return f"Device …{udid[-8:]}"

    def _size_of(self, info: backups.BackupInfo, busy: bool) -> Optional[int]:
        key = info.last_backup_date.isoformat() if info.last_backup_date else ""
        return self._folder_size(info.id, info.path, key, busy)

    def _folder_size(self, ident: str, path: Any, key: str, busy: bool) -> Optional[int]:
        """Bytes under a backup folder, measured once in the background and remembered until ``key`` changes."""
        cached = self._sizes.get(ident)
        if cached is not None and cached[0] == key:
            return cached[1]
        if not self._measure_sizes or busy or ident in self._sizing:
            return None
        self._sizing.add(ident)

        def measure() -> None:
            try:
                size = backups.directory_size(path)
                with self._lock:
                    self._sizes[ident] = (key, size)
            finally:
                self._sizing.discard(ident)

        threading.Thread(target=measure, name=f"matchstick-web-size-{ident[-8:]}", daemon=True).start()
        return None

    @staticmethod
    def _on_disk(root: Any) -> tuple[dict[str, backups.BackupInfo], set[str], str]:
        """Complete backups by device, the names of unfinished folders, and what went wrong looking."""
        on_disk: dict[str, backups.BackupInfo] = {}
        problem = ""
        try:
            for info in backups.discover(root):
                on_disk[device.canonical_udid(info.udid or info.id)] = info
        except backups.BackupError as exc:
            problem = str(exc)
        return on_disk, {p.name for p in backups.find_incomplete(root)}, problem

    def _usage(
        self, account: webauth.Account, root: Any, on_disk: dict[str, backups.BackupInfo], incomplete: set[str],
        run: Optional[Run],
    ) -> tuple[int, bool]:
        """Bytes the backups of an account's devices take, and whether each of them has been measured.

        A backup that is running counts as what it took before plus what has been written since:
        an upper estimate, since an incremental backup replaces files as well as adding them.
        """
        total, known = 0, True
        for udid in map(device.canonical_udid, account.devices):
            if run is not None and run.active and device.same_udid(run.udid, udid):
                total += run.size_before + run.written
                continue
            info = on_disk.get(udid)
            if info is not None:
                size = self._size_of(info, False)
            elif udid in incomplete:
                size = self._folder_size(udid, backups.backup_path(udid, root), "unfinished", False)
            else:
                size = 0
            if size is None:
                known = False
            else:
                total += size
        return total, known

    def set_storage(self, path: str) -> tuple[bool, str]:
        """Change where backups are kept. Backups already made stay where they are."""
        text = str(path or "").strip()
        if not text:
            return False, "Give the folder to keep backups in."
        target = Path(text).expanduser()
        if not target.is_absolute():
            return False, "Give the whole path of the folder, starting with /."
        target = Path(os.path.normpath(target))
        with self._lock:
            if self.run is not None and self.run.active:
                return False, "A backup is running. Change the storage location when it has finished."
            config = settings.load()
            old = config.active_backup_dir
            if target == old:
                return True, "That is already where backups are kept."
            ok, reason = backups.validate_backup_directory(target)
            if not ok:
                return False, reason or f"{target} cannot be used as the backup folder."
            config.backup_dir = str(target)
            settings.save(config)
            self._sizes.clear()
        return True, (
            f"Backups are now kept in {target}. The ones already in {old} stay there and are no longer listed; "
            "move their folders over if the next backups should continue them."
        )

    @staticmethod
    def _body_image(udid: str, seen: Any, remembered: Any, info: Any) -> Optional[dict[str, Any]]:
        """What the page needs to show a supplied picture of this model, or None to have it drawn."""
        product = (seen.product_type if seen else "") or (remembered.product_type if remembered else "") or (
            info.product_type if info else "")
        details = {**(remembered.details if remembered else {}), **(seen.details if seen else {})}
        found = homescreen.body_image(product, details.get("enclosure") or details.get("colour") or "")
        return None if found is None else {"stamp": found["stamp"], "screen": found["screen"]}

    def picture(self, udid: str, what: str) -> Optional[tuple[bytes, str]]:
        """(bytes, content type) of a device's 'body' picture, its 'wallpaper' or one of its icons."""
        udid = device.canonical_udid(udid)
        if not device.looks_like_udid(udid):
            return None
        kind = "image/png"
        if what == "body":
            known = known_devices.load().get(udid)
            seen = self.discovery.find(udid) if self.discovery is not None else None
            product = (seen.product_type if seen else "") or (known.product_type if known else "")
            details = {**(known.details if known else {}), **(seen.details if seen else {})}
            found = homescreen.body_image(product, details.get("enclosure") or details.get("colour") or "")
            path, kind = (found["path"], found["type"]) if found else (None, kind)
        else:
            path = homescreen.picture_file(udid, what)
        if path is None:
            return None
        try:
            return path.read_bytes(), kind
        except OSError:
            return None

    def state(self, viewer: Optional[webauth.Account] = None) -> dict[str, Any]:
        """What the page shows. ``viewer`` is the signed-in account; None means the login is off.

        An account that is not an admin gets only its own devices, and of a backup of somebody
        else's device only the fact that one is running.
        """
        book = webauth.load()
        everything = viewer is None or viewer.admin

        def mine(udid: str) -> bool:
            return everything or (viewer is not None and viewer.may_use(udid))

        config = settings.load()
        root = config.active_backup_dir
        with self._lock:
            run = self.run
            if run is not None and run.active:
                run.sample_written()
            discovery = self.discovery
            visible: dict[str, Device] = {d.udid: d for d in discovery.devices} if discovery else {}
            on_disk, incomplete, disk_error = self._on_disk(root)
            known = known_devices.load()
            plans = {s.target_udid: s for s in schedule.load()}
            trusted = {t.udid: t for t in device.trusted_devices()}

            udids: list[str] = list(visible)
            for extra in (*trusted, *on_disk, *plans):
                if extra and extra not in udids:
                    udids.append(extra)

            devices = []
            for udid in udids:
                if not mine(udid):
                    continue
                seen = visible.get(udid)
                info = on_disk.get(udid)
                plan = plans.get(udid)
                remembered = known.get(udid)
                busy = run is not None and run.active and device.same_udid(run.udid, udid)
                name = (
                    (seen.display_name if seen else "")
                    or (remembered.name if remembered else "")
                    or (info.device_name if info else "")
                    or (plan.target_name if plan else "")
                    or f"Device …{udid[-8:]}"
                )
                model = (seen.model if seen and seen.product_type else "") or (info.model if info and info.product_type else "")
                ios = (seen.ios_version if seen else "") or (info.ios_version if info else "")
                if seen:
                    routes = ["Wi-Fi" if t == NETWORK else "USB" for t in seen.transports] or [
                        "Wi-Fi" if seen.connection == NETWORK else "USB"
                    ]
                else:
                    routes = []
                devices.append({
                    "udid": udid,
                    "name": name,
                    "model": model or (remembered.product_type if remembered else "") or "iOS device",
                    "ios_version": ios or (remembered.ios_version if remembered else ""),
                    "visible": seen is not None,
                    "routes": routes,
                    "address": (seen.address if seen else "") or (remembered.static_address if remembered else ""),
                    "paired": seen.paired if seen else (udid in trusted),
                    "trusted": udid in trusted or (seen.paired if seen else False),
                    "wifi_enabled": seen.wifi_enabled if seen else None,
                    "will_encrypt": seen.will_encrypt if seen else (info.is_encrypted if info else None),
                    "note": seen.error if seen else "",
                    "product_type": (seen.product_type if seen else "") or (remembered.product_type if remembered else "")
                    or (info.product_type if info else ""),
                    # Read when the device was last reachable; battery and free space are as of then.
                    "details": {**(remembered.details if remembered else {}), **(seen.details if seen else {})},
                    "last_seen": remembered.last_seen if remembered else "",
                    "screen": homescreen.load(udid) if device.looks_like_udid(udid) else None,
                    "image": self._body_image(udid, seen, remembered, info),
                    "busy": busy,
                    "owner": book.owner_of(udid) if book is not None and everything else None,
                    "incomplete": udid in incomplete,
                    "backup": None if info is None else {
                        "date": info.last_backup_date.isoformat() if info.last_backup_date else None,
                        "size": self._size_of(info, busy),
                        "encrypted": info.is_encrypted,
                        "full": info.is_full_backup,
                        "apps": info.app_count,
                        "path": str(info.path) if everything else None,
                    },
                    "schedule": None if plan is None else {
                        "enabled": plan.enabled,
                        "describe": plan.describe(),
                        "next_run": plan.next_run if plan.enabled else None,
                        "last_run": plan.last_run,
                        "last_result": plan.last_result,
                    },
                })
            devices.sort(key=lambda d: (not d["visible"], d["name"].lower()))

            free = backups.free_space(root)
            shown_run = run if run is not None and mine(run.udid) else None
            def storage_of(account: webauth.Account) -> dict[str, Any]:
                used, known = self._usage(account, root, on_disk, incomplete, run)
                return {"quota": account.quota, "used": used, "used_known": known}

            accounts = None
            if book is not None and everything:
                names = {d["udid"]: d["name"] for d in devices}
                accounts = [
                    {"name": a.name, "admin": a.admin, **storage_of(a),
                     "devices": [{"udid": u, "name": names.get(device.canonical_udid(u), f"Device …{u[-8:]}")} for u in a.devices]}
                    for a in sorted(book.accounts.values(), key=lambda a: (a.name != webauth.ADMIN, a.name))
                ]
            warning = backups.backup_directory_warning(root) or disk_error or ""
            if not everything:
                # Where backups are kept is the admin's business; say only whether it is usable.
                warning = "The backup storage is not available right now. Tell the admin of this server." if disk_error else ""

            def shown(one: Run) -> dict[str, Any]:
                return one.to_dict() if everything else _hide_storage(one.to_dict(), str(root))
            return {
                "version": __version__,
                "host": socket.gethostname(),
                "now": _iso(time.time()),
                "backup_dir": str(root) if everything else None,
                "backup_dir_warning": warning,
                "free_space": free if everything else None,
                "storage_editable": viewer is not None and viewer.admin,
                "devices": devices,
                "scanning": self.scanning,
                "scanned": discovery is not None,
                "scan_error": self.scan_error or (discovery.wifi_error if discovery else ""),
                "run": shown(shown_run) if shown_run is not None else None,
                # Somebody else's backup: say only that the server is busy, so the buttons can wait.
                "busy_elsewhere": run is not None and run.active and shown_run is None,
                "history": [shown(r) for r in self.history if r is not run and mine(r.udid)],
                "schedule_log": [
                    {"date": e.date, "message": e.message, "ok": e.ok} for e in schedule.read_log()[:15]
                ] if everything else [],
                "notify_command": bool(config.notify_command),
                "login": book is not None,
                "account": None if viewer is None else {"name": viewer.name, "admin": viewer.admin, **storage_of(viewer)},
                "accounts": accounts,
            }


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def make_handler(app: WebApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = f"matchstick/{__version__}"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - BaseHTTPRequestHandler's name
            pass  # a page polling every two seconds would fill the journal

        # -- helpers ------------------------------------------------------------------

        def _send(self, status: HTTPStatus, body: bytes, content_type: str, extra: Optional[dict[str, str]] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                       **(extra or {})}
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: HTTPStatus, data: Any, extra: Optional[dict[str, str]] = None) -> None:
            self._send(status, json.dumps(data).encode("utf-8"), "application/json; charset=utf-8", extra)

        def _page(self, html: str) -> None:
            nonce = secrets.token_urlsafe(16)
            body = html.replace("__NONCE__", nonce).encode("utf-8")
            csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; "
                   "img-src 'self' data:; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
            self._send(HTTPStatus.OK, body, "text/html; charset=utf-8", {"Content-Security-Policy": csp})

        def _viewer(self) -> tuple[bool, Optional[webauth.Account]]:
            """(may come in, as which account). With the login off everybody may, as nobody in particular."""
            book = webauth.load()
            if book is None:
                return True, None
            token = webauth.session_from_cookie_header(self.headers.get("Cookie", ""))
            account = webauth.session_account(book, token) if token else None
            return account is not None, account

        def _login(self, data: dict[str, Any]) -> None:
            book = webauth.load()
            if book is None:
                self._json(HTTPStatus.OK, {"ok": True, "message": "No password is set."})
                return
            address = str(self.client_address[0])
            wait = app.throttle.wait_seconds(address)
            if wait > 0:
                self._json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"error": f"Too many wrong passwords. Try again in {int(wait) + 1} seconds."},
                    {"Retry-After": str(int(wait) + 1)},
                )
                return
            account = webauth.check_login(book, str(data.get("username", "")), str(data.get("password", "")))
            if account is None:
                app.throttle.failed(address)
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "Wrong name or password."})
                return
            app.throttle.succeeded(address)
            cookie = webauth.session_cookie(webauth.new_session(book, account))
            self._json(HTTPStatus.OK, {"ok": True, "message": "Signed in."}, {"Set-Cookie": cookie})

        def _change_own_password(self, viewer: Optional[webauth.Account], data: dict[str, Any]) -> None:
            if viewer is None:
                self._json(HTTPStatus.CONFLICT, {"error": "The login is off. Switch it on with: matchstick web password"})
                return
            address = str(self.client_address[0])
            if app.throttle.wait_seconds(address) > 0 or not webauth.password_matches(viewer, str(data.get("current", ""))):
                app.throttle.failed(address)
                self._json(HTTPStatus.FORBIDDEN, {"error": "The current password is not right."})
                return
            try:
                webauth.set_password(str(data.get("new", "")), viewer.name)
            except webauth.AuthError as exc:
                self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return
            book = webauth.load()
            account = book.get(viewer.name) if book is not None else None
            extra = {"Set-Cookie": webauth.session_cookie(webauth.new_session(book, account))} if book and account else None
            self._json(HTTPStatus.OK, {"ok": True, "message": "Password changed. Other browsers signed in to this account were signed out."}, extra)

        def _manage_accounts(self, viewer: Optional[webauth.Account], data: dict[str, Any]) -> None:
            """The admin's changes to accounts: add, remove, password, quota, assign, unassign."""
            if viewer is None:
                self._json(HTTPStatus.CONFLICT, {"error": "The login is off. Switch it on with: matchstick web password"})
                return
            if not viewer.admin:
                self._json(HTTPStatus.FORBIDDEN, {"error": "Only an admin can change accounts."})
                return
            action, name = str(data.get("action", "")), webauth.clean_name(str(data.get("name", "")))
            udid = device.canonical_udid(str(data.get("udid", "")).strip())
            try:
                if action == "add":
                    webauth.add_account(name, str(data.get("password", "")), admin=bool(data.get("admin", False)))
                    message = f"Account '{name}' added."
                elif action == "remove":
                    if name == viewer.name:
                        raise webauth.AuthError("You cannot remove the account you are signed in with.")
                    webauth.remove_account(name)
                    message = f"Account '{name}' removed."
                elif action == "password":
                    webauth.set_password(str(data.get("password", "")), name)
                    message = f"New password set for '{name}'."
                elif action == "quota":
                    quota = data.get("quota")
                    if quota is not None and (isinstance(quota, bool) or not isinstance(quota, (int, float)) or quota != quota):
                        raise webauth.AuthError("A quota is a size greater than zero, or nothing for no limit.")
                    webauth.set_quota(name, None if quota is None else int(quota))
                    message = (f"'{name}' may now use {_size(int(quota))} of storage." if quota is not None
                               else f"'{name}' has no storage limit now.")
                elif action in ("assign", "unassign"):
                    if not device.looks_like_udid(udid):
                        raise webauth.AuthError("That is not a device identifier.")
                    if action == "assign":
                        webauth.assign(udid, name)
                        message = f"The device now belongs to '{name}'."
                    else:
                        webauth.unassign(udid)
                        message = "The device no longer belongs to an account."
                else:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "Unknown action."})
                    return
            except webauth.AuthError as exc:
                self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return
            self._json(HTTPStatus.OK, {"ok": True, "message": message})

        def _same_origin(self) -> bool:
            """Refuse writes a browser sends on behalf of some other site.

            A page the person is looking at elsewhere must not be able to start or stop a backup
            here. JSON bodies already force a CORS preflight, which fails for lack of CORS headers;
            the Origin and Sec-Fetch-Site checks cover older browsers and odd clients.
            """
            fetch_site = self.headers.get("Sec-Fetch-Site", "")
            if fetch_site and fetch_site not in ("same-origin", "none"):
                return False
            origin = self.headers.get("Origin")
            if origin:
                host = self.headers.get("Host", "")
                return urlsplit(origin).netloc.lower() == host.lower()
            return True

        def _read_json(self) -> Optional[dict[str, Any]]:
            content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if content_type != "application/json":
                self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Send JSON (Content-Type: application/json)."})
                return None
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Bad request body."})
                return None
            raw = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "The request body is not JSON."})
                return None
            if not isinstance(data, dict):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "The request body must be a JSON object."})
                return None
            return data

        # -- routes ------------------------------------------------------------------

        def do_HEAD(self) -> None:  # noqa: N802 - http.server's naming
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if path == "/healthz":
                self._send(HTTPStatus.OK, b"ok\n", "text/plain; charset=utf-8")
                return
            allowed, viewer = self._viewer()
            if path in ("/", "/index.html"):
                self._page(PAGE if allowed else LOGIN_PAGE)
            elif not allowed:
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "Sign in first.", "login": True})
            elif path.startswith("/api/picture/"):
                # /api/picture/<udid>/body | wallpaper | <icon name>: only for who may see the device.
                parts = path.split("/")
                found = None
                if len(parts) == 5 and (viewer is None or viewer.may_use(device.canonical_udid(parts[3]))):
                    found = app.picture(parts[3], parts[4])
                if found is None:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
                else:
                    self._send(HTTPStatus.OK, found[0], found[1], {"Cache-Control": "private, max-age=86400"})
            elif path == "/api/state":
                try:
                    self._json(HTTPStatus.OK, app.state(viewer))
                except Exception as exc:  # keep the page alive; show what went wrong
                    self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if not self._same_origin():
                self._json(HTTPStatus.FORBIDDEN, {"error": "Cross-site request refused."})
                return
            data = self._read_json()
            if data is None:
                return
            if path == "/api/login":
                self._login(data)
                return
            if path == "/api/logout":
                self._json(HTTPStatus.OK, {"ok": True, "message": "Signed out."}, {"Set-Cookie": webauth.expired_cookie()})
                return
            allowed, viewer = self._viewer()
            if not allowed:
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "Sign in first.", "login": True})
                return
            if path == "/api/password":
                self._change_own_password(viewer, data)
                return
            if path == "/api/accounts":
                self._manage_accounts(viewer, data)
                return
            if path == "/api/storage":
                if viewer is None:
                    self._json(HTTPStatus.CONFLICT, {"error": "The login is off. Change the folder with: matchstick settings --backup-dir"})
                elif not viewer.admin:
                    self._json(HTTPStatus.FORBIDDEN, {"error": "Only an admin can change where backups are kept."})
                else:
                    ok, message = app.set_storage(str(data.get("path", "")))
                    self._json(HTTPStatus.OK if ok else HTTPStatus.CONFLICT, {"ok": ok, "message" if ok else "error": message})
                return
            if path == "/api/backup":
                udid = device.canonical_udid(str(data.get("udid", "")).strip())
                if viewer is not None and not viewer.may_use(udid):
                    self._json(HTTPStatus.FORBIDDEN, {"error": "That device does not belong to your account."})
                    return
                ok, message = app.start_backup(
                    udid,
                    mode=str(data.get("mode", backup_job.MODE_AUTO)),
                    route=str(data.get("route", device.ROUTE_AUTO)),
                    discard_incomplete=bool(data.get("discard_incomplete", False)),
                )
            elif path == "/api/cancel":
                ok, message = app.cancel(viewer)
            elif path == "/api/scan":
                ok, message = app.request_scan()
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
                return
            self._json(HTTPStatus.OK if ok else HTTPStatus.CONFLICT, {"ok": ok, "message" if ok else "error": message})

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, host: str, port: int, app: WebApp) -> None:
        if ":" in host:
            self.address_family = socket.AF_INET6
        super().__init__((host, port), make_handler(app))
        self.app = app

    @property
    def url(self) -> str:
        host, port = self.server_address[0], self.server_address[1]
        shown = f"[{host}]" if ":" in str(host) else str(host)
        return f"http://{shown}:{port}/"


def tailscale_address() -> str:
    """This computer's IPv4 address on its tailnet, from the tailscale command."""
    try:
        result = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=10)
    except FileNotFoundError as exc:
        raise WebError("Tailscale is not installed here (no 'tailscale' command). Install it, or give --host instead.") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise WebError(f"Could not ask Tailscale for this computer's address: {exc}") from exc
    address = result.stdout.strip().splitlines()[0].strip() if result.stdout.strip() else ""
    if result.returncode != 0 or not address:
        problem = (result.stderr or result.stdout).strip().splitlines()
        raise WebError(
            "Tailscale is installed but gave no address. Is it running and logged in? (sudo tailscale up)"
            + (f" It said: {problem[-1]}" if problem else "")
        )
    return address


def resolve_host(host: Optional[str], tailscale: bool) -> str:
    return resolve_hosts([host] if host else [], tailscale)[0]


def resolve_hosts(hosts: Optional[list[str]], tailscale: bool) -> list[str]:
    """The addresses to listen on: the Tailscale one when asked for, plus any given by hand."""
    wanted = ([tailscale_address()] if tailscale else []) + [h for h in (hosts or []) if h]
    return list(dict.fromkeys(wanted)) or [DEFAULT_HOST]


def serve(
    host: "str | list[str]", port: int, app: Optional[WebApp] = None, announce: Optional[Callable[[str], None]] = None
) -> None:
    """Run the web page until interrupted. Blocks. ``host`` may be several addresses."""
    app = app or WebApp()
    device.CAPTURE_HOME_SCREEN = True  # the page shows each device's home screen in its card
    hosts = [host] if isinstance(host, str) else list(host)
    servers: list[Server] = []
    try:
        for one in hosts:
            try:
                servers.append(Server(one, port, app))
            except OSError as exc:
                raise WebError(f"Cannot listen on {one}:{port}: {exc.strerror or exc}") from exc
    except WebError:
        for server in servers:
            server.server_close()
        raise
    app.start()
    if announce:
        for server in servers:
            announce(server.url)
    # One page, several doors: every extra address gets its own listener thread.
    extras = [threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True) for s in servers[1:]]
    for thread in extras:
        thread.start()
    try:
        servers[0].serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        for server in servers[1:]:
            server.shutdown()
        for server in servers:
            server.server_close()
        app.stop()


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>Matchstick</title>
<style nonce="__NONCE__">
:root { color-scheme: light dark; --bg:#f6f6f4; --card:#fff; --ink:#1b1b1b; --muted:#6b6b6b; --line:#e3e3df;
  --accent:#0a6ed1; --ok:#1d7a3a; --warn:#b8690a; --bad:#b3261e; --bar:#e9eef5; }
@media (prefers-color-scheme: dark) { :root { --bg:#131416; --card:#1d1f22; --ink:#ececec; --muted:#9a9a9a;
  --line:#2c2f33; --accent:#6ab0ff; --ok:#5ccb7a; --warn:#f0a73c; --bad:#ff7b72; --bar:#2a2d31; } }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--ink); font:16px/1.45 -apple-system, "Segoe UI", Roboto, Inter, sans-serif;
  padding: env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left); }
main { max-width: 720px; margin: 0 auto; padding: 16px 14px 48px; }
header { display:flex; align-items:baseline; justify-content:space-between; gap:12px; margin-bottom:12px; }
h1 { font-size:20px; margin:0; }
h2 { font-size:13px; text-transform:uppercase; letter-spacing:.06em; color:var(--muted); margin:22px 0 8px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px; margin-bottom:10px; }
.row { display:flex; justify-content:space-between; gap:12px; align-items:flex-start; }
.name { font-weight:600; font-size:17px; }
.muted { color:var(--muted); font-size:14px; }
.badge { display:inline-block; font-size:12px; padding:2px 8px; border-radius:999px; border:1px solid var(--line); color:var(--muted); margin-right:6px; }
.badge.ok { color:var(--ok); border-color:currentColor; }
.badge.warn { color:var(--warn); border-color:currentColor; }
.badge.bad { color:var(--bad); border-color:currentColor; }
button { font:inherit; font-size:15px; padding:9px 14px; border-radius:9px; border:1px solid var(--line); background:var(--card); color:var(--ink); cursor:pointer; }
button.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
button.danger { color:var(--bad); }
button:disabled { opacity:.45; cursor:default; }
.actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:12px; }
.bar { height:10px; background:var(--bar); border-radius:999px; overflow:hidden; margin:10px 0 6px; }
.bar > div { height:100%; background:var(--accent); width:0; transition: width .6s; }
.bar.pulse > div { width:100%; opacity:.35; animation: pulse 1.6s ease-in-out infinite; }
@keyframes pulse { 0%,100% { opacity:.2 } 50% { opacity:.5 } }
.passcode { background:color-mix(in srgb, var(--warn) 14%, var(--card)); border-color:var(--warn); }
.log { font: 13px/1.4 ui-monospace, SFMono-Regular, Menlo, monospace; white-space:pre-wrap; color:var(--muted); margin:10px 0 0; max-height:180px; overflow:auto; }
.stats { display:grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap:8px; margin-top:8px; }
.stat b { display:block; font-size:18px; font-weight:600; }
.stat span { font-size:12px; color:var(--muted); }
.device { display:flex; gap:16px; align-items:flex-start; }
.shot { flex:0 0 auto; text-align:center; font-size:12px; }
.phone { position:relative; width:112px; aspect-ratio:9 / 19.2; margin:0 auto 6px; padding:5px; border-radius:24px;
  background:var(--case, #23262d); box-shadow:inset 0 0 0 1.5px rgba(140,145,155,.9), 0 2px 8px rgba(0,0,0,.25); opacity:.5; }
.phone.lit, .photo.lit { opacity:1; }
.phone.button { padding:24px 5px; border-radius:18px; }
.phone.button::after { content:""; position:absolute; left:50%; bottom:5px; width:14px; height:14px; margin-left:-7px; border-radius:50%;
  box-shadow:inset 0 0 0 1.5px rgba(140,145,155,.9); }
.phone.tablet { width:160px; aspect-ratio:3 / 4; padding:8px; border-radius:14px; }
.screen { position:relative; width:100%; height:100%; overflow:hidden; border-radius:19px; background:#3a3f4a; }
.lit .screen { background:var(--accent); }
.button .screen { border-radius:3px; }
.tablet .screen { border-radius:7px; }
.has-wall + .cut { display:none; }  /* a real screen picture already shows what is at the top */
.cut { position:absolute; left:50%; top:10px; width:30px; height:9px; margin-left:-15px; border-radius:5px; background:#000; }
.notch .cut { top:5px; width:46px; margin-left:-23px; border-radius:0 0 7px 7px; }
.wall { position:absolute; left:0; top:0; width:100%; height:100%; object-fit:cover; }
.apps { position:absolute; left:9%; right:9%; top:13%; display:grid; grid-template-columns:repeat(4, 1fr); gap:7%; }
.tablet .apps { grid-template-columns:repeat(6, 1fr); top:8%; }
.dock { position:absolute; left:5%; right:5%; bottom:3%; display:grid; grid-template-columns:repeat(4, 1fr); gap:7%; padding:5%;
  border-radius:14px; background:rgba(255,255,255,.28); }
.tablet .dock { grid-template-columns:repeat(8, 1fr); left:14%; right:14%; padding:2.5%; }
.app { display:block; width:100%; aspect-ratio:1; border-radius:23%; }
.app.blank, .app.widget { background:rgba(255,255,255,.4); }
.app.widget { aspect-ratio:auto; }
.app.w2 { grid-column:span 2; } .app.w4 { grid-column:span 4; } .app.h2 { grid-row:span 2; } .app.h4 { grid-row:span 4; }
.level { position:absolute; left:0; right:0; top:42%; text-align:center; color:#fff; font-weight:600; font-size:22px; }
.photo { position:relative; width:130px; margin:0 auto 6px; opacity:.5; }
.body-photo { display:block; width:100%; height:auto; }
.photo .screen { position:absolute; border-radius:9%/4.5%; }
.about { flex:1 1 auto; min-width:0; }
.facts { display:grid; grid-template-columns:repeat(auto-fill, minmax(140px, 1fr)); gap:8px 14px; margin-top:10px; }
.fact span { display:block; font-size:12px; color:var(--muted); }
.fact b { font-weight:500; font-size:14px; overflow-wrap:anywhere; }
.fact.wide { grid-column:1 / -1; }
.copy { cursor:copy; }
.copy:hover { text-decoration:underline dotted; text-underline-offset:3px; }
@media (max-width:480px) { .device { flex-direction:column; align-items:stretch; } }
.toast { position:fixed; left:50%; bottom:24px; transform:translateX(-50%); background:var(--ink); color:var(--bg); padding:10px 16px; border-radius:10px; font-size:14px; opacity:0; transition:opacity .3s; pointer-events:none; max-width:90vw; }
.toast.show { opacity:.95; }
.offline { color:var(--bad); font-size:13px; }
details summary { cursor:pointer; color:var(--muted); font-size:14px; }
ul.plain { list-style:none; padding:0; margin:0; }
ul.plain li { padding:8px 0; border-top:1px solid var(--line); font-size:14px; }
ul.plain li:first-child { border-top:0; }
input[type=text], input[type=password], select { font:inherit; font-size:15px; padding:8px 10px; border-radius:9px; border:1px solid var(--line);
  background:var(--bg); color:var(--ink); min-width:0; flex:1 1 140px; }
.fields { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-top:10px; }
.fields label { font-size:14px; color:var(--muted); }
#logout { font-size:13px; padding:5px 10px; }
</style>
</head>
<body>
<main>
<header>
  <h1>Matchstick <span class="muted" id="host"></span></h1>
  <span><span class="muted" id="clock"></span> <button id="logout" hidden>Sign out</button></span>
</header>
<div id="offline" class="offline" hidden>Not reachable right now. Retrying…</div>
<section id="run"></section>
<h2>Devices <button id="rescan" class="muted" title="Look for devices again">Rescan</button></h2>
<div id="scan" class="muted"></div>
<section id="devices"></section>
<section id="storage">
<h2>Backup folder</h2>
<div class="card" id="folder"></div>
</section>
<h2>Recent runs</h2>
<div class="card"><ul class="plain" id="history"></ul></div>
<section id="account" hidden>
<h2>Your account</h2>
<div class="card" id="usage"></div>
<div class="card" id="me"></div>
</section>
<section id="admin" hidden>
<h2>Accounts</h2>
<div id="accounts"></div>
</section>
</main>
<div class="toast" id="toast"></div>
<script nonce="__NONCE__">
(() => {
const $ = (s) => document.querySelector(s);
let state = null, failures = 0;

function el(tag, attrs, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === 'class') n.className = v;
    else if (k === 'text') n.textContent = v;
    else if (k === 'style') n.style.cssText = v;  // through the style object: the page's policy refuses style attributes
    else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined && v !== false) n.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids) if (kid !== null && kid !== undefined) n.append(kid);
  return n;
}
// A part of the page is redrawn only when what it shows has changed, and never while something in
// it is selected or a "Value copied" notice is up: the two-second refresh used to rebuild
// everything, which dropped the selection and closed whatever was open.
const drawn = {};
let holdUntil = 0;
function selectionIn(box) {
  const s = document.getSelection ? document.getSelection() : null;
  if (!s || s.isCollapsed || !s.rangeCount) return false;
  return box.contains(s.anchorNode) || box.contains(s.focusNode);
}
function put(box, kids) {
  kids = kids.filter((k) => k !== null && k !== undefined);
  const shown = kids.map((k) => (typeof k === 'string' ? k : k.outerHTML)).join('\u0000');
  if (drawn[box.id] === shown) return;
  if (selectionIn(box) || Date.now() < holdUntil) return;  // the next refresh tries again
  drawn[box.id] = shown;
  box.replaceChildren(...kids);
}
// Click a value to copy it. The page is plain HTTP, where browsers withhold the clipboard API,
// so the older way (select a hidden field, ask the browser to copy) is the one that usually runs.
function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      const done = navigator.clipboard.writeText(text);
      if (done && done.catch) done.catch(() => {});
      return true;
    }
  } catch (e) {}
  const field = document.createElement('textarea');
  field.value = text;
  field.setAttribute('readonly', '');
  field.style.cssText = 'position:fixed;top:0;left:0;opacity:0;font-size:16px';
  document.body.append(field);
  field.select();
  if (field.setSelectionRange) field.setSelectionRange(0, text.length);
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (e) {}
  field.remove();
  return ok;
}
function copyable(node, value) {
  node.className = (node.className ? node.className + ' ' : '') + 'copy';
  node.setAttribute('title', 'Click to copy');
  node.addEventListener('click', () => {
    const s = document.getSelection ? document.getSelection() : null;
    if (node.copying || (s && !s.isCollapsed)) return;  // selecting text by hand is not a click
    const was = node.textContent, ok = copyText(String(value));
    node.copying = true;
    holdUntil = Date.now() + 1200;
    node.textContent = ok ? 'Value copied' : 'Could not copy';
    setTimeout(() => { node.textContent = was; node.copying = false; }, 1000);
  });
  return node;
}
// The picture of a device. Its body is drawn here to the model's shape (tablet, home button,
// notch or island), unless the server has a picture of that model. Its screen shows the device's
// own home screen as it was when last reachable: the device's rendering of it when it gives one,
// otherwise its wallpaper with the dock and the first page of apps drawn over it.
function shapeOf(product) {
  const m = /^(iPhone|iPad|iPod)(\d+),(\d+)$/.exec(product || '');
  if (!m) return 'island';
  const major = Number(m[2]), minor = Number(m[3]);
  if (m[1] === 'iPad') return 'tablet';
  if (m[1] === 'iPod' || major <= 9) return 'button';
  if (major === 10) return minor === 3 || minor === 6 ? 'notch' : 'button';
  if ((major === 12 && minor === 8) || (major === 14 && minor === 6)) return 'button';
  return major <= 14 ? 'notch' : 'island';
}
function screenOf(d) {
  const s = d.screen, at = '/api/picture/' + encodeURIComponent(d.udid) + '/';
  const box = el('div', { class: 'screen' + (s && s.wallpaper ? ' has-wall' : '') });
  if (s && s.wallpaper) box.append(el('img', { class: 'wall', src: at + 'wallpaper?v=' + s.stamp, alt: '' }));
  const tile = (i) => i.kind === 'app' && i.icon
    ? el('img', { class: 'app', src: at + i.icon, alt: i.name, title: i.name, loading: 'lazy' })
    : el('span', { class: i.kind === 'widget' ? 'app widget w' + i.w + ' h' + i.h : 'app blank', title: i.name || null });
  if (s && s.snapshot) {
    // The device drew its whole home screen itself: apps, widgets and dock are already in the picture.
  } else if (s && (s.page.length || s.dock.length)) {
    const apps = el('div', { class: 'apps' }), dock = el('div', { class: 'dock' });
    for (const i of s.page) apps.append(tile(i));
    for (const i of s.dock) dock.append(tile(i));
    box.append(apps);
    if (s.dock.length) box.append(dock);
  } else if (!s && d.visible && d.details.battery !== undefined) {
    box.append(el('div', { class: 'level', text: d.details.battery + '%' }));
  }
  return box;
}
function picture(d) {
  const label = d.model + (d.visible ? ', reachable' : ', not reachable now') + (d.screen ? ', with its home screen' : '');
  const lit = d.visible ? ' lit' : '';
  if (d.image) {
    const photo = el('div', { class: 'photo' + lit, role: 'img', 'aria-label': label },
      el('img', { class: 'body-photo', src: '/api/picture/' + encodeURIComponent(d.udid) + '/body?v=' + d.image.stamp, alt: '' }));
    const r = d.image.screen;
    if (r) {
      const inset = screenOf(d);
      inset.style.cssText = 'left:' + r[0] + '%;top:' + r[1] + '%;width:' + r[2] + '%;height:' + r[3] + '%';
      photo.append(inset);
    }
    return photo;
  }
  const shape = shapeOf(d.product_type);
  const frame = el('div', { class: 'phone ' + shape + lit, role: 'img', 'aria-label': label }, screenOf(d));
  if (shape === 'notch' || shape === 'island') frame.append(el('span', { class: 'cut' }));
  // Older devices report the colour of their case as a hex value; newer ones a code only they understand.
  const hex = /^#[0-9a-fA-F]{6}$/.exec(d.details.enclosure || '') || /^#[0-9a-fA-F]{6}$/.exec(d.details.colour || '');
  if (hex) frame.style.cssText = '--case:' + hex[0];
  return frame;
}
function facts(d) {
  const x = d.details, b = d.backup, out = [];
  const add = (label, value) => { if (value !== undefined && value !== null && value !== '') out.push([label, String(value)]); };
  add('Model', d.model);
  add('iOS', d.ios_version ? d.ios_version + (x.build ? ' (' + x.build + ')' : '') : '');
  add('Capacity', x.capacity ? bytes(Number(x.capacity)) : '');
  add('Free on device', x.free ? bytes(Number(x.free)) : '');
  add('Battery', x.battery !== undefined ? x.battery + '%' + (x.charging === 'yes' ? ', charging' : '') : '');
  add('Serial number', x.serial);
  add('Model number', x.model_number ? x.model_number + (x.region ? ' ' + x.region : '') : '');
  add('Model identifier', d.product_type);
  add('IMEI', x.imei);
  add('Wi-Fi address', x.wifi_mac);
  add('Bluetooth', x.bluetooth_mac);
  add('Activation', x.activation);
  add('Network address', d.address);
  add('Last seen', d.visible ? 'now' : (d.last_seen ? when(d.last_seen) : ''));
  add('Last backup', b ? when(b.date) : (d.incomplete ? 'unfinished' : 'none yet'));
  add('Backup size', b && b.size !== null ? bytes(b.size) : '');
  add('Backup', b ? (b.encrypted ? 'encrypted' : 'not encrypted') + (b.apps ? ', ' + b.apps + ' apps' : '') : '');
  add('Account', state.accounts && state.accounts.length > 1 ? (d.owner || 'none') : '');
  add('UDID', d.udid);
  return out;
}
function bytes(n) {
  if (n === null || n === undefined) return '…';
  const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0, v = n;
  while (v >= 1000 && i < u.length - 1) { v /= 1000; i++; }
  return (i === 0 ? v : v.toFixed(v >= 100 ? 0 : 1)) + ' ' + u[i];
}
function when(iso) {
  if (!iso) return 'never';
  const d = new Date(iso), diff = (Date.now() - d) / 1000;
  if (diff < 60) return 'just now';
  if (diff < 3600) return Math.round(diff / 60) + ' min ago';
  if (diff < 86400) return Math.round(diff / 3600) + ' h ago';
  return d.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
}
function clock(iso) {
  const d = new Date(iso), today = new Date();
  const time = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  if (d.toDateString() === today.toDateString()) return time;
  return d.toLocaleDateString([], { weekday: 'short' }) + ' ' + time;
}
function dur(s) {
  if (s < 90) return s + ' s';
  if (s < 5400) return Math.round(s / 60) + ' min';
  return (s / 3600).toFixed(1) + ' h';
}
let toastTimer;
function toast(text) {
  const t = $('#toast'); t.textContent = text; t.classList.add('show');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove('show'), 3500);
}
async function post(path, body) {
  try {
    const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
    if (r.status === 401) { location.reload(); return; }
    const data = await r.json();
    toast(data.message || data.error || (r.ok ? 'Done' : 'Something went wrong'));
  } catch (e) { toast('Could not reach the server.'); }
  refresh();
}
// Like post(), but tells the caller whether it worked, and redraws the account forms afterwards.
async function send(path, body) {
  let ok = false;
  try {
    const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
    if (r.status === 401) { location.reload(); return false; }
    const data = await r.json();
    ok = r.ok;
    toast(data.message || data.error || (r.ok ? 'Done' : 'Something went wrong'));
  } catch (e) { toast('Could not reach the server.'); }
  if (ok) accountsShown = '';
  refresh();
  return ok;
}
async function refresh() {
  try {
    const r = await fetch('/api/state', { cache: 'no-store' });
    if (r.status === 401) { location.reload(); return; }
    if (!r.ok) throw new Error(r.status);
    state = await r.json(); failures = 0;
    $('#offline').hidden = true;
    $('#logout').hidden = !state.login;
    render();
  } catch (e) {
    if (++failures >= 2) $('#offline').hidden = false;
  }
}

let logOpen = false;  // whether "What has happened" is open, kept across redraws
function stat(value, label) {
  const b = el('b', { text: value });
  return el('div', { class: 'stat' }, value === '—' ? b : copyable(b, value), el('span', { text: label }));
}
function renderRun(run) {
  const box = $('#run');
  if (!run || !run.active) { put(box, []); return; }
  const card = el('div', { class: 'card' + (run.passcode_wanted ? ' passcode' : '') });
  card.append(el('div', { class: 'row' },
    el('div', {}, el('div', { class: 'name', text: 'Backing up ' + run.name }),
      el('div', { class: 'muted', text: run.status + (run.route_used ? ' · ' + (run.route_used === 'Network' ? 'Wi-Fi' : run.route_used) : '') + (run.full === true ? ' · full' : run.full === false ? ' · incremental' : '') })),
    el('button', { class: 'danger', onclick: () => { if (confirm('Stop this backup?')) post('/api/cancel'); } }, 'Stop')));
  if (run.waiting) card.append(el('p', { text: 'The connection dropped. What was saved is kept. Waiting for the device: put it on Wi-Fi, on charge and unlocked, and the backup continues by itself (it will ask for the passcode again).' }));
  if (run.passcode_wanted) card.append(el('p', { text: 'Pick up the device: it is asking for its passcode. The backup starts once it is entered.' }));
  const bar = el('div', { class: 'bar' + (run.percent <= 0 ? ' pulse' : '') }, el('div', { style: 'width:' + Math.max(0, Math.min(100, run.percent)) + '%' }));
  card.append(bar);
  card.append(el('div', { class: 'stats' },
    stat(run.percent > 0 ? run.percent.toFixed(0) + '%' : '—', 'device progress'),
    stat(bytes(run.written), 'written so far'),
    stat(run.rate ? bytes(run.rate) + '/s' : '—', 'current speed'),
    stat(dur(run.elapsed), 'elapsed'),
    stat(run.eta_seconds === null ? '—' : 'about ' + dur(run.eta_seconds), 'time left (estimate)'),
    stat(run.eta_at ? clock(run.eta_at) : '—', 'finishing around')));
  if (run.eta_seconds === null && !run.waiting && !run.passcode_wanted) card.append(el('div', { class: 'muted', text: 'The time left appears once the device has reported enough progress to judge its pace.' }));
  const log = el('details', { open: logOpen, ontoggle: () => { logOpen = !!log.open; } },
    el('summary', { text: 'What has happened' }), el('pre', { class: 'log', text: run.log.join('\n') }));
  card.append(log);
  put(box, [card]);
}

function renderDevices(devices) {
  const box = $('#devices'), cards = [];
  const busy = (state.run && state.run.active) || state.busy_elsewhere;
  if (!devices.length) {
    const none = state.account && !state.account.admin
      ? 'No device belongs to your account yet. Ask the admin of this server to give you one.'
      : (state.scanned ? 'No device is known yet. Trust one over a cable or import a pair record (matchstick trust import).' : 'Looking for devices…');
    put(box, [el('div', { class: 'card muted', text: none })]);
    return;
  }
  for (const d of devices) {
    const card = el('div', { class: 'card' });
    const badges = el('div', {});
    if (d.visible) for (const r of d.routes) badges.append(el('span', { class: 'badge ok', text: r }));
    else badges.append(el('span', { class: 'badge', text: 'not reachable now' }));
    if (d.trusted) badges.append(el('span', { class: 'badge', text: 'trusted' }));
    else badges.append(el('span', { class: 'badge warn', text: 'not trusted' }));
    if (d.wifi_enabled === false) badges.append(el('span', { class: 'badge warn', text: 'Wi-Fi backups off' }));
    if (d.will_encrypt) badges.append(el('span', { class: 'badge', text: 'encrypted' }));
    if (d.incomplete) badges.append(el('span', { class: 'badge warn', text: 'unfinished backup' }));

    const grid = el('div', { class: 'facts' });
    for (const [label, value] of facts(d)) grid.append(el('div', { class: 'fact' + (label === 'UDID' ? ' wide' : '') }, el('span', { text: label }), copyable(el('b', { text: value }), value)));
    const info = el('div', { class: 'about' }, el('div', { class: 'row' }, copyable(el('div', { class: 'name', text: d.name }), d.name), badges), grid);
    const x = d.details;
    if (x.capacity && x.free) {
      const used = Math.max(0, Math.min(100, 100 * (1 - Number(x.free) / Number(x.capacity))));
      info.append(el('div', { class: 'bar' }, el('div', { style: 'width:' + used.toFixed(1) + '%' })),
        el('div', { class: 'muted', text: 'Device storage: ' + bytes(Number(x.capacity) - Number(x.free)) + ' used of ' + bytes(Number(x.capacity)) + (d.visible ? '' : ' when last seen') }));
    }
    card.append(el('div', { class: 'device' }, el('div', { class: 'shot' }, picture(d), el('div', { class: 'muted', text: d.visible ? 'Connected' : 'Not reachable now' })), info));
    const b = d.backup;
    if (!b) card.append(el('div', { class: 'muted', text: d.incomplete ? 'A backup was started and did not finish. If it was the first backup of this device, the device sends everything again.'
      : 'No backup on this computer yet. The first one is a full backup and takes a while.' }));
    if (d.schedule) card.append(el('div', { class: 'muted', text: (d.schedule.enabled ? 'Scheduled ' + d.schedule.describe + ' · next ' + when(d.schedule.next_run) : 'Schedule off') + (d.schedule.last_result ? ' · last: ' + d.schedule.last_result : '') }));
    if (d.note) card.append(el('div', { class: 'muted', text: d.note }));
    const route = d.visible && d.routes.includes('USB') ? 'auto' : 'wifi';
    const actions = el('div', { class: 'actions' });
    if (d.busy) actions.append(el('span', { class: 'muted', text: 'Backing up now…' }));
    else {
      actions.append(el('button', { class: 'primary', disabled: !!busy, onclick: () => post('/api/backup', { udid: d.udid, mode: 'auto', route }) }, b ? 'Back up now' : (d.incomplete ? 'Continue backup' : 'Make first backup')));
      if (b) actions.append(el('button', { disabled: !!busy, onclick: () => { if (confirm('Run a full backup instead of an incremental one?')) post('/api/backup', { udid: d.udid, mode: 'full', route }); } }, 'Full backup'));
      if (d.incomplete) actions.append(el('button', { class: 'danger', disabled: !!busy, onclick: () => { if (confirm('Throw away what was saved so far and start the backup from the beginning?')) post('/api/backup', { udid: d.udid, mode: 'full', route, discard_incomplete: true }); } }, 'Start over'));
    }
    card.append(actions);
    cards.push(card);
  }
  put(box, cards);
}

function renderHistory() {
  const list = $('#history'), lines = [];
  const items = [];
  for (const r of state.history) items.push({ date: r.finished, text: (r.ok ? 'Backed up ' : (r.cancelled ? 'Cancelled: ' : 'Failed: ')) + r.name + (r.ok ? ' in ' + dur(r.elapsed) + (r.written ? ', ' + bytes(r.written) : '') : (r.message ? ' — ' + r.message : '')), ok: r.ok });
  for (const e of state.schedule_log) items.push({ date: e.date, text: e.message, ok: e.ok });
  items.sort((a, b) => (b.date || '').localeCompare(a.date || ''));
  if (!items.length) lines.push(el('li', { class: 'muted', text: 'Nothing yet.' }));
  for (const i of items.slice(0, 20)) lines.push(el('li', {}, el('span', { class: 'badge ' + (i.ok ? 'ok' : 'bad'), text: i.ok ? 'ok' : 'failed' }), el('span', { text: i.text }), el('span', { class: 'muted', text: ' · ' + when(i.date) })));
  put(list, lines);
}

// The account forms are only rebuilt when what they show has changed, so that the two-second
// refresh does not wipe out what somebody is typing.
let accountsShown = '', usageLines = {};
function usageText(a) {
  const used = bytes(a.used) + (a.used_known ? '' : ' or more (still measuring)');
  return a.quota ? 'Storage: ' + used + ' of ' + bytes(a.quota) + ' used' : 'Storage: ' + used + ' used, no limit';
}
function renderAccounts() {
  // How much is used changes while a backup runs; it is written into its own lines, below, so
  // that it does not count as a reason to rebuild the forms.
  const stable = (a) => a && [a.name, a.admin, a.quota, a.devices];
  const shown = JSON.stringify([stable(state.account), (state.accounts || []).map(stable), !!state.accounts, state.storage_editable && state.backup_dir,
    state.devices.map((d) => [d.udid, d.name, d.owner])]);
  if (shown !== accountsShown) { accountsShown = shown; buildAccounts(); }
  if (state.account) $('#usage').textContent = usageText(state.account);
  for (const a of state.accounts || []) if (usageLines[a.name]) usageLines[a.name].textContent = usageText(a);
}
function buildAccounts() {
  usageLines = {};
  $('#account').hidden = !state.account;
  $('#admin').hidden = !state.accounts;
  const me = $('#me'); me.replaceChildren();
  if (state.account) {
    const current = el('input', { type: 'password', placeholder: 'Current password', autocomplete: 'current-password' });
    const fresh = el('input', { type: 'password', placeholder: 'New password (8 characters or more)', autocomplete: 'new-password' });
    me.append(
      el('div', {}, el('span', { class: 'name', text: state.account.name }), ' ', el('span', { class: 'badge', text: state.account.admin ? 'admin' : 'account' })),
      el('div', { class: 'muted', text: state.account.admin ? 'You see every device and manage the accounts below.' : 'You see and back up the devices the admin has given this account.' }),
      el('div', { class: 'fields' }, current, fresh,
        el('button', { onclick: () => send('/api/password', { current: current.value, new: fresh.value }) }, 'Change password')));
  }
  const box = $('#accounts'); box.replaceChildren();
  if (!state.accounts) return;
  if (state.storage_editable) {
    const where = el('input', { type: 'text', value: state.backup_dir, autocomplete: 'off', autocapitalize: 'none', spellcheck: 'false' });
    box.append(el('div', { class: 'card' },
      el('div', { class: 'name', text: 'Storage location' }),
      el('div', { class: 'muted', text: 'The folder on this server that every backup goes into. Only admins see it. Backups already made are not moved.' }),
      el('div', { class: 'fields' }, where, el('button', { onclick: () => {
        if (confirm('Keep backups in ' + where.value.trim() + ' from now on? The backups already made stay in the old folder and are no longer listed.')) send('/api/storage', { path: where.value.trim() });
      } }, 'Change location'))));
  }
  for (const a of state.accounts) {
    const card = el('div', { class: 'card' });
    card.append(el('div', {}, el('span', { class: 'name', text: a.name }), ' ', el('span', { class: 'badge', text: a.admin ? 'admin' : 'account' })));
    usageLines[a.name] = el('div', { class: 'muted', text: usageText(a) });
    card.append(usageLines[a.name]);
    const list = el('ul', { class: 'plain' });
    if (!a.devices.length) list.append(el('li', { class: 'muted', text: a.admin ? 'No device of its own. An admin sees every device anyway.' : 'No device yet.' }));
    for (const d of a.devices) list.append(el('li', { class: 'row' }, el('span', { text: d.name }),
      el('button', { onclick: () => send('/api/accounts', { action: 'unassign', udid: d.udid }) }, 'Take away')));
    card.append(list);
    const others = state.devices.filter((d) => d.owner !== a.name);
    if (others.length) {
      const pick = el('select', {});
      for (const d of others) pick.append(el('option', { value: d.udid, text: d.name + (d.owner ? ' (now: ' + d.owner + ')' : '') }));
      card.append(el('div', { class: 'fields' }, pick,
        el('button', { onclick: () => send('/api/accounts', { action: 'assign', udid: pick.value, name: a.name }) }, 'Give this device')));
    }
    const password = el('input', { type: 'password', placeholder: 'New password for ' + a.name, autocomplete: 'new-password' });
    const row = el('div', { class: 'fields' }, password,
      el('button', { onclick: () => send('/api/accounts', { action: 'password', name: a.name, password: password.value }) }, 'Set password'));
    const quota = el('input', { type: 'text', inputmode: 'decimal', placeholder: 'Storage quota in GB (empty: no limit)', value: a.quota ? String(a.quota / 1e9) : null });
    card.append(el('div', { class: 'fields' }, quota, el('button', { onclick: () => {
      const typed = quota.value.trim().replace(',', '.');
      const gb = typed === '' ? null : Number(typed);
      if (gb !== null && !(gb > 0)) { toast('Give the quota in GB, for example 200. Leave it empty for no limit.'); return; }
      send('/api/accounts', { action: 'quota', name: a.name, quota: gb === null ? null : Math.round(gb * 1e9) });
    } }, 'Set quota')));
    if (a.name !== 'admin' && a.name !== state.account.name) row.append(el('button', { class: 'danger', onclick: () => {
      if (confirm('Remove the account ' + a.name + '? Its devices and their backups stay on this server.')) send('/api/accounts', { action: 'remove', name: a.name });
    } }, 'Remove account'));
    card.append(row);
    box.append(card);
  }
  const name = el('input', { type: 'text', placeholder: 'Name (small letters and digits)', autocomplete: 'off', autocapitalize: 'none' });
  const password = el('input', { type: 'password', placeholder: 'Password (8 characters or more)', autocomplete: 'new-password' });
  const admin = el('input', { type: 'checkbox', id: 'new-admin' });
  box.append(el('div', { class: 'card' },
    el('div', { class: 'name', text: 'Add an account' }),
    el('div', { class: 'fields' }, name, password),
    el('div', { class: 'fields' }, admin, el('label', { for: 'new-admin', text: 'Admin: sees every device and manages accounts' }),
      el('button', { class: 'primary', onclick: () => send('/api/accounts', { action: 'add', name: name.value, password: password.value, admin: admin.checked }) }, 'Add account'))));
}

function render() {
  $('#host').textContent = 'on ' + state.host;
  $('#clock').textContent = new Date(state.now).toLocaleTimeString([], { timeStyle: 'short' });
  $('#scan').textContent = state.busy_elsewhere ? 'This server is backing up another device. Yours can start when that has finished.'
    : state.scanning ? 'Scanning…' : (state.scan_error ? state.scan_error : (state.run && state.run.active ? 'Scanning is paused while a backup runs.' : ''));
  $('#rescan').disabled = !!(state.scanning || (state.run && state.run.active) || state.busy_elsewhere);
  renderRun(state.run);
  renderDevices(state.devices);
  $('#storage').hidden = state.backup_dir === null && !state.backup_dir_warning;
  put($('#folder'), [
    state.backup_dir === null ? null : copyable(el('div', { text: state.backup_dir }), state.backup_dir),
    el('div', { class: 'muted', text: state.free_space !== null ? bytes(state.free_space) + ' free' : '' }),
    state.backup_dir_warning ? el('div', { class: 'offline', text: state.backup_dir_warning }) : null,
    state.notify_command ? null : el('div', { class: 'muted', style: 'margin-top:6px', text: 'Tip: iOS asks for the passcode before each backup. Set a notify command (matchstick settings --notify-command) so scheduled runs can tell you.' }),
  ]);
  renderHistory();
  renderAccounts();
}

$('#rescan').addEventListener('click', () => post('/api/scan'));
$('#logout').addEventListener('click', async () => {
  try { await fetch('/api/logout', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }); } catch (e) {}
  location.reload();
});
refresh();
setInterval(refresh, 2000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
})();
</script>
</body>
</html>
"""

LOGIN_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>Matchstick: sign in</title>
<style nonce="__NONCE__">
:root { color-scheme: light dark; --bg:#f6f6f4; --card:#fff; --ink:#1b1b1b; --muted:#6b6b6b; --line:#e3e3df;
  --accent:#0a6ed1; --bad:#b3261e; }
@media (prefers-color-scheme: dark) { :root { --bg:#131416; --card:#1d1f22; --ink:#ececec; --muted:#9a9a9a;
  --line:#2c2f33; --accent:#6ab0ff; --bad:#ff7b72; } }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--ink); font:16px/1.45 -apple-system, "Segoe UI", Roboto, Inter, sans-serif; }
main { max-width: 360px; margin: 12vh auto 0; padding: 16px 14px; }
h1 { font-size:20px; margin:0 0 12px; }
form { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px; }
label { display:block; font-size:14px; color:var(--muted); margin:10px 0 6px; }
label:first-child { margin-top:0; }
input { font:inherit; width:100%; padding:10px 12px; border-radius:9px; border:1px solid var(--line); background:var(--bg); color:var(--ink); }
button { font:inherit; font-size:15px; width:100%; margin-top:12px; padding:10px 14px; border-radius:9px; border:1px solid var(--accent);
  background:var(--accent); color:#fff; cursor:pointer; }
button:disabled { opacity:.45; cursor:default; }
#problem { color:var(--bad); font-size:14px; min-height:1.45em; margin:10px 0 0; }
</style>
</head>
<body>
<main>
<h1>Matchstick</h1>
<form id="login">
  <label for="username">Name</label>
  <input id="username" name="username" type="text" autocomplete="username" autocapitalize="none" spellcheck="false" placeholder="admin">
  <label for="password">Password</label>
  <input id="password" name="password" type="password" autocomplete="current-password" autofocus required>
  <button id="go" type="submit">Sign in</button>
  <p id="problem" role="alert"></p>
</form>
</main>
<script nonce="__NONCE__">
'use strict';
const form = document.getElementById('login'), field = document.getElementById('password');
const who = document.getElementById('username');
const problem = document.getElementById('problem'), go = document.getElementById('go');
form.addEventListener('submit', async (event) => {
  event.preventDefault();
  go.disabled = true; problem.textContent = '';
  try {
    const r = await fetch('/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: who.value.trim(), password: field.value }) });
    if (r.ok) { location.reload(); return; }
    const data = await r.json();
    problem.textContent = data.error || 'Could not sign in.';
  } catch (e) { problem.textContent = 'Could not reach the server.'; }
  go.disabled = false; field.select();
});
</script>
</body>
</html>
"""
