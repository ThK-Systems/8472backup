from pathlib import Path
from unittest.mock import patch

import pytest

from p8472backup.client import main
from p8472backup.client.config import BackupMode, InitConfig, load_init_config
from p8472backup.common.log import Log


def test_find_config_dir_uses_priority_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    override = tmp_path / "override"
    user_config = tmp_path / ".config" / "8472backup"
    legacy_config = tmp_path / ".8472backup"
    system_config = tmp_path / "etc" / "8472backup"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("8472BACKUP_CONFIG_DIR", "~/override")
    monkeypatch.setattr(main, "_SYSTEM_CONFIG_DIR", system_config)

    directories = (override, user_config, legacy_config, system_config)
    for directory in directories:
        directory.mkdir(parents=True)
        (directory / "set.toml").touch()

    (user_config / "nested.toml").mkdir()
    (user_config / "nested.toml" / "set.toml").touch()
    (legacy_config / "README").touch()

    for directory in directories:
        assert main.find_config_dir() == directory
        (directory / "set.toml").unlink()

    assert main.find_config_dir() is None


def test_find_config_dir_skips_missing_and_non_directory_locations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    override = tmp_path / "override"
    override.touch()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("8472BACKUP_CONFIG_DIR", str(override))
    monkeypatch.setattr(main, "_SYSTEM_CONFIG_DIR", tmp_path / "missing")

    legacy_config = tmp_path / ".8472backup"
    legacy_config.mkdir()
    (legacy_config / "set.toml").touch()

    assert main.find_config_dir() == legacy_config


_SET_CONFIG = '[common]\npaths = ["/source"]\n'


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    (tmp_path / "client.toml").write_text('[common]\nmode = "push"\n', encoding="utf-8")
    (tmp_path / "firstset.toml").write_text(_SET_CONFIG, encoding="utf-8")
    return tmp_path


def test_load_init_config_selects_all_set_files(config_dir: Path) -> None:
    saved = config_dir / "second.toml.save"
    saved.write_text(_SET_CONFIG + '[retention]\nhours = 8\n[retention.servers."backup-a.example.net"]\nmonths = 12\nquarters = 4\n', encoding="utf-8")
    (config_dir / "second.toml").symlink_to(saved)

    assert load_init_config(config_dir) == InitConfig(BackupMode.PUSH, ("firstset", "second"))


def test_init_collects_repeated_comma_separated_options(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("second", "third", "unused"):
        (config_dir / f"{name}.toml").write_text(_SET_CONFIG, encoding="utf-8")
    monkeypatch.setenv("8472BACKUP_CONFIG_DIR", str(config_dir))

    with (
        patch.object(Log, "configure"),
        patch.object(Log, "info") as info,
        patch.object(Log, "error") as error,
        patch.object(main, "prepare_dev_state") as prepare_state,
        pytest.raises(SystemExit) as failure,
    ):
        main.main(["init", "--dev", "backup.example.net", "--sets", "second,firstset", "--sets", "firstset, third"])

    assert failure.value.code == 1
    prepare_state.assert_called_once_with("backup.example.net", ("second", "firstset", "third"), None)
    info.assert_not_called()
    error.assert_called_once_with("%s failed: %s", "Init", "Repository initialization is not implemented yet")


@pytest.mark.parametrize(("selection", "message"), [("firstset,", "Empty backup set name"), ("client", "Unknown backup sets: client"), ("missing", "Unknown backup sets: missing")])
def test_load_init_config_rejects_bad_selection(config_dir: Path, selection: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        load_init_config(config_dir, [selection])


@pytest.mark.parametrize(
    "contents",
    [
        '[common]\nmode = "backup"\n',
        "[common]\nmode = pull\n",
        "[common]\nmode = true\n",
    ],
)
def test_load_init_config_rejects_invalid_client_mode(config_dir: Path, contents: str) -> None:
    (config_dir / "client.toml").write_text(contents, encoding="utf-8")

    with pytest.raises(ValueError, match=r"client\.toml:"):
        load_init_config(config_dir)


def test_load_init_config_reports_invalid_sets_and_keeps_valid_ones(config_dir: Path) -> None:
    (config_dir / "broken.toml").write_text("[common", encoding="utf-8")
    (config_dir / "invalid-retention.toml").write_text(_SET_CONFIG + "[retention]\nminutes = 30\n", encoding="utf-8")
    (config_dir / "conflicting.toml").write_text(_SET_CONFIG + 'mode = "pull"\n', encoding="utf-8")

    with patch.object(Log, "error") as error:
        assert load_init_config(config_dir).backup_sets == ("firstset",)

    assert [call.args[1].name for call in error.call_args_list] == ["broken.toml", "conflicting.toml", "invalid-retention.toml"]


def test_load_init_config_requires_one_valid_set(config_dir: Path) -> None:
    (config_dir / "firstset.toml").write_text(_SET_CONFIG + "[retention]\nweeks = true\n", encoding="utf-8")

    with patch.object(Log, "error") as error, pytest.raises(ValueError, match="No valid backup sets"):
        load_init_config(config_dir)

    assert str(error.call_args.args[2]) == "Retention weeks must be a non-negative integer"
