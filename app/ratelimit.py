"""Process-wide rate limiting for LLM calls, shared by the form, webhook and CSV worker."""

import asyncio
import random
import time


class RateLimiter:
    """Two token buckets: requests/minute and LLM tokens/minute.

    Both start full and refill continuously. acquire() waits until both have room;
    asyncio.Lock is FIFO, so callers are served in arrival order.
    """

    def __init__(self, rpm: int, tpm: int):
        self.rpm, self.tpm = max(rpm, 1), max(tpm, 1)
        self._requests, self._tokens = float(self.rpm), float(self.tpm)
        self._updated = time.monotonic()
        self._paused_until = 0.0
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed, self._updated = now - self._updated, now
        self._requests = min(self.rpm, self._requests + elapsed * self.rpm / 60)
        self._tokens = min(self.tpm, self._tokens + elapsed * self.tpm / 60)

    async def acquire(self, tokens: int) -> float:
        """Reserve one request and `tokens` tokens. Returns seconds spent waiting."""
        tokens = min(tokens, self.tpm)  # a huge request must still be able to run eventually
        started = time.monotonic()
        async with self._lock:
            while True:
                self._refill()
                pause = self._paused_until - time.monotonic()
                if pause <= 0 and self._requests >= 1 and self._tokens >= tokens:
                    self._requests -= 1
                    self._tokens -= tokens
                    return time.monotonic() - started
                wait = max(
                    pause,
                    (1 - self._requests) * 60 / self.rpm,
                    (tokens - self._tokens) * 60 / self.tpm,
                    0.05,
                )
                await asyncio.sleep(wait)

    def pause(self, seconds: float) -> None:
        """The provider said 429: make every caller wait, not just the one that got it."""
        self._paused_until = max(self._paused_until, time.monotonic() + seconds)


def backoff_delay(attempt: int, base: float = 1.0, cap: float = 20.0) -> float:
    """Exponential backoff with full jitter: attempt 1 -> up to 1s, 2 -> up to 2s, 3 -> up to 4s ..."""
    return random.uniform(0, min(cap, base * 2 ** (attempt - 1)))


_limiters: dict[str, RateLimiter] = {}


def limiter_for(model: str, rpm: int, tpm: int) -> RateLimiter:
    """One limiter per model: each model has its own quota at the provider."""
    if model not in _limiters:
        _limiters[model] = RateLimiter(rpm, tpm)
    return _limiters[model]
