"""Server-readable snapshot data."""

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from p8472backup.archive.objects import ObjectId
from p8472backup.server.memory import reserve_workspace


SNAPSHOT_VERSION = 1


def reserve_catalogue_entry(count: int) -> None:
    """Reserve memory for catalogue construction in blocks."""
    if count % 256 == 0:
        # Include ID bytes, growing sets, and the immutable copy at publication.
        reserve_workspace("snapshot catalogue", (count + 256) * 512)


@dataclass(frozen=True)
class ObjectCatalogue:
    """The immutable set of object IDs required by a snapshot."""

    object_ids: frozenset[ObjectId]


@dataclass(frozen=True)
class Snapshot:
    """Server-readable metadata and membership of a committed snapshot."""

    snapshot_id: UUID
    backup_set_id: UUID
    root_id: ObjectId
    committed_at: datetime
    protected_until: datetime
    _catalogue: ObjectCatalogue | None = field(compare=False, repr=False)
    version: int = SNAPSHOT_VERSION
    comment: str | None = None

    @property
    def object_catalog(self) -> ObjectCatalogue:
        """Return the catalogue of a fully loaded snapshot."""
        if self._catalogue is None:
            raise RuntimeError("Load the snapshot catalogue through SnapshotService.get_snapshot()")
        return self._catalogue
