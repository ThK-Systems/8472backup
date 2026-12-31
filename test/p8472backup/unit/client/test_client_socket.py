import asyncio
import errno
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import time
import tomllib
from array import array
from base64 import b64decode, b64encode
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import digest
from importlib import import_module
from io import BytesIO
from pathlib import Path, PurePosixPath
from pwd import getpwuid
from shutil import which
from struct import pack
from tempfile import TemporaryFile
from types import SimpleNamespace
from typing import Any, BinaryIO
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import UUID, uuid4

import pytest

from p8472backup.archive.compression import COMPRESSION_NONE, padme_size
from p8472backup.archive.datacontent import DataContent
from p8472backup.archive.metacontent import MetaContent
from p8472backup.archive.objects import ENCRYPTED_BODY_OVERHEAD, HEADER_SIZE, OBJECT_ID_SIZE, TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT, Object, ObjectId, ObjectIdHash
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client import _offsets, backup_operations as backup_client, chunker, connection, encryption, file_cache, main as client_main, repository_operations, restore_operations, snapshot_operations, state as client_state
from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.check_operations import _check_entries, _read_check_report
from p8472backup.client.connection import ClientConnection
from p8472backup.client.encryption import ArchiveContent, ReadSession, WriteSession, decrypt_content, derive_id_key, protect_key, unprotect_key
from p8472backup.client.repository_operations import RepositoryOperations
from p8472backup.client.restore_operations import _find_entry, decode_metadata_batch, decode_object_batch, select_snapshot
from p8472backup.client.state import ClientState
from p8472backup.common.error import InconsistentStateError, MemoryBusyError, ServerBusyError
from p8472backup.common.log import Log
from p8472backup.common.terminal import format_byte_size
from p8472backup.protocol import header
from p8472backup.protocol.backup import MAX_ANNOUNCED_OBJECTS
from p8472backup.protocol.header import ERROR_SUB_ACTION, Action, BackupSubAction, CheckSubAction, FrameHeader, PruneStatus, RecoverSubAction
from p8472backup.protocol.protected_key import KEY_SIZE, ProtectedKey
from p8472backup.server import main as server_main, metadata_recovery, trusted_time, unix_socket
from p8472backup.server.admission import OperationKind, operation_limits_override, reserve_operation
from p8472backup.server.lock import RepositoryLock
from p8472backup.server.memory import reserved_workspace_bytes
from p8472backup.server.metrics import ServerMetrics, current_metrics
from p8472backup.server.repository_service import RepositoryService
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.snapshot_reader import SnapshotReader
from p8472backup.server.snapshot_service import SNAPSHOT_REGISTRY_NAME, SnapshotService
from p8472backup.server.snapshot_writer import SnapshotWriter
from p8472backup.server.trusted_time import TrustedTime, TrustedTimeError
from p8472backup.server.unix_socket import open_unix_socket
from p8472backup.storage.file.index import IndexBucketCache, LocationIndex
from p8472backup.storage.file.packs import Pack


@pytest.fixture
def connector_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setattr(metadata_recovery, "DEFAULT_STATE_DIRECTORY", tmp_path / "recovery-state")
    connector = tmp_path / "8472backup-connector"
    (tmp_path / "server.toml").write_text('[socket]\nsocket_path = "server.sock"\n', encoding="utf-8")
    connector.write_text(
        f"""#!{sys.executable}
from os import environ
from p8472backup.connector import main
environ["P8472BACKUP_CONFIG_DIR"] = {str(tmp_path)!r}
main.main()
""",
        encoding="utf-8",
    )
    connector.chmod(0o700)
    return os.environ | {"PATH": str(tmp_path), "PYTHONPATH": str(Path(client_main.__file__).resolve().parents[2])}


def test_backup_announces_hmac_ids_on_one_connection(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    client_id, set_id, key_id = uuid4(), uuid4(), uuid4()
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(client_id, {set_id: key_id})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    id_key = b"test object identifier key only!"
    present, missing = b"already stored", b"new data"
    seed = (
        (Object(TYPE_DATA, digest(id_key, b"\x01\x00" + present, "sha256"), len(present)), BytesIO(present)),
        (Object(TYPE_SNAPSHOT, b"r" * 32, 1), BytesIO(b"r")),
    )
    initial = facade.backup(client_id, set_id, iter(seed), prune="")
    source = tmp_path / "source"
    source.mkdir()
    (source / "known").write_bytes(present)
    (source / "new").write_bytes(missing)
    (source / "duplicate").write_bytes(missing)
    set_file = tmp_path / "set.toml"
    set_file.write_text('[common]\npaths = ["source"]\n', encoding="utf-8")
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            batches = [ids async for ids in BackupOperations.announce_objects(set_file, set_id, id_key, prune="2d", command=command)]
        assert len(batches) == 2
        assert [object_id for batch in batches for object_id in batch] == [digest(id_key, b"\x01\x00" + missing, "sha256")]

    monkeypatch.setattr("p8472backup.client.backup_operations.MAX_ANNOUNCED_OBJECTS", 2)
    metrics = ServerMetrics(backup_jobs_limit=3, memory_budget_bytes=128 * 1024**2)
    with current_metrics.set(metrics), patch.object(connection, "randbits", side_effect=(11, 12, 13)), patch.object(unix_socket, "_reply", wraps=unix_socket._reply) as reply:
        asyncio.run(check())
    assert [call.args[1].request_id for call in reply.call_args_list] == [11, 12, 13]
    assert [call.args[2] for call in reply.call_args_list] == [BackupSubAction.START, BackupSubAction.ANNOUNCE_OBJECTS, BackupSubAction.ANNOUNCE_OBJECTS]
    assert metrics.registry.get_sample_value("p8472backup_backup_reused_objects_total") == 1
    service = RepositoryService()
    assert service.find_by_client_id(tmp_path, client_id).snapshots == {initial}
    assert not list((repository.snapshots_root / str(set_id)).glob(".in-progress-*"))
    with service.locked_repository(tmp_path, client_id) as (current, lock):
        assert service.read_prune_rule(current, current.get_active_backup_set(set_id), lock) == "2d"


def test_push_reuses_cached_chunks_and_supplies_missing_bodies(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    monkeypatch.setattr(file_cache, "time_ns", lambda: time.time_ns() + 10_000_000_000)
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    client_id, set_id, key_id = uuid4(), uuid4(), uuid4()
    key = bytes(KEY_SIZE)
    id_key = encryption.derive_id_key(key, client_id=client_id, key_id=key_id)
    source = tmp_path / "source"
    source.mkdir()
    data = b"backup dataset"
    source_file = source / "file"
    source_file.write_bytes(data)
    newest_file = source / "newest"
    newest_file.touch()
    newest_stat = newest_file.stat()
    newest_ctime = source_file.stat().st_ctime_ns + 1

    def ordered_stamp(info: os.stat_result) -> file_cache.FileStamp:
        device, inode, size, ctime = file_cache.file_stamp(info)
        return device, inode, size, newest_ctime if inode == newest_stat.st_ino else ctime

    monkeypatch.setattr(backup_client, "file_stamp", ordered_stamp)
    cache_path = source / ".cache" / "8472backup" / "test.sqlite3"
    set_file = tmp_path / "set.toml"
    set_file.write_text('[common]\npaths = ["source"]\n', encoding="utf-8")
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]

    def small_chunks(stream: BinaryIO, *, buffer: bytearray | None = None) -> Iterator[bytes]:
        while chunk := stream.read(4):
            yield chunk

    async def upload(facade: ServerFacade, *, use_file_cache: bool = True) -> UUID:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            snapshot_id, _ = await BackupOperations.upload_backup(set_file, set_id, key, client_id=client_id, key_id=key_id, id_hash=ObjectIdHash.SHA256, command=command, cache_path=cache_path, use_file_cache=use_file_cache)
        return snapshot_id

    def restored_file(facade: ServerFacade, snapshot_id: UUID) -> bytes:
        with facade.restore(client_id, set_id, snapshot_id) as reader:

            def read(object_id: ObjectId, object_type: int) -> ArchiveContent:
                body = BytesIO()
                header = reader.read_object(object_id, body)
                return encryption.decrypt_content(key, id_key, header, body.getvalue(), client_id=client_id, key_id=key_id, expected_id=object_id, expected_type=object_type)

            root = read(reader.root_id, TYPE_SNAPSHOT)
            assert isinstance(root, SnapshotRootContent)
            directory = read(root.metadata_ids[0], TYPE_METADATA)
            assert isinstance(directory, MetaContent)
            cache_directory = read(directory.children[b".cache"], TYPE_METADATA)
            assert isinstance(cache_directory, MetaContent) and not cache_directory.children
            entry = read(directory.children[b"file"], TYPE_METADATA)
            assert isinstance(entry, MetaContent)
            result = bytearray()
            for object_id in entry.chunk_ids:
                chunk = read(object_id, TYPE_DATA)
                assert isinstance(chunk, DataContent)
                result.extend(chunk.data)
            return bytes(result)

    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()
    first = ServerFacade(tmp_path / "first", server_fqdn="backup.example.net")
    second = ServerFacade(tmp_path / "second", server_fqdn="backup.example.net")
    for facade in (first, second):
        facade.init_repository(client_id, {set_id: key_id})

    with patch.object(chunker, "iter_chunks", side_effect=small_chunks) as chunk_source, patch.object(backup_client, "_read_cached_chunk", wraps=backup_client._read_cached_chunk) as reread:
        assert restored_file(first, asyncio.run(upload(first))) == data
        assert chunk_source.call_count == 2
        chunk_source.reset_mock()
        assert restored_file(first, asyncio.run(upload(first))) == data
        chunk_source.assert_called_once()
        reread.assert_not_called()
        chunk_source.reset_mock()

        previous_cache = cache_path.read_bytes()
        previous_inode = cache_path.stat().st_ino
        assert restored_file(first, asyncio.run(upload(first, use_file_cache=False))) == data
        assert chunk_source.call_count == 2
        assert cache_path.stat().st_ino == previous_inode and cache_path.read_bytes() == previous_cache
        reread.assert_not_called()
        chunk_source.reset_mock()

        assert restored_file(second, asyncio.run(upload(second))) == data
        chunk_source.assert_called_once()
        assert reread.call_count == 4
        chunk_source.reset_mock()
        reread.reset_mock()

        before = source_file.stat()
        source_file.write_bytes(data.upper())
        os.utime(source_file, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = source_file.stat()
        assert after.st_mtime_ns == before.st_mtime_ns and after.st_ctime_ns != before.st_ctime_ns
        assert restored_file(second, asyncio.run(upload(second))) == data.upper()
        assert chunk_source.call_count == 2
        reread.assert_not_called()


@pytest.mark.parametrize(("comment", "error"), ((42, "Invalid snapshot comment"), ("x" * 41, "Snapshot comment must be at most 40 characters")))
def test_backup_rejects_invalid_start_comments(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, comment: str | int, error: str) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    client_id, set_id = uuid4(), uuid4()
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(client_id, {set_id: uuid4()})
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]
    start = json.dumps({"backup_set_id": str(set_id), "prune": "", "auto_cleanup": False, "comment": comment}).encode("utf-8")

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade), ClientConnection.open(command) as connector:
            with pytest.raises(ValueError, match=error):
                await connector.request(Action.BACKUP, 0, payload=start, sub_action=BackupSubAction.START)

    asyncio.run(check())
    assert not RepositoryService().find_by_client_id(tmp_path, client_id).snapshots


def test_backup_rejects_an_invalid_batch_after_start(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    client_id, set_id = uuid4(), uuid4()
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(client_id, {set_id: uuid4()})
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            async with ClientConnection.open(command) as connector:
                start = json.dumps({"backup_set_id": str(set_id), "prune": "", "auto_cleanup": False}).encode("utf-8")
                await connector.request(Action.BACKUP, 0, payload=start, sub_action=BackupSubAction.START)
                with pytest.raises(ValueError, match="Invalid object ID batch length"):
                    await connector.request(Action.BACKUP, 0, payload=b"x", sub_action=BackupSubAction.ANNOUNCE_OBJECTS)
                await connector.finish(Action.BACKUP)

    asyncio.run(check())


@pytest.mark.parametrize(
    ("setting", "delay", "active_kind"),
    ((None, 60, "backup"), ("2m", 120, "backup"), (None, 60, "maintenance")),
    ids=("default", "configured", "maintenance"),
)
def test_backup_retries_admission_silently_until_a_slot_is_available(
    tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], setting: str | None, delay: int, active_kind: OperationKind
) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    client_id, set_id, key_id = uuid4(), uuid4(), uuid4()
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(client_id, {set_id: key_id})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    (tmp_path / "source").write_bytes(b"backup data")
    set_file = tmp_path / "set.toml"
    set_file.write_text('[common]\npaths = ["source"]\n[compression]\nalgorithm = "none"\n', encoding="utf-8")
    if setting is not None:
        (tmp_path / "client.toml").write_text(f'[backup]\nretry_timeout = "{setting}"\n', encoding="utf-8")
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]
    actual_sleep = asyncio.sleep
    delays: list[float] = []

    async def check() -> UUID:
        with ExitStack() as active_operation:
            active_operation.enter_context(reserve_operation(active_kind))

            async def sleep(seconds: float) -> None:
                if seconds == 0:
                    await actual_sleep(0)
                    return
                delays.append(seconds)
                assert not tuple((repository.snapshots_root / str(set_id)).iterdir())
                if len(delays) == 2:
                    active_operation.close()

            monkeypatch.setattr(asyncio, "sleep", sleep)
            async with open_unix_socket(tmp_path / "server.sock", facade=facade), asyncio.timeout(10):
                committed, prune_status = await BackupOperations.upload_backup(set_file, set_id, bytes(32), client_id=client_id, key_id=key_id, id_hash=ObjectIdHash.SHA256, command=command)
                assert prune_status == PruneStatus.OK
                return committed

    limits = operation_limits_override.set((10, 1))
    metrics = ServerMetrics(backup_jobs_limit=1, memory_budget_bytes=128 * 1024**2)
    try:
        with current_metrics.set(metrics), patch.object(unix_socket, "_reply", wraps=unix_socket._reply) as reply:
            committed = asyncio.run(check())
    finally:
        operation_limits_override.reset(limits)

    assert delays == [delay, delay]
    assert capfd.readouterr() == ("", "")
    sample = metrics.registry.get_sample_value
    assert sample("p8472backup_backup_admission_waits_total") == 2
    assert sample("p8472backup_operations_total", {"operation": "backup", "result": "success"}) == 1
    assert sample("p8472backup_operations_total", {"operation": "backup", "result": "error"}) == 0
    uploads = [call.args[1] for call in reply.call_args_list if call.args[2] in (BackupSubAction.UPLOAD_OBJECTS, BackupSubAction.FINISH)]
    assert any(frame.sub_action == BackupSubAction.FINISH for frame in uploads)
    assert sample("p8472backup_backup_received_bytes_total") == sum(frame.payload_length for frame in uploads)
    assert {snapshot.snapshot_id for snapshot in RepositoryService.find_by_client_id(tmp_path, client_id).snapshots} == {committed}


def test_backup_does_not_retry_capacity_errors_after_admission(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    client_id, set_id, key_id = uuid4(), uuid4(), uuid4()
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(client_id, {set_id: key_id})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    (tmp_path / "source").write_bytes(b"backup data")
    set_file = tmp_path / "set.toml"
    set_file.write_text('[common]\npaths = ["source"]\n[compression]\nalgorithm = "none"\n', encoding="utf-8")
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade), asyncio.timeout(10):
            with pytest.raises(ValueError, match="Backup announcement failed"):
                await BackupOperations.upload_backup(set_file, set_id, bytes(32), client_id=client_id, key_id=key_id, id_hash=ObjectIdHash.SHA256, command=command)

    with patch.object(SnapshotWriter, "announce_objects", side_effect=ServerBusyError("Capacity unavailable")) as announce:
        asyncio.run(check())
    announce.assert_called_once()


@pytest.mark.parametrize(("setting", "window"), ((None, 2), (1, 1), (3, 3)))
def test_backup_sends_configured_window_before_first_reply(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, setting: int | None, window: int) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr("p8472backup.client.backup_operations.MAX_ANNOUNCED_OBJECTS", 1)
    command = [str(tmp_path / "8472backup-connector")]
    set_file = tmp_path / "set.toml"
    if setting is not None:
        (tmp_path / "client.toml").write_text(f"[backup]\nmax_in_flight_batches = {setting}\n", encoding="utf-8")
    key = b"test object identifier key only!"
    chunks = [b"first", b"second", b"third", b"fourth"]
    expected = [(digest(key, b"\x01\x00" + chunk, "sha256"),) for chunk in chunks]

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            start = await FrameHeader.read_from(reader)
            assert start.action == Action.BACKUP and start.sub_action == BackupSubAction.START
            await reader.readexactly(start.payload_length)
            writer.write(replace(start, payload_length=0).to_bytes())
            await writer.drain()
            for offset in range(0, len(chunks), window):
                group: list[tuple[FrameHeader, bytes]] = []
                async with asyncio.timeout(2):
                    for _ in chunks[offset : offset + window]:
                        request = await FrameHeader.read_from(reader)
                        assert request.sub_action == BackupSubAction.ANNOUNCE_OBJECTS
                        group.append((request, await reader.readexactly(request.payload_length)))
                for request, payload in group:
                    writer.write(request.to_bytes() + payload)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def check() -> None:
        async with await asyncio.start_unix_server(respond, path=tmp_path / "server.sock"):
            with patch.object(BackupOperations, "backup", return_value=((set_file, chunk) for chunk in chunks)):
                batches = [batch async for batch in BackupOperations.announce_objects(set_file, uuid4(), key, prune="", command=command)]
        assert batches == expected

    asyncio.run(check())


def test_backup_rejects_an_early_root_without_committing(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    client_id, set_id, key_id = uuid4(), uuid4(), uuid4()
    key = bytes(32)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(client_id, {set_id: key_id})
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]
    session = WriteSession(key, client_id=client_id, key_id=key_id)
    id_key = derive_id_key(key, client_id=client_id, key_id=key_id)
    data, _ = session.encrypt_content(DataContent(COMPRESSION_NONE, 3, b"abc"), id_key)
    root, body = session.encrypt_content(SnapshotRootContent({"backup_config": {}, "hash": "sha256"}), id_key)

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade), ClientConnection.open(command) as connector:
            start = json.dumps({"backup_set_id": str(set_id), "prune": "", "auto_cleanup": False}).encode("utf-8")
            await connector.request(Action.BACKUP, 0, payload=start, sub_action=BackupSubAction.START)
            assert await connector.request(Action.BACKUP, 32, payload=data.object_id, sub_action=BackupSubAction.ANNOUNCE_OBJECTS) == data.object_id
            with pytest.raises(ValueError, match="Snapshot root arrived before all requested objects were received"):
                await connector.request(Action.BACKUP, header.BACKUP_FINISH_REPLY_BYTES, payload=(root.to_header(), body), sub_action=BackupSubAction.FINISH, close_input=True)

    asyncio.run(check())
    assert not RepositoryService.find_by_client_id(tmp_path, client_id).snapshots


def test_backup_disconnect_after_upload_leaves_an_unpublished_run(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    client_id, set_id, key_id = uuid4(), uuid4(), uuid4()
    key = bytes(32)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(client_id, {set_id: key_id})
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]
    session = WriteSession(key, client_id=client_id, key_id=key_id)
    obj, body = session.encrypt_content(DataContent(COMPRESSION_NONE, 3, b"abc"), derive_id_key(key, client_id=client_id, key_id=key_id))

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade), ClientConnection.open(command) as connector:
            start = json.dumps({"backup_set_id": str(set_id), "prune": "", "auto_cleanup": False}).encode("utf-8")
            await connector.request(Action.BACKUP, 0, payload=start, sub_action=BackupSubAction.START)
            assert await connector.request(Action.BACKUP, 32, payload=obj.object_id, sub_action=BackupSubAction.ANNOUNCE_OBJECTS) == obj.object_id
            assert await connector.request(Action.BACKUP, 0, payload=(obj.to_header(), body), sub_action=BackupSubAction.UPLOAD_OBJECTS, close_input=True) == b""

    asyncio.run(check())
    assert not RepositoryService.find_by_client_id(tmp_path, client_id).snapshots
    assert len(list((repository.snapshots_root / str(set_id)).glob(".in-progress-*"))) == 1


@pytest.mark.parametrize("truncated", (False, True))
def test_backup_rejects_invalid_object_uploads(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, truncated: bool) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    client_id, set_id, key_id = uuid4(), uuid4(), uuid4()
    key = bytes(32)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(client_id, {set_id: key_id})
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]
    session = WriteSession(key, client_id=client_id, key_id=key_id)
    obj, body = session.encrypt_content(DataContent(COMPRESSION_NONE, 3, b"abc"), derive_id_key(key, client_id=client_id, key_id=key_id))

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade), ClientConnection.open(command) as connector:
            start = json.dumps({"backup_set_id": str(set_id), "prune": "", "auto_cleanup": False}).encode("utf-8")
            await connector.request(Action.BACKUP, 0, payload=start, sub_action=BackupSubAction.START)
            if truncated:
                assert await connector.request(Action.BACKUP, 32, payload=obj.object_id, sub_action=BackupSubAction.ANNOUNCE_OBJECTS) == obj.object_id
            payload = (obj.to_header(), body[:-1] if truncated else body)
            message = "Invalid backup object body length" if truncated else "Backup object was not requested"
            with pytest.raises(ValueError, match=message):
                await connector.request(Action.BACKUP, 0, payload=payload, sub_action=BackupSubAction.UPLOAD_OBJECTS)
            await connector.finish(Action.BACKUP)

    asyncio.run(check())
    assert not RepositoryService.find_by_client_id(tmp_path, client_id).snapshots


@pytest.mark.parametrize(("rss_headroom", "expected_window"), ((32 * 1024**2, 2), (0, 1)), ids=("with-headroom", "without-headroom"))
def test_upload_pipelines_announcements_and_handles_one_large_record(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, rss_headroom: int, expected_window: int) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    monkeypatch.setattr(backup_client, "client_rss_headroom", Mock(return_value=rss_headroom))
    monkeypatch.setattr(backup_client, "MAX_ANNOUNCED_OBJECTS", 1)
    monkeypatch.setattr(backup_client, "MAX_UPLOAD_BATCH_BYTES", 1024)
    monkeypatch.setattr(unix_socket, "MAX_UPLOAD_BATCH_BYTES", 1024)
    monkeypatch.setattr(encryption, "_MAX_SESSION_OBJECTS", 1)
    client_id, set_id, key_id = uuid4(), uuid4(), uuid4()
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(client_id, {set_id: key_id})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    source = tmp_path / "source"
    source.mkdir()
    for name in ("one", "two", "three"):
        (source / name).write_bytes(name.encode())
    (source / "large").write_bytes(b"abc" * 1024)
    set_file = tmp_path / "set.toml"
    set_file.write_text('[common]\npaths = ["source"]\n[compression]\nalgorithm = "none"\npadding = true\n', encoding="utf-8")
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]

    announced: set[FrameHeader] = set()
    highest_in_flight = 0
    send_request = ClientConnection.send_request
    read_response = ClientConnection.read_response

    async def track_send(self: ClientConnection, action: Action, *, payload: bytes | tuple[bytes, ...] = b"", sub_action: int = 0) -> FrameHeader:
        nonlocal highest_in_flight
        frame = await send_request(self, action, payload=payload, sub_action=sub_action)
        if frame.sub_action == BackupSubAction.ANNOUNCE_OBJECTS:
            announced.add(frame)
            highest_in_flight = max(highest_in_flight, len(announced))
        return frame

    async def track_response(self: ClientConnection, request: FrameHeader, max_response: int, *, final: bool = False, timeout: float | None = 10) -> bytes:
        payload = await read_response(self, request, max_response, final=final, timeout=timeout)
        if request.sub_action == BackupSubAction.ANNOUNCE_OBJECTS:
            announced.remove(request)
        return payload

    monkeypatch.setattr(ClientConnection, "send_request", track_send)
    monkeypatch.setattr(ClientConnection, "read_response", track_response)

    async def check() -> UUID:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            committed, prune_status = await BackupOperations.upload_backup(set_file, set_id, bytes(32), client_id=client_id, key_id=key_id, id_hash=ObjectIdHash.SHA256, command=command)
            assert prune_status == PruneStatus.OK
            return committed

    with patch.object(unix_socket, "TemporaryFile", wraps=TemporaryFile) as temporary_file:
        committed = asyncio.run(check())
        temporary_file.assert_called_once()
    assert highest_in_flight == expected_window and not announced
    assert {snapshot.snapshot_id for snapshot in RepositoryService.find_by_client_id(tmp_path, client_id).snapshots} == {committed}


def test_upload_flushes_repeated_chunks_during_a_long_scan(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    client_id, set_id, key_id = uuid4(), uuid4(), uuid4()
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(client_id, {set_id: key_id})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    chunk_times = (0, 14, 15, 29, 30, 44, 45, 59, 60, 74)
    (tmp_path / "source").write_bytes(bytes(64 * len(chunk_times)))
    set_file = tmp_path / "set.toml"
    set_file.write_text('[common]\npaths = ["source"]\n[compression]\nalgorithm = "none"\n', encoding="utf-8")
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]

    now = 0
    reading_chunks = False
    exchanges: list[tuple[int, int]] = []
    send_request = ClientConnection.send_request

    def repeated_chunks(source: BinaryIO, *, buffer: bytearray) -> Iterator[bytes]:
        nonlocal now, reading_chunks
        reading_chunks = True
        for now in chunk_times:
            yield source.read(64)
        reading_chunks = False

    async def track_send(self: ClientConnection, action: Action, *, payload: bytes | tuple[bytes, ...] = b"", sub_action: int = 0) -> FrameHeader:
        if reading_chunks:
            exchanges.append((now, sub_action))
        return await send_request(self, action, payload=payload, sub_action=sub_action)

    monkeypatch.setattr(backup_client, "monotonic", lambda: now)
    monkeypatch.setattr(ClientConnection, "send_request", track_send)

    async def check() -> tuple[UUID, PruneStatus]:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            return await BackupOperations.upload_backup(set_file, set_id, bytes(32), client_id=client_id, key_id=key_id, id_hash=ObjectIdHash.SHA256, command=command)

    with patch("p8472backup.client.chunker.iter_chunks", repeated_chunks):
        committed, prune_status = asyncio.run(check())
    assert exchanges == [
        (15, BackupSubAction.ANNOUNCE_OBJECTS),
        (15, BackupSubAction.UPLOAD_OBJECTS),
        (30, BackupSubAction.ANNOUNCE_OBJECTS),
        (45, BackupSubAction.ANNOUNCE_OBJECTS),
        (60, BackupSubAction.ANNOUNCE_OBJECTS),
    ]
    assert prune_status == PruneStatus.OK
    assert {snapshot.snapshot_id for snapshot in RepositoryService.find_by_client_id(tmp_path, client_id).snapshots} == {committed}


@pytest.fixture
def version_environment(tmp_path: Path, init_environment: dict[str, str]) -> dict[str, str]:
    state_root = Path(init_environment["TEST_STATE_ROOT"])
    state_root.parent.mkdir(mode=0o700)
    state_root.mkdir(mode=0o700)
    state = ClientState("backup.example.net", "192.0.2.42", uuid4(), uuid4(), "test", {"first": uuid4()}, backup_set_hashes={"first": ObjectIdHash.BLAKE3}, ssh_preconfigured=True)
    state_path = state_root / "backup.example.net.toml"
    state_path.write_text(state.to_toml(), encoding="utf-8")
    state_path.chmod(0o600)
    ssh = tmp_path / "ssh"
    ssh.write_text(
        f"""#!{sys.executable}
import os
import sys

assert "StrictHostKeyChecking=yes" in sys.argv
assert "HostName=192.0.2.42" in sys.argv
assert sys.argv[-3:] == ["--", "backup.example.net", "8472backup-connector"]
if log := os.environ.get("TEST_SSH_LOG"):
    with open(log, "a", encoding="ascii") as output:
        print(os.getpid(), file=output)
os.environ["SSH_CONNECTION"] = "192.0.2.5 12345 192.0.2.42 22"
os.execv({str(tmp_path / "8472backup-connector")!r}, ["8472backup-connector", {str(state.client_id)!r}])
""",
        encoding="utf-8",
    )
    ssh.chmod(0o700)
    return init_environment


def test_client_main_help_layout(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as result:
        client_main.main(["--help"])
    assert result.value.code == 0
    output = capsys.readouterr().out
    assert output.startswith("usage: 8472backup [-h] [--version] COMMAND ...\n")
    assert "positional arguments:" not in output
    assert "\n  COMMAND\n" not in output
    assert output.index("Commands:") < output.index("options:")
    assert output.count("server-list") == 1
    assert output.endswith("Run 8472backup <command> --help for command-specific help.\n\n")


def test_client_reports_unknown_command_with_help_hint(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as result:
        client_main.main(["sgsdfsfsf"])
    assert result.value.code == 2
    output = capsys.readouterr()
    assert not output.out
    assert output.err == "ERROR Unknown command 'sgsdfsfsf'.\nRun '8472backup --help' to list available commands.\n"


@pytest.mark.parametrize("arguments", (["list", "--quiet"], ["prune", "--quiet", "--dry-run"], ["prune", "--dry-run", "--quiet"]))
def test_client_quiet_rejects_output_commands(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as result:
        client_main.main(arguments)
    assert result.value.code == 2
    output = capsys.readouterr()
    assert not output.out
    assert ("not allowed with argument" if arguments[0] == "prune" else "unrecognized arguments:") in output.err


def test_client_quiet_reports_only_failures(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    set_id, key_id = state.backup_sets["first"], state.default_key_id
    protected = protect_key(bytes(KEY_SIZE), state.passphrase, client_id=state.client_id, key_id=key_id)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(state.client_id, {set_id: key_id}, backup_set_names={set_id: "first"}, protected_keys={key_id: protected})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    directory = Path(version_environment["P8472BACKUP_CONFIG_DIR"])
    (directory / "first.toml").write_text('[common]\npaths = ["source"]\n[scripts]\nbefore-backup = ["hook"]\n', encoding="utf-8")
    (directory / "source").write_text("backup data", encoding="utf-8")
    hook = directory / "hook"
    hook.write_text("#!/bin/sh\necho 'hook stdout'\necho 'hook stderr' >&2\n", encoding="utf-8")
    hook.chmod(0o700)
    ssh = tmp_path / "ssh"
    ssh.write_text(ssh.read_text(encoding="utf-8").replace("os.execv(", 'print("SSH notice", file=sys.stderr, flush=True)\nos.execv('), encoding="utf-8")

    async def verify() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            assert await _run_client(version_environment, "backup", "first", "--quiet", "--comment", "Before upgrade") == (0, b"", b"")
            (snapshot,) = RepositoryService.find_by_client_id(tmp_path, state.client_id).snapshots
            assert snapshot.comment == "Before upgrade"
            for command in ("check", "prune", "cleanup", "compact"):
                assert await _run_client(version_environment, command, "--quiet") == (0, b"", b"")
            assert await _run_client(version_environment, "check", "--repository-only") == (0, b"", b"SSH notice\nINFO Repository check passed.\n")
            hook.write_text(hook.read_text(encoding="utf-8") + "exit 7\n", encoding="utf-8")
            code, out, err = await _run_client(version_environment, "backup", "first", "--quiet")
            assert (code, out) == (1, b"")
            assert b"hook stdout\nhook stderr\n" in err
            assert b"ERROR Backup failed: before-backup script 'hook' failed: exit status 7" in err
        code, out, err = await _run_client(version_environment, "check", "--quiet")
        assert (code, out) == (1, b"")
        assert b"Backup server is not listening" in err

    asyncio.run(verify())


def test_client_server_list_shows_all_saved_addresses(version_environment: dict[str, str]) -> None:
    directory = Path(version_environment["TEST_STATE_ROOT"])
    (first_file,) = directory.glob("*.toml")
    first = client_state._read_state(first_file)
    retired = replace(first, fqdn=None, ip="192.0.2.43", client_id=uuid4(), repository_deleted=True)
    retired_file = directory / "192.0.2.43.toml"
    retired_file.write_text(retired.to_toml(), encoding="utf-8")
    retired_file.chmod(0o600)
    pending_file = directory / "pending.example.net.toml.pending"
    pending_file.write_text(replace(first, fqdn="pending.example.net").to_toml(), encoding="utf-8")
    pending_file.chmod(0o600)

    assert asyncio.run(_run_client(version_environment | {"PATH": ""}, "server-list")) == (0, b"SERVER  FQDN OR IP\n1       192.0.2.43\n2       backup.example.net\n", b"")


@pytest.mark.parametrize("state_exists", (False, True))
def test_client_server_list_prints_empty_table(init_environment: dict[str, str], state_exists: bool) -> None:
    directory = Path(init_environment["TEST_STATE_ROOT"])
    if state_exists:
        directory.parent.mkdir(mode=0o700)
        directory.mkdir(mode=0o700)

    assert asyncio.run(_run_client(init_environment | {"PATH": ""}, "server-list")) == (0, b"SERVER  FQDN OR IP\n", b"")
    assert directory.exists() == state_exists


def test_client_server_list_rejects_insecure_state(version_environment: dict[str, str]) -> None:
    (path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    path.chmod(0o644)

    code, stdout, stderr = asyncio.run(_run_client(version_environment | {"PATH": ""}, "server-list"))
    assert (code, stdout) == (1, b"")
    assert b"mode 0600" in stderr


def test_client_list_state_aligns_unquoted_set_names(version_environment: dict[str, str]) -> None:
    (path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    combining_name, escaped_name, wide_name = "Cafe\u0301", "line\nbreak", "資料管理"
    sets = {name: uuid4() for name in (combining_name, escaped_name, wide_name)}
    state = replace(client_state._read_state(path), backup_sets=sets, backup_set_hashes=dict.fromkeys(sets, ObjectIdHash.BLAKE3))
    path.write_text(state.to_toml(), encoding="utf-8")

    code, stdout, stderr = asyncio.run(_run_client(version_environment | {"PATH": ""}, "list-state"))
    assert (code, stderr) == (0, b"")
    assert stdout.decode().splitlines()[5:] == [
        f"{'SET':11}  {'SET UUID':36}  {'KEY DOMAIN UUID':36}  STATUS",
        f"{combining_name}         {sets[combining_name]}  {state.default_key_id}  active",
        f"line\\nbreak  {sets[escaped_name]}  {state.default_key_id}  active",
        f"{wide_name}     {sets[wide_name]}  {state.default_key_id}  active",
    ]


def test_client_prints_selected_server_version_over_ssh(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(server_main, "VERSION", "0.1-test (git 1234567)")
    caplog.set_level(logging.INFO, logger="p8472backup")
    state_root = Path(version_environment["TEST_STATE_ROOT"])
    result = (0, b"0.1-test (git 1234567)\n", b"")

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock"):
            assert await _run_client(version_environment | {"P8472BACKUP_ENV": "invalid"}, "server-version") == result
            other_state = ClientState("other.example.net", "192.0.2.43", uuid4(), uuid4(), "test", {"first": uuid4()}, backup_set_hashes={"first": ObjectIdHash.BLAKE3}, ssh_preconfigured=True)
            other_path = state_root / "other.example.net.toml"
            other_path.write_text(other_state.to_toml(), encoding="utf-8")
            other_path.chmod(0o600)
            assert await _run_client(version_environment, "server-version") == (1, b"", b"ERROR Server version request failed: Multiple client state files found; specify --server\n")
            assert await _run_client(version_environment, "server-version", "--server", "192.0.2.42") == result

    asyncio.run(check())
    assert len(caplog.record_tuples) == 2
    for logger, level, message in caplog.record_tuples:
        assert (logger, level) == ("p8472backup", logging.INFO)
        assert re.fullmatch(rf"Unix socket request protocol_version={header.PROTOCOL_VERSION} action=VERSION request_id=\d+ client_ip=192\.0\.2\.5", message)


def test_client_unlocks_the_registered_key_over_ssh(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PATH", "PYTHONPATH", "P8472BACKUP_CONFIG_DIR"):
        monkeypatch.setenv(name, version_environment[name])
    monkeypatch.setattr(client_state, "client_state_directory", lambda: Path(version_environment["TEST_STATE_ROOT"]))
    with client_state.locked_client_state(None) as (_, state, _):
        set_id = state.backup_sets["first"]

    original_key = bytes(range(KEY_SIZE))
    key_id = state.default_key_id
    protected_key = protect_key(original_key, state.passphrase, client_id=state.client_id, key_id=key_id)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(state.client_id, {set_id: key_id}, protected_keys={key_id: protected_key})
    key_file = repository.protected_key_file(key_id)

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            assert await BackupOperations.unlock_key(state, set_id) == original_key
            with pytest.raises(ValueError, match="Backup set is not registered"):
                await BackupOperations.unlock_key(state, uuid4())
            with pytest.raises(ValueError, match=rf"Could not unlock key domain {key_id}"):
                await BackupOperations.unlock_key(replace(state, passphrase=state.passphrase + "?"), set_id)
            key_file.write_bytes(b"{}")
            with pytest.raises(ValueError, match=rf"Invalid protected key for key domain {key_id}"):
                await BackupOperations.unlock_key(state, set_id)
            key_file.unlink()
            with pytest.raises(ValueError, match=rf"Protected key for key domain {key_id} is missing"):
                await BackupOperations.unlock_key(state, set_id)
            key_file.mkdir()
            with pytest.raises(ValueError, match="Protected key retrieval failed"):
                await BackupOperations.unlock_key(state, set_id)
        async with open_unix_socket(tmp_path / "server.sock"):
            with pytest.raises(ValueError, match="storage.storage_root is not configured"):
                await BackupOperations.unlock_key(state, set_id)

    asyncio.run(check())


@pytest.mark.parametrize("blocked_action", (Action.GET_PROTECTED_KEY, Action.BACKUP), ids=("protected-key", "backup-start"))
def test_backup_retries_when_the_repository_lock_is_held(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, blocked_action: Action) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    set_id, key_id = state.backup_sets["first"], state.default_key_id
    protected = protect_key(bytes(KEY_SIZE), state.passphrase, client_id=state.client_id, key_id=key_id)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(state.client_id, {set_id: key_id}, backup_set_names={set_id: "first"}, protected_keys={key_id: protected})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    directory = Path(version_environment["P8472BACKUP_CONFIG_DIR"])
    (directory / "client.toml").write_text('[backup]\nretry_timeout = "1s"\n', encoding="utf-8")
    (directory / "first.toml").write_text('[common]\npaths = ["source"]\n[scripts]\nbefore-backup = ["hook"]\n', encoding="utf-8")
    (directory / "source").write_bytes(b"backup data")
    hook = directory / "hook"
    hook.write_text("#!/bin/sh\necho before >> hook-calls\n", encoding="utf-8")
    hook.chmod(0o700)
    blocked_sub_action = header.NO_SUB_ACTION if blocked_action == Action.GET_PROTECTED_KEY else BackupSubAction.START
    replies: list[tuple[int, bytes]] = []
    reply = unix_socket._reply

    async def check() -> UUID:
        with ExitStack() as contention:
            if blocked_action == Action.GET_PROTECTED_KEY:
                contention.enter_context(RepositoryLock(repository.path))

            async def observe_reply(writer: asyncio.StreamWriter, request: FrameHeader, sub_action: int, payload: bytes) -> None:
                if blocked_action == Action.BACKUP and request.action == Action.GET_PROTECTED_KEY and sub_action == header.NO_SUB_ACTION:
                    contention.enter_context(RepositoryLock(repository.path))
                if (request.action, request.sub_action) == (blocked_action, blocked_sub_action):
                    if not replies:
                        assert not tuple((repository.snapshots_root / str(set_id)).iterdir())
                        contention.close()
                    replies.append((sub_action, payload))
                await reply(writer, request, sub_action, payload)

            monkeypatch.setattr(unix_socket, "_reply", observe_reply)
            async with open_unix_socket(tmp_path / "server.sock", facade=facade):
                return _assert_committed_snapshot(await _run_client(version_environment, "backup", "first"), "first")

    committed = asyncio.run(check())
    assert len(replies) == 2
    assert replies[0] == (BackupSubAction.WAIT, b"")
    assert replies[1][0] == blocked_sub_action
    assert (directory / "hook-calls").read_text(encoding="utf-8") == "before\n"
    assert {snapshot.snapshot_id for snapshot in RepositoryService.find_by_client_id(tmp_path, state.client_id).snapshots} == {committed}


def test_backup_starts_when_the_mount_goes_idle(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", version_environment["PYTHONPATH"])
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    set_id, key_id = state.backup_sets["first"], state.default_key_id
    protected = protect_key(bytes(KEY_SIZE), state.passphrase, client_id=state.client_id, key_id=key_id)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net", mount_idle_timeout=1)
    repository = facade.init_repository(state.client_id, {set_id: key_id}, backup_set_names={set_id: "first"}, protected_keys={key_id: protected})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    directory = Path(version_environment["P8472BACKUP_CONFIG_DIR"])
    (directory / "first.toml").write_text('[common]\npaths = ["source"]\n', encoding="utf-8")
    (directory / "source").write_bytes(b"backup data")
    root = Object(TYPE_SNAPSHOT, b"r" * OBJECT_ID_SIZE, ENCRYPTED_BODY_OVERHEAD)
    first = facade.backup(state.client_id, set_id, iter([(root, BytesIO(bytes(root.length)))]), prune="")
    scope = set_id.bytes + first.snapshot_id.bytes
    command = [str(tmp_path / "8472backup-connector"), str(state.client_id)]

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade), ClientConnection.open(command) as mount:
            await mount.request(Action.MOUNT, 4096, payload=scope, sub_action=header.MountSubAction.ROOT)
            released = facade.active_mounts[state.client_id]
            assert reserved_workspace_bytes() > 0
            backup = asyncio.create_task(_run_client(version_environment, "backup", "first"))
            await asyncio.sleep(0.6)
            response = await mount.request(Action.GET_PROTECTED_KEY, header.MAX_PROTECTED_KEY_BYTES, payload=set_id.bytes)
            assert ProtectedKey.from_record(json.loads(response)) == protected
            await asyncio.sleep(0.5)
            assert not released.is_set() and not backup.done()
            await asyncio.wait_for(released.wait(), 3)
            _assert_committed_snapshot(await backup, "first")
            assert reserved_workspace_bytes() == 0
            with RepositoryLock(repository.path):
                assert not facade.active_mounts
            await mount.request(Action.MOUNT, 4096, payload=scope, sub_action=header.MountSubAction.ROOT)
            assert facade.active_mounts[state.client_id] is not released
            await mount.finish(Action.MOUNT)
            assert not facade.active_mounts and reserved_workspace_bytes() == 0

    token = operation_limits_override.set((1, 1))
    try:
        asyncio.run(check())
    finally:
        operation_limits_override.reset(token)


@pytest.mark.parametrize("action", (Action.GET_PROTECTED_KEY, Action.BACKUP))
def test_mount_wait_timeout_is_terminal(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, action: Action) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    client_id, set_id = uuid4(), uuid4()
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net", mount_idle_timeout=1)
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]

    async def check() -> None:
        facade.active_mounts[client_id] = asyncio.Event()
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            with pytest.raises(ValueError, match="Mount still holds the repository lock after 1 s"):
                if action == Action.GET_PROTECTED_KEY:
                    await ClientConnection.exchange(action, 256, command=command, payload=set_id.bytes)
                else:
                    start = json.dumps({"backup_set_id": str(set_id), "prune": "", "auto_cleanup": True}).encode()
                    await ClientConnection.exchange(action, 0, command=command, payload=start, sub_action=BackupSubAction.START)
            assert not facade.active_mounts[client_id].is_set()

    assert header.BACKUP_LOCK_GRACE == 30
    monkeypatch.setattr(header, "BACKUP_LOCK_GRACE", 0)
    asyncio.run(check())


@pytest.mark.parametrize("command", ("backup", "backup-all"))
def test_backup_rejects_a_long_comment_before_reading_state(init_environment: dict[str, str], command: str) -> None:
    assert asyncio.run(_run_client(init_environment | {"PATH": ""}, command, "--comment", "写" * 41)) == (
        1,
        b"",
        f"ERROR {command.capitalize()} failed: Snapshot comment must be at most 40 characters\n".encode(),
    )


@pytest.mark.parametrize("retired", (False, True))
def test_backup_all_requires_an_active_registration(version_environment: dict[str, str], retired: bool) -> None:
    (path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    if retired:
        path.write_text(replace(client_state._read_state(path), repository_deleted=True).to_toml(), encoding="utf-8")
        message = b"No active backup repositories registered"
    else:
        path.unlink()
        message = b"No client state found. Run '8472backup init' for a new repository or restore the existing client state."
    assert asyncio.run(_run_client(version_environment | {"PATH": ""}, "backup-all")) == (1, b"", b"ERROR Backup-all failed: " + message + b"\n")


@pytest.mark.parametrize(
    ("failure", "warning"),
    (
        (PermissionError("Catalogue unlink failed"), "Prune failed. To retry, run `8472backup prune --set first`."),
        (MemoryBusyError("Prune workspace busy"), "Prune deferred because server memory was busy. To retry, run `8472backup prune --set first`."),
        (TrustedTimeError("Trusted time reference expired"), "Prune failed. To retry, run `8472backup prune --set first`."),
    ),
    ids=("failed", "deferred", "trusted-time"),
)
def test_backup_reports_post_commit_prune_result(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: Exception, warning: str) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    set_id, key_id = state.backup_sets["first"], state.default_key_id
    protected = protect_key(bytes(KEY_SIZE), state.passphrase, client_id=state.client_id, key_id=key_id)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(state.client_id, {set_id: key_id}, backup_set_names={set_id: "first"}, protected_keys={key_id: protected})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    directory = Path(version_environment["P8472BACKUP_CONFIG_DIR"])
    (directory / "first.toml").write_text('[common]\npaths = ["source"]\n[scripts]\non-error = ["hook"]\n', encoding="utf-8")
    (directory / "source").write_bytes(b"backup data")
    hook = directory / "hook"
    hook.write_text("#!/bin/sh\n: > backup-failed\n", encoding="utf-8")
    hook.chmod(0o700)

    async def check() -> UUID:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            with patch.object(SnapshotService, "prune", side_effect=failure) as prune:
                result = await _run_client(version_environment, "backup", "first")
            prune.assert_called_once()
            (snapshot,) = RepositoryService.find_by_client_id(tmp_path, state.client_id).snapshots
            assert result == (0, b"", f"INFO Committed snapshot {snapshot.snapshot_id} for backup set 'first'.\nWARNING {warning}\n".encode())
            assert not (directory / "backup-failed").exists()
            code, listing, error = await _run_client(version_environment, "list", "--set", "first")
            assert (code, error) == (0, b"")
            assert str(snapshot.snapshot_id).encode() in listing
            return snapshot.snapshot_id

    committed = asyncio.run(check())
    assert any(str(committed) in message and str(failure) in message for message in caplog.messages)


@pytest.mark.parametrize("fail_first", (False, True))
def test_backup_all_active_sets_for_the_selected_server(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, fail_first: bool) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    state = replace(
        state,
        backup_sets=state.backup_sets | {"second": uuid4(), "retired": uuid4()},
        backup_set_hashes=state.backup_set_hashes | {"second": ObjectIdHash.SHA256, "retired": ObjectIdHash.BLAKE3},
        deleted_backup_sets=frozenset({"retired"}),
    )
    state_path.write_text(state.to_toml(), encoding="utf-8")
    other_state_path = state_path.with_name("other.example.net.toml")
    other = replace(state, fqdn="other.example.net", ip="192.0.2.43", client_id=uuid4())
    other_state_path.write_text(other.to_toml(), encoding="utf-8")
    other_state_path.chmod(0o600)
    protected = protect_key(bytes(KEY_SIZE), state.passphrase, client_id=state.client_id, key_id=state.default_key_id)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(
        state.client_id,
        {set_id: state.default_key_id for set_id in state.backup_sets.values()},
        backup_set_names={set_id: name for name, set_id in state.backup_sets.items()},
        protected_keys={state.default_key_id: protected},
    )
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    facade.remove_backup_set(state.client_id, state.backup_sets["retired"])
    comment = "写真" * 20

    directory = Path(version_environment["P8472BACKUP_CONFIG_DIR"])
    for name in ("first", "second"):
        (directory / f"{name}.toml").write_text(f'[common]\npaths = ["{name}.txt"]\n', encoding="utf-8")
        if name != "first" or not fail_first:
            (directory / f"{name}.txt").write_text(name, encoding="utf-8")

    async def check() -> None:
        local = {key: value for key, value in version_environment.items() if not key.startswith("SSH_")}
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            assert await _run_client(local, "backup") == (1, b"", b"ERROR Backup failed: Multiple client state files found; specify --server\n")
            result = await _run_client(local, "backup", "--server", "backup.example.net", "--comment", comment)
            snapshots = {entry.name: entry.snapshots for entry in facade.list(state.client_id).backup_sets}
            messages = [f"INFO Committed snapshot {snapshots[name][0].snapshot_id} for backup set {name!r}.".encode() for name in ("first", "second") if snapshots[name]]
            if fail_first:
                assert result[:2] == (1, b"")
                assert b"Push backup failed server=backup.example.net set=first" in result[2]
                assert result[2].splitlines()[1:] == messages
            else:
                assert result == (0, b"", b"\n".join(messages) + b"\n")
            code, listing, error = await _run_client(local, "list", "--server", "backup.example.net")
            assert (code, error) == (0, b"")
            assert listing.count(comment.encode()) == len(messages)

    asyncio.run(check())
    listed = {backup_set.name: backup_set.snapshots for backup_set in facade.list(state.client_id).backup_sets}
    assert {name: len(snapshots) for name, snapshots in listed.items()} == {"first": int(not fail_first), "second": 1, "retired": 0}
    for name in ("first", "second"):
        if listed[name]:
            assert listed[name][0].comment == comment
            backup_set_id = state.backup_sets[name]
            snapshot_id = listed[name][0].snapshot_id
            with facade.restore(state.client_id, backup_set_id, snapshot_id) as snapshot:
                body = BytesIO()
                header = snapshot.read_object(snapshot.root_id, body)
                reader = ReadSession(bytes(KEY_SIZE), client_id=state.client_id, key_id=state.default_key_id)
                root = reader.decrypt_content(header, body.getvalue(), expected_id=snapshot.root_id, expected_type=TYPE_SNAPSHOT)
                assert isinstance(root, SnapshotRootContent)
                assert root.description["hash"] == state.backup_set_hashes[name]


@pytest.mark.parametrize("first_failure", (None, "missing-repository", "retired-sets"))
def test_backup_all_runs_each_active_server(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, first_failure: str | None) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    first = client_state._read_state(state_path)
    other = replace(first, fqdn="other.example.net", ip="192.0.2.43", client_id=uuid4(), backup_sets={"first": uuid4()})
    retired = replace(first, fqdn="retired.example.net", ip="192.0.2.44", client_id=uuid4(), repository_deleted=True)
    for state in (other, retired):
        path = state_path.with_name(f"{state.fqdn}.toml")
        path.write_text(state.to_toml(), encoding="utf-8")
        path.chmod(0o600)
    if first_failure == "retired-sets":
        state_path.write_text(replace(first, deleted_backup_sets=frozenset(first.backup_sets)).to_toml(), encoding="utf-8")

    targets = {state.fqdn: (state.ip, str(state.client_id)) for state in (first, other)}
    (tmp_path / "ssh").write_text(
        f"""#!{sys.executable}
import os
import sys

ip, client_id = {targets!r}[sys.argv[-2]]
assert f"HostName={{ip}}" in sys.argv
os.execv({str(tmp_path / "8472backup-connector")!r}, ["8472backup-connector", client_id])
""",
        encoding="utf-8",
    )
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    for state in (first, other):
        if state is first and first_failure == "missing-repository":
            continue
        key_id = state.default_key_id
        protected = protect_key(bytes(KEY_SIZE), state.passphrase, client_id=state.client_id, key_id=key_id)
        facade.init_repository(state.client_id, {state.backup_sets["first"]: key_id}, protected_keys={key_id: protected})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    config = Path(version_environment["P8472BACKUP_CONFIG_DIR"])
    (config / "source").write_text("backup data", encoding="utf-8")
    (config / "first.toml").write_text('[common]\npaths = ["source"]\n[scripts.server."other.example.net"]\nbefore-backup = ["hook"]\n', encoding="utf-8")
    hook = config / "hook"
    hook.write_text("#!/bin/sh\necho other >> hook-calls\n", encoding="utf-8")
    hook.chmod(0o700)

    async def check() -> tuple[int, bytes, bytes]:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            return await _run_client(version_environment, "backup-all", "--comment", "Before upgrade", "--quiet")

    code, stdout, stderr = asyncio.run(check())
    assert stdout == b""
    if first_failure is None:
        assert (code, stderr) == (0, b"")
        assert {snapshot.comment for snapshot in RepositoryService.find_by_client_id(tmp_path, first.client_id).snapshots} == {"Before upgrade"}
    else:
        assert code == 1
        assert b"ERROR Push backup failed server=backup.example.net " in stderr
        assert b"retired.example.net" not in stderr
        assert b"INFO" not in stderr
    (snapshot,) = RepositoryService.find_by_client_id(tmp_path, other.client_id).snapshots
    assert snapshot.comment == "Before upgrade"
    assert (config / "hook-calls").read_text(encoding="utf-8") == "other\n"


def test_push_uploads_only_missing_objects_and_compacts_expired_snapshots(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    set_id = state.backup_sets["first"]
    key_id = state.default_key_id
    key = bytes(range(KEY_SIZE))
    protected = protect_key(key, state.passphrase, client_id=state.client_id, key_id=key_id)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(state.client_id, {set_id: key_id}, backup_set_names={set_id: "first"}, protected_keys={key_id: protected})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    source = tmp_path / "source"
    source.mkdir()
    changed = source / "changed"
    changed.write_bytes(b"first version")
    (source / "stable").write_bytes(b"unchanged bytes")
    set_file = Path(version_environment["P8472BACKUP_CONFIG_DIR"]) / "first.toml"
    (set_file.parent / "client.toml").write_text(
        '[compression]\npadding = true\n[cleanup]\nauto-cleanup = false\n[cleanup.server."backup.example.net"]\nauto-cleanup = true\n',
        encoding="utf-8",
    )
    set_file.write_text(
        """[common]
paths = ["../source"]
[compression]
algorithm = "none"
[retention]
days = 2
[retention.server."backup.example.net"]
months = 1
""",
        encoding="utf-8",
    )
    marker = repository.snapshots_root / str(set_id) / f".in-progress-{uuid4()}"
    marker.touch()

    uploaded: list[Object] = []
    committed_ids: list[UUID] = []
    receive_objects = unix_socket._receive_objects
    reply = unix_socket._reply

    def observe_objects(request: FrameHeader, snapshot: SnapshotWriter, read: Callable[[int], bytes]) -> Iterator[tuple[Object, BinaryIO]]:
        for obj, body in receive_objects(request, snapshot, read):
            assert obj.length == padme_size(obj.length)
            uploaded.append(obj)
            yield obj, body

    async def observe_reply(writer: asyncio.StreamWriter, request: FrameHeader, sub_action: int, payload: bytes) -> None:
        if request.action == Action.BACKUP and sub_action == BackupSubAction.FINISH:
            assert len(payload) == header.BACKUP_FINISH_REPLY_BYTES and payload[header.UUID_BYTES] == PruneStatus.OK
            snapshot_id = UUID(bytes=payload[: header.UUID_BYTES])
            registry = json.loads((repository.path / SNAPSHOT_REGISTRY_NAME).read_text(encoding="utf-8"))
            assert registry["snapshots"][str(snapshot_id)] == str(set_id)
            committed_ids.append(snapshot_id)
        await reply(writer, request, sub_action, payload)

    monkeypatch.setattr(unix_socket, "_receive_objects", observe_objects)
    monkeypatch.setattr(unix_socket, "_reply", observe_reply)

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            assert _assert_committed_snapshot(await _run_client(version_environment, "backup", "first"), "first") == committed_ids[-1]
            assert not marker.exists()
            assert uploaded[-1].object_type == TYPE_SNAPSHOT
            assert Counter(obj.object_type for obj in uploaded) == {TYPE_DATA: 2, TYPE_METADATA: 3, TYPE_SNAPSHOT: 1}
            first_root = uploaded[-1].object_id
            uploaded.clear()

            clock.now.return_value += timedelta(seconds=1)
            clock.bounds.return_value = (clock.now.return_value,) * 2
            assert _assert_committed_snapshot(await _run_client(version_environment, "backup", "first"), "first") == committed_ids[-1]
            assert [(obj.object_type, obj.object_id) for obj in uploaded] == [(TYPE_SNAPSHOT, first_root)]
            uploaded.clear()

            clock.now.return_value += timedelta(seconds=1)
            clock.bounds.return_value = (clock.now.return_value,) * 2
            changed.write_bytes(b"second version")
            assert _assert_committed_snapshot(await _run_client(version_environment, "backup", "first"), "first") == committed_ids[-1]
            assert uploaded[-1].object_type == TYPE_SNAPSHOT and uploaded[-1].object_id != first_root
            assert Counter(obj.object_type for obj in uploaded) == {TYPE_DATA: 1, TYPE_METADATA: 2, TYPE_SNAPSHOT: 1}

            assert len(set(committed_ids)) == 3
            status, stdout, stderr = await _run_client(version_environment, "list", "--set", "first")
            assert (status, stderr) == (0, b"")
            assert f"## Backup set  first ({set_id})\n".encode() in stdout
            assert all(str(snapshot_id).encode() in stdout for snapshot_id in committed_ids)

            service = RepositoryService()
            snapshots = SnapshotService()
            first = snapshots.get_snapshot(repository, set_id, committed_ids[0])
            latest = snapshots.get_snapshot(repository, set_id, committed_ids[-1])
            expired_ids = first.object_catalog.object_ids - latest.object_catalog.object_ids
            assert expired_ids and first.root_id in expired_ids
            pack_directory = repository.packs_root / str(key_id)
            original_packs = {path.name: path.stat().st_size for path in pack_directory.glob("*.pack")}
            assert len(original_packs) == 2

            assert facade.prune(state.client_id, set_id) == ()
            with service.locked_repository(tmp_path, state.client_id) as (current, lock):
                assert service.read_prune_rule(current, current.get_active_backup_set(set_id), lock) == "1M"
                snapshots.compact(current, lock, threshold_percent=25)
            assert {path.name: path.stat().st_size for path in pack_directory.glob("*.pack")} == original_packs

            clock.now.return_value += timedelta(days=8)
            clock.bounds.return_value = (clock.now.return_value,) * 2
            assert set(facade.prune(state.client_id, set_id)) == set(committed_ids[:2])
            with service.locked_repository(tmp_path, state.client_id) as (current, lock):
                snapshots.compact(current, lock, threshold_percent=25)
                with LocationIndex.load_from(current.index_directory / str(key_id), lock) as index:
                    assert all(index.get(object_id) is None for object_id in expired_ids)
                    assert all(index.get(object_id) is not None for object_id in latest.object_catalog.object_ids)
            assert sum(path.stat().st_size for path in pack_directory.glob("*.pack")) < sum(original_packs.values())
            facade.check(state.client_id)

            status, stdout, stderr = await _run_client(version_environment, "list", "--set", "first")
            assert (status, stderr) == (0, b"")
            assert str(latest.snapshot_id).encode() in stdout
            assert all(str(snapshot_id).encode() not in stdout for snapshot_id in committed_ids[:2])

    asyncio.run(check())

    id_hash = state.backup_set_hashes["first"]
    id_key = derive_id_key(key, client_id=state.client_id, key_id=key_id, id_hash=id_hash)
    with facade.restore(state.client_id, set_id, committed_ids[-1]) as reader:

        def read(object_id: ObjectId, object_type: int) -> ArchiveContent:
            data = BytesIO()
            obj = reader.read_object(object_id, data)
            return decrypt_content(key, id_key, obj, data.getvalue(), client_id=state.client_id, key_id=key_id, expected_id=object_id, expected_type=object_type, id_hash=id_hash)

        root = read(reader.root_id, TYPE_SNAPSHOT)
        assert isinstance(root, SnapshotRootContent)
        assert root.description["hash"] == id_hash
        assert root.description["backup_config"] == {
            "common": {"paths": ["../source"]},
            "compression": {"algorithm": "none", "padding": True},
            "retention": {"months": 1},
            "cleanup": {"auto-cleanup": True},
        }
        (directory_id,) = root.metadata_ids
        directory = read(directory_id, TYPE_METADATA)
        assert isinstance(directory, MetaContent)
        for name, expected in ((b"changed", b"second version"), (b"stable", b"unchanged bytes")):
            entry = read(directory.children[name], TYPE_METADATA)
            assert isinstance(entry, MetaContent)
            (chunk_id,) = entry.chunk_ids
            chunk = read(chunk_id, TYPE_DATA)
            assert isinstance(chunk, DataContent) and chunk.data == expected


@pytest.mark.parametrize("data_batch", (False, True), ids=("metadata", "data"))
def test_object_batch_verifies_complete_records_in_requested_order(data_batch: bool) -> None:
    key, client_id, key_id = bytes(KEY_SIZE), uuid4(), uuid4()
    id_hash = ObjectIdHash.BLAKE3
    id_key = derive_id_key(key, client_id=client_id, key_id=key_id, id_hash=id_hash)
    writer = WriteSession(key, client_id=client_id, key_id=key_id)
    reader = ReadSession(key, client_id=client_id, key_id=key_id)
    first = DataContent(COMPRESSION_NONE, 5, b"first") if data_batch else MetaContent({"type": "directory", "mode": "0755"})
    second = DataContent(COMPRESSION_NONE, 6, b"second") if data_batch else MetaContent({"type": "directory", "mode": "0700"})
    first_header, first_body = writer.encrypt_content(first, id_key, id_hash=id_hash)
    second_header, second_body = writer.encrypt_content(second, id_key, id_hash=id_hash)
    root = SnapshotRootContent({"backup_config": {}, "hash": id_hash.value}, (first_header.object_id, second_header.object_id))
    root_header, root_body = writer.encrypt_content(root, id_key, id_hash=id_hash)
    reader.decrypt_content(root_header, root_body, expected_id=root_header.object_id, expected_type=TYPE_SNAPSHOT)
    first_record = first_header.to_header() + first_body
    second_record = second_header.to_header() + second_body
    ids = (first_header.object_id, second_header.object_id)

    def decode(records: bytes) -> list[ArchiveContent]:
        if data_batch:
            return list(decode_object_batch(records, ids, reader, object_type=TYPE_DATA))
        return list(decode_metadata_batch(records, ids, reader))

    assert decode(first_record + second_record) == [first, second]
    assert decode(first_record) == [first]
    assert decode(b"") == []
    with pytest.raises(ValueError, match="Unexpected object ID"):
        decode(second_record + first_record)
    for malformed in (first_record + second_record[:-1], first_record + second_record + b"extra"):
        with pytest.raises(ValueError, match="batch response"):
            decode(malformed)
    with pytest.raises(ValueError, match="Object authentication failed"):
        decode(first_record + second_record[:-1] + bytes((second_record[-1] ^ 1,)))


def test_snapshot_diff_compares_authenticated_paths_within_one_set(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    first, second = state.backup_sets["first"], uuid4()
    key_id, key = state.default_key_id, bytes(KEY_SIZE)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(
        state.client_id,
        {first: key_id, second: key_id},
        backup_set_names={first: "first", second: "second"},
        protected_keys={key_id: protect_key(key, state.passphrase, client_id=state.client_id, key_id=key_id)},
    )
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.side_effect = lambda: (clock.now(),) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    def publish(set_id: UUID, files: dict[str, tuple[bytes, str]], *, other_mode: str = "0644", algorithm: ObjectIdHash = ObjectIdHash.BLAKE3, duplicate_root: bool = False) -> UUID:
        session = WriteSession(key, client_id=state.client_id, key_id=key_id)
        id_key = derive_id_key(key, client_id=state.client_id, key_id=key_id, id_hash=algorithm)
        records: list[tuple[Object, BinaryIO]] = []

        def append(content: ArchiveContent) -> ObjectId:
            obj, encrypted = session.encrypt_content(content, id_key, id_hash=algorithm)
            records.append((obj, BytesIO(encrypted)))
            return obj.object_id

        children = {}
        for name, (body, mode) in files.items():
            path = f"docs/{name}".encode()
            chunk = append(DataContent(COMPRESSION_NONE, len(body), body))
            children[name.encode()] = append(MetaContent({"type": "file", "path_b64": b64encode(path).decode(), "mode": mode, "size": len(body)}, (chunk,)))
        directory = append(MetaContent({"type": "directory", "path_b64": "ZG9jcw=="}, children=children))
        other_root = append(MetaContent({"type": "file", "path_b64": "b3RoZXIvbm90ZXM=", "mode": other_mode}))
        roots = (directory, directory if duplicate_root else other_root)
        append(SnapshotRootContent({"backup_config": {}, "hash": algorithm.value}, roots))
        return facade.backup(state.client_id, set_id, iter(records), prune="").snapshot_id

    old_files = {"gone": (b"x", "0644"), "mode": (b"x", "0644"), "report": (b"old", "0644"), "both": (b"old", "0644"), "same": (b"x", "0644")}
    new_files = {"added\nname": (b"x", "0644"), "mode": (b"x", "0600"), "report": (b"newer", "0644"), "both": (b"new", "0600"), "same": (b"x", "0644")}
    old = publish(first, old_files)
    new = publish(first, new_files, other_mode="0600")
    foreign = publish(second, new_files)
    other_hash = publish(first, new_files, algorithm=ObjectIdHash.SHA256)
    malformed = publish(first, new_files, duplicate_root=True)

    open_object = SnapshotReader.open_object

    @contextmanager
    def metadata_only(reader: SnapshotReader, object_id: ObjectId) -> Iterator[tuple[Object, BinaryIO]]:
        with open_object(reader, object_id) as (obj, body):
            assert obj.object_type != TYPE_DATA
            yield obj, body

    async def check_diff() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            with patch.object(SnapshotReader, "open_object", metadata_only):
                result = await _run_client(version_environment, "snapshot-diff", str(old), str(new), "--server", "192.0.2.42")
                assert result == (0, b"A  '/docs/added\\nname'\nM  /docs/both   content, metadata\nD  /docs/gone\nM  /docs/mode   metadata\nM  /docs/report   content\nM  /other/notes   metadata\n", b"")
                with patch.object(header, "MAX_METADATA_BATCH_BYTES", 0):
                    assert await _run_client(version_environment, "snapshot-diff", str(old), str(old)) == (0, b"", b"")
            for snapshot_id, diagnostic in (
                (foreign, b"Snapshots must belong to the same backup set"),
                (other_hash, b"Snapshots use different object ID hashes"),
                (malformed, b"Duplicate archived source root"),
                (uuid4(), b"Snapshot is not published in the selected backup set"),
            ):
                assert await _run_client(version_environment, "snapshot-diff", str(old), str(snapshot_id)) == (1, b"", b"ERROR Snapshot-diff failed: " + diagnostic + b"\n")

    asyncio.run(check_diff())


def test_snapshot_info_counts_logical_bytes_and_excludes_objects_shared_across_sets(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    first, second = state.backup_sets["first"], uuid4()
    key_id, key = state.default_key_id, bytes(KEY_SIZE)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(
        state.client_id,
        {first: key_id, second: key_id},
        backup_set_names={first: "first", second: "second"},
        protected_keys={key_id: protect_key(key, state.passphrase, client_id=state.client_id, key_id=key_id)},
    )
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.side_effect = lambda: (clock.now(),) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    monkeypatch.setenv("PYTHONPATH", version_environment["PYTHONPATH"])

    def publish(set_id: UUID, directory: str, files: dict[str, bytes]) -> tuple[UUID, dict[ObjectId, int]]:
        session = WriteSession(key, client_id=state.client_id, key_id=key_id)
        id_hash = state.backup_set_hashes["first"]
        id_key = derive_id_key(key, client_id=state.client_id, key_id=key_id, id_hash=id_hash)
        records: list[tuple[Object, BinaryIO]] = []

        def append(content: ArchiveContent) -> ObjectId:
            obj, encrypted = session.encrypt_content(content, id_key, id_hash=id_hash)
            records.append((obj, BytesIO(encrypted)))
            return obj.object_id

        children = {}
        for name, body in files.items():
            chunk = append(DataContent(COMPRESSION_NONE, len(body), body))
            children[name.encode()] = append(MetaContent({"type": "file", "size": len(body)}, (chunk,)))
        root = append(MetaContent({"type": "directory", "path_b64": b64encode(directory.encode()).decode()}, children=children))
        append(SnapshotRootContent({"backup_config": {}, "hash": id_hash.value}, (root,)))
        result = facade.backup(state.client_id, set_id, iter(records), prune="")
        return result.snapshot_id, {obj.object_id: HEADER_SIZE + obj.length for obj, _ in records}

    shared = b"s" * (48 * 1024)
    snapshot_id, stored = publish(first, "first", {"file": shared, "copy": shared, "private": b"u" * 512})
    other_id, other_stored = publish(second, "second", {"shared": shared})
    assert len(stored.keys() & other_stored.keys()) == 2  # The shared chunk and its metadata.
    exclusive = sum(stored[object_id] for object_id in stored.keys() - other_stored.keys())
    open_object = SnapshotReader.open_object

    @contextmanager
    def metadata_only(reader: SnapshotReader, object_id: ObjectId) -> Iterator[tuple[Object, BinaryIO]]:
        with open_object(reader, object_id) as (obj, body):
            assert obj.object_type != TYPE_DATA
            yield obj, body

    async def verify() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            expected = "\n".join(
                (
                    f"Snapshot UUID: {snapshot_id}",
                    "",
                    f"{'':21}  {'SIZE':>9}  {'BYTES':>5}",
                    f"{'Logical size':21}  {'96.50 KiB':>9}  {98816:>5}",
                    f"{'Exclusive stored size':21}  {format_byte_size(exclusive, include_exact=False):>9}  {exclusive:>5}",
                    "",
                )
            )
            assert await _run_client(version_environment, "snapshot-info", str(snapshot_id), "--server", "192.0.2.42") == (0, expected.encode(), b"")
            assert await _run_client(version_environment, "snapshot-info", str(uuid4())) == (1, b"", b"ERROR Snapshot-info failed: Snapshot is not published in the selected backup set\n")

            connector = [str(tmp_path / "8472backup-connector")]
            with pytest.raises(ValueError, match="Reading snapshot info is not authorized"):
                await ClientConnection.exchange(Action.SNAPSHOT_INFO, header.SNAPSHOT_INFO_REPLY_BYTES, payload=first.bytes + snapshot_id.bytes, command=connector)

            authenticated = [*connector, str(state.client_id)]
            with pytest.raises(ValueError, match="Snapshot or repository data is unavailable"):
                await ClientConnection.exchange(Action.SNAPSHOT_INFO, header.SNAPSHOT_INFO_REPLY_BYTES, payload=first.bytes + uuid4().bytes, command=authenticated)
            with RepositoryLock(repository.path), pytest.raises(ValueError, match="Backup repository is busy; retry later"):
                await ClientConnection.exchange(Action.SNAPSHOT_INFO, header.SNAPSHOT_INFO_REPLY_BYTES, payload=first.bytes + snapshot_id.bytes, command=authenticated)

            repository.snapshot_file(second, other_id).with_suffix(".catalog").write_bytes(b"corrupt")
            assert await _run_client(version_environment, "snapshot-info", str(snapshot_id)) == (1, b"", b"ERROR Snapshot-info failed: Snapshot storage usage could not be calculated\n")

    with patch.object(SnapshotReader, "open_object", metadata_only):
        asyncio.run(verify())


@pytest.mark.parametrize(
    ("stored_length", "root_length", "message"),
    (
        (header.SNAPSHOT_INFO_REPLY_BYTES - 1, OBJECT_ID_SIZE, "Invalid snapshot storage size response"),
        (header.SNAPSHOT_INFO_REPLY_BYTES, OBJECT_ID_SIZE - 1, "Invalid recovery root ID"),
        (header.SNAPSHOT_INFO_REPLY_BYTES, OBJECT_ID_SIZE, "Invalid archived file size"),
    ),
)
def test_snapshot_info_rejects_invalid_size_data(version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stored_length: int, root_length: int, message: str) -> None:
    state_directory = Path(version_environment["TEST_STATE_ROOT"])
    (state_path,) = state_directory.glob("*.toml")
    state = client_state._read_state(state_path)
    snapshot_id = uuid4()
    scope = state.backup_sets["first"].bytes + snapshot_id.bytes
    recovery = MagicMock()
    recovery.__aenter__.return_value = Mock(request=AsyncMock(return_value=bytes(root_length)))
    root = SnapshotRootContent({"backup_config": {}, "hash": ObjectIdHash.BLAKE3.value}, (bytes(OBJECT_ID_SIZE),))

    async def invalid_entries(*_args: object) -> AsyncIterator[tuple[PurePosixPath, MetaContent]]:
        yield PurePosixPath("/file"), MetaContent({"type": "file", "size": 1})

    monkeypatch.setattr(client_state, "client_state_directory", lambda: state_directory)
    monkeypatch.setattr(snapshot_operations, "_snapshot_entries", invalid_entries)
    with (
        patch.object(ClientConnection, "ssh_command_for_state", return_value=["ssh"]),
        patch.object(snapshot_operations, "select_snapshot", return_value=scope),
        patch.object(ClientConnection, "exchange", return_value=bytes(stored_length)),
        patch.object(BackupOperations, "unlock_key", return_value=bytes(KEY_SIZE)),
        patch.object(ClientConnection, "open", return_value=recovery),
        patch.object(snapshot_operations, "read_snapshot_object", return_value=root),
        pytest.raises(ValueError, match=message),
    ):
        asyncio.run(snapshot_operations.snapshot_info(snapshot_id, server=None))
    assert capsys.readouterr().out == ""


def test_recover_selects_snapshots_and_restores_archive_paths(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    first, second = state.backup_sets["first"], uuid4()
    key_id, key = state.default_key_id, bytes(range(KEY_SIZE))
    protected = protect_key(key, state.passphrase, client_id=state.client_id, key_id=key_id)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(
        state.client_id,
        {first: key_id, second: key_id},
        backup_set_names={first: "first", second: "second"},
        protected_keys={key_id: protected},
    )
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.side_effect = lambda: (clock.now(),) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    source = tmp_path / "source"
    source.mkdir()
    report = source / "report.txt"
    report.write_bytes(b"old report")
    report.chmod(0o640)
    (source / "link").symlink_to(report.name)
    config = Path(version_environment["P8472BACKUP_CONFIG_DIR"]) / "first.toml"
    config.write_text('[common]\npaths = ["../source"]\n[compression]\nalgorithm = "none"\npadding = true\n', encoding="utf-8")
    old_objects = tuple(BackupOperations.iter_encrypted_objects(config, key, client_id=state.client_id, key_id=key_id))
    old_metadata = [obj.object_id for obj, _ in old_objects if obj.object_type == TYPE_METADATA]
    old = facade.backup(state.client_id, first, iter(old_objects), prune="")
    clock.now.return_value += timedelta(seconds=1)
    report.write_bytes(b"latest report")
    (source / "latest-only").touch()
    os.utime(report, ns=(1234567890, 1234567890))
    new_objects = tuple(BackupOperations.iter_encrypted_objects(config, key, client_id=state.client_id, key_id=key_id, id_hash=ObjectIdHash.BLAKE3))
    foreign_id = next(obj.object_id for obj, _ in new_objects if obj.object_type == TYPE_METADATA and obj.object_id not in old_metadata)
    facade.backup(state.client_id, first, iter(new_objects), prune="")
    source.rename(tmp_path / "offline-source")
    config.unlink()

    destination = tmp_path / "destination"
    destination.mkdir()
    recovered = destination / report.relative_to("/")
    folder_destination = tmp_path / "folder-destination"
    folder_destination.mkdir()
    folder = folder_destination / source.relative_to("/")
    redirected = tmp_path / "redirected"
    redirected.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (redirected / report.relative_to("/").parts[0]).symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("PYTHONPATH", version_environment["PYTHONPATH"])

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            assert await _run_client(version_environment, "check", "--verify-data") == (0, b"", b"INFO Verified metadata and file data for 2 snapshots across 1 backup set.\n")
            assert await _run_client(version_environment, "list-paths", str(old.snapshot_id), "--set", "first") == (0, f"{source}\n{source / 'link'}\n{report}\n".encode(), b"")
            assert await _run_client(version_environment, "list-paths", str(old.snapshot_id), "--set", "second") == (
                1,
                b"",
                b"ERROR List-paths failed: Snapshot is not published in the selected backup set\n",
            )
            assert await _run_client(version_environment, "recover", str(report), cwd=destination) == (1, b"", b"ERROR Recover failed: Multiple backup sets found; specify --set or --snapshot\n")
            assert await _run_client(version_environment, "recover", str(report), "--snapshot", str(old.snapshot_id), "--set", "second", cwd=destination) == (
                1,
                b"",
                b"ERROR Recover failed: Snapshot is not published in the selected backup set\n",
            )
            assert await _run_client(version_environment, "recover", str(report), "--snapshot", str(old.snapshot_id), cwd=destination) == (0, b"", b"")
            assert recovered.read_bytes() == b"old report"
            status, stdout, stderr = await _run_client(version_environment, "recover", str(report), "--set", "first", cwd=destination)
            assert status == 1 and b"Overwrite entries" in stdout and b"Recovery cancelled" in stderr
            status, stdout, stderr = await _run_client(version_environment, "recover", str(report), "--set", "first", cwd=destination, input_data=b"n\n")
            assert status == 1 and b"Overwrite entries" in stdout and b"Recovery cancelled" in stderr
            assert recovered.read_bytes() == b"old report"
            status, stdout, stderr = await _run_client(version_environment, "recover", str(report), "--set", "first", "--server", "192.0.2.42", cwd=destination, input_data=b"Y\n")
            assert status == 0 and b"Overwrite entries" in stdout and not stderr
            assert recovered.read_bytes() == b"latest report"
            assert recovered.stat().st_mode & 0o777 == 0o640
            assert recovered.stat().st_mtime_ns == 1234567890

            relative_report = Path(source.name, report.name)
            assert await _run_client(version_environment, "recover", str(relative_report), "--set", "first", cwd=folder_destination) == (0, b"", b"")
            assert (folder_destination / relative_report).read_bytes() == b"latest report"
            assert await _run_client(version_environment, "recover", report.name, "--snapshot", str(old.snapshot_id), cwd=folder_destination) == (0, b"", b"")
            assert (folder_destination / report.name).read_bytes() == b"old report"
            status, stdout, stderr = await _run_client(version_environment, "recover", str(relative_report), "--strip-components", "1", "--set", "first", cwd=folder_destination, input_data=b"y\n")
            assert status == 0 and b"Overwrite entries at report.txt?" in stdout and not stderr
            assert (folder_destination / report.name).read_bytes() == b"latest report"
            assert await _run_client(version_environment, "recover", str(report.relative_to("/")), "--set", "first", "--force", cwd=destination) == (0, b"", b"")
            assert recovered.read_bytes() == b"latest report"

            strip = ("--strip-components", str(len(source.relative_to("/").parts) - 1))
            shortened = destination / source.name
            assert await _run_client(version_environment, "recover", str(source), *strip, "--set", "first", cwd=destination) == (0, b"", b"")
            assert (shortened / "link").readlink() == Path("report.txt")
            assert (shortened / report.name).read_bytes() == b"latest report"
            status, stdout, stderr = await _run_client(version_environment, "recover", str(report), *strip, "--snapshot", str(old.snapshot_id), cwd=destination, input_data=b"n\n")
            assert status == 1 and b"Overwrite entries at source/report.txt?" in stdout and b"Recovery cancelled" in stderr
            assert (shortened / report.name).read_bytes() == b"latest report"
            assert await _run_client(version_environment, "recover", str(report), *strip, "--snapshot", str(old.snapshot_id), "--force", cwd=destination) == (0, b"", b"")
            assert (shortened / report.name).read_bytes() == b"old report"
            assert recovered.read_bytes() == b"latest report"
            for count, diagnostic in (("-1", b"must be non-negative"), (str(len(source.relative_to("/").parts)), b"would remove the entire destination path")):
                status, stdout, stderr = await _run_client(version_environment, "recover", str(source), "--strip-components", count, cwd=destination)
                assert status == 1 and not stdout and diagnostic in stderr
            status, stdout, stderr = await _run_client(version_environment, "restore", "--strip-components", "1", cwd=destination)
            assert status == 2 and not stdout and b"unrecognized arguments: --strip-components" in stderr

            assert await _run_client(version_environment, "recover", str(source), "--set", "first", cwd=folder_destination) == (0, b"", b"")
            assert (folder / "link").is_symlink()
            keep = folder / "keep.txt"
            keep.write_bytes(b"unrelated file")
            assert await _run_client(version_environment, "recover", str(source), "--snapshot", str(old.snapshot_id), "--force", cwd=folder_destination) == (0, b"", b"")
            assert (folder / "report.txt").read_bytes() == b"old report"
            assert (folder / "link").readlink() == Path("report.txt")
            assert keep.read_bytes() == b"unrelated file"
            status, _, stderr = await _run_client(version_environment, "recover", str(source / "absent.txt"), "--set", "first", cwd=destination)
            assert status == 1 and b"Path is absent from the snapshot" in stderr
            assert not (recovered.parent / "absent.txt").exists()

            status, _, stderr = await _run_client(version_environment, "recover", "/unavailable-root/report.txt", "--set", "first", cwd=destination)
            assert status == 1 and b"Path is absent from the snapshot" in stderr
            status, _, stderr = await _run_client(version_environment, "recover", "../report.txt", "--force", cwd=destination)
            assert status == 1 and b"Invalid archive file or directory path" in stderr

            status, _, stderr = await _run_client(version_environment, "recover", str(report), "--set", "first", "--force", cwd=redirected)
            assert status == 1 and b"Not a directory" in stderr
            (redirected / source.name).symlink_to(outside, target_is_directory=True)
            status, _, stderr = await _run_client(version_environment, "recover", str(report), *strip, "--set", "first", "--force", cwd=redirected)
            assert status == 1 and b"Not a directory" in stderr
            assert list(outside.iterdir()) == []

            open_object = SnapshotReader.open_object

            @contextmanager
            def tampered(reader: SnapshotReader, object_id: ObjectId) -> Iterator[tuple[Object, BinaryIO]]:
                with open_object(reader, object_id) as (obj, body):
                    if object_id == old_metadata[0]:
                        record = body.read(obj.length)
                        yield obj, BytesIO(record[:-1] + bytes((record[-1] ^ 1,)))
                    else:
                        yield obj, body

            (folder / "report.txt").write_bytes(b"local report")
            with patch.object(SnapshotReader, "open_object", tampered):
                status, _, stderr = await _run_client(version_environment, "recover", str(source), "--snapshot", str(old.snapshot_id), "--force", cwd=folder_destination)
            assert status == 1 and b"Object authentication failed" in stderr
            assert (folder / "report.txt").read_bytes() == b"local report"

            connector = str(tmp_path / "8472backup-connector")
            with pytest.raises(ValueError, match="Recovery is not authorized"):
                await ClientConnection.exchange(Action.RECOVER, 32, payload=b"{}", sub_action=RecoverSubAction.SELECT, command=[connector])
            command = [connector, str(state.client_id)]
            for body, message in ((b"[]", "Invalid recovery selection"), (b'{"name":""}', "Invalid backup set name"), (b'{"snapshot":7}', "Invalid snapshot UUID"), (b'{"name":"second"}', "No published snapshots")):
                with pytest.raises(ValueError, match=message):
                    await ClientConnection.exchange(Action.RECOVER, 32, payload=body, sub_action=RecoverSubAction.SELECT, command=command)
            with pytest.raises(ValueError, match="Invalid recovery start request"):
                await ClientConnection.exchange(Action.RECOVER, 32, payload=first.bytes, sub_action=RecoverSubAction.START, command=command)
            async with ClientConnection.open(command) as connection:
                await connection.request(Action.RECOVER, 32, payload=first.bytes + old.snapshot_id.bytes, sub_action=RecoverSubAction.START)
                with pytest.raises(ValueError, match="Invalid recovery object request"):
                    await connection.request(Action.RECOVER, 32, payload=b"too short", sub_action=RecoverSubAction.OBJECT)
            async with ClientConnection.open(command) as connection:
                await connection.request(Action.RECOVER, 32, payload=first.bytes + old.snapshot_id.bytes, sub_action=RecoverSubAction.START)
                with pytest.raises(ValueError, match="Snapshot or object is unavailable"):
                    await connection.request(Action.RECOVER, 32, payload=bytes(32), sub_action=RecoverSubAction.OBJECT)

            start = first.bytes + old.snapshot_id.bytes
            metadata_ids = b"".join(old_metadata[:2])
            async with ClientConnection.open(command) as connection:
                await connection.request(Action.RESTORE, 32, payload=start, sub_action=RecoverSubAction.START)
                records = [await connection.request(Action.RESTORE, 4096, payload=object_id, sub_action=RecoverSubAction.OBJECT) for object_id in old_metadata[:2]]
                assert await connection.request(Action.RESTORE, 4096, payload=metadata_ids, sub_action=RecoverSubAction.METADATA_BATCH) == b"".join(records)
                with patch.object(header, "MAX_METADATA_BATCH_BYTES", len(records[0])):
                    assert await connection.request(Action.RESTORE, 4096, payload=metadata_ids, sub_action=RecoverSubAction.METADATA_BATCH) == records[0]
                await connection.finish(Action.RESTORE)

            for body, message in (
                (b"", "Invalid recovery metadata batch length"),
                (b"x", "Invalid recovery metadata batch length"),
                (old_metadata[0] * (header.MAX_RECOVERY_BATCH_IDS + 1), "Invalid recovery metadata batch length"),
                (old_metadata[0] + foreign_id, "Snapshot or object is unavailable"),
                (old_metadata[0] + old.root_id, "Recovery metadata batch contains a non-metadata object"),
            ):
                async with ClientConnection.open(command) as connection:
                    await connection.request(Action.RECOVER, 32, payload=start, sub_action=RecoverSubAction.START)
                    with pytest.raises(ValueError, match=message):
                        await connection.request(Action.RECOVER, 4096, payload=body, sub_action=RecoverSubAction.METADATA_BATCH)

    asyncio.run(check())


def test_restore_binds_key_and_restart_to_selection_and_releases_lock_while_paused(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    client_id, set_id, key_id = uuid4(), uuid4(), uuid4()
    protected = protect_key(bytes(KEY_SIZE), "test", client_id=client_id, key_id=key_id)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(client_id, {set_id: key_id}, protected_keys={key_id: protected})
    root = Object(TYPE_SNAPSHOT, b"r" * OBJECT_ID_SIZE, 1)
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now(),) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    snapshot = facade.backup(client_id, set_id, iter(((root, BytesIO(b"r")),)), prune="")
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            async with ClientConnection.open(command) as connection:
                await select_snapshot(connection, Action.RESTORE, name=None, snapshot_id=None)
                with pytest.raises(ValueError, match="does not match the selected backup set"):
                    await connection.request(Action.GET_PROTECTED_KEY, header.MAX_PROTECTED_KEY_BYTES, payload=uuid4().bytes)

            async with ClientConnection.open(command) as connection:
                await select_snapshot(connection, Action.RESTORE, name=None, snapshot_id=None)
                with RepositoryLock(repository.path), pytest.raises(ServerBusyError):
                    await connection.request(Action.GET_PROTECTED_KEY, header.MAX_PROTECTED_KEY_BYTES, payload=set_id.bytes)
                await connection.finish(Action.GET_PROTECTED_KEY)

            async with ClientConnection.open(command) as connection:
                scope = await select_snapshot(connection, Action.RESTORE, name=None, snapshot_id=snapshot.snapshot_id)
                await connection.request(Action.GET_PROTECTED_KEY, header.MAX_PROTECTED_KEY_BYTES, payload=set_id.bytes)
                assert await connection.request(Action.RESTORE, OBJECT_ID_SIZE, sub_action=RecoverSubAction.START, payload=scope) == root.object_id
                with pytest.raises(BlockingIOError), RepositoryLock(repository.path):
                    pytest.fail("The active reader must hold the repository lock")
                await connection.request(Action.RESTORE, 0, sub_action=RecoverSubAction.PAUSE)
                with RepositoryLock(repository.path) as lock:
                    lock.require_held()
                with pytest.raises(ValueError, match="does not match the selected snapshot"):
                    await connection.request(Action.RESTORE, OBJECT_ID_SIZE, sub_action=RecoverSubAction.START, payload=set_id.bytes + uuid4().bytes)

    asyncio.run(check())


def test_restore_by_uuid_ignores_damaged_metadata_of_another_snapshot(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    set_id, key_id, key = state.backup_sets["first"], state.default_key_id, bytes(KEY_SIZE)
    protected = protect_key(key, state.passphrase, client_id=state.client_id, key_id=key_id)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(state.client_id, {set_id: key_id}, backup_set_names={set_id: "first"}, protected_keys={key_id: protected})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.side_effect = lambda: (clock.now(),) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    monkeypatch.setenv("PYTHONPATH", version_environment["PYTHONPATH"])

    source = tmp_path / "report.txt"
    source.write_bytes(b"intact report")
    config = Path(version_environment["P8472BACKUP_CONFIG_DIR"]) / "first.toml"
    config.write_text('[common]\npaths = ["../report.txt"]\n', encoding="utf-8")
    intact = facade.backup(state.client_id, set_id, BackupOperations.iter_encrypted_objects(config, key, client_id=state.client_id, key_id=key_id), prune="")
    source.write_bytes(b"later report")
    damaged = facade.backup(state.client_id, set_id, BackupOperations.iter_encrypted_objects(config, key, client_id=state.client_id, key_id=key_id), prune="")
    repository.snapshot_file(set_id, damaged.snapshot_id).write_text("{", encoding="utf-8")
    destination = tmp_path / "destination"
    destination.mkdir()

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            status, stdout, stderr = await _run_client(version_environment, "list", "--set", "first")
            assert (status, stderr) == (0, b"")
            intact_row, damaged_row = stdout.splitlines()[-2:]
            selected = intact_row.split(maxsplit=1)[0].decode("ascii")
            assert selected == str(intact.snapshot_id)
            assert damaged_row.decode().split() == [str(damaged.snapshot_id), "metadata", "unavailable", "—", "unknown"]
            status, filtered, stderr = await _run_client(version_environment, "list", "--set", "first", "--newest", "1d")
            assert (status, stderr) == (0, b"")
            assert filtered.splitlines()[-2:] == [intact_row, damaged_row]

            assert (await _run_client(version_environment, "restore", "--set", "first", cwd=destination))[0] == 1
            assert await _run_client(version_environment, "restore", "--set", "first", "--snapshot", selected, cwd=destination) == (0, b"", b"")
            assert (destination / source.relative_to("/")).read_bytes() == b"intact report"
            assert await _run_client(version_environment, "list-paths", selected) == (0, f"{source}\n".encode(), b"")
            assert (await _run_client(version_environment, "list-paths", str(damaged.snapshot_id)))[0] == 1

    asyncio.run(check())


@pytest.mark.parametrize("archived_link", (True, False), ids=("link", "separate-root"))
def test_restore_checks_for_a_symbolic_link_above_an_archived_root(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, archived_link: bool) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    set_id, key_id, key = state.backup_sets["first"], state.default_key_id, bytes(KEY_SIZE)
    protected = protect_key(key, state.passphrase, client_id=state.client_id, key_id=key_id)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(state.client_id, {set_id: key_id}, backup_set_names={set_id: "first"}, protected_keys={key_id: protected})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.side_effect = lambda: (clock.now(),) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    monkeypatch.setenv("PYTHONPATH", version_environment["PYTHONPATH"])

    session = WriteSession(key, client_id=state.client_id, key_id=key_id)
    id_key = derive_id_key(key, client_id=state.client_id, key_id=key_id)
    records: list[tuple[Object, BinaryIO]] = []

    def store(content: ArchiveContent) -> ObjectId:
        obj, body = session.encrypt_content(content, id_key)
        records.append((obj, BytesIO(body)))
        return obj.object_id

    report = b"archived report"
    report_path = b"srv/assets/current/report.txt"
    data = store(DataContent(COMPRESSION_NONE, len(report), report))
    file = store(MetaContent({"type": "file", "path_b64": b64encode(report_path).decode(), "mode": "0644", "mtime_ns": 1, "size": len(report)}, chunk_ids=(data,)))
    children = {}
    if archived_link:
        link = MetaContent({"type": "symlink", "path_b64": b64encode(b"srv/assets/current").decode(), "target_b64": b64encode(b"/data/release").decode(), "mode": "0777", "mtime_ns": 1})
        children[b"current"] = store(link)
    assets = store(MetaContent({"type": "directory", "path_b64": b64encode(b"srv/assets").decode(), "mode": "0755", "mtime_ns": 1}, children=children))
    srv = store(MetaContent({"type": "directory", "path_b64": b64encode(b"srv").decode(), "mode": "0755", "mtime_ns": 1}, children={b"assets": assets}))
    store(SnapshotRootContent({"backup_config": {}, "hash": "sha256"}, (file, srv)))
    snapshot = facade.backup(state.client_id, set_id, iter(records), prune="")
    destination = tmp_path / "destination"
    destination.mkdir()

    async def restore() -> tuple[int, bytes, bytes]:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            return await _run_client(version_environment, "restore", "--snapshot", str(snapshot.snapshot_id), cwd=destination)

    status, stdout, stderr = asyncio.run(restore())
    if archived_link:
        assert not any(destination.iterdir())
        assert (status, stdout) == (1, b"")
        assert b"Archive path '/srv/assets/current/report.txt' is below archived symbolic link '/srv/assets/current'" in stderr
    else:
        assert (status, stdout, stderr) == (0, b"", b"")
        assert (destination / report_path.decode()).read_bytes() == report


def test_recover_requires_a_leading_slash_for_an_ambiguous_path() -> None:
    source, nested, direct_file, nested_file = (bytes([index]) * 32 for index in range(1, 5))
    root = SnapshotRootContent({"backup_config": {}}, (source,))
    entries = {
        source: MetaContent({"type": "directory", "path_b64": b64encode(b"backup/backup").decode("ascii")}, children={b"control": direct_file, b"backup": nested}),
        nested: MetaContent({"type": "directory"}, children={b"control": nested_file}),
        direct_file: MetaContent({"type": "file"}),
        nested_file: MetaContent({"type": "file"}),
    }

    async def read(object_id: ObjectId, object_type: int) -> MetaContent:
        assert object_type == TYPE_METADATA
        return entries[object_id]

    async def check() -> None:
        with pytest.raises(ValueError, match="Ambiguous path in the snapshot"):
            await _find_entry(root, PurePosixPath("backup/backup/control"), read)
        assert await _find_entry(root, PurePosixPath("/backup/backup/control"), read) is entries[direct_file]

    asyncio.run(check())


def test_recover_and_restore_use_both_archived_roots(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    set_id, key_id = state.backup_sets["first"], state.default_key_id
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(
        state.client_id,
        {set_id: key_id},
        backup_set_names={set_id: "first"},
        protected_keys={key_id: protect_key(bytes(KEY_SIZE), state.passphrase, client_id=state.client_id, key_id=key_id)},
    )
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    config_directory = Path(version_environment["P8472BACKUP_CONFIG_DIR"])
    config = config_directory / "first.toml"
    rules = config_directory / "first.ignore"
    config.write_text('[common]\npaths = ["../docs", "../notes.txt"]\n[exclusions]\nexclusions_files = ["first.ignore"]\n[compression]\nalgorithm = "none"\n', encoding="utf-8")
    rules.write_text("skip.tmp\n", encoding="utf-8")
    docs, notes = tmp_path / "docs", tmp_path / "notes.txt"
    nested = docs / "nested"
    nested.mkdir(parents=True)
    report, peer, skipped = nested / "report.txt", nested / "report2.txt", nested / "skip.tmp"
    report.write_bytes(b"archived report")
    peer.write_bytes(b"second report")
    large = nested / "large.bin"
    large_data = bytes(range(256)) * (33 * 1024**2 // 256)
    large.write_bytes(large_data)
    escaped = nested / "line\nbreak"
    escaped.touch()
    skipped.write_bytes(b"excluded by the archived rules")
    notes.write_bytes(b"archived notes")

    recovered, restored = tmp_path / "recovered", tmp_path / "restored"
    recovered.mkdir()
    restored.mkdir()
    report_path, notes_path = report.relative_to("/"), notes.relative_to("/")
    docs_path, skipped_path = docs.relative_to("/"), skipped.relative_to("/")

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            committed = _assert_committed_snapshot(await _run_client(version_environment, "backup", "first"), "first")
            (snapshot,) = facade.list(state.client_id).backup_sets[0].snapshots
            assert committed == snapshot.snapshot_id
            config.write_text('[common]\npaths = ["../new.txt"]\n[exclusions]\nexclusions = ["report.txt", "notes.txt"]\n', encoding="utf-8")
            rules.unlink()
            local = tmp_path / "new.txt"
            local.write_bytes(b"added to the local config after the backup")
            docs.rename(tmp_path / "offline-docs")
            notes.rename(tmp_path / "offline-notes")

            open_object = SnapshotReader.open_object

            @contextmanager
            def metadata_only(reader: SnapshotReader, object_id: ObjectId) -> Iterator[tuple[Object, BinaryIO]]:
                with open_object(reader, object_id) as (obj, body):
                    assert obj.object_type != TYPE_DATA
                    yield obj, body

            ssh_log = tmp_path / "ssh.log"
            tracked = version_environment | {"TEST_SSH_LOG": str(ssh_log)}
            with patch.object(SnapshotReader, "open_object", metadata_only):
                status, stdout, stderr = await _run_client(tracked, "list-paths", str(snapshot.snapshot_id), "--server", "192.0.2.42", cwd=recovered)
            assert len(ssh_log.read_bytes().splitlines()) == 1
            ssh_log.unlink()
            assert status == 0 and not stderr
            assert sorted(stdout.decode().splitlines()) == sorted((str(docs), str(nested), str(large), repr(str(escaped)), str(peer), str(report), str(notes)))
            assert not any(recovered.iterdir())
            assert await _run_client(version_environment, "list-paths", str(uuid4())) == (1, b"", b"ERROR List-paths failed: Snapshot is not published in the selected backup set\n")
            status, stdout, stderr = await _run_client(version_environment, "list-paths")
            assert status == 2 and not stdout and b"required: SNAPSHOT-UUID" in stderr
            status, stdout, stderr = await _run_client(version_environment, "list", "--snapshot", str(snapshot.snapshot_id))
            assert status == 2 and not stdout and b"unrecognized arguments: --snapshot" in stderr

            mount_path = report.relative_to(tmp_path)
            assert await _run_client(version_environment, "recover", str(mount_path), cwd=recovered) == (0, b"", b"")
            assert (recovered / mount_path).read_bytes() == b"archived report"
            status, stdout, stderr = await _run_client(version_environment, "recover", str(report.relative_to(docs)), cwd=recovered)
            assert status == 1 and not stdout and b"Path is absent from the snapshot" in stderr

            with (
                patch.object(unix_socket, "TemporaryFile", side_effect=AssertionError("Snapshot reads should stream from packs")),
                patch.object(unix_socket, "_read_object_records", wraps=unix_socket._read_object_records) as recover_batches,
            ):
                assert await _run_client(tracked, "recover", str(docs), cwd=recovered) == (0, b"", b"")
            assert len(ssh_log.read_bytes().splitlines()) == 1
            ssh_log.unlink()
            assert [len(call.args[1]) for call in recover_batches.call_args_list if call.kwargs["data_batch"]] == [64]
            assert (recovered / report_path).read_bytes() == b"archived report"
            assert (recovered / peer.relative_to("/")).read_bytes() == b"second report"
            assert (recovered / large.relative_to("/")).read_bytes() == large_data
            assert not (recovered / skipped_path).exists()
            assert not (recovered / notes_path).exists()
            assert await _run_client(version_environment, "recover", str(notes), cwd=recovered) == (0, b"", b"")
            assert (recovered / notes_path).read_bytes() == b"archived notes"

            client_config = config_directory / "client.toml"
            client_config.write_text("[common]\nmax_rss = 1\n", encoding="utf-8")
            with patch.object(unix_socket, "_read_object_records", wraps=unix_socket._read_object_records) as low_memory_batches:
                assert await _run_client(version_environment, "restore", "--set", "first", cwd=restored) == (0, b"", b"")
            low_memory_batches.assert_not_called()
            client_config.unlink()
            assert (restored / report_path).read_bytes() == b"archived report"
            assert (restored / large.relative_to("/")).read_bytes() == large_data
            assert (restored / notes_path).read_bytes() == b"archived notes"
            assert not (restored / skipped_path).exists()
            assert not (restored / local.relative_to("/")).exists()

            (restored / report_path).write_bytes(b"local report")
            (restored / notes_path).write_bytes(b"local notes")
            extra = restored / docs_path / "keep.txt"
            extra.write_bytes(b"unrelated file")
            status, stdout, stderr = await _run_client(version_environment, "restore", cwd=restored, input_data=b"n\n")
            assert status == 1 and stdout.count(b"[y/N]") == 1 and b"Recovery cancelled" in stderr
            assert (restored / report_path).read_bytes() == b"local report"
            assert (restored / notes_path).read_bytes() == b"local notes"
            with (
                patch.object(header, "MAX_DATA_BATCH_BYTES", 0),
                patch.object(unix_socket, "_read_object_records", wraps=unix_socket._read_object_records) as restore_batches,
            ):
                status, stdout, stderr = await _run_client(tracked, "restore", "--snapshot", str(snapshot.snapshot_id), cwd=restored, input_data=b"Y\n")
            assert len(ssh_log.read_bytes().splitlines()) == 1
            assert status == 0 and stdout.count(b"[y/N]") == 1 and not stderr
            assert [len(call.args[1]) for call in restore_batches.call_args_list if call.kwargs["data_batch"]] == [64]
            assert (restored / report_path).read_bytes() == b"archived report"
            assert (restored / peer.relative_to("/")).read_bytes() == b"second report"
            assert (restored / notes_path).read_bytes() == b"archived notes"
            assert extra.read_bytes() == b"unrelated file"
            (restored / notes_path).write_bytes(b"local notes")
            assert await _run_client(version_environment, "restore", "--force", "--server", "192.0.2.42", cwd=restored) == (0, b"", b"")
            assert (restored / notes_path).read_bytes() == b"archived notes"
            assert extra.read_bytes() == b"unrelated file"

            @contextmanager
            def truncated(reader: SnapshotReader, object_id: ObjectId) -> Iterator[tuple[Object, BinaryIO]]:
                with open_object(reader, object_id) as (obj, body):
                    if obj.object_type == TYPE_DATA and obj.length > unix_socket._SNAPSHOT_IO_BLOCK_SIZE:
                        yield obj, BytesIO(body.read(unix_socket._SNAPSHOT_IO_BLOCK_SIZE))
                    else:
                        yield obj, body

            (restored / large.relative_to("/")).write_bytes(b"local contents")
            with patch.object(SnapshotReader, "open_object", truncated):
                status, _, stderr = await _run_client(version_environment, "recover", str(docs), "--force", cwd=restored)
            assert status == 1 and b"Recover failed" in stderr
            assert (restored / large.relative_to("/")).read_bytes() == b"local contents"

    asyncio.run(check())


@pytest.mark.parametrize(("operation", "window"), (("restore", 4), ("recover", 2)))
def test_recovery_batches_across_directories_with_bounded_read_ahead(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, operation: str, window: int) -> None:
    for name in ("PATH", "PYTHONPATH", "P8472BACKUP_CONFIG_DIR"):
        monkeypatch.setenv(name, version_environment[name])
    monkeypatch.setattr(client_state, "client_state_directory", lambda: Path(version_environment["TEST_STATE_ROOT"]))
    with client_state.locked_client_state(None) as (_, state, _):
        set_id, key_id = state.backup_sets["first"], state.default_key_id
    key = bytes(KEY_SIZE)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    protected = protect_key(key, state.passphrase, client_id=state.client_id, key_id=key_id)
    facade.init_repository(state.client_id, {set_id: key_id}, protected_keys={key_id: protected})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now(),) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    source = tmp_path / "source"
    expected = {f"{i:02}/{j}": bytes((i, j)) for i in range(65) for j in range(8)}
    for relative, data in expected.items():
        file = source / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
    os.utime(source / "00", ns=(100, 200))
    config = tmp_path / "first.toml"
    config.write_text('[common]\npaths = ["source"]\n[compression]\nalgorithm = "none"\npadding = true\n')
    snapshot = facade.backup(state.client_id, set_id, BackupOperations.iter_encrypted_objects(config, key, client_id=state.client_id, key_id=key_id), prune="")
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.chdir(output)
    headroom = Mock(return_value=(window + 1) * 1024**2)
    monkeypatch.setattr(restore_operations, "client_rss_headroom", headroom)
    if operation == "recover":
        # Return only a prefix, with another batch already queued on the same connection.
        monkeypatch.setattr(header, "MAX_DATA_BATCH_BYTES", 6000)

    pending: list[FrameHeader] = []
    sent: list[FrameHeader] = []
    peak = 0
    send_request = ClientConnection.send_request
    read_response = ClientConnection.read_response

    async def track_send(self: ClientConnection, action: Action, *, payload: bytes | tuple[bytes, ...] = b"", sub_action: int = 0) -> FrameHeader:
        nonlocal peak
        frame = await send_request(self, action, payload=payload, sub_action=sub_action)
        if sub_action == RecoverSubAction.DATA_BATCH:
            pending.append(frame)
            peak = max(peak, len(pending))
        else:
            assert not pending
        sent.append(frame)
        return frame

    async def track_response(self: ClientConnection, request: FrameHeader, max_response: int, *, final: bool = False, timeout: float | None = 10) -> bytes:
        result = await read_response(self, request, max_response, final=final, timeout=timeout)
        if request.sub_action == RecoverSubAction.DATA_BATCH:
            assert pending.pop(0) == request
            if operation == "recover":
                headroom.return_value = 0  # Switch to individual reads in the next window.
        return result

    monkeypatch.setattr(ClientConnection, "send_request", track_send)
    monkeypatch.setattr(ClientConnection, "read_response", track_response)

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            if operation == "restore":
                assert await restore_operations.restore(server=None, name=None, snapshot_id=snapshot.snapshot_id)
            else:
                assert await restore_operations.recover(str(source), server=None, name=None, snapshot_id=snapshot.snapshot_id)

    asyncio.run(check())
    assert peak == window and not pending
    batches = [frame for frame in sent if frame.sub_action == RecoverSubAction.DATA_BATCH]
    assert max(frame.payload_length for frame in batches) == header.MAX_RECOVERY_BATCH_IDS * OBJECT_ID_SIZE
    following = sent[sent.index(batches[0]) + 1 :]
    batched_files = sum(frame.payload_length for frame in batches) // OBJECT_ID_SIZE
    if operation == "restore":
        assert batched_files == len(expected)
        assert any(frame.sub_action == RecoverSubAction.METADATA_BATCH for frame in following)
    else:
        assert batched_files < len(expected)
        assert not any(frame.sub_action == RecoverSubAction.METADATA_BATCH for frame in following)
        assert any(frame.sub_action == RecoverSubAction.OBJECT for frame in following)
    restored = output / source.relative_to("/")
    assert (restored / "00").stat().st_mtime_ns == 200
    assert {file.relative_to(restored).as_posix(): file.read_bytes() for file in restored.glob("*/*")} == expected


@pytest.mark.parametrize("operation", ("recover", "restore"))
@pytest.mark.parametrize("failure_point", ("metadata", "publish", "acl"))
def test_restore_commands_report_filesystem_errors(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], operation: str, failure_point: str) -> None:
    for name in ("PATH", "PYTHONPATH", "P8472BACKUP_CONFIG_DIR"):
        monkeypatch.setenv(name, version_environment[name])
    state_directory = Path(version_environment["TEST_STATE_ROOT"])
    monkeypatch.setattr(client_state, "client_state_directory", lambda: state_directory)
    (state_path,) = state_directory.glob("*.toml")
    state = client_state._read_state(state_path)
    set_id, key_id = state.backup_sets["first"], state.default_key_id
    key = bytes(KEY_SIZE)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    protected = protect_key(key, state.passphrase, client_id=state.client_id, key_id=key_id)
    facade.init_repository(state.client_id, {set_id: key_id}, backup_set_names={set_id: "first"}, protected_keys={key_id: protected})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    source = tmp_path / "source"
    source.mkdir()
    blocked = source / "blocked"
    blocked.write_bytes(b"first")
    (source / "other").write_bytes(b"second")
    alias = tmp_path / "alias"
    os.link(blocked, alias)
    os.setxattr(blocked, "user.denied", b"archive")
    config = Path(version_environment["P8472BACKUP_CONFIG_DIR"]) / "first.toml"
    config.write_text('[common]\npaths = ["../source", "../alias"]\n')
    facade.backup(state.client_id, set_id, BackupOperations.iter_encrypted_objects(config, key, client_id=state.client_id, key_id=key_id), prune="")

    setxattr = os.setxattr

    def reject_one_attribute(path: Any, name: str | bytes, value: bytes, *, follow_symlinks: bool = True) -> None:
        if name == b"user.denied":
            raise PermissionError(errno.EPERM, "injected attribute failure")
        setxattr(path, name, value, follow_symlinks=follow_symlinks)

    rename = os.rename

    def reject_staged_rename(src: str | Path, dst: str | Path, *, src_dir_fd: int | None = None, dst_dir_fd: int | None = None) -> None:
        if dst == source.name and ".8472backup-recover-" in str(src):
            raise OSError(errno.ENOSPC, "No space left on device", src, None, dst)
        rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    removexattr = os.removexattr

    def reject_staged_acl(path: str | Path, name: str, *, follow_symlinks: bool = True) -> None:
        if name == "system.posix_acl_default" and ".8472backup-recover-" in str(path):
            raise PermissionError(errno.EPERM, "injected ACL failure")
        removexattr(path, name, follow_symlinks=follow_symlinks)

    if failure_point == "acl":
        monkeypatch.setattr(os, "removexattr", reject_staged_acl)
    elif failure_point == "metadata":
        monkeypatch.setattr(os, "setxattr", reject_one_attribute)
    else:
        monkeypatch.setattr(os, "rename", reject_staged_rename)
    monkeypatch.setattr(Log, "_logger", logging.Logger("test.restore.metadata"))
    output = tmp_path / "output"
    output.mkdir()
    existing = output / "keep.txt"
    existing.write_bytes(b"existing file")
    monkeypatch.chdir(output)
    arguments = ["recover", str(source)] if operation == "recover" else ["restore"]

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            with pytest.raises(SystemExit) as failure:
                await asyncio.to_thread(client_main.main, arguments)
            assert failure.value.code == 1

    asyncio.run(check())
    stdout, stderr = capfd.readouterr()
    assert not stdout
    diagnostics = [line for line in stderr.splitlines() if not line.startswith("INFO ")]
    assert existing.read_bytes() == b"existing file"
    installed = output / source.relative_to("/")
    if failure_point == "publish":
        assert not installed.exists()
        assert not list(installed.parent.glob(".8472backup-recover-*"))
        assert diagnostics == [f"ERROR {operation.capitalize()} failed: [Errno {errno.ENOSPC}] No space left on device: {str(source.relative_to('/'))!r}"]
        return

    if failure_point == "acl":
        affected = (source, alias) if operation == "restore" else (source,)
        assert sorted(diagnostics) == sorted(f"WARNING Could not restore inherited ACL for {str(path.relative_to('/'))!r}: injected ACL failure" for path in affected)
    else:
        assert diagnostics == [f"WARNING Could not restore 'user.denied' for {str(blocked.relative_to('/'))!r}: injected attribute failure"]
    assert (installed / "blocked").read_bytes() == b"first"
    assert (installed / "other").read_bytes() == b"second"
    if operation == "restore":
        assert (output / alias.relative_to("/")).stat().st_ino == (installed / "blocked").stat().st_ino


@pytest.mark.parametrize("reply", (bytes(31), bytes(32)), ids=("truncated", "wrong-snapshot"))
def test_recovery_rejects_an_invalid_snapshot_selection(reply: bytes) -> None:
    snapshot_id = UUID(int=1)
    with patch.object(ClientConnection, "exchange", return_value=reply) as exchange, pytest.raises(ValueError, match="Invalid recovery selection response"):
        asyncio.run(select_snapshot(["ssh"], Action.RECOVER, name="docs", snapshot_id=snapshot_id))
    (request,) = exchange.await_args_list
    assert json.loads(request.kwargs["payload"]) == {"name": "docs", "snapshot": str(snapshot_id)}


def test_recovery_rejects_an_oversized_selection_before_connecting() -> None:
    with patch.object(ClientConnection, "exchange") as exchange, pytest.raises(ValueError, match="Recovery selection exceeds the maximum size"):
        asyncio.run(select_snapshot(["ssh"], Action.RECOVER, name="a" * header.MAX_SET_REQUEST_BYTES, snapshot_id=None))
    exchange.assert_not_called()


def test_mount_reuses_only_verified_index_and_catalogue(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.side_effect = lambda: (clock.now(),) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    client_id, set_id, key_id = uuid4(), uuid4(), uuid4()
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repo = facade.init_repository(client_id, {set_id: key_id})
    body = bytes(ENCRYPTED_BODY_OVERHEAD)
    first_object, other_object = (Object(TYPE_DATA, marker * 32, len(body)) for marker in (b"a", b"b"))
    first_root, other_root = (Object(TYPE_SNAPSHOT, marker * 32, len(body)) for marker in (b"r", b"s"))
    first = facade.backup(client_id, set_id, iter((obj, BytesIO(body)) for obj in (first_object, first_root)), prune="")
    other = facade.backup(client_id, set_id, iter((obj, BytesIO(body)) for obj in (other_object, other_root)), prune="")
    checkpoint = repo.index_directory / str(key_id)
    catalogue = repo.snapshot_file(set_id, first.snapshot_id).with_suffix(".catalog")
    command = [str(tmp_path / "8472backup-connector"), str(client_id)]

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade), ClientConnection.open(command) as connector:

            async def read(snapshot_id: UUID, obj: Object) -> bytes:
                return await connector.request(Action.MOUNT, 4096, payload=set_id.bytes + snapshot_id.bytes + obj.object_id, sub_action=header.MountSubAction.OBJECT)

            assert await read(first.snapshot_id, first_object) == first_object.to_header() + body
            assert await read(first.snapshot_id, first_root) == first_root.to_header() + body
            assert index_loads.call_count == 1
            with pytest.raises(BlockingIOError), RepositoryLock(repo.path):
                pytest.fail("The active mount must retain the repository lock")
            assert catalogue_checks.call_count == 1
            assert index_rebuilds.call_count == 1

            scope = set_id.bytes + first.snapshot_id.bytes
            owner = facade.active_mounts[client_id]
            async with ClientConnection.open(command) as competing:
                with pytest.raises(ValueError, match=header.MOUNT_REPOSITORY_BUSY):
                    await competing.request(Action.MOUNT, 4096, payload=scope, sub_action=header.MountSubAction.ROOT)
            assert facade.active_mounts[client_id] is owner and not owner.is_set()
            record = first_object.to_header() + body
            limit = header.MAX_MOUNT_BATCH_IDS
            assert await connector.request(Action.MOUNT, len(record) * limit, payload=scope + first_object.object_id * limit, sub_action=header.MountSubAction.DATA_BATCH) == record * limit
            batch = scope + first_object.object_id * 2
            assert await connector.request(Action.MOUNT, 4096, payload=batch, sub_action=header.MountSubAction.DATA_BATCH) == record * 2
            with patch.object(header, "MAX_DATA_BATCH_BYTES", len(record)):
                assert await connector.request(Action.MOUNT, 4096, payload=batch, sub_action=header.MountSubAction.DATA_BATCH) == record
            with patch.object(header, "MAX_MOUNT_CHUNK_BYTES", len(record)):
                assert await connector.request(Action.MOUNT, 4096, payload=batch, sub_action=header.MountSubAction.CHUNK_BATCH) == record
            for other_id in (first_root.object_id, other_object.object_id):
                for action in (header.MountSubAction.DATA_BATCH, header.MountSubAction.CHUNK_BATCH):
                    with pytest.raises(ValueError, match=header.MOUNT_READ_FAILED):
                        await connector.request(Action.MOUNT, 4096, payload=scope + first_object.object_id + other_id, sub_action=action)
            with patch.object(Pack, "load_header", side_effect=OSError("Pack unavailable")), pytest.raises(ValueError, match=header.MOUNT_READ_FAILED):
                await connector.request(Action.MOUNT, 4096, payload=scope + bytes(header.MOUNT_CURSOR_BYTES), sub_action=header.MountSubAction.METADATA_SCAN)

            for path in (catalogue, checkpoint):
                original = path.read_bytes()
                middle = len(original) // 2
                with RepositoryLock(repo.path):
                    path.write_bytes(original[:middle] + bytes((original[middle] ^ 1,)) + original[middle + 1 :])
                with pytest.raises(ValueError, match=header.MOUNT_READ_FAILED):
                    await read(first.snapshot_id, first_object)
                with RepositoryLock(repo.path):
                    path.write_bytes(original)
            assert catalogue_checks.call_count == 1
            assert index_rebuilds.call_count == 1

            with RepositoryLock(repo.path) as lock, LocationIndex.load_from(checkpoint, lock) as index, LocationIndex() as reordered:
                # Move both snapshots' members to the other pair of bitmap slots.
                for obj in (other_object, other_root, first_object, first_root):
                    location = index.get(obj.object_id)
                    assert location is not None
                    reordered.put(obj.object_id, location)
                assert reordered.record_number(first_object.object_id) != index.record_number(first_object.object_id)
                reordered.save_to(checkpoint, lock)

            index_rebuilds.reset_mock()
            assert await read(first.snapshot_id, first_object) == first_object.to_header() + body
            with pytest.raises(ValueError, match=header.MOUNT_READ_FAILED):
                await read(first.snapshot_id, other_object)
            assert catalogue_checks.call_count == 2
            assert await read(other.snapshot_id, other_object) == other_object.to_header() + body
            assert await read(first.snapshot_id, first_object) == first_object.to_header() + body
            assert catalogue_checks.call_count == 4
            assert index_rebuilds.call_count == 1

            load_index = LocationIndex.load_from

            def load_under_pressure(path: Path, lock: RepositoryLock, *, readonly: bool, bucket_cache: IndexBucketCache | None = None) -> LocationIndex:
                if bucket_cache is not None:
                    raise MemoryBusyError("Server memory is currently reserved")
                return load_index(path, lock, readonly=readonly)

            with patch.object(LocationIndex, "load_from", side_effect=load_under_pressure) as attempts:
                assert await read(other.snapshot_id, other_object) == other_object.to_header() + body
                assert attempts.call_count == 2
            assert index_rebuilds.call_count == 2
            assert await read(first.snapshot_id, first_object) == record
            with patch.object(unix_socket, "_read_object_records", side_effect=[MemoryBusyError(), record]) as batches:
                assert await connector.request(Action.MOUNT, 4096, payload=scope + first_object.object_id, sub_action=header.MountSubAction.DATA_BATCH) == record
                assert batches.call_count == 2
            with pytest.raises(ValueError, match="is missing"):
                await connector.request(Action.GET_PROTECTED_KEY, 256, payload=set_id.bytes)
            assert not facade.active_mounts
            await connector.finish(Action.MOUNT)

    with (
        patch.object(SnapshotService, "_check_catalogue", autospec=True, side_effect=SnapshotService._check_catalogue) as catalogue_checks,
        patch.object(LocationIndex, "load_from", wraps=LocationIndex.load_from) as index_loads,
        patch.object(LocationIndex, "_rebuild_buckets", autospec=True, side_effect=LocationIndex._rebuild_buckets) as index_rebuilds,
    ):
        asyncio.run(check())


@pytest.mark.parametrize(("batch_error", "absolute_path"), ((None, False), (BlockingIOError, False), (ValueError, True)), ids=("relative", "busy-batch", "absolute"))
def test_mount_browses_published_snapshots_and_releases_the_repo_lock_on_idle(
    tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, batch_error: type[Exception] | None, absolute_path: bool
) -> None:
    for name in ("PATH", "PYTHONPATH", "P8472BACKUP_CONFIG_DIR"):
        monkeypatch.setenv(name, version_environment[name])
    state_directory = Path(version_environment["TEST_STATE_ROOT"])
    monkeypatch.setattr(client_state, "client_state_directory", lambda: state_directory)
    (state_path,) = state_directory.glob("*.toml")
    state = client_state._read_state(state_path)
    set_id, second, key_id = state.backup_sets["first"], uuid4(), state.default_key_id
    key = bytes(KEY_SIZE)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net", mount_idle_timeout=1)
    repository = facade.init_repository(
        state.client_id, {set_id: key_id, second: key_id}, backup_set_names={set_id: "first", second: "empty"}, protected_keys={key_id: protect_key(key, state.passphrase, client_id=state.client_id, key_id=key_id)}
    )
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.side_effect = lambda: (clock.now(),) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    docs, note = tmp_path / "docs", tmp_path / "note"
    docs.mkdir()
    report = docs / "report"
    contents = b"a" * (8 * 1024**2) + b"b" * (1024**2)
    report.write_bytes(contents)
    os.link(report, docs / "hardlink")
    os.setxattr(report, "user.mime_type", b"application/octet-stream")
    os.utime(report, ns=(1_740_000_000_123_456_789, 1_700_000_000_987_654_321))
    archived_stat = report.stat()
    (docs / "symlink").symlink_to(report.name)
    (docs / "absolute").symlink_to(report)
    (docs / "pivot").symlink_to(tmp_path)
    (docs / "traverse").symlink_to(f"pivot/../{tmp_path.name}/note")
    (docs / "escape").symlink_to("../../../../../../../../etc/passwd")
    (docs / "dangling").symlink_to("missing/../note")
    (docs / "file-traversal").symlink_to("report/../note")
    (docs / "loop").symlink_to("loop/..")
    small = docs / "small"
    small.mkdir()
    small_files = {name: b"contents of " + name for name in (b"a", b"b", b"c", b"d")}
    for filename, data in small_files.items():
        (small / os.fsdecode(filename)).write_bytes(data)
    note.write_text("second root", encoding="utf-8")
    config = Path(version_environment["P8472BACKUP_CONFIG_DIR"]) / "first.toml"
    config.write_text('[common]\npaths = ["../docs", "../note"]\n', encoding="utf-8")
    old = facade.backup(state.client_id, set_id, BackupOperations.iter_encrypted_objects(config, key, client_id=state.client_id, key_id=key_id), prune="1d")
    clock.now.return_value += timedelta(seconds=1)
    report.write_bytes(b"new")
    latest = facade.backup(state.client_id, set_id, BackupOperations.iter_encrypted_objects(config, key, client_id=state.client_id, key_id=key_id, id_hash=ObjectIdHash.BLAKE3), prune="1d")
    config.unlink()

    def readdir_reply(token: list[bytes], name: bytes, attributes: object, offset: int) -> bool:
        token.append(name)
        return True

    class FuseError(Exception):
        def __init__(self, code: int) -> None:
            super().__init__(os.strerror(code))
            self.errno = code

    fuse_asyncio = SimpleNamespace(enable=Mock())
    fuse = SimpleNamespace(Operations=object, ROOT_INODE=1, EntryAttributes=SimpleNamespace, FileInfo=SimpleNamespace, FUSEError=FuseError, asyncio=fuse_asyncio, init=Mock(), close=Mock(), readdir_reply=readdir_reply)
    monkeypatch.setitem(sys.modules, "pyfuse3", fuse)
    monkeypatch.setitem(sys.modules, "pyfuse3.asyncio", fuse_asyncio)
    mount = import_module("p8472backup.client.mount_operations")
    monkeypatch.setattr(mount, "client_rss_headroom", lambda _: 0)
    mountpoint = tmp_path / "mnt"
    mountpoint.mkdir()
    old_name, latest_name = b"2026-01-01-000000", b"2026-01-01-000001"
    old_mtime_ns = 1_767_225_600_000_000_000

    def visible(path: Path) -> tuple[bytes, ...]:
        return tuple(map(os.fsencode, path.relative_to("/" if absolute_path else tmp_path).parts))

    async def browse(operations: Any, path: tuple[bytes, ...], start: int = 1) -> int:
        for component in path:
            found = await operations.lookup(start, component, None)
            start = found.st_ino
        return start

    async def mounted(*, max_tasks: int) -> None:
        assert max_tasks == 1
        operations, path, options = fuse.init.call_args.args
        assert path == str(mountpoint) and "ro" in options
        snapshots: list[bytes] = []
        handle = await operations.opendir(1, None)
        with patch.object(fuse, "readdir_reply", side_effect=lambda token, *args: not token and readdir_reply(token, *args)):
            await operations.readdir(handle, 0, snapshots)
        assert len(snapshots) == 1
        await operations.readdir(handle, len(snapshots), snapshots)
        await operations.releasedir(handle)
        assert set(snapshots) == {old_name, latest_name}
        assert (await operations.getattr(1, None)).st_mtime_ns == old_mtime_ns + 10**9
        old_inode, latest_inode = await browse(operations, (old_name,)), await browse(operations, (latest_name,))
        assert (await operations.getattr(old_inode, None)).st_mtime_ns == old_mtime_ns
        if absolute_path:
            prefix = await browse(operations, visible(docs)[:1], old_inode)
            assert (await operations.getattr(prefix, None)).st_mtime_ns == old_mtime_ns
        new_file = await browse(operations, visible(report), latest_inode)
        assert (await operations.lookup(latest_inode, b".", None)).st_ino == latest_inode
        assert (await operations.lookup(latest_inode, b"..", None)).st_ino == 1
        for use_directory in (
            operations.lookup(new_file, b"child", None),
            operations.opendir(new_file, None),
        ):
            with pytest.raises(FuseError) as not_directory:
                await use_directory
            assert not_directory.value.errno == errno.ENOTDIR
        with pytest.raises(FuseError) as not_file:
            await operations.open(latest_inode, os.O_RDONLY, None)
        assert not_file.value.errno == errno.EISDIR
        with pytest.raises(FuseError) as not_link:
            await operations.readlink(new_file, None)
        assert not_link.value.errno == errno.EINVAL
        assert await operations.read(new_file, 0, 3) == b"new"
        note_inode = await browse(operations, visible(note), old_inode)
        assert await operations.read(note_inode, 0, 30) == b"second root"
        folder = await browse(operations, visible(docs), old_inode)
        files: list[bytes] = []
        await operations.readdir(folder, 0, files)
        assert set(files) == {b"report", b"hardlink", b"symlink", b"absolute", b"pivot", b"traverse", b"escape", b"dangling", b"file-traversal", b"loop", b"small"}
        small_inode = await browse(operations, (b"small",), folder)
        read_records = unix_socket._read_object_records
        batch_rejected = False

        def read_with_batch_error(snapshot: SnapshotReader, ids: bytes, *, data_batch: bool) -> bytes:
            nonlocal batch_rejected
            if data_batch and batch_error is not None and not batch_rejected:
                batch_rejected = True
                raise batch_error("Injected data batch failure")
            return read_records(snapshot, ids, data_batch=data_batch)

        with (
            patch.object(operations, "_cache_limit", 1024**2),
            patch.object(operations, "_request", wraps=operations._request) as reads,
            patch.object(unix_socket, "_read_object_records", side_effect=read_with_batch_error),
        ):
            listed: list[bytes] = []
            await operations.readdir(small_inode, 0, listed)
            assert set(listed) == small_files.keys()
            assert [call.args[0] for call in reads.call_args_list] == [header.MountSubAction.METADATA_BATCH]
            reads.reset_mock()
            for name in listed:
                inode = await browse(operations, (name,), small_inode)
                assert await operations.read(inode, 0, 100) == small_files[name]
            expected_reads = [header.MountSubAction.OBJECT, header.MountSubAction.DATA_BATCH]
            if batch_error is not None:
                expected_reads += [header.MountSubAction.OBJECT, header.MountSubAction.DATA_BATCH]
                failed_batch, retry = reads.call_args_list[1:3]
                assert retry.args[3:] == failed_batch.args[3:4]
            assert [call.args[0] for call in reads.call_args_list] == expected_reads
        link = await browse(operations, (b"symlink",), folder)
        assert await operations.readlink(link, None) == b"report"
        from_root = b"../" * len(visible(docs))
        for name, target in ((b"absolute", report), (b"traverse", note)):
            link = await browse(operations, (name,), folder)
            assert await operations.readlink(link, None) == from_root + b"/".join(visible(target))
        for name, unresolved in ((b"dangling", b"missing"), (b"file-traversal", b"report/.")):
            link = await browse(operations, (name,), folder)
            assert await operations.readlink(link, None) == from_root + b"/".join((*visible(docs), unresolved))
        loop = await browse(operations, (b"loop",), folder)
        with pytest.raises(FuseError) as cycle:
            await operations.readlink(loop, None)
        assert cycle.value.errno == errno.ELOOP
        escape = await browse(operations, (b"escape",), folder)
        if absolute_path:
            assert await operations.readlink(escape, None) == from_root + b"etc"
        else:
            with pytest.raises(FuseError) as outside:
                await operations.readlink(escape, None)
            assert outside.value.errno == errno.ENOENT
        old_file = await browse(operations, (b"report",), folder)
        assert await browse(operations, (b"hardlink",), folder) == old_file
        attributes = await operations.getattr(old_file, None)
        assert (attributes.st_nlink, attributes.st_atime_ns, attributes.st_mtime_ns, attributes.st_ctime_ns) == (
            2,
            archived_stat.st_atime_ns,
            archived_stat.st_mtime_ns,
            archived_stat.st_ctime_ns,
        )
        with patch.object(operations, "_request", wraps=operations._request) as reads:
            assert b"user.mime_type" in await operations.listxattr(old_file, None)
            assert await operations.getxattr(old_file, b"user.mime_type", None) == b"application/octet-stream"
            with pytest.raises(FuseError) as absent:
                await operations.getxattr(old_file, b"user.missing", None)
            assert absent.value.errno == errno.ENODATA
            reads.assert_not_called()
        info = await operations.open(old_file, os.O_RDONLY, None)
        offset = 8 * 1024**2 - 3
        assert await operations.read(info.fh, offset, 6) == b"aaabbb"
        assert await operations.read(info.fh, 0, 3) == b"aaa"
        assert await operations.read(info.fh, len(contents), 3) == b""
        with pytest.raises(FuseError) as write_error:
            await operations.open(old_file, os.O_WRONLY, None)
        assert write_error.value.errno == errno.EROFS
        await asyncio.wait_for(facade.active_mounts[state.client_id].wait(), 3)
        with RepositoryLock(repository.path), pytest.raises(FuseError) as busy:
            await operations.read(info.fh, 0, 3)
        assert busy.value.errno == errno.EAGAIN
        clock.now.return_value += timedelta(days=8)
        assert facade.prune(state.client_id, set_id) == (old.snapshot_id,)
        with pytest.raises(FuseError) as stale:
            await operations.read(info.fh, 0, 3)
        assert stale.value.errno == errno.ESTALE
        await operations.release(info.fh)
        # Both names were returned by readdir, then looked up individually.
        await operations.forget([(old_file, 4)])
        with pytest.raises(FuseError) as forgotten:
            await operations.getattr(old_file, None)
        assert forgotten.value.errno == errno.ESTALE
        assert {b"report", b"hardlink"}.isdisjoint(operations._inode(folder).children)
        assert await operations.read(new_file, 0, 3) == b"new"

        operations._chunks.clear()
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="p8472backup"), patch.object(ClientConnection, "request", side_effect=BrokenPipeError("SSH connection lost")) as request:
            for _ in range(2):
                with pytest.raises(FuseError) as disconnected:
                    await operations.read(new_file, 0, 3)
                assert disconnected.value.errno == errno.EIO
        request.assert_awaited_once()
        assert caplog.messages == [
            "Mount read failed: Mount connection interrupted. Mount the snapshots again.",
            "Mount read failed: Mount connection is closed. Mount the snapshots again.",
        ]

    fuse.main = mounted

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            connector = str(tmp_path / "8472backup-connector")
            command = [connector, str(state.client_id)]
            with pytest.raises(ValueError, match="Mounting is not authorized"):
                await ClientConnection.exchange(Action.MOUNT, 0, command=[connector])
            with pytest.raises(ValueError, match="Invalid mount request header"):
                await ClientConnection.exchange(Action.MOUNT, header.MAX_LIST_BYTES, payload=b"\x01", sub_action=header.MountSubAction.LIST, command=command)
            with pytest.raises(ValueError, match="Invalid mount request header"):
                await ClientConnection.exchange(Action.MOUNT, 0, sub_action=255, command=command)
            listing = await ClientConnection.exchange(Action.MOUNT, header.MAX_LIST_BYTES, sub_action=header.MountSubAction.LIST, command=command)
            scope = set_id.bytes + old.snapshot_id.bytes
            with pytest.raises(ValueError, match="Invalid mount request header"):
                await ClientConnection.exchange(Action.MOUNT, 0, payload=scope, sub_action=header.MountSubAction.OBJECT, command=command)
            with pytest.raises(ValueError, match="Invalid mount request header"):
                await ClientConnection.exchange(Action.MOUNT, 0, payload=scope + old.root_id * (header.MAX_MOUNT_BATCH_IDS + 1), sub_action=header.MountSubAction.DATA_BATCH, command=command)
            with pytest.raises(ValueError, match=header.MOUNT_READ_FAILED):
                await ClientConnection.exchange(Action.MOUNT, 0, payload=scope + latest.root_id, sub_action=header.MountSubAction.OBJECT, command=command)
            assert set(mount._mount_tree(listing, name=None, snapshot_id=None).children) == {b"first", b"empty"}
            assert set(mount._mount_tree(listing, name="first", snapshot_id=None).children) == {old_name, latest_name}
            assert mount._mount_tree(listing, name=None, snapshot_id=old.snapshot_id).snapshot == (set_id, old.snapshot_id)
            assert mount._mount_tree(listing, name="first", snapshot_id=old.snapshot_id).snapshot == (set_id, old.snapshot_id)
            with pytest.raises(ValueError, match="Unknown backup set: missing"):
                mount._mount_tree(listing, name="missing", snapshot_id=None)
            with pytest.raises(ValueError, match="Snapshot is not published in the selected backup sets"):
                mount._mount_tree(listing, name="empty", snapshot_id=old.snapshot_id)
            with patch.object(ClientConnection, "open", wraps=ClientConnection.open) as connections:
                await mount.mount_snapshots(mountpoint, server=None, name="first", snapshot_id=None, absolute_path=absolute_path)
            connections.assert_called_once()
            fuse.close.assert_called_once_with(unmount=True)

    try:
        asyncio.run(check())
    finally:
        sys.modules.pop(mount.__name__, None)


def test_mount_offsets_compare_complete_ids_and_bound_collision_probes() -> None:
    ids = [b"\xff" * 4 + i.to_bytes(28) for i in range(49)]
    slots = array("Q", [0]) * 128
    body = bytes(ENCRYPTED_BODY_OVERHEAD)
    records = [Object(TYPE_METADATA, oid, len(body)).to_header() + body for oid in ids]
    with TemporaryFile(buffering=0) as cache:
        cache.write(b"prefix")
        for i, record in enumerate(records):
            assert _offsets.index_frame(slots, record, cache.tell()) == (i < 48)
            cache.write(record)
        assert not _offsets.index_frame(slots, records[0], 1 << 40)
        assert _offsets.lookup(slots, cache.fileno(), ids[47]) == records[47]
        assert _offsets.lookup(slots, cache.fileno(), ids[48]) is None
        cache.truncate(0)
        with pytest.raises(OSError, match="Truncated"):
            _offsets.lookup(slots, cache.fileno(), ids[0])
    for frame in (body, records[0][:-1], Object(TYPE_DATA, ids[0], len(body)).to_header() + body):
        with pytest.raises(ValueError, match="metadata record"):
            _offsets.index_frame(slots, frame, 0)


@pytest.mark.parametrize("compact", [True, False], ids=["compact", "sqlite"])
def test_mount_scans_metadata_and_reconstructs_forgotten_files(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, compact: bool) -> None:
    for name in ("PATH", "PYTHONPATH", "P8472BACKUP_CONFIG_DIR"):
        monkeypatch.setenv(name, version_environment[name])
    monkeypatch.setattr(client_state, "client_state_directory", lambda: Path(version_environment["TEST_STATE_ROOT"]))
    with client_state.locked_client_state(None) as (_, state, _):
        set_id, key_id = state.backup_sets["first"], state.default_key_id
    key = bytes(KEY_SIZE)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    protected = protect_key(key, state.passphrase, client_id=state.client_id, key_id=key_id)
    repository = facade.init_repository(state.client_id, {set_id: key_id}, backup_set_names={set_id: "first"}, protected_keys={key_id: protected})
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now(),) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    source = tmp_path / "source"
    for i in range(8):
        directory = source / f"d{i}"
        directory.mkdir(parents=True)
        for j in range(32):
            (directory / f"f{j:02}").write_bytes(bytes((i, j)))
    os.setxattr(source / "d7/f01", "user.archive", b"secret attribute")
    os.link(source / "d7/f30", source / "d7/alias")
    (source / "d7/link").symlink_to("f01")
    (source / "d7/nested").mkdir()
    block_size = 8 * 1024**2
    with (source / "d7/nested/file").open("wb") as stream:
        stream.write(b"a" * block_size)
        stream.write(b"b" * block_size)
        stream.write(b"tail")
    config = tmp_path / "first.toml"
    config.write_text('[common]\npaths = ["source"]\n[compression]\nalgorithm = "zstd"\n')
    snapshot = facade.backup(state.client_id, set_id, BackupOperations.iter_encrypted_objects(config, key, client_id=state.client_id, key_id=key_id), prune="")

    def reply(token: dict[bytes, int], name: bytes, attributes: Any, offset: int) -> bool:
        if len(token) == 7:
            return False
        token[name] = attributes.st_ino
        return True

    fuse = SimpleNamespace(Operations=object, ROOT_INODE=1, EntryAttributes=SimpleNamespace, FileInfo=SimpleNamespace, FUSEError=RuntimeError, readdir_reply=reply, asyncio=SimpleNamespace())
    monkeypatch.setitem(sys.modules, "pyfuse3", fuse)
    monkeypatch.setitem(sys.modules, "pyfuse3.asyncio", fuse.asyncio)
    mount = import_module("p8472backup.client.mount_operations")
    headroom = Mock(return_value=64 * 1024**2)
    monkeypatch.setattr(mount, "client_rss_headroom", headroom)
    if not compact:
        monkeypatch.setattr(mount, "_OFFSET_BYTES", 64 * 1024**2)
        monkeypatch.setattr("p8472backup.storage.file.index._RESIDENT_CHECKPOINT_BYTES", 0)
        monkeypatch.setattr("p8472backup.storage.file.index._MOUNT_CHECKPOINT_BYTES", 0)
    monkeypatch.setattr(mount, "_LISTED_FILES", 32)
    monkeypatch.setattr(header, "MAX_MOUNT_FRAME_BYTES", 4096)
    monkeypatch.setattr(header, "MAX_MOUNT_SCAN_RECORDS", 160)
    frames: list[int] = []
    read_response = ClientConnection.read_response

    async def receive(self: ClientConnection, request: FrameHeader, max_response: int, *, final: bool = False, timeout: float | None = 10) -> bytes:
        result = await read_response(self, request, max_response, final=final, timeout=timeout)
        if request.action == Action.MOUNT and request.sub_action == header.MountSubAction.METADATA_SCAN:
            with pytest.raises(BlockingIOError), RepositoryLock(repository.path):
                pytest.fail("A scan must retain the mount's lock")
            frames.append(len(result))
        return result

    monkeypatch.setattr(ClientConnection, "read_response", receive)

    async def list_directory(operations: Any, inode: int) -> dict[bytes, int]:
        handle = await operations.opendir(inode, None)
        names: dict[bytes, int] = {}
        while True:
            part: dict[bytes, int] = {}
            await operations.readdir(handle, len(names), part)
            if not part:
                break
            names.update(part)
        await operations.releasedir(handle)
        return names

    async def check() -> None:
        command = ClientConnection.ssh_command_for_state(state, client_config_path=None)
        async with open_unix_socket(tmp_path / "server.sock", facade=facade), ClientConnection.open(command) as connection:
            # One directory can require several FUSE replies. Crossing the scan
            # threshold within it must not start reading unrelated directories.
            listing = mount._MountOperations(mount._Entry(snapshot=(set_id, snapshot.snapshot_id)), connection, state, 16 * 1024**2)
            try:
                root = (await listing.lookup(1, b"source", None)).st_ino
                first = (await listing.lookup(root, b"d0", None)).st_ino
                with patch.object(mount, "_SCAN_THRESHOLD", 7), patch.object(mount, "MAX_MOUNT_BATCH_IDS", 20), patch.object(header, "MAX_MOUNT_SCAN_RECORDS", 8):
                    with patch.object(listing, "_request", wraps=listing._request) as reads:
                        assert len(await list_directory(listing, first)) == 32
                    assert not frames
                    assert [(call.args[0], len(call.args) - 3) for call in reads.call_args_list] == [(header.MountSubAction.METADATA_BATCH, 20), (header.MountSubAction.METADATA_BATCH, 12)]

                    # Several batches advance the scan only once per directory, even during a copy.
                    second = (await listing.lookup(root, b"d1", None)).st_ino
                    files = await list_directory(listing, second)
                    assert len(files) == 32
                    assert listing._cursor == 8
                    handle = await listing.open(files[b"f00"], os.O_RDONLY, None)
                    assert await listing.read(handle.fh, 0, 2) == bytes((1, 0))
                    await listing.release(handle.fh)
                    third = (await listing.lookup(root, b"d2", None)).st_ino
                    assert len(await list_directory(listing, third)) == 32
                    assert listing._cursor == 16
                frames.clear()
            finally:
                listing.close_cache()
            operations = mount._MountOperations(mount._Entry(snapshot=(set_id, snapshot.snapshot_id)), connection, state, 16 * 1024**2)
            try:
                root = (await operations.lookup(1, b"source", None)).st_ino
                first = (await operations.lookup(root, b"d0", None)).st_ino
                await operations.lookup(first, b"f00", None)
                assert not frames
                folders = await list_directory(operations, root)
                last: dict[bytes, int] = {}
                for name, folder in folders.items():
                    files = await list_directory(operations, folder)
                    if name == b"d7":
                        last = files
                    assert len(files) == (35 if name == b"d7" else 32)
                # The last directories may already be cached, depending on catalogue order.
                # Complete the scan explicitly for the encrypted cache checks below.
                scope = set_id, snapshot.snapshot_id
                sections = frames.count(header.MOUNT_CURSOR_BYTES)
                assert 0 < sections <= 4
                for _ in range(sections, 4):
                    await operations._scan(scope)
                assert operations._cursor is None
                assert max(frames) <= 4096 and frames.count(header.MOUNT_CURSOR_BYTES) == 4
                assert len(operations._groups) == 32
                assert len(operations._inodes) < 120
                scan = header.MountSubAction.METADATA_SCAN
                start = bytes(header.MOUNT_CURSOR_BYTES)
                frames.clear()
                with patch.object(header, "MAX_MOUNT_SCAN_BYTES", 4096):
                    cursor = await operations._request(scan, scope, 4096, start)
                assert 0 < int.from_bytes(cursor) < 160 and sum(frames[:-1]) <= 4096
                with patch.object(header, "MAX_MOUNT_SCAN_RECORDS", 512), patch.object(unix_socket, "monotonic", side_effect=[0, 1]):
                    cursor = await operations._request(scan, scope, 4096, start)
                assert int.from_bytes(cursor) == 256
                assert await operations._request(scan, scope, 4096, (1024).to_bytes(header.MOUNT_CURSOR_BYTES)) == start
                assert not operations._sibling_ids(operations._inode(first))
                assert last[b"alias"] == last[b"f30"]
                assert await operations.readlink(last[b"link"], None) == b"f01"
                nested = await list_directory(operations, last[b"nested"])
                large = await operations.open(nested[b"file"], os.O_RDONLY, None)
                with patch.object(operations, "_request", wraps=operations._request) as reads:
                    assert await operations.read(large.fh, 0, 1) == b"a"
                    assert await operations.read(large.fh, block_size - 1, 2) == b"ab"
                    assert await operations.read(large.fh, 2 * block_size, 4) == b"tail"
                assert [call.args[0] for call in reads.call_args_list] == [header.MountSubAction.OBJECT, header.MountSubAction.CHUNK_BATCH]
                await operations.release(large.fh)
                folder = folders[b"d7"]
                inode = last[b"f01"]
                assert inode not in operations._inodes
                assert (await operations.lookup(folder, b"f01", None)).st_ino == inode
                assert (await operations.getattr(inode, None)).st_size == 2
                assert b"user.archive" in await operations.listxattr(inode, None)
                assert await operations.getxattr(inode, b"user.archive", None) == b"secret attribute"
                handle = await operations.open(inode, os.O_RDONLY, None)
                second = await operations.open(inode, os.O_RDONLY, None)
                await operations.forget([(inode, 2)])
                await operations.release(second.fh)
                assert await operations.read(handle.fh, 0, 2) == bytes((7, 1))
                await operations.release(handle.fh)
                with pytest.raises(RuntimeError, match=str(errno.ESTALE)):
                    await operations.getattr(inode, None)
                assert (await operations.lookup(folder, b"f01", None)).st_ino == inode

                # Force eviction, then require a fresh authentication of the encrypted cache.
                assert operations._hot
                headroom.return_value = 0
                for _ in range(256):
                    if not operations._hot:
                        break
                    await operations.getattr(inode, None)
                directory = await operations._directory_metadata(operations._inode(folder).entry, operations._inode(folder).scope)
                assert not operations._hot
                oid = directory.children[b"f01"]
                if compact:
                    assert operations._spill is None
                    cache = operations._offset_file
                    record = mount._offsets.lookup(operations._slots, cache.fileno(), oid)
                else:
                    assert operations._offset_file is None
                    cache = operations._spill
                    (record,) = cache.execute("SELECT record FROM metadata WHERE id=?", (oid,)).fetchone()
                assert b"secret attribute" not in record
                with patch.object(operations, "_request", side_effect=AssertionError("The record should be cached")):
                    assert (await operations.getattr(inode, None)).st_size == 2
                    damaged = record[:-1] + bytes((record[-1] ^ 1,))
                    if compact:
                        cache.seek(0)
                        cache.seek(cache.read().index(record))
                        cache.write(damaged)
                    else:
                        cache.execute("UPDATE metadata SET record=? WHERE id=?", (damaged, oid))
                    with pytest.raises(RuntimeError, match=str(errno.EIO)):
                        await operations.getattr(inode, None)
            finally:
                operations.close_cache()
            assert operations._spill is operations._offset_file is None
            assert not operations._slots

            # Copy in either traversal direction. Even with seven entries per
            # kernel reply, authenticated batches can span sibling directories.
            headroom.return_value = 64 * 1024**2
            operations = mount._MountOperations(mount._Entry(snapshot=scope), connection, state, 16 * 1024**2)
            try:
                root = (await operations.lookup(1, b"source", None)).st_ino
                folders = await list_directory(operations, root)
                assert not operations._sibling_ids(operations.root)
                first_dir = operations._inode(folders[b"d0"])
                with patch.object(mount, "client_rss_headroom", return_value=0):
                    assert not operations._sibling_ids(first_dir)
                with patch.object(operations._inode(folders[b"d1"]), "scope", (set_id, uuid4())):
                    assert not operations._sibling_ids(first_dir)
                with patch.object(operations, "_request", wraps=operations._request) as reads:
                    for name in sorted(folders, reverse=not compact):
                        if name == b"d7":
                            continue
                        for filename, number in (await list_directory(operations, folders[name])).items():
                            handle = await operations.open(number, os.O_RDONLY, None)
                            assert await operations.read(handle.fh, 0, 2) == bytes((int(name[1:]), int(filename[1:])))
                            await operations.release(handle.fh)
                assert operations._listed > mount._SCAN_THRESHOLD
                assert not any(call.args[0] == scan for call in reads.call_args_list)
                for action in (header.MountSubAction.METADATA_BATCH, header.MountSubAction.DATA_BATCH):
                    sizes = [len(call.args) - 3 for call in reads.call_args_list if call.args[0] == action]
                    assert 32 < max(sizes) <= header.MAX_MOUNT_BATCH_IDS
            finally:
                operations.close_cache()
            await connection.finish(Action.MOUNT)

    try:
        asyncio.run(check())
    finally:
        sys.modules.pop(mount.__name__, None)


def test_mount_disables_scan_on_cache_errors_and_drains_pending_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    fuse = SimpleNamespace(Operations=object, ROOT_INODE=1, EntryAttributes=SimpleNamespace, asyncio=SimpleNamespace())
    monkeypatch.setitem(sys.modules, "pyfuse3", fuse)
    monkeypatch.setitem(sys.modules, "pyfuse3.asyncio", fuse.asyncio)
    mount = import_module("p8472backup.client.mount_operations")
    scope = uuid4(), uuid4()
    connection = AsyncMock(spec=ClientConnection)
    operations = mount._MountOperations(mount._Entry(), connection, Mock(), 0)
    headroom = Mock(return_value=0)
    monkeypatch.setattr(mount, "client_rss_headroom", headroom)
    oid = bytes(OBJECT_ID_SIZE)
    obj = Object(TYPE_METADATA, oid, ENCRYPTED_BODY_OVERHEAD)
    frame = obj.to_header() + bytes(obj.length)

    def check_spill(expected: bytes) -> None:
        assert operations._spill.execute("SELECT record FROM metadata").fetchall() == [(expected,)]

    async def check() -> None:
        await operations._scan(scope)
        operations._listed = mount._SCAN_THRESHOLD
        await operations._scan(scope)
        connection.send_request.assert_not_awaited()
        headroom.return_value = 32 * 1024**2
        with patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("Cannot create file")):
            await operations._scan(scope)
        assert operations._cursor is None and operations._spill is None
        operations._cursor = 0
        connection.read_response.side_effect = [frame, frame, bytes(header.MOUNT_CURSOR_BYTES)]
        with patch.object(sqlite3, "connect") as connect:
            connect.return_value.executemany.side_effect = sqlite3.OperationalError("Disk full")
            await operations._scan(scope)
            connect.return_value.close.assert_called_once()
        assert connection.read_response.await_count == 3
        assert operations._cursor is None and not operations._disconnected
        operations._spill = Mock()
        operations._spill.execute.side_effect = sqlite3.OperationalError("Read error")
        assert operations._cached_metadata(oid, Mock()) is None
        assert operations._spill is None
        operations._cursor = 0
        connection.read_response.side_effect = ValueError(header.MOUNT_READ_FAILED)
        await operations._scan(scope)
        assert operations._cursor is None and not operations._disconnected
        headroom.return_value = 64 * 1024**2
        operations._cursor = 0
        connection.read_response.side_effect = [frame, bytes(header.MOUNT_CURSOR_BYTES)]
        with patch.object(mount, "TemporaryFile") as temporary:
            temporary.return_value.write.return_value = len(frame) - 1
            await operations._scan(scope)
            temporary.return_value.close.assert_called_once()
        assert operations._cursor is None and not operations._disconnected
        operations._cursor = 0
        connection.read_response.side_effect = [frame, bytes(header.MOUNT_CURSOR_BYTES)]
        with patch.object(mount, "TemporaryFile", side_effect=OSError("Temporary file unavailable")):
            await operations._scan(scope)
        check_spill(frame)
        operations.close_cache()
        # A tiny offset table forces an overflow without losing earlier records.
        monkeypatch.setattr(mount, "_OFFSET_BYTES", 16)
        operations._cursor = 0
        other = Object(TYPE_METADATA, b"x" * 32, obj.length).to_header() + bytes(obj.length)
        third = Object(TYPE_METADATA, b"y" * 32, obj.length).to_header() + bytes(obj.length)
        connection.read_response.side_effect = [frame, other, third, bytes(header.MOUNT_CURSOR_BYTES)]
        await operations._scan(scope)
        check_spill(third)
        assert mount._offsets.lookup(operations._slots, operations._offset_file.fileno(), oid) == frame
        operations._offset_file.truncate(0)
        assert operations._cached_metadata(oid, Mock()) is None
        assert operations._offset_file is operations._spill is None
        operations._cursor = 5
        for cursor in (5, 5 + 4097):
            connection.read_response.side_effect = [cursor.to_bytes(header.MOUNT_CURSOR_BYTES)]
            with pytest.raises(ValueError, match="Invalid mount scan cursor"):
                await operations._scan(scope)
        connection.read_response.side_effect = [b""]
        with pytest.raises(ValueError, match="Invalid mount scan size"):
            await operations._scan(scope)
        assert operations._disconnected
        with pytest.raises(ValueError, match="Invalid mount metadata record"):
            list(mount._scan_records(frame[:-1]))

    try:
        asyncio.run(check())
    finally:
        operations.close_cache()
        sys.modules.pop(mount.__name__, None)


def test_mount_snapshot_names_extend_colliding_uuid_prefixes(monkeypatch: pytest.MonkeyPatch) -> None:
    fuse_asyncio = SimpleNamespace()
    fuse = SimpleNamespace(Operations=object, EntryAttributes=SimpleNamespace, asyncio=fuse_asyncio)
    monkeypatch.setitem(sys.modules, "pyfuse3", fuse)
    monkeypatch.setitem(sys.modules, "pyfuse3.asyncio", fuse_asyncio)
    mount = import_module("p8472backup.client.mount_operations")
    set_id = uuid4()
    first = UUID("6c698da1-0b64-4421-89ee-34e9276791ec")
    second = UUID("6c698da1-1b64-4421-89ee-34e9276791ec")
    third = uuid4()
    listing = json.dumps([[str(set_id), "docs", [[str(first), "2026-12-14T03:13:03.100000+00:00"], [str(second), "2026-12-14T03:13:03.200000+00:00"], [str(third), "2026-12-14T03:13:04+00:00"]]]]).encode()

    try:
        tree = mount._mount_tree(listing, name=None, snapshot_id=None)
        group = tree.children[b"docs"]
        assert {name: entry.snapshot for name, entry in group.children.items()} == {
            b"2026-12-14-031303_6c698da10": (set_id, first),
            b"2026-12-14-031303_6c698da11": (set_id, second),
            b"2026-12-14-031304": (set_id, third),
        }
        assert mount._attributes(1, group).st_mtime_ns == mount._attributes(2, group.children[b"2026-12-14-031304"]).st_mtime_ns
        selected = mount._mount_tree(listing, name="docs", snapshot_id=second)
        assert selected.snapshot == (set_id, second)
        assert selected.mtime_ns - group.children[b"2026-12-14-031303_6c698da10"].mtime_ns == 100_000_000
        with pytest.raises(ValueError, match="Invalid snapshot timestamp"):
            mount._mount_tree(listing.replace(b"+00:00", b"+01:00"), name="docs", snapshot_id=None)
    finally:
        sys.modules.pop(mount.__name__, None)


def test_mount_rejects_invalid_listing_before_exposing_any_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    fuse_asyncio = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "pyfuse3", SimpleNamespace(Operations=object, asyncio=fuse_asyncio))
    monkeypatch.setitem(sys.modules, "pyfuse3.asyncio", fuse_asyncio)
    mount = import_module("p8472backup.client.mount_operations")
    set_id, snapshot_id = str(uuid4()), str(uuid4())
    snapshot = [snapshot_id, "2026-01-01T00:00:00+00:00"]
    try:
        for listing, name, message in (
            ([], "", "Empty backup set name"),
            ({}, None, "Invalid mount listing"),
            ([None], None, "Invalid mount listing row"),
            ([[set_id, "docs"]], None, "Invalid mount listing row"),
            ([[set_id, None, []]], None, "Invalid backup set"),
            ([[set_id, "docs", []], [set_id, "other", []]], None, "Duplicate backup set"),
            ([[set_id, "docs", [snapshot_id]]], None, "Invalid snapshot"),
            ([[set_id, "docs", [[snapshot_id, None]]]], None, "Invalid snapshot"),
            ([[set_id, "docs", [snapshot, snapshot]]], None, "Duplicate snapshot"),
            ([[set_id, "legacy/set", [snapshot]]], None, "Set name cannot be a directory entry"),
        ):
            with pytest.raises(ValueError, match=message):
                mount._mount_tree(json.dumps(listing).encode(), name=name, snapshot_id=None)
        chosen = mount._mount_tree(json.dumps([[set_id, "legacy/set", [snapshot]]]).encode(), name="legacy/set", snapshot_id=None)
        assert set(chosen.children) == {b"2026-01-01-000000"}
    finally:
        sys.modules.pop(mount.__name__, None)


def test_mount_validates_attributes_before_exposing_archived_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    fuse_asyncio = SimpleNamespace()
    fuse = SimpleNamespace(Operations=object, EntryAttributes=lambda: SimpleNamespace(st_birthtime_ns=0), asyncio=fuse_asyncio)
    monkeypatch.setitem(sys.modules, "pyfuse3", fuse)
    monkeypatch.setitem(sys.modules, "pyfuse3.asyncio", fuse_asyncio)
    mount = import_module("p8472backup.client.mount_operations")
    try:
        device = MetaContent({"type": "character-device", "mode": "0600", "mtime_ns": 10, "btime_ns": 11, "major": 1, "minor": 3})
        attributes = mount._attributes(2, mount._Entry(metadata=device))
        assert attributes.st_rdev == os.makedev(1, 3)
        assert (attributes.st_mtime_ns, attributes.st_birthtime_ns) == (10, 11)
        for metadata, message in (
            ({"type": "directory", "uid": -1}, "Invalid archived owner"),
            ({"type": "file", "size": 1}, "Invalid archived file size or chunk list"),
            ({"type": "directory", "blocks": -1}, "Invalid archived block count"),
            ({"type": "symlink", "target_b64": ""}, "Invalid archived symlink target"),
            ({"type": "symlink"}, "Missing archived target_b64"),
        ):
            entry = mount._Entry(metadata=MetaContent({"mode": "0700", "mtime_ns": 10, **metadata}))
            with pytest.raises(ValueError, match=message):
                mount._attributes(2, entry)
    finally:
        sys.modules.pop(mount.__name__, None)


def test_mount_cli_rejects_unsupported_fuse_options(capsys: pytest.CaptureFixture[str]) -> None:
    with patch.object(Log, "configure") as configure, pytest.raises(SystemExit) as result:
        client_main.main(["mount", "/mnt/backup", "-o", "rw,allow_other", "-o", "ro"])

    assert result.value.code == 2
    assert "unsupported FUSE mount options: allow_other, rw" in capsys.readouterr().err
    configure.assert_not_called()


@pytest.mark.parametrize("mode", ("foreground", "detached", "interrupt-startup"))
def test_mount_cli_waits_for_fuse_and_releases_connection(tmp_path: Path, version_environment: dict[str, str], mode: str) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(state.client_id, {state.backup_sets["first"]: state.default_key_id})

    stub = tmp_path / "pyfuse3"
    stub.mkdir()
    (stub / "asyncio.py").write_text("def enable(): pass\n", encoding="utf-8")
    (stub / "__init__.py").write_text(
        """from asyncio import sleep, timeout
from os import getpid, getppid
from pathlib import Path
from sys import stderr
from types import SimpleNamespace

ROOT_INODE = 1
Operations = object
EntryAttributes = SimpleNamespace

def init(ops, mountpoint, options):
    global operations, point
    operations, point = ops, Path(mountpoint)
    assert options == {"ro", "nodev", "nosuid", "noexec", "fsname=8472backup"}
    if point.name == "denied":
        print("FUSE diagnostic", file=stderr)
        raise RuntimeError("test mount rejected")
    (point / "processes").write_text(f"{getpid()} {getppid()}")
    (point / "processes").rename(point / "pid")

async def main(*, max_tasks):
    if point.name == "closed-before-ready":
        return
    async with timeout(12):
        while not (point / "start").exists():
            if (point / "stop").exists():
                return
            await sleep(0.01)
        operations.init()
        (point / "serving").touch()
        while not (point / "stop").exists():
            await sleep(0.01)

def terminate():
    (point / "stop").touch()

def close(*, unmount):
    assert unmount
    (point / "closed").touch()
""",
        encoding="utf-8",
    )
    env = version_environment | {"PYTHONPATH": f"{tmp_path}{os.pathsep}{version_environment['PYTHONPATH']}"}
    mountpoint, denied = tmp_path / "mnt", tmp_path / "denied"
    mountpoint.mkdir()
    denied.mkdir()
    options = ["--foreground"] if mode == "foreground" else ["--absolute-path", "-o", "ro,nodev,nosuid,noexec"]

    async def wait_for_file(path: Path) -> None:
        async with asyncio.timeout(8):
            while not path.exists():
                await asyncio.sleep(0.01)

    disconnected = asyncio.Event()
    serve = unix_socket._serve_mount

    async def watch_connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, request: FrameHeader, server: ServerFacade | None, client_id: UUID | None) -> None:
        try:
            await serve(reader, writer, request, server, client_id)
        finally:
            disconnected.set()

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            command = asyncio.create_task(_run_client(env, "mount", str(mountpoint), *options))
            try:
                await wait_for_file(mountpoint / "pid")
                assert not command.done()
                assert not disconnected.is_set()
                worker, launcher = map(int, (mountpoint / "pid").read_text(encoding="utf-8").split())
                if mode == "interrupt-startup":
                    os.kill(launcher, signal.SIGINT)
                else:
                    (mountpoint / "start").touch()
                    await wait_for_file(mountpoint / "serving")
                    if mode == "foreground":
                        assert not command.done()
                        os.kill(worker, signal.SIGINT)
                    else:
                        assert await asyncio.wait_for(asyncio.shield(command), 8) == (0, b"", b"")
                        assert os.getsid(worker) == worker
                        assert not (mountpoint / "closed").exists()
                        os.kill(worker, signal.SIGTERM)
                expected_exit = 0 if mode == "detached" else 130
                assert await asyncio.wait_for(asyncio.shield(command), 8) == (expected_exit, b"", b"")
                await wait_for_file(mountpoint / "closed")
                await asyncio.wait_for(disconnected.wait(), 8)
                if mode == "interrupt-startup":
                    assert not (mountpoint / "serving").exists()
            finally:
                (mountpoint / "start").touch()
                (mountpoint / "stop").touch()
                await command

            assert await _run_client(env, "mount", str(denied), *options) == (1, b"", f"FUSE diagnostic\nERROR Mount failed: Could not mount {denied}: test mount rejected\n".encode())
            if mode == "detached":
                early = tmp_path / "closed-before-ready"
                early.mkdir()
                assert await _run_client(env, "mount", str(early)) == (1, b"", b"ERROR Mount failed: Mount process exited before FUSE was ready\n")

    with patch.object(unix_socket, "_serve_mount", watch_connection):
        asyncio.run(check())


def test_list_displays_server_sets_and_filters_by_name(tmp_path: Path, version_environment: dict[str, str], caplog: pytest.LogCaptureFixture) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    facade = ServerFacade(storage, server_fqdn="backup.example.net")
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    original = state_path.read_bytes()
    state = tomllib.loads(original.decode())
    client_id = UUID(state["client"]["client_id"])
    first = UUID(state["backup_sets"]["first"]["id"])
    key_id = UUID(state["client"]["default_key_id"])
    photos = uuid4()
    comment = "Latest backup"
    caplog.set_level(logging.INFO, logger="p8472backup")
    repo = facade.init_repository(client_id, {first: key_id, photos: key_id}, backup_set_names={first: "first", photos: "photos"})

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            listing = f"{facade.list(client_id)}\n".encode()
            assert f"## Backup set  photos ({photos})\n".encode() in listing
            assert await _run_client(version_environment, "list") == (0, listing, b"")
            filtered = f"{facade.list(client_id, backup_set_id=photos)}\n".encode()
            assert f"## Backup set  first ({first})".encode() not in filtered
            assert await _run_client(version_environment, "list", "--server", "192.0.2.42", "--set", "photos") == (0, filtered, b"")
            assert await _run_client(version_environment, "list", "--set", "Photos") == (1, b"", b"ERROR List failed: Backup repository or set not found on the server\n")
            status, stdout, stderr = await _run_client(version_environment, "list", "--set", "first", "--newest", "168h")
            assert (status, stderr) == (0, b"")
            assert str(latest.snapshot_id).encode() in stdout
            assert str(snapshot.snapshot_id).encode() not in stdout
            assert b"## Backup set  photos" not in stdout
            assert await _run_client(version_environment, "list", "--newest", "0d") == (1, b"", b"ERROR List failed: Newest window must be one positive count followed by h, d, w, M, q or y\n")

            repo.snapshot_file(first, snapshot.snapshot_id).unlink()
            status, stdout, stderr = await _run_client(version_environment, "list", "--set", "first")
            assert (status, stderr) == (0, b"")
            assert f"{snapshot.snapshot_id}  {'':{len(comment)}}  {'metadata unavailable':25}  {'—':10}  unknown".encode() in stdout

            with RepositoryLock(repo.path):
                assert await _run_client(version_environment, "list") == (1, b"", b"ERROR List failed: Snapshot listing failed\n")
            with patch.object(header, "MAX_LIST_BYTES", 1):
                assert await _run_client(version_environment, "list") == (1, b"", b"ERROR List failed: Snapshot listing exceeds the maximum response size\n")
            clock.bounds.side_effect = TrustedTimeError("Trusted time reference expired")
            assert await _run_client(version_environment, "list") == (1, b"", b"ERROR List failed: Trusted server time is unavailable\n")

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        instant = datetime(2026, 1, 1, tzinfo=UTC)
        clock.now.return_value = instant
        clock.bounds.return_value = instant, instant
        snapshot = facade.backup(client_id, first, iter(((Object(TYPE_SNAPSHOT, b"r" * 32, 1), BytesIO(b"r")),)), prune="", comment="First backup")
        clock.now.return_value = instant + timedelta(days=8)
        clock.bounds.return_value = (clock.now.return_value,) * 2
        latest = facade.backup(client_id, first, iter(((Object(TYPE_SNAPSHOT, b"r" * 32, 1), BytesIO(b"r")),)), prune="", comment=comment)
        assert str(snapshot.snapshot_id) in str(facade.list(client_id))
        asyncio.run(check())

    assert state_path.read_bytes() == original
    assert any(re.fullmatch(rf"Unix socket request protocol_version={header.PROTOCOL_VERSION} action=LIST request_id=\d+ client_ip=192\.0\.2\.5", message) for message in caplog.messages)
    assert f"Snapshot listing filtered client_id={client_id} newest=168h" in caplog.messages


def test_repo_info_counts_snapshots_and_finalized_packs_by_key_domain(tmp_path: Path, version_environment: dict[str, str], caplog: pytest.LogCaptureFixture) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    original = state_path.read_bytes()
    state = client_state._read_state(state_path)
    first, photos, archive, archive_key = state.backup_sets["first"], uuid4(), uuid4(), uuid4()
    shared_key = state.default_key_id
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repo = facade.init_repository(
        state.client_id,
        {first: shared_key, photos: shared_key, archive: archive_key},
        backup_set_names={first: "first", photos: "photos", archive: "archive"},
    )
    caplog.set_level(logging.INFO, logger="p8472backup")
    heading = f"Server: backup.example.net\nClient UUID: {state.client_id}\nRepository status: active\n"

    async def check() -> None:
        socket_path = tmp_path / "server.sock"
        async with open_unix_socket(socket_path, facade=facade):
            connector = str(tmp_path / "8472backup-connector")
            with pytest.raises(ValueError, match="Reading repository info is not authorized"):
                await ClientConnection.exchange(Action.REPO_INFO, header.MAX_LIST_BYTES, payload=b"{}", command=[connector])
            with pytest.raises(ValueError, match="Invalid repo-info request"):
                await ClientConnection.exchange(Action.REPO_INFO, header.MAX_LIST_BYTES, payload=b'{"newest":"1d"}', command=[connector, str(state.client_id)])
            total_bytes = shared_bytes + archive_bytes
            whole = f"{heading}Backup sets: 3\nPublished snapshots: 3\nPack size: {total_bytes} B ({total_bytes} bytes)\n".encode()
            assert await _run_client(version_environment, "repo-info") == (0, whole, b"")
            for name, set_id, key_id, pack_bytes in (("photos", photos, shared_key, shared_bytes), ("archive", archive, archive_key, archive_bytes)):
                expected = f"{heading}Backup set: {name}\nBackup set UUID: {set_id}\nKey domain UUID: {key_id}\nPublished snapshots: 1\nKey domain pack size: {pack_bytes} B ({pack_bytes} bytes)\n".encode()
                assert await _run_client(version_environment, "repo-info", "--set", name, "--server", "192.0.2.42") == (0, expected, b"")
            assert await _run_client(version_environment, "repo-info", "--set", "Photos") == (1, b"", b"ERROR Repo-info failed: Backup repository or set not found on the server\n")
            assert await _run_client(version_environment, "repo-info", "--set", "a" * header.MAX_SET_REQUEST_BYTES) == (1, b"", b"ERROR Repo-info failed: Repo-info request exceeds the maximum size\n")
            with patch.object(facade, "repo_info", return_value="\x1b[0m"):
                assert await _run_client(version_environment, "repo-info") == (1, b"", b"ERROR Repo-info failed: Invalid repo-info response text\n")

        async with open_unix_socket(socket_path):
            assert await _run_client(version_environment, "repo-info") == (1, b"", b"ERROR Repo-info failed: storage.storage_root is not configured on the server\n")

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        clock.bounds.return_value = (clock.now.return_value,) * 2
        for set_id, body in ((first, b"first"), (photos, b"photos"), (archive, b"archive")):
            facade.backup(state.client_id, set_id, iter(((Object(TYPE_SNAPSHOT, sha256(body).digest(), len(body)), BytesIO(body)),)), prune="")
        shared_dir = repo.packs_root / str(shared_key)
        shared_bytes = sum(path.stat().st_size for path in shared_dir.glob("*.pack"))
        archive_bytes = sum(path.stat().st_size for path in (repo.packs_root / str(archive_key)).glob("*.pack"))
        (shared_dir / ".incomplete.tmp").write_bytes(b"unfinished pack")
        clock.bounds.side_effect = TrustedTimeError("Trusted time expired")
        asyncio.run(check())

    assert state_path.read_bytes() == original
    assert any(" action=REPO_INFO " in message for message in caplog.messages)


def test_backup_reports_how_to_clean_up_an_interrupted_run(tmp_path: Path, version_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    name, set_id, key_id = "first set", state.backup_sets["first"], state.default_key_id
    state = replace(state, backup_sets={name: set_id}, backup_set_hashes={name: ObjectIdHash.BLAKE3})
    state_path.write_text(state.to_toml(), encoding="utf-8")
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    protected = protect_key(bytes(KEY_SIZE), state.passphrase, client_id=state.client_id, key_id=key_id)
    repository = facade.init_repository(state.client_id, {set_id: key_id}, backup_set_names={set_id: name}, protected_keys={key_id: protected})
    (tmp_path / "source").write_bytes(b"backup contents")
    config = Path(version_environment["P8472BACKUP_CONFIG_DIR"]) / f"{name}.toml"
    config.write_text('[common]\npaths = ["../source"]\n', encoding="utf-8")
    marker = repository.snapshots_root / str(set_id) / f".in-progress-{uuid4()}"
    marker.touch()
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            diagnostic = b"ERROR Backup failed: An interrupted backup run for 'first set' requires cleanup.\n"
            hint = b"Run: 8472backup cleanup --set 'first set' --server backup.example.net\n"
            assert await _run_client(version_environment, "backup", name) == (1, b"", diagnostic + hint)
            server_options = ("--server", "backup.example.net")
            assert await _run_client(version_environment, "backup", name, *server_options) == (1, b"", diagnostic + hint)
            assert marker.is_file()
            assert not facade.list(state.client_id).backup_sets[0].snapshots
            assert await _run_client(version_environment, "cleanup", "--set", name, *server_options) == (0, b"", b"INFO Cleaned up 1 interrupted backup run in 'first set'.\n")
            assert not marker.exists()
            committed = _assert_committed_snapshot(await _run_client(version_environment, "backup", name, *server_options), name)
            assert facade.list(state.client_id).backup_sets[0].snapshots[0].snapshot_id == committed

    asyncio.run(check())


def test_cleanup_uses_active_server_sets_and_keeps_other_runs(tmp_path: Path, version_environment: dict[str, str], caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    original = state_path.read_bytes()
    state = client_state._read_state(state_path)
    sets = {"first": state.backup_sets["first"], "photos": uuid4(), "retired": uuid4()}
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(state.client_id, dict.fromkeys(sets.values(), state.default_key_id), backup_set_names={set_id: name for name, set_id in sets.items()})
    clock = Mock(spec=TrustedTime)
    instant = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (instant, instant)
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    facade.remove_backup_set(state.client_id, sets["retired"])
    config = Path(version_environment["P8472BACKUP_CONFIG_DIR"]) / "first.toml"
    config.write_text("[cleanup]\nauto-cleanup = true\n", encoding="utf-8")
    interrupted: dict[str, tuple[Path, Path]] = {}
    for name, set_id in sets.items():
        run = uuid4()
        marker = repository.snapshot_file(set_id, run).with_name(f".in-progress-{run}")
        temporary = repository.path / f".backup-{run}-test"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        temporary.touch()
        interrupted[name] = marker, temporary
    caplog.set_level(logging.INFO, logger="p8472backup")

    async def check() -> None:
        socket_path = tmp_path / "server.sock"
        async with open_unix_socket(socket_path, facade=facade):
            connector = str(tmp_path / "8472backup-connector")
            command = [connector, str(state.client_id)]
            with pytest.raises(ValueError, match="Cleaning up backup runs is not authorized"):
                await ClientConnection.exchange(Action.CLEANUP, 0, payload=b"{}", command=[connector])
            with pytest.raises(ValueError, match="Invalid cleanup request"):
                await ClientConnection.exchange(Action.CLEANUP, 0, payload=b'{"name":null}', command=command)
            with pytest.raises(asyncio.IncompleteReadError):
                await ClientConnection.exchange(Action.CLEANUP, 0, payload=b"{}", sub_action=2, command=command)
            assert await _run_client(version_environment, "cleanup", "--set", "a" * header.MAX_SET_REQUEST_BYTES) == (1, b"", b"ERROR Cleanup failed: Cleanup request exceeds the maximum size\n")
            assert await _run_client(version_environment, "cleanup", "--set", "Photos") == (1, b"", b"ERROR Cleanup failed: Backup repository or set not found on the server\n")
            assert await _run_client(version_environment, "cleanup", "--set", "retired") == (1, b"", b"ERROR Cleanup failed: Backup cleanup failed\n")
            with RepositoryLock(repository.path):
                assert await _run_client(version_environment, "cleanup") == (1, b"", b"ERROR Cleanup failed: Backup repository is busy; retry later\n")
            assert all(path.is_file() for paths in interrupted.values() for path in paths)
            assert await _run_client(version_environment, "cleanup", "--set", "first", "--server", "192.0.2.42") == (0, b"", b"INFO Cleaned up 1 interrupted backup run in 'first'.\n")
            assert all(not path.exists() for path in interrupted["first"])
            assert all(path.is_file() for name in ("photos", "retired") for path in interrupted[name])
            assert await _run_client(version_environment, "cleanup") == (0, b"", b"INFO Cleaned up 1 interrupted backup run in all active backup sets.\n")
            assert all(not path.exists() for name in ("first", "photos") for path in interrupted[name])
            assert all(path.is_file() for path in interrupted["retired"])
            assert await _run_client(version_environment, "cleanup") == (0, b"", b"INFO Cleaned up 0 interrupted backup runs in all active backup sets.\n")
            facade.remove_repository(state.client_id)
            assert await _run_client(version_environment, "cleanup") == (1, b"", b"ERROR Cleanup failed: Backup cleanup failed\n")

        async with open_unix_socket(socket_path):
            assert await _run_client(version_environment, "cleanup") == (1, b"", b"ERROR Cleanup failed: storage.storage_root is not configured on the server\n")

    monkeypatch.setenv("PYTHONPATH", version_environment["PYTHONPATH"])
    asyncio.run(check())
    assert state_path.read_bytes() == original
    assert f"Cleanup completed client_id={state.client_id} backup_sets=1 runs_removed=1" in caplog.messages
    assert f"Cleanup completed client_id={state.client_id} backup_sets=2 runs_removed=1" in caplog.messages
    assert f"Cleanup completed client_id={state.client_id} backup_sets=2 runs_removed=0" in caplog.messages


def test_prune_uses_server_sets_and_honors_snapshot_protection(tmp_path: Path, version_environment: dict[str, str], caplog: pytest.LogCaptureFixture) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    original = state_path.read_bytes()
    state = client_state._read_state(state_path)
    sets = {"empty": uuid4(), "first": state.backup_sets["first"], "photos": uuid4(), "retired": uuid4()}
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(state.client_id, dict.fromkeys(sets.values(), state.default_key_id), backup_set_names={set_id: name for name, set_id in sets.items()})
    caplog.set_level(logging.INFO, logger="p8472backup")
    instant = datetime(2026, 1, 1, tzinfo=UTC)
    root = Object(TYPE_SNAPSHOT, b"r" * 32, 1)

    def published() -> dict[str, set[UUID]]:
        return {entry.name: {snapshot.snapshot_id for snapshot in entry.snapshots} for entry in facade.list(state.client_id).backup_sets}

    async def check() -> None:
        socket_path = tmp_path / "server.sock"
        async with open_unix_socket(socket_path, facade=facade):
            connector = str(tmp_path / "8472backup-connector")
            with pytest.raises(ValueError, match="Pruning snapshots is not authorized"):
                await ClientConnection.exchange(Action.PRUNE, 0, payload=b"{}", command=[connector])
            with pytest.raises(ValueError, match="Invalid prune request"):
                await ClientConnection.exchange(Action.PRUNE, 0, payload=b'{"name":null}', command=[connector, str(state.client_id)])
            for action, payload in ((Action.PRUNE, b'{"dry_run":false}'), (Action.CLEANUP, b'{"dry_run":true}')):
                with pytest.raises(ValueError, match=f"Invalid {action.name.lower()} request"):
                    await ClientConnection.exchange(action, 0, payload=payload, command=[connector, str(state.client_id)])
            with pytest.raises(asyncio.IncompleteReadError):
                await ClientConnection.exchange(Action.PRUNE, 0, payload=b"{}", sub_action=2, command=[connector, str(state.client_id)])
            assert await _run_client(version_environment, "prune", "--set", "a" * header.MAX_SET_REQUEST_BYTES) == (1, b"", b"ERROR Prune failed: Prune request exceeds the maximum size\n")
            assert await _run_client(version_environment, "prune", "--set", "Photos") == (1, b"", b"ERROR Prune failed: Backup repository or set not found on the server\n")
            assert await _run_client(version_environment, "prune", "--set", "retired") == (1, b"", b"ERROR Prune failed: Snapshot pruning failed\n")
            with RepositoryLock(repository.path):
                assert await _run_client(version_environment, "prune") == (1, b"", b"ERROR Prune failed: Backup repository is busy; retry later\n")
            with patch.object(clock, "bounds", side_effect=TrustedTimeError("Trusted time expired")):
                assert await _run_client(version_environment, "prune", "--set", "photos") == (1, b"", b"ERROR Prune failed: Trusted server time is unavailable\n")

            assert await _run_client(version_environment, "prune", "--set", "photos", "--dry-run") == (0, b"", b"INFO Dry run for 'photos': 0 snapshots would be removed.\n")
            assert await _run_client(version_environment, "prune", "--set", "photos") == (0, b"", b"INFO Removed 0 snapshots from 'photos'.\n")
            assert published() == {"empty": set(), **{name: {older[name], newer[name]} for name in older}}

            clock.now.return_value += timedelta(microseconds=1)
            before = published()
            status, stdout, stderr = await _run_client(version_environment, "prune", "--dry-run")
            assert (status, stderr) == (0, b"INFO Dry run for all active backup sets: 2 snapshots would be removed.\n")
            assert sorted(stdout.splitlines()) == sorted(str(older[name]).encode() for name in ("first", "photos"))
            assert await _run_client(version_environment, "prune", "--set", "photos", "--dry-run", "--server", "192.0.2.42") == (
                0,
                f"{older['photos']}\n".encode(),
                b"INFO Dry run for 'photos': 1 snapshot would be removed.\n",
            )
            with patch.object(header, "MAX_LIST_BYTES", 1):
                assert await _run_client(version_environment, "prune", "--dry-run") == (1, b"", b"ERROR Prune failed: Prune preview exceeds the maximum response size\n")
            assert published() == before
            assert await _run_client(version_environment, "prune", "--set", "photos", "--server", "192.0.2.42") == (0, b"", b"INFO Removed 1 snapshot from 'photos'.\n")
            assert published() == {"empty": set(), "first": {older["first"], newer["first"]}, "photos": {newer["photos"]}, "retired": {older["retired"], newer["retired"]}}

            assert await _run_client(version_environment, "prune") == (0, b"", b"INFO Removed 1 snapshot from all active backup sets.\n")
            assert published() == {"empty": set(), "first": {newer["first"]}, "photos": {newer["photos"]}, "retired": {older["retired"], newer["retired"]}}
            facade.remove_repository(state.client_id)
            assert await _run_client(version_environment, "prune") == (1, b"", b"ERROR Prune failed: Snapshot pruning failed\n")

        async with open_unix_socket(socket_path):
            assert await _run_client(version_environment, "prune") == (1, b"", b"ERROR Prune failed: storage.storage_root is not configured on the server\n")

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        active = {name: set_id for name, set_id in sets.items() if name != "empty"}
        clock.now.return_value = instant
        clock.bounds.side_effect = lambda: (clock.now.return_value,) * 2
        older = {name: facade.backup(state.client_id, set_id, iter(((root, BytesIO(b"r")),)), prune="1d").snapshot_id for name, set_id in active.items()}
        clock.now.return_value += timedelta(days=1)
        newer = {name: facade.backup(state.client_id, set_id, iter(((root, BytesIO(b"r")),)), prune="1d").snapshot_id for name, set_id in active.items()}
        facade.remove_backup_set(state.client_id, sets["retired"])
        clock.now.return_value = instant + timedelta(days=7)
        asyncio.run(check())

    assert state_path.read_bytes() == original
    assert f"Prune completed client_id={state.client_id} backup_sets=3" in caplog.messages
    assert f"Prune dry run completed client_id={state.client_id} backup_sets=3" in caplog.messages


def test_compact_reclaims_packs_and_preserves_a_protected_set(tmp_path: Path, version_environment: dict[str, str], caplog: pytest.LogCaptureFixture) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    first, photos = state.backup_sets["first"], uuid4()
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(state.client_id, {first: state.default_key_id, photos: state.default_key_id}, backup_set_names={first: "first", photos: "photos"})
    caplog.set_level(logging.INFO, logger="p8472backup")
    instant = datetime(2026, 1, 1, tzinfo=UTC)
    dead, shared = Object(TYPE_DATA, b"d" * 32, 4096), Object(TYPE_DATA, b"s" * 32, 128)
    old_root, photos_root, new_root = (Object(TYPE_SNAPSHOT, byte * 32, 1) for byte in (b"o", b"p", b"n"))
    directory = repository.packs_root / str(state.default_key_id)
    old_pack = directory / "1.pack"
    socket_path = tmp_path / "server.sock"

    async def check() -> None:
        high_threshold = ServerFacade(tmp_path, server_fqdn="backup.example.net", compact_threshold_percent=100)
        async with open_unix_socket(socket_path, facade=high_threshold):
            with patch.object(ServerFacade, "version") as version, patch.object(high_threshold, "compact", wraps=high_threshold.compact) as compact:
                assert await _run_client(version_environment, "compact") == (0, b"", b"INFO Reclaimed 0 B (0 bytes).\n")
                version.assert_not_called()
                compact.assert_called_once_with(state.client_id)
            assert old_pack.is_file()
        async with open_unix_socket(socket_path, facade=facade):
            connector = str(tmp_path / "8472backup-connector")
            with pytest.raises(ValueError, match="Compacting the repository is not authorized"):
                await ClientConnection.exchange(Action.COMPACT, 0, command=[connector])
            with pytest.raises(ValueError, match="Backup repository not found"):
                await ClientConnection.exchange(Action.COMPACT, 0, command=[connector, str(uuid4())])
            with pytest.raises(asyncio.IncompleteReadError):
                await ClientConnection.exchange(Action.COMPACT, 0, payload=photos.bytes, command=[connector, str(state.client_id)])
            with reserve_operation("backup"):
                assert await _run_client(version_environment, "compact") == (1, b"", b"ERROR Compact failed: Repository maintenance is busy; retry later\n")
            with patch.object(clock, "now", side_effect=TrustedTimeError("Trusted time expired")):
                assert await _run_client(version_environment, "compact") == (1, b"", b"ERROR Compact failed: Trusted server time is unavailable\n")
            catalogue.rename(saved_catalogue)
            assert await _run_client(version_environment, "compact") == (1, b"", b"ERROR Compact failed: Repository compaction failed\n")
            saved_catalogue.rename(catalogue)
            assert old_pack.is_file()
            bytes_before = sum(pack.stat().st_size for pack in directory.glob("*.pack"))
            status, stdout, stderr = await _run_client(version_environment, "compact", "--server", "192.0.2.42")
            assert not old_pack.exists()
            reclaimed = bytes_before - sum(pack.stat().st_size for pack in directory.glob("*.pack"))
            assert reclaimed >= 1024
            assert (status, stdout, stderr) == (0, b"", f"INFO Reclaimed {reclaimed / 1024:.2f} KiB ({reclaimed} bytes).\n".encode())
        async with open_unix_socket(socket_path):
            assert await _run_client(version_environment, "compact") == (1, b"", b"ERROR Compact failed: storage.storage_root is not configured on the server\n")

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        clock.now.return_value = instant
        clock.bounds.side_effect = lambda: (clock.now(),) * 2
        older = facade.backup(state.client_id, first, iter(((dead, BytesIO(bytes(dead.length))), (shared, BytesIO(b"s" * shared.length)), (old_root, BytesIO(b"o")))), prune="1d")
        clock.now.return_value += timedelta(days=1)
        protected = facade.backup(state.client_id, photos, iter(((shared, BytesIO(b"s" * shared.length)), (photos_root, BytesIO(b"p")))), prune="")
        clock.now.return_value = instant + timedelta(days=8)
        newer = facade.backup(state.client_id, first, iter(((new_root, BytesIO(b"n")),)), prune="1d")
        assert not repository.snapshot_file(first, older.snapshot_id).exists()
        (listed_photos,) = facade.list(state.client_id, backup_set_name="photos").backup_sets[0].snapshots
        assert listed_photos.protected
        catalogue = repository.snapshot_file(photos, protected.snapshot_id).with_suffix(".catalog")
        original_catalogue = catalogue.read_bytes()
        saved_catalogue = catalogue.with_suffix(".offline")
        asyncio.run(check())

        assert catalogue.read_bytes() == original_catalogue
        assert RepositoryService.find_by_client_id(tmp_path, state.client_id).snapshots == {newer, protected}
        with facade.restore(state.client_id, photos, protected.snapshot_id) as reader:
            output = BytesIO()
            assert reader.read_object(shared.object_id, output) == shared
            assert output.getvalue() == b"s" * shared.length
        facade.check(state.client_id)

    assert f"Compaction completed client_id={state.client_id} packs_reclaimed=1 threshold_percent=25" in caplog.messages


@pytest.mark.parametrize(
    ("last_reply", "error"),
    (
        (b"\x01\x01", None),
        (b"\x01\x00", InconsistentStateError),
        (b"\x01\x02", ValueError),
        (b"\x01", ValueError),
    ),
    ids=("complete", "missing-in-final-batch", "invalid-presence-byte", "short-presence-reply"),
)
def test_check_batches_chunk_presence_across_files(last_reply: bytes, error: type[Exception] | None) -> None:
    count = MAX_ANNOUNCED_OBJECTS + 2
    chunk_ids = tuple(index.to_bytes(OBJECT_ID_SIZE, "big") for index in range(count))
    entries = {(index + count).to_bytes(OBJECT_ID_SIZE, "big"): MetaContent({"type": "file", "size": 1}, (object_id,)) for index, object_id in enumerate(chunk_ids)}
    root = SnapshotRootContent({"backup_config": {}}, tuple(entries))
    session = ReadSession(bytes(KEY_SIZE), client_id=uuid4(), key_id=uuid4())
    connector = AsyncMock(spec=ClientConnection)
    connector.request.side_effect = (b"\x01" * MAX_ANNOUNCED_OBJECTS, last_reply)

    async def read(object_id: ObjectId, object_type: int) -> MetaContent:
        assert object_type == TYPE_METADATA
        return entries[object_id]

    if error is None:
        asyncio.run(_check_entries(connector, root, read, session=session, metadata_window=1, verify_data=False))
    else:
        with pytest.raises(error) as result:
            asyncio.run(_check_entries(connector, root, read, session=session, metadata_window=1, verify_data=False))
        expected = f"referenced chunk {chunk_ids[-1].hex()} is missing" if error is InconsistentStateError else "Invalid check chunk presence response"
        assert str(result.value) == expected

    requests = connector.request.await_args_list
    assert [call.args for call in requests] == [(Action.CHECK, MAX_ANNOUNCED_OBJECTS), (Action.CHECK, 2)]
    assert [call.kwargs["payload"] for call in requests] == [b"".join(chunk_ids[:MAX_ANNOUNCED_OBJECTS]), b"".join(chunk_ids[MAX_ANNOUNCED_OBJECTS:])]
    assert all(call.kwargs["sub_action"] == CheckSubAction.CONTAINS for call in requests)


@pytest.mark.parametrize(
    ("damage", "normal_error", "deep_error"),
    (
        ("none", None, None),
        ("missing", "referenced chunk", "Object is not in the snapshot catalogue"),
        ("data", None, "Object authentication failed"),
        ("metadata", "Object authentication failed", "Object authentication failed"),
        ("size", None, "chunk sizes total"),
        ("invalid-size", "invalid archived file size", "invalid archived file size"),
        ("oversized", None, None),
        ("low-memory", None, None),
    ),
)
def test_client_check_verifies_encrypted_snapshots(tmp_path: Path, version_environment: dict[str, str], damage: str, normal_error: str | None, deep_error: str | None) -> None:
    if damage == "low-memory":
        (Path(version_environment["P8472BACKUP_CONFIG_DIR"]) / "client.toml").write_text("[common]\nmax_rss = 1\n", encoding="utf-8")
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    set_id, key_id, key = state.backup_sets["first"], state.default_key_id, bytes(KEY_SIZE)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    protected = protect_key(key, state.passphrase, client_id=state.client_id, key_id=key_id)
    repository = facade.init_repository(state.client_id, {set_id: key_id}, backup_set_names={set_id: "first"}, protected_keys={key_id: protected})
    session = WriteSession(key, client_id=state.client_id, key_id=key_id)
    id_key = derive_id_key(key, client_id=state.client_id, key_id=key_id)
    source = b"data"
    chunk, chunk_body = session.encrypt_content(DataContent(COMPRESSION_NONE, len(source), source), id_key)
    size = "unknown" if damage == "invalid-size" else len(source) + int(damage == "size")
    padding = bytes(header.MAX_METADATA_BATCH_BYTES) if damage == "oversized" else b""
    file_entry, file_body = session.encrypt_content(MetaContent({"type": "file", "size": size}, (chunk.object_id,), padding=padding), id_key)
    empty_entry, empty_body = session.encrypt_content(MetaContent({"type": "file", "size": 0}), id_key)
    directory, directory_body = session.encrypt_content(MetaContent({"type": "directory"}, children={b"empty": empty_entry.object_id, b"file": file_entry.object_id}), id_key)
    root, root_body = session.encrypt_content(SnapshotRootContent({"backup_config": {}, "hash": "sha256"}, (directory.object_id,)), id_key)
    records: list[tuple[Object, BinaryIO]] = []
    if damage != "missing":
        if damage == "data":
            chunk_body = chunk_body[:-1] + bytes((chunk_body[-1] ^ 1,))
        records.append((chunk, BytesIO(chunk_body)))
    if damage == "metadata":
        file_body = file_body[:-1] + bytes((file_body[-1] ^ 1,))
    records.extend(((empty_entry, BytesIO(empty_body)), (file_entry, BytesIO(file_body)), (directory, BytesIO(directory_body)), (root, BytesIO(root_body))))

    async def verify() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            with (
                patch.object(SnapshotReader, "open_object", autospec=True, side_effect=SnapshotReader.open_object) as read,
                patch.object(unix_socket, "_read_object_records", wraps=unix_socket._read_object_records) as batches,
            ):
                assert await _run_client(version_environment, "check", "--repository-only") == (0, b"", b"INFO Repository check passed.\n")
                read.assert_not_called()
                batches.assert_not_called()
                normal = await _run_client(version_environment, "check")
                opened_ids = [call.args[1] for call in read.call_args_list]
                assert chunk.object_id not in opened_ids
                assert opened_ids.count(empty_entry.object_id) == 1
                assert opened_ids.count(file_entry.object_id) == (2 if damage == "oversized" else 1)
                if damage == "low-memory":
                    batches.assert_not_called()
                else:
                    batches.assert_called_once()
                    assert batches.call_args.args[1] == empty_entry.object_id + file_entry.object_id
            deep = await _run_client(version_environment, "check", "--verify-data", "--server", "192.0.2.42")
            if damage == "none":
                command = [str(tmp_path / "8472backup-connector"), str(state.client_id)]
                for sub_action, payload, message in (
                    (CheckSubAction.CONTAINS, b"x", "Invalid check object ID batch length"),
                    (CheckSubAction.METADATA_BATCH, file_entry.object_id * (header.MAX_METADATA_BATCH_IDS + 1), "Invalid check metadata batch length"),
                    (CheckSubAction.METADATA_BATCH, chunk.object_id, "Check metadata batch contains a non-metadata object"),
                ):
                    async with ClientConnection.open(command) as connector:
                        await connector.request(Action.CHECK, 32, payload=set_id.bytes + snapshot.snapshot_id.bytes, sub_action=CheckSubAction.START)
                        with pytest.raises(ValueError, match=message):
                            await connector.request(Action.CHECK, 1, payload=payload, sub_action=sub_action)

                original_state = state_path.read_bytes()
                state_path.write_text(replace(state, passphrase=f"{state.passphrase}-incorrect").to_toml(), encoding="utf-8")
                try:
                    assert await _run_client(version_environment, "check", "--repository-only") == (0, b"", b"INFO Repository check passed.\n")
                    status, stdout, stderr = await _run_client(version_environment, "check")
                    assert (status, stdout) == (1, b"")
                    assert b"ERROR Check failed: set=first Could not unlock key domain " in stderr
                finally:
                    state_path.write_bytes(original_state)
        for result, expected, scope in ((normal, normal_error, "metadata"), (deep, deep_error, "metadata and file data")):
            if expected is None:
                assert result == (0, b"", f"INFO Verified {scope} for 1 snapshot across 1 backup set.\n".encode())
            else:
                status, stdout, stderr = result
                assert (status, stdout) == (1, b"")
                assert f"ERROR Check failed: set=first snapshot={snapshot.snapshot_id} ".encode() in stderr
                assert expected.encode() in stderr
                if damage == "missing":
                    assert chunk.object_id.hex().encode() in stderr
                elif damage == "metadata":
                    assert file_entry.object_id.hex().encode() in stderr

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        clock.bounds.return_value = (clock.now.return_value,) * 2
        snapshot = facade.backup(state.client_id, set_id, iter(records), prune="")
        before = {path: sha256(path.read_bytes()).digest() for path in repository.path.rglob("*") if path.is_file()}
        asyncio.run(verify())
        assert before == {path: sha256(path.read_bytes()).digest() for path in repository.path.rglob("*") if path.is_file()}


def test_client_check_limits_verification_per_set_after_checking_the_repository(tmp_path: Path, version_environment: dict[str, str]) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    first, second = state.backup_sets["first"], uuid4()
    state = replace(state, backup_sets={"first": first, "second": second}, backup_set_hashes={"first": ObjectIdHash.SHA256, "second": ObjectIdHash.SHA256})
    state_path.write_text(state.to_toml(), encoding="utf-8")
    config = Path(version_environment["P8472BACKUP_CONFIG_DIR"]) / "client.toml"
    key_id, key = state.default_key_id, bytes(KEY_SIZE)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    protected = protect_key(key, state.passphrase, client_id=state.client_id, key_id=key_id)
    repository = facade.init_repository(state.client_id, {first: key_id, second: key_id}, backup_set_names={first: "first", second: "second"}, protected_keys={key_id: protected})
    session = WriteSession(key, client_id=state.client_id, key_id=key_id)
    id_key = derive_id_key(key, client_id=state.client_id, key_id=key_id)
    root, body = session.encrypt_content(SnapshotRootContent({"backup_config": {}, "hash": "sha256"}), id_key)

    # UUID order differs from commit order, with a tie at the limit of the first set.
    with patch.object(trusted_time, "server_clock", create=True) as clock:
        clock.bounds.side_effect = lambda: (clock.now(),) * 2
        for set_id, day, number in ((first, 1, 9), (first, 2, 8), (first, 2, 7), (first, 3, 6), (first, 4, 5), (second, 1, 12), (second, 4, 11)):
            clock.now.return_value = datetime(2026, 1, day, tzinfo=UTC)
            with patch("p8472backup.server.snapshot_service.uuid4", return_value=UUID(int=number)):
                facade.backup(state.client_id, set_id, iter(((root, BytesIO(body)),)), prune="")

    async def verify() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            assert await _run_client(version_environment, "check") == (0, b"", b"INFO Verified metadata for 7 snapshots across 2 backup sets.\n")
            config.write_text("[check]\nlast_snapshots = 3\n", encoding="utf-8")
            expected = {(first, UUID(int=number)) for number in (5, 6, 8)} | {(second, UUID(int=number)) for number in (11, 12)}
            for args, scope in (((), b"metadata"), (("--verify-data",), b"metadata and file data")):
                opened.reset_mock()
                assert await _run_client(version_environment, "check", *args) == (0, b"", b"INFO Verified " + scope + b" for 5 snapshots across 2 backup sets.\n")
                assert {call.args[1:] for call in opened.call_args_list} == expected

            opened.reset_mock()
            assert await _run_client(version_environment, "check", "--repository-only") == (0, b"", b"INFO Repository check passed.\n")
            opened.assert_not_called()

            command = [str(tmp_path / "8472backup-connector"), str(state.client_id)]
            for invalid in (b"0", b"true", b"["):
                with pytest.raises(ValueError, match="Snapshot check limit must be a positive integer"):
                    await ClientConnection.exchange(Action.CHECK, header.MAX_LIST_BYTES, payload=invalid, sub_action=CheckSubAction.SNAPSHOTS, command=command)

            older_catalogue = repository.snapshot_file(first, UUID(int=9)).with_suffix(".catalog")
            older_catalogue.write_bytes(b"corrupt")
            status, stdout, stderr = await _run_client(version_environment, "check")
            assert (status, stdout) == (1, b"")
            assert f"ERROR Check failed: {older_catalogue.relative_to(repository.path)}:".encode() in stderr
            opened.assert_not_called()

    with patch.object(facade, "check_snapshot", wraps=facade.check_snapshot) as opened:
        asyncio.run(verify())


@pytest.mark.parametrize(
    "payload",
    (
        b"[" * header.MAX_SET_REQUEST_BYTES,
        b"{}",
        b'{"findings":true,"snapshots":[]}',
        rb'{"findings":["\u001b[0m"],"snapshots":[]}',
        b'{"findings":[],"snapshots":[[1,2]]}',
    ),
    ids=("invalid-json", "missing-fields", "invalid-findings", "control-character", "invalid-snapshot-pair"),
)
def test_client_check_rejects_malformed_reports(payload: bytes) -> None:
    with pytest.raises(ValueError, match="Invalid"):
        _read_check_report(payload)


def test_client_check_reports_multiple_repo_findings_and_busy(tmp_path: Path, version_environment: dict[str, str]) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    state = client_state._read_state(state_path)
    set_id, key_id = state.backup_sets["first"], state.default_key_id
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repository = facade.init_repository(state.client_id, {set_id: key_id})
    socket_path = tmp_path / "server.sock"

    async def verify() -> None:
        async with open_unix_socket(socket_path, facade=facade):
            connector = str(tmp_path / "8472backup-connector")
            with pytest.raises(ValueError, match="Checking the repository is not authorized"):
                await ClientConnection.exchange(Action.CHECK, 0, sub_action=CheckSubAction.REPOSITORY, command=[connector])
            with pytest.raises(ValueError, match="Backup repository not found"):
                await ClientConnection.exchange(Action.CHECK, 0, command=[connector, str(uuid4())])
            with RepositoryLock(repository.path):
                assert await _run_client(version_environment, "check") == (1, b"", b"ERROR Check failed: Backup repository is busy; retry later\n")
            status, stdout, stderr = await _run_client(version_environment, "check", "--repository-only")
            assert (status, stdout) == (1, b"")
            assert len(stderr.splitlines()) == len(packs) == 2
            for path in packs:
                assert f"ERROR Check failed: {path.relative_to(repository.path)}: Pack checksum mismatch".encode() in stderr
            with patch.object(header, "MAX_LIST_BYTES", 1):
                assert await _run_client(version_environment, "check") == (1, b"", b"ERROR Check failed: Repository check report exceeds the maximum response size\n")
        async with open_unix_socket(socket_path):
            assert await _run_client(version_environment, "check") == (1, b"", b"ERROR Check failed: storage.storage_root is not configured on the server\n")

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        clock.bounds.return_value = (clock.now.return_value,) * 2
        for marker in (b"a", b"b"):
            facade.backup(state.client_id, set_id, iter(((Object(TYPE_SNAPSHOT, marker * 32, 1), BytesIO(marker)),)), prune="")
        packs = sorted((repository.packs_root / str(key_id)).glob("*.pack"))
        for path in packs:
            data = path.read_bytes()
            path.write_bytes(data[:-1] + bytes((data[-1] ^ 1,)))
        asyncio.run(verify())


def test_version_requests_generate_new_ids(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("PATH", connector_environment["PATH"])
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    caplog.set_level(logging.INFO, logger="p8472backup")
    command = [str(tmp_path / "8472backup-connector")]

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock"):
            assert await client_main._server_version(command) == server_main.VERSION
            assert await client_main._server_version(command) == server_main.VERSION

    with patch.object(connection, "randbits", side_effect=(42, 2**32 - 1)):
        asyncio.run(check())

    assert caplog.messages == [f"Unix socket request protocol_version={header.PROTOCOL_VERSION} action=VERSION request_id={request_id}" for request_id in (42, 2**32 - 1)]


def test_exchange_uses_error_status_regardless_of_action(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    error = b"Server version temporarily unavailable"

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await FrameHeader.read_from(reader)
        response = replace(request, sub_action=ERROR_SUB_ACTION, payload_length=len(error))
        writer.write(response.to_bytes() + error)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def check() -> None:
        async with await asyncio.start_unix_server(respond, path=tmp_path / "server.sock"):
            command = [str(tmp_path / "8472backup-connector")]
            with pytest.raises(ValueError, match=error.decode()):
                await ClientConnection.exchange(Action.VERSION, 1, command=command)

    asyncio.run(check())


def test_client_reports_unavailable_server_once(tmp_path: Path, version_environment: dict[str, str]) -> None:
    status, stdout, stderr = asyncio.run(_run_client(version_environment, "server-version"))

    assert status == 1
    assert stdout == b""
    assert stderr == f"ERROR Connector stopped: Backup server is not listening on {tmp_path / 'server.sock'}. Check that 8472backupd is running.\n".encode()


@pytest.fixture
def init_environment(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    config = tmp_path / "config"
    config.mkdir()
    for name in ("first", "second"):
        (config / f"{name}.toml").write_text('[common]\npaths = ["/source"]\n', encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    host_key = tmp_path / "client-host.pub"
    host_key.write_bytes(_ed25519_key(b"\x42" * 32) + b"\n")
    return connector_environment | {
        "HOME": str(home),
        "P8472BACKUP_CONFIG_DIR": str(config),
        "TEST_STATE_ROOT": str(tmp_path / "8472backup" / "state"),
        "TEST_CLIENT_HOST_KEY": str(host_key),
    }


def _ed25519_key(public_bytes: bytes) -> bytes:
    return b"ssh-ed25519 " + b64encode(pack("!I", 11) + b"ssh-ed25519" + pack("!I", len(public_bytes)) + public_bytes)


@pytest.fixture
def prepared_init_environment(tmp_path: Path, init_environment: dict[str, str]) -> dict[str, str]:
    keygen = which("ssh-keygen")
    if keygen is None:
        pytest.skip("OpenSSH keygen is unavailable")
    (tmp_path / "ssh-keygen").symlink_to(keygen)
    client_id = str(uuid4())
    ssh = tmp_path / "ssh"
    ssh.write_text(
        f"""#!{sys.executable}
import os
import sys

assert "StrictHostKeyChecking=yes" in sys.argv
assert sys.argv[-1] == "8472backup-connector"
if "PreferredAuthentications=none" in sys.argv:
    print("debug1: SSH2_MSG_SERVICE_ACCEPT received", file=sys.stderr)
    sys.exit(255)
os.execv({str(tmp_path / "8472backup-connector")!r}, ["8472backup-connector", {client_id!r}])
""",
        encoding="utf-8",
    )
    ssh.chmod(0o700)
    return init_environment | {"P8472BACKUP_CLIENT_ID": client_id}


async def _run_init(env: dict[str, str], *, skip_ssh: bool = False, ssh_config: Path | None = None, path: Path | str | None = None, cwd: Path | None = None, client_id: UUID | None = None) -> tuple[int, bytes, bytes]:
    args = ["init", "127.0.0.1"]
    if path is not None:
        args.extend(("--path", str(path)))
    if client_id is not None:
        args.extend(("--uuid", str(client_id)))
    if skip_ssh:
        args.append("--skip-ssh")
        input_data = b"Y\n"
    elif ssh_config is not None:
        input_data = f"c\n{ssh_config}\nYES\nY\n".encode()
    elif path is not None:
        input_data = b"YES\ny\n"
    else:
        input_data = b"m\nYES\ny\n"
    status, stdout, stderr = await _run_client(env, *args, input_data=b"Y\n" + input_data, cwd=cwd)
    user_notice, prompt, stdout = stdout.partition(b"Continue? [y/N] ")
    assert user_notice.startswith(b"\nYou are initializing 8472backup as local user ") and prompt
    return status, stdout, stderr


async def _run_client(env: dict[str, str], *args: str, input_data: bytes = b"", cwd: Path | None = None) -> tuple[int, bytes, bytes]:
    entry = (
        "import os; from pathlib import Path; from p8472backup.client import main, ssh, state; "
        "state.client_state_directory = lambda: Path(os.environ['TEST_STATE_ROOT']); "
        "ssh._LOCAL_HOST_PUBLIC_KEY = Path(os.environ['TEST_CLIENT_HOST_KEY']); main.main()"
    )
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", entry, *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env, cwd=cwd)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(input_data), timeout=15)
        return await process.wait(), stdout, stderr
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()


def _assert_committed_snapshot(result: tuple[int, bytes, bytes], name: str) -> UUID:
    status, stdout, stderr = result
    assert (status, stdout) == (0, b"")
    match = re.fullmatch(rf"INFO Committed snapshot ([0-9a-f-]{{36}}) for backup set {re.escape(repr(name))}\.\n", stderr.decode())
    assert match is not None, stderr
    return UUID(match[1])


def _check_repository(state_root: Path, storage: Path) -> bytes:
    (path,) = state_root.glob("*.toml")
    data = path.read_bytes()
    state = tomllib.loads(data.decode())
    repository = storage / state["client"]["client_id"]
    metadata = json.loads((repository / "repository.json").read_text(encoding="utf-8"))
    assert state["server"]["mode"] == "push"
    assert "mode" not in metadata
    default_key = state["client"]["default_key_id"]
    assert (repository / "data" / "packs" / default_key).is_dir()
    assert (repository / "data" / "index" / default_key).is_file()
    for name, entry in state["backup_sets"].items():
        assert metadata["backup_sets"][entry["id"]]["key_id"] == entry["key_id"]
        assert metadata["backup_sets"][entry["id"]]["name"] == name
        assert (repository / "snapshots" / entry["id"]).is_dir()
    return data


def test_prepared_init_creates_repository_and_rejects_retry(tmp_path: Path, prepared_init_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    path = tmp_path / "server.sock"
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    (tmp_path / "server.toml").write_text('[storage]\nstorage_root = "storage"\nstate_directory = "server-state"\n[socket]\nsocket_path = "server.sock"\n', encoding="utf-8")
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)

    async def refresh() -> None:
        await asyncio.Future[None]()

    clock.run.side_effect = refresh
    monkeypatch.setattr(server_main, "TrustedTime", Mock(return_value=clock))

    async def check() -> None:
        daemon = asyncio.create_task(server_main._run_server())
        try:
            async with asyncio.timeout(3):
                while not path.is_socket():
                    if daemon.done():
                        daemon.result()
                        raise RuntimeError("Server stopped before listening")
                    await asyncio.sleep(0.01)
            state_root = Path(prepared_init_environment["TEST_STATE_ROOT"])
            status, stdout, stderr = await _run_init(prepared_init_environment, skip_ssh=True)
            assert (status, stderr) == (0, b"")
            assert stdout.startswith(f"\nBack up the contents of {state_root} regularly.".encode())
            assert stdout.endswith(b"needed for recovery.\n\nHave you backed up the client state? [Y] \n")
            original = _check_repository(state_root, storage)
            assert (tmp_path / "server-state" / "recovery").is_dir()
            (state_path,) = state_root.glob("*.toml")
            assert await _run_init(prepared_init_environment, skip_ssh=True) == (1, b"", f"ERROR Init failed: Client state already exists: {state_path}\n".encode())
            assert _check_repository(state_root, storage) == original
        finally:
            daemon.cancel()
            with suppress(asyncio.CancelledError):
                await daemon

    asyncio.run(check())


def test_init_retries_after_losing_repository_confirmation(tmp_path: Path, prepared_init_environment: dict[str, str]) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    facade = ServerFacade(storage, server_fqdn="backup.example.net")
    state_root = Path(prepared_init_environment["TEST_STATE_ROOT"])
    register = unix_socket._init_repository

    def register_without_reply(facade: ServerFacade, payload: bytes, authenticated_id: UUID) -> bytes:
        assert register(facade, payload, authenticated_id) == b""
        raise ConnectionResetError("Registration confirmation lost")

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            with patch.object(unix_socket, "_init_repository", register_without_reply):
                status, stdout, stderr = await _run_init(prepared_init_environment, skip_ssh=True)
            assert (status, stdout) == (1, b"")
            assert stderr.startswith(b"ERROR Init failed:")
            (pending,) = state_root.glob("*.toml.pending")
            assert pending.stat().st_mode & 0o777 == 0o600
            assert not tuple(state_root.glob("*.toml"))
            original = pending.read_bytes()
            state = tomllib.loads(original.decode())
            client_id = state["client"]["client_id"]
            key_id = state["client"]["default_key_id"]
            metadata = storage / client_id / "repository.json"
            original_metadata = metadata.read_bytes()
            key_file = storage / client_id / "keys" / f"{key_id}.json"
            original_key = key_file.read_bytes()
            assert key_file.parent.stat().st_mode & 0o777 == 0o700
            assert key_file.stat().st_mode & 0o777 == 0o600
            repo = storage / client_id
            recovery_id = json.loads((repo / ".metadata-recovery").read_bytes())["id"]
            recovery_key = metadata_recovery.server_state_directory() / "recovery" / client_id / recovery_id / key_file.relative_to(repo)
            assert recovery_key.read_bytes() == original_key
            assert json.loads(recovery_key.with_suffix(".sha256").read_bytes()) == {"sha256": sha256(original_key).hexdigest()}
            assert recovery_key.parent.stat().st_mode & 0o777 == 0o700
            assert recovery_key.stat().st_mode & 0o777 == 0o600

            assert (await _run_init(prepared_init_environment, skip_ssh=True))[0] == 0
            assert not pending.exists()
            assert _check_repository(state_root, storage) == original
            assert metadata.read_bytes() == original_metadata
            assert key_file.read_bytes() == original_key
            assert recovery_key.read_bytes() == original_key
            protected_key = ProtectedKey.from_record(json.loads(recovery_key.read_bytes()))
            passphrase = state["key_domains"][key_id]["passphrase"]
            assert len(unprotect_key(protected_key, passphrase, client_id=UUID(client_id), key_id=UUID(key_id))) == KEY_SIZE

    asyncio.run(check())


def test_bare_init_is_denied_on_the_socket(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", connector_environment["PYTHONPATH"])
    storage = tmp_path / "storage"
    storage.mkdir()
    facade = ServerFacade(storage, server_fqdn="backup.example.net")

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            with pytest.raises(ValueError, match="Repository initialization is not authorized on this connection"):
                await ClientConnection.exchange(Action.INIT, header.MAX_ERROR_BYTES, payload=b"{}", sub_action=header.InitSubAction.REGISTER, command=[str(tmp_path / "8472backup-connector")])
            assert not tuple(storage.iterdir())

    asyncio.run(check())


def test_init_rejects_a_protected_key_for_an_unregistered_domain(tmp_path: Path) -> None:
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    client_id = uuid4()
    record = ProtectedKey(bytes(16), bytes(12), bytes(48)).to_record()
    request = {
        "client_id": str(client_id),
        "backup_sets": {str(uuid4()): {"name": "first", "key_id": str(uuid4())}},
        "protected_keys": {str(uuid4()): record},
    }

    assert unix_socket._init_repository(facade, json.dumps(request).encode(), client_id) == b"Repository initialization failed"
    assert not tuple(tmp_path.iterdir())


def test_independent_key_domains_are_registered_reused_and_restored(tmp_path: Path, prepared_init_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    facade = ServerFacade(storage, server_fqdn="backup.example.net")
    environment = prepared_init_environment
    config = Path(environment["P8472BACKUP_CONFIG_DIR"])
    source = tmp_path / "source.txt"
    source.write_bytes(b"same data in every set")
    for name in ("first", "second", "shared", "default", "independent"):
        (config / f"{name}.toml").write_text('[common]\npaths = ["../source.txt"]\n')
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    monkeypatch.setenv("PYTHONPATH", environment["PYTHONPATH"])
    state_root = Path(environment["TEST_STATE_ROOT"])
    output = tmp_path / "output"
    output.mkdir()

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            assert await _run_client(environment, "init", "127.0.0.1", "--skip-ssh", "--unattended", "--sets", "first,second") == (0, b"", b"")
            (state_path,) = state_root.glob("*.toml")
            state = client_state._read_state(state_path)
            second = state.backup_set_keys["second"]
            assert second != state.default_key_id
            assert await _run_client(environment, "add-set", "shared", f"--key-domain={second}") == (0, b"", b"INFO Registered backup set 'shared'.\n")
            assert await _run_client(environment, "add-set", "default") == (0, b"", b"INFO Registered backup set 'default'.\n")

            arguments = ("add-set", "independent", "--new-key-domain")
            with patch.object(RepositoryService, "_write_metadata", side_effect=OSError("interrupted publication")):
                status, _, _ = await _run_client(environment, *arguments)
            assert status == 1
            pending = client_state._read_state(state_path).pending_backup_sets["independent"]
            primary_key = storage / str(state.client_id) / "keys" / f"{pending.key_id}.json"
            original_key = primary_key.read_bytes()
            register = unix_socket._add_set

            def register_without_reply(facade: ServerFacade, payload: bytes, authenticated_id: UUID) -> tuple[int, bytes]:
                assert register(facade, payload, authenticated_id)[0] == 0
                raise ConnectionResetError("Registration confirmation lost")

            with patch.object(unix_socket, "_add_set", register_without_reply):
                status, _, _ = await _run_client(environment, *arguments)
            assert status == 1
            assert client_state._read_state(state_path).pending_backup_sets["independent"] == pending
            assert await _run_client(environment, *arguments) == (0, b"", b"INFO Registered backup set 'independent'.\n")
            assert primary_key.read_bytes() == original_key
            (recovery_key,) = (tmp_path / "recovery-state").glob(f"recovery/*/*/keys/{pending.key_id}.json")
            assert recovery_key.read_bytes() == original_key

            state = client_state._read_state(state_path)
            assert state.key_id_for_set(state.backup_sets["shared"]) == second
            assert state.key_id_for_set(state.backup_sets["default"]) == state.default_key_id
            assert state.key_id_for_set(state.backup_sets["independent"]) == pending.key_id
            assert state.backup_sets["independent"] == pending.set_id
            assert not state.pending_backup_sets
            for name in ("first", "independent"):
                _assert_committed_snapshot(await _run_client(environment, "backup", name), name)
            assert await _run_client(environment, "check", "--verify-data") == (0, b"", b"INFO Verified metadata and file data for 2 snapshots across 2 backup sets.\n")
            assert await _run_client(environment, "recover", str(source), "--set", "independent", cwd=output) == (0, b"", b"")
            assert (output / source.relative_to("/")).read_bytes() == source.read_bytes()

            fuse_asyncio = SimpleNamespace()
            fuse = SimpleNamespace(Operations=object, ROOT_INODE=1, EntryAttributes=SimpleNamespace, asyncio=fuse_asyncio)
            monkeypatch.setitem(sys.modules, "pyfuse3", fuse)
            monkeypatch.setitem(sys.modules, "pyfuse3.asyncio", fuse_asyncio)
            mount = import_module("p8472backup.client.mount_operations")
            command = [str(tmp_path / "8472backup-connector"), str(state.client_id)]
            published = {entry.backup_set_id: entry.snapshots[0].snapshot_id for entry in facade.list(state.client_id).backup_sets if entry.snapshots}
            async with ClientConnection.open(command) as connection:
                listing = await connection.request(Action.MOUNT, header.MAX_LIST_BYTES, sub_action=header.MountSubAction.LIST)
                tree = mount._mount_tree(listing, name=None, snapshot_id=None)
                operations = mount._MountOperations(tree, connection, state, 0)
                first = state.backup_sets["first"]
                with patch.object(SnapshotReader, "get_protected_key", side_effect=ServerBusyError), pytest.raises(ServerBusyError):
                    await operations._root((first, published[first]))
                for name in ("first", "independent", "first"):
                    set_id = state.backup_sets[name]
                    root, _ = await operations._root((set_id, published[set_id]))
                    assert len(root.metadata_ids) == 1
                independent = state.backup_sets["independent"]
                with patch.object(BackupOperations, "unlock_key", side_effect=asyncio.IncompleteReadError(b"", 1)), pytest.raises(OSError, match="could not retrieve the key"):
                    await operations._root((independent, published[independent]))
                with pytest.raises(OSError, match="connection is closed"):
                    await operations._root((first, published[first]))

        assert await _run_client(environment | {"PATH": ""}, "list-state", "--server", "127.0.0.1") == (
            0,
            (
                f"Server: {state.fqdn or state.ip}\nClient UUID: {state.client_id}\nDefault key domain: {state.default_key_id}\nRepository status: active\n\n"
                "SET          SET UUID                              KEY DOMAIN UUID                       STATUS\n"
                + "".join(f"{name:<11}  {set_id}  {state.key_id_for_set(set_id)}  active\n" for name, set_id in sorted(state.backup_sets.items()))
            ).encode(),
            b"",
        )

    asyncio.run(check())


def test_add_set_retries_after_losing_confirmation(tmp_path: Path, prepared_init_environment: dict[str, str]) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    facade = ServerFacade(storage, server_fqdn="backup.example.net")
    state_root = Path(prepared_init_environment["TEST_STATE_ROOT"])
    register = unix_socket._add_set

    def register_without_reply(facade: ServerFacade, payload: bytes, authenticated_id: UUID) -> tuple[int, bytes]:
        assert register(facade, payload, authenticated_id)[0] == 0
        raise ConnectionResetError("Registration confirmation lost")

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            assert (await _run_client(prepared_init_environment, "init", "127.0.0.1", "--sets", "first", "--unattended")) == (0, b"", b"")
            (state_path,) = state_root.glob("*.toml")
            original = state_path.read_bytes()
            client_id = tomllib.loads(original.decode())["client"]["client_id"]
            metadata = storage / client_id / "repository.json"

            assert await _run_client(prepared_init_environment, "add-set", "missing") == (1, b"", b"ERROR Add-set failed: Unknown backup set: missing\n")
            with patch.object(unix_socket, "_add_set", register_without_reply):
                status, stdout, stderr = await _run_client(prepared_init_environment, "add-set", "second", "--hash", "sha256")
            assert (status, stdout) == (1, b"")
            assert stderr == b"ERROR Add-set failed: 0 bytes read on a total of 18 expected bytes\n"
            pending = tomllib.loads(state_path.read_text(encoding="utf-8"))
            assert pending == tomllib.loads(original.decode()) | {"pending_backup_sets": {"second": {"hash": "sha256", "key_id": pending["client"]["default_key_id"]}}}
            committed = metadata.read_bytes()
            (second_id,) = (set_id for set_id, entry in json.loads(committed)["backup_sets"].items() if entry["name"] == "second")

            status, stdout, stderr = await _run_client(prepared_init_environment, "add-set", "second")
            assert (status, stdout) == (1, b"")
            assert b"does not match the pending registration" in stderr
            assert await _run_client(prepared_init_environment, "add-set", "second", "--hash", "sha256") == (0, b"", b"INFO Registered backup set 'second'.\n")
            assert metadata.read_bytes() == committed
            saved = tomllib.loads(_check_repository(state_root, storage).decode())
            assert saved["backup_sets"]["first"]["hash"] == "blake3"
            assert saved["backup_sets"]["second"] == {"id": second_id, "key_id": saved["client"]["default_key_id"], "hash": "sha256"}
            assert "pending_backup_sets" not in saved
            assert saved["key_domains"] == tomllib.loads(original.decode())["key_domains"]

        final_state = state_path.read_bytes()
        assert await _run_client(prepared_init_environment, "add-set", "second") == (0, b"", b"INFO Backup set 'second' is already registered.\n")
        status, stdout, stderr = await _run_client(prepared_init_environment, "add-set", "second", "--hash", "blake3")
        assert (status, stdout) == (1, b"")
        assert b"Cannot change the object ID hash" in stderr
        assert state_path.read_bytes() == final_state

    asyncio.run(check())


@pytest.mark.parametrize("quiet", (False, True))
def test_named_backup_registers_a_configured_set(tmp_path: Path, prepared_init_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, quiet: bool) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    facade = ServerFacade(storage, server_fqdn="backup.example.net")
    config = Path(prepared_init_environment["P8472BACKUP_CONFIG_DIR"])
    config_contents = '[common]\npaths = ["../source.txt"]\n'
    (tmp_path / "source.txt").write_text("backup contents", encoding="utf-8")
    (config / "first.toml").write_text(config_contents, encoding="utf-8")
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    options = ("--quiet",) if quiet else ()

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            assert await _run_client(prepared_init_environment, "init", "127.0.0.1", "--sets", "first", "--unattended") == (0, b"", b"")
            (state_path,) = Path(prepared_init_environment["TEST_STATE_ROOT"]).glob("*.toml")
            original = state_path.read_bytes()
            (config / "second.toml").write_text(config_contents, encoding="utf-8")
            _assert_committed_snapshot(await _run_client(prepared_init_environment, "backup"), "first")
            assert await _run_client(prepared_init_environment, "backup", "missing", *options) == (1, b"", b"ERROR Backup failed: Unknown backup set: missing\n")
            assert state_path.read_bytes() == original

            status, stdout, stderr = await _run_client(prepared_init_environment, "backup", "second", *options)
            state = client_state._read_state(state_path)
            set_id = state.backup_sets["second"]
            assert state.key_id_for_set(set_id) == state.default_key_id
            assert state.backup_set_hashes["second"] == ObjectIdHash.BLAKE3
            cache_dir = Path(prepared_init_environment["HOME"]) / ".cache" / "8472backup"
            assert sorted(path.name for path in cache_dir.iterdir()) == sorted(f"files-v1-{state.client_id}-{identifier}-{state.default_key_id}-blake3.sqlite3" for identifier in state.backup_sets.values())
            (backup_set,) = (entry for entry in facade.list(state.client_id).backup_sets if entry.name == "second")
            (published,) = backup_set.snapshots
            if quiet:
                assert (status, stdout, stderr) == (0, b"", b"")
            else:
                registration = b"INFO Registered backup set 'second'.\n"
                assert stderr.startswith(registration)
                assert _assert_committed_snapshot((status, stdout, stderr.removeprefix(registration)), "second") == published.snapshot_id

            cache_file = cache_dir / f"files-v1-{state.client_id}-{set_id}-{state.default_key_id}-blake3.sqlite3"
            cache_inode = cache_file.stat().st_ino
            _assert_committed_snapshot(await _run_client(prepared_init_environment, "backup", "second", "--files-cache=disabled"), "second")
            assert cache_file.stat().st_ino == cache_inode
            assert client_state._read_state(state_path) == state
            assert await _run_client(prepared_init_environment, "remove-set", "second") == (0, b"", b"INFO Backup set 'second' marked for deletion.\n")
            assert await _run_client(prepared_init_environment, "backup", "second", *options) == (1, b"", b"ERROR Backup failed: Unknown active backup set: second\n")

    asyncio.run(check())


@pytest.mark.parametrize("conflict", (False, True))
def test_add_set_registers_for_authenticated_ssh_client(tmp_path: Path, version_environment: dict[str, str], caplog: pytest.LogCaptureFixture, conflict: bool) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    facade = ServerFacade(storage, server_fqdn="backup.example.net")
    state_root = Path(version_environment["TEST_STATE_ROOT"])
    (state_path,) = state_root.glob("*.toml")
    original = state_path.read_bytes()
    state = tomllib.loads(original.decode())
    client_id = UUID(state["client"]["client_id"])
    first = UUID(state["backup_sets"]["first"]["id"])
    key_id = UUID(state["client"]["default_key_id"])
    facade.init_repository(client_id, {first: key_id}, backup_set_names={first: "first"}, protected_keys={key_id: ProtectedKey(bytes(16), bytes(12), bytes(48))})
    if conflict:
        facade.add_backup_set(client_id, uuid4(), uuid4(), name="second")
    metadata = storage / str(client_id) / "repository.json"
    committed = metadata.read_bytes()
    caplog.set_level(logging.INFO, logger="p8472backup")

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            result = await _run_client(version_environment, "add-set", "second", "--server", "192.0.2.42")
        if conflict:
            assert result == (1, b"", b"ERROR Add-set failed: Backup set name conflicts with the existing registration\n")
            saved = tomllib.loads(original.decode())
            expected = saved | {"pending_backup_sets": {"second": {"hash": "blake3", "key_id": saved["client"]["default_key_id"]}}}
            assert tomllib.loads(state_path.read_text(encoding="utf-8")) == expected
            assert metadata.read_bytes() == committed
        else:
            assert result == (0, b"", b"INFO Registered backup set 'second'.\n")
            saved = tomllib.loads(_check_repository(state_root, storage).decode())
            assert set(saved["backup_sets"]) == {"first", "second"}
            assert saved["backup_sets"]["second"]["hash"] == "blake3"
            assert any(message.startswith(f"Backup set registered client_id={client_id} backup_set_id=") for message in caplog.messages)

    asyncio.run(check())
    assert any("action=ADD_SET" in message and "client_ip=192.0.2.5" in message for message in caplog.messages)


@pytest.mark.parametrize("known_locally", (True, False))
def test_remove_set_marks_only_existing_client_entry(tmp_path: Path, version_environment: dict[str, str], known_locally: bool) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    facade = ServerFacade(storage, server_fqdn="backup.example.net")
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    original = state_path.read_bytes()
    state = tomllib.loads(original.decode())
    client_id = UUID(state["client"]["client_id"])
    first = UUID(state["backup_sets"]["first"]["id"])
    key_id = UUID(state["client"]["default_key_id"])
    facade.init_repository(client_id, {first: key_id}, backup_set_names={first: "first"}, protected_keys={key_id: ProtectedKey(bytes(16), bytes(12), bytes(48))})
    name = "first" if known_locally else "second"
    set_id = first
    config = Path(version_environment["P8472BACKUP_CONFIG_DIR"]) / f"{name}.toml"
    config_bytes = config.read_bytes()
    if not known_locally:
        set_id = uuid4()
        facade.add_backup_set(client_id, set_id, key_id, name=name)
        config.unlink()
    metadata = storage / str(client_id) / "repository.json"

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            if known_locally:
                with RepositoryLock(metadata.parent):
                    assert await _run_client(version_environment, "remove-set", name) == (1, b"", b"ERROR Remove-set failed: Backup set removal failed\n")
                assert state_path.read_bytes() == original

            result = await _run_client(version_environment, "remove-set", name, "--server", "192.0.2.42")
            assert json.loads(metadata.read_bytes())["backup_sets"][str(set_id)]["deleted"] is True
            deleted_error = f"ERROR Add-set failed: Backup set {name!r} was deleted. Choose a different name.\n".encode()
            if known_locally:
                assert result == (0, b"", f"INFO Backup set {name!r} marked for deletion.\n".encode())
                state["backup_sets"][name]["deleted"] = True
                assert tomllib.loads(state_path.read_text(encoding="utf-8")) == state
                assert state_path.stat().st_mode & 0o777 == 0o600
                assert config.read_bytes() == config_bytes
                assert await _run_client(version_environment, "add-set", name) == (1, b"", deleted_error)
            else:
                warning = f"WARNING Backup set {name!r} was marked as deleted on the server. It is missing from the local client state.\n".encode()
                assert result == (0, b"", warning)
                assert state_path.read_bytes() == original
                assert not config.exists()
                config.write_bytes(config_bytes)
                assert await _run_client(version_environment, "add-set", name) == (1, b"", b"ERROR Add-set failed: Backup set name conflicts with the existing registration\n")

            RepositoryService().maintain_repository(storage, client_id, protection_duration=timedelta(days=7), compact_threshold_percent=25)
            assert str(set_id) not in json.loads(metadata.read_bytes())["backup_sets"]
            state_after_removal = state_path.read_bytes()
            repeated = await _run_client(version_environment, "remove-set", name)
            assert state_path.read_bytes() == state_after_removal
            if known_locally:
                assert repeated == (0, b"", f"INFO Backup set {name!r} marked for deletion.\n".encode())
                assert await _run_client(version_environment, "add-set", name) == (1, b"", deleted_error)
            else:
                assert repeated == (1, b"", b"ERROR Remove-set failed: Backup set not found on the server\n")
                assert await _run_client(version_environment, "add-set", name) == (0, b"", f"INFO Registered backup set {name!r}.\n".encode())
                saved = tomllib.loads(state_path.read_text(encoding="utf-8"))
                assert saved["backup_sets"][name]["id"] != str(set_id)
                assert saved["key_domains"] == state["key_domains"]

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        instant = datetime(2026, 1, 1, tzinfo=UTC)
        clock.now.return_value = instant
        clock.bounds.return_value = instant, instant
        asyncio.run(check())


@pytest.mark.parametrize("reuse_name", (False, True), ids=("removed", "name-reused"))
def test_remove_set_retries_the_original_uuid_after_a_lost_reply(tmp_path: Path, version_environment: dict[str, str], reuse_name: bool) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    original = state_path.read_bytes()
    state = client_state._read_state(state_path)
    set_id = state.backup_sets["first"]
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(state.client_id, {set_id: state.default_key_id}, backup_set_names={set_id: "first"})
    replacement_id = uuid4()
    reply = unix_socket._reply

    async def drop_confirmation(writer: asyncio.StreamWriter, request: FrameHeader, sub_action: int, payload: bytes) -> None:
        if request.action == Action.REMOVE_SET:
            assert (sub_action, payload) == (header.NO_SUB_ACTION, set_id.bytes)
            return
        await reply(writer, request, sub_action, payload)

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            with patch.object(unix_socket, "_reply", drop_confirmation):
                status, _, _ = await _run_client(version_environment, "remove-set", "first")
            assert status == 1
            assert state_path.read_bytes() == original
            assert RepositoryService.find_by_client_id(tmp_path, state.client_id).backup_sets[set_id].deleted

            assert RepositoryService().maintain_repository(tmp_path, state.client_id, protection_duration=timedelta(days=7), compact_threshold_percent=25)
            assert set_id not in RepositoryService.find_by_client_id(tmp_path, state.client_id).backup_sets
            if reuse_name:
                facade.add_backup_set(state.client_id, replacement_id, state.default_key_id, name="first")

            result = await _run_client(version_environment, "remove-set", "first")
            if reuse_name:
                assert not RepositoryService.find_by_client_id(tmp_path, state.client_id).backup_sets[replacement_id].deleted
            assert result == (0, b"", b"INFO Backup set 'first' marked for deletion.\n")
            assert client_state._read_state(state_path) == replace(state, deleted_backup_sets=frozenset({"first"}))

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        instant = datetime(2026, 1, 1, tzinfo=UTC)
        clock.now.return_value = instant
        clock.bounds.return_value = instant, instant
        asyncio.run(check())


def test_remove_snapshot_removes_only_the_selected_unprotected_snapshot(tmp_path: Path, version_environment: dict[str, str], caplog: pytest.LogCaptureFixture) -> None:
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    original = state_path.read_bytes()
    state = client_state._read_state(state_path)
    first, second = state.backup_sets["first"], uuid4()
    foreign_client, foreign_set = uuid4(), uuid4()
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repo = facade.init_repository(state.client_id, dict.fromkeys((first, second), state.default_key_id), backup_set_names={first: "first", second: "second"})
    facade.init_repository(foreign_client, {foreign_set: uuid4()})
    caplog.set_level(logging.INFO, logger="p8472backup")
    root = Object(TYPE_SNAPSHOT, b"r" * 32, 1)

    def published() -> set[UUID]:
        return {entry.snapshot_id for backup_set in facade.list(state.client_id).backup_sets for entry in backup_set.snapshots}

    async def check() -> None:
        socket_path = tmp_path / "server.sock"
        request = ("remove-snapshot", str(target.snapshot_id))
        missing = (1, b"", b"ERROR Remove-snapshot failed: Snapshot not found on the server\n")
        async with open_unix_socket(socket_path, facade=facade):
            connector = str(tmp_path / "8472backup-connector")
            with pytest.raises(ValueError, match="Removing a snapshot is not authorized"):
                await ClientConnection.exchange(Action.REMOVE_SNAPSHOT, 0, payload=target.snapshot_id.bytes, command=[connector])
            with pytest.raises(asyncio.IncompleteReadError):
                await ClientConnection.exchange(Action.REMOVE_SNAPSHOT, 0, command=[connector, str(state.client_id)])
            assert await _run_client(version_environment, "remove-snapshot", str(foreign.snapshot_id)) == missing
            with RepositoryLock(repo.path):
                assert await _run_client(version_environment, *request) == (1, b"", b"ERROR Remove-snapshot failed: Backup repository is busy; retry later\n")
            with patch.object(clock, "bounds", side_effect=TrustedTimeError("Trusted time expired")):
                assert await _run_client(version_environment, *request) == (1, b"", b"ERROR Remove-snapshot failed: Trusted server time is unavailable\n")

            clock.now.return_value = target.protected_until
            deadline = target.protected_until.isoformat()
            assert await _run_client(version_environment, *request) == (1, b"", f"ERROR Remove-snapshot failed: Snapshot is protected through {deadline}\n".encode())
            assert published() == {old.snapshot_id, target.snapshot_id, other.snapshot_id}

            clock.now.return_value += timedelta(microseconds=1)
            assert await _run_client(version_environment, "prune", "--dry-run", "--set", "first") == (
                0,
                f"{old.snapshot_id}\n".encode(),
                b"INFO Dry run for 'first': 1 snapshot would be removed.\n",
            )
            retained_metadata = repo.snapshot_file(first, old.snapshot_id)
            catalogue = retained_metadata.with_suffix(".catalog")
            catalogue_contents = catalogue.read_bytes()
            catalogue.unlink()
            try:
                assert await _run_client(version_environment, *request) == (1, b"", b"ERROR Remove-snapshot failed: Snapshot removal failed\n")
            finally:
                catalogue.write_bytes(catalogue_contents)
            assert published() == {old.snapshot_id, target.snapshot_id, other.snapshot_id}
            packs = set(repo.packs_root.rglob("*.pack"))
            assert packs
            assert await _run_client(version_environment, *request, "--server", "192.0.2.42") == (0, b"", f"INFO Removed snapshot {target.snapshot_id}.\n".encode())
            assert published() == {old.snapshot_id, other.snapshot_id}
            assert set(repo.packs_root.rglob("*.pack")) == packs
            assert (repo.path / ".compaction-pending").is_file()
            assert facade.list(foreign_client).backup_sets[0].snapshots[0].snapshot_id == foreign.snapshot_id
            assert await _run_client(version_environment, *request) == missing

        async with open_unix_socket(socket_path):
            assert await _run_client(version_environment, *request) == (1, b"", b"ERROR Remove-snapshot failed: storage.storage_root is not configured on the server\n")
        empty_storage = tmp_path / "empty-storage"
        empty_storage.mkdir()
        async with open_unix_socket(socket_path, facade=ServerFacade(empty_storage, server_fqdn="backup.example.net")):
            assert await _run_client(version_environment, *request) == (1, b"", b"ERROR Remove-snapshot failed: Backup repository or snapshot metadata not found on the server\n")

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        clock.bounds.side_effect = lambda: (clock.now(),) * 2
        old = facade.backup(state.client_id, first, iter(((root, BytesIO(b"r")),)), prune="1d")
        other = facade.backup(state.client_id, second, iter(((root, BytesIO(b"r")),)), prune="")
        foreign = facade.backup(foreign_client, foreign_set, iter(((root, BytesIO(b"r")),)), prune="")
        clock.now.return_value += timedelta(days=1)
        target = facade.backup(state.client_id, first, iter(((root, BytesIO(b"r")),)), prune="1d")
        asyncio.run(check())

    assert state_path.read_bytes() == original
    assert f"Remove-snapshot completed client_id={state.client_id} snapshot_id={target.snapshot_id}" in caplog.messages


def test_remove_repo_marks_state_after_server_confirmation(tmp_path: Path, version_environment: dict[str, str], caplog: pytest.LogCaptureFixture) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    facade = ServerFacade(storage, server_fqdn="backup.example.net")
    (state_path,) = Path(version_environment["TEST_STATE_ROOT"]).glob("*.toml")
    saved = client_state._read_state(state_path)
    second = uuid4()
    state_path.write_text(
        replace(saved, backup_sets={**saved.backup_sets, "second": second}, backup_set_hashes={**saved.backup_set_hashes, "second": ObjectIdHash.BLAKE3}).to_toml(),
        encoding="utf-8",
    )
    original = state_path.read_bytes()
    state = tomllib.loads(original.decode())
    client_id = UUID(state["client"]["client_id"])
    first = UUID(state["backup_sets"]["first"]["id"])
    key_id = UUID(state["client"]["default_key_id"])
    caplog.set_level(logging.INFO, logger="p8472backup")
    socket_path = tmp_path / "server.sock"

    async def check() -> None:
        async with open_unix_socket(socket_path):
            assert await _run_client(version_environment, "remove-repo") == (1, b"", b"ERROR Remove-repo failed: storage.storage_root is not configured on the server\n")
            assert state_path.read_bytes() == original

        async with open_unix_socket(socket_path, facade=facade):
            assert await _run_client(version_environment, "remove-repo") == (1, b"", b"ERROR Remove-repo failed: Backup repository not found on the server\n")
            assert state_path.read_bytes() == original

            repo = facade.init_repository(client_id, {first: key_id, second: key_id}, backup_set_names={first: "first", second: "second"})
            with RepositoryLock(repo.path):
                assert await _run_client(version_environment, "remove-repo") == (1, b"", b"ERROR Remove-repo failed: Repository removal failed\n")
            assert state_path.read_bytes() == original

            root = Object(TYPE_SNAPSHOT, b"r" * 32, 1)
            facade.backup(client_id, first, iter(((root, BytesIO(b"r")),)), prune="")
            assert await _run_client(version_environment, "remove-set", "second") == (0, b"", b"INFO Backup set 'second' marked for deletion.\n")
            state["backup_sets"]["second"]["deleted"] = True
            assert await _run_client(version_environment, "remove-repo", "--server", "192.0.2.42") == (0, b"", b"INFO Repository on 'backup.example.net' marked for deletion.\n")
            metadata = json.loads((repo.path / "repository.json").read_bytes())
            assert metadata["deleted"] is True
            assert metadata["backup_sets"][str(first)]["deleted"] is True
            state["client"]["repository_deleted"] = True
            assert tomllib.loads(state_path.read_text(encoding="utf-8")) == state
            assert state_path.stat().st_mode & 0o777 == 0o600

            assert await _run_client(version_environment | {"PATH": ""}, "add-set", "first") == (1, b"", b"ERROR Add-set failed: The repository is marked as deleted\n")
            status, state_output, error = await _run_client(version_environment | {"PATH": ""}, "list-state")
            assert status == 0 and not error
            assert b"Repository status: marked for deletion\n" in state_output
            assert f"first   {first}  {key_id}  inactive\n".encode() in state_output
            assert f"second  {second}  {key_id}  marked for deletion\n".encode() in state_output
            status, report, error = await _run_client(version_environment, "repo-info")
            assert status == 0 and not error
            assert b"Repository status: marked for deletion\n" in report
            assert b"Published snapshots: 1\n" in report

            marked = state_path.stat()
            assert await _run_client(version_environment, "remove-repo") == (0, b"", b"INFO Repository on 'backup.example.net' marked for deletion.\n")
            assert state_path.stat().st_ino == marked.st_ino

    with patch.object(trusted_time, "server_clock", create=True) as clock:
        instant = datetime(2026, 1, 1, tzinfo=UTC)
        clock.now.return_value = instant
        clock.bounds.return_value = instant, instant
        asyncio.run(check())
    assert caplog.messages.count(f"Repository retired client_id={client_id}") == 1


def test_ssh_init_reports_missing_server_storage(tmp_path: Path, connector_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PATH", "PYTHONPATH"):
        monkeypatch.setenv(name, connector_environment[name])
    state = ClientState(None, "127.0.0.1", uuid4(), uuid4(), "test passphrase", {"first": uuid4()}, backup_set_hashes={"first": ObjectIdHash.BLAKE3})
    connector = str(tmp_path / "8472backup-connector")

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock"):
            with pytest.raises(ValueError, match="storage.storage_root is not configured on the server"):
                await RepositoryOperations()._init_repository("127.0.0.1", state, ["ssh"])

    with patch.object(repository_operations, "prepare_ssh_connection", return_value=[connector, str(state.client_id)]):
        asyncio.run(check())


def test_init_rejects_missing_custom_ssh_config(tmp_path: Path, init_environment: dict[str, str]) -> None:
    missing = tmp_path / "missing ssh config"
    status, _, error = asyncio.run(_run_init(init_environment, ssh_config=missing))
    assert status == 1
    assert error == f"ERROR Init failed: SSH config file does not exist: {missing}\n".encode()
    assert not tuple(Path(init_environment["TEST_STATE_ROOT"]).glob("*.toml"))
    assert not (Path(init_environment["P8472BACKUP_CONFIG_DIR"]) / "client.toml").exists()


def test_init_path_rejects_empty_paths_and_conflicting_configs(tmp_path: Path, init_environment: dict[str, str]) -> None:
    source = tmp_path / "first.tar.gz"
    source.touch()
    existing = Path(init_environment["P8472BACKUP_CONFIG_DIR"]) / "first.toml"
    original = existing.read_bytes()

    async def check() -> None:
        assert await _run_init(init_environment, path="") == (1, b"", b"ERROR Init failed: --path must not be empty\n")
        assert await _run_init(init_environment, path=source.name, cwd=tmp_path) == (
            1,
            b"",
            f"ERROR Init failed: Backup set configuration already exists: {existing}\n".encode(),
        )
        status, stdout, stderr = await _run_client(init_environment, "init", "127.0.0.1", "--path", str(source), "--sets", "first")
        assert status == 2 and not stdout and b"not allowed with argument" in stderr

    asyncio.run(check())
    assert existing.read_bytes() == original
    assert not Path(init_environment["TEST_STATE_ROOT"]).exists()


@pytest.mark.parametrize("name", ("/", "...", ".config"))
def test_init_path_uses_backupset_when_the_path_has_no_usable_name(tmp_path: Path, name: str) -> None:
    source = tmp_path / name
    if source != Path("/"):
        source.mkdir()
    set_file, contents = repository_operations.RepositoryOperations._quick_start_set(tmp_path, str(source))

    assert set_file == tmp_path / "backupset.toml"
    assert contents == f'[common]\npaths = ["{source}"]\n'


def test_init_path_uses_backupset_for_a_trailing_parent_component(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    projects = tmp_path / "projects"
    (projects / "abc").mkdir(parents=True)

    set_file, contents = repository_operations.RepositoryOperations._quick_start_set(tmp_path, "~/projects/abc/..")

    assert set_file == tmp_path / "backupset.toml"
    assert contents == f'[common]\npaths = ["{projects}"]\n'


@pytest.mark.parametrize(
    ("matched", "custom", "quick_start", "client_id"),
    [(True, False, False, None), (False, False, False, None), (True, True, False, None), (True, False, True, None), pytest.param(True, False, False, UUID(int=123), id="explicit-client-uuid")],
)
def test_ssh_init_uses_forced_connector_identity(tmp_path: Path, init_environment: dict[str, str], matched: bool, custom: bool, quick_start: bool, client_id: UUID | None) -> None:
    keygen = which("ssh-keygen")
    if keygen is None:
        pytest.skip("OpenSSH keygen is unavailable")
    (tmp_path / "ssh-keygen").symlink_to(keygen)
    ssh_config = tmp_path / "custom ssh config" if custom else None
    if ssh_config is not None:
        ssh_config.write_text("Host 127.0.0.1\n    Port 2222\n", encoding="utf-8")
    key = _ed25519_key(bytes(range(32)))
    fingerprint = b64encode(sha256(b64decode(key.split()[1])).digest()).rstrip(b"=").decode("ascii")
    endpoint = "[127.0.0.1]:2222" if custom else "127.0.0.1"
    keyscan = tmp_path / "ssh-keyscan"
    keyscan.write_text(f"#!{sys.executable}\nprint({('127.0.0.1 ' + key.decode())!r})\n", encoding="utf-8")
    keyscan.chmod(0o700)
    ssh = tmp_path / "ssh"
    ssh.write_text(
        f"""#!{sys.executable}
import os
import sys
import tomllib
from pathlib import Path

if sys.argv[1:] == ["-Q", "key"]:
    print("ssh-ed25519")
    sys.exit(0)
assert sys.argv[1:3] == ["-l", "_8472backup"]
if {custom!r}:
    assert sys.argv[3:5] == ["-F", {str(ssh_config)!r}]
    assert "-i" not in sys.argv and "IdentityAgent=none" not in sys.argv
if "-G" in sys.argv:
    print("user _8472backup")
    print("port 2222" if {custom!r} else "port 22")
    sys.exit(0)
if "PreferredAuthentications=none" in sys.argv:
    print("debug1: Server host key: ssh-ed25519 SHA256:{fingerprint}", file=sys.stderr)
    print("debug1: SSH2_MSG_SERVICE_ACCEPT received", file=sys.stderr)
    sys.exit(255)
assert "StrictHostKeyChecking=yes" in sys.argv
assert sys.argv[-1] == "8472backup-connector"
state_root = Path(os.environ["TEST_STATE_ROOT"])
state_path, = tuple(state_root.glob("*.toml")) or tuple(state_root.glob("*.toml.pending"))
with state_path.open("rb") as stream:
    client_id = tomllib.load(stream)["client"]["client_id"]
assert "HostKeyAlias=" + {endpoint!r} in sys.argv
assert "Port=" + ("2222" if {custom!r} else "22") in sys.argv
assert "GlobalKnownHostsFile=none" in sys.argv and "KnownHostsCommand=none" in sys.argv
os.execv({str(tmp_path / "8472backup-connector")!r}, ["8472backup-connector", client_id if {matched!r} else {str(uuid4())!r}])
""",
        encoding="utf-8",
    )
    ssh.chmod(0o700)
    storage = tmp_path / "storage"
    storage.mkdir()
    facade = ServerFacade(storage, server_fqdn="backup.example.net")
    state_root = Path(init_environment["TEST_STATE_ROOT"])
    source = None
    if quick_start:
        source = tmp_path / "documents.tar.gz"
        source.write_bytes(b"First backup")
        init_environment["P8472BACKUP_CONFIG_DIR"] = str(tmp_path / "quick-config")
    Path(init_environment["TEST_CLIENT_HOST_KEY"]).unlink()

    async def check() -> None:
        async with open_unix_socket(tmp_path / "server.sock", facade=facade):
            status, stdout, stderr = await _run_init(init_environment, ssh_config=ssh_config, path=source, client_id=client_id)
            if source is None:
                assert stdout.startswith(b"Use a managed key pair [M] or your own SSH config [C]? [M] ")
            else:
                set_file = tmp_path / "quick-config" / "documents.toml"
                assert stdout.startswith(f"\nBackup set 'documents' created automatically at {set_file}\n\nAdd to the SERVER ".encode())
                assert set_file.read_text(encoding="utf-8").splitlines() == ["[common]", f'paths = ["{source}"]']
                assert tuple(set_file.parent.iterdir()) == (set_file,)
            assert re.search(rb"Add to the SERVER '[^'\n]+' _8472backup account's authorized_keys:\n\nrestrict,command=\"8472backup-connector ", stdout)
            assert b"\n\nHas the public key been installed? [y/N] " in stdout
            authorized_keys = tmp_path / "home" / ".ssh" / "authorized_keys"
            assert not authorized_keys.exists()
            if matched:
                assert (status, stderr) == (0, b"")
                assert f"[y/N] \nBack up the contents of {state_root} regularly.".encode() in stdout
                assert b"client IDs and passphrases needed for recovery" in stdout
                assert stdout.endswith(b"\n\nHave you backed up the client state? [Y] \n")
                state = tomllib.loads(_check_repository(state_root, storage).decode())
                (state_path,) = state_root.glob("*.toml")
                assert await _run_init(init_environment, ssh_config=ssh_config, path=source, client_id=client_id) == (1, b"", f"ERROR Init failed: Client state already exists: {state_path}\n".encode())
                if quick_start:
                    assert set(state["backup_sets"]) == {"documents"}
                    now = datetime(2026, 1, 1, tzinfo=UTC)
                    with patch.object(trusted_time, "server_clock", create=True) as clock:
                        clock.now.return_value = now
                        clock.bounds.return_value = (now, now)
                        _assert_committed_snapshot(await _run_client(init_environment, "backup"), "documents")
                        (backup_set,) = facade.list(UUID(state["client"]["client_id"])).backup_sets
                        assert backup_set.name == "documents" and len(backup_set.snapshots) == 1
                identity = tmp_path / "home" / ".ssh" / "id_8472backup-client"
                if custom:
                    assert not identity.exists()
                    assert b"<public key for your SSH identity>" in stdout
                    assert b"Also back up the client SSH key" not in stdout
                    configured = Path(init_environment["P8472BACKUP_CONFIG_DIR"]) / "client.toml"
                    assert tomllib.loads(configured.read_text(encoding="utf-8"))["ssh"]["server"]["127.0.0.1"]["config"] == str(ssh_config)
                else:
                    assert b"Also back up the client SSH key at ~/.ssh/id_8472backup-client." in stdout
                    assert identity.stat().st_mode & 0o777 == 0o600
                    public_key = identity.with_suffix(".pub").read_bytes().strip()
                    assert public_key in stdout
                    assert public_key.split()[2].startswith(f"{getpwuid(os.geteuid()).pw_name}-8472backup@".encode())
                assert not (state_root / identity.name).exists()
                known_hosts = tmp_path / "home" / ".ssh" / "known_hosts"
                client = state["client"]["client_id"]
                if client_id is not None:
                    assert client == str(client_id)
                assert f'restrict,command="8472backup-connector {client}" '.encode() in stdout
                assert known_hosts.read_bytes() == endpoint.encode() + b" " + key + b"\n"
            else:
                assert (status, stderr) == (1, b"ERROR Init failed: Repository initialization failed\n")
                assert b"Back up the contents of" not in stdout
                assert not tuple(storage.iterdir())
                assert not tuple(state_root.glob("*.toml"))

    asyncio.run(check())
