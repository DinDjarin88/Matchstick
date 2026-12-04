# Phosphor for Linux: notes for continuing the work

A Linux port of the wireless-backup slice of https://github.com/momenbasel/Phosphor (macOS, Swift).
Python 3.10+, pymobiledevice3 >= 11 as a library, PySide6 for the window. Read README.md first.

## Where this left off

Update, 2026-12-03, first session with hardware. See the memory notes for the user's machines.
Done on the user's server: trust imported from a Windows laptop's pair record (route B), the
device reached over Tailscale with `phosphor-linux address` (its Wi-Fi was on another subnet, so
Bonjour never saw it), backups pointed at a ZFS dataset, and `web.py` written and installed as
`phosphor-web.service` bound to the Tailscale address. Learned on hardware: the device's
percentage stays at 0 for many minutes on a slow link while files stream (hence bytes-written in
the page), a device on mobile data does not offer the sync port at all, and a network change
mid-backup ends the run with ConnectionTerminatedError. The first full backup had not completed.

Update, 2026-12-04. Three more first backups died on dropped connections (one after 26 GB), and
each was deleted by the old clean-up. Changed: an unfinished backup is now kept and continued.
`backups.mark_unfinished` writes `<root>/.<udid>.unfinished` beside the folder (not inside, so
the device never lists it); `metadata_health` reports INCOMPLETE while it exists; `run_backup`
continues an INCOMPLETE folder (passing `full=False` to the library so the device's own
Status/Manifest are left alone) and, on a lost link or a stall, waits up to
`BackupRequest.resume_wait` for the device and runs again in the same process. NOT yet verified
on hardware: that iOS really skips the files already on disk when it continues.

### Original handoff from the cloud session that built it

- Built in a Claude Code cloud session with no device attached. Nothing here has run against a
  real iPhone yet; the next step is the hardware checklist below, on the user's Linux server.
- The user's goal: run this on a **headless Linux server** and back up **without a cable**.
  Command line only on the server; the window (`[gui]`) is optional.
- Two cable-free routes exist (README, "Getting the device to trust this computer"):
  B, `phosphor-linux trust import <UDID>.plist` with a pair record from a computer that already
  trusts the phone (Wi-Fi sync must have been switched on there over the cable), and
  C, `phosphor-linux pair --wireless`, experimental and iOS 27+ only.
- Open question to ask the user first: which iOS version is the phone on, and has it ever been
  trusted by another computer (Mac, Windows, Linux)? That decides B or C.
- On a server, set `phosphor-linux settings --notify-command ...` (iOS asks for the passcode on
  the device before each backup) and run `loginctl enable-linger $USER`.

## Commands

```bash
pip install -e '.[dev]'
pytest                                    # all tests; no device, no display, no systemd needed
pytest tests/test_gui.py                  # window tests (sets QT_QPA_PLATFORM=offscreen itself)
ruff check src tests --select F,E9,B
phosphor-linux gui --demo                 # the window with invented devices
phosphor-linux doctor                     # readiness of this machine
```

## Map

| File | Role |
| --- | --- |
| `device.py` | The only place that imports pymobiledevice3 for device work: discovery (usbmux, Bonjour mobdev2, set addresses, RemotePairing), `open_lockdown(udid, route)`, pair, Wi-Fi switch, encryption password, trust import/export, `pair_wireless` and its tunnel route. Turns backend exceptions into plain messages. |
| `backup_job.py` | One backup run (`run_backup`), the JSON-lines protocol between the backup process and whoever started it, `spawn_backup`. Stall watchdog, per-device lock, keeping and continuing an unfinished backup, waiting for the device after a dropped link. |
| `backups.py` | Backup folders on disk: completeness, discovery, delete/trash, `.phosphor` archives, unmounted-drive and cloud-folder checks. Pure filesystem code. |
| `schedule.py` | Schedules, next-run arithmetic (ported from `BackupScheduler.swift`), `tick()`. |
| `systemd.py` | User timer units; `sync()` keeps the timer on exactly while a schedule is enabled. Also `phosphor-web.service` (`install_web`, `web_status`, `uninstall_web`). |
| `queueing.py` | `BackupJobQueue` and `GraceCache`, ported from upstream. |
| `known_devices.py` | Remembered names, last Wi-Fi address, a hand-set address, and the wireless pairing record per device. |
| `doctor.py`, `notify.py`, `settings.py`, `paths.py`, `store.py` | Readiness checks, notify-send, settings, XDG paths, locked JSON files. |
| `web.py` | The page for servers: stdlib `http.server` plus an asyncio thread. `WebApp` holds state (last discovery, the current `Run`, history); `spawn_backup` runs the backup with `on_stderr` (passcode prompt) and `on_process` (bytes written via `/proc/<pid>/io`). `--tailscale` binds to `tailscale ip -4`. Same-origin checks on every POST. `PAGE` is the whole HTML/CSS/JS. |
| `cli.py` | argparse front end. `backup --json` is the process the window and the scheduler spawn. `web serve|install|status|uninstall`. |
| `gui/` | `main_window.py` (glue), `controller.py` (DeviceMonitor, BackupController over QProcess), one file per page, `backend.py` (real and demo backends), `bridge.py` (asyncio thread to Qt). |

Upstream sources this was ported from, for reference when adding features:
`Utilities/PyMobileDevice.swift`, `Services/BackupManager.swift`, `Services/BackupScheduler.swift`,
`Services/WiFiConnectionManager.swift`, `Services/BackupArchiver.swift`, `Utilities/BackupJobQueue.swift`,
`Utilities/NetworkDeviceGraceCache.swift`, `Models/BackupInfo.swift`, `Utilities/PlistParser.swift`.

## What has NOT been verified on hardware

Everything below was written from pymobiledevice3 11.66.1's source and is exercised only against
fakes. `tests/test_device.py::test_pymobiledevice3_still_has_the_api_we_call` guards the signatures.
With an iPhone on a Linux machine, check in this order and fix what does not hold:

1. `phosphor-linux doctor`, then `phosphor-linux devices` with the phone on USB. Expect name, model,
   iOS version, "trusted" or not. (`device.list_usbmux`, `device.fill_details`)
2. `phosphor-linux pair` on a never-trusted phone. usbmuxd on Linux usually triggers the Trust prompt
   itself on plug-in; confirm `pair` copes when the record already exists. (`device.pair`)
3. `phosphor-linux wifi on`, unplug, `phosphor-linux devices`. The phone should be listed as Wi-Fi with
   an address. If not: is `~/.local/share/pymobiledevice3/<UDID>.plist` there (`device._cache_pair_record`)? Does
   `pymobiledevice3 bonjour mobdev2` see it? (`device.scan_wifi`)
4. `phosphor-linux backup --usb` (first full backup), then `phosphor-linux backup --wifi` (incremental).
   Watch: progress percentages arrive (`backup_job._transfer`, the callback value is assumed to be
   0 to 100), the passcode prompt appears on the phone, the result is "Backup complete".
5. Pull the phone off Wi-Fi mid-backup: the run should fail within a minute or two (TCP keep-alive
   is set in `device._open_mobdev2`) and the existing backup should still list as complete.
6. Start a first backup and do not enter the passcode: note how the device and the library behave
   (error, or silence until the stall watchdog fires). Adjust `describe_exception` wording if the
   device returns a recognisable error.
7. `phosphor-linux schedule set --hourly --at 00:MM` (MM a few minutes ahead), close the window, and watch
   `journalctl --user -u phosphor-backup.service -f` and `phosphor-linux schedule log`.
8. `phosphor-linux encryption on`, then `off`.
9. Trust carried between computers: `phosphor-linux trust export` on a machine with the cable, copy
   the plist to a second machine with no usbmuxd, `phosphor-linux trust import`, then `devices` and
   `backup --wifi` there. Also try a record taken straight from a Mac's `/var/db/lockdown/`.
   (`device.import_pair_record`, `device._open_mobdev2`)
10. `phosphor-linux address <device> <ip>` with mDNS blocked (`sudo ufw deny mdns`): `devices` and
    `backup --wifi` should still work. (`device.probe_address`)
11. Pairing with no cable, iOS 27+ only: `phosphor-linux pair --wireless`. This is the least
    certain path. Open questions: does Developer Mode appear on a device never connected to a
    development tool; does the device supply its UDID in the pairing info (if not,
    `device.adopt_remote_records` learns it on first connection); does a backup run through the
    userspace tunnel (`device._open_remotepairing`), and how fast; does the device answer
    RemotePairing while locked. pymobiledevice3's own equivalents, for comparison:
    `pymobiledevice3 remote pair-host` and `pymobiledevice3 backup2 backup --remotepairing --udid <id> DIR`.

## A trap worth knowing

PySide6 6.12.0 on Python < 3.12 loses a reference to `None` (or `True`) on every binding call that
returns one: about one per `setText()`. After enough calls the interpreter aborts with
"Fatal Python error: none_dealloc". 6.8 to 6.11 are fine and Python 3.12+ is immune (immortal
objects). `pyproject.toml` excludes the bad pairing, `gui/events.binding_loses_references()` refuses
to open the window on it, and a test fails loudly if the test environment has it. If a later 6.12.x
fixes it, relax the pin after checking with that function.

## Conventions

- All pymobiledevice3 imports are lazy and live in `device.py` / `backup_job._transfer`, so the CLI
  starts fast and an upstream API change is fixed in one place.
- A backup always runs in a child process; never call `run_backup` inside the GUI process.
- Nothing deletes an unfinished backup by itself any more; only `--discard-incomplete` does.
- Anything that deletes: check the path is exactly `<root>/<udid>`, is a real directory (not a
  symlink) and has backup markers. See `backups.delete_incomplete`.
- "Device not reachable" and "drive not mounted" are `retry_later` outcomes: a schedule stays due.
  A run that started and failed is recorded and waits for the next slot.
- User-facing text: plain sentences, say what to do next, no jargon the README does not explain.
- Tests use the `sandbox` fixture (tests/conftest.py): HOME and XDG dirs point at tmp_path.

## Ideas not done

- Port more of upstream (browse inside backups, message/photo export). `backups.py` is the place to
  start; upstream's `BackupManifest.swift` and `BackupCrypto.swift` are the reference.
- Tray icon / autostart so progress of timer-driven runs is visible while they happen.
- Packaging: AppImage or Flatpak (USB and mDNS access need portal/permission work; mind NOTICE.md).
- The web page (`web.py`) is read-mostly: schedules and settings are shown, not edited there.
  Its JavaScript has only been exercised by hand in a phone browser, never by an automated test.
- Reaching a wirelessly paired device at a fixed address (no Bonjour): `UserspaceRsdTunnel` takes a
  `provider_factory` for exactly that.
