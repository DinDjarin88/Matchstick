"""User settings."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Optional

from phosphor_linux import paths, store


@dataclass
class Settings:
    backup_dir: Optional[str] = None  # None: use the default folder
    notifications: bool = True  # desktop notifications (notify-send)
    # A shell command run when a scheduled backup starts, completes or fails; see notify.py.
    notify_command: str = ""
    max_concurrent_backups: int = 2
    # Abort a backup when the device has sent nothing for this long (minutes). 0 disables.
    stall_timeout_minutes: int = 45

    @property
    def active_backup_dir(self) -> Path:
        if self.backup_dir:
            return Path(self.backup_dir).expanduser()
        return paths.default_backup_dir()


def load() -> Settings:
    raw = store.read_json(paths.settings_file(), {})
    known = {f.name for f in fields(Settings)}
    values = {k: v for k, v in raw.items() if k in known} if isinstance(raw, dict) else {}
    try:
        settings = Settings(**values)
    except TypeError:
        settings = Settings()
    settings.notify_command = str(settings.notify_command or "").strip()
    settings.max_concurrent_backups = max(1, int(settings.max_concurrent_backups or 1))
    settings.stall_timeout_minutes = max(0, int(settings.stall_timeout_minutes or 0))
    return settings


def save(settings: Settings) -> None:
    with store.file_lock(store.lock_path_for(paths.settings_file())):
        store.write_json(paths.settings_file(), asdict(settings))


def active_backup_dir() -> Path:
    return load().active_backup_dir
