"""Compare the authenticated metadata trees of two snapshots."""

import os
from collections.abc import AsyncGenerator, Iterable
from contextlib import aclosing
from itertools import batched
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, cast
from uuid import UUID

from p8472backup.archive.metacontent import MetaContent
from p8472backup.archive.objects import HEADER_SIZE, MAX_OBJECT_BODY_SIZE, TYPE_METADATA, TYPE_SNAPSHOT, ObjectId
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.connection import ClientConnection
from p8472backup.client.restore_operations import archive_path, decode_metadata_batch, decode_snapshot_object, metadata_path, select_snapshot
from p8472backup.client.state import locked_client_state
from p8472backup.protocol.header import MAX_METADATA_BATCH_BYTES, MAX_METADATA_BATCH_IDS, UUID_BYTES, Action, MountSubAction


if TYPE_CHECKING:
    from p8472backup.client.encryption import ReadSession


_RECORD_LIMIT = HEADER_SIZE + MAX_OBJECT_BODY_SIZE
_CONTENT_FIELDS = {"type", "size", "target_b64", "major", "minor"}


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


async def _snapshot_entries(connection: ClientConnection, scope: bytes, root: SnapshotRootContent, session: ReadSession) -> AsyncGenerator[tuple[PurePosixPath, MetaContent]]:
    """Walk archived paths in path-component order without loading the entire tree."""

    async def read_metadata(ids: Iterable[ObjectId]) -> AsyncGenerator[MetaContent]:
        """Read bounded batches and fetch any oversized records individually."""
        for group in batched(ids, MAX_METADATA_BATCH_IDS):
            received = 0
            if len(group) > 1:
                records = await connection.request(Action.MOUNT, MAX_METADATA_BATCH_BYTES, payload=(scope, *group), sub_action=MountSubAction.METADATA_BATCH, timeout=60)
                for entry in decode_metadata_batch(records, group, session):
                    received += 1
                    yield entry
                del records
            for object_id in group[received:]:
                record = await connection.request(Action.MOUNT, _RECORD_LIMIT, payload=(scope, object_id), sub_action=MountSubAction.OBJECT, timeout=60)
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
