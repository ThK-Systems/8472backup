Disaster Recovery
=================

.. _client-state-directory:

**Back up your client state.** Keep an encrypted copy of all ``*.toml`` files
in the state directory for the account that runs the backup. Linux users save
their state under ``~/.local/state/8472backup/``. System backups run as
``root`` use ``/var/lib/8472backup/state/``. The files include the original
passphrase. Keep their filenames and store the copy somewhere you can reach
if you lose the client or backup server. Refresh it after registration or
backup-set changes.

**If you lose the original passphrase, the protected keys remain locked.**

Ansible Vault (recommended)
---------------------------

Use the :doc:`8472backup Ansible collection <integrations/ansible>`. It saves
the client state to Ansible Vault on the controller after registration and
backup-set changes.

* Use :ref:`savestate <ansible-save-state>` to save changes made outside Ansible.
* Use :ref:`restorestate <ansible-restore-state>` to restore the saved state.

Keep the Vault password separate from the Vault file.

.. _pqc-state-export:

Other ways to save your state
-----------------------------

Any method that keeps the complete state encrypted and recoverable is fine.
For an offline recovery key, use ``keygen-recovery`` and keep the private key
offline. Use ``export-state`` with an independently verified public-key
fingerprint. Use ``import-state`` with the private key to recover the original
state file. See the :doc:`command reference <usage/index>`.

.. _manual-replacement-client:
.. _restore-on-a-replacement-client:

Recover on a replacement client
-------------------------------

Keep a separate copy of your SSH identity, verified host keys, and client and
backup-set configuration so you can use them on the replacement client.

1. :doc:`Install 8472backup <installation>` and restore the state for the
   existing registration. For a manual restore, put the original TOML files
   in the :ref:`state directory for the account <client-state-directory>`.
   Use mode ``0700`` for the state directory and ``0600`` for the files, all
   owned by the account that runs 8472backup. For a system backup, also set
   ``/var/lib/8472backup/`` to mode ``0700`` and owner ``root``. A user's
   ``~/.local/state/`` must be owned and writable only by that user.
2. .. _recovery-ssh-and-config:

   Restore SSH access under the same account. If the SSH key was lost, ask the
   backup administrator to authorize a replacement key for the same client
   UUID. Verify the backup server's host key before trusting it.
3. .. _verify-recovered-file:

   List the expected snapshots with ``8472backup list`` and recover a test
   file. Once you have verified it, see :doc:`recovery` to restore the data you
   need. Restore the client and backup-set configuration to resume backups.

.. _backup-server-loss:

If the backup server is lost
----------------------------

If another server holds a copy of the backups, use that server's saved client
state and SSH access. To restore a server backup, use a compatible server
version and stop the service while restoring the complete repository and its
matching server recovery state under the original client UUID. See the
:doc:`server configuration <server-config/config-file>` for the storage paths.
