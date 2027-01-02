"""Tests for pipeline.derive.classify_actions."""

from __future__ import annotations

from datetime import datetime

from pipeline.config import load_actions
from pipeline.derive.classify_actions import (
    build_action_lookup,
    classify,
    clean_description,
    collect_unmatched,
    determine_bill_holder,
)
from pipeline.normalize.schema import CanonicalAction, CanonicalBill


def _action(desc: str, chamber: str | None = None) -> CanonicalAction:
    return CanonicalAction(id=1, date=datetime(2025, 1, 1), description=desc, code="x", chamber=chamber)


def test_clean_description_strips_first_prefix_only():
    assert clean_description("(H) Introduced") == "Introduced"
    assert clean_description("(LC) Drafter Assigned") == "Drafter Assigned"
    assert clean_description("(S) Referred to Committee") == "Referred to Committee"
    # &nbsp stripped globally
    assert clean_description("(H) Foo&nbsp Bar") == "Foo Bar"


def test_first_match_wins_on_duplicate_committee_report_key():
    cfg = load_actions()
    lookup = build_action_lookup(cfg)
    # The flag-rich index-14 entry must win over the bare index-202 duplicate.
    entry = lookup["Committee Report--Bill Passed"]
    assert entry.get("committeeAction") is True
    assert entry.get("advanced") is True


def test_classify_matches_cleaned_description():
    cfg = load_actions()
    flags = classify("(H) Introduced", cfg)
    assert flags is not None
    assert flags.get("introduction") is True


def test_classify_returns_none_for_unmatched():
    cfg = load_actions()
    assert classify("(H) Some Totally Bogus Action", cfg) is None


def test_collect_unmatched_counts_cleaned_descriptions():
    cfg = load_actions()
    bill = CanonicalBill(
        key="HB 1",
        bill_type="HB",
        bill_number=1,
        session_ordinal=20251,
        api_bill_id=1,
        lc_identifier="LC1",
        title="t",
        actions=[
            _action("(H) Introduced"),
            _action("(H) Bogus Action Alpha"),
            _action("(S) Bogus Action Alpha"),
        ],
    )
    unmatched = collect_unmatched([bill], cfg)
    assert unmatched == {"Bogus Action Alpha": 2}


def test_determine_bill_holder_precedence():
    # governor action overrides chamber-derived holder
    assert determine_bill_holder("HOUSE", "Signed by Governor", {"governorAction": True}) == "governor"
    assert determine_bill_holder("SENATE", "Referred to Committee", {"committeeAction": True}) == "senate"
    assert determine_bill_holder(None, "Draft Ready", {"inDrafting": True}) == "drafter"
    assert determine_bill_holder(None, "Returned to House", {}) == "house"
    assert determine_bill_holder("HOUSE", "Chapter Number Assigned", {"secretaryOfStateAction": True, "ultimatelyPassed": True}) == "sos"


# --- the August 2026 vocabulary: translation, corrections, categories -------

import json as _json

from pipeline.config import load_legacy_keys
from pipeline.derive.classify_actions import (
    classify_bill_actions,
    floor_vote_tallies,
    house_of,
    pair_id,
    resolve_progress_category,
)
from pipeline.normalize.schema import CanonicalBallot, CanonicalVote


def _bill_with(key: str, actions: list[CanonicalAction]) -> CanonicalBill:
    return CanonicalBill(
        key=key, bill_type=key.split()[0], bill_number=int(key.split()[1]), session_ordinal=20251,
        api_bill_id=1, lc_identifier="LC1", title="t", actions=actions,
    )


def _act(aid: int, desc: str, chamber: str, result: str | None = None, day: int = 1, **kw) -> CanonicalAction:
    return CanonicalAction(id=aid, date=datetime(2025, 2, day), description=desc, code="x", chamber=chamber, result=result, **kw)


def _vote(action_id: int, yes: int, no: int) -> CanonicalVote:
    ballots = [CanonicalBallot(legislator_id=i, vote="YES") for i in range(yes)] + [
        CanonicalBallot(legislator_id=100 + i, vote="NO") for i in range(no)
    ]
    return CanonicalVote(id=action_id * 10, bill_key="SB 1", session_ordinal=20251, motion="m", chamber="HOUSE",
                         date=datetime(2025, 2, 3), bill_status_id=action_id, ballots=ballots, source="floor")


def test_house_of_and_pair_id():
    assert house_of("HOUSE", "HB 1") == "first" and house_of("SENATE", "HB 1") == "second"
    assert house_of("SENATE", "SB 1") == "first" and house_of("HOUSE", "SJ 1") == "second"
    assert house_of(None, "HB 1") == "first"
    assert pair_id("1st Reading", None) == "1st Reading|"
    assert pair_id("3rd Reading", "BILL_PASSED") == "3rd Reading|BILL_PASSED"


def test_direct_match_wins_over_the_table_and_records_no_legacy_key():
    cfg, legacy = load_actions(), load_legacy_keys()
    (ca,) = classify_bill_actions(_bill_with("HB 1", [_act(1, "(H) Introduced", "HOUSE")]), cfg, legacy)
    assert ca.matched and ca.key == "Introduced" and ca.legacy_key is None and ca.correction is None
    assert ca.progress_category == "In First House--Introduced"


def test_pair_translates_through_the_table_with_the_old_key_recorded():
    cfg, legacy = load_actions(), load_legacy_keys()
    bill = _bill_with("HB 1", [_act(1, "(H) 1st Reading", "HOUSE"), _act(2, "(H) 3rd Reading", "HOUSE", "BILL_PASSED", day=2)])
    first, third = classify_bill_actions(bill, cfg, legacy)
    assert (first.key, first.legacy_key, first.matched) == ("First Reading", "First Reading", True)
    assert (third.key, third.legacy_key) == ("3rd Reading Passed", "3rd Reading Passed")
    assert third.flags.get("finalPassage") or third.flags.get("advanced")
    assert third.progress_category == "In First House--Through 3rd Reading"


def test_unknown_pair_is_unmatched_and_keeps_the_cleaned_description():
    cfg, legacy = load_actions(), load_legacy_keys()
    (ca,) = classify_bill_actions(_bill_with("HB 1", [_act(1, "(H) 3rd Reading", "HOUSE", "BILL_TABLED")]), cfg, legacy)
    assert not ca.matched and ca.key == "3rd Reading" and ca.legacy_key is None and ca.flags == {}
    # Without the table, every August-style row is unmatched, as before Phase 2.
    (ca,) = classify_bill_actions(_bill_with("HB 1", [_act(1, "(H) 1st Reading", "HOUSE")]), cfg, None)
    assert not ca.matched


def test_committee_report_correction_needs_an_affirmative_executive_action():
    cfg, legacy = load_actions(), load_legacy_keys()
    exec_ok = _act(1, "(H) Committee Executive Action", "HOUSE", "BILL_CONCURRED_AS_AMENDED")
    report = _act(2, "(H) Committee Report", "HOUSE", "BILL_NOT_CONCURRED_AS_AMENDED", day=2)
    _, ca = classify_bill_actions(_bill_with("SB 1", [exec_ok, report]), cfg, legacy)
    # MTFP left this key bare (no flags): the point is that it is NOT failed.
    assert ca.key == "Committee Report--Bill Concurred as Amended" and not ca.flags.get("failed")
    assert ca.correction["applied"] is True and ca.correction["review"] is False
    assert ca.correction["upstream_result"] == "BILL_NOT_CONCURRED_AS_AMENDED"
    assert "executive action 1" in ca.correction["evidence"] and ca.correction["issue"] == "#44"
    assert ca.progress_category == "In Second House--Out of Committee"

    # A genuine not-concurred report (exec action negative) keeps the upstream meaning, flagged for review.
    exec_no = _act(1, "(H) Committee Executive Action", "HOUSE", "BILL_NOT_CONCURRED_AS_AMENDED")
    _, ca = classify_bill_actions(_bill_with("SB 1", [exec_no, report]), cfg, legacy)
    assert ca.key == "Committee Report--Bill Not Concurred"  # MTFP left this key bare too
    assert ca.correction["applied"] is False and ca.correction["review"] is True

    # No executive action at all: same, with the reason on the row. An executive
    # action in the other chamber does not count.
    (ca,) = classify_bill_actions(_bill_with("SB 1", [report]), cfg, legacy)
    assert ca.correction["applied"] is False and "no earlier executive action" in ca.correction["evidence"]
    other = _act(1, "(S) Committee Executive Action", "SENATE", "BILL_PASSED")
    _, ca = classify_bill_actions(_bill_with("SB 1", [other, report]), cfg, legacy)
    assert ca.correction["applied"] is False


def test_committee_report_evidence_names_what_the_floor_did_next():
    cfg, legacy = load_actions(), load_legacy_keys()
    exec_ok = _act(1, "(H) Committee Executive Action", "HOUSE", "BILL_CONCURRED_AS_AMENDED")
    report = _act(2, "(H) Committee Report", "HOUSE", "BILL_NOT_CONCURRED_AS_AMENDED", day=2)
    second = _act(3, "(H) 2nd Reading", "HOUSE", "BILL_CONCURRED_AS_AMENDED", day=3)
    # The common case: a 2nd Reading follows, two witnesses on the row.
    cas = classify_bill_actions(_bill_with("SB 1", [exec_ok, report, second]), cfg, legacy)
    assert cas[1].correction["applied"] is True
    assert cas[1].correction["evidence"].endswith("; corroborated by 2nd Reading on 2025-02-03")
    # The floor's own result does not matter (HB 155: the Senate refused the next day).
    refused = _act(3, "(H) 2nd Reading", "HOUSE", "BILL_NOT_CONCURRED", day=3)
    cas = classify_bill_actions(_bill_with("SB 1", [exec_ok, report, refused]), cfg, legacy)
    assert "corroborated by 2nd Reading on 2025-02-03" in cas[1].correction["evidence"]
    # Rereferred before the floor took it up (SB 474, SB 84); or nothing followed (SB 379).
    reref = _act(3, "(H) Rereferred to Committee", "HOUSE", day=3)
    cas = classify_bill_actions(_bill_with("SB 1", [exec_ok, report, reref, second]), cfg, legacy)
    assert cas[1].correction["applied"] is True
    assert "not corroborated: rereferred to committee on 2025-02-03" in cas[1].correction["evidence"]
    cas = classify_bill_actions(_bill_with("SB 1", [exec_ok, report]), cfg, legacy)
    assert cas[1].correction["evidence"].endswith("; not corroborated: no 2nd Reading followed in this chamber")
    # A blast motion puts an adversely reported bill on the floor (SR 59): not corroboration.
    blast = _act(3, "(H) Take from Committee; Place on 2nd Reading", "HOUSE", "MOTION_CARRIED", day=3)
    cas = classify_bill_actions(_bill_with("SB 1", [exec_ok, report, blast, second]), cfg, legacy)
    assert "followed a blast motion, so it does not corroborate" in cas[1].correction["evidence"]
    # The other chamber's 2nd Reading is not this chamber's.
    other = _act(3, "(S) 2nd Reading", "SENATE", "BILL_PASSED", day=3)
    cas = classify_bill_actions(_bill_with("SB 1", [exec_ok, report, other]), cfg, legacy)
    assert "no 2nd Reading followed in this chamber" in cas[1].correction["evidence"]
    # The decision still rests on the executive action: without it, not applied.
    cas = classify_bill_actions(_bill_with("SB 1", [report, second]), cfg, legacy)
    assert cas[0].correction["applied"] is False and "corroborated by 2nd Reading" in cas[0].correction["evidence"]


def test_third_reading_correction_follows_the_attached_vote():
    cfg, legacy = load_actions(), load_legacy_keys()
    third = _act(5, "(H) 3rd Reading", "HOUSE", "BILL_CONCURRED")
    (ca,) = classify_bill_actions(_bill_with("SB 1", [third]), cfg, legacy, votes=[_vote(5, 40, 60)])
    assert ca.key == "3rd Reading Failed" and ca.flags.get("failed")
    assert ca.correction["applied"] is True and "failed 40-60" in ca.correction["evidence"]
    (ca,) = classify_bill_actions(_bill_with("SB 1", [third]), cfg, legacy, votes=[_vote(5, 60, 40)])
    assert ca.key == "3rd Reading Concurred" and not ca.flags.get("failed")
    assert ca.correction["applied"] is False and ca.correction["review"] is False
    # No vote attached: upstream meaning kept, row flagged for review.
    (ca,) = classify_bill_actions(_bill_with("SB 1", [third]), cfg, legacy, votes=[])
    assert ca.key == "3rd Reading Concurred" and ca.correction["review"] is True
    # A tie is a failed vote; committee votes do not count as the attached floor vote.
    assert floor_vote_tallies([_vote(5, 50, 50)]) == {5: (50, 50)}
    committee = _vote(5, 9, 0).model_copy(update={"source": "committee"})
    assert floor_vote_tallies([committee]) == {}
    assert floor_vote_tallies(None) == {}


def test_progress_category_follows_the_house_on_the_live_plane_only():
    legacy = load_legacy_keys()
    tabled_h = _act(1, "(H) Tabled in Committee", "HOUSE", progress_category="Whatever the code said")
    assert resolve_progress_category(tabled_h, "Tabled in Committee", "HB 1", legacy, plane="live") == "In First House Committee--Tabled"
    assert resolve_progress_category(tabled_h, "Tabled in Committee", "SB 1", legacy, plane="live") == "In Second House Committee--Tabled"
    # Archive plane keeps the API's own category; unknown keys fall back to it too.
    assert resolve_progress_category(tabled_h, "Tabled in Committee", "SB 1", legacy, plane="archive") == "Whatever the code said"
    assert resolve_progress_category(tabled_h, "No Such Key", "SB 1", legacy, plane="live") == "Whatever the code said"
    assert resolve_progress_category(tabled_h, "Tabled in Committee", "SB 1", None, plane="live") == "Whatever the code said"


def test_collect_unmatched_counts_only_what_the_table_cannot_resolve():
    cfg, legacy = load_actions(), load_legacy_keys()
    bill = _bill_with("HB 1", [_act(1, "(H) 1st Reading", "HOUSE"), _act(2, "(H) 3rd Reading", "HOUSE", "BILL_TABLED", day=2)])
    assert collect_unmatched([bill], cfg) == {"1st Reading": 1, "3rd Reading": 1}
    assert collect_unmatched([bill], cfg, legacy) == {"3rd Reading": 1}


# --- negative third readings contradicted by the roll call and the next step ---
#
# This repository's issue #11. On 2027-01-01 upstream rewrote 17 third-reading results of 2025 to the
# negative form. Eleven were failed votes. Six had carried and the bill had
# gone on (SB 20, SB 260, SB 286 transmitted; HB 39, HB 231, HB 575 returned
# or enrolled). The guard overrides upstream only on both witnesses.


def test_contradicted_third_reading_needs_a_carried_vote_and_a_later_step():
    cfg, legacy = load_actions(), load_legacy_keys()
    third = _act(5, "(S) 3rd Reading", "SENATE", "BILL_NOT_PASSED")
    sent = _act(6, "(S) Transmitted to House", "SENATE", day=2)
    referred = _act(7, "(H) Referred to Committee", "HOUSE", day=3)

    # a. Carried and the bill proceeded: the row means passed (SB 260: 25-23, transmitted).
    ca, *_ = classify_bill_actions(_bill_with("SB 1", [third, sent, referred]), cfg, legacy, votes=[_vote(5, 25, 23)])
    assert (ca.key, ca.legacy_key, ca.matched) == ("3rd Reading Passed", "3rd Reading Passed", True)
    assert not ca.flags.get("failed") and ca.progress_category == "In First House--Through 3rd Reading"
    assert ca.correction == {
        "id": "third-reading-not-passed-contradicted", "issue": "#11", "upstream_result": "BILL_NOT_PASSED",
        "applied": True, "review": False,
        "evidence": "attached floor vote carried 25-23; followed by '(S) Transmitted to House' on 2025-02-02 (action 6)",
    }
    assert ca.action.result == "BILL_NOT_PASSED"  # the upstream value stays on the row

    # b. Carried, nothing has followed yet: one witness is not enough. Upstream's
    # meaning is kept and the row is flagged until the transmittal arrives.
    (ca,) = classify_bill_actions(_bill_with("SB 1", [third]), cfg, legacy, votes=[_vote(5, 25, 23)])
    assert ca.key == "3rd Reading Failed" and ca.flags.get("failed") and ca.progress_category == "Probably Dead"
    assert ca.correction["applied"] is False and ca.correction["review"] is True
    assert ca.correction["evidence"] == (
        "attached floor vote carried 25-23 but upstream records BILL_NOT_PASSED; "
        "no transmittal, return or enrolling row follows yet"
    )
    # A row that is not a transmittal, return or enrolling row is no witness.
    ca, _ = classify_bill_actions(_bill_with("SB 1", [third, referred]), cfg, legacy, votes=[_vote(5, 25, 23)])
    assert ca.key == "3rd Reading Failed" and ca.correction["review"] is True

    # d. The vote failed (a tie fails): upstream is right, nothing to review.
    for yes, no in ((23, 27), (25, 25)):
        (ca,) = classify_bill_actions(_bill_with("SB 1", [third]), cfg, legacy, votes=[_vote(5, yes, no)])
        assert ca.key == "3rd Reading Failed" and ca.flags.get("failed")
        assert ca.correction["applied"] is False and ca.correction["review"] is False
        assert ca.correction["evidence"] == f"attached floor vote failed {yes}-{no}"
    # d with a transmittal: a failed vote followed by a transmittal is a
    # contradiction of its own. Not overridden, flagged.
    ca, _ = classify_bill_actions(_bill_with("SB 1", [third, sent]), cfg, legacy, votes=[_vote(5, 23, 27)])
    assert ca.key == "3rd Reading Failed"
    assert ca.correction["applied"] is False and ca.correction["review"] is True
    assert ca.correction["evidence"] == (
        "attached floor vote failed 23-27; followed by '(S) Transmitted to House' on 2025-02-02 (action 6)"
    )

    # e. No floor vote attached (the monitor classifies without votes; a roll
    # call can also lag its action): upstream's meaning, flagged only when the
    # bill went on anyway. A committee vote on the action id is not a floor vote.
    (ca,) = classify_bill_actions(_bill_with("SB 1", [third]), cfg, legacy)
    assert ca.matched and ca.key == "3rd Reading Failed"
    assert ca.correction["applied"] is False and ca.correction["review"] is False
    assert ca.correction["evidence"] == "no floor vote attached to the action"
    committee = _vote(5, 25, 23).model_copy(update={"source": "committee"})
    ca, _ = classify_bill_actions(_bill_with("SB 1", [third, sent]), cfg, legacy, votes=[committee])
    assert ca.key == "3rd Reading Failed"
    assert ca.correction["applied"] is False and ca.correction["review"] is True
    assert ca.correction["evidence"].startswith("no floor vote attached to the action; followed by '(S) Transmitted to House'")


def test_contradicted_third_reading_stops_at_the_next_vote_or_reconsideration():
    """HB 231 (2025): 25-25, reconsidered, 25-24, returned to the House with
    amendments. The return is the second vote's witness, not the first's."""
    cfg, legacy = load_actions(), load_legacy_keys()
    first = _act(1, "(S) 3rd Reading", "SENATE", "BILL_NOT_CONCURRED")
    recon = _act(2, "(S) Reconsidered Previous Action", "SENATE", "REVOTE_ON_PREVIOUS_ACTION", day=2)
    sched = _act(3, "(S) Scheduled for 3rd Reading", "SENATE", day=3)
    second = _act(4, "(S) 3rd Reading", "SENATE", "BILL_NOT_CONCURRED", day=3)
    returned = _act(5, "(S) Returned to House with Amendments", "SENATE", day=4)
    votes = [_vote(1, 25, 25), _vote(4, 25, 24)]
    cas = classify_bill_actions(_bill_with("HB 1", [first, recon, sched, second, returned]), cfg, legacy, votes=votes)
    assert cas[0].key == "3rd Reading Failed"
    assert cas[0].correction["applied"] is False and cas[0].correction["review"] is False
    assert cas[3].key == "3rd Reading Concurred" and cas[3].correction["applied"] is True
    assert "carried 25-24" in cas[3].correction["evidence"] and "(action 5)" in cas[3].correction["evidence"]

    # A first vote that carried is still not credited with the later return:
    # the reconsideration, or the next third reading alone, ends the walk.
    votes = [_vote(1, 26, 24), _vote(4, 25, 24)]
    for between in ([recon, sched], [sched]):
        cas = classify_bill_actions(_bill_with("HB 1", [first, *between, second, returned]), cfg, legacy, votes=votes)
        assert cas[0].key == "3rd Reading Failed"
        assert cas[0].correction["applied"] is False and cas[0].correction["review"] is True
        assert cas[-2].key == "3rd Reading Concurred"


def test_contradicted_third_reading_in_the_second_chamber_maps_to_concurred():
    cfg, legacy = load_actions(), load_legacy_keys()
    third = _act(5, "(S) 3rd Reading", "SENATE", "BILL_NOT_CONCURRED")
    # HB 575: returned to the House. HB 39: no amendments, straight to enrolling.
    for nxt in ("(S) Returned to House", "(H) Sent to Enrolling", "(S) Returned to House with Amendments"):
        chamber = "HOUSE" if nxt.startswith("(H)") else "SENATE"
        ca, _ = classify_bill_actions(
            _bill_with("HB 1", [third, _act(6, nxt, chamber, day=2)]), cfg, legacy, votes=[_vote(5, 25, 23)])
        assert (ca.key, ca.legacy_key) == ("3rd Reading Concurred", "3rd Reading Concurred"), nxt
        assert not ca.flags.get("failed") and ca.progress_category == "In Second House--Through 3rd Reading"
        assert ca.correction["id"] == "third-reading-not-concurred-contradicted"
        assert ca.correction["applied"] is True and ca.correction["upstream_result"] == "BILL_NOT_CONCURRED"
        assert f"followed by '{nxt}' on 2025-02-02 (action 6)" in ca.correction["evidence"]
    # A genuine second-chamber failure (HB 176: 23-27) keeps upstream's meaning.
    ca, _ = classify_bill_actions(
        _bill_with("HB 1", [third, _act(6, "(H) Died in Process", "HOUSE", day=2)]), cfg, legacy, votes=[_vote(5, 23, 27)])
    assert ca.key == "3rd Reading Failed" and ca.progress_category == "Probably Dead"
    assert ca.correction["applied"] is False and ca.correction["review"] is False
    # Only the plain transmittal, return and enrolling rows are witnesses: a
    # return that itself reports non-concurrence is not one.
    refused = _act(6, "(S) Returned to House Not Concurred in Governor's Proposed Amendments", "SENATE", day=2)
    ca, _ = classify_bill_actions(_bill_with("HB 1", [third, refused]), cfg, legacy, votes=[_vote(5, 25, 23)])
    assert ca.key == "3rd Reading Failed" and ca.correction["applied"] is False and ca.correction["review"] is True


def test_contradicted_third_reading_on_a_supermajority_bill_is_not_flagged():
    """More yes than no is not passage where the bill needs two thirds, so a
    carried tally alone does not contradict upstream (c in the table)."""
    cfg, legacy = load_actions(), load_legacy_keys()
    third = _act(5, "(S) 3rd Reading", "SENATE", "BILL_NOT_PASSED")
    bill = _bill_with("SB 1", [third]).model_copy(update={"vote_requirements": ["SIMPLE", "TWO_THIRDS"]})
    (ca,) = classify_bill_actions(bill, cfg, legacy, votes=[_vote(5, 30, 20)])
    assert ca.key == "3rd Reading Failed" and ca.flags.get("failed")
    assert ca.correction["applied"] is False and ca.correction["review"] is False
    assert "carried 30-20" in ca.correction["evidence"] and "beyond a simple majority" in ca.correction["evidence"]
    # The same row on a simple-majority bill is flagged; an empty list (the
    # archive plane carries none) counts as simple.
    for reqs in (["SIMPLE"], []):
        plain = _bill_with("SB 1", [third]).model_copy(update={"vote_requirements": reqs})
        (ca,) = classify_bill_actions(plain, cfg, legacy, votes=[_vote(5, 30, 20)])
        assert ca.correction["applied"] is False and ca.correction["review"] is True
    # Both witnesses still decide a supermajority bill: it was transmitted.
    sent = _act(6, "(S) Transmitted to House", "SENATE", day=2)
    bill = _bill_with("SB 1", [third, sent]).model_copy(update={"vote_requirements": ["SIMPLE", "TWO_THIRDS"]})
    ca, _ = classify_bill_actions(bill, cfg, legacy, votes=[_vote(5, 40, 10)])
    assert ca.key == "3rd Reading Passed" and ca.correction["applied"] is True


def test_committee_report_concurred_as_amended_resolves_directly():
    """The un-inverted form of the #44 committee-report row, added to the
    table ahead of need: a plain translation, with no correction to decide."""
    cfg, legacy = load_actions(), load_legacy_keys()
    report = _act(2, "(H) Committee Report", "HOUSE", "BILL_CONCURRED_AS_AMENDED")
    (ca,) = classify_bill_actions(_bill_with("SB 1", [report]), cfg, legacy)
    assert ca.matched and ca.correction is None
    assert (ca.key, ca.legacy_key) == ("Committee Report--Bill Concurred as Amended",) * 2
    assert ca.progress_category == "In Second House--Out of Committee"
    assert collect_unmatched([_bill_with("SB 1", [report])], cfg, legacy) == {}
