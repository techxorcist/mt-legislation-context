"""Offline tests: parse real captured fixtures through the normalize layer.

No network. Fixtures live in tests/fixtures/live/ (see that dir's README).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from pipeline.normalize.from_live import (
    RosterSanityError,
    bill_from_live,
    status_vote_links,
    check_roster_fields,
    check_roster_sanity,
    committees_from_live,
    hearings_from_live,
    legislator_from_live,
    legislators_from_live,
    serves_session,
    staff_from_live,
    staff_member_from_live,
    votes_from_live,
)
from pipeline.normalize.schema import (
    CanonicalBill,
    CanonicalCommittee,
    CanonicalVote,
)

FIXTURES = Path(__file__).parent / "fixtures" / "live"
SESSION_ORDINAL = 20251

# H/S + (Bill/Resolution/Joint/Concurrent) + number, e.g. "HB 324", "SJ 3".
BILL_KEY_RE = re.compile(r"^[HS][BRJC] \d+$")
# "HD 42" / "SD 13"
DISTRICT_RE = re.compile(r"^[HS]D \d+$")


def _load(name: str) -> object:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def bills_search() -> dict:
    return _load("bills_search.json")


@pytest.fixture
def bill_detail() -> dict:
    return _load("bill_detail.json")


# --- Bills ---------------------------------------------------------------


def test_every_search_bill_normalizes(bills_search):
    bills = [bill_from_live(b, SESSION_ORDINAL) for b in bills_search["content"]]
    assert bills, "fixture should contain bills"
    for bill in bills:
        assert isinstance(bill, CanonicalBill)
        assert BILL_KEY_RE.match(bill.key), bill.key
        assert bill.key == f"{bill.bill_type} {bill.bill_number}"
        assert isinstance(bill.bill_number, int)
        assert isinstance(bill.api_bill_id, int)
        assert bill.session_ordinal == SESSION_ORDINAL
        assert bill.title
        assert bill.lc_identifier.startswith("LC")


def test_bill_actions_sorted_by_date_then_id(bill_detail):
    bill = bill_from_live(bill_detail, SESSION_ORDINAL)
    assert bill.actions, "rich bill should have actions"
    keys = [(a.date, str(a.id)) for a in bill.actions]
    assert keys == sorted(keys)


def test_bill_subjects_are_plain_strings(bill_detail):
    bill = bill_from_live(bill_detail, SESSION_ORDINAL)
    assert all(isinstance(s, str) for s in bill.subjects)


def test_bill_vote_requirements_from_subject_vote_majority_type(bills_search):
    bills = [bill_from_live(b, SESSION_ORDINAL) for b in bills_search["content"]]
    with_reqs = [b for b in bills if b.vote_requirements]
    assert with_reqs, "fixture bills should carry subject voteMajorityType"
    for bill in with_reqs:
        assert bill.vote_requirements == sorted(set(bill.vote_requirements))
        assert all(isinstance(r, str) for r in bill.vote_requirements)


def test_bill_carries_committee_id_on_some_action(bill_detail):
    bill = bill_from_live(bill_detail, SESSION_ORDINAL)
    assert any(a.committee_id is not None for a in bill.actions)


def test_missing_required_field_raises_validation_error(bill_detail):
    broken = json.loads(json.dumps(bill_detail))
    del broken["billNumber"]  # bill_number is a required int
    with pytest.raises(ValidationError):
        bill_from_live(broken, SESSION_ORDINAL)


# --- August 2026 fields: result, stage, chapter, vote link -----------------
#
# bill_detail_2026.json / votes_2026.json / executive_actions_2026.json are
# SB 163 (bill id 8, Chapter 345) as served on 2026-10-12, after the live plane
# moved outcomes into ``result`` and marked the fields in #46 deprecated.


@pytest.fixture
def bill_2026() -> dict:
    return _load("bill_detail_2026.json")


def test_actions_carry_result_and_stage(bill_2026):
    bill = bill_from_live(bill_2026, SESSION_ORDINAL)
    by_id = {a.id: a for a in bill.actions}
    report = by_id[42906]  # the mis-keyed committee report from #44
    assert report.description == "(H) Committee Report"
    assert report.result == "BILL_NOT_CONCURRED_AS_AMENDED"
    assert report.stage == "Progress Stopped"
    # Phase 3: the deprecated code-level category is no longer carried; the
    # classifier resolves the category from the legacy key and house instead.
    assert report.progress_category is None
    # scheduling rows have a stage but no outcome
    sched = next(a for a in bill.actions if "Scheduled for 2nd Reading" in a.description)
    assert sched.result is None and sched.stage is not None
    assert sum(1 for a in bill.actions if a.result) == 10


def test_pre_change_fixture_still_normalizes_with_result_none_or_enum(bill_detail):
    bill = bill_from_live(bill_detail, SESSION_ORDINAL)
    assert all(a.result is None or a.result.isupper() for a in bill.actions)


def test_chapter_number_from_session_law_chapter(bill_2026, bill_detail):
    assert bill_from_live(bill_2026, SESSION_ORDINAL).chapter_number == "345"
    # the deprecated flat field is no longer read: removing it changes nothing
    stripped = json.loads(json.dumps(bill_2026))
    del stripped["sessionLawChapterNumber"]
    assert bill_from_live(stripped, SESSION_ORDINAL).chapter_number == "345"
    # and a bill without a chapter stays None
    unchaptered = json.loads(json.dumps(bill_2026))
    unchaptered["sessionLawChapter"] = None
    assert bill_from_live(unchaptered, SESSION_ORDINAL).chapter_number is None


def test_status_vote_links_follow_bill_status_vote(bill_2026):
    links = status_vote_links(bill_2026)
    assert links == {309: 27058, 381: 28070, 2537: 60934, 2556: 61689, 2924: 67167, 2993: 68093}
    assert status_vote_links({}) == {}
    assert status_vote_links({"draft": {"billStatuses": [{"id": 1, "vote": None}]}}) == {}


def test_floor_votes_link_through_forward_map_and_fall_back(bill_2026, caplog):
    raw_votes = _load("votes_2026.json")
    links = status_vote_links(bill_2026)
    with caplog.at_level("INFO", logger="pipeline.normalize.from_live"):
        votes = votes_from_live(raw_votes, [], "SB 163", SESSION_ORDINAL, status_links=links)
    assert {v.id: v.bill_status_id for v in votes} == links
    assert "deprecated Vote.billStatus" not in caplog.text

    # No forward map: every vote falls back to the deprecated back-reference,
    # which on this bill agrees with the forward link, and each fallback is logged.
    caplog.clear()
    with caplog.at_level("INFO", logger="pipeline.normalize.from_live"):
        fallback = votes_from_live(raw_votes, [], "SB 163", SESSION_ORDINAL)
    assert {v.id: v.bill_status_id for v in fallback} == links
    assert caplog.text.count("deprecated Vote.billStatus") == len(raw_votes)

    # A vote missing from both has no link and is not logged.
    orphan = json.loads(json.dumps(raw_votes[:1]))
    orphan[0]["billStatus"] = None
    caplog.clear()
    with caplog.at_level("INFO", logger="pipeline.normalize.from_live"):
        out = votes_from_live(orphan, [], "SB 163", SESSION_ORDINAL, status_links={})
    assert out[0].bill_status_id is None
    assert caplog.text == ""


def test_votes_come_out_in_a_stable_order_regardless_of_served_order():
    """The API serves executive actions in no stable order (two swapped on
    2026-10-14 and rewrote 862 identical vote files). Floor first, then
    committee, each ascending by id, whatever order the payloads arrive in."""
    raw_votes = _load("votes_2026.json")
    execs = _load("executive_actions_2026.json")
    # One real exec action plus a synthetic second one with a smaller id.
    second = json.loads(json.dumps(execs[0]))
    second["id"] = 5
    forward = votes_from_live(raw_votes, [execs[0], second], "SB 163", SESSION_ORDINAL)
    reversed_in = votes_from_live(list(reversed(raw_votes)), [second, execs[0]], "SB 163", SESSION_ORDINAL)
    assert [(v.source, v.id) for v in forward] == [(v.source, v.id) for v in reversed_in]
    floor_ids = [v.id for v in forward if v.source == "floor"]
    assert floor_ids == sorted(floor_ids)
    assert [v.id for v in forward if v.source == "committee"] == [5, 883]
    # Empty inputs still return an (empty) list.
    assert votes_from_live([], [], "SB 163", SESSION_ORDINAL) == []


def test_committee_votes_2026_keep_exec_action_link():
    execs = _load("executive_actions_2026.json")
    votes = votes_from_live([], execs, "SB 163", SESSION_ORDINAL)
    assert [(v.id, v.bill_status_id, len(v.ballots)) for v in votes] == [(883, 26479, 13)]


# --- Votes ---------------------------------------------------------------


def test_floor_votes_from_live(bill_detail):
    raw_votes = _load("votes.json")
    votes = votes_from_live(raw_votes, [], "HB 324", SESSION_ORDINAL)
    assert votes
    for v in votes:
        assert isinstance(v, CanonicalVote)
        assert v.source == "floor"
        assert v.bill_key == "HB 324"
        assert v.ballots, "floor vote should carry ballots"
        assert all(b.vote for b in v.ballots)


def test_committee_votes_from_exec_actions():
    exec_actions = _load("executive_actions.json")
    votes = votes_from_live([], exec_actions, "HB 324", SESSION_ORDINAL)
    assert votes, "exec actions with legislatorVotes become committee votes"
    for v in votes:
        assert v.source == "committee"
        assert v.ballots
        assert all(b.legislator_id and b.vote for b in v.ballots)
    # exec-action ids are their own namespace vs floor-vote ids
    exec_ids = {a["id"] for a in exec_actions}
    assert {v.id for v in votes} <= exec_ids


def test_votes_empty_inputs_return_empty():
    assert votes_from_live([], [], "HB 1", SESSION_ORDINAL) == []


# --- Hearings ------------------------------------------------------------


def test_hearings_from_live():
    raw = _load("hearings.json")
    hearings = hearings_from_live(raw, "HB 324", SESSION_ORDINAL)
    assert hearings
    for h in hearings:
        assert h.bill_key == "HB 324"
        assert h.committee_id is not None
        assert h.committee_name
        assert h.date is not None


def test_hearings_empty_returns_empty():
    assert hearings_from_live([], "HB 1", SESSION_ORDINAL) == []


# --- Legislators ---------------------------------------------------------


def test_legislators_from_live():
    raw = _load("legislators.json")
    legs = [legislator_from_live(x) for x in raw]
    assert legs
    chambers = set()
    for leg in legs:
        assert leg.display_name == f"{leg.first_name} {leg.last_name}"
        assert DISTRICT_RE.match(leg.district), leg.district
        chambers.add(leg.chamber)
    assert {"HOUSE", "SENATE"} <= chambers  # slice preserved both


def test_legislators_from_live_filters_non_serving():
    """The roster is filtered to legislators whose service interval overlaps the
    session window -- stale records (term ended before the session opened) that
    the raw ``/legislators`` endpoint still returns are dropped, even though they
    carry a matching ``sessionMembership``."""
    raw = _load("legislators.json")
    kept = legislators_from_live(raw, SESSION_ORDINAL)
    kept_ids = {leg.id for leg in kept}
    # ids 1,2,3,5,7 all have endDate 2024-12-31 (< 2025-01-06 session start):
    # a matching membership is NOT enough; the interval must overlap.
    assert kept_ids == {4, 6, 8}
    # every kept row still overlaps and both chambers survive
    assert {leg.chamber for leg in kept} == {"HOUSE", "SENATE"}
    # one district per kept legislator (no double-booking after the filter)
    assert len({leg.district for leg in kept}) == len(kept)


def test_serves_session_rules():
    raw = {leg["id"]: leg for leg in _load("legislators.json")}
    # Ended before the session opened -> not serving despite the membership.
    assert serves_session(raw[1], SESSION_ORDINAL) is False
    # Active term overlapping the window -> serving.
    assert serves_session(raw[4], SESSION_ORDINAL) is True
    # No membership for a different ordinal -> not serving.
    assert serves_session(raw[4], 20231) is False


# --- The 2026-12-16 payload: term fields nested under legislativeTerms -----

_TERM_FIELDS = (
    "chamber", "district", "politicalParty", "startDate", "endDate",
    "electionStatus", "legislature", "position",
)


def _nested(flat: dict) -> dict:
    """Reshape a flat (pre-2026-12-16) raw legislator into the nested payload."""
    person = {k: v for k, v in flat.items() if k not in _TERM_FIELDS}
    person["legislativeTerms"] = [
        {"id": flat["id"], **{k: flat.get(k) for k in _TERM_FIELDS}}
    ]
    return person


def test_nested_payload_normalizes_like_the_flat_one():
    """Same people, same roster, same party / chamber / district, whichever
    shape upstream serves."""
    flat = _load("legislators.json")
    nested = [_nested(x) for x in flat]
    assert all("chamber" not in x and "district" not in x for x in nested)

    assert legislators_from_live(nested, SESSION_ORDINAL) == legislators_from_live(
        flat, SESSION_ORDINAL
    )
    assert [legislator_from_live(x) for x in nested] == [
        legislator_from_live(x) for x in flat
    ]
    by_id = {x["id"]: x for x in nested}
    assert serves_session(by_id[1], SESSION_ORDINAL) is False
    assert serves_session(by_id[4], SESSION_ORDINAL) is True


def test_term_overlapping_the_session_is_the_one_read():
    """A legislator who changed chambers: each session reads its own term."""
    def membership(ordinal, start, end):
        return {
            "session": {"ordinals": ordinal, "startDate": start, "sineDieDate": end}
        }

    raw = {
        "id": 9, "firstName": "Pat", "lastName": "Roe",
        "sessionMemberships": [
            membership("20231", "2023-01-02", "2023-05-02"),
            membership("20251", "2025-01-06", "2025-04-30"),
        ],
        "legislativeTerms": [
            {
                "chamber": "HOUSE", "district": {"chamber": "HOUSE", "number": 5},
                "politicalParty": {"code": "D"},
                "startDate": "2022-11-08", "endDate": "2024-12-31",
            },
            {
                "chamber": "SENATE", "district": {"chamber": "SENATE", "number": 3},
                "politicalParty": {"code": "D"},
                "startDate": "2025-01-01", "endDate": None,
            },
        ],
    }
    old, new = legislator_from_live(raw, 20231), legislator_from_live(raw, 20251)
    assert (old.chamber, old.district) == ("HOUSE", "HD 5")
    assert (new.chamber, new.district) == ("SENATE", "SD 3")
    # No session named: the newest term.
    assert legislator_from_live(raw).district == "SD 3"


def test_roster_field_gate_trips_on_a_hollow_roster():
    """The failure the count gate cannot see: every legislator present, none
    with a chamber or district. This is what the pre-fix normalizer produced
    from the nested payload."""
    hollow = [
        legislator_from_live({k: v for k, v in x.items() if k not in _TERM_FIELDS})
        for x in _load("legislators.json")
    ]
    assert hollow and all(leg.chamber is None for leg in hollow)
    with pytest.raises(RosterSanityError, match="no chamber"):
        check_roster_fields(hollow, SESSION_ORDINAL)


def test_roster_field_gate_passes_a_real_roster_and_an_empty_one():
    nested = [_nested(x) for x in _load("legislators.json")]
    check_roster_fields(legislators_from_live(nested, SESSION_ORDINAL), SESSION_ORDINAL)
    check_roster_fields([], 20271)  # pre-session: the count gate's business


def _membership_rows(n: int, ordinal: str = "20251") -> list[dict]:
    """n minimal raw rows each carrying a sessionMembership for `ordinal`."""
    return [
        {"id": i, "sessionMemberships": [{"session": {"ordinals": ordinal}}]}
        for i in range(n)
    ]


def test_roster_sanity_gate_trips_on_small_regular_roster():
    """A regular session filtered below 140 must fail loudly, even when the
    drop fraction alone looks fine (payload shape change failing closed)."""
    raw = _membership_rows(100)
    with pytest.raises(RosterSanityError, match="< 140"):
        check_roster_sanity(raw, kept_count=100, session_ordinal=20251)
    # ...but the same numbers pass for a SPECIAL session (ordinal not ending 1),
    # where a smaller roster is legitimate and only the drop check applies.
    check_roster_sanity(
        _membership_rows(100, "20272"), kept_count=100, session_ordinal=20272
    )


def test_roster_sanity_gate_trips_on_large_drop():
    """Dropping >50% of membership-matching rows must fail loudly, even when
    the absolute roster count clears the 140 floor."""
    raw = _membership_rows(400)
    with pytest.raises(RosterSanityError, match="kept 150 of 400"):
        check_roster_sanity(raw, kept_count=150, session_ordinal=20251)


def test_roster_sanity_gate_passes_current_corpus_shape():
    """The real 2025 proportions (206 membership-matching -> 157 kept) pass."""
    raw = _membership_rows(206)
    check_roster_sanity(raw, kept_count=157, session_ordinal=20251)


def test_roster_sanity_gate_waives_floor_before_session_opens(caplog):
    """The 2027 pre-session shape (October 2026): the API lists the session
    and its LC drafts, but no introduced bills and no legislator carries a
    20271 membership. That is not drift, so the floor is waived — loudly."""
    with caplog.at_level("WARNING", logger="pipeline.normalize.from_live"):
        check_roster_sanity([], kept_count=0, session_ordinal=20271, introduced_bills=0)
    assert any("no introduced bills" in rec.message for rec in caplog.records)


def test_roster_sanity_gate_floor_returns_with_first_introduced_bill():
    """Introduced bills with a missing roster IS a red flag: ballots would
    orphan. One bill is enough to make the floor a hard gate again."""
    with pytest.raises(RosterSanityError, match="< 140"):
        check_roster_sanity([], kept_count=0, session_ordinal=20271, introduced_bills=1)
    # Callers that do not know the bill count keep the strict behaviour.
    with pytest.raises(RosterSanityError, match="< 140"):
        check_roster_sanity([], kept_count=0, session_ordinal=20271)


def test_roster_sanity_gate_drop_check_is_never_waived():
    """A roster that exists upstream but is mostly filtered out is shape drift
    whether or not bills have been introduced."""
    raw = _membership_rows(200, "20271")
    with pytest.raises(RosterSanityError, match="kept 40 of 200"):
        check_roster_sanity(raw, kept_count=40, session_ordinal=20271, introduced_bills=0)


def test_serves_session_keeps_both_midsession_replacement():
    """A genuine mid-session replacement (both members' intervals overlap the
    window) must keep BOTH -- their ballots each have to resolve."""
    window = {
        "session": {
            "ordinals": "20251",
            "startDate": "2025-01-06T00:00:00",
            "sineDieDate": "2025-04-30T14:30:00",
        }
    }
    outgoing = {
        "id": 139, "firstName": "Ron", "lastName": "Marshall",
        "chamber": "HOUSE", "district": {"chamber": "HOUSE", "number": 87},
        "startDate": "2024-11-05", "endDate": "2025-03-03",
        "sessionMemberships": [window],
    }
    incoming = {
        "id": 307, "firstName": "Terry", "lastName": "Nelson",
        "chamber": "HOUSE", "district": {"chamber": "HOUSE", "number": 87},
        "startDate": "2025-03-10", "endDate": "2026-11-03",
        "sessionMemberships": [window],
    }
    assert serves_session(outgoing, 20251) is True
    assert serves_session(incoming, 20251) is True
    kept = legislators_from_live([outgoing, incoming], 20251)
    assert {leg.id for leg in kept} == {139, 307}


# --- Committees ----------------------------------------------------------


def test_committees_from_live():
    standing = _load("standing_committees.json")
    non_standing = _load("non_standing_committees.json")
    committees = committees_from_live(standing, non_standing)
    assert committees
    by_type = {c.committee_type for c in committees}
    assert by_type == {"standing", "non_standing"}
    for c in committees:
        assert isinstance(c, CanonicalCommittee)
        assert c.name
    standing_c = [c for c in committees if c.committee_type == "standing"]
    assert any(c.members for c in standing_c)
    assert all(c.chamber for c in standing_c)


# --- Drafter / fiscal analyst / carrier and staff (#71) -------------------


def test_bill_people_fields_map_from_live(bill_detail, bill_2026):
    bill = bill_from_live(bill_detail, SESSION_ORDINAL)
    assert bill.drafter_staff_id == 127  # bill.drafterStaffMemberId
    assert bill.carrier_id == 97  # bill.carrierId (a legislator id)
    assert bill.fiscal_analyst_staff_id is None  # draft.fiscalAnalystId null
    # requester survives too, and is NOT the drafter (typed by requesterType).
    assert bill.requester_type == bill_detail["draft"]["requesterType"]

    newer = bill_from_live(bill_2026, SESSION_ORDINAL)
    assert newer.drafter_staff_id == 25
    assert newer.carrier_id is None


def test_bill_people_fields_none_when_absent(bill_detail):
    raw = json.loads(json.dumps(bill_detail))
    raw.pop("drafterStaffMemberId", None)
    raw.pop("carrierId", None)
    raw["draft"].pop("fiscalAnalystId", None)
    bill = bill_from_live(raw, SESSION_ORDINAL)
    assert (bill.drafter_staff_id, bill.fiscal_analyst_staff_id, bill.carrier_id) == (
        None,
        None,
        None,
    )


def test_fiscal_analyst_maps_when_present(bill_detail):
    raw = json.loads(json.dumps(bill_detail))
    raw["draft"]["fiscalAnalystId"] = 40
    assert bill_from_live(raw, SESSION_ORDINAL).fiscal_analyst_staff_id == 40


def _staff_row(staff_id, first, last, **extra):
    row = {
        "id": staff_id,
        "firstName": first,
        "lastName": last,
        "displayName": None,
        "title": "Legislative Attorney",
        "emailAddress": "someone@example.invalid",
        "chamber": None,
        "startDate": "2019-07-01T00:00:00",
        "endDate": None,
    }
    row.update(extra)
    return row


def test_staff_member_builds_display_name_and_drops_email():
    member = staff_member_from_live(_staff_row(1298, "Maddie ", "  Krezowski"))
    assert member.display_name == "Maddie Krezowski"
    assert member.first_name == "Maddie" and member.last_name == "Krezowski"
    assert member.start_date == "2019-07-01" and member.end_date is None
    dumped = member.to_json_dict()
    assert "emailAddress" not in dumped and "email" not in json.dumps(dumped)


def test_staff_member_double_space_inside_a_name_part_collapses():
    member = staff_member_from_live(_staff_row(5, "Maddie  Lee", "Krezowski"))
    assert member.display_name == "Maddie Lee Krezowski"


def test_staff_member_nameless_row_is_a_drift_alarm():
    with pytest.raises(ValidationError):
        staff_member_from_live(_staff_row(9, None, None))


def test_staff_from_live_skips_invalid_rows_instead_of_raising(caplog):
    """One nameless or id-less row in the (every-session) staff table must not
    stop the bill scrape: it is logged and skipped, the rest survive."""
    raw = [
        _staff_row(58, "Julie", "Johnson"),
        _staff_row(9, None, None),
        _staff_row(None, "No", "Id"),
    ]
    with caplog.at_level("WARNING", logger="pipeline.normalize.from_live"):
        staff = staff_from_live(raw, SESSION_ORDINAL)
    assert [s.id for s in staff] == [58]
    assert "skipping staff row id=9" in caplog.text
    assert "skipping staff row id=None" in caplog.text


def test_staff_from_live_keeps_duplicate_people_unfiltered():
    raw = [
        _staff_row(1301, "Jameson", "Walker"),
        _staff_row(127, "Jameson", "Walker"),
        _staff_row(58, "Julie", "Johnson", endDate="2020-01-01"),
    ]
    staff = staff_from_live(raw, SESSION_ORDINAL)
    # No session filter, no de-duplication; sorted by id for a stable file.
    assert [s.id for s in staff] == [58, 127, 1301]
    assert staff[1].display_name == staff[2].display_name == "Jameson Walker"
    assert staff_from_live([], SESSION_ORDINAL) == []
    assert staff_from_live(None, SESSION_ORDINAL) == []


def test_legislator_display_name_whitespace_collapses():
    leg = legislator_from_live(
        {"id": 1, "firstName": "Gayle ", "lastName": " Lammers", "displayName": None}
    )
    assert leg.display_name == "Gayle Lammers"
    leg = legislator_from_live(
        {"id": 2, "firstName": "Gayle", "lastName": "Lammers",
         "displayName": " Gayle  Lammers "}
    )
    assert leg.display_name == "Gayle Lammers"
