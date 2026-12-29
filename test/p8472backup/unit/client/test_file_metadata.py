import asyncio
import ctypes
import errno
import os
import stat
from base64 import b64encode
from collections import deque
from collections.abc import AsyncGenerator, Iterable
from contextlib import closing
from io import BytesIO
from pathlib import Path, PurePosixPath
from struct import pack
from unittest.mock import Mock, call

import pytest

from p8472backup.archive.compression import COMPRESSION_NONE
from p8472backup.archive.datacontent import DataContent
from p8472backup.archive.metacontent import MetaContent
from p8472backup.archive.objects import TYPE_DATA, ObjectId, ObjectIdHash
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client import file_metadata, restore_operations
from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.config import load_backup_set
from p8472backup.client.encryption import ArchiveContent
from p8472backup.client.file_metadata import archive_permissions, birth_time, decode_holes, decode_xattrs, device_number, open_source, read_flags, read_holes, read_xattrs, set_flags
from p8472backup.client.restore_operations import _apply_attributes, _RestoredMetadata, _write_entry


@pytest.mark.parametrize(("child_first", "exclude_link"), ((False, False), (True, False), (False, True)))
def test_backup_rejects_a_source_below_an_archived_symbolic_link(tmp_path: Path, child_first: bool, exclude_link: bool) -> None:
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (target / "report.txt").write_bytes(b"report")
    (source / "current").symlink_to(target, target_is_directory=True)
    roots = '"source/current/report.txt", "source"' if child_first else '"source", "source/current/report.txt"'
    config = tmp_path / "test.toml"
    exclusions = '\n[exclusions]\nexclusions = ["current"]\n' if exclude_link else ""
    config.write_text(f"[common]\npaths = [{roots}]\n{exclusions}", encoding="utf-8")

    with closing(BackupOperations._iter_snapshot_contents(config, load_backup_set(config), bytes(32), ObjectIdHash.SHA256)) as records:
        if exclude_link:
            root = tuple(records)[-1][1]
            assert isinstance(root, SnapshotRootContent)
            assert len(root.metadata_ids) == 2
        else:
            with pytest.raises(ValueError, match=r"Backup source .*current/report\.txt.* is below archived symbolic link .*current"):
                for _, content, _ in records:
                    assert not isinstance(content, SnapshotRootContent)


def test_snapshot_metadata_restores_directory_and_inode_attributes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir(mode=0o750)
    original = source / "file"
    with original.open("wb") as output:
        output.write(b"start")
        output.seek(4 * 1024**2)
        output.write(b"end")
    os.link(original, source / "alias")
    os.mkfifo(source / "pipe", 0o640)
    (source / "symlink").symlink_to("file")
    os.setxattr(original, "user.binary", b"a\0\xff")
    acl = pack("<I", 2) + b"".join(pack("<HHI", *entry) for entry in ((1, 6, 0xFFFFFFFF), (2, 4, os.getuid()), (4, 4, 0xFFFFFFFF), (16, 4, 0xFFFFFFFF), (32, 0, 0xFFFFFFFF)))
    os.setxattr(original, "system.posix_acl_access", acl)
    original.chmod(0o1640)
    times = (1_740_000_000_123_456_789, 1_700_000_000_987_654_321)
    os.utime(original, ns=times)
    os.utime(source, ns=times)
    before = original.stat()
    with original.open("rb") as stream:
        holes = read_holes(stream.fileno(), before.st_size)
        original_flags = read_flags(stream.fileno())
        if original_flags is not None:
            set_flags(stream.fileno(), original_flags | 0x40, 0x40)
    # Set the expected access time after probing the open source.
    os.utime(original, ns=times)
    before = original.stat()
    config = tmp_path / "test.toml"
    config.write_text('[common]\npaths = ["source"]\n')
    objects = {
        identity[1]: MetaContent.from_plaintext(content.to_plaintext()) if isinstance(content, MetaContent) else content
        for identity, content, _ in BackupOperations._iter_snapshot_contents(config, load_backup_set(config), bytes(32), ObjectIdHash.SHA256)
    }
    root = next(content for content in objects.values() if isinstance(content, MetaContent) and content.metadata["type"] == "directory")
    archived = objects[root.children[b"file"]]
    assert isinstance(archived, MetaContent)
    assert archived.metadata["ctime_ns"] == before.st_ctime_ns
    assert archived.metadata["atime_ns"] == before.st_atime_ns
    assert archived.metadata.get("holes", []) == holes
    assert original.stat().st_ctime_ns == before.st_ctime_ns
    assert original.stat().st_mtime_ns == before.st_mtime_ns

    async def read_metadata() -> AsyncGenerator[tuple[ObjectId, MetaContent, None]]:
        for object_id in root.children.values():
            content = objects[object_id]
            assert isinstance(content, MetaContent)
            yield object_id, content, None

    async def read_data(references: Iterable[tuple[ObjectId, int]]) -> AsyncGenerator[ArchiveContent]:
        for object_id, _ in references:
            content = objects[object_id]
            assert isinstance(content, DataContent)
            yield content

    destination = tmp_path / "destination"
    status = _RestoredMetadata()
    assert asyncio.run(_write_entry(root, destination, PurePosixPath("/destination"), status, read_metadata(), read_data))
    assert not status.failed
    restored = destination / "file"
    info = restored.stat()
    assert (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (before.st_uid, before.st_gid, 0o1640)
    assert (info.st_atime_ns, info.st_mtime_ns) == times
    assert (destination.stat().st_atime_ns, destination.stat().st_mtime_ns) == times
    assert (destination / "alias").stat().st_ino == info.st_ino
    assert stat.S_ISFIFO((destination / "pipe").stat().st_mode)
    assert os.readlink(destination / "symlink") == "file"
    assert os.getxattr(restored, "user.binary") == b"a\0\xff"
    assert os.getxattr(restored, "system.posix_acl_access") == acl
    assert restored.read_bytes() == b"start" + bytes(4 * 1024**2 - 5) + b"end"
    with restored.open("rb") as stream:
        assert read_holes(stream.fileno(), info.st_size) == holes
        if original_flags is not None:
            assert read_flags(stream.fileno()) == original_flags | 0x40


@pytest.mark.parametrize(("entry_type", "kind", "major", "minor"), (("character-device", stat.S_IFCHR, 1, 3), ("block-device", stat.S_IFBLK, 8, 0)))
def test_device_node_creation_uses_archived_device_number(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry_type: str, kind: int, major: int, minor: int) -> None:
    path = tmp_path / "device"
    target = PurePosixPath("/device")
    entry = MetaContent({"type": entry_type, "mode": "0600", "mtime_ns": 10, "major": major, "minor": minor})
    state = _RestoredMetadata()

    def denied(node: Path, mode: int, device: int) -> None:
        assert (node, mode, os.major(device), os.minor(device)) == (path, kind | 0o600, major, minor)
        raise PermissionError("test device creation denied")

    monkeypatch.setattr(os, "mknod", denied)
    read = Mock(side_effect=AssertionError("A device node has no archive data to read"))
    assert not asyncio.run(_write_entry(entry, path, target, state, read, read))
    assert state.failed
    assert not path.exists()


@pytest.mark.parametrize(
    ("fields", "message"),
    (
        ({"flags": 1 << 31}, "Invalid archived filesystem flags"),
        ({"hardlink": ""}, "Invalid archived hardlink"),
        ({"size": 1}, "Invalid archived file size"),
    ),
)
def test_restore_refuses_unusable_inode_metadata_without_creating_files(tmp_path: Path, fields: dict[str, int | str], message: str) -> None:
    path = tmp_path / "report"
    entry = MetaContent({"type": "file", "mode": "0600", "mtime_ns": 10, "size": 0, **fields})
    read = Mock(side_effect=AssertionError("Invalid metadata cannot be used to read archive data"))

    with pytest.raises(ValueError, match=message):
        asyncio.run(_write_entry(entry, path, PurePosixPath("/report"), _RestoredMetadata(), read, read))
    assert not path.exists()


@pytest.mark.parametrize("kind", ("file", "directory"))
def test_restore_keeps_inode_when_flag_application_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    path = tmp_path / "restored"
    fields = {"type": kind, "mode": "0600", "mtime_ns": 10, "flags": 0}
    if kind == "file":
        fields["size"] = 0
    entry = MetaContent(fields)
    state = _RestoredMetadata()
    monkeypatch.setattr(restore_operations, "set_flags", Mock(side_effect=PermissionError(errno.EPERM, "filesystem flags denied")))

    async def empty(_: Iterable[object]) -> AsyncGenerator[MetaContent]:
        entries: tuple[MetaContent, ...] = ()
        for item in entries:
            yield item

    assert asyncio.run(_write_entry(entry, path, PurePosixPath("/restored"), state, Mock(), empty))
    assert path.is_dir() if kind == "directory" else path.read_bytes() == b""
    assert state.failed


def test_restore_rejects_an_invalid_owner_before_changing_existing_attributes(tmp_path: Path) -> None:
    path = tmp_path / "report"
    path.write_bytes(b"existing contents")
    path.chmod(0o640)
    entry = MetaContent({"type": "file", "mode": "0700", "mtime_ns": 10, "uid": -1})
    with pytest.raises(ValueError, match="Invalid archived owner"):
        _apply_attributes(entry, path, PurePosixPath("/report"), _RestoredMetadata(), 0)
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert path.read_bytes() == b"existing contents"


def test_restore_rejects_out_of_order_metadata(tmp_path: Path) -> None:
    root = MetaContent({"type": "directory"}, children={b"file": b"x" * 32})

    async def children() -> AsyncGenerator[tuple[ObjectId, MetaContent, None]]:
        yield b"y" * 32, MetaContent({"type": "file", "size": 0}), None

    with pytest.raises(ValueError, match="Unexpected recovery metadata order"):
        asyncio.run(_write_entry(root, tmp_path / "dest", PurePosixPath("/dest"), _RestoredMetadata(), children(), Mock()))
    assert not (tmp_path / "dest/file").exists()


@pytest.mark.parametrize(("size", "message"), ((2, "exceed the archived file size"), (4, "do not match the archived file size")))
def test_restore_rejects_chunks_of_the_wrong_size(tmp_path: Path, size: int, message: str) -> None:
    path = tmp_path / "staged"
    entry = MetaContent({"type": "file", "mode": "0600", "mtime_ns": 10, "size": size}, chunk_ids=(bytes(32),))

    async def read_ahead(refs: Iterable[tuple[ObjectId, int]]) -> AsyncGenerator[ArchiveContent]:
        assert tuple(refs) == ((bytes(32), TYPE_DATA),)
        yield DataContent(COMPRESSION_NONE, 3, b"abc")

    with pytest.raises(ValueError, match=message):
        asyncio.run(_write_entry(entry, path, PurePosixPath("/report"), _RestoredMetadata(), Mock(), read_ahead))


def test_restore_refuses_to_publish_over_a_new_destination(tmp_path: Path) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    destination = tmp_path / "report"
    destination.mkdir()
    (destination / "keep").write_bytes(b"existing file")

    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(FileExistsError):
            restore_operations._publish_entry(staged, parent, PurePosixPath("/report"), set(), overwrite=False)
    finally:
        os.close(parent)
    assert staged.is_dir()
    assert (destination / "keep").read_bytes() == b"existing file"


def test_device_node_backup_uses_only_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    node = Path("/dev/null")
    info = node.stat()
    if not stat.S_ISCHR(info.st_mode):
        pytest.skip("/dev/null is not a character device")
    config = tmp_path / "test.toml"
    config.write_text('[common]\npaths = ["/dev/null"]\n')
    monkeypatch.setattr(os, "open", Mock(side_effect=AssertionError("A device node must never be opened")))
    _, meta, _ = next(BackupOperations._iter_snapshot_contents(config, load_backup_set(config), bytes(32), ObjectIdHash.SHA256))
    assert isinstance(meta, MetaContent)
    assert meta.metadata["type"] == "character-device"
    assert (meta.metadata["major"], meta.metadata["minor"]) == (os.major(info.st_rdev), os.minor(info.st_rdev))
    assert meta.chunk_ids == ()


def test_restore_never_applies_elevated_bits_for_the_wrong_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "program"
    path.touch()
    os.setxattr(path, "user.note", b"before")
    entry = MetaContent(
        {
            "type": "file",
            "mode": "6750",
            "uid": os.getuid() + 1,
            "mtime_ns": 10,
            "xattrs": {b64encode(b"security.capability").decode(): "AA==", b64encode(b"user.note").decode(): b64encode(b"after").decode()},
        }
    )
    metadata = _RestoredMetadata()
    monkeypatch.setattr(os, "chown", Mock(side_effect=PermissionError("test owner change denied")))
    setxattr = Mock(wraps=os.setxattr)
    monkeypatch.setattr(os, "setxattr", setxattr)
    _apply_attributes(entry, path, PurePosixPath("/program"), metadata, 0)
    assert metadata.failed
    assert stat.S_IMODE(path.stat().st_mode) == 0o750
    assert os.getxattr(path, "user.note") == b"after"
    setxattr.assert_called_once_with(path, b"user.note", b"after", follow_symlinks=False)


@pytest.mark.parametrize("error_number", (errno.EPERM, errno.ENOENT))
def test_source_open_retries_only_rejected_noatime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_number: int) -> None:
    path = tmp_path / "source"
    flags = os.O_RDONLY | os.O_NOFOLLOW
    opener = Mock(side_effect=(OSError(error_number, "test open failure"), 17))
    monkeypatch.setattr(os, "open", opener)

    if error_number == errno.EPERM:
        assert open_source(path, flags) == 17
        assert opener.call_args_list == [call(path, flags | os.O_NOATIME), call(path, flags)]
    else:
        with pytest.raises(OSError) as failure:
            open_source(path, flags)
        assert failure.value.errno == errno.ENOENT
        opener.assert_called_once_with(path, flags | os.O_NOATIME)


@pytest.mark.parametrize("result", ("unavailable", "omitted", errno.ENOSYS, errno.EIO))
def test_birth_time_falls_back_only_when_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: str | int) -> None:
    path = tmp_path / "source"
    if result == "unavailable":
        monkeypatch.setattr(file_metadata, "_STATX", None)
    elif result == "omitted":
        # A successful statx without STATX_BTIME leaves the zeroed result mask.
        monkeypatch.setattr(file_metadata, "_STATX", Mock(return_value=0))
    else:
        monkeypatch.setattr(file_metadata, "_STATX", Mock(return_value=-1))
        monkeypatch.setattr(ctypes, "get_errno", lambda: result)

    if result == errno.EIO:
        with pytest.raises(OSError) as failure:
            birth_time(path, None)
        assert failure.value.errno == errno.EIO
    else:
        assert birth_time(path, None) is None


@pytest.mark.parametrize("error_number", (errno.EOPNOTSUPP, errno.EIO))
def test_attribute_reads_distinguish_unsupported_filesystems_from_io_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_number: int) -> None:
    path = tmp_path / "source"
    error = OSError(error_number, "test attribute read failure")
    monkeypatch.setattr(os, "listxattr", Mock(side_effect=error))
    monkeypatch.setattr(file_metadata, "ioctl", Mock(side_effect=error))

    if error_number == errno.EOPNOTSUPP:
        assert read_xattrs(path, None) == {}
        assert read_flags(17) is None
        set_flags(17, 0, file_metadata.ARCHIVED_FLAGS)
    else:
        with pytest.raises(OSError, match="test attribute read failure"):
            read_xattrs(path, None)
        with pytest.raises(OSError, match="test attribute read failure"):
            read_flags(17)
    with pytest.raises(OSError, match="test attribute read failure"):
        set_flags(17, file_metadata.RESTRICTIVE_FLAGS, file_metadata.ARCHIVED_FLAGS)


def test_setting_flags_detects_a_filesystem_that_drops_the_update(monkeypatch: pytest.MonkeyPatch) -> None:
    ioctl = Mock(side_effect=(pack("=I", 0), b"", pack("=I", 0)))
    monkeypatch.setattr(file_metadata, "ioctl", ioctl)
    with pytest.raises(OSError, match="Filesystem did not retain the requested flags"):
        set_flags(17, file_metadata.RESTRICTIVE_FLAGS, file_metadata.ARCHIVED_FLAGS)
    assert ioctl.call_count == 3


@pytest.mark.parametrize("value", ([], {"dXNlci5ub3Rl": 1}, {"AA==": ""}))
def test_restore_rejects_malformed_xattrs(value: object) -> None:
    with pytest.raises(ValueError, match="Invalid archived extended attribute"):
        decode_xattrs({"xattrs": value})


@pytest.mark.parametrize("value", ({}, ["range"], [[0]], [[0, 5], [4, 8]]))
def test_restore_rejects_malformed_or_overlapping_sparse_ranges(value: object) -> None:
    with pytest.raises(ValueError, match="Invalid archived sparse range"):
        decode_holes({"holes": value}, 8)


def test_restore_rejects_invalid_mode_and_device_numbers() -> None:
    with pytest.raises(ValueError, match="Invalid archived file permissions"):
        archive_permissions({"mode": "0680"})
    with pytest.raises(ValueError, match="Invalid archived major"):
        device_number({"major": True, "minor": 0})
    with pytest.raises(ValueError, match="Invalid archived device number"):
        device_number({"major": 4096, "minor": 0})


@pytest.mark.parametrize("next_data", (errno.ENXIO, errno.EINVAL, errno.EIO, 0))
def test_sparse_scan_handles_the_last_hole_and_seek_errors(monkeypatch: pytest.MonkeyPatch, next_data: int) -> None:
    outcome = OSError(next_data, "test SEEK_DATA failure") if next_data else 0
    seek = Mock(side_effect=(0, outcome, 0))
    monkeypatch.setattr(os, "lseek", seek)
    if next_data == errno.ENXIO:
        assert read_holes(17, 16) == [[0, 16]]
    elif next_data == errno.EINVAL:
        assert read_holes(17, 16) == []
    else:
        with pytest.raises(OSError, match="test SEEK_DATA failure|Invalid sparse range"):
            read_holes(17, 16)
    assert seek.call_args_list == [call(17, 0, os.SEEK_HOLE), call(17, 0, os.SEEK_DATA), call(17, 0, os.SEEK_SET)]


def test_restore_keeps_sparse_holes_across_chunk_boundaries() -> None:
    holes = deque([(1, 5)])
    output = BytesIO()
    restore_operations._write_sparse_chunk(output, b"a\0\0", 0, holes)
    restore_operations._write_sparse_chunk(output, b"\0\0b", 3, holes)
    assert not holes
    assert output.getvalue() == b"a\0\0\0\0b"
    with pytest.raises(ValueError, match="Nonzero archived file data in a sparse hole"):
        restore_operations._write_sparse_chunk(BytesIO(), b"ab", 0, deque([(1, 2)]))


def test_restrictive_flags_are_applied_only_to_the_published_inodes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    installed = tmp_path / "installed"
    installed.mkdir()
    original = tmp_path / "original"
    original.write_bytes(b"archived file")
    changed = tmp_path / "changed"
    changed.write_bytes(b"archived file")
    metadata = _RestoredMetadata()
    flags = file_metadata.RESTRICTIVE_FLAGS
    entry = MetaContent({"type": "file", "mode": "0600", "mtime_ns": 10})
    _apply_attributes(entry, original, PurePosixPath("/installed/file"), metadata, flags)
    _apply_attributes(entry, changed, PurePosixPath("/installed/changed"), metadata, flags)
    metadata.flags.append((PurePosixPath("/installed"), installed.stat(), flags))
    metadata.merged_dirs.add(PurePosixPath("/installed"))
    original.rename(installed / "file")
    (installed / "changed").write_bytes(b"replaced file")
    calls = []

    def apply_flags(fd: int, restored_flags: int, mask: int) -> None:
        assert (restored_flags, mask) == (flags, flags)
        calls.append(os.fstat(fd).st_ino)

    monkeypatch.setattr(restore_operations, "set_flags", apply_flags)
    restore_operations._apply_restrictive_flags(metadata)
    assert calls == [(installed / "file").stat().st_ino]
    assert metadata.failed
    assert (installed / "changed").read_bytes() == b"replaced file"


def test_restore_reports_dropped_special_mode_bits_and_denied_times(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "program"
    path.write_bytes(b"archived file")
    path.chmod(0o640)
    target = PurePosixPath("/program")
    entry = MetaContent({"type": "file", "mode": "2640", "mtime_ns": 10})
    metadata = _RestoredMetadata()
    report = Mock(wraps=metadata.report)
    monkeypatch.setattr(metadata, "report", report)
    monkeypatch.setattr(Path, "chmod", Mock(return_value=None))
    monkeypatch.setattr(os, "utime", Mock(side_effect=PermissionError(errno.EPERM, "timestamp update denied")))

    _apply_attributes(entry, path, target, metadata, 0)

    assert metadata.failed
    assert [item.args[:2] for item in report.call_args_list] == [(target, "mode"), (target, "atime/mtime")]
    assert path.read_bytes() == b"archived file"


def test_restore_copies_the_entry_if_the_hardlink_target_was_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    original = tmp_path / "original"
    original.touch()
    installed = tmp_path / "installed"
    installed.write_bytes(b"unrelated file")
    destination = tmp_path / "destination"
    contents = b"archived file"
    chunk_id = b"d" * 32
    entry = MetaContent({"type": "file", "mode": "0600", "mtime_ns": 10, "size": len(contents), "hardlink": "archived inode"}, (chunk_id,))
    metadata = _RestoredMetadata()
    metadata.links[("archived inode", "file", (chunk_id,))] = (PurePosixPath("/installed"), original.stat())

    async def read(ids: Iterable[tuple[ObjectId, int]]) -> AsyncGenerator[ArchiveContent]:
        for object_id, kind in ids:
            assert (object_id, kind) == (chunk_id, TYPE_DATA)
            yield DataContent(COMPRESSION_NONE, len(contents), contents)

    assert asyncio.run(_write_entry(entry, destination, PurePosixPath("/destination"), metadata, Mock(), read))
    assert metadata.failed
    assert destination.read_bytes() == contents
    assert installed.read_bytes() == b"unrelated file"
