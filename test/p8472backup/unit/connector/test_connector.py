import asyncio
import logging
import os
import socket
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from p8472backup.common.log import Log
from p8472backup.connector import main
from p8472backup.protocol.header import NO_SUB_ACTION, PROTOCOL_VERSION, Action, FrameHeader
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.unix_socket import open_unix_socket


def test_connector_ignores_server_log_mode_and_preserves_protocol_stdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]) -> None:
    monkeypatch.setenv("P8472BACKUP_ENV", "invalid")
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(Log, "_logger", logging.Logger("test-connector"))
    (tmp_path / "server.toml").write_text('[socket]\nsocket_path = "custom.sock"\n', encoding="utf-8")

    async def relay(path: Path, _stdin: int, stdout: int, _client_id: UUID | None) -> None:
        assert path == tmp_path / "custom.sock"
        Log.info("Connector ready")
        os.write(stdout, b"\x00\x01\xff")

    monkeypatch.setattr(main, "_relay", relay)
    with Path(os.devnull).open() as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        main.main([])

    output = capfdbinary.readouterr()
    assert output.out == b"\x00\x01\xff"
    assert output.err == b"INFO Connector ready\n"


@asynccontextmanager
async def _connector(path: Path, *, client_id: UUID | None = None, ssh_connection: str | None = None) -> AsyncGenerator[asyncio.subprocess.Process]:
    (path.parent / "server.toml").write_text(f'[socket]\nsocket_path = "{path.name}"\n', encoding="utf-8")
    env = os.environ | {"PYTHONPATH": str(Path(main.__file__).resolve().parents[2]), "P8472BACKUP_CONFIG_DIR": str(path.parent)}
    if ssh_connection is None:
        env.pop("SSH_CONNECTION", None)
    else:
        env["SSH_CONNECTION"] = ssh_connection
    identity = (str(client_id),) if client_id is not None else ()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "p8472backup.connector.main",
        *identity,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate(b"")


@pytest.mark.parametrize(
    ("client_id", "ssh_connection", "logged_ip"),
    [
        (UUID(int=1), "203.0.113.24 45678 192.0.2.1 22", "203.0.113.24"),
        (UUID(int=1), "2001:0DB8::42 45678 ::1 22", "2001:db8::42"),
        (UUID(int=1), None, None),
        (None, "203.0.113.24 45678 192.0.2.1 22", None),
    ],
)
def test_connector_logs_ssh_peer_with_request(tmp_path: Path, caplog: pytest.LogCaptureFixture, client_id: UUID | None, ssh_connection: str | None, logged_ip: str | None) -> None:
    path = tmp_path / "server.sock"
    request = FrameHeader(PROTOCOL_VERSION, Action.VERSION, NO_SUB_ACTION, 42, 0)
    caplog.set_level(logging.INFO, logger="p8472backup")

    async def check() -> None:
        async with open_unix_socket(path), _connector(path, client_id=client_id, ssh_connection=ssh_connection) as process:
            stdout, stderr = await asyncio.wait_for(process.communicate(request.to_bytes()), timeout=5)
            assert process.returncode == 0
            version = ServerFacade.version().encode("utf-8")
            assert stdout == replace(request, payload_length=len(version)).to_bytes() + version
            assert stderr == b""

    asyncio.run(check())
    suffix = f" client_ip={logged_ip}" if logged_ip is not None else ""
    assert caplog.messages == [f"Unix socket request protocol_version={PROTOCOL_VERSION} action=VERSION request_id=42{suffix}"]


def test_connector_rejects_malformed_ssh_connection(tmp_path: Path) -> None:
    async def check() -> None:
        async with _connector(tmp_path / "missing.sock", client_id=UUID(int=1), ssh_connection="unexpected") as process:
            stdout, stderr = await asyncio.wait_for(process.communicate(b""), timeout=5)
            assert process.returncode == 1
            assert stdout == b""
            assert stderr == b"ERROR Connector stopped: Invalid SSH_CONNECTION\n"

    asyncio.run(check())


def test_connector_relays_binary_streams_and_preserves_input_eof(tmp_path: Path) -> None:
    path = tmp_path / "server.sock"
    greeting = bytes(range(255, -1, -1)) * 4096
    request = bytes(range(256)) * 4096

    async def exchange(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            writer.write(greeting)
            await writer.drain()
            # Wait for the connector's half-close before sending a response.
            writer.write(await reader.read())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def check() -> None:
        async with await asyncio.start_unix_server(exchange, str(path)), _connector(path) as process:
            stdout, stderr = await asyncio.wait_for(process.communicate(request), timeout=5)
            assert process.returncode == 0
            assert stdout == greeting + request
            assert stderr == b""

    asyncio.run(check())


def test_connector_exits_when_server_closes_first(tmp_path: Path) -> None:
    path = tmp_path / "server.sock"

    def disconnect(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    async def check() -> None:
        async with await asyncio.start_unix_server(disconnect, str(path)), _connector(path) as process:
            # Keep stdin open while the server closes the socket.
            assert await asyncio.wait_for(process.wait(), timeout=5) == 0
            assert process.stdout is not None and await process.stdout.read() == b""
            assert process.stderr is not None and await process.stderr.read() == b""

    asyncio.run(check())


@pytest.mark.parametrize("stale", (False, True))
def test_connector_logs_connection_failure_to_stderr(tmp_path: Path, stale: bool) -> None:
    path = tmp_path / "server.sock"
    if stale:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))

    async def check() -> None:
        async with _connector(path) as process:
            stdout, stderr = await asyncio.wait_for(process.communicate(b""), timeout=5)
            assert process.returncode == 1
            assert stdout == b""
            assert stderr == f"ERROR Connector stopped: Backup server is not listening on {path}. Check that 8472backupd is running.\n".encode()

    asyncio.run(check())
