"""Derive protection keys and encrypt object bodies with per-session AES keys."""

from dataclasses import replace
from hmac import compare_digest
from secrets import token_bytes
from threading import Lock
from typing import cast
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from p8472backup.archive.compression import COMPRESSION_NONE
from p8472backup.archive.datacontent import DATA_CONTENT_HEADER_SIZE, DataContent
from p8472backup.archive.metacontent import MetaContent
from p8472backup.archive.objects import ENCRYPTED_BODY_OVERHEAD, OBJECT_NONCE_SIZE, SESSION_ID_SIZE, TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT, Object, ObjectId, ObjectIdHash, identify_content
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.protocol.protected_key import DEFAULT_ARGON2ID, KEY_SIZE, NONCE_SIZE, SALT_SIZE, Argon2idParameters, ProtectedKey, format_argon2id, validate_argon2id


_AES_BLOCK_SIZE = 16
_MAX_SESSION_OBJECTS = 2**24
_MAX_SESSION_BLOCKS = 2**32
_SESSION_CONTEXT = b"8472backup AES-256-GCM write session v1\0"
_PROTECTION_CONTEXT = b"8472backup AES-256-GCM key protection v2\0"
_ID_CONTEXTS = {
    ObjectIdHash.SHA256: b"8472backup SHA256 object ID v1\0",
    ObjectIdHash.BLAKE3: b"8472backup BLAKE3 object ID v1\0",
}

type ArchiveContent = DataContent | MetaContent | SnapshotRootContent


def derive_protection_key(passphrase: str, salt: bytes, *, argon2id: Argon2idParameters = DEFAULT_ARGON2ID) -> bytes:
    """Derive a key to protect stored key material using Argon2id."""
    if not passphrase:
        raise ValueError("Passphrase must not be empty")
    if len(salt) != SALT_SIZE:
        raise ValueError("Protection salt must contain 16 bytes")
    validate_argon2id(argon2id)
    memory, passes, lanes = argon2id
    kdf = Argon2id(salt=salt, length=KEY_SIZE, iterations=passes, lanes=lanes, memory_cost=memory * 1024)
    return kdf.derive(passphrase.encode("utf-8"))


def _protection_aad(client_id: UUID, key_id: UUID, argon2id: Argon2idParameters) -> bytes:
    return _PROTECTION_CONTEXT + format_argon2id(argon2id).encode("ascii") + b"\0" + client_id.bytes + key_id.bytes


def protect_key(encryption_key: bytes, passphrase: str, *, client_id: UUID, key_id: UUID, argon2id: Argon2idParameters = DEFAULT_ARGON2ID) -> ProtectedKey:
    """Encrypt the durable encryption key for this client and key domain."""
    if len(encryption_key) != KEY_SIZE:
        raise ValueError("Encryption key must contain 32 bytes")
    salt = token_bytes(SALT_SIZE)
    nonce = token_bytes(NONCE_SIZE)
    cipher = AESGCM(derive_protection_key(passphrase, salt, argon2id=argon2id))
    aad = _protection_aad(client_id, key_id, argon2id)
    return ProtectedKey(salt, nonce, cipher.encrypt(nonce, encryption_key, aad), argon2id)


def unprotect_key(protected_key: ProtectedKey, passphrase: str, *, client_id: UUID, key_id: UUID, argon2id: Argon2idParameters = DEFAULT_ARGON2ID) -> bytes:
    """Authenticate and decrypt the key for the original client and domain."""
    if protected_key.argon2id != argon2id:
        raise ValueError("Protected key Argon2id parameters do not match the saved client state")
    cipher = AESGCM(derive_protection_key(passphrase, protected_key.salt, argon2id=argon2id))
    aad = _protection_aad(client_id, key_id, argon2id)
    return cipher.decrypt(protected_key.nonce, protected_key.ciphertext, aad)


def derive_id_key(encryption_key: bytes, *, client_id: UUID, key_id: UUID, id_hash: ObjectIdHash = ObjectIdHash.SHA256) -> bytes:
    """Derive the stable object ID key for one algorithm, client, and key domain."""
    if len(encryption_key) != KEY_SIZE:
        raise ValueError("Encryption key must contain 32 bytes")
    return HKDF(algorithm=SHA256(), length=KEY_SIZE, salt=key_id.bytes, info=_ID_CONTEXTS[id_hash] + client_id.bytes).derive(encryption_key)


def identify_archive_content(id_key: bytes, content: ArchiveContent, *, id_hash: ObjectIdHash) -> tuple[int, ObjectId, int]:
    """Return the type, stable ID and uncompressed plaintext size of content."""
    if isinstance(content, DataContent):
        return TYPE_DATA, identify_content(id_key, TYPE_DATA, content.data, id_hash=id_hash), DATA_CONTENT_HEADER_SIZE + len(content.data) + len(content.padding)
    object_type = TYPE_METADATA if isinstance(content, MetaContent) else TYPE_SNAPSHOT
    canonical = replace(content, padding=b"").to_plaintext()
    return object_type, identify_content(id_key, object_type, canonical, id_hash=id_hash), len(canonical) + len(content.padding)


def _session_cipher(encryption_key: bytes, session_id: bytes, scope: bytes) -> AESGCM:
    """Derive a session key in the selected client and key domain."""
    if len(encryption_key) != KEY_SIZE:
        raise ValueError("Encryption key must contain 32 bytes")
    if len(session_id) != SESSION_ID_SIZE:
        raise ValueError("Session ID must contain 24 bytes")
    key = HKDF(algorithm=SHA256(), length=KEY_SIZE, salt=session_id, info=_SESSION_CONTEXT + scope).derive(encryption_key)
    return AESGCM(key)


class WriteSession:
    """Own one session key, its nonce counter, and its usage limits."""

    def __init__(self, encryption_key: bytes, *, client_id: UUID, key_id: UUID) -> None:
        self._session_id = token_bytes(SESSION_ID_SIZE)
        self._scope = client_id.bytes + key_id.bytes
        self._cipher = _session_cipher(encryption_key, self._session_id, self._scope)
        self._next_nonce = 0
        self._used_blocks = 0
        self._lock = Lock()

    @property
    def session_id(self) -> bytes:
        """Return the public identifier needed to derive this session's key."""
        return self._session_id

    def encrypt_content(
        self, content: ArchiveContent, id_key: bytes, *, id_hash: ObjectIdHash = ObjectIdHash.SHA256, compression: int = COMPRESSION_NONE, pad: bool = False, identity: tuple[int, ObjectId] | None = None
    ) -> tuple[Object, bytes]:
        """Identify the content, build its final header, and seal the stored body."""
        if identity is None:
            object_type, object_id, _ = identify_archive_content(id_key, content, id_hash=id_hash)
        else:
            object_type, object_id = identity
        if isinstance(content, DataContent):
            plaintext = replace(content, compression=compression).to_plaintext(pad=pad)
        else:
            plaintext = content.to_plaintext(compression, pad=pad)
        header = Object(object_type, object_id, len(plaintext) + ENCRYPTED_BODY_OVERHEAD)
        nonce, ciphertext = self.encrypt(header, plaintext)
        return header, b"".join((self.session_id, nonce, ciphertext))

    def encrypt(self, header: Object, plaintext: bytes) -> tuple[bytes, bytes]:
        """Encrypt with the final object header and return nonce and ciphertext with tag."""
        aad = self._scope + header.to_header()
        data_blocks = (len(plaintext) + _AES_BLOCK_SIZE - 1) // _AES_BLOCK_SIZE
        aad_blocks = (len(aad) + _AES_BLOCK_SIZE - 1) // _AES_BLOCK_SIZE
        # Include the length block and tag mask in the session budget.
        blocks = data_blocks + aad_blocks + 2
        with self._lock:
            if self._next_nonce >= _MAX_SESSION_OBJECTS or self._used_blocks + blocks > _MAX_SESSION_BLOCKS:
                raise OverflowError("Encryption session usage limit reached")
            nonce = self._next_nonce.to_bytes(OBJECT_NONCE_SIZE, "big")
            self._next_nonce += 1
            self._used_blocks += blocks
            return nonce, self._cipher.encrypt(nonce, plaintext, aad)


class ReadSession:
    """Verify one snapshot and retain its ID key and the last session cipher."""

    def __init__(self, encryption_key: bytes, *, client_id: UUID, key_id: UUID) -> None:
        self._encryption_key = encryption_key
        self._client_id = client_id
        self._key_id = key_id
        self._scope = client_id.bytes + key_id.bytes
        self._snapshot_id_key: tuple[ObjectIdHash, bytes] | None = None
        self._last_cipher: tuple[bytes, AESGCM] | None = None

    def decrypt(self, header: Object, ciphertext: bytes, *, session_id: bytes, nonce: bytes) -> bytes:
        """Authenticate the object with the cipher for its stored session ID."""
        if len(nonce) != OBJECT_NONCE_SIZE:
            raise ValueError("Nonce must contain 12 bytes")
        cached = self._last_cipher
        if cached is None or cached[0] != session_id:
            cached = (session_id, _session_cipher(self._encryption_key, session_id, self._scope))
            self._last_cipher = cached
        return cached[1].decrypt(nonce, ciphertext, self._scope + header.to_header())

    def decrypt_content(self, header: Object, body: bytes, *, expected_id: ObjectId, expected_type: int, id_key: bytes | None = None, id_hash: ObjectIdHash = ObjectIdHash.SHA256) -> ArchiveContent:
        """Verify the expected reference and stored body before returning decoded content."""
        if header.object_id != expected_id:
            raise ValueError("Unexpected object ID")
        if header.object_type != expected_type:
            raise ValueError("Unexpected object type")
        if len(body) != header.length or len(body) < ENCRYPTED_BODY_OVERHEAD:
            raise ValueError("Invalid encrypted object body length")

        nonce_end = SESSION_ID_SIZE + OBJECT_NONCE_SIZE
        try:
            plaintext = self.decrypt(header, body[nonce_end:], session_id=body[:SESSION_ID_SIZE], nonce=body[SESSION_ID_SIZE:nonce_end])
        except InvalidTag as error:
            raise ValueError("Object authentication failed") from error

        content: ArchiveContent
        canonical = None
        if expected_type == TYPE_DATA:
            content = DataContent.from_plaintext(plaintext)
        elif expected_type == TYPE_METADATA:
            content, canonical = MetaContent.decode_for_id(plaintext)
        else:
            content = SnapshotRootContent.from_plaintext(plaintext)
            id_hash = ObjectIdHash(cast("str", content.description["hash"]))
            id_key = derive_id_key(self._encryption_key, client_id=self._client_id, key_id=self._key_id, id_hash=id_hash)
        if id_key is None:
            if self._snapshot_id_key is None:
                raise ValueError("Verify the snapshot root before reading its objects")
            id_hash, id_key = self._snapshot_id_key
        actual_id = identify_content(id_key, TYPE_METADATA, canonical, id_hash=id_hash) if canonical is not None else identify_archive_content(id_key, content, id_hash=id_hash)[1]
        if not compare_digest(actual_id, expected_id):
            raise ValueError("Object content does not match its ID")
        if expected_type == TYPE_SNAPSHOT:
            self._snapshot_id_key = (id_hash, id_key)
        return content


def decrypt_object(encryption_key: bytes, header: Object, ciphertext: bytes, *, client_id: UUID, key_id: UUID, session_id: bytes, nonce: bytes) -> bytes:
    """Authenticate and decrypt a single object body."""
    return ReadSession(encryption_key, client_id=client_id, key_id=key_id).decrypt(header, ciphertext, session_id=session_id, nonce=nonce)


def decrypt_content(encryption_key: bytes, id_key: bytes, header: Object, body: bytes, *, client_id: UUID, key_id: UUID, expected_id: ObjectId, expected_type: int, id_hash: ObjectIdHash = ObjectIdHash.SHA256) -> ArchiveContent:
    """Verify and decode a single object."""
    return ReadSession(encryption_key, client_id=client_id, key_id=key_id).decrypt_content(header, body, expected_id=expected_id, expected_type=expected_type, id_key=id_key, id_hash=id_hash)
