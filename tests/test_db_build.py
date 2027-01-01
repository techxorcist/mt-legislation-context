"""Build-integration tests over a hand-built mini fixture data tree.

Two sessions (a live 20251 and an archive 20231 -- both present in the real
config/session.json so derivation's endDate lookups resolve), 3 bills total.
Asserts row counts, FK spot joins, progress JSON, FTS5 MATCH, meta, and an
idempotent rebuild.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from pipeline.db.build import (
    _SCHEMA_PATH,
    _session_id_for,
    _statute_ref_rows,
    _text_rows,
    build,
    person_key,
)
from pipeline.derive.changelog import CHANGE_TYPES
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


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _live_bill(number: int, *, subjects=None, title="An act") -> CanonicalBill:
    return CanonicalBill(
        key=f"HB {number}",
        bill_type="HB",
        bill_number=number,
        session_ordinal=20251,
        api_bill_id=700 + number,
        lc_identifier=f"LC{number:04d}",
        title=title,
        sponsor_id=1,
        subjects=subjects or [],
        actions=[
            CanonicalAction(
                id=number * 10 + 1,
                date="2025-01-05T00:00:00",
                description="Introduced",
                code="1",
                chamber="HOUSE",
                progress_category="In First House--Introduced",
            ),
            CanonicalAction(
                id=number * 10 + 2,
                date="2025-02-10T00:00:00",
                description="Third Reading Passed",
                result="BILL_PASSED",
                stage="First Chamber 3rd Reading Process",
                code="90",
                chamber="HOUSE",
            ),
        ],
    )


@pytest.fixture
def mini_tree(tmp_path) -> Path:
    data_root = tmp_path / "data"

    # --- live session 20251 --------------------------------------------
    root251 = data_root / "raw" / "20251"
    hb1 = _live_bill(1, subjects=["marijuana regulation"], title="Marijuana study")
    hb2 = _live_bill(2, title="General Appropriations Act")
    _write(root251 / "bills" / "HB-1.json", serialize_model(hb1))
    _write(root251 / "bills" / "HB-2.json", serialize_model(hb2))

    # one floor vote on HB 1 with three ballots (one excused-member yes)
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
            CanonicalBallot(legislator_id=3, vote="YES_EXCUSED"),
        ],
    )
    _write(root251 / "votes" / "HB-1.json", serialize_models([vote]))

    hearing = CanonicalHearing(
        id=9001,
        bill_key="HB 1",
        session_ordinal=20251,
        committee_id=40,
        committee_name="Appropriations",
        date="2025-01-20T08:00:00",
        location="Room 152",
    )
    _write(root251 / "hearings" / "HB-1.json", serialize_models([hearing]))

    legislators = [
        CanonicalLegislator(
            id=1,
            first_name="Jane",
            last_name="Doe",
            display_name="Jane Doe",
            party="R",
            chamber="HOUSE",
            district="HD 1",
        ),
        CanonicalLegislator(
            id=2,
            first_name="José",
            last_name="O'Brien",
            display_name="José O'Brien",
            party="D",
            chamber="HOUSE",
            district="HD 2",
        ),
    ]
    _write(root251 / "legislators.json", serialize_models(legislators))

    committees = [
        CanonicalCommittee(
            id=40,
            name="Appropriations",
            chamber="HOUSE",
            committee_type="standing",
            members=[
                CanonicalCommitteeMember(legislator_id=1, role="Chair"),
                CanonicalCommitteeMember(legislator_id=2, role="Member"),
            ],
        )
    ]
    _write(root251 / "committees.json", serialize_models(committees))

    # --- archive session 20231 (bills only) ----------------------------
    root231 = data_root / "raw" / "20231"
    archive_bill = CanonicalBill(
        key="HB 5",
        bill_type="HB",
        bill_number=5,
        session_ordinal=20231,
        api_bill_id="LC0005",
        lc_identifier="LC0005",
        title="Archive act",
        sponsor_id=99,
        actions=[
            CanonicalAction(
                id="1@2022#0",
                date="2023-01-05T00:00:00",
                description="Introduced",
                code="1",
                progress_category="In First House--Introduced",
                vote_yes=60,
                vote_no=40,
            )
        ],
    )
    _write(root231 / "bills" / "HB-5.json", serialize_model(archive_bill))

    sessions = {
        "20251": {
            "name": "2025 Regular Session",
            "plane": "live",
            "coverage": ["bills", "actions", "votes", "ballots", "hearings"],
            "last_scraped": "2026-07-05T00:00:00+00:00",
            "bill_count": 2,
        },
        "20231": {
            "name": "68th Regular Session",
            "plane": "archive",
            "coverage": ["bills", "actions"],
            "last_scraped": "2026-07-05T00:00:00+00:00",
            "bill_count": 1,
        },
    }
    _write(data_root / "sessions.json", json.dumps(sessions, indent=2) + "\n")
    return data_root


def _counts_and_query(db_path: Path):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def test_person_key_ascii_fold():
    assert person_key("José", "O'Brien") == "jose-obrien"
    assert person_key("Bob", "Keenan") == "bob-keenan"


def test_build_row_counts(mini_tree):
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)

    def n(sql):
        return conn.execute(sql).fetchone()[0]

    assert n("SELECT COUNT(*) FROM sessions") == 2
    assert n("SELECT COUNT(*) FROM bills") == 3
    assert n("SELECT COUNT(*) FROM legislators") == 2
    assert n("SELECT COUNT(*) FROM committees") == 1
    assert n("SELECT COUNT(*) FROM committee_members") == 2
    assert n("SELECT COUNT(*) FROM votes") == 1
    assert n("SELECT COUNT(*) FROM ballots") == 3
    assert n("SELECT COUNT(*) FROM hearings") == 1
    # actions: 2 (HB1) + 2 (HB2) + 1 (archive HB5) = 5
    assert n("SELECT COUNT(*) FROM actions") == 5
    conn.close()


def test_fk_spot_joins(mini_tree):
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)

    # ballot -> legislator join resolves party
    rows = conn.execute(
        """
        SELECT b.choice, l.party, l.display_name
        FROM ballots b
        JOIN legislators l
          ON l.session_ordinal = b.session_ordinal AND l.id = b.legislator_id
        ORDER BY b.legislator_id
        """
    ).fetchall()
    assert [(r["choice"], r["party"]) for r in rows] == [("YES", "R"), ("NO", "D")]

    # action -> bill join
    row = conn.execute(
        """
        SELECT COUNT(*) AS c FROM actions a
        JOIN bills b ON b.session_ordinal = a.session_ordinal
                    AND b.bill_key = a.bill_key
        WHERE b.bill_key = 'HB 1' AND b.session_ordinal = 20251
        """
    ).fetchone()
    assert row["c"] == 2

    # archive action carries vote_yes/vote_no, and no live-plane result/stage
    arch = conn.execute(
        "SELECT vote_yes, vote_no, result, stage FROM actions WHERE session_ordinal=20231"
    ).fetchone()
    assert (arch["vote_yes"], arch["vote_no"]) == (60, 40)
    assert (arch["result"], arch["stage"]) == (None, None)

    # live action carries the August 2026 result and stage
    live = conn.execute(
        "SELECT result, stage FROM actions WHERE session_ordinal=20251 AND action_id='12'"
    ).fetchone()
    assert (live["result"], live["stage"]) == ("BILL_PASSED", "First Chamber 3rd Reading Process")
    conn.close()


def test_derived_columns_and_party_tally(mini_tree):
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)

    bill = conn.execute(
        "SELECT * FROM bills WHERE session_ordinal=20251 AND bill_key='HB 1'"
    ).fetchone()
    # HB 1 is in the config budgetBills list -> classified as a budget bill.
    assert bill["derived_bill_type"] == "budget bill"
    assert bill["status_label"] is not None
    progress = json.loads(bill["progress"])
    assert isinstance(progress, list) and progress
    assert all("step" in s and "status" in s for s in progress)

    vote = conn.execute("SELECT * FROM votes").fetchone()
    # effective yes includes the YES_EXCUSED ballot; the variant column
    # records it distinctly
    assert (vote["yes"], vote["no"]) == (2, 1)
    assert (vote["yes_excused"], vote["no_vote"], vote["abstained"]) == (1, 0, 0)
    assert (vote["gop_yes"], vote["dem_no"]) == (1, 1)  # R=YES, D=NO
    assert vote["source"] == "floor"
    conn.close()


def test_fts_match(mini_tree):
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)
    rows = conn.execute(
        "SELECT bill_key FROM bills_fts WHERE bills_fts MATCH 'marijuana'"
    ).fetchall()
    keys = {r["bill_key"] for r in rows}
    assert "HB 1" in keys
    conn.close()


def test_meta_populated(mini_tree):
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)
    meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    assert meta["schema_version"] == "7"
    assert "built_at" in meta
    assert "git_commit" in meta
    assert "last_scraped_20251" in meta
    assert "last_scraped_20231" in meta
    conn.close()


def test_idempotent_rebuild(mini_tree):
    db_path = mini_tree / "db" / "mt.db"
    counts1 = build(db_path, mini_tree)
    # capture derived query results
    conn = _counts_and_query(db_path)
    bills1 = conn.execute(
        "SELECT bill_key, progress, status_label FROM bills ORDER BY bill_key"
    ).fetchall()
    bills1 = [tuple(r) for r in bills1]
    conn.close()

    counts2 = build(db_path, mini_tree)
    conn = _counts_and_query(db_path)
    bills2 = conn.execute(
        "SELECT bill_key, progress, status_label FROM bills ORDER BY bill_key"
    ).fetchall()
    bills2 = [tuple(r) for r in bills2]
    conn.close()

    assert counts1 == counts2
    assert bills1 == bills2


def test_empty_optional_tables(mini_tree):
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)
    assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM changelog").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM bill_texts_fts").fetchone()[0] == 0
    conn.close()


# --- staff, drafter, carrier (#71) -----------------------------------------


def _add_people(data_root: Path) -> None:
    """Give the mini tree a staff roster and people on its bills: HB 1 drafted
    by a known staff member and carried by legislator 2; HB 2 drafted by an id
    absent from the roster; the archive bill drafted by an inline entity."""
    r251 = data_root / "raw" / "20251"
    staff = [
        CanonicalStaffMember(
            id=58, display_name="Julie Johnson", first_name="Julie",
            last_name="Johnson", title="Legislative Attorney",
            start_date="2012-01-11",
        ),
        CanonicalStaffMember(
            id=127, display_name="Jameson Walker", title="Legislative Attorney"
        ),
        CanonicalStaffMember(
            id=1301, display_name="Jameson Walker", title="Legislative Attorney"
        ),
    ]
    _write(r251 / "staff.json", serialize_models(staff))
    hb1 = _live_bill(1, subjects=["marijuana regulation"], title="Marijuana study")
    hb1 = hb1.model_copy(update={
        "drafter_staff_id": 58, "carrier_id": 2, "fiscal_analyst_staff_id": 1301,
        "requester_type": "NON_STANDING_COMMITTEE", "requester_id": 40,
    })
    _write(r251 / "bills" / "HB-1.json", serialize_model(hb1))
    hb2 = _live_bill(2, title="General Appropriations Act").model_copy(
        update={"drafter_staff_id": 4242}
    )
    _write(r251 / "bills" / "HB-2.json", serialize_model(hb2))

    r231 = data_root / "raw" / "20231"
    _write(
        r231 / "staff.json",
        serialize_models([
            CanonicalStaffMember(id=14261, display_name="Joe Kolman")
        ]),
    )
    hb5_path = r231 / "bills" / "HB-5.json"
    hb5 = CanonicalBill.model_validate_json(hb5_path.read_text())
    _write(hb5_path, serialize_model(hb5.model_copy(update={"drafter_staff_id": 14261})))


def test_staff_table_loads_and_bills_join_to_drafter(mini_tree):
    _add_people(mini_tree)
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)
    rows = conn.execute(
        "SELECT session_ordinal, id, display_name, title FROM staff"
        " ORDER BY session_ordinal, id"
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        (20231, 14261, "Joe Kolman", None),
        (20251, 58, "Julie Johnson", "Legislative Attorney"),
        (20251, 127, "Jameson Walker", "Legislative Attorney"),
        (20251, 1301, "Jameson Walker", "Legislative Attorney"),
    ]
    # No email column exists anywhere in the staff table.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(staff)")}
    assert not any("mail" in c for c in cols)

    joined = conn.execute(
        "SELECT b.bill_key, s.display_name, b.carrier_id, b.fiscal_analyst_staff_id,"
        " b.requester_type, b.requester_id"
        " FROM bills b JOIN staff s ON s.session_ordinal = b.session_ordinal"
        " AND s.id = b.drafter_staff_id ORDER BY b.session_ordinal, b.bill_key"
    ).fetchall()
    assert [tuple(r) for r in joined] == [
        ("HB 5", "Joe Kolman", None, None, None, None),
        ("HB 1", "Julie Johnson", 2, 1301, "NON_STANDING_COMMITTEE", 40),
    ]
    conn.close()


def test_dangling_drafter_id_still_builds_and_get_bill_keeps_id(mini_tree):
    from mcp_server import queries as q

    _add_people(mini_tree)
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)
    assert conn.execute(
        "SELECT drafter_staff_id FROM bills WHERE bill_key = 'HB 2'"
    ).fetchone()[0] == 4242
    out = q.get_bill(conn, "HB 2", session=20251)
    assert out["drafter"] == {"id": 4242, "name": None, "title": None}
    conn.close()


def test_build_without_staff_file_leaves_staff_empty(mini_tree):
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)
    assert conn.execute("SELECT COUNT(*) FROM staff").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM bills WHERE drafter_staff_id IS NOT NULL"
    ).fetchone()[0] == 0
    conn.close()


def _write_documents_fixture(data_root: Path) -> list[dict]:
    """Write a 20251 documents index + its markdown, returning the index.

    Four documents in deliberate order: two with committed text, one image-scan
    ``suspect`` with no text_path, and one whose text_path points at a file that
    is not on disk (the pre-2023 packs are release assets, so this is the normal
    state of an unfetched session). Only the two with present files may reach
    ``bill_texts_fts``, and index order must be the FTS insertion order.
    """
    index = [
        {
            "bill_key": "HB 1", "doc_type": "bill_text", "version_label": "1",
            "api_document_id": 3001, "file_name": "HB0001_1.pdf",
            "md5": "a" * 32, "text_path": "text/20251/HB-1/HB0001_1.md",
            "extracted_at": "2026-07-05T00:00:00+00:00", "extraction": "ok",
        },
        {
            "bill_key": "HB 1", "doc_type": "fiscal_note", "version_label": "1",
            "api_document_id": 3002, "file_name": "HB0001_fn.pdf",
            "md5": "b" * 32, "text_path": None,
            "extracted_at": "2026-07-05T00:00:00+00:00", "extraction": "suspect",
        },
        {
            "bill_key": "HB 2", "doc_type": "bill_text", "version_label": "X",
            "api_document_id": 3003, "file_name": "HB0002_X.pdf",
            "md5": "c" * 32, "text_path": "text/20251/HB-2/HB0002_X.md",
            "extracted_at": "2026-07-05T00:00:00+00:00", "extraction": "ok",
        },
        {
            "bill_key": "HB 2", "doc_type": "amendment", "version_label": "HB0002.001",
            "api_document_id": 3004, "file_name": "HB0002.001.pdf",
            "md5": "d" * 32, "text_path": "text/20251/HB-2/HB0002.001.md",
            "extracted_at": "2026-07-05T00:00:00+00:00", "extraction": "ok",
        },
    ]
    _write(data_root / "raw" / "20251" / "documents-index.json", json.dumps(index))
    _write(
        data_root / "text" / "20251" / "HB-1" / "HB0001_1.md",
        "# HB 1\n\nAn act concerning appropriations for hydroelectric works.\n",
    )
    _write(
        data_root / "text" / "20251" / "HB-2" / "HB0002_X.md",
        "# HB 2\n\nGeneral appropriations, as amended by the senate.\n",
    )
    # HB0002.001.md is deliberately NOT written.
    return index


def test_documents_and_text_loaded(mini_tree):
    """Every index entry becomes a documents row; only ones whose text file is
    present become bill_texts_fts rows, in index order."""
    _write_documents_fixture(mini_tree)
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)

    docs = conn.execute(
        "SELECT api_document_id, extraction, text_path FROM documents "
        "ORDER BY api_document_id"
    ).fetchall()
    assert [d["api_document_id"] for d in docs] == ["3001", "3002", "3003", "3004"]
    assert [d["extraction"] for d in docs] == ["ok", "suspect", "ok", "ok"]
    assert docs[1]["text_path"] is None

    texts = conn.execute(
        "SELECT rowid, bill_key, content, session_ordinal, doc_type, version_label "
        "FROM bill_texts_fts ORDER BY rowid"
    ).fetchall()
    assert [(t["rowid"], t["bill_key"], t["version_label"]) for t in texts] == [
        (1, "HB 1", "1"),
        (2, "HB 2", "X"),
    ]
    assert all(t["session_ordinal"] == 20251 for t in texts)
    assert "hydroelectric" in texts[0]["content"]
    # The session's rowid run is recorded for the text search (issue #14);
    # a session with no text rows records none.
    spans = dict(
        conn.execute("SELECT key, value FROM meta WHERE key LIKE 'text_rowids_%'").fetchall()
    )
    assert spans == {"text_rowids_20251": "1,2"}

    hits = conn.execute(
        "SELECT bill_key FROM bill_texts_fts WHERE bill_texts_fts MATCH 'hydroelectric'"
    ).fetchall()
    assert [h["bill_key"] for h in hits] == ["HB 1"]
    conn.close()


def test_streamed_text_insert_matches_materialized_insert(mini_tree):
    """The streamed bill_texts_fts insert is row-for-row (and rowid-for-rowid,
    and index-block-for-index-block) what one materialized executemany produced.

    This is the byte-stability guarantee for archive sessions: the FTS shadow
    tables are the on-disk index, so comparing them catches any drift in rowid
    assignment or insertion order that a row-value comparison would miss.
    """
    index = _write_documents_fixture(mini_tree)
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)

    # Reference DB: the pre-batching shape -- accumulate every row into one list,
    # then a single executemany.
    ref_path = mini_tree / "db" / "ref.db"
    ref = sqlite3.connect(str(ref_path))
    ref.executescript(_SCHEMA_PATH.read_text(encoding="utf-8"))
    text_rows = []
    for d in index:
        text_path = d.get("text_path")
        if text_path:
            resolved = (mini_tree / text_path).resolve()
            if resolved.exists():
                text_rows.append(
                    (
                        d.get("bill_key"),
                        resolved.read_text(encoding="utf-8"),
                        20251,
                        d.get("doc_type"),
                        d.get("version_label"),
                    )
                )
    ref.executemany(
        "INSERT INTO bill_texts_fts "
        "(bill_key, content, session_ordinal, doc_type, version_label) "
        "VALUES (?,?,?,?,?)",
        text_rows,
    )
    ref.commit()

    built = sqlite3.connect(str(db_path))
    for sql in (
        "SELECT rowid, * FROM bill_texts_fts",
        "SELECT * FROM bill_texts_fts_data",
        "SELECT * FROM bill_texts_fts_idx",
        "SELECT * FROM bill_texts_fts_docsize",
    ):
        assert built.execute(sql).fetchall() == ref.execute(sql).fetchall(), sql
    built.close()
    ref.close()


def test_text_rows_reads_one_document_at_a_time(mini_tree, monkeypatch):
    """_text_rows is lazy: nothing is read until iterated, and each step holds
    exactly one document's text. This is the property that bounds peak RSS."""
    index = _write_documents_fixture(mini_tree)

    reads: list[str] = []
    real_read_text = Path.read_text

    def counting_read_text(self, *args, **kwargs):
        reads.append(self.name)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)

    rows = _text_rows(index, mini_tree, 20251)
    assert isinstance(rows, Iterator)
    assert reads == []  # constructing the generator reads nothing

    first = next(rows)
    assert first[0] == "HB 1"
    assert reads == ["HB0001_1.md"]  # and only the first document

    rest = list(rows)
    assert [r[0] for r in rest] == ["HB 2"]
    assert reads == ["HB0001_1.md", "HB0002_X.md"]


def test_each_document_names_its_own_text_row(mini_tree):
    """Including two that share a bill, type and label, and around documents
    with no text or a missing file."""
    index_path = mini_tree / "raw" / "20251" / "documents-index.json"
    docs = []
    for doc_id, name in enumerate(["a", None, "missing", "b", "c"], 9001):
        rel = f"text/20251/HB-1/bill_text/rowid-{name}.md" if name else None
        if name in ("a", "b", "c"):
            (mini_tree / rel).parent.mkdir(parents=True, exist_ok=True)
            (mini_tree / rel).write_text(f"text {name}", encoding="utf-8")
        docs.append({"bill_key": "HB 1", "doc_type": "bill_text", "version_label": "1",
                     "api_document_id": doc_id, "file_name": "x.pdf", "text_path": rel})
    index_path.write_text(json.dumps(docs), encoding="utf-8")
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)
    got = {
        r["api_document_id"]: r["content"]
        for r in conn.execute(
            "SELECT d.api_document_id, t.content FROM documents d"
            " LEFT JOIN bill_texts_fts t ON t.rowid = d.text_rowid"
            " WHERE d.session_ordinal = 20251"
        )
    }
    conn.close()
    assert got == {"9001": "text a", "9002": None, "9003": None,
                   "9004": "text b", "9005": "text c"}


def test_every_change_type_loads(mini_tree):
    """schema.sql repeats CHANGE_TYPES in a CHECK. A type the scrape can write
    but the table refuses fails the build of every commit after the first such
    entry is committed (draft_drafter_changed, 2026-12-23)."""
    changelog = mini_tree / "changelog" / "20251.jsonl"
    changelog.parent.mkdir(parents=True, exist_ok=True)
    changelog.write_text(
        "".join(
            json.dumps(
                {
                    "ts": "2026-12-23T00:00:00+00:00",
                    "session_ordinal": 20251,
                    "bill_key": "HB 1",
                    "change_type": change_type,
                    "summary": "s",
                    "detail": {},
                }
            )
            + "\n"
            for change_type in CHANGE_TYPES
        ),
        encoding="utf-8",
    )
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)
    loaded = [r["change_type"] for r in conn.execute("SELECT change_type FROM changelog")]
    conn.close()
    assert sorted(loaded) == sorted(CHANGE_TYPES)


def test_changelog_loaded_if_present(mini_tree):
    # drop a changelog jsonl and confirm build loads it
    changelog = mini_tree / "changelog" / "20251.jsonl"
    changelog.parent.mkdir(parents=True, exist_ok=True)
    changelog.write_text(
        json.dumps(
            {
                "ts": "2026-07-05T00:00:00+00:00",
                "session_ordinal": 20251,
                "bill_key": "HB 1",
                "change_type": "action_added",
                "summary": "Third Reading Passed",
                "detail": {"action_id": "12"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)
    row = conn.execute("SELECT * FROM changelog").fetchone()
    assert row["change_type"] == "action_added"
    assert row["bill_key"] == "HB 1"
    assert json.loads(row["detail"])["action_id"] == "12"
    conn.close()


def test_committee_dedup_standing_wins_regardless_of_order(tmp_path):
    """Colliding committee ids: the standing committee wins even when it is
    loaded AFTER the non-standing one (no reliance on upstream ordering)."""
    data_root = tmp_path / "data"
    root = data_root / "raw" / "20251"
    _write(root / "bills" / "HB-1.json", serialize_model(_live_bill(1)))

    # id 7 collides: non_standing listed FIRST, standing SECOND.
    committees = [
        CanonicalCommittee(
            id=7, name="Interim Oversight Council", chamber="HOUSE",
            committee_type="non_standing",
            members=[CanonicalCommitteeMember(legislator_id=1, role="Member")],
        ),
        CanonicalCommittee(
            id=7, name="(H) Appropriations", chamber="HOUSE",
            committee_type="standing",
            members=[CanonicalCommitteeMember(legislator_id=1, role="Chair")],
        ),
    ]
    _write(root / "committees.json", serialize_models(committees))
    _write(
        root / "legislators.json",
        serialize_models([
            CanonicalLegislator(
                id=1, first_name="Jane", last_name="Doe", display_name="Jane Doe",
                party="R", chamber="HOUSE", district="HD 1",
            )
        ]),
    )
    sessions = {
        "20251": {
            "name": "2025 Regular Session", "plane": "live",
            "coverage": ["bills", "actions", "committees"],
            "last_scraped": "2026-07-05T00:00:00+00:00", "bill_count": 1,
        }
    }
    _write(data_root / "sessions.json", json.dumps(sessions, indent=2) + "\n")

    db_path = data_root / "db" / "mt.db"
    build(db_path, data_root)
    conn = _counts_and_query(db_path)
    row = conn.execute(
        "SELECT name, committee_type FROM committees WHERE session_ordinal=20251 "
        "AND id=7"
    ).fetchone()
    assert row["committee_type"] == "standing"
    assert row["name"] == "(H) Appropriations"
    # The standing committee's member role is the one kept, too.
    mrole = conn.execute(
        "SELECT role FROM committee_members WHERE session_ordinal=20251 "
        "AND committee_id=7 AND legislator_id=1"
    ).fetchone()["role"]
    assert mrole == "Chair"
    conn.close()


def test_annotations_merged_into_bills_column(mini_tree):
    """A data/annotations/*.yml overlay lands in bills.annotations as JSON;
    .disabled files are ignored; bills without an annotation stay NULL."""
    ann_dir = mini_tree / "annotations"
    ann_dir.mkdir(parents=True, exist_ok=True)
    (ann_dir / "hb1.yml").write_text(
        "session: 20251\n"
        "identifier: hb1\n"  # tolerant key: normalizes to 'HB 1'
        "explanation: Landmark marijuana study bill.\n"
        "tags: [cannabis, study]\n"
        "is_key_bill: true\n"
        "category: health\n",
        encoding="utf-8",
    )
    # A disabled example must be ignored.
    (ann_dir / "example.yml.disabled").write_text(
        "session: 20251\nidentifier: HB 2\nexplanation: SHOULD NOT LOAD\n",
        encoding="utf-8",
    )

    db_path = mini_tree / "db" / "mt.db"
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)

    hb1 = conn.execute(
        "SELECT annotations FROM bills WHERE session_ordinal=20251 AND bill_key='HB 1'"
    ).fetchone()["annotations"]
    ann = json.loads(hb1)
    assert ann["is_key_bill"] is True
    assert ann["category"] == "health"
    assert ann["tags"] == ["cannabis", "study"]
    assert "marijuana" in ann["explanation"].lower()

    # HB 2 had only a disabled annotation -> NULL.
    hb2 = conn.execute(
        "SELECT annotations FROM bills WHERE session_ordinal=20251 AND bill_key='HB 2'"
    ).fetchone()["annotations"]
    assert hb2 is None
    conn.close()


def test_session_id_comes_from_the_live_entry_not_only_active():
    """During the interim both 2025 and 2027 are live-plane sessions with
    their own API ids; before this, only the active ordinal got one and 2025
    would have gone NULL the day active moved to 2027. Archive sessions have
    no live id, and a config without per-session ids still resolves active."""
    cfg = {
        "active": {"sessionId": 3, "sessionOrdinal": 20271, "legislatureOrdinal": 70},
        "sessions": {
            "20231": {"plane": "archive"},
            "20251": {"plane": "live", "sessionId": 2},
            "20271": {"plane": "live", "sessionId": 3},
        },
    }
    assert _session_id_for(20251, cfg) == 2
    assert _session_id_for(20271, cfg) == 3
    assert _session_id_for(20231, cfg) is None
    legacy = {"active": {"sessionId": 2, "sessionOrdinal": 20251}, "sessions": {"20251": {}}}
    assert _session_id_for(20251, legacy) == 2
    assert _session_id_for(20231, legacy) is None


# --- bill_statute_refs ---------------------------------------------------------

_STATUTE_BILL_V1 = (
    "A BILL FOR AN ACT ENTITLED: “AN ACT REVISING LAWS; AMENDING SECTIONS 10-1-101 AND "
    "2-6-1006, MCA; AND REPEALING SECTION 47-1-120, MCA.”\n\n"
    "BE IT ENACTED BY THE LEGISLATURE OF THE STATE OF MONTANA:\n\n"
    "**Section 1.** Section 2-6-1006, MCA, is amended to read:\n\n"
    "**Section 2.** Section 10-1-101, MCA, is amended to read:\n\n"
    "**Section 3.** Section 2-15-116, MCA, is amended to read:\n\n"
    "<u>NEW SECTION.</u> **Section 4. Effective date.** [This act] is effective July 1, 2025.\n"
)
_STATUTE_BILL_V2 = (
    "A BILL FOR AN ACT ENTITLED: “AN ACT REVISING LAWS; AMENDING SECTION 2-6-1006, MCA.”\n\n"
    "BE IT ENACTED BY THE LEGISLATURE OF THE STATE OF MONTANA:\n\n"
    "**Section 1.** Section 2-6-1006, MCA, is amended to read:\n"
)


@pytest.fixture
def statute_index(tmp_path) -> tuple[list[dict], Path]:
    """A documents index exercising every way a document is or is not read:
    two readable bill_text versions, a suspect scan with no text, a text_path
    whose file is absent (unfetched pack), a version with nothing to find, and
    a non-bill_text document that mentions an amendment."""
    data_root = tmp_path / "data"

    def doc(bill_key, version, doc_type="bill_text", text=None, path=True, extraction="ok"):
        text_path = None
        if path:
            text_path = f"text/20251/{bill_key.replace(' ', '-')}/{doc_type}/{version}.md"
            if text is not None:
                _write(data_root / text_path, text)
        return {
            "bill_key": bill_key, "doc_type": doc_type, "version_label": version,
            "api_document_id": 1, "text_path": text_path, "extraction": extraction,
        }

    index = [
        doc("SB 9", "1", text=_STATUTE_BILL_V2),
        doc("HB 7", "2", text=_STATUTE_BILL_V2),
        doc("HB 7", "1", text=_STATUTE_BILL_V1),
        doc("HB 7", "X", path=False, extraction="suspect"),
        doc("HB 7", "3", text=None),                      # text file not on disk
        doc("HB 8", "1", text="A JOINT RESOLUTION.\n"),   # nothing to find
        doc("HB 7", "A1", doc_type="amendment",
            text="**Section 9.** Section 3-1-101, MCA, is amended to read:\n"),
    ]
    return index, data_root


def test_statute_ref_rows(statute_index):
    index, data_root = statute_index
    rows = _statute_ref_rows(index, data_root, 20251)
    assert rows == [
        (20251, "HB 7", "1", "2-6-1006", 2, "amend", "title+body", "regex_v1"),
        (20251, "HB 7", "1", "2-15-116", 2, "amend", "body", "regex_v1"),
        (20251, "HB 7", "1", "10-1-101", 10, "amend", "title+body", "regex_v1"),
        (20251, "HB 7", "1", "47-1-120", 47, "repeal", "title", "regex_v1"),
        (20251, "HB 7", "2", "2-6-1006", 2, "amend", "title+body", "regex_v1"),
        (20251, "SB 9", "1", "2-6-1006", 2, "amend", "title+body", "regex_v1"),
    ]


def test_statute_ref_rows_empty_cases(statute_index):
    index, data_root = statute_index
    assert _statute_ref_rows([], data_root, 20251) == []
    # Sessions before the validated document format are left unread.
    assert _statute_ref_rows(index, data_root, 20211) == []
    # Unreadable documents alone yield nothing rather than raising.
    unreadable = [d for d in index if d["version_label"] in ("X", "3")]
    assert _statute_ref_rows(unreadable, data_root, 20251) == []


def test_build_loads_statute_refs(mini_tree, statute_index):
    index, src_root = statute_index
    for d in index:
        if d["text_path"] and (src_root / d["text_path"]).exists():
            _write(mini_tree / d["text_path"], (src_root / d["text_path"]).read_text())
    _write(mini_tree / "raw" / "20251" / "documents-index.json", json.dumps(index))
    db_path = mini_tree / "db" / "mt.db"
    counts = build(db_path, mini_tree)
    assert counts["bill_statute_refs"] == 6
    conn = _counts_and_query(db_path)
    shared = conn.execute(
        "SELECT section, COUNT(DISTINCT bill_key) AS n FROM bill_statute_refs "
        "WHERE session_ordinal = ? GROUP BY section HAVING n >= 2",
        (20251,),
    ).fetchall()
    assert [(r["section"], r["n"]) for r in shared] == [("2-6-1006", 2)]
    first = conn.execute("SELECT rowid, * FROM bill_statute_refs ORDER BY rowid").fetchall()
    conn.close()

    # Rebuilding gives the same rows in the same order.
    build(db_path, mini_tree)
    conn = _counts_and_query(db_path)
    again = conn.execute("SELECT rowid, * FROM bill_statute_refs ORDER BY rowid").fetchall()
    conn.close()
    assert [tuple(r) for r in again] == [tuple(r) for r in first]
