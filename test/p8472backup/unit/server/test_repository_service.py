import logging
from base64 import b64encode
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from stat import S_IMODE
from struct import pack
from typing import cast
from unittest.mock import patch
from uuid import UUID

import pytest

from p8472backup.archive.objects import TYPE_SNAPSHOT, Object
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.common.error import InconsistentStateError
from p8472backup.server import trusted_time
from p8472backup.server.lock import RepositoryLock
from p8472backup.server.repository import BackupMode
from p8472backup.server.repository_service import RepositoryService
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.snapshot_service import SnapshotService


_CLIENT_ID = UUID(int=1)
_BACKUP_SET_ID = UUID(int=2)
_KEY_ID = UUID(int=3)


def test_init_pins_pull_host_key_without_replacing_existing_trust(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def key(data: bytes) -> bytes:
        return b"ssh-ed25519 " + b64encode(pack("!I", 11) + b"ssh-ed25519" + pack("!I", len(data)) + data)

    service = RepositoryService()
    monkeypatch.setenv("HOME", str(tmp_path))
    registration = ((_BACKUP_SET_ID, _KEY_ID),)
    initial = key(bytes(32))
    host_file = tmp_path / ".ssh" / "known_hosts"
    for folder in ("first", "retry", "changed", "unsafe"):
        (tmp_path / folder).mkdir()
    service.init_repository(tmp_path / "first" / str(_CLIENT_ID), _CLIENT_ID, registration, client_host_key=initial + b" client.example")
    expected = str(_CLIENT_ID).encode() + b" " + initial + b"\n"
    assert host_file.read_bytes() == expected
    assert S_IMODE(host_file.stat().st_mode) == 0o600

    existing = b"other.example.net " + initial + b"\n" + expected
    host_file.write_bytes(existing)
    original = tmp_path / "first" / str(_CLIENT_ID)
    service.init_repository(original, _CLIENT_ID, registration, client_host_key=initial, resume=True)
    with pytest.raises(InconsistentStateError, match="differs from the pinned key"):
        service.init_repository(original, _CLIENT_ID, registration, client_host_key=key(b"\x01" * 32), resume=True)
    service.init_repository(tmp_path / "retry" / str(_CLIENT_ID), _CLIENT_ID, registration, client_host_key=initial)
    with pytest.raises(InconsistentStateError, match="differs from the pinned key"):
        service.init_repository(tmp_path / "changed" / str(_CLIENT_ID), _CLIENT_ID, registration, client_host_key=key(b"\x01" * 32))
    assert not (tmp_path / "changed" / str(_CLIENT_ID) / "repository.json").exists()
    assert host_file.read_bytes() == existing
    host_file.write_bytes(b"other.example.net " + initial + b"\n")
    with pytest.raises(InconsistentStateError, match="differs from the pinned key"):
        service.init_repository(original, _CLIENT_ID, registration, client_host_key=initial, resume=True)

    host_file.chmod(0o622)
    with pytest.raises(PermissionError, match="Unsafe SSH known_hosts file"):
        service.init_repository(tmp_path / "unsafe" / str(_CLIENT_ID), _CLIENT_ID, registration, client_host_key=initial)


def test_init_repository_rejects_second_init_and_preserves_backup(tmp_path: Path) -> None:
    path = tmp_path / str(_CLIENT_ID)
    other_set_id = UUID(int=6)
    admin_service = RepositoryService()
    repository = admin_service.init_repository(path, _CLIENT_ID, ((other_set_id, _KEY_ID), (_BACKUP_SET_ID, _KEY_ID)))
    assert repository.mode == "pull"

    body = SnapshotRootContent({"backup_config": {"common": {"paths": ["/srv"]}}}).to_plaintext()
    root = Object(TYPE_SNAPSHOT, b"r" * 32, len(body))
    snapshots = SnapshotService()
    with patch.object(trusted_time, "server_clock", create=True) as clock, admin_service.locked_repository(tmp_path, _CLIENT_ID) as (current, lock):
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        clock.bounds.side_effect = lambda: (clock.now(),) * 2
        snapshot = snapshots.create_snapshot(current, _BACKUP_SET_ID, iter(((root, BytesIO(body)),)), lock=lock)
        other_snapshot = snapshots.create_snapshot(current, other_set_id, iter(((root, BytesIO(body)),)), lock=lock)
    (repository.snapshots_root / str(_BACKUP_SET_ID) / ".snapshot-interrupted").write_bytes(b"incomplete")
    files = (path / "repository.json", repository.index_directory / str(_KEY_ID), repository.packs_root / str(_KEY_ID) / "1.pack", repository.snapshot_file(_BACKUP_SET_ID, snapshot.snapshot_id))
    contents = tuple(file.read_bytes() for file in files)

    with pytest.raises(FileExistsError):
        RepositoryService().init_repository(path, _CLIENT_ID, ((other_set_id, _KEY_ID), (_BACKUP_SET_ID, _KEY_ID)))
    with pytest.raises(FileExistsError):
        RepositoryService().init_repository(path, _CLIENT_ID, ((_BACKUP_SET_ID, _KEY_ID),), resume=True)
    with pytest.raises(FileExistsError):
        RepositoryService().init_repository(path, _CLIENT_ID, ((other_set_id, _KEY_ID), (_BACKUP_SET_ID, _KEY_ID)), mode="push", resume=True)

    assert tuple(file.read_bytes() for file in files) == contents
    reopened = RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)
    assert reopened.snapshots == {snapshot, other_snapshot}
    assert snapshot.backup_set_id == _BACKUP_SET_ID
    assert other_snapshot.backup_set_id == other_set_id
    assert snapshots.get_snapshot(reopened, _BACKUP_SET_ID, snapshot.snapshot_id) == snapshot

    wrong_client = replace(repository, client_id=UUID(int=5))
    with pytest.raises(ValueError, match="Snapshot identity or scope"):
        snapshots.get_snapshot(wrong_client, _BACKUP_SET_ID, snapshot.snapshot_id)


@pytest.mark.parametrize("checkpoint", (None, b"damaged"))
def test_init_repository_leaves_missing_or_damaged_index_untouched(tmp_path: Path, checkpoint: bytes | None) -> None:
    path = tmp_path / "repo"
    repository = RepositoryService().init_repository(path, _CLIENT_ID, ((_BACKUP_SET_ID, _KEY_ID),))
    if checkpoint is None:
        (repository.index_directory / str(_KEY_ID)).unlink()
    else:
        (repository.index_directory / str(_KEY_ID)).write_bytes(checkpoint)

    with pytest.raises(FileExistsError):
        RepositoryService().init_repository(path, _CLIENT_ID, ((_BACKUP_SET_ID, _KEY_ID),))
    if checkpoint is None:
        assert not (repository.index_directory / str(_KEY_ID)).exists()
    else:
        assert (repository.index_directory / str(_KEY_ID)).read_bytes() == checkpoint


def test_init_repository_requires_a_new_path(tmp_path: Path) -> None:
    path = tmp_path / "repo"
    path.mkdir()
    with pytest.raises(InconsistentStateError):
        RepositoryService().init_repository(path, _CLIENT_ID, ((_BACKUP_SET_ID, _KEY_ID),))
    assert not list(path.iterdir())


def test_repository_can_change_mode(tmp_path: Path) -> None:
    RepositoryService().init_repository(tmp_path / str(_CLIENT_ID), _CLIENT_ID, ((_BACKUP_SET_ID, _KEY_ID),), mode="push")
    repository = RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)
    original_hash = hash(repository)
    initial_mode = repository.mode
    assert initial_mode == "push"

    repository.set_mode("pull")
    with pytest.raises(ValueError, match="Unsupported backup mode"):
        repository.set_mode(cast(BackupMode, "invalid"))

    assert repository.mode == "pull"
    assert hash(repository) == original_hash


def test_invalid_mode_does_not_create_repository(tmp_path: Path) -> None:
    path = tmp_path / "repo"
    with pytest.raises(ValueError, match="Unsupported backup mode"):
        RepositoryService().init_repository(path, _CLIENT_ID, ((_BACKUP_SET_ID, _KEY_ID),), mode=cast(BackupMode, "invalid"))
    assert not path.exists()


def test_find_by_client_id_loads_scope_and_persisted_mode(tmp_path: Path) -> None:
    service = RepositoryService()
    service.init_repository(tmp_path / str(_CLIENT_ID), _CLIENT_ID, ((_BACKUP_SET_ID, _KEY_ID),))
    with service.locked_repository(tmp_path, _CLIENT_ID) as (repository, lock):
        service.set_mode(repository, "push", lock)

    reopened = RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)
    assert reopened == repository
    assert reopened.mode == "push"
    with pytest.raises(ValueError, match="Backup set is not registered"):
        reopened.get_backup_set(UUID(int=4))


def test_find_by_client_id_rejects_invalid_metadata(tmp_path: Path) -> None:
    path = tmp_path / str(_CLIENT_ID)
    path.mkdir()
    (path / "repository.json").write_bytes(b"{}")

    with pytest.raises(ValueError, match="Unsupported repository metadata format"):
        RepositoryService.find_by_client_id(tmp_path, _CLIENT_ID)


def test_list_pull_jobs_uses_current_modes_and_active_sets(tmp_path: Path) -> None:
    repositories = RepositoryService()
    assert repositories.list_pull_jobs(tmp_path) == ()

    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    push_client, retired_client, incomplete_client = (UUID(int=number) for number in (4, 5, 6))
    second_set, retired_set = UUID(int=7), UUID(int=8)
    facade.init_repository(_CLIENT_ID, {_BACKUP_SET_ID: _KEY_ID, second_set: _KEY_ID, retired_set: _KEY_ID})
    facade.init_repository(push_client, {_BACKUP_SET_ID: _KEY_ID}, mode="push")
    facade.init_repository(retired_client, {_BACKUP_SET_ID: _KEY_ID})
    (tmp_path / str(incomplete_client)).mkdir()

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        clock.bounds.return_value = (now, now)
        facade.remove_backup_set(_CLIENT_ID, retired_set)
        facade.remove_repository(retired_client)

    assert repositories.list_pull_jobs(tmp_path) == ((_CLIENT_ID, _BACKUP_SET_ID), (_CLIENT_ID, second_set))

    facade.set_mode(_CLIENT_ID, "push")
    facade.set_mode(push_client, "pull")
    assert repositories.list_pull_jobs(tmp_path) == ((push_client, _BACKUP_SET_ID),)


def test_list_pull_jobs_continues_after_busy_and_damaged_repositories(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    busy = facade.init_repository(_CLIENT_ID, {_BACKUP_SET_ID: _KEY_ID})
    damaged = facade.init_repository(UUID(int=4), {_BACKUP_SET_ID: _KEY_ID})
    healthy = facade.init_repository(UUID(int=5), {_BACKUP_SET_ID: _KEY_ID})
    (damaged.path / "repository.json").write_bytes(b"{")
    caplog.set_level(logging.WARNING, logger="p8472backup")

    with RepositoryLock(busy.path), patch.object(SnapshotService, "list_snapshots", side_effect=AssertionError("Pull discovery only needs repository metadata")):
        assert RepositoryService().list_pull_jobs(tmp_path) == ((healthy.client_id, _BACKUP_SET_ID),)

    assert [message.split(" detail=", 1)[0] for message in caplog.messages] == [
        f"Operation pull_discovery failed client_id={busy.client_id} reason=BlockingIOError",
        f"Operation pull_discovery failed client_id={damaged.client_id} reason=JSONDecodeError",
    ]
