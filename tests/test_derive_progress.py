"""Tests for pipeline.derive.progress: pinned real bills + unit scenarios."""

from __future__ import annotations

from datetime import datetime

import pytest

from pipeline.config import (
    load_actions,
    load_bill_statuses,
    load_bill_types,
    load_session_config,
    load_vote_thresholds,
)
from pipeline.derive.classify_actions import classify_bill_actions
from pipeline.derive.progress import bill_type_for, derive_progress
from pipeline.normalize.schema import CanonicalAction, CanonicalBill
from tests.derive_helpers import run_fixture_bill, step

NOW = datetime(2026, 7, 4)  # post-session for both 20231 and 20251


@pytest.fixture(scope="module")
def cfgs():
    return {
        "session": load_session_config(),
        "config": {
            "bill_types": load_bill_types(),
            "actions": load_actions(),
            "bill_statuses": load_bill_statuses(),
            "vote_thresholds": load_vote_thresholds(),
        },
    }


def run(session, key, cfgs):
    return run_fixture_bill(session, key, cfgs["config"], cfgs["session"], now=NOW)


# --- bill_type_for -------------------------------------------------------


def _bill(key, subjects=None):
    bt = key.split()[0]
    return CanonicalBill(
        key=key,
        bill_type=bt,
        bill_number=int(key.split()[1]),
        session_ordinal=20251,
        api_bill_id=1,
        lc_identifier="LC1",
        title="t",
        subjects=subjects or [],
    )


def test_bill_type_for_rules():
    cfg = load_bill_types()
    assert bill_type_for(_bill("HB 100"), cfg) == "house bill"
    assert bill_type_for(_bill("SB 100"), cfg) == "senate bill"
    assert bill_type_for(_bill("HB 2"), cfg) == "budget bill"
    assert bill_type_for(_bill("HR 1"), cfg) == "house resolution"
    assert bill_type_for(_bill("SR 1"), cfg) == "senate resolution"
    # joint resolution prefix value is a LIST ["HJ","SJ"]
    assert bill_type_for(_bill("HJ 1"), cfg) == "joint resolution"
    assert bill_type_for(_bill("SJ 1"), cfg) == "joint resolution"
    # subject rule beats prefix
    assert bill_type_for(_bill("HB 5", ["Constitutional Amendment Proposals"]), cfg) == "constitutional amendment"


# --- pinned real bills ---------------------------------------------------


def test_pin_2025_hb1_signed(cfgs):
    r = run("20251", "HB 1", cfgs)
    p = r.progress
    assert step(p, "introduced")["status"] == "passed"
    assert step(p, "first chamber")["status"] == "passed"
    assert step(p, "second chamber")["status"] == "passed"
    assert step(p, "reconciliation")["status"] == "skipped"
    gov = step(p, "governor")
    assert gov["status"] == "passed"
    assert gov["status_label"] == "Signed"
    assert r.status["status"] == "became-law"


def test_pin_2025_hb132_tabled_in_committee(cfgs):
    r = run("20251", "HB 132", cfgs)
    fc = step(r.progress, "first committee")
    assert fc["status"] == "blocked"
    assert fc["status_label"] == "Tabled"
    assert r.status["status_key"] == "Probably Dead"


def test_pin_2025_hb368_veto_overridden(cfgs):
    r = run("20251", "HB 368", cfgs)
    gov = step(r.progress, "governor")
    assert gov["status"] == "passed"
    assert gov["status_label"] == "Veto Overridden"
    assert r.status["status"] == "became-law"


def test_pin_2025_sb410_veto_sustained(cfgs):
    r = run("20251", "SB 410", cfgs)
    gov = step(r.progress, "governor")
    assert gov["status"] == "blocked"
    assert gov["status_label"] == "Vetoed"
    # chambers forced passed (reached governor); reconciliation not required
    assert step(r.progress, "first chamber")["status"] == "passed"
    assert step(r.progress, "reconciliation")["status"] == "skipped"


def test_pin_2025_hb776_blast_motion(cfgs):
    r = run("20251", "HB 776", cfgs)
    fc = step(r.progress, "first committee")
    assert fc["status"] == "blocked"
    assert fc["status_label"] == "Tabled"
    # the blast floor vote (Y=48 < 55) is a failed motion
    blast = [dv for dv in r.derived_votes if dv.action_id == 72557]
    assert len(blast) == 1
    assert blast[0].passed is False


def test_pin_2025_hr1_resolution_shorter_steps(cfgs):
    r = run("20251", "HR 1", cfgs)
    steps = [s["step"] for s in r.progress]
    assert steps == ["introduced", "first committee", "first chamber"]  # no 2nd chamber / gov
    assert step(r.progress, "first chamber")["status"] == "passed"


def test_pin_2023_hb2_passed(cfgs):
    r = run("20231", "HB 2", cfgs)
    p = r.progress
    assert step(p, "first chamber")["status"] == "passed"
    assert step(p, "second chamber")["status"] == "passed"
    gov = step(p, "governor")
    assert gov["status"] == "passed"
    assert gov["status_label"] == "Signed"
    assert r.status["status"] == "became-law"


def test_pin_2023_hb304_failed_second_chamber(cfgs):
    r = run("20231", "HB 304", cfgs)
    p = r.progress
    assert step(p, "first chamber")["status"] == "passed"
    sc = step(p, "second chamber")
    assert sc["status"] == "blocked"
    assert r.status["status"] in ("stalled", "failed")


# --- KNOWN BUG fix: first-chamber fallback sets hasPassedFirstChamber ------


def _classified_from_specs(specs, cfg_actions):
    """Build ClassifiedAction list from (id, cleaned_key, chamber, committee_id) specs."""
    bill = CanonicalBill(
        key="HB 999",
        bill_type="HB",
        bill_number=999,
        session_ordinal=20251,
        api_bill_id=999,
        lc_identifier="LC999",
        title="t",
        actions=[
            CanonicalAction(
                id=i,
                date=datetime(2025, 1, 1 + i),
                description=key,
                code=str(i),
                chamber=chamber,
                committee_id=cid,
            )
            for i, key, chamber, cid in specs
        ],
    )
    return bill, classify_bill_actions(bill, cfg_actions)


def test_first_chamber_fallback_bugfix_unlocks_second_chamber(cfgs):
    """Advance through a SUBSEQUENT committee with no floor actions.

    Intended (bug-fixed) behavior: hasPassedFirstChamber becomes True, so the
    second-chamber step is no longer 'future'. With the original copy-paste bug
    (hasPassedACommittee) the second-chamber step would stay 'future'.
    """
    # Mid-session clock (before endDate 2025-04-30) so the post-session
    # retroactive-blocking pass stays OFF and the fallback branch is isolated.
    mid_session = datetime(2025, 2, 1)
    session_cfg = cfgs["session"]
    specs = [
        (1, "Introduced", "HOUSE", None),
        # first committee (id=10) advances
        (2, "Committee Executive Action--Bill Passed", "HOUSE", 10),
        # bill rereferred to a SUBSEQUENT committee (id=20) which also advances
        (3, "Committee Executive Action--Bill Passed", "HOUSE", 20),
        # NO firstChamberFloorAction actions at all
    ]
    bill, classified = _classified_from_specs(specs, cfgs["config"]["actions"])
    p = derive_progress(
        bill,
        classified,
        [],
        session_cfg,
        cfgs["config"]["bill_types"],
        now=mid_session,
    )
    assert step(p, "first committee")["status"] == "passed"
    assert step(p, "first chamber")["status"] == "passed"
    assert step(p, "first chamber")["status_label"] == "Advanced"
    # The fix: second chamber is now unlocked (Pending), not 'future'.
    assert step(p, "second chamber")["status"] == "current"


# --- The session-end "Died in Process" row does not undo a passage --------

AFTER_SESSION = datetime(2026, 1, 1)
_TO_FLOOR = [
    (1, "Introduced", "HOUSE", None),
    (2, "Committee Executive Action--Bill Passed", "HOUSE", 10),
    (3, "2nd Reading Passed", "HOUSE", None),
]


def _progress_after_session(specs, cfgs):
    bill, classified = _classified_from_specs(specs, cfgs["config"]["actions"])
    return derive_progress(
        bill, classified, [], cfgs["session"], cfgs["config"]["bill_types"], now=AFTER_SESSION
    )


def test_bill_voted_down_in_second_chamber_is_not_failed_in_the_first(cfgs):
    p = _progress_after_session(
        _TO_FLOOR
        + [
            (4, "3rd Reading Passed", "HOUSE", None),
            (5, "Transmitted to Senate", "HOUSE", None),
            (6, "3rd Reading Failed", "SENATE", None),
            (7, "Died in Process", "HOUSE", None),
        ],
        cfgs,
    )
    first = step(p, "first chamber")
    assert (first["status"], first["status_label"]) == ("passed", "Passed House")
    assert first["status_date"] == datetime(2025, 1, 5)  # the vote, not the session-end row
    second = step(p, "second chamber")
    assert (second["status"], second["status_label"]) == ("blocked", "Voted down")
    assert second["status_date"] == datetime(2025, 1, 7)
    assert step(p, "governor")["status"] == "future"


def test_transmitted_bill_the_second_chamber_never_acted_on(cfgs):
    """The other chamber records nothing, so the transmittal is the only sign."""
    p = _progress_after_session(
        _TO_FLOOR
        + [
            (4, "3rd Reading Passed", "HOUSE", None),
            (5, "Transmitted to Senate", "HOUSE", None),
            (6, "Died in Process", "HOUSE", None),
        ],
        cfgs,
    )
    assert step(p, "first chamber")["status"] == "passed"
    second = step(p, "second chamber")
    assert (second["status"], second["status_label"]) == ("blocked", "Failed in Senate")


def test_second_chamber_action_counts_when_the_transmittal_row_is_missing(cfgs):
    p = _progress_after_session(
        _TO_FLOOR
        + [
            (4, "3rd Reading Passed", "HOUSE", None),
            (5, "2nd Reading Indefinitely Postponed", "SENATE", None),
            (6, "Died in Process", "HOUSE", None),
        ],
        cfgs,
    )
    assert step(p, "first chamber")["status"] == "passed"
    assert step(p, "second chamber")["status"] == "blocked"


def test_bill_that_never_got_past_a_preliminary_vote_still_fails_in_the_first_chamber(cfgs):
    p = _progress_after_session(_TO_FLOOR + [(4, "Died in Process", "HOUSE", None)], cfgs)
    first = step(p, "first chamber")
    assert (first["status"], first["status_label"]) == ("blocked", "Failed in House")
    assert step(p, "second chamber")["status"] == "future"


def test_died_in_process_as_the_only_floor_action(cfgs):
    """Edge case: nothing precedes the marker, so there is no passage to restore."""
    p = _progress_after_session(
        [
            (1, "Introduced", "HOUSE", None),
            (2, "Committee Executive Action--Bill Passed", "HOUSE", 10),
            (3, "Died in Process", "HOUSE", None),
        ],
        cfgs,
    )
    assert step(p, "first chamber")["status"] == "blocked"


def test_bill_that_came_back_and_fell_short_on_its_last_vote_stays_failed_in_the_first(cfgs):
    """No sign of leaving follows the last passage-flagged vote, so MTFP's reading holds."""
    p = _progress_after_session(
        _TO_FLOOR
        + [
            (4, "3rd Reading Passed", "HOUSE", None),
            (5, "Transmitted to Senate", "HOUSE", None),
            (6, "3rd Reading Concurred", "SENATE", None),
            (7, "Returned to House with Amendments", "SENATE", None),
            (8, "3rd Reading Failed; 2nd House Vote Required", "HOUSE", None),
            (9, "Died in Process", "HOUSE", None),
        ],
        cfgs,
    )
    first = step(p, "first chamber")
    assert (first["status"], first["status_label"]) == ("blocked", "Failed in House")


def test_bill_that_died_in_conference_is_blocked_at_reconciliation_not_left_with_the_governor(cfgs):
    """No "Returned ... with Amendments" row, so reconciliation was never marked necessary."""
    p = _progress_after_session(
        _TO_FLOOR
        + [
            (4, "3rd Reading Passed", "HOUSE", None),
            (5, "Transmitted to Senate", "HOUSE", None),
            (6, "3rd Reading Concurred", "SENATE", None),
            (7, "2nd Reading Senate Amendments Not Concurred", "HOUSE", None),
            (8, "Died in Process", "HOUSE", None),
        ],
        cfgs,
    )
    assert step(p, "second chamber")["status"] == "passed"
    recon = step(p, "reconciliation")
    assert (recon["status"], recon["status_label"]) == ("blocked", "No agreement between chambers")
    assert recon["status_date"] == datetime(2025, 1, 8)
    assert step(p, "governor")["status"] == "future"


def test_in_session_nothing_changes_before_the_marker_exists(cfgs):
    bill, classified = _classified_from_specs(
        _TO_FLOOR + [(4, "3rd Reading Passed", "HOUSE", None), (5, "Transmitted to Senate", "HOUSE", None)],
        cfgs["config"]["actions"],
    )
    p = derive_progress(
        bill, classified, [], cfgs["session"], cfgs["config"]["bill_types"], now=datetime(2025, 2, 1)
    )
    assert step(p, "first chamber")["status"] == "passed"
    assert step(p, "second chamber")["status"] == "current"
