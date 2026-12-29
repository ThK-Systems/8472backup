from dataclasses import replace
from json import loads

import pytest

from p8472backup.archive.compression import COMPRESSION_LZ4, COMPRESSION_ZSTD, encode_block
from p8472backup.archive.metacontent import MetaContent


_FILE: dict[str, object] = {"type": "file", "path_b64": "cmVwb3J0LnR4dA==", "mode": "0640", "uid": 1000, "gid": 1000, "mtime_ns": 1796385600000000000, "size": 14}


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

    @pytest.mark.parametrize("compression", (0, COMPRESSION_LZ4, COMPRESSION_ZSTD))
    @pytest.mark.parametrize(
        "entry",
        (
            MetaContent({**_FILE, "mtime_ns": 9_999_999_999_999_999_999}, (b"A" * 32, b"B" * 32)),
            MetaContent({"type": "directory"}, children={b"\xff": b"a" * 32, b"file": b"b" * 32}),
            MetaContent({"type": "symlink", "target_b64": "Li4vdGVzdA=="}),
        ),
    )
    def test_native_document_matches_the_unpadded_writer(self, entry: MetaContent, compression: int) -> None:
        if compression == COMPRESSION_LZ4:
            pytest.importorskip("lz4.frame")
        padded = replace(entry, padding=b"arbitrary padding")
        decoded, canonical = MetaContent.decode_for_id(padded.to_plaintext(compression))
        assert decoded == padded
        assert canonical == entry.to_plaintext()

    @pytest.mark.parametrize(
        "document",
        (
            b'{"children":{},"metadata":{"type":"file","size":1}}',
            b'{"children":{},"metadata":{"size":1,"size":2,"type":"file"}}',
            b'{"children":{}, "metadata":{"type":"file"}}',
            b'{"children":{},"metadata":{"type":"f\\u0069le"}}',
            b'{"children":{},"metadata":{"mtime_ns":-1,"type":"file"}}',
            b'{"children":{},"metadata":{"size":18446744073709551616,"type":"file"}}',
            b'{"children":{},"metadata":{"type":"file","xattrs":{"x":"y"}}}',
            b'{"children":{"YQ==":"' + b"AB" * 32 + b'"},"metadata":{"type":"directory"}}',
            b'{"children":{"YR==":"' + b"ab" * 32 + b'"},"metadata":{"type":"directory"}}',
        ),
    )
    def test_general_json_requires_reserialization_before_id_check(self, document: bytes) -> None:
        block = encode_block(document, 0, 4096)
        decoded, canonical = MetaContent.decode_for_id(len(block).to_bytes(8, "little") + bytes(4) + block)
        assert canonical is None
        assert decoded == MetaContent.from_plaintext(decoded.to_plaintext())
