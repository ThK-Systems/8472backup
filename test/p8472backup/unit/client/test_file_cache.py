import os
import sqlite3
from contextlib import closing
from pathlib import Path
from stat import S_IMODE
from time import time_ns

import pytest

from p8472backup.client.file_cache import FileCache, FileStamp


def test_cache_publishes_only_confirmed_file_lists(tmp_path: Path) -> None:
    database = tmp_path / "cache" / "set.sqlite3"
    source = tmp_path / "source"
    stamp: FileStamp = (1, 2, 6, 3)
    chunks = [(b"a" * 32, 4), (b"b" * 32, 2)]

    with closing(FileCache(database)) as cache:
        cache.remember(source, stamp, chunks, read_content=False)
    assert not list(database.parent.iterdir())
    with closing(FileCache(database)) as cache:
        cache.remember(source, stamp, chunks, read_content=False)
        cache.publish()

    assert S_IMODE(database.parent.stat().st_mode) == 0o700
    assert S_IMODE(database.stat().st_mode) == 0o600
    with closing(sqlite3.connect(database)) as connection:
        connection.executescript(
            "CREATE TABLE previous (path BLOB PRIMARY KEY, stamp BLOB, chunks BLOB, checksum INTEGER) WITHOUT ROWID;"
            "INSERT INTO previous SELECT path, stamp, chunks, checksum FROM files;"
            "DROP TABLE files; ALTER TABLE previous RENAME TO files;"
        )
    with closing(FileCache(database)) as cache:
        assert cache.lookup(source, stamp, max_chunk_size=4) == chunks
        assert cache.lookup(source, stamp, max_chunk_size=3) is None
        for changed in ((2, 2, 6, 3), (1, 3, 6, 3), (1, 2, 7, 3), (1, 2, 6, 4)):
            assert cache.lookup(source, changed, max_chunk_size=4) is None


def test_unreadable_cache_is_replaced_after_success(tmp_path: Path) -> None:
    database = tmp_path / "cache" / "set.sqlite3"
    database.parent.mkdir(mode=0o700)
    database.write_bytes(b"not a cache")
    database.chmod(0o600)
    source = tmp_path / "source"
    stamp: FileStamp = (1, 2, 4, 3)
    chunks = [(b"a" * 32, 4)]
    with closing(FileCache(database)) as cache:
        assert cache.lookup(source, stamp, max_chunk_size=4) is None
        cache.remember(source, stamp, chunks, read_content=False)
        cache.publish()
    with closing(FileCache(database)) as cache:
        assert cache.lookup(source, stamp, max_chunk_size=4) == chunks


def test_recently_changed_files_are_skipped(tmp_path: Path) -> None:
    database = tmp_path / "cache" / "set.sqlite3"
    source = tmp_path / "source"
    stamp: FileStamp = (1, 2, 4, time_ns())
    older = tmp_path / "older"
    older_stamp: FileStamp = (1, 3, 4, 3)
    chunks = [(b"a" * 32, 4)]
    with closing(FileCache(database)) as cache:
        cache.remember(older, older_stamp, chunks, read_content=False)
        cache.remember(source, stamp, chunks, read_content=True)
        cache.publish()
    with closing(FileCache(database)) as cache:
        assert cache.lookup(source, stamp, max_chunk_size=4) is None
        assert cache.lookup(older, older_stamp, max_chunk_size=4) == chunks


def test_cache_omits_entries_at_or_after_newest_read_ctime(tmp_path: Path) -> None:
    database = tmp_path / "cache" / "set.sqlite3"
    chunks = [(b"a" * 32, 4)]
    entries = (
        (tmp_path / "latest-read", (1, 2, 4, 6), True),
        (tmp_path / "same-ctime", (1, 3, 4, 6), False),
        (tmp_path / "newer-hit", (1, 4, 4, 7), False),
        (tmp_path / "older-read", (1, 5, 4, 4), True),
        (tmp_path / "older-hit", (1, 6, 4, 5), False),
    )
    with closing(FileCache(database)) as cache:
        for path, stamp, read_content in entries:
            cache.remember(path, stamp, chunks, read_content=read_content)
        cache.publish()

    with closing(FileCache(database)) as cache:
        for path, stamp, _ in entries:
            assert cache.lookup(path, stamp, max_chunk_size=4) == (chunks if stamp[3] < 6 else None)


def test_disabled_cache_creates_no_cache_directory(tmp_path: Path) -> None:
    database = tmp_path / "cache" / "set.sqlite3"
    with closing(FileCache(database, enabled=False)) as cache:
        assert cache.directory is None
        cache.publish()
    assert not database.parent.exists()


def test_corrupt_chunk_list_is_a_cache_miss(tmp_path: Path) -> None:
    database = tmp_path / "cache" / "set.sqlite3"
    source = tmp_path / "file"
    stamp: FileStamp = (1, 2, 4, 3)
    with closing(FileCache(database)) as cache:
        cache.remember(source, stamp, [(b"a" * 32, 4)], read_content=False)
        cache.publish()
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("UPDATE files SET checksum = checksum + 1")
        connection.commit()
    with closing(FileCache(database)) as cache:
        assert cache.lookup(source, stamp, max_chunk_size=4) is None


@pytest.mark.parametrize("unsafe", ("directory", "file"))
def test_cache_requires_private_permissions(tmp_path: Path, unsafe: str) -> None:
    database = tmp_path / "cache" / "set.sqlite3"
    database.parent.mkdir(mode=0o700)
    database.touch(mode=0o600)
    path = database.parent if unsafe == "directory" else database
    path.chmod(0o755 if unsafe == "directory" else 0o644)
    with closing(FileCache(database)) as cache:
        assert cache.lookup(tmp_path / "source", (1, 2, 4, 3), max_chunk_size=4) is None
        if unsafe == "directory":
            assert cache.directory is None
            cache.publish()


def test_cache_write_error_discards_staged_entries(tmp_path: Path) -> None:
    database = tmp_path / "cache" / "set.sqlite3"
    with closing(FileCache(database)) as cache:
        assert cache._next is not None
        cache._next.execute("PRAGMA query_only = ON")
        cache.remember(tmp_path / "source", (1, 2, 4, 3), [(b"a" * 32, 4)], read_content=False)
        cache.publish()
    assert not list(database.parent.iterdir())


def test_failed_cache_publication_preserves_previous_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = tmp_path / "cache" / "set.sqlite3"
    with closing(FileCache(database)) as cache:
        cache.publish()
    previous = database.read_bytes()

    def failed_replace(*_args: object) -> None:
        raise OSError("cache volume unavailable")

    with closing(FileCache(database)) as cache:
        cache.remember(tmp_path / "source", (1, 2, 4, 3), [(b"a" * 32, 4)], read_content=False)
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", failed_replace)
            cache.publish()
    assert database.read_bytes() == previous
    assert list(database.parent.iterdir()) == [database]
