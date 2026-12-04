import os
from base64 import b64decode
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import BinaryIO
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import pytest

from p8472backup.archive.datacontent import DataContent
from p8472backup.archive.metacontent import MetaContent
from p8472backup.archive.objects import TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT, Object, ObjectId
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client import encryption
from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.chunker import iter_chunks
from p8472backup.client.encryption import ArchiveContent, decrypt_content, derive_id_key, protect_key, unprotect_key
from p8472backup.server import metadata_recovery, trusted_time
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.trusted_time import TrustedTime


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
    facade.init_repository(client_id, {set_id: key_id}, protected_keys={key_id: protected}, mode="push")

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
