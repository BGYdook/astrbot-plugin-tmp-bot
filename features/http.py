"""Shared, bounded HTTP transport for the plugin's existing API callers."""

import asyncio
import json
import math
import socket
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import aiohttp

from .shared import read_response_bytes


class BufferedResponse:
    """Keep the response API used by handlers after releasing the connection."""

    def __init__(self, response, body: bytes):
        self.status = response.status
        self.headers = response.headers
        self.content_type = response.content_type
        self.content_length = len(body)
        self.request_info = response.request_info
        self.history = response.history
        self._body = body
        self.content = self

    async def read(self) -> bytes:
        return self._body

    async def json(self):
        return json.loads(self._body.decode('utf-8-sig'))

    async def iter_chunked(self, size: int):
        for start in range(0, len(self._body), size):
            yield self._body[start:start + size]

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                self.request_info, self.history, status=self.status,
                message='HTTP request failed', headers=self.headers,
            )


class HttpClient:
    def __init__(self, timeout_seconds: int, max_retries: int = 2, retry_backoff_seconds: float = 0.25):
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        connector = aiohttp.TCPConnector(family=socket.AF_INET, limit=100, limit_per_host=20)
        self._session = aiohttp.ClientSession(
            headers={'User-Agent': 'astrBot-TMP-Plugin/v2.0.1'},
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            connector=connector,
            trust_env=True,
        )

    @property
    def closed(self) -> bool:
        return self._session.closed

    async def close(self):
        await self._session.close()

    def get(self, url: str, **kwargs):
        return self.request('GET', url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.request('POST', url, **kwargs)

    def _retry_delay(self, retry_after: str | None, attempt: int) -> float:
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    date = parsedate_to_datetime(retry_after)
                    if date.tzinfo is None:
                        date = date.replace(tzinfo=timezone.utc)
                    delay = (date - datetime.now(timezone.utc)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    delay = float('nan')
            if math.isfinite(delay):
                return min(30.0, max(0.0, delay))
        return min(30.0, self.retry_backoff_seconds * (2 ** attempt))

    @asynccontextmanager
    async def request(self, method: str, url: str, **kwargs):
        method = method.upper()
        attempts = self.max_retries + 1 if method in {'GET', 'HEAD'} else 1
        max_bytes = kwargs.pop('max_bytes', 12 * 1024 * 1024 if method == 'POST' else 8 * 1024 * 1024)
        kwargs.setdefault('allow_redirects', False)
        for attempt in range(attempts):
            try:
                async with self._session.request(method, url, **kwargs) as response:
                    body = await read_response_bytes(response, max_bytes)
                    buffered = BufferedResponse(response, body)
                    retryable = response.status == 429 or response.status >= 500
                    retry_after = response.headers.get('Retry-After')
            except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, asyncio.TimeoutError):
                if attempt + 1 >= attempts:
                    raise
                delay = self._retry_delay(None, attempt)
            else:
                if not retryable or attempt + 1 >= attempts:
                    break
                delay = self._retry_delay(retry_after, attempt)
            await asyncio.sleep(delay)
        yield buffered
