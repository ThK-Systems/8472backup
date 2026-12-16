Hashing
=======

How objects get their IDs
-------------------------

The client computes a 32-byte keyed ID for each data chunk, filesystem
metadata object, and snapshot root. It combines the object type with the
original chunk bytes or the uncompressed metadata or root representation.
The same input and key produce the same ID across backup runs. The client
computes the ID before compression, padding, and encryption, so the stored
representation can change while the identity stays stable.

Keyed BLAKE3 is the default for new backup sets. Select ``sha256`` at
registration to use HMAC-SHA-256. The client derives an identifier key with
HKDF-SHA-256 using the key-domain key, the client and domain UUIDs, and the
hash algorithm. The server can compare opaque IDs to identify objects it
already holds. Sets can share those objects within the same client repository
when they use the same key domain and hash. See :doc:`deduplication`,
the `BLAKE3 reference <https://github.com/BLAKE3-team/BLAKE3>`__, and
`RFC 2104 <https://www.rfc-editor.org/rfc/rfc2104.html>`__.

How the client verifies an ID
-----------------------------

The backup set keeps its selected algorithm and the encrypted snapshot root
records it for recovery. When reading a snapshot, the client authenticates
the root before using that setting. It then recomputes the ID from each
decoded object's content and checks it against the reference it followed.

The object ID identifies plaintext in its key scope. The AES-GCM tag
authenticates the encrypted body and its context. Server-side SHA-256
checksums validate the stored bytes of packs and snapshot catalogues. See
:doc:`encryption` and :doc:`integrity-and-verification`.
