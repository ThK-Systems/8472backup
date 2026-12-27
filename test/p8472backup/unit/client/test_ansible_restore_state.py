import json
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def restore_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    pytest.importorskip("ansible")
    monkeypatch.setenv("ANSIBLE_HOME", str(tmp_path / "ansible"))
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "ansible-collection"))
    return import_module("plugins.modules.restorestate")


@pytest.fixture
def state_directory(tmp_path: Path) -> Path:
    directory = tmp_path / "8472backup/state"
    directory.parent.mkdir(mode=0o700)
    directory.mkdir(mode=0o700)
    return directory


def test_restore_state_backs_up_current_files_and_is_idempotent(restore_module: ModuleType, state_directory: Path) -> None:
    old_files = {"primary.toml": "# old\r\n", "other.toml": "# other\n"}
    for name, text in old_files.items():
        path = state_directory / name
        path.write_bytes(text.encode())
        path.chmod(0o600)
    incoming = {"primary.toml": "# restored\r\n", "offsite.toml": "# new\n"}

    changed, backup = restore_module.restore_state(state_directory, incoming, backup=True)
    assert changed
    assert backup.parent == state_directory
    assert backup.name.startswith("backup-")
    assert backup.stat().st_mode & 0o777 == 0o700
    assert {path.name: path.read_bytes() for path in backup.iterdir()} == {name: text.encode() for name, text in old_files.items()}
    for name, text in (old_files | incoming).items():
        path = state_directory / name
        assert path.read_bytes() == text.encode()
        assert path.stat().st_mode & 0o777 == 0o600

    assert restore_module.restore_state(state_directory, incoming, backup=True) == (False, None)
    assert list(state_directory.glob("backup-*")) == [backup]


def test_restore_state_creates_a_fresh_state_and_can_skip_backup(restore_module: ModuleType, tmp_path: Path) -> None:
    directory = tmp_path / "8472backup/state"
    assert restore_module.restore_state(directory, {"primary.toml": "# first\n"}, backup=True) == (True, None)
    assert directory.stat().st_mode & 0o777 == 0o700
    assert directory.parent.stat().st_mode & 0o777 == 0o700
    assert restore_module.restore_state(directory, {"primary.toml": "# second\n"}, backup=False) == (True, None)
    assert (directory / "primary.toml").read_text() == "# second\n"
    assert not list(directory.glob("backup-*"))


def test_restore_user_state_accepts_a_searchable_state_home(restore_module: ModuleType, tmp_path: Path) -> None:
    directory = tmp_path / ".local/state/8472backup"
    directory.parent.mkdir(mode=0o755, parents=True)
    assert restore_module.restore_state(directory, {"primary.toml": "# first\n"}, backup=True, private_parent=False) == (True, None)
    assert directory.stat().st_mode & 0o777 == 0o700
    assert (directory / "primary.toml").stat().st_mode & 0o777 == 0o600


def test_restore_state_rejects_an_unsafe_filename_before_creating_state(restore_module: ModuleType, tmp_path: Path) -> None:
    directory = tmp_path / "8472backup/state"
    with pytest.raises(ValueError, match="Invalid state filename"):
        restore_module.restore_state(directory, {"../client.toml": "# invalid\n"}, backup=True)
    assert not directory.parent.exists()


def test_restore_state_rolls_back_after_a_failed_replacement(restore_module: ModuleType, state_directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = state_directory / "primary.toml"
    original.write_text("# existing\n")
    original.chmod(0o600)
    replace = Path.replace

    def replace_once(source: Path, target: Path) -> Path:
        if target.name == "offsite.toml":
            raise OSError("replacement failed")
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", replace_once)
    with pytest.raises(OSError, match="replacement failed"):
        restore_module.restore_state(state_directory, {"primary.toml": "# changed\n", "offsite.toml": "# new\n"}, backup=False)
    assert list(state_directory.iterdir()) == [original]
    assert original.read_text() == "# existing\n"


def test_restore_action_reads_vault_and_suppresses_module_payload(restore_module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = import_module("plugins.action.restorestate")
    vault_api = import_module("ansible.parsing.vault")
    vault = vault_api.VaultLib([("backup", vault_api.VaultSecret(b"test-vault-password"))])
    path = tmp_path / "client.yml"
    state = {"primary.toml": '[server]\nip = "192.0.2.1"\n[client]\nclient_id = "00000000-0000-0000-0000-000000000001"\n'}
    encrypted = vault.encrypt(json.dumps({"p8472backup_state": state}).encode())
    path.write_bytes(encrypted)
    task = SimpleNamespace(args={"vault_file": str(path)}, async_val=0, check_mode=False, no_log=False)
    action = plugin.ActionModule(task, SimpleNamespace(_shell=SimpleNamespace(tmpdir=str(tmp_path))), None, SimpleNamespace(_vault=vault, path_dwim=Path), None)

    def run_module(**kwargs: object) -> dict[str, object]:
        assert task.no_log
        assert kwargs["module_args"] == {"state": state, "backup": True}
        return {"changed": True, "backup_directory": "/backup", "invocation": {"state": state}}

    remote = Mock(side_effect=run_module)
    monkeypatch.setattr(action, "_execute_module", remote)
    assert action.run() == {"changed": True, "backup_directory": "/backup"}
    assert task.no_log is False
    assert path.read_bytes() == encrypted

    path.write_bytes(vault.encrypt(json.dumps({"p8472backup_state": {"primary.toml": "invalid"}}).encode()))
    with pytest.raises(plugin.AnsibleActionFail, match="Invalid client state"):
        action.run()
    assert remote.call_count == 1
