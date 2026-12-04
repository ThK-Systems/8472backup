"""Represent the plaintext content of archive snapshot roots."""

from __future__ import annotations

from dataclasses import dataclass
from json import dumps, loads
from struct import Struct
from typing import cast

from p8472backup.archive.compression import BLOCK_HEADER_SIZE, COMPRESSION_NONE, decode_block, encode_block, object_padding
from p8472backup.archive.objects import MAX_OBJECT_BODY_SIZE, OBJECT_ID_SIZE, Object, ObjectId


_ROOT_SUBHEADER = Struct("<QI")


@dataclass(frozen=True)
class SnapshotRootContent:
    """Snapshot description and references to its top-level source entries."""

    description: dict[str, object]
    metadata_ids: tuple[ObjectId, ...] = ()
    padding: bytes = b""

    def __post_init__(self) -> None:
        if not isinstance(self.description.get("backup_config"), dict):
            raise ValueError("Snapshot description must contain a backup_config object")
        if len(self.padding) > 0xFFFFFFFF:
            raise ValueError("Snapshot root exceeds the stored body size limit")
        for metadata_id in self.metadata_ids:
            Object.validate_object_id(metadata_id)

    def to_plaintext(self, compression: int = COMPRESSION_NONE, *, pad: bool = False) -> bytes:
        """Encode the subheader, snapshot description, and metadata references."""
        description = dumps(self.description, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        fixed_size = _ROOT_SUBHEADER.size + len(self.metadata_ids) * OBJECT_ID_SIZE
        padding = self.padding
        block = encode_block(description, compression, MAX_OBJECT_BODY_SIZE - fixed_size - len(padding))
        if pad and not padding:
            padding = object_padding(fixed_size + len(block), fixed_size + BLOCK_HEADER_SIZE + len(description))
        return b"".join((_ROOT_SUBHEADER.pack(len(block), len(padding)), block, *self.metadata_ids, padding))

    @classmethod
    def from_plaintext(cls, plaintext: bytes) -> SnapshotRootContent:
        """Decode authenticated snapshot root plaintext supplied by the client."""
        if not _ROOT_SUBHEADER.size <= len(plaintext) <= MAX_OBJECT_BODY_SIZE:
            raise ValueError(f"Invalid snapshot root plaintext length: {len(plaintext)}")
        description_length: int
        padding_length: int
        description_length, padding_length = _ROOT_SUBHEADER.unpack_from(plaintext)
        if padding_length > len(plaintext) - _ROOT_SUBHEADER.size:
            raise ValueError("Padding exceeds the plaintext length")
        content_end = len(plaintext) - padding_length
        metadata_ids_offset = _ROOT_SUBHEADER.size + description_length
        if metadata_ids_offset > content_end:
            raise ValueError("Snapshot description exceeds the plaintext length")
        if (content_end - metadata_ids_offset) % OBJECT_ID_SIZE:
            raise ValueError("Incomplete metadata ID in snapshot root")

        available = MAX_OBJECT_BODY_SIZE - _ROOT_SUBHEADER.size - (content_end - metadata_ids_offset) - padding_length
        block = decode_block(plaintext[_ROOT_SUBHEADER.size : metadata_ids_offset], available)
        description = loads(block.decode("utf-8"))
        if not isinstance(description, dict):
            raise ValueError("Invalid snapshot description")
        metadata_ids = tuple(plaintext[offset : offset + OBJECT_ID_SIZE] for offset in range(metadata_ids_offset, content_end, OBJECT_ID_SIZE))
        return cls(cast("dict[str, object]", description), metadata_ids, plaintext[content_end:])
