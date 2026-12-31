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
It normally keeps up to 4 MiB of index records in memory. For a mount it can
keep up to 128 MiB if the shared server budget also has room for the lookup
table, catalogue bitmaps and scan buffers. Otherwise it keeps the 32-byte
object IDs and reads the 24-byte location fields on demand. It checks each
page against the digest computed during verification and caches one page
of up to 256 records.

For an active mount the server reuses the verified reader across requests
for the same snapshot. Switching snapshots or reaching the
:ref:`mount idle timeout <server-mount-settings>` closes the reader and
releases the exclusive repository lock. The next access checks publication,
the index and the catalogue again. Each object read still checks membership
in the selected snapshot.

The first directory listing fetches only that directory's entries. After
listing at least 128 entries, the client can request one catalogue section
when another directory needs uncached metadata. Further FUSE requests for
the same listing do not advance the scan. Direct file lookups stay on demand.
The client does not scan in the background.

The server stops each section at 4,096 catalogue positions or 2 MiB of
encrypted metadata, whichever comes first. It also checks elapsed time
every 256 positions and stops after about 250 ms. The server closes the
scan's pack files before sending each section.

The client can index encrypted records in a temporary file using a 16 MiB
offset table. It uses a temporary SQLite database when the table does not
fit in memory or cannot hold more entries. It authenticates records against
their parent references before use. The decoded metadata cache has a
separate limit of 16 MiB by estimated size during a scan.

Reading file data defers the start of a scan for the next 256 listed
entries. Once a scan has started, it can continue across directory changes
even while copying files. The client can group small file requests across
adjacent directories. Each batch requests up to 128 IDs
with a reply limit of 64 KiB for metadata or 1 MiB for file data. The
client caches recently accessed file chunks within a fixed byte budget.
Network round trips and whether the required packs are already cached
affect interactive latency. See :doc:`/recovery`.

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
