-- SQLite schema for the derived Montana legislation database.
--
-- This file is executed fresh on every build (pipeline/db/build.py starts from a
-- new empty file; there are no migrations). All derived columns are produced by
-- pipeline/derive/orchestrate.derive_bill -- build.py never re-implements logic.
--
-- Cross-session identity: `session_ordinal` scopes almost every row. Vote ids
-- collide across the floor/committee namespaces, so `votes`/`ballots` carry a
-- composite (session_ordinal, vote_id, source) key. `api_bill_id` is TEXT
-- because it is an int on the live plane and a draft string on the archive plane.

PRAGMA foreign_keys = OFF;

CREATE TABLE sessions (
    ordinal       INTEGER PRIMARY KEY,
    session_id    INTEGER,
    name          TEXT,
    plane         TEXT CHECK(plane IN ('live','archive')),
    coverage      TEXT,   -- JSON array
    last_scraped  TEXT,
    bill_count    INTEGER
);

CREATE TABLE legislators (
    session_ordinal INTEGER,
    id              INTEGER,
    person_key      TEXT,   -- lowercase `first-last` slug for cross-session linking
    display_name    TEXT,
    first_name      TEXT,
    last_name       TEXT,
    party           TEXT,
    chamber         TEXT,
    district        TEXT,
    PRIMARY KEY (session_ordinal, id)
);

CREATE TABLE bills (
    session_ordinal       INTEGER,
    bill_key              TEXT,
    bill_number           INTEGER,
    bill_type             TEXT,
    derived_bill_type     TEXT,   -- from pipeline.derive.progress.bill_type_for
    title                 TEXT,
    sponsor_id            INTEGER,
    lc_identifier         TEXT,
    api_bill_id           TEXT,   -- TEXT: int|str across planes
    chapter_number        TEXT,
    subjects              TEXT,   -- JSON array
    vote_requirements     TEXT,   -- JSON array
    status_key            TEXT,
    status_label          TEXT,
    status                TEXT,
    status_at_session_end TEXT,
    progress              TEXT,   -- JSON list of step dicts
    annotations           TEXT,   -- JSON curation overlay from data/annotations/ (or NULL)
    -- #71 (schema 2). The staff ids join `staff` per session; carrier_id and
    -- sponsor_id join `legislators`. requester_id is typed by requester_type
    -- (a committee, legislator, agency...) and must NEVER be joined to staff.
    drafter_staff_id        INTEGER,
    fiscal_analyst_staff_id INTEGER,
    carrier_id              INTEGER,
    requester_type          TEXT,
    requester_id            INTEGER,
    PRIMARY KEY (session_ordinal, bill_key)
);

-- Unintroduced Legislative Council drafts ("LCs"), one row per LC per
-- session, from data/raw/<ordinal>/drafts.json (live plane only). An LC that
-- is introduced leaves this table and appears in `bills` with the same
-- lc_identifier, so the LC is the identity that spans both.
CREATE TABLE drafts (
    session_ordinal         INTEGER,
    lc_identifier           TEXT,   -- "LC0003"
    api_bill_id             TEXT,
    title                   TEXT,
    sponsor_id              INTEGER,
    requester_type          TEXT,
    requester_id            INTEGER,
    drafter_staff_id        INTEGER,
    fiscal_analyst_staff_id INTEGER,
    subjects                TEXT,   -- JSON array
    draft_status            TEXT,
    draft_status_date       TEXT,
    actions                 TEXT,   -- JSON list of {id, date, description, code}
    PRIMARY KEY (session_ordinal, lc_identifier)
);

-- Legislature staff (bill drafters, fiscal analysts), one row per upstream id
-- per session (#71). Live sessions: the whole /legislators/v1/staffMembers
-- table, unfiltered and NOT de-duplicated (the API re-registers people under
-- new ids, so match people on display_name, not id). Archive sessions: rows
-- synthesised from the drafters inlined on bills (title NULL). No email.
-- Who requested a bill or draft, by name (live plane): one row per
-- (requester_type, requester_id) the session's bills and drafts carry,
-- resolved by the scrape (requesters.json). The id space depends on the type
-- (legislator / organization / committee), so ids repeat across types.
CREATE TABLE requesters (
    session_ordinal INTEGER,
    type            TEXT,
    id              INTEGER,
    name            TEXT,
    party           TEXT,
    district        TEXT,
    chamber         TEXT,
    PRIMARY KEY (session_ordinal, type, id)
);

CREATE TABLE staff (
    session_ordinal INTEGER,
    id              INTEGER,
    display_name    TEXT,
    first_name      TEXT,
    last_name       TEXT,
    title           TEXT,
    chamber         TEXT,
    start_date      TEXT,
    end_date        TEXT,
    PRIMARY KEY (session_ordinal, id)
);

CREATE TABLE actions (
    session_ordinal INTEGER,
    bill_key        TEXT,
    action_id       TEXT,
    seq             INTEGER,   -- order within the bill
    date            TEXT,
    description     TEXT,
    code            TEXT,
    chamber         TEXT,
    committee_id    INTEGER,
    vote_yes        INTEGER,
    vote_no         INTEGER,
    flags           TEXT,      -- JSON of matched flags
    matched         INTEGER,
    is_major        INTEGER,   -- convenience from flags.isMajor
    result          TEXT,      -- live plane, Aug 2026+: outcome enum (BILL_PASSED, ...)
    stage           TEXT,      -- live plane, Aug 2026+: record-level billProgressCategory
    legacy_key      TEXT,      -- the actions.json key (description, result) was translated to; NULL on a direct match
    correction      TEXT,      -- JSON: an #44 correction decided on this row (id, upstream_result, applied, evidence, review)
    progress_category TEXT,    -- resolved category the bill status derives from (legacy table by key and house, or the archive API's own)
    PRIMARY KEY (session_ordinal, bill_key, action_id)
);

CREATE TABLE votes (
    session_ordinal          INTEGER,
    vote_id                  TEXT,
    bill_key                 TEXT,
    source                   TEXT CHECK(source IN ('floor','committee')),
    motion                   TEXT,
    date                     TEXT,
    chamber                  TEXT,
    -- yes/no are effective totals matching the official bills.legmt.gov
    -- presentation: yes includes yes_by_proxy + yes_excused, no includes
    -- no_by_proxy + no_excused + no_vote. The variant columns below are the
    -- distinct "of which" counts; abstained counts toward neither total.
    yes                      INTEGER,
    no                       INTEGER,
    absent                   INTEGER,
    excused                  INTEGER,
    other                    INTEGER,
    yes_by_proxy             INTEGER,
    no_by_proxy              INTEGER,
    yes_excused              INTEGER,
    no_excused               INTEGER,
    abstained                INTEGER,
    no_vote                  INTEGER,
    gop_yes                  INTEGER,
    gop_no                   INTEGER,
    dem_yes                  INTEGER,
    dem_no                   INTEGER,
    threshold_required       TEXT,
    passed                   INTEGER,
    motion_passed_overridden INTEGER,
    bill_status_id           TEXT,
    PRIMARY KEY (session_ordinal, vote_id, source)
);

CREATE TABLE ballots (
    session_ordinal INTEGER,
    vote_id         TEXT,
    source          TEXT,
    legislator_id   INTEGER,
    choice          TEXT,
    PRIMARY KEY (session_ordinal, vote_id, source, legislator_id)
);

CREATE TABLE committees (
    session_ordinal INTEGER,
    id              INTEGER,
    name            TEXT,
    chamber         TEXT,
    committee_type  TEXT,
    PRIMARY KEY (session_ordinal, id)
);

CREATE TABLE committee_members (
    session_ordinal INTEGER,
    committee_id    INTEGER,
    legislator_id   INTEGER,
    role            TEXT,
    PRIMARY KEY (session_ordinal, committee_id, legislator_id)
);

CREATE TABLE hearings (
    session_ordinal INTEGER,
    id              INTEGER,
    bill_key        TEXT,
    committee_id    INTEGER,
    committee_name  TEXT,
    date            TEXT,
    location        TEXT,
    status          TEXT,
    PRIMARY KEY (session_ordinal, id)
);

-- EMPTY until Task 8 populates data/raw/<ordinal>/documents-index.json;
-- build.py loads it only if the file exists.
CREATE TABLE documents (
    session_ordinal INTEGER,
    bill_key        TEXT,
    doc_type        TEXT,
    version_label   TEXT,
    api_document_id TEXT,
    file_name       TEXT,
    md5             TEXT,
    text_path       TEXT,
    extracted_at    TEXT,
    -- "ok" (text committed), "suspect" (image scan, no text layer), or
    -- "failed" (download/extraction failed; the docs service serves some
    -- documents as 0-byte files). suspect/failed rows have NULL text_path and
    -- surface as known-unknowns in get_bill_text / search_bill_text.
    extraction      TEXT,
    -- This document's row in bill_texts_fts; NULL when it has no text. The
    -- server serves text from there, not from text_path: the checkout moves
    -- minutes before the DB built from it is installed.
    text_rowid      INTEGER,
    PRIMARY KEY (session_ordinal, bill_key, doc_type, api_document_id)
);

-- Montana Code Annotated (MCA) sections each bill text version says it amends
-- or repeals, read from the extracted text by pipeline/derive/statute_refs.py
-- (sessions from 20231 on; validation in docs/VALIDATION-statute-refs.md).
-- One row per (bill, text version, section, action). `version_label` joins
-- `documents` (doc_type = 'bill_text'); a version with no rows states no
-- amended or repealed section, unless its document is suspect/failed and so
-- was never read. `source` is where the statement was found: the bill title's
-- "AMENDING SECTIONS ..., MCA" clause, a body section ("Section 3. Section
-- 2-6-1009, MCA, is amended to read:" or the repealer), or both. NEW SECTIONs
-- are not recorded: they have no MCA number until codified after the session.
CREATE TABLE bill_statute_refs (
    session_ordinal INTEGER,
    bill_key        TEXT,
    version_label   TEXT,
    section         TEXT,      -- "2-6-1006" (title-chapter-section)
    mca_title       INTEGER,   -- leading number of `section`
    action          TEXT CHECK(action IN ('amend','repeal')),
    source          TEXT CHECK(source IN ('title','body','title+body')),
    method          TEXT,      -- extraction method stamp ("regex_v1")
    PRIMARY KEY (session_ordinal, bill_key, version_label, section, action)
);

-- Loaded from data/changelog/<ordinal>.jsonl (append-only committed data).
CREATE TABLE changelog (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              TEXT,
    session_ordinal INTEGER,
    bill_key        TEXT,
    change_type     TEXT CHECK(change_type IN (
        'bill_introduced','action_added','vote_recorded',
        'status_changed','text_version_added','hearing_scheduled',
        'draft_requested','draft_status_changed','draft_title_changed',
        'draft_subjects_changed','draft_drafter_changed','draft_removed'
    )),
    summary         TEXT,
    detail          TEXT   -- JSON
);

CREATE TABLE unmatched_actions (
    session_ordinal  INTEGER,
    description      TEXT,
    occurrence_count INTEGER,
    PRIMARY KEY (session_ordinal, description)
);

CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Full-text search over bill metadata. Contentless-style standalone FTS5 table
-- populated directly by build.py. session_ordinal is UNINDEXED (stored, not
-- searched) so Task 9 can join a MATCH result back to the scoped `bills` row.
CREATE VIRTUAL TABLE bills_fts USING fts5(
    bill_key,
    title,
    subjects,
    session_ordinal UNINDEXED
);

-- Full-text search over extracted bill text. Created now, populated by Task 8's
-- data when present (build.py reads extracted markdown referenced by the
-- documents index if it exists). session_ordinal/doc_type/version_label are
-- UNINDEXED metadata; bill_key and content are searchable.
CREATE VIRTUAL TABLE bill_texts_fts USING fts5(
    bill_key,
    content,
    session_ordinal UNINDEXED,
    doc_type UNINDEXED,
    version_label UNINDEXED
);

CREATE INDEX idx_actions_bill ON actions(bill_key, session_ordinal);
CREATE INDEX idx_votes_bill ON votes(bill_key);
CREATE INDEX idx_ballots_legislator ON ballots(legislator_id);
CREATE INDEX idx_hearings_bill ON hearings(bill_key);
CREATE INDEX idx_bills_carrier ON bills(session_ordinal, carrier_id);
CREATE INDEX idx_bills_lc ON bills(session_ordinal, lc_identifier);
CREATE INDEX idx_statute_refs_section ON bill_statute_refs(session_ordinal, section);
CREATE INDEX idx_changelog_ts ON changelog(ts);
CREATE INDEX idx_changelog_bill ON changelog(bill_key);
