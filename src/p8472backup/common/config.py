"""Locate configuration files shared by the client and server."""

from collections.abc import Iterator
from os import getenv
from pathlib import Path


_SYSTEM_CONFIG_DIR = Path("/etc/8472backup")


def config_directories() -> Iterator[Path]:
    """Yield the configured directory and the standard search paths in order."""
    override = getenv("P8472BACKUP_CONFIG_DIR") or getenv("8472BACKUP_CONFIG_DIR")
    for location in (override, "~/.config/8472backup", "~/.8472backup", _SYSTEM_CONFIG_DIR):
        if location:
            yield Path(location).expanduser()
