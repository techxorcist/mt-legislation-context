"""Tests for pipeline.jobs.watch_session.

The comparison logic is a pure function (no HTTP); one respx-mocked test covers
the fetch+compare integration path the workflow drives.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from pipeline.fetch.client import PRIMARY_BASE, LegmtClient
from pipeline.jobs import watch_session as ws

ACTIVE_URL = f"{PRIMARY_BASE}/bills/v1/activeSessions/getActiveSession"
ARCHIVE_URL = f"{PRIMARY_BASE}/archive/v1/sessions"

# A trimmed archive sessions payload: current max sessionId is 20231.
ARCHIVE = [
    {"ordinal": 68, "sessionId": 20231, "sessionName": "68th Regular Session"},
    {"ordinal": 67, "sessionId": 20211, "sessionName": "67th Regular Session"},
]
KNOWN = {20231, 20251}


def test_compare_no_change():
    verdict = ws.compare_sessions(
        active_session={"id": 1, "sessionId": 2},
        archive_sessions=ARCHIVE,
        config_active_session_id=2,
        known_ordinals=KNOWN,
    )
    assert verdict.change is False
    assert verdict.new_archive_sessions == []


def test_compare_live_session_changed():
    verdict = ws.compare_sessions(
        active_session={"id": 1, "sessionId": 3},
        archive_sessions=ARCHIVE,
        config_active_session_id=2,
        known_ordinals=KNOWN,
    )
    assert verdict.change is True
    assert any("sessionId" in f for f in verdict.findings)


def test_compare_new_archive_session_detected():
    # A session newer than every known ordinal (20251) appears in the archive.
    archive = ARCHIVE + [
        {"ordinal": 70, "sessionId": 20271, "sessionName": "70th Regular Session"}
    ]
    verdict = ws.compare_sessions(
        active_session={"id": 1, "sessionId": 2},
        archive_sessions=archive,
        config_active_session_id=2,
        known_ordinals=KNOWN,
    )
    assert verdict.change is True
    assert [s["sessionId"] for s in verdict.new_archive_sessions] == [20271]


def test_compare_older_archive_sessions_are_not_new():
    # Archive holds many sessions older than our known ordinals; none are "new".
    verdict = ws.compare_sessions(
        active_session={"id": 1, "sessionId": 2},
        archive_sessions=ARCHIVE,
        config_active_session_id=2,
        known_ordinals=KNOWN,
    )
    assert verdict.new_archive_sessions == []


def test_exit_code_maps_verdict():
    assert ws.exit_code(ws.Verdict(True, [], {}, 2, [])) == ws.EXIT_CHANGE
    assert ws.exit_code(ws.Verdict(False, [], {}, 2, [])) == 0


@pytest.mark.asyncio
@respx.mock
async def test_fetch_and_compare_integration():
    respx.get(ACTIVE_URL).mock(
        return_value=httpx.Response(200, json={"id": 1, "sessionId": 2})
    )
    respx.get(ARCHIVE_URL).mock(return_value=httpx.Response(200, json=ARCHIVE))

    async with LegmtClient() as client:
        active, archive = await ws.fetch_sessions(client)

    verdict = ws.compare_sessions(
        active_session=active,
        archive_sessions=archive,
        config_active_session_id=2,
        known_ordinals=KNOWN,
    )
    assert active == {"id": 1, "sessionId": 2}
    assert verdict.change is False
