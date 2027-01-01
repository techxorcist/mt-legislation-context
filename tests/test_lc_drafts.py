"""LC drafts end to end through the build and the MCP queries.

Fixture: 2025 has one introduced bill (HB 12, drafted as LC0012); 2027 is the
pre-session shape -- no bills, two unintroduced drafts. Asserts that an LC
number reaches the draft before introduction and the bill after it, that
``search_drafts`` defaults to the session that has drafts, and that the
changelog follows an LC across introduction.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from pipeline.db.build import build
from pipeline.normalize.schema import (
    CanonicalAction,
    CanonicalBill,
    CanonicalDraft,
    CanonicalLegislator,
    CanonicalRequester,
    CanonicalStaffMember,
)
from pipeline.normalize.serialize import serialize_model, serialize_models

from mcp_server import queries as q


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _draft(number: int, title: str, status: str, **kw) -> CanonicalDraft:
    action = CanonicalAction(
        id=number * 10, date="2026-09-03T08:46:51", description=status, code="1"
    )
    return CanonicalDraft(
        lc_identifier=f"LC{number:04d}",
        session_ordinal=20271,
        api_bill_id=900 + number,
        title=title,
        draft_status=status,
        draft_status_date=action.date,
        actions=[action],
        **kw,
    )


@pytest.fixture(scope="module")
def conn(tmp_path_factory):
    root = tmp_path_factory.mktemp("lcdata") / "data"

    hb12 = CanonicalBill(
        key="HB 12", bill_type="HB", bill_number=12, session_ordinal=20251,
        api_bill_id=712, lc_identifier="LC0012", title="Revise AI disclosure laws",
        actions=[
            CanonicalAction(
                id=121, date="2025-01-05T00:00:00", description="(H) Introduced",
                code="1", chamber="HOUSE",
                progress_category="In First House--Introduced",
            )
        ],
    )
    _write(root / "raw/20251/bills/HB-12.json", serialize_model(hb12))
    # A 2025 LC never introduced, sharing its number with a pending 2027 draft.
    dead = _draft(5, "Revise old AI study", "(LC) Draft Canceled")
    _write(
        root / "raw/20251/drafts.json",
        serialize_models([dead.model_copy(update={"session_ordinal": 20251})]),
    )

    drafts = [
        _draft(5, "Generally revise artificial intelligence laws",
               "(LC) Drafter Assigned", drafter_staff_id=58,
               requester_type="LEGISLATOR", requester_id=33,
               subjects=["Information Technology", "Privacy"]),
        _draft(6, "Revise water rights laws", "(LC) Draft in Legal Review",
               requester_type="AGENCY", requester_id=130, subjects=["Water"]),
        # A geolocation bill whose title and subject never say "privacy".
        _draft(7, "Prohibit capture and sale of geolocation data",
               "(LC) Draft in Assembly", requester_type="AGENCY",
               requester_id=33, subjects=["Property"]).model_copy(
            update={"draft_status_date": datetime(2026, 10, 26, 6, 32, 11)}
        ),
    ]
    _write(root / "raw/20271/drafts.json", serialize_models(drafts))
    # Ids repeat across requester types: legislator 33 and agency 33.
    _write(
        root / "raw/20271/requesters.json",
        serialize_models([
            CanonicalRequester(type="AGENCY", id=33, name="Department of Revenue"),
            CanonicalRequester(type="AGENCY", id=130, name="Department of Natural Resources"),
            CanonicalRequester(type="LEGISLATOR", id=33, name="Josh Kassmier",
                               party="R", district="SD 13", chamber="SENATE"),
        ]),
    )
    _write(
        root / "raw/20271/legislators.json",
        serialize_models([
            CanonicalLegislator(id=33, first_name="Josh", last_name="Kassmier",
                                display_name="Josh Kassmier", party="R",
                                chamber="SENATE", district="SD 13"),
        ]),
    )
    _write(
        root / "raw/20271/staff.json",
        serialize_models([
            CanonicalStaffMember(
                id=58, display_name="Pat Drafter", first_name="Pat",
                last_name="Drafter", title="Attorney",
            )
        ]),
    )

    _write(
        root / "changelog/20251.jsonl",
        json.dumps({
            "ts": "2025-01-05T10:00:00+00:00", "session_ordinal": 20251,
            "bill_key": "HB 12", "change_type": "bill_introduced",
            "summary": "HB 12: Revise AI disclosure laws",
            "detail": {"bill_number": 12, "lc_identifier": "LC0012"},
        }) + "\n",
    )
    _write(
        root / "changelog/20271.jsonl",
        json.dumps({
            "ts": "2026-10-20T10:00:00+00:00", "session_ordinal": 20271,
            "bill_key": "LC0005", "change_type": "draft_requested",
            "summary": "LC0005: Generally revise artificial intelligence laws",
            "detail": {"draft_status": "(LC) Drafter Assigned"},
        }) + "\n",
    )

    sessions = {
        "20251": {"name": "2025", "plane": "live", "coverage": ["bills"],
                  "last_scraped": "2026-10-23T00:00:00+00:00", "bill_count": 1,
                  "draft_count": 1},
        "20271": {"name": "2027", "plane": "live", "coverage": ["bills"],
                  "last_scraped": "2026-10-23T00:00:00+00:00", "bill_count": 0,
                  "draft_count": 3},
    }
    _write(root / "sessions.json", json.dumps(sessions))
    build(root / "db" / "mt.db", root)

    c = sqlite3.connect(str(root / "db" / "mt.db"))
    c.row_factory = sqlite3.Row
    yield c
    c.close()


@pytest.mark.parametrize(
    "raw,expected",
    [("LC 5", "LC0005"), ("lc0005", "LC0005"), ("LC-5", "LC0005"),
     ("LC2243", "LC2243"), ("HB 5", None), ("", None)],
)
def test_normalize_lc_key(raw, expected):
    assert q.normalize_lc_key(raw) == expected


def test_list_sessions_counts_drafts(conn):
    by_ordinal = {s["ordinal"]: s for s in q.list_sessions(conn)}
    assert by_ordinal[20271]["bill_count"] == 0
    assert by_ordinal[20271]["draft_count"] == 3
    assert by_ordinal[20251]["draft_count"] == 1


def test_get_bill_lc_before_introduction_returns_the_draft(conn):
    out = q.get_bill(conn, "LC 5", 20271)
    assert out["is_draft"] is True
    assert out["lc_identifier"] == "LC0005"
    assert out["draft_status"] == "(LC) Drafter Assigned"
    assert out["drafter"] == {"id": 58, "name": "Pat Drafter", "title": "Attorney"}
    assert out["requester"] == {
        "type": "LEGISLATOR", "id": 33, "name": "Josh Kassmier",
        "party": "R", "district": "SD 13",
    }
    assert out["url"] == "https://bills.legmt.gov/#/laws/bill/3/LC0005"
    assert [a["description"] for a in out["actions"]] == ["(LC) Drafter Assigned"]


def test_get_bill_lc_after_introduction_returns_the_bill(conn):
    out = q.get_bill(conn, "lc12", 20251)
    assert out["bill_key"] == "HB 12"
    assert out["lc_identifier"] == "LC0012"
    assert "is_draft" not in out
    assert q.get_bill(conn, "HB 12", 20251)["lc_identifier"] == "LC0012"


def test_get_bill_lc_without_session_picks_the_newest_session_holding_it(conn):
    # LC0005 exists in 2025 (dead) and 2027 (pending); the default session for
    # bills is 2025, but an LC lookup must land on 2027.
    assert q.get_bill(conn, "LC 5")["session_ordinal"] == 20271
    assert q.get_bill(conn, "LC 5", 20251)["title"] == "Revise old AI study"
    assert q.get_bill(conn, "LC12")["bill_key"] == "HB 12"
    assert "error" in q.get_bill(conn, "LC 9")


def test_get_bill_unknown_lc_is_the_usual_not_found(conn):
    assert q.get_bill(conn, "LC 9", 20271) == {
        "error": "bill 'LC0009' not found in session 20271"
    }


def _bill_tools(conn):
    """The three tools that need an introduced bill, as ``key, session -> out``."""
    return {
        "get_bill_actions": lambda k, s=None: q.get_bill_actions(conn, k, s),
        "get_vote": lambda k, s=None: q.get_vote(conn, k, s),
        "get_bill_text": lambda k, s=None: q.get_bill_text(conn, Path("."), k, s),
    }


def test_unintroduced_lc_is_a_draft_not_a_missing_bill_on_every_bill_tool(conn):
    url = q.get_bill(conn, "LC0005")["url"]
    assert url
    for tool, call in _bill_tools(conn).items():
        for spelling in ("LC0005", "lc 5", "LC-5"):
            with pytest.raises(q.UnintroducedDraft) as err:
                call(spelling)
            assert str(err.value).startswith(
                "LC0005 is an unintroduced draft in session 20271; "
            ), tool
            assert "not found" not in str(err.value), tool
            assert err.value.extra == {
                "is_draft": True, "lc_identifier": "LC0005", "url": url
            }, tool
    with pytest.raises(q.UnintroducedDraft, match="carries no text for drafts"):
        q.get_bill_text(conn, Path("."), "LC0005")
    with pytest.raises(q.UnintroducedDraft, match="get_bill returns its drafting"):
        q.get_bill_actions(conn, "LC0005")


def test_lc_session_default_is_the_same_on_every_bill_tool(conn):
    # LC0005 is a draft in both sessions; omitted, the newest one holding it
    # wins (as get_bill does), and an explicit session is respected.
    for tool, call in _bill_tools(conn).items():
        with pytest.raises(q.UnintroducedDraft, match="in session 20271"):
            call("LC0005")
        with pytest.raises(q.UnintroducedDraft, match="in session 20251"):
            call("LC0005", 20251)
    # LC0012 exists only in 20251, which is not where drafts default to.
    assert q.get_bill(conn, "LC0012")["session_ordinal"] == 20251


def test_introduced_lc_resolves_to_its_bill_on_every_bill_tool(conn):
    by_lc = q.get_bill_actions(conn, "LC 12")
    assert by_lc and by_lc == q.get_bill_actions(conn, "HB 12", 20251)
    assert q.get_vote(conn, "lc0012") == q.get_vote(conn, "HB 12", 20251)
    # No documents in the fixture: the miss names the bill, proving the LC
    # resolved to it.
    assert q.get_bill_text(conn, Path("."), "LC0012") == {
        "error": "no 'bill_text' documents for HB 12 in session 20251"
    }


def test_unknown_lc_is_spelled_the_same_on_every_bill_tool(conn):
    expected = "bill 'LC0009' not found in session 20271"
    assert q.get_bill(conn, "LC 9", 20271) == {"error": expected}
    for tool, call in _bill_tools(conn).items():
        with pytest.raises(q.BillNotFound) as err:
            call("LC 9", 20271)
        assert str(err.value) == expected, tool


async def test_unintroduced_lc_error_shape_through_the_tool_layer(conn):
    """The draft state reaches a client in-band, with the facts to carry on."""
    from mcp_server import server

    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    old = server.set_connection(server._open_ro(Path(path)))
    try:
        draft = None
        for tool in ("get_bill", "get_bill_actions", "get_vote", "get_bill_text"):
            result = await server.mcp.call_tool(tool, {"bill_key": "LC0005"})
            blocks = result[0] if isinstance(result, tuple) else result
            out = json.loads(blocks[0].text)
            assert "_meta" in out, tool
            if tool == "get_bill":
                draft = out
                assert out["is_draft"] is True and "error" not in out
                continue
            assert set(out) == {
                "error", "is_draft", "lc_identifier", "url", "_meta"
            }, tool
            assert out["error"].startswith(
                "LC0005 is an unintroduced draft in session 20271; "
            ), tool
            assert out["is_draft"] is True and out["lc_identifier"] == "LC0005"
            assert out["url"] == draft["url"], tool
    finally:
        server.set_connection(old).close()


def test_search_bills_carries_lc_and_explains_a_drafts_only_session(conn):
    assert q.search_bills(conn)[0]["lc_identifier"] == "LC0012"
    assert q.search_bills(conn, session=20271) == []
    note = q.session_note(conn, 20271, what="bills")
    assert "3 LC drafts" in note and "search_drafts" in note


def _lcs(rows: list[dict]) -> list[str]:
    return [d["lc_identifier"] for d in rows]


def test_search_drafts_defaults_to_the_session_with_drafts(conn):
    # resolve_session's default is 2025 (newest with bills); drafts are 2027's.
    assert q.resolve_session(conn) == 20251
    out = q.search_drafts(conn)
    assert _lcs(out) == ["LC0005", "LC0006", "LC0007"]
    assert all(d["session_ordinal"] == 20271 for d in out)
    assert q.count_drafts(conn) == 3


def test_search_drafts_filters(conn):
    assert _lcs(q.search_drafts(conn, query="ARTIFICIAL")) == ["LC0005"]
    assert _lcs(q.search_drafts(conn, drafter="pat")) == ["LC0005"]
    assert _lcs(q.search_drafts(conn, requester_type="agency")) == ["LC0006", "LC0007"]
    assert q.search_drafts(conn, query="%") == []
    assert _lcs(q.search_drafts(conn, session=20251)) == ["LC0005"]


def test_search_drafts_query_matches_subjects_and_takes_a_keyword_list(conn):
    # "privacy" is a subject of LC0005, in no title.
    assert _lcs(q.search_drafts(conn, query="privacy")) == ["LC0005"]
    assert _lcs(q.search_drafts(conn, query=["privacy", "geolocation"])) == [
        "LC0005", "LC0007"
    ]
    assert _lcs(q.search_drafts(conn, query=["  ", "water"])) == ["LC0006"]


def test_search_drafts_subject_filter_is_subjects_only(conn):
    assert _lcs(q.search_drafts(conn, subject="property")) == ["LC0007"]
    assert _lcs(q.search_drafts(conn, subject=["water", "technology"])) == [
        "LC0005", "LC0006"
    ]
    # "geolocation" is in a title, not a subject.
    assert q.count_drafts(conn, subject="geolocation") == 0


def test_search_drafts_requester_by_name_or_id(conn):
    assert _lcs(q.search_drafts(conn, requester="kassmier")) == ["LC0005"]
    assert _lcs(q.search_drafts(conn, requester="Natural  Resources")) == ["LC0006"]
    # Id 33 is both a legislator and an agency; the type disambiguates.
    assert _lcs(q.search_drafts(conn, requester="33")) == ["LC0005", "LC0007"]
    assert _lcs(q.search_drafts(conn, requester=33, requester_type="AGENCY")) == ["LC0007"]


def test_search_drafts_status_and_changed_since(conn):
    assert _lcs(q.search_drafts(conn, status="assembly")) == ["LC0007"]
    assert _lcs(q.search_drafts(conn, status="legal-review")) == ["LC0006"]
    # Status times are naive Montana local: 06:32:11 MDT on 2026-10-26.
    assert _lcs(q.search_drafts(conn, changed_since="2026-10-26")) == ["LC0007"]
    assert _lcs(q.search_drafts(conn, changed_since="2026-10-26T06:32:11")) == ["LC0007"]
    # An offset is converted: 12:32:12Z is 06:32:12 MDT, one second too late.
    assert q.count_drafts(conn, changed_since="2026-10-26T12:32:12Z") == 0
    assert q.count_drafts(conn, changed_since="2026-10-26T12:32:11Z") == 1
    with pytest.raises(q.QueryError, match="changed_since"):
        q.search_drafts(conn, changed_since="last tuesday")
    with pytest.raises(q.QueryError, match="changed_since"):
        q.count_drafts(conn, changed_since="last tuesday")


def test_search_drafts_pages_with_offset_and_counts(conn):
    assert _lcs(q.search_drafts(conn, limit=2)) == ["LC0005", "LC0006"]
    assert _lcs(q.search_drafts(conn, limit=2, offset=2)) == ["LC0007"]
    assert q.search_drafts(conn, offset=3) == []
    # Offset composes with the #77 filters, and count_drafts takes them too.
    assert _lcs(q.search_drafts(conn, requester_type="AGENCY", limit=1, offset=1)) == [
        "LC0007"
    ]
    assert q.count_drafts(conn, requester_type="agency") == 2
    assert q.count_drafts(conn, query=["privacy", "geolocation"]) == 2
    assert q.count_drafts(conn, requester="kassmier") == 1
    assert q.count_drafts(conn, status="assembly") == 1
    assert q.count_drafts(conn, query="ARTIFICIAL") == 1
    assert q.count_drafts(conn, query="%") == 0
    assert q.count_drafts(conn, session=20251) == 1


def _groups(out: dict) -> dict:
    return {g["value"]: g["count"] for g in out["groups"]}


def test_facet_counts_groups_drafts_by_each_property(conn):
    out = q.facet_counts(conn, "status")
    assert (out["session_ordinal"], out["scope"], out["total"]) == (20271, "drafts", 3)
    assert out["group_count"] == 3
    assert _groups(out) == {
        "(LC) Draft in Assembly": 1,
        "(LC) Draft in Legal Review": 1,
        "(LC) Drafter Assigned": 1,
    }
    assert "drafts" not in out and "bills" not in out["groups"][0]
    assert _groups(q.facet_counts(conn, "requester_type")) == {
        "AGENCY": 2, "LEGISLATOR": 1,
    }
    # Largest group first.
    assert q.facet_counts(conn, "requester_type")["groups"][0]["value"] == "AGENCY"


def test_facet_counts_null_group_for_a_missing_property(conn):
    # Only LC0005 has a drafter, and only a legislator requester has a party.
    assert _groups(q.facet_counts(conn, "drafter")) == {"Pat Drafter": 1, None: 2}
    assert _groups(q.facet_counts(conn, "party")) == {"R": 1, None: 2}
    assert q.facet_counts(conn, "party", requester_type="LEGISLATOR")["groups"] == [
        {"value": "R", "count": 1}
    ]
    # The cancelled 2025 draft has no subjects at all.
    assert _groups(q.facet_counts(conn, "subject", session=20251)) == {None: 1}


def test_facet_counts_subject_counts_an_item_under_each_of_its_subjects(conn):
    out = q.facet_counts(conn, "subject")
    assert _groups(out) == {
        "Information Technology": 1, "Privacy": 1, "Property": 1, "Water": 1,
    }
    # LC0005 carries two subjects: four group memberships, three drafts.
    assert out["total"] == 3 and sum(_groups(out).values()) == 4
    # A subject filter picks the drafts; their other subjects still show.
    assert _groups(q.facet_counts(conn, "subject", subject="privacy")) == {
        "Information Technology": 1, "Privacy": 1,
    }


def test_facet_counts_requester_groups_on_type_and_id(conn):
    out = q.facet_counts(conn, "requester")
    # Id 33 is a legislator and an agency: two groups, not one.
    assert sorted(
        (g["requester_type"], g["requester_id"], g["value"], g["count"])
        for g in out["groups"]
    ) == [
        ("AGENCY", 33, "Department of Revenue", 1),
        ("AGENCY", 130, "Department of Natural Resources", 1),
        ("LEGISLATOR", 33, "Josh Kassmier", 1),
    ]


def test_facet_counts_takes_the_search_drafts_filters(conn):
    filters = [
        {"query": ["privacy", "geolocation"]},
        {"query": "%"},
        {"subject": ["water", "technology"]},
        {"requester": "Natural  Resources"},
        {"requester": 33},
        {"requester": "33", "requester_type": "agency"},
        {"drafter": "pat"},
        {"status": "legal-review"},
        {"changed_since": "2026-10-26T12:32:11Z"},
        {"session": 20251},
    ]
    for f in filters:
        out = q.facet_counts(conn, "status", **f)
        assert out["total"] == q.count_drafts(conn, **f), f
        assert sum(_groups(out).values()) == out["total"], f
    assert q.facet_counts(conn, "status", query="%")["groups"] == []


def test_facet_counts_scope_bills_and_both(conn):
    # scope="bills" defaults to the newest session with bills, as search_bills.
    out = q.facet_counts(conn, "status", scope="bills")
    assert (out["session_ordinal"], out["total"]) == (20251, 1)
    assert out["total"] == q.count_bills(conn)
    # "both" defaults with the drafts: 2027 has no bills yet.
    out = q.facet_counts(conn, "requester_type", scope="both")
    assert (out["session_ordinal"], out["total"]) == (20271, 3)
    assert (out["drafts"], out["bills"]) == (3, 0)
    assert out["groups"][0] == {"value": "AGENCY", "count": 2, "drafts": 2, "bills": 0}
    # 2025: one bill and one dead draft, both matching "AI" in the title.
    out = q.facet_counts(conn, "requester_type", session=20251, scope="both", query="ai")
    assert (out["total"], out["drafts"], out["bills"]) == (2, 1, 1)
    assert out["groups"] == [{"value": None, "count": 2, "drafts": 1, "bills": 1}]
    assert q.facet_counts(
        conn, "status", session=20251, scope="both", query="disclosure"
    )["total"] == 1
    # A draft-status filter does not match a bill by accident.
    out = q.facet_counts(conn, "status", session=20251, scope="both", status="canceled")
    assert (out["drafts"], out["bills"]) == (1, 0)


def test_facet_counts_limit_cuts_groups_not_counts(conn):
    out = q.facet_counts(conn, "subject", limit=2)
    assert len(out["groups"]) == 2 and out["group_count"] == 4 and out["total"] == 3
    assert len(q.facet_counts(conn, "subject", limit=0)["groups"]) == 1
    assert len(q.facet_counts(conn, "subject", limit=10_000)["groups"]) == 4


def test_facet_counts_rejects_bad_arguments(conn):
    with pytest.raises(q.QueryError, match="group_by must be one of subject"):
        q.facet_counts(conn, "title")
    with pytest.raises(q.QueryError, match="group_by"):
        q.facet_counts(conn, "status_value")  # a column name is not a facet
    with pytest.raises(q.QueryError, match="scope must be one of drafts"):
        q.facet_counts(conn, "status", scope="everything")
    with pytest.raises(q.QueryError, match="changed_since"):
        q.facet_counts(conn, "status", scope="both", changed_since="2026-10-26")
    with pytest.raises(q.QueryError, match="changed_since"):
        q.facet_counts(conn, "status", changed_since="last tuesday")
    with pytest.raises(q.UnknownSessionError):
        q.facet_counts(conn, "status", session=3)
    # Case and padding are forgiven.
    assert q.facet_counts(conn, " Status ", scope="DRAFTS")["total"] == 3


def test_search_drafts_page_size_caps(conn):
    assert len(q.search_drafts(conn, limit=10_000)) == 3
    assert q.DRAFT_PAGE_MAX < q.DRAFT_PAGE_MAX_COMPACT <= q.MAX_SEARCH_LIMIT


def test_search_drafts_compact_rows(conn):
    rows = q.search_drafts(conn, compact=True)
    assert rows[0] == {
        "lc_identifier": "LC0005",
        "title": "Generally revise artificial intelligence laws",
        "draft_status": "(LC) Drafter Assigned",
        "draft_status_date": "2026-09-03T08:46:51",
        "subjects": ["Information Technology", "Privacy"],
        "drafter": "Pat Drafter",
        "requester": "Josh Kassmier",
        "url": "https://bills.legmt.gov/#/laws/bill/3/LC0005",
    }
    assert rows[1]["requester"] == "Department of Natural Resources"


def test_unresolved_requester_keeps_its_id(conn):
    # LC0005 in 2025 has no requester; nothing to resolve, block is None.
    assert q.get_bill(conn, "LC 5", 20251)["requester"] is None


def test_get_legislator_by_numeric_id(conn):
    out = q.get_legislator(conn, "33", 20271)
    assert out["profile"]["display_name"] == "Josh Kassmier"
    assert q.get_legislator(conn, "33", 20251) == {
        "error": "no legislator with id 33 in 20251; it is on the roster of session 20271"
    }
    assert q.get_legislator(conn, "999", 20271) == {
        "error": "no legislator with id 999 in 20271"
    }


def test_whats_new_validates_since_and_change_types(conn):
    with pytest.raises(q.QueryError, match="since"):
        q.whats_new(conn, "yesterday")
    with pytest.raises(q.QueryError, match="draft_retitled"):
        q.whats_new(conn, "2020-01-01", change_types=["draft_retitled"])
    assert q.whats_new(conn, "2020-01-01", change_types=["draft_title_changed"]) == []
    # An aware since is compared in UTC: the LC0005 entry is at 10:00Z.
    assert len(q.whats_new(conn, "2026-10-20T03:59:59-06:00", bill_key="LC5")) == 1
    assert q.whats_new(conn, "2026-10-20T04:00:01-06:00", bill_key="LC5") == []


def test_whats_new_follows_an_lc_across_introduction(conn):
    draft_events = q.whats_new(conn, "2020-01-01", bill_key="LC 5")
    assert [(e["bill_key"], e["change_type"]) for e in draft_events] == [
        ("LC0005", "draft_requested")
    ]
    introduced = q.whats_new(conn, "2020-01-01", bill_key="LC0012")
    assert [(e["bill_key"], e["change_type"]) for e in introduced] == [
        ("HB 12", "bill_introduced")
    ]


# --- match="word" --------------------------------------------------------


@pytest.fixture(scope="module")
def words(tmp_path_factory):
    """A session of drafts whose titles trap a substring match."""
    root = tmp_path_factory.mktemp("lcwords") / "data"
    titles = [
        "Revise mill levy election laws",                   # LC0001
        "Appropriate one million dollars for Miller Creek", # LC0002
        "Study TIF laws",                                   # LC0003
        "Revise artificial intelligence identification laws",  # LC0004
        "Generally revise AI laws",                         # LC0005
        "Revise rent paid credit",                          # LC0006
        "Regulate data centers",                            # LC0007
        "Regulate data  center siting",                     # LC0008 (two spaces)
        "Revise C++ and a.b and (x standards",              # LC0009
        "Revise axb standards",                             # LC0010
        "Revise water laws",                                # LC0011
    ]
    drafts = [
        _draft(n, t, "(LC) Drafter Assigned") for n, t in enumerate(titles, 1)
    ]
    # LC0011's title says nothing; only its subject carries the acronym.
    drafts[10] = drafts[10].model_copy(update={"subjects": ["TIF Districts"]})
    _write(root / "raw/20271/drafts.json", serialize_models(drafts))
    hb1 = CanonicalBill(
        key="HB 1", bill_type="HB", bill_number=1, session_ordinal=20271,
        api_bill_id=701, lc_identifier="LC0900", title="Revise TIF laws",
    )
    hb2 = hb1.model_copy(update={
        "key": "HB 2", "bill_number": 2, "api_bill_id": 702,
        "lc_identifier": "LC0901", "title": "Revise notification laws",
    })
    _write(root / "raw/20271/bills/HB-1.json", serialize_model(hb1))
    _write(root / "raw/20271/bills/HB-2.json", serialize_model(hb2))
    sessions = {
        "20271": {"name": "2027", "plane": "live", "coverage": ["bills"],
                  "last_scraped": "2026-10-23T00:00:00+00:00", "bill_count": 2,
                  "draft_count": len(drafts)},
    }
    _write(root / "sessions.json", json.dumps(sessions))
    build(root / "db" / "mt.db", root)
    c = sqlite3.connect(str(root / "db" / "mt.db"))
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _word(conn, *terms: str) -> list[str]:
    return _lcs(q.search_drafts(conn, query=list(terms), match="word"))


def test_word_match_rejects_the_substring_hits(words):
    # The default still finds them: this is what match="word" is for.
    assert _lcs(q.search_drafts(words, query="mill")) == ["LC0001", "LC0002"]
    assert _lcs(q.search_drafts(words, query="TIF")) == [
        "LC0003", "LC0004", "LC0011"
    ]
    assert _lcs(q.search_drafts(words, query="AI")) == ["LC0005", "LC0006"]

    assert _word(words, "mill") == ["LC0001"]  # not "million", not "Miller"
    assert _word(words, "AI") == ["LC0005"]  # not "paid"
    # Not "artificial" or "identification"; LC0011 matches on its subject,
    # since match changes how a term matches, not what it is matched against.
    assert _word(words, "TIF") == ["LC0003", "LC0011"]


def test_word_match_case_whitespace_and_prefix(words):
    assert _word(words, "tif") == _word(words, "TIF") == _word(words, "Tif")
    assert _word(words, "data center*") == ["LC0007", "LC0008"]
    assert _word(words, "data center") == ["LC0008"]  # across a double space
    assert _word(words, "data   center") == ["LC0008"]
    assert _word(words, "mill*") == ["LC0001", "LC0002"]
    # A list still means OR.
    assert _word(words, "mill", "AI") == ["LC0001", "LC0005"]


@pytest.mark.parametrize(
    "term, expected",
    [
        ("c++", ["LC0009"]),
        ("a.b", ["LC0009"]),  # the dot is literal: not "axb"
        ("(x", ["LC0009"]),
        ("[", []),
        ("\\", []),
        ("%", []),
    ],
)
def test_word_match_terms_are_literal(words, term, expected):
    assert _word(words, term) == expected


def test_word_match_keeps_total_paging_and_facets_consistent(words):
    assert q.count_drafts(words, "TIF") == 3
    assert q.count_drafts(words, "TIF", match="word") == 2
    page = q.search_drafts(words, "data center*", limit=1, match="word")
    assert _lcs(page) == ["LC0007"]
    page = q.search_drafts(words, "data center*", limit=1, offset=1, match="word")
    assert _lcs(page) == ["LC0008"]
    for terms in ("TIF", ["mill", "AI"], "data center*"):
        facets = q.facet_counts(words, "status", query=terms, match="word")
        assert facets["total"] == q.count_drafts(words, terms, match="word")
    # Bills in scope are matched the same way: "notification" is no TIF bill.
    assert q.facet_counts(words, "status", scope="bills", query="TIF")["total"] == 2
    assert q.facet_counts(
        words, "status", scope="bills", query="TIF", match="word"
    )["total"] == 1
    both = q.facet_counts(words, "status", scope="both", query="TIF", match="word")
    assert (both["drafts"], both["bills"]) == (2, 1)


def test_word_match_leaves_the_subject_filter_a_substring(words):
    assert _lcs(q.search_drafts(words, subject="distr", match="word")) == ["LC0011"]


def test_match_default_is_the_substring_behaviour(words):
    for terms in ("TIF", ["mill", "AI"], "%", None):
        assert q.search_drafts(words, terms) == q.search_drafts(
            words, terms, match="substring"
        )
        assert q.facet_counts(words, "subject", query=terms) == q.facet_counts(
            words, "subject", query=terms, match="substring"
        )


def test_match_rejects_unknown_values_and_wordless_terms(words):
    with pytest.raises(q.QueryError, match="match must be one of substring, word"):
        q.search_drafts(words, "TIF", match="regex")
    with pytest.raises(q.QueryError, match="match must be one of"):
        q.count_drafts(words, match="regex")  # even with no query
    with pytest.raises(q.QueryError, match="match must be one of"):
        q.facet_counts(words, "status", query="TIF", match="exact")
    with pytest.raises(q.QueryError, match="no word to match"):
        q.search_drafts(words, "*", match="word")
    assert q.count_drafts(words, "TIF", match=" Word ") == 2


def test_word_match_registers_itself_on_a_fresh_connection(words):
    path = words.execute("PRAGMA database_list").fetchone()["file"]
    fresh = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    fresh.row_factory = sqlite3.Row
    try:
        assert q.count_drafts(fresh, "TIF", match="word") == 2
    finally:
        fresh.close()
