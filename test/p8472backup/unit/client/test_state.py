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
    for name in ("firstset", "second.set"):
        (config_directory / f"{name}.toml").write_text('[common]\npaths = ["/source"]\n', encoding="utf-8")
    monkeypatch.setenv("8472BACKUP_CONFIG_DIR", str(config_directory))
    user_input = 'example "🔑"\\\n\x7f'
    args = ["init", "BACKUP.EXAMPLE.NET.", "--dev", f"--passphrase={user_input}"]
    path = dev_home / ".state" / "8472backup" / "backup.example.net.toml"

    with patch("builtins.input", return_value="Y"), patch.object(Log, "configure"), patch.object(Log, "info") as info, patch.object(Log, "error") as error, patch.object(main, "_init_repository"):
        main.main(args)
        original = path.read_bytes()
        main.main(args)
        assert path.read_bytes() == original
        info.assert_not_called()
        error.assert_not_called()

    saved = tomllib.loads(original.decode())
    assert saved["server"] == {"fqdn": "backup.example.net", "ip": "192.0.2.42", "mode": "pull"}
    assert "mode" not in saved["client"]
    assert S_IMODE(path.parent.stat().st_mode) == 0o700
    assert S_IMODE(path.stat().st_mode) == 0o600
    key = saved["client"]["default_key_id"]
    assert saved["key_domains"] == {key: {"passphrase": user_input}}
    assert set(saved["backup_sets"]) == {"firstset", "second.set"}
    assert all(backup_set["key_id"] == key for backup_set in saved["backup_sets"].values())
    ids = {saved["client"]["client_id"], key, *(backup_set["id"] for backup_set in saved["backup_sets"].values())}
    assert len(ids) == 4 and all(UUID(value).version == 4 for value in ids)


def test_dev_state_uses_ip_and_generates_passphrase(dev_home: Path) -> None:
    path, _ = state.prepare_client_state("192.0.2.42", ("firstset",), dev=True)

    assert path == dev_home / ".state" / "8472backup" / "192.0.2.42.toml"
    saved = tomllib.loads(path.read_text(encoding="utf-8"))
    assert saved["server"] == {"ip": "192.0.2.42", "mode": "pull"}
    assert len(saved["key_domains"][saved["client"]["default_key_id"]]["passphrase"]) == 64


def test_set_mode_reports_matching_mode_without_a_request(dev_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path, _ = state.prepare_client_state("backup.example.net", ("firstset",), dev=True)
    original = path.read_bytes()

    with patch.object(Log, "configure"), patch.object(main, "_set_server_mode") as request:
        main.main(["set-mode", "pull", "--dev"])

    request.assert_not_called()
    assert capsys.readouterr().out == "Backup mode for backup.example.net is already pull.\n"
    assert path.read_bytes() == original


def test_select_existing_state_by_name_or_ip(dev_home: Path) -> None:
    first, first_state = state.prepare_client_state("first.example.net", ("firstset",), dev=True)
    with state.locked_client_state(first_state.ip, dev=True) as (path, selected, _):
        assert (path, selected) == (first, first_state)

    second, second_state = state.prepare_client_state("second.example.net", ("firstset",), dev=True)
    with state.locked_client_state("SECOND.EXAMPLE.NET.", dev=True) as (path, selected, _):
        assert (path, selected) == (second, second_state)
    with pytest.raises(ValueError, match="specify --server"), state.locked_client_state(None, dev=True):
        pytest.fail("A server must be selected when multiple states exist")
    with pytest.raises(ValueError, match="specify the server FQDN"), state.locked_client_state(first_state.ip, dev=True):
        pytest.fail("A shared IP must not select a server")
    with pytest.raises(ValueError, match="No client state for server"), state.locked_client_state("absent.example.net", dev=True):
        pytest.fail("An unregistered server must not select a state")


def test_set_mode_requires_a_stored_mode(dev_home: Path) -> None:
    path, _ = state.prepare_client_state("backup.example.net", ("firstset",), dev=True)
    path.write_text(path.read_text(encoding="utf-8").replace('mode = "pull"\n', ""), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid client state"), state.locked_client_state(None, dev=True):
        pytest.fail("A mode change requires a known starting mode")


@pytest.mark.parametrize("legacy_mode", (None, state.BackupMode.PUSH))
def test_dev_state_migrates_mode_to_server(dev_home: Path, legacy_mode: state.BackupMode | None) -> None:
    path, _ = state.prepare_client_state("backup.example.net", ("firstset",), dev=True)
    legacy = path.read_text(encoding="utf-8").replace('mode = "pull"\n', "")
    if legacy_mode is not None:
        legacy = legacy.replace("[client]\n", f'[client]\nmode = "{legacy_mode}"\n')
    path.write_text(legacy, encoding="utf-8")

    if legacy_mode is not None:
        with pytest.raises(ValueError, match="Requested backup mode pull does not match the existing state"):
            state.prepare_client_state("backup.example.net", ("firstset",), dev=True)
        assert path.read_text(encoding="utf-8") == legacy

    updated_path, updated_state = state.prepare_client_state("backup.example.net", ("firstset",), dev=True, mode=state.BackupMode.PUSH)

    assert updated_path == path
    assert updated_state.mode is state.BackupMode.PUSH
    expected = tomllib.loads(legacy)
    expected["client"].pop("mode", None)
    expected["server"]["mode"] = "push"
    assert tomllib.loads(path.read_text(encoding="utf-8")) == expected
    assert S_IMODE(path.stat().st_mode) == 0o600


def test_dev_state_reports_conflicts_without_overwriting(dev_home: Path) -> None:
    path, _ = state.prepare_client_state("backup.example.net", ("firstset",), "original", dev=True)
    original = path.read_bytes()

    with pytest.raises(ValueError, match="Selected backup sets do not match"):
        state.prepare_client_state("backup.example.net", ("second",), "original", dev=True)
    with pytest.raises(ValueError, match="Passphrase does not match"):
        state.prepare_client_state("backup.example.net", ("firstset",), "different", dev=True)
    with pytest.raises(ValueError, match="Requested backup mode push does not match the existing state"):
        state.prepare_client_state("backup.example.net", ("firstset",), dev=True, mode=state.BackupMode.PUSH)

    assert path.read_bytes() == original


def test_dev_state_does_not_replace_invalid_file(dev_home: Path) -> None:
    path, _ = state.prepare_client_state("backup.example.net", ("firstset",), dev=True)
    path.write_text("[server", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid client state"):
        state.prepare_client_state("backup.example.net", ("firstset",), dev=True)
    assert path.read_text(encoding="utf-8") == "[server"


@pytest.mark.parametrize(("directory", "bad_mode", "required"), [(True, 0o750, "0700"), (False, 0o640, "0600")])
def test_dev_state_rejects_wrong_permissions(dev_home: Path, directory: bool, bad_mode: int, required: str) -> None:
    path, _ = state.prepare_client_state("backup.example.net", ("firstset",), dev=True)
    target = path.parent if directory else path
    target.chmod(bad_mode)

    with pytest.raises(PermissionError, match=rf"mode {required}: .*{target.name}$"):
        state.prepare_client_state("backup.example.net", ("firstset",), dev=True)

    assert S_IMODE(target.stat().st_mode) == bad_mode


def test_production_state_rejects_wrong_root_permissions(dev_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = dev_home / "8472backup"
    root.mkdir()
    root.chmod(0o755)
    directory = root / "state"
    monkeypatch.setattr(state, "_STATE_DIRECTORY", directory)

    with pytest.raises(PermissionError, match=r"mode 0700: .*8472backup$"):
        state.prepare_client_state("backup.example.net", ("firstset",), dev=False)

    assert not directory.exists()


@pytest.mark.parametrize("invalid", ['"backup"', "true"])
def test_dev_state_does_not_replace_invalid_mode(dev_home: Path, invalid: str) -> None:
    path, _ = state.prepare_client_state("backup.example.net", ("firstset",), dev=True)
    original = path.read_text(encoding="utf-8").replace('mode = "pull"', f"mode = {invalid}")
    path.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match="Invalid client state"):
        state.prepare_client_state("backup.example.net", ("firstset",), dev=True)

    assert path.read_text(encoding="utf-8") == original
