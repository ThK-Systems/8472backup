"""Implement client commands for backup snapshots."""

import asyncio
import os
from base64 import b64encode
from collections.abc import AsyncGenerator, Generator
from contextlib import closing, contextmanager
from io import BytesIO
from itertools import islice
from json import dumps, loads
from pathlib import Path
from stat import S_IMODE, S_ISDIR, S_ISLNK, S_ISREG
from typing import BinaryIO, cast
from uuid import UUID

from p8472backup.archive.compression import COMPRESSION_ALGORITHMS, COMPRESSION_NONE
from p8472backup.archive.datacontent import DataContent
from p8472backup.archive.metacontent import MetaContent
from p8472backup.archive.objects import TYPE_DATA, Object, ObjectId, identify_content
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client.config import backup_batch_window, load_backup_set
from p8472backup.client.connection import ClientConnection
from p8472backup.client.source_selection import iter_backup_entries
from p8472backup.client.state import ClientState, locked_client_state
from p8472backup.common.retention import parse_newest
from p8472backup.protocol.backup import MAX_ANNOUNCED_OBJECTS, MAX_ANNOUNCEMENT_BYTES, read_object_ids
from p8472backup.protocol.header import MAX_LIST_BYTES, MAX_PROTECTED_KEY_BYTES, MAX_SET_REQUEST_BYTES, Action, BackupSubAction, FrameHeader
from p8472backup.protocol.protected_key import ProtectedKey


_ANNOUNCEMENT_BUFFER_BYTES = 32 * 1024**2


@contextmanager
def _open_regular_file(path: Path) -> Generator[tuple[BinaryIO, os.stat_result]]:
    """Open a selected regular file while guarding against a changed entry type."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not S_ISREG(info.st_mode):
            raise ValueError(f"Backup source is no longer a regular file: {path}")
        with os.fdopen(fd, "rb", buffering=0, closefd=False) as source:
            yield source, info
    finally:
        os.close(fd)


def _entry_metadata(path: Path, info: os.stat_result, entry_type: str) -> dict[str, object]:
    """Record the entry attributes and the original bytes of its archive path."""
    return {
        "type": entry_type,
        "path_b64": b64encode(os.fsencode(path).lstrip(b"/")).decode("ascii"),
        "mode": f"{S_IMODE(info.st_mode):04o}",
        "uid": info.st_uid,
        "gid": info.st_gid,
        "mtime_ns": info.st_mtime_ns,
    }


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

            with _open_regular_file(path) as (source, _):
                for chunk in iter_chunks(source, buffer=buffer):
                    yield path, chunk

    @staticmethod
    def iter_encrypted_objects(set_file: Path, encryption_key: bytes, *, client_id: UUID, key_id: UUID, server: str | None = None) -> Generator[tuple[Object, BinaryIO]]:
        """Yield encrypted records from the selected sources, ending with the complete root."""
        from p8472backup.client.chunker import iter_chunks
        from p8472backup.client.chunker._fastcdc import MAX_CHUNK_SIZE
        from p8472backup.client.encryption import ArchiveContent, WriteSession, derive_id_key

        settings = load_backup_set(set_file, server=server)
        compression = COMPRESSION_ALGORITHMS[cast("dict[str, str]", settings["compression"])["algorithm"]]
        id_key = derive_id_key(encryption_key, client_id=client_id, key_id=key_id)
        session = WriteSession(encryption_key, client_id=client_id, key_id=key_id)
        buffer = bytearray(MAX_CHUNK_SIZE)
        directories: list[tuple[Path, dict[str, object], dict[bytes, ObjectId]]] = []
        roots: list[ObjectId] = []

        def record(content: ArchiveContent) -> tuple[Object, BinaryIO]:
            nonlocal session
            try:
                obj, body = session.encrypt_content(content, id_key, compression=compression)
            except OverflowError:
                session = WriteSession(encryption_key, client_id=client_id, key_id=key_id)
                obj, body = session.encrypt_content(content, id_key, compression=compression)
            return obj, BytesIO(body)

        def entry_record(path: Path, content: MetaContent) -> tuple[Object, BinaryIO]:
            obj, body = record(content)
            if directories:
                _, _, children = directories[-1]
                children[os.fsencode(path.name)] = obj.object_id
            else:
                roots.append(obj.object_id)
            return obj, body

        def finish_directory() -> tuple[Object, BinaryIO]:
            path, metadata, children = directories.pop()
            return entry_record(path, MetaContent(metadata, children=children))

        for path in iter_backup_entries(set_file, settings=settings):
            # Selection visits parents first. Close each directory after its last child.
            while directories and directories[-1][0] != path.parent:
                yield finish_directory()
            info = path.lstat()
            if S_ISDIR(info.st_mode):
                directories.append((path, _entry_metadata(path, info, "directory"), {}))
                continue
            if S_ISLNK(info.st_mode):
                metadata = _entry_metadata(path, info, "symlink")
                metadata["target_b64"] = b64encode(os.fsencode(os.readlink(path))).decode("ascii")
                yield entry_record(path, MetaContent(metadata))
                continue
            if not S_ISREG(info.st_mode):
                raise ValueError(f"Unsupported backup source type: {path}")

            chunk_ids: list[ObjectId] = []
            size = 0
            with _open_regular_file(path) as (source, opened):
                if not os.path.samestat(info, opened):
                    raise ValueError(f"Backup source was replaced before reading: {path}")
                for chunk in iter_chunks(source, buffer=buffer):
                    size += len(chunk)
                    obj, body = record(DataContent(COMPRESSION_NONE, len(chunk), chunk))
                    chunk_ids.append(obj.object_id)
                    yield obj, body
                after = os.fstat(source.fileno())
                if size != opened.st_size or after.st_mtime_ns != opened.st_mtime_ns or after.st_ctime_ns != opened.st_ctime_ns or after.st_size != opened.st_size:
                    raise ValueError(f"Backup source changed while reading: {path}")
            metadata = _entry_metadata(path, opened, "file")
            metadata["size"] = size
            yield entry_record(path, MetaContent(metadata, tuple(chunk_ids)))

        while directories:
            yield finish_directory()
        yield record(SnapshotRootContent({"backup_config": settings}, tuple(roots)))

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
                                batch.append(identify_content(id_key, TYPE_DATA, chunk))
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
