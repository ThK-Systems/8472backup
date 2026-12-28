Backup Consistency
==================

What a backup captures
----------------------

8472backup examines the source files in a backup set over the course of a run.
It checks each regular file's size and modification and change timestamps
around reads and aborts when these checks detect a change. For an unchanged
file, it may reuse cached chunk IDs after checking the device, inode, size,
and change time. Files can be examined at different times. Two files can
represent different stages of the same application update.

The server publishes the backup snapshot as a single completed recovery
point after storing its required objects. That publication records the file
versions the client captured. A source view that represents one point in
time requires coordination on the client. See :doc:`always-incremental` and
:doc:`repository-internals`.

Preparing application data
--------------------------

For files that must agree with one another, arrange a stable view before the
client reads them. Use the application's supported export procedure, pause
writes for the duration of the read, or point the backup set at a mounted
filesystem snapshot prepared with the application's consistency requirements
in mind.

A ``before-backup`` hook can prepare that view. If the hook reports failure,
the client stops before uploading the backup. The client runs ``after-backup``
after the attempt, including on failure, so it can release temporary resources
or resume writes. It runs ``on-error`` after cleanup when the backup or cleanup
fails. See :doc:`/usage/config-files` for hook configuration and execution
order.

For a PostgreSQL database where a logical export fits the recovery plan, a
hook can finish a ``pg_dump`` export before the backup reads the export file.
Include that file in the backup set and use PostgreSQL's restore tools to
rehearse recovery. See the `PostgreSQL pg_dump manual
<https://www.postgresql.org/docs/current/app-pgdump.html>`__.
