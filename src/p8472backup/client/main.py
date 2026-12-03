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

from p8472backup.client.config import backup_set_files, save_server_ssh_config, select_backup_sets, ssh_config_for_server, ssh_config_path
from p8472backup.client.ssh import install_pull_key, local_host_public_key, prepare_ssh_connection, registered_ssh_command
from p8472backup.client.state import BackupMode, ClientState, locked_client_state, prepare_client_state, write_client_state
from p8472backup.common.error import InconsistentStateError
from p8472backup.common.log import Log
from p8472backup.common.ssh_keys import CLIENT_SSH_IDENTITY
from p8472backup.protocol.header import MAX_ERROR_BYTES, MAX_INIT_BYTES, MAX_PUBLIC_KEY_BYTES, MAX_VERSION_BYTES, NO_SUB_ACTION, PROTOCOL_VERSION, Action, FrameHeader, InitSubAction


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
    parser = argparse.ArgumentParser(prog="8472backup")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="Show the server version")
    init = commands.add_parser("init", help="Initialize a backup repository")
    init.add_argument("server", help="Backup server name or IP address")
    init.add_argument("--sets", action="append", metavar="NAMES", help="Select backup sets by name, separated by commas")
    init.add_argument("--push", dest="mode", action="store_const", const=BackupMode.PUSH, default=BackupMode.PULL, help="Register in push mode (default: pull)")
    init.add_argument("--passphrase", help="Use this passphrase for the shared backup key domain")
    connection = init.add_mutually_exclusive_group()
    connection.add_argument("--dev", action="store_true", help="Use the local development state directory and connector")
    connection.add_argument("--init-ssh", action="store_true", help="Set up SSH (default: use prepared SSH and P8472BACKUP_CLIENT_ID)")
    init.add_argument("--host-key-fingerprint", metavar="SHA256:FINGERPRINT", help="Verify and enroll an unknown SSH host key with --init-ssh")
    init.add_argument("--skip-confirmation", action="store_true", help="Omit the state backup notice and confirmation")
    set_mode = commands.add_parser("set-mode", help="Change the backup mode for a registered server")
    set_mode.add_argument("mode", type=BackupMode, choices=tuple(BackupMode))
    set_mode.add_argument("--server", help="Select an existing server by its saved name or IP address")
    set_mode.add_argument("--dev", action="store_true", help="Use the local development state directory and connector")
    args = parser.parse_args(argv)

    try:
        Log.configure(stdout_reserved=True)
        if args.command == "init":
            if args.host_key_fingerprint is not None and not args.init_ssh:
                init.error("--host-key-fingerprint requires --init-ssh")
            directory = find_config_dir()
            if directory is None:
                raise ValueError("No client configuration directory found")
            sets = select_backup_sets(directory, args.sets)

            client_id = None
            if not args.dev and not args.init_ssh:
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
                elif args.init_ssh:
                    ssh_config = _choose_ssh_config()
                    save_server_ssh_config(directory, state.fqdn, state.ip, ssh_config)
                else:
                    ssh_config = ssh_config_for_server(directory, state.fqdn, state.ip)

                asyncio.run(
                    _init_repository(
                        args.server,
                        state,
                        dev=args.dev,
                        init_ssh=args.init_ssh,
                        ssh_config=ssh_config,
                        host_key_fingerprint=args.host_key_fingerprint,
                    )
                )

            if args.skip_confirmation:
                return
            backup_directory = state_path.parent if args.dev else state_path.parent.parent
            if not args.dev:
                print()
            print(f"Back up the contents of {backup_directory} regularly. This is the only place where the client stores the keys and passphrases needed for recovery.")
            if args.init_ssh and ssh_config is None:
                print(f"Also back up the client SSH key at ~/.ssh/{CLIENT_SSH_IDENTITY}.")
            print()
            _confirm_state_backup()
            print()
            return
        if args.command == "set-mode":
            with locked_client_state(args.server, dev=args.dev) as (state_path, state, directory_fd):
                if state.mode == args.mode:
                    print(f"Backup mode for {state.fqdn or state.ip} is already {state.mode}.")
                    return
                ssh_config = None if args.dev else ssh_config_for_server(find_config_dir(), state.fqdn, state.ip)
                asyncio.run(_set_server_mode(state, args.mode, dev=args.dev, server=args.server, ssh_config=ssh_config))
                write_client_state(state_path, replace(state, mode=args.mode), directory_fd, replace_existing=True)
            return
        print(asyncio.run(_server_version()))
    except (OSError, ValueError, asyncio.IncompleteReadError, InconsistentStateError) as error:
        operation = {"init": "Init", "set-mode": "Set-mode"}.get(args.command, "Version request")
        Log.error("%s failed: %s", operation, str(error) or type(error).__name__)
        raise SystemExit(1) from error
    except KeyboardInterrupt:
        raise SystemExit(130) from None


def _choose_ssh_config() -> Path | None:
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
    try:
        while input("Have you backed up the client state? [Y] ").upper() != "Y":
            pass
    except EOFError:
        raise SystemExit(1) from None


async def _server_version() -> str:
    version = (await _exchange(Action.VERSION, MAX_VERSION_BYTES)).decode("utf-8")
    if not version.isprintable():
        raise ValueError("Invalid version response text")
    return version


async def _init_repository(server: str, state: ClientState, *, dev: bool, init_ssh: bool, ssh_config: Path | None = None, host_key_fingerprint: str | None = None) -> None:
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
        if init_ssh:
            command = await prepare_ssh_connection(server, state, ssh_config=ssh_config, host_key_fingerprint=host_key_fingerprint)
            if state.mode == BackupMode.PULL:
                await _install_server_pull_key(state, command)
        else:
            command = registered_ssh_command(state, server=server, ssh_config=ssh_config, preconfigured=True)
    await _exchange(Action.INIT, MAX_ERROR_BYTES, payload=payload, sub_action=InitSubAction.REGISTER, command=command)


async def _install_server_pull_key(state: ClientState, command: list[str] | None) -> None:
    key = await _exchange(Action.INIT, MAX_PUBLIC_KEY_BYTES, sub_action=InitSubAction.PULL_KEY, command=command)
    if not key:
        raise ValueError("Server pull public key is unavailable")
    install_pull_key(state.fqdn or state.ip, key)


async def _set_server_mode(state: ClientState, mode: BackupMode, *, dev: bool, server: str | None, ssh_config: Path | None = None) -> None:
    command = None if dev else registered_ssh_command(state, server=server, ssh_config=ssh_config)
    request: dict[str, str] = {"mode": mode}
    if dev:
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


async def _exchange(action: Action, max_response: int, *, payload: bytes = b"", sub_action: int = NO_SUB_ACTION, command: list[str] | None = None) -> bytes:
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
                failed_init = action == Action.INIT and response.sub_action == InitSubAction.ERROR
                response_limit = MAX_ERROR_BYTES if failed_init else max_response
                expected_sub_action = InitSubAction.ERROR if failed_init else sub_action
                if response != replace(request, sub_action=expected_sub_action, payload_length=response.payload_length) or response.payload_length > response_limit:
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
            if failed_init or (action == Action.INIT and sub_action == InitSubAction.REGISTER and result):
                error = result.decode("utf-8")
                if not error.isprintable():
                    raise ValueError("Invalid init error response")
                raise ValueError(error)
            return result
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()


if __name__ == "__main__":
    main()
