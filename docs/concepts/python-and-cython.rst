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
across architectures and read sizes. Cython is a build-time dependency and
the client uses the compiled extension at runtime. See :doc:`chunking` for
how those boundaries affect deduplication.
