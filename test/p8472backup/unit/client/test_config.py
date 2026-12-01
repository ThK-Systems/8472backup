from pathlib import Path

import pytest

from p8472backup.client import main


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
