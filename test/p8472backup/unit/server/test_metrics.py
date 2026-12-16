import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from p8472backup.archive.objects import TYPE_SNAPSHOT, Object
from p8472backup.server import trusted_time
from p8472backup.server.admission import reserve_operation
from p8472backup.server.metrics import ServerMetrics, current_metrics, open_metrics_endpoint
from p8472backup.server.repository_service import RepositoryService
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.trusted_time import TrustedTime


def test_metrics_endpoint_reports_live_counters_and_all_metric_families() -> None:
    metrics = ServerMetrics(backup_jobs_limit=3, memory_budget_bytes=128 * 1024**2)

    def scrape(port: int) -> str:
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
            connection.request("GET", "/metrics")
            response = connection.getresponse()
            assert response.status == 200
            return response.read().decode()

    async def check() -> str:
        async with open_metrics_endpoint(metrics, "127.0.0.1", 0) as port:
            assert port is not None
            with reserve_operation("backup"):
                return await asyncio.to_thread(scrape, port)

    exposition = asyncio.run(check())
    assert exposition.count("# TYPE p8472backup_") == 17
    assert "p8472backup_backup_jobs_active 1.0\n" in exposition
    assert "p8472backup_backup_jobs_limit 3.0\n" in exposition
    reserved = next(line.rsplit(maxsplit=1)[1] for line in exposition.splitlines() if line.startswith("p8472backup_workspace_memory_reserved_bytes "))
    assert float(reserved) == 1024**2


def test_repository_metrics_follow_snapshots_cleanup_and_compaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Mock(spec=TrustedTime)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    clock.now.return_value = start
    clock.bounds.side_effect = lambda: (clock.now.return_value,) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    client_id, set_id, empty_set_id = uuid4(), uuid4(), uuid4()
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(client_id, {set_id: uuid4(), empty_set_id: uuid4()})
    snapshot = facade.backup(client_id, set_id, iter(((Object(TYPE_SNAPSHOT, b"r" * 32, 1), BytesIO(b"r")),)), prune="")

    metrics = ServerMetrics(backup_jobs_limit=3, memory_budget_bytes=128 * 1024**2)
    sample = metrics.registry.get_sample_value
    repository_labels = {"client_id": str(client_id)}
    set_labels = repository_labels | {"backup_set_id": str(set_id)}
    empty_labels = repository_labels | {"backup_set_id": str(empty_set_id)}

    async def refresh() -> None:
        await metrics.refresh_repositories(tmp_path, timedelta(days=7))

    asyncio.run(refresh())
    assert sample("p8472backup_interrupted_backup_runs", empty_labels) == 0

    def incomplete_run(_snapshot_writer):
        asyncio.run(refresh())
        assert sample("p8472backup_interrupted_backup_runs", empty_labels) == 0
        return iter(())

    with current_metrics.set(metrics), pytest.raises(ValueError, match="before the final snapshot root"):
        facade.backup(client_id, empty_set_id, incomplete_run, prune="")

    asyncio.run(refresh())
    assert sample("p8472backup_last_snapshot_commit_timestamp_seconds", set_labels) == start.timestamp()
    assert sample("p8472backup_last_snapshot_commit_timestamp_seconds", empty_labels) == 0
    assert sample("p8472backup_snapshots", set_labels | {"protection": "protected"}) == 1
    assert sample("p8472backup_interrupted_backup_runs", empty_labels) == 1
    pack_bytes = sample("p8472backup_repository_pack_bytes", repository_labels)
    assert pack_bytes is not None and pack_bytes > 0

    clock.now.return_value = start + timedelta(days=8)
    with RepositoryService().locked_repository(tmp_path, client_id):
        asyncio.run(refresh())
    assert sample("p8472backup_snapshots", set_labels | {"protection": "unprotected"}) == 1

    with current_metrics.set(metrics):
        assert facade.cleanup(client_id) == 1
        facade.remove_snapshot(client_id, snapshot.snapshot_id)
        asyncio.run(refresh())
        assert sample("p8472backup_compaction_pending", repository_labels) == 1
        facade.compact(client_id)
        asyncio.run(refresh())
    assert sample("p8472backup_last_snapshot_commit_timestamp_seconds", set_labels) == 0
    assert sample("p8472backup_interrupted_backup_runs", empty_labels) == 0
    assert sample("p8472backup_repository_pack_bytes", repository_labels) == 0
    assert sample("p8472backup_compaction_pending", repository_labels) == 0
    assert sample("p8472backup_compaction_last_net_reclaimed_bytes", repository_labels) == pack_bytes
    assert sample("p8472backup_operations_total", {"operation": "compact", "result": "success"}) == 1
