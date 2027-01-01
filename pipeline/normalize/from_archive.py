"""Pure raw->canonical normalizers for the ARCHIVE API plane (/archive/v1).

No I/O here — every function takes already-fetched raw JSON (from
``pipeline.fetch.archive``) and returns canonical models from
``pipeline.normalize.schema``, mirroring ``from_live`` so downstream code treats
archive and live sessions uniformly.

The archive shape differs substantially from the live plane (see
``tests/fixtures/archive/PROBE-NOTES.md`` for the full mapping):

* Each search-result bill EMBEDS its full ``billActions`` history, ``subjects``
  and sponsor roles — there are no per-bill sub-resource endpoints.
* There is NO integer bill id: the stable key is ``id.billDraftNumber``
  ("LC0209"), used for both ``api_bill_id`` and ``lc_identifier``.
* Archive actions carry NO id — a deterministic synthetic id
  (``code@date#occurrence``) is used. They also carry no ``actionWeight`` and
  only a committee *code* (not the integer this schema's ``committee_id``
  wants), so both map to ``None``.
* There are NO per-legislator roll-call ballots anywhere on the archive plane.
  Some actions carry aggregate yes/no tally strings, which map to
  ``CanonicalAction.vote_yes``/``vote_no``; archive sessions still produce
  bills + actions only (no ``CanonicalVote`` files).

As in ``from_live``, extraction uses ``.get()`` so a missing REQUIRED upstream
field arrives at pydantic as ``None`` and raises ``ValidationError`` (the drift
alarm) rather than a bare ``KeyError``.
"""

from __future__ import annotations

from typing import Any

from pipeline.normalize.from_live import clean_name
from pipeline.normalize.schema import (
    CanonicalAction,
    CanonicalBill,
    CanonicalStaffMember,
)


def _get(d: Any, *path: str) -> Any:
    """Safely walk nested dicts; return None if any step is missing/non-dict."""
    cur = d
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def is_introduced_bill(raw: dict) -> bool:
    """True for an actual introduced bill (has both a bill type and number).

    The archive search returns, alongside introduced bills, thousands of
    unintroduced Legislative Council draft requests (``NoBillType`` in the
    envelope counts): records with a ``billDraftNumber`` but ``billType`` and
    ``billNumber`` both null. Those cannot form a canonical key ("HB 2") and are
    not bills — mirrors ``scrape_live.is_introduced_bill``.
    """
    return bool(raw.get("billType")) and raw.get("billNumber") is not None


_CHAMBER_PREFIX = {"(H)": "HOUSE", "(S)": "SENATE"}


def _action_chamber(description: str | None) -> str | None:
    """Derive chamber from the action description prefix.

    Archive action descriptions are prefixed "(H)"/"(S)" for House/Senate and
    "(C)" for Legislative Council (drafting) rows, which belong to no chamber.
    """
    if not description:
        return None
    return _CHAMBER_PREFIX.get(description[:3])


def _parse_tally(value: Any) -> int | None:
    """Parse an archive vote-tally string ("10") to int; malformed/absent → None."""
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def _action_from_archive(raw: dict, occurrence: int) -> CanonicalAction:
    action_type = raw.get("actionType") or {}
    code = raw.get("code")
    date = raw.get("date")
    description = action_type.get("description")
    # Archive supplies no action id; synthesize a deterministic one from the
    # content so re-runs serialize identically (idempotency) without depending
    # on the API's list ordering. ``occurrence`` is the per-bill occurrence
    # counter for this (code, date) pair, guaranteeing uniqueness even when a
    # bill repeats the same action at the same timestamp.
    synthetic_id = f"{code}@{date}#{occurrence}"
    return CanonicalAction(
        id=synthetic_id,
        date=date,
        description=description,
        code=str(code) if code is not None else None,
        chamber=_action_chamber(description),
        progress_category=_get(action_type, "progressCategory", "description"),
        action_weight=None,  # absent on the archive plane
        committee_id=None,  # archive committee ids are codes, not ints
        # Aggregate tallies carried inline on some archive actions (there are
        # no per-legislator ballots anywhere on this plane).
        vote_yes=_parse_tally(raw.get("yesVotes")),
        vote_no=_parse_tally(raw.get("noVotes")),
    )


def _sponsor_entity_id(roles: list | None) -> int | None:
    """First role's underlying legislative-entity sequence, if any."""
    for role in roles or []:
        entity_id = _get(role, "lawEntity", "entityIdSequence")
        if entity_id is not None:
            return entity_id
    return None


def bill_from_archive(raw: dict, session_ordinal: int) -> CanonicalBill:
    """Normalize one raw archive bill (a ``bills.content`` item) to canonical."""
    bill_type = raw.get("billType")
    bill_number = raw.get("billNumber")
    draft_number = _get(raw, "id", "billDraftNumber")

    subjects = [
        name
        for subj in (raw.get("subjects") or [])
        if (name := _get(subj, "subject", "description")) is not None
    ]
    # NOTE: archive subjects are bare {code, description} — there is no
    # voteMajorityType equivalent, so CanonicalBill.vote_requirements stays []
    # on this plane (derive falls back to a "Simple" majority).

    # Per-bill occurrence counter for each (code, date) pair feeds the
    # synthetic action id. Counted in raw order; duplicates are byte-identical
    # records, so which duplicate gets which suffix cannot affect output.
    seen: dict[tuple[Any, Any], int] = {}
    actions: list[CanonicalAction] = []
    for a in raw.get("billActions") or []:
        pair = (a.get("code"), a.get("date"))
        occurrence = seen.get(pair, 0)
        seen[pair] = occurrence + 1
        actions.append(_action_from_archive(a, occurrence))
    actions.sort(key=lambda a: (a.date, str(a.id)))

    chapter = raw.get("sessionLawChapterNumber")

    return CanonicalBill(
        key=f"{bill_type} {bill_number}",
        bill_type=bill_type,
        bill_number=bill_number,
        session_ordinal=session_ordinal,
        api_bill_id=draft_number,  # no int id on the archive; draft number is stable
        lc_identifier=draft_number,
        title=raw.get("shortTitle"),
        sponsor_id=_sponsor_entity_id(raw.get("primarySponsorBillRoles")),
        requester_type=None,  # archive carries no requesterType equivalent
        requester_id=_sponsor_entity_id(raw.get("requesters")),
        # The drafter is a lawEntity like the sponsor; its name is only carried
        # inline, so staff_from_archive synthesises the matching staff rows.
        # Fiscal analyst and carrier have no archive equivalent.
        drafter_staff_id=_sponsor_entity_id(raw.get("drafters")),
        fiscal_analyst_staff_id=None,
        carrier_id=None,
        subjects=subjects,
        chapter_number=str(chapter) if chapter is not None else None,
        actions=actions,
    )


def staff_from_archive(raw_bills: list) -> list[CanonicalStaffMember]:
    """Synthesise staff rows from the drafters inlined on archive bills.

    The archive plane has no staff table; each ``drafters[]`` entry carries a
    ``lawEntity`` with ``entityIdSequence`` and the drafter's name. One row per
    entity id (first occurrence wins; an entity's name is the same on every
    bill), ``title`` and dates unknown. ``bill.drafter_staff_id`` is the same
    ``entityIdSequence`` (see :func:`bill_from_archive`), so the database join
    works the same way on both planes (#71). Entities with no name at all are
    skipped: a nameless row adds nothing over the unresolved-id fallback.
    """
    seen: dict[int, CanonicalStaffMember] = {}
    for raw in raw_bills or []:
        for role in raw.get("drafters") or []:
            entity = _get(role, "lawEntity") or {}
            entity_id = entity.get("entityIdSequence")
            if entity_id is None or entity_id in seen:
                continue
            first = entity.get("firstName")
            last = entity.get("lastName")
            display = clean_name(first, last)
            if not display:
                continue
            seen[entity_id] = CanonicalStaffMember(
                id=entity_id,
                display_name=display,
                first_name=clean_name(first) or None,
                last_name=clean_name(last) or None,
            )
    return [seen[k] for k in sorted(seen)]
