"""Maintain the server's trusted UTC reference."""

import asyncio
import math
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from statistics import median
from threading import Lock

from p8472backup.common.log import Log
from p8472backup.server.metrics import current_metrics
from p8472backup.server.trusted_time import _nts


DEFAULT_SOURCES = (
    "ptbtime1.ptb.de",
    "bevtime1.metrologie.at",
    "nts.netnod.se",
    "any.time.nl",
    "time.cloudflare.com",
    "a.st1.ntp.br",
    "ntp3.rdem-systems.com",
    "time.dfm.dk",
    "ntp0.fau.de",
)
DEFAULT_REFRESH_INTERVAL = 3600.0
_SYNC_TIMEOUT = 5.0
_MAX_CORRECTION = 10.0
_SUSPEND_TOLERANCE = 1.0
_CHECK_INTERVAL = 1.0


class TrustedTimeError(RuntimeError):
    """The server cannot establish or use its trusted UTC clock."""


class TrustedTime:
    """Establish a UTC reference and refresh it in the server's event loop."""

    def __init__(self, sources: Sequence[str] = DEFAULT_SOURCES, *, refresh_interval: float = DEFAULT_REFRESH_INTERVAL) -> None:
        self._sources = self.validate_sources(sources)
        if not math.isfinite(refresh_interval) or refresh_interval <= 0:
            raise ValueError("Trusted time refresh interval must be finite and positive")

        self._quorum = len(self._sources) // 2 + 1
        self._refresh_interval = refresh_interval
        self._lock = Lock()
        self._failure: str | None = None
        self._reference: tuple[float, float, float, float] | None = None
        try:
            self._boot_offset = _boot_offset()
        except OSError as error:
            raise TrustedTimeError(f"Cannot establish trusted time: {error}") from error

    @staticmethod
    def validate_sources(sources: Sequence[str]) -> tuple[str, ...]:
        """Normalize NTS hosts and reject an empty list or duplicates."""
        hosts = tuple(_nts.source_host(source) for source in sources)
        if not hosts:
            raise ValueError("At least one trusted time source is required")
        if len(set(hosts)) != len(hosts):
            raise ValueError("Duplicate trusted time source host")
        return hosts

    def now(self) -> datetime:
        """Return the current UTC estimate or raise if the clock is invalid."""
        with self._lock:
            return self._reading()[0]

    def bounds(self) -> tuple[datetime, datetime]:
        """Return provisional UTC bounds for commit and expiry decisions."""
        with self._lock:
            _, lower, upper = self._reading()
        return lower, upper

    async def synchronize(self) -> None:
        """Measure and install a UTC reference, or invalidate the clock on failure."""
        try:
            with self._lock:
                self._require_open()
                verification_time = self._reading()[0] if self._reference is not None else None
            started = _nts.monotonic()
            samples = await _nts.collect(self._sources, _SYNC_TIMEOUT, verification_time)
            Log.info("Trusted time NTS round samples=%d/%d quorum=%d elapsed=%.3fs timeout=%gs spread=%gs", len(samples), len(self._sources), self._quorum, _nts.monotonic() - started, _SYNC_TIMEOUT, _nts.MAX_INTERVAL_WIDTH)
            anchor = max((received for _, _, _, received in samples), default=0.0)
            estimate, lower, upper, agreeing = _select_reference(samples, anchor, self._quorum)

            with self._lock:
                self._require_open()
                if self._reference is not None:
                    previous_anchor, previous_estimate, _, _ = self._reference
                    self._elapsed(previous_anchor)
                    predicted = previous_estimate + (anchor - previous_anchor)
                    correction = estimate - predicted
                    if abs(correction) > _MAX_CORRECTION:
                        raise self._invalidate(f"Trusted time correction {correction:+.3f}s exceeds the {_MAX_CORRECTION:g}s limit")
                self._reference = anchor, estimate, lower, upper
                synchronized_at, _, _ = self._reading()
        except Exception as error:
            with self._lock:
                reason = str(error) if isinstance(error, TrustedTimeError) else f"Trusted time synchronization failed: {error}"
                raise self._invalidate(reason) from error
        if (metrics := current_metrics.get()) is not None:
            metrics.last_sync.set(synchronized_at.timestamp())
            metrics.agreeing_sources.set(agreeing)
        if agreeing < len(self._sources):
            Log.warning("Trusted time synchronized with %d of %d sources agreeing", agreeing, len(self._sources))
        else:
            Log.info("Trusted time synchronized sources=%d now=%s timezone=UTC", agreeing, synchronized_at.isoformat(timespec="seconds"))

    async def run(self) -> None:
        """Refresh an initialized clock until failure or task cancellation."""
        try:
            while True:
                with self._lock:
                    anchor, _, _, _ = self._current_reference()
                    delay = self._refresh_interval - self._elapsed(anchor)
                if delay > 0:
                    await asyncio.sleep(min(delay, _CHECK_INTERVAL))
                else:
                    await self.synchronize()
        finally:
            self.close()

    def close(self) -> None:
        """Invalidate the clock when the server stops."""
        with self._lock:
            if self._failure is None:
                self._failure = "Trusted time is closed"

    def _require_open(self) -> None:
        if self._failure is not None:
            raise TrustedTimeError(self._failure)

    def _current_reference(self) -> tuple[float, float, float, float]:
        self._require_open()
        if self._reference is None:
            raise TrustedTimeError("Trusted time is not synchronized")
        return self._reference

    def _elapsed(self, anchor: float) -> float:
        """Check the reference under the clock lock and return its age."""
        try:
            lower, upper = _boot_offset()
            elapsed = _nts.monotonic() - anchor
        except OSError as error:
            raise self._invalidate(f"Cannot read monotonic clocks: {error}") from error
        initial_lower, initial_upper = self._boot_offset
        if max(upper - initial_lower, initial_upper - lower) > _SUSPEND_TOLERANCE:
            raise self._invalidate("System suspend invalidated trusted time")
        # The previous and current rounds may both use their full network budget.
        if elapsed < 0 or elapsed >= self._refresh_interval + 2 * _SYNC_TIMEOUT + _CHECK_INTERVAL:
            raise self._invalidate("Trusted time reference expired")
        return elapsed

    def _reading(self) -> tuple[datetime, datetime, datetime]:
        anchor, estimate, lower, upper = self._current_reference()
        elapsed = self._elapsed(anchor)
        margin = _SUSPEND_TOLERANCE + elapsed * _nts.DRIFT_PER_SECOND
        try:
            return (
                datetime.fromtimestamp(estimate + elapsed, UTC),
                datetime.fromtimestamp(lower + elapsed - margin, UTC),
                datetime.fromtimestamp(upper + elapsed + margin, UTC),
            )
        except (OverflowError, OSError, ValueError) as error:
            raise self._invalidate("Trusted time is outside the supported UTC range") from error

    def _invalidate(self, reason: str) -> TrustedTimeError:
        if self._failure is None:
            self._failure = reason
        return TrustedTimeError(self._failure)


def _boot_offset() -> tuple[float, float]:
    """Bound BOOTTIME minus MONOTONIC, including suspend time in the read window."""
    for _ in range(3):
        before = time.clock_gettime(time.CLOCK_BOOTTIME)
        monotonic = time.monotonic()
        after = time.clock_gettime(time.CLOCK_BOOTTIME)
        # Two readings, at startup and now, share the suspend tolerance.
        if after - before <= _SUSPEND_TOLERANCE / 2:
            return before - monotonic, after - monotonic
    raise OSError("Could not measure boot offset reliably")


def _select_reference(samples: Sequence[_nts.Sample], anchor: float, quorum: int) -> tuple[float, float, float, int]:
    """Choose the largest unambiguous quorum whose intervals overlap and fit the allowed spread."""
    intervals: list[tuple[float, float]] = []
    for lower, upper, _, received in samples:
        elapsed = anchor - received
        aligned_lower = lower + elapsed * (1 - _nts.DRIFT_PER_SECOND)
        aligned_upper = upper + elapsed * (1 + _nts.DRIFT_PER_SECOND)
        intervals.append((aligned_lower, aligned_upper))

    # A group's earliest lower bound starts its window. Its latest lower bound is the first point of overlap.
    groups: set[tuple[tuple[float, float], ...]] = set()
    for window_start, _ in intervals:
        window = [(lower, upper) for lower, upper in intervals if window_start <= lower and upper - window_start <= _nts.MAX_INTERVAL_WIDTH]
        for overlap, _ in window:
            groups.add(tuple((lower, upper) for lower, upper in window if lower <= overlap <= upper))
    agreeing = max(map(len, groups), default=0)
    if agreeing < quorum:
        raise TrustedTimeError(f"No trusted time quorum ({agreeing} agreeing, {quorum} required)")
    largest = [group for group in groups if len(group) == agreeing]
    if len(largest) != 1:
        raise TrustedTimeError("Ambiguous trusted time quorum")
    group_intervals = largest[0]
    # Use the full span so the interval of an accurate source in the majority remains covered.
    lower = min(start for start, _ in group_intervals)
    upper = max(end for _, end in group_intervals)
    estimate = median(start + (end - start) / 2 for start, end in group_intervals)
    return estimate, lower, upper, agreeing
