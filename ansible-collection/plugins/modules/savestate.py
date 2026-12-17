"""Documentation for the savestate action plugin."""

DOCUMENTATION = r"""
module: savestate
short_description: Save 8472backup client state in Ansible Vault
version_added: "1.0.0"
description:
  - Save the client's finalized TOML state files in Ansible Vault on the controller.
  - Store the original filenames and contents in the variable C(p8472backup_state).
author:
  - ThK-Systems
options:
  vault_file:
    description: Path to the per-client encrypted state file on the controller.
    type: path
    required: true
attributes:
  check_mode:
    support: none
  diff_mode:
    support: none
"""

EXAMPLES = r"""
- name: Save recovery state after a manual client change
  thksystems.p8472backup.savestate:
    vault_file: "{{ p8472backup_vault_file }}"
"""

RETURN = ""
