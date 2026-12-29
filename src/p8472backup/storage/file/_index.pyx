"""Build and query the snapshot index using complete object IDs."""

import os

from libc.stdint cimport uint32_t, uint64_t
from libc.string cimport memcmp, memcpy

from p8472backup.archive.objects import FORMAT_VERSION, HEADER_SIZE, MAX_OBJECT_BODY_SIZE, OBJECT_ID_SIZE, TYPE_DATA, TYPE_METADATA, TYPE_SNAPSHOT
from p8472backup.storage.file.packs import HEADER_SIZE as PACK_HEADER_SIZE, Pack


cdef Py_ssize_t ID_SIZE = OBJECT_ID_SIZE
cdef Py_ssize_t RECORD_SIZE = ID_SIZE + 3 * sizeof(uint64_t)
cdef int MAX_OPEN_PACKS = 48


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


cdef inline uint64_t _little64(const unsigned char *p) noexcept:
    cdef uint64_t value = 0
    cdef int i
    for i in range(7, -1, -1):
        value = (value << 8) | p[i]
    return value


def scan_metadata(snapshot, const unsigned char[::1] block not None, dict packs, bytearray frame,
                  flush, Py_ssize_t remaining, Py_ssize_t limit):
    """Read resident index records in catalogue order. Paged indexes use the page reader."""
    index = snapshot._require_index()
    if index._page_source is not None:
        return None
    snapshot._lock.require_held()
    cdef const unsigned char[::1] records = index._records
    cdef const uint32_t[::1] buckets = index._buckets
    cdef const unsigned char[::1] members = snapshot._catalogue_bits
    cdef Py_ssize_t n = len(index), mask = _mask(buckets.shape[0], n)
    cdef Py_ssize_t i, bucket, position, used = 0
    cdef uint64_t pack_id, offset, length, end, body, max_body = MAX_OBJECT_BODY_SIZE
    cdef int fd, kind, version = FORMAT_VERSION, metadata = TYPE_METADATA, data = TYPE_DATA, root = TYPE_SNAPSHOT
    cdef int header = HEADER_SIZE, pack_header = PACK_HEADER_SIZE
    cdef bytes raw
    cdef const unsigned char *p
    if header != 44 or ID_SIZE != 32 or n == 0 or records.shape[0] != n * RECORD_SIZE:
        raise ValueError("Invalid snapshot index layout")
    if block.shape[0] % ID_SIZE or members.shape[0] != (n+7)//8:
        raise ValueError("Invalid catalogue scan buffers")
    for i in range(0, block.shape[0], ID_SIZE):
        bucket = _probe(&block[i], &records[0], RECORD_SIZE, &buckets[0], mask, n)
        position = <Py_ssize_t>buckets[bucket] - 1
        if position < 0 or not (members[position >> 3] & (1 << (position & 7))):
            raise FileNotFoundError("Object is not in the snapshot catalogue")
        p = &records[position * RECORD_SIZE + ID_SIZE]
        pack_id, offset, length = _little64(p), _little64(p+8), _little64(p+16)
        entry = packs.get(pack_id)
        if entry is None:
            # One request owns these descriptors. Never retain one across unlocks.
            if len(packs) >= MAX_OPEN_PACKS:
                packs.pop(next(iter(packs)))[0].close()
            path = snapshot._lock.require_held_for(snapshot._pack_directory / f"{pack_id}.pack")
            source = path.open("rb", buffering=0)
            try:
                pack = Pack.load_header(source)
                entry = (source, source.fileno(), pack_header + pack.body_length)
                packs[pack_id] = entry
            except BaseException:
                source.close()
                raise
        fd, end = entry[1], entry[2]
        if offset < pack_header or offset > end or length < header or length > end - offset:
            raise ValueError("Object location lies outside the pack body")

        # Validate the same fields as Pack.read_record_header and Object.from_header.
        # Most metadata fits in one positioned read. Never allocate a data chunk here.
        raw = os.pread(fd, length if length <= 1024 else header, offset)
        if len(raw) < header:
            raise ValueError("Truncated object header")
        p = raw
        kind = p[0] | p[1] << 8
        body = _little64(p+36)
        if (p[2] | p[3] << 8) != version or (kind != data and kind != metadata and kind != root):
            raise ValueError("Invalid object header")
        if body > max_body or header + body != length or memcmp(p+4, &block[i], ID_SIZE):
            raise ValueError("Invalid indexed pack record")
        if kind == metadata and length <= limit:
            if length > remaining:
                return i // ID_SIZE, used
            if len(frame) + length > limit:
                flush()
            frame.extend(raw)
            if len(raw) < length:
                more = os.pread(fd, length-len(raw), offset+len(raw))
                if len(raw) + len(more) != length:
                    raise ValueError("Truncated metadata record")
                frame.extend(more)
            used += length
            remaining -= length
    return block.shape[0] // ID_SIZE, used
