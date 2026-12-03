from hashlib import shake_256
from io import BytesIO
from pathlib import Path

import pytest

from p8472backup.client.chunker import iter_chunks


_MIN_CHUNK_SIZE = 512 * 1024
_MAX_CHUNK_SIZE = 8 * 1024 * 1024


class _ShortReadStream(BytesIO):
    """Simulate a blocking stream that returns fewer bytes than requested."""

    def read(self, size: int | None = -1, /) -> bytes:
        assert size is not None and size >= 0
        return super().read(min(size, 123_457))


@pytest.mark.parametrize("data", (b"", b"\x00\x80\xff", bytes(_MIN_CHUNK_SIZE)), ids=("empty", "small", "minimum"))
def test_chunk_small_file(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "source"
    path.write_bytes(data)

    with path.open("rb") as source:
        assert list(iter_chunks(source)) == ([data] if data else [])


def test_fixed_boundaries_are_independent_of_read_sizes() -> None:
    data = shake_256(b"8472backup FastCDC test vector 1").digest(12 * 1024**2 + 137)
    chunks = list(iter_chunks(BytesIO(data)))

    assert [len(chunk) for chunk in chunks] == [4_867_399, 2_786_018, 1_137_784, 2_274_940, 1_516_908]
    assert b"".join(chunks) == data
    assert list(iter_chunks(_ShortReadStream(data))) == chunks


def test_forced_maximum_boundary_and_short_tail() -> None:
    data = bytes(_MAX_CHUNK_SIZE + 137)
    chunks = list(iter_chunks(BytesIO(data)))

    assert [len(chunk) for chunk in chunks] == [_MAX_CHUNK_SIZE, 137]
    assert b"".join(chunks) == data
