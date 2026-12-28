# JJ
"""Run the local 8472backup server administration CLI."""

import argparse
from socket import gethostname
from uuid import UUID

from p8472backup import __version__
from p8472backup.common.error import InconsistentStateError, MemoryLimitError
from p8472backup.common.log import Log
from p8472backup.server import memory, metadata_recovery
from p8472backup.server.config import ServerConfig
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.trusted_time import TrustedTime


def main(argv: list[str] | None = None) -> None:
    """Run the requested server administration command."""
    parser = argparse.ArgumentParser(prog="8472backup-admin", epilog="Run as the server service account with the same server.toml configuration.")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("test", help="Validate the local server configuration")
    rebuild = commands.add_parser("rebuild-index", help="Rebuild the location indexes of a client repository")
    rebuild.add_argument("client_id", type=UUID, metavar="CLIENT-UUID", help="Select the repository by its client UUID")
    args = parser.parse_args(argv)

    try:
        Log.configure(stdout_reserved=True)
        config = ServerConfig.load()
        if args.command == "test":
            _test_configuration(config)
            return
        if config.storage_root is None:
            raise ValueError("Set storage.storage_root in server.toml")
        with memory.memory_budget_override.set(config.memory_budget_mib * 1024**2), metadata_recovery.state_directory_override.set(config.state_directory):
            ServerFacade(config.storage_root, server_fqdn=gethostname()).rebuild_index(args.client_id)
    except (OSError, ValueError, InconsistentStateError, MemoryLimitError) as error:
        operation = "Configuration test failed" if args.command == "test" else f"Index rebuild failed for client {args.client_id}"
        Log.error("%s: %s", operation, str(error) or type(error).__name__)
        raise SystemExit(1) from error
    except KeyboardInterrupt:
        raise SystemExit(130) from None

    print(f"Location indexes rebuilt for client {args.client_id}")


def _test_configuration(config: ServerConfig) -> None:
    TrustedTime.validate_sources(config.time_sources)
    config.check_storage_directories()
    print(f"Configuration OK ({config.source_path or 'defaults'})")


if __name__ == "__main__":
    main()

# SDG
