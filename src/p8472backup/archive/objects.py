"""Represent archive objects and their common headers."""

from __future__ import annotations

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from struct import Struct
from typing import IO, BinaryIO


type ObjectId = bytes

OBJECT_ID_SIZE = 32

_HEADER = Struct(f"<HH{OBJECT_ID_SIZE}sQ")
_COPY_BUFFER_SIZE = 64 * 1024

HEADER_SIZE = _HEADER.size
FORMAT_VERSION = 1
MAX_OBJECT_BODY_SIZE = 16 * 1024**3

TYPE_DATA = 1
TYPE_METADATA = 2
TYPE_SNAPSHOT = 3

SESSION_ID_SIZE = 24
OBJECT_NONCE_SIZE = 12
ENCRYPTED_BODY_OVERHEAD = SESSION_ID_SIZE + OBJECT_NONCE_SIZE + 16

# Provisional IDs for the encryption envelope.
ENCRYPTION_AES256_GCM = 1
ENCRYPTION_AES256_OCB = 2


class ObjectIdHash(StrEnum):
    """Define the supported keyed object ID algorithms."""

    SHA256 = "sha256"
    BLAKE3 = "blake3"


def identify_content(id_key: bytes, object_type: int, content: bytes, *, id_hash: ObjectIdHash = ObjectIdHash.SHA256) -> ObjectId:
    """Compute the stable ID from the object type and its canonical content."""
    prefix = object_type.to_bytes(2, "little")
    if id_hash == ObjectIdHash.SHA256:
        mac = hmac.new(id_key, prefix, "sha256")
        mac.update(content)
        return mac.digest()

    try:
        from blake3 import blake3
    except ImportError as error:
        raise ValueError("BLAKE3 object IDs require the python3-blake3 package") from error

    hasher = blake3(prefix, key=id_key)
    hasher.update(content)
    return hasher.digest(length=OBJECT_ID_SIZE)


@dataclass(frozen=True)
class Object:
    """Immutable object header and operations on its body stream."""

    object_type: int
    object_id: ObjectId
    length: int
    version: int = FORMAT_VERSION

    def __post_init__(self) -> None:
        """Validate the header state when constructing an object."""
        if self.version != FORMAT_VERSION:
            raise ValueError(f"Unsupported object format version: {self.version}")
        if self.object_type not in (TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT):
            raise ValueError(f"Unsupported object type: {self.object_type}")
        self.validate_object_id(self.object_id)
        if not 0 <= self.length <= MAX_OBJECT_BODY_SIZE:
            raise ValueError("Object body length must be between 0 and 16 GiB")

    @staticmethod
    def validate_object_id(object_id: ObjectId) -> None:
        """Require a bytes object of exactly the object ID size."""
        if type(object_id) is not bytes:
            raise TypeError("Object ID must be bytes")
        if len(object_id) != OBJECT_ID_SIZE:
            raise ValueError(f"Object ID must contain exactly {OBJECT_ID_SIZE} bytes")

    def to_header(self) -> bytes:
        """Serialize the object's validated state as a 44-byte header."""
        return _HEADER.pack(self.object_type, self.version, self.object_id, self.length)

    def read_body(self, source: BinaryIO, output: IO[bytes] | None = None, *, on_block: Callable[[bytes], None] | None = None) -> None:
        """Consume exactly the declared body length, optionally copying and reporting each block."""
        remaining = self.length
        while remaining:
            block = source.read(min(remaining, _COPY_BUFFER_SIZE))
            if not block:
                raise ValueError("Truncated object body")
            if len(block) > remaining:
                raise ValueError("Object body exceeds its declared length")
            if output is not None and output.write(block) != len(block):
                raise OSError("Short write while copying object body")
            if on_block is not None:
                on_block(block)
            remaining -= len(block)

    @classmethod
    def from_header(cls, header: bytes) -> Object:
        """Construct an object from exactly 44 bytes, without reading its body."""
        if len(header) != HEADER_SIZE:
            raise ValueError(f"Object header must contain exactly {HEADER_SIZE} bytes")

        object_type: int
        version: int
        object_id: ObjectId
        length: int
        object_type, version, object_id, length = _HEADER.unpack(header)
        return cls(object_type=object_type, object_id=object_id, length=length, version=version)
