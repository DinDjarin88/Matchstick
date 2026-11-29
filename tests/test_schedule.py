from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from phosphor_linux import device, schedule, settings
from phosphor_linux.backup_job import BackupOutcome, MODE_AUTO, MODE_FULL
from phosphor_linux.models import NETWORK, USB, Device
from phosphor_linux.schedule import Schedule

from conftest import OTHER, UDID


def local(year, month, day, hour=0, minute=0) -> dt.datetime:
    return dt.datetime(year, month, day, hour, minute).astimezone()


def plan(**kw) -> Schedule:
    kw.setdefault("enabled", True)
    return Schedule(target_udid=UDID, target_name="Sam's iPhone", **kw)


# -- next-run arithmetic (ported from upstream's nextRunDate) -------------------


def test_disabled_schedule_has_no_next_run():
    assert schedule.next_run_date(plan(enabled=False), local(2026, 3, 10, 12)) is None


def test_first_daily_run_is_today_when_the_time_is_still_ahead():
    result = schedule.next_run_date(plan(preferred_hour=21, preferred_minute=30), local(2026, 3, 10, 12))
    assert result == local(2026, 3, 10, 21, 30)


def test_first_daily_run_is_tomorrow_when_the_time_has_passed():
    result = schedule.next_run_date(plan(preferred_hour=2), local(2026, 3, 10, 12))
    assert result == local(2026, 3, 11, 2, 0)


def test_daily_after_a_run_is_the_next_day_at_the_preferred_time():
    ran = schedule.format_date(local(2026, 3, 10, 9, 17))  # ran late, at 09:17
    result = schedule.next_run_date(plan(preferred_hour=2, last_run=ran), local(2026, 3, 10, 9, 20))
    assert result == local(2026, 3, 11, 2, 0)


def test_weekly_and_biweekly():
    ran = schedule.format_date(local(2026, 3, 10, 2, 5))
    now = local(2026, 3, 10, 3)
    assert schedule.next_run_date(plan(frequency=schedule.WEEKLY, last_run=ran), now) == local(2026, 3, 17, 2)
    assert schedule.next_run_date(plan(frequency=schedule.BIWEEKLY, last_run=ran), now) == local(2026, 3, 24, 2)


def test_monthly_clamps_to_the_end_of_a_short_month():
    ran = schedule.format_date(local(2026, 1, 31, 2, 5))
    result = schedule.next_run_date(plan(frequency=schedule.MONTHLY, last_run=ran), local(2026, 1, 31, 3))
    assert result == local(2026, 2, 28, 2)


def test_hourly_uses_only_the_minute():
    now = local(2026, 3, 10, 12, 40)
    assert schedule.next_run_date(plan(frequency=schedule.HOURLY, preferred_minute=15), now) == local(2026, 3, 10, 13, 15)
    assert schedule.next_run_date(plan(frequency=schedule.HOURLY, preferred_minute=50), now) == local(2026, 3, 10, 12, 50)


def test_a_long_gap_catches_up_to_the_future_not_the_past():
    ran = schedule.format_date(local(2026, 1, 1, 2))
    result = schedule.next_run_date(plan(last_run=ran), local(2026, 3, 10, 12))
    assert result == local(2026, 3, 11, 2)


# -- storage -----------------------------------------------------------------


def test_configure_creates_edits_and_removes():
    created = schedule.configure(UDID, "Sam's iPhone", enabled=True, frequency=schedule.WEEKLY, preferred_hour=21)
    assert created.enabled and created.next_run_date is not None and created.wifi_only
    assert [s.target_udid for s in schedule.load()] == [UDID]

    edited = schedule.configure(UDID, enabled=False)
    assert edited.next_run is None and edited.frequency == schedule.WEEKLY and edited.target_name == "Sam's iPhone"
    assert not schedule.any_enabled()

    with pytest.raises(ValueError):
        schedule.configure(UDID, frequency="fortnightly")
    with pytest.raises(ValueError):
        schedule.configure(UDID, last_result="hacked")

    assert schedule.remove(UDID) and not schedule.remove(UDID)
    assert schedule.load() == []


def test_update_does_not_resurrect_a_removed_schedule():
    schedule.configure(UDID, "x", enabled=True)
    schedule.remove(UDID)
    assert schedule.update(UDID, lambda s: setattr(s, "last_result", "late write")) is None
    assert schedule.load() == []


def test_two_writers_keep_each_others_fields():
    # The settings page edits the time while a finished run records its result.
    schedule.configure(UDID, "x", enabled=True, preferred_hour=2)
    schedule.update(UDID, lambda s: setattr(s, "last_result", "Completed"))
    schedule.configure(UDID, preferred_hour=22)
    stored = schedule.get(UDID)
    assert stored.last_result == "Completed" and stored.preferred_hour == 22


def test_damaged_schedule_file_is_treated_as_empty(sandbox):
    from phosphor_linux import paths

    paths.schedules_file().parent.mkdir(parents=True, exist_ok=True)
    paths.schedules_file().write_text("{not json")
    assert schedule.load() == []
    paths.schedules_file().write_text('[{"target_udid": "A", "frequency": "bogus", "preferred_hour": 99}, 7, {}]')
    loaded = schedule.load()
    assert len(loaded) == 1 and loaded[0].frequency == schedule.DAILY and loaded[0].preferred_hour == 23


def test_log_is_capped_and_newest_first():
    for index in range(schedule.LOG_LIMIT + 5):
        schedule.add_log(f"entry {index}", ok=index % 2 == 0)
    entries = schedule.read_log()
    assert len(entries) == schedule.LOG_LIMIT and entries[0].message == f"entry {schedule.LOG_LIMIT + 4}"
    schedule.clear_log()
    assert schedule.read_log() == []


# -- the scheduler pass --------------------------------------------------------


def make_due(udid=UDID, name="Sam's iPhone", **kw) -> None:
    schedule.configure(udid, name, enabled=True, **kw)
    past = schedule.format_date(schedule.now_local() - dt.timedelta(minutes=10))
    schedule.update(udid, lambda s: setattr(s, "next_run", past))


def discovery_of(*devices: Device):
    async def discover() -> device.Discovery:
        return device.Discovery(devices=list(devices))

    return discover


def wifi_device(udid=UDID) -> Device:
    return Device(udid=udid, connection=NETWORK, via="mobdev2", paired=True, transports=[NETWORK])


def usb_device(udid=UDID) -> Device:
    return Device(udid=udid, connection=USB, paired=True, transports=[USB])


class Runner:
    def __init__(self, outcome: BackupOutcome) -> None:
        self.outcome, self.requests = outcome, []

    async def __call__(self, request):
        self.requests.append(request)
        return self.outcome


OK = BackupOutcome(ok=True, title="Backup Complete", message="Backup complete")


def test_nothing_runs_before_its_time():
    schedule.configure(UDID, "x", enabled=True)
    runner = Runner(OK)
    assert asyncio.run(schedule.tick(runner=runner, discoverer=discovery_of(wifi_device()))) == []
    assert runner.requests == []


def test_due_device_on_wifi_is_backed_up_and_rescheduled():
    make_due()
    runner = Runner(OK)
    results = asyncio.run(schedule.tick(runner=runner, discoverer=discovery_of(wifi_device())))
    assert len(results) == 1 and results[0][1].ok
    request = runner.requests[0]
    assert request.udid == UDID and request.route == device.ROUTE_WIFI and request.mode == MODE_AUTO
    assert request.root == settings.load().active_backup_dir

    stored = schedule.get(UDID)
    assert stored.last_result == "Completed" and stored.last_run is not None
    assert stored.next_run_date > schedule.now_local()
    assert [e.message for e in schedule.read_log()][0].endswith("backup completed")


def test_absent_device_stays_due_and_is_logged_once():
    make_due()
    runner = Runner(OK)
    for _ in range(3):  # three five-minute checks with the phone out of the house
        assert asyncio.run(schedule.tick(runner=runner, discoverer=discovery_of())) == []
    stored = schedule.get(UDID)
    assert runner.requests == []
    assert stored.last_run is None and stored.next_run_date < schedule.now_local()  # still due
    assert stored.last_result.startswith("Waiting to retry")
    assert len(schedule.read_log()) == 1

    # The phone comes home: the very next check backs it up.
    asyncio.run(schedule.tick(runner=runner, discoverer=discovery_of(wifi_device())))
    assert len(runner.requests) == 1 and schedule.get(UDID).last_result == "Completed"


def test_wifi_only_schedule_ignores_a_device_that_is_only_on_usb():
    make_due()
    runner = Runner(OK)
    asyncio.run(schedule.tick(runner=runner, discoverer=discovery_of(usb_device())))
    assert runner.requests == []
    assert "Wi-Fi" in schedule.get(UDID).last_result


def test_any_connection_schedule_uses_usb_and_always_full_when_asked():
    make_due(wifi_only=False, incremental_only=False)
    runner = Runner(OK)
    asyncio.run(schedule.tick(runner=runner, discoverer=discovery_of(usb_device())))
    assert runner.requests[0].route == device.ROUTE_AUTO and runner.requests[0].mode == MODE_FULL


def test_device_that_vanishes_between_discovery_and_backup_stays_due():
    make_due()
    gone = BackupOutcome(ok=False, title="Device Not Available", message="not reachable", retry_later=True)
    asyncio.run(schedule.tick(runner=Runner(gone), discoverer=discovery_of(wifi_device())))
    stored = schedule.get(UDID)
    assert stored.last_run is None and stored.next_run_date < schedule.now_local()
    assert stored.last_result.startswith("Waiting to retry")


def test_a_real_failure_is_recorded_and_waits_for_the_next_slot():
    make_due()
    failed = BackupOutcome(ok=False, title="Backup Failed", message="The connection to the device was lost.\nmore")
    asyncio.run(schedule.tick(runner=Runner(failed), discoverer=discovery_of(wifi_device())))
    stored = schedule.get(UDID)
    assert stored.last_result == "The connection to the device was lost."
    assert stored.next_run_date > schedule.now_local()
    assert schedule.read_log()[0].ok is False


def test_only_due_devices_run_and_each_keeps_its_own_result():
    make_due(UDID)
    make_due(OTHER, name="Kitchen iPad")
    schedule.configure("THIRD", "Not due", enabled=True)
    runner = Runner(OK)
    results = asyncio.run(schedule.tick(runner=runner, discoverer=discovery_of(wifi_device(UDID))))
    assert [s.target_udid for s, _ in results] == [UDID]
    assert schedule.get(UDID).last_result == "Completed"
    assert schedule.get(OTHER).last_result.startswith("Waiting to retry")
    assert schedule.get("THIRD").last_result is None


def test_a_schedule_edited_during_its_run_keeps_the_edit():
    make_due()

    async def runner(request):
        schedule.configure(UDID, preferred_hour=23, preferred_minute=45)  # the person changes the time mid-run
        return OK

    asyncio.run(schedule.tick(runner=runner, discoverer=discovery_of(wifi_device())))
    stored = schedule.get(UDID)
    assert (stored.preferred_hour, stored.preferred_minute) == (23, 45)
    assert stored.next_run_date.hour == 23 and stored.next_run_date.minute == 45
    assert stored.last_result == "Completed"


def test_a_second_pass_does_nothing_while_one_is_running():
    make_due()
    seen = []

    async def slow_runner(request):
        seen.append(await schedule.tick(runner=Runner(OK), discoverer=discovery_of(wifi_device())))
        return OK

    asyncio.run(schedule.tick(runner=slow_runner, discoverer=discovery_of(wifi_device())))
    assert seen == [[]]


def test_discovery_blowing_up_is_a_wait_not_a_crash():
    make_due()

    async def broken():
        raise OSError("mdns exploded")

    assert asyncio.run(schedule.tick(runner=Runner(OK), discoverer=broken)) == []
    assert schedule.get(UDID).last_result.startswith("Waiting to retry")
