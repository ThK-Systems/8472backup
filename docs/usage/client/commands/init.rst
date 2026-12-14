init
====

Initialize a repository on the server and register the client for push backups.
See :doc:`/quick-start` for the setup steps.

.. code-block:: text

   8472backup init SERVER [[--sets NAMES]... | --path PATH]
       [--hash {sha256,blake3}] [--passphrase PASSPHRASE]
       [--skip-ssh] [--unattended] [--help]

* ``SERVER`` is the backup server's hostname or IP address.
* ``--sets NAMES`` selects existing backup sets by name. Separate names with
  commas or repeat the option. By default, all valid configured sets are used.
* ``--path PATH`` creates and registers a set for an existing source path.
  Use this option or ``--sets``.
* ``--hash {sha256,blake3}`` chooses the object ID hash for the new sets.
  The default is ``blake3``.
* ``--passphrase PASSPHRASE`` supplies the passphrase for the shared backup
  key domain. The client generates a passphrase by default.
* ``--skip-ssh`` uses an already authorized SSH identity and the client UUID
  from ``P8472BACKUP_CLIENT_ID``.
* ``--unattended`` skips interactive prompts and implies ``--skip-ssh``.
* ``-h``, ``--help`` shows command help.
