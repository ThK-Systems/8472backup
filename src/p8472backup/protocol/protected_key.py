"""Encode a protected key for repository storage and transfer."""

import re
from base64 import b64decode, b64encode
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Self, cast


KEY_SIZE = 32
SALT_SIZE = 16
NONCE_SIZE = 12
_TAG_SIZE = 16
type Argon2idParameters = tuple[int, int, int]  # Memory in MiB, passes, lanes.

DEFAULT_ARGON2ID: Argon2idParameters = (128, 3, 4)


def parse_argon2id(value: str) -> Argon2idParameters:
    """Parse the memory, pass count, and lanes supplied together."""
    match = re.fullmatch(r"([0-9]+)M,([0-9]+),([0-9]+)", value)
    if match is None:
        raise ValueError("Expected Argon2id parameters as MEMORYM,PASSES,LANES (e.g. 256M,3,4)")
    return int(match[1]), int(match[2]), int(match[3])


def format_argon2id(parameters: Argon2idParameters) -> str:
    """Encode Argon2id parameters in the canonical settings format."""
    memory, passes, lanes = parameters
    return f"{memory}M,{passes},{lanes}"


def validate_argon2id(parameters: Argon2idParameters) -> None:
    """Enforce the repository minimum and Argon2's numeric limits."""
    if any(value < floor for value, floor in zip(parameters, DEFAULT_ARGON2ID, strict=True)):
        raise ValueError("Argon2id parameters must be at least 128M,3,4")
    memory, passes, lanes = parameters
    if memory >= 2**22 or passes >= 2**32 or lanes >= 2**24 or memory * 1024 < 8 * lanes:
        raise ValueError("Argon2id parameters exceed supported memory, pass, or lane limits")


@dataclass(frozen=True)
class ProtectedKey:
    """The public parameters and authenticated ciphertext of a key-domain key."""

    salt: bytes
    nonce: bytes
    ciphertext: bytes
    argon2id: Argon2idParameters = DEFAULT_ARGON2ID

    def __post_init__(self) -> None:
        """Validate the sizes of the binary fields."""
        if (len(self.salt), len(self.nonce), len(self.ciphertext)) != (SALT_SIZE, NONCE_SIZE, KEY_SIZE + _TAG_SIZE):
            raise ValueError("Invalid protected key field length")
        validate_argon2id(self.argon2id)

    def to_record(self) -> dict[str, object]:
        """Encode the binary fields as Base64 in the versioned JSON record."""
        record: dict[str, object] = {"version": 1, "salt": b64encode(self.salt).decode("ascii"), "nonce": b64encode(self.nonce).decode("ascii"), "ciphertext": b64encode(self.ciphertext).decode("ascii")}
        if self.argon2id != DEFAULT_ARGON2ID:
            record.update(version=2, argon2id=format_argon2id(self.argon2id))
        return record

    @classmethod
    def from_record(cls, record: object) -> Self:
        """Decode and validate a JSON record before using or storing it."""
        if not isinstance(record, dict):
            raise ValueError("Invalid protected key record")
        fields = cast(Mapping[object, object], record)
        version = fields.get("version")
        if type(version) is not int or version not in (1, 2):
            raise ValueError("Unsupported protected key record version")
        expected = {"version", "salt", "nonce", "ciphertext"}
        if version == 2:
            expected.add("argon2id")
        if set(fields) != expected:
            raise ValueError("Invalid protected key record")
        argon2id = DEFAULT_ARGON2ID
        if version == 2:
            settings = fields["argon2id"]
            if not isinstance(settings, str):
                raise ValueError("Invalid protected key Argon2id parameters")
            argon2id = parse_argon2id(settings)
            if argon2id == DEFAULT_ARGON2ID or format_argon2id(argon2id) != settings:
                raise ValueError("Invalid protected key Argon2id parameters")
        salt, nonce, ciphertext = fields["salt"], fields["nonce"], fields["ciphertext"]
        if not isinstance(salt, str) or not isinstance(nonce, str) or not isinstance(ciphertext, str):
            raise ValueError("Invalid protected key fields")
        return cls(b64decode(salt, validate=True), b64decode(nonce, validate=True), b64decode(ciphertext, validate=True), argon2id)
