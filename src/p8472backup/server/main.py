"""Entry point for the 8472backup server service."""

import asyncio
import sys
from socket import getfqdn

from p8472backup import __version__
from p8472backup.common.log import Log
from p8472backup.common.ssh_keys import SERVER_SSH_IDENTITY, ensure_ssh_key_pair
from p8472backup.server import admission, memory, metadata_recovery, trusted_time
from p8472backup.server.config import ServerConfig
from p8472backup.server.scheduler.scheduler import Scheduler
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.trusted_time import TrustedTime, TrustedTimeError
from p8472backup.server.unix_socket import DEFAULT_SOCKET_PATH, open_unix_socket


VERSION = __version__


def main() -> None:
    """Start the server service."""
    if sys.argv[1:] == ["--version"]:
        print(VERSION)
        return

    try:
        Log.configure()
    except ValueError as error:
        Log.error("Server could not configure logging: %s", error)
        raise SystemExit(1) from error

    try:
        asyncio.run(_run_server())
    except TrustedTimeError as error:
        Log.error("Server stopped: %s", error)
        raise SystemExit(1) from error
    except KeyboardInterrupt:
        Log.info("Server stopped by operator")
        raise SystemExit(130) from None
    except (OSError, ValueError) as error:
        Log.error("Server stopped: %s", error)
        raise SystemExit(1) from error
    except Exception as error:
        Log.error("Server stopped unexpectedly reason=%s detail=%.500r", type(error).__name__, str(error))
        raise SystemExit(1) from error
    else:
        Log.info("Server stopped")


async def _run_server() -> None:
    Log.info("Starting server")
    config = ServerConfig.load()
    socket_path = config.socket_path or DEFAULT_SOCKET_PATH
    clock = TrustedTime(config.time_sources, refresh_interval=config.time_refresh_seconds)
    try:
        await clock.synchronize()
        trusted_time.server_clock = clock
        limits = admission.operation_limits_override.set((config.max_repository_operations, config.max_backup_jobs))
        budget = memory.memory_budget_override.set(config.memory_budget_mib * 1024**2)
        recovery_state = metadata_recovery.state_directory_override.set(config.state_directory)
        try:
            server_fqdn = getfqdn()
            storage_root = config.storage_root
            _, pull_key = await asyncio.to_thread(ensure_ssh_key_pair, SERVER_SSH_IDENTITY, comment=f"{SERVER_SSH_IDENTITY}@{server_fqdn}")
            facade = None
            if storage_root is not None:
                facade = ServerFacade(
                    storage_root,
                    server_fqdn=server_fqdn,
                    protection_duration=config.minimum_protection,
                    compact_threshold_percent=config.compact_threshold_percent,
                    target_pack_size_bytes=config.target_pack_size_bytes,
                )

            async with open_unix_socket(socket_path, facade=facade, pull_key=pull_key):
                Log.info("Server started version=%s socket=%s", VERSION, socket_path)
                scheduler = Scheduler(
                    pull_storage_root=storage_root,
                    pull_start=config.pull_start,
                    pull_pause_seconds=config.pull_pause_seconds,
                    storage_root=storage_root,
                    compact_start=config.compact_start or 0,
                    compact_pause_seconds=config.compact_pause_seconds,
                    compact_threshold_percent=config.compact_threshold_percent,
                    protection_duration=config.minimum_protection,
                    target_pack_size_bytes=config.target_pack_size_bytes,
                )
                tasks = [asyncio.create_task(clock.run(), name="trusted-time"), asyncio.create_task(scheduler.run(), name="scheduler")]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in tasks:
                        if task.done():
                            task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            metadata_recovery.state_directory_override.reset(recovery_state)
            memory.memory_budget_override.reset(budget)
            admission.operation_limits_override.reset(limits)
            del trusted_time.server_clock
    finally:
        clock.close()


if __name__ == "__main__":
    main()
