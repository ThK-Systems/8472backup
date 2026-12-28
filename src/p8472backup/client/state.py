"""Persist the local identity prepared by the init command."""

import os
import re
import stat
import tomllib
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from fcntl import LOCK_EX, flock
from ipaddress import ip_address
from json import dumps, loads
from pathlib import Path
from secrets import token_urlsafe
from socket import AI_CANONNAME, SOCK_STREAM, getaddrinfo, getfqdn
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4

from p8472backup.archive.objects import ObjectIdHash
from p8472backup.protocol.protected_key import DEFAULT_ARGON2ID, Argon2idParameters, ProtectedKey, format_argon2id, parse_argon2id, validate_argon2id


_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_FQDN = re.compile(rf"(?:{_DNS_LABEL}\.)+{_DNS_LABEL}")
_STATE_DIRECTORY = Path("/var/lib/8472backup/state")
_CLIENT_STATE_SETUP = "Run '8472backup init' for a new repository or restore the existing client state."
_NO_CLIENT_STATE = f"No client state found. {_CLIENT_STATE_SETUP}"


def client_state_directory() -> Path:
    """Return the state directory for the effective local user."""
    if os.geteuid() == 0:
        return _STATE_DIRECTORY
    return Path.home() / ".local/state/8472backup"


@dataclass(frozen=True)
class PendingBackupSet:
    """Keep the request identity and protected key stable across registration retries."""

    id_hash: ObjectIdHash
    key_id: UUID
    set_id: UUID | None = None
    protected_key: ProtectedKey | None = None


@dataclass(frozen=True)
class ClientState:
    """Keep the identity, address and set-to-key assignments of one server."""

    fqdn: str | None
    ip: str
    client_id: UUID
    default_key_id: UUID
    passphrase: str = field(repr=False)
    backup_sets: dict[str, UUID]
    deleted_backup_sets: frozenset[str] = frozenset()
    repository_deleted: bool = False
    backup_set_hashes: dict[str, ObjectIdHash] = field(kw_only=True)
    backup_set_keys: dict[str, UUID] = field(default_factory=dict[str, UUID], kw_only=True)
    pending_backup_sets: dict[str, PendingBackupSet] = field(default_factory=dict[str, PendingBackupSet], kw_only=True)
    ssh_preconfigured: bool = field(default=False, kw_only=True)
    argon2id: Argon2idParameters = field(default=DEFAULT_ARGON2ID, kw_only=True)

    def key_id_for_set(self, set_id: UUID) -> UUID:
        """Find the key domain of an archived set, including retired sets."""
        for name, saved_id in self.backup_sets.items():
            if saved_id == set_id:
                return self.backup_set_keys.get(name, self.default_key_id)
        raise ValueError(f"Backup set is not registered in client state: {set_id}")

    def to_toml(self) -> str:
        """Render the client state using the fixed TOML layout."""
        key_id = str(self.default_key_id)
        lines = ["[server]"]
        if self.fqdn is not None:
            lines.append(f"fqdn = {_quote(self.fqdn)}")
        lines.extend((f"ip = {_quote(self.ip)}", 'mode = "push"'))
        if self.ssh_preconfigured:
            lines.append("ssh_preconfigured = true")
        lines.extend(
            (
                "",
                "[client]",
                f'client_id = "{self.client_id}"',
                f'default_key_id = "{key_id}"',
            )
        )
        if self.repository_deleted:
            lines.append("repository_deleted = true")
        if self.argon2id != DEFAULT_ARGON2ID:
            lines.append(f'argon2id = "{format_argon2id(self.argon2id)}"')
        lines.extend(("", f'[key_domains."{key_id}"]', f"passphrase = {_quote(self.passphrase)}"))
        for domain in sorted(set(self.backup_set_keys.values()) - {self.default_key_id}):
            lines.extend(("", f'[key_domains."{domain}"]', f"passphrase = {_quote(self.passphrase)}"))
        for name, set_id in self.backup_sets.items():
            domain = self.backup_set_keys.get(name, self.default_key_id)
            lines.extend(("", f"[backup_sets.{_quote(name)}]", f'id = "{set_id}"', f'key_id = "{domain}"', f'hash = "{self.backup_set_hashes[name]}"'))
            if name in self.deleted_backup_sets:
                lines.append("deleted = true")
        for name, pending in self.pending_backup_sets.items():
            lines.extend(("", f"[pending_backup_sets.{_quote(name)}]", f'hash = "{pending.id_hash}"', f'key_id = "{pending.key_id}"'))
            if pending.protected_key is not None:
                lines.extend((f'set_id = "{pending.set_id}"', f"protected_key = {_quote(dumps(pending.protected_key.to_record()))}"))
        return "\n".join(lines) + "\n"


@contextmanager
def prepare_client_state(
    server: str,
    backup_sets: tuple[str, ...],
    passphrase: str | None = None,
    *,
    client_id: UUID | None = None,
    id_hash: ObjectIdHash = ObjectIdHash.BLAKE3,
    ssh_preconfigured: bool = False,
    argon2id: Argon2idParameters | None = None,
) -> Iterator[tuple[Path, ClientState, int]]:
    """Prepare state under lock and publish it after the caller writes and registers it."""
    if passphrase == "":
        raise ValueError("Passphrase must not be empty")
    if argon2id is not None:
        validate_argon2id(argon2id)
    fqdn, ip = _resolve_server(server)
    directory = client_state_directory()
    root = directory.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_state_parent(directory)
    directory.mkdir(mode=0o700, exist_ok=True)
    filename = fqdn if fqdn is not None and len(fqdn) <= 255 - len(".toml.pending") else ip
    path = directory / f"{filename}.toml"
    pending = path.with_suffix(".toml.pending")
    try:
        ip_address(server)
    except ValueError:
        literal_ip = False
    else:
        literal_ip = True

    with _locked_directory(directory) as directory_fd:
        if path.exists(follow_symlinks=False):
            raise FileExistsError(f"Client state already exists: {path}")
        ip_path = directory / f"{ip}.toml"
        if ip_path.exists(follow_symlinks=False):
            raise FileExistsError(f"Client state already exists: {ip_path}")
        if literal_ip or filename == ip:
            for existing in directory.glob("*.toml"):
                registered = _read_state(existing)
                if (literal_ip and registered.ip == ip) or (fqdn is not None and registered.fqdn == fqdn):
                    raise FileExistsError(f"Client state already exists: {existing}")
        try:
            state = _read_state(pending)
        except FileNotFoundError:
            state = ClientState(
                fqdn,
                ip,
                client_id or uuid4(),
                uuid4(),
                passphrase if passphrase is not None else token_urlsafe(48),
                {name: uuid4() for name in backup_sets},
                backup_set_hashes=dict.fromkeys(backup_sets, id_hash),
                backup_set_keys={name: uuid4() for name in backup_sets[1:]},
                ssh_preconfigured=ssh_preconfigured,
                argon2id=argon2id or DEFAULT_ARGON2ID,
            )
        else:
            if state.fqdn != fqdn or ((literal_ip or filename == ip) and state.ip != ip):
                raise ValueError(f"Stored server identity does not match the requested server: {pending}")
            if client_id is not None and state.client_id != client_id:
                raise ValueError(f"Configured client ID does not match the pending state: {pending}")
            if state.backup_sets.keys() != set(backup_sets):
                raise ValueError(f"Selected backup sets do not match the pending state: {pending}")
            if any(saved_hash != id_hash for saved_hash in state.backup_set_hashes.values()):
                raise ValueError(f"Requested object ID hash {id_hash} does not match the pending state: {pending}")
            if passphrase is not None and passphrase != state.passphrase:
                raise ValueError(f"Passphrase does not match the pending state: {pending}")
            if argon2id is not None and argon2id != state.argon2id:
                raise ValueError(f"Argon2id parameters do not match the pending state: {pending}")
            if state.ssh_preconfigured != ssh_preconfigured:
                raise ValueError(f"Requested SSH setup does not match the pending state: {pending}")

        yield pending, state, directory_fd
        pending.rename(path)
        os.fsync(directory_fd)


@contextmanager
def locked_client_state(server: str | None) -> Iterator[tuple[Path, ClientState, int]]:
    """Select and read an existing state while holding its directory lock."""
    directory = client_state_directory()
    with ExitStack() as stack:
        try:
            _check_state_parent(directory)
            directory_fd = stack.enter_context(_locked_directory(directory))
        except FileNotFoundError as error:
            raise ValueError(_NO_CLIENT_STATE) from error
        paths = sorted(path for path in directory.iterdir() if path.suffix == ".toml")
        if not paths:
            raise ValueError(_NO_CLIENT_STATE)
        selected = _select_client_state(paths, server)
        if selected is None:
            raise ValueError(f"No client state for server {server}. Check '8472backup server-list'. {_CLIENT_STATE_SETUP}")
        path, state = selected
        yield path, state, directory_fd


def registered_servers(*, active_only: bool = False, require_state: bool = False) -> list[str]:
    """Return saved server addresses in order, optionally excluding retired repos."""
    directory = client_state_directory()
    with ExitStack() as stack:
        try:
            _check_state_parent(directory)
            stack.enter_context(_locked_directory(directory))
        except FileNotFoundError as error:
            if require_state:
                raise ValueError(_NO_CLIENT_STATE) from error
            return []
        paths = [path for path in directory.iterdir() if path.suffix == ".toml"]
        if require_state and not paths:
            raise ValueError(_NO_CLIENT_STATE)
        states = (_read_state(path) for path in paths)
        return sorted(state.fqdn or state.ip for state in states if not active_only or not state.repository_deleted)


def config_server_names(server: str | None) -> tuple[str | None, str | None]:
    """Read the saved FQDN and IP for a preview, or use the supplied override name."""
    if server is None:
        return None, None
    directory = client_state_directory()
    try:
        _check_state_directory(directory, directory.lstat())
        _check_state_parent(directory)
        paths = sorted(path for path in directory.iterdir() if path.suffix == ".toml")
    except FileNotFoundError:
        return server, None
    selected = _select_client_state(paths, server)
    if selected is None:
        return server, None
    _, state = selected
    return state.fqdn, state.ip


def _select_client_state(paths: list[Path], server: str | None) -> tuple[Path, ClientState] | None:
    """Select a saved server, preferring the state file named after its FQDN."""
    if not paths:
        return None
    if server is None:
        if len(paths) != 1:
            raise ValueError("Multiple client state files found; specify --server")
        return paths[0], _read_state(paths[0])

    fqdn = _as_fqdn(server)
    if fqdn is not None:
        path = paths[0].with_name(f"{fqdn}.toml")
        if path in paths:
            state = _read_state(path)
            if state.fqdn == fqdn:
                return path, state

    try:
        ip = str(ip_address(server))
    except ValueError:
        ip = None
    matches: list[tuple[Path, ClientState]] = []
    for path in paths:
        state = _read_state(path)
        if (fqdn is not None and state.fqdn == fqdn) or (ip is not None and state.ip == ip):
            matches.append((path, state))
    if len(matches) > 1:
        raise ValueError(f"Multiple client state files match {server}; specify the server FQDN")
    return matches[0] if matches else None


@contextmanager
def _locked_directory(directory: Path) -> Iterator[int]:
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check_state_directory(directory, os.fstat(directory_fd))
        flock(directory_fd, LOCK_EX)
        yield directory_fd
    finally:
        os.close(directory_fd)


def _check_state_directory(path: Path, info: os.stat_result) -> None:
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise PermissionError(f"State directory must be owned by the client user with mode 0700: {path}")


def _check_state_parent(directory: Path) -> None:
    parent = directory.parent
    info = parent.lstat()
    if directory == _STATE_DIRECTORY:
        _check_state_directory(parent, info)
    elif not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PermissionError(f"State directory parent must be owned and writable only by the client user: {parent}")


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


def write_client_state(path: Path, state: ClientState, directory_fd: int, *, replace_existing: bool = False) -> None:
    """Persist state atomically under its directory lock."""
    try:
        content = state.to_toml().encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Client state requires valid UTF-8 text") from None
    with NamedTemporaryFile(dir=path.parent, prefix=".client-", delete_on_close=False) as output:
        os.fchmod(output.fileno(), 0o600)
        output.write(content)
        output.flush()
        os.fsync(output.fileno())
        if replace_existing:
            os.replace(output.name, path)
        else:
            os.link(output.name, path)
    os.fsync(directory_fd)


def _read_state(path: Path) -> ClientState:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise PermissionError(f"Client state must be a regular file owned by the client user with mode 0600: {path}")
        return parse_client_state(stream.read(), source=path)


def parse_client_state(content: bytes, *, source: Path) -> ClientState:
    """Validate a saved client state before using or publishing it."""
    try:
        data = tomllib.loads(content.decode("utf-8"))
        server = data["server"]
        client = data["client"]
        argon2id = parse_argon2id(client["argon2id"]) if "argon2id" in client else DEFAULT_ARGON2ID
        validate_argon2id(argon2id)
        repository_deleted = client.get("repository_deleted", False)
        if not isinstance(repository_deleted, bool):
            raise ValueError
        ssh_preconfigured = server.get("ssh_preconfigured", False)
        if server["mode"] != "push" or not isinstance(ssh_preconfigured, bool):
            raise ValueError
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
        backup_set_keys: dict[str, UUID] = {}
        backup_set_hashes: dict[str, ObjectIdHash] = {}
        deleted_backup_sets: set[str] = set()
        for name, entry in data["backup_sets"].items():
            set_key = UUID(entry["key_id"])
            if data["key_domains"][str(set_key)]["passphrase"] != passphrase:
                raise ValueError
            if set_key != default_key_id:
                backup_set_keys[name] = set_key
            deleted = entry.get("deleted", False)
            if not isinstance(deleted, bool):
                raise ValueError
            if deleted:
                deleted_backup_sets.add(name)
            backup_sets[name] = UUID(entry["id"])
            backup_set_hashes[name] = ObjectIdHash(entry["hash"])
        pending_backup_sets: dict[str, PendingBackupSet] = {}
        for name, value in data.get("pending_backup_sets", {}).items():
            domain = UUID(value["key_id"])
            id_hash = ObjectIdHash(value["hash"])
            if "protected_key" in value:
                set_id = UUID(value["set_id"])
                protected = ProtectedKey.from_record(loads(value["protected_key"]))
                pending_backup_sets[name] = PendingBackupSet(id_hash, domain, set_id, protected)
            else:
                pending_backup_sets[name] = PendingBackupSet(id_hash, domain)
        if pending_backup_sets.keys() & backup_sets.keys():
            raise ValueError
        return ClientState(
            fqdn,
            str(ip_address(ip)),
            UUID(client["client_id"]),
            default_key_id,
            passphrase,
            backup_sets,
            frozenset(deleted_backup_sets),
            repository_deleted,
            backup_set_hashes=backup_set_hashes,
            backup_set_keys=backup_set_keys,
            pending_backup_sets=pending_backup_sets,
            ssh_preconfigured=ssh_preconfigured,
            argon2id=argon2id,
        )
    except AttributeError, KeyError, RecursionError, TypeError, ValueError:
        raise ValueError(f"Invalid client state: {source}") from None
