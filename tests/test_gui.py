from __future__ import annotations

import json
import os
import sys
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PHOSPHOR_DEMO_STEP_SECONDS", "0.03")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from phosphor_linux import backup_job, backups, schedule, settings, systemd  # noqa: E402
from phosphor_linux.gui import controller as ctl  # noqa: E402
from phosphor_linux.gui.backend import DemoBackend  # noqa: E402
from phosphor_linux.gui.main_window import PAGE_BACKUPS, PAGE_SCHEDULE, PAGE_SETTINGS, MainWindow  # noqa: E402
from phosphor_linux.models import NETWORK  # noqa: E402

SAM = "00008140-001A2B3C4D5E6F70"
IPAD = "00008112-000F1E2D3C4B5A69"
WORK = "00008130-00112233445566AA"


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication(["test"])


def wait_until(app, condition, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting for the window to get there")


@pytest.fixture
def window(app, root, monkeypatch):
    settings.save(settings.Settings(backup_dir=str(root), notifications=False))
    off = systemd.TimerStatus(available=False, detail="No systemd user session was found.")
    monkeypatch.setattr(systemd, "status", lambda: off)
    monkeypatch.setattr(systemd, "sync", lambda wanted: off)
    # Any dialog that would block the test is answered "Yes" and remembered.
    shown: list[tuple[str, str]] = []
    for name in ("question", "information", "warning"):
        monkeypatch.setattr(QMessageBox, name, lambda parent, title, text, *a, **k: shown.append((title, text)) or QMessageBox.Yes)
    win = MainWindow(DemoBackend())
    win.dialogs = shown
    win.show()
    wait_until(app, lambda: win.monitor.scanned_once and len(win.devices_page.cards) == 3
               and all(card.isVisible() for card in win.devices_page.cards.values()))
    yield win
    win.close()
    app.processEvents()


def finished(win, udid, state=None):
    def check() -> bool:
        activity = win.controller.activity(udid)
        return activity is not None and not activity.active and (state is None or activity.state == state)

    return check


def test_devices_are_listed_with_the_right_controls(app, window):
    cards = window.devices_page.cards
    sam, ipad, work = cards[SAM], cards[IPAD], cards[WORK]
    assert sam.name.text() == "Sam’s iPhone" and "iPhone 16" in sam.subtitle.text()
    assert sam.backup_button.isVisible() and sam.wifi_check.isChecked() and not sam.trust_button.isVisible()
    assert [a.text() for a in sam.backup_menu.actions() if a.text()] == [
        "First Backup (Full) over USB (Fastest)", "First Backup (Full) over Wi-Fi",
    ]
    assert [a.text() for a in ipad.backup_menu.actions() if a.text()] == ["First Backup (Full) over Wi-Fi"]
    # An untrusted device offers only Trust.
    assert work.trust_button.isVisible() and not work.backup_button.isVisible() and "not trusted" in work.note.text()


def test_backing_up_over_wifi_from_start_to_finish(app, window, root):
    window.devices_page.cards[IPAD].backup_button.click()
    activity = window.controller.activity(IPAD)
    assert activity.request.route == "wifi" and activity.request.mode == backup_job.MODE_AUTO
    wait_until(app, lambda: activity.percent > 0)
    assert window.monitor.pause_wifi  # discovery leaves the device alone while it is being backed up
    assert window.activity_frame.isVisible() and not window.devices_page.cards[IPAD].backup_button.isEnabled()
    wait_until(app, finished(window, IPAD, ctl.COMPLETED))
    wait_until(app, lambda: window.backup_for(IPAD) is not None)
    assert backups.has_existing_backup(IPAD, root)
    assert not window.monitor.pause_wifi
    wait_until(app, lambda: window.devices_page.cards[IPAD].backup_line.text().startswith("Last backup: just now"))
    wait_until(app, lambda: "Incremental Backup over Wi-Fi" in [a.text() for a in window.devices_page.cards[IPAD].backup_menu.actions()])


def test_a_second_request_for_the_same_device_is_refused(app, window):
    window.start_backup(IPAD, "auto", "wifi")
    window.start_backup(IPAD, "auto", "wifi")
    assert window.dialogs[-1][0] == "Backup Running"
    wait_until(app, finished(window, IPAD))


def test_cancel_stops_the_backup(app, window, root):
    window.start_backup(IPAD, "full", "wifi")
    wait_until(app, lambda: window.controller.activity(IPAD).percent > 0)
    window.controller.cancel(IPAD)
    wait_until(app, finished(window, IPAD, ctl.CANCELLED))
    assert not backups.has_existing_backup(IPAD, root)
    assert window.dialogs == []  # cancelling is not an error


def test_third_backup_waits_in_the_queue(app, window):
    window.controller._queue.max_concurrent = 1
    window.start_backup(SAM, "auto", "usb")
    window.start_backup(IPAD, "auto", "wifi")
    assert window.controller.activity(SAM).state == ctl.RUNNING
    assert window.controller.activity(IPAD).state == ctl.QUEUED
    wait_until(app, finished(window, SAM, ctl.COMPLETED))
    wait_until(app, finished(window, IPAD, ctl.COMPLETED))


def test_failure_offers_the_matching_recovery(app, window, monkeypatch):
    failure = backup_job.BackupOutcome(
        ok=False, title="Incomplete Backup Found", message="A previous backup did not finish.",
        recovery=backup_job.RECOVER_DELETE_INCOMPLETE, udid=IPAD,
    )
    script = f"print({json.dumps(json.dumps({'event': 'result', **failure.to_dict()}))})"
    monkeypatch.setattr(window.backend, "backup_command", lambda request: [sys.executable, "-c", script])
    seen = []
    monkeypatch.setattr(window, "_show_failure", seen.append)
    window.start_backup(IPAD, "auto", "wifi")
    wait_until(app, finished(window, IPAD, ctl.FAILED))
    assert seen and seen[0].outcome == failure


def test_a_crashing_backup_process_is_reported_not_swallowed(app, window, monkeypatch):
    monkeypatch.setattr(window.backend, "backup_command", lambda request: [sys.executable, "-c", "raise SystemExit('kaboom')"])
    seen = []
    monkeypatch.setattr(window, "_show_failure", seen.append)
    window.start_backup(IPAD, "auto", "wifi")
    wait_until(app, finished(window, IPAD, ctl.FAILED))
    assert "ended unexpectedly" in seen[0].outcome.message and "kaboom" in seen[0].outcome.details


def test_trusting_and_switching_wifi_on(app, window):
    card = window.devices_page.cards[WORK]
    card.trust_button.click()
    assert "tap Trust" in card.note.text() and not card.trust_button.isEnabled()
    wait_until(app, lambda: window.monitor.find(WORK).paired and card.backup_button.isVisible())
    assert not card.wifi_check.isChecked() and card.wifi_check.isEnabled()

    card.wifi_check.click()
    wait_until(app, lambda: window.monitor.find(WORK).wifi_enabled is True and NETWORK in window.monitor.find(WORK).transports)
    assert window.dialogs[-1][0] == "Wi-Fi Backups Are On"
    wait_until(app, lambda: card.wifi_check.isChecked() and card.wifi_check.isEnabled())


def test_schedule_page_saves_and_runs(app, window, root):
    window.show_schedule_for(IPAD)
    page = window.schedule_page
    assert window.nav.currentRow() == PAGE_SCHEDULE and page.selected_udid() == IPAD
    assert not page.enabled.isChecked() and schedule.get(IPAD) is None

    page.hour.setCurrentIndex(21)
    page.minute.setCurrentIndex(page.minute.findData(30))
    page.enabled.click()
    stored = schedule.get(IPAD)
    assert stored.enabled and (stored.preferred_hour, stored.preferred_minute) == (21, 30)
    assert stored.target_name == "Kitchen iPad" and stored.wifi_only and stored.next_run is not None
    wait_until(app, lambda: "window open" in page.timer_line.text())  # no systemd in this test

    page.run_button.click()
    assert window.controller.activity(IPAD).request.route == "wifi"
    wait_until(app, finished(window, IPAD, ctl.COMPLETED))
    wait_until(app, lambda: (schedule.get(IPAD).last_result or "") == "Completed")
    assert backups.has_existing_backup(IPAD, root)
    assert any("backup completed" in entry.message for entry in schedule.read_log())

    page._remove()
    assert schedule.get(IPAD) is None


def test_backups_page_lists_measures_and_deletes(app, window, root, make_backup, monkeypatch):
    monkeypatch.setattr(backups.shutil, "which", lambda _name: None)
    make_backup(SAM, name="Sam’s iPhone", hours_ago=5, payload_bytes=4096)
    (root / WORK).mkdir()
    (root / WORK / "Manifest.plist").write_bytes(b"")
    window.nav.setCurrentRow(PAGE_BACKUPS)
    page = window.backups_page
    window.reload_backups()
    wait_until(app, lambda: page.tree.topLevelItemCount() == 2 and page.tree.topLevelItem(0).text(4).endswith("KB"))
    assert page.tree.topLevelItem(0).text(0) == "Sam’s iPhone"
    assert page.tree.topLevelItem(1).text(0).startswith("Incomplete backup")

    page.tree.setCurrentItem(page.tree.topLevelItem(1))
    assert page.clean_button.isVisible() and not page.delete_button.isVisible()
    page.clean_button.click()
    wait_until(app, lambda: page.tree.topLevelItemCount() == 1)
    assert not (root / WORK).exists()

    page.tree.setCurrentItem(page.tree.topLevelItem(0))
    page.delete_button.click()
    wait_until(app, lambda: page.tree.topLevelItemCount() == 0 and page.empty.isVisible())
    assert not (root / SAM).exists()


def test_settings_page_shows_and_changes_the_folder(app, window, root, sandbox):
    window.nav.setCurrentRow(PAGE_SETTINGS)
    page = window.settings_page
    assert page.folder.text() == str(root) and page.reset.isEnabled()
    wait_until(app, lambda: page.checks.count() == 2 and page.checks.item(0).text().startswith("✓  Demo mode"))
    page._set_folder(None)
    assert settings.load().backup_dir is None
    assert page.folder.text() == str(settings.load().active_backup_dir) and not page.reset.isEnabled()
    page.stall.setCurrentIndex(page.stall.findData(0))
    page._save()
    assert settings.load().stall_timeout_minutes == 0


def test_encryption_dialog_checks_what_was_typed(app):
    from phosphor_linux.gui.devices_page import EncryptionDialog

    turning_on = EncryptionDialog("Sam’s iPhone", False)
    turning_on._accept()
    assert turning_on.error.text() == "Enter a password." and turning_on.result() == 0
    turning_on.new_edit.setText("hunter2")
    turning_on.repeat_edit.setText("hunter3")
    turning_on._accept()
    assert "do not match" in turning_on.error.text()
    turning_on.repeat_edit.setText("hunter2")
    turning_on._accept()
    assert turning_on.result() == 1 and (turning_on.old, turning_on.new) == ("", "hunter2")

    turning_off = EncryptionDialog("Sam’s iPhone", True)
    turning_off._accept()
    assert turning_off.error.text() == "Enter the current password."
    turning_off.old_edit.setText("hunter2")
    turning_off._accept()  # new password left empty: turn encryption off
    assert turning_off.result() == 1 and (turning_off.old, turning_off.new) == ("hunter2", "")


def test_closing_with_a_backup_running_asks_first_and_then_stops_it(app, root, monkeypatch):
    settings.save(settings.Settings(backup_dir=str(root), notifications=False))
    off = systemd.TimerStatus(available=False)
    monkeypatch.setattr(systemd, "status", lambda: off)
    monkeypatch.setattr(systemd, "sync", lambda wanted: off)
    answers = [QMessageBox.No, QMessageBox.Yes]
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: answers.pop(0))
    win = MainWindow(DemoBackend())
    win.show()
    wait_until(app, lambda: len(win.devices_page.cards) == 3)
    win.start_backup(IPAD, "full", "wifi")
    wait_until(app, lambda: win.controller.activity(IPAD).percent > 0)
    assert not win.close() and win.controller.is_active(IPAD)  # "No": keep going
    assert win.close()  # "Yes": the backup process is stopped before the window goes
    assert not win.controller._processes
    assert not backups.has_existing_backup(IPAD, root)


def test_this_pyside_build_keeps_its_reference_counts(app):
    """PySide6 6.12.0 on Python < 3.12 loses a reference to None or True on every call that returns
    one, and eventually aborts the interpreter. The window refuses to start on such a build; this
    test says so loudly if the test environment itself has one."""
    from phosphor_linux.gui import events

    assert not events.binding_loses_references(), (
        "this PySide6 build is faulty on this Python; install 'PySide6-Essentials>=6.8,<6.12'"
    )


def test_notifications_reach_every_subscriber_in_order(app):
    from phosphor_linux.gui.bridge import AsyncBridge
    from phosphor_linux.gui.events import Callbacks

    calls = Callbacks()
    seen: list = []
    calls.connect(lambda value: seen.append(("first", value)))
    calls.connect(lambda value: seen.append(("second", value)))
    calls.emit(7)
    assert seen == [("first", 7), ("second", 7)]

    bridge = AsyncBridge()
    results: list = []
    errors: list = []
    for index in range(300):
        bridge.call(lambda index=index: index, results.append)
    bridge.call(lambda: 1 / 0, results.append, errors.append)
    wait_until(app, lambda: len(results) == 300 and len(errors) == 1)
    assert sorted(results) == list(range(300)) and isinstance(errors[0], ZeroDivisionError)
    bridge.shutdown()
    late = bridge.call(lambda: results.append("after shutdown"))
    assert late.cancelled() and "after shutdown" not in results


def test_pairing_without_a_cable_from_the_window(app, window):
    from phosphor_linux import device as dev
    from phosphor_linux.gui.devices_page import WirelessPairDialog

    assert [a.text() for a in window.devices_page.add_button.menu().actions()] == [
        "Import Trust From Another Computer…", "Pair Without a Cable (iOS 27+)…",
    ]
    dialog = WirelessPairDialog(window, window)
    dialog.show()
    assert dialog.code.text() == "Waiting for the device…"
    wait_until(app, lambda: dialog.code.text() == "4 8 2 9 1 3")
    wait_until(app, lambda: dialog.result() == 1)
    assert dialog.paired.name == "Guest iPad" and dialog.paired.via == dev.VIA_REMOTEPAIRING
    window.monitor.refresh()
    wait_until(app, lambda: dialog.paired.udid in window.devices_page.cards
               and window.devices_page.cards[dialog.paired.udid].isVisible())
    card = window.devices_page.cards[dialog.paired.udid]
    # Paired without a cable: it backs up over Wi-Fi and has no Wi-Fi switch to offer.
    assert card.backup_button.isVisible() and not card.wifi_check.isVisible()
    assert [a.text() for a in card.backup_menu.actions() if a.text()] == ["First Backup (Full) over Wi-Fi"]


def test_closing_the_pairing_dialog_stops_the_pairing(app, window):
    from phosphor_linux.gui.devices_page import WirelessPairDialog

    dialog = WirelessPairDialog(window, window)
    dialog.show()
    dialog.reject()
    assert dialog._future.cancelled() or dialog._future.done()
    before = len(window.backend._devices)
    end = time.monotonic() + 4.0
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
    assert len(window.backend._devices) == before and dialog.paired is None


def test_importing_trust_from_the_window(app, window, sandbox, monkeypatch):
    from PySide6.QtWidgets import QFileDialog, QInputDialog

    record = sandbox / "00008120-000B2C3D4E5F6A71.plist"
    record.write_bytes(b"pretend pair record")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(record), ""))
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("10.0.5.20", True))
    window.devices_page._import_trust()
    wait_until(app, lambda: bool(window.dialogs) and window.dialogs[-1][0] == "Trust Imported")
    wait_until(app, lambda: "00008120-000B2C3D4E5F6A71" in window.devices_page.cards)
    assert window.monitor.find("00008120-000B2C3D4E5F6A71").address == "10.0.5.20"
