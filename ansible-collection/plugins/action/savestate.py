"""Save 8472backup client state on the Ansible controller."""

from typing import Any

from ansible.plugins.action import ActionBase

from ..module_utils.client import save_state, vault_path


class ActionModule(ActionBase):
    _supports_check_mode = False

    def run(self, tmp: str | None = None, task_vars: dict[str, Any] | None = None) -> dict[str, Any]:
        result = super().run(tmp, task_vars)
        _, args = ActionBase.validate_argument_spec(self, {"vault_file": {"type": "path", "required": True}})
        saved, _ = save_state(self, task_vars or {}, vault_path(self, args["vault_file"]))
        return result | {"changed": saved}
