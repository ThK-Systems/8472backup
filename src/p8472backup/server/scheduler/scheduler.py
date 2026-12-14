"""Run daily repository maintenance."""

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from p8472backup.common.log import Log
from p8472backup.server import trusted_time
from p8472backup.server.admission import has_capacity
from p8472backup.server.repository_service import RepositoryService
from p8472backup.server.snapshot_service import DEFAULT_COMPACT_THRESHOLD_PERCENT, configured_protection_duration
from p8472backup.storage.file.packs import DEFAULT_TARGET_SIZE


DEFAULT_COMPACT_START = time(4, tzinfo=ZoneInfo("Europe/Berlin"))
_CHECK_INTERVAL_SECONDS = 30


class Scheduler:
    """Run maintenance in the server's event loop."""

    def __init__(
        self,
        *,
        compact_start: time = DEFAULT_COMPACT_START,
        storage_root: Path | None = None,
        compact_threshold_percent: int = DEFAULT_COMPACT_THRESHOLD_PERCENT,
        protection_duration: timedelta | None = None,
        target_pack_size_bytes: int = DEFAULT_TARGET_SIZE,
    ) -> None:
        if not 0 <= compact_threshold_percent <= 100:
            raise ValueError("Compaction threshold must be between 0 and 100 percent")
        self._storage_root = storage_root
        self._compact_start = compact_start
        self._compact_threshold_percent = compact_threshold_percent
        self._protection_duration = configured_protection_duration(protection_duration)
        self._target_pack_size_bytes = target_pack_size_bytes

    async def run(self) -> None:
        """Run today's batch once it is due, then wait for the next day."""
        last_compact: date | None = None
        compact_due: date | None = None
        while True:
            compact_now = trusted_time.server_clock.now().astimezone(self._compact_start.tzinfo or UTC)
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
