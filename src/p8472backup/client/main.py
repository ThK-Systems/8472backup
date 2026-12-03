"""Run the local 8472backup client."""

import argparse
import asyncio
from contextlib import suppress
from dataclasses import replace
from json import dumps
from os import getenv
from pathlib import Path
from secrets import randbits
from shutil import which
from uuid import UUID

from p8472backup.client.config import backup_set_files, load_backup_set, save_server_ssh_config, select_backup_sets, ssh_config_for_server, ssh_config_path
from p8472backup.client.ssh import install_pull_key, local_host_public_key, prepare_ssh_connection, registered_ssh_command
from p8472backup.client.state import BackupMode, ClientState, locked_client_state, prepare_client_state, write_client_state
from p8472backup.common.error import InconsistentStateError
from p8472backup.common.log import Log
from p8472backup.common.ssh_keys import CLIENT_SSH_IDENTITY
from p8472backup.protocol.header import ERROR_SUB_ACTION, MAX_ERROR_BYTES, MAX_INIT_BYTES, MAX_PUBLIC_KEY_BYTES, MAX_SET_REQUEST_BYTES, MAX_VERSION_BYTES, NO_SUB_ACTION, PROTOCOL_VERSION, UUID_BYTES, Action, FrameHeader, InitSubAction


_SYSTEM_CONFIG_DIR = Path("/etc/8472backup")


def find_config_dir() -> Path | None:
    """Return the first directory containing a client or backup set TOML."""
    for location in (getenv("8472BACKUP_CONFIG_DIR"), "~/.config/8472backup", "~/.8472backup", _SYSTEM_CONFIG_DIR):
        if not location:
            continue
        directory = Path(location).expanduser()
        try:
            if backup_set_files(directory) or (directory / "client.toml").is_file():
                return directory
        except FileNotFoundError, NotADirectoryError:
            continue
    return None


def main(argv: list[str] | None = None) -> None:
    """Run the requested client command."""
    parser = argparse.ArgumentParser(prog="8472backup", epilog="Run %(prog)s <command> --help for command-specific help.")
    commands = parser.add_subparsers(dest="command", required=True)
    server_options = argparse.ArgumentParser(add_help=False)
    server_options.add_argument("--server", help="Select an existing server by its saved name or IP address")
    dev_options = argparse.ArgumentParser(add_help=False)
    dev_options.add_argument("--dev", action="store_true", help="Use the local development state directory and connector")
    commands.add_parser("version", parents=[server_options], help="Show the server version")
    init = commands.add_parser("init", parents=[dev_options], help="Initialize a backup repository")
    init.add_argument("server", help="Backup server name or IP address")
    init.add_argument("--sets", action="append", metavar="NAMES", help="Select backup sets by name, separated by commas")
    init.add_argument("--push", dest="mode", action="store_const", const=BackupMode.PUSH, default=BackupMode.PULL, help="Register in push mode (default: pull)")
    init.add_argument("--passphrase", help="Use this passphrase for the shared backup key domain")
    init.add_argument("--skip-ssh", action="store_true", help="Use prepared SSH and the UUID from P8472BACKUP_CLIENT_ID")
    init.add_argument("--skip-confirmation", action="store_true", help="Omit the state backup notice and confirmation")
    set_mode = commands.add_parser("set-mode", parents=[server_options, dev_options], help="Change the backup mode for a registered server")
    set_mode.add_argument("mode", type=BackupMode, choices=tuple(BackupMode))
    add_set = commands.add_parser("add-set", parents=[server_options, dev_options], help="Register a backup set")
    add_set.add_argument("name", help="Backup-set config name (without .toml)")
    remove_set = commands.add_parser("remove-set", parents=[server_options], help="Remove a backup set on the server")
    remove_set.add_argument("name", help="Registered backup-set name")
    commands.add_parser("remove-repo", parents=[server_options], help="Remove the repository on the server")
    args = parser.parse_args(argv)

    try:
        Log.configure(stdout_reserved=True)
        match args.command:
            case "init":
                _run_init(args)
            case "set-mode":
                _run_set_mode(args)
            case "add-set":
                _run_add_set(args)
            case "remove-set":
                _run_remove_set(args)
            case "remove-repo":
                _run_remove_repo(args)
            case "version":
                _run_version(args)
    except (OSError, ValueError, asyncio.IncompleteReadError, InconsistentStateError) as error:
        operation = "Version request" if args.command == "version" else args.command.capitalize()
        Log.error("%s failed: %s", operation, str(error) or type(error).__name__)
        raise SystemExit(1) from error
    except KeyboardInterrupt:
        raise SystemExit(130) from None


def _run_init(args: argparse.Namespace) -> None:
    """Create client state and publish it after repository registration."""
    directory = find_config_dir()
    if directory is None:
        raise ValueError("No client configuration directory found")
    sets = select_backup_sets(directory, args.sets)

    client_id = None
    if args.skip_ssh and not args.dev:
        client_id_text = getenv("P8472BACKUP_CLIENT_ID")
        if not client_id_text:
            raise ValueError("Set P8472BACKUP_CLIENT_ID to the UUID in the server's forced command")
        client_id = UUID(client_id_text)

    with prepare_client_state(
        args.server,
        sets,
        args.passphrase,
        dev=args.dev,
        mode=args.mode,
        client_id=client_id,
    ) as (state_path, state):
        if args.dev:
            ssh_config = None
        elif args.skip_ssh:
            ssh_config = ssh_config_for_server(directory, state.fqdn, state.ip)
        else:
            ssh_config = _choose_ssh_config()
            save_server_ssh_config(directory, state.fqdn, state.ip, ssh_config)

        asyncio.run(
            _init_repository(
                args.server,
                state,
                dev=args.dev,
                skip_ssh=args.skip_ssh,
                ssh_config=ssh_config,
            )
        )

    if args.skip_confirmation:
        return
    backup_directory = state_path.parent if args.dev else state_path.parent.parent
    if not args.dev:
        print()
    print(f"Back up the contents of {backup_directory} regularly. This is the only place where the client stores the keys and passphrases needed for recovery.")
    if not args.dev and not args.skip_ssh and ssh_config is None:
        print(f"Also back up the client SSH key at ~/.ssh/{CLIENT_SSH_IDENTITY}.")
    print()
    _confirm_state_backup()
    print()


def _run_set_mode(args: argparse.Namespace) -> None:
    """Update the local backup mode after the server accepts the change."""
    with locked_client_state(args.server, dev=args.dev) as (state_path, state, directory_fd):
        if state.mode == args.mode:
            print(f"Backup mode for {state.fqdn or state.ip} is already {state.mode}.")
            return
        command = None if args.dev else _ssh_command_for_state(state, server=args.server)
        asyncio.run(_set_server_mode(state, args.mode, command))
        write_client_state(state_path, replace(state, mode=args.mode), directory_fd, replace_existing=True)


def _run_add_set(args: argparse.Namespace) -> None:
    """Register a configured backup set and record its confirmed UUID."""
    name = args.name
    with locked_client_state(args.server, dev=args.dev) as (state_path, state, directory_fd):
        if name in state.deleted_backup_sets:
            raise ValueError(f"Backup set {name!r} was deleted. Choose a different name.")
        directory = find_config_dir()
        if directory is None:
            raise ValueError("No client configuration directory found")
        set_config = backup_set_files(directory).get(name)
        if set_config is None:
            raise ValueError(f"Unknown backup set: {name}")
        load_backup_set(set_config, server=state.fqdn or state.ip)
        if name in state.backup_sets:
            return

        request = {"name": name, "key_id": str(state.default_key_id)}
        command = None
        if args.dev:
            request["client_id"] = str(state.client_id)
        else:
            command = _ssh_command_for_state(state, directory=directory)

        set_id = asyncio.run(_exchange_set(Action.ADD_SET, request, command))
        if set_id in state.backup_sets.values():
            raise InconsistentStateError("The server returned a backup set ID already in the client state")
        updated_state = replace(state, backup_sets={**state.backup_sets, name: set_id})
        write_client_state(state_path, updated_state, directory_fd, replace_existing=True)


def _run_remove_set(args: argparse.Namespace) -> None:
    """Retire a server-side set and mark its matching local entry as deleted."""
    name: str = args.name
    with locked_client_state(args.server, dev=False) as (state_path, state, directory_fd):
        command = _ssh_command_for_state(state)
        removed_id = asyncio.run(_exchange_set(Action.REMOVE_SET, {"name": name}, command))
        local_id = state.backup_sets.get(name)
        if local_id is None:
            Log.warning("Backup set %r was marked as deleted on the server. It is missing from the local client state.", name)
        elif local_id != removed_id:
            Log.warning("Backup set %r was marked as deleted on the server. Its UUID differs from the local client state.", name)
        elif name not in state.deleted_backup_sets:
            updated_state = replace(state, deleted_backup_sets=state.deleted_backup_sets | {name})
            write_client_state(state_path, updated_state, directory_fd, replace_existing=True)


def _run_remove_repo(args: argparse.Namespace) -> None:
    """Retire the repository and record the server's confirmation locally."""
    with locked_client_state(args.server, dev=False) as (state_path, state, directory_fd):
        command = _ssh_command_for_state(state)
        asyncio.run(_exchange(Action.REMOVE_REPO, 0, command=command))
        if not state.repository_deleted:
            write_client_state(state_path, replace(state, repository_deleted=True), directory_fd, replace_existing=True)


def _run_version(args: argparse.Namespace) -> None:
    """Print the version retrieved over SSH from the selected server."""
    with locked_client_state(args.server, dev=False) as (_, state, _):
        command = _ssh_command_for_state(state)
    print(asyncio.run(_server_version(command)))


def _ssh_command_for_state(state: ClientState, *, directory: Path | None = None, server: str | None = None) -> list[str]:
    """Build the SSH command using the selected server's configuration."""
    if directory is None:
        directory = find_config_dir()
    ssh_config = ssh_config_for_server(directory, state.fqdn, state.ip)
    return registered_ssh_command(state, server=server, ssh_config=ssh_config)


def _choose_ssh_config() -> Path | None:
    """Prompt for managed SSH or a custom SSH config path."""
    try:
        while True:
            choice = input("Use a managed key pair [M] or your own SSH config [C]? [M] ").strip().upper()
            if choice in ("", "M"):
                return None
            if choice == "C":
                return ssh_config_path(input("SSH config path: ").strip(), Path.cwd())
    except EOFError:
        raise ValueError("SSH setup was not confirmed") from None


def _confirm_state_backup() -> None:
    """Require confirmation that the client state has been backed up."""
    try:
        while input("Have you backed up the client state? [Y] ").upper() != "Y":
            pass
    except EOFError:
        raise SystemExit(1) from None


async def _server_version(command: list[str]) -> str:
    """Read the server version and validate it as printable text."""
    version = (await _exchange(Action.VERSION, MAX_VERSION_BYTES, command=command)).decode("utf-8")
    if not version.isprintable():
        raise ValueError("Invalid version response text")
    return version


async def _init_repository(server: str, state: ClientState, *, dev: bool, skip_ssh: bool = False, ssh_config: Path | None = None) -> None:
    """Register the client and its initial sets after any required SSH setup."""
    registration: dict[str, object] = {
        "client_id": str(state.client_id),
        "mode": state.mode,
        "backup_sets": {str(set_id): {"name": name, "key_id": str(state.default_key_id)} for name, set_id in state.backup_sets.items()},
    }
    if not dev and state.mode == BackupMode.PULL:
        registration["client_host_key"] = local_host_public_key().decode("ascii")
    payload = dumps(registration).encode("utf-8")
    if len(payload) > MAX_INIT_BYTES:
        raise ValueError("Init request exceeds the maximum size")

    command = None
    if not dev:
        if skip_ssh:
            command = registered_ssh_command(state, server=server, ssh_config=ssh_config, preconfigured=True)
        else:
            command = await prepare_ssh_connection(server, state, ssh_config=ssh_config)
            if state.mode == BackupMode.PULL:
                await _install_server_pull_key(state, command)
    await _exchange(Action.INIT, MAX_ERROR_BYTES, payload=payload, sub_action=InitSubAction.REGISTER, command=command)


async def _install_server_pull_key(state: ClientState, command: list[str] | None) -> None:
    """Fetch the server's pull key and authorize it on the client."""
    key = await _exchange(Action.INIT, MAX_PUBLIC_KEY_BYTES, sub_action=InitSubAction.PULL_KEY, command=command)
    if not key:
        raise ValueError("Server pull public key is unavailable")
    install_pull_key(state.fqdn or state.ip, key)


async def _set_server_mode(state: ClientState, mode: BackupMode, command: list[str] | None) -> None:
    """Request a server-side mode change and prepare pull SSH if needed."""
    request: dict[str, str] = {"mode": mode}
    if command is None:
        request["client_id"] = str(state.client_id)
    elif mode == BackupMode.PULL:
        request["client_host_key"] = local_host_public_key().decode("ascii")
        await _install_server_pull_key(state, command)
    response = await _exchange(Action.SET_MODE, MAX_ERROR_BYTES, payload=dumps(request).encode("utf-8"), command=command)
    if response:
        error = response.decode("utf-8")
        if not error.isprintable():
            raise ValueError("Invalid set-mode error response")
        raise ValueError(error)


async def _exchange_set(action: Action, request: dict[str, str], command: list[str] | None) -> UUID:
    """Send a bounded JSON request to add or remove a set and return its UUID."""
    operation = action.name.lower().replace("_", "-")
    payload = dumps(request).encode("utf-8")
    if len(payload) > MAX_SET_REQUEST_BYTES:
        raise ValueError(f"{operation.capitalize()} request exceeds the maximum size")
    response = await _exchange(action, UUID_BYTES, payload=payload, command=command)
    if len(response) != UUID_BYTES:
        raise ValueError(f"Invalid {operation} response")
    return UUID(bytes=response)


async def _exchange(action: Action, max_response: int, *, payload: bytes = b"", sub_action: int = NO_SUB_ACTION, command: list[str] | None = None) -> bytes:
    """Send one framed request via the connector and validate its response."""
    if command is None:
        connector = which("8472backup-connector")
        if connector is None:
            raise FileNotFoundError("8472backup-connector was not found in PATH")
        command = [connector]

    process = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        reader, writer = process.stdout, process.stdin
        if reader is None or writer is None:
            raise RuntimeError("Connector pipes are unavailable")

        request = FrameHeader(PROTOCOL_VERSION, action, sub_action, request_id=randbits(32), payload_length=len(payload))
        async with asyncio.timeout(10):
            try:
                writer.write(request.to_bytes() + payload)
                await writer.drain()
                writer.close()
                response = await FrameHeader.read_from(reader)
                failed_request = response.sub_action == ERROR_SUB_ACTION
                response_limit = MAX_ERROR_BYTES if failed_request else max_response
                expected = replace(request, sub_action=ERROR_SUB_ACTION if failed_request else sub_action, payload_length=response.payload_length)
                if response != expected or response.payload_length > response_limit:
                    raise ValueError(f"Invalid {action.name.lower()} response header")
                if action == Action.VERSION and response.payload_length == 0:
                    raise ValueError(f"Invalid {action.name.lower()} response header")
                result = await reader.readexactly(response.payload_length)
            except ConnectionError, asyncio.IncompleteReadError:
                # A failed connector reports its own diagnostic on stderr.
                if await process.wait() != 0:
                    raise SystemExit(1) from None
                raise

            if await reader.read(1):
                raise ValueError(f"Unexpected data after {action.name.lower()} response")
            if await process.wait() != 0:
                raise SystemExit(1)
            if failed_request or (action == Action.INIT and sub_action == InitSubAction.REGISTER and result):
                error = result.decode("utf-8")
                if not error.isprintable():
                    raise ValueError(f"Invalid {action.name.lower()} error response")
                raise ValueError(error)
            return result
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()


if __name__ == "__main__":
    main()
