"""Restore an 8472backup client's state from Ansible Vault."""

import json
import os
import tomllib
from fcntl import LOCK_EX, flock
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from uuid import UUID

from ansible.errors import AnsibleActionFail
from ansible.plugins.action import ActionBase

from ..module_utils.client import VAULT_VARIABLE, read_vault


class ActionModule(ActionBase):
    _supports_check_mode = False

    def run(self, tmp: str | None = None, task_vars: dict[str, Any] | None = None) -> dict[str, Any]:
        result = super().run(tmp, task_vars)
        _, args = ActionBase.validate_argument_spec(self, {"vault_file": {"type": "path", "required": True}, "backup": {"type": "bool", "default": True}})
        path = Path(self._loader.path_dwim(args["vault_file"]))
        try:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                # Use the same controller lock as savestate while the restore is in progress.
                flock(directory, LOCK_EX)
                contents, _, _ = read_vault(self._loader._vault, path)
                state = json.loads(contents)[VAULT_VARIABLE]
                if not state:
                    raise AnsibleActionFail(f"No client state files in the Vault at {path}")
                for name, text in state.items():
                    try:
                        registration = tomllib.loads(text)
                        UUID(registration["client"]["client_id"])
                        ip = registration["server"]["ip"]
                        if not isinstance(ip, str):
                            raise ValueError
                        ip_address(ip)
                    except (AttributeError, KeyError, TypeError, ValueError):
                        raise AnsibleActionFail(f"Invalid client state for {name!r} in the Vault") from None

                no_log = self._task.no_log
                self._task.no_log = True
                try:
                    restored = self._execute_module(
                        module_name="thksystems.p8472backup.restorestate",
                        module_args={"state": state, "backup": args["backup"]},
                        task_vars=task_vars or {},
                    )
                finally:
                    self._task.no_log = no_log
            finally:
                os.close(directory)
        except OSError as error:
            raise AnsibleActionFail(f"Cannot access the state Vault at {path}: {error}") from None

        if restored.get("failed"):
            message = restored.get("msg") if restored.get("restore_error") else "Could not run the client state restore module"
            raise AnsibleActionFail(str(message))
        result["changed"] = restored["changed"]
        if "backup_directory" in restored:
            result["backup_directory"] = restored["backup_directory"]
        return result
