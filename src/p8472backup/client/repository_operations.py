"""Implement client commands for repositories and backup sets."""

import asyncio
from dataclasses import replace
from json import dumps
from os import getenv, geteuid, link
from os.path import abspath, basename, expanduser
from pathlib import Path
from pwd import getpwuid
from secrets import token_bytes
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4

from p8472backup.archive.objects import ObjectIdHash
from p8472backup.client.config import backup_set_files, find_client_config, find_config_dir, format_backup_set, load_backup_set, require_backup_set_owner, save_server_ssh_config, select_backup_sets, ssh_config_for_server, ssh_config_path
from p8472backup.client.connection import ClientConnection
from p8472backup.client.ssh import prepare_ssh_connection, verify_ssh_host
from p8472backup.client.state import ClientState, PendingBackupSet, config_server_names, locked_client_state, prepare_client_state, registered_servers, write_client_state
from p8472backup.common.config import config_directories
from p8472backup.common.error import InconsistentStateError
from p8472backup.common.log import Log
from p8472backup.common.ssh_keys import CLIENT_SSH_IDENTITY
from p8472backup.common.terminal import display_width
from p8472backup.protocol.header import MAX_ERROR_BYTES, MAX_INIT_BYTES, MAX_LIST_BYTES, MAX_SET_REQUEST_BYTES, UUID_BYTES, Action, InitSubAction
from p8472backup.protocol.protected_key import DEFAULT_ARGON2ID, KEY_SIZE, Argon2idParameters, ProtectedKey, format_argon2id


class RepositoryOperations:
    """Run repository and backup-set commands against the selected server."""

    def init(
        self,
        server: str,
        *,
        selected_sets: list[str] | None,
        passphrase: str | None,
        skip_ssh: bool,
        unattended: bool,
        id_hash: ObjectIdHash = ObjectIdHash.BLAKE3,
        path: str | None = None,
        client_id: UUID | None = None,
        argon2id: Argon2idParameters | None = None,
    ) -> None:
        """Create client state and publish it after repository registration."""
        if argon2id is not None and any(value < floor for value, floor in zip(argon2id, DEFAULT_ARGON2ID, strict=True)):
            Log.warning("Ignoring --argon2id %s: minimum is %s in each field", format_argon2id(argon2id), format_argon2id(DEFAULT_ARGON2ID))
            argon2id = None
        uid = geteuid()
        if not unattended:
            try:
                user = getpwuid(uid).pw_name
            except KeyError:
                user = f"UID {uid}"
            try:
                confirmed = input(f"\nYou are initializing 8472backup as local user '{user}'.\nThis registration belongs to that account.\nContinue? [y/N] ") in ("Y", "y")
            except EOFError:
                confirmed = False
            if not confirmed:
                raise ValueError("Client user was not confirmed")

        directory = find_config_dir() if path is None else next(config_directories(prefer_system_for_root=True))
        if directory is None:
            raise ValueError("No backup sets configured. Use --path PATH to create one.")
        new_set = None
        if path is None:
            sets = select_backup_sets(directory, selected_sets)
        else:
            set_file, contents = self._quick_start_set(directory, path)
            sets = (set_file.stem,)
            if not set_file.exists(follow_symlinks=False):
                new_set = set_file, contents
            else:
                message = f"Backup set configuration already exists: {set_file}"
                if not set_file.is_file():
                    raise FileExistsError(message)
                with set_file.open(encoding="utf-8") as existing:
                    require_backup_set_owner(set_file, existing.fileno())
                    if existing.read() != contents:
                        raise FileExistsError(message)

        ssh_preconfigured = skip_ssh or unattended
        if ssh_preconfigured and client_id is None:
            client_id_text = getenv("P8472BACKUP_CLIENT_ID")
            if not client_id_text:
                raise ValueError("Specify --uuid or set P8472BACKUP_CLIENT_ID to the UUID in the server's forced command")
            client_id = UUID(client_id_text)

        with (
            prepare_client_state(server, sets, passphrase, client_id=client_id, id_hash=id_hash, ssh_preconfigured=ssh_preconfigured, argon2id=argon2id) as (state_path, state, directory_fd),
            asyncio.Runner() as runner,
        ):
            ssh_config = ssh_config_for_server(find_client_config(), state.fqdn, state.ip)
            if not ssh_preconfigured and path is None:
                ssh_config = self._choose_ssh_config(ssh_config)
            ssh_server, command = runner.run(verify_ssh_host(server, state, ssh_config=ssh_config))

            if not state_path.exists(follow_symlinks=False):
                write_client_state(state_path, state, directory_fd)
            if new_set is not None:
                set_file, contents = new_set
                mode = 0o755 if uid == 0 and not getenv("P8472BACKUP_CONFIG_DIR") else 0o700
                directory.mkdir(mode=mode, parents=True, exist_ok=True)
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, prefix=".backup-set-") as output:
                    output.write(contents)
                    output.flush()
                    link(output.name, set_file)
                if not unattended:
                    print()
                print(f"Backup set {set_file.stem!r} created automatically at {set_file}")
            if not ssh_preconfigured and path is None:
                save_server_ssh_config(next(config_directories()), state.fqdn, state.ip, ssh_config)
            runner.run(self._init_repository(ssh_server, state, command, ssh_config=ssh_config))

        if unattended:
            return
        backup_directory = state_path.parent
        print()
        print(f"Back up the contents of {backup_directory} regularly. It contains the client IDs and passphrases needed for recovery.")
        if not ssh_preconfigured and ssh_config is None:
            print(f"Also back up the client SSH key at ~/.ssh/{CLIENT_SSH_IDENTITY}.")
        print()
        self._confirm_state_backup()
        print()

    @staticmethod
    def _quick_start_set(directory: Path, path: str) -> tuple[Path, str]:
        """Derive a set filename and a minimal config from the source path."""
        if not path:
            raise ValueError("--path must not be empty")
        expanded = expanduser(path)
        source = Path(abspath(expanded))
        name = basename(expanded.rstrip("/")).partition(".")[0]
        if not name.strip() or not name.isprintable() or name in ("client", "server"):
            name = "backupset"
        source.lstat()
        return directory / f"{name}.toml", format_backup_set({"common": {"paths": [str(source)]}}) + "\n"

    @staticmethod
    def server_list() -> None:
        """Print the saved server registrations as a table."""
        servers = registered_servers()
        width = max(len("SERVER"), len(str(len(servers))))
        print(f"{'SERVER':<{width}}  FQDN OR IP")
        for number, server in enumerate(servers, start=1):
            print(f"{number:<{width}}  {server}")

    def list_state(self, *, server: str | None) -> None:
        """Print the saved repository and backup-set state."""
        with locked_client_state(server) as (_, state, _):
            deletion_status = "marked for deletion"
            repository_status = deletion_status if state.repository_deleted else "active"
            default_set_status = "inactive" if state.repository_deleted else "active"
            print(f"Server: {state.fqdn or state.ip}")
            print(f"Client UUID: {state.client_id}")
            print(f"Default key domain: {state.default_key_id}")
            print(f"Repository status: {repository_status}\n")
            set_rows = []
            name_width = len("SET")
            for name, set_id in sorted(state.backup_sets.items()):
                label = name if name.isprintable() else repr(name)[1:-1]
                label_width = display_width(label)
                name_width = max(name_width, label_width)
                domain = state.backup_set_keys.get(name, state.default_key_id)
                status = deletion_status if name in state.deleted_backup_sets else default_set_status
                set_rows.append((label, label_width, set_id, domain, status))

            uuid_width = len(str(state.client_id))
            print(f"{'SET':<{name_width}}  {'SET UUID':<{uuid_width}}  {'KEY DOMAIN UUID':<{uuid_width}}  STATUS")
            for label, label_width, set_id, domain, status in set_rows:
                padding = " " * (name_width - label_width)
                print(f"{label}{padding}  {set_id}  {domain}  {status}")

    def repo_info(self, *, server: str | None, name: str | None) -> None:
        """Print the repository or backup-set summary reported by the server."""
        payload = dumps({} if name is None else {"name": name}).encode("utf-8")
        if len(payload) > MAX_SET_REQUEST_BYTES:
            raise ValueError("Repo-info request exceeds the maximum size")
        with locked_client_state(server) as (_, state, _):
            command = ClientConnection.ssh_command_for_state(state)
        response = asyncio.run(ClientConnection.exchange(Action.REPO_INFO, MAX_LIST_BYTES, payload=payload, command=command))
        report = response.decode("utf-8")
        if not report or not report.replace("\n", "").isprintable():
            raise ValueError("Invalid repo-info response text")
        print(report)

    def show_set_config(self, name: str, *, server: str | None) -> None:
        """Print the merged set configuration using only local files."""
        directory = find_config_dir()
        if directory is None:
            raise ValueError("No client configuration directory found")
        set_config = backup_set_files(directory).get(name)
        if set_config is None:
            raise ValueError(f"Unknown backup set: {name}")
        fqdn, ip = config_server_names(server)
        print(format_backup_set(load_backup_set(set_config, server=fqdn, server_ip=ip, include_builtin_defaults=False)))

    async def add_set(self, name: str, *, server: str | None, id_hash: ObjectIdHash | None = None, key_id: UUID | None = None, new_key_domain: bool = False) -> ClientState:
        """Register a configured backup set and return the saved client state."""
        with locked_client_state(server) as (state_path, state, directory_fd):
            if state.repository_deleted:
                raise ValueError("The repository is marked as deleted")
            if name in state.deleted_backup_sets:
                raise ValueError(f"Backup set {name!r} was deleted. Choose a different name.")
            directory = find_config_dir()
            if directory is None:
                raise ValueError("No client configuration directory found")
            set_config = backup_set_files(directory).get(name)
            if set_config is None:
                raise ValueError(f"Unknown backup set: {name}")
            load_backup_set(set_config, server=state.fqdn, server_ip=state.ip)
            if name in state.backup_sets:
                if id_hash is not None and id_hash != state.backup_set_hashes[name]:
                    raise ValueError(f"Cannot change the object ID hash of backup set {name!r}")
                if key_id is not None and key_id != state.backup_set_keys.get(name, state.default_key_id):
                    raise ValueError(f"Cannot change the key domain of backup set {name!r}")
                Log.info("Backup set %r is already registered.", name)
                return state

            selected_hash = id_hash or ObjectIdHash.BLAKE3
            domain = key_id or state.default_key_id
            if domain != state.default_key_id and domain not in state.backup_set_keys.values():
                raise ValueError(f"Unknown key domain: {domain}")
            pending_sets = state.pending_backup_sets.copy()
            pending = pending_sets.get(name)
            if pending is None:
                if new_key_domain:
                    domain = uuid4()
                    pending = PendingBackupSet(selected_hash, domain, uuid4(), self._protect_new_key(state, domain))
                else:
                    pending = PendingBackupSet(selected_hash, domain)
                pending_sets[name] = pending
                write_client_state(state_path, replace(state, pending_backup_sets=pending_sets), directory_fd, replace_existing=True)
            elif pending.id_hash != selected_hash:
                raise ValueError(f"Requested object ID hash {selected_hash} does not match the pending registration of backup set {name!r} ({pending.id_hash})")
            elif new_key_domain != (pending.protected_key is not None) or (not new_key_domain and domain != pending.key_id):
                raise ValueError(f"Requested key domain does not match the pending registration of backup set {name!r}")

            request: dict[str, object] = {"name": name, "key_id": str(pending.key_id)}
            if pending.protected_key is not None:
                request["set_id"] = str(pending.set_id)
                request["protected_key"] = pending.protected_key.to_record()
            command = ClientConnection.ssh_command_for_state(state)
            set_id = await self._exchange_set(Action.ADD_SET, request, command)
            if set_id in state.backup_sets.values() or (pending.set_id is not None and set_id != pending.set_id):
                raise InconsistentStateError("The server returned an unexpected backup set ID")
            del pending_sets[name]
            set_keys = state.backup_set_keys.copy()
            if pending.key_id != state.default_key_id:
                set_keys[name] = pending.key_id
            updated_state = replace(
                state,
                backup_sets={**state.backup_sets, name: set_id},
                backup_set_hashes={**state.backup_set_hashes, name: selected_hash},
                backup_set_keys=set_keys,
                pending_backup_sets=pending_sets,
            )
            write_client_state(state_path, updated_state, directory_fd, replace_existing=True)
            Log.info("Registered backup set %r.", name)
            return updated_state

    def remove_set(self, name: str, *, server: str | None) -> None:
        """Retire a server-side set and mark its matching local entry as deleted."""
        with locked_client_state(server) as (state_path, state, directory_fd):
            local_id = state.backup_sets.get(name)
            request: dict[str, object] = {"name": name} if local_id is None else {"set_id": str(local_id)}
            command = ClientConnection.ssh_command_for_state(state)
            removed_id = asyncio.run(self._exchange_set(Action.REMOVE_SET, request, command))
            if local_id is None:
                Log.warning("Backup set %r was marked as deleted on the server. It is missing from the local client state.", name)
                return
            if local_id != removed_id:
                raise InconsistentStateError("The server returned an unexpected backup set ID")
            if name not in state.deleted_backup_sets:
                updated_state = replace(state, deleted_backup_sets=state.deleted_backup_sets | {name})
                write_client_state(state_path, updated_state, directory_fd, replace_existing=True)
            Log.info("Backup set %r marked for deletion.", name)

    def remove_repo(self, *, server: str | None) -> None:
        """Retire the repository and record the server's confirmation locally."""
        with locked_client_state(server) as (state_path, state, directory_fd):
            command = ClientConnection.ssh_command_for_state(state)
            asyncio.run(ClientConnection.exchange(Action.REMOVE_REPO, 0, command=command))
            if not state.repository_deleted:
                write_client_state(state_path, replace(state, repository_deleted=True), directory_fd, replace_existing=True)
            Log.info("Repository on %r marked for deletion.", state.fqdn or state.ip)

    @staticmethod
    def remove_snapshot(snapshot_id: UUID, *, server: str | None) -> None:
        """Ask the selected server to remove one snapshot by UUID."""
        with locked_client_state(server) as (_, state, _):
            command = ClientConnection.ssh_command_for_state(state)
        asyncio.run(ClientConnection.exchange(Action.REMOVE_SNAPSHOT, 0, payload=snapshot_id.bytes, command=command, timeout=None))
        Log.info("Removed snapshot %s.", snapshot_id)

    @staticmethod
    def _protect_new_key(state: ClientState, key_id: UUID) -> ProtectedKey:
        """Generate a domain key and wrap it with the local passphrase."""
        from p8472backup.client.encryption import protect_key

        return protect_key(token_bytes(KEY_SIZE), state.passphrase, client_id=state.client_id, key_id=key_id, argon2id=state.argon2id)

    async def _init_repository(self, server: str, state: ClientState, command: list[str], *, ssh_config: Path | None = None) -> None:
        """Register the client and its initial sets on the verified SSH server."""
        domains = {name: state.backup_set_keys.get(name, state.default_key_id) for name in state.backup_sets}
        registration: dict[str, object] = {
            "client_id": str(state.client_id),
            "backup_sets": {str(set_id): {"name": name, "key_id": str(domains[name])} for name, set_id in state.backup_sets.items()},
            "protected_keys": {str(domain): self._protect_new_key(state, domain).to_record() for domain in dict.fromkeys(domains.values())},
        }
        payload = dumps(registration).encode("utf-8")
        if len(payload) > MAX_INIT_BYTES:
            raise ValueError("Init request exceeds the maximum size")

        if state.ssh_preconfigured:
            command.extend(("--", server, "8472backup-connector"))
        else:
            command = await prepare_ssh_connection(server, state, command, ssh_config=ssh_config)
        await ClientConnection.exchange(Action.INIT, MAX_ERROR_BYTES, payload=payload, sub_action=InitSubAction.REGISTER, command=command)

    @staticmethod
    async def _exchange_set(action: Action, request: dict[str, object], command: list[str]) -> UUID:
        """Send a bounded JSON request to add or remove a set and return its UUID."""
        operation = action.name.lower().replace("_", "-")
        payload = dumps(request).encode("utf-8")
        if len(payload) > MAX_SET_REQUEST_BYTES:
            raise ValueError(f"{operation.capitalize()} request exceeds the maximum size")
        response = await ClientConnection.exchange(action, UUID_BYTES, payload=payload, command=command)
        if len(response) != UUID_BYTES:
            raise ValueError(f"Invalid {operation} response")
        return UUID(bytes=response)

    @staticmethod
    def _choose_ssh_config(configured: Path | None) -> Path | None:
        """Prompt for the configured, managed, or custom SSH setup."""
        prompt = "Use a managed key pair [M] or your own SSH config [C]? [M] "
        if configured is not None:
            prompt = "Use the configured SSH settings [D], a managed key pair [M], or your own SSH config [C]? [D] "
        try:
            while True:
                choice = input(prompt).strip().upper()
                if not choice or (choice == "D" and configured is not None):
                    return configured
                if choice == "M":
                    return None
                if choice == "C":
                    return ssh_config_path(input("SSH config path: ").strip(), Path.cwd())
        except EOFError:
            raise ValueError("SSH setup was not confirmed") from None

    @staticmethod
    def _confirm_state_backup() -> None:
        """Require confirmation that the client state has been backed up."""
        try:
            while input("Have you backed up the client state? [Y] ").upper() != "Y":
                pass
        except EOFError:
            raise SystemExit(1) from None
