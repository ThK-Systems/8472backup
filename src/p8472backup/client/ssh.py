"""Prepare and use the SSH credentials required for client registration."""

import asyncio
import os
import re
import stat
from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from contextlib import suppress
from fcntl import LOCK_EX, flock
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from shutil import copyfileobj
from socket import getfqdn
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import UUID

from p8472backup.client.state import ClientState
from p8472backup.common.ssh_keys import normalize_public_key
from p8472backup.protocol.header import MAX_PUBLIC_KEY_BYTES


_PQC_TYPE = "mldsa44-ed25519"
_LOCAL_HOST_PUBLIC_KEY = Path("/etc/ssh/ssh_host_ed25519_key.pub")


def local_host_public_key() -> bytes:
    """Read the public host key served by the standard local sshd setup."""
    with _LOCAL_HOST_PUBLIC_KEY.open("rb") as stream:
        data = stream.read(MAX_PUBLIC_KEY_BYTES + 1)
    if len(data) > MAX_PUBLIC_KEY_BYTES:
        raise ValueError("Local SSH host public key is too large")
    return normalize_public_key(data)


async def prepare_ssh_connection(server: str, state_path: Path, state: ClientState, *, host_key_fingerprint: str | None = None) -> list[str]:
    """Prepare a key and ask the operator to authorize it before connecting."""
    host_alias = server.removesuffix(".")
    command = _ssh_command(host_alias, state.ip)
    known_hosts = state_path.with_name(f"{state.client_id}.known_hosts")
    command, diagnostic = await _verify_host_key(command, server, host_alias, state.ip, known_hosts, host_key_fingerprint)
    identity = _client_identity(state_path, state.client_id)
    comment = f"backup8472@{getfqdn()}"
    if not identity.exists():
        key_type = "ed25519"
        status, local_keys, _ = await _command_output("ssh", "-Q", "key")
        pqc = f"ssh-{_PQC_TYPE}".encode()
        if status == 0 and pqc in local_keys.splitlines():
            signatures = re.search(rb"server-sig-algs=<([^>]*)>", diagnostic)
            if signatures is not None and pqc in signatures[1].split(b","):
                key_type = _PQC_TYPE
        with TemporaryDirectory(dir=identity.parent, prefix=".ssh-key-") as directory:
            temporary_key = Path(directory) / "key"
            status, _, _ = await _command_output("ssh-keygen", "-q", "-t", key_type, "-C", comment, "-N", "", "-f", str(temporary_key))
            if status != 0:
                raise ValueError(f"Unable to generate an SSH {key_type} key")
            with temporary_key.open("rb") as stream:
                os.fsync(stream.fileno())
            with suppress(FileExistsError):
                os.link(temporary_key, identity)

    _check_ssh_file(identity)
    status, public_key, _ = await _command_output("ssh-keygen", "-y", "-f", str(identity))
    if status != 0:
        raise ValueError(f"Unable to read the public key for SSH identity: {identity}")
    key = normalize_public_key(public_key).decode("ascii")
    print(f'Add to the server account\'s authorized_keys:\n\nrestrict,command="8472backup-connector {state.client_id}" {key} {comment}\n', flush=True)
    try:
        confirmed = input("Has the public key been installed? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        confirmed = False
    if not confirmed:
        raise ValueError("SSH key installation was not confirmed")
    return [*command, "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-i", str(identity), "--", server, "8472backup-connector"]


def registered_ssh_command(state_path: Path, state: ClientState, *, server: str | None = None) -> list[str]:
    """Use the registered identity and existing host trust for an SSH request."""
    identity = _client_identity(state_path, state.client_id)
    _check_ssh_file(identity)
    known_hosts = state_path.with_name(f"{state.client_id}.known_hosts")
    try:
        _check_ssh_file(known_hosts)
    except FileNotFoundError:
        server = (server or state.fqdn or state.ip).removesuffix(".")
        command = _ssh_command(server, state.ip)
    else:
        # The managed host-key entry uses the SSH alias supplied during init.
        with known_hosts.open("rb") as stream:
            alias, separator, _ = stream.read(256).partition(b" ")
        if not separator:
            raise ValueError(f"Invalid managed SSH host key: {known_hosts}")
        server = alias.decode("ascii")
        command = [*_ssh_command(server, state.ip), "-o", f'UserKnownHostsFile="{known_hosts}"']
    return [*command, "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-i", str(identity), "--", server, "8472backup-connector"]


def _ssh_command(host_alias: str, ip: str) -> list[str]:
    if not re.fullmatch(r"[a-zA-Z0-9._:%-]+", host_alias):
        raise ValueError("Invalid SSH host key alias")
    return [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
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
        "-o",
        f"HostName={ip}",
        "-o",
        f"HostKeyAlias={host_alias}",
    ]


def _check_ssh_file(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise PermissionError(f"SSH file must be a regular file owned by the client user with mode 0600: {path}")


def _client_identity(state_path: Path, client_id: UUID) -> Path:
    directory = _ssh_directory()
    identity = directory / f"{client_id}.ssh"
    legacy = state_path.with_name(identity.name)
    if legacy == identity:
        return identity
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flock(directory_fd, LOCK_EX)
        if identity.exists(follow_symlinks=False) or not legacy.exists(follow_symlinks=False):
            return identity

        _check_ssh_file(legacy)
        with legacy.open("rb") as source, NamedTemporaryFile(dir=directory, prefix=".ssh-key-", delete_on_close=False) as output:
            os.fchmod(output.fileno(), 0o600)
            copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
            try:
                os.link(output.name, identity)
            except FileExistsError:
                return identity
        os.fsync(directory_fd)
        legacy.unlink()
        return identity
    finally:
        os.close(directory_fd)


async def _verify_host_key(command: list[str], server: str, alias: str, ip: str, known_hosts: Path, fingerprint: str | None) -> tuple[list[str], bytes]:
    if fingerprint is not None and not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", fingerprint):
        raise ValueError("Expected an OpenSSH SHA256 host key fingerprint")
    trust_option = ["-o", f'UserKnownHostsFile="{known_hosts}"']
    try:
        _check_ssh_file(known_hosts)
    except FileNotFoundError:
        managed = False
    else:
        managed = True
        command = [*command, *trust_option]

    probe_args = ["-v", "-o", "PreferredAuthentications=none", "--", server, "8472backup-connector"]
    _, _, diagnostic = await _command_output(*command, *probe_args)
    if not managed and re.search(rb"No [^\r\n]+ host key is known for [^\r\n]+ and you have requested strict checking\.", diagnostic):
        if fingerprint is None:
            if not ip_address(ip).is_loopback:
                raise ValueError("Unknown SSH host key; provide its verified fingerprint with --host-key-fingerprint")
            try:
                fingerprint = _fingerprint(local_host_public_key().split()[1])
            except OSError as error:
                raise ValueError("Local SSH host key unavailable; provide its verified fingerprint with --host-key-fingerprint") from error

        status, settings, _ = await _command_output(*command, "-G", "--", server)
        port = re.search(rb"^port ([0-9]+)$", settings, re.MULTILINE)
        if status != 0 or port is None:
            raise ValueError("Unable to determine the SSH server port")
        _, keys, _ = await _command_output("ssh-keyscan", "-T", "5", "-p", port[1].decode("ascii"), "--", ip)
        for line in keys.splitlines():
            fields = line.split()
            if len(fields) == 3 and not fields[0].startswith(b"#") and _fingerprint(fields[2]) == fingerprint:
                with NamedTemporaryFile(dir=known_hosts.parent, prefix=".host-key-", delete_on_close=False) as output:
                    os.fchmod(output.fileno(), 0o600)
                    output.write(alias.encode("ascii") + b" " + b" ".join(fields[1:]) + b"\n")
                    output.flush()
                    os.fsync(output.fileno())
                    with suppress(FileExistsError):
                        os.link(output.name, known_hosts)
                break
        else:
            raise ValueError("The SSH server did not present a host key matching the trusted fingerprint")
        _check_ssh_file(known_hosts)
        command = [*command, *trust_option]
        _, _, diagnostic = await _command_output(*command, *probe_args)

    if b"SSH2_MSG_SERVICE_ACCEPT received" not in diagnostic:
        lines = diagnostic.decode(errors="replace").splitlines()
        detail = lines[-1] if lines and lines[-1].isprintable() else "no SSH response"
        raise ValueError(f"SSH host verification failed: {detail}")
    if fingerprint is not None:
        offered = re.search(rb"Server host key: [^ ]+ (SHA256:[A-Za-z0-9+/]+)", diagnostic)
        if offered is None or offered[1].decode("ascii") != fingerprint:
            raise ValueError("The SSH host key does not match the trusted fingerprint")
    return command, diagnostic


def _fingerprint(blob: bytes) -> str:
    try:
        key = b64decode(blob, validate=True)
    except Base64Error:
        return ""
    return "SHA256:" + b64encode(sha256(key).digest()).rstrip(b"=").decode("ascii")


def _ssh_directory() -> Path:
    directory = Path.home() / ".ssh"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PermissionError(f"SSH directory must be owned and writable only by the client user: {directory}")
    return directory


def install_pull_key(server: str, public_key: bytes) -> None:
    """Authorize a server key for the restricted pull command."""
    if not re.fullmatch(r"[a-z0-9.:%_-]+", server):
        raise ValueError("Invalid server name for the pull command")
    key = normalize_public_key(public_key)
    entry = f'restrict,command="8472backup pull {server}" '.encode() + key
    directory = _ssh_directory()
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
