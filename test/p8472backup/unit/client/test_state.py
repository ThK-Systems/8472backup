import logging
import tomllib
from dataclasses import replace
from json import loads
from os import geteuid
from pathlib import Path
from pwd import getpwuid
from socket import AF_INET, AF_INET6, SOCK_STREAM
from stat import S_IMODE
from unittest.mock import ANY, patch
from uuid import UUID

import pytest

from p8472backup.archive.objects import ObjectIdHash
from p8472backup.client import main, repository_operations, ssh, state
from p8472backup.client.config import find_config_dir
from p8472backup.client.connection import ClientConnection
from p8472backup.client.repository_operations import RepositoryOperations
from p8472backup.common.log import Log
from p8472backup.protocol.header import Action, InitSubAction


@pytest.mark.parametrize("args", [("init", "backup.example.net"), ("add-set", "documents")])
def test_client_rejects_removed_dev_option(args: tuple[str, ...], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as failure:
        main.main([*args, "--dev"])

    assert failure.value.code == 2
    assert "unrecognized arguments: --dev" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("args", "error"),
    (
        (["init", "backup.example.net", "--push"], "unrecognized arguments: --push"),
        (["pull", "backup.example.net"], "ERROR Unknown command 'pull'."),
        (["set-mode", "pull"], "ERROR Unknown command 'set-mode'."),
    ),
)
def test_client_only_exposes_push_registration(args: list[str], error: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as failure:
        main.main(args)
    assert failure.value.code == 2
    assert error in capsys.readouterr().err


def test_init_rejects_an_invalid_client_uuid(capsys: pytest.CaptureFixture[str]) -> None:
    with patch.object(RepositoryOperations, "init") as init, pytest.raises(SystemExit) as failure:
        main.main(["init", "backup.example.net", "--uuid", "invalid"])

    assert failure.value.code == 2
    assert "argument --uuid: invalid UUID value" in capsys.readouterr().err
    init.assert_not_called()


@pytest.fixture
def client_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(state, "client_state_directory", lambda: tmp_path / "8472backup" / "state")
    monkeypatch.setattr(state, "getaddrinfo", lambda *args, **kwargs: [(AF_INET, SOCK_STREAM, 0, "", ("192.0.2.42", 0))])
    monkeypatch.setattr(state, "getfqdn", lambda host: host)
    return tmp_path


@pytest.mark.parametrize("args", (["server-version"], ["server-version", "--server", "backup.example.net"], ["backup"], ["backup-all"], ["list-state"]))
def test_client_commands_explain_missing_state(client_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], args: list[str]) -> None:
    monkeypatch.setattr(Log, "_logger", logging.Logger("test.client.missing_state"))
    with patch.object(ClientConnection, "exchange", return_value=b"unexpected version") as exchange, pytest.raises(SystemExit) as failure:
        main.main(args)

    assert failure.value.code == 1
    operation = "Server version request" if args[0] == "server-version" else args[0].capitalize()
    assert capsys.readouterr() == ("", f"ERROR {operation} failed: No client state found. Run '8472backup init' for a new repository or restore the existing client state.\n")
    exchange.assert_not_called()
    assert not (client_home / "8472backup").exists()


def test_server_version_rejects_an_unregistered_server_before_ssh(client_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(Log, "_logger", logging.Logger("test.client.unregistered_server"))
    with state.prepare_client_state("backup.example.net", ("firstset",)) as (pending, saved_state, directory_fd):
        state.write_client_state(pending, saved_state, directory_fd)

    with patch.object(ClientConnection, "exchange", return_value=b"unexpected version") as exchange, pytest.raises(SystemExit) as failure:
        main.main(["server-version", "--server", "unknown.example.net"])

    assert failure.value.code == 1
    output = capsys.readouterr()
    assert not output.out
    assert output.err.startswith("ERROR Server version request failed: No client state for server unknown.example.net.")
    assert "8472backup server-list" in output.err
    assert "8472backup init" in output.err
    exchange.assert_not_called()


@pytest.mark.parametrize("uid", (0, 1000))
def test_client_state_directory_depends_on_effective_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uid: int) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    with patch("p8472backup.client.state.os.geteuid", return_value=uid):
        directory = state.client_state_directory()
    assert directory == (Path("/var/lib/8472backup/state") if uid == 0 else tmp_path / ".local/state/8472backup")


def test_two_users_register_separately_on_the_same_server(client_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state, "client_state_directory", lambda: Path.home() / ".local/state/8472backup")
    client_ids = set()
    for user in ("alice", "bob"):
        home = client_home / user
        (home / ".local/state").mkdir(mode=0o755, parents=True)
        monkeypatch.setenv("HOME", str(home))
        with state.prepare_client_state("backup.example.net", ("Documents",)) as (pending, registration, directory_fd):
            state.write_client_state(pending, registration, directory_fd)
        with state.locked_client_state("backup.example.net") as (path, saved, _):
            assert path == home / ".local/state/8472backup/backup.example.net.toml"
            assert S_IMODE(path.stat().st_mode) == 0o600
            assert S_IMODE(path.parent.stat().st_mode) == 0o700
            client_ids.add(saved.client_id)
    assert len(client_ids) == 2


def test_user_state_rejects_a_writable_parent(client_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parent = client_home / ".local/state"
    parent.mkdir(parents=True)
    parent.chmod(0o775)
    monkeypatch.setattr(state, "client_state_directory", lambda: parent / "8472backup")

    with pytest.raises(PermissionError, match="State directory parent must be owned and writable only by the client user"):
        with state.prepare_client_state("backup.example.net", ("Documents",)):
            pytest.fail("Unsafe state directory was accepted")


@pytest.mark.parametrize(
    ("uid", "destination"),
    ((0, "etc/8472backup"), (1000, ".config/8472backup"), (0, "override")),
    ids=("root", "non-root", "override"),
)
def test_init_path_writes_set_and_reads_system_client_settings(client_home: Path, monkeypatch: pytest.MonkeyPatch, uid: int, destination: str) -> None:
    monkeypatch.delenv("P8472BACKUP_CONFIG_DIR", raising=False)
    directory = client_home / destination
    if destination == "override":
        monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(directory))
    system = client_home / "etc/8472backup"
    system.mkdir(parents=True)
    system_config = system / "client.toml"
    system_config.write_text('[ssh]\nconfig = "ssh.conf"\n', encoding="utf-8")
    (system / "ssh.conf").touch()
    (client_home / "Documents").mkdir()

    with (
        patch("p8472backup.common.config._SYSTEM_CONFIG_DIR", system),
        patch("p8472backup.common.config.geteuid", return_value=uid),
        patch.object(repository_operations, "geteuid", return_value=uid),
        patch.object(repository_operations, "verify_ssh_host", return_value=("backup.example.net", ["ssh"])) as verify,
        patch.object(RepositoryOperations, "_init_repository") as register,
    ):
        RepositoryOperations().init("backup.example.net", selected_sets=None, passphrase=None, skip_ssh=True, unattended=True, client_id=UUID(int=1), path=str(client_home / "Documents"))
        assert find_config_dir() == directory

    set_file = directory / "Documents.toml"
    assert S_IMODE(set_file.stat().st_mode) == 0o600
    assert not (client_home / ".config/8472backup/client.toml").exists()
    expected_system_files = {"client.toml", "ssh.conf"}
    if directory == system:
        expected_system_files.add("Documents.toml")
    assert {path.name for path in system.iterdir()} == expected_system_files
    assert verify.await_args is not None
    assert verify.await_args.kwargs["ssh_config"] == system / "ssh.conf"
    register.assert_awaited_once()


def test_interactive_init_uses_configured_ssh_by_default(client_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(client_home))
    (client_home / "documents.toml").write_text('[common]\npaths = ["/source"]\n', encoding="utf-8")
    (client_home / "client.toml").write_text('[ssh]\nconfig = "ssh.conf"\n', encoding="utf-8")
    ssh_config = client_home / "ssh.conf"
    ssh_config.touch()

    with (
        patch("builtins.input", side_effect=["y", "", "y"]) as prompt,
        patch.object(repository_operations, "verify_ssh_host", return_value=("backup.example.net", ["ssh"])) as verify,
        patch.object(RepositoryOperations, "_init_repository") as register,
    ):
        RepositoryOperations().init("backup.example.net", selected_sets=None, passphrase=None, skip_ssh=False, unattended=False)

    assert prompt.call_args_list[1].args[0].endswith("[D] ")
    verify.assert_awaited_once_with("backup.example.net", ANY, ssh_config=ssh_config)
    register.assert_awaited_once()


@pytest.mark.parametrize("answer", ("n", "yes", "", "Y ", EOFError()), ids=("no", "word", "empty", "space", "eof"))
def test_init_declines_unconfirmed_local_user_before_setup(client_home: Path, monkeypatch: pytest.MonkeyPatch, answer: str | EOFError) -> None:
    monkeypatch.setenv("USER", "other-user")
    monkeypatch.setenv("LOGNAME", "other-user")
    with (
        patch.object(Log, "configure"),
        patch.object(Log, "error") as error,
        patch("builtins.input", side_effect=[answer]) as prompt,
        patch.object(repository_operations, "find_config_dir", side_effect=AssertionError("Init proceeded without confirming the client user")),
        pytest.raises(SystemExit) as failure,
    ):
        main.main(["init", "backup.example.net", "--path", str(client_home / "documents")])

    assert failure.value.code == 1
    prompt.assert_called_once_with(f"\nYou are initializing 8472backup as local user '{getpwuid(geteuid()).pw_name}'.\nThis registration belongs to that account.\nContinue? [y/N] ")
    error.assert_called_once_with("%s failed: %s", "Init", "Client user was not confirmed")
    assert not list(client_home.iterdir())


def test_init_prompts_with_uid_when_local_user_has_no_name() -> None:
    uid = geteuid()
    with (
        patch.object(repository_operations, "getpwuid", side_effect=KeyError(uid)) as lookup,
        patch("builtins.input", return_value="Y") as prompt,
        patch.object(repository_operations, "find_config_dir", return_value=None),
        pytest.raises(ValueError, match="No backup sets configured"),
    ):
        RepositoryOperations().init("backup.example.net", selected_sets=None, passphrase=None, skip_ssh=False, unattended=False)

    lookup.assert_called_once_with(uid)
    prompt.assert_called_once()
    assert prompt.call_args.args[0].startswith(f"\nYou are initializing 8472backup as local user 'UID {uid}'.\n")


def test_init_suggests_source_path_when_only_client_settings_exist(client_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    config_directory = client_home / ".config" / "8472backup"
    config_directory.mkdir(parents=True)
    (config_directory / "client.toml").touch()
    monkeypatch.delenv("P8472BACKUP_CONFIG_DIR", raising=False)
    monkeypatch.setattr("p8472backup.common.config._SYSTEM_CONFIG_DIR", client_home / "etc")
    monkeypatch.setattr(Log, "_logger", logging.Logger("test.client.init"))

    with patch("builtins.input", return_value="y"), patch.object(repository_operations, "prepare_client_state") as prepare, pytest.raises(SystemExit) as failure:
        main.main(["init", "backup.example.net"])

    assert failure.value.code == 1
    assert capsys.readouterr() == ("", "ERROR Init failed: No backup sets configured. Use --path PATH to create one.\n")
    prepare.assert_not_called()


@pytest.mark.parametrize(
    ("detail", "connection_error"),
    (
        ("ssh: connect to host 192.0.2.42 port 22: Connection timed out", True),
        ("ssh: connect to host 192.0.2.42 port 22: Connection refused", True),
        ("Host key verification failed.", False),
    ),
)
def test_init_adds_ssh_connection_hint_to_stderr(client_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], detail: str, connection_error: bool) -> None:
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(client_home / "config"))
    monkeypatch.setattr(Log, "_logger", logging.Logger("test.client.init"))

    with (
        patch.object(repository_operations, "find_client_config", return_value=None),
        patch.object(ssh, "_command_output", return_value=(255, b"", (detail + "\n").encode())),
        patch("builtins.input", return_value="y"),
        pytest.raises(SystemExit) as failure,
    ):
        main.main(["init", "backup", "--path", str(client_home)])

    assert failure.value.code == 1
    expected_error = f"ERROR Init failed: SSH host verification failed: {detail}\n"
    if connection_error:
        expected_error += "Check that the server firewall allows SSH from this client and that sshd allows the '_8472backup' user.\n"
    assert capsys.readouterr() == ("", expected_error)


@pytest.mark.parametrize("prepared", (False, True), ids=("managed", "prepared"))
def test_init_path_rejects_untrusted_host_before_writing_state_or_backup_set(client_home: Path, monkeypatch: pytest.MonkeyPatch, prepared: bool) -> None:
    source = client_home / "documents"
    source.mkdir()
    config_directory = client_home / "config"
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(config_directory))
    if prepared:
        monkeypatch.setenv("P8472BACKUP_CLIENT_ID", str(UUID(int=1)))
    diagnostic = b"debug1: Server host key: ssh-ed25519 SHA256:" + b"A" * 43 + b"\nNo ED25519 host key is known for backup.example.net and you have requested strict checking.\n"

    with (
        patch.object(repository_operations, "find_config_dir", return_value=None),
        patch.object(ssh, "_command_output", return_value=(255, b"", diagnostic)),
        patch("builtins.input", side_effect=["y"] if prepared else ["y", "n"]) as prompt,
        pytest.raises(ValueError, match="SSH host verification failed" if prepared else "SSH host key fingerprint was not confirmed"),
    ):
        RepositoryOperations().init("backup.example.net", selected_sets=None, passphrase=None, skip_ssh=prepared, unattended=False, path=str(source))

    assert prompt.call_count == (1 if prepared else 2)
    if not prepared:
        assert prompt.call_args.args[0].startswith("\nVerify the ssh-ed25519 host key fingerprint")
    assert not list((client_home / "8472backup" / "state").glob("*.toml*"))
    assert not config_directory.exists()


@pytest.mark.parametrize("id_hash", (None, ObjectIdHash.SHA256))
def test_init_creates_state_and_refuses_to_register_again(client_home: Path, monkeypatch: pytest.MonkeyPatch, id_hash: ObjectIdHash | None) -> None:
    config_directory = client_home / "config"
    config_directory.mkdir()
    for name in ("firstset", "second.set"):
        (config_directory / f"{name}.toml").write_text('[common]\npaths = ["/source"]\n', encoding="utf-8")
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(config_directory))
    user_input = 'example "🔑"\\\n\x7f'
    args = ["init", "BACKUP.EXAMPLE.NET.", f"--passphrase={user_input}"]
    if id_hash is not None:
        args.extend(("--hash", id_hash))
    path = client_home / "8472backup" / "state" / "backup.example.net.toml"

    with (
        patch("builtins.input", side_effect=["Y", "M", "Y", "y"]) as prompt,
        patch.object(Log, "configure"),
        patch.object(Log, "info") as info,
        patch.object(Log, "error") as error,
        patch.object(repository_operations, "verify_ssh_host", return_value=("backup.example.net", ["ssh"])),
        patch.object(RepositoryOperations, "_init_repository") as register,
    ):
        main.main(args)
        original = path.read_bytes()
        with pytest.raises(SystemExit) as failure:
            main.main(args)
        assert failure.value.code == 1
        assert path.read_bytes() == original
        register.assert_awaited_once()
        assert prompt.call_count == 4
        info.assert_not_called()
        error.assert_called_once_with("%s failed: %s", "Init", f"Client state already exists: {path}")

    saved = tomllib.loads(original.decode())
    assert saved["server"] == {"fqdn": "backup.example.net", "ip": "192.0.2.42", "mode": "push"}
    assert S_IMODE(path.parent.stat().st_mode) == 0o700
    assert S_IMODE(path.stat().st_mode) == 0o600
    key = saved["client"]["default_key_id"]
    assert set(saved["backup_sets"]) == {"firstset", "second.set"}
    assert saved["backup_sets"]["firstset"]["key_id"] == key
    other_key = saved["backup_sets"]["second.set"]["key_id"]
    assert key != other_key
    assert saved["key_domains"] == {domain: {"passphrase": user_input} for domain in (key, other_key)}
    assert all(backup_set["hash"] == (id_hash or ObjectIdHash.BLAKE3) for backup_set in saved["backup_sets"].values())
    ids = {saved["client"]["client_id"], key, other_key, *(backup_set["id"] for backup_set in saved["backup_sets"].values())}
    assert len(ids) == 5 and all(UUID(value).version == 4 for value in ids)


@pytest.mark.parametrize("options", (("--skip-ssh",), ("--unattended",), ("--unattended", "--skip-ssh")), ids=("interactive", "unattended", "both"))
@pytest.mark.parametrize(("explicit_uuid", "environment_id"), ((False, 1), (True, None), (True, 2)), ids=("environment", "explicit", "override"))
def test_init_with_prepared_ssh_only_registers(client_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], options: tuple[str, ...], explicit_uuid: bool, environment_id: int | None) -> None:
    config_directory = client_home / "config"
    config_directory.mkdir()
    (config_directory / "firstset.toml").write_text('[common]\npaths = ["/source"]\n', encoding="utf-8")
    state_directory = client_home / "8472backup" / "state"
    client_id = str(UUID(int=1))
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(config_directory))
    monkeypatch.setattr(state, "client_state_directory", lambda: state_directory)
    if environment_id is None:
        monkeypatch.delenv("P8472BACKUP_CLIENT_ID", raising=False)
    else:
        monkeypatch.setenv("P8472BACKUP_CLIENT_ID", str(UUID(int=environment_id)))
    if explicit_uuid:
        options += ("--uuid", client_id)

    unattended = "--unattended" in options
    with (
        patch.object(Log, "configure"),
        patch.object(ClientConnection, "exchange") as exchange,
        patch.object(repository_operations, "verify_ssh_host", return_value=("backup.example.net", ["ssh"])) as verify,
        patch.object(repository_operations, "prepare_ssh_connection", side_effect=AssertionError("Unexpected SSH setup")),
        patch("builtins.input", side_effect=AssertionError("Unexpected prompt") if unattended else ("Y", "Y")) as prompt,
    ):
        main.main(["init", "backup.example.net", *options])

    assert prompt.call_count == (0 if unattended else 2)
    verify.assert_awaited_once()
    exchange.assert_awaited_once()
    request = exchange.await_args
    assert request is not None
    assert request.args[0] == Action.INIT
    assert request.kwargs["sub_action"] == InitSubAction.REGISTER
    assert loads(request.kwargs["payload"])["client_id"] == client_id
    assert request.kwargs["command"][-3:] == ["--", "backup.example.net", "8472backup-connector"]
    assert not (client_home / ".ssh").exists()
    assert not (config_directory / "client.toml").exists()
    saved = tomllib.loads((state_directory / "backup.example.net.toml").read_text(encoding="utf-8"))
    assert saved["client"]["client_id"] == client_id
    assert saved["server"]["ssh_preconfigured"] is True
    assert len(saved["key_domains"][saved["client"]["default_key_id"]]["passphrase"]) == 64
    stdout = capsys.readouterr().out
    if unattended:
        assert stdout == ""
    else:
        assert "Back up the contents of" in stdout


def test_unattended_init_requires_prepared_client_id(client_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("P8472BACKUP_CLIENT_ID", raising=False)
    source = client_home / "documents"
    source.mkdir()
    config_directory = client_home / "config"
    with (
        patch.object(repository_operations, "find_config_dir", return_value=config_directory),
        patch("builtins.input", side_effect=AssertionError("Unexpected prompt")),
        pytest.raises(ValueError, match="Specify --uuid or set P8472BACKUP_CLIENT_ID"),
    ):
        RepositoryOperations().init("backup.example.net", selected_sets=None, passphrase=None, skip_ssh=False, unattended=True, path=str(source))

    assert not config_directory.exists()
    assert not (client_home / "8472backup").exists()
    assert not (client_home / ".ssh").exists()


def test_state_uses_ip_and_generates_passphrase(client_home: Path) -> None:
    with state.prepare_client_state("192.0.2.42", ("firstset",)) as (pending, saved_state, directory_fd):
        state.write_client_state(pending, saved_state, directory_fd)

    path = client_home / "8472backup" / "state" / "192.0.2.42.toml"
    saved = tomllib.loads(path.read_text(encoding="utf-8"))
    assert saved["server"] == {"ip": "192.0.2.42", "mode": "push"}
    assert len(saved["key_domains"][saved["client"]["default_key_id"]]["passphrase"]) == 64


@pytest.mark.parametrize(
    ("original", "replacement"),
    (
        ("[client]", "[client]\nrepository_deleted = 1"),
        ('passphrase = "original"', 'passphrase = ""'),
        ('fqdn = "backup.example.net"', 'fqdn = "BACKUP.EXAMPLE.NET"'),
        ('ip = "192.0.2.42"', "ip = 42"),
        ('hash = "blake3"', 'hash = "blake3"\ndeleted = "yes"'),
    ),
)
def test_state_refuses_invalid_account_and_repository_fields(client_home: Path, original: str, replacement: str) -> None:
    with state.prepare_client_state("backup.example.net", ("firstset",), "original") as (pending, saved_state, directory_fd):
        state.write_client_state(pending, saved_state, directory_fd)
    path = pending.with_suffix("")
    content = path.read_text(encoding="utf-8")
    assert original in content
    path.write_text(content.replace(original, replacement, 1), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid client state"), state.locked_client_state(None):
        pytest.fail("The invalid client state was accepted")


def test_state_preserves_scope_of_a_link_local_server(client_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state, "getaddrinfo", lambda *args, **kwargs: [(AF_INET6, SOCK_STREAM, 0, "", ("fe80::1", 0, 0, 2))])
    with state.prepare_client_state("fe80::1%2", ("firstset",)) as (pending, saved_state, directory_fd):
        assert saved_state.ip == "fe80::1%2"
        state.write_client_state(pending, saved_state, directory_fd)
    with state.locked_client_state("fe80::1%2") as (_, registered, _):
        assert registered.ip == saved_state.ip


def test_state_rejects_an_empty_passphrase_before_creating_files(client_home: Path) -> None:
    with pytest.raises(ValueError, match="Passphrase must not be empty"), state.prepare_client_state("backup.example.net", ("firstset",), ""):
        pytest.fail("The empty passphrase was accepted")
    assert not list(client_home.iterdir())


@pytest.mark.parametrize(("server", "message"), ((" backup.example.net", "Expected a backup server"), ("backup.example.net", "Backup server has no IP address")))
def test_state_rejects_an_unusable_server_before_creating_files(client_home: Path, monkeypatch: pytest.MonkeyPatch, server: str, message: str) -> None:
    monkeypatch.setattr(state, "getaddrinfo", lambda *args, **kwargs: [])
    with pytest.raises(ValueError, match=message), state.prepare_client_state(server, ("firstset",)):
        pytest.fail("The unusable server was accepted")
    assert not list(client_home.iterdir())


@pytest.mark.parametrize("damage", ("conflicting-passphrase", "duplicate-set", "legacy-pending-set"))
def test_invalid_set_state_is_rejected(client_home: Path, damage: str) -> None:
    with state.prepare_client_state("backup.example.net", ("firstset", "secondset"), "original") as (pending, saved, directory_fd):
        state.write_client_state(pending, saved, directory_fd)
    path = pending.with_suffix("")
    content = path.read_text(encoding="utf-8")
    assert content.count('passphrase = "original"') == 2
    if damage == "conflicting-passphrase":
        head, marker, tail = content.rpartition('passphrase = "original"')
        assert marker
        content = head + 'passphrase = "different"' + tail
    elif damage == "duplicate-set":
        content += f'\n[pending_backup_sets.firstset]\nhash = "blake3"\nkey_id = "{saved.default_key_id}"\n'
    else:
        content += '\n[pending_backup_sets]\nthirdset = "blake3"\n'
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid client state"), state.locked_client_state(None):
        pytest.fail("The conflicting state was accepted")
    assert path.read_text(encoding="utf-8") == content


def test_state_rejects_non_utf8_text_without_publishing_a_file(client_home: Path) -> None:
    invalid_text = chr(0xD800)
    with pytest.raises(ValueError, match="Client state requires valid UTF-8"), state.prepare_client_state("backup.example.net", ("firstset",)) as (pending, saved, directory_fd):
        state.write_client_state(pending, replace(saved, passphrase=invalid_text), directory_fd)
    assert not list((client_home / "8472backup" / "state").iterdir())
    with pytest.raises(ValueError, match="No client state found"), state.locked_client_state(None):
        pytest.fail("A failed state write was published")


def test_select_existing_state_by_name_or_ip(client_home: Path) -> None:
    with state.prepare_client_state("first.example.net", ("firstset",)) as (first, first_state, directory_fd):
        state.write_client_state(first, first_state, directory_fd)
    with state.locked_client_state(first_state.ip) as (path, selected, _):
        assert (path, selected) == (first.with_suffix(""), first_state)

    with state.prepare_client_state("second.example.net", ("firstset",)) as (second, second_state, directory_fd):
        state.write_client_state(second, second_state, directory_fd)
    with state.locked_client_state("SECOND.EXAMPLE.NET.") as (path, selected, _):
        assert (path, selected) == (second.with_suffix(""), second_state)
    with pytest.raises(ValueError, match="specify --server"), state.locked_client_state(None):
        pytest.fail("A server must be selected when multiple states exist")
    with pytest.raises(ValueError, match="specify the server FQDN"), state.locked_client_state(first_state.ip):
        pytest.fail("A shared IP must not select a server")
    with pytest.raises(ValueError, match="No client state for server"), state.locked_client_state("absent.example.net"):
        pytest.fail("An unregistered server must not select a state")


@pytest.mark.parametrize(("initial", "retry"), [("backup.example.net", "192.0.2.42"), ("192.0.2.42", "backup.example.net")])
def test_init_rejects_registered_server_by_saved_ip(client_home: Path, initial: str, retry: str) -> None:
    with state.prepare_client_state(initial, ("firstset",)) as (pending, saved_state, directory_fd):
        state.write_client_state(pending, saved_state, directory_fd)
    path = pending.with_suffix("")
    with pytest.raises(FileExistsError, match=f"Client state already exists: {path}"), state.prepare_client_state(retry, ("firstset",)):
        pytest.fail("The server already has a state")
    assert tuple(path.parent.iterdir()) == (path,)


@pytest.fixture
def pending_state(client_home: Path) -> Path:
    with (
        pytest.raises(ConnectionError, match="Registration interrupted"),
        state.prepare_client_state("backup.example.net", ("firstset",), "original") as (pending, saved_state, directory_fd),
    ):
        state.write_client_state(pending, saved_state, directory_fd)
        raise ConnectionError("Registration interrupted")
    return client_home / "8472backup" / "state" / "backup.example.net.toml.pending"


def test_state_reports_conflicts_without_overwriting(pending_state: Path) -> None:
    path = pending_state
    original = path.read_bytes()

    with pytest.raises(ValueError, match="Selected backup sets do not match"), state.prepare_client_state("backup.example.net", ("second",), "original"):
        pytest.fail("Invalid state was accepted")
    with pytest.raises(ValueError, match="Passphrase does not match"), state.prepare_client_state("backup.example.net", ("firstset",), "different"):
        pytest.fail("Invalid state was accepted")
    with pytest.raises(ValueError, match="Argon2id parameters do not match"), state.prepare_client_state("backup.example.net", ("firstset",), argon2id=(129, 3, 4)):
        pytest.fail("A different Argon2id configuration was accepted")
    with pytest.raises(ValueError, match="Configured client ID does not match"), state.prepare_client_state("backup.example.net", ("firstset",), "original", client_id=UUID(int=1)):
        pytest.fail("A different client ID was accepted")
    with pytest.raises(ValueError, match="Requested SSH setup does not match the pending state"), state.prepare_client_state("backup.example.net", ("firstset",), ssh_preconfigured=True):
        pytest.fail("Invalid state was accepted")
    with pytest.raises(ValueError, match="Requested object ID hash sha256 does not match the pending state"), state.prepare_client_state("backup.example.net", ("firstset",), id_hash=ObjectIdHash.SHA256):
        pytest.fail("A different hash was accepted")

    assert path.read_bytes() == original


@pytest.mark.parametrize("entry", ("", 'hash = "sha512"\n', "hash = 42\n"))
def test_state_rejects_missing_or_invalid_object_id_hash(client_home: Path, entry: str) -> None:
    with state.prepare_client_state("backup.example.net", ("firstset",)) as (pending, saved_state, directory_fd):
        state.write_client_state(pending, saved_state, directory_fd)
    path = pending.with_suffix("")
    path.write_text(path.read_text(encoding="utf-8").replace('hash = "blake3"\n', entry), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid client state"), state.locked_client_state(None):
        pytest.fail("A set without a supported object ID hash was accepted")


def test_state_does_not_replace_invalid_file(pending_state: Path) -> None:
    path = pending_state
    path.write_text("[server", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid client state"), state.prepare_client_state("backup.example.net", ("firstset",)):
        pytest.fail("Invalid state was accepted")
    assert path.read_text(encoding="utf-8") == "[server"


@pytest.mark.parametrize(("directory", "bad_mode", "required"), [(True, 0o750, "0700"), (False, 0o640, "0600")])
def test_state_rejects_wrong_permissions(pending_state: Path, directory: bool, bad_mode: int, required: str) -> None:
    path = pending_state
    target = path.parent if directory else path
    target.chmod(bad_mode)

    with pytest.raises(PermissionError, match=rf"mode {required}: .*{target.name}$"), state.prepare_client_state("backup.example.net", ("firstset",)):
        pytest.fail("Invalid state was accepted")

    assert S_IMODE(target.stat().st_mode) == bad_mode


def test_production_state_rejects_wrong_root_permissions(client_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = client_home / "8472backup"
    root.mkdir()
    root.chmod(0o755)
    directory = root / "state"
    monkeypatch.setattr(state, "_STATE_DIRECTORY", directory)
    monkeypatch.setattr(state, "client_state_directory", lambda: directory)

    with pytest.raises(PermissionError, match=r"mode 0700: .*8472backup$"), state.prepare_client_state("backup.example.net", ("firstset",)):
        pytest.fail("Invalid state was accepted")

    assert not directory.exists()


@pytest.mark.parametrize("invalid", ['"prepared"', "1"])
def test_state_does_not_replace_invalid_ssh_preconfigured(pending_state: Path, invalid: str) -> None:
    path = pending_state
    original = path.read_text(encoding="utf-8").replace("[server]", f"[server]\nssh_preconfigured = {invalid}")
    path.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match="Invalid client state"), state.prepare_client_state("backup.example.net", ("firstset",)):
        pytest.fail("Invalid state was accepted")

    assert path.read_text(encoding="utf-8") == original
