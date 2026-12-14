"""Run the daily pull and maintenance jobs."""

import asyncio
from contextlib import suppress
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

from p8472backup.common.error import InconsistentStateError, MemoryLimitError, ServerBusyError
from p8472backup.common.log import Log
from p8472backup.common.ssh_keys import SERVER_SSH_IDENTITY, check_private_key, known_host_entries, ssh_command, ssh_directory
from p8472backup.server import trusted_time
from p8472backup.server.admission import has_capacity
from p8472backup.server.repository_service import RepositoryService
from p8472backup.server.snapshot_service import DEFAULT_COMPACT_THRESHOLD_PERCENT, configured_protection_duration
from p8472backup.storage.file.packs import DEFAULT_TARGET_SIZE


DEFAULT_PULL_START = time(2)
DEFAULT_PULL_PAUSE_SECONDS = 5 * 60
DEFAULT_COMPACT_PAUSE_SECONDS = 30 * 60
DEFAULT_COMPACT_START: Literal[0] = 0
_CHECK_INTERVAL_SECONDS = 30


class Scheduler:
    """Run the daily jobs in order in the server's event loop."""

    def __init__(
        self,
        *,
        pull_start: time = DEFAULT_PULL_START,
        pull_pause_seconds: float = DEFAULT_PULL_PAUSE_SECONDS,
        compact_start: Literal[0] | time = DEFAULT_COMPACT_START,
        compact_pause_seconds: float = DEFAULT_COMPACT_PAUSE_SECONDS,
        storage_root: Path | None = None,
        pull_storage_root: Path | None = None,
        compact_threshold_percent: int = DEFAULT_COMPACT_THRESHOLD_PERCENT,
        protection_duration: timedelta | None = None,
        target_pack_size_bytes: int = DEFAULT_TARGET_SIZE,
    ) -> None:
        if not 0 <= compact_threshold_percent <= 100:
            raise ValueError("Compaction threshold must be between 0 and 100 percent")
        self._storage_root = storage_root
        self._pull_storage_root = pull_storage_root
        self._pull_start = pull_start
        self._pull_pause_seconds = pull_pause_seconds
        self._compact_start = compact_start
        self._compact_pause_seconds = compact_pause_seconds
        self._compact_threshold_percent = compact_threshold_percent
        self._protection_duration = configured_protection_duration(protection_duration)
        self._target_pack_size_bytes = target_pack_size_bytes

    async def run(self) -> None:
        """Run today's batch once it is due, then wait for the next day."""
        last_pull: date | None = None
        last_compact: date | None = None
        compact_due: date | None = None
        while True:
            now = trusted_time.server_clock.now()
            pull_now = now.astimezone(self._pull_start.tzinfo or UTC)
            pull_day = pull_now.date()
            if (last_pull is None or pull_day > last_pull) and self._start_is_due(pull_now, self._pull_start):
                last_pull = pull_day
                Log.info("Dispatching daily pull batch")
                await self._run_pull_batch()
                if self._compact_start == 0:
                    await asyncio.sleep(self._compact_pause_seconds)
                    compact_due = pull_day
                now = trusted_time.server_clock.now()

            if isinstance(self._compact_start, time):
                compact_now = now.astimezone(self._compact_start.tzinfo or UTC)
                compact_day = compact_now.date()
                if (compact_due is None or compact_day > compact_due) and self._start_is_due(compact_now, self._compact_start):
                    compact_due = compact_day

            compact_is_due = compact_due is not None and (last_compact is None or compact_due > last_compact)
            if compact_is_due and has_capacity("maintenance") and await self._compact():
                last_compact = compact_due

            await asyncio.sleep(_CHECK_INTERVAL_SECONDS)

    @staticmethod
    def _start_is_due(local_now: datetime, start: time) -> bool:
        # A forward clock change can skip the scheduled wall time.
        if local_now.time() >= start.replace(tzinfo=None):
            return True
        # During a backward clock change, use the first occurrence of the start time.
        first_start = datetime.combine(local_now.date(), start, tzinfo=local_now.tzinfo).replace(fold=0)
        return local_now.astimezone(UTC) >= first_start.astimezone(UTC)

    async def _run_pull_batch(self) -> None:
        clients = await asyncio.to_thread(self._pull_jobs)
        for index, client_id in enumerate(clients):
            if index:
                await asyncio.sleep(self._pull_pause_seconds)
            while True:
                trusted_time.server_clock.now()
                if has_capacity("backup"):
                    try:
                        await self._pull(client_id)
                    except ServerBusyError:
                        # The facade can lose the slot to a concurrent operation.
                        pass
                    except MemoryLimitError:
                        # The facade has reported the rejected backup.
                        break
                    except (OSError, ValueError, InconsistentStateError) as error:
                        Log.warning("Pull failed client_id=%s reason=%s detail=%.500r", client_id, type(error).__name__, str(error))
                        break
                    else:
                        break
                await asyncio.sleep(_CHECK_INTERVAL_SECONDS)

    def _pull_jobs(self) -> tuple[UUID, ...]:
        """Discover each client with active pull sets once."""
        storage_root = self._pull_storage_root
        if storage_root is None:
            return ()
        try:
            jobs = RepositoryService().list_pull_jobs(storage_root)
        except OSError as error:
            Log.warning("Pull could not list repositories reason=%s", type(error).__name__)
            return ()
        return tuple(dict.fromkeys(client_id for client_id, _ in jobs))

    def _pull_is_current(self, client_id: UUID) -> bool:
        """Recheck eligibility after waiting for capacity."""
        if self._pull_storage_root is None:
            return False
        with RepositoryService().locked_repository(self._pull_storage_root, client_id) as (repository, _):
            return repository.mode == "pull" and not repository.deleted and any(not backup_set.deleted for backup_set in repository.backup_sets.values())

    async def _pull(self, client_id: UUID) -> None:
        """Trigger a client backup over its pinned SSH alias and await completion."""
        if not await asyncio.to_thread(self._pull_is_current, client_id):
            return
        alias = str(client_id)
        directory = ssh_directory()
        identity = directory / SERVER_SSH_IDENTITY
        known_hosts = directory / "known_hosts"
        if not await asyncio.to_thread(known_host_entries, known_hosts, alias):
            raise ValueError(f"No pinned SSH host key for {alias}")
        check_private_key(identity)
        command = [
            *ssh_command(alias),
            "-o",
            f'UserKnownHostsFile="{known_hosts}"',
            "-o",
            "GlobalKnownHostsFile=none",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "IdentityAgent=none",
            "-o",
            "PreferredAuthentications=publickey",
            "-o",
            "ServerAliveInterval=30",
            "-i",
            str(identity),
            "--",
            alias,
            "pull",
        ]
        Log.info("Pull started client_id=%s", client_id)
        process = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL)
        try:
            status = await process.wait()
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if status:
            Log.warning("Pull failed client_id=%s ssh_exit_status=%d", client_id, status)
        else:
            Log.info("Pull completed client_id=%s", client_id)

    async def _compact(self) -> bool:
        """Process due maintenance and return False when capacity requires a retry."""
        storage_root = self._storage_root
        if storage_root is None:
            return True

        Log.info("Dispatching scheduled repository maintenance")
        repositories = RepositoryService()
        try:
            deleting = await asyncio.to_thread(repositories.list_client_ids, storage_root, deleting=True)
            client_ids = await asyncio.to_thread(repositories.list_client_ids, storage_root)
        except OSError as error:
            Log.warning("Repository maintenance could not list repositories reason=%s", type(error).__name__)
            return True

        for client_id in deleting:
            if not has_capacity("maintenance") or not await asyncio.to_thread(repositories.finish_deletion, storage_root, client_id):
                return False
        for client_id in client_ids:
            if not has_capacity("maintenance") or not await asyncio.to_thread(
                repositories.maintain_repository,
                storage_root,
                client_id,
                protection_duration=self._protection_duration,
                compact_threshold_percent=self._compact_threshold_percent,
                target_pack_size_bytes=self._target_pack_size_bytes,
            ):
                return False
        return True
