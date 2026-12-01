"""Provide the local Unix socket for the server process."""

import asyncio
import errno
import os
import socket
import stat
from collections.abc import AsyncGenerator, Coroutine
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path

from p8472backup.common.log import Log
from p8472backup.protocol import header


DEFAULT_SOCKET_PATH = Path("/run/user") / str(os.geteuid()) / "8472backup.sock"


@asynccontextmanager
async def open_unix_socket(path: Path) -> AsyncGenerator[None]:
    """Listen on a socket owned by the server user for the duration of the context."""
    connections: set[asyncio.StreamWriter] = set()
    closing = False

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> Coroutine[None, None, None] | None:
        if closing:
            writer.close()
            return None
        connections.add(writer)
        return _handle_connection(reader, writer, connections)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            directory = os.fstat(directory_fd)
            if directory.st_uid != os.geteuid() or directory.st_mode & 0o022:
                raise PermissionError(f"Unix socket directory must be owned and writable only by the server user: {path.parent}")
            # Serialize cleanup and startup so a newly bound socket is never mistaken for a stale one.
            flock(directory_fd, LOCK_EX | LOCK_NB)
            _remove_stale_socket(path)
            listener.bind(str(path))
            bound_path = path.lstat()
            try:
                path.chmod(0o600)
                server = await asyncio.start_unix_server(accept, sock=listener)
            except BaseException:
                _unlink_socket(path, bound_path)
                raise
        finally:
            os.close(directory_fd)

        async with server:
            try:
                yield
            finally:
                closing = True
                try:
                    # Keep the listener active until its pathname has been removed.
                    _unlink_socket(path, bound_path)
                finally:
                    asyncio.get_running_loop().remove_reader(listener.fileno())
                    for connection in connections:
                        connection.close()
                    # Let sockets already accepted by the selector attach before closing the server.
                    await asyncio.sleep(0)


def _remove_stale_socket(path: Path) -> None:
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(existing.st_mode):
        raise FileExistsError(errno.EEXIST, "Unix socket path is occupied by another file", path)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.setblocking(False)
        result = probe.connect_ex(str(path))
    if result == errno.ENOENT:
        return
    if result != errno.ECONNREFUSED:
        raise OSError(result or errno.EADDRINUSE, "Unix socket path is already in use", path)

    if _unlink_socket(path, existing):
        Log.warning("Removed stale Unix socket path=%s", path)


def _unlink_socket(path: Path, expected: os.stat_result) -> bool:
    with suppress(FileNotFoundError):
        if os.path.samestat(expected, path.lstat()):
            path.unlink()
            return True
    return False


async def _handle_connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, connections: set[asyncio.StreamWriter]) -> None:
    try:
        request = await header.FrameHeader.read_from(reader)
        try:
            action_name = header.Action(request.action).name
        except ValueError:
            action_name = f"UNKNOWN({request.action})"
        Log.info("Unix socket request protocol_version=%d action=%s request_id=%d", request.protocol_version, action_name, request.request_id)
        if request.protocol_version != header.PROTOCOL_VERSION:
            raise ValueError(f"Unsupported protocol version {request.protocol_version}")

        match request.action:
            case header.Action.VERSION:
                if request.sub_action != header.NO_SUB_ACTION or request.payload_length != 0:
                    raise ValueError("Invalid version request header")

                from p8472backup.server.server_facade import ServerFacade

                payload = ServerFacade.version().encode("utf-8")
                if not 0 < len(payload) <= header.MAX_VERSION_BYTES:
                    raise ValueError("Invalid server version length")
            case _:
                raise ValueError(f"Unsupported action {request.action}")
        writer.write(replace(request, payload_length=len(payload)).to_bytes() + payload)
        await writer.drain()
    except asyncio.IncompleteReadError as error:
        if error.partial:
            Log.warning("Incomplete Unix socket request")
    except (OSError, ValueError) as error:
        Log.warning("Unix socket request failed: %s", error)
    finally:
        writer.close()
        connections.discard(writer)
        with suppress(ConnectionError):
            await writer.wait_closed()
