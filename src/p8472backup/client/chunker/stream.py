"""Read and chunk a single binary stream."""

from collections.abc import Iterator
from typing import BinaryIO

import p8472backup.client.chunker._fastcdc


_READ_SIZE = 1024 * 1024


def iter_chunks(source: BinaryIO) -> Iterator[bytes]:
    """Yield the plaintext chunks of a blocking binary stream from its current position."""
    pending = bytearray()
    offset = 0
    at_eof = False

    while True:
        if not at_eof:
            del pending[:offset]
            offset = 0
            # Fill the same lookahead regardless of how the stream fragments reads.
            while len(pending) < p8472backup.client.chunker._fastcdc.MAX_CHUNK_SIZE:
                block = source.read(min(_READ_SIZE, p8472backup.client.chunker._fastcdc.MAX_CHUNK_SIZE - len(pending)))
                if block == b"":
                    at_eof = True
                    break
                pending.extend(block)

        if offset == len(pending):
            return

        with memoryview(pending) as data:
            end = offset + p8472backup.client.chunker._fastcdc.cut_offset(data[offset:])
            chunk = bytes(data[offset:end])
        offset = end
        yield chunk
