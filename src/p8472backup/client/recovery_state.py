"""Export and recover one client state with an offline HPKE recipient."""

import os
import stat
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PrivateKey, MLKEM768PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, MLKEM768X25519PrivateKey, MLKEM768X25519PublicKey, Suite

from p8472backup.client.state import locked_client_state, parse_client_state


_PRIVATE = b"8472backup recovery private v1\0"
_PUBLIC = b"8472backup recovery public v1\0"
_EXPORT = b"8472backup recovery state v1\0"
_MAX_STATE = 4 * 1024 * 1024
_SUITE = Suite(KEM.MLKEM768_X25519, KDF.HKDF_SHA256, AEAD.AES_256_GCM)


def _read_file(path: Path, limit: int, *, private: bool = False) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected a regular file: {path}")
        if private and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise PermissionError(f"Recovery private key must be accessible only to its owner: {path}")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Recovery file is too large: {path}")
    return data


def _write_new(path: Path, data: bytes) -> None:
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".recovery-", delete_on_close=False) as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            os.link(output.name, path)
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _private_keys(path: Path) -> tuple[MLKEM768PrivateKey, X25519PrivateKey]:
    raw = _read_file(path, len(_PRIVATE) + 64 + 32, private=True)
    if not raw.startswith(_PRIVATE) or len(raw) != len(_PRIVATE) + 64 + 32:
        raise ValueError("Invalid recovery private key format")
    keys = raw[len(_PRIVATE) :]
    return MLKEM768PrivateKey.from_seed_bytes(keys[:64]), X25519PrivateKey.from_private_bytes(keys[64:])


def recovery_keygen(private_path: Path, public_path: Path) -> str:
    """Create an offline key or publish the public part of an existing offline key."""
    if public_path.exists(follow_symlinks=False):
        raise FileExistsError(f"Recovery public key already exists: {public_path}")
    try:
        try:
            mlkem, x25519 = _private_keys(private_path)
        except FileNotFoundError:
            mlkem = MLKEM768PrivateKey.generate()
            x25519 = X25519PrivateKey.generate()
            _write_new(private_path, _PRIVATE + mlkem.private_bytes_raw() + x25519.private_bytes_raw())
        public = _PUBLIC + mlkem.public_key().public_bytes_raw() + x25519.public_key().public_bytes_raw()
    except UnsupportedAlgorithm as error:
        raise ValueError("Recovery state requires ML-KEM-768 support in cryptography") from error
    _write_new(public_path, public)
    return sha256(public).hexdigest()


def export_state(server: str | None, recipient: Path, fingerprint: str, output: Path) -> None:
    """Encrypt the selected server's client state for a verified recipient."""
    raw = _read_file(recipient, len(_PUBLIC) + 1184 + 32)
    if not raw.startswith(_PUBLIC) or len(raw) != len(_PUBLIC) + 1184 + 32:
        raise ValueError("Invalid recovery public key format")
    if sha256(raw).hexdigest() != fingerprint.lower():
        raise ValueError("Recovery public key fingerprint does not match")
    with locked_client_state(server) as (_, state, _):
        plaintext = state.to_toml().encode("utf-8")
    if len(plaintext) > _MAX_STATE:
        raise ValueError("Client state is too large to export")
    keys = raw[len(_PUBLIC) :]
    try:
        public = MLKEM768X25519PublicKey(MLKEM768PublicKey.from_public_bytes(keys[:1184]), X25519PublicKey.from_public_bytes(keys[1184:]))
        ciphertext = _SUITE.encrypt(plaintext, public, info=_EXPORT)
    except UnsupportedAlgorithm as error:
        raise ValueError("Recovery state requires ML-KEM-768 support in cryptography") from error
    _write_new(output, _EXPORT + ciphertext)


def import_state(private_path: Path, source: Path, output: Path) -> None:
    """Decrypt the client state into a new private TOML file."""
    overhead = len(_EXPORT) + KEM.MLKEM768_X25519.enc_length() + 16
    data = _read_file(source, overhead + _MAX_STATE)
    if not data.startswith(_EXPORT) or len(data) <= overhead:
        raise ValueError("Invalid recovery state export format")
    try:
        mlkem, x25519 = _private_keys(private_path)
        plaintext = _SUITE.decrypt(data[len(_EXPORT) :], MLKEM768X25519PrivateKey(mlkem, x25519), info=_EXPORT)
    except InvalidTag as error:
        raise ValueError("Unable to authenticate the recovery state export with this key") from error
    except UnsupportedAlgorithm as error:
        raise ValueError("Recovery state requires ML-KEM-768 support in cryptography") from error
    parse_client_state(plaintext, source=source)
    _write_new(output, plaintext)
