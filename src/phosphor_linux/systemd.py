"""The systemd user timer that makes schedules run when the window is closed.

Upstream Phosphor stays alive in the background on macOS (a timer plus
NSBackgroundActivityScheduler). The Linux equivalent is a user-level systemd timer that runs
``phosphor-linux schedule tick`` every five minutes. No root is needed.
"""

from __future__ import annotations

import getpass
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from phosphor_linux import paths
from phosphor_linux.schedule import TICK_MINUTES

SERVICE_NAME = "phosphor-backup.service"
TIMER_NAME = "phosphor-backup.timer"
WEB_SERVICE_NAME = "phosphor-web.service"


@dataclass
class TimerStatus:
    available: bool  # systemd user session reachable
    installed: bool = False
    enabled: bool = False
    active: bool = False
    linger: Optional[bool] = None  # runs while logged out; None when unknown
    detail: str = ""

    @property
    def running(self) -> bool:
        return self.available and self.installed and self.active


def _quote(argument: str) -> str:
    """Quote one ExecStart argument (systemd syntax: specifiers and variables must be escaped)."""
    escaped = argument.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{escaped}"'


def tick_command() -> list[str]:
    # The interpreter that has phosphor_linux importable right now: correct for pipx, venv and
    # system installs alike, where a bare "phosphor-linux" might not be on systemd's PATH.
    return [sys.executable, "-m", "phosphor_linux", "schedule", "tick"]


def service_unit() -> str:
    command = " ".join(_quote(part) for part in tick_command())
    return f"""[Unit]
Description=Phosphor: run due iPhone/iPad backups
Documentation=https://github.com/momenbasel/Phosphor

[Service]
Type=oneshot
ExecStart={command}
# A first full backup over Wi-Fi can take many hours; the default 90 s start limit would kill it.
TimeoutStartSec=infinity
# Give the backup process time to stop cleanly when the session ends.
TimeoutStopSec=30
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7
Environment=PYTHONUNBUFFERED=1
"""


def timer_unit() -> str:
    return f"""[Unit]
Description=Phosphor: check for due iPhone/iPad backups every {TICK_MINUTES} minutes

[Timer]
OnCalendar=*:0/{TICK_MINUTES}
# Catch up after the computer was off or asleep at the scheduled time.
Persistent=true
AccuracySec=30s

[Install]
WantedBy=timers.target
"""


def _systemctl(*args: str, timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=timeout)


def available() -> bool:
    """True when a systemd user session can be reached from this process."""
    if not shutil.which("systemctl"):
        return False
    try:
        result = _systemctl("show", "--property=Version", timeout=8)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _linger() -> Optional[bool]:
    if not shutil.which("loginctl"):
        return None
    try:
        result = subprocess.run(
            ["loginctl", "show-user", getpass.getuser(), "--property=Linger"],
            capture_output=True, text=True, timeout=8,
        )
    except (OSError, subprocess.SubprocessError, KeyError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip().lower().endswith("=yes")


def unit_paths() -> tuple[Path, Path]:
    base = paths.systemd_user_dir()
    return base / SERVICE_NAME, base / TIMER_NAME


def status() -> TimerStatus:
    service_path, timer_path = unit_paths()
    installed = service_path.exists() and timer_path.exists()
    if not available():
        return TimerStatus(
            available=False, installed=installed,
            detail="No systemd user session was found, so backups are only checked while Phosphor is open. "
            "Without systemd, have cron run 'phosphor-linux schedule tick' every five minutes instead.",
        )
    try:
        enabled = _systemctl("is-enabled", TIMER_NAME).stdout.strip() == "enabled"
        active = _systemctl("is-active", TIMER_NAME).stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError) as exc:
        return TimerStatus(available=True, installed=installed, detail=str(exc))
    return TimerStatus(available=True, installed=installed, enabled=enabled, active=active, linger=_linger())


def install() -> TimerStatus:
    """Write the units and start the timer. Safe to call again: it rewrites and restarts."""
    service_path, timer_path = unit_paths()
    service_path.parent.mkdir(parents=True, exist_ok=True)
    service_path.write_text(service_unit(), encoding="utf-8")
    timer_path.write_text(timer_unit(), encoding="utf-8")
    if not available():
        return status()
    for args in (("daemon-reload",), ("enable", "--now", TIMER_NAME)):
        result = _systemctl(*args)
        if result.returncode != 0:
            current = status()
            current.detail = (result.stderr or result.stdout).strip()
            return current
    return status()


def uninstall() -> TimerStatus:
    service_path, timer_path = unit_paths()
    if available():
        _systemctl("disable", "--now", TIMER_NAME)
    for unit in (timer_path, service_path):
        unit.unlink(missing_ok=True)
    if available():
        _systemctl("daemon-reload")
    return status()


def sync(any_schedule_enabled: bool) -> TimerStatus:
    """Keep the timer in step with the schedules: on while any is enabled, off otherwise."""
    current = status()
    if not current.available:
        return current
    if any_schedule_enabled:
        service_path, _timer_path = unit_paths()
        stale = current.installed and service_path.read_text(encoding="utf-8") != service_unit()
        if not current.running or stale:
            return install()
        return current
    if current.installed:
        return uninstall()
    return current


def linger_command() -> str:
    return f"loginctl enable-linger {getpass.getuser()}"


# ---------------------------------------------------------------------------
# The web page as a background service
# ---------------------------------------------------------------------------


def web_command(arguments: list[str]) -> list[str]:
    """The ``web serve`` command line the service runs; ``arguments`` are its options."""
    return [sys.executable, "-m", "phosphor_linux", "web", "serve", *arguments]


def web_service_unit(arguments: list[str]) -> str:
    command = " ".join(_quote(part) for part in web_command(arguments))
    return f"""[Unit]
Description=Phosphor: web page for starting and following iPhone/iPad backups
Documentation=https://github.com/momenbasel/Phosphor
# Keep retrying: with --tailscale the address is only there once Tailscale is up.
StartLimitIntervalSec=0

[Service]
ExecStart={command}
Restart=on-failure
RestartSec=10
# A backup started from the page runs in a child process; let it stop cleanly.
TimeoutStopSec=30
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
"""


def web_unit_path() -> Path:
    return paths.systemd_user_dir() / WEB_SERVICE_NAME


def web_status() -> TimerStatus:
    """The web service's state, in the same shape as the timer's."""
    installed = web_unit_path().exists()
    if not available():
        return TimerStatus(
            available=False, installed=installed,
            detail="No systemd user session was found. Run 'phosphor-linux web serve' in a terminal "
            "(for example inside tmux or screen) instead.",
        )
    try:
        enabled = _systemctl("is-enabled", WEB_SERVICE_NAME).stdout.strip() == "enabled"
        active = _systemctl("is-active", WEB_SERVICE_NAME).stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError) as exc:
        return TimerStatus(available=True, installed=installed, detail=str(exc))
    return TimerStatus(available=True, installed=installed, enabled=enabled, active=active, linger=_linger())


def install_web(arguments: list[str]) -> TimerStatus:
    """Write the unit and start the service. Safe to call again: it rewrites and restarts."""
    path = web_unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(web_service_unit(arguments), encoding="utf-8")
    if not available():
        return web_status()
    for args in (("daemon-reload",), ("enable", WEB_SERVICE_NAME), ("restart", WEB_SERVICE_NAME)):
        result = _systemctl(*args)
        if result.returncode != 0:
            current = web_status()
            current.detail = (result.stderr or result.stdout).strip()
            return current
    return web_status()


def uninstall_web() -> TimerStatus:
    if available():
        _systemctl("disable", "--now", WEB_SERVICE_NAME)
    web_unit_path().unlink(missing_ok=True)
    if available():
        _systemctl("daemon-reload")
    return web_status()
