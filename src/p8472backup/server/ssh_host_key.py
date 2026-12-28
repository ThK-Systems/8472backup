"""Prepare the hybrid SSH host key before the backup daemon starts."""

from pathlib import Path
from shutil import which
from subprocess import DEVNULL, TimeoutExpired, run

from p8472backup.common.error import InconsistentStateError
from p8472backup.common.log import Log
from p8472backup.common.ssh_keys import SSH_KEY_ALGORITHM, ensure_ssh_key_pair


def main() -> None:
    """Prepare OpenSSH for backup connections and log configuration problems."""
    Log.configure()
    try:
        _prepare_ssh_host_key(Path("/etc/ssh"))
    except (OSError, ValueError, TimeoutExpired, InconsistentStateError) as error:
        Log.warning("SSH host key check failed: %s", error)


def _prepare_ssh_host_key(directory: Path) -> None:
    sshd = which("sshd")
    if sshd is None:
        Log.warning("SSH host key check skipped: sshd was not found in PATH")
        return
    keygen = which("ssh-keygen")
    if keygen is None:
        raise FileNotFoundError("ssh-keygen was not found in PATH")

    result = run([sshd, "-G"], stdin=DEVNULL, capture_output=True, text=True, errors="replace", timeout=5, check=False)  # noqa: S603
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit status {result.returncode}"
        raise ValueError(f"Unable to read the effective sshd configuration: {detail}")
    settings: dict[str, list[str]] = {}
    for line in result.stdout.splitlines():
        name, _, value = line.partition(" ")
        settings.setdefault(name.lower(), []).append(value)

    configured_keys = [Path(value) for value in settings.get("hostkey", [])]
    host_key = directory / "ssh_host_mldsa44_ed25519_key"
    hybrid_key = None
    for candidate in configured_keys:
        if not candidate.is_file():
            continue
        public = run([keygen, "-y", "-P", "", "-f", str(candidate)], stdin=DEVNULL, capture_output=True, timeout=5, check=False)  # noqa: S603
        if public.returncode == 0 and public.stdout.startswith(SSH_KEY_ALGORITHM.encode("ascii") + b" "):
            hybrid_key = candidate
            break

    if hybrid_key is None:
        if not host_key.exists(follow_symlinks=False):
            ensure_ssh_key_pair(host_key.name, comment="8472backup SSH host key", directory=directory)
            Log.info("Generated hybrid SSH host key at %s. Reload sshd if the listener is already running.", host_key)
        elif host_key in configured_keys:
            raise ValueError(f"{host_key} is not a usable {SSH_KEY_ALGORITHM} private key")
        if host_key not in configured_keys:
            Log.warning("Configure the backup SSH listener with 'HostKey %s', then reload sshd", host_key)
    elif hybrid_key == host_key and not host_key.with_suffix(".pub").exists(follow_symlinks=False):
        ensure_ssh_key_pair(host_key.name, comment="8472backup SSH host key", directory=directory)

    if SSH_KEY_ALGORITHM not in settings.get("hostkeyalgorithms", [""])[0].split(","):
        Log.warning("Allow %s in HostKeyAlgorithms for the backup SSH listener, then reload sshd", SSH_KEY_ALGORITHM)


if __name__ == "__main__":
    main()
