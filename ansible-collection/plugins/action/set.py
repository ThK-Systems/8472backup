"""Deploy and register a named 8472backup backup set."""

from typing import Any

from ansible.errors import AnsibleActionFail
from ansible.plugins.action import ActionBase

from ..module_utils.client import (
    CONFIG_DIRECTORY,
    read_state,
    remote,
    render,
    run_client,
    save_state,
    server_state,
    set_name,
    vault_path,
)


class ActionModule(ActionBase):
    _supports_check_mode = False

    def run(self, tmp: str | None = None, task_vars: dict[str, Any] | None = None) -> dict[str, Any]:
        result = super().run(tmp, task_vars)
        task_vars = task_vars or {}
        _, args = ActionBase.validate_argument_spec(
            self,
            {
                "name": {"type": "str", "required": True},
                "template": {"type": "path", "required": True},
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
            if registration.get("backup_sets", {}).get(name, {}).get("deleted"):
                raise AnsibleActionFail(f"Backup set {name!r} was deleted on {server}. Choose a different name.")

        directory = remote(self, task_vars, "file", path=config_dir, state="directory", mode="0700")
        changed = render(self, task_vars, args["template"], f"{config_dir}/{name}.toml") or bool(directory["changed"])
        for server in servers:
            run_client(self, task_vars, config_dir, ["add-set", f"--server={server}", "--", name])
            saved, state = save_state(self, task_vars, path)
            changed = changed or saved
        return result | {"changed": changed}
