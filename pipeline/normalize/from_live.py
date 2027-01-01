"""Pure raw->canonical normalizers for the LIVE API plane.

No I/O here — every function takes already-fetched raw JSON (from
``pipeline.fetch.live``) and returns canonical models from
``pipeline.normalize.schema``. Fetching lives in ``live.py``; this stays pure
so it is trivially unit-testable against fixtures.

Extraction is deliberately done with ``.get()`` so that a missing REQUIRED
upstream field arrives at pydantic as ``None`` and raises ``ValidationError``
(the drift alarm), rather than a bare ``KeyError`` from deep indexing.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ValidationError

from pipeline.normalize.schema import (
    CanonicalAction,
    CanonicalBallot,
    CanonicalBill,
    CanonicalCommittee,
    CanonicalCommitteeMember,
    CanonicalDraft,
    CanonicalHearing,
    CanonicalLegislator,
    CanonicalRequester,
    CanonicalStaffMember,
    CanonicalVote,
)


_log = logging.getLogger(__name__)


def _get(d: Any, *path: str) -> Any:
    """Safely walk nested dicts; return None if any step is missing/non-dict."""
    cur = d
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


# --- Bills ---------------------------------------------------------------


def _action_from_status(status: dict) -> CanonicalAction:
    code = status.get("billStatusCode") or {}
    return CanonicalAction(
        id=status.get("id"),
        date=status.get("timeStamp"),
        description=code.get("name"),
        code=code.get("code"),
        chamber=code.get("chamber"),
        # The code-level category (BillStatusCode.billProgressCategory) is
        # deprecated upstream and chamber-blind; since the Phase 3 change the
        # classifier derives the category from the resolved legacy key and the
        # house the action happened in (legacy_keys.json "categories"), so it
        # is not carried here. The record-level category is `stage`.
        progress_category=None,
        result=status.get("result"),
        stage=_get(status, "billProgressCategory", "description"),
        action_weight=code.get("actionWeight"),
        committee_id=status.get("standingCommitteeId"),
    )


def bill_from_live(raw: dict, session_ordinal: int) -> CanonicalBill:
    """Normalize one raw bill (from the bills-search envelope) to canonical."""
    bill_type = _get(raw, "billType", "code")
    bill_number = raw.get("billNumber")
    draft = raw.get("draft") or {}

    subjects = [
        name
        for subj in (draft.get("subjects") or [])
        if (name := _get(subj, "subjectCode", "description")) is not None
    ]

    # Sorted unique voteMajorityType codes across subjects (e.g. "SIMPLE",
    # "TWO_THIRDS") — feeds derive's getVoteMajorityRequired port.
    vote_requirements = sorted(
        {
            vmt
            for subj in (draft.get("subjects") or [])
            if (vmt := _get(subj, "subjectCode", "voteMajorityType")) is not None
        }
    )

    statuses = draft.get("billStatuses") or []
    actions = [_action_from_status(s) for s in statuses]
    # Sort by date, then id ascending (ids may be int or str — stringify for a
    # stable secondary key).
    actions.sort(key=lambda a: (a.date, str(a.id)))

    # ``sessionLawChapterNumber`` is deprecated upstream in favour of
    # ``sessionLawChapter.number``; identical on every chaptered 2025 bill (#46).
    chapter = _get(raw, "sessionLawChapter", "number")

    return CanonicalBill(
        key=f"{bill_type} {bill_number}",
        bill_type=bill_type,
        bill_number=bill_number,
        session_ordinal=session_ordinal,
        api_bill_id=raw.get("id"),
        lc_identifier=draft.get("draftNumber"),
        title=draft.get("shortTitle"),
        sponsor_id=raw.get("sponsorId"),
        requester_type=draft.get("requesterType"),
        requester_id=draft.get("requesterId"),
        drafter_staff_id=raw.get("drafterStaffMemberId"),
        fiscal_analyst_staff_id=draft.get("fiscalAnalystId"),
        carrier_id=raw.get("carrierId"),
        subjects=subjects,
        vote_requirements=vote_requirements,
        chapter_number=str(chapter) if chapter is not None else None,
        actions=actions,
    )


def draft_from_live(raw: dict, session_ordinal: int) -> CanonicalDraft:
    """Normalize one unintroduced LC draft (a bills-search record that fails
    ``scrape_live.is_introduced_bill``) to canonical. Same field sources as
    :func:`bill_from_live`, minus everything that only exists once a bill is
    numbered (type, number, chapter, carrier, vote requirements)."""
    draft = raw.get("draft") or {}
    subjects = [
        name
        for subj in (draft.get("subjects") or [])
        if (name := _get(subj, "subjectCode", "description")) is not None
    ]
    actions = [_action_from_status(s) for s in (draft.get("billStatuses") or [])]
    actions.sort(key=lambda a: (a.date, str(a.id)))
    latest = actions[-1] if actions else None
    return CanonicalDraft(
        lc_identifier=draft.get("draftNumber"),
        session_ordinal=session_ordinal,
        api_bill_id=raw.get("id"),
        title=draft.get("shortTitle"),
        sponsor_id=raw.get("sponsorId"),
        requester_type=draft.get("requesterType"),
        requester_id=draft.get("requesterId"),
        drafter_staff_id=raw.get("drafterStaffMemberId"),
        fiscal_analyst_staff_id=draft.get("fiscalAnalystId"),
        subjects=subjects,
        draft_status=latest.description if latest else None,
        draft_status_date=latest.date if latest else None,
        actions=actions,
    )


# --- Votes ---------------------------------------------------------------


def _floor_ballots(raw_ballots: list) -> list[CanonicalBallot]:
    # Floor legislatorVotes: {legislatorId, voteType, votingMemberStatus}
    return [
        CanonicalBallot(legislator_id=b.get("legislatorId"), vote=b.get("voteType"))
        for b in raw_ballots or []
    ]


def _committee_ballots(raw_ballots: list) -> list[CanonicalBallot]:
    # Executive-action legislatorVotes have a DIFFERENT shape than floor votes:
    # {membership: {legislatorId, ...}, committeeVote}.
    return [
        CanonicalBallot(
            legislator_id=_get(b, "membership", "legislatorId"),
            vote=b.get("committeeVote"),
        )
        for b in raw_ballots or []
    ]


def status_vote_links(raw_bill: dict) -> dict[Any, Any]:
    """``vote id -> bill status id`` from ``draft.billStatuses[].vote``.

    This is the direction the API supports: ``BillStatus.vote``. The reverse
    reference, ``Vote.billStatus``, is marked deprecated in the Bills Service
    schema (#46), so :func:`votes_from_live` prefers this map and falls back to
    the deprecated field only when a vote is missing from it.
    """
    links: dict[Any, Any] = {}
    for status in (raw_bill.get("draft") or {}).get("billStatuses") or []:
        vote_id = _get(status, "vote", "id")
        if vote_id is not None:
            links[vote_id] = status.get("id")
    return links


def votes_from_live(
    raw_votes: list,
    exec_actions: list,
    bill_key: str,
    session_ordinal: int,
    status_links: dict[Any, Any] | None = None,
) -> list[CanonicalVote]:
    """Normalize floor votes and committee (executive-action) votes.

    Floor votes come from ``/votes/findByBillId``. Executive actions that carry
    a non-empty ``legislatorVotes`` become committee-source votes, keyed by the
    executive-action id and dated by ``voteTime``.

    ``status_links`` (from :func:`status_vote_links`) joins each floor vote to
    its bill status through the supported ``BillStatus.vote`` direction. A vote
    absent from the map falls back to the deprecated ``Vote.billStatus.id`` and
    is logged, so a full scrape's log says how often the fallback still fires.

    WARNING: executive-action ids and floor-vote ids live in SEPARATE
    namespaces. A committee vote with ``id == 853`` and a floor vote with
    ``id == 853`` are unrelated. Callers must never join the two on id alone —
    always disambiguate by ``source``.
    """
    votes: list[CanonicalVote] = []
    links = status_links or {}

    for raw in raw_votes or []:
        vote_id = raw.get("id")
        if vote_id in links:
            bill_status_id = links[vote_id]
        else:
            bill_status_id = _get(raw, "billStatus", "id")
            if bill_status_id is not None:
                _log.info(
                    "vote %s on %s linked via deprecated Vote.billStatus "
                    "(no BillStatus.vote forward link)",
                    vote_id,
                    bill_key,
                )
        votes.append(
            CanonicalVote(
                id=vote_id,
                bill_key=bill_key,
                session_ordinal=session_ordinal,
                motion=raw.get("motion"),
                date=raw.get("dateTime"),
                chamber=_get(raw, "systemId", "chamber"),
                sequence=_get(raw, "systemId", "sequence"),
                bill_status_id=bill_status_id,
                ballots=_floor_ballots(raw.get("legislatorVotes")),
                source="floor",
            )
        )

    for action in exec_actions or []:
        raw_ballots = action.get("legislatorVotes") or []
        if not raw_ballots:
            continue  # exec action with no recorded roll call is not a "vote"
        votes.append(
            CanonicalVote(
                id=action.get("id"),
                bill_key=bill_key,
                session_ordinal=session_ordinal,
                motion=action.get("motion"),
                date=action.get("voteTime"),
                chamber=_get(
                    action, "standingCommitteeMeeting", "standingCommittee", "chamber"
                ),
                sequence=None,
                bill_status_id=action.get("billStatusId"),
                ballots=_committee_ballots(raw_ballots),
                source="committee",
            )
        )

    # Deterministic order: floor votes, then committee votes, each by id.
    # The API serves executive actions in no stable order; on 2026-10-14 two
    # swapped and 862 vote files changed with identical content, which buries
    # real changes in the data history. Ids ascend with time within a source.
    votes.sort(key=lambda v: (v.source != "floor", v.id))
    return votes


# --- Hearings ------------------------------------------------------------


def hearings_from_live(
    raw: list,
    bill_key: str,
    session_ordinal: int,
) -> list[CanonicalHearing]:
    """Normalize standing-committee bill hearings."""
    hearings: list[CanonicalHearing] = []
    for item in raw or []:
        meeting = item.get("committeeMeeting") or {}
        committee = meeting.get("standingCommittee") or {}
        hearings.append(
            CanonicalHearing(
                id=item.get("id"),
                bill_key=bill_key,
                session_ordinal=session_ordinal,
                committee_id=committee.get("id"),
                committee_name=_get(
                    committee, "committeeDetails", "committeeCode", "name"
                ),
                date=meeting.get("meetingTime"),
                location=meeting.get("location"),
                status=item.get("status"),
            )
        )
    return hearings


# --- Legislators ---------------------------------------------------------

_DISTRICT_PREFIX = {"HOUSE": "HD", "SENATE": "SD"}


def _date10(value: Any) -> str | None:
    """Truncate an ISO date/datetime string to its ``YYYY-MM-DD`` prefix."""
    if not value or not isinstance(value, str):
        return None
    return value[:10]


def _session_window(raw: dict, ordinal: str) -> tuple[str, str] | None:
    """The (start, end) service window for ``ordinal`` from a raw legislator.

    Read off ``sessionMemberships[].session`` for the membership whose
    ``ordinals`` matches the target session: ``startDate`` .. ``sineDieDate``
    (falling back to the parent legislature's ``endDate`` when a session has no
    sine-die date recorded). Returns ``None`` when this legislator has no
    membership for the target session at all.
    """
    for m in raw.get("sessionMemberships") or []:
        s = m.get("session") or {}
        if str(s.get("ordinals")) == ordinal:
            start = _date10(s.get("startDate"))
            end = _date10(s.get("sineDieDate")) or _date10(
                _get(s, "legislature", "endDate")
            )
            if start:
                return (start, end or "9999-12-31")
            return None
    return None


def _terms(raw: dict) -> list[dict]:
    """A raw legislator's terms of service, newest first.

    Since 2026-12-16 ``/legislators/v1/legislators`` returns a person with a
    nested ``legislativeTerms`` list, and ``chamber``, ``district``,
    ``politicalParty``, ``startDate`` and ``endDate`` live on each term. Before
    that the same five fields sat on the legislator itself (the shape the
    spec now calls ``LegacyLegislator``, still served by ``findBySessionId``);
    such a record is treated as its own single term, so both shapes read the
    same way.
    """
    terms = [t for t in (raw.get("legislativeTerms") or []) if isinstance(t, dict)]
    if not terms:
        return [raw]
    return sorted(terms, key=lambda t: _date10(t.get("startDate")) or "", reverse=True)


def _session_term(raw: dict, session_ordinal: int) -> dict | None:
    """The term under which this raw legislator served ``session_ordinal``.

    ``None`` when they did not serve it; see :func:`serves_session` for the
    rule. When more than one term overlaps the session the newest wins.
    """
    ordinal = str(session_ordinal)
    terms = _terms(raw)
    window = _session_window(raw, ordinal)
    if window is None:
        # No membership for this session, or no derivable window. If the record
        # has ANY membership for the ordinal but no dated window, fall back to
        # "still active"; if it has no membership at all, it did not serve.
        has_membership = any(
            str((m.get("session") or {}).get("ordinals")) == ordinal
            for m in (raw.get("sessionMemberships") or [])
        )
        if not has_membership:
            return None
        return next((t for t in terms if _date10(t.get("endDate")) is None), None)

    w_start, w_end = window
    for term in terms:
        start = _date10(term.get("startDate")) or "0000-01-01"
        end = _date10(term.get("endDate"))  # None => still serving
        if start > w_end:
            continue
        if end is not None and end < w_start:
            continue
        return term
    return None


def serves_session(raw: dict, session_ordinal: int) -> bool:
    """True if this raw legislator actually served in the target session.

    ``/legislators/v1/legislators`` returns EVERY legislator the API knows,
    across all time (211 rows for the 150 seats of the 2025 session), so a naive
    normalize double-books districts and lets zero-ballot non-members shadow the
    real representative. The robust disambiguator carried in the raw payload is
    the *service interval*: a person served the session iff (a) they have a
    ``sessionMembership`` for its ordinal AND (b) one of their terms'
    ``[startDate, endDate]`` intervals overlaps that session's window
    (``session.startDate`` .. ``sineDieDate``). ``endDate`` null means still
    serving. The terms are read by :func:`_terms`, which handles both the
    nested and the older flat payload.

    Interval overlap (not mere membership) is what drops stale records such as a
    legislator whose term ended *before* the session opened yet still carries a
    membership row, while KEEPING both halves of a genuine mid-session
    replacement (both cast ballots and must resolve) — verified against the 2025
    corpus: every one of the 151 ballot-casting ids survives this filter, so it
    orphans zero ballots.

    Fallback: when no session window can be derived from the payload (older/edge
    records), accept a legislator who is still active (``endDate`` null/empty),
    matching the brief's documented degenerate-case rule.
    """
    return _session_term(raw, session_ordinal) is not None


class RosterSanityError(RuntimeError):
    """The filtered roster is implausibly small — likely upstream shape drift."""


# A regular Montana session seats 150 legislators (100 HD + 50 SD). Mid-session
# replacements can push the serving roster slightly above that; it should never
# be meaningfully below. 140 leaves headroom for data lag without masking a
# payload-shape change that fails the filter closed.
_MIN_REGULAR_ROSTER = 140
# The overlap filter legitimately drops stale membership-carrying records (~24%
# of the 2025 corpus). Dropping over half of membership-matching rows is not a
# plausible stale-record rate — it means serves_session stopped recognizing the
# payload (e.g. renamed date fields) and is silently failing closed.
_MAX_DROP_FRACTION = 0.5


def check_roster_sanity(
    raw_list: list,
    kept_count: int,
    session_ordinal: int,
    *,
    introduced_bills: int | None = None,
) -> None:
    """Fail LOUDLY if the serving-roster filter produced an implausible result.

    ``serves_session`` fails *closed*: if a future payload renames the fields it
    reads (``sessionMemberships``, ``startDate``/``endDate``…), legislators stop
    matching and the roster silently shrinks toward empty — every district
    lookup then breaks with no red signal. This gate turns that silent
    degradation into a nonzero scrape exit (the workflow canary): raise when the
    filtered roster is below :data:`_MIN_REGULAR_ROSTER` for a REGULAR session
    (ordinal ending in 1; specials can legitimately seat fewer participants), or
    when the filter dropped more than half of the membership-matching rows.

    ``introduced_bills`` is how many introduced bills the session has right
    now. Before a session opens the API carries its LC drafts but no bills and
    no roster (the 2027 session was provisioned in September 2026; its members
    are not seated until after the November election), so a floor of 140
    would keep the daily scrape red for months for a reason that is not drift.
    With ``introduced_bills == 0`` the floor is therefore waived with a
    warning — there are no ballots to orphan yet — and it is a hard gate again
    from the first introduced bill. The drop-fraction check is never waived:
    a roster that exists but is mostly filtered out is shape drift regardless
    of whether bills have been introduced. ``None`` (callers that do not know
    the bill count) keeps the gate strict.
    """
    ordinal = str(session_ordinal)
    matching = sum(
        1
        for r in raw_list or []
        if any(
            str((m.get("session") or {}).get("ordinals")) == ordinal
            for m in (r.get("sessionMemberships") or [])
        )
    )
    is_regular = session_ordinal % 10 == 1
    if is_regular and kept_count < _MIN_REGULAR_ROSTER and introduced_bills == 0:
        _log.warning(
            "roster for regular session %s has only %d legislators (< %d) but "
            "no introduced bills yet; treating this as the pre-session state, "
            "not as payload drift — the floor applies from the first introduced "
            "bill",
            session_ordinal,
            kept_count,
            _MIN_REGULAR_ROSTER,
        )
    elif is_regular and kept_count < _MIN_REGULAR_ROSTER:
        raise RosterSanityError(
            f"filtered roster for regular session {session_ordinal} has only "
            f"{kept_count} legislators (< {_MIN_REGULAR_ROSTER}); upstream "
            "legislator payload has likely changed shape — refusing to commit "
            "a degraded roster"
        )
    if matching and kept_count < (1 - _MAX_DROP_FRACTION) * matching:
        raise RosterSanityError(
            f"serving-session filter kept {kept_count} of {matching} "
            f"membership-matching legislators for {session_ordinal} "
            f"(dropped >{_MAX_DROP_FRACTION:.0%}); upstream legislator payload "
            "has likely changed shape — refusing to commit a degraded roster"
        )


def legislators_from_live(
    raw_list: list, session_ordinal: int
) -> list[CanonicalLegislator]:
    """Normalize the roster, filtered to legislators serving ``session_ordinal``.

    See :func:`serves_session` for the (data-justified) filtering rule. This is
    the roster entry point the scrape uses; :func:`legislator_from_live`
    normalizes a single already-selected record.
    """
    return [
        legislator_from_live(r, session_ordinal)
        for r in (raw_list or [])
        if serves_session(r, session_ordinal)
    ]


# A seated legislator always has a chamber and a district. More than this share
# of a roster without them is not vacancies or data lag: it means the fields
# moved in the payload and the normalizer is reading nothing.
_MAX_UNPLACED_FRACTION = 0.1


def check_roster_fields(
    legislators: list[CanonicalLegislator], session_ordinal: int
) -> None:
    """Fail LOUDLY if the roster came out without chambers or districts.

    :func:`check_roster_sanity` counts legislators; it cannot see a roster of
    the right size whose every row is hollow. That is what the 2026-12-16
    payload change produced: ``chamber``, ``district`` and ``politicalParty``
    moved under ``legislativeTerms``, the count stayed at 150, and every one
    of those fields normalized to ``None``. An empty roster is not checked
    here (the count gate owns that case).
    """
    if not legislators:
        return
    for name in ("chamber", "district"):
        missing = sum(1 for leg in legislators if getattr(leg, name) is None)
        if missing > _MAX_UNPLACED_FRACTION * len(legislators):
            raise RosterSanityError(
                f"{missing} of {len(legislators)} legislators for "
                f"{session_ordinal} have no {name}; upstream legislator payload "
                "has likely changed shape — refusing to commit a degraded roster"
            )


def clean_name(*parts: Any) -> str:
    """Join name parts, collapsing internal whitespace and stripping the ends.

    Upstream names carry doubled spaces (staff ``"Maddie  Krezowski"``, the
    2027 roster's ``"Gayle  Lammers"``); a LIKE search for the single-spaced
    name must still match, so every ``display_name`` goes through here. ``None``
    parts are skipped.
    """
    return " ".join(" ".join(str(p) for p in parts if p is not None).split())


def legislator_from_live(
    raw: dict, session_ordinal: int | None = None
) -> CanonicalLegislator:
    """Normalize one legislator record.

    Party, chamber and district come from the term served in
    ``session_ordinal`` (:func:`_session_term`); with no session given, or no
    term matching it, from the newest term.
    """
    first = raw.get("firstName")
    last = raw.get("lastName")
    display = clean_name(raw.get("displayName") or f"{first} {last}")

    term = None
    if session_ordinal is not None:
        term = _session_term(raw, session_ordinal)
    if term is None:
        term = _terms(raw)[0]

    district = term.get("district") or {}
    prefix = _DISTRICT_PREFIX.get(district.get("chamber"))
    number = district.get("number")
    district_str = f"{prefix} {number}" if prefix and number is not None else None

    return CanonicalLegislator(
        id=raw.get("id"),
        first_name=first,
        last_name=last,
        display_name=display,
        party=_get(term, "politicalParty", "code"),
        chamber=term.get("chamber"),
        district=district_str,
    )


# --- Staff ---------------------------------------------------------------


def staff_member_from_live(raw: dict) -> CanonicalStaffMember:
    """Normalize one staff row. ``emailAddress`` is dropped on purpose (#71).

    ``displayName`` is null on every upstream row, so the display name is
    built from first + last name (whitespace-collapsed). A row with neither
    name falls back to the upstream ``displayName``; a row with no name at all
    reaches pydantic as ``None`` and raises. :func:`staff_from_live` skips such
    rows rather than failing the scrape.
    """
    first = raw.get("firstName")
    last = raw.get("lastName")
    display = clean_name(first, last) or clean_name(raw.get("displayName")) or None
    return CanonicalStaffMember(
        id=raw.get("id"),
        display_name=display,
        first_name=clean_name(first) or None,
        last_name=clean_name(last) or None,
        title=raw.get("title"),
        chamber=raw.get("chamber"),
        start_date=_date10(raw.get("startDate")),
        end_date=_date10(raw.get("endDate")),
    )


def staff_from_live(raw: list, session_ordinal: int) -> list[CanonicalStaffMember]:
    """Normalize the whole staff table for ``session_ordinal``.

    Unlike :func:`legislators_from_live` this does NOT filter to the session:
    the API has no per-session staff list, and bills from different sessions
    reference both old and re-registered ids for the same person (58, 127 in
    2025; 1301 in 2027 drafts), so every row must resolve. Rows are kept one
    per id, unde-duplicated, sorted by id for a stable file.
    ``session_ordinal`` is accepted for symmetry with the roster normalizer
    and to keep the call site explicit about which session's file it writes.

    A row that fails validation (no id, no name at all) is logged and skipped,
    not raised: the staff table only resolves drafter / fiscal-analyst names,
    and one bad row in a table spanning every session must not stop the bill
    scrape. Bills referencing a skipped id degrade to ``{"id": N, "name": None}``.
    """
    del session_ordinal  # the staff table is session-independent upstream
    members: list[CanonicalStaffMember] = []
    for r in raw or []:
        try:
            members.append(staff_member_from_live(r))
        except ValidationError as exc:
            _log.warning(
                "skipping staff row id=%r: %d validation error(s)",
                r.get("id") if isinstance(r, dict) else None,
                exc.error_count(),
            )
    members.sort(key=lambda m: m.id)
    return members


# --- Committees ----------------------------------------------------------


def _committee_from_raw(raw: dict, committee_type: str) -> CanonicalCommittee:
    members = [
        CanonicalCommitteeMember(
            legislator_id=m.get("legislatorId"),
            role=_get(m, "type", "name"),
        )
        for m in (raw.get("memberships") or [])
    ]
    return CanonicalCommittee(
        id=raw.get("id"),
        name=_get(raw, "committeeDetails", "committeeCode", "name"),
        chamber=raw.get("chamber"),  # absent (None) for non-standing committees
        committee_type=committee_type,
        members=members,
    )


def committees_from_live(
    standing: list,
    non_standing: list,
) -> list[CanonicalCommittee]:
    """Normalize standing + non-standing committees into one canonical list."""
    result = [_committee_from_raw(c, "standing") for c in standing or []]
    result += [_committee_from_raw(c, "non_standing") for c in non_standing or []]
    return result


# --- Requesters ----------------------------------------------------------


def requesters_from_live(
    refs: Any,
    raw_legislators: list,
    organizations: list | None,
    committees: list,
    previous: list[dict] | None = None,
) -> list[CanonicalRequester]:
    """Resolve each referenced ``(requester_type, requester_id)`` to a name.

    ``refs`` are the pairs the session's bills and drafts carry. Each type
    resolves against its own upstream table: ``LEGISLATOR`` against the whole
    unfiltered legislator list (a 2027 draft's requester may not be seated in
    2027), ``AGENCY`` against ``/legislators/v1/organizations``, and
    ``STANDING_COMMITTEE`` / ``NON_STANDING_COMMITTEE`` against the raw
    committee lists passed in ``committees`` (committee ids are global, so
    this legislature's and the previous one's lists merge without collision).

    A pair nothing resolves keeps the entry from ``previous`` (the last
    ``requesters.json``) when there is one, so a failed organizations fetch
    does not erase names it resolved yesterday; otherwise it is kept with
    ``name`` None. Sorted by ``(type, id)`` for a stable file.
    """
    legislators = {
        r.get("id"): r for r in raw_legislators or [] if isinstance(r, dict)
    }
    agencies = {
        r.get("id"): r.get("name")
        for r in organizations or []
        if isinstance(r, dict)
    }
    committee_names = {
        c.get("id"): _get(c, "committeeDetails", "committeeCode", "name")
        for c in committees or []
        if isinstance(c, dict)
    }
    kept = {(p.get("type"), p.get("id")): p for p in previous or []}

    out: list[CanonicalRequester] = []
    for rtype, rid in sorted({(t, i) for t, i in refs if t is not None and i is not None}):
        resolved: CanonicalRequester | None = None
        if rtype == "LEGISLATOR" and rid in legislators:
            leg = legislator_from_live(legislators[rid])
            resolved = CanonicalRequester(
                type=rtype, id=rid, name=leg.display_name, party=leg.party,
                district=leg.district, chamber=leg.chamber,
            )
        elif rtype == "AGENCY" and agencies.get(rid):
            resolved = CanonicalRequester(
                type=rtype, id=rid, name=clean_name(agencies[rid])
            )
        elif rtype.endswith("COMMITTEE") and committee_names.get(rid):
            resolved = CanonicalRequester(
                type=rtype, id=rid, name=clean_name(committee_names[rid])
            )
        if resolved is None and (rtype, rid) in kept:
            resolved = CanonicalRequester.model_validate(kept[(rtype, rid)])
        out.append(resolved or CanonicalRequester(type=rtype, id=rid))
    return out
