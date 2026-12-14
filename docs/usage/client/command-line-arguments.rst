Command Line Arguments
======================

Run the client with a command or one of the standalone options below.
Square brackets mark optional arguments. A vertical bar separates alternatives.

.. code-block:: text

   8472backup COMMAND [ARGUMENTS] [OPTIONS]
   8472backup -h | --help
   8472backup --version
   8472backup --show-set-config SET [--server SERVER]

* ``-h``, ``--help`` shows the available commands. Run
  ``8472backup COMMAND --help`` for the syntax of one command.
* ``--version`` prints the local client version. Use :doc:`commands/version`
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

Commands
--------

.. toctree::
   :maxdepth: 1

   commands/version
   commands/init
   commands/add-set
   commands/list-state
   commands/repo-info
   commands/remove-set
   commands/remove-repo
   commands/remove-snapshot
   commands/backup
   commands/list
   commands/list-paths
   commands/snapshot-diff
   commands/prune
   commands/cleanup
   commands/compact
   commands/check
   commands/recover
   commands/restore
   commands/mount
