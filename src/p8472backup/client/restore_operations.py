"""Restore selected snapshot entries over SSH."""

from __future__ import annotations

import os
from base64 import b64decode
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterable, Iterator
from contextlib import aclosing, contextmanager, suppress
from itertools import batched, islice
from json import dumps
from pathlib import Path, PurePosixPath
from stat import S_IMODE, S_ISDIR
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast
from uuid import UUID

from p8472backup.archive.datacontent import DataContent
from p8472backup.archive.metacontent import MetaContent
from p8472backup.archive.objects import HEADER_SIZE, MAX_OBJECT_BODY_SIZE, OBJECT_ID_SIZE, TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT, Object, ObjectId
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.config import client_rss_headroom, find_config_dir
from p8472backup.client.connection import ClientConnection
from p8472backup.client.state import locked_client_state
from p8472backup.protocol.header import MAX_METADATA_BATCH_BYTES, MAX_METADATA_BATCH_IDS, MAX_SET_REQUEST_BYTES, UUID_BYTES, Action, RecoverSubAction


if TYPE_CHECKING:
    from p8472backup.client.encryption import ArchiveContent, ReadSession
    from p8472backup.protocol.header import FrameHeader


_READ_AHEAD = 4
_READ_AHEAD_HEADROOM = 1024**2


async def recover(path: str, *, server: str | None, name: str | None, snapshot_id: UUID | None, force: bool = False) -> None:
    """Recreate one archived path under the current directory."""
    await _restore_snapshot(Action.RECOVER, server=server, name=name, snapshot_id=snapshot_id, force=force, path=archive_path(path))


async def restore(*, server: str | None, name: str | None, snapshot_id: UUID | None, force: bool = False) -> None:
    """Recreate all archived source roots under the current directory."""
    await _restore_snapshot(Action.RESTORE, server=server, name=name, snapshot_id=snapshot_id, force=force, path=None)


async def _restore_snapshot(action: Action, *, server: str | None, name: str | None, snapshot_id: UUID | None, force: bool, path: PurePosixPath | None) -> None:
    """Select and unlock a snapshot, then verify and install the requested entries."""
    from p8472backup.client.encryption import ReadSession

    overwrite = force
    if path is not None and not overwrite and _destination_exists(path):
        _confirm_overwrite(path)
        overwrite = True

    selection: dict[str, str] = {}
    if name is not None:
        selection["name"] = name
    if snapshot_id is not None:
        selection["snapshot"] = str(snapshot_id)
    request = dumps(selection).encode("utf-8")
    if len(request) > MAX_SET_REQUEST_BYTES:
        raise ValueError("Recovery selection exceeds the maximum size")

    config_directory = find_config_dir()
    with locked_client_state(server) as (_, state, _):
        command = ClientConnection.ssh_command_for_state(state, directory=config_directory)
    batch_request = dumps({**selection, "metadata_batch": True}).encode("utf-8")
    selected = None
    if len(batch_request) <= MAX_SET_REQUEST_BYTES:
        try:
            selected = await ClientConnection.exchange(action, 2 * UUID_BYTES, payload=batch_request, sub_action=RecoverSubAction.SELECT, command=command)
        except ValueError as error:
            # Older servers reject unrecognized selection fields.
            if str(error) != "Invalid recovery selection":
                raise
    metadata_batch = selected is not None
    if selected is None:
        selected = await ClientConnection.exchange(action, 2 * UUID_BYTES, payload=request, sub_action=RecoverSubAction.SELECT, command=command)
    if len(selected) != 2 * UUID_BYTES or (snapshot_id is not None and selected[UUID_BYTES:] != snapshot_id.bytes):
        raise ValueError("Invalid recovery selection response")
    encryption_key = await BackupOperations.unlock_key(state, UUID(bytes=selected[:UUID_BYTES]), command=command)
    session = ReadSession(encryption_key, client_id=state.client_id, key_id=state.default_key_id)
    read_window = _READ_AHEAD if client_rss_headroom(config_directory) >= _READ_AHEAD_HEADROOM else 1
    metadata_window = MAX_METADATA_BATCH_IDS if metadata_batch and read_window > 1 else 1
    buffered_metadata = 0

    entries: list[tuple[PurePosixPath, MetaContent]] | None = None
    expected_root_id: ObjectId | None = None
    while True:
        async with ClientConnection.open(command) as connection:
            root_id = await connection.request(action, OBJECT_ID_SIZE, payload=selected, sub_action=RecoverSubAction.START, timeout=60)
            if len(root_id) != OBJECT_ID_SIZE or (expected_root_id is not None and root_id != expected_root_id):
                raise ValueError("Invalid recovery root ID")
            expected_root_id = root_id

            async def read(object_id: ObjectId, object_type: int) -> ArchiveContent:
                return await read_snapshot_object(connection, action, object_id, object_type, session=session)

            async def read_metadata(ids: Iterable[ObjectId]) -> AsyncGenerator[MetaContent]:
                """Read sibling metadata in bounded batches and decode each entry on demand."""
                nonlocal buffered_metadata
                for group in batched(ids, metadata_window):
                    received = 0
                    if len(group) > 1 and buffered_metadata + MAX_METADATA_BATCH_BYTES <= _READ_AHEAD_HEADROOM:
                        records = await connection.request(action, MAX_METADATA_BATCH_BYTES, payload=b"".join(group), sub_action=RecoverSubAction.METADATA_BATCH, timeout=60)
                        buffered_metadata += len(records)
                        try:
                            for entry in decode_metadata_batch(records, group, session):
                                received += 1
                                yield entry
                                del entry
                        finally:
                            buffered_metadata -= len(records)
                            del records
                    # The server may stop at an object that exceeds the remaining byte budget.
                    for object_id in group[received:]:
                        yield cast("MetaContent", await read(object_id, TYPE_METADATA))

            async def read_ahead(references: Iterable[tuple[ObjectId, int]]) -> AsyncGenerator[ArchiveContent]:
                """Queue requests in wire order and decode one response at a time."""
                remaining = iter(references)
                pending: deque[tuple[ObjectId, int, FrameHeader]] = deque()
                for object_id, object_type in islice(remaining, read_window):
                    frame = await connection.send_request(action, payload=object_id, sub_action=RecoverSubAction.OBJECT)
                    pending.append((object_id, object_type, frame))
                while pending:
                    object_id, object_type, frame = pending.popleft()
                    yield await read_snapshot_object(connection, action, object_id, object_type, session=session, request=frame)
                    following = next(remaining, None)
                    if following is not None:
                        object_id, object_type = following
                        frame = await connection.send_request(action, payload=object_id, sub_action=RecoverSubAction.OBJECT)
                        pending.append((object_id, object_type, frame))

            if entries is None:
                root = cast("SnapshotRootContent", await read(root_id, TYPE_SNAPSHOT))
                if path is None:
                    entries = [item async for item in _source_roots(root, read)]
                    entries.sort(key=lambda item: len(item[0].parts))
                else:
                    entries = [(path, await _find_entry(root, path, read))]

            existing = None if overwrite or path is not None else next((target for target, _ in entries if _destination_exists(target)), None)
            if existing is None:
                for index, (target, entry) in enumerate(entries, start=1):
                    with _destination_parent(target, create=True) as parent, TemporaryDirectory(dir=f"/proc/self/fd/{parent}", prefix=".8472backup-recover-") as directory:
                        staged = Path(directory) / "entry"
                        await _write_entry(entry, staged, read_metadata, read_ahead)
                        if index == len(entries):
                            await connection.finish(action)
                        _publish_entry(staged, parent, target.name or ".", overwrite=overwrite)
                if not entries:
                    await connection.finish(action)
                return

            # Release the server's repository lock while waiting for confirmation.
            await connection.finish(action)
        _confirm_overwrite(existing, all_roots=True)
        overwrite = True


def decode_metadata_batch(records: bytes, group: tuple[ObjectId, ...], session: ReadSession) -> Iterator[MetaContent]:
    """Verify each returned record against its position in the requested ID list."""
    offset = 0
    for index, object_id in enumerate(group, start=1):
        if offset == len(records):
            return
        obj = Object.from_header(records[offset : offset + HEADER_SIZE])
        start = offset + HEADER_SIZE
        offset = start + obj.length
        if offset > len(records) or (index == len(group) and offset != len(records)):
            raise ValueError("Invalid recovery metadata batch response")
        yield cast("MetaContent", session.decrypt_content(obj, records[start:offset], expected_id=object_id, expected_type=TYPE_METADATA))


async def read_snapshot_object(connection: ClientConnection, action: Action, object_id: ObjectId, object_type: int, *, session: ReadSession, request: FrameHeader | None = None) -> ArchiveContent:
    """Fetch and authenticate one object from the open snapshot."""
    if request is None:
        payload = await connection.request(action, HEADER_SIZE + MAX_OBJECT_BODY_SIZE, payload=object_id, sub_action=RecoverSubAction.OBJECT, timeout=60)
    else:
        payload = await connection.read_response(request, HEADER_SIZE + MAX_OBJECT_BODY_SIZE, timeout=60)
    return decode_snapshot_object(payload, object_id, object_type, session=session)


def decode_snapshot_object(payload: bytes, object_id: ObjectId | None, object_type: int, *, session: ReadSession) -> ArchiveContent:
    """Authenticate an encrypted record. A root reply may carry its own object ID."""
    obj = Object.from_header(payload[:HEADER_SIZE])
    return session.decrypt_content(obj, payload[HEADER_SIZE:], expected_id=obj.object_id if object_id is None else object_id, expected_type=object_type)


def archive_path(path: str) -> PurePosixPath:
    """Normalize an archive path and reject parent traversal."""
    archive_path = PurePosixPath("/" + path.lstrip("/"))
    if not path or ".." in archive_path.parts or "\0" in path:
        raise ValueError("Invalid archive file or directory path")
    return archive_path


async def _source_roots(root: SnapshotRootContent, read: Callable[[ObjectId, int], Awaitable[ArchiveContent]]) -> AsyncIterator[tuple[PurePosixPath, MetaContent]]:
    """Read the roots recorded after the snapshot's include and exclude rules were applied."""
    for metadata_id in root.metadata_ids:
        entry = cast("MetaContent", await read(metadata_id, TYPE_METADATA))
        yield archive_path(metadata_path(entry, "path_b64")), entry


async def _find_entry(root: SnapshotRootContent, path: PurePosixPath, read: Callable[[ObjectId, int], Awaitable[ArchiveContent]]) -> MetaContent:
    """Find the most specific source root and follow its directory references."""
    match: tuple[PurePosixPath, MetaContent] | None = None
    async for source, entry in _source_roots(root, read):
        if path.is_relative_to(source) and (match is None or len(source.parts) > len(match[0].parts)):
            match = source, entry
    if match is None:
        raise FileNotFoundError(f"Path is absent from the snapshot: {path}")
    source, entry = match
    for name in path.relative_to(source).parts:
        child_id = entry.children.get(os.fsencode(name))
        if child_id is None:
            raise FileNotFoundError(f"Path is absent from the snapshot: {path}")
        entry = cast("MetaContent", await read(child_id, TYPE_METADATA))
    return entry


def metadata_path(entry: MetaContent, field: str) -> str:
    """Decode a stored filesystem path with its original bytes."""
    encoded = entry.metadata.get(field)
    if not isinstance(encoded, str):
        raise ValueError(f"Missing archived {field}")
    return os.fsdecode(b64decode(encoded, validate=True))


def _destination_exists(path: PurePosixPath) -> bool:
    """Check for an existing destination without following symlinks."""
    with suppress(FileNotFoundError), _destination_parent(path, create=False) as parent:
        os.stat(path.name or ".", dir_fd=parent, follow_symlinks=False)
        return True
    return False


def _confirm_overwrite(path: PurePosixPath, *, all_roots: bool = False) -> None:
    """Ask once before overwriting existing entries."""
    target = f"in all snapshot roots (including {path.relative_to('/')!s})" if all_roots else f"at {path.relative_to('/')!s}"
    try:
        confirmed = input(f"Overwrite entries {target}? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        confirmed = False
    if not confirmed:
        raise ValueError("Recovery cancelled")


@contextmanager
def _destination_parent(path: PurePosixPath, *, create: bool) -> Iterator[int]:
    """Open or create parent directories relative to cwd without following symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(".", flags)
    try:
        for component in path.parent.parts[1:]:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(component, mode=0o700, dir_fd=fd)
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def _publish_entry(staged: Path, parent: int, name: str, *, overwrite: bool) -> None:
    """Install verified files and merge existing directories without following links."""
    mode = staged.lstat().st_mode
    if not S_ISDIR(mode):
        if overwrite:
            os.replace(staged, name, dst_dir_fd=parent)
        else:
            os.link(staged, name, dst_dir_fd=parent, follow_symlinks=False)
        return

    try:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    except FileExistsError:
        if not overwrite:
            raise
        directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            staged.chmod(S_IMODE(mode) | 0o700)
            for entry in staged.iterdir():
                _publish_entry(entry, directory, entry.name, overwrite=True)
        finally:
            os.close(directory)
    else:
        try:
            os.rename(staged, name, dst_dir_fd=parent)
        except OSError:
            os.rmdir(name, dir_fd=parent)
            raise


async def _write_entry(
    entry: MetaContent,
    path: Path,
    read_metadata: Callable[[Iterable[ObjectId]], AsyncGenerator[MetaContent]],
    read_ahead: Callable[[Iterable[tuple[ObjectId, int]]], AsyncGenerator[ArchiveContent]],
) -> None:
    """Stage one entry and stream its children or data chunks."""
    entry_type = entry.metadata["type"]
    mode = entry.metadata.get("mode")
    mtime_ns = entry.metadata.get("mtime_ns")
    if not isinstance(mode, str) or type(mtime_ns) is not int:
        raise ValueError("Invalid archived file permissions or modification time")
    permissions = int(mode, 8) & 0o777
    if entry_type == "directory":
        path.mkdir(mode=0o700)
        async with aclosing(read_metadata(entry.children.values())) as children:
            for name in entry.children:
                await _write_entry(await anext(children), path / os.fsdecode(name), read_metadata, read_ahead)
    elif entry_type == "symlink":
        path.symlink_to(metadata_path(entry, "target_b64"))
    else:
        size = entry.metadata.get("size")
        if type(size) is not int or size < 0:
            raise ValueError("Invalid archived file size")
        references = ((object_id, TYPE_DATA) for object_id in entry.chunk_ids)
        written = 0
        async with aclosing(read_ahead(references)) as objects:
            with path.open("xb") as output:
                for _ in entry.chunk_ids:
                    chunk = cast("DataContent", await anext(objects))
                    written += len(chunk.data)
                    if written > size:
                        raise ValueError("Recovered chunks exceed the archived file size")
                    output.write(chunk.data)
                    del chunk
            if written != size:
                raise ValueError("Recovered chunks do not match the archived file size")
    if entry_type != "symlink":
        path.chmod(permissions)
    os.utime(path, ns=(path.lstat().st_atime_ns, mtime_ns), follow_symlinks=False)
