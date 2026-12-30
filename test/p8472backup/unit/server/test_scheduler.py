import asyncio
import errno
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime, time, timedelta
from io import BytesIO
from pathlib import Path
from socket import getfqdn
from threading import Event
from unittest.mock import Mock, patch
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from p8472backup.archive.objects import OBJECT_ID_SIZE, TYPE_SNAPSHOT, Object
from p8472backup.common.error import MemoryLimitError, ServerBusyError
from p8472backup.common.log import Log
from p8472backup.server import main, trusted_time
from p8472backup.server.admission import reserve_operation
from p8472backup.server.json_file import sync_directory
from p8472backup.server.lock import RepositoryLock
from p8472backup.server.memory import reserve_workspace
from p8472backup.server.metadata_recovery import server_state_directory
from p8472backup.server.repository_service import RepositoryService
from p8472backup.server.scheduler.scheduler import DEFAULT_COMPACT_START, Scheduler
from p8472backup.server.server_facade import ServerFacade
from p8472backup.server.trusted_time import TrustedTime


@pytest.mark.parametrize("storage_configured", (False, True))
def test_server_starts_with_scheduler_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, storage_configured: bool) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr("p8472backup.common.config._SYSTEM_CONFIG_DIR", tmp_path / "etc")
    monkeypatch.setattr(main, "DEFAULT_SOCKET_PATH", tmp_path / "server.sock")
    monkeypatch.setenv("P8472BACKUP_STORAGE_ROOT", str(tmp_path / "ignored"))
    if storage_configured:
        (tmp_path / "server.toml").write_text('[storage]\nstorage_root = "."\n', encoding="utf-8")
    monkeypatch.setenv("P8472BACKUP_COMPACT_THRESHOLD_PERCENT", "invalid")
    monkeypatch.setenv("P8472BACKUP_PROTECTION_SECONDS", "invalid")

    clock = Mock(spec=TrustedTime)
    caplog.set_level(logging.INFO, logger="p8472backup")
    with patch.object(Log, "configure"), patch.object(main, "TrustedTime", return_value=clock), patch.object(main, "Scheduler", autospec=True) as scheduler:
        main.main()
        main.main()

    assert scheduler.call_count == 2
    scheduler.assert_called_with(
        storage_root=tmp_path if storage_configured else None,
        compact_start=DEFAULT_COMPACT_START,
        compact_threshold_percent=25,
        protection_duration=timedelta(days=7),
        target_pack_size_bytes=50_000_000,
    )
    assert scheduler.return_value.run.await_count == 2
    assert not (tmp_path / ".ssh").exists()


def test_server_applies_config_at_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    (tmp_path / "server.toml").write_text(
        """\
[storage]
storage_root = "."
state_directory = "state"
target_pack_size_bytes = 1234
[socket]
socket_path = "custom.sock"
[protection]
minimum_protection = "2h"
[mount]
idle_timeout = 90
[limits]
memory_budget_mib = 4
max_repository_operations = 2
max_backup_jobs = 1
[maintenance]
start_time = "04:30:00 Europe/Berlin"
compact_threshold_percent = 31
[trusted_time]
refresh_interval = "2h"
sources = ["time.example.org", "time.example.net"]
""",
        encoding="utf-8",
    )

    def check_worker() -> None:
        assert server_state_directory() == tmp_path / "state"
        with reserve_operation("backup"):
            with pytest.raises(ServerBusyError), reserve_operation("backup"):
                pytest.fail("Expected the configured backup limit")
            with reserve_operation(), pytest.raises(ServerBusyError), reserve_operation():
                pytest.fail("Expected the configured repository operation limit")
            with pytest.raises(MemoryLimitError):
                reserve_workspace("test", 4 * 1024**2)

    async def check_startup() -> None:
        assert (tmp_path / "custom.sock").is_socket()
        await asyncio.to_thread(check_worker)

    async def keep_clock_running() -> None:
        await asyncio.Event().wait()

    clock = Mock(spec=TrustedTime)
    clock.run.side_effect = keep_clock_running
    with (
        patch.object(main, "TrustedTime", return_value=clock) as trusted_clock,
        patch.object(main, "ServerFacade", wraps=ServerFacade) as facade,
        patch.object(main, "Scheduler", autospec=True) as scheduler,
    ):
        scheduler.return_value.run.side_effect = check_startup
        asyncio.run(main._run_server())

    trusted_clock.assert_called_once_with(("time.example.org", "time.example.net"), refresh_interval=7200)
    facade.assert_called_once_with(tmp_path, server_fqdn=getfqdn(), protection_duration=timedelta(hours=2), mount_idle_timeout=90, compact_threshold_percent=31, target_pack_size_bytes=1234)
    scheduler.assert_called_once_with(
        storage_root=tmp_path,
        compact_start=time(4, 30, tzinfo=ZoneInfo("Europe/Berlin")),
        compact_threshold_percent=31,
        protection_duration=timedelta(hours=2),
        target_pack_size_bytes=1234,
    )
    scheduler.return_value.run.assert_awaited_once()


@pytest.mark.parametrize(
    ("start", "stamps"),
    (
        pytest.param(time(2), ("2026-01-15T00:59:59Z", "2026-01-15T01:00:00Z"), id="winter"),
        pytest.param(time(2), ("2026-07-14T23:59:59Z", "2026-07-15T00:00:00Z"), id="summer"),
        pytest.param(time(2, 30), ("2026-03-29T00:59:59Z", "2026-03-29T01:00:00Z", "2026-03-29T01:30:00Z"), id="spring-gap"),
        pytest.param(time(2), ("2026-10-24T23:59:59Z", "2026-10-25T00:00:00Z", "2026-10-25T01:00:00Z"), id="autumn-fold"),
        pytest.param(time(2, 30), ("2026-10-25T00:29:59Z", "2026-10-25T01:15:00Z", "2026-10-25T01:30:00Z"), id="late-tick-after-autumn-fold"),
        pytest.param(time(1), ("2026-07-14T22:59:59Z", "2026-07-14T23:00:00Z", "2026-07-15T00:00:00Z"), id="local-day-before-utc-midnight"),
    ),
)
def test_scheduler_runs_maintenance_once_at_its_local_start(start: time, stamps: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    instants = tuple(datetime.fromisoformat(stamp) for stamp in stamps)
    remaining = iter(instants[1:])
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = instants[0]
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)
    local_start = start.replace(tzinfo=ZoneInfo("Europe/Berlin"))
    scheduler = Scheduler(compact_start=local_start)
    compactions: list[datetime] = []

    async def record_compaction() -> bool:
        compactions.append(clock.now())
        return True

    async def advance(_delay: float) -> None:
        following = next(remaining, None)
        if following is None:
            raise asyncio.CancelledError
        clock.now.return_value = following

    monkeypatch.setattr(scheduler, "_compact", record_compaction)
    monkeypatch.setattr(asyncio, "sleep", advance)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scheduler.run())

    assert compactions == [instants[1]]


@pytest.mark.parametrize("value", (-1, 101))
def test_scheduler_rejects_an_invalid_explicit_threshold(value: int) -> None:
    with pytest.raises(ValueError, match="Compaction threshold"):
        Scheduler(compact_threshold_percent=value)


@pytest.fixture
def maintenance_tick(monkeypatch: pytest.MonkeyPatch) -> Mock:
    clock = Mock(spec=TrustedTime)
    clock.now.return_value = datetime(2026, 1, 1, 4, tzinfo=UTC)
    clock.bounds.side_effect = lambda: (clock.now(),) * 2
    monkeypatch.setattr(trusted_time, "server_clock", clock, raising=False)

    async def stop_after_tick(_delay: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr("p8472backup.server.scheduler.scheduler.asyncio.sleep", stop_after_tick)
    return clock


def test_scheduled_compaction_reclaims_a_pruned_pack(tmp_path: Path, caplog: pytest.LogCaptureFixture, maintenance_tick: Mock) -> None:
    client_id, set_id, key_id = UUID(int=1), UUID(int=2), UUID(int=3)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    repo = facade.init_repository(client_id, {set_id: key_id})
    root = Object(TYPE_SNAPSHOT, b"r" * OBJECT_ID_SIZE, 1)
    facade.backup(client_id, set_id, iter(((root, BytesIO(b"r")),)), prune="1d")
    maintenance_tick.now.return_value += timedelta(days=8)
    new_root = Object(TYPE_SNAPSHOT, b"n" * OBJECT_ID_SIZE, 1)
    snapshot = facade.backup(client_id, set_id, iter(((new_root, BytesIO(b"n")),)), prune="1d")
    caplog.set_level(logging.INFO, logger="p8472backup")
    caplog.clear()

    scheduler = Scheduler(storage_root=tmp_path)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scheduler.run())

    assert caplog.messages == [
        "Dispatching scheduled repository maintenance",
        f"Compaction completed client_id={client_id} packs_reclaimed=1 threshold_percent=25",
    ]
    assert sorted(path.name for path in (repo.packs_root / str(key_id)).iterdir()) == ["2.pack"]
    with facade.restore(client_id, set_id, snapshot.snapshot_id) as reader:
        output = BytesIO()
        assert reader.read_object(reader.root_id, output) == new_root
        assert output.getvalue() == b"n"


@pytest.mark.usefixtures("maintenance_tick")
def test_scheduled_compaction_continues_after_busy_and_damaged_repositories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    backup_sets = {UUID(int=2): UUID(int=3)}
    locked = facade.init_repository(UUID(int=1), backup_sets)
    damaged = facade.init_repository(UUID(int=2), backup_sets)
    healthy = facade.init_repository(UUID(int=3), backup_sets)
    facade.remove_backup_set(healthy.client_id, next(iter(backup_sets)))
    (damaged.path / "repository.json").write_bytes(b"{")
    unfinished = tmp_path / str(UUID(int=4))
    unfinished.mkdir()
    (tmp_path / str(UUID(int=5))).symlink_to(healthy.path, target_is_directory=True)
    inaccessible = facade.init_repository(UUID(int=6), backup_sets)
    (tmp_path / UUID(int=7).hex).mkdir()
    (tmp_path / "unrelated").mkdir()
    is_file = Path.is_file

    def check_metadata(path: Path) -> bool:
        if path == inaccessible.path / "repository.json":
            raise PermissionError("Repository metadata is inaccessible")
        return is_file(path)

    monkeypatch.setattr(Path, "is_file", check_metadata)
    caplog.set_level(logging.INFO, logger="p8472backup")
    caplog.clear()

    with RepositoryLock(locked.path), pytest.raises(asyncio.CancelledError):
        asyncio.run(Scheduler(storage_root=tmp_path, compact_start=time(2, 30)).run())

    assert caplog.record_tuples == [
        ("p8472backup", logging.INFO, "Dispatching scheduled repository maintenance"),
        ("p8472backup", logging.WARNING, f"Repository discovery failed client_id={inaccessible.client_id} reason=PermissionError"),
        ("p8472backup", logging.WARNING, f"Operation maintenance failed client_id={locked.client_id} reason=BlockingIOError detail={os.strerror(errno.EAGAIN)!r}"),
        ("p8472backup", logging.WARNING, f"Operation maintenance failed client_id={damaged.client_id} reason=JSONDecodeError detail='Expecting property name enclosed in double quotes: line 1 column 2 (char 1)'"),
        ("p8472backup", logging.INFO, f"Backup set deleted client_id={healthy.client_id} backup_set_id={next(iter(backup_sets))}"),
    ]
    assert list(unfinished.iterdir()) == []


@pytest.mark.usefixtures("maintenance_tick")
def test_scheduled_compaction_warns_if_the_storage_root_is_unavailable(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(Scheduler(storage_root=tmp_path / "missing", compact_start=time(2, 30)).run())

    assert caplog.record_tuples == [("p8472backup", logging.WARNING, "Repository maintenance could not list repositories reason=FileNotFoundError")]


@pytest.mark.usefixtures("maintenance_tick")
def test_scheduled_compaction_has_no_work_without_a_storage_root(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="p8472backup")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(Scheduler(compact_start=time(2, 30)).run())

    assert caplog.messages == []


@pytest.mark.usefixtures("maintenance_tick")
def test_scheduled_compaction_stops_admitting_repositories_when_a_backup_arrives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(UUID(int=1), {UUID(int=2): UUID(int=3)})
    caplog.set_level(logging.INFO, logger="p8472backup")
    caplog.clear()

    list_client_ids = RepositoryService.list_client_ids
    start_backup = Event()
    backup_started = Event()
    finish_backup = Event()

    def hold_backup_slot() -> None:
        assert start_backup.wait(timeout=5)
        with reserve_operation("backup"):
            backup_started.set()
            assert finish_backup.wait(timeout=5)

    def discover_and_start_backup(service: RepositoryService, storage_root: Path, *, deleting: bool = False) -> tuple[UUID, ...]:
        client_ids = list_client_ids(service, storage_root, deleting=deleting)
        if not deleting:
            start_backup.set()
            assert backup_started.wait(timeout=5)
        return client_ids

    monkeypatch.setattr(RepositoryService, "list_client_ids", discover_and_start_backup)
    with ThreadPoolExecutor(max_workers=1) as pool:
        backup = pool.submit(hold_backup_slot)
        try:
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(Scheduler(storage_root=tmp_path, compact_start=time(2, 30)).run())
        finally:
            finish_backup.set()
            start_backup.set()
        backup.result(timeout=5)

    assert caplog.messages == ["Dispatching scheduled repository maintenance"]


@pytest.mark.usefixtures("maintenance_tick")
def test_scheduled_compaction_retries_if_backup_takes_capacity_during_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client_id, set_id, key_id = UUID(int=1), UUID(int=2), UUID(int=3)
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    facade.init_repository(client_id, {set_id: key_id})
    facade.remove_backup_set(client_id, set_id)
    maintain_repository = RepositoryService.maintain_repository
    attempts = 0
    ticks = iter(range(2))

    def maintain(service: RepositoryService, storage_root: Path, client_id: UUID, *, protection_duration: timedelta, compact_threshold_percent: int, target_pack_size_bytes: int) -> bool:
        nonlocal attempts
        attempts += 1
        with ExitStack() as operations:
            if attempts == 1:
                operations.enter_context(reserve_operation("backup"))
            return maintain_repository(service, storage_root, client_id, protection_duration=protection_duration, compact_threshold_percent=compact_threshold_percent, target_pack_size_bytes=target_pack_size_bytes)

    async def stop_after_three_ticks(_delay: float) -> None:
        if next(ticks, None) is None:
            raise asyncio.CancelledError

    monkeypatch.setattr(RepositoryService, "maintain_repository", maintain)
    monkeypatch.setattr(asyncio, "sleep", stop_after_three_ticks)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(Scheduler(storage_root=tmp_path, compact_start=time(2, 30)).run())

    assert attempts == 2
    assert not RepositoryService.find_by_client_id(tmp_path, client_id).backup_sets


@pytest.mark.usefixtures("maintenance_tick")
def test_scheduled_deletion_resumes_after_detaching_a_retired_repository(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    facade = ServerFacade(tmp_path, server_fqdn="backup.example.net")
    client_id = UUID(int=1)
    backup_sets = {UUID(int=2): UUID(int=3)}
    repo = facade.init_repository(client_id, backup_sets)
    facade.remove_repository(client_id)
    detached = tmp_path / f".deleting-{client_id}"
    caplog.set_level(logging.INFO, logger="p8472backup")
    caplog.clear()

    def interrupted_parent_sync(directory: Path) -> None:
        if directory == tmp_path:
            raise OSError("Storage root sync interrupted")
        sync_directory(directory)

    with (
        patch("p8472backup.server.repository_service.sync_directory", interrupted_parent_sync),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(Scheduler(storage_root=tmp_path).run())
    assert not repo.path.exists()
    assert (detached / "repository.json").exists()
    assert f"Operation maintenance failed client_id={client_id} reason=OSError detail='Storage root sync interrupted'" in caplog.messages

    # Model a process stopping during recursive removal, after deleting its metadata.
    (detached / "repository.json").unlink()
    with pytest.raises(FileExistsError, match="awaiting final deletion"):
        facade.init_repository(client_id, backup_sets)
    other = facade.init_repository(UUID(int=4), backup_sets)
    alias = tmp_path / f".deleting-{UUID(int=7)}"
    alias.symlink_to(other.path, target_is_directory=True)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(Scheduler(storage_root=tmp_path).run())

    assert not detached.exists()
    new = facade.init_repository(client_id, backup_sets)
    assert (new.path / "repository.json").is_file()
    assert (other.path / "repository.json").is_file()
    assert alias.is_symlink()
    assert caplog.messages.count(f"Repository deleted client_id={client_id}") == 1
