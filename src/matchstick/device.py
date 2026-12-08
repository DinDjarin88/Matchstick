"""Talking to devices: discovery, trust, the Wi-Fi switch, and opening a connection.

Upstream Phosphor shells out to the ``pymobiledevice3`` command. On Linux this module calls
the library directly instead, for one reason that matters: the stock Linux ``usbmuxd`` only
knows about USB devices, so there is no "network device list" to ask for. pymobiledevice3 can
find a paired device itself over Bonjour (the ``_apple-mobdev2._tcp`` service) and talk to it
over TCP, which is what makes cable-free backups work without replacing usbmuxd.

Every pymobiledevice3 import lives in this file so an API change upstream is fixed in one place.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import plistlib
import re
import socket
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

from matchstick.models import NETWORK, USB, Device

ROUTE_AUTO = "auto"  # USB when plugged in, otherwise Wi-Fi
ROUTE_USB = "usb"
ROUTE_WIFI = "wifi"
ROUTES = (ROUTE_AUTO, ROUTE_USB, ROUTE_WIFI)

VIA_USBMUX = "usbmux"
VIA_MOBDEV2 = "mobdev2"  # trusted the classic way (Trust prompt), reached over Wi-Fi by TCP
VIA_REMOTEPAIRING = "remotepairing"  # paired without a cable (iOS 27+), reached through a tunnel

NO_TRUST = (
    "This computer does not hold trust for that device yet. Do one of these, once: plug the device "
    "in and tap Trust; or copy its pair record from a computer that already trusts it "
    "(matchstick trust import); or, on iOS 27 and later, pair without a cable "
    "(matchstick pair --wireless)."
)

DETAIL_TIMEOUT = 8.0
WIFI_BROWSE_TIMEOUT = 3.0
WIFI_CONNECT_BROWSE_TIMEOUT = 6.0


class DeviceError(Exception):
    """A device problem phrased for the person at the keyboard."""

    def __init__(self, message: str, *, details: str = "", retry_later: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.details = details
        # True when nothing is wrong except that the device is not reachable right now.
        self.retry_later = retry_later


class DeviceUnavailableError(DeviceError):
    """The device is not reachable on the requested route right now."""

    def __init__(self, message: str, *, details: str = "") -> None:
        super().__init__(message, details=details, retry_later=True)


class BackendMissingError(DeviceError):
    """pymobiledevice3 is not importable."""


def backend_version() -> Optional[str]:
    """Installed pymobiledevice3 version, or None when it is missing."""
    try:
        from importlib.metadata import version

        return version("pymobiledevice3")
    except Exception:
        return None


def _require_backend() -> None:
    try:
        import pymobiledevice3  # noqa: F401
    except ImportError as exc:
        raise BackendMissingError(
            "pymobiledevice3 is not installed. Install it with: pipx inject matchstick pymobiledevice3",
            details=str(exc),
        ) from exc


def normalize_connection_type(raw: Optional[str], default: str) -> str:
    """Map usbmux connection metadata to USB / Network without inventing a route."""
    if raw is None:
        return default
    value = str(raw).strip().lower()
    if value == "1" or "usb" in value:
        return USB
    if value == "2" or "network" in value or "wifi" in value or "wi-fi" in value:
        return NETWORK
    return default


def canonical_udid(serial: str) -> str:
    """The UDID as the device itself writes it.

    Devices since the A12 have a 24-digit UDID written ``XXXXXXXX-XXXXXXXXXXXXXXXX``. Some
    usbmuxd versions report it without the dash, but the device, and so the backup folder's
    name, always has it. Using one spelling everywhere keeps a device seen over USB and the
    same device seen over Wi-Fi (and its backup folder and schedule) from looking like two.
    """
    text = serial.strip()
    if len(text) == 24 and "-" not in text and all(c in "0123456789abcdefABCDEF" for c in text):
        return f"{text[:8]}-{text[8:]}"
    return text


def same_udid(a: str, b: str) -> bool:
    """usbmuxd may drop the dash from newer UDIDs; compare without it."""
    return a.replace("-", "").lower() == b.replace("-", "").lower()


# ---------------------------------------------------------------------------
# Friendly errors
# ---------------------------------------------------------------------------


def describe_exception(exc: BaseException) -> tuple[str, bool]:
    """Turn a backend exception into (what to tell the person, whether to simply retry later)."""
    if isinstance(exc, DeviceError):
        return exc.message, exc.retry_later
    name = type(exc).__name__
    text = str(exc).strip()
    lower = f"{name} {text}".lower()

    if name == "ConnectionFailedToUsbmuxdError":
        return (
            "usbmuxd, the service that talks to iPhones over USB, is not running. It normally starts by "
            "itself when a device is plugged in. If it does not, install the 'usbmuxd' package.",
            False,
        )
    if name in ("PairingDialogResponsePendingError",) or "pairingdialogresponsepending" in lower:
        return ("Waiting for you to tap Trust on the device. Unlock it, tap Trust, then try again.", False)
    if name == "UserDeniedPairingError":
        return ("Pairing was declined on the device. Reconnect it and tap Trust when asked.", False)
    if name in ("PasswordRequiredError", "PasscodeRequiredError") or "passwordprotected" in lower:
        return ("The device is locked. Unlock it with its passcode, then try again.", True)
    if name in ("NotPairedError", "NotTrustedError", "InvalidHostIDError", "FatalPairingError", "PairingError"):
        return (
            "This computer is not trusted by the device. Connect it with a cable, unlock it, "
            "and tap Trust when prompted.",
            False,
        )
    if "mberrordomain/208" in lower or "'errorcode': 208" in lower:
        return (
            "The device is locked and was waiting for its passcode, so it did not start the backup. "
            "Unlock it and enter the passcode when it asks.",
            True,
        )
    if name in ("NoDeviceConnectedError", "DeviceNotFoundError"):
        return ("The device is not reachable right now.", True)
    if name == "NotEnoughDiskSpaceError":
        return (f"The device reports there is not enough free space to finish the backup. {text}".strip(), False)
    if name == "InvalidBackupError" or "mberrordomain/205" in lower or "cannot parse a null" in lower:
        return (
            "The existing backup on this computer looks incomplete or damaged, so the device refused "
            "to add to it. Remove the incomplete backup, then run a full backup.",
            False,
        )
    if name in ("ConnectionTerminatedError", "StreamClosedError", "ConnectionAbortedError", "ConnectionResetError",
                "BrokenPipeError", "IncompleteReadError") or isinstance(exc, (ConnectionError, asyncio.IncompleteReadError)):
        return (
            "The connection to the device was lost. Keep it unlocked, on the same Wi-Fi network "
            "(or plugged in) and ideally charging, then try again.",
            True,
        )
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return ("The device stopped responding. Wake and unlock it, then try again.", True)
    if isinstance(exc, PermissionError):
        return (f"Permission denied: {text}", False)
    if isinstance(exc, OSError) and exc.errno == errno.EAFNOSUPPORT:
        return (
            "Devices cannot be found on Wi-Fi because IPv6 is switched off in this computer's kernel "
            "(Bonjour discovery needs it). Re-enable IPv6, or tell Matchstick the device's address "
            "(matchstick address), or back up over USB.",
            False,
        )
    if isinstance(exc, OSError) and ("5353" in text or exc.errno in (errno.EADDRINUSE, errno.EACCES)):
        return (
            "Could not open the mDNS port (UDP 5353) used to find devices on Wi-Fi. "
            "A firewall or another program may be blocking multicast DNS.",
            False,
        )
    if "passcodesetuprequired" in lower or "setpasscode" in lower:
        return ("Set a passcode on the device before running an encrypted backup.", False)
    if "invalidservice" in lower or "remotexpc" in lower or "tunneld" in lower:
        return ("The device refused the backup service. Update pymobiledevice3 and try again.", False)
    return (text or name, False)


def as_device_error(exc: BaseException) -> DeviceError:
    if isinstance(exc, DeviceError):
        return exc
    message, retry_later = describe_exception(exc)
    return DeviceError(message, details=f"{type(exc).__name__}: {exc}", retry_later=retry_later)


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


@dataclass
class Discovery:
    devices: list[Device] = field(default_factory=list)
    usbmux_ok: bool = True  # False: could not ask usbmuxd, so an absent USB device proves nothing
    usbmux_error: str = ""
    wifi_scanned: bool = False
    wifi_error: str = ""

    def find(self, udid: str) -> Optional[Device]:
        return next((d for d in self.devices if same_udid(d.udid, udid)), None)


def _fill_from_values(device: Device, values: dict[str, Any]) -> None:
    device.name = str(values.get("DeviceName") or device.name or "")
    device.product_type = str(values.get("ProductType") or device.product_type or "")
    device.ios_version = str(values.get("ProductVersion") or device.ios_version or "")
    device.device_class = str(values.get("DeviceClass") or device.device_class or "")
    device.serial = str(values.get("SerialNumber") or device.serial or "")
    for key, name in _DETAIL_VALUES.items():
        value = values.get(name)
        if value not in (None, "", b""):
            device.details[key] = str(value)


# What the device says about itself when it is asked, by the name it goes under in `Device.details`.
_DETAIL_VALUES = {
    "serial": "SerialNumber",
    "model_number": "ModelNumber",
    "region": "RegionInfo",
    "build": "BuildVersion",
    "hardware": "HardwareModel",
    "chip": "CPUArchitecture",
    "wifi_mac": "WiFiAddress",
    "bluetooth_mac": "BluetoothAddress",
    "imei": "InternationalMobileEquipmentIdentity",
    "activation": "ActivationState",
    "colour": "DeviceColor",
    "enclosure": "DeviceEnclosureColor",
}

# The web page switches this on: it shows each device's home screen in its card. Everything else
# (the command line, the window, a scheduled run) leaves the device's SpringBoard alone.
CAPTURE_HOME_SCREEN = False
HOME_SCREEN_TIMEOUT = 12.0


async def capture_home_screen(lockdown: Any, udid: str) -> bool:
    """Ask a trusted device for a picture of its home screen, and keep it.

    Only when `CAPTURE_HOME_SCREEN` is on and the last capture is old. Best effort throughout: a
    device that refuses any part still gets the rest kept. True when something was saved.
    """
    from matchstick import homescreen

    if not CAPTURE_HOME_SCREEN or not looks_like_udid(udid) or not homescreen.stale(udid):
        return False
    from pymobiledevice3.services.springboard import SpringBoardServicesService

    dock: list[dict[str, Any]] = []
    page: list[dict[str, Any]] = []
    icons: dict[str, bytes] = {}
    wallpaper: Optional[bytes] = None
    finished = False

    snapshot = False

    async def read() -> None:
        nonlocal dock, page, wallpaper, finished, snapshot
        # First choice: the device's own rendering of its home screen, wallpaper, apps, widgets and
        # all. One request, and nothing has to be laid out here.
        with contextlib.suppress(Exception):
            async with SpringBoardServicesService(lockdown) as board:
                wallpaper = await board.get_wallpaper_preview_image("homescreen")
                snapshot = bool(wallpaper)
        if not snapshot:
            # Otherwise the bare wallpaper, with the dock and first page of apps to draw over it.
            # Each on a connection of its own: a device whose wallpaper has no stored image answers
            # that request by dropping the connection.
            with contextlib.suppress(Exception):
                async with SpringBoardServicesService(lockdown) as board:
                    wallpaper = await board.get_wallpaper_pngdata()
            with contextlib.suppress(Exception):
                async with SpringBoardServicesService(lockdown) as board:
                    dock, page = homescreen.parse_icon_state(await board.get_icon_state())
                    for bundle in homescreen.wanted_icons(dock, page, udid):
                        with contextlib.suppress(Exception):
                            icons[bundle] = await board.get_icon_pngdata(bundle)
        finished = True

    # Short, because a scan is waiting. What did not fit is fetched by the next scan: icons already
    # on disk are not asked for again.
    with contextlib.suppress(Exception):
        await asyncio.wait_for(read(), timeout=HOME_SCREEN_TIMEOUT)
    if not (dock or page or wallpaper):
        return False
    with contextlib.suppress(Exception):
        homescreen.save(udid, dock, page, wallpaper, icons, complete=finished, snapshot=snapshot)
        return True
    return False

def free_space_reported(disk: dict[str, Any]) -> Optional[int]:
    """Free space out of the device's ``com.apple.disk_usage`` answer, as its own Settings shows it.

    Seen on an iPhone 13 (iOS 18.5) whose Settings said 241 GB of 256 GB used: AmountRestoreAvailable
    was 15.9 GB (the match: free plus what iOS can reclaim), AmountDataAvailable 8.6 GB (strictly
    free), and TotalDataAvailable 225 GB, which is not free space at all and must not be used.
    """
    capacity = disk.get("TotalDiskCapacity")
    for key in ("AmountRestoreAvailable", "AmountDataAvailable"):
        value = disk.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            if not capacity or value <= capacity:
                return int(value)
    return None


async def _read_extras(lockdown: Any, device: Device) -> None:
    """Battery and storage, which the device only tells a computer it trusts. Best effort, and quick."""

    async def read() -> None:
        with contextlib.suppress(Exception):
            battery = await lockdown.get_value("com.apple.mobile.battery") or {}
            if battery.get("BatteryCurrentCapacity") is not None:
                device.details["battery"] = str(int(battery["BatteryCurrentCapacity"]))
                device.details["charging"] = "yes" if battery.get("BatteryIsCharging") else "no"
        with contextlib.suppress(Exception):
            disk = await lockdown.get_value("com.apple.disk_usage") or {}
            if disk.get("TotalDiskCapacity"):
                device.details["capacity"] = str(int(disk["TotalDiskCapacity"]))
            free = free_space_reported(disk)
            if free is not None:
                device.details["free"] = str(free)

    with contextlib.suppress(Exception):
        await asyncio.wait_for(read(), timeout=5)


async def _read_paired_flags(lockdown: Any, device: Device) -> None:
    with contextlib.suppress(Exception):
        device.wifi_enabled = bool(await lockdown.get_enable_wifi_connections())
    with contextlib.suppress(Exception):
        device.will_encrypt = bool(await lockdown.get_value("com.apple.mobile.backup", "WillEncrypt"))
    await _read_extras(lockdown, device)


def _cache_pair_record(udid: str, record: Optional[dict[str, Any]]) -> None:
    """Keep a readable copy of the pair record where the Wi-Fi path looks for it.

    usbmuxd stores pair records under /var/lib/lockdown, which an ordinary user cannot always
    read. A device is recognised over Wi-Fi by its pair record, so copy it into pymobiledevice3's
    own folder (where it would have been written had pymobiledevice3 done the pairing).
    """
    if not record or "HostID" not in record:
        return
    with contextlib.suppress(Exception):
        from pymobiledevice3.common import get_home_folder
        from pymobiledevice3.safe_paths import device_file_path

        target = device_file_path(get_home_folder(), udid, ".plist")
        if not target.exists():
            target.write_bytes(plistlib.dumps(record))
            target.chmod(0o600)


async def fill_details(device: Device) -> None:
    """Read a usbmux device's name, model, trust state and switches into ``device``."""
    from pymobiledevice3.lockdown import create_using_usbmux

    try:
        lockdown = await asyncio.wait_for(
            create_using_usbmux(serial=device.udid, connection_type=device.connection, autopair=False),
            timeout=DETAIL_TIMEOUT,
        )
    except Exception as exc:
        device.error = describe_exception(exc)[0]
        return
    try:
        _fill_from_values(device, lockdown.all_values or {})
        if lockdown.udid and same_udid(lockdown.udid, device.udid):
            device.udid = lockdown.udid  # the device's own spelling
        device.paired = bool(lockdown.paired)
        if device.paired:
            await asyncio.wait_for(_read_paired_flags(lockdown, device), timeout=DETAIL_TIMEOUT)
            _cache_pair_record(device.udid, lockdown.pair_record)
            await capture_home_screen(lockdown, device.udid)
    except Exception as exc:
        device.error = describe_exception(exc)[0]
    finally:
        with contextlib.suppress(Exception):
            await lockdown.close()


async def list_usbmux() -> list[Device]:
    """Devices usbmuxd knows about, one entry per device (USB preferred when both routes exist)."""
    _require_backend()
    from pymobiledevice3 import usbmux

    by_udid: dict[str, Device] = {}
    for mux_device in await asyncio.wait_for(usbmux.list_devices(), timeout=5):
        udid = canonical_udid(mux_device.serial)
        connection = normalize_connection_type(mux_device.connection_type, USB)
        existing = next((d for key, d in by_udid.items() if same_udid(key, udid)), None)
        if existing is None:
            by_udid[udid] = Device(udid=udid, connection=connection, via="usbmux", transports=[connection])
            continue
        if connection not in existing.transports:
            existing.transports.append(connection)
        if connection == USB:
            existing.connection = USB
    return list(by_udid.values())


async def _scan_mobdev2(timeout: float) -> list[Device]:
    from pymobiledevice3.lockdown import get_mobdev2_lockdowns

    found: list[Device] = []
    lockdowns = get_mobdev2_lockdowns(only_paired=True, timeout=timeout)
    try:
        async for address, lockdown in lockdowns:
            try:
                udid = lockdown.udid
                if not udid or any(same_udid(d.udid, udid) for d in found):
                    continue
                device = Device(
                    udid=udid, connection=NETWORK, via=VIA_MOBDEV2, address=str(address),
                    paired=True, wifi_enabled=True, transports=[NETWORK],
                )
                _fill_from_values(device, lockdown.all_values or {})
                with contextlib.suppress(Exception):
                    device.will_encrypt = bool(
                        await asyncio.wait_for(lockdown.get_value("com.apple.mobile.backup", "WillEncrypt"), 5)
                    )
                await _read_extras(lockdown, device)
                await capture_home_screen(lockdown, device.udid)
                found.append(device)
            finally:
                with contextlib.suppress(Exception):
                    await lockdown.close()
    finally:
        with contextlib.suppress(Exception):
            await lockdowns.aclose()
    return found


async def probe_address(udid: str, host: str, timeout: float = 8.0) -> Optional[Device]:
    """Ask the device at ``host`` directly, without Bonjour. None unless it answers as ``udid``."""
    from pymobiledevice3.lockdown import create_using_mobdev2

    try:
        lockdown = await asyncio.wait_for(create_using_mobdev2(hostname=host, udid=udid), timeout)
    except Exception:
        return None
    try:
        device = Device(
            udid=lockdown.udid or udid, connection=NETWORK, via=VIA_MOBDEV2, address=host,
            paired=True, wifi_enabled=True, transports=[NETWORK],
        )
        _fill_from_values(device, lockdown.all_values or {})
        await _read_extras(lockdown, device)
        await capture_home_screen(lockdown, device.udid)
        return device
    finally:
        with contextlib.suppress(Exception):
            await lockdown.close()


async def scan_remotepairing(timeout: float = WIFI_BROWSE_TIMEOUT) -> list[Device]:
    """Devices paired without a cable that are answering on the network right now."""
    if not remote_records():
        return []  # nothing was ever paired this way: do not spend a browse on it
    from matchstick import known_devices
    from pymobiledevice3.remote.tunnel_service import get_remote_pairing_tunnel_services

    found: list[Device] = []
    services = await get_remote_pairing_tunnel_services(bonjour_timeout=timeout, first_address_only=True)
    for service in services:
        try:
            udid = udid_for_remote_record(service.remote_identifier)
            if not udid or any(same_udid(d.udid, udid) for d in found):
                continue
            known = known_devices.get(udid)
            found.append(Device(
                udid=udid, connection=NETWORK, via=VIA_REMOTEPAIRING, address=str(service.hostname),
                name=known.name if known else "", product_type=known.product_type if known else "",
                ios_version=known.ios_version if known else "",
                paired=True, wifi_enabled=True, transports=[NETWORK],
            ))
        finally:
            with contextlib.suppress(Exception):
                await service.close()
    return found


async def scan_wifi(timeout: float = WIFI_BROWSE_TIMEOUT) -> list[Device]:
    """Every trusted device answering on the local network.

    Three ways in: Bonjour for devices trusted the classic way, a direct knock on any address
    the person set by hand (for networks where Bonjour does not reach), and Bonjour again for
    devices paired without a cable. One of them failing does not hide what the others found.
    """
    _require_backend()
    from matchstick import known_devices

    found: list[Device] = []
    error: Optional[BaseException] = None
    try:
        found += await _scan_mobdev2(timeout)
    except Exception as exc:
        error = exc

    for udid, known in known_devices.load().items():
        if any(same_udid(d.udid, udid) for d in found):
            continue
        for host in known_devices.split_addresses(known.static_address):
            probed = await probe_address(udid, host)
            if probed is not None:
                found.append(probed)
                break

    try:
        for device in await scan_remotepairing(timeout):
            if not any(same_udid(d.udid, device.udid) for d in found):
                found.append(device)
    except Exception as exc:
        error = error or exc

    if error is not None and not found:
        raise error
    return found


def merge_devices(usbmux_devices: list[Device], wifi_devices: list[Device]) -> list[Device]:
    """One entry per device. USB is the primary route when a device is on both."""
    merged = list(usbmux_devices)
    for wifi in wifi_devices:
        existing = next((d for d in merged if same_udid(d.udid, wifi.udid)), None)
        if existing is None:
            merged.append(wifi)
            continue
        if NETWORK not in existing.transports:
            existing.transports.append(NETWORK)
        existing.address = existing.address or wifi.address
        existing.wifi_enabled = True if existing.wifi_enabled is None else existing.wifi_enabled
        if not existing.name:
            existing.name, existing.product_type = wifi.name, wifi.product_type
            existing.ios_version, existing.serial = wifi.ios_version, wifi.serial
        existing.paired = existing.paired or wifi.paired
    return merged


async def discover(include_wifi: bool = True, wifi_timeout: float = WIFI_BROWSE_TIMEOUT) -> Discovery:
    """Everything this computer can see right now, over USB and over Wi-Fi."""
    _require_backend()
    result = Discovery()

    async def usb_side() -> list[Device]:
        try:
            devices = await list_usbmux()
        except Exception as exc:
            result.usbmux_ok = False
            result.usbmux_error = describe_exception(exc)[0]
            return []
        await asyncio.gather(*(fill_details(device) for device in devices))
        return devices

    async def wifi_side() -> list[Device]:
        if not include_wifi:
            return []
        result.wifi_scanned = True
        try:
            return await asyncio.wait_for(scan_wifi(wifi_timeout), timeout=wifi_timeout + 20)
        except Exception as exc:
            result.wifi_error = describe_exception(exc)[0]
            return []

    usb_devices, wifi_devices = await asyncio.gather(usb_side(), wifi_side())
    result.devices = merge_devices(usb_devices, wifi_devices)
    with contextlib.suppress(Exception):
        from matchstick import known_devices

        known_devices.remember(result.devices)
    return result


# ---------------------------------------------------------------------------
# Opening a connection for real work
# ---------------------------------------------------------------------------


async def _open_usbmux(udid: str, connection_type: str) -> Optional[Any]:
    from pymobiledevice3 import usbmux
    from pymobiledevice3.lockdown import create_using_usbmux

    try:
        mux_device = await asyncio.wait_for(usbmux.select_device(udid, connection_type=connection_type), timeout=5)
    except Exception:
        return None  # usbmuxd not running: fine for Wi-Fi, reported by the caller for USB
    if mux_device is None:
        return None
    lockdown = await create_using_usbmux(serial=mux_device.serial, connection_type=connection_type, autopair=False)
    if not lockdown.paired:
        await lockdown.close()
        raise DeviceError(
            "This computer is not trusted by the device. Unlock it and tap Trust when prompted, then try again."
        )
    if connection_type == USB:
        _cache_pair_record(udid, lockdown.pair_record)
    return lockdown


async def has_pair_record(udid: str) -> bool:
    """Whether this computer holds the record made when the device's Trust prompt was accepted."""
    from pymobiledevice3.common import get_home_folder
    from pymobiledevice3.pair_records import get_preferred_pair_record

    try:
        return await get_preferred_pair_record(udid, get_home_folder()) is not None
    except Exception:
        return False


def looks_like_udid(text: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{8}-[0-9a-fA-F]{16}|[0-9a-fA-F]{24}", text.strip()))


def remote_records() -> dict[str, dict[str, Any]]:
    """Wireless (RemotePairing) records this computer holds, by identifier."""
    try:
        from pymobiledevice3.pair_records import iter_remote_pair_records_by_identifier

        return {identifier: record for identifier, _path, record in iter_remote_pair_records_by_identifier()}
    except Exception:
        return {}


def remote_record_for(udid: str) -> Optional[str]:
    """Identifier of the wireless pairing record for ``udid``, if there is one."""
    records = remote_records()
    if not records:
        return None
    from matchstick import known_devices

    known = known_devices.get(udid)
    if known is not None and known.remote_record in records:
        return known.remote_record
    return next((identifier for identifier in records if same_udid(identifier, udid)), None)


def udid_for_remote_record(identifier: str) -> str:
    """The device a wireless pairing record belongs to; empty when that is not known yet."""
    from matchstick import known_devices

    for udid, known in known_devices.load().items():
        if known.remote_record == identifier:
            return udid
    return canonical_udid(identifier) if looks_like_udid(identifier) else ""


async def has_trust(udid: str) -> bool:
    return remote_record_for(udid) is not None or await has_pair_record(udid)


# Seconds of quiet before the first keep-alive probe, seconds between probes, and how many may go
# unanswered. The library's own values (3, 3, 3) give up after about twelve seconds, which ends a
# backup on any brief Wi-Fi hiccup: a phone moving between mesh access points, or its radio
# dozing. These ride out about ten minutes; TCP then carries on where it was.
PATIENT_KEEPALIVE = (30, 30, 20)


def use_patient_keepalive() -> bool:
    """Make every connection the library opens from now on tolerate a short loss of the link.

    The library applies its keep-alive values inside ``ServiceConnection.create_using_tcp`` with
    no way to pass others, so its ``set_keepalive`` is wrapped. False when the library no longer
    has that hook (the short default then stays in force).
    """
    try:
        from pymobiledevice3 import service_connection
    except Exception:
        return False
    osutil = getattr(service_connection, "OSUTIL", None)
    original = getattr(osutil, "set_keepalive", None)
    if original is None:
        return False
    if getattr(original, "matchstick_patient", False):
        return True
    idle, interval, fails = PATIENT_KEEPALIVE

    def set_keepalive(sock: Any, *_args: Any, **_kwargs: Any) -> None:
        original(sock, after_idle_sec=idle, interval_sec=interval, max_fails=fails)

    set_keepalive.matchstick_patient = True  # type: ignore[attr-defined]
    try:
        osutil.set_keepalive = set_keepalive
    except Exception:
        return False
    return True


async def _open_mobdev2(udid: str, browse_timeout: float) -> Optional[Any]:
    from matchstick import known_devices
    from pymobiledevice3.lockdown import create_using_mobdev2, create_using_tcp

    if not await has_pair_record(udid):
        return None

    found: Optional[Any] = None
    try:
        found = await create_using_mobdev2(udid=udid, timeout=browse_timeout)
    except Exception:
        found = None  # not advertised right now, or Bonjour itself is unavailable
    if found is None:
        # Bonjour can be blocked (firewall, another subnet, a container) while plain TCP still
        # works, so try an address set by hand, then the one the device last answered on. The
        # device has to prove it is the right one: its UDID is checked on connect.
        remembered = known_devices.get(udid)
        hosts = (
            [*known_devices.split_addresses(remembered.static_address), remembered.address]
            if remembered is not None else []
        )
        for host in dict.fromkeys(h for h in hosts if h):
            with contextlib.suppress(Exception):
                found = await asyncio.wait_for(create_using_mobdev2(hostname=host, udid=udid), timeout=10)
                break
    if found is None:
        return None
    hostname, record = found.hostname, found.pair_record
    # The browse-time client has no TCP keep-alive. Reconnect with it on so a phone that walks
    # out of range fails the backup after some minutes rather than hanging it for hours.
    await found.close()
    use_patient_keepalive()
    lockdown = await create_using_tcp(hostname=hostname, autopair=False, pair_record=record, keep_alive=True)
    if not lockdown.paired or not lockdown.udid or not same_udid(lockdown.udid, udid):
        await lockdown.close()
        return None
    return lockdown


async def _open_remotepairing(udid: str) -> Optional[tuple[Any, Callable[[], Awaitable[None]]]]:
    """Reach a device paired without a cable: a no-root tunnel over Wi-Fi, then its service directory.

    Returns the connected provider and the coroutine function that tears the tunnel down, or
    None when the device has no such pairing or is not answering.
    """
    record = remote_record_for(udid)
    if record is None:
        return None
    from pymobiledevice3.exceptions import DeviceNotFoundError
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

    tunnel = UserspaceRsdTunnel(serial=record, remotepairing=True)
    try:
        rsd = await asyncio.wait_for(tunnel.aopen(), timeout=60)
    except (DeviceNotFoundError, asyncio.TimeoutError):
        with contextlib.suppress(Exception):
            await tunnel.aclose()
        return None
    return rsd, tunnel.aclose


class _HeartbeatThread:
    """Answer the device's heartbeat from a thread of its own.

    Over Wi-Fi the device sends ``Marco`` every ten seconds and ends every connection from this
    computer when ``Polo`` is not back within about that long again (measured on an iPhone 13,
    iOS 18.5: a fifteen second delay was enough). The library answers from the same event loop that
    receives the backup, where one slow step would cost the whole backup. Here nothing else runs.
    """

    def __init__(self, hostname: str, pair_record: Any) -> None:
        self.hostname, self.pair_record = hostname, pair_record
        self.ready = threading.Event()
        self.error: Optional[BaseException] = None
        self.lost: Optional[str] = None  # why the device stopped the heartbeat, once it has
        self.beats = 0
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional[asyncio.Task[None]] = None
        self._thread = threading.Thread(target=self._run, name="matchstick-heartbeat", daemon=True)

    def start(self, timeout: float = 20.0) -> bool:
        self._thread.start()
        return self.ready.wait(timeout) and self.error is None

    def stop(self) -> None:
        loop, task = self._loop, self._task
        if loop is not None and task is not None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)
        self._thread.join(timeout=10)

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        try:
            self._task = self._loop.create_task(self._answer())
            self._loop.run_until_complete(self._task)
        except BaseException as exc:  # cancelled on stop, or the device went away
            if not isinstance(exc, asyncio.CancelledError) and self.error is None:
                self.error = exc
        finally:
            self.ready.set()
            self._loop.close()

    async def _answer(self) -> None:
        from pymobiledevice3.lockdown import create_using_tcp

        client = service = None
        try:
            try:
                client = await create_using_tcp(
                    hostname=self.hostname, autopair=False, pair_record=self.pair_record, keep_alive=True
                )
                service = await client.start_lockdown_service(HEARTBEAT_SERVICE)
            except BaseException as exc:
                self.error = exc
                raise
            self.ready.set()
            try:
                while True:
                    await service.recv_plist()
                    await service.send_plist({"Command": "Polo"})
                    self.beats += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.lost = f"{type(exc).__name__}: {exc}".strip(": ")
                logging.getLogger(__name__).warning(
                    "the device ended the heartbeat after %d beats (%s); it will now drop this "
                    "computer's connections", self.beats, self.lost,
                )
        finally:
            for closing in (service, client):
                if closing is not None:
                    with contextlib.suppress(BaseException):
                        await asyncio.wait_for(closing.close(), timeout=3)


HEARTBEAT_SERVICE = "com.apple.mobile.heartbeat"


@contextlib.asynccontextmanager
async def steady_heartbeat(lockdown: Any) -> AsyncIterator[Optional[_HeartbeatThread]]:
    """Keep the device's heartbeat answered from its own thread while ``lockdown`` is in use.

    Only for a client that reaches the device directly over Wi-Fi, and only before it has started
    a service. The client's own heartbeat is switched off, because the device keeps one per
    computer and a second one ends the services under the first. Yields None, changing nothing,
    for USB, for the tunnel, and when the library no longer looks the way this expects.
    """
    usable = (
        all(hasattr(lockdown, name) for name in ("_heartbeat", "_ensure_heartbeat", "hostname", "pair_record"))
        and getattr(lockdown, "_heartbeat", None) is None
    )
    if not usable:
        yield None
        return
    thread = _HeartbeatThread(lockdown.hostname, lockdown.pair_record)
    started = await asyncio.get_running_loop().run_in_executor(None, thread.start)
    if not started:
        thread.stop()
        yield None  # the library's own heartbeat takes over, as before
        return
    # A pending future is what the client checks to see that a heartbeat is being answered.
    stand_in = asyncio.get_running_loop().create_future()
    lockdown._heartbeat = stand_in
    try:
        yield thread
    finally:
        if getattr(lockdown, "_heartbeat", None) is stand_in:
            lockdown._heartbeat = None
        stand_in.cancel()
        await asyncio.get_running_loop().run_in_executor(None, thread.stop)


@contextlib.asynccontextmanager
async def open_lockdown(
    udid: str, route: str = ROUTE_AUTO, wifi_browse_timeout: float = WIFI_CONNECT_BROWSE_TIMEOUT
) -> AsyncIterator[tuple[Any, str]]:
    """Connect to a trusted device and yield ``(service_provider, USB|Network)``.

    ``route`` picks the transport: ``usb``, ``wifi``, or ``auto`` (USB when plugged in, since it
    is faster, otherwise Wi-Fi). Over Wi-Fi the device is reached whichever way it is trusted:
    classic lockdown, or the tunnel used by devices paired without a cable. Raises
    `DeviceUnavailableError` when the device cannot be reached that way right now.
    """
    _require_backend()
    if route not in ROUTES:
        raise ValueError(f"unknown route {route!r}")
    provider: Optional[Any] = None
    close: Optional[Callable[[], Awaitable[None]]] = None
    used = ""
    try:
        try:
            if route in (ROUTE_AUTO, ROUTE_USB):
                provider = await _open_usbmux(udid, USB)
                used = USB
            if provider is None and route in (ROUTE_AUTO, ROUTE_WIFI):
                used = NETWORK
                # A usbmuxd with network support (usbmuxd2, netmuxd) lists Wi-Fi devices itself.
                provider = await _open_usbmux(udid, NETWORK)
                if provider is None:
                    provider = await _open_mobdev2(udid, wifi_browse_timeout)
                if provider is None:
                    opened = await _open_remotepairing(udid)
                    if opened is not None:
                        provider, close = opened
        except DeviceError:
            raise
        except Exception as exc:
            raise as_device_error(exc) from exc
        if provider is None:
            if route == ROUTE_USB:
                raise DeviceUnavailableError("The device is not connected by USB.")
            if not await has_trust(udid):
                raise DeviceError(NO_TRUST)
            if route == ROUTE_WIFI:
                raise DeviceUnavailableError(
                    "The device is not available over Wi-Fi. It must be on the same network as this "
                    "computer, with Wi-Fi backups enabled, and awake (iPhones answer most reliably "
                    "while charging)."
                )
            raise DeviceUnavailableError("The device is not connected by USB and was not found on Wi-Fi.")
        yield provider, used
    finally:
        with contextlib.suppress(Exception):
            if close is not None:
                await close()
            elif provider is not None:
                await provider.close()


# ---------------------------------------------------------------------------
# Trust, Wi-Fi switch, encryption
# ---------------------------------------------------------------------------


async def pair(udid: str, timeout: float = 60.0) -> None:
    """Pair over USB. The person must unlock the device and tap Trust within ``timeout`` seconds."""
    _require_backend()
    from pymobiledevice3 import usbmux
    from pymobiledevice3.lockdown import create_using_usbmux

    try:
        mux_device = await usbmux.select_device(udid, connection_type=USB)
        if mux_device is None:
            raise DeviceUnavailableError("Connect the device with a cable to pair it. Pairing cannot be done over Wi-Fi.")
        lockdown = await create_using_usbmux(serial=mux_device.serial, connection_type=USB, autopair=False)
        try:
            if not lockdown.paired:
                await lockdown.pair(timeout=timeout)
                if not await lockdown.validate_pairing():
                    raise DeviceError("Pairing did not complete. Unlock the device, tap Trust, and try again.")
            _cache_pair_record(udid, lockdown.pair_record)
        finally:
            with contextlib.suppress(Exception):
                await lockdown.close()
    except DeviceError:
        raise
    except Exception as exc:
        raise as_device_error(exc) from exc


async def set_wifi_connections(udid: str, enabled: bool) -> None:
    """Flip the device's "show this iPhone when on Wi-Fi" switch (what Finder's checkbox does).

    Turning it on needs the cable: the device only accepts this from a USB host. Turning it
    off also works over Wi-Fi, after which the device stops answering there.
    """
    route = ROUTE_USB if enabled else ROUTE_AUTO
    try:
        async with open_lockdown(udid, route) as (lockdown, _used):
            await lockdown.set_enable_wifi_connections(enabled)
            if bool(await lockdown.get_enable_wifi_connections()) != enabled:
                raise DeviceError("The device did not accept the change. Unlock it and try again.")
    except DeviceUnavailableError as exc:
        if enabled:
            raise DeviceUnavailableError(
                "Connect the device with a cable, unlock it and tap Trust, then enable Wi-Fi backups. "
                "After that the cable is no longer needed."
            ) from exc
        raise
    except DeviceError:
        raise
    except Exception as exc:
        raise as_device_error(exc) from exc


async def will_encrypt(udid: str, route: str = ROUTE_AUTO) -> bool:
    async with open_lockdown(udid, route) as (lockdown, _used):
        try:
            return bool(await lockdown.get_value("com.apple.mobile.backup", "WillEncrypt"))
        except Exception:
            return False


async def change_backup_password(
    udid: str, backup_root: str, old: str = "", new: str = "", route: str = ROUTE_AUTO
) -> None:
    """Turn backup encryption on (``new`` only), off (``old`` only) or change the password (both).

    The passwords go straight to the device over the encrypted connection; they are never put
    on a command line where other users of this computer could read them.
    """
    if not old and not new:
        raise DeviceError("Enter a password.")
    try:
        async with open_lockdown(udid, route) as (lockdown, _used):
            from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service

            async with Mobilebackup2Service(lockdown) as service:
                await service.change_password(backup_root, old=old, new=new)
    except DeviceError:
        raise
    except Exception as exc:
        text = f"{type(exc).__name__} {exc}".lower()
        if "password" in text or "errorcode" in text or "invalid" in text:
            raise DeviceError(
                "The device rejected the password change. Check the current password and try again.",
                details=f"{type(exc).__name__}: {exc}",
            ) from exc
        raise as_device_error(exc) from exc


# ---------------------------------------------------------------------------
# Trust without a cable on this computer
# ---------------------------------------------------------------------------

REQUIRED_PAIR_KEYS = ("HostID", "HostCertificate", "HostPrivateKey", "RootCertificate", "DeviceCertificate")


def _pmd_home() -> Path:
    from pymobiledevice3.common import get_home_folder

    return Path(get_home_folder())


def _pair_record_file(udid: str) -> Path:
    from pymobiledevice3.safe_paths import device_file_path

    return device_file_path(_pmd_home(), udid, ".plist")


async def export_pair_record(udid: str) -> bytes:
    """This computer's pair record for ``udid``, as a plist, to carry to another computer.

    Whoever holds this file can reach the device as this computer can, so treat it like a key.
    """
    _require_backend()
    from pymobiledevice3.pair_records import get_preferred_pair_record

    record = await get_preferred_pair_record(udid, _pmd_home())
    if record is None:
        raise DeviceError(
            "This computer has no pair record for that device. Plug it in, unlock it and tap Trust first "
            "(matchstick pair)."
        )
    missing = [key for key in REQUIRED_PAIR_KEYS if key not in record]
    if missing:
        raise DeviceError(f"The pair record is incomplete (missing {', '.join(missing)}). Pair the device again.")
    return plistlib.dumps(record)


async def import_pair_record(data: bytes, udid: Optional[str] = None, address: Optional[str] = None) -> Device:
    """Adopt a pair record made on another computer, so this one never needs the cable.

    The record is the file Finder, iTunes, usbmuxd or Matchstick wrote when Trust was tapped:
    ``/var/db/lockdown/<UDID>.plist`` on a Mac, ``C:\\ProgramData\\Apple\\Lockdown\\<UDID>.plist``
    on Windows, ``/var/lib/lockdown/<UDID>.plist`` on Linux. The device accepts it from any
    computer. ``address`` is optional: where to find the device when Bonjour cannot.
    """
    _require_backend()
    from matchstick import known_devices
    from pymobiledevice3.lockdown import create_using_tcp

    try:
        record = plistlib.loads(data)
    except Exception as exc:
        raise DeviceError("That file is not a pair record (it is not a property list).", details=str(exc)) from exc
    if not isinstance(record, dict):
        raise DeviceError("That file is not a pair record.")
    missing = [key for key in REQUIRED_PAIR_KEYS if key not in record]
    if missing:
        raise DeviceError(
            f"That file is not a complete pair record (missing {', '.join(missing)}). Use the <UDID>.plist "
            "from the other computer's lockdown folder, or 'matchstick trust export' there."
        )

    if udid is None and address:
        # The record does not name its device. Ask the device at the address: it accepts only its own.
        try:
            lockdown = await asyncio.wait_for(
                create_using_tcp(hostname=address, autopair=False, pair_record=record), timeout=10
            )
        except Exception as exc:
            raise DeviceError(
                f"Nothing answered at {address}. Check the address, that the device is awake, and that "
                "Wi-Fi sync was switched on for it on the other computer. Or name the device with --udid.",
                details=f"{type(exc).__name__}: {exc}",
            ) from exc
        try:
            if not lockdown.paired or not lockdown.udid:
                raise DeviceError(f"The device at {address} did not accept this pair record.")
            udid = lockdown.udid
        finally:
            with contextlib.suppress(Exception):
                await lockdown.close()
    if udid is None:
        raise DeviceError(
            "A pair record does not say which device it is for. Keep the file's original name "
            "(<UDID>.plist), or give --udid, or give --address so the device can be asked."
        )
    udid = canonical_udid(udid)
    if not looks_like_udid(udid):
        raise DeviceError(f"{udid!r} does not look like a device UDID.")

    target = _pair_record_file(udid)
    target.write_bytes(plistlib.dumps(record))
    target.chmod(0o600)
    if address:
        known_devices.update(udid, lambda entry: setattr(entry, "static_address", address))

    device = Device(udid=udid, connection=NETWORK, via=VIA_MOBDEV2, paired=True, transports=[NETWORK])
    lockdown = None
    with contextlib.suppress(Exception):
        lockdown = await _open_mobdev2(udid, WIFI_CONNECT_BROWSE_TIMEOUT)
    if lockdown is None:
        device.transports = []
        device.error = (
            "Saved, but the device is not answering right now. It must be on this network and awake, and "
            "Wi-Fi sync must have been switched on for it on the computer it was plugged into "
            "(Finder: 'Show this iPhone when on Wi-Fi'; iTunes: 'Sync with this iPhone over Wi-Fi'; "
            "or 'matchstick wifi on' there)."
        )
    else:
        try:
            _fill_from_values(device, lockdown.all_values or {})
            device.address = str(getattr(lockdown, "hostname", "") or "")
            device.wifi_enabled = True
        finally:
            with contextlib.suppress(Exception):
                await lockdown.close()
    known_devices.remember([device])
    return device


@dataclass
class TrustEntry:
    udid: str
    kind: str  # VIA_MOBDEV2 (classic pair record) or VIA_REMOTEPAIRING
    name: str = ""
    path: str = ""


def trusted_devices() -> list[TrustEntry]:
    """Devices this computer can reach over Wi-Fi without any further pairing."""
    from matchstick import known_devices

    known = known_devices.load()
    entries: list[TrustEntry] = []
    try:
        home = _pmd_home()
    except Exception:
        return entries
    for file in sorted(home.glob("*.plist")):
        if file.name.startswith("remote_") or not looks_like_udid(file.stem):
            continue
        udid = canonical_udid(file.stem)
        entries.append(TrustEntry(udid, VIA_MOBDEV2, known[udid].name if udid in known else "", str(file)))
    for identifier in remote_records():
        udid = udid_for_remote_record(identifier)
        name = known[udid].name if udid in known else ""
        entries.append(TrustEntry(udid or identifier, VIA_REMOTEPAIRING, name, str(home / f"remote_{identifier}.plist")))
    return entries


def forget_trust(udid: str) -> list[str]:
    """Delete this computer's records for a device. The device itself still lists this computer
    until it is removed there (Settings > General > Transfer or Reset > Reset Location & Privacy)."""
    from matchstick import known_devices

    removed: list[str] = []
    home = _pmd_home()
    record = remote_record_for(udid)
    candidates = [_pair_record_file(udid)]
    if record is not None:
        candidates += [path for path in home.glob(f"remote_{record}*")]
    for path in candidates:
        with contextlib.suppress(OSError):
            path.unlink()
            removed.append(str(path))
    known_devices.forget(udid)
    return removed


async def _learn_remote_device(record: str, fallback: Optional[Device] = None) -> Optional[Device]:
    """Connect through a wireless pairing once to read the device's real UDID, name and version."""
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

    device = fallback or Device(udid="", connection=NETWORK, via=VIA_REMOTEPAIRING, paired=True, transports=[NETWORK])
    tunnel = UserspaceRsdTunnel(serial=record, remotepairing=True)
    try:
        rsd = await asyncio.wait_for(tunnel.aopen(), timeout=45)
    except Exception:
        with contextlib.suppress(Exception):
            await tunnel.aclose()
        return None
    try:
        device.udid = rsd.udid or device.udid
        device.product_type = rsd.product_type or device.product_type
        with contextlib.suppress(Exception):
            device.ios_version = str(rsd.product_version)
        with contextlib.suppress(Exception):
            device.name = str(await asyncio.wait_for(rsd.get_value(key="DeviceName"), 10) or device.name)
    finally:
        with contextlib.suppress(Exception):
            await tunnel.aclose()
    return device if device.udid else None


def _remember_remote(device: Device, record: str) -> None:
    from matchstick import known_devices

    def change(entry: Any) -> None:
        entry.remote_record = record
        entry.name = device.name or entry.name
        entry.product_type = device.product_type or entry.product_type
        entry.ios_version = device.ios_version or entry.ios_version

    known_devices.update(device.udid, change)


async def adopt_remote_records() -> list[Device]:
    """Finish what a wireless pairing could not: learn the UDID behind any record not yet matched
    to a device (the device was asleep when the pairing was confirmed). Needs the device awake."""
    adopted: list[Device] = []
    for identifier in remote_records():
        if udid_for_remote_record(identifier):
            continue
        device = await _learn_remote_device(identifier)
        if device is not None:
            _remember_remote(device, identifier)
            adopted.append(device)
    return adopted


async def pair_wireless(
    on_code: Callable[[str], None],
    on_waiting: Optional[Callable[[float], None]] = None,
    timeout: Optional[float] = 300.0,
    host_name: Optional[str] = None,
    port: int = 0,
) -> Device:
    """Pair with a device over Wi-Fi, no cable: the device starts it, the person types a code.

    Experimental, and only for iOS 27 and later. This computer advertises itself; on the device,
    with Developer Mode on, it appears under Settings > Developer > Paired Macs > Other Devices.
    ``on_code`` receives the 6-digit code to type on the device. Afterwards the device is
    reached through pymobiledevice3's no-root tunnel rather than classic lockdown.
    """
    _require_backend()
    try:
        from pymobiledevice3.remote.tunnel_service import PairableHostInfo, serve_pairable_host
    except ImportError as exc:
        raise DeviceError(
            "This pymobiledevice3 version cannot pair without a cable. Upgrade it (11.66 or newer).",
            details=str(exc),
        ) from exc

    info = PairableHostInfo(name=host_name or socket.gethostname() or "Matchstick")
    try:
        # The device connects in to this computer on ``port`` (0: any free one), so a firewall here
        # has to let that through as well as mDNS.
        result = await serve_pairable_host(
            info, port=port, pin_callback=on_code, timeout=timeout, waiting_callback=on_waiting
        )
    except asyncio.TimeoutError as exc:
        raise DeviceError(
            "No device started pairing. The device only looks for this computer while Settings > Developer > "
            "Paired Macs is open, Developer Mode must be on, and both must be on the same network. A device "
            "that is already paired with this computer does not ask again."
        ) from exc
    except DeviceError:
        raise
    except OSError as exc:
        # Could not advertise or listen at all (mDNS port, IPv6 missing, firewall): say which.
        raise as_device_error(exc) from exc
    except Exception as exc:
        raise DeviceError(
            "Pairing did not complete. Check the code and try again; after several wrong codes the device "
            "makes you wait.",
            details=f"{type(exc).__name__}: {exc}",
        ) from exc

    peer = result.peer_device
    record = peer.udid or peer.account_id
    device = Device(
        udid=canonical_udid(peer.udid) if peer.udid else "", connection=NETWORK, via=VIA_REMOTEPAIRING,
        name=peer.name, product_type=peer.model, paired=True, wifi_enabled=True, transports=[NETWORK],
    )
    confirmed = await _learn_remote_device(record, device)
    if confirmed is None:
        if not device.udid:
            raise DeviceError(
                "Paired, but the device did not answer a test connection, so its identifier is not known yet. "
                "Keep it awake and unlocked on this network and run 'matchstick devices'."
            )
        device.error = "Paired, but the device did not answer a test connection yet. Keep it awake and try a backup."
    _remember_remote(device, record)
    return device
