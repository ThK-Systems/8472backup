import asyncio
import logging
import os
from datetime import time, timedelta
from pathlib import Path
from shutil import copyfile
from stat import S_IMODE
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from p8472backup.common import config as common_config
from p8472backup.common.log import Log
from p8472backup.server import admin, main
from p8472backup.server.config import ServerConfig
from p8472backup.server.trusted_time import DEFAULT_SOURCES


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(common_config, "_SYSTEM_CONFIG_DIR", tmp_path / "etc")
    return tmp_path


def test_server_config_uses_defaults_and_overlays_only_present_settings(config_dir: Path) -> None:
    assert ServerConfig.load() == ServerConfig(memory_budget_mib=256)
    user_config = config_dir / ".config" / "8472backup"
    user_config.mkdir(parents=True)
    (user_config / "server.toml").write_text('[protection]\nminimum_protection = "2h"\n', encoding="utf-8")
    assert ServerConfig.load() == ServerConfig(minimum_protection=timedelta(hours=2))

    (config_dir / "server.toml").write_text('[storage]\nstorage_root = "repositories"\n[limits]\nmemory_budget_mib = 128\n', encoding="utf-8")
    assert ServerConfig.load() == ServerConfig(storage_root=config_dir / "repositories", memory_budget_mib=128)


def test_server_config_loads_the_sample(config_dir: Path) -> None:
    sample = Path(__file__).resolve().parents[4] / "samples" / "server-config" / "server-config.toml"
    copyfile(sample, config_dir / "server.toml")
    config = ServerConfig.load()
    assert config == ServerConfig(
        storage_root=Path("/srv/8472backup"),
        state_directory=Path("/var/lib/8472backup-server"),
        socket_path=Path("/run/8472backup/8472backup.sock"),
        compact_start=time(4, tzinfo=ZoneInfo("Europe/Berlin")),
        time_sources=DEFAULT_SOURCES,
    )
    assert config.compact_start.tzinfo == ZoneInfo("Europe/Berlin")
    assert config.mount_idle_timeout == 300


@pytest.mark.parametrize("timeout", (1, 1800))
def test_mount_idle_timeout(config_dir: Path, timeout: int) -> None:
    (config_dir / "server.toml").write_text(f"[mount]\nidle_timeout = {timeout}\n", encoding="utf-8")
    assert ServerConfig.load().mount_idle_timeout == timeout


@pytest.mark.parametrize(
    ("contents", "message"),
    (
        ('[retention]\nminimum_protection = "7d"\n', "Unsupported server config table: retention"),
        ("[pull]\n", "Unsupported server config table: pull"),
        ("storage = true\n", "storage must be a table"),
        ('[socket]\nsocket_path = ""\n', "socket.socket_path must be a path string"),
        ("[storage]\ntarget_pack_size_bytes = true\n", "storage.target_pack_size_bytes must be an integer"),
        ('[protection]\nminimum_protection = "7x"\n', "protection.minimum_protection must be a duration"),
        ("[limits]\nmax_repository_operations = 0\n", "limits.max_repository_operations must be an integer"),
        ("[mount]\nidle_timeout = 0\n", "mount.idle_timeout must be an integer"),
        ("[mount]\nidle_timeout = 1801\n", "mount.idle_timeout must be an integer"),
        ("[mount]\nidle_timeout = true\n", "mount.idle_timeout must be an integer"),
        ("[maintenance]\nstart_time = 02:00:00\n", "maintenance.start_time must be a string in the form HH:MM:SS TZ"),
        ('[maintenance]\nstart_time = "02:00:00"\n', "maintenance.start_time must be a string in the form HH:MM:SS TZ"),
        ('[maintenance]\nstart_time = "24:00:00 UTC"\n', "maintenance.start_time has an invalid time of day: 24:00:00"),
        ('[maintenance]\nstart_time = "02:00:00 Europe/Unknown"\n', "maintenance.start_time has an unknown time zone: Europe/Unknown"),
        ('[maintenance]\nstart_time = "03:00:00 UTC"\nafter_pull_delay = "30m"\n', "Unsupported server config option: maintenance.after_pull_delay"),
        ("[trusted_time]\nsources = []\n", "trusted_time.sources must be a nonempty array"),
        ('[trusted_time]\nrefresh_interval = "0s"\n', "trusted_time.refresh_interval must be positive"),
        ("[metrics]\nenabled = 1\n", "metrics.enabled must be a boolean"),
        ('[metrics]\naddress = "localhost"\n', "metrics.address must be an IPv4 or IPv6 address"),
        ("[metrics]\nport = 65536\n", "metrics.port must be an integer in range"),
    ),
)
def test_server_config_reports_invalid_values(config_dir: Path, contents: str, message: str) -> None:
    path = config_dir / "server.toml"
    path.write_text(contents, encoding="utf-8")
    with pytest.raises(ValueError) as failure:
        ServerConfig.load()
    assert str(failure.value).startswith(f"{path}: {message}")


@pytest.mark.parametrize(("zone", "expected"), (("UTC", "UTC"), ("CET", "Europe/Berlin")))
def test_server_config_accepts_a_fixed_maintenance_start(config_dir: Path, zone: str, expected: str) -> None:
    (config_dir / "server.toml").write_text(f'[maintenance]\nstart_time = "03:30:00 {zone}"\n', encoding="utf-8")
    start = ServerConfig.load().compact_start
    assert start is not None
    assert start.replace(tzinfo=None) == time(3, 30)
    assert start.tzinfo == ZoneInfo(expected)


def test_server_config_accepts_metrics_listener_settings(config_dir: Path) -> None:
    (config_dir / "server.toml").write_text('[metrics]\nenabled = true\naddress = "::1"\nport = 19472\n', encoding="utf-8")
    assert ServerConfig.load() == ServerConfig(metrics_enabled=True, metrics_address="::1", metrics_port=19472)


def test_unknown_config_option_stops_server_before_time_sync(config_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    path = config_dir / "server.toml"
    path.write_text('[socket]\nsocketpath = "server.sock"\n', encoding="utf-8")
    clock = Mock()
    monkeypatch.setattr(main, "TrustedTime", clock)
    monkeypatch.setattr(Log, "configure", lambda: None)

    with pytest.raises(SystemExit) as failure:
        main.main()

    assert failure.value.code == 1
    assert caplog.messages == [f"Server stopped: {path}: Unsupported server config option: socket.socketpath"]
    clock.assert_not_called()


@pytest.fixture
def admin_config_dir(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Log, "_logger", logging.Logger("test.admin.config"))
    return config_dir


def test_admin_config_reports_the_selected_file(admin_config_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (admin_config_dir / "repositories").mkdir(mode=0o700)
    user_config = admin_config_dir / ".config" / "8472backup"
    user_config.mkdir(parents=True)
    (user_config / "server.toml").write_text("invalid TOML", encoding="utf-8")
    path = admin_config_dir / "server.toml"
    path.write_text('[storage]\nstorage_root = "repositories"\n[socket]\nsocket_path = "server.sock"\n[trusted_time]\nsources = ["nts.example.net"]\n', encoding="utf-8")
    socket_path = admin_config_dir / "server.sock"
    socket_path.touch()

    admin.main(["test"])

    assert capsys.readouterr() == (f"Configuration OK ({path})\n", "")
    assert socket_path.is_file()
    assert not list((admin_config_dir / "repositories").iterdir())


@pytest.mark.usefixtures("admin_config_dir")
def test_admin_config_reports_when_using_defaults(capsys: pytest.CaptureFixture[str]) -> None:
    admin.main(["test"])

    assert capsys.readouterr() == ("Configuration OK (defaults)\n", "")


@pytest.mark.parametrize(
    ("contents", "message"),
    (
        ("[storage]\nstorage_root =\n", "Invalid value"),
        ("[storage]\nroot = 'repositories'\n", "Unsupported server config option: storage.root"),
        ('[trusted_time]\nsources = ["nts.example.net", "NTS.EXAMPLE.NET."]\n', "Duplicate trusted time source host"),
        ('[trusted_time]\nsources = ["https://nts.example.net"]\n', "Trusted time sources must be NTS hostnames or IP addresses"),
    ),
)
def test_admin_config_reports_invalid_settings(admin_config_dir: Path, capsys: pytest.CaptureFixture[str], contents: str, message: str) -> None:
    (admin_config_dir / "server.toml").write_text(contents, encoding="utf-8")

    with pytest.raises(SystemExit) as failure:
        admin.main(["test"])

    assert failure.value.code == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.startswith("ERROR Configuration test failed: ")
    assert message in output.err


@pytest.mark.parametrize(("kind", "message"), (("missing", "No such file or directory"), ("file", "is not a directory"), ("denied", "requires read, write, and search access")))
def test_admin_config_reports_unusable_storage_root(admin_config_dir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, kind: str, message: str) -> None:
    (admin_config_dir / "server.toml").write_text('[storage]\nstorage_root = "repositories"\n', encoding="utf-8")
    storage_root = admin_config_dir / "repositories"
    if kind == "file":
        storage_root.touch()
    elif kind == "denied":
        storage_root.mkdir(mode=0o700)
        monkeypatch.setattr(os, "access", Mock(return_value=False))

    with pytest.raises(SystemExit) as failure:
        admin.main(["test"])

    assert failure.value.code == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert str(storage_root) in output.err
    assert message in output.err


@pytest.mark.parametrize("directory", ("repositories", "state", "state/recovery"))
def test_admin_rejects_nonprivate_directories(admin_config_dir: Path, capsys: pytest.CaptureFixture[str], directory: str) -> None:
    (admin_config_dir / "server.toml").write_text('[storage]\nstorage_root = "repositories"\nstate_directory = "state"\n', encoding="utf-8")
    for name in ("repositories", "state", "state/recovery"):
        (admin_config_dir / name).mkdir(mode=0o700)
    path = admin_config_dir / directory
    path.chmod(0o755)

    with pytest.raises(SystemExit) as failure:
        admin.main(["test"])

    assert failure.value.code == 1
    assert capsys.readouterr() == ("", f"ERROR Configuration test failed: {path} has mode 0755, expected 0700\n")
    assert S_IMODE(path.stat().st_mode) == 0o755


def test_daemon_repairs_owned_directories_before_time_sync(config_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    (config_dir / "server.toml").write_text('[storage]\nstorage_root = "repositories"\nstate_directory = "state"\n', encoding="utf-8")
    paths = [config_dir / name for name in ("repositories", "state", "state/recovery")]
    for path in paths:
        path.mkdir(mode=0o755)
    paths[-1].chmod(0o300)
    clock = Mock(side_effect=RuntimeError("Stopped before time sync"))
    monkeypatch.setattr(main, "TrustedTime", clock)

    with pytest.raises(RuntimeError, match="Stopped before time sync"):
        asyncio.run(main._run_server())

    assert [S_IMODE(path.stat().st_mode) for path in paths] == [0o700] * 3
    assert [message for message in caplog.messages if "Changed directory mode" in message] == [f"Changed directory mode from {mode} to 0700: {path}" for mode, path in zip(("0755", "0755", "0300"), paths, strict=True)]


@pytest.mark.parametrize("concurrent_registration", (False, True), ids=("first-start", "concurrent-registration"))
def test_daemon_prepares_authorized_keys(config_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, concurrent_registration: bool) -> None:
    service_home = config_dir / "service-home"
    service_home.mkdir(mode=0o700)
    authorized_keys = service_home / ".ssh" / "authorized_keys"
    public_key = b"existing authorized key\n"
    monkeypatch.setattr(main, "getpwuid", Mock(return_value=SimpleNamespace(pw_name="_8472backup", pw_dir=str(service_home))))
    monkeypatch.setattr(main, "TrustedTime", Mock(side_effect=RuntimeError("Stopped before time sync")))
    caplog.set_level(logging.INFO, logger="p8472backup")

    if concurrent_registration:

        def register_client(_fd: int, _operation: int) -> None:
            authorized_keys.touch(mode=0o600)
            authorized_keys.write_bytes(public_key)

        monkeypatch.setattr(main, "flock", register_client)

    with pytest.raises(RuntimeError, match="Stopped before time sync"):
        asyncio.run(main._run_server())

    info = authorized_keys.stat()
    assert (info.st_uid, info.st_gid, S_IMODE(info.st_mode)) == (os.geteuid(), os.getegid(), 0o600)
    assert S_IMODE(authorized_keys.parent.stat().st_mode) == 0o700
    assert not (config_dir / ".ssh").exists()
    assert authorized_keys.read_bytes() == (public_key if concurrent_registration else b"")
    authorized_keys.write_bytes(public_key)

    with pytest.raises(RuntimeError, match="Stopped before time sync"):
        asyncio.run(main._run_server())

    assert authorized_keys.stat().st_ino == info.st_ino
    assert authorized_keys.read_bytes() == public_key
    assert caplog.messages.count(f"Created SSH authorized keys file at {authorized_keys}") == (0 if concurrent_registration else 1)


@pytest.mark.parametrize("account", ("root", None), ids=("different-account", "unknown-account"))
def test_daemon_skips_ssh_setup_outside_service_account(config_dir: Path, monkeypatch: pytest.MonkeyPatch, account: str | None) -> None:
    lookup = Mock(side_effect=[SimpleNamespace(pw_name=account, pw_dir=str(config_dir)) if account is not None else KeyError()])
    monkeypatch.setattr(main, "getpwuid", lookup)

    main._prepare_authorized_keys()

    assert not (config_dir / ".ssh").exists()


def test_server_refuses_to_change_directories_with_foreign_ownership(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "repositories"
    directory.mkdir(mode=0o755)
    group = directory.stat().st_gid
    monkeypatch.setattr(os, "getegid", lambda: group + 1)

    with pytest.raises(PermissionError, match="is owned by .* expected"):
        ServerConfig(storage_root=directory).check_storage_directories(repair_modes=True)

    assert S_IMODE(directory.stat().st_mode) == 0o755


def test_server_refuses_a_recovery_directory_symlink(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    target = tmp_path / "target"
    target.mkdir(mode=0o755)
    (state / "recovery").symlink_to(target, target_is_directory=True)

    with pytest.raises(NotADirectoryError, match="recovery.*symbolic link"):
        ServerConfig(state_directory=state).check_storage_directories(repair_modes=True)

    assert S_IMODE(target.stat().st_mode) == 0o755
