"""Initialize server-side repositories and their storage scopes."""

import os
import shutil
from collections.abc import Collection, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import NoReturn
from uuid import UUID

from p8472backup.common.error import InconsistentStateError, MemoryLimitError, ServerBusyError
from p8472backup.common.log import Log
from p8472backup.common.ssh_keys import known_host_entries, normalize_public_key, pin_known_host, ssh_directory
from p8472backup.protocol.protected_key import ProtectedKey
from p8472backup.server import trusted_time
from p8472backup.server.admission import OperationKind, reserve_operation
from p8472backup.server.json_file import is_json_object, read_json, sync_directory, write_json
from p8472backup.server.lock import RepositoryLock
from p8472backup.server.metadata_recovery import MetadataRecovery
from p8472backup.server.repository import BackupMode, BackupSet, Repository
from p8472backup.server.snapshot_service import SNAPSHOT_REGISTRY_NAME, SNAPSHOT_REGISTRY_VERSION, SnapshotService
from p8472backup.storage.file.index import LocationIndex
from p8472backup.storage.file.packs import DEFAULT_TARGET_SIZE


_METADATA_NAME = "repository.json"
_METADATA_VERSION = 1
_INTERRUPTED_BACKUP_SET_REGISTRATION = "A previous registration may have been interrupted."
_DELETION_PREFIX = ".deleting-"


class RepositoryService:
    """Manage storage for one client repository."""

    def list_client_ids(self, storage_root: Path, *, deleting: bool = False) -> tuple[UUID, ...]:
        """Find registered repositories or detached repositories awaiting removal."""
        client_ids: list[UUID] = []
        with os.scandir(storage_root) as entries:
            for entry in entries:
                name = entry.name.removeprefix(_DELETION_PREFIX) if deleting else entry.name
                if deleting and name == entry.name:
                    continue
                try:
                    client_id = UUID(name)
                except ValueError:
                    continue
                if name != str(client_id):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False) and (deleting or (Path(entry.path) / _METADATA_NAME).is_file()):
                        client_ids.append(client_id)
                except OSError as error:
                    Log.warning("Repository discovery failed client_id=%s reason=%s", client_id, type(error).__name__)
        return tuple(sorted(client_ids))

    def list_pull_jobs(self, storage_root: Path) -> tuple[tuple[UUID, UUID], ...]:
        """List client and backup-set IDs eligible for scheduled pull."""
        jobs: list[tuple[UUID, UUID]] = []
        for client_id in self.list_client_ids(storage_root):
            try:
                with self.locked_repository(storage_root, client_id, operation="pull_discovery") as (repository, _):
                    if repository.mode == "pull" and not repository.deleted:
                        jobs.extend((client_id, backup_set.backup_set_id) for backup_set in repository.backup_sets.values() if not backup_set.deleted)
            except OSError, ValueError, InconsistentStateError, MemoryLimitError:
                # The repository context logs the failure once.
                continue
        return tuple(jobs)

    @classmethod
    def find_by_client_id(cls, storage_root: Path, client_id: UUID) -> Repository:
        """Load repository and published snapshot metadata for a verified client."""
        with cls().locked_repository(storage_root, client_id) as (repository, lock):
            return replace(repository, snapshots=SnapshotService().list_snapshots(repository, lock))

    @contextmanager
    def locked_repository(
        self,
        storage_root: Path,
        client_id: UUID,
        *,
        operation: str | None = None,
        backup_set_id: UUID | None = None,
        snapshot_id: UUID | None = None,
        kind: OperationKind = "repository",
    ) -> Generator[tuple[Repository, RepositoryLock]]:
        """Admit the operation, load verified metadata, and hold the repository lock."""
        path = storage_root / str(client_id)
        try:
            with reserve_operation(kind):
                if path.is_symlink():
                    raise InconsistentStateError("Unexpected repository path")
                try:
                    lock = RepositoryLock(path)
                except FileNotFoundError as error:
                    raise FileNotFoundError(f"Backup repository not found for client {client_id}") from error
                with lock:
                    repository = self._read_metadata(path, lock, client_id=client_id)
                    yield repository, lock
        except (OSError, ValueError, InconsistentStateError, MemoryLimitError) as error:
            if operation is not None:
                scope = f"client_id={client_id}"
                if backup_set_id is not None:
                    scope += f" backup_set_id={backup_set_id}"
                if snapshot_id is not None:
                    scope += f" snapshot_id={snapshot_id}"
                detail = str(error)
                if isinstance(error, OSError):
                    detail = error.strerror or detail
                    if error.filename and (filename := Path(error.filename)).is_relative_to(path):
                        detail = f"{filename.relative_to(path)}: {detail}"
                Log.warning("Operation %s failed %s reason=%s detail=%.500r", operation, scope, type(error).__name__, detail)
            raise

    def init_repository(
        self,
        path: Path,
        client_id: UUID,
        backup_sets: Iterable[tuple[object, object]],
        *,
        mode: BackupMode = "pull",
        backup_set_names: Mapping[UUID, str] | None = None,
        client_host_key: bytes | None = None,
        protected_keys: Mapping[UUID, ProtectedKey] | None = None,
        resume: bool = False,
    ) -> Repository:
        """Create the repository, or confirm an identical registration on retry."""
        if client_host_key is not None:
            if mode != "pull":
                raise ValueError("A client SSH host key requires pull mode")
            client_host_key = normalize_public_key(client_host_key)
        names = backup_set_names or {}
        sets: dict[UUID, BackupSet] = {}
        for set_id, key_id in backup_sets:
            if not isinstance(set_id, UUID) or not isinstance(key_id, UUID):
                raise ValueError("Backup set and key domain IDs must be UUIDs")
            if set_id in sets:
                raise ValueError(f"Duplicate backup set ID: {set_id}")
            sets[set_id] = BackupSet(set_id, key_id, name=names.get(set_id))
        if not sets:
            raise ValueError("At least one backup set is required")
        if not names.keys() <= sets.keys():
            raise ValueError("Backup set names must refer to registered sets")
        if protected_keys is not None and set(protected_keys) != {backup_set.key_id for backup_set in sets.values()}:
            raise ValueError("Protected keys must match the registered key domains")
        keys = protected_keys or {}
        repository = Repository(path, client_id, sets, mode=mode)
        detached = path.with_name(f"{_DELETION_PREFIX}{client_id}")
        with reserve_operation():
            if os.path.lexists(detached):
                raise FileExistsError("Backup repository is awaiting final deletion.")
            try:
                path.mkdir(mode=0o700)
            except FileExistsError as error:
                if path.is_symlink() or not path.is_dir():
                    raise
                try:
                    (path / _METADATA_NAME).stat()
                except FileNotFoundError as missing_metadata:
                    self._raise_missing_repository_metadata(missing_metadata)
                if resume:
                    return self._confirm_registration(repository, client_host_key, keys.keys())
                raise FileExistsError("Backup repository already exists.") from error
            # Maintenance may have detached the previous repository just before mkdir.
            if os.path.lexists(detached):
                path.rmdir()
                raise FileExistsError("Backup repository is awaiting final deletion.")
            with RepositoryLock(repository.path) as lock:
                if client_host_key is not None:
                    self._pin_client_host_key(repository, lock, client_host_key)
                directories = (repository.data_directory, repository.index_directory, repository.packs_root, repository.snapshots_root)
                for directory in directories:
                    lock.require_held_for(directory).mkdir(mode=0o700)

                self._create_backup_set_storage(repository, sets.values(), lock)
                if keys:
                    lock.require_held_for(repository.keys_directory).mkdir(mode=0o700)
                    for key_id, protected_key in keys.items():
                        write_json(repository.protected_key_file(key_id), lock, protected_key.to_record())
                for directory in (repository.data_directory, repository.path, repository.path.parent):
                    sync_directory(directory)

                register: dict[str, object] = {"version": SNAPSHOT_REGISTRY_VERSION, "snapshots": {}}
                write_json(repository.path / SNAPSHOT_REGISTRY_NAME, lock, register)
                protected_key_files = (repository.protected_key_file(key_id) for key_id in keys)
                MetadataRecovery.initialize(repository.path, client_id, lock, register, protected_key_files=protected_key_files)
                self._write_metadata(repository, lock)
        Log.info("Repository initialized client_id=%s mode=%s backup_sets=%d protected_keys=%d", client_id, mode, len(sets), len(keys))
        return repository

    def _confirm_registration(self, expected: Repository, client_host_key: bytes | None, key_ids: Collection[UUID]) -> Repository:
        """Confirm a registration without replacing any published keys."""
        with RepositoryLock(expected.path) as lock:
            current = self._read_metadata(expected.path, lock, client_id=expected.client_id)
            if current.deleted or current.mode != expected.mode or current.backup_sets != expected.backup_sets:
                raise FileExistsError("Backup repository already exists.")
            if client_host_key is not None:
                entries = known_host_entries(ssh_directory() / "known_hosts", str(current.client_id))
                if not entries or any(entry.lstrip().startswith(b"@") or b" ".join(entry.split()[1:3]) != client_host_key for entry in entries):
                    raise InconsistentStateError(f"SSH host key for {current.client_id} differs from the pinned key")
            for key_id in key_ids:
                self.read_protected_key(current, key_id, lock)
            # Metadata may already be visible after an interrupted directory sync.
            sync_directory(current.path)
            return current

    @staticmethod
    def read_protected_key(repository: Repository, key_id: UUID, lock: RepositoryLock) -> ProtectedKey:
        """Read and validate the protected record under the held repository lock."""
        path = repository.protected_key_file(key_id)
        if lock.require_held_for(path) != path:
            raise InconsistentStateError(f"Unexpected protected key path for key domain {key_id}")
        try:
            return ProtectedKey.from_record(read_json(path, lock, workspace="protected key"))
        except FileNotFoundError:
            raise FileNotFoundError(f"Protected key for key domain {key_id} is missing") from None
        except ValueError, RecursionError:
            raise InconsistentStateError(f"Invalid protected key for key domain {key_id}") from None

    @staticmethod
    def _pin_client_host_key(repository: Repository, lock: RepositoryLock, key: bytes) -> None:
        lock.require_held_for(repository.path / _METADATA_NAME)
        alias = str(repository.client_id)
        pin_known_host(ssh_directory() / "known_hosts", (alias,), key)
        Log.info("Client SSH host key pinned client_id=%s", repository.client_id)

    def add_backup_set(self, repository: Repository, backup_set_id: object, key_id: object, lock: RepositoryLock, *, name: str | None = None, resume: bool = False, protected_key: ProtectedKey | None = None) -> UUID:
        """Register a set or confirm a matching named registration under the held lock."""
        if not isinstance(backup_set_id, UUID) or not isinstance(key_id, UUID):
            raise ValueError("Backup set and key domain IDs must be UUIDs")

        lock.require_held_for(repository.path / _METADATA_NAME)
        if repository.deleted:
            raise ValueError(f"Repository is deleted: {repository.client_id}")
        if name is not None:
            matches = [backup_set for backup_set in repository.backup_sets.values() if backup_set.name == name]
            if any(backup_set.deleted for backup_set in matches):
                raise FileExistsError("Backup set name belongs to a deleted set.")
            if resume and matches:
                if len(matches) != 1 or matches[0].key_id != key_id:
                    raise FileExistsError("Backup set name conflicts with the existing registration.")
                registered_id = matches[0].backup_set_id
                stored_key = self.read_protected_key(repository, key_id, lock)
                if protected_key is not None and (registered_id != backup_set_id or protected_key != stored_key):
                    raise FileExistsError("Backup set key conflicts with the existing registration.")
                sync_directory(repository.path)
                Log.info("Backup set registration confirmed client_id=%s backup_set_id=%s", repository.client_id, registered_id)
                return registered_id
        if backup_set_id in repository.backup_sets:
            raise FileExistsError("Backup set already exists.")

        new_set = BackupSet(backup_set_id, key_id, name=name)
        existing_key_ids = {backup_set.key_id for backup_set in repository.backup_sets.values()}
        packs_directory = repository.packs_root / str(key_id)
        index_file = repository.index_directory / str(key_id)
        continuing = False
        if protected_key is not None:
            if key_id in existing_key_ids:
                raise FileExistsError("Key domain already exists.")
            if os.path.lexists(repository.protected_key_file(key_id)):
                if self.read_protected_key(repository, key_id, lock) != protected_key:
                    raise FileExistsError("Protected key conflicts with the existing key domain.")
                continuing = True
        elif resume:
            self.read_protected_key(repository, key_id, lock)
        if not continuing and os.path.lexists(repository.snapshots_root / str(backup_set_id)):
            raise InconsistentStateError(f"Backup set storage already exists. {_INTERRUPTED_BACKUP_SET_REGISTRATION}")
        if key_id in existing_key_ids:
            if not packs_directory.is_dir() or not index_file.is_file():
                raise InconsistentStateError("Existing key domain storage is incomplete.")
            LocationIndex.load_from(index_file, lock).close()
        elif not continuing and (os.path.lexists(packs_directory) or os.path.lexists(index_file)):
            raise InconsistentStateError(f"Key domain storage already exists. {_INTERRUPTED_BACKUP_SET_REGISTRATION}")

        if protected_key is not None:
            key_file = repository.protected_key_file(key_id)
            if not continuing:
                lock.require_held_for(repository.keys_directory).mkdir(mode=0o700, exist_ok=True)
                write_json(key_file, lock, protected_key.to_record())
            sync_directory(repository.keys_directory)
            sync_directory(repository.path)
            recovery = MetadataRecovery.open(repository.path, repository.client_id, lock)
            if recovery is not None:
                recovery.save_protected_key(key_file)
        self._create_backup_set_storage(repository, (new_set,), lock, existing_key_ids=existing_key_ids, resume_empty=continuing)
        self._write_metadata(replace(repository, backup_sets={**repository.backup_sets, backup_set_id: new_set}), lock)
        Log.info("Backup set registered client_id=%s backup_set_id=%s", repository.client_id, backup_set_id)
        return backup_set_id

    def save_prune_rule(self, repository: Repository, backup_set: BackupSet, lock: RepositoryLock, prune_rule: str, *, temporary_prefix: str | None = None) -> None:
        """Durably save the rule validated at backup admission."""
        path = lock.require_held_for(repository.backup_set_file(backup_set.backup_set_id))
        path.parent.mkdir(mode=0o700, exist_ok=True)
        write_json(path, lock, {"prune": prune_rule}, temporary_prefix=temporary_prefix)
        sync_directory(repository.path)

    def read_prune_rule(self, repository: Repository, backup_set: BackupSet, lock: RepositoryLock, *, default: str | None = None) -> str:
        """Read the prune rule most recently saved for a set."""
        try:
            data = read_json(repository.backup_set_file(backup_set.backup_set_id), lock)
        except FileNotFoundError as error:
            if default is not None:
                return default
            raise ValueError(f"No prune rule has been stored for backup set {backup_set.backup_set_id}") from error

        if not is_json_object(data) or not isinstance(prune_rule := data.get("prune"), str):
            raise ValueError(f"Invalid prune rule for backup set {backup_set.backup_set_id}")
        return prune_rule

    def remove_backup_set(self, repository: Repository, backup_set: BackupSet, lock: RepositoryLock, *, protection_duration: timedelta) -> None:
        """Persist the deleted state before removing unprotected snapshots."""
        metadata_path = lock.require_held_for(repository.path / _METADATA_NAME)
        backup_set_id = backup_set.backup_set_id
        if repository.backup_sets.get(backup_set_id) != backup_set:
            raise ValueError(f"Backup set does not match the repository: {backup_set_id}")

        if backup_set.deleted:
            # An earlier attempt may have replaced the metadata before syncing its directory.
            sync_directory(metadata_path.parent)
        else:
            backup_set = replace(backup_set, deleted=True)
            repository = replace(repository, backup_sets={**repository.backup_sets, backup_set_id: backup_set})
            self._write_metadata(repository, lock)
            Log.info("Backup set retired client_id=%s backup_set_id=%s", repository.client_id, backup_set_id)

        SnapshotService().remove_unprotected_snapshots(repository, (backup_set,), lock, protection_duration=protection_duration)

    def remove_repository(self, repository: Repository, lock: RepositoryLock, *, protection_duration: timedelta) -> None:
        """Retire the repository and remove its unprotected snapshots."""
        metadata_path = lock.require_held_for(repository.path / _METADATA_NAME)
        if repository.deleted:
            sync_directory(metadata_path.parent)
        else:
            backup_sets = {set_id: replace(backup_set, deleted=True) for set_id, backup_set in repository.backup_sets.items()}
            repository = replace(repository, backup_sets=backup_sets, deleted=True)
            self._write_metadata(repository, lock)
            Log.info("Repository retired client_id=%s", repository.client_id)

        SnapshotService().remove_unprotected_snapshots(repository, repository.backup_sets.values(), lock, protection_duration=protection_duration)

    def maintain_repository(self, storage_root: Path, client_id: UUID, *, protection_duration: timedelta, compact_threshold_percent: int, target_pack_size_bytes: int = DEFAULT_TARGET_SIZE) -> bool:
        """Maintain the repository under its lock and return False on server capacity contention."""
        detached = False
        try:
            with self.locked_repository(storage_root, client_id, operation="maintenance", kind="maintenance") as (repository, lock):
                if repository.deleted:
                    detached = self.delete(repository, lock, protection_duration=protection_duration)
                else:
                    for backup_set in repository.backup_sets.values():
                        if backup_set.deleted:
                            repository = self.delete_backup_set(repository, backup_set, lock, protection_duration=protection_duration)
                if not detached:
                    snapshots = SnapshotService()
                    if snapshots.compaction_pending(repository, lock):
                        snapshots.compact(repository, lock, threshold_percent=compact_threshold_percent, target_size=target_pack_size_bytes)
        except (OSError, ValueError, InconsistentStateError, MemoryLimitError) as error:
            # The repository context logs the failure once.
            return not isinstance(error, ServerBusyError)
        if detached:
            return self.finish_deletion(storage_root, client_id)
        return True

    def delete_backup_set(self, repository: Repository, backup_set: BackupSet, lock: RepositoryLock, *, protection_duration: timedelta) -> Repository:
        """Finish deleting a retired set once all its snapshot records are gone."""
        snapshots = SnapshotService()
        sets = snapshots.remove_unprotected_snapshots(repository, (backup_set,), lock, protection_duration=protection_duration)
        set_id, key_id = backup_set.backup_set_id, backup_set.key_id
        if set_id not in sets:
            return repository

        remaining_sets = {other_id: other for other_id, other in repository.backup_sets.items() if other_id != set_id}
        snapshot_directory = repository.snapshots_root / str(set_id)
        directories = [snapshot_directory]
        files = [repository.backup_set_file(set_id)]
        if all(other.key_id != key_id for other in remaining_sets.values()):
            directories.append(repository.packs_root / str(key_id))
            files.append(repository.index_directory / str(key_id))
        for path in (*directories, *files):
            if lock.require_held_for(path) != path:
                raise InconsistentStateError(f"Unexpected retired backup set path: {path.name}")

        # Confirm retirement and the register before removing any of their storage.
        sync_directory(repository.path)
        if snapshot_directory.is_dir():
            snapshots.cleanup(repository, backup_set, lock)
        for directory in directories:
            if os.path.lexists(directory):
                shutil.rmtree(directory)
            sync_directory(directory.parent)
        for path in files:
            path.unlink(missing_ok=True)
            if path.parent.is_dir():
                sync_directory(path.parent)
        current = replace(repository, backup_sets=remaining_sets)
        self._write_metadata(current, lock)
        Log.info("Backup set deleted client_id=%s backup_set_id=%s", repository.client_id, set_id)
        return current

    def delete(self, repository: Repository, lock: RepositoryLock, *, protection_duration: timedelta) -> bool:
        """Detach a retired repository after its last protected snapshot expires."""
        lock.require_held_for(repository.path / _METADATA_NAME)
        if not repository.deleted or repository.path.name != str(repository.client_id):
            raise ValueError(f"Repository is not retired for deletion: {repository.client_id}")
        sets = SnapshotService().remove_unprotected_snapshots(repository, repository.backup_sets.values(), lock, protection_duration=protection_duration)
        if sets != set(repository.backup_sets):
            return False

        detached = repository.path.with_name(f"{_DELETION_PREFIX}{repository.client_id}")
        if os.path.lexists(detached):
            raise FileExistsError("Another retired repository is awaiting final deletion")
        sync_directory(repository.path)
        repository.path.rename(detached)
        sync_directory(detached.parent)
        return True

    def finish_deletion(self, storage_root: Path, client_id: UUID) -> bool:
        """Remove a detached repository and return False on server capacity contention."""
        try:
            with reserve_operation("maintenance"):
                directory = storage_root.resolve(strict=True) / f"{_DELETION_PREFIX}{client_id}"
                if directory.is_symlink():
                    raise InconsistentStateError("Unexpected detached repository path")
                with RepositoryLock(directory) as lock:
                    trusted_time.server_clock.now()
                    # A rename can be visible after a failed parent directory sync.
                    sync_directory(directory.parent)
                    recovery = MetadataRecovery.open(directory, client_id, lock, detached=True)
                    if recovery is not None:
                        recovery.remove()
                    shutil.rmtree(directory)
                    sync_directory(directory.parent)
        except (OSError, ValueError, InconsistentStateError, MemoryLimitError) as error:
            Log.warning("Final repository deletion failed client_id=%s reason=%s", client_id, type(error).__name__)
            return not isinstance(error, ServerBusyError)
        Log.info("Repository deleted client_id=%s", client_id)
        return True

    @staticmethod
    def _raise_missing_repository_metadata(error: FileNotFoundError) -> NoReturn:
        raise InconsistentStateError("Repository metadata is missing. A previous initialization may have been interrupted.") from error

    def _create_backup_set_storage(self, repository: Repository, backup_sets: Collection[BackupSet], lock: RepositoryLock, *, existing_key_ids: Collection[UUID] = (), resume_empty: bool = False) -> None:
        """Create snapshot directories and storage for new key domains."""
        new_key_ids = dict.fromkeys(backup_set.key_id for backup_set in backup_sets if backup_set.key_id not in existing_key_ids)
        directories = [repository.snapshots_root / str(backup_set.backup_set_id) for backup_set in backup_sets]
        directories.extend(repository.packs_root / str(key_id) for key_id in new_key_ids)
        for directory in directories:
            checked = lock.require_held_for(directory)
            if resume_empty and (checked != directory or (directory.is_dir() and any(directory.iterdir()))):
                raise InconsistentStateError("Unexpected data in pending backup set storage")
            checked.mkdir(mode=0o700, exist_ok=resume_empty)

        parents = dict.fromkeys(directory.parent for directory in directories)
        for directory in (*directories, *parents):
            sync_directory(directory)

        for key_id in new_key_ids:
            path = repository.index_directory / str(key_id)
            if resume_empty and os.path.lexists(path):
                if lock.require_held_for(path) != path:
                    raise InconsistentStateError("Unexpected pending location index path")
                with LocationIndex.load_from(path, lock) as index:
                    if len(index):
                        raise InconsistentStateError("Pending location index contains objects")
                sync_directory(path.parent)
            else:
                with LocationIndex() as index:
                    index.save_to(path, lock)

    def set_mode(self, repository: Repository, mode: BackupMode, lock: RepositoryLock, *, client_host_key: bytes | None = None) -> None:
        """Persist the mode using the repository and lock from locked_repository()."""
        metadata_path = lock.require_held_for(repository.path / _METADATA_NAME)
        if repository.deleted:
            raise ValueError(f"Repository is deleted: {repository.client_id}")
        if not Repository.is_backup_mode(mode):
            raise ValueError(f"Unsupported backup mode: {mode!r}")
        if client_host_key is not None:
            if mode != "pull":
                raise ValueError("A client SSH host key requires pull mode")
            self._pin_client_host_key(repository, lock, normalize_public_key(client_host_key))
        if repository.mode == mode:
            # A prior replacement can be visible after a failed directory sync.
            sync_directory(metadata_path.parent)
        else:
            self._write_metadata(replace(repository, mode=mode), lock)
            Log.info("Backup mode changed client_id=%s mode=%s", repository.client_id, mode)

    def _read_metadata(self, path: Path, lock: RepositoryLock, *, client_id: UUID) -> Repository:
        """Load the verified repository metadata under its lock."""
        try:
            metadata = read_json(path / _METADATA_NAME, lock, workspace="repository metadata")
        except FileNotFoundError as error:
            self._raise_missing_repository_metadata(error)
        if not is_json_object(metadata):
            raise ValueError("Unsupported repository metadata format")
        version = metadata.get("version")
        if type(version) is not int or version != _METADATA_VERSION:
            raise ValueError("Unsupported repository metadata format")

        stored_id = metadata.get("client_id")
        mode = metadata.get("mode")
        backup_sets = metadata.get("backup_sets")
        if not isinstance(stored_id, str) or not is_json_object(backup_sets):
            raise ValueError("Invalid repository metadata")
        if UUID(stored_id) != client_id:
            raise ValueError("Repository client ID does not match")
        if not Repository.is_backup_mode(mode):
            raise ValueError(f"Unsupported backup mode: {mode!r}")

        repository_deleted = metadata.get("deleted")
        if not isinstance(repository_deleted, bool):
            raise ValueError("Invalid repository deletion state")

        sets: dict[UUID, BackupSet] = {}
        for set_id, entry in backup_sets.items():
            if not isinstance(set_id, str) or not is_json_object(entry):
                raise ValueError("Invalid repository backup set metadata")
            key_id, deleted = entry.get("key_id"), entry.get("deleted")
            name = entry.get("name")
            if not isinstance(key_id, str) or not isinstance(deleted, bool) or (name is not None and not isinstance(name, str)):
                raise ValueError("Invalid repository backup set metadata")
            backup_set_id = UUID(set_id)
            if backup_set_id in sets:
                raise ValueError(f"Duplicate backup set ID: {backup_set_id}")
            sets[backup_set_id] = BackupSet(backup_set_id, UUID(key_id), deleted=deleted, name=name)
        if repository_deleted and any(not backup_set.deleted for backup_set in sets.values()):
            raise InconsistentStateError("Deleted repository contains active backup sets.")
        return Repository(path, client_id, sets, mode=mode, deleted=repository_deleted)

    def _write_metadata(self, repository: Repository, lock: RepositoryLock) -> None:
        sets: dict[str, dict[str, str | bool]] = {}
        for backup_set in repository.backup_sets.values():
            entry: dict[str, str | bool] = {"key_id": str(backup_set.key_id), "deleted": backup_set.deleted}
            if backup_set.name is not None:
                entry["name"] = backup_set.name
            sets[str(backup_set.backup_set_id)] = entry
        write_json(repository.path / _METADATA_NAME, lock, {"version": _METADATA_VERSION, "client_id": str(repository.client_id), "mode": repository.mode, "deleted": repository.deleted, "backup_sets": sets})
