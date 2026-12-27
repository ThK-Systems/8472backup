from os import mkfifo
from pathlib import Path
from stat import S_IMODE
from unittest.mock import patch
from uuid import uuid4

import pytest
from cryptography.exceptions import UnsupportedAlgorithm

from p8472backup.archive.objects import ObjectIdHash
from p8472backup.client import main as client_main, recovery_state, state
from p8472backup.client.recovery_state import export_state, import_state, recovery_keygen
from p8472backup.common.log import Log


@pytest.fixture
def registered_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "8472backup"
    root.mkdir(mode=0o700)
    directory = root / "state"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(state, "client_state_directory", lambda: directory)
    client = state.ClientState(
        "backup.example.net",
        "192.0.2.42",
        uuid4(),
        uuid4(),
        "representative test passphrase",
        {"home": uuid4()},
        backup_set_hashes={"home": ObjectIdHash.BLAKE3},
        argon2id=(256, 3, 4),
    )
    path = directory / "backup.example.net.toml"
    path.write_text(client.to_toml(), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_recovery_state_commands_round_trip(tmp_path: Path, registered_state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Log, "configure", lambda **_kwargs: None)
    private, public = tmp_path / "offline-key", tmp_path / "recipient"
    sealed, restored = tmp_path / "export", tmp_path / "restored.toml"
    client_main.main(["keygen-recovery", str(private), str(public)])
    fingerprint = capsys.readouterr().out.strip()
    client_main.main(["export-state", "--server", "backup.example.net", "--recipient", str(public), "--fingerprint", fingerprint, str(sealed)])
    assert b"representative test passphrase" not in sealed.read_bytes()
    assert S_IMODE(private.stat().st_mode) == 0o600

    original = registered_state.read_bytes()
    registered_state.unlink()
    client_main.main(["import-state", "--private-key", str(private), str(sealed), str(restored)])
    assert restored.read_bytes() == original
    assert S_IMODE(restored.stat().st_mode) == 0o600

    restored.rename(registered_state)
    with state.locked_client_state("backup.example.net") as (_, recovered, _):
        assert recovered.passphrase == state.parse_client_state(original, source=registered_state).passphrase
        assert recovered.backup_set_hashes == {"home": ObjectIdHash.BLAKE3}
        assert recovered.argon2id == (256, 3, 4)


def test_recovery_state_rejects_bad_recipient_key_and_tampering(tmp_path: Path, registered_state: Path) -> None:
    private, public = tmp_path / "offline-key", tmp_path / "recipient"
    sealed, restored = tmp_path / "export", tmp_path / "restored.toml"
    fingerprint = recovery_keygen(private, public)
    with pytest.raises(ValueError, match="fingerprint does not match"):
        export_state(None, public, "0" * 64, sealed)
    assert not sealed.exists()

    export_state(None, public, fingerprint, sealed)
    wrong_key = tmp_path / "wrong-key"
    recovery_keygen(wrong_key, tmp_path / "wrong-recipient")
    with pytest.raises(ValueError, match="Unable to authenticate"):
        import_state(wrong_key, sealed, restored)
    assert not restored.exists()

    original = sealed.read_bytes()
    sealed.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    with pytest.raises(ValueError, match="Unable to authenticate"):
        import_state(private, sealed, restored)
    assert not restored.exists()

    sealed.write_bytes(original)
    private.chmod(0o644)
    with pytest.raises(PermissionError, match="accessible only to its owner"):
        import_state(private, sealed, restored)
    private.chmod(0o600)
    restored.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        import_state(private, sealed, restored)
    assert restored.read_bytes() == b"existing"
    assert registered_state.exists()


def test_recovery_state_requires_valid_regular_files(tmp_path: Path, registered_state: Path) -> None:
    private, public = tmp_path / "offline-key", tmp_path / "recipient"
    sealed, restored = tmp_path / "export", tmp_path / "restored.toml"
    fingerprint = recovery_keygen(private, public)
    with pytest.raises(FileExistsError, match="public key already exists"):
        recovery_keygen(private, public)

    pipe = tmp_path / "pipe"
    mkfifo(pipe)
    with pytest.raises(ValueError, match="Expected a regular file"):
        export_state(None, pipe, fingerprint, sealed)

    export_state(None, public, fingerprint, sealed)
    private.write_bytes(b"invalid")
    with pytest.raises(ValueError, match="Invalid recovery private key format"):
        import_state(private, sealed, restored)
    sealed.write_bytes(b"invalid")
    with pytest.raises(ValueError, match="Invalid recovery state export format"):
        import_state(private, sealed, restored)

    public.write_bytes(b"invalid")
    with pytest.raises(ValueError, match="Invalid recovery public key format"):
        export_state(None, public, fingerprint, sealed)
    public.write_bytes(bytes(2048))
    with pytest.raises(ValueError, match="Recovery file is too large"):
        export_state(None, public, fingerprint, sealed)
    assert not restored.exists()
    assert registered_state.exists()


def test_recovery_reports_unavailable_mlkem_and_large_state(tmp_path: Path, registered_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    private, public = tmp_path / "offline-key", tmp_path / "recipient"
    sealed, restored = tmp_path / "export", tmp_path / "restored.toml"
    with patch.object(recovery_state, "MLKEM768PrivateKey") as key, pytest.raises(ValueError, match="requires ML-KEM-768"):
        key.generate.side_effect = UnsupportedAlgorithm("ML-KEM unavailable")
        recovery_keygen(private, public)
    fingerprint = recovery_keygen(private, public)

    with patch.object(recovery_state, "MLKEM768PublicKey") as key, pytest.raises(ValueError, match="requires ML-KEM-768"):
        key.from_public_bytes.side_effect = UnsupportedAlgorithm("ML-KEM unavailable")
        export_state(None, public, fingerprint, sealed)
    export_state(None, public, fingerprint, sealed)
    with patch.object(recovery_state, "MLKEM768PrivateKey") as key, pytest.raises(ValueError, match="requires ML-KEM-768"):
        key.from_seed_bytes.side_effect = UnsupportedAlgorithm("ML-KEM unavailable")
        import_state(private, sealed, restored)
    assert not restored.exists()

    monkeypatch.setattr(recovery_state, "_MAX_STATE", 1)
    with pytest.raises(ValueError, match="Client state is too large"):
        export_state(None, public, fingerprint, tmp_path / "second-export")
    assert registered_state.exists()
