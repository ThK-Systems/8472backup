import asyncio
import os
import sys
from base64 import b64decode
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO
from json import dumps
from pathlib import Path
from typing import BinaryIO
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID, uuid4

import pytest

from p8472backup.archive.datacontent import DataContent
from p8472backup.archive.metacontent import MetaContent
from p8472backup.archive.objects import TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT, Object, ObjectId, ObjectIdHash
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client import backup_operations as backup_client, encryption
from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.chunker import iter_chunks
from p8472backup.client.connection import ClientConnection
from p8472backup.client.encryption import ArchiveContent, decrypt_content, derive_id_key, protect_key, unprotect_key
from p8472backup.client.file_cache import CachedChunk, file_stamp
from p8472backup.client.state import ClientState
from p8472backup.protocol.header import Action, FrameHeader, PruneStatus
from p8472backup.server import metadata_recovery, trusted_time
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.trusted_time import TrustedTime


@pytest.mark.parametrize("mismatch", ("stamp", "length", "object_id"))
def test_missing_cached_chunk_requires_matching_source(tmp_path: Path, mismatch: str) -> None:
    path = tmp_path / "file"
    path.write_bytes(b"data")
    stamp = file_stamp(path.stat())
    if mismatch == "stamp":
        stamp = (stamp[0], stamp[1], stamp[2], stamp[3] - 1)
    reference = CachedChunk(path, stamp, 0, 5 if mismatch == "length" else 4)
    with pytest.raises(ValueError, match="Backup source changed while reading"):
        backup_client._read_cached_chunk(reference, b"x" * 32, bytes(32), ObjectIdHash.BLAKE3)


@pytest.mark.parametrize("failure", ("", "client-before", "transfer", "set-after"))
def test_push_runs_local_scripts_and_preserves_backup_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, capfd: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    trace = tmp_path / "trace"
    for scope in ("client", "set"):
        for phase in ("before", "after", "error"):
            name = f"{scope}-{phase}"
            script = tmp_path / name
            status = 7 if name == failure or (failure == "transfer" and name in ("set-after", "client-after", "set-error")) else 0
            script.write_text(
                f"#!{sys.executable}\nfrom pathlib import Path\nwith Path('trace').open('a') as log:\n    print({name!r}, file=log)\nprint({name!r})\nraise SystemExit({status})\n",
                encoding="utf-8",
            )
            script.chmod(0o700)
        path = tmp_path / ("client.toml" if scope == "client" else "myset.toml")
        common = '[common]\npaths = ["source"]\n' if scope == "set" else ""
        path.write_text(
            common + f"[scripts]\nbefore-backup = {dumps([scope + '-before'])}\nafter-backup = {dumps([scope + '-after'])}\non-error = {dumps([scope + '-error'])}\n",
            encoding="utf-8",
        )

    snapshot_id = uuid4()
    state = ClientState(None, "192.0.2.42", uuid4(), uuid4(), "test", {"myset": uuid4()}, backup_set_hashes={"myset": ObjectIdHash.BLAKE3}, ssh_preconfigured=True)

    async def upload(*args: object, **kwargs: object) -> tuple[UUID, PruneStatus]:
        with trace.open("a", encoding="utf-8") as log:
            log.write("transfer\n")
        if failure == "transfer":
            raise OSError("Backup transfer interrupted")
        return snapshot_id, PruneStatus.OK

    with (
        patch.object(backup_client, "locked_client_state", return_value=nullcontext((tmp_path, state, None))),
        patch.object(backup_client, "find_config_dir", return_value=tmp_path),
        patch.object(ClientConnection, "ssh_command_for_state", return_value=["ssh"]),
        patch.object(BackupOperations, "unlock_key", return_value=bytes(32)),
        patch.object(BackupOperations, "upload_backup", side_effect=upload),
    ):
        if failure == "transfer":
            with pytest.raises(OSError, match="Backup transfer interrupted"):
                asyncio.run(BackupOperations.push("myset", server=None))
        elif failure:
            with pytest.raises(ValueError, match=rf"{failure}.*exit status 7") as error:
                asyncio.run(BackupOperations.push("myset", server=None))
            if failure == "set-after":
                assert f"Snapshot {snapshot_id} was committed" in str(error.value)
        else:
            assert asyncio.run(BackupOperations.push("myset", server=None)) == snapshot_id

    preparation = ["client-before"] if failure == "client-before" else ["client-before", "set-before", "transfer"]
    expected = preparation + ["set-after", "client-after"]
    if failure:
        expected += ["set-error", "client-error"]
    assert trace.read_text(encoding="utf-8").splitlines() == expected
    captured = capfd.readouterr()
    assert captured.out == ""
    assert all(step in captured.err for step in expected if step != "transfer")


def test_backup_all_propagates_exit_status_and_stops() -> None:
    with (
        patch.object(backup_client, "registered_servers", return_value=["first.example.net", "second.example.net"]),
        patch.object(BackupOperations, "push", side_effect=SystemExit(130)) as push,
        pytest.raises(SystemExit) as failure,
    ):
        asyncio.run(BackupOperations.push_all(use_file_cache=False))

    assert failure.value.code == 130
    push.assert_awaited_once_with(server="first.example.net", comment=None, use_file_cache=False)


def test_maintenance_does_not_retry_after_losing_the_operation_reply() -> None:
    with (
        patch.object(ClientConnection, "exchange", side_effect=asyncio.IncompleteReadError(b"", 18)) as exchange,
        pytest.raises(asyncio.IncompleteReadError),
    ):
        asyncio.run(backup_client._maintenance_result(Action.PRUNE, ["ssh"], payload=b"{}"))

    exchange.assert_awaited_once()
    assert exchange.await_args_list[0].args[0] == Action.PRUNE


def test_maintenance_rejects_non_numeric_result() -> None:
    with patch.object(ClientConnection, "exchange", return_value=b"no report") as exchange:
        with pytest.raises(ValueError, match="Invalid prune result"):
            asyncio.run(backup_client._maintenance_result(Action.PRUNE, ["ssh"], payload=b"{}"))
    exchange.assert_awaited_once()
    assert exchange.await_args_list[0].args[0] == Action.PRUNE


@pytest.mark.parametrize("reply", (b"a" * 64, b"c" * 32), ids=("duplicate", "not-announced"))
def test_backup_rejects_unexpected_missing_ids(reply: bytes) -> None:
    connection = Mock(spec=ClientConnection)
    connection.read_response = AsyncMock(return_value=reply)
    with pytest.raises(ValueError, match="Server requested invalid object IDs"):
        asyncio.run(backup_client._read_missing_ids(connection, Mock(spec=FrameHeader), (b"a" * 32, b"b" * 32)))


def test_cancelling_a_backup_hook_kills_and_reaps_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def check() -> None:
        running = asyncio.Event()
        killed = asyncio.Event()

        async def wait() -> int:
            running.set()
            await killed.wait()
            return -9

        process = Mock(wait=AsyncMock(side_effect=wait), kill=Mock(side_effect=killed.set))
        spawn = AsyncMock(return_value=process)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        hooks = asyncio.create_task(backup_client._run_scripts(tmp_path, "before-backup", ["prepare", "next"]))
        await asyncio.wait_for(running.wait(), 2)
        hooks.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(hooks, 2)
        process.kill.assert_called_once_with()
        assert process.wait.await_count == 2
        spawn.assert_awaited_once()

    asyncio.run(check())


@pytest.mark.parametrize(
    ("invalid", "message"),
    (
        ("repo-deleted", "repository is marked as deleted"),
        ("set-deleted", "Unknown active backup set"),
        ("no-config", "No client configuration directory"),
        ("no-set-file", "No configuration for backup set"),
    ),
)
def test_push_rejects_unavailable_configurations_before_opening_ssh(tmp_path: Path, invalid: str, message: str) -> None:
    state = ClientState(None, "192.0.2.42", uuid4(), uuid4(), "test", {"myset": uuid4()}, backup_set_hashes={"myset": ObjectIdHash.BLAKE3}, ssh_preconfigured=True)
    if invalid == "repo-deleted":
        state = replace(state, repository_deleted=True)
    elif invalid == "set-deleted":
        state = replace(state, deleted_backup_sets=frozenset({"myset"}))
    with (
        patch.object(backup_client, "locked_client_state", return_value=nullcontext((tmp_path, state, None))),
        patch.object(backup_client, "find_config_dir", return_value=None if invalid == "no-config" else tmp_path),
        patch.object(ClientConnection, "ssh_command_for_state") as ssh,
        pytest.raises(ValueError, match=message),
    ):
        asyncio.run(BackupOperations.push("myset", server=None))
    ssh.assert_not_called()


def test_backup_chunks_only_selected_regular_files(tmp_path: Path) -> None:
    source = tmp_path / "source"
    excluded = source / "excluded"
    excluded.mkdir(parents=True)
    regular = source / "regular"
    regular_content = bytes(8 * 1024 * 1024) + b"tail"
    regular.write_bytes(regular_content)
    keep = excluded / "keep"
    keep.write_bytes(b"kept by the server override")
    (excluded / "drop").write_bytes(b"excluded")
    (source / "empty").touch()
    outside = tmp_path / "outside"
    outside.write_bytes(b"outside the backup root")
    (source / "link").symlink_to(outside)
    set_file = tmp_path / "set.toml"
    set_file.write_text(
        """[common]
paths = ["source"]

[exclusions]
exclusions = ["- excluded/"]

[exclusions.server."backup.example.net"]
exclusions = ["+ excluded/keep", "- excluded/"]
""",
        encoding="utf-8",
    )

    chunks: dict[Path, list[bytes]] = defaultdict(list)
    with patch("p8472backup.client.chunker.iter_chunks", wraps=iter_chunks) as chunker:
        for path, chunk in BackupOperations.backup(set_file, server="backup.example.net"):
            chunks[path].append(chunk)

    assert set(chunks) == {regular, keep}
    assert len(chunks[regular]) == 2
    assert b"".join(chunks[regular]) == regular_content
    assert chunks[keep] == [keep.read_bytes()]
    buffers = [call.kwargs["buffer"] for call in chunker.call_args_list]
    assert len(buffers) == 3
    assert all(buffer is buffers[0] for buffer in buffers)


def test_backup_rejects_an_entry_that_changes_type_on_open(tmp_path: Path) -> None:
    (tmp_path / "source").touch()
    set_file = tmp_path / "set.toml"
    set_file.write_text('[common]\npaths = ["source"]\n', encoding="utf-8")
    directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)

    with patch("p8472backup.client.backup_operations.os.open", return_value=directory_fd), pytest.raises(ValueError, match="no longer a regular file"):
        next(BackupOperations.backup(set_file))

    with pytest.raises(OSError):
        os.fstat(directory_fd)


def test_restores_encrypted_tree_from_packs_and_consumes_the_reused_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client_id, set_id, key_id = uuid4(), uuid4(), uuid4()
    encryption_key = bytes(range(32))
    passphrase = "archive round-trip test"  # noqa: S105
    server = "backup.example.net"
    monkeypatch.setattr(metadata_recovery, "DEFAULT_STATE_DIRECTORY", tmp_path / "recovery-state")
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    clock.bounds.return_value = (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    storage = tmp_path / "storage"
    storage.mkdir()
    facade = ServerFacade(storage, server_fqdn=server)
    protected = protect_key(encryption_key, passphrase, client_id=client_id, key_id=key_id)
    facade.init_repository(client_id, {set_id: key_id}, protected_keys={key_id: protected})

    source = tmp_path / "source"
    nested = source / "nested"
    nested.mkdir(parents=True)
    filename = b"report-\xff.txt"
    data = b"encrypted backup content\n" * 128
    (nested / os.fsdecode(filename)).write_bytes(data)
    (nested / "exclude").touch()
    (source / "link").symlink_to("nested")
    (tmp_path / "empty").touch()
    set_file = tmp_path / "set.toml"
    set_file.write_text(
        """[common]
paths = ["source", "empty"]
[compression]
algorithm = "none"
[exclusions]
exclusions = ["link"]
[exclusions.server."backup.example.net"]
exclusions = ["exclude"]
""",
        encoding="utf-8",
    )

    root_records: list[tuple[Object, BinaryIO]] = []

    def records() -> Iterator[tuple[Object, BinaryIO]]:
        for obj, body in BackupOperations.iter_encrypted_objects(set_file, encryption_key, client_id=client_id, key_id=key_id, server=server):
            if obj.object_type == TYPE_SNAPSHOT:
                root_records.append((obj, body))
            yield obj, body

    entry_metadata = backup_client._entry_metadata
    access_times: dict[Path, int] = {}

    def metadata_with_stable_atime(path: Path, info: os.stat_result, entry_type: str, *, fd: int | None = None) -> dict[str, object]:
        # Accesses between backups can change atime and thus the snapshot root.
        metadata = entry_metadata(path, info, entry_type, fd=fd)
        metadata["atime_ns"] = access_times.setdefault(path, info.st_atime_ns)
        return metadata

    with patch.object(backup_client, "_entry_metadata", side_effect=metadata_with_stable_atime):
        first = facade.backup(client_id, set_id, records(), prune="")
        second = facade.backup(client_id, set_id, records(), prune="")

    assert first.root_id == second.root_id
    assert first.object_catalog == second.object_catalog
    assert len(root_records) == 2
    for header, body in root_records:
        assert header.object_type == TYPE_SNAPSHOT
        assert body.tell() == header.length

    restored_key = unprotect_key(facade.get_protected_key(client_id, set_id), passphrase, client_id=client_id, key_id=key_id)
    id_key = derive_id_key(restored_key, client_id=client_id, key_id=key_id)
    with facade.restore(client_id, set_id, second.snapshot_id) as reader:

        def read(object_id: ObjectId, object_type: int) -> ArchiveContent:
            body = BytesIO()
            header = reader.read_object(object_id, body)
            return decrypt_content(restored_key, id_key, header, body.getvalue(), client_id=client_id, key_id=key_id, expected_id=object_id, expected_type=object_type)

        root = read(second.root_id, TYPE_SNAPSHOT)
        assert isinstance(root, SnapshotRootContent)
        assert root.description["backup_config"] == {"common": {"paths": ["source", "empty"]}, "compression": {"algorithm": "none"}, "exclusions": {"exclusions": ["exclude"]}}
        source_id, empty_id = root.metadata_ids
        directory = read(source_id, TYPE_METADATA)
        empty = read(empty_id, TYPE_METADATA)
        assert isinstance(directory, MetaContent) and isinstance(empty, MetaContent)
        assert empty.metadata["size"] == 0 and not empty.chunk_ids
        assert directory.children.keys() == {b"nested", b"link"}

        link = read(directory.children[b"link"], TYPE_METADATA)
        subtree = read(directory.children[b"nested"], TYPE_METADATA)
        assert isinstance(link, MetaContent) and isinstance(subtree, MetaContent)
        assert link.metadata["type"] == "symlink" and link.metadata["target_b64"] == "bmVzdGVk"
        assert subtree.children.keys() == {filename}

        file = read(subtree.children[filename], TYPE_METADATA)
        assert isinstance(file, MetaContent)
        assert file.metadata["size"] == len(data)
        path_b64 = file.metadata["path_b64"]
        assert isinstance(path_b64, str) and b64decode(path_b64).endswith(filename)
        restored = bytearray()
        for chunk_id in file.chunk_ids:
            chunk = read(chunk_id, TYPE_DATA)
            assert isinstance(chunk, DataContent)
            restored.extend(chunk.data)
        assert restored == data


def test_encrypted_object_stream_opens_new_sessions_at_the_usage_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(encryption, "_MAX_SESSION_OBJECTS", 1)
    (tmp_path / "source").write_bytes(b"abc")
    set_file = tmp_path / "set.toml"
    set_file.write_text('[common]\npaths = ["source"]\n[compression]\nalgorithm = "none"\n', encoding="utf-8")
    records = list(BackupOperations.iter_encrypted_objects(set_file, bytes(32), client_id=UUID(int=1), key_id=UUID(int=2)))
    assert [obj.object_type for obj, _ in records] == [TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT]
    session_ids = set()
    for _, body in records:
        session_ids.add(body.read(24))
        assert body.read(12) == bytes(12)
    assert len(session_ids) == 3


def test_encrypted_object_stream_rejects_a_file_that_grows_while_reading(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"abc")
    set_file = tmp_path / "set.toml"
    set_file.write_text('[common]\npaths = ["source"]\n[compression]\nalgorithm = "none"\n', encoding="utf-8")
    with closing(BackupOperations.iter_encrypted_objects(set_file, bytes(32), client_id=UUID(int=1), key_id=UUID(int=2))) as records:
        assert next(records)[0].object_type == TYPE_DATA
        source.write_bytes(b"longer")
        with pytest.raises(ValueError, match="Backup source changed while reading"):
            next(records)
