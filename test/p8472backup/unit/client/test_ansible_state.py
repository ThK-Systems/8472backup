import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


@pytest.fixture
def collection_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    pytest.importorskip("ansible")
    monkeypatch.setenv("ANSIBLE_HOME", str(tmp_path / "ansible"))
    path = Path(__file__).resolve().parents[4] / "ansible-collection/plugins/module_utils/client.py"
    spec = spec_from_file_location("collection_client", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_vault_keeps_state_from_each_server_and_is_idempotent(collection_client: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = collection_client.VaultLib([("backup", collection_client.VaultSecret(b"test-vault-password"))])
    action = SimpleNamespace(_loader=SimpleNamespace(_vault=vault))
    state = {"backup.example.net.toml": "# primary\n"}
    monkeypatch.setattr(collection_client, "read_state", lambda *_: state.copy())
    path = tmp_path / "client.yml"

    assert collection_client.save_state(action, {}, path) == (True, state)
    state["backup-dr.example.net.toml"] = "# off-site\r\n"
    assert collection_client.save_state(action, {}, path) == (True, state)
    saved = path.read_bytes()
    assert saved.startswith(b"$ANSIBLE_VAULT;1.2;AES256;backup\n")
    assert json.loads(vault.decrypt(saved)) == {"p8472backup_state": state}
    assert collection_client.save_state(action, {}, path) == (False, state)
    assert path.read_bytes() == saved
    assert path.stat().st_mode & 0o777 == 0o600


def test_vault_keeps_recovery_copy_when_client_has_no_final_state(collection_client: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = collection_client.VaultLib([("backup", collection_client.VaultSecret(b"test-vault-password"))])
    action = SimpleNamespace(_loader=SimpleNamespace(_vault=vault))
    path = tmp_path / "client.yml"
    previous = vault.encrypt(b'{"p8472backup_state": {"backup.example.net.toml": "# saved"}}')
    path.write_bytes(previous)
    monkeypatch.setattr(collection_client, "read_state", lambda *_: {})

    with pytest.raises(collection_client.AnsibleActionFail, match="No finalized client state"):
        collection_client.save_state(action, {}, path)
    assert path.read_bytes() == previous


def test_vault_refuses_to_replace_other_variables(collection_client: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = collection_client.VaultLib([("backup", collection_client.VaultSecret(b"test-vault-password"))])
    action = SimpleNamespace(_loader=SimpleNamespace(_vault=vault))
    path = tmp_path / "secrets.yml"
    previous = vault.encrypt(b'{"other_variable": "keep"}')
    path.write_bytes(previous)
    monkeypatch.setattr(collection_client, "read_state", lambda *_: {"backup.example.net.toml": "# state"})

    with pytest.raises(collection_client.AnsibleActionFail, match="dedicated p8472backup_state"):
        collection_client.save_state(action, {}, path)
    assert path.read_bytes() == previous
