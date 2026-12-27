"""Restore state files on a managed 8472backup client."""

from __future__ import annotations

import os
import stat
from fcntl import LOCK_EX, flock
from pathlib import Path
from tempfile import TemporaryDirectory
from time import gmtime, strftime, time_ns

from ansible.module_utils.basic import AnsibleModule


DOCUMENTATION = r"""
module: restorestate
short_description: Restore 8472backup client state from Ansible Vault
description:
  - Restore the TOML files in the Vault variable C(p8472backup_state) into the effective user's state directory.
  - Before applying changes, optionally copy the existing state files into a dated backup directory on the client.
author:
  - ThK-Systems
options:
  vault_file:
    description: Path to the per-client encrypted state file on the controller.
    type: path
    required: true
  backup:
    description: Save the current state files in a C(backup-<UTC timestamp>) subdirectory before restoring changed files.
    type: bool
    default: true
attributes:
  check_mode:
    support: none
  diff_mode:
    support: none
"""

EXAMPLES = r"""
- name: Restore recovery state on the client
  thksystems.p8472backup.restorestate:
    vault_file: "{{ p8472backup_vault_file }}"
    backup: true
"""

RETURN = r"""
backup_directory:
  description: Absolute path to the saved state on the client.
  returned: when a backup was created
  type: str
"""


def _check_path(path: Path, info: os.stat_result, file_type: int, mode: int) -> None:
    if stat.S_IFMT(info.st_mode) != file_type or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode:
        raise PermissionError(f"Expected client-owned state at {path} with mode {mode:04o}")


def _write_file(path: Path, contents: bytes) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())


def restore_state(directory: Path, files: dict[str, str], *, backup: bool, private_parent: bool = True) -> tuple[bool, Path | None]:
    """Restore the named files under the same directory lock as the client."""
    if not files:
        raise ValueError("No client state files to restore")
    for name in files:
        if not name.isprintable() or Path(name).name != name or Path(name).suffix != ".toml":
            raise ValueError(f"Invalid state filename: {name!r}")
    incoming = {name: text.encode("utf-8") for name, text in files.items()}

    parent = directory.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = parent.lstat()
    if private_parent:
        _check_path(parent, info, stat.S_IFDIR, 0o700)
    elif not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PermissionError(f"State directory parent must be owned and writable only by the client user: {parent}")
    directory.mkdir(mode=0o700, exist_ok=True)
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check_path(directory, os.fstat(directory_fd), stat.S_IFDIR, 0o700)
        flock(directory_fd, LOCK_EX)

        current = {}
        for path in directory.glob("*.toml"):
            _check_path(path, path.lstat(), stat.S_IFREG, 0o600)
            current[path.name] = path.read_bytes()
        updated = {name: contents for name, contents in incoming.items() if contents != current.get(name)}
        if not updated:
            return False, None

        backup_directory = None
        with TemporaryDirectory(prefix=".restore-", dir=directory) as staging:
            stage = Path(staging)
            rollback = stage / "rollback"
            rollback.mkdir(mode=0o700)
            for name, contents in updated.items():
                _write_file(stage / name, contents)
                if name in current:
                    _write_file(rollback / name, current[name])

            if backup and current:
                saved = stage / "backup"
                saved.mkdir(mode=0o700)
                for name, contents in current.items():
                    _write_file(saved / name, contents)
                backup_fd = os.open(saved, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(backup_fd)
                finally:
                    os.close(backup_fd)
                seconds, nanoseconds = divmod(time_ns(), 1_000_000_000)
                stamp = f"{strftime('%Y%m%dT%H%M%S', gmtime(seconds))}.{nanoseconds:09d}Z"
                backup_directory = directory / f"backup-{stamp}"
                backup_directory.mkdir(mode=0o700)
                saved.rename(backup_directory)
                os.fsync(directory_fd)

            applied = []
            try:
                for name in updated:
                    (stage / name).replace(directory / name)
                    applied.append(name)
                os.fsync(directory_fd)
            except OSError:
                for name in reversed(applied):
                    if name in current:
                        (rollback / name).replace(directory / name)
                    else:
                        (directory / name).unlink()
                os.fsync(directory_fd)
                raise
        return True, backup_directory
    finally:
        os.close(directory_fd)


def main() -> None:
    """Run the remote part of the restorestate action."""
    module = AnsibleModule(argument_spec={"state": {"type": "dict", "required": True, "no_log": True}, "backup": {"type": "bool", "default": True}})
    system_backup = os.geteuid() == 0
    directory = Path("/var/lib/8472backup/state") if system_backup else Path.home() / ".local/state/8472backup"
    try:
        changed, backup_directory = restore_state(directory, module.params["state"], backup=module.params["backup"], private_parent=system_backup)
    except (OSError, ValueError) as error:
        module.fail_json(msg=str(error), restore_error=True)
    if backup_directory is not None:
        module.exit_json(changed=changed, backup_directory=str(backup_directory))
    else:
        module.exit_json(changed=changed)


if __name__ == "__main__":
    main()
