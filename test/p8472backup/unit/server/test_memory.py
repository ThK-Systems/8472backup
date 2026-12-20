from array import array
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from struct import Struct
from sys import getsizeof
from tempfile import TemporaryFile
from typing import BinaryIO
from unittest.mock import Mock
from uuid import UUID

import pytest

from p8472backup.archive.objects import HEADER_SIZE, TYPE_DATA, TYPE_SNAPSHOT, Object
from p8472backup.common.error import MemoryBusyError, MemoryLimitError
from p8472backup.protocol import header
from p8472backup.server import memory, trusted_time, unix_socket
from p8472backup.server.admission import reserve_operation
from p8472backup.server.lock import RepositoryLock
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.snapshot_service import MountCatalogueCache
from p8472backup.server.snapshot_writer import SnapshotWriter
from p8472backup.server.trusted_time import TrustedTime
from p8472backup.storage.file.index import IndexBucketCache, LocationIndex, ObjectLocation


_SET = UUID(int=2)
_KEY = UUID(int=3)
_ROOT = Object(TYPE_SNAPSHOT, b"r" * 32, 1)


@pytest.fixture
def facade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ServerFacade:
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.side_effect = lambda: (clock.now(),) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    return ServerFacade(tmp_path, server_fqdn="backup.example.net")


def _records(count: int) -> Iterator[tuple[Object, BinaryIO]]:
    for number in range(count):
        yield Object(TYPE_DATA, sha256(number.to_bytes(4, "big")).digest(), 0), BytesIO()
    yield _ROOT, BytesIO(b"r")


def test_checkpoint_is_refused_from_its_header_before_reading_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "index"
    count = 30_000
    header = Struct("<8sHQ").pack(b"8472IDX\x00", 1, count)
    with path.open("wb") as output:
        output.write(header)
        output.truncate(len(header) + 56 * count + 32)
    monkeypatch.setattr(memory, "DEFAULT_MEMORY_BUDGET", 2 * 1024 * 1024)

    with reserve_operation(), RepositoryLock(tmp_path) as lock, pytest.raises(MemoryLimitError):
        LocationIndex.load_from(path, lock)

    # The sparse body has no valid checksum. Without the budget the loader reaches it.
    with RepositoryLock(tmp_path) as lock, pytest.raises(ValueError, match="checksum"):
        LocationIndex.load_from(path, lock)


def test_bucket_growth_is_refused_before_changing_the_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "index"
    location = ObjectLocation(1, 14, 44)
    with RepositoryLock(tmp_path) as lock, LocationIndex() as index:
        for number in range(4096):
            index.put(sha256(number.to_bytes(4, "big")).digest(), location)
        index.save_to(path, lock)
    monkeypatch.setattr(memory, "DEFAULT_MEMORY_BUDGET", (1024 + 310) * 1024)

    with reserve_operation(), RepositoryLock(tmp_path) as lock, LocationIndex.load_from(path, lock) as index:
        with pytest.raises(MemoryLimitError):
            index.put(b"x" * 32, location)
        assert len(index) == 4096
        assert index.get(b"x" * 32) is None
        assert index.get(sha256(bytes(4)).digest()) == location
        assert not index.save_to(path, lock)


def test_open_mounts_share_memory_and_release_it_on_close(facade: ServerFacade, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = UUID(int=1), UUID(int=4)
    for client_id in (first, second):
        facade.init_repository(client_id, {_SET: _KEY})
    first_snapshot = facade.backup(first, _SET, _records(6144), prune="")
    second_snapshot = facade.backup(second, _SET, _records(6144), prune="")
    monkeypatch.setattr(memory, "DEFAULT_MEMORY_BUDGET", 2_650_000)

    with facade.mount(first, _SET, first_snapshot.snapshot_id) as reader:
        assert reader.contains_object(_ROOT.object_id)
        with pytest.raises(MemoryBusyError), facade.restore(second, _SET, second_snapshot.snapshot_id):
            pytest.fail("Both working sets were loaded under the shared limit")

    with facade.restore(second, _SET, second_snapshot.snapshot_id) as reader:
        assert reader.contains_object(_ROOT.object_id)


def test_mount_bitmap_reservation_is_optional_and_ends_with_the_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    budget = 2048
    monkeypatch.setattr(memory, "DEFAULT_MEMORY_BUDGET", budget)
    bitmap = bytearray(budget // 2)
    key = (tmp_path, _KEY, _ROOT.object_id, bytes(32), bytes(32))
    with memory.operation_memory(reserve_io=False):
        cache = MountCatalogueCache()
        with memory.operation_memory(reserve_io=False):
            memory.MemoryReservation().resize(budget // 2)
            cache.remember(key, bitmap)
            assert cache.entry is None
        cache.remember(key, bitmap)
        with memory.operation_memory(reserve_io=False), pytest.raises(MemoryBusyError):
            memory.MemoryReservation().resize(budget // 2)

    with memory.operation_memory(reserve_io=False):
        memory.MemoryReservation().resize(budget)


def test_index_bucket_cache_accounts_for_its_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    buckets = array("I", [1]) * 256
    budget = len(buckets) * buckets.itemsize + 256
    checksum = bytes(32)
    monkeypatch.setattr(memory, "DEFAULT_MEMORY_BUDGET", budget)
    with memory.operation_memory(reserve_io=False):
        cache = IndexBucketCache()
        with memory.operation_memory(reserve_io=False):
            memory.MemoryReservation().resize(1)
            cache.remember(tmp_path, checksum, buckets)
            assert cache.get(tmp_path, checksum) is None
        cache.remember(tmp_path, checksum, buckets)
        expected = buckets.tobytes()
        buckets[0] = 0
        assert cache.get(tmp_path, checksum) == expected
        with memory.operation_memory(reserve_io=False), pytest.raises(MemoryBusyError):
            memory.MemoryReservation().resize(1)

    with memory.operation_memory(reserve_io=False):
        memory.MemoryReservation().resize(budget)


@pytest.mark.parametrize(
    ("budget_mib", "occupied_mib", "in_memory"),
    ((2, 0, True), (2, 1, False), (1, 0, False)),
    ids=("available", "reserved-by-another-operation", "too-small-for-one-operation"),
)
def test_upload_buffer_respects_the_server_memory_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget_mib: int, occupied_mib: int, in_memory: bool) -> None:
    payload = b"x" * (64 * 1024 + 512)
    obj = Object(TYPE_DATA, b"d" * 32, len(payload))
    source = BytesIO(obj.to_header() + payload)
    request = header.FrameHeader(header.PROTOCOL_VERSION, header.Action.BACKUP, header.BackupSubAction.UPLOAD_OBJECTS, 0, HEADER_SIZE + obj.length)
    writer = Mock(spec=SnapshotWriter)
    writer.requires_object.return_value = True
    allocations: list[int] = []

    def allocate_buffer() -> BytesIO:
        allocations.append(memory.reserved_workspace_bytes())
        return BytesIO()

    temporary_file = Mock(side_effect=lambda: TemporaryFile(dir=tmp_path))
    monkeypatch.setattr(unix_socket, "BytesIO", allocate_buffer)
    monkeypatch.setattr(unix_socket, "TemporaryFile", temporary_file)
    monkeypatch.setattr(memory, "DEFAULT_MEMORY_BUDGET", budget_mib * 1024**2)

    with memory.operation_memory(reserve_io=False):
        memory.MemoryReservation().resize(occupied_mib * 1024**2)
        with memory.operation_memory():
            baseline = memory.reserved_workspace_bytes()
            with closing(unix_socket._receive_objects(request, writer, source.read)) as records:
                record, body = next(records)
                assert record == obj
                reserved = memory.reserved_workspace_bytes()
                if in_memory:
                    assert isinstance(body, BytesIO)
                    assert allocations == [reserved]
                    assert reserved - baseline >= getsizeof(body)
                    temporary_file.assert_not_called()
                else:
                    assert allocations == []
                    assert reserved == baseline
                    temporary_file.assert_called_once()
                assert body.read() == payload
            assert body.closed
            assert memory.reserved_workspace_bytes() == baseline


def test_upload_buffer_releases_its_reservation_after_a_read_error(monkeypatch: pytest.MonkeyPatch) -> None:
    obj = Object(TYPE_SNAPSHOT, b"r" * 32, 64 * 1024)
    request = header.FrameHeader(header.PROTOCOL_VERSION, header.Action.BACKUP, header.BackupSubAction.FINISH, 0, HEADER_SIZE + obj.length)
    writer = Mock(spec=SnapshotWriter)
    buffer = BytesIO()
    monkeypatch.setattr(unix_socket, "BytesIO", lambda: buffer)

    with memory.operation_memory():
        baseline = memory.reserved_workspace_bytes()

        def read(length: int) -> bytes:
            if length == HEADER_SIZE:
                return obj.to_header()
            assert memory.reserved_workspace_bytes() >= baseline + obj.length
            raise ConnectionError("Upload interrupted")

        with pytest.raises(ConnectionError, match="Upload interrupted"):
            next(unix_socket._receive_objects(request, writer, read))
        assert buffer.closed
        assert memory.reserved_workspace_bytes() == baseline


def test_catalogue_limit_stops_backup_before_commit_and_releases_its_resources(facade: ServerFacade, monkeypatch: pytest.MonkeyPatch) -> None:
    client = UUID(int=1)
    repo = facade.init_repository(client, {_SET: _KEY})
    path = repo.snapshots_root / str(_SET)
    monkeypatch.setattr(memory, "DEFAULT_MEMORY_BUDGET", 1_450_000)
    encountered = 0

    def records() -> Iterator[tuple[Object, BinaryIO]]:
        nonlocal encountered
        for obj, body in _records(2000):
            encountered += 1
            yield obj, body

    with pytest.raises(MemoryLimitError):
        facade.backup(client, _SET, records(), prune="")

    assert 256 < encountered < 2000
    assert not facade.list(client).backup_sets[0].snapshots
    assert not tuple(path.iterdir())
    assert facade.backup(client, _SET, _records(0), prune="").root_id == _ROOT.object_id
