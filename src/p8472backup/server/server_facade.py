"""Server operations scoped to a verified backup client."""

from asyncio import Event
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from p8472backup.common.error import InconsistentStateError, MemoryBusyError, MemoryLimitError
from p8472backup.common.log import Log
from p8472backup.common.retention import parse_prune_rule
from p8472backup.common.terminal import format_byte_size
from p8472backup.protocol.header import PruneStatus
from p8472backup.protocol.protected_key import ProtectedKey
from p8472backup.server import trusted_time
from p8472backup.server.metrics import track_backup_run
from p8472backup.server.repository import BackupSet, Repository
from p8472backup.server.repository_service import RepositoryService
from p8472backup.server.snapshot import Snapshot
from p8472backup.server.snapshot_listing import SnapshotListing
from p8472backup.server.snapshot_reader import SnapshotReader
from p8472backup.server.snapshot_service import DEFAULT_COMPACT_THRESHOLD_PERCENT, MountCatalogueCache, SnapshotNotPublishedError, SnapshotService, backup_temporary_prefix, configured_protection_duration
from p8472backup.server.snapshot_writer import BackupRecords
from p8472backup.storage.file.packs import DEFAULT_TARGET_SIZE


DEFAULT_MOUNT_IDLE_TIMEOUT = 300


class ServerFacade:
    """Provide the server facade for operations on client repositories."""

    def __init__(
        self,
        storage_root: Path,
        *,
        server_fqdn: str,
        protection_duration: timedelta | None = None,
        compact_threshold_percent: int = DEFAULT_COMPACT_THRESHOLD_PERCENT,
        target_pack_size_bytes: int = DEFAULT_TARGET_SIZE,
        mount_idle_timeout: int = DEFAULT_MOUNT_IDLE_TIMEOUT,
    ) -> None:
        if not server_fqdn or not server_fqdn.isprintable():
            raise ValueError("A server FQDN is required")
        self._protection_duration = configured_protection_duration(protection_duration)
        self._compact_threshold_percent = compact_threshold_percent
        self._target_pack_size_bytes = target_pack_size_bytes
        self.mount_idle_timeout = mount_idle_timeout
        # Only the socket event loop registers and wakes waiting backups.
        self.active_mounts: dict[UUID, Event] = {}
        self._storage_root = storage_root.resolve(strict=True)
        self._server_fqdn = server_fqdn

    def init_repository(
        self,
        client_id: UUID,
        backup_sets: Mapping[UUID, UUID],
        *,
        backup_set_names: Mapping[UUID, str] | None = None,
        protected_keys: Mapping[UUID, ProtectedKey] | None = None,
        resume: bool = False,
    ) -> Repository:
        """Register the initial backup sets or confirm a matching registration."""
        try:
            return RepositoryService().init_repository(
                self._storage_root / str(client_id),
                client_id,
                backup_sets.items(),
                backup_set_names=backup_set_names,
                protected_keys=protected_keys,
                resume=resume,
            )
        except (OSError, ValueError, InconsistentStateError, MemoryLimitError) as error:
            Log.warning("Operation init_repository failed client_id=%s reason=%s", client_id, type(error).__name__)
            raise

    def add_backup_set(self, client_id: UUID, backup_set_id: UUID, key_id: UUID, *, name: str | None = None, resume: bool = False, protected_key: ProtectedKey | None = None) -> UUID:
        """Register a backup set for a verified client and return its ID."""
        service = RepositoryService()
        with service.locked_repository(self._storage_root, client_id, operation="add_backup_set", backup_set_id=backup_set_id) as (repository, lock):
            return service.add_backup_set(repository, backup_set_id, key_id, lock, name=name, resume=resume, protected_key=protected_key)

    def remove_backup_set(self, client_id: UUID, backup_set_id: UUID | str) -> UUID:
        """Retire a set by UUID or name, confirming a UUID that is already absent."""
        service = RepositoryService()
        set_id = backup_set_id if isinstance(backup_set_id, UUID) else None
        with service.locked_repository(self._storage_root, client_id, operation="remove_backup_set", backup_set_id=set_id) as (repository, lock):
            if isinstance(backup_set_id, UUID):
                backup_set = repository.backup_sets.get(backup_set_id)
                if backup_set is None:
                    return backup_set_id
            else:
                backup_set = repository.get_backup_set_by_name(backup_set_id)
            service.remove_backup_set(repository, backup_set, lock, protection_duration=self._protection_duration)
            return backup_set.backup_set_id

    def remove_repository(self, client_id: UUID) -> None:
        """Retire the verified client's repository."""
        service = RepositoryService()
        with service.locked_repository(self._storage_root, client_id, operation="remove_repository") as (repository, lock):
            service.remove_repository(repository, lock, protection_duration=self._protection_duration)

    def remove_snapshot(self, client_id: UUID, snapshot_id: UUID) -> None:
        """Remove one snapshot from the authenticated client's repository."""
        with RepositoryService().locked_repository(self._storage_root, client_id, operation="remove_snapshot", snapshot_id=snapshot_id) as (repository, lock):
            SnapshotService().remove_snapshot(repository, snapshot_id, lock, protection_duration=self._protection_duration)
        Log.info("Remove-snapshot completed client_id=%s snapshot_id=%s", client_id, snapshot_id)

    def get_protected_key(self, client_id: UUID, backup_set_id: UUID) -> ProtectedKey:
        """Return the protected key of a set in the verified client's repository."""
        service = RepositoryService()
        with service.locked_repository(self._storage_root, client_id, operation="get_protected_key", backup_set_id=backup_set_id, retry_lock_contention=True) as (repository, lock):
            key_id = repository.get_backup_set(backup_set_id).key_id
            return service.read_protected_key(repository, key_id, lock)

    def backup(self, client_id: UUID, backup_set_id: UUID, records: BackupRecords, *, prune: str, comment: str | None = None, auto_cleanup: bool = False, report_prune_issue: Callable[[PruneStatus], None] | None = None) -> Snapshot:
        """Commit and prune, reporting prune issues separately when requested."""
        repository_service = RepositoryService()
        snapshots = SnapshotService()
        snapshot_id: UUID | None = None
        try:
            with repository_service.locked_repository(self._storage_root, client_id, kind="backup", retry_lock_contention=True) as (repository, lock):
                backup_set = repository.get_active_backup_set(backup_set_id)
                snapshots.validate_comment(comment)
                # Reject invalid rules before reserving a run marker.
                parse_prune_rule(prune)
                with track_backup_run(client_id, backup_set_id), snapshots.backup_run(repository, backup_set, lock, auto_cleanup=auto_cleanup) as snapshot_id:
                    repository_service.save_prune_rule(repository, backup_set, lock, prune, temporary_prefix=backup_temporary_prefix(snapshot_id))
                    snapshot = snapshots.create_snapshot(repository, backup_set_id, records, lock=lock, snapshot_id=snapshot_id, protection_duration=self._protection_duration, target_size=self._target_pack_size_bytes, comment=comment)
                try:
                    snapshots.prune(repository, backup_set, lock, prune_rule=prune, protection_duration=self._protection_duration)
                except MemoryBusyError as error:
                    Log.warning("Prune deferred after backup client_id=%s backup_set_id=%s snapshot_id=%s reason=%r", client_id, backup_set_id, snapshot.snapshot_id, error)
                    if report_prune_issue is not None:
                        report_prune_issue(PruneStatus.DEFERRED)
                except Exception as error:
                    if report_prune_issue is None:
                        error.add_note(f"Snapshot {snapshot.snapshot_id} committed before prune failed.")
                        raise
                    Log.warning("Prune failed after backup client_id=%s backup_set_id=%s snapshot_id=%s reason=%r", client_id, backup_set_id, snapshot.snapshot_id, error)
                    report_prune_issue(PruneStatus.FAILED)
                return snapshot
        except (OSError, ValueError, InconsistentStateError, MemoryLimitError) as error:
            scope = f"client_id={client_id} backup_set_id={backup_set_id}"
            if snapshot_id is not None:
                scope += f" snapshot_id={snapshot_id}"
            Log.warning("Operation backup failed %s reason=%s", scope, type(error).__name__)
            raise

    @contextmanager
    def restore(self, client_id: UUID, backup_set_id: UUID, snapshot_id: UUID) -> Generator[SnapshotReader]:
        """Open a published snapshot for a full restore."""
        yield from self._open_snapshot_reader(client_id, backup_set_id, snapshot_id, operation="restore")

    @contextmanager
    def recover(self, client_id: UUID, backup_set_id: UUID, snapshot_id: UUID) -> Generator[SnapshotReader]:
        """Open a published snapshot for file or directory recovery."""
        yield from self._open_snapshot_reader(client_id, backup_set_id, snapshot_id, operation="recover")

    @contextmanager
    def mount(self, client_id: UUID, backup_set_id: UUID, snapshot_id: UUID, *, log_access: bool = True, catalogue_cache: MountCatalogueCache | None = None) -> Generator[SnapshotReader]:
        """Open a published snapshot for a read-only mount."""
        yield from self._open_snapshot_reader(client_id, backup_set_id, snapshot_id, operation="mount", log_access=log_access, catalogue_cache=catalogue_cache)

    def _open_snapshot_reader(self, client_id: UUID, backup_set_id: UUID, snapshot_id: UUID, *, operation: str, log_access: bool = True, catalogue_cache: MountCatalogueCache | None = None) -> Generator[SnapshotReader]:
        """Keep the snapshot reader and repository lock active for the operation."""
        with RepositoryService().locked_repository(self._storage_root, client_id, operation=operation, backup_set_id=backup_set_id, snapshot_id=snapshot_id) as (repository, lock):
            if operation == "mount" and backup_set_id not in repository.backup_sets:
                raise SnapshotNotPublishedError(f"Snapshot is not published in this set: {snapshot_id}")
            backup_set = repository.get_backup_set(backup_set_id)
            reader = SnapshotService().open_snapshot(repository, backup_set, snapshot_id, lock, catalogue_cache=catalogue_cache)
            try:
                if log_access:
                    Log.info("Snapshot opened for %s client_id=%s backup_set_id=%s snapshot_id=%s", operation, client_id, backup_set_id, snapshot_id)
                yield reader
            finally:
                reader.close()
        if log_access:
            Log.info("%s completed client_id=%s backup_set_id=%s snapshot_id=%s", operation.capitalize(), client_id, backup_set_id, snapshot_id)

    def mount_listing(self, client_id: UUID) -> dict[UUID, tuple[str, list[tuple[UUID, datetime]]]]:
        """Group published snapshots by the registered names for a mount."""
        with RepositoryService().locked_repository(self._storage_root, client_id, operation="mount_listing") as (repository, lock):
            groups: dict[UUID, tuple[str, list[tuple[UUID, datetime]]]] = {set_id: (entry.name or str(set_id), []) for set_id, entry in repository.backup_sets.items()}
            for snapshot in SnapshotService().list_snapshots(repository, lock):
                groups[snapshot.backup_set_id][1].append((snapshot.snapshot_id, snapshot.committed_at))
            return groups

    def cleanup(self, client_id: UUID, backup_set_id: UUID | str | None = None) -> int:
        """Clean up stopped backup runs for a registered ID, an active name, or all active sets."""
        set_id = backup_set_id if isinstance(backup_set_id, UUID) else None
        snapshots = SnapshotService()
        with RepositoryService().locked_repository(self._storage_root, client_id, operation="cleanup", backup_set_id=set_id) as (repository, lock):
            if set_id is not None:
                backup_sets: tuple[BackupSet, ...] = (repository.get_backup_set(set_id),)
            elif isinstance(backup_set_id, str):
                selected = repository.get_backup_set_by_name(backup_set_id)
                backup_sets = (repository.get_active_backup_set(selected.backup_set_id),)
            else:
                if repository.deleted:
                    raise ValueError(f"Repository is deleted: {client_id}")
                backup_sets = tuple(backup_set for backup_set in repository.backup_sets.values() if not backup_set.deleted)
            removed = sum(snapshots.cleanup(repository, backup_set, lock) for backup_set in backup_sets)
        Log.info("Cleanup completed client_id=%s backup_sets=%d runs_removed=%d", client_id, len(backup_sets), removed)
        return removed

    def prune(self, client_id: UUID, backup_set_id: UUID | str | None = None, *, dry_run: bool = False) -> tuple[UUID, ...]:
        """Prune the selected active sets or return their deletion candidates."""
        repository_service = RepositoryService()
        snapshots = SnapshotService()
        set_id = backup_set_id if isinstance(backup_set_id, UUID) else None
        with repository_service.locked_repository(self._storage_root, client_id, operation="prune", backup_set_id=set_id) as (repository, lock):
            if repository.deleted:
                raise ValueError(f"Repository is deleted: {client_id}")
            if isinstance(backup_set_id, str):
                set_id = repository.get_backup_set_by_name(backup_set_id).backup_set_id
            if set_id is None:
                backup_sets = tuple(backup_set for backup_set in repository.backup_sets.values() if not backup_set.deleted)
            else:
                backup_sets = (repository.get_active_backup_set(set_id),)
            snapshot_ids: list[UUID] = []
            for backup_set in backup_sets:
                rule = repository_service.read_prune_rule(repository, backup_set, lock, default="" if set_id is None else None)
                snapshot_ids.extend(snapshots.prune(repository, backup_set, lock, prune_rule=rule, protection_duration=self._protection_duration, dry_run=dry_run))
        Log.info("Prune%s completed client_id=%s backup_sets=%d", " dry run" if dry_run else "", client_id, len(backup_sets))
        return tuple(snapshot_ids)

    def compact(self, client_id: UUID) -> str:
        """Report the net change in pack size after compaction."""
        with RepositoryService().locked_repository(self._storage_root, client_id, operation="compact", kind="maintenance") as (repository, lock):
            reclaimed = SnapshotService().compact(repository, lock, threshold_percent=self._compact_threshold_percent, target_size=self._target_pack_size_bytes)
        if reclaimed < 0:
            return f"Pack storage grew by {format_byte_size(-reclaimed)}."
        return f"Reclaimed {format_byte_size(reclaimed)}."

    def repo_info(self, client_id: UUID, *, backup_set_name: str | None = None) -> str:
        """Summarize the authenticated repository or a selected backup set."""
        with RepositoryService().locked_repository(self._storage_root, client_id, operation="repo-info") as (repository, lock):
            backup_set = None if backup_set_name is None else repository.get_backup_set_by_name(backup_set_name)
            snapshot_count, pack_bytes = SnapshotService().repository_usage(repository, lock, backup_set=backup_set)
            pack_size = format_byte_size(pack_bytes)
            status = "marked for deletion" if repository.deleted else "active"
            lines = [f"Server: {self._server_fqdn}", f"Client UUID: {repository.client_id}", f"Repository status: {status}"]
            if backup_set is None:
                lines.extend((f"Backup sets: {len(repository.backup_sets)}", f"Published snapshots: {snapshot_count}", f"Pack size: {pack_size}"))
            else:
                lines.extend(
                    (
                        f"Backup set: {backup_set.name}",
                        f"Backup set UUID: {backup_set.backup_set_id}",
                        f"Key domain UUID: {backup_set.key_id}",
                        f"Published snapshots: {snapshot_count}",
                        f"Key domain pack size: {pack_size}",
                    )
                )
            return "\n".join(lines)

    def snapshot_exclusive_bytes(self, client_id: UUID, backup_set_id: UUID, snapshot_id: UUID) -> int:
        """Report the stored bytes exclusive to one published snapshot."""
        with RepositoryService().locked_repository(self._storage_root, client_id, operation="snapshot-info", backup_set_id=backup_set_id, snapshot_id=snapshot_id) as (repository, lock):
            return SnapshotService().exclusive_snapshot_bytes(repository, lock, backup_set_id, snapshot_id)

    def list(self, client_id: UUID, *, backup_set_id: UUID | None = None, backup_set_name: str | None = None, newest: str | None = None, allow_unavailable_metadata: bool = False) -> SnapshotListing:
        """List published snapshots for the verified client."""
        if backup_set_id is not None and backup_set_name is not None:
            raise ValueError("Select a backup set by ID or by name")
        with RepositoryService().locked_repository(self._storage_root, client_id, operation="list", backup_set_id=backup_set_id) as (repository, lock):
            if backup_set_name is not None:
                backup_set_id = repository.get_backup_set_by_name(backup_set_name).backup_set_id
            groups = SnapshotService().list_snapshot_entries(repository, lock, backup_set_id=backup_set_id, protection_duration=self._protection_duration, newest=newest, allow_unavailable_metadata=allow_unavailable_metadata)
            return SnapshotListing(f"{self._server_fqdn}:8472backup/{repository.client_id}", groups, trusted_time.server_clock.now())

    def snapshot_set_id(self, client_id: UUID, snapshot_id: UUID, *, backup_set_name: str | None = None) -> UUID:
        """Resolve a published snapshot's set from the repository register."""
        with RepositoryService().locked_repository(self._storage_root, client_id, operation="select_snapshot", snapshot_id=snapshot_id) as (repository, lock):
            requested_set_id = repository.get_backup_set_by_name(backup_set_name).backup_set_id if backup_set_name is not None else None
            set_id = SnapshotService().published_snapshot_ids(repository, lock).get(snapshot_id)
            if set_id is None or (requested_set_id is not None and set_id != requested_set_id):
                raise ValueError("Snapshot is not published in the selected backup set")
            return set_id

    def check(self, client_id: UUID, *, include_snapshots: bool = False, last_snapshots: int | None = None) -> dict[UUID, UUID] | None:
        """Check repository consistency and optionally select snapshots for the client."""
        try:
            with RepositoryService().locked_repository(self._storage_root, client_id, operation="check") as (repository, lock):
                snapshots = SnapshotService().check(repository, lock, last_snapshots=last_snapshots if include_snapshots else None)
        except ValueError as error:
            raise InconsistentStateError(f"repository.json: {error}") from error
        return snapshots if include_snapshots else None

    @contextmanager
    def check_snapshot(self, client_id: UUID, backup_set_id: UUID, snapshot_id: UUID) -> Generator[SnapshotReader]:
        """Open a published snapshot for client-side integrity checks."""
        yield from self._open_snapshot_reader(client_id, backup_set_id, snapshot_id, operation="check")

    def rebuild_index(self, client_id: UUID, backup_set_id: UUID | None = None) -> None:
        """Rebuild the repository's location indexes or the selected set's domain index."""
        with RepositoryService().locked_repository(self._storage_root, client_id, operation="rebuild_index", backup_set_id=backup_set_id) as (repository, lock):
            service = SnapshotService()
            if backup_set_id is not None:
                service.rebuild_index(repository, repository.get_backup_set(backup_set_id), lock)
                return

            rebuilt_keys: set[UUID] = set()
            for backup_set in repository.backup_sets.values():
                if backup_set.key_id not in rebuilt_keys:
                    service.rebuild_index(repository, backup_set, lock)
                    rebuilt_keys.add(backup_set.key_id)

    def repair_snapshot_metadata(self, client_id: UUID) -> int:
        """Restore the verified repository's snapshot metadata from its recovery copy."""
        with RepositoryService().locked_repository(self._storage_root, client_id, operation="repair_snapshot_metadata") as (repository, lock):
            return SnapshotService().repair_snapshot_metadata(repository, lock)

    @staticmethod
    def version() -> str:
        """Return the running server's version string."""
        from p8472backup.server.main import VERSION

        return VERSION
