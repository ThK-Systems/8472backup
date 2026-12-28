"""Collect authenticated NTS samples in a child process with a shared deadline."""

# NTS exchange based on Daniele Cangi's Satellite-RF-Observatory, pnt/nts.py
# at commit 8571827fb5d48866565cc81df4fda20c8da4c10e (Apache-2.0, see LICENSE.nts).

import asyncio
import math
import re
import socket
import struct
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
from datetime import UTC, datetime
from importlib import import_module
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from secrets import token_bytes
from select import select
from typing import TYPE_CHECKING, cast


if TYPE_CHECKING:
    from OpenSSL.SSL import Connection, Context


type Sample = tuple[float, float, float, float]  # UTC lower and upper bounds at monotonic receipt, then monotonic send and receipt.
type Address = tuple[str, int] | tuple[str, int, int, int]

DRIFT_PER_SECOND = 0.001  # Provisional allowance pending review on the server hardware.
MAX_INTERVAL_WIDTH = 3.0
_WORKER = Path(__file__).resolve()
_MONOTONIC = getattr(time, "CLOCK_MONOTONIC_RAW", time.CLOCK_MONOTONIC)
_FIELD = struct.Struct("!HH")
_NTP_TIMESTAMP = struct.Struct("!II")
_NTP_ERA = 2**32
_NTP_EPOCH = 2_208_988_800
_NTP_HEADER_SIZE = 48
_NTS_KE_LIMIT = 65_536
_NTS_ALPN = b"ntske/1"
_NTS_EXPORTER = b"EXPORTER-network-time-security"
_NTS_KEY_REQUEST = bytes.fromhex("800100020000 00040002000f 80000000")  # NTPv4, AEAD_AES_SIV_CMAC_256, End of Message.
_UNIQUE_ID = 0x0104
_COOKIE = 0x0204
_PLACEHOLDER = 0x0304
_AUTHENTICATOR = 0x0404
_PQ_GROUPS = frozenset({"x25519mlkem768", "secp256r1mlkem768", "secp384r1mlkem1024"})
_MLDSA_KEYS = {"2.16.840.1.101.3.4.3.17": "ML-DSA-44", "2.16.840.1.101.3.4.3.18": "ML-DSA-65", "2.16.840.1.101.3.4.3.19": "ML-DSA-87"}
_CERT_KEY_NAMES = {
    **_MLDSA_KEYS,
    "1.2.840.10045.2.1": "EC",
    "1.2.840.113549.1.1.1": "RSA",
    "1.2.840.113549.1.1.10": "RSA-PSS",
    "1.3.101.112": "Ed25519",
    "1.3.101.113": "Ed448",
}


class _PqcUnavailableError(Exception):
    """The source did not establish a connection under the PQC profile."""


def monotonic() -> float:
    return time.clock_gettime(_MONOTONIC)


def source_host(source: str) -> str:
    host = source.lower().removesuffix(".")
    if host.isascii() and "%" not in host:
        try:
            address = ip_address(host)
        except ValueError:
            if len(host) <= 253 and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")):
                return host
        else:
            return str(address.ipv4_mapped or address) if isinstance(address, IPv6Address) else str(address)
    raise ValueError("Trusted time sources must be NTS hostnames or IP addresses")


async def collect(sources: tuple[str, ...], timeout: float, verification_time: datetime | None = None) -> list[Sample]:
    """Collect NTS samples using the existing trusted UTC for refresh certificates."""
    from p8472backup.common.log import Log

    Log.info("Getting trusted time with NTS")
    started = monotonic()
    deadline = started + timeout
    command = (sys.executable, "-I", str(_WORKER), str(deadline), verification_time.isoformat() if verification_time is not None else "", *sources)
    worker = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    reply = asyncio.create_task(worker.communicate())
    try:
        completed, _ = await asyncio.wait((reply,), timeout=max(0.0, deadline - monotonic()))
    finally:
        # A socket timeout cannot interrupt DNS. Kill the worker while preserving pipe output.
        if worker.returncode is None:
            with suppress(ProcessLookupError):
                worker.kill()
        try:
            output, errors = await asyncio.shield(reply)
        except asyncio.CancelledError:
            await reply
            raise
    if completed and worker.returncode:
        details = errors.decode(errors="replace").splitlines()
        reason = ascii(details[-1][:256]) if details else f"exit status {worker.returncode}"
        raise OSError(f"Trusted time NTS worker failed: {reason}")

    pending = set(range(len(sources)))
    samples: list[Sample] = []
    for line in output.splitlines(keepends=True):
        if not line.endswith(b"\n"):
            break
        index_bytes, outcome, value = line.rstrip(b"\n").split(b" ", maxsplit=2)
        index = int(index_bytes)
        host = sources[index]
        if outcome == b"fallback":
            Log.info("Trusted time NTS fallback host=%s reason=%s", host, value.decode("ascii"))
            continue
        pending.remove(index)
        if outcome == b"error":
            Log.warning("Trusted time source rejected host=%s reason=%s", host, value.decode("ascii"))
            continue
        if outcome not in (b"sample", b"pqc-sample"):
            raise ValueError("Invalid trusted time NTS worker record")

        group, cert_key, interval = value.split(maxsplit=2)
        lower, upper, sent, received = map(float, interval.split())
        if math.isfinite(lower) and math.isfinite(upper) and lower <= upper and started <= sent <= received <= deadline:
            samples.append((lower, upper, sent, received))
            Log.info(
                "Trusted time NTS sample host=%s lower=%s upper=%s rtt=%.3fs profile=%s group=%s cert_key=%s",
                host,
                datetime.fromtimestamp(lower, UTC).isoformat(),
                datetime.fromtimestamp(upper, UTC).isoformat(),
                received - sent,
                "pqc" if outcome == b"pqc-sample" else "tls1.3",
                group.decode("ascii"),
                cert_key.decode("ascii"),
            )
        else:
            Log.warning("Trusted time source rejected host=%s reason=invalid NTS measurement interval", host)
    for index in sorted(pending):
        Log.warning("Trusted time source timed out host=%s", sources[index])
    return samples


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("Trusted time deadline expired")
    return remaining


def _read_key_response(receive: Callable[[int], bytes]) -> tuple[str | None, int, bytes]:
    data = bytearray()
    records: dict[int, bytes] = {}
    cookie = b""
    offset = 0
    while chunk := receive(4096):
        data.extend(chunk)
        if len(data) > _NTS_KE_LIMIT:
            raise ValueError("NTS-KE response exceeds 64 KiB")
        while offset + _FIELD.size <= len(data):
            record, size = _FIELD.unpack_from(data, offset)
            end = offset + _FIELD.size + size
            if end > len(data):
                break
            value = bytes(data[offset + _FIELD.size : end])
            offset = end
            kind = record & 0x7FFF
            if kind == 0:
                if record != 0x8000 or value or offset != len(data):
                    raise ValueError("Invalid NTS-KE End of Message")
                if records.get(1) != b"\x00\x00" or records.get(4) != b"\x00\x0f" or not cookie:
                    raise ValueError("NTS-KE did not negotiate NTPv4 and AES-SIV with a cookie")
                host = source_host(records[6].decode("ascii")) if 6 in records else None
                port = records.get(7, b"\x00\x7b")
                if len(port) != 2 or not (number := int.from_bytes(port, "big")):
                    raise ValueError("Invalid negotiated NTP port")
                return host, number, cookie
            if kind in (2, 3):
                raise ValueError("NTS-KE server reported an error or warning")
            if kind == 5:
                if not value:
                    raise ValueError("Empty NTS cookie")
                if not cookie:
                    cookie = value
            elif kind in (1, 4, 6, 7):
                if kind in records or (kind == 1 and record != 0x8001):
                    raise ValueError("Invalid NTS-KE negotiation record")
                records[kind] = value
            elif record & 0x8000:
                raise ValueError("Unknown critical NTS-KE record")
    raise ValueError("NTS-KE closed before End of Message")


def _extension(kind: int, data: bytes) -> bytes:
    return _FIELD.pack(kind, len(data) + _FIELD.size) + data


def _extensions(data: bytes, offset: int = 0) -> Iterator[tuple[int, bytes, int]]:
    while offset < len(data):
        if offset + _FIELD.size > len(data):
            raise ValueError("Truncated NTP extension")
        kind, size = _FIELD.unpack_from(data, offset)
        if size < _FIELD.size or size % 4 or offset + size > len(data):
            raise ValueError("Invalid NTP extension length")
        yield kind, data[offset + _FIELD.size : offset + size], offset
        offset += size


def _request(cookie: bytes, key: bytes) -> tuple[bytes, bytes, bytes]:
    aead = import_module("cryptography.hazmat.primitives.ciphers.aead")
    uid, origin, nonce = token_bytes(32), token_bytes(8), token_bytes(16)
    cookie += bytes(max(12, (len(cookie) + 3) // 4 * 4) - len(cookie))
    prefix = b"\x23" + bytes(39) + origin + _extension(_UNIQUE_ID, uid) + _extension(_COOKIE, cookie)
    tag = cast(bytes, aead.AESSIV(key).encrypt(b"", [prefix, nonce]))
    return prefix + _extension(_AUTHENTICATOR, _FIELD.pack(len(nonce), len(tag)) + nonce + tag), uid, origin


def _timestamp(data: bytes, offset: int, era_hint: float) -> float:
    seconds, fraction = cast(tuple[int, int], _NTP_TIMESTAMP.unpack_from(data, offset))
    if not seconds and not fraction:
        raise ValueError("Missing NTP timestamp")
    timestamp = seconds - _NTP_EPOCH + fraction / _NTP_ERA
    return timestamp + round((era_hint - timestamp) / _NTP_ERA) * _NTP_ERA


def _response(packet: bytes, key: bytes, uid: bytes, origin: bytes, validity: tuple[float, float]) -> tuple[float, float, float]:
    """Authenticate the reply and read timestamps from a synchronized NTPv4 server."""
    aead = import_module("cryptography.hazmat.primitives.ciphers.aead")
    if len(packet) < _NTP_HEADER_SIZE:
        raise ValueError("Short NTP response")
    fields = tuple(_extensions(packet, _NTP_HEADER_SIZE))
    identifiers = [body for kind, body, _ in fields if kind == _UNIQUE_ID]
    authenticators = [(body, position) for kind, body, position in fields if kind == _AUTHENTICATOR]
    if identifiers != [uid] or len(authenticators) != 1 or fields[-1][0] != _AUTHENTICATOR:
        raise ValueError("Missing NTS authenticator or wrong request identifier")
    if any(kind in (_COOKIE, _PLACEHOLDER) for kind, _, _ in fields):
        raise ValueError("Unexpected unencrypted NTS cookie or placeholder")
    body, position = authenticators[0]
    if len(body) < _FIELD.size:
        raise ValueError("Short NTS authenticator")
    nonce_size, ciphertext_size = _FIELD.unpack_from(body)
    nonce_end = _FIELD.size + nonce_size
    ciphertext_start = (nonce_end + 3) // 4 * 4
    end = ciphertext_start + ciphertext_size
    if nonce_size == 0 or ciphertext_size < 16 or end > len(body) or any(body[nonce_end:ciphertext_start]) or any(body[end:]):
        raise ValueError("Invalid NTS authenticator size or padding")
    plaintext = cast(bytes, aead.AESSIV(key).decrypt(body[ciphertext_start:end], [packet[:position], body[_FIELD.size : nonce_end]]))
    encrypted = tuple(_extensions(plaintext))
    cookies = [value for kind, value, _ in encrypted if kind == _COOKIE]
    if len(cookies) != 1 or not cookies[0] or any(kind in (_UNIQUE_ID, _PLACEHOLDER, _AUTHENTICATOR) for kind, _, _ in encrypted):
        raise ValueError("Invalid authenticated NTS response fields")
    leap_indicator = packet[0] >> 6  # 1 and 2 announce a leap second. Only 3 means unsynchronized.
    version_and_mode = packet[0] & 0x3F
    if packet[24:32] != origin or version_and_mode != 0x24 or leap_indicator == 3 or not 1 <= packet[1] <= 15:
        raise ValueError("Wrong NTP origin, version, mode, leap state or stratum")

    earliest, latest = validity
    era_hint = (earliest + latest) / 2  # The authenticated leaf certificate gives the date range needed to unfold the NTP era.
    server_receive, server_transmit = (_timestamp(packet, offset, era_hint) for offset in (32, 40))
    if not earliest <= server_receive <= server_transmit <= latest:
        raise ValueError("NTP timestamps are inconsistent with the TLS certificate")
    root_delay = int.from_bytes(packet[4:8], "big", signed=True) / 65_536
    root_dispersion = int.from_bytes(packet[8:12], "big") / 65_536
    uncertainty = max(root_delay, 0.0) / 2 + root_dispersion + 0.001
    return server_receive, server_transmit, uncertainty


def _receive_response(udp: socket.socket, deadline: float, key: bytes, uid: bytes, origin: bytes, validity: tuple[float, float]) -> tuple[float, float, float, float]:
    """Wait for a valid reply to the outstanding request within its original deadline."""
    crypto_errors = import_module("cryptography.exceptions")
    while True:
        udp.settimeout(_remaining(deadline))
        packet = udp.recv(65_536)
        received = monotonic()
        try:
            server_receive, server_transmit, uncertainty = _response(packet, key, uid, origin, validity)
        except ValueError, crypto_errors.InvalidTag:
            continue
        return server_receive, server_transmit, uncertainty, received


def _pqc_handshake(connection: Connection, tcp: socket.socket, host: str, deadline: float) -> None:
    """Authenticate the peer and require a hybrid key exchange before using TLS."""
    tls = import_module("OpenSSL.SSL")
    # OpenSSL validates the name in the TLS handshake. PyCA 49's separate path
    # verifier accepts classical certificate keys but rejects ML-DSA keys.
    lib = tls._lib
    params = lib.SSL_get0_param(connection._ssl)
    if params == tls._ffi.NULL:
        raise _PqcUnavailableError("TLS hostname validation parameters are unavailable")
    try:
        ip = ip_address(host)
    except ValueError:
        name = host.encode("ascii")
        lib.X509_VERIFY_PARAM_set_hostflags(params, lib.X509_CHECK_FLAG_NEVER_CHECK_SUBJECT | lib.X509_CHECK_FLAG_NO_PARTIAL_WILDCARDS)
        configured = lib.X509_VERIFY_PARAM_set1_host(params, name, len(name))
    else:
        configured = lib.X509_VERIFY_PARAM_set1_ip(params, ip.packed, len(ip.packed))
    if configured != 1:
        raise _PqcUnavailableError("TLS hostname validation could not be configured")

    tcp.setblocking(False)
    try:
        while True:
            _remaining(deadline)
            try:
                connection.do_handshake()
                break
            except tls.WantReadError:
                select([tcp], [], [], _remaining(deadline))
            except tls.WantWriteError:
                select([], [tcp], [], _remaining(deadline))
    except tls.Error as error:
        if lib.SSL_get_verify_result(connection._ssl) != lib.X509_V_OK:
            raise
        raise _PqcUnavailableError("server did not complete the ML-DSA handshake") from error
    except TimeoutError as error:
        raise _PqcUnavailableError("PQC handshake timed out") from error
    tcp.setblocking(True)
    if (connection.get_group_name() or "").lower() not in _PQ_GROUPS:
        raise _PqcUnavailableError("TLS did not negotiate a hybrid ML-KEM group")


def _query(host: str, deadline: float, context: Context, verification_time: datetime | None = None, *, require_pqc: bool = False) -> tuple[Sample, str, str]:
    """Authenticate one source and return its UTC interval and TLS details."""
    tls = import_module("OpenSSL.SSL")
    x509 = import_module("cryptography.x509")
    verification = import_module("cryptography.x509.verification")
    handshake_deadline = min(deadline, monotonic() + 1.0) if require_pqc else deadline
    with socket.create_connection((host, 4460), timeout=_remaining(handshake_deadline)) as tcp:
        # The parent terminates the worker at the shared deadline, including blocked DNS and TLS.
        tcp.setblocking(True)
        connection = tls.Connection(context, tcp)
        connection.set_connect_state()
        try:
            ip = ip_address(host)
        except ValueError:
            subject = x509.DNSName(host)
            connection.set_tlsext_host_name(host.encode("ascii"))
        else:
            subject = x509.IPAddress(ip)
        if require_pqc:
            _pqc_handshake(connection, tcp, host, handshake_deadline)
        else:
            connection.do_handshake()
        if connection.get_alpn_proto_negotiated() != _NTS_ALPN:
            raise ValueError("NTS-KE ALPN not negotiated")
        # VERIFY_PEER has validated the chain against OpenSSL's trust store.
        chain = connection.get_verified_chain(as_cryptography=True)
        if not chain:
            raise ValueError("Missing verified NTS-KE TLS certificate chain")
        if require_pqc:
            if any(cert.public_key_algorithm_oid.dotted_string not in _MLDSA_KEYS for cert in chain) or any(cert.signature_algorithm_oid.dotted_string not in _MLDSA_KEYS for cert in chain[:-1]):
                raise _PqcUnavailableError("verified certificate path does not use ML-DSA")
        else:
            policy = verification.PolicyBuilder().store(verification.Store([chain[-1]]))
            if verification_time is not None:
                policy = policy.time(verification_time)
            policy.build_server_verifier(subject).verify(chain[0], chain[1:-1])
        validity = (cast(datetime, chain[0].not_valid_before_utc).timestamp(), cast(datetime, chain[0].not_valid_after_utc).timestamp())
        if validity[1] - validity[0] >= _NTP_ERA:
            raise ValueError("TLS certificate validity does not identify a unique NTP era")
        group = getattr(connection, "get_group_name", lambda: None)() or "unknown"
        cert_key_oid = chain[0].public_key_algorithm_oid.dotted_string
        cert_key = _CERT_KEY_NAMES.get(cert_key_oid, cert_key_oid)

        connection.sendall(_NTS_KEY_REQUEST)
        ntp_host, port, cookie = _read_key_response(connection.recv)
        c2s = connection.export_keying_material(_NTS_EXPORTER, 32, b"\x00\x00\x00\x0f\x00")
        s2c = connection.export_keying_material(_NTS_EXPORTER, 32, b"\x00\x00\x00\x0f\x01")
        if not connection.shutdown():
            try:
                trailing = connection.recv(1)
            except tls.ZeroReturnError:
                pass  # The server sent its TLS close_notify.
            else:
                if trailing:
                    raise ValueError("NTS-KE data after End of Message")
                raise ValueError("Missing NTS-KE TLS close_notify")
        peer = cast(Address, tcp.getpeername())
        family = tcp.family

    if ntp_host is None:
        address: Address = (peer[0], port) if len(peer) == 2 else (peer[0], port, peer[2], peer[3])
    else:
        family, _, _, _, resolved = socket.getaddrinfo(ntp_host, port, type=socket.SOCK_DGRAM)[0]
        address = cast(Address, resolved)

    request, uid, origin = _request(cookie, c2s)
    with socket.socket(family, socket.SOCK_DGRAM) as udp:
        udp.settimeout(_remaining(deadline))
        udp.connect(address)
        sent = monotonic()
        udp.send(request)
        server_receive, server_transmit, uncertainty, received = _receive_response(udp, deadline, s2c, uid, origin, validity)
    lower = server_transmit - uncertainty
    upper = server_receive + (received - sent) * (1 + DRIFT_PER_SECOND) + uncertainty
    if lower > upper:
        raise ValueError("Inconsistent authenticated NTP measurement interval")
    if upper - lower > MAX_INTERVAL_WIDTH:
        raise ValueError("Authenticated NTP measurement interval is too wide")
    return (lower, upper, sent, received), group, cert_key


def _tls_context(verification_time: datetime | None) -> Context:
    tls = import_module("OpenSSL.SSL")
    context = tls.Context(tls.TLS_CLIENT_METHOD)
    context.set_min_proto_version(tls.TLS1_3_VERSION)
    context.set_verify(tls.VERIFY_PEER)
    context.set_default_verify_paths()
    if verification_time is not None:
        store = context.get_cert_store()
        if store is None:
            raise RuntimeError("NTS-KE TLS context has no certificate store")
        store.set_time(verification_time)
    context.set_alpn_protos([_NTS_ALPN])
    return cast("Context", context)


def _run_worker(deadline: float, sources: list[str], verification_time: datetime | None = None) -> None:
    """Check all sources with the same certificate verification time during a refresh."""
    tls = import_module("OpenSSL.SSL")
    crypto_errors = import_module("cryptography.exceptions")
    verification = import_module("cryptography.x509.verification")
    context = _tls_context(verification_time)
    pqc_context = None
    # pyOpenSSL exposes the negotiated group but has no public signature-list setter.
    set_signatures = getattr(getattr(tls, "_lib", None), "SSL_CTX_set1_sigalgs_list", None)
    if set_signatures is not None and hasattr(tls.Connection, "get_group_name"):
        candidate = _tls_context(verification_time)
        if set_signatures(candidate._context, b"mldsa44:mldsa65:mldsa87") == 1:
            pqc_context = candidate

    def query(index: int, source: str) -> tuple[str, Sample, str, str]:
        if pqc_context is not None:
            try:
                return "pqc-sample", *_query(source, deadline, pqc_context, verification_time, require_pqc=True)
            except _PqcUnavailableError as error:
                reason = str(error)
        else:
            reason = "local TLS backend cannot attempt the PQC profile"
        print(index, "fallback", ascii(reason), flush=True)
        return "sample", *_query(source, deadline, context, verification_time)

    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        queries = {pool.submit(query, index, source): index for index, source in enumerate(sources)}
        for future in as_completed(queries):
            index = queries[future]
            try:
                profile, sample, group, cert_key = future.result()
            except (OSError, ValueError, tls.Error, verification.VerificationError, crypto_errors.InvalidTag, crypto_errors.UnsupportedAlgorithm) as error:
                print(index, "error", type(error).__name__, ascii(str(error)[:256]), flush=True)
            else:
                print(index, profile, group, cert_key, *sample, flush=True)


if __name__ == "__main__":
    try:
        _run_worker(float(sys.argv[1]), sys.argv[3:], datetime.fromisoformat(sys.argv[2]) if sys.argv[2] else None)
    except ImportError as error:
        raise SystemExit("NTS requires cryptography and pyOpenSSL") from error
