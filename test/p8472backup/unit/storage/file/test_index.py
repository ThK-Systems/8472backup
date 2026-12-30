import os
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import BinaryIO
from unittest.mock import patch
from uuid import uuid4

import pytest

from p8472backup.archive.objects import HEADER_SIZE as OBJECT_HEADER_SIZE, TYPE_DATA, TYPE_METADATA, Object
from p8472backup.server.lock import RepositoryLock
from p8472backup.server.memory import memory_budget_override, operation_memory
from p8472backup.server.repository import Repository
from p8472backup.server.snapshot_reader import SnapshotReader
from p8472backup.storage.file import _index
from p8472backup.storage.file.index import IndexBucketCache, LocationIndex, ObjectLocation
from p8472backup.storage.file.packs import HEADER_SIZE as PACK_HEADER_SIZE, Pack


class TestLocationIndex:
    def test_rebuild_keeps_the_first_record_for_duplicate_ids(self, tmp_path: Path) -> None:
        earlier = tmp_path / "2.pack"
        later = tmp_path / "10.pack"
        first = Object(TYPE_DATA, b"a" * 32, 3)
        duplicate = Object(TYPE_DATA, first.object_id, 1)
        second = Object(TYPE_DATA, b"b" * 32, 0)
        third = Object(TYPE_DATA, b"c" * 32, 2)
        Pack.write_to(earlier, iter(((first, BytesIO(b"abc")), (duplicate, BytesIO(b"x")), (second, BytesIO()))))
        Pack.write_to(later, iter(((duplicate, BytesIO(b"y")), (third, BytesIO(b"de")))))

        with RepositoryLock(tmp_path) as lock, patch.object(Object, "read_body", side_effect=AssertionError("Rebuild must only read headers")):
            index = LocationIndex.rebuild_from_packs({10: later, 2: earlier}, lock)

        assert len(index) == 3
        assert index.get(first.object_id) == ObjectLocation(2, PACK_HEADER_SIZE, OBJECT_HEADER_SIZE + 3)
        assert index.get(second.object_id) == ObjectLocation(2, PACK_HEADER_SIZE + 2 * OBJECT_HEADER_SIZE + 4, OBJECT_HEADER_SIZE)
        assert index.get(third.object_id) == ObjectLocation(10, PACK_HEADER_SIZE + OBJECT_HEADER_SIZE + 1, OBJECT_HEADER_SIZE + 2)

    def test_rebuild_requires_the_lock_even_with_no_packs(self, tmp_path: Path) -> None:
        lock = RepositoryLock(tmp_path)
        with pytest.raises(RuntimeError, match="lock is not held"):
            LocationIndex.rebuild_from_packs({}, lock)
        with lock:
            assert len(LocationIndex.rebuild_from_packs({}, lock)) == 0

    def test_rebuild_rejects_a_pack_outside_the_locked_repository(self, tmp_path: Path) -> None:
        repository = tmp_path / "repository"
        repository.mkdir()
        with RepositoryLock(repository) as lock, pytest.raises(ValueError, match="must name a repository file"):
            LocationIndex.rebuild_from_packs({1: tmp_path / "1.pack"}, lock)

    @pytest.mark.parametrize("pack_id", (0, 2**64 - 1))
    def test_rebuild_accepts_the_checkpoint_pack_id_boundaries(self, tmp_path: Path, pack_id: int) -> None:
        obj = Object(TYPE_DATA, b"a" * 32, 1)
        path = tmp_path / f"{pack_id}.pack"
        Pack.write_to(path, iter(((obj, BytesIO(b"a")),)))

        with RepositoryLock(tmp_path) as lock:
            index = LocationIndex.rebuild_from_packs({pack_id: path}, lock)
        assert index.get(obj.object_id) == ObjectLocation(pack_id, PACK_HEADER_SIZE, OBJECT_HEADER_SIZE + 1)

    @pytest.mark.parametrize("pack_id", (-1, 2**64))
    def test_rebuild_rejects_pack_ids_outside_the_checkpoint_range(self, tmp_path: Path, pack_id: int) -> None:
        obj = Object(TYPE_DATA, b"a" * 32, 1)
        path = tmp_path / f"{pack_id}.pack"
        Pack.write_to(path, iter(((obj, BytesIO(b"a")),)))

        with RepositoryLock(tmp_path) as lock, pytest.raises(ValueError, match="Pack ID, offset, and length must fit"):
            LocationIndex.rebuild_from_packs({pack_id: path}, lock)

    def test_put_and_get_three_object_ids(self) -> None:
        index = LocationIndex()
        first_id = (1).to_bytes(4, "big") + b"A" * 28
        first = ObjectLocation(pack_id=1, offset=14, length=100)
        second_id = (3).to_bytes(4, "big") + b"C" * 28
        second = ObjectLocation(pack_id=1, offset=114, length=200)
        third_id = (8_193).to_bytes(4, "big") + b"I" * 28
        third = ObjectLocation(pack_id=2, offset=14, length=300)

        index.put(first_id, first)
        index.put(second_id, second)
        # Both 1 % 8192 and 8193 % 8192 are 1. The third record goes in bucket 2.
        index.put(third_id, third)

        found_first = index.get(first_id)
        found_second = index.get(second_id)
        found_third = index.get(third_id)

        assert found_first == first
        assert found_second == second
        assert found_third == third
        assert index.record_length(0) == first.length
        with pytest.raises(IndexError, match="Invalid location index record number"):
            index.record_length(len(index))

    def test_resolves_collisions_and_keeps_first_location_per_object_id(self) -> None:
        index = LocationIndex()
        prefix = (7).to_bytes(4, "big")
        first_id = prefix + b"a" * 28
        first = ObjectLocation(1, 14, 44)
        second_id = prefix + b"b" * 28
        second = ObjectLocation(2, 2**40, 2**34 + 44)
        missing = prefix + b"c" * 28
        assert index.get(first_id) is None

        index.put(first_id, first)
        index.put(second_id, second)
        index.put(second_id, ObjectLocation(2**64 - 1, 50, second.length))

        assert index.get(first_id) == first
        assert index.get(second_id) == second
        assert index.get(missing) is None

    def test_growth_preserves_existing_locations(self) -> None:
        index = LocationIndex()
        assert len(index._buckets) == 8_192  # pyright: ignore[reportPrivateUsage]
        locations = {(number * 7).to_bytes(4, "big") + bytes(28): ObjectLocation(1, 14 + number * 44, 44) for number in range(4_096)}
        for object_id, location in locations.items():
            index.put(object_id, location)
        assert len(index._buckets) == 8_192  # pyright: ignore[reportPrivateUsage]

        next_id = (4_096 * 7).to_bytes(4, "big") + bytes(28)
        next_location = ObjectLocation(1, 14 + 4_096 * 44, 44)
        index.put(next_id, next_location)

        assert len(index._buckets) == 16_384  # pyright: ignore[reportPrivateUsage]
        assert index.get(next_id) == next_location
        assert all(index.get(object_id) == location for object_id, location in locations.items())

    def test_invalid_values_do_not_replace_a_location(self) -> None:
        index = LocationIndex()
        original_id = bytes(32)
        original = ObjectLocation(1, 14, 44)
        index.put(original_id, original)

        with pytest.raises(ValueError, match="exactly 32 bytes"):
            index.put(bytes(33), original)
        with pytest.raises(ValueError, match="unsigned 64-bit"):
            index.put(original_id, ObjectLocation(1, -1, 44))

        assert index.get(original_id) == original

    def test_checkpoint_round_trip_and_corruption_detection(self, tmp_path: Path) -> None:
        path = tmp_path / "locations"
        index = LocationIndex()
        locations = {bytes(31) + bytes([number]): ObjectLocation(2**64 - 1, 2**40 + number, 2**34 + 44) for number in range(10)}
        for object_id, location in locations.items():
            index.put(object_id, location)

        with RepositoryLock(tmp_path) as lock:
            index.save_to(path, lock)
            restored = LocationIndex.load_from(path, lock)
            assert all(restored.get(object_id) == location for object_id, location in locations.items())

            damaged = bytearray(path.read_bytes())
            damaged[-33] ^= 1
            path.write_bytes(damaged)
            with pytest.raises(ValueError, match="checksum mismatch"):
                LocationIndex.load_from(path, lock)

    def test_checkpoint_requires_exclusive_lock_for_its_repository(self, tmp_path: Path) -> None:
        lock = RepositoryLock(tmp_path)
        index = LocationIndex()
        path = tmp_path / "locations"
        with pytest.raises(RuntimeError, match="lock is not held"):
            index.save_to(path, lock)
        with pytest.raises(RuntimeError, match="lock is not held"):
            LocationIndex.load_from(path, lock)

        with lock:
            with pytest.raises(BlockingIOError), RepositoryLock(tmp_path):
                pytest.fail("Acquired a second exclusive lock")
            with pytest.raises(ValueError, match="must name a repository file"):
                index.save_to(tmp_path.parent / "locations", lock)
            with pytest.raises(FileNotFoundError):
                LocationIndex.load_from(path, lock)

        with RepositoryLock(tmp_path) as reacquired:
            index.save_to(path, reacquired)
            assert LocationIndex.load_from(path, reacquired).get(bytes(32)) is None

    def test_save_skips_unchanged_indexes_and_duplicate_ids(self, tmp_path: Path) -> None:
        path = tmp_path / "locations"
        index = LocationIndex()
        object_id = b"A" * 32
        location = ObjectLocation(1, 14, 44)

        with RepositoryLock(tmp_path) as lock:
            assert index.save_to(path, lock) is True
            loaded = LocationIndex.load_from(path, lock)
            with patch("p8472backup.storage.file.index.NamedTemporaryFile") as create_file:
                assert index.save_to(path, lock) is False
                assert loaded.save_to(path, lock) is False
                create_file.assert_not_called()

            loaded.put(object_id, location)
            assert loaded.save_to(path, lock) is True
            loaded.put(object_id, ObjectLocation(2, 58, 100))
            with patch("p8472backup.storage.file.index.NamedTemporaryFile") as create_file:
                assert loaded.save_to(path, lock) is False
                create_file.assert_not_called()
            assert LocationIndex.load_from(path, lock).get(object_id) == location

        with pytest.raises(RuntimeError, match="lock is not held"):
            loaded.save_to(path, lock)

    def test_failed_directory_sync_keeps_pending_changes(self, tmp_path: Path) -> None:
        path = tmp_path / "locations"
        index = LocationIndex()
        with RepositoryLock(tmp_path) as lock:
            with patch("p8472backup.storage.file.index.os.fsync", side_effect=[None, OSError("sync failed")]), pytest.raises(OSError, match="sync failed"):
                index.save_to(path, lock)
            assert index.save_to(path, lock) is True
            assert index.save_to(path, lock) is False

    def test_failed_replace_keeps_previous_checkpoint(self, tmp_path: Path) -> None:
        path = tmp_path / "locations"
        index = LocationIndex()
        original_id = bytes(32)
        original = ObjectLocation(1, 14, 44)
        index.put(original_id, original)

        with RepositoryLock(tmp_path) as lock:
            index.save_to(path, lock)
            additional_id = b"a" * 32
            additional = ObjectLocation(2, 14, 44)
            index.put(additional_id, additional)
            with patch("p8472backup.storage.file.index.os.replace", side_effect=OSError("replace failed")), pytest.raises(OSError, match="replace failed"):
                index.save_to(path, lock)

            restored = LocationIndex.load_from(path, lock)
            assert restored.get(original_id) == original
            assert restored.get(additional_id) is None
            assert not list(tmp_path.glob(".location-index-*"))
            assert index.save_to(path, lock) is True
            assert LocationIndex.load_from(path, lock).get(additional_id) == additional
            assert index.save_to(path, lock) is False

    @pytest.mark.parametrize("constrained", (False, True))
    def test_mount_checkpoint_respects_memory_headroom(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, constrained: bool) -> None:
        monkeypatch.setattr("p8472backup.storage.file.index._RESIDENT_CHECKPOINT_BYTES", 0)
        path = tmp_path / "index"
        oid, location = bytes(32), ObjectLocation(1, PACK_HEADER_SIZE, OBJECT_HEADER_SIZE)
        with RepositoryLock(tmp_path) as lock, LocationIndex() as writable:
            writable.put(oid, location)
            writable.save_to(path, lock)
            with memory_budget_override.set((1 if constrained else 16) * 1024**2), operation_memory(reserve_io=False):
                with LocationIndex.load_from(path, lock, readonly=True, bucket_cache=IndexBucketCache()) as index:
                    with patch("p8472backup.storage.file.index.os.pread", wraps=os.pread) as pread:
                        assert index.get(oid) == location
                        assert pread.called == constrained

    def test_mount_scan_checks_catalogue_and_pack_records(self, tmp_path: Path) -> None:
        path = tmp_path / "1.pack"
        body = b"m" * 2048
        meta = Object(TYPE_METADATA, b"a" * 32, len(body))
        foreign = Object(TYPE_METADATA, b"b" * 32, len(body))
        Pack.write_to(path, ((obj, BytesIO(body)) for obj in (meta, foreign)))
        original = path.read_bytes()
        record = meta.to_header() + body
        with RepositoryLock(tmp_path) as lock, LocationIndex.rebuild_from_packs({1: path}, lock) as index:
            reader = SnapshotReader(meta.object_id, index, bytearray([1]), tmp_path, lock, tmp_path / "catalogue", Repository(tmp_path, uuid4(), {}))
            frame = bytearray()

            def scan(ids: bytes, remaining: int = 4096, limit: int = 4096) -> tuple[int, int] | None:
                packs: dict[int, tuple[BinaryIO, int, int]] = {}
                try:
                    return _index.scan_metadata(reader, ids, packs, frame, frame.clear, remaining, limit)
                finally:
                    for source, _, _ in packs.values():
                        source.close()

            assert scan(meta.object_id, remaining=1) == (0, 0)
            assert scan(meta.object_id, limit=1024) == (1, 0)
            assert not frame
            assert scan(meta.object_id) == (1, len(record))
            assert frame == record
            with pytest.raises(FileNotFoundError, match="catalogue"):
                scan(foreign.object_id)
            with pytest.raises(ValueError, match="buffers"):
                scan(meta.object_id[:-1])
            for position in (0, 2, 4, 36):
                damaged = bytearray(original)
                damaged[PACK_HEADER_SIZE + position] ^= 0x80
                path.write_bytes(damaged)
                with pytest.raises(ValueError, match="Invalid"):
                    scan(meta.object_id)
            path.write_bytes(original[: PACK_HEADER_SIZE + len(record) - 1])
            with pytest.raises(ValueError, match="Pack file length"):
                scan(meta.object_id)

    @pytest.mark.parametrize("resident", (False, True))
    def test_snapshot_index_handles_collisions_partial_pages_and_cached_buckets(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resident: bool) -> None:
        if not resident:
            monkeypatch.setattr("p8472backup.storage.file.index._RESIDENT_CHECKPOINT_BYTES", 0)
            monkeypatch.setattr("p8472backup.storage.file.index._MOUNT_CHECKPOINT_BYTES", 0)
        path = tmp_path / "index"
        cache = IndexBucketCache()
        # The same prefix sends every ID to the last bucket, forcing wraparound.
        ids = [b"\xff" * 4 + number.to_bytes(28, "big") for number in range(257)]
        with RepositoryLock(tmp_path) as lock, LocationIndex() as writable:
            for number, oid in enumerate(ids):
                writable.put(oid, ObjectLocation(number, 2**64 - 1, 100 + number))
            writable.save_to(path, lock)
            for _ in range(2):
                with LocationIndex.load_from(path, lock, readonly=True, bucket_cache=cache) as index:
                    assert index.checkpoint_checksum == writable.checkpoint_checksum
                    assert index.get(b"\xff" * 32) is None
                    for number in (0, 255, 256, 1):
                        assert index.record_number(ids[number]) == number
                        assert index.record_length(number) == 100 + number
                        assert index.get(ids[number]) == writable.get(ids[number])
                    with pytest.raises(RuntimeError, match="writable"):
                        index.put(ids[0], ObjectLocation(1, 2, 3))
                    with pytest.raises(RuntimeError, match="writable"):
                        index.relocate(ids[0], ObjectLocation(1, 2, 100))
                    with pytest.raises(RuntimeError, match="writable"):
                        index.discard_packs({1})
                    with pytest.raises(RuntimeError, match="writable"):
                        index.pack_entry_counts()
            assert cache.clear()

    def test_snapshot_index_verifies_the_same_open_checkpoint_on_page_fetch(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("p8472backup.storage.file.index._RESIDENT_CHECKPOINT_BYTES", 0)
        path = tmp_path / "index"
        oid = bytes(32)
        with RepositoryLock(tmp_path) as lock, LocationIndex() as writable:
            writable.put(oid, ObjectLocation(1, 2, 3))
            writable.save_to(path, lock)
            with LocationIndex.load_from(path, lock, readonly=True) as index:
                # The last record byte is immediately before the checkpoint digest.
                with path.open("r+b") as checkpoint:
                    checkpoint.seek(-33, 2)
                    checkpoint.write(b"\xff")
                with pytest.raises(ValueError, match="page changed"):
                    index.get(oid)
            with pytest.raises(ValueError, match="checksum mismatch"):
                LocationIndex.load_from(path, lock, readonly=True)

    @pytest.mark.parametrize("readonly", (False, True))
    def test_checkpoint_rejects_duplicate_ids_even_with_a_matching_checksum(self, tmp_path: Path, readonly: bool) -> None:
        path = tmp_path / "index"
        with RepositoryLock(tmp_path) as lock, LocationIndex() as index:
            index.put(b"a" * 32, ObjectLocation(1, 2, 3))
            index.put(b"b" * 32, ObjectLocation(4, 5, 6))
            index.save_to(path, lock)
            data = path.read_bytes()[:-32].replace(b"b" * 32, b"a" * 32)
            path.write_bytes(data + sha256(data).digest())
            with pytest.raises(ValueError, match="Duplicate object ID"):
                LocationIndex.load_from(path, lock, readonly=readonly)
