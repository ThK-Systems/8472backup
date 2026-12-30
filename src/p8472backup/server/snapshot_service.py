"""Create and retrieve snapshots for an authorized backup set."""

import os
from collections.abc import Generator, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import file_digest, sha256
from itertools import chain, count
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO
from uuid import UUID, uuid4

from p8472backup.archive.objects import HEADER_SIZE as OBJECT_HEADER_SIZE, OBJECT_ID_SIZE, TYPE_SNAPSHOT, Object, ObjectId
from p8472backup.common.error import BackupCleanupRequiredError, InconsistentStateError, MemoryBusyError, MemoryLimitError
from p8472backup.common.log import Log
from p8472backup.common.retention import parse_newest, parse_prune_rule, shift_months
from p8472backup.protocol.backup import MAX_SNAPSHOT_COMMENT_CHARS
from p8472backup.server import trusted_time
from p8472backup.server.admission import reserve_operation
from p8472backup.server.json_file import is_json_object, read_json, read_json_file, sync_directory, write_json
from p8472backup.server.lock import RepositoryLock
from p8472backup.server.memory import MemoryReservation, reserve_workspace
from p8472backup.server.metadata_recovery import MetadataRecovery
from p8472backup.server.metrics import current_metrics
from p8472backup.server.repository import BackupSet, Repository
from p8472backup.server.retention.policy import retained_snapshots
from p8472backup.server.snapshot import SNAPSHOT_VERSION, ObjectCatalogue, Snapshot, reserve_catalogue_entry
from p8472backup.server.snapshot_listing import BackupSetListing, SnapshotListEntry
from p8472backup.server.snapshot_reader import SnapshotReader
from p8472backup.server.snapshot_writer import BackupInputClosedError, BackupRecords, SnapshotWriter
from p8472backup.storage.file._index import mark_catalogue
from p8472backup.storage.file.index import IndexBucketCache, LocationIndex, ObjectLocation
from p8472backup.storage.file.packs import CHECKSUM_SIZE as PACK_CHECKSUM_SIZE, DEFAULT_TARGET_SIZE, HEADER_SIZE as PACK_HEADER_SIZE, Pack


DEFAULT_PROTECTION_DURATION = timedelta(days=7)
DEFAULT_COMPACT_THRESHOLD_PERCENT = 25
SNAPSHOT_REGISTRY_NAME = "snapshot-registry.json"
SNAPSHOT_REGISTRY_VERSION = 1
RUN_MARKER_PREFIX = ".in-progress-"
COMPACTION_MARKER = ".compaction-pending"
_COMPACTION_TEMPORARY_PREFIX = ".compact-"


class SnapshotNotPublishedError(FileNotFoundError):
    """The snapshot is absent from the published register for the set."""


class SnapshotProtectedError(ValueError):
    """Minimum protection prevents removing the requested snapshot."""


type _MountCatalogueKey = tuple[Path, UUID, ObjectId, bytes, bytes]


class MountCatalogueCache:
    """Keep the most recent membership bitmap and index lookup for one mount connection."""

    def __init__(self) -> None:
        self.entry: tuple[_MountCatalogueKey, bytearray] | None = None
        self.index_buckets = IndexBucketCache()
        self._memory = MemoryReservation()

    def remember(self, key: _MountCatalogueKey, bitmap: bytearray) -> None:
        """Retain the bitmap if the connection can reserve space for it."""
        try:
            self._memory.resize(len(bitmap) + 256)
        except MemoryBusyError, MemoryLimitError:
            self.clear()
        else:
            self.entry = key, bitmap

    def clear(self) -> None:
        """Drop the cached bitmap and release its reservation."""
        self.entry = None
        self._memory.close()


def configured_protection_duration(override: timedelta | None) -> timedelta:
    """Use the common protection default unless a duration is supplied."""
    if override is None:
        return DEFAULT_PROTECTION_DURATION
    if override < timedelta():
        raise ValueError("Snapshot protection duration must be nonnegative")
    return override


def backup_temporary_prefix(snapshot_id: UUID) -> str:
    """Return the common prefix for a backup run's temporary files."""
    return f".backup-{snapshot_id}-"


@dataclass(frozen=True)
class _SnapshotMetadata:
    root_id: ObjectId
    committed_at: datetime
    protected_until: datetime
    catalogue_checksum: bytes
    comment: str | None


@dataclass(frozen=True)
class _SnapshotRegistry:
    snapshots: dict[UUID, UUID]
    pending_deletions: dict[UUID, UUID]


@dataclass(frozen=True)
class PackUsage:
    """Physical and live bytes of a finalized pack in one key domain."""

    key_id: UUID
    pack_id: int
    total_bytes: int
    live_bytes: int

    @property
    def reclaimable_bytes(self) -> int:
        """Return the bytes that compaction can reclaim from this pack."""
        return self.total_bytes - self.live_bytes


class SnapshotService:
    """Use one repository, backup set, and key domain for snapshot operations."""

    def validate_comment(self, comment: object) -> str | None:
        """Validate a server-readable snapshot comment."""
        if comment is None:
            return None
        if not isinstance(comment, str):
            raise ValueError("Invalid snapshot comment")
        if len(comment) > MAX_SNAPSHOT_COMMENT_CHARS:
            raise ValueError(f"Snapshot comment must be at most {MAX_SNAPSHOT_COMMENT_CHARS} characters")
        return comment

    @contextmanager
    def backup_run(self, repository: Repository, backup_set: BackupSet, lock: RepositoryLock, *, auto_cleanup: bool) -> Generator[UUID]:
        """Reserve a snapshot ID for a backup that holds the repository lock."""
        directory = self._backup_directory(repository.snapshots_root / str(backup_set.backup_set_id), lock)
        if any(path.name.startswith(RUN_MARKER_PREFIX) for path in directory.iterdir()):
            if not auto_cleanup:
                raise BackupCleanupRequiredError(f"Cleanup required for backup set {backup_set.backup_set_id}")
            self.cleanup(repository, backup_set, lock)

        snapshot_id = uuid4()
        marker = directory / f"{RUN_MARKER_PREFIX}{snapshot_id}"
        with marker.open("xb") as output:
            os.fsync(output.fileno())
        sync_directory(directory)
        Log.info("Backup started client_id=%s backup_set_id=%s snapshot_id=%s", repository.client_id, backup_set.backup_set_id, snapshot_id)

        try:
            yield snapshot_id
        except BackupInputClosedError:
            marker.unlink()
            sync_directory(directory)
            raise
        except BaseException as error:
            if auto_cleanup or isinstance(error, (MemoryBusyError, MemoryLimitError)):
                try:
                    self.cleanup(repository, backup_set, lock)
                except Exception as cleanup_error:
                    error.add_note(f"Automatic cleanup failed: {cleanup_error}")
                    Log.warning("Automatic cleanup failed client_id=%s backup_set_id=%s snapshot_id=%s reason=%s", repository.client_id, backup_set.backup_set_id, snapshot_id, type(cleanup_error).__name__)
                    if isinstance(error, MemoryBusyError):
                        raise InconsistentStateError("Cleanup required after backup memory admission failed") from error
            raise
        else:
            try:
                marker.unlink()
                sync_directory(directory)
            except OSError as error:
                error.add_note(f"Snapshot {snapshot_id} committed before run marker removal completed.")
                raise

    def cleanup(self, repository: Repository, backup_set: BackupSet, lock: RepositoryLock) -> int:
        """Remove files belonging to stopped runs and return their count."""
        try:
            registry = self._read_registry(repository, lock)
        except MemoryBusyError:
            raise
        except (OSError, ValueError) as error:
            raise InconsistentStateError(f"Cannot read the snapshot register: {error}") from error

        set_id = backup_set.backup_set_id
        directory = self._backup_directory(repository.snapshots_root / str(set_id), lock)
        markers: dict[UUID, Path] = {}
        unpublished: list[Path] = []
        for path in directory.iterdir():
            if not path.name.startswith(RUN_MARKER_PREFIX):
                continue
            stored_id = path.name.removeprefix(RUN_MARKER_PREFIX)
            try:
                snapshot_id = UUID(stored_id)
            except ValueError as error:
                raise InconsistentStateError(f"Invalid backup run marker: {path.name}") from error
            if stored_id != str(snapshot_id) or path.is_symlink() or not path.is_file():
                raise InconsistentStateError(f"Invalid backup run marker: {path.name}")
            owner = registry.snapshots.get(snapshot_id) or registry.pending_deletions.get(snapshot_id)
            if owner is None:
                unpublished.append(repository.snapshot_file(set_id, snapshot_id))
            elif owner != set_id:
                raise InconsistentStateError(f"Backup run marker belongs to a snapshot in another set: {snapshot_id}")
            markers[snapshot_id] = path

        if not markers:
            return 0

        recovery = MetadataRecovery.open(repository.path, repository.client_id, lock)
        recovery.confirm_register(repository.path / SNAPSHOT_REGISTRY_NAME)

        directories = [repository.index_directory, repository.packs_root / str(backup_set.key_id)]
        set_metadata_directory = repository.backup_set_file(set_id).parent
        if os.path.lexists(set_metadata_directory):
            directories.append(set_metadata_directory)
        for parent in directories:
            self._backup_directory(parent, lock)
        directories.extend((directory, repository.path))

        prefixes = tuple(backup_temporary_prefix(snapshot_id) for snapshot_id in markers)
        for parent in directories:
            for path in parent.iterdir():
                if path.name.startswith(prefixes):
                    path.unlink()
        for path in unpublished:
            path.unlink(missing_ok=True)
            path.with_suffix(".catalog").unlink(missing_ok=True)
            recovery.remove_snapshot(path)

        # Sync even directories where an earlier attempt already unlinked the files.
        for parent in directories:
            sync_directory(parent)
        for marker in markers.values():
            marker.unlink()
        sync_directory(directory)
        Log.info("Backup cleanup completed client_id=%s backup_set_id=%s runs_removed=%d", repository.client_id, set_id, len(markers))
        return len(markers)

    def _backup_directory(self, path: Path, lock: RepositoryLock) -> Path:
        if lock.require_held_for(path) != path:
            raise InconsistentStateError(f"Unexpected backup directory: {path.name}")
        return path

    def create_snapshot(
        self,
        repository: Repository,
        backup_set_id: UUID,
        records: BackupRecords,
        *,
        lock: RepositoryLock,
        snapshot_id: UUID | None = None,
        protection_duration: timedelta = DEFAULT_PROTECTION_DURATION,
        target_size: int = DEFAULT_TARGET_SIZE,
        comment: str | None = None,
    ) -> Snapshot:
        """Write a snapshot using the repository and lock from locked_repository()."""
        if protection_duration < timedelta():
            raise ValueError("Snapshot protection duration must be nonnegative")
        if target_size <= 0:
            raise ValueError("Pack target size must be positive")
        self.validate_comment(comment)

        backup_set = repository.get_active_backup_set(backup_set_id)
        if snapshot_id is None:
            snapshot_id = uuid4()

        path = repository.snapshot_file(backup_set_id, snapshot_id)
        directory = lock.require_held_for(path.parent)
        if not directory.is_dir():
            raise NotADirectoryError(directory)
        path = directory / path.name
        registry = self._read_registry(repository, lock)
        if snapshot_id in registry.snapshots or snapshot_id in registry.pending_deletions or os.path.lexists(path) or os.path.lexists(path.with_suffix(".catalog")):
            raise FileExistsError(f"Snapshot already exists: {path}")

        index_path = repository.index_directory / str(backup_set.key_id)
        pack_directory = lock.require_held_for(repository.packs_root / str(backup_set.key_id))
        temporary_prefix = backup_temporary_prefix(snapshot_id)
        marker = self._compaction_marker(repository, lock)
        already_pending = marker.is_file()
        with LocationIndex.load_from(index_path, lock) as index:
            root_id, catalogue = self._store_snapshot_objects(records, index, lock, pack_directory, target_size, temporary_prefix=temporary_prefix, compaction_marker=marker)
            index_saved = index.save_to(index_path, lock, temporary_prefix=temporary_prefix)
        if not index_saved:
            # An interrupted save can leave a visible checkpoint with an unsynced name.
            sync_directory(index_path.parent)

        committed_at = trusted_time.server_clock.now()
        _, latest = trusted_time.server_clock.bounds()
        snapshot = Snapshot(
            snapshot_id=snapshot_id,
            backup_set_id=backup_set_id,
            root_id=root_id,
            committed_at=committed_at,
            protected_until=max(committed_at, latest) + protection_duration,
            _catalogue=catalogue,
            comment=comment,
        )
        recovery = MetadataRecovery.open(repository.path, repository.client_id, lock)
        self._save_snapshot(snapshot, repository, path, lock, temporary_prefix=temporary_prefix)
        recovery.save_snapshot(path)
        registry.snapshots[snapshot_id] = backup_set_id
        self._write_registry(repository, lock, registry, temporary_prefix=temporary_prefix)
        if index_saved and not already_pending:
            marker.unlink()
            sync_directory(repository.path)
        Log.info("Backup committed client_id=%s backup_set_id=%s snapshot_id=%s", repository.client_id, backup_set_id, snapshot_id)
        return snapshot

    def get_snapshot(self, repository: Repository, backup_set_id: UUID, snapshot_id: UUID) -> Snapshot:
        """Load a committed snapshot in this service's client and backup set."""
        repository.get_backup_set(backup_set_id)
        with reserve_operation(), RepositoryLock(repository.path) as lock:
            self._require_published_snapshot(repository, backup_set_id, snapshot_id, lock)
            return self._load_snapshot(repository, backup_set_id, snapshot_id, lock)

    def open_snapshot(self, repository: Repository, backup_set: BackupSet, snapshot_id: UUID, lock: RepositoryLock, *, catalogue_cache: MountCatalogueCache | None = None) -> SnapshotReader:
        """Validate a published snapshot and load its catalogue under the caller's lock."""
        backup_set_id = backup_set.backup_set_id
        self._require_published_snapshot(repository, backup_set_id, snapshot_id, lock)
        metadata = self._read_snapshot_metadata(repository, backup_set_id, snapshot_id, lock)
        key_id = str(backup_set.key_id)
        index_path = repository.index_directory / key_id
        index = LocationIndex.load_from(index_path, lock, readonly=True, bucket_cache=catalogue_cache.index_buckets if catalogue_cache is not None else None)
        path = repository.snapshot_file(backup_set_id, snapshot_id)
        try:
            try:
                if catalogue_cache is None:
                    catalogue_bits = self._check_catalogue(path, lock, metadata, index)
                else:
                    catalogue_bits = self._mount_catalogue_bitmap(path, lock, metadata, index, backup_set.key_id, catalogue_cache)
            except MemoryBusyError:
                raise
            except (OSError, ValueError) as error:
                raise InconsistentStateError(self._check_file_error(repository, path.with_suffix(".catalog"), error)) from error
        except BaseException:
            index.close()
            raise
        return SnapshotReader(metadata.root_id, index, catalogue_bits, repository.packs_root / key_id, lock, lock.require_held_for(path.with_suffix(".catalog")), repository)

    def _require_published_snapshot(self, repository: Repository, backup_set_id: UUID, snapshot_id: UUID, lock: RepositoryLock) -> None:
        if self._read_registry(repository, lock).snapshots.get(snapshot_id) != backup_set_id:
            raise SnapshotNotPublishedError(f"Snapshot is not published in this set: {snapshot_id}")

    def published_snapshot_ids(self, repository: Repository, lock: RepositoryLock) -> dict[UUID, UUID]:
        """Return the published snapshot-to-set mapping from the verified register."""
        return self._read_registry(repository, lock).snapshots

    def exclusive_snapshot_bytes(self, repository: Repository, lock: RepositoryLock, backup_set_id: UUID, snapshot_id: UUID) -> int:
        """Sum pack records referenced only by this published snapshot."""
        registry = self._read_registry(repository, lock)
        if registry.snapshots.get(snapshot_id) != backup_set_id:
            raise SnapshotNotPublishedError(f"Snapshot is not published in this set: {snapshot_id}")
        key_id = repository.get_backup_set(backup_set_id).key_id
        other_snapshots = [entry for entry in self._snapshots_by_key(repository, registry)[key_id] if entry[1] != snapshot_id]
        metadata = self._read_snapshot_metadata(repository, backup_set_id, snapshot_id, lock)
        path = repository.snapshot_file(backup_set_id, snapshot_id)
        with self._compaction_index(repository, lock, key_id, other_snapshots) as (index, live, _):
            selected = self._check_catalogue(path, lock, metadata, index)
            total = 0
            for byte, (snapshot_bits, live_bits) in enumerate(zip(selected, live, strict=True)):
                exclusive = snapshot_bits & ~live_bits
                if exclusive:
                    total += sum(index.record_length(byte * 8 + bit) for bit in range(8) if exclusive & (1 << bit))
            return total

    def list_snapshots(self, repository: Repository, lock: RepositoryLock) -> frozenset[Snapshot]:
        """Load published snapshot metadata under the given lock."""
        registry = self._read_registry(repository, lock)
        return frozenset(self._load_snapshot(repository, set_id, snapshot_id, lock, with_catalogue=False) for snapshot_id, set_id in registry.snapshots.items())

    def repository_usage(self, repository: Repository, lock: RepositoryLock, *, backup_set: BackupSet | None) -> tuple[int, int]:
        """Count published snapshots and bytes in finalized packs in the selected scope."""
        registry = self._read_registry(repository, lock)
        if backup_set is None:
            snapshot_count = len(registry.snapshots)
            key_ids = {entry.key_id for entry in repository.backup_sets.values()}
        else:
            snapshot_count = sum(set_id == backup_set.backup_set_id for set_id in registry.snapshots.values())
            key_ids = {backup_set.key_id}

        pack_bytes = 0
        for key_id in key_ids:
            directory = self._backup_directory(repository.packs_root / str(key_id), lock)
            pack_bytes += self.finalized_pack_bytes(directory)
        return snapshot_count, pack_bytes

    def finalized_pack_bytes(self, directory: Path) -> int:
        """Sum the sizes of finalized pack files in a checked directory."""
        return sum(path.stat(follow_symlinks=False).st_size for path in self._finalized_packs(directory).values())

    def list_snapshot_entries(
        self, repository: Repository, lock: RepositoryLock, *, backup_set_id: UUID | None, protection_duration: timedelta, newest: str | None = None, allow_unavailable_metadata: bool = False
    ) -> tuple[BackupSetListing, ...]:
        """Load the published metadata needed for the listing."""
        window = parse_newest(newest) if newest is not None else None
        sets = tuple(repository.backup_sets.values()) if backup_set_id is None else (repository.get_backup_set(backup_set_id),)
        rows_by_set: dict[UUID, list[SnapshotListEntry]] = {backup_set.backup_set_id: [] for backup_set in sets}
        unavailable_by_set: dict[UUID, list[UUID]] = {}
        registry = self._read_registry(repository, lock)
        earliest, _ = trusted_time.server_clock.bounds()
        for snapshot_id, set_id in registry.snapshots.items():
            if (rows := rows_by_set.get(set_id)) is None:
                continue
            try:
                metadata = self._read_snapshot_metadata(repository, set_id, snapshot_id, lock)
                protected = self._is_protected(metadata, earliest, protection_duration)
            except MemoryBusyError:
                raise
            except (OSError, ValueError, OverflowError, RecursionError, InconsistentStateError) as error:
                if not allow_unavailable_metadata:
                    raise
                Log.warning("Snapshot metadata unavailable client_id=%s backup_set_id=%s snapshot_id=%s reason=%s", repository.client_id, set_id, snapshot_id, type(error).__name__)
                unavailable_by_set.setdefault(set_id, []).append(snapshot_id)
                continue
            rows.append(SnapshotListEntry(snapshot_id, metadata.comment, metadata.committed_at, protected))

        groups: list[BackupSetListing] = []
        for backup_set in sets:
            set_id = backup_set.backup_set_id
            rows = rows_by_set[set_id]
            rows.sort(key=lambda entry: (entry.committed_at, entry.snapshot_id), reverse=True)
            if window is not None and rows:
                cutoff = self._newest_cutoff(rows[0].committed_at, *window)
                rows = [entry for entry in rows if entry.committed_at >= cutoff]
            groups.append(BackupSetListing(set_id, backup_set.name or str(set_id), tuple(rows), tuple(sorted(unavailable_by_set.get(set_id, ())))))
        return tuple(groups)

    @staticmethod
    def _newest_cutoff(timestamp: datetime, unit: str, count: int) -> datetime:
        """Subtract the validated window from a UTC commit timestamp."""
        hours_per_unit = {"h": 1, "d": 24, "w": 7 * 24}.get(unit)
        if hours_per_unit is not None:
            try:
                return timestamp - timedelta(hours=count * hours_per_unit)
            except OverflowError:
                return datetime.min.replace(tzinfo=UTC)

        months = count * {"M": 1, "q": 3, "y": 12}[unit]
        return shift_months(timestamp, -months)

    def check(self, repository: Repository, lock: RepositoryLock, *, last_snapshots: int | None = None) -> dict[UUID, UUID]:
        """Verify the repository read-only and select checked snapshots for the client."""
        registry = self._check_registry(repository, lock)
        findings: list[str] = []
        snapshots_by_set: dict[UUID, list[tuple[datetime, UUID]]] | None = None
        if last_snapshots is not None:
            reserve_workspace("check snapshot selection", len(registry.snapshots) * 256)
            snapshots_by_set = {}
        for key_id, snapshots in self._snapshots_by_key(repository, registry).items():
            self._check_key_domain(repository, lock, key_id, snapshots, findings, snapshots_by_set=snapshots_by_set)
        if findings:
            raise InconsistentStateError("\n".join(findings))
        Log.info("Repository check completed client_id=%s snapshots_checked=%d", repository.client_id, len(registry.snapshots))
        if snapshots_by_set is None:
            return registry.snapshots

        selected: dict[UUID, UUID] = {}
        for set_id, entries in snapshots_by_set.items():
            entries.sort(reverse=True)
            selected.update((snapshot_id, set_id) for _, snapshot_id in entries[:last_snapshots])
        return selected

    def repair_snapshot_metadata(self, repository: Repository, lock: RepositoryLock) -> int:
        """Restore verified snapshot metadata from the current recovery generation."""
        recovery = MetadataRecovery.open(repository.path, repository.client_id, lock)
        path = repository.path / SNAPSHOT_REGISTRY_NAME
        if lock.require_held_for(path) != path:
            raise InconsistentStateError("Unexpected snapshot register path")
        try:
            primary = read_json(path, lock, workspace="snapshot register")
            self._decode_registry(repository, lock, primary)
        except MemoryBusyError:
            raise
        except OSError, ValueError, InconsistentStateError:
            primary = None
        data = recovery.register_for_repair(primary)
        registry = self._decode_registry(repository, lock, data)
        findings: list[str] = []
        for key_id, snapshots in self._snapshots_by_key(repository, registry).items():
            self._check_key_domain(repository, lock, key_id, snapshots, findings, recovery=recovery)
        if findings:
            raise InconsistentStateError("\n".join(findings))

        replaced = 0
        for snapshot_id, set_id in registry.snapshots.items():
            metadata = repository.snapshot_file(set_id, snapshot_id)
            for original in (metadata, metadata.with_suffix(".catalog")):
                if not recovery.matches_copy(original):
                    recovery.restore_file(original)
                    replaced += 1
        if primary != data:
            write_json(path, lock, data)
            replaced += 1
        recovery.confirm_register(path)
        Log.info("Snapshot metadata repair completed client_id=%s files_replaced=%d", repository.client_id, replaced)
        return replaced

    def rebuild_index(self, repository: Repository, backup_set: BackupSet, lock: RepositoryLock) -> None:
        """Replace one key domain's checkpoint after validating its published snapshots."""
        if repository.get_backup_set(backup_set.backup_set_id) != backup_set:
            raise ValueError(f"Backup set does not match the repository: {backup_set.backup_set_id}")
        key_id = backup_set.key_id
        pack_directory = self._backup_directory(repository.packs_root / str(key_id), lock)
        index_path = repository.index_directory / str(key_id)
        if lock.require_held_for(index_path) != index_path:
            raise InconsistentStateError(f"Unexpected location index path: {index_path.name}")

        Log.info("Location index rebuild started client_id=%s backup_set_id=%s key_id=%s", repository.client_id, backup_set.backup_set_id, key_id)
        registry = self._check_registry(repository, lock)
        packs = self._finalized_packs(pack_directory)

        try:
            index = LocationIndex.rebuild_from_packs(packs, lock)
        except MemoryBusyError:
            raise
        except (OSError, ValueError) as error:
            raise InconsistentStateError(self._check_file_error(repository, pack_directory, error)) from error
        with index:
            snapshots = [(set_id, snapshot_id) for snapshot_id, set_id in registry.snapshots.items() if repository.get_backup_set(set_id).key_id == key_id]
            findings: list[str] = []
            roots = self._check_snapshot_catalogues(repository, lock, snapshots, index, findings)
            if findings:
                raise InconsistentStateError("\n".join(findings))

            for root_id in roots:
                location = index.get(root_id)
                if location is None:
                    raise InconsistentStateError(f"Snapshot root is missing from the rebuilt index: {root_id.hex()}")
                root = Pack.read_object_header(lock.require_held_for(packs[location.pack_id]), location.offset, location.length)
                if root.object_type != TYPE_SNAPSHOT or root.object_id != root_id:
                    raise InconsistentStateError(f"Invalid pack record for snapshot root: {root_id.hex()}")

            # A finalized pack name can be visible after an interrupted directory sync.
            sync_directory(pack_directory)
            index.save_to(index_path, lock)
            Log.info("Location index rebuild completed client_id=%s key_id=%s packs_scanned=%d objects_indexed=%d snapshots_checked=%d", repository.client_id, key_id, len(packs), len(index), len(snapshots))

    def analyze_compaction(self, repository: Repository, lock: RepositoryLock) -> tuple[PackUsage, ...]:
        """Measure reclaimable space from the published catalogues and pack headers."""
        registry = self._check_registry(repository, lock)
        usage: list[PackUsage] = []
        for key_id, snapshots in self._snapshots_by_key(repository, registry).items():
            domain_usage = self._analyze_key_domain(repository, lock, key_id, snapshots)
            reserve_workspace("compaction analysis results", (len(usage) + len(domain_usage)) * 256)
            usage.extend(domain_usage)
        return tuple(usage)

    def compaction_pending(self, repository: Repository, lock: RepositoryLock) -> bool:
        """Return whether a durable deletion or unfinished write requires analysis."""
        return self._compaction_marker(repository, lock).is_file()

    def _compaction_marker(self, repository: Repository, lock: RepositoryLock) -> Path:
        marker = repository.path / COMPACTION_MARKER
        if lock.require_held_for(marker) != marker or (os.path.lexists(marker) and not marker.is_file()):
            raise InconsistentStateError("Unexpected compaction marker path")
        return marker

    def _mark_compaction_pending(self, marker: Path) -> None:
        with marker.open("ab") as output:
            os.fsync(output.fileno())
        sync_directory(marker.parent)

    def compact(self, repository: Repository, lock: RepositoryLock, *, threshold_percent: int, target_size: int = DEFAULT_TARGET_SIZE) -> int:
        """Reclaim dead pack space and return the net reduction in pack bytes."""
        if not 0 <= threshold_percent <= 100:
            raise ValueError("Compaction threshold must be between 0 and 100 percent")
        if target_size <= 0:
            raise ValueError("Pack target size must be positive")
        marker = self._compaction_marker(repository, lock)
        registry = self._check_registry(repository, lock)
        domains = self._snapshots_by_key(repository, registry)
        selected: dict[UUID, set[int]] = {}
        selected_count = 0
        removed_bytes = 0
        # Verify source packs with live records before changing any key domain.
        for key_id, snapshots in domains.items():
            usage = self._analyze_key_domain(repository, lock, key_id, snapshots)
            reserve_workspace("selected packs", (selected_count + len(usage)) * 256)
            packs = {pack.pack_id for pack in usage if pack.reclaimable_bytes > 0 and 100 * pack.reclaimable_bytes >= threshold_percent * pack.total_bytes}
            selected[key_id] = packs
            selected_count += len(packs)
            removed_bytes += sum(pack.total_bytes for pack in usage if pack.pack_id in packs)
            directory = repository.packs_root / str(key_id)
            for pack in usage:
                if pack.pack_id not in packs or not pack.live_bytes:
                    continue
                path = directory / f"{pack.pack_id}.pack"
                try:
                    Pack.verify_checksum(lock.require_held_for(path))
                except (OSError, ValueError) as error:
                    raise InconsistentStateError(self._check_file_error(repository, path, error)) from error

        trusted_time.server_clock.now()
        MetadataRecovery.open(repository.path, repository.client_id, lock).confirm_register(repository.path / SNAPSHOT_REGISTRY_NAME)
        # Confirm the manifest and the retry marker before modifying pack storage.
        self._mark_compaction_pending(marker)
        for set_id in dict.fromkeys(registry.pending_deletions.values()):
            self._delete_snapshots(repository, set_id, lock, registry, ())
        self._discard_compaction_temporary_files(self._backup_directory(repository.index_directory, lock))
        sync_directory(repository.index_directory)
        written_bytes = 0
        for key_id, snapshots in domains.items():
            directory = self._backup_directory(repository.packs_root / str(key_id), lock)
            self._discard_compaction_temporary_files(directory)
            if selected[key_id]:
                written_bytes += self._compact_key_domain(repository, lock, key_id, snapshots, directory, selected[key_id], target_size)
            # Confirm unlinks that may already be visible after an interrupted attempt.
            sync_directory(directory)
        marker.unlink()
        sync_directory(repository.path)
        Log.info("Compaction completed client_id=%s packs_reclaimed=%d threshold_percent=%d", repository.client_id, selected_count, threshold_percent)
        reclaimed = removed_bytes - written_bytes
        if (metrics := current_metrics.get()) is not None:
            metrics.compaction_reclaimed.labels(str(repository.client_id)).set(reclaimed)
        return reclaimed

    def _discard_compaction_temporary_files(self, directory: Path) -> None:
        for path in directory.iterdir():
            if not path.name.startswith(_COMPACTION_TEMPORARY_PREFIX):
                continue
            if path.is_symlink() or not path.is_file():
                raise InconsistentStateError(f"Unexpected compaction temporary file: {path.name}")
            path.unlink()

    def _compact_key_domain(self, repository: Repository, lock: RepositoryLock, key_id: UUID, snapshots: list[tuple[UUID, UUID]], directory: Path, selected: set[int], target_size: int) -> int:
        with self._compaction_index(repository, lock, key_id, snapshots) as (index, live, _):

            def live_records() -> Generator[tuple[Object, BinaryIO]]:
                for pack_id in sorted(selected):
                    path = lock.require_held_for(directory / f"{pack_id}.pack")
                    with closing(Pack.iter_objects(path)) as records:
                        for offset, obj, body in records:
                            number = index.record_number(obj.object_id)
                            if number is None or not (live[number // 8] & (1 << (number % 8))):
                                continue
                            if index.get(obj.object_id) == ObjectLocation(pack_id, offset, OBJECT_HEADER_SIZE + obj.length):
                                yield obj, body

            with closing(live_records()) as records:
                written_bytes = self._write_packs(records, index, lock, directory, target_size, temporary_prefix=_COMPACTION_TEMPORARY_PREFIX, relocate=True)
            index.discard_packs(selected)
            findings: list[str] = []
            self._check_snapshot_catalogues(repository, lock, snapshots, index, findings)
            if findings:
                raise InconsistentStateError("\n".join(findings))

            trusted_time.server_clock.now()
            index_path = repository.index_directory / str(key_id)
            if not index.save_to(index_path, lock, temporary_prefix=_COMPACTION_TEMPORARY_PREFIX):
                # A previous attempt may have replaced this checkpoint before syncing its name.
                sync_directory(index_path.parent)
            for pack_id in sorted(selected):
                (directory / f"{pack_id}.pack").unlink()
            return written_bytes

    @contextmanager
    def _compaction_index(self, repository: Repository, lock: RepositoryLock, key_id: UUID, snapshots: list[tuple[UUID, UUID]]) -> Generator[tuple[LocationIndex, bytearray, set[ObjectId]]]:
        index_path = repository.index_directory / str(key_id)
        if lock.require_held_for(index_path) != index_path:
            raise InconsistentStateError(f"Unexpected location index path: {index_path.name}")
        try:
            index = LocationIndex.load_from(index_path, lock)
        except MemoryBusyError:
            raise
        except (OSError, ValueError) as error:
            raise InconsistentStateError(self._check_file_error(repository, index_path, error)) from error

        with index:
            size = (len(index) + 7) // 8
            reserve_workspace("catalogue bitmaps", size * 2 + 256)
            live = bytearray(size)
            findings: list[str] = []
            roots = self._check_snapshot_catalogues(repository, lock, snapshots, index, findings, live=live)
            if findings:
                raise InconsistentStateError("\n".join(findings))
            yield index, live, roots

    def _analyze_key_domain(self, repository: Repository, lock: RepositoryLock, key_id: UUID, snapshots: list[tuple[UUID, UUID]]) -> list[PackUsage]:
        with self._compaction_index(repository, lock, key_id, snapshots) as (index, live, roots):
            directory = self._backup_directory(repository.packs_root / str(key_id), lock)
            packs = self._finalized_packs(directory)
            indexed = index.pack_entry_counts()
            usage: list[PackUsage] = []
            overhead = PACK_HEADER_SIZE + PACK_CHECKSUM_SIZE
            for pack_id, path in sorted(packs.items()):
                unmatched = indexed.pop(pack_id, 0)
                total_bytes = overhead
                live_bytes = 0
                try:
                    for offset, obj in Pack.iter_object_headers(lock.require_held_for(path)):
                        length = OBJECT_HEADER_SIZE + obj.length
                        total_bytes += length
                        number = index.record_number(obj.object_id)
                        if number is None or index.get(obj.object_id) != ObjectLocation(pack_id, offset, length):
                            continue
                        unmatched -= 1
                        if obj.object_type != TYPE_SNAPSHOT and obj.object_id in roots:
                            raise ValueError(f"Snapshot root {obj.object_id.hex()} has unexpected object type {obj.object_type}")
                        byte, bit = divmod(number, 8)
                        if live[byte] & (1 << bit):
                            live_bytes += length
                except (OSError, ValueError) as error:
                    raise InconsistentStateError(self._check_file_error(repository, path, error)) from error
                if unmatched:
                    raise InconsistentStateError(f"{path.relative_to(repository.path)}: indexed locations missing from pack headers: {unmatched}")
                if live_bytes:
                    live_bytes += overhead
                usage.append(PackUsage(key_id, pack_id, total_bytes, live_bytes))

            if indexed:
                raise InconsistentStateError(f"Indexed pack is missing: {directory.relative_to(repository.path) / f'{min(indexed)}.pack'}")
            return usage

    def _snapshots_by_key(self, repository: Repository, registry: _SnapshotRegistry) -> dict[UUID, list[tuple[UUID, UUID]]]:
        domains: dict[UUID, list[tuple[UUID, UUID]]] = {backup_set.key_id: [] for backup_set in repository.backup_sets.values()}
        for snapshot_id, set_id in registry.snapshots.items():
            domains[repository.get_backup_set(set_id).key_id].append((set_id, snapshot_id))
        return domains

    def _finalized_packs(self, directory: Path) -> dict[int, Path]:
        packs: dict[int, Path] = {}
        with os.scandir(directory) as entries:
            for entry in entries:
                stem = entry.name.removesuffix(".pack")
                if stem == entry.name or not stem.isascii() or not stem.isdecimal():
                    continue
                pack_id = int(stem)
                if stem != str(pack_id):
                    continue
                if pack_id >= 2**64 or not entry.is_file(follow_symlinks=False):
                    raise InconsistentStateError(f"Unexpected pack file: {entry.name}")
                if len(packs) % 256 == 0:
                    reserve_workspace("finalized packs", (len(packs) + 256) * 1024)
                packs[pack_id] = directory / entry.name
        return packs

    def _check_registry(self, repository: Repository, lock: RepositoryLock) -> _SnapshotRegistry:
        try:
            return self._read_registry(repository, lock)
        except MemoryBusyError:
            raise
        except (OSError, ValueError, InconsistentStateError) as error:
            raise InconsistentStateError(self._check_file_error(repository, repository.path / SNAPSHOT_REGISTRY_NAME, error)) from error

    def _check_key_domain(
        self,
        repository: Repository,
        lock: RepositoryLock,
        key_id: UUID,
        snapshots: list[tuple[UUID, UUID]],
        findings: list[str],
        *,
        recovery: MetadataRecovery | None = None,
        snapshots_by_set: dict[UUID, list[tuple[datetime, UUID]]] | None = None,
    ) -> None:
        index_path = repository.index_directory / str(key_id)
        try:
            index: LocationIndex | None = LocationIndex.load_from(index_path, lock)
        except MemoryBusyError:
            raise
        except (OSError, ValueError) as error:
            findings.append(self._check_file_error(repository, index_path, error))
            index = None

        if index is None:
            self._check_snapshot_catalogues(repository, lock, snapshots, None, findings, recovery=recovery)
            return
        with index:
            roots = self._check_snapshot_catalogues(repository, lock, snapshots, index, findings, recovery=recovery, snapshots_by_set=snapshots_by_set)
            for pack_id, unmatched in index.pack_entry_counts().items():
                path = repository.packs_root / str(key_id) / f"{pack_id}.pack"
                try:
                    locked_path = lock.require_held_for(path)
                    for offset, obj in Pack.iter_object_headers(locked_path):
                        if index.get(obj.object_id) != ObjectLocation(pack_id, offset, OBJECT_HEADER_SIZE + obj.length):
                            continue
                        unmatched -= 1
                        if obj.object_type != TYPE_SNAPSHOT and obj.object_id in roots:
                            findings.append(f"{path.relative_to(repository.path)}: snapshot root {obj.object_id.hex()} has unexpected object type {obj.object_type}")
                    if unmatched:
                        findings.append(f"{path.relative_to(repository.path)}: indexed locations missing from pack headers: {unmatched}")
                    Pack.verify_checksum(locked_path)
                except (OSError, ValueError) as error:
                    findings.append(self._check_file_error(repository, path, error))

    def _check_snapshot_catalogues(
        self,
        repository: Repository,
        lock: RepositoryLock,
        snapshots: list[tuple[UUID, UUID]],
        index: LocationIndex | None,
        findings: list[str],
        *,
        live: bytearray | None = None,
        recovery: MetadataRecovery | None = None,
        snapshots_by_set: dict[UUID, list[tuple[datetime, UUID]]] | None = None,
    ) -> set[ObjectId]:
        roots: set[ObjectId] = set()
        for set_id, snapshot_id in snapshots:
            path = repository.snapshot_file(set_id, snapshot_id)
            try:
                metadata = self._read_snapshot_metadata(repository, set_id, snapshot_id, lock, recovery=recovery)
            except MemoryBusyError:
                raise
            except (OSError, ValueError, OverflowError) as error:
                findings.append(self._check_file_error(repository, path, error))
                continue
            roots.add(metadata.root_id)
            if snapshots_by_set is not None:
                snapshots_by_set.setdefault(set_id, []).append((metadata.committed_at, snapshot_id))
            try:
                self._check_catalogue(path, lock, metadata, index, live=live, recovery=recovery)
            except MemoryBusyError:
                raise
            except (OSError, ValueError) as error:
                findings.append(self._check_file_error(repository, path.with_suffix(".catalog"), error))
        return roots

    def _check_file_error(self, repository: Repository, path: Path, error: Exception) -> str:
        detail = error.strerror if isinstance(error, OSError) and error.strerror else str(error)
        return f"{path.relative_to(repository.path)}: {detail}"

    def _mount_catalogue_bitmap(self, path: Path, lock: RepositoryLock, metadata: _SnapshotMetadata, index: LocationIndex, key_id: UUID, cache: MountCatalogueCache) -> bytearray:
        """Reuse membership only after verifying the current index and catalogue."""
        index_checksum = index.checkpoint_checksum
        if index_checksum is None:
            return self._check_catalogue(path, lock, metadata, index)

        # Bitmap positions refer to the order of records in this exact checkpoint.
        cache_key = (path, key_id, metadata.root_id, metadata.catalogue_checksum, index_checksum)
        if cache.entry is not None and cache.entry[0] == cache_key:
            with lock.require_held_for(path.with_suffix(".catalog")).open("rb") as source:
                if file_digest(source, "sha256").digest() != metadata.catalogue_checksum:
                    raise ValueError("Invalid snapshot object catalogue: checksum mismatch")
            return cache.entry[1]

        cache.clear()
        bitmap = self._check_catalogue(path, lock, metadata, index)
        cache.remember(cache_key, bitmap)
        return bitmap

    def _check_catalogue(self, path: Path, lock: RepositoryLock, metadata: _SnapshotMetadata, index: LocationIndex | None, *, live: bytearray | None = None, recovery: MetadataRecovery | None = None) -> bytearray:
        size = (len(index) + 7) // 8 if index is not None else 0
        reserve_workspace("catalogue bitmaps", size * 2 + 256)
        seen = bytearray(size)
        missing = duplicates = 0
        for block in self._iter_catalogue_blocks(path, lock, metadata, recovery=recovery):
            if index is not None:
                absent, repeated = mark_catalogue(index, block, seen, live)
                missing += absent
                duplicates += repeated
        if missing or duplicates:
            raise ValueError(f"Invalid snapshot object catalogue (missing index references: {missing}, duplicate entries: {duplicates})")
        return seen

    def prune(self, repository: Repository, backup_set: BackupSet, lock: RepositoryLock, *, prune_rule: str, protection_duration: timedelta, dry_run: bool = False) -> tuple[UUID, ...]:
        """Select snapshots using the calendar policy and remove them unless previewing."""
        backup_set_id = backup_set.backup_set_id
        if repository.get_active_backup_set(backup_set_id) != backup_set:
            raise ValueError(f"Backup set does not match the repository: {backup_set_id}")

        counts = parse_prune_rule(prune_rule)
        registry = self._read_registry(repository, lock)
        snapshots = self._read_set_snapshot_metadata(repository, backup_set_id, lock, registry)
        keep = retained_snapshots({snapshot_id: metadata.committed_at for snapshot_id, metadata in snapshots.items()}, counts)
        earliest, _ = trusted_time.server_clock.bounds()
        expired = tuple(snapshot_id for snapshot_id, metadata in snapshots.items() if snapshot_id not in keep and not self._is_protected(metadata, earliest, protection_duration))
        if expired:
            self._check_retained_catalogues(repository, backup_set_id, lock, snapshots, expired)
        if dry_run:
            return expired
        return self._delete_snapshots(repository, backup_set_id, lock, registry, expired)

    def remove_snapshot(self, repository: Repository, snapshot_id: UUID, lock: RepositoryLock, *, protection_duration: timedelta) -> None:
        """Unpublish a snapshot after minimum protection or finish a pending removal."""
        registry = self._read_registry(repository, lock)
        set_id = registry.snapshots.get(snapshot_id)
        published = set_id is not None
        if set_id is None:
            set_id = registry.pending_deletions.get(snapshot_id)
        if set_id is None:
            raise SnapshotNotPublishedError(f"Snapshot is not published in this repository: {snapshot_id}")

        earliest, _ = trusted_time.server_clock.bounds()
        expired = (snapshot_id,) if published else ()
        if published:
            snapshots = self._read_set_snapshot_metadata(repository, set_id, lock, registry)
            metadata = snapshots[snapshot_id]
            if self._is_protected(metadata, earliest, protection_duration):
                deadline = self.protection_deadline(metadata, protection_duration).astimezone(UTC)
                raise SnapshotProtectedError(f"Snapshot is protected through {deadline.isoformat()}")
            self._check_retained_catalogues(repository, set_id, lock, snapshots, expired)
        self._delete_snapshots(repository, set_id, lock, registry, expired)

    def _check_retained_catalogues(self, repository: Repository, set_id: UUID, lock: RepositoryLock, snapshots: dict[UUID, _SnapshotMetadata], expired: tuple[UUID, ...]) -> None:
        """Validate the catalogues that must survive a snapshot removal."""
        for snapshot_id in snapshots.keys() - expired:
            path = repository.snapshot_file(set_id, snapshot_id)
            catalogue_path = path.with_suffix(".catalog")
            if not lock.require_held_for(catalogue_path).is_file():
                raise InconsistentStateError(f"Retained snapshot catalogue is missing: {snapshot_id}")
            try:
                self._check_catalogue(path, lock, snapshots[snapshot_id], None)
            except (OSError, ValueError) as error:
                raise InconsistentStateError(self._check_file_error(repository, catalogue_path, error)) from error

    def remove_unprotected_snapshots(self, repository: Repository, backup_sets: Iterable[BackupSet], lock: RepositoryLock, *, protection_duration: timedelta) -> set[UUID]:
        """Remove expired snapshots and return retired sets with no remaining records."""
        registry = self._read_registry(repository, lock)
        earliest, _ = trusted_time.server_clock.bounds()
        expired_by_set: dict[UUID, tuple[UUID, ...]] = {}
        pending_sets = set(registry.pending_deletions.values())
        for backup_set in backup_sets:
            set_id = backup_set.backup_set_id
            if not backup_set.deleted or repository.backup_sets.get(set_id) != backup_set:
                raise ValueError(f"Backup set is not deleted in this repository: {set_id}")
            snapshots = self._read_set_snapshot_metadata(repository, set_id, lock, registry)
            expired = tuple(snapshot_id for snapshot_id, metadata in snapshots.items() if not self._is_protected(metadata, earliest, protection_duration))
            if expired or set_id in pending_sets:
                for snapshot_id, metadata in snapshots.items():
                    self._read_catalogue(repository.snapshot_file(set_id, snapshot_id), lock, metadata)
            expired_by_set[set_id] = expired

        for set_id, expired in expired_by_set.items():
            self._delete_snapshots(repository, set_id, lock, registry, expired)
        return set(expired_by_set) - set(registry.snapshots.values()) - set(registry.pending_deletions.values())

    def _read_set_snapshot_metadata(self, repository: Repository, backup_set_id: UUID, lock: RepositoryLock, registry: _SnapshotRegistry) -> dict[UUID, _SnapshotMetadata]:
        return {snapshot_id: self._read_snapshot_metadata(repository, set_id, snapshot_id, lock) for snapshot_id, set_id in registry.snapshots.items() if set_id == backup_set_id}

    def _delete_snapshots(
        self,
        repository: Repository,
        backup_set_id: UUID,
        lock: RepositoryLock,
        registry: _SnapshotRegistry,
        expired: tuple[UUID, ...],
    ) -> tuple[UUID, ...]:
        for snapshot_id in expired:
            registry.pending_deletions[snapshot_id] = registry.snapshots.pop(snapshot_id)

        pending = tuple(snapshot_id for snapshot_id, set_id in registry.pending_deletions.items() if set_id == backup_set_id)
        if not pending:
            return ()
        directory = self._backup_directory(repository.snapshots_root / str(backup_set_id), lock)
        self._mark_compaction_pending(self._compaction_marker(repository, lock))
        if expired:
            recovery = self._write_registry(repository, lock, registry)
        else:
            recovery = MetadataRecovery.open(repository.path, repository.client_id, lock)
            recovery.confirm_register(repository.path / SNAPSHOT_REGISTRY_NAME)

        for snapshot_id in pending:
            path = directory / repository.snapshot_file(backup_set_id, snapshot_id).name
            path.unlink(missing_ok=True)
            path.with_suffix(".catalog").unlink(missing_ok=True)
            recovery.remove_snapshot(path)
        sync_directory(directory)
        for snapshot_id in pending:
            del registry.pending_deletions[snapshot_id]
        self._write_registry(repository, lock, registry)
        Log.info("Snapshot removal completed client_id=%s backup_set_id=%s snapshots_removed=%d", repository.client_id, backup_set_id, len(pending))
        return pending

    def _read_registry(self, repository: Repository, lock: RepositoryLock) -> _SnapshotRegistry:
        path = repository.path / SNAPSHOT_REGISTRY_NAME
        if path.is_symlink():
            raise InconsistentStateError("Unexpected snapshot register path")
        try:
            registry = read_json(path, lock, workspace="snapshot register")
        except FileNotFoundError as error:
            raise InconsistentStateError("Snapshot register is missing") from error
        parsed = self._decode_registry(repository, lock, registry)
        MetadataRecovery.open(repository.path, repository.client_id, lock).verify_register(registry)
        return parsed

    def _decode_registry(self, repository: Repository, lock: RepositoryLock, registry: object) -> _SnapshotRegistry:
        if not is_json_object(registry):
            raise ValueError("Invalid snapshot register")
        version = registry.get("version")
        if type(version) is not int or version != SNAPSHOT_REGISTRY_VERSION:
            raise ValueError("Invalid snapshot register")
        snapshots = self.decode_registry_entries(repository, registry.get("snapshots"))
        pending_deletions = self.decode_registry_entries(repository, registry.get("pending_deletions", {}))
        if snapshots.keys() & pending_deletions.keys():
            raise ValueError("Snapshot register contains published entries pending deletion")
        if not snapshots:
            pending_sets = set(pending_deletions.values())
            for set_id, backup_set in repository.backup_sets.items():
                directory = self._backup_directory(repository.snapshots_root / str(set_id), lock)
                if backup_set.deleted and set_id not in pending_sets and not os.path.lexists(directory):
                    continue
                if any(entry.suffix == ".snapshot" for entry in directory.iterdir()):
                    raise InconsistentStateError("Repository contains unsupported development snapshot records")
        return _SnapshotRegistry(snapshots, pending_deletions)

    @staticmethod
    def decode_registry_entries(repository: Repository, entries: object) -> dict[UUID, UUID]:
        """Validate the IDs and set membership in a register mapping."""
        if not is_json_object(entries):
            raise ValueError("Invalid snapshot register")
        snapshots: dict[UUID, UUID] = {}
        for stored_id, stored_set in entries.items():
            if not isinstance(stored_id, str) or not isinstance(stored_set, str):
                raise ValueError("Invalid snapshot register entry")
            snapshot_id, set_id = UUID(stored_id), UUID(stored_set)
            if snapshot_id in snapshots or set_id not in repository.backup_sets:
                raise ValueError("Invalid snapshot register entry")
            snapshots[snapshot_id] = set_id
        return snapshots

    def _encode_registry(self, registry: _SnapshotRegistry) -> dict[str, object]:
        reserve_workspace("register publication", (len(registry.snapshots) + len(registry.pending_deletions) + 1) * 512)
        data: dict[str, object] = {"version": SNAPSHOT_REGISTRY_VERSION}
        for key, entries in (("snapshots", registry.snapshots), ("pending_deletions", registry.pending_deletions)):
            if entries or key == "snapshots":
                data[key] = {str(snapshot_id): str(set_id) for snapshot_id, set_id in entries.items()}
        return data

    def _write_registry(self, repository: Repository, lock: RepositoryLock, registry: _SnapshotRegistry, *, temporary_prefix: str | None = None) -> MetadataRecovery:
        data = self._encode_registry(registry)
        recovery = MetadataRecovery.open(repository.path, repository.client_id, lock)
        recovery.publish_register(repository.path / SNAPSHOT_REGISTRY_NAME, data, temporary_prefix=temporary_prefix)
        return recovery

    def _is_protected(self, metadata: _SnapshotMetadata, earliest: datetime, protection_duration: timedelta) -> bool:
        return earliest <= self.protection_deadline(metadata, protection_duration)

    @staticmethod
    def protection_deadline(metadata: _SnapshotMetadata, protection_duration: timedelta) -> datetime:
        """Return the effective deadline from the stored and current protection."""
        return max(metadata.protected_until, metadata.committed_at + protection_duration)

    def _save_snapshot(self, snapshot: Snapshot, repository: Repository, path: Path, lock: RepositoryLock, *, temporary_prefix: str) -> None:
        """Write the durable snapshot files before publishing their register entry."""
        if snapshot.version != SNAPSHOT_VERSION:
            raise ValueError("Unsupported snapshot format")
        if snapshot.committed_at.utcoffset() is None or snapshot.protected_until.utcoffset() is None:
            raise ValueError("Snapshot timestamps must include a time zone")
        if snapshot.protected_until < snapshot.committed_at:
            raise ValueError("Snapshot protection deadline precedes commit time")
        object_ids = snapshot.object_catalog.object_ids
        if snapshot.root_id not in object_ids:
            raise ValueError("Snapshot root is missing from the object catalogue")

        checksum = sha256()
        with NamedTemporaryFile(dir=path.parent, prefix=temporary_prefix, delete_on_close=False) as output:
            for object_id in object_ids:
                Object.validate_object_id(object_id)
                output.write(object_id)
                checksum.update(object_id)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            os.link(output.name, path.with_suffix(".catalog"))

        metadata: dict[str, object] = {
            "version": snapshot.version,
            "snapshot_id": str(snapshot.snapshot_id),
            "client_id": str(repository.client_id),
            "backup_set_id": str(snapshot.backup_set_id),
            "root_id": snapshot.root_id.hex(),
            "committed_at": snapshot.committed_at.astimezone(UTC).isoformat(),
            "protected_until": snapshot.protected_until.astimezone(UTC).isoformat(),
            "catalogue_sha256": checksum.hexdigest(),
        }
        if snapshot.comment is not None:
            metadata["comment"] = snapshot.comment
        write_json(path, lock, metadata, temporary_prefix=temporary_prefix)

    def _read_snapshot_metadata(self, repository: Repository, backup_set_id: UUID, snapshot_id: UUID, lock: RepositoryLock, *, recovery: MetadataRecovery | None = None) -> _SnapshotMetadata:
        path = repository.snapshot_file(backup_set_id, snapshot_id)
        from_copy = recovery is not None
        metadata = read_json(path, lock) if recovery is None else read_json_file(recovery.snapshot_file(path))
        record = self.decode_snapshot_metadata(repository, backup_set_id, snapshot_id, metadata)
        if recovery is None:
            recovery = MetadataRecovery.open(repository.path, repository.client_id, lock)
        recovery.verify_snapshot(path, copy=from_copy)
        return record

    def decode_snapshot_metadata(self, repository: Repository, backup_set_id: UUID, snapshot_id: UUID, metadata: object) -> _SnapshotMetadata:
        """Validate the format, identity and timestamps of a snapshot record."""
        if not is_json_object(metadata):
            raise ValueError("Invalid snapshot metadata")
        version = metadata.get("version")
        if type(version) is not int or version != SNAPSHOT_VERSION:
            raise ValueError("Unsupported snapshot format")
        if (metadata.get("snapshot_id"), metadata.get("client_id"), metadata.get("backup_set_id")) != (str(snapshot_id), str(repository.client_id), str(backup_set_id)):
            raise ValueError("Snapshot identity or scope does not match the requested record")

        stored_root, stored_checksum = metadata.get("root_id"), metadata.get("catalogue_sha256")
        committed, protected = metadata.get("committed_at"), metadata.get("protected_until")
        if not isinstance(stored_root, str) or not isinstance(stored_checksum, str) or not isinstance(committed, str) or not isinstance(protected, str):
            raise ValueError("Invalid snapshot metadata")
        comment = self.validate_comment(metadata.get("comment"))
        root_id = bytes.fromhex(stored_root)
        Object.validate_object_id(root_id)
        checksum = bytes.fromhex(stored_checksum)
        if len(checksum) != sha256().digest_size:
            raise ValueError("Invalid snapshot catalogue checksum")
        committed_at = datetime.fromisoformat(committed)
        protected_until = datetime.fromisoformat(protected)
        if committed_at.utcoffset() is None or protected_until.utcoffset() is None:
            raise ValueError("Snapshot timestamps must include a time zone")
        if protected_until < committed_at:
            raise ValueError("Snapshot protection deadline precedes commit time")
        return _SnapshotMetadata(root_id, committed_at.astimezone(UTC), protected_until.astimezone(UTC), checksum, comment)

    def _iter_catalogue_blocks(self, path: Path, lock: RepositoryLock, metadata: _SnapshotMetadata, *, recovery: MetadataRecovery | None = None) -> Iterator[bytes]:
        checksum = sha256()
        root_found = False
        path = path.with_suffix(".catalog")
        source_path = lock.require_held_for(path) if recovery is None else recovery.snapshot_file(path)
        block_size = 4096 * OBJECT_ID_SIZE
        reserve_workspace("io", 2 * block_size)
        with source_path.open("rb") as source:
            while block := source.read(block_size):
                if len(block) % OBJECT_ID_SIZE:
                    raise ValueError("Invalid snapshot object catalogue: truncated object ID")
                checksum.update(block)
                if not root_found:
                    # A matching byte string spanning two adjacent IDs is not a root.
                    offset = block.find(metadata.root_id)
                    while offset >= 0 and offset % OBJECT_ID_SIZE:
                        offset = block.find(metadata.root_id, offset + 1)
                    root_found = offset >= 0
                yield block
        if checksum.digest() != metadata.catalogue_checksum:
            raise ValueError("Invalid snapshot object catalogue: checksum mismatch")
        if not root_found:
            raise ValueError("Invalid snapshot object catalogue: snapshot root is missing")

    def _read_catalogue(self, path: Path, lock: RepositoryLock, metadata: _SnapshotMetadata) -> ObjectCatalogue:
        object_ids: set[ObjectId] = set()
        for block in self._iter_catalogue_blocks(path, lock, metadata):
            for offset in range(0, len(block), OBJECT_ID_SIZE):
                object_id = block[offset : offset + OBJECT_ID_SIZE]
                if object_id in object_ids:
                    raise ValueError("Invalid snapshot object catalogue: duplicate object ID")
                reserve_catalogue_entry(len(object_ids))
                object_ids.add(object_id)
        return ObjectCatalogue(frozenset(object_ids))

    def _load_snapshot(self, repository: Repository, backup_set_id: UUID, snapshot_id: UUID, lock: RepositoryLock, *, with_catalogue: bool = True) -> Snapshot:
        """Read a published snapshot, optionally including its catalogue."""
        metadata = self._read_snapshot_metadata(repository, backup_set_id, snapshot_id, lock)
        catalogue = self._read_catalogue(repository.snapshot_file(backup_set_id, snapshot_id), lock, metadata) if with_catalogue else None
        return Snapshot(
            snapshot_id=snapshot_id,
            backup_set_id=backup_set_id,
            root_id=metadata.root_id,
            committed_at=metadata.committed_at,
            protected_until=metadata.protected_until,
            _catalogue=catalogue,
            comment=metadata.comment,
        )

    def _store_snapshot_objects(
        self,
        records: BackupRecords,
        index: LocationIndex,
        lock: RepositoryLock,
        pack_directory: Path,
        target_size: int,
        *,
        temporary_prefix: str,
        compaction_marker: Path,
    ) -> tuple[ObjectId, ObjectCatalogue]:
        """Write the new records for one snapshot and collect its membership."""
        writer = SnapshotWriter(index, lock, pack_directory)
        with closing(writer.missing_records(records)) as missing:
            self._write_packs(missing, index, lock, pack_directory, target_size, temporary_prefix=temporary_prefix, compaction_marker=compaction_marker)
        return writer.finish()

    def _write_packs(
        self,
        records: Iterator[tuple[Object, BinaryIO]],
        index: LocationIndex,
        lock: RepositoryLock,
        pack_directory: Path,
        target_size: int,
        *,
        temporary_prefix: str,
        compaction_marker: Path | None = None,
        relocate: bool = False,
    ) -> int:
        destinations = self._pack_destinations(pack_directory, index)
        first = next(records, None)
        if first is None:
            return 0
        if compaction_marker is not None:
            self._mark_compaction_pending(compaction_marker)
        store_location = index.relocate if relocate else index.put
        written_bytes = 0
        while first is not None:
            pack_id, path = next(destinations)
            if pack_id >= 2**64:
                raise ValueError(f"Pack ID exceeds the supported range: {pack_id}")
            path = lock.require_held_for(path)

            def record_location(object_id: ObjectId, offset: int, length: int) -> None:
                store_location(object_id, ObjectLocation(pack_id, offset, length))

            pack = Pack.write_to(path, chain((first,), records), target_size, on_stored=record_location, temporary_prefix=temporary_prefix)
            written_bytes += PACK_HEADER_SIZE + pack.body_length + PACK_CHECKSUM_SIZE
            first = next(records, None)
        return written_bytes

    @staticmethod
    def _pack_destinations(directory: Path, index: LocationIndex) -> Iterator[tuple[int, Path]]:
        indexed_packs = index.pack_entry_counts()
        highest_id = 0
        with os.scandir(directory) as entries:
            for entry in entries:
                stem = entry.name.removesuffix(".pack")
                if stem != entry.name and stem.isascii() and stem.isdecimal():
                    pack_id = int(stem)
                    highest_id = max(highest_id, pack_id)
                    if pack_id in indexed_packs and stem == str(pack_id) and entry.is_file(follow_symlinks=False):
                        del indexed_packs[pack_id]
        if indexed_packs:
            raise InconsistentStateError(f"Indexed pack is missing: {min(indexed_packs)}.pack")

        return ((pack_id, directory / f"{pack_id}.pack") for pack_id in count(highest_id + 1))
