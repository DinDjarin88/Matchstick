# Matchstick

Back up an iPhone or iPad to a Linux computer **over Wi-Fi**, on a **schedule**, and manage the
backups. No iCloud, no subscription.

This is a Linux port of [Phosphor](https://github.com/momenbasel/Phosphor), a macOS app by Moamen
Basel and contributors. It covers one slice of Matchstick: everything needed for wireless backups to
happen, be scheduled, and be managed. See [What is and is not here](#what-is-and-is-not-here).

> **Status: built and tested without a physical device.** The backup library, scheduler, command
> line and window are covered by 143 automated tests, and the window has been exercised end to end
> in demo mode. The code that talks to a real iPhone (pairing, switching on Wi-Fi backups, the
> transfer itself) is written against pymobiledevice3 11.66 and its API is checked by tests, but it
> has **not yet been run against real hardware**. Expect to shake out a detail or two on first use.
> Pairing without any cable (iOS 27+) is the least certain part: see its section below.
> [CLAUDE.md](CLAUDE.md) has the hardware checklist.

![The Devices page, with a Wi-Fi backup running](docs/devices.png)

## Try it without a phone

```bash
pipx install './matchstick[gui]'      # or see "Install" below
matchstick gui --demo
```

Demo mode shows three invented devices and pretend backups. It uses a throwaway folder and never
touches your settings, a real device, or systemd.

## Install

You need Linux, Python 3.10 or newer, and `usbmuxd` (it is what lets a computer talk to an iPhone
over USB; most desktop distributions ship it, and it starts by itself when a device is plugged in).

```bash
sudo apt install usbmuxd pipx libnotify-bin        # Debian, Ubuntu
sudo dnf install usbmuxd pipx libnotify            # Fedora
sudo pacman -S usbmuxd python-pipx libnotify       # Arch

# then, from the folder that contains matchstick/
pipx install './matchstick[gui]'   # the window and the command line
pipx install ./matchstick          # command line only (no Qt download)
```

That gives you two commands: `matchstick` (command line) and `matchstick-gui` (the window;
`matchstick gui` does the same). `matchstick doctor` checks that everything is in place.

## Getting the device to trust this computer

A device backs up only to a computer it trusts, and trust is set up once. There are three ways,
and only the first needs a cable at this computer.

### A. With a cable, here

1. Plug the device in, unlock it, and tap **Trust** when it asks.
2. Switch on Wi-Fi backups for it: tick **Back up over Wi-Fi** on its card, or run
   `matchstick wifi on`.
3. Unplug it. From now on it shows up whenever it is on the same network as the computer.

### B. From a computer that already trusts it (no cable at this computer)

Trust is a small file, the *pair record*, and the device accepts it from any computer. If the
device has ever been plugged into a Mac, a Windows PC or another Linux machine and trusted there,
copy that record to this computer and no cable is needed here at all.

On the computer that has (or had) the cable:

- Make sure Wi-Fi sync is on for the device. Finder: *Show this iPhone when on Wi-Fi*. iTunes:
  *Sync with this iPhone over Wi-Fi*. Matchstick: `matchstick wifi on`. Without this the device
  does not answer on the network at all, and it can only be switched on over the cable.
- Get the record. With Matchstick installed there: `matchstick trust export` writes
  `<UDID>.plist` and switches Wi-Fi sync on in the same step. Otherwise copy the file yourself:

  | System | Pair record |
  | --- | --- |
  | macOS | `/var/db/lockdown/<UDID>.plist` (needs `sudo`; recent macOS may also want Full Disk Access for the terminal) |
  | Windows | `C:\ProgramData\Apple\Lockdown\<UDID>.plist` |
  | Linux | `/var/lib/lockdown/<UDID>.plist` |

On this computer:

```bash
scp laptop:00008140-001A2B3C4D5E6F70.plist .
matchstick trust import 00008140-001A2B3C4D5E6F70.plist
matchstick devices
```

Keep the file's name: it is how Matchstick knows which device the record is for. The record lets its
holder reach the device, so move it over a secure channel and delete stray copies.

A copied record makes the two computers one and the same to the device, and the device keeps a
connection to only one of them at a time. While the other computer is on and running Apple's
software (iTunes, Apple Devices, Finder), it takes the connection over every so often and a
backup running here stops mid-way. Use a copied record only if that computer stays off, or its
Apple service is stopped, during backups. Otherwise give this computer a record of its own: plug
the device into it once (route A), after which it works over Wi-Fi too.

### C. No cable anywhere (iOS 27 and later, experimental)

```bash
matchstick pair --wireless
```

This computer advertises itself on the network. On the device, with Developer Mode on, it appears
under Settings > Developer > Paired Macs > Other Devices; tap it and type the 6-digit code that
Matchstick prints. Backups then travel through pymobiledevice3's no-root tunnel instead of the
classic Wi-Fi sync connection.

Be clear-eyed about this one. It rests on pymobiledevice3's `remote pair-host` feature, which its
authors describe as iOS 27+. It has not been tried on a device, and no Apple documentation of the
device side turned up. Apple's own guide still says an iPhone's first pairing starts with a cable and that the
Developer Mode switch does not appear until a pairing has begun, so on a device that has never
met a development tool the switch may simply not be there. If so, use B. Developer Mode also
loosens the device's security a little, which is worth knowing before turning it on for backups.

### Then

```bash
matchstick devices            # what can I see, over USB and Wi-Fi?
matchstick backup --wifi      # back up now, without the cable
matchstick schedule set --daily --at 21:30
```

The first backup of a device is always a full one and can take a long time over Wi-Fi (USB is
considerably faster, so consider doing the first one on the cable if you have the choice). Later
backups are incremental.

## Running on a server

Everything works from the command line; install without the window (`pipx install ./matchstick`).
`usbmuxd` is not needed on a machine that never sees the cable.

```bash
matchstick trust import <UDID>.plist                  # or: matchstick pair --wireless
matchstick settings --backup-dir /srv/backups/iphone
matchstick schedule set --daily --at 21:30
loginctl enable-linger $USER                              # keep the timer alive after you log out
matchstick doctor
```

- **Hearing about it.** iOS wants the passcode typed on the device before each backup begins, and
  a server has no screen to pop a notification on. Have Matchstick run a command instead when a
  scheduled backup starts, completes or fails, for example a push to your phone with
  [ntfy](https://ntfy.sh):

  ```bash
  matchstick settings --notify-command \
    'curl -s -d "$MATCHSTICK_TITLE: $MATCHSTICK_MESSAGE" https://ntfy.sh/<your-topic>'
  matchstick settings --test-notification
  ```

  The command gets `MATCHSTICK_EVENT` (`started`, `completed`, `failed`), `MATCHSTICK_TITLE`,
  `MATCHSTICK_MESSAGE`, `MATCHSTICK_DEVICE` and `MATCHSTICK_UDID` in its environment.
- **Finding the device.** Discovery uses Bonjour, which only works within one network segment. If
  the server is on another VLAN or subnet, or Bonjour is filtered, tell Matchstick where the device
  is and give it a DHCP reservation on the router: `matchstick address <device> 192.168.1.42`.
  This works for devices trusted by pair record (A and B); a device paired with C needs Bonjour.
- **Containers.** Bonjour does not cross Docker's default bridge network. Run with
  `--network host`, or use `matchstick address`. Wireless pairing (C) needs host networking,
  because the device connects in to the server.
- **Firewall.** Allow mDNS (UDP 5353). Wireless pairing (C) also needs the device to reach a TCP
  port on the server: pick one with `matchstick pair --wireless --port 49500` and open it.
- **No systemd?** Run the scheduler pass from cron instead:
  `*/5 * * * * matchstick schedule tick`.

### A web page instead of the command line

For a server you reach from a phone, Matchstick can serve a small page: which devices it sees (each
with a picture of the device showing its own home screen, and what it reports about itself: model,
iOS, storage, battery, serial number), the last backup of each, a button to back up now, live progress (including bytes written while the
device's own percentage still says zero, and a notice when the device is waiting for its
passcode), a stop button, and recent runs.

```bash
matchstick web serve --tailscale          # try it in this terminal; prints the address
matchstick web install --tailscale        # keep it running in the background, also after a reboot
matchstick web password                   # make the page ask for a password
matchstick web status | uninstall
```

The picture in a device's card has two parts. The screen is the device's own: while the page is
running, a scan asks a reachable, trusted device for its wallpaper, its dock and its first page of
apps (the same SpringBoard service other device managers use; it needs no jailbreak), at most
every half hour and never during a backup. The last answer is kept in
`~/.local/state/matchstick/screens/` so it still shows while the device is away, and is served
only to the device's account and to admins. The body is drawn by the page to the model's shape.
Matchstick ships no product photographs, because they belong to their makers; if you have
pictures you may use, put them in `~/.config/matchstick/device-images/` as `<ProductType>.png`
(for example `iPhone14,5.png`; jpg and webp work too) or `<ProductType>-<colour code>.png`, and the
page shows them instead. A file of the same name ending in `.json` with
`{"screen": [left, top, width, height]}` (percentages of the picture) tells the page where to lay
the home screen over it.

`--tailscale` binds the page to this computer's [Tailscale](https://tailscale.com) address, so
only devices on your tailnet can open it. Without it the page listens on `127.0.0.1` only; use
`--host` to pick another address and `--port` to change the port (default 8787).

Until you set a password there is no login: anyone who can reach the page can start or stop a
backup and see device names. `matchstick web password` asks for one (at least 8 characters)
and switches the login on at once, without a restart. That password belongs to the account called
`admin`, which always exists while the login is on, sees every device and manages the others.

More people can get their own account, each seeing and backing up only its own devices:

```bash
matchstick web account add sam                 # asks for sam's password; add --admin for a second admin
matchstick web account assign sam "Sam's iPhone"   # a device belongs to one account at most
matchstick web account list | password NAME | unassign DEVICE | remove NAME
```

An admin can do the same from the page, under *Accounts*, and everyone can change their own
password there. An ordinary account never sees another account's devices, backups or runs; while
somebody else's backup is running it is only told that the server is busy. A device that belongs
to nobody is seen by admins only. Removing an account leaves its devices and backups in place.
`web password --remove` switches the login off again once the other accounts are removed.

Where backups are kept is the admin's business. Admins see the backup folder on the page and can
change it there (*Accounts*, *Storage location*); an ordinary account is never shown the path or
the free space, only whether its backups can run. Changing the folder does not move the backups
already made. An admin can also cap the storage an account's backups may take:

```bash
matchstick web account quota sam 200G          # or 1.5T, 500M; 'none' lifts the limit
```

An account at its quota cannot start another backup, and a backup that takes the account over
it is stopped; what was saved is kept. Both are checked by the web page, so backups started from
the command line or by a schedule are not held to a quota. Usage is measured from the backup
folders of the account's devices, which takes a while for a large backup the first time.

A browser stays signed in for 30 days, a new password signs that account out everywhere, and
after five wrong passwords an address has to wait before it may try again. Passwords are kept
only as salted scrypt hashes in `~/.config/matchstick/web-accounts.json`. Accounts are for the
web page: anyone with a shell on the server can still run every `matchstick` command. The page
itself is plain HTTP: a tailnet encrypts it for you, but on an ordinary home network passwords
cross the network unencrypted, so pick ones used nowhere else. With or without a password, never put the page on
a public address. For HTTPS and a hostname on a tailnet, `tailscale serve 8787` in front
of it works too (run with `--host 127.0.0.1` then). `web install` writes a systemd user service,
`matchstick-web.service`; as with the timer, `loginctl enable-linger $USER` keeps it alive while you
are logged out, and `journalctl --user -u matchstick-web.service` shows its log. A backup started
from the page runs exactly like one started from the command line, and the page's device scans
pause while a backup runs so they never disturb its connection.

The page uses Tailscale for one thing only: the address to listen on. Backups still need the
device's Wi-Fi sync service, which iOS offers only while the device is on a Wi-Fi network; over
Tailscale that means the device can be on any Wi-Fi, not just the server's, but not on mobile
data. If the device changes network mid-backup, the run fails and is simply tried again.

## Things to know about backing up an iPhone without a cable

- **iOS asks for the passcode before each backup to a computer.** Apple added this in iOS 16.1 and
  15.7.1 and it applies to every tool, Finder and iTunes included
  ([iMazing's write-up](https://imazing.com/blog/ios-backup-passcode-prompt),
  [TidBITS](https://tidbits.com/2023/01/11/iphones-and-ipads-now-require-a-passcode-on-every-backup-sync/)).
  A scheduled backup therefore *starts* by itself, but someone has to enter the passcode on the
  device. Schedule it for a time the device is at hand; Matchstick sends a desktop notification when
  a scheduled backup begins. If nobody enters the passcode, the run is stopped after 45 minutes
  (changeable in Settings) and tried again at the next scheduled time.
- **The device has to be awake enough to answer.** iPhones answer on Wi-Fi most reliably while
  charging. A device that is away at its scheduled time is backed up when it next appears.
- **Same network, and the network has to allow discovery.** Devices are found with Bonjour (mDNS,
  UDP port 5353). Guest networks and "client isolation" on an access point block it, and so can a
  firewall on the computer: `sudo ufw allow mdns`, or
  `sudo firewall-cmd --permanent --add-service=mdns && sudo firewall-cmd --reload`.
- **The computer has to be on.** A user-level systemd timer cannot wake a sleeping computer. A run
  missed while it was off or asleep happens after it wakes.

## How it works on Linux

On a Mac, the system's `usbmuxd` knows about Wi-Fi devices as well as USB ones. The `usbmuxd` on
Linux only knows about USB. Matchstick does not need to replace it: it uses
[pymobiledevice3](https://github.com/doronz88/pymobiledevice3) as a library to browse Bonjour for
the device's `_apple-mobdev2._tcp` service, recognise it by the pair record made when you tapped
Trust, and talk to it directly over TCP. If Bonjour finds nothing, it also tries the address the
device last answered on. (If you do run a usbmuxd with network support, such as usbmuxd2 or
netmuxd, that is used too.)

A device paired without a cable (way C) is reached differently: pymobiledevice3 finds its
RemotePairing service over Bonjour and builds an in-process tunnel to it, with no root needed,
and the backup service is opened through that.

Schedules are fired by a systemd **user** timer (`matchstick-backup.timer`, no root needed) that runs
`matchstick schedule tick` every five minutes. It is installed when you switch a schedule on
and removed when none is left. To keep it running while you are logged out:
`loginctl enable-linger $USER`. Without systemd, due backups run only while the window is open.

Each backup runs in its own process, so it can be cancelled cleanly, and a per-device lock stops
the timer, the window and a manual run from ever backing up the same device at once.

## Command line

```
matchstick devices [--no-wifi] [--json]        list what is visible
matchstick pair [DEVICE]                       trust this computer (cable)
matchstick pair --wireless [--name N] [--port P]   pair with a code, no cable (iOS 27+, experimental)
matchstick trust export [DEVICE] [-o FILE]     write the pair record, to carry to another computer
matchstick trust import FILE [--udid U] [--address HOST]
matchstick trust list | forget DEVICE
matchstick address DEVICE [HOST ...] [--clear] where to find a device when Bonjour cannot;
                                                   several addresses are tried in order
matchstick wifi on|off [DEVICE]                cable-free backups on or off
matchstick backup [DEVICE] [--wifi|--usb] [--full] [--discard-incomplete] [--resume-wait MINUTES]
matchstick encryption status|on|off|change [DEVICE]
matchstick backups list [--sizes] [--json]
matchstick backups delete BACKUP [--permanent] [--yes]
matchstick backups clean UDID                  remove a half-finished backup
matchstick backups export BACKUP FOLDER        make a portable .matchstick archive
matchstick backups import ARCHIVE
matchstick schedule set [DEVICE] --daily|--hourly|--weekly|--biweekly|--monthly --at HH:MM
                            [--any-connection] [--always-full]
matchstick schedule list | enable | disable | remove | run | log | timer [install|remove]
matchstick settings [--backup-dir DIR] [--notifications on|off] [--stall-timeout MINUTES]
                        [--notify-command COMMAND] [--test-notification]
matchstick doctor
matchstick web serve|install [--tailscale] [--host H] [--port P]   a page for phones (see "Running on a server")
matchstick web password [--remove] [--stdin]                       the admin password; switches the login on
matchstick web account list | add NAME [--admin] | remove NAME | password NAME
matchstick web account assign NAME DEVICE | unassign DEVICE           accounts with their own devices
matchstick web account quota NAME SIZE|none                            a storage limit for an account
matchstick web status | uninstall
```

`DEVICE` can be a UDID, the end of one, or the device's name, and can be left out when only one
device is visible. Exit codes: 0 success, 1 failure, 2 device or drive not available right now,
130 cancelled.

## Where things are kept

| What | Where |
| --- | --- |
| Backups | `~/Documents/Matchstick Backups/<UDID>/` (change it in Settings) |
| Settings and schedules | `~/.config/matchstick/` |
| Run history, remembered devices, locks | `~/.local/state/matchstick/` |
| Timer units | `~/.config/systemd/user/matchstick-backup.{service,timer}` |
| Pair records | pymobiledevice3's folder: `~/.local/share/pymobiledevice3/` (`~/.pymobiledevice3/` on older installs). Mode 600; treat them like keys. |

Backups use Apple's own layout, the one Finder, iTunes, `idevicebackup2` and macOS Phosphor use, so
a backup folder can be copied between them. A `.matchstick` archive is a gzip-compressed tar of one backup folder, the same format as macOS
Phosphor's `.phosphor` archives; only the file extension differs, so renaming the file is enough to
move one between them.

If the backup folder is on an external or network drive that is not mounted, backups wait instead
of quietly filling the system disk.

## What is and is not here

Ported from macOS Phosphor, adapted for Linux:

- Device discovery over USB and Wi-Fi, trust, and the "show this device on Wi-Fi" switch
- New here, for machines that never see the cable: trust import and export, pairing with a code
  on iOS 27+, a fixed device address, and a notification command
- Full and incremental backups over Wi-Fi or USB, with progress, cancel, and a two-at-a-time queue
- Scheduled backups per device (hourly to monthly), retry when the device is away, run history
- Backup library: list, sizes, delete, clear incomplete backups, `.matchstick` export and import
- Backup encryption on, off, change password
- A readiness check (`doctor`)
- New here: a web page for servers (`web`), to start and follow backups from a phone over a tailnet

Not ported (these are the rest of the macOS app): browsing inside backups, exporting messages,
contacts, photos, notes, WhatsApp, Health, Safari and calendar data, app management, the device
file browser, diagnostics, restore to a device, device clone, location simulation, screen capture,
Apple Watch data, and localisation.

Changed on purpose:

| macOS Phosphor | Matchstick | Why |
| --- | --- | --- |
| Runs the `pymobiledevice3` command, falls back to `idevicebackup2` | Calls pymobiledevice3 as a library | Linux usbmuxd has no Wi-Fi device list; the library can find and reach the device itself. Also gives real progress numbers and keeps the encryption password off the command line. |
| App stays alive in the background to fire schedules | systemd user timer | Schedules run with the window closed. |
| A failed first backup leaves a folder you must clear by hand | That run removes the folder it created | Otherwise every later scheduled run stops at "Incomplete Backup Found". A folder that already existed is never removed automatically. |
| Deleting a backup is permanent | Goes to the trash; permanent only if you ask or there is no trash | Safer default. |
| macOS Keychain for backup passwords | Not stored | Not needed for making backups: the device encrypts them itself. |

## Troubleshooting

- **Nothing appears when I plug the device in.** Check `systemctl status usbmuxd`, and unlock the
  device: it cannot be trusted while locked.
- **Trust imported but the device never appears.** Wi-Fi sync has to have been switched on for it
  over a cable at some point (see way B); the server cannot switch it on. Check the device is awake
  and on the same network, then `matchstick doctor`. On another subnet, use
  `matchstick address`.
- **Trusted over USB but never appears on Wi-Fi.** Run `matchstick doctor`, and check the
  firewall and access-point notes above. Then plug it in once more and run `matchstick wifi on`
  again.
- **"IPv6 is switched off in this computer's kernel".** pymobiledevice3's Bonjour browser needs the
  IPv6 socket family to exist. Remove `ipv6.disable=1` from the kernel command line (disabling IPv6
  with sysctl instead is fine), or back up over USB.
- **"PySide6 6.12.0 is faulty on Python 3.11" when opening the window.** That PySide6 release
  mishandles reference counts on Python older than 3.12 and would crash the window after a while,
  so Matchstick refuses to start on it. Installing with the `[gui]` extra picks a working version by
  itself; if you installed PySide6 separately, run
  `pipx runpip matchstick install 'PySide6-Essentials>=6.8,<6.12'`.
- **The connection dropped part-way through a backup.** What was saved is kept. The run waits up
  to six hours (`--resume-wait MINUTES`) for the device to come back and then continues; the device
  asks for its passcode again. If the wait runs out, the next backup continues from the same
  point. An unfinished backup is not listed as a backup until it completes. To throw it away and
  start from nothing: *Start over* on the web page, *Remove Incomplete Backup* on the Backups
  page, or `matchstick backup --discard-incomplete --full`.
- **Scheduled backups never start.** `matchstick schedule list` shows the timer state and each
  schedule's last result; `matchstick schedule log` and
  `journalctl --user -u matchstick-backup.service` show what happened.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest                                   # 143 tests; no device, display or systemd needed
```

The suite passes on Python 3.13 with PySide6 6.12.0 and on Python 3.11 with PySide6 6.8.3.

Layout: `src/matchstick/` has `device.py` (everything that touches pymobiledevice3),
`backup_job.py` (one backup run), `backups.py` (the library on disk), `schedule.py` and `systemd.py`
(scheduling), `cli.py`, and `gui/` (PySide6).

## Licence

The code in this folder is MIT-licensed, like Matchstick itself; see [LICENSE](LICENSE) and
[NOTICE.md](NOTICE.md). Note that it imports pymobiledevice3, which is GPL-3.0-or-later, and
PySide6, which is LGPL-3.0. That is of no consequence for using it yourself, but it matters if you
redistribute a bundle: see NOTICE.md.
