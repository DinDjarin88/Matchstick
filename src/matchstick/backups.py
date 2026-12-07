"""The backup library on disk: find, inspect, check, delete, archive.

Backups use Apple's MobileBackup2 layout (``<root>/<UDID>/Info.plist`` and friends), the
same one Finder, iTunes, idevicebackup2 and upstream Phosphor read and write, so a backup
folder copied from any of those can be opened here and the other way round.
"""

from __future__ import annotations

import datetime as dt
import enum
import os
import plistlib
import shutil
import subprocess
import tarfile
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

from matchstick.models import model_name

INFO_PLIST = "Info.plist"
STATUS_PLIST = "Status.plist"
MANIFEST_PLIST = "Manifest.plist"
MANIFEST_DB = "Manifest.db"
KNOWN_MARKERS = (INFO_PLIST, STATUS_PLIST, MANIFEST_PLIST, MANIFEST_DB, "Manifest.mbdb")

ARCHIVE_EXTENSION = "matchstick"

ProgressFn = Callable[[str], None]


class BackupError(Exception):
    """A problem with a backup folder that the person can act on."""


class TrashUnavailableError(BackupError):
    """The folder could not be moved to the trash (it can still be deleted permanently)."""


class Health(enum.Enum):
    COMPLETE = "complete"
    MISSING = "missing"
    INCOMPLETE = "incomplete"


# ---------------------------------------------------------------------------
# Reading backup metadata
# ---------------------------------------------------------------------------


def _read_plist(path: Path) -> Optional[dict]:
    try:
        with open(path, "rb") as handle:
            data = plistlib.load(handle)
    except (OSError, ValueError, plistlib.InvalidFileException, OverflowError):
        return None
    except Exception:  # truncated or hostile plists raise a zoo of errors; none are fatal here
        return None
    return data if isinstance(data, dict) else None


def _as_utc(value: object) -> Optional[dt.datetime]:
    """plistlib returns naive datetimes that are in UTC; make that explicit."""
    if not isinstance(value, dt.datetime):
        return None
    return value.replace(tzinfo=dt.timezone.utc) if value.tzinfo is None else value.astimezone(dt.timezone.utc)


def _text(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


@dataclass(frozen=True)
class BackupInfo:
    """One device backup on disk."""

    id: str  # folder name (normally the UDID)
    path: Path
    device_name: str
    display_name: str
    product_type: str
    ios_version: str
    serial: str
    udid: str
    last_backup_date: Optional[dt.datetime]
    is_encrypted: bool
    is_full_backup: bool
    app_count: int
    size: Optional[int] = None  # bytes; None until measured (walking a big backup is slow)

    @property
    def model(self) -> str:
        return model_name(self.product_type) or "iOS device"

    @property
    def short_udid(self) -> str:
        source = self.udid or self.serial or self.id
        return source[-8:] if source else "Unknown"

    @property
    def identity_label(self) -> str:
        """Name, model and the tail of the identifier, so two same-named devices stay distinct."""
        if self.udid:
            ident = f"ID …{self.short_udid}"
        elif self.serial:
            ident = f"Serial …{self.short_udid}"
        else:
            ident = f"Backup …{self.short_udid}"
        return f"{self.device_name} • {self.model} • {ident}"

    def with_size(self, size: int) -> "BackupInfo":
        return replace(self, size=size)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "path": str(self.path),
            "device_name": self.device_name,
            "model": self.model,
            "product_type": self.product_type,
            "ios_version": self.ios_version,
            "serial": self.serial,
            "udid": self.udid,
            "last_backup_date": self.last_backup_date.isoformat() if self.last_backup_date else None,
            "is_encrypted": self.is_encrypted,
            "is_full_backup": self.is_full_backup,
            "app_count": self.app_count,
            "size": self.size,
        }

    @classmethod
    def from_directory(cls, path: Path, include_size: bool = False) -> Optional["BackupInfo"]:
        path = Path(path)
        info = _read_plist(path / INFO_PLIST)
        if info is None:
            return None
        status = _read_plist(path / STATUS_PLIST) or {}
        manifest = _read_plist(path / MANIFEST_PLIST) or {}
        lockdown = manifest.get("Lockdown") if isinstance(manifest.get("Lockdown"), dict) else {}
        apps = manifest.get("Applications")

        encrypted = manifest.get("IsEncrypted")
        if not isinstance(encrypted, bool):
            encrypted = False

        return cls(
            id=path.name,
            path=path,
            device_name=_text(info.get("Device Name")) or _text(lockdown.get("DeviceName")) or "Unknown",
            display_name=_text(info.get("Display Name")) or "Unknown",
            product_type=_text(info.get("Product Type")) or _text(lockdown.get("ProductType")),
            ios_version=_text(info.get("Product Version")) or _text(lockdown.get("ProductVersion")),
            serial=_text(info.get("Serial Number")) or _text(lockdown.get("SerialNumber")),
            udid=_text(info.get("Target Identifier"))
            or _text(info.get("Unique Identifier"))
            or _text(lockdown.get("UniqueDeviceID")),
            last_backup_date=_as_utc(info.get("Last Backup Date")) or _as_utc(status.get("Date")),
            is_encrypted=encrypted,
            is_full_backup=bool(status.get("IsFullBackup", False)),
            app_count=len(apps) if isinstance(apps, dict) else 0,
            size=directory_size(path) if include_size else None,
        )


def directory_size(path: Path, cancel: Optional[threading.Event] = None) -> int:
    """Bytes used by everything under ``path`` (symlinks are not followed)."""
    total = 0
    stack = [str(path)]
    while stack:
        if cancel is not None and cancel.is_set():
            break
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def format_size(size: Optional[int]) -> str:
    if size is None:
        return "…"
    value = float(size)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{int(value)} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.1f} TB"


# ---------------------------------------------------------------------------
# Completeness
# ---------------------------------------------------------------------------


def is_non_empty_file(path: Path) -> bool:
    """True when the file exists and has content.

    An interrupted backup often leaves zero-length Info.plist / Manifest.* stubs. Treating
    those as complete makes the next incremental backup fail on the device with
    MBErrorDomain/205 ("cannot parse a null plist").
    """
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def looks_like_backup_folder(path: Path) -> bool:
    path = Path(path)
    return is_non_empty_file(path / INFO_PLIST) and (
        is_non_empty_file(path / MANIFEST_PLIST) or is_non_empty_file(path / MANIFEST_DB)
    )


def unfinished_marker(path: Path) -> Path:
    """The file that says the backup folder ``path`` is still being filled.

    It sits beside the folder, not inside it, so the device never sees it when it lists the
    folder. A first backup that loses its connection is kept and continued by the next run; the
    marker stops the half-filled folder being taken for a finished backup in the meantime.
    """
    path = Path(path)
    return path.parent / f".{path.name}.unfinished"


def is_marked_unfinished(path: Path) -> bool:
    return unfinished_marker(path).is_file()


def mark_unfinished(path: Path) -> None:
    unfinished_marker(path).write_text("This backup has not finished yet. Matchstick continues it on the next run.\n")


def clear_unfinished(path: Path) -> None:
    unfinished_marker(path).unlink(missing_ok=True)


def is_complete_backup_folder(path: Path) -> bool:
    return looks_like_backup_folder(path) and not is_marked_unfinished(path)


def has_known_markers(path: Path) -> bool:
    return any((Path(path) / marker).exists() for marker in KNOWN_MARKERS)


def backup_path(udid: str, root: Path) -> Path:
    if not udid or "/" in udid or udid in (".", ".."):
        raise BackupError(f"Not a valid device identifier: {udid!r}")
    return Path(root) / udid


def metadata_health(udid: str, root: Path) -> tuple[Health, Path]:
    """Whether ``udid`` has a usable backup, none, or a half-written one that blocks the next run."""
    path = backup_path(udid, root)
    if not path.exists():
        return Health.MISSING, path
    if not path.is_dir():
        return Health.INCOMPLETE, path
    return (Health.COMPLETE if is_complete_backup_folder(path) else Health.INCOMPLETE), path


def has_existing_backup(udid: str, root: Path) -> bool:
    return metadata_health(udid, root)[0] is Health.COMPLETE


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def discover(root: Path) -> list[BackupInfo]:
    """Complete backups under ``root``, newest first.

    ``root`` may also be a single backup folder, which is common when someone points the
    folder picker at one backup rather than its parent.
    """
    root = Path(root)
    if not root.exists():
        return []
    if not root.is_dir():
        raise BackupError(f"{root} is not a folder.")
    if looks_like_backup_folder(root):
        single = BackupInfo.from_directory(root)
        return [single] if single else []
    try:
        names = sorted(os.listdir(root))
    except OSError as exc:
        raise BackupError(f"Cannot read the backup folder {root}: {exc.strerror or exc}") from exc

    found: list[BackupInfo] = []
    for name in names:
        candidate = root / name
        if not candidate.is_dir() or not is_complete_backup_folder(candidate):
            continue
        info = BackupInfo.from_directory(candidate)
        if info is not None:
            found.append(info)
    epoch = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    found.sort(key=lambda b: b.last_backup_date or epoch, reverse=True)
    return found


def find_incomplete(root: Path) -> list[Path]:
    """Folders under ``root`` left behind by a backup that never finished."""
    root = Path(root)
    if not root.is_dir() or looks_like_backup_folder(root):
        return []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    return [
        root / name
        for name in names
        if (root / name).is_dir() and not is_complete_backup_folder(root / name) and has_known_markers(root / name)
    ]


# ---------------------------------------------------------------------------
# The backup folder itself
# ---------------------------------------------------------------------------

_REMOVABLE_ROOTS = (("media",), ("run", "media"))


def unmounted_volume_name(path: Path) -> Optional[str]:
    """Name of the drive ``path`` lives on when that drive is not mounted, else None.

    A folder on an external or network drive that is absent is offline, not deleted.
    Creating it would put a plain directory where the mount point belongs and quietly fill
    the system disk, so callers treat this as "wait", never as "missing folder".
    """
    parts = Path(os.path.abspath(os.path.expanduser(str(path)))).parts
    if len(parts) < 2 or parts[0] != "/":
        return None
    volume_root: Optional[Path] = None
    name = ""
    for prefix in _REMOVABLE_ROOTS:
        depth = 1 + len(prefix)
        # /media/<user>/<volume> and /run/media/<user>/<volume>
        if tuple(parts[1:depth]) == prefix and len(parts) >= depth + 2:
            volume_root = Path(*parts[: depth + 2])
            name = parts[depth + 1]
            break
    if volume_root is None and parts[1] == "mnt" and len(parts) >= 3:
        volume_root = Path(*parts[:3])
        name = parts[2]
    if volume_root is None:
        return None
    return None if os.path.ismount(volume_root) else name


def validate_backup_directory(path: Path, create_if_missing: bool = True) -> tuple[bool, Optional[str]]:
    """Check the backup folder exists and is readable and writable before a run starts."""
    path = Path(path).expanduser()
    if not path.exists():
        volume = unmounted_volume_name(path)
        if volume:
            return False, (
                f'The drive "{volume}" that holds the backup folder is not mounted. '
                "Connect or mount it, then try again."
            )
        if not create_if_missing:
            return False, f"The backup folder does not exist: {path}"
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return False, f"Cannot create the backup folder {path}: {exc.strerror or exc}"
        return True, None
    if not path.is_dir():
        return False, f"{path} exists but is not a folder."
    if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        return False, (
            f"Matchstick cannot read or write {path}. Check the folder's permissions, "
            "or choose a different backup folder in Settings."
        )
    return True, None


def backup_directory_warning(path: Path) -> Optional[str]:
    """Warn about folders that are a poor live target for a backup."""
    expanded = os.path.abspath(os.path.expanduser(str(path)))
    home = str(Path.home())
    cloud_roots = [
        f"{home}/Dropbox",
        f"{home}/Google Drive",
        f"{home}/GoogleDrive",
        f"{home}/OneDrive",
        f"{home}/Nextcloud",
        f"{home}/ownCloud",
        f"{home}/pCloudDrive",
        f"{home}/MEGA",
        f"{home}/SynologyDrive",
        f"{home}/Insync",
        f"/run/user/{os.getuid()}/gvfs",
    ]
    if any(expanded == root or expanded.startswith(root + "/") for root in cloud_roots):
        return (
            "Cloud-synced folders are not recommended for live backups: files can sync while the "
            "device is still writing them. Use a local folder, then sync or export finished backups."
        )
    return None


def free_space(path: Path) -> Optional[int]:
    probe = Path(path).expanduser()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Deleting
# ---------------------------------------------------------------------------


def _unique_trash_name(files_dir: Path, info_dir: Path, name: str) -> str:
    candidate = name
    counter = 1
    while (files_dir / candidate).exists() or (info_dir / f"{candidate}.trashinfo").exists():
        counter += 1
        candidate = f"{name}.{counter}"
    return candidate


def _mount_point(path: Path) -> Path:
    probe = Path(os.path.abspath(path))
    while not os.path.ismount(probe) and probe != probe.parent:
        probe = probe.parent
    return probe


def _xdg_trash(path: Path) -> None:
    """Move ``path`` into the freedesktop.org trash without leaving its filesystem."""
    path = Path(os.path.abspath(path))
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    home_trash = data_home / "Trash"
    try:
        home_trash.mkdir(parents=True, exist_ok=True)
        same_device = os.stat(home_trash).st_dev == os.lstat(path).st_dev
    except OSError:
        same_device = False

    if same_device:
        trash_dir, recorded_path = home_trash, quote(str(path))
    else:
        top = _mount_point(path)
        trash_dir = top / f".Trash-{os.getuid()}"
        recorded_path = quote(os.path.relpath(path, top))

    files_dir, info_dir = trash_dir / "files", trash_dir / "info"
    try:
        files_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        info_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        name = _unique_trash_name(files_dir, info_dir, path.name)
        stamp = dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        info_file = info_dir / f"{name}.trashinfo"
        info_file.write_text(f"[Trash Info]\nPath={recorded_path}\nDeletionDate={stamp}\n", encoding="utf-8")
        try:
            os.rename(path, files_dir / name)
        except OSError:
            info_file.unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise TrashUnavailableError(f"Could not move {path} to the trash: {exc.strerror or exc}") from exc


def trash(path: Path) -> None:
    """Move a folder to the desktop trash (``gio trash`` when present, else the XDG trash)."""
    path = Path(path)
    gio = shutil.which("gio")
    if gio:
        try:
            result = subprocess.run([gio, "trash", "--", str(path)], capture_output=True, text=True, timeout=120)
            if result.returncode == 0 and not path.exists():
                return
        except (OSError, subprocess.SubprocessError):
            pass
    _xdg_trash(path)


def delete_backup(backup: BackupInfo, permanent: bool = False) -> None:
    """Remove a backup: to the trash by default, or for good when ``permanent`` is set."""
    path = Path(backup.path)
    if not path.is_dir() or path.is_symlink():
        raise BackupError(f"Refusing to delete {path}: it is not a backup folder.")
    if not has_known_markers(path):
        raise BackupError(f"Refusing to delete {path}: it does not contain backup metadata.")
    if permanent:
        shutil.rmtree(path)
    else:
        trash(path)


def delete_incomplete(
    udid: str, root: Path, expected_path: Optional[Path] = None, permanent: bool = False
) -> Optional[Path]:
    """Clear away a half-written backup so a fresh full backup can run.

    Refuses anything that is not exactly ``<root>/<udid>`` holding recognisable backup
    metadata. Returns the path removed, or None when there was nothing incomplete.
    """
    health, path = metadata_health(udid, root)
    if health is not Health.INCOMPLETE:
        return None
    if expected_path is not None and os.path.normpath(expected_path) != os.path.normpath(path):
        raise BackupError("The incomplete backup's location changed. Refresh the backup list and try again.")
    if not path.is_dir() or path.is_symlink():
        raise BackupError(f"Refusing to delete {path}: it is not a folder.")
    if not has_known_markers(path):
        raise BackupError(
            f"Refusing to delete {path} because it does not contain recognisable backup metadata. "
            "Delete it yourself if you are sure it is safe."
        )
    if permanent:
        shutil.rmtree(path)
    else:
        trash(path)
    clear_unfinished(path)
    return path


# ---------------------------------------------------------------------------
# .matchstick archives (a gzip-compressed tar of one backup folder)
# ---------------------------------------------------------------------------


def archive_name(backup: BackupInfo) -> str:
    safe = backup.device_name.replace(" ", "_").replace("/", "-") or "backup"
    when = (backup.last_backup_date or dt.datetime.now(dt.timezone.utc)).astimezone()
    return f"{safe}_{backup.short_udid}_{when.strftime('%Y-%m-%d_%H%M%S')}.{ARCHIVE_EXTENSION}"


def export_archive(
    backup: BackupInfo,
    destination_dir: Path,
    progress: Optional[ProgressFn] = None,
    cancel: Optional[threading.Event] = None,
) -> Path:
    """Pack a backup into a portable ``.matchstick`` file and return its path.

    The archive is written beside its final name and renamed into place only when complete,
    so a failed or cancelled export never damages an earlier archive of the same name.
    """
    say = progress or (lambda _text: None)
    destination_dir = Path(destination_dir)
    destination_dir.mkdir(parents=True, exist_ok=True)
    final = destination_dir / archive_name(backup)
    staging = destination_dir / f".{final.name}.{uuid.uuid4().hex}.partial"

    total = max(1, backup.size if backup.size is not None else directory_size(backup.path, cancel))
    done = 0
    last_report = 0.0
    source = Path(backup.path)
    try:
        with tarfile.open(staging, "w:gz", compresslevel=1) as tar:
            for current, dirs, files in os.walk(source):
                dirs.sort()
                rel_dir = os.path.join(source.name, os.path.relpath(current, source)) if current != str(source) else source.name
                tar.add(current, arcname=rel_dir, recursive=False)
                for name in sorted(files):
                    if cancel is not None and cancel.is_set():
                        raise BackupError("Export cancelled.")
                    full = os.path.join(current, name)
                    if os.path.islink(full) or not os.path.isfile(full):
                        continue
                    tar.add(full, arcname=os.path.join(rel_dir, name), recursive=False)
                    done += os.path.getsize(full)
                    now = time.monotonic()
                    if now - last_report >= 0.5:
                        last_report = now
                        say(f"Compressing backup… {min(99, int(done * 100 / total))}%")
        os.replace(staging, final)
    finally:
        Path(staging).unlink(missing_ok=True)
    say(f"Archive created: {final.name}")
    return final


def _safe_member_name(name: str) -> Optional[str]:
    """Normalised member path, or None when it is absolute or climbs out with ``..``."""
    while name.startswith("./"):
        name = name[2:]
    if name in ("", "."):
        return ""
    if name.startswith("/") or ".." in name.split("/"):
        return None
    return name.rstrip("/")


def import_archive(archive: Path, root: Path, progress: Optional[ProgressFn] = None) -> Path:
    """Unpack a ``.matchstick`` archive into the backup folder and return the new backup's path.

    Only plain files and folders are accepted (a real backup contains nothing else), paths may
    not leave the destination, and an existing backup is never overwritten.
    """
    say = progress or (lambda _text: None)
    archive, root = Path(archive), Path(root)
    try:
        with tarfile.open(archive, "r:*") as tar:
            members = tar.getmembers()
    except (OSError, tarfile.TarError, EOFError) as exc:
        raise BackupError(f"Import failed: the archive could not be read ({exc}).") from exc

    top_levels: set[str] = set()
    for member in members:
        name = _safe_member_name(member.name)
        if name is None or not (member.isfile() or member.isdir()):
            raise BackupError("Import failed: the archive contains unsafe entries.")
        if name:
            top_levels.add(name.split("/", 1)[0])
    if len(top_levels) != 1:
        raise BackupError("Import failed: the archive does not contain exactly one backup.")
    top = next(iter(top_levels))

    root.mkdir(parents=True, exist_ok=True)
    target = root / top
    if target.exists():
        raise BackupError(f"Import failed: a backup named {top} already exists in {root}.")

    say("Extracting backup archive…")
    staging = root / f".import-{uuid.uuid4().hex}"
    try:
        staging.mkdir()
        with tarfile.open(archive, "r:*") as tar:
            for member in tar:
                name = _safe_member_name(member.name)
                if not name or not (member.isfile() or member.isdir()):
                    continue
                destination = staging / name
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    continue
                with source, open(destination, "wb") as out:
                    shutil.copyfileobj(source, out, length=1024 * 1024)
                with_mtime = member.mtime
                os.utime(destination, (with_mtime, with_mtime))
        extracted = staging / top
        if not looks_like_backup_folder(extracted):
            raise BackupError("Import failed: the archive did not contain a complete iOS backup.")
        os.rename(extracted, target)
    except (OSError, tarfile.TarError, EOFError) as exc:
        raise BackupError(f"Import failed: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    say("Import complete")
    return target
