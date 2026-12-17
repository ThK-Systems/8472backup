"""Documentation for the init action plugin."""

DOCUMENTATION = r"""
module: init
short_description: Initialize an 8472backup client and save its state
version_added: "1.0.0"
description:
  - Render the client configuration and initial set templates on the managed client.
  - Register the client and the named sets on one backup server over a prepared SSH connection.
  - Save the client's finalized state in Ansible Vault on the controller.
author:
  - ThK-Systems
options:
  server:
    description: FQDN or IP address of the backup server.
    type: str
    required: true
  uuid:
    description: Client UUID from the server's forced SSH connector command.
    type: str
    required: true
  config_template:
    description: Path to the client.toml Jinja template on the controller.
    type: path
    required: true
  sets:
    description: Mapping of initial backup set names to their Jinja template paths on the controller.
    type: dict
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
- name: Register the client on each backup server
  thksystems.p8472backup.init:
    server: "{{ item }}"
    uuid: "{{ (inventory_hostname ~ '/' ~ item) | ansible.builtin.to_uuid }}"
    config_template: "{{ p8472backup_config }}"
    sets: "{{ p8472backup_sets }}"
    vault_file: "{{ p8472backup_vault_file }}"
  loop: "{{ p8472backup_servers }}"
"""

RETURN = ""
