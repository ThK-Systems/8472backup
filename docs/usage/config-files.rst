Config Files
============

A ``<set>.toml`` file defines one backup set. It lists the source paths to
back up and can set options such as exclusions and retention for that set.
The filename without ``.toml`` is the set name used in commands. For example,
``Documents.toml`` defines the set named ``Documents``.

The optional ``client.toml`` holds client-wide settings and defaults shared
by backup sets.

8472backup looks for ``client.toml`` and backup-set files independently.
Both searches check the directory set by ``P8472BACKUP_CONFIG_DIR`` first.
For backup sets, ``root`` then checks ``/etc/8472backup`` followed by
``~/.config/8472backup``. Other users check the home configuration directory
before the system directory.

The first directory containing backup-set files available to the current user
supplies the sets. For non-root users, each file must be owned by that user.
For symbolic links the target file's owner determines availability.
For ``client.toml``, all users check ``~/.config/8472backup`` before
``/etc/8472backup`` after checking the override directory. The first existing
file supplies the client-wide settings. The built-in defaults supply omitted
options and apply when no ``client.toml`` exists. An empty personal
``client.toml`` selects those defaults even when
``/etc/8472backup/client.toml`` exists.

Relative source paths, SSH configuration paths, rule-file paths, and hook
paths start at the directory of the TOML file that declares them. These paths
also support ``~`` for the local user's home directory.

.. _per-user-client-configuration:

.. rubric:: Per-user client configuration

Each Linux user runs ``init`` once per backup server and registers a separate
client UUID and SSH key. The backup administrator authorizes each public key
for its client UUID. By default, ``init --path`` writes the backup-set file to
``/etc/8472backup/`` for ``root`` and ``~/.config/8472backup/`` for other
users. Use ``P8472BACKUP_CONFIG_DIR`` to select a different directory.

The Debian and Fedora client packages provide ``/etc/8472backup`` with owner
and group ``root:root`` and mode ``0755``. Use mode ``0644`` for a shared
``client.toml`` and mode ``0600`` for the other files in that directory.
``init --path`` creates its backup-set file with mode ``0600``. See
:ref:`the client state directory <client-state-directory>` for the private
registration files.

.. rubric:: Server overrides and inheritance

In both files, ``exclusions``, ``cleanup``, ``retention``, ``compression``, and
``scripts`` support a ``[table.server."hostname-or-IP"]`` override. The ``ssh``
table in ``client.toml`` also supports it. Within each file, the matching server
table replaces the entire base table. A hostname match takes precedence over an
IP address match.

The client resolves server overrides first. The backup set then overrides
``common.one_file_system``, ``cleanup``, and ``compression`` per key. A set's
``exclusions`` or ``retention`` table replaces the corresponding client table
in full, including when the set table is empty. For ``before-backup`` hooks,
client hooks run first. For ``after-backup`` and ``on-error``, set hooks run
first. Each list runs in its configured order.

Use the configuration preview in :doc:`index` to inspect the settings from
both files for a set and an optional server.

client.toml
-----------

Use this file for SSH, resource limits, integrity checks, and shared backup
settings. The values below apply when a setting is omitted.

See the `client.toml example on GitHub
<https://github.com/ThK-Systems/8472backup/blob/master/samples/client-config/client.toml>`_.

.. code-block:: toml

   [common]
   max_rss = 128

   [exclusions]
   exclude_if_present = [".nobackup"]

[common]
~~~~~~~~

``max_rss``
   Soft client memory target in MiB. A positive integer used to size buffers
   and read-ahead. Individual operations can exceed it.
   The default is ``128``.

``one_file_system``
   Boolean. Skip nested mounts during source traversal. An explicitly selected
   mount can still be backed up as a separate source.
   The default is ``false``.

[ssh]
~~~~~

``config``
   Path to an existing SSH configuration file passed to ``ssh -F``. An empty
   server override table selects managed SSH for that server.
   The default is managed SSH.

[backup]
~~~~~~~~

``max_in_flight_batches``
   Positive integer limiting outstanding object ID announcements. A value of
   ``1`` waits for each reply before announcing another batch.
   The default is ``2``.

``retry_timeout``
   Delay before retrying protected-key retrieval or backup startup after the
   server asks the backup client to wait. A positive integer followed by
   ``s``, ``m``, ``h``, or ``d`` as a string.
   The default is ``"1m"``. The server separately limits the
   :ref:`wait for an active mount <server-mount-settings>`.

.. _client-check-settings:

[check]
~~~~~~~

``last_snapshots``
   Positive integer limiting client-side verification to the newest published
   snapshots per backup set, ordered by commit time. Applies to ``check`` and
   ``check --verify-data``. By default, the client verifies all snapshots.
   The server runs the full repository check in either case.

For example, verify the three most recent snapshots per set on a client that
runs daily backups. Update the client and server before enabling the limit.

.. code-block:: toml

   [check]
   last_snapshots = 3

[exclusions]
~~~~~~~~~~~~

``exclusions``
   List of glob rules that select which paths to skip or include.
   The default is ``[]``.

``exclusions_files``
   List of UTF-8 files containing additional glob rules, one per line.
   The default is ``[]``.

``exclude_if_present``
   List of marker filenames. A directory containing a regular marker file is
   skipped with its contents.
   The default is ``[]``.

[cleanup]
~~~~~~~~~

``auto-cleanup``
   Boolean. Ask the server to clean up interrupted runs for the set at backup
   start.
   The default is ``false``.

[retention]
~~~~~~~~~~~

``hours``, ``days``, ``weeks``, ``months``, ``quarters``, ``years``
   Nonnegative counts of occupied UTC calendar periods to keep. The newest
   snapshot in each selected period is kept.
   The default is ``0`` per unit.

[compression]
~~~~~~~~~~~~~

``algorithm``
   Preferred compression algorithm for new backup objects. Use ``"zstd"``,
   ``"lz4"``, or ``"none"``.
   The default is ``"zstd"``.

``padding``
   Boolean. Pad encoded objects into size classes before encryption. Works with
   any compression setting.
   The default is ``false``.

[scripts]
~~~~~~~~~

``before-backup``
   Executable paths to run on the client before reading the sources.
   The default is ``[]``.

``after-backup``
   Executable paths to run after the backup attempt, including a failure.
   The default is ``[]``.

``on-error``
   Executable paths to run after cleanup if the backup or cleanup failed.
   The default is ``[]``.

<set>.toml
----------

The built-in defaults below apply when neither file supplies a value after
resolving server overrides and inheritance.

See the `backup-set example on GitHub
<https://github.com/ThK-Systems/8472backup/blob/master/samples/client-config/myset.toml>`_.

.. code-block:: toml

   [common]
   paths = ["~/Documents"]

   [retention]
   days = 7
   weeks = 4

   [retention.server."backup-dr.example.net"]
   months = 6

[common]
~~~~~~~~

``paths``
   A non-empty list of existing source files or directories to back up.
   Required.

``one_file_system``
   Boolean. Skip nested mounts during source traversal. Select a mount
   explicitly in ``paths`` to back it up separately.
   The default is ``false``.

[exclusions]
~~~~~~~~~~~~

``exclusions``
   List of glob rules that select which paths to skip or include.
   The default is ``[]``.

``exclusions_files``
   List of UTF-8 files containing additional glob rules, one per line.
   The default is ``[]``.

``exclude_if_present``
   List of marker filenames. A directory containing a regular marker file is
   skipped with its contents.
   The default is ``[]``.

In either file, relative glob patterns start at each source root. Bare patterns
match basenames at any depth. A trailing slash matches directories. Use
``+`` followed by a space to include a match. Unsigned rules and rules beginning
with ``-`` and a space exclude matches. The first matching rule wins. The
client checks inline rules before reading rule files in order, skipping blank
lines and lines beginning with ``#``.

The client packages include ``samples.exclude``
alongside the example TOML files. It contains common exclusions for backups
of the root filesystem.

.. code-block:: text

   /dev
   /proc
   /sys
   /run/*
   /var/run
   /var/cache
   /var/log
   /var/tmp
   /mnt
   /tmp

Copy the file next to the backup-set TOML and reference it under ``[exclusions]``.

.. code-block:: toml

   [exclusions]
   exclusions_files = ["samples.exclude"]

[cleanup]
~~~~~~~~~

``auto-cleanup``
   Boolean. Ask the server to clean up interrupted runs for this set at backup
   start.
   The default is ``false``.

[retention]
~~~~~~~~~~~

``hours``, ``days``, ``weeks``, ``months``, ``quarters``, ``years``
   Nonnegative counts of occupied UTC calendar periods to keep. The newest
   snapshot in each selected period is kept.
   The default is ``0`` per unit.

Pruning keeps every published snapshot when all retention counts are zero or
omitted. With a retention rule, pruning can remove unselected snapshots after
the server's minimum protection period. Use ``8472backup prune --dry-run``
to preview the server's saved rule.

[compression]
~~~~~~~~~~~~~

``algorithm``
   Preferred compression algorithm for new backup objects. Use ``"zstd"``,
   ``"lz4"``, or ``"none"``.
   The default is ``"zstd"``.

``padding``
   Boolean. Pad encoded objects into size classes before encryption. Works with
   any compression setting.
   The default is ``false``.

[scripts]
~~~~~~~~~

``before-backup``
   Executable paths to run on the client before reading the sources.
   The default is ``[]``.

``after-backup``
   Executable paths to run after the backup attempt, including a failure.
   The default is ``[]``.

``on-error``
   Executable paths to run after cleanup if the backup or cleanup failed.
   The default is ``[]``.
