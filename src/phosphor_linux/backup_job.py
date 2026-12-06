"""Running one backup.

A backup always runs in its own process (``phosphor-linux backup … --json``). That keeps the
window responsive, lets a run be cancelled by signalling the process, and means the app, the
command line and the scheduled runner all drive exactly the same code. `run_backup` is what
that process executes; `spawn_backup` is how another process starts one and follows it.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import logging.handlers
import os
import re
import signal
import sys
import time
import traceback
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from phosphor_linux import backups, device, paths, store
from phosphor_linux.backups import Health

MODE_AUTO = "auto"  # incremental when a complete backup exists, otherwise the first full backup
MODE_FULL = "full"
MODE_INCREMENTAL = "incremental"
MODES = (MODE_AUTO, MODE_FULL, MODE_INCREMENTAL)

RECOVER_RUN_FULL = "run_full"
RECOVER_DELETE_INCOMPLETE = "delete_incomplete_and_run_full"
RECOVER_OPEN_SETTINGS = "open_settings"
RECOVER_RETRY = "retry"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_UNAVAILABLE = 2  # nothing wrong, the device or drive just is not there right now
EXIT_CANCELLED = 130

DETAIL_LINE_LIMIT = 20
_ACTIVITY_BYTES = 1024 * 1024

Emit = Callable[[dict[str, Any]], None]


@dataclass
class BackupRequest:
    udid: str
    root: Path
    mode: str = MODE_AUTO
    route: str = device.ROUTE_AUTO
    discard_incomplete: bool = False
    stall_timeout: float = 45 * 60  # seconds without any data from the device; 0 disables
    # After the connection drops mid-backup: how long to wait for the device to come back and
    # carry on, in seconds. 0 ends the run at the first drop (the part saved is still kept).
    resume_wait: float = 6 * 60 * 60


@dataclass
class BackupOutcome:
    ok: bool
    title: str
    message: str
    details: str = ""
    recovery: Optional[str] = None
    cancelled: bool = False
    retry_later: bool = False  # the device or drive was simply unavailable; try again soon
    route: str = ""  # USB or Network, once connected
    full: bool = False
    udid: str = ""
    path: str = ""
    resumable: bool = False  # the link dropped or went quiet; the same backup can be continued

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BackupOutcome":
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        known.setdefault("ok", False)
        known.setdefault("title", "Backup Failed")
        known.setdefault("message", "")
        return cls(**known)

    @property
    def exit_code(self) -> int:
        if self.ok:
            return EXIT_OK
        if self.cancelled:
            return EXIT_CANCELLED
        return EXIT_UNAVAILABLE if self.retry_later else EXIT_FAILED

    @property
    def summary(self) -> str:
        return "Completed" if self.ok else ("Cancelled" if self.cancelled else self.message.split("\n")[0])


def device_lock_path(udid: str) -> Path:
    return paths.locks_dir() / f"{udid}.lock"


def _wchar() -> Optional[int]:
    """Bytes this process has written so far (Linux I/O accounting), or None when unavailable."""
    try:
        with open("/proc/self/io", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("wchar:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


class _Activity:
    """Tracks when the device last gave us anything, so a silent run can be stopped."""

    def __init__(self) -> None:
        self.last = time.monotonic()
        self._written = _wchar()

    def touch(self) -> None:
        self.last = time.monotonic()

    def idle_seconds(self) -> float:
        # Progress messages can be minutes apart while one large file streams in, so bytes
        # landing on disk also count as activity.
        written = _wchar()
        if written is not None and self._written is not None and written - self._written >= _ACTIVITY_BYTES:
            self._written = written
            self.touch()
        return time.monotonic() - self.last


def _failure(title: str, message: str, **extra: Any) -> BackupOutcome:
    return BackupOutcome(ok=False, title=title, message=message, **extra)


def _trim_details(text: str) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return "\n".join(lines[-DETAIL_LINE_LIMIT:])


async def run_backup(request: BackupRequest, emit: Emit) -> BackupOutcome:
    """Back up one device. Never raises for ordinary failures: the outcome says what happened."""
    udid, root = request.udid, Path(request.root).expanduser()

    def status(text: str) -> None:
        emit({"event": "status", "text": text})
        log.info("status: %s", text)

    with store.file_lock(device_lock_path(udid), blocking=False) as locked:
        if not locked:
            return _failure(
                "Backup Already Running",
                "Another backup is already running for this device.",
                retry_later=True,  # nothing is wrong; a schedule simply tries again at its next check
                udid=udid,
            )
        try:
            began = time.monotonic()
            outcome = await _run_locked(request, root, emit, status)
            quick_failures = 0
            locked_since: Optional[float] = None
            while outcome.resumable and request.resume_wait > 0:
                # An unfinished backup stays on disk and the device continues into it, so a
                # dropped connection costs only the wait, not the data already saved.
                quick = time.monotonic() - began < QUICK_FAILURE_SECONDS and not _wants_passcode(outcome)
                quick_failures = quick_failures + 1 if quick else 0
                if quick_failures >= QUICK_FAILURE_LIMIT:
                    break
                if not _wants_passcode(outcome):
                    locked_since = None
                elif locked_since is None:
                    locked_since = time.monotonic()
                elif time.monotonic() - locked_since > request.resume_wait:
                    break  # locked for the whole waiting time: stop asking
                emit({"event": "waiting", "reason": outcome.message})
                if _wants_passcode(outcome):
                    status(
                        f"{_clock()}: the device is locked and wants its passcode. Trying again every "
                        "few minutes: unlock it and enter the passcode when it asks."
                    )
                    await asyncio.sleep(LOCKED_RETRY_SECONDS)
                else:
                    status(
                        f"{_clock()}: the connection was lost ({_reason(outcome)}). Waiting for the "
                        "device to come back (same Wi-Fi, charging, unlocked)…"
                    )
                if not await _wait_for_device(request, request.resume_wait):
                    hours = request.resume_wait / 3600
                    outcome.message += (
                        f"\nThe device did not come back within {hours:g} hours. "
                        "What was saved is kept; the next backup continues from there."
                    )
                    break
                status("The device is back. Continuing the backup…")
                began = time.monotonic()
                outcome = await _run_locked(request, root, emit, status)
        except asyncio.CancelledError:
            outcome = BackupOutcome(ok=False, title="Backup Cancelled", message="Cancelled", cancelled=True, udid=udid)
        return outcome


LOCKED_RETRY_SECONDS = 180.0  # a locked device refuses at once; ask again this often


def _clock() -> str:
    return time.strftime("%H:%M")


def _wants_passcode(outcome: BackupOutcome) -> bool:
    return "mberrordomain/208" in f"{outcome.details} {outcome.message}".lower()


def _reason(outcome: BackupOutcome) -> str:
    """The backend's own one-line reason for a failure, for the log: it tells drops apart."""
    lines = [line.strip() for line in (outcome.details or outcome.message or "").splitlines() if line.strip()]
    return (lines[0] if lines else "no reason given")[:160]


QUICK_FAILURE_SECONDS = 120.0
QUICK_FAILURE_LIMIT = 5  # this many drops in a row straight after connecting: stop and say so
RESUME_POLL_SECONDS = 20.0


async def _wait_for_device(request: BackupRequest, limit: float) -> bool:
    """Poll until the device answers again. False when ``limit`` seconds pass first."""
    deadline = time.monotonic() + limit
    while True:
        try:
            async with device.open_lockdown(request.udid, request.route):
                return True
        except asyncio.CancelledError:
            raise
        except Exception:  # not there yet, whatever the reason
            pass
        if time.monotonic() + RESUME_POLL_SECONDS > deadline:
            return False
        await asyncio.sleep(RESUME_POLL_SECONDS)


async def _run_locked(
    request: BackupRequest, root: Path, emit: Emit, status: Callable[[str], None]
) -> BackupOutcome:
    udid = request.udid
    target = str(backups.backup_path(udid, root))
    status("Starting backup…")

    ok, reason = backups.validate_backup_directory(root)
    if not ok:
        return _failure(
            "Backup Folder Not Accessible",
            reason or "Phosphor cannot read or write the selected backup folder.",
            details=str(root),
            recovery=RECOVER_OPEN_SETTINGS,
            retry_later=backups.unmounted_volume_name(root) is not None,
            udid=udid,
            path=str(root),
        )

    health, health_path = backups.metadata_health(udid, root)
    resuming = False
    if health is Health.INCOMPLETE:
        if request.discard_incomplete:
            status("Removing the incomplete backup…")
            try:
                backups.delete_incomplete(udid, root, expected_path=health_path)
            except backups.BackupError as exc:
                return _failure("Incomplete Backup Found", str(exc), details=str(health_path), udid=udid, path=target)
            health = Health.MISSING
        elif health_path.is_dir() and not health_path.is_symlink():
            # A backup that lost its connection. The device skips what is already here.
            resuming = True
            status(
                "Found an unfinished backup. If it was this device's first, the device sends "
                "everything again; only later backups pick up where they stopped."
            )
        else:
            return _failure(
                "Incomplete Backup Found",
                f"{health_path} is in the way: it is not a backup folder. Move or remove it, then try again.",
                details=str(health_path),
                recovery=RECOVER_DELETE_INCOMPLETE,
                udid=udid,
                path=str(health_path),
            )

    if request.mode == MODE_INCREMENTAL and health is not Health.COMPLETE:
        return _failure(
            "Full Backup Required",
            "No complete backup exists for this device yet. Run a full backup first; "
            "later Wi-Fi backups can be incremental.",
            details=target,
            recovery=RECOVER_RUN_FULL,
            udid=udid,
            path=target,
        )
    full = request.mode == MODE_FULL or health is not Health.COMPLETE
    folder = backups.backup_path(udid, root)

    route_used = ""
    try:
        status("Looking for the device…" if request.route != device.ROUTE_USB else "Connecting…")
        async with device.open_lockdown(udid, request.route) as (lockdown, route_used):
            answered = getattr(lockdown, "udid", None)
            if answered and answered != udid:
                # The backup is written to a folder named by the device. Refuse rather than let the
                # checks above have looked at one folder while the data goes to another.
                raise device.DeviceError(
                    f"Expected device {udid} but {answered} answered. Refresh the device list and try again."
                )
            over = "Wi-Fi" if route_used == "Network" else "USB"
            kind = "full" if full else "incremental"
            emit({"event": "connected", "route": route_used, "full": full})
            status(f"Backing up over {over} ({kind}{', starting again' if resuming else ''})…")
            if full:
                backups.mark_unfinished(folder)
            # When continuing, leave the metadata the device wrote alone (full=False keeps it);
            # the library still treats the run as full if that metadata is not usable.
            async with device.steady_heartbeat(lockdown) as heartbeat:
                log.info("heartbeat answered %s", "from its own thread" if heartbeat else "by the backend")
                try:
                    await _transfer(lockdown, root, full and not resuming, request.stall_timeout, emit)
                finally:
                    if heartbeat is not None:
                        log.info("heartbeat: %d answered, ended by the device: %s", heartbeat.beats, heartbeat.lost or "no")
    except asyncio.CancelledError:
        raise
    except _Stalled as exc:
        return _failure(
            "Backup Stopped",
            f"The device sent nothing for {int(exc.minutes)} minutes, so the backup was stopped. "
            "Unlock the device (it may be waiting for its passcode), keep it awake and on the "
            "network, then try again.",
            recovery=RECOVER_RETRY,
            route=route_used,
            full=full,
            udid=udid,
            path=target,
            resumable=True,
        )
    except device.DeviceError as exc:
        return _failure(
            "Device Not Available" if exc.retry_later else "Backup Failed",
            exc.message,
            details=exc.details,
            recovery=RECOVER_RETRY,
            retry_later=exc.retry_later and not route_used,
            route=route_used,
            full=full,
            udid=udid,
            path=target,
        )
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            return _failure(
                "Disk Full",
                f"This computer ran out of space in {root} while saving the backup. Free up space or "
                "choose another backup folder in Settings.",
                recovery=RECOVER_OPEN_SETTINGS,
                route=route_used, full=full, udid=udid, path=target,
            )
        return _exception_failure(exc, route_used, full, udid, target)
    except Exception as exc:
        return _exception_failure(exc, route_used, full, udid, target)

    if backups.looks_like_backup_folder(folder):
        backups.clear_unfinished(folder)
    health, health_path = backups.metadata_health(udid, root)
    if health is Health.COMPLETE:
        emit({"event": "progress", "percent": 100.0})
        return BackupOutcome(
            ok=True, title="Backup Complete", message="Backup complete",
            route=route_used, full=full, udid=udid, path=target,
        )
    return _failure(
        "Backup Metadata Incomplete",
        "The backup finished, but its metadata on this computer is incomplete. Run a fresh full backup "
        "with the device unlocked, over USB if you can.",
        details=str(health_path),
        recovery=RECOVER_RUN_FULL if health is Health.MISSING else RECOVER_DELETE_INCOMPLETE,
        route=route_used, full=full, udid=udid, path=str(health_path),
    )


def _exception_failure(exc: BaseException, route: str, full: bool, udid: str, target: str) -> BackupOutcome:
    message, retry_later = device.describe_exception(exc)
    lower = f"{type(exc).__name__} {exc}".lower()
    recovery = RECOVER_RETRY
    if type(exc).__name__ == "InvalidBackupError" or "mberrordomain/205" in lower or "cannot parse a null" in lower:
        recovery = RECOVER_DELETE_INCOMPLETE
    details = _trim_details("".join(traceback.format_exception_only(type(exc), exc)))
    return _failure(
        "Backup Failed", message, details=details, recovery=recovery,
        # Losing the link mid-transfer is a real failure of this run, not "device absent".
        retry_later=False if route else retry_later,
        route=route, full=full, udid=udid, path=target,
        # describe_exception says "retry later" for exactly the lost-link and went-quiet cases.
        resumable=bool(route) and retry_later and recovery == RECOVER_RETRY,
    )


class _Stalled(Exception):
    def __init__(self, minutes: float) -> None:
        super().__init__(f"no data for {minutes:.0f} minutes")
        self.minutes = minutes


async def _transfer(lockdown: Any, root: Path, full: bool, stall_timeout: float, emit: Emit) -> None:
    from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service

    activity = _Activity()
    last_sent = {"percent": -1.0, "at": 0.0}

    def on_progress(value: Any) -> None:
        activity.touch()
        try:
            percent = max(0.0, min(100.0, float(value)))
        except (TypeError, ValueError):
            return
        now = time.monotonic()
        # The device reports progress per message; throttle so a fast link does not flood the pipe.
        if int(percent) != int(last_sent["percent"]) or now - last_sent["at"] >= 2.0:
            last_sent["percent"], last_sent["at"] = percent, now
            emit({"event": "progress", "percent": round(percent, 1)})

    async def do_backup() -> None:
        async with Mobilebackup2Service(lockdown) as service:
            await service.backup(full=full, backup_directory=root, progress_callback=on_progress)

    phone_log = asyncio.ensure_future(_record_phone_log(lockdown)) if os.environ.get(PHONE_LOG_ENV) else None
    if phone_log is not None:
        await asyncio.sleep(2)  # let it open its service before the backup uses the same client
    task = asyncio.ensure_future(do_backup())
    try:
        while True:
            done, _pending = await asyncio.wait({task}, timeout=30)
            if done:
                task.result()
                return
            if stall_timeout > 0 and activity.idle_seconds() > stall_timeout:
                raise _Stalled(stall_timeout / 60)
    finally:
        for running in (task, phone_log):
            if running is not None and not running.done():
                running.cancel()
                with contextlib.suppress(BaseException):
                    await running


# ---------------------------------------------------------------------------
# The backup process entry point
# ---------------------------------------------------------------------------


DEBUG_LOG_BYTES = 2_000_000
LOOP_LAG_SECONDS = 3.0  # this process answers the device's heartbeat; note when it could not have
PHONE_LOG_ENV = "PHOSPHOR_PHONE_LOG"
# The device's own account of a drop: its heartbeat watcher, lockdown, the backup agent's
# complaints, Wi-Fi link changes, and processes killed for memory.
PHONE_LOG_WANTED = re.compile(
    r" (heartbeatd|lockdownd)[\[(]"
    r"| BackupAgent2?[\[(].*(rror|fail|cancel|abort|disconnect|lost|timed? ?out)"
    r"| wifid[\[(].*(deauth|disassoc|link (down|up)|linkdown|linkup|roam(ed| (start|complete)))"
    r"| kernel.*(jetsam|memorystatus: killing(?!_idle))",
    re.IGNORECASE,
)

log = logging.getLogger("phosphor_linux.backup")


def start_debug_log() -> Optional[logging.Handler]:
    """Keep the backend's warnings and each heartbeat from the device in a small file.

    A device ends every connection from this computer when its heartbeat with it fails, and says
    nothing about why; the backend does, on a logger nobody was reading.
    """
    try:
        path = paths.debug_log_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(path, maxBytes=DEBUG_LOG_BYTES, backupCount=2)
    except OSError:
        return None
    handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    for name, level in (("pymobiledevice3", logging.WARNING), ("pymobiledevice3.lockdown", logging.DEBUG),
                        ("phosphor_linux", logging.INFO)):
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.addHandler(handler)
    return handler


async def _watch_loop_lag() -> None:
    while True:
        before = time.monotonic()
        await asyncio.sleep(1)
        late = time.monotonic() - before - 1
        if late > LOOP_LAG_SECONDS:
            log.warning("this process was held up for %.1f s and could not answer the device meanwhile", late)


async def _record_phone_log(lockdown: Any) -> None:
    """Copy the device's own log lines about the link into the debug log, over the same client.

    It must be the same client: a second one from this computer would open a second heartbeat,
    and the device drops the services of the first when that happens.
    """
    try:
        from pymobiledevice3.services.syslog import SyslogService

        async for line in SyslogService(service_provider=lockdown).watch():
            text = line if isinstance(line, str) else line.decode(errors="replace")
            if PHONE_LOG_WANTED.search(text):
                log.info("device: %s", text.strip()[:500])
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # a diagnostic must never be what ends the backup
        log.warning("the device's log could not be read any further: %r", exc)


def run_backup_process(request: BackupRequest, emit: Emit) -> BackupOutcome:
    """Run `run_backup` to completion, turning SIGTERM / SIGINT into a clean cancellation."""
    start_debug_log()

    async def main() -> BackupOutcome:
        loop = asyncio.get_running_loop()
        lag = asyncio.ensure_future(_watch_loop_lag())
        task = asyncio.ensure_future(run_backup(request, emit))
        task.add_done_callback(lambda _done: lag.cancel())
        for signum in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError, ValueError):
                loop.add_signal_handler(signum, task.cancel)
        try:
            return await task
        except asyncio.CancelledError:
            return BackupOutcome(ok=False, title="Backup Cancelled", message="Cancelled", cancelled=True, udid=request.udid)

    return asyncio.run(main())


def json_emitter(stream: Any = None) -> Emit:
    out = stream or sys.stdout

    def emit(event: dict[str, Any]) -> None:
        try:
            out.write(json.dumps(event) + "\n")
            out.flush()
        except (BrokenPipeError, ValueError):
            pass  # the reader went away; the backup itself carries on

    return emit


# ---------------------------------------------------------------------------
# Starting a backup from another process
# ---------------------------------------------------------------------------


def backup_command(request: BackupRequest) -> list[str]:
    command = [
        sys.executable, "-m", "phosphor_linux", "backup", request.udid,
        "--mode", request.mode, "--route", request.route,
        "--backup-dir", str(request.root),
        "--stall-timeout", str(int(request.stall_timeout // 60)),
        "--resume-wait", str(int(request.resume_wait // 60)),
        "--json",
    ]
    if request.discard_incomplete:
        command.append("--discard-incomplete")
    return command


def child_environment() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def parse_event(line: str | bytes) -> Optional[dict[str, Any]]:
    if isinstance(line, bytes):
        line = line.decode("utf-8", "replace")
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) and "event" in event else None


async def spawn_backup(
    request: BackupRequest,
    on_event: Optional[Emit] = None,
    *,
    on_stderr: Optional[Callable[[str], None]] = None,
    on_process: Optional[Callable[[asyncio.subprocess.Process], None]] = None,
) -> BackupOutcome:
    """Start a backup process, relay its events, and return its outcome.

    Cancelling the awaiting task stops the backup: the whole process group gets SIGTERM, then
    SIGKILL if it has not gone within ten seconds.

    ``on_stderr`` gets each line the process writes to stderr as it arrives. The library logs
    there, including "Please enter the device passcode", which is worth showing to a person.
    ``on_process`` gets the process once started, for whoever wants its pid.
    """
    process = await asyncio.create_subprocess_exec(
        *backup_command(request),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_environment(),
        start_new_session=True,
    )
    if on_process is not None:
        on_process(process)
    outcome: Optional[BackupOutcome] = None
    stderr_tail: list[str] = []

    async def read_stderr() -> None:
        assert process.stderr is not None
        async for raw in process.stderr:
            text = raw.decode("utf-8", "replace").rstrip()
            if text:
                stderr_tail.append(text)
                del stderr_tail[:-DETAIL_LINE_LIMIT]
                if on_stderr is not None:
                    with contextlib.suppress(Exception):
                        on_stderr(text)

    stderr_task = asyncio.ensure_future(read_stderr())
    try:
        assert process.stdout is not None
        async for raw in process.stdout:
            event = parse_event(raw)
            if event is None:
                continue
            if event["event"] == "result":
                outcome = BackupOutcome.from_dict(event)
            elif on_event is not None:
                on_event(event)
        await process.wait()
    except asyncio.CancelledError:
        await terminate_process_group(process)
        raise
    finally:
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(stderr_task, timeout=2)

    if outcome is None:
        outcome = _failure(
            "Backup Failed",
            "The backup process ended unexpectedly.",
            details="\n".join(stderr_tail) or f"exit code {process.returncode}",
            udid=request.udid,
        )
    return outcome


async def terminate_process_group(process: asyncio.subprocess.Process, grace: float = 10.0) -> None:
    if process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), timeout=grace)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await process.wait()
