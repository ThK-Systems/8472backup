"""Encode and decode the fixed protocol header."""

from asyncio import StreamReader
from dataclasses import dataclass
from enum import IntEnum
from struct import Struct
from typing import Self


PROTOCOL_VERSION = 1
NO_SUB_ACTION = 0
MAX_VERSION_BYTES = 256
_HEADER = Struct("!HHHIQ")


class Action(IntEnum):
    """Define the action codes used in protocol headers."""

    VERSION = 1


@dataclass(frozen=True)
class FrameHeader:
    """Describe a frame and correlate it with its request."""

    protocol_version: int
    action: int
    sub_action: int
    request_id: int
    payload_length: int

    def to_bytes(self) -> bytes:
        """Encode the header in network byte order."""
        return _HEADER.pack(self.protocol_version, self.action, self.sub_action, self.request_id, self.payload_length)

    @classmethod
    async def read_from(cls, reader: StreamReader) -> Self:
        """Read the fixed header before consuming any payload."""
        return cls(*_HEADER.unpack(await reader.readexactly(_HEADER.size)))
