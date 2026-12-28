Administration (8472backup-admin)
=================================

Run ``8472backup-admin`` on the backup server as the ``_8472backup`` service
account. Use the same :doc:`server.toml <config-file>` and configuration
environment as ``8472backupd.service``.

* ``-h``, ``--help`` shows the available commands. Use it after a command to
  see that command's arguments.
* ``--version`` prints the installed version.

.. _admin-command-test:

test
----

Validate the local configuration before restarting the service. The command
validates settings and NTS source names. It checks ownership, mode ``0700``,
and read, write, and search access on the configured storage root and existing
recovery state directories. It is read-only and can run while the service is
active.

.. code-block:: text

   8472backup-admin test [--help]

On success it prints ``Configuration OK`` with the configuration file path or
``defaults`` in parentheses and exits with status 0. On failure it reports
the cause on stderr and exits with status 1.

.. code-block:: console

   $ sudo -u _8472backup -H 8472backup-admin test

.. _admin-command-rebuild-index:

rebuild-index
-------------

Rebuild a client repository's location indexes from its finalized pack files.
Use this when an index is missing or damaged and the pack files and published
snapshot metadata are intact. The command requires ``storage.storage_root``
in ``server.toml``. See :doc:`/concepts/repository-internals` for what the rebuild
checks.

.. code-block:: text

   8472backup-admin rebuild-index CLIENT-UUID [--help]

* ``CLIENT-UUID`` selects the repository by its registered client UUID.

.. code-block:: console

   $ sudo -u _8472backup -H 8472backup-admin rebuild-index 123e4567-e89b-12d3-a456-426614174000
