Deduplication
=============

The client uses content-defined chunking to split each file into variable-size
pieces. The boundaries depend on the bytes in the file. Inserting data near
the beginning can leave many later chunks identical, even though their offsets
have shifted. See the `FastCDC paper
<https://www.usenix.org/conference/atc16/technical-sessions/presentation/xia>`__.

The client computes a keyed ID from the object's type and its content before
compression, padding, or encryption. A backup set uses keyed BLAKE3 by default
when initialized. The ``sha256`` option uses HMAC-SHA-256. The server checks
which IDs are already available and the client uploads the bodies it requests.
Equal chunks can be reused across files and snapshots.

Backup sets can share objects when they use the same key domain and object ID
hash in the same client repository. Separate key domains have separate ID
namespaces. Each server stores its own objects in a separate repository for
each client. See :doc:`encryption` for how the identifier key is derived and
:doc:`always-incremental` for how a full snapshot can reuse stored objects.
