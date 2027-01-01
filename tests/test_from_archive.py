"""Offline tests: parse the real captured archive fixture through the archive
normalize layer. No network. Fixture: tests/fixtures/archive/ (see PROBE-NOTES).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from pipeline.normalize.from_archive import (
    bill_from_archive,
    is_introduced_bill,
    staff_from_archive,
)
from pipeline.normalize.schema import CanonicalBill

FIXTURES = Path(__file__).parent / "fixtures" / "archive"
SESSION_ORDINAL = 20231

BILL_KEY_RE = re.compile(r"^[HS][BRJC] \d+$")


def _search_content() -> list[dict]:
    env = json.loads((FIXTURES / "bills-search-page.json").read_text(encoding="utf-8"))
    return env["bills"]["content"]


@pytest.fixture
def content() -> list[dict]:
    return _search_content()


# --- Introduced filter ---------------------------------------------------


def test_unintroduced_drafts_are_detected(content):
    # The captured page has exactly one NoBillType draft (LC0216): no billType,
    # no billNumber. Everything else is an introduced bill.
    introduced = [b for b in content if is_introduced_bill(b)]
    drafts = [b for b in content if not is_introduced_bill(b)]
    assert len(drafts) == 1
    assert drafts[0]["id"]["billDraftNumber"] == "LC0216"
    assert len(introduced) == len(content) - 1


# --- Bills ---------------------------------------------------------------


def test_every_introduced_bill_normalizes(content):
    bills = [
        bill_from_archive(b, SESSION_ORDINAL)
        for b in content
        if is_introduced_bill(b)
    ]
    assert bills
    for bill in bills:
        assert isinstance(bill, CanonicalBill)
        assert BILL_KEY_RE.match(bill.key), bill.key
        assert bill.key == f"{bill.bill_type} {bill.bill_number}"
        assert isinstance(bill.bill_number, int)
        assert bill.session_ordinal == SESSION_ORDINAL
        assert bill.title
        # Archive has no int bill id; the stable id is the draft number.
        assert isinstance(bill.api_bill_id, str)
        assert bill.api_bill_id.startswith("LC")
        assert bill.lc_identifier == bill.api_bill_id


def _bill(content, key: str) -> CanonicalBill:
    for b in content:
        if f"{b.get('billType')} {b.get('billNumber')}" == key:
            return bill_from_archive(b, SESSION_ORDINAL)
    raise AssertionError(f"{key} not in fixture")


def test_chapter_number_mapped_as_string(content):
    bill = _bill(content, "SB 101")  # LC0210, chapter 237
    assert bill.chapter_number == "237"


def test_chapter_absent_is_none(content):
    bill = _bill(content, "SB 305")  # LC0209, not enacted
    assert bill.chapter_number is None


def test_subjects_are_plain_strings(content):
    bill = _bill(content, "SB 305")
    assert bill.subjects == ["Fish and Wildlife"]


def test_sponsor_id_is_entity_sequence(content):
    bill = _bill(content, "SB 305")
    assert bill.sponsor_id == 12922  # McGillvray's entityIdSequence


# --- Actions -------------------------------------------------------------


def test_actions_sorted_by_date_then_id(content):
    bill = _bill(content, "SB 305")
    assert bill.actions
    keys = [(a.date, str(a.id)) for a in bill.actions]
    assert keys == sorted(keys)


def test_action_fields_shaped(content):
    bill = _bill(content, "SB 305")
    for a in bill.actions:
        assert isinstance(a.code, str)
        assert a.description
        assert a.id  # synthetic, always present
        # archive supplies neither of these
        assert a.action_weight is None
        assert a.committee_id is None


def test_action_vote_tallies_parsed(content):
    # SB 305 (LC0209) carries yesVotes "10" / noVotes "2" on its
    # "(S) Tabled in Committee" action; all other rows have null tallies.
    bill = _bill(content, "SB 305")
    tabled = [a for a in bill.actions if "Tabled in Committee" in a.description]
    assert len(tabled) == 1
    assert tabled[0].vote_yes == 10
    assert tabled[0].vote_no == 2
    rest = [a for a in bill.actions if a is not tabled[0]]
    assert all(a.vote_yes is None and a.vote_no is None for a in rest)


def test_action_vote_tally_malformed_is_none(content):
    raw = json.loads(json.dumps(next(b for b in content if is_introduced_bill(b))))
    raw["billActions"][0]["yesVotes"] = "not-a-number"
    raw["billActions"][0]["noVotes"] = ""
    bill = bill_from_archive(raw, SESSION_ORDINAL)
    # the mutated action still normalizes, tallies -> None
    assert all(a.vote_yes is None or isinstance(a.vote_yes, int) for a in bill.actions)
    mutated_date = raw["billActions"][0]["date"]
    hit = [a for a in bill.actions if a.date.isoformat() == mutated_date]
    assert hit and hit[0].vote_yes is None and hit[0].vote_no is None


def test_action_chamber_derived_from_prefix(content):
    bill = _bill(content, "SB 305")
    chambers = {a.description[:3]: a.chamber for a in bill.actions}
    assert chambers.get("(S)") == "SENATE"
    assert chambers.get("(C)") is None  # council/drafting rows carry no chamber


def test_action_ids_deterministic_and_unique_within_bill(content):
    for raw in content:
        if not is_introduced_bill(raw):
            continue
        bill = bill_from_archive(raw, SESSION_ORDINAL)
        ids = [a.id for a in bill.actions]
        # Unique within the bill, even for repeated code@date pairs (the
        # synthetic id carries a per-occurrence suffix).
        assert len(ids) == len(set(ids)), bill.key
        # Re-normalizing the same raw yields identical ids (pure function).
        again = [a.id for a in bill_from_archive(raw, SESSION_ORDINAL).actions]
        assert ids == again


def test_action_id_suffix_disambiguates_duplicate_code_date(content):
    raw = json.loads(json.dumps(next(b for b in content if is_introduced_bill(b))))
    # Force two identical code@date rows.
    raw["billActions"] = [raw["billActions"][0], json.loads(json.dumps(raw["billActions"][0]))]
    bill = bill_from_archive(raw, SESSION_ORDINAL)
    ids = [a.id for a in bill.actions]
    assert len(ids) == 2 and len(set(ids)) == 2


# --- Drift alarm ---------------------------------------------------------


def test_missing_required_title_raises(content):
    raw = json.loads(json.dumps(content[0]))
    del raw["shortTitle"]  # title is required
    with pytest.raises(ValidationError):
        bill_from_archive(raw, SESSION_ORDINAL)


# --- Drafter (#71) --------------------------------------------------------


def test_drafter_staff_id_from_first_drafter(content):
    raw = next(b for b in content if is_introduced_bill(b) and b.get("drafters"))
    bill = bill_from_archive(raw, SESSION_ORDINAL)
    assert bill.drafter_staff_id == raw["drafters"][0]["lawEntity"]["entityIdSequence"]
    # Not carried on the archive plane.
    assert bill.fiscal_analyst_staff_id is None and bill.carrier_id is None


@pytest.mark.parametrize("drafters", [[], None, [{"lawEntity": None}]])
def test_drafter_staff_id_none_without_drafters(content, drafters):
    raw = dict(next(b for b in content if is_introduced_bill(b)))
    raw["drafters"] = drafters
    assert bill_from_archive(raw, SESSION_ORDINAL).drafter_staff_id is None


def test_staff_from_archive_synthesises_one_row_per_entity():
    def bill(*entities):
        return {"drafters": [{"lawEntity": e, "legislator": None} for e in entities]}

    raws = [
        bill({"entityIdSequence": 14261, "firstName": "Joe", "lastName": "Kolman"}),
        bill(
            {"entityIdSequence": 14261, "firstName": "Joe", "lastName": "Kolman"},
            {"entityIdSequence": 7, "firstName": "Maddie ", "lastName": " Krezowski"},
        ),
        bill({"entityIdSequence": 8, "firstName": None, "lastName": None}),  # nameless
        bill({"entityIdSequence": None, "firstName": "No", "lastName": "Id"}),
        {"drafters": None},
        {},
    ]
    staff = staff_from_archive(raws)
    assert [(s.id, s.display_name, s.title) for s in staff] == [
        (7, "Maddie Krezowski", None),
        (14261, "Joe Kolman", None),
    ]
    assert staff_from_archive([]) == []


def test_staff_from_archive_matches_fixture_drafters(content):
    introduced = [b for b in content if is_introduced_bill(b)]
    ids = {s.id for s in staff_from_archive(introduced)}
    for raw in introduced:
        bill = bill_from_archive(raw, SESSION_ORDINAL)
        if bill.drafter_staff_id is not None:
            assert bill.drafter_staff_id in ids
