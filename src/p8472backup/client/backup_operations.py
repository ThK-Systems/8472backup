"""Implement client commands for backup snapshots."""

from __future__ import annotations

import asyncio
import os
import shlex
from base64 import b64encode
from collections.abc import AsyncGenerator, Collection, Generator
from contextlib import AsyncExitStack, closing, contextmanager, suppress
from io import BytesIO
from itertools import islice
from json import dumps, loads
from pathlib import Path
from stat import S_IFBLK, S_IFCHR, S_IFDIR, S_IFLNK, S_IFMT, S_IFREG, S_IMODE, S_ISREG
from time import monotonic
from typing import TYPE_CHECKING, BinaryIO, cast
from uuid import UUID

from p8472backup.archive.compression import COMPRESSION_ALGORITHMS, COMPRESSION_NONE, padme_size
from p8472backup.archive.datacontent import DATA_CONTENT_HEADER_SIZE, DataContent
from p8472backup.archive.metacontent import ENTRY_MODES, MetaContent
from p8472backup.archive.objects import ENCRYPTED_BODY_OVERHEAD, HEADER_SIZE, OBJECT_ID_SIZE, TYPE_DATA, TYPE_SNAPSHOT, Object, ObjectId, ObjectIdHash, identify_content
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client.config import RETENTION_SUFFIXES, backup_batch_window, backup_retry_seconds, backup_set_files, client_rss_headroom, find_client_config, find_config_dir, load_backup_set, read_client_config
from p8472backup.client.connection import ClientConnection
from p8472backup.client.file_cache import CachedChunk, FileCache, FileChunks, file_stamp
from p8472backup.client.file_metadata import birth_time, open_source, read_flags, read_holes, read_xattrs
from p8472backup.client.repository_operations import RepositoryOperations
from p8472backup.client.source_selection import iter_backup_entries
from p8472backup.client.source_selection.selection import iter_backup_sources
from p8472backup.client.state import ClientState, locked_client_state, registered_servers
from p8472backup.common.error import BackupCleanupRequiredError, InconsistentStateError, ServerBusyError
from p8472backup.common.log import Log
from p8472backup.common.retention import parse_newest
from p8472backup.protocol.backup import MAX_ANNOUNCED_OBJECTS, MAX_ANNOUNCEMENT_BYTES, MAX_SNAPSHOT_COMMENT_CHARS, MAX_UPLOAD_BATCH_BYTES, read_object_ids
from p8472backup.protocol.header import (
    BACKUP_FINISH_REPLY_BYTES,
    BACKUP_LOCK_GRACE,
    MAX_LIST_BYTES,
    MAX_MAINTENANCE_REPORT_BYTES,
    MAX_MOUNT_IDLE_TIMEOUT,
    MAX_PROTECTED_KEY_BYTES,
    MAX_SET_REQUEST_BYTES,
    UUID_BYTES,
    Action,
    BackupSubAction,
    FrameHeader,
    PruneStatus,
)
from p8472backup.protocol.protected_key import ProtectedKey


_ANNOUNCEMENT_BUFFER_BYTES = 32 * 1024**2
_BACKUP_BATCH_FLUSH_SECONDS = 15
_BACKUP_ADMISSION_TIMEOUT = MAX_MOUNT_IDLE_TIMEOUT + BACKUP_LOCK_GRACE + 10
_ENTRY_TYPES = {mode: name for name, mode in ENTRY_MODES.items()}


if TYPE_CHECKING:
    from p8472backup.client.encryption import ArchiveContent


@contextmanager
def _open_regular_file(path: Path) -> Generator[tuple[BinaryIO, os.stat_result]]:
    """Open a selected regular file while guarding against a changed entry type."""
    fd = open_source(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not S_ISREG(info.st_mode):
            raise ValueError(f"Backup source is no longer a regular file: {path}")
        with os.fdopen(fd, "rb", buffering=0, closefd=False) as source:
            yield source, info
    finally:
        os.close(fd)


def _entry_metadata(path: Path, info: os.stat_result, entry_type: str, *, fd: int | None = None) -> dict[str, object]:
    """Record the entry attributes and the original bytes of its archive path."""
    metadata: dict[str, object] = {
        "type": entry_type,
        "path_b64": b64encode(os.fsencode(path).lstrip(b"/")).decode("ascii"),
        "mode": f"{S_IMODE(info.st_mode):04o}",
        "uid": info.st_uid,
        "gid": info.st_gid,
        "atime_ns": info.st_atime_ns,
        "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns,
        "blocks": info.st_blocks,
    }
    if (created := birth_time(path, fd)) is not None:
        metadata["btime_ns"] = created
    if attributes := read_xattrs(path, fd):
        metadata["xattrs"] = attributes
    if fd is not None and (flags := read_flags(fd)) is not None:
        metadata["flags"] = flags
    if entry_type != "directory" and info.st_nlink > 1:
        metadata["hardlink"] = f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}"
        metadata["nlink"] = info.st_nlink
    return metadata


def _read_cached_chunk(chunk: CachedChunk, object_id: ObjectId, id_key: bytes, id_hash: ObjectIdHash) -> DataContent:
    """Re-read and verify a cached chunk requested by the server."""
    with _open_regular_file(chunk.path) as (source, opened):
        if file_stamp(opened) != chunk.stamp:
            raise ValueError(f"Backup source changed while reading: {chunk.path}")
        source.seek(chunk.offset)
        data = bytearray()
        while len(data) < chunk.size:
            block = source.read(chunk.size - len(data))
            if not block:
                raise ValueError(f"Backup source changed while reading: {chunk.path}")
            data.extend(block)
        content = bytes(data)
        if file_stamp(os.fstat(source.fileno())) != chunk.stamp or identify_content(id_key, TYPE_DATA, content, id_hash=id_hash) != object_id:
            raise ValueError(f"Backup source changed while reading: {chunk.path}")
    return DataContent(COMPRESSION_NONE, chunk.size, content)


def _validate_snapshot_comment(comment: str | None) -> None:
    """Reject overly long snapshot comments before opening client state."""
    if comment is not None and len(comment) > MAX_SNAPSHOT_COMMENT_CHARS:
        raise ValueError(f"Snapshot comment must be at most {MAX_SNAPSHOT_COMMENT_CHARS} characters")


def _backup_start(backup_set_id: UUID, prune: str, auto_cleanup: bool, *, comment: str | None = None) -> bytes:
    """Encode the backup start options, including the optional comment."""
    options = {"backup_set_id": str(backup_set_id), "prune": prune, "auto_cleanup": auto_cleanup}
    if comment is not None:
        options["comment"] = comment
    payload = dumps(options).encode("utf-8")
    if len(payload) > MAX_SET_REQUEST_BYTES:
        raise ValueError("Backup start request exceeds the maximum size")
    return payload


async def _read_missing_ids(connection: ClientConnection, request: FrameHeader, announced: Collection[ObjectId]) -> tuple[ObjectId, ...]:
    missing = read_object_ids(await connection.read_response(request, len(announced) * OBJECT_ID_SIZE))
    requested = set(missing)
    if len(requested) != len(missing) or not requested.issubset(announced):
        raise ValueError("Server requested invalid object IDs")
    return missing


async def _run_scripts(directory: Path, phase: str, scripts: list[str]) -> ValueError | None:
    """Run local scripts in order and try every cleanup or error script."""
    first_error = None
    for script in scripts:
        try:
            path = (directory / Path(script).expanduser()).absolute()
            stderr = Log.subprocess_stderr.get()
            process = await asyncio.create_subprocess_exec(path, cwd=directory, stdin=asyncio.subprocess.DEVNULL, stdout=2 if stderr is None else stderr, stderr=stderr)
            try:
                status = await process.wait()
            except asyncio.CancelledError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
                raise
            if status != 0:
                raise ValueError(f"exit status {status}")
        except (OSError, RuntimeError, ValueError) as error:
            failure = ValueError(f"{phase} script {script!r} failed: {error}")
            if phase == "before-backup":
                raise failure from error
            if first_error is None:
                first_error = failure
            else:
                Log.error("%s", failure)
    return first_error


class BackupOperations:
    """Run client operations for backup snapshots."""

    @staticmethod
    async def unlock_key(state: ClientState, backup_set_id: UUID, *, command: list[str] | None = None, connection: ClientConnection | None = None) -> bytes:
        """Fetch and unlock a set's key-domain key in client memory."""
        from cryptography.exceptions import InvalidTag

        from p8472backup.client.encryption import unprotect_key

        key_id = state.key_id_for_set(backup_set_id)
        if connection is None:
            if command is None:
                command = ClientConnection.ssh_command_for_state(state)
            response = await ClientConnection.exchange(Action.GET_PROTECTED_KEY, MAX_PROTECTED_KEY_BYTES, payload=backup_set_id.bytes, command=command, timeout=_BACKUP_ADMISSION_TIMEOUT)
        else:
            response = await connection.request(Action.GET_PROTECTED_KEY, MAX_PROTECTED_KEY_BYTES, payload=backup_set_id.bytes)
        try:
            protected_key = ProtectedKey.from_record(loads(response))
        except ValueError:
            raise ValueError(f"Invalid protected key response for key domain {key_id}") from None
        try:
            return unprotect_key(protected_key, state.passphrase, client_id=state.client_id, key_id=key_id, argon2id=state.argon2id)
        except InvalidTag:
            raise ValueError(f"Could not unlock key domain {key_id}: wrong passphrase or damaged protected key") from None

    @staticmethod
    def backup(set_file: Path, *, server: str | None = None) -> Generator[tuple[Path, bytes]]:
        """Yield the path and plaintext of each selected file chunk."""
        from p8472backup.client.chunker import iter_chunks
        from p8472backup.client.chunker._fastcdc import MAX_CHUNK_SIZE

        buffer = bytearray(MAX_CHUNK_SIZE)
        for path in iter_backup_entries(set_file, server=server):
            if not S_ISREG(path.lstat().st_mode):
                continue

            with _open_regular_file(path) as (source, _):
                for chunk in iter_chunks(source, buffer=buffer):
                    yield path, chunk

    @staticmethod
    def iter_encrypted_objects(set_file: Path, encryption_key: bytes, *, client_id: UUID, key_id: UUID, server: str | None = None, id_hash: ObjectIdHash = ObjectIdHash.SHA256) -> Generator[tuple[Object, BinaryIO]]:
        """Yield encrypted records from the selected sources, ending with the complete root."""
        from p8472backup.client.encryption import WriteSession, derive_id_key

        settings = load_backup_set(set_file, server=server)
        compression_settings = cast("dict[str, object]", settings["compression"])
        compression = COMPRESSION_ALGORITHMS[cast("str", compression_settings["algorithm"])]
        pad = cast("bool", compression_settings.get("padding", False))
        id_key = derive_id_key(encryption_key, client_id=client_id, key_id=key_id, id_hash=id_hash)
        session = WriteSession(encryption_key, client_id=client_id, key_id=key_id)
        with closing(BackupOperations._iter_snapshot_contents(set_file, settings, id_key, id_hash)) as contents:
            for identity, entry, _ in contents:
                content = cast("ArchiveContent", entry)
                try:
                    obj, body = session.encrypt_content(content, id_key, compression=compression, pad=pad, identity=identity)
                except OverflowError:
                    session = WriteSession(encryption_key, client_id=client_id, key_id=key_id)
                    obj, body = session.encrypt_content(content, id_key, compression=compression, pad=pad, identity=identity)
                yield obj, BytesIO(body)

    @staticmethod
    def _iter_snapshot_contents(set_file: Path, settings: dict[str, object], id_key: bytes, id_hash: ObjectIdHash, *, file_cache: FileCache | None = None) -> Generator[tuple[tuple[int, ObjectId], ArchiveContent | CachedChunk, int]]:
        """Identify plaintext contents from children through the final snapshot root."""
        from p8472backup.client.chunker import iter_chunks
        from p8472backup.client.chunker._fastcdc import MAX_CHUNK_SIZE
        from p8472backup.client.encryption import identify_archive_content

        buffer = bytearray(MAX_CHUNK_SIZE)
        directories: list[tuple[Path, dict[str, object], dict[bytes, ObjectId]]] = []
        roots: list[tuple[Path, ObjectId]] = []
        link_atimes: dict[str, int] = {}
        source_paths = cast("list[str]", cast("dict[str, object]", settings["common"])["paths"])
        source_parents: set[Path] = set()
        for location in source_paths:
            archive_source = Path(os.path.abspath(set_file.parent / Path(location).expanduser()).lstrip("/"))
            source_parents.update(archive_source.parents)
        archived_symlinks: set[Path] = set()

        def identified(content: ArchiveContent) -> tuple[tuple[int, ObjectId], ArchiveContent, int]:
            object_type, object_id, plaintext_size = identify_archive_content(id_key, content, id_hash=id_hash)
            return (object_type, object_id), content, HEADER_SIZE + ENCRYPTED_BODY_OVERHEAD + plaintext_size

        def entry_record(path: Path, content: MetaContent) -> tuple[tuple[int, ObjectId], ArchiveContent, int]:
            if isinstance(link := content.metadata.get("hardlink"), str):
                content.metadata["atime_ns"] = link_atimes.setdefault(link, cast("int", content.metadata["atime_ns"]))
            identity, _, size = identified(content)
            _, object_id = identity
            if directories:
                _, _, children = directories[-1]
                children[os.fsencode(path.name)] = object_id
            else:
                roots.append((path, object_id))
            return identity, content, size

        def finish_directory() -> tuple[tuple[int, ObjectId], ArchiveContent, int]:
            path, metadata, children = directories.pop()
            return entry_record(path, MetaContent(metadata, children=children))

        skip_directory = file_cache.directory if file_cache is not None else None
        for entries in iter_backup_sources(set_file, settings, skip_directory=skip_directory):
            for path in entries:
                # Selection visits parents first. Close each directory after its last child.
                while directories and directories[-1][0] != path.parent:
                    yield finish_directory()
                info = path.lstat()
                kind = S_IFMT(info.st_mode)
                entry_type = _ENTRY_TYPES.get(kind)
                if entry_type is None:
                    raise ValueError(f"Unsupported backup source type: {path}")
                if kind == S_IFDIR:
                    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        if not os.path.samestat(info, os.fstat(fd)):
                            raise ValueError(f"Backup source was replaced before reading: {path}")
                        directories.append((path, _entry_metadata(path, info, entry_type, fd=fd), {}))
                    finally:
                        os.close(fd)
                    continue
                if kind != S_IFREG:
                    metadata = _entry_metadata(path, info, entry_type)
                    if kind == S_IFLNK:
                        metadata["target_b64"] = b64encode(os.fsencode(os.readlink(path))).decode("ascii")
                        archive_path = path.relative_to(path.anchor)
                        if archive_path in source_parents:
                            archived_symlinks.add(archive_path)
                    elif kind in (S_IFBLK, S_IFCHR):
                        metadata["major"] = os.major(info.st_rdev)
                        metadata["minor"] = os.minor(info.st_rdev)
                    yield entry_record(path, MetaContent(metadata))
                    continue

                size = 0
                with _open_regular_file(path) as (source, opened):
                    if not os.path.samestat(info, opened):
                        raise ValueError(f"Backup source was replaced before reading: {path}")
                    metadata = _entry_metadata(path, opened, entry_type, fd=source.fileno())
                    if holes := read_holes(source.fileno(), opened.st_size):
                        metadata["holes"] = holes
                    stamp = file_stamp(opened)
                    cached = file_cache.lookup(path, stamp, max_chunk_size=MAX_CHUNK_SIZE) if file_cache is not None else None
                    chunks: FileChunks
                    if cached is None:
                        chunks = []
                        for chunk in iter_chunks(source, buffer=buffer):
                            size += len(chunk)
                            identity, content, record_size = identified(DataContent(COMPRESSION_NONE, len(chunk), chunk))
                            chunks.append((identity[1], len(chunk)))
                            yield identity, content, record_size
                    else:
                        chunks = cached
                        for object_id, length in chunks:
                            record_size = HEADER_SIZE + ENCRYPTED_BODY_OVERHEAD + DATA_CONTENT_HEADER_SIZE + length
                            yield (TYPE_DATA, object_id), CachedChunk(path, stamp, size, length), record_size
                            size += length
                    after = os.fstat(source.fileno())
                    if size != opened.st_size or after.st_mtime_ns != opened.st_mtime_ns or file_stamp(after) != stamp:
                        raise ValueError(f"Backup source changed while reading: {path}")
                if file_cache is not None:
                    file_cache.remember(path, stamp, chunks, read_content=cached is None)
                metadata["size"] = size
                yield entry_record(path, MetaContent(metadata, tuple(object_id for object_id, _ in chunks)))

            while directories:
                yield finish_directory()
        if archived_symlinks:
            for path, _ in roots:
                for parent in path.relative_to(path.anchor).parents:
                    if parent in archived_symlinks:
                        raise ValueError(f"Backup source {str(path)!r} is below archived symbolic link {str(Path('/') / parent)!r}")
        yield identified(SnapshotRootContent({"backup_config": settings, "hash": id_hash.value}, tuple(object_id for _, object_id in roots)))

    @staticmethod
    async def push(name: str | None = None, *, server: str | None, comment: str | None = None, use_file_cache: bool = True) -> UUID | None:
        """Back up one push set or run all active sets sequentially."""
        _validate_snapshot_comment(comment)
        with locked_client_state(server) as (_, state, _):
            if state.repository_deleted:
                raise ValueError("The repository is marked as deleted")
        if name is not None:
            if name not in state.backup_sets:
                state = await RepositoryOperations().add_set(name, server=state.fqdn or state.ip)
            return await BackupOperations._backup_set(name, state, server=server, comment=comment, use_file_cache=use_file_cache)
        await BackupOperations._backup_sets(state, server=server, comment=comment, use_file_cache=use_file_cache)
        return None

    @staticmethod
    async def push_all(*, comment: str | None = None, use_file_cache: bool = True) -> None:
        """Run the usual backup for each active registered server in order."""
        _validate_snapshot_comment(comment)
        servers = registered_servers(active_only=True, require_state=True)
        if not servers:
            raise ValueError("No active backup repositories registered")

        failed = False
        for server in servers:
            Log.info("Backing up to %s.", server)
            try:
                await BackupOperations.push(server=server, comment=comment, use_file_cache=use_file_cache)
            except SystemExit as error:
                if error.code != 1:
                    raise
                # The per-set backup loop already reported its failures.
                failed = True
            except (OSError, ValueError, asyncio.IncompleteReadError, InconsistentStateError) as error:
                Log.error("Push backup failed server=%s reason=%s", server, str(error) or type(error).__name__)
                failed = True
        if failed:
            raise SystemExit(1)

    @staticmethod
    async def _backup_sets(state: ClientState, *, server: str | None, comment: str | None, use_file_cache: bool) -> None:
        """Try each active set and report failure if any backup fails."""
        names = sorted(state.backup_sets.keys() - state.deleted_backup_sets)
        if not names:
            raise ValueError("No active backup sets for this server")
        failed = False
        for name in names:
            try:
                await BackupOperations._backup_set(name, state, server=server, comment=comment, use_file_cache=use_file_cache)
            except (OSError, ValueError, asyncio.IncompleteReadError, InconsistentStateError, SystemExit) as error:
                Log.error("Push backup failed server=%s set=%s reason=%s", server or state.fqdn or state.ip, name, str(error) or type(error).__name__)
                failed = True
        if failed:
            raise SystemExit(1)

    @staticmethod
    async def _backup_set(name: str, state: ClientState, *, server: str | None, comment: str | None, use_file_cache: bool) -> UUID:
        """Back up one set using the common client upload path."""
        set_id = state.backup_sets.get(name)
        if set_id is None or name in state.deleted_backup_sets:
            raise ValueError(f"Unknown active backup set: {name}")
        directory = find_config_dir()
        if directory is None:
            raise ValueError("No client configuration directory found")
        set_file = backup_set_files(directory).get(name)
        if set_file is None:
            raise ValueError(f"No configuration for backup set: {name}")
        client_config_path = find_client_config()
        command = ClientConnection.ssh_command_for_state(state, client_config_path=client_config_path, server=server)
        client_config = read_client_config(client_config_path, base_directory=directory)
        settings = load_backup_set(set_file, server=state.fqdn, server_ip=state.ip, client_config=client_config)
        retry_seconds = backup_retry_seconds(client_config)
        scripts = cast("dict[str, list[str]]", settings.get("scripts", {}))
        snapshot_id = None
        prune_status = PruneStatus.OK
        try:
            await _run_scripts(directory, "before-backup", scripts.get("before-backup", []))
            while True:
                try:
                    encryption_key = await BackupOperations.unlock_key(state, set_id, command=command)
                except ServerBusyError:
                    await asyncio.sleep(retry_seconds)
                else:
                    break
            key_id = state.key_id_for_set(set_id)
            id_hash = state.backup_set_hashes[name]
            cache_path = Path.home() / ".cache" / "8472backup" / f"files-v1-{state.client_id}-{set_id}-{key_id}-{id_hash.value}.sqlite3"
            snapshot_id, prune_status = await BackupOperations.upload_backup(
                set_file,
                set_id,
                encryption_key,
                client_id=state.client_id,
                key_id=key_id,
                id_hash=id_hash,
                command=command,
                settings=settings,
                client_config=client_config,
                comment=comment,
                cache_path=cache_path,
                use_file_cache=use_file_cache,
            )
            return snapshot_id
        except BackupCleanupRequiredError as blocked:
            set_option = [f"--set={name}"] if name.startswith("-") else ["--set", name]
            cleanup = shlex.join(["8472backup", "cleanup", *set_option, "--server", server or state.fqdn or state.ip])
            raise ValueError(f"An interrupted backup run for {name!r} requires cleanup.\nRun: {cleanup}") from blocked
        finally:
            cleanup_error = await _run_scripts(directory, "after-backup", scripts.get("after-backup", []))
            if snapshot_id is None or cleanup_error is not None:
                if error := await _run_scripts(directory, "on-error", scripts.get("on-error", [])):
                    Log.error("%s", error)
            if cleanup_error is not None:
                if snapshot_id is not None:
                    raise ValueError(f"{cleanup_error}. Snapshot {snapshot_id} was committed.") from cleanup_error
                Log.error("%s", cleanup_error)
            if snapshot_id is not None:
                Log.info("Committed snapshot %s for backup set %r.", snapshot_id, name)
                if prune_status != PruneStatus.OK:
                    set_option = [f"--set={name}"] if name.startswith("-") else ["--set", name]
                    target = ["--server", server] if server is not None else []
                    retry = shlex.join(["8472backup", "prune", *set_option, *target])
                    issue = "deferred because server memory was busy" if prune_status == PruneStatus.DEFERRED else "failed"
                    Log.warning("Prune %s. To retry, run `%s`.", issue, retry)

    @staticmethod
    async def upload_backup(
        set_file: Path,
        backup_set_id: UUID,
        encryption_key: bytes,
        *,
        client_id: UUID,
        key_id: UUID,
        id_hash: ObjectIdHash,
        server: str | None = None,
        command: list[str],
        settings: dict[str, object] | None = None,
        client_config: dict[str, dict[str, object]] | None = None,
        comment: str | None = None,
        cache_path: Path | None = None,
        use_file_cache: bool = True,
    ) -> tuple[UUID, PruneStatus]:
        """Upload requested bodies and return the committed UUID and prune status."""
        from p8472backup.client.chunker._fastcdc import MAX_CHUNK_SIZE
        from p8472backup.client.encryption import WriteSession, derive_id_key

        if client_config is None:
            client_config = read_client_config(find_client_config(), base_directory=set_file.parent)
        retry_seconds = backup_retry_seconds(client_config)
        if settings is None:
            settings = load_backup_set(set_file, server=server, client_config=client_config)
        compression_settings = cast("dict[str, object]", settings["compression"])
        compression = COMPRESSION_ALGORITHMS[cast("str", compression_settings["algorithm"])]
        pad = cast("bool", compression_settings.get("padding", False))
        retention = cast("dict[str, int]", settings.get("retention", {}))
        prune = "".join(f"{count}{RETENTION_SUFFIXES[unit]}" for unit, count in retention.items() if count)
        auto_cleanup = cast("dict[str, bool]", settings.get("cleanup", {})).get("auto-cleanup", False)
        start = _backup_start(backup_set_id, prune, auto_cleanup, comment=comment)
        id_key = derive_id_key(encryption_key, client_id=client_id, key_id=key_id, id_hash=id_hash)
        session = WriteSession(encryption_key, client_id=client_id, key_id=key_id)

        def seal(identity: tuple[int, ObjectId], content: ArchiveContent) -> tuple[bytes, bytes]:
            nonlocal session
            try:
                obj, body = session.encrypt_content(content, id_key, compression=compression, pad=pad, identity=identity)
            except OverflowError:
                session = WriteSession(encryption_key, client_id=client_id, key_id=key_id)
                obj, body = session.encrypt_content(content, id_key, compression=compression, pad=pad, identity=identity)
            return obj.to_header(), body

        window = min(backup_batch_window(client_config), _ANNOUNCEMENT_BUFFER_BYTES // MAX_ANNOUNCEMENT_BYTES)
        headroom = client_rss_headroom(client_config)
        # Leave room for the chunker buffer and for compression and encryption copies.
        buffer_budget = max(1, min(MAX_UPLOAD_BATCH_BYTES, (headroom - MAX_CHUNK_SIZE) // 3))
        batch_budget = buffer_budget // window
        pending: list[tuple[FrameHeader, dict[ObjectId, tuple[int, ArchiveContent | CachedChunk]]]] = []
        batch: dict[ObjectId, tuple[int, ArchiveContent | CachedChunk]] = {}
        buffered = batch_size = 0

        async with AsyncExitStack() as connections:
            while True:
                connection = await connections.enter_async_context(ClientConnection.open(command))
                try:
                    await connection.request(Action.BACKUP, 0, payload=start, sub_action=BackupSubAction.START, timeout=_BACKUP_ADMISSION_TIMEOUT)
                except ServerBusyError:
                    await connections.aclose()
                    await asyncio.sleep(retry_seconds)
                else:
                    break

            file_cache = connections.enter_context(closing(FileCache(cache_path, enabled=use_file_cache))) if cache_path is not None else None
            last_transfer = monotonic()

            async def upload_pending() -> None:
                nonlocal buffered, last_transfer
                # All announcement replies precede the replies to the upload frames.
                requests = [await _read_missing_ids(connection, frame, group) for frame, group in pending]
                for (_, group), missing in zip(pending, requests, strict=True):
                    blocks: list[bytes] = []
                    for object_id in missing:
                        object_type, content = group[object_id]
                        if isinstance(content, CachedChunk):
                            content = _read_cached_chunk(content, object_id, id_key, id_hash)
                        blocks.extend(seal((object_type, object_id), content))
                    if blocks:
                        await connection.request(Action.BACKUP, 0, payload=tuple(blocks), sub_action=BackupSubAction.UPLOAD_OBJECTS, timeout=60)
                        last_transfer = monotonic()
                pending.clear()
                buffered = batch_size

            async def announce_batch() -> None:
                nonlocal batch, batch_size, last_transfer
                if batch:
                    request = await connection.send_request(Action.BACKUP, payload=b"".join(batch), sub_action=BackupSubAction.ANNOUNCE_OBJECTS)
                    last_transfer = monotonic()
                    pending.append((request, batch))
                    batch, batch_size = {}, 0
                    if len(pending) == window:
                        await upload_pending()

            with closing(BackupOperations._iter_snapshot_contents(set_file, settings, id_key, id_hash, file_cache=file_cache)) as contents:
                for identity, content, size in contents:
                    object_type, object_id = identity
                    if object_type == TYPE_SNAPSHOT:
                        await announce_batch()
                        await upload_pending()
                        receipt = await connection.request(Action.BACKUP, BACKUP_FINISH_REPLY_BYTES, payload=seal(identity, cast("ArchiveContent", content)), sub_action=BackupSubAction.FINISH, close_input=True, timeout=None)
                        if len(receipt) != BACKUP_FINISH_REPLY_BYTES:
                            raise ValueError("Invalid backup completion response length")
                        snapshot_id = UUID(bytes=receipt[:UUID_BYTES])
                        prune_status = PruneStatus(receipt[UUID_BYTES])
                        if file_cache is not None:
                            file_cache.publish()
                        return snapshot_id, prune_status
                    # Identical chunks can leave the batch unchanged while the server waits for a frame.
                    if (batch or pending) and monotonic() - last_transfer >= _BACKUP_BATCH_FLUSH_SECONDS:
                        await announce_batch()
                        await upload_pending()
                    if object_id in batch:
                        continue
                    if pad:
                        size = HEADER_SIZE + padme_size(size - HEADER_SIZE)
                    if batch and (len(batch) == MAX_ANNOUNCED_OBJECTS or batch_size + size > batch_budget):
                        await announce_batch()
                    if pending and buffered + size > buffer_budget:
                        await upload_pending()
                    batch[object_id] = (object_type, content)
                    batch_size += size
                    buffered += size
                    await asyncio.sleep(0)
        raise ValueError("Backup input ended before the final snapshot root")

    @staticmethod
    async def announce_objects(
        set_file: Path, backup_set_id: UUID, id_key: bytes, *, prune: str, auto_cleanup: bool = False, server: str | None = None, command: list[str], id_hash: ObjectIdHash = ObjectIdHash.SHA256
    ) -> AsyncGenerator[tuple[ObjectId, ...]]:
        """Start a backup connection and yield newly requested IDs for each batch."""
        if not id_key:
            raise ValueError("An object ID key is required")
        start = _backup_start(backup_set_id, prune, auto_cleanup)
        window = min(backup_batch_window(read_client_config(find_client_config())), _ANNOUNCEMENT_BUFFER_BYTES // MAX_ANNOUNCEMENT_BYTES)
        slots = asyncio.BoundedSemaphore(window)
        pending: asyncio.Queue[tuple[FrameHeader, bytes] | None] = asyncio.Queue()
        async with ClientConnection.open(command) as connection:
            await connection.request(Action.BACKUP, 0, payload=start, sub_action=BackupSubAction.START, timeout=_BACKUP_ADMISSION_TIMEOUT)

            async def send_batches() -> None:
                """Fill free slots while the receiver reads replies."""
                try:
                    with closing(BackupOperations.backup(set_file, server=server)) as chunks:
                        while True:
                            await slots.acquire()
                            batch: list[ObjectId] = []
                            for _, chunk in islice(chunks, MAX_ANNOUNCED_OBJECTS):
                                batch.append(identify_content(id_key, TYPE_DATA, chunk, id_hash=id_hash))
                                await asyncio.sleep(0)
                            if not batch:
                                slots.release()
                                return
                            payload = b"".join(batch)
                            request = await connection.send_request(Action.BACKUP, payload=payload, sub_action=BackupSubAction.ANNOUNCE_OBJECTS)
                            pending.put_nowait((request, payload))
                finally:
                    pending.put_nowait(None)

            sender = asyncio.create_task(send_batches(), name="backup-announcements")
            try:
                while (announcement := await pending.get()) is not None:
                    request, payload = announcement
                    missing_ids = await _read_missing_ids(connection, request, read_object_ids(payload))
                    slots.release()
                    yield missing_ids
                await sender
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            await connection.finish(Action.BACKUP)

    @staticmethod
    def list(*, server: str | None, name: str | None, newest: str | None = None) -> None:
        """Print the server listing with optional set and newest-window filters."""
        request = {} if name is None else {"name": name}
        if newest is not None:
            parse_newest(newest)
            request["newest"] = newest
        payload = dumps(request).encode("utf-8")
        if len(payload) > MAX_SET_REQUEST_BYTES:
            raise ValueError("List request exceeds the maximum size")
        with locked_client_state(server) as (_, state, _):
            command = ClientConnection.ssh_command_for_state(state)
        response = asyncio.run(ClientConnection.exchange(Action.LIST, MAX_LIST_BYTES, payload=payload, command=command))
        listing = response.decode("utf-8")
        if not listing or not listing.replace("\n", "").isprintable():
            raise ValueError("Invalid list response text")
        print(listing)

    @staticmethod
    def prune(*, server: str | None, name: str | None, dry_run: bool = False) -> None:
        """Apply the server's retention rules or print the deletion candidates."""
        request: dict[str, str | bool] = {}
        if name is not None:
            request["name"] = name
        if dry_run:
            request["dry_run"] = True
        payload = dumps(request).encode("utf-8")
        if len(payload) > MAX_SET_REQUEST_BYTES:
            raise ValueError("Prune request exceeds the maximum size")
        with locked_client_state(server) as (_, state, _):
            command = ClientConnection.ssh_command_for_state(state)
        scope = repr(name) if name is not None else "all active backup sets"
        if dry_run:
            response = asyncio.run(ClientConnection.exchange(Action.PRUNE, MAX_LIST_BYTES, payload=payload, command=command, timeout=None))
            snapshots = [str(UUID(line)) for line in response.decode("ascii").split("\n")] if response else []
            if snapshots:
                print("\n".join(snapshots))
            Log.info("Dry run for %s: %d snapshot%s would be removed.", scope, len(snapshots), "" if len(snapshots) == 1 else "s")
        else:
            removed = int(asyncio.run(_maintenance_result(Action.PRUNE, command, payload=payload)))
            Log.info("Removed %d snapshot%s from %s.", removed, "" if removed == 1 else "s", scope)

    @staticmethod
    def cleanup(*, server: str | None, name: str | None) -> None:
        """Clean up interrupted backup runs on the selected server."""
        payload = dumps({} if name is None else {"name": name}).encode("utf-8")
        if len(payload) > MAX_SET_REQUEST_BYTES:
            raise ValueError("Cleanup request exceeds the maximum size")
        with locked_client_state(server) as (_, state, _):
            command = ClientConnection.ssh_command_for_state(state)
        removed = int(asyncio.run(_maintenance_result(Action.CLEANUP, command, payload=payload)))
        scope = repr(name) if name is not None else "all active backup sets"
        Log.info("Cleaned up %d interrupted backup run%s in %s.", removed, "" if removed == 1 else "s", scope)

    @staticmethod
    def compact(*, server: str | None) -> None:
        """Reclaim unused pack space in the selected server's repository."""
        with locked_client_state(server) as (_, state, _):
            command = ClientConnection.ssh_command_for_state(state)
        report = asyncio.run(_maintenance_result(Action.COMPACT, command))
        Log.info("%s", report)


async def _maintenance_result(action: Action, command: list[str], *, payload: bytes = b"") -> str:
    """Run maintenance once and validate its report."""
    response = await ClientConnection.exchange(action, MAX_MAINTENANCE_REPORT_BYTES, payload=payload, command=command, timeout=None)
    report = response.decode("ascii")
    if not (report.isprintable() if action == Action.COMPACT else report.isdecimal()):
        raise ValueError(f"Invalid {action.name.lower()} result")
    return report
