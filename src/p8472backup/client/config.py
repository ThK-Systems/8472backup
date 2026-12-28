"""Read and validate client and backup set configuration."""

import os
import re
import stat
import tomllib
from datetime import date, time
from fcntl import LOCK_EX, flock
from json import dumps
from math import isfinite
from os import scandir
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import cast

from p8472backup.archive.datacontent import COMPRESSION_ALGORITHMS
from p8472backup.common.config import config_directories
from p8472backup.common.log import Log


_DEFAULT_MAX_IN_FLIGHT_BATCHES = 2
_RETRY_SECONDS_PER_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DEFAULT_MAX_RSS_MIB = 128
_DEFAULT_COMPRESSION = "zstd"
_BACKUP_DEFAULTS = ("common", "exclusions", "cleanup", "retention", "compression")
_SCRIPT_PHASES = ("before-backup", "after-backup", "on-error")
_EXCLUSION_KEYS = ("exclusions", "exclusions_files", "exclude_if_present")
RETENTION_SUFFIXES = {"hours": "h", "days": "d", "weeks": "w", "months": "M", "quarters": "q", "years": "y"}


def find_config_dir() -> Path | None:
    """Return the first directory containing backup sets for the current user."""
    for directory in config_directories(prefer_system_for_root=True):
        try:
            if backup_set_files(directory):
                return directory
        except FileNotFoundError, NotADirectoryError:
            continue
    return None


def find_client_config() -> Path | None:
    """Return the first client.toml independently of the backup set directory."""
    for directory in config_directories():
        path = directory / "client.toml"
        if path.is_file():
            return path
    return None


def backup_set_files(directory: Path) -> dict[str, Path]:
    """Find backup set TOMLs that the current user can use."""
    uid = os.geteuid()
    files: dict[str, Path] = {}
    with scandir(directory) as entries:
        for entry in entries:
            if not entry.name.endswith(".toml") or entry.name in ("client.toml", "server.toml", ".toml"):
                continue
            try:
                status = entry.stat()
            except FileNotFoundError, PermissionError:
                continue
            if stat.S_ISREG(status.st_mode) and uid in (0, status.st_uid):
                files[entry.name.removesuffix(".toml")] = Path(entry.path)
    return files


def require_backup_set_owner(path: Path, file_descriptor: int) -> None:
    """Check ownership on the opened file, including for a symlink target."""
    uid = os.geteuid()
    if uid != 0 and os.fstat(file_descriptor).st_uid != uid:
        raise PermissionError(f"Backup set configuration must be owned by the current user: {path}")


def ssh_config_for_server(path: Path | None, fqdn: str | None, ip: str) -> Path | None:
    """Resolve the effective SSH configuration file for a server."""
    if path is None:
        return None
    settings = read_client_config(path).get("ssh", {})
    selected = _ssh_config_for_server(settings, fqdn, ip)
    return ssh_config_path(selected, path.parent) if selected is not None else None


def backup_batch_window(client_config: dict[str, dict[str, object]]) -> int:
    """Return the configured number of outstanding backup announcements."""
    settings = client_config.get("backup", {})
    return cast("int", settings.get("max_in_flight_batches", _DEFAULT_MAX_IN_FLIGHT_BATCHES))


def backup_retry_seconds(client_config: dict[str, dict[str, object]]) -> float:
    """Return the delay between backup admission attempts."""
    value = client_config.get("backup", {}).get("retry_timeout", "1m")
    match = re.fullmatch(r"([0-9]+)([smhd])", value) if isinstance(value, str) else None
    if match is not None:
        seconds = float(match[1]) * _RETRY_SECONDS_PER_UNIT[match[2]]
        if seconds > 0 and isfinite(seconds):
            return seconds
    raise ValueError("backup.retry_timeout must be a positive duration such as 30s or 1m")


def client_rss_headroom(client_config: dict[str, dict[str, object]]) -> int:
    """Estimate how many bytes the client can buffer within its RSS target."""
    target_mib = cast("int", client_config.get("common", {}).get("max_rss", _DEFAULT_MAX_RSS_MIB))
    try:
        _, resident_pages, *_ = Path("/proc/self/statm").read_text(encoding="ascii").split()
        rss = int(resident_pages) * os.sysconf("SC_PAGE_SIZE")
    except OSError, ValueError:
        return 0
    return max(0, target_mib * 1024**2 - rss)


def save_server_ssh_config(directory: Path, fqdn: str | None, ip: str, config: Path | None) -> None:
    """Record the selected SSH setup as a server override when it changes."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    local_config = directory / "client.toml"
    path = local_config.resolve()
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        flock(directory_fd, LOCK_EX)
        source = local_config if local_config.is_file() else find_client_config()
        client_config = read_client_config(source, base_directory=directory)
        settings = client_config.setdefault("ssh", {})
        current = _ssh_config_for_server(settings, fqdn, ip)
        if (current is None and config is None) or (current is not None and config == ssh_config_path(current, directory, check=False)):
            return
        overrides = cast("dict[str, dict[str, str]]", settings.setdefault("server", {}))
        overrides[fqdn or ip] = {} if config is None else {"config": str(config)}
        lines: list[str] = []
        for name, section in client_config.items():
            lines.append(f"[{name}]")
            lines.extend(f"{key} = {dumps(value, ensure_ascii=False)}" for key, value in section.items() if key != "server")
            lines.append("")
            for server, override in cast("dict[str, dict[str, object]]", section.get("server", {})).items():
                lines.append(f"[{name}.server.{dumps(server, ensure_ascii=False)}]")
                lines.extend(f"{key} = {dumps(value, ensure_ascii=False)}" for key, value in override.items())
                lines.append("")
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            mode = 0o600
        with NamedTemporaryFile(dir=path.parent, prefix=".client-config-", delete_on_close=False) as output:
            os.fchmod(output.fileno(), mode)
            output.write(("\n".join(lines) + "\n").replace("\x7f", r"\u007f").encode("utf-8"))
            output.flush()
            os.fsync(output.fileno())
            os.replace(output.name, path)
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def read_client_config(path: Path | None, *, base_directory: Path | None = None) -> dict[str, dict[str, object]]:
    """Read the client settings and validate its defaults and overrides."""
    if path is None:
        return {}
    try:
        with path.open("rb") as stream:
            config = tomllib.load(stream)
    except FileNotFoundError:
        return {}
    if unknown := set(config) - {"ssh", "backup", "check", "scripts", *_BACKUP_DEFAULTS}:
        raise ValueError(f"{path}: unsupported tables: {', '.join(sorted(unknown))}")
    sections: dict[str, dict[str, object]] = {}
    for name, settings in config.items():
        if not isinstance(settings, dict):
            raise ValueError(f"{path}: {name} must be a table")
        if name == "common":
            if settings.keys() - {"one_file_system", "max_rss"}:
                raise ValueError(f"{path}: common supports only one_file_system and max_rss")
            max_rss = settings.get("max_rss", _DEFAULT_MAX_RSS_MIB)
            if type(max_rss) is not int or max_rss < 1:
                raise ValueError(f"{path}: common.max_rss must be a positive integer in MiB")
            _validate_section(name, settings)
        elif name == "check":
            if settings.keys() - {"last_snapshots"}:
                raise ValueError(f"{path}: check supports only last_snapshots")
            if (limit := settings.get("last_snapshots")) is not None and (type(limit) is not int or limit < 1):
                raise ValueError(f"{path}: check.last_snapshots must be a positive integer")
        elif name != "backup":
            _section_for_server(name, settings, None)
            allowed = {"exclusions": set(_EXCLUSION_KEYS), "cleanup": {"auto-cleanup"}}.get(name)
            if allowed is not None:
                overrides = cast("dict[str, dict[str, object]]", settings.get("server", {}))
                if settings.keys() - allowed - {"server"} or any(override.keys() - allowed for override in overrides.values()):
                    raise ValueError(f"{path}: unsupported {name} option")
        sections[name] = settings
    if backup := sections.get("backup"):
        if backup.keys() - {"max_in_flight_batches", "retry_timeout"}:
            raise ValueError(f"{path}: backup supports only max_in_flight_batches and retry_timeout")
        count = backup.get("max_in_flight_batches", _DEFAULT_MAX_IN_FLIGHT_BATCHES)
        if type(count) is not int or count < 1:
            raise ValueError(f"{path}: backup.max_in_flight_batches must be a positive integer")
        try:
            backup_retry_seconds(sections)
        except ValueError as error:
            raise ValueError(f"{path}: {error}") from error
    if base_directory is not None and path.parent != base_directory:
        _resolve_client_paths(sections, path.parent)
    return sections


def _resolve_client_paths(config: dict[str, dict[str, object]], directory: Path) -> None:
    """Keep file references anchored to client.toml when used in another directory."""
    for name in ("ssh", "exclusions", "scripts"):
        if (section := config.get(name)) is None:
            continue
        overrides = cast("dict[str, dict[str, object]]", section.get("server", {}))
        for settings in (section, *overrides.values()):
            if name == "ssh":
                if isinstance(value := settings.get("config"), str):
                    settings["config"] = str(ssh_config_path(value, directory, check=False))
                continue
            for key in ("exclusions_files",) if name == "exclusions" else _SCRIPT_PHASES:
                if key in settings:
                    locations = cast("list[str]", settings[key])
                    settings[key] = [str((directory / Path(item).expanduser()).absolute()) for item in locations]


def _ssh_config_for_server(settings: dict[str, object], fqdn: str | None, ip: str) -> str | None:
    effective = cast("dict[str, str]", _section_for_server("ssh", settings, fqdn, server_ip=ip))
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
            load_backup_set(files[name], client_config={})
        except (OSError, ValueError) as error:
            Log.error("Invalid backup set %s: %s", files[name], error)
        else:
            valid_sets.append(name)
    if not valid_sets:
        raise ValueError(f"No valid backup sets in {directory}")
    return tuple(valid_sets)


def load_backup_set(path: Path, *, server: str | None = None, server_ip: str | None = None, client_config: dict[str, dict[str, object]] | None = None, include_builtin_defaults: bool = True) -> dict[str, object]:
    """Validate and merge the backup-set settings for the requested server."""
    with path.open("rb") as stream:
        require_backup_set_owner(path, stream.fileno())
        config = tomllib.load(stream)
    common = config.get("common", {})
    if not isinstance(common, dict):
        raise ValueError("common must be a table")
    if "server" in common or "servers" in common:
        raise ValueError("common does not support server overrides")
    if "mode" in common or "mode" in config:
        raise ValueError("Backup mode is stored in client state")
    if "max_rss" in common:
        raise ValueError("common.max_rss belongs in client.toml")
    paths = common.get("paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(item, str) and item.strip() for item in paths):
        raise ValueError("common.paths must contain at least one non-empty string")
    _validate_section("common", common)

    if client_config is None:
        client_config = read_client_config(find_client_config(), base_directory=path.parent)
    settings = {name: table if name == "common" else _section_for_server(name, table, server, server_ip=server_ip) for name, table in config.items()}
    for name in _BACKUP_DEFAULTS:
        if name not in client_config or (name in ("exclusions", "retention") and name in settings):
            continue
        defaults = cast("dict[str, object]", _section_for_server(name, client_config[name], server, server_ip=server_ip))
        if name == "common":
            defaults.pop("max_rss", None)
        settings[name] = defaults | cast("dict[str, object]", settings.get(name, {}))
    if "scripts" in client_config:
        client_scripts = cast("dict[str, list[str]]", _section_for_server("scripts", client_config["scripts"], server, server_ip=server_ip))
        set_scripts = cast("dict[str, list[str]]", settings.get("scripts", {}))
        scripts = set_scripts.copy()
        for phase, commands in client_scripts.items():
            set_commands = set_scripts.get(phase, [])
            scripts[phase] = commands + set_commands if phase == "before-backup" else set_commands + commands
        settings["scripts"] = scripts
    if include_builtin_defaults:
        compression = cast("dict[str, object]", settings.setdefault("compression", {}))
        compression.setdefault("algorithm", _DEFAULT_COMPRESSION)
    return settings


def format_backup_set(settings: dict[str, object]) -> str:
    """Render the merged settings as TOML with readable top-level tables."""
    lines = [f"{_toml_name(name)} = {_toml_value(value)}" for name, value in settings.items() if not isinstance(value, dict)]
    for name, table in settings.items():
        if not isinstance(table, dict):
            continue
        if lines:
            lines.append("")
        lines.append(f"[{_toml_name(name)}]")
        lines.extend(f"{_toml_name(key)} = {_toml_value(value)}" for key, value in cast("dict[str, object]", table).items())
    return "\n".join(lines)


def _toml_name(name: str) -> str:
    """Quote table and key names when TOML bare names cannot represent them."""
    return name if re.fullmatch(r"[a-zA-Z0-9_-]+", name) else _toml_value(name)


def _toml_value(value: object) -> str:
    """Render the value types accepted by tomllib."""
    if isinstance(value, str):
        return dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in cast("list[object]", value)) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml_name(key)} = {_toml_value(item)}" for key, item in cast("dict[str, object]", value).items()) + "}"
    raise ValueError(f"Unsupported TOML value: {type(value).__name__}")


def _section_for_server(name: str, table: object, server: str | None, *, server_ip: str | None = None) -> object:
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
    return servers.get(server, servers.get(server_ip, defaults))


def _validate_section(name: str, table: object) -> None:
    if name not in ("ssh", "scripts", *_BACKUP_DEFAULTS):
        return
    if not isinstance(table, dict):
        raise ValueError(f"{name} must be a table")
    if name == "common":
        if not isinstance(table.get("one_file_system", False), bool):
            raise ValueError("common.one_file_system must be a boolean")
    elif name == "ssh":
        if table and (set(table) != {"config"} or not isinstance(config := table["config"], str) or not config.strip()):
            raise ValueError("ssh.config must be a non-empty path")
    elif name == "exclusions":
        for key in _EXCLUSION_KEYS:
            items = table.get(key, [])
            if not isinstance(items, list) or not all(isinstance(item, str) and item.strip() for item in items):
                raise ValueError(f"exclusions.{key} must be a list of non-empty strings")
        if any("/" in marker or "\0" in marker or marker in (".", "..") for marker in cast("list[str]", table.get("exclude_if_present", []))):
            raise ValueError("exclusions.exclude_if_present must contain file names")
    elif name == "cleanup":
        if not isinstance(table.get("auto-cleanup", False), bool):
            raise ValueError("cleanup.auto-cleanup must be a boolean")
    elif name == "compression":
        compression = cast("dict[str, object]", table)
        if set(compression) - {"algorithm", "padding"}:
            raise ValueError("compression supports only algorithm and padding")
        algorithm = compression.get("algorithm", _DEFAULT_COMPRESSION)
        if not isinstance(algorithm, str) or algorithm not in COMPRESSION_ALGORITHMS:
            raise ValueError("compression.algorithm must be none, lz4, or zstd")
        if not isinstance(compression.get("padding", False), bool):
            raise ValueError("compression.padding must be a boolean")
    elif name == "scripts":
        for phase, commands in table.items():
            if phase not in _SCRIPT_PHASES:
                raise ValueError(f"Unknown script phase: {phase}")
            if not isinstance(commands, list) or not all(isinstance(script, str) and script.strip() and "\0" not in script for script in commands):
                raise ValueError(f"scripts.{phase} must be a list of non-empty script paths")
    else:
        for unit, count in table.items():
            if unit not in RETENTION_SUFFIXES:
                raise ValueError(f"Unknown retention unit: {unit}")
            if type(count) is not int or count < 0:
                raise ValueError(f"Retention {unit} must be a non-negative integer")
