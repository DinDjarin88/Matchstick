# Notices

## Origin

Phosphor for Linux is a port of part of [Phosphor](https://github.com/momenbasel/Phosphor)
(MIT licence, copyright (c) 2026 Moamen Basel and Phosphor Contributors). The backup-folder checks,
the scheduling arithmetic, the backup queue, the Wi-Fi grace cache, the `.phosphor` archive format,
the product-name table and the application icon are taken from or closely follow that project.
The original copyright notice is kept in [LICENSE](LICENSE), which also covers the new code here.

This port is not affiliated with or endorsed by the Phosphor project, and neither is affiliated with
Apple. iPhone, iPad, iOS, Finder and iTunes are trademarks of Apple Inc.

## Dependencies and their licences

| Dependency | Licence | How it is used |
| --- | --- | --- |
| [pymobiledevice3](https://github.com/doronz88/pymobiledevice3) | GPL-3.0-or-later | imported as a library (`src/phosphor_linux/device.py`, `backup_job.py`) |
| [PySide6 / Qt](https://doc.qt.io/qtforpython-6/) | LGPL-3.0 (or GPL) | the window (`src/phosphor_linux/gui/`), optional |

macOS Phosphor runs pymobiledevice3 as a separate command. This port imports it instead, because
that is what makes Wi-Fi backups work with the stock Linux usbmuxd. A consequence worth knowing:
a program that imports a GPL library is generally treated as a combined work, so if you
**redistribute** Phosphor for Linux together with pymobiledevice3 (an AppImage, a Flatpak, a distro
package that bundles it), the GPL's terms are likely to apply to that bundle. MIT-licensed code is
compatible with that. Installing and using it yourself with `pipx` or `pip` raises no such
question. This is a description of the licences, not legal advice.
