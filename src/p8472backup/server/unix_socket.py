"""Provide the local Unix socket for the server process."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import socket
import stat
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator, Iterator
from contextlib import ExitStack, asynccontextmanager, closing, suppress
from contextvars import copy_context
from dataclasses import replace
from fcntl import LOCK_EX, LOCK_NB, flock
from io import BytesIO
from ipaddress import ip_address
from pathlib import Path
from tempfile import TemporaryFile
from time import monotonic
from typing import TYPE_CHECKING, BinaryIO
from uuid import UUID, uuid4

from p8472backup.archive.objects import ENCRYPTED_BODY_OVERHEAD, HEADER_SIZE, MAX_OBJECT_BODY_SIZE, OBJECT_ID_SIZE, TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT, Object
from p8472backup.common.error import BackupCleanupRequiredError, InconsistentStateError, MemoryBusyError, MemoryLimitError, RepositoryBusyError, ServerBusyError
from p8472backup.common.log import Log
from p8472backup.protocol import header
from p8472backup.protocol.backup import MAX_ANNOUNCEMENT_BYTES, MAX_UPLOAD_BATCH_BYTES, read_object_ids
from p8472backup.protocol.protected_key import ProtectedKey
from p8472backup.server.memory import MemoryReservation
from p8472backup.server.metrics import current_metrics


if TYPE_CHECKING:
    from p8472backup.server.server_facade import ServerFacade
    from p8472backup.server.snapshot_reader import SnapshotReader
    from p8472backup.server.snapshot_writer import SnapshotWriter


DEFAULT_SOCKET_PATH = Path("/run/user") / str(os.geteuid()) / "8472backup.sock"
_OBJECT_IO_BLOCK_SIZE = 64 * 1024
_SNAPSHOT_IO_BLOCK_SIZE = 256 * 1024


@asynccontextmanager
async def open_unix_socket(path: Path, *, facade: ServerFacade | None = None) -> AsyncGenerator[None]:
    """Listen on a socket owned by the server user for the duration of the context."""
    connections: set[asyncio.StreamWriter] = set()
    closing = False
    init_lock = asyncio.Lock()

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> Coroutine[None, None, None] | None:
        if closing:
            writer.close()
            return None
        connections.add(writer)
        return _handle_connection(reader, writer, connections, facade, init_lock)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            directory = os.fstat(directory_fd)
            if directory.st_uid != os.geteuid() or directory.st_mode & 0o022:
                raise PermissionError(f"Unix socket directory must be owned and writable only by the server user: {path.parent}")
            # Serialize cleanup and startup so a newly bound socket is never mistaken for a stale one.
            flock(directory_fd, LOCK_EX | LOCK_NB)
            _remove_stale_socket(path)
            listener.bind(str(path))
            bound_path = path.lstat()
            try:
                path.chmod(0o600)
                server = await asyncio.start_unix_server(accept, sock=listener)
            except BaseException:
                _unlink_socket(path, bound_path)
                raise
        finally:
            os.close(directory_fd)

        async with server:
            try:
                yield
            finally:
                closing = True
                try:
                    # Keep the listener active until its pathname has been removed.
                    _unlink_socket(path, bound_path)
                finally:
                    asyncio.get_running_loop().remove_reader(listener.fileno())
                    for connection in connections:
                        connection.close()
                    # Let sockets already accepted by the selector attach before closing the server.
                    await asyncio.sleep(0)


def _remove_stale_socket(path: Path) -> None:
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(existing.st_mode):
        raise FileExistsError(errno.EEXIST, "Unix socket path is occupied by another file", path)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.setblocking(False)
        result = probe.connect_ex(str(path))
    if result == errno.ENOENT:
        return
    if result != errno.ECONNREFUSED:
        raise OSError(result or errno.EADDRINUSE, "Unix socket path is already in use", path)

    if _unlink_socket(path, existing):
        Log.warning("Removed stale Unix socket path=%s", path)


def _unlink_socket(path: Path, expected: os.stat_result) -> bool:
    with suppress(FileNotFoundError):
        if os.path.samestat(expected, path.lstat()):
            path.unlink()
            return True
    return False


async def _handle_connection(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    connections: set[asyncio.StreamWriter],
    facade: ServerFacade | None,
    init_lock: asyncio.Lock,
) -> None:
    try:
        request = await header.FrameHeader.read_from(reader)
        authenticated_id: UUID | None = None
        client_ip = None
        if request.action == header.Action.INIT and request.sub_action == header.InitSubAction.IDENTIFY:
            address_length = request.payload_length - header.CLIENT_ID_BYTES
            if request.protocol_version != header.PROTOCOL_VERSION or request.request_id != 0 or address_length not in (0, 4, 16):
                raise ValueError("Invalid connector identity header")
            async with asyncio.timeout(10):
                identity = await reader.readexactly(request.payload_length)
                authenticated_id = UUID(bytes=identity[: header.CLIENT_ID_BYTES])
                if address_length:
                    client_ip = ip_address(identity[header.CLIENT_ID_BYTES :])
                request = await header.FrameHeader.read_from(reader)

        try:
            action_name = header.Action(request.action).name
        except ValueError:
            action_name = f"UNKNOWN({request.action})"
        peer = f" client_ip={client_ip}" if client_ip is not None else ""
        Log.info("Unix socket request protocol_version=%d action=%s request_id=%d%s", request.protocol_version, action_name, request.request_id, peer)
        if request.protocol_version != header.PROTOCOL_VERSION:
            raise ValueError(f"Unsupported protocol version {request.protocol_version}")

        response_sub_action = request.sub_action
        match request.action:
            case header.Action.VERSION:
                if request.sub_action != header.NO_SUB_ACTION or request.payload_length != 0:
                    raise ValueError("Invalid version request header")

                from p8472backup.server.server_facade import ServerFacade

                payload = ServerFacade.version().encode("utf-8")
                if not 0 < len(payload) <= header.MAX_VERSION_BYTES:
                    raise ValueError("Invalid server version length")
            case header.Action.INIT if request.sub_action == header.InitSubAction.REGISTER:
                if not 0 < request.payload_length <= header.MAX_INIT_BYTES:
                    raise ValueError("Invalid init request header")
                if authenticated_id is None:
                    Log.warning("Repository initialization denied request_id=%d", request.request_id)
                    payload = b"Repository initialization is not authorized on this connection"
                elif facade is None:
                    Log.warning("Repository initialization requires storage.storage_root")
                    payload = b"storage.storage_root is not configured on the server"
                else:
                    async with asyncio.timeout(10):
                        data = await reader.readexactly(request.payload_length)
                    if init_lock.locked():
                        payload = b"Repository initialization is busy; retry later"
                    else:
                        async with init_lock:
                            # The repository service performs synchronous storage I/O.
                            payload = await asyncio.to_thread(_init_repository, facade, data, authenticated_id)
                if payload:
                    response_sub_action = header.InitSubAction.ERROR
            case header.Action.INIT:
                raise ValueError("Invalid init sub-action")
            case header.Action.ADD_SET | header.Action.REMOVE_SET:
                removing = request.action == header.Action.REMOVE_SET
                operation = "remove-set" if removing else "add-set"
                if request.sub_action != header.NO_SUB_ACTION or not 0 < request.payload_length <= header.MAX_SET_REQUEST_BYTES:
                    raise ValueError(f"Invalid {operation} request header")
                response_sub_action = header.ERROR_SUB_ACTION
                if authenticated_id is None:
                    Log.warning("Backup set operation denied action=%s request_id=%d", action_name, request.request_id)
                    verb = "Removing" if removing else "Adding"
                    payload = f"{verb} a backup set is not authorized on this connection".encode("ascii")
                elif facade is None:
                    Log.warning("Backup set operation requires storage.storage_root action=%s", action_name)
                    payload = b"storage.storage_root is not configured on the server"
                else:
                    async with asyncio.timeout(10):
                        data = await reader.readexactly(request.payload_length)
                    operation_handler = _remove_set if removing else _add_set
                    response_sub_action, payload = await asyncio.to_thread(operation_handler, facade, data, authenticated_id)
            case header.Action.REMOVE_REPO:
                if request.sub_action != header.NO_SUB_ACTION or request.payload_length != 0:
                    raise ValueError("Invalid remove-repo request header")
                response_sub_action = header.ERROR_SUB_ACTION
                if authenticated_id is None:
                    Log.warning("Repository removal denied request_id=%d", request.request_id)
                    payload = b"Removing the repository is not authorized on this connection"
                elif facade is None:
                    Log.warning("Repository removal requires storage.storage_root")
                    payload = b"storage.storage_root is not configured on the server"
                else:
                    try:
                        await asyncio.to_thread(facade.remove_repository, authenticated_id)
                    except FileNotFoundError:
                        payload = b"Backup repository not found on the server"
                    except OSError, ValueError, InconsistentStateError, MemoryLimitError:
                        payload = b"Repository removal failed"
                    else:
                        response_sub_action = header.NO_SUB_ACTION
                        payload = b""
            case header.Action.REMOVE_SNAPSHOT:
                from p8472backup.server.snapshot_service import SnapshotNotPublishedError, SnapshotProtectedError
                from p8472backup.server.trusted_time import TrustedTimeError

                if request.sub_action != header.NO_SUB_ACTION or request.payload_length != header.UUID_BYTES:
                    raise ValueError("Invalid remove-snapshot request header")
                response_sub_action = header.ERROR_SUB_ACTION
                if authenticated_id is None:
                    Log.warning("Snapshot removal denied request_id=%d", request.request_id)
                    payload = b"Removing a snapshot is not authorized on this connection"
                elif facade is None:
                    Log.warning("Snapshot removal requires storage.storage_root")
                    payload = b"storage.storage_root is not configured on the server"
                else:
                    async with asyncio.timeout(10):
                        snapshot_id = UUID(bytes=await reader.readexactly(request.payload_length))
                    try:
                        await asyncio.to_thread(facade.remove_snapshot, authenticated_id, snapshot_id)
                    except SnapshotNotPublishedError:
                        payload = b"Snapshot not found on the server"
                    except FileNotFoundError:
                        payload = b"Backup repository or snapshot metadata not found on the server"
                    except SnapshotProtectedError as error:
                        payload = str(error).encode("ascii")
                    except BlockingIOError:
                        payload = b"Backup repository is busy; retry later"
                    except TrustedTimeError as error:
                        Log.warning("Snapshot removal failed client_id=%s snapshot_id=%s reason=%s", authenticated_id, snapshot_id, error)
                        payload = b"Trusted server time is unavailable"
                    except OSError, ValueError, InconsistentStateError, MemoryLimitError:
                        payload = b"Snapshot removal failed"
                    else:
                        response_sub_action = header.NO_SUB_ACTION
                        payload = b""
            case header.Action.LIST | header.Action.REPO_INFO:
                action = header.Action(request.action)
                listing = action == header.Action.LIST
                operation = "Snapshot listing" if listing else "Repository info"
                if request.sub_action != header.NO_SUB_ACTION or not 0 < request.payload_length <= header.MAX_SET_REQUEST_BYTES:
                    raise ValueError(f"Invalid {action.name.lower().replace('_', '-')} request header")
                response_sub_action = header.ERROR_SUB_ACTION
                if authenticated_id is None:
                    Log.warning("%s denied request_id=%d", operation, request.request_id)
                    payload = b"Listing snapshots is not authorized on this connection" if listing else b"Reading repository info is not authorized on this connection"
                elif facade is None:
                    Log.warning("%s requires storage.storage_root", operation)
                    payload = b"storage.storage_root is not configured on the server"
                else:
                    async with asyncio.timeout(10):
                        data = await reader.readexactly(request.payload_length)
                    response_sub_action, payload = await asyncio.to_thread(_repository_report, facade, data, authenticated_id, action)
            case header.Action.SNAPSHOT_INFO:
                if request.sub_action != header.NO_SUB_ACTION or request.payload_length != 2 * header.UUID_BYTES:
                    raise ValueError("Invalid snapshot-info request header")
                response_sub_action = header.ERROR_SUB_ACTION
                if authenticated_id is None:
                    Log.warning("Snapshot info denied request_id=%d", request.request_id)
                    payload = b"Reading snapshot info is not authorized on this connection"
                elif facade is None:
                    payload = b"storage.storage_root is not configured on the server"
                else:
                    async with asyncio.timeout(10):
                        selection = await reader.readexactly(request.payload_length)
                    set_id = UUID(bytes=selection[: header.UUID_BYTES])
                    snapshot_id = UUID(bytes=selection[header.UUID_BYTES :])
                    try:
                        exclusive_bytes = await asyncio.to_thread(facade.snapshot_exclusive_bytes, authenticated_id, set_id, snapshot_id)
                        payload = exclusive_bytes.to_bytes(header.SNAPSHOT_INFO_REPLY_BYTES, "big")
                    except FileNotFoundError:
                        payload = b"Snapshot or repository data is unavailable"
                    except BlockingIOError:
                        payload = b"Backup repository is busy; retry later"
                    except OSError, ValueError, OverflowError, InconsistentStateError, MemoryLimitError:
                        payload = b"Snapshot storage usage could not be calculated"
                    else:
                        response_sub_action = header.NO_SUB_ACTION
            case header.Action.PRUNE | header.Action.CLEANUP:
                action = header.Action(request.action)
                operation = action.name.capitalize()
                if request.sub_action != header.NO_SUB_ACTION or not 0 < request.payload_length <= header.MAX_SET_REQUEST_BYTES:
                    raise ValueError(f"Invalid {operation.lower()} request header")
                response_sub_action = header.ERROR_SUB_ACTION
                if authenticated_id is None:
                    Log.warning("%s denied request_id=%d", operation, request.request_id)
                    payload = b"Pruning snapshots is not authorized on this connection" if action == header.Action.PRUNE else b"Cleaning up backup runs is not authorized on this connection"
                elif facade is None:
                    Log.warning("%s requires storage.storage_root", operation)
                    payload = b"storage.storage_root is not configured on the server"
                else:
                    async with asyncio.timeout(10):
                        data = await reader.readexactly(request.payload_length)
                    response_sub_action, payload = await asyncio.to_thread(_run_set_maintenance, facade, data, authenticated_id, action)
            case header.Action.COMPACT:
                from p8472backup.server.trusted_time import TrustedTimeError

                if request.sub_action != header.NO_SUB_ACTION or request.payload_length != 0:
                    raise ValueError("Invalid compact request header")
                response_sub_action = header.ERROR_SUB_ACTION
                if authenticated_id is None:
                    Log.warning("Compaction denied request_id=%d", request.request_id)
                    payload = b"Compacting the repository is not authorized on this connection"
                elif facade is None:
                    Log.warning("Compaction requires storage.storage_root")
                    payload = b"storage.storage_root is not configured on the server"
                else:
                    try:
                        report = await asyncio.to_thread(facade.compact, authenticated_id)
                    except FileNotFoundError:
                        payload = b"Backup repository not found on the server"
                    except BlockingIOError:
                        payload = b"Repository maintenance is busy; retry later"
                    except TrustedTimeError as error:
                        Log.warning("Compaction failed client_id=%s reason=%s", authenticated_id, error)
                        payload = b"Trusted server time is unavailable"
                    except OSError, ValueError, InconsistentStateError, MemoryLimitError:
                        payload = b"Repository compaction failed"
                    else:
                        response_sub_action = header.NO_SUB_ACTION
                        payload = report.encode("ascii")
            case header.Action.BACKUP:
                await _receive_backup(reader, writer, request, facade, authenticated_id)
                return
            case header.Action.CHECK if request.sub_action in (header.CheckSubAction.REPOSITORY, header.CheckSubAction.SNAPSHOTS):
                if request.payload_length and (request.sub_action == header.CheckSubAction.REPOSITORY or request.payload_length > header.MAX_SET_REQUEST_BYTES):
                    raise ValueError("Invalid check request header")
                response_sub_action = header.ERROR_SUB_ACTION
                if authenticated_id is None:
                    Log.warning("Check denied request_id=%d", request.request_id)
                    payload = b"Checking the repository is not authorized on this connection"
                elif facade is None:
                    Log.warning("Check requires storage.storage_root")
                    payload = b"storage.storage_root is not configured on the server"
                else:
                    async with asyncio.timeout(10):
                        data = await reader.readexactly(request.payload_length)
                    response_sub_action, payload = await asyncio.to_thread(_check_repository, facade, authenticated_id, request.sub_action, data)
            case header.Action.RECOVER | header.Action.RESTORE | header.Action.CHECK:
                await _serve_snapshot(reader, writer, request, facade, authenticated_id)
                return
            case header.Action.MOUNT:
                from p8472backup.server.memory import operation_memory

                with operation_memory(reserve_io=False):
                    await _serve_mount(reader, writer, request, facade, authenticated_id)
                return
            case header.Action.GET_PROTECTED_KEY:
                await _serve_protected_key(reader, writer, request, facade, authenticated_id, standalone=True)
                return
            case _:
                raise ValueError(f"Unsupported action {request.action}")
        await _reply(writer, request, response_sub_action, payload)
    except asyncio.IncompleteReadError as error:
        if error.partial:
            Log.warning("Incomplete Unix socket request")
    except (OSError, ValueError) as error:
        Log.warning("Unix socket request failed: %s", error)
    finally:
        writer.close()
        connections.discard(writer)
        with suppress(ConnectionError):
            await writer.wait_closed()


async def _reply(writer: asyncio.StreamWriter, request: header.FrameHeader, sub_action: int, payload: bytes) -> None:
    """Send the response with the request's correlation ID."""
    writer.write(replace(request, sub_action=sub_action, payload_length=len(payload)).to_bytes() + payload)
    await writer.drain()


async def _wait_for_mount(facade: ServerFacade, client_id: UUID) -> None:
    """Wait for an active mount without reserving a worker or a backup slot."""
    if client_id not in facade.active_mounts:
        return
    timeout = facade.mount_idle_timeout + header.BACKUP_LOCK_GRACE
    try:
        async with asyncio.timeout(timeout):
            while released := facade.active_mounts.get(client_id):
                await released.wait()
    except TimeoutError:
        raise ValueError(f"Mount still holds the repository lock after {timeout} s") from None


async def _serve_protected_key(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    request: header.FrameHeader,
    facade: ServerFacade | None,
    client_id: UUID | None,
    *,
    standalone: bool = False,
    expected_set: bytes | None = None,
    snapshot: SnapshotReader | None = None,
) -> bool:
    """Reply to a standalone or in-session key request for the authenticated client."""
    if (request.protocol_version, request.action, request.sub_action, request.payload_length) != (header.PROTOCOL_VERSION, header.Action.GET_PROTECTED_KEY, header.NO_SUB_ACTION, header.UUID_BYTES):
        raise ValueError("Invalid protected key request header")
    response_sub_action = header.ERROR_SUB_ACTION
    if client_id is None:
        Log.warning("Protected key request denied request_id=%d", request.request_id)
        payload = b"Retrieving a protected key is not authorized on this connection"
    elif facade is None:
        Log.warning("Protected key retrieval requires storage.storage_root")
        payload = b"storage.storage_root is not configured on the server"
    else:
        async with asyncio.timeout(10):
            data = await reader.readexactly(header.UUID_BYTES)
        if expected_set is not None and data != expected_set:
            raise ValueError("Protected key request does not match the selected backup set")
        try:
            if snapshot is not None:
                protected_key = await asyncio.to_thread(snapshot.get_protected_key, UUID(bytes=data))
            else:
                if standalone:
                    await _wait_for_mount(facade, client_id)
                protected_key = await asyncio.to_thread(facade.get_protected_key, client_id, UUID(bytes=data))
        except RepositoryBusyError, ServerBusyError:
            response_sub_action = header.WAIT_SUB_ACTION
            payload = b""
        except (FileNotFoundError, ValueError, InconsistentStateError) as error:
            payload = str(error).encode("utf-8")
        except OSError, MemoryLimitError:
            payload = b"Protected key retrieval failed"
        else:
            response_sub_action = header.NO_SUB_ACTION
            payload = json.dumps(protected_key.to_record()).encode("ascii")
    await _reply(writer, request, response_sub_action, payload)
    return response_sub_action == header.NO_SUB_ACTION


async def _serve_mount(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, request: header.FrameHeader, facade: ServerFacade | None, client_id: UUID | None) -> None:
    """Keep one verified reader until the snapshot changes or the mount goes idle."""
    from p8472backup.server.snapshot_service import MountCatalogueCache, SnapshotNotPublishedError

    if client_id is None or facade is None:
        Log.warning("Mount denied request_id=%d", request.request_id)
        await _reply(writer, request, header.ERROR_SUB_ACTION, b"Mounting is not authorized on this connection")
        return

    cache = MountCatalogueCache()
    loop = asyncio.get_running_loop()
    # The operation's memory reservations use ContextVar tokens. Enter and exit
    # the reader in the same context even when requests use different workers.
    context = copy_context()
    stack = ExitStack()
    scope: bytes | None = None
    snapshot: SnapshotReader | None = None

    def release() -> None:
        nonlocal snapshot, scope
        if scope is not None:
            try:
                context.run(stack.close)
            finally:
                snapshot = scope = None
                facade.active_mounts.pop(client_id).set()

    def prepare() -> bytes | list[tuple[bytes, BinaryIO, int, int]]:
        nonlocal snapshot
        catalogue_cache: MountCatalogueCache | None = cache
        while True:
            try:
                if scope is not None and snapshot is None:
                    set_id = UUID(bytes=scope[: header.UUID_BYTES])
                    snapshot_id = UUID(bytes=scope[header.UUID_BYTES :])
                    log_access = request.sub_action == header.MountSubAction.ROOT
                    snapshot = stack.enter_context(facade.mount(client_id, set_id, snapshot_id, log_access=log_access, catalogue_cache=catalogue_cache))
                return _mount_response(facade, client_id, request, payload, snapshot)
            except MemoryBusyError:
                # Retry once without the optional lookup table, even if it was
                # the batch workspace that ran out of budget after opening.
                stack.close()
                snapshot = None
                cache.clear()
                if not cache.index_buckets.clear():
                    raise
                catalogue_cache = None
            finally:
                if snapshot is not None:
                    snapshot.close_pack()

    try:
        while True:
            length = request.payload_length
            pair_size = 2 * header.UUID_BYTES
            match request.sub_action:
                case header.MountSubAction.LIST:
                    valid_length = length == 0
                case header.MountSubAction.ROOT:
                    valid_length = length == pair_size
                case header.MountSubAction.OBJECT:
                    valid_length = length == pair_size + OBJECT_ID_SIZE
                case header.MountSubAction.METADATA_SCAN:
                    valid_length = length == pair_size + header.MOUNT_CURSOR_BYTES
                case header.MountSubAction.METADATA_BATCH | header.MountSubAction.DATA_BATCH | header.MountSubAction.CHUNK_BATCH:
                    ids_size = length - pair_size
                    max_ids = header.MAX_MOUNT_BATCH_IDS
                    if request.sub_action == header.MountSubAction.CHUNK_BATCH:
                        max_ids = header.MAX_MOUNT_CHUNKS
                    valid_length = 0 < ids_size <= max_ids * OBJECT_ID_SIZE and ids_size % OBJECT_ID_SIZE == 0
                case _:
                    valid_length = False
            if (request.protocol_version, request.action) != (header.PROTOCOL_VERSION, header.Action.MOUNT) or not valid_length:
                await _reply(writer, request, header.ERROR_SUB_ACTION, b"Invalid mount request header")
                return
            async with asyncio.timeout(10):
                payload = await reader.readexactly(length)
            try:
                selected = payload[:pair_size] or None
                if scope != selected:
                    release()
                    if selected is not None:
                        if client_id in facade.active_mounts:
                            raise BlockingIOError
                        facade.active_mounts[client_id] = asyncio.Event()
                        scope = selected
                worker = loop.run_in_executor(None, context.run, prepare)
                try:
                    reply = await asyncio.shield(worker)
                except asyncio.CancelledError:
                    # Do not unlock while a cancelled request is still reading packs.
                    pending = await worker
                    if not isinstance(pending, bytes):
                        for _, source, _, _ in pending:
                            source.close()
                    raise
                finally:
                    del worker
            except SnapshotNotPublishedError:
                release()
                await _reply(writer, request, header.ERROR_SUB_ACTION, header.MOUNT_SNAPSHOT_UNAVAILABLE.encode("ascii"))
            except BlockingIOError:
                release()
                await _reply(writer, request, header.ERROR_SUB_ACTION, header.MOUNT_REPOSITORY_BUSY.encode("ascii"))
            except (OSError, ValueError, InconsistentStateError, MemoryLimitError) as error:
                release()
                Log.warning("Mount request failed client_id=%s request_id=%d reason=%s", client_id, request.request_id, type(error).__name__)
                await _reply(writer, request, header.ERROR_SUB_ACTION, header.MOUNT_READ_FAILED.encode("ascii"))
            else:
                async with asyncio.timeout(60):
                    if isinstance(reply, bytes):
                        await _reply(writer, request, request.sub_action, reply)
                    else:
                        try:
                            if request.sub_action != header.MountSubAction.METADATA_SCAN:
                                length = sum(len(prefix) + count for prefix, _, _, count in reply)
                                writer.write(replace(request, payload_length=length).to_bytes())
                            for prefix, source, offset, count in reply:
                                writer.write(prefix)
                                await writer.drain()
                                if await loop.sendfile(writer.transport, source, offset, count) != count:
                                    raise OSError("Truncated mount object")
                        finally:
                            for _, source, _, _ in reply:
                                source.close()
                    del reply
            while True:
                try:
                    async with asyncio.timeout(facade.mount_idle_timeout):
                        request = await header.FrameHeader.read_from(reader)
                except TimeoutError:
                    release()
                    cache.clear()
                    cache.index_buckets.clear()
                    request = await header.FrameHeader.read_from(reader)
                if request.action != header.Action.GET_PROTECTED_KEY:
                    break
                expected_set = scope[: header.UUID_BYTES] if scope is not None else None
                key = _serve_protected_key(reader, writer, request, facade, client_id, expected_set=expected_set, snapshot=snapshot)
                # Charge key decoding to the active reader, not the idle SSH connection.
                task = asyncio.create_task(key, context=context)
                try:
                    if not await asyncio.shield(task):
                        release()
                except asyncio.CancelledError:
                    await task
                    raise
    finally:
        release()


def _mount_response(facade: ServerFacade, client_id: UUID, request: header.FrameHeader, payload: bytes, snapshot: SnapshotReader | None) -> bytes | list[tuple[bytes, BinaryIO, int, int]]:
    """Read small replies or retain verified immutable pack descriptors for streaming."""
    sub_action = request.sub_action
    if sub_action == header.MountSubAction.LIST:
        groups = facade.mount_listing(client_id)
        rows: list[list[object]] = []
        for set_id, (name, snapshots) in groups.items():
            items = [[str(snapshot_id), committed_at.isoformat()] for snapshot_id, committed_at in snapshots]
            rows.append([str(set_id), name, items])
        listing = json.dumps(rows, separators=(",", ":")).encode("ascii")
        if len(listing) > header.MAX_LIST_BYTES:
            raise ValueError("Mount listing exceeds the maximum response size")
        return listing

    if snapshot is None:
        raise ValueError("Missing mount reader")
    ids = payload[2 * header.UUID_BYTES :]
    if sub_action == header.MountSubAction.METADATA_SCAN:
        return [(b"", *_mount_scan(snapshot, request, int.from_bytes(ids)))]
    if sub_action in (header.MountSubAction.METADATA_BATCH, header.MountSubAction.DATA_BATCH):
        return _read_object_records(snapshot, ids, data_batch=sub_action == header.MountSubAction.DATA_BATCH)
    objects = (snapshot.root_id,) if sub_action == header.MountSubAction.ROOT else read_object_ids(ids)
    streams: list[tuple[bytes, BinaryIO, int, int]] = []
    remaining = header.MAX_MOUNT_CHUNK_BYTES
    try:
        for object_id in objects:
            with snapshot.open_object(object_id) as (obj, source):
                if obj.length < ENCRYPTED_BODY_OVERHEAD:
                    raise ValueError("Invalid encrypted object length")
                if sub_action == header.MountSubAction.CHUNK_BATCH:
                    if obj.object_type != TYPE_DATA:
                        raise ValueError("Invalid mount data chunk")
                    remaining -= HEADER_SIZE + obj.length
                    if remaining < 0:
                        break
                # Each response owns its streams until sendfile completes.
                streams.append((obj.to_header(), os.fdopen(os.dup(source.fileno()), "rb"), source.tell(), obj.length))
        return streams or b""
    except BaseException:
        for _, stream, _, _ in streams:
            stream.close()
        raise


def _mount_scan(snapshot: SnapshotReader, request: header.FrameHeader, cursor: int) -> tuple[BinaryIO, int, int]:
    """Prepare a bounded run of encrypted metadata from the verified reader."""
    from p8472backup.server.memory import reserve_workspace
    from p8472backup.storage.file._index import scan_metadata

    reserve_workspace("mount scan", 3 * header.MAX_MOUNT_FRAME_BYTES + 64 * 1024)
    output = TemporaryFile()
    try:
        frame = bytearray()
        total = 0
        deadline = monotonic() + 0.25

        def flush() -> None:
            output.write(replace(request, payload_length=len(frame)).to_bytes())
            output.write(frame)
            frame.clear()

        packs: dict[int, tuple[BinaryIO, int, int]] = {}
        try:
            with snapshot.catalogue_path.open("rb") as catalogue:
                catalogue.seek(cursor * OBJECT_ID_SIZE)
                for index in range(0, header.MAX_MOUNT_SCAN_RECORDS, 256):
                    if index and monotonic() >= deadline:
                        break
                    count = min(256, header.MAX_MOUNT_SCAN_RECORDS - index)
                    block = catalogue.read(count * OBJECT_ID_SIZE)
                    if not block:
                        cursor = 0
                        break
                    remaining = header.MAX_MOUNT_SCAN_BYTES - total
                    result = scan_metadata(snapshot, block, packs, frame, flush, remaining, header.MAX_MOUNT_FRAME_BYTES)
                    if result is not None:
                        processed, size = result
                        cursor += processed
                        total += size
                        if processed * OBJECT_ID_SIZE < len(block):
                            break
                        if processed < count:
                            cursor = 0
                            break
                        continue
                    # Paged indexes can reorder only complete batches. Keep the
                    # cursor in catalogue order if the response might fill up.
                    for object_id in snapshot.scan_order(read_object_ids(block), remaining, header.MAX_MOUNT_FRAME_BYTES):
                        with snapshot.open_object(object_id) as (obj, source):
                            size = HEADER_SIZE + obj.length
                            if obj.object_type == TYPE_METADATA and size <= header.MAX_MOUNT_FRAME_BYTES:
                                if total + size > header.MAX_MOUNT_SCAN_BYTES:
                                    break
                                if len(frame) + size > header.MAX_MOUNT_FRAME_BYTES:
                                    flush()
                                frame.extend(obj.to_header())
                                obj.read_body(source, on_block=frame.extend)
                                total += size
                        cursor += 1
                    else:
                        if len(block) < count * OBJECT_ID_SIZE:
                            cursor = 0
                            break
                        continue
                    break
        finally:
            for source, _, _ in packs.values():
                source.close()
        if frame:
            flush()
        output.write(replace(request, payload_length=header.MOUNT_CURSOR_BYTES).to_bytes())
        output.write(cursor.to_bytes(header.MOUNT_CURSOR_BYTES))
        length = output.tell()
        output.seek(0)
        return output, 0, length
    except BaseException:
        output.close()
        raise


def _read_object_records(snapshot: SnapshotReader, ids: bytes, *, data_batch: bool, operation: str = "Recovery") -> bytes:
    """Read the ordered prefix of records that fits in one batch."""
    from p8472backup.server.memory import reserve_workspace

    object_type = TYPE_DATA if data_batch else TYPE_METADATA
    limit = header.MAX_DATA_BATCH_BYTES if data_batch else header.MAX_METADATA_BATCH_BYTES
    records = bytearray()
    for object_id in read_object_ids(ids):
        with snapshot.open_object(object_id) as (obj, body):
            if obj.object_type != object_type:
                kind = "data" if data_batch else "metadata"
                raise ValueError(f"{operation} {kind} batch contains a non-{kind} object")
            length = len(records) + HEADER_SIZE + obj.length
            if length > limit:
                break
            if data_batch:
                # Allow for buffer growth and the final immutable reply.
                reserve_workspace("data batch", 3 * length)
            records.extend(obj.to_header())
            obj.read_body(body, on_block=records.extend)
    return bytes(records)


def _select_recovery_snapshot(facade: ServerFacade, client_id: UUID, payload: bytes) -> bytes:
    """Resolve the requested snapshot and set in the authenticated repository."""
    from p8472backup.server.json_file import is_json_object

    try:
        options: object = json.loads(payload.decode("utf-8"))
    except RecursionError as error:
        raise ValueError("Invalid recovery selection") from error
    if not is_json_object(options) or options.keys() - {"name", "snapshot"}:
        raise ValueError("Invalid recovery selection")
    name = options.get("name")
    if name is not None and (not isinstance(name, str) or not name.strip() or not name.isprintable()):
        raise ValueError("Invalid backup set name")
    snapshot = options.get("snapshot")
    if snapshot is not None and not isinstance(snapshot, str):
        raise ValueError("Invalid snapshot UUID")
    if snapshot is not None:
        snapshot_id = UUID(snapshot)
        set_id = facade.snapshot_set_id(client_id, snapshot_id, backup_set_name=name)
        return set_id.bytes + snapshot_id.bytes

    sets = facade.list(client_id, backup_set_name=name).backup_sets
    if len(sets) > 1:
        raise ValueError("Multiple backup sets found; specify --set or --snapshot")
    if not sets or not sets[0].snapshots:
        raise ValueError("No published snapshots in the selected backup set")
    return sets[0].backup_set_id.bytes + sets[0].snapshots[0].snapshot_id.bytes


async def _serve_snapshot(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, request: header.FrameHeader, facade: ServerFacade | None, client_id: UUID | None) -> None:
    """Serve snapshot selection, protected key retrieval and locked reads."""
    from p8472backup.server.trusted_time import TrustedTimeError

    checking = request.action == header.Action.CHECK
    operation = "Check" if checking else "Recovery"
    batch_sub_actions = (header.CheckSubAction.METADATA_BATCH,) if checking else (header.RecoverSubAction.METADATA_BATCH, header.RecoverSubAction.DATA_BATCH)
    current = request
    streaming = False
    selection: bytes | None = None
    try:
        if client_id is None or facade is None:
            raise ValueError(f"{operation} is not authorized on this connection")
        if not checking and request.sub_action == header.RecoverSubAction.SELECT and 0 < request.payload_length <= header.MAX_SET_REQUEST_BYTES:
            data = await asyncio.wait_for(reader.readexactly(request.payload_length), 10)
            selection = await asyncio.to_thread(_select_recovery_snapshot, facade, client_id, data)
            await _reply(writer, request, request.sub_action, selection)
            if reader.at_eof():
                return
            current = await header.FrameHeader.read_from(reader)
            if not await _serve_protected_key(reader, writer, current, facade, client_id, expected_set=selection[: header.UUID_BYTES]):
                return
            current = await header.FrameHeader.read_from(reader)
        loop = asyncio.get_running_loop()

        async def send(data: bytes, first_block: bytes = b"") -> None:
            writer.write(data)
            if first_block:
                writer.write(first_block)
            async with asyncio.timeout(60):
                await writer.drain()

        async def read_request() -> bytes | None:
            nonlocal current
            async with asyncio.timeout(60):
                try:
                    current = await header.FrameHeader.read_from(reader)
                except asyncio.IncompleteReadError as error:
                    if error.partial:
                        raise
                    return None
                if (current.protocol_version, current.action) != (header.PROTOCOL_VERSION, request.action):
                    raise ValueError(f"Invalid {operation.lower()} object request")
                if (current.action, current.sub_action, current.payload_length) == (header.Action.RESTORE, header.RecoverSubAction.PAUSE, 0):
                    return None
                if checking and current.sub_action == header.CheckSubAction.CONTAINS:
                    if not 0 < current.payload_length <= MAX_ANNOUNCEMENT_BYTES or current.payload_length % OBJECT_ID_SIZE:
                        raise ValueError("Invalid check object ID batch length")
                elif current.sub_action in batch_sub_actions:
                    data_batch = current.sub_action == header.RecoverSubAction.DATA_BATCH
                    max_ids = header.MAX_METADATA_BATCH_IDS if checking else header.MAX_RECOVERY_BATCH_IDS
                    if not 0 < current.payload_length <= max_ids * OBJECT_ID_SIZE or current.payload_length % OBJECT_ID_SIZE:
                        kind = "data" if data_batch else "metadata"
                        raise ValueError(f"Invalid {operation.lower()} {kind} batch length")
                elif (current.sub_action, current.payload_length) != (header.RecoverSubAction.OBJECT, OBJECT_ID_SIZE):
                    raise ValueError(f"Invalid {operation.lower()} object request")
                return await reader.readexactly(current.payload_length)

        def serve(set_id: UUID, snapshot_id: UUID) -> None:
            nonlocal streaming
            match request.action:
                case header.Action.RESTORE:
                    open_snapshot = facade.restore
                case header.Action.CHECK:
                    open_snapshot = facade.check_snapshot
                case _:
                    open_snapshot = facade.recover
            with open_snapshot(client_id, set_id, snapshot_id) as snapshot:
                response = replace(current, payload_length=OBJECT_ID_SIZE)
                asyncio.run_coroutine_threadsafe(send(response.to_bytes() + snapshot.root_id), loop).result()
                while (payload := asyncio.run_coroutine_threadsafe(read_request(), loop).result()) is not None:
                    if checking and current.sub_action == header.CheckSubAction.CONTAINS:
                        presence = bytes(snapshot.contains_object(object_id) for object_id in read_object_ids(payload))
                        response = replace(current, payload_length=len(presence))
                        asyncio.run_coroutine_threadsafe(send(response.to_bytes() + presence), loop).result()
                        continue
                    if current.sub_action in batch_sub_actions:
                        records = _read_object_records(snapshot, payload, data_batch=current.sub_action == header.RecoverSubAction.DATA_BATCH, operation=operation)
                        response = replace(current, payload_length=len(records))
                        asyncio.run_coroutine_threadsafe(send(response.to_bytes(), records), loop).result()
                        del records
                        continue
                    with snapshot.open_object(payload) as (obj, body):
                        # The read block and the transport buffer fit in the reserved I/O workspace.
                        count = min(obj.length, _SNAPSHOT_IO_BLOCK_SIZE)
                        block = body.read(count)
                        if len(block) != count:
                            raise ValueError("Truncated object body")
                        response = replace(current, payload_length=HEADER_SIZE + obj.length)
                        streaming = True
                        asyncio.run_coroutine_threadsafe(send(response.to_bytes() + obj.to_header(), block), loop).result()
                        remaining = obj.length - count
                        while remaining:
                            count = min(remaining, _SNAPSHOT_IO_BLOCK_SIZE)
                            block = body.read(count)
                            if len(block) != count:
                                raise ValueError("Truncated object body")
                            asyncio.run_coroutine_threadsafe(send(block), loop).result()
                            remaining -= count
                        streaming = False

        while True:
            if (current.protocol_version, current.action, current.sub_action, current.payload_length) != (header.PROTOCOL_VERSION, request.action, header.RecoverSubAction.START, 2 * header.UUID_BYTES):
                raise ValueError(f"Invalid {operation.lower()} start request")
            scope = await asyncio.wait_for(reader.readexactly(current.payload_length), 10)
            if selection is not None and scope != selection:
                raise ValueError("Start request does not match the selected snapshot")
            selection = scope
            await asyncio.to_thread(serve, UUID(bytes=scope[: header.UUID_BYTES]), UUID(bytes=scope[header.UUID_BYTES :]))
            if (current.action, current.sub_action) != (header.Action.RESTORE, header.RecoverSubAction.PAUSE):
                return
            # Acknowledge the pause only after closing the reader and releasing the lock.
            await _reply(writer, current, current.sub_action, b"")
            try:
                current = await header.FrameHeader.read_from(reader)
            except asyncio.IncompleteReadError as error:
                if error.partial:
                    raise
                return  # The user declined the overwrite.
    except ConnectionError, asyncio.IncompleteReadError:
        Log.warning("%s connection interrupted request_id=%d", operation, current.request_id)
    except (OSError, ValueError, InconsistentStateError, MemoryLimitError, TrustedTimeError) as error:
        Log.warning("%s request failed request_id=%d reason=%s", operation, current.request_id, type(error).__name__)
        if checking and isinstance(error, FileNotFoundError) and error.filename is None:
            message = str(error)
        elif checking and isinstance(error, BlockingIOError):
            message = "Backup repository is busy; retry later"
        elif isinstance(error, ValueError):
            message = str(error)
        else:
            message = f"Snapshot or object is unavailable for {operation.lower()}"
        payload = message.encode("utf-8")
        if not message.isprintable() or len(payload) > header.MAX_ERROR_BYTES:
            payload = f"{operation} failed".encode("ascii")
        if not streaming:
            with suppress(ConnectionError):
                await _reply(writer, current, header.ERROR_SUB_ACTION, payload)


async def _receive_backup(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, request: header.FrameHeader, facade: ServerFacade | None, client_id: UUID | None) -> None:
    """Run one push backup and acknowledge its final frame after the commit."""
    from p8472backup.server.json_file import is_json_object
    from p8472backup.server.snapshot_writer import BackupInputClosedError

    current = request
    admitted = False
    metrics = current_metrics.get()
    started = monotonic() if metrics is not None else None
    succeeded = False
    received_bytes = reused_objects = 0
    try:
        if client_id is None or facade is None:
            raise ValueError("Backup is not authorized on this connection")
        if request.sub_action != header.BackupSubAction.START or not 0 < request.payload_length <= header.MAX_SET_REQUEST_BYTES:
            raise ValueError("Expected a backup start request")
        async with asyncio.timeout(10):
            options = json.loads(await reader.readexactly(request.payload_length))
        if not is_json_object(options) or not isinstance(set_id := options.get("backup_set_id"), str) or not isinstance(prune := options.get("prune"), str) or not isinstance(auto_cleanup := options.get("auto_cleanup"), bool):
            raise ValueError("Invalid backup start options")
        comment = options.get("comment")
        if comment is not None and not isinstance(comment, str):
            raise ValueError("Invalid snapshot comment")
        await _wait_for_mount(facade, client_id)
        loop = asyncio.get_running_loop()

        def read(length: int) -> bytes:
            return asyncio.run_coroutine_threadsafe(asyncio.wait_for(reader.readexactly(length), 60), loop).result()

        def reply(frame: header.FrameHeader, payload: bytes = b"") -> None:
            asyncio.run_coroutine_threadsafe(asyncio.wait_for(_reply(writer, frame, frame.sub_action, payload), 60), loop).result()

        def records(snapshot: SnapshotWriter) -> Iterator[tuple[Object, BinaryIO]]:
            nonlocal admitted, current, received_bytes, reused_objects
            received_objects = False
            # The repository worker holds its lock while asyncio handles the socket.
            try:
                reply(request)
                admitted = True
                while True:
                    current = asyncio.run_coroutine_threadsafe(asyncio.wait_for(header.FrameHeader.read_from(reader), 60), loop).result()
                    if current.protocol_version != header.PROTOCOL_VERSION or current.action != header.Action.BACKUP:
                        raise ValueError("Invalid backup frame header")
                    match current.sub_action:
                        case header.BackupSubAction.ANNOUNCE_OBJECTS:
                            if not 0 < current.payload_length <= MAX_ANNOUNCEMENT_BYTES:
                                raise ValueError("Invalid object ID batch length")
                            announced = snapshot.announced_object_count if metrics is not None else 0
                            missing = snapshot.announce_objects(read_object_ids(read(current.payload_length)))
                            if metrics is not None:
                                reused_objects += snapshot.announced_object_count - announced - len(missing)
                            reply(current, b"".join(missing))
                        case header.BackupSubAction.UPLOAD_OBJECTS:
                            with closing(_receive_objects(current, snapshot, read)) as uploaded_records:
                                for obj, body in uploaded_records:
                                    received_objects = True
                                    yield obj, body
                            if metrics is not None:
                                received_bytes += current.payload_length
                            reply(current)
                        case header.BackupSubAction.FINISH:
                            with closing(_receive_objects(current, snapshot, read)) as final_record:
                                root = next(final_record)
                                received_objects = True
                                if metrics is not None:
                                    received_bytes += current.payload_length
                                yield root
                            return
                        case _:
                            raise ValueError("Invalid backup sub-action")
            except (ConnectionError, TimeoutError, asyncio.IncompleteReadError) as error:
                if received_objects:
                    raise ConnectionError("Backup interrupted before snapshot commit") from error
                raise BackupInputClosedError() from error
            except (ValueError, InconsistentStateError, MemoryLimitError) as error:
                if received_objects:
                    raise
                # With no objects passed to the writer, there is nothing to recover.
                asyncio.run_coroutine_threadsafe(_backup_error(writer, current, error), loop).result()
                raise BackupInputClosedError() from error

        prune_status = header.PruneStatus.OK

        def report_prune_issue(status: header.PruneStatus) -> None:
            nonlocal prune_status
            prune_status = status

        snapshot = await asyncio.to_thread(facade.backup, client_id, UUID(set_id), records, prune=prune, comment=comment, auto_cleanup=auto_cleanup, report_prune_issue=report_prune_issue)
        succeeded = True
        await _reply(writer, current, current.sub_action, snapshot.snapshot_id.bytes + bytes((prune_status,)))
    except BackupInputClosedError:
        return
    except ConnectionError as error:
        Log.warning("Backup connection interrupted request_id=%d reason=%s", current.request_id, error)
    except (OSError, ValueError, InconsistentStateError, MemoryLimitError) as error:
        with suppress(ConnectionError):
            if isinstance(error, (RepositoryBusyError, ServerBusyError)) and not admitted:
                started = None
                if metrics is not None:
                    metrics.backup_waits.inc()
                await _reply(writer, request, header.BackupSubAction.WAIT, b"")
            else:
                await _backup_error(writer, current, error)
    finally:
        if metrics is not None and started is not None:
            metrics.record_operation("backup", started, succeeded=succeeded)
            metrics.received_bytes.inc(received_bytes)
            metrics.reused_objects.inc(reused_objects)


def _receive_objects(request: header.FrameHeader, snapshot: SnapshotWriter, read: Callable[[int], bytes]) -> Generator[tuple[Object, BinaryIO]]:
    """Read complete records, buffering bodies in memory when the budget allows."""
    remaining = request.payload_length
    minimum = HEADER_SIZE + ENCRYPTED_BODY_OVERHEAD
    if not minimum <= remaining <= HEADER_SIZE + MAX_OBJECT_BODY_SIZE:
        raise ValueError("Invalid backup object frame length")
    final = request.sub_action == header.BackupSubAction.FINISH
    single_record = final or remaining > MAX_UPLOAD_BATCH_BYTES
    while remaining:
        if remaining < minimum:
            raise ValueError("Incomplete backup object record")
        obj = Object.from_header(read(HEADER_SIZE))
        remaining -= HEADER_SIZE
        if not ENCRYPTED_BODY_OVERHEAD <= obj.length <= remaining or (single_record and obj.length != remaining):
            raise ValueError("Invalid backup object body length")
        if (obj.object_type == TYPE_SNAPSHOT) != final:
            raise ValueError("Snapshot root must be the final backup frame")
        if not final and not snapshot.requires_object(obj.object_id):
            raise ValueError("Backup object was not requested")
        reservation = MemoryReservation()
        use_memory = obj.length <= MAX_UPLOAD_BATCH_BYTES
        try:
            if use_memory:
                try:
                    # BytesIO can overallocate by one eighth when growing incrementally.
                    reservation.resize(obj.length + obj.length // 8 + 256)
                except MemoryBusyError, MemoryLimitError:
                    use_memory = False
            body = BytesIO() if use_memory else TemporaryFile()
            with body:
                length = obj.length
                while length:
                    block = read(min(length, _OBJECT_IO_BLOCK_SIZE))
                    body.write(block)
                    length -= len(block)
                body.seek(0)
                yield obj, body
        finally:
            reservation.close()
        remaining -= obj.length


async def _backup_error(writer: asyncio.StreamWriter, request: header.FrameHeader, error: Exception) -> None:
    """Log a backup error and send a bounded response to the matching request."""
    Log.warning("Backup request failed request_id=%d reason=%s", request.request_id, type(error).__name__)
    if isinstance(error, BackupCleanupRequiredError):
        payload = header.BACKUP_CLEANUP_REQUIRED.encode("utf-8")
    else:
        payload = str(error).encode("utf-8") if isinstance(error, ValueError) else b""
    if not payload or len(payload) > header.MAX_ERROR_BYTES or not payload.decode("utf-8").isprintable():
        payload = b"Backup announcement failed"
    await _reply(writer, request, header.ERROR_SUB_ACTION, payload)


def _init_repository(facade: ServerFacade, payload: bytes, authenticated_id: UUID) -> bytes:
    """Validate the registration and store its opaque protected keys."""
    from p8472backup.server.json_file import is_json_object

    try:
        request: object = json.loads(payload.decode("utf-8"))
        if not is_json_object(request) or set(request) != {"client_id", "backup_sets", "protected_keys"}:
            raise ValueError("Invalid init request")
        raw_client_id, sets = request["client_id"], request["backup_sets"]
        if not isinstance(raw_client_id, str) or not is_json_object(sets):
            raise ValueError("Invalid init request")
        client_id = UUID(raw_client_id)
        if authenticated_id != client_id:
            raise ValueError("Client UUID does not match the connector identity")
        backup_sets: dict[UUID, UUID] = {}
        names: dict[UUID, str] = {}
        for raw_set_id, details in sets.items():
            if not isinstance(raw_set_id, str) or not is_json_object(details) or set(details) != {"key_id", "name"}:
                raise ValueError("Invalid backup set in init request")
            raw_key_id, name = details["key_id"], details["name"]
            if not isinstance(raw_key_id, str) or not isinstance(name, str):
                raise ValueError("Invalid backup set in init request")
            set_id = UUID(raw_set_id)
            if set_id in backup_sets:
                raise ValueError("Duplicate backup set ID")
            backup_sets[set_id] = UUID(raw_key_id)
            names[set_id] = name
        records = request["protected_keys"]
        if not is_json_object(records):
            raise ValueError("Invalid protected keys in init request")
        protected_keys: dict[UUID, ProtectedKey] = {}
        for raw_key_id, record in records.items():
            if not isinstance(raw_key_id, str):
                raise ValueError("Invalid protected key domain ID")
            key_id = UUID(raw_key_id)
            if key_id in protected_keys:
                raise ValueError("Duplicate protected key domain ID")
            protected_keys[key_id] = ProtectedKey.from_record(record)
        facade.init_repository(client_id, backup_sets, backup_set_names=names, protected_keys=protected_keys, resume=True)
    except FileExistsError:
        return b"Backup repository already exists."
    except (OSError, ValueError, RecursionError, InconsistentStateError, MemoryLimitError) as error:
        Log.warning("Init request failed reason=%s detail=%.256r", type(error).__name__, str(error))
        return b"Repository initialization failed"
    return b""


def _add_set(facade: ServerFacade, payload: bytes, authenticated_id: UUID) -> tuple[int, bytes]:
    from p8472backup.protocol.protected_key import ProtectedKey
    from p8472backup.server.json_file import is_json_object

    try:
        request: object = json.loads(payload.decode("utf-8"))
        if not is_json_object(request) or set(request) not in ({"name", "key_id"}, {"name", "key_id", "set_id", "protected_key"}):
            raise ValueError("Invalid add-set request fields")
        name, raw_key_id = request["name"], request["key_id"]
        if not isinstance(name, str) or not isinstance(raw_key_id, str):
            raise ValueError("Invalid backup set name or key domain ID")
        key_id = UUID(raw_key_id)
        if "protected_key" in request:
            raw_set_id = request["set_id"]
            if not isinstance(raw_set_id, str):
                raise ValueError("Invalid backup set ID")
            set_id = UUID(raw_set_id)
            protected_key = ProtectedKey.from_record(request["protected_key"])
        else:
            set_id, protected_key = uuid4(), None
    except (ValueError, RecursionError) as error:
        Log.warning("Add-set request rejected reason=%s detail=%.256r", type(error).__name__, str(error))
        return header.ERROR_SUB_ACTION, b"Invalid add-set request"

    try:
        set_id = facade.add_backup_set(authenticated_id, set_id, key_id, name=name, resume=True, protected_key=protected_key)
    except FileExistsError:
        return header.ERROR_SUB_ACTION, b"Backup set name conflicts with the existing registration"
    except OSError, ValueError, InconsistentStateError, MemoryLimitError:
        return header.ERROR_SUB_ACTION, b"Backup set registration failed"
    return header.NO_SUB_ACTION, set_id.bytes


def _remove_set(facade: ServerFacade, payload: bytes, authenticated_id: UUID) -> tuple[int, bytes]:
    from p8472backup.server.json_file import is_json_object

    try:
        request: object = json.loads(payload.decode("utf-8"))
        if not is_json_object(request) or len(request) != 1:
            raise ValueError("Invalid remove-set request fields")
        if isinstance(raw_id := request.get("set_id"), str):
            selector: UUID | str = UUID(raw_id)
        elif isinstance(name := request.get("name"), str) and name.strip() and name.isprintable():
            selector = name
        else:
            raise ValueError("Invalid remove-set request fields")
    except (ValueError, RecursionError) as error:
        Log.warning("Remove-set request rejected reason=%s detail=%.256r", type(error).__name__, str(error))
        return header.ERROR_SUB_ACTION, b"Invalid remove-set request"

    try:
        set_id = facade.remove_backup_set(authenticated_id, selector)
    except FileNotFoundError:
        return header.ERROR_SUB_ACTION, b"Backup set not found on the server"
    except FileExistsError:
        return header.ERROR_SUB_ACTION, b"Multiple backup sets match the name"
    except OSError, ValueError, InconsistentStateError, MemoryLimitError:
        return header.ERROR_SUB_ACTION, b"Backup set removal failed"
    return header.NO_SUB_ACTION, set_id.bytes


def _repository_report(facade: ServerFacade, payload: bytes, authenticated_id: UUID, action: header.Action) -> tuple[int, bytes]:
    """Render a snapshot listing or repository summary for the authenticated client."""
    from p8472backup.server.json_file import is_json_object
    from p8472backup.server.trusted_time import TrustedTimeError

    listing = action == header.Action.LIST
    operation = "Snapshot listing" if listing else "Repository info"
    command = "List" if listing else "Repo-info"
    try:
        request: object = json.loads(payload.decode("utf-8"))
        allowed_fields = {"name", "newest"} if listing else {"name"}
        if not is_json_object(request) or request.keys() - allowed_fields:
            raise ValueError(f"Invalid {command.lower()} request fields")
        name = None
        if "name" in request:
            selection = request["name"]
            if not isinstance(selection, str) or not selection.strip() or not selection.isprintable():
                raise ValueError("Invalid backup set name")
            name = selection
        newest = None
        if "newest" in request:
            window = request["newest"]
            if not isinstance(window, str):
                raise ValueError("Invalid newest window")
            newest = window
    except (ValueError, RecursionError) as error:
        Log.warning("%s request rejected reason=%s detail=%.256r", command, type(error).__name__, str(error))
        return header.ERROR_SUB_ACTION, f"Invalid {command.lower()} request".encode("ascii")

    try:
        if listing:
            report = str(facade.list(authenticated_id, backup_set_name=name, newest=newest, allow_unavailable_metadata=True))
        else:
            report = facade.repo_info(authenticated_id, backup_set_name=name)
        response = report.encode("utf-8")
    except FileNotFoundError:
        return header.ERROR_SUB_ACTION, b"Backup repository or set not found on the server"
    except FileExistsError:
        return header.ERROR_SUB_ACTION, b"Multiple backup sets match the name"
    except TrustedTimeError as error:
        Log.warning("%s failed client_id=%s reason=%s", operation, authenticated_id, error)
        return header.ERROR_SUB_ACTION, b"Trusted server time is unavailable"
    except OSError, ValueError, InconsistentStateError, MemoryLimitError:
        return header.ERROR_SUB_ACTION, f"{operation} failed".encode("ascii")
    if len(response) > header.MAX_LIST_BYTES:
        return header.ERROR_SUB_ACTION, f"{operation} exceeds the maximum response size".encode("ascii")
    if newest is not None:
        Log.info("Snapshot listing filtered client_id=%s newest=%.64s", authenticated_id, newest)
    return header.NO_SUB_ACTION, response


def _run_set_maintenance(facade: ServerFacade, payload: bytes, authenticated_id: UUID, action: header.Action) -> tuple[int, bytes]:
    """Prune snapshots or clean up stopped runs in the authenticated repository."""
    from p8472backup.server.json_file import is_json_object
    from p8472backup.server.trusted_time import TrustedTimeError

    operation = action.name.capitalize()
    try:
        request: object = json.loads(payload.decode("utf-8"))
        if not is_json_object(request) or request.keys() - {"name", "dry_run"}:
            raise ValueError(f"Invalid {operation.lower()} request fields")
        dry_run = "dry_run" in request
        if dry_run and (action != header.Action.PRUNE or request["dry_run"] is not True):
            raise ValueError("Invalid dry-run option")
        name = None
        if "name" in request:
            selection = request["name"]
            if not isinstance(selection, str) or not selection.strip() or not selection.isprintable():
                raise ValueError("Invalid backup set name")
            name = selection
    except (ValueError, RecursionError) as error:
        Log.warning("%s request rejected reason=%s detail=%.256r", operation, type(error).__name__, str(error))
        return header.ERROR_SUB_ACTION, f"Invalid {operation.lower()} request".encode()

    try:
        if action == header.Action.PRUNE:
            snapshots = facade.prune(authenticated_id, name, dry_run=dry_run)
            if dry_run:
                response = "\n".join(map(str, snapshots)).encode("ascii")
            else:
                response = str(len(snapshots)).encode("ascii")
        else:
            removed = facade.cleanup(authenticated_id, name)
            response = str(removed).encode("ascii")
    except FileNotFoundError:
        return header.ERROR_SUB_ACTION, b"Backup repository or set not found on the server"
    except FileExistsError:
        return header.ERROR_SUB_ACTION, b"Multiple backup sets match the name"
    except BlockingIOError:
        return header.ERROR_SUB_ACTION, b"Backup repository is busy; retry later"
    except TrustedTimeError as error:
        Log.warning("%s failed client_id=%s reason=%s", operation, authenticated_id, error)
        return header.ERROR_SUB_ACTION, b"Trusted server time is unavailable"
    except OSError, ValueError, InconsistentStateError, MemoryLimitError:
        return header.ERROR_SUB_ACTION, b"Snapshot pruning failed" if action == header.Action.PRUNE else b"Backup cleanup failed"
    if len(response) > header.MAX_LIST_BYTES:
        return header.ERROR_SUB_ACTION, b"Prune preview exceeds the maximum response size"
    return header.NO_SUB_ACTION, response


def _check_repository(facade: ServerFacade, client_id: UUID, sub_action: int, data: bytes) -> tuple[int, bytes]:
    """Return repository findings or the published snapshots checked under the lock."""
    last_snapshots = None
    if data:
        try:
            count: object = json.loads(data)
        except ValueError, RecursionError:
            count = None
        if type(count) is not int or count < 1:
            return header.ERROR_SUB_ACTION, b"Snapshot check limit must be a positive integer"
        last_snapshots = count
    try:
        snapshots = facade.check(client_id, include_snapshots=sub_action == header.CheckSubAction.SNAPSHOTS, last_snapshots=last_snapshots)
    except InconsistentStateError as error:
        report: dict[str, object] = {"findings": str(error).splitlines(), "snapshots": []}
    except FileNotFoundError:
        return header.ERROR_SUB_ACTION, b"Backup repository not found on the server"
    except BlockingIOError:
        return header.ERROR_SUB_ACTION, b"Backup repository is busy; retry later"
    except OSError, MemoryLimitError:
        return header.ERROR_SUB_ACTION, b"Repository check could not be completed"
    else:
        report = {"findings": [], "snapshots": [[str(set_id), str(snapshot_id)] for snapshot_id, set_id in (snapshots or {}).items()]}
    payload = json.dumps(report).encode("utf-8")
    if len(payload) > header.MAX_LIST_BYTES:
        return header.ERROR_SUB_ACTION, b"Repository check report exceeds the maximum response size"
    return sub_action, payload
