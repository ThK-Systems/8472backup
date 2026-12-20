# thksystems.p8472backup

- `thksystems.p8472backup.init` registers a client over prepared SSH.
- `thksystems.p8472backup.set` installs a backup set template and registers the set on the selected servers.
- `thksystems.p8472backup.remove_set` retires a backup set on the selected servers.
- `thksystems.p8472backup.savestate` saves the client's recovery state on the controller.
- `thksystems.p8472backup.restorestate` restores the client's state from Ansible Vault.

See the [Ansible integration guide](https://8472backup.readthedocs.io/en/latest/integrations/ansible.html) for installation, Vault recovery, and a playbook that prepares SSH for multiple backup servers.

For development, install the `ansible` extra into the workspace Python environment with `python -m pip install -e '.[ansible]'`. Run `mypy` from `ansible-collection/` to type-check the plugins.
