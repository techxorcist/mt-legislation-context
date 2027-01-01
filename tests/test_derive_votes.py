"""Tests for pipeline.derive.votes."""

from __future__ import annotations

from datetime import datetime

from pipeline.config import load_session_config, load_vote_thresholds
from pipeline.derive.votes import (
    BLAST_MOTION_KEY,
    derive_vote,
    get_vote_majority_required,
)
from pipeline.normalize.schema import CanonicalBallot, CanonicalVote


def _vote(ballots, chamber="HOUSE", motion="Do Pass", source="floor", session=20251):
    return CanonicalVote(
        id=1,
        bill_key="HB 1",
        session_ordinal=session,
        motion=motion,
        date=datetime(2025, 2, 1),
        chamber=chamber,
        sequence="H1",
        bill_status_id=100,
        ballots=[CanonicalBallot(legislator_id=i, vote=v) for i, v in enumerate(ballots)],
        source=source,
    )


def _roster(parties):
    return {i: p for i, p in enumerate(parties)}


def test_counts_and_party_tallies():
    cfg = load_session_config()
    ballots = ["YES", "YES", "NO", "ABSENT", "EXCUSED"]
    parties = ["R", "D", "R", "D", "R"]
    dv = derive_vote(_vote(ballots), _roster(parties), cfg, bill_starting_chamber="house")
    assert (dv.yes, dv.no, dv.absent, dv.excused, dv.other) == (2, 1, 1, 1, 0)
    assert (dv.gop_yes, dv.gop_no, dv.dem_yes, dv.dem_no) == (1, 1, 1, 0)
    assert dv.passed is True  # 2 > 1 simple majority


def test_variant_options_distinct_and_counted_in_totals():
    """Proxy/excused variants are cast votes: they join the effective yes/no
    totals (official bills.legmt.gov semantics, incl. NO_VOTE as a no) while
    staying distinct as "of which" counts. ABSTAINED joins neither total."""
    cfg = load_session_config()
    ballots = [
        "YES", "YES_BY_PROXY", "YES_EXCUSED",
        "NO", "NO_BY_PROXY", "NO_EXCUSED", "NO_VOTE",
        "ABSTAINED", "ABSENT", "EXCUSED",
    ]
    parties = ["R", "R", "D", "D", "D", "R", "D", "R", "D", "R"]
    dv = derive_vote(_vote(ballots), _roster(parties), cfg, bill_starting_chamber="house")
    assert (dv.yes, dv.no) == (3, 4)
    assert (dv.yes_by_proxy, dv.yes_excused) == (1, 1)
    assert (dv.no_by_proxy, dv.no_excused, dv.no_vote) == (1, 1, 1)
    assert dv.abstained == 1
    assert (dv.absent, dv.excused, dv.other) == (1, 1, 0)
    # party tallies use the same effective totals
    assert (dv.gop_yes, dv.gop_no) == (2, 1)
    assert (dv.dem_yes, dv.dem_no) == (1, 3)


def test_proxy_votes_decide_passage():
    """3 direct yes vs 4 no would fail; 3 proxy yes flip it -- proxies must
    count toward the simple-majority math."""
    cfg = load_session_config()
    ballots = ["YES"] * 3 + ["NO"] * 4 + ["YES_BY_PROXY"] * 3
    dv = derive_vote(
        _vote(ballots, source="committee"),
        _roster(["R"] * 10),
        cfg,
        bill_starting_chamber="house",
    )
    assert (dv.yes, dv.no) == (6, 4)
    assert dv.passed is True


def test_case_insensitive_and_unknown_votetype_tolerated():
    cfg = load_session_config()
    ballots = ["yes", "No", "weird-option", "??"]
    dv = derive_vote(_vote(ballots), _roster(["R", "D", "R", "D"]), cfg, bill_starting_chamber="house")
    assert dv.yes == 1
    assert dv.no == 1
    assert dv.other == 2  # unknown options bucketed, no crash


def test_house_blast_override_boundary_54_fails():
    cfg = load_session_config()
    # 54 yes, 40 no -> simple majority WOULD pass, but < 55 blast threshold -> forced fail.
    ballots = ["YES"] * 54 + ["NO"] * 40
    dv = derive_vote(
        _vote(ballots, motion="Take HB 1 from Committee"),
        _roster(["R"] * 94),
        cfg,
        bill_starting_chamber="house",
        action_key=BLAST_MOTION_KEY,
        action_bill_holder="house",
    )
    assert dv.passed is False
    assert dv.motion_passed_overridden is True


def test_house_blast_override_boundary_55_passes():
    cfg = load_session_config()
    ballots = ["YES"] * 55 + ["NO"] * 40
    dv = derive_vote(
        _vote(ballots, motion="Take HB 1 from Committee"),
        _roster(["R"] * 95),
        cfg,
        bill_starting_chamber="house",
        action_key=BLAST_MOTION_KEY,
        action_bill_holder="house",
    )
    assert dv.passed is True
    assert dv.motion_passed_overridden is False


def test_blast_override_only_applies_to_house():
    cfg = load_session_config()
    ballots = ["YES"] * 30 + ["NO"] * 10  # senate simple majority
    dv = derive_vote(
        _vote(ballots, chamber="SENATE", motion="Take SB 1 from Committee"),
        _roster(["R"] * 40),
        cfg,
        bill_starting_chamber="senate",
        action_key=BLAST_MOTION_KEY,
        action_bill_holder="senate",
    )
    assert dv.passed is True  # no 55-vote override in senate
    assert dv.motion_passed_overridden is False


def test_get_vote_majority_required():
    cfg = load_vote_thresholds()
    # raw codes map through threshold_mapping
    assert get_vote_majority_required(["SIMPLE"], cfg) == "Simple"
    assert get_vote_majority_required(["TWO_THIRDS"], cfg) == "2/3 of Each House"
    # controlling threshold = earliest in the ordered thresholds list
    assert (
        get_vote_majority_required(["SIMPLE", "TWO_THIRDS_LEGISLATURE"], cfg)
        == "2/3 of Entire Legislature"
    )
    assert (
        get_vote_majority_required(["THREE_FOURTHS", "TWO_THIRDS", "SIMPLE"], cfg)
        == "3/4 of Each House"
    )
    # tolerant fallbacks (archive plane / unknown codes) -> Simple
    assert get_vote_majority_required([], cfg) == "Simple"
    assert get_vote_majority_required(["BOGUS_CODE"], cfg) == "Simple"


def test_non_simple_floor_threshold_classifies():
    cfg = load_session_config()
    # 2/3-of-each-house bill, final-passage motion -> non-simple threshold
    ballots = ["YES"] * 60 + ["NO"] * 40
    dv = derive_vote(
        _vote(ballots, motion="Do Pass"),
        _roster(["R"] * 100),
        cfg,
        bill_starting_chamber="house",
        bill_vote_majority_required="2/3 of Each House",
    )
    assert dv.threshold_required == "2/3 each chamber"
    # MTFP quirk replicated: 2/3 branch actually computes ceil(0.75*(Y+N)) = 75
    assert dv.passed is False
    # procedural motions on the same bill stay simple
    dv2 = derive_vote(
        _vote(ballots, motion="Segregate HB 1 from committee report"),
        _roster(["R"] * 100),
        cfg,
        bill_starting_chamber="house",
        bill_vote_majority_required="2/3 of Each House",
    )
    assert dv2.threshold_required == "simple"
    assert dv2.passed is True


def test_veto_override_threshold():
    cfg = load_session_config()
    ballots = ["YES"] * 70 + ["NO"] * 30
    dv = derive_vote(
        _vote(ballots, motion="override"),
        _roster(["R"] * 100),
        cfg,
        bill_starting_chamber="house",
        action_flags={"vetoOverridden": True, "governorAction": True},
    )
    assert dv.threshold_required == "2/3 each chamber"
    # ceil(0.75*100) = 75 needed; 70 < 75 -> fails
    assert dv.passed is False
