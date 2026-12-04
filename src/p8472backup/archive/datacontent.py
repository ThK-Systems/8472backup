"""Represent the plaintext content of archive data objects."""

from __future__ import annotations

from dataclasses import dataclass
from struct import Struct

from p8472backup.archive.compression import (
    COMPRESSION_ALGORITHMS as COMPRESSION_ALGORITHMS,
    COMPRESSION_LZ4 as COMPRESSION_LZ4,
    COMPRESSION_NONE as COMPRESSION_NONE,
    COMPRESSION_ZSTD as COMPRESSION_ZSTD,
    compress,
    decompress,
    object_padding,
)
from p8472backup.archive.objects import MAX_OBJECT_BODY_SIZE


_DATA_SUBHEADER = Struct("<BQI")
DATA_CONTENT_HEADER_SIZE = _DATA_SUBHEADER.size


@dataclass(frozen=True)
class DataContent:
    """Client-side plaintext content of a type 1 archive object."""

    compression: int
    chunk_size: int
    data: bytes
    padding: bytes = b""

    def __post_init__(self) -> None:
        if self.compression not in (COMPRESSION_NONE, COMPRESSION_LZ4, COMPRESSION_ZSTD):
            raise ValueError(f"Unsupported chunk compression: {self.compression}")
        if self.chunk_size != len(self.data):
            raise ValueError("Uncompressed data length must match chunk_size")
        if len(self.padding) > 0xFFFFFFFF or _DATA_SUBHEADER.size + len(self.data) + len(self.padding) > MAX_OBJECT_BODY_SIZE:
            raise ValueError("Data object exceeds the stored body size limit")

    def to_plaintext(self, *, pad: bool = False) -> bytes:
        """Encode the chunk and record compression only when it reduces the size."""
        compression, data = compress(self.data, self.compression)
        padding = self.padding
        if pad and not padding:
            padding = object_padding(_DATA_SUBHEADER.size + len(data), _DATA_SUBHEADER.size + self.chunk_size)
        return _DATA_SUBHEADER.pack(compression, self.chunk_size, len(padding)) + data + padding

    @classmethod
    def from_plaintext(cls, plaintext: bytes, compression: int | None = None) -> DataContent:
        """Decode authenticated plaintext and optionally verify its compression ID."""
        if not _DATA_SUBHEADER.size <= len(plaintext) <= MAX_OBJECT_BODY_SIZE:
            raise ValueError(f"Invalid data object plaintext length: {len(plaintext)}")
        stored_compression: int
        chunk_size: int
        padding_length: int
        stored_compression, chunk_size, padding_length = _DATA_SUBHEADER.unpack_from(plaintext)
        if compression is not None and compression != stored_compression:
            raise ValueError("Stored compression does not match expected compression")
        if _DATA_SUBHEADER.size + chunk_size > MAX_OBJECT_BODY_SIZE:
            raise ValueError(f"Invalid chunk size: {chunk_size}")

        if padding_length > len(plaintext) - _DATA_SUBHEADER.size:
            raise ValueError("Padding exceeds the plaintext length")
        data_end = len(plaintext) - padding_length
        data = decompress(plaintext[_DATA_SUBHEADER.size : data_end], stored_compression, chunk_size)
        return cls(stored_compression, chunk_size, data, plaintext[data_end:])
