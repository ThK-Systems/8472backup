"""Write project logs for local development and deployed services."""

import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from shutil import copyfileobj
from tempfile import TemporaryFile
from typing import TextIO


class Log:
    """Provide the shared logging entry point for the project."""

    _logger = logging.getLogger("p8472backup")
    subprocess_stderr: ContextVar[TextIO | None] = ContextVar("subprocess_stderr", default=None)

    @classmethod
    def configure(cls, *, stdout_reserved: bool = False) -> None:
        """Configure server logging or write command and connector diagnostics to stderr."""
        if cls._logger.handlers:
            return
        mode = None if stdout_reserved else os.getenv("P8472BACKUP_ENV", "prod")
        if mode not in (None, "dev", "intg", "prod"):
            raise ValueError("P8472BACKUP_ENV must be dev, intg, or prod")

        stderr = logging.StreamHandler()
        if mode in (None, "dev"):
            console_format = logging.Formatter("%(levelname)s %(message)s")
            stderr.setFormatter(console_format)
            if mode == "dev":
                stdout = logging.StreamHandler(sys.stdout)
                stdout.addFilter(lambda record: record.levelno == logging.INFO)
                stdout.setFormatter(console_format)
                stderr.setLevel(logging.WARNING)
                cls._logger.addHandler(stdout)
        else:
            stderr.setFormatter(logging.Formatter("<%(syslog_priority)d>%(message)s"))
        cls._logger.addHandler(stderr)
        cls._logger.setLevel(logging.INFO)
        cls._logger.propagate = False

    @classmethod
    @contextmanager
    def quiet(cls) -> Iterator[None]:
        """Suppress routine diagnostics and keep child output for failures."""
        with TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as output, cls.subprocess_stderr.set(output):
            try:
                yield
            except BaseException:
                output.seek(0)
                copyfileobj(output, sys.stderr)
                raise

    @classmethod
    def info(cls, message: str, *args: object) -> None:
        """Record an operational event."""
        if cls.subprocess_stderr.get() is None:
            cls._logger.info(message, *args, extra={"syslog_priority": 6}, stacklevel=2)

    @classmethod
    def warning(cls, message: str, *args: object) -> None:
        """Record a problem that allows the service to continue."""
        if cls.subprocess_stderr.get() is None:
            cls._logger.warning(message, *args, extra={"syslog_priority": 4}, stacklevel=2)

    @classmethod
    def error(cls, message: str, *args: object) -> None:
        """Record a fatal service error."""
        cls._logger.error(message, *args, extra={"syslog_priority": 3}, stacklevel=2)
