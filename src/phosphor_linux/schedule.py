"""Scheduled backups.

Upstream Phosphor keeps itself running in the background and checks every five minutes
whether a backup is due. On Linux the same check (`tick`) is a short command that a systemd
user timer runs every five minutes, so schedules fire whether or not the window is open.

A schedule belongs to one device. When its time arrives and the device is not reachable (out
of the house, asleep, drive unplugged), the schedule stays due and the next check tries again,
so a phone that comes home an hour late is still backed up that day.
"""

from __future__ import annotations

import asyncio
import calendar
import contextlib
import datetime as dt
from dataclasses import asdict, dataclass, fields
from typing import Any, Awaitable, Callable, Optional

from phosphor_linux import backup_job, device, notify, paths, settings, store
from phosphor_linux.backup_job import BackupOutcome, BackupRequest

HOURLY, DAILY, WEEKLY, BIWEEKLY, MONTHLY = "hourly", "daily", "weekly", "biweekly", "monthly"
FREQUENCY_LABELS = {
    HOURLY: "Every hour",
    DAILY: "Daily",
    WEEKLY: "Weekly",
    BIWEEKLY: "Every 2 weeks",
    MONTHLY: "Monthly",
}
LOG_LIMIT = 50
TICK_MINUTES = 5


@dataclass
class Schedule:
    target_udid: str
    target_name: str = ""
    enabled: bool = False
    frequency: str = DAILY
    wifi_only: bool = True
    preferred_hour: int = 2
    preferred_minute: int = 0
    incremental_only: bool = True
    last_run: Optional[str] = None  # ISO 8601 with offset
    next_run: Optional[str] = None
    last_result: Optional[str] = None

    @property
    def last_run_date(self) -> Optional[dt.datetime]:
        return parse_date(self.last_run)

    @property
    def next_run_date(self) -> Optional[dt.datetime]:
        return parse_date(self.next_run)

    @property
    def label(self) -> str:
        return self.target_name or f"Device …{self.target_udid[-8:]}"

    def describe(self) -> str:
        when = FREQUENCY_LABELS.get(self.frequency, self.frequency)
        if self.frequency == HOURLY:
            when += f" at :{self.preferred_minute:02d}"
        else:
            when += f" at {self.preferred_hour:02d}:{self.preferred_minute:02d}"
        return f"{when}, {'Wi-Fi only' if self.wifi_only else 'USB or Wi-Fi'}"


@dataclass
class LogEntry:
    date: str
    message: str
    ok: bool


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------


def now_local() -> dt.datetime:
    return dt.datetime.now().astimezone()


def parse_date(value: Optional[str]) -> Optional[dt.datetime]:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone()  # naive values are read as local time


def format_date(value: Optional[dt.datetime]) -> Optional[str]:
    return value.astimezone().isoformat(timespec="seconds") if value else None


def _add_months(value: dt.datetime, months: int) -> dt.datetime:
    month_index = value.month - 1 + months
    year, month = value.year + month_index // 12, month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def next_run_date(schedule: Schedule, now: Optional[dt.datetime] = None) -> Optional[dt.datetime]:
    """When ``schedule`` should next fire: the preferred time, one interval after the last run.

    Works in local wall-clock time so "daily at 02:00" stays at 02:00 across a clock change.
    """
    if not schedule.enabled:
        return None
    now_aware = (now or now_local()).astimezone()
    now_wall = now_aware.replace(tzinfo=None)
    last = schedule.last_run_date
    anchor = last.astimezone().replace(tzinfo=None) if last else now_wall

    def at_preferred_time(day: dt.datetime) -> dt.datetime:
        return day.replace(hour=schedule.preferred_hour, minute=schedule.preferred_minute, second=0, microsecond=0)

    def advance(value: dt.datetime) -> dt.datetime:
        if schedule.frequency == HOURLY:
            aligned = value.replace(minute=schedule.preferred_minute, second=0, microsecond=0)
            return aligned + dt.timedelta(hours=1) if aligned <= value else aligned
        if schedule.frequency == WEEKLY:
            return value + dt.timedelta(days=7)
        if schedule.frequency == BIWEEKLY:
            return value + dt.timedelta(days=14)
        if schedule.frequency == MONTHLY:
            return _add_months(value, 1)
        return value + dt.timedelta(days=1)

    hourly = schedule.frequency == HOURLY
    if hourly:
        upcoming = advance(anchor)
    elif last is not None:
        upcoming = at_preferred_time(advance(anchor))
    else:
        upcoming = at_preferred_time(now_wall)
    while upcoming <= now_wall:
        upcoming = advance(upcoming) if hourly else at_preferred_time(advance(upcoming))
    return upcoming.astimezone()  # a naive datetime is read as local time


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def _from_dict(raw: Any) -> Optional[Schedule]:
    if not isinstance(raw, dict) or not raw.get("target_udid"):
        return None
    known = {f.name for f in fields(Schedule)}
    try:
        schedule = Schedule(**{k: v for k, v in raw.items() if k in known})
    except TypeError:
        return None
    if schedule.frequency not in FREQUENCY_LABELS:
        schedule.frequency = DAILY
    schedule.preferred_hour = min(23, max(0, int(schedule.preferred_hour)))
    schedule.preferred_minute = min(59, max(0, int(schedule.preferred_minute)))
    return schedule


def _read() -> list[Schedule]:
    raw = store.read_json(paths.schedules_file(), [])
    items = raw if isinstance(raw, list) else []
    result: list[Schedule] = []
    for item in items:
        schedule = _from_dict(item)
        if schedule and not any(s.target_udid == schedule.target_udid for s in result):
            result.append(schedule)
    return result


def _write(schedules: list[Schedule]) -> None:
    store.write_json(paths.schedules_file(), [asdict(s) for s in schedules])


def _lock():
    return store.file_lock(store.lock_path_for(paths.schedules_file()))


def load() -> list[Schedule]:
    return _read()


def get(udid: str) -> Optional[Schedule]:
    return next((s for s in _read() if s.target_udid == udid), None)


def update(udid: str, change: Callable[[Schedule], None], *, create_name: Optional[str] = None) -> Optional[Schedule]:
    """Apply ``change`` to the stored schedule for ``udid`` and save it.

    The file is re-read under a lock first, so two writers (say, the settings page and a
    scheduled run finishing) each change only their own fields. With ``create_name`` a missing
    schedule is created; otherwise a schedule deleted meanwhile stays deleted.
    """
    with _lock():
        schedules = _read()
        schedule = next((s for s in schedules if s.target_udid == udid), None)
        if schedule is None:
            if create_name is None:
                return None
            schedule = Schedule(target_udid=udid, target_name=create_name)
            schedules.append(schedule)
        change(schedule)
        _write(schedules)
        return schedule


def configure(udid: str, name: str = "", **changes: Any) -> Schedule:
    """Create or edit a schedule; the next run is recalculated from the new settings."""
    allowed = {"enabled", "frequency", "wifi_only", "preferred_hour", "preferred_minute", "incremental_only"}
    unknown = set(changes) - allowed
    if unknown:
        raise ValueError(f"unknown schedule settings: {', '.join(sorted(unknown))}")
    if "frequency" in changes and changes["frequency"] not in FREQUENCY_LABELS:
        raise ValueError(f"unknown frequency {changes['frequency']!r}")

    def change(schedule: Schedule) -> None:
        if name:
            schedule.target_name = name
        for key, value in changes.items():
            setattr(schedule, key, value)
        schedule.preferred_hour = min(23, max(0, int(schedule.preferred_hour)))
        schedule.preferred_minute = min(59, max(0, int(schedule.preferred_minute)))
        schedule.next_run = format_date(next_run_date(schedule))

    result = update(udid, change, create_name=name or "")
    assert result is not None
    return result


def remove(udid: str) -> bool:
    with _lock():
        schedules = _read()
        remaining = [s for s in schedules if s.target_udid != udid]
        if len(remaining) == len(schedules):
            return False
        _write(remaining)
        return True


def any_enabled() -> bool:
    return any(s.enabled for s in _read())


# ---------------------------------------------------------------------------
# Log
# ---------------------------------------------------------------------------


def read_log() -> list[LogEntry]:
    raw = store.read_json(paths.schedule_log_file(), [])
    entries = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and "date" in item and "message" in item:
            entries.append(LogEntry(str(item["date"]), str(item["message"]), bool(item.get("ok"))))
    return entries


def add_log(message: str, ok: bool) -> None:
    path = paths.schedule_log_file()
    with store.file_lock(store.lock_path_for(path)):
        entries = read_log()
        entries.insert(0, LogEntry(format_date(now_local()) or "", message, ok))
        store.write_json(path, [asdict(e) for e in entries[:LOG_LIMIT]])


def clear_log() -> None:
    path = paths.schedule_log_file()
    with store.file_lock(store.lock_path_for(path)):
        store.write_json(path, [])


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------

Runner = Callable[[BackupRequest], Awaitable[BackupOutcome]]
Discoverer = Callable[[], Awaitable[device.Discovery]]


def request_for(schedule: Schedule) -> BackupRequest:
    config = settings.load()
    return BackupRequest(
        udid=schedule.target_udid,
        root=config.active_backup_dir,
        # "Incremental when possible": the first run still makes the required full backup.
        mode=backup_job.MODE_AUTO if schedule.incremental_only else backup_job.MODE_FULL,
        route=device.ROUTE_WIFI if schedule.wifi_only else device.ROUTE_AUTO,
        stall_timeout=config.stall_timeout_minutes * 60,
    )


def _waiting(schedule: Schedule, reason: str) -> None:
    """Keep the schedule due and note why, without filling the log with the same line."""
    message = f"Waiting to retry: {reason}"
    previous = get(schedule.target_udid)
    if previous is None or previous.last_result == message:
        return
    update(schedule.target_udid, lambda s: setattr(s, "last_result", message))
    add_log(f"{schedule.label}: {message}", ok=False)


def _record(schedule: Schedule, outcome: BackupOutcome) -> None:
    finished = now_local()

    def change(stored: Schedule) -> None:
        stored.last_run = format_date(finished)
        stored.last_result = outcome.summary
        stored.next_run = format_date(next_run_date(stored, finished))

    update(schedule.target_udid, change)
    if outcome.ok:
        add_log(f"{schedule.label}: backup completed", ok=True)
    else:
        add_log(f"{schedule.label}: backup failed: {outcome.summary}", ok=False)


def record_outcome(schedule: Schedule, outcome: BackupOutcome) -> None:
    """Note how a schedule's run went. An unreachable device leaves the schedule due."""
    if outcome.retry_later:
        _waiting(schedule, outcome.summary)
    else:
        _record(schedule, outcome)


async def run_schedule(schedule: Schedule, runner: Optional[Runner] = None, announce: bool = True) -> BackupOutcome:
    """Run one schedule's backup now and record the result."""
    runner = runner or backup_job.spawn_backup
    add_log(f"{schedule.label}: scheduled backup started", ok=True)
    if announce:
        notify.send(
            f"Backing up {schedule.label}",
            "If the device asks for its passcode, enter it to let the backup start.",
            event=notify.STARTED, device=schedule.label, udid=schedule.target_udid,
        )
    try:
        outcome = await runner(request_for(schedule))
    except asyncio.CancelledError:
        add_log(f"{schedule.label}: backup cancelled", ok=False)
        raise
    except Exception as exc:
        outcome = BackupOutcome(ok=False, title="Backup Failed", message=str(exc) or type(exc).__name__)

    record_outcome(schedule, outcome)
    if outcome.retry_later:
        return outcome
    if announce:
        if outcome.ok:
            notify.send(
                f"{schedule.label} backed up", "The scheduled backup finished.",
                event=notify.COMPLETED, device=schedule.label, udid=schedule.target_udid,
            )
        elif not outcome.cancelled:
            notify.send(
                f"Backup of {schedule.label} failed", outcome.summary, urgent=True,
                event=notify.FAILED, device=schedule.label, udid=schedule.target_udid,
            )
    return outcome


def due_schedules(now: Optional[dt.datetime] = None) -> list[Schedule]:
    """Enabled schedules whose time has come. Fills in a missing next-run time as a side effect."""
    moment = now or now_local()
    due: list[Schedule] = []
    for schedule in _read():
        if not schedule.enabled:
            continue
        upcoming = schedule.next_run_date
        if upcoming is None:
            upcoming = next_run_date(schedule, moment)
            stamp = format_date(upcoming)
            update(schedule.target_udid, lambda s, stamp=stamp: setattr(s, "next_run", stamp))
            schedule.next_run = stamp
        if upcoming is not None and moment >= upcoming:
            due.append(schedule)
    return due


async def tick(
    now: Optional[dt.datetime] = None,
    runner: Optional[Runner] = None,
    discoverer: Optional[Discoverer] = None,
) -> list[tuple[Schedule, BackupOutcome]]:
    """One scheduler pass: back up every due device that is reachable right now.

    Only one pass runs at a time (a second one returns immediately), and each device has its
    own lock besides, so the timer, the window and a manual run can never double up.
    """
    with store.file_lock(paths.locks_dir() / "scheduler.lock", blocking=False) as held:
        if not held:
            return []
        due = due_schedules(now)
        if not due:
            return []

        discover = discoverer or (lambda: device.discover(include_wifi=True, wifi_timeout=device.WIFI_CONNECT_BROWSE_TIMEOUT))
        try:
            discovery = await discover()
        except Exception as exc:
            discovery = device.Discovery(usbmux_ok=False, wifi_error=device.describe_exception(exc)[0])

        ready: list[Schedule] = []
        for schedule in due:
            found = discovery.find(schedule.target_udid)
            if found is not None and (found.on_wifi or not schedule.wifi_only):
                ready.append(schedule)
            elif schedule.wifi_only:
                _waiting(schedule, discovery.wifi_error or "the device is not available over Wi-Fi")
            else:
                _waiting(schedule, "the device is not connected")
        if not ready:
            return []

        limit = asyncio.Semaphore(settings.load().max_concurrent_backups)
        results: list[tuple[Schedule, BackupOutcome]] = []

        async def run(schedule: Schedule) -> None:
            async with limit:
                results.append((schedule, await run_schedule(schedule, runner)))

        tasks = [asyncio.ensure_future(run(schedule)) for schedule in ready]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return results
