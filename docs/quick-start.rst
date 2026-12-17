Quick Start
===========

This example backs up the client's ``Documents`` directory in push mode. First
complete :doc:`installation` on both hosts. Run the commands on the client as
the same user and replace ``backup-server.example.net`` with your server's
address.

1. Initialize the client
------------------------

.. code-block:: console

   $ 8472backup init backup-server.example.net --path "$HOME/Documents"

Confirm the local account when prompted. If prompted for the SSH host key
fingerprint, compare it with the fingerprint on the server console and confirm
the match. The client pins the host key in ``~/.ssh/known_hosts``.
After verifying the host key, the client prepares its local state and
creates the ``Documents`` backup set in the active configuration directory, or in
``$HOME/.config/8472backup`` by default on a fresh setup.

The client creates or reuses the SSH key pair of the local user running
``init``. Install the generated entry in the server's ``backup`` account when
prompted. Initialization then registers the set on the server and saves the
client state locally. Keep a safe copy of that state and the SSH identity as
prompted. The state contains information needed to recover files.

2. Run the backup
-----------------

.. code-block:: console

   $ 8472backup backup

The client backs up all active sets on the selected server. In this example,
it encrypts and sends new data from ``Documents``. The server publishes the
completed snapshot. Run ``8472backup list --set Documents`` to find it, then
try browsing or restoring a file with :doc:`recovery`.

Initialize from a script
------------------------

Use ``--unattended`` to run ``init`` without prompts. It implies ``--skip-ssh``.
Use ``--skip-ssh`` on its own for interactive registration with prepared SSH.
Both options can be specified together.

Provision host trust and the client SSH identity before using these options.
Authorize that identity on the server with the restricted connector command.
Pass the UUID from that command with ``--uuid UUID``. If you omit ``--uuid``,
the client reads ``P8472BACKUP_CLIENT_ID`` when using prepared SSH.
