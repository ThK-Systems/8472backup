Cleanup
=======

A backup can stop after writing some of its data and before publishing a
snapshot. The server records the run separately so it can identify unfinished
work. An interrupted run can block the next backup for the same set until it
has been cleaned up.

``8472backup cleanup`` clears interrupted runs on the selected server. It
removes run markers and incomplete snapshot files while preserving any
snapshot that was already committed. Finalized packs may still contain
unreferenced data from the run. :doc:`compaction` can reclaim that space.

Use ``--set`` to limit cleanup to one backup set. To have the server clean up
interrupted runs when a new backup starts, set ``auto-cleanup = true`` in
``[cleanup]``. The default is ``false``. See :doc:`/usage/config-files` and
:doc:`/usage/index`.
