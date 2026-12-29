"""Represent the plaintext content of archive metadata objects."""

from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import dataclass, field
from json import dumps, loads
from stat import S_IFBLK, S_IFCHR, S_IFDIR, S_IFIFO, S_IFLNK, S_IFREG
from struct import Struct
from typing import cast

from p8472backup.archive._metadata import decode_canonical
from p8472backup.archive.compression import BLOCK_HEADER_SIZE, COMPRESSION_NONE, decode_block, encode_block, object_padding
from p8472backup.archive.objects import MAX_OBJECT_BODY_SIZE, OBJECT_ID_SIZE, Object, ObjectId


_META_SUBHEADER = Struct("<QI")
ENTRY_MODES = {"file": S_IFREG, "directory": S_IFDIR, "symlink": S_IFLNK, "fifo": S_IFIFO, "block-device": S_IFBLK, "character-device": S_IFCHR}


@dataclass(frozen=True)
class MetaContent:
    """Attributes and references for one filesystem entry."""

    metadata: dict[str, object]
    chunk_ids: tuple[ObjectId, ...] = ()
    children: dict[bytes, ObjectId] = field(default_factory=dict[bytes, ObjectId])
    padding: bytes = b""

    def __post_init__(self) -> None:
        entry_type = self.metadata.get("type")
        if not isinstance(entry_type, str) or entry_type not in ENTRY_MODES:
            raise ValueError("Invalid filesystem entry type")
        if self.chunk_ids and entry_type != "file":
            raise ValueError("Only regular files can reference data chunks")
        if self.children and entry_type != "directory":
            raise ValueError("Only directories can reference child entries")
        if len(self.padding) > 0xFFFFFFFF:
            raise ValueError("Metadata object exceeds the stored body size limit")
        for chunk_id in self.chunk_ids:
            Object.validate_object_id(chunk_id)
        for name, child_id in self.children.items():
            if name in (b"", b".", b"..") or b"/" in name or b"\x00" in name:
                raise ValueError("Invalid directory child name")
            Object.validate_object_id(child_id)

    def to_plaintext(self, compression: int = COMPRESSION_NONE, *, pad: bool = False) -> bytes:
        """Encode attributes and children followed by ordered binary chunk IDs."""
        children = {b64encode(name).decode("ascii"): child_id.hex() for name, child_id in self.children.items()}
        document = dumps({"metadata": self.metadata, "children": children}, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        fixed_size = _META_SUBHEADER.size + len(self.chunk_ids) * OBJECT_ID_SIZE
        padding = self.padding
        block = encode_block(document, compression, MAX_OBJECT_BODY_SIZE - fixed_size - len(padding))
        if pad and not padding:
            padding = object_padding(fixed_size + len(block), fixed_size + BLOCK_HEADER_SIZE + len(document))
        return b"".join((_META_SUBHEADER.pack(len(block), len(padding)), block, *self.chunk_ids, padding))

    @classmethod
    def from_plaintext(cls, plaintext: bytes) -> MetaContent:
        """Decode authenticated metadata plaintext supplied by the client."""
        return cls.decode_for_id(plaintext)[0]

    @classmethod
    def decode_for_id(cls, plaintext: bytes) -> tuple[MetaContent, bytes | None]:
        """Decode metadata and reuse its document for the ID only if it is canonical."""
        if not _META_SUBHEADER.size <= len(plaintext) <= MAX_OBJECT_BODY_SIZE:
            raise ValueError(f"Invalid metadata object plaintext length: {len(plaintext)}")
        metadata_length: int
        padding_length: int
        metadata_length, padding_length = _META_SUBHEADER.unpack_from(plaintext)
        if padding_length > len(plaintext) - _META_SUBHEADER.size:
            raise ValueError("Padding exceeds the plaintext length")
        content_end = len(plaintext) - padding_length
        chunk_ids_offset = _META_SUBHEADER.size + metadata_length
        if chunk_ids_offset > content_end:
            raise ValueError("Metadata block exceeds the plaintext length")
        if (content_end - chunk_ids_offset) % OBJECT_ID_SIZE:
            raise ValueError("Incomplete chunk ID in metadata object")

        available = MAX_OBJECT_BODY_SIZE - _META_SUBHEADER.size - (content_end - chunk_ids_offset) - padding_length
        block = decode_block(plaintext[_META_SUBHEADER.size : chunk_ids_offset], available)
        chunk_ids = tuple(plaintext[offset : offset + OBJECT_ID_SIZE] for offset in range(chunk_ids_offset, content_end, OBJECT_ID_SIZE))
        fields = decode_canonical(block)
        if fields is not None:
            content = cls(fields[0], chunk_ids, fields[1], plaintext[content_end:])
            if not padding_length and plaintext[_META_SUBHEADER.size] == COMPRESSION_NONE:
                return content, plaintext
            encoded = encode_block(block, COMPRESSION_NONE, available)
            return content, b"".join((_META_SUBHEADER.pack(len(encoded), 0), encoded, plaintext[chunk_ids_offset:content_end]))

        # Nested attributes, escapes and other valid JSON need the general decoder
        # and the writer's canonical serialization before checking the ID.
        document = loads(block.decode("utf-8"))
        if not isinstance(document, dict) or document.keys() != {"metadata", "children"} or not isinstance(document["metadata"], dict) or not isinstance(document["children"], dict):
            raise ValueError("Invalid metadata block")
        metadata = cast("dict[str, object]", document["metadata"])
        children: dict[bytes, ObjectId] = {}
        for encoded_name, encoded_id in cast("dict[str, object]", document["children"]).items():
            name = b64decode(encoded_name, validate=True)
            if name in children or not isinstance(encoded_id, str):
                raise ValueError("Invalid directory child reference")
            children[name] = bytes.fromhex(encoded_id)
        return cls(metadata, chunk_ids, children, plaintext[content_end:]), None
