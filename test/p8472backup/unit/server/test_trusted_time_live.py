"""Opt-in checks of the production NTS worker against public time services."""

import asyncio
import os

import pytest

from p8472backup.server.trusted_time import DEFAULT_SOURCES, TrustedTime, _nts


pytestmark = pytest.mark.skipif(os.getenv("P8472BACKUP_TEST_LIVE_NTS") != "1", reason="Live NTS verification requires explicit opt-in and network access")


@pytest.mark.parametrize("source", DEFAULT_SOURCES)
def test_default_nts_source_authenticates(source: str) -> None:
    assert len(asyncio.run(_nts.collect((source,), 5.0))) == 1


def test_trusted_time_synchronizes_with_default_nts_quorum() -> None:
    clock = TrustedTime()
    try:
        asyncio.run(clock.synchronize())
        lower, upper = clock.bounds()
        assert lower <= clock.now() <= upper
    finally:
        clock.close()
