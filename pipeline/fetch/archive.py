"""Archive-plane API fetchers for the Montana Legislature API (/archive/v1).

Every function takes a :class:`LegmtClient` and returns raw JSON exactly as the
API delivers it — no transformation (that lives in
``pipeline.normalize.from_archive``).

The archive search differs from the live plane in two ways that matter here
(see ``tests/fixtures/archive/PROBE-NOTES.md``):

* the Spring Data Page is NESTED under an outer ``{"bills": ..., "counts": ...}``
  envelope, and
* the body key is the SINGULAR ``sessionId`` (the live plane's plural
  ``sessionIds`` list returns 500 on the archive).

Both were first worked out by probing. The archive service's own OpenAPI
document now describes the request body: see the ``BillFilterCriteria`` schema
in ``docs/openapi/archive.json``, which lists ``sessionId`` (a single int64)
and has no ``sessionIds``. Its ``dateFrom``/``dateTo`` are declared
``format: date-time`` but their examples read ``12/22/2024``; we send neither,
so which form the server accepts is untested (``docs/API-REFERENCE.md`` §1).

Paging ``offset`` is a PAGE INDEX (same as the live plane); the page echoes it
back as ``number``.
"""

from __future__ import annotations

from typing import Any

from pipeline.fetch.client import LegmtClient

_SEARCH_PATH = "/archive/v1/bills/search"
_SESSIONS_PATH = "/archive/v1/sessions"


async def get_sessions(client: LegmtClient) -> list[dict]:
    """Fetch the archive sessions list (2023 and earlier)."""
    return await client.get_json(_SESSIONS_PATH)


async def search_bills(
    client: LegmtClient,
    session_id: int,
    *,
    page_size: int = 1000,
) -> tuple[list[dict], int, dict]:
    """Page through the archive bills-search endpoint until all records collected.

    Returns ``(records, total_elements, counts)`` where ``records`` is every
    ``bills.content`` item (introduced bills AND unintroduced LC drafts — the
    caller filters), ``total_elements`` is the envelope's total, and ``counts``
    is the envelope's ``counts`` block (per-type totals, used as a cross-check).

    Raises if the number collected does not match ``totalElements`` — a
    truncated or over-fetched result means the API changed under us.

    Like the live plane, ``offset`` is a PAGE INDEX (echoed back as
    ``bills.number``), so we advance it one page at a time, not by ``page_size``.
    """
    records: list[dict] = []
    page_index = 0
    total_elements: int | None = None
    counts: dict = {}

    while True:
        envelope = await client.post_json(
            _SEARCH_PATH,
            json={"sessionId": session_id},
            params={"limit": page_size, "offset": page_index},
        )
        page: dict[str, Any] = envelope.get("bills") or {}
        content = page.get("content") or []
        total_elements = page.get("totalElements")
        counts = envelope.get("counts") or counts
        records.extend(content)

        if not content or total_elements is None or len(records) >= total_elements:
            break
        page_index += 1

    if total_elements is None or len(records) != total_elements:
        raise ValueError(
            f"archive bills-search returned {len(records)} records but "
            f"totalElements={total_elements} for session {session_id}"
        )

    return records, total_elements, counts
