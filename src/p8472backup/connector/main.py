# JJ
"""Connect standard input and output to the server's Unix socket."""

import asyncio
import os
import sys
from ipaddress import ip_address
from pathlib import Path
from uuid import UUID

from p8472backup import __version__
from p8472backup.common.log import Log
from p8472backup.protocol import header
from p8472backup.server.config import ServerConfig
from p8472backup.server.unix_socket import DEFAULT_SOCKET_PATH


_BLOCK_SIZE = 64 * 1024


def main(argv: list[str] | None = None) -> None:
    """Run the local connector until the server closes the connection."""
    args = sys.argv[1:] if argv is None else argv
    if args == ["--version"]:
        print(__version__)
        return
    try:
        Log.configure(stdout_reserved=True)
        if len(args) > 1:
            raise ValueError("Expected at most one client UUID")
        client_id = UUID(args[0]) if args else None
        socket_path = ServerConfig.load().socket_path or DEFAULT_SOCKET_PATH
        asyncio.run(_relay(socket_path, sys.stdin.fileno(), sys.stdout.fileno(), client_id))
    except (OSError, ValueError) as error:
        Log.error("Connector stopped: %s", error)
        raise SystemExit(1) from error
    except KeyboardInterrupt:
        raise SystemExit(130) from None


async def _relay(path: Path, stdin: int, stdout: int, client_id: UUID | None) -> None:
    identity = b""
    if client_id is not None:
        identity = client_id.bytes
        if (connection := os.getenv("SSH_CONNECTION")) is not None:
            fields = connection.split()
            if len(fields) != 4:
                raise ValueError("Invalid SSH_CONNECTION")
            identity += ip_address(fields[0]).packed

    blocking_modes = ((stdin, os.get_blocking(stdin)), (stdout, os.get_blocking(stdout)))
    try:
        reader, writer = await asyncio.open_unix_connection(str(path), limit=_BLOCK_SIZE)
    except (FileNotFoundError, ConnectionRefusedError) as error:
        raise ConnectionError(f"Backup server is not listening on {path}. Check that 8472backupd is running.") from error
    try:
        if identity:
            preface = header.FrameHeader(header.PROTOCOL_VERSION, header.Action.INIT, header.InitSubAction.IDENTIFY, 0, len(identity))
            writer.write(preface.to_bytes() + identity)
            await writer.drain()
        for fd, _ in blocking_modes:
            os.set_blocking(fd, False)

        upload = asyncio.create_task(_forward_input(stdin, writer), name="connector-upload")
        download = asyncio.create_task(_forward_output(reader, stdout), name="connector-download")
        tasks = (upload, download)
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            # After stdin ends, the server can still finish its response.
            await download
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        # The connection has ended, so queued uploads must not delay shutdown.
        writer.transport.abort()
        try:
            await writer.wait_closed()
        finally:
            for fd, blocking in blocking_modes:
                os.set_blocking(fd, blocking)


async def _forward_input(stdin: int, writer: asyncio.StreamWriter) -> None:
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    while True:
        try:
            data = os.read(stdin, _BLOCK_SIZE)
        except BlockingIOError:
            ready.clear()
            loop.add_reader(stdin, ready.set)
            try:
                await ready.wait()
            finally:
                loop.remove_reader(stdin)
            continue

        if not data:
            writer.write_eof()
            await writer.drain()
            return
        writer.write(data)
        await writer.drain()


async def _forward_output(reader: asyncio.StreamReader, stdout: int) -> None:
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    while data := await reader.read(_BLOCK_SIZE):
        remaining = memoryview(data)
        while remaining:
            try:
                written = os.write(stdout, remaining)
            except BlockingIOError:
                ready.clear()
                loop.add_writer(stdout, ready.set)
                try:
                    await ready.wait()
                finally:
                    loop.remove_writer(stdout)
                continue
            remaining = remaining[written:]


if __name__ == "__main__":
    main()

# SDG
