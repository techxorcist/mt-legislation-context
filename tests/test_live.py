"""Tests for pipeline.fetch.live (respx-mocked, no live calls)."""

import httpx
import pytest
import respx

from pipeline.fetch.client import PRIMARY_BASE, LegmtClient
from pipeline.fetch.live import get_non_standing_committees, search_bills

SEARCH_URL = f"{PRIMARY_BASE}/bills/v1/bills/search"


def _page(bills, total):
    return {"content": bills, "totalElements": total}


@pytest.mark.asyncio
@respx.mock
async def test_search_bills_pages_until_complete():
    respx.post(SEARCH_URL).mock(
        side_effect=[
            httpx.Response(200, json=_page([{"id": 1}, {"id": 2}], 3)),
            httpx.Response(200, json=_page([{"id": 3}], 3)),
        ]
    )
    async with LegmtClient() as client:
        bills, total = await search_bills(client, 2, page_size=2)

    assert total == 3
    assert [b["id"] for b in bills] == [1, 2, 3]


@pytest.mark.asyncio
@respx.mock
async def test_search_bills_advances_offset_by_page_index():
    # The endpoint's `offset` param is a PAGE INDEX, not a row offset: it must
    # advance 0, 1, 2 across pages (regression for page-0-only paging).
    seen_offsets = []

    def _capture(request):
        seen_offsets.append(int(request.url.params["offset"]))
        idx = len(seen_offsets) - 1
        pages = [
            _page([{"id": 1}, {"id": 2}], 5),
            _page([{"id": 3}, {"id": 4}], 5),
            _page([{"id": 5}], 5),
        ]
        return httpx.Response(200, json=pages[idx])

    respx.post(SEARCH_URL).mock(side_effect=_capture)
    async with LegmtClient() as client:
        bills, total = await search_bills(client, 2, page_size=2)

    assert seen_offsets == [0, 1, 2]
    assert total == 5
    assert [b["id"] for b in bills] == [1, 2, 3, 4, 5]


@pytest.mark.asyncio
@respx.mock
async def test_search_bills_raises_on_count_mismatch():
    # Server claims 5 total but only ever yields 2 and then an empty page.
    respx.post(SEARCH_URL).mock(
        side_effect=[
            httpx.Response(200, json=_page([{"id": 1}, {"id": 2}], 5)),
            httpx.Response(200, json=_page([], 5)),
        ]
    )
    async with LegmtClient() as client:
        with pytest.raises(ValueError):
            await search_bills(client, 2, page_size=2)


@pytest.mark.asyncio
@respx.mock
async def test_get_non_standing_committees_unwraps_content():
    url = f"{PRIMARY_BASE}/committees/v1/nonStandingCommittees/search"
    respx.post(url).mock(
        return_value=httpx.Response(200, json={"content": [{"id": 7}], "totalElements": 1})
    )
    async with LegmtClient() as client:
        result = await get_non_standing_committees(client, 2)

    assert result == [{"id": 7}]
