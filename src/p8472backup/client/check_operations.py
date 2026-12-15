"""Verify a registered repository and its encrypted snapshots."""

from __future__ import annotations

from asyncio import IncompleteReadError
from collections.abc import Awaitable, Callable
from contextlib import suppress
from itertools import batched
from json import loads
from typing import TYPE_CHECKING, cast
from uuid import UUID

from p8472backup.archive.datacontent import DataContent
from p8472backup.archive.metacontent import MetaContent
from p8472backup.archive.objects import OBJECT_ID_SIZE, TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT, ObjectId
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.connection import ClientConnection
from p8472backup.client.restore_operations import read_snapshot_object
from p8472backup.client.state import locked_client_state
from p8472backup.common.error import InconsistentStateError
from p8472backup.common.log import Log
from p8472backup.protocol.backup import MAX_ANNOUNCED_OBJECTS
from p8472backup.protocol.header import MAX_LIST_BYTES, Action, CheckSubAction


if TYPE_CHECKING:
    from p8472backup.client.encryption import ArchiveContent
    from p8472backup.client.state import ClientState


async def check(*, server: str | None, repository_only: bool, verify_data: bool) -> None:
    """Run the server check and, when requested, verify each checked snapshot locally."""
    with locked_client_state(server) as (_, state, _):
        command = ClientConnection.ssh_command_for_state(state)
    phase = CheckSubAction.REPOSITORY if repository_only else CheckSubAction.SNAPSHOTS
    payload = await ClientConnection.exchange(Action.CHECK, MAX_LIST_BYTES, sub_action=phase, command=command, timeout=None)
    findings, snapshots = _read_check_report(payload)
    if findings:
        for finding in findings:
            Log.error("Check failed: %s", finding)
        raise SystemExit(1)
    if repository_only:
        if snapshots:
            raise ValueError("Unexpected snapshots in the repository-only check report")
        Log.info("Repository check passed.")
        return

    set_names = {set_id: name for name, set_id in state.backup_sets.items()}
    failed = False
    for set_id, snapshot_ids in snapshots.items():
        set_name = set_names.get(set_id, str(set_id))
        try:
            encryption_key = await BackupOperations.unlock_key(state, set_id, command=command)
        except (OSError, ValueError, IncompleteReadError) as error:
            Log.error("Check failed: set=%s %s", set_name, str(error) or type(error).__name__)
            failed = True
            continue
        for snapshot_id in snapshot_ids:
            try:
                await _check_snapshot(command, state, set_id, snapshot_id, encryption_key, verify_data=verify_data)
            except (OSError, ValueError, IncompleteReadError, InconsistentStateError) as error:
                Log.error("Check failed: set=%s snapshot=%s %s", set_name, snapshot_id, str(error) or type(error).__name__)
                failed = True
    if failed:
        raise SystemExit(1)
    count = sum(map(len, snapshots.values()))
    Log.info("Verified %s for %d snapshot%s across %d backup set%s.", "metadata and file data" if verify_data else "metadata", count, "" if count == 1 else "s", len(snapshots), "" if len(snapshots) == 1 else "s")


def _read_check_report(payload: bytes) -> tuple[list[str], dict[UUID, list[UUID]]]:
    """Validate the report and group published snapshots by backup set."""
    try:
        report: object = loads(payload)
    except (ValueError, RecursionError) as error:
        raise ValueError("Invalid repository check report") from error
    if not isinstance(report, dict) or report.keys() != {"findings", "snapshots"}:
        raise ValueError("Invalid repository check report")
    findings = report["findings"]
    snapshots = report["snapshots"]
    if not isinstance(findings, list) or not isinstance(snapshots, list):
        raise ValueError("Invalid repository check report")
    if any(not isinstance(finding, str) or not finding.isprintable() for finding in cast("list[object]", findings)):
        raise ValueError("Invalid repository check finding")
    groups: dict[UUID, list[UUID]] = {}
    for item in cast("list[object]", snapshots):
        if not isinstance(item, list) or len(item) != 2 or not all(isinstance(part, str) for part in cast("list[object]", item)):
            raise ValueError("Invalid snapshot in repository check report")
        set_id, snapshot_id = cast("list[str]", item)
        groups.setdefault(UUID(set_id), []).append(UUID(snapshot_id))
    return cast("list[str]", findings), groups


async def _check_snapshot(command: list[str], state: ClientState, set_id: UUID, snapshot_id: UUID, encryption_key: bytes, *, verify_data: bool) -> None:
    """Follow the authenticated metadata tree and check its referenced chunks."""
    from p8472backup.client.encryption import ReadSession

    session = ReadSession(encryption_key, client_id=state.client_id, key_id=state.key_id_for_set(set_id))
    async with ClientConnection.open(command) as connection:
        root_id = await connection.request(Action.CHECK, OBJECT_ID_SIZE, payload=set_id.bytes + snapshot_id.bytes, sub_action=CheckSubAction.START, timeout=60)
        if len(root_id) != OBJECT_ID_SIZE:
            raise ValueError("Invalid check root ID")

        async def read(object_id: ObjectId, object_type: int) -> ArchiveContent:
            try:
                return await read_snapshot_object(connection, Action.CHECK, object_id, object_type, session=session)
            except (ValueError, ImportError, RecursionError) as error:
                raise InconsistentStateError(f"object={object_id.hex()} {error}") from error

        try:
            root = cast("SnapshotRootContent", await read(root_id, TYPE_SNAPSHOT))
            await _check_entries(connection, root, read, verify_data=verify_data)
        except InconsistentStateError:
            # Release the snapshot lock before checking the next snapshot.
            with suppress(OSError, ValueError):
                await connection.finish(Action.CHECK)
            raise
        await connection.finish(Action.CHECK)


async def _check_entries(connection: ClientConnection, root: SnapshotRootContent, read: Callable[[ObjectId, int], Awaitable[ArchiveContent]], *, verify_data: bool) -> None:
    """Walk the metadata tree with one iterator per open directory."""
    pending = [iter(root.metadata_ids)]
    while pending:
        metadata_id = next(pending[-1], None)
        if metadata_id is None:
            pending.pop()
            continue
        entry = cast("MetaContent", await read(metadata_id, TYPE_METADATA))
        if entry.children:
            pending.append(iter(entry.children.values()))
        if entry.metadata["type"] != "file":
            continue
        size = entry.metadata.get("size")
        if type(size) is not int or size < 0 or (size and not entry.chunk_ids):
            raise InconsistentStateError(f"object={metadata_id.hex()} invalid archived file size")
        if verify_data:
            total = 0
            for object_id in entry.chunk_ids:
                chunk = cast("DataContent", await read(object_id, TYPE_DATA))
                total += len(chunk.data)
            if total != size:
                raise InconsistentStateError(f"object={metadata_id.hex()} chunk sizes total {total} bytes, expected {size}")
        else:
            for ids in batched(entry.chunk_ids, MAX_ANNOUNCED_OBJECTS):
                presence = await connection.request(Action.CHECK, len(ids), payload=ids, sub_action=CheckSubAction.CONTAINS, timeout=60)
                if len(presence) != len(ids) or set(presence) - {0, 1}:
                    raise ValueError("Invalid check chunk presence response")
                for object_id, present in zip(ids, presence, strict=True):
                    if not present:
                        raise InconsistentStateError(f"referenced chunk {object_id.hex()} is missing")
