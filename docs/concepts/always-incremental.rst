Always-Incremental Backups
==========================

Every successful backup commits a complete snapshot of the selected files and
directories. The snapshot has its own root, which leads to every metadata and
data object needed for a restore. An object can belong to many snapshots.

A run reads the selected source files and computes object IDs from their
contents. It sends the bodies of objects the server needs and references
objects already stored in the repository. The first run against an empty
repository supplies all its objects. Later runs may still read all the source
data, while :doc:`deduplication` usually reduces the amount sent and stored.

For example, if you edit a large file, a new snapshot can reference the chunks
that still match and store the new chunks alongside them. A restore follows
that snapshot's own references directly. When an earlier snapshot is pruned,
the server keeps every object still required by the newer one. See
:doc:`recovery` and :doc:`compaction`.
