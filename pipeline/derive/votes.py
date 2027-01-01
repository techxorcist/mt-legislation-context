"""Derive vote tallies and outcomes from canonical votes.

Faithful Python port of MTFP capitol-tracker-2025 ``process/models/Vote.js``
plus the House blast-motion override from ``process/main.js``.

Port decisions / interpreted ambiguities (documented for the reviewer):

* **Ballot vote strings.** The live plane's full vocabulary (vs MTFP's
  single-letter ``Y/N/A/E``) is ``YES`` / ``NO`` / ``ABSENT`` / ``EXCUSED``
  plus six variants: ``YES_BY_PROXY`` / ``NO_BY_PROXY`` (committee proxy
  votes), ``YES_EXCUSED`` / ``NO_EXCUSED`` (excused members voting on the
  floor), ``ABSTAINED``, and ``NO_VOTE``. Each variant is tallied distinctly,
  and the effective ``yes`` / ``no`` totals replicate the official
  bills.legmt.gov presentation (verified against its bundle's reduce):
  yes = YES + YES_BY_PROXY + YES_EXCUSED;
  no = NO + NO_BY_PROXY + NO_EXCUSED + NO_VOTE (the official site counts a
  recorded NO_VOTE as a no). ``ABSTAINED`` counts toward neither, like
  ABSENT/EXCUSED. Mapping is case-insensitive; anything unrecognized is
  counted under ``other`` and logged once per process run (never crashes) --
  mirroring the brief's tolerance requirement. Archive-plane votes carry no
  ballots.

* **``billVoteMajorityRequired``.** On the live plane the canonical bill now
  carries ``vote_requirements`` (subject ``voteMajorityType`` codes), and
  ``get_vote_majority_required`` ports MTFP's ``Bill.getVoteMajorityRequired``
  to collapse them to the controlling threshold via ``vote_thresholds.json``.
  The archive plane has no equivalent, so an empty list tolerantly falls back
  to ``"Simple"`` (MTFP threw; we prefer never dropping a vote).

* **Veto override detection.** MTFP had an explicit ``voteType === 'veto override'``.
  Our canonical votes only distinguish ``floor`` vs ``committee`` source, so we
  detect an override from the linked action's classification (``action_flags``
  carrying ``vetoOverridden*`` / ``vetoOverrideFailed`` / ``vetoOverridePending``).

* **House blast 55-vote override.** ``main.js`` forces ``motionPassed = false``
  when a House ``'Taken from Committee; Placed on 2nd Reading'`` motion draws
  fewer than the session's ``houseBlastThreshold`` yes votes. The threshold is
  read from session config -- never hardcoded. ``motion_passed_overridden`` is
  True only when the rule actually flips a would-have-passed vote to failed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from pipeline.normalize.schema import CanonicalVote

logger = logging.getLogger(__name__)

BLAST_MOTION_KEY = "Taken from Committee; Placed on 2nd Reading"

# Case-insensitive ballot option -> canonical bucket. Variant buckets stay
# distinct here; the effective yes/no totals are summed in derive_vote.
_BALLOT_OPTION = {
    "YES": "Y",
    "Y": "Y",
    "NO": "N",
    "N": "N",
    "ABSENT": "A",
    "A": "A",
    "EXCUSED": "E",
    "E": "E",
    "YES_BY_PROXY": "YP",
    "NO_BY_PROXY": "NP",
    "YES_EXCUSED": "YE",
    "NO_EXCUSED": "NE",
    "ABSTAINED": "AB",
    "NO_VOTE": "NV",
}

# Buckets contributing to the effective yes/no totals (official-site semantics;
# see module docstring). NV is deliberately in the no-set.
_YES_BUCKETS = ("Y", "YP", "YE")
_NO_BUCKETS = ("N", "NP", "NE", "NV")
_ALL_BUCKETS = ("Y", "N", "A", "E", "YP", "NP", "YE", "NE", "AB", "NV", "O")

# Track unknown ballot strings already logged this run (log once each).
_logged_unknown_options: set[str] = set()


def _bucket(vote_str: str) -> str:
    key = (vote_str or "").strip().upper()
    bucket = _BALLOT_OPTION.get(key)
    if bucket is None:
        if key not in _logged_unknown_options:
            _logged_unknown_options.add(key)
            logger.warning("Unknown ballot vote option %r -> counted as 'other'", vote_str)
        return "O"
    return bucket


def effective_tally(ballot_values: Any) -> tuple[int, int]:
    """(yes, no) under the official-site semantics above: proxy and excused
    variants count with their side, NO_VOTE counts as no, the rest as neither.

    Shared with the changelog's vote summaries so a roll call recorded with
    YES_BY_PROXY ballots (first seen upstream 2026-10-14, three Senate
    committee votes of 2025-02-25) is not reported short."""
    yes = no = 0
    for value in ballot_values or []:
        bucket = _bucket(str(value) if value is not None else "")
        if bucket in _YES_BUCKETS:
            yes += 1
        elif bucket in _NO_BUCKETS:
            no += 1
    return yes, no


@dataclass
class DerivedVote:
    """Machine-usable summary of one canonical vote."""

    vote_id: int
    source: str  # 'floor' | 'committee'
    chamber: str | None  # 'house' | 'senate' | None
    motion: str | None
    action_id: int | None  # linked bill_status_id (joins to CanonicalAction.id)

    # Effective totals (include the proxy/excused variants; official-site
    # semantics -- see module docstring).
    yes: int
    no: int
    absent: int
    excused: int
    other: int

    gop_yes: int
    gop_no: int
    dem_yes: int
    dem_no: int

    threshold_required: str
    passed: bool | None
    motion_passed_overridden: bool = False

    # Distinct "of which" variant counts. yes_by_proxy/yes_excused are subsets
    # of ``yes``; no_by_proxy/no_excused/no_vote are subsets of ``no``;
    # abstained counts toward neither.
    yes_by_proxy: int = 0
    no_by_proxy: int = 0
    yes_excused: int = 0
    no_excused: int = 0
    abstained: int = 0
    no_vote: int = 0

    counts: dict[str, int] = field(default_factory=dict)


def _classify_motion_threshold(
    *,
    source: str,
    motion: str | None,
    is_veto_override: bool,
    bill_vote_majority_required: str,
) -> str:
    """Port of Vote.classifyMotionThreshold (see module docstring for the gap)."""
    if is_veto_override:
        return "2/3 each chamber"
    if source == "committee":
        return "simple"
    # floor
    if bill_vote_majority_required == "Simple":
        return "simple"
    if motion not in (
        "Do Pass",
        "Do Pass As Amended",
        "Do Concur",
        "Do Concur As Amended",
    ):
        # procedural votes (amendments etc.) are simple majority
        return "simple"
    if bill_vote_majority_required == "2/3 of Entire Legislature":
        return "2/3 entire legislature"
    if bill_vote_majority_required == "3/4 of Each House":
        return "3/4 each chamber"
    if bill_vote_majority_required == "2/3 of Each House":
        return "2/3 each chamber"
    # Fallback: treat as simple rather than crashing (MTFP threw here; we prefer
    # tolerance so an unexpected requirement never drops a vote).
    return "simple"


def _did_motion_pass(
    *,
    yes: int,
    no: int,
    threshold: str,
    is_first_chamber_vote: bool,
) -> bool | None:
    """Port of Vote.didMotionPass."""
    if threshold == "simple":
        return yes > no
    if threshold == "2/3 entire legislature":
        # Needs a combined 100 votes across both chambers. MTFP approximates:
        # in the first chamber "passes" if it clears 50 yes; second chamber is
        # unknowable from one tally, so it returns False (no "maybe").
        if is_first_chamber_vote:
            return yes >= 50
        return False
    if threshold in ("3/4 each chamber", "2/3 each chamber"):
        # NOTE: MTFP uses ceil(0.75 * (Y+N)) for BOTH branches (a source bug that
        # makes the 2/3 branch actually require 3/4). Replicated faithfully.
        needed = -(-3 * (yes + no) // 4)  # ceil(0.75 * (Y+N))
        return yes >= needed
    return None


def derive_vote(
    vote: CanonicalVote,
    roster: dict[int, str],
    session_cfg: dict[str, Any],
    *,
    bill_starting_chamber: str,
    action_key: str | None = None,
    action_bill_holder: str | None = None,
    action_flags: dict[str, Any] | None = None,
    bill_vote_majority_required: str = "Simple",
) -> DerivedVote:
    """Derive counts + outcome for one canonical vote.

    ``roster`` maps legislator id -> party code ('R'/'D'/...). ``action_*`` give
    the classification of the action this vote is attached to (used for veto
    override + blast detection). ``bill_starting_chamber`` is 'house'/'senate'.
    """
    action_flags = action_flags or {}

    counts = dict.fromkeys(_ALL_BUCKETS, 0)
    gop = dict.fromkeys(_ALL_BUCKETS, 0)
    dem = dict.fromkeys(_ALL_BUCKETS, 0)
    for ballot in vote.ballots:
        bucket = _bucket(ballot.vote)
        counts[bucket] += 1
        party = roster.get(ballot.legislator_id)
        if party == "R":
            gop[bucket] += 1
        elif party == "D":
            dem[bucket] += 1

    yes_total = sum(counts[b] for b in _YES_BUCKETS)
    no_total = sum(counts[b] for b in _NO_BUCKETS)

    chamber = None
    if vote.chamber:
        chamber = "house" if vote.chamber.upper() == "HOUSE" else "senate"

    is_veto_override = any(
        action_flags.get(f)
        for f in (
            "vetoOverridden",
            "vetoOverriddenHouse",
            "vetoOverriddenSenate",
            "vetoOverrideFailed",
            "vetoOverridePending",
        )
    )

    threshold = _classify_motion_threshold(
        source=vote.source,
        motion=vote.motion,
        is_veto_override=is_veto_override,
        bill_vote_majority_required=bill_vote_majority_required,
    )

    is_first_chamber_vote = chamber == bill_starting_chamber
    passed = _did_motion_pass(
        yes=yes_total,
        no=no_total,
        threshold=threshold,
        is_first_chamber_vote=is_first_chamber_vote,
    )

    # House blast 55-vote override.
    overridden = False
    holder = action_bill_holder if action_bill_holder is not None else chamber
    if action_key == BLAST_MOTION_KEY and holder == "house":
        threshold_votes = _house_blast_threshold(session_cfg, vote.session_ordinal)
        if yes_total < threshold_votes:
            if passed:  # only an override if it flips a would-have-passed vote
                overridden = True
            passed = False

    return DerivedVote(
        vote_id=vote.id,
        source=vote.source,
        chamber=chamber,
        motion=vote.motion,
        action_id=vote.bill_status_id,
        yes=yes_total,
        no=no_total,
        absent=counts["A"],
        excused=counts["E"],
        other=counts["O"],
        gop_yes=sum(gop[b] for b in _YES_BUCKETS),
        gop_no=sum(gop[b] for b in _NO_BUCKETS),
        dem_yes=sum(dem[b] for b in _YES_BUCKETS),
        dem_no=sum(dem[b] for b in _NO_BUCKETS),
        threshold_required=threshold,
        passed=passed,
        motion_passed_overridden=overridden,
        yes_by_proxy=counts["YP"],
        no_by_proxy=counts["NP"],
        yes_excused=counts["YE"],
        no_excused=counts["NE"],
        abstained=counts["AB"],
        no_vote=counts["NV"],
        counts=counts,
    )


def get_vote_majority_required(
    vote_requirements: list[str],
    thresholds_cfg: dict[str, Any],
) -> str:
    """Port of Bill.getVoteMajorityRequired.

    Maps each raw requirement code (e.g. "TWO_THIRDS") through
    ``threshold_mapping`` (unknown codes pass through unchanged, as in MTFP),
    then picks the *controlling* threshold: the one appearing EARLIEST in the
    ordered ``thresholds`` list (most stringent first, "Simple" near the end).

    Tolerance deviations from MTFP (which threw in both cases):
    - empty ``vote_requirements`` (the archive plane) -> "Simple";
    - a mapped value missing from ``thresholds`` is ignored (logged once); if
      nothing valid remains -> "Simple".
    """
    mapping = thresholds_cfg["threshold_mapping"]
    ordered = thresholds_cfg["thresholds"]

    mapped = [mapping.get(req, req) for req in vote_requirements]
    valid = [t for t in mapped if t in ordered]
    for t in mapped:
        if t not in ordered and t not in _logged_unknown_options:
            _logged_unknown_options.add(t)
            logger.warning("Unknown vote requirement %r -> ignored", t)
    if not valid:
        return "Simple"
    return min(valid, key=ordered.index)


def _house_blast_threshold(session_cfg: dict[str, Any], session_ordinal: int) -> int:
    """Read houseBlastThreshold from session config (never hardcoded)."""
    sessions = session_cfg.get("sessions", {})
    entry = sessions.get(str(session_ordinal)) or {}
    threshold = entry.get("houseBlastThreshold")
    if threshold is None:
        raise ValueError(
            f"session {session_ordinal} config has no houseBlastThreshold"
        )
    return int(threshold)
