"""Browse authenticated snapshots in a read-only Linux filesystem."""

from __future__ import annotations

import asyncio
import errno
import os
import signal
import stat
import sys
from array import array
from bisect import bisect_right
from collections import OrderedDict, deque
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import batched, chain, count, islice
from json import loads
from pathlib import Path, PurePosixPath
from posixpath import commonpath
from selectors import EVENT_READ, DefaultSelector
from typing import TYPE_CHECKING, Never, cast
from uuid import UUID

import pyfuse3  # type: ignore[import-not-found, unused-ignore]
import pyfuse3.asyncio  # type: ignore[import-not-found, unused-ignore]

from p8472backup.archive.datacontent import DataContent
from p8472backup.archive.metacontent import ENTRY_MODES, MetaContent
from p8472backup.archive.objects import HEADER_SIZE, MAX_OBJECT_BODY_SIZE, TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT, ObjectId
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.config import client_rss_headroom, find_client_config, read_client_config
from p8472backup.client.connection import ClientConnection
from p8472backup.client.encryption import ReadSession
from p8472backup.client.file_metadata import archive_integer, archive_permissions, decode_xattrs, device_number
from p8472backup.client.restore_operations import archive_path, decode_metadata_batch, decode_object_batch, decode_snapshot_object, metadata_path, small_file_chunk
from p8472backup.client.state import ClientState, locked_client_state
from p8472backup.common.error import ServerBusyError
from p8472backup.common.log import Log
from p8472backup.protocol.header import (
    MAX_DATA_BATCH_BYTES,
    MAX_DATA_BATCH_IDS,
    MAX_LIST_BYTES,
    MAX_METADATA_BATCH_BYTES,
    MAX_METADATA_BATCH_IDS,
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
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(slots=True)
class _Entry:
    """Describe a virtual directory or an authenticated archive entry."""

    snapshot: _Snapshot | None = None
    metadata: MetaContent | None = None
    children: dict[bytes, _Entry] = field(default_factory=dict[bytes, "_Entry"])
    mtime_ns: int = 0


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
    last_small_read: int | None = None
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
            if not isinstance(raw_snapshot, list) or len(raw_snapshot) != 2:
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
    attributes.st_mode = stat.S_IFDIR | 0o500
    attributes.st_nlink = 1
    attributes.st_uid = os.geteuid()
    attributes.st_gid = os.getegid()
    attributes.attr_timeout = attributes.entry_timeout = 30
    if entry.metadata is None:
        attributes.st_mtime_ns = entry.mtime_ns
        return attributes

    metadata = entry.metadata.metadata
    mtime = archive_integer(metadata, "mtime_ns")
    uid = archive_integer(metadata, "uid", default=attributes.st_uid)
    gid = archive_integer(metadata, "gid", default=attributes.st_gid)
    nlink = archive_integer(metadata, "nlink", default=1)
    if not (0 <= uid < 0xFFFFFFFF and 0 <= gid < 0xFFFFFFFF and 0 < nlink < 2**32):
        raise ValueError("Invalid archived owner or link count")
    kind = ENTRY_MODES[str(metadata["type"])]
    size = 0
    if kind == stat.S_IFREG:
        size = archive_integer(metadata, "size")
        if not 0 <= size < 2**63 or bool(entry.metadata.chunk_ids) != (size > 0):
            raise ValueError("Invalid archived file size or chunk list")
    elif kind == stat.S_IFLNK:
        size = len(_symlink_target(entry.metadata))
    elif kind in (stat.S_IFBLK, stat.S_IFCHR):
        attributes.st_rdev = device_number(metadata)
    attributes.st_mode = kind | archive_permissions(metadata)
    attributes.st_uid, attributes.st_gid = uid, gid
    attributes.st_nlink = nlink
    attributes.st_mtime_ns = mtime
    attributes.st_atime_ns = archive_integer(metadata, "atime_ns", default=mtime)
    attributes.st_ctime_ns = archive_integer(metadata, "ctime_ns", default=mtime)
    if "btime_ns" in metadata and hasattr(attributes, "st_birthtime_ns"):
        attributes.st_birthtime_ns = archive_integer(metadata, "btime_ns")
    attributes.st_size = size
    blocks = archive_integer(metadata, "blocks", default=(size + 511) // 512)
    if not 0 <= blocks < 2**63:
        raise ValueError("Invalid archived block count")
    attributes.st_blocks = blocks
    return attributes


def _symlink_target(metadata: MetaContent) -> bytes:
    """Decode a stored symlink target without changing its filename bytes."""
    target = os.fsencode(metadata_path(metadata, "target_b64"))
    if not target or b"\0" in target:
        raise ValueError("Invalid archived symlink target")
    return target


class _MountOperations(pyfuse3.Operations):  # type: ignore[misc, unused-ignore]
    """Resolve snapshot paths and serve reads with one ordered SSH stream."""

    def __init__(self, tree: _Entry, connection: ClientConnection, state: ClientState, cache_limit: int, on_ready: Callable[[], None] | None = None, *, absolute_path: bool = False) -> None:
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
        """Read one frame and retire the connection if its framing was interrupted."""
        if scope in self._unpublished:
            raise OSError(errno.ESTALE, MOUNT_SNAPSHOT_UNAVAILABLE)
        if self._disconnected:
            raise OSError("Mount connection is closed. Mount the snapshots again.")
        payload = scope[0].bytes + scope[1].bytes + b"".join(ids)
        try:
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

    async def _metadata(self, scope: _Snapshot | None, ids: tuple[ObjectId, ...]) -> dict[ObjectId, MetaContent]:
        """Prefetch the entries that fit in a bounded metadata batch."""
        if scope is None or not ids:
            return {}
        session = await self._snapshot_session(scope)
        records = await self._request(MountSubAction.METADATA_BATCH, scope, MAX_METADATA_BATCH_BYTES, *ids)
        return dict(zip(ids, decode_metadata_batch(records, ids, session), strict=False))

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

    async def _child_entry(self, parent: _Entry, scope: _Snapshot | None, name: bytes, prefetched: dict[ObjectId, MetaContent] | None = None) -> _Entry | None:
        """Resolve an archived child, including explicitly selected source roots."""
        overlay = parent.children.get(name)
        object_id = parent.metadata.children.get(name) if parent.metadata is not None else None
        if object_id is not None and (overlay is None or overlay.metadata is None):
            if scope is None:
                raise ValueError("Archived entry is missing its snapshot")
            metadata = prefetched.get(object_id) if prefetched is not None else None
            if metadata is None:
                metadata = cast("MetaContent", await self._object(scope, object_id, TYPE_METADATA))
            return _Entry(metadata=metadata, children=overlay.children if overlay is not None else {})
        return overlay

    async def _child(self, parent: _Inode, name: bytes, prefetched: dict[ObjectId, MetaContent] | None = None) -> _Inode:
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
        parent = self._inode(parent_inode)
        if not stat.S_ISDIR(parent.attributes.st_mode):
            raise pyfuse3.FUSEError(errno.ENOTDIR)
        with _filesystem_errors():
            if name == b".":
                node = parent
            elif name == b"..":
                node = parent.parent or parent
            else:
                await self.load_roots(parent)
                node = await self._child(parent, name)
        node.references += 1
        return node.attributes

    async def forget(self, inode_list: Sequence[tuple[int, int]]) -> None:
        """Release kernel lookup references."""
        for inode, lookups in inode_list:
            if (node := self._inodes.get(inode)) is not None:
                self._drop_reference(node, lookups)

    async def getattr(self, inode: int, ctx: pyfuse3.RequestContext) -> pyfuse3.EntryAttributes:  # noqa: ARG002
        """Return the attributes associated with this inode."""
        return self._inode(inode).attributes

    async def listxattr(self, inode: int, ctx: pyfuse3.RequestContext) -> Sequence[bytes]:  # noqa: ARG002
        """List the archived xattrs, including POSIX ACLs."""
        entry = self._inode(inode).entry.metadata
        with _filesystem_errors():
            return list(decode_xattrs(entry.metadata)) if entry is not None else []

    async def getxattr(self, inode: int, name: bytes, ctx: pyfuse3.RequestContext) -> bytes:  # noqa: ARG002
        """Read an extended attribute from the already loaded entry."""
        entry = self._inode(inode).entry.metadata
        with _filesystem_errors():
            attributes = decode_xattrs(entry.metadata) if entry is not None else {}
        if name not in attributes:
            raise pyfuse3.FUSEError(errno.ENODATA)
        return attributes[name]

    async def opendir(self, inode: int, ctx: pyfuse3.RequestContext) -> int:  # noqa: ARG002
        """Keep an open directory alive until released by the kernel."""
        node = self._inode(inode)
        if not stat.S_ISDIR(node.attributes.st_mode):
            raise pyfuse3.FUSEError(errno.ENOTDIR)
        node.references += 1
        return inode

    async def readdir(self, fh: int, start_id: int, token: pyfuse3.ReaddirToken) -> None:
        """List directory entries in stable order, with bounded metadata read-ahead."""
        node = self._inode(fh)
        with _filesystem_errors():
            await self.load_roots(node)
            overlays = node.entry.children
            references = node.entry.metadata.children if node.entry.metadata is not None else {}
            names = chain(overlays, (name for name in references if name not in overlays))
            index = start_id
            for group in batched(islice(names, start_id, None), MAX_METADATA_BATCH_IDS):
                ids = tuple(dict.fromkeys(references[name] for name in group if name in references and name not in node.children and (name not in overlays or overlays[name].metadata is None)))
                prefetched = await self._metadata(node.scope, ids) if len(ids) > 1 else {}
                small_files: list[tuple[_Inode, ObjectId, int]] = []
                group_end = index + len(group)
                for name in group:
                    child = await self._child(node, name, prefetched)
                    if not pyfuse3.readdir_reply(token, name, child.attributes, index + 1):
                        self._drop_reference(child, 0)
                        break
                    index += 1
                    child.references += 1
                    metadata = child.entry.metadata
                    if child.scope == node.scope and metadata is not None and (small := small_file_chunk(metadata)) is not None:
                        small_files.append((child, *small))
                # Share the bounded group among the files accepted by the kernel.
                listed_chunks = tuple((object_id, size) for _, object_id, size in small_files)
                for child, _, _ in small_files:
                    child.listed_chunks = listed_chunks
                if index < group_end:
                    return

    async def releasedir(self, fh: int) -> None:
        """Release an open directory handle."""
        self._drop_reference(self._inode(fh), 1)

    async def open(self, inode: int, flags: int, ctx: pyfuse3.RequestContext) -> pyfuse3.FileInfo:  # noqa: ARG002
        """Open an immutable file for reading."""
        if flags & os.O_ACCMODE != os.O_RDONLY or flags & os.O_TRUNC:
            raise pyfuse3.FUSEError(errno.EROFS)
        node = self._inode(inode)
        if not stat.S_ISREG(node.attributes.st_mode):
            raise pyfuse3.FUSEError(errno.EISDIR)
        node.references += 1
        info: pyfuse3.FileInfo = pyfuse3.FileInfo(fh=inode)
        return info

    async def readlink(self, inode: int, ctx: pyfuse3.RequestContext) -> bytes:  # noqa: ARG002
        """Return a link that stays within the containing snapshot."""
        node = self._inode(inode)
        metadata, scope = node.entry.metadata, node.scope
        if metadata is None or scope is None or metadata.metadata["type"] != "symlink":
            raise pyfuse3.FUSEError(errno.EINVAL)
        with _filesystem_errors():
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
        if 0 < len(data) <= self._cache_limit:
            while self._cached_bytes + len(data) > self._cache_limit:
                _, oldest = self._chunks.popitem(last=False)
                self._cached_bytes -= len(oldest)
            self._chunks[scope, object_id] = data
            self._cached_bytes += len(data)

    async def _prefetch_chunks(self, node: _Inode, scope: _Snapshot, requested: ObjectId) -> bytes | None:
        """Read ahead within a listed group after a different small file was read."""
        parent = node.parent
        if parent is None or parent.last_small_read in (None, node.number):
            return None

        sizes = {requested: node.attributes.st_size}
        remaining = min(self._cache_limit, MAX_DATA_BATCH_BYTES) - node.attributes.st_size
        for object_id, size in node.listed_chunks:
            if len(sizes) == MAX_DATA_BATCH_IDS:
                break
            if size <= remaining and object_id not in sizes and (scope, object_id) not in self._chunks:
                sizes[object_id] = size
                remaining -= size
        if len(sizes) == 1:
            return None

        ids = tuple(sizes)
        session = await self._snapshot_session(scope)
        try:
            records = await self._request(MountSubAction.DATA_BATCH, scope, MAX_DATA_BATCH_BYTES, *ids)
        except OSError as error:
            if error.errno != errno.EAGAIN:
                raise
            return None
        except ValueError as error:
            if str(error) != MOUNT_READ_FAILED:
                raise
            return None

        decoded: list[tuple[ObjectId, bytes]] = []
        try:
            for object_id, content in zip(ids, decode_object_batch(records, ids, session, object_type=TYPE_DATA), strict=False):
                data = cast("DataContent", content).data
                if len(data) != sizes[object_id]:
                    return None
                decoded.append((object_id, data))
        except ValueError:
            # Retry the requested chunk independently if a speculative batch fails verification.
            return None
        for object_id, data in decoded:
            self._cache_chunk(scope, object_id, data)
        return decoded[0][1] if decoded else None

    async def _chunk(self, node: _Inode, scope: _Snapshot, object_id: ObjectId) -> bytes:
        """Read an authenticated data chunk on demand."""
        key = (scope, object_id)
        if (data := self._chunks.get(key)) is not None:
            self._chunks.move_to_end(key)
            return data
        if node.listed_chunks and (data := await self._prefetch_chunks(node, scope, object_id)) is not None:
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
                data = await self._chunk(node, scope, metadata.chunk_ids[index])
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
        if node.listed_chunks and node.parent is not None:
            node.parent.last_small_read = node.number
        return bytes(result)

    async def release(self, fh: int) -> None:
        """Release an open file handle."""
        self._drop_reference(self._inode(fh), 1)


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
    cache_limit = min(_CACHE_LIMIT, client_rss_headroom(read_client_config(client_config_path)) // 4)
    async with ClientConnection.open(command) as connection:
        data = await connection.request(Action.MOUNT, MAX_LIST_BYTES, sub_action=MountSubAction.LIST)
        tree = _mount_tree(data, name=name, snapshot_id=snapshot_id)
        operations = _MountOperations(tree, connection, state, cache_limit, on_ready, absolute_path=absolute_path)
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
            for signum in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(signum)
            if mounted:
                pyfuse3.close(unmount=True)
        if interrupted:
            raise SystemExit(130)
