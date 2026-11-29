"""The moving parts behind the window: watching for devices and running backups."""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass
from typing import Optional

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer

from phosphor_linux import backup_job, device, known_devices, queueing
from phosphor_linux.backup_job import BackupOutcome, BackupRequest
from phosphor_linux.gui.backend import Backend
from phosphor_linux.gui.bridge import AsyncBridge
from phosphor_linux.gui.events import Callbacks
from phosphor_linux.models import Device

POLL_MS = 4000
WIFI_SCAN_INTERVAL = 30.0
DETAIL_REFRESH_INTERVAL = 30.0


# ---------------------------------------------------------------------------
# Devices
# ---------------------------------------------------------------------------


async def _scan(backend: Backend, include_wifi: bool, cached: dict[str, Device], stale: set[str]):
    usb_error = ""
    try:
        usb = await backend.list_usbmux()
    except Exception as exc:
        usb, usb_error = [], device.describe_exception(exc)[0]
    for found in usb:
        known = cached.get(found.udid)
        if known is not None and found.udid not in stale:
            for name in ("name", "product_type", "ios_version", "device_class", "serial", "paired",
                         "wifi_enabled", "will_encrypt", "error"):
                setattr(found, name, getattr(known, name))
        else:
            try:
                await backend.fill_details(found)
            except Exception as exc:
                found.error = device.describe_exception(exc)[0]

    wifi: Optional[list[Device]] = None
    wifi_error = ""
    if include_wifi:
        try:
            wifi = await backend.scan_wifi()
        except Exception as exc:
            wifi, wifi_error = [], device.describe_exception(exc)[0]
    return usb, usb_error, wifi, wifi_error


class DeviceMonitor(QObject):
    """Keeps an up-to-date list of devices: USB every few seconds, Wi-Fi every half minute."""

    def __init__(self, bridge: AsyncBridge, backend: Backend, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.changed = Callbacks()
        self._bridge, self._backend = bridge, backend
        self.devices: list[Device] = []
        self.usb_error = ""
        self.wifi_error = ""
        self.scanned_once = False
        self.pause_wifi = False  # set while a backup runs, so scans never disturb its connection
        self.busy_udids: set[str] = set()
        self._details: dict[str, Device] = {}
        self._details_at: dict[str, float] = {}
        self._wifi = queueing.GraceCache[Device](max_missed_scans=1)
        self._wifi_now: list[Device] = []
        self._last_wifi_scan = 0.0
        self._busy = False
        self._force_pending = False
        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(lambda: self._poll(False))

    def start(self) -> None:
        self._timer.start()
        self._poll(True)

    def stop(self) -> None:
        self._timer.stop()

    def refresh(self) -> None:
        """Rescan everything now (the Refresh button, or after something changed a device)."""
        self._poll(True)

    def find(self, udid: str) -> Optional[Device]:
        return next((d for d in self.devices if device.same_udid(d.udid, udid)), None)

    def _poll(self, force: bool) -> None:
        if self._busy:
            self._force_pending = self._force_pending or force
            return
        now = time.monotonic()
        include_wifi = (force or now - self._last_wifi_scan >= WIFI_SCAN_INTERVAL) and not self.pause_wifi
        stale = {
            udid for udid, known in self._details.items()
            if udid not in self.busy_udids
            and (force or not known.paired or bool(known.error) or now - self._details_at.get(udid, 0) >= DETAIL_REFRESH_INTERVAL)
        }
        self._busy = True
        self._bridge.submit(
            _scan(self._backend, include_wifi, copy.deepcopy(self._details), stale), self._on_scan, self._on_failed,
        )

    def _on_failed(self, error: BaseException) -> None:
        self._busy = False
        self.usb_error = device.describe_exception(error)[0]
        self.scanned_once = True
        self.changed.emit()

    def _on_scan(self, result) -> None:
        usb, usb_error, wifi, wifi_error = result
        self._busy = False
        now = time.monotonic()
        before = ([d.to_dict() for d in self.devices], self.usb_error, self.wifi_error, self.scanned_once)

        present = {d.udid for d in usb}
        for found in usb:
            previous = self._details.get(found.udid)
            if previous is None or previous.to_dict() != found.to_dict():
                self._details_at[found.udid] = now
            elif now - self._details_at.get(found.udid, 0) >= DETAIL_REFRESH_INTERVAL:
                self._details_at[found.udid] = now
            self._details[found.udid] = copy.deepcopy(found)
        for gone in [udid for udid in self._details if udid not in present]:
            self._details.pop(gone, None)
            self._details_at.pop(gone, None)

        if wifi is not None:
            self._last_wifi_scan = now
            self.wifi_error = wifi_error
            if not wifi_error:
                self._wifi_now = self._wifi.merge((d.udid, d) for d in wifi)
        self.usb_error = usb_error
        self.scanned_once = True
        self.devices = device.merge_devices(copy.deepcopy(usb), copy.deepcopy(self._wifi_now))
        try:
            known_devices.remember(self.devices)
        except OSError:
            pass

        after = ([d.to_dict() for d in self.devices], self.usb_error, self.wifi_error, True)
        if before != after:
            self.changed.emit()
        if self._force_pending:
            self._force_pending = False
            self._poll(True)


# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------

QUEUED, RUNNING, COMPLETED, FAILED, CANCELLED = "queued", "running", "completed", "failed", "cancelled"
TERMINAL = (COMPLETED, FAILED, CANCELLED)


@dataclass
class Activity:
    udid: str
    name: str
    request: BackupRequest
    state: str = QUEUED
    percent: float = 0.0
    text: str = "Waiting for another backup to finish…"
    route: str = ""
    outcome: Optional[BackupOutcome] = None

    @property
    def active(self) -> bool:
        return self.state in (QUEUED, RUNNING)


class BackupController(QObject):
    """Runs backups as child processes, a couple at a time, one per device."""

    def __init__(self, backend: Backend, max_concurrent: int = 2, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.changed = Callbacks()
        self.finished = Callbacks()  # called with the Activity that just reached a final state
        self._backend = backend
        self._queue = queueing.BackupJobQueue(max_concurrent)
        self._activities: dict[str, Activity] = {}
        self._processes: dict[str, QProcess] = {}
        self._buffers: dict[str, bytes] = {}
        self._cancelled: set[str] = set()

    # -- queries ---------------------------------------------------------

    def activities(self) -> list[Activity]:
        return list(self._activities.values())

    def activity(self, udid: str) -> Optional[Activity]:
        return self._activities.get(udid)

    def is_active(self, udid: str) -> bool:
        activity = self._activities.get(udid)
        return activity is not None and activity.active

    def active_udids(self) -> set[str]:
        return {udid for udid, a in self._activities.items() if a.active}

    def any_active(self) -> bool:
        return any(a.active for a in self._activities.values())

    # -- commands --------------------------------------------------------

    def start(self, request: BackupRequest, name: str) -> str:
        """Start or queue a backup. Returns ``started``, ``queued`` or ``duplicate``."""
        verdict = self._queue.enqueue(request.udid)
        if verdict == queueing.DUPLICATE:
            return verdict
        self._activities[request.udid] = Activity(udid=request.udid, name=name, request=request)
        if verdict == queueing.STARTED:
            self._launch(request.udid)
        self.changed.emit()
        return verdict

    def cancel(self, udid: str) -> None:
        verdict = self._queue.cancel(udid)
        activity = self._activities.get(udid)
        if verdict == queueing.REMOVED_QUEUED and activity is not None:
            self._finish(activity, CANCELLED, "Cancelled", None, release=False)
        elif verdict == queueing.CANCEL_RUNNING:
            self._cancelled.add(udid)
            if activity is not None:
                activity.text = "Cancelling…"
                self.changed.emit()
            process = self._processes.get(udid)
            if process is not None:
                process.terminate()
                QTimer.singleShot(10_000, lambda p=process: p.kill() if p.state() != QProcess.NotRunning else None)

    def dismiss(self, udid: str) -> None:
        activity = self._activities.get(udid)
        if activity is not None and not activity.active:
            del self._activities[udid]
            self.changed.emit()

    def shutdown(self) -> None:
        """Stop everything before the window closes, so no backup is left running unseen."""
        for udid in list(self._queue.queued):
            self._queue.cancel(udid)
        for udid, process in list(self._processes.items()):
            self._cancelled.add(udid)
            process.terminate()
        for process in list(self._processes.values()):
            if not process.waitForFinished(8000):
                process.kill()
                process.waitForFinished(2000)

    # -- internals -------------------------------------------------------

    def _launch(self, udid: str) -> None:
        activity = self._activities[udid]
        activity.state, activity.text, activity.percent = RUNNING, "Starting backup…", 0.0
        command = self._backend.backup_command(activity.request)
        process = QProcess(self)
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("PYTHONUNBUFFERED", "1")
        process.setProcessEnvironment(environment)
        process.setProgram(command[0])
        process.setArguments(command[1:])
        process.readyReadStandardOutput.connect(lambda u=udid: self._read(u))
        process.finished.connect(lambda _code, _status, u=udid: self._exited(u))
        process.errorOccurred.connect(lambda error, u=udid: self._start_failed(u, error))
        self._processes[udid] = process
        self._buffers[udid] = b""
        process.start()

    def _read(self, udid: str) -> None:
        process, activity = self._processes.get(udid), self._activities.get(udid)
        if process is None or activity is None:
            return
        data = self._buffers.get(udid, b"") + bytes(process.readAllStandardOutput().data())
        *lines, rest = data.split(b"\n")
        self._buffers[udid] = rest
        touched = False
        for line in lines:
            event = backup_job.parse_event(line)
            if event is None:
                continue
            kind = event["event"]
            if kind == "status" and udid not in self._cancelled:
                activity.text = str(event.get("text", ""))
            elif kind == "progress":
                activity.percent = float(event.get("percent", 0.0))
            elif kind == "connected":
                activity.route = str(event.get("route", ""))
            elif kind == "result":
                activity.outcome = BackupOutcome.from_dict(event)
            touched = True
        if touched:
            self.changed.emit()

    def _start_failed(self, udid: str, error: QProcess.ProcessError) -> None:
        if error != QProcess.FailedToStart:
            return
        activity = self._activities.get(udid)
        if activity is None:
            return
        activity.outcome = BackupOutcome(
            ok=False, title="Backup Failed", message="The backup process could not be started.",
            details=self._processes[udid].errorString() if udid in self._processes else "", udid=udid,
        )
        self._exited(udid)

    def _exited(self, udid: str) -> None:
        process = self._processes.pop(udid, None)
        activity = self._activities.get(udid)
        if activity is None or not activity.active:
            return
        if process is not None:
            self._read_remaining(udid, process)
        self._buffers.pop(udid, None)
        cancelled = udid in self._cancelled
        self._cancelled.discard(udid)
        outcome = activity.outcome
        if cancelled or (outcome is not None and outcome.cancelled):
            self._finish(activity, CANCELLED, "Cancelled", outcome)
        elif outcome is None:
            stderr = bytes(process.readAllStandardError().data()).decode("utf-8", "replace") if process else ""
            outcome = BackupOutcome(
                ok=False, title="Backup Failed", message="The backup process ended unexpectedly.",
                details="\n".join(stderr.strip().splitlines()[-backup_job.DETAIL_LINE_LIMIT:]), udid=udid,
            )
            self._finish(activity, FAILED, outcome.message, outcome)
        elif outcome.ok:
            activity.percent = 100.0
            self._finish(activity, COMPLETED, "Backup complete", outcome)
        else:
            self._finish(activity, FAILED, outcome.summary, outcome)
        if process is not None:
            process.deleteLater()

    def _read_remaining(self, udid: str, process: QProcess) -> None:
        self._processes[udid] = process
        try:
            self._read(udid)
            leftover = self._buffers.get(udid, b"")
            if leftover.strip():
                self._buffers[udid] = leftover + b"\n"
                self._read(udid)
        finally:
            self._processes.pop(udid, None)

    def _finish(self, activity: Activity, state: str, text: str, outcome: Optional[BackupOutcome], release: bool = True) -> None:
        activity.state, activity.text, activity.outcome = state, text, outcome
        following = self._queue.finish(activity.udid) if release else None
        if following is not None and following in self._activities:
            self._launch(following)
        self.changed.emit()
        self.finished.emit(activity)
