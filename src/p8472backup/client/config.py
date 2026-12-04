"""Read and validate client and backup set configuration."""

import os
import stat
import tomllib
from fcntl import LOCK_EX, flock
from json import dumps
from os import scandir
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import cast

from p8472backup.archive.datacontent import COMPRESSION_ALGORITHMS
from p8472backup.common.log import Log


_SYSTEM_CONFIG_DIR = Path("/etc/8472backup")
_DEFAULT_MAX_IN_FLIGHT_BATCHES = 2
_DEFAULT_COMPRESSION = "zstd"
RETENTION_SUFFIXES = {"hours": "h", "days": "d", "weeks": "w", "months": "M", "quarters": "q", "years": "y"}


def find_config_dir() -> Path | None:
    """Return the first directory containing a client or backup set TOML."""
    for location in (os.getenv("8472BACKUP_CONFIG_DIR"), "~/.config/8472backup", "~/.8472backup", _SYSTEM_CONFIG_DIR):
        if not location:
            continue
        directory = Path(location).expanduser()
        try:
            if backup_set_files(directory) or (directory / "client.toml").is_file():
                return directory
        except FileNotFoundError, NotADirectoryError:
            continue
    return None


def backup_set_files(directory: Path) -> dict[str, Path]:
    """Find backup set TOMLs by name."""
    with scandir(directory) as entries:
        return {entry.name.removesuffix(".toml"): Path(entry.path) for entry in entries if entry.name.endswith(".toml") and entry.name not in ("client.toml", ".toml") and entry.is_file()}


def ssh_config_for_server(directory: Path | None, fqdn: str | None, ip: str) -> Path | None:
    """Resolve the effective SSH configuration file for a server."""
    if directory is None:
        return None
    path = directory / "client.toml"
    settings = _read_client_config(path).get("ssh", {})
    selected = _ssh_config_for_server(settings, fqdn, ip)
    return ssh_config_path(selected, directory) if selected is not None else None


def backup_batch_window(directory: Path) -> int:
    """Return the configured number of outstanding backup announcements."""
    settings = _read_client_config(directory / "client.toml").get("backup", {})
    return cast("int", settings.get("max_in_flight_batches", _DEFAULT_MAX_IN_FLIGHT_BATCHES))


def save_server_ssh_config(directory: Path, fqdn: str | None, ip: str, config: Path | None) -> None:
    """Record the selected SSH setup as a server override when it changes."""
    path = (directory / "client.toml").resolve()
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        flock(directory_fd, LOCK_EX)
        client_config = _read_client_config(path)
        settings = client_config.get("ssh", {})
        current = _ssh_config_for_server(settings, fqdn, ip)
        if (current is None and config is None) or (current is not None and config == ssh_config_path(current, directory, check=False)):
            return
        overrides = cast("dict[str, dict[str, str]]", settings.setdefault("server", {}))
        overrides[fqdn or ip] = {} if config is None else {"config": str(config)}
        lines = ["[ssh]"]
        if "config" in settings:
            lines.append(f"config = {dumps(settings['config'], ensure_ascii=False)}")
        for server, override in overrides.items():
            lines.extend(("", f"[ssh.server.{dumps(server, ensure_ascii=False)}]"))
            if "config" in override:
                lines.append(f"config = {dumps(override['config'], ensure_ascii=False)}")
        if (backup := client_config.get("backup")) is not None:
            lines.extend(("", "[backup]"))
            if "max_in_flight_batches" in backup:
                lines.append(f"max_in_flight_batches = {backup['max_in_flight_batches']}")
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            mode = 0o600
        with NamedTemporaryFile(dir=path.parent, prefix=".client-config-", delete_on_close=False) as output:
            os.fchmod(output.fileno(), mode)
            output.write(("\n".join(lines) + "\n").encode("utf-8"))
            output.flush()
            os.fsync(output.fileno())
            os.replace(output.name, path)
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _read_client_config(path: Path) -> dict[str, dict[str, object]]:
    try:
        with path.open("rb") as stream:
            config = tomllib.load(stream)
    except FileNotFoundError:
        return {}
    if set(config) - {"ssh", "backup"}:
        raise ValueError(f"{path} supports only the ssh and backup tables")
    sections: dict[str, dict[str, object]] = {}
    for name, settings in config.items():
        if not isinstance(settings, dict):
            raise ValueError(f"{path}: {name} must be a table")
        sections[name] = settings
    if backup := sections.get("backup"):
        if set(backup) != {"max_in_flight_batches"}:
            raise ValueError(f"{path}: backup supports only max_in_flight_batches")
        count = backup["max_in_flight_batches"]
        if type(count) is not int or count < 1:
            raise ValueError(f"{path}: backup.max_in_flight_batches must be a positive integer")
    return sections


def _ssh_config_for_server(settings: dict[str, object], fqdn: str | None, ip: str) -> str | None:
    overrides = settings.get("server", {})
    if not isinstance(overrides, dict):
        raise ValueError("ssh.server must be a table")
    server = fqdn if fqdn in overrides else ip
    effective = cast("dict[str, str]", _section_for_server("ssh", settings, server))
    return effective.get("config")


def ssh_config_path(value: str, base: Path, *, check: bool = True) -> Path:
    """Expand and resolve a user-supplied SSH configuration path."""
    path = (base / Path(value).expanduser()).absolute()
    if check and not path.is_file():
        raise ValueError(f"SSH config file does not exist: {path}")
    return path


def select_backup_sets(directory: Path, selections: list[str] | None = None) -> tuple[str, ...]:
    """Return the names of selected backup sets that pass validation."""
    files = backup_set_files(directory)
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
    return tuple(valid_sets)


def load_backup_set(path: Path, *, server: str | None = None) -> dict[str, object]:
    """Validate all sections and return the effective settings for the requested server."""
    with path.open("rb") as stream:
        config = tomllib.load(stream)
    common = config.get("common", {})
    if not isinstance(common, dict):
        raise ValueError("common must be a table")
    if "server" in common or "servers" in common:
        raise ValueError("common does not support server overrides")
    if "mode" in common or "mode" in config:
        raise ValueError("Backup mode is stored in client state")
    paths = common.get("paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(item, str) and item.strip() for item in paths):
        raise ValueError("common.paths must contain at least one non-empty string")

    settings = {name: table if name == "common" else _section_for_server(name, table, server) for name, table in config.items()}
    compression = cast("dict[str, object]", settings.setdefault("compression", {}))
    compression.setdefault("algorithm", _DEFAULT_COMPRESSION)
    return settings


def _section_for_server(name: str, table: object, server: str | None) -> object:
    if not isinstance(table, dict):
        _validate_section(name, table)
        return table

    if "servers" in table:
        raise ValueError(f"{name}.servers is unsupported. Use {name}.server for server overrides.")
    defaults = {key: value for key, value in table.items() if key != "server"}
    _validate_section(name, defaults)
    servers = table.get("server", {})
    if not isinstance(servers, dict):
        raise ValueError(f"{name}.server must be a table")
    for target, override in servers.items():
        if not target.strip() or not isinstance(override, dict):
            raise ValueError(f"{name}.server entries need a server name and a table")
        try:
            _validate_section(name, override)
        except ValueError as error:
            raise ValueError(f"{name}.server.{target}: {error}") from error
    return servers.get(server, defaults)


def _validate_section(name: str, table: object) -> None:
    if name not in ("exclusions", "cleanup", "retention", "ssh", "compression"):
        return
    if not isinstance(table, dict):
        raise ValueError(f"{name} must be a table")
    if name == "ssh":
        if table and (set(table) != {"config"} or not isinstance(config := table["config"], str) or not config.strip()):
            raise ValueError("ssh.config must be a non-empty path")
    elif name == "exclusions":
        for key in ("exclusions", "exclusions_files"):
            items = table.get(key, [])
            if not isinstance(items, list) or not all(isinstance(item, str) and item.strip() for item in items):
                raise ValueError(f"exclusions.{key} must be a list of non-empty strings")
    elif name == "cleanup":
        if not isinstance(table.get("auto-cleanup", False), bool):
            raise ValueError("cleanup.auto-cleanup must be a boolean")
    elif name == "compression":
        compression = cast("dict[str, object]", table)
        if set(compression) - {"algorithm"}:
            raise ValueError("compression supports only algorithm")
        algorithm = compression.get("algorithm", _DEFAULT_COMPRESSION)
        if not isinstance(algorithm, str) or algorithm not in COMPRESSION_ALGORITHMS:
            raise ValueError("compression.algorithm must be none, lz4, or zstd")
    else:
        for unit, count in table.items():
            if unit not in RETENTION_SUFFIXES:
                raise ValueError(f"Unknown retention unit: {unit}")
            if type(count) is not int or count < 0:
                raise ValueError(f"Retention {unit} must be a non-negative integer")
