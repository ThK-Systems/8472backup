"""Provide the local Unix socket for the server process."""

import asyncio
import errno
import os
import socket
import stat
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path

from p8472backup.common.log import Log


DEFAULT_SOCKET_PATH = Path("/run/user") / str(os.geteuid()) / "8472backup.sock"


@asynccontextmanager
async def open_unix_socket(path: Path) -> AsyncGenerator[None, None]:
    """Listen on a socket owned by the server user for the duration of the context."""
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
                server = await asyncio.start_unix_server(_handle_connection, sock=listener)
            except BaseException:
                _unlink_socket(path, bound_path)
                raise
        finally:
            os.close(directory_fd)

        async with server:
            try:
                yield
            finally:
                # Keep the listener active until its pathname has been removed.
                _unlink_socket(path, bound_path)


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


def _handle_connection(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Close accepted connections until the protocol handler is available."""
    writer.close()
