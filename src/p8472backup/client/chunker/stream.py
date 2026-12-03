"""Read and chunk a single binary stream."""

from collections.abc import Callable, Iterator
from typing import BinaryIO

import p8472backup.client.chunker._fastcdc


_READ_SIZE = 1024 * 1024


def iter_chunks(source: BinaryIO, *, buffer: bytearray | None = None) -> Iterator[bytes]:
    """Yield plaintext chunks, with exclusive use of the buffer until iteration ends."""
    capacity = p8472backup.client.chunker._fastcdc.MAX_CHUNK_SIZE
    if buffer is None:
        buffer = bytearray(capacity)
    if len(buffer) != capacity:
        raise ValueError(f"Chunk buffer must be {capacity} bytes")

    readinto: Callable[[memoryview], int | None] | None = getattr(source, "readinto", None)
    offset = filled = 0
    at_eof = False

    with memoryview(buffer) as data:
        while True:
            if offset < filled:
                cut = offset + p8472backup.client.chunker._fastcdc.cut_offset(data[offset:filled])
                # The end of a partial buffer may be either a cut or a request for more data.
                if cut < filled or at_eof or filled - offset == capacity:
                    yield bytes(data[offset:cut])
                    offset = cut
                    continue
            if at_eof:
                return

            remaining = filled - offset
            if remaining and offset:
                data[:remaining] = data[offset:filled]
            filled, offset = remaining, 0
            while filled < capacity:
                count: int | None
                if readinto is None:
                    block = source.read(min(_READ_SIZE, capacity - filled))
                    count = len(block)
                    data[filled : filled + count] = block
                else:
                    count = readinto(data[filled:])
                if count is None:
                    raise BlockingIOError("Chunking requires a blocking stream")
                if count == 0:
                    at_eof = True
                    break
                filled += count
