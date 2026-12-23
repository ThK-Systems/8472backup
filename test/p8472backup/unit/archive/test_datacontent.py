from unittest.mock import patch

import pytest

from p8472backup.archive.compression import compress, decode_block, decompress, encode_block
from p8472backup.archive.datacontent import COMPRESSION_LZ4, COMPRESSION_NONE, COMPRESSION_ZSTD, DataContent


def test_archive_rejects_truncated_headers_and_oversized_blocks() -> None:
    with pytest.raises(ValueError, match="Incomplete content block header"):
        decode_block(b"\0", 128)
    with pytest.raises(ValueError, match="Content block exceeds the object size limit"):
        encode_block(b"data", COMPRESSION_NONE, 3)
    with pytest.raises(ValueError, match="Unsupported compression"):
        compress(b"data", 99)
    with pytest.raises(ValueError, match="Uncompressed data length"):
        decompress(b"data", COMPRESSION_NONE, 5)


@pytest.mark.parametrize(("algorithm", "module", "label"), ((COMPRESSION_LZ4, "lz4.frame", "LZ4"), (COMPRESSION_ZSTD, "compression.zstd", "Zstandard")))
def test_archive_reports_invalid_compressed_frames(algorithm: int, module: str, label: str) -> None:
    pytest.importorskip(module)
    with pytest.raises(ValueError, match=f"Invalid {label} frame"):
        decompress(b"not a compressed frame", algorithm, 128)


class TestDataContent:
    def test_plaintext_round_trip(self) -> None:
        chunk = bytes(range(256))
        obj = DataContent(compression=0, chunk_size=len(chunk), data=chunk)
        plaintext = bytes.fromhex("00 00 01 00 00 00 00 00 00 00 00 00 00") + chunk
        assert obj.to_plaintext() == plaintext
        assert DataContent.from_plaintext(plaintext) == obj

    def test_padding_round_trip_and_invalid_length(self) -> None:
        obj = DataContent(COMPRESSION_NONE, 3, b"abc", b"padding")
        plaintext = obj.to_plaintext()
        assert plaintext[9:13] == (7).to_bytes(4, "little")
        assert DataContent.from_plaintext(plaintext) == obj
        with pytest.raises(ValueError, match="Padding exceeds"):
            DataContent.from_plaintext(plaintext[:9] + (100).to_bytes(4, "little") + plaintext[13:])

    @pytest.mark.parametrize("plaintext", (bytes(8), bytes.fromhex("ff") + bytes(8), bytes(9) + b"x"))
    def test_rejects_invalid_plaintext(self, plaintext: bytes) -> None:
        with pytest.raises(ValueError):
            DataContent.from_plaintext(plaintext)

    @pytest.mark.parametrize(("codec", "module"), ((COMPRESSION_LZ4, "lz4.frame"), (COMPRESSION_ZSTD, "compression.zstd")))
    def test_compressed_plaintext(self, codec: int, module: str) -> None:
        pytest.importorskip(module)
        chunk = b"8472backup" * 128
        obj = DataContent(compression=codec, chunk_size=len(chunk), data=chunk)
        plaintext = obj.to_plaintext()
        assert plaintext[0] == codec
        assert len(plaintext) < len(DataContent(COMPRESSION_NONE, len(chunk), chunk).to_plaintext())
        assert DataContent.from_plaintext(plaintext, compression=codec) == obj
        with pytest.raises(ValueError, match="expected compression"):
            DataContent.from_plaintext(plaintext, compression=COMPRESSION_NONE)
        for invalid in (plaintext[:-1], plaintext + b"x", plaintext[:1] + (len(chunk) + 1).to_bytes(8, "little") + plaintext[9:]):
            with pytest.raises(ValueError):
                DataContent.from_plaintext(invalid)

    @pytest.mark.parametrize(("codec", "module"), ((COMPRESSION_LZ4, "lz4.frame"), (COMPRESSION_ZSTD, "compression.zstd")))
    def test_incompressible_chunk_is_stored_uncompressed(self, codec: int, module: str) -> None:
        pytest.importorskip(module)
        obj = DataContent(codec, 1, b"a", b"padding")
        expected = DataContent(COMPRESSION_NONE, 1, b"a", b"padding")
        plaintext = obj.to_plaintext()

        assert plaintext == expected.to_plaintext()
        assert DataContent.from_plaintext(plaintext) == expected

    def test_equal_size_frame_is_stored_uncompressed(self) -> None:
        obj = DataContent(COMPRESSION_LZ4, 3, b"raw", b"padding")
        expected = DataContent(COMPRESSION_NONE, 3, b"raw", b"padding")

        with patch("p8472backup.archive.compression.import_module") as codec:
            codec.return_value.compress.return_value = b"zip"
            assert obj.to_plaintext() == expected.to_plaintext()

    @pytest.mark.parametrize("codec", (COMPRESSION_LZ4, COMPRESSION_ZSTD))
    def test_empty_chunk_is_stored_uncompressed(self, codec: int) -> None:
        assert DataContent(codec, 0, b"").to_plaintext() == bytes(13)

    @pytest.mark.parametrize(
        ("codec", "module", "frame"),
        ((COMPRESSION_LZ4, "lz4.frame", "04224d1860408200000000"), (COMPRESSION_ZSTD, "compression.zstd", "28b52ffd0000010000")),
    )
    def test_reads_existing_compressed_empty_chunks(self, codec: int, module: str, frame: str) -> None:
        pytest.importorskip(module)
        plaintext = bytes((codec,)) + bytes(12) + bytes.fromhex(frame)

        assert DataContent.from_plaintext(plaintext) == DataContent(codec, 0, b"")
        with pytest.raises(ValueError):
            DataContent.from_plaintext(plaintext + b"x")

    def test_reads_zstd_frame_written_by_the_previous_codec(self) -> None:
        chunk = b"8472backup" * 128
        frame = bytes.fromhex("28b52ffd6000048d000050383437326261636b75700100f3f42f48")
        header = bytes((COMPRESSION_ZSTD,)) + len(chunk).to_bytes(8, "little") + bytes(4)

        assert DataContent.from_plaintext(header + frame) == DataContent(COMPRESSION_ZSTD, len(chunk), chunk)
        with pytest.raises(ValueError, match="Expected exactly one complete Zstandard frame"):
            DataContent.from_plaintext(header + frame + frame)
