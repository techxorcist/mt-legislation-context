"""Canonical pydantic models — the project's core data contract.

These are OUR shapes, produced by both the live plane (``from_live``) and,
later, the archive plane (``from_archive``). They are deliberately strict:

* ``extra="forbid"`` — a typo or an unmapped field in our own normalizers is a
  bug, and we want it to blow up in tests, not slip through.
* Required fields (no ``| None``) must be present. If the upstream API drops or
  renames a field we depend on, the normalizer passes ``None`` and pydantic
  raises ``ValidationError`` — that is the intended drift alarm.

Serialize with ``model.to_json_dict()`` (JSON-safe primitives: datetimes become
ISO strings, etc.).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class CanonicalModel(BaseModel):
    """Base for every canonical model: strict, with a JSON-dump helper."""

    model_config = ConfigDict(extra="forbid")

    def to_json_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict (datetimes as ISO strings, etc.)."""
        return self.model_dump(mode="json")


class CanonicalAction(CanonicalModel):
    """One entry in a bill's action history (a ``billStatus``)."""

    id: int | str
    date: datetime
    description: str
    code: str
    chamber: str | None = None
    progress_category: str | None = None
    # August 2026 live-plane fields (see docs/API-REFERENCE.md §2). ``result``
    # is the outcome enum (BILL_PASSED, BILL_NOT_CONCURRED_AS_AMENDED, ...)
    # that replaced the outcome clause in the status name; ``stage`` is the
    # record-level billProgressCategory description, the one the schema says
    # to read. The archive plane carries neither.
    result: str | None = None
    stage: str | None = None
    action_weight: str | None = None
    committee_id: int | None = None
    # Aggregate vote tallies, populated on the ARCHIVE plane from inline
    # per-action yesVotes/noVotes strings; the live plane leaves them None
    # because its votes carry full per-legislator ballots instead.
    vote_yes: int | None = None
    vote_no: int | None = None


class CanonicalBill(CanonicalModel):
    key: str  # "HB 2"
    bill_type: str  # "HB"
    bill_number: int
    session_ordinal: int
    # Live plane: an integer bill id. Archive plane has no integer id — its
    # stable per-bill key is the draft number (e.g. "LC0209"), so this widens
    # to accept a string there.
    api_bill_id: int | str
    lc_identifier: str  # draft.draftNumber, e.g. "LC0447"
    title: str  # draft.shortTitle
    sponsor_id: int | None = None
    requester_type: str | None = None
    requester_id: int | None = None
    # Who drafted the bill, its fiscal analyst, and the member who carries it
    # in the second chamber (#71). The two staff ids resolve against the
    # session's ``staff`` roster; ``carrier_id`` is a legislator id. Live
    # plane: bill.drafterStaffMemberId, draft.fiscalAnalystId, bill.carrierId.
    # Archive plane: drafter from drafters[0].lawEntity.entityIdSequence; the
    # other two are not carried there and stay None.
    drafter_staff_id: int | None = None
    fiscal_analyst_staff_id: int | None = None
    carrier_id: int | None = None
    subjects: list[str] = []
    # Sorted unique subject ``voteMajorityType`` codes (e.g. "SIMPLE",
    # "TWO_THIRDS") — the raw enum family behind MTFP's voteRequirements /
    # VOTE_THRESHOLD_MAPPING. The live plane populates this from
    # draft.subjects[].subjectCode.voteMajorityType; the archive plane carries
    # no equivalent (its subjects are bare code+description), so it stays [].
    vote_requirements: list[str] = []
    chapter_number: str | None = None
    actions: list[CanonicalAction] = []


class CanonicalBallot(CanonicalModel):
    legislator_id: int
    vote: str  # voteType / committeeVote, verbatim


class CanonicalDraft(CanonicalModel):
    """An unintroduced Legislative Council draft request (an "LC").

    The bills-search endpoint serves these beside introduced bills, with a
    ``draftNumber`` and short title but ``billType``/``billNumber`` null. They
    cannot form a bill key ("HB 2"), so they are kept apart from
    :class:`CanonicalBill`: one record per LC, keyed by ``lc_identifier``
    within the session. On introduction the same upstream record gains a bill
    type and number and moves to ``bills/`` (same ``api_bill_id`` and
    ``lc_identifier``), and drops out of ``drafts.json``.

    ``draft_status`` / ``draft_status_date`` are the newest drafting-stage
    status (e.g. "(LC) Drafter Assigned"); ``actions`` keeps the full list.
    """

    lc_identifier: str  # draft.draftNumber, e.g. "LC0003"
    session_ordinal: int
    api_bill_id: int | str
    title: str  # draft.shortTitle
    sponsor_id: int | None = None
    requester_type: str | None = None
    requester_id: int | None = None
    drafter_staff_id: int | None = None
    fiscal_analyst_staff_id: int | None = None
    subjects: list[str] = []
    draft_status: str | None = None
    draft_status_date: datetime | None = None
    actions: list[CanonicalAction] = []


class CanonicalVote(CanonicalModel):
    id: int
    bill_key: str
    session_ordinal: int
    motion: str | None = None
    date: datetime
    chamber: str | None = None
    sequence: str | int | None = None
    bill_status_id: int | None = None
    ballots: list[CanonicalBallot] = []
    # "floor" for /votes results; "committee" for executive actions that carry
    # legislatorVotes.
    source: Literal["floor", "committee"]


class CanonicalHearing(CanonicalModel):
    id: int
    bill_key: str
    session_ordinal: int
    committee_id: int | None = None
    committee_name: str | None = None
    date: datetime | None = None
    location: str | None = None
    status: str | None = None


class CanonicalLegislator(CanonicalModel):
    id: int
    first_name: str
    last_name: str
    display_name: str
    party: str | None = None
    chamber: str | None = None
    district: str | None = None  # "HD 42" / "SD 13"


class CanonicalStaffMember(CanonicalModel):
    """One row of the Legislature's staff table (``/legislators/v1/staffMembers``).

    Kept one-per-id exactly as the API returns it: the table re-registers
    people under new ids (127 and 1301 are the same attorney), so callers
    match on ``display_name``, never on id equality across rows. The upstream
    ``emailAddress`` is deliberately not modelled (#71).
    """

    id: int
    display_name: str
    first_name: str | None = None
    last_name: str | None = None
    title: str | None = None
    chamber: str | None = None
    start_date: str | None = None
    end_date: str | None = None


class CanonicalRequester(CanonicalModel):
    """Who a bill or draft was requested by, resolved to a name.

    ``(type, id)`` is the upstream ``requesterType`` / ``requesterId`` pair;
    the id space depends on the type: ``LEGISLATOR`` ids are legislator ids,
    ``AGENCY`` ids are ``/legislators/v1/organizations`` ids, and the two
    committee types are committee ids (an interim committee of the previous
    legislature requests the next session's bills). ``party`` / ``district``
    / ``chamber`` are set for legislators only. ``name`` is ``None`` when the
    id resolves nowhere.
    """

    type: str
    id: int
    name: str | None = None
    party: str | None = None
    district: str | None = None  # "HD 42" / "SD 13"
    chamber: str | None = None


class CanonicalCommitteeMember(CanonicalModel):
    legislator_id: int
    role: str | None = None


class CanonicalCommittee(CanonicalModel):
    id: int
    name: str
    chamber: str | None = None
    committee_type: Literal["standing", "non_standing"]
    members: list[CanonicalCommitteeMember] = []
