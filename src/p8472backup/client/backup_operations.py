"""Implement client commands for backup snapshots."""

import asyncio
from json import dumps

from p8472backup.client.connection import ClientConnection
from p8472backup.client.state import locked_client_state
from p8472backup.protocol.header import MAX_LIST_BYTES, MAX_SET_REQUEST_BYTES, Action


class BackupOperations:
    """Run snapshot commands against the selected backup server."""

    @staticmethod
    def list(*, server: str | None, name: str | None) -> None:
        """Print the server listing for all sets or one registered name."""
        payload = dumps({} if name is None else {"name": name}).encode("utf-8")
        if len(payload) > MAX_SET_REQUEST_BYTES:
            raise ValueError("List request exceeds the maximum size")
        with locked_client_state(server, dev=False) as (_, state, _):
            command = ClientConnection.ssh_command_for_state(state)
        response = asyncio.run(ClientConnection.exchange(Action.LIST, MAX_LIST_BYTES, payload=payload, command=command))
        listing = response.decode("utf-8")
        if not listing or not listing.replace("\n", "").isprintable():
            raise ValueError("Invalid list response text")
        print(listing)
