Concepts
========

These articles explain selected design decisions behind 8472backup and how they
affect backup and recovery.

.. rst-class:: chapter-links

:doc:`concepts/always-incremental`
   Each successful run records a complete recovery point. It can reuse data
   already in the repository, and you can restore directly from any retained
   snapshot.
:doc:`concepts/backup-consistency`
   A backup can read different files at different times. Learn how to capture
   a consistent view when an application updates several files together.
:doc:`concepts/backup-topology`
   See how clients, servers, backup sets, and key domains fit together. A
   client can keep an independent backup history on each of several servers.
:doc:`concepts/chunking`
   FastCDC splits files according to their contents, so unchanged chunks can
   often be reused even after they move within a file.
:doc:`concepts/cleanup`
   An interrupted run can leave files that block the next backup for a set.
   Cleanup removes those leftovers and preserves committed snapshots.
:doc:`concepts/compaction`
   Compaction reclaims pack space used by objects that no snapshot needs.
   Rewriting partly used packs can require temporary disk space.
:doc:`concepts/compression`
   The client compresses objects before encryption when doing so saves space.
   Each set can use Zstandard, LZ4, or no compression.
:doc:`concepts/deduplication`
   Backup sets can reuse stored objects when they share a client repository,
   a key domain, and the same object ID hash algorithm.
:doc:`concepts/encryption`
   The client encrypts file contents and filesystem metadata before sending
   them. See how the client handles keys and which metadata the server uses.
:doc:`concepts/hashing`
   Keyed object IDs let the server identify reusable objects. The client
   recomputes IDs when reading data to help verify that the contents match.
:doc:`concepts/integrity-and-verification`
   Choose a check that covers the repository structure, snapshot metadata,
   or the contents of every referenced file chunk.
:doc:`concepts/nts`
   The server uses authenticated time sources to decide when snapshot
   protection can expire.
:doc:`concepts/obfuscation`
   Optional padding rounds encrypted object lengths into size classes, which
   reveal less about the original lengths at the cost of extra space.
:doc:`concepts/performance`
   Find out where backups and restores spend time, from reading the source and
   hashing chunks to network transfer and pack reads.
:doc:`concepts/pruning-and-retention`
   Retention rules decide which snapshots to keep after minimum protection
   expires. Use a dry run to see which snapshots pruning would remove.
:doc:`concepts/python-and-cython`
   Python coordinates filesystem, network, and repository operations. Cython
   scans file bytes for chunk boundaries, decodes common metadata, prepares
   FUSE attributes, and checks server indexes and snapshot catalogues.
:doc:`concepts/ransomware-protection`
   The backup server protects committed snapshots for a minimum period even
   when a client is compromised. The server and its storage must remain under
   your control.
:doc:`concepts/recovery`
   Follow the path from a snapshot to its restored files. The client reads,
   authenticates, and reassembles the objects needed for recovery.
:doc:`concepts/repository-internals`
   Snapshot records and catalogues identify the objects a restore needs.
   Pack files and location indexes tell the server where those objects are.
:doc:`concepts/restore-fidelity`
   Learn which Linux filesystem attributes a snapshot records and which
   attributes the destination filesystem and restore permissions can recreate.
:doc:`concepts/source-selection`
   Source paths, include and exclude rules, and filesystem traversal settings
   determine which entries go into a backup set's snapshots.

.. toctree::
   :hidden:
   :maxdepth: 1

   concepts/always-incremental
   concepts/backup-consistency
   concepts/backup-topology
   concepts/chunking
   concepts/cleanup
   concepts/compaction
   concepts/compression
   concepts/deduplication
   concepts/encryption
   concepts/hashing
   concepts/integrity-and-verification
   concepts/nts
   concepts/obfuscation
   concepts/performance
   concepts/pruning-and-retention
   concepts/python-and-cython
   concepts/ransomware-protection
   concepts/recovery
   concepts/repository-internals
   concepts/restore-fidelity
   concepts/source-selection
