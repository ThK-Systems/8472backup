# JJ
"""Entry point for the 8472backup server service."""

import asyncio
import os
import sys
from fcntl import LOCK_EX, flock
from pathlib import Path
from pwd import getpwuid
from socket import getfqdn

from p8472backup import __version__
from p8472backup.common.log import Log
from p8472backup.common.ssh_keys import ssh_directory, write_ssh_file
from p8472backup.server import admission, memory, metadata_recovery, trusted_time
from p8472backup.server.config import ServerConfig
from p8472backup.server.metrics import ServerMetrics, current_metrics, open_metrics_endpoint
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
    config.check_storage_directories(repair_modes=True)
    _prepare_authorized_keys()
    socket_path = config.socket_path or DEFAULT_SOCKET_PATH
    memory_budget = config.memory_budget_mib * 1024**2
    metrics = ServerMetrics(backup_jobs_limit=config.max_backup_jobs, memory_budget_bytes=memory_budget) if config.metrics_enabled else None
    clock = TrustedTime(config.time_sources, refresh_interval=config.time_refresh_seconds)
    metrics_token = current_metrics.set(metrics)
    try:
        await clock.synchronize()
        trusted_time.server_clock = clock
        limits = admission.operation_limits_override.set((config.max_repository_operations, config.max_backup_jobs))
        budget = memory.memory_budget_override.set(memory_budget)
        recovery_state = metadata_recovery.state_directory_override.set(config.state_directory)
        try:
            server_fqdn = getfqdn()
            storage_root = config.storage_root
            facade = None
            if storage_root is not None:
                facade = ServerFacade(
                    storage_root,
                    server_fqdn=server_fqdn,
                    protection_duration=config.minimum_protection,
                    mount_idle_timeout=config.mount_idle_timeout,
                    compact_threshold_percent=config.compact_threshold_percent,
                    target_pack_size_bytes=config.target_pack_size_bytes,
                )

            async with open_unix_socket(socket_path, facade=facade), open_metrics_endpoint(metrics, config.metrics_address, config.metrics_port) as metrics_port:
                Log.info("Server started version=%s socket=%s", VERSION, socket_path)
                scheduler = Scheduler(
                    storage_root=storage_root,
                    compact_start=config.compact_start,
                    compact_threshold_percent=config.compact_threshold_percent,
                    protection_duration=config.minimum_protection,
                    target_pack_size_bytes=config.target_pack_size_bytes,
                )
                tasks = [asyncio.create_task(clock.run(), name="trusted-time"), asyncio.create_task(scheduler.run(), name="scheduler")]
                if metrics_port is not None and metrics is not None and storage_root is not None:
                    tasks.append(asyncio.create_task(metrics.refresh_loop(storage_root, config.minimum_protection), name="metrics-cache"))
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
        current_metrics.reset(metrics_token)
        clock.close()


def _prepare_authorized_keys() -> None:
    """Provide a private authorized_keys file for the SSH service account."""
    try:
        account = getpwuid(os.geteuid())
    except KeyError:
        return
    if account.pw_name != "_8472backup":
        return

    directory = ssh_directory(home=Path(account.pw_dir))
    path = directory / "authorized_keys"
    if path.exists(follow_symlinks=False):
        return
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flock(directory_fd, LOCK_EX)
        write_ssh_file(path, b"", directory_fd, mode=0o600, replace_existing=False)
    except FileExistsError:
        return
    finally:
        os.close(directory_fd)
    Log.info("Created SSH authorized keys file at %s", path)


if __name__ == "__main__":
    main()

# SDG
