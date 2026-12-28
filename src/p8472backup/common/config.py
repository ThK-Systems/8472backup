"""Locate configuration files shared by the client and server."""

from collections.abc import Iterator
from os import getenv, geteuid
from pathlib import Path


_SYSTEM_CONFIG_DIR = Path("/etc/8472backup")


def config_directories(*, prefer_system_for_root: bool = False) -> Iterator[Path]:
    """Yield the configured directory and the standard search paths in order."""
    override = getenv("P8472BACKUP_CONFIG_DIR")
    personal = "~/.config/8472backup"
    defaults = (_SYSTEM_CONFIG_DIR, personal) if prefer_system_for_root and geteuid() == 0 else (personal, _SYSTEM_CONFIG_DIR)
    for location in (override, *defaults):
        if location:
            yield Path(location).expanduser()
