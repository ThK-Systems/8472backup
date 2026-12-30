"""Encode and decode the fixed protocol header."""

from asyncio import StreamReader
from dataclasses import dataclass
from enum import IntEnum
from struct import Struct
from typing import Self


PROTOCOL_VERSION = 4
NO_SUB_ACTION = 0
ERROR_SUB_ACTION = 3
WAIT_SUB_ACTION = 6
MAX_VERSION_BYTES = 256
MAX_INIT_BYTES = 64 * 1024
MAX_PUBLIC_KEY_BYTES = 8192
MAX_PROTECTED_KEY_BYTES = 256
MAX_SET_REQUEST_BYTES = 4096
MAX_LIST_BYTES = 4 * 1024 * 1024
MAX_ERROR_BYTES = 256
MAX_MAINTENANCE_REPORT_BYTES = 128
MAX_METADATA_BATCH_IDS = 16
MAX_METADATA_BATCH_BYTES = 64 * 1024
MAX_DATA_BATCH_IDS = 16
MAX_DATA_BATCH_BYTES = 1024 * 1024
MAX_RECOVERY_BATCH_IDS = 64
MAX_MOUNT_BATCH_IDS = 128
MAX_MOUNT_SCAN_RECORDS = 32_768
MAX_MOUNT_SCAN_BYTES = 16 * 1024**2
MAX_MOUNT_FRAME_BYTES = 1024**2
MOUNT_CURSOR_BYTES = 4
MAX_MOUNT_CHUNKS = 4
MAX_MOUNT_CHUNK_BYTES = 8 * 1024**2 + 1024  # One maximum-size chunk plus its envelope.
MOUNT_SNAPSHOT_UNAVAILABLE = "Snapshot is no longer published"
MOUNT_REPOSITORY_BUSY = "Backup repository is busy; retry later"
MOUNT_READ_FAILED = "Mount request failed"
MAX_MOUNT_IDLE_TIMEOUT = 1800
BACKUP_LOCK_GRACE = 30
BACKUP_CLEANUP_REQUIRED = "An interrupted backup run requires cleanup."
UUID_BYTES = 16
CLIENT_ID_BYTES = UUID_BYTES
BACKUP_FINISH_REPLY_BYTES = UUID_BYTES + 1
SNAPSHOT_INFO_REPLY_BYTES = 8
_HEADER = Struct("!HHHIQ")


class Action(IntEnum):
    """Define the action codes used in protocol headers."""

    VERSION = 1
    INIT = 2
    ADD_SET = 4
    REMOVE_SET = 5
    REMOVE_REPO = 6
    LIST = 7
    BACKUP = 8
    GET_PROTECTED_KEY = 9
    RECOVER = 10
    RESTORE = 11
    PRUNE = 12
    COMPACT = 13
    CHECK = 14
    MOUNT = 15
    CLEANUP = 16
    REPO_INFO = 17
    REMOVE_SNAPSHOT = 18
    SNAPSHOT_INFO = 19


class InitSubAction(IntEnum):
    """Define the local connector preface and init requests."""

    REGISTER = NO_SUB_ACTION
    IDENTIFY = 1
    ERROR = ERROR_SUB_ACTION


class BackupSubAction(IntEnum):
    """Define backup exchanges, including the reply when admission is deferred."""

    START = 1
    ANNOUNCE_OBJECTS = 2
    UPLOAD_OBJECTS = 4
    FINISH = 5
    WAIT = WAIT_SUB_ACTION


class PruneStatus(IntEnum):
    """Report the outcome of pruning after the snapshot commit."""

    OK = 0
    DEFERRED = 1
    FAILED = 2


class RecoverSubAction(IntEnum):
    """Define snapshot selection and catalogue reads."""

    SELECT = 0
    START = 1
    OBJECT = 2
    METADATA_BATCH = 4
    DATA_BATCH = 5
    PAUSE = 7


class CheckSubAction(IntEnum):
    """Define repository checks and the authenticated snapshot reads that follow."""

    REPOSITORY = NO_SUB_ACTION
    START = RecoverSubAction.START
    OBJECT = RecoverSubAction.OBJECT
    SNAPSHOTS = 4
    CONTAINS = 5
    METADATA_BATCH = 7


class MountSubAction(IntEnum):
    """List published snapshots or read encrypted records from the active snapshot."""

    LIST = NO_SUB_ACTION
    ROOT = RecoverSubAction.START
    OBJECT = RecoverSubAction.OBJECT
    METADATA_BATCH = RecoverSubAction.METADATA_BATCH
    DATA_BATCH = RecoverSubAction.DATA_BATCH
    METADATA_SCAN = 7
    CHUNK_BATCH = 8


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
