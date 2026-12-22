"""Rate-limited JSON HTTP client for venue REST APIs."""

from __future__ import annotations

import asyncio
import random
from typing import Any

import aiohttp
import msgspec
import structlog

from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.venues.ratelimit import TokenBucket

log = structlog.get_logger(__name__)

RETRYABLE_STATUS = frozenset({500, 502, 503, 504})


class HttpClient:
    """Shared session per venue with rate limiting and retries.

    * 429 and 418 responses penalise the limiter and raise ``RateLimitedError``.
    * 5xx responses, timeouts and connection errors retry with backoff.
    * Other 4xx responses raise ``VenueError`` immediately.
    """

    def __init__(
        self,
        venue: str,
        base_url: str,
        *,
        limiter: TokenBucket | None = None,
        timeout_s: float = 10.0,
        max_retries: int = 3,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.venue = venue
        self.base_url = base_url.rstrip("/")
        self.limiter = limiter or TokenBucket(rate=5, capacity=10)
        self.timeout = aiohttp.ClientTimeout(total=timeout_s)
        self.max_retries = max_retries
        self.headers = {"User-Agent": "arbiter/0.1", **(headers or {})}
        self._session: aiohttp.ClientSession | None = None
        self.requests = 0
        self.errors = 0

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self.timeout, headers=self.headers)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        weight: float = 1.0,
    ) -> Any:
        url = path if path.startswith("http") else f"{self.base_url}/{path.lstrip('/')}"
        attempt = 0
        while True:
            await self.limiter.acquire(weight)
            session = await self._get_session()
            self.requests += 1
            try:
                async with session.request(method, url, params=params, json=json_body, headers=headers) as resp:
                    body = await resp.read()
                    if resp.status in (418, 429):
                        retry_after = _retry_after(resp.headers.get("Retry-After"))
                        self.limiter.penalise(retry_after or 30.0)
                        self.errors += 1
                        raise RateLimitedError(self.venue, retry_after)
                    if resp.status in RETRYABLE_STATUS and attempt < self.max_retries:
                        attempt += 1
                        self.errors += 1
                        await asyncio.sleep(_backoff(attempt))
                        continue
                    if resp.status >= 400:
                        self.errors += 1
                        snippet = body[:300].decode(errors="replace")
                        raise VenueError(self.venue, f"HTTP {resp.status} for {url}: {snippet}")
                    return msgspec.json.decode(body) if body else None
            except (aiohttp.ClientError, TimeoutError) as exc:
                self.errors += 1
                if attempt >= self.max_retries:
                    raise VenueError(self.venue, f"{type(exc).__name__} for {url}: {exc}") from exc
                attempt += 1
                await asyncio.sleep(_backoff(attempt))

    async def get_json(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        return await self.request_json("GET", path, params=params, **kw)


def _retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def _backoff(attempt: int) -> float:
    return random.uniform(0, min(30.0, 0.5 * 2**attempt))
