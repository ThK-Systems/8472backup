Performance
===========

Backup time and transfer size
-----------------------------

A backup traverses the selected paths and reads their metadata every run.
The client uses a local file cache under ``$HOME/.cache/8472backup/`` to reuse
chunk IDs for unchanged files. The cache is scoped to the repository, backup
set, and key domain. Files with a recent change time are read from their
source. After a successful backup, the client publishes an updated cache.
It omits entries at or after the newest change time among the files whose
contents were read during that run. The client skips its cache directory
during backup. Use ``--files-cache=disabled`` with ``backup`` or ``backup-all``
to bypass cache reads and writes and read every selected file's contents.
You can delete the cache at any time. The next cached run reads the source
data and rebuilds it.

Source disk speed, directory and file counts, and the cost of scanning and
hashing still affect run time. See :doc:`python-and-cython` and
:doc:`always-incremental`.

The client sends batches of object IDs so the server can identify data it
already holds. It can have multiple batches outstanding to reduce time waiting
for replies. Only missing object bodies need to be sent. Deduplication reduces
transfer and storage, while compression can further reduce the size of new
objects at the cost of CPU work. Network latency, available bandwidth, and the
server's pack writes also affect the total run time. See :doc:`deduplication`
and :doc:`compression`.

Bulk restore and interactive browsing
-------------------------------------

A full restore benefits from batching metadata and small-file requests and
reading data ahead within a memory budget. The client authenticates and
decodes the objects and writes the recovered files. Total bytes, file count,
and destination filesystem speed all matter for the duration of a full restore.

The server verifies the complete index checkpoint when opening a snapshot.
It keeps checkpoints up to 4 MiB in memory. For larger checkpoints it keeps
the 32-byte object IDs and reads the 24-byte location fields on demand. It
checks each page against the digest computed during verification and caches
one page of up to 256 records. The lookup table, page digests, and catalogue
bitmap also consume memory.

During a directory scan the server groups up to 256 object IDs in index
order to reduce pack switches. If the batch might exceed the reply limit,
the server reads it in catalogue order so the next request can resume at
the correct position. The client keeps up to 16 MiB of decoded metadata by
estimated size while using the encrypted scan cache. This leaves room for
reading file data after a directory walk.

When browsing a mount, time to the first directory listing or first recovered
file is often the more relevant measure. The mount fetches snapshot metadata
as needed, batches directory reads, and caches recently accessed file chunks
within a fixed byte budget. Network round trips and whether the required
packs are already cached affect interactive latency. See :doc:`/recovery`.

Resource limits and measurement
-------------------------------

On the client, ``[common].max_rss`` is a soft memory target for buffer sizing
and read-ahead. ``[backup].max_in_flight_batches`` limits how many object ID
batches can be outstanding during backup. The server has its own shared
operation memory budget and concurrency limits. A server at capacity can ask
a backup client to wait and retry. See :doc:`/usage/config-files` and
:doc:`/server-config/config-file`.

Measure the operation you want to improve. Compare an initial backup with a
repeat backup of the same selection, and record both elapsed time and bytes
transferred. For recovery, measure a representative full restore as well as
the time to browse and open a small file. Record file counts, disk and network
conditions, and whether caches were warm so the results can be compared.
