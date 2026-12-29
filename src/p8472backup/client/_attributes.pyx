"""Validate archived stat fields and populate FUSE attributes."""

import os
import stat

from p8472backup.archive.metacontent import ENTRY_MODES


cpdef object archive_integer(dict metadata, str name, default=None):
    """Read an integer attribute, excluding JSON booleans."""
    value = metadata.get(name, default)
    if type(value) is not int:
        raise ValueError(f"Invalid archived {name}")
    return value


cpdef int archive_permissions(dict metadata) except -1:
    """Decode the regular and special mode bits of an archive entry."""
    cdef int i, digit, bits = 0
    cdef str mode
    value = metadata.get("mode")
    if not isinstance(value, str) or not 1 <= len(value) <= 4:
        raise ValueError("Invalid archived file permissions")
    mode = value
    for i in range(len(mode)):
        digit = ord(mode[i]) - ord("0")
        if not 0 <= digit <= 7:
            raise ValueError("Invalid archived file permissions")
        bits = (bits << 3) | digit
    return bits


cpdef object device_number(dict metadata):
    """Read the major and minor numbers of an archived device node."""
    major = archive_integer(metadata, "major")
    minor = archive_integer(metadata, "minor")
    if not (0 <= major < 2**12 and 0 <= minor < 2**20):
        raise ValueError("Invalid archived device number")
    return os.makedev(major, minor)


def set_attributes(attributes, content, Py_ssize_t symlink_size):
    """Populate an existing FUSE entry without importing the optional FUSE binding."""
    cdef dict metadata = content.metadata
    mtime = archive_integer(metadata, "mtime_ns")
    uid = archive_integer(metadata, "uid") if "uid" in metadata else os.geteuid()
    gid = archive_integer(metadata, "gid") if "gid" in metadata else os.getegid()
    nlink = archive_integer(metadata, "nlink", default=1)
    if not (0 <= uid < 0xFFFFFFFF and 0 <= gid < 0xFFFFFFFF and 0 < nlink < 2**32):
        raise ValueError("Invalid archived owner or link count")
    kind = ENTRY_MODES[str(metadata["type"])]
    cdef object size = 0
    if kind == stat.S_IFREG:
        size = archive_integer(metadata, "size")
        if not 0 <= size < 2**63 or bool(content.chunk_ids) != (size > 0):
            raise ValueError("Invalid archived file size or chunk list")
    elif kind == stat.S_IFLNK:
        size = symlink_size
    elif kind in (stat.S_IFBLK, stat.S_IFCHR):
        attributes.st_rdev = device_number(metadata)
    attributes.st_mode = kind | archive_permissions(metadata)
    attributes.st_uid, attributes.st_gid = uid, gid
    attributes.st_nlink = nlink
    attributes.st_mtime_ns = mtime
    attributes.st_atime_ns = archive_integer(metadata, "atime_ns", default=mtime)
    attributes.st_ctime_ns = archive_integer(metadata, "ctime_ns", default=mtime)
    if "btime_ns" in metadata and hasattr(attributes, "st_birthtime_ns"):
        attributes.st_birthtime_ns = archive_integer(metadata, "btime_ns")
    attributes.st_size = size
    blocks = archive_integer(metadata, "blocks", default=(size + 511) // 512)
    if not 0 <= blocks < 2**63:
        raise ValueError("Invalid archived block count")
    attributes.st_blocks = blocks
