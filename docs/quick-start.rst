Quick Start
===========

This example backs up the client's ``Documents`` directory in push mode. First
complete :doc:`installation` on both hosts. Run the commands on the client as
the same user and replace ``backup-server.example.net`` with your server's
address. Verify the server's SSH host key and add it to the client's
``~/.ssh/known_hosts`` before registration.

.. note::

   The two-command example uses the development version. If you installed
   ``v1.0.0-alpha.1``, follow :ref:`quick-start-alpha-1` below.

1. Initialize the client
------------------------

.. code-block:: console

   $ 8472backup init backup-server.example.net --push --path "$HOME/Documents"

The client creates the ``Documents`` backup set in the active configuration
directory, or in ``$HOME/.config/8472backup`` by default on a fresh setup.
Follow the SSH prompt to install the generated entry in the server's
``backup`` account. Initialization then registers the set on the server and
saves the client state locally. Keep a safe copy of that state and the SSH
identity as prompted. The state contains information needed to recover files.

2. Run the backup
-----------------

.. code-block:: console

   $ 8472backup backup

The client backs up all active sets on the selected server. In this example,
it encrypts and sends new data from ``Documents``. The server publishes the
completed snapshot. Run ``8472backup list --set Documents`` to find it, then
try browsing or restoring a file with :doc:`recovery`.

.. _quick-start-alpha-1:

Quick Start with v1.0.0-alpha.1
-------------------------------

Create ``$HOME/.config/8472backup/Documents.toml`` and put the absolute path to
the directory you want to back up in ``paths``.

.. code-block:: toml

   [common]
   paths = ["/home/alex/Documents"]

Register the named set and run the first backup. Follow the SSH prompts during
registration as described above.

.. code-block:: console

   $ 8472backup init backup-server.example.net --push --sets Documents
   $ 8472backup backup Documents
