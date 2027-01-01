"""FastMCP stdio server exposing the derived Montana legislation DB.

A local, network-free MCP server over ``data/db/mt_legislation.db`` (built by
``pipeline.db.build`` from committed canonical data). AI agents register it and
query Montana legislation through its read-only tools. Cross-tool guidance
for clients is sent at initialize from ``SERVER_INSTRUCTIONS``.

Startup freshness: if the DB is missing, or its ``meta.git_commit`` differs from
the repo's current ``git rev-parse HEAD``, the DB is rebuilt (logged to
stderr; ~30s locally for the full corpus — this stdio entrypoint blocks until
the rebuild completes; ``mcp_server.remote`` instead serves the existing DB
while installing the prebuilt artifact for HEAD in the background, see
``mcp_server.refresh``). Override the DB path with ``MT_LEG_DB_PATH``; pass
``--no-rebuild`` to skip the freshness check (used by tests).

Every tool returns JSON-serializable dicts and appends a ``_meta`` freshness
block: ``{data_built_at, data_git_commit, sessions: {ordinal: last_scraped},
upstream_checked_at, stale, stale_after_hours}`` (see ``mcp_server.freshness``).

Tools run in worker threads, not on the event loop, and each thread reads
through its own connection -- see ``_threaded_tool`` and ``_conn``.
"""

from __future__ import annotations

import argparse
import functools
import logging
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from mcp_server import queries as q
from mcp_server.freshness import CheckStore

logger = logging.getLogger("mcp_server")

_CODE_ROOT = Path(__file__).resolve().parents[1]

# Populated in main(); the connection is opened read-only after any rebuild.
# This one belongs to the event loop (/healthz reads it, and its being None is
# the remote server's "not ready yet" signal). Worker threads do not share it;
# they clone it per thread from _CONN_PATH -- see _conn().
_CONN: sqlite3.Connection | None = None
_CONN_PATH: Path | None = None
# Bumped by every set_connection(). A worker thread compares its cached
# connection's generation against this to notice a refresh swap.
_CONN_GENERATION = 0

_local = threading.local()

# Upstream-check reports (mcp_server.freshness); the remote server installs
# one, the stdio server leaves it None and _meta reports the check unknown.
_CHECKS: CheckStore | None = None

# Sent to every client in the MCP ``initialize`` result. Cross-tool guidance
# only: what a client gets wrong when it reads each tool docstring alone.
# Rules, not facts -- no session ordinals, counts or dates, which go stale
# (tests/test_server_instructions.py enforces that, and that every tool is
# named here or deliberately exempt). Clients cache it; a change reaches them
# when they refresh or reconnect the connector.
SERVER_INSTRUCTIONS = """\
Montana Legislature data, read-only: bills, unintroduced bill drafts (LC \
numbers), actions, votes, document text, legislators, committees, and a \
changelog. Results carry `_meta`; when asked how current an answer is, quote \
`_meta.upstream_checked_at` (if null, `_meta.data_built_at`).

Sessions: call `list_sessions` first. Address a session by its `ordinal`, \
never its `session_id`. With `session` omitted, bill tools use the newest \
session that has bills; `search_drafts` (and `facet_counts`, unless scoped to \
bills) the newest that has drafts; `whats_new` covers every session. The \
newest session may have little history yet, so pass an earlier ordinal for \
past votes or outcomes. Each session's `coverage` lists what is held for it. \
Per-legislator ballots, hearings and rosters (`get_vote`, `get_committee`, \
`get_legislator`) exist only for live-plane sessions, and document text only \
where `coverage` lists it. Outside a session's coverage, an empty or \
not-found result means not recorded, not that nothing happened.

Drafts and bills: before and early in a session most proposals are \
unintroduced drafts, so to answer whether something has been proposed use \
`search_drafts` as well as `search_bills`. An LC number identifies an item \
before and after introduction, and `get_bill`, `get_bill_actions`, \
`get_vote` and `get_bill_text` all accept one. `get_bill` returns the draft \
or the bill it became. For a draft not yet introduced the other three return \
an `error` with `is_draft: true` and the draft's `url`: it exists, but has \
no bill actions, votes or text here. Read its text at that `url`. Many draft \
titles are placeholders ("Generally revise ... laws") that do not describe \
content.

Searching: `query` on `search_drafts` and `facet_counts` matches any \
substring of a title or subject by default, so "AI" also matches "paid". \
Pass `match="word"` for short terms and acronyms: whole words only, with a \
trailing `*` for a word prefix. `search_bills` and `search_bill_text` always \
match whole words. Subject tags are the Legislature's own \
and are broad; `facet_counts(group_by="subject")` lists them.

Paging: `search_bills`, `search_drafts` and `whats_new` return `total` and \
`next_offset`. Follow `next_offset` until it is null before calling a list \
complete.

Time: status and action dates are Montana local time with no offset; \
changelog `ts` is UTC.

Quoting text: include `citation.cite` and `pdf_url` from `get_bill_text`. \
Some documents, fiscal notes especially, are image scans with no extracted \
text.
"""

mcp = FastMCP("mt-legislation", instructions=SERVER_INSTRUCTIONS)


# --- freshness + connection --------------------------------------------


def repo_root() -> Path:
    env = os.environ.get("MT_LEG_REPO_ROOT")
    return Path(env).resolve() if env else _CODE_ROOT


def data_root() -> Path:
    return repo_root() / "data"


def _db_path() -> Path:
    env = os.environ.get("MT_LEG_DB_PATH")
    return Path(env) if env else data_root() / "db" / "mt_legislation.db"


def _current_git_commit() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root()),
            capture_output=True,
            text=True,
            check=True,
        )
        return out.stdout.strip() or "unknown"
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "unknown"


def _db_meta_value(db_path: Path, key: str) -> str | None:
    """Read one `meta` key from a DB without disturbing the live connection."""
    if not db_path.exists():
        return None
    try:
        c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = c.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
            return row[0] if row else None
        finally:
            c.close()
    except sqlite3.Error:
        return None


def _db_git_commit(db_path: Path) -> str | None:
    return _db_meta_value(db_path, "git_commit")


def _db_schema_version(db_path: Path) -> str | None:
    """The DB's stamped `meta.schema_version`, or None if absent/unreadable.

    Compared against `pipeline.db.build.SCHEMA_VERSION` before a DB built by
    an older checkout is served. Every DB this pipeline has ever produced
    stamps this key, so None means the file is unreadable or not ours —
    treat it like a mismatch, not like a match.
    """
    return _db_meta_value(db_path, "schema_version")


def ensure_fresh_db(db_path: Path, *, rebuild: bool = True) -> None:
    """Rebuild the DB if missing or built from a different git commit."""
    if not rebuild:
        if not db_path.exists():
            raise FileNotFoundError(
                f"DB {db_path} missing and --no-rebuild was set"
            )
        return
    current = _current_git_commit()
    built = _db_git_commit(db_path)
    if built is not None and built == current:
        logger.info("DB is fresh (git_commit=%s)", current[:12])
        return
    reason = "missing" if built is None else f"stale ({built[:12]} != {current[:12]})"
    logger.info(
        "Rebuilding DB (%s); the full corpus takes ~30s locally...",
        reason,
    )
    from pipeline.db import build as build_mod

    build_mod.build(db_path, data_root())
    logger.info("DB rebuild complete: %s", db_path)


def _open_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        f"file:{db_path}?mode=ro", uri=True, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    return conn


def _conn_file(conn: sqlite3.Connection) -> Path | None:
    """The file a connection's ``main`` database was opened from, if any.

    Read back off the connection rather than threaded through every caller so
    that any connection handed to ``set_connection`` -- including ones tests
    open themselves -- can be re-opened per worker thread.
    """
    for _seq, name, path in conn.execute("PRAGMA database_list"):
        if name == "main":
            return Path(path) if path else None
    return None  # pragma: no cover - sqlite always reports a 'main' database


def set_connection(
    conn: sqlite3.Connection | None,
) -> sqlite3.Connection | None:
    """Swap the module-global connection; returns the previous one (caller closes).

    Also records the DB path and bumps the generation counter, which is how
    worker threads learn their own connection is stale. Every swap must go
    through here: assigning ``_CONN`` directly leaves worker threads reading
    an inode the refresher is about to unlink.
    """
    global _CONN, _CONN_PATH, _CONN_GENERATION
    path = _conn_file(conn) if conn is not None else None
    if conn is not None and path is None:
        # A connection with no file (:memory:, a temp DB) cannot be re-opened
        # per worker thread. Refuse here, where the mistake is, rather than
        # letting every tool call fail later with "server not initialized".
        raise ValueError("set_connection needs a file-backed database")
    previous = _CONN
    _CONN = conn
    _CONN_PATH = path
    _CONN_GENERATION += 1
    return previous


def _conn() -> sqlite3.Connection:
    """The calling thread's own read-only connection to the live DB.

    Tools run in worker threads (see ``_threaded_tool``), and sharing the
    module-global connection with them would defeat the offload: CPython's
    sqlite3 is built serialized, so one connection runs one statement at a
    time and every thread would queue on it. (It is opened
    ``check_same_thread=False`` only so the event loop's thread and the
    refresher can hand it around; that flag does not make concurrent use
    parallel.) So each thread opens its own against the same file, and keeps
    it -- sqlite's page cache is per connection, so re-connecting per call
    would throw away the warm cache that makes the second FTS query on a
    session cheap.

    Refresh safety: ``refresh.Refresher`` rebuilds to a temp file,
    ``os.replace``s it over the DB path, and swaps the module-global
    connection. That swap bumps ``_CONN_GENERATION``, so the next call on each
    thread sees its cached connection predates the swap, closes it, and
    re-opens the path -- which now resolves to the new inode. Closing rather
    than dropping the reference is the point: it is what stops a thread from
    pinning an unlinked multi-GB file open for the life of the process.
    """
    # Read the generation before the path, never the other way around: a swap
    # landing in between then costs one redundant re-open on the next call,
    # whereas the reverse order would stamp a connection to the *old* file
    # with the *new* generation and never notice.
    generation = _CONN_GENERATION
    cached = getattr(_local, "conn", None)
    if cached is not None:
        if _local.generation == generation:
            return cached
        _local.conn = None
        try:
            cached.close()
        except sqlite3.Error:  # pragma: no cover - defensive
            pass
    if _CONN is None or _CONN_PATH is None:
        raise RuntimeError("server not initialized; call main()")
    _local.conn = _open_ro(_CONN_PATH)
    _local.generation = generation
    return _local.conn


def set_check_store(store: CheckStore | None) -> None:
    """Install the upstream-check store ``_meta`` reads (remote server only)."""
    global _CHECKS
    _CHECKS = store


def _with_meta(payload: Any) -> dict[str, Any]:
    """Wrap a tool result and append the shared ``_meta`` freshness block."""
    meta = q.build_meta(_conn(), _CHECKS)
    if isinstance(payload, dict):
        out = dict(payload)
    else:
        out = {"results": payload}
    out["_meta"] = meta
    return out


# --- tools --------------------------------------------------------------


# Ceiling on the worker threads tool calls may occupy at once. The machine is
# one shared vCPU: past a handful of concurrent readers the queries contend
# for that core instead of overlapping on it, and every thread's connection
# carries its own sqlite page cache, so anyio's default of 40 buys memory
# pressure, not throughput. 4 is a few readers for one core.
#
# A secondary effect worth knowing about, not sizing for: `_conn` closes a
# stale connection lazily, on the owning thread's next call, so a worker that
# is reused without being pruned can hold a replaced, already-unlinked DB
# file open until its next tool call. anyio reuses idle workers LIFO and
# prunes the others on the next submit, so in practice that is one ghost at
# most, and the next call on that thread clears it. The cap does not change
# that; the per-call generation check does.
TOOL_THREAD_LIMIT = 4

# Longest a single tool call may run, queue time included, before the caller
# gets an error instead of waiting. Without this the offload turns a burst of
# slow queries into a silent pile-up: callers that have already timed out and
# retried keep their worker threads busy, the backlog behind the four tokens
# grows, and /healthz stays green throughout, so nothing restarts anything.
# 30 s is well past the slowest measured query (before #14 bounded it,
# search_bill_text on a stop word: ~2 s locally, tens of seconds on
# shared-cpu-1x) and well inside the
# 60 s HTTP timeouts clients and the Fly proxy use.
TOOL_TIMEOUT = float(os.environ.get("MT_LEG_TOOL_TIMEOUT", "30"))

# Dedicated limiter rather than anyio's per-loop default: it needs no startup
# hook, it caps only tool offloads (a sync route or background task elsewhere
# in the app keeps its own budget), and it applies to the stdio entrypoint
# too. Created at import outside any loop, anyio hands back an adapter that
# binds to the loop on first use.
_TOOL_LIMITER = anyio.CapacityLimiter(TOOL_THREAD_LIMIT)


def _threaded_tool(fn):
    """Register ``fn`` as an MCP tool that executes off the event loop.

    mcp 1.28.1 calls a non-coroutine tool directly on the asyncio event loop
    (``func_metadata.call_fn_with_arg_validation`` branches on
    ``fn_is_async``), so every SQLite query used to run there. For the whole
    duration of one the process answered no other client and -- the part that
    turns a slow query into an outage -- no ``/healthz``. Enough consecutive
    failed checks and Fly restarts the machine, which on this
    ``min_machines_running = 1`` deploy is a total outage that recurs as long
    as the traffic does. Awaiting ``anyio.to_thread.run_sync`` instead moves
    the query to a worker thread, so the health check and every other caller
    keep being served; a pathological query becomes a latency problem rather
    than a liveness one.

    Bounded, so latency cannot quietly become the new outage: the call is
    wrapped in ``anyio.fail_after(TOOL_TIMEOUT)`` and the offload is
    ``abandon_on_cancel=True``. On timeout -- or if the client goes away and
    the request is cancelled -- the awaiting task returns at once, and the
    worker's connection is ``interrupt()``ed so the SQLite statement aborts
    and the thread frees its limiter token instead of finishing a query
    nobody will read. The connection survives an interrupt; the thread
    reuses it on its next call.

    ``functools.wraps`` carries ``__name__``, ``__doc__`` and ``__wrapped__``
    across, and FastMCP derives the tool's schema from ``inspect.signature``
    (which follows ``__wrapped__``) and its description from ``__doc__``, so
    the advertised tool surface is unchanged.
    """

    @functools.wraps(fn)
    async def run_in_thread(*args: Any, **kwargs: Any) -> dict[str, Any]:
        holder: dict[str, sqlite3.Connection] = {}

        def call() -> dict[str, Any]:
            holder["conn"] = _conn()
            try:
                return fn(*args, **kwargs)
            except q.QueryError as exc:
                # Wrong session or missing bill: the same in-band shape every
                # tool already uses for not-found, not an MCP protocol error.
                # A draft that exists but is not a bill yet adds what the
                # client needs to carry on (is_draft, lc_identifier, url).
                return _with_meta(
                    {"error": str(exc), **getattr(exc, "extra", {})}
                )

        try:
            with anyio.fail_after(TOOL_TIMEOUT):
                return await anyio.to_thread.run_sync(
                    call, abandon_on_cancel=True, limiter=_TOOL_LIMITER
                )
        except TimeoutError:
            _interrupt(holder.get("conn"))
            raise ToolError(
                f"{fn.__name__} exceeded {TOOL_TIMEOUT:g}s; narrow the query "
                "(a rarer search term, a session filter, a smaller limit)"
            ) from None
        except BaseException:
            # Cancellation (client gone) or the tool's own error. Interrupting
            # an idle connection is harmless; interrupting a running one is
            # the point.
            _interrupt(holder.get("conn"))
            raise

    mcp.tool()(run_in_thread)
    return run_in_thread


def _interrupt(conn: sqlite3.Connection | None) -> None:
    if conn is None:
        return
    try:
        conn.interrupt()
    except sqlite3.Error:  # pragma: no cover - already closed
        pass


@_threaded_tool
def list_sessions() -> dict[str, Any]:
    """List every legislative session in the catalog.

    Data source: bills.legmt.gov API via this repo's pipeline. Returns each
    session's ordinal, name, plane (live/archive), coverage (archive sessions
    lack ballots/hearings/committees), last-scraped time, bill counts, and
    ``draft_count`` (unintroduced LC drafts; live sessions only -- before a
    session convenes these are all it has). Freshness is in ``_meta``.
    """
    return _with_meta({"sessions": q.list_sessions(_conn())})


def _page_info(total: int, offset: Any, returned: int) -> dict[str, Any]:
    """``total`` plus the ``next_offset`` to request, or None on the last page."""
    start = max(0, int(offset or 0))
    end = start + returned
    return {"total": total, "next_offset": end if returned and end < total else None}


@_threaded_tool
def search_bills(
    query: str | None = None,
    session: int | None = None,
    status: str | None = None,
    sponsor: str | None = None,
    bill_type: str | None = None,
    limit: int = 20,
    drafter: str | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """Search or filter bills within one session.

    Data source: bills.legmt.gov API via this repo's pipeline. ``query`` runs a
    full-text search over titles + subjects (user text is quoted, never
    interpreted as search syntax), which matches whole words already, so there
    is no ``match`` option here; without it, a filtered scan. Filters:
    ``status`` (status or status_label), ``sponsor`` (legislator name),
    ``drafter`` (name of the Legislative Services staff member who drafted the
    bill, e.g. "johnson"; partial, case-insensitive), ``bill_type``. Each result
    carries ``sponsor``, ``carrier`` (the member carrying it in the second
    chamber), ``drafter`` and ``fiscal_analyst``. ``session`` defaults to the
    newest session with bills; archive sessions carry less detail (drafter
    only, no carrier or fiscal analyst). An unknown ``session`` returns
    ``error`` naming the valid ordinals. An empty result in a session that has
    no bills yet carries a ``note`` saying so. Paging: ``limit`` is capped at
    200; ``total`` is the full match count and ``next_offset`` (null on the last
    page) is the ``offset`` to pass for the next page. Ordered by bill number.
    Freshness is in ``_meta``.
    """
    conn = _conn()
    bills = q.search_bills(
        conn, query, session, status, sponsor, bill_type, limit,
        drafter=drafter, offset=offset,
    )
    total = q.count_bills(
        conn, query, session, status, sponsor, bill_type, drafter=drafter
    )
    payload: dict[str, Any] = {
        "bills": bills,
        **_page_info(total, offset, len(bills)),
    }
    if total == 0:
        note = q.session_note(conn, q.resolve_session(conn, session), what="bills")
        if note:
            payload["note"] = note
    return _with_meta(payload)


@_threaded_tool
def search_drafts(
    query: str | list[str] | None = None,
    session: int | None = None,
    drafter: str | None = None,
    requester_type: str | None = None,
    limit: int = 20,
    offset: int = 0,
    subject: str | list[str] | None = None,
    requester: str | None = None,
    status: str | None = None,
    changed_since: str | None = None,
    compact: bool = False,
    match: str = "substring",
) -> dict[str, Any]:
    """Search unintroduced LC (Legislative Council) draft requests.

    Data source: bills.legmt.gov API via this repo's pipeline; live sessions
    only. Drafts are bill requests not yet introduced: an LC number, short
    title and subjects, but no bill number or text. Filters (AND together; a
    list within one means OR):
    ``query`` keyword(s) matched against the title and the subjects
    (``["privacy", "surveillance"]``); ``subject`` subject name(s) only;
    ``match`` how ``query`` matches: ``substring`` (default; any part of a
    word, so "AI" also finds "paid") or ``word`` (whole words,
    case-insensitive; a trailing ``*`` is a word prefix, so "data center*"
    finds "data centers"; use it for short terms and acronyms);
    ``requester`` a requester id or name ("Kassmier", "Energy and
    Technology"); ``requester_type`` (``LEGISLATOR``, ``AGENCY``,
    ``NON_STANDING_COMMITTEE``, ``STANDING_COMMITTEE``); ``drafter`` the
    drafting staff member's name; ``status`` part of the drafting status
    ("assembly"); ``changed_since`` current status dated on/after an ISO date
    or datetime (upstream records Montana local time).
    Each draft carries ``requester`` as ``{type, id, name, party, district}``
    (party/district for legislators), ``drafter`` as ``{id, name, title}``,
    and ``url``, its bills.legmt.gov page.
    Paging, ordered by LC number: ``total`` is the full match count and
    ``next_offset`` (null on the last page) is the ``offset`` to pass for the
    next page, so a whole session can be enumerated. ``compact=true`` returns
    flat rows (title, status, subjects, drafter and requester names, url) and
    allows ``limit`` up to 200; full rows cap at 100. ``session`` defaults to
    the newest session that has drafts. In a session that has convened, the
    drafts left are LCs never introduced; an introduced LC leaves this list
    and ``get_bill`` with its LC number finds the bill. Freshness is in
    ``_meta``.
    """
    conn = _conn()
    filters: dict[str, Any] = {
        "subject": subject,
        "requester": requester,
        "status": status,
        "changed_since": changed_since,
        "match": match,
    }
    drafts = q.search_drafts(
        conn, query, session, drafter, requester_type, limit, offset,
        compact=compact, **filters,
    )
    total = q.count_drafts(conn, query, session, drafter, requester_type, **filters)
    return _with_meta(
        {"drafts": drafts, **_page_info(total, offset, len(drafts))}
    )


@_threaded_tool
def facet_counts(
    group_by: str,
    session: int | None = None,
    scope: str = "drafts",
    query: str | list[str] | None = None,
    subject: str | list[str] | None = None,
    requester: str | None = None,
    requester_type: str | None = None,
    drafter: str | None = None,
    status: str | None = None,
    changed_since: str | None = None,
    limit: int = 100,
    match: str = "substring",
) -> dict[str, Any]:
    """Count one session's drafts and/or bills, grouped by one property.

    Data source: bills.legmt.gov API via this repo's pipeline. The
    distribution question ("how many drafts per subject / status / drafter /
    requester?") without paging through ``search_drafts``.
    ``group_by``: ``subject``, ``status``, ``drafter``, ``requester``,
    ``requester_type`` or ``party``. ``scope``: ``drafts`` (default; the
    unintroduced LC drafts), ``bills`` or ``both``.
    Filters are those of ``search_drafts`` with the same matching (AND
    together; a list within one means OR): ``query`` keyword(s) in the title
    or subjects, ``subject``, ``requester`` (id or name), ``requester_type``,
    ``drafter``, ``status``, ``changed_since``, and ``match`` (``substring``,
    the default, or ``word`` for whole-word ``query`` matching). They apply
    to bills too when the scope includes them: ``query`` is matched this way
    here, not by the full-text search ``search_bills`` runs, and a bill's
    ``status`` matches
    its status, label or key. ``changed_since`` is a draft-status time and is
    refused unless ``scope`` is ``drafts``.
    Returns ``total`` (items matching the filters), ``group_count`` and
    ``groups`` as ``{value, count}``, largest first; with ``scope="both"``
    each group and the total also split into ``drafts`` and ``bills``.
    ``value`` is null for items lacking the property. An item with several
    subjects counts under each, so subject counts sum past ``total``.
    ``requester`` groups carry ``requester_type`` and ``requester_id`` (ids
    repeat across types). ``party`` is the sponsor's, or for an unsponsored
    draft the requesting legislator's; null for agency and committee
    requests. A bill's status group is its label, else its rollup status.
    ``limit`` (default 100, max 500) caps ``groups``; ``group_count`` says
    how many there are. ``session`` defaults to the newest session with
    drafts, or with bills when ``scope`` is ``bills``; an unknown one returns
    ``error``. Freshness is in ``_meta``.
    """
    return _with_meta(
        q.facet_counts(
            _conn(), group_by, session, scope,
            query=query, subject=subject, requester=requester,
            requester_type=requester_type, drafter=drafter, status=status,
            changed_since=changed_since, limit=limit, match=match,
        )
    )


@_threaded_tool
def get_bill(bill_key: str, session: int | None = None) -> dict[str, Any]:
    """Full detail for one bill (metadata, people, hearings, documents, counts).

    Data source: bills.legmt.gov API via this repo's pipeline. Accepts tolerant
    keys ("HB 2", "hb2", "HB-2") and LC draft numbers ("LC 3", "LC0003"): an
    LC that has been introduced returns its bill; one that has not returns the
    draft (``is_draft: true``, ``draft_status``, drafting ``actions``; no
    hearings, documents or votes yet). Every bill carries its
    ``lc_identifier``. People: ``sponsor`` and ``carrier`` (the
    member carrying the bill in the second chamber) as ``{id, name, party,
    district}``; ``drafter`` and ``fiscal_analyst`` (Legislative Services
    staff) as ``{id, name, title}``; ``requester`` as ``{type, id, name,
    party, district}`` where ``type`` says what the id refers to (a
    legislator, an ``AGENCY`` organization, or a committee; party/district
    are for legislators). Each is null when not recorded; an id that does not
    resolve keeps ``name: null``. A draft also carries ``url``, its
    bills.legmt.gov page. Does not
    include the full action list -- use ``get_bill_actions``. Archive sessions
    lack hearings/documents, carrier and fiscal analyst, and their drafters
    have no title. ``session`` defaults to the newest session with bills;
    for an LC number it defaults to the newest session holding that LC, since
    LC numbers restart each session. Freshness is in ``_meta``.
    """
    return _with_meta(q.get_bill(_conn(), bill_key, session))


@_threaded_tool
def get_bill_actions(
    bill_key: str, session: int | None = None, major_only: bool = False
) -> dict[str, Any]:
    """Chronological action history for a bill.

    Data source: bills.legmt.gov API via this repo's pipeline. Each action
    carries a linked ``vote_id`` when a recorded vote references it.
    ``major_only`` keeps only major milestones. ``bill_key`` may be an LC
    number: an introduced one resolves to its bill; one still a draft returns
    ``error`` with ``is_draft: true`` and the draft's ``url`` (``get_bill``
    has its drafting actions). ``session`` defaults to the newest session with
    bills, or for an LC number the newest session holding that LC. Freshness
    is in ``_meta``.
    """
    return _with_meta(
        {"actions": q.get_bill_actions(_conn(), bill_key, session, major_only)}
    )


@_threaded_tool
def get_vote(
    bill_key: str,
    session: int | None = None,
    vote_id: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """Votes on a bill; with ``vote_id``, the full roll grouped by choice.

    Data source: bills.legmt.gov API via this repo's pipeline. Per-legislator
    ballots exist only for live-plane sessions (archive sessions have none).
    Vote ids are namespaced per ``source`` (``'floor'``/``'committee'``); if a
    ``vote_id`` exists in both and ``source`` is omitted, both are returned under
    ``candidates`` -- re-call with ``source`` to get one roll. ``yes``/``no``
    tallies match the official site (proxy and excused-member ballots count;
    ``vote_variants`` breaks them out when present). ``bill_key`` may be an LC
    number: an introduced one resolves to its bill; one still a draft has no
    votes and returns ``error`` with ``is_draft: true`` and the draft's
    ``url``. ``session`` defaults to the newest session with bills, or for an
    LC number the newest session holding that LC. Freshness is in ``_meta``.
    """
    return _with_meta(q.get_vote(_conn(), bill_key, session, vote_id, source))


@_threaded_tool
def get_bill_text(
    bill_key: str,
    session: int | None = None,
    doc_type: str = "bill_text",
    version: str | None = None,
    offset: int = 0,
    limit: int = 20000,
) -> dict[str, Any]:
    """A character slice of an extracted document's markdown text.

    Data source: PDFs from bills.legmt.gov, extracted to markdown by this repo's
    pipeline. Default is the latest ``bill_text`` version; ``version`` selects a
    specific ``version_label`` (see ``available_versions``). Some doc types
    (fiscal notes especially) are image scans with no extracted text -- those
    return empty text and a ``note``. Paginate with ``offset``/``limit`` (never
    more than ``limit`` chars). ``session`` defaults to the newest session
    with bills, or for an LC number the newest session holding that LC.

    ``bill_key`` may be an LC number. An introduced LC resolves to its bill.
    One still a draft has no text here (this server does not carry draft
    text, even when the Legislature has posted it): the response is ``error``
    with ``is_draft: true``, ``lc_identifier`` and ``url``, the draft's
    bills.legmt.gov page, where any posted text is.

    Every response carries a ``citation`` block: a human-readable ``cite``
    line, the permanent docs-service ``api_document_id``, the source PDF's
    md5, a ``pdf_url`` read from the docs service, and the char-range
    ``text_location``. **When quoting this text to a user, include
    ``citation.cite`` and ``pdf_url``** so they can follow up on the official
    source; the link is re-mintable any time from the document id. Freshness
    is in ``_meta``.
    """
    return _with_meta(
        q.get_bill_text(
            _conn(),
            data_root(),
            bill_key,
            session,
            doc_type,
            version,
            offset,
            limit,
        )
    )


@_threaded_tool
def search_bill_text(
    query: str, session: int | None = None, limit: int = 10
) -> dict[str, Any]:
    """Full-text search across extracted document text, with snippets.

    Data source: extracted bill/document markdown. User text is quoted before
    the search (injection-safe); every word must appear. Returns hits with a
    short context snippet, best match first, and ``ranked: true``. When the
    words are so common that ranking every match would be slow (a search for
    "the" or "of the state"), the first ``limit`` matches come back in
    document order instead, with ``ranked: false`` and a ``ranking_note``:
    add a more specific word to get ranked results. Covers every session with extracted text (2001-2023 archive via
    text packs, plus the live plane). When the session has suspect/failed
    documents (image scans, upstream download failures), the response carries
    an ``unsearchable`` block -- count by status, plus the specific text-less
    documents attached to the bills that matched, so absent text is a known
    unknown rather than a silent gap. Each hit carries its permanent
    ``api_document_id``/``file_name`` citation anchor; call ``get_bill_text``
    on a hit for the full ``citation`` block and a fresh PDF link.
    ``session`` defaults to the newest session with bills. Freshness is in ``_meta``.
    """
    conn = _conn()
    found = q.text_search(conn, query, session, limit)
    results = found["results"]
    ordinal = q.resolve_session(conn, session)
    payload: dict[str, Any] = {"results": results, "ranked": found["ranked"]}
    if not found["ranked"]:
        payload["ranking_note"] = (
            "These words are too common to rank every match in bounded time,"
            " so these are the first matches in document order, not the most"
            " relevant. Add a more specific word for ranked results."
        )
    unsearchable = q.unsearchable_docs(
        conn, ordinal, {r["bill_key"] for r in results}
    )
    if unsearchable["count"]:
        payload["unsearchable"] = unsearchable
    if not results:
        note = q.session_note(conn, ordinal, what="documents")
        if note:
            payload["note"] = note
    return _with_meta(payload)


@_threaded_tool
def get_legislator(
    name_or_district: str, session: int | None = None
) -> dict[str, Any]:
    """A legislator's profile, committees, sponsored bills, carried bills (bills
    they carried in the second chamber), and voting stats.

    Data source: bills.legmt.gov API via this repo's pipeline. Resolves by
    legislator id ("135", as requester and sponsor blocks report it),
    district ("HD 42"/"SD 13"), name, or person key. Committees/ballots exist
    only for live-plane sessions. ``session`` defaults to the newest session
    with bills. Freshness is in ``_meta``.
    """
    return _with_meta(q.get_legislator(_conn(), name_or_district, session))


@_threaded_tool
def get_committee(name: str, session: int | None = None) -> dict[str, Any]:
    """A committee's roster, hearings held, and bills it acted on.

    Data source: bills.legmt.gov API via this repo's pipeline. Matches by name
    (partial). Committees/hearings exist only for live-plane sessions.
    ``session`` defaults to the newest session with bills. Freshness is in ``_meta``.
    """
    return _with_meta(q.get_committee(_conn(), name, session))


@_threaded_tool
def whats_new(
    since: str,
    session: int | None = None,
    bill_key: str | None = None,
    change_types: list[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """Changelog of what changed since a timestamp -- the primary live tool.

    Paging, newest first: ``total`` is the full match count and
    ``next_offset`` (null on the last page) is the ``offset`` to pass for the
    next page. ``limit`` is at most 1000, so a busy week does not fit one
    page: keep going until ``next_offset`` is null.


    Data source: this repo's scrape changelog. Entries exist only from scrapes
    run after changelog integration (2026-07-05); older history is absent by
    design. ``ts`` is when the scrape that saw the change started, in UTC;
    entries reach this server some time after that (commit, DB build,
    install), so do not poll with ``since=<time of last poll>``. To miss
    nothing, pass the previous response's ``_meta.upstream_checked_at`` as
    ``since`` (keep the earlier cursor while it is null): every entry not yet
    served has a ``ts`` at or after it. That cursor returns the newest batch
    again (one scrape stamps all its entries with the same ``ts``), so drop
    repeats by ``(ts, bill_key, change_type, summary)``; ``id`` is not stable
    across DB rebuilds. ``since`` is an ISO date or datetime (UTC unless it
    has an offset). Optional ``session``,
    ``bill_key``, and ``change_types`` filters; newest first. LC drafts emit
    ``draft_requested`` / ``draft_status_changed`` / ``draft_title_changed``
    / ``draft_subjects_changed`` / ``draft_drafter_changed`` /
    ``draft_removed`` keyed by LC number, with the upstream status time in
    ``detail.status_date``. A drafter change has no upstream time; its ``ts``
    is the scrape that first saw it. A session's
    drafting history from before the scrape tracked drafts is replayed from
    upstream status dates (``detail.seeded: true``; ``ts`` is then the
    upstream time). A draft status an earlier scrape missed is reported by
    the next one (``detail.backfilled: true``; ``detail.status_date`` says
    when it really happened). A ``bill_key`` that is an LC number also matches the
    ``bill_introduced`` entry of the bill it became. A second
    ``bill_introduced`` with ``detail.previous_lc_identifier`` means the
    Legislature moved that bill number to another LC;
    ``text_version_added`` with ``detail.replaced`` means it swapped a
    document's PDF in place. Scrapes run daily before
    the session, so a change shows up after the next scrape; ``_meta``
    ``upstream_checked_at`` says when that last happened. Freshness is in
    ``_meta``.
    """
    conn = _conn()
    changes = q.whats_new(conn, since, session, bill_key, change_types, limit, offset)
    total = q.count_changes(conn, since, session, bill_key, change_types)
    return _with_meta(
        {"changes": changes, **_page_info(total, max(0, offset), len(changes))}
    )


# --- entrypoint ---------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--no-rebuild",
        action="store_true",
        help="skip the startup freshness check / rebuild (for tests)",
    )
    args = parser.parse_args(argv)

    db_path = _db_path()
    ensure_fresh_db(db_path, rebuild=not args.no_rebuild)
    set_connection(_open_ro(db_path))
    logger.info("Serving mt-legislation MCP over stdio (db=%s)", db_path)
    mcp.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
