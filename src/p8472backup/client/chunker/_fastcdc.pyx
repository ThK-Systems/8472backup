"""Find chunk boundaries using the normalized FastCDC scan."""

from hashlib import sha256

cimport cython
from libc.stdint cimport uint64_t


cdef enum:
    _MIN_CHUNK_SIZE = 512 * 1024
    _TARGET_CHUNK_SIZE = 2 * 1024 * 1024
    _MAX_CHUNK_SIZE = 8 * 1024 * 1024

MAX_CHUNK_SIZE = _MAX_CHUNK_SIZE

# FastCDC masks with 23 and 19 set bits for level-2 normalization at 2 MiB.
cdef uint64_t _STRICT_MASK = 0x0000d93777537000
cdef uint64_t _LOOSE_MASK = 0x0000d91707537000
cdef uint64_t _GEAR[256]


cdef void _init_gear():
    """Populate the fixed Gear table reproducibly on every architecture."""
    cdef int value
    for value in range(256):
        _GEAR[value] = int.from_bytes(sha256(bytes([value])).digest()[:8], "big")


_init_gear()

@cython.boundscheck(False)

@cython.wraparound(False)
def cut_offset(const unsigned char[::1] data not None) -> Py_ssize_t:
    """Return the number of bytes in the next chunk of the supplied buffer."""
    cdef Py_ssize_t end = min(data.shape[0], _MAX_CHUNK_SIZE)
    cdef Py_ssize_t target = min(end, _TARGET_CHUNK_SIZE - 1)
    cdef Py_ssize_t cut = end
    cdef Py_ssize_t index
    cdef uint64_t fingerprint = 0

    if end <= _MIN_CHUNK_SIZE:
        return end
    with nogil:

    # Skip bytes before the minimum and allow cuts more readily at the target.
        for index in range(_MIN_CHUNK_SIZE - 1, target):
            fingerprint = (fingerprint << 1) + _GEAR[data[index]]
            if (fingerprint & _STRICT_MASK) == 0:
                cut = index + 1
                break
        else:
            for index in range(target, end):
                fingerprint = (fingerprint << 1) + _GEAR[data[index]]
                if (fingerprint & _LOOSE_MASK) == 0:
                    cut = index + 1
                    break
    return cut
