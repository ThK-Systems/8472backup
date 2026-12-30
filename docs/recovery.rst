Recovery
========

If the original client is unavailable, see :doc:`disaster-recovery` to prepare
a replacement client and reuse the existing registration.

Select a snapshot
-----------------

Run the client commands below from a client with access to the backup and its
decryption keys.

* Use ``8472backup list`` to list published snapshots. Add ``--set Documents``
  to list snapshots for that backup set.
* Use ``8472backup list-paths SNAPSHOT-UUID`` to inspect archived paths.
* Use ``8472backup snapshot-diff OLD-UUID NEW-UUID`` to compare two snapshots
  of the same backup set.

Recover files
-------------

Use ``8472backup recover`` to recover an individual file or directory, or
``8472backup restore`` to restore all source locations from a snapshot. Both
commands accept ``--set`` to select a backup set and ``--snapshot`` to choose a
specific snapshot. Without ``--snapshot`` they use the newest snapshot in the
selected set.

Use ``8472backup list`` to find the UUID of an intact snapshot when another
snapshot's metadata is damaged. The list identifies entries with unavailable
metadata. Pass the intact snapshot's UUID to ``--snapshot``.

If a snapshot has a source below an archived symbolic link, a full restore
reports the conflicting paths before writing to the destination.

Relative paths match the default mount view. If the snapshot contains
``/opt/8472backup/debian`` as its only source, ``8472backup recover debian/control``
writes ``./debian/control``. In that snapshot, ``8472backup recover control``
also works and writes ``./control``.

A leading slash selects a full archive path.
``8472backup recover /opt/8472backup/debian/control`` writes
``./opt/8472backup/debian/control``. A full archive path with the leading slash
omitted is accepted when unambiguous. Use ``--strip-components`` to remove leading
components from the local destination path.

Mount snapshots read-only
-------------------------

On Linux, ``8472backup mount`` makes published snapshots available through a
read-only FUSE mount. Browse them in a file manager or copy individual files
out. Mounting requires the Python ``pyfuse3`` module and the FUSE 3 tools. On
Debian, install ``python3-pyfuse3`` and ``fuse3``.

Mount into an existing directory you can use as a mount point.

.. code-block:: console

   $ 8472backup mount /mnt/backup

Snapshot directory names use their UTC commit time, for example
``2026-12-14-031303``. Snapshots committed in the same second within a set
get a short UUID suffix, for example ``2026-12-14-031303_6c698da1``.
Virtual directories show the snapshot's commit time. A backup set directory
shows the commit time of its newest published snapshot.

Each snapshot shows paths relative to the common parent of its archived source
roots. Use ``--absolute-path`` to show the full archived source paths below
the snapshot directory.

Opening a file by path loads its metadata on demand. When you browse a larger
tree, the client can fetch metadata in batches and keep encrypted records in
private temporary files. Space usage can grow with the size of the snapshot's
metadata. The client removes these files when you switch snapshots or unmount.
If temporary storage is unavailable, it continues reading on demand. When
copying a directory, the client can read ahead across small files in adjacent
directories. See :doc:`concepts/performance` for the memory limits.

The client uses ``common.max_rss`` in ``client.toml`` to adjust the in-memory
cache and read-ahead. This is a soft target. Opening large directories and
reading large chunks can temporarily require more memory.

While you browse a snapshot, the server holds the exclusive lock for that
client's entire repository, including its other backup sets. Another mount,
``list``, ``restore`` and ``recover`` can report a busy repository. By default
the server releases the lock after five minutes without a server request.
The mount stays connected. See :ref:`server-mount-settings` to change this
interval and the corresponding backup wait.

If pruning removes the snapshot while the lock is free, cached data may
still be readable. The next server read for that snapshot fails with
``ESTALE`` (stale file handle). Other snapshots remain accessible. The
mount never switches to a different snapshot automatically.

Unmount when finished to release the lock immediately.

.. code-block:: console

   $ fusermount3 -u /mnt/backup

You can also use ``umount /mnt/backup`` if your permissions allow it.

Mount from ``/etc/fstab``
~~~~~~~~~~~~~~~~~~~~~~~~~

For a client initialized as root, add this entry using the installed path to
``8472backup`` and an existing mount point.

.. code-block:: text

   /usr/bin/8472backup#mount /mnt/backup fuse noauto,_netdev,ro,nodev,nosuid,noexec 0 0

Run ``mount /mnt/backup`` as root to mount on demand. The entry uses the same
server selection as ``8472backup mount /mnt/backup``.
