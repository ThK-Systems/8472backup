import asyncio
import errno
import json
import logging
import socket
import stat
from contextlib import closing
from io import BytesIO
from pathlib import Path
from struct import pack
from unittest.mock import DEFAULT, AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from p8472backup.archive.objects import OBJECT_ID_SIZE
from p8472backup.protocol.header import CLIENT_ID_BYTES, ERROR_SUB_ACTION, MOUNT_CURSOR_BYTES, PROTOCOL_VERSION, UUID_BYTES, Action, CheckSubAction, FrameHeader, InitSubAction, MountSubAction
from p8472backup.server import unix_socket
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.snapshot_reader import SnapshotReader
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
        pytest.param(3, 1, 0, 0, "VERSION", "Unsupported protocol version 3", id="previous-protocol-version"),
        pytest.param(PROTOCOL_VERSION, 99, 0, 0, "UNKNOWN(99)", "Unsupported action 99", id="action"),
        pytest.param(PROTOCOL_VERSION, 1, 1, 0, "VERSION", "Invalid version request header", id="removed-maintenance-probe"),
        pytest.param(PROTOCOL_VERSION, 1, 0, 2**63, "VERSION", "Invalid version request header", id="payload"),
        pytest.param(PROTOCOL_VERSION, 3, 0, 0, "UNKNOWN(3)", "Unsupported action 3", id="removed-set-mode"),
        pytest.param(PROTOCOL_VERSION, 5, 0, 0, "REMOVE_SET", "Invalid remove-set request header", id="remove-set-payload"),
        pytest.param(PROTOCOL_VERSION, 6, 0, 1, "REMOVE_REPO", "Invalid remove-repo request header", id="remove-repo-payload"),
        pytest.param(PROTOCOL_VERSION, 7, 0, 4097, "LIST", "Invalid list request header", id="list-payload"),
        pytest.param(PROTOCOL_VERSION, Action.GET_PROTECTED_KEY, 0, 0, "GET_PROTECTED_KEY", "Invalid protected key request header", id="protected-key-payload"),
        pytest.param(PROTOCOL_VERSION, Action.INIT, InitSubAction.REGISTER, 0, "INIT", "Invalid init request header", id="init-payload"),
        pytest.param(PROTOCOL_VERSION, Action.INIT, 99, 0, "INIT", "Invalid init sub-action", id="init-sub-action"),
        pytest.param(PROTOCOL_VERSION, Action.CHECK, CheckSubAction.REPOSITORY, 1, "CHECK", "Invalid check request header", id="check-payload"),
        pytest.param(PROTOCOL_VERSION, Action.CHECK, CheckSubAction.SNAPSHOTS, 4097, "CHECK", "Invalid check request header", id="check-limit-length"),
        pytest.param(PROTOCOL_VERSION, Action.SNAPSHOT_INFO, 0, UUID_BYTES, "SNAPSHOT_INFO", "Invalid snapshot-info request header", id="snapshot-info-payload"),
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
    ("action", "authenticated", "payload", "response_sub_action", "error"),
    [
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
        (Action.LIST, True, b'{"name":" "}', ERROR_SUB_ACTION, b"Invalid list request"),
        (Action.ADD_SET, True, b'{"name":42,"key_id":"00000000-0000-0000-0000-000000000001"}', ERROR_SUB_ACTION, b"Invalid add-set request"),
        (Action.ADD_SET, True, b'{"name":"docs","key_id":"00000000-0000-0000-0000-000000000001","set_id":42,"protected_key":{}}', ERROR_SUB_ACTION, b"Invalid add-set request"),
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
    facade.add_backup_set.assert_not_called()
    facade.remove_backup_set.assert_not_called()
    facade.remove_repository.assert_not_called()
    facade.list.assert_not_called()
    facade.get_protected_key.assert_not_called()


@pytest.mark.parametrize(
    ("fields", "message"),
    (
        ({"extra": None}, "Invalid init request"),
        ({"client_id": None}, "Invalid init request"),
        ({"backup_sets": {"00000000-0000-0000-0000-000000000002": None}}, "Invalid backup set in init request"),
        ({"backup_sets": {"00000000-0000-0000-0000-000000000002": {"key_id": "00000000-0000-0000-0000-000000000003", "name": 1}}}, "Invalid backup set in init request"),
        (
            {"backup_sets": dict.fromkeys(("00000000-0000-0000-0000-000000000002", "00000000000000000000000000000002"), {"key_id": "00000000-0000-0000-0000-000000000003", "name": "docs"})},
            "Duplicate backup set ID",
        ),
        ({"protected_keys": []}, "Invalid protected keys in init request"),
    ),
)
def test_repository_registration_rejects_invalid_records_before_writing(fields: dict[str, object], message: str, caplog: pytest.LogCaptureFixture) -> None:
    client_id = UUID(int=1)
    facade = Mock(spec=ServerFacade)
    payload = {"client_id": str(client_id), "backup_sets": {}, "protected_keys": {}} | fields
    assert unix_socket._init_repository(facade, json.dumps(payload).encode(), client_id) == b"Repository initialization failed"
    facade.init_repository.assert_not_called()
    assert caplog.messages == [f"Init request failed reason=ValueError detail={message!r}"]


@pytest.mark.parametrize(
    ("action", "sub_action", "payload", "response_sub_action"),
    ((Action.INIT, InitSubAction.REGISTER, b"{}", InitSubAction.ERROR), (Action.ADD_SET, 0, b"{}", ERROR_SUB_ACTION), (Action.SNAPSHOT_INFO, 0, bytes(2 * UUID_BYTES), ERROR_SUB_ACTION)),
)
def test_repository_requests_report_unconfigured_storage(tmp_path: Path, action: Action, sub_action: int, payload: bytes, response_sub_action: int) -> None:
    async def check() -> None:
        path = tmp_path / "server.sock"
        message = b"storage.storage_root is not configured on the server"
        async with open_unix_socket(path):
            reader, writer = await asyncio.open_unix_connection(str(path))
            try:
                identity = FrameHeader(PROTOCOL_VERSION, Action.INIT, InitSubAction.IDENTIFY, 0, CLIENT_ID_BYTES)
                request = FrameHeader(PROTOCOL_VERSION, action, sub_action, 42, len(payload))
                writer.write(identity.to_bytes() + uuid4().bytes + request.to_bytes() + payload)
                await writer.drain()
                assert await FrameHeader.read_from(reader) == FrameHeader(PROTOCOL_VERSION, action, response_sub_action, 42, len(message))
                assert await reader.readexactly(len(message)) == message
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(asyncio.wait_for(check(), timeout=2))


def test_incomplete_socket_request_closes_cleanly(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def check() -> None:
        path = tmp_path / "server.sock"
        async with open_unix_socket(path):
            reader, writer = await asyncio.open_unix_connection(str(path))
            try:
                writer.write(FrameHeader(PROTOCOL_VERSION, Action.VERSION, 0, 42, 0).to_bytes()[:3])
                writer.write_eof()
                assert await reader.read() == b""
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(asyncio.wait_for(check(), timeout=2))
    assert caplog.messages == ["Incomplete Unix socket request"]


def test_mount_scan_bounds_one_interactive_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = Mock(spec=SnapshotReader, catalogue_path=tmp_path / "catalogue")
    snapshot.catalogue_path.write_bytes(bytes(8192 * OBJECT_ID_SIZE))
    # A data-only catalogue must stop at the position limit even when no metadata is returned.
    scan = Mock(return_value=(256, 0))
    monkeypatch.setattr("p8472backup.storage.file._index.scan_metadata", scan)
    monkeypatch.setattr(unix_socket, "monotonic", lambda: 0)
    request = FrameHeader(PROTOCOL_VERSION, Action.MOUNT, MountSubAction.METADATA_SCAN, 42, 2 * UUID_BYTES + MOUNT_CURSOR_BYTES)
    stream, _, length = unix_socket._mount_scan(snapshot, request, 0)
    with stream:
        stream.seek(length - MOUNT_CURSOR_BYTES)
        assert int.from_bytes(stream.read()) == 4096
    assert scan.call_args.args[-2] == 2 * 1024**2


@pytest.mark.parametrize("during_key_read", (False, True))
def test_mount_cancellation_waits_for_the_reader_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_key_read: bool) -> None:
    client_id, set_id = uuid4(), uuid4()
    scope = set_id.bytes + uuid4().bytes
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    snapshot = Mock(spec=SnapshotReader)
    monkeypatch.setattr(facade, "mount", Mock(return_value=closing(snapshot)))

    async def check() -> None:
        loop = asyncio.get_running_loop()
        started, resume = asyncio.Event(), asyncio.Event()

        def block(*args: object) -> object:
            loop.call_soon_threadsafe(started.set)
            asyncio.run_coroutine_threadsafe(resume.wait(), loop).result(timeout=5)
            return DEFAULT

        reader = asyncio.StreamReader()
        reader.feed_data(scope)
        writer = Mock(spec=asyncio.StreamWriter)
        request = FrameHeader(PROTOCOL_VERSION, Action.MOUNT, MountSubAction.ROOT, 1, len(scope))
        with BytesIO(b"data") as stream:
            if during_key_read:
                reader.feed_data(FrameHeader(PROTOCOL_VERSION, Action.GET_PROTECTED_KEY, 0, 2, UUID_BYTES).to_bytes() + set_id.bytes)
                monkeypatch.setattr(unix_socket, "_mount_response", Mock(return_value=b""))
                snapshot.get_protected_key.side_effect = block
                snapshot.get_protected_key.return_value.to_record.return_value = {}
            else:
                monkeypatch.setattr(unix_socket, "_mount_response", Mock(side_effect=block, return_value=[(b"", stream, 0, 4)]))
            task = asyncio.create_task(unix_socket._serve_mount(reader, writer, request, facade, client_id))
            await asyncio.wait_for(started.wait(), 3)
            task.cancel()
            await asyncio.sleep(0)
            snapshot.close.assert_not_called()
            resume.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            snapshot.close.assert_called_once_with()
            assert not facade.active_mounts
            if not during_key_read:
                assert stream.closed

    asyncio.run(check())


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


def test_socket_start_failure_releases_bound_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "server.sock"

    async def check() -> None:
        with monkeypatch.context() as startup:
            startup.setattr(asyncio, "start_unix_server", AsyncMock(side_effect=OSError(errno.EIO, "Could not start listener")))
            with pytest.raises(OSError, match="Could not start listener"):
                async with open_unix_socket(path):
                    pytest.fail("The listener reported successful startup")
        assert not path.exists()
        async with open_unix_socket(path):
            assert path.is_socket()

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
