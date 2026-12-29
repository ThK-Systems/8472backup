"""Read and write packs of archive objects."""

from __future__ import annotations

import os
from collections.abc import Callable, Generator, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from struct import Struct
from tempfile import NamedTemporaryFile, SpooledTemporaryFile
from typing import BinaryIO

from p8472backup.archive.objects import HEADER_SIZE as OBJECT_HEADER_SIZE, MAX_OBJECT_BODY_SIZE, OBJECT_ID_SIZE, Object, ObjectId


_HEADER = Struct("<HIQ")
_LOCATION_RECORD = Struct(f"<{OBJECT_ID_SIZE}sQQ")

HEADER_SIZE = _HEADER.size
CHECKSUM_SIZE = 32
FORMAT_VERSION = 1
DEFAULT_TARGET_SIZE = 50_000_000
_CHECKSUM_BUFFER_SIZE = 64 * 1024
_LOCATION_BUFFER_SIZE = 256 * 1024


@dataclass(frozen=True)
class Pack:
    """Immutable pack header and operations on stored object records."""

    object_count: int
    body_length: int
    version: int = FORMAT_VERSION

    def __post_init__(self) -> None:
        """Reject unsupported formats and impossible record counts or sizes."""
        if self.version != FORMAT_VERSION:
            raise ValueError(f"Unsupported pack format version: {self.version}")
        if not 1 <= self.object_count <= 2**32 - 1:
            raise ValueError("Pack object count must be between 1 and 2^32 - 1")
        if not 0 <= self.body_length <= 2**64 - 1:
            raise ValueError("Pack body length must fit an unsigned 64-bit integer")
        if self.body_length < self.object_count * OBJECT_HEADER_SIZE:
            raise ValueError("Pack body is too short for its declared object count")
        if self.body_length > self.object_count * (OBJECT_HEADER_SIZE + MAX_OBJECT_BODY_SIZE):
            raise ValueError("Pack body exceeds the maximum size of its declared objects")

    def to_header(self) -> bytes:
        """Serialize the validated header state as 14 bytes."""
        return _HEADER.pack(self.version, self.object_count, self.body_length)

    @classmethod
    def from_header(cls, header: bytes) -> Pack:
        """Construct a pack from exactly 14 bytes without reading its records."""
        if len(header) != HEADER_SIZE:
            raise ValueError(f"Pack header must contain exactly {HEADER_SIZE} bytes")

        version: int
        object_count: int
        body_length: int
        version, object_count, body_length = _HEADER.unpack(header)
        return cls(object_count=object_count, body_length=body_length, version=version)

    @classmethod
    def write_to(
        cls,
        path: Path,
        records: Iterator[tuple[Object, BinaryIO]],
        target_size: int = DEFAULT_TARGET_SIZE,
        *,
        on_stored: Callable[[ObjectId, int, int], None] | None = None,
        temporary_prefix: str = ".pack-",
    ) -> Pack:
        """Publish one pack, leaving later records in the iterator for the next pack.

        Each stream supplies exactly the declared body bytes from its current
        position. The caller owns the streams and uses an unused destination path.
        After the pack and directory are synced, on_stored receives each object
        ID, header offset, and total record length in pack order.
        """
        if target_size <= 0:
            raise ValueError("Pack target size must be positive")

        with SpooledTemporaryFile(max_size=_LOCATION_BUFFER_SIZE, dir=str(path.parent)) as locations:
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                output = NamedTemporaryFile(dir=path.parent, prefix=temporary_prefix, delete=False)
                temporary_path = Path(output.name)
                try:
                    with output:
                        output.write(bytes(HEADER_SIZE))
                        checksum = sha256()
                        object_count = 0
                        body_length = 0
                        for obj, body in records:
                            header = obj.to_header()
                            output.write(header)
                            checksum.update(header)
                            obj.read_body(body, output.file, on_block=checksum.update)

                            length = OBJECT_HEADER_SIZE + obj.length
                            if on_stored is not None:
                                locations.write(_LOCATION_RECORD.pack(obj.object_id, HEADER_SIZE + body_length, length))
                            object_count += 1
                            body_length += length
                            if body_length >= target_size or object_count == 2**32 - 1:
                                break

                        pack = cls(object_count=object_count, body_length=body_length)
                        # Hash the final header last so the records are read only once.
                        pack_header = pack.to_header()
                        checksum.update(pack_header)
                        output.write(checksum.digest())
                        output.seek(0)
                        output.write(pack_header)
                        output.flush()
                        os.fsync(output.fileno())
                    os.link(temporary_path, path)
                finally:
                    temporary_path.unlink()
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)

            if on_stored is not None:
                locations.seek(0)
                while entry := locations.read(_LOCATION_RECORD.size):
                    object_id: ObjectId
                    offset: int
                    object_id, offset, length = _LOCATION_RECORD.unpack(entry)
                    on_stored(object_id, offset, length)
        return pack

    @classmethod
    def load_from(cls, path: Path) -> Pack:
        """Load the header of a stored pack and validate the file size."""
        with path.open("rb") as source:
            return cls.load_header(source)

    @classmethod
    def load_header(cls, source: BinaryIO) -> Pack:
        """Validate the header and file size of a newly opened pack."""
        pack = cls.from_header(source.read(HEADER_SIZE))
        if os.fstat(source.fileno()).st_size != HEADER_SIZE + pack.body_length + CHECKSUM_SIZE:
            raise ValueError("Pack file length does not match its header")
        return pack

    @classmethod
    def verify_checksum(cls, path: Path) -> None:
        """Read the pack records sequentially and verify the checksum trailer."""
        with path.open("rb") as source:
            pack = cls.load_header(source)
            checksum = sha256()
            remaining = pack.body_length
            buffer = memoryview(bytearray(min(remaining, _CHECKSUM_BUFFER_SIZE)))
            while remaining:
                count = source.readinto(buffer[:remaining])
                if not count:
                    raise ValueError("Truncated pack body")
                checksum.update(buffer[:count])
                remaining -= count
            checksum.update(pack.to_header())
            if source.read(CHECKSUM_SIZE) != checksum.digest():
                raise ValueError("Pack checksum mismatch")

    @classmethod
    def iter_object_headers(cls, path: Path) -> Iterator[tuple[int, Object]]:
        """Validate a pack's record boundaries as its object headers are consumed."""
        with closing(cls.iter_objects(path)) as records:
            for offset, obj, _ in records:
                yield offset, obj

    @classmethod
    def iter_objects(cls, path: Path) -> Generator[tuple[int, Object, BinaryIO]]:
        """Yield validated headers and a stream positioned at each record's body."""
        with path.open("rb") as source:
            pack = cls.load_header(source)
            end = HEADER_SIZE + pack.body_length
            offset = HEADER_SIZE
            for _ in range(pack.object_count):
                source.seek(offset)
                obj = Object.from_header(source.read(OBJECT_HEADER_SIZE))
                next_offset = offset + OBJECT_HEADER_SIZE + obj.length
                if next_offset > end:
                    raise ValueError("Object record extends past the pack body")
                yield offset, obj, source
                offset = next_offset
            if offset != end:
                raise ValueError("Object records do not fill the declared pack body")

    @classmethod
    def read_object_header(cls, path: Path, offset: int, length: int) -> Object:
        """Read and validate the object header at a known location."""
        with path.open("rb") as source:
            pack = cls.load_header(source)
            return pack.read_record_header(source, offset, length)

    def read_record_header(self, source: BinaryIO, offset: int, length: int, *, expected_object_id: ObjectId | None = None) -> Object:
        """Validate an indexed record in this pack and position the stream at its body."""
        if offset < HEADER_SIZE or length < OBJECT_HEADER_SIZE or offset + length > HEADER_SIZE + self.body_length:
            raise ValueError("Object location lies outside the pack body")

        source.seek(offset)
        obj = Object.from_header(source.read(OBJECT_HEADER_SIZE))
        if OBJECT_HEADER_SIZE + obj.length != length:
            raise ValueError("Object record length does not match its location")
        if expected_object_id is not None and obj.object_id != expected_object_id:
            raise ValueError("Pack object ID does not match the requested object ID")
        return obj

    @classmethod
    @contextmanager
    def open_object(cls, path: Path, offset: int, length: int, *, expected_object_id: ObjectId | None = None) -> Generator[tuple[Object, BinaryIO]]:
        """Validate a record and open its pack at the start of the object body."""
        with path.open("rb") as source:
            pack = cls.load_header(source)
            obj = pack.read_record_header(source, offset, length, expected_object_id=expected_object_id)
            yield obj, source

    @classmethod
    def read_object(cls, path: Path, offset: int, length: int, output: BinaryIO, *, expected_object_id: ObjectId | None = None) -> Object:
        """Validate the record length and any expected ID before copying its body."""
        with cls.open_object(path, offset, length, expected_object_id=expected_object_id) as (obj, source):
            obj.read_body(source, output)
            return obj
