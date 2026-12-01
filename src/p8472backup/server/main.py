#!/usr/bin/env python3
"""Entry point for the 8472backup server service."""

import asyncio
from os import getenv
from pathlib import Path
from socket import getfqdn

from p8472backup.common.log import Log
from p8472backup.protocol.header import MAX_PUBLIC_KEY_BYTES
from p8472backup.server import metadata_recovery, trusted_time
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
    except OSError as error:
        Log.error("Server stopped: %s", error)
        raise SystemExit(1) from error
    except Exception as error:
        Log.error("Server stopped unexpectedly reason=%s detail=%.500r", type(error).__name__, str(error))
        raise SystemExit(1) from error
    else:
        Log.info("Server stopped")


async def _run_server() -> None:
    dev_root = getenv("P8472BACKUP_DEV_STORAGE_ROOT")
    if dev_root is not None:
        if not dev_root:
            raise ValueError("P8472BACKUP_DEV_STORAGE_ROOT must name an existing directory")
        root = Path(dev_root).resolve(strict=True)
        if not root.is_dir():
            raise NotADirectoryError(root)
        dev_facade = ServerFacade(root, server_fqdn=getfqdn())
        recovery_state = metadata_recovery.state_directory_override.set(root / ".server-state")
        try:
            async with open_unix_socket(DEFAULT_SOCKET_PATH, facade=dev_facade, dev=True):
                Log.info("Development server started version=%s socket=%s storage_root=%s", VERSION, DEFAULT_SOCKET_PATH, root)
                await asyncio.Future[None]()
        finally:
            metadata_recovery.state_directory_override.reset(recovery_state)
        return

    storage_root = getenv("P8472BACKUP_STORAGE_ROOT")
    facade = ServerFacade(Path(storage_root), server_fqdn=getfqdn()) if storage_root else None
    pull_key = b""
    pull_key_path = getenv("P8472BACKUP_PULL_PUBLIC_KEY")
    if pull_key_path:
        with Path(pull_key_path).open("rb") as stream:
            pull_key = stream.read(MAX_PUBLIC_KEY_BYTES + 1).strip()
        if not 0 < len(pull_key) <= MAX_PUBLIC_KEY_BYTES:
            raise ValueError("Invalid server pull public key length")
    clock = TrustedTime()
    try:
        await clock.synchronize()
        trusted_time.server_clock = clock
        try:
            async with open_unix_socket(DEFAULT_SOCKET_PATH, facade=facade, pull_key=pull_key):
                Log.info("Server started version=%s socket=%s", VERSION, DEFAULT_SOCKET_PATH)
                clock_task = asyncio.create_task(clock.run(), name="trusted-time")
                scheduler_task = asyncio.create_task(Scheduler().run(), name="scheduler")
                tasks = (clock_task, scheduler_task)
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
            del trusted_time.server_clock
    finally:
        clock.close()


if __name__ == "__main__":
    main()
