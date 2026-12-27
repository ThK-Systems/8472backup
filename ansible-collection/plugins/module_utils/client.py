"""Client operations shared by the collection's action plugins."""

import json
import os
import tomllib
from base64 import b64decode
from fcntl import LOCK_EX, flock
from ipaddress import ip_address
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import Any

from ansible.errors import AnsibleActionFail, AnsibleError
from ansible.parsing.vault import VaultLib, VaultSecret
from ansible.plugins.action import ActionBase


STATE_DIRECTORY = "/var/lib/8472backup/state"
CONFIG_DIRECTORY = "~/.config/8472backup"
VAULT_VARIABLE = "p8472backup_state"


def remote(action: ActionBase, task_vars: dict[str, Any], module: str, **args: object) -> dict[str, Any]:
    result = action._execute_module(module_name=f"ansible.builtin.{module}", module_args=args, task_vars=task_vars)
    if result.get("failed"):
        raise AnsibleActionFail(str(result.get("stderr") or result.get("msg") or f"Remote {module} failed"))
    return result


def run_client(action: ActionBase, task_vars: dict[str, Any], config_dir: str, argv: list[str]) -> None:
    remote(action, task_vars, "command", argv=["env", f"P8472BACKUP_CONFIG_DIR={config_dir}", "8472backup", *argv], expand_argument_vars=False)


def set_name(name: object) -> str:
    if not isinstance(name, str) or not name or name != name.strip() or name in (".", "..", "client", "server") or any(char in name for char in "/,\0\n\r"):
        raise AnsibleActionFail(f"Invalid backup set name {name!r}")
    return name


def render(action: ActionBase, task_vars: dict[str, Any], source: str, destination: str) -> bool:
    task = action._task.copy()
    task.args = {"src": source, "dest": destination, "mode": "0600"}
    task.diff = False
    template = action._shared_loader_obj.action_loader.get(
        "ansible.builtin.template",
        task=task,
        connection=action._connection,
        play_context=action._play_context,
        loader=action._loader,
        templar=action._templar,
        shared_loader_obj=action._shared_loader_obj,
    )
    result = template.run(task_vars=task_vars)
    if result.get("failed"):
        raise AnsibleActionFail(result.get("msg", f"Could not render {source}"))
    return bool(result.get("changed"))


def read_state(action: ActionBase, task_vars: dict[str, Any]) -> dict[str, str]:
    uid = remote(action, task_vars, "command", argv=["id", "-u"])["stdout"].strip()
    path = STATE_DIRECTORY if uid == "0" else "~/.local/state/8472backup"
    directory = remote(action, task_vars, "stat", path=path, get_checksum=False, get_mime=False, get_attributes=False)["stat"]
    if not directory["exists"]:
        return {}
    if not directory["isdir"]:
        raise AnsibleActionFail(f"Client state path is not a directory: {path}")
    files = remote(action, task_vars, "find", paths=[path], patterns=["*.toml"], file_type="file", hidden=True)
    if files.get("skipped_paths"):
        raise AnsibleActionFail(f"Could not read all files in {path}")
    state = {}
    for entry in files["files"]:
        path = entry["path"]
        data = remote(action, task_vars, "slurp", src=path)["content"]
        try:
            state[PurePosixPath(path).name] = b64decode(data).decode("utf-8")
        except ValueError:
            raise AnsibleActionFail(f"Invalid UTF-8 client state file: {path}") from None
    return state


def server_state(state: dict[str, str], server: str) -> dict[str, Any]:
    hostname = server.removesuffix(".").lower()
    try:
        address = str(ip_address(server))
    except ValueError:
        address = None
    matches = []
    for name, contents in state.items():
        try:
            registration = tomllib.loads(contents)
            identity = registration["server"]
            if identity.get("fqdn") == hostname:
                return registration
            if address is not None and address == identity.get("ip"):
                matches.append(registration)
        except (ValueError, KeyError, AttributeError):
            raise AnsibleActionFail(f"Invalid client state file: {name}") from None
    if len(matches) > 1:
        raise AnsibleActionFail(f"Multiple client registrations match {server}; use its registered hostname")
    return matches[0] if matches else {}


def read_vault(vault: VaultLib, path: Path, *, state: dict[str, str] | None = None) -> tuple[bytes, str, VaultSecret]:
    try:
        contents, vault_id, secret = vault.decrypt_and_get_vault_id(path.read_bytes())
        document = json.loads(contents)
    except (OSError, ValueError, AnsibleError) as error:
        raise AnsibleActionFail(f"Cannot read the state Vault at {path}: {type(error).__name__}") from None
    if not isinstance(document, dict) or document.keys() != {VAULT_VARIABLE} or not isinstance(document[VAULT_VARIABLE], dict):
        raise AnsibleActionFail(f"Expected a dedicated {VAULT_VARIABLE} file at {path}")
    if state is not None:
        missing = document[VAULT_VARIABLE].keys() - state.keys()
        if missing:
            raise AnsibleActionFail(f"Missing client state files: {', '.join(sorted(missing))}. Restore them with thksystems.p8472backup.restorestate before retrying.")
    return contents, vault_id, secret


def vault_path(action: ActionBase, destination: str, *, state: dict[str, str] | None = None) -> Path:
    if not action._loader._vault.secrets:
        raise AnsibleActionFail("Supply an Ansible Vault password with --vault-password-file, --ask-vault-pass or --vault-id")
    path = Path(action._loader.path_dwim(destination))
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    except OSError as error:
        raise AnsibleActionFail(f"Cannot create the state Vault directory at {path.parent}: {error}") from None
    if path.exists():
        read_vault(action._loader._vault, path, state=state)
    return path


def save_state(action: ActionBase, task_vars: dict[str, Any], path: Path) -> tuple[bool, dict[str, str]]:
    vault = action._loader._vault
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # Serialize reading and replacing the archive with other collection tasks.
            flock(directory, LOCK_EX)
            state = read_state(action, task_vars)
            if not state:
                raise AnsibleActionFail("No finalized client state files for this account")
            contents = json.dumps({VAULT_VARIABLE: state}, indent=2, sort_keys=True).encode("utf-8") + b"\n"
            if path.exists():
                previous, vault_id, secret = read_vault(vault, path, state=state)
                if previous == contents:
                    return False, state
            else:
                vault_id, secret = vault.secrets[0]
            encrypted = vault.encrypt(contents, secret=secret, vault_id=vault_id)
            with NamedTemporaryFile(dir=path.parent, prefix=".8472backup-state-", delete_on_close=False) as output:
                output.write(encrypted)
                output.flush()
                os.fsync(output.fileno())
                os.replace(output.name, path)
                os.fsync(directory)
        finally:
            os.close(directory)
    except AnsibleActionFail:
        raise
    except (OSError, AnsibleError) as error:
        raise AnsibleActionFail(f"Cannot save the state Vault at {path}: {error}") from None
    return True, state
