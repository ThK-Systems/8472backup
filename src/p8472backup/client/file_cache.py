"""Keep disposable chunk lists for unchanged source files."""

import os
import sqlite3
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from struct import Struct
from tempfile import NamedTemporaryFile
from time import time_ns
from uuid import UUID
from zlib import crc32

from p8472backup.archive.objects import OBJECT_ID_SIZE
from p8472backup.common.log import Log


_CHUNK = Struct(f"<{OBJECT_ID_SIZE}sI")
_RECENT_FILE_NS = 2_000_000_000

type FileStamp = tuple[int, int, int, int]
type FileChunks = list[tuple[bytes, int]]


def file_stamp(info: os.stat_result) -> FileStamp:
    """Identify a version of a file using its Linux filesystem attributes."""
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns


@dataclass(frozen=True, slots=True)
class CachedChunk:
    """Identify where to read a cached chunk if the server requests its body."""

    path: Path
    stamp: FileStamp
    offset: int
    size: int


class FileCache:
    """Read the last cache and publish a fresh one after a successful backup."""

    def __init__(self, path: Path, *, enabled: bool = True) -> None:
        self.path = path
        self.directory: Path | None = None
        self._previous: sqlite3.Connection | None = None
        self._next: sqlite3.Connection | None = None
        self._temporary: Path | None = None
        self._boot = b""
        self._cutoff = time_ns() - _RECENT_FILE_NS
        self._newest_read_ctime = 0

        if not enabled:
            with suppress(OSError):
                if S_ISDIR(path.parent.lstat().st_mode):
                    self.directory = path.parent
            return

        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory = path.parent.lstat()
            if not S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid() or directory.st_mode & 0o077:
                raise PermissionError(f"Expected a private cache directory owned by the client user: {path.parent}")
            self._boot = UUID(Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()).bytes
            with NamedTemporaryFile(dir=path.parent, prefix=".files-", delete=False) as file:
                self._temporary = Path(file.name)
            self._next = sqlite3.connect(self._temporary)
            self._next.execute("CREATE TABLE files (path BLOB PRIMARY KEY, stamp BLOB, chunks BLOB, checksum INTEGER, ctime_ns INTEGER) WITHOUT ROWID")
            self.directory = path.parent
        except (OSError, ValueError, sqlite3.Error) as error:
            Log.warning("Could not prepare backup file cache: %s", error)
            self.close()
            return

        try:
            previous = path.lstat()
            if not S_ISREG(previous.st_mode) or previous.st_uid != os.geteuid() or previous.st_mode & 0o077:
                raise PermissionError(f"Expected a private cache file owned by the client user: {path}")
            self._previous = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
        except FileNotFoundError:
            pass
        except (OSError, sqlite3.Error) as error:
            Log.warning("Could not open previous backup file cache: %s", error)

    def lookup(self, path: Path, stamp: FileStamp, *, max_chunk_size: int) -> FileChunks | None:
        """Return validated chunk references for a matching file version."""
        if self._previous is None or not 0 < stamp[3] < self._cutoff:
            return None
        filename = os.fsencode(path)
        version = self._boot + repr(stamp).encode("ascii")
        try:
            row = self._previous.execute("SELECT chunks, checksum FROM files WHERE path = ? AND stamp = ?", (filename, version)).fetchone()
        except sqlite3.Error as error:
            Log.warning("Ignoring unreadable backup file cache: %s", error)
            self._previous.close()
            self._previous = None
            return None
        if row is None:
            return None
        data, checksum = row
        if not isinstance(data, bytes) or len(data) % _CHUNK.size or checksum != crc32(data, crc32(filename, crc32(version))):
            return None
        chunks = [(object_id, size) for object_id, size in _CHUNK.iter_unpack(data)]
        if any(not 0 < size <= max_chunk_size for _, size in chunks) or sum(size for _, size in chunks) != stamp[2]:
            return None
        return chunks

    def remember(self, path: Path, stamp: FileStamp, chunks: FileChunks, *, read_content: bool) -> None:
        """Stage a chunk list for a file whose change time has settled."""
        if self._next is None:
            return
        ctime_ns = stamp[3]
        if read_content:
            self._newest_read_ctime = max(self._newest_read_ctime, ctime_ns)
        if not 0 < ctime_ns < self._cutoff:
            return
        filename = os.fsencode(path)
        version = self._boot + repr(stamp).encode("ascii")
        data = b"".join(_CHUNK.pack(object_id, size) for object_id, size in chunks)
        checksum = crc32(data, crc32(filename, crc32(version)))
        try:
            self._next.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?)", (filename, version, data, checksum, ctime_ns))
        except sqlite3.Error as error:
            Log.warning("Could not write backup file cache: %s", error)
            self.close()

    def publish(self) -> None:
        """Replace the previous cache once the server confirms the snapshot."""
        if self._next is None or self._temporary is None:
            return
        try:
            if 0 < self._newest_read_ctime < self._cutoff:
                # Read files at the newest timestamp again to cover coarse filesystem clocks.
                self._next.execute("DELETE FROM files WHERE ctime_ns >= ?", (self._newest_read_ctime,))
            self._next.commit()
            self._next.close()
            self._next = None
            os.replace(self._temporary, self.path)
            self._temporary = None
        except (OSError, sqlite3.Error) as error:
            Log.warning("Could not publish backup file cache: %s", error)

    def close(self) -> None:
        """Close both databases and remove the staged cache."""
        if self._previous is not None:
            with suppress(sqlite3.Error):
                self._previous.close()
            self._previous = None
        if self._next is not None:
            with suppress(sqlite3.Error):
                self._next.close()
            self._next = None
        if self._temporary is not None:
            try:
                self._temporary.unlink(missing_ok=True)
                self._temporary = None
            except OSError as error:
                Log.warning("Could not remove temporary backup file cache: %s", error)
