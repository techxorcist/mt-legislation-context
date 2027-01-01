"""All SQL for the Montana legislation MCP server.

One function per tool, each taking a ``sqlite3.Connection`` whose ``row_factory``
is ``sqlite3.Row``. Every function returns JSON-serializable data (dicts / lists
of dicts). All SQL is parameterized; free-text search input is quoted before it
reaches an FTS5 ``MATCH`` so user text can never be interpreted as FTS syntax.

Data source: bills.legmt.gov API, ingested and derived by this repo's pipeline.
Coverage caveat: archive-plane sessions carry bills + actions only (no ballots,
hearings, or committee rosters). Freshness metadata comes from the ``meta`` and
``sessions`` tables (see :func:`build_meta`).
"""

from __future__ import annotations

import functools
import json
import os
import re
import sqlite3
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from mcp_server.freshness import freshness
from pipeline.derive.changelog import CHANGE_TYPES, UPSTREAM_TZ as _UPSTREAM_TZ

_BILL_KEY_RE = re.compile(r"^\s*([A-Za-z]+)[\s\-]*0*([0-9]+)\s*$")
_LC_KEY_RE = re.compile(r"^\s*LC[\s\-]*0*([0-9]+)\s*$", re.IGNORECASE)
_DISTRICT_RE = re.compile(r"^\s*([HS]D)\s*-?\s*0*([0-9]+)\s*$", re.IGNORECASE)


# --- helpers ------------------------------------------------------------


def normalize_bill_key(raw: str) -> str:
    """Normalize a tolerant bill key ("HB 2", "hb2", "HB-2") to "HB 2".

    Uppercases the type prefix, strips separators and leading zeros on the
    number, and reinserts a single space. Returns the input uppercased/trimmed
    if it does not look like a ``<letters><number>`` key.
    """
    m = _BILL_KEY_RE.match(raw or "")
    if not m:
        return (raw or "").strip().upper()
    return f"{m.group(1).upper()} {m.group(2)}"


def normalize_lc_key(raw: str) -> str | None:
    """Normalize an LC draft number ("LC 3", "lc0003", "LC-3") to "LC0003",
    the form upstream uses; ``None`` if ``raw`` is not an LC number."""
    m = _LC_KEY_RE.match(raw or "")
    if not m:
        return None
    return f"LC{int(m.group(1)):04d}"


def _like_contains(term: str) -> str:
    r"""Build a ``%term%`` LIKE pattern with ``%``/``_``/``\`` escaped.

    User text is a *literal* substring filter, never LIKE metacharacters: a user
    searching ``"%"`` must match a literal percent sign, not every row. Callers
    must pair this with an ``ESCAPE '\'`` clause (see ``_LIKE_ESCAPE``).
    """
    escaped = (
        (term or "")
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    return f"%{escaped}%"


# Appended to every LIKE clause whose pattern comes from `_like_contains`.
_LIKE_ESCAPE = " ESCAPE '\\'"


def _collapsed_name_sql(col: str) -> str:
    """SQL folding runs of spaces in ``col`` to one, for name LIKE matches.

    SQLite has no regex replace; two nested ``REPLACE`` calls turn up to four
    consecutive spaces into one, which covers every defect seen upstream (a
    trailing space in ``firstName`` doubling the gap in ``display_name``).
    ``col`` is a column name from this module, never user input.
    """
    return f"REPLACE(REPLACE({col}, '  ', ' '), '  ', ' ')"


def _dumps_json(value: Any) -> Any:
    """Best-effort parse of a JSON text column; passthrough on failure/None."""
    if value is None:
        return None
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return value


class QueryError(ValueError):
    """A lookup the caller can fix: wrong session, missing bill.

    The server turns one of these into the in-band ``{"error": ...}`` body
    every tool uses for not-found (plus ``_meta``), so a client sees the same
    shape whether the bill, the committee, or the whole session was wrong.
    """


class UnknownSessionError(QueryError):
    """An explicit ``session`` that is not an ordinal in the catalog."""


class BillNotFound(QueryError):
    """A bill key with no row in the requested session."""


class UnintroducedDraft(QueryError):
    """An LC number that exists, but only as a draft: there is no bill yet.

    A third state beside "found" and "not found". ``extra`` carries what a
    client needs to carry on (``is_draft``, ``lc_identifier``, ``url``); the
    server merges it into the in-band error body.
    """

    def __init__(self, message: str, extra: dict[str, Any]) -> None:
        super().__init__(message)
        self.extra = extra


def _bill_not_found(key: str, ordinal: int) -> str:
    return f"bill {key!r} not found in session {ordinal}"


def _require_bill(conn: sqlite3.Connection, key: str, ordinal: int) -> None:
    """Raise :class:`BillNotFound` unless ``key`` exists in ``ordinal``.

    Tools that answer with a list (actions, votes, documents) used to return an
    empty list for a bill that does not exist, which a client cannot tell from
    a bill with no activity yet -- the live question all through January.
    """
    row = conn.execute(
        "SELECT 1 FROM bills WHERE session_ordinal = ? AND bill_key = ?",
        (ordinal, key),
    ).fetchone()
    if row is None:
        raise BillNotFound(_bill_not_found(key, ordinal))


def _unknown_session(conn: sqlite3.Connection, session: Any) -> UnknownSessionError:
    """Build the error for a ``session`` value that matched no ordinal.

    Lists the ordinals that exist (newest first) so the client can correct
    itself, and names the trap when the value is an upstream ``session_id``
    (``2``/``3`` for 2025/2027) rather than an ordinal (``20251``/``20271``).
    """
    rows = conn.execute(
        "SELECT ordinal, session_id FROM sessions ORDER BY ordinal DESC"
    ).fetchall()
    ordinals = [int(r["ordinal"]) for r in rows]
    msg = (
        f"unknown session {session!r}; pass a session ordinal "
        f"(one of {', '.join(map(str, ordinals))})"
    )
    try:
        as_int = int(str(session).strip())
    except ValueError:
        return UnknownSessionError(msg)
    for r in rows:
        if r["session_id"] is not None and int(r["session_id"]) == as_int:
            msg += (
                f". {as_int} is the api.legmt.gov session_id of ordinal "
                f"{int(r['ordinal'])}; use the ordinal"
            )
            break
    return UnknownSessionError(msg)


def resolve_session(conn: sqlite3.Connection, session: Any = None) -> int:
    """Resolve the session ordinal, defaulting to the newest one that has bills.

    No hardcoded ordinals. A session is provisioned upstream months before it
    convenes (2027 appeared in September 2026 with drafts only), and the
    scrape records it with ``bill_count 0`` from then on; defaulting to the
    bare ``MAX(ordinal)`` would answer every unqualified question with an
    empty session for that whole stretch. So the default is the highest
    ordinal with at least one bill, which moves to the new session on its own
    the week bills are introduced. Only if no session has bills at all (an
    empty fixture DB) does it fall back to the highest ordinal present.

    An explicit ``session`` must be an ordinal present in ``sessions``;
    anything else raises :class:`UnknownSessionError`. Before this check a
    typo, a nonexistent year, or an upstream ``session_id`` passed by mistake
    all produced an empty result that looked exactly like "no bills".
    """
    if session is not None and str(session).strip() != "":
        try:
            ordinal = int(str(session).strip())
        except ValueError:
            raise _unknown_session(conn, session) from None
        known = conn.execute(
            "SELECT 1 FROM sessions WHERE ordinal = ?", (ordinal,)
        ).fetchone()
        if known is None:
            raise _unknown_session(conn, session)
        return ordinal
    row = conn.execute(
        "SELECT COALESCE("
        "  (SELECT MAX(ordinal) FROM sessions WHERE bill_count > 0),"
        "  (SELECT MAX(ordinal) FROM sessions)"
        ") AS m"
    ).fetchone()
    if row is None or row["m"] is None:
        raise ValueError("no sessions in database")
    return int(row["m"])


def session_note(
    conn: sqlite3.Connection, ordinal: int, *, what: str
) -> str | None:
    """Why an empty search result is empty, when the session itself is.

    ``what`` is ``"bills"`` or ``"documents"``. Returns a sentence when the
    session has none of that thing at all (2027 between provisioning and the
    first introduced bill; a session whose text has not been extracted), and
    ``None`` when it does -- then an empty result really means "no match".
    """
    if what == "bills":
        row = conn.execute(
            "SELECT bill_count FROM sessions WHERE ordinal = ?", (ordinal,)
        ).fetchone()
        if row is not None and not row["bill_count"]:
            drafts = conn.execute(
                "SELECT COUNT(*) AS n FROM drafts WHERE session_ordinal = ?",
                (ordinal,),
            ).fetchone()["n"]
            if drafts:
                return (
                    f"session {ordinal} has no introduced bills yet, but "
                    f"{drafts} LC drafts; use search_drafts, or get_bill with "
                    "an LC number"
                )
            return (
                f"session {ordinal} has no bills yet (it is provisioned "
                "upstream but has not convened), so there is nothing to match"
            )
        return None
    if what == "documents":
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM documents WHERE session_ordinal = ?",
            (ordinal,),
        ).fetchone()
        if row is not None and not row["n"]:
            return (
                f"session {ordinal} has no extracted documents, so there is "
                "no text to search"
            )
        return None
    raise ValueError(f"unknown session_note kind {what!r}")


def build_meta(conn: sqlite3.Connection, checks: Any = None) -> dict[str, Any]:
    """The freshness block appended to every tool response.

    ``{data_built_at, data_git_commit, sessions: {ordinal: last_scraped},
    upstream_checked_at, stale, stale_after_hours}``. The first three come
    from the ``meta`` and ``sessions`` tables written at build time;
    ``last_scraped`` only moves when a scrape changed something. The rest come
    from ``checks`` (a :class:`mcp_server.freshness.CheckStore`): when a
    scrape last confirmed upstream still matched this data, including scrapes
    that found nothing to commit. See :func:`mcp_server.freshness.freshness`.
    """
    meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    sessions = {
        str(r["ordinal"]): r["last_scraped"]
        for r in conn.execute(
            "SELECT ordinal, last_scraped FROM sessions ORDER BY ordinal"
        )
    }
    return {
        "data_built_at": meta.get("built_at"),
        "data_git_commit": meta.get("git_commit"),
        "sessions": sessions,
        **freshness(checks, meta.get("data_tree")),
    }


def _quote_fts(query: str) -> str:
    """Quote each whitespace-delimited term as an FTS5 phrase (implicit AND).

    Wrapping every term in double quotes (doubling any embedded quote) means
    user punctuation such as ``elk); DROP--`` is treated as literal text, never
    FTS operators, so a ``MATCH`` can never raise a syntax error.
    """
    terms = (query or "").split()
    if not terms:
        return '""'
    return " ".join('"' + t.replace('"', '""') + '"' for t in terms)


def _legislator_ref(
    row: sqlite3.Row, id_col: str, prefix: str
) -> dict[str, Any] | None:
    """A legislator block from a bill row: ``{id, name, party, district}``.

    ``prefix`` names the joined columns (``s`` -> ``s_name``...). An id with no
    matching roster row degrades to ``{"id": N, "name": None}``.
    """
    if row is None or row[id_col] is None:
        return None
    if row[f"{prefix}_name"] is None:
        return {"id": row[id_col], "name": None}
    return {
        "id": row[id_col],
        "name": row[f"{prefix}_name"],
        "party": row[f"{prefix}_party"],
        "district": row[f"{prefix}_district"],
    }


def _sponsor_dict(row: sqlite3.Row) -> dict[str, Any] | None:
    return _legislator_ref(row, "sponsor_id", "s")


def _carrier_dict(row: sqlite3.Row) -> dict[str, Any] | None:
    """The member carrying the bill in the second chamber; shaped as sponsor."""
    return _legislator_ref(row, "carrier_id", "c")


def _staff_ref(row: sqlite3.Row, id_col: str, prefix: str) -> dict[str, Any] | None:
    """A staff block (drafter / fiscal analyst): ``{id, name, title}`` or None.

    An id absent from the session's ``staff`` table still reports the id, with
    ``name``/``title`` None (same contract as an unresolved sponsor). Archive
    drafters always have ``title`` None: the archive carries no staff titles.
    """
    if row is None or row[id_col] is None:
        return None
    return {
        "id": row[id_col],
        "name": row[f"{prefix}_name"],
        "title": row[f"{prefix}_title"],
    }


def _requester_dict(row: sqlite3.Row) -> dict[str, Any] | None:
    """Who requested the bill or draft: ``{type, id, name, party, district}``.

    ``id`` is a legislator, organization (``AGENCY``) or committee id depending
    on ``type``; never a staff id. ``party``/``district`` are set for
    legislators only. An id the scrape could not resolve keeps ``name`` None.
    """
    if row is None or (row["requester_type"] is None and row["requester_id"] is None):
        return None
    return {
        "type": row["requester_type"],
        "id": row["requester_id"],
        "name": row["rq_name"],
        "party": row["rq_party"],
        "district": row["rq_district"],
    }


def _progress_summary(progress_json: Any) -> list[str]:
    steps = _dumps_json(progress_json) or []
    out = []
    for s in steps:
        if isinstance(s, dict):
            out.append(f"{s.get('step')}:{s.get('status')}")
    return out


def _humanize_status_key(status_key: Any) -> str | None:
    """Presentation label from a ``status_key`` (e.g. ``"Became Law"``).

    Used only when the MTFP-verbatim ``status_label`` is empty (a deliberate
    blank in ``bill_statuses.json`` for "Became Law" and "Probably Dead"). The
    keys are already human-readable; we only tidy MTFP's ``--`` phase separators
    into ``" - "``. The DB/config are never mutated — this is display-only.
    """
    if not status_key:
        return None
    return str(status_key).replace("--", " - ").strip()


def _display_status_label(row: sqlite3.Row) -> Any:
    """The label to surface: the real label, or a humanized key if it's blank."""
    label = row["status_label"]
    if label:
        return label
    return _humanize_status_key(row["status_key"])


def _norm_status(text: str) -> str:
    """Fold a status string for tolerant matching (case/separator-insensitive).

    ``"became-law"`` and ``"Became Law"`` both fold to ``"becamelaw"`` so either
    form filters the same rows regardless of the ``-``/space/``_`` an author used.
    """
    return re.sub(r"[\s\-_]+", "", (text or "")).lower()


# SQL fragment folding a column the same way as :func:`_norm_status` for LIKE.
def _norm_col_sql(col: str) -> str:
    return (
        f"REPLACE(REPLACE(REPLACE(LOWER({col}), ' ', ''), '-', ''), '_', '')"
    )


# --- tool 1: list_sessions ---------------------------------------------


def list_sessions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Sessions in the catalog with coverage and live bill counts.

    Data source: bills.legmt.gov via this repo's pipeline. ``coverage`` is the
    parsed JSON list of what each plane carries (archive sessions lack
    ballots/hearings). ``draft_count`` is the session's unintroduced LC drafts
    (live plane only). Freshness comes from ``meta``/``sessions``.
    """
    rows = conn.execute(
        """
        SELECT s.ordinal, s.session_id, s.name, s.plane, s.coverage,
               s.last_scraped, s.bill_count,
               (SELECT COUNT(*) FROM bills b WHERE b.session_ordinal = s.ordinal)
                   AS indexed_bills,
               (SELECT COUNT(*) FROM drafts d WHERE d.session_ordinal = s.ordinal)
                   AS draft_count
        FROM sessions s
        ORDER BY s.ordinal DESC
        """
    ).fetchall()
    return [
        {
            "ordinal": r["ordinal"],
            "session_id": r["session_id"],
            "name": r["name"],
            "plane": r["plane"],
            "coverage": _dumps_json(r["coverage"]) or [],
            "last_scraped": r["last_scraped"],
            "bill_count": r["bill_count"],
            "indexed_bills": r["indexed_bills"],
            "draft_count": r["draft_count"],
        }
        for r in rows
    ]


# --- tool 2: search_bills ----------------------------------------------

_BILL_SELECT = """
    SELECT b.session_ordinal, b.bill_key, b.title, b.bill_type,
           b.derived_bill_type, b.status, b.status_key, b.status_label,
           b.chapter_number, b.subjects, b.progress, b.sponsor_id, b.annotations,
           b.carrier_id, b.drafter_staff_id, b.fiscal_analyst_staff_id,
           b.requester_type, b.requester_id, b.lc_identifier,
           l.display_name AS s_name, l.party AS s_party, l.district AS s_district,
           cl.display_name AS c_name, cl.party AS c_party,
           cl.district AS c_district,
           ds.display_name AS d_name, ds.title AS d_title,
           fa.display_name AS f_name, fa.title AS f_title,
           rq.name AS rq_name, rq.party AS rq_party, rq.district AS rq_district
    FROM bills b
    LEFT JOIN legislators l
      ON l.session_ordinal = b.session_ordinal AND l.id = b.sponsor_id
    LEFT JOIN legislators cl
      ON cl.session_ordinal = b.session_ordinal AND cl.id = b.carrier_id
    LEFT JOIN staff ds
      ON ds.session_ordinal = b.session_ordinal AND ds.id = b.drafter_staff_id
    LEFT JOIN staff fa
      ON fa.session_ordinal = b.session_ordinal AND fa.id = b.fiscal_analyst_staff_id
    LEFT JOIN requesters rq
      ON rq.session_ordinal = b.session_ordinal AND rq.type = b.requester_type
     AND rq.id = b.requester_id
"""


def _bill_summary(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "bill_key": r["bill_key"],
        "session_ordinal": r["session_ordinal"],
        "title": r["title"],
        "bill_type": r["bill_type"],
        "derived_bill_type": r["derived_bill_type"],
        "lc_identifier": r["lc_identifier"],
        "status": r["status"],
        "status_key": r["status_key"],
        "status_label": _display_status_label(r),
        "chapter_number": r["chapter_number"],
        "subjects": _dumps_json(r["subjects"]) or [],
        "sponsor": _sponsor_dict(r),
        "carrier": _carrier_dict(r),
        "drafter": _staff_ref(r, "drafter_staff_id", "d"),
        "fiscal_analyst": _staff_ref(r, "fiscal_analyst_staff_id", "f"),
        "progress": _progress_summary(r["progress"]),
    }


#: Ceiling on one page of ``search_bills`` / ``search_drafts``. Callers page
#: past it with ``offset``; the tools report ``total`` and ``next_offset``.
MAX_SEARCH_LIMIT = 200


def _page_bounds(limit: Any, offset: Any) -> tuple[int, int]:
    """Clamp a caller's ``limit``/``offset`` to ``[1, MAX]`` and ``>= 0``."""
    return max(1, min(int(limit), MAX_SEARCH_LIMIT)), max(0, int(offset or 0))


def _count(conn: sqlite3.Connection, filtered_sql: str, params: list[Any]) -> int:
    """Row count of an un-ordered, un-limited filtered SELECT.

    Wrapping the exact SELECT (joins and all) keeps ``total`` in lockstep with
    the rows a page walk would return.
    """
    return int(
        conn.execute(f"SELECT COUNT(*) FROM ({filtered_sql})", params).fetchone()[0]
    )


def _bills_filtered(
    conn: sqlite3.Connection,
    query: str | None,
    session: Any,
    status: str | None,
    sponsor: str | None,
    bill_type: str | None,
    drafter: str | None,
) -> tuple[str, list[Any]]:
    """The filtered bill SELECT (no ORDER/LIMIT) and its params."""
    ordinal = resolve_session(conn, session)
    params: list[Any] = []
    where = ["b.session_ordinal = ?"]
    params.append(ordinal)

    sql = _BILL_SELECT
    if query:
        sql += (
            " JOIN bills_fts f ON f.bill_key = b.bill_key"
            " AND f.session_ordinal = b.session_ordinal"
        )
        where.append("bills_fts MATCH ?")
        params.append(_quote_fts(query))
    if status:
        # Match against the rollup ``status``, the human ``status_label`` AND the
        # ``status_key`` -- all folded (case/separator-insensitive) so that both
        # "became-law" and "Became Law" hit the same rows.
        pat = _like_contains(_norm_status(status))
        where.append(
            "("
            + " OR ".join(
                f"{_norm_col_sql(c)} LIKE ?{_LIKE_ESCAPE}"
                for c in ("b.status", "b.status_label", "b.status_key")
            )
            + ")"
        )
        params.extend([pat, pat, pat])
    if sponsor:
        where.append(f"l.display_name LIKE ?{_LIKE_ESCAPE}")
        params.append(_like_contains(sponsor))
    if drafter:
        where.append(f"ds.display_name LIKE ?{_LIKE_ESCAPE}")
        params.append(_like_contains(drafter))
    if bill_type:
        where.append(
            f"(b.bill_type LIKE ?{_LIKE_ESCAPE} "
            f"OR b.derived_bill_type LIKE ?{_LIKE_ESCAPE})"
        )
        params.extend([_like_contains(bill_type), _like_contains(bill_type)])

    sql += " WHERE " + " AND ".join(where)
    return sql, params


def search_bills(
    conn: sqlite3.Connection,
    query: str | None = None,
    session: Any = None,
    status: str | None = None,
    sponsor: str | None = None,
    bill_type: str | None = None,
    limit: int = 20,
    drafter: str | None = None,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Search/filter bills within one session.

    Data source: bills.legmt.gov via this repo's pipeline. When ``query`` is
    given it runs an FTS5 ``MATCH`` over titles+subjects (user text is quoted,
    never interpreted as FTS syntax); otherwise a filtered scan. Filters:
    ``status`` (matches ``status`` or ``status_label`` LIKE), ``sponsor`` (name
    LIKE), ``drafter`` (drafting staff member's name LIKE; matched on the name,
    not the id, because the staff table re-registers people under new ids),
    ``bill_type`` (``bill_type`` or ``derived_bill_type``). Session
    defaults to the newest session with bills; archive sessions carry less detail.
    Ordered by bill number, then ``bill_key`` -- HB 2, HJ 2 and SB 2 share a
    number, and the tiebreak keeps ``offset`` pages from skipping or repeating
    rows. ``count_bills`` gives the total for the same filters.
    Freshness comes from ``meta``.
    """
    limit, offset = _page_bounds(limit, offset)
    sql, params = _bills_filtered(
        conn, query, session, status, sponsor, bill_type, drafter
    )
    sql += " ORDER BY b.bill_number, b.bill_key LIMIT ? OFFSET ?"
    rows = conn.execute(sql, [*params, limit, offset]).fetchall()
    return [_bill_summary(r) for r in rows]


def count_bills(
    conn: sqlite3.Connection,
    query: str | None = None,
    session: Any = None,
    status: str | None = None,
    sponsor: str | None = None,
    bill_type: str | None = None,
    drafter: str | None = None,
) -> int:
    """How many bills ``search_bills`` would page through for these filters."""
    return _count(
        conn,
        *_bills_filtered(conn, query, session, status, sponsor, bill_type, drafter),
    )


# --- tool 3: get_bill --------------------------------------------------


def _bill_row(
    conn: sqlite3.Connection, bill_key: str, ordinal: int
) -> sqlite3.Row | None:
    return conn.execute(
        _BILL_SELECT + " WHERE b.session_ordinal = ? AND b.bill_key = ?",
        (ordinal, bill_key),
    ).fetchone()


def _locate(
    conn: sqlite3.Connection, bill_key: str, session: Any
) -> tuple[int, str, str | None]:
    """Resolve a tolerant bill key to ``(ordinal, bill_key, draft_lc)``.

    The one place every bill tool turns its ``bill_key``/``session`` pair
    into rows, so they agree on what a key means and on how a miss is
    spelled. A bill number is normalized and looked up in the resolved
    session. An LC number names the bill it was introduced as, or else the
    draft: ``draft_lc`` is then the LC identifier and ``bill_key`` is unused.
    LC numbers restart every session and the default session (newest with
    bills) is not where pending drafts live, so with ``session`` omitted an
    LC resolves in the newest session holding it as a bill or a draft.

    Raises :class:`BillNotFound` when the session has neither.
    """
    lc = normalize_lc_key(bill_key)
    if lc is None:
        ordinal = resolve_session(conn, session)
        key = normalize_bill_key(bill_key)
        _require_bill(conn, key, ordinal)
        return ordinal, key, None
    if session is None or str(session).strip() == "":
        found = conn.execute(
            "SELECT MAX(session_ordinal) FROM ("
            " SELECT session_ordinal FROM bills WHERE lc_identifier = ?"
            " UNION ALL"
            " SELECT session_ordinal FROM drafts WHERE lc_identifier = ?)",
            (lc, lc),
        ).fetchone()[0]
        ordinal = found if found is not None else resolve_session(conn, session)
    else:
        ordinal = resolve_session(conn, session)
    row = conn.execute(
        "SELECT bill_key FROM bills WHERE session_ordinal = ? AND lc_identifier = ?",
        (ordinal, lc),
    ).fetchone()
    if row is not None:
        return ordinal, row["bill_key"], None
    is_draft = conn.execute(
        "SELECT 1 FROM drafts WHERE session_ordinal = ? AND lc_identifier = ?",
        (ordinal, lc),
    ).fetchone()
    if is_draft is None:
        raise BillNotFound(_bill_not_found(lc, ordinal))
    return ordinal, lc, lc


def _locate_bill(
    conn: sqlite3.Connection, bill_key: str, session: Any, *, lacks: str
) -> tuple[int, str]:
    """:func:`_locate` for a tool that needs an introduced bill.

    An unintroduced draft raises :class:`UnintroducedDraft` saying what it
    ``lacks`` here, never "not found": a draft that exists must not read as
    one that does not.
    """
    ordinal, key, draft_lc = _locate(conn, bill_key, session)
    if draft_lc is None:
        return ordinal, key
    draft = _draft_detail(conn, draft_lc, ordinal) or {}
    raise UnintroducedDraft(
        f"{draft_lc} is an unintroduced draft in session {ordinal}; {lacks}."
        " See `url` for the Legislature's page.",
        {"is_draft": True, "lc_identifier": draft_lc, "url": draft.get("url")},
    )


def get_bill(
    conn: sqlite3.Connection, bill_key: str, session: Any = None
) -> dict[str, Any]:
    """Full detail for one bill: metadata, sponsor, hearings, document
    inventory, latest action, and action/vote counts (not the full action list
    -- use ``get_bill_actions``).

    Data source: bills.legmt.gov via this repo's pipeline. Archive sessions lack
    hearings/documents. Freshness comes from ``meta``.
    """
    try:
        ordinal, key, draft_lc = _locate(conn, bill_key, session)
    except BillNotFound as exc:
        return {"error": str(exc)}
    if draft_lc is not None:
        return _draft_detail(conn, draft_lc, ordinal)
    r = _bill_row(conn, key, ordinal)
    if r is None:
        return {"error": _bill_not_found(key, ordinal)}

    hearings = [
        {
            "id": h["id"],
            "committee_id": h["committee_id"],
            "committee_name": h["committee_name"],
            "date": h["date"],
            "location": h["location"],
            "status": h["status"],
        }
        for h in conn.execute(
            "SELECT * FROM hearings WHERE session_ordinal = ? AND bill_key = ?"
            " ORDER BY date",
            (ordinal, key),
        )
    ]

    documents = [
        {
            "doc_type": d["doc_type"],
            "version_label": d["version_label"],
            "api_document_id": d["api_document_id"],
            "file_name": d["file_name"],
            "has_text": bool(d["text_path"]),
            "extracted_at": d["extracted_at"],
        }
        for d in conn.execute(
            "SELECT * FROM documents WHERE session_ordinal = ? AND bill_key = ?"
            " ORDER BY doc_type, CAST(api_document_id AS INTEGER)",
            (ordinal, key),
        )
    ]

    latest = conn.execute(
        "SELECT seq, date, description, chamber FROM actions"
        " WHERE session_ordinal = ? AND bill_key = ?"
        " ORDER BY seq DESC LIMIT 1",
        (ordinal, key),
    ).fetchone()
    n_actions = conn.execute(
        "SELECT COUNT(*) c FROM actions WHERE session_ordinal = ? AND bill_key = ?",
        (ordinal, key),
    ).fetchone()["c"]
    n_votes = conn.execute(
        "SELECT COUNT(*) c FROM votes WHERE session_ordinal = ? AND bill_key = ?",
        (ordinal, key),
    ).fetchone()["c"]

    return {
        "bill_key": r["bill_key"],
        "session_ordinal": r["session_ordinal"],
        "title": r["title"],
        "bill_type": r["bill_type"],
        "derived_bill_type": r["derived_bill_type"],
        "lc_identifier": r["lc_identifier"],
        "status": r["status"],
        "status_key": r["status_key"],
        "status_label": _display_status_label(r),
        "chapter_number": r["chapter_number"],
        "subjects": _dumps_json(r["subjects"]) or [],
        "vote_requirements": _dumps_json(
            conn.execute(
                "SELECT vote_requirements FROM bills WHERE session_ordinal=? "
                "AND bill_key=?",
                (ordinal, key),
            ).fetchone()["vote_requirements"]
        ),
        "progress": _dumps_json(r["progress"]) or [],
        "annotations": _dumps_json(r["annotations"]),
        "sponsor": _sponsor_dict(r),
        "carrier": _carrier_dict(r),
        "drafter": _staff_ref(r, "drafter_staff_id", "d"),
        "fiscal_analyst": _staff_ref(r, "fiscal_analyst_staff_id", "f"),
        "requester": _requester_dict(r),
        "hearings": hearings,
        "documents": documents,
        "latest_action": (
            None
            if latest is None
            else {
                "seq": latest["seq"],
                "date": latest["date"],
                "description": latest["description"],
                "chamber": latest["chamber"],
            }
        ),
        "counts": {"actions": n_actions, "votes": n_votes},
    }


# --- drafts (unintroduced LCs): get_bill fallback + search_drafts ------

_DRAFT_FROM = """
    FROM drafts d
    LEFT JOIN sessions se ON se.ordinal = d.session_ordinal
    LEFT JOIN legislators l
      ON l.session_ordinal = d.session_ordinal AND l.id = d.sponsor_id
    LEFT JOIN staff ds
      ON ds.session_ordinal = d.session_ordinal AND ds.id = d.drafter_staff_id
    LEFT JOIN staff fa
      ON fa.session_ordinal = d.session_ordinal AND fa.id = d.fiscal_analyst_staff_id
    LEFT JOIN requesters rq
      ON rq.session_ordinal = d.session_ordinal AND rq.type = d.requester_type
     AND rq.id = d.requester_id
"""

_DRAFT_SELECT = """
    SELECT d.*, se.session_id AS se_session_id,
           l.display_name AS s_name, l.party AS s_party, l.district AS s_district,
           ds.display_name AS d_name, ds.title AS d_title,
           fa.display_name AS f_name, fa.title AS f_title,
           rq.name AS rq_name, rq.party AS rq_party, rq.district AS rq_district
""" + _DRAFT_FROM

# The Legislature's public page for an LC: bills.legmt.gov keys it by the
# upstream session_id (3 for 2027), not the ordinal.
_LC_URL = "https://bills.legmt.gov/#/laws/bill/{session_id}/{lc}"

# Page-size ceilings for search_drafts. Measured on the 2027 drafts, a full
# row is ~0.55 KB of JSON and a compact one ~0.33 KB; these keep one page
# near 55-66 KB, inside the inline tool-result limit of the clients this
# serves (a 1000-row request used to be clamped to 200 full rows and then cut
# off client-side at row 171, ~118 KB).
DRAFT_PAGE_MAX = 100
DRAFT_PAGE_MAX_COMPACT = 200


def _draft_url(r: sqlite3.Row) -> str | None:
    if r["se_session_id"] is None:
        return None
    return _LC_URL.format(session_id=r["se_session_id"], lc=r["lc_identifier"])


def _draft_summary(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "lc_identifier": r["lc_identifier"],
        "session_ordinal": r["session_ordinal"],
        "is_draft": True,
        "title": r["title"],
        "draft_status": r["draft_status"],
        "draft_status_date": r["draft_status_date"],
        "subjects": _dumps_json(r["subjects"]) or [],
        "sponsor": _sponsor_dict(r),
        "drafter": _staff_ref(r, "drafter_staff_id", "d"),
        "fiscal_analyst": _staff_ref(r, "fiscal_analyst_staff_id", "f"),
        "requester": _requester_dict(r),
        "url": _draft_url(r),
    }


def _draft_compact(r: sqlite3.Row) -> dict[str, Any]:
    """One line per draft: names instead of blocks. An unresolved requester
    reads ``"<TYPE> <id>"`` so it is never silently blank."""
    requester = r["rq_name"]
    if requester is None and r["requester_type"] is not None:
        requester = f"{r['requester_type']} {r['requester_id']}"
    return {
        "lc_identifier": r["lc_identifier"],
        "title": r["title"],
        "draft_status": r["draft_status"],
        "draft_status_date": r["draft_status_date"],
        "subjects": _dumps_json(r["subjects"]) or [],
        "drafter": r["d_name"],
        "requester": requester,
        "url": _draft_url(r),
    }


def _parse_timestamp(value: str, name: str, *, tz: str) -> str:
    """Validate an ISO date/datetime argument and render it in ``tz``'s terms.

    ``tz`` names how the column it is compared with is stored: ``"utc"`` for
    changelog ``ts`` (aware UTC ISO strings), ``"upstream"`` for upstream
    status dates (naive Montana local). A bare date is passed through (it
    compares as midnight in the column's zone); a naive datetime is taken to
    be in that zone already; an aware one is converted. Raises
    :class:`QueryError` on anything that does not parse, instead of comparing
    garbage lexicographically and returning a silent empty list.
    """
    text = (value or "").strip()
    try:
        if len(text) == 10:
            return date.fromisoformat(text).isoformat()
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise QueryError(
            f"{name} {value!r} is not an ISO date or datetime "
            "(e.g. 2026-10-26 or 2026-10-26T12:00:00Z)"
        ) from None
    if tz == "utc":
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if dt.tzinfo is not None:
        dt = dt.astimezone(_UPSTREAM_TZ).replace(tzinfo=None)
    return dt.isoformat()


def _as_terms(value: str | list[str] | None) -> list[str]:
    """A string or list argument as its non-blank terms (a list means OR)."""
    if value is None:
        return []
    items = [value] if isinstance(value, str) else list(value)
    return [str(t).strip() for t in items if str(t).strip()]


#: How a ``query`` term is matched against a title or subject.
QUERY_MATCHES = ("substring", "word")

_WORD_MATCH_FN = "mt_word_match"


@functools.lru_cache(maxsize=512)
def _word_pattern(term: str) -> re.Pattern[str]:
    """The whole-word regex for one ``query`` term.

    Clients pass their own keyword lists to this server, so a keyword is
    matched the way a keyword list conventionally is: case-insensitive,
    whole words only, any run of whitespace between words, a trailing ``*``
    for a word prefix ("data center*" matches "data centers"), and every
    other character literal.
    """
    words = term.rstrip("*").split()
    body = r"\s+".join(re.escape(w) for w in words)
    tail = r"\w*" if term.endswith("*") else ""
    return re.compile(rf"(?<!\w){body}{tail}(?!\w)", re.IGNORECASE)


def _word_match(term: str | None, text: str | None) -> int:
    """SQL function body: 1 when ``term`` matches ``text`` as whole words."""
    if not term or not text:
        return 0
    return 1 if _word_pattern(term).search(text) else 0


def _query_filter(
    conn: sqlite3.Connection,
    query: str | list[str] | None,
    match: str,
    title_col: str,
    subjects_json: str,
) -> tuple[str | None, list[Any]]:
    """The ``query`` WHERE clause and its params, or ``(None, [])`` without one.

    Each term is tested against the title and against every subject; terms
    OR together. ``match`` (one of :data:`QUERY_MATCHES`, validated even when
    there is no query) decides how: ``substring`` is a ``LIKE %term%``,
    ``word`` the whole-word rule of :func:`_word_pattern`.

    SQLite has no regex, so ``word`` runs through a function registered on
    ``conn`` right here. Registering is idempotent and cheap, and doing it at
    the point of use means no connection can be missed: the server's
    per-thread clones, the one swapped in by a refresh, and test fixtures
    all pass through this line. Matching stays in SQL, so counts, paging and
    grouping see the same rows.
    """
    match = _one_of(match, QUERY_MATCHES, "match")
    terms = _as_terms(query)
    if not terms:
        return None, []
    if match == "word":
        blank = [t for t in terms if not t.rstrip("*").split()]
        if blank:
            raise QueryError(
                f"query term {blank[0]!r} has no word to match with match='word'"
            )
        conn.create_function(_WORD_MATCH_FN, 2, _word_match, deterministic=True)
        test = f"{_WORD_MATCH_FN}(?, {{col}})"
        values = terms
    else:
        test = f"{{col}} LIKE ?{_LIKE_ESCAPE}"
        values = [_like_contains(t) for t in terms]
    one = (
        f"({test.format(col=title_col)} OR EXISTS (SELECT 1 FROM"
        f" json_each({subjects_json}) js WHERE {test.format(col='js.value')}))"
    )
    params: list[Any] = []
    for v in values:
        params.extend([v, v])
    return "(" + " OR ".join(one for _ in terms) + ")", params


def _draft_detail(
    conn: sqlite3.Connection, lc: str, ordinal: int
) -> dict[str, Any] | None:
    r = conn.execute(
        _DRAFT_SELECT + " WHERE d.session_ordinal = ? AND d.lc_identifier = ?",
        (ordinal, lc),
    ).fetchone()
    if r is None:
        return None
    return {**_draft_summary(r), "actions": _dumps_json(r["actions"]) or []}


def _draft_session(conn: sqlite3.Connection, session: Any) -> int:
    """``session`` resolved, defaulting to the newest session that has drafts."""
    if session is None or str(session).strip() == "":
        row = conn.execute(
            "SELECT MAX(session_ordinal) AS m FROM drafts"
        ).fetchone()
        return int(row["m"]) if row["m"] is not None else resolve_session(conn)
    return resolve_session(conn, session)


def _drafts_filtered(
    conn: sqlite3.Connection,
    query: str | list[str] | None,
    session: Any,
    drafter: str | None,
    requester_type: str | None,
    *,
    subject: str | list[str] | None = None,
    requester: str | int | None = None,
    status: str | None = None,
    changed_since: str | None = None,
    match: str = "substring",
) -> tuple[str, list[Any]]:
    """The filtered draft SELECT (no ORDER/LIMIT) and its params.

    Filters combine with AND; a list inside one filter means OR:

    * ``query`` -- keyword(s), each a case-insensitive substring of the title
      OR of any subject (``["privacy", "surveillance"]`` matches either);
      with ``match="word"`` each must match as whole words instead (see
      :func:`_word_pattern`), still against the title or any subject;
    * ``subject`` -- substring(s) of a subject name only;
    * ``requester`` -- a requester id (exact; ids repeat across requester
      types, so pair it with ``requester_type``) or a name substring;
    * ``requester_type`` -- ``LEGISLATOR``, ``AGENCY``,
      ``NON_STANDING_COMMITTEE``, ``STANDING_COMMITTEE``;
    * ``drafter`` -- the drafting staff member's name;
    * ``status`` -- substring of the current drafting status, separators and
      case ignored ("assembly" matches "(LC) Draft in Assembly");
    * ``changed_since`` -- current status dated at or after this ISO date or
      datetime. Upstream records status times in Montana local time without
      an offset; a datetime with an offset is converted to that.

    ``session`` defaults to the newest session that HAS drafts, not the
    newest with bills: drafts are the pre-session question.
    """
    ordinal = _draft_session(conn, session)
    where = ["d.session_ordinal = ?"]
    params: list[Any] = [ordinal]
    subject_match = (
        "EXISTS (SELECT 1 FROM json_each(d.subjects) js"
        f" WHERE js.value LIKE ?{_LIKE_ESCAPE})"
    )
    clause, clause_params = _query_filter(conn, query, match, "d.title", "d.subjects")
    if clause:
        where.append(clause)
        params.extend(clause_params)
    subjects = _as_terms(subject)
    if subjects:
        where.append("(" + " OR ".join(subject_match for _ in subjects) + ")")
        params.extend(_like_contains(s) for s in subjects)
    if requester is not None and str(requester).strip():
        rq = str(requester).strip()
        if rq.isdigit():
            where.append("d.requester_id = ?")
            params.append(int(rq))
        else:
            where.append(f"{_collapsed_name_sql('rq.name')} LIKE ?{_LIKE_ESCAPE}")
            params.append(_like_contains(" ".join(rq.split())))
    if drafter:
        where.append(f"ds.display_name LIKE ?{_LIKE_ESCAPE}")
        params.append(_like_contains(drafter))
    if requester_type:
        where.append("UPPER(d.requester_type) = UPPER(?)")
        params.append(requester_type)
    if status:
        where.append(f"{_norm_col_sql('d.draft_status')} LIKE ?{_LIKE_ESCAPE}")
        params.append(_like_contains(_norm_status(status)))
    if changed_since:
        where.append("d.draft_status_date >= ?")
        params.append(_parse_timestamp(changed_since, "changed_since", tz="upstream"))
    return _DRAFT_SELECT + " WHERE " + " AND ".join(where), params


def search_drafts(
    conn: sqlite3.Connection,
    query: str | list[str] | None = None,
    session: Any = None,
    drafter: str | None = None,
    requester_type: str | None = None,
    limit: int = 20,
    offset: int = 0,
    *,
    subject: str | list[str] | None = None,
    requester: str | int | None = None,
    status: str | None = None,
    changed_since: str | None = None,
    compact: bool = False,
    match: str = "substring",
) -> list[dict[str, Any]]:
    """Search unintroduced LC drafts within one session, one page at a time.

    Data source: bills.legmt.gov via this repo's pipeline (live plane only).
    Filters are those of :func:`_drafts_filtered`. Ordered by LC number
    (unique within a session, so ``offset`` pages are stable);
    :func:`count_drafts` with the same filters gives the total. ``compact``
    returns one flat row per draft (names, not blocks) and allows larger
    pages: ``limit`` is capped at :data:`DRAFT_PAGE_MAX` full rows or
    :data:`DRAFT_PAGE_MAX_COMPACT` compact ones.
    """
    cap = DRAFT_PAGE_MAX_COMPACT if compact else DRAFT_PAGE_MAX
    limit = max(1, min(int(limit), cap))
    offset = max(0, int(offset or 0))
    sql, params = _drafts_filtered(
        conn, query, session, drafter, requester_type,
        subject=subject, requester=requester, status=status,
        changed_since=changed_since, match=match,
    )
    sql += " ORDER BY d.lc_identifier LIMIT ? OFFSET ?"
    shape = _draft_compact if compact else _draft_summary
    return [shape(r) for r in conn.execute(sql, [*params, limit, offset])]


def count_drafts(
    conn: sqlite3.Connection,
    query: str | list[str] | None = None,
    session: Any = None,
    drafter: str | None = None,
    requester_type: str | None = None,
    *,
    subject: str | list[str] | None = None,
    requester: str | int | None = None,
    status: str | None = None,
    changed_since: str | None = None,
    match: str = "substring",
) -> int:
    """How many drafts ``search_drafts`` would page through for these filters."""
    sql, params = _drafts_filtered(
        conn, query, session, drafter, requester_type,
        subject=subject, requester=requester, status=status,
        changed_since=changed_since, match=match,
    )
    return _count(conn, sql, params)


# --- tool 12: facet_counts ---------------------------------------------

FACET_SCOPES = ("drafts", "bills", "both")

#: ``group_by`` -> the column of the ``items`` CTE it groups on. ``subject``
#: and ``requester`` are special-cased in :func:`facet_counts`.
FACET_GROUPS = {
    "subject": None,
    "status": "status_value",
    "drafter": "drafter",
    "requester": None,
    "requester_type": "requester_type",
    "party": "party",
}

FACET_LIMIT_DEFAULT = 100
FACET_LIMIT_MAX = 500

# Drafts and bills projected to one row shape, so one set of filters and one
# GROUP BY serve either or both. ``status_text`` is what the status filter
# matches; ``status_value`` is what a status facet reports. ``party`` is the
# sponsor's when there is a sponsor, else a legislator requester's: drafts
# have no sponsor until introduction, and a committee- or agency-requested
# bill has a sponsor but no requesting party.
_FACET_DRAFTS = """
    SELECT 'draft' AS kind, d.title, d.subjects,
           d.draft_status AS status_text, d.draft_status AS status_value,
           d.draft_status_date AS status_date,
           d.requester_type, d.requester_id, rq.name AS rq_name,
           COALESCE(l.party, rq.party) AS party, ds.display_name AS drafter
""" + _DRAFT_FROM + " WHERE d.session_ordinal = ?"

_FACET_BILLS = """
    SELECT 'bill' AS kind, b.title, b.subjects,
           COALESCE(b.status, '') || '|' || COALESCE(b.status_label, '')
             || '|' || COALESCE(b.status_key, '') AS status_text,
           COALESCE(NULLIF(b.status_label, ''), b.status) AS status_value,
           NULL AS status_date,
           b.requester_type, b.requester_id, rq.name AS rq_name,
           COALESCE(l.party, rq.party) AS party, ds.display_name AS drafter
    FROM bills b
    LEFT JOIN legislators l
      ON l.session_ordinal = b.session_ordinal AND l.id = b.sponsor_id
    LEFT JOIN staff ds
      ON ds.session_ordinal = b.session_ordinal AND ds.id = b.drafter_staff_id
    LEFT JOIN requesters rq
      ON rq.session_ordinal = b.session_ordinal AND rq.type = b.requester_type
     AND rq.id = b.requester_id
    WHERE b.session_ordinal = ?
"""


def _one_of(value: Any, allowed: Any, name: str) -> str:
    text = str(value or "").strip().lower()
    if text not in allowed:
        raise QueryError(
            f"{name} must be one of {', '.join(allowed)}; got {value!r}"
        )
    return text


def facet_counts(
    conn: sqlite3.Connection,
    group_by: str,
    session: Any = None,
    scope: str = "drafts",
    *,
    query: str | list[str] | None = None,
    subject: str | list[str] | None = None,
    requester: str | int | None = None,
    requester_type: str | None = None,
    drafter: str | None = None,
    status: str | None = None,
    changed_since: str | None = None,
    limit: int = FACET_LIMIT_DEFAULT,
    match: str = "substring",
) -> dict[str, Any]:
    """Counts of one session's drafts and/or bills grouped by one property.

    ``group_by`` is one of :data:`FACET_GROUPS`; ``scope`` one of
    :data:`FACET_SCOPES`. The filters are those of :func:`_drafts_filtered`,
    with the same matching, applied to bills as well when the scope includes
    them (so ``query`` is a title/subject substring here, or whole words
    with ``match="word"``, not the FTS match ``search_bills`` runs). A bill's status filter matches its rollup status,
    label or key; its status facet reports the label, else the rollup.
    ``changed_since`` is a draft-status time, so it is refused when the scope
    includes bills.

    ``session`` defaults to the newest session with drafts, or with bills
    when ``scope`` is ``"bills"``.

    Groups are ordered by count (largest first), then value; ``value`` is
    None for items lacking the property. An item with several subjects is
    counted under each, so subject counts sum past ``total``. ``requester``
    groups on (type, id) -- ids repeat across types -- and names an
    unresolved one ``"<TYPE> <id>"``. ``drafter`` groups on the name, since
    the staff table re-registers people under new ids. ``group_count`` is
    the number of groups before ``limit`` (capped at
    :data:`FACET_LIMIT_MAX`) cut the list.
    """
    group_by = _one_of(group_by, FACET_GROUPS, "group_by")
    scope = _one_of(scope, FACET_SCOPES, "scope")
    if changed_since and scope != "drafts":
        raise QueryError(
            "changed_since is a draft-status time; use it with scope='drafts'"
        )
    ordinal = (
        resolve_session(conn, session)
        if scope == "bills"
        else _draft_session(conn, session)
    )
    parts = {
        "drafts": [_FACET_DRAFTS],
        "bills": [_FACET_BILLS],
        "both": [_FACET_DRAFTS, _FACET_BILLS],
    }[scope]
    params: list[Any] = [ordinal] * len(parts)

    where = ["1 = 1"]
    subject_match = (
        "EXISTS (SELECT 1 FROM json_each(COALESCE(i.subjects, '[]')) js"
        f" WHERE js.value LIKE ?{_LIKE_ESCAPE})"
    )
    clause, clause_params = _query_filter(
        conn, query, match, "i.title", "COALESCE(i.subjects, '[]')"
    )
    if clause:
        where.append(clause)
        params.extend(clause_params)
    subjects = _as_terms(subject)
    if subjects:
        where.append("(" + " OR ".join(subject_match for _ in subjects) + ")")
        params.extend(_like_contains(s) for s in subjects)
    if requester is not None and str(requester).strip():
        rq = str(requester).strip()
        if rq.isdigit():
            where.append("i.requester_id = ?")
            params.append(int(rq))
        else:
            where.append(f"{_collapsed_name_sql('i.rq_name')} LIKE ?{_LIKE_ESCAPE}")
            params.append(_like_contains(" ".join(rq.split())))
    if drafter:
        where.append(f"i.drafter LIKE ?{_LIKE_ESCAPE}")
        params.append(_like_contains(drafter))
    if requester_type:
        where.append("UPPER(i.requester_type) = UPPER(?)")
        params.append(requester_type)
    if status:
        where.append(f"{_norm_col_sql('i.status_text')} LIKE ?{_LIKE_ESCAPE}")
        params.append(_like_contains(_norm_status(status)))
    if changed_since:
        where.append("i.status_date >= ?")
        params.append(_parse_timestamp(changed_since, "changed_since", tz="upstream"))

    cte = (
        "WITH items AS (" + " UNION ALL ".join(parts) + "), "
        "f AS (SELECT * FROM items i WHERE " + " AND ".join(where) + ") "
    )
    counts = (
        "COUNT(*) AS n, COALESCE(SUM(kind = 'draft'), 0) AS drafts,"
        " COALESCE(SUM(kind = 'bill'), 0) AS bills"
    )
    totals = conn.execute(cte + f"SELECT {counts} FROM f", params).fetchone()

    if group_by == "subject":
        sql = (
            f"SELECT js.value AS value, {counts} FROM f"
            " LEFT JOIN json_each(COALESCE(f.subjects, '[]')) js"
            " GROUP BY js.value"
        )
    elif group_by == "requester":
        sql = (
            "SELECT COALESCE(MAX(rq_name), requester_type || ' ' || requester_id)"
            f" AS value, requester_type, requester_id, {counts} FROM f"
            " GROUP BY requester_type, requester_id"
        )
    else:
        col = FACET_GROUPS[group_by]
        sql = f"SELECT {col} AS value, {counts} FROM f GROUP BY {col}"
    sql += " ORDER BY n DESC, value IS NULL, value"
    if group_by == "requester":
        sql += ", requester_type, requester_id"

    groups = []
    for r in conn.execute(cte + sql, params):
        g: dict[str, Any] = {"value": r["value"], "count": r["n"]}
        if group_by == "requester":
            g["requester_type"] = r["requester_type"]
            g["requester_id"] = r["requester_id"]
        if scope == "both":
            g["drafts"], g["bills"] = r["drafts"], r["bills"]
        groups.append(g)
    limit = max(1, min(int(limit), FACET_LIMIT_MAX))
    out: dict[str, Any] = {
        "group_by": group_by,
        "scope": scope,
        "session_ordinal": ordinal,
        "total": totals["n"],
    }
    if scope == "both":
        out["drafts"], out["bills"] = totals["drafts"], totals["bills"]
    out["group_count"] = len(groups)
    out["groups"] = groups[:limit]
    return out


# --- tool 4: get_bill_actions ------------------------------------------


def get_bill_actions(
    conn: sqlite3.Connection,
    bill_key: str,
    session: Any = None,
    major_only: bool = False,
) -> list[dict[str, Any]]:
    """Chronological action history for a bill (in ``seq`` order).

    Data source: bills.legmt.gov via this repo's pipeline. Each action carries a
    linked ``vote_id`` when a vote row references it. ``major_only`` keeps only
    isMajor actions. Raises :class:`BillNotFound` for a bill the session does
    not have, so an empty list always means "exists, no actions", and
    :class:`UnintroducedDraft` for an LC that is still a draft. Freshness
    comes from ``meta``.
    """
    ordinal, key = _locate_bill(
        conn, bill_key, session,
        lacks=(
            "it has no bill actions until it is introduced (get_bill returns"
            " its drafting actions)"
        ),
    )

    # Map (bill_status_id | action_id) -> [vote_id, ...] for this bill. An action
    # can carry more than one vote (e.g. a floor and a committee vote share the
    # same bill_status_id, since vote ids are namespaced by source), so collect a
    # list rather than letting the last row win.
    vote_links: dict[str, list[str]] = {}
    for v in conn.execute(
        "SELECT vote_id, bill_status_id FROM votes"
        " WHERE session_ordinal = ? AND bill_key = ?"
        " ORDER BY source, vote_id",
        (ordinal, key),
    ):
        if v["bill_status_id"] is not None:
            vote_links.setdefault(str(v["bill_status_id"]), []).append(v["vote_id"])

    sql = (
        "SELECT * FROM actions WHERE session_ordinal = ? AND bill_key = ?"
    )
    params: list[Any] = [ordinal, key]
    if major_only:
        sql += " AND is_major = 1"
    sql += " ORDER BY seq"

    out = []
    for a in conn.execute(sql, params):
        linked = vote_links.get(str(a["action_id"]), [])
        out.append(
            {
                "action_id": a["action_id"],
                "seq": a["seq"],
                "date": a["date"],
                "description": a["description"],
                "chamber": a["chamber"],
                "committee_id": a["committee_id"],
                "flags": _dumps_json(a["flags"]),
                "is_major": bool(a["is_major"]),
                "vote_yes": a["vote_yes"],
                "vote_no": a["vote_no"],
                # Live plane from August 2026: the API's own outcome enum and
                # record-level progress stage (docs/API-REFERENCE.md §2).
                # NULL on the archive plane and on pre-August snapshots.
                "result": a["result"],
                "stage": a["stage"],
                # August 2026 vocabulary: the actions.json key the (description,
                # result) pair was translated to (NULL on a direct match), and the
                # #44 correction decided on this row, if any, with its evidence.
                # `progress_category` is the resolved step the bill status
                # derives from. Together they let a client quote the record
                # (description, result, stage) beside what we derived.
                "legacy_key": a["legacy_key"],
                "correction": _dumps_json(a["correction"]),
                "progress_category": a["progress_category"],
                # `vote_id` keeps the first for backward compatibility; `vote_ids`
                # is the full list (multiple votes can link one action).
                "vote_id": linked[0] if linked else None,
                "vote_ids": linked,
            }
        )
    return out


# --- tool 5: get_vote --------------------------------------------------


_VOTE_VARIANT_COLUMNS = (
    "yes_by_proxy",
    "yes_excused",
    "no_by_proxy",
    "no_excused",
    "abstained",
    "no_vote",
)


def _vote_summary(v: sqlite3.Row) -> dict[str, Any]:
    out = {
        "vote_id": v["vote_id"],
        "source": v["source"],
        "motion": v["motion"],
        "date": v["date"],
        "chamber": v["chamber"],
        "yes": v["yes"],
        "no": v["no"],
        "absent": v["absent"],
        "excused": v["excused"],
        "other": v["other"],
        "threshold_required": v["threshold_required"],
        "passed": None if v["passed"] is None else bool(v["passed"]),
    }
    # "Of which" breakdown, attached only when a variant occurred: yes/no above
    # are effective totals (official-site semantics) that already include the
    # proxy/excused variants; no_vote counts within no; abstained counts toward
    # neither total.
    variants = {k: v[k] for k in _VOTE_VARIANT_COLUMNS if v[k]}
    if variants:
        out["vote_variants"] = variants
        out["variants_note"] = (
            "yes/no totals already include the *_by_proxy and *_excused "
            "variants (and count no_vote as a no), matching the official "
            "bills.legmt.gov tallies; abstained counts toward neither."
        )
    return out


def get_vote(
    conn: sqlite3.Connection,
    bill_key: str,
    session: Any = None,
    vote_id: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """Votes for a bill; with ``vote_id``, the full ballot roll grouped by
    choice.

    Data source: bills.legmt.gov via this repo's pipeline. Ballots exist only
    for live-plane sessions (archive sessions carry no per-legislator votes).
    ``yes``/``no`` are effective totals matching the official site: they
    include the proxy/excused ballot variants (and count ``NO_VOTE`` as a no);
    when variants occurred, ``vote_variants`` breaks them out and the ballot
    roll groups them separately (``yes_by_proxy``, ``abstained``, ...).
    Vote ids are namespaced by ``source`` (``'floor'`` vs ``'committee'``), so a
    single ``vote_id`` can exist in both. When it does and no ``source`` is
    given, this returns both under ``candidates`` (rather than silently picking
    one); pass ``source`` to select one and get its ballot roll. Freshness comes
    from ``meta``.
    """
    ordinal, key = _locate_bill(
        conn, bill_key, session,
        lacks="it has no votes until it is introduced",
    )

    if vote_id is None:
        votes = [
            _vote_summary(v)
            for v in conn.execute(
                "SELECT * FROM votes WHERE session_ordinal = ? AND bill_key = ?"
                " ORDER BY date, vote_id",
                (ordinal, key),
            )
        ]
        return {"bill_key": key, "session_ordinal": ordinal, "votes": votes}

    params: list[Any] = [ordinal, key, str(vote_id)]
    sql = (
        "SELECT * FROM votes WHERE session_ordinal = ? AND bill_key = ?"
        " AND vote_id = ?"
    )
    if source is not None:
        sql += " AND source = ?"
        params.append(source)
    matches = conn.execute(sql + " ORDER BY source", params).fetchall()

    if not matches:
        suffix = f" ({source})" if source else ""
        return {
            "error": f"vote {vote_id!r}{suffix} not found for {key} in {ordinal}"
        }
    if len(matches) > 1:
        # vote_id lives in both the floor and committee namespaces and the caller
        # did not disambiguate: surface both rather than picking one arbitrarily.
        return {
            "bill_key": key,
            "session_ordinal": ordinal,
            "vote_id": str(vote_id),
            "ambiguous": True,
            "candidates": [_vote_summary(m) for m in matches],
            "note": (
                "vote_id exists in multiple sources; re-call with "
                "source='floor' or source='committee' for the ballot roll."
            ),
        }
    v = matches[0]

    grouped: dict[str, list[dict[str, Any]]] = {
        "yes": [], "no": [], "absent": [], "excused": [],
        "yes_by_proxy": [], "no_by_proxy": [], "yes_excused": [],
        "no_excused": [], "abstained": [], "no_vote": [], "other": [],
    }
    for b in conn.execute(
        """
        SELECT bl.choice, l.display_name, l.party, l.district
        FROM ballots bl
        LEFT JOIN legislators l
          ON l.session_ordinal = bl.session_ordinal AND l.id = bl.legislator_id
        WHERE bl.session_ordinal = ? AND bl.vote_id = ? AND bl.source = ?
        ORDER BY l.last_name, l.display_name
        """,
        (ordinal, str(vote_id), v["source"]),
    ):
        choice = (b["choice"] or "").strip().lower()
        bucket = (
            "yes" if choice in ("yes", "y", "aye")
            else "no" if choice in ("no", "n", "nay")
            else "absent" if choice == "absent"
            else "excused" if choice == "excused"
            else choice if choice in (
                "yes_by_proxy", "no_by_proxy", "yes_excused",
                "no_excused", "abstained", "no_vote",
            )
            else "other"
        )
        grouped[bucket].append(
            {
                "name": b["display_name"],
                "party": b["party"],
                "district": b["district"],
                "choice": b["choice"],
            }
        )

    result = _vote_summary(v)
    result["bill_key"] = key
    result["session_ordinal"] = ordinal
    # Variant groups (proxy/excused/abstained/no_vote) appear only when
    # populated; the four standard groups + other are always present.
    always = {"yes", "no", "absent", "excused", "other"}
    result["ballots"] = {
        k: v for k, v in grouped.items() if v or k in always
    }
    return result


# --- tool 6: get_bill_text ---------------------------------------------


_DOCS_ENDPOINT = "https://api.legmt.gov/docs/v1/documents"

# doc_type -> the docs-service listing its documents come from (everything
# else is in getBillOther). Mirrors pipeline.fetch.documents.
_DOC_LISTINGS = {
    "bill_text": "getBillVersions",
    "amendment": "getBillAmendments",
    "fiscal_note": "getBillFiscalNotes",
    "fiscal_rebuttal": "getBillFiscalNotesRebuttals",
}

_EXTRACTION_REASONS = {
    "suspect": "the source PDF is an image scan with no text layer",
    "failed": (
        "the source PDF could not be downloaded/extracted -- the docs "
        "service serves this document as an empty file"
    ),
}


def _legislature_ordinal(session_ordinal: int) -> int:
    """The docs service's legislature number for a session.

    From ``session.json`` where the session is listed; otherwise by the
    calendar (the 1st Legislature sat in 1889, one per biennium).
    """
    try:
        from pipeline.config import load_session_config

        entry = load_session_config()["sessions"][str(session_ordinal)]
        return int(entry["legislatureOrdinal"])
    except Exception:  # noqa: BLE001 -- fall through to the calendar
        return (session_ordinal // 10 - 1887) // 2


def _resolve_pdf_url(
    document_id: str,
    *,
    session_ordinal: int | None = None,
    bill_key: str | None = None,
    doc_type: str | None = None,
) -> str | None:
    """Resolve a document id to a public PDF URL.

    The URL is the ``DocumentLink`` the docs service lists for the document,
    read from the bill's listing at request time. ``shortPdfUrl``, which this
    used before, has needed a bearer token since 2026-12-16; it is still tried
    when the listing does not yield a link. Returns None on any failure
    (offline dev, API hiccup) -- callers degrade to returning the document id
    without a link. Set ``MT_LEG_DISABLE_PDF_LINKS`` to suppress the outbound
    calls entirely (tests, air-gapped use).
    """
    if os.environ.get("MT_LEG_DISABLE_PDF_LINKS"):
        return None
    import httpx

    try:
        bill_type, _, bill_number = (bill_key or "").partition(" ")
        resp = httpx.get(
            f"{_DOCS_ENDPOINT}/{_DOC_LISTINGS.get(doc_type, 'getBillOther')}",
            params={
                "legislatureOrdinal": _legislature_ordinal(int(session_ordinal)),
                "sessionOrdinal": int(session_ordinal),
                "billType": bill_type,
                "billNumber": int(bill_number),
            },
            timeout=5.0,
        )
        resp.raise_for_status()
        for doc in resp.json() or []:
            if str(doc.get("id")) != str(document_id):
                continue
            for attr in doc.get("attributes") or []:
                link = str(attr.get("stringValue") or "").strip()
                if attr.get("name") == "DocumentLink" and link.startswith("https://"):
                    return link
    except Exception:  # noqa: BLE001, S110 -- best-effort; try the old route
        pass
    try:
        resp = httpx.post(
            f"{_DOCS_ENDPOINT}/shortPdfUrl",
            params={"documentId": document_id},
            timeout=5.0,
        )
        resp.raise_for_status()
        url = resp.text.strip()
        return url or None
    except Exception:  # noqa: BLE001 -- a link is best-effort, never an error
        return None


def _pack_sha(data_root: str | Path, ordinal: int) -> str | None:
    """sha256 of the session's published text pack, if it ships as one."""
    manifest = Path(data_root) / "text-packs.json"
    try:
        packs = json.loads(manifest.read_text(encoding="utf-8"))["packs"]
        return packs[str(ordinal)]["sha256"]
    except (OSError, KeyError, ValueError):
        return None


def _version_phrase(label: str | None) -> str:
    """Human wording for a version label in a citation line."""
    label = (label or "").strip()
    if label.upper() in ("X", "EN", "ENROLLED"):
        return "enrolled"
    if label.upper() == "AP":
        return "approved by governor"
    if label.isdigit():
        return f"version {label}"
    return label or "unversioned"


def _citation(
    conn: sqlite3.Connection,
    data_root: str | Path,
    ordinal: int,
    bill_key: str,
    doc_type: str,
    row: sqlite3.Row,
    pdf_url: str | None,
    offset: int,
    returned_chars: int,
    total_chars: int,
) -> dict[str, Any]:
    """Follow-up-able citation for a document (see PR #2 discussion).

    Granularity is document + version + char-offset: ``api_document_id`` is
    the permanent identifier in the state's docs service (re-resolvable to a
    fresh PDF at any time), ``source_md5`` pins the exact source artifact,
    and offsets refer to this corpus's extracted markdown, which is
    byte-stable (git commit / text-pack sha). Page-anchored citations need
    re-extraction with page markers -- tracked separately.
    """
    session_row = conn.execute(
        "SELECT name FROM sessions WHERE ordinal = ?", (ordinal,)
    ).fetchone()
    session_name = session_row["name"] if session_row else str(ordinal)
    cite = (
        f"Mont. {session_name}, {bill_key} {doc_type}"
        f" ({_version_phrase(row['version_label'])}) -- Montana Legislature"
        f" docs service, document {row['api_document_id']}"
        f" ({row['file_name']})"
    )
    citation: dict[str, Any] = {
        "cite": cite,
        "session": f"{session_name} ({ordinal})",
        "bill_key": bill_key,
        "doc_type": doc_type,
        "version_label": row["version_label"],
        "api_document_id": row["api_document_id"],
        "file_name": row["file_name"],
        "source_md5": row["md5"],
        "pdf_url": pdf_url,
        "text_location": {
            "offset": offset,
            "returned_chars": returned_chars,
            "total_chars": total_chars,
        },
        "provenance": {"extracted_at": row["extracted_at"]},
    }
    pack_sha = _pack_sha(data_root, ordinal)
    if pack_sha:
        citation["provenance"]["text_pack_sha256"] = pack_sha
    return citation


def _doc_default_rank(row: sqlite3.Row) -> tuple[int, int, int]:
    """Sort key (higher wins) for choosing the default document version.

    Enrolled text is the canonical "final" version a reader wants by default,
    but it does NOT carry the highest ``api_document_id`` (a later reprint /
    duplicate often does — e.g. HB 2's enrolled "X" is doc 327081 while a
    68k-char re-slug "0" is doc 327209). Selecting by max doc-id therefore
    returned the wrong (often shorter) text. Ordering, most-preferred first:

    1. **enrolled** — ``version_label`` is exactly ``"X"`` (MT's modern
       enrolled marker), ``"EN"`` (the pre-2023 ``.en``/``_en`` fileName
       token), or ``"Enrolled"`` (stage-word fileNames). Matched exactly so
       ``"HB0002_X-pre_veto"`` does NOT qualify.
    2. **approved** — ``"AP"`` (``.ap``/``_ap``, approved-by-governor text).
       Nearly always coexists with an enrolled version that outranks it, but
       20151 HB 2 (the biennium budget bill) ships only ``HB0002_ap`` — without
       this tier its default text would be numbered draft "7".
    3. **highest numeric version_label** — plain integer labels ("1","2",...).
    4. **api_document_id** — final tiebreak only.
    """
    label = (row["version_label"] or "").strip()
    tier = {"X": 2, "EN": 2, "ENROLLED": 2, "AP": 1}.get(label.upper(), 0)
    numeric = int(label) if label.isdigit() else -1
    try:
        doc_id = int(row["api_document_id"])
    except (TypeError, ValueError):
        doc_id = 0
    return (tier, numeric, doc_id)


def get_bill_text(
    conn: sqlite3.Connection,
    data_root: str | Path,
    bill_key: str,
    session: Any = None,
    doc_type: str = "bill_text",
    version: str | None = None,
    offset: int = 0,
    limit: int = 20000,
) -> dict[str, Any]:
    """A character slice of an extracted document's markdown.

    Data source: PDFs from bills.legmt.gov, extracted to markdown by this repo's
    pipeline. Default document is the version-aware "final" ``bill_text`` --
    enrolled ("X") if present, else the highest numeric version (see
    ``_doc_default_rank``); ``version`` matches ``version_label``. Some doc types
    (fiscal notes especially) are image scans with no extracted text -- this
    returns an empty ``text`` and a ``note`` in that case. Character pagination
    via ``offset``/``limit``; never returns more than ``limit`` chars. Freshness
    comes from ``meta``.
    """
    ordinal, key = _locate_bill(
        conn, bill_key, session,
        lacks="this server carries no text for drafts",
    )
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 100000))

    rows = conn.execute(
        "SELECT doc_type, version_label, api_document_id, text_path, file_name,"
        " extraction, md5, extracted_at, text_rowid FROM documents"
        " WHERE session_ordinal = ? AND bill_key = ? AND doc_type = ?"
        " ORDER BY CAST(api_document_id AS INTEGER) DESC",
        (ordinal, key, doc_type),
    ).fetchall()
    if not rows:
        return {
            "error": (
                f"no {doc_type!r} documents for {key} in session {ordinal}"
            )
        }

    available = [r["version_label"] for r in rows]
    if version is not None:
        chosen = next(
            (r for r in rows if r["version_label"] == version), None
        )
        if chosen is None:
            return {
                "error": f"version {version!r} not found for {key} {doc_type}",
                "available_versions": available,
            }
    else:
        # Version-aware default: prefer enrolled ("X"), then highest numeric
        # label, doc-id only as a tiebreak (see _doc_default_rank).
        chosen = max(rows, key=_doc_default_rank)

    if not chosen["text_path"]:
        # Known unknown: the document exists but this corpus has no text for
        # it. Say why, and hand back a PDF link so the
        # reader can inspect the source directly.
        status = chosen["extraction"] or "suspect"
        reason = _EXTRACTION_REASONS.get(status, "no extracted text")
        pdf_url = _resolve_pdf_url(
            chosen["api_document_id"],
            session_ordinal=ordinal, bill_key=key, doc_type=doc_type,
        )
        note = (
            f"{doc_type} {chosen['version_label']!r} is indexed but has no "
            f"extracted text ({reason})."
        )
        if pdf_url:
            note += (
                " A direct PDF link is in `pdf_url` (a download ticket --"
                " re-request if it stops working)."
            )
        else:
            note += (
                " No PDF link could be resolved right now; retry, or find"
                f" document id {chosen['api_document_id']} on the bill's page"
                " at bills.legmt.gov."
            )
        return {
            "bill_key": key,
            "session_ordinal": ordinal,
            "doc_type": doc_type,
            "version_label": chosen["version_label"],
            "extraction": status,
            "api_document_id": chosen["api_document_id"],
            "file_name": chosen["file_name"],
            "pdf_url": pdf_url,
            "text": "",
            "total_chars": 0,
            "offset": offset,
            "available_versions": available,
            "note": note,
            "citation": _citation(
                conn, data_root, ordinal, key, doc_type, chosen,
                pdf_url, offset, 0, 0,
            ),
        }

    # From the DB, not from text_path: a refresh pulls the checkout minutes
    # before it installs the DB built from it, and a PDF can be replaced under
    # the same id, so the file can be a newer text than this row's md5.
    stored = conn.execute(
        "SELECT content FROM bill_texts_fts WHERE rowid = ?", (chosen["text_rowid"],)
    ).fetchone()
    if stored is None:
        return {
            "error": f"text for {key} {doc_type} was missing when this database was built"
        }
    content = stored["content"]

    slice_ = content[offset : offset + limit]
    return {
        "bill_key": key,
        "session_ordinal": ordinal,
        "doc_type": doc_type,
        "version_label": chosen["version_label"],
        "text": slice_,
        "total_chars": len(content),
        "offset": offset,
        "available_versions": available,
        "citation": _citation(
            conn, data_root, ordinal, key, doc_type, chosen,
            _resolve_pdf_url(
                chosen["api_document_id"],
                session_ordinal=ordinal, bill_key=key, doc_type=doc_type,
            ),
            offset, len(slice_), len(content),
        ),
    }


# --- tool 7: search_bill_text ------------------------------------------


# Relevance ranking is the one part of a text search whose cost is not capped
# by ``limit``: FTS5 scores every matching document (bm25 reads each one's
# position list) before it can return the best N, so the work grows with how
# COMMON the words are. A search whose estimated ranking work
# (:func:`_ranking_work`, in term occurrences) is above this budget is
# returned in document order instead, and says so.
#
# Calibrated on the 16,358-document corpus of 2026-11-29, per session, 100
# hits (estimate -> time ranked): "montana" 58k -> 24 ms, "state" 116k ->
# 47 ms, "section" 194k -> 39 ms, "of" 673k -> 494 ms, "the" 1.25M -> 1.2 s,
# "the" in the largest session 1.6M -> 1.5 s. The same "of"/"the" searches
# unranked take 35-125 ms. The budget sits in the gap between the words that
# rank in tens of milliseconds and the ones that take most of a second; the
# estimate is rough (it over-states "section"), so it is not set tighter.
# The shared Fly CPU is several times slower than these figures.
FTS_RANK_BUDGET = int(os.environ.get("MT_LEG_FTS_RANK_BUDGET", "300000"))

_FTS_TOKEN = re.compile(r"[^\W_]+")

def _fts_tokens(query: str) -> list[str]:
    """The query's words as FTS5's default tokenizer (unicode61) indexes
    them: case-folded, diacritics removed, split at anything that is not a
    letter or digit. Close enough for a frequency lookup; a word this gets
    wrong is simply not found and counts as rare."""
    folded = unicodedata.normalize("NFKD", (query or "").lower())
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    return list(dict.fromkeys(_FTS_TOKEN.findall(folded)))


def _text_rowid_span(conn: sqlite3.Connection, ordinal: int) -> tuple[int, int] | None:
    """The rowid range holding a session's ``bill_texts_fts`` rows.

    ``session_ordinal`` is an UNINDEXED column, so filtering on it alone makes
    FTS5 visit every match in every session and discard the others: a search
    of the 75 documents of 2027 walked all 16,358. The build inserts one
    session after another, so each session is a contiguous rowid run and a
    ``rowid BETWEEN`` bound (which FTS5 does use) confines the search to it.

    The build records each run in ``meta`` (``text_rowids_<ordinal>``,
    ``pipeline.db.build._load_documents``). It is read from there and never
    worked out here: finding it means reading ``session_ordinal`` off every
    row, and that column sits behind each document's full text, so the scan
    reads the whole corpus. Doing that on the first search of a session
    timed out on the live server (2026-11-29). Returns None, meaning no
    bound, for a DB built before the runs were recorded or a session with no
    text.
    """
    row = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (f"text_rowids_{ordinal}",)
    ).fetchone()
    if row is None or not row[0]:
        return None
    lo, _, hi = row[0].partition(",")
    return int(lo), int(hi)


def _ranking_work(
    conn: sqlite3.Connection, query: str, session_docs: int | None
) -> int:
    """An upper estimate of what ranking this search costs, in term
    occurrences bm25 would read.

    From the FTS5 vocabulary (an index lookup per word): a word in ``doc``
    documents with ``cnt`` occurrences costs ``cnt / doc`` per matching
    document. Every word must match (implicit AND), so the rarest word caps
    the number of matching documents, as does the size of the session. A word
    the index does not hold matches nothing: no work.
    """
    tokens = _fts_tokens(query)
    if not tokens:
        return 0
    try:
        # In the temp schema, so it works on the server's read-only (mode=ro)
        # connections and adds nothing to the DB file.
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS temp.bill_texts_vocab"
            " USING fts5vocab(main, bill_texts_fts, row)"
        )
    except sqlite3.OperationalError:
        # A connection that forbids even temp tables (PRAGMA query_only):
        # no estimate, so rank as before; the tool timeout still applies.
        return 0
    matching = session_docs
    per_doc = 0.0
    for token in tokens:
        row = conn.execute(
            "SELECT doc, cnt FROM temp.bill_texts_vocab WHERE term = ?", (token,)
        ).fetchone()
        if row is None or not row[0]:
            return 0
        matching = row[0] if matching is None else min(matching, row[0])
        per_doc += row[1] / row[0]
    return int((matching or 0) * per_doc)


def text_search(
    conn: sqlite3.Connection,
    query: str,
    session: Any = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Full-text search across extracted document text (FTS5).

    Data source: extracted bill/document markdown. User text is quoted before
    ``MATCH`` (injection-safe). Returns ``{"results": [...], "ranked": bool}``;
    each hit has a 64-char ``snippet`` of context. Covers every session with
    extracted text (2001+ archive sessions via text packs, plus the live
    plane); suspect/failed documents have no text to match -- see
    :func:`unsearchable_docs` for the known-unknowns summary the server
    attaches. Freshness comes from ``meta``.

    The work is bounded two ways (issue #14). The search is confined to the
    session's own rows (:func:`_text_rowid_span`). And hits come best-first
    (bm25) only while ranking is affordable: when the words are so common
    that scoring every match would exceed ``FTS_RANK_BUDGET``, the first
    ``limit`` matches are returned in document order with ``ranked`` false.
    """
    ordinal = resolve_session(conn, session)
    limit = max(1, min(int(limit), 100))
    span = _text_rowid_span(conn, ordinal)
    ranked = (
        _ranking_work(conn, query, span[1] - span[0] + 1 if span else None)
        <= FTS_RANK_BUDGET
    )
    where = "bill_texts_fts MATCH ? AND session_ordinal = ?"
    args: list[Any] = [_quote_fts(query), ordinal]
    if span:
        where += " AND rowid BETWEEN ? AND ?"
        args += span
    rows = conn.execute(
        f"""
        SELECT bill_key, doc_type, version_label, session_ordinal,
               snippet(bill_texts_fts, 1, '[', ']', ' ... ', 64) AS snippet
        FROM bill_texts_fts
        WHERE {where}
        {"ORDER BY rank" if ranked else ""}
        LIMIT ?
        """,
        (*args, limit),
    ).fetchall()
    hits = []
    for r in rows:
        hit = {
            "bill_key": r["bill_key"],
            "doc_type": r["doc_type"],
            "version_label": r["version_label"],
            "session_ordinal": r["session_ordinal"],
            "snippet": r["snippet"],
        }
        # Citation anchor: the permanent docs-service identifier for this
        # hit's document, so a hit is citable without a second tool call
        # (get_bill_text mints the full citation + fresh PDF link).
        doc = conn.execute(
            "SELECT api_document_id, file_name FROM documents"
            " WHERE session_ordinal = ? AND bill_key = ? AND doc_type = ?"
            " AND version_label = ?"
            " ORDER BY CAST(api_document_id AS INTEGER) DESC LIMIT 1",
            (ordinal, r["bill_key"], r["doc_type"], r["version_label"]),
        ).fetchone()
        if doc:
            hit["api_document_id"] = doc["api_document_id"]
            hit["file_name"] = doc["file_name"]
        hits.append(hit)
    return {"results": hits, "ranked": ranked}


def search_bill_text(
    conn: sqlite3.Connection,
    query: str,
    session: Any = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """The hits of :func:`text_search`, without its ``ranked`` flag."""
    return text_search(conn, query, session, limit)["results"]


def unsearchable_docs(
    conn: sqlite3.Connection,
    ordinal: int,
    matched_bill_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Known-unknowns summary for a session: indexed docs with no text.

    Suspect (image-scan) and failed (upstream empty file) documents exist in
    the index but cannot appear in FTS results. This returns their count by
    status, and -- when ``matched_bill_keys`` is given -- the specific
    text-less documents belonging to those bills, so a searcher learns "this
    bill also has a fiscal note nobody can search". Call ``get_bill_text``
    with the bill/doc_type/version to get a fresh PDF link for one of them.
    """
    rows = conn.execute(
        "SELECT bill_key, doc_type, version_label, api_document_id,"
        " file_name, extraction FROM documents"
        " WHERE session_ordinal = ? AND text_path IS NULL",
        (ordinal,),
    ).fetchall()
    by_status: dict[str, int] = {}
    for r in rows:
        status = r["extraction"] or "suspect"
        by_status[status] = by_status.get(status, 0) + 1
    result: dict[str, Any] = {
        "count": len(rows),
        "by_status": by_status,
        "note": (
            f"{len(rows)} indexed document(s) in this session have no"
            " extracted text (image scans or upstream download failures) and"
            " cannot match any search. Use get_bill_text for a specific one"
            " to get details and a PDF link."
        ),
    }
    if matched_bill_keys:
        result["for_matched_bills"] = [
            {
                "bill_key": r["bill_key"],
                "doc_type": r["doc_type"],
                "version_label": r["version_label"],
                "extraction": r["extraction"] or "suspect",
                "file_name": r["file_name"],
            }
            for r in rows
            if r["bill_key"] in matched_bill_keys
        ]
    return result


# --- tool 8: get_legislator --------------------------------------------


def get_legislator(
    conn: sqlite3.Connection, name_or_district: str, session: Any = None
) -> dict[str, Any]:
    """A legislator's profile, committees, sponsored and carried bills, and
    voting stats.

    Data source: bills.legmt.gov via this repo's pipeline. Resolves by
    legislator id ("135"), district ("HD 42"/"SD 13"), name (LIKE), or
    person_key. Committees/ballots exist only for live-plane sessions.
    Freshness comes from ``meta``.
    """
    ordinal = resolve_session(conn, session)
    # Collapse runs of whitespace on both sides of the name match: the upstream
    # roster has carried names like "Gayle  Lammers" (two spaces, from a
    # trailing space in ``firstName``), and "Gayle Lammers" typed by a client
    # must still find them. ``_collapsed_name_sql`` folds the column the same way.
    ident = " ".join((name_or_district or "").split())

    leg = None
    if ident.isdigit():
        # A legislator id, as requester / sponsor blocks report it.
        leg = conn.execute(
            "SELECT * FROM legislators WHERE session_ordinal = ? AND id = ?",
            (ordinal, int(ident)),
        ).fetchone()
        if leg is None:
            elsewhere = [
                str(r["session_ordinal"])
                for r in conn.execute(
                    "SELECT session_ordinal FROM legislators WHERE id = ?"
                    " ORDER BY session_ordinal DESC",
                    (int(ident),),
                )
            ]
            hint = (
                f"; it is on the roster of session {', '.join(elsewhere)}"
                if elsewhere
                else ""
            )
            return {
                "error": f"no legislator with id {int(ident)} in {ordinal}{hint}"
            }
    dm = _DISTRICT_RE.match(ident)
    if leg is None and dm:
        district = f"{dm.group(1).upper()} {dm.group(2)}"
        # A district can legitimately map to more than one row when a mid-session
        # replacement occurs (both members cast ballots in the same session and
        # both must remain resolvable). Prefer the member who actually cast
        # ballots, then the most recent id (the current seat-holder), so a
        # district query always returns the real representative rather than a
        # zero-ballot shadow record.
        leg = conn.execute(
            "SELECT l.* FROM legislators l WHERE l.session_ordinal = ?"
            " AND UPPER(l.district) = ?"
            " ORDER BY (SELECT COUNT(*) FROM ballots b"
            "           WHERE b.session_ordinal = l.session_ordinal"
            "           AND b.legislator_id = l.id) DESC, l.id DESC"
            " LIMIT 1",
            (ordinal, district),
        ).fetchone()
    if leg is None:
        leg = conn.execute(
            "SELECT * FROM legislators WHERE session_ordinal = ?"
            " AND person_key = ?",
            (ordinal, ident.lower()),
        ).fetchone()
    if leg is None:
        leg = conn.execute(
            "SELECT * FROM legislators WHERE session_ordinal = ?"
            f" AND {_collapsed_name_sql('display_name')} LIKE ?{_LIKE_ESCAPE}"
            " ORDER BY display_name LIMIT 1",
            (ordinal, _like_contains(ident)),
        ).fetchone()
    if leg is None:
        return {
            "error": f"no legislator matching {name_or_district!r} in {ordinal}"
        }

    committees = [
        {"committee_id": c["committee_id"], "name": c["name"], "role": c["role"]}
        for c in conn.execute(
            """
            SELECT cm.committee_id, cm.role, c.name
            FROM committee_members cm
            JOIN committees c ON c.session_ordinal = cm.session_ordinal
                             AND c.id = cm.committee_id
            WHERE cm.session_ordinal = ? AND cm.legislator_id = ?
            ORDER BY c.name
            """,
            (ordinal, leg["id"]),
        )
    ]

    def _bills_where(column: str) -> list[dict[str, Any]]:
        # ``column`` is one of two literals below, never user input.
        return [
            {"bill_key": b["bill_key"], "title": b["title"],
             "status_label": b["status_label"], "status": b["status"]}
            for b in conn.execute(
                "SELECT bill_key, title, status_label, status FROM bills"
                f" WHERE session_ordinal = ? AND {column} = ? ORDER BY bill_number",
                (ordinal, leg["id"]),
            )
        ]

    sponsored = _bills_where("sponsor_id")
    # Bills this member carried in the second chamber (#71).
    carried = _bills_where("carrier_id")

    tally = conn.execute(
        """
        SELECT
          COUNT(*) AS total,
          SUM(CASE WHEN LOWER(choice) IN ('yes','y','aye') THEN 1 ELSE 0 END) AS yes,
          SUM(CASE WHEN LOWER(choice) IN ('no','n','nay') THEN 1 ELSE 0 END) AS no
        FROM ballots
        WHERE session_ordinal = ? AND legislator_id = ?
        """,
        (ordinal, leg["id"]),
    ).fetchone()

    return {
        "profile": {
            "id": leg["id"],
            "person_key": leg["person_key"],
            "display_name": leg["display_name"],
            "party": leg["party"],
            "chamber": leg["chamber"],
            "district": leg["district"],
        },
        "committees": committees,
        "sponsored_bills": sponsored,
        "carried_bills": carried,
        "voting_stats": {
            "ballots_cast": tally["total"] or 0,
            "yes": tally["yes"] or 0,
            "no": tally["no"] or 0,
        },
    }


# --- tool 9: get_committee ---------------------------------------------


def get_committee(
    conn: sqlite3.Connection, name: str, session: Any = None
) -> dict[str, Any]:
    """A committee's roster, hearings held, and bills it acted on.

    Data source: bills.legmt.gov via this repo's pipeline. Committees/hearings
    exist only for live-plane sessions. Freshness comes from ``meta``.
    """
    ordinal = resolve_session(conn, session)
    comm = conn.execute(
        "SELECT * FROM committees WHERE session_ordinal = ?"
        f" AND name LIKE ?{_LIKE_ESCAPE} ORDER BY name LIMIT 1",
        (ordinal, _like_contains(name)),
    ).fetchone()
    if comm is None:
        return {"error": f"no committee matching {name!r} in session {ordinal}"}

    members = [
        {
            "legislator_id": m["legislator_id"],
            "name": m["display_name"],
            "party": m["party"],
            "role": m["role"],
        }
        for m in conn.execute(
            """
            SELECT cm.legislator_id, cm.role, l.display_name, l.party
            FROM committee_members cm
            LEFT JOIN legislators l ON l.session_ordinal = cm.session_ordinal
                                   AND l.id = cm.legislator_id
            WHERE cm.session_ordinal = ? AND cm.committee_id = ?
            ORDER BY cm.role, l.display_name
            """,
            (ordinal, comm["id"]),
        )
    ]

    hearings = [
        {"bill_key": h["bill_key"], "date": h["date"], "location": h["location"]}
        for h in conn.execute(
            "SELECT bill_key, date, location FROM hearings"
            " WHERE session_ordinal = ? AND committee_id = ? ORDER BY date",
            (ordinal, comm["id"]),
        )
    ]

    bills_acted = [
        r["bill_key"]
        for r in conn.execute(
            "SELECT DISTINCT bill_key FROM actions"
            " WHERE session_ordinal = ? AND committee_id = ? ORDER BY bill_key",
            (ordinal, comm["id"]),
        )
    ]

    return {
        "committee": {
            "id": comm["id"],
            "name": comm["name"],
            "chamber": comm["chamber"],
            "committee_type": comm["committee_type"],
        },
        "members": members,
        "hearings": hearings,
        "bills_acted_on": bills_acted,
    }


# --- tool 10: whats_new ------------------------------------------------


def _changes_filtered(
    conn: sqlite3.Connection,
    since: str,
    session: Any,
    bill_key: str | None,
    change_types: list[str] | None,
) -> tuple[str, list[Any]]:
    """The ``FROM changelog WHERE ...`` of ``whats_new`` and its parameters."""
    where = ["ts >= ?"]
    params: list[Any] = [_parse_timestamp(since, "since", tz="utc")]
    unknown = sorted(set(change_types or []) - set(CHANGE_TYPES))
    if unknown:
        raise QueryError(
            f"unknown change_types {unknown}; valid: {', '.join(CHANGE_TYPES)}"
        )
    if session is not None and str(session).strip() != "":
        # Only validate; an absent ``session`` means "all sessions" here, not
        # the default one, so the resolver's fallback must not apply.
        where.append("session_ordinal = ?")
        params.append(resolve_session(conn, session))
    if bill_key:
        lc = normalize_lc_key(bill_key)
        if lc is not None:
            # The LC's draft events, plus the bill_introduced entry that
            # carries it, so one key follows a draft across introduction.
            where.append(
                "(bill_key = ? OR json_extract(detail, '$.lc_identifier') = ?)"
            )
            params.extend([lc, lc])
        else:
            where.append("bill_key = ?")
            params.append(normalize_bill_key(bill_key))
    if change_types:
        placeholders = ",".join("?" for _ in change_types)
        where.append(f"change_type IN ({placeholders})")
        params.extend(change_types)

    return " FROM changelog WHERE " + " AND ".join(where), params


def whats_new(
    conn: sqlite3.Connection,
    since: str,
    session: Any = None,
    bill_key: str | None = None,
    change_types: list[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Changelog entries since a timestamp (the primary live-session tool).

    Data source: this repo's scrape changelog. Entries exist only from scrapes
    run after changelog integration (2026-07-05); older history is absent by
    design, except a pre-session's drafting history, replayed once from the
    drafts' own status lists (``detail.seeded``). ``ts`` is when the scrape
    saw the change (seeded entries: the upstream time), in UTC. A draft
    status an earlier scrape failed to report is logged by the next one
    (``detail.backfilled``, ``ts`` that scrape's time). ``since`` is
    an ISO date or datetime (UTC unless it carries an offset); optional
    ``session``, ``bill_key``, and ``change_types`` filters. Ordered newest
    first; ``offset`` skips that many entries (see :func:`count_changes`). A malformed ``since`` or unknown change type raises
    :class:`QueryError` rather than matching nothing.
    """
    limit = max(1, min(int(limit), 1000))
    offset = max(0, int(offset))
    tail, params = _changes_filtered(conn, since, session, bill_key, change_types)
    sql = (
        "SELECT id, ts, session_ordinal, bill_key, change_type, summary, detail"
        + tail
        + " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?"
    )
    params.extend([limit, offset])
    return [
        {
            "id": r["id"],
            "ts": r["ts"],
            "session_ordinal": r["session_ordinal"],
            "bill_key": r["bill_key"],
            "change_type": r["change_type"],
            "summary": r["summary"],
            "detail": _dumps_json(r["detail"]),
        }
        for r in conn.execute(sql, params)
    ]


def count_changes(
    conn: sqlite3.Connection,
    since: str,
    session: Any = None,
    bill_key: str | None = None,
    change_types: list[str] | None = None,
) -> int:
    """How many entries ``whats_new`` would page through for these filters."""
    tail, params = _changes_filtered(conn, since, session, bill_key, change_types)
    return conn.execute("SELECT count(*)" + tail, params).fetchone()[0]
