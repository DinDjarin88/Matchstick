"""Devices: what is connected, by cable or over Wi-Fi, and the things you do to a device."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QInputDialog, QLineEdit,
    QMenu, QMessageBox, QProgressBar, QScrollArea, QToolButton, QVBoxLayout, QWidget,
)

from phosphor_linux import backup_job, backups, device, schedule
from phosphor_linux.gui import widgets as w
from phosphor_linux.gui.controller import Activity
from phosphor_linux.gui.events import Callbacks
from phosphor_linux.models import Device

if TYPE_CHECKING:
    from phosphor_linux.gui.main_window import MainWindow

TRUST_HINT = (
    "This computer is not trusted by the device yet. Unlock the device and tap Trust when it asks. "
    "If no prompt appears, press the button."
)


class DeviceCard(QFrame):
    def __init__(self, udid: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.backup_requested = Callbacks()  # udid, mode, route
        self.pair_requested = Callbacks()  # udid
        self.wifi_toggled = Callbacks()  # udid, enabled
        self.encryption_requested = Callbacks()  # udid
        self.schedule_requested = Callbacks()  # udid
        self.cancel_requested = Callbacks()  # udid
        self.udid = udid
        self.setObjectName("card")
        self._device: Optional[Device] = None
        self._pending = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(6)

        top = QHBoxLayout()
        self.name = w.label(role="heading")
        top.addWidget(self.name)
        top.addStretch(1)
        self.badges = QHBoxLayout()
        self.badges.setSpacing(6)
        top.addLayout(self.badges)
        outer.addLayout(top)

        self.subtitle = w.label(role="muted", selectable=True)
        outer.addWidget(self.subtitle)
        self.backup_line = w.label()
        outer.addWidget(self.backup_line)
        self.schedule_line = w.label(role="muted")
        outer.addWidget(self.schedule_line)
        self.note = w.label(role="warn", wrap=True)
        outer.addWidget(self.note)

        progress_row = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress_text = w.label(role="small")
        self.cancel = w.button("Cancel", flat=True)
        self.cancel.clicked.connect(lambda: self.cancel_requested.emit(self.udid))
        progress_row.addWidget(self.progress, 1)
        progress_row.addWidget(self.progress_text)
        progress_row.addWidget(self.cancel)
        self.progress_box = QWidget()
        self.progress_box.setLayout(progress_row)
        progress_row.setContentsMargins(0, 4, 0, 0)
        outer.addWidget(self.progress_box)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 8, 0, 0)
        actions.setSpacing(8)
        self.backup_button = QToolButton()
        self.backup_button.setText("Back Up Now")
        self.backup_button.setProperty("primary", True)
        self.backup_button.setPopupMode(QToolButton.MenuButtonPopup)
        self.backup_button.setCursor(Qt.PointingHandCursor)
        self.backup_menu = QMenu(self.backup_button)
        self.backup_button.setMenu(self.backup_menu)
        self.backup_button.clicked.connect(self._default_backup)
        actions.addWidget(self.backup_button)

        self.trust_button = w.button("Trust This Computer", primary=True)
        self.trust_button.clicked.connect(lambda: self.pair_requested.emit(self.udid))
        actions.addWidget(self.trust_button)

        self.wifi_check = QCheckBox("Back up over Wi-Fi")
        self.wifi_check.clicked.connect(lambda checked: self.wifi_toggled.emit(self.udid, bool(checked)))
        actions.addWidget(self.wifi_check)
        actions.addStretch(1)
        self.encryption_button = w.button("Encryption…")
        self.encryption_button.clicked.connect(lambda: self.encryption_requested.emit(self.udid))
        actions.addWidget(self.encryption_button)
        self.schedule_button = w.button("Schedule…")
        self.schedule_button.clicked.connect(lambda: self.schedule_requested.emit(self.udid))
        actions.addWidget(self.schedule_button)
        outer.addLayout(actions)

    # -- state -----------------------------------------------------------

    def set_pending(self, text: str) -> None:
        """Show that something is in flight for this device (trusting, switching Wi-Fi…)."""
        self._pending = text
        if self._device is not None:
            self._apply_note(self._device)
            self._apply_enabled(self._device, active=False)

    def _default_route(self, d: Device) -> str:
        return device.ROUTE_USB if d.on_usb else device.ROUTE_WIFI

    def _default_backup(self) -> None:
        if self._device is not None:
            self.backup_requested.emit(self.udid, backup_job.MODE_AUTO, self._default_route(self._device))

    def _rebuild_menu(self, d: Device, has_backup: bool) -> None:
        self.backup_menu.clear()

        def add(text: str, mode: str, route: str) -> None:
            action = self.backup_menu.addAction(text)
            action.triggered.connect(lambda _checked=False, m=mode, r=route: self.backup_requested.emit(self.udid, m, r))

        first = "First Backup (Full)" if not has_backup else "Incremental Backup"
        if d.on_usb:
            add(f"{first} over USB (Fastest)", backup_job.MODE_AUTO, device.ROUTE_USB)
        if d.on_wifi:
            add(f"{first} over Wi-Fi", backup_job.MODE_AUTO, device.ROUTE_WIFI)
        if has_backup:
            self.backup_menu.addSeparator()
            if d.on_usb:
                add("Full Backup over USB", backup_job.MODE_FULL, device.ROUTE_USB)
            if d.on_wifi:
                add("Full Backup over Wi-Fi (Slower)", backup_job.MODE_FULL, device.ROUTE_WIFI)

    def _apply_note(self, d: Device) -> None:
        if self._pending:
            text, role = self._pending, "muted"
        elif not d.paired:
            text, role = d.error or TRUST_HINT, "warn"
        elif d.error:
            text, role = d.error, "warn"
        else:
            text, role = "", "muted"
        self.note.setText(text)
        w.set_prop(self.note, "role", role)
        self.note.setVisible(bool(text))

    def _apply_enabled(self, d: Device, active: bool) -> None:
        idle = not self._pending and not active
        self.backup_button.setEnabled(idle and d.paired)
        self.trust_button.setEnabled(idle)
        self.encryption_button.setEnabled(idle and d.paired)
        can_switch = d.wifi_enabled is True or d.on_usb
        self.wifi_check.setEnabled(idle and d.paired and can_switch)
        self.wifi_check.setToolTip(
            "" if can_switch else "Connect the device with a cable to switch this on. After that the cable is not needed."
        )

    def refresh(
        self, d: Device, last_backup: Optional[backups.BackupInfo], activity: Optional[Activity],
        plan: Optional[schedule.Schedule],
    ) -> None:
        self._device = d
        self.name.setText(d.display_name)
        ident = f"ID …{d.short_udid}"
        self.subtitle.setText(" · ".join(filter(None, [d.model, f"iOS {d.ios_version}" if d.ios_version else "", ident])))
        self.subtitle.setToolTip(d.udid)

        w.clear_layout(self.badges)
        if d.on_usb:
            self.badges.addWidget(w.badge("USB", "plain"))
        if d.on_wifi:
            self.badges.addWidget(w.badge("Wi-Fi", "accent"))
        if not d.paired:
            self.badges.addWidget(w.badge("Not trusted", "warn"))
        elif d.will_encrypt:
            self.badges.addWidget(w.badge("Encrypted", "ok"))

        if last_backup is not None:
            when = w.relative_time(last_backup.last_backup_date)
            self.backup_line.setText(f"Last backup: {when}")
            self.backup_line.setToolTip(str(last_backup.path))
        else:
            self.backup_line.setText("No backup on this computer yet")
            self.backup_line.setToolTip("")
        self.backup_line.setVisible(d.paired)

        if plan is not None and plan.enabled:
            self.schedule_line.setText(f"Scheduled: {plan.describe()} · next {w.clock_time(plan.next_run_date)}")
        elif plan is not None:
            self.schedule_line.setText("Schedule is switched off")
        else:
            self.schedule_line.setText("No schedule")
        self.schedule_line.setVisible(d.paired)

        active = activity is not None and activity.active
        self.progress_box.setVisible(active)
        if activity is not None and active:
            self.progress.setRange(0, 0 if activity.percent <= 0 and activity.state == "running" else 1000)
            self.progress.setValue(int(activity.percent * 10))
            percent = f" {activity.percent:.0f}%" if activity.percent > 0 else ""
            self.progress_text.setText(f"{activity.text}{percent}")

        # A device paired without a cable has no Wi-Fi switch: the network is its only way in.
        cable_free = d.via == device.VIA_REMOTEPAIRING and not d.on_usb
        self.backup_button.setVisible(d.paired)
        self.wifi_check.setVisible(d.paired and not cable_free)
        self.encryption_button.setVisible(d.paired)
        self.schedule_button.setVisible(d.paired)
        self.trust_button.setVisible(not d.paired)
        self.wifi_check.blockSignals(True)
        self.wifi_check.setChecked(bool(d.wifi_enabled))
        self.wifi_check.blockSignals(False)

        self._rebuild_menu(d, last_backup is not None)
        self._apply_note(d)
        self._apply_enabled(d, active)


class EncryptionDialog(QDialog):
    """Turn backup encryption on or off, or change its password."""

    def __init__(self, name: str, enabled: Optional[bool], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Backup Encryption")
        self.setMinimumWidth(440)
        self.old = self.new = ""
        self._enabled = bool(enabled)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        state = "on" if enabled else "off"
        layout.addWidget(w.label(f"Backup encryption for {name} is {state}.", role="heading"))
        layout.addWidget(w.label(
            "Encrypted backups also keep saved passwords, Health data and Wi-Fi settings, and cannot be "
            "read without the password. There is no way to recover a forgotten password.",
            role="muted", wrap=True,
        ))

        form = QFormLayout()
        self.old_edit = QLineEdit()
        self.old_edit.setEchoMode(QLineEdit.Password)
        self.new_edit = QLineEdit()
        self.new_edit.setEchoMode(QLineEdit.Password)
        self.repeat_edit = QLineEdit()
        self.repeat_edit.setEchoMode(QLineEdit.Password)
        if self._enabled:
            form.addRow("Current password", self.old_edit)
            form.addRow("New password", self.new_edit)
            form.addRow("Repeat new password", self.repeat_edit)
        else:
            form.addRow("Password", self.new_edit)
            form.addRow("Repeat password", self.repeat_edit)
        layout.addLayout(form)
        if self._enabled:
            layout.addWidget(w.label("Leave the new password empty to turn encryption off.", role="small"))
        layout.addWidget(w.label("The device may ask for its passcode to confirm.", role="small"))
        self.error = w.label(role="bad", wrap=True)
        self.error.hide()
        layout.addWidget(self.error)

        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.apply = w.button("Apply" if self._enabled else "Turn On Encryption", primary=True)
        buttons.addButton(self.apply, QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _accept(self) -> None:
        new, repeat, old = self.new_edit.text(), self.repeat_edit.text(), self.old_edit.text()
        problem = ""
        if self._enabled and not old:
            problem = "Enter the current password."
        elif new != repeat:
            problem = "The two passwords do not match."
        elif not self._enabled and not new:
            problem = "Enter a password."
        if problem:
            self.error.setText(problem)
            self.error.show()
            return
        self.old, self.new = old, new
        self.accept()


class WirelessPairDialog(QDialog):
    """Pair with a device over Wi-Fi: the device starts it, the person types the code shown here."""

    def __init__(self, window: "MainWindow", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Pair Without a Cable")
        self.setMinimumWidth(520)
        self.paired: Optional[Device] = None
        self._code = {"value": ""}
        self._closed = False

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(w.label("Pair without a cable", role="heading"))
        layout.addWidget(w.label(
            "Experimental, and only for iOS or iPadOS 27 and later. It has not been tried on a real device yet.",
            role="warn", wrap=True))
        for number, text in enumerate((
            "On the device, turn on Developer Mode: Settings > Privacy & Security > Developer Mode (it restarts).",
            "Put the device on the same Wi-Fi network as this computer.",
            "Open Settings > Developer > Paired Macs. This computer appears under Other Devices.",
            "Tap it, choose Pair, and type the code shown below.",
        ), start=1):
            layout.addWidget(w.label(f"{number}.  {text}", wrap=True))
        self.code = w.label("Waiting for the device…", role="title")
        self.code.setAlignment(Qt.AlignCenter)
        self.code.setMinimumHeight(64)
        layout.addWidget(self.code)
        self.status = w.label(role="small", wrap=True)
        layout.addWidget(self.status)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._poll = QTimer(self)
        self._poll.setInterval(200)
        self._poll.timeout.connect(self._show_code)
        self._poll.start()
        # The code arrives on the worker thread; it is only stored there and shown by the timer.
        self._future = window.bridge.submit(
            window.backend.pair_wireless(lambda code: self._code.update(value=code)), self._done, self._failed,
        )

    def _show_code(self) -> None:
        code = self._code["value"]
        if code:
            self.code.setText(" ".join(code))
            self.status.setText("Type this code on the device.")

    def _done(self, paired: Device) -> None:
        if not self._closed:
            self.paired = paired
            self.accept()

    def _failed(self, error: BaseException) -> None:
        if self._closed:
            return
        self._poll.stop()
        self.code.setText("Not paired")
        self.status.setText(device.describe_exception(error)[0])
        w.set_prop(self.status, "role", "bad")

    def done(self, result: int) -> None:
        self._closed = True
        self._poll.stop()
        self._future.cancel()  # stops advertising if the dialog is closed first
        super().done(result)


class DevicesPage(QWidget):
    def __init__(self, window: "MainWindow") -> None:
        super().__init__()
        self.window_ = window
        self.cards: dict[str, DeviceCard] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 0)
        root.setSpacing(12)
        header = QHBoxLayout()
        header.addWidget(w.label("Devices", role="title"))
        header.addStretch(1)
        self.add_button = QToolButton()
        self.add_button.setText("Add Device")
        self.add_button.setPopupMode(QToolButton.InstantPopup)
        self.add_button.setCursor(Qt.PointingHandCursor)
        add_menu = QMenu(self.add_button)
        add_menu.addAction("Import Trust From Another Computer…").triggered.connect(lambda _c=False: self._import_trust())
        add_menu.addAction("Pair Without a Cable (iOS 27+)…").triggered.connect(lambda _c=False: self._pair_wireless())
        self.add_button.setMenu(add_menu)
        header.addWidget(self.add_button)
        self.refresh_button = w.button("Refresh")
        self.refresh_button.clicked.connect(window.monitor.refresh)
        header.addWidget(self.refresh_button)
        root.addLayout(header)

        self.banner = w.Banner()
        root.addWidget(self.banner)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        holder = QWidget()
        self.list_layout = QVBoxLayout(holder)
        self.list_layout.setContentsMargins(0, 0, 6, 24)
        self.list_layout.setSpacing(12)
        self.empty = self._build_empty()
        self.list_layout.addWidget(self.empty)
        self.list_layout.addStretch(1)
        scroll.setWidget(holder)
        root.addWidget(scroll, 1)

    def _build_empty(self) -> QFrame:
        frame, layout = w.card()
        self.empty_title = w.label("Looking for devices…", role="heading")
        layout.addWidget(self.empty_title)
        layout.addWidget(w.label(
            "A device has to trust this computer once. After that it appears here whenever it is on the "
            "same network. There are three ways to get there:", role="muted", wrap=True))
        for number, text in enumerate((
            "With a cable: connect the iPhone or iPad, unlock it, tap Trust, then tick “Back up over Wi-Fi” "
            "on its card and unplug it.",
            "From a computer that already trusts it: Add Device > Import Trust From Another Computer.",
            "No cable anywhere (iOS 27 and later, experimental): Add Device > Pair Without a Cable.",
        ), start=1):
            layout.addWidget(w.label(f"{number}.  {text}", wrap=True))
        layout.addWidget(w.label(
            "iOS asks for the device passcode before each backup to a computer starts, so keep the device "
            "at hand when a backup begins.", role="small", wrap=True))
        self.empty_hint = w.label(role="small", wrap=True)
        layout.addWidget(self.empty_hint)
        return frame

    def refresh(self) -> None:
        window = self.window_
        monitor = window.monitor
        devices = monitor.devices

        for udid in [u for u in self.cards if not any(d.udid == u for d in devices)]:
            card = self.cards.pop(udid)
            self.list_layout.removeWidget(card)
            card.deleteLater()
        for index, d in enumerate(devices):
            card = self.cards.get(d.udid)
            if card is None:
                card = DeviceCard(d.udid)
                card.backup_requested.connect(window.start_backup)
                card.cancel_requested.connect(window.controller.cancel)
                card.pair_requested.connect(self._pair)
                card.wifi_toggled.connect(self._toggle_wifi)
                card.encryption_requested.connect(self._encryption)
                card.schedule_requested.connect(window.show_schedule_for)
                self.cards[d.udid] = card
                self.list_layout.insertWidget(index, card)
            card.refresh(d, window.backup_for(d.udid), window.controller.activity(d.udid), window.schedule_for(d.udid))

        self.empty.setVisible(not devices)
        self.empty_title.setText("No devices found" if monitor.scanned_once else "Looking for devices…")
        self.empty_hint.setText(monitor.usb_error if not devices else "")
        self.empty_hint.setVisible(bool(monitor.usb_error) and not devices)
        self.banner.show_text(f"Wi-Fi discovery: {monitor.wifi_error}" if monitor.wifi_error else "")

    # -- actions ---------------------------------------------------------

    def _card(self, udid: str) -> Optional[DeviceCard]:
        return self.cards.get(udid)

    def _done(self, udid: str) -> None:
        card = self._card(udid)
        if card is not None:
            card.set_pending("")
        self.window_.monitor.refresh()

    def _failed(self, udid: str, title: str, error: BaseException) -> None:
        self._done(udid)
        message, _retry = device.describe_exception(error)
        QMessageBox.warning(self, title, message)

    def _pair(self, udid: str) -> None:
        card = self._card(udid)
        if card is not None:
            card.set_pending("Unlock the device and tap Trust…")
        self.window_.bridge.submit(
            self.window_.backend.pair(udid),
            lambda _result: self._done(udid),
            lambda error: self._failed(udid, "Could Not Pair", error),
        )

    def _toggle_wifi(self, udid: str, enabled: bool) -> None:
        card = self._card(udid)
        found = self.window_.monitor.find(udid)
        name = found.display_name if found else "the device"
        if not enabled:
            answer = QMessageBox.question(
                self, "Turn Off Wi-Fi Backups",
                f"Stop {name} appearing over Wi-Fi? Scheduled Wi-Fi backups for it will wait until this is "
                "switched on again, which needs the cable.",
            )
            if answer != QMessageBox.Yes:
                self.refresh()
                return
        if card is not None:
            card.set_pending("Switching on Wi-Fi backups…" if enabled else "Switching off Wi-Fi backups…")

        def done(_result: object) -> None:
            self._done(udid)
            if enabled:
                QMessageBox.information(
                    self, "Wi-Fi Backups Are On",
                    f"{name} can now be backed up without the cable. Unplug it and it will appear here "
                    "whenever it is on the same Wi-Fi network as this computer.",
                )

        self.window_.bridge.submit(
            self.window_.backend.set_wifi(udid, enabled), done,
            lambda error: self._failed(udid, "Could Not Change Wi-Fi Backups", error),
        )

    def _encryption(self, udid: str) -> None:
        found = self.window_.monitor.find(udid)
        if found is None:
            return
        dialog = EncryptionDialog(found.display_name, found.will_encrypt, self)
        if dialog.exec() != QDialog.Accepted:
            return
        card = self._card(udid)
        if card is not None:
            card.set_pending("Updating backup encryption. Check the device for a passcode prompt…")
        root = self.window_.backup_root()
        root.mkdir(parents=True, exist_ok=True)
        self.window_.bridge.submit(
            self.window_.backend.change_password(udid, str(root), dialog.old, dialog.new),
            lambda _result: self._done(udid),
            lambda error: self._failed(udid, "Could Not Change Encryption", error),
        )

    def _pair_wireless(self) -> None:
        dialog = WirelessPairDialog(self.window_, self)
        if dialog.exec() != QDialog.Accepted or dialog.paired is None:
            return
        paired = dialog.paired
        self.window_.monitor.refresh()
        note = f"\n\n{paired.error}" if paired.error else ""
        QMessageBox.information(
            self, "Paired",
            f"{paired.display_name} is paired with this computer and will appear here when it is on the "
            f"network.{note}",
        )

    def _import_trust(self) -> None:
        chosen, _filter = QFileDialog.getOpenFileName(
            self, "Choose the pair record from the other computer", str(Path.home()),
            "Pair records (*.plist);;All files (*)",
        )
        if not chosen:
            return
        source = Path(chosen)
        try:
            data = source.read_bytes()
        except OSError as exc:
            QMessageBox.warning(self, "Import Trust", f"Cannot read {source}: {exc.strerror or exc}")
            return
        udid = source.stem if device.looks_like_udid(source.stem) else None
        address, _ok = QInputDialog.getText(
            self, "Import Trust",
            "Device address (optional).\nLeave empty when the device is on the same network as this computer;\n"
            "give its IP address when Bonjour cannot reach it." + ("" if udid else
            "\n\nThis file is not named after its device, so an address is needed to ask the device who it is."),
        )
        address = address.strip() or None

        def done(imported: Device) -> None:
            self.window_.monitor.refresh()
            text = f"{imported.display_name} now trusts this computer."
            QMessageBox.information(self, "Trust Imported", f"{text}\n\n{imported.error}" if imported.error else text)

        self.window_.bridge.submit(
            self.window_.backend.import_trust(data, udid, address), done,
            lambda error: QMessageBox.warning(self, "Import Trust", device.describe_exception(error)[0]),
        )
