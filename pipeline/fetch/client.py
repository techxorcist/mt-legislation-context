"""The only HTTP path the whole project uses to talk to the Montana
Legislature API.

Wraps ``httpx.AsyncClient`` with:
  - a global concurrency cap (be polite to a public state API)
  - retry with exponential backoff + jitter on transport errors, 429s, and
    5xx responses
  - automatic, per-request fallback to a secondary host when the primary
    cannot be reached (exhausted connect-error retries)

A 403 is an answer, not an outage: the host is telling this client to stop.
It is raised to the caller, never retried and never taken to the other host.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from pathlib import Path
from typing import Any, Coroutine, TypeVar

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

logger = logging.getLogger(__name__)

PRIMARY_BASE = "https://api.legmt.gov"
FALLBACK_BASE = "https://bearbeta.legmt.gov"
USER_AGENT = "montana-legislation-context/1.0 (support@techxorcist.net)"

_TIMEOUT = 30.0
_MAX_ATTEMPTS = 5
_CONCURRENCY = 5

# Global concurrency cap shared by every LegmtClient instance/request, one
# semaphore per event loop. An asyncio.Semaphore binds to the loop of its
# first waiter, and scrape_live runs each live session under its own
# asyncio.run(): a single module-level semaphore raised "bound to a different
# event loop" on the second session's first contended request.
_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _loop_semaphore() -> asyncio.Semaphore:
    """The concurrency cap for the running event loop."""
    loop = asyncio.get_running_loop()
    semaphore = _semaphores.get(loop)
    if semaphore is None:
        semaphore = _semaphores[loop] = asyncio.Semaphore(_CONCURRENCY)
    return semaphore

_T = TypeVar("_T")


class _RetryableStatusError(Exception):
    """A 429 or 5xx response — tenacity retries on this."""

    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        super().__init__(f"retryable status {response.status_code} for {response.request.url}")


class _ForbiddenError(Exception):
    """A 403 response: raised to the caller. No retry, and no second host --
    a refusal is not something to route around."""

    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        super().__init__(f"403 for {response.request.url}")


# What a request raises once the client has given up on it.
FETCH_ERRORS = (httpx.HTTPError, _RetryableStatusError, _ForbiddenError)


def is_transient(exc: BaseException) -> bool:
    """True for a fetch error worth trying again later: no usable answer, a
    429 or a 5xx. A 4xx is an answer, and will be the same in a minute."""
    return isinstance(exc, (httpx.TransportError, _RetryableStatusError))


def _is_absolute_url(path_or_url: str) -> bool:
    return path_or_url.startswith("http://") or path_or_url.startswith("https://")


def _build_url(base_url: str, path_or_url: str) -> str:
    if _is_absolute_url(path_or_url):
        return path_or_url
    return f"{base_url}/{path_or_url.lstrip('/')}"


class LegmtClient:
    """Async, context-managed client for the Montana Legislature API."""

    def __init__(
        self,
        base_url: str = PRIMARY_BASE,
        fallback_base_url: str = FALLBACK_BASE,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._fallback_base_url = fallback_base_url.rstrip("/")
        self._warned_fallback = False
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "LegmtClient":
        self._client = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=_TIMEOUT,
        )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = await self._request("GET", path, params=params)
        return response.json()

    async def post_json(
        self,
        path: str,
        json: Any | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        response = await self._request("POST", path, params=params, json=json)
        return response.json()

    async def post_text(
        self,
        path: str,
        json: Any | None = None,
        params: dict[str, Any] | None = None,
    ) -> str:
        """POST and return the raw response body as text (not parsed as JSON).

        Some endpoints (e.g. ``docs/v1/documents/shortPdfUrl``) return a bare
        ``text/plain`` URL rather than JSON.
        """
        response = await self._request("POST", path, params=params, json=json)
        return response.text

    async def download(self, path_or_url: str, dest: str | Path) -> Path:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        response = await self._request("GET", path_or_url)
        dest.write_bytes(response.content)
        return dest

    async def _request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
    ) -> httpx.Response:
        if self._client is None:
            raise RuntimeError("LegmtClient must be used as an async context manager")

        if _is_absolute_url(path_or_url):
            # Absolute URLs (e.g. shortPdfUrl) point at a specific host already;
            # primary/fallback base swapping doesn't apply.
            return await self._request_with_retry(
                self._base_url, method, path_or_url, params=params, json=json
            )

        try:
            return await self._request_with_retry(
                self._base_url, method, path_or_url, params=params, json=json
            )
        except httpx.ConnectError:
            self._log_fallback_once("exhausted retries with connect errors on primary host")

        return await self._request_with_retry(
            self._fallback_base_url, method, path_or_url, params=params, json=json
        )

    def _log_fallback_once(self, reason: str) -> None:
        if not self._warned_fallback:
            logger.warning(
                "Falling back from %s to %s: %s",
                self._base_url,
                self._fallback_base_url,
                reason,
            )
            self._warned_fallback = True

    @retry(
        reraise=True,
        stop=stop_after_attempt(_MAX_ATTEMPTS),
        wait=wait_exponential_jitter(initial=0.5, max=8),
        retry=retry_if_exception_type((_RetryableStatusError, httpx.TransportError)),
    )
    async def _request_with_retry(
        self,
        base_url: str,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
    ) -> httpx.Response:
        assert self._client is not None
        url = _build_url(base_url, path_or_url)
        async with _loop_semaphore():
            response = await self._client.request(method, url, params=params, json=json)

        if response.status_code == 403:
            raise _ForbiddenError(response)
        if response.status_code == 429 or response.status_code >= 500:
            raise _RetryableStatusError(response)
        response.raise_for_status()
        return response


def run(coro: Coroutine[Any, Any, _T]) -> _T:
    """Sync helper for CLI scripts: run an async coroutine to completion."""
    return asyncio.run(coro)
