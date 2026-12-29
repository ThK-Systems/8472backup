Python and Cython
=================

Why Python
----------

8472backup's main work is coordinating I/O and deciding when it is safe to
publish, recover, or delete data. Python keeps the filesystem operations,
SSH transport, repository rules, and error handling readable and testable in
one language. Its standard library provides much of the infrastructure,
including asynchronous I/O, subprocess handling, and binary file operations.
The project also uses established libraries for cryptography and compression.

Maintainability and predictable operation on modest Linux systems drive this
choice. The implementation uses bounded buffers and batches operations where
they reduce disk and network work. End-to-end measurements help identify
which parts of a backup or restore merit optimization.

Why Cython for chunking
-----------------------

FastCDC's boundary scan is a tight loop over file bytes. It updates a rolling
fingerprint and tests for a cut point on each byte in the scanned range.
Cython compiles that loop to native code using fixed-width integers and a
typed view of the input buffer. This lets the scan process bytes directly
without paying Python interpreter overhead for each iteration. See the
`Cython memoryview documentation
<https://cython.readthedocs.io/en/latest/src/userguide/memoryviews.html>`__.

Python still opens the files, fills the buffer, and passes it to the scanner.
The extension returns the offset of the next boundary. This small interface
lets the same portable scan produce consistent boundaries for a given input
across architectures and read sizes. See :doc:`chunking` for how those
boundaries affect deduplication.

Reading snapshots
-----------------

After authentication and decompression, the client uses Cython to decode
common metadata documents. It can reuse the document bytes for the object
ID check when the field order, encoding, and values exactly match the
writer's canonical representation. Other documents, including nested
extended attributes, go through the general JSON decoder and the writer's
serializer. The client always verifies the object ID.

The client also uses Cython to validate archived stat fields, populate
FUSE directory entries and locate encrypted records in the temporary mount
cache. The FUSE binding is only needed for mounting.

On the server, Cython builds and searches the compact snapshot index and
checks catalogue entries against complete object IDs. When the index fits
in memory, Cython also validates pack locations and record headers and reads
metadata for each scan section. Python manages the repository lock, request
limits and checksums. See :doc:`performance` for the memory and I/O trade-off.

Building and installing
-----------------------

Both the client and the server load compiled extensions. Building from
source requires Cython and a C compiler. The distribution packages include
the extensions for the target architecture and Python version. See
:doc:`/installation` for the package names.
