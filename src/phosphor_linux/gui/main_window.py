"""The main window: navigation, the running-backups strip, and the glue between pages."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QListWidget, QListWidgetItem, QMainWindow, QMessageBox, QProgressBar, QStackedWidget,
    QVBoxLayout, QWidget,
)

from phosphor_linux import backup_job, backups, device, doctor, known_devices, schedule, settings
from phosphor_linux.backup_job import BackupRequest
from phosphor_linux.gui import controller as ctl
from phosphor_linux.gui import widgets as w
from phosphor_linux.gui.backend import Backend
from phosphor_linux.gui.backups_page import BackupsPage
from phosphor_linux.gui.bridge import AsyncBridge
from phosphor_linux.gui.devices_page import DevicesPage
from phosphor_linux.gui.schedule_page import SchedulePage
from phosphor_linux.gui.settings_page import SettingsPage

PAGE_DEVICES, PAGE_BACKUPS, PAGE_SCHEDULE, PAGE_SETTINGS = range(4)


class ActivityRow(QWidget):
    def __init__(self, udid: str, on_cancel: Callable[[str], None], on_dismiss: Callable[[str], None]) -> None:
        super().__init__()
        self.udid = udid
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(12)
        self.name = w.label()
        self.name.setMinimumWidth(170)
        layout.addWidget(self.name)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedWidth(220)
        layout.addWidget(self.progress)
        self.text = w.label(role="small")
        layout.addWidget(self.text, 1)
        self.cancel = w.button("Cancel", flat=True)
        self.cancel.clicked.connect(lambda: on_cancel(self.udid))
        layout.addWidget(self.cancel)
        self.dismiss = w.button("Dismiss", flat=True)
        self.dismiss.clicked.connect(lambda: on_dismiss(self.udid))
        layout.addWidget(self.dismiss)

    def refresh(self, activity: ctl.Activity) -> None:
        self.name.setText(f"<b>{activity.name}</b>")
        running_blind = activity.state == ctl.RUNNING and activity.percent <= 0
        self.progress.setRange(0, 0 if running_blind else 1000)
        self.progress.setValue(int(activity.percent * 10))
        self.progress.setVisible(activity.active)
        percent = f" {activity.percent:.0f}%" if activity.state == ctl.RUNNING and activity.percent > 0 else ""
        self.text.setText(f"{activity.text}{percent}")
        role = {ctl.COMPLETED: "ok", ctl.FAILED: "bad"}.get(activity.state, "small")
        w.set_prop(self.text, "role", role)
        self.cancel.setVisible(activity.active)
        self.dismiss.setVisible(not activity.active)


class MainWindow(QMainWindow):
    def __init__(self, backend: Backend) -> None:
        super().__init__()
        self.backend = backend
        self.bridge = AsyncBridge(self)
        self.monitor = ctl.DeviceMonitor(self.bridge, backend, self)
        self.controller = ctl.BackupController(backend, settings.load().max_concurrent_backups, self)

        self.backups: list[backups.BackupInfo] = []
        self.incomplete: list[Path] = []
        self.backups_error = ""
        self.schedules: dict[str, schedule.Schedule] = {}
        self.timer_running = False
        self._scheduled_runs: dict[str, schedule.Schedule] = {}
        self._activity_rows: dict[str, ActivityRow] = {}
        self._closing = False

        self.setWindowTitle("Phosphor" + (" (demo)" if backend.demo else ""))
        self.resize(1040, 720)
        self.setMinimumSize(860, 560)
        self._build()

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(120)
        self._refresh_timer.timeout.connect(self._refresh_now)
        self.monitor.changed.connect(self.request_refresh)
        self.controller.changed.connect(self.request_refresh)
        self.controller.finished.connect(self._backup_finished)

        self._slow_timer = QTimer(self)
        self._slow_timer.setInterval(15_000)
        self._slow_timer.timeout.connect(self._slow_tick)
        self._slow_timer.start()
        self._fallback_timer = QTimer(self)
        self._fallback_timer.setInterval(schedule.TICK_MINUTES * 60_000)
        self._fallback_timer.timeout.connect(self._fallback_tick)
        self._fallback_timer.start()

        self.reload_schedules()
        self.reload_backups()
        self.schedule_page.sync_timer()
        self.monitor.start()
        QTimer.singleShot(20_000, self._fallback_tick)

    # -- layout ----------------------------------------------------------

    def _build(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        outer = QHBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(196)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(12, 18, 12, 14)
        side.setSpacing(4)
        brand = w.label("Phosphor")
        brand.setObjectName("brand")
        side.addWidget(brand)
        sub = w.label("Wireless backups for Linux" if not self.backend.demo else "Demo: invented devices")
        sub.setObjectName("brandSub")
        side.addWidget(sub)
        self.nav = QListWidget()
        self.nav.setObjectName("nav")
        self.nav.setFocusPolicy(Qt.NoFocus)
        for text in ("Devices", "Backups", "Schedule", "Settings"):
            self.nav.addItem(QListWidgetItem(text))
        self.nav.currentRowChanged.connect(self._page_changed)
        side.addWidget(self.nav, 1)
        outer.addWidget(sidebar)

        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        self.stack = QStackedWidget()
        self.devices_page = DevicesPage(self)
        self.backups_page = BackupsPage(self)
        self.schedule_page = SchedulePage(self)
        self.settings_page = SettingsPage(self)
        for page in (self.devices_page, self.backups_page, self.schedule_page, self.settings_page):
            self.stack.addWidget(page)
        right.addWidget(self.stack, 1)

        self.activity_frame = QFrame()
        self.activity_frame.setObjectName("activity")
        self.activity_layout = QVBoxLayout(self.activity_frame)
        self.activity_layout.setContentsMargins(28, 10, 28, 10)
        self.activity_layout.setSpacing(2)
        self.activity_frame.hide()
        right.addWidget(self.activity_frame)
        outer.addLayout(right, 1)
        self.nav.setCurrentRow(PAGE_DEVICES)

    def _page_changed(self, row: int) -> None:
        self.stack.setCurrentIndex(row)
        page = self.stack.currentWidget()
        if page is self.schedule_page:
            self.reload_schedules()
            self.schedule_page.check_timer()
        page.refresh()

    # -- shared state the pages read --------------------------------------

    def backup_root(self) -> Path:
        return settings.load().active_backup_dir

    def backup_for(self, udid: str) -> Optional[backups.BackupInfo]:
        return next((b for b in self.backups if device.same_udid(b.udid or b.id, udid)), None)

    def schedule_for(self, udid: str) -> Optional[schedule.Schedule]:
        return self.schedules.get(udid)

    def after(self, milliseconds: int, callback: Callable[[], None]) -> None:
        QTimer.singleShot(milliseconds, self, callback)

    def readiness_checks(self):
        if self.backend.demo:
            async def canned() -> list[doctor.Check]:
                return [
                    doctor.Check("Demo mode", doctor.OK, "These devices are invented; nothing here touches a real device."),
                    doctor.Check("Backup folder", doctor.OK, str(self.backup_root())),
                ]
            return canned()
        return doctor.run_checks()

    def name_for(self, udid: str) -> str:
        found = self.monitor.find(udid)
        if found is not None:
            return found.display_name
        plan = self.schedules.get(udid)
        if plan is not None and plan.target_name:
            return plan.target_name
        known = known_devices.get(udid)
        if known is not None and known.name:
            return known.name
        info = self.backup_for(udid)
        return info.device_name if info is not None else f"Device …{udid[-8:]}"

    # -- reloading -------------------------------------------------------

    def reload_schedules(self) -> None:
        self.schedules = {item.target_udid: item for item in schedule.load()}
        self.request_refresh()

    def reload_backups(self) -> None:
        root = self.backup_root()

        def scan():
            try:
                return backups.discover(root), backups.find_incomplete(root), ""
            except backups.BackupError as exc:
                return [], [], str(exc)

        def done(result) -> None:
            self.backups, self.incomplete, self.backups_error = result
            self.backups_page.refresh()
            self.request_refresh()

        self.bridge.call(scan, done)

    def request_refresh(self) -> None:
        if not self._refresh_timer.isActive():
            self._refresh_timer.start()

    def _refresh_now(self) -> None:
        if self._closing:
            return
        self.monitor.pause_wifi = self.controller.any_active()
        self.monitor.busy_udids = self.controller.active_udids()
        self._refresh_activity()
        page = self.stack.currentWidget()
        if page is self.devices_page or page is self.schedule_page:
            page.refresh()

    def _slow_tick(self) -> None:
        # Scheduled runs happen in another process; pick up what they changed.
        before = {u: (p.last_run, p.next_run, p.last_result, p.enabled) for u, p in self.schedules.items()}
        self.schedules = {item.target_udid: item for item in schedule.load()}
        after = {u: (p.last_run, p.next_run, p.last_result, p.enabled) for u, p in self.schedules.items()}
        if before != after:
            self.reload_backups()
            self.request_refresh()

    def _fallback_tick(self) -> None:
        """Without a systemd timer, run due schedules from here for as long as the window is open."""
        if self._closing or self.timer_running or self.backend.demo:
            return
        if not any(plan.enabled for plan in self.schedules.values()):
            return
        self.bridge.submit(schedule.tick(), lambda _results: self._slow_tick(), lambda _error: None)

    # -- running backups -------------------------------------------------

    def _refresh_activity(self) -> None:
        activities = self.controller.activities()
        current = {a.udid for a in activities}
        for udid in [u for u in self._activity_rows if u not in current]:
            row = self._activity_rows.pop(udid)
            self.activity_layout.removeWidget(row)
            row.deleteLater()
        for activity in activities:
            row = self._activity_rows.get(activity.udid)
            if row is None:
                row = ActivityRow(activity.udid, self.controller.cancel, self.controller.dismiss)
                self._activity_rows[activity.udid] = row
                self.activity_layout.addWidget(row)
            row.refresh(activity)
        self.activity_frame.setVisible(bool(activities))

    def start_backup(self, udid: str, mode: str, route: str, discard_incomplete: bool = False) -> None:
        config = settings.load()
        request = BackupRequest(
            udid=udid, root=config.active_backup_dir, mode=mode, route=route,
            discard_incomplete=discard_incomplete, stall_timeout=config.stall_timeout_minutes * 60,
        )
        self._start(request)

    def run_schedule_now(self, plan: schedule.Schedule) -> None:
        request = schedule.request_for(plan)
        if self._start(request):
            self._scheduled_runs[plan.target_udid] = plan
            schedule.add_log(f"{plan.label}: backup started from the Schedule page", ok=True)

    def _start(self, request: BackupRequest) -> bool:
        verdict = self.controller.start(request, self.name_for(request.udid))
        if verdict == "duplicate":
            QMessageBox.information(self, "Backup Running", "A backup of this device is already running or queued.")
            return False
        self.monitor.pause_wifi = True
        self.monitor.busy_udids = self.controller.active_udids()
        return True

    def _backup_finished(self, activity: ctl.Activity) -> None:
        outcome = activity.outcome
        plan = self._scheduled_runs.pop(activity.udid, None)
        if plan is not None and outcome is not None and not outcome.cancelled:
            schedule.record_outcome(plan, outcome)
            self.reload_schedules()
        self.backups_page.forget_sizes(backups.backup_path(activity.udid, activity.request.root))
        self.reload_backups()
        self.monitor.pause_wifi = self.controller.any_active()
        self.monitor.busy_udids = self.controller.active_udids()
        self.monitor.refresh()

        if activity.state == ctl.COMPLETED:
            self.after(10_000, lambda udid=activity.udid: self._dismiss_if_done(udid))
        elif activity.state == ctl.FAILED and outcome is not None and not self._closing:
            self._show_failure(activity)

    def _dismiss_if_done(self, udid: str) -> None:
        activity = self.controller.activity(udid)
        if activity is not None and activity.state == ctl.COMPLETED:
            self.controller.dismiss(udid)

    def _show_failure(self, activity: ctl.Activity) -> None:
        outcome = activity.outcome
        assert outcome is not None
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(outcome.title)
        box.setText(f"<b>{activity.name}: {outcome.title}</b>")
        box.setInformativeText(outcome.message)
        if outcome.details:
            box.setDetailedText(outcome.details)
        request = activity.request
        recover = None
        if outcome.recovery == backup_job.RECOVER_DELETE_INCOMPLETE:
            recover = box.addButton("Move Incomplete Backup to Trash && Run Full Backup", QMessageBox.AcceptRole)
        elif outcome.recovery == backup_job.RECOVER_RUN_FULL:
            recover = box.addButton("Run Full Backup", QMessageBox.AcceptRole)
        elif outcome.recovery == backup_job.RECOVER_OPEN_SETTINGS:
            recover = box.addButton("Open Settings", QMessageBox.AcceptRole)
        elif outcome.recovery == backup_job.RECOVER_RETRY:
            recover = box.addButton("Try Again", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Close)
        box.exec()
        if recover is None or box.clickedButton() is not recover:
            return
        self.controller.dismiss(activity.udid)
        if outcome.recovery == backup_job.RECOVER_DELETE_INCOMPLETE:
            self.start_backup(request.udid, backup_job.MODE_FULL, request.route, discard_incomplete=True)
        elif outcome.recovery == backup_job.RECOVER_RUN_FULL:
            self.start_backup(request.udid, backup_job.MODE_FULL, request.route)
        elif outcome.recovery == backup_job.RECOVER_OPEN_SETTINGS:
            self.nav.setCurrentRow(PAGE_SETTINGS)
        else:
            self.start_backup(request.udid, request.mode, request.route)

    def show_schedule_for(self, udid: str) -> None:
        self.nav.setCurrentRow(PAGE_SCHEDULE)
        self.schedule_page.select(udid)

    # -- closing ---------------------------------------------------------

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.controller.any_active():
            answer = QMessageBox.question(
                self, "Backup Running",
                "A backup is still running. Closing Phosphor cancels it.\n\nClose anyway?",
            )
            if answer != QMessageBox.Yes:
                event.ignore()
                return
        self._closing = True
        self.monitor.stop()
        self._slow_timer.stop()
        self._fallback_timer.stop()
        self.controller.shutdown()
        self.bridge.shutdown()
        event.accept()
