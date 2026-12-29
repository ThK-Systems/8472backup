"""Restore selected snapshot entries over SSH."""

from __future__ import annotations

import os
from base64 import b64decode
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Generator, Iterable, Iterator
from contextlib import aclosing, contextmanager, suppress
from dataclasses import dataclass, field
from errno import ENODATA, EOPNOTSUPP
from itertools import batched, chain, islice, tee
from json import dumps
from pathlib import Path, PurePosixPath
from posixpath import commonpath
from stat import S_IMODE, S_ISDIR, S_ISGID, S_ISUID
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, BinaryIO, cast
from uuid import UUID

from p8472backup.archive.compression import padme_size
from p8472backup.archive.datacontent import DATA_CONTENT_HEADER_SIZE, DataContent
from p8472backup.archive.metacontent import ENTRY_MODES, MetaContent
from p8472backup.archive.objects import ENCRYPTED_BODY_OVERHEAD, HEADER_SIZE, MAX_OBJECT_BODY_SIZE, OBJECT_ID_SIZE, TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT, Object, ObjectId
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.config import client_rss_headroom, find_client_config, read_client_config
from p8472backup.client.connection import ClientConnection
from p8472backup.client.file_metadata import ARCHIVED_FLAGS, RESTRICTIVE_FLAGS, archive_integer, archive_permissions, decode_holes, decode_xattrs, device_number, set_flags
from p8472backup.client.state import locked_client_state
from p8472backup.common.log import Log
from p8472backup.protocol.header import MAX_DATA_BATCH_BYTES, MAX_DATA_BATCH_IDS, MAX_METADATA_BATCH_BYTES, MAX_METADATA_BATCH_IDS, MAX_RECOVERY_BATCH_IDS, MAX_SET_REQUEST_BYTES, UUID_BYTES, Action, RecoverSubAction


if TYPE_CHECKING:
    from p8472backup.client.encryption import ArchiveContent, ReadSession
    from p8472backup.protocol.header import FrameHeader


_READ_AHEAD = 4
_READ_AHEAD_HEADROOM = 1024**2
_METADATA_LOOKAHEAD = 512
_SMALL_FILE_BYTES = MAX_DATA_BATCH_BYTES // MAX_DATA_BATCH_IDS

type _LinkKey = tuple[str, str, tuple[ObjectId, ...]]


@dataclass
class _RestoredMetadata:
    """Track incomplete metadata, restored hardlinks and flags that prevent renames."""

    failed: bool = False
    links: dict[_LinkKey, tuple[PurePosixPath, os.stat_result]] = field(default_factory=dict[_LinkKey, tuple[PurePosixPath, os.stat_result]])
    staged_links: dict[_LinkKey, Path] = field(default_factory=dict[_LinkKey, Path])
    flags: list[tuple[PurePosixPath, os.stat_result, int]] = field(default_factory=list[tuple[PurePosixPath, os.stat_result, int]])
    merged_dirs: set[PurePosixPath] = field(default_factory=set[PurePosixPath])

    def report(self, path: PurePosixPath, attribute: str, error: OSError | OverflowError) -> None:
        """Report a filesystem metadata error and continue the restore."""
        reason = error.strerror if isinstance(error, OSError) else None
        Log.warning("Could not restore %s for %r: %s", attribute, str(path.relative_to("/")), reason or str(error))
        self.failed = True


async def recover(path: str, *, server: str | None, name: str | None, snapshot_id: UUID | None, force: bool = False, strip_components: int = 0) -> bool:
    """Recreate one path under the current directory and report its completeness."""
    target = archive_path(path)
    source = target if path.startswith("/") else target.relative_to("/")
    if strip_components < 0:
        raise ValueError("--strip-components must be non-negative")
    if strip_components:
        components = target.parts[1 + strip_components :]
        if not components:
            raise ValueError("--strip-components would remove the entire destination path")
        target = PurePosixPath("/", *components)
    if not force and _destination_exists(target):
        _confirm_overwrite(target)
        force = True
    return await _read_snapshot(Action.RECOVER, server=server, name=name, snapshot_id=snapshot_id, force=force, path=source, destination=target)


async def restore(*, server: str | None, name: str | None, snapshot_id: UUID | None, force: bool = False) -> bool:
    """Recreate the archived source roots and report their completeness."""
    return await _read_snapshot(Action.RESTORE, server=server, name=name, snapshot_id=snapshot_id, force=force, path=None)


async def list_snapshot_paths(*, server: str | None, name: str | None, snapshot_id: UUID) -> None:
    """Print the archived paths from one snapshot over the recovery connection."""
    await _read_snapshot(Action.RECOVER, server=server, name=name, snapshot_id=snapshot_id, force=False, path=None, list_paths=True)


async def _read_snapshot(action: Action, *, server: str | None, name: str | None, snapshot_id: UUID | None, force: bool, path: PurePosixPath | None, destination: PurePosixPath | None = None, list_paths: bool = False) -> bool:
    """Select and unlock a snapshot, then list or install its entries."""
    from p8472backup.client.encryption import ReadSession

    overwrite = force

    client_config_path = find_client_config()
    with locked_client_state(server) as (_, state, _):
        command = ClientConnection.ssh_command_for_state(state, client_config_path=client_config_path)
    async with ClientConnection.open(command) as connection:
        selected = await select_snapshot(connection, action, name=name, snapshot_id=snapshot_id)
        set_id = UUID(bytes=selected[:UUID_BYTES])
        encryption_key = await BackupOperations.unlock_key(state, set_id, connection=connection)
        session = ReadSession(encryption_key, client_id=state.client_id, key_id=state.key_id_for_set(set_id))
        client_config = read_client_config(client_config_path)
        headroom = client_rss_headroom(client_config)
        read_window = _READ_AHEAD if headroom >= _READ_AHEAD_HEADROOM else 1
        metadata_window = MAX_METADATA_BATCH_IDS if read_window > 1 else 1
        buffered_metadata = 0

        entries: list[tuple[PurePosixPath, MetaContent]] | None = None
        expected_root_id: ObjectId | None = None
        while True:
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
                if list_paths:
                    async for source, _, entry in _source_roots(root, read):
                        await _print_snapshot_tree(source, entry, read_metadata)
                    await connection.finish(action)
                    return True
                if path is None:
                    entries = [(source, entry) async for source, _, entry in _source_roots(root, read)]
                    entries.sort(key=lambda item: len(item[0].parts))
                    await _check_restore_roots(entries, read)
                else:
                    entries = [(destination or path, await _find_entry(root, path, read))]

            existing = None if overwrite or path is not None else next((target for target, _ in entries if _destination_exists(target)), None)
            if existing is None:
                metadata = _RestoredMetadata()
                for index, (target, entry) in enumerate(entries, start=1):
                    with _destination_parent(target, create=True) as parent, TemporaryDirectory(dir=f"/proc/self/fd/{parent}", prefix=".8472backup-recover-") as directory:
                        try:
                            os.removexattr(directory, "system.posix_acl_default")
                        except OSError as error:
                            if error.errno not in (ENODATA, EOPNOTSUPP):
                                metadata.report(target, "inherited ACL", error)
                        staged = Path(directory) / "entry"
                        async with aclosing(_read_tree(entry, connection, action, session, client_config)) as children:
                            created = await _write_entry(entry, staged, target, metadata, children, read_ahead)
                        if index == len(entries):
                            await connection.finish(action)
                        if created:
                            _publish_entry(staged, parent, target, metadata.merged_dirs, overwrite=overwrite)
                        metadata.staged_links.clear()
                if not entries:
                    await connection.finish(action)
                _apply_restrictive_flags(metadata)
                return not metadata.failed

            # Wait for the server to release the repository before prompting.
            await connection.request(action, 0, sub_action=RecoverSubAction.PAUSE)
            _confirm_overwrite(existing, all_roots=True)
            overwrite = True


async def select_snapshot(connection: ClientConnection | list[str], action: Action, *, name: str | None, snapshot_id: UUID | None) -> bytes:
    """Resolve a published snapshot to its set and snapshot UUIDs."""
    selection: dict[str, str] = {}
    if name is not None:
        selection["name"] = name
    if snapshot_id is not None:
        selection["snapshot"] = str(snapshot_id)
    request = dumps(selection).encode("utf-8")
    if len(request) > MAX_SET_REQUEST_BYTES:
        raise ValueError("Recovery selection exceeds the maximum size")
    if isinstance(connection, list):
        selected = await ClientConnection.exchange(action, 2 * UUID_BYTES, payload=request, sub_action=RecoverSubAction.SELECT, command=connection)
    else:
        selected = await connection.request(action, 2 * UUID_BYTES, payload=request, sub_action=RecoverSubAction.SELECT)
    if len(selected) != 2 * UUID_BYTES or (snapshot_id is not None and selected[UUID_BYTES:] != snapshot_id.bytes):
        raise ValueError("Invalid recovery selection response")
    return selected


def decode_metadata_batch(records: bytes, group: tuple[ObjectId, ...], session: ReadSession) -> Iterator[MetaContent]:
    """Yield the authenticated metadata in an ordered batch reply."""
    for content in decode_object_batch(records, group, session, object_type=TYPE_METADATA):
        yield cast("MetaContent", content)


def small_file_chunk(entry: MetaContent) -> tuple[ObjectId, int] | None:
    """Return the chunk and byte count of a file eligible for small-file batching."""
    size = entry.metadata.get("size")
    if type(size) is int and 0 < size <= _SMALL_FILE_BYTES and len(entry.chunk_ids) == 1:
        return entry.chunk_ids[0], size
    return None


async def _read_data_batches(groups: list[list[ObjectId]], connection: ClientConnection, action: Action, session: ReadSession, window: int) -> AsyncGenerator[DataContent]:
    """Keep ordered data requests in flight, normally retaining just one reply."""
    remaining = iter(groups)
    pending: deque[FrameHeader] = deque()
    buffered: deque[bytes] = deque()
    for ids in groups:
        for group in islice(remaining, window - len(pending) - len(buffered)):
            pending.append(await connection.send_request(action, payload=b"".join(group), sub_action=RecoverSubAction.DATA_BATCH))
        records = buffered.popleft() if buffered else await connection.read_response(pending.popleft(), MAX_DATA_BATCH_BYTES, timeout=60)
        received = 0
        for content in decode_object_batch(records, tuple(ids), session, object_type=TYPE_DATA):
            received += 1
            yield cast("DataContent", content)
            del content
        del records
        if received < len(ids):
            # Drain the earlier replies before reading the missing suffix on the same stream.
            while pending:
                buffered.append(await connection.read_response(pending.popleft(), MAX_DATA_BATCH_BYTES, timeout=60))
            for object_id in ids[received:]:
                yield cast("DataContent", await read_snapshot_object(connection, action, object_id, TYPE_DATA, session=session))


async def _read_tree(root: MetaContent, connection: ClientConnection, action: Action, session: ReadSession, client_config: dict[str, dict[str, object]]) -> AsyncGenerator[tuple[ObjectId, MetaContent, DataContent | None]]:
    """Visit descendants in write order, looking ahead across directory boundaries."""
    stack = [iter(root.children.values())]
    cached: dict[ObjectId, MetaContent] = {}

    def visible(ids: Iterable[ObjectId]) -> Iterator[ObjectId]:
        for object_id in ids:
            yield object_id
            known = cached.get(object_id)
            if known is not None and known.children:
                yield from visible(known.children.values())

    def upcoming() -> Iterator[ObjectId]:
        # Peek only as far as the next request, even for very wide directories.
        for depth in reversed(range(len(stack))):
            stack[depth], siblings = tee(stack[depth])
            yield from visible(siblings)

    headroom = client_rss_headroom(client_config)
    while stack:
        limit = _METADATA_LOOKAHEAD if headroom >= _READ_AHEAD_HEADROOM else 1
        data_window = max(0, min(_READ_AHEAD, (headroom - _READ_AHEAD_HEADROOM) // MAX_DATA_BATCH_BYTES))
        entries: list[tuple[ObjectId, MetaContent, bool]] = []
        groups: list[list[ObjectId]] = []
        group_bytes = 0
        metadata_budget = _READ_AHEAD_HEADROOM
        while stack and len(entries) + len(cached) < limit and metadata_budget >= MAX_METADATA_BATCH_BYTES:
            object_id = next(stack[-1], None)
            if object_id is None:
                stack.pop()
                continue
            available = min(MAX_RECOVERY_BATCH_IDS, limit - len(cached) - len(entries))
            if object_id not in cached and available > 1:
                missing = (oid for oid in islice(upcoming(), limit) if oid not in cached)
                ids = tuple(dict.fromkeys(islice(chain((object_id,), missing), available)))
                if len(ids) > 1:
                    records = await connection.request(action, MAX_METADATA_BATCH_BYTES, payload=b"".join(ids), sub_action=RecoverSubAction.METADATA_BATCH, timeout=60)
                    metadata_budget -= len(records)
                    cached.update(zip(ids, decode_metadata_batch(records, ids, session), strict=False))
                    del records
            child = cached.pop(object_id, None)
            if child is None:
                # An individual metadata object can exceed the entire batch budget.
                child = cast("MetaContent", await read_snapshot_object(connection, action, object_id, TYPE_METADATA, session=session))
                metadata_budget = 0
            if child.children:
                stack.append(iter(child.children.values()))

            if not child.chunk_ids:
                entries.append((object_id, child, False))
                continue
            size = archive_integer(child.metadata, "size")
            if not 0 < size < 2**63:
                raise ValueError("Invalid archived file size")
            cost = HEADER_SIZE + padme_size(ENCRYPTED_BODY_OVERHEAD + DATA_CONTENT_HEADER_SIZE + size)
            if not data_window or len(child.chunk_ids) != 1 or cost > MAX_DATA_BATCH_BYTES or "hardlink" in child.metadata:
                # Drain the earlier files before a streamed read or a hardlink fallback.
                entries.append((object_id, child, False))
                break
            if not groups or len(groups[-1]) == MAX_RECOVERY_BATCH_IDS or group_bytes + cost > MAX_DATA_BATCH_BYTES:
                groups.append([])
                group_bytes = 0
            groups[-1].append(child.chunk_ids[0])
            group_bytes += cost
            entries.append((object_id, child, True))

        async with aclosing(_read_data_batches(groups, connection, action, session, data_window)) as chunks:
            for object_id, child, grouped in entries:
                yield object_id, child, await anext(chunks) if grouped else None
        if limit > 1 and stack:
            headroom = client_rss_headroom(client_config)
            if headroom < _READ_AHEAD_HEADROOM:
                cached.clear()


def decode_object_batch(records: bytes, group: tuple[ObjectId, ...], session: ReadSession, *, object_type: int) -> Iterator[ArchiveContent]:
    """Verify each returned record against its position in the requested ID list."""
    offset = 0
    for index, object_id in enumerate(group, start=1):
        if offset == len(records):
            return
        obj = Object.from_header(records[offset : offset + HEADER_SIZE])
        start = offset + HEADER_SIZE
        offset = start + obj.length
        if offset > len(records) or (index == len(group) and offset != len(records)):
            kind = "recovery metadata" if object_type == TYPE_METADATA else "data"
            raise ValueError(f"Invalid {kind} batch response")
        yield session.decrypt_content(obj, records[start:offset], expected_id=object_id, expected_type=object_type)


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


async def _source_roots(root: SnapshotRootContent, read: Callable[[ObjectId, int], Awaitable[ArchiveContent]]) -> AsyncIterator[tuple[PurePosixPath, ObjectId, MetaContent]]:
    """Read the roots recorded after the snapshot's include and exclude rules were applied."""
    for metadata_id in root.metadata_ids:
        entry = cast("MetaContent", await read(metadata_id, TYPE_METADATA))
        yield archive_path(metadata_path(entry, "path_b64") or "/"), metadata_id, entry


async def _check_restore_roots(entries: list[tuple[PurePosixPath, MetaContent]], read: Callable[[ObjectId, int], Awaitable[ArchiveContent]]) -> None:
    """Reject a root whose destination would traverse an archived symlink."""
    roots = dict(entries)
    for path in roots:
        for source in path.parents:
            entry = roots.get(source)
            if entry is None:
                continue
            parent = source
            for name in path.parent.relative_to(source).parts:
                child_id = entry.children.get(os.fsencode(name))
                if child_id is None:
                    break
                parent /= name
                entry = cast("MetaContent", await read(child_id, TYPE_METADATA))
            if entry.metadata["type"] == "symlink":
                raise ValueError(f"Archive path {str(path)!r} is below archived symbolic link {str(parent)!r}")


async def _print_snapshot_tree(path: PurePosixPath, entry: MetaContent, read_metadata: Callable[[Iterable[ObjectId]], AsyncGenerator[MetaContent]]) -> None:
    """Print one archived path per line and follow its directory entries."""
    display = str(path)
    print(display if display.isprintable() else repr(display))
    if entry.children:
        async with aclosing(read_metadata(entry.children.values())) as children:
            for name in entry.children:
                await _print_snapshot_tree(path / os.fsdecode(name), await anext(children), read_metadata)


async def _find_entry(root: SnapshotRootContent, path: PurePosixPath, read: Callable[[ObjectId, int], Awaitable[ArchiveContent]]) -> MetaContent:
    """Resolve archive paths and paths relative to the default mount view."""
    full_path = PurePosixPath("/", path)
    relative = not path.is_absolute()
    single_source = len(root.metadata_ids) == 1
    sources: dict[PurePosixPath, tuple[ObjectId, MetaContent | None]] = {}
    match: tuple[PurePosixPath, MetaContent] | None = None
    async for source, metadata_id, entry in _source_roots(root, read):
        if relative:
            sources.setdefault(source, (metadata_id, entry if single_source else None))
        if full_path.is_relative_to(source) and (match is None or len(source.parts) > len(match[0].parts)):
            match = source, entry

    full_entry = None
    if match is not None:
        source, entry = match
        full_entry = await _entry_below(entry, full_path.relative_to(source), read)

    if sources:
        mounted_path = PurePosixPath(commonpath(source.parent for source in sources)) / path
        mounted_source = next((ancestor for ancestor in chain((mounted_path,), mounted_path.parents) if ancestor in sources), None)
        if mounted_source is None and full_entry is None and single_source and path.parts:
            mounted_source = next(iter(sources))
            mounted_path = mounted_source / path
        if mounted_source is not None and mounted_path != full_path:
            metadata_id, cached = sources[mounted_source]
            entry = cached if cached is not None else cast("MetaContent", await read(metadata_id, TYPE_METADATA))
            mounted_entry = await _entry_below(entry, mounted_path.relative_to(mounted_source), read)
            if mounted_entry is not None:
                if full_entry is not None:
                    raise ValueError(f"Ambiguous path in the snapshot: {str(path)!r}. Use a full archive path beginning with '/'.")
                return mounted_entry

    if full_entry is not None:
        return full_entry
    raise FileNotFoundError(f"Path is absent from the snapshot: {path}")


async def _entry_below(entry: MetaContent, path: PurePosixPath, read: Callable[[ObjectId, int], Awaitable[ArchiveContent]]) -> MetaContent | None:
    """Follow a relative path from an authenticated source entry."""
    for name in path.parts:
        child_id = entry.children.get(os.fsencode(name))
        if child_id is None:
            return None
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
def _destination_parent(path: PurePosixPath, *, create: bool) -> Generator[int]:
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


def _publish_entry(staged: Path, parent: int, target: PurePosixPath, merged_dirs: set[PurePosixPath], *, overwrite: bool) -> None:
    """Install verified files and merge existing directories without following links."""
    name = target.name or "."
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
        merged_dirs.add(target)
        directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            staged.chmod(S_IMODE(mode) | 0o700)
            for entry in staged.iterdir():
                _publish_entry(entry, directory, target / entry.name, merged_dirs, overwrite=True)
        finally:
            os.close(directory)
    else:
        try:
            os.rename(staged, name, dst_dir_fd=parent)
        except OSError as error:
            os.rmdir(name, dir_fd=parent)
            raise OSError(error.errno, error.strerror, str(target.relative_to("/"))) from error


def _link_existing(path: Path, key: _LinkKey, metadata: _RestoredMetadata) -> None:
    """Link to the same restored inode, including when it was in another source root."""
    target, expected = metadata.links[key]
    if (staged := metadata.staged_links.get(key)) is not None:
        os.link(staged, path, follow_symlinks=False)
    else:
        with _destination_parent(target, create=False) as parent:
            if not os.path.samestat(expected, os.stat(target.name, dir_fd=parent, follow_symlinks=False)):
                raise OSError("Previously restored link target changed")
            os.link(target.name, path, src_dir_fd=parent, follow_symlinks=False)
    if not os.path.samestat(expected, path.lstat()):
        path.unlink()
        raise OSError("Previously restored link target changed")


def _apply_attributes(entry: MetaContent, path: Path, target: PurePosixPath, metadata: _RestoredMetadata, flags: int) -> None:
    """Apply the archived owner, permissions, extended attributes and times."""
    archived = entry.metadata
    info = path.lstat()
    uid = archive_integer(archived, "uid", default=info.st_uid)
    gid = archive_integer(archived, "gid", default=info.st_gid)
    if not (0 <= uid < 0xFFFFFFFF and 0 <= gid < 0xFFFFFFFF):
        raise ValueError("Invalid archived owner")
    mode = archive_permissions(archived)
    mtime = archive_integer(archived, "mtime_ns")
    atime = archive_integer(archived, "atime_ns", default=info.st_atime_ns)
    attributes = decode_xattrs(archived)
    owner_ok = True
    if (uid, gid) != (info.st_uid, info.st_gid):
        try:
            os.chown(path, uid, gid, follow_symlinks=False)
        except OSError as error:
            metadata.report(target, f"UID/GID {uid}/{gid}", error)
            owner_ok = False
    if archived["type"] != "symlink":
        if not owner_ok and mode & (S_ISUID | S_ISGID):
            metadata.report(target, "set-ID mode bits", OSError("Archived owner could not be set"))
            mode &= ~(S_ISUID | S_ISGID)
        try:
            path.chmod(mode)
            if mode & 0o7000 and S_IMODE(path.lstat().st_mode) != mode:
                raise OSError("Filesystem did not retain the requested mode")
        except OSError as error:
            metadata.report(target, "mode", error)
    for name, value in attributes.items():
        try:
            if name == b"security.capability" and not owner_ok:
                raise OSError("Archived owner could not be set")
            os.setxattr(path, name, value, follow_symlinks=False)
        except OSError as error:
            metadata.report(target, repr(os.fsdecode(name)), error)
    try:
        os.utime(path, ns=(atime, mtime), follow_symlinks=False)
    except (OSError, OverflowError) as error:
        metadata.report(target, "atime/mtime", error)
    if flags & RESTRICTIVE_FLAGS:
        metadata.flags.append((target, info, flags))


def _apply_restrictive_flags(metadata: _RestoredMetadata) -> None:
    """Set immutable and append-only after publishing all entries and hardlinks."""
    for target, expected, flags in metadata.flags:
        if target in metadata.merged_dirs:
            continue
        try:
            with _destination_parent(target, create=False) as parent:
                inode = os.open(target.name or ".", os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    if not os.path.samestat(expected, os.fstat(inode)):
                        raise OSError("Restored file changed before its flags could be set")
                    fd = os.open(f"/proc/self/fd/{inode}", os.O_RDONLY | os.O_NONBLOCK)
                    try:
                        set_flags(fd, flags, RESTRICTIVE_FLAGS)
                    finally:
                        os.close(fd)
                finally:
                    os.close(inode)
        except OSError as error:
            metadata.report(target, "immutable/append-only flags", error)


def _write_sparse_chunk(output: BinaryIO, data: bytes, offset: int, holes: deque[tuple[int, int]]) -> None:
    """Write logical data while skipping ranges recorded as holes."""
    end = offset + len(data)
    cursor = offset
    with memoryview(data) as chunk:
        while holes and holes[0][0] < end:
            start, stop = holes[0]
            start = max(start, cursor)
            hole_end = min(stop, end)
            if data.count(0, start - offset, hole_end - offset) != hole_end - start:
                raise ValueError("Nonzero archived file data in a sparse hole")
            output.write(chunk[cursor - offset : start - offset])
            output.seek(hole_end)
            cursor = hole_end
            if stop > end:
                break
            holes.popleft()
        output.write(chunk[cursor - offset :])


async def _write_entry(
    entry: MetaContent,
    path: Path,
    target: PurePosixPath,
    metadata: _RestoredMetadata,
    children: AsyncIterator[tuple[ObjectId, MetaContent, DataContent | None]],
    read_ahead: Callable[[Iterable[tuple[ObjectId, int]]], AsyncGenerator[ArchiveContent]],
    *,
    prefetched: DataContent | None = None,
) -> bool:
    """Stage one entry and stream its children or data chunks."""
    entry_type = str(entry.metadata["type"])
    flags = archive_integer(entry.metadata, "flags", default=0)
    if flags & ~ARCHIVED_FLAGS or (flags and entry_type not in ("directory", "file")):
        raise ValueError("Invalid archived filesystem flags")
    link_key = None
    if (link := entry.metadata.get("hardlink")) is not None:
        if not isinstance(link, str) or not link or entry_type == "directory":
            raise ValueError("Invalid archived hardlink")
        link_key = (link, entry_type, entry.chunk_ids)
        if link_key in metadata.links:
            try:
                _link_existing(path, link_key, metadata)
            except OSError as error:
                metadata.report(target, "hardlink", error)
            else:
                return True
    if entry_type == "directory":
        path.mkdir(mode=0o700)
        if "flags" in entry.metadata:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    set_flags(fd, flags, ARCHIVED_FLAGS & ~RESTRICTIVE_FLAGS)
                finally:
                    os.close(fd)
            except OSError as error:
                metadata.report(target, "filesystem flags", error)
        for name, expected in entry.children.items():
            object_id, child, data = await anext(children)
            if object_id != expected:
                raise ValueError("Unexpected recovery metadata order")
            child_path = path / os.fsdecode(name)
            await _write_entry(child, child_path, target / child_path.name, metadata, children, read_ahead, prefetched=data)
            del data
    elif entry_type == "symlink":
        path.symlink_to(metadata_path(entry, "target_b64"))
    elif entry_type == "file":
        size = archive_integer(entry.metadata, "size")
        if not 0 <= size < 2**63 or bool(entry.chunk_ids) != (size > 0):
            raise ValueError("Invalid archived file size")
        holes = deque(decode_holes(entry.metadata, size))
        sparse = bool(holes)
        references = ((object_id, TYPE_DATA) for object_id in entry.chunk_ids)
        written = 0
        async with aclosing(read_ahead(references)) as objects:
            with path.open("xb") as output:
                if "flags" in entry.metadata:
                    try:
                        set_flags(output.fileno(), flags, ARCHIVED_FLAGS & ~RESTRICTIVE_FLAGS)
                    except OSError as error:
                        metadata.report(target, "filesystem flags", error)
                for _ in entry.chunk_ids:
                    chunk = prefetched if prefetched is not None else cast("DataContent", await anext(objects))
                    end = written + len(chunk.data)
                    if end > size:
                        raise ValueError("Recovered chunks exceed the archived file size")
                    if holes and holes[0][0] < end:
                        _write_sparse_chunk(output, chunk.data, written, holes)
                    else:
                        output.write(chunk.data)
                    written = end
                    del chunk
                if sparse:
                    output.truncate(size)
            if written != size:
                raise ValueError("Recovered chunks do not match the archived file size")
    else:
        try:
            if entry_type == "fifo":
                os.mkfifo(path, 0o600)
            else:
                os.mknod(path, ENTRY_MODES[entry_type] | 0o600, device_number(entry.metadata))
        except OSError as error:
            metadata.report(target, entry_type, error)
            return False
    _apply_attributes(entry, path, target, metadata, flags)
    if link_key is not None:
        metadata.links[link_key] = target, path.lstat()
        metadata.staged_links[link_key] = path
    return True
