"""Inspect authenticated snapshot metadata."""

import os
from collections.abc import AsyncGenerator, Iterable
from contextlib import aclosing
from itertools import batched
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, cast
from uuid import UUID

from p8472backup.archive.metacontent import MetaContent
from p8472backup.archive.objects import HEADER_SIZE, MAX_OBJECT_BODY_SIZE, OBJECT_ID_SIZE, TYPE_METADATA, TYPE_SNAPSHOT, ObjectId
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.connection import ClientConnection
from p8472backup.client.file_metadata import archive_integer
from p8472backup.client.restore_operations import archive_path, decode_metadata_batch, decode_snapshot_object, metadata_path, read_snapshot_object, select_snapshot
from p8472backup.client.state import locked_client_state
from p8472backup.common.terminal import format_byte_size
from p8472backup.protocol.header import MAX_METADATA_BATCH_BYTES, MAX_METADATA_BATCH_IDS, SNAPSHOT_INFO_REPLY_BYTES, UUID_BYTES, Action, MountSubAction, RecoverSubAction


if TYPE_CHECKING:
    from p8472backup.client.encryption import ReadSession


_RECORD_LIMIT = HEADER_SIZE + MAX_OBJECT_BODY_SIZE
_CONTENT_FIELDS = {"type", "size", "target_b64", "major", "minor"}


async def snapshot_info(snapshot_id: UUID, *, server: str | None) -> None:
    """Print the logical size and exclusively referenced stored bytes."""
    from p8472backup.client.encryption import ReadSession

    with locked_client_state(server) as (_, state, _):
        command = ClientConnection.ssh_command_for_state(state)
    scope = await select_snapshot(command, Action.RECOVER, name=None, snapshot_id=snapshot_id)
    stored = await ClientConnection.exchange(Action.SNAPSHOT_INFO, SNAPSHOT_INFO_REPLY_BYTES, payload=scope, command=command, timeout=None)
    if len(stored) != SNAPSHOT_INFO_REPLY_BYTES:
        raise ValueError("Invalid snapshot storage size response")

    set_id = UUID(bytes=scope[:UUID_BYTES])
    key = await BackupOperations.unlock_key(state, set_id, command=command)
    session = ReadSession(key, client_id=state.client_id, key_id=state.key_id_for_set(set_id))
    logical = 0
    async with ClientConnection.open(command) as connection:
        root_id = await connection.request(Action.RECOVER, OBJECT_ID_SIZE, payload=scope, sub_action=RecoverSubAction.START, timeout=60)
        if len(root_id) != OBJECT_ID_SIZE:
            raise ValueError("Invalid recovery root ID")
        root = cast("SnapshotRootContent", await read_snapshot_object(connection, Action.RECOVER, root_id, TYPE_SNAPSHOT, session=session))
        async with aclosing(_snapshot_entries(connection, None, root, session)) as entries:
            async for _, entry in entries:
                if entry.metadata["type"] == "file":
                    size = archive_integer(entry.metadata, "size")
                    if not 0 <= size < 2**63 or bool(entry.chunk_ids) != (size > 0):
                        raise ValueError("Invalid archived file size")
                    logical += size
        await connection.finish(Action.RECOVER)

    sizes = (("Logical size", logical), ("Exclusive stored size", int.from_bytes(stored, "big")))
    rows = [(label, format_byte_size(count, include_exact=False), str(count)) for label, count in sizes]
    label_width = max(len(label) for label, _, _ in rows)
    size_width = max(len("SIZE"), *(len(readable) for _, readable, _ in rows))
    bytes_width = max(len("BYTES"), *(len(count) for _, _, count in rows))
    print(f"Snapshot UUID: {snapshot_id}\n")
    print(f"{'':<{label_width}}  {'SIZE':>{size_width}}  {'BYTES':>{bytes_width}}")
    for label, readable, count in rows:
        print(f"{label:<{label_width}}  {readable:>{size_width}}  {count:>{bytes_width}}")


async def snapshot_diff(old: UUID, new: UUID, *, server: str | None) -> None:
    """Print path changes between two published snapshots of the same set."""
    from p8472backup.client.encryption import ReadSession

    with locked_client_state(server) as (_, state, _):
        command = ClientConnection.ssh_command_for_state(state)
    old_scope = await select_snapshot(command, Action.RECOVER, name=None, snapshot_id=old)
    new_scope = await select_snapshot(command, Action.RECOVER, name=None, snapshot_id=new)
    if old_scope[:UUID_BYTES] != new_scope[:UUID_BYTES]:
        raise ValueError("Snapshots must belong to the same backup set")

    set_id = UUID(bytes=old_scope[:UUID_BYTES])
    key = await BackupOperations.unlock_key(state, set_id, command=command)
    key_id = state.key_id_for_set(set_id)
    old_session = ReadSession(key, client_id=state.client_id, key_id=key_id)
    new_session = ReadSession(key, client_id=state.client_id, key_id=key_id)
    async with ClientConnection.open(command) as before, ClientConnection.open(command) as after:
        old_root = await _read_root(before, old_scope, old_session)
        new_root = await _read_root(after, new_scope, new_session)
        if old_root.description["hash"] != new_root.description["hash"]:
            raise ValueError("Snapshots use different object ID hashes")
        # Mount releases the repository lock before each reply. A connection per
        # snapshot keeps its server-side catalogue cached between reads.
        async with (
            aclosing(_snapshot_entries(before, old_scope, old_root, old_session)) as old_entries,
            aclosing(_snapshot_entries(after, new_scope, new_root, new_session)) as new_entries,
        ):
            await _compare_entries(old_entries, new_entries)
        await before.finish(Action.MOUNT)
        await after.finish(Action.MOUNT)


async def _read_root(connection: ClientConnection, scope: bytes, session: ReadSession) -> SnapshotRootContent:
    """Authenticate the root before relying on its object ID hash."""
    record = await connection.request(Action.MOUNT, _RECORD_LIMIT, payload=scope, sub_action=MountSubAction.ROOT, timeout=60)
    return cast("SnapshotRootContent", decode_snapshot_object(record, None, TYPE_SNAPSHOT, session=session))


async def _snapshot_entries(connection: ClientConnection, mount_scope: bytes | None, root: SnapshotRootContent, session: ReadSession) -> AsyncGenerator[tuple[PurePosixPath, MetaContent]]:
    """Walk archived paths in path-component order without loading the entire tree."""
    # A locked recovery connection already has a selected snapshot.
    action, prefix = (Action.RECOVER, ()) if mount_scope is None else (Action.MOUNT, (mount_scope,))

    async def read_metadata(ids: Iterable[ObjectId]) -> AsyncGenerator[MetaContent]:
        """Read bounded batches and fetch any oversized records individually."""
        for group in batched(ids, MAX_METADATA_BATCH_IDS):
            received = 0
            if len(group) > 1:
                records = await connection.request(action, MAX_METADATA_BATCH_BYTES, payload=(*prefix, *group), sub_action=RecoverSubAction.METADATA_BATCH, timeout=60)
                for entry in decode_metadata_batch(records, group, session):
                    received += 1
                    yield entry
                del records
            for object_id in group[received:]:
                record = await connection.request(action, _RECORD_LIMIT, payload=(*prefix, object_id), sub_action=RecoverSubAction.OBJECT, timeout=60)
                yield cast("MetaContent", decode_snapshot_object(record, object_id, TYPE_METADATA, session=session))

    roots: dict[PurePosixPath, MetaContent] = {}
    root_branches: dict[PurePosixPath, set[bytes]] = {}
    async with aclosing(read_metadata(root.metadata_ids)) as metadata:
        async for entry in metadata:
            path = archive_path(metadata_path(entry, "path_b64") or "/")
            if path in roots:
                raise ValueError("Duplicate archived source root")
            roots[path] = entry
            while path.name:
                root_branches.setdefault(path.parent, set()).add(os.fsencode(path.name))
                path = path.parent

    async def walk(path: PurePosixPath, entry: MetaContent | None) -> AsyncGenerator[tuple[PurePosixPath, MetaContent]]:
        """Follow real children and reach explicit roots through their ancestors."""
        entry = roots.get(path, entry)
        children = {} if entry is None else entry.children
        if entry is not None:
            yield path, entry
        names = sorted(children.keys() | root_branches.get(path, set()), key=os.fsdecode)
        async with aclosing(read_metadata(children[name] for name in names if name in children)) as entries:
            for name in names:
                child = await anext(entries) if name in children else None
                async with aclosing(walk(path / os.fsdecode(name), child)) as descendants:
                    async for item in descendants:
                        yield item

    async with aclosing(walk(PurePosixPath("/"), None)) as entries:
        async for item in entries:
            yield item


async def _compare_entries(old: AsyncGenerator[tuple[PurePosixPath, MetaContent]], new: AsyncGenerator[tuple[PurePosixPath, MetaContent]]) -> None:
    """Merge the path streams and distinguish content from attribute changes."""
    before = await anext(old, None)
    after = await anext(new, None)
    while before is not None or after is not None:
        if before is not None and (after is None or before[0] < after[0]):
            _print_change("D", before[0])
            before = await anext(old, None)
        elif after is not None and (before is None or after[0] < before[0]):
            _print_change("A", after[0])
            after = await anext(new, None)
        elif before is not None and after is not None:
            path, left = before
            _, right = after
            changes = []
            if left.chunk_ids != right.chunk_ids or any(left.metadata.get(field) != right.metadata.get(field) for field in _CONTENT_FIELDS):
                changes.append("content")
            fields = (left.metadata.keys() | right.metadata.keys()) - _CONTENT_FIELDS - {"path_b64"}
            if any(left.metadata.get(field) != right.metadata.get(field) for field in fields):
                changes.append("metadata")
            if changes:
                _print_change("M", path, ", ".join(changes))
            before = await anext(old, None)
            after = await anext(new, None)


def _print_change(status: str, path: PurePosixPath, changes: str = "") -> None:
    """Print one change without allowing control characters in archived names."""
    display = str(path)
    if not display.isprintable():
        display = repr(display)
    print(f"{status}  {display}" + (f"   {changes}" if changes else ""))
