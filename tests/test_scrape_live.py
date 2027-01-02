"""Tests for pipeline.jobs.scrape_live — the incremental live scrape cycle.

Fully respx-mocked; no network. Exercises the incremental core:
  * first run writes the expected files,
  * an identical re-run produces zero byte changes AND makes zero per-bill
    requests (votes/hearings/exec-actions),
  * mutating one bill's status list re-fetches ONLY that bill.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from pipeline.fetch.client import PRIMARY_BASE
from pipeline.jobs import scrape_live
from pipeline.jobs.scrape_live import (
    _COVERAGE,
    EXIT_PARTIAL,
    ScrapeSummary,
    ShrinkGuardError,
    _merge_coverage,
    check_shrink,
    run_scrape,
)


# --- CLI: which sessions a run covers -----------------------------------------

_TWO_LIVE = {
    "active": {"sessionId": 3, "sessionOrdinal": 20271, "legislatureOrdinal": 70},
    "sessions": {
        "20231": {"name": "2023", "sessionOrdinal": 20231, "plane": "archive"},
        "20251": {"name": "2025", "sessionOrdinal": 20251, "plane": "live", "sessionId": 2},
        "20271": {"name": "2027", "sessionOrdinal": 20271, "plane": "live", "sessionId": 3},
    },
}


@pytest.fixture
def fake_scrape(monkeypatch):
    """Replace run_scrape with a recorder; each call returns an empty summary
    unless the test queues an exception for that session ordinal."""
    calls: list[dict] = []
    raises: dict[int, BaseException] = {}

    async def _run(**kwargs):
        calls.append(kwargs)
        if kwargs["session_ordinal"] in raises:
            raise raises[kwargs["session_ordinal"]]
        return ScrapeSummary().as_dict()

    monkeypatch.setattr(scrape_live, "run_scrape", _run)
    monkeypatch.setattr(scrape_live, "load_session_config", lambda: _TWO_LIVE)
    return calls, raises


def test_cli_all_live_scrapes_each_live_session_with_its_own_id(fake_scrape, tmp_path):
    """The scheduled run: every live-plane session, in order, each fetched by
    ITS OWN API id (the old code used active's id for whatever ordinal was
    asked for, which would have written 2027's bills under 2025's directory)."""
    calls, _ = fake_scrape
    assert scrape_live.main(["--all-live"], data_root=tmp_path) == 0
    assert [(c["session_ordinal"], c["session_id"], c["legislature_id"]) for c in calls] == [
        (20251, 2, 2),
        (20271, 3, 3),
    ]
    assert [c["session_name"] for c in calls] == ["2025", "2027"]


def test_cli_defaults_to_the_active_session_and_accepts_repeats(fake_scrape, tmp_path):
    calls, _ = fake_scrape
    assert scrape_live.main([], data_root=tmp_path) == 0
    assert [(c["session_ordinal"], c["session_id"]) for c in calls] == [(20271, 3)]
    calls.clear()
    args = ["--session-ordinal", "20271", "--session-ordinal", "20251"]
    assert scrape_live.main(args, data_root=tmp_path) == 0
    assert [c["session_ordinal"] for c in calls] == [20271, 20251]


def test_cli_refuses_sessions_it_has_no_api_id_for(fake_scrape, tmp_path):
    calls, _ = fake_scrape
    with pytest.raises(SystemExit) as info:
        scrape_live.main(["--session-ordinal", "20231"], data_root=tmp_path)
    assert info.value.code == 2 and calls == []
    with pytest.raises(SystemExit):
        scrape_live.main(["--all-live", "--session-ordinal", "20251"], data_root=tmp_path)


def test_cli_keeps_going_after_one_session_fails_and_exits_red(fake_scrape, tmp_path):
    """A roster-gate trip on 2027 must not cost 2025 its scrape: the other
    session's data is still committed, and the exit code still says red."""
    from pipeline.normalize.from_live import RosterSanityError

    calls, raises = fake_scrape
    raises[20251] = RosterSanityError("roster collapsed")
    assert scrape_live.main(["--all-live"], data_root=tmp_path) == EXIT_PARTIAL
    assert [c["session_ordinal"] for c in calls] == [20251, 20271]


def test_cli_roster_trip_with_nothing_scraped_is_not_partial(fake_scrape, tmp_path):
    from pipeline.normalize.from_live import RosterSanityError

    _, raises = fake_scrape
    raises[20271] = RosterSanityError("roster collapsed")
    assert scrape_live.main([], data_root=tmp_path) == 3


def test_cli_shrink_guard_with_another_session_scraped_is_partial(fake_scrape, tmp_path):
    """Same contract as the roster gate: the guard trips before the session's
    first write, so the other session is still scraped and what it wrote is
    committed, under a red run."""
    calls, raises = fake_scrape
    raises[20251] = ShrinkGuardError("0 records, against 4495")
    assert scrape_live.main(["--all-live"], data_root=tmp_path) == EXIT_PARTIAL
    assert [c["session_ordinal"] for c in calls] == [20251, 20271]


def test_cli_shrink_guard_alone_exits_3(fake_scrape, tmp_path):
    """Nothing scraped: not 40 (scrape.yml would commit and go on), and not a
    retry either, since the endpoint did answer."""
    calls, raises = fake_scrape
    raises[20271] = ShrinkGuardError("0 records, against 4718")
    assert scrape_live.main([], data_root=tmp_path) == 3
    assert len(calls) == 1


def test_cli_allow_shrink_reaches_the_scrape_and_is_off_by_default(fake_scrape, tmp_path):
    calls, _ = fake_scrape
    assert scrape_live.main(["--all-live"], data_root=tmp_path) == 0
    assert [c["allow_shrink"] for c in calls] == [False, False]
    calls.clear()
    assert scrape_live.main(["--all-live", "--allow-shrink"], data_root=tmp_path) == 0
    assert [c["allow_shrink"] for c in calls] == [True, True]


@pytest.fixture
def slept(monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(scrape_live.time, "sleep", waits.append)
    return waits


def test_cli_retries_a_session_that_got_no_answer(fake_scrape, slept, monkeypatch, tmp_path):
    """The other session goes first, then the failed one is tried again."""
    calls, raises = fake_scrape
    raises[20251] = httpx.ReadError("empty reply")
    monkeypatch.setattr(
        scrape_live.time, "sleep", lambda s: (slept.append(s), raises.clear())
    )
    assert scrape_live.main(["--all-live"], data_root=tmp_path) == 0
    assert [c["session_ordinal"] for c in calls] == [20251, 20271, 20251]
    assert slept == [60]


def test_cli_one_session_unreachable_is_partial(fake_scrape, slept, tmp_path):
    calls, raises = fake_scrape
    raises[20251] = httpx.ReadError("empty reply")
    assert scrape_live.main(["--all-live"], data_root=tmp_path) == EXIT_PARTIAL
    assert [c["session_ordinal"] for c in calls] == [20251, 20271, 20251, 20251]
    assert slept == [60, 180]


def test_cli_full_outage_is_not_partial(fake_scrape, slept, tmp_path):
    """Nothing scraped: scrape.yml must stop, not go on to sync documents."""
    _, raises = fake_scrape
    raises[20251] = raises[20271] = httpx.ReadError("empty reply")
    assert scrape_live.main(["--all-live"], data_root=tmp_path) == 1


def test_cli_does_not_wait_on_a_4xx(fake_scrape, slept, tmp_path):
    calls, raises = fake_scrape
    request = httpx.Request("GET", "https://api.example/x")
    raises[20251] = httpx.HTTPStatusError(
        "401", request=request, response=httpx.Response(401, request=request)
    )
    assert scrape_live.main(["--all-live"], data_root=tmp_path) == EXIT_PARTIAL
    assert len(calls) == 2 and slept == []


def test_cli_model_drift_still_aborts_the_run(fake_scrape, tmp_path):
    _, raises = fake_scrape
    raises[20251] = ValueError("unexpected shape")
    with pytest.raises(ValueError):
        scrape_live.main(["--all-live"], data_root=tmp_path)


def test_merge_coverage_preserves_other_jobs_entries():
    # sync_documents records documents/text on the same session entry; a scrape
    # must NOT drop them when it rewrites sessions.json.
    prev = {"coverage": [*_COVERAGE, "documents", "text"]}
    merged = _merge_coverage(prev)
    assert merged[: len(_COVERAGE)] == list(_COVERAGE)
    assert "documents" in merged and "text" in merged


def test_merge_coverage_no_prior_entry_is_just_coverage():
    assert _merge_coverage(None) == list(_COVERAGE)

SESSION_ID = 2
SESSION_ORDINAL = 20251
LEGISLATURE_ID = 2

SEARCH_URL = f"{PRIMARY_BASE}/bills/v1/bills/search"
LEGISLATORS_URL = f"{PRIMARY_BASE}/legislators/v1/legislators"
STAFF_URL = f"{PRIMARY_BASE}/legislators/v1/staffMembers"
STANDING_URL = f"{PRIMARY_BASE}/committees/v1/standingCommittees/findBySessionId"
NON_STANDING_URL = f"{PRIMARY_BASE}/committees/v1/nonStandingCommittees/search"
ORGS_URL = f"{PRIMARY_BASE}/legislators/v1/organizations"
VOTES_URL = f"{PRIMARY_BASE}/bills/v1/votes/findByBillId"
HEARINGS_URL = (
    f"{PRIMARY_BASE}/committees/v1/standingCommitteeMeetingBillHearings/findByBillId"
)
EXEC_URL = f"{PRIMARY_BASE}/committees/v1/executiveActions/findByBillId"


def _status(status_id: int, ts: str, code: str, name: str) -> dict:
    return {
        "id": status_id,
        "timeStamp": ts,
        "standingCommitteeId": None,
        "billStatusCode": {"code": code, "name": name, "chamber": "HOUSE"},
    }


def _raw_bill(bill_id: int, number: int, statuses: list[dict]) -> dict:
    return {
        "id": bill_id,
        "billNumber": number,
        "sponsorId": 10,
        "carrierId": 11,
        "drafterStaffMemberId": 58,
        "billType": {"code": "HB", "chamber": "HOUSE"},
        "sessionLawChapterNumber": None,
        "draft": {
            "fiscalAnalystId": None,
            "draftNumber": f"LC{number:04d}",
            "shortTitle": f"An act number {number}",
            "requesterType": "LEGISLATOR",
            "requesterId": 10,
            "subjects": [],
            "billStatuses": statuses,
        },
    }


def _search_envelope(bills: list[dict]) -> dict:
    return {"content": bills, "totalElements": len(bills)}


def _votes_for(bill_id: int) -> list[dict]:
    return [
        {
            "id": 1000 + bill_id,
            "motion": "Third Reading",
            "dateTime": "2025-02-01T10:00:00",
            "systemId": {"chamber": "HOUSE", "sequence": "1"},
            "billStatus": {"id": 5},
            "legislatorVotes": [
                {"legislatorId": 10, "voteType": "YES"},
                {"legislatorId": 11, "voteType": "NO"},
            ],
        }
    ]


def _hearings_for(bill_id: int) -> list[dict]:
    return [
        {
            "id": 2000 + bill_id,
            "status": "COMPLETED",
            "committeeMeeting": {
                "meetingTime": "2025-01-15T08:00:00",
                "location": "Room 152",
                "standingCommittee": {
                    "id": 40,
                    "committeeDetails": {"committeeCode": {"name": "Appropriations"}},
                },
            },
        }
    ]


def _mock_roster() -> list[dict]:
    """A full 150-seat serving roster (100 HD + 50 SD) for 20251.

    Every row carries a sessionMembership + a term overlapping the session
    window so it passes ``serves_session`` AND the roster sanity gate (which
    fails a regular-session scrape whose filtered roster is implausibly small).
    Legislator 10 stays "Jane Doe" / HD 1 (referenced by committee/ballot mocks).
    """
    membership = {
        "session": {
            "ordinals": str(SESSION_ORDINAL),
            "startDate": "2025-01-06T00:00:00",
            "sineDieDate": "2025-04-30T14:30:00",
        }
    }
    roster = []
    for i in range(150):
        chamber = "HOUSE" if i < 100 else "SENATE"
        number = i + 1 if i < 100 else i - 99
        leg_id = 10 + i  # id 10 == Jane Doe, HD 1
        roster.append(
            {
                "id": leg_id,
                "firstName": "Jane" if leg_id == 10 else f"First{leg_id}",
                "lastName": "Doe" if leg_id == 10 else f"Last{leg_id}",
                "chamber": chamber,
                "district": {"chamber": chamber, "number": number},
                "politicalParty": {"code": "R"},
                "startDate": "2024-11-05",
                "endDate": "2026-11-03",
                "sessionMemberships": [membership],
            }
        )
    return roster


def _mock_staff() -> list[dict]:
    """The staff table's awkward cases (#71): one person under two ids (127 is
    re-registered as 1301 with identical name/title/start date), a doubled
    internal space, the always-null ``displayName``, and an email that must
    never reach disk."""
    def row(staff_id, first, last, title):
        return {
            "id": staff_id,
            "firstName": first,
            "lastName": last,
            "displayName": None,
            "title": title,
            "emailAddress": f"person{staff_id}@example.invalid",
            "chamber": None,
            "startDate": "2019-07-01",
            "endDate": None,
        }

    return [
        row(1301, "Jameson", "Walker", "Legislative Attorney"),
        row(58, "Julie", "Johnson", "Legislative Attorney"),
        row(127, "Jameson", "Walker", "Legislative Attorney"),
        row(1298, "Maddie ", " Krezowski", "Legislative Attorney"),
    ]


def _install_routes(bills: list[dict]) -> dict:
    """Mount all routes; per-bill routes dispatch by the ``billId`` query param."""
    respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(200, json=_search_envelope(bills))
    )
    respx.get(STAFF_URL).mock(return_value=httpx.Response(200, json=_mock_staff()))
    respx.get(LEGISLATORS_URL).mock(
        return_value=httpx.Response(200, json=_mock_roster())
    )
    respx.get(STANDING_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 40,
                    "chamber": "HOUSE",
                    "committeeDetails": {"committeeCode": {"name": "Appropriations"}},
                    "memberships": [{"legislatorId": 10, "type": {"name": "CHAIR"}}],
                }
            ],
        )
    )
    respx.post(NON_STANDING_URL).mock(
        return_value=httpx.Response(200, json={"content": [], "totalElements": 0})
    )
    respx.get(ORGS_URL).mock(
        return_value=httpx.Response(
            200, json=[{"id": 130, "name": "Department  of Revenue", "type": "REQUESTING_AGENCY"}]
        )
    )

    def _votes_response(request: httpx.Request) -> httpx.Response:
        bill_id = int(request.url.params["billId"])
        return httpx.Response(200, json=_votes_for(bill_id))

    def _hearings_response(request: httpx.Request) -> httpx.Response:
        bill_id = int(request.url.params["billId"])
        return httpx.Response(200, json=_hearings_for(bill_id))

    votes_route = respx.get(VOTES_URL).mock(side_effect=_votes_response)
    hearings_route = respx.get(HEARINGS_URL).mock(side_effect=_hearings_response)
    exec_route = respx.get(EXEC_URL).mock(
        return_value=httpx.Response(200, json=[])
    )
    return {"votes": votes_route, "hearings": hearings_route, "exec": exec_route}


def _snapshot_raw(raw_dir: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(raw_dir)): p.read_bytes()
        for p in sorted(raw_dir.rglob("*"))
        if p.is_file()
    }


async def _scrape(data_root: Path, bills: list[dict]):
    return await run_scrape(
        session_ordinal=SESSION_ORDINAL,
        session_id=SESSION_ID,
        legislature_id=LEGISLATURE_ID,
        session_name="2025 Test Session",
        data_root=data_root,
    )


@pytest.mark.asyncio
@respx.mock
async def test_roster_sanity_gate_aborts_scrape_on_degraded_roster(tmp_path):
    """If the serving-session filter collapses the roster (payload shape
    change failing closed), the scrape must abort loudly BEFORE writing the
    degraded legislators.json — the workflow-red canary."""
    from pipeline.normalize.from_live import RosterSanityError

    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)
    # Override the roster with a 2027-style drifted payload: rows lacking
    # sessionMemberships, which serves_session cannot match -> filtered to 0.
    respx.get(LEGISLATORS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 10, "firstName": "Jane", "lastName": "Doe",
                    "chamber": "HOUSE",
                    "district": {"chamber": "HOUSE", "number": 1},
                    "politicalParty": {"code": "R"},
                }
            ],
        )
    )
    with pytest.raises(RosterSanityError):
        await _scrape(tmp_path, bills)
    # Nothing degraded was committed.
    assert not (tmp_path / "raw" / str(SESSION_ORDINAL) / "legislators.json").exists()


def _raw_draft(draft_id: int) -> dict:
    """An unintroduced LC draft as bills-search serves it before a session
    opens: a draftNumber and title, but ``billType`` and ``billNumber`` null."""
    return {
        "id": draft_id,
        "billNumber": None,
        "billType": None,
        "sponsorId": None,
        "sessionLawChapter": None,
        "draft": {
            "draftNumber": f"LC{draft_id:04d}",
            "shortTitle": f"Draft request {draft_id}",
            "requesterType": "LEGISLATOR",
            "requesterId": 33,
            "subjects": [],
            "billStatuses": [
                _status(draft_id, "2026-09-03T08:46:51", "1", "(LC) Drafter Assigned")
            ],
        },
    }


@pytest.mark.asyncio
@respx.mock
async def test_presession_scrape_with_drafts_and_no_roster_completes(tmp_path, caplog):
    """The 2027 shape between provisioning (September 2026) and the first
    introductions (January 2027): hundreds of LC drafts, zero introduced bills,
    and a legislators endpoint on which nobody yet carries a membership for
    the session. The scrape must complete — an empty roster and zero bills are
    the truth, not drift — and say so in the log rather than exit 3."""
    drafts = [_raw_draft(i) for i in range(1, 6)]
    _install_routes(drafts)
    respx.get(LEGISLATORS_URL).mock(return_value=httpx.Response(200, json=[]))
    with caplog.at_level("WARNING", logger="pipeline.normalize.from_live"):
        summary = await _scrape(tmp_path, drafts)
    assert summary["total_bills"] == 0 and summary["failures"] == []
    assert any("no introduced bills" in rec.message for rec in caplog.records)
    session_dir = tmp_path / "raw" / str(SESSION_ORDINAL)
    assert json.loads((session_dir / "legislators.json").read_text()) == []
    assert not any(session_dir.glob("bills/*.json"))
    sessions = json.loads((tmp_path / "sessions.json").read_text())
    assert sessions[str(SESSION_ORDINAL)]["bill_count"] == 0


@pytest.mark.asyncio
@respx.mock
async def test_first_run_writes_expected_files(tmp_path):
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
        _raw_bill(102, 2, [_status(2, "2025-01-02T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)

    summary = await _scrape(tmp_path, bills)

    raw = tmp_path / "raw" / str(SESSION_ORDINAL)
    assert (raw / "legislators.json").exists()
    assert (raw / "committees.json").exists()
    assert (raw / "bills" / "HB-1.json").exists()
    assert (raw / "bills" / "HB-2.json").exists()
    assert (raw / "votes" / "HB-1.json").exists()
    assert (raw / "hearings" / "HB-2.json").exists()

    # sessions.json written at data_root, with bill_count.
    sessions = json.loads((tmp_path / "sessions.json").read_text())
    assert sessions[str(SESSION_ORDINAL)]["bill_count"] == 2
    assert sessions[str(SESSION_ORDINAL)]["plane"] == "live"

    assert summary["total_bills"] == 2
    assert summary["changed"] == 2
    assert summary["skipped"] == 0
    assert summary["total_elements"] == 2
    assert summary["failures"] == []


@pytest.mark.asyncio
@respx.mock
async def test_first_run_writes_staff_and_bill_people_fields(tmp_path):
    """#71: staff.json sits beside legislators.json, keeps every id (the
    duplicated person stays two rows), collapses whitespace, drops email;
    the bill file carries drafter / fiscal analyst / carrier."""
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)
    await _scrape(tmp_path, bills)

    raw = tmp_path / "raw" / str(SESSION_ORDINAL)
    staff_text = (raw / "staff.json").read_text()
    assert "emailAddress" not in staff_text and "@" not in staff_text
    staff = json.loads(staff_text)
    assert [s["id"] for s in staff] == [58, 127, 1298, 1301]
    by_id = {s["id"]: s for s in staff}
    assert by_id[127]["display_name"] == by_id[1301]["display_name"] == "Jameson Walker"
    assert by_id[1298]["display_name"] == "Maddie Krezowski"
    assert by_id[58]["title"] == "Legislative Attorney"

    hb1 = json.loads((raw / "bills" / "HB-1.json").read_text())
    assert hb1["drafter_staff_id"] == 58
    assert hb1["fiscal_analyst_staff_id"] is None
    assert hb1["carrier_id"] == 11

    sessions = json.loads((tmp_path / "sessions.json").read_text())
    assert "staff" in sessions[str(SESSION_ORDINAL)]["coverage"]


@pytest.mark.asyncio
@respx.mock
async def test_staff_fetch_failure_keeps_previous_roster_and_scrape_succeeds(tmp_path):
    """The staff table only resolves drafter names: if its endpoint fails the
    scrape still writes bills, records no failure, and leaves the previous
    staff.json untouched (or absent on a first run)."""
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)
    respx.get(STAFF_URL).mock(return_value=httpx.Response(404))
    summary = await _scrape(tmp_path, bills)
    raw = tmp_path / "raw" / str(SESSION_ORDINAL)
    assert summary["failures"] == []
    assert not (raw / "staff.json").exists()
    assert json.loads((raw / "bills" / "HB-1.json").read_text())["drafter_staff_id"] == 58

    # A later run with the endpoint back writes the roster; a failure after
    # that keeps it byte for byte.
    respx.get(STAFF_URL).mock(return_value=httpx.Response(200, json=_mock_staff()))
    await _scrape(tmp_path, bills)
    before = (raw / "staff.json").read_text()
    respx.get(STAFF_URL).mock(return_value=httpx.Response(404))
    summary = await _scrape(tmp_path, bills)
    assert summary["failures"] == []
    assert (raw / "staff.json").read_text() == before


@pytest.mark.asyncio
@respx.mock
async def test_nameless_staff_row_does_not_fail_the_scrape(tmp_path):
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)
    rows = _mock_staff() + [{"id": 9, "firstName": None, "lastName": None, "displayName": None}]
    respx.get(STAFF_URL).mock(return_value=httpx.Response(200, json=rows))
    summary = await _scrape(tmp_path, bills)
    assert summary["failures"] == []
    staff = json.loads((tmp_path / "raw" / str(SESSION_ORDINAL) / "staff.json").read_text())
    assert [s["id"] for s in staff] == [58, 127, 1298, 1301]


@pytest.mark.asyncio
@respx.mock
async def test_pre_71_bill_files_are_rewritten_on_next_run(tmp_path):
    """The incremental skip compares the freshly normalised bill to the local
    file byte-for-byte, so a file written before #71 (no drafter / carrier
    keys) differs and is re-processed: the first post-merge scrape is a full
    pass on its own, without a force flag (rollout step 3)."""
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)
    await _scrape(tmp_path, bills)

    hb1_path = tmp_path / "raw" / str(SESSION_ORDINAL) / "bills" / "HB-1.json"
    old = json.loads(hb1_path.read_text())
    for k in ("drafter_staff_id", "fiscal_analyst_staff_id", "carrier_id"):
        del old[k]
    hb1_path.write_text(json.dumps(old, indent=2, sort_keys=True) + "\n")

    summary = await _scrape(tmp_path, bills)
    assert summary["changed"] == 1 and summary["skipped"] == 0
    assert json.loads(hb1_path.read_text())["drafter_staff_id"] == 58


@pytest.mark.asyncio
@respx.mock
async def test_unintroduced_drafts_are_skipped(tmp_path):
    # The search endpoint also returns unintroduced LC draft requests: no
    # billType, no billNumber, only a draftNumber/shortTitle. They are not bills.
    draft = {
        "id": 999,
        "billNumber": None,
        "billType": None,
        "sessionLawChapterNumber": None,
        "draft": {
            "draftNumber": "LC0003",
            "shortTitle": "Providing for regulation of AI",
            "billStatuses": [],
        },
    }
    real = _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")])
    records = [draft, real]
    _install_routes(records)

    summary = await _scrape(tmp_path, records)

    raw = tmp_path / "raw" / str(SESSION_ORDINAL)
    assert (raw / "bills" / "HB-1.json").exists()
    # Only the introduced bill counts as a bill; the draft gets no per-bill
    # fetches and no bill file -- it is recorded in drafts.json instead.
    assert summary["total_bills"] == 1
    assert summary["total_elements"] == 1
    assert summary["changed"] == 1
    bill_files = list((raw / "bills").glob("*.json"))
    assert len(bill_files) == 1
    drafts = json.loads((raw / "drafts.json").read_text())
    assert [d["lc_identifier"] for d in drafts] == ["LC0003"]
    assert drafts[0]["title"] == "Providing for regulation of AI"
    assert summary["total_drafts"] == 1


@pytest.mark.asyncio
@respx.mock
async def test_lc_draft_followed_through_introduction(tmp_path):
    """One LC across its life: a draft before the session, its drafting status
    moving, then introduced as HB 12 (same upstream id and draftNumber, now
    with a bill type and number). It must end as exactly one record -- the
    bill -- with the changelog telling the story under the LC's name, and a
    second draft that vanishes un-introduced reported as removed."""
    raw = tmp_path / "raw" / str(SESSION_ORDINAL)

    def lc5(status_rows):
        d = _raw_draft(5)
        d["draft"]["billStatuses"] = status_rows
        return d

    assigned = _status(51, "2026-09-03T08:46:51", "1", "(LC) Drafter Assigned")
    review = _status(52, "2026-10-01T09:00:00", "2", "(LC) Draft in Legal Review")

    # Run 1: first drafts.json -> recorded; no diff events (no-flood rule),
    # but no bills are introduced yet, so the drafting history is replayed
    # once from the upstream status list (seeded, stamped at upstream time).
    _install_routes([lc5([assigned])])
    await _scrape(tmp_path, [])
    assert [d["lc_identifier"] for d in json.loads((raw / "drafts.json").read_text())] == ["LC0005"]
    entry = json.loads((tmp_path / "sessions.json").read_text())[str(SESSION_ORDINAL)]
    assert entry["draft_count"] == 1
    assert entry["draft_history_seeded"] is True
    seeded = [e for e in _changelog_entries(tmp_path) if e["change_type"].startswith("draft_")]
    assert [(e["bill_key"], e["change_type"], e["detail"]["seeded"]) for e in seeded] == [
        ("LC0005", "draft_requested", True)
    ]
    # 08:46:51 Montana daylight time is 14:46:51 UTC.
    assert seeded[0]["ts"] == "2026-09-03T14:46:51+00:00"

    # Run 2: LC0005 moves to legal review; LC0006 is requested.
    respx.reset()
    _install_routes([lc5([assigned, review]), _raw_draft(6)])
    await _scrape(tmp_path, [])
    entries = _changelog_entries(tmp_path)
    events = {(e["bill_key"], e["change_type"]) for e in entries}
    assert ("LC0005", "draft_status_changed") in events
    assert ("LC0006", "draft_requested") in events
    # The replay ran once: run 2 diffs, it does not seed again.
    assert sum(e["detail"].get("seeded", False) for e in entries) == 1
    moved = next(e for e in entries if e["change_type"] == "draft_status_changed")
    assert moved["detail"]["status_date"] == "2026-10-01T09:00:00"
    assert "seeded" not in moved["detail"]
    lc5_row = next(d for d in json.loads((raw / "drafts.json").read_text()) if d["lc_identifier"] == "LC0005")
    assert lc5_row["draft_status"] == "(LC) Draft in Legal Review"

    # A scrape reports a status the log lacks even when drafts.json does not
    # change: drop the logged move and scrape the same upstream again.
    log_path = tmp_path / "changelog" / f"{SESSION_ORDINAL}.jsonl"
    kept = [e for e in entries if e is not moved]
    log_path.write_text("".join(json.dumps(e, sort_keys=True) + "\n" for e in kept))
    summary = await _scrape(tmp_path, [])
    assert summary["drafts_changed"] is False and summary["draft_statuses_backfilled"] == 1
    restored = [e for e in _changelog_entries(tmp_path) if e["detail"].get("backfilled")]
    assert [(e["bill_key"], e["detail"]["new_draft_status"], e["detail"]["status_date"]) for e in restored] == [
        ("LC0005", "(LC) Draft in Legal Review", "2026-10-01T09:00:00")
    ]
    # And only once.
    summary = await _scrape(tmp_path, [])
    assert summary["draft_statuses_backfilled"] == 0
    assert len(_changelog_entries(tmp_path)) == len(kept) + 1

    # Run 3: LC0005 is introduced as HB 12; LC0006 disappears un-introduced.
    respx.reset()
    hb12 = _raw_bill(5, 12, [assigned, review, _status(53, "2027-01-05T10:00:00", "INTRO", "Introduced")])
    hb12["draft"]["draftNumber"] = "LC0005"
    _install_routes([hb12])
    n_before = len(_changelog_entries(tmp_path))
    summary = await _scrape(tmp_path, [])
    new = _changelog_entries(tmp_path)[n_before:]

    bill = json.loads((raw / "bills" / "HB-12.json").read_text())
    assert bill["lc_identifier"] == "LC0005" and bill["api_bill_id"] == 5
    assert json.loads((raw / "drafts.json").read_text()) == []  # one record, not two
    intro = [e for e in new if e["change_type"] == "bill_introduced"]
    assert len(intro) == 1 and intro[0]["bill_key"] == "HB 12"
    assert intro[0]["detail"]["lc_identifier"] == "LC0005"
    removed = [e["bill_key"] for e in new if e["change_type"] == "draft_removed"]
    assert removed == ["LC0006"]  # LC0005 left by introduction, not removal
    assert summary["total_drafts"] == 0
    sessions = json.loads((tmp_path / "sessions.json").read_text())[str(SESSION_ORDINAL)]
    assert sessions["bill_count"] == 1 and sessions["draft_count"] == 0

    # Run 4: identical -> nothing new anywhere.
    n_before = len(_changelog_entries(tmp_path))
    summary = await _scrape(tmp_path, [])
    assert len(_changelog_entries(tmp_path)) == n_before
    assert summary["changed"] == 0 and summary["drafts_changed"] is False


@pytest.mark.asyncio
@respx.mock
async def test_seeding_skips_moves_an_earlier_diff_logged(tmp_path):
    """The 20271 rollout: drafts.json and diffed draft events already exist
    (written before seeding shipped, so without ``status_date``) and the
    session is not marked seeded. The replay must not report the logged
    move a second time."""
    raw = tmp_path / "raw" / str(SESSION_ORDINAL)
    changelog = tmp_path / "changelog" / f"{SESSION_ORDINAL}.jsonl"
    sessions_path = tmp_path / "sessions.json"

    def lc5(status_rows):
        d = _raw_draft(5)
        d["draft"]["billStatuses"] = status_rows
        return d

    assigned = _status(51, "2026-09-03T08:46:51", "1", "(LC) Drafter Assigned")
    review = _status(52, "2026-10-01T09:00:00", "2", "(LC) Draft in Legal Review")
    _install_routes([lc5([assigned])])
    await _scrape(tmp_path, [])
    respx.reset()
    _install_routes([lc5([assigned, review])])
    await _scrape(tmp_path, [])

    # Rewind to the pre-seeding state: only the diffed move, in main's shape.
    diffed = [e for e in _changelog_entries(tmp_path) if not e["detail"].get("seeded")]
    for e in diffed:
        e["detail"].pop("status_date", None)
    changelog.write_text("".join(json.dumps(e) + "\n" for e in diffed))
    sessions = json.loads(sessions_path.read_text())
    sessions[str(SESSION_ORDINAL)].pop("draft_history_seeded")
    sessions_path.write_text(json.dumps(sessions))

    respx.reset()
    _install_routes([lc5([assigned, review])])
    await _scrape(tmp_path, [])

    assert json.loads(sessions_path.read_text())[str(SESSION_ORDINAL)]["draft_history_seeded"] is True
    moves = [
        (e["change_type"], e["detail"].get("seeded", False))
        for e in _changelog_entries(tmp_path)
        if e["bill_key"] == "LC0005"
    ]
    assert sorted(moves) == [
        ("draft_requested", True),
        ("draft_status_changed", False),
    ]
    assert [d["lc_identifier"] for d in json.loads((raw / "drafts.json").read_text())] == ["LC0005"]


@pytest.mark.asyncio
@respx.mock
async def test_requesters_resolve_by_type_including_previous_legislature(tmp_path):
    """requesters.json names every requester the session's bills and drafts
    carry: legislators from the unfiltered list, agencies from organizations,
    committees from this legislature's AND the previous one's interim lists
    (the 69th's interim committees request the 70th's bills). An
    organizations outage keeps yesterday's names."""
    raw = tmp_path / "raw" / str(SESSION_ORDINAL)
    agency = _raw_draft(6)
    agency["draft"].update(requesterType="AGENCY", requesterId=130)
    interim = _raw_draft(7)
    interim["draft"].update(requesterType="NON_STANDING_COMMITTEE", requesterId=11)
    unknown = _raw_draft(8)
    unknown["draft"].update(requesterType="AGENCY", requesterId=999)
    _install_routes([_raw_draft(5), agency, interim, unknown])

    def _non_standing(request: httpx.Request) -> httpx.Response:
        ids = json.loads(request.content)["legislatureIds"]
        content = []
        if ids == [LEGISLATURE_ID - 1]:
            content = [{"id": 11, "committeeDetails": {"committeeCode": {
                "name": "Energy and Technology Interim Committee"}}, "memberships": []}]
        return httpx.Response(200, json={"content": content, "totalElements": len(content)})

    respx.post(NON_STANDING_URL).mock(side_effect=_non_standing)
    await _scrape(tmp_path, [])

    def by_key():
        return {(r["type"], r["id"]): r for r in json.loads((raw / "requesters.json").read_text())}

    got = by_key()
    assert got[("LEGISLATOR", 33)] == {
        "type": "LEGISLATOR", "id": 33, "name": "First33 Last33", "party": "R",
        "district": "HD 24", "chamber": "HOUSE",
    }
    assert got[("AGENCY", 130)]["name"] == "Department of Revenue"
    assert got[("NON_STANDING_COMMITTEE", 11)]["name"] == "Energy and Technology Interim Committee"
    assert got[("AGENCY", 999)]["name"] is None
    # The previous legislature's committees resolve names only; they are not
    # this session's committees.
    assert 11 not in {c["id"] for c in json.loads((raw / "committees.json").read_text())}

    respx.get(ORGS_URL).mock(return_value=httpx.Response(404))
    summary = await _scrape(tmp_path, [])
    assert summary["failures"] == []
    assert by_key()[("AGENCY", 130)]["name"] == "Department of Revenue"


@pytest.mark.asyncio
@respx.mock
async def test_bad_or_duplicate_draft_records_do_not_abort_the_scrape(tmp_path):
    """Draft records have no OpenAPI schema, so a malformed one is skipped and
    counted rather than raised (a raise would also stop every later live
    session), and two records for one LC collapse to the newest."""
    raw = tmp_path / "raw" / str(SESSION_ORDINAL)
    no_title = _raw_draft(7)
    no_title["draft"]["shortTitle"] = None
    no_draft = _raw_draft(8)
    no_draft["draft"] = None
    older = _raw_draft(9)
    newer = _raw_draft(9)
    newer["id"] = 99
    newer["draft"]["billStatuses"] = [
        _status(91, "2026-10-01T09:00:00", "2", "(LC) Draft in Legal Review")
    ]
    _install_routes([newer, no_title, _raw_draft(5), no_draft, older])
    summary = await _scrape(tmp_path, [])

    assert summary["drafts_skipped"] == 2
    rows = json.loads((raw / "drafts.json").read_text())
    assert [d["lc_identifier"] for d in rows] == ["LC0005", "LC0009"]
    assert rows[1]["api_bill_id"] == 99
    assert rows[1]["draft_status"] == "(LC) Draft in Legal Review"
    assert json.loads((tmp_path / "sessions.json").read_text())[str(SESSION_ORDINAL)]["draft_count"] == 2


@pytest.mark.asyncio
@respx.mock
async def test_rerun_is_noop_no_per_bill_requests(tmp_path):
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
        _raw_bill(102, 2, [_status(2, "2025-01-02T00:00:00", "INTRO", "Introduced")]),
    ]
    routes = _install_routes(bills)

    await _scrape(tmp_path, bills)
    raw = tmp_path / "raw" / str(SESSION_ORDINAL)
    before = _snapshot_raw(raw)
    votes_calls = routes["votes"].call_count
    hearings_calls = routes["hearings"].call_count
    exec_calls = routes["exec"].call_count

    summary = await _scrape(tmp_path, bills)
    after = _snapshot_raw(raw)

    assert before == after, "re-run must not change any bytes under raw/"
    # No new per-bill requests on the second run.
    assert routes["votes"].call_count == votes_calls
    assert routes["hearings"].call_count == hearings_calls
    assert routes["exec"].call_count == exec_calls
    assert summary["changed"] == 0
    assert summary["skipped"] == 2


@pytest.mark.asyncio
@respx.mock
async def test_noop_rerun_keeps_sessions_json_byte_identical(tmp_path):
    # A scrape with zero upstream changes must leave sessions.json untouched
    # (no timestamp-churn commits): the green workflow run IS the freshness
    # signal for a no-op.
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)

    await _scrape(tmp_path, bills)
    before = (tmp_path / "sessions.json").read_bytes()

    await _scrape(tmp_path, bills)
    after = (tmp_path / "sessions.json").read_bytes()

    assert before == after, "no-op re-run must not rewrite sessions.json"


@pytest.mark.asyncio
@respx.mock
async def test_changed_rerun_updates_last_scraped(tmp_path):
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)
    await _scrape(tmp_path, bills)
    ts_before = json.loads((tmp_path / "sessions.json").read_text())[
        str(SESSION_ORDINAL)
    ]["last_scraped"]

    respx.reset()
    mutated = [
        _raw_bill(
            101,
            1,
            [
                _status(1, "2025-01-01T00:00:00", "INTRO", "Introduced"),
                _status(3, "2025-01-05T00:00:00", "2READ", "Second Reading Passed"),
            ],
        ),
    ]
    _install_routes(mutated)
    summary = await _scrape(tmp_path, mutated)

    ts_after = json.loads((tmp_path / "sessions.json").read_text())[
        str(SESSION_ORDINAL)
    ]["last_scraped"]
    assert summary["changed"] == 1
    assert ts_after != ts_before, "a changed scrape must refresh last_scraped"


@pytest.mark.asyncio
@respx.mock
async def test_mutated_bill_refetched_only(tmp_path):
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
        _raw_bill(102, 2, [_status(2, "2025-01-02T00:00:00", "INTRO", "Introduced")]),
    ]
    routes = _install_routes(bills)

    await _scrape(tmp_path, bills)
    votes_calls = routes["votes"].call_count

    # Mutate bill 2's status history; re-install routes with the new payload.
    respx.reset()
    mutated = [
        bills[0],
        _raw_bill(
            102,
            2,
            [
                _status(2, "2025-01-02T00:00:00", "INTRO", "Introduced"),
                _status(3, "2025-01-05T00:00:00", "2READ", "Second Reading Passed"),
            ],
        ),
    ]
    routes = _install_routes(mutated)

    summary = await _scrape(tmp_path, mutated)

    assert summary["changed"] == 1
    assert summary["skipped"] == 1
    # Exactly one bill (HB 2) re-fetched → one votes request.
    assert routes["votes"].call_count == 1


def _changelog_entries(data_root: Path) -> list[dict]:
    path = data_root / "changelog" / f"{SESSION_ORDINAL}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


@pytest.mark.asyncio
@respx.mock
async def test_changelog_emitted_on_diff(tmp_path):
    # First run: brand-new bill files -> bill_introduced (+ derived diffs).
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)
    await _scrape(tmp_path, bills)

    first = _changelog_entries(tmp_path)
    types_first = {e["change_type"] for e in first}
    assert "bill_introduced" in types_first
    intro = next(e for e in first if e["change_type"] == "bill_introduced")
    assert intro["bill_key"] == "HB 1"

    n_first = len(first)

    # Second run: mutate the bill's status history -> action_added, NO new
    # bill_introduced (the file already exists).
    respx.reset()
    mutated = [
        _raw_bill(
            101,
            1,
            [
                _status(1, "2025-01-01T00:00:00", "INTRO", "Introduced"),
                _status(3, "2025-01-05T00:00:00", "2READ", "Second Reading Passed"),
            ],
        ),
    ]
    _install_routes(mutated)
    await _scrape(tmp_path, mutated)

    all_entries = _changelog_entries(tmp_path)
    new_entries = all_entries[n_first:]
    new_types = {e["change_type"] for e in new_entries}
    assert "bill_introduced" not in new_types
    assert "action_added" in new_types


@pytest.mark.asyncio
@respx.mock
async def test_changelog_noop_run_appends_nothing(tmp_path):
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)
    await _scrape(tmp_path, bills)
    before = len(_changelog_entries(tmp_path))

    # Identical re-run: nothing changed -> no new entries.
    summary = await _scrape(tmp_path, bills)
    after = len(_changelog_entries(tmp_path))
    assert after == before
    assert summary["changelog_entries"] == 0


@pytest.mark.asyncio
@respx.mock
async def test_changelog_status_derives_through_legacy_table(tmp_path):
    # Since Phase 3 the normalized files carry no progress_category, so the
    # scrape must classify through the legacy-key table exactly as the build
    # does. Before the fix every bill derived to no status and the 2026-10-15
    # scrape logged 1,759 "None → None" events.
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)
    await _scrape(tmp_path, bills)
    first = _changelog_entries(tmp_path)
    intro = [e for e in first if e["change_type"] == "status_changed"]
    assert len(intro) == 1
    assert intro[0]["detail"]["old_status_key"] is None  # no prior file
    assert intro[0]["detail"]["new_status_key"] == "In First House--Introduced"

    respx.reset()
    tabled = [
        _raw_bill(
            101,
            1,
            [
                _status(1, "2025-01-01T00:00:00", "INTRO", "Introduced"),
                _status(2, "2025-01-09T00:00:00", "TABLED", "Tabled in Committee"),
            ],
        ),
    ]
    _install_routes(tabled)
    await _scrape(tmp_path, tabled)
    later = _changelog_entries(tmp_path)[len(first):]
    status = [e for e in later if e["change_type"] == "status_changed"]
    assert len(status) == 1
    assert status[0]["detail"] == {
        "old_status_key": "In First House--Introduced",
        "new_status_key": "In First House Committee--Tabled",
        "old_label": "Introduced",
        "new_label": "Tabled in committee",
    }
    # Both sides of every status event name a status: a None on either side
    # of a changed bill means the scrape classified differently from the build.
    assert all(
        e["detail"]["new_status_key"] is not None
        for e in later + first
        if e["change_type"] == "status_changed"
    )


def _nested_roster() -> list[dict]:
    """``_mock_roster`` in the shape served since 2026-12-16."""
    term_fields = ("chamber", "district", "politicalParty", "startDate", "endDate")
    return [
        {
            **{k: v for k, v in row.items() if k not in term_fields},
            "legislativeTerms": [{k: row[k] for k in term_fields}],
        }
        for row in _mock_roster()
    ]


@pytest.mark.asyncio
@respx.mock
async def test_scrape_reads_the_nested_legislator_payload(tmp_path):
    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)
    respx.get(LEGISLATORS_URL).mock(
        return_value=httpx.Response(200, json=_nested_roster())
    )
    await _scrape(tmp_path, bills)
    roster = json.loads(
        (tmp_path / "raw" / str(SESSION_ORDINAL) / "legislators.json").read_text()
    )
    assert len(roster) == 150
    assert all(r["chamber"] and r["district"] and r["party"] for r in roster)
    jane = next(r for r in roster if r["id"] == 10)
    assert (jane["chamber"], jane["district"], jane["party"]) == ("HOUSE", "HD 1", "R")


@pytest.mark.asyncio
@respx.mock
async def test_field_gate_aborts_scrape_on_a_hollow_roster(tmp_path):
    """A full-size roster with no chamber or district on any row (the term
    fields moved somewhere the normalizer does not look) must abort the scrape
    before legislators.json is written."""
    from pipeline.normalize.from_live import RosterSanityError

    bills = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
    ]
    _install_routes(bills)
    hollow = [
        {k: v for k, v in row.items() if k not in ("chamber", "district")}
        for row in _mock_roster()
    ]
    respx.get(LEGISLATORS_URL).mock(return_value=httpx.Response(200, json=hollow))
    with pytest.raises(RosterSanityError, match="no chamber"):
        await _scrape(tmp_path, bills)
    assert not (tmp_path / "raw" / str(SESSION_ORDINAL) / "legislators.json").exists()


@pytest.mark.asyncio
@respx.mock
async def test_reassigned_number_drops_the_old_bills_votes_and_hearings(tmp_path):
    status = [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]
    bills = [_raw_bill(101, 1, status)]
    _install_routes(bills)
    await _scrape(tmp_path, bills)
    session = tmp_path / "raw" / str(SESSION_ORDINAL)
    stale = [session / d / "HB-1.json" for d in ("votes", "hearings")]
    for path in stale:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[]\n")

    respx.reset()
    moved = [_raw_bill(202, 1, [_status(7, "2025-01-09T00:00:00", "INTRO", "Introduced")])]
    _install_routes(moved)
    respx.get(url__regex=r".*(votes|[Hh]earing|xecutiveAction).*").mock(
        return_value=httpx.Response(200, json=[])
    )
    await _scrape(tmp_path, moved)
    assert json.loads((session / "bills/HB-1.json").read_text())["api_bill_id"] == 202
    for path in stale:
        assert not path.exists() or json.loads(path.read_text()) != []


# --- Shrink guard: a short bills-search answer is not written as truth --------


def test_check_shrink_thresholds():
    """The counts are the shape of the 2027 entry: 400 bills and 4,318 drafts,
    so a tolerance of ceil(1% of 4,718) = 48 records."""
    prev = {"bill_count": 400, "draft_count": 4318}
    check_shrink(prev, 400, 4718, 20271)
    check_shrink(prev, 401, 4718, 20271)  # a draft was introduced
    check_shrink(prev, 400, 4670, 20271)  # 48 fewer: at the tolerance
    with pytest.raises(ShrinkGuardError, match="4669 records"):
        check_shrink(prev, 400, 4669, 20271)
    check_shrink(prev, 398, 4716, 20271)  # two bills fewer: at the tolerance
    with pytest.raises(ShrinkGuardError, match="397 introduced bills"):
        check_shrink(prev, 397, 4715, 20271)
    with pytest.raises(ShrinkGuardError, match="0 introduced bills"):
        check_shrink(prev, 0, 0, 20271)
    # Below 2,500 records the flat 25 is the tolerance, but zero never passes.
    small = {"bill_count": 0, "draft_count": 10}
    check_shrink(small, 0, 1, 20271)
    with pytest.raises(ShrinkGuardError, match="0 records"):
        check_shrink(small, 0, 0, 20271)


def test_check_shrink_passes_with_nothing_recorded():
    """No entry (first scrape), an archive-style entry without draft_count, or
    an entry that recorded nothing: there is nothing to shrink from."""
    check_shrink({}, 0, 0, 20271)
    check_shrink({"bill_count": 0, "draft_count": 0}, 0, 0, 20271)
    check_shrink({"bill_count": 0}, 0, 0, 20271)
    with pytest.raises(ShrinkGuardError):
        check_shrink({"bill_count": 3}, 0, 0, 20271)


def _shrink_fixture() -> list[dict]:
    return [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
        _raw_bill(102, 2, [_status(2, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
        *(_raw_draft(i) for i in range(11, 16)),
    ]


def _snapshot_data(data_root: Path) -> dict[str, bytes]:
    """Every file under the data root: raw/, sessions.json and the changelog."""
    return _snapshot_raw(data_root)


@pytest.mark.asyncio
@respx.mock
async def test_empty_search_response_trips_the_guard_and_writes_nothing(tmp_path):
    """The upstream-redeploy case: 200, content [], totalElements 0. It passes
    the endpoint's own count check; written as truth it would empty drafts.json
    and log a permanent draft_removed per LC."""
    _install_routes(_shrink_fixture())
    await _scrape(tmp_path, [])
    raw = tmp_path / "raw" / str(SESSION_ORDINAL)
    changelog = tmp_path / "changelog" / f"{SESSION_ORDINAL}.jsonl"
    assert len(json.loads((raw / "drafts.json").read_text())) == 5
    assert changelog.read_bytes()
    before = _snapshot_data(tmp_path)

    respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(200, json={"content": [], "totalElements": 0})
    )
    roster_route = respx.get(LEGISLATORS_URL)
    roster_calls = roster_route.call_count
    with pytest.raises(ShrinkGuardError, match="0 records, against 7"):
        await _scrape(tmp_path, [])

    after = _snapshot_data(tmp_path)
    assert after == before  # every file, byte for byte; none added or removed
    assert after[f"raw/{SESSION_ORDINAL}/drafts.json"] == before[f"raw/{SESSION_ORDINAL}/drafts.json"]
    assert changelog.read_bytes() == before[f"changelog/{SESSION_ORDINAL}.jsonl"]
    assert "sessions.json" in after
    # Raised before the list fetches, not just before the writes.
    assert roster_route.call_count == roster_calls


@pytest.mark.asyncio
@respx.mock
async def test_lost_drafts_alone_trip_the_guard_and_write_nothing(tmp_path):
    """A filter regression upstream: the introduced bills all come back, the
    drafts do not. The bill count holds; the record total gives it away."""
    many = [
        _raw_bill(101, 1, [_status(1, "2025-01-01T00:00:00", "INTRO", "Introduced")]),
        *(_raw_draft(i) for i in range(11, 51)),
    ]
    _install_routes(many)
    await _scrape(tmp_path, [])
    before = _snapshot_data(tmp_path)

    respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(200, json=_search_envelope(many[:1]))
    )
    with pytest.raises(ShrinkGuardError, match="1 records, against 41"):
        await _scrape(tmp_path, [])
    assert _snapshot_data(tmp_path) == before


def _intro_bill(number: int) -> dict:
    return _raw_bill(
        100 + number, number, [_status(number, "2025-01-01T00:00:00", "INTRO", "Introduced")]
    )


@pytest.mark.asyncio
@respx.mock
async def test_lost_introduced_bills_trip_the_guard(tmp_path):
    """Three introduced bills missing, drafts intact: inside the record
    tolerance, but introduced bills do not go away in numbers."""
    records = [*(_intro_bill(n) for n in range(1, 6)), *(_raw_draft(i) for i in range(11, 16))]
    _install_routes(records)
    await _scrape(tmp_path, [])
    before = _snapshot_data(tmp_path)

    respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(200, json=_search_envelope(records[3:]))
    )
    with pytest.raises(ShrinkGuardError, match="2 introduced bills, fewer than the 5"):
        await _scrape(tmp_path, [])
    assert _snapshot_data(tmp_path) == before


@pytest.mark.asyncio
@respx.mock
async def test_a_repeated_row_does_not_freeze_the_session(tmp_path):
    """bill_count is the rows returned, so a response that repeats an
    introduced bill (a page shift upstream) records a count one too high.
    The correct answers that follow are below it and must still be written:
    a tripped run writes nothing, so nothing would ever lower the count."""
    good = _shrink_fixture()
    _install_routes(good)
    await _scrape(tmp_path, [])

    shifted = [good[0], good[1], good[1], *good[2:-1]]  # HB 2 twice, a draft missed
    respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(200, json=_search_envelope(shifted))
    )
    await _scrape(tmp_path, [])
    sessions_path = tmp_path / "sessions.json"
    assert json.loads(sessions_path.read_text())[str(SESSION_ORDINAL)]["bill_count"] == 3

    respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(200, json=_search_envelope(good))
    )
    for _ in range(2):
        summary = await _scrape(tmp_path, [])
        assert summary["total_drafts"] == 5
    assert json.loads(sessions_path.read_text())[str(SESSION_ORDINAL)]["bill_count"] == 2


@pytest.mark.asyncio
@respx.mock
async def test_record_loss_within_tolerance_passes(tmp_path):
    """A draft really withdrawn upstream is a small drop, and is recorded."""
    records = _shrink_fixture()
    _install_routes(records)
    await _scrape(tmp_path, [])

    respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(200, json=_search_envelope(records[:-1]))
    )
    summary = await _scrape(tmp_path, [])
    assert summary["total_drafts"] == 4
    drafts = json.loads((tmp_path / "raw" / str(SESSION_ORDINAL) / "drafts.json").read_text())
    assert [d["lc_identifier"] for d in drafts] == ["LC0011", "LC0012", "LC0013", "LC0014"]
    removed = [e for e in _changelog_entries(tmp_path) if e["change_type"] == "draft_removed"]
    assert [e["bill_key"] for e in removed] == ["LC0015"]
    assert json.loads((tmp_path / "sessions.json").read_text())[str(SESSION_ORDINAL)]["draft_count"] == 4


@pytest.mark.asyncio
@respx.mock
async def test_allow_shrink_accepts_a_real_removal(tmp_path):
    """The operator's override, for records upstream really removed. (Not for
    a session that moved to the archive: that is a plane flip, RUNBOOK
    section 8, and the live snapshot stays as it is.)"""
    _install_routes(_shrink_fixture())
    await _scrape(tmp_path, [])

    respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(200, json={"content": [], "totalElements": 0})
    )
    respx.get(LEGISLATORS_URL).mock(return_value=httpx.Response(200, json=[]))
    summary = await run_scrape(
        session_ordinal=SESSION_ORDINAL,
        session_id=SESSION_ID,
        legislature_id=LEGISLATURE_ID,
        session_name="2025 Test Session",
        data_root=tmp_path,
        allow_shrink=True,
    )
    assert summary["total_elements"] == 0 and summary["total_drafts"] == 0
    assert json.loads((tmp_path / "raw" / str(SESSION_ORDINAL) / "drafts.json").read_text()) == []
    entry = json.loads((tmp_path / "sessions.json").read_text())[str(SESSION_ORDINAL)]
    assert entry["bill_count"] == 0 and entry["draft_count"] == 0


@pytest.mark.asyncio
@respx.mock
async def test_first_scrape_of_a_session_is_not_guarded(tmp_path):
    """No sessions.json at all, and one holding only other sessions: both are
    a first scrape, which has nothing to shrink from, even when empty."""
    _install_routes([])
    respx.get(LEGISLATORS_URL).mock(return_value=httpx.Response(200, json=[]))
    assert not (tmp_path / "sessions.json").exists()
    summary = await _scrape(tmp_path, [])
    assert summary["total_elements"] == 0 and summary["total_drafts"] == 0

    other = tmp_path / "other"
    other.mkdir()
    (other / "sessions.json").write_text(
        json.dumps({"20231": {"plane": "archive", "bill_count": 1698}})
    )
    await _scrape(other, [])
    sessions = json.loads((other / "sessions.json").read_text())
    assert sessions["20231"]["bill_count"] == 1698
    assert sessions[str(SESSION_ORDINAL)]["bill_count"] == 0


@respx.mock
def test_cli_empty_search_response_exits_3_and_writes_nothing(tmp_path, monkeypatch):
    """End to end through main(): the guard's exit code is the roster gate's,
    not 40 and not a crash's 1, and the data directory is untouched."""
    monkeypatch.setattr(scrape_live, "load_session_config", lambda: _TWO_LIVE)
    _install_routes(_shrink_fixture())
    args = ["--session-ordinal", str(SESSION_ORDINAL)]
    assert scrape_live.main(args, data_root=tmp_path) == 0
    before = _snapshot_data(tmp_path)

    respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(200, json={"content": [], "totalElements": 0})
    )
    assert scrape_live.main(args, data_root=tmp_path) == 3
    assert _snapshot_data(tmp_path) == before

    respx.get(LEGISLATORS_URL).mock(return_value=httpx.Response(200, json=[]))
    assert scrape_live.main([*args, "--allow-shrink"], data_root=tmp_path) == 0
    assert json.loads((tmp_path / "raw" / str(SESSION_ORDINAL) / "drafts.json").read_text()) == []
