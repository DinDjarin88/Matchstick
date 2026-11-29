"""Pretend backup process for demo mode: emits the same events as a real run, writes a placeholder."""

from __future__ import annotations

import argparse
import datetime as dt
import os
import plistlib
import sys
import time
from pathlib import Path

from phosphor_linux import backup_job, backups


def write_placeholder_backup(
    root: Path, udid: str, name: str, product: str, ios: str, encrypted: bool,
    when: dt.datetime | None = None, full: bool = True, payload_bytes: int = 0,
) -> Path:
    """Create a folder with valid backup metadata and no real device data."""
    folder = root / udid
    folder.mkdir(parents=True, exist_ok=True)
    stamp = (when or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).replace(tzinfo=None)
    with open(folder / backups.INFO_PLIST, "wb") as handle:
        plistlib.dump({
            "Device Name": name, "Display Name": name, "Product Type": product, "Product Version": ios,
            "Serial Number": "DEMO" + udid[-8:], "Target Identifier": udid, "Unique Identifier": udid,
            "Last Backup Date": stamp,
        }, handle)
    with open(folder / backups.STATUS_PLIST, "wb") as handle:
        plistlib.dump({"IsFullBackup": full, "Date": stamp, "BackupState": "new", "SnapshotState": "finished",
                       "Version": "3.3"}, handle, fmt=plistlib.FMT_BINARY)
    with open(folder / backups.MANIFEST_PLIST, "wb") as handle:
        plistlib.dump({"IsEncrypted": encrypted, "Applications": {f"com.example.app{i}": {} for i in range(12)},
                       "Lockdown": {"DeviceName": name, "ProductType": product}}, handle)
    (folder / backups.MANIFEST_DB).write_bytes(b"demo placeholder, not a real manifest\n")
    if payload_bytes:
        sub = folder / "00"
        sub.mkdir(exist_ok=True)
        (sub / "00demo").write_bytes(b"\0" * payload_bytes)
    return folder


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("udid")
    parser.add_argument("--root", required=True)
    parser.add_argument("--mode", default="auto")
    parser.add_argument("--route", default="auto")
    parser.add_argument("--name", default="Demo device")
    parser.add_argument("--product", default="iPhone17,3")
    parser.add_argument("--ios", default="26.1")
    parser.add_argument("--encrypted", default="0")
    args = parser.parse_args()

    emit = backup_job.json_emitter()
    root = Path(args.root)
    full = args.mode == "full" or not backups.has_existing_backup(args.udid, root)
    over = "USB" if args.route == "usb" else "Wi-Fi"
    emit({"event": "status", "text": "Starting backup…"})
    time.sleep(0.4)
    emit({"event": "connected", "route": "USB" if over == "USB" else "Network", "full": full})
    emit({"event": "status", "text": f"Backing up over {over} ({'full' if full else 'incremental'})…"})
    steps = 60 if full else 25
    pause = float(os.environ.get("PHOSPHOR_DEMO_STEP_SECONDS", "0.12"))
    (root / args.udid).mkdir(parents=True, exist_ok=True)  # as a real run does before any data arrives
    for step in range(steps + 1):
        emit({"event": "progress", "percent": round(step * 100 / steps, 1)})
        time.sleep(pause)
    path = write_placeholder_backup(root, args.udid, args.name, args.product, args.ios, args.encrypted == "1", full=full,
                                    payload_bytes=3_500_000)
    outcome = backup_job.BackupOutcome(
        ok=True, title="Backup Complete", message="Backup complete",
        route="USB" if over == "USB" else "Network", full=full, udid=args.udid, path=str(path),
    )
    emit({"event": "result", **outcome.to_dict()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
