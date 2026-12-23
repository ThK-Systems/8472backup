Disaster Recovery
=================

If the original client is unavailable, use its existing registration on a
replacement client to access and decrypt the surviving snapshots. If you also
lost the backup server, see :ref:`backup-server-loss` to choose a surviving
repository before recovering files.

Save the recovery material
--------------------------

* Save the completed ``*.toml`` files under ``/var/lib/8472backup/state/``.
  Each contains the server address, client and backup-set IDs, key-domain
  assignments, and the passphrase needed to unlock the server's protected
  keys. Keep the original filenames.

  If a state file is missing, your backup administrator may be able to recover
  the client, backup-set, and key-domain UUIDs from the repository metadata.
  Keep your own copy of the complete state. **If you lose the original
  passphrase, the protected keys remain locked.**

* If you use managed SSH, save ``~/.ssh/8472backup-client`` and the server's
  pinned entries in ``~/.ssh/known_hosts``. Keep the public key
  ``~/.ssh/8472backup-client.pub`` so you can authorize it again if needed.

  If you lose the SSH identity, ask your backup administrator to authorize a
  replacement public key for the same client UUID using the existing restricted
  connector command. Retain the verified ``known_hosts`` entry for the SSH
  endpoint. Preserve its ``8472backup-server-<client-uuid>`` alias if present.

* If you use custom or preconfigured SSH, save the configuration, identity
  files, and verified host-key entries used for the connection. Include files
  referenced by your SSH configuration. Preserve ``client.toml`` if it selects
  a custom SSH configuration. See :doc:`usage/config-files` and the
  `OpenSSH client configuration manual <https://man.openbsd.org/ssh_config>`_.

  If you lose these files, work with your backup administrator to recreate
  the connection settings for the same registration. You need an authorized
  SSH identity and a verified server host key.

* Save your ``client.toml``, backup-set TOMLs, and any referenced rule files
  and hooks if you want to resume backups from the replacement client.

  If these files were included in a snapshot, you can recover them once you
  have regained access to the repository.

Keep an encrypted copy of the recovery material away from the original client
and accessible independently of this backup repository. Refresh it after
changes to server registrations, backup sets, or SSH access. Before a recovery
rehearsal, record the checksum of a test file from the version you back up.

We recommend provisioning 8472backup with Ansible and using Ansible Vault to
encrypt the saved state and secrets. Keep access to the vault password separate
from the encrypted files so your playbook can restore them on a replacement
client. See the `Ansible Vault documentation
<https://docs.ansible.com/projects/ansible/latest/vault_guide/index.html>`_.

The :doc:`integrations/ansible` collection saves client state automatically
after registration and backup-set changes. It also provides a task to save
state after manual changes.

.. _pqc-state-export:

Export state for an offline recovery key
----------------------------------------

Generate a recipient on an offline machine. Keep the private key in
protected offline storage. Transfer the public key to the backup client
and record the printed SHA-256 fingerprint independently.

.. code-block:: console

   $ 8472backup recovery-keygen recovery.key recovery.pub
   $ 8472backup export-state --server backup.example.net \
       --recipient recovery.pub --fingerprint VERIFIED_SHA256 backup.example.net.state

Keep the encrypted export and its original state filename in your recovery
copy. The export encrypts one server's state with HPKE using X-Wing
(ML-KEM-768 and X25519), HKDF-SHA-256 and AES-256-GCM. Keep the export in
trusted recovery storage so that the replacement client receives the export
created by your backup client.

On the replacement client, first create the state directories as described
below. Attach the offline key and decrypt directly to a new state file.

.. code-block:: console

   $ 8472backup import-state --private-key /mnt/offline/recovery.key \
       backup.example.net.state /var/lib/8472backup/state/backup.example.net.toml

Then restore the SSH credentials and verify the host fingerprint as described
below. Save them separately when preparing the recovery copy.

Prepare the replacement client
------------------------------

Install the client as described in :doc:`installation`. Run recovery commands
as the account that will own the restored state and SSH files. Restore the
original state under ``/var/lib/8472backup/state/``. Both the project directory
and the ``state`` directory must be owned by that account with mode ``0700``.
Each state file must be a regular file owned by the account with mode ``0600``.
Reuse the saved client IDs, set IDs, passphrase, and key-domain assignments.

For a copy saved in Ansible Vault, use the collection's
:ref:`restorestate task <ansible-restore-state>` to restore the state on the client.

This example restores one server's state on a fresh client. It assumes the
recovery copy is mounted at ``/mnt/recovery-copy`` and has a ``state`` directory.
Use the filename from your own copy.

.. code-block:: console

   $ recovery_copy=/mnt/recovery-copy
   $ sudo install -d -m 0700 -o "$(id -un)" -g "$(id -gn)" \
       /var/lib/8472backup /var/lib/8472backup/state
   $ sudo install -m 0600 -o "$(id -un)" -g "$(id -gn)" \
       "$recovery_copy/state/backup.example.net.toml" /var/lib/8472backup/state/

Restore the SSH identity and host trust for the same account. For managed SSH,
restore the private key under its original name with mode ``0600`` and retain
the pinned server entry in ``known_hosts``. The following example assumes a
fresh SSH directory and an ``ssh`` directory in the recovery copy.

.. code-block:: console

   $ install -d -m 0700 "$HOME/.ssh"
   $ install -m 0600 "$recovery_copy/ssh/8472backup-client" "$HOME/.ssh/8472backup-client"
   $ install -m 0600 "$recovery_copy/ssh/known_hosts" "$HOME/.ssh/known_hosts"

If the replacement account already has a ``known_hosts`` file, keep its entries
and add the verified entry for this backup server, including its managed alias
when applicable. For a custom or preconfigured connection, restore the original
SSH configuration and arrange access to its identity.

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

Compare the checksum with the one recorded before the rehearsal. Once you have
verified the recovered file, see :doc:`recovery` for restoring a complete
snapshot or browsing it through a read-only mount.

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
