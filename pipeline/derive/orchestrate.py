"""Single entry point wiring the derivation modules together for one bill.

This is the module Task 7 (SQLite build) should call. ``derive_bill`` runs the
full derivation pipeline over canonical models:

1. classify every action (``classify_actions.classify_bill_actions``);
2. derive every vote, joining each ``CanonicalVote`` to its action via
   ``vote.bill_status_id == action.id`` so the vote inherits the action's
   key / bill-holder / flags (this join is what arms the House blast 55-vote
   override and veto-override threshold detection);
3. derive step-by-step progress (``progress.derive_progress``);
4. derive the current status (``progress.derive_status``).

All pure; the only inputs are canonical models + loaded config dicts. ``now``
is injectable for deterministic tests (defaults to ``datetime.now()``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pipeline.derive.classify_actions import ClassifiedAction, classify_bill_actions
from pipeline.derive.progress import derive_progress, derive_status
from pipeline.derive.votes import DerivedVote, derive_vote, get_vote_majority_required
from pipeline.normalize.schema import CanonicalBill, CanonicalVote


@dataclass
class DerivedBill:
    """Everything the storage layer needs for one bill."""

    bill: CanonicalBill
    classified_actions: list[ClassifiedAction]
    derived_votes: list[DerivedVote]
    # Per-step dicts: {step, status, status_label, status_date}
    progress: list[dict[str, Any]]
    # {status_key, label, status, status_at_session_end}
    status: dict[str, Any]
    # Controlling vote threshold for the bill ("Simple", "2/3 of Each House", ...)
    vote_majority_required: str


def derive_votes_for_bill(
    bill: CanonicalBill,
    votes: list[CanonicalVote],
    roster: dict[int, str],
    session_cfg: dict[str, Any],
    classified: list[ClassifiedAction],
    *,
    bill_vote_majority_required: str = "Simple",
) -> list[DerivedVote]:
    """Derive all of a bill's votes, each joined to its classified action.

    The join key is ``vote.bill_status_id == action.id`` (live plane). Votes
    with no matching action (or ``bill_status_id`` None) still derive — they
    just lack action context, so the blast override cannot arm for them.
    """
    by_action_id = {c.action.id: c for c in classified}
    first_chamber = "house" if bill.key.startswith("H") else "senate"
    out: list[DerivedVote] = []
    for v in votes:
        ca = by_action_id.get(v.bill_status_id)
        out.append(
            derive_vote(
                v,
                roster,
                session_cfg,
                bill_starting_chamber=first_chamber,
                action_key=ca.key if ca else None,
                action_bill_holder=ca.bill_holder if ca else None,
                action_flags=ca.flags if ca else None,
                bill_vote_majority_required=bill_vote_majority_required,
            )
        )
    return out


def derive_bill(
    bill: CanonicalBill,
    votes: list[CanonicalVote],
    roster: dict[int, str],
    config: dict[str, dict[str, Any]],
    session_cfg: dict[str, Any],
    *,
    committee_names: dict[int, str] | None = None,
    now: datetime | None = None,
    plane: str = "live",
) -> DerivedBill:
    """Run the full derivation pipeline for one bill.

    Args:
        bill: canonical bill (actions embedded).
        votes: the bill's canonical votes (empty on the archive plane).
        roster: legislator id -> party code ('R'/'D'/...), for party tallies.
        config: loaded config dicts keyed ``actions`` / ``bill_types`` /
            ``bill_statuses`` / ``vote_thresholds`` (from ``pipeline.config``
            loaders).
        session_cfg: ``load_session_config()`` output (endDate,
            houseBlastThreshold per session — never hardcoded).
        committee_names: optional committee id -> name map; enables the joint
            approps subcommittee exclusion for budget bills.
        now: clock override for the post-session retroactive blocking logic.
        plane: ``"live"`` or ``"archive"``; selects where each action's
            progress category comes from (see ``classify_bill_actions``).
            ``config["legacy_keys"]`` (optional) is the August-vocabulary
            translation table.
    """
    classified = classify_bill_actions(
        bill, config["actions"], config.get("legacy_keys"), votes, plane=plane
    )

    vote_majority_required = get_vote_majority_required(
        bill.vote_requirements, config["vote_thresholds"]
    )

    derived_votes = derive_votes_for_bill(
        bill,
        votes,
        roster,
        session_cfg,
        classified,
        bill_vote_majority_required=vote_majority_required,
    )

    progress = derive_progress(
        bill,
        classified,
        derived_votes,
        session_cfg,
        config["bill_types"],
        committee_names=committee_names,
        now=now,
    )
    status = derive_status(
        bill, classified, session_cfg, config["bill_statuses"], now=now
    )

    return DerivedBill(
        bill=bill,
        classified_actions=classified,
        derived_votes=derived_votes,
        progress=progress,
        status=status,
        vote_majority_required=vote_majority_required,
    )
