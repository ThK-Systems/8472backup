# JJ
"""Run the local 8472backup client."""

import argparse
import asyncio
import re
from contextlib import nullcontext
from pathlib import Path
from uuid import UUID

from p8472backup import __version__
from p8472backup.archive.objects import ObjectIdHash
from p8472backup.client.backup_operations import BackupOperations
from p8472backup.client.check_operations import check
from p8472backup.client.connection import ClientConnection
from p8472backup.client.repository_operations import RepositoryOperations
from p8472backup.client.restore_operations import list_snapshot_paths, recover, restore
from p8472backup.client.snapshot_operations import snapshot_diff, snapshot_info
from p8472backup.client.state import locked_client_state
from p8472backup.common.error import InconsistentStateError
from p8472backup.common.log import Log
from p8472backup.protocol.backup import MAX_SNAPSHOT_COMMENT_CHARS
from p8472backup.protocol.header import MAX_VERSION_BYTES, Action
from p8472backup.protocol.protected_key import parse_argon2id


class _MainParser(argparse.ArgumentParser):
    """Keep top-level help and command errors compact."""

    def _check_value(self, action: argparse.Action, value: object) -> None:
        if action.dest == "command" and action.choices is not None and value not in action.choices:
            self.exit(2, f"ERROR Unknown command {value!r}.\nRun '{self.prog} --help' to list available commands.\n")
        super()._check_value(action, value)

    def format_help(self) -> str:
        """Omit the repeated command metavar and leave a trailing blank line."""
        self._positionals.title = "Commands"
        # Argparse can colorize the standalone metavar above the command descriptions.
        command_metavar_line = r"(?m)^  (?:\x1b\[[0-9;]*m)*COMMAND(?:\x1b\[[0-9;]*m)*\n"
        return re.sub(command_metavar_line, "", super().format_help(), count=1) + "\n"


def main(argv: list[str] | None = None) -> None:
    """Run the requested client command."""
    parser = _MainParser(prog="8472backup", epilog="Run %(prog)s <command> --help for command-specific help.")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", parser_class=argparse.ArgumentParser)
    server_options = argparse.ArgumentParser(add_help=False)
    server_options.add_argument("--server", help="Select an existing server by its saved name or IP address")
    quiet_help = "Only report errors (for scheduled runs)"
    commands.add_parser("server-list", help="List locally registered backup servers")
    commands.add_parser("server-version", parents=[server_options], help="Show the server version")
    show_set_config = commands.add_parser("show-set-config", help="Print the merged backup set configuration as TOML")
    show_set_config.add_argument("name", metavar="SET", help="Backup-set config name (without .toml)")
    show_set_config.add_argument("--server", metavar="SERVER", help="Apply local overrides for this server name or IP address")
    init = commands.add_parser("init", help="Initialize a backup repository")
    init.add_argument("server", help="Backup server name or IP address")
    init_sets = init.add_mutually_exclusive_group()
    init_sets.add_argument("--sets", action="append", metavar="NAMES", help="Select backup sets by name, separated by commas")
    init_sets.add_argument("--path", metavar="PATH", help="Create and register one backup set for this path")
    init.add_argument("--hash", type=ObjectIdHash, choices=tuple(ObjectIdHash), default=ObjectIdHash.BLAKE3, help="Object ID hash for the new sets (default: blake3)")
    init.add_argument("--passphrase", help="Use this passphrase for the shared backup key domain")
    init.add_argument("--argon2id", type=parse_argon2id, metavar="MEMORYM,PASSES,LANES", help="Set key protection costs (e.g. 256M,3,4; minimum 128M,3,4)")
    init.add_argument("--uuid", type=UUID, metavar="UUID", help="Use this UUID for the client registration")
    init.add_argument("--skip-ssh", action="store_true", help="Use prepared SSH with --uuid or P8472BACKUP_CLIENT_ID")
    init.add_argument("--unattended", action="store_true", help="Initialize without prompts (implies --skip-ssh)")
    add_set = commands.add_parser("add-set", parents=[server_options], help="Register a backup set")
    add_set.add_argument("name", help="Backup-set config name (without .toml)")
    add_set.add_argument("--hash", type=ObjectIdHash, choices=tuple(ObjectIdHash), help="Object ID hash for the new set (default: blake3)")
    domain = add_set.add_mutually_exclusive_group()
    domain.add_argument("--key-domain", type=UUID, metavar="UUID", help="Reuse an existing key domain (default: the repository's domain)")
    domain.add_argument("--new-key-domain", action="store_true", help="Create a separate key domain for this set")
    commands.add_parser("list-state", parents=[server_options], help="Show local client, set and key domain IDs")
    repo_info = commands.add_parser("repo-info", parents=[server_options], help="Show repository information and pack storage usage")
    repo_info.add_argument("--set", dest="set_name", metavar="NAME", help="Show information for this registered backup set")
    remove_set = commands.add_parser("remove-set", parents=[server_options], help="Remove a backup set on the server")
    remove_set.add_argument("name", help="Registered backup-set name")
    commands.add_parser("remove-repo", parents=[server_options], help="Remove the repository on the server")
    remove_snapshot = commands.add_parser("remove-snapshot", parents=[server_options], help="Remove one snapshot after its protection expires")
    remove_snapshot.add_argument("snapshot", type=UUID, metavar="SNAPSHOT-UUID", help="Select the snapshot by UUID")
    backup = commands.add_parser("backup", parents=[server_options], help="Run a push backup for one set or all active sets")
    backup.add_argument("name", nargs="?", help="Backup-set name, registered on first use (default: all active sets)")
    backup_all = commands.add_parser("backup-all", help="Back up all active sets on all registered servers")
    for backup_command in (backup, backup_all):
        backup_command.add_argument("--comment", metavar="TEXT", help=f"Add a snapshot comment of up to {MAX_SNAPSHOT_COMMENT_CHARS} characters")
        backup_command.add_argument("--files-cache", choices=("disabled",), help="Read all file contents without using the local file cache")
        backup_command.add_argument("--quiet", action="store_true", help=quiet_help)
    list_command = commands.add_parser("list", parents=[server_options], help="List published snapshots")
    list_command.add_argument("--set", dest="set_name", metavar="NAME", help="List only this registered backup set")
    list_command.add_argument("--newest", metavar="WINDOW", help="Snapshot window from the newest snapshot in each set, e.g. 7d. Units are h, d, w, M, q and y.")
    list_paths = commands.add_parser("list-paths", parents=[server_options], help="List the archived paths in a snapshot")
    list_paths.add_argument("snapshot", type=UUID, metavar="SNAPSHOT-UUID", help="Select the snapshot by UUID")
    list_paths.add_argument("--set", dest="set_name", metavar="NAME", help="Select a registered backup set")
    info = commands.add_parser("snapshot-info", parents=[server_options], help="Show the logical and exclusive stored sizes of a snapshot")
    info.add_argument("snapshot", type=UUID, metavar="SNAPSHOT-UUID", help="Select the snapshot by UUID")
    diff = commands.add_parser("snapshot-diff", parents=[server_options], help="Compare two snapshots of the same backup set")
    diff.add_argument("old_snapshot", type=UUID, metavar="OLD-SNAPSHOT-UUID", help="Snapshot to compare from")
    diff.add_argument("new_snapshot", type=UUID, metavar="NEW-SNAPSHOT-UUID", help="Snapshot to compare to")
    prune = commands.add_parser("prune", parents=[server_options], help="Apply the server's saved retention rules")
    prune.add_argument("--set", dest="set_name", metavar="NAME", help="Prune only this active backup set")
    prune_output = prune.add_mutually_exclusive_group()
    prune_output.add_argument("--dry-run", action="store_true", help="Show the snapshot UUIDs that would be removed")
    prune_output.add_argument("--quiet", action="store_true", help=quiet_help)
    cleanup = commands.add_parser("cleanup", parents=[server_options], help="Clean up interrupted backup runs")
    cleanup.add_argument("--set", dest="set_name", metavar="NAME", help="Clean up only this active backup set")
    cleanup.add_argument("--quiet", action="store_true", help=quiet_help)
    compact = commands.add_parser("compact", parents=[server_options], help="Reclaim unused pack space on the server")
    compact.add_argument("--quiet", action="store_true", help=quiet_help)
    check_command = commands.add_parser("check", parents=[server_options], help="Verify repository and snapshot integrity")
    check_command.add_argument("--quiet", action="store_true", help=quiet_help)
    check_mode = check_command.add_mutually_exclusive_group()
    check_mode.add_argument("--repository-only", action="store_true", help="Run only the server-side repository check")
    check_mode.add_argument("--verify-data", action="store_true", help="Also authenticate and verify all referenced file chunks")
    restore_options = argparse.ArgumentParser(add_help=False, parents=[server_options])
    restore_options.add_argument("--set", dest="set_name", metavar="NAME", help="Select a registered backup set")
    restore_options.add_argument("--snapshot", type=UUID, metavar="UUID", help="Select a snapshot by UUID (default: newest in the selected set)")
    restore_options.add_argument("--force", action="store_true", help="Overwrite existing entries without asking")
    recovery = commands.add_parser("recover", parents=[restore_options], help="Recover a file or directory from a published snapshot")
    recovery.add_argument("path", help="Relative or full archive path of a file or directory")
    recovery.add_argument("--strip-components", type=int, default=0, metavar="N", help="Remove N leading components from the destination path")
    commands.add_parser("restore", parents=[restore_options], help="Restore all source roots from a published snapshot")
    mount = commands.add_parser("mount", parents=[server_options], help="Browse snapshots in a read-only filesystem")
    mount.add_argument("mountpoint", type=Path, help="Existing directory where snapshots will be mounted")
    mount.add_argument("--set", dest="set_name", metavar="NAME", help="Show the snapshots of this backup set at the mountpoint")
    mount.add_argument("--snapshot", type=UUID, metavar="UUID", help="Show the archived paths of this snapshot at the mountpoint")
    mount.add_argument("--foreground", action="store_true", help="Keep the mount process attached to the terminal")
    mount.add_argument("--absolute-path", action="store_true", help="Show full archived source paths inside each snapshot")
    mount.add_argument("-o", dest="fuse_options", action="append", default=[], metavar="OPTIONS", help="Accept read-only FUSE mount options (ro,nodev,nosuid,noexec)")
    keygen_recovery = commands.add_parser("keygen-recovery", help="Create an offline recovery key pair")
    keygen_recovery.add_argument("private_key", type=Path, metavar="PRIVATE-KEY")
    keygen_recovery.add_argument("public_key", type=Path, metavar="PUBLIC-KEY")
    state_export = commands.add_parser("export-state", parents=[server_options], help="Encrypt the local client state for one server")
    state_export.add_argument("--recipient", type=Path, required=True, metavar="PUBLIC-KEY")
    state_export.add_argument("--fingerprint", required=True, metavar="SHA256")
    state_export.add_argument("output", type=Path, metavar="EXPORT")
    state_import = commands.add_parser("import-state", help="Decrypt an export to a new client state file")
    state_import.add_argument("--private-key", type=Path, required=True, metavar="PRIVATE-KEY")
    state_import.add_argument("source", type=Path, metavar="EXPORT")
    state_import.add_argument("output", type=Path, metavar="STATE-TOML")
    args = parser.parse_args(argv)
    if args.command is None:
        parser.error("the following arguments are required: command")
    elif args.command == "mount":
        unsupported = {option for options in args.fuse_options for option in options.split(",")} - {"ro", "nodev", "nosuid", "noexec"}
        if unsupported:
            mount.error(f"unsupported FUSE mount options: {', '.join(sorted(unsupported))}")

    try:
        Log.configure(stdout_reserved=True)
        operations = RepositoryOperations()
        with Log.quiet() if getattr(args, "quiet", False) else nullcontext():
            match args.command:
                case "server-list":
                    operations.server_list()
                case "show-set-config":
                    operations.show_set_config(args.name, server=args.server)
                case "init":
                    operations.init(
                        args.server,
                        selected_sets=args.sets,
                        path=args.path,
                        passphrase=args.passphrase,
                        argon2id=args.argon2id,
                        skip_ssh=args.skip_ssh,
                        unattended=args.unattended,
                        id_hash=args.hash,
                        client_id=args.uuid,
                    )
                case "add-set":
                    asyncio.run(operations.add_set(args.name, server=args.server, id_hash=args.hash, key_id=args.key_domain, new_key_domain=args.new_key_domain))
                case "list-state":
                    operations.list_state(server=args.server)
                case "keygen-recovery":
                    from p8472backup.client.recovery_state import recovery_keygen as generate_recovery_key

                    print(generate_recovery_key(args.private_key, args.public_key))
                case "export-state":
                    from p8472backup.client.recovery_state import export_state

                    export_state(args.server, args.recipient, args.fingerprint, args.output)
                case "import-state":
                    from p8472backup.client.recovery_state import import_state

                    import_state(args.private_key, args.source, args.output)
                case "repo-info":
                    operations.repo_info(server=args.server, name=args.set_name)
                case "remove-set":
                    operations.remove_set(args.name, server=args.server)
                case "remove-repo":
                    operations.remove_repo(server=args.server)
                case "remove-snapshot":
                    operations.remove_snapshot(args.snapshot, server=args.server)
                case "backup":
                    asyncio.run(BackupOperations.push(args.name, server=args.server, comment=args.comment, use_file_cache=args.files_cache != "disabled"))
                case "backup-all":
                    asyncio.run(BackupOperations.push_all(comment=args.comment, use_file_cache=args.files_cache != "disabled"))
                case "list":
                    BackupOperations.list(server=args.server, name=args.set_name, newest=args.newest)
                case "list-paths":
                    asyncio.run(list_snapshot_paths(server=args.server, name=args.set_name, snapshot_id=args.snapshot))
                case "snapshot-info":
                    asyncio.run(snapshot_info(args.snapshot, server=args.server))
                case "snapshot-diff":
                    asyncio.run(snapshot_diff(args.old_snapshot, args.new_snapshot, server=args.server))
                case "prune":
                    BackupOperations.prune(server=args.server, name=args.set_name, dry_run=args.dry_run)
                case "cleanup":
                    BackupOperations.cleanup(server=args.server, name=args.set_name)
                case "compact":
                    BackupOperations.compact(server=args.server)
                case "check":
                    asyncio.run(check(server=args.server, repository_only=args.repository_only, verify_data=args.verify_data))
                case "recover":
                    if not asyncio.run(recover(args.path, server=args.server, name=args.set_name, snapshot_id=args.snapshot, force=args.force, strip_components=args.strip_components)):
                        raise SystemExit(1)
                case "restore":
                    if not asyncio.run(restore(server=args.server, name=args.set_name, snapshot_id=args.snapshot, force=args.force)):
                        raise SystemExit(1)
                case "mount":
                    try:
                        from .mount_operations import run_mount
                    except ModuleNotFoundError as error:
                        if error.name not in ("pyfuse3", "trio"):
                            raise
                        raise ValueError("Install python3-pyfuse3 to mount snapshots") from error

                    run_mount(args.mountpoint, server=args.server, name=args.set_name, snapshot_id=args.snapshot, foreground=args.foreground, absolute_path=args.absolute_path)
                case "server-version":
                    _run_server_version(args)
    except (OSError, ValueError, asyncio.IncompleteReadError, InconsistentStateError) as error:
        operation = "Server version request" if args.command == "server-version" else args.command.capitalize()
        Log.error("%s failed: %s", operation, str(error) or type(error).__name__)
        raise SystemExit(1) from error
    except KeyboardInterrupt:
        raise SystemExit(130) from None


def _run_server_version(args: argparse.Namespace) -> None:
    """Print the version retrieved over SSH from the selected server."""
    with locked_client_state(args.server) as (_, state, _):
        command = ClientConnection.ssh_command_for_state(state)
    print(asyncio.run(_server_version(command)))


async def _server_version(command: list[str]) -> str:
    """Read the server version and validate it as printable text."""
    version = (await ClientConnection.exchange(Action.VERSION, MAX_VERSION_BYTES, command=command)).decode("utf-8")
    if not version.isprintable():
        raise ValueError("Invalid version response text")
    return version


if __name__ == "__main__":
    __package__ = __package__ or "p8472backup.client"
    main()

# SDG
