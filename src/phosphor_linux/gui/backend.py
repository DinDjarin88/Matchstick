"""What the window needs from the device layer, with a stand-in for trying the app without a phone."""

from __future__ import annotations

import asyncio
import copy
import sys
from typing import Callable, Optional

from phosphor_linux import backup_job, device
from phosphor_linux.backup_job import BackupRequest
from phosphor_linux.models import NETWORK, USB, Device


class Backend:
    """The real thing: pymobiledevice3 through `phosphor_linux.device`."""

    demo = False

    async def list_usbmux(self) -> list[Device]:
        return await device.list_usbmux()

    async def fill_details(self, target: Device) -> None:
        await device.fill_details(target)

    async def scan_wifi(self) -> list[Device]:
        return await device.scan_wifi()

    async def pair(self, udid: str) -> None:
        await device.pair(udid, timeout=60)

    async def set_wifi(self, udid: str, enabled: bool) -> None:
        await device.set_wifi_connections(udid, enabled)

    async def change_password(self, udid: str, root: str, old: str, new: str) -> None:
        await device.change_backup_password(udid, root, old=old, new=new)

    async def pair_wireless(self, on_code: Callable[[str], None]) -> Device:
        return await device.pair_wireless(on_code)

    async def import_trust(self, data: bytes, udid: Optional[str], address: Optional[str]) -> Device:
        return await device.import_pair_record(data, udid=udid, address=address)

    def backup_command(self, request: BackupRequest) -> list[str]:
        return backup_job.backup_command(request)


class DemoBackend(Backend):
    """Invented devices and pretend backups, for looking around the app (``--demo``).

    Nothing here touches a real device, and backups it "makes" are tiny placeholder folders.
    """

    demo = True

    def __init__(self) -> None:
        self._devices = [
            Device(udid="00008140-001A2B3C4D5E6F70", connection=USB, name="Sam’s iPhone", product_type="iPhone17,3",
                   ios_version="26.1", paired=True, wifi_enabled=True, will_encrypt=True, transports=[USB, NETWORK],
                   address="192.168.1.42"),
            Device(udid="00008112-000F1E2D3C4B5A69", connection=NETWORK, via="mobdev2", name="Kitchen iPad",
                   product_type="iPad16,3", ios_version="26.0", paired=True, wifi_enabled=True, will_encrypt=False,
                   transports=[NETWORK], address="192.168.1.57"),
            Device(udid="00008130-00112233445566AA", connection=USB, name="Work iPhone", product_type="iPhone16,1",
                   ios_version="18.6", paired=False, transports=[USB]),
        ]

    def _find(self, udid: str) -> Optional[Device]:
        return next((d for d in self._devices if d.udid == udid), None)

    async def list_usbmux(self) -> list[Device]:
        await asyncio.sleep(0.05)
        return [
            Device(udid=d.udid, connection=USB, transports=[USB])
            for d in self._devices if USB in d.transports
        ]

    async def fill_details(self, target: Device) -> None:
        source = self._find(target.udid)
        if source is None:
            return
        for name in ("name", "product_type", "ios_version", "paired", "wifi_enabled", "will_encrypt"):
            setattr(target, name, getattr(source, name))

    async def scan_wifi(self) -> list[Device]:
        await asyncio.sleep(0.3)
        found = []
        for d in self._devices:
            if NETWORK in d.transports and d.wifi_enabled and d.paired:
                clone = copy.deepcopy(d)
                clone.connection, clone.transports = NETWORK, [NETWORK]
                clone.via = d.via if d.via == device.VIA_REMOTEPAIRING else device.VIA_MOBDEV2
                found.append(clone)
        return found

    async def pair(self, udid: str) -> None:
        await asyncio.sleep(1.5)
        target = self._find(udid)
        if target is not None:
            target.paired, target.wifi_enabled, target.will_encrypt = True, False, False

    async def set_wifi(self, udid: str, enabled: bool) -> None:
        await asyncio.sleep(0.6)
        target = self._find(udid)
        if target is None:
            return
        target.wifi_enabled = enabled
        if enabled and NETWORK not in target.transports:
            target.transports.append(NETWORK)
            target.address = "192.168.1.63"
        if not enabled and NETWORK in target.transports:
            target.transports.remove(NETWORK)

    async def change_password(self, udid: str, root: str, old: str, new: str) -> None:
        await asyncio.sleep(0.8)
        target = self._find(udid)
        if target is not None:
            target.will_encrypt = bool(new)

    async def pair_wireless(self, on_code: Callable[[str], None]) -> Device:
        await asyncio.sleep(1.0)
        on_code("482913")
        await asyncio.sleep(2.5)
        guest = Device(udid="00008150-000A1B2C3D4E5F60", connection=NETWORK, via=device.VIA_REMOTEPAIRING,
                       name="Guest iPad", product_type="iPad16,1", ios_version="27.1", paired=True,
                       wifi_enabled=True, will_encrypt=False, transports=[NETWORK], address="192.168.1.71")
        if self._find(guest.udid) is None:
            self._devices.append(guest)
        return copy.deepcopy(guest)

    async def import_trust(self, data: bytes, udid: Optional[str], address: Optional[str]) -> Device:
        await asyncio.sleep(0.8)
        imported = Device(udid=udid or "00008120-000B2C3D4E5F6A71", connection=NETWORK, via=device.VIA_MOBDEV2,
                          name="Imported iPhone", product_type="iPhone16,2", ios_version="26.2", paired=True,
                          wifi_enabled=True, will_encrypt=False, transports=[NETWORK], address=address or "192.168.1.80")
        if self._find(imported.udid) is None:
            self._devices.append(imported)
        return copy.deepcopy(imported)

    def backup_command(self, request: BackupRequest) -> list[str]:
        target = self._find(request.udid)
        return [
            sys.executable, "-m", "phosphor_linux.gui.demo_worker", request.udid,
            "--root", str(request.root), "--mode", request.mode, "--route", request.route,
            "--name", target.name if target else "Demo device",
            "--product", target.product_type if target else "iPhone17,3",
            "--ios", target.ios_version if target else "26.1",
            "--encrypted", "1" if target and target.will_encrypt else "0",
        ]
