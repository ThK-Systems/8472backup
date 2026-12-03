"""Measure FastCDC scan and streaming throughput on reproducible in-memory data."""

import argparse
from hashlib import shake_256
from io import BytesIO
from statistics import median
from time import perf_counter

from p8472backup.client.chunker import iter_chunks
from p8472backup.client.chunker._fastcdc import cut_offset


def scan_chunk_sizes(data: memoryview) -> list[int]:
    sizes: list[int] = []
    offset = 0
    while offset < len(data):
        size = cut_offset(data[offset:])
        if not 0 < size <= len(data) - offset:
            raise RuntimeError("Invalid FastCDC cut offset")
        sizes.append(size)
        offset += size
    return sizes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size-mib", type=int, default=128, help="input size in MiB (default: %(default)s)")
    parser.add_argument("--rounds", type=int, default=5, help="number of timed runs per case (default: %(default)s)")
    args = parser.parse_args()
    if args.size_mib <= 0 or args.rounds <= 0:
        parser.error("--size-mib and --rounds must be positive")

    data = shake_256(b"8472backup chunker benchmark").digest(args.size_mib * 1024**2)
    view = memoryview(data)
    expected_sizes = scan_chunk_sizes(view)
    scan_times: list[float] = []
    stream_times: list[float] = []

    for _ in range(args.rounds):
        started = perf_counter()
        scan_sizes = scan_chunk_sizes(view)
        scan_times.append(perf_counter() - started)

        source = BytesIO(data)
        started = perf_counter()
        stream_sizes = [len(chunk) for chunk in iter_chunks(source)]
        stream_times.append(perf_counter() - started)

        if scan_sizes != expected_sizes or stream_sizes != expected_sizes or sum(stream_sizes) != len(data):
            raise RuntimeError("Chunking produced inconsistent boundaries")

    print(f"{args.size_mib} MiB in {len(expected_sizes)} chunks, median of {args.rounds} runs")
    print(f"Scan:   {args.size_mib / median(scan_times):9.2f} MiB/s")
    print(f"Stream: {args.size_mib / median(stream_times):9.2f} MiB/s")


if __name__ == "__main__":
    main()
