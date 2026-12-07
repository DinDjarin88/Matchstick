"""Where Matchstick keeps things on Linux (XDG base directories)."""

from __future__ import annotations

import os
import re
from pathlib import Path

APP_DIR_NAME = "matchstick"
BACKUP_FOLDER_NAME = "Matchstick Backups"


def _xdg(env: str, fallback: str) -> Path:
    value = os.environ.get(env, "").strip()
    return Path(value) if value and os.path.isabs(value) else Path.home() / fallback


def config_dir() -> Path:
    """Settings and schedules: ~/.config/matchstick."""
    return _xdg("XDG_CONFIG_HOME", ".config") / APP_DIR_NAME


def state_dir() -> Path:
    """Logs, locks and run history: ~/.local/state/matchstick."""
    return _xdg("XDG_STATE_HOME", ".local/state") / APP_DIR_NAME


def debug_log_file() -> Path:
    """What the backup process saw go wrong on the link, kept so a drop can be explained afterwards."""
    return state_dir() / "backup-debug.log"


def locks_dir() -> Path:
    return state_dir() / "locks"


def settings_file() -> Path:
    return config_dir() / "settings.json"


def web_accounts_file() -> Path:
    """The web page's accounts (password hashes, devices) and session secret; readable by its owner only."""
    return config_dir() / "web-accounts.json"


def web_auth_file() -> Path:
    """Where an earlier version kept a single password; read once and carried into `web_accounts_file`."""
    return config_dir() / "web-auth.json"


def schedules_file() -> Path:
    return config_dir() / "schedules.json"


def schedule_log_file() -> Path:
    return state_dir() / "schedule-log.json"


def systemd_user_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "systemd" / "user"


def documents_dir() -> Path:
    """The user's Documents folder, honouring xdg-user-dirs when it is configured."""
    user_dirs = _xdg("XDG_CONFIG_HOME", ".config") / "user-dirs.dirs"
    try:
        text = user_dirs.read_text(encoding="utf-8")
    except OSError:
        text = ""
    match = re.search(r'^XDG_DOCUMENTS_DIR="?([^"\n]+)"?', text, flags=re.MULTILINE)
    if match:
        raw = match.group(1).replace("$HOME", str(Path.home()))
        path = Path(raw)
        # xdg-user-dirs points a disabled folder at $HOME itself; don't treat that as Documents.
        if path.is_absolute() and path != Path.home():
            return path
    return Path.home() / "Documents"


def default_backup_dir() -> Path:
    """Default backup location: a user-owned folder, never shared with another tool's backups."""
    return documents_dir() / BACKUP_FOLDER_NAME
