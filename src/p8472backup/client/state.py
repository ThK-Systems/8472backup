"""Persist the local identity prepared by the init command."""

import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from ipaddress import ip_address
from json import dumps
from pathlib import Path
from secrets import token_urlsafe
from socket import AI_CANONNAME, SOCK_STREAM, getaddrinfo, getfqdn
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4


_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_FQDN = re.compile(rf"(?:{_DNS_LABEL}\.)+{_DNS_LABEL}")
_STATE_DIRECTORY = Path("/var/lib/8472backup/state")


@dataclass(frozen=True)
class ClientState:
    """Keep the identity, address and shared key domain of one server."""

    fqdn: str | None
    ip: str
    client_id: UUID
    default_key_id: UUID
    passphrase: str = field(repr=False)
    backup_sets: dict[str, UUID]

    def to_toml(self) -> str:
        """Render the client state using the fixed TOML layout."""
        key_id = str(self.default_key_id)
        lines = ["[server]"]
        if self.fqdn is not None:
            lines.append(f"fqdn = {_quote(self.fqdn)}")
        lines.extend(
            (
                f"ip = {_quote(self.ip)}",
                "",
                "[client]",
                f'client_id = "{self.client_id}"',
                f'default_key_id = "{key_id}"',
                "",
                f'[key_domains."{key_id}"]',
                f"passphrase = {_quote(self.passphrase)}",
            )
        )
        for name, set_id in self.backup_sets.items():
            lines.extend(("", f"[backup_sets.{_quote(name)}]", f'id = "{set_id}"', f'key_id = "{key_id}"'))
        return "\n".join(lines) + "\n"


def prepare_client_state(server: str, backup_sets: tuple[str, ...], passphrase: str | None = None, *, dev: bool) -> tuple[Path, ClientState]:
    """Create the client state once or reuse a matching existing file."""
    if passphrase == "":
        raise ValueError("Passphrase must not be empty")
    fqdn, ip = _resolve_server(server)
    directory = Path.home() / ".state" / "8472backup" if dev else _STATE_DIRECTORY
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PermissionError(f"State directory must be owned and writable only by the client user: {directory}")
    filename = fqdn if fqdn is not None and len(fqdn) <= 250 else ip
    path = directory / f"{filename}.toml"

    try:
        state = _read_state(path)
    except FileNotFoundError:
        state = ClientState(fqdn, ip, uuid4(), uuid4(), passphrase if passphrase is not None else token_urlsafe(48), {name: uuid4() for name in backup_sets})
        try:
            _create_state(path, state)
        except FileExistsError:
            state = _read_state(path)

    try:
        ip_address(server)
    except ValueError:
        literal_ip = False
    else:
        literal_ip = True
    if state.fqdn != fqdn or ((literal_ip or filename == ip) and state.ip != ip):
        raise ValueError(f"Stored server identity does not match the requested server: {path}")
    if state.backup_sets.keys() != set(backup_sets):
        raise ValueError(f"Selected backup sets do not match the existing state: {path}")
    if passphrase is not None and passphrase != state.passphrase:
        raise ValueError(f"Passphrase does not match the existing state: {path}")
    return path, state


def _resolve_server(server: str) -> tuple[str | None, str]:
    if not server or server != server.strip():
        raise ValueError("Expected a backup server name or IP address")
    addresses = getaddrinfo(server, None, type=SOCK_STREAM, flags=AI_CANONNAME)
    if not addresses:
        raise ValueError("Backup server has no IP address")
    _, _, _, canonical, address = addresses[0]
    host = address[0]
    if len(address) == 4 and address[3]:
        host = f"{host}%{address[3]}"
    ip = str(ip_address(host))
    return _as_fqdn(server) or _as_fqdn(canonical) or _as_fqdn(getfqdn(ip)), ip


def _as_fqdn(name: str) -> str | None:
    name = name.removesuffix(".").lower()
    if len(name) <= 253 and _FQDN.fullmatch(name) and not name.rsplit(".", 1)[-1].isdigit():
        return name
    return None


def _quote(value: str) -> str:
    # JSON's escapes for these strings also work in TOML basic strings.
    return dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def _create_state(path: Path, state: ClientState) -> None:
    try:
        content = state.to_toml().encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Client state requires valid UTF-8 text") from None
    with NamedTemporaryFile(dir=path.parent, prefix=".client-", delete_on_close=False) as output:
        os.fchmod(output.fileno(), 0o600)
        output.write(content)
        output.flush()
        os.fsync(output.fileno())
        os.link(output.name, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_state(path: Path) -> ClientState:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise PermissionError(f"Client state must be a regular file owned by the client user with mode 0600: {path}")
        try:
            data = tomllib.load(stream)
            server = data["server"]
            client = data["client"]
            key = client["default_key_id"]
            passphrase = data["key_domains"][key]["passphrase"]
            if not isinstance(passphrase, str) or not passphrase:
                raise ValueError
            fqdn = server.get("fqdn")
            if fqdn is not None and (not isinstance(fqdn, str) or _as_fqdn(fqdn) != fqdn):
                raise ValueError
            ip = server["ip"]
            if not isinstance(ip, str):
                raise ValueError
            default_key_id = UUID(key)
            backup_sets: dict[str, UUID] = {}
            for name, entry in data["backup_sets"].items():
                if UUID(entry["key_id"]) != default_key_id:
                    raise ValueError
                backup_sets[name] = UUID(entry["id"])
            return ClientState(fqdn, str(ip_address(ip)), UUID(client["client_id"]), default_key_id, passphrase, backup_sets)
        except AttributeError, KeyError, TypeError, ValueError:
            raise ValueError(f"Invalid client state: {path}") from None
