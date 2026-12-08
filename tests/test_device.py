from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest

from matchstick import device, known_devices, queueing
from matchstick.models import NETWORK, USB, Device

from conftest import OTHER, UDID


# -- pure helpers ----------------------------------------------------------------


def test_connection_type_is_normalised_without_inventing_a_route():
    assert device.normalize_connection_type("USB", "x") == USB
    assert device.normalize_connection_type("1", "x") == USB
    assert device.normalize_connection_type("Network", "x") == NETWORK
    assert device.normalize_connection_type("wifi", "x") == NETWORK
    assert device.normalize_connection_type("2", "x") == NETWORK
    assert device.normalize_connection_type(None, "Unknown") == "Unknown"
    assert device.normalize_connection_type("bluetooth?", "Unknown") == "Unknown"


def test_udids_get_one_spelling():
    assert device.canonical_udid("00008140001A2B3C4D5E6F70") == "00008140-001A2B3C4D5E6F70"
    assert device.canonical_udid("00008140-001A2B3C4D5E6F70") == "00008140-001A2B3C4D5E6F70"
    old_style = "a" * 40
    assert device.canonical_udid(old_style) == old_style  # 40-digit UDIDs never had a dash
    assert device.canonical_udid("not-a-udid-but-24-chars!") == "not-a-udid-but-24-chars!"


def test_udids_compare_without_the_dash():
    assert device.same_udid("00008140-001A2B3C4D5E6F70", "00008140001a2b3c4d5e6f70")
    assert not device.same_udid(UDID, OTHER)


def test_merge_prefers_usb_and_remembers_the_wifi_route():
    usb = Device(udid=UDID, connection=USB, name="Sam's iPhone", paired=True, wifi_enabled=None, transports=[USB])
    wifi = Device(udid=UDID.replace("-", ""), connection=NETWORK, via="mobdev2", address="192.168.1.42",
                  paired=True, wifi_enabled=True, transports=[NETWORK])
    only_wifi = Device(udid=OTHER, connection=NETWORK, via="mobdev2", name="Kitchen iPad", paired=True, transports=[NETWORK])
    merged = device.merge_devices([usb], [wifi, only_wifi])
    assert [d.udid for d in merged] == [UDID, OTHER]
    first = merged[0]
    assert first.connection == USB and first.on_usb and first.on_wifi
    assert first.address == "192.168.1.42" and first.wifi_enabled is True
    assert merged[1].is_wifi and not merged[1].on_usb


def test_errors_are_explained_in_plain_words():
    from pymobiledevice3 import exceptions as px

    cases = [
        (px.ConnectionFailedToUsbmuxdError(), "usbmuxd", False),
        (px.PairingDialogResponsePendingError(), "tap Trust", False),
        (px.UserDeniedPairingError(), "declined", False),
        (px.PasswordRequiredError(), "locked", True),
        (px.NotPairedError(), "not trusted", False),
        (px.NoDeviceConnectedError(), "not reachable", True),
        (px.ConnectionTerminatedError(), "connection to the device was lost", True),
        (ConnectionResetError(), "connection to the device was lost", True),
        (asyncio.TimeoutError(), "stopped responding", True),
        (OSError(97, "Address family not supported by protocol"), "IPv6", False),
    ]
    for exc, fragment, retry in cases:
        message, retry_later = device.describe_exception(exc)
        assert fragment in message, (type(exc).__name__, message)
        assert retry_later is retry, type(exc).__name__
    assert device.describe_exception(ValueError("odd"))[0] == "odd"
    assert device.describe_exception(ValueError())[0] == "ValueError"


# -- discovery against a fake usbmuxd -----------------------------------------------


def fake_mux(serial: str, connection_type: str):
    return SimpleNamespace(serial=serial, connection_type=connection_type, is_usb=connection_type == "USB")


def test_usbmux_listing_collapses_one_device_seen_on_two_routes(monkeypatch):
    async def list_devices(**_kw):
        # An older usbmuxd reports the same device without the dash on one of its routes.
        return [fake_mux(UDID.replace("-", ""), "Network"), fake_mux(UDID, "USB"), fake_mux(OTHER, "Network")]

    monkeypatch.setattr("pymobiledevice3.usbmux.list_devices", list_devices)
    devices = asyncio.run(device.list_usbmux())
    assert [(d.udid, d.connection, sorted(d.transports)) for d in devices] == [
        (UDID, USB, [NETWORK, USB]),
        (OTHER, NETWORK, [NETWORK]),
    ]


def test_discover_survives_usbmuxd_being_down_and_wifi_failing(monkeypatch):
    async def no_usbmuxd(**_kw):
        from pymobiledevice3.exceptions import ConnectionFailedToUsbmuxdError

        raise ConnectionFailedToUsbmuxdError()

    async def no_mdns(_timeout):
        raise OSError(97, "Address family not supported by protocol")

    monkeypatch.setattr("pymobiledevice3.usbmux.list_devices", no_usbmuxd)
    monkeypatch.setattr(device, "scan_wifi", no_mdns)
    result = asyncio.run(device.discover())
    assert result.devices == [] and not result.usbmux_ok
    assert "usbmuxd" in result.usbmux_error and "IPv6" in result.wifi_error and result.wifi_scanned


def test_discover_merges_both_routes_and_remembers_paired_devices(monkeypatch):
    async def list_devices(**_kw):
        return [fake_mux(UDID, "USB")]

    async def fill(target: Device) -> None:
        target.name, target.product_type, target.paired = "Sam's iPhone", "iPhone17,3", True

    async def wifi(_timeout):
        return [
            Device(udid=UDID, connection=NETWORK, via="mobdev2", address="192.168.1.42", paired=True, transports=[NETWORK]),
            Device(udid=OTHER, connection=NETWORK, via="mobdev2", name="Kitchen iPad", address="192.168.1.57",
                   paired=True, transports=[NETWORK]),
        ]

    monkeypatch.setattr("pymobiledevice3.usbmux.list_devices", list_devices)
    monkeypatch.setattr(device, "fill_details", fill)
    monkeypatch.setattr(device, "scan_wifi", wifi)
    result = asyncio.run(device.discover())
    assert [d.udid for d in result.devices] == [UDID, OTHER]
    assert result.find(UDID.replace("-", "")).on_wifi
    remembered = known_devices.load()
    assert remembered[UDID].address == "192.168.1.42" and remembered[UDID].name == "Sam's iPhone"
    assert remembered[OTHER].name == "Kitchen iPad"


# -- choosing a route ------------------------------------------------------------------


class FakeLockdown:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def routes(monkeypatch):
    available = {"usb": None, "net": None, "mobdev2": None, "tunnel": None}
    tried: list[str] = []
    closed: list[str] = []

    async def open_remotepairing(udid):
        tried.append("tunnel")
        if available["tunnel"] is None:
            return None

        async def close_tunnel() -> None:
            closed.append("tunnel")

        return available["tunnel"], close_tunnel

    async def trusted(udid):
        return True

    monkeypatch.setattr(device, "_open_remotepairing", open_remotepairing)
    monkeypatch.setattr(device, "has_trust", trusted)
    available["closed"] = closed

    async def open_usbmux(udid, connection_type):
        key = "usb" if connection_type == USB else "net"
        tried.append(key)
        return available[key]

    async def open_mobdev2(udid, timeout):
        tried.append("mobdev2")
        return available["mobdev2"]

    monkeypatch.setattr(device, "_open_usbmux", open_usbmux)
    monkeypatch.setattr(device, "_open_mobdev2", open_mobdev2)
    return available, tried


def open_with(route: str):
    async def main():
        async with device.open_lockdown(UDID, route) as (lockdown, used):
            return lockdown, used

    return asyncio.run(main())


def test_auto_route_prefers_the_cable(routes):
    available, tried = routes
    available["usb"], available["mobdev2"] = FakeLockdown(), FakeLockdown()
    lockdown, used = open_with(device.ROUTE_AUTO)
    assert used == USB and tried == ["usb"] and lockdown.closed


def test_auto_route_falls_back_to_wifi(routes):
    available, tried = routes
    available["mobdev2"] = FakeLockdown()
    lockdown, used = open_with(device.ROUTE_AUTO)
    assert used == NETWORK and tried == ["usb", "net", "mobdev2"] and lockdown.closed


def test_a_device_paired_without_a_cable_is_reached_through_its_tunnel(routes):
    available, tried = routes
    available["tunnel"] = FakeLockdown()
    provider, used = open_with(device.ROUTE_WIFI)
    assert used == NETWORK and tried == ["net", "mobdev2", "tunnel"]
    # The tunnel is torn down through its own closer, which also closes what rides on it.
    assert available["closed"] == ["tunnel"] and not provider.closed


def test_wifi_route_never_touches_usb(routes):
    available, tried = routes
    available["usb"], available["mobdev2"] = FakeLockdown(), FakeLockdown()
    _lockdown, used = open_with(device.ROUTE_WIFI)
    assert used == NETWORK and "usb" not in tried


def test_unreachable_device_raises_a_retry_later_error(routes):
    for route, fragment in ((device.ROUTE_USB, "USB"), (device.ROUTE_WIFI, "Wi-Fi"), (device.ROUTE_AUTO, "USB")):
        with pytest.raises(device.DeviceUnavailableError) as caught:
            open_with(route)
        assert caught.value.retry_later and fragment in caught.value.message


def test_wifi_with_no_trust_at_all_lists_the_ways_to_get_it(records):
    with pytest.raises(device.DeviceError) as caught:
        open_with(device.ROUTE_WIFI)
    message = caught.value.message
    assert "trust import" in message and "pair --wireless" in message and "tap Trust" in message
    assert not caught.value.retry_later  # waiting will not help; something has to be done once


def test_enabling_wifi_needs_the_cable(routes):
    with pytest.raises(device.DeviceUnavailableError) as caught:
        asyncio.run(device.set_wifi_connections(UDID, True))
    assert "cable" in caught.value.message
    assert routes[1] == ["usb"]  # it never tries to switch Wi-Fi on over Wi-Fi


# -- the pymobiledevice3 surface this app depends on -------------------------------------


def test_pymobiledevice3_still_has_the_api_we_call():
    """If an upgrade renames something, fail here with a clear message instead of mid-backup."""
    from pymobiledevice3 import bonjour, lockdown, pair_records, usbmux
    from pymobiledevice3.common import get_home_folder
    from pymobiledevice3.lockdown_service_provider import LockdownServiceProvider
    from pymobiledevice3.safe_paths import device_file_path
    from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service

    def has(function, *names):
        parameters = inspect.signature(function).parameters
        missing = [n for n in names if n not in parameters]
        assert not missing, f"{function.__qualname__} lost parameters {missing}"

    has(lockdown.create_using_usbmux, "serial", "connection_type", "autopair")
    has(lockdown.create_using_tcp, "hostname", "autopair", "pair_record", "keep_alive")
    has(lockdown.create_using_mobdev2, "hostname", "udid", "timeout")
    has(lockdown.get_mobdev2_lockdowns, "only_paired", "timeout")
    has(usbmux.select_device, "udid", "connection_type")
    has(Mobilebackup2Service.backup, "full", "backup_directory", "progress_callback")
    has(Mobilebackup2Service.change_password, "backup_directory", "old", "new")
    has(pair_records.get_preferred_pair_record, "identifier", "pairing_records_cache_folder")
    has(device_file_path, "root", "name", "suffix")
    for name in ("pair", "validate_pairing", "get_value", "close"):
        assert inspect.iscoroutinefunction(getattr(lockdown.LockdownClient, name)), name
    for name in ("set_enable_wifi_connections", "get_enable_wifi_connections"):
        assert inspect.iscoroutinefunction(getattr(LockdownServiceProvider, name)), name
    assert inspect.iscoroutinefunction(usbmux.list_devices)
    assert callable(get_home_folder) and callable(bonjour.probe_multicast) and callable(bonjour.is_multicast_blocked)
    assert inspect.isasyncgenfunction(lockdown.get_mobdev2_lockdowns)


# -- queue and grace cache (ported from upstream) ---------------------------------------


def test_queue_runs_two_at_a_time_one_per_device():
    queue = queueing.BackupJobQueue(max_concurrent=2)
    assert queue.enqueue("a") == queueing.STARTED
    assert queue.enqueue("a") == queueing.DUPLICATE
    assert queue.enqueue("b") == queueing.STARTED
    assert queue.enqueue("c") == queueing.QUEUED
    assert queue.enqueue("c") == queueing.DUPLICATE
    assert queue.enqueue("d") == queueing.QUEUED
    assert queue.cancel("d") == queueing.REMOVED_QUEUED
    assert queue.cancel("a") == queueing.CANCEL_RUNNING
    assert queue.cancel("zzz") == queueing.NOT_FOUND
    assert queue.finish("a") == "c" and queue.running == {"b", "c"}
    assert queue.finish("a") is None
    assert queue.finish("b") is None and queue.finish("c") is None and not queue.running
    assert queueing.BackupJobQueue(0).max_concurrent == 1


def test_grace_cache_keeps_a_device_for_one_missed_scan():
    cache = queueing.GraceCache[str](max_missed_scans=1)
    assert cache.merge([("a", "A"), ("b", "B")]) == ["A", "B"]
    assert cache.merge([("b", "B2")]) == ["A", "B2"]  # a missed one scan: still shown
    assert cache.merge([("b", "B3")]) == ["B3"]  # missed two: gone
    assert cache.merge([("a", "A")]) == ["B3", "A"]
    cache.remove(["b"])
    assert cache.merge([("a", "A")]) == ["A"]
    cache.reset()
    assert cache.merge([]) == []
    with pytest.raises(ValueError):
        queueing.GraceCache(max_missed_scans=-1)


# -- trust moved from another computer --------------------------------------------------

RECORD = {
    "HostID": "11111111-2222-3333-4444-555555555555", "SystemBUID": "AAAA", "HostCertificate": b"cert",
    "HostPrivateKey": b"key", "RootCertificate": b"root", "RootPrivateKey": b"rootkey",
    "DeviceCertificate": b"device", "EscrowBag": b"bag", "WiFiMACAddress": "aa:bb:cc:dd:ee:ff",
}


def run(coro):
    return asyncio.run(coro)


class FakeTcpLockdown(FakeLockdown):
    def __init__(self, udid=UDID, paired=True, hostname="192.168.1.42", record=None) -> None:
        super().__init__()
        self.udid, self.paired, self.hostname, self.pair_record = udid, paired, hostname, record or RECORD
        self.all_values = {"DeviceName": "Sam's iPhone", "ProductType": "iPhone17,3", "ProductVersion": "26.1"}


@pytest.fixture
def wifi(monkeypatch):
    """A fake network: which hosts answer, and whether Bonjour finds the device."""
    state = {"bonjour": False, "hosts": {}, "asked": []}

    async def create_using_mobdev2(hostname=None, udid=None, pair_records=None, timeout=3):
        state["asked"].append(hostname or "bonjour")
        if hostname is None:
            if not state["bonjour"]:
                from pymobiledevice3.exceptions import DeviceNotFoundError
                raise DeviceNotFoundError(udid, "not advertised")
            return FakeTcpLockdown(udid=udid)
        if hostname not in state["hosts"]:
            raise OSError("no route to host")
        answering = state["hosts"][hostname]
        if udid is not None and answering != udid:
            from pymobiledevice3.exceptions import DeviceNotFoundError
            raise DeviceNotFoundError(udid, "someone else lives here")
        return FakeTcpLockdown(udid=answering, hostname=hostname)

    async def create_using_tcp(hostname, autopair=True, pair_record=None, keep_alive=False, **_kw):
        if hostname not in state["hosts"] and not state["bonjour"]:
            raise OSError("no route to host")
        return FakeTcpLockdown(udid=state["hosts"].get(hostname, UDID), hostname=hostname, record=pair_record)

    monkeypatch.setattr("pymobiledevice3.lockdown.create_using_mobdev2", create_using_mobdev2)
    monkeypatch.setattr("pymobiledevice3.lockdown.create_using_tcp", create_using_tcp)
    return state


def test_pair_record_travels_from_one_computer_to_another(records, wifi, sandbox):
    import plistlib

    # On the computer that had the cable: the record is there, export it.
    (records / f"{UDID}.plist").write_bytes(plistlib.dumps(RECORD))
    exported = run(device.export_pair_record(UDID))
    assert plistlib.loads(exported) == RECORD
    (records / f"{UDID}.plist").unlink()
    with pytest.raises(device.DeviceError, match="no pair record"):
        run(device.export_pair_record(UDID))

    # On the server: import it. The phone is asleep, so it is saved with a note.
    imported = run(device.import_pair_record(exported, udid=UDID.replace("-", "")))
    saved = records / f"{UDID}.plist"
    assert plistlib.loads(saved.read_bytes()) == RECORD and oct(saved.stat().st_mode & 0o777) == "0o600"
    assert imported.udid == UDID and imported.paired and "not answering" in imported.error
    assert [(e.udid, e.kind) for e in device.trusted_devices()] == [(UDID, device.VIA_MOBDEV2)]
    assert run(device.has_trust(UDID))

    # Later the phone is awake: importing again confirms it and learns its name.
    wifi["bonjour"] = True
    imported = run(device.import_pair_record(exported, udid=UDID))
    assert not imported.error and imported.name == "Sam's iPhone" and imported.on_wifi
    assert known_devices.get(UDID).name == "Sam's iPhone"

    assert device.forget_trust(UDID) == [str(saved)] and device.trusted_devices() == []
    assert known_devices.get(UDID) is None


def test_import_with_only_an_address_asks_the_device_who_it_is(records, wifi):
    import plistlib

    wifi["hosts"]["10.0.5.20"] = UDID
    imported = run(device.import_pair_record(plistlib.dumps(RECORD), address="10.0.5.20"))
    assert imported.udid == UDID and not imported.error and imported.address == "10.0.5.20"
    assert known_devices.get(UDID).static_address == "10.0.5.20"
    assert (records / f"{UDID}.plist").exists()

    with pytest.raises(device.DeviceError, match="Nothing answered at 10.9.9.9"):
        run(device.import_pair_record(plistlib.dumps(RECORD), address="10.9.9.9"))


def test_import_refuses_things_that_are_not_pair_records(records, wifi):
    import plistlib

    with pytest.raises(device.DeviceError, match="not a pair record"):
        run(device.import_pair_record(b"hello", udid=UDID))
    with pytest.raises(device.DeviceError, match="not a pair record"):
        run(device.import_pair_record(plistlib.dumps(["a", "list"]), udid=UDID))
    partial = {k: v for k, v in RECORD.items() if k != "HostPrivateKey"}
    with pytest.raises(device.DeviceError, match="missing HostPrivateKey"):
        run(device.import_pair_record(plistlib.dumps(partial), udid=UDID))
    with pytest.raises(device.DeviceError, match="does not say which device"):
        run(device.import_pair_record(plistlib.dumps(RECORD)))
    with pytest.raises(device.DeviceError, match="does not look like a device UDID"):
        run(device.import_pair_record(plistlib.dumps(RECORD), udid="../../etc/passwd"))
    assert list(records.iterdir()) == []


def test_without_bonjour_the_set_address_then_the_last_address_are_tried(records, wifi):
    import plistlib

    (records / f"{UDID}.plist").write_bytes(plistlib.dumps(RECORD))
    known_devices.update(UDID, lambda e: (setattr(e, "static_address", "10.0.5.20"), setattr(e, "address", "192.168.1.42")))

    assert run(device._open_mobdev2(UDID, 1)) is None  # nothing answers anywhere
    assert wifi["asked"] == ["bonjour", "10.0.5.20", "192.168.1.42"]

    wifi["asked"].clear()
    wifi["hosts"]["192.168.1.42"] = UDID  # only the last known address answers
    lockdown = run(device._open_mobdev2(UDID, 1))
    assert lockdown.hostname == "192.168.1.42" and lockdown.pair_record == RECORD

    wifi["hosts"] = {"10.0.5.20": OTHER}  # a different device now has that address
    assert run(device._open_mobdev2(UDID, 1)) is None


def test_no_pair_record_means_the_classic_route_is_not_even_tried(records, wifi):
    assert run(device._open_mobdev2(UDID, 1)) is None and wifi["asked"] == []


def test_wifi_scan_knocks_on_set_addresses_when_bonjour_fails(monkeypatch, records):
    async def broken(_timeout):
        raise OSError(97, "Address family not supported by protocol")

    async def probe(udid, host, timeout=8.0):
        return Device(udid=udid, connection=NETWORK, via=device.VIA_MOBDEV2, address=host, paired=True, transports=[NETWORK])

    monkeypatch.setattr(device, "_scan_mobdev2", broken)
    with pytest.raises(OSError):  # nothing found and Bonjour broken: say so
        run(device.scan_wifi(1))
    known_devices.update(UDID, lambda e: setattr(e, "static_address", "10.0.5.20"))
    monkeypatch.setattr(device, "probe_address", probe)
    found = run(device.scan_wifi(1))
    assert [(d.udid, d.address) for d in found] == [(UDID, "10.0.5.20")]


# -- pairing without a cable (iOS 27+) ----------------------------------------------------


class FakeRsd:
    def __init__(self, udid=UDID) -> None:
        self.udid, self.product_type, self.product_version = udid, "iPhone18,3", "27.1"

    async def get_value(self, domain=None, key=None):
        return "Sam's iPhone"


def fake_tunnel(monkeypatch, reachable: dict):
    opened: list[str] = []

    class Tunnel:
        def __init__(self, serial=None, remotepairing=False, **_kw) -> None:
            assert remotepairing, "a wirelessly paired device must be reached over RemotePairing, never usbmux"
            self.serial = serial

        async def aopen(self):
            opened.append(self.serial)
            if self.serial not in reachable:
                from pymobiledevice3.exceptions import DeviceNotFoundError
                raise DeviceNotFoundError(self.serial, "did not answer")
            return FakeRsd(reachable[self.serial])

        async def aclose(self) -> None:
            opened.append(f"closed:{self.serial}")

    monkeypatch.setattr("pymobiledevice3.remote.userspace_tunnel.UserspaceRsdTunnel", Tunnel)
    return opened


def fake_pairing(monkeypatch, records, peer_udid=UDID, account="ACCOUNT-1", fail=None):
    import plistlib
    from types import SimpleNamespace

    async def serve(info, port=0, pin_callback=None, timeout=None, waiting_callback=None, **_kw):
        if fail is not None:
            raise fail
        pin_callback("482913")
        identifier = peer_udid or account
        path = records / f"remote_{identifier}.plist"
        path.write_bytes(plistlib.dumps({"altIRK": b"0" * 16}))
        peer = SimpleNamespace(udid=peer_udid, account_id=account, name="Sam's iPhone", model="iPhone18,3", alt_irk=b"0" * 16)
        return SimpleNamespace(peer_device=peer, record_path=path)

    monkeypatch.setattr("pymobiledevice3.remote.tunnel_service.serve_pairable_host", serve)


def test_wireless_pairing_shows_the_code_and_confirms_by_connecting(monkeypatch, records):
    fake_pairing(monkeypatch, records)
    opened = fake_tunnel(monkeypatch, {UDID: UDID})
    codes: list[str] = []
    paired = run(device.pair_wireless(codes.append, host_name="server"))
    assert codes == ["482913"]
    assert paired.udid == UDID and paired.name == "Sam's iPhone" and paired.ios_version == "27.1" and not paired.error
    assert paired.via == device.VIA_REMOTEPAIRING and opened == [UDID, f"closed:{UDID}"]
    assert device.remote_record_for(UDID) == UDID and run(device.has_trust(UDID))
    assert [(e.udid, e.kind) for e in device.trusted_devices()] == [(UDID, device.VIA_REMOTEPAIRING)]

    # and the backup route for it is the tunnel
    opened.clear()
    provider, close = run(device._open_remotepairing(UDID))
    assert provider.udid == UDID and opened == [UDID]
    run(close())
    assert opened == [UDID, f"closed:{UDID}"]


def test_wireless_pairing_when_the_record_is_not_named_by_udid(monkeypatch, records):
    # Some devices identify themselves by an account id; the UDID is learned on the first connection.
    fake_pairing(monkeypatch, records, peer_udid="")
    fake_tunnel(monkeypatch, {"ACCOUNT-1": UDID})
    paired = run(device.pair_wireless(lambda code: None))
    assert paired.udid == UDID and device.remote_record_for(UDID) == "ACCOUNT-1"
    assert device.udid_for_remote_record("ACCOUNT-1") == UDID


def test_wireless_pairing_with_a_sleeping_device_is_finished_later(monkeypatch, records):
    fake_pairing(monkeypatch, records, peer_udid="")
    reachable: dict = {}
    fake_tunnel(monkeypatch, reachable)
    with pytest.raises(device.DeviceError, match="identifier is not known yet"):
        run(device.pair_wireless(lambda code: None))
    assert device.udid_for_remote_record("ACCOUNT-1") == "" and run(device.adopt_remote_records()) == []

    reachable["ACCOUNT-1"] = UDID  # the device wakes up
    adopted = run(device.adopt_remote_records())
    assert [d.udid for d in adopted] == [UDID] and device.remote_record_for(UDID) == "ACCOUNT-1"
    assert run(device.adopt_remote_records()) == []  # nothing left to do


def test_wireless_pairing_failures_are_explained(monkeypatch, records):
    fake_pairing(monkeypatch, records, fail=asyncio.TimeoutError())
    with pytest.raises(device.DeviceError, match="No device started pairing"):
        run(device.pair_wireless(lambda code: None))
    fake_pairing(monkeypatch, records, fail=RuntimeError("SRP proof mismatch"))
    with pytest.raises(device.DeviceError, match="Check the code") as caught:
        run(device.pair_wireless(lambda code: None))
    assert "SRP proof mismatch" in caught.value.details
    fake_pairing(monkeypatch, records, fail=OSError(97, "Address family not supported by protocol"))
    with pytest.raises(device.DeviceError, match="IPv6"):
        run(device.pair_wireless(lambda code: None))


def test_scan_lists_wirelessly_paired_devices_that_answer(monkeypatch, records):
    import plistlib
    from types import SimpleNamespace

    assert run(device.scan_remotepairing(1)) == []  # no records: no browse at all
    (records / "remote_ACCOUNT-1.plist").write_bytes(plistlib.dumps({"altIRK": b"0" * 16}))
    (records / "remote_UNKNOWN-9.plist").write_bytes(plistlib.dumps({"altIRK": b"1" * 16}))
    known_devices.update(UDID, lambda e: (setattr(e, "remote_record", "ACCOUNT-1"), setattr(e, "name", "Sam's iPhone")))
    closed: list[str] = []

    def service(identifier):
        async def close():
            closed.append(identifier)

        return SimpleNamespace(remote_identifier=identifier, hostname="fe80::1%wlan0", close=close)

    async def browse(bonjour_timeout=3, udid=None, first_address_only=False, **_kw):
        return [service("ACCOUNT-1"), service("UNKNOWN-9")]

    monkeypatch.setattr("pymobiledevice3.remote.tunnel_service.get_remote_pairing_tunnel_services", browse)
    found = run(device.scan_remotepairing(1))
    assert [(d.udid, d.name, d.via, d.address) for d in found] == [(UDID, "Sam's iPhone", device.VIA_REMOTEPAIRING, "fe80::1%wlan0")]
    assert closed == ["ACCOUNT-1", "UNKNOWN-9"]  # every probe connection is closed, matched or not


def test_pymobiledevice3_still_has_the_cable_free_api_we_call():
    from pymobiledevice3.pair_records import iter_remote_pair_records_by_identifier
    from pymobiledevice3.remote import tunnel_service, userspace_tunnel
    from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService

    def has(function, *names):
        missing = [n for n in names if n not in inspect.signature(function).parameters]
        assert not missing, f"{function.__qualname__} lost parameters {missing}"

    has(tunnel_service.serve_pairable_host, "host_info", "pin_callback", "timeout", "waiting_callback")
    has(tunnel_service.PairableHostInfo, "name")
    has(tunnel_service.get_remote_pairing_tunnel_services, "bonjour_timeout", "first_address_only")
    has(userspace_tunnel.UserspaceRsdTunnel.__init__, "serial", "remotepairing")
    for name in ("aopen", "aclose"):
        assert inspect.iscoroutinefunction(getattr(userspace_tunnel.UserspaceRsdTunnel, name)), name
    assert {"udid", "account_id", "name", "model"} <= set(tunnel_service.PeerDeviceInfo.__dataclass_fields__)
    assert inspect.isgeneratorfunction(iter_remote_pair_records_by_identifier)
    assert inspect.iscoroutinefunction(RemoteServiceDiscoveryService.get_value)
    assert isinstance(tunnel_service.RemotePairingTunnelService.remote_identifier, property)


def test_several_fixed_addresses_are_split_in_order():
    split = known_devices.split_addresses
    assert split("192.168.1.42, 100.64.0.5") == ["192.168.1.42", "100.64.0.5"]
    assert split("10.0.5.20") == ["10.0.5.20"] and split("") == []
    assert split("a b,a") == ["a", "b"]


def test_connections_ride_out_a_short_loss_of_the_link(monkeypatch):
    """The library gives up after about twelve seconds of silence; a backup must outlast a Wi-Fi hiccup."""
    import socket

    from pymobiledevice3 import service_connection

    monkeypatch.setattr(service_connection.OSUTIL, "set_keepalive", type(service_connection.OSUTIL).set_keepalive.__get__(service_connection.OSUTIL))
    assert device.use_patient_keepalive() and device.use_patient_keepalive()  # the second call wraps nothing more
    idle, interval, fails = device.PATIENT_KEEPALIVE
    assert idle + interval * fails >= 300
    with socket.socket() as sock:
        service_connection.OSUTIL.set_keepalive(sock)  # called the way the library calls it
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        if hasattr(socket, "TCP_KEEPIDLE"):
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == idle
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == interval
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == fails


def test_what_a_device_says_about_itself_is_read_and_remembered(sandbox):
    class Talkative:
        async def get_value(self, domain=None, key=None):
            if domain == "com.apple.mobile.battery":
                return {"BatteryCurrentCapacity": 81, "BatteryIsCharging": True}
            if domain == "com.apple.disk_usage":
                return {"TotalDiskCapacity": 128_000_000_000, "TotalDataAvailable": 110_000_000_000,
                        "AmountRestoreAvailable": 32_000_000_000, "AmountDataAvailable": 20_000_000_000}
            raise RuntimeError("not asked for")

    class Silent:
        async def get_value(self, domain=None, key=None):
            raise RuntimeError("locked")

    phone = Device(udid=UDID, connection=NETWORK, paired=True)
    device._fill_from_values(phone, {
        "DeviceName": "Sam's iPhone", "ProductType": "iPhone14,5", "SerialNumber": "F2LXXXXXXX", "ModelNumber": "MLPG3",
        "RegionInfo": "X/A", "BuildVersion": "22F76", "WiFiAddress": "aa:bb:cc:dd:ee:ff", "ActivationState": "Activated",
        "InternationalMobileEquipmentIdentity": "", "UnknownKey": "ignored",
    })
    asyncio.run(device._read_extras(Talkative(), phone))
    assert phone.details == {
        "serial": "F2LXXXXXXX", "model_number": "MLPG3", "region": "X/A", "build": "22F76", "wifi_mac": "aa:bb:cc:dd:ee:ff",
        "activation": "Activated", "battery": "81", "charging": "yes", "capacity": "128000000000", "free": "32000000000",
    }

    known_devices.remember([phone])
    assert known_devices.load()[UDID].details == phone.details

    later = Device(udid=UDID, connection=NETWORK, paired=True, name="Sam's iPhone", product_type="iPhone14,5")
    asyncio.run(device._read_extras(Silent(), later))  # a device that will not say: nothing invented, nothing lost
    assert later.details == {}
    later.details["battery"] = "40"
    known_devices.remember([later])
    kept = known_devices.load()[UDID].details
    assert kept["serial"] == "F2LXXXXXXX" and kept["capacity"] == "128000000000"


def test_free_space_is_the_figure_the_devices_own_settings_show():
    """What an iPhone 13 really answered while its Settings said 241 GB of 256 GB used."""
    seen = {
        "AmountDataAvailable": 8643391488, "AmountDataReserved": 209715200, "AmountRestoreAvailable": 15944253440,
        "TotalDataAvailable": 225268969472, "TotalDataCapacity": 248775639040, "TotalDiskCapacity": 256000000000,
        "TotalSystemAvailable": 0, "TotalSystemCapacity": 7091146752,
    }
    assert device.free_space_reported(seen) == 15944253440
    assert device.free_space_reported({"TotalDiskCapacity": 64_000_000_000, "AmountDataAvailable": 5_000_000_000}) == 5_000_000_000
    assert device.free_space_reported({"TotalDiskCapacity": 64_000_000_000, "TotalDataAvailable": 60_000_000_000}) is None
    assert device.free_space_reported({"TotalDiskCapacity": 64_000_000_000, "AmountRestoreAvailable": 99_000_000_000}) is None
    assert device.free_space_reported({}) is None
