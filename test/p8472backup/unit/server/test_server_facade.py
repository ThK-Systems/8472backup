import json
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest

from p8472backup.archive.objects import TYPE_SNAPSHOT, Object
from p8472backup.common.error import InconsistentStateError
from p8472backup.common.retention import parse_newest
from p8472backup.server import trusted_time
from p8472backup.server.lock import RepositoryLock
from p8472backup.server.repository_service import RepositoryService
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.snapshot import Snapshot
from p8472backup.server.snapshot_listing import _format_age
from p8472backup.server.snapshot_service import SnapshotService
from p8472backup.server.trusted_time import TrustedTimeError
from p8472backup.storage.file.index import LocationIndex, ObjectLocation


_CLIENT_ID = UUID(int=1)
_FIRST_SET = UUID(int=2)
_SECOND_SET = UUID(int=3)
_THIRD_SET = UUID(int=4)
_KEY_ID = UUID(int=5)
_OTHER_KEY_ID = UUID(int=6)
_SERVER_FQDN = "backup.example.net"


def test_version_returns_the_server_version() -> None:
    version = "0.1-dev (git 0123456789abcdef0123456789abcdef01234567)"
    with patch("p8472backup.server.main.VERSION", version):
        assert ServerFacade.version() == version


def test_server_facade_rejects_an_empty_fqdn(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="A server FQDN is required"):
        ServerFacade(tmp_path, server_fqdn="")


@pytest.mark.parametrize(
    ("byte_count", "size"),
    ((0, "0 B"), (1023, "1023 B"), (1024, "1.00 KiB"), (1536 * 1024, "1.50 MiB"), (5 * 1024**3, "5.00 GiB"), (1024**4, "1.00 TiB")),
)
def test_repo_info_formats_pack_size(tmp_path: Path, byte_count: int, size: str) -> None:
    facade = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    facade.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})
    with patch.object(SnapshotService, "repository_usage", return_value=(0, byte_count)):
        report = facade.repo_info(_CLIENT_ID)
    assert report.splitlines()[-1] == f"Pack size: {size} ({byte_count} bytes)"


@pytest.mark.parametrize(
    ("reclaimed", "report"),
    ((-1024, "Pack storage grew by 1.00 KiB (1024 bytes)."), (1024, "Reclaimed 1.00 KiB (1024 bytes).")),
)
def test_compact_reports_net_pack_size_change(tmp_path: Path, reclaimed: int, report: str) -> None:
    facade = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    facade.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})
    with patch.object(SnapshotService, "compact", return_value=reclaimed):
        assert facade.compact(_CLIENT_ID) == report


def test_init_repository_registers_sets_and_prepares_each_key_domain(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    backup_sets = {_FIRST_SET: _KEY_ID, _SECOND_SET: _KEY_ID, _THIRD_SET: _OTHER_KEY_ID}
    repository = service.init_repository(_CLIENT_ID, backup_sets)
    path = tmp_path / str(_CLIENT_ID)

    assert RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID) == repository
    assert repository.backup_sets.keys() == backup_sets.keys()
    assert not repository.snapshots
    assert json.loads((path / "repository.json").read_text()) == {
        "version": 2,
        "client_id": str(_CLIENT_ID),
        "deleted": False,
        "backup_sets": {str(set_id): {"key_id": str(key_id), "deleted": False} for set_id, key_id in backup_sets.items()},
    }
    assert json.loads((path / "snapshot-registry.json").read_text()) == {"version": 1, "snapshots": {}}
    for set_id, key_id in backup_sets.items():
        backup_set = repository.get_backup_set(set_id)
        assert backup_set.key_id == key_id
        snapshots_directory = repository.snapshots_root / str(set_id)
        packs_directory = repository.packs_root / str(key_id)
        index_file = repository.index_directory / str(key_id)
        assert snapshots_directory == path / "snapshots" / str(set_id)
        assert snapshots_directory.is_dir()
        assert packs_directory == path / "data" / "packs" / str(key_id)
        assert packs_directory.is_dir()
        assert index_file == path / "data" / "index" / str(key_id)
        with RepositoryLock(path) as lock:
            assert LocationIndex.load_from(index_file, lock).get(bytes(32)) is None
    assert {file.name for file in (path / "data" / "index").iterdir()} == {str(_KEY_ID), str(_OTHER_KEY_ID)}


def test_init_repository_keeps_existing_repositories_and_scopes_paths_by_client(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})
    first = RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)
    metadata_path = first.path / "repository.json"
    original_metadata = metadata_path.read_bytes()

    with pytest.raises(FileExistsError, match=r"^Backup repository already exists\.$"):
        service.init_repository(_CLIENT_ID, {_SECOND_SET: _OTHER_KEY_ID})

    other_client = UUID(int=7)
    service.init_repository(other_client, {_FIRST_SET: _OTHER_KEY_ID})
    second = RepositoryService.find_by_client_id(tmp_path, other_client)
    assert second.path == tmp_path / str(other_client)
    assert second.get_backup_set(_FIRST_SET).key_id == _OTHER_KEY_ID
    assert metadata_path.read_bytes() == original_metadata


def test_init_repository_requires_a_backup_set_before_creating_anything(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="At least one backup set is required"):
        ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN).init_repository(_CLIENT_ID, {})

    assert not (tmp_path / str(_CLIENT_ID)).exists()


def test_init_repository_rejects_invalid_set_ids_before_creating_anything(tmp_path: Path) -> None:
    path = tmp_path / str(_CLIENT_ID)
    with pytest.raises(ValueError, match="IDs must be UUIDs"):
        RepositoryService().init_repository(path, _CLIENT_ID, ((_FIRST_SET, _KEY_ID), ("invalid", _KEY_ID)))

    assert not path.exists()


def test_init_repository_does_not_publish_metadata_on_index_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_save(index: LocationIndex, path: Path, lock: RepositoryLock) -> bool:
        lock.require_held_for(path)
        raise OSError("Index write failed")

    monkeypatch.setattr(LocationIndex, "save_to", fail_save)
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    with pytest.raises(OSError, match="Index write failed"):
        service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})

    path = tmp_path / str(_CLIENT_ID)
    with pytest.raises(InconsistentStateError, match=r"^Repository metadata is missing\. A previous initialization may have been interrupted\.$"):
        service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})

    assert path.is_dir()
    assert not (path / "repository.json").exists()
    assert not (path / "snapshot-registry.json").exists()


def test_add_backup_set_with_shared_and_new_key_domains(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})
    path = tmp_path / str(_CLIENT_ID)
    repository = RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)
    index_file = repository.index_directory / str(_KEY_ID)
    registry = (path / "snapshot-registry.json").read_bytes()
    marker = repository.packs_root / str(_KEY_ID) / "1.pack"
    marker.write_bytes(b"existing")
    with RepositoryLock(path) as lock:
        index = LocationIndex.load_from(index_file, lock)
        index.put(b"o" * 32, ObjectLocation(pack_id=1, offset=0, length=8))
        index.save_to(index_file, lock)
    checkpoint = index_file.read_bytes()

    service.add_backup_set(_CLIENT_ID, _SECOND_SET, _KEY_ID)
    service.add_backup_set(_CLIENT_ID, _THIRD_SET, _OTHER_KEY_ID)

    reopened = RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)
    assert reopened.get_backup_set(_SECOND_SET).key_id == _KEY_ID
    assert reopened.get_backup_set(_THIRD_SET).key_id == _OTHER_KEY_ID
    assert (reopened.snapshots_root / str(_SECOND_SET)).is_dir()
    assert index_file.read_bytes() == checkpoint
    assert marker.read_bytes() == b"existing"
    assert (reopened.snapshots_root / str(_THIRD_SET)).is_dir()
    assert (reopened.packs_root / str(_OTHER_KEY_ID)).is_dir()
    with RepositoryLock(path) as lock:
        assert LocationIndex.load_from(reopened.index_directory / str(_OTHER_KEY_ID), lock).get(bytes(32)) is None
    assert (path / "snapshot-registry.json").read_bytes() == registry

    with pytest.raises(FileExistsError, match="Backup set already exists"):
        service.add_backup_set(_CLIENT_ID, _SECOND_SET, _OTHER_KEY_ID)


@pytest.mark.parametrize("resume", (False, True))
def test_add_backup_set_rejects_name_of_retired_set(tmp_path: Path, resume: bool) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    repository = service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID}, backup_set_names={_FIRST_SET: "daily"})
    with patch.object(trusted_time, "server_clock", create=True) as clock:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        clock.bounds.return_value = (now, now)
        service.remove_backup_set(_CLIENT_ID, _FIRST_SET)

    metadata_path = repository.path / "repository.json"
    retired_metadata = metadata_path.read_bytes()
    assert json.loads(retired_metadata)["backup_sets"][str(_FIRST_SET)]["deleted"] is True

    with pytest.raises(FileExistsError, match="Backup set name belongs to a deleted set"):
        service.add_backup_set(_CLIENT_ID, _SECOND_SET, _KEY_ID, name="daily", resume=resume)

    assert metadata_path.read_bytes() == retired_metadata
    assert not (repository.snapshots_root / str(_SECOND_SET)).exists()


def test_add_backup_set_checks_client_identity(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})
    path = tmp_path / str(_CLIENT_ID)
    metadata_path = path / "repository.json"
    metadata = json.loads(metadata_path.read_text())
    metadata["client_id"] = str(UUID(int=99))
    metadata_path.write_text(json.dumps(metadata))
    with pytest.raises(ValueError, match="client ID does not match"):
        service.add_backup_set(_CLIENT_ID, _SECOND_SET, _KEY_ID)
    assert not (path / "snapshots" / str(_SECOND_SET)).exists()


def test_find_by_client_id_requires_initialized_repository(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="Backup repository not found for client"):
        RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)

    (tmp_path / str(_CLIENT_ID)).mkdir()
    with pytest.raises(InconsistentStateError, match="Repository metadata is missing"):
        RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)


def test_add_backup_set_rejects_invalid_ids(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})
    repository_service = RepositoryService()
    with repository_service.locked_repository(tmp_path, _CLIENT_ID) as (repository, lock):
        with pytest.raises(ValueError, match="IDs must be UUIDs"):
            repository_service.add_backup_set(repository, "invalid", _KEY_ID, lock)
        with pytest.raises(ValueError, match="IDs must be UUIDs"):
            repository_service.add_backup_set(repository, _SECOND_SET, "invalid", lock)
    assert not (tmp_path / str(_CLIENT_ID) / "snapshots" / str(_SECOND_SET)).exists()


def test_add_backup_set_detects_interrupted_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})
    path = tmp_path / str(_CLIENT_ID)
    metadata = (path / "repository.json").read_bytes()

    def fail_save(index: LocationIndex, index_path: Path, lock: RepositoryLock) -> bool:
        lock.require_held_for(index_path)
        raise OSError("Index write failed")

    monkeypatch.setattr(LocationIndex, "save_to", fail_save)
    with pytest.raises(OSError, match="Index write failed"):
        service.add_backup_set(_CLIENT_ID, _SECOND_SET, _OTHER_KEY_ID)
    with pytest.raises(InconsistentStateError, match="previous registration may have been interrupted"):
        service.add_backup_set(_CLIENT_ID, _SECOND_SET, _OTHER_KEY_ID)
    assert (path / "repository.json").read_bytes() == metadata
    assert RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID).get_backup_set(_FIRST_SET).key_id == _KEY_ID


def test_add_backup_set_rejects_incomplete_shared_key_domain(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})
    path = tmp_path / str(_CLIENT_ID)
    repository = RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)
    (repository.index_directory / str(_KEY_ID)).unlink()
    with pytest.raises(InconsistentStateError, match="key domain storage is incomplete"):
        service.add_backup_set(_CLIENT_ID, _SECOND_SET, _KEY_ID)
    assert not (path / "snapshots" / str(_SECOND_SET)).exists()


def test_add_backup_set_rejects_abandoned_key_domain_and_locked_repository(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})
    path = tmp_path / str(_CLIENT_ID)
    abandoned = path / "data" / "packs" / str(_OTHER_KEY_ID)
    abandoned.mkdir()
    with pytest.raises(InconsistentStateError, match="Key domain storage already exists"):
        service.add_backup_set(_CLIENT_ID, _SECOND_SET, _OTHER_KEY_ID)
    assert not (path / "snapshots" / str(_SECOND_SET)).exists()
    with RepositoryLock(path), pytest.raises(BlockingIOError):
        service.add_backup_set(_CLIENT_ID, _SECOND_SET, _KEY_ID)


def test_remove_backup_set_respects_effective_protection_and_shared_packs(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN, protection_duration=timedelta(days=10))
    repository = service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID, _SECOND_SET: _KEY_ID})
    snapshots = SnapshotService()
    root = Object(TYPE_SNAPSHOT, b"r" * 32, 1)
    started_at = datetime(2026, 1, 1, tzinfo=UTC)

    def take_snapshot(set_id: UUID, days: int = 7) -> Snapshot:
        with RepositoryService().locked_repository(tmp_path, _CLIENT_ID) as (current, lock):
            return snapshots.create_snapshot(current, set_id, iter(((root, BytesIO(b"r")),)), lock=lock, protection_duration=timedelta(days=days))

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        clock.now.return_value = started_at
        clock.bounds.side_effect = lambda: (clock.now(),) * 2
        expired = take_snapshot(_FIRST_SET)
        stored_protection = take_snapshot(_FIRST_SET, days=12)
        other_set = take_snapshot(_SECOND_SET)
        clock.now.return_value = started_at + timedelta(days=1)
        extended_protection = take_snapshot(_FIRST_SET)

        index_file = repository.index_directory / str(_KEY_ID)
        pack_file = repository.packs_root / str(_KEY_ID) / "1.pack"
        index_bytes, pack_bytes = index_file.read_bytes(), pack_file.read_bytes()

        clock.now.return_value = started_at + timedelta(days=11)
        service.remove_backup_set(_CLIENT_ID, _FIRST_SET)
        reopened = RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)
        assert reopened.get_backup_set(_FIRST_SET).deleted
        assert not reopened.get_backup_set(_SECOND_SET).deleted
        assert reopened.snapshots == {stored_protection, extended_protection, other_set}
        assert not repository.snapshot_file(_FIRST_SET, expired.snapshot_id).exists()
        assert snapshots.get_snapshot(reopened, _FIRST_SET, extended_protection.snapshot_id) == extended_protection

        assert not repository.get_backup_set(_FIRST_SET).deleted
        with pytest.raises(ValueError, match="Backup set is deleted"):
            take_snapshot(_FIRST_SET)

        clock.now.return_value = started_at + timedelta(days=11, microseconds=1)
        service.remove_backup_set(_CLIENT_ID, _FIRST_SET)
        assert RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID).snapshots == {stored_protection, other_set}

    assert index_file.read_bytes() == index_bytes
    assert pack_file.read_bytes() == pack_bytes


def test_remove_backup_set_persists_state_and_can_retry_failed_register_write(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    repository = service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})
    root = Object(TYPE_SNAPSHOT, b"r" * 32, 1)
    with patch.object(trusted_time, "server_clock", create=True) as clock:
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        clock.bounds.side_effect = lambda: (clock.now(),) * 2
        with RepositoryService().locked_repository(tmp_path, _CLIENT_ID) as (current, lock):
            snapshot = SnapshotService().create_snapshot(current, _FIRST_SET, iter(((root, BytesIO(b"r")),)), lock=lock)
        path = repository.snapshot_file(_FIRST_SET, snapshot.snapshot_id)

        clock.now.return_value = snapshot.protected_until + timedelta(seconds=1)
        with patch.object(SnapshotService, "_write_registry", side_effect=PermissionError("Register write failed")), pytest.raises(PermissionError, match="Register write failed"):
            service.remove_backup_set(_CLIENT_ID, _FIRST_SET)
        assert path.is_file()
        assert RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID).get_backup_set(_FIRST_SET).deleted
        service.remove_backup_set(_CLIENT_ID, _FIRST_SET)

    assert not path.exists()
    service.add_backup_set(_CLIENT_ID, _SECOND_SET, _KEY_ID)
    reopened = RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)
    assert reopened.get_backup_set(_FIRST_SET).deleted
    assert not reopened.get_backup_set(_SECOND_SET).deleted


def test_invalid_trusted_time_blocks_snapshot_publication_and_deletion(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID})
    admin = RepositoryService()
    snapshots = SnapshotService()
    root = Object(TYPE_SNAPSHOT, b"r" * 32, 1)

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        clock.bounds.side_effect = lambda: (clock.now(),) * 2
        with admin.locked_repository(tmp_path, _CLIENT_ID) as (repository, lock):
            committed = snapshots.create_snapshot(repository, _FIRST_SET, iter(((root, BytesIO(b"r")),)), lock=lock)
            clock.now.side_effect = TrustedTimeError("Trusted time reference expired")
            with pytest.raises(TrustedTimeError, match="reference expired"):
                snapshots.create_snapshot(repository, _FIRST_SET, iter(((root, BytesIO(b"r")),)), lock=lock)

        with pytest.raises(TrustedTimeError, match="reference expired"):
            service.remove_backup_set(_CLIENT_ID, _FIRST_SET)
    assert admin.find_by_client_id(tmp_path, _CLIENT_ID).snapshots == {committed}


@pytest.mark.parametrize(
    ("version", "backup_set", "error"),
    (
        (1, {"key_id": str(_KEY_ID), "deleted": False}, "Unsupported repository metadata format"),
        (2, str(_KEY_ID), "Invalid repository backup set metadata"),
    ),
)
def test_repository_lookup_rejects_obsolete_metadata(tmp_path: Path, version: int, backup_set: str | dict[str, str | bool], error: str) -> None:
    path = tmp_path / str(_CLIENT_ID)
    path.mkdir()
    metadata: dict[str, object] = {"version": version, "client_id": str(_CLIENT_ID), "deleted": False, "backup_sets": {str(_FIRST_SET): backup_set}}
    (path / "repository.json").write_text(json.dumps(metadata), encoding="utf-8")

    with pytest.raises(ValueError, match=error):
        RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)


def test_remove_repository_retires_all_sets_before_snapshot_cleanup_and_can_retry(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    repository = service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID, _SECOND_SET: _KEY_ID})
    admin = RepositoryService()
    snapshots = SnapshotService()
    root = Object(TYPE_SNAPSHOT, b"r" * 32, 1)
    started_at = datetime(2026, 1, 1, tzinfo=UTC)

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        with admin.locked_repository(tmp_path, _CLIENT_ID) as (current, lock):
            clock.now.return_value = started_at
            clock.bounds.side_effect = lambda: (clock.now(),) * 2
            expired = snapshots.create_snapshot(current, _FIRST_SET, iter(((root, BytesIO(b"r")),)), lock=lock)
            clock.now.return_value = started_at + timedelta(days=1)
            protected = snapshots.create_snapshot(current, _SECOND_SET, iter(((root, BytesIO(b"r")),)), lock=lock)
            with pytest.raises(BlockingIOError):
                service.remove_repository(_CLIENT_ID)

        clock.now.return_value = protected.protected_until
        with patch.object(Path, "unlink", side_effect=PermissionError("Unlink failed")), pytest.raises(PermissionError, match="Unlink failed"):
            service.remove_repository(_CLIENT_ID)
        retired = admin.find_by_client_id(tmp_path, _CLIENT_ID)
        assert retired.deleted
        assert all(backup_set.deleted for backup_set in retired.backup_sets.values())
        assert retired.snapshots == {protected}
        assert repository.snapshot_file(_FIRST_SET, expired.snapshot_id).is_file()

        service.remove_repository(_CLIENT_ID)
        reopened = admin.find_by_client_id(tmp_path, _CLIENT_ID)
        assert reopened.snapshots == {protected}
        expired_file = repository.snapshot_file(_FIRST_SET, expired.snapshot_id)
        assert not expired_file.exists()
        assert not expired_file.with_suffix(".catalog").exists()
        assert snapshots.get_snapshot(reopened, _SECOND_SET, protected.snapshot_id) == protected
        assert (repository.packs_root / str(_KEY_ID) / "1.pack").is_file()

        with pytest.raises(ValueError, match="Repository is deleted"):
            service.add_backup_set(_CLIENT_ID, _THIRD_SET, _OTHER_KEY_ID)
        with admin.locked_repository(tmp_path, _CLIENT_ID) as (current, lock), pytest.raises(ValueError, match="Repository is deleted"):
            snapshots.create_snapshot(current, _SECOND_SET, iter(((root, BytesIO(b"r")),)), lock=lock)


@pytest.mark.parametrize(("comment", "display_width"), (("Before upgrade", 14), ("写真 upgrade", 12), ("Cafe\u0301 before upgrade", 19), ("\u0301", 0)))
def test_list_groups_published_snapshots_and_formats_protection(tmp_path: Path, comment: str, display_width: int) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN, protection_duration=timedelta(days=10))
    service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID}, backup_set_names={_FIRST_SET: "documents"})
    service.add_backup_set(_CLIENT_ID, _SECOND_SET, _KEY_ID, name="everything")
    service.add_backup_set(_CLIENT_ID, _THIRD_SET, _KEY_ID)
    snapshots = SnapshotService()
    root = Object(TYPE_SNAPSHOT, b"r" * 32, 1)
    started_at = datetime(2026, 1, 1, tzinfo=UTC)

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        with RepositoryService().locked_repository(tmp_path, _CLIENT_ID) as (repository, lock):
            clock.now.return_value = started_at
            clock.bounds.side_effect = lambda: (clock.now(),) * 2
            with pytest.raises(ValueError, match="at most 40 characters"):
                snapshots.create_snapshot(repository, _FIRST_SET, iter(((root, BytesIO(b"r")),)), lock=lock, comment="x" * 41)
            old = snapshots.create_snapshot(repository, _FIRST_SET, iter(((root, BytesIO(b"r")),)), lock=lock)
            clock.now.return_value = started_at + timedelta(days=1)
            latest = snapshots.create_snapshot(repository, _FIRST_SET, iter(((root, BytesIO(b"r")),)), lock=lock, comment=comment)
            other = snapshots.create_snapshot(repository, _SECOND_SET, iter(((root, BytesIO(b"r")),)), lock=lock)
        clock.now.return_value = started_at + timedelta(days=11)
        clock.bounds.side_effect = None
        clock.bounds.return_value = (clock.now.return_value,) * 2
        clock.bounds.reset_mock()
        clock.now.reset_mock()

        with patch.object(SnapshotService, "_read_catalogue", side_effect=AssertionError("Listing must only read snapshot metadata")):
            listing = service.list(_CLIENT_ID)
            clock.bounds.assert_called_once_with()
            clock.now.assert_called_once_with()
            filtered = service.list(_CLIENT_ID, backup_set_id=_SECOND_SET)
            assert service.list(_CLIENT_ID, backup_set_name="everything") == filtered
            with pytest.raises(ValueError, match="Select a backup set by ID or by name"):
                service.list(_CLIENT_ID, backup_set_id=_SECOND_SET, backup_set_name="everything")

    assert tuple(group.backup_set_id for group in filtered.backup_sets) == (_SECOND_SET,)
    assert snapshots.get_snapshot(repository, _FIRST_SET, latest.snapshot_id).comment == comment
    comment_width = max(len("COMMENT"), display_width)
    padding = " " * (comment_width - display_width)
    date_header = f"{'COMMITTED AT (UTC)':25}  {'AGE':10}  PROTECTED"
    assert str(listing).splitlines() == [
        f"# Repository  {_SERVER_FQDN}:8472backup/{_CLIENT_ID}",
        "",
        f"## Backup set  documents ({_FIRST_SET})",
        f"{'SNAPSHOT ID':36}  {'COMMENT':{comment_width}}  {date_header}",
        f"{latest.snapshot_id}  {comment}{padding}  2026-01-02 00:00:00 (Fri)  {'10d':10}  true",
        f"{old.snapshot_id}  {'':{comment_width}}  2026-01-01 00:00:00 (Thu)  {'11d':10}  false",
        "",
        f"## Backup set  everything ({_SECOND_SET})",
        f"{'SNAPSHOT ID':36}  {date_header}",
        f"{other.snapshot_id}  2026-01-02 00:00:00 (Fri)  {'10d':10}  true",
        "",
        f"## Backup set  {_THIRD_SET}",
        f"{'SNAPSHOT ID':36}  {date_header}",
    ]


@pytest.mark.parametrize(
    ("committed_at", "listed_at", "age"),
    (
        ("2026-12-27T12:00:01+00:00", "2026-12-27T12:00:00+00:00", "<1m"),
        ("2026-12-27T11:59:01+00:00", "2026-12-27T12:00:00+00:00", "<1m"),
        ("2026-12-27T11:48:00+00:00", "2026-12-27T12:00:00+00:00", "12m"),
        ("2026-12-27T11:00:00+00:00", "2026-12-27T12:00:00+00:00", "1h"),
        ("2026-12-27T08:35:00+00:00", "2026-12-27T12:00:00+00:00", "3h 25m"),
        ("2026-12-20T08:00:00+00:00", "2026-12-27T12:00:00+00:00", "7d 4h"),
        ("2026-01-31T12:00:00+00:00", "2026-02-28T11:59:00+00:00", "27d 23h"),
        ("2026-01-31T12:00:00+00:00", "2026-02-28T12:00:00+00:00", "1mo"),
        ("2026-01-31T12:00:00+00:00", "2026-03-03T12:00:00+00:00", "1mo 3d"),
        ("2024-01-31T12:00:00+00:00", "2024-02-29T12:00:00+00:00", "1mo"),
        ("2024-02-29T12:00:00+00:00", "2025-02-28T12:00:00+00:00", "1y"),
        ("2024-08-27T12:00:00+00:00", "2026-12-27T12:00:00+00:00", "2y 4mo"),
    ),
)
def test_list_formats_snapshot_age(committed_at: str, listed_at: str, age: str) -> None:
    assert _format_age(datetime.fromisoformat(committed_at), datetime.fromisoformat(listed_at)) == age


def test_list_rejects_an_ambiguous_backup_set_name(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID, _SECOND_SET: _KEY_ID}, backup_set_names={_FIRST_SET: "daily", _SECOND_SET: "daily"})

    with pytest.raises(FileExistsError, match="Multiple backup sets named 'daily'"):
        service.list(_CLIENT_ID, backup_set_name="daily")


def test_list_newest_uses_each_sets_latest_snapshot_and_includes_the_cutoff(tmp_path: Path) -> None:
    service = ServerFacade(tmp_path, server_fqdn=_SERVER_FQDN)
    service.init_repository(_CLIENT_ID, {_FIRST_SET: _KEY_ID, _SECOND_SET: _KEY_ID, _THIRD_SET: _KEY_ID})
    root = Object(TYPE_SNAPSHOT, b"r" * 32, 1)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    with patch.object(trusted_time, "server_clock", create=True) as clock:
        clock.bounds.side_effect = lambda: (clock.now(),) * 2
        clock.now.return_value = start
        service.backup(_CLIENT_ID, _SECOND_SET, iter(((root, BytesIO(b"r")),)), prune="")
        clock.now.return_value = start + timedelta(days=1)
        boundary = service.backup(_CLIENT_ID, _SECOND_SET, iter(((root, BytesIO(b"r")),)), prune="")
        clock.now.return_value = start + timedelta(days=8)
        second = service.backup(_CLIENT_ID, _SECOND_SET, iter(((root, BytesIO(b"r")),)), prune="")
        clock.now.return_value = start + timedelta(days=30)
        first = service.backup(_CLIENT_ID, _FIRST_SET, iter(((root, BytesIO(b"r")),)), prune="")
        first_group, second_group, empty_group = service.list(_CLIENT_ID, newest="7d").backup_sets

    assert tuple(row.snapshot_id for row in first_group.snapshots) == (first.snapshot_id,)
    assert tuple(row.snapshot_id for row in second_group.snapshots) == (second.snapshot_id, boundary.snapshot_id)
    assert empty_group.snapshots == ()


@pytest.mark.parametrize(
    ("timestamp", "window", "expected"),
    (
        ("2024-03-31T02:30:00+00:00", "6h", "2024-03-30T20:30:00+00:00"),
        ("2024-03-31T12:30:00+00:00", "7d", "2024-03-24T12:30:00+00:00"),
        ("2024-03-31T12:30:00+00:00", "2w", "2024-03-17T12:30:00+00:00"),
        ("2024-03-31T12:30:00+00:00", "1M", "2024-02-29T12:30:00+00:00"),
        ("2023-03-31T12:30:00+00:00", "1M", "2023-02-28T12:30:00+00:00"),
        ("2024-05-31T12:30:00+00:00", "1q", "2024-02-29T12:30:00+00:00"),
        ("2024-02-29T12:30:00+00:00", "1y", "2023-02-28T12:30:00+00:00"),
        ("2024-01-31T12:30:00+00:00", "1M", "2023-12-31T12:30:00+00:00"),
        ("2024-03-31T12:30:00+00:00", "9999999999d", "0001-01-01T00:00:00+00:00"),
        ("2024-03-31T12:30:00+00:00", "2024y", "0001-01-01T00:00:00+00:00"),
    ),
)
def test_newest_cutoff_uses_utc_calendar_arithmetic(timestamp: str, window: str, expected: str) -> None:
    assert SnapshotService._newest_cutoff(datetime.fromisoformat(timestamp), *parse_newest(window)) == datetime.fromisoformat(expected)
