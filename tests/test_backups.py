from __future__ import annotations

import io
import os
import tarfile
from pathlib import Path

import pytest

from matchstick import backups
from matchstick.backups import Health

from conftest import OTHER, UDID


def test_complete_backup_is_recognised(root, make_backup):
    path = make_backup(encrypted=True)
    assert backups.looks_like_backup_folder(path)
    assert backups.metadata_health(UDID, root) == (Health.COMPLETE, path)
    info = backups.BackupInfo.from_directory(path)
    assert info.device_name == "Sam's iPhone"
    assert info.model == "iPhone 16"
    assert info.udid == UDID and info.is_encrypted and info.is_full_backup
    assert info.app_count == 12
    assert info.last_backup_date.tzinfo is not None
    assert "ID …" + UDID[-8:] in info.identity_label


def test_zero_length_stubs_count_as_incomplete(root):
    # What an interrupted first backup leaves behind: metadata files that exist but are empty.
    folder = root / UDID
    folder.mkdir()
    (folder / "Info.plist").write_bytes(b"")
    (folder / "Manifest.plist").write_bytes(b"")
    assert not backups.looks_like_backup_folder(folder)
    assert backups.metadata_health(UDID, root)[0] is Health.INCOMPLETE
    assert not backups.has_existing_backup(UDID, root)
    assert backups.find_incomplete(root) == [folder]
    assert backups.discover(root) == []


def test_missing_backup(root):
    assert backups.metadata_health(UDID, root)[0] is Health.MISSING
    assert backups.find_incomplete(root) == []


def test_backup_path_rejects_traversal(root):
    for bad in ("", "..", ".", "a/b"):
        with pytest.raises(backups.BackupError):
            backups.backup_path(bad, root)


def test_discover_sorts_newest_first_and_ignores_other_folders(root, make_backup):
    make_backup(UDID, hours_ago=30)
    make_backup(OTHER, name="Kitchen iPad", hours_ago=2)
    (root / "holiday photos").mkdir()
    (root / "notes.txt").write_text("x")
    found = backups.discover(root)
    assert [b.udid for b in found] == [OTHER, UDID]


def test_discover_accepts_a_single_backup_folder(root, make_backup):
    path = make_backup()
    assert [b.path for b in backups.discover(path)] == [path]


def test_discover_missing_folder_is_empty_not_an_error(root):
    assert backups.discover(root / "nope") == []


def test_corrupt_plist_does_not_crash_discovery(root, make_backup):
    path = make_backup()
    (path / "Status.plist").write_bytes(b"not a plist")
    (path / "Manifest.plist").write_bytes(b"garbage")
    info = backups.discover(root)[0]
    assert info.is_encrypted is False and info.app_count == 0


def test_directory_size_and_format(root, make_backup):
    path = make_backup(payload_bytes=5000)
    assert backups.directory_size(path) >= 5000
    assert backups.format_size(None) == "…"
    assert backups.format_size(999) == "999 bytes"
    assert backups.format_size(1_500_000) == "1.5 MB"
    assert backups.format_size(48_000_000_000) == "48.0 GB"


# -- deleting ---------------------------------------------------------------


def test_delete_goes_to_the_xdg_trash_when_gio_is_absent(root, make_backup, sandbox, monkeypatch):
    monkeypatch.setattr(backups.shutil, "which", lambda _name: None)
    path = make_backup()
    backups.delete_backup(backups.BackupInfo.from_directory(path))
    assert not path.exists()
    trash = sandbox / ".local" / "share" / "Trash"
    assert (trash / "files" / UDID / "Info.plist").exists()
    info = (trash / "info" / f"{UDID}.trashinfo").read_text()
    assert info.startswith("[Trash Info]\nPath=") and "DeletionDate=" in info


def test_trash_keeps_both_when_names_collide(root, make_backup, sandbox, monkeypatch):
    monkeypatch.setattr(backups.shutil, "which", lambda _name: None)
    for _ in range(2):
        backups.delete_backup(backups.BackupInfo.from_directory(make_backup()))
    files = sorted(p.name for p in (sandbox / ".local" / "share" / "Trash" / "files").iterdir())
    assert files == [UDID, f"{UDID}.2"]


def test_permanent_delete(root, make_backup):
    path = make_backup()
    backups.delete_backup(backups.BackupInfo.from_directory(path), permanent=True)
    assert not path.exists()


def test_delete_incomplete_only_touches_recognisable_backup_folders(root, make_backup):
    # A complete backup is never "cleaned".
    complete = make_backup()
    assert backups.delete_incomplete(UDID, root, permanent=True) is None
    assert complete.exists()

    # A folder with no backup metadata at all is refused: it could be anything.
    stranger = root / OTHER
    stranger.mkdir()
    (stranger / "thesis.docx").write_text("important")
    with pytest.raises(backups.BackupError, match="recognisable"):
        backups.delete_incomplete(OTHER, root, permanent=True)
    assert (stranger / "thesis.docx").exists()

    # A half-written one is removed, but not if the caller confirmed a different path.
    (stranger / "Status.plist").write_bytes(b"x")
    with pytest.raises(backups.BackupError, match="changed"):
        backups.delete_incomplete(OTHER, root, expected_path=root / "elsewhere", permanent=True)
    assert backups.delete_incomplete(OTHER, root, expected_path=stranger, permanent=True) == stranger
    assert not stranger.exists()


def test_delete_incomplete_refuses_symlinks(root, sandbox):
    target = sandbox / "precious"
    target.mkdir()
    (target / "Info.plist").write_bytes(b"")
    (root / UDID).symlink_to(target)
    with pytest.raises(backups.BackupError):
        backups.delete_incomplete(UDID, root, permanent=True)
    assert target.exists()


# -- the backup folder --------------------------------------------------------


def test_unmounted_volume_detection(sandbox):
    assert backups.unmounted_volume_name(Path("/media/sam/BackupDrive/Matchstick")) == "BackupDrive"
    assert backups.unmounted_volume_name(Path("/run/media/sam/NAS/iphone")) == "NAS"
    assert backups.unmounted_volume_name(Path("/mnt/nas/backups")) == "nas"
    assert backups.unmounted_volume_name(sandbox / "Backups") is None
    assert backups.unmounted_volume_name(Path("/media")) is None


def test_validate_refuses_to_create_a_folder_on_an_absent_drive():
    ok, reason = backups.validate_backup_directory(Path("/media/nobody/GoneDrive/Matchstick Backups"))
    assert not ok and "GoneDrive" in reason and "not mounted" in reason
    assert not Path("/media/nobody").exists()


def test_validate_creates_a_missing_local_folder(sandbox):
    target = sandbox / "new" / "Backups"
    assert backups.validate_backup_directory(target) == (True, None)
    assert target.is_dir()
    assert backups.validate_backup_directory(sandbox / "other", create_if_missing=False)[0] is False


def test_validate_rejects_a_file_and_an_unwritable_folder(sandbox):
    file = sandbox / "file"
    file.write_text("x")
    assert backups.validate_backup_directory(file)[0] is False
    if os.geteuid() != 0:  # root ignores permission bits
        locked = sandbox / "locked"
        locked.mkdir(mode=0o500)
        assert backups.validate_backup_directory(locked)[0] is False


def test_cloud_folder_warning(sandbox):
    assert backups.backup_directory_warning(sandbox / "Dropbox" / "iphone")
    assert backups.backup_directory_warning(sandbox / "Nextcloud")
    assert backups.backup_directory_warning(sandbox / "Documents" / "Matchstick Backups") is None
    assert backups.backup_directory_warning(sandbox / "DropboxOther") is None


# -- archives ---------------------------------------------------------------


def test_archive_round_trip(root, make_backup, sandbox):
    path = make_backup(payload_bytes=20_000)
    info = backups.BackupInfo.from_directory(path)
    messages: list[str] = []
    archive = backups.export_archive(info, sandbox / "exports", progress=messages.append)
    assert archive.suffix == ".matchstick" and archive.name.startswith("Sam's_iPhone_")
    assert messages[-1].startswith("Archive created")
    assert not list((sandbox / "exports").glob(".*partial"))

    elsewhere = sandbox / "Restored"
    restored = backups.import_archive(archive, elsewhere)
    assert restored == elsewhere / UDID
    assert backups.looks_like_backup_folder(restored)
    assert (restored / "00" / "00demo").stat().st_size == 20_000
    assert not [p for p in elsewhere.iterdir() if p.name.startswith(".import-")]

    with pytest.raises(backups.BackupError, match="already exists"):
        backups.import_archive(archive, elsewhere)


def _tar(path: Path, members: list[tuple[tarfile.TarInfo, bytes]]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for member, data in members:
            tar.addfile(member, io.BytesIO(data) if data else None)
    return path


def _file(name: str, data: bytes = b"x") -> tuple[tarfile.TarInfo, bytes]:
    member = tarfile.TarInfo(name)
    member.size = len(data)
    return member, data


def test_import_rejects_paths_that_escape(root, sandbox):
    for name in ("../evil.txt", "/etc/evil", "UDID/../../evil"):
        archive = _tar(sandbox / "bad.matchstick", [_file(name)])
        with pytest.raises(backups.BackupError, match="unsafe"):
            backups.import_archive(archive, root)
    assert not (sandbox / "evil.txt").exists()
    assert list(root.iterdir()) == []


def test_import_rejects_links(root, sandbox):
    link = tarfile.TarInfo("UDID/escape")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc"
    archive = _tar(sandbox / "link.matchstick", [(link, b""), _file("UDID/escape/passwd")])
    with pytest.raises(backups.BackupError, match="unsafe"):
        backups.import_archive(archive, root)
    assert list(root.iterdir()) == []


def test_import_rejects_archives_that_are_not_one_backup(root, sandbox):
    two = _tar(sandbox / "two.matchstick", [_file("A/Info.plist"), _file("B/Info.plist")])
    with pytest.raises(backups.BackupError, match="exactly one"):
        backups.import_archive(two, root)
    hollow = _tar(sandbox / "hollow.matchstick", [_file("A/readme.txt")])
    with pytest.raises(backups.BackupError, match="complete iOS backup"):
        backups.import_archive(hollow, root)
    garbage = sandbox / "garbage.matchstick"
    garbage.write_bytes(b"this is not a tar file")
    with pytest.raises(backups.BackupError, match="could not be read"):
        backups.import_archive(garbage, root)
    assert list(root.iterdir()) == []


def test_cancelled_export_leaves_nothing_behind(root, make_backup, sandbox):
    import threading

    info = backups.BackupInfo.from_directory(make_backup(payload_bytes=1000))
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(backups.BackupError, match="cancelled"):
        backups.export_archive(info, sandbox / "exports", cancel=cancel)
    assert list((sandbox / "exports").iterdir()) == []
