"""Encode a protected key for repository storage and transfer."""

from base64 import b64decode, b64encode
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Self, cast


KEY_SIZE = 32
SALT_SIZE = 16
NONCE_SIZE = 12
_TAG_SIZE = 16
_VERSION = 1


@dataclass(frozen=True)
class ProtectedKey:
    """The public parameters and authenticated ciphertext of a key-domain key."""

    salt: bytes
    nonce: bytes
    ciphertext: bytes

    def __post_init__(self) -> None:
        """Validate the sizes of the binary fields."""
        if (len(self.salt), len(self.nonce), len(self.ciphertext)) != (SALT_SIZE, NONCE_SIZE, KEY_SIZE + _TAG_SIZE):
            raise ValueError("Invalid protected key field length")

    def to_record(self) -> dict[str, object]:
        """Encode the binary fields as Base64 in the versioned JSON record."""
        return {"version": _VERSION, "salt": b64encode(self.salt).decode("ascii"), "nonce": b64encode(self.nonce).decode("ascii"), "ciphertext": b64encode(self.ciphertext).decode("ascii")}

    @classmethod
    def from_record(cls, record: object) -> Self:
        """Decode and validate a JSON record before using or storing it."""
        if not isinstance(record, dict):
            raise ValueError("Invalid protected key record")
        fields = cast(Mapping[object, object], record)
        if set(fields) != {"version", "salt", "nonce", "ciphertext"}:
            raise ValueError("Invalid protected key record")
        if type(fields["version"]) is not int or fields["version"] != _VERSION:
            raise ValueError("Unsupported protected key record version")
        salt, nonce, ciphertext = fields["salt"], fields["nonce"], fields["ciphertext"]
        if not isinstance(salt, str) or not isinstance(nonce, str) or not isinstance(ciphertext, str):
            raise ValueError("Invalid protected key fields")
        return cls(b64decode(salt, validate=True), b64decode(nonce, validate=True), b64decode(ciphertext, validate=True))
