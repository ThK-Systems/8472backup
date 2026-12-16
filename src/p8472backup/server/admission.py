"""Account for repository operations across the server process."""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from typing import Literal

from p8472backup.common.error import ServerBusyError
from p8472backup.server.memory import operation_memory


type OperationKind = Literal["repository", "backup", "maintenance"]

DEFAULT_MAX_REPOSITORY_OPERATIONS = 10
DEFAULT_MAX_BACKUP_JOBS = 3
operation_limits_override: ContextVar[tuple[int, int] | None] = ContextVar("operation_limits_override", default=None)

_counter_lock = Lock()
_active_operations = 0
_active_backups = 0
_active_maintenance = 0


def _has_capacity(kind: OperationKind) -> bool:
    operation_limit, backup_limit = operation_limits_override.get() or (DEFAULT_MAX_REPOSITORY_OPERATIONS, DEFAULT_MAX_BACKUP_JOBS)
    if _active_operations >= operation_limit:
        return False
    if kind == "backup":
        return _active_maintenance == 0 and _active_backups < backup_limit
    return kind != "maintenance" or _active_backups == 0


def has_capacity(kind: OperationKind) -> bool:
    """Check whether the scheduler can try dispatching this type of job."""
    with _counter_lock:
        return _has_capacity(kind)


def active_backup_jobs() -> int:
    """Return the number of admitted backup jobs."""
    with _counter_lock:
        return _active_backups


@contextmanager
def reserve_operation(kind: OperationKind = "repository") -> Generator[None]:
    """Reserve operation capacity until completion, excluding overlap between backup and maintenance."""
    global _active_operations, _active_backups, _active_maintenance

    backup_slots = int(kind == "backup")
    maintenance_slots = int(kind == "maintenance")
    with _counter_lock:
        if not _has_capacity(kind):
            raise ServerBusyError("Server operation capacity is currently unavailable")
        _active_operations += 1
        _active_backups += backup_slots
        _active_maintenance += maintenance_slots
    try:
        with operation_memory():
            yield
    finally:
        with _counter_lock:
            _active_operations -= 1
            _active_backups -= backup_slots
            _active_maintenance -= maintenance_slots
