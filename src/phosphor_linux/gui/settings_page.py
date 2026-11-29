"""Settings: where backups go, notifications, and the readiness check."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QListWidget, QListWidgetItem, QMessageBox, QVBoxLayout, QWidget,
)

from phosphor_linux import __version__, backups, device, doctor, paths, settings
from phosphor_linux.gui import widgets as w

if TYPE_CHECKING:
    from phosphor_linux.gui.main_window import MainWindow


class SettingsPage(QWidget):
    def __init__(self, window: "MainWindow") -> None:
        super().__init__()
        self.window_ = window
        self._loading = False

        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 20)
        root.setSpacing(12)
        root.addWidget(w.label("Settings", role="title"))

        frame, layout = w.card()
        layout.addWidget(w.label("Backup folder", role="heading"))
        self.folder = w.label(selectable=True, wrap=True)
        layout.addWidget(self.folder)
        self.folder_note = w.label(role="small", wrap=True)
        layout.addWidget(self.folder_note)
        self.folder_warning = w.label(role="warn", wrap=True)
        layout.addWidget(self.folder_warning)
        row = QHBoxLayout()
        choose = w.button("Choose Folder…")
        choose.clicked.connect(self._choose)
        row.addWidget(choose)
        self.reset = w.button("Use Default")
        self.reset.clicked.connect(lambda: self._set_folder(None))
        row.addWidget(self.reset)
        row.addStretch(1)
        layout.addLayout(row)
        root.addWidget(frame)

        frame, layout = w.card()
        layout.addWidget(w.label("Behaviour", role="heading"))
        self.notifications = QCheckBox("Show a notification when a scheduled backup starts, finishes or fails")
        self.notifications.clicked.connect(lambda _checked: self._save())
        layout.addWidget(self.notifications)
        stall = QHBoxLayout()
        stall.addWidget(w.label("Stop a backup when the device has sent nothing for"))
        self.stall = QComboBox()
        self.stall.setFixedWidth(130)
        for minutes in (15, 30, 45, 60, 120, 240):
            self.stall.addItem(f"{minutes} minutes" if minutes < 120 else f"{minutes // 60} hours", minutes)
        self.stall.addItem("never stop it", 0)
        self.stall.activated.connect(lambda _index: self._save())
        stall.addWidget(self.stall)
        stall.addStretch(1)
        layout.addLayout(stall)
        layout.addWidget(w.label(
            "This frees a device that is waiting for a passcode nobody entered, or that left the network.",
            role="small", wrap=True))
        root.addWidget(frame)

        header = QHBoxLayout()
        header.addWidget(w.label("Readiness", role="heading"))
        header.addStretch(1)
        self.check_button = w.button("Check Again")
        self.check_button.clicked.connect(self.run_checks)
        header.addWidget(self.check_button)
        root.addLayout(header)
        self.checks = QListWidget()
        self.checks.setObjectName("checks")
        self.checks.setSelectionMode(QListWidget.NoSelection)
        self.checks.setWordWrap(True)
        root.addWidget(self.checks, 1)

        backend = device.backend_version() or "not installed"
        root.addWidget(w.label(
            f"Phosphor for Linux {__version__} · pymobiledevice3 {backend} · settings in {paths.config_dir()}\n"
            "A Linux port of Phosphor by Moamen Basel and contributors (MIT licence).",
            role="small", wrap=True, selectable=True))
        self._checked_once = False

    def refresh(self) -> None:
        config = settings.load()
        root = config.active_backup_dir
        self._loading = True
        try:
            self.folder.setText(str(root))
            free = backups.free_space(root)
            volume = backups.unmounted_volume_name(root) if not root.exists() else None
            note = "Default location" if not config.backup_dir else "Custom location"
            if volume:
                note += f' · the drive "{volume}" is not mounted right now'
            elif free is not None:
                note += f" · {backups.format_size(free)} free"
            self.folder_note.setText(note)
            warning = backups.backup_directory_warning(root)
            self.folder_warning.setText(warning or "")
            self.folder_warning.setVisible(bool(warning))
            self.reset.setEnabled(bool(config.backup_dir))
            self.notifications.setChecked(config.notifications)
            if not self.stall.view().isVisible():
                if self.stall.findData(config.stall_timeout_minutes) < 0:
                    self.stall.addItem(f"{config.stall_timeout_minutes} minutes", config.stall_timeout_minutes)
                self.stall.setCurrentIndex(self.stall.findData(config.stall_timeout_minutes))
        finally:
            self._loading = False
        if not self._checked_once:
            self._checked_once = True
            self.run_checks()

    def _save(self) -> None:
        if self._loading:
            return
        config = settings.load()
        config.notifications = self.notifications.isChecked()
        config.stall_timeout_minutes = int(self.stall.currentData())
        settings.save(config)

    def _choose(self) -> None:
        current = settings.load().active_backup_dir
        start = current if current.exists() else Path.home()
        chosen = QFileDialog.getExistingDirectory(self, "Choose the backup folder", str(start))
        if chosen:
            self._set_folder(chosen)

    def _set_folder(self, folder: str | None) -> None:
        if self.window_.controller.any_active():
            QMessageBox.information(self, "Backup Running", "Wait for the running backup to finish before changing the folder.")
            return
        if folder is not None:
            ok, reason = backups.validate_backup_directory(Path(folder))
            if not ok:
                QMessageBox.warning(self, "Backup Folder", reason or "That folder cannot be used.")
                return
        config = settings.load()
        config.backup_dir = str(Path(folder).resolve()) if folder else None
        settings.save(config)
        self.window_.backups_page.forget_sizes()
        self.window_.reload_backups()
        self.refresh()

    def run_checks(self) -> None:
        self.check_button.setEnabled(False)
        self.checks.clear()
        self.checks.addItem("Checking…")

        def show(results: list[doctor.Check]) -> None:
            self.check_button.setEnabled(True)
            self.checks.clear()
            marks = {doctor.OK: "✓", doctor.WARN: "!", doctor.FAIL: "✗"}
            for check in results:
                text = f"{marks[check.status]}  {check.name}: {check.detail}"
                if check.fix and check.status != doctor.OK:
                    text += f"\n     Fix: {check.fix}"
                self.checks.addItem(QListWidgetItem(text))

        def failed(error: BaseException) -> None:
            self.check_button.setEnabled(True)
            self.checks.clear()
            self.checks.addItem(f"The check could not run: {error}")

        self.window_.bridge.submit(self.window_.readiness_checks(), show, failed)
