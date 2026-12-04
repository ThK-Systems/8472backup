"""Implement client commands for backup snapshots."""

import asyncio
import os
from collections.abc import AsyncGenerator, Generator
from contextlib import closing
from hmac import digest
from itertools import islice
from json import dumps, loads
from pathlib import Path
from stat import S_ISREG
from uuid import UUID

from p8472backup.archive.objects import ObjectId
from p8472backup.client.config import backup_batch_window
from p8472backup.client.connection import ClientConnection
from p8472backup.client.source_selection import iter_backup_entries
from p8472backup.client.state import ClientState, locked_client_state
from p8472backup.common.retention import parse_newest
from p8472backup.protocol.backup import MAX_ANNOUNCED_OBJECTS, MAX_ANNOUNCEMENT_BYTES, read_object_ids
from p8472backup.protocol.header import MAX_LIST_BYTES, MAX_PROTECTED_KEY_BYTES, MAX_SET_REQUEST_BYTES, Action, BackupSubAction, FrameHeader
from p8472backup.protocol.protected_key import ProtectedKey


_ANNOUNCEMENT_BUFFER_BYTES = 32 * 1024**2


class BackupOperations:
    """Run client operations for backup snapshots."""

    @staticmethod
    async def unlock_key(state: ClientState, backup_set_id: UUID) -> bytes:
        """Fetch and unlock a set's key-domain key in client memory."""
        from cryptography.exceptions import InvalidTag

        from p8472backup.client.encryption import unprotect_key

        command = ClientConnection.ssh_command_for_state(state)
        response = await ClientConnection.exchange(Action.GET_PROTECTED_KEY, MAX_PROTECTED_KEY_BYTES, payload=backup_set_id.bytes, command=command)
        try:
            protected_key = ProtectedKey.from_record(loads(response))
        except ValueError:
            raise ValueError(f"Invalid protected key response for key domain {state.default_key_id}") from None
        try:
            return unprotect_key(protected_key, state.passphrase, client_id=state.client_id, key_id=state.default_key_id)
        except InvalidTag:
            raise ValueError(f"Could not unlock key domain {state.default_key_id}: wrong passphrase or damaged protected key") from None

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
    async def announce_objects(set_file: Path, backup_set_id: UUID, id_key: bytes, *, prune: str, auto_cleanup: bool = False, server: str | None = None, command: list[str] | None = None) -> AsyncGenerator[tuple[ObjectId, ...]]:
        """Start a backup connection and yield newly requested IDs for each batch."""
        if not id_key:
            raise ValueError("An object ID key is required")
        start = dumps({"backup_set_id": str(backup_set_id), "prune": prune, "auto_cleanup": auto_cleanup}).encode("utf-8")
        if len(start) > MAX_SET_REQUEST_BYTES:
            raise ValueError("Backup start request exceeds the maximum size")
        window = min(backup_batch_window(set_file.parent), _ANNOUNCEMENT_BUFFER_BYTES // MAX_ANNOUNCEMENT_BYTES)
        slots = asyncio.BoundedSemaphore(window)
        pending: asyncio.Queue[tuple[FrameHeader, bytes] | None] = asyncio.Queue()
        async with ClientConnection.open(command) as connection:
            await connection.request(Action.BACKUP, 0, payload=start, sub_action=BackupSubAction.START)

            async def send_batches() -> None:
                """Fill free slots while the receiver reads replies."""
                try:
                    with closing(BackupOperations.backup(set_file, server=server)) as chunks:
                        while True:
                            await slots.acquire()
                            batch: list[ObjectId] = []
                            for _, chunk in islice(chunks, MAX_ANNOUNCED_OBJECTS):
                                batch.append(digest(id_key, chunk, "sha256"))
                                await asyncio.sleep(0)
                            if not batch:
                                slots.release()
                                return
                            payload = b"".join(batch)
                            request = await connection.send_request(Action.BACKUP, payload=payload, sub_action=BackupSubAction.ANNOUNCE_OBJECTS)
                            pending.put_nowait((request, payload))
                finally:
                    pending.put_nowait(None)

            sender = asyncio.create_task(send_batches(), name="backup-announcements")
            try:
                while (announcement := await pending.get()) is not None:
                    request, payload = announcement
                    response = await connection.read_response(request, len(payload))
                    missing_ids = read_object_ids(response)
                    requested = set(missing_ids)
                    if len(requested) != len(missing_ids) or not requested.issubset(read_object_ids(payload)):
                        raise ValueError("Server requested invalid object IDs")
                    slots.release()
                    yield missing_ids
                await sender
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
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
