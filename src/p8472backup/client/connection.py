"""Build SSH commands and exchange client protocol frames."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from errno import EAGAIN
from pathlib import Path
from secrets import randbits
from typing import Self

from p8472backup.client.config import find_client_config, ssh_config_for_server
from p8472backup.client.ssh import registered_ssh_command
from p8472backup.client.state import ClientState
from p8472backup.common.error import BackupCleanupRequiredError, ServerBusyError
from p8472backup.common.log import Log
from p8472backup.protocol.header import BACKUP_CLEANUP_REQUIRED, ERROR_SUB_ACTION, MAX_ERROR_BYTES, NO_SUB_ACTION, PROTOCOL_VERSION, WAIT_SUB_ACTION, Action, BackupSubAction, FrameHeader, InitSubAction


_WRITE_BLOCK_SIZE = 64 * 1024


class ClientConnection:
    """Send requests to the server through its SSH connector."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        if process.stdout is None or process.stdin is None:
            raise RuntimeError("Connector pipes are unavailable")
        self._process = process
        self._reader = process.stdout
        self._writer = process.stdin
        self._next_request_id = randbits(32)
        self._write_lock = asyncio.Lock()

    @staticmethod
    def ssh_command_for_state(state: ClientState, *, client_config_path: Path | None = None, server: str | None = None) -> list[str]:
        """Build the SSH command using the selected server's configuration."""
        if client_config_path is None:
            client_config_path = find_client_config()
        ssh_config = ssh_config_for_server(client_config_path, state.fqdn, state.ip)
        return registered_ssh_command(state, server=server, ssh_config=ssh_config)

    @staticmethod
    async def exchange(action: Action, max_response: int, *, payload: bytes = b"", sub_action: int = NO_SUB_ACTION, command: list[str], timeout: float | None = 10) -> bytes:
        """Send one framed request via the connector and validate its response."""
        async with ClientConnection.open(command) as connection:
            return await connection.request(action, max_response, payload=payload, sub_action=sub_action, close_input=True, timeout=timeout)

    @classmethod
    @asynccontextmanager
    async def open(cls, command: list[str]) -> AsyncGenerator[Self]:
        """Keep the connector's byte stream open for a series of requests."""
        process = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=Log.subprocess_stderr.get())
        try:
            yield cls(process)
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.communicate()

    async def request(self, action: Action, max_response: int, *, payload: bytes | tuple[bytes, ...] = b"", sub_action: int = NO_SUB_ACTION, close_input: bool = False, timeout: float | None = 10) -> bytes:
        """Send a frame and read its matching reply on this connection."""
        try:
            request = await self.send_request(action, payload=payload, sub_action=sub_action)
        except ConnectionError:
            await self._check_connector_failure()
            raise
        if close_input:
            self._writer.close()
        return await self.read_response(request, max_response, final=close_input, timeout=timeout)

    async def send_request(self, action: Action, *, payload: bytes | tuple[bytes, ...] = b"", sub_action: int = NO_SUB_ACTION) -> FrameHeader:
        """Send one complete frame and return its header for reply validation."""
        blocks = (payload,) if isinstance(payload, bytes) else payload
        async with self._write_lock:
            request = FrameHeader(PROTOCOL_VERSION, action, sub_action, self._next_request_id, sum(map(len, blocks)))
            self._next_request_id = (self._next_request_id + 1) & 0xFFFFFFFF
            self._writer.write(request.to_bytes())
            for block in blocks:
                with memoryview(block) as view:
                    for offset in range(0, len(block), _WRITE_BLOCK_SIZE):
                        self._writer.write(view[offset : offset + _WRITE_BLOCK_SIZE])
                        if self._writer.transport.get_write_buffer_size() >= _WRITE_BLOCK_SIZE:
                            async with asyncio.timeout(10):
                                await self._writer.drain()
            async with asyncio.timeout(10):
                await self._writer.drain()
        return request

    async def read_response(self, request: FrameHeader, max_response: int, *, final: bool = False, timeout: float | None = 10) -> bytes:
        """Read and validate the reply to the oldest outstanding request."""
        action = Action(request.action)
        async with asyncio.timeout(timeout):
            try:
                response = await FrameHeader.read_from(self._reader)
                failed_request = response.sub_action == ERROR_SUB_ACTION
                waiting = response.sub_action == WAIT_SUB_ACTION and (action, request.sub_action) in ((Action.BACKUP, BackupSubAction.START), (Action.GET_PROTECTED_KEY, NO_SUB_ACTION))
                response_limit = MAX_ERROR_BYTES if failed_request else max_response
                expected = replace(request, sub_action=response.sub_action if failed_request or waiting else request.sub_action, payload_length=response.payload_length)
                if response != expected or response.payload_length > response_limit or (waiting and response.payload_length) or (action == Action.VERSION and response.payload_length == 0):
                    raise ValueError(f"Invalid {action.name.lower()} response header")
                result = await self._reader.readexactly(response.payload_length)
            except ConnectionError, asyncio.IncompleteReadError:
                await self._check_connector_failure()
                raise

            if final:
                await self.finish(action)
            if waiting:
                raise ServerBusyError(EAGAIN, "Backup server is busy; retry later")
            if failed_request or (action == Action.INIT and request.sub_action == InitSubAction.REGISTER and result):
                error = result.decode("utf-8")
                if not error.isprintable():
                    raise ValueError(f"Invalid {action.name.lower()} error response")
                if action == Action.BACKUP and request.sub_action == BackupSubAction.START and error == BACKUP_CLEANUP_REQUIRED:
                    raise BackupCleanupRequiredError(error)
                raise ValueError(error)
            return result

    async def _check_connector_failure(self) -> None:
        """Let a failed connector report its own diagnostic on stderr."""
        self._writer.close()
        async with asyncio.timeout(10):
            if await self._process.wait() != 0:
                raise SystemExit(1) from None

    async def finish(self, action: Action) -> None:
        """End the input stream and check the connector's exit."""
        self._writer.close()
        async with asyncio.timeout(10):
            if await self._reader.read(1):
                raise ValueError(f"Unexpected data after {action.name.lower()} response")
            if await self._process.wait() != 0:
                raise SystemExit(1)
