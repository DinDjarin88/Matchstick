# Matchstick: notes for continuing the work

A Linux port of the wireless-backup slice of https://github.com/momenbasel/Phosphor (macOS, Swift).
Python 3.10+, pymobiledevice3 >= 11 as a library, PySide6 for the window. Read README.md first.

## Where this left off

Update, 2026-12-03, first session with hardware. See the memory notes for the user's machines.
Done on the user's server: trust imported from a Windows laptop's pair record (route B), the
device reached over Tailscale with `matchstick address` (its Wi-Fi was on another subnet, so
Bonjour never saw it), backups pointed at a ZFS dataset, and `web.py` written and installed as
`matchstick-web.service` bound to the Tailscale address. Learned on hardware: the device's
percentage stays at 0 for many minutes on a slow link while files stream (hence bytes-written in
the page), a device on mobile data does not offer the sync port at all, and a network change
mid-backup ends the run with ConnectionTerminatedError. The first full backup had not completed.

Update, 2026-12-04. Three more first backups died on dropped connections (one after 26 GB), and
each was deleted by the old clean-up. Changed: an unfinished backup is now kept and continued.
`backups.mark_unfinished` writes `<root>/.<udid>.unfinished` beside the folder (not inside, so
the device never lists it); `metadata_health` reports INCOMPLETE while it exists; `run_backup`
continues an INCOMPLETE folder (passing `full=False` to the library so the device's own
Status/Manifest are left alone) and, on a lost link or a stall, waits up to
`BackupRequest.resume_wait` for the device and runs again in the same process. Verified on
hardware since: iOS does NOT skip anything when a FIRST backup is continued (it re-sends every
file, and asks for the passcode again), so a first backup has to get through in one connection.
Later backups are incremental.

Update, 2026-12-06. Two more first backups died about two hours in, each on a link that was back
within seconds. Cause found in the library: `ServiceConnection.create_using_tcp` sets keep-alive
to 3 s idle, 3 s apart, 3 failures, so about twelve seconds of Wi-Fi silence ends the backup.
`device.use_patient_keepalive` wraps `OSUTIL.set_keepalive` with `PATIENT_KEEPALIVE` (about ten
minutes); checked on the phone with getsockopt on both the lockdown and a service socket. Whether
that ends the drops is NOT yet confirmed by a completed run. Also: MBErrorDomain/208 (device
locked, wants its passcode) now has a plain message and is retried every `LOCKED_RETRY_SECONDS`,
and the log line for a drop carries the time and the backend's reason. Unrelated to this project
but it cost a night: the server's GNOME session leaked shared memory until the kernel's OOM killer
froze the machine; the desktop is now off (`multi-user.target`).

Update, 2026-12-07. The first full backup completed over Wi-Fi (309 GB, 3 h 15 min). The
keep-alive was not the main cause of the drops. Two things were, both read from the phone's own
log (`MATCHSTICK_PHONE_LOG=1` copies the relevant lines into `paths.debug_log_file()`):

1. A shared pair record. The server was using the record imported from the Windows laptop, so
   both had the same HostID. The phone keeps one heartbeat watcher per HostID; whenever the
   laptop's Apple Mobile Device Service opened a heartbeat, the phone logged "Replacing old
   hostWatcher" and closed every service of the server's, the backup included. Fix: give the
   server its own record (plug the phone into the server once; usbmuxd pairs and writes
   `/var/lib/lockdown/<UDID>.plist`, which also works over Wi-Fi). Route B in the README
   (importing another computer's record) is therefore only safe while that other computer is off
   or its Apple service is stopped (the README says so under route B).
2. The phone going to sleep on battery: heartbeatd logs `kIOMessageSystemWillSleep`, sends
   "SleepyTime" and ends the loop. It must be charging for the whole first backup.

Also learned: opening a second service-starting connection from the same host while a backup runs
(for example a separate syslog client) starts a second heartbeat and kills the backup, so
`_record_phone_log` uses the backup's own lockdown client. `device.steady_heartbeat` answers the
heartbeat from its own thread so a busy event loop cannot make a reply late.

Device cards on the page (2026-12-07): `device._fill_from_values` and `_read_extras` collect
`Device.details` (serial, model number, build, battery, capacity, free space and so on), remembered
in `known_devices` so they show while the device is away. The disk domain
(`com.apple.disk_usage`) has been seen on hardware (2026-12-08): free space is
`AmountRestoreAvailable`, which matches the device's own Settings; `TotalDataAvailable` is not free
space (see `device.free_space_reported`). The battery domain (`com.apple.mobile.battery`) and its
key names are still from memory. The picture is an inline SVG drawn by `picture()` in
`web.PAGE` from the product identifier's shape; it is not a product photo.

Known and not fixed: the phone-log recorder stops capturing after an in-process restart; the
page's percentage and bytes written do not reset between attempts, and it does not show the
passcode request on a second attempt; removing an incomplete backup moves it to
`.Trash-1000` on the backup drive, which then has to be emptied by hand.

### Original handoff from the cloud session that built it

- Built in a Claude Code cloud session with no device attached. Nothing here has run against a
  real iPhone yet; the next step is the hardware checklist below, on the user's Linux server.
- The user's goal: run this on a **headless Linux server** and back up **without a cable**.
  Command line only on the server; the window (`[gui]`) is optional.
- Two cable-free routes exist (README, "Getting the device to trust this computer"):
  B, `matchstick trust import <UDID>.plist` with a pair record from a computer that already
  trusts the phone (Wi-Fi sync must have been switched on there over the cable), and
  C, `matchstick pair --wireless`, experimental and iOS 27+ only.
- Open question to ask the user first: which iOS version is the phone on, and has it ever been
  trusted by another computer (Mac, Windows, Linux)? That decides B or C.
- On a server, set `matchstick settings --notify-command ...` (iOS asks for the passcode on
  the device before each backup) and run `loginctl enable-linger $USER`.

## Commands

```bash
pip install -e '.[dev]'
pytest                                    # all tests; no device, no display, no systemd needed
pytest tests/test_gui.py                  # window tests (sets QT_QPA_PLATFORM=offscreen itself)
ruff check src tests --select F,E9,B
matchstick gui --demo                 # the window with invented devices
matchstick doctor                     # readiness of this machine
```

## Map

| File | Role |
| --- | --- |
| `device.py` | The only place that imports pymobiledevice3 for device work: discovery (usbmux, Bonjour mobdev2, set addresses, RemotePairing), `open_lockdown(udid, route)`, pair, Wi-Fi switch, encryption password, trust import/export, `pair_wireless` and its tunnel route. Turns backend exceptions into plain messages. |
| `backup_job.py` | One backup run (`run_backup`), the JSON-lines protocol between the backup process and whoever started it, `spawn_backup`. Stall watchdog, per-device lock, keeping and continuing an unfinished backup, waiting for the device after a dropped link. |
| `backups.py` | Backup folders on disk: completeness, discovery, delete/trash, `.matchstick` archives, unmounted-drive and cloud-folder checks. Pure filesystem code. |
| `schedule.py` | Schedules, next-run arithmetic (ported from `BackupScheduler.swift`), `tick()`. |
| `systemd.py` | User timer units; `sync()` keeps the timer on exactly while a schedule is enabled. Also `matchstick-web.service` (`install_web`, `web_status`, `uninstall_web`). |
| `queueing.py` | `BackupJobQueue` and `GraceCache`, ported from upstream. |
| `known_devices.py` | Remembered names, last Wi-Fi address, a hand-set address, and the wireless pairing record per device. |
| `doctor.py`, `notify.py`, `settings.py`, `paths.py`, `store.py` | Readiness checks, notify-send, settings, XDG paths, locked JSON files. |
| `web.py` | The page for servers: stdlib `http.server` plus an asyncio thread. `WebApp` holds state (last discovery, the current `Run`, history); `spawn_backup` runs the backup with `on_stderr` (passcode prompt) and `on_process` (bytes written via `/proc/<pid>/io`). `--tailscale` binds to `tailscale ip -4`. Same-origin checks on every POST. `PAGE` is the whole HTML/CSS/JS; `LOGIN_PAGE` is served in its place until the browser has signed in. |
| `webauth.py` | The page's optional login. Accounts in `paths.web_accounts_file()`: scrypt password hash, admin flag and owned device UDIDs per account, plus the cookie-signing secret. `admin` is the default account and always exists while the login is on; other accounts see only their devices (`Account.may_use`, enforced in `WebApp.state(viewer)` and the POST routes). Stateless signed session cookies keyed to the account's salt, a per-address `Throttle`. Read on every request, so CLI changes need no restart. An older single-password `web-auth.json` is read as the admin account. A damaged accounts file fails closed. `Account.quota` (bytes) is enforced by `web.WebApp` only: `start_backup` refuses at the quota and `_watch_quota` stops a run that really exceeds it (it measures the folders before stopping, because bytes written overstate an incremental). Non-admins never get the backup folder's path (`state` omits it, `_hide_storage` scrubs run messages); `POST /api/storage` lets an admin change it. |
| `homescreen.py` | The page's device pictures: the cache of a device's wallpaper, dock and first page of apps (`device.capture_home_screen` fills it from SpringBoard services when `device.CAPTURE_HOME_SCREEN` is on, which only `web.serve` sets), and the lookup of owner-supplied model photos in `config_dir()/device-images/`. Served by `GET /api/picture/<udid>/...` to the device's account and admins only. Not yet seen working against a real device. |
| `cli.py` | argparse front end. `backup --json` is the process the window and the scheduler spawn. `web serve|install|password|account|status|uninstall`. |
| `gui/` | `main_window.py` (glue), `controller.py` (DeviceMonitor, BackupController over QProcess), one file per page, `backend.py` (real and demo backends), `bridge.py` (asyncio thread to Qt). |

Upstream sources this was ported from, for reference when adding features:
`Utilities/PyMobileDevice.swift`, `Services/BackupManager.swift`, `Services/BackupScheduler.swift`,
`Services/WiFiConnectionManager.swift`, `Services/BackupArchiver.swift`, `Utilities/BackupJobQueue.swift`,
`Utilities/NetworkDeviceGraceCache.swift`, `Models/BackupInfo.swift`, `Utilities/PlistParser.swift`.

## What has NOT been verified on hardware

Everything below was written from pymobiledevice3 11.66.1's source and is exercised only against
fakes. `tests/test_device.py::test_pymobiledevice3_still_has_the_api_we_call` guards the signatures.
With an iPhone on a Linux machine, check in this order and fix what does not hold:

1. `matchstick doctor`, then `matchstick devices` with the phone on USB. Expect name, model,
   iOS version, "trusted" or not. (`device.list_usbmux`, `device.fill_details`)
2. `matchstick pair` on a never-trusted phone. usbmuxd on Linux usually triggers the Trust prompt
   itself on plug-in; confirm `pair` copes when the record already exists. (`device.pair`)
3. `matchstick wifi on`, unplug, `matchstick devices`. The phone should be listed as Wi-Fi with
   an address. If not: is `~/.local/share/pymobiledevice3/<UDID>.plist` there (`device._cache_pair_record`)? Does
   `pymobiledevice3 bonjour mobdev2` see it? (`device.scan_wifi`)
4. `matchstick backup --usb` (first full backup), then `matchstick backup --wifi` (incremental).
   Watch: progress percentages arrive (`backup_job._transfer`, the callback value is assumed to be
   0 to 100), the passcode prompt appears on the phone, the result is "Backup complete".
5. Pull the phone off Wi-Fi mid-backup: the run should fail after about ten minutes (TCP keep-alive,
   `device.PATIENT_KEEPALIVE`) and the existing backup should still list as complete.
6. Start a first backup and do not enter the passcode: note how the device and the library behave
   (error, or silence until the stall watchdog fires). Adjust `describe_exception` wording if the
   device returns a recognisable error.
7. `matchstick schedule set --hourly --at 00:MM` (MM a few minutes ahead), close the window, and watch
   `journalctl --user -u matchstick-backup.service -f` and `matchstick schedule log`.
8. `matchstick encryption on`, then `off`.
9. Trust carried between computers: `matchstick trust export` on a machine with the cable, copy
   the plist to a second machine with no usbmuxd, `matchstick trust import`, then `devices` and
   `backup --wifi` there. Also try a record taken straight from a Mac's `/var/db/lockdown/`.
   (`device.import_pair_record`, `device._open_mobdev2`)
10. `matchstick address <device> <ip>` with mDNS blocked (`sudo ufw deny mdns`): `devices` and
    `backup --wifi` should still work. (`device.probe_address`)
11. Pairing with no cable, iOS 27+ only: `matchstick pair --wireless`. This is the least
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
  `tests/test_web_page_script.py` runs its JavaScript in Qt's engine against a stand-in DOM (no
  layout, no CSS, `async`/`await` stripped); a real browser has only been tried by hand.
- Reaching a wirelessly paired device at a fixed address (no Bonjour): `UserspaceRsdTunnel` takes a
  `provider_factory` for exactly that.
