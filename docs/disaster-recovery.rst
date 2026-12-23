Disaster Recovery
=================

If the original client is unavailable, use its existing registration on a
replacement client to access and decrypt the surviving snapshots. If you also
lost the backup server, see :ref:`backup-server-loss` to choose a surviving
repository before recovering files.

Recover with Ansible Vault (recommended)
----------------------------------------

Before a failure
~~~~~~~~~~~~~~~~

1. Use the :doc:`integrations/ansible` collection to manage the client. The
   collection saves the complete client state to a per-client Vault file on
   the controller after successful registration and backup-set changes.
   Run :ref:`savestate <ansible-save-state>` after changes made outside Ansible.
2. Keep a copy of that Vault file accessible independently of the original
   client and backup repository. Keep the Vault password separately. The
   saved state includes the original passphrase needed to unlock the
   repository's protected keys.
3. Keep the :ref:`SSH and client configuration <recovery-ssh-and-config>`
   separately from the state Vault. These files supply the SSH identity and
   host trust for recovery and the configuration needed to resume backups.

Restore on a replacement client
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

1. Install the client as described in :doc:`installation` and point your
   Ansible inventory at the replacement machine. Set
   ``p8472backup_vault_file`` to the original client's Vault file on the
   controller.
2. Restore :ref:`SSH access and client configuration <recovery-ssh-and-config>`
   for the account that will use 8472backup.
3. Run this task on the replacement client as that same account. Supply the
   Vault password when running the playbook, for example by passing
   ``--ask-vault-pass`` to ``ansible-playbook``.

   .. code-block:: yaml

      - name: Restore 8472backup client state on the replacement client
        thksystems.p8472backup.restorestate:
          vault_file: "{{ p8472backup_vault_file }}"

   The task restores the saved TOML files to ``/var/lib/8472backup/state/``
   with the required ownership and permissions. See
   :ref:`ansible-restore-state` for the task options.

4. As the same account, :ref:`recover and verify a file <verify-recovered-file>`.

.. _verify-recovered-file:

Recover and verify a file
-------------------------

Check that the client can reach the server and list the expected snapshots.
Replace the example server name, set name, and snapshot UUID with your own.
Use the saved server name or IP from the restored state.

.. code-block:: console

   $ 8472backup server-version --server backup.example.net
   $ 8472backup list --server backup.example.net --set Documents
   $ 8472backup list-paths 2a99d589-b4d3-4f5c-b1aa-c02c907e6484 \
       --server backup.example.net --set Documents

Recover one file into a fresh directory. Use its archive path from
``list-paths``. A full archive path is recreated under the current directory.

.. code-block:: console

   $ check_dir=$(mktemp -d "$HOME/8472-recovery-check.XXXXXXXX")
   $ cd "$check_dir"
   $ 8472backup recover /home/alex/Documents/recovery-check.txt \
       --server backup.example.net --set Documents \
       --snapshot 2a99d589-b4d3-4f5c-b1aa-c02c907e6484
   $ sha256sum home/alex/Documents/recovery-check.txt

For a recovery rehearsal, record the test file's checksum before backing it up
and compare it with the recovered file's checksum. Once you have verified the
recovered file, see :doc:`recovery` for restoring a complete snapshot or browsing
it through a read-only mount.

Recover without Ansible
-----------------------

Save the recovery material
~~~~~~~~~~~~~~~~~~~~~~~~~~

Save the completed ``*.toml`` files under ``/var/lib/8472backup/state/``.
Each contains the server address, client and backup-set IDs, key-domain
assignments, and the passphrase needed to unlock the server's protected keys.
Keep the original filenames. Store an encrypted copy independently of the
client and backup repository, and refresh it after changes to registrations or
backup sets. You can also :ref:`encrypt the state for an offline key
<pqc-state-export>`.

If a state file is missing, your backup administrator may be able to recover
the client, backup-set, and key-domain UUIDs from the repository metadata.
**If you lose the original passphrase, the protected keys remain locked.**
Preserve :ref:`SSH access and client configuration <recovery-ssh-and-config>`
alongside your saved state.

.. _manual-replacement-client:

Prepare the replacement client
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Install the client as described in :doc:`installation`. Run recovery commands
as the account that will own the restored state and SSH files. Create the
project and state directories on the replacement client, owned by that
account with mode ``0700``.

.. code-block:: console

   $ sudo install -d -m 0700 -o "$(id -un)" -g "$(id -gn)" \
       /var/lib/8472backup /var/lib/8472backup/state

Restore a saved TOML copy
~~~~~~~~~~~~~~~~~~~~~~~~~

This example restores one server's state from the decrypted recovery copy
mounted at ``/mnt/recovery-copy``. Use the original filename from your copy.
Each restored state file must be a regular file owned by the account with
mode ``0600``.

.. code-block:: console

   $ recovery_copy=/mnt/recovery-copy
   $ install -m 0600 "$recovery_copy/state/backup.example.net.toml" \
       /var/lib/8472backup/state/

Restore :ref:`SSH access <recovery-ssh-and-config>` for the same account, then
:ref:`recover and verify a file <verify-recovered-file>`.

.. _pqc-state-export:

Export state for an offline recovery key
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Generate a recipient on an offline machine. Keep the private key in
protected offline storage. Transfer the public key to the backup client
and record the printed SHA-256 fingerprint independently.

.. code-block:: console

   $ 8472backup keygen-recovery recovery.key recovery.pub
   $ 8472backup export-state --server backup.example.net \
       --recipient recovery.pub --fingerprint VERIFIED_SHA256 backup.example.net.state

Keep the encrypted export and its original state filename in your recovery
copy. The export encrypts one server's state with HPKE using X-Wing
(ML-KEM-768 and X25519), HKDF-SHA-256 and AES-256-GCM. Keep the export in
trusted recovery storage so that the replacement client receives the export
created by your backup client.

:ref:`Prepare the replacement client <manual-replacement-client>`, then attach
the offline key and decrypt directly to a new state file.

.. code-block:: console

   $ 8472backup import-state --private-key /mnt/offline/recovery.key \
       backup.example.net.state /var/lib/8472backup/state/backup.example.net.toml

Restore :ref:`SSH access <recovery-ssh-and-config>` for the same account, then
:ref:`recover and verify a file <verify-recovered-file>`.

.. _recovery-ssh-and-config:

Preserve and restore SSH access and client configuration
--------------------------------------------------------

Keep the SSH material current after changes to access. Restore it for the
account that owns the client state.

* For managed SSH, keep ``~/.ssh/8472backup-client`` and the server's pinned
  entries in ``~/.ssh/known_hosts``. Keep ``~/.ssh/8472backup-client.pub``
  so you can authorize it again if needed. If you lose the SSH identity, ask
  your backup administrator to authorize a replacement public key for the
  same client UUID using the existing restricted connector command.
* For custom or preconfigured SSH, keep the configuration, identity files,
  verified host-key entries, and any referenced files. Restore ``client.toml``
  if it selects the custom SSH configuration. If needed, work with your
  backup administrator to recreate the connection for the same registration
  with an authorized identity and a verified server host key. See
  :doc:`usage/config-files` and the
  `OpenSSH client configuration manual <https://man.openbsd.org/ssh_config>`_.
* To resume backups, preserve ``client.toml``, backup-set TOMLs, and any
  referenced rule files and hooks, or the templates that deploy them. If
  these files were included in a snapshot, you can recover them after
  regaining repository access.

To restore a managed SSH identity from a saved copy, use the original private
key filename and mode ``0600``. This example assumes a fresh SSH directory and
an ``ssh`` directory in the decrypted recovery copy.

.. code-block:: console

   $ recovery_copy=/mnt/recovery-copy
   $ install -d -m 0700 "$HOME/.ssh"
   $ install -m 0600 "$recovery_copy/ssh/8472backup-client" "$HOME/.ssh/8472backup-client"
   $ install -m 0600 "$recovery_copy/ssh/known_hosts" "$HOME/.ssh/known_hosts"

If the replacement account already has a ``known_hosts`` file, keep its entries
and add the verified entry for this backup server. Preserve the
``8472backup-server-<client-uuid>`` alias if present.

.. _backup-server-loss:

Recover after losing a backup server
------------------------------------

Use a surviving backup server
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

If the client backed up the set independently to a second server, use the
saved client state, authorized SSH access, and passphrase for that server's
registration. Select the second server with ``--server`` when listing and
recovering snapshots. Choose a recovery point from its history. Each server
has its own history and the latest snapshot on the second server can be older.
See :doc:`concepts/backup-topology`.

.. code-block:: console

   $ 8472backup list --server backup-dr.example.net --set Documents

Use a separately saved repository copy
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Prepare this copy while the server is available. To capture a consistent
recovery point, stop the backup service and keep local administrative writes
paused while copying the repository and its matching server recovery state.
Keep the copy accessible if the backup server is lost.

Save the entire client repository directory under ``[storage].storage_root``,
including its snapshot register, catalogues, encrypted packs, indexes,
protected keys, and hidden files. Also save the matching server recovery state
under ``[storage].state_directory``. Preserve ``server.toml``, service
overrides, and the SSH account configuration and authorized client keys.
Preserve the client recovery material described above separately. See
:doc:`server-config/config-file` and :doc:`concepts/repository-internals`.

1. Install a compatible server version. With its service stopped, restore the
   saved repository under the original client UUID and restore the matching
   recovery state. Configure the storage and state paths and give the server
   service account the corresponding ownership and access permissions.
2. Reestablish SSH authorization for the saved client UUID and verify the
   replacement server's host key before updating the client's pin. Use the
   endpoint expected by the saved client registration or update its connection
   settings for the replacement host. Keep the saved client, set, and key-domain
   IDs and the original passphrase.
3. Start the server and use ``8472backup check --repository-only --server SERVER``
   and ``8472backup list --server SERVER`` from the registered client to check
   the repository and confirm the expected snapshots. Recover and verify a
   file before resuming scheduled backups. Use :doc:`concepts/integrity-and-verification`
   to choose a deeper verification when needed.

The saved packs provide the file data. The server recovery state provides
copies of snapshot metadata and protected keys. A usable restore needs the
required encrypted objects and the corresponding decryption material.
