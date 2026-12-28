# These tests exercise internal quorum and NTS behavior directly.
# pyright: reportPrivateUsage=false

import asyncio
import logging
import signal
import socket
import ssl
import struct
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from textwrap import dedent
from unittest.mock import AsyncMock, Mock

import pytest

from p8472backup.common.log import Log
from p8472backup.server import main, trusted_time
from p8472backup.server.metrics import ServerMetrics, current_metrics
from p8472backup.server.trusted_time import TrustedTime, TrustedTimeError, _nts, clock as clock_module


_UTC = datetime(2026, 1, 1, tzinfo=UTC)
_EPOCH = _UTC.timestamp()
_SOURCES = ("one.example", "two.example", "three.example", "four.example")


def test_quorum_normalizes_to_one_instant_and_selects_the_largest_group() -> None:
    samples = [(_EPOCH - 2.1, _EPOCH - 1.9, 17, 18), (_EPOCH - 0.15, _EPOCH + 0.15, 20, 20), (_EPOCH - 1.05, _EPOCH - 0.95, 18, 19), (_EPOCH + 5, _EPOCH + 6, 20, 20), (_EPOCH - 5, _EPOCH + 7, 20, 20)]
    assert clock_module._select_reference(samples, 20, 3) == (_EPOCH, _EPOCH - 0.15, _EPOCH + 0.15, 3)


@pytest.mark.parametrize(("lower", "upper"), [(-3, 0), (1, 4)])
def test_quorum_keeps_six_agreeing_sources_when_one_would_exceed_the_spread(lower: int, upper: int) -> None:
    samples = [(_EPOCH, _EPOCH + 1, 20.0, 20.0)] * 6
    samples.append((_EPOCH + lower, _EPOCH + upper, 20.0, 20.0))
    assert clock_module._select_reference(samples, 20, 4) == (_EPOCH + 0.5, _EPOCH, _EPOCH + 1, 6)


def test_quorum_rejects_equally_large_groups_within_the_spread() -> None:
    samples = [(_EPOCH - 0.25, _EPOCH + 0.25, 20.0, 20.0)] * 3
    samples.extend([(_EPOCH - 2.5, _EPOCH, 20.0, 20.0), (_EPOCH, _EPOCH + 2.5, 20.0, 20.0)])
    with pytest.raises(TrustedTimeError, match="Ambiguous"):
        clock_module._select_reference(samples, 20, 3)


def test_quorum_rejects_tied_overlapping_groups() -> None:
    samples = [(_EPOCH + offset, _EPOCH + offset + 1, 20.0, 20.0) for offset in (0, 0, 1, 2, 2)]
    with pytest.raises(TrustedTimeError, match="Ambiguous"):
        clock_module._select_reference(samples, 20, 3)


def test_startup_requires_a_majority_of_configured_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_nts, "collect", AsyncMock(return_value=[(_EPOCH - 1, _EPOCH + 1, 10, 10), (_EPOCH - 1, _EPOCH + 1, 10, 10)]))
    clock = TrustedTime(_SOURCES)
    with pytest.raises(TrustedTimeError, match="not synchronized"):
        clock.now()
    with pytest.raises(TrustedTimeError, match="2 agreeing, 3 required"):
        asyncio.run(clock.synchronize())
    with pytest.raises(TrustedTimeError, match="2 agreeing, 3 required"):
        clock.now()


@pytest.mark.parametrize(("samples", "agreeing"), ((3, 3), (4, 3), (4, 4)))
def test_successful_time_round_reports_quorum_once(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, samples: int, agreeing: int) -> None:
    readings = [(_EPOCH - 1, _EPOCH + 1, 10, 10)] * samples
    if samples > agreeing:
        readings[-1] = (_EPOCH + 19, _EPOCH + 21, 10, 10)
    monkeypatch.setattr(_nts, "collect", AsyncMock(return_value=readings))
    monkeypatch.setattr(_nts, "monotonic", lambda: 10.0)
    clock = TrustedTime(_SOURCES)
    metrics = ServerMetrics(backup_jobs_limit=3, memory_budget_bytes=128 * 1024**2)

    with current_metrics.set(metrics), caplog.at_level(logging.INFO, logger="p8472backup"):
        asyncio.run(clock.synchronize())

    assert clock.now() == _UTC
    assert metrics.registry.get_sample_value("p8472backup_trusted_time_last_sync_timestamp_seconds") == _EPOCH
    assert metrics.registry.get_sample_value("p8472backup_trusted_time_agreeing_sources") == agreeing
    level = logging.WARNING if agreeing < len(_SOURCES) else logging.INFO
    assert caplog.record_tuples == [
        ("p8472backup", logging.INFO, f"Trusted time NTS round samples={samples}/4 quorum=3 elapsed=0.000s timeout=5s spread=3s"),
        ("p8472backup", level, f"Trusted time synchronized agreeing={agreeing}/4 now=2026-01-01T00:00:00+00:00"),
    ]


@pytest.mark.parametrize("sources", [(_SOURCES[0], "ONE.example."), ("127.0.0.1", "::ffff:127.0.0.1")])
def test_duplicate_hosts_are_rejected(sources: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="Duplicate"):
        TrustedTime(sources)


def test_clock_advances_from_monotonic_time_and_widens_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_nts, "collect", AsyncMock(return_value=[(_EPOCH, _EPOCH + 2, 99, 101)]))
    monkeypatch.setattr(_nts, "monotonic", lambda: 101.0)
    clock = TrustedTime(_SOURCES[:1])
    asyncio.run(clock.synchronize())
    try:
        assert clock.now() == _UTC + timedelta(seconds=1)
        monkeypatch.setattr(time, "time", lambda: -1.0)
        monkeypatch.setattr(_nts, "monotonic", lambda: 113.0)
        assert clock.now() == _UTC + timedelta(seconds=13)
        assert clock.bounds() == (_UTC + timedelta(seconds=10.988), _UTC + timedelta(seconds=15.012))
    finally:
        clock.close()
    with pytest.raises(TrustedTimeError, match="closed"):
        clock.now()


@pytest.mark.parametrize(("elapsed", "expected_lower", "expected_upper"), [(999, 996.001, 1001.999), (1000, 997, 1003), (1001, 997.999, 1004.001)])
def test_clock_bounds_widen_with_elapsed_monotonic_time(monkeypatch: pytest.MonkeyPatch, elapsed: int, expected_lower: float, expected_upper: float) -> None:
    monkeypatch.setattr(_nts, "monotonic", lambda: 10.0)
    monkeypatch.setattr(_nts, "collect", AsyncMock(return_value=[(_EPOCH - 1, _EPOCH + 1, 10, 10)]))
    clock = TrustedTime(_SOURCES[:1])
    asyncio.run(clock.synchronize())

    monkeypatch.setattr(_nts, "monotonic", lambda: 10.0 + elapsed)
    estimate = clock.now()
    lower, upper = clock.bounds()
    assert estimate.tzinfo is lower.tzinfo is upper.tzinfo is UTC
    assert estimate == _UTC + timedelta(seconds=elapsed)
    assert lower == _UTC + timedelta(seconds=expected_lower)
    assert upper == _UTC + timedelta(seconds=expected_upper)


def test_expired_reference_invalidates_the_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_nts, "collect", AsyncMock(return_value=[(_EPOCH - 1, _EPOCH + 1, 10, 10)]))
    monkeypatch.setattr(_nts, "monotonic", lambda: 10.0)
    clock = TrustedTime(_SOURCES[:1])
    asyncio.run(clock.synchronize())
    monkeypatch.setattr(_nts, "monotonic", lambda: 10_000.0)
    with pytest.raises(TrustedTimeError, match="expired"):
        clock.now()
    monkeypatch.setattr(_nts, "monotonic", lambda: 11.0)
    with pytest.raises(TrustedTimeError, match="expired"):
        clock.bounds()


def test_clock_refreshes_periodically(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check_refresh() -> None:
        third_round = asyncio.Event()
        start = _nts.monotonic()
        rounds = 0

        async def collect(*_args: object) -> list[_nts.Sample]:
            nonlocal rounds
            rounds += 1
            if rounds == 3:
                third_round.set()
            now = _nts.monotonic()
            estimate = _EPOCH + now - start + (2 if rounds > 1 else 0)
            return [(estimate - 1, estimate + 1, now, now)]

        monkeypatch.setattr(_nts, "collect", collect)
        clock = TrustedTime(_SOURCES[:1], refresh_interval=0.02)
        await clock.synchronize()
        task = asyncio.create_task(clock.run())
        try:
            await asyncio.wait_for(third_round.wait(), timeout=2)
            assert clock.now() >= _UTC + timedelta(seconds=2)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        with pytest.raises(TrustedTimeError, match="closed"):
            clock.now()

    asyncio.run(check_refresh())


@pytest.mark.parametrize(("offset", "failure"), [(None, "No trusted time quorum"), (30, "correction"), (-30, "correction")])
def test_failed_refresh_invalidates_and_signals_shutdown(monkeypatch: pytest.MonkeyPatch, offset: int | None, failure: str) -> None:
    first = True

    async def collect(*_args: object) -> list[_nts.Sample]:
        nonlocal first
        now = _nts.monotonic()
        if first:
            first = False
            return [(_EPOCH - 1, _EPOCH + 1, now, now)]
        return [] if offset is None else [(_EPOCH + offset - 1, _EPOCH + offset + 1, now, now)]

    monkeypatch.setattr(_nts, "collect", collect)
    clock = TrustedTime(_SOURCES[:1], refresh_interval=0.02)

    async def check_failure() -> None:
        await clock.synchronize()
        task = asyncio.create_task(clock.run())
        with pytest.raises(TrustedTimeError, match=failure):
            await asyncio.wait_for(task, timeout=2)
        with pytest.raises(TrustedTimeError, match=failure):
            clock.now()
        with pytest.raises(TrustedTimeError, match=failure):
            clock.bounds()

    asyncio.run(check_failure())


@pytest.mark.parametrize(
    ("pauses", "suspend", "error"),
    [((2.0,), 0.0, None), ((2.0,) * 8, 0.0, "measure boot offset"), ((0.2,), 1.1, "System suspend")],
    ids=("single-pause", "repeated-pauses", "pause-with-suspend"),
)
def test_scheduling_delays_during_suspend_check(monkeypatch: pytest.MonkeyPatch, pauses: tuple[float, ...], suspend: float, error: str | None) -> None:
    uptime = 10.0
    suspended = 0.0
    pending_pauses: Iterator[float] = iter(())

    def read_boot(_clock_id: int) -> float:
        nonlocal uptime
        boot = uptime + suspended
        uptime += next(pending_pauses, 0.0)
        return boot

    monkeypatch.setattr(clock_module, "time", Mock(monotonic=lambda: uptime, clock_gettime=read_boot))
    monkeypatch.setattr(_nts, "monotonic", lambda: uptime)
    monkeypatch.setattr(_nts, "collect", AsyncMock(return_value=[(_EPOCH, _EPOCH, uptime, uptime)]))
    clock = TrustedTime(_SOURCES[:1])
    asyncio.run(clock.synchronize())

    suspended = suspend
    pending_pauses = iter(pauses)
    if error is None:
        assert clock.now() == _UTC + timedelta(seconds=sum(pauses))
    else:
        with pytest.raises(TrustedTimeError, match=error):
            clock.now()
        suspended = 0.0
        pending_pauses = iter(())
        with pytest.raises(TrustedTimeError, match=error):
            clock.bounds()


def test_suspend_invalidates_even_without_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_nts, "monotonic", lambda: 10.0)
    monkeypatch.setattr(_nts, "collect", AsyncMock(return_value=[(_EPOCH - 1, _EPOCH + 1, 10, 10)]))
    monkeypatch.setattr(clock_module, "_boot_offset", lambda: (0.0, 0.0))
    clock = TrustedTime(_SOURCES[:1])

    async def check_suspend() -> None:
        await clock.synchronize()
        monkeypatch.setattr(clock_module, "_boot_offset", lambda: (2.0, 2.0))
        with pytest.raises(TrustedTimeError, match="suspend"):
            await asyncio.wait_for(clock.run(), timeout=2)

    asyncio.run(check_suspend())


def test_suspend_during_clock_measurement_is_detected_on_the_same_read(monkeypatch: pytest.MonkeyPatch) -> None:
    boot_time = Mock(return_value=10.0)
    monkeypatch.setattr(clock_module, "time", Mock(monotonic=lambda: 10.0, clock_gettime=boot_time))
    monkeypatch.setattr(_nts, "monotonic", lambda: 10.0)
    monkeypatch.setattr(_nts, "collect", AsyncMock(return_value=[(_EPOCH, _EPOCH, 10.0, 10.0)]))
    clock = TrustedTime(_SOURCES[:1])
    asyncio.run(clock.synchronize())

    # The system suspends after the first clock read. MONOTONIC stays at 10.
    boot_time.side_effect = (10.0, 12.0, 12.0, 12.0)
    with pytest.raises(TrustedTimeError, match="System suspend"):
        clock.now()


def test_nts_reads_fragmented_key_response() -> None:
    reply = bytes.fromhex("800100020000 00040002000f 00050004636f6f6b 80000000")
    chunks = iter((reply[:3], reply[3:13], reply[13:17], reply[17:]))
    assert _nts._read_key_response(lambda _size: next(chunks, b"")) == (None, 123, b"cook")


@pytest.mark.parametrize(("payload", "message"), ((b"\x00\x01", "Truncated NTP extension"), (b"\x00\x01\x00\x08", "Invalid NTP extension length")))
def test_nts_rejects_truncated_reply_extensions(payload: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        tuple(_nts._extensions(payload))


def test_nts_rejects_an_unset_timestamp() -> None:
    with pytest.raises(ValueError, match="Missing NTP timestamp"):
        _nts._timestamp(bytes(8), 0, 0)


@pytest.mark.parametrize("tail", [b"", b"\x00\x00\x00\x00", b"\x80\x00\x00\x00trailing"])
def test_nts_rejects_invalid_key_response_end(tail: bytes) -> None:
    reply = bytes.fromhex("800100020000 00040002000f 00050004636f6f6b") + tail
    chunks = iter((reply,))
    with pytest.raises(ValueError, match="End of Message"):
        _nts._read_key_response(lambda _size: next(chunks, b""))


@pytest.mark.parametrize(
    ("records", "message"),
    (
        ("80000000", "did not negotiate"),
        ("800200020000", "reported an error"),
        ("000300020000", "reported an error or warning"),
        ("00050000", "Empty NTS cookie"),
        ("000100020000", "Invalid NTS-KE negotiation record"),
        ("800100020000 800100020000", "Invalid NTS-KE negotiation record"),
        ("80090000", "Unknown critical NTS-KE record"),
        ("800100020000 00040002000f 00050004636f6f6b 000700020000 80000000", "Invalid negotiated NTP port"),
    ),
)
def test_nts_rejects_unusable_key_negotiation_records(records: str, message: str) -> None:
    receive = Mock(side_effect=(bytes.fromhex(records), b""))
    with pytest.raises(ValueError, match=message):
        _nts._read_key_response(receive)


def test_nts_limits_outstanding_key_negotiation_data() -> None:
    # A peer may send optional records, but the total response size is bounded.
    record = struct.pack("!HH", 9, 4092) + bytes(4092)
    with pytest.raises(ValueError, match="response exceeds 64 KiB"):
        _nts._read_key_response(lambda _size: record)


def test_ntp_timestamp_unfolds_across_2036_rollover() -> None:
    rollover = 2_085_978_496
    before = struct.pack("!II", 2**32 - 1, 2**31)
    after = struct.pack("!II", 0, 2**31)
    assert _nts._timestamp(before, 0, rollover) == rollover - 0.5
    assert _nts._timestamp(after, 0, rollover) == rollover + 0.5


@pytest.mark.parametrize(
    ("flags", "failure"),
    [
        (0x24, None),
        (0x64, None),  # Positive leap second announced.
        (0xA4, None),  # Negative leap second announced.
        (0xE4, "header"),  # Unsynchronized.
        (0x1C, "header"),  # NTPv3.
        (0x23, "header"),  # Client mode.
        (0x24, "tag"),
        (0x24, "uid"),
        (0x24, "validity"),
    ],
)
def test_nts_authenticates_reply_and_checks_request_and_certificate_dates(flags: int, failure: str | None) -> None:
    aead = pytest.importorskip("cryptography.hazmat.primitives.ciphers.aead")
    errors = pytest.importorskip("cryptography.exceptions")
    key, uid, origin, nonce = bytes(32), b"i" * 32, b"o" * 8, bytes(16)
    seconds = int(_EPOCH) + 2_208_988_800
    header = bytes((flags, 1)) + bytes(22) + origin + struct.pack("!IIII", seconds, 0, seconds, 0)
    prefix = header + _nts._extension(0x0104, uid)
    ciphertext = aead.AESSIV(key).encrypt(_nts._extension(0x0204, bytes(96)), [prefix, nonce])
    packet = prefix + _nts._extension(0x0404, struct.pack("!HH", len(nonce), len(ciphertext)) + nonce + ciphertext)
    validity = (_EPOCH - 1, _EPOCH + 1)

    if failure is None:
        assert _nts._response(packet, key, uid, origin, validity) == (_EPOCH, _EPOCH, 0.001)
    elif failure == "header":
        with pytest.raises(ValueError, match="Wrong NTP"):
            _nts._response(packet, key, uid, origin, validity)
    elif failure == "tag":
        tampered = packet[:-1] + bytes([packet[-1] ^ 1])
        with pytest.raises(errors.InvalidTag):
            _nts._response(tampered, key, uid, origin, validity)
    elif failure == "uid":
        with pytest.raises(ValueError, match="wrong request identifier"):
            _nts._response(packet, key, bytes(32), origin, validity)
    else:
        with pytest.raises(ValueError, match="TLS certificate"):
            _nts._response(packet, key, uid, origin, (_EPOCH + 1, _EPOCH + 2))


@pytest.mark.parametrize("valid_reply_in_time", [True, False])
def test_nts_discards_invalid_datagrams_until_deadline(monkeypatch: pytest.MonkeyPatch, valid_reply_in_time: bool) -> None:
    errors = pytest.importorskip("cryptography.exceptions")
    udp = Mock(spec=socket.socket)
    udp.recv.side_effect = [b"unrelated", b"unverifiable", b"valid"]
    validate = Mock(side_effect=[ValueError("Wrong request identifier"), errors.InvalidTag(), (_EPOCH, _EPOCH, 0.001)])
    monkeypatch.setattr(_nts, "_response", validate)
    monkeypatch.setattr(_nts, "monotonic", lambda: udp.recv.call_count * 0.5)

    if valid_reply_in_time:
        assert _nts._receive_response(udp, 2.0, bytes(32), bytes(32), bytes(8), (_EPOCH - 1, _EPOCH + 1)) == (_EPOCH, _EPOCH, 0.001, 1.5)
        assert udp.recv.call_count == validate.call_count == 3
    else:
        with pytest.raises(TimeoutError):
            _nts._receive_response(udp, 1.0, bytes(32), bytes(32), bytes(8), (_EPOCH - 1, _EPOCH + 1))
        assert udp.recv.call_count == 2


@pytest.mark.parametrize("isolated_worker", (True, False), ids=("isolated", "in-process"))
@pytest.mark.parametrize(
    ("host", "protocol", "cert_days", "refresh_days", "trust", "error"),
    [
        ("one.example", ssl.TLSVersion.TLSv1_3, 0, None, "bundle", "Complete TLS exchange"),
        ("one.example", ssl.TLSVersion.TLSv1_3, 0, None, "pqc", "Complete TLS exchange"),
        ("127.0.0.1", ssl.TLSVersion.TLSv1_3, 0, None, "pqc", "Complete TLS exchange"),
        ("two.example", ssl.TLSVersion.TLSv1_3, 0, None, "pqc", "certificate verify failed"),
        ("two.example", ssl.TLSVersion.TLSv1_3, 0, None, "directory", "VerificationError"),
        ("one.example", ssl.TLSVersion.TLSv1_2, 0, None, "bundle", "protocol version"),
        ("one.example", ssl.TLSVersion.TLSv1_3, 10, 10, "directory", "Complete TLS exchange"),
        ("one.example", ssl.TLSVersion.TLSv1_3, 0, 10, "directory", "certificate verify failed"),
        ("127.0.0.1", ssl.TLSVersion.TLSv1_3, 0, None, "directory", "Complete TLS exchange"),
        ("127.0.0.2", ssl.TLSVersion.TLSv1_3, 0, None, "directory", "VerificationError"),
        ("one.example", ssl.TLSVersion.TLSv1_3, 0, None, "untrusted", "certificate verify failed"),
        ("one.example", ssl.TLSVersion.TLSv1_3, 0, None, "bundle", "NTS-KE ALPN not negotiated"),
    ],
)
def test_nts_tls_checks_identity_and_closes_with_alert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    host: str,
    protocol: ssl.TLSVersion,
    cert_days: int,
    refresh_days: int | None,
    trust: str,
    error: str,
    isolated_worker: bool,
) -> None:
    openssl = pytest.importorskip("OpenSSL", minversion="26.4.0")
    pytest.importorskip("cryptography", minversion="49.0.0")
    x509 = pytest.importorskip("cryptography.x509")
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    hashes = pytest.importorskip("cryptography.hazmat.primitives.hashes")
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")

    if trust == "pqc":
        mldsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")
        if not hasattr(openssl.SSL.Connection, "get_group_name") or ssl.OPENSSL_VERSION_INFO < (3, 5):
            pytest.skip("OpenSSL ML-DSA and hybrid TLS support are required")
        ca_key, leaf_key = mldsa.MLDSA44PrivateKey.generate(), mldsa.MLDSA44PrivateKey.generate()
        algorithm = None
    else:
        ca_key, leaf_key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
        algorithm = hashes.SHA256()
    ca_name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Test CA")])
    leaf_name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "one.example")])
    now = datetime.now(UTC)
    cert_date = now + timedelta(days=cert_days)
    builder = x509.CertificateBuilder().issuer_name(ca_name).not_valid_before(cert_date - timedelta(days=1)).not_valid_after(cert_date + timedelta(days=1))
    ca = (
        builder.subject_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(1)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, algorithm)
    )
    leaf = (
        builder.subject_name(leaf_name)
        .public_key(leaf_key.public_key())
        .serial_number(2)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("one.example"), x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, algorithm)
    )
    ca_path, leaf_path, key_path = tmp_path / "ca.pem", tmp_path / "server.pem", tmp_path / "key.pem"
    ca_pem = ca.public_bytes(serialization.Encoding.PEM)
    ca_dir = tmp_path / "trust"
    ca_dir.mkdir()
    monkeypatch.setenv("SSL_CERT_DIR", str(ca_dir))
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_path))
    if trust in ("bundle", "pqc"):
        ca_path.write_bytes(ca_pem)
    elif trust == "directory":
        name_hash = openssl.crypto.X509.from_cryptography(ca).subject_name_hash()
        (ca_dir / f"{name_hash:08x}.0").write_bytes(ca_pem)
    leaf_path.write_bytes(leaf.public_bytes(serialization.Encoding.PEM) + (ca_pem if trust == "untrusted" else b""))
    key_path.write_bytes(leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    clock = TrustedTime((host,))
    if refresh_days is not None:
        # Establish the trusted UTC that the refresh must use even if the OS clock disagrees.
        trusted = (now + timedelta(days=refresh_days)).timestamp()
        anchor = _nts.monotonic()
        with monkeypatch.context() as startup:
            startup.setattr(_nts, "collect", AsyncMock(return_value=[(trusted, trusted, anchor, anchor)]))
            asyncio.run(clock.synchronize())

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = context.maximum_version = protocol
    context.set_alpn_protocols(["http/1.1" if error == "NTS-KE ALPN not negotiated" else "ntske/1"])
    context.load_cert_chain(leaf_path, key_path)
    with socket.socket() as listener, socket.socket(type=socket.SOCK_DGRAM) as udp, ThreadPoolExecutor(max_workers=1) as pool:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(3.0)
        address = ("127.0.0.1", listener.getsockname()[1])
        udp.bind(("127.0.0.1", 0))
        udp.settimeout(3.0)
        key_response = bytes.fromhex("800100020000 00040002000f 00050004636f6f6b") + struct.pack("!HHH", 7, 2, udp.getsockname()[1]) + bytes.fromhex("80000000")

        def serve() -> bool:
            for attempt in range(1 if trust == "pqc" else 2):
                try:
                    tcp, _ = listener.accept()
                    with tcp:
                        tcp.settimeout(3.0)
                        with context.wrap_socket(tcp, server_side=True) as channel:
                            if channel.recv(4096) != _nts._NTS_KEY_REQUEST:
                                return False
                            channel.sendall(key_response)
                            channel.unwrap().close()
                except OSError:
                    if attempt == 0 and trust != "pqc":
                        continue
                else:
                    return True
            return False

        server = pool.submit(serve)
        if not isolated_worker:
            connect = socket.create_connection
            monkeypatch.setattr(socket, "create_connection", lambda _address, timeout: connect(address, timeout))
            server_time = cert_date.timestamp()
            receive = Mock(side_effect=lambda *_: (server_time, server_time, 0.001, _nts.monotonic()))
            monkeypatch.setattr(_nts, "_receive_response", receive)
            _nts._run_worker(_nts.monotonic() + 5.0, [host], clock.now() if refresh_days is not None else None)
            stdout, stderr = capsys.readouterr()
            assert not stderr
            records = stdout.splitlines()
            if trust != "pqc":
                assert records.pop(0).startswith("0 fallback ")
            if error == "Complete TLS exchange":
                index, outcome, group, cert_key, lower, upper, sent, received = records[0].split()
                assert (index, outcome) == ("0", "pqc-sample" if trust == "pqc" else "sample")
                assert cert_key == ("ML-DSA-44" if trust == "pqc" else "EC")
                if trust == "pqc":
                    assert group.lower() in _nts._PQ_GROUPS
                else:
                    assert (group != "unknown") == hasattr(openssl.SSL.Connection, "get_group_name")
                assert float(lower) <= server_time <= float(upper)
                assert float(sent) <= float(received)
                assert udp.recv(4096)
                receive.assert_called_once()
            else:
                assert records[0].startswith("0 error ") and error in records[0]
                receive.assert_not_called()
            assert server.result(timeout=4.0) is (error == "Complete TLS exchange")
            return

        # Also exercise production process isolation through TLS shutdown.
        worker = tmp_path / "loopback_worker.py"
        worker.write_text(
            dedent(f"""\
            import runpy
            import socket
            from unittest.mock import patch

            connect = socket.create_connection
            def loopback(_address, timeout):
                return connect({address!r}, timeout)

            with patch("socket.create_connection", loopback), patch("cryptography.hazmat.primitives.ciphers.aead.AESSIV", side_effect=ValueError("Complete TLS exchange")):
                runpy.run_path({str(_nts._WORKER)!r}, run_name="__main__")
            """),
            encoding="utf-8",
        )
        monkeypatch.setattr(_nts, "_WORKER", worker)
        with pytest.raises(TrustedTimeError, match="No trusted time quorum"):
            asyncio.run(clock.synchronize())
        assert server.result(timeout=4.0) is (error == "Complete TLS exchange")
    assert error in caplog.text


def test_global_timeout_ends_blocked_worker_and_keeps_other_replies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    worker = tmp_path / "worker.py"
    worker.write_text(
        dedent(f"""\
        import runpy
        import sys
        from threading import Event
        from types import SimpleNamespace
        from unittest.mock import Mock

        run_worker = runpy.run_path({str(_nts._WORKER)!r})["_run_worker"]
        globals_ = run_worker.__globals__
        dns_started = Event()
        tls = SimpleNamespace(Context=Mock(), Error=OSError, TLS_CLIENT_METHOD=0, TLS1_3_VERSION=0, VERIFY_PEER=0)
        verify = SimpleNamespace(VerificationError=ValueError)
        errors = SimpleNamespace(InvalidTag=ValueError, UnsupportedAlgorithm=ValueError)
        modules = {{"OpenSSL.SSL": tls, "cryptography.exceptions": errors, "cryptography.x509.verification": verify}}

        def query(host, *_args):
            if host == "one.example":
                dns_started.set()
                Event().wait(10)
                raise TimeoutError
            if not dns_started.wait(2):
                raise RuntimeError("Requests did not run concurrently")
            if host == "four.example":
                raise ValueError("Invalid NTS authenticator")
            now = globals_["monotonic"]()
            return ({_EPOCH!r} - 1, {_EPOCH!r} + 1, now, now), "X25519MLKEM768", "EC"

        globals_["import_module"] = modules.__getitem__
        globals_["_query"] = query
        run_worker(float(sys.argv[1]), sys.argv[3:])
        """),
        encoding="utf-8",
    )
    monkeypatch.setattr(_nts, "_WORKER", worker)

    with caplog.at_level(logging.INFO, logger="p8472backup"):
        started = _nts.monotonic()
        samples = asyncio.run(_nts.collect(_SOURCES, 1.0))
    assert 0.9 <= _nts.monotonic() - started < 3
    assert [(lower, upper) for lower, upper, _, _ in samples] == [(_EPOCH - 1, _EPOCH + 1)] * 2
    assert sorted(record for record in caplog.record_tuples if record[1] == logging.WARNING) == [
        ("p8472backup", logging.WARNING, "Trusted time source rejected host=four.example reason=ValueError 'Invalid NTS authenticator'"),
        ("p8472backup", logging.WARNING, "Trusted time source timed out host=one.example"),
    ]
    accepted = [message for message in caplog.messages if message.startswith("Trusted time NTS sample host=")]
    assert len(accepted) == 2
    assert all(message.endswith("profile=tls1.3 group=X25519MLKEM768 cert_key=EC") for message in accepted)


def test_cancelling_collection_terminates_the_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = tmp_path / "worker.py"
    worker.write_text("import time\ntime.sleep(10)\n", encoding="utf-8")
    monkeypatch.setattr(_nts, "_WORKER", worker)
    spawn = asyncio.create_subprocess_exec

    async def cancel_collection() -> None:
        started: asyncio.Future[asyncio.subprocess.Process] = asyncio.get_running_loop().create_future()

        async def spawn_worker(*command: str, stdin: int, stdout: int, stderr: int) -> asyncio.subprocess.Process:
            process = await spawn(*command, stdin=stdin, stdout=stdout, stderr=stderr)
            started.set_result(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_worker)
        task = asyncio.create_task(_nts.collect(_SOURCES[:1], 5.0))
        process = await asyncio.wait_for(started, timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert process.returncode == -signal.SIGKILL

    asyncio.run(cancel_collection())


def test_nts_uses_complete_measurements_within_the_round(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    worker = tmp_path / "worker.py"
    records = "\n".join(
        (
            f"0 sample X25519 RSA {_EPOCH - 1} {_EPOCH + 1} 10.0 11.0",
            f"1 sample X25519 RSA {_EPOCH + 1} {_EPOCH - 1} 10.0 11.0",
            f"2 sample X25519 RSA {_EPOCH - 1} {_EPOCH + 1} 10.0 16.0",
            f"3 sample X25519 RSA {_EPOCH - 1} {_EPOCH + 1} 10.0 11.0",
        )
    )
    worker.write_text(f"print({records!r}, end='')\n", encoding="utf-8")
    monkeypatch.setattr(_nts, "_WORKER", worker)
    monkeypatch.setattr(_nts, "monotonic", lambda: 10.0)

    with caplog.at_level(logging.INFO, logger="p8472backup"):
        assert asyncio.run(_nts.collect(_SOURCES, 5.0)) == [(_EPOCH - 1, _EPOCH + 1, 10.0, 11.0)]

    assert caplog.messages[-4].endswith("profile=tls1.3 group=X25519 cert_key=RSA")
    assert caplog.messages[-3:] == [
        "Trusted time source rejected host=two.example reason=invalid NTS measurement interval",
        "Trusted time source rejected host=three.example reason=invalid NTS measurement interval",
        "Trusted time source timed out host=four.example",
    ]


@pytest.mark.parametrize("mode", ("dev", "prod"))
@pytest.mark.parametrize("detail", ("certificate backend unavailable", ""))
def test_nts_worker_failure_reports_once_on_server_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str, detail: str) -> None:
    (tmp_path / "server.toml").touch()
    worker = tmp_path / "worker.py"
    worker.write_text(f"import sys\nprint('worker output')\nsys.stderr.write({detail!r})\nraise SystemExit(2)\n", encoding="utf-8")
    monkeypatch.setattr(_nts, "_WORKER", worker)
    monkeypatch.setattr(Log, "_logger", logging.Logger("test.server.nts"))
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("P8472BACKUP_ENV", mode)

    with pytest.raises(SystemExit) as failure:
        main.main()

    assert failure.value.code == 1
    reason = ascii(detail) if detail else "exit status 2"
    error = f"Server stopped: Trusted time synchronization failed: Trusted time NTS worker failed: {reason}\n"
    stdout, stderr = capsys.readouterr()
    if mode == "prod":
        assert not stdout
        assert stderr == f"<6>Starting server\n<6>Getting trusted time with NTS\n<3>{error}"
    else:
        assert stdout == "INFO Starting server\nINFO Getting trusted time with NTS\n"
        assert stderr == f"ERROR {error}"


def test_server_logs_startup_failure_once_and_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    (tmp_path / "server.toml").touch()
    socket_path = tmp_path / "server.sock"
    monkeypatch.setattr(main, "DEFAULT_SOCKET_PATH", socket_path)
    collect = AsyncMock(return_value=[])
    monkeypatch.setattr(_nts, "collect", collect)
    refresh = AsyncMock()
    monkeypatch.setattr(TrustedTime, "run", refresh)
    monkeypatch.setattr(Log, "configure", lambda: None)
    for _ in range(2):
        caplog.clear()
        with pytest.raises(SystemExit) as failure:
            main.main()
        assert failure.value.code == 1
        assert [record for record in caplog.record_tuples if record[1] >= logging.ERROR] == [("p8472backup", logging.ERROR, "Server stopped: No trusted time quorum (0 agreeing, 5 required)")]
        assert not socket_path.exists()
        assert not hasattr(trusted_time, "server_clock")
    assert collect.await_count == 2
    refresh.assert_not_called()


def test_server_starts_refresh_task_after_synchronization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    (tmp_path / "server.toml").touch()
    clock = Mock(spec=TrustedTime)
    socket_path = tmp_path / "server.sock"
    monkeypatch.setattr(main, "DEFAULT_SOCKET_PATH", socket_path)

    async def synchronize() -> None:
        assert not socket_path.exists()
        assert not hasattr(trusted_time, "server_clock")

    async def run() -> None:
        clock.synchronize.assert_awaited_once_with()
        assert trusted_time.server_clock is clock
        assert socket_path.is_socket()
        task = asyncio.current_task()
        assert task is not None and task.get_name() == "trusted-time"
        raise TrustedTimeError("Trusted time refresh failed")

    clock.synchronize.side_effect = synchronize
    clock.run.side_effect = run
    monkeypatch.setattr(main, "TrustedTime", Mock(return_value=clock))
    monkeypatch.setattr(Log, "configure", lambda: None)
    with caplog.at_level(logging.INFO, logger="p8472backup"), pytest.raises(SystemExit) as failure:
        main.main()
    assert failure.value.code == 1
    message = f"Server started version={main.VERSION} socket={socket_path}"
    assert caplog.record_tuples == [
        ("p8472backup", logging.INFO, "Starting server"),
        ("p8472backup", logging.INFO, message),
        ("p8472backup", logging.ERROR, "Server stopped: Trusted time refresh failed"),
    ]
    clock.run.assert_awaited_once_with()
    clock.close.assert_called_once_with()
    assert not (tmp_path / ".ssh").exists()
    assert not socket_path.exists()
    assert not hasattr(trusted_time, "server_clock")
