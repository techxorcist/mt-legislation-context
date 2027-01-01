"""Tests for pipeline.fetch.client.LegmtClient (respx-mocked, no live calls)."""

import asyncio

import httpx
import pytest
import respx

from pipeline.fetch import client as client_mod
from pipeline.fetch.client import (
    FALLBACK_BASE,
    FETCH_ERRORS,
    PRIMARY_BASE,
    USER_AGENT,
    LegmtClient,
)


@pytest.mark.asyncio
@respx.mock
async def test_user_agent_header_sent_on_every_request():
    route = respx.get(f"{PRIMARY_BASE}/ping").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )

    async with LegmtClient() as client:
        result = await client.get_json("/ping")

    assert result == {"ok": True}
    assert route.calls.last.request.headers["User-Agent"] == USER_AGENT


@pytest.mark.asyncio
@respx.mock
async def test_retries_on_500_then_succeeds():
    route = respx.get(f"{PRIMARY_BASE}/flaky").mock(
        side_effect=[
            httpx.Response(500),
            httpx.Response(200, json={"ok": True}),
        ]
    )

    async with LegmtClient() as client:
        result = await client.get_json("/flaky")

    assert result == {"ok": True}
    assert route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_a_403_is_raised_and_never_taken_to_the_other_host():
    primary_route = respx.get(f"{PRIMARY_BASE}/blocked").mock(
        return_value=httpx.Response(403)
    )
    fallback_route = respx.get(f"{FALLBACK_BASE}/blocked").mock(
        return_value=httpx.Response(200, json={"source": "fallback"})
    )

    async with LegmtClient() as client:
        with pytest.raises(FETCH_ERRORS, match="403"):
            await client.get_json("/blocked")

    assert primary_route.call_count == 1  # not retried either
    assert fallback_route.call_count == 0


def _batch_in_new_loop(n: int) -> list:
    """Run ``n`` concurrent requests under a fresh event loop, as each live
    session's scrape does (one ``asyncio.run`` per session)."""

    async def batch() -> list:
        async with LegmtClient() as client:
            return await asyncio.gather(*(client.get_json("/slow") for _ in range(n)))

    return asyncio.run(batch())


@respx.mock
def test_concurrency_cap_survives_a_second_event_loop():
    """More requests than the cap, in two successive event loops.

    Regression: the cap was one module-level semaphore, which binds to the
    loop of its first waiter. The second live session scraped in a run
    (2026-11-15, 20271 after 20251) raised "bound to a different event loop"
    on its first request that had to wait.
    """
    in_flight = 0
    peak = 0

    async def slow(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return httpx.Response(200, json={"ok": True})

    respx.get(f"{PRIMARY_BASE}/slow").mock(side_effect=slow)
    n = client_mod._CONCURRENCY * 3

    assert _batch_in_new_loop(n) == [{"ok": True}] * n
    assert _batch_in_new_loop(n) == [{"ok": True}] * n
    assert peak == client_mod._CONCURRENCY


@respx.mock
def test_single_request_in_a_fresh_loop_returns_a_null_body():
    """Edge case: one uncontended request, new loop, JSON ``null`` body."""
    respx.get(f"{PRIMARY_BASE}/slow").mock(
        return_value=httpx.Response(200, content=b"null")
    )
    assert _batch_in_new_loop(1) == [None]
