import asyncio
from base64 import b64decode, b64encode
from pathlib import Path
from stat import S_IMODE
from struct import pack
from subprocess import CompletedProcess, TimeoutExpired
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import pytest

from p8472backup.client import ssh
from p8472backup.client.state import ClientState
from p8472backup.common import ssh_keys
from p8472backup.common.error import InconsistentStateError
from p8472backup.common.ssh_keys import CLIENT_SSH_IDENTITY, ensure_ssh_key_pair, known_host_entries, normalize_public_key


_BLOB = b64encode(pack("!I", 11) + b"ssh-ed25519" + pack("!I", 32) + bytes(range(32)))
_KEY = b"ssh-ed25519 " + _BLOB
_FINGERPRINT = ssh._fingerprint(_BLOB)
_HOST_KEY = b"debug1: Server host key: ssh-ed25519 " + _FINGERPRINT.encode() + b"\r\n"
_UNKNOWN = _HOST_KEY + b"No ED25519 host key is known for backup.example.net and you have requested strict checking.\nHost key verification failed.\n"
_HOST_CHANGED = b"WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!\nHost key verification failed.\n"
_VERIFIED = _HOST_KEY + b"debug1: SSH2_MSG_SERVICE_ACCEPT received\n"


def test_pin_preserves_unrelated_records_and_is_idempotent(tmp_path: Path) -> None:
    store = tmp_path / "known_hosts"
    original = b"other.example.net " + _KEY
    store.write_bytes(original)
    store.chmod(0o600)
    aliases = ("backup.example.net", "backup-pin")

    ssh_keys.pin_known_host(store, aliases, _KEY)
    expected = original + b"\nbackup.example.net,backup-pin " + _KEY + b"\n"
    assert store.read_bytes() == expected
    ssh_keys.pin_known_host(store, aliases, _KEY)
    assert store.read_bytes() == expected


@pytest.mark.parametrize("record", (b"@cert-authority backup-pin " + _KEY, b"backup-pin ssh-ed25519 " + b64encode(pack("!I", 11) + b"ssh-ed25519" + pack("!I", 32) + bytes(32))))
def test_pin_refuses_to_replace_existing_trust(tmp_path: Path, record: bytes) -> None:
    store = tmp_path / "known_hosts"
    store.write_bytes(record + b"\n")
    store.chmod(0o600)
    with pytest.raises(InconsistentStateError, match="differs from the pinned key"):
        ssh_keys.pin_known_host(store, ("backup-pin",), _KEY)
    assert store.read_bytes() == record + b"\n"


def test_host_keys_fail_closed_if_openssh_cannot_read_the_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = tmp_path / "known_hosts"
    original = b"backup-pin " + _KEY + b"\n"
    store.write_bytes(original)
    store.chmod(0o600)
    monkeypatch.setattr(ssh_keys, "_ssh_keygen", lambda *_: CompletedProcess([], 1, b"", b"unable to read the key file"))
    with pytest.raises(ValueError, match="Unable to read SSH host keys"):
        ssh_keys.pin_known_host(store, ("backup-pin",), _KEY)
    assert store.read_bytes() == original


@pytest.mark.parametrize(("private_exists", "message"), ((False, "Unable to generate"), (True, "Unable to read the public key")))
def test_failed_key_generation_or_read_leaves_no_public_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_exists: bool, message: str) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".ssh"
    directory.mkdir(mode=0o700)
    private = directory / CLIENT_SSH_IDENTITY
    if private_exists:
        private.write_bytes(b"test identity")
        private.chmod(0o600)
    monkeypatch.setattr(ssh_keys, "_ssh_keygen", lambda *_: CompletedProcess([], 2, b"", b"test failure"))
    with pytest.raises(ValueError, match=message):
        ensure_ssh_key_pair(CLIENT_SSH_IDENTITY, comment="test")
    assert tuple(directory.iterdir()) == ((private,) if private_exists else ())


def test_existing_public_file_without_private_identity_is_not_overwritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".ssh"
    directory.mkdir(mode=0o700)
    public = directory / f"{CLIENT_SSH_IDENTITY}.pub"
    public.write_bytes(_KEY)
    with pytest.raises(InconsistentStateError, match="exists without its private key"):
        ensure_ssh_key_pair(CLIENT_SSH_IDENTITY, comment="test")
    assert tuple(directory.iterdir()) == (public,)
    assert public.read_bytes() == _KEY


@pytest.mark.parametrize(("failure", "error", "message"), (("missing", FileNotFoundError, "ssh-keygen was not found in PATH"), ("timeout", ValueError, "ssh-keygen timed out")))
def test_host_key_lookup_reports_an_unavailable_ssh_keygen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, error: type[Exception], message: str) -> None:
    store = tmp_path / "known_hosts"
    original = b"backup-pin " + _KEY + b"\n"
    store.write_bytes(original)
    store.chmod(0o600)
    monkeypatch.setattr(ssh_keys, "which", lambda _name: "/usr/bin/ssh-keygen" if failure == "timeout" else None)
    with patch.object(ssh_keys, "run", side_effect=TimeoutExpired("ssh-keygen", 5)), pytest.raises(error, match=message):
        known_host_entries(store, "backup-pin")
    assert store.read_bytes() == original


@pytest.mark.parametrize("unsafe_directory", (True, False))
def test_identity_rejects_writable_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unsafe_directory: bool) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".ssh"
    directory.mkdir(mode=0o700)
    private = directory / CLIENT_SSH_IDENTITY
    private.write_bytes(b"test identity")
    private.chmod(0o600)
    public = private.with_suffix(".pub")
    public.write_bytes(_KEY)
    if unsafe_directory:
        directory.chmod(0o770)
    else:
        public.chmod(0o660)
    monkeypatch.setattr(ssh_keys, "_ssh_keygen", lambda *_: CompletedProcess([], 0, _KEY, b""))
    message = "SSH directory must be owned and writable only by the current user" if unsafe_directory else "Unsafe SSH public key file"
    with pytest.raises(PermissionError, match=message):
        ensure_ssh_key_pair(CLIENT_SSH_IDENTITY, comment="test", key_type="ed25519")
    assert public.read_bytes() == _KEY


@pytest.fixture
def pinned_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ClientState:
    monkeypatch.setenv("HOME", str(tmp_path))
    state = ClientState("backup.example.net", "192.0.2.42", UUID(int=1), UUID(int=2), "", {}, backup_set_hashes={})
    directory = tmp_path / ".ssh"
    directory.mkdir(mode=0o700)
    known_hosts = directory / "known_hosts"
    known_hosts.write_bytes(f"backup,8472backup-server-{state.client_id} ".encode() + _KEY + b"\n")
    known_hosts.chmod(0o600)
    return state


def test_unknown_loopback_host_enrolls_only_the_verified_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    system_key = tmp_path / "system.pub"
    system_key.write_bytes(_KEY + b" system\n")
    monkeypatch.setattr(ssh, "_LOCAL_HOST_PUBLIC_KEY", system_key)
    store = tmp_path / "client.known_hosts"
    scan = b"untrusted.example.net ssh-ed25519 YWJj\nbackup.example.net " + _KEY + b"\n"

    with patch.object(ssh, "_command_output", side_effect=[(255, b"", _UNKNOWN), (0, b"port 2222\n", b""), (0, scan, b""), (255, b"", _VERIFIED)]) as run:
        command = asyncio.run(ssh._verify_host_key("backup.example.net", "backup.example.net", "127.0.0.1", store, pin_alias="pin"))

    assert store.read_bytes() == b"backup.example.net,pin " + _KEY + b"\n"
    assert S_IMODE(store.stat().st_mode) == 0o600
    assert "HostKeyAlias=pin" in command and f'UserKnownHostsFile="{store}"' in command
    assert run.await_args_list[2].args == ("ssh-keyscan", "-t", "mldsa44-ed25519", "-T", "5", "-p", "2222", "--", "127.0.0.1")


def test_unknown_loopback_host_rejects_mismatching_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    system_key = tmp_path / "system.pub"
    system_key.write_bytes(_KEY + b"\n")
    monkeypatch.setattr(ssh, "_LOCAL_HOST_PUBLIC_KEY", system_key)
    store = tmp_path / "client.known_hosts"
    with patch.object(ssh, "_command_output", side_effect=[(255, b"", _UNKNOWN), (0, b"port 22\n", b""), (0, b"backup.example.net ssh-ed25519 YWJj\n", b"")]):
        with pytest.raises(ValueError, match="did not present a host key matching"):
            asyncio.run(ssh._verify_host_key("backup.example.net", "backup.example.net", "127.0.0.1", store, pin_alias="pin"))
    assert not store.exists()


def test_unknown_remote_host_enrolls_verified_key(tmp_path: Path) -> None:
    store = tmp_path / "known_hosts"
    scan = b"192.0.2.42 ssh-ed25519 YWJj\n192.0.2.42 " + _KEY + b"\n"
    with (
        patch.object(ssh, "_command_output", side_effect=[(255, b"", _UNKNOWN), (0, b"port 22\n", b""), (0, scan, b""), (255, b"", _VERIFIED)]) as run,
        patch("builtins.input", return_value="yes") as prompt,
    ):
        command = asyncio.run(ssh._verify_host_key("backup.example.net", "backup.example.net", "192.0.2.42", store, pin_alias="pin"))

    prompt.assert_called_once()
    assert _FINGERPRINT in prompt.call_args.args[0]
    assert "backup.example.net" in prompt.call_args.args[0]
    assert store.read_bytes() == b"backup.example.net,pin " + _KEY + b"\n"
    assert "HostKeyAlias=pin" in command and f'UserKnownHostsFile="{store}"' in command
    assert run.await_args_list[-1].args[: len(command) - 2] == tuple(command[:-2])


@pytest.mark.parametrize("answer", ("no", EOFError()))
def test_unknown_remote_host_rejects_unconfirmed_key(tmp_path: Path, answer: str | EOFError) -> None:
    store = tmp_path / "known_hosts"
    with (
        patch.object(ssh, "_command_output", return_value=(255, b"", _UNKNOWN)) as run,
        patch("builtins.input", side_effect=[answer]),
        pytest.raises(ValueError, match="fingerprint was not confirmed"),
    ):
        asyncio.run(ssh._verify_host_key("backup.example.net", "backup.example.net", "192.0.2.42", store, pin_alias="pin"))

    run.assert_awaited_once()
    assert not store.exists()


def test_unknown_remote_host_rejects_missing_fingerprint(tmp_path: Path) -> None:
    store = tmp_path / "known_hosts"
    with (
        patch.object(ssh, "_command_output", return_value=(255, b"", _UNKNOWN.removeprefix(_HOST_KEY))) as run,
        patch("builtins.input") as prompt,
        pytest.raises(ValueError, match="Unable to read the SSH host key fingerprint"),
    ):
        asyncio.run(ssh._verify_host_key("backup.example.net", "backup.example.net", "192.0.2.42", store, pin_alias="pin"))

    run.assert_awaited_once()
    prompt.assert_not_called()
    assert not store.exists()


def test_ssh_enrollment_rejects_changed_fingerprint_on_final_probe(tmp_path: Path) -> None:
    store = tmp_path / "known_hosts"
    scan = b"192.0.2.42 " + _KEY + b"\n"
    changed = _VERIFIED.replace(_FINGERPRINT.encode("ascii"), b"SHA256:" + b"A" * 43)
    with (
        patch.object(ssh, "_command_output", side_effect=[(255, b"", _VERIFIED), (0, b"port 22\n", b""), (0, scan, b""), (255, b"", changed)]),
        patch("builtins.input", side_effect=AssertionError("Unexpected prompt")),
        pytest.raises(ValueError, match="host key does not match the trusted fingerprint"),
    ):
        asyncio.run(ssh._verify_host_key("backup.example.net", "backup.example.net", "192.0.2.42", store, pin_alias="pin"))

    assert store.read_bytes() == b"backup.example.net,pin " + _KEY + b"\n"


def test_changed_host_key_is_not_enrolled(tmp_path: Path) -> None:
    store = tmp_path / "client.known_hosts"
    original = b"backup.example.net " + _KEY + b"\n"
    store.write_bytes(original)
    store.chmod(0o600)

    with patch.object(ssh, "_command_output", return_value=(255, b"", _HOST_CHANGED)) as run:
        with pytest.raises(ValueError, match="SSH host verification failed"):
            asyncio.run(ssh._verify_host_key("backup.example.net", "backup.example.net", "192.0.2.42", store, pin_alias="pin"))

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
        asyncio.run(ssh._verify_host_key("backup.example.net", "backup.example.net", ip, store, pin_alias="pin"))
    assert not store.exists()


@pytest.mark.parametrize("local_user", ("alice", None), ids=("named-user", "numeric-uid"))
def test_ssh_prepares_existing_identity_with_host_verification(pinned_state: ClientState, capsys: pytest.CaptureFixture[str], local_user: str | None) -> None:
    identity, public_key = ensure_ssh_key_pair(CLIENT_SSH_IDENTITY, comment="previous comment")
    private = identity.read_bytes()
    with (
        patch.object(ssh, "geteuid", return_value=1250),
        patch.object(ssh, "getpwuid", side_effect=[SimpleNamespace(pw_name=local_user) if local_user is not None else KeyError(1250)]) as lookup,
        patch.object(ssh, "getfqdn", return_value="client.example.net"),
        patch.object(ssh, "_command_output", side_effect=[(255, b"", _VERIFIED), (0, b"user _8472backup\n", b"")]) as run,
        patch("builtins.input", return_value="yes") as prompt,
    ):
        server, command = asyncio.run(ssh.verify_ssh_host("backup", pinned_state))
        command = asyncio.run(ssh.prepare_ssh_connection(server, pinned_state, command))
    assert "StrictHostKeyChecking=yes" in command
    assert "KexAlgorithms=mlkem768x25519-sha256" in command
    assert "HostKeyAlgorithms=ssh-mldsa44-ed25519" in command
    assert "PubkeyAcceptedAlgorithms=ssh-mldsa44-ed25519" in command
    assert "PreferredAuthentications=publickey" in command
    assert identity.name == "id_8472backup-client"
    assert command[:3] == ["ssh", "-l", "_8472backup"]
    assert command[-5:] == ["-i", str(identity), "--", "backup", "8472backup-connector"]
    lookup.assert_called_once_with(1250)
    assert run.await_count == 2
    prompt.assert_called_once()
    expected = normalize_public_key(public_key) + f" {local_user or '1250'}-8472backup@client.example.net".encode()
    assert capsys.readouterr().out.splitlines() == [
        "",
        "Add to the SERVER 'backup.example.net' _8472backup account's authorized_keys:",
        "",
        f'restrict,command="8472backup-connector {pinned_state.client_id}" {expected.decode()}',
        "",
    ]
    assert identity.with_suffix(".pub").read_bytes() == expected + b"\n"
    assert identity.read_bytes() == private
    assert S_IMODE(identity.stat().st_mode) == 0o600


def test_ssh_requires_a_resolved_user_for_the_authorization_prompt(tmp_path: Path, pinned_state: ClientState) -> None:
    with (
        patch.object(ssh, "_command_output", side_effect=[(255, b"", _VERIFIED), (0, b"", b"")]),
        patch("builtins.input") as prompt,
        pytest.raises(ValueError, match="Unable to determine the SSH login user for backup.example.net"),
    ):
        config = tmp_path / "ssh_config"
        server, command = asyncio.run(ssh.verify_ssh_host("backup.example.net", pinned_state, ssh_config=config))
        asyncio.run(ssh.prepare_ssh_connection(server, pinned_state, command, ssh_config=config))
    prompt.assert_not_called()


def test_managed_ssh_refuses_an_existing_classical_identity(pinned_state: ClientState) -> None:
    identity, public_key = ensure_ssh_key_pair(CLIENT_SSH_IDENTITY, comment="old key", key_type="ed25519")
    with pytest.raises(ValueError, match="must use mldsa44-ed25519"):
        asyncio.run(ssh.prepare_ssh_connection("backup", pinned_state, ["ssh"]))
    assert identity.with_suffix(".pub").read_bytes() == public_key + b"\n"


def test_ssh_aborts_when_key_installation_confirmation_ends(tmp_path: Path, pinned_state: ClientState) -> None:
    with (
        patch.object(ssh, "_command_output", side_effect=[(255, b"", _VERIFIED), (0, b"user _8472backup\n", b"")]),
        patch("builtins.input", side_effect=EOFError) as prompt,
        pytest.raises(ValueError, match="SSH key installation was not confirmed"),
    ):
        config = tmp_path / "ssh_config"
        server, command = asyncio.run(ssh.verify_ssh_host("backup.example.net", pinned_state, ssh_config=config))
        asyncio.run(ssh.prepare_ssh_connection(server, pinned_state, command, ssh_config=config))

    prompt.assert_called_once_with("Has the public key been installed? [y/N] ")


def test_registered_ssh_command_reuses_managed_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    state = ClientState("backup.example.net", "192.0.2.42", UUID(int=1), UUID(int=2), "", {}, backup_set_hashes={})
    identity = tmp_path / ".ssh" / CLIENT_SSH_IDENTITY
    identity.parent.mkdir(mode=0o700)
    identity.touch(mode=0o600)
    shared = identity.parent / "known_hosts"
    pin_alias = f"8472backup-server-{state.client_id}"
    other_blob = b64encode(b64decode(_BLOB)[:-1] + b"\x00")
    shared.write_bytes(f"backup,{pin_alias} ".encode() + _KEY + b"\nbackup.example.net ssh-ed25519 " + other_blob + b"\n")
    shared.chmod(0o600)

    command = ssh.registered_ssh_command(state, server=state.ip)

    assert command[-5:] == ["-i", str(identity), "--", "backup", "8472backup-connector"]
    assert f"HostKeyAlias={pin_alias}" in command
    assert "HostName=192.0.2.42" in command
    assert "StrictHostKeyChecking=yes" in command
    assert f'UserKnownHostsFile="{shared}"' in command
    assert {"GlobalKnownHostsFile=none", "KnownHostsCommand=none", "VerifyHostKeyDNS=no"} <= set(command)
    assert ssh.registered_ssh_command(state) == command

    with shared.open("ab") as stream:
        stream.write(b"8472backup-server-* ssh-ed25519 " + other_blob + b"\n")
    with pytest.raises(ValueError, match="Conflicting SSH host keys"):
        ssh.registered_ssh_command(state)

    shared.unlink()
    with pytest.raises(ValueError, match="No pinned SSH host key"):
        ssh.registered_ssh_command(state, server=state.ip)


def test_registered_ssh_command_rejects_uuid_pin_without_destination(tmp_path: Path, pinned_state: ClientState) -> None:
    store = tmp_path / ".ssh" / "known_hosts"
    pin_alias = f"8472backup-server-{pinned_state.client_id}"
    store.write_bytes(pin_alias.encode() + b" " + _KEY + b"\nbackup.example.net " + _KEY + b"\n")

    with patch.object(ssh, "run") as run, pytest.raises(ValueError, match=f"No valid pinned SSH host key for {pin_alias}"):
        ssh.registered_ssh_command(pinned_state)

    run.assert_not_called()


@pytest.mark.parametrize(("port", "endpoint"), ((22, "backup.example.net"), (2222, "[backup.example.net]:2222")))
def test_registered_ssh_command_uses_endpoint_pin(tmp_path: Path, pinned_state: ClientState, port: int, endpoint: str) -> None:
    store = tmp_path / ".ssh" / "known_hosts"
    store.write_bytes(endpoint.encode() + b" " + _KEY + b"\n")
    config = tmp_path / "ssh_config"
    config.write_text(f"Host backup.example.net\n    Port {port}\n", encoding="utf-8")

    command = ssh.registered_ssh_command(pinned_state, server=pinned_state.ip, ssh_config=config)

    assert f"HostKeyAlias={endpoint}" in command
    assert f"Port={port}" in command
    assert command[-3:] == ["--", "backup.example.net", "8472backup-connector"]
    assert "StrictHostKeyChecking=yes" in command
    assert f'UserKnownHostsFile="{store}"' in command
    assert {"GlobalKnownHostsFile=none", "KnownHostsCommand=none", "VerifyHostKeyDNS=no"} <= set(command)


@pytest.mark.parametrize(
    "result",
    (
        pytest.param(TimeoutExpired("ssh -G", 5), id="timeout"),
        pytest.param(CompletedProcess("ssh -G", 0, b"hostname backup.example.net\n", b""), id="missing-port"),
    ),
)
def test_registered_ssh_command_requires_a_resolved_port(tmp_path: Path, pinned_state: ClientState, result: CompletedProcess[bytes] | TimeoutExpired) -> None:
    store = tmp_path / ".ssh" / "known_hosts"
    store.write_bytes(b"backup.example.net " + _KEY + b"\n")

    with patch.object(ssh, "run", side_effect=[result]) as run, pytest.raises(ValueError, match="Unable to determine the SSH server port"):
        ssh.registered_ssh_command(pinned_state)

    run.assert_called_once()
    assert run.call_args.args[0][-3:] == ["-G", "--", "backup.example.net"]


@pytest.mark.parametrize(("name", "port", "message"), (("backup.example.net", 2222, "No pinned SSH host key"), ("*.example.net", 22, "Conflicting SSH host keys")))
def test_registered_ssh_command_requires_an_exact_endpoint_pin(tmp_path: Path, pinned_state: ClientState, name: str, port: int, message: str) -> None:
    store = tmp_path / ".ssh" / "known_hosts"
    store.write_bytes(name.encode() + b" " + _KEY + b"\n")
    config = tmp_path / "ssh_config"
    config.write_text(f"Host backup.example.net\n    Port {port}\n", encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        ssh.registered_ssh_command(pinned_state, ssh_config=config)


def test_existing_endpoint_pin_rejects_a_changed_host_key(tmp_path: Path, pinned_state: ClientState) -> None:
    store = tmp_path / ".ssh" / "known_hosts"
    original = b"[backup.example.net]:2222 " + _KEY + b"\n"
    store.write_bytes(original)
    config = tmp_path / "ssh_config"
    config.write_text("Host backup.example.net\n    Port 2222\n", encoding="utf-8")

    with patch.object(ssh, "_command_output", return_value=(255, b"", _HOST_CHANGED)) as run, pytest.raises(ValueError, match="SSH host verification failed"):
        asyncio.run(ssh.verify_ssh_host("backup.example.net", pinned_state, ssh_config=config))

    run.assert_awaited_once()
    assert f'UserKnownHostsFile="{store}"' in run.call_args.args
    assert store.read_bytes() == original


def test_enrollment_preserves_an_alternate_ssh_destination(tmp_path: Path, pinned_state: ClientState) -> None:
    store = tmp_path / ".ssh" / "known_hosts"
    store.unlink()
    scan = b"192.0.2.42 " + _KEY + b"\n"
    pin_alias = f"8472backup-server-{pinned_state.client_id}"

    with patch.object(ssh, "_command_output", side_effect=[(255, b"", _VERIFIED), (0, b"port 2222\n", b""), (0, scan, b""), (255, b"", _VERIFIED)]):
        server, command = asyncio.run(ssh.verify_ssh_host("backup", pinned_state))

    assert server == "backup"
    assert f"HostKeyAlias={pin_alias}" in command
    assert store.read_bytes() == f"backup,{pin_alias} ".encode() + _KEY + b"\n"
    assert ssh.registered_ssh_command(pinned_state)[-3:] == ["--", "backup", "8472backup-connector"]


@pytest.mark.parametrize("mode", (0o400, 0o640))
def test_ssh_rejects_identity_with_wrong_permissions(tmp_path: Path, mode: int, pinned_state: ClientState) -> None:
    identity = tmp_path / ".ssh" / CLIENT_SSH_IDENTITY
    identity.touch()
    identity.chmod(mode)

    with patch.object(ssh, "_command_output", return_value=(255, b"", _VERIFIED)) as run, pytest.raises(PermissionError, match=r"mode 0600: .*8472backup-client$"):
        server, command = asyncio.run(ssh.verify_ssh_host("backup.example.net", pinned_state))
        asyncio.run(ssh.prepare_ssh_connection(server, pinned_state, command))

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

    _, server_key = ensure_ssh_key_pair("other-test-identity", comment="another key")
    public.write_bytes(server_key + b"\n")
    with pytest.raises(InconsistentStateError, match="does not match the private key"):
        ensure_ssh_key_pair(CLIENT_SSH_IDENTITY, comment=comment)
    assert identity.read_bytes() == saved_identity
    assert public.read_bytes() == server_key + b"\n"


@pytest.mark.parametrize("data", (b"ssh-ed25519 $$$$", b"ssh-ed25519 YWJj", _KEY + b"\n" + _KEY))
def test_malformed_public_key_is_rejected(data: bytes) -> None:
    with pytest.raises(ValueError, match="public key"):
        normalize_public_key(data)
