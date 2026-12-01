"""Read and validate client and backup set configuration."""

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
            common = _common_table(tomllib.load(stream))
        value = common.get("mode", BackupMode.PULL)
        if not isinstance(value, str) or value not in BackupMode:
            raise ValueError("common.mode must be pull or push")
        mode = BackupMode(value)
    except (OSError, ValueError) as error:
        raise ValueError(f"{client_file}: {error}") from error

    with scandir(directory) as entries:
        files = {entry.name.removesuffix(".toml"): Path(entry.path) for entry in entries if entry.name.endswith(".toml") and entry.name not in ("client.toml", ".toml") and entry.is_file()}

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
            load_backup_set(files[name])
        except (OSError, ValueError) as error:
            Log.error("Invalid backup set %s: %s", files[name], error)
        else:
            valid_sets.append(name)
    if not valid_sets:
        raise ValueError(f"No valid backup sets in {directory}")
    return InitConfig(mode, tuple(valid_sets))


def load_backup_set(path: Path, *, server: str | None = None) -> dict[str, object]:
    """Validate all sections and return the effective settings for the requested server."""
    with path.open("rb") as stream:
        config = tomllib.load(stream)
    common = _common_table(config)
    if "mode" in common or "mode" in config:
        raise ValueError("Backup mode must be set in client.toml")
    paths = common.get("paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(item, str) and item.strip() for item in paths):
        raise ValueError("common.paths must contain at least one non-empty string")

    return {name: table if name == "common" else _section_for_server(name, table, server) for name, table in config.items()}


def _common_table(config: dict[str, object]) -> dict[str, object]:
    common = config.get("common", {})
    if not isinstance(common, dict):
        raise ValueError("common must be a table")
    if "servers" in common:
        raise ValueError("common does not support server overrides")
    return common


def _section_for_server(name: str, table: object, server: str | None) -> object:
    if not isinstance(table, dict):
        _validate_section(name, table)
        return table

    defaults = {key: value for key, value in table.items() if key != "servers"}
    _validate_section(name, defaults)
    servers = table.get("servers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"{name}.servers must be a table")
    for target, override in servers.items():
        if not target.strip() or not isinstance(override, dict):
            raise ValueError(f"{name}.servers entries need a server name and a table")
        try:
            _validate_section(name, override)
        except ValueError as error:
            raise ValueError(f"{name}.servers.{target}: {error}") from error
    return servers.get(server, defaults)


def _validate_section(name: str, table: object) -> None:
    if name not in ("exclusions", "cleanup", "retention"):
        return
    if not isinstance(table, dict):
        raise ValueError(f"{name} must be a table")
    if name == "exclusions":
        for key in ("exclusions", "exclusions_files"):
            items = table.get(key, [])
            if not isinstance(items, list) or not all(isinstance(item, str) and item.strip() for item in items):
                raise ValueError(f"exclusions.{key} must be a list of non-empty strings")
    elif name == "cleanup":
        if not isinstance(table.get("auto-cleanup", False), bool):
            raise ValueError("cleanup.auto-cleanup must be a boolean")
    else:
        for unit, count in table.items():
            if unit not in ("hours", "days", "weeks", "months", "quarters", "years"):
                raise ValueError(f"Unknown retention unit: {unit}")
            if type(count) is not int or count < 0:
                raise ValueError(f"Retention {unit} must be a non-negative integer")
