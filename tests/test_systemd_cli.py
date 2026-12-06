from __future__ import annotations

import json
import subprocess
import sys

import pytest

from phosphor_linux import cli, device, schedule, settings, systemd
from phosphor_linux.models import NETWORK, Device

from conftest import OTHER, UDID


# -- systemd units ---------------------------------------------------------------


def test_service_unit_survives_long_backups_and_awkward_paths(monkeypatch):
    monkeypatch.setattr(systemd.sys, "executable", '/home/sam/My Apps/100% "real"/python$')
    unit = systemd.service_unit()
    # A oneshot's default 90 s start limit would kill any real backup.
    assert "Type=oneshot" in unit and "TimeoutStartSec=infinity" in unit
    line = next(l for l in unit.splitlines() if l.startswith("ExecStart="))
    assert line == 'ExecStart="/home/sam/My Apps/100%% \\"real\\"/python$$" "-m" "phosphor_linux" "schedule" "tick"'


def test_timer_unit_catches_up_after_sleep():
    unit = systemd.timer_unit()
    assert f"OnCalendar=*:0/{schedule.TICK_MINUTES}" in unit and "Persistent=true" in unit
    assert "WantedBy=timers.target" in unit


class FakeSystemctl:
    """Records calls and plays a user manager that knows whether the timer is on."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.on = False

    def __call__(self, *args, timeout=20):
        self.calls.append(args)
        out = ""
        if args[0] == "enable":
            self.on = True
        elif args[0] == "disable":
            self.on = False
        elif args[0] == "is-enabled":
            out = "enabled" if self.on else "disabled"
        elif args[0] == "is-active":
            out = "active" if self.on else "inactive"
        return subprocess.CompletedProcess(args, 0, stdout=out + "\n", stderr="")


@pytest.fixture
def systemctl(monkeypatch):
    fake = FakeSystemctl()
    monkeypatch.setattr(systemd, "_systemctl", fake)
    monkeypatch.setattr(systemd, "available", lambda: True)
    monkeypatch.setattr(systemd, "_linger", lambda: False)
    return fake


def test_sync_installs_when_a_schedule_is_on_and_removes_when_none_is(systemctl):
    service_path, timer_path = systemd.unit_paths()
    assert not systemd.sync(False).installed and systemctl.calls and not service_path.exists()

    status = systemd.sync(True)
    assert status.running and status.linger is False
    assert service_path.exists() and timer_path.exists()
    assert ("daemon-reload",) in systemctl.calls and ("enable", "--now", systemd.TIMER_NAME) in systemctl.calls

    systemctl.calls.clear()
    systemd.sync(True)  # already running and up to date: leave it alone
    assert not any(call[0] in ("enable", "daemon-reload") for call in systemctl.calls)

    service_path.write_text("stale unit from an older install")
    systemd.sync(True)  # e.g. the app moved to a new virtualenv
    assert service_path.read_text() == systemd.service_unit()

    status = systemd.sync(False)
    assert not status.installed and not service_path.exists() and not timer_path.exists()
    assert ("disable", "--now", systemd.TIMER_NAME) in systemctl.calls


def test_without_systemd_nothing_is_installed_and_the_status_says_why(monkeypatch):
    monkeypatch.setattr(systemd, "available", lambda: False)
    status = systemd.sync(True)
    assert not status.available and not status.running and "while Phosphor is open" in status.detail
    assert not any(path.exists() for path in systemd.unit_paths())


# -- command line ------------------------------------------------------------------


@pytest.fixture
def no_timer(monkeypatch):
    monkeypatch.setattr(systemd, "sync", lambda wanted: systemd.TimerStatus(available=False, detail="no systemd here"))
    monkeypatch.setattr(systemd, "status", lambda: systemd.TimerStatus(available=False, detail="no systemd here"))


@pytest.fixture
def one_device(monkeypatch):
    async def discover(**_kw):
        return device.Discovery(devices=[
            Device(udid=UDID, connection=NETWORK, name="Sam's iPhone", paired=True, transports=[NETWORK])
        ])

    monkeypatch.setattr(device, "discover", discover)


def test_help_and_version(capsys):
    assert cli.main([]) == 0
    assert "Wireless iPhone/iPad backups" in capsys.readouterr().out
    with pytest.raises(SystemExit) as stop:
        cli.main(["--version"])
    assert stop.value.code == 0


def test_schedule_lifecycle_from_the_command_line(capsys, no_timer, one_device):
    assert cli.main(["schedule", "set", "--weekly", "--at", "21:30", "--any-connection"]) == 0
    stored = schedule.get(UDID)
    assert stored.enabled and stored.frequency == schedule.WEEKLY and not stored.wifi_only
    assert (stored.preferred_hour, stored.preferred_minute) == (21, 30) and stored.target_name == "Sam's iPhone"
    assert "Weekly at 21:30, USB or Wi-Fi" in capsys.readouterr().out

    assert cli.main(["schedule", "set", "Sam's iPhone", "--wifi-only"]) == 0  # by name, other settings kept
    assert schedule.get(UDID).wifi_only and schedule.get(UDID).frequency == schedule.WEEKLY

    assert cli.main(["schedule", "disable", UDID[-8:]]) == 0  # by the tail of the UDID
    assert not schedule.get(UDID).enabled
    capsys.readouterr()
    assert cli.main(["schedule", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1 and listed[0]["target_udid"] == UDID and listed[0]["enabled"] is False
    assert cli.main(["schedule", "remove", UDID]) == 0 and schedule.load() == []
    assert cli.main(["schedule", "remove", UDID]) == 1
    assert "no schedule" in capsys.readouterr().err.lower()


def test_bad_time_is_rejected(capsys, no_timer, one_device):
    assert cli.main(["schedule", "set", "--at", "half past nine"]) == 1
    assert "HH:MM" in capsys.readouterr().err
    assert schedule.load() == []


def test_backups_list_and_delete(capsys, root, make_backup, monkeypatch):
    make_backup()
    (root / OTHER).mkdir()
    (root / OTHER / "Status.plist").write_bytes(b"x")
    assert cli.main(["backups", "--backup-dir", str(root), "list", "--json"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert [b["udid"] for b in listing["backups"]] == [UDID] and listing["incomplete"] == [str(root / OTHER)]

    assert cli.main(["backups", "--backup-dir", str(root), "clean", OTHER, "--permanent"]) == 0
    assert not (root / OTHER).exists()

    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert cli.main(["backups", "--backup-dir", str(root), "delete", "Sam's iPhone", "--permanent"]) == 1
    assert (root / UDID).exists()
    assert cli.main(["backups", "--backup-dir", str(root), "delete", UDID[-6:], "--permanent", "--yes"]) == 0
    assert not (root / UDID).exists()
    assert cli.main(["backups", "--backup-dir", str(root), "delete", "nothing", "--yes"]) == 1


def test_settings_round_trip(capsys, sandbox):
    target = sandbox / "Elsewhere"
    assert cli.main(["settings", "--backup-dir", str(target), "--notifications", "off", "--stall-timeout", "90"]) == 0
    config = settings.load()
    assert config.active_backup_dir == target and not config.notifications and config.stall_timeout_minutes == 90
    assert cli.main(["settings", "--backup-dir", "default"]) == 0
    assert settings.load().backup_dir is None
    assert "(default)" in capsys.readouterr().out


def test_backup_json_mode_prints_only_json_and_sets_the_exit_code(root):
    result = subprocess.run(
        [sys.executable, "-m", "phosphor_linux", "backup", UDID, "--wifi", "--backup-dir", str(root), "--json"],
        capture_output=True, text=True, timeout=60,
    )
    lines = [json.loads(line) for line in result.stdout.splitlines()]
    assert lines[-1]["event"] == "result" and lines[-1]["ok"] is False
    assert result.returncode in (1, 2)


def test_device_errors_become_messages_not_tracebacks(capsys, monkeypatch):
    async def explode(**_kw):
        raise device.DeviceUnavailableError("The device is not connected by USB.")

    monkeypatch.setattr(device, "discover", explode)
    assert cli.main(["pair"]) == 2
    assert capsys.readouterr().err.strip() == "phosphor-linux: The device is not connected by USB."


# -- more command-line paths ---------------------------------------------------------


def test_devices_listing_in_words_and_json(capsys, monkeypatch):
    async def discover(**_kw):
        return device.Discovery(
            devices=[
                Device(udid=UDID, connection="USB", name="Sam's iPhone", product_type="iPhone17,3", ios_version="26.1",
                       paired=True, wifi_enabled=True, will_encrypt=False, transports=["USB", NETWORK], address="192.168.1.42"),
                Device(udid=OTHER, connection="USB", paired=False, transports=["USB"], error="The device is locked."),
            ],
            wifi_scanned=True, wifi_error="mDNS is blocked",
        )

    monkeypatch.setattr(device, "discover", discover)
    assert cli.main(["devices"]) == 0
    captured = capsys.readouterr()
    assert "Sam's iPhone  [USB + Wi-Fi]" in captured.out and "iPhone 16, iOS 26.1, trusted" in captured.out
    assert "Wi-Fi backups: on   encryption: off" in captured.out and "address: 192.168.1.42" in captured.out
    assert "NOT TRUSTED" in captured.out and "note: The device is locked." in captured.out
    assert "Wi-Fi: mDNS is blocked" in captured.err

    assert cli.main(["devices", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [d["udid"] for d in data["devices"]] == [UDID, OTHER] and data["wifi_error"] == "mDNS is blocked"


def test_no_devices_and_ambiguous_devices(capsys, monkeypatch):
    found: list[Device] = []

    async def discover(**_kw):
        return device.Discovery(devices=list(found), usbmux_ok=False, usbmux_error="usbmuxd is not running")

    monkeypatch.setattr(device, "discover", discover)
    assert cli.main(["wifi", "on"]) == 1
    assert "No device found" in capsys.readouterr().err
    found += [Device(udid=UDID, connection="USB", name="A", paired=True), Device(udid=OTHER, connection="USB", name="B", paired=True)]
    assert cli.main(["wifi", "on"]) == 1
    assert "More than one device" in capsys.readouterr().err


def test_wifi_switch_and_encryption_status(capsys, monkeypatch, one_device):
    calls = []

    async def set_wifi(udid, enabled):
        calls.append((udid, enabled))

    async def will_encrypt(udid, route=device.ROUTE_AUTO):
        return True

    monkeypatch.setattr(device, "set_wifi_connections", set_wifi)
    monkeypatch.setattr(device, "will_encrypt", will_encrypt)
    assert cli.main(["wifi", "on"]) == 0 and calls == [(UDID, True)]
    assert "You can unplug it" in capsys.readouterr().out
    assert cli.main(["wifi", "off", "Sam's iPhone"]) == 0 and calls[-1] == (UDID, False)
    capsys.readouterr()
    assert cli.main(["encryption", "status"]) == 0 and capsys.readouterr().out.strip() == "on"


def test_schedule_run_tick_log_and_timer(capsys, monkeypatch, no_timer, one_device):
    from phosphor_linux import backup_job
    from phosphor_linux.backup_job import BackupOutcome

    async def fake_spawn(request, on_event=None):
        return BackupOutcome(ok=True, title="Backup Complete", message="Backup complete", udid=request.udid)

    monkeypatch.setattr(backup_job, "spawn_backup", fake_spawn)
    assert cli.main(["schedule", "set", "--daily", "--at", "02:00"]) == 0
    assert cli.main(["schedule", "run", UDID]) == 0
    assert schedule.get(UDID).last_result == "Completed"
    assert cli.main(["schedule", "tick"]) == 0  # nothing due now
    capsys.readouterr()
    assert cli.main(["schedule", "log"]) == 0
    log = capsys.readouterr().out
    assert "backup completed" in log and "scheduled backup started" in log
    assert cli.main(["schedule", "timer"]) == 0
    assert "Background timer: unavailable" in capsys.readouterr().out
    assert cli.main(["schedule", "log", "--clear"]) == 0 and schedule.read_log() == []


def test_export_and_import_from_the_command_line(capsys, root, make_backup, sandbox):
    make_backup(payload_bytes=2048)
    assert cli.main(["backups", "--backup-dir", str(root), "export", UDID, str(sandbox / "out")]) == 0
    archive = capsys.readouterr().out.strip()
    assert archive.endswith(".phosphor")
    other = sandbox / "Other"
    assert cli.main(["backups", "--backup-dir", str(other), "import", archive]) == 0
    assert (other / UDID / "Info.plist").exists()
    assert cli.main(["backups", "--backup-dir", str(other), "import", archive]) == 1
    assert "already exists" in capsys.readouterr().err


def test_doctor_reports_and_fails_only_on_failures(capsys, monkeypatch):
    from phosphor_linux import doctor

    async def checks():
        return [doctor.Check("A", doctor.OK, "fine"), doctor.Check("B", doctor.WARN, "hmm", "do x")]

    monkeypatch.setattr(doctor, "run_checks", checks)
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[ ok ] A: fine" in out and "[WARN] B: hmm" in out and "fix: do x" in out

    async def bad():
        return [doctor.Check("C", doctor.FAIL, "broken")]

    monkeypatch.setattr(doctor, "run_checks", bad)
    assert cli.main(["doctor", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)[0]["status"] == "fail"


def test_real_doctor_runs_without_a_device_or_systemd(capsys, monkeypatch, no_timer):
    assert cli.main(["doctor"]) in (0, 1)
    out = capsys.readouterr().out
    for name in ("pymobiledevice3", "usbmuxd (USB)", "Wi-Fi discovery (mDNS)", "Trusted devices", "Backup folder", "Background schedule"):
        assert name in out


# -- servers: trust without the cable, set addresses, notification command ----------------


def test_notification_command_gets_the_event_in_its_environment(sandbox):
    from conftest import REAL_NOTIFY_SEND
    from phosphor_linux import notify

    log = sandbox / "hook.log"
    command = f'printf "%s|%s|%s|%s\\n" "$PHOSPHOR_EVENT" "$PHOSPHOR_DEVICE" "$PHOSPHOR_TITLE" "$PHOSPHOR_UDID" >> "{log}"'
    settings.save(settings.Settings(notifications=False, notify_command=command))
    assert REAL_NOTIFY_SEND("Backing up Sam's iPhone", "Enter the passcode", event=notify.STARTED, device="Sam's iPhone", udid=UDID)
    assert log.read_text() == f"started|Sam's iPhone|Backing up Sam's iPhone|{UDID}\n"

    # A hostile device name is just text: it is never pasted into the command line.
    evil = '"; touch ' + str(sandbox / "pwned") + '; echo "'
    assert REAL_NOTIFY_SEND("t", "b", event=notify.FAILED, device=evil)
    assert not (sandbox / "pwned").exists() and evil in log.read_text()


def test_notification_command_failures_are_reported_not_raised(sandbox):
    from conftest import REAL_NOTIFY_SEND
    from phosphor_linux import notify

    assert notify.run_hook("exit 3", "test", "t") == (False, "exit code 3")
    worked, problem = notify.run_hook("echo nope >&2; false", "test", "t")
    assert not worked and problem.endswith("nope")
    settings.save(settings.Settings(notifications=False, notify_command="false"))
    assert REAL_NOTIFY_SEND("t", "b") is False
    settings.save(settings.Settings(notifications=False))
    assert REAL_NOTIFY_SEND("t", "b") is False  # nothing configured: nothing delivered, no error


def test_scheduled_runs_announce_start_and_result(monkeypatch, no_timer, one_device):
    import asyncio

    from phosphor_linux import notify
    from phosphor_linux.backup_job import BackupOutcome

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(notify, "send", lambda title, body="", urgent=False, event="", device="", udid="": sent.append((event, device)) or True)
    plan = schedule.configure(UDID, "Sam's iPhone", enabled=True)

    async def ok(request):
        return BackupOutcome(ok=True, title="Backup Complete", message="Backup complete")

    async def bad(request):
        return BackupOutcome(ok=False, title="Backup Failed", message="The connection to the device was lost.")

    async def away(request):
        return BackupOutcome(ok=False, title="Device Not Available", message="not reachable", retry_later=True)

    asyncio.run(schedule.run_schedule(plan, ok))
    asyncio.run(schedule.run_schedule(plan, bad))
    asyncio.run(schedule.run_schedule(plan, away))
    assert sent == [("started", "Sam's iPhone"), ("completed", "Sam's iPhone"), ("started", "Sam's iPhone"),
                    ("failed", "Sam's iPhone"), ("started", "Sam's iPhone")]  # "away" is not a failure


def test_settings_notify_command_and_test_notification(capsys, sandbox):
    log = sandbox / "n.log"
    assert cli.main(["settings", "--notify-command", f'echo "$PHOSPHOR_EVENT" >> "{log}"', "--test-notification"]) == 0
    assert "Notify command: ran fine." in capsys.readouterr().out and log.read_text() == "test\n"
    assert cli.main(["settings", "--notify-command", "exit 9", "--test-notification"]) == 1
    assert "Notify command failed: exit code 9" in capsys.readouterr().out
    assert cli.main(["settings", "--notify-command", "none"]) == 0
    assert settings.load().notify_command == "" and "Notify command:  not set" in capsys.readouterr().out


def test_trust_export_import_list_forget_from_the_command_line(capsys, monkeypatch, records, sandbox):
    import plistlib

    from test_device import RECORD

    async def nothing_visible(**_kw):
        return device.Discovery()

    async def wifi_switch(udid, enabled):
        raise device.DeviceUnavailableError("The device is not connected by USB.")

    async def not_reachable(udid, timeout):
        return None

    monkeypatch.setattr(device, "discover", nothing_visible)
    monkeypatch.setattr(device, "set_wifi_connections", wifi_switch)
    monkeypatch.setattr(device, "_open_mobdev2", not_reachable)
    monkeypatch.chdir(sandbox)

    assert cli.main(["trust", "list"]) == 0
    assert "does not hold trust for any device" in capsys.readouterr().out

    # The laptop that had the cable.
    (records / f"{UDID}.plist").write_bytes(plistlib.dumps(RECORD))
    assert cli.main(["trust", "export", UDID]) == 0
    out = capsys.readouterr().out
    exported = sandbox / f"{UDID}.plist"
    assert plistlib.loads(exported.read_bytes()) == RECORD and oct(exported.stat().st_mode & 0o777) == "0o600"
    assert "trust import" in out and "Wi-Fi backups could not be switched on now" in out

    # The server: no cable, no usbmuxd, just the file.
    (records / f"{UDID}.plist").unlink()
    assert cli.main(["trust", "import", str(exported), "--address", "10.0.5.20"]) == 0
    out = capsys.readouterr().out
    assert "Trust imported" in out and UDID in out and "not answering right now" in out
    assert (records / f"{UDID}.plist").exists()

    assert cli.main(["trust", "list"]) == 0
    out = capsys.readouterr().out
    assert UDID in out and "pair record (Trust prompt)" in out and "address: 10.0.5.20" in out

    renamed = sandbox / "phone.plist"
    exported.rename(renamed)
    assert cli.main(["trust", "import", str(renamed)]) == 1  # no way to tell which device
    assert "does not say which device" in capsys.readouterr().err
    assert cli.main(["trust", "import", str(sandbox / "missing.plist")]) == 1

    assert cli.main(["trust", "forget", UDID, "--yes"]) == 0
    assert "Removed 1 record." in capsys.readouterr().out and not (records / f"{UDID}.plist").exists()


def test_address_command(capsys, monkeypatch, records):
    async def has_record(udid):
        return True

    async def probe(udid, host, timeout=8.0):
        return Device(udid=udid, connection=NETWORK, name="Sam's iPhone", paired=True) if host == "10.0.5.20" else None

    from phosphor_linux import known_devices as known_devices_module

    monkeypatch.setattr(device, "has_pair_record", has_record)
    monkeypatch.setattr(device, "probe_address", probe)
    assert cli.main(["address", UDID, "10.0.5.20"]) == 0
    assert "It answered there just now (Sam's iPhone)." in capsys.readouterr().out
    assert cli.main(["address", UDID, "10.0.5.99"]) == 0
    assert "did not answer just now" in capsys.readouterr().out
    assert cli.main(["address", UDID]) == 0
    assert "fixed address 10.0.5.99" in capsys.readouterr().out
    # One address per network the device may be on, tried in the order given.
    assert cli.main(["address", UDID, "10.0.5.99", "10.0.5.20"]) == 0
    out = capsys.readouterr().out
    assert "10.0.5.99: no answer just now" in out and "10.0.5.20: answered just now" in out
    assert known_devices_module.get(UDID).static_address == "10.0.5.99, 10.0.5.20"
    assert cli.main(["address", UDID, "--clear"]) == 0
    known_devices = known_devices_module
    assert known_devices.get(UDID).static_address == ""


def test_pair_wireless_from_the_command_line(capsys, monkeypatch):
    seen = {}

    async def nothing():
        return []

    async def pair_wireless(on_code, on_waiting=None, timeout=300, host_name=None, port=0):
        seen.update(timeout=timeout, host=host_name, port=port)
        on_waiting(15)
        on_code("482913")
        return Device(udid=UDID, connection=NETWORK, via=device.VIA_REMOTEPAIRING, name="Sam's iPhone",
                      product_type="iPhone18,3", ios_version="27.1", paired=True)

    monkeypatch.setattr(device, "adopt_remote_records", nothing)
    monkeypatch.setattr(device, "pair_wireless", pair_wireless)
    assert cli.main(["pair", "--wireless", "--name", "nas", "--port", "49500"]) == 0
    out = capsys.readouterr().out
    assert seen == {"timeout": 300, "host": "nas", "port": 49500} and "TCP port 49500" in out
    assert 'Paired Macs. "nas" appears under Other Devices' in out and "Code to type on the device:  482913" in out
    assert "still waiting (15 s)" in out and "Paired with Sam's iPhone (iPhone 17, iOS 27.1)." in out and UDID in out
    assert "experimental" in out


def test_doctor_on_a_server_points_at_the_notify_command(monkeypatch, no_timer, sandbox):
    import asyncio

    from phosphor_linux import doctor

    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    check = doctor._notifications()
    assert check.status == doctor.WARN and "--notify-command" in check.fix and "passcode" in check.detail
    settings.save(settings.Settings(notify_command="true"))
    assert doctor._notifications().status == doctor.OK
    trust = doctor._pair_records()
    assert trust.status == doctor.WARN and "trust import" in trust.fix and "pair --wireless" in trust.fix
    names = [c.name for c in asyncio.run(doctor.run_checks())]
    assert "Trusted devices" in names and "Notifications" in names


def test_gui_command_without_qt_explains_instead_of_crashing(capsys, monkeypatch):
    import importlib.util

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: None if name == "PySide6" else real(name, *a, **k))
    assert cli.main(["gui"]) == 1
    err = capsys.readouterr().err
    assert "needs PySide6" in err and "[gui]" in err and "Traceback" not in err
