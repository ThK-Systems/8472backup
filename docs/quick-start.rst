Quick Start
===========

This example backs up the client's ``Documents`` directory in push mode. First
complete :doc:`installation` on both hosts. Run the commands on the client as
the same user and replace ``backup-server.example.net`` with your server's
address. The client and the :ref:`backup-sshd` require OpenSSH 10.6 or later.

1. Initialize the client
------------------------

.. code-block:: console

   $ 8472backup init backup-server.example.net --path "$HOME/Documents"

Confirm the local account when prompted. If prompted for the SSH host key
fingerprint, compare it with the fingerprint on the server console and confirm
the match. The client pins the host key in ``~/.ssh/known_hosts``.
After verifying the host key, the client prepares its local state and
creates the ``Documents`` backup set. By default, it writes to
``/etc/8472backup`` for ``root`` and ``$HOME/.config/8472backup`` for other
users. ``P8472BACKUP_CONFIG_DIR`` can select a different directory.

The client creates or reuses ``~/.ssh/id_8472backup-client`` and its ``.pub``
file for the local user running ``init``. The public key comment is
``<user>-8472backup@<fqdn>`` with the local user and the client's FQDN.
Install the generated entry in the server's ``_8472backup`` account when
prompted. Initialization then registers the set on the server and saves the
client state locally. Keep a safe copy of that state and the SSH identity as
prompted. The state contains information needed to recover files.

2. Run the backup
-----------------

.. code-block:: console

   $ 8472backup backup

The client backs up all active sets on the selected server. In this example,
it encrypts and sends new data from ``Documents``. The server publishes the
completed snapshot. Run ``8472backup list --set Documents`` to find it.

3. Test a restore
-----------------

Install the FUSE dependencies described in :doc:`recovery` and mount the
snapshots at an existing mount point you can use.

.. code-block:: console

   $ 8472backup mount /mnt/backup

Copy a file from the read-only mount to an empty directory and check that it
opens. Unmount when finished.

.. code-block:: console

   $ umount /mnt/backup

From a new, empty directory, restore the newest snapshot of ``Documents``.

.. code-block:: console

   $ 8472backup restore --set Documents

For scripted initialization, see :ref:`client-init-ssh`.
