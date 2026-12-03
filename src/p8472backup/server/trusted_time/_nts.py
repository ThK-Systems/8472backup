"""Collect authenticated NTS samples in a child process with a shared deadline."""

# NTS exchange based on Daniele Cangi's Satellite-RF-Observatory, pnt/nts.py
# at commit 8571827fb5d48866565cc81df4fda20c8da4c10e (Apache-2.0, see LICENSE.nts).

import asyncio
import math
import re
import socket
import ssl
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
from typing import cast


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
        pending.remove(index)
        host = sources[index]
        if outcome == b"error":
            Log.warning("Trusted time source rejected host=%s reason=%s", host, value.decode("ascii"))
            continue
        if outcome != b"sample":
            raise ValueError("Invalid trusted time NTS worker record")

        lower, upper, sent, received = map(float, value.split())
        if math.isfinite(lower) and math.isfinite(upper) and lower <= upper and started <= sent <= received <= deadline:
            samples.append((lower, upper, sent, received))
            Log.info("Trusted time NTS sample host=%s lower=%s upper=%s rtt=%.3fs", host, datetime.fromtimestamp(lower, UTC).isoformat(), datetime.fromtimestamp(upper, UTC).isoformat(), received - sent)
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


def _query(host: str, deadline: float, context: object, trust_store: object, verification_time: datetime | None = None) -> Sample:
    """Authenticate one source and return its UTC interval at receipt."""
    tls = import_module("OpenSSL.SSL")
    x509 = import_module("cryptography.x509")
    verification = import_module("cryptography.x509.verification")
    with socket.create_connection((host, 4460), timeout=_remaining(deadline)) as tcp:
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
        connection.do_handshake()
        if connection.get_alpn_proto_negotiated() != _NTS_ALPN:
            raise ValueError("NTS-KE ALPN not negotiated")
        chain = connection.get_peer_cert_chain(as_cryptography=True)
        if not chain:
            raise ValueError("Missing NTS-KE TLS certificate")
        policy = verification.PolicyBuilder().store(trust_store)
        if verification_time is not None:
            policy = policy.time(verification_time)
        policy.build_server_verifier(subject).verify(chain[0], chain[1:])
        validity = (cast(datetime, chain[0].not_valid_before_utc).timestamp(), cast(datetime, chain[0].not_valid_after_utc).timestamp())
        if validity[1] - validity[0] >= _NTP_ERA:
            raise ValueError("TLS certificate validity does not identify a unique NTP era")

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
    return lower, upper, sent, received


def _run_worker(deadline: float, sources: list[str], verification_time: datetime | None = None) -> None:
    """Check all sources with the same certificate verification time during a refresh."""
    tls = import_module("OpenSSL.SSL")
    x509 = import_module("cryptography.x509")
    crypto_errors = import_module("cryptography.exceptions")
    verification = import_module("cryptography.x509.verification")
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
    roots = ssl.create_default_context().get_ca_certs(binary_form=True)
    trust_store = verification.Store([x509.load_der_x509_certificate(root) for root in roots])
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        queries = {pool.submit(_query, source, deadline, context, trust_store, verification_time): index for index, source in enumerate(sources)}
        for query in as_completed(queries):
            index = queries[query]
            try:
                sample = query.result()
            except (OSError, ValueError, tls.Error, verification.VerificationError, crypto_errors.InvalidTag, crypto_errors.UnsupportedAlgorithm) as error:
                print(index, "error", type(error).__name__, ascii(str(error)[:256]), flush=True)
            else:
                print(index, "sample", *sample, flush=True)


if __name__ == "__main__":
    try:
        _run_worker(float(sys.argv[1]), sys.argv[3:], datetime.fromisoformat(sys.argv[2]) if sys.argv[2] else None)
    except ImportError as error:
        raise SystemExit("NTS requires Debian python3-cryptography and python3-openssl") from error
