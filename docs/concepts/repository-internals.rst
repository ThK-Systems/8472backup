Repository Internals
====================

How a repository locates objects
--------------------------------

The server keeps one repository per registered client under its configured
storage root. A repository connects two kinds of information. The snapshot
records establish which objects belong to each recovery point. The pack files
and location indexes establish where to find those objects on disk.

Snapshot register and records
   The register lists published snapshots and their backup sets. A snapshot
   record holds the root object ID, commit time, and protection deadline. Its
   catalogue lists every object required to restore the snapshot, including
   objects reused from other snapshots. The server uses this list to preserve
   required objects during :doc:`compaction`.

Packs and location indexes
   Each key domain has pack files containing encrypted object bodies and
   their headers. The domain's location index maps an object ID to a pack,
   byte offset, and record length. When compaction moves an object, the index
   changes and its catalogue reference still resolves through the same ID.

The server stores the objects, index, and snapshot files before publishing a
snapshot in the register. A recovery client starts at the encrypted root and
follows references to file metadata and data chunks. See :doc:`recovery`.

Rebuilding a location index
---------------------------

``8472backup-admin rebuild-index CLIENT-UUID`` reconstructs the repository's
location indexes from the headers in its finalized packs. Run it on the server
as the service account with the same server configuration. The rebuild checks
the published catalogues against the reconstructed locations and verifies that
the snapshot roots have the expected headers before saving the index for a key
domain. See :doc:`/server-config/common`.

An index rebuild needs the published snapshot records, catalogues, and pack
data. Recovery of lost snapshot metadata or missing packs depends on surviving
copies of those files. After rebuilding, use :doc:`integrity-and-verification`
to check the repository and, with the client keys, authenticate its contents.
