#!/usr/bin/env python3
"""Entry point for the 8472backup server service."""

import asyncio
from os import getenv
from pathlib import Path
from socket import getfqdn

from p8472backup.common.log import Log
from p8472backup.common.ssh_keys import SERVER_SSH_IDENTITY, ensure_ssh_key_pair
from p8472backup.server import admission, memory, metadata_recovery, trusted_time
from p8472backup.server.config import ServerConfig
from p8472backup.server.scheduler.scheduler import Scheduler
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.trusted_time import TrustedTime, TrustedTimeError
from p8472backup.server.unix_socket import DEFAULT_SOCKET_PATH, open_unix_socket


VERSION: str = "0.1-dev"


def main() -> None:
    """Start the server service."""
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
        recovery_state = None
        try:
            server_fqdn = getfqdn()
            dev_root = getenv("P8472BACKUP_DEV_STORAGE_ROOT")
            dev = dev_root is not None
            storage_root = config.storage_root
            state_directory = config.state_directory
            pull_key = b""
            if dev_root is not None:
                if not dev_root:
                    raise ValueError("P8472BACKUP_DEV_STORAGE_ROOT must name an existing directory")
                storage_root = Path(dev_root).resolve(strict=True)
                if not storage_root.is_dir():
                    raise NotADirectoryError(storage_root)
                state_directory = storage_root / ".server-state"
            else:
                _, pull_key = await asyncio.to_thread(ensure_ssh_key_pair, SERVER_SSH_IDENTITY, comment=f"{SERVER_SSH_IDENTITY}@{server_fqdn}")
            recovery_state = metadata_recovery.state_directory_override.set(state_directory)
            facade = None
            if storage_root is not None:
                facade = ServerFacade(
                    storage_root,
                    server_fqdn=server_fqdn,
                    protection_duration=config.minimum_protection,
                    compact_threshold_percent=config.compact_threshold_percent,
                    target_pack_size_bytes=config.target_pack_size_bytes,
                )

            async with open_unix_socket(socket_path, facade=facade, dev=dev, pull_key=pull_key):
                tasks = [asyncio.create_task(clock.run(), name="trusted-time")]
                try:
                    if dev:
                        Log.info("Development server started version=%s socket=%s storage_root=%s", VERSION, socket_path, storage_root)
                    else:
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
                        tasks.append(asyncio.create_task(scheduler.run(), name="scheduler"))
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in tasks:
                        if task.done():
                            task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if recovery_state is not None:
                metadata_recovery.state_directory_override.reset(recovery_state)
            memory.memory_budget_override.reset(budget)
            admission.operation_limits_override.reset(limits)
            del trusted_time.server_clock
    finally:
        clock.close()


if __name__ == "__main__":
    main()
