"""Initialize an 8472backup client using already provisioned SSH access."""

from typing import Any
from uuid import UUID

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
                "server": {"type": "str", "required": True},
                "uuid": {"type": "str", "required": True},
                "config_template": {"type": "path", "required": True},
                "sets": {"type": "dict", "required": True},
                "vault_file": {"type": "path", "required": True},
                "config_dir": {"type": "str", "default": CONFIG_DIRECTORY},
            },
        )
        try:
            client_id = str(UUID(args["uuid"]))
        except ValueError:
            raise AnsibleActionFail("uuid must be a valid client UUID") from None
        server = args["server"]
        sets = args["sets"]
        if not sets:
            raise AnsibleActionFail("Supply at least one initial backup set and template")
        for name, template in sets.items():
            set_name(name)
            if not isinstance(template, str) or not template:
                raise AnsibleActionFail(f"Expected a template path for backup set {name!r}")

        state = read_state(self, task_vars)
        path = vault_path(self, args["vault_file"], state=state)
        config_dir = ActionBase._remote_expand_user(self, args["config_dir"])
        registration = server_state(state, server)
        if registration:
            client = registration.get("client", {})
            if client.get("client_id") != client_id or client.get("repository_deleted"):
                raise AnsibleActionFail(f"Client state for {server} has a different UUID or a deleted repository")
            registered_sets = registration.get("backup_sets", {})
            if sets.keys() - registered_sets.keys():
                raise AnsibleActionFail(f"The client is already registered on {server}. Use thksystems.p8472backup.set to add sets.")
            for name in sets:
                if registered_sets[name].get("deleted"):
                    raise AnsibleActionFail(f"Backup set {name!r} was deleted on {server}. Choose a different name.")

        directory = remote(self, task_vars, "file", path=config_dir, state="directory", mode="0700")
        changed = render(self, task_vars, args["config_template"], f"{config_dir}/client.toml") or bool(directory["changed"])
        for name, template in sets.items():
            changed = render(self, task_vars, template, f"{config_dir}/{name}.toml") or changed
        if not registration:
            run_client(self, task_vars, config_dir, ["init", "--unattended", "--uuid", client_id, *(f"--sets={name}" for name in sets), "--", server])
            changed = True
        saved, state = save_state(self, task_vars, path)
        registered_sets = server_state(state, server).get("backup_sets", {})
        missing = sets.keys() - {name for name, entry in registered_sets.items() if not entry.get("deleted")}
        if missing:
            raise AnsibleActionFail(f"State saved, but {server} did not register these active backup sets: {', '.join(sorted(missing))}")
        return result | {"changed": changed or saved}
