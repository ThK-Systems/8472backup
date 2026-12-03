"""Derive protection keys and encrypt object bodies with per-session AES keys."""

from secrets import token_bytes
from threading import Lock
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from p8472backup.archive.objects import Object


_KEY_SIZE = 32
_PROTECTION_SALT_SIZE = 16
_SESSION_ID_SIZE = 24
_NONCE_SIZE = 12
_AES_BLOCK_SIZE = 16
_MAX_SESSION_OBJECTS = 2**24
_MAX_SESSION_BLOCKS = 2**32
_SESSION_CONTEXT = b"8472backup AES-256-GCM write session v1\0"


def derive_protection_key(passphrase: str, salt: bytes) -> bytes:
    """Derive a key to protect stored key material using Argon2id."""
    if not passphrase:
        raise ValueError("Passphrase must not be empty")
    if len(salt) != _PROTECTION_SALT_SIZE:
        raise ValueError("Protection salt must contain 16 bytes")
    kdf = Argon2id(salt=salt, length=_KEY_SIZE, iterations=3, lanes=4, memory_cost=128 * 1024)
    return kdf.derive(passphrase.encode("utf-8"))


def _session_cipher(encryption_key: bytes, session_id: bytes, scope: bytes) -> AESGCM:
    """Derive a session key in the selected client and key domain."""
    if len(encryption_key) != _KEY_SIZE:
        raise ValueError("Encryption key must contain 32 bytes")
    if len(session_id) != _SESSION_ID_SIZE:
        raise ValueError("Session ID must contain 24 bytes")
    key = HKDF(algorithm=SHA256(), length=_KEY_SIZE, salt=session_id, info=_SESSION_CONTEXT + scope).derive(encryption_key)
    return AESGCM(key)


class WriteSession:
    """Own one session key, its nonce counter, and its usage limits."""

    def __init__(self, encryption_key: bytes, *, client_id: UUID, key_id: UUID) -> None:
        self._session_id = token_bytes(_SESSION_ID_SIZE)
        self._scope = client_id.bytes + key_id.bytes
        self._cipher = _session_cipher(encryption_key, self._session_id, self._scope)
        self._next_nonce = 0
        self._used_blocks = 0
        self._lock = Lock()

    @property
    def session_id(self) -> bytes:
        """Return the public identifier needed to derive this session's key."""
        return self._session_id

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
            nonce = self._next_nonce.to_bytes(_NONCE_SIZE, "big")
            self._next_nonce += 1
            self._used_blocks += blocks
            return nonce, self._cipher.encrypt(nonce, plaintext, aad)


def decrypt_object(encryption_key: bytes, header: Object, ciphertext: bytes, *, client_id: UUID, key_id: UUID, session_id: bytes, nonce: bytes) -> bytes:
    """Derive the original session key and verify the object before returning its body."""
    if len(nonce) != _NONCE_SIZE:
        raise ValueError("Nonce must contain 12 bytes")
    scope = client_id.bytes + key_id.bytes
    cipher = _session_cipher(encryption_key, session_id, scope)
    return cipher.decrypt(nonce, ciphertext, scope + header.to_header())
