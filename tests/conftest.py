from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from phosphor_linux import notify
from phosphor_linux.gui.demo_worker import write_placeholder_backup

REAL_NOTIFY_SEND = notify.send

UDID = "00008140-001A2B3C4D5E6F70"
OTHER = "00008112-000F1E2D3C4B5A69"


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every test gets its own home, config and state folders; nothing touches the real ones."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    # Never pop real notifications or talk to a real systemd from tests.
    monkeypatch.setattr("phosphor_linux.notify.send", lambda *args, **kwargs: False)
    # pymobiledevice3 fixes its record folder at import time; point it at the sandbox too, so
    # tests never read or write the real pair records.
    records = home / ".local" / "share" / "pymobiledevice3"
    records.mkdir(parents=True)
    monkeypatch.setattr("pymobiledevice3.common._HOMEFOLDER", records)
    return home


@pytest.fixture
def records(sandbox: Path) -> Path:
    """The sandboxed folder where pymobiledevice3 keeps pair records."""
    return sandbox / ".local" / "share" / "pymobiledevice3"


@pytest.fixture
def root(sandbox: Path) -> Path:
    path = sandbox / "Backups"
    path.mkdir()
    return path


@pytest.fixture
def make_backup(root: Path):
    def make(udid: str = UDID, name: str = "Sam's iPhone", hours_ago: float = 1, encrypted: bool = False, **kw) -> Path:
        when = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours_ago)
        return write_placeholder_backup(kw.pop("root", root), udid, name, "iPhone17,3", "26.1", encrypted, when=when, **kw)

    return make
