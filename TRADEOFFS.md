# Known Issues & Trade-offs

## Automatic prune after a backward clock correction

With zero snapshot protection and a backward correction of the trusted clock between backups, a newly published snapshot can have an earlier commit time than an existing one. If its protection has expired by the time automatic prune runs and the calendar rule selects the earlier published snapshot, `backup()` can return a snapshot ID that prune has already removed.

## Manual changes to repository files

Manual changes can leave repository data inconsistent. A published snapshot can, for instance, lose its `.catalog` file. Treat an inconsistency detected during an operation as a fatal error (`panic()`) and abort the operation. The backup server administrator handles inspection and repair.

## Backup and restore performance

Backups typically run unattended overnight, so saving a few seconds is a low priority. Restores are usually interactive, so the time an administrator spends waiting matters more. 8472backup optimizes the restore path where the time saved justifies the implementation and maintenance effort.

## Large snapshot histories

The mount listing and full `check` report have a 4 MiB response limit. Their size grows with the number of published snapshots. Mount lists set names, UUIDs, and commit timestamps and reads archived file data on demand. With four sets backing up daily and every snapshot retained, the full `check` report reaches its limit after roughly 36 years.

Pagination for these responses is deferred. Server-side selection for `mount --snapshot` is a targeted improvement to revisit if mount startup becomes slow in practice.
