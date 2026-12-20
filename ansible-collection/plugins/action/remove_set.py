"""Retire a named 8472backup backup set and save client state."""

from typing import Any

from ansible.errors import AnsibleActionFail
from ansible.plugins.action import ActionBase

from ..module_utils.client import CONFIG_DIRECTORY, read_state, run_client, save_state, server_state, set_name, vault_path


class ActionModule(ActionBase):
    _supports_check_mode = False

    def run(self, tmp: str | None = None, task_vars: dict[str, Any] | None = None) -> dict[str, Any]:
        result = super().run(tmp, task_vars)
        task_vars = task_vars or {}
        _, args = ActionBase.validate_argument_spec(
            self,
            {
                "name": {"type": "str", "required": True},
                "servers": {"type": "list", "elements": "str", "required": True},
                "vault_file": {"type": "path", "required": True},
                "config_dir": {"type": "str", "default": CONFIG_DIRECTORY},
            },
        )
        name = set_name(args["name"])
        servers = args["servers"]
        if not servers:
            raise AnsibleActionFail("Supply at least one backup server")

        state = read_state(self, task_vars)
        path = vault_path(self, args["vault_file"], state=state)
        config_dir = ActionBase._remote_expand_user(self, args["config_dir"])
        for server in servers:
            registration = server_state(state, server)
            if not registration or registration.get("client", {}).get("repository_deleted"):
                raise AnsibleActionFail(f"No active client registration on {server}")
            if name not in registration.get("backup_sets", {}):
                raise AnsibleActionFail(f"No backup set {name!r} registered on {server}")

        changed = False
        for server in servers:
            entry = server_state(state, server).get("backup_sets", {}).get(name)
            if entry is None:
                raise AnsibleActionFail(f"No backup set {name!r} registered on {server}")
            was_deleted = bool(entry.get("deleted"))
            if not was_deleted:
                run_client(self, task_vars, config_dir, ["remove-set", f"--server={server}", "--", name])
            saved, state = save_state(self, task_vars, path)
            if not server_state(state, server).get("backup_sets", {}).get(name, {}).get("deleted"):
                raise AnsibleActionFail(f"Client state has no deletion record for backup set {name!r} on {server}")
            changed = changed or saved or not was_deleted
        return result | {"changed": changed}
