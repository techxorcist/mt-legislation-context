"""Build the derived SQLite database from committed canonical data.

CLI::

    uv run python -m pipeline.db.build [--db-path data/db/mt_legislation.db] \
        [--data-root data]

The database is a *derived, gitignored* artifact: this rebuilds it deterministically
from the committed JSON under ``data/`` plus the changelog JSONL. Every build starts
from a fresh temp file, executes ``schema.sql``, loads every session listed in
``data/sessions.json``, then atomically renames the temp file over the target.

All derivation flows through ``pipeline.derive.orchestrate.derive_bill`` -- this
module never re-implements procedure logic. It only shapes derived output into rows.

Determinism: the only non-input is the derivation clock (``now``), captured once at
build start. Because every session in scope has already ended (its ``endDate`` is in
the past), the post-session retroactive-blocking logic has already fully applied, so
the derived output is invariant to the exact wall-clock value -- rebuilds are
byte-stable in every derived column. (A live, in-progress session would not have this
property; that is acceptable here and documented.)
"""

from __future__ import annotations

import argparse
import itertools
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Iterator
from typing import Any

from pipeline.config import (
    load_actions,
    load_bill_statuses,
    load_bill_types,
    load_legacy_keys,
    load_session_config,
    load_vote_thresholds,
)
from pipeline.derive.classify_actions import collect_unmatched
from pipeline.derive.orchestrate import DerivedBill, derive_bill
from pipeline.derive.statute_refs import (
    METHOD as STATUTE_REFS_METHOD,
    parse_statute_refs,
    section_sort_key,
)
from pipeline.normalize.schema import (
    CanonicalBill,
    CanonicalCommittee,
    CanonicalDraft,
    CanonicalHearing,
    CanonicalLegislator,
    CanonicalRequester,
    CanonicalStaffMember,
    CanonicalVote,
)

logger = logging.getLogger("pipeline.db.build")

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
DEFAULT_DATA_ROOT = _REPO_ROOT / "data"
DEFAULT_DB_PATH = DEFAULT_DATA_ROOT / "db" / "mt_legislation.db"

SCHEMA_VERSION = "7"  # 7: bill_statute_refs (MCA sections amended/repealed, from bill text); 6: documents.text_rowid; 5: draft_drafter_changed change type; 4: requesters table + draft title/subject change types; 3: drafts table (unintroduced LCs); 2: bills drafter/fiscal-analyst/carrier/requester + staff (#71)

# First session whose bill text is read for statute references. The parser is
# written for, and validated against, the 2023+ document format (see
# docs/VALIDATION-statute-refs.md); earlier sessions' text is laid out
# differently and has not been checked, so it is left unread rather than guessed.
STATUTE_REFS_MIN_ORDINAL = 20231

_TABLES = [
    "sessions",
    "legislators",
    "staff",
    "requesters",
    "bills",
    "drafts",
    "actions",
    "votes",
    "ballots",
    "committees",
    "committee_members",
    "hearings",
    "documents",
    "bill_statute_refs",
    "changelog",
    "unmatched_actions",
    "meta",
    "bills_fts",
    "bill_texts_fts",
]


def person_key(first_name: str | None, last_name: str | None) -> str:
    """`first-last` slug: ascii-folded, lowercased, punctuation stripped.

    Used for cross-session legislator linking (ids differ between sessions).
    """

    def _slug(part: str | None) -> str:
        s = unicodedata.normalize("NFKD", part or "")
        s = "".join(c for c in s if not unicodedata.combining(c))
        s = s.encode("ascii", "ignore").decode("ascii").lower()
        return "".join(c for c in s if c.isalnum())

    return f"{_slug(first_name)}-{_slug(last_name)}"


def build_tmp_path(db_path: Path) -> Path:
    """The temp file a build (or an artifact install) writes before the rename.

    One convention for both writers so a crash leaves nothing but a
    recognisable ``.building-<pid>.tmp`` beside the DB, and so the disk peak is
    the same two copies either way.
    """
    return db_path.parent / f".{db_path.name}.building-{os.getpid()}.tmp"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # exists, owned by someone else
        return True
    return True


# A temp file older than this is stale whatever its pid says. No build or
# install here runs for hours (the on-box rebuild was ~13 min at its worst,
# an install ~90 s), and the pid check alone is not enough: the container's
# server process gets a low pid that a previous container's process also
# had, so a two-day-old leftover looked "in use" on 2026-10-20.
STALE_BUILD_AGE = 6 * 3600.0


def clean_stale_build_files(
    db_path: Path, *, now: float | None = None, max_age: float = STALE_BUILD_AGE
) -> list[Path]:
    """Unlink ``.building-<pid>.tmp*`` files whose writer is gone; return them.

    A build killed mid-write (deploy, OOM, a volume that filled) leaves its
    temp file and SQLite journal behind, and on a volume that must hold two
    copies of a multi-GB DB that leftover is the difference between the next
    build fitting or not (2026-10-18: 520 MB of such junk, one piece from
    July). A file is stale when its writer's pid is gone, when it is this
    process's own (a build in progress here is serialised with its caller),
    or when it is older than ``max_age`` regardless of pid -- see
    :data:`STALE_BUILD_AGE` for why the pid alone cannot be trusted.
    """
    now = time.time() if now is None else now
    removed: list[Path] = []
    prefix = f".{db_path.name}.building-"
    for path in db_path.parent.glob(f"{prefix}*"):
        m = re.match(rf"{re.escape(prefix)}(\d+)\.tmp", path.name)
        if not m:
            continue
        pid = int(m.group(1))
        try:
            age = now - path.stat().st_mtime
        except OSError:
            continue
        if pid != os.getpid() and _pid_alive(pid) and age < max_age:
            continue
        try:
            path.unlink()
        except OSError:
            continue
        removed.append(path)
    return removed


def _git_data_tree(data_root: Path) -> str | None:
    """`git rev-parse HEAD:<data dir>`: the hash of the committed data tree.

    Code-only commits leave it unchanged, so it names "this data" across them;
    the server matches it against the scrape's upstream-check reports (see
    ``mcp_server.freshness``). ``None`` outside a repo or for an untracked dir.
    """
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(data_root), capture_output=True, text=True, check=True,
        ).stdout.strip()
        rel = Path(data_root).resolve().relative_to(Path(top).resolve()).as_posix()
        out = subprocess.run(
            ["git", "rev-parse", f"HEAD:{rel}"],
            cwd=str(data_root), capture_output=True, text=True, check=True,
        )
        return out.stdout.strip() or None
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError):
        return None


def _git_commit(cwd: Path = _REPO_ROOT) -> str:
    """`git rev-parse HEAD` of the data tree, or 'unknown' outside a repo."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        return out.stdout.strip() or "unknown"
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "unknown"


# --- disk loaders --------------------------------------------------------


def _json(obj: Any) -> str:
    """Compact JSON dump with datetimes rendered as ISO strings (stable keys)."""
    return json.dumps(obj, default=_json_default, sort_keys=True)


def _json_default(o: Any) -> Any:
    if isinstance(o, datetime):
        return o.isoformat()
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_bill(path: Path) -> CanonicalBill:
    return CanonicalBill.model_validate(_read_json(path))


def _load_votes(path: Path) -> list[CanonicalVote]:
    if not path.exists():
        return []
    return [CanonicalVote.model_validate(v) for v in _read_json(path)]


def _load_hearings(path: Path) -> list[CanonicalHearing]:
    if not path.exists():
        return []
    return [CanonicalHearing.model_validate(h) for h in _read_json(path)]


def _load_drafts(path: Path) -> list[CanonicalDraft]:
    if not path.exists():
        return []
    return [CanonicalDraft.model_validate(d) for d in _read_json(path)]


def _load_legislators(path: Path) -> list[CanonicalLegislator]:
    if not path.exists():
        return []
    return [CanonicalLegislator.model_validate(x) for x in _read_json(path)]


def _load_staff(path: Path) -> list[CanonicalStaffMember]:
    if not path.exists():
        return []
    return [CanonicalStaffMember.model_validate(x) for x in _read_json(path)]


def _load_requesters(path: Path) -> list[CanonicalRequester]:
    if not path.exists():
        return []
    return [CanonicalRequester.model_validate(x) for x in _read_json(path)]


def _load_committees(path: Path) -> list[CanonicalCommittee]:
    if not path.exists():
        return []
    return [CanonicalCommittee.model_validate(c) for c in _read_json(path)]


# Fields carried from an annotation YAML into the bills.annotations JSON column
# (the merge keys ``session``/``identifier`` are dropped -- they locate the row).
_ANNOTATION_FIELDS = ("explanation", "tags", "is_key_bill", "category")


def _normalize_identifier(raw: str) -> str:
    """Tolerant bill-key normalizer for annotations ("hb2" -> "HB 2")."""
    import re

    m = re.match(r"^\s*([A-Za-z]+)[\s\-]*0*([0-9]+)\s*$", raw or "")
    if not m:
        return (raw or "").strip().upper()
    return f"{m.group(1).upper()} {m.group(2)}"


def _load_annotations(data_root: Path) -> dict[tuple[int, str], dict]:
    """Load the optional human-curation overlay from ``data/annotations/*.yml``.

    Each ``*.yml`` file (``*.yml.disabled`` is ignored) is a mapping with a
    ``session`` ordinal + ``identifier`` bill key locating the bill, plus any of
    ``explanation``/``tags``/``is_key_bill``/``category``. Returns a map keyed by
    ``(session_ordinal, normalized_bill_key)``. The directory is optional and
    normally empty (structure only); YAML is imported lazily so the dependency is
    only touched when an annotation actually exists.
    """
    annotations_dir = data_root / "annotations"
    files = sorted(annotations_dir.glob("*.yml")) if annotations_dir.exists() else []
    if not files:
        return {}
    import yaml  # lazy: only needed when annotations are present

    out: dict[tuple[int, str], dict] = {}
    for path in files:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ValueError(f"annotation {path.name} is not a YAML mapping")
        session = doc.get("session")
        identifier = doc.get("identifier")
        if session is None or not identifier:
            raise ValueError(
                f"annotation {path.name} needs 'session' and 'identifier'"
            )
        key = (int(session), _normalize_identifier(str(identifier)))
        payload = {f: doc[f] for f in _ANNOTATION_FIELDS if f in doc}
        out[key] = payload
    return out


# --- row builders --------------------------------------------------------


def _bill_rows(
    ordinal: int,
    bill: CanonicalBill,
    derived: DerivedBill,
    bill_types_cfg: dict,
    annotation: dict | None = None,
) -> tuple[tuple, list[tuple], tuple]:
    """Return (bill_row, action_rows, fts_row) for one derived bill."""
    from pipeline.derive.progress import bill_type_for

    status = derived.status
    bill_row = (
        ordinal,
        bill.key,
        bill.bill_number,
        bill.bill_type,
        bill_type_for(bill, bill_types_cfg),
        bill.title,
        bill.sponsor_id,
        bill.lc_identifier,
        str(bill.api_bill_id),
        bill.chapter_number,
        _json(bill.subjects),
        _json(bill.vote_requirements),
        status.get("status_key"),
        status.get("label"),
        status.get("status"),
        status.get("status_at_session_end"),
        _json(derived.progress),
        _json(annotation) if annotation else None,
        bill.drafter_staff_id,
        bill.fiscal_analyst_staff_id,
        bill.carrier_id,
        bill.requester_type,
        bill.requester_id,
    )

    action_rows: list[tuple] = []
    for seq, ca in enumerate(derived.classified_actions):
        a = ca.action
        action_rows.append(
            (
                ordinal,
                bill.key,
                str(a.id),
                seq,
                a.date.isoformat() if a.date else None,
                a.description,
                a.code,
                a.chamber,
                a.committee_id,
                a.vote_yes,
                a.vote_no,
                _json(ca.flags) if ca.flags else None,
                1 if ca.matched else 0,
                1 if ca.flag("isMajor") else 0,
                a.result,
                a.stage,
                ca.legacy_key,
                _json(ca.correction) if ca.correction else None,
                ca.progress_category,
            )
        )

    fts_row = (bill.key, bill.title, " ".join(bill.subjects), ordinal)
    return bill_row, action_rows, fts_row


def _vote_rows(
    ordinal: int,
    bill_key: str,
    derived: DerivedBill,
    canonical_votes: list[CanonicalVote],
) -> tuple[list[tuple], list[tuple]]:
    """Return (vote_rows, ballot_rows) for a bill's derived votes.

    Derived votes carry every tally + outcome; the canonical votes supply the
    date and per-legislator ballots (which the derivation collapses to counts).
    """
    canonical_by_key = {(v.id, v.source): v for v in canonical_votes}
    vote_rows: list[tuple] = []
    ballot_rows: list[tuple] = []
    for dv in derived.derived_votes:
        cv = canonical_by_key.get((dv.vote_id, dv.source))
        vote_rows.append(
            (
                ordinal,
                str(dv.vote_id),
                bill_key,
                dv.source,
                dv.motion,
                cv.date.isoformat() if cv and cv.date else None,
                dv.chamber,
                dv.yes,
                dv.no,
                dv.absent,
                dv.excused,
                dv.other,
                dv.yes_by_proxy,
                dv.no_by_proxy,
                dv.yes_excused,
                dv.no_excused,
                dv.abstained,
                dv.no_vote,
                dv.gop_yes,
                dv.gop_no,
                dv.dem_yes,
                dv.dem_no,
                dv.threshold_required,
                None if dv.passed is None else (1 if dv.passed else 0),
                1 if dv.motion_passed_overridden else 0,
                None if dv.action_id is None else str(dv.action_id),
            )
        )
        if cv is not None:
            for ballot in cv.ballots:
                ballot_rows.append(
                    (
                        ordinal,
                        str(dv.vote_id),
                        dv.source,
                        ballot.legislator_id,
                        ballot.vote,
                    )
                )
    return vote_rows, ballot_rows


# --- main build ----------------------------------------------------------


def build(
    db_path: str | Path = DEFAULT_DB_PATH,
    data_root: str | Path = DEFAULT_DATA_ROOT,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Build the database, returning a per-table row-count summary.

    Writes to a temp file next to ``db_path`` and atomically renames it over the
    target on success (readers never see a half-built DB).
    """
    db_path = Path(db_path)
    data_root = Path(data_root)
    now = now or datetime.now()

    config = {
        "actions": load_actions(),
        "bill_types": load_bill_types(),
        "bill_statuses": load_bill_statuses(),
        "vote_thresholds": load_vote_thresholds(),
        "legacy_keys": load_legacy_keys(),
    }
    session_cfg = load_session_config()
    sessions = _read_json(data_root / "sessions.json")
    annotations = _load_annotations(data_root)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    clean_stale_build_files(db_path)
    tmp_path = build_tmp_path(db_path)
    if tmp_path.exists():
        tmp_path.unlink()

    conn = sqlite3.connect(str(tmp_path))
    try:
        conn.executescript(_SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.execute("BEGIN")
        _load_all(
            conn, data_root, sessions, config, session_cfg, annotations, now=now
        )
        _load_meta(conn, sessions, data_root=data_root, now=now)
        conn.commit()
    except Exception:
        conn.rollback()
        conn.close()
        if tmp_path.exists():
            tmp_path.unlink()
        raise
    conn.close()

    os.replace(tmp_path, db_path)

    counts = _row_counts(db_path)
    _print_summary(db_path, counts)
    return counts


def _load_all(
    conn: sqlite3.Connection,
    data_root: Path,
    sessions: dict[str, Any],
    config: dict[str, Any],
    session_cfg: dict[str, Any],
    annotations: dict[tuple[int, str], dict],
    *,
    now: datetime,
) -> None:
    for ordinal_str in sorted(sessions, key=lambda s: int(s)):
        ordinal = int(ordinal_str)
        meta = sessions[ordinal_str]
        _load_session(
            conn, data_root, ordinal, meta, config, session_cfg,
            annotations, now=now,
        )


def _session_id_for(ordinal: int, session_cfg: dict[str, Any]) -> int | None:
    """The live API's session id for this ordinal, or NULL.

    ``config/session.json`` records it as ``sessionId`` on each live-plane
    entry (2025 keeps its id beside 2027's during the interim); ``active`` is
    the fallback for configs that predate per-session ids. Archive sessions
    have no live id. The committed ``data/sessions.json`` never carries it.
    (Discretionary: the ordinal is the real key everywhere.)
    """
    entry = session_cfg.get("sessions", {}).get(str(ordinal), {})
    if entry.get("sessionId") is not None:
        return int(entry["sessionId"])
    active = session_cfg.get("active", {})
    if active.get("sessionOrdinal") == ordinal:
        return active.get("sessionId")
    return None


def _load_session(
    conn: sqlite3.Connection,
    data_root: Path,
    ordinal: int,
    meta: dict[str, Any],
    config: dict[str, Any],
    session_cfg: dict[str, Any],
    annotations: dict[tuple[int, str], dict],
    *,
    now: datetime,
) -> None:
    root = data_root / "raw" / str(ordinal)

    # sessions row
    conn.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
        (
            ordinal,
            _session_id_for(ordinal, session_cfg),
            meta.get("name"),
            meta.get("plane"),
            json.dumps(meta.get("coverage", [])),
            meta.get("last_scraped"),
            meta.get("bill_count"),
        ),
    )

    # legislators (+ roster for party tallies)
    legislators = _load_legislators(root / "legislators.json")
    roster: dict[int, str] = {}
    leg_rows = []
    for leg in legislators:
        if leg.party:
            roster[leg.id] = leg.party
        leg_rows.append(
            (
                ordinal,
                leg.id,
                person_key(leg.first_name, leg.last_name),
                leg.display_name,
                leg.first_name,
                leg.last_name,
                leg.party,
                leg.chamber,
                leg.district,
            )
        )
    conn.executemany(
        "INSERT INTO legislators VALUES (?,?,?,?,?,?,?,?,?)", leg_rows
    )

    # staff (#71): drafter / fiscal-analyst lookup. Kept one row per upstream
    # id; the file is already that shape (live: the API table; archive: the
    # drafters synthesised by backfill_archive). Absent file -> no rows, and
    # bills' staff ids resolve to a name-less {"id": N} block in the MCP.
    conn.executemany(
        "INSERT OR IGNORE INTO staff VALUES (?,?,?,?,?,?,?,?,?)",
        [
            (
                ordinal,
                s.id,
                s.display_name,
                s.first_name,
                s.last_name,
                s.title,
                s.chamber,
                s.start_date,
                s.end_date,
            )
            for s in _load_staff(root / "staff.json")
        ],
    )

    # committees (+ members + names map).
    #
    # Standing and non-standing committees come from two independent API
    # endpoints whose id sequences collide (id 1 is both "(S) Committee on
    # Committees" and "Criminal Justice Oversight Council"). The committees PK is
    # (session_ordinal, id), so exactly one committee may survive per id. Standing
    # committees are the only ones any bill row references (every hearing and
    # action committee_id resolves to a standing committee), so a STANDING
    # committee always wins a collision -- explicitly, not by relying on the
    # upstream endpoint order (T7 carried finding). Among same-type collisions,
    # first-wins. Members of a dropped committee are dropped with it to keep the
    # two tables consistent.
    committees = _load_committees(root / "committees.json")
    chosen: dict[int, CanonicalCommittee] = {}
    dropped = 0
    for c in committees:
        prev = chosen.get(c.id)
        if prev is None:
            chosen[c.id] = c
            continue
        dropped += 1
        # Replace only when the incoming one is standing and the kept one is not.
        if c.committee_type == "standing" and prev.committee_type != "standing":
            chosen[c.id] = c
    committee_names: dict[int, str] = {}
    comm_rows = []
    member_rows = []
    for cid in sorted(chosen):
        c = chosen[cid]
        committee_names[c.id] = c.name
        comm_rows.append((ordinal, c.id, c.name, c.chamber, c.committee_type))
        for m in c.members:
            member_rows.append((ordinal, c.id, m.legislator_id, m.role))
    if dropped:
        logger.warning(
            "session %d: %d committee id collision(s) between the standing and "
            "non-standing upstream endpoints (independent id sequences); kept "
            "the standing committee for each id (bill hearings/actions only "
            "reference standing committees) and dropped the colliding "
            "non-standing one(s) -- expected for this corpus",
            ordinal,
            dropped,
        )
    conn.executemany("INSERT INTO committees VALUES (?,?,?,?,?)", comm_rows)
    conn.executemany(
        "INSERT OR IGNORE INTO committee_members VALUES (?,?,?,?)", member_rows
    )

    # bills / actions / votes / ballots
    bills_dir = root / "bills"
    bill_files = sorted(bills_dir.glob("*.json")) if bills_dir.exists() else []
    all_bills: list[CanonicalBill] = []

    bill_rows: list[tuple] = []
    action_rows: list[tuple] = []
    fts_rows: list[tuple] = []
    vote_rows: list[tuple] = []
    ballot_rows: list[tuple] = []

    for bf in bill_files:
        bill = _load_bill(bf)
        all_bills.append(bill)
        votes = _load_votes(root / "votes" / bf.name)
        derived = derive_bill(
            bill,
            votes,
            roster,
            config,
            session_cfg,
            committee_names=committee_names or None,
            now=now,
            plane=meta.get("plane", "archive"),
        )
        b_row, a_rows, fts_row = _bill_rows(
            ordinal, bill, derived, config["bill_types"],
            annotations.get((ordinal, bill.key)),
        )
        bill_rows.append(b_row)
        action_rows.extend(a_rows)
        fts_rows.append(fts_row)
        v_rows, bal_rows = _vote_rows(ordinal, bill.key, derived, votes)
        vote_rows.extend(v_rows)
        ballot_rows.extend(bal_rows)

    conn.executemany(
        "INSERT INTO bills VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", bill_rows
    )
    conn.executemany(
        "INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", action_rows
    )
    conn.executemany(
        "INSERT INTO bills_fts (bill_key, title, subjects, session_ordinal) "
        "VALUES (?,?,?,?)",
        fts_rows,
    )
    conn.executemany(
        "INSERT INTO votes VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        vote_rows,
    )
    # Some committee votes double-record a legislator in the source ballots
    # (38 cases in the 2025 corpus). The derived tally counts every raw ballot,
    # but the ballots PK holds one row per legislator per vote, so keep the first.
    conn.executemany("INSERT OR IGNORE INTO ballots VALUES (?,?,?,?,?)", ballot_rows)

    # requester names (live plane; absent file -> requesters stay {type, id})
    conn.executemany(
        "INSERT OR IGNORE INTO requesters VALUES (?,?,?,?,?,?,?)",
        [
            (ordinal, r.type, r.id, r.name, r.party, r.district, r.chamber)
            for r in _load_requesters(root / "requesters.json")
        ],
    )

    # unintroduced LC drafts (live plane; absent file -> no rows)
    conn.executemany(
        "INSERT INTO drafts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                ordinal,
                d.lc_identifier,
                str(d.api_bill_id),
                d.title,
                d.sponsor_id,
                d.requester_type,
                d.requester_id,
                d.drafter_staff_id,
                d.fiscal_analyst_staff_id,
                _json(d.subjects),
                d.draft_status,
                d.draft_status_date.isoformat() if d.draft_status_date else None,
                _json([a.to_json_dict() for a in d.actions]),
            )
            for d in _load_drafts(root / "drafts.json")
        ],
    )

    # hearings
    hearings_dir = root / "hearings"
    hearing_rows = []
    if hearings_dir.exists():
        for hf in sorted(hearings_dir.glob("*.json")):
            for h in _load_hearings(hf):
                hearing_rows.append(
                    (
                        ordinal,
                        h.id,
                        h.bill_key,
                        h.committee_id,
                        h.committee_name,
                        h.date.isoformat() if h.date else None,
                        h.location,
                        h.status,
                    )
                )
    conn.executemany(
        "INSERT OR IGNORE INTO hearings VALUES (?,?,?,?,?,?,?,?)", hearing_rows
    )

    # documents index + extracted text (Task 8 seam; dormant until present)
    _load_documents(conn, data_root, ordinal)

    # changelog jsonl (append-only committed data)
    _load_changelog(conn, data_root, ordinal)

    # unmatched actions (via the same classifier used for derivation)
    unmatched = collect_unmatched(all_bills, config["actions"])
    conn.executemany(
        "INSERT INTO unmatched_actions VALUES (?,?,?)",
        [(ordinal, desc, cnt) for desc, cnt in sorted(unmatched.items())],
    )


def _load_documents(
    conn: sqlite3.Connection, data_root: Path, ordinal: int
) -> None:
    """Load data/raw/<ordinal>/documents-index.json if Task 8 has produced it.

    Contract (for Task 8): a JSON list of dicts with keys ``bill_key``,
    ``doc_type``, ``version_label``, ``api_document_id``, ``file_name``, ``md5``,
    ``text_path``, ``extracted_at``. If ``text_path`` resolves to an existing file
    (relative to data_root), its content is indexed into ``bill_texts_fts``.
    """
    idx_path = data_root / "raw" / str(ordinal) / "documents-index.json"
    if not idx_path.exists():
        return
    index = _read_json(idx_path)
    before = _max_text_rowid(conn)
    # Numbered here, in the order _text_rows yields them, so each document can
    # name its text row (two documents may share every other column of it).
    text_rowids = itertools.count(before + 1)
    doc_rows = [
        (
            ordinal,
            d.get("bill_key"),
            d.get("doc_type"),
            d.get("version_label"),
            str(d.get("api_document_id")),
            d.get("file_name"),
            d.get("md5"),
            d.get("text_path"),
            d.get("extracted_at"),
            d.get("extraction"),
            next(text_rowids) if _text_file(d, data_root) else None,
        )
        for d in index
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO documents VALUES (?,?,?,?,?,?,?,?,?,?,?)", doc_rows
    )
    conn.executemany(
        "INSERT INTO bill_statute_refs VALUES (?,?,?,?,?,?,?,?)",
        _statute_ref_rows(index, data_root, ordinal),
    )
    inserted = conn.executemany(
        "INSERT INTO bill_texts_fts "
        "(rowid, bill_key, content, session_ordinal, doc_type, version_label) "
        "VALUES (?,?,?,?,?,?)",
        (
            (rowid, *row)
            for rowid, row in enumerate(_text_rows(index, data_root, ordinal), before + 1)
        ),
    ).rowcount
    after = _max_text_rowid(conn)
    if inserted > 0 and after - before == inserted:
        # The session's text rows are one contiguous rowid run; record it so a
        # search can be confined to the session (mcp_server.queries
        # ._text_rowid_span). session_ordinal is UNINDEXED in the FTS table,
        # and finding the run at query time means reading every document.
        conn.execute(
            "INSERT OR REPLACE INTO meta VALUES (?,?)",
            (f"text_rowids_{ordinal}", f"{before + 1},{after}"),
        )


def _statute_ref_rows(
    index: list[dict], data_root: Path, ordinal: int
) -> list[tuple]:
    """``bill_statute_refs`` rows for a session: the MCA sections each bill
    text version says it amends or repeals.

    Reads the same files ``_text_rows`` indexes -- ``bill_text`` documents
    whose text is on disk -- so a suspect/failed document (no text) or an
    unfetched text pack contributes nothing, exactly as it contributes no
    searchable text. Where a statement appears in both the title and the body
    the two collapse into one row with ``source = 'title+body'``.

    Rows are sorted (bill, version, section numerically, action) so the table
    is byte-stable across rebuilds regardless of index order.
    """
    if ordinal < STATUTE_REFS_MIN_ORDINAL:
        return []
    found: dict[tuple[str, str, str, str], set[str]] = {}
    for d in index:
        text_path = d.get("text_path")
        if d.get("doc_type") != "bill_text" or not text_path:
            continue
        resolved = (data_root / text_path).resolve()
        if not resolved.exists():
            continue
        for ref in parse_statute_refs(resolved.read_text(encoding="utf-8")):
            key = (d.get("bill_key"), d.get("version_label"), ref.section, ref.action)
            found.setdefault(key, set()).add(ref.where_found)
    return [
        (
            ordinal, bill_key, version_label, section,
            int(section.split("-")[0]), action,
            "+".join(sorted(where, reverse=True)),  # "title", "body", "title+body"
            STATUTE_REFS_METHOD,
        )
        for (bill_key, version_label, section, action), where in sorted(
            found.items(),
            key=lambda kv: (
                str(kv[0][0]), str(kv[0][1]), section_sort_key(kv[0][2]), kv[0][3]
            ),
        )
    ]


def _max_text_rowid(conn: sqlite3.Connection) -> int:
    """The highest ``bill_texts_fts`` rowid so far (0 when empty), read from
    the FTS5 content shadow table, where it is a primary-key lookup."""
    return conn.execute("SELECT max(id) FROM bill_texts_fts_content").fetchone()[0] or 0


def _text_file(doc: dict, data_root: Path) -> Path | None:
    """The document's extracted text file, or None if it has none on disk."""
    if not doc.get("text_path"):
        return None
    resolved = (data_root / doc["text_path"]).resolve()
    return resolved if resolved.exists() else None


def _text_rows(
    index: list[dict], data_root: Path, ordinal: int
) -> Iterator[tuple]:
    """Yield one ``bill_texts_fts`` row per document whose text file is present.

    A generator, not a list, deliberately: a session's extracted text is the
    largest thing the build touches (2023 is 189 MB unpacked, and 2027 will grow
    to that scale during the session), and materializing it all before a single
    ``executemany`` was the build's peak RSS. The build runs on a 2 GB machine
    while the server is serving off the same box, so that peak is the memory
    headroom. ``executemany`` pulls the iterable one row at a time, so only the
    document being inserted is resident.

    Yield order is index order -- identical to the list this replaced -- so FTS
    rowids, and therefore the derived output, are byte-stable across the change.
    """
    for d in index:
        resolved = _text_file(d, data_root)
        if resolved is None:
            continue
        yield (
            d.get("bill_key"),
            resolved.read_text(encoding="utf-8"),
            ordinal,
            d.get("doc_type"),
            d.get("version_label"),
        )


def _load_changelog(
    conn: sqlite3.Connection, data_root: Path, ordinal: int
) -> None:
    path = data_root / "changelog" / f"{ordinal}.jsonl"
    if not path.exists():
        return
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        e = json.loads(line)
        rows.append(
            (
                e.get("ts"),
                e.get("session_ordinal", ordinal),
                e.get("bill_key"),
                e.get("change_type"),
                e.get("summary"),
                json.dumps(e.get("detail", {}), sort_keys=True),
            )
        )
    conn.executemany(
        "INSERT INTO changelog "
        "(ts, session_ordinal, bill_key, change_type, summary, detail) "
        "VALUES (?,?,?,?,?,?)",
        rows,
    )


def _load_meta(
    conn: sqlite3.Connection,
    sessions: dict[str, Any],
    *,
    data_root: Path,
    now: datetime,
) -> None:
    rows = [
        ("built_at", datetime.now(timezone.utc).isoformat()),
        ("git_commit", _git_commit(data_root)),
        ("data_tree", _git_data_tree(data_root)),
        ("schema_version", SCHEMA_VERSION),
    ]
    for ordinal_str, meta in sessions.items():
        rows.append((f"last_scraped_{ordinal_str}", meta.get("last_scraped")))
    conn.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", rows)


def _row_counts(db_path: Path) -> dict[str, int]:
    conn = sqlite3.connect(str(db_path))
    try:
        counts = {}
        for table in _TABLES:
            counts[table] = conn.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]
        return counts
    finally:
        conn.close()


def _print_summary(db_path: Path, counts: dict[str, int]) -> None:
    print("=" * 52)
    print(f"build complete: {db_path}")
    print("-" * 52)
    for table in _TABLES:
        print(f"  {table:<20} {counts[table]:>12,}")
    print("=" * 52)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    parser = argparse.ArgumentParser(description="Build the derived SQLite DB.")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    args = parser.parse_args(argv)

    start = time.monotonic()
    build(args.db_path, args.data_root)
    print(f"  wall time: {time.monotonic() - start:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
