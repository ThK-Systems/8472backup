from collections.abc import Generator
from contextlib import closing
from io import BytesIO
from pathlib import Path
from typing import BinaryIO

import pytest

from p8472backup.archive.objects import HEADER_SIZE as OBJECT_HEADER_SIZE, TYPE_DATA, TYPE_SNAPSHOT, Object
from p8472backup.server.lock import RepositoryLock
from p8472backup.server.snapshot_writer import SnapshotWriter
from p8472backup.storage.file.index import LocationIndex, ObjectLocation
from p8472backup.storage.file.packs import HEADER_SIZE as PACK_HEADER_SIZE, Pack


def test_announced_objects_share_one_pack_stream_and_catalogue(tmp_path: Path) -> None:
    known = Object(TYPE_DATA, b"a" * 32, 1)
    missing = Object(TYPE_DATA, b"b" * 32, 1)
    root = Object(TYPE_SNAPSHOT, b"r" * 32, 1)

    with RepositoryLock(tmp_path) as lock, LocationIndex() as index:
        Pack.write_to(tmp_path / "1.pack", iter(((known, BytesIO(b"a")),)))
        index.put(known.object_id, ObjectLocation(1, PACK_HEADER_SIZE, OBJECT_HEADER_SIZE + known.length))
        writer = SnapshotWriter(index, lock, tmp_path)
        assert writer.announce_objects((known.object_id, missing.object_id, missing.object_id)) == (missing.object_id,)

        def records() -> Generator[tuple[Object, BinaryIO], None, None]:
            yield missing, BytesIO(b"b")
            # This body has been read, but the pack is still being written.
            assert index.get(missing.object_id) is None
            assert writer.announce_objects((missing.object_id,)) == ()
            yield root, BytesIO(b"r")

        with closing(writer.missing_records(records())) as pending:
            pack = Pack.write_to(tmp_path / "2.pack", pending)
        root_id, catalogue = writer.finish()

        assert pack.object_count == 2
        assert root_id == root.object_id
        assert catalogue.object_ids == {known.object_id, missing.object_id, root.object_id}
        with pytest.raises(RuntimeError, match="already complete"):
            writer.announce_objects((known.object_id,))


def test_snapshot_root_requires_all_announced_objects(tmp_path: Path) -> None:
    root = Object(TYPE_SNAPSHOT, b"r" * 32, 1)
    path = tmp_path / "1.pack"

    with RepositoryLock(tmp_path) as lock, LocationIndex() as index:
        writer = SnapshotWriter(index, lock, tmp_path)
        assert writer.announce_objects((b"a" * 32,)) == (b"a" * 32,)
        with closing(writer.missing_records(iter(((root, BytesIO(b"r")),)))) as pending, pytest.raises(ValueError, match="before all requested objects"):
            Pack.write_to(path, pending)
        with pytest.raises(ValueError, match="before the final snapshot root"):
            writer.finish()
    assert not path.exists()
