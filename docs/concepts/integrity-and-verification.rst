Integrity and Verification
==========================

What each check reads
---------------------

Run ``8472backup check`` against a registered server to verify your client's
repository there. Select a mode based on the data you need to verify.

``check --repository-only``
   The server validates the snapshot register, published snapshot records and
   catalogues, object locations, and the checksums of packs referenced by the
   location indexes. It works with stored encrypted data and server metadata.

``check``
   After the server check, the client unlocks the relevant domain keys and
   authenticates the snapshot roots and filesystem metadata. It fetches
   metadata in bounded batches and groups chunk presence checks across files.
   The server checks whether each referenced chunk is in the snapshot catalogue
   and location index.

``check --verify-data``
   The client also reads and authenticates the referenced file chunks, verifies
   their content IDs, and checks their total size against each archived file's
   size. This mode transfers file data to the client and can take longer. The
   client performs these checks without writing restored files.

The client verifies every published snapshot by default. Configure
:ref:`check.last_snapshots <client-check-settings>` to verify only the newest
snapshots per backup set on the client. The server checks the entire
repository in all modes.

These are read-only checks. Findings are reported as errors with a failing
exit status. See :doc:`/usage/index` for command options and
:doc:`repository-internals` for the difference between catalogues and indexes.

What a recovery rehearsal adds
------------------------------

A rehearsal exercises the whole recovery path using the saved state and SSH
access. It checks that you can select the intended snapshot, write the files
to the destination, and use the recovered data. You can compare a recovered
test file with a checksum recorded before backup. For application data,
load the recovered copy in the application and verify the expected records
or behavior. See :doc:`/disaster-recovery` and :doc:`backup-consistency`.
