"""Export server counters and cached repository status to Prometheus."""

from __future__ import annotations

import asyncio
from collections import Counter as ObjectCounts
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from stat import S_ISREG
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, cast

from p8472backup.common.error import InconsistentStateError, MemoryLimitError
from p8472backup.common.log import Log
from p8472backup.server import admission, memory
from p8472backup.server.json_file import is_json_object, read_json_file


if TYPE_CHECKING:
    from datetime import timedelta
    from pathlib import Path
    from uuid import UUID

    from prometheus_client.core import Metric
    from prometheus_client.registry import Collector


_PREFIX = "p8472backup_"
_REPOSITORY_REFRESH_SECONDS = 60
_OPERATIONS = ("backup", "check", "check_snapshot", "cleanup", "compact", "prune", "recover", "restore")
current_metrics: ContextVar[ServerMetrics | None] = ContextVar("server_metrics", default=None)


@dataclass(frozen=True)
class _SetStatus:
    latest_commit: float
    protected: int
    unprotected: int
    interrupted: int | None


@dataclass(frozen=True)
class _RepositoryStatus:
    pack_bytes: int
    compaction_pending: bool
    sets: dict[UUID, _SetStatus]


class ServerMetrics:
    """Store event metrics and publish a coherent view of repository status."""

    def __init__(self, *, backup_jobs_limit: int, memory_budget_bytes: int) -> None:
        from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, disable_created_metrics

        disable_created: Callable[[], None] = disable_created_metrics
        disable_created()
        self.registry = CollectorRegistry()
        self.operations = Counter(_PREFIX + "operations_total", "Completed server operations.", ("operation", "result"), registry=self.registry)
        self.duration = Histogram(_PREFIX + "operation_duration_seconds", "Server operation duration in seconds.", ("operation",), buckets=(0.01, 0.1, 0.5, 1, 5, 15, 60, 300, 1800, 3600), registry=self.registry)
        for operation in _OPERATIONS:
            self.duration.labels(operation)
            self.operations.labels(operation, "success")
            self.operations.labels(operation, "error")

        Gauge(_PREFIX + "backup_jobs_active", "Active backup jobs.", registry=self.registry).set_function(admission.active_backup_jobs)
        Gauge(_PREFIX + "backup_jobs_limit", "Configured backup job limit.", registry=self.registry).set(backup_jobs_limit)
        self.backup_waits = Counter(_PREFIX + "backup_admission_waits_total", "Backup start requests deferred by the server.", registry=self.registry)
        Gauge(_PREFIX + "workspace_memory_reserved_bytes", "Bytes reserved by active repository operations.", registry=self.registry).set_function(memory.reserved_workspace_bytes)
        Gauge(_PREFIX + "workspace_memory_budget_bytes", "Server workspace memory budget in bytes.", registry=self.registry).set(memory_budget_bytes)
        self.received_bytes = Counter(_PREFIX + "backup_received_bytes_total", "Bytes in complete backup upload frames, including object headers.", registry=self.registry)
        self.reused_objects = Counter(_PREFIX + "backup_reused_objects_total", "Distinct announced objects already stored for the backup, counted once per run.", registry=self.registry)
        self.compaction_reclaimed = Gauge(_PREFIX + "compaction_last_net_reclaimed_bytes", "Net bytes reclaimed by the last compaction.", ("client_id",), registry=self.registry)
        self.last_sync = Gauge(_PREFIX + "trusted_time_last_sync_timestamp_seconds", "Unix time of the last successful NTS synchronization.", registry=self.registry)
        self.agreeing_sources = Gauge(_PREFIX + "trusted_time_agreeing_sources", "Sources agreeing at the last successful NTS synchronization.", registry=self.registry)

        self._repositories: dict[UUID, _RepositoryStatus] = {}
        self._inventory: tuple[Metric, ...] = ()
        self._running_backups: set[tuple[UUID, UUID]] = set()
        self._running_lock = Lock()
        self._publish_inventory()
        self.registry.register(cast("Collector", self))

    def collect(self) -> Iterator[Metric]:
        """Return the cached inventory without reading disk or taking repository locks."""
        yield from self._inventory

    def record_operation(self, operation: str, started: float, *, succeeded: bool) -> None:
        """Record an operation outcome and its elapsed wall time."""
        self.operations.labels(operation, "success" if succeeded else "error").inc()
        self.duration.labels(operation).observe(monotonic() - started)

    def _publish_inventory(self) -> None:
        from prometheus_client.core import GaugeMetricFamily

        set_labels = ("client_id", "backup_set_id")
        latest = GaugeMetricFamily(_PREFIX + "last_snapshot_commit_timestamp_seconds", "Unix time of the latest published snapshot, or zero for an empty set.", labels=set_labels)
        snapshots = GaugeMetricFamily(_PREFIX + "snapshots", "Published snapshots by protection status.", labels=(*set_labels, "protection"))
        interrupted = GaugeMetricFamily(_PREFIX + "interrupted_backup_runs", "Backup run markers that require cleanup.", labels=set_labels)
        pack_bytes = GaugeMetricFamily(_PREFIX + "repository_pack_bytes", "Total bytes of finalized packs in the repository.", labels=("client_id",))
        pending = GaugeMetricFamily(_PREFIX + "compaction_pending", "Whether the repository is marked for compaction analysis.", labels=("client_id",))
        for client_id, repository in self._repositories.items():
            client = str(client_id)
            pack_bytes.add_metric((client,), repository.pack_bytes)
            pending.add_metric((client,), int(repository.compaction_pending))
            for set_id, status in repository.sets.items():
                labels = (client, str(set_id))
                latest.add_metric(labels, status.latest_commit)
                snapshots.add_metric((*labels, "protected"), status.protected)
                snapshots.add_metric((*labels, "unprotected"), status.unprotected)
                if status.interrupted is not None:
                    interrupted.add_metric(labels, status.interrupted)
        self._inventory = latest, snapshots, interrupted, pack_bytes, pending

    async def refresh_repositories(self, storage_root: Path, protection_duration: timedelta) -> None:
        """Refresh status outside the event loop without blocking repository operations."""
        from p8472backup.server.repository_service import RepositoryService
        from p8472backup.server.trusted_time import TrustedTimeError

        storage_root = storage_root.resolve()
        try:
            client_ids = await asyncio.to_thread(RepositoryService().list_client_ids, storage_root)
        except OSError as error:
            Log.warning("Metrics refresh could not list repositories reason=%s", type(error).__name__)
            return

        refreshed: dict[UUID, _RepositoryStatus] = {}
        for client_id in client_ids:
            try:
                refreshed[client_id] = await asyncio.to_thread(self._read_repository_status, storage_root, client_id, protection_duration)
            except FileNotFoundError, BlockingIOError:
                if client_id in self._repositories:
                    refreshed[client_id] = self._repositories[client_id]
            except (OSError, ValueError, InconsistentStateError, MemoryLimitError, TrustedTimeError) as error:
                Log.warning("Metrics refresh failed client_id=%s reason=%s", client_id, type(error).__name__)
                if client_id in self._repositories:
                    refreshed[client_id] = self._repositories[client_id]

        for client_id in self._repositories.keys() - set(client_ids):
            self.compaction_reclaimed.remove(str(client_id))
        self._repositories = refreshed
        await asyncio.to_thread(self._publish_inventory)

    async def refresh_loop(self, storage_root: Path, protection_duration: timedelta) -> None:
        """Refresh the cache on a schedule independent of HTTP requests."""
        while True:
            await self.refresh_repositories(storage_root, protection_duration)
            await asyncio.sleep(_REPOSITORY_REFRESH_SECONDS)

    def _read_repository_status(self, storage_root: Path, client_id: UUID, protection_duration: timedelta) -> _RepositoryStatus:
        from p8472backup.server import trusted_time
        from p8472backup.server.repository_service import REPOSITORY_METADATA_NAME, RepositoryService
        from p8472backup.server.snapshot_service import COMPACTION_MARKER, RUN_MARKER_PREFIX, SNAPSHOT_REGISTRY_NAME, SNAPSHOT_REGISTRY_VERSION, SnapshotService

        path = storage_root / str(client_id)
        metadata_path = path / REPOSITORY_METADATA_NAME
        registry_path = path / SNAPSHOT_REGISTRY_NAME
        before = _record_stamp(metadata_path), _record_stamp(registry_path)
        repository = RepositoryService.decode_metadata(path, read_json_file(metadata_path), client_id=client_id)
        registry = read_json_file(registry_path)
        if not is_json_object(registry) or type(registry.get("version")) is not int or registry["version"] != SNAPSHOT_REGISTRY_VERSION:
            raise ValueError("Invalid snapshot register")

        snapshots = SnapshotService()
        entries = snapshots.decode_registry_entries(repository, registry.get("snapshots"))
        active_sets = {set_id for set_id, backup_set in repository.backup_sets.items() if not backup_set.deleted}
        earliest, _ = trusted_time.server_clock.bounds()
        latest: dict[UUID, float] = {}
        protected: ObjectCounts[UUID] = ObjectCounts()
        unprotected: ObjectCounts[UUID] = ObjectCounts()
        for snapshot_id, set_id in entries.items():
            if set_id not in active_sets:
                continue
            snapshot_path = repository.snapshot_file(set_id, snapshot_id)
            _record_stamp(snapshot_path)
            data = read_json_file(snapshot_path)
            snapshot = snapshots.decode_snapshot_metadata(repository, set_id, snapshot_id, data)
            timestamp = snapshot.committed_at.timestamp()
            latest[set_id] = max(latest.get(set_id, timestamp), timestamp)
            counts = protected if earliest <= snapshots.protection_deadline(snapshot, protection_duration) else unprotected
            counts[set_id] += 1

        sets: dict[UUID, _SetStatus] = {}
        previous = self._repositories.get(client_id)
        for set_id in active_sets:
            directory = _checked_path(repository.snapshots_root / str(set_id))
            scope = client_id, set_id
            with self._running_lock:
                running = scope in self._running_backups
            interrupted = None
            if not running:
                before_directory = directory.stat().st_mtime_ns
                count = sum(entry.name.startswith(RUN_MARKER_PREFIX) for entry in directory.iterdir())
                with self._running_lock:
                    running = scope in self._running_backups
                if not running and directory.stat().st_mtime_ns == before_directory:
                    interrupted = count
            if interrupted is None and previous is not None and (status := previous.sets.get(set_id)) is not None:
                interrupted = status.interrupted
            sets[set_id] = _SetStatus(latest.get(set_id, 0), protected[set_id], unprotected[set_id], interrupted)

        key_ids = {backup_set.key_id for backup_set in repository.backup_sets.values()}
        pack_bytes = sum(snapshots.finalized_pack_bytes(_checked_path(repository.packs_root / str(key_id))) for key_id in key_ids)
        pending = (path / COMPACTION_MARKER).is_file(follow_symlinks=False)
        if before != (_record_stamp(metadata_path), _record_stamp(registry_path)):
            raise BlockingIOError("Repository records changed during metrics collection")
        return _RepositoryStatus(pack_bytes, pending, sets)


def _checked_path(path: Path) -> Path:
    if path.resolve() != path:
        raise InconsistentStateError(f"Unexpected path during metrics collection: {path.name}")
    return path


def _record_stamp(path: Path) -> tuple[int, int, int, int]:
    info = _checked_path(path).stat(follow_symlinks=False)
    if not S_ISREG(info.st_mode):
        raise InconsistentStateError(f"Unexpected metrics record: {path.name}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@contextmanager
def track_backup_run(client_id: UUID, backup_set_id: UUID) -> Iterator[None]:
    """Distinguish a live run marker from one left by an interrupted backup."""
    metrics = current_metrics.get()
    if metrics is None:
        yield
        return

    scope = client_id, backup_set_id
    with metrics._running_lock:
        metrics._running_backups.add(scope)
    try:
        yield
    finally:
        with metrics._running_lock:
            metrics._running_backups.remove(scope)


@contextmanager
def observe_operation(operation: str | None) -> Iterator[None]:
    """Observe an operation at its boundary, outside object and chunk loops."""
    metrics = current_metrics.get()
    if metrics is None or operation is None or operation not in _OPERATIONS:
        yield
        return

    started = monotonic()
    succeeded = False
    try:
        yield
        succeeded = True
    finally:
        metrics.record_operation(operation, started, succeeded=succeeded)


@asynccontextmanager
async def open_metrics_endpoint(metrics: ServerMetrics | None, address: str, port: int) -> AsyncIterator[int | None]:
    """Serve the metrics for the daemon lifetime with the Prometheus HTTP exporter."""
    if metrics is None:
        yield None
        return

    from prometheus_client import start_http_server

    try:
        server, thread = start_http_server(port, addr=address, registry=metrics.registry)
    except OSError as error:
        Log.warning("Metrics listener unavailable address=%s port=%d reason=%s", address, port, error)
        token = current_metrics.set(None)
        try:
            yield None
        finally:
            current_metrics.reset(token)
        return

    try:
        Log.info("Metrics listener started address=%s port=%d", address, server.server_port)
        yield server.server_port
    finally:
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        thread.join()
