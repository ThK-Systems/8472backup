from json import loads

import pytest

from p8472backup.archive.compression import COMPRESSION_LZ4, COMPRESSION_ZSTD
from p8472backup.archive.metacontent import MetaContent


_FILE = {"type": "file", "path_b64": "cmVwb3J0LnR4dA==", "mode": "0640", "uid": 1000, "gid": 1000, "mtime_ns": 1796385600000000000, "size": 14}


class TestMetaContent:
    def test_plaintext_round_trip_preserves_chunk_order_and_repetition(self) -> None:
        first, second = b"a" * 32, b"b" * 32
        obj = MetaContent(_FILE, (first, second, first))
        plaintext = obj.to_plaintext()
        block_length = int.from_bytes(plaintext[:8], "little")
        assert plaintext[8:13] == bytes(5)
        assert int.from_bytes(plaintext[13:21], "little") == block_length - 9
        assert loads(plaintext[21 : 12 + block_length]) == {"metadata": _FILE, "children": {}}
        assert plaintext[12 + block_length :] == first + second + first
        assert MetaContent.from_plaintext(plaintext) == obj

    def test_entry_without_chunks(self) -> None:
        obj = MetaContent({"type": "symlink", "path_b64": "bGluaw==", "target_b64": "dGFyZ2V0"})
        assert MetaContent.from_plaintext(obj.to_plaintext()) == obj

    def test_padding_round_trip_and_invalid_length(self) -> None:
        obj = MetaContent(_FILE, (b"a" * 32,), padding=b"padding")
        plaintext = obj.to_plaintext()
        assert plaintext[8:12] == (7).to_bytes(4, "little")
        assert MetaContent.from_plaintext(plaintext) == obj
        with pytest.raises(ValueError, match="Padding exceeds"):
            MetaContent.from_plaintext(plaintext[:8] + len(plaintext).to_bytes(4, "little") + plaintext[12:])

    @pytest.mark.parametrize(
        "plaintext",
        (
            bytes(7),
            b"\x01" + bytes(7),
            bytes(8) + b"x",
        ),
    )
    def test_rejects_invalid_plaintext(self, plaintext: bytes) -> None:
        with pytest.raises(ValueError):
            MetaContent.from_plaintext(plaintext)

    def test_rejects_wrong_chunk_id_length(self) -> None:
        with pytest.raises(ValueError, match="exactly 32 bytes"):
            MetaContent(_FILE, (bytes(31),))
        plaintext = MetaContent(_FILE, (bytes(32),)).to_plaintext()
        with pytest.raises(ValueError, match="Incomplete chunk ID"):
            MetaContent.from_plaintext(plaintext[:-1])

    def test_directory_children_preserve_linux_name_bytes_and_sort_deterministically(self) -> None:
        attributes: dict[str, object] = {"type": "directory", "path_b64": "c3J2"}
        children = {b"docs": b"a" * 32, b"report-\xff.txt": b"b" * 32}
        obj = MetaContent(attributes, children=children)
        plaintext = obj.to_plaintext()

        assert plaintext == MetaContent(dict(reversed(tuple(attributes.items()))), children=dict(reversed(tuple(children.items())))).to_plaintext()
        assert loads(plaintext[21:]) == {"metadata": attributes, "children": {"ZG9jcw==": children[b"docs"].hex(), "cmVwb3J0Lf8udHh0": children[b"report-\xff.txt"].hex()}}
        assert MetaContent.from_plaintext(plaintext) == obj

    def test_rejects_references_for_the_wrong_entry_type(self) -> None:
        with pytest.raises(ValueError, match="Only directories"):
            MetaContent(_FILE, children={b"docs": bytes(32)})
        with pytest.raises(ValueError, match="Only regular files"):
            MetaContent({"type": "directory"}, (bytes(32),))

    @pytest.mark.parametrize("name", (b"", b".", b"..", b"a/b", b"a\x00b"))
    def test_rejects_invalid_child_names(self, name: bytes) -> None:
        with pytest.raises(ValueError, match="Invalid directory child name"):
            MetaContent({"type": "directory"}, children={name: bytes(32)})

    @pytest.mark.parametrize(
        ("document", "message"),
        (
            (b'{"metadata":{"type":"directory"},"children":[]}', "Invalid metadata block"),
            (b'{"metadata":{"type":"directory"},"children":{"ZG9jcw==":1}}', "Invalid directory child reference"),
            (b'{"metadata":{"type":"directory"},"children":{"ZG9jcw==":"aa"}}', "exactly 32 bytes"),
        ),
    )
    def test_rejects_malformed_serialized_children(self, document: bytes, message: str) -> None:
        block = bytes(1) + len(document).to_bytes(8, "little") + document
        plaintext = len(block).to_bytes(8, "little") + bytes(4) + block

        with pytest.raises(ValueError, match=message):
            MetaContent.from_plaintext(plaintext)

    @pytest.mark.parametrize(("codec", "module"), ((COMPRESSION_LZ4, "lz4.frame"), (COMPRESSION_ZSTD, "compression.zstd")))
    def test_compressed_directory_block_with_padding(self, codec: int, module: str) -> None:
        pytest.importorskip(module)
        children = {f"entry-{index:04}".encode(): index.to_bytes(32, "little") for index in range(32)}
        directory = MetaContent({"type": "directory", "path_b64": "c3J2"}, children=children, padding=b"padding")
        plaintext = directory.to_plaintext(codec)

        assert plaintext[12] == codec
        assert len(plaintext) < len(directory.to_plaintext())
        assert MetaContent.from_plaintext(plaintext) == directory
        with pytest.raises(ValueError, match="Content block exceeds"):
            MetaContent.from_plaintext(plaintext[:13] + bytes([255]) * 8 + plaintext[21:])
