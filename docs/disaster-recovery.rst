Disaster Recovery
=================

Back up your client state
-------------------------

Keep an **encrypted copy of the complete client state**, including the original
passphrase. Save every ``*.toml`` file in ``/var/lib/8472backup/state/`` under
its original name. Keep the copy somewhere you can reach independently of the
client and backup repository. Refresh it after registration or backup-set
changes.

**If you lose the original passphrase, the protected keys remain locked.**
Also preserve :ref:`SSH access and client configuration <recovery-ssh-and-config>`
separately so you can connect and resume backups on a replacement client.

Ansible Vault (recommended)
---------------------------

We recommend using the :doc:`8472backup Ansible collection <integrations/ansible>`
with Ansible Vault. The collection saves the client state to a per-client Vault
file on the controller after successful registration and backup-set changes.
Run :ref:`savestate <ansible-save-state>` after changes made outside Ansible and
use :ref:`restorestate <ansible-restore-state>` to restore the saved files. Keep
the Vault password separately from the Vault file.

Other ways to save your state
-----------------------------

Use any method that keeps the complete state encrypted and recoverable. For
an offline recovery key, 8472backup provides ``keygen-recovery``,
``export-state``, and ``import-state``. See the
:ref:`offline recovery key instructions <pqc-state-export>`.

Restore a client or server
--------------------------

See the step-by-step instructions for restoring a client registration, checking
recovered files, or recovering after the loss of a backup server.

.. toctree::
   :maxdepth: 1
   :titlesonly:

   disaster-recovery-procedures
