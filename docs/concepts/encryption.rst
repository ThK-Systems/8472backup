Encryption
==========

What the client encrypts
------------------------

The client encrypts every backup object's body before sending it to the
server. This covers file contents, names, directory structure, symbolic link
targets, ownership, permissions, timestamps, and extended attributes. The
encrypted snapshot root also contains the effective backup configuration and
references to the archived source roots. The client decrypts these objects
locally during recovery or when browsing a snapshot. SSH separately
authenticates the connection and protects the traffic in transit.

SSH client authentication
-------------------------

When creating a managed SSH identity, the client selects the hybrid
``ssh-mldsa44-ed25519`` signature algorithm if local OpenSSH supports it and
the server advertises it. Otherwise, it creates an Ed25519 identity. The
client reuses an existing managed identity.

Keys and passphrases
--------------------

Each key domain has a randomly generated 256-bit key. Backup sets can share a
domain or use separate domains. The client uses HKDF-SHA-256 to derive separate
keys for writing sessions and stable :doc:`deduplication` IDs. The key-domain
key stays on the client in decrypted form while it is in use. See
`RFC 5869 <https://www.rfc-editor.org/rfc/rfc5869.html>`__.

The server stores an encrypted copy of the key-domain key. To unlock it, the
client uses the original passphrase and the stored salt to derive a wrapping
key with Argon2id. AES-256-GCM protects the stored key and binds it to the
original client and key domain. The passphrase used for unattended backups
is saved in the client's local state. Keep an encrypted copy of that state
as described in :doc:`/disaster-recovery`. See
`RFC 9106 <https://www.rfc-editor.org/rfc/rfc9106.html>`__.

Authenticated objects
---------------------

The client derives an AES-256-GCM encryption key for each writing session
using a fresh random session ID. Each encryption under that key has a unique
nonce. The object stores its session ID and nonce so a recovery client with
the durable key-domain key can derive the same session key. The authentication
tag binds the encrypted body to its header and to the client and key domain.
When reading, the client checks the expected object type and ID, verifies the
tag before decoding the body, and recomputes the keyed ID from the decoded
content. See `NIST SP 800-38D <https://csrc.nist.gov/pubs/sp/800/38/d/final>`__.

What the server can see
-----------------------

The server uses client and backup-set identities, snapshot IDs, commit times,
retention rules, and catalogues of opaque object IDs to manage the repository.
It can see optional snapshot comments, object types, stored sizes, and which
snapshots share an object. Keep sensitive text out of snapshot comments.
Optional :doc:`obfuscation` reduces the precision of size information. Access
to the client state or an unlocked domain key can expose the backups it
protects, including earlier snapshots encrypted under that domain.
