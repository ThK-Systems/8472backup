Always-Incremental Backups
==========================

Every successful backup commits a complete snapshot of the selected files and
directories. The snapshot has its own root, which leads to every metadata and
data object needed for a restore. An object can belong to many snapshots.

A first run reads the selected files and computes object IDs from their
contents. On later runs, the client can reuse chunk IDs when the filesystem
device, inode, size, and change time match the local file cache. Each run reads
fresh file metadata. If the server requests a cached chunk, the client reads
and verifies that chunk against its ID. :doc:`Deduplication <deduplication>`
reduces the amount sent and stored.

For example, if you edit a large file, a new snapshot can reference the chunks
that still match and store the new chunks alongside them. A restore follows
that snapshot's own references directly. When an earlier snapshot is pruned,
the server keeps every object still required by the newer one. See
:doc:`recovery` and :doc:`compaction`.
