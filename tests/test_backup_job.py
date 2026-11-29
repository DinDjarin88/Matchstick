from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from phosphor_linux import backup_job, backups, device, store
from phosphor_linux.backup_job import BackupRequest
from phosphor_linux.gui.demo_worker import write_placeholder_backup

from conftest import UDID


class FakeService:
    """Stands in for pymobiledevice3's Mobilebackup2Service."""

    behaviour = "ok"
    calls: list[dict] = []

    def __init__(self, lockdown) -> None:
        self.lockdown = lockdown

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def backup(self, full, backup_directory, progress_callback):
        FakeService.calls.append({"full": full, "root": Path(backup_directory)})
        folder = Path(backup_directory) / UDID  # the real service creates the folder before any data arrives
        folder.mkdir(parents=True, exist_ok=True)
        if not (folder / "Info.plist").exists():
            (folder / "Manifest.plist").touch()
            (folder / "partial-data").write_bytes(b"x" * 10)
        if FakeService.behaviour == "silent":
            await asyncio.sleep(3600)
        for percent in (0, 12.5, 50, 99.4, 100):
            progress_callback(percent)
            await asyncio.sleep(0)
        if FakeService.behaviour == "lost":
            raise ConnectionResetError("peer went away")
        if FakeService.behaviour == "no-metadata":
            return
        write_placeholder_backup(Path(backup_directory), UDID, "Sam's iPhone", "iPhone17,3", "26.1", False, full=full)


@pytest.fixture
def fake_device(monkeypatch):
    """A device that answers on whichever routes are listed in ``state['routes']``."""
    state = {"routes": {device.ROUTE_USB: "USB", device.ROUTE_WIFI: "Network", device.ROUTE_AUTO: "USB"}, "opened": []}

    @contextlib.asynccontextmanager
    async def open_lockdown(udid, route=device.ROUTE_AUTO, **_kw):
        state["opened"].append(route)
        if route not in state["routes"]:
            raise device.DeviceUnavailableError("The device is not available over Wi-Fi.")
        yield SimpleNamespace(udid=state.get("answers_as", udid)), state["routes"][route]

    monkeypatch.setattr(device, "open_lockdown", open_lockdown)
    monkeypatch.setattr("pymobiledevice3.services.mobilebackup2.Mobilebackup2Service", FakeService)
    FakeService.behaviour, FakeService.calls = "ok", []
    return state


def run(request: BackupRequest) -> tuple[backup_job.BackupOutcome, list[dict]]:
    events: list[dict] = []
    return asyncio.run(backup_job.run_backup(request, events.append)), events


def test_first_backup_is_full_and_reports_progress(root, fake_device):
    outcome, events = run(BackupRequest(UDID, root, route=device.ROUTE_WIFI))
    assert outcome.ok and outcome.full and outcome.route == "Network" and outcome.exit_code == 0
    assert FakeService.calls == [{"full": True, "root": root}]
    assert backups.has_existing_backup(UDID, root)
    percents = [e["percent"] for e in events if e["event"] == "progress"]
    assert percents[0] == 0 and percents[-1] == 100.0 and percents == sorted(percents)
    assert {"event": "connected", "route": "Network", "full": True} in events
    assert any(e["event"] == "status" and "Wi-Fi (full)" in e["text"] for e in events)


def test_auto_mode_is_incremental_once_a_backup_exists(root, fake_device, make_backup):
    make_backup()
    outcome, _ = run(BackupRequest(UDID, root))
    assert outcome.ok and not outcome.full
    assert FakeService.calls[0]["full"] is False


def test_full_mode_is_full_even_with_an_existing_backup(root, fake_device, make_backup):
    make_backup()
    outcome, _ = run(BackupRequest(UDID, root, mode=backup_job.MODE_FULL))
    assert outcome.ok and outcome.full


def test_incremental_without_a_backup_asks_for_a_full_one(root, fake_device):
    outcome, _ = run(BackupRequest(UDID, root, mode=backup_job.MODE_INCREMENTAL))
    assert not outcome.ok and outcome.title == "Full Backup Required"
    assert outcome.recovery == backup_job.RECOVER_RUN_FULL
    assert fake_device["opened"] == []  # the device is never contacted


def test_incomplete_backup_blocks_until_it_is_discarded(root, fake_device, monkeypatch):
    monkeypatch.setattr(backups.shutil, "which", lambda _name: None)
    folder = root / UDID
    folder.mkdir()
    (folder / "Manifest.plist").write_bytes(b"")
    (folder / "leftover").write_bytes(b"x" * 100)

    outcome, _ = run(BackupRequest(UDID, root))
    assert outcome.title == "Incomplete Backup Found"
    assert outcome.recovery == backup_job.RECOVER_DELETE_INCOMPLETE and outcome.path == str(folder)
    assert (folder / "leftover").exists() and fake_device["opened"] == []

    outcome, _ = run(BackupRequest(UDID, root, discard_incomplete=True))
    assert outcome.ok and outcome.full
    assert not (folder / "leftover").exists()  # the old folder went to the trash, a fresh one replaced it


def test_unreachable_device_is_a_retry_later_not_a_failure(root, fake_device):
    fake_device["routes"] = {device.ROUTE_USB: "USB"}
    outcome, _ = run(BackupRequest(UDID, root, route=device.ROUTE_WIFI))
    assert not outcome.ok and outcome.retry_later and outcome.title == "Device Not Available"
    assert outcome.exit_code == backup_job.EXIT_UNAVAILABLE
    assert not (root / UDID).exists()


def test_unmounted_drive_is_a_retry_later(fake_device):
    outcome, _ = run(BackupRequest(UDID, Path("/media/nobody/GoneDrive/Backups")))
    assert outcome.title == "Backup Folder Not Accessible" and outcome.retry_later
    assert outcome.recovery == backup_job.RECOVER_OPEN_SETTINGS
    assert fake_device["opened"] == []


def test_connection_lost_mid_transfer_is_a_failure_with_a_hint(root, fake_device):
    FakeService.behaviour = "lost"
    outcome, _ = run(BackupRequest(UDID, root, route=device.ROUTE_WIFI))
    assert not outcome.ok and not outcome.retry_later and outcome.route == "Network"
    assert "connection to the device was lost" in outcome.message
    assert "ConnectionResetError" in outcome.details and outcome.recovery == backup_job.RECOVER_RETRY


def test_success_without_metadata_is_not_reported_as_success(root, fake_device):
    FakeService.behaviour = "no-metadata"
    outcome, _ = run(BackupRequest(UDID, root))
    assert not outcome.ok and outcome.title == "Backup Metadata Incomplete"
    assert (root / UDID / "partial-data").exists()  # kept: the transfer itself finished, so someone should look


def test_failed_first_backup_cleans_up_after_itself(root, fake_device):
    # Otherwise the half-written folder blocks every later scheduled run until cleared by hand.
    FakeService.behaviour = "lost"
    outcome, events = run(BackupRequest(UDID, root, route=device.ROUTE_WIFI))
    assert not outcome.ok and not (root / UDID).exists()
    assert events[-1] == {"event": "status", "text": "Removed the unfinished backup folder."}
    FakeService.behaviour = "ok"
    assert run(BackupRequest(UDID, root, route=device.ROUTE_WIFI))[0].ok


def test_failed_incremental_backup_never_deletes_the_existing_backup(root, fake_device, make_backup):
    make_backup(payload_bytes=500)
    FakeService.behaviour = "lost"
    outcome, _ = run(BackupRequest(UDID, root))
    assert not outcome.ok
    assert backups.has_existing_backup(UDID, root) and (root / UDID / "00" / "00demo").exists()


def test_a_folder_that_was_already_incomplete_is_never_auto_deleted(root, fake_device):
    folder = root / UDID
    folder.mkdir()
    (folder / "Status.plist").write_bytes(b"x")
    outcome, _ = run(BackupRequest(UDID, root))
    assert outcome.title == "Incomplete Backup Found" and (folder / "Status.plist").exists()


def test_silent_device_is_stopped_by_the_stall_watchdog(root, fake_device, monkeypatch):
    FakeService.behaviour = "silent"
    real_wait = asyncio.wait

    async def quick_wait(tasks, timeout=None):
        return await real_wait(tasks, timeout=0.05)

    monkeypatch.setattr(backup_job.asyncio, "wait", quick_wait)
    outcome, _ = run(BackupRequest(UDID, root, stall_timeout=0.1))
    assert not outcome.ok and outcome.title == "Backup Stopped" and "passcode" in outcome.message


def test_a_different_device_answering_is_refused(root, fake_device):
    fake_device["answers_as"] = "00008112-000F1E2D3C4B5A69"
    outcome, _ = run(BackupRequest(UDID, root))
    assert not outcome.ok and "answered" in outcome.message and FakeService.calls == []
    assert list(root.iterdir()) == []


def test_one_backup_per_device_at_a_time(root, fake_device):
    with store.file_lock(backup_job.device_lock_path(UDID)):
        outcome, _ = run(BackupRequest(UDID, root))
    assert outcome.title == "Backup Already Running" and fake_device["opened"] == []
    assert outcome.retry_later  # a schedule stays due and tries again at its next check
    assert run(BackupRequest(UDID, root))[0].ok  # the lock is released afterwards


def test_cancelling_reports_cancelled(root, fake_device):
    FakeService.behaviour = "silent"

    async def main():
        task = asyncio.ensure_future(backup_job.run_backup(BackupRequest(UDID, root), lambda e: None))
        await asyncio.sleep(0.05)
        task.cancel()
        return await task

    outcome = asyncio.run(main())
    assert outcome.cancelled and outcome.exit_code == backup_job.EXIT_CANCELLED
    assert not (root / UDID).exists()  # a cancelled first backup leaves no half-written folder
    FakeService.behaviour = "ok"
    assert run(BackupRequest(UDID, root))[0].ok  # the device lock was released by the cancelled run


def test_outcome_survives_the_json_pipe():
    outcome = backup_job.BackupOutcome(ok=False, title="T", message="first\nsecond", details="d", retry_later=True)
    line = json.dumps({"event": "result", **outcome.to_dict(), "unknown_future_field": 1})
    parsed = backup_job.BackupOutcome.from_dict(backup_job.parse_event(line))
    assert parsed == outcome and parsed.summary == "first"
    assert backup_job.parse_event("Traceback (most recent call last):") is None
    assert backup_job.parse_event(b'{"no_event": 1}') is None
    assert backup_job.parse_event("{broken") is None


def test_spawned_backup_process_end_to_end(root):
    # A real child process, no device: it must come back with a parsed, sensible outcome.
    events: list[dict] = []
    outcome = asyncio.run(backup_job.spawn_backup(BackupRequest(UDID, root, route=device.ROUTE_WIFI), events.append))
    assert not outcome.ok and outcome.udid == UDID
    assert any(e["event"] == "status" for e in events)
    assert not (root / UDID).exists()


def test_cancelling_a_spawned_backup_stops_the_child(root, monkeypatch):
    sleeper = [sys.executable, "-c", "import time; print('{\"event\": \"status\", \"text\": \"hi\"}', flush=True); time.sleep(600)"]
    monkeypatch.setattr(backup_job, "backup_command", lambda request: sleeper)

    async def main():
        started = asyncio.Event()
        task = asyncio.ensure_future(backup_job.spawn_backup(BackupRequest(UDID, root), lambda e: started.set()))
        await asyncio.wait_for(started.wait(), 20)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(main(), 30))


def test_child_that_dies_without_a_result_is_a_failure(root, monkeypatch):
    monkeypatch.setattr(backup_job, "backup_command", lambda request: [sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"])
    outcome = asyncio.run(backup_job.spawn_backup(BackupRequest(UDID, root)))
    assert not outcome.ok and "ended unexpectedly" in outcome.message and "boom" in outcome.details
