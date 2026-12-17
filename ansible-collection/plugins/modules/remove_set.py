"""Documentation for the remove_set action plugin."""

DOCUMENTATION = r"""
module: remove_set
short_description: Retire an 8472backup set and save client state
description:
  - Retire a named backup set on the selected servers.
  - Save the complete client state to Ansible Vault after each successful call.
  - Refresh the Vault for backup sets already marked as deleted in client state.
  - The servers remove unprotected snapshots and enforce the existing protection deadlines of protected snapshots.
author:
  - ThK-Systems
options:
  name:
    description: Registered backup set name used by the client.
    type: str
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
- name: Retire the logs set on the off-site server
  thksystems.p8472backup.remove_set:
    name: logs
    servers:
      - backup-dr.example.net
    vault_file: "{{ p8472backup_vault_file }}"
"""

RETURN = ""
