"""Collect and deduplicate objects for one snapshot."""

from collections.abc import Callable, Generator, Iterable, Iterator
from pathlib import Path
from typing import BinaryIO

from p8472backup.archive.objects import TYPE_SNAPSHOT, Object, ObjectId
from p8472backup.common.error import InconsistentStateError
from p8472backup.server.lock import RepositoryLock
from p8472backup.server.snapshot import ObjectCatalogue, reserve_catalogue_entry
from p8472backup.storage.file.index import LocationIndex, ObjectLocation
from p8472backup.storage.file.packs import Pack


type BackupRecords = Iterator[tuple[Object, BinaryIO]] | Callable[[SnapshotWriter], Iterator[tuple[Object, BinaryIO]]]


class BackupInputClosedError(EOFError):
    """The backup connection ended during announcement, before any records arrived."""


class SnapshotWriter:
    """Track one snapshot using the caller's open index and repository lock."""

    def __init__(self, index: LocationIndex, lock: RepositoryLock, pack_directory: Path) -> None:
        self._index = index
        self._lock = lock
        self._pack_directory = pack_directory
        self._object_ids: set[ObjectId] = set()
        self._pending_ids: set[ObjectId] = set()
        self._root_id: ObjectId | None = None

    @property
    def announced_object_count(self) -> int:
        """Return the number of distinct IDs registered so far."""
        return len(self._object_ids)

    def announce_objects(self, object_ids: Iterable[ObjectId]) -> tuple[ObjectId, ...]:
        """Register non-root IDs and return those newly requested for upload."""
        self._require_open()
        missing: list[ObjectId] = []
        for object_id in object_ids:
            if object_id not in self._object_ids and self._add_object_id(object_id) is None:
                missing.append(object_id)
        return tuple(missing)

    def requires_object(self, object_id: ObjectId) -> bool:
        """Check whether an announced object is still needed for this snapshot."""
        self._require_open()
        return object_id in self._pending_ids

    def missing_records(self, records: BackupRecords) -> Generator[tuple[Object, BinaryIO]]:
        """Yield records for pack writing through the complete final root.

        The pack writer consumes each yielded body before advancing. The input
        iterator must also allow advancing past an unread non-root body.
        """
        self._require_open()
        source = records(self) if callable(records) else records
        for obj, body in source:
            object_id = obj.object_id
            is_root = obj.object_type == TYPE_SNAPSHOT
            announced = object_id in self._object_ids
            if is_root:
                if announced:
                    raise ValueError("Snapshot root ID matches an earlier object in the backup")
                if self._pending_ids:
                    raise ValueError("Snapshot root arrived before all requested objects were received")

            location = None if announced else self._add_object_id(object_id)
            if object_id in self._pending_ids:
                yield obj, body
                self._pending_ids.remove(object_id)
            elif is_root and location is not None:
                pack = self._lock.require_held_for(self._pack_directory / f"{location.pack_id}.pack")
                stored = Pack.read_object_header(pack, location.offset, location.length)
                if stored.object_type != TYPE_SNAPSHOT or stored.object_id != object_id:
                    raise InconsistentStateError("Indexed snapshot root does not match the stored object")
                obj.read_body(body)
            if is_root:
                self._root_id = object_id
                return

    def finish(self) -> tuple[ObjectId, ObjectCatalogue]:
        """Return the root and catalogue after pack writing has completed."""
        if self._root_id is None:
            raise ValueError("Backup input ended before the final snapshot root")
        return self._root_id, ObjectCatalogue(frozenset(self._object_ids))

    def _require_open(self) -> None:
        self._lock.require_held()
        if self._root_id is not None:
            raise RuntimeError("Snapshot input is already complete")

    def _add_object_id(self, object_id: ObjectId) -> ObjectLocation | None:
        location = self._index.get(object_id)
        reserve_catalogue_entry(len(self._object_ids))
        self._object_ids.add(object_id)
        if location is None:
            self._pending_ids.add(object_id)
        return location
