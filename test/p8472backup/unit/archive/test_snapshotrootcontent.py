from json import loads
from unittest.mock import patch

import pytest

from p8472backup.archive.compression import COMPRESSION_LZ4, COMPRESSION_ZSTD
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent


_DESCRIPTION: dict[str, object] = {"backup_config": {"common": {"paths": ["/srv/docs", "/etc/hosts"]}, "compression": {"algorithm": "zstd"}}}


class TestSnapshotRootContent:
    def test_plaintext_round_trip_preserves_multiple_roots_and_their_order(self) -> None:
        first, second = b"a" * 32, b"b" * 32
        root = SnapshotRootContent(_DESCRIPTION, (first, second))
        plaintext = root.to_plaintext()
        block_length = int.from_bytes(plaintext[:8], "little")
        assert plaintext[8:13] == bytes(5)
        assert int.from_bytes(plaintext[13:21], "little") == block_length - 9
        assert loads(plaintext[21 : 12 + block_length]) == _DESCRIPTION
        assert plaintext[12 + block_length :] == first + second
        assert SnapshotRootContent.from_plaintext(plaintext) == root

    def test_accepts_empty_metadata_list(self) -> None:
        root = SnapshotRootContent(_DESCRIPTION)
        assert SnapshotRootContent.from_plaintext(root.to_plaintext()) == root

    def test_padding_round_trip_and_invalid_length(self) -> None:
        root = SnapshotRootContent(_DESCRIPTION, (b"a" * 32,), b"padding")
        plaintext = root.to_plaintext()
        assert plaintext[8:12] == (7).to_bytes(4, "little")
        assert SnapshotRootContent.from_plaintext(plaintext) == root
        with pytest.raises(ValueError, match="Padding exceeds"):
            SnapshotRootContent.from_plaintext(plaintext[:8] + len(plaintext).to_bytes(4, "little") + plaintext[12:])

    @pytest.mark.parametrize("plaintext", (bytes(7), b"\x01" + bytes(7), bytes(8) + b"x"))
    def test_rejects_invalid_plaintext(self, plaintext: bytes) -> None:
        with pytest.raises(ValueError):
            SnapshotRootContent.from_plaintext(plaintext)

    def test_rejects_wrong_metadata_id_length(self) -> None:
        with pytest.raises(ValueError, match="exactly 32 bytes"):
            SnapshotRootContent(_DESCRIPTION, (bytes(31),))
        plaintext = SnapshotRootContent(_DESCRIPTION, (bytes(32),)).to_plaintext()
        with pytest.raises(ValueError, match="Incomplete metadata ID"):
            SnapshotRootContent.from_plaintext(plaintext[:-1])

    def test_rejects_missing_backup_config(self) -> None:
        with pytest.raises(ValueError, match="backup_config"):
            SnapshotRootContent({})

    @pytest.mark.parametrize(("codec", "module"), ((COMPRESSION_LZ4, "lz4.frame"), (COMPRESSION_ZSTD, "compression.zstd")))
    def test_compressed_description_preserves_root_ids_and_padding(self, codec: int, module: str) -> None:
        pytest.importorskip(module)
        description: dict[str, object] = {"backup_config": {"common": {"paths": [f"/srv/reports/monthly-{index}" for index in range(32)]}}}
        root = SnapshotRootContent(description, (b"a" * 32, b"b" * 32), b"padding")
        plaintext = root.to_plaintext(codec)

        assert plaintext[12] == codec
        assert len(plaintext) < len(root.to_plaintext())
        assert SnapshotRootContent.from_plaintext(plaintext) == root
        with pytest.raises(ValueError, match="Unsupported compression"):
            SnapshotRootContent.from_plaintext(plaintext[:12] + b"\xff" + plaintext[13:])

    def test_does_not_store_equal_size_compression(self) -> None:
        root = SnapshotRootContent(_DESCRIPTION, (b"a" * 32,))
        with patch("p8472backup.archive.compression.import_module") as codec:
            codec.return_value.compress.side_effect = lambda data: bytes(len(data))
            assert root.to_plaintext(COMPRESSION_LZ4) == root.to_plaintext()
