"""Read Linux inode attributes and decode their archived representation."""

import ctypes
import errno
import os
from base64 import b64decode, b64encode
from fcntl import ioctl
from pathlib import Path
from struct import Struct, calcsize
from typing import cast


_STATX_BTIME = 0x0800
_STATX_HEADER = Struct("=I")
_STATX_BIRTH_TIME = Struct("=qI")
_STATX_BIRTH_OFFSET = 0x50
_LIBC = ctypes.CDLL(None, use_errno=True)
_STATX = getattr(_LIBC, "statx", None)
_UNSUPPORTED = (errno.ENOSYS, errno.ENOTTY, errno.EOPNOTSUPP)

_FLAGS = Struct("=I")
_GET_FLAGS = 0x80006601 | (calcsize("l") << 16)
_SET_FLAGS = 0x40006602 | (calcsize("l") << 16)
RESTRICTIVE_FLAGS = 0x10 | 0x20  # immutable, append-only
# Transfer the Linux user-settable flags with supported restore semantics.
ARCHIVED_FLAGS = (
    RESTRICTIVE_FLAGS
    | 0x04  # compressed
    | 0x08  # synchronous updates
    | 0x40  # nodump
    | 0x80  # noatime
    | 0x400  # no compression
    | 0x10000  # directory sync
    | 0x800000  # no copy-on-write
)


def open_source(path: Path, flags: int) -> int:
    """Open readable source data without updating its access time when permitted."""
    try:
        return os.open(path, flags | os.O_NOATIME)
    except OSError as error:
        if error.errno not in (errno.EPERM, errno.EACCES, errno.EINVAL, errno.EOPNOTSUPP):
            raise
        return os.open(path, flags)


def birth_time(path: Path, fd: int | None) -> int | None:
    """Return birth time in nanoseconds when the source reports it via statx."""
    if _STATX is None:
        return None
    data = ctypes.create_string_buffer(256)
    if fd is None:
        descriptor, name, flags = -100, os.fsencode(path), 0x100  # AT_FDCWD, AT_SYMLINK_NOFOLLOW
    else:
        descriptor, name, flags = fd, b"", 0x1000  # AT_EMPTY_PATH
    if _STATX(descriptor, name, flags, _STATX_BTIME, data) != 0:
        reason = ctypes.get_errno()
        if reason in _UNSUPPORTED:
            return None
        raise OSError(reason, os.strerror(reason), path)
    if not _STATX_HEADER.unpack_from(data)[0] & _STATX_BTIME:
        return None
    seconds, nanoseconds = _STATX_BIRTH_TIME.unpack_from(data, _STATX_BIRTH_OFFSET)
    return int(seconds) * 10**9 + int(nanoseconds)


def read_xattrs(path: Path, fd: int | None) -> dict[str, str]:
    """Record xattr names and values losslessly, including Linux POSIX ACLs."""
    try:
        names = os.listxattr(path, follow_symlinks=False) if fd is None else os.listxattr(fd)
    except OSError as error:
        if error.errno in _UNSUPPORTED:
            return {}
        raise
    attributes: dict[str, str] = {}
    for name in names:
        value = os.getxattr(path, name, follow_symlinks=False) if fd is None else os.getxattr(fd, name)
        attributes[b64encode(os.fsencode(name)).decode("ascii")] = b64encode(value).decode("ascii")
    return attributes


def decode_xattrs(metadata: dict[str, object]) -> dict[bytes, bytes]:
    """Decode the binary names and values of archived extended attributes."""
    values = metadata.get("xattrs", {})
    if not isinstance(values, dict):
        raise ValueError("Invalid archived extended attributes")
    decoded: dict[bytes, bytes] = {}
    for name, value in cast("dict[object, object]", values).items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError("Invalid archived extended attribute")
        key = b64decode(name, validate=True)
        if not key or b"\0" in key or key in decoded:
            raise ValueError("Invalid archived extended attribute name")
        decoded[key] = b64decode(value, validate=True)
    return decoded


def _inode_flags(fd: int) -> int:
    """Get the Linux flags word for an open regular file or directory."""
    return int(_FLAGS.unpack(ioctl(fd, _GET_FLAGS, bytes(_FLAGS.size)))[0])


def read_flags(fd: int) -> int | None:
    """Return transferable inode flags when the source filesystem supports them."""
    try:
        return _inode_flags(fd) & ARCHIVED_FLAGS
    except OSError as error:
        if error.errno in _UNSUPPORTED:
            return None
        raise


def set_flags(fd: int, flags: int, mask: int) -> None:
    """Update archived flags while retaining unrelated flags of the target inode."""
    try:
        current = _inode_flags(fd)
    except OSError as error:
        if error.errno in _UNSUPPORTED and not flags & mask:
            return
        raise
    requested = (current & ~mask) | (flags & mask)
    if requested != current:
        ioctl(fd, _SET_FLAGS, _FLAGS.pack(requested))
        if (_inode_flags(fd) ^ requested) & mask:
            raise OSError(errno.EOPNOTSUPP, "Filesystem did not retain the requested flags")


def archive_integer(metadata: dict[str, object], name: str, *, default: int | None = None) -> int:
    """Read an integer attribute, excluding JSON booleans."""
    value = metadata.get(name, default)
    if type(value) is not int:
        raise ValueError(f"Invalid archived {name}")
    return value


def archive_permissions(metadata: dict[str, object]) -> int:
    """Decode the regular and special mode bits of an archive entry."""
    mode = metadata.get("mode")
    if not isinstance(mode, str) or not 1 <= len(mode) <= 4 or any(digit not in "01234567" for digit in mode):
        raise ValueError("Invalid archived file permissions")
    return int(mode, 8)


def device_number(metadata: dict[str, object]) -> int:
    """Read the major and minor numbers of an archived device node."""
    major = archive_integer(metadata, "major")
    minor = archive_integer(metadata, "minor")
    if not (0 <= major < 2**12 and 0 <= minor < 2**20):
        raise ValueError("Invalid archived device number")
    return os.makedev(major, minor)


def read_holes(fd: int, size: int) -> list[list[int]]:
    """Record sparse hole boundaries without changing the chunker's logical stream."""
    holes: list[list[int]] = []
    if not size:
        return holes
    offset = 0
    try:
        while offset < size:
            hole = os.lseek(fd, offset, os.SEEK_HOLE)
            if hole >= size:
                break
            data = size
            try:
                data = os.lseek(fd, hole, os.SEEK_DATA)
            except OSError as error:
                if error.errno != errno.ENXIO:
                    raise
            if data <= hole:
                raise OSError("Invalid sparse range reported by filesystem")
            holes.append([hole, min(data, size)])
            offset = data
    except OSError as error:
        if error.errno in (*_UNSUPPORTED, errno.EINVAL):
            return []
        raise
    finally:
        os.lseek(fd, 0, os.SEEK_SET)
    return holes


def decode_holes(metadata: dict[str, object], size: int) -> list[tuple[int, int]]:
    """Validate ordered, disjoint hole ranges within the archived file size."""
    values = metadata.get("holes", [])
    if not isinstance(values, list):
        raise ValueError("Invalid archived sparse ranges")
    holes: list[tuple[int, int]] = []
    end = 0
    for value in cast("list[object]", values):
        if not isinstance(value, list):
            raise ValueError("Invalid archived sparse range")
        pair = cast("list[object]", value)
        if len(pair) != 2:
            raise ValueError("Invalid archived sparse range")
        start, stop = pair
        if type(start) is not int or type(stop) is not int or not end <= start < stop <= size:
            raise ValueError("Invalid archived sparse range")
        holes.append((start, stop))
        end = stop
    return holes
