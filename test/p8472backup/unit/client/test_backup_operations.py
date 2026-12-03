import os
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

import pytest

from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.chunker import iter_chunks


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

[exclusions.servers."backup.example.net"]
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
