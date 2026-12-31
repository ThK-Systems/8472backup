"""Browse authenticated snapshots in a read-only Linux filesystem."""

from __future__ import annotations

import asyncio
import errno
import os
import signal
import sqlite3
import stat
import sys
from array import array
from bisect import bisect_right
from collections import OrderedDict, deque
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import batched, chain, count, islice
from json import loads
from pathlib import Path, PurePosixPath
from posixpath import commonpath
from selectors import EVENT_READ, DefaultSelector
from tempfile import TemporaryFile
from typing import TYPE_CHECKING, BinaryIO, Never, cast
from uuid import UUID

import pyfuse3  # type: ignore[import-not-found, unused-ignore]
import pyfuse3.asyncio  # type: ignore[import-not-found, unused-ignore]

from p8472backup.archive.datacontent import DataContent
from p8472backup.archive.metacontent import MetaContent
from p8472backup.archive.objects import ENCRYPTED_BODY_OVERHEAD, HEADER_SIZE, MAX_OBJECT_BODY_SIZE, TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT, Object, ObjectId
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client import _offsets
from p8472backup.client._attributes import set_attributes
from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.config import client_rss_headroom, find_client_config, read_client_config
from p8472backup.client.connection import ClientConnection
from p8472backup.client.encryption import ReadSession
from p8472backup.client.file_metadata import decode_xattrs
from p8472backup.client.restore_operations import archive_path, decode_metadata_batch, decode_object_batch, decode_snapshot_object, metadata_path, small_file_chunk
from p8472backup.client.state import ClientState, locked_client_state
from p8472backup.common.error import ServerBusyError
from p8472backup.common.log import Log
from p8472backup.protocol.header import (
    MAX_DATA_BATCH_BYTES,
    MAX_LIST_BYTES,
    MAX_METADATA_BATCH_BYTES,
    MAX_METADATA_BATCH_IDS,
    MAX_MOUNT_BATCH_IDS,
    MAX_MOUNT_CHUNK_BYTES,
    MAX_MOUNT_CHUNKS,
    MAX_MOUNT_FRAME_BYTES,
    MAX_MOUNT_SCAN_BYTES,
    MAX_MOUNT_SCAN_RECORDS,
    MOUNT_CURSOR_BYTES,
    MOUNT_READ_FAILED,
    MOUNT_REPOSITORY_BUSY,
    MOUNT_SNAPSHOT_UNAVAILABLE,
    Action,
    MountSubAction,
)


if TYPE_CHECKING:
    from p8472backup.client.encryption import ArchiveContent

type _Snapshot = tuple[UUID, UUID]
type _MountLink = tuple[_Snapshot, str, str, tuple[ObjectId, ...], int | None]

_RECORD_LIMIT = HEADER_SIZE + MAX_OBJECT_BODY_SIZE
_CACHE_LIMIT = 16 * 1024**2
_CHUNK_OVERHEAD = 256  # Include the cache key and ordered dictionary entry for tiny files.
_COMPACT_THRESHOLD = 64
_SCAN_THRESHOLD = 128
_OFFSET_BYTES = 16 * 1024**2
_COPY_WINDOW = 256
_LISTED_FILES = 2048
_WORKSPACE = 16 * 1024**2
# Upper 32 bits identify the directory, lower 32 bits the archived file position.
_FILE_BASE = 1 << 32
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _scan_records(frame: bytes) -> Iterator[tuple[ObjectId, bytes]]:
    """Index complete encrypted records. Authenticate each on use."""
    offset = 0
    while offset < len(frame):
        obj = Object.from_header(frame[offset : offset + HEADER_SIZE])
        end = offset + HEADER_SIZE + obj.length
        if obj.object_type != TYPE_METADATA or obj.length < ENCRYPTED_BODY_OVERHEAD or end > len(frame):
            raise ValueError("Invalid mount metadata record")
        yield obj.object_id, frame[offset:end]
        offset = end


@dataclass(slots=True)
class _Entry:
    """Describe a virtual directory or an authenticated archive entry."""

    snapshot: _Snapshot | None = None
    metadata: MetaContent | None = None
    children: dict[bytes, _Entry] = field(default_factory=dict[bytes, "_Entry"])
    mtime_ns: int = 0
    directory_id: ObjectId | None = None


@dataclass(slots=True)
class _Inode:
    """Keep the live kernel references and discovered file chunk boundaries."""

    number: int
    name: bytes
    parent: _Inode | None
    entry: _Entry
    attributes: pyfuse3.EntryAttributes
    scope: _Snapshot | None
    references: int = 0
    children: dict[bytes, _Inode] = field(default_factory=dict[bytes, "_Inode"])
    chunk_ends: array[int] = field(default_factory=lambda: array("Q"))
    listed_chunks: tuple[tuple[ObjectId, int], ...] = ()
    file_lookups: array[int] | None = None
    hardlink: _MountLink | None = None
    aliases: list[tuple[_Inode, bytes]] | None = None
    archive_path: tuple[tuple[bytes, _Entry], ...] = ()


def _mount_tree(data: bytes, *, name: str | None, snapshot_id: UUID | None) -> _Entry:
    """Build the set and snapshot directories from the server's published listing."""
    if name == "":
        raise ValueError("Empty backup set name")

    listing: object = loads(data)
    if not isinstance(listing, list):
        raise ValueError("Invalid mount listing")
    root = _Entry()
    chosen: _Entry | None = None
    seen_names: set[str] = set()
    seen_sets: set[UUID] = set()
    seen_snapshots: set[UUID] = set()
    for raw_row in cast("list[object]", listing):
        if not isinstance(raw_row, list):
            raise ValueError("Invalid mount listing row")
        row = cast("list[object]", raw_row)
        if len(row) != 3:
            raise ValueError("Invalid mount listing row")
        raw_id, set_name, snapshots = row
        if not isinstance(raw_id, str) or not isinstance(set_name, str) or not set_name.isprintable() or not isinstance(snapshots, list):
            raise ValueError("Invalid backup set in mount listing")
        set_id = UUID(raw_id)
        if set_id in seen_sets or set_name in seen_names:
            raise ValueError("Duplicate backup set in mount listing")
        seen_sets.add(set_id)
        seen_names.add(set_name)
        timestamps: dict[bytes, dict[bytes, _Entry]] = {}
        for raw_snapshot in cast("list[object]", snapshots):
            if not isinstance(raw_snapshot, list) or len(cast("list[object]", raw_snapshot)) != 2:
                raise ValueError("Invalid snapshot in mount listing")
            raw_snapshot_id, raw_timestamp = cast("list[object]", raw_snapshot)
            if not isinstance(raw_snapshot_id, str) or not isinstance(raw_timestamp, str):
                raise ValueError("Invalid snapshot in mount listing")
            published_id = UUID(raw_snapshot_id)
            if published_id in seen_snapshots:
                raise ValueError("Duplicate snapshot in mount listing")
            seen_snapshots.add(published_id)
            committed_at = datetime.fromisoformat(raw_timestamp)
            if committed_at.utcoffset() != timedelta(0):
                raise ValueError("Invalid snapshot timestamp in mount listing")
            mtime_ns = ((committed_at - _EPOCH) // timedelta(microseconds=1)) * 1000
            entry = _Entry(snapshot=(set_id, published_id), mtime_ns=mtime_ns)
            timestamp = f"{committed_at:%Y-%m-%d-%H%M%S}".encode("ascii")
            timestamps.setdefault(timestamp, {})[published_id.hex.encode("ascii")] = entry
            if published_id == snapshot_id and (name is None or set_name == name):
                chosen = entry
        if snapshot_id is not None or (name is not None and set_name != name):
            continue
        entries: dict[bytes, _Entry] = {}
        for timestamp, group in timestamps.items():
            if len(group) == 1:
                entries[timestamp] = next(iter(group.values()))
                continue
            suffix_length = 8
            while len({identity[:suffix_length] for identity in group}) < len(group):
                suffix_length += 1
            entries.update((timestamp + b"_" + identity[:suffix_length], entry) for identity, entry in group.items())
        if name is not None:
            root.children = entries
            continue
        component = os.fsencode(set_name)
        if component in (b".", b"..") or b"/" in component or len(component) > 255:
            raise ValueError(f"Set name cannot be a directory entry: {set_name!r}. Select it with --set.")
        root.children[component] = _Entry(children=entries, mtime_ns=max((entry.mtime_ns for entry in entries.values()), default=0))

    if name is not None and name not in seen_names:
        raise ValueError(f"Unknown backup set: {name}")
    if snapshot_id is None:
        root.mtime_ns = max((entry.mtime_ns for entry in root.children.values()), default=0)
        return root
    if chosen is None:
        raise ValueError(f"Snapshot is not published in the selected backup sets: {snapshot_id}")
    return chosen


@contextmanager
def _filesystem_errors() -> Generator[None]:
    """Translate archive and transport errors to the FUSE callback contract."""
    try:
        yield
    except OSError as error:
        if error.errno in (errno.ESTALE, errno.EAGAIN):
            raise pyfuse3.FUSEError(error.errno) from None
        Log.error("Mount read failed: %s", error)
        raise pyfuse3.FUSEError(errno.EIO) from None
    except (ValueError, OverflowError) as error:
        Log.error("Mount read failed: %s", error)
        raise pyfuse3.FUSEError(errno.EIO) from None


def _attributes(inode: int, entry: _Entry) -> pyfuse3.EntryAttributes:
    """Translate archived stat fields or describe a virtual directory."""
    attributes: pyfuse3.EntryAttributes = pyfuse3.EntryAttributes()
    attributes.st_ino = inode
    attributes.attr_timeout = attributes.entry_timeout = 30
    if entry.metadata is None:
        attributes.st_mode = stat.S_IFDIR | 0o500
        attributes.st_nlink = 1
        attributes.st_uid = os.geteuid()
        attributes.st_gid = os.getegid()
        attributes.st_mtime_ns = entry.mtime_ns
    else:
        symlink_size = len(_symlink_target(entry.metadata)) if entry.metadata.metadata["type"] == "symlink" else 0
        set_attributes(attributes, entry.metadata, symlink_size)
    return attributes


def _symlink_target(metadata: MetaContent) -> bytes:
    """Decode a stored symlink target without changing its filename bytes."""
    target = os.fsencode(metadata_path(metadata, "target_b64"))
    if not target or b"\0" in target:
        raise ValueError("Invalid archived symlink target")
    return target


class _MountOperations(pyfuse3.Operations):  # type: ignore[misc, unused-ignore]
    """Resolve snapshot paths and serve reads with one ordered SSH stream."""

    def __init__(
        self, tree: _Entry, connection: ClientConnection, state: ClientState, cache_limit: int, on_ready: Callable[[], None] | None = None, *, absolute_path: bool = False, config: dict[str, dict[str, object]] | None = None
    ) -> None:
        self._connection = connection
        self._state = state
        self._session: ReadSession | None = None
        self._session_domain: UUID | None = None
        self._verified_root: _Snapshot | None = None
        self._unpublished: set[_Snapshot] = set()
        self._disconnected = False
        self._chunks: OrderedDict[tuple[_Snapshot, ObjectId], bytes] = OrderedDict()
        self._cached_bytes = 0
        self._cache_limit = cache_limit
        self._config = config or {}
        self._hot: OrderedDict[ObjectId, tuple[MetaContent, int]] = OrderedDict()
        self._hot_bytes = 0
        self._hot_limit = 0
        self._until_rss_check = 0
        self._listed = 0
        self._read_until = 0
        self._scan_directory: int | None = None
        self._copy_position: tuple[int, int, int] | None = None
        self._slots = array("Q")
        self._offset_file: BinaryIO | None = None
        self._cursor: int | None = 0
        self._spill: sqlite3.Connection | None = None
        self._last_listing: tuple[int, tuple[bytes, ...]] = (0, ())
        self._groups: OrderedDict[int, tuple[tuple[ObjectId, int], ...]] = OrderedDict()
        self._last_small_read: tuple[_Snapshot, int] | None = None
        self._on_ready = on_ready
        self._absolute_path = absolute_path
        self._next_inode = count(pyfuse3.ROOT_INODE + 1)
        self.root = _Inode(pyfuse3.ROOT_INODE, b"", None, tree, _attributes(pyfuse3.ROOT_INODE, tree), tree.snapshot, references=1)
        self._inodes = {self.root.number: self.root}
        self._hardlinks: dict[_MountLink, _Inode] = {}

    def init(self) -> None:
        """Report readiness after processing the kernel's FUSE initialization."""
        if self._on_ready is not None:
            asyncio.get_running_loop().call_soon(self._on_ready)

    async def _request(self, operation: MountSubAction, scope: _Snapshot, limit: int, *ids: ObjectId) -> bytes:
        """Read the matching reply and retire the connection if framing was interrupted."""
        if scope in self._unpublished:
            raise OSError(errno.ESTALE, MOUNT_SNAPSHOT_UNAVAILABLE)
        if self._disconnected:
            raise OSError("Mount connection is closed. Mount the snapshots again.")
        payload = scope[0].bytes + scope[1].bytes + b"".join(ids)
        try:
            if operation == MountSubAction.METADATA_SCAN:
                request = await self._connection.send_request(Action.MOUNT, payload=payload, sub_action=operation)
                total = 0
                while True:
                    frame = await self._connection.read_response(request, limit, timeout=60)
                    if len(frame) == MOUNT_CURSOR_BYTES:
                        return frame if self._offset_file is not None or self._spill is not None else bytes(MOUNT_CURSOR_BYTES)
                    total += len(frame)
                    if not frame or total > MAX_MOUNT_SCAN_BYTES:
                        raise ValueError("Invalid mount scan size")
                    if self._offset_file is not None or self._spill is not None:
                        try:
                            self._cache_frame(frame)
                        except (OSError, sqlite3.Error) as error:
                            # Keep consuming the framed reply before resuming demand reads.
                            self._disable_scan(error)
            return await self._connection.request(Action.MOUNT, limit, payload=payload, sub_action=operation, timeout=60)
        except ValueError as error:
            if str(error) == MOUNT_SNAPSHOT_UNAVAILABLE:
                self._unpublished.add(scope)
                raise OSError(errno.ESTALE, MOUNT_SNAPSHOT_UNAVAILABLE) from None
            if str(error) == MOUNT_REPOSITORY_BUSY:
                raise OSError(errno.EAGAIN, MOUNT_REPOSITORY_BUSY) from None
            if str(error) != MOUNT_READ_FAILED:
                self._disconnected = True
            raise
        except (OSError, asyncio.IncompleteReadError, SystemExit) as error:
            self._disconnected = True
            raise OSError("Mount connection interrupted. Mount the snapshots again.") from error

    async def _root(self, scope: _Snapshot) -> tuple[SnapshotRootContent, ReadSession]:
        """Select the set's key domain and authenticate its snapshot root."""
        payload = await self._request(MountSubAction.ROOT, scope, _RECORD_LIMIT)
        domain = self._state.key_id_for_set(scope[0])
        if self._session is None or domain != self._session_domain:
            try:
                key = await BackupOperations.unlock_key(self._state, scope[0], connection=self._connection)
            except ServerBusyError:
                raise
            except (OSError, asyncio.IncompleteReadError, SystemExit) as error:
                self._disconnected = True
                raise OSError("Mount could not retrieve the key domain") from error
            self._session = ReadSession(key, client_id=self._state.client_id, key_id=domain)
            self._session_domain = domain
            self._verified_root = None
        root = cast("SnapshotRootContent", decode_snapshot_object(payload, None, TYPE_SNAPSHOT, session=self._session))
        if self._verified_root != scope:
            self.close_cache()
            self._listed = 0
            self._cursor = 0
        self._verified_root = scope
        return root, self._session

    async def _snapshot_session(self, scope: _Snapshot) -> ReadSession:
        """Use the ID hash authenticated by this snapshot's root."""
        if self._verified_root == scope and self._session is not None:
            return self._session
        _, session = await self._root(scope)
        return session

    async def _object(self, scope: _Snapshot, object_id: ObjectId, kind: int) -> ArchiveContent:
        """Verify an object against its authenticated reference in this snapshot."""
        session = await self._snapshot_session(scope)
        payload = await self._request(MountSubAction.OBJECT, scope, _RECORD_LIMIT, object_id)
        return decode_snapshot_object(payload, object_id, kind, session=session)

    def close_cache(self) -> None:
        """Discard the last snapshot's plaintext and anonymous encrypted cache."""
        self._hot.clear()
        self._hot_bytes = 0
        self._until_rss_check = 0
        self._last_listing = (0, ())
        self._groups.clear()
        self._last_small_read = None
        self._read_until = 0
        self._scan_directory = self._copy_position = None
        self._slots = array("Q")
        if self._offset_file is not None:
            self._offset_file.close()
            self._offset_file = None
        if self._spill is not None:
            self._spill.close()
            self._spill = None

    def _disable_scan(self, error: Exception) -> None:
        Log.warning("Mount metadata scan disabled: %s", error)
        self.close_cache()
        self._cursor = None

    def _open_spill(self) -> sqlite3.Connection:
        # Only opaque IDs and the original encrypted bytes may reach disk.
        self._spill = sqlite3.connect("")
        self._spill.execute("CREATE TABLE metadata (id BLOB PRIMARY KEY, record BLOB NOT NULL) WITHOUT ROWID")
        return self._spill

    def _cache_frame(self, frame: bytes) -> None:
        """Append one encrypted frame, switching to SQLite when the fixed table fills."""
        if self._spill is None and self._offset_file is not None:
            offset = self._offset_file.tell()
            if self._offset_file.write(frame) != len(frame):
                raise OSError("Short write to mount metadata cache")
            if _offsets.index_frame(self._slots, frame, offset):
                return
        spill = self._spill or self._open_spill()
        spill.executemany("INSERT OR REPLACE INTO metadata VALUES (?, ?)", _scan_records(frame))

    async def _scan(self, scope: _Snapshot) -> None:
        """Fetch one bounded catalogue section when walking directories."""
        if self._cursor is None or self._listed < _SCAN_THRESHOLD:
            return
        # A copy can defer the first section, but must not stall a scan already in progress.
        if self._cursor == 0 and self._listed < self._read_until:
            return
        room = client_rss_headroom(self._config)
        if room < 4 * MAX_MOUNT_FRAME_BYTES:
            return
        if self._offset_file is None and self._spill is None:
            if room >= _WORKSPACE + _OFFSET_BYTES + 2 * MAX_MOUNT_FRAME_BYTES:
                try:
                    self._offset_file = TemporaryFile(buffering=0)
                    self._slots = array("Q", [0]) * (_OFFSET_BYTES // 8)
                except (MemoryError, OSError) as error:
                    Log.warning("Using SQLite for mount metadata: %s", error)
                    if self._offset_file is not None:
                        self._offset_file.close()
                        self._offset_file = None
            if self._offset_file is None:
                try:
                    self._open_spill()
                except sqlite3.Error as error:
                    self._disable_scan(error)
                    return
        start = self._cursor
        try:
            reply = await self._request(MountSubAction.METADATA_SCAN, scope, MAX_MOUNT_FRAME_BYTES, start.to_bytes(MOUNT_CURSOR_BYTES))
        except ValueError as error:
            if str(error) != MOUNT_READ_FAILED:
                raise
            self._disable_scan(error)
            return
        cursor = int.from_bytes(reply)
        if cursor and not start < cursor <= start + MAX_MOUNT_SCAN_RECORDS:
            raise ValueError("Invalid mount scan cursor")
        self._cursor = cursor or None

    def _cached_metadata(self, object_id: ObjectId, session: ReadSession) -> MetaContent | None:
        if (cached := self._hot.get(object_id)) is not None:
            self._hot.move_to_end(object_id)
            return cached[0]
        if self._offset_file is not None:
            try:
                raw = _offsets.lookup(self._slots, self._offset_file.fileno(), object_id)
            except OSError as error:
                self._disable_scan(error)
            else:
                if raw is not None:
                    return cast("MetaContent", decode_snapshot_object(raw, object_id, TYPE_METADATA, session=session))
        if self._spill is not None:
            try:
                row = self._spill.execute("SELECT record FROM metadata WHERE id = ?", (object_id,)).fetchone()
            except sqlite3.Error as error:
                self._disable_scan(error)
            else:
                if row is not None:
                    # The expected ID comes from the authenticated parent, never from the cache.
                    return cast("MetaContent", decode_snapshot_object(row[0], object_id, TYPE_METADATA, session=session))
        return None

    async def _metadata(self, scope: _Snapshot | None, ids: tuple[ObjectId, ...], *, listing: int | None = None) -> dict[ObjectId, MetaContent]:
        """Reuse authenticated entries and only request missing references."""
        if scope is None or not ids:
            return {}
        session = await self._snapshot_session(scope)
        result = {oid: entry for oid in ids if (entry := self._cached_metadata(oid, session)) is not None}
        if listing is not None and len(result) < len(ids) and self._cursor is not None:
            # A single directory can span many FUSE replies. Advance at most
            # one section when another directory needs uncached metadata.
            previous = self._scan_directory
            self._scan_directory = listing
            if previous is not None and previous != listing:
                await self._scan(scope)
                for oid in ids:
                    if oid not in result and (entry := self._cached_metadata(oid, session)) is not None:
                        result[oid] = entry
        missing = tuple(oid for oid in ids if oid not in result)
        if len(missing) > 1:
            records = await self._request(MountSubAction.METADATA_BATCH, scope, MAX_METADATA_BATCH_BYTES, *missing)
            result.update(zip(missing, decode_metadata_batch(records, missing, session), strict=False))
        elif missing:
            oid = missing[0]
            result[oid] = cast("MetaContent", await self._object(scope, oid, TYPE_METADATA))
        # Leave room for the chunk cache, decryption and the next scan frame.
        self._until_rss_check -= len(ids)
        if self._until_rss_check <= 0:
            self._until_rss_check = 256
            free = client_rss_headroom(self._config) - _WORKSPACE - (self._cache_limit - self._cached_bytes)
            # A scan can evict decoded entries to the encrypted cache. Preserve
            # enough headroom to read a large file immediately after a full walk.
            self._hot_limit = max(0, self._hot_bytes + free)
            if self._offset_file is not None or self._spill is not None:
                self._hot_limit = min(self._hot_limit, _CACHE_LIMIT)
        for oid, entry in result.items():
            if oid not in self._hot:
                cost = 3200 + 256 * len(entry.children) + 128 * len(entry.chunk_ids) + len(entry.padding)
                if cost <= self._hot_limit:
                    self._hot[oid] = (entry, cost)
                    self._hot_bytes += cost
        while self._hot_bytes > self._hot_limit:
            self._hot_bytes -= self._hot.popitem(last=False)[1][1]
        return result

    async def load_roots(self, node: _Inode) -> None:
        """Load the selected snapshot's roots and create any missing ancestors."""
        scope = node.entry.snapshot
        if scope is None:
            return
        root, _ = await self._root(scope)
        tree = _Entry(mtime_ns=node.entry.mtime_ns)
        base: PurePosixPath | None = None
        for ids in batched(root.metadata_ids, MAX_METADATA_BATCH_IDS):
            cached = await self._metadata(scope, ids) if len(ids) > 1 else {}
            for object_id in ids:
                metadata = cached.get(object_id)
                if metadata is None:
                    metadata = cast("MetaContent", await self._object(scope, object_id, TYPE_METADATA))
                path = archive_path(metadata_path(metadata, "path_b64") or "/")
                if not self._absolute_path:
                    base = path.parent if base is None else PurePosixPath(commonpath((base, path.parent)))
                entry = tree
                for part in path.parts[1:]:
                    component = os.fsencode(part)
                    if len(component) > 255:
                        raise ValueError("Invalid archived source root name")
                    entry = entry.children.setdefault(component, _Entry(mtime_ns=tree.mtime_ns))
                if entry.metadata is not None:
                    raise ValueError("Duplicate archived source root")
                entry.metadata = metadata
        if tree.metadata is not None and tree.metadata.metadata["type"] != "directory":
            raise ValueError("The archived filesystem root must be a directory")
        if base is not None and base.parts[1:]:
            archive_path_entries = [(b"", tree)]
            for part in base.parts[1:]:
                component = os.fsencode(part)
                tree = tree.children[component]
                archive_path_entries.append((component, tree))
            node.archive_path = tuple(archive_path_entries)
        node.entry = tree
        if tree.metadata is not None:
            node.attributes = _attributes(node.number, tree)

    def _inode(self, number: int) -> _Inode:
        """Resolve a live kernel inode."""
        if (node := self._inodes.get(number)) is None:
            raise pyfuse3.FUSEError(errno.ESTALE)
        return node

    async def _directory_metadata(self, entry: _Entry, scope: _Snapshot | None) -> MetaContent | None:
        """Reload a directory released after enumeration using its authenticated ID."""
        if entry.metadata is None and entry.directory_id is not None:
            oid = entry.directory_id
            return (await self._metadata(scope, (oid,)))[oid]
        return entry.metadata

    def _names(self, node: _Inode, metadata: MetaContent) -> tuple[bytes, ...]:
        """Keep one ordered listing for resumed reads and file inode resolution."""
        if self._last_listing[0] != node.number:
            self._last_listing = (node.number, tuple(metadata.children))
        return self._last_listing[1]

    async def _resolve(self, number: int) -> _Inode:
        """Reconstruct a listed regular file from its parent and immutable ordinal."""
        if number in self._inodes:
            return self._inodes[number]
        directory, position = divmod(number, _FILE_BASE)
        parent = self._inode(directory)
        counts = parent.file_lookups
        if counts is None or position >= len(counts) or not counts[position]:
            raise pyfuse3.FUSEError(errno.ESTALE)
        metadata = await self._directory_metadata(parent.entry, parent.scope)
        if metadata is None:
            raise pyfuse3.FUSEError(errno.ESTALE)
        name = self._names(parent, metadata)[position]
        return await self._child(parent, name, position=position)

    async def _child_entry(self, parent: _Entry, scope: _Snapshot | None, name: bytes, prefetched: dict[ObjectId, MetaContent] | None = None) -> _Entry | None:
        """Resolve an archived child, including explicitly selected source roots."""
        overlay = parent.children.get(name)
        directory = await self._directory_metadata(parent, scope)
        object_id = directory.children.get(name) if directory is not None else None
        if object_id is not None and (overlay is None or overlay.metadata is None):
            if scope is None:
                raise ValueError("Archived entry is missing its snapshot")
            if prefetched is None:
                prefetched = await self._metadata(scope, (object_id,))
            metadata = prefetched.get(object_id)
            if metadata is None:
                metadata = cast("MetaContent", await self._object(scope, object_id, TYPE_METADATA))
            directory_id = object_id if metadata.children and overlay is None else None
            return _Entry(metadata=metadata, children=overlay.children if overlay is not None else {}, directory_id=directory_id)
        return overlay

    async def _child(self, parent: _Inode, name: bytes, prefetched: dict[ObjectId, MetaContent] | None = None, *, position: int | None = None) -> _Inode:
        """Return the kernel inode for a named child."""
        if (child := parent.children.get(name)) is not None:
            return child
        entry = await self._child_entry(parent.entry, parent.scope, name, prefetched)
        if entry is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        scope = entry.snapshot or parent.scope
        hardlink = None
        if entry.metadata is not None and (identity := entry.metadata.metadata.get("hardlink")) is not None:
            kind = str(entry.metadata.metadata["type"])
            if not isinstance(identity, str) or not identity or scope is None or kind == "directory":
                raise ValueError("Invalid archived hardlink")
            # A rewritten relative symlink depends on the directory that contains it.
            hardlink = (scope, identity, kind, entry.metadata.chunk_ids, parent.number if kind == "symlink" else None)
            if (linked := self._hardlinks.get(hardlink)) is not None:
                parent.children[name] = linked
                parent.references += 1
                if linked.aliases is None:
                    linked.aliases = []
                linked.aliases.append((parent, name))
                return linked
        if parent.file_lookups is not None and hardlink is None and entry.metadata is not None and entry.metadata.metadata["type"] == "file":
            if position is None:
                directory = await self._directory_metadata(parent.entry, scope)
                if directory is None:
                    raise pyfuse3.FUSEError(errno.ESTALE)
                position = self._names(parent, directory).index(name)
            number = parent.number * _FILE_BASE + position
            return _Inode(number, name, parent, entry, _attributes(number, entry), scope, listed_chunks=self._groups.get(number, ()))
        number = next(self._next_inode)
        attributes = _attributes(number, entry)
        if entry.children and not stat.S_ISDIR(attributes.st_mode):
            raise ValueError("An archived source root has a non-directory ancestor")
        child = _Inode(number, name, parent, entry, attributes, scope, hardlink=hardlink)
        self._inodes[number] = parent.children[name] = child
        if hardlink is not None:
            self._hardlinks[hardlink] = child
        parent.references += 1
        return child

    def _retain(self, node: _Inode) -> None:
        """Count kernel lookups without retaining a Python inode for every listed file."""
        parent = node.parent
        if node.number >= _FILE_BASE and parent is not None and parent.file_lookups is not None:
            index = node.number % _FILE_BASE
            if not parent.file_lookups[index]:
                parent.references += 1
            parent.file_lookups[index] += 1
        else:
            node.references += 1

    def _drop_reference(self, node: _Inode, count: int) -> None:
        """Release forgotten inodes after both the kernel and their children let go."""
        node.references -= count
        while node.references == 0 and node.parent is not None:
            parent = node.parent
            del self._inodes[node.number]
            del parent.children[node.name]
            if node.hardlink is not None:
                del self._hardlinks[node.hardlink]
            if node.aliases is not None:
                for alias_parent, name in node.aliases:
                    del alias_parent.children[name]
                    self._drop_reference(alias_parent, 1)
            parent.references -= 1
            node = parent

    async def lookup(self, parent_inode: int, name: bytes, ctx: pyfuse3.RequestContext) -> pyfuse3.EntryAttributes:  # noqa: ARG002
        """Resolve a name and retain the inode for the kernel."""
        with _filesystem_errors():
            parent = await self._resolve(parent_inode)
            if not stat.S_ISDIR(parent.attributes.st_mode):
                raise pyfuse3.FUSEError(errno.ENOTDIR)
            if name == b".":
                node = parent
            elif name == b"..":
                node = parent.parent or parent
            else:
                await self.load_roots(parent)
                node = await self._child(parent, name)
        self._retain(node)
        return node.attributes

    async def forget(self, inode_list: Sequence[tuple[int, int]]) -> None:
        """Release kernel lookup references."""
        for inode, lookups in inode_list:
            if inode >= _FILE_BASE:
                directory, position = divmod(inode, _FILE_BASE)
                parent = self._inodes.get(directory)
                if parent is not None and (counts := parent.file_lookups) is not None and position < len(counts) and counts[position]:
                    counts[position] -= lookups
                    if not counts[position]:
                        self._drop_reference(parent, 1)
            elif (node := self._inodes.get(inode)) is not None:
                self._drop_reference(node, lookups)

    async def getattr(self, inode: int, ctx: pyfuse3.RequestContext) -> pyfuse3.EntryAttributes:  # noqa: ARG002
        """Return the attributes associated with this inode."""
        with _filesystem_errors():
            return (await self._resolve(inode)).attributes

    async def listxattr(self, inode: int, ctx: pyfuse3.RequestContext) -> Sequence[bytes]:  # noqa: ARG002
        """List the archived xattrs, including POSIX ACLs."""
        with _filesystem_errors():
            node = await self._resolve(inode)
            entry = await self._directory_metadata(node.entry, node.scope)
            return list(decode_xattrs(entry.metadata)) if entry is not None else []

    async def getxattr(self, inode: int, name: bytes, ctx: pyfuse3.RequestContext) -> bytes:  # noqa: ARG002
        """Read an extended attribute from the already loaded entry."""
        with _filesystem_errors():
            node = await self._resolve(inode)
            entry = await self._directory_metadata(node.entry, node.scope)
            attributes = decode_xattrs(entry.metadata) if entry is not None else {}
        if name not in attributes:
            raise pyfuse3.FUSEError(errno.ENODATA)
        return attributes[name]

    async def opendir(self, inode: int, ctx: pyfuse3.RequestContext) -> int:  # noqa: ARG002
        """Keep an open directory alive until released by the kernel."""
        with _filesystem_errors():
            node = await self._resolve(inode)
        if not stat.S_ISDIR(node.attributes.st_mode):
            raise pyfuse3.FUSEError(errno.ENOTDIR)
        node.references += 1
        return inode

    def _sibling_ids(self, node: _Inode) -> list[ObjectId]:
        """Look ahead only into already listed directories of the same snapshot."""
        parent = node.parent
        if parent is None or node.entry.directory_id is None or node.name not in parent.children or len(parent.children) > 512:
            return []
        if self._offset_file is not None or self._spill is not None:
            return []
        if client_rss_headroom(self._config) < _WORKSPACE:
            return []
        siblings = tuple(parent.children)
        position = siblings.index(node.name)
        previous = self._copy_position
        if previous is None or previous[0] != parent.number:
            step = 1 if position < len(siblings) // 2 else -1
        elif position == previous[1]:
            step = previous[2]
        else:
            step = 1 if position > previous[1] else -1
        self._copy_position = parent.number, position, step
        ids: list[ObjectId] = []
        for i in range(position + step, len(siblings) if step > 0 else -1, step):
            sibling = parent.children[siblings[i]]
            entry = sibling.entry
            if sibling.scope != node.scope or entry.directory_id is None or entry.metadata is None:
                break
            ids.extend(islice(entry.metadata.children.values(), MAX_MOUNT_BATCH_IDS - len(ids)))
            if len(ids) == MAX_MOUNT_BATCH_IDS:
                break
        return ids

    async def readdir(self, fh: int, start_id: int, token: pyfuse3.ReaddirToken) -> None:
        """List directory entries in stable order, with bounded metadata read-ahead."""
        node = self._inode(fh)
        with _filesystem_errors():
            await self.load_roots(node)
            node.entry.metadata = await self._directory_metadata(node.entry, node.scope)
            overlays = node.entry.children
            references = node.entry.metadata.children if node.entry.metadata is not None else {}
            names: Iterator[bytes]
            if not overlays and node.entry.metadata is not None:
                listing = self._names(node, node.entry.metadata)
                names = (listing[i] for i in range(start_id, len(listing)))
            else:
                names = islice(chain(overlays, (name for name in references if name not in overlays)), start_id, None)
            index = start_id
            copying = self._listed < self._read_until and self._last_small_read is not None and self._last_small_read[0] == node.scope
            # Leave half of a copy batch for adjacent directories.
            limit = MAX_MOUNT_BATCH_IDS // 2 if copying else MAX_METADATA_BATCH_IDS
            remaining = limit
            if not copying and self._hot_limit and (self._cursor is not None or self._scan_directory in (None, node.number)):
                # Resume within the cached batch when the FUSE reply filled up.
                limit = MAX_MOUNT_BATCH_IDS
                remaining = limit - start_id % limit
            while group := tuple(islice(names, remaining)):
                remaining = limit
                ids = tuple(dict.fromkeys(references[name] for name in group if name in references and name not in node.children and (name not in overlays or overlays[name].metadata is None)))
                extra = self._sibling_ids(node) if copying and ids and index + len(group) == len(references) else []
                if extra and any(oid not in self._hot for oid in ids):
                    # The requested IDs come first so a partial reply always serves
                    # this directory before speculative reads for the next one.
                    ids += tuple(islice((oid for oid in extra if oid not in self._hot), MAX_MOUNT_BATCH_IDS - len(ids)))
                    ids = tuple(dict.fromkeys(ids))
                prefetched = await self._metadata(node.scope, ids, listing=node.number)
                # Only a plain archived directory has stable child ordinals. Keep
                # four bytes per regular file even when there is no room to scan.
                if self._listed >= _COMPACT_THRESHOLD and node.file_lookups is None and not overlays and node.number < 2**31 and len(references) <= _FILE_BASE:
                    node.file_lookups = array("I", [0]) * len(references)
                small_files: list[tuple[_Inode, ObjectId, int]] = []
                group_start = index
                for name in group:
                    child = await self._child(node, name, prefetched, position=index)
                    if not pyfuse3.readdir_reply(token, name, child.attributes, index + 1):
                        if child.number < _FILE_BASE:
                            self._drop_reference(child, 0)
                        break
                    index += 1
                    if node.scope is not None:
                        self._listed += 1
                    self._retain(child)
                    metadata = child.entry.metadata
                    if (self._offset_file is not None or self._spill is not None) and child.entry.directory_id is not None:
                        child.entry.metadata = None
                    if child.scope == node.scope and metadata is not None and (small := small_file_chunk(metadata)) is not None:
                        small_files.append((child, *small))
                # Share the bounded group among the files accepted by the kernel.
                listed_chunks = tuple((object_id, size) for _, object_id, size in small_files)
                if small_files:
                    # FUSE may fill its reply buffer before the authenticated group ends.
                    pending = (references[name] for name in group[index - group_start :] if name in references)
                    listed_chunks += tuple(item for oid in pending if (meta := prefetched.get(oid)) is not None and (item := small_file_chunk(meta)) is not None)
                    listed_chunks += tuple(item for oid in extra if (hot := self._hot.get(oid)) is not None and (item := small_file_chunk(hot[0])) is not None)
                for child, _, _ in small_files:
                    if child.number >= _FILE_BASE:
                        self._groups[child.number] = listed_chunks
                        if len(self._groups) > _LISTED_FILES:
                            self._groups.popitem(last=False)
                    else:
                        child.listed_chunks = listed_chunks
                if index < group_start + len(group):
                    return

    async def releasedir(self, fh: int) -> None:
        """Release an open directory handle."""
        node = self._inode(fh)
        if (self._offset_file is not None or self._spill is not None) and node.entry.directory_id is not None:
            node.entry.metadata = None
        self._drop_reference(node, 1)

    async def open(self, inode: int, flags: int, ctx: pyfuse3.RequestContext) -> pyfuse3.FileInfo:  # noqa: ARG002
        """Open an immutable file for reading."""
        if flags & os.O_ACCMODE != os.O_RDONLY or flags & os.O_TRUNC:
            raise pyfuse3.FUSEError(errno.EROFS)
        with _filesystem_errors():
            node = await self._resolve(inode)
        if not stat.S_ISREG(node.attributes.st_mode):
            raise pyfuse3.FUSEError(errno.EISDIR)
        if inode >= _FILE_BASE and inode not in self._inodes:
            self._inodes[inode] = node
            self._inode(inode // _FILE_BASE).references += 1
        node.references += 1
        info: pyfuse3.FileInfo = pyfuse3.FileInfo(fh=inode)
        return info

    async def readlink(self, inode: int, ctx: pyfuse3.RequestContext) -> bytes:  # noqa: ARG002
        """Return a link that stays within the containing snapshot."""
        with _filesystem_errors():
            node = await self._resolve(inode)
            metadata, scope = node.entry.metadata, node.scope
            if metadata is None or scope is None or metadata.metadata["type"] != "symlink":
                raise pyfuse3.FUSEError(errno.EINVAL)
            return await self._link_within_snapshot(node.parent, scope, _symlink_target(metadata))

    async def _link_within_snapshot(self, parent: _Inode | None, scope: _Snapshot, target: bytes) -> bytes:
        """Resolve parent traversal after following links, treating the snapshot as root."""
        path: list[tuple[bytes, _Entry]] = []
        archive_ancestors: tuple[tuple[bytes, _Entry], ...] = ()
        while parent is not None and parent.scope == scope:
            path.append((parent.name, parent.entry))
            archive_ancestors = parent.archive_path
            parent = parent.parent
        if not path:
            raise ValueError("Symlink is missing its snapshot root")
        path.reverse()
        from_root = b"../" * (len(path) - 1)
        prefix = tuple(name for name, _ in archive_ancestors[1:])
        absolute = target.startswith(b"/")
        components = target.lstrip(b"/").split(b"/")
        # With no parent traversal, FUSE can resolve the next link on demand.
        if b".." not in components:
            if not absolute:
                return target
            remaining = deque(components)
            for part in prefix:
                while remaining and remaining[0] in (b"", b"."):
                    remaining.popleft()
                if not remaining or remaining.popleft() != part:
                    raise pyfuse3.FUSEError(errno.ENOENT)
            return from_root + (b"/".join(remaining).lstrip(b"/") or b".")

        if archive_ancestors:
            path[:1] = archive_ancestors
        if absolute:
            del path[1:]
        pending = deque(components)
        unresolved: tuple[bytes, ...] = ()
        symlinks = 0
        while pending:
            name = pending.popleft()
            directory = path[-1][1]
            if directory.metadata is not None and directory.metadata.metadata["type"] != "directory":
                unresolved = (b".",)  # Keep a non-directory target invalid for traversal.
                break
            if name in (b"", b"."):
                continue
            if name == b"..":
                if len(path) > 1:
                    path.pop()
                continue
            child = await self._child_entry(directory, scope, name)
            if child is None:
                unresolved = (name,)  # Keep a dangling target inside the tree.
                break
            if child.metadata is not None and child.metadata.metadata["type"] == "symlink":
                symlinks += 1
                if symlinks >= 40:
                    raise pyfuse3.FUSEError(errno.ELOOP)
                nested_target = _symlink_target(child.metadata)
                if nested_target.startswith(b"/"):
                    del path[1:]
                pending.extendleft(reversed(nested_target.lstrip(b"/").split(b"/")))
            else:
                path.append((name, child))
        target_parts = tuple(chain((name for name, _ in path[1:]), unresolved))
        if target_parts[: len(prefix)] != prefix:
            raise pyfuse3.FUSEError(errno.ENOENT)
        inside_snapshot = b"/".join(target_parts[len(prefix) :])
        return from_root + (inside_snapshot or b".")

    def _cache_chunk(self, scope: _Snapshot, object_id: ObjectId, data: bytes) -> None:
        """Keep a verified chunk within the mount's byte budget."""
        cost = len(data) + _CHUNK_OVERHEAD
        if data and cost <= self._cache_limit:
            while self._cached_bytes + cost > self._cache_limit:
                _, oldest = self._chunks.popitem(last=False)
                self._cached_bytes -= len(oldest) + _CHUNK_OVERHEAD
            self._chunks[scope, object_id] = data
            self._cached_bytes += cost

    async def _prefetch_chunks(self, node: _Inode, scope: _Snapshot, chunks: tuple[ObjectId, ...], index: int) -> bytes | None:
        """Read ahead within a file or across a group of listed small files."""
        sizes: dict[ObjectId, int] = {}
        if node.listed_chunks:
            if self._last_small_read is None or self._last_small_read[0] != scope or self._last_small_read[1] == node.number:
                return None
            action, limit = MountSubAction.DATA_BATCH, MAX_DATA_BATCH_BYTES
            sizes[chunks[index]] = node.attributes.st_size
            remaining = min(self._cache_limit, limit) - node.attributes.st_size
            for object_id, size in node.listed_chunks:
                if len(sizes) == MAX_MOUNT_BATCH_IDS:
                    break
                if size <= remaining and object_id not in sizes and (scope, object_id) not in self._chunks:
                    sizes[object_id] = size
                    remaining -= size
            ids = tuple(sizes)
        elif 0 < index == len(node.chunk_ends) and index + 1 < len(chunks) and self._cache_limit >= MAX_MOUNT_CHUNK_BYTES:
            if client_rss_headroom(self._config) < _WORKSPACE + MAX_MOUNT_CHUNK_BYTES:
                return None
            action, limit = MountSubAction.CHUNK_BATCH, MAX_MOUNT_CHUNK_BYTES
            ids = tuple(dict.fromkeys(oid for oid in chunks[index : index + MAX_MOUNT_CHUNKS] if (scope, oid) not in self._chunks))
        else:
            return None
        if len(ids) < 2:
            return None

        session = await self._snapshot_session(scope)
        try:
            records = await self._request(action, scope, limit, *ids)
        except OSError as error:
            if error.errno != errno.EAGAIN:
                raise
            return None
        except ValueError as error:
            if str(error) != MOUNT_READ_FAILED:
                raise
            return None

        decoded: list[tuple[ObjectId, bytes]] = []
        available = self._cache_limit
        try:
            for object_id, content in zip(ids, decode_object_batch(records, ids, session, object_type=TYPE_DATA), strict=False):
                data = cast("DataContent", content).data
                if sizes and len(data) != sizes[object_id]:
                    return None
                available -= len(data) + _CHUNK_OVERHEAD
                if available >= 0:
                    decoded.append((object_id, data))
        except ValueError:
            # Retry the requested chunk independently if a speculative batch fails verification.
            return None
        for object_id, data in decoded:
            self._cache_chunk(scope, object_id, data)
        return decoded[0][1] if decoded else None

    async def _chunk(self, node: _Inode, scope: _Snapshot, chunks: tuple[ObjectId, ...], index: int) -> bytes:
        """Read an authenticated data chunk on demand."""
        object_id = chunks[index]
        key = (scope, object_id)
        if (data := self._chunks.get(key)) is not None:
            self._chunks.move_to_end(key)
            return data
        if (data := await self._prefetch_chunks(node, scope, chunks, index)) is not None:
            return data
        data = cast("DataContent", await self._object(scope, object_id, TYPE_DATA)).data
        self._cache_chunk(scope, object_id, data)
        return data

    async def read(self, fh: int, off: int, size: int) -> bytes:
        """Learn chunk boundaries on demand and return exactly the requested file range."""
        node = self._inode(fh)
        metadata, scope = node.entry.metadata, node.scope
        if metadata is None or scope is None:
            raise pyfuse3.FUSEError(errno.EIO)
        file_size = node.attributes.st_size
        end = min(file_size, off + size)
        if off >= end:
            return b""
        ends = node.chunk_ends
        index = bisect_right(ends, off)
        start = ends[index - 1] if index else 0
        result = bytearray()
        with _filesystem_errors():
            while start < end:
                data = await self._chunk(node, scope, metadata.chunk_ids, index)
                stop = start + len(data)
                last = index == len(metadata.chunk_ids) - 1
                if not data or stop > file_size or last != (stop == file_size):
                    raise ValueError("Data chunks do not match the archived file size")
                if index == len(ends):
                    ends.append(stop)
                if stop > off:
                    result.extend(memoryview(data)[max(0, off - start) : end - start])
                start = stop
                index += 1
        self._read_until = self._listed + _COPY_WINDOW
        if node.listed_chunks:
            self._last_small_read = scope, node.number
        return bytes(result)

    async def release(self, fh: int) -> None:
        """Release an open file handle."""
        node = self._inode(fh)
        if fh >= _FILE_BASE:
            node.references -= 1
            if not node.references:
                del self._inodes[fh]
                self._drop_reference(self._inode(fh // _FILE_BASE), 1)
        else:
            self._drop_reference(node, 1)


def run_mount(mountpoint: Path, *, server: str | None, name: str | None, snapshot_id: UUID | None, foreground: bool, absolute_path: bool = False) -> None:
    """Run the mount directly or wait for a detached mount to become ready."""
    mount = partial(mount_snapshots, mountpoint, server=server, name=name, snapshot_id=snapshot_id, absolute_path=absolute_path)
    if foreground:
        asyncio.run(mount())
        return

    with ExitStack() as streams:
        null = streams.enter_context(open(os.devnull, "r+b"))
        ready_read, ready_write = os.pipe()
        ready = streams.enter_context(os.fdopen(ready_read, "rb", buffering=0))
        notify = streams.enter_context(os.fdopen(ready_write, "wb", buffering=0))
        diagnostics_read, diagnostics_write = os.pipe()
        streams.callback(os.close, diagnostics_read)
        errors = streams.enter_context(os.fdopen(diagnostics_write, "wb", buffering=0))
        os.set_blocking(diagnostics_read, False)

        def discard_diagnostics() -> None:
            # SSH can still write to this pipe after the launcher exits.
            with suppress(BlockingIOError):
                os.read(diagnostics_read, 4096)

        def announce_ready() -> None:
            try:
                asyncio.get_running_loop().add_reader(diagnostics_read, discard_diagnostics)
                notify.write(b"1")
            except BrokenPipeError:
                # The invoking process exited during startup.
                pyfuse3.terminate()
            finally:
                notify.close()

        def serve_mount() -> Never:
            """Detach the worker and keep it alive until the mount stops."""
            ready.close()
            exit_code = 1
            try:
                os.dup2(errors.fileno(), 2)
                errors.close()
                os.setsid()
                os.dup2(null.fileno(), 0)
                os.dup2(null.fileno(), 1)
                asyncio.run(mount(on_ready=announce_ready))
                exit_code = 0
            except KeyboardInterrupt:
                exit_code = 130
            except SystemExit as error:
                if isinstance(error.code, int):
                    exit_code = error.code
            except Exception as error:
                Log.error("Mount failed: %s", str(error) or type(error).__name__)
            finally:
                os._exit(exit_code)

        # Fork before starting the event loop, the SSH connection, or FUSE.
        pid = os.fork()
        if pid == 0:
            serve_mount()
        notify.close()
        errors.close()
        _wait_for_mount(pid, ready.fileno(), diagnostics_read)


def _wait_for_mount(pid: int, ready: int, diagnostics: int) -> None:
    """Forward startup diagnostics and wait for the worker's readiness signal."""
    reported_error = False

    def relay_diagnostics() -> bool:
        message = os.read(diagnostics, 4096)
        if message and sys.stderr is not None:
            sys.stderr.buffer.write(message)
            sys.stderr.buffer.flush()
        return bool(message)

    try:
        with DefaultSelector() as selector:
            selector.register(ready, EVENT_READ)
            selector.register(diagnostics, EVENT_READ)
            waiting = True
            while waiting:
                for key, _ in selector.select():
                    if key.fd == ready:
                        if os.read(ready, 1):
                            return
                        waiting = False
                    else:
                        with suppress(BlockingIOError):
                            if relay_diagnostics():
                                reported_error = True
                            else:
                                selector.unregister(diagnostics)
    except KeyboardInterrupt:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGINT)
        os.waitpid(pid, 0)
        raise

    _, status = os.waitpid(pid, 0)
    with suppress(BlockingIOError):
        while relay_diagnostics():
            reported_error = True
    exit_code = os.waitstatus_to_exitcode(status)
    if reported_error and exit_code > 0:
        raise SystemExit(exit_code)
    raise OSError("Mount process exited before FUSE was ready")


async def mount_snapshots(mountpoint: Path, *, server: str | None, name: str | None, snapshot_id: UUID | None, on_ready: Callable[[], None] | None = None, absolute_path: bool = False) -> None:
    """Serve the read-only FUSE mount until unmounted."""
    mountpoint = mountpoint.resolve(strict=True)
    if not mountpoint.is_dir():
        raise ValueError(f"Not a mount directory: {mountpoint}")
    client_config_path = find_client_config()
    with locked_client_state(server) as (_, state, _):
        command = ClientConnection.ssh_command_for_state(state, client_config_path=client_config_path)
    config = read_client_config(client_config_path)
    cache_limit = min(_CACHE_LIMIT, client_rss_headroom(config) // 4)
    async with ClientConnection.open(command) as connection:
        data = await connection.request(Action.MOUNT, MAX_LIST_BYTES, sub_action=MountSubAction.LIST)
        tree = _mount_tree(data, name=name, snapshot_id=snapshot_id)
        operations = _MountOperations(tree, connection, state, cache_limit, on_ready, absolute_path=absolute_path, config=config)
        await operations.load_roots(operations.root)
        pyfuse3.asyncio.enable()
        loop = asyncio.get_running_loop()
        mounted = False
        interrupted = False

        def terminate(signum: signal.Signals) -> None:
            nonlocal interrupted
            interrupted = signum == signal.SIGINT
            if mounted:
                pyfuse3.terminate()

        try:
            for signum in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(signum, terminate, signum)
            try:
                # FUSE limits access to the mounting user. Archived modes and owners
                # are displayed, while the read-only mount enforces immutability.
                pyfuse3.init(operations, str(mountpoint), {"ro", "nodev", "nosuid", "noexec", "fsname=8472backup"})
            except RuntimeError as error:
                raise OSError(f"Could not mount {mountpoint}: {error}") from error
            mounted = True
            # One callback at a time shares the SSH stream and the inode state.
            await pyfuse3.main(max_tasks=1)
        finally:
            operations.close_cache()
            for signum in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(signum)
            if mounted:
                pyfuse3.close(unmount=True)
        if interrupted:
            raise SystemExit(130)
