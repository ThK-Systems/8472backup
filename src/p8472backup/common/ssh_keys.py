"""Validate SSH public keys and manage registered host keys."""

import os
import re
import stat
from base64 import b64decode
from binascii import Error as Base64Error
from fcntl import LOCK_EX, flock
from pathlib import Path
from shutil import which
from subprocess import DEVNULL, CompletedProcess, TimeoutExpired, run
from tempfile import NamedTemporaryFile, TemporaryDirectory

from p8472backup.common.error import InconsistentStateError
from p8472backup.protocol.header import MAX_PUBLIC_KEY_BYTES


SSH_KEY_TYPE = "mldsa44-ed25519"
SSH_KEY_ALGORITHM = f"ssh-{SSH_KEY_TYPE}"
_PUBLIC_KEY_TYPES = (b"ssh-ed25519", SSH_KEY_ALGORITHM.encode("ascii"))
_HOST_KEY_ALIAS = re.compile(r"[a-zA-Z0-9._:%-]+|\[[a-zA-Z0-9._:%-]+\]:[0-9]+")
CLIENT_SSH_IDENTITY = "id_8472backup-client"


def ssh_command(host_alias: str, ip: str, *, ssh_config: Path | None = None, pinned_hosts: Path | None = None, port: int | None = None) -> list[str]:
    """Build the common OpenSSH options for a restricted connection."""
    if not _HOST_KEY_ALIAS.fullmatch(host_alias):
        raise ValueError("Invalid SSH host key alias")
    command = ["ssh", "-l", "_8472backup"]
    if ssh_config is not None:
        command.extend(("-F", str(ssh_config)))
    command.extend(
        (
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "KexAlgorithms=mlkem768x25519-sha256",
            "-o",
            f"HostKeyAlgorithms={SSH_KEY_ALGORITHM}",
            "-o",
            f"PubkeyAcceptedAlgorithms={SSH_KEY_ALGORITHM}",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "UpdateHostKeys=no",
            "-o",
            "FingerprintHash=sha256",
            "-o",
            "ClearAllForwardings=yes",
            "-o",
            "ControlPath=none",
            "-o",
            "ConnectTimeout=10",
        )
    )
    command.extend(("-o", f"HostName={ip}", "-o", f"HostKeyAlias={host_alias}"))
    if port is not None:
        command.extend(("-o", f"Port={port}"))
    if pinned_hosts is not None:
        command.extend(
            (
                "-o",
                f'UserKnownHostsFile="{pinned_hosts}"',
                "-o",
                "GlobalKnownHostsFile=none",
                "-o",
                "KnownHostsCommand=none",
                "-o",
                "VerifyHostKeyDNS=no",
                "-o",
                "CheckHostIP=no",
            )
        )
    return command


def normalize_public_key(data: bytes) -> bytes:
    """Return one OpenSSH algorithm and public key blob without its comment."""
    data = data.strip()
    words = data.split(maxsplit=2)
    if len(words) < 2 or words[0] not in _PUBLIC_KEY_TYPES or b"\n" in data or b"\r" in data:
        raise ValueError("Expected one Ed25519 or ML-DSA/Ed25519 public key")
    algorithm, blob = words[:2]
    try:
        decoded = b64decode(blob, validate=True)
    except Base64Error:
        raise ValueError("Invalid SSH public key") from None
    prefix = len(algorithm).to_bytes(4, "big") + algorithm
    if not decoded.startswith(prefix) or len(decoded) <= len(prefix):
        raise ValueError("Invalid SSH public key")
    return b" ".join((algorithm, blob))


def ssh_directory(*, home: Path | None = None) -> Path:
    """Return the SSH directory of the current service or client account."""
    directory = (Path.home() if home is None else home) / ".ssh"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PermissionError(f"SSH directory must be owned and writable only by the current user: {directory}")
    return directory


def check_private_key(path: Path) -> None:
    """Require a private key file owned by the current user."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise PermissionError(f"SSH file must be a regular file owned by the current user with mode 0600: {path}")


def ensure_ssh_key_pair(name: str, *, comment: str, key_type: str = SSH_KEY_TYPE, directory: Path | None = None) -> tuple[Path, bytes]:
    """Create or reuse an SSH identity and publish its matching public key."""
    directory = ssh_directory() if directory is None else directory
    private = directory / name
    public = private.with_suffix(".pub")
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory_fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise PermissionError(f"SSH directory must be owned and writable only by the current user: {directory}")
        flock(directory_fd, LOCK_EX)
        created = not private.exists(follow_symlinks=False)
        if created:
            if public.exists(follow_symlinks=False):
                raise InconsistentStateError(f"SSH public key exists without its private key: {public}")
            with TemporaryDirectory(dir=directory, prefix=".ssh-key-") as work:
                temporary_key = Path(work) / "key"
                if _ssh_keygen("-q", "-t", key_type, "-C", comment, "-N", "", "-f", str(temporary_key)).returncode != 0:
                    raise ValueError(f"Unable to generate an SSH {key_type} key: {private}")
                check_private_key(temporary_key)
                with temporary_key.open("rb") as stream:
                    os.fsync(stream.fileno())
                os.link(temporary_key, private)
            os.fsync(directory_fd)

        check_private_key(private)
        result = _ssh_keygen("-y", "-f", str(private))
        if result.returncode != 0:
            raise ValueError(f"Unable to read the public key for SSH identity: {private}")
        key = normalize_public_key(result.stdout)
        if key.split(b" ", 1)[0] != f"ssh-{key_type}".encode("ascii"):
            raise ValueError(f"SSH identity {private} must use {key_type}. Provision and authorize a matching key for the existing client UUID.")
        entry = key + b" " + comment.encode("utf-8")
        saved = None
        mode = 0o600
        try:
            fd = os.open(public, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            pass
        else:
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                    raise PermissionError(f"Unsafe SSH public key file: {public}")
                mode = stat.S_IMODE(info.st_mode)
                saved = stream.read(MAX_PUBLIC_KEY_BYTES + 1)
            if len(saved) > MAX_PUBLIC_KEY_BYTES or normalize_public_key(saved) != key:
                raise InconsistentStateError(f"SSH public key does not match the private key: {public}")
        if saved != entry + b"\n":
            write_ssh_file(public, entry + b"\n", directory_fd, mode=mode, replace_existing=saved is not None)
        return private, entry
    finally:
        os.close(directory_fd)


def write_ssh_file(path: Path, content: bytes, directory_fd: int, *, mode: int, replace_existing: bool) -> None:
    """Write an SSH file atomically under its directory lock."""
    with NamedTemporaryFile(dir=path.parent, prefix=".8472backup-ssh-", delete_on_close=False) as output:
        os.fchmod(output.fileno(), mode)
        output.write(content)
        output.flush()
        os.fsync(output.fileno())
        if replace_existing:
            os.replace(output.name, path)
        else:
            os.link(output.name, path)
    os.fsync(directory_fd)


def _ssh_keygen(*args: str) -> CompletedProcess[bytes]:
    ssh_keygen = which("ssh-keygen")
    if ssh_keygen is None:
        raise FileNotFoundError("ssh-keygen was not found in PATH")
    try:
        return run([ssh_keygen, *args], stdin=DEVNULL, capture_output=True, timeout=5, check=False)  # noqa: S603
    except TimeoutExpired as error:
        raise ValueError("ssh-keygen timed out") from error


def known_host_entries(path: Path, alias: str) -> list[bytes]:
    """Find matching entries using OpenSSH's known_hosts matching rules."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return []
    _check_known_hosts(path, info)
    result = _ssh_keygen("-F", alias, "-f", str(path))
    if result.returncode not in (0, 1) or result.stderr:
        raise ValueError(f"Unable to read SSH host keys from {path}")
    return [line for line in result.stdout.splitlines() if not line.startswith(b"#")]


def pin_known_host(path: Path, aliases: tuple[str, ...], key: bytes) -> None:
    """Append a verified host key without overwriting existing SSH trust."""
    key_fields = key.split()
    if not aliases or any(not _HOST_KEY_ALIAS.fullmatch(alias) for alias in aliases) or len(key_fields) != 2 or b"\n" in key or b"\r" in key:
        raise ValueError("Invalid SSH host key entry")
    hosts = ",".join(aliases).encode("ascii")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b") as output:
        _check_known_hosts(path, os.fstat(output.fileno()))
        flock(output.fileno(), LOCK_EX)
        already_pinned = False
        for alias in aliases:
            for entry in known_host_entries(path, alias):
                fields = entry.split()
                if fields[0].startswith(b"@"):
                    raise InconsistentStateError(f"SSH host key for {alias} differs from the pinned key")
                if alias != aliases[-1] and fields[1] != key_fields[0]:
                    continue
                if b" ".join(fields[1:3]) != key:
                    raise InconsistentStateError(f"SSH host key for {alias} differs from the pinned key")
                if len(aliases) == 1 or fields[0] == hosts:
                    already_pinned = True
        if not already_pinned:
            if output.seek(0, os.SEEK_END):
                output.seek(-1, os.SEEK_END)
                if output.read(1) != b"\n":
                    output.write(b"\n")
            output.write(hosts + b" " + key + b"\n")
            output.flush()
        os.fsync(output.fileno())
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _check_known_hosts(path: Path, info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PermissionError(f"Unsafe SSH known_hosts file: {path}")
