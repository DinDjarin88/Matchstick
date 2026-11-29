"""Schedule: automatic backups per device, the background timer, and the run history."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QListWidget, QListWidgetItem, QMessageBox, QVBoxLayout,
    QWidget,
)

from phosphor_linux import known_devices, schedule, systemd
from phosphor_linux.gui import widgets as w
from phosphor_linux.models import model_name

if TYPE_CHECKING:
    from phosphor_linux.gui.main_window import MainWindow

PASSCODE_NOTE = (
    "iOS asks for the device passcode before each backup to a computer starts (since iOS 16.1), so "
    "pick a time when the device is usually at hand. If the device is away at that time, the backup "
    "starts the next time it appears."
)


class SchedulePage(QWidget):
    def __init__(self, window: "MainWindow") -> None:
        super().__init__()
        self.window_ = window
        self._loading = False
        self._timer_status: Optional[systemd.TimerStatus] = None
        self._names: dict[str, str] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 20)
        root.setSpacing(12)
        root.addWidget(w.label("Schedule", role="title"))

        frame, layout = w.card()
        picker = QHBoxLayout()
        picker.addWidget(w.label("Device"))
        self.device_combo = QComboBox()
        self.device_combo.setMinimumWidth(320)
        self.device_combo.currentIndexChanged.connect(lambda _index: self._load_selected())
        picker.addWidget(self.device_combo)
        picker.addStretch(1)
        layout.addLayout(picker)
        self.no_devices = w.label(
            "No trusted device yet. Connect one with a cable on the Devices page first.", role="muted", wrap=True)
        layout.addWidget(self.no_devices)

        self.form_box = QWidget()
        form_layout = QVBoxLayout(self.form_box)
        form_layout.setContentsMargins(0, 6, 0, 0)
        form_layout.setSpacing(10)
        self.enabled = QCheckBox("Back up this device automatically")
        self.enabled.clicked.connect(lambda _checked: self._save())
        form_layout.addWidget(self.enabled)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignLeft)
        form.setHorizontalSpacing(18)
        self.frequency = QComboBox()
        self.frequency.setFixedWidth(190)
        for key, text in schedule.FREQUENCY_LABELS.items():
            self.frequency.addItem(text, key)
        self.frequency.activated.connect(lambda _index: self._frequency_changed())
        form.addRow("How often", self.frequency)

        time_row = QHBoxLayout()
        time_row.setSpacing(6)
        self.hour = QComboBox()
        self.hour.setFixedWidth(72)
        for hour in range(24):
            self.hour.addItem(f"{hour:02d}", hour)
        self.hour.activated.connect(lambda _index: self._save())
        self.minute = QComboBox()
        self.minute.setFixedWidth(72)
        for minute in range(0, 60, 5):
            self.minute.addItem(f"{minute:02d}", minute)
        self.minute.activated.connect(lambda _index: self._save())
        self.time_colon = w.label(":")
        time_row.addWidget(self.hour)
        time_row.addWidget(self.time_colon)
        time_row.addWidget(self.minute)
        self.time_hint = w.label(role="small")
        time_row.addWidget(self.time_hint)
        time_row.addStretch(1)
        self.time_label = w.label("Preferred time")
        form.addRow(self.time_label, time_row)
        form_layout.addLayout(form)

        self.wifi_only = QCheckBox("Only over Wi-Fi (do not use the cable even when it is plugged in)")
        self.wifi_only.clicked.connect(lambda _checked: self._save())
        form_layout.addWidget(self.wifi_only)
        self.incremental = QCheckBox("Incremental when possible (faster)")
        self.incremental.clicked.connect(lambda _checked: self._save())
        form_layout.addWidget(self.incremental)
        form_layout.addWidget(w.label(
            "The first scheduled run makes a full backup if this device has none yet. " + PASSCODE_NOTE,
            role="small", wrap=True))

        form_layout.addWidget(w.separator())
        facts = QFormLayout()
        facts.setHorizontalSpacing(18)
        self.last_run = w.label(role="muted")
        self.next_run = w.label(role="muted")
        self.last_result = w.label(role="muted", wrap=True)
        facts.addRow("Last run", self.last_run)
        facts.addRow("Next run", self.next_run)
        facts.addRow("Last result", self.last_result)
        form_layout.addLayout(facts)

        buttons = QHBoxLayout()
        self.run_button = w.button("Run Now", primary=True)
        self.run_button.clicked.connect(self._run_now)
        buttons.addWidget(self.run_button)
        self.remove_button = w.button("Remove Schedule", danger=True)
        self.remove_button.clicked.connect(self._remove)
        buttons.addWidget(self.remove_button)
        buttons.addStretch(1)
        form_layout.addLayout(buttons)
        layout.addWidget(self.form_box)
        root.addWidget(frame)

        timer_frame, timer_layout = w.card()
        timer_layout.addWidget(w.label("Running in the background", role="heading"))
        self.timer_line = w.label(wrap=True)
        timer_layout.addWidget(self.timer_line)
        linger_row = QHBoxLayout()
        self.linger_line = w.label(role="small", wrap=True, selectable=True)
        linger_row.addWidget(self.linger_line, 1)
        self.copy_linger = w.button("Copy Command", flat=True)
        self.copy_linger.clicked.connect(lambda: QGuiApplication.clipboard().setText(systemd.linger_command()))
        linger_row.addWidget(self.copy_linger)
        timer_layout.addLayout(linger_row)
        root.addWidget(timer_frame)

        log_header = QHBoxLayout()
        log_header.addWidget(w.label("Recent scheduled runs", role="heading"))
        log_header.addStretch(1)
        clear = w.button("Clear", flat=True)
        clear.clicked.connect(self._clear_log)
        log_header.addWidget(clear)
        root.addLayout(log_header)
        self.log = QListWidget()
        self.log.setObjectName("log")
        self.log.setSelectionMode(QListWidget.NoSelection)
        root.addWidget(self.log, 1)

    # -- which device ----------------------------------------------------

    def _candidates(self) -> dict[str, str]:
        """Every device a schedule could be for: scheduled, visible now, seen before, or backed up."""
        window = self.window_
        names: dict[str, str] = {}
        for udid, plan in window.schedules.items():
            names[udid] = plan.label
        for d in window.monitor.devices:
            if d.paired:
                names[d.udid] = f"{d.display_name} ({d.model})"
        for udid, known in known_devices.load().items():
            names.setdefault(udid, f"{known.name or 'Device …' + udid[-8:]} ({model_name(known.product_type) or 'iOS device'})")
        for info in window.backups:
            if info.udid:
                names.setdefault(info.udid, f"{info.device_name} ({info.model})")
        return names

    def selected_udid(self) -> Optional[str]:
        return self.device_combo.currentData()

    def select(self, udid: str) -> None:
        self.refresh()
        index = self.device_combo.findData(udid)
        if index >= 0:
            self.device_combo.setCurrentIndex(index)

    def refresh(self) -> None:
        names = self._candidates()
        if names != self._names:
            current = self.selected_udid()
            self._names = names
            self.device_combo.blockSignals(True)
            self.device_combo.clear()
            for udid, text in names.items():
                plan = self.window_.schedules.get(udid)
                mark = "  ✓ scheduled" if plan is not None and plan.enabled else ""
                self.device_combo.addItem(f"{text}{mark}", udid)
            index = self.device_combo.findData(current) if current else -1
            self.device_combo.setCurrentIndex(index if index >= 0 else 0)
            self.device_combo.blockSignals(False)
        self.no_devices.setVisible(not names)
        self.form_box.setVisible(bool(names))
        self.device_combo.setEnabled(bool(names))
        self._load_selected()
        self._show_timer()
        self._show_log()

    # -- the form --------------------------------------------------------

    def _load_selected(self) -> None:
        udid = self.selected_udid()
        if not udid:
            return
        editing = any(box.view().isVisible() for box in (self.frequency, self.hour, self.minute))
        plan = self.window_.schedules.get(udid) or schedule.Schedule(target_udid=udid)
        exists = udid in self.window_.schedules
        self._loading = True
        try:
            if not editing:
                self.enabled.setChecked(plan.enabled)
                self.frequency.setCurrentIndex(max(0, self.frequency.findData(plan.frequency)))
                self.hour.setCurrentIndex(plan.preferred_hour)
                if self.minute.findData(plan.preferred_minute) < 0:  # set from the command line
                    self.minute.addItem(f"{plan.preferred_minute:02d}", plan.preferred_minute)
                self.minute.setCurrentIndex(self.minute.findData(plan.preferred_minute))
                self.wifi_only.setChecked(plan.wifi_only)
                self.incremental.setChecked(plan.incremental_only)
                self._frequency_changed(save=False)
        finally:
            self._loading = False
        self.last_run.setText(w.relative_time(plan.last_run_date) if plan.last_run_date else "never")
        self.next_run.setText(w.clock_time(plan.next_run_date) if plan.enabled else "–")
        self.last_result.setText(plan.last_result or "–")
        running = self.window_.controller.is_active(udid)
        self.run_button.setEnabled(not running)
        self.run_button.setText("Running…" if running else "Run Now")
        self.remove_button.setVisible(exists)

    def _frequency_changed(self, save: bool = True) -> None:
        hourly = self.frequency.currentData() == schedule.HOURLY
        self.time_label.setText("Minute past the hour" if hourly else "Preferred time")
        self.hour.setVisible(not hourly)
        self.time_colon.setVisible(not hourly)
        self.time_hint.setText("" if hourly else "24-hour clock")
        if save:
            self._save()

    def _form_values(self) -> dict:
        return {
            "enabled": self.enabled.isChecked(),
            "frequency": self.frequency.currentData(),
            "wifi_only": self.wifi_only.isChecked(),
            "preferred_hour": int(self.hour.currentData()),
            "preferred_minute": int(self.minute.currentData()),
            "incremental_only": self.incremental.isChecked(),
        }

    def _name_for(self, udid: str) -> str:
        found = self.window_.monitor.find(udid)
        if found is not None and found.name:
            return found.name
        known = known_devices.get(udid)
        if known is not None and known.name:
            return known.name
        info = self.window_.backup_for(udid)
        return info.device_name if info is not None else ""

    def _save(self) -> None:
        udid = self.selected_udid()
        if self._loading or not udid:
            return
        values = self._form_values()
        existing = self.window_.schedules.get(udid)
        if existing is None and not values["enabled"]:
            return  # nothing to store until the schedule is switched on
        if existing is not None and all(getattr(existing, key) == value for key, value in values.items()):
            return
        schedule.configure(udid, self._name_for(udid), **values)
        self._names = {}  # the "scheduled" mark in the picker may have changed
        self.window_.reload_schedules()
        self.sync_timer()

    def _remove(self) -> None:
        udid = self.selected_udid()
        if not udid:
            return
        if QMessageBox.question(self, "Remove Schedule", "Remove this device's schedule?") != QMessageBox.Yes:
            return
        schedule.remove(udid)
        self._names = {}
        self.window_.reload_schedules()
        self.sync_timer()

    def _run_now(self) -> None:
        udid = self.selected_udid()
        if not udid:
            return
        plan = self.window_.schedules.get(udid)
        if plan is None:
            plan = schedule.configure(udid, self._name_for(udid), **{**self._form_values(), "enabled": False})
            self.window_.reload_schedules()
        self.window_.run_schedule_now(plan)

    # -- timer and log ---------------------------------------------------

    def sync_timer(self) -> None:
        """Bring the background timer in line with the schedules (off the UI thread)."""
        self.window_.bridge.call(lambda: systemd.sync(schedule.any_enabled()), self._timer_checked)

    def check_timer(self) -> None:
        self.window_.bridge.call(systemd.status, self._timer_checked)

    def _timer_checked(self, status: systemd.TimerStatus) -> None:
        self._timer_status = status
        self.window_.timer_running = status.running
        self._show_timer()

    def _show_timer(self) -> None:
        status = self._timer_status
        wanted = any(plan.enabled for plan in self.window_.schedules.values())
        show_linger = False
        if status is None:
            text, role = "Checking…", "muted"
        elif not status.available:
            text = status.detail or "No systemd user session was found."
            text += " Keep this window open for scheduled backups to run."
            role = "warn" if wanted else "muted"
        elif not wanted:
            text, role = "No schedule is switched on, so nothing runs in the background.", "muted"
        elif status.running:
            text = (f"On. A background timer checks every {schedule.TICK_MINUTES} minutes and runs due backups, "
                    "even when this window is closed.")
            role = "ok"
            show_linger = status.linger is False
        else:
            text = "The background timer is not running, so schedules only run while this window is open."
            if status.detail:
                text += f" ({status.detail})"
            role = "warn"
        self.timer_line.setText(text)
        w.set_prop(self.timer_line, "role", role)
        self.linger_line.setText(
            "It stops when you log out. To keep backups running while logged out, run this once in a terminal:  "
            + systemd.linger_command()
        )
        self.linger_line.setVisible(show_linger)
        self.copy_linger.setVisible(show_linger)

    def _show_log(self) -> None:
        entries = schedule.read_log()
        self.log.clear()
        if not entries:
            item = QListWidgetItem("Nothing has run yet.")
            item.setForeground(self.palette().placeholderText())
            self.log.addItem(item)
            return
        for entry in entries:
            when = schedule.parse_date(entry.date)
            mark = "✓" if entry.ok else "!"
            item = QListWidgetItem(f"{mark}  {w.clock_time(when)}   {entry.message}")
            if when is not None:
                item.setToolTip(when.strftime("%Y-%m-%d %H:%M:%S"))
            self.log.addItem(item)

    def _clear_log(self) -> None:
        schedule.clear_log()
        self._show_log()
