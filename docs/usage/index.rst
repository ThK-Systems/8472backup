Usage
=====

Client
------

Use ``8472backup`` on the client to register backup sets, run backups, and
work with snapshots. See :doc:`/quick-start` for a first backup.

Command Line Arguments
~~~~~~~~~~~~~~~~~~~~~~

Run the client with a command or one of the standalone options below.
Square brackets mark optional arguments. A vertical bar separates alternatives.

.. code-block:: text

   8472backup COMMAND [ARGUMENTS] [OPTIONS]
   8472backup -h | --help
   8472backup --version
   8472backup --show-set-config SET [--server SERVER]

* ``-h``, ``--help`` shows the available commands. Run
  ``8472backup COMMAND --help`` for the syntax of one command.
* ``--version`` prints the local client version. Use :ref:`version <client-command-version>`
  to query the server version.
* ``--show-set-config SET`` prints the merged local configuration for the
  named backup set as TOML. It shows settings from the configuration files and
  omits built-in defaults.
* ``--server SERVER`` with ``--show-set-config`` applies overrides for that
  server. Omit it to see the configuration without server-specific overrides.

Use ``--show-set-config`` without a command. After a command that accepts
``--server``, that option selects a registered server by saved name or IP
address. It can be omitted when exactly one server is registered. ``init``
takes the server address as a positional argument.

.. contents:: Commands
   :local:
   :depth: 1

.. _client-command-version:

version
^^^^^^^

Print the version of the selected backup server.

.. code-block:: text

   8472backup version [--server SERVER] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

init
^^^^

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

add-set
^^^^^^^

Register an existing backup-set configuration on the selected server.

.. code-block:: text

   8472backup add-set NAME [--server SERVER] [--hash {sha256,blake3}]
       [--key-domain UUID | --new-key-domain] [--help]

* ``NAME`` is the backup-set configuration filename without ``.toml``.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``--hash {sha256,blake3}`` chooses the object ID hash. The default for a
  new set is ``blake3``.
* ``--key-domain UUID`` selects an existing key domain. The repository's
  default key domain is used if neither key-domain option is given.
* ``--new-key-domain`` creates a separate key domain for this set.
* ``-h``, ``--help`` shows command help.

list-state
^^^^^^^^^^

Show the client, backup set, and key domain IDs recorded in local state,
along with each set's status.

.. code-block:: text

   8472backup list-state [--server SERVER] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

repo-info
^^^^^^^^^

Show repository details and pack storage usage.

.. code-block:: text

   8472backup repo-info [--server SERVER] [--set NAME] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` shows information for one registered backup set. The default
  is the repository summary.
* ``-h``, ``--help`` shows command help.

remove-set
^^^^^^^^^^

Retire a backup set on the server. Its protected snapshots remain subject to
their existing protection deadlines.

.. code-block:: text

   8472backup remove-set NAME [--server SERVER] [--help]

* ``NAME`` is the registered backup set to retire.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

remove-repo
^^^^^^^^^^^

Retire the client's repository on the selected server. Its protected
snapshots remain subject to their existing protection deadlines.

.. code-block:: text

   8472backup remove-repo [--server SERVER] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

remove-snapshot
^^^^^^^^^^^^^^^

Remove one published snapshot after its protection expires.

.. code-block:: text

   8472backup remove-snapshot SNAPSHOT-UUID [--server SERVER] [--help]

* ``SNAPSHOT-UUID`` is the UUID of the snapshot to remove.
  Use :ref:`list <client-command-list>` to find it.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

backup
^^^^^^

Run a push backup on the selected server.

.. code-block:: text

   8472backup backup [NAME] [--server SERVER] [--help]

* ``NAME`` selects a registered backup set. Omit it to back up all active sets.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

.. _client-command-list:

list
^^^^

List published snapshots and their UUIDs.

.. code-block:: text

   8472backup list [--server SERVER] [--set NAME] [--newest WINDOW] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` limits the listing to one registered backup set. The default
  is all backup sets in the repository.
* ``--newest WINDOW`` limits the results to a window measured back from each
  set's newest snapshot. Use a positive integer and one unit, such as ``7d``.
  Units are ``h`` (hours), ``d`` (days), ``w`` (weeks), ``M`` (months), ``q``
  (quarters), and ``y`` (years). The default is the full available history.
* ``-h``, ``--help`` shows command help.

list-paths
^^^^^^^^^^

List the archived paths in a published snapshot.

.. code-block:: text

   8472backup list-paths SNAPSHOT-UUID [--server SERVER] [--set NAME] [--help]

* ``SNAPSHOT-UUID`` identifies the snapshot. Use :ref:`list <client-command-list>` to find it.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` restricts the snapshot lookup to one registered backup set.
* ``-h``, ``--help`` shows command help.

snapshot-diff
^^^^^^^^^^^^^

Compare two published snapshots of the same backup set.

.. code-block:: text

   8472backup snapshot-diff OLD-SNAPSHOT-UUID NEW-SNAPSHOT-UUID
       [--server SERVER] [--help]

* ``OLD-SNAPSHOT-UUID`` identifies the comparison's starting snapshot.
* ``NEW-SNAPSHOT-UUID`` identifies the snapshot to compare it with.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

prune
^^^^^

Apply the server's saved retention rules to snapshots eligible for removal.

.. code-block:: text

   8472backup prune [--server SERVER] [--set NAME] [--dry-run] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` limits pruning to one active backup set. The default is all
  active sets in the repository.
* ``--dry-run`` lists the UUIDs that would be removed and leaves snapshots
  intact.
* ``-h``, ``--help`` shows command help.

cleanup
^^^^^^^

Clean up interrupted backup runs on the server.

.. code-block:: text

   8472backup cleanup [--server SERVER] [--set NAME] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` limits cleanup to one active backup set. The default is all
  active sets in the repository.
* ``-h``, ``--help`` shows command help.

compact
^^^^^^^

Reclaim unused pack space in the repository on the selected server.

.. code-block:: text

   8472backup compact [--server SERVER] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``-h``, ``--help`` shows command help.

check
^^^^^

Check repository integrity, snapshot metadata, and the presence of referenced
file data.

.. code-block:: text

   8472backup check [--server SERVER] [--repository-only | --verify-data]
       [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--repository-only`` runs only the server-side repository check.
* ``--verify-data`` also reads and authenticates all referenced file chunks.
* ``-h``, ``--help`` shows command help.

recover
^^^^^^^

Recover one file or directory under the current directory. See :doc:`/recovery`
for examples of archive paths.

.. code-block:: text

   8472backup recover PATH [--server SERVER] [--set NAME] [--snapshot UUID]
       [--force] [--strip-components N] [--help]

* ``PATH`` is a relative or full archive path to the file or directory.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` selects a registered backup set. Specify it if the repository
  has several sets and you omit ``--snapshot``.
* ``--snapshot UUID`` selects a published snapshot. The default is the
  newest snapshot in the selected set.
* ``--force`` overwrites existing entries without prompting.
* ``--strip-components N`` removes leading components from the local
  destination path. Use a nonnegative integer. The default is ``0``.
* ``-h``, ``--help`` shows command help.

restore
^^^^^^^

Restore all source roots from a snapshot under the current directory.

.. code-block:: text

   8472backup restore [--server SERVER] [--set NAME] [--snapshot UUID]
       [--force] [--help]

* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` selects a registered backup set. Specify it if the repository
  has several sets and you omit ``--snapshot``.
* ``--snapshot UUID`` selects a published snapshot. The default is the
  newest snapshot in the selected set.
* ``--force`` overwrites existing entries without prompting.
* ``-h``, ``--help`` shows command help.

mount
^^^^^

Browse published snapshots through a read-only FUSE mount. See :doc:`/recovery`
for dependencies and unmount instructions.

.. code-block:: text

   8472backup mount MOUNTPOINT [--server SERVER] [--set NAME] [--snapshot UUID]
       [--foreground] [--absolute-path] [--help]

* ``MOUNTPOINT`` is an existing directory where the snapshots will be mounted.
* ``--server SERVER`` selects a registered server by name or IP address.
* ``--set NAME`` shows only the named backup set. The default is all sets.
* ``--snapshot UUID`` opens a single published snapshot at the mount point.
* ``--foreground`` keeps the mount process attached to the terminal. The
  default is a detached mount.
* ``--absolute-path`` displays full archived source paths inside each snapshot.
  The default is paths relative to the common parent of the source roots.
* ``-h``, ``--help`` shows command help.
