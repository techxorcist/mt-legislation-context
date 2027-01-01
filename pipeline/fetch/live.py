"""Live-plane API fetchers for the Montana Legislature API.

Every function takes a :class:`LegmtClient` as its first argument and returns
raw JSON (``list``/``dict``) exactly as the API delivers it. There is NO
transformation here — normalization lives in ``pipeline.normalize.from_live``.
"""

from __future__ import annotations

from typing import Any

from pipeline.fetch.client import LegmtClient


async def search_bills(
    client: LegmtClient,
    session_id: int,
    *,
    page_size: int = 1000,
) -> tuple[list[dict], int]:
    """Page through the bills-search endpoint until all bills are collected.

    Returns ``(bills, total_elements)``. Raises if the number of collected
    bills does not match the envelope's ``totalElements`` — a truncated or
    over-fetched result means the API changed under us.

    NOTE: despite its name, this endpoint's ``offset`` param is a PAGE INDEX,
    not a row offset (the response echoes it back as ``number``). We therefore
    advance it by one page at a time, not by ``page_size``.
    """
    bills: list[dict] = []
    page_index = 0
    total_elements: int | None = None

    while True:
        envelope = await client.post_json(
            "/bills/v1/bills/search",
            json={"sessionIds": [session_id]},
            params={"includeCounts": "true", "limit": page_size, "offset": page_index},
        )
        page = envelope.get("content", [])
        total_elements = envelope["totalElements"]
        bills.extend(page)

        if not page or len(bills) >= total_elements:
            break
        page_index += 1

    if total_elements is None or len(bills) != total_elements:
        raise ValueError(
            f"bills-search returned {len(bills)} bills but totalElements="
            f"{total_elements} for session {session_id}"
        )

    return bills, total_elements


async def get_legislators(client: LegmtClient) -> list[dict]:
    """Fetch all legislators."""
    return await client.get_json("/legislators/v1/legislators")


async def get_staff_members(client: LegmtClient) -> list[dict]:
    """Fetch the Legislature's whole staff table (a bare JSON list).

    Session-independent upstream; ids are referenced by
    ``bill.drafterStaffMemberId`` and ``draft.fiscalAnalystId`` (#71).
    """
    return await client.get_json("/legislators/v1/staffMembers")


async def get_organizations(client: LegmtClient) -> list[dict]:
    """Fetch the organizations table (a bare JSON list of ``{id, name, type}``).

    Session-independent upstream; ``AGENCY`` requester ids on bills and
    drafts are ids in this table.
    """
    return await client.get_json("/legislators/v1/organizations")


async def get_standing_committees(client: LegmtClient, session_id: int) -> list[dict]:
    """Fetch standing committees for a session."""
    return await client.get_json(
        "/committees/v1/standingCommittees/findBySessionId",
        params={"sessionId": session_id},
    )


async def get_non_standing_committees(
    client: LegmtClient,
    legislature_id: int,
) -> list[dict]:
    """Fetch non-standing committees for a legislature.

    The endpoint is a paginated search; we unwrap the envelope's ``content``
    so callers get the plain list of committees (limit=500 is well above the
    handful of non-standing committees in a session).
    """
    envelope = await client.post_json(
        "/committees/v1/nonStandingCommittees/search",
        json={"legislatureIds": [legislature_id]},
        params={"limit": 500, "offset": 0},
    )
    return envelope["content"]


async def get_votes(client: LegmtClient, bill_id: int) -> list[dict]:
    """Fetch floor/recorded votes for a bill."""
    return await client.get_json(
        "/bills/v1/votes/findByBillId",
        params={"billId": bill_id},
    )


async def get_hearings(client: LegmtClient, bill_id: int) -> list[dict]:
    """Fetch standing-committee meeting bill hearings for a bill."""
    return await client.get_json(
        "/committees/v1/standingCommitteeMeetingBillHearings/findByBillId",
        params={"billId": bill_id},
    )


async def get_executive_actions(client: LegmtClient, bill_id: int) -> list[dict]:
    """Fetch committee executive actions for a bill."""
    return await client.get_json(
        "/committees/v1/executiveActions/findByBillId",
        params={"billId": bill_id},
    )
