"""Run the local 8472backup client."""

import argparse
import asyncio
from contextlib import suppress
from dataclasses import replace
from os import getenv, scandir
from pathlib import Path
from secrets import randbits
from shutil import which

from p8472backup.client.config import load_init_config
from p8472backup.client.state import prepare_dev_state
from p8472backup.common.log import Log
from p8472backup.protocol.header import MAX_VERSION_BYTES, NO_SUB_ACTION, PROTOCOL_VERSION, Action, FrameHeader


_SYSTEM_CONFIG_DIR = Path("/etc/8472backup")


def find_config_dir() -> Path | None:
    """Return the first client configuration directory containing a TOML file."""
    for location in (getenv("8472BACKUP_CONFIG_DIR"), "~/.config/8472backup", "~/.8472backup", _SYSTEM_CONFIG_DIR):
        if not location:
            continue
        directory = Path(location).expanduser()
        try:
            with scandir(directory) as entries:
                if any(entry.name.endswith(".toml") and entry.is_file() for entry in entries):
                    return directory
        except FileNotFoundError, NotADirectoryError:
            continue
    return None


def main(argv: list[str] | None = None) -> None:
    """Run the requested client command."""
    parser = argparse.ArgumentParser(prog="8472backup")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="Show the server version")
    init = commands.add_parser("init", help="Prepare client state for repository initialization")
    init.add_argument("server", help="Backup server name or IP address")
    init.add_argument("--sets", action="append", metavar="NAMES", help="Select backup sets by name, separated by commas")
    init.add_argument("--dev", action="store_true", help="Use the local development state directory")
    init.add_argument("--passphrase", help="Use this passphrase for the shared backup key domain")
    args = parser.parse_args(argv)

    try:
        Log.configure(stdout_reserved=True)
        if args.command == "init":
            directory = find_config_dir()
            if directory is None:
                raise ValueError("No client configuration directory found")
            config = load_init_config(directory, args.sets)
            if args.dev:
                prepare_dev_state(args.server, config.backup_sets, args.passphrase)
            raise ValueError("Repository initialization is not implemented yet")
        print(asyncio.run(_server_version()))
    except (OSError, ValueError, asyncio.IncompleteReadError) as error:
        operation = "Init" if args.command == "init" else "Version request"
        Log.error("%s failed: %s", operation, str(error) or type(error).__name__)
        raise SystemExit(1) from error
    except KeyboardInterrupt:
        raise SystemExit(130) from None


async def _server_version() -> str:
    connector = which("8472backup-connector")
    if connector is None:
        raise FileNotFoundError("8472backup-connector was not found in PATH")

    process = await asyncio.create_subprocess_exec(connector, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        reader, writer = process.stdout, process.stdin
        if reader is None or writer is None:
            raise RuntimeError("Connector pipes are unavailable")

        request = FrameHeader(PROTOCOL_VERSION, Action.VERSION, NO_SUB_ACTION, request_id=randbits(32), payload_length=0)
        async with asyncio.timeout(10):
            try:
                writer.write(request.to_bytes())
                await writer.drain()
                writer.close()
                response = await FrameHeader.read_from(reader)
                if response != replace(request, payload_length=response.payload_length) or not 0 < response.payload_length <= MAX_VERSION_BYTES:
                    raise ValueError("Invalid version response header")
                version = (await reader.readexactly(response.payload_length)).decode("utf-8")
            except ConnectionError, asyncio.IncompleteReadError:
                # A failed connector reports its own diagnostic on stderr.
                if await process.wait() != 0:
                    raise SystemExit(1) from None
                raise

            if await reader.read(1):
                raise ValueError("Unexpected data after version response")
            if await process.wait() != 0:
                raise SystemExit(1)
            if not version.isprintable():
                raise ValueError("Invalid version response text")
            return version
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()


if __name__ == "__main__":
    main()
