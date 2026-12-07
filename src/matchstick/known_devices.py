"""A small memory of devices seen before: name, model, where to find them.

It lets the app name a device that is not reachable right now (for its schedule), gives the
Wi-Fi path an address to try when Bonjour discovery finds nothing, and records which devices
were paired without a cable.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass, field, fields
from typing import Callable, Iterable, Optional

from matchstick import paths, store
from matchstick.models import Device


@dataclass
class KnownDevice:
    udid: str
    name: str = ""
    product_type: str = ""
    ios_version: str = ""
    address: str = ""  # last address it answered on over Wi-Fi
    # Addresses the person set, tried in order whenever Bonjour does not find the device. Several
    # are separated by commas: one per network the device may be on (home Wi-Fi, a VPN address).
    static_address: str = ""
    remote_record: str = ""  # identifier of its wireless (RemotePairing) record, when paired without a cable
    last_seen: str = ""
    # What the device said about itself when it was last reachable (see `Device.details`), kept so
    # that it can still be shown while the device is away.
    details: dict = field(default_factory=dict)


def split_addresses(text: str) -> list[str]:
    """The addresses in a ``static_address`` value, in order, without repeats."""
    return list(dict.fromkeys(part for part in str(text or "").replace(",", " ").split() if part))


_TEXT_FIELDS = tuple(f.name for f in fields(KnownDevice) if f.name not in ("udid", "details"))


def _file():
    return paths.state_dir() / "devices.json"


def load() -> dict[str, KnownDevice]:
    raw = store.read_json(_file(), {})
    known: dict[str, KnownDevice] = {}
    if isinstance(raw, dict):
        for udid, item in raw.items():
            if isinstance(item, dict):
                details = item.get("details")
                known[udid] = KnownDevice(
                    udid=udid, **{k: str(item.get(k) or "") for k in _TEXT_FIELDS},
                    details={str(k): str(v) for k, v in details.items()} if isinstance(details, dict) else {},
                )
    return known


def _save(known: dict[str, KnownDevice]) -> None:
    store.write_json(_file(), {udid: {k: v for k, v in asdict(e).items() if k != "udid"} for udid, e in known.items()})


def get(udid: str) -> Optional[KnownDevice]:
    return load().get(udid)


def update(udid: str, change: Callable[[KnownDevice], None]) -> KnownDevice:
    """Create or change one entry under the file lock."""
    path = _file()
    with store.file_lock(store.lock_path_for(path)):
        known = load()
        entry = known.get(udid) or KnownDevice(udid=udid)
        change(entry)
        known[udid] = entry
        _save(known)
        return entry


def remember(devices: Iterable[Device]) -> None:
    """Record what a scan just saw. Only paired devices are kept: the rest are passers-by."""
    seen = [d for d in devices if d.paired and d.udid]
    if not seen:
        return
    path = _file()
    with store.file_lock(store.lock_path_for(path)):
        known = load()
        changed = False
        stamp = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        for d in seen:
            previous = known.get(d.udid) or KnownDevice(udid=d.udid)
            entry = KnownDevice(
                udid=d.udid,
                name=d.name or previous.name,
                product_type=d.product_type or previous.product_type,
                ios_version=d.ios_version or previous.ios_version,
                address=d.address or previous.address,
                static_address=previous.static_address,
                remote_record=previous.remote_record,
                last_seen=stamp,
                details={**previous.details, **d.details},
            )
            same = (previous.name, previous.product_type, previous.ios_version, previous.address) == (
                entry.name, entry.product_type, entry.ios_version, entry.address
            ) and bool(previous.details) == bool(entry.details)
            # Refresh the timestamp at most hourly so an idle window does not rewrite the file all day.
            if d.udid not in known or not same or previous.last_seen[:13] != stamp[:13]:
                known[d.udid] = entry
                changed = True
        if changed:
            _save(known)


def forget(udid: str) -> None:
    path = _file()
    with store.file_lock(store.lock_path_for(path)):
        known = load()
        if known.pop(udid, None) is not None:
            _save(known)
