"""Every field the live normalizer reads must exist in the vendored OpenAPI
documents, and its deprecation state must match what we have acknowledged.

This is the guard the spec watcher runs when the documents change. It fails in
three ways, each telling a different story:

* a field is missing from the schema: the API removed or renamed something we
  read, and ``pipeline/normalize/from_live.py`` is about to start emitting
  ``None`` into pydantic;
* a field is newly deprecated: the API is telling us to move, and the
  ``KNOWN_DEPRECATED`` allowlist below (with its tracking issue) needs an entry;
* a field is no longer deprecated: the allowlist entry can be retired.

Issue #46 tracks the entries currently in the allowlist.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
OPENAPI = ROOT / "docs" / "openapi"

# (service, schema, property) for every property read by from_live.py, by the
# function that reads it. Nested reads list each hop that is a schema property.
FIELDS_READ: list[tuple[str, str, str]] = [
    # _action_from_status
    ("bills", "BillStatus", "id"),
    ("bills", "BillStatus", "timeStamp"),
    ("bills", "BillStatus", "billStatusCode"),
    ("bills", "BillStatus", "standingCommitteeId"),
    ("bills", "BillStatus", "result"),
    ("bills", "BillStatus", "billProgressCategory"),
    ("bills", "BillProgressCategory", "description"),
    ("bills", "BillStatus", "result"),
    ("bills", "BillStatus", "billProgressCategory"),
    ("bills", "BillStatus", "vote"),
    ("bills", "BillStatusCode", "name"),
    ("bills", "BillStatusCode", "code"),
    ("bills", "BillStatusCode", "chamber"),
    ("bills", "BillStatusCode", "actionWeight"),
    # bill_from_live
    ("bills", "Bill", "id"),
    ("bills", "Bill", "billType"),
    ("bills", "Bill", "billNumber"),
    ("bills", "Bill", "sponsorId"),
    ("bills", "Bill", "sessionLawChapter"),
    ("bills", "BillSessionLawChapter", "number"),
    ("bills", "BillType", "code"),
    ("bills", "SubjectCode", "description"),
    ("bills", "SubjectCode", "voteMajorityType"),
    # votes_from_live (floor)
    ("bills", "Vote", "id"),
    ("bills", "Vote", "motion"),
    ("bills", "Vote", "dateTime"),
    ("bills", "Vote", "systemId"),
    ("bills", "Vote", "billStatus"),
    ("bills", "VoteSystemId", "chamber"),
    ("bills", "VoteSystemId", "sequence"),
    ("bills", "LegislatorVote", "legislatorId"),
    ("bills", "LegislatorVote", "voteType"),
    # votes_from_live (committee)
    ("committees", "ExecutiveAction", "id"),
    ("committees", "ExecutiveAction", "motion"),
    ("committees", "ExecutiveAction", "voteTime"),
    ("committees", "ExecutiveAction", "billStatusId"),
    ("committees", "ExecutiveAction", "legislatorVotes"),
    ("committees", "ExecutiveAction", "standingCommitteeMeeting"),
    ("committees", "StandingCommitteeMeeting", "standingCommittee"),
    ("committees", "StandingCommittee", "chamber"),
    ("committees", "LegislatorVote", "committeeVote"),
    ("committees", "LegislatorVote", "membership"),
    ("committees", "Membership", "legislatorId"),
    # hearings_from_live
    ("committees", "StandingCommitteeMeetingBillHearing", "id"),
    ("committees", "StandingCommitteeMeetingBillHearing", "committeeMeeting"),
    ("committees", "StandingCommitteeMeetingBillHearing", "status"),
    ("committees", "StandingCommitteeMeeting", "meetingTime"),
    ("committees", "StandingCommitteeMeeting", "location"),
    # committees_from_live
    ("committees", "StandingCommittee", "id"),
    ("committees", "StandingCommittee", "committeeDetails"),
    ("committees", "CommitteeDetails", "committeeCode"),
    ("committees", "CommitteeCode", "name"),
    ("committees", "Membership", "type"),
    ("committees", "MemberType", "name"),
    # requesters_from_live (AGENCY names from /legislators/v1/organizations)
    ("legislators", "Organization", "id"),
    ("legislators", "Organization", "name"),
    # legislators_from_live / serves_session
    ("legislators", "Legislator", "id"),
    ("legislators", "Legislator", "firstName"),
    ("legislators", "Legislator", "lastName"),
    ("legislators", "Legislator", "displayName"),
    ("legislators", "Legislator", "sessionMemberships"),
    # Legislator.legislativeTerms carries these since 2026-12-16. The live
    # payload has that list but the published Legislator schema does not name
    # it, so it cannot be guarded here; the term's own fields can.
    ("legislators", "LegislativeTerm", "chamber"),
    ("legislators", "LegislativeTerm", "startDate"),
    ("legislators", "LegislativeTerm", "endDate"),
    ("legislators", "LegislativeTerm", "politicalParty"),
    ("legislators", "LegislativeTerm", "district"),
    ("legislators", "PoliticalParty", "code"),
    ("legislators", "District", "chamber"),
    ("legislators", "District", "number"),
    ("legislators", "SessionMembership", "session"),
    ("legislators", "Session", "ordinals"),
    ("legislators", "Session", "startDate"),
    ("legislators", "Session", "sineDieDate"),
    ("legislators", "Session", "legislature"),
    ("legislators", "Legislature", "endDate"),
]

# Fields we read that the schema marks deprecated, with the issue that owns
# the migration. Remove an entry when the normalizer stops reading the field or
# the schema stops marking it; the test fails until you do.
KNOWN_DEPRECATED: dict[tuple[str, str, str], str] = {
    # Fallback only: read when a floor vote has no BillStatus.vote forward link.
    ("bills", "Vote", "billStatus"): "#46",
}


def _schemas(service: str) -> dict:
    return json.loads((OPENAPI / f"{service}.json").read_text(encoding="utf-8"))[
        "components"
    ]["schemas"]


def _is_deprecated(prop: dict) -> bool:
    return prop.get("deprecated") is True or "deprecat" in str(
        prop.get("description") or ""
    ).lower()


@pytest.mark.parametrize("service,schema,prop", FIELDS_READ, ids=lambda x: str(x))
def test_field_exists_in_schema(service, schema, prop):
    schemas = _schemas(service)
    assert schema in schemas, f"{service}: schema {schema} is gone from the API document"
    props = (schemas[schema] or {}).get("properties") or {}
    assert prop in props, f"{service}: {schema}.{prop} is gone from the API document"


@pytest.mark.parametrize("service,schema,prop", FIELDS_READ, ids=lambda x: str(x))
def test_deprecation_state_is_acknowledged(service, schema, prop):
    p = (_schemas(service)[schema].get("properties") or {})[prop] or {}
    key = (service, schema, prop)
    if _is_deprecated(p):
        assert key in KNOWN_DEPRECATED, (
            f"{service}: {schema}.{prop} is newly deprecated upstream "
            f"({p.get('description')!r}); add it to KNOWN_DEPRECATED with a tracking issue"
        )
    else:
        assert key not in KNOWN_DEPRECATED, (
            f"{service}: {schema}.{prop} is no longer deprecated; retire its "
            f"KNOWN_DEPRECATED entry ({KNOWN_DEPRECATED.get(key)})"
        )


def test_known_deprecated_entries_are_all_read():
    extra = set(KNOWN_DEPRECATED) - set(FIELDS_READ)
    assert not extra, f"allowlisted but not in FIELDS_READ: {sorted(extra)}"
