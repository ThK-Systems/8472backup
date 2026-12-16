Chunking
========

A chunk is a contiguous range of bytes from one source file. Each chunk has a
data object, and the file's metadata records the ordered list of object IDs.
Small files can fit in one chunk. Empty files need only their metadata.

Where the client cuts a file
----------------------------

The client uses FastCDC to find chunk boundaries from the file's bytes. It
scans for cut points with a rolling fingerprint and limits how small or large
each chunk can be. The minimum is 512 KiB, the target is about 2 MiB, and the
maximum is 8 MiB. A short file or the remainder at the end of a file can
produce a chunk smaller than the minimum. The client reads in bounded buffers
and derives the same boundaries from the same bytes across runs. See the
`FastCDC paper <https://www.usenix.org/conference/atc16/technical-sessions/presentation/xia>`__.
See :doc:`python-and-cython` for the split between reading files and scanning
for boundaries.

How chunks are reused
---------------------

Inserting bytes can shift later chunks to different offsets in the file. As
the chunker reaches unchanged regions, it can find the same boundaries again.
Within the same client repository, key domain, and hash algorithm, matching
chunks get the same :doc:`object IDs <hashing>`. The server can reuse those
objects even if their offsets changed or they came from another file. See
:doc:`deduplication`.

The client applies the configured compression and encrypts the missing objects
requested by the server. During recovery it retrieves and verifies the chunks
named by the file's metadata and writes them in order. See :doc:`compression`
and :doc:`restore-fidelity`.
