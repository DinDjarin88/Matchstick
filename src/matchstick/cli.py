"""Command line: everything the window can do, plus the entry points the timer and the
window use to run backups in their own process."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import getpass
import json
import os
import socket
import sys
from pathlib import Path
from typing import Any, Optional

from matchstick import (
    __version__, backup_job, backups, device, doctor, known_devices, notify, schedule, settings, systemd, web, webauth,
)
from matchstick.backup_job import BackupRequest


class CliError(Exception):
    pass


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


def _when(value: Optional[dt.datetime]) -> str:
    return value.astimezone().strftime("%Y-%m-%d %H:%M") if value else "never"


def _backup_root(args: argparse.Namespace) -> Path:
    override = getattr(args, "backup_dir", None)
    return Path(override).expanduser() if override else settings.load().active_backup_dir


# ---------------------------------------------------------------------------
# Picking a device
# ---------------------------------------------------------------------------


def _known_names() -> dict[str, str]:
    """UDID -> name for devices we have heard of: seen before, backed up, or scheduled."""
    names: dict[str, str] = {udid: item.name for udid, item in known_devices.load().items() if item.name}
    try:
        for backup in backups.discover(settings.load().active_backup_dir):
            if backup.udid:
                names[backup.udid] = backup.device_name
    except backups.BackupError:
        pass
    for item in schedule.load():
        if item.target_name:
            names[item.target_udid] = item.target_name
    return names


def _match(query: str, candidates: dict[str, str]) -> list[str]:
    q = query.lower()
    exact = [u for u in candidates if device.same_udid(u, query)]
    if exact:
        return exact
    return [u for u, name in candidates.items() if u.lower().endswith(q) or name.lower() == q]


async def _resolve_udid(query: Optional[str], live: bool = True, include_wifi: bool = True) -> tuple[str, str]:
    """Turn what was typed (a UDID, the tail of one, a device name, or nothing) into (udid, name)."""
    known = _known_names()
    if query:
        matches = _match(query, known)
        if len(matches) == 1:
            return matches[0], known[matches[0]]
    if not live:
        if query:
            return query, known.get(query, "")
        raise CliError("Say which device: give its UDID or name (see: matchstick devices).")

    discovery = await device.discover(include_wifi=include_wifi)
    visible = {d.udid: d.display_name for d in discovery.devices}
    if query:
        matches = _match(query, visible)
        if len(matches) == 1:
            return matches[0], visible[matches[0]]
        if len(matches) > 1:
            raise CliError(f"'{query}' matches more than one device. Use the full UDID.")
        return query, known.get(query, "")  # not visible now; the operation will say so itself
    if len(visible) == 1:
        udid = next(iter(visible))
        return udid, visible[udid]
    if not visible:
        hint = f" ({discovery.usbmux_error})" if discovery.usbmux_error else ""
        raise CliError(f"No device found over USB or Wi-Fi.{hint}")
    listing = "\n".join(f"  {udid}  {name}" for udid, name in visible.items())
    raise CliError(f"More than one device is available. Say which one:\n{listing}")


# ---------------------------------------------------------------------------
# devices / pair / wifi / encryption
# ---------------------------------------------------------------------------


async def cmd_devices(args: argparse.Namespace) -> int:
    if not args.no_wifi:
        await device.adopt_remote_records()
    discovery = await device.discover(include_wifi=not args.no_wifi)
    if args.json:
        _print_json({
            "devices": [d.to_dict() for d in discovery.devices],
            "usbmux_ok": discovery.usbmux_ok,
            "usbmux_error": discovery.usbmux_error,
            "wifi_scanned": discovery.wifi_scanned,
            "wifi_error": discovery.wifi_error,
        })
        return 0
    if discovery.usbmux_error:
        print(f"USB: {discovery.usbmux_error}", file=sys.stderr)
    if discovery.wifi_error:
        print(f"Wi-Fi: {discovery.wifi_error}", file=sys.stderr)
    if not discovery.devices:
        print("No devices found. Plug one in, or enable Wi-Fi backups on a trusted device (matchstick wifi on).")
        return 0
    for d in discovery.devices:
        routes = " + ".join("Wi-Fi" if t == "Network" else t for t in d.transports) or d.connection
        trust = "trusted" if d.paired else "NOT TRUSTED (run: matchstick pair)"
        if d.via == device.VIA_REMOTEPAIRING and not d.on_usb:
            trust = "paired without a cable"
        switch = {True: "on", False: "off", None: "unknown"}
        print(f"{d.display_name}  [{routes}]")
        print(f"    {d.model}, iOS {d.ios_version or '?'}, {trust}")
        print(f"    Wi-Fi backups: {switch[d.wifi_enabled]}   encryption: {switch[d.will_encrypt]}")
        print(f"    UDID: {d.udid}" + (f"   address: {d.address}" if d.address else ""))
        if d.error:
            print(f"    note: {d.error}")
    return 0


async def cmd_pair(args: argparse.Namespace) -> int:
    if args.wireless:
        return await _pair_wireless(args)
    udid, name = await _resolve_udid(args.device, include_wifi=False)
    print(f"Pairing with {name or udid}. Unlock the device and tap Trust when it asks…")
    await device.pair(udid, timeout=args.timeout or 60)
    print("Paired. This computer is now trusted by the device.")
    return 0


async def _pair_wireless(args: argparse.Namespace) -> int:
    host = args.name or socket.gethostname() or "Matchstick"
    print("Pairing without a cable. This is experimental and needs iOS or iPadOS 27 or later.\n")
    print("On the device:")
    print("  1. Turn on Developer Mode: Settings > Privacy & Security > Developer Mode (the device restarts).")
    print("  2. Join the same Wi-Fi network as this computer.")
    print(f'  3. Open Settings > Developer > Paired Macs. "{host}" appears under Other Devices.')
    print("  4. Tap it, choose Pair, and type the code that will be shown here.")
    print("If this computer runs a firewall, it must allow mDNS (UDP 5353) and the device connecting in"
          + (f" on TCP port {args.port}.\n" if args.port else " (use --port to pick the port).\n"))
    print("Waiting for the device (Ctrl+C to stop)…", flush=True)

    def on_code(code: str) -> None:
        print(f"\n    Code to type on the device:  {code}\n", flush=True)

    def on_waiting(elapsed: float) -> None:
        print(f"  still waiting ({int(elapsed)} s): no device has started pairing yet", flush=True)

    # A wireless pairing made earlier whose device was asleep at the time is completed here.
    for adopted in await device.adopt_remote_records():
        print(f"Finished an earlier pairing: {adopted.display_name} ({adopted.udid})")
    paired = await device.pair_wireless(
        on_code, on_waiting, timeout=args.timeout or 300, host_name=host, port=args.port or 0
    )
    print(f"Paired with {paired.display_name} ({paired.model}" + (f", iOS {paired.ios_version}" if paired.ios_version else "") + ").")
    print(f"UDID: {paired.udid}")
    if paired.error:
        print(f"Note: {paired.error}")
    print("Next: matchstick backup --wifi   (the first backup is a full one and can take a long time)")
    return 0


# ---------------------------------------------------------------------------
# trust: moving a pairing between computers
# ---------------------------------------------------------------------------


async def cmd_trust(args: argparse.Namespace) -> int:
    action = args.action

    if action == "list":
        await device.adopt_remote_records()
        entries = device.trusted_devices()
        known = known_devices.load()
        if args.json:
            _print_json([entry.__dict__ for entry in entries])
            return 0
        if not entries:
            print("This computer does not hold trust for any device yet.")
            print("  With a cable here:        matchstick pair, then matchstick wifi on")
            print("  From another computer:    matchstick trust import <UDID>.plist")
            print("  No cable (iOS 27+):       matchstick pair --wireless")
            return 0
        kinds = {device.VIA_MOBDEV2: "pair record (Trust prompt)", device.VIA_REMOTEPAIRING: "paired without a cable"}
        for entry in entries:
            print(f"{entry.name or 'Unnamed device'}  [{kinds.get(entry.kind, entry.kind)}]")
            print(f"    UDID: {entry.udid}")
            static = known[entry.udid].static_address if entry.udid in known else ""
            if static:
                print(f"    address: {static}")
        return 0

    if action == "export":
        udid, name = await _resolve_udid(args.device, include_wifi=False)
        data = await device.export_pair_record(udid)
        target = Path(args.output).expanduser() if args.output else Path.cwd() / f"{udid}.plist"
        if target.is_dir():
            target = target / f"{udid}.plist"
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        os.chmod(target, 0o600)
        print(f"Pair record for {name or udid} written to {target}")
        print("Whoever has this file can reach the device as this computer can: move it over a secure")
        print("channel (scp) and delete stray copies. On the other computer:")
        print(f"  matchstick trust import {target.name}")
        if not args.no_wifi_check:
            try:
                await device.set_wifi_connections(udid, True)
                print("Wi-Fi backups are switched on for the device, so it will answer without the cable.")
            except device.DeviceError as exc:
                print(f"Wi-Fi backups could not be switched on now ({exc.message})")
                print("Plug the device in here and run: matchstick wifi on")
        return 0

    if action == "import":
        source = Path(args.file).expanduser()
        try:
            data = source.read_bytes()
        except OSError as exc:
            raise CliError(f"Cannot read {source}: {exc.strerror or exc}") from exc
        udid = args.udid or (source.stem if device.looks_like_udid(source.stem) else None)
        imported = await device.import_pair_record(data, udid=udid, address=args.address)
        print(f"Trust imported for {imported.display_name}.")
        print(f"UDID: {imported.udid}")
        if imported.error:
            print(f"Note: {imported.error}")
            return 0
        print(f"The device answered over Wi-Fi ({imported.model}, iOS {imported.ios_version or '?'}).")
        print("Next: matchstick backup --wifi")
        return 0

    if action == "forget":
        udid, name = await _resolve_udid(args.device, live=False)
        if not args.yes:
            answer = input(f"Remove this computer's trust records for {name or udid}? [y/N] ")
            if answer.strip().lower() not in ("y", "yes"):
                print("Nothing was removed.")
                return 1
        removed = device.forget_trust(udid)
        print(f"Removed {len(removed)} record{'s' if len(removed) != 1 else ''}." if removed else "There was nothing to remove.")
        print("The device still lists this computer until you remove it there:")
        print("  Settings > General > Transfer or Reset > Reset > Reset Location & Privacy")
        return 0
    raise CliError(f"unknown action {action}")


async def cmd_address(args: argparse.Namespace) -> int:
    udid, name = await _resolve_udid(args.device, live=False)
    label = name or udid
    known = known_devices.get(udid)
    if args.clear:
        known_devices.update(udid, lambda entry: setattr(entry, "static_address", ""))
        print(f"{label}: no fixed address. The device is found by Bonjour, then at its last known address.")
        return 0
    if not args.host:
        fixed = known.static_address if known else ""
        last = known.address if known else ""
        print(f"{label}: fixed address {fixed or 'not set'}" + (f", last seen at {last}" if last else ""))
        return 0
    hosts = known_devices.split_addresses(" ".join(args.host))
    known_devices.update(udid, lambda entry: setattr(entry, "static_address", ", ".join(hosts)))
    where = hosts[0] if len(hosts) == 1 else "these addresses, in this order: " + ", ".join(hosts)
    print(f"{label}: will be looked for at {where} whenever Bonjour does not find it.")
    if await device.has_pair_record(udid):
        answered = False
        for host in hosts:
            probed = await device.probe_address(udid, host)
            answered = answered or probed is not None
            if len(hosts) > 1:
                print(f"  {host}: " + ("answered just now" if probed is not None else "no answer just now"))
            elif probed is not None:
                print(f"It answered there just now ({probed.display_name}).")
        if not answered:
            print("It did not answer just now. Check the address, and that the device is awake and has")
            print("Wi-Fi backups switched on. Give it a DHCP reservation on your router so the address stays put.")
    else:
        print("Note: this computer holds no pair record for that device yet (matchstick trust import).")
    return 0


async def cmd_wifi(args: argparse.Namespace) -> int:
    enable = args.state == "on"
    udid, name = await _resolve_udid(args.device, include_wifi=not enable)
    await device.set_wifi_connections(udid, enable)
    label = name or udid
    if enable:
        print(f"Wi-Fi backups are on for {label}. You can unplug it: it will appear over Wi-Fi when it is")
        print("on the same network as this computer.")
    else:
        print(f"Wi-Fi backups are off for {label}.")
    return 0


async def cmd_encryption(args: argparse.Namespace) -> int:
    udid, name = await _resolve_udid(args.device)
    label = name or udid
    root = _backup_root(args)
    if args.action == "status":
        print("on" if await device.will_encrypt(udid) else "off")
        return 0
    root.mkdir(parents=True, exist_ok=True)
    if args.action == "on":
        new = getpass.getpass("New backup password: ")
        if not new or new != getpass.getpass("Repeat it: "):
            raise CliError("The passwords were empty or did not match.")
        print("Confirm on the device if it asks for its passcode…")
        await device.change_backup_password(udid, str(root), new=new)
        print(f"Backup encryption is on for {label}. Keep the password safe: it cannot be recovered.")
    elif args.action == "off":
        old = getpass.getpass("Current backup password: ")
        await device.change_backup_password(udid, str(root), old=old)
        print(f"Backup encryption is off for {label}.")
    else:
        old = getpass.getpass("Current backup password: ")
        new = getpass.getpass("New backup password: ")
        if not new or new != getpass.getpass("Repeat it: "):
            raise CliError("The passwords were empty or did not match.")
        await device.change_backup_password(udid, str(root), old=old, new=new)
        print(f"Backup password changed for {label}.")
    return 0


# ---------------------------------------------------------------------------
# backup
# ---------------------------------------------------------------------------


def _human_emitter() -> backup_job.Emit:
    tty = sys.stderr.isatty()
    state = {"progress_shown": False}

    def emit(event: dict[str, Any]) -> None:
        kind = event.get("event")
        if kind == "status":
            if state["progress_shown"] and tty:
                sys.stderr.write("\n")
                state["progress_shown"] = False
            print(event.get("text", ""), file=sys.stderr, flush=True)
        elif kind == "progress":
            percent = float(event.get("percent", 0))
            if tty:
                filled = int(percent / 100 * 30)
                sys.stderr.write(f"\r  [{'#' * filled}{'.' * (30 - filled)}] {percent:5.1f}%")
                sys.stderr.flush()
                state["progress_shown"] = True
            elif int(percent) % 10 == 0 and state.get("last") != int(percent):
                state["last"] = int(percent)
                print(f"  {int(percent)}%", file=sys.stderr, flush=True)

    return emit


def cmd_backup(args: argparse.Namespace) -> int:
    config = settings.load()
    stall_minutes = config.stall_timeout_minutes if args.stall_timeout is None else max(0, args.stall_timeout)
    if args.json:
        # The window and the scheduler always pass an exact UDID; no discovery, no prose.
        if not args.device:
            raise CliError("--json needs a device UDID.")
        udid = device.canonical_udid(args.device)
    else:
        udid, name = asyncio.run(_resolve_udid(args.device, include_wifi=args.route != device.ROUTE_USB))
        print(f"Device: {name or udid}", file=sys.stderr)
    request = BackupRequest(
        udid=udid, root=_backup_root(args), mode=args.mode, route=args.route,
        discard_incomplete=args.discard_incomplete, stall_timeout=stall_minutes * 60,
    )
    if args.resume_wait is not None:
        request.resume_wait = max(0, args.resume_wait) * 60
    if args.json:
        emit = backup_job.json_emitter()
        outcome = backup_job.run_backup_process(request, emit)
        emit({"event": "result", **outcome.to_dict()})
        return outcome.exit_code

    outcome = backup_job.run_backup_process(request, _human_emitter())
    if sys.stderr.isatty():
        sys.stderr.write("\n")
    if outcome.ok:
        print(f"Backup complete: {outcome.path}")
        return outcome.exit_code
    print(f"{outcome.title}: {outcome.message}", file=sys.stderr)
    if outcome.details:
        print(f"Details:\n{outcome.details}", file=sys.stderr)
    if outcome.recovery == backup_job.RECOVER_DELETE_INCOMPLETE:
        print("To clear it and start again: add --discard-incomplete --mode full", file=sys.stderr)
    elif outcome.resumable:
        print("What was saved so far is kept. Run the same command again to continue.", file=sys.stderr)
    elif outcome.recovery == backup_job.RECOVER_RUN_FULL:
        print("To make the first full backup: add --mode full", file=sys.stderr)
    return outcome.exit_code


# ---------------------------------------------------------------------------
# backups (the library)
# ---------------------------------------------------------------------------


def _find_backup(root: Path, query: str) -> backups.BackupInfo:
    found = backups.discover(root)
    q = query.lower()
    matches = [b for b in found if b.id.lower() == q or b.udid.lower() == q]
    if not matches:
        matches = [b for b in found if b.id.lower().endswith(q) or b.udid.lower().endswith(q) or b.device_name.lower() == q]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise CliError(f"No backup matches '{query}' in {root}.")
    raise CliError(f"'{query}' matches more than one backup. Use the full identifier.")


def cmd_backups(args: argparse.Namespace) -> int:
    root = _backup_root(args)
    action = args.action

    if action == "list":
        found = backups.discover(root)
        if args.sizes:
            found = [b.with_size(backups.directory_size(b.path)) for b in found]
        incomplete = backups.find_incomplete(root)
        if args.json:
            _print_json({"folder": str(root), "backups": [b.to_dict() for b in found], "incomplete": [str(p) for p in incomplete]})
            return 0
        print(f"Backup folder: {root}")
        if not found and not incomplete:
            print("No backups yet.")
        for b in found:
            flags = ", ".join(filter(None, ["encrypted" if b.is_encrypted else "not encrypted", f"{b.app_count} apps"]))
            size = f", {backups.format_size(b.size)}" if b.size is not None else ""
            print(f"{b.device_name}  ({b.model}, iOS {b.ios_version or '?'})")
            print(f"    last backup: {_when(b.last_backup_date)}{size}, {flags}")
            print(f"    id: {b.id}")
        for path in incomplete:
            print(f"INCOMPLETE  {path}  (clear with: matchstick backups clean {path.name})")
        return 0

    if action == "delete":
        backup = _find_backup(root, args.backup)
        how = "permanently delete" if args.permanent else "move to the trash"
        if not args.yes:
            answer = input(f"{how.capitalize()} the backup of {backup.identity_label}? [y/N] ")
            if answer.strip().lower() not in ("y", "yes"):
                print("Nothing was deleted.")
                return 1
        try:
            backups.delete_backup(backup, permanent=args.permanent)
        except backups.TrashUnavailableError as exc:
            raise CliError(f"{exc}\nTo delete it for good instead, add --permanent.") from exc
        print("Deleted." if args.permanent else "Moved to the trash.")
        return 0

    if action == "clean":
        try:
            removed = backups.delete_incomplete(args.backup, root, permanent=args.permanent)
        except backups.TrashUnavailableError as exc:
            raise CliError(f"{exc}\nTo delete it for good instead, add --permanent.") from exc
        print(f"Removed {removed}." if removed else "There is no incomplete backup for that device.")
        return 0

    if action == "export":
        backup = _find_backup(root, args.backup)
        path = backups.export_archive(backup, Path(args.destination).expanduser(), progress=lambda t: print(t, file=sys.stderr))
        print(path)
        return 0

    if action == "import":
        path = backups.import_archive(Path(args.archive).expanduser(), root, progress=lambda t: print(t, file=sys.stderr))
        print(path)
        return 0
    raise CliError(f"unknown action {action}")


# ---------------------------------------------------------------------------
# schedule
# ---------------------------------------------------------------------------


def _print_timer(status: systemd.TimerStatus) -> None:
    if not status.available:
        print(f"Background timer: unavailable. {status.detail}")
        return
    state = "running" if status.running else ("installed but stopped" if status.installed else "not installed")
    print(f"Background timer: {state}" + (f" ({status.detail})" if status.detail else ""))
    if status.running and status.linger is False:
        print(f"  It stops when you log out. To keep it running: {systemd.linger_command()}")


def _sync_timer(quiet: bool = False) -> None:
    status = systemd.sync(schedule.any_enabled())
    if not quiet:
        _print_timer(status)


def _print_schedule(item: schedule.Schedule) -> None:
    state = "on " if item.enabled else "off"
    print(f"[{state}] {item.label}: {item.describe()}, {'incremental' if item.incremental_only else 'full every time'}")
    print(f"      last: {_when(item.last_run_date)}   next: {_when(item.next_run_date) if item.enabled else '-'}"
          f"   result: {item.last_result or '-'}")
    print(f"      UDID: {item.target_udid}")


async def cmd_schedule(args: argparse.Namespace) -> int:
    action = args.action

    if action == "list":
        items = schedule.load()
        if args.json:
            _print_json([i.__dict__ for i in items])
            return 0
        if not items:
            print("No schedules. Create one with: matchstick schedule set [DEVICE] --daily --at 21:30")
        for item in items:
            _print_schedule(item)
        _print_timer(systemd.status())
        return 0

    if action == "set":
        udid, name = await _resolve_udid(args.device)
        changes: dict[str, Any] = {"enabled": not args.disabled}
        if args.frequency:
            changes["frequency"] = args.frequency
        if args.at:
            try:
                hour, minute = (int(part) for part in args.at.split(":", 1))
            except ValueError as exc:
                raise CliError("Give the time as HH:MM, for example --at 21:30") from exc
            changes["preferred_hour"], changes["preferred_minute"] = hour, minute
        if args.any_connection is not None:
            changes["wifi_only"] = not args.any_connection
        if args.always_full is not None:
            changes["incremental_only"] = not args.always_full
        item = schedule.configure(udid, name, **changes)
        _print_schedule(item)
        _sync_timer()
        return 0

    if action in ("enable", "disable", "remove", "run"):
        udid, _name = await _resolve_udid(args.device, live=False)
        if schedule.get(udid) is None:
            raise CliError("There is no schedule for that device (see: matchstick schedule list).")
        if action == "remove":
            schedule.remove(udid)
            print("Schedule removed.")
            _sync_timer()
            return 0
        if action == "run":
            item = schedule.get(udid)
            assert item is not None
            print(f"Running the scheduled backup for {item.label}…")
            outcome = await schedule.run_schedule(item, announce=False)
            print("Completed." if outcome.ok else f"{outcome.title}: {outcome.message}")
            return outcome.exit_code
        item = schedule.configure(udid, enabled=action == "enable")
        _print_schedule(item)
        _sync_timer()
        return 0

    if action == "tick":
        results = await schedule.tick()
        for item, outcome in results:
            print(f"{item.label}: {outcome.summary}")
        return 0

    if action == "log":
        if args.clear:
            schedule.clear_log()
            return 0
        for entry in schedule.read_log():
            mark = "ok  " if entry.ok else "FAIL"
            print(f"{_when(schedule.parse_date(entry.date))}  {mark}  {entry.message}")
        return 0

    if action == "timer":
        if args.timer_action == "install":
            _print_timer(systemd.install())
        elif args.timer_action == "remove":
            _print_timer(systemd.uninstall())
        else:
            _print_timer(systemd.status())
        return 0
    raise CliError(f"unknown action {action}")


# ---------------------------------------------------------------------------
# settings / doctor / gui
# ---------------------------------------------------------------------------


def cmd_settings(args: argparse.Namespace) -> int:
    config = settings.load()
    changed = False
    if args.backup_dir is not None:
        config.backup_dir = None if args.backup_dir in ("", "default") else str(Path(args.backup_dir).expanduser().resolve())
        changed = True
    if args.notifications is not None:
        config.notifications = args.notifications == "on"
        changed = True
    if args.stall_timeout is not None:
        config.stall_timeout_minutes = max(0, args.stall_timeout)
        changed = True
    if args.notify_command is not None:
        config.notify_command = "" if args.notify_command.strip().lower() in ("", "none", "off") else args.notify_command
        changed = True
    if changed:
        settings.save(config)
    print(f"Backup folder:   {config.active_backup_dir}" + ("" if config.backup_dir else "  (default)"))
    warning = backups.backup_directory_warning(config.active_backup_dir)
    if warning:
        print(f"  Warning: {warning}")
    print(f"Notifications:   {'on' if config.notifications else 'off'}")
    print(f"Notify command:  {config.notify_command or 'not set'}")
    print(f"Stall timeout:   {config.stall_timeout_minutes} minutes" + ("  (disabled)" if not config.stall_timeout_minutes else ""))
    if args.test_notification:
        title, body = "Matchstick test", "This is what a scheduled-backup notice looks like."
        if config.notify_command:
            worked, problem = notify.run_hook(config.notify_command, "test", title, body, device="Test device")
            print("Notify command: ran fine." if worked else f"Notify command failed: {problem}")
            if not worked:
                return 1
        elif not notify.send(title, body, event="test"):
            print("No notification could be shown. On a server, set one with --notify-command.")
            return 1
    return 0


async def cmd_doctor(args: argparse.Namespace) -> int:
    checks = await doctor.run_checks()
    if args.json:
        _print_json([c.to_dict() for c in checks])
    else:
        marks = {doctor.OK: " ok ", doctor.WARN: "WARN", doctor.FAIL: "FAIL"}
        for check in checks:
            print(f"[{marks[check.status]}] {check.name}: {check.detail}")
            if check.fix and check.status != doctor.OK:
                print(f"       fix: {check.fix}")
    return 1 if any(c.status == doctor.FAIL for c in checks) else 0


def _web_arguments(args: argparse.Namespace) -> list[str]:
    arguments: list[str] = []
    if args.tailscale:
        arguments.append("--tailscale")
    for host in args.host or []:
        arguments += ["--host", host]
    if args.port != web.DEFAULT_PORT:
        arguments += ["--port", str(args.port)]
    return arguments


def _print_web_status(status: systemd.TimerStatus) -> None:
    if not status.available:
        print(f"Web page service: unavailable. {status.detail}")
        return
    state = "running" if status.running else ("installed but stopped" if status.installed else "not installed")
    print(f"Web page service: {state}" + (f" ({status.detail})" if status.detail else ""))
    if status.installed:
        print(f"  Log: journalctl --user -u {systemd.WEB_SERVICE_NAME} -f")
    if status.running and status.linger is False:
        print(f"  It stops when you log out. To keep it running: {systemd.linger_command()}")


def _web_login_note() -> str:
    book = webauth.load()
    if book is not None:
        others = len(book.accounts) - 1
        return ("Login: on. The page asks for a name and password"
                + (f" ({others} account{'s' if others != 1 else ''} besides admin)." if others > 0 else
                   "; the name is 'admin' and the password is the one set with 'matchstick web password'."))
    return ("Login: off. Anyone who can reach these addresses can start or stop a backup, so keep them to networks "
            "you trust, or set a password with 'matchstick web password'.")


def _read_new_password(args: argparse.Namespace, whose: str) -> str:
    if args.stdin:
        return sys.stdin.readline().rstrip("\r\n")
    import getpass

    password = getpass.getpass(f"New password for {whose}: ")
    if getpass.getpass("Again: ") != password:
        raise CliError("The two passwords are not the same. Nothing was changed.")
    return password


def _web_password(args: argparse.Namespace) -> int:
    if args.remove:
        book = webauth.load()
        others = sorted(name for name in book.accounts if name != webauth.ADMIN) if book is not None else []
        if others:
            raise CliError(
                "Removing the admin password switches the login off for everyone, and these accounts would be "
                f"lost: {', '.join(others)}. Remove them first (matchstick web account remove NAME)."
            )
        if webauth.clear():
            print("Password removed. The web page no longer asks anyone to sign in.")
        else:
            print("No password was set.")
        return 0
    password = _read_new_password(args, "the web page's admin account")
    try:
        webauth.set_password(password)
    except webauth.AuthError as exc:
        raise CliError(str(exc)) from exc
    print("Password set. Sign in to the web page as 'admin' with it; anyone who was signed in as admin has to sign in again.")
    print("It takes effect straight away; the service does not need a restart.")
    return 0


def _parse_size(text: str) -> Optional[int]:
    """'200G', '1.5T', '500M' or a plain number of bytes; 'none' (or 0) for no limit."""
    text = text.strip().lower().replace(",", ".")
    if text in ("none", "off", "unlimited", "0"):
        return None
    units = {"k": 10**3, "m": 10**6, "g": 10**9, "t": 10**12}
    number = text.rstrip("ib") if text.rstrip("ib")[-1:] in units else text.rstrip("b")
    factor = units.get(number[-1:], 1)
    try:
        size = int(float(number[:-1] if number[-1:] in units else number) * factor)
    except ValueError:
        size = 0
    if size <= 0:
        raise CliError(f"'{text}' is not a size. Write it like 200G, 1.5T or 500M, or 'none' for no limit.")
    return size


def _web_account(args: argparse.Namespace) -> int:
    """Accounts for the web page: who may sign in, and which devices each one sees."""
    action = args.account_action
    names = _known_names()
    try:
        if action == "list":
            book = webauth.load()
            if book is None:
                print("The login is off, so there are no accounts. Switch it on with: matchstick web password")
                return 0
            for account in sorted(book.accounts.values(), key=lambda a: (a.name != webauth.ADMIN, a.name)):
                print(f"{account.name}" + ("  (admin: sees every device, manages accounts)" if account.admin else "")
                      + (f"  storage quota: {web._size(account.quota)}" if account.quota else ""))
                for udid in account.devices:
                    print(f"    {names.get(device.canonical_udid(udid)) or 'unknown device'}  {udid}")
                if not account.devices and not account.admin:
                    print("    no device yet (matchstick web account assign NAME DEVICE)")
            return 0
        if action == "add":
            name = webauth.clean_name(args.name)
            webauth.add_account(name, _read_new_password(args, f"the new account '{name}'"), admin=args.admin)
            print(f"Account '{name}' added" + (" as an admin." if args.admin else f". Give it a device: matchstick web account assign {name} DEVICE"))
        elif action == "remove":
            webauth.remove_account(args.name)
            print(f"Account '{webauth.clean_name(args.name)}' removed. Its devices and their backups stay on this computer.")
        elif action == "password":
            name = webauth.clean_name(args.name)
            webauth.set_password(_read_new_password(args, f"'{name}'"), name)
            print(f"New password set for '{name}'. Whoever was signed in as '{name}' has to sign in again.")
        elif action == "quota":
            name, quota = webauth.clean_name(args.name), _parse_size(args.size)
            webauth.set_quota(name, quota)
            print(f"The backups of the devices of '{name}' may take up to {web._size(quota)}." if quota
                  else f"'{name}' has no storage limit now.")
            print("The web page holds backups to it; backups started from the command line or by a schedule are not checked.")
        else:
            matches = _match(args.device, names)
            if len(matches) > 1:
                raise CliError(f"'{args.device}' matches more than one device. Use the full UDID.")
            udid = device.canonical_udid(matches[0] if matches else args.device)
            if not device.looks_like_udid(udid):
                raise CliError(f"No device called '{args.device}' is known here. Give its UDID or name (see: matchstick devices).")
            shown = names.get(udid) or udid
            if action == "assign":
                webauth.assign(udid, args.name)
                print(f"{shown} now belongs to '{webauth.clean_name(args.name)}'.")
            elif webauth.unassign(udid):
                print(f"{shown} no longer belongs to an account. Only admins see it.")
            else:
                print(f"{shown} did not belong to an account.")
    except webauth.AuthError as exc:
        raise CliError(str(exc)) from exc
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    action = args.action
    if action == "serve":
        hosts = web.resolve_hosts(args.host, args.tailscale)

        def announce(url: str) -> None:
            print(f"Matchstick web page: {url}", flush=True)

        if any(host in ("0.0.0.0", "::") for host in hosts):
            print("Warning: listening on every address. Anyone who can reach this computer can start a backup.", flush=True)
        print(_web_login_note() + " Press Ctrl-C to stop.", flush=True)
        web.serve(hosts, args.port, announce=announce)
        return 0
    if action == "install":
        # Resolve now too, so a typo or a stopped Tailscale is reported here and not only in the journal.
        hosts = web.resolve_hosts(args.host, args.tailscale)
        status = systemd.install_web(_web_arguments(args))
        _print_web_status(status)
        if status.running:
            for host in hosts:
                print(f"Open: http://{host}:{args.port}/")
            print(_web_login_note())
        return 0 if status.running or not status.available else 1
    if action == "password":
        return _web_password(args)
    if action == "account":
        return _web_account(args)
    if action == "uninstall":
        _print_web_status(systemd.uninstall_web())
        return 0
    _print_web_status(systemd.web_status())
    return 0


def cmd_gui(args: argparse.Namespace) -> int:
    import importlib.util

    if importlib.util.find_spec("PySide6") is None:
        raise CliError(
            "The window needs PySide6, which is not installed here.\n"
            "Install it with: pipx install './matchstick[gui]'   (or: pip install 'matchstick[gui]')\n"
            "Everything the window does is also available from this command line: matchstick --help"
        )
    from matchstick.gui.app import main as gui_main

    return gui_main(["--demo"] if args.demo else [])


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="matchstick",
        description="Wireless iPhone/iPad backups for Linux: back up over Wi-Fi, schedule, and manage.",
    )
    parser.add_argument("--version", action="version", version=f"matchstick {__version__}")
    sub = parser.add_subparsers(dest="command")
    device_help = "UDID, the end of one, or the device's name. Optional when only one device is visible."

    p = sub.add_parser("devices", help="List devices visible over USB and Wi-Fi")
    p.add_argument("--no-wifi", action="store_true", help="Skip the Wi-Fi scan (faster)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_devices, is_async=True)

    p = sub.add_parser("pair", help="Trust this computer: with the cable, or --wireless on iOS 27+")
    p.add_argument("device", nargs="?", help=device_help)
    p.add_argument("--wireless", action="store_true",
                   help="Pair over Wi-Fi with a code, no cable (experimental; iOS 27+, Developer Mode on)")
    p.add_argument("--name", help="With --wireless: the name this computer shows on the device")
    p.add_argument("--port", type=int, metavar="PORT",
                   help="With --wireless: TCP port the device connects in on (default: any free port). "
                        "Set it when a firewall on this computer needs a specific port opened.")
    p.add_argument("--timeout", type=float,
                   help="Seconds to wait for Trust to be tapped (default 60; 300 with --wireless)")
    p.set_defaults(func=cmd_pair, is_async=True)

    p = sub.add_parser("trust", help="Move a device's trust between computers, so a server never needs the cable")
    tsub = p.add_subparsers(dest="action", required=True)
    t = tsub.add_parser("list", help="Devices this computer can reach without further pairing")
    t.add_argument("--json", action="store_true")
    t = tsub.add_parser("export", help="Write this computer's pair record for a device to a file")
    t.add_argument("device", nargs="?", help=device_help)
    t.add_argument("-o", "--output", help="File or folder to write to (default: ./<UDID>.plist)")
    t.add_argument("--no-wifi-check", action="store_true", help="Do not also switch on Wi-Fi backups for the device")
    t = tsub.add_parser("import", help="Adopt a pair record made on another computer")
    t.add_argument("file", help="The <UDID>.plist from the other computer")
    t.add_argument("--udid", help="The device's UDID, if the file is not named after it")
    t.add_argument("--address", help="The device's IP address or hostname, for networks where Bonjour does not reach")
    t = tsub.add_parser("forget", help="Delete this computer's trust records for a device")
    t.add_argument("device", help="UDID, the end of one, or the device's name")
    t.add_argument("--yes", "-y", action="store_true")
    p.set_defaults(func=cmd_trust, is_async=True)

    p = sub.add_parser("address", help="Set where to find a device when Bonjour cannot (other subnet, container)")
    p.add_argument("device", help="UDID, the end of one, or the device's name")
    p.add_argument("host", nargs="*", help="IP address or hostname; several are tried in this order "
                                           "(one per network the device may be on); omit to show the current ones")
    p.add_argument("--clear", action="store_true")
    p.set_defaults(func=cmd_address, is_async=True)

    p = sub.add_parser("wifi", help="Turn cable-free backups on or off for a device")
    p.add_argument("state", choices=["on", "off"])
    p.add_argument("device", nargs="?", help=device_help)
    p.set_defaults(func=cmd_wifi, is_async=True)

    p = sub.add_parser("backup", help="Back up a device now")
    p.add_argument("device", nargs="?", help=device_help)
    p.add_argument("--mode", choices=backup_job.MODES, default=backup_job.MODE_AUTO,
                   help="auto: incremental when a backup exists, otherwise full (default)")
    p.add_argument("--route", choices=device.ROUTES, default=device.ROUTE_AUTO,
                   help="auto: USB when plugged in, otherwise Wi-Fi (default)")
    p.add_argument("--wifi", dest="route", action="store_const", const=device.ROUTE_WIFI, help="Same as --route wifi")
    p.add_argument("--usb", dest="route", action="store_const", const=device.ROUTE_USB, help="Same as --route usb")
    p.add_argument("--full", dest="mode", action="store_const", const=backup_job.MODE_FULL, help="Same as --mode full")
    p.add_argument("--backup-dir", help="Use this backup folder instead of the one in Settings")
    p.add_argument("--discard-incomplete", action="store_true",
                   help="Move an unfinished backup of this device to the trash first, instead of continuing it")
    p.add_argument("--stall-timeout", type=int, metavar="MINUTES",
                   help="Stop when the device sends nothing for this long (0: never)")
    p.add_argument("--resume-wait", type=int, metavar="MINUTES",
                   help="When the connection drops mid-backup, wait this long for the device to come back "
                        "and continue (default 360; 0: stop at the first drop)")
    p.add_argument("--json", action="store_true", help="Machine-readable progress, one JSON object per line")
    p.set_defaults(func=cmd_backup, is_async=False)

    p = sub.add_parser("backups", help="Manage the backups on this computer")
    p.add_argument("--backup-dir", help="Look in this folder instead of the one in Settings")
    bsub = p.add_subparsers(dest="action", required=True)
    b = bsub.add_parser("list", help="List backups")
    b.add_argument("--sizes", action="store_true", help="Measure each backup (slow for large ones)")
    b.add_argument("--json", action="store_true")
    b = bsub.add_parser("delete", help="Delete a backup (to the trash unless --permanent)")
    b.add_argument("backup", help="Backup id, the end of it, or the device name")
    b.add_argument("--permanent", action="store_true")
    b.add_argument("--yes", "-y", action="store_true", help="Do not ask for confirmation")
    b = bsub.add_parser("clean", help="Remove a half-finished backup so a full one can run")
    b.add_argument("backup", help="The device's UDID (the folder name)")
    b.add_argument("--permanent", action="store_true")
    b = bsub.add_parser("export", help="Pack a backup into a portable .matchstick archive")
    b.add_argument("backup")
    b.add_argument("destination", help="Folder to write the archive into")
    b = bsub.add_parser("import", help="Unpack a .matchstick archive into the backup folder")
    b.add_argument("archive")
    p.set_defaults(func=cmd_backups, is_async=False)

    p = sub.add_parser("encryption", help="Backup encryption: status, on, off, or change the password")
    p.add_argument("action", choices=["status", "on", "off", "change"])
    p.add_argument("device", nargs="?", help=device_help)
    p.add_argument("--backup-dir", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_encryption, is_async=True)

    p = sub.add_parser("schedule", help="Automatic backups")
    ssub = p.add_subparsers(dest="action", required=True)
    s = ssub.add_parser("list", help="Show schedules and the background timer")
    s.add_argument("--json", action="store_true")
    s = ssub.add_parser("set", help="Create or change a device's schedule")
    s.add_argument("device", nargs="?", help=device_help)
    for name in schedule.FREQUENCY_LABELS:
        s.add_argument(f"--{name}", dest="frequency", action="store_const", const=name,
                       help=schedule.FREQUENCY_LABELS[name])
    s.add_argument("--at", metavar="HH:MM", help="Preferred time of day (for hourly, only the minute is used)")
    s.add_argument("--any-connection", action="store_true", default=None,
                   help="Also back up over USB when the device is plugged in (default: Wi-Fi only)")
    s.add_argument("--wifi-only", dest="any_connection", action="store_false")
    s.add_argument("--always-full", action="store_true", default=None,
                   help="Make a full backup every time (default: incremental when possible)")
    s.add_argument("--incremental", dest="always_full", action="store_false")
    s.add_argument("--disabled", action="store_true", help="Save the schedule switched off")
    for name, text in (("enable", "Switch a schedule on"), ("disable", "Switch a schedule off"),
                       ("remove", "Delete a schedule"), ("run", "Run a schedule's backup now")):
        s = ssub.add_parser(name, help=text)
        s.add_argument("device", help="UDID, the end of one, or the device's name")
    ssub.add_parser("tick", help="Run whatever is due (this is what the background timer calls)")
    s = ssub.add_parser("log", help="Show recent scheduled runs")
    s.add_argument("--clear", action="store_true")
    s = ssub.add_parser("timer", help="The background timer that fires schedules")
    s.add_argument("timer_action", nargs="?", choices=["status", "install", "remove"], default="status")
    p.set_defaults(func=cmd_schedule, is_async=True)

    p = sub.add_parser("settings", help="Show or change settings")
    p.add_argument("--backup-dir", help="Folder to keep backups in ('default' to reset)")
    p.add_argument("--notifications", choices=["on", "off"])
    p.add_argument("--stall-timeout", type=int, metavar="MINUTES")
    p.add_argument("--notify-command", metavar="COMMAND",
                   help="Shell command run when a scheduled backup starts, completes or fails ('none' to clear). "
                        "It gets MATCHSTICK_EVENT, MATCHSTICK_TITLE, MATCHSTICK_MESSAGE, MATCHSTICK_DEVICE and MATCHSTICK_UDID.")
    p.add_argument("--test-notification", action="store_true", help="Send a test notification now")
    p.set_defaults(func=cmd_settings, is_async=False)

    p = sub.add_parser("doctor", help="Check that this computer is ready for cable-free backups")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor, is_async=True)

    p = sub.add_parser("web", help="A web page for servers: start and follow backups from a phone")
    wsub = p.add_subparsers(dest="action", required=True)
    for name, text in (
        ("serve", "Run the web page in this terminal"),
        ("install", "Run the web page in the background, now and after reboots (systemd user service)"),
    ):
        w = wsub.add_parser(name, help=text)
        w.add_argument("--host", action="append",
                       help=f"Address to listen on (default {web.DEFAULT_HOST}, this computer only). Repeat it, or "
                            "combine it with --tailscale, to listen on several")
        w.add_argument("--port", type=int, default=web.DEFAULT_PORT, help=f"Port (default {web.DEFAULT_PORT})")
        w.add_argument("--tailscale", action="store_true", help="Listen on this computer's Tailscale address")
    w = wsub.add_parser("password", help="Set the admin password, which switches the page's login on (or --remove it)")
    w.add_argument("--remove", action="store_true", help="Remove the password; the page stops asking anyone to sign in")
    w.add_argument("--stdin", action="store_true", help="Read the new password from standard input (one line) instead of asking")
    w = wsub.add_parser("account", help="More accounts for the web page, each with its own devices")
    asub = w.add_subparsers(dest="account_action", required=True)
    asub.add_parser("list", help="The accounts and the devices each one has")
    a = asub.add_parser("add", help="Add an account")
    a.add_argument("name")
    a.add_argument("--admin", action="store_true", help="Make it an admin: sees every device and manages accounts")
    a.add_argument("--stdin", action="store_true", help="Read the password from standard input (one line) instead of asking")
    a = asub.add_parser("remove", help="Remove an account (its devices and backups stay)")
    a.add_argument("name")
    a = asub.add_parser("password", help="Set a new password for an account")
    a.add_argument("name")
    a.add_argument("--stdin", action="store_true", help="Read the password from standard input (one line) instead of asking")
    a = asub.add_parser("quota", help="Limit the storage the backups of an account's devices may take")
    a.add_argument("name")
    a.add_argument("size", help="Like 200G, 1.5T or 500M; 'none' for no limit")
    a = asub.add_parser("assign", help="Give a device to an account (a device belongs to one account at most)")
    a.add_argument("name")
    a.add_argument("device", help="The device's name or UDID")
    a = asub.add_parser("unassign", help="Take a device away from its account")
    a.add_argument("device", help="The device's name or UDID")
    wsub.add_parser("uninstall", help="Stop and remove the background web page service")
    wsub.add_parser("status", help="Is the background web page service running?")
    p.set_defaults(func=cmd_web, is_async=False)

    p = sub.add_parser("gui", help="Open the window")
    p.add_argument("--demo", action="store_true", help="Look around with invented devices; touches nothing real")
    p.set_defaults(func=cmd_gui, is_async=False)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    try:
        if args.is_async:
            return int(asyncio.run(args.func(args)) or 0)
        return int(args.func(args) or 0)
    except (CliError, backups.BackupError, web.WebError) as exc:
        print(f"matchstick: {exc}", file=sys.stderr)
        return 1
    except device.DeviceError as exc:
        print(f"matchstick: {exc.message}", file=sys.stderr)
        return backup_job.EXIT_UNAVAILABLE if exc.retry_later else 1
    except ValueError as exc:
        print(f"matchstick: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return backup_job.EXIT_CANCELLED


if __name__ == "__main__":
    raise SystemExit(main())
