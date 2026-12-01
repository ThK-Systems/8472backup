import asyncio
import logging
import os
import re
import sys
from contextlib import suppress
from pathlib import Path
from unittest.mock import patch

import pytest

from p8472backup.client import main as client_main
from p8472backup.server import main as server_main
from p8472backup.server.unix_socket import open_unix_socket


@pytest.fixture
def connector_environment(tmp_path: Path) -> dict[str, str]:
    connector = tmp_path / "8472backup-connector"
    socket_path = tmp_path / "server.sock"
    connector.write_text(
        f"""#!{sys.executable}
from pathlib import Path
from p8472backup.connector import main
main.DEFAULT_SOCKET_PATH = Path({str(socket_path)!r})
main.main()
""",
        encoding="utf-8",
    )
    connector.chmod(0o700)
    return os.environ | {"PATH": str(tmp_path), "PYTHONPATH": str(Path(__file__).resolve().parents[4] / "src"), "P8472BACKUP_ENV": "dev"}


async def _run_version(env: dict[str, str]) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(sys.executable, "-m", "p8472backup.client.main", "version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=5)
        assert process.returncode is not None
        return process.returncode, stdout, stderr
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()


def test_client_prints_server_version_through_connector(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(server_main, "VERSION", "0.1-test (git 1234567)")
    caplog.set_level(logging.INFO, logger="p8472backup")

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock"):
            assert await _run_version(connector_environment) == (0, b"0.1-test (git 1234567)\n", b"")

    asyncio.run(check())
    ((logger, level, message),) = caplog.record_tuples
    assert (logger, level) == ("p8472backup", logging.INFO)
    assert re.fullmatch(r"Unix socket request protocol_version=1 action=VERSION request_id=\d+", message)


def test_version_requests_generate_new_ids(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("PATH", connector_environment["PATH"])
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    caplog.set_level(logging.INFO, logger="p8472backup")

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock"):
            assert await client_main._server_version() == server_main.VERSION
            assert await client_main._server_version() == server_main.VERSION

    with patch.object(client_main, "randbits", side_effect=(42, 2**32 - 1)):
        asyncio.run(check())

    assert caplog.messages == [f"Unix socket request protocol_version=1 action=VERSION request_id={request_id}" for request_id in (42, 2**32 - 1)]


def test_client_reports_unavailable_server_once(connector_environment: dict[str, str]) -> None:
    status, stdout, stderr = asyncio.run(_run_version(connector_environment))

    assert status == 1
    assert stdout == b""
    (message,) = stderr.splitlines()
    assert message.startswith(b"ERROR Connector stopped:")
