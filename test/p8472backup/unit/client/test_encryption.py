from dataclasses import replace
from uuid import UUID

import pytest
from cryptography.exceptions import InvalidTag

from p8472backup.archive.objects import TYPE_DATA, Object
from p8472backup.client import encryption
from p8472backup.client.encryption import WriteSession, decrypt_object, derive_protection_key, protect_key, unprotect_key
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
    stored_key = ProtectedKey.from_record(protected_key.to_record())
    assert unprotect_key(stored_key, _PASSPHRASE, client_id=_CLIENT_ID, key_id=_KEY_ID) == _ENCRYPTION_KEY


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


@pytest.mark.parametrize("changes", ({"version": 2}, {"unknown": True}, {"salt": 16}, {"nonce": "!"}, {"ciphertext": ""}))
def test_rejects_invalid_protected_key_records(protected_key: ProtectedKey, changes: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        ProtectedKey.from_record(protected_key.to_record() | changes)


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
