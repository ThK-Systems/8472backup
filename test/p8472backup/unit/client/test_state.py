import tomllib
from pathlib import Path
from socket import AF_INET, SOCK_STREAM
from stat import S_IMODE
from unittest.mock import patch
from uuid import UUID

import pytest

from p8472backup.client import main, state
from p8472backup.common.log import Log


@pytest.fixture
def dev_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(state, "getaddrinfo", lambda *args, **kwargs: [(AF_INET, SOCK_STREAM, 0, "", ("192.0.2.42", 0))])
    monkeypatch.setattr(state, "getfqdn", lambda host: host)
    return tmp_path


def test_init_dev_creates_and_reuses_state(dev_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_directory = dev_home / "config"
    config_directory.mkdir()
    (config_directory / "client.toml").write_text('[common]\nmode = "pull"\n', encoding="utf-8")
    for name in ("firstset", "second.set"):
        (config_directory / f"{name}.toml").write_text('[common]\npaths = ["/source"]\n', encoding="utf-8")
    monkeypatch.setenv("8472BACKUP_CONFIG_DIR", str(config_directory))
    user_input = 'example "🔑"\\\n\x7f'
    args = ["init", "BACKUP.EXAMPLE.NET.", "--dev", f"--passphrase={user_input}"]
    path = dev_home / ".state" / "8472backup" / "backup.example.net.toml"

    with patch.object(Log, "configure"), patch.object(Log, "info") as info, patch.object(Log, "error") as error:
        with pytest.raises(SystemExit) as failure:
            main.main(args)
        assert failure.value.code == 1
        original = path.read_bytes()
        with pytest.raises(SystemExit) as failure:
            main.main(args)
        assert failure.value.code == 1
        assert path.read_bytes() == original
        info.assert_not_called()
        assert all(user_input not in str(arg) for call in error.call_args_list for arg in call.args)

    saved = tomllib.loads(original.decode())
    assert saved["server"] == {"fqdn": "backup.example.net", "ip": "192.0.2.42"}
    assert S_IMODE(path.stat().st_mode) == 0o600
    key = saved["client"]["default_key_id"]
    assert saved["key_domains"] == {key: {"passphrase": user_input}}
    assert set(saved["backup_sets"]) == {"firstset", "second.set"}
    assert all(backup_set["key_id"] == key for backup_set in saved["backup_sets"].values())
    ids = {saved["client"]["client_id"], key, *(backup_set["id"] for backup_set in saved["backup_sets"].values())}
    assert len(ids) == 4 and all(UUID(value).version == 4 for value in ids)


def test_dev_state_uses_ip_and_generates_passphrase(dev_home: Path) -> None:
    path = state.prepare_dev_state("192.0.2.42", ("firstset",))

    assert path == dev_home / ".state" / "8472backup" / "192.0.2.42.toml"
    saved = tomllib.loads(path.read_text(encoding="utf-8"))
    assert saved["server"] == {"ip": "192.0.2.42"}
    assert len(saved["key_domains"][saved["client"]["default_key_id"]]["passphrase"]) == 64


def test_dev_state_reports_conflicts_without_overwriting(dev_home: Path) -> None:
    path = state.prepare_dev_state("backup.example.net", ("firstset",), "original")
    original = path.read_bytes()

    with pytest.raises(ValueError, match="Selected backup sets do not match"):
        state.prepare_dev_state("backup.example.net", ("second",), "original")
    with pytest.raises(ValueError, match="Passphrase does not match"):
        state.prepare_dev_state("backup.example.net", ("firstset",), "different")

    assert path.read_bytes() == original


def test_dev_state_does_not_replace_invalid_file(dev_home: Path) -> None:
    path = state.prepare_dev_state("backup.example.net", ("firstset",))
    path.write_text("[server", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid client state"):
        state.prepare_dev_state("backup.example.net", ("firstset",))
    assert path.read_text(encoding="utf-8") == "[server"
