"""Read objects from a published snapshot."""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from p8472backup.archive.objects import Object, ObjectId
from p8472backup.server.lock import RepositoryLock
from p8472backup.storage.file.index import LocationIndex
from p8472backup.storage.file.packs import Pack


@dataclass
class SnapshotReader:
    """Read catalogue members from an opened snapshot under the repository lock."""

    _root_id: ObjectId
    _index: LocationIndex | None
    _catalogue_bits: bytearray
    _pack_directory: Path
    _lock: RepositoryLock
    catalogue_path: Path
    _idle_pack: tuple[int, Pack, BinaryIO] | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def root_id(self) -> ObjectId:
        """Return the object ID where restoration starts."""
        return self._root_id

    def contains_object(self, object_id: ObjectId) -> bool:
        """Return whether the object belongs to the opened snapshot."""
        number = self._require_index().record_number(object_id)
        if number is None:
            return False
        byte, bit = divmod(number, 8)
        return bool(self._catalogue_bits[byte] & (1 << bit))

    def read_object(self, object_id: ObjectId, output: BinaryIO) -> Object:
        """Copy a catalogue member's body to output and return its verified header."""
        with self.open_object(object_id) as (obj, source):
            obj.read_body(source, output)
            return obj

    @contextmanager
    def open_object(self, object_id: ObjectId) -> Generator[tuple[Object, BinaryIO]]:
        """Open a validated catalogue member at its pack position under the lock."""
        location = self._require_index().get(object_id) if self.contains_object(object_id) else None
        if location is None:
            raise FileNotFoundError(f"Object is not in the snapshot catalogue: {object_id.hex()}")
        self._lock.require_held()
        # A nested read needs its own cursor until the caller returns this stream.
        cached, self._idle_pack = self._idle_pack, None
        if cached is not None and cached[0] == location.pack_id and not cached[2].closed:
            _, pack, source = cached
        else:
            if cached is not None:
                cached[2].close()
            path = self._lock.require_held_for(self._pack_directory / f"{location.pack_id}.pack")
            source = path.open("rb")
            pack = None
        try:
            if pack is None:
                pack = Pack.load_header(source)
            obj = pack.read_record_header(source, location.offset, location.length, expected_object_id=object_id)
            yield obj, source
        except BaseException:
            source.close()
            raise

        if self._index is not None and self._idle_pack is None:
            self._idle_pack = location.pack_id, pack, source
        else:
            source.close()

    def close(self) -> None:
        """Close the last pack and release the index and catalogue bitmap."""
        if self._idle_pack is not None:
            self._idle_pack[2].close()
            self._idle_pack = None
        if self._index is not None:
            self._index.close()
            self._index = None
        self._catalogue_bits = bytearray()

    def _require_index(self) -> LocationIndex:
        if self._index is None:
            raise RuntimeError("Snapshot reader is closed")
        return self._index
