from dataclasses import replace
from hmac import digest
from unittest.mock import patch
from uuid import UUID

import pytest
from blake3 import blake3
from cryptography.exceptions import InvalidTag

from p8472backup.archive.compression import COMPRESSION_LZ4, COMPRESSION_NONE, COMPRESSION_ZSTD, object_padding, padme_size
from p8472backup.archive.datacontent import DataContent
from p8472backup.archive.metacontent import MetaContent
from p8472backup.archive.objects import ENCRYPTED_BODY_OVERHEAD, MAX_OBJECT_BODY_SIZE, TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT, Object, ObjectIdHash, identify_content
from p8472backup.archive.snapshotrootcontent import SnapshotRootContent
from p8472backup.client import encryption
from p8472backup.client.encryption import ArchiveContent, ReadSession, WriteSession, decrypt_content, decrypt_object, derive_id_key, derive_protection_key, protect_key, unprotect_key
from p8472backup.protocol.protected_key import ProtectedKey


_ENCRYPTION_KEY = bytes(range(32))
_CLIENT_ID = UUID(int=1)
_KEY_ID = UUID(int=2)
_PASSPHRASE = "Café backup"  # noqa: S105
_PLAINTEXT = b"test object data"
_HEADER = Object(TYPE_DATA, b"d" * 32, len(_PLAINTEXT) + 16)


def test_derives_protection_key_with_expected_argon2id_parameters() -> None:
    # Reference output from the OpenSSL CLI with 128 MiB, three passes, and four lanes.
    expected = bytes.fromhex("2b17a05c694eb7acff3dfbabe707b80c8b3fd67803eaca257888c03c3b1b6882")

    assert derive_protection_key(_PASSPHRASE, bytes(range(16))) == expected


@pytest.mark.parametrize(
    ("passphrase", "salt", "message"),
    (
        ("", bytes(16), "Passphrase must not be empty"),
        ("backup passphrase", bytes(15), "Protection salt must contain 16 bytes"),
        ("backup passphrase", bytes(17), "Protection salt must contain 16 bytes"),
    ),
)
def test_rejects_invalid_protection_key_inputs(passphrase: str, salt: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        derive_protection_key(passphrase, salt)


@pytest.fixture(scope="module")
def protected_key() -> ProtectedKey:
    return protect_key(_ENCRYPTION_KEY, _PASSPHRASE, client_id=_CLIENT_ID, key_id=_KEY_ID)


def test_restores_key_from_its_record(protected_key: ProtectedKey) -> None:
    record = protected_key.to_record()
    assert record["version"] == 2
    assert record["argon2id"] == "128M,3,4"
    stored_key = ProtectedKey.from_record(record)
    assert unprotect_key(stored_key, _PASSPHRASE, client_id=_CLIENT_ID, key_id=_KEY_ID) == _ENCRYPTION_KEY


def test_rejects_version_one_protected_key_record(protected_key: ProtectedKey) -> None:
    record = protected_key.to_record()
    record.pop("argon2id", None)
    record["version"] = 1
    with pytest.raises(ValueError, match="Unsupported protected key record version"):
        ProtectedKey.from_record(record)


def test_custom_argon2id_record_round_trip_and_local_cost_check() -> None:
    parameters = (129, 3, 4)
    stored = protect_key(_ENCRYPTION_KEY, _PASSPHRASE, client_id=_CLIENT_ID, key_id=_KEY_ID, argon2id=parameters).to_record()
    assert stored["version"] == 2
    assert stored["argon2id"] == "129M,3,4"
    key = ProtectedKey.from_record(stored)
    assert unprotect_key(key, _PASSPHRASE, client_id=_CLIENT_ID, key_id=_KEY_ID, argon2id=parameters) == _ENCRYPTION_KEY
    with patch.object(encryption, "derive_protection_key") as derive, pytest.raises(ValueError, match="do not match the saved client state"):
        unprotect_key(key, _PASSPHRASE, client_id=_CLIENT_ID, key_id=_KEY_ID)
    derive.assert_not_called()
    with pytest.raises(ValueError, match="at least"):
        ProtectedKey.from_record(stored | {"argon2id": "127M,3,4"})


@pytest.mark.parametrize(
    ("passphrase", "client_id", "key_id"),
    (("wrong passphrase", _CLIENT_ID, _KEY_ID), (_PASSPHRASE, UUID(int=3), _KEY_ID), (_PASSPHRASE, _CLIENT_ID, UUID(int=3))),
)
def test_rejects_key_unlock_with_wrong_passphrase_or_scope(protected_key: ProtectedKey, passphrase: str, client_id: UUID, key_id: UUID) -> None:
    with pytest.raises(InvalidTag):
        unprotect_key(protected_key, passphrase, client_id=client_id, key_id=key_id)


def test_rejects_tampered_protected_key(protected_key: ProtectedKey) -> None:
    ciphertext = protected_key.ciphertext
    tampered = replace(protected_key, ciphertext=ciphertext[:-1] + bytes((ciphertext[-1] ^ 1,)))
    with pytest.raises(InvalidTag):
        unprotect_key(tampered, _PASSPHRASE, client_id=_CLIENT_ID, key_id=_KEY_ID)


@pytest.mark.parametrize(
    "changes",
    (
        {"version": 3},
        {"version": 2, "argon2id": 129},
        {"version": 2, "argon2id": "129,3,4"},
        {"version": 2, "argon2id": "4194304M,3,4"},
        {"unknown": True},
        {"salt": 16},
        {"nonce": "!"},
        {"ciphertext": ""},
    ),
)
def test_rejects_invalid_protected_key_records(protected_key: ProtectedKey, changes: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        ProtectedKey.from_record(protected_key.to_record() | changes)


def test_rejects_protecting_a_key_of_the_wrong_size() -> None:
    with pytest.raises(ValueError, match="Encryption key must contain 32 bytes"):
        protect_key(b"", _PASSPHRASE, client_id=_CLIENT_ID, key_id=_KEY_ID)


def test_encrypts_multiple_objects_and_restores_them_by_session_id() -> None:
    session = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    (first_nonce, first), (second_nonce, second) = (session.encrypt(_HEADER, _PLAINTEXT) for _ in range(2))

    assert len(session.session_id) == 24
    assert first_nonce == bytes(12)
    assert second_nonce == (1).to_bytes(12, "big")
    assert first != second
    assert len(first) == len(second) == _HEADER.length
    for nonce, ciphertext in ((first_nonce, first), (second_nonce, second)):
        assert decrypt_object(_ENCRYPTION_KEY, _HEADER, ciphertext, client_id=_CLIENT_ID, key_id=_KEY_ID, session_id=session.session_id, nonce=nonce) == _PLAINTEXT


def test_new_session_uses_a_new_key() -> None:
    first = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    second = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    nonce, ciphertext = first.encrypt(_HEADER, _PLAINTEXT)

    assert first.session_id != second.session_id
    with pytest.raises(InvalidTag):
        decrypt_object(_ENCRYPTION_KEY, _HEADER, ciphertext, client_id=_CLIENT_ID, key_id=_KEY_ID, session_id=second.session_id, nonce=nonce)


def test_read_session_reuses_only_the_last_cipher_and_authenticates_every_object() -> None:
    first = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    second = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    reader = ReadSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    with patch.object(encryption, "_session_cipher", wraps=encryption._session_cipher) as derive:
        for writer in (first, first, second, first):
            nonce, ciphertext = writer.encrypt(_HEADER, _PLAINTEXT)
            assert reader.decrypt(_HEADER, ciphertext, session_id=writer.session_id, nonce=nonce) == _PLAINTEXT
            tampered = ciphertext[:-1] + bytes((ciphertext[-1] ^ 1,))
            with pytest.raises(InvalidTag):
                reader.decrypt(_HEADER, tampered, session_id=writer.session_id, nonce=nonce)

    assert [call.args[1] for call in derive.call_args_list] == [first.session_id, second.session_id, first.session_id]
    nonce, ciphertext = first.encrypt(_HEADER, _PLAINTEXT)
    with pytest.raises(InvalidTag):
        wrong_scope = ReadSession(_ENCRYPTION_KEY, client_id=UUID(int=3), key_id=_KEY_ID)
        wrong_scope.decrypt(_HEADER, ciphertext, session_id=first.session_id, nonce=nonce)


@pytest.mark.parametrize("header", (replace(_HEADER, object_id=b"x" * 32), replace(_HEADER, length=_HEADER.length + 1)))
def test_rejects_modified_object_header(header: Object) -> None:
    session = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    nonce, ciphertext = session.encrypt(_HEADER, _PLAINTEXT)

    with pytest.raises(InvalidTag):
        decrypt_object(_ENCRYPTION_KEY, header, ciphertext, client_id=_CLIENT_ID, key_id=_KEY_ID, session_id=session.session_id, nonce=nonce)


@pytest.mark.parametrize(("client_id", "key_id"), ((UUID(int=3), _KEY_ID), (_CLIENT_ID, UUID(int=3))))
def test_rejects_object_in_a_different_client_or_key_domain(client_id: UUID, key_id: UUID) -> None:
    session = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    nonce, ciphertext = session.encrypt(_HEADER, _PLAINTEXT)

    with pytest.raises(InvalidTag):
        decrypt_object(_ENCRYPTION_KEY, _HEADER, ciphertext, client_id=client_id, key_id=key_id, session_id=session.session_id, nonce=nonce)


@pytest.mark.parametrize(("limit_name", "limit"), (("_MAX_SESSION_OBJECTS", 1), ("_MAX_SESSION_BLOCKS", 8)))
def test_rejects_encryption_after_session_budget_is_used(monkeypatch: pytest.MonkeyPatch, limit_name: str, limit: int) -> None:
    monkeypatch.setattr(encryption, limit_name, limit)
    session = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    session.encrypt(_HEADER, _PLAINTEXT)

    with pytest.raises(OverflowError, match="session usage limit"):
        session.encrypt(_HEADER, _PLAINTEXT)


@pytest.mark.parametrize(
    ("key", "session_id", "nonce", "message"),
    (
        (b"", bytes(24), bytes(12), "Encryption key must contain 32 bytes"),
        (_ENCRYPTION_KEY, b"", bytes(12), "Session ID must contain 24 bytes"),
        (_ENCRYPTION_KEY, bytes(24), b"", "Nonce must contain 12 bytes"),
    ),
)
def test_rejects_invalid_encryption_inputs(key: bytes, session_id: bytes, nonce: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        decrypt_object(key, _HEADER, b"", client_id=_CLIENT_ID, key_id=_KEY_ID, session_id=session_id, nonce=nonce)


@pytest.mark.parametrize(
    ("id_hash", "expected_hex"),
    (
        (ObjectIdHash.SHA256, "dd2f9892bad32df0deb7df2b4d0f80ca1082452c9f6d70c181ed8680b3e2f426"),
        (ObjectIdHash.BLAKE3, "65cc11fa272eae91ad28fdc9bb4bd6dedf697510ff403742bcce077fd0ccacbb"),
    ),
)
def test_derives_stable_id_key_with_expected_hkdf_parameters(id_hash: ObjectIdHash, expected_hex: str) -> None:
    # Reference output from the OpenSSL CLI with the key UUID salt and algorithm-specific context.
    expected = bytes.fromhex(expected_hex)
    assert derive_id_key(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID, id_hash=id_hash) == expected
    assert derive_id_key(_ENCRYPTION_KEY, client_id=UUID(int=3), key_id=_KEY_ID, id_hash=id_hash) != expected
    assert derive_id_key(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=UUID(int=3), id_hash=id_hash) != expected
    with pytest.raises(ValueError, match="32 bytes"):
        derive_id_key(b"", client_id=_CLIENT_ID, key_id=_KEY_ID, id_hash=id_hash)


def test_identifies_same_bytes_in_distinct_object_types() -> None:
    id_key = derive_id_key(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    inputs = ((TYPE_DATA, b"\x01\x00"), (TYPE_METADATA, b"\x02\x00"), (TYPE_SNAPSHOT, b"\x03\x00"))
    ids = {identify_content(id_key, object_type, _PLAINTEXT) for object_type, _ in inputs}
    assert ids == {digest(id_key, prefix + _PLAINTEXT, "sha256") for _, prefix in inputs}
    assert len(ids) == len(inputs)


def test_keyed_blake3_object_ids_use_their_own_key_and_the_type_prefix() -> None:
    id_key = derive_id_key(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID, id_hash=ObjectIdHash.BLAKE3)
    assert id_key != derive_id_key(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    expected = blake3(b"\x01\x00" + _PLAINTEXT, key=id_key).digest()
    assert identify_content(id_key, TYPE_DATA, _PLAINTEXT, id_hash=ObjectIdHash.BLAKE3) == expected


@pytest.mark.parametrize(
    ("object_type", "content"),
    (
        (TYPE_DATA, DataContent(COMPRESSION_NONE, 3, b"abc")),
        (TYPE_METADATA, MetaContent({"type": "directory"}, children={b"child": b"c" * 32})),
        (TYPE_SNAPSHOT, SnapshotRootContent({"backup_config": {}, "hash": "sha256"}, (b"r" * 32,))),
    ),
)
def test_round_trips_all_encrypted_contents_with_stable_ids(object_type: int, content: ArchiveContent) -> None:
    id_key = derive_id_key(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    first = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    second = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    header, body = first.encrypt_content(content, id_key)
    padded = replace(content, padding=b"padding")
    padded_header, padded_body = second.encrypt_content(padded, id_key)
    rounded_header, rounded_body = second.encrypt_content(content, id_key, pad=True)

    assert header.object_type == padded_header.object_type == object_type
    assert header.object_id == padded_header.object_id
    assert rounded_header.object_id == header.object_id
    assert len(rounded_body) == rounded_header.length == padme_size(header.length)
    assert header.length == len(body) == len(content.to_plaintext()) + 52
    assert body[:24] == first.session_id and padded_body[:24] == second.session_id
    assert body[24:36] == padded_body[24:36] == bytes(12)
    for obj, ciphertext, expected in ((header, body, content), (padded_header, padded_body, padded)):
        decoded = decrypt_content(_ENCRYPTION_KEY, id_key, obj, ciphertext, client_id=_CLIENT_ID, key_id=_KEY_ID, expected_id=header.object_id, expected_type=object_type)
        assert decoded == expected
    rounded = decrypt_content(_ENCRYPTION_KEY, id_key, rounded_header, rounded_body, client_id=_CLIENT_ID, key_id=_KEY_ID, expected_id=header.object_id, expected_type=object_type)
    assert rounded == replace(content, padding=bytes(rounded_header.length - header.length))


@pytest.mark.parametrize(("codec", "module"), ((COMPRESSION_LZ4, "lz4.frame"), (COMPRESSION_ZSTD, "compression.zstd")))
@pytest.mark.parametrize(
    "content",
    (
        DataContent(COMPRESSION_NONE, 1280, b"8472backup" * 128),
        MetaContent({"type": "directory"}, children={f"report-{index}".encode(): index.to_bytes(32, "little") for index in range(32)}),
        SnapshotRootContent({"backup_config": {"common": {"paths": [f"/srv/backup-{index}" for index in range(32)]}}, "hash": "sha256"}),
    ),
)
def test_encrypted_compression_preserves_the_object_id(codec: int, module: str, content: ArchiveContent) -> None:
    pytest.importorskip(module)
    id_key = derive_id_key(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    session = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    original, _ = session.encrypt_content(content, id_key)
    compressed, ciphertext = session.encrypt_content(content, id_key, compression=codec)
    padded_header, padded_body = session.encrypt_content(content, id_key, compression=codec, pad=True)

    assert compressed.object_id == original.object_id
    assert compressed.length == len(ciphertext) < original.length
    decoded = decrypt_content(_ENCRYPTION_KEY, id_key, compressed, ciphertext, client_id=_CLIENT_ID, key_id=_KEY_ID, expected_id=original.object_id, expected_type=original.object_type)
    assert decoded == (replace(content, compression=codec) if isinstance(content, DataContent) else content)
    assert padded_header.object_id == original.object_id
    assert padded_header.length == padme_size(compressed.length)
    padded = decrypt_content(_ENCRYPTION_KEY, id_key, padded_header, padded_body, client_id=_CLIENT_ID, key_id=_KEY_ID, expected_id=original.object_id, expected_type=original.object_type)
    assert padded == replace(decoded, padding=bytes(padded_header.length - compressed.length))


def test_padme_classes_and_object_size_limit() -> None:
    assert [padme_size(size) for size in (0, 1, 64, 65, 123, 128, 129, 1000)] == [0, 1, 64, 72, 128, 128, 144, 1024]
    assert object_padding(129 - ENCRYPTED_BODY_OVERHEAD, 129) == bytes(15)
    assert object_padding(129 - ENCRYPTED_BODY_OVERHEAD, MAX_OBJECT_BODY_SIZE - 14) == b""


def test_rejects_tampered_body_and_unexpected_object_reference() -> None:
    id_key = derive_id_key(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    session = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    header, body = session.encrypt_content(DataContent(COMPRESSION_NONE, 3, b"abc"), id_key)
    other_header, _ = session.encrypt_content(DataContent(COMPRESSION_NONE, 3, b"def"), id_key)
    tampered = body[:-1] + bytes((body[-1] ^ 1,))
    cases = (
        (body, other_header.object_id, TYPE_DATA, "Unexpected object ID"),
        (body, header.object_id, TYPE_METADATA, "Unexpected object type"),
        (body[:-1], header.object_id, TYPE_DATA, "Invalid encrypted object body length"),
        (tampered, header.object_id, TYPE_DATA, "Object authentication failed"),
    )
    for ciphertext, expected_id, expected_type, message in cases:
        with pytest.raises(ValueError, match=message):
            decrypt_content(_ENCRYPTION_KEY, id_key, header, ciphertext, client_id=_CLIENT_ID, key_id=_KEY_ID, expected_id=expected_id, expected_type=expected_type)


def test_rejects_authenticated_content_with_incorrect_id() -> None:
    id_key = derive_id_key(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    session = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    plaintext = DataContent(COMPRESSION_NONE, 3, b"abc").to_plaintext()
    header = Object(TYPE_DATA, identify_content(id_key, TYPE_DATA, b"different bytes"), len(plaintext) + 52)
    nonce, ciphertext = session.encrypt(header, plaintext)

    with pytest.raises(ValueError, match="Object content does not match its ID"):
        decrypt_content(_ENCRYPTION_KEY, id_key, header, session.session_id + nonce + ciphertext, client_id=_CLIENT_ID, key_id=_KEY_ID, expected_id=header.object_id, expected_type=TYPE_DATA)


@pytest.mark.parametrize(
    ("fields", "error", "message"),
    (
        ({}, KeyError, "hash"),
        ({"hash": "sha512"}, ValueError, "not a valid ObjectIdHash"),
        ({"hash": "blake3"}, ValueError, "Object content does not match its ID"),
    ),
)
def test_authenticated_root_requires_a_supported_hash_matching_its_id(fields: dict[str, object], error: type[Exception], message: str) -> None:
    id_key = derive_id_key(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    writer = WriteSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    reader = ReadSession(_ENCRYPTION_KEY, client_id=_CLIENT_ID, key_id=_KEY_ID)
    root = SnapshotRootContent({"backup_config": {}, **fields})
    header, body = writer.encrypt_content(root, id_key)

    with pytest.raises(error, match=message):
        reader.decrypt_content(header, body, expected_id=header.object_id, expected_type=TYPE_SNAPSHOT)
