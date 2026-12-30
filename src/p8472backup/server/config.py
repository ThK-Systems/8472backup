"""Load optional server settings from server.toml."""

import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from datetime import time, timedelta
from ipaddress import ip_address
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from p8472backup.common.config import config_directories
from p8472backup.common.log import Log
from p8472backup.protocol.header import MAX_MOUNT_IDLE_TIMEOUT
from p8472backup.server import metadata_recovery
from p8472backup.server.admission import DEFAULT_MAX_BACKUP_JOBS, DEFAULT_MAX_REPOSITORY_OPERATIONS
from p8472backup.server.memory import DEFAULT_MEMORY_BUDGET
from p8472backup.server.scheduler.scheduler import DEFAULT_COMPACT_START
from p8472backup.server.server_facade import DEFAULT_MOUNT_IDLE_TIMEOUT
from p8472backup.server.snapshot_service import DEFAULT_COMPACT_THRESHOLD_PERCENT, DEFAULT_PROTECTION_DURATION
from p8472backup.server.trusted_time import DEFAULT_REFRESH_INTERVAL, DEFAULT_SOURCES
from p8472backup.storage.file.packs import DEFAULT_TARGET_SIZE


_OPTIONS = {
    "storage": {"storage_root", "state_directory", "target_pack_size_bytes"},
    "socket": {"socket_path"},
    "mount": {"idle_timeout"},
    "metrics": {"enabled", "address", "port"},
    "protection": {"minimum_protection"},
    "limits": {"memory_budget_mib", "max_repository_operations", "max_backup_jobs"},
    "maintenance": {"start_time", "compact_threshold_percent"},
    "trusted_time": {"sources", "refresh_interval"},
}
_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_MIB = 1024**2


@dataclass(frozen=True)
class ServerConfig:
    """Validated settings for one server run."""

    storage_root: Path | None = None
    state_directory: Path | None = None
    socket_path: Path | None = None
    mount_idle_timeout: int = DEFAULT_MOUNT_IDLE_TIMEOUT
    target_pack_size_bytes: int = DEFAULT_TARGET_SIZE
    minimum_protection: timedelta = DEFAULT_PROTECTION_DURATION
    memory_budget_mib: int = DEFAULT_MEMORY_BUDGET // _MIB
    max_repository_operations: int = DEFAULT_MAX_REPOSITORY_OPERATIONS
    max_backup_jobs: int = DEFAULT_MAX_BACKUP_JOBS
    compact_start: time = DEFAULT_COMPACT_START
    compact_threshold_percent: int = DEFAULT_COMPACT_THRESHOLD_PERCENT
    time_sources: tuple[str, ...] = DEFAULT_SOURCES
    time_refresh_seconds: float = DEFAULT_REFRESH_INTERVAL
    metrics_enabled: bool = False
    metrics_address: str = "127.0.0.1"
    metrics_port: int = 8472
    source_path: Path | None = field(default=None, compare=False, repr=False)

    def check_storage_directories(self, *, repair_modes: bool = False) -> None:
        """Check existing directories as the service user before using them."""
        if self.storage_root is None and self.state_directory is None:
            return
        state_directory = self.state_directory or metadata_recovery.DEFAULT_STATE_DIRECTORY
        expected_owner = (os.geteuid(), os.getegid())
        for path, required in ((self.storage_root, True), (state_directory, False), (state_directory / "recovery", False)):
            if path is None:
                continue
            try:
                directory = os.open(path, os.O_PATH | os.O_NOFOLLOW)
            except FileNotFoundError:
                if required:
                    raise
                # Recovery state is created when the first repository is registered.
                continue
            try:
                info = os.fstat(directory)
                if not stat.S_ISDIR(info.st_mode):
                    raise NotADirectoryError(f"{path} is not a directory or is a symbolic link")
                owner = (info.st_uid, info.st_gid)
                if owner != expected_owner:
                    raise PermissionError(f"{path} is owned by {owner[0]}:{owner[1]}, expected {expected_owner[0]}:{expected_owner[1]}")
                mode = stat.S_IMODE(info.st_mode)
                # Use the pinned inode even if the owner currently lacks read access.
                descriptor_path = f"/proc/self/fd/{directory}"
                if mode != 0o700:
                    if not repair_modes:
                        raise PermissionError(f"{path} has mode {mode:04o}, expected 0700")
                    os.chmod(descriptor_path, 0o700)
                    Log.warning("Changed directory mode from %04o to 0700: %s", mode, path)
                if not os.access(descriptor_path, os.R_OK | os.W_OK | os.X_OK, effective_ids=True):
                    raise PermissionError(f"{path} requires read, write, and search access")
            finally:
                os.close(directory)

    @classmethod
    def load(cls) -> ServerConfig:
        """Read the first available server.toml or use the defaults."""
        for directory in config_directories():
            path = (directory / "server.toml").absolute()
            try:
                with path.open("rb") as stream:
                    return cls._parse(tomllib.load(stream), path)
            except FileNotFoundError, NotADirectoryError:
                continue
            except (ValueError, OverflowError) as error:
                raise ValueError(f"{path}: {error}") from error
        return cls()

    @classmethod
    def _parse(cls, data: dict[str, object], source_path: Path) -> ServerConfig:
        values: dict[str, object] = {}
        for section, table in data.items():
            if section not in _OPTIONS:
                raise ValueError(f"Unsupported server config table: {section}")
            if not isinstance(table, dict):
                raise ValueError(f"{section} must be a table")
            for key, value in cast("dict[str, object]", table).items():
                if key not in _OPTIONS[section]:
                    raise ValueError(f"Unsupported server config option: {section}.{key}")
                values[f"{section}.{key}"] = value

        def path(key: str) -> Path | None:
            if key not in values:
                return None
            value = values[key]
            if not isinstance(value, str) or not value.strip() or "\0" in value:
                raise ValueError(f"{key} must be a path string")
            return source_path.parent / Path(value).expanduser()

        def integer(key: str, default: int, *, minimum: int = 1, maximum: int | None = None) -> int:
            value = values.get(key, default)
            if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
                raise ValueError(f"{key} must be an integer in range")
            return value

        def duration(key: str, default: timedelta) -> timedelta:
            if key not in values:
                return default
            value = values[key]
            match = re.fullmatch(r"([0-9]+)([smhd])", value) if isinstance(value, str) else None
            if match is None:
                raise ValueError(f"{key} must be a duration such as 7d, 1h, 5m or 30s")
            return timedelta(seconds=int(match[1]) * _SECONDS[match[2]])

        def start_time(key: str) -> time | None:
            if key not in values:
                return None
            value = values[key]
            match = re.fullmatch(r"([0-9]{2}:[0-9]{2}:[0-9]{2})\s+(\S+)", value) if isinstance(value, str) else None
            if match is None:
                raise ValueError(f"{key} must be a string in the form HH:MM:SS TZ")
            hour, minute, second = map(int, match[1].split(":"))
            try:
                local_time = time(hour, minute, second)
            except ValueError as error:
                raise ValueError(f"{key} has an invalid time of day: {match[1]}") from error
            zone = match[2]
            try:
                return local_time.replace(tzinfo=ZoneInfo("Europe/Berlin" if zone == "CET" else zone))
            except (ValueError, ZoneInfoNotFoundError) as error:
                raise ValueError(f"{key} has an unknown time zone: {zone}") from error

        time_sources: tuple[str, ...] = DEFAULT_SOURCES
        if "trusted_time.sources" in values:
            sources = values["trusted_time.sources"]
            if not isinstance(sources, list) or not sources or not all(isinstance(item, str) and item for item in cast("list[object]", sources)):
                raise ValueError("trusted_time.sources must be a nonempty array of host names or IP addresses")
            time_sources = tuple(cast("list[str]", sources))
        refresh_seconds = duration("trusted_time.refresh_interval", timedelta(seconds=DEFAULT_REFRESH_INTERVAL)).total_seconds()
        if not refresh_seconds:
            raise ValueError("trusted_time.refresh_interval must be positive")
        metrics_enabled = values.get("metrics.enabled", False)
        if type(metrics_enabled) is not bool:
            raise ValueError("metrics.enabled must be a boolean")
        metrics_address = values.get("metrics.address", "127.0.0.1")
        if not isinstance(metrics_address, str):
            raise ValueError("metrics.address must be an IPv4 or IPv6 address")
        try:
            metrics_address = str(ip_address(metrics_address))
        except ValueError as error:
            raise ValueError("metrics.address must be an IPv4 or IPv6 address") from error

        return cls(
            storage_root=path("storage.storage_root"),
            state_directory=path("storage.state_directory"),
            socket_path=path("socket.socket_path"),
            mount_idle_timeout=integer("mount.idle_timeout", DEFAULT_MOUNT_IDLE_TIMEOUT, maximum=MAX_MOUNT_IDLE_TIMEOUT),
            target_pack_size_bytes=integer("storage.target_pack_size_bytes", DEFAULT_TARGET_SIZE),
            minimum_protection=duration("protection.minimum_protection", DEFAULT_PROTECTION_DURATION),
            memory_budget_mib=integer("limits.memory_budget_mib", DEFAULT_MEMORY_BUDGET // _MIB),
            max_repository_operations=integer("limits.max_repository_operations", DEFAULT_MAX_REPOSITORY_OPERATIONS),
            max_backup_jobs=integer("limits.max_backup_jobs", DEFAULT_MAX_BACKUP_JOBS),
            compact_start=start_time("maintenance.start_time") or DEFAULT_COMPACT_START,
            compact_threshold_percent=integer("maintenance.compact_threshold_percent", DEFAULT_COMPACT_THRESHOLD_PERCENT, minimum=0, maximum=100),
            time_sources=time_sources,
            time_refresh_seconds=refresh_seconds,
            metrics_enabled=metrics_enabled,
            metrics_address=metrics_address,
            metrics_port=integer("metrics.port", 8472, maximum=65535),
            source_path=source_path,
        )
