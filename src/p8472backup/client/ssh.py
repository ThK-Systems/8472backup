"""Prepare and use the SSH credentials required for client registration."""

import asyncio
import os
import re
import stat
from base64 import b64decode
from binascii import Error as Base64Error
from contextlib import suppress
from fcntl import LOCK_EX, flock
from pathlib import Path
from socket import getfqdn
from tempfile import TemporaryDirectory

from p8472backup.client.state import ClientState


_PQC_TYPE = "mldsa44-ed25519"
_PUBLIC_KEY_TYPES = (b"ssh-ed25519", b"ssh-mldsa44-ed25519")


async def prepare_ssh_connection(server: str, state_path: Path, state: ClientState) -> list[str]:
    """Prepare a key and ask the operator to authorize it before connecting."""
    host_alias = server.removesuffix(".")
    command = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        f"HostName={state.ip}",
        "-o",
        f"HostKeyAlias={host_alias}",
    ]
    identity = state_path.parent / f"{state.client_id}.ssh"
    comment = f"backup8472@{getfqdn()}"
    if not identity.exists():
        key_type = "ed25519"
        status, local_keys, _ = await _command_output("ssh", "-Q", "key")
        pqc = f"ssh-{_PQC_TYPE}".encode()
        if status == 0 and pqc in local_keys.splitlines():
            _, _, diagnostic = await _command_output(*command, "-v", "-o", "PreferredAuthentications=none", "--", server)
            signatures = re.search(rb"server-sig-algs=<([^>]*)>", diagnostic)
            if signatures is not None and pqc in signatures[1].split(b","):
                key_type = _PQC_TYPE
        with TemporaryDirectory(dir=state_path.parent, prefix=".ssh-key-") as directory:
            temporary_key = Path(directory) / "key"
            status, _, _ = await _command_output("ssh-keygen", "-q", "-t", key_type, "-C", comment, "-N", "", "-f", str(temporary_key))
            if status != 0:
                raise ValueError(f"Unable to generate an SSH {key_type} key")
            with temporary_key.open("rb") as stream:
                os.fsync(stream.fileno())
            with suppress(FileExistsError):
                os.link(temporary_key, identity)

    info = identity.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise PermissionError(f"Invalid permissions or owner for the SSH identity: {identity}")
    status, public_key, _ = await _command_output("ssh-keygen", "-y", "-f", str(identity))
    if status != 0:
        raise ValueError(f"Unable to read the public key for SSH identity: {identity}")
    key = _public_key(public_key).decode("ascii")
    print(f'Add to the server account\'s authorized_keys:\nrestrict,command="8472backup-connector {state.client_id}" {key} {comment}', flush=True)
    try:
        confirmed = input("Has the public key been installed? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        confirmed = False
    if not confirmed:
        raise ValueError("SSH key installation was not confirmed")
    return [*command, "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-i", str(identity), "--", server, "8472backup-connector"]


def install_pull_key(server: str, public_key: bytes) -> None:
    """Authorize a server key for the restricted pull command."""
    if not re.fullmatch(r"[a-z0-9.:%_-]+", server):
        raise ValueError("Invalid server name for the pull command")
    key = _public_key(public_key)
    entry = f'restrict,command="8472backup pull {server}" '.encode() + key
    directory = Path.home() / ".ssh"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PermissionError(f"SSH directory must be owned and writable only by the client user: {directory}")
    path = directory / "authorized_keys"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise PermissionError(f"Invalid permissions or owner for {path}")
        flock(stream.fileno(), LOCK_EX)
        existing = stream.read()
        blob = key.split()[1]
        matching = [line for line in existing.splitlines() if not line.lstrip().startswith(b"#") and blob in line.split()]
        if matching:
            if matching == [entry]:
                return
            raise ValueError(f"The pull key already has a different entry in {path}")
        if existing and not existing.endswith(b"\n"):
            stream.write(b"\n")
        stream.write(entry + b"\n")
        stream.flush()
        os.fsync(stream.fileno())


def _public_key(data: bytes) -> bytes:
    words = data.strip().split(maxsplit=2)
    if len(words) < 2 or words[0] not in _PUBLIC_KEY_TYPES or b"\n" in data.strip() or b"\r" in data.strip():
        raise ValueError("Expected one Ed25519 or ML-DSA/Ed25519 public key")
    algorithm, blob = words[:2]
    try:
        decoded = b64decode(blob, validate=True)
    except Base64Error:
        raise ValueError("Invalid SSH public key") from None
    if not decoded.startswith(len(algorithm).to_bytes(4, "big") + algorithm):
        raise ValueError("Invalid SSH public key")
    return b" ".join((algorithm, blob))


async def _command_output(*command: str) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=20)
        return await process.wait(), stdout, stderr
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
