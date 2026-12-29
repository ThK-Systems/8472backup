"""Build and query the snapshot index using complete object IDs."""

from libc.stdint cimport uint32_t, uint64_t
from libc.string cimport memcmp, memcpy

from p8472backup.archive.objects import OBJECT_ID_SIZE


cdef Py_ssize_t ID_SIZE = OBJECT_ID_SIZE
cdef Py_ssize_t RECORD_SIZE = ID_SIZE + 3 * sizeof(uint64_t)


def copy_ids(unsigned char[::1] ids not None, Py_ssize_t first, const unsigned char[::1] records not None):
    """Retain the ID prefix of each verified checkpoint record."""
    cdef Py_ssize_t i, n = records.shape[0] // RECORD_SIZE
    if first < 0 or first > ids.shape[0] // ID_SIZE - n or records.shape[0] % RECORD_SIZE:
        raise ValueError("Invalid location index record block")
    for i in range(n):
        memcpy(&ids[(first + i) * ID_SIZE], &records[i * RECORD_SIZE], ID_SIZE)


cdef inline Py_ssize_t _mask(Py_ssize_t capacity, Py_ssize_t n) except -1:
    if capacity <= n or n > 0xFFFFFFFF or capacity & (capacity - 1):
        raise ValueError("Invalid location index capacity")
    return capacity - 1


cdef inline Py_ssize_t _probe(const unsigned char *oid, const unsigned char *records,
                              Py_ssize_t stride, const uint32_t *buckets,
                              Py_ssize_t mask, Py_ssize_t n) except -1:
    # Same big-endian prefix and one-based record numbers as the writable index.
    cdef uint32_t prefix = (<uint32_t>oid[0] << 24) | (oid[1] << 16) | (oid[2] << 8) | oid[3]
    cdef Py_ssize_t bucket = prefix & mask, position, steps = 0
    while buckets[bucket]:
        position = buckets[bucket] - 1
        if position >= n or steps >= mask:
            raise ValueError("Invalid location index bucket table")
        if memcmp(records + stride * position, oid, ID_SIZE) == 0:
            break
        bucket = (bucket + 1) & mask
        steps += 1
    return bucket


cdef inline Py_ssize_t _stride(Py_ssize_t length, Py_ssize_t n) except -1:
    if length == n * ID_SIZE:
        return ID_SIZE
    if length == n * RECORD_SIZE:
        return RECORD_SIZE
    raise ValueError("Invalid location index records")


def build(index, uint32_t[::1] buckets not None):
    """Populate an empty table, rejecting duplicate checkpoint entries."""
    cdef const unsigned char[::1] records = index._records
    cdef Py_ssize_t n = len(index), i, bucket
    cdef Py_ssize_t mask = _mask(buckets.shape[0], n)
    cdef Py_ssize_t stride = _stride(records.shape[0], n)
    for i in range(n):
        bucket = _probe(&records[i * stride], &records[0], stride, &buckets[0], mask, i)
        if buckets[bucket]:
            raise ValueError("Duplicate object ID in location index")
        buckets[bucket] = i + 1


def find(index, bytes object_id not None):
    """Find a one-based record number or zero in a snapshot index."""
    cdef const unsigned char[::1] records = index._records
    cdef const uint32_t[::1] buckets = index._buckets
    cdef Py_ssize_t n = len(index), mask = _mask(buckets.shape[0], n)
    cdef Py_ssize_t stride = _stride(records.shape[0], n)
    if len(object_id) != ID_SIZE:
        raise ValueError("Invalid location index IDs")
    if n == 0:
        return 0
    return buckets[_probe(object_id, &records[0], stride, &buckets[0], mask, n)]


def mark_catalogue(index, const unsigned char[::1] block not None, unsigned char[::1] seen not None,
                   unsigned char[::1] live):
    """Check one block against a compact or writable index and update its bitmaps."""
    cdef const unsigned char[::1] records = index._records
    cdef const uint32_t[::1] buckets = index._buckets
    cdef Py_ssize_t n = len(index), mask = _mask(buckets.shape[0], n)
    cdef Py_ssize_t stride = _stride(records.shape[0], n)
    cdef Py_ssize_t i, bucket, position, missing = 0, duplicates = 0
    cdef unsigned char bit
    if block.shape[0] % ID_SIZE or seen.shape[0] != (n + 7) // 8:
        raise ValueError("Invalid catalogue buffers")
    if live is not None and live.shape[0] != seen.shape[0]:
        raise ValueError("Invalid live object bitmap")
    if n == 0:
        return block.shape[0] // ID_SIZE, 0
    for i in range(0, block.shape[0], ID_SIZE):
        bucket = _probe(&block[i], &records[0], stride, &buckets[0], mask, n)
        if not buckets[bucket]:
            missing += 1
            continue
        position = buckets[bucket] - 1
        bit = 1 << (position & 7)
        if seen[position >> 3] & bit:
            duplicates += 1
        seen[position >> 3] |= bit
        if live is not None:
            live[position >> 3] |= bit
    return missing, duplicates
