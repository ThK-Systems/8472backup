"""Implement client commands for backup snapshots."""

import asyncio
import os
from collections.abc import AsyncIterator, Generator
from contextlib import closing
from hmac import digest
from itertools import batched
from json import dumps
from pathlib import Path
from stat import S_ISREG
from uuid import UUID

from p8472backup.archive.objects import ObjectId
from p8472backup.client.connection import ClientConnection
from p8472backup.client.source_selection import iter_backup_entries
from p8472backup.client.state import locked_client_state
from p8472backup.common.retention import parse_newest
from p8472backup.protocol.backup import MAX_ANNOUNCED_OBJECTS, read_object_ids
from p8472backup.protocol.header import MAX_LIST_BYTES, MAX_SET_REQUEST_BYTES, Action, BackupSubAction


class BackupOperations:
    """Run client operations for backup snapshots."""

    @staticmethod
    def backup(set_file: Path, *, server: str | None = None) -> Generator[tuple[Path, bytes]]:
        """Yield the path and plaintext of each selected file chunk."""
        from p8472backup.client.chunker import iter_chunks
        from p8472backup.client.chunker._fastcdc import MAX_CHUNK_SIZE

        buffer = bytearray(MAX_CHUNK_SIZE)
        for path in iter_backup_entries(set_file, server=server):
            if not S_ISREG(path.lstat().st_mode):
                continue

            # The entry can change between selection and opening.
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                if not S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError(f"Backup source is no longer a regular file: {path}")
                with os.fdopen(fd, "rb", buffering=0, closefd=False) as source:
                    for chunk in iter_chunks(source, buffer=buffer):
                        yield path, chunk
            finally:
                os.close(fd)

    @staticmethod
    async def announce_objects(set_file: Path, backup_set_id: UUID, id_key: bytes, *, prune: str, auto_cleanup: bool = False, server: str | None = None, command: list[str] | None = None) -> AsyncIterator[tuple[ObjectId, ...]]:
        """Start a backup connection and yield newly requested IDs for each batch."""
        if not id_key:
            raise ValueError("An object ID key is required")
        start = dumps({"backup_set_id": str(backup_set_id), "prune": prune, "auto_cleanup": auto_cleanup}).encode("utf-8")
        if len(start) > MAX_SET_REQUEST_BYTES:
            raise ValueError("Backup start request exceeds the maximum size")
        async with ClientConnection.open(command) as connection:
            await connection.request(Action.BACKUP, 0, payload=start, sub_action=BackupSubAction.START)
            with closing(BackupOperations.backup(set_file, server=server)) as chunks:
                object_ids = (digest(id_key, chunk, "sha256") for _, chunk in chunks)
                for batch in batched(object_ids, MAX_ANNOUNCED_OBJECTS):
                    payload = b"".join(batch)
                    response = await connection.request(Action.BACKUP, len(payload), payload=payload, sub_action=BackupSubAction.ANNOUNCE_OBJECTS)
                    missing_ids = read_object_ids(response)
                    if len(set(missing_ids)) != len(missing_ids) or not set(missing_ids).issubset(batch):
                        raise ValueError("Server requested invalid object IDs")
                    yield missing_ids
            await connection.finish(Action.BACKUP)

    @staticmethod
    def list(*, server: str | None, name: str | None, newest: str | None = None) -> None:
        """Print the server listing with optional set and newest-window filters."""
        request = {} if name is None else {"name": name}
        if newest is not None:
            parse_newest(newest)
            request["newest"] = newest
        payload = dumps(request).encode("utf-8")
        if len(payload) > MAX_SET_REQUEST_BYTES:
            raise ValueError("List request exceeds the maximum size")
        with locked_client_state(server, dev=False) as (_, state, _):
            command = ClientConnection.ssh_command_for_state(state)
        response = asyncio.run(ClientConnection.exchange(Action.LIST, MAX_LIST_BYTES, payload=payload, command=command))
        listing = response.decode("utf-8")
        if not listing or not listing.replace("\n", "").isprintable():
            raise ValueError("Invalid list response text")
        print(listing)
