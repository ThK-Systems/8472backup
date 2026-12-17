"""Prepare and use the SSH credentials required for client registration."""

import asyncio
import re
from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from contextlib import suppress
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from socket import getfqdn
from subprocess import DEVNULL, TimeoutExpired, run

from p8472backup.client.state import ClientState
from p8472backup.common.ssh_keys import CLIENT_SSH_IDENTITY, check_private_key, ensure_ssh_key_pair, known_host_entries, normalize_public_key, pin_known_host, ssh_command, ssh_directory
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


async def verify_ssh_host(server: str, state: ClientState, *, ssh_config: Path | None = None) -> tuple[str, list[str], bytes]:
    """Verify the host before preparing the client identity for registration."""
    server, host_alias, known_hosts = await asyncio.to_thread(_server_host, state, server)
    pinned = not state.ssh_preconfigured and host_alias != server
    port = None
    pin_alias = None
    if not state.ssh_preconfigured and not pinned:
        if server.lower() == (state.fqdn or state.ip).lower():
            host_alias, port, pinned = await asyncio.to_thread(_endpoint_pin, server, state.ip, known_hosts, ssh_config)
            if not pinned:
                pin_alias = host_alias
        else:
            # Retain the SSH destination when the supplied name differs from the saved server name.
            pin_alias = f"8472backup-server-{state.client_id}"
    command, diagnostic = await _verify_host_key(server, host_alias, state.ip, known_hosts, pin_alias=pin_alias, ssh_config=ssh_config, pinned=pinned, port=port)
    return server, command, diagnostic


async def prepare_ssh_connection(server: str, state: ClientState, command: list[str], diagnostic: bytes, *, ssh_config: Path | None = None) -> list[str]:
    """Prepare the client identity and request its authorization on the verified host."""
    if ssh_config is None:
        key_type = "ed25519"
        if not (ssh_directory() / CLIENT_SSH_IDENTITY).exists(follow_symlinks=False):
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
    status, settings, _ = await _command_output(*command, "-G", *remote_args)
    user = re.search(rb"^user (\S+)\r?$", settings, re.MULTILINE)
    if status != 0 or user is None:
        raise ValueError(f"Unable to determine the SSH login user for {state.fqdn or server}")
    print(
        f"\nAdd to the SERVER '{state.fqdn or server}' {user[1].decode()} account's authorized_keys:\n\nrestrict,command=\"8472backup-connector {state.client_id}\" {key}\n",
        flush=True,
    )
    try:
        confirmed = input("Has the public key been installed? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        confirmed = False
    if not confirmed:
        raise ValueError("SSH key installation was not confirmed")
    return [*command, *remote_args]


def registered_ssh_command(state: ClientState, *, server: str | None = None, ssh_config: Path | None = None) -> list[str]:
    """Use the registered identity and existing host trust for an SSH request."""
    server, host_alias, known_hosts = _server_host(state, server if state.ssh_preconfigured else None)
    port = None
    if not state.ssh_preconfigured and host_alias == server:
        host_alias, port, pinned = _endpoint_pin(server, state.ip, known_hosts, ssh_config)
        if not pinned:
            raise ValueError(f"No pinned SSH host key for {host_alias}")
    command = ssh_command(host_alias, state.ip, ssh_config=ssh_config, pinned_hosts=None if state.ssh_preconfigured else known_hosts, port=port)
    if ssh_config is None and not state.ssh_preconfigured:
        identity = known_hosts.parent / CLIENT_SSH_IDENTITY
        if identity.exists(follow_symlinks=False):
            check_private_key(identity)
            command.extend(("-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-i", str(identity)))
    return [*command, "--", server, "8472backup-connector"]


def _server_host(state: ClientState, server: str | None) -> tuple[str, str, Path]:
    server = (server or state.fqdn or state.ip).removesuffix(".")
    if state.ssh_preconfigured:
        return server, server, Path.home() / ".ssh" / "known_hosts"

    known_hosts = ssh_directory() / "known_hosts"
    pin_alias = f"8472backup-server-{state.client_id}"
    entries = known_host_entries(known_hosts, pin_alias)
    for entry in entries:
        # A managed entry associates the regular SSH destination with its repository alias.
        fields = entry.split()
        names = fields[0].decode("ascii").split(",")
        if len(names) == 2 and names[1] == pin_alias and re.fullmatch(r"[a-zA-Z0-9._:%-]+", names[0]):
            if any(other.startswith(b"@") or other.split()[1:3] != fields[1:3] for other in entries):
                raise ValueError(f"Conflicting SSH host keys for {pin_alias}")
            return names[0], pin_alias, known_hosts
    if entries:
        raise ValueError(f"No valid pinned SSH host key for {pin_alias}")
    return server, server, known_hosts


def _endpoint_pin(server: str, ip: str, known_hosts: Path, ssh_config: Path | None) -> tuple[str, int, bool]:
    """Resolve the SSH port and check for an exact pin for that endpoint."""
    command = ssh_command(server, ip, ssh_config=ssh_config)
    try:
        settings = run([*command, "-G", "--", server], stdin=DEVNULL, capture_output=True, timeout=5, check=False)  # noqa: S603
    except TimeoutExpired as error:
        raise ValueError("Unable to determine the SSH server port") from error
    value = re.search(rb"^port ([0-9]+)$", settings.stdout, re.MULTILINE)
    if settings.returncode != 0 or value is None:
        raise ValueError("Unable to determine the SSH server port")
    port = int(value[1])
    endpoint = server.lower() if port == 22 else f"[{server.lower()}]:{port}"
    entries = known_host_entries(known_hosts, endpoint)
    for entry in entries:
        names = entry.split()[0].lower()
        if not names.startswith(b"|1|") and endpoint.encode("ascii") not in names.split(b","):
            raise ValueError(f"Conflicting SSH host keys for {endpoint}")
    return endpoint, port, bool(entries)


async def _verify_host_key(
    server: str,
    alias: str,
    ip: str,
    known_hosts: Path,
    *,
    pin_alias: str | None,
    ssh_config: Path | None = None,
    pinned: bool = False,
    port: int | None = None,
) -> tuple[list[str], bytes]:
    fingerprint: str | None = None
    command = ssh_command(alias, ip, ssh_config=ssh_config, pinned_hosts=known_hosts if pinned else None, port=port)
    probe_args = ["-v", "-o", "PreferredAuthentications=none", "--", server, "8472backup-connector"]
    _, _, diagnostic = await _command_output(*command, *probe_args)
    if pin_alias is not None:
        if b"SSH2_MSG_SERVICE_ACCEPT received" in diagnostic:
            offered = _HOST_KEY_FINGERPRINT.search(diagnostic)
            if offered is None:
                raise ValueError("Unable to read the SSH host key fingerprint")
            fingerprint = offered[2].decode("ascii")
        elif not re.search(rb"No [^\r\n]+ host key is known for [^\r\n]+ and you have requested strict checking\.", diagnostic):
            lines = diagnostic.decode(errors="replace").splitlines()
            raise ValueError(f"SSH host verification failed: {lines[-1] if lines and lines[-1].isprintable() else 'no SSH response'}")
        elif ip_address(ip).is_loopback:
            try:
                fingerprint = _fingerprint(local_host_public_key().split()[1])
            except OSError as error:
                raise ValueError("Local SSH host key unavailable. Add the verified server key to known_hosts before initializing.") from error
        else:
            offered = _HOST_KEY_FINGERPRINT.search(diagnostic)
            if offered is None:
                raise ValueError("Unable to read the SSH host key fingerprint")
            algorithm, fingerprint = (field.decode("ascii") for field in offered.groups())
            try:
                confirmed = input(f"\nVerify the {algorithm} host key fingerprint for {server} on the server console.\nTrust {fingerprint}? [y/N] ").strip().lower() in ("y", "yes")
            except EOFError:
                confirmed = False
            if not confirmed:
                raise ValueError("SSH host key fingerprint was not confirmed")

        if port is None:
            status, settings, _ = await _command_output(*command, "-G", "--", server)
            value = re.search(rb"^port ([0-9]+)$", settings, re.MULTILINE)
            if status != 0 or value is None:
                raise ValueError("Unable to determine the SSH server port")
            port = int(value[1])
        _, keys, _ = await _command_output("ssh-keyscan", "-T", "5", "-p", str(port), "--", ip)
        aliases = (alias,) if alias == pin_alias else (alias, pin_alias)
        for line in keys.splitlines():
            fields = line.split()
            if len(fields) == 3 and not fields[0].startswith(b"#") and _fingerprint(fields[2]) == fingerprint:
                await asyncio.to_thread(pin_known_host, known_hosts, aliases, b" ".join(fields[1:]))
                break
        else:
            raise ValueError("The SSH server did not present a host key matching the trusted fingerprint")
        command = ssh_command(pin_alias, ip, ssh_config=ssh_config, pinned_hosts=known_hosts, port=port)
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
