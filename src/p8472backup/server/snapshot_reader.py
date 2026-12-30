"""Read objects from a published snapshot."""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from p8472backup.archive.objects import Object, ObjectId
from p8472backup.protocol.protected_key import ProtectedKey
from p8472backup.server.lock import RepositoryLock
from p8472backup.server.repository import Repository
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
    _repository: Repository
    _idle_pack: tuple[int, Pack, BinaryIO] | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def root_id(self) -> ObjectId:
        """Return the object ID where restoration starts."""
        return self._root_id

    def get_protected_key(self, backup_set_id: UUID) -> ProtectedKey:
        """Read a mount key without trying to acquire the same exclusive lock twice."""
        from p8472backup.server.repository_service import RepositoryService

        key_id = self._repository.get_backup_set(backup_set_id).key_id
        return RepositoryService.read_protected_key(self._repository, key_id, self._lock)

    def contains_object(self, object_id: ObjectId) -> bool:
        """Return whether the object belongs to the opened snapshot."""
        number = self._require_index().record_number(object_id)
        if number is None:
            return False
        byte, bit = divmod(number, 8)
        return bool(self._catalogue_bits[byte] & (1 << bit))

    def scan_order(self, ids: tuple[ObjectId, ...], remaining: int, max_record: int) -> tuple[ObjectId, ...]:
        """Group nearby index records only when the whole batch fits the reply."""
        index = self._require_index()
        ordered: list[tuple[int, ObjectId]] = []
        for object_id in ids:
            number = index.record_number(object_id)
            if number is None:
                raise FileNotFoundError(f"Object is not in the snapshot catalogue: {object_id.hex()}")
            ordered.append((number, object_id))
        ordered.sort()
        # The type is only known after reading the pack header. Count every
        # eligible record as metadata so a partial batch stays in catalogue order.
        for number, _ in ordered:
            length = index.record_length(number)
            if length <= max_record:
                remaining -= length
                if remaining < 0:
                    return ids
        return tuple(object_id for _, object_id in ordered)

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

    def close_pack(self) -> None:
        """Discard the buffered cursor before sendfile moves a duplicated descriptor."""
        if self._idle_pack is not None:
            self._idle_pack[2].close()
            self._idle_pack = None

    def close(self) -> None:
        """Close the last pack and release the index and catalogue bitmap."""
        self.close_pack()
        if self._index is not None:
            self._index.close()
            self._index = None
        self._catalogue_bits = bytearray()

    def _require_index(self) -> LocationIndex:
        if self._index is None:
            raise RuntimeError("Snapshot reader is closed")
        return self._index
