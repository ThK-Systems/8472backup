"""Implement client commands for backup snapshots."""

import asyncio
import os
from collections.abc import Iterator
from json import dumps
from pathlib import Path
from stat import S_ISREG

from p8472backup.client.connection import ClientConnection
from p8472backup.client.source_selection import iter_backup_entries
from p8472backup.client.state import locked_client_state
from p8472backup.common.retention import parse_newest
from p8472backup.protocol.header import MAX_LIST_BYTES, MAX_SET_REQUEST_BYTES, Action


class BackupOperations:
    """Run client operations for backup snapshots."""

    @staticmethod
    def backup(set_file: Path, *, server: str | None = None) -> Iterator[tuple[Path, bytes]]:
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
