import asyncio
import errno
import logging
import socket
import stat
from pathlib import Path
from struct import pack
from unittest.mock import Mock
from uuid import uuid4

import pytest

from p8472backup.protocol.header import CLIENT_ID_BYTES, ERROR_SUB_ACTION, PROTOCOL_VERSION, Action, FrameHeader, InitSubAction
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.unix_socket import open_unix_socket


def test_socket_accepts_connections(tmp_path: Path) -> None:
    path = tmp_path / "server.sock"

    async def check() -> None:
        async with open_unix_socket(path):
            assert path.is_socket()
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            for _ in range(2):
                reader, writer = await asyncio.open_unix_connection(str(path))
                try:
                    writer.write_eof()
                    assert await asyncio.wait_for(reader.read(1), timeout=2) == b""
                finally:
                    writer.close()
                    await writer.wait_closed()
        assert not path.exists()

    asyncio.run(check())


@pytest.mark.parametrize(
    ("protocol_version", "action", "sub_action", "payload_length", "action_name", "message"),
    (
        pytest.param(2, 1, 0, 0, "VERSION", "Unsupported protocol version 2", id="protocol-version"),
        pytest.param(1, 99, 0, 0, "UNKNOWN(99)", "Unsupported action 99", id="action"),
        pytest.param(1, 1, 1, 0, "VERSION", "Invalid version request header", id="sub-action"),
        pytest.param(1, 1, 0, 2**63, "VERSION", "Invalid version request header", id="payload"),
        pytest.param(1, 3, 0, 0, "SET_MODE", "Invalid set-mode request header", id="set-mode-payload"),
        pytest.param(1, 5, 0, 0, "REMOVE_SET", "Invalid remove-set request header", id="remove-set-payload"),
        pytest.param(1, 6, 0, 1, "REMOVE_REPO", "Invalid remove-repo request header", id="remove-repo-payload"),
        pytest.param(1, 7, 0, 4097, "LIST", "Invalid list request header", id="list-payload"),
        pytest.param(1, Action.GET_PROTECTED_KEY, 0, 0, "GET_PROTECTED_KEY", "Invalid protected key request header", id="protected-key-payload"),
    ),
)
def test_socket_rejects_invalid_request(tmp_path: Path, caplog: pytest.LogCaptureFixture, protocol_version: int, action: int, sub_action: int, payload_length: int, action_name: str, message: str) -> None:
    path = tmp_path / "server.sock"
    caplog.set_level(logging.INFO, logger="p8472backup")

    async def check() -> None:
        async with open_unix_socket(path):
            reader, writer = await asyncio.open_unix_connection(str(path))
            try:
                writer.write(pack("!HHHIQ", protocol_version, action, sub_action, 42, payload_length))
                await writer.drain()
                assert await asyncio.wait_for(reader.read(1), timeout=2) == b""
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(check())
    assert caplog.record_tuples == [
        ("p8472backup", logging.INFO, f"Unix socket request protocol_version={protocol_version} action={action_name} request_id=42"),
        ("p8472backup", logging.WARNING, f"Unix socket request failed: {message}"),
    ]


@pytest.mark.parametrize(
    ("authenticated", "storage_configured", "error"),
    [
        (False, True, b"SSH initialization is not authorized on this connection"),
        (True, False, b"P8472BACKUP_STORAGE_ROOT is not configured on the server"),
        (True, True, b"Server pull public key is unavailable"),
    ],
)
def test_ssh_pull_key_request_reports_missing_server_settings(tmp_path: Path, authenticated: bool, storage_configured: bool, error: bytes) -> None:
    path = tmp_path / "server.sock"
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net") if storage_configured else None
    identify = FrameHeader(PROTOCOL_VERSION, Action.INIT, InitSubAction.IDENTIFY, 0, CLIENT_ID_BYTES)
    request = FrameHeader(PROTOCOL_VERSION, Action.INIT, InitSubAction.PULL_KEY, 42, 0)

    async def check() -> None:
        async with open_unix_socket(path, facade=facade):
            reader, writer = await asyncio.open_unix_connection(str(path))
            try:
                if authenticated:
                    writer.write(identify.to_bytes() + uuid4().bytes)
                writer.write(request.to_bytes())
                await writer.drain()
                response = await asyncio.wait_for(FrameHeader.read_from(reader), timeout=2)
                assert response == FrameHeader(PROTOCOL_VERSION, Action.INIT, InitSubAction.ERROR, 42, len(error))
                assert await asyncio.wait_for(reader.readexactly(response.payload_length), timeout=2) == error
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(check())


@pytest.mark.parametrize(
    ("action", "authenticated", "payload", "response_sub_action", "error"),
    [
        (Action.SET_MODE, False, b'{"mode":"push"}', 0, b"Changing the backup mode is not authorized on this connection"),
        (Action.SET_MODE, True, b'{"mode":"push","client_id":"00000000-0000-0000-0000-000000000001"}', 0, b"Backup mode change failed"),
        (Action.SET_MODE, True, b'{"mode":"pull"}', 0, b"Backup mode change failed"),
        (Action.ADD_SET, False, b"{}", ERROR_SUB_ACTION, b"Adding a backup set is not authorized on this connection"),
        (
            Action.ADD_SET,
            True,
            b'{"name":"second","key_id":"00000000-0000-0000-0000-000000000001","client_id":"00000000-0000-0000-0000-000000000002"}',
            ERROR_SUB_ACTION,
            b"Invalid add-set request",
        ),
        (Action.REMOVE_SET, False, b'{"name":"first"}', ERROR_SUB_ACTION, b"Removing a backup set is not authorized on this connection"),
        (Action.REMOVE_SET, True, b'{"name":"first","client_id":"00000000-0000-0000-0000-000000000001"}', ERROR_SUB_ACTION, b"Invalid remove-set request"),
        (Action.REMOVE_SET, True, b'{"name":""}', ERROR_SUB_ACTION, b"Invalid remove-set request"),
        (Action.REMOVE_REPO, False, b"", ERROR_SUB_ACTION, b"Removing the repository is not authorized on this connection"),
        (Action.LIST, False, b"{}", ERROR_SUB_ACTION, b"Listing snapshots is not authorized on this connection"),
        (Action.LIST, True, b'{"client_id":"00000000-0000-0000-0000-000000000001"}', ERROR_SUB_ACTION, b"Invalid list request"),
        (Action.LIST, True, b"[]", ERROR_SUB_ACTION, b"Invalid list request"),
        (Action.LIST, True, b'{"newest":null}', ERROR_SUB_ACTION, b"Invalid list request"),
        (Action.GET_PROTECTED_KEY, False, bytes(CLIENT_ID_BYTES), ERROR_SUB_ACTION, b"Retrieving a protected key is not authorized on this connection"),
    ],
)
def test_socket_rejects_unauthorized_or_invalid_repository_requests(tmp_path: Path, action: Action, authenticated: bool, payload: bytes, response_sub_action: int, error: bytes) -> None:
    path = tmp_path / "server.sock"
    facade = Mock(spec=ServerFacade)
    identify = FrameHeader(PROTOCOL_VERSION, Action.INIT, InitSubAction.IDENTIFY, 0, CLIENT_ID_BYTES)
    request = FrameHeader(PROTOCOL_VERSION, action, 0, 42, len(payload))

    async def check() -> None:
        async with open_unix_socket(path, facade=facade):
            reader, writer = await asyncio.open_unix_connection(str(path))
            try:
                if authenticated:
                    writer.write(identify.to_bytes() + uuid4().bytes)
                writer.write(request.to_bytes() + payload)
                await writer.drain()
                response = await asyncio.wait_for(FrameHeader.read_from(reader), timeout=2)
                assert response == FrameHeader(PROTOCOL_VERSION, action, response_sub_action, 42, len(error))
                assert await asyncio.wait_for(reader.readexactly(response.payload_length), timeout=2) == error
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(check())
    facade.set_mode.assert_not_called()
    facade.add_backup_set.assert_not_called()
    facade.remove_backup_set.assert_not_called()
    facade.remove_repository.assert_not_called()
    facade.list.assert_not_called()
    facade.get_protected_key.assert_not_called()


def test_socket_shutdown_closes_idle_connection(tmp_path: Path) -> None:
    path = tmp_path / "server.sock"

    async def check() -> None:
        async with open_unix_socket(path):
            reader, writer = await asyncio.open_unix_connection(str(path))
        try:
            assert await reader.read(1) == b""
        finally:
            writer.close()
            await writer.wait_closed()

    asyncio.run(asyncio.wait_for(check(), timeout=2))


def test_socket_preserves_active_listener(tmp_path: Path) -> None:
    path = tmp_path / "server.sock"

    async def check() -> None:
        async with open_unix_socket(path):
            inode = path.stat().st_ino
            with pytest.raises(OSError) as error:
                async with open_unix_socket(path):
                    pytest.fail("A second listener opened the same socket path")
            assert error.value.errno == errno.EADDRINUSE
            assert path.stat().st_ino == inode

    asyncio.run(check())


def test_socket_replaces_stale_file(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "server.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
        stale.bind(str(path))

    async def check() -> None:
        async with open_unix_socket(path):
            assert path.is_socket()
        assert not path.exists()

    asyncio.run(check())
    assert caplog.record_tuples == [("p8472backup", logging.WARNING, f"Removed stale Unix socket path={path}")]


def test_socket_preserves_regular_file(tmp_path: Path) -> None:
    path = tmp_path / "server.sock"
    path.write_bytes(b"regular file")

    async def check() -> None:
        with pytest.raises(FileExistsError, match="occupied by another file"):
            async with open_unix_socket(path):
                pytest.fail("A listener replaced a regular file")
        assert path.read_bytes() == b"regular file"

    asyncio.run(check())


def test_socket_cleanup_keeps_replacement(tmp_path: Path) -> None:
    path = tmp_path / "server.sock"

    async def check() -> None:
        async with open_unix_socket(path):
            path.rename(tmp_path / "original.sock")
            path.write_bytes(b"replacement")
        assert path.read_bytes() == b"replacement"

    asyncio.run(check())


def test_socket_requires_private_parent(tmp_path: Path) -> None:
    directory = tmp_path / "shared"
    directory.mkdir()
    directory.chmod(directory.stat().st_mode | stat.S_IWGRP)
    path = directory / "server.sock"

    async def check() -> None:
        with pytest.raises(PermissionError, match="owned and writable only by the server user"):
            async with open_unix_socket(path):
                pytest.fail("A listener opened in a group-writable directory")
        assert not path.exists()

    asyncio.run(check())
