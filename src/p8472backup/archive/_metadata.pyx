# cython: language_level=3
"""Recognize the canonical JSON subset used by ordinary filesystem entries."""

from base64 import b64decode, b64encode
from binascii import unhexlify

from libc.stdint cimport uint64_t

from p8472backup.archive.objects import OBJECT_ID_SIZE


# Reuse field names across entries, as the standard JSON decoder does within a document.
_KEYS = {name.encode("ascii"): name for name in (
    "atime_ns", "blocks", "btime_ns", "ctime_ns", "flags", "gid", "hardlink",
    "major", "minor", "mode", "mtime_ns", "nlink", "path_b64", "size",
    "target_b64", "type", "uid",
)}
_PREFIX = b'{"children":{'
_SEPARATOR = b'},"metadata":{'


cdef Py_ssize_t _end(bytes source, Py_ssize_t pos, Py_ssize_t limit) except -2:
    """Only unescaped printable ASCII can be used verbatim."""
    cdef unsigned char c
    while pos < limit:
        c = source[pos]
        if c == b'"':
            return pos
        if c < 32 or c >= 127 or c == b'\\':
            break
        pos += 1
    return -1


cdef Py_ssize_t _children(bytes source, Py_ssize_t pos, Py_ssize_t limit, dict children) except -2:
    cdef bytes previous = b"", encoded, value, child, name
    cdef Py_ssize_t end, width = 2 * OBJECT_ID_SIZE
    while pos < limit and source[pos] == b'"':
        pos += 1
        end = _end(source, pos, limit)
        if end < 0 or source[end:end + 3] != b'":"':
            return -1
        encoded = source[pos:end]
        if encoded <= previous:
            return -1
        previous = encoded
        pos = end + 3
        end = pos + width
        if end >= limit or source[end] != b'"':
            return -1
        value = source[pos:end]
        try:
            name = b64decode(encoded, validate=True)
            child = unhexlify(value)
        except ValueError:
            return -1
        if b64encode(name) != encoded or child.hex().encode("ascii") != value:
            return -1
        children[name] = child
        pos = end + 1
        if pos >= limit or source[pos] != b',':
            return pos
        pos += 1
    return -1


def decode_canonical(bytes source not None):
    """Return decoded fields only when re-encoding would reproduce every byte."""
    cdef Py_ssize_t limit = len(source) - 2, pos = len(_PREFIX), end
    cdef uint64_t number
    cdef bytes previous = b"", key
    cdef dict metadata = {}, children = {}
    if limit <= pos or not source.startswith(_PREFIX) or not source.endswith(b'}}'):
        return None
    if source[pos] != b'}':
        pos = _children(source, pos, limit, children)
    if pos < 0 or not source.startswith(_SEPARATOR, pos):
        return None
    pos += len(_SEPARATOR)
    while pos < limit and source[pos] == b'"':
        pos += 1
        end = _end(source, pos, limit)
        if end < 0 or source[end:end + 2] != b'":':
            return None
        key = source[pos:end]
        if key <= previous or key not in _KEYS:
            return None
        previous = key
        pos = end + 2
        if pos >= limit:
            return None
        if source[pos] == b'"':
            pos += 1
            end = _end(source, pos, limit)
            if end < 0:
                return None
            value = source[pos:end].decode("ascii")
            pos = end + 1
        elif ord('0') <= source[pos] <= ord('9'):
            end = pos
            number = 0
            while end < limit and ord('0') <= source[end] <= ord('9'):
                # Every unsigned decimal with up to 19 digits fits in uint64_t.
                if end - pos >= 19:
                    return None
                number = number * 10 + (source[end] - ord('0'))
                end += 1
            if end > pos + 1 and source[pos] == ord('0'):
                return None
            value = number
            pos = end
        else:
            return None
        metadata[_KEYS[key]] = value
        if pos == limit:
            return metadata, children
        if source[pos] != b',':
            return None
        pos += 1
    return None
