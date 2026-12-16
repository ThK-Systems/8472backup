Compaction
==========

The server stores encrypted objects together in pack files. After a snapshot
is pruned or a backup is interrupted, some objects in those packs may no longer
be needed. Space becomes reclaimable when no published snapshot in the
repository references the object.

The server validates the snapshot catalogues across backup sets to determine
which objects to keep. For qualifying packs it copies the needed objects
unchanged into replacement packs and saves their new locations before removing
the old packs. A pack with no needed objects can be removed without rewriting it.
Rewriting a partially used pack can require temporary disk space. Snapshots
continue to refer to the same object IDs.

Run ``8472backup compact`` to request compaction for the client repository on
the selected server. The server also processes repositories due for compaction
during scheduled maintenance. The default threshold is 25 percent reclaimable
space per pack. See :doc:`/server-config/config-file`. For the operations that
can make objects reclaimable, see :doc:`pruning-and-retention` and
:doc:`cleanup`.
