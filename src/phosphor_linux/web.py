"""A web page for servers: see devices and backups, start a backup, follow it from a phone.

Meant for a headless machine reached over a private network such as a tailnet: bind it to that
network's address (``phosphor-linux web serve --tailscale``) and open it from any device on the
network. A password can be set (``phosphor-linux web password``, see `webauth`); until one is,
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
import secrets
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlsplit

from phosphor_linux import __version__, backup_job, backups, device, known_devices, notify, schedule, settings, webauth
from phosphor_linux.backup_job import BackupOutcome, BackupRequest
from phosphor_linux.models import NETWORK, Device

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
SCAN_INTERVAL = 60.0  # seconds between device scans while no backup runs
LOG_LIMIT = 40  # lines kept per run
HISTORY_LIMIT = 20
RATE_WINDOW = 30.0  # seconds of write samples behind the transfer rate shown
ETA_MIN_SECONDS = 120.0  # how long the percentage must have been moving before an estimate is shown
ETA_MIN_PERCENT = 0.5
MAX_BODY = 64 * 1024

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
        self._thread = threading.Thread(target=self._loop.run_forever, name="phosphor-web-loop", daemon=True)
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
                return False, f"A backup of {self.run.name} is already running. Wait for it or cancel it first."
            name = self._name_for(udid)
            config = settings.load()
            request = BackupRequest(
                udid=udid, root=config.active_backup_dir, mode=mode, route=route,
                discard_incomplete=discard_incomplete, stall_timeout=config.stall_timeout_minutes * 60,
            )
            run = Run(udid=udid, name=name, mode=mode, route=route)
            self.run = run
            run._future = asyncio.run_coroutine_threadsafe(self._run(run, request), self._loop)
        return True, f"Backing up {name}."

    def cancel(self) -> tuple[bool, str]:
        with self._lock:
            run = self.run
            if run is None or not run.active or run._future is None:
                return False, "No backup is running."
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

        try:
            outcome = await self._runner(request, on_event, on_stderr=on_stderr, on_process=on_process)
        except asyncio.CancelledError:
            outcome = BackupOutcome(ok=False, title="Backup Cancelled", message="Cancelled", cancelled=True, udid=run.udid)
        except Exception as exc:  # the runner itself broke, not the backup
            outcome = BackupOutcome(
                ok=False, title="Backup Failed", message=device.describe_exception(exc)[0],
                details=f"{type(exc).__name__}: {exc}", udid=run.udid,
            )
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
        cached = self._sizes.get(info.id)
        if cached is not None and cached[0] == key:
            return cached[1]
        if not self._measure_sizes or busy or info.id in self._sizing:
            return None
        self._sizing.add(info.id)

        def measure() -> None:
            try:
                size = backups.directory_size(info.path)
                with self._lock:
                    self._sizes[info.id] = (key, size)
            finally:
                self._sizing.discard(info.id)

        threading.Thread(target=measure, name=f"phosphor-web-size-{info.id[-8:]}", daemon=True).start()
        return None

    def state(self) -> dict[str, Any]:
        config = settings.load()
        root = config.active_backup_dir
        with self._lock:
            run = self.run
            if run is not None and run.active:
                run.sample_written()
            discovery = self.discovery
            visible: dict[str, Device] = {d.udid: d for d in discovery.devices} if discovery else {}
            on_disk: dict[str, backups.BackupInfo] = {}
            disk_error = ""
            try:
                for info in backups.discover(root):
                    on_disk[device.canonical_udid(info.udid or info.id)] = info
            except backups.BackupError as exc:
                disk_error = str(exc)
            incomplete = {p.name for p in backups.find_incomplete(root)}
            known = known_devices.load()
            plans = {s.target_udid: s for s in schedule.load()}
            trusted = {t.udid: t for t in device.trusted_devices()}

            udids: list[str] = list(visible)
            for extra in (*trusted, *on_disk, *plans):
                if extra and extra not in udids:
                    udids.append(extra)

            devices = []
            for udid in udids:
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
                    "busy": busy,
                    "incomplete": udid in incomplete,
                    "backup": None if info is None else {
                        "date": info.last_backup_date.isoformat() if info.last_backup_date else None,
                        "size": self._size_of(info, busy),
                        "encrypted": info.is_encrypted,
                        "full": info.is_full_backup,
                        "apps": info.app_count,
                        "path": str(info.path),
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
            return {
                "version": __version__,
                "host": socket.gethostname(),
                "now": _iso(time.time()),
                "backup_dir": str(root),
                "backup_dir_warning": backups.backup_directory_warning(root) or disk_error or "",
                "free_space": free,
                "devices": devices,
                "scanning": self.scanning,
                "scanned": discovery is not None,
                "scan_error": self.scan_error or (discovery.wifi_error if discovery else ""),
                "run": run.to_dict() if run is not None else None,
                "history": [r.to_dict() for r in self.history if r is not run],
                "schedule_log": [{"date": e.date, "message": e.message, "ok": e.ok} for e in schedule.read_log()[:15]],
                "notify_command": bool(config.notify_command),
                "login": webauth.has_password(),
            }


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def make_handler(app: WebApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = f"phosphor-linux/{__version__}"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - BaseHTTPRequestHandler's name
            pass  # a page polling every two seconds would fill the journal

        # -- helpers ------------------------------------------------------------------

        def _send(self, status: HTTPStatus, body: bytes, content_type: str, extra: Optional[dict[str, str]] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for key, value in (extra or {}).items():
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

        def _signed_in(self) -> bool:
            """True when no password is set, or this browser carries a valid session."""
            record = webauth.load()
            if record is None:
                return True
            token = webauth.session_from_cookie_header(self.headers.get("Cookie", ""))
            return bool(token) and webauth.session_valid(record, token)

        def _login(self, data: dict[str, Any]) -> None:
            record = webauth.load()
            if record is None:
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
            if not webauth.password_matches(record, str(data.get("password", ""))):
                app.throttle.failed(address)
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "Wrong password."})
                return
            app.throttle.succeeded(address)
            cookie = webauth.session_cookie(webauth.new_session(record))
            self._json(HTTPStatus.OK, {"ok": True, "message": "Signed in."}, {"Set-Cookie": cookie})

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
            elif path in ("/", "/index.html"):
                self._page(PAGE if self._signed_in() else LOGIN_PAGE)
            elif not self._signed_in():
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "Sign in first.", "login": True})
            elif path == "/api/state":
                try:
                    self._json(HTTPStatus.OK, app.state())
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
            if not self._signed_in():
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "Sign in first.", "login": True})
                return
            if path == "/api/backup":
                ok, message = app.start_backup(
                    str(data.get("udid", "")),
                    mode=str(data.get("mode", backup_job.MODE_AUTO)),
                    route=str(data.get("route", device.ROUTE_AUTO)),
                    discard_incomplete=bool(data.get("discard_incomplete", False)),
                )
            elif path == "/api/cancel":
                ok, message = app.cancel()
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
<title>Phosphor</title>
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
.toast { position:fixed; left:50%; bottom:24px; transform:translateX(-50%); background:var(--ink); color:var(--bg); padding:10px 16px; border-radius:10px; font-size:14px; opacity:0; transition:opacity .3s; pointer-events:none; max-width:90vw; }
.toast.show { opacity:.95; }
.offline { color:var(--bad); font-size:13px; }
details summary { cursor:pointer; color:var(--muted); font-size:14px; }
ul.plain { list-style:none; padding:0; margin:0; }
ul.plain li { padding:8px 0; border-top:1px solid var(--line); font-size:14px; }
ul.plain li:first-child { border-top:0; }
</style>
</head>
<body>
<main>
<header>
  <h1>Phosphor <span class="muted" id="host"></span></h1>
  <span><span class="muted" id="clock"></span> <button id="logout" hidden>Sign out</button></span>
</header>
<div id="offline" class="offline" hidden>Not reachable right now. Retrying…</div>
<section id="run"></section>
<h2>Devices <button id="rescan" class="muted" title="Look for devices again">Rescan</button></h2>
<div id="scan" class="muted"></div>
<section id="devices"></section>
<h2>Backup folder</h2>
<div class="card" id="folder"></div>
<h2>Recent runs</h2>
<div class="card"><ul class="plain" id="history"></ul></div>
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
    else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined && v !== false) n.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids) if (kid !== null && kid !== undefined) n.append(kid);
  return n;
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

function renderRun(run) {
  const box = $('#run'); box.replaceChildren();
  if (!run || !run.active) return;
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
    el('div', { class: 'stat' }, el('b', { text: run.percent > 0 ? run.percent.toFixed(0) + '%' : '—' }), el('span', { text: 'device progress' })),
    el('div', { class: 'stat' }, el('b', { text: bytes(run.written) }), el('span', { text: 'written so far' })),
    el('div', { class: 'stat' }, el('b', { text: run.rate ? bytes(run.rate) + '/s' : '—' }), el('span', { text: 'current speed' })),
    el('div', { class: 'stat' }, el('b', { text: dur(run.elapsed) }), el('span', { text: 'elapsed' })),
    el('div', { class: 'stat' }, el('b', { text: run.eta_seconds === null ? '—' : 'about ' + dur(run.eta_seconds) }), el('span', { text: 'time left (estimate)' })),
    el('div', { class: 'stat' }, el('b', { text: run.eta_at ? clock(run.eta_at) : '—' }), el('span', { text: 'finishing around' }))));
  if (run.eta_seconds === null && !run.waiting && !run.passcode_wanted) card.append(el('div', { class: 'muted', text: 'The time left appears once the device has reported enough progress to judge its pace.' }));
  const log = el('details', {}, el('summary', { text: 'What has happened' }), el('pre', { class: 'log', text: run.log.join('\n') }));
  card.append(log);
  box.append(card);
}

function renderDevices(devices) {
  const box = $('#devices'); box.replaceChildren();
  const busy = state.run && state.run.active;
  if (!devices.length) {
    box.append(el('div', { class: 'card muted', text: state.scanned ? 'No device is known yet. Trust one over a cable or import a pair record (phosphor-linux trust import).' : 'Looking for devices…' }));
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
    card.append(el('div', { class: 'row' },
      el('div', {}, el('div', { class: 'name', text: d.name }),
        el('div', { class: 'muted', text: [d.model, d.ios_version ? 'iOS ' + d.ios_version : '', d.address].filter(Boolean).join(' · ') })),
      badges));
    const b = d.backup;
    card.append(el('div', { class: 'muted', style: 'margin-top:8px', text: b
      ? 'Last backup ' + when(b.date) + (b.size !== null ? ' · ' + bytes(b.size) : '') + (b.apps ? ' · ' + b.apps + ' apps' : '')
      : (d.incomplete ? 'A backup was started and did not finish. If it was the first backup of this device, the device sends everything again.'
        : 'No backup on this computer yet. The first one is a full backup and takes a while.') }));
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
    box.append(card);
  }
}

function renderHistory() {
  const list = $('#history'); list.replaceChildren();
  const items = [];
  for (const r of state.history) items.push({ date: r.finished, text: (r.ok ? 'Backed up ' : (r.cancelled ? 'Cancelled: ' : 'Failed: ')) + r.name + (r.ok ? ' in ' + dur(r.elapsed) + (r.written ? ', ' + bytes(r.written) : '') : (r.message ? ' — ' + r.message : '')), ok: r.ok });
  for (const e of state.schedule_log) items.push({ date: e.date, text: e.message, ok: e.ok });
  items.sort((a, b) => (b.date || '').localeCompare(a.date || ''));
  if (!items.length) list.append(el('li', { class: 'muted', text: 'Nothing yet.' }));
  for (const i of items.slice(0, 20)) list.append(el('li', {}, el('span', { class: 'badge ' + (i.ok ? 'ok' : 'bad'), text: i.ok ? 'ok' : 'failed' }), el('span', { text: i.text }), el('span', { class: 'muted', text: ' · ' + when(i.date) })));
}

function render() {
  $('#host').textContent = 'on ' + state.host;
  $('#clock').textContent = new Date(state.now).toLocaleTimeString([], { timeStyle: 'short' });
  $('#scan').textContent = state.scanning ? 'Scanning…' : (state.scan_error ? state.scan_error : (state.run && state.run.active ? 'Scanning is paused while a backup runs.' : ''));
  $('#rescan').disabled = !!(state.scanning || (state.run && state.run.active));
  renderRun(state.run);
  renderDevices(state.devices);
  const f = $('#folder'); f.replaceChildren(...[
    el('div', { text: state.backup_dir }),
    el('div', { class: 'muted', text: state.free_space !== null ? bytes(state.free_space) + ' free' : '' }),
    state.backup_dir_warning ? el('div', { class: 'offline', text: state.backup_dir_warning }) : null,
    state.notify_command ? null : el('div', { class: 'muted', style: 'margin-top:6px', text: 'Tip: iOS asks for the passcode before each backup. Set a notify command (phosphor-linux settings --notify-command) so scheduled runs can tell you.' }),
  ].filter(Boolean));
  renderHistory();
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
<title>Phosphor: sign in</title>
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
label { display:block; font-size:14px; color:var(--muted); margin-bottom:6px; }
input { font:inherit; width:100%; padding:10px 12px; border-radius:9px; border:1px solid var(--line); background:var(--bg); color:var(--ink); }
button { font:inherit; font-size:15px; width:100%; margin-top:12px; padding:10px 14px; border-radius:9px; border:1px solid var(--accent);
  background:var(--accent); color:#fff; cursor:pointer; }
button:disabled { opacity:.45; cursor:default; }
#problem { color:var(--bad); font-size:14px; min-height:1.45em; margin:10px 0 0; }
</style>
</head>
<body>
<main>
<h1>Phosphor</h1>
<form id="login">
  <label for="password">Password</label>
  <input id="password" name="password" type="password" autocomplete="current-password" autofocus required>
  <button id="go" type="submit">Sign in</button>
  <p id="problem" role="alert"></p>
</form>
</main>
<script nonce="__NONCE__">
'use strict';
const form = document.getElementById('login'), field = document.getElementById('password');
const problem = document.getElementById('problem'), go = document.getElementById('go');
form.addEventListener('submit', async (event) => {
  event.preventDefault();
  go.disabled = true; problem.textContent = '';
  try {
    const r = await fetch('/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: field.value }) });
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
