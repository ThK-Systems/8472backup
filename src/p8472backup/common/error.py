"""Shared exceptions."""


class InconsistentStateError(RuntimeError):
    """Indicate inconsistent repository state."""


class BackupCleanupRequiredError(InconsistentStateError):
    """Indicate that an interrupted run blocks a new backup."""


class RepositoryBusyError(BlockingIOError):
    """Indicate contention while acquiring a repository lock."""


class ServerBusyError(BlockingIOError):
    """Indicate that the server cannot admit another operation yet."""


class MemoryBusyError(ServerBusyError):
    """Indicate that another active operation is using required memory."""


class MemoryLimitError(RuntimeError):
    """Indicate that the operation exceeds the server memory budget on its own."""
