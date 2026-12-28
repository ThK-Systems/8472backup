from os import environ
from pathlib import Path
from runpy import run_path
from stat import S_IMODE
from unittest.mock import patch

import pytest

from p8472backup.common.log import Log
from p8472backup.common.ssh_keys import SSH_KEY_ALGORITHM, ensure_ssh_key_pair
from p8472backup.server import ssh_host_key


@pytest.fixture
def sshd_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    sshd = tmp_path / "sshd"
    sshd.write_text('#!/bin/sh\n[ "$1" = -G ] && cat "$0.settings"\n', encoding="utf-8")
    sshd.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:{environ['PATH']}")
    return sshd.with_suffix(".settings")


def test_generates_host_key_and_keeps_it_on_restart(tmp_path: Path, sshd_settings: Path, caplog: pytest.LogCaptureFixture) -> None:
    host_key = tmp_path / "ssh_host_mldsa44_ed25519_key"
    sshd_settings.write_text(f"HostKey {tmp_path}/other_key\nHostKeyAlgorithms {SSH_KEY_ALGORITHM},ssh-ed25519\n", encoding="utf-8")

    ssh_host_key._prepare_ssh_host_key(tmp_path)

    public_key = host_key.with_suffix(".pub")
    assert public_key.read_bytes().startswith(SSH_KEY_ALGORITHM.encode() + b" ")
    assert S_IMODE(host_key.stat().st_mode) == 0o600
    assert caplog.messages[-1] == f"Configure the backup SSH listener with 'HostKey {host_key}', then reload sshd"
    private = host_key.read_bytes()
    identity = public_key.read_bytes()
    caplog.clear()

    sshd_settings.write_text(f"hostkey {host_key}\nhostkeyalgorithms {SSH_KEY_ALGORITHM},ssh-ed25519\n", encoding="utf-8")
    ssh_host_key._prepare_ssh_host_key(tmp_path)
    assert host_key.read_bytes() == private
    assert public_key.read_bytes() == identity
    assert not caplog.messages

    public_key.unlink()
    ssh_host_key._prepare_ssh_host_key(tmp_path)
    assert public_key.read_bytes() == identity
    assert host_key.read_bytes() == private


def test_reuses_configured_hybrid_key_and_reports_excluded_algorithm(tmp_path: Path, sshd_settings: Path, caplog: pytest.LogCaptureFixture) -> None:
    custom_key, _ = ensure_ssh_key_pair("custom_host_key", directory=tmp_path, comment="custom host key")
    sshd_settings.write_text(f"HostKey {custom_key}\nHostKeyAlgorithms ssh-ed25519\n", encoding="utf-8")

    ssh_host_key._prepare_ssh_host_key(tmp_path)

    assert not (tmp_path / "ssh_host_mldsa44_ed25519_key").exists()
    assert caplog.messages == [f"Allow {SSH_KEY_ALGORITHM} in HostKeyAlgorithms for the backup SSH listener, then reload sshd"]


def test_preserves_an_unusable_existing_host_key(tmp_path: Path, sshd_settings: Path) -> None:
    host_key = tmp_path / "ssh_host_mldsa44_ed25519_key"
    host_key.write_bytes(b"not a private key")
    host_key.chmod(0o600)
    sshd_settings.write_text(f"HostKey {host_key}\nHostKeyAlgorithms {SSH_KEY_ALGORITHM}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="is not a usable"):
        ssh_host_key._prepare_ssh_host_key(tmp_path)

    assert host_key.read_bytes() == b"not a private key"
    assert not host_key.with_suffix(".pub").exists()


def test_module_logs_unavailable_sshd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with patch.object(Log, "configure"):
        run_path(ssh_host_key.__file__, run_name="__main__")

    assert caplog.messages == ["SSH host key check skipped: sshd was not found in PATH"]


def test_checks_effective_config_before_writing_keys(tmp_path: Path, sshd_settings: Path) -> None:
    with pytest.raises(ValueError, match="Unable to read the effective sshd configuration"):
        ssh_host_key._prepare_ssh_host_key(tmp_path)

    assert not (tmp_path / "ssh_host_mldsa44_ed25519_key").exists()


def test_does_not_generate_host_key_in_a_writable_directory(tmp_path: Path) -> None:
    directory = tmp_path / "ssh"
    directory.mkdir()
    directory.chmod(0o775)
    with pytest.raises(PermissionError, match="SSH directory must be owned and writable only by the current user"):
        ensure_ssh_key_pair("host_key", directory=directory, comment="test host key")


def test_service_hook_logs_a_missing_keygen(caplog: pytest.LogCaptureFixture) -> None:
    with patch.object(Log, "configure"), patch.object(ssh_host_key, "which", side_effect=["/usr/sbin/sshd", None]):
        ssh_host_key.main()

    assert caplog.messages == ["SSH host key check failed: ssh-keygen was not found in PATH"]
