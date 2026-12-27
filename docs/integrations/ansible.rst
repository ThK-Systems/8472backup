Ansible
=======

The ``thksystems.p8472backup`` collection configures backup clients,
registers backup sets, and saves client recovery state in Ansible Vault.
Install 8472backup on the clients and servers first. Use a client version
that supports ``8472backup init --uuid`` and ansible-core 2.20 or later on
the controller.

Install the collection
----------------------

Download the package or collection archive from `GitHub Releases
<https://github.com/ThK-Systems/8472backup/releases>`_ and install it on the
Ansible controller. The Debian and Fedora packages install the collection
in the system-wide Ansible collections directory.

On Debian Forky:

.. code-block:: console

   $ sudo apt install ./8472backup-ansible_*_all.deb

On Fedora:

.. code-block:: console

   $ sudo dnf install ./8472backup-ansible-1.0.2-1.fc45.noarch.rpm

To install the Galaxy archive:

.. code-block:: console

   $ ansible-galaxy collection install ./thksystems-p8472backup-1.0.2.tar.gz

The tasks run as the account that owns the 8472backup configuration and
state on the client. Put shared variables in inventory or ``group_vars``,
and use ``host_vars`` to override them on individual clients. This guide
uses the following variables.

.. list-table::
   :header-rows: 1
   :widths: 35 65

   * - Variable
     - Value
   * - ``p8472backup_servers``
     - List of backup server FQDNs or IP addresses.
   * - ``p8472backup_sets``
     - Mapping from set names to their TOML Jinja template paths on the
       controller. The client receives the names.
   * - ``p8472backup_config``
     - Path to the ``client.toml`` Jinja template on the controller.
   * - ``p8472backup_vault_file``
     - Path to an encrypted file on the controller. Use one file per client.

Register a client
-----------------

``thksystems.p8472backup.init`` installs the templates and runs
``8472backup init --unattended`` against one server. Prepare SSH first, with
the same client UUID in the server's forced connector command. Loop over
servers to register the client on each one. On subsequent runs with the same
UUID and initial sets the task updates the templates and refreshes the Vault.
The task rejects a retired set on the selected server before writing configuration.

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Argument
     - Value
   * - ``server``
     - Backup server's FQDN or IP address.
   * - ``uuid``
     - Client UUID used for this server's registration.
   * - ``config_template``
     - Path to the Jinja template for ``client.toml`` on the controller.
   * - ``sets``
     - Non-empty mapping of initial set names to Jinja template paths on the controller.
   * - ``vault_file``
     - Path to the per-client Vault file on the controller.
   * - ``config_dir``
     - Configuration directory on the client. Optional, defaults to
       ``~/.config/8472backup``. Set this explicitly for a client with an
       existing configuration in a different directory.

.. code-block:: yaml

   - name: Register the client on each backup server
     thksystems.p8472backup.init:
       server: "{{ item }}"
       uuid: "{{ (inventory_hostname ~ '/' ~ item) | ansible.builtin.to_uuid }}"
       config_template: "{{ p8472backup_config }}"
       sets:
         system: "{{ p8472backup_sets.system }}"
       vault_file: "{{ p8472backup_vault_file }}"
     loop: "{{ p8472backup_servers }}"

Add a backup set
----------------

``thksystems.p8472backup.set`` installs a named set's template and calls
``8472backup add-set`` for each selected server. It saves the complete client
state after each successful call, so the Vault includes earlier successful
registrations if a later server fails.

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Argument
     - Value
   * - ``name``
     - Backup set name used by the client.
   * - ``template``
     - Path to the set's TOML Jinja template on the controller.
   * - ``servers``
     - Non-empty list of registered server FQDNs or IP addresses.
   * - ``vault_file``
     - Path to the per-client Vault file on the controller.
   * - ``config_dir``
     - Configuration directory on the client. Optional, defaults to
       ``~/.config/8472backup``. Use the same directory as for ``init``.

.. code-block:: yaml

   - name: Register the logs set on both servers
     thksystems.p8472backup.set:
       name: logs
       template: "{{ p8472backup_sets.logs }}"
       servers: "{{ p8472backup_servers }}"
       vault_file: "{{ p8472backup_vault_file }}"

Remove a backup set
-------------------

``thksystems.p8472backup.remove_set`` runs ``8472backup remove-set`` for
each selected server. The server retires the set, removes unprotected
snapshots, and enforces the existing protection deadlines for protected
snapshots. The task saves the complete client state after each successful
call. For sets already marked as deleted in client state, it refreshes the
Vault directly. A single set configuration can serve registrations on
multiple servers.

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Argument
     - Value
   * - ``name``
     - Registered backup set name used by the client.
   * - ``servers``
     - Non-empty list of registered server FQDNs or IP addresses.
   * - ``vault_file``
     - Path to the per-client Vault file on the controller.
   * - ``config_dir``
     - Configuration directory on the client. Optional, defaults to
       ``~/.config/8472backup``. Use the same directory as for ``init``.

.. code-block:: yaml

   - name: Retire the logs set on the off-site server
     thksystems.p8472backup.remove_set:
       name: logs
       servers:
         - backup-dr.example.net
       vault_file: "{{ p8472backup_vault_file }}"

.. _ansible-save-state:

Save client state
-----------------

``thksystems.p8472backup.savestate`` takes one required argument,
``vault_file``, with the path to the per-client Vault file on the controller.
Use it after changes outside Ansible, such as a manual set registration.

.. code-block:: yaml

   - name: Save recovery state after a manual client change
     thksystems.p8472backup.savestate:
       vault_file: "{{ p8472backup_vault_file }}"

The client management and save tasks archive the completed ``*.toml`` files in
the :ref:`effective client's state directory <client-state-directory>` as
``p8472backup_state``. This Vault variable maps
each original filename to the complete TOML text. Supply the Ansible Vault
password to ``ansible-playbook`` with ``--ask-vault-pass``,
``--vault-password-file``, or ``--vault-id``. Each client Vault is replaced
when its state changes. Before making changes on the client or backup server,
``init``, ``set``, and ``remove_set`` check that every state file in the Vault
exists on the client. Saving checks again under the Vault lock. If a file is
missing, the task reports its name and preserves the Vault. Use
:ref:`ansible-restore-state` to restore the missing files before retrying. Save
the Vault password, SSH access, and configuration templates as described in
:doc:`../disaster-recovery`.

.. _ansible-restore-state:

Restore client state
--------------------

``thksystems.p8472backup.restorestate`` restores the filenames in
``p8472backup_state`` to the :ref:`state directory <client-state-directory>`.
Run it as the account that will use the restored state on the client. The
restored files have mode ``0600`` and the state directory has mode ``0700``.

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Argument
     - Value
   * - ``vault_file``
     - Path to the per-client Vault file on the controller.
   * - ``backup``
     - Copy the current state files into a dated subdirectory before restoring
       any changes. Optional, defaults to ``true``.

.. code-block:: yaml

   - name: Restore recovery state on the client
     thksystems.p8472backup.restorestate:
       vault_file: "{{ p8472backup_vault_file }}"
       backup: true

The dated copy is stored as ``state/backup-<UTC timestamp>/`` on the client.
The task reports its path in ``backup_directory`` when it creates one.
Existing registrations for servers absent from the Vault are preserved.
Repeating a restore with identical files reports ``changed: false``.

Playbook with SSH setup
-----------------------

The example assumes verified Ansible SSH access as root to the client and
both servers. Prepare OpenSSH 10.6 or later on both ends and configure the
:ref:`backup-sshd` on each server. Set ``p8472backup_ssh_port`` to the backup
listener's port and ``p8472backup_host_key`` to its hybrid public host key.
Use the server names under which they are reachable from the client.

The playbook reads each host key over the trusted admin SSH connection and
pins it under its hostname. The UUID is derived from the inventory names of
the client and server. Keep both names stable for subsequent runs. The same
UUID goes into the forced command on the backup server and the ``init`` task.

Run from ``ansible-collection/examples/`` after editing the inventory.

.. code-block:: console

   $ ansible-playbook -i inventory.yml init.yml --ask-vault-pass

Download :download:`inventory.yml <../../ansible-collection/examples/inventory.yml>`,
:download:`init.yml <../../ansible-collection/examples/init.yml>`,
:download:`templates/client.toml.j2 <../../ansible-collection/examples/templates/client.toml.j2>`,
:download:`templates/system.toml.j2 <../../ansible-collection/examples/templates/system.toml.j2>`,
:download:`templates/logs.toml.j2 <../../ansible-collection/examples/templates/logs.toml.j2>`,
and :download:`files/linux-default.ignore <../../ansible-collection/examples/files/linux-default.ignore>`.
Keep the filenames and relative directories shown here. The supplied client
template includes the exclusion file, which excludes ``/dev/``, ``/proc/``,
``/sys/``, and ``/run/`` when backing up the filesystem root.

**inventory.yml**

.. literalinclude:: ../../ansible-collection/examples/inventory.yml
   :language: yaml

**init.yml**

.. literalinclude:: ../../ansible-collection/examples/init.yml
   :language: yaml
