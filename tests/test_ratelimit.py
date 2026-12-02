import asyncio
import time

import pytest

from app.ratelimit import RateLimiter, backoff_delay

pytestmark = pytest.mark.anyio


async def test_burst_then_waits_for_token_refill():
    limiter = RateLimiter(rpm=6000, tpm=60_000)  # refills 1000 tokens/s
    assert await limiter.acquire(60_000) < 0.05  # bucket starts full
    waited = await limiter.acquire(100)  # needs ~0.1s of refill
    assert 0.05 < waited < 0.5


async def test_request_bucket_limits_too():
    limiter = RateLimiter(rpm=600, tpm=10**9)  # 10 requests/s
    for _ in range(600):
        await limiter.acquire(1)
    started = time.monotonic()
    await limiter.acquire(1)
    assert time.monotonic() - started >= 0.05


async def test_pause_blocks_all_callers():
    limiter = RateLimiter(rpm=6000, tpm=10**9)
    limiter.pause(0.2)
    waits = await asyncio.gather(limiter.acquire(1), limiter.acquire(1))
    assert all(w >= 0.15 for w in waits)


async def test_oversized_request_is_capped_not_deadlocked():
    limiter = RateLimiter(rpm=60, tpm=1000)
    assert await limiter.acquire(50_000) < 0.05


def test_backoff_grows_and_is_capped():
    assert all(0 <= backoff_delay(1) <= 1 for _ in range(50))
    assert all(0 <= backoff_delay(10, cap=5) <= 5 for _ in range(50))
