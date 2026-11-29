"""Readiness checks: is this computer set up for cable-free backups?"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from dataclasses import dataclass

from phosphor_linux import backups, device, schedule, settings, systemd

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Check:
    name: str
    status: str
    detail: str
    fix: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "status": self.status, "detail": self.detail, "fix": self.fix}


def _backend() -> Check:
    version = device.backend_version()
    if version is None:
        return Check(
            "pymobiledevice3", FAIL, "Not installed. It is the library that talks to iPhones and iPads.",
            "pipx inject phosphor-linux pymobiledevice3   (or: pip install pymobiledevice3)",
        )
    major = version.split(".")[0]
    if major.isdigit() and int(major) < 11:
        return Check(
            "pymobiledevice3", WARN, f"Version {version} is older than this app was written for (11+).",
            "pipx upgrade --include-injected phosphor-linux   (or: pip install -U pymobiledevice3)",
        )
    return Check("pymobiledevice3", OK, f"Version {version}")


async def _usbmuxd() -> Check:
    try:
        devices = await device.list_usbmux()
    except device.BackendMissingError:
        return Check("usbmuxd (USB)", FAIL, "Cannot check without pymobiledevice3.")
    except Exception as exc:
        return Check(
            "usbmuxd (USB)", WARN,
            "Not running. That is normal while no device is plugged in: on most systems it starts when "
            "one is connected. It is only needed for the cable. A computer that never sees the cable, "
            "such as a server, can do without it: bring trust over with 'phosphor-linux trust import', "
            f"or on iOS 27+ use 'phosphor-linux pair --wireless'. ({type(exc).__name__})",
            "If you do want USB here and plugging a device in does not start it, install the 'usbmuxd' "
            "package, or start it by hand: sudo systemctl start usbmuxd",
        )
    count = len(devices)
    return Check("usbmuxd (USB)", OK, f"Running, {count} device{'s' if count != 1 else ''} attached")


async def _mdns() -> Check:
    name = "Wi-Fi discovery (mDNS)"
    try:
        from pymobiledevice3 import bonjour
    except ImportError:
        return Check(name, FAIL, "Cannot check without pymobiledevice3.")
    fix = (
        "Allow multicast DNS in your firewall: UDP port 5353 in and out. "
        "ufw: sudo ufw allow mdns   firewalld: sudo firewall-cmd --permanent --add-service=mdns && sudo firewall-cmd --reload"
    )
    try:
        sent, errors = await asyncio.wait_for(bonjour.probe_multicast(), timeout=10)
        if bonjour.is_multicast_blocked(sent, errors):
            return Check(name, FAIL, "Multicast queries could not be sent, so devices on Wi-Fi cannot be found.", fix)
    except AttributeError:
        return Check(name, OK, "Could not be probed with this pymobiledevice3 version; assuming it works.")
    except Exception as exc:
        message = device.describe_exception(exc)[0]
        return Check(name, WARN, message, "" if "IPv6" in message else fix)
    return Check(
        name, OK,
        "Multicast queries can be sent. If a paired device still does not appear on Wi-Fi, a firewall "
        "may be dropping the replies.",
        fix,
    )


def _pair_records() -> Check:
    name = "Trusted devices"
    entries = device.trusted_devices()
    if entries:
        wireless = sum(1 for entry in entries if entry.kind == device.VIA_REMOTEPAIRING)
        detail = f"{len(entries)} device{'s' if len(entries) != 1 else ''} can be reached without further pairing"
        if wireless:
            detail += f" ({wireless} paired without a cable)"
        return Check(name, OK, detail)
    return Check(
        name, WARN, "None yet. A device is recognised over Wi-Fi by a record made when it was first trusted.",
        "With a cable here: 'phosphor-linux pair' then 'phosphor-linux wifi on'. No cable here: "
        "'phosphor-linux trust import <UDID>.plist' with the record from a computer that already trusts "
        "the device, or on iOS 27+ 'phosphor-linux pair --wireless'.",
    )


def _backup_folder() -> Check:
    name = "Backup folder"
    root = settings.load().active_backup_dir
    ok, reason = backups.validate_backup_directory(root, create_if_missing=False) if root.exists() else (True, None)
    if not root.exists():
        volume = backups.unmounted_volume_name(root)
        if volume:
            return Check(name, WARN, f'{root} is on the drive "{volume}", which is not mounted right now.')
        return Check(name, OK, f"{root} (will be created by the first backup)")
    if not ok:
        return Check(name, FAIL, reason or f"{root} is not usable.", "Choose another folder in Settings.")
    warning = backups.backup_directory_warning(root)
    free = backups.free_space(root)
    detail = f"{root}" + (f", {backups.format_size(free)} free" if free is not None else "")
    if warning:
        return Check(name, WARN, f"{detail}. {warning}")
    return Check(name, OK, detail)


def _timer() -> Check:
    name = "Background schedule"
    status = systemd.status()
    wanted = schedule.any_enabled()
    if not status.available:
        return Check(name, WARN if wanted else OK, status.detail)
    if not wanted:
        return Check(name, OK, "No schedule is enabled, so the background timer is off.")
    if not status.running:
        return Check(
            name, FAIL, "A schedule is enabled but the background timer is not running." + (f" {status.detail}" if status.detail else ""),
            "phosphor-linux schedule timer install",
        )
    if status.linger is False:
        return Check(
            name, WARN,
            "The timer only runs while you are logged in. On a server that means it stops when your SSH "
            "session ends. Allow your user's services to linger so it keeps running.",
            systemd.linger_command(),
        )
    return Check(name, OK, f"Timer is running and checks every {schedule.TICK_MINUTES} minutes")


def has_desktop_session() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _notifications() -> Check:
    name = "Notifications"
    config = settings.load()
    if config.notify_command:
        return Check(name, OK, "A command of yours is run when a scheduled backup starts, completes or fails")
    desktop = bool(shutil.which("notify-send")) and has_desktop_session()
    if config.notifications and desktop:
        return Check(name, OK, "Desktop notifications (notify-send)")
    why = "Notifications are switched off" if not config.notifications else "There is no desktop here to show a notification on"
    return Check(
        name, WARN,
        f"{why}, so nothing tells you when a scheduled backup starts. iOS waits for the device passcode "
        "before a backup begins, so you would have to notice the prompt on the device by yourself.",
        "Have a command run instead, for example a push to your phone: phosphor-linux settings "
        "--notify-command 'curl -s -d \"$PHOSPHOR_TITLE: $PHOSPHOR_MESSAGE\" https://ntfy.sh/<your-topic>'",
    )


async def run_checks() -> list[Check]:
    checks = [_backend()]
    usb, mdns = await asyncio.gather(_usbmuxd(), _mdns())
    checks += [usb, mdns]
    for probe in (_pair_records, _backup_folder, _timer, _notifications):
        with contextlib.suppress(Exception):
            checks.append(probe())
    return checks
