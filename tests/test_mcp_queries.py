"""Unit tests for mcp_server.queries against a mini fixture DB.

Builds a two-session fixture data tree (reusing the Task 7 build pipeline and
schema types), including a documents index + extracted markdown + a changelog,
then calls each query function directly and asserts shapes, defaults, and edge
cases.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from pipeline.db.build import build
from pipeline.normalize.schema import (
    CanonicalAction,
    CanonicalBallot,
    CanonicalBill,
    CanonicalCommittee,
    CanonicalCommitteeMember,
    CanonicalHearing,
    CanonicalLegislator,
    CanonicalStaffMember,
    CanonicalVote,
)
from pipeline.normalize.serialize import serialize_model, serialize_models

from mcp_server import queries as q


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _live_bill(
    number: int,
    *,
    subjects=None,
    title="An act",
    sponsor_id=1,
    drafter_staff_id=None,
    fiscal_analyst_staff_id=None,
    carrier_id=None,
    requester_type=None,
    requester_id=None,
):
    return CanonicalBill(
        drafter_staff_id=drafter_staff_id,
        fiscal_analyst_staff_id=fiscal_analyst_staff_id,
        carrier_id=carrier_id,
        requester_type=requester_type,
        requester_id=requester_id,
        key=f"HB {number}",
        bill_type="HB",
        bill_number=number,
        session_ordinal=20251,
        api_bill_id=700 + number,
        lc_identifier=f"LC{number:04d}",
        title=title,
        sponsor_id=sponsor_id,
        subjects=subjects or [],
        actions=[
            CanonicalAction(
                id=number * 10 + 1,
                date="2025-01-05T00:00:00",
                description="(H) Introduced",
                code="1",
                chamber="HOUSE",
                progress_category="In First House--Introduced",
            ),
            CanonicalAction(
                id=number * 10 + 2,
                date="2025-02-10T00:00:00",
                description="(H) Third Reading Passed",
                code="90",
                chamber="HOUSE",
            ),
        ],
    )


@pytest.fixture(scope="module")
def data_root(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("mcpdata") / "data"

    # --- live session 20251 --------------------------------------------
    r251 = root / "raw" / "20251"
    hb1 = _live_bill(
        1,
        subjects=["marijuana regulation"],
        title="Marijuana study",
        drafter_staff_id=58,
        fiscal_analyst_staff_id=1301,
        carrier_id=2,
        # A committee requester whose id collides with a staff id on purpose:
        # requester ids must never be joined to staff (#71).
        requester_type="NON_STANDING_COMMITTEE",
        requester_id=40,
    )
    # Drafter id absent from the staff table: must still report the id.
    hb2 = _live_bill(
        2, title="General Appropriations Act", sponsor_id=2, drafter_staff_id=9999
    )
    _write(r251 / "bills" / "HB-1.json", serialize_model(hb1))
    _write(r251 / "bills" / "HB-2.json", serialize_model(hb2))

    vote = CanonicalVote(
        id=5001,
        bill_key="HB 1",
        session_ordinal=20251,
        motion="Third Reading",
        date="2025-02-10T09:00:00",
        chamber="HOUSE",
        bill_status_id=12,
        source="floor",
        ballots=[
            CanonicalBallot(legislator_id=1, vote="YES"),
            CanonicalBallot(legislator_id=2, vote="NO"),
        ],
    )
    _write(r251 / "votes" / "HB-1.json", serialize_models([vote]))

    hearing = CanonicalHearing(
        id=9001,
        bill_key="HB 1",
        session_ordinal=20251,
        committee_id=40,
        committee_name="Appropriations",
        date="2025-01-20T08:00:00",
        location="Room 152",
    )
    _write(r251 / "hearings" / "HB-1.json", serialize_models([hearing]))

    legislators = [
        CanonicalLegislator(
            id=1, first_name="Jane", last_name="Doe", display_name="Jane Doe",
            party="R", chamber="HOUSE", district="HD 1",
        ),
        CanonicalLegislator(
            id=2, first_name="José", last_name="O'Brien",
            display_name="José O'Brien", party="D", chamber="HOUSE",
            district="HD 2",
        ),
    ]
    _write(r251 / "legislators.json", serialize_models(legislators))

    # Staff (#71): 127 and 1301 are the same person re-registered; 40 is a
    # staff member whose id equals HB 1's committee requester id.
    staff = [
        CanonicalStaffMember(
            id=40, display_name="Todd Everts", first_name="Todd",
            last_name="Everts", title="Legal Services Director",
        ),
        CanonicalStaffMember(
            id=58, display_name="Julie Johnson", first_name="Julie",
            last_name="Johnson", title="Legislative Attorney",
        ),
        CanonicalStaffMember(
            id=127, display_name="Jameson Walker", first_name="Jameson",
            last_name="Walker", title="Fiscal Analyst",
        ),
        CanonicalStaffMember(
            id=1301, display_name="Jameson Walker", first_name="Jameson",
            last_name="Walker", title="Fiscal Analyst",
        ),
    ]
    _write(r251 / "staff.json", serialize_models(staff))

    committees = [
        CanonicalCommittee(
            id=40, name="Appropriations", chamber="HOUSE",
            committee_type="standing",
            members=[
                CanonicalCommitteeMember(legislator_id=1, role="Chair"),
                CanonicalCommitteeMember(legislator_id=2, role="Member"),
            ],
        )
    ]
    _write(r251 / "committees.json", serialize_models(committees))

    # --- documents index + extracted text for HB 1 ---------------------
    # Three bill_text versions (ascending api_document_id -> latest is v3),
    # one large enough to exercise pagination, plus a text-less fiscal note.
    big_text = "The quick brown elk jumped. " * 1000  # ~28000 chars
    _write(root / "text/20251/HB-1/bill_text/v1.md", "Introduced version. marijuana.")
    _write(root / "text/20251/HB-1/bill_text/v2.md", "Amended version. elk herds.")
    _write(root / "text/20251/HB-1/bill_text/v3.md", big_text)

    docs = [
        {
            "bill_key": "HB 1", "doc_type": "bill_text", "version_label": "1",
            "api_document_id": 100, "file_name": "v1.pdf", "md5": "a",
            "text_path": "text/20251/HB-1/bill_text/v1.md",
            "extracted_at": "2026-07-05T00:00:00+00:00",
        },
        {
            "bill_key": "HB 1", "doc_type": "bill_text", "version_label": "2",
            "api_document_id": 200, "file_name": "v2.pdf", "md5": "b",
            "text_path": "text/20251/HB-1/bill_text/v2.md",
            "extracted_at": "2026-07-05T00:00:00+00:00",
        },
        {
            "bill_key": "HB 1", "doc_type": "bill_text", "version_label": "3",
            "api_document_id": 300, "file_name": "v3.pdf", "md5": "c",
            "text_path": "text/20251/HB-1/bill_text/v3.md",
            "extracted_at": "2026-07-05T00:00:00+00:00",
        },
        {
            "bill_key": "HB 1", "doc_type": "fiscal_note", "version_label": "fn1",
            "api_document_id": 400, "file_name": "fn1.pdf", "md5": "d",
            "text_path": None,  # image scan -> no extracted text
            "extracted_at": "2026-07-05T00:00:00+00:00",
            "extraction": "suspect",
        },
        {
            "bill_key": "HB 1", "doc_type": "amendment", "version_label": "am1",
            "api_document_id": 450, "file_name": "am1.pdf", "md5": None,
            "text_path": None,  # upstream serves a 0-byte file
            "extracted_at": "2026-07-05T00:00:00+00:00",
            "extraction": "failed",
        },
        # HB 2 mirrors the real corpus shape: an introduced "1", the enrolled
        # "X", and a re-slug "0" that carries the HIGHEST api_document_id. The
        # default must select enrolled "X", NOT the max-doc-id "0".
        {
            "bill_key": "HB 2", "doc_type": "bill_text", "version_label": "1",
            "api_document_id": 500, "file_name": "hb2-intro.pdf", "md5": "e",
            "text_path": "text/20251/HB-2/bill_text/intro.md",
            "extracted_at": "2026-07-05T00:00:00+00:00",
        },
        {
            "bill_key": "HB 2", "doc_type": "bill_text", "version_label": "X",
            "api_document_id": 700, "file_name": "hb2-enrolled.pdf", "md5": "f",
            "text_path": "text/20251/HB-2/bill_text/enrolled.md",
            "extracted_at": "2026-07-05T00:00:00+00:00",
        },
        {
            "bill_key": "HB 2", "doc_type": "bill_text", "version_label": "0",
            "api_document_id": 900, "file_name": "hb2-reslug.pdf", "md5": "g",
            "text_path": "text/20251/HB-2/bill_text/reslug.md",
            "extracted_at": "2026-07-05T00:00:00+00:00",
        },
    ]
    _write(
        root / "text/20251/HB-2/bill_text/intro.md", "HB2 introduced text."
    )
    _write(
        root / "text/20251/HB-2/bill_text/enrolled.md",
        "HB2 ENROLLED general appropriations act. " * 50,
    )
    _write(
        root / "text/20251/HB-2/bill_text/reslug.md", "HB2 reslug duplicate."
    )
    _write(r251 / "documents-index.json", json.dumps(docs))

    # --- changelog -----------------------------------------------------
    changelog = [
        {"ts": "2026-07-05T10:00:00+00:00", "session_ordinal": 20251,
         "bill_key": "HB 1", "change_type": "bill_introduced",
         "summary": "HB 1 introduced", "detail": {}},
        {"ts": "2026-07-06T10:00:00+00:00", "session_ordinal": 20251,
         "bill_key": "HB 2", "change_type": "vote_recorded",
         "summary": "vote on HB 2", "detail": {"vote_id": "5001"}},
    ]
    _write(
        root / "changelog" / "20251.jsonl",
        "\n".join(json.dumps(c) for c in changelog) + "\n",
    )

    # --- archive session 20231 (bills only) ----------------------------
    r231 = root / "raw" / "20231"
    archive_bill = CanonicalBill(
        key="HB 5", bill_type="HB", bill_number=5, session_ordinal=20231,
        api_bill_id="LC0005", lc_identifier="LC0005", title="Archive act",
        sponsor_id=99, drafter_staff_id=14261,
        actions=[
            CanonicalAction(
                id="1@2022#0", date="2023-01-05T00:00:00",
                description="(H) Introduced", code="1",
                progress_category="In First House--Introduced",
                vote_yes=60, vote_no=40,
            )
        ],
    )
    _write(r231 / "bills" / "HB-5.json", serialize_model(archive_bill))
    _write(
        r231 / "staff.json",
        serialize_models([
            CanonicalStaffMember(
                id=14261, display_name="Joe Kolman", first_name="Joe",
                last_name="Kolman",
            )
        ]),
    )

    sessions = {
        "20251": {
            "name": "2025 Regular Session", "plane": "live",
            "coverage": ["bills", "actions", "votes", "ballots", "hearings"],
            "last_scraped": "2026-07-05T00:00:00+00:00", "bill_count": 2,
        },
        "20231": {
            "name": "68th Regular Session", "plane": "archive",
            "coverage": ["bills", "actions"],
            "last_scraped": "2026-07-05T00:00:00+00:00", "bill_count": 1,
        },
    }
    _write(root / "sessions.json", json.dumps(sessions, indent=2) + "\n")

    build(root / "db" / "mt.db", root)
    return root


@pytest.fixture
def conn(data_root) -> sqlite3.Connection:
    c = sqlite3.connect(str(data_root / "db" / "mt.db"))
    c.row_factory = sqlite3.Row
    yield c
    c.close()


# --- helpers ------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("HB 2", "HB 2"),
        ("hb2", "HB 2"),
        ("HB-2", "HB 2"),
        ("  hb  2 ", "HB 2"),
        ("sb100", "SB 100"),
        ("HJ 5", "HJ 5"),
    ],
)
def test_normalize_bill_key(raw, expected):
    assert q.normalize_bill_key(raw) == expected


def test_resolve_session_default_is_newest_session_with_bills(conn):
    assert q.resolve_session(conn, None) == 20251
    # A newer session provisioned upstream but not yet convened is recorded
    # with bill_count 0 for months (2027 from September 2026); unqualified
    # questions must keep answering from the newest session that has bills.
    conn.execute(
        "INSERT INTO sessions (ordinal, name, plane, coverage, bill_count)"
        " VALUES (20271, '2027', 'live', '[]', 0)"
    )
    assert q.resolve_session(conn, None) == 20251
    # ...and move to it on their own once bills are introduced.
    conn.execute("UPDATE sessions SET bill_count = 1 WHERE ordinal = 20271")
    assert q.resolve_session(conn, None) == 20271
    # With no bills anywhere, the highest ordinal present is still an answer.
    conn.execute("UPDATE sessions SET bill_count = 0")
    assert q.resolve_session(conn, None) == 20271
    conn.rollback()


def test_resolve_session_explicit(conn):
    assert q.resolve_session(conn, "20231") == 20231
    assert q.resolve_session(conn, 20231) == 20231
    assert q.resolve_session(conn, " 20231 ") == 20231


def test_resolve_session_rejects_unknown_ordinals(conn):
    """A typo or a nonexistent year used to return int(session) unchecked and
    every tool then answered with an empty list that looked like 'no bills'."""
    for bogus in (20272, "99999", 0, -1):
        with pytest.raises(q.UnknownSessionError) as ei:
            q.resolve_session(conn, bogus)
        msg = str(ei.value)
        assert f"unknown session {bogus!r}" in msg
        # The message lists the catalog so a client can self-correct.
        assert "20251" in msg and "20231" in msg
    with pytest.raises(q.UnknownSessionError) as ei:
        q.resolve_session(conn, "twenty")
    assert "unknown session 'twenty'" in str(ei.value)
    # UnknownSessionError is a QueryError is a ValueError: callers that catch
    # the broad class (the server) and the narrow one both work.
    assert issubclass(q.UnknownSessionError, q.QueryError)
    assert issubclass(q.QueryError, ValueError)


def test_resolve_session_names_the_session_id_trap():
    """Passing the api.legmt.gov session_id (2, 3) instead of the ordinal is
    the likeliest client mistake; the error says which ordinal that id is."""
    c = _mem_db()
    _seed_session(c, 20251)  # session_id 2
    c.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
        (20271, 3, "2027", "live", "[]", "2026-10-18T00:00:00+00:00", 0),
    )
    c.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
        (20231, None, "2023", "archive", "[]", "2026-07-05T00:00:00+00:00", 5),
    )
    with pytest.raises(q.UnknownSessionError) as ei:
        q.resolve_session(c, 3)
    assert "3 is the api.legmt.gov session_id of ordinal 20271" in str(ei.value)
    with pytest.raises(q.UnknownSessionError) as ei:
        q.resolve_session(c, "2")
    assert "session_id of ordinal 20251" in str(ei.value)
    # An unknown value that matches no session_id gets the plain message, and
    # the archive row's NULL session_id never matches anything.
    with pytest.raises(q.UnknownSessionError) as ei:
        q.resolve_session(c, 7)
    assert "session_id" not in str(ei.value)
    assert "20271, 20251, 20231" in str(ei.value)


def test_unknown_session_reaches_every_tool(conn):
    """Each tool that takes ``session`` goes through the resolver, so the same
    error surfaces whichever tool the client called with the bad value."""
    calls = [
        lambda: q.search_bills(conn, session=3),
        lambda: q.get_bill(conn, "HB 1", session=3),
        lambda: q.get_bill_actions(conn, "HB 1", session=3),
        lambda: q.get_vote(conn, "HB 1", session=3),
        lambda: q.search_bill_text(conn, "elk", session=3),
        lambda: q.get_legislator(conn, "HD 1", session=3),
        lambda: q.get_committee(conn, "Appropriations", session=3),
        lambda: q.whats_new(conn, "2020-01-01", session=3),
    ]
    for call in calls:
        with pytest.raises(q.UnknownSessionError):
            call()
    # whats_new without a session still spans every session (no default applied).
    assert isinstance(q.whats_new(conn, "2020-01-01"), list)


def test_session_note_explains_an_empty_session(conn):
    assert q.session_note(conn, 20251, what="bills") is None
    assert q.session_note(conn, 20251, what="documents") is None
    # The archive fixture session has bills but no extracted documents.
    assert q.session_note(conn, 20231, what="bills") is None
    assert "no extracted documents" in q.session_note(conn, 20231, what="documents")
    conn.execute(
        "INSERT INTO sessions (ordinal, name, plane, coverage, bill_count)"
        " VALUES (20271, '2027', 'live', '[]', 0)"
    )
    note = q.session_note(conn, 20271, what="bills")
    assert note and "20271" in note and "no bills yet" in note
    conn.rollback()
    with pytest.raises(ValueError):
        q.session_note(conn, 20251, what="hearings")


# --- tool 1: list_sessions ---------------------------------------------


def test_list_sessions(conn):
    out = q.list_sessions(conn)
    assert isinstance(out, list)
    ordinals = {s["ordinal"] for s in out}
    assert ordinals == {20251, 20231}
    live = next(s for s in out if s["ordinal"] == 20251)
    assert live["plane"] == "live"
    assert isinstance(live["coverage"], list) and "votes" in live["coverage"]
    assert live["bill_count"] == 2


# --- tool 2: search_bills ----------------------------------------------


def test_search_bills_fts(conn):
    out = q.search_bills(conn, query="marijuana")
    keys = {b["bill_key"] for b in out}
    assert "HB 1" in keys
    b = next(b for b in out if b["bill_key"] == "HB 1")
    assert b["sponsor"]["name"] == "Jane Doe"
    assert b["sponsor"]["party"] == "R"
    assert isinstance(b["progress"], list)
    assert isinstance(b["subjects"], list)


def test_search_bills_no_query_scan(conn):
    out = q.search_bills(conn, session=20251)
    keys = {b["bill_key"] for b in out}
    assert keys == {"HB 1", "HB 2"}


def test_search_bills_sponsor_filter(conn):
    out = q.search_bills(conn, sponsor="Doe", session=20251)
    assert {b["bill_key"] for b in out} == {"HB 1"}


def test_search_bills_limit(conn):
    out = q.search_bills(conn, session=20251, limit=1)
    assert len(out) == 1


def test_search_bills_fts_injection_safe(conn):
    # Must not raise an FTS syntax error nor an SQL error.
    out = q.search_bills(conn, query='elk); DROP TABLE bills;--')
    assert isinstance(out, list)


# --- tool 3: get_bill --------------------------------------------------


def test_get_bill(conn):
    out = q.get_bill(conn, "hb1", session=20251)
    assert out["bill_key"] == "HB 1"
    assert out["sponsor"]["name"] == "Jane Doe"
    assert isinstance(out["progress"], list)
    assert isinstance(out["subjects"], list)
    assert any(h["committee_name"] == "Appropriations" for h in out["hearings"])
    assert out["counts"]["votes"] == 1
    assert out["counts"]["actions"] == 2
    # document inventory
    dtypes = {d["doc_type"] for d in out["documents"]}
    assert "bill_text" in dtypes and "fiscal_note" in dtypes
    assert out["latest_action"] is not None


def test_get_bill_people_blocks(conn):
    """#71: drafter / fiscal analyst / carrier / requester on get_bill."""
    out = q.get_bill(conn, "HB 1", session=20251)
    assert out["drafter"] == {
        "id": 58, "name": "Julie Johnson", "title": "Legislative Attorney"
    }
    assert out["fiscal_analyst"] == {
        "id": 1301, "name": "Jameson Walker", "title": "Fiscal Analyst"
    }
    # carrier is shaped exactly like sponsor.
    assert out["carrier"] == {
        "id": 2, "name": "José O'Brien", "party": "D", "district": "HD 2"
    }
    assert set(out["carrier"]) == set(out["sponsor"])
    # requester is typed, and NOT resolved to staff 40 (Todd Everts).
    # No requesters.json in this fixture: the id stays unresolved -- and is
    # never resolved through the staff member who shares id 40.
    assert out["requester"] == {
        "type": "NON_STANDING_COMMITTEE", "id": 40,
        "name": None, "party": None, "district": None,
    }
    assert "Everts" not in json.dumps(out)


def test_get_bill_people_absent_are_none(conn):
    out = q.get_bill(conn, "HB 2", session=20251)
    assert out["carrier"] is None
    assert out["fiscal_analyst"] is None
    assert out["requester"] is None


def test_get_bill_unresolved_drafter_keeps_id(conn):
    """A staff id missing from the staff table: same contract as an
    unresolved sponsor -- the id survives, name/title are None."""
    out = q.get_bill(conn, "HB 2", session=20251)
    assert out["drafter"] == {"id": 9999, "name": None, "title": None}


def test_get_bill_archive_drafter_has_no_title(conn):
    out = q.get_bill(conn, "HB 5", session=20231)
    assert out["drafter"] == {"id": 14261, "name": "Joe Kolman", "title": None}
    assert out["carrier"] is None and out["fiscal_analyst"] is None


def test_search_bills_drafter_filter(conn):
    out = q.search_bills(conn, drafter="johnson", session=20251)
    assert [b["bill_key"] for b in out] == ["HB 1"]
    assert out[0]["drafter"]["name"] == "Julie Johnson"
    assert out[0]["carrier"]["name"] == "José O'Brien"
    assert q.search_bills(conn, drafter="Kolman", session=20231)[0]["bill_key"] == "HB 5"
    # Fiscal analysts are not drafters.
    assert q.search_bills(conn, drafter="Walker", session=20251) == []
    assert q.search_bills(conn, drafter="Nobody", session=20251) == []


@pytest.mark.parametrize("pattern", ["%", "_", "\\"])
def test_search_bills_drafter_wildcards_are_literal(conn, pattern):
    assert q.search_bills(conn, drafter=pattern, session=20251) == []


def test_search_bills_drafter_combines_with_query(conn):
    assert [
        b["bill_key"]
        for b in q.search_bills(conn, query="marijuana", drafter="Julie", session=20251)
    ] == ["HB 1"]
    assert q.search_bills(conn, query="appropriations", drafter="Julie", session=20251) == []


def test_get_bill_unknown_returns_error(conn):
    out = q.get_bill(conn, "HB 999", session=20251)
    assert "error" in out


# --- tool 4: get_bill_actions ------------------------------------------


def test_get_bill_actions_chronological(conn):
    out = q.get_bill_actions(conn, "HB 1", session=20251)
    assert [a["seq"] for a in out] == sorted(a["seq"] for a in out)
    assert all("description" in a for a in out)
    assert all(isinstance(a["flags"], (list, dict, type(None))) for a in out)
    assert all("result" in a and "stage" in a for a in out)


def test_get_bill_actions_linked_vote(conn):
    # HB 1 has a floor vote whose bill_status_id links back to an action.
    out = q.get_bill_actions(conn, "HB 1", session=20251)
    assert isinstance(out, list)


def test_get_bill_actions_major_only(conn):
    allo = q.get_bill_actions(conn, "HB 1", session=20251, major_only=False)
    major = q.get_bill_actions(conn, "HB 1", session=20251, major_only=True)
    assert len(major) <= len(allo)


# --- tool 5: get_vote --------------------------------------------------


def test_get_vote_list(conn):
    out = q.get_vote(conn, "HB 1", session=20251)
    assert isinstance(out["votes"], list)
    assert out["votes"][0]["yes"] == 1
    assert out["votes"][0]["no"] == 1


def test_get_vote_with_ballots(conn):
    votes = q.get_vote(conn, "HB 1", session=20251)["votes"]
    vid = votes[0]["vote_id"]
    out = q.get_vote(conn, "HB 1", session=20251, vote_id=vid)
    assert "ballots" in out
    grouped = out["ballots"]
    names = {b["name"] for group in grouped.values() for b in group}
    assert "Jane Doe" in names
    assert grouped["yes"][0]["party"] == "R"


# --- tool 6: get_bill_text ---------------------------------------------


def test_get_bill_text_default_latest(conn, data_root):
    out = q.get_bill_text(conn, data_root, "HB 1", session=20251)
    # latest bill_text = highest api_document_id = version_label "3"
    assert out["version_label"] == "3"
    assert out["total_chars"] > 20000
    assert len(out["text"]) <= 20000  # default limit
    assert set(out["available_versions"]) >= {"1", "2", "3"}


def test_get_bill_text_matches_its_citation_while_the_checkout_is_ahead(conn, data_root):
    """A refresh pulls the checkout minutes before it installs the matching
    DB. On 2026-12-27 HB 200 came back with its new text under the old md5."""
    path = data_root / "text/20251/HB-1/bill_text/v1.md"
    old = path.read_text()
    try:
        path.write_text("A different bill.")
        ahead = q.get_bill_text(conn, data_root, "HB 1", session=20251, version="1")
        path.unlink()
        gone = q.get_bill_text(conn, data_root, "HB 1", session=20251, version="1")
    finally:
        path.write_text(old)
    assert ahead["text"] == gone["text"] == old


def test_get_bill_text_default_prefers_enrolled(conn, data_root):
    """HB 2 (pinned): default must be enrolled 'X', not the max-doc-id '0'."""
    out = q.get_bill_text(conn, data_root, "HB 2", session=20251)
    assert out["version_label"] == "X"
    assert "ENROLLED" in out["text"]
    assert set(out["available_versions"]) == {"1", "X", "0"}


def test_doc_default_rank_enrolled_markers():
    """"X" (modern), "EN" (pre-2023 .en/_en), and "Enrolled" (stage word) all
    rank as enrolled; near-misses like "HB0002_X-pre_veto" do not."""

    def rank(label, doc_id="1"):
        return q._doc_default_rank({"version_label": label, "api_document_id": doc_id})

    for label in ("X", "EN", "en", "Enrolled"):
        assert rank(label)[0] == 2, label
    for label in ("HB0002_X-pre_veto", "6", "HB0002", None):
        assert rank(label)[0] == 0, label
    # enrolled beats any numeric version regardless of doc id
    assert rank("EN", "5") > rank("6", "999")


def test_doc_default_rank_ap_between_enrolled_and_numeric():
    """"AP" (approved-by-governor, .ap/_ap) outranks numbered drafts but loses
    to enrolled — 20151 HB 2 ships only HB0002_ap, so without this tier its
    default text would be draft "7"."""

    def rank(label, doc_id="1"):
        return q._doc_default_rank({"version_label": label, "api_document_id": doc_id})

    assert rank("AP")[0] == 1
    assert rank("ap")[0] == 1
    assert rank("AP", "5") > rank("7", "999")
    assert rank("X", "5") > rank("AP", "999")
    assert rank("EN", "5") > rank("AP", "999")


def test_get_bill_text_explicit_version_still_works(conn, data_root):
    """An explicit version arg overrides the enrolled-preferring default."""
    out = q.get_bill_text(conn, data_root, "HB 2", session=20251, version="0")
    assert out["version_label"] == "0"
    assert "reslug" in out["text"]


def test_get_bill_text_pagination(conn, data_root):
    first = q.get_bill_text(conn, data_root, "HB 1", session=20251, limit=100)
    assert len(first["text"]) == 100
    assert first["offset"] == 0
    second = q.get_bill_text(
        conn, data_root, "HB 1", session=20251, offset=100, limit=100
    )
    assert second["offset"] == 100
    assert second["text"] != first["text"]


def test_get_bill_text_offset_past_end(conn, data_root):
    out = q.get_bill_text(
        conn, data_root, "HB 1", session=20251, offset=10_000_000, limit=100
    )
    assert out["text"] == ""


def test_get_bill_text_specific_version(conn, data_root):
    out = q.get_bill_text(conn, data_root, "HB 1", session=20251, version="1")
    assert out["version_label"] == "1"
    assert "marijuana" in out["text"]


def test_get_bill_text_textless_doctype_explained(conn, data_root):
    out = q.get_bill_text(
        conn, data_root, "HB 1", session=20251, doc_type="fiscal_note"
    )
    # fiscal notes are indexed but text-less; must explain, not crash.
    assert out.get("text", "") == ""
    assert "note" in out or "error" in out


def test_get_bill_text_suspect_known_unknown_fields(conn, data_root, monkeypatch):
    monkeypatch.setattr(
        q, "_resolve_pdf_url", lambda doc_id, **_: f"https://docs.example/{doc_id}"
    )
    out = q.get_bill_text(
        conn, data_root, "HB 1", session=20251, doc_type="fiscal_note"
    )
    assert out["extraction"] == "suspect"
    assert out["api_document_id"] == "400"
    assert out["file_name"] == "fn1.pdf"
    assert out["pdf_url"] == "https://docs.example/400"
    assert "image scan" in out["note"]
    assert "pdf_url" in out["note"]  # points the reader at the link


def test_get_bill_text_failed_known_unknown_fields(conn, data_root, monkeypatch):
    monkeypatch.setattr(
        q, "_resolve_pdf_url", lambda doc_id, **_: f"https://docs.example/{doc_id}"
    )
    out = q.get_bill_text(
        conn, data_root, "HB 1", session=20251, doc_type="amendment"
    )
    assert out["extraction"] == "failed"
    assert out["pdf_url"] == "https://docs.example/450"
    assert "could not be downloaded" in out["note"]


def test_get_bill_text_textless_link_resolution_failure(conn, data_root, monkeypatch):
    monkeypatch.setattr(q, "_resolve_pdf_url", lambda doc_id, **_: None)
    out = q.get_bill_text(
        conn, data_root, "HB 1", session=20251, doc_type="fiscal_note"
    )
    assert out["pdf_url"] is None
    # Fallback note still gives the reader something actionable.
    assert "400" in out["note"]


def test_resolve_pdf_url_disabled_by_env(monkeypatch):
    monkeypatch.setenv("MT_LEG_DISABLE_PDF_LINKS", "1")
    assert q._resolve_pdf_url("400") is None


def _docs_service(monkeypatch, *, listing, short_status=401):
    """Stand in for httpx in _resolve_pdf_url; returns the calls made."""
    import httpx

    calls: list[tuple[str, str, dict]] = []

    def _get(url, params=None, timeout=None):
        calls.append(("GET", url, dict(params)))
        if isinstance(listing, int):
            return httpx.Response(listing, request=httpx.Request("GET", url))
        return httpx.Response(200, json=listing, request=httpx.Request("GET", url))

    def _post(url, params=None, timeout=None):
        calls.append(("POST", url, dict(params)))
        return httpx.Response(
            short_status,
            text="https://docs.example/short",
            request=httpx.Request("POST", url),
        )

    monkeypatch.delenv("MT_LEG_DISABLE_PDF_LINKS", raising=False)
    monkeypatch.setattr(httpx, "get", _get)
    monkeypatch.setattr(httpx, "post", _post)
    return calls


def _listed(doc_id, link):
    return {"id": doc_id, "attributes": [{"name": "DocumentLink", "stringValue": link}]}


def test_resolve_pdf_url_reads_the_listing_link(monkeypatch):
    calls = _docs_service(
        monkeypatch,
        listing=[
            _listed(399, "https://docs.example/t?x=399"),
            _listed(400, "https://docs.example/t?x=400"),
        ],
    )
    url = q._resolve_pdf_url(
        "400", session_ordinal=20251, bill_key="HB 1", doc_type="fiscal_note"
    )
    assert url == "https://docs.example/t?x=400"
    # One listing GET, and shortPdfUrl (401 since 2026-12-16) never asked.
    assert calls == [
        (
            "GET",
            "https://api.legmt.gov/docs/v1/documents/getBillFiscalNotes",
            {
                "legislatureOrdinal": 69, "sessionOrdinal": 20251,
                "billType": "HB", "billNumber": 1,
            },
        )
    ]


def test_resolve_pdf_url_is_none_when_both_routes_fail(monkeypatch):
    calls = _docs_service(monkeypatch, listing=500)
    url = q._resolve_pdf_url(
        "400", session_ordinal=20251, bill_key="HB 1", doc_type="bill_text"
    )
    assert url is None
    assert [c[0] for c in calls] == ["GET", "POST"]


def test_resolve_pdf_url_falls_back_when_the_listing_lacks_the_document(monkeypatch):
    _docs_service(monkeypatch, listing=[], short_status=200)
    url = q._resolve_pdf_url(
        "400", session_ordinal=20251, bill_key="HB 1", doc_type="veto_letter"
    )
    assert url == "https://docs.example/short"


def test_legislature_ordinal_calendar_rule_agrees_with_session_json():
    from pipeline.config import load_session_config

    for ordinal, entry in load_session_config()["sessions"].items():
        assert (int(ordinal) // 10 - 1887) // 2 == entry["legislatureOrdinal"], ordinal
    assert q._legislature_ordinal(20271) == 70


def test_get_bill_text_citation_block(conn, data_root, monkeypatch):
    monkeypatch.setattr(
        q, "_resolve_pdf_url", lambda doc_id, **_: f"https://docs.example/{doc_id}"
    )
    out = q.get_bill_text(conn, data_root, "HB 2", session=20251)
    c = out["citation"]
    assert "HB 2" in c["cite"] and "enrolled" in c["cite"]
    assert "700" in c["cite"]  # the docs-service document id
    assert c["api_document_id"] == "700"
    assert c["file_name"] == "hb2-enrolled.pdf"
    assert c["source_md5"] == "f"
    assert c["pdf_url"] == "https://docs.example/700"
    loc = c["text_location"]
    assert loc["offset"] == 0
    assert loc["returned_chars"] == len(out["text"])
    assert loc["total_chars"] == out["total_chars"]
    assert c["provenance"]["extracted_at"] == "2026-07-05T00:00:00+00:00"
    # fixture root has no text-packs manifest -> no pack sha claimed
    assert "text_pack_sha256" not in c["provenance"]


def test_get_bill_text_citation_offset_reflected(conn, data_root):
    out = q.get_bill_text(conn, data_root, "HB 2", session=20251, offset=100)
    assert out["citation"]["text_location"]["offset"] == 100


def test_get_bill_text_textless_also_carries_citation(conn, data_root):
    out = q.get_bill_text(
        conn, data_root, "HB 1", session=20251, doc_type="fiscal_note"
    )
    c = out["citation"]
    assert c["api_document_id"] == "400"
    assert c["text_location"]["total_chars"] == 0


def test_citation_includes_pack_sha_when_session_is_packed(
    conn, data_root, tmp_path
):
    import json as _json

    manifest = {
        "release_tag": "text-packs",
        "packs": {"20251": {"asset": "text-20251.tar.xz", "sha256": "ab" * 32,
                            "bytes": 1, "files": 1}},
    }
    (Path(data_root) / "text-packs.json").write_text(_json.dumps(manifest))
    out = q.get_bill_text(conn, data_root, "HB 2", session=20251)
    assert out["citation"]["provenance"]["text_pack_sha256"] == "ab" * 32


def test_search_hits_carry_citation_anchor(conn):
    hits = q.search_bill_text(conn, "ENROLLED", 20251, 5)
    assert hits, "expected at least one hit"
    hit = next(h for h in hits if h["bill_key"] == "HB 2")
    assert hit["api_document_id"] == "700"
    assert hit["file_name"] == "hb2-enrolled.pdf"


def test_unsearchable_docs_counts_and_matched_bills(conn):
    out = q.unsearchable_docs(conn, 20251)
    assert out["count"] == 2
    assert out["by_status"] == {"suspect": 1, "failed": 1}
    assert "for_matched_bills" not in out

    matched = q.unsearchable_docs(conn, 20251, {"HB 1"})
    docs = matched["for_matched_bills"]
    assert {(d["doc_type"], d["extraction"]) for d in docs} == {
        ("fiscal_note", "suspect"),
        ("amendment", "failed"),
    }
    assert q.unsearchable_docs(conn, 20251, {"HB 2"})["for_matched_bills"] == []


def test_get_bill_text_unknown_bill(conn, data_root):
    # A bill the session lacks is a BillNotFound (the server renders it as the
    # in-band error every bill tool shares); a real bill with no documents of
    # the requested type keeps the more specific in-band message.
    with pytest.raises(q.BillNotFound):
        q.get_bill_text(conn, data_root, "HB 999", session=20251)
    out = q.get_bill_text(conn, data_root, "HB 2", session=20251, doc_type="veto_letter")
    assert out == {"error": "no 'veto_letter' documents for HB 2 in session 20251"}


# --- tool 7: search_bill_text ------------------------------------------


def test_search_bill_text(conn):
    out = q.search_bill_text(conn, "elk")
    assert isinstance(out, list)
    assert out
    assert all("snippet" in r for r in out)
    assert all(r["bill_key"] == "HB 1" for r in out)


def test_search_bill_text_injection_safe(conn):
    out = q.search_bill_text(conn, 'elk); DROP--')
    assert isinstance(out, list)


# --- bounding the text search (issue #14) -----------------------------------


def _ranked_reference(conn, phrase: str, ordinal: int) -> list[tuple]:
    """The search as it was before #14: bm25 order, session filter only."""
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT bill_key, version_label FROM bill_texts_fts"
            " WHERE bill_texts_fts MATCH ? AND session_ordinal = ?"
            " ORDER BY rank LIMIT 100",
            (phrase, ordinal),
        )
    ]


def test_an_ordinary_search_is_ranked_exactly_as_before(conn):
    """Pins the ranking: the bounds must not change what a normal query
    returns or its order."""
    for word in ("version", "hb2", "elk"):
        out = q.text_search(conn, word, 20251, 100)
        assert out["ranked"] is True
        got = [(r["bill_key"], r["version_label"]) for r in out["results"]]
        assert got == _ranked_reference(conn, f'"{word}"', 20251) and got


def test_a_search_over_the_ranking_budget_comes_back_unranked(conn, monkeypatch):
    """The 'the' case: past the budget the same matches come back in document
    order with ranked false, instead of scoring every match."""
    ranked = q.text_search(conn, "version", 20251, 100)
    monkeypatch.setattr(q, "FTS_RANK_BUDGET", 0)
    cheap = q.text_search(conn, "version", 20251, 100)
    assert cheap["ranked"] is False
    key = lambda r: (r["bill_key"], r["version_label"])  # noqa: E731
    assert sorted(map(key, cheap["results"])) == sorted(map(key, ranked["results"]))
    rowids = [
        conn.execute(
            "SELECT rowid FROM bill_texts_fts WHERE bill_key = ? AND version_label = ?"
            " AND session_ordinal = 20251",
            key(r),
        ).fetchone()[0]
        for r in cheap["results"]
    ]
    assert rowids == sorted(rowids)
    assert all("api_document_id" in r and "snippet" in r for r in cheap["results"])
    # search_bill_text is the same hits without the flag.
    assert q.search_bill_text(conn, "version", 20251, 100) == cheap["results"]


def test_ranking_work_is_capped_by_the_rarest_word_and_the_session(conn):
    q.text_search(conn, "elk")  # creates the vocabulary table
    assert q._ranking_work(conn, "zzzqqq", 10) == 0  # not indexed: matches nothing
    assert q._ranking_work(conn, "version zzzqqq", 10) == 0
    assert q._ranking_work(conn, "", 10) == 0
    common = q._ranking_work(conn, "version", None)
    assert common > 0
    assert q._ranking_work(conn, "version", 1) < common  # a one-document session
    # A rare word caps the documents that can match, whatever else is asked.
    assert q._ranking_work(conn, "version elk", None) <= 2 * q._ranking_work(conn, "elk", None) + common


def test_fts_tokens_follow_the_index_tokenizer():
    assert q._fts_tokens("Montaña's data-broker_act  DATA") == [
        "montana", "s", "data", "broker", "act",
    ]
    assert q._fts_tokens('elk); DROP--') == ["elk", "drop"]
    assert q._fts_tokens("") == [] and q._fts_tokens(None) == []


def test_the_search_is_confined_to_the_sessions_rows(conn, tmp_path):
    """The span comes from what the build recorded, and matches the rows."""
    lo, hi, count = conn.execute(
        "SELECT min(rowid), max(rowid), count(*) FROM bill_texts_fts WHERE session_ordinal = 20251"
    ).fetchone()
    assert q._text_rowid_span(conn, 20251) == (lo, hi) and hi - lo + 1 == count
    assert q._text_rowid_span(conn, 19991) is None  # no text rows at all

    # A DB built before the spans were recorded: no bound, same results, and
    # no scan to find one. On a copy: the fixture DB is shared.
    copy = tmp_path / "old.db"
    src = sqlite3.connect(conn.execute("PRAGMA database_list").fetchone()["file"])
    dst = sqlite3.connect(copy)
    src.backup(dst)
    src.close()
    dst.row_factory = sqlite3.Row
    dst.execute("DELETE FROM meta WHERE key LIKE 'text_rowids_%'")
    dst.execute(
        "INSERT INTO bill_texts_fts (bill_key, content, session_ordinal, doc_type, version_label)"
        " VALUES ('HB 9', 'other session elk', 20231, 'bill_text', 'x')"
    )
    dst.commit()
    assert q._text_rowid_span(dst, 20251) is None
    statements: list[str] = []
    dst.set_trace_callback(statements.append)
    found = [r["version_label"] for r in q.text_search(dst, "elk", 20251, 100)["results"]]
    dst.set_trace_callback(None)
    assert found == [r["version_label"] for r in q.text_search(conn, "elk", 20251, 100)["results"]]
    assert found and "x" not in found
    assert not any("min(rowid)" in s for s in statements)
    dst.close()


def test_text_search_works_where_temp_tables_are_forbidden(conn):
    """PRAGMA query_only: no frequency estimate, so it ranks as before."""
    ro = sqlite3.connect(conn.execute("PRAGMA database_list").fetchone()["file"])
    ro.row_factory = sqlite3.Row
    ro.execute("PRAGMA query_only = 1")
    out = q.text_search(ro, "elk", 20251)
    assert out["ranked"] is True and out["results"]
    ro.close()


def test_list_tools_distinguish_missing_bill_from_no_activity(conn):
    """get_bill_actions / get_vote / get_bill_text raise BillNotFound for a
    bill the session lacks, with the exact message get_bill returns in-band,
    so an empty list can only ever mean 'exists, nothing yet'."""
    expected = "bill 'HB 999' not found in session 20251"
    assert q.get_bill(conn, "HB 999", session=20251) == {"error": expected}
    for call in (
        lambda: q.get_bill_actions(conn, "HB 999", session=20251),
        lambda: q.get_vote(conn, "HB 999", session=20251),
        lambda: q.get_vote(conn, "HB 999", session=20251, vote_id="5001"),
        lambda: q.get_bill_text(conn, conn_data_root(conn), "HB 999", session=20251),
    ):
        with pytest.raises(q.BillNotFound) as ei:
            call()
        assert str(ei.value) == expected
    # The key is normalised before the lookup, like every other bill tool.
    with pytest.raises(q.BillNotFound) as ei:
        q.get_bill_actions(conn, "hb-999", session=20251)
    assert str(ei.value) == expected
    # HB 2 exists in the fixture with no votes: still an empty list, no error.
    assert q.get_vote(conn, "HB 2", session=20251)["votes"] == []
    assert isinstance(q.get_bill_actions(conn, "HB 2", session=20251), list)


def conn_data_root(conn: sqlite3.Connection) -> Path:
    """The fixture data root behind ``conn`` (the DB lives at data/db/mt.db)."""
    row = conn.execute("PRAGMA database_list").fetchone()
    return Path(row["file"]).parent.parent


# --- tool 8: get_legislator --------------------------------------------


def test_get_legislator_by_district(conn):
    out = q.get_legislator(conn, "HD 1", session=20251)
    assert out["profile"]["display_name"] == "Jane Doe"
    assert isinstance(out["committees"], list)
    assert any(b["bill_key"] == "HB 1" for b in out["sponsored_bills"])
    assert "voting_stats" in out


def test_get_legislator_carried_bills(conn):
    out = q.get_legislator(conn, "HD 2", session=20251)
    assert [b["bill_key"] for b in out["carried_bills"]] == ["HB 1"]
    assert [b["bill_key"] for b in out["sponsored_bills"]] == ["HB 2"]
    assert q.get_legislator(conn, "HD 1", session=20251)["carried_bills"] == []


def test_get_legislator_by_name(conn):
    out = q.get_legislator(conn, "Doe", session=20251)
    assert out["profile"]["display_name"] == "Jane Doe"


def test_get_legislator_unknown(conn):
    out = q.get_legislator(conn, "Nobody", session=20251)
    assert "error" in out


def test_get_legislator_name_match_ignores_whitespace_runs():
    """The 2027 roster arrived with "Gayle  Lammers" (two spaces, from a
    trailing space in the upstream firstName). A client typing one space must
    still find her, and sloppy input with extra spaces must still find a
    normally-spaced name."""
    c = _mem_db()
    _seed_session(c)
    c.execute(
        "INSERT INTO legislators VALUES (?,?,?,?,?,?,?,?,?)",
        (20251, 152, "gayle-lammers", "Gayle  Lammers", "Gayle ", "Lammers",
         "R", "SENATE", "SD 21"),
    )
    c.execute(
        "INSERT INTO legislators VALUES (?,?,?,?,?,?,?,?,?)",
        (20251, 1, "jane-doe", "Jane Doe", "Jane", "Doe", "R", "HOUSE", "HD 1"),
    )
    c.commit()
    assert q.get_legislator(c, "Gayle Lammers", session=20251)["profile"]["id"] == 152
    assert q.get_legislator(c, "Gayle  Lammers", session=20251)["profile"]["id"] == 152
    assert q.get_legislator(c, "  Jane   Doe ", session=20251)["profile"]["id"] == 1
    # The surname path and the not-found path are unchanged.
    assert q.get_legislator(c, "Lammers", session=20251)["profile"]["id"] == 152
    assert "error" in q.get_legislator(c, "Gayle Doe", session=20251)
    # A LIKE wildcard in the name is still literal.
    assert "error" in q.get_legislator(c, "G%s", session=20251)


# --- tool 9: get_committee ---------------------------------------------


def test_get_committee(conn):
    out = q.get_committee(conn, "Appropriations", session=20251)
    assert out["committee"]["name"] == "Appropriations"
    roles = {m["role"] for m in out["members"]}
    assert "Chair" in roles
    assert any(h["bill_key"] == "HB 1" for h in out["hearings"])


def test_get_committee_unknown(conn):
    out = q.get_committee(conn, "Nonexistent", session=20251)
    assert "error" in out


# --- tool 10: whats_new ------------------------------------------------


def test_whats_new(conn):
    out = q.whats_new(conn, since="2026-07-05")
    assert isinstance(out, list)
    assert len(out) == 2
    # ordered ts desc
    ts = [r["ts"] for r in out]
    assert ts == sorted(ts, reverse=True)


def test_whats_new_pages_newest_first_without_gaps_or_repeats(conn):
    everything = q.whats_new(conn, since="2026-07-01", limit=1000)
    assert len(everything) >= 2
    assert q.count_changes(conn, since="2026-07-01") == len(everything)
    walked = [
        row
        for offset in range(len(everything))
        for row in q.whats_new(conn, since="2026-07-01", limit=1, offset=offset)
    ]
    assert walked == everything
    assert q.whats_new(conn, since="2026-07-01", offset=len(everything)) == []
    # The count takes the same filters as the rows.
    typed = q.whats_new(conn, since="2026-07-01", change_types=["vote_recorded"])
    assert q.count_changes(conn, since="2026-07-01", change_types=["vote_recorded"]) == len(typed)


def test_whats_new_since_filters(conn):
    out = q.whats_new(conn, since="2026-07-06")
    assert all(r["ts"] >= "2026-07-06" for r in out)
    assert len(out) == 1


def test_whats_new_bill_filter(conn):
    out = q.whats_new(conn, since="2026-07-01", bill_key="hb1")
    assert all(r["bill_key"] == "HB 1" for r in out)


def test_whats_new_change_type_filter(conn):
    out = q.whats_new(
        conn, since="2026-07-01", change_types=["vote_recorded"]
    )
    assert all(r["change_type"] == "vote_recorded" for r in out)


def test_whats_new_empty(conn):
    out = q.whats_new(conn, since="2030-01-01")
    assert out == []


# --- meta block ---------------------------------------------------------


def test_build_meta(conn):
    m = q.build_meta(conn)
    assert "data_built_at" in m
    assert "data_git_commit" in m
    assert "sessions" in m
    assert set(m["sessions"]) >= {"20251", "20231"} or set(m["sessions"]) >= {
        20251, 20231
    }


# --- T11 hardening: LIKE escaping, get_vote source, vote_links list -----

from pipeline.db import build as _build_mod  # noqa: E402


def _mem_db() -> sqlite3.Connection:
    """A fresh in-memory DB on the real schema, isolated from the module fixture."""
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(_build_mod._SCHEMA_PATH.read_text(encoding="utf-8"))
    return c


def _seed_session(c: sqlite3.Connection, ordinal: int = 20251) -> None:
    c.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
        (ordinal, 2, "Test", "live", "[]", "2026-07-05T00:00:00+00:00", 1),
    )
    c.execute(
        "INSERT INTO meta VALUES (?,?)", ("built_at", "2026-07-05T00:00:00+00:00")
    )


def test_search_bills_like_wildcard_is_literal():
    """A user-supplied '%' must match literally, not act as a LIKE wildcard."""
    c = _mem_db()
    _seed_session(c)
    c.execute(
        "INSERT INTO legislators VALUES (?,?,?,?,?,?,?,?,?)",
        (20251, 1, "jane-doe", "Jane Doe", "Jane", "Doe", "R", "HOUSE", "HD 1"),
    )
    c.execute(
        "INSERT INTO bills (session_ordinal, bill_key, bill_number, sponsor_id, "
        "status_label, bill_type) VALUES (?,?,?,?,?,?)",
        (20251, "HB 1", 1, 1, "Passed", "HB"),
    )
    c.commit()
    # No legislator name literally contains '%', so this must return nothing.
    assert q.search_bills(c, sponsor="%", session=20251) == []
    # A real substring still matches.
    assert len(q.search_bills(c, sponsor="Doe", session=20251)) == 1
    # status wildcard likewise literal.
    assert q.search_bills(c, status="%", session=20251) == []


def _seed_bill_actions(c: sqlite3.Connection) -> None:
    c.execute(
        "INSERT INTO bills (session_ordinal, bill_key, bill_number, bill_type) "
        "VALUES (?,?,?,?)",
        (20251, "HB 1", 1, "HB"),
    )
    c.execute(
        "INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (20251, "HB 1", "12", 0, "2025-02-10", "Third Reading Passed", "90",
         "HOUSE", None, None, None, None, 1, 1, "BILL_PASSED", None,
         "3rd Reading Passed", None, "In First House--Through 3rd Reading"),
    )


def test_get_bill_actions_multiple_linked_votes():
    """Two votes on the same action -> vote_ids list; vote_id keeps the first."""
    c = _mem_db()
    _seed_session(c)
    _seed_bill_actions(c)
    # Two votes (floor + committee) both linking action/bill_status 12.
    for vid, source in (("5001", "floor"), ("5002", "committee")):
        c.execute(
            "INSERT INTO votes (session_ordinal, vote_id, bill_key, source, "
            "bill_status_id) VALUES (?,?,?,?,?)",
            (20251, vid, "HB 1", source, "12"),
        )
    c.commit()
    out = q.get_bill_actions(c, "HB 1", session=20251)
    (act,) = [a for a in out if a["action_id"] == "12"]
    assert sorted(act["vote_ids"]) == ["5001", "5002"]
    assert act["vote_id"] in ("5001", "5002")  # first, compat


def test_get_vote_by_id_ambiguous_returns_candidates():
    """vote_id present in both namespaces, no source -> both candidates returned."""
    c = _mem_db()
    _seed_session(c)
    c.execute(
        "INSERT INTO bills (session_ordinal, bill_key, bill_number, bill_type) "
        "VALUES (?,?,?,?)",
        (20251, "HB 1", 1, "HB"),
    )
    for source in ("floor", "committee"):
        c.execute(
            "INSERT INTO votes (session_ordinal, vote_id, bill_key, source, motion, "
            "yes, no) VALUES (?,?,?,?,?,?,?)",
            (20251, "9", "HB 1", source, f"{source} motion", 5, 3),
        )
    c.commit()
    out = q.get_vote(c, "HB 1", session=20251, vote_id="9")
    assert "candidates" in out
    assert {cand["source"] for cand in out["candidates"]} == {"floor", "committee"}
    assert "ballots" not in out  # ambiguous: no single roll returned


def test_get_vote_by_id_source_disambiguates():
    """Passing source selects one candidate and returns its ballot roll."""
    c = _mem_db()
    _seed_session(c)
    c.execute(
        "INSERT INTO legislators VALUES (?,?,?,?,?,?,?,?,?)",
        (20251, 1, "jane-doe", "Jane Doe", "Jane", "Doe", "R", "HOUSE", "HD 1"),
    )
    c.execute(
        "INSERT INTO bills (session_ordinal, bill_key, bill_number, bill_type) "
        "VALUES (?,?,?,?)",
        (20251, "HB 1", 1, "HB"),
    )
    for source in ("floor", "committee"):
        c.execute(
            "INSERT INTO votes (session_ordinal, vote_id, bill_key, source, motion) "
            "VALUES (?,?,?,?,?)",
            (20251, "9", "HB 1", source, f"{source} motion"),
        )
    c.execute(
        "INSERT INTO ballots VALUES (?,?,?,?,?)",
        (20251, "9", "floor", 1, "YES"),
    )
    c.commit()
    out = q.get_vote(c, "HB 1", session=20251, vote_id="9", source="floor")
    assert out["source"] == "floor"
    assert out["motion"] == "floor motion"
    assert out["ballots"]["yes"][0]["name"] == "Jane Doe"
    # no variant ballots -> no variant groups, no variants block
    assert "yes_by_proxy" not in out["ballots"]
    assert "vote_variants" not in out


def test_get_vote_surfaces_ballot_variants():
    """Proxy/excused/no_vote ballots get distinct roll groups and an
    of-which ``vote_variants`` summary; yes/no stay the effective totals."""
    c = _mem_db()
    _seed_session(c)
    for lid, name in ((1, "Jane Doe"), (2, "Jo Roe"), (3, "Al Poe")):
        c.execute(
            "INSERT INTO legislators VALUES (?,?,?,?,?,?,?,?,?)",
            (20251, lid, name.lower().replace(" ", "-"), name,
             name.split()[0], name.split()[1], "R", "HOUSE", f"HD {lid}"),
        )
    c.execute(
        "INSERT INTO bills (session_ordinal, bill_key, bill_number, bill_type) "
        "VALUES (?,?,?,?)",
        (20251, "HB 1", 1, "HB"),
    )
    c.execute(
        "INSERT INTO votes (session_ordinal, vote_id, bill_key, source, motion, "
        "yes, no, yes_by_proxy, no_vote) VALUES (?,?,?,?,?,?,?,?,?)",
        (20251, "9", "HB 1", "committee", "Do Pass", 2, 1, 1, 1),
    )
    for lid, choice in ((1, "YES"), (2, "YES_BY_PROXY"), (3, "NO_VOTE")):
        c.execute(
            "INSERT INTO ballots VALUES (?,?,?,?,?)",
            (20251, "9", "committee", lid, choice),
        )
    c.commit()
    out = q.get_vote(c, "HB 1", session=20251, vote_id="9")
    assert (out["yes"], out["no"]) == (2, 1)
    assert out["vote_variants"] == {"yes_by_proxy": 1, "no_vote": 1}
    assert "variants_note" in out
    assert out["ballots"]["yes_by_proxy"][0]["name"] == "Jo Roe"
    assert out["ballots"]["no_vote"][0]["name"] == "Al Poe"
    assert [b["name"] for b in out["ballots"]["yes"]] == ["Jane Doe"]
    assert out["ballots"]["other"] == []
    # empty variant groups are pruned
    assert "abstained" not in out["ballots"]


def _seed_status_bill(
    c: sqlite3.Connection,
    bill_key: str,
    number: int,
    *,
    status,
    status_key,
    status_label,
) -> None:
    c.execute(
        "INSERT INTO bills (session_ordinal, bill_key, bill_number, bill_type, "
        "status, status_key, status_label) VALUES (?,?,?,?,?,?,?)",
        (20251, bill_key, number, "HB", status, status_key, status_label),
    )


def test_status_key_exposed_and_label_humanized():
    """became-law rows carry an empty MTFP label; expose status_key and surface
    a humanized label instead of the blank."""
    c = _mem_db()
    _seed_session(c)
    _seed_status_bill(
        c, "HB 2", 2,
        status="became-law", status_key="Became Law", status_label="",
    )
    c.commit()
    out = q.search_bills(c, session=20251)
    (row,) = out
    assert row["status"] == "became-law"
    assert row["status_key"] == "Became Law"
    assert row["status_label"] == "Became Law"  # humanized, not ""
    # get_bill exposes the same
    detail = q.get_bill(c, "HB 2", session=20251)
    assert detail["status_key"] == "Became Law"
    assert detail["status_label"] == "Became Law"


def test_search_status_filter_tolerant_of_form():
    """Both "became-law" and "Became Law" must select the became-law row via the
    status_key, regardless of hyphen/space/case."""
    c = _mem_db()
    _seed_session(c)
    _seed_status_bill(
        c, "HB 2", 2,
        status="became-law", status_key="Became Law", status_label="",
    )
    _seed_status_bill(
        c, "HB 3", 3,
        status="stalled", status_key="Probably Dead", status_label="",
    )
    c.commit()
    for term in ("became-law", "Became Law", "BECAMELAW", "became law"):
        keys = {b["bill_key"] for b in q.search_bills(c, status=term, session=20251)}
        assert keys == {"HB 2"}, term
    # a non-empty config label still filters, and status_key too
    assert {b["bill_key"] for b in q.search_bills(c, status="probably dead", session=20251)} == {"HB 3"}


def test_get_legislator_district_prefers_ballot_caster():
    """When a district maps to two rows (mid-session replacement), the district
    query returns the ballot-casting / current member, not a zero-ballot shadow."""
    c = _mem_db()
    _seed_session(c)
    # Two people in HD 87: a zero-ballot stale record (lower id) and the real
    # ballot-caster (higher id).
    c.execute(
        "INSERT INTO legislators VALUES (?,?,?,?,?,?,?,?,?)",
        (20251, 139, "ron-marshall", "Ron Marshall", "Ron", "Marshall",
         "R", "HOUSE", "HD 87"),
    )
    c.execute(
        "INSERT INTO legislators VALUES (?,?,?,?,?,?,?,?,?)",
        (20251, 307, "terry-nelson", "Terry Nelson", "Terry", "Nelson",
         "R", "HOUSE", "HD 87"),
    )
    c.execute(
        "INSERT INTO bills (session_ordinal, bill_key, bill_number, bill_type) "
        "VALUES (?,?,?,?)",
        (20251, "HB 1", 1, "HB"),
    )
    c.execute(
        "INSERT INTO votes (session_ordinal, vote_id, bill_key, source) "
        "VALUES (?,?,?,?)",
        (20251, "1", "HB 1", "floor"),
    )
    # Only Nelson (307) cast a ballot.
    c.execute(
        "INSERT INTO ballots VALUES (?,?,?,?,?)", (20251, "1", "floor", 307, "YES")
    )
    c.commit()
    out = q.get_legislator(c, "HD 87", session=20251)
    assert out["profile"]["display_name"] == "Terry Nelson"
    assert out["voting_stats"]["ballots_cast"] == 1


def test_get_vote_by_id_unique_is_unchanged():
    """A vote_id in only one namespace still resolves directly (back-compat)."""
    c = _mem_db()
    _seed_session(c)
    c.execute(
        "INSERT INTO bills (session_ordinal, bill_key, bill_number, bill_type) "
        "VALUES (?,?,?,?)",
        (20251, "HB 1", 1, "HB"),
    )
    c.execute(
        "INSERT INTO votes (session_ordinal, vote_id, bill_key, source, motion) "
        "VALUES (?,?,?,?,?)",
        (20251, "7", "HB 1", "floor", "solo"),
    )
    c.commit()
    out = q.get_vote(c, "HB 1", session=20251, vote_id="7")
    assert out["vote_id"] == "7"
    assert out["source"] == "floor"
    assert "ballots" in out


# --- search paging (issue #85) ------------------------------------------


@pytest.fixture
def tied_conn(conn) -> sqlite3.Connection:
    """An in-memory copy of the fixture DB with bills that share a number.

    HB 2, HJ 2 and SB 2 all have ``bill_number`` 2 in the real corpus; the
    shared fixture has no ties, and the copy keeps these rows out of it.
    """
    mem = sqlite3.connect(":memory:")
    conn.backup(mem)
    mem.row_factory = sqlite3.Row
    mem.executemany(
        "INSERT INTO bills (session_ordinal, bill_key, bill_number, bill_type, title)"
        " VALUES (20251, ?, ?, ?, ?)",
        [
            ("SB 2", 2, "SB", "Senate two"),
            ("HJ 2", 2, "HJ", "Joint two"),
            ("SB 1", 1, "SB", "Senate one"),
        ],
    )
    yield mem
    mem.close()


def test_search_bills_breaks_number_ties_on_key(tied_conn):
    keys = [b["bill_key"] for b in q.search_bills(tied_conn, session=20251)]
    assert keys == ["HB 1", "SB 1", "HB 2", "HJ 2", "SB 2"]


def test_search_bills_offset_walk_is_complete_and_disjoint(tied_conn):
    total = q.count_bills(tied_conn, session=20251)
    assert total == 5
    walked, offset = [], 0
    while offset < total:
        page = q.search_bills(tied_conn, session=20251, limit=2, offset=offset)
        assert page, offset
        walked += [b["bill_key"] for b in page]
        offset += len(page)
    assert walked == ["HB 1", "SB 1", "HB 2", "HJ 2", "SB 2"]


def test_search_bills_offset_past_end_and_negative(tied_conn):
    assert q.search_bills(tied_conn, session=20251, offset=99) == []
    first = q.search_bills(tied_conn, session=20251, limit=1, offset=-5)
    assert [b["bill_key"] for b in first] == ["HB 1"]


def test_count_bills_matches_filters(conn):
    # FTS join, sponsor join and a miss all count exactly what the search returns.
    for kw in ({"query": "marijuana"}, {"sponsor": "Doe", "session": 20251},
               {"drafter": "Nobody", "session": 20251}, {"session": 20231}):
        assert q.count_bills(conn, **kw) == len(q.search_bills(conn, limit=200, **kw)), kw


def test_search_limit_is_capped(tied_conn):
    assert q.MAX_SEARCH_LIMIT == 200
    assert len(q.search_bills(tied_conn, session=20251, limit=10_000)) == 5
