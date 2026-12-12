import asyncio
from base64 import b64encode
from pathlib import Path
from socket import getfqdn
from stat import S_IMODE
from struct import pack
from unittest.mock import patch
from uuid import UUID

import pytest

from p8472backup.client import ssh
from p8472backup.client.state import BackupMode, ClientState
from p8472backup.common.error import InconsistentStateError
from p8472backup.common.ssh_keys import CLIENT_SSH_IDENTITY, SERVER_SSH_IDENTITY, ensure_ssh_key_pair, known_host_entries, normalize_public_key


_COMMAND = ["ssh", "-o", "StrictHostKeyChecking=yes"]
_BLOB = b64encode(pack("!I", 11) + b"ssh-ed25519" + pack("!I", 32) + bytes(range(32)))
_KEY = b"ssh-ed25519 " + _BLOB
_FINGERPRINT = ssh._fingerprint(_BLOB)
_HOST_KEY = b"debug1: Server host key: ssh-ed25519 " + _FINGERPRINT.encode() + b"\r\n"
_UNKNOWN = _HOST_KEY + b"No ED25519 host key is known for backup.example.net and you have requested strict checking.\nHost key verification failed.\n"
_HOST_CHANGED = b"WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!\nHost key verification failed.\n"
_VERIFIED = _HOST_KEY + b"debug1: SSH2_MSG_SERVICE_ACCEPT received\n"


def test_unknown_loopback_host_enrolls_only_the_verified_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    system_key = tmp_path / "system.pub"
    system_key.write_bytes(_KEY + b" system\n")
    monkeypatch.setattr(ssh, "_LOCAL_HOST_PUBLIC_KEY", system_key)
    store = tmp_path / "client.known_hosts"
    scan = b"untrusted.example.net ssh-ed25519 YWJj\nbackup.example.net " + _KEY + b"\n"

    with patch.object(ssh, "_command_output", side_effect=[(255, b"", _UNKNOWN), (0, b"port 2222\n", b""), (0, scan, b""), (255, b"", _VERIFIED)]) as run:
        command, _ = asyncio.run(ssh._verify_host_key(_COMMAND, "backup.example.net", "backup.example.net", "127.0.0.1", store))

    assert store.read_bytes() == b"backup.example.net " + _KEY + b"\n"
    assert S_IMODE(store.stat().st_mode) == 0o600
    assert command == [*_COMMAND, "-o", f'UserKnownHostsFile="{store}"']
    assert run.await_args_list[2].args == ("ssh-keyscan", "-T", "5", "-p", "2222", "--", "127.0.0.1")


def test_unknown_loopback_host_rejects_mismatching_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    system_key = tmp_path / "system.pub"
    system_key.write_bytes(_KEY + b"\n")
    monkeypatch.setattr(ssh, "_LOCAL_HOST_PUBLIC_KEY", system_key)
    store = tmp_path / "client.known_hosts"
    with patch.object(ssh, "_command_output", side_effect=[(255, b"", _UNKNOWN), (0, b"port 22\n", b""), (0, b"backup.example.net ssh-ed25519 YWJj\n", b"")]):
        with pytest.raises(ValueError, match="did not present a host key matching"):
            asyncio.run(ssh._verify_host_key(_COMMAND, "backup.example.net", "backup.example.net", "127.0.0.1", store))
    assert not store.exists()


@pytest.mark.parametrize("unattended", (False, True))
def test_unknown_remote_host_enrolls_verified_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unattended: bool) -> None:
    store = tmp_path / "known_hosts"
    monkeypatch.setenv("P8472BACKUP_SSH_HOST_FINGERPRINT", _FINGERPRINT)
    scan = b"192.0.2.42 ssh-ed25519 YWJj\n192.0.2.42 " + _KEY + b"\n"
    with (
        patch.object(ssh, "_command_output", side_effect=[(255, b"", _UNKNOWN), (0, b"port 22\n", b""), (0, scan, b""), (255, b"", _VERIFIED)]) as run,
        patch("builtins.input", return_value="yes") as prompt,
    ):
        command, _ = asyncio.run(ssh._verify_host_key(_COMMAND, "backup.example.net", "backup.example.net", "192.0.2.42", store, pin_alias="pin", unattended=unattended))

    if unattended:
        prompt.assert_not_called()
    else:
        assert _FINGERPRINT in prompt.call_args.args[0]
        assert "backup.example.net" in prompt.call_args.args[0]
        prompt.assert_called_once()
    assert store.read_bytes() == b"backup.example.net,pin " + _KEY + b"\n"
    assert command == [*_COMMAND, "-o", f'UserKnownHostsFile="{store}"']
    assert run.await_args_list[-1].args[: len(command)] == tuple(command)


@pytest.mark.parametrize("answer", ("no", EOFError()))
def test_unknown_remote_host_rejects_unconfirmed_key(tmp_path: Path, answer: str | EOFError) -> None:
    store = tmp_path / "known_hosts"
    with (
        patch.object(ssh, "_command_output", return_value=(255, b"", _UNKNOWN)) as run,
        patch("builtins.input", side_effect=[answer]),
        pytest.raises(ValueError, match="fingerprint was not confirmed"),
    ):
        asyncio.run(ssh._verify_host_key(_COMMAND, "backup.example.net", "backup.example.net", "192.0.2.42", store))

    run.assert_awaited_once()
    assert not store.exists()


def test_unknown_remote_host_rejects_missing_fingerprint(tmp_path: Path) -> None:
    store = tmp_path / "known_hosts"
    with (
        patch.object(ssh, "_command_output", return_value=(255, b"", _UNKNOWN.removeprefix(_HOST_KEY))) as run,
        patch("builtins.input") as prompt,
        pytest.raises(ValueError, match="Unable to read the SSH host key fingerprint"),
    ):
        asyncio.run(ssh._verify_host_key(_COMMAND, "backup.example.net", "backup.example.net", "192.0.2.42", store))

    run.assert_awaited_once()
    prompt.assert_not_called()
    assert not store.exists()


@pytest.mark.parametrize(
    ("fingerprint", "results", "message"),
    [
        (None, [(255, b"", _UNKNOWN)], "Set P8472BACKUP_SSH_HOST_FINGERPRINT"),
        ("invalid", [], "must contain an OpenSSH SHA256 fingerprint"),
        ("SHA256:" + "A" * 43, [(255, b"", _UNKNOWN), (0, b"port 22\n", b""), (0, b"192.0.2.42 " + _KEY + b"\n", b"")], "host key matching the trusted fingerprint"),
        ("SHA256:" + "A" * 43, [(255, b"", _VERIFIED)], "host key does not match the trusted fingerprint"),
    ],
)
def test_unattended_rejects_unverified_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fingerprint: str | None, results: list[tuple[int, bytes, bytes]], message: str) -> None:
    if fingerprint is None:
        monkeypatch.delenv("P8472BACKUP_SSH_HOST_FINGERPRINT", raising=False)
    else:
        monkeypatch.setenv("P8472BACKUP_SSH_HOST_FINGERPRINT", fingerprint)
    store = tmp_path / "known_hosts"
    with (
        patch.object(ssh, "_command_output", side_effect=results),
        patch("builtins.input", side_effect=AssertionError("Unexpected prompt")),
        pytest.raises(ValueError, match=message),
    ):
        asyncio.run(ssh._verify_host_key(_COMMAND, "backup.example.net", "backup.example.net", "192.0.2.42", store, unattended=True))

    assert not store.exists()


@pytest.mark.parametrize("unattended", (False, True))
def test_changed_host_key_is_not_enrolled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unattended: bool) -> None:
    store = tmp_path / "client.known_hosts"
    original = b"backup.example.net " + _KEY + b"\n"
    store.write_bytes(original)
    store.chmod(0o600)
    monkeypatch.setenv("P8472BACKUP_SSH_HOST_FINGERPRINT", _FINGERPRINT)

    with patch.object(ssh, "_command_output", return_value=(255, b"", _HOST_CHANGED)) as run:
        with pytest.raises(ValueError, match="SSH host verification failed"):
            asyncio.run(ssh._verify_host_key(_COMMAND, "backup.example.net", "backup.example.net", "192.0.2.42", store, unattended=unattended))

    run.assert_awaited_once()
    assert store.read_bytes() == original


def test_managed_host_key_rejects_wrong_permissions_before_ssh(tmp_path: Path) -> None:
    store = tmp_path / "client.known_hosts"
    store.write_bytes(b"backup.example.net " + _KEY + b"\n")
    store.chmod(0o664)

    with pytest.raises(PermissionError, match=r"Unsafe SSH known_hosts file: .*client\.known_hosts$"):
        known_host_entries(store, "backup.example.net")

    assert S_IMODE(store.stat().st_mode) == 0o664


@pytest.mark.parametrize(
    ("ip", "has_local_key", "results", "message"),
    [
        ("127.0.0.1", False, [(255, b"", _UNKNOWN)], "Local SSH host key unavailable"),
        ("127.0.0.1", True, [(255, b"", _UNKNOWN), (0, b"", b"")], "Unable to determine the SSH server port"),
    ],
)
def test_host_enrollment_rejects_unverified_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ip: str, has_local_key: bool, results: list[tuple[int, bytes, bytes]], message: str) -> None:
    store = tmp_path / "client.known_hosts"
    system_key = tmp_path / "system.pub"
    if has_local_key:
        system_key.write_bytes(_KEY + b"\n")
    monkeypatch.setattr(ssh, "_LOCAL_HOST_PUBLIC_KEY", system_key)
    with patch.object(ssh, "_command_output", side_effect=results), pytest.raises(ValueError, match=message):
        asyncio.run(ssh._verify_host_key(_COMMAND, "backup.example.net", "backup.example.net", ip, store))
    assert not store.exists()


@pytest.mark.parametrize("unattended", (False, True))
def test_ssh_prepares_existing_identity_with_host_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], unattended: bool) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("P8472BACKUP_SSH_HOST_FINGERPRINT", raising=False)
    state = ClientState("backup.example.net", "192.0.2.42", UUID(int=1), UUID(int=2), "", {}, BackupMode.PULL, backup_set_hashes={})
    identity, public_key = ensure_ssh_key_pair(CLIENT_SSH_IDENTITY, comment=f"8472backup-{state.client_id}@{getfqdn()}")
    with (
        patch.object(ssh, "_command_output", side_effect=[(255, b"", _VERIFIED), (0, b"user archive\n", b"")]) as run,
        patch("builtins.input", return_value="yes") as prompt,
    ):
        command = asyncio.run(ssh.prepare_ssh_connection("backup", state, unattended=unattended))
    assert "StrictHostKeyChecking=yes" in command
    assert command[-5:] == ["-i", str(identity), "--", "backup", "8472backup-connector"]
    assert run.await_count == (1 if unattended else 2)
    assert prompt.call_count == (0 if unattended else 1)
    assert capsys.readouterr().out.startswith("Add to the SERVER 'backup.example.net' archive account's authorized_keys:\n\n") == (not unattended)
    assert identity.with_suffix(".pub").read_bytes() == public_key + b"\n"
    assert S_IMODE(identity.stat().st_mode) == 0o600
    with pytest.raises(ValueError, match="Invalid SSH host key alias"):
        asyncio.run(ssh.prepare_ssh_connection("invalid name", state))


def test_ssh_requires_a_resolved_user_for_the_authorization_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    state = ClientState("backup.example.net", "192.0.2.42", UUID(int=1), UUID(int=2), "", {}, BackupMode.PULL, backup_set_hashes={})
    with (
        patch.object(ssh, "_command_output", side_effect=[(255, b"", _VERIFIED), (0, b"", b"")]),
        patch("builtins.input") as prompt,
        pytest.raises(ValueError, match="Unable to determine the SSH login user for backup.example.net"),
    ):
        asyncio.run(ssh.prepare_ssh_connection("backup.example.net", state, ssh_config=tmp_path / "ssh_config"))
    prompt.assert_not_called()


def test_ssh_aborts_when_key_installation_confirmation_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    state = ClientState("backup.example.net", "192.0.2.42", UUID(int=1), UUID(int=2), "", {}, BackupMode.PULL, backup_set_hashes={})
    with (
        patch.object(ssh, "_command_output", side_effect=[(255, b"", _VERIFIED), (0, b"user archive\n", b"")]),
        patch("builtins.input", side_effect=EOFError) as prompt,
        pytest.raises(ValueError, match="SSH key installation was not confirmed"),
    ):
        asyncio.run(ssh.prepare_ssh_connection("backup.example.net", state, ssh_config=tmp_path / "ssh_config"))

    prompt.assert_called_once_with("Has the public key been installed? [y/N] ")


def test_registered_ssh_command_reuses_managed_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    state = ClientState("backup.example.net", "192.0.2.42", UUID(int=1), UUID(int=2), "", {}, BackupMode.PUSH, backup_set_hashes={})
    identity = tmp_path / ".ssh" / CLIENT_SSH_IDENTITY
    identity.parent.mkdir(mode=0o700)
    identity.touch(mode=0o600)
    shared = identity.parent / "known_hosts"
    pin_alias = f"8472backup-server-{state.client_id}"
    shared.write_bytes(f"backup,{pin_alias} ".encode() + _KEY + b"\n")
    shared.chmod(0o600)

    command = ssh.registered_ssh_command(state, server=state.ip)

    assert command[-5:] == ["-i", str(identity), "--", "backup", "8472backup-connector"]
    assert f"HostKeyAlias={pin_alias}" in command
    assert "HostName=192.0.2.42" in command
    assert "StrictHostKeyChecking=yes" in command
    assert f'UserKnownHostsFile="{shared}"' in command
    assert ssh.registered_ssh_command(state) == command

    shared.unlink()
    command = ssh.registered_ssh_command(state, server=state.ip)
    assert "HostKeyAlias=192.0.2.42" in command
    assert command[-2:] == ["192.0.2.42", "8472backup-connector"]


@pytest.mark.parametrize("mode", (0o400, 0o640))
def test_ssh_rejects_identity_with_wrong_permissions(tmp_path: Path, mode: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    state = ClientState("backup.example.net", "192.0.2.42", UUID(int=1), UUID(int=2), "", {}, BackupMode.PULL, backup_set_hashes={})
    identity = tmp_path / ".ssh" / CLIENT_SSH_IDENTITY
    identity.parent.mkdir(mode=0o700)
    identity.touch()
    identity.chmod(mode)

    with patch.object(ssh, "_command_output", return_value=(255, b"", _VERIFIED)) as run, pytest.raises(PermissionError, match=r"mode 0600: .*8472backup-client$"):
        asyncio.run(ssh.prepare_ssh_connection("backup.example.net", state))

    run.assert_awaited_once()
    assert S_IMODE(identity.stat().st_mode) == mode


def test_key_pair_reuses_private_key_and_checks_public_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    comment = f"8472backup-{UUID(int=1)}@client.example.net"
    identity, public_key = ensure_ssh_key_pair(CLIENT_SSH_IDENTITY, comment=comment)
    public = identity.with_suffix(".pub")
    saved_identity = identity.read_bytes()
    public.unlink()

    assert ensure_ssh_key_pair(CLIENT_SSH_IDENTITY, comment=comment) == (identity, public_key)
    assert public.read_bytes() == public_key + b"\n"
    assert identity.read_bytes() == saved_identity

    new_comment = f"8472backup-{UUID(int=2)}@client.example.net"
    _, updated = ensure_ssh_key_pair(CLIENT_SSH_IDENTITY, comment=new_comment)
    assert updated == normalize_public_key(public_key) + b" " + new_comment.encode()
    assert public.read_bytes() == updated + b"\n"
    assert identity.read_bytes() == saved_identity

    _, server_key = ensure_ssh_key_pair(SERVER_SSH_IDENTITY, comment="8472backup-server@backup.example.net")
    public.write_bytes(server_key + b"\n")
    with pytest.raises(InconsistentStateError, match="does not match the private key"):
        ensure_ssh_key_pair(CLIENT_SSH_IDENTITY, comment=comment)
    assert identity.read_bytes() == saved_identity
    assert public.read_bytes() == server_key + b"\n"


def test_install_pull_key_updates_comment_in_existing_authorization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ssh.install_pull_key("backup.example.net", _KEY)
    authorized = tmp_path / ".ssh" / "authorized_keys"
    old = b"# Existing references\n" + authorized.read_bytes()
    authorized.write_bytes(old)
    authorized.chmod(0o640)

    key_with_comment = _KEY + b" 8472backup-server@backup.example.net"
    ssh.install_pull_key("backup.example.net", key_with_comment)
    ssh.install_pull_key("backup.example.net", key_with_comment)
    ssh.install_pull_key("backup.example.net", _KEY)

    assert authorized.read_bytes() == old.replace(_KEY, key_with_comment)
    assert S_IMODE(authorized.stat().st_mode) == 0o640
    with pytest.raises(ValueError, match="different entry"):
        ssh.install_pull_key("other.example.net", key_with_comment)
    assert authorized.read_bytes() == old.replace(_KEY, key_with_comment)


@pytest.mark.parametrize("data", (b"ssh-ed25519 $$$$", b"ssh-ed25519 YWJj", _KEY + b"\n" + _KEY))
def test_malformed_public_key_is_rejected(data: bytes) -> None:
    with pytest.raises(ValueError, match="public key"):
        normalize_public_key(data)
