import json
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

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


@pytest.mark.parametrize(("uid", "path"), (("0", "/var/lib/8472backup/state"), ("1000", "~/.local/state/8472backup")))
def test_read_state_selects_the_remote_account_directory(collection_client: ModuleType, monkeypatch: pytest.MonkeyPatch, uid: str, path: str) -> None:
    remote = Mock(side_effect=[{"stdout": f"{uid}\n"}, {"stat": {"exists": True, "isdir": True}}, {"files": []}])
    monkeypatch.setattr(collection_client, "remote", remote)

    assert collection_client.read_state(Mock(), {}) == {}
    assert remote.call_args_list[1].kwargs["path"] == path
    assert remote.call_args_list[2].kwargs["paths"] == [path]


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


def test_vault_keeps_recovery_copy_when_one_server_state_is_missing(collection_client: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = collection_client.VaultLib([("backup", collection_client.VaultSecret(b"test-vault-password"))])
    action = SimpleNamespace(_loader=SimpleNamespace(_vault=vault))
    state = {"backup.example.net.toml": "# primary\n", "backup-dr.example.net.toml": "# off-site\n"}
    monkeypatch.setattr(collection_client, "read_state", lambda *_: state.copy())
    path = tmp_path / "client.yml"
    collection_client.save_state(action, {}, path)
    previous = path.read_bytes()

    del state["backup-dr.example.net.toml"]
    with pytest.raises(collection_client.AnsibleActionFail, match=r"Missing client state files: backup-dr\.example\.net\.toml"):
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


def test_init_rejects_retired_set_before_writing_config(collection_client: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "ansible-collection"))
    plugin = import_module("plugins.action.init")
    server = "backup.example.net"
    client_id = "00000000-0000-0000-0000-000000000001"
    state = {f"{server}.toml": f'[server]\nfqdn = "{server}"\n[client]\nclient_id = "{client_id}"\n[backup_sets.logs]\ndeleted = true\n'}
    vault = collection_client.VaultLib([("backup", collection_client.VaultSecret(b"test-vault-password"))])
    args = {
        "server": server,
        "uuid": client_id,
        "config_template": "client.toml.j2",
        "sets": {"logs": "logs.toml.j2"},
        "vault_file": str(tmp_path / "client.yml"),
        "config_dir": "/etc/8472backup",
    }
    task = SimpleNamespace(args=args, async_val=0, check_mode=False)
    action = plugin.ActionModule(task, SimpleNamespace(_shell=SimpleNamespace(tmpdir=str(tmp_path))), None, SimpleNamespace(_vault=vault, path_dwim=Path), None)
    remote = Mock(return_value={"changed": True})
    render = Mock(return_value=True)
    save_state = Mock(return_value=(False, state))
    monkeypatch.setattr(plugin, "read_state", lambda *_: state.copy())
    monkeypatch.setattr(plugin, "remote", remote)
    monkeypatch.setattr(plugin, "render", render)
    monkeypatch.setattr(plugin, "save_state", save_state)

    with pytest.raises(plugin.AnsibleActionFail, match=r"Backup set 'logs' was deleted on backup\.example\.net"):
        action.run()
    remote.assert_not_called()
    render.assert_not_called()
    save_state.assert_not_called()


@pytest.mark.parametrize("operation", ("init", "set", "remove_set"))
def test_management_tasks_require_all_vault_state_files_before_writing(collection_client: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "ansible-collection"))
    plugin = import_module(f"plugins.action.{operation}")
    client = import_module("plugins.module_utils.client")
    server = "backup.example.net"
    state = {f"{server}.toml": f'[server]\nfqdn = "{server}"\n[backup_sets.logs]\n'}
    missing = "backup-dr.example.net.toml"
    vault = collection_client.VaultLib([("backup", collection_client.VaultSecret(b"test-vault-password"))])
    path = tmp_path / "client.yml"
    encrypted = vault.encrypt(json.dumps({"p8472backup_state": {**state, missing: "# recovery state\n"}}).encode())
    path.write_bytes(encrypted)
    operations: dict[str, dict[str, object]] = {
        "init": {
            "server": "backup-new.example.net",
            "uuid": "00000000-0000-0000-0000-000000000001",
            "config_template": "client.toml.j2",
            "sets": {"logs": "logs.toml.j2"},
        },
        "set": {"name": "logs", "servers": [server], "template": "logs.toml.j2"},
        "remove_set": {"name": "logs", "servers": [server]},
    }
    args = {"vault_file": str(path), "config_dir": "/etc/8472backup", **operations[operation]}
    task = SimpleNamespace(args=args, async_val=0, check_mode=False)
    action = plugin.ActionModule(task, SimpleNamespace(_shell=SimpleNamespace(tmpdir=str(tmp_path))), None, SimpleNamespace(_vault=vault, path_dwim=Path), None)
    run_client = Mock()
    remote = Mock(return_value={"changed": True})
    render = Mock(return_value=True)
    monkeypatch.setattr(plugin, "run_client", run_client)
    monkeypatch.setattr(plugin, "read_state", lambda *_: state.copy())
    monkeypatch.setattr(client, "read_state", lambda *_: state.copy())
    if operation != "remove_set":
        monkeypatch.setattr(plugin, "remote", remote)
        monkeypatch.setattr(plugin, "render", render)

    with pytest.raises(collection_client.AnsibleActionFail, match=r"Missing client state files: backup-dr\.example\.net\.toml") as error:
        action.run()
    remote.assert_not_called()
    render.assert_not_called()
    run_client.assert_not_called()
    assert "thksystems.p8472backup.restorestate" in str(error.value)
    assert path.read_bytes() == encrypted


@pytest.fixture
def remove_set(collection_client: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "ansible-collection"))
    plugin = import_module("plugins.action.remove_set")
    client = import_module("plugins.module_utils.client")
    servers = ["backup.example.net", "backup-dr.example.net"]
    state = {f"{server}.toml": f'[server]\nfqdn = "{server}"\n[backup_sets.logs]\n' for server in servers}
    calls: list[str] = []
    unavailable: set[str] = set()
    path = tmp_path / "client.yml"
    vault = collection_client.VaultLib([("backup", collection_client.VaultSecret(b"test-vault-password"))])
    task = SimpleNamespace(args={"name": "logs", "servers": servers, "vault_file": str(path), "config_dir": "/etc/8472backup"}, async_val=0, check_mode=False)
    action = plugin.ActionModule(task, SimpleNamespace(_shell=SimpleNamespace(tmpdir=str(tmp_path))), None, SimpleNamespace(_vault=vault, path_dwim=Path), None)

    def retire(_action: object, _variables: object, config_dir: str, argv: list[str]) -> None:
        server = argv[1].removeprefix("--server=")
        assert argv == ["remove-set", f"--server={server}", "--", "logs"]
        assert config_dir == "/etc/8472backup"
        calls.append(server)
        if server in unavailable:
            raise plugin.AnsibleActionFail("Server unavailable")
        state[f"{server}.toml"] += "deleted = true\n"

    monkeypatch.setattr(plugin, "run_client", retire)
    monkeypatch.setattr(plugin, "read_state", lambda *_: state.copy())
    monkeypatch.setattr(client, "read_state", lambda *_: state.copy())
    return SimpleNamespace(action=action, servers=servers, calls=calls, unavailable=unavailable, path=path, vault=vault, state=state, error=plugin.AnsibleActionFail)


def test_remove_set_is_idempotent_and_can_refresh_the_vault(remove_set: SimpleNamespace) -> None:
    assert remove_set.action.run() == {"changed": True}
    saved = remove_set.path.read_bytes()
    assert json.loads(remove_set.vault.decrypt(saved)) == {"p8472backup_state": remove_set.state}

    assert remove_set.action.run() == {"changed": False}
    assert remove_set.path.read_bytes() == saved
    remove_set.path.unlink()
    assert remove_set.action.run() == {"changed": True}
    assert json.loads(remove_set.vault.decrypt(remove_set.path.read_bytes())) == {"p8472backup_state": remove_set.state}
    assert remove_set.calls == remove_set.servers


def test_remove_set_saves_each_success_before_trying_the_next_server(remove_set: SimpleNamespace) -> None:
    remove_set.unavailable.add("backup-dr.example.net")
    with pytest.raises(remove_set.error, match="Server unavailable"):
        remove_set.action.run()
    saved = json.loads(remove_set.vault.decrypt(remove_set.path.read_bytes()))["p8472backup_state"]
    assert saved == remove_set.state
    assert "deleted = true" in saved["backup.example.net.toml"]
    assert "deleted = true" not in saved["backup-dr.example.net.toml"]

    remove_set.unavailable.clear()
    assert remove_set.action.run() == {"changed": True}
    assert remove_set.calls == [*remove_set.servers, "backup-dr.example.net"]
    assert json.loads(remove_set.vault.decrypt(remove_set.path.read_bytes())) == {"p8472backup_state": remove_set.state}


def test_remove_set_requires_a_deletion_record_in_client_state(remove_set: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = import_module("plugins.action.remove_set")
    monkeypatch.setattr(plugin, "run_client", lambda *_: None)

    with pytest.raises(remove_set.error, match="Client state has no deletion record"):
        remove_set.action.run()
