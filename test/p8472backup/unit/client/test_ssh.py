import asyncio
from base64 import b64encode
from pathlib import Path
from struct import pack
from unittest.mock import patch

import pytest

from p8472backup.client import ssh


_COMMAND = ["ssh", "-o", "StrictHostKeyChecking=yes"]
_BLOB = b64encode(pack("!I", 11) + b"ssh-ed25519" + pack("!I", 32) + bytes(range(32)))
_KEY = b"ssh-ed25519 " + _BLOB
_UNKNOWN = b"No ED25519 host key is known for backup.example.net and you have requested strict checking.\nHost key verification failed.\n"
_HOST_CHANGED = b"WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!\nHost key verification failed.\n"
_VERIFIED = b"debug1: Server host key: ssh-ed25519 " + ssh._fingerprint(_BLOB).encode() + b"\ndebug1: SSH2_MSG_SERVICE_ACCEPT received\n"


@pytest.mark.parametrize("ip", ("127.0.0.1", "192.0.2.42"))
def test_unknown_host_enrolls_only_the_verified_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ip: str) -> None:
    system_key = tmp_path / "system.pub"
    system_key.write_bytes(_KEY + b" system\n")
    monkeypatch.setattr(ssh, "_LOCAL_HOST_PUBLIC_KEY", system_key)
    store = tmp_path / "client.known_hosts"
    fingerprint = None if ip == "127.0.0.1" else ssh._fingerprint(_BLOB)
    scan = b"untrusted.example.net ssh-ed25519 YWJj\nbackup.example.net " + _KEY + b"\n"

    with patch.object(ssh, "_command_output", side_effect=[(255, b"", _UNKNOWN), (0, b"port 2222\n", b""), (0, scan, b""), (255, b"", _VERIFIED)]) as run:
        command, _ = asyncio.run(ssh._verify_host_key(_COMMAND, "backup.example.net", "backup.example.net", ip, store, fingerprint))

    assert store.read_bytes() == b"backup.example.net " + _KEY + b"\n"
    assert command == [*_COMMAND, "-o", f'UserKnownHostsFile="{store}"']
    assert run.await_args_list[2].args == ("ssh-keyscan", "-T", "5", "-p", "2222", "--", ip)


def test_unknown_host_rejects_mismatching_key(tmp_path: Path) -> None:
    store = tmp_path / "client.known_hosts"
    with patch.object(ssh, "_command_output", side_effect=[(255, b"", _UNKNOWN), (0, b"port 22\n", b""), (0, b"backup.example.net ssh-ed25519 YWJj\n", b"")]):
        with pytest.raises(ValueError, match="did not present a host key matching"):
            asyncio.run(ssh._verify_host_key(_COMMAND, "backup.example.net", "backup.example.net", "192.0.2.42", store, ssh._fingerprint(_BLOB)))
    assert not store.exists()


def test_changed_host_key_is_not_enrolled(tmp_path: Path) -> None:
    store = tmp_path / "client.known_hosts"
    original = b"backup.example.net " + _KEY + b"\n"
    store.write_bytes(original)

    with patch.object(ssh, "_command_output", return_value=(255, b"", _HOST_CHANGED)) as run:
        with pytest.raises(ValueError, match="SSH host verification failed"):
            asyncio.run(ssh._verify_host_key(_COMMAND, "backup.example.net", "backup.example.net", "192.0.2.42", store, None))

    run.assert_awaited_once()
    assert store.read_bytes() == original
