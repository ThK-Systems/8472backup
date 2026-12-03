from collections.abc import Buffer
from hashlib import shake_256
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest

from p8472backup.client.chunker import iter_chunks


_MIN_CHUNK_SIZE = 512 * 1024
_MAX_CHUNK_SIZE = 8 * 1024 * 1024


class _ShortReadStream(BytesIO):
    """Simulate a blocking stream that returns fewer bytes than requested."""

    def readinto(self, buffer: Buffer, /) -> int:
        return super().readinto(memoryview(buffer)[:123_457])


@pytest.mark.parametrize("data", (b"", b"\x00\x80\xff", bytes(_MIN_CHUNK_SIZE)), ids=("empty", "small", "minimum"))
def test_chunk_small_file(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "source"
    path.write_bytes(data)

    with path.open("rb") as source:
        assert list(iter_chunks(source)) == ([data] if data else [])


def test_fixed_boundaries_are_independent_of_read_sizes() -> None:
    data = shake_256(b"8472backup FastCDC test vector 1").digest(12 * 1024**2 + 137)
    buffer = bytearray(_MAX_CHUNK_SIZE)
    chunks = list(iter_chunks(BytesIO(data), buffer=buffer))

    assert [len(chunk) for chunk in chunks] == [4_867_399, 2_786_018, 1_137_784, 2_274_940, 1_516_908]
    assert list(iter_chunks(_ShortReadStream(data), buffer=buffer)) == chunks
    assert list(iter_chunks(BytesIO(b"tail"), buffer=buffer)) == [b"tail"]
    assert list(iter_chunks(BytesIO(), buffer=buffer)) == []
    assert b"".join(chunks) == data


def test_forced_maximum_boundary_and_short_tail() -> None:
    data = bytes(_MAX_CHUNK_SIZE + 137)
    chunks = list(iter_chunks(BytesIO(data)))

    assert [len(chunk) for chunk in chunks] == [_MAX_CHUNK_SIZE, 137]
    assert b"".join(chunks) == data


def test_stream_can_use_read_without_readinto() -> None:
    source = BytesIO(b"read-only interface")
    with patch.object(source, "readinto", None):
        assert list(iter_chunks(source)) == [b"read-only interface"]


def test_rejects_nonblocking_reads_and_wrong_buffer_size() -> None:
    source = BytesIO()
    with patch.object(source, "readinto", return_value=None), pytest.raises(BlockingIOError, match="requires a blocking stream"):
        next(iter_chunks(source))

    with pytest.raises(ValueError, match="Chunk buffer must be"):
        next(iter_chunks(source, buffer=bytearray(1024)))
