Quick Start
===========

This example backs up the client's ``Documents`` directory in push mode. First
complete :doc:`installation` on both hosts. Run the commands on the client as
the same user and replace ``backup-server.example.net`` with your server's
address.

.. note::

   The two-command example uses the development version.

1. Initialize the client
------------------------

.. code-block:: console

   $ 8472backup init backup-server.example.net --path "$HOME/Documents"

Confirm the local account when prompted. The client then creates the
``Documents`` backup set in the active configuration
directory, or in ``$HOME/.config/8472backup`` by default on a fresh setup.
If prompted, compare the SSH host key fingerprint with the fingerprint on the
server console and confirm the match. The client pins the host key in
``~/.ssh/known_hosts`` and creates or reuses the SSH key pair of the local user
running ``init``. Follow the next SSH prompt to install the generated entry
in the server's ``backup`` account. Initialization then registers the set on the
server and saves the client state locally. Keep a safe copy of that state and the
SSH identity as prompted. The state contains information needed to recover files.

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
Authorize that identity on the server with the restricted connector command and
set ``P8472BACKUP_CLIENT_ID`` to the UUID in that command.
