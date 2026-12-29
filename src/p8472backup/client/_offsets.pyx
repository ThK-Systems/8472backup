"""Locate encrypted mount records in an anonymous file. Authenticate them on use."""

import os

from libc.stdint cimport uint32_t, uint64_t

from p8472backup.archive.objects import ENCRYPTED_BODY_OVERHEAD, FORMAT_VERSION, HEADER_SIZE, OBJECT_ID_SIZE, TYPE_METADATA


# Slots are private to the process. A frame is at most 1 MiB, so its record
# lengths fit in 24 bits. The low 40 bits address the original encrypted bytes.
cdef uint64_t OFFSET_MASK = (<uint64_t>1 << 40) - 1
cdef int HEADER = HEADER_SIZE, KIND = TYPE_METADATA, VERSION = FORMAT_VERSION
cdef int MIN_BODY = ENCRYPTED_BODY_OVERHEAD
cdef int PROBES = 48
if HEADER != 44 or OBJECT_ID_SIZE != 32:
    raise ValueError("Unexpected archive record layout")


cdef inline uint32_t _prefix(const unsigned char *oid) noexcept:
    return (<uint32_t>oid[0] << 24) | (oid[1] << 16) | (oid[2] << 8) | oid[3]


def index_frame(uint64_t[::1] slots not None, bytes frame not None, uint64_t offset):
    """Return False if this frame also needs the SQLite overflow table."""
    cdef Py_ssize_t mask = slots.shape[0] - 1, i = 0, n = len(frame), slot
    cdef int j
    cdef uint64_t size
    cdef const unsigned char *raw = frame
    cdef bint complete = True
    if mask <= 0 or (mask + 1) & mask or n == 0 or n >= 1 << 24:
        raise ValueError("Invalid metadata cache size")
    if offset > OFFSET_MASK - n:
        return False
    while i < n:
        if n - i < HEADER or (raw[i] | raw[i+1] << 8) != KIND or (raw[i+2] | raw[i+3] << 8) != VERSION:
            raise ValueError("Invalid mount metadata record")
        size = 0
        for j in range(7, -1, -1):
            size = (size << 8) | raw[i+36+j]
        if size < MIN_BODY or size > n - i - HEADER:
            raise ValueError("Invalid mount metadata record")
        size += HEADER
        slot = _prefix(raw + i + 4) & mask
        for j in range(PROBES):
            if slots[slot] == 0:
                slots[slot] = (size << 40) | (offset + i)
                break
            slot = (slot + 1) & mask
        else:
            complete = False
        i += size
    return complete


def lookup(const uint64_t[::1] slots not None, int fd, bytes oid not None):
    """Compare the complete ID, including on prefix collisions."""
    cdef Py_ssize_t mask = slots.shape[0] - 1, slot
    cdef uint64_t entry
    cdef int i
    if len(oid) != 32 or mask <= 0 or (mask + 1) & mask:
        raise ValueError("Invalid metadata cache lookup")
    slot = _prefix(oid) & mask
    for i in range(PROBES):
        entry = slots[slot]
        if not entry:
            return None
        record = os.pread(fd, entry >> 40, entry & OFFSET_MASK)
        if len(record) != entry >> 40:
            raise OSError("Truncated encrypted metadata cache")
        if record[4:36] == oid:
            return record
        slot = (slot + 1) & mask
    return None
