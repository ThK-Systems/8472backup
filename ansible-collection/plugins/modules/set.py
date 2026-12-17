"""Documentation for the set action plugin."""

DOCUMENTATION = r"""
module: set
short_description: Register an 8472backup set and save client state
version_added: "1.0.0"
description:
  - Render a named backup set configuration on the managed client.
  - Register the set on the given servers and save state to Ansible Vault after each successful registration.
author:
  - ThK-Systems
options:
  name:
    description: Backup set name used by the client.
    type: str
    required: true
  template:
    description: Path to the set's TOML Jinja template on the controller.
    type: path
    required: true
  servers:
    description: Registered FQDNs or IP addresses of the backup servers.
    type: list
    elements: str
    required: true
  vault_file:
    description: Path to the per-client encrypted state file on the controller.
    type: path
    required: true
  config_dir:
    description: Configuration directory on the managed client.
    type: str
    default: ~/.config/8472backup
attributes:
  check_mode:
    support: none
  diff_mode:
    support: none
"""

EXAMPLES = r"""
- name: Register the logs set on both backup servers
  thksystems.p8472backup.set:
    name: logs
    template: "{{ p8472backup_sets.logs }}"
    servers: "{{ p8472backup_servers }}"
    vault_file: "{{ p8472backup_vault_file }}"
"""

RETURN = ""
