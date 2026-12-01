"""Validate the public SSH keys used for registration."""

from base64 import b64decode
from binascii import Error as Base64Error


_PUBLIC_KEY_TYPES = (b"ssh-ed25519", b"ssh-mldsa44-ed25519")


def normalize_public_key(data: bytes) -> bytes:
    """Return one OpenSSH algorithm and public key blob without its comment."""
    data = data.strip()
    words = data.split(maxsplit=2)
    if len(words) < 2 or words[0] not in _PUBLIC_KEY_TYPES or b"\n" in data or b"\r" in data:
        raise ValueError("Expected one Ed25519 or ML-DSA/Ed25519 public key")
    algorithm, blob = words[:2]
    try:
        decoded = b64decode(blob, validate=True)
    except Base64Error:
        raise ValueError("Invalid SSH public key") from None
    prefix = len(algorithm).to_bytes(4, "big") + algorithm
    if not decoded.startswith(prefix) or len(decoded) <= len(prefix):
        raise ValueError("Invalid SSH public key")
    return b" ".join((algorithm, blob))
