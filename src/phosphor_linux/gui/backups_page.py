"""Backups: what is stored on this computer, and managing it."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView, QMessageBox, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from phosphor_linux import backups
from phosphor_linux.gui import widgets as w

if TYPE_CHECKING:
    from phosphor_linux.gui.main_window import MainWindow

ROLE_BACKUP = Qt.UserRole + 1
ROLE_INCOMPLETE = Qt.UserRole + 2


class BackupsPage(QWidget):
    def __init__(self, window: "MainWindow") -> None:
        super().__init__()
        self.window_ = window
        self._sizes: dict[str, int] = {}
        self._sizing: set[str] = set()
        self._busy_text = ""
        self._export_cancel: Optional[threading.Event] = None

        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 20)
        root.setSpacing(12)

        header = QHBoxLayout()
        header.addWidget(w.label("Backups", role="title"))
        header.addStretch(1)
        self.import_button = w.button("Import Archive…")
        self.import_button.clicked.connect(self._import)
        header.addWidget(self.import_button)
        self.open_root_button = w.button("Open Backup Folder")
        self.open_root_button.clicked.connect(lambda: self._open(self.window_.backup_root()))
        header.addWidget(self.open_root_button)
        refresh = w.button("Refresh")
        refresh.clicked.connect(window.reload_backups)
        header.addWidget(refresh)
        root.addLayout(header)

        self.folder_line = w.label(role="muted", selectable=True)
        root.addWidget(self.folder_line)
        self.banner = w.Banner()
        root.addWidget(self.banner)

        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.setHeaderLabels(["Device", "Model", "iOS", "Last backup", "Size", "Protection", "Apps"])
        head = self.tree.header()
        head.setSectionResizeMode(0, QHeaderView.Stretch)
        for column in range(1, 7):
            head.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.tree.itemSelectionChanged.connect(self._selection_changed)
        self.tree.itemDoubleClicked.connect(lambda item, _column: self._open_item(item))
        root.addWidget(self.tree, 1)

        self.empty = w.label(
            "No backups here yet. Go to Devices and press Back Up Now, or import a .phosphor archive.",
            role="muted", wrap=True,
        )
        root.addWidget(self.empty)

        actions = QHBoxLayout()
        self.status = w.label(role="small")
        actions.addWidget(self.status, 1)
        self.cancel_export = w.button("Cancel Export", flat=True)
        self.cancel_export.clicked.connect(lambda: self._export_cancel.set() if self._export_cancel else None)
        self.cancel_export.hide()
        actions.addWidget(self.cancel_export)
        self.show_button = w.button("Show in Files")
        self.show_button.clicked.connect(lambda: self._open_item(self.tree.currentItem()))
        actions.addWidget(self.show_button)
        self.export_button = w.button("Export Archive…")
        self.export_button.clicked.connect(self._export)
        actions.addWidget(self.export_button)
        self.clean_button = w.button("Remove Incomplete Backup…", danger=True)
        self.clean_button.clicked.connect(self._clean)
        actions.addWidget(self.clean_button)
        self.delete_button = w.button("Delete Backup…", danger=True)
        self.delete_button.clicked.connect(self._delete)
        actions.addWidget(self.delete_button)
        root.addLayout(actions)
        self._selection_changed()

    # -- display ---------------------------------------------------------

    def refresh(self) -> None:
        window = self.window_
        root = window.backup_root()
        self.folder_line.setText(f"Stored in {root}")
        warning = backups.backup_directory_warning(root)
        self.banner.show_text(window.backups_error or warning or "")

        selected = self._selected_key()
        self.tree.blockSignals(True)
        self.tree.clear()
        total = 0
        for info in window.backups:
            size = self._sizes.get(str(info.path))
            if size is not None:
                total += size
            item = QTreeWidgetItem([
                info.device_name, info.model, info.ios_version or "–", w.relative_time(info.last_backup_date),
                backups.format_size(size) if size is not None else "measuring…",
                "Encrypted" if info.is_encrypted else "Not encrypted", str(info.app_count),
            ])
            item.setData(0, ROLE_BACKUP, info)
            item.setToolTip(0, f"{info.identity_label}\n{info.path}")
            if info.last_backup_date:
                item.setToolTip(3, info.last_backup_date.astimezone().strftime("%Y-%m-%d %H:%M"))
            self.tree.addTopLevelItem(item)
            if str(info.path) == selected:
                self.tree.setCurrentItem(item)
            self._measure(info)
        for path in window.incomplete:
            item = QTreeWidgetItem([f"Incomplete backup (…{path.name[-8:]})", "", "", "did not finish", "", "", ""])
            item.setData(0, ROLE_INCOMPLETE, path)
            item.setToolTip(0, f"{path}\nA backup started here but never finished. Remove it so a full backup can run.")
            self.tree.addTopLevelItem(item)
            if str(path) == selected:
                self.tree.setCurrentItem(item)
        self.tree.blockSignals(False)

        has_rows = bool(window.backups or window.incomplete)
        self.tree.setVisible(has_rows)
        self.empty.setVisible(not has_rows and not window.backups_error)
        count = len(window.backups)
        summary = f"{count} backup{'s' if count != 1 else ''}"
        if count and len(self._sizes) >= count:
            summary += f" · {backups.format_size(total)} in total"
        free = backups.free_space(root)
        if free is not None:
            summary += f" · {backups.format_size(free)} free"
        self.status.setText(self._busy_text or summary)
        self._selection_changed()

    def _measure(self, info: backups.BackupInfo) -> None:
        key = str(info.path)
        if key in self._sizes or key in self._sizing:
            return
        self._sizing.add(key)

        def done(size: int) -> None:
            self._sizing.discard(key)
            self._sizes[key] = size
            self.refresh()

        self.window_.bridge.call(lambda: backups.directory_size(info.path), done, lambda _e: self._sizing.discard(key))

    def forget_sizes(self, path: Optional[Path] = None) -> None:
        """Sizes are remembered between refreshes; drop them when a backup has changed."""
        if path is None:
            self._sizes.clear()
        else:
            self._sizes.pop(str(path), None)

    def _selected_key(self) -> str:
        item = self.tree.currentItem()
        if item is None:
            return ""
        data = item.data(0, ROLE_BACKUP) or item.data(0, ROLE_INCOMPLETE)
        return str(data.path) if isinstance(data, backups.BackupInfo) else str(data or "")

    def _selected_backup(self) -> Optional[backups.BackupInfo]:
        item = self.tree.currentItem()
        data = item.data(0, ROLE_BACKUP) if item is not None else None
        return data if isinstance(data, backups.BackupInfo) else None

    def _selected_incomplete(self) -> Optional[Path]:
        item = self.tree.currentItem()
        data = item.data(0, ROLE_INCOMPLETE) if item is not None else None
        return Path(data) if data else None

    def _selection_changed(self) -> None:
        backup, incomplete = self._selected_backup(), self._selected_incomplete()
        idle = not self._busy_text
        busy_device = backup is not None and self.window_.controller.is_active(backup.udid or backup.id)
        self.show_button.setEnabled(backup is not None or incomplete is not None)
        self.export_button.setEnabled(idle and backup is not None and not busy_device)
        self.delete_button.setVisible(incomplete is None)
        self.delete_button.setEnabled(idle and backup is not None and not busy_device)
        self.clean_button.setVisible(incomplete is not None)
        self.import_button.setEnabled(idle)

    # -- actions ---------------------------------------------------------

    def _open(self, path: Path) -> None:
        if path == self.window_.backup_root():
            ok, reason = backups.validate_backup_directory(path)
            if not ok:
                QMessageBox.warning(self, "Backup Folder", reason or "The backup folder is not available.")
                return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _open_item(self, item: Optional[QTreeWidgetItem]) -> None:
        if item is None:
            return
        data = item.data(0, ROLE_BACKUP) or item.data(0, ROLE_INCOMPLETE)
        if data is not None:
            self._open(Path(data.path) if isinstance(data, backups.BackupInfo) else Path(data))

    def _set_busy(self, text: str) -> None:
        self._busy_text = text
        self.status.setText(text or "")
        self._selection_changed()

    def _remove(self, action, what: str) -> None:
        """Run a delete that prefers the trash, offering permanent deletion when there is no trash."""
        try:
            action(False)
        except backups.TrashUnavailableError as exc:
            answer = QMessageBox.question(
                self, "Cannot Use the Trash",
                f"{exc}\n\nDelete {what} permanently instead? This cannot be undone.",
            )
            if answer != QMessageBox.Yes:
                return
            try:
                action(True)
            except (backups.BackupError, OSError) as inner:
                QMessageBox.warning(self, "Could Not Delete", str(inner))
        except (backups.BackupError, OSError) as exc:
            QMessageBox.warning(self, "Could Not Delete", str(exc))
        self.window_.reload_backups()

    def _delete(self) -> None:
        backup = self._selected_backup()
        if backup is None:
            return
        size = self._sizes.get(str(backup.path))
        size_text = f" ({backups.format_size(size)})" if size is not None else ""
        answer = QMessageBox.question(
            self, "Delete Backup",
            f"Move the backup of {backup.identity_label}{size_text} to the trash?\n\n"
            "The next backup of this device will be a full one.",
        )
        if answer == QMessageBox.Yes:
            self.forget_sizes(backup.path)
            self._remove(lambda permanent: backups.delete_backup(backup, permanent=permanent), "this backup")

    def _clean(self) -> None:
        path = self._selected_incomplete()
        if path is None:
            return
        answer = QMessageBox.question(
            self, "Remove Incomplete Backup",
            f"Move the unfinished backup in {path} to the trash?\n\nThe next backup of that device will be a full one.",
        )
        if answer == QMessageBox.Yes:
            root = self.window_.backup_root()
            self._remove(
                lambda permanent: backups.delete_incomplete(path.name, root, expected_path=path, permanent=permanent),
                "this unfinished backup",
            )

    def _export(self) -> None:
        backup = self._selected_backup()
        if backup is None:
            return
        destination = QFileDialog.getExistingDirectory(self, "Choose where to save the archive", str(Path.home()))
        if not destination:
            return
        known_size = self._sizes.get(str(backup.path))
        source = backup.with_size(known_size) if known_size is not None else backup
        self._export_cancel = threading.Event()
        cancel = self._export_cancel
        self.cancel_export.show()
        self._set_busy("Compressing backup…")
        progress = {"text": "Compressing backup…"}

        def work() -> Path:
            return backups.export_archive(source, Path(destination), progress=lambda t: progress.update(text=t), cancel=cancel)

        def tick() -> None:
            if self._export_cancel is cancel and self._busy_text:
                self._set_busy(progress["text"])
                self.window_.after(500, tick)

        def finished(text: str) -> None:
            self._export_cancel = None
            self.cancel_export.hide()
            self._set_busy("")
            self.refresh()
            if text:
                QMessageBox.information(self, "Export", text)

        self.window_.after(500, tick)
        self.window_.bridge.call(
            work,
            lambda path: finished(f"Archive saved:\n{path}"),
            lambda error: finished("" if cancel.is_set() else f"The export failed: {error}"),
        )

    def _import(self) -> None:
        archive, _filter = QFileDialog.getOpenFileName(
            self, "Import a Phosphor archive", str(Path.home()),
            f"Phosphor archives (*.{backups.ARCHIVE_EXTENSION});;All files (*)",
        )
        if not archive:
            return
        root = self.window_.backup_root()
        self._set_busy("Extracting backup archive…")

        def finished(text: str) -> None:
            self._set_busy("")
            self.window_.reload_backups()
            if text:
                QMessageBox.warning(self, "Import", text)

        self.window_.bridge.call(
            lambda: backups.import_archive(Path(archive), root),
            lambda _path: finished(""),
            lambda error: finished(str(error)),
        )
