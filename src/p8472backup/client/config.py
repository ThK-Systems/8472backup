"""Read and validate the client configuration for repository initialization."""

import tomllib
from dataclasses import dataclass
from enum import StrEnum
from os import scandir
from pathlib import Path

from p8472backup.common.log import Log


class BackupMode(StrEnum):
    """Define the supported client backup modes."""

    PULL = "pull"
    PUSH = "push"


@dataclass(frozen=True)
class InitConfig:
    """Hold the validated client mode and selected backup set names."""

    mode: BackupMode
    backup_sets: tuple[str, ...]


def load_init_config(directory: Path, selections: list[str] | None = None) -> InitConfig:
    """Read the client mode and keep selected sets that pass validation."""
    client_file = directory / "client.toml"
    try:
        with client_file.open("rb") as stream:
            common = tomllib.load(stream).get("common", {})
        if not isinstance(common, dict):
            raise ValueError("common must be a table")
        try:
            mode = BackupMode(common.get("mode", BackupMode.PULL))
        except ValueError:
            raise ValueError("common.mode must be pull or push") from None
    except (OSError, ValueError) as error:
        raise ValueError(f"{client_file}: {error}") from error

    with scandir(directory) as entries:
        files = {
            entry.name.removesuffix(".toml"): Path(entry.path)
            for entry in entries
            if entry.name.endswith(".toml") and entry.name not in ("client.toml", ".toml") and entry.is_file()
        }

    if selections is None:
        names = sorted(files)
    else:
        names = list(dict.fromkeys(name.strip() for selection in selections for name in selection.split(",")))
        if "" in names:
            raise ValueError("Empty backup set name in --sets")
        unknown = [name for name in names if name not in files]
        if unknown:
            raise ValueError(f"Unknown backup sets: {', '.join(unknown)}")

    valid_sets: list[str] = []
    for name in names:
        try:
            _validate_backup_set(files[name])
        except (OSError, ValueError) as error:
            Log.warning("Invalid backup set %s: %s", files[name], error)
        else:
            valid_sets.append(name)
    if not valid_sets:
        raise ValueError(f"No valid backup sets in {directory}")
    return InitConfig(mode, tuple(valid_sets))


def _validate_backup_set(path: Path) -> None:
    with path.open("rb") as stream:
        config = tomllib.load(stream)
    common = config.get("common", {})
    if not isinstance(common, dict):
        raise ValueError("common must be a table")
    if "mode" in common or "mode" in config:
        raise ValueError("Backup mode must be set in client.toml")
    paths = common.get("paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(item, str) and item.strip() for item in paths):
        raise ValueError("common.paths must contain at least one non-empty string")

    exclusions = config.get("exclusions", {})
    if not isinstance(exclusions, dict):
        raise ValueError("exclusions must be a table")
    for key in ("exclusions", "exclusions_files"):
        items = exclusions.get(key, [])
        if not isinstance(items, list) or not all(isinstance(item, str) and item.strip() for item in items):
            raise ValueError(f"exclusions.{key} must be a list of non-empty strings")

    cleanup = config.get("cleanup", {})
    if not isinstance(cleanup, dict) or not isinstance(cleanup.get("auto-cleanup", False), bool):
        raise ValueError("cleanup.auto-cleanup must be a boolean")

    retention = config.get("retention", {})
    if not isinstance(retention, dict):
        raise ValueError("Retention must be a table")
    _validate_retention_counts({key: value for key, value in retention.items() if key != "servers"})
    servers = retention.get("servers", {})
    if not isinstance(servers, dict):
        raise ValueError("Retention servers must be a table")
    for server, counts in servers.items():
        if not server or not isinstance(counts, dict):
            raise ValueError("A server retention rule needs a server name and a table")
        _validate_retention_counts(counts)


def _validate_retention_counts(counts: dict[str, object]) -> None:
    for unit, count in counts.items():
        if unit not in ("hours", "days", "weeks", "months", "quarters", "years"):
            raise ValueError(f"Unknown retention unit: {unit}")
        if type(count) is not int or count < 0:
            raise ValueError(f"Retention {unit} must be a non-negative integer")
