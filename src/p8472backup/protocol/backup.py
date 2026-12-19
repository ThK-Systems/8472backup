"""Define framing limits and decode fixed-width backup object IDs."""

from p8472backup.archive.objects import OBJECT_ID_SIZE, ObjectId


MAX_ANNOUNCED_OBJECTS = 1024
MAX_ANNOUNCEMENT_BYTES = MAX_ANNOUNCED_OBJECTS * OBJECT_ID_SIZE
MAX_SNAPSHOT_COMMENT_CHARS = 40
MAX_UPLOAD_BATCH_BYTES = 32 * 1024**2


def read_object_ids(payload: bytes) -> tuple[ObjectId, ...]:
    """Decode an object ID batch or an empty response."""
    if len(payload) > MAX_ANNOUNCEMENT_BYTES or len(payload) % OBJECT_ID_SIZE:
        raise ValueError("Invalid object ID batch length")
    return tuple(payload[offset : offset + OBJECT_ID_SIZE] for offset in range(0, len(payload), OBJECT_ID_SIZE))
