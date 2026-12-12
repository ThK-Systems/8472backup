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
from socket import getfqdn

from p8472backup.client.state import ClientState
from p8472backup.common.ssh_keys import CLIENT_SSH_IDENTITY, check_private_key, ensure_ssh_key_pair, known_host_entries, normalize_public_key, pin_known_host, ssh_command, ssh_directory, write_ssh_file
from p8472backup.protocol.header import MAX_PUBLIC_KEY_BYTES


_PQC_TYPE = "mldsa44-ed25519"
_LOCAL_HOST_PUBLIC_KEY = Path("/etc/ssh/ssh_host_ed25519_key.pub")
_HOST_KEY_FINGERPRINT = re.compile(rb"^debug1: Server host key: ([A-Za-z0-9@._+-]+) (SHA256:[A-Za-z0-9+/]{43})\r?$", re.MULTILINE)


def local_host_public_key() -> bytes:
    """Read the public host key served by the standard local sshd setup."""
    with _LOCAL_HOST_PUBLIC_KEY.open("rb") as stream:
        data = stream.read(MAX_PUBLIC_KEY_BYTES + 1)
    if len(data) > MAX_PUBLIC_KEY_BYTES:
        raise ValueError("Local SSH host public key is too large")
    return normalize_public_key(data)


async def prepare_ssh_connection(
    server: str,
    state: ClientState,
    *,
    ssh_config: Path | None = None,
    unattended: bool = False,
) -> list[str]:
    """Verify the SSH host and prepare the client identity for registration."""
    server, host_alias, known_hosts = await asyncio.to_thread(_server_host, state, server)
    command = ssh_command(host_alias, state.ip, ssh_config=ssh_config)
    pin_alias = f"8472backup-server-{state.client_id}"
    command, diagnostic = await _verify_host_key(command, server, host_alias, state.ip, known_hosts, pin_alias=pin_alias, unattended=unattended)
    if ssh_config is None:
        key_type = "ed25519"
        if not (known_hosts.parent / CLIENT_SSH_IDENTITY).exists(follow_symlinks=False):
            signatures = re.search(rb"server-sig-algs=<([^>]*)>", diagnostic)
            pqc = f"ssh-{_PQC_TYPE}".encode()
            if signatures is not None and pqc in signatures[1].split(b","):
                status, local_keys, _ = await _command_output("ssh", "-Q", "key")
                if status == 0 and pqc in local_keys.splitlines():
                    key_type = _PQC_TYPE
        comment = f"8472backup-{state.client_id}@{getfqdn()}"
        identity, public_key = await asyncio.to_thread(ensure_ssh_key_pair, CLIENT_SSH_IDENTITY, comment=comment, key_type=key_type)
        key = public_key.decode("utf-8")
        command.extend(("-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-i", str(identity)))
    else:
        key = "<public key for your SSH identity>"
    remote_args = ("--", server, "8472backup-connector")
    if not unattended:
        status, settings, _ = await _command_output(*command, "-G", *remote_args)
        user = re.search(rb"^user (\S+)\r?$", settings, re.MULTILINE)
        if status != 0 or user is None:
            raise ValueError(f"Unable to determine the SSH login user for {server}")
        print(
            f"Add to the SERVER '{state.fqdn or server}' {user[1].decode()} account's authorized_keys:\n\nrestrict,command=\"8472backup-connector {state.client_id}\" {key}\n",
            flush=True,
        )
        try:
            confirmed = input("Has the public key been installed? [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            confirmed = False
        if not confirmed:
            raise ValueError("SSH key installation was not confirmed")
    return [*command, *remote_args]


def registered_ssh_command(state: ClientState, *, server: str | None = None, ssh_config: Path | None = None, preconfigured: bool = False) -> list[str]:
    """Use the registered identity and existing host trust for an SSH request."""
    server, host_alias, known_hosts = _server_host(state, server, preconfigured=preconfigured)
    command = ssh_command(host_alias, state.ip, ssh_config=ssh_config)
    if host_alias != server:
        command.extend(("-o", f'UserKnownHostsFile="{known_hosts}"'))
    if ssh_config is None and not preconfigured:
        identity = known_hosts.parent / CLIENT_SSH_IDENTITY
        if identity.exists(follow_symlinks=False):
            check_private_key(identity)
            command.extend(("-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-i", str(identity)))
    return [*command, "--", server, "8472backup-connector"]


def _server_host(state: ClientState, server: str | None, *, preconfigured: bool = False) -> tuple[str, str, Path]:
    server = (server or state.fqdn or state.ip).removesuffix(".")
    if preconfigured:
        return server, server, Path.home() / ".ssh" / "known_hosts"

    known_hosts = ssh_directory() / "known_hosts"
    pin_alias = f"8472backup-server-{state.client_id}"
    entries = known_host_entries(known_hosts, pin_alias)
    for entry in entries:
        # A managed entry associates the regular SSH destination with its repository alias.
        names = entry.split()[0].decode("ascii").split(",")
        if len(names) == 2 and names[1] == pin_alias and re.fullmatch(r"[a-zA-Z0-9._:%-]+", names[0]):
            server = names[0]
            break
    return server, pin_alias if entries else server, known_hosts


async def _verify_host_key(
    command: list[str],
    server: str,
    alias: str,
    ip: str,
    known_hosts: Path,
    *,
    pin_alias: str | None = None,
    unattended: bool = False,
) -> tuple[list[str], bytes]:
    fingerprint = os.getenv("P8472BACKUP_SSH_HOST_FINGERPRINT") if unattended else None
    if fingerprint is not None and not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", fingerprint):
        raise ValueError("P8472BACKUP_SSH_HOST_FINGERPRINT must contain an OpenSSH SHA256 fingerprint")
    trust_option = ["-o", f'UserKnownHostsFile="{known_hosts}"']
    if alias == pin_alias:
        command = [*command, *trust_option]

    probe_args = ["-v", "-o", "PreferredAuthentications=none", "--", server, "8472backup-connector"]
    _, _, diagnostic = await _command_output(*command, *probe_args)
    if alias != pin_alias and re.search(rb"No [^\r\n]+ host key is known for [^\r\n]+ and you have requested strict checking\.", diagnostic):
        if fingerprint is None:
            if ip_address(ip).is_loopback:
                try:
                    fingerprint = _fingerprint(local_host_public_key().split()[1])
                except OSError as error:
                    raise ValueError("Local SSH host key unavailable. Add the verified server key to known_hosts before initializing.") from error
            elif unattended:
                raise ValueError("Unknown SSH host key. Set P8472BACKUP_SSH_HOST_FINGERPRINT to the verified server fingerprint")
            else:
                offered = _HOST_KEY_FINGERPRINT.search(diagnostic)
                if offered is None:
                    raise ValueError("Unable to read the SSH host key fingerprint")
                algorithm, fingerprint = (field.decode("ascii") for field in offered.groups())
                try:
                    confirmed = input(f"Verify the {algorithm} host key fingerprint for {server} on the server console.\nTrust {fingerprint}? [y/N] ").strip().lower() in ("y", "yes")
                except EOFError:
                    confirmed = False
                if not confirmed:
                    raise ValueError("SSH host key fingerprint was not confirmed")

        status, settings, _ = await _command_output(*command, "-G", "--", server)
        port = re.search(rb"^port ([0-9]+)$", settings, re.MULTILINE)
        if status != 0 or port is None:
            raise ValueError("Unable to determine the SSH server port")
        _, keys, _ = await _command_output("ssh-keyscan", "-T", "5", "-p", port[1].decode("ascii"), "--", ip)
        for line in keys.splitlines():
            fields = line.split()
            if len(fields) == 3 and not fields[0].startswith(b"#") and _fingerprint(fields[2]) == fingerprint:
                aliases = (alias, pin_alias) if pin_alias is not None else (alias,)
                await asyncio.to_thread(pin_known_host, known_hosts, aliases, b" ".join(fields[1:]))
                break
        else:
            raise ValueError("The SSH server did not present a host key matching the trusted fingerprint")
        command = [*command, *trust_option]
        _, _, diagnostic = await _command_output(*command, *probe_args)

    if b"SSH2_MSG_SERVICE_ACCEPT received" not in diagnostic:
        lines = diagnostic.decode(errors="replace").splitlines()
        detail = lines[-1] if lines and lines[-1].isprintable() else "no SSH response"
        raise ValueError(f"SSH host verification failed: {detail}")
    if fingerprint is not None:
        offered = _HOST_KEY_FINGERPRINT.search(diagnostic)
        if offered is None or offered[2].decode("ascii") != fingerprint:
            raise ValueError("The SSH host key does not match the trusted fingerprint")
    return command, diagnostic


def _fingerprint(blob: bytes) -> str:
    try:
        key = b64decode(blob, validate=True)
    except Base64Error:
        return ""
    return "SHA256:" + b64encode(sha256(key).digest()).rstrip(b"=").decode("ascii")


def install_pull_key(server: str, public_key: bytes) -> None:
    """Authorize a server key for the restricted pull command."""
    if not re.fullmatch(r"[a-z0-9.:%_-]+", server):
        raise ValueError("Invalid server name for the pull command")
    key = normalize_public_key(public_key)
    fields = public_key.strip().split(maxsplit=2)
    authorization = f'restrict,command="8472backup pull {server}" '.encode() + key
    entry = authorization + b" " + fields[2] if len(fields) == 3 else authorization
    directory = ssh_directory()
    path = directory / "authorized_keys"
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flock(directory_fd, LOCK_EX)
        existing = b""
        mode = 0o600
        replace_existing = False
        try:
            fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            pass
        else:
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                    raise PermissionError(f"Invalid permissions or owner for {path}")
                existing = stream.read()
                mode = stat.S_IMODE(info.st_mode)
                replace_existing = True
        blob = key.split()[1]
        lines = existing.splitlines(keepends=True)
        matching = [index for index, line in enumerate(lines) if not line.lstrip().startswith(b"#") and blob in line.split()]
        if matching:
            if len(matching) != 1:
                raise ValueError(f"The pull key already has a different entry in {path}")
            index = matching[0]
            current = lines[index].rstrip(b"\r\n")
            if current != authorization and not current.startswith(authorization + b" "):
                raise ValueError(f"The pull key already has a different entry in {path}")
            if entry == authorization or entry == current:
                return
            lines[index] = entry + lines[index][len(current) :]
            content = b"".join(lines)
        else:
            separator = b"\n" if existing and not existing.endswith(b"\n") else b""
            content = existing + separator + entry + b"\n"
        write_ssh_file(path, content, directory_fd, mode=mode, replace_existing=replace_existing)
    finally:
        os.close(directory_fd)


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
