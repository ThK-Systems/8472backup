"""Encode and decode archive content using the configured compression codecs."""

from importlib import import_module
from struct import Struct


COMPRESSION_NONE = 0
COMPRESSION_LZ4 = 1
COMPRESSION_ZSTD = 2
COMPRESSION_ALGORITHMS = {"none": COMPRESSION_NONE, "lz4": COMPRESSION_LZ4, "zstd": COMPRESSION_ZSTD}

_BLOCK_HEADER = Struct("<BQ")


def compress(data: bytes, algorithm: int) -> tuple[int, bytes]:
    """Return the actual codec and keep a compressed frame only if it saves space."""
    if algorithm not in COMPRESSION_ALGORITHMS.values():
        raise ValueError(f"Unsupported compression: {algorithm}")
    if not data or algorithm == COMPRESSION_NONE:
        return COMPRESSION_NONE, data

    encoded: bytes
    if algorithm == COMPRESSION_LZ4:
        encoded = import_module("lz4.frame").compress(data)
    else:
        encoded = import_module("zstandard").ZstdCompressor(write_content_size=True).compress(data)
    if len(encoded) < len(data):
        return algorithm, encoded
    return COMPRESSION_NONE, data


def decompress(data: bytes, algorithm: int, size: int) -> bytes:
    """Read exactly one frame or raw block of the declared uncompressed size."""
    if algorithm not in COMPRESSION_ALGORITHMS.values():
        raise ValueError(f"Unsupported compression: {algorithm}")
    if algorithm == COMPRESSION_LZ4:
        decoder = import_module("lz4.frame").LZ4FrameDecompressor()
        try:
            data = decoder.decompress(data, max_length=size + 1)
        except RuntimeError as error:
            raise ValueError("Invalid LZ4 frame") from error
        if not decoder.eof or decoder.unused_data:
            raise ValueError("Expected exactly one complete LZ4 frame")
    elif algorithm == COMPRESSION_ZSTD:
        data = _decompress_zstd(data, size)
    if len(data) != size:
        raise ValueError("Uncompressed data length does not match the declared size")
    return data


def _decompress_zstd(data: bytes, size: int) -> bytes:
    zstd = import_module("zstandard")
    try:
        expected_frame_size = size if size else -1
        if zstd.frame_content_size(data) != expected_frame_size:
            raise ValueError("Invalid Zstandard frame content size")
        decoder = zstd.ZstdDecompressor()
        decoded: bytes = decoder.decompress(data, max_output_size=max(1, size), allow_extra_data=False)
        if not size and not decoded:
            # python-zstandard 0.23 misses trailing input for frames without a content size.
            frame = decoder.decompressobj()
            frame.decompress(data)
            if not frame.eof or frame.unused_data:
                raise ValueError("Expected exactly one complete Zstandard frame")
    except zstd.ZstdError as error:
        raise ValueError("Invalid Zstandard frame") from error
    return decoded


def encode_block(data: bytes, algorithm: int, max_length: int) -> bytes:
    """Encode a metadata block with its actual codec and original byte length."""
    if _BLOCK_HEADER.size + len(data) > max_length:
        raise ValueError("Content block exceeds the object size limit")
    codec, encoded = compress(data, algorithm)
    return _BLOCK_HEADER.pack(codec, len(data)) + encoded


def decode_block(block: bytes, max_length: int) -> bytes:
    """Validate the block's stored and original lengths before decompression."""
    if len(block) < _BLOCK_HEADER.size:
        raise ValueError("Incomplete content block header")
    codec: int
    size: int
    codec, size = _BLOCK_HEADER.unpack_from(block)
    if max(len(block), _BLOCK_HEADER.size + size) > max_length:
        raise ValueError("Content block exceeds the object size limit")
    return decompress(block[_BLOCK_HEADER.size :], codec, size)
