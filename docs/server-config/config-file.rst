Config-File
===========

``server.toml`` configures the backup server's storage, Unix socket, snapshot
protection, resource limits, maintenance schedule, trusted clock, and metrics
listener. The Debian and Fedora packages install ``/etc/8472backup/server.toml``
with owner and group ``_8472backup:_8472backup`` and mode ``0600``. The daemon
and the SSH connector both read it as ``_8472backup``.
See the `server-config.toml example on GitHub
<https://github.com/ThK-Systems/8472backup/blob/master/samples/server-config/server-config.toml>`_.

The server reads the first ``server.toml`` it finds. It checks the directory
set by ``P8472BACKUP_CONFIG_DIR`` first, then ``~/.config/8472backup`` and
``/etc/8472backup``. ``~`` is the home directory of the account running the
process. Relative paths start at the directory containing the file. The SSH
connector uses this same search order to find the daemon's socket setting.

Run :ref:`the local configuration test <admin-command-test>` before restarting
``8472backupd.service`` to apply changes. See :doc:`common` when changing paths
covered by the optional systemd drop-in.

The options below distinguish values supplied by the packaged file from
fallbacks used when an option is omitted.

[storage]
---------

``storage_root``
   Directory containing the backup repositories. Use owner and group
   ``_8472backup:_8472backup`` and mode ``0700``. The packaged path is
   ``/srv/8472backup``. On first installation, Debian can save a different path
   and asks before taking ownership of an existing directory. Backup
   operations require a configured root.

``state_directory``
   Directory for the server's metadata recovery state. The packaged value is
   ``/var/lib/8472backup-server``. The built-in fallback is ``/var/lib/8472backup``.
   Use owner and group ``_8472backup:_8472backup`` and mode ``0700`` for the
   state directory and its ``recovery`` subdirectory. The server creates missing
   recovery directories when it initializes a repository. At startup it
   corrects the mode on existing backup and recovery directories with the
   expected owner and group. It reports an error for mismatched ownership.

``target_pack_size_bytes``
   Target size of a pack file in bytes. Use a positive integer. The default
   is ``50_000_000`` bytes.

[socket]
--------

``socket_path``
   Path to the Unix socket used by the SSH connector. The packaged value is
   ``/run/8472backup/8472backup.sock``. The built-in fallback is
   ``/run/user/<uid>/8472backup.sock``, using the effective user ID. For a
   custom path, keep its parent directory accessible and writable by ``_8472backup``.

.. _server-mount-settings:

[mount]
-------

``idle_timeout``
   Seconds the server keeps a verified snapshot reader and its exclusive
   repository lock after a mount request completes. Use an integer from
   ``1`` to ``1800``. The default is ``300``. Reads served entirely from
   client caches do not restart the timer.

   An active reader uses one repository operation slot and shares the
   server memory budget. After the timeout, the server frees the reader,
   lock, slot and cached index data. The mount stays connected. Its next
   snapshot read opens and verifies the snapshot again.

   A backup waiting for the mount can wait up to ``idle_timeout`` plus
   30 seconds (330 seconds by default). It resumes as soon as the mount
   releases the repository. Continued activity can cause the backup to
   reach this limit and fail. See :doc:`/recovery` for the effect of pruning.

[metrics]
---------

``enabled``
   Boolean. Enable the Prometheus HTTP listener. The default is ``false``.

``address``
   IPv4 or IPv6 listen address. The default is ``"127.0.0.1"``.

``port``
   TCP port from ``1`` to ``65535``. The default is ``8472``.

See :doc:`/monitoring` for the metrics and an example alert.

[protection]
------------

``minimum_protection``
   Server-enforced minimum time a committed snapshot stays protected from
   deletion. Use a quoted nonnegative duration with ``s``, ``m``, ``h``, or
   ``d`` as the unit. The default is ``"7d"``. Existing snapshot deadlines
   remain effective when the configured period is shortened.

[limits]
--------

``memory_budget_mib``
   Shared budget in MiB for memory reserved by active server operations. Use a
   positive integer. The default is ``256``. The server reserves memory as
   needed. Its total RSS can exceed this budget. When an upload object cannot
   reserve space for an in-memory buffer, the server uses a temporary file.

``max_repository_operations``
   Maximum number of concurrent repository operations across the server. A
   backup uses one of these slots as well as a backup slot. Use a positive
   integer. The default is ``10``.

``max_backup_jobs``
   Maximum number of concurrent backups across the server. Use a positive
   integer. The default is ``3``.

[maintenance]
-------------

``start_time``
   Daily time at which repository maintenance becomes due. Use a quoted
   ``HH:MM:SS TZ`` value with a time zone such as ``Europe/Berlin`` or ``UTC``.
   ``CET`` is an alias for ``Europe/Berlin``. The default is
   ``"04:00:00 Europe/Berlin"``. Maintenance waits while the server is busy
   with backups or has insufficient capacity.

``compact_threshold_percent``
   Minimum percentage of a pack's bytes that must be reclaimable before the
   pack qualifies for compaction. Use an integer from ``0`` to ``100``. The
   default is ``25``. A pack must contain reclaimable data even at ``0``.

[trusted_time]
--------------

``sources``
   Non-empty list of distinct NTS hostnames or IP addresses. The server
   requires agreement from a majority of the configured sources. The built-in
   list is also used in the example file.

   .. code-block:: toml

      sources = [
        "ptbtime1.ptb.de",
        "bevtime1.metrologie.at",
        "nts.netnod.se",
        "any.time.nl",
        "time.cloudflare.com",
        "a.st1.ntp.br",
        "ntp3.rdem-systems.com",
        "time.dfm.dk",
        "ntp0.fau.de",
      ]

``refresh_interval``
   Interval between trusted clock synchronizations. Use a quoted positive
   duration with ``s``, ``m``, ``h``, or ``d`` as the unit. The default is
   ``"1h"``.
