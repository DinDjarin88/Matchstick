"""Start the window."""

from __future__ import annotations

import argparse
import atexit
import datetime as dt
import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path
from typing import Optional


def _prepare_demo() -> None:
    """Point every path at a throwaway folder and seed it, so demo mode cannot touch real settings."""
    home = Path(tempfile.mkdtemp(prefix="matchstick-demo-"))
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    os.environ["XDG_CONFIG_HOME"] = str(home / "config")
    os.environ["XDG_STATE_HOME"] = str(home / "state")

    from matchstick import schedule, settings, systemd
    from matchstick.gui.demo_worker import write_placeholder_backup

    root = home / "Matchstick Backups"
    settings.save(settings.Settings(backup_dir=str(root), notifications=False))
    now = dt.datetime.now(dt.timezone.utc)
    write_placeholder_backup(root, "00008140-001A2B3C4D5E6F70", "Sam’s iPhone", "iPhone17,3", "26.1", True,
                             when=now - dt.timedelta(hours=20), payload_bytes=48_000_000)
    schedule.configure("00008140-001A2B3C4D5E6F70", "Sam’s iPhone", enabled=True, frequency=schedule.DAILY,
                       preferred_hour=21, preferred_minute=30)
    schedule.add_log("Sam’s iPhone: backup completed", ok=True)

    # The demo must not install a real timer; report one as if it were running.
    def pretend(*_args, **_kwargs) -> systemd.TimerStatus:
        on = schedule.any_enabled()
        return systemd.TimerStatus(available=True, installed=on, enabled=on, active=on, linger=True)

    systemd.status = systemd.sync = systemd.install = systemd.uninstall = pretend  # type: ignore[assignment]


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="matchstick-gui", description="Matchstick")
    parser.add_argument("--demo", action="store_true", help="Look around with invented devices; touches nothing real")
    parser.add_argument("--dark", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--light", action="store_true", help=argparse.SUPPRESS)
    args, qt_args = parser.parse_known_args(sys.argv[1:] if argv is None else argv)

    if args.demo:
        _prepare_demo()

    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from matchstick.gui import events, theme

    if events.binding_loses_references():
        import PySide6

        print(
            f"matchstick: PySide6 {PySide6.__version__} is faulty on Python "
            f"{sys.version_info.major}.{sys.version_info.minor}: it would crash the window after a while.\n"
            "Install a working version and start again:\n"
            "  pipx runpip matchstick install 'PySide6-Essentials>=6.8,<6.12'\n"
            "  (or, in a virtualenv: pip install 'PySide6-Essentials>=6.8,<6.12')\n"
            "The command line (matchstick backup, schedule, ...) is not affected.",
            file=sys.stderr,
        )
        return 1
    from matchstick.gui.backend import Backend, DemoBackend
    from matchstick.gui.main_window import MainWindow

    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName("Matchstick")
    app.setApplicationDisplayName("Matchstick")
    app.setDesktopFileName("matchstick")
    app.setStyle("Fusion")
    icon = Path(__file__).with_name("matchstick.svg")
    if icon.exists():
        app.setWindowIcon(QIcon(str(icon)))

    def apply_theme() -> None:
        dark = True if args.dark else False if args.light else None
        colors = theme.colors(dark)
        app.setPalette(theme.palette(colors))
        app.setStyleSheet(theme.stylesheet(colors))

    apply_theme()
    try:
        app.styleHints().colorSchemeChanged.connect(lambda _scheme: apply_theme())
    except AttributeError:
        pass

    signal.signal(signal.SIGINT, signal.SIG_DFL)  # let Ctrl+C in a terminal close the app
    window = MainWindow(DemoBackend() if args.demo else Backend())
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
