import os
from contextlib import nullcontext
from pathlib import Path
from tomllib import loads
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from p8472backup.archive.objects import ObjectIdHash
from p8472backup.client import config, main, repository_operations, state as client_state
from p8472backup.client.config import backup_batch_window, backup_retry_seconds, client_rss_headroom, format_backup_set, load_backup_set, read_client_config, save_server_ssh_config, select_backup_sets, ssh_config_for_server
from p8472backup.client.connection import ClientConnection
from p8472backup.client.repository_operations import RepositoryOperations
from p8472backup.client.state import ClientState, PendingBackupSet
from p8472backup.common import config as common_config
from p8472backup.common.log import Log


@pytest.mark.parametrize("uid", (0, 1000), ids=("root", "non-root"))
def test_find_config_dir_uses_priority_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uid: int) -> None:
    override = tmp_path / "override"
    user_config = tmp_path / ".config" / "8472backup"
    system_config = tmp_path / "etc" / "8472backup"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", "~/override")
    monkeypatch.setattr(common_config, "_SYSTEM_CONFIG_DIR", system_config)
    monkeypatch.setattr(common_config, "geteuid", lambda: uid)

    directories = (override, system_config, user_config) if uid == 0 else (override, user_config, system_config)
    for directory in directories:
        directory.mkdir(parents=True)
        (directory / "set.toml").touch()

    (user_config / "nested.toml").mkdir()
    (user_config / "nested.toml" / "set.toml").touch()

    for directory in directories:
        assert config.find_config_dir() == directory
        (directory / "set.toml").unlink()

    assert config.find_config_dir() is None


def test_client_config_can_be_found_without_any_backup_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(common_config, "_SYSTEM_CONFIG_DIR", tmp_path / "missing")
    client_config = tmp_path / "client.toml"
    client_config.write_text("[ssh]\n", encoding="utf-8")
    assert config.find_config_dir() is None
    assert config.find_client_config() == client_config


def test_personal_client_config_replaces_system_config_for_a_personal_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("P8472BACKUP_CONFIG_DIR", raising=False)
    personal = tmp_path / ".config" / "8472backup"
    system = tmp_path / "etc" / "8472backup"
    monkeypatch.setattr(common_config, "_SYSTEM_CONFIG_DIR", system)
    personal.mkdir(parents=True)
    system.mkdir(parents=True)
    backup_set = personal / "documents.toml"
    backup_set.write_text(_SET_CONFIG + '[scripts]\nbefore-backup = ["personal-hook"]\n', encoding="utf-8")
    system_config = system / "client.toml"
    system_config.write_text('[compression]\nalgorithm = "lz4"\n[exclusions]\nexclusions_files = ["rules"]\n[scripts.server."backup.example.net"]\nbefore-backup = ["system-hook"]\n', encoding="utf-8")

    assert config.find_config_dir() == personal
    assert config.find_client_config() == system_config
    settings = load_backup_set(backup_set, server="backup.example.net")
    assert settings["compression"] == {"algorithm": "lz4"}
    assert settings["exclusions"] == {"exclusions_files": [str(system / "rules")]}
    assert settings["scripts"] == {"before-backup": [str(system / "system-hook"), "personal-hook"]}

    personal_config = personal / "client.toml"
    personal_config.touch()
    assert config.find_client_config() == personal_config
    settings = load_backup_set(backup_set, server="backup.example.net")
    assert settings["compression"] == {"algorithm": "zstd"}
    assert "exclusions" not in settings
    assert settings["scripts"] == {"before-backup": ["personal-hook"]}

    override = tmp_path / "override"
    override.mkdir()
    (override / "client.toml").touch()
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(override))
    assert config.find_client_config() == override / "client.toml"
    assert config.find_config_dir() == personal


def test_saving_a_different_ssh_choice_preserves_settings_from_system_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("P8472BACKUP_CONFIG_DIR", raising=False)
    personal = tmp_path / ".config" / "8472backup"
    system = tmp_path / "etc" / "8472backup"
    monkeypatch.setattr(common_config, "_SYSTEM_CONFIG_DIR", system)
    system.mkdir(parents=True)
    system_config = system / "client.toml"
    content = '[ssh]\nconfig = "ssh.conf"\n[exclusions]\nexclusions_files = ["rules"]\n'
    system_config.write_text(content, encoding="utf-8")
    (system / "ssh.conf").touch()
    assert ssh_config_for_server(config.find_client_config(), "backup.example.net", "192.0.2.42") == system / "ssh.conf"

    save_server_ssh_config(personal, "backup.example.net", "192.0.2.42", system / "ssh.conf")
    assert not (personal / "client.toml").exists()

    save_server_ssh_config(personal, "backup.example.net", "192.0.2.42", None)
    personal_config = personal / "client.toml"
    assert config.find_client_config() == personal_config
    assert ssh_config_for_server(personal_config, "backup.example.net", "192.0.2.42") is None
    assert ssh_config_for_server(personal_config, "other.example.net", "192.0.2.43") == system / "ssh.conf"
    assert read_client_config(personal_config)["exclusions"] == {"exclusions_files": [str(system / "rules")]}
    assert system_config.read_text(encoding="utf-8") == content


@pytest.mark.parametrize("old_override", (False, True))
def test_find_config_dir_ignores_legacy_locations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_override: bool) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(common_config, "_SYSTEM_CONFIG_DIR", tmp_path / "missing")
    monkeypatch.delenv("P8472BACKUP_CONFIG_DIR", raising=False)
    monkeypatch.delenv("8472BACKUP_CONFIG_DIR", raising=False)
    legacy_config = tmp_path / ("override" if old_override else ".8472backup")
    legacy_config.mkdir()
    (legacy_config / "set.toml").touch()
    if old_override:
        monkeypatch.setenv("8472BACKUP_CONFIG_DIR", str(legacy_config))
    else:
        override_file = tmp_path / "not-a-directory"
        override_file.touch()
        monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(override_file))
    assert config.find_config_dir() is None


def test_client_ignores_server_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(common_config, "_SYSTEM_CONFIG_DIR", tmp_path / "missing")
    (tmp_path / "server.toml").write_text("invalid server config", encoding="utf-8")
    assert config.find_config_dir() is None
    assert config.backup_set_files(tmp_path) == {}

    (tmp_path / "files.toml").write_text(_SET_CONFIG, encoding="utf-8")
    assert config.find_config_dir() == tmp_path
    assert select_backup_sets(tmp_path) == ("files",)


def test_non_root_ignores_foreign_sets_and_can_read_shared_client_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("P8472BACKUP_CONFIG_DIR", raising=False)
    system = tmp_path / "etc" / "8472backup"
    personal = tmp_path / ".config" / "8472backup"
    monkeypatch.setattr(common_config, "_SYSTEM_CONFIG_DIR", system)
    system.mkdir(parents=True)
    personal.mkdir(parents=True)
    foreign = system / "root-set.toml"
    foreign.write_text(_SET_CONFIG, encoding="utf-8")
    foreign.chmod(0o644)
    link = personal / "linked-set.toml"
    link.symlink_to(foreign)
    shared = system / "client.toml"
    shared.write_text('[compression]\nalgorithm = "lz4"\n', encoding="utf-8")
    uid = foreign.stat().st_uid + 1
    monkeypatch.setattr(os, "geteuid", lambda: uid)

    assert config.backup_set_files(system) == {}
    assert config.backup_set_files(personal) == {}
    assert config.find_config_dir() is None
    assert config.find_client_config() == shared
    assert read_client_config(shared)["compression"] == {"algorithm": "lz4"}
    for path in (foreign, link):
        with pytest.raises(PermissionError, match="Backup set configuration must be owned by the current user"):
            load_backup_set(path)

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert config.backup_set_files(system) == {"root-set": foreign}
    assert load_backup_set(foreign)["common"] == {"paths": ["/source"]}


def test_init_path_rejects_a_foreign_set_before_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("P8472BACKUP_CLIENT_ID", raising=False)
    source = tmp_path / "source"
    source.mkdir()
    foreign, contents = RepositoryOperations._quick_start_set(tmp_path, str(source))
    foreign.write_text(contents, encoding="utf-8")
    uid = foreign.stat().st_uid + 1
    monkeypatch.setattr(os, "geteuid", lambda: uid)

    with pytest.raises(PermissionError, match="Backup set configuration must be owned by the current user"):
        RepositoryOperations().init("backup.example.net", selected_sets=None, passphrase=None, skip_ssh=True, unattended=True, path=str(source))


def test_init_path_rejects_a_directory_at_the_set_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("P8472BACKUP_CLIENT_ID", raising=False)
    source = tmp_path / "source"
    source.mkdir()
    set_path = tmp_path / "source.toml"
    set_path.mkdir()

    with pytest.raises(FileExistsError, match="Backup set configuration already exists"):
        RepositoryOperations().init("backup.example.net", selected_sets=None, passphrase=None, skip_ssh=True, unattended=True, path=str(source))

    assert set_path.is_dir()


_SET_CONFIG = '[common]\npaths = ["/source"]\n'


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    (tmp_path / "firstset.toml").write_text(_SET_CONFIG, encoding="utf-8")
    return tmp_path


def test_select_backup_sets_includes_symlinks_and_ignores_client_config(config_dir: Path) -> None:
    (config_dir / "client.toml").write_text("[common", encoding="utf-8")
    saved = config_dir / "second.toml.save"
    saved.write_text(_SET_CONFIG + '[retention]\nhours = 8\n[retention.server."backup-a.example.net"]\nmonths = 12\nquarters = 4\n', encoding="utf-8")
    (config_dir / "second.toml").symlink_to(saved)
    (config_dir / "dangling.toml").symlink_to(config_dir / "missing.toml")

    assert select_backup_sets(config_dir) == ("firstset", "second")


@pytest.mark.parametrize("server", (None, "backup.example.net"))
def test_show_set_config_merges_client_defaults_for_unregistered_servers(config_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], server: str | None) -> None:
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(config_dir))
    state_directory = config_dir / "missing-state"
    monkeypatch.setattr(client_state, "client_state_directory", lambda: state_directory)
    (config_dir / "client.toml").write_text('[common]\none_file_system = true\n[scripts]\nbefore-backup = ["client-before"]\n')
    (config_dir / "firstset.toml").write_text(_SET_CONFIG + '[retention]\ndays = 7\n[retention.server."backup.example.net"]\nmonths = 3\n[scripts]\nbefore-backup = ["set-before"]\n')
    arguments = ["show-set-config", "firstset"]
    if server is not None:
        arguments.extend(("--server", server))

    with patch.object(Log, "configure"), patch.object(ClientConnection, "ssh_command_for_state", side_effect=AssertionError("Config preview must be local")):
        main.main(arguments)

    output = capsys.readouterr()
    assert output.err == ""
    assert loads(output.out) == {
        "common": {"paths": ["/source"], "one_file_system": True},
        "retention": {"days": 7} if server is None else {"months": 3},
        "scripts": {"before-backup": ["client-before", "set-before"]},
    }
    assert not state_directory.exists()


def test_show_set_config_matches_fqdn_and_ip_for_a_pending_set(config_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(config_dir))
    root = config_dir / "client-state"
    root.mkdir(mode=0o700)
    directory = root / "state"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(client_state, "client_state_directory", lambda: directory)
    domain = uuid4()
    state = ClientState(
        "backup.example.net",
        "192.0.2.42",
        uuid4(),
        uuid4(),
        "test state secret",
        {"firstset": uuid4(), "secondset": uuid4()},
        backup_set_hashes=dict.fromkeys(("firstset", "secondset"), ObjectIdHash.BLAKE3),
        backup_set_keys={"secondset": domain},
        pending_backup_sets={"preview": PendingBackupSet(ObjectIdHash.BLAKE3, domain)},
    )
    path = directory / "backup.example.net.toml"
    path.write_text(state.to_toml())
    path.chmod(0o600)
    (config_dir / "client.toml").write_text('[compression]\npadding = true\n[compression.server."192.0.2.42"]\nalgorithm = "lz4"\n')
    (config_dir / "preview.toml").write_text(
        _SET_CONFIG
        + """
[retention.server."backup.example.net"]
weeks = 3
[retention.server."192.0.2.42"]
weeks = 1
[cleanup.server."192.0.2.42"]
auto-cleanup = true
[retention.server."unregistered.example.net"]
days = 5
""",
    )

    with patch.object(Log, "configure"):
        main.main(["show-set-config", "preview", "--server", "192.0.2.42"])
    output = capsys.readouterr()
    assert output.err == ""
    assert state.passphrase not in output.out
    settings = loads(output.out)
    assert settings["retention"] == {"weeks": 3}
    assert settings["cleanup"] == {"auto-cleanup": True}
    assert settings["compression"] == {"algorithm": "lz4"}

    with patch.object(Log, "configure"):
        main.main(["show-set-config", "preview", "--server", "unregistered.example.net"])
    settings = loads(capsys.readouterr().out)
    assert settings["retention"] == {"days": 5}
    assert settings["compression"] == {"padding": True}
    assert path.read_text() == state.to_toml()


def test_format_backup_set_round_trips_additional_toml_values() -> None:
    settings = loads(
        r"""
enabled = true
[common]
paths = ["/source\u007f", "name \"with quotes\""]
["extra.table"]
"date.key" = 2026-12-06
values = [{level = 1.5, starts = 07:00:00}, {limit = inf}]
"""
    )
    assert loads(format_backup_set(settings)) == settings


def test_show_set_config_reports_a_missing_set(config_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(config_dir))
    with patch.object(Log, "configure"), patch.object(Log, "error") as error, pytest.raises(SystemExit) as failure:
        main.main(["show-set-config", "missing"])
    assert failure.value.code == 1
    error.assert_called_once_with("%s failed: %s", "Show-set-config", "Unknown backup set: missing")
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("arguments", "message"),
    (
        (["--show-set-config=firstset"], "unrecognized arguments: --show-set-config"),
        (["--server=backup.example.net", "show-set-config", "firstset"], "unrecognized arguments: --server"),
        (["show-set-config"], "the following arguments are required: SET"),
        ([], "the following arguments are required: command"),
    ),
)
def test_client_rejects_invalid_command_arguments(arguments: list[str], message: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as failure:
        main.main(arguments)
    assert failure.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("unattended", (False, True))
@pytest.mark.parametrize(
    ("argon2id", "expected_argon2id"),
    ((None, None), ("256M,3,4", (256, 3, 4)), ("127M,3,4", None), ("256M,2,4", None), ("256M,3,3", None)),
)
def test_init_collects_repeated_comma_separated_options(config_dir: Path, monkeypatch: pytest.MonkeyPatch, unattended: bool, argon2id: str | None, expected_argon2id: tuple[int, int, int] | None) -> None:
    for name in ("second", "third", "unused"):
        (config_dir / f"{name}.toml").write_text(_SET_CONFIG, encoding="utf-8")
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(config_dir))
    client_id = uuid4() if unattended else None
    if client_id is not None:
        monkeypatch.setenv("P8472BACKUP_CLIENT_ID", str(client_id))

    state = SimpleNamespace(fqdn="backup.example.net", ip="192.0.2.42")
    with (
        patch("builtins.input", return_value="Y") as confirm_user,
        patch.object(RepositoryOperations, "_choose_ssh_config", return_value=None) as choose_ssh,
        patch.object(RepositoryOperations, "_confirm_state_backup") as confirm_backup,
        patch.object(Log, "configure"),
        patch.object(Log, "info") as info,
        patch.object(Log, "warning") as warn,
        patch.object(Log, "error") as error,
        patch.object(repository_operations, "prepare_client_state", return_value=nullcontext((config_dir, state, -1))) as prepare_state,
        patch.object(repository_operations, "verify_ssh_host", return_value=("backup.example.net", ["ssh"])),
        patch.object(RepositoryOperations, "_init_repository") as initialize,
    ):
        args = ["init", "backup.example.net", "--sets", "second,firstset", "--sets", "firstset, third"]
        if unattended:
            args.append("--unattended")
        if argon2id is not None:
            args.extend(("--argon2id", argon2id))
        main.main(args)

    prepare_state.assert_called_once_with("backup.example.net", ("second", "firstset", "third"), None, client_id=client_id, id_hash=ObjectIdHash.BLAKE3, ssh_preconfigured=unattended, argon2id=expected_argon2id)
    initialize.assert_awaited_once_with("backup.example.net", state, ["ssh"], ssh_config=None)
    assert confirm_user.call_count == choose_ssh.call_count == confirm_backup.call_count == (0 if unattended else 1)
    info.assert_not_called()
    if argon2id is not None and expected_argon2id is None:
        warn.assert_called_once_with("Ignoring --argon2id %s: minimum is %s in each field", argon2id, "128M,3,4")
    else:
        warn.assert_not_called()
    error.assert_not_called()


def test_client_ssh_config_preserves_default_and_resolves_server_overrides(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(config_dir))
    default = config_dir / "default ssh"
    default.touch()
    custom = config_dir / "custom ssh"
    custom.touch()
    saved = config_dir / "saved-client"
    saved.write_text('[ssh]\nconfig = "~/default ssh"\n\n[backup]\nmax_in_flight_batches = 4\n', encoding="utf-8")
    config = config_dir / "client.toml"
    config.symlink_to(saved)

    save_server_ssh_config(config_dir, "backup.example.net", "192.0.2.42", custom)
    save_server_ssh_config(config_dir, None, "192.0.2.43", None)

    assert config.is_symlink()
    assert backup_batch_window(read_client_config(config_dir / "client.toml")) == 4
    assert ssh_config_for_server(config_dir / "client.toml", "backup.example.net", "192.0.2.42") == custom
    assert ssh_config_for_server(config_dir / "client.toml", "other.example.net", "192.0.2.42") == default
    assert ssh_config_for_server(config_dir / "client.toml", "other.example.net", "192.0.2.43") is None
    custom.unlink()
    with pytest.raises(ValueError, match="SSH config file does not exist"):
        ssh_config_for_server(config_dir / "client.toml", "backup.example.net", "192.0.2.42")


def test_client_ssh_rejects_plural_server_table(config_dir: Path) -> None:
    (config_dir / "client.toml").write_text('[ssh.servers."backup.example.net"]\nconfig = "custom ssh"\n', encoding="utf-8")

    with pytest.raises(ValueError, match=r"Use ssh\.server for server overrides"):
        ssh_config_for_server(config_dir / "client.toml", "backup.example.net", "192.0.2.42")


def test_backup_batch_window_defaults_to_two(config_dir: Path) -> None:
    assert backup_batch_window(read_client_config(config_dir / "client.toml")) == 2
    (config_dir / "client.toml").write_text("[ssh]\n", encoding="utf-8")
    assert backup_batch_window(read_client_config(config_dir / "client.toml")) == 2


@pytest.mark.parametrize("value", ("0", "-1", "true", '"2"'))
def test_backup_batch_window_rejects_non_positive_integers(config_dir: Path, value: str) -> None:
    (config_dir / "client.toml").write_text(f"[backup]\nmax_in_flight_batches = {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="backup.max_in_flight_batches must be a positive integer"):
        backup_batch_window(read_client_config(config_dir / "client.toml"))


def test_backup_retry_timeout_is_optional_and_independent_of_batch_size(config_dir: Path) -> None:
    client_config = config_dir / "client.toml"
    assert backup_retry_seconds(read_client_config(client_config)) == 60
    client_config.write_text('[backup]\nretry_timeout = "2m"\n', encoding="utf-8")
    assert backup_retry_seconds(read_client_config(client_config)) == 120
    assert backup_batch_window(read_client_config(config_dir / "client.toml")) == 2


@pytest.mark.parametrize("value", ('"0m"', '"-1m"', '"1x"', "60"))
def test_backup_retry_timeout_rejects_invalid_durations(config_dir: Path, value: str) -> None:
    client_config = config_dir / "client.toml"
    client_config.write_text(f"[backup]\nretry_timeout = {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"client\.toml: backup\.retry_timeout must be a positive duration"):
        read_client_config(client_config)


@pytest.mark.parametrize("value", ("0", "-1", "true", "3.0", '"3"'))
def test_last_snapshots_rejects_values_other_than_positive_integers(config_dir: Path, value: str) -> None:
    client_config = config_dir / "client.toml"
    client_config.write_text(f"[check]\nlast_snapshots = {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"client\.toml: check\.last_snapshots must be a positive integer"):
        read_client_config(client_config)


def test_client_rss_target_is_local_and_defaults_to_128_mib(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "read_text", lambda *args, **kwargs: "10000 8192")
    monkeypatch.setattr(os, "sysconf", lambda name: 4096)
    assert client_rss_headroom(read_client_config(config_dir / "client.toml")) == 96 * 1024**2

    client_file = config_dir / "client.toml"
    client_file.write_text("[common]\nmax_rss = 64\none_file_system = true\n", encoding="utf-8")
    assert client_rss_headroom(read_client_config(config_dir / "client.toml")) == 32 * 1024**2
    set_file = config_dir / "firstset.toml"
    assert load_backup_set(set_file)["common"] == {"paths": ["/source"], "one_file_system": True}

    client_file.write_text("[common]\nmax_rss = 16\n", encoding="utf-8")
    assert client_rss_headroom(read_client_config(config_dir / "client.toml")) == 0
    set_file.write_text(_SET_CONFIG + "max_rss = 64\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"common\.max_rss belongs in client\.toml"):
        load_backup_set(set_file)


@pytest.mark.parametrize("value", ("0", "-1", "true", '"128"'))
def test_client_rss_target_rejects_non_positive_integers(config_dir: Path, value: str) -> None:
    (config_dir / "client.toml").write_text(f"[common]\nmax_rss = {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"common\.max_rss must be a positive integer in MiB"):
        client_rss_headroom(read_client_config(config_dir / "client.toml"))


@pytest.mark.parametrize(
    ("content", "message"),
    (
        ("[unknown]\non = true\n", "unsupported tables"),
        ("common = true\n", "common must be a table"),
        ('[common]\npaths = ["/source"]\n', "common supports only"),
        ("[cleanup]\nunknown = true\n", "unsupported cleanup option"),
        ("[backup]\nmax_rss = 64\n", "backup supports only"),
        ("[check]\nlast_snapshot = 3\n", "check supports only last_snapshots"),
        ('[ssh]\nconfig = ""\n', "ssh.config must be a non-empty path"),
    ),
)
def test_client_config_rejects_options_that_would_be_ignored(config_dir: Path, content: str, message: str) -> None:
    path = config_dir / "client.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        read_client_config(path)


@pytest.mark.parametrize(("content", "message"), (("common = true\n", "common must be a table"), ("[common]\npaths = []\n", "common.paths must contain")))
def test_backup_set_requires_at_least_one_valid_source(config_dir: Path, content: str, message: str) -> None:
    path = config_dir / "firstset.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_backup_set(path, client_config={})


def test_client_disables_read_ahead_if_rss_is_unavailable(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "read_text", lambda *args, **kwargs: "unavailable")
    assert client_rss_headroom(read_client_config(config_dir / "client.toml")) == 0


@pytest.mark.parametrize("confirmation", ("Y", "y"))
def test_backup_confirmation_accepts_only_one_letter_y(confirmation: str) -> None:
    with patch("builtins.input", side_effect=("n", "Yes", "Y ", confirmation)) as answer:
        RepositoryOperations._confirm_state_backup()

    assert answer.call_count == 4
    assert all(call.args == ("Have you backed up the client state? [Y] ",) for call in answer.call_args_list)


@pytest.mark.parametrize(("selection", "message"), [("firstset,", "Empty backup set name"), ("client", "Unknown backup sets: client"), ("missing", "Unknown backup sets: missing")])
def test_select_backup_sets_rejects_bad_selection(config_dir: Path, selection: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        select_backup_sets(config_dir, [selection])


def test_select_backup_sets_reports_invalid_sets_and_keeps_valid_ones(config_dir: Path) -> None:
    (config_dir / "broken.toml").write_text("[common", encoding="utf-8")
    (config_dir / "invalid-retention.toml").write_text(_SET_CONFIG + "[retention]\nminutes = 30\n", encoding="utf-8")
    (config_dir / "conflicting.toml").write_text(_SET_CONFIG + 'mode = "pull"\n', encoding="utf-8")

    with patch.object(Log, "error") as error:
        assert select_backup_sets(config_dir) == ("firstset",)

    assert [call.args[1].name for call in error.call_args_list] == ["broken.toml", "conflicting.toml", "invalid-retention.toml"]


def test_select_backup_sets_requires_one_valid_set(config_dir: Path) -> None:
    (config_dir / "firstset.toml").write_text(_SET_CONFIG + "[retention]\nweeks = true\n", encoding="utf-8")

    with patch.object(Log, "error") as error, pytest.raises(ValueError, match="No valid backup sets"):
        select_backup_sets(config_dir)

    assert str(error.call_args.args[2]) == "Retention weeks must be a non-negative integer"


def test_backup_set_defaults_to_zstd(config_dir: Path) -> None:
    path = config_dir / "firstset.toml"
    path.write_text(_SET_CONFIG, encoding="utf-8")

    assert load_backup_set(path)["compression"] == {"algorithm": "zstd"}


def test_load_backup_set_applies_server_overrides_to_each_section(config_dir: Path) -> None:
    path = config_dir / "firstset.toml"
    path.write_text(
        _SET_CONFIG
        + """
[retention]
days = 7
[retention.server."backup-a.example.net"]
months = 12

[exclusions]
exclusions = ["*.tmp"]
exclusions_files = ["/source/ignore"]
[exclusions.server."backup-a.example.net"]
exclusions = ["*.cache"]

[cleanup]
auto-cleanup = true
[cleanup.server."backup-b.example.net"]
auto-cleanup = false

[compression]
algorithm = "zstd"
[compression.server."backup-a.example.net"]
algorithm = "lz4"
[compression.server."backup-b.example.net"]
algorithm = "none"

[scripts]
before-backup = ["default-preparation"]
[scripts.server."backup-a.example.net"]
after-backup = ["server-specific-cleanup"]
[scripts.server."backup-b.example.net"]
""",
        encoding="utf-8",
    )
    defaults = {
        "common": {"paths": ["/source"]},
        "retention": {"days": 7},
        "exclusions": {"exclusions": ["*.tmp"], "exclusions_files": ["/source/ignore"]},
        "cleanup": {"auto-cleanup": True},
        "compression": {"algorithm": "zstd"},
        "scripts": {"before-backup": ["default-preparation"]},
    }

    assert load_backup_set(path) == defaults
    assert load_backup_set(path, server="other.example.net") == defaults
    assert load_backup_set(path, server="backup-a.example.net") == defaults | {
        "retention": {"months": 12},
        "exclusions": {"exclusions": ["*.cache"]},
        "compression": {"algorithm": "lz4"},
        "scripts": {"after-backup": ["server-specific-cleanup"]},
    }
    assert load_backup_set(path, server="backup-b.example.net") == defaults | {
        "cleanup": {"auto-cleanup": False},
        "compression": {"algorithm": "none"},
        "scripts": {},
    }


def test_backup_set_inherits_client_defaults_and_replaces_whole_tables(config_dir: Path) -> None:
    client = config_dir / "client.toml"
    client.write_text(
        """
[common]
one_file_system = true
[exclusions]
exclusions = ["*.tmp"]
exclusions_files = ["client.ignore"]
exclude_if_present = [".nobackup"]
[exclusions.server."backup.example.net"]
exclude_if_present = [".skip-client"]
[retention]
days = 14
months = 2
[cleanup]
auto-cleanup = true
[compression]
algorithm = "lz4"
[compression.server."192.0.2.42"]
algorithm = "zstd"
padding = true
[scripts]
before-backup = ["client-before"]
after-backup = ["client-after"]
on-error = ["client-error"]
""",
        encoding="utf-8",
    )
    path = config_dir / "firstset.toml"
    default = load_backup_set(path)
    assert default["common"] == {"paths": ["/source"], "one_file_system": True}
    assert default["exclusions"] == {"exclusions": ["*.tmp"], "exclusions_files": ["client.ignore"], "exclude_if_present": [".nobackup"]}
    assert default["retention"] == {"days": 14, "months": 2}
    assert default["cleanup"] == {"auto-cleanup": True}
    assert load_backup_set(path, server="backup.example.net")["exclusions"] == {"exclude_if_present": [".skip-client"]}

    path.write_text(
        _SET_CONFIG
        + """
one_file_system = false
[exclusions]
[retention]
days = 3
[cleanup]
auto-cleanup = false
[compression]
algorithm = "none"
[scripts.server."backup.example.net"]
before-backup = ["set-before"]
after-backup = ["set-after"]
on-error = ["set-error"]
""",
        encoding="utf-8",
    )
    assert load_backup_set(path, server="backup.example.net", server_ip="192.0.2.42") == {
        "common": {"paths": ["/source"], "one_file_system": False},
        "exclusions": {},
        "retention": {"days": 3},
        "cleanup": {"auto-cleanup": False},
        "compression": {"algorithm": "none", "padding": True},
        "scripts": {"before-backup": ["client-before", "set-before"], "after-backup": ["set-after", "client-after"], "on-error": ["set-error", "client-error"]},
    }


def test_saving_ssh_override_preserves_backup_defaults_and_script_overrides(config_dir: Path) -> None:
    path = config_dir / "client.toml"
    text = r"""
[backup]
max_in_flight_batches = 3
[common]
one_file_system = true
[exclusions]
exclusions_files = ["my rules"]
[retention]
days = 7
[cleanup]
auto-cleanup = true
[compression]
padding = false
[scripts]
before-backup = ["prepare"]
after-backup = ["clean up"]
[scripts.server."backup.example.net"]
on-error = ["melden 🛠", "marker\u007f"]
[scripts.server."192.0.2.42"]
"""
    path.write_text(text, encoding="utf-8")
    ssh_config = config_dir / "ssh config"
    save_server_ssh_config(config_dir, "backup.example.net", "192.0.2.42", ssh_config)

    assert loads(path.read_text(encoding="utf-8")) == loads(text) | {"ssh": {"server": {"backup.example.net": {"config": str(ssh_config)}}}}


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ('[common.server."backup-b.example.net"]\npaths = ["/other"]', "common does not support server overrides"),
        ('[cleanup.server."backup-b.example.net"]\nauto-cleanup = "yes"', "cleanup.auto-cleanup must be a boolean"),
        ('[exclusions.server."backup-b.example.net"]\nexclusions = [123]', "exclusions.exclusions must be a list"),
        ('[exclusions.servers."backup-b.example.net"]\nexclusions = ["*.cache"]', r"Use exclusions\.server for server overrides"),
        ("[[compression]]", "compression must be a table"),
        ("[compression]\nlevel = 8", "compression supports only algorithm"),
        ("[compression]\nalgorithm = 2", r"compression\.algorithm must be none, lz4, or zstd"),
        ('[compression.server."backup-b.example.net"]\nalgorithm = "gzip"', r"compression\.algorithm must be none, lz4, or zstd"),
        ('[compression]\npadding = "on"', r"compression\.padding must be a boolean"),
        ("one_file_system = 1", r"common\.one_file_system must be a boolean"),
        ('[exclusions]\nexclude_if_present = ["nested/.skip"]', r"exclusions\.exclude_if_present must contain file names"),
        ('[scripts]\nbefore-backup = "script"', r"scripts\.before-backup must be a list"),
        ("[scripts]\nwhen = []", "Unknown script phase: when"),
        ("[scripts]\nserver = []", "scripts.server must be a table"),
        ('[scripts.server]\nbackup = "example"', "scripts.server entries need a server name and a table"),
    ],
)
def test_load_backup_set_validates_all_overrides(config_dir: Path, override: str, message: str) -> None:
    path = config_dir / "firstset.toml"
    path.write_text(_SET_CONFIG + override, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        load_backup_set(path, server="backup-a.example.net")
