from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest

from p8472backup.client import config, main, repository_operations
from p8472backup.client.config import backup_batch_window, load_backup_set, save_server_ssh_config, select_backup_sets, ssh_config_for_server
from p8472backup.client.repository_operations import RepositoryOperations
from p8472backup.client.state import BackupMode
from p8472backup.common.log import Log


def test_find_config_dir_uses_priority_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    override = tmp_path / "override"
    user_config = tmp_path / ".config" / "8472backup"
    legacy_config = tmp_path / ".8472backup"
    system_config = tmp_path / "etc" / "8472backup"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("8472BACKUP_CONFIG_DIR", "~/override")
    monkeypatch.setattr(config, "_SYSTEM_CONFIG_DIR", system_config)

    directories = (override, user_config, legacy_config, system_config)
    for directory in directories:
        directory.mkdir(parents=True)
        (directory / "set.toml").touch()

    (user_config / "nested.toml").mkdir()
    (user_config / "nested.toml" / "set.toml").touch()
    (legacy_config / "README").touch()

    for directory in directories:
        assert config.find_config_dir() == directory
        (directory / "set.toml").unlink()

    assert config.find_config_dir() is None


def test_find_config_dir_accepts_client_config_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("8472BACKUP_CONFIG_DIR", str(tmp_path))
    (tmp_path / "client.toml").write_text("[ssh]\n", encoding="utf-8")
    assert config.find_config_dir() == tmp_path


def test_find_config_dir_skips_missing_and_non_directory_locations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    override = tmp_path / "override"
    override.touch()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("8472BACKUP_CONFIG_DIR", str(override))
    monkeypatch.setattr(config, "_SYSTEM_CONFIG_DIR", tmp_path / "missing")

    legacy_config = tmp_path / ".8472backup"
    legacy_config.mkdir()
    (legacy_config / "set.toml").touch()

    assert config.find_config_dir() == legacy_config


_SET_CONFIG = '[common]\npaths = ["/source"]\n'


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    (tmp_path / "firstset.toml").write_text(_SET_CONFIG, encoding="utf-8")
    return tmp_path


def test_select_backup_sets_includes_symlinks_and_ignores_client_config(config_dir: Path) -> None:
    (config_dir / "client.toml").write_text("[common", encoding="utf-8")
    saved = config_dir / "second.toml.save"
    saved.write_text(_SET_CONFIG + '[retention]\nhours = 8\n[retention.server."backup-a.example.net"]\nmonths = 12\nquarters = 4\n', encoding="utf-8")
    (config_dir / "second.toml").symlink_to(saved)

    assert select_backup_sets(config_dir) == ("firstset", "second")


@pytest.mark.parametrize(("mode_options", "mode"), [((), BackupMode.PULL), (("--push",), BackupMode.PUSH)])
def test_init_collects_repeated_comma_separated_options(config_dir: Path, monkeypatch: pytest.MonkeyPatch, mode_options: tuple[str, ...], mode: BackupMode) -> None:
    for name in ("second", "third", "unused"):
        (config_dir / f"{name}.toml").write_text(_SET_CONFIG, encoding="utf-8")
    monkeypatch.setenv("8472BACKUP_CONFIG_DIR", str(config_dir))

    state = object()
    with (
        patch("builtins.input", return_value="Y"),
        patch.object(Log, "configure"),
        patch.object(Log, "info") as info,
        patch.object(Log, "error") as error,
        patch.object(repository_operations, "prepare_client_state", return_value=nullcontext((config_dir, state))) as prepare_state,
        patch.object(RepositoryOperations, "_init_repository") as initialize,
    ):
        main.main(["init", "--dev", "backup.example.net", "--sets", "second,firstset", "--sets", "firstset, third", *mode_options])

    prepare_state.assert_called_once_with("backup.example.net", ("second", "firstset", "third"), None, dev=True, mode=mode, client_id=None)
    initialize.assert_awaited_once_with("backup.example.net", state, dev=True, skip_ssh=False, ssh_config=None)
    info.assert_not_called()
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
    assert backup_batch_window(config_dir) == 4
    assert ssh_config_for_server(config_dir, "backup.example.net", "192.0.2.42") == custom
    assert ssh_config_for_server(config_dir, "other.example.net", "192.0.2.42") == default
    assert ssh_config_for_server(config_dir, "other.example.net", "192.0.2.43") is None
    custom.unlink()
    with pytest.raises(ValueError, match="SSH config file does not exist"):
        ssh_config_for_server(config_dir, "backup.example.net", "192.0.2.42")


def test_client_ssh_rejects_plural_server_table(config_dir: Path) -> None:
    (config_dir / "client.toml").write_text('[ssh.servers."backup.example.net"]\nconfig = "custom ssh"\n', encoding="utf-8")

    with pytest.raises(ValueError, match=r"Use ssh\.server for server overrides"):
        ssh_config_for_server(config_dir, "backup.example.net", "192.0.2.42")


def test_backup_batch_window_defaults_to_two(config_dir: Path) -> None:
    assert backup_batch_window(config_dir) == 2
    (config_dir / "client.toml").write_text("[ssh]\n", encoding="utf-8")
    assert backup_batch_window(config_dir) == 2


@pytest.mark.parametrize("value", ("0", "-1", "true", '"2"'))
def test_backup_batch_window_rejects_non_positive_integers(config_dir: Path, value: str) -> None:
    (config_dir / "client.toml").write_text(f"[backup]\nmax_in_flight_batches = {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="backup.max_in_flight_batches must be a positive integer"):
        backup_batch_window(config_dir)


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
before = ["default-preparation"]
[scripts.server."backup-a.example.net"]
after = ["server-specific-cleanup"]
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
        "scripts": {"before": ["default-preparation"]},
    }

    assert load_backup_set(path) == defaults
    assert load_backup_set(path, server="other.example.net") == defaults
    assert load_backup_set(path, server="backup-a.example.net") == defaults | {
        "retention": {"months": 12},
        "exclusions": {"exclusions": ["*.cache"]},
        "compression": {"algorithm": "lz4"},
        "scripts": {"after": ["server-specific-cleanup"]},
    }
    assert load_backup_set(path, server="backup-b.example.net") == defaults | {
        "cleanup": {"auto-cleanup": False},
        "compression": {"algorithm": "none"},
        "scripts": {},
    }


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
        ("[scripts]\nserver = []", "scripts.server must be a table"),
        ('[scripts.server]\nbackup = "example"', "scripts.server entries need a server name and a table"),
    ],
)
def test_load_backup_set_validates_all_overrides(config_dir: Path, override: str, message: str) -> None:
    path = config_dir / "firstset.toml"
    path.write_text(_SET_CONFIG + override, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        load_backup_set(path, server="backup-a.example.net")
