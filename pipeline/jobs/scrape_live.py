"""Incremental live scrape cycle for one or more live-plane sessions.

CLI::

    uv run python -m pipeline.jobs.scrape_live [--session-ordinal 20251 ...] \
        [--all-live] [--limit-bills N] [--allow-shrink]

``--session-ordinal`` is repeatable; ``--all-live`` expands to every
``session.json`` entry on the live plane that carries a ``sessionId`` (what the
scheduled scrape runs). With neither, the session is
``load_session_config()['active']``. Each session's API id comes from its own
entry. Sessions run one after another in the same process. ``--limit-bills``
caps how many bills are processed (for testing). ``--allow-shrink`` accepts a
bills-search result smaller than the last scrape's (see :func:`check_shrink`).

The incremental core: a bill is normalized to a ``CanonicalBill`` and its
deterministic serialization is compared byte-for-byte against the existing
``data/raw/<ordinal>/bills/<KEY>.json``. Unchanged bills skip their
votes/hearings/exec-action fetches entirely, so a no-change run makes only the
~4 list requests. The per-bill bill file is written LAST and acts as the
transaction commit: if the run is interrupted, an unwritten/stale bill file
means the bill is simply re-fetched on the next run (resumability for free).

Exit codes: 0, everything was scraped; ``EXIT_PARTIAL`` (40), something failed
but what is on disk is consistent and worth committing (scrape.yml commits it,
then fails the run); anything else, commit nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError

from pipeline.config import (
    live_session_id,
    live_sessions,
    load_actions,
    load_bill_statuses,
    load_legacy_keys,
    load_session_config,
)
from pipeline.derive.changelog import (
    append_entries,
    diff_bill,
    diff_drafts,
    number_reassigned,
    read_entries,
    reconcile_draft_statuses,
    seed_draft_history,
)
from pipeline.derive.classify_actions import classify_bill_actions
from pipeline.derive.progress import derive_status
from pipeline.fetch.client import FETCH_ERRORS, LegmtClient, is_transient
from pipeline.fetch.live import (
    get_executive_actions,
    get_hearings,
    get_legislators,
    get_non_standing_committees,
    get_organizations,
    get_staff_members,
    get_standing_committees,
    get_votes,
    search_bills,
)
from pipeline.normalize.from_live import (
    RosterSanityError,
    bill_from_live,
    check_roster_fields,
    check_roster_sanity,
    committees_from_live,
    draft_from_live,
    hearings_from_live,
    legislators_from_live,
    requesters_from_live,
    staff_from_live,
    status_vote_links,
    votes_from_live,
)
from pipeline.normalize.schema import CanonicalBill, CanonicalDraft, CanonicalVote
from pipeline.normalize.serialize import serialize_model, serialize_models

logger = logging.getLogger("pipeline.jobs.scrape_live")

# Repo root: pipeline/jobs/scrape_live.py -> parents[2] == repo root.
_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_ROOT = _REPO_ROOT / "data"

# How many bills to have in flight at once. The LegmtClient semaphore caps
# total HTTP at 5 globally; this just keeps that pipe saturated.
# "Some of it failed, but commit what is on disk." Not 1: that is also what an
# uncaught exception exits with, and a crash must not be committed. Shared with
# sync_documents; scrape.yml hard-codes it (tests/test_workflows.py).
EXIT_PARTIAL = 40

# Pauses before re-trying sessions whose list requests got no answer. The
# client's own retries span about 12 s; these ride out a few-minute blip.
_SESSION_RETRY_WAITS = (60, 180)

_BILL_CONCURRENCY = 8

_COVERAGE = [
    "bills",
    "actions",
    "votes",
    "ballots",
    "hearings",
    "committees",
    "legislators",
    "staff",
]


def key_to_filename(key: str) -> str:
    """`"HB 2"` -> `"HB-2.json"`."""
    return key.replace(" ", "-") + ".json"


def is_introduced_bill(raw: dict) -> bool:
    """True for an actual introduced bill (has both a bill type and number).

    The bills-search endpoint returns, alongside introduced bills, thousands of
    unintroduced Legislative Council DRAFT requests: records with a draftNumber
    (``LC0003``) and a short title but ``billType=None`` and ``billNumber=None``.
    Those cannot form a canonical bill key (``"HB 2"``) and are not bills, so
    the bill snapshot is scoped to introduced bills here; the rest are kept as
    drafts (``drafts.json``, see :func:`_write_drafts`).
    """
    has_type = bool((raw.get("billType") or {}).get("code"))
    has_number = raw.get("billNumber") is not None
    return has_type and has_number


class ShrinkGuardError(RuntimeError):
    """The bills-search result is smaller than the last scrape's by more than
    upstream has ever removed; nothing was written for the session."""


# The record total may fall by this many, or this fraction of the previous
# total if that is more, before the guard trips. Neither live session's
# changelog holds a single draft_removed event, so any real loss is unusual;
# the slack lets a small real removal upstream through. Records _write_drafts
# skips or merges only loosen the comparison further (see check_shrink).
_SHRINK_TOLERANCE_RECORDS = 25
_SHRINK_TOLERANCE_FRACTION = 0.01
# The introduced-bill count may fall by this many. The stored bill_count is
# the rows returned, not distinct bills: one response that repeats a row
# across pages records a count one too high, and since a tripped run writes
# nothing, a guard with no slack would then refuse every correct answer after
# it. Passing a drop this small deletes nothing; the scrape never removes a
# bill file.
_SHRINK_TOLERANCE_BILLS = 2


def check_shrink(
    prev_entry: dict, bills: int, records: int, session_ordinal: int
) -> None:
    """Raise :class:`ShrinkGuardError` if bills-search returned implausibly
    less than the previous scrape recorded for this session.

    The endpoint's only self-check is ``len(content) == totalElements``, which
    ``{"content": [], "totalElements": 0}`` passes. Taken as truth, such an
    answer empties ``drafts.json`` and appends a permanent ``draft_removed``
    line per LC to the append-only changelog (and a ``draft_requested`` line
    each when the next good run puts them back). So the result is compared
    with ``prev_entry``, the session's ``sessions.json`` entry as last
    written, before the session's first write:

    * ``bills`` (introduced bills returned) below the previous ``bill_count``
      by more than ``_SHRINK_TOLERANCE_BILLS``: introduced bills do not go
      away in numbers;
    * ``records`` (everything returned) at zero, or below the previous
      ``bill_count + draft_count`` by more than the tolerance. A draft that is
      introduced becomes a bill in the same response, so introductions do not
      move the total.

    ``draft_count`` counts the drafts WRITTEN, not the records returned:
    records ``_write_drafts`` skipped as malformed or merged as duplicate LCs
    are not in it. The previous total is therefore at or below what upstream
    really returned, which makes the record comparison a floor (looser than
    stated by that skipped count), never a false trip.

    A session with no previous entry, or one that recorded nothing, passes:
    a first scrape has nothing to shrink from.
    """
    prev_bills = prev_entry.get("bill_count") or 0
    prev_total = prev_bills + (prev_entry.get("draft_count") or 0)
    if prev_total == 0:
        return
    if bills < prev_bills - _SHRINK_TOLERANCE_BILLS:
        raise ShrinkGuardError(
            f"session {session_ordinal}: bills-search returned {bills} "
            f"introduced bills, fewer than the {prev_bills} last recorded "
            f"(tolerance {_SHRINK_TOLERANCE_BILLS})"
        )
    tolerance = max(
        _SHRINK_TOLERANCE_RECORDS,
        math.ceil(_SHRINK_TOLERANCE_FRACTION * prev_total),
    )
    if records == 0 or records < prev_total - tolerance:
        raise ShrinkGuardError(
            f"session {session_ordinal}: bills-search returned {records} "
            f"records, against {prev_total} bills and drafts last recorded "
            f"(tolerance {tolerance})"
        )


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@dataclass
class ScrapeSummary:
    total_bills: int = 0
    total_elements: int = 0
    changed: int = 0
    skipped: int = 0
    total_drafts: int = 0
    drafts_skipped: int = 0
    drafts_changed: bool = False
    draft_history_seeded: bool = False
    draft_statuses_backfilled: int = 0
    votes_written: int = 0
    hearings_written: int = 0
    changelog_entries: int = 0
    failures: list[str] = field(default_factory=list)
    elapsed: float = 0.0

    def as_dict(self) -> dict:
        return {
            "total_bills": self.total_bills,
            "total_elements": self.total_elements,
            "changed": self.changed,
            "skipped": self.skipped,
            "total_drafts": self.total_drafts,
            "drafts_skipped": self.drafts_skipped,
            "drafts_changed": self.drafts_changed,
            "draft_history_seeded": self.draft_history_seeded,
            "draft_statuses_backfilled": self.draft_statuses_backfilled,
            "votes_written": self.votes_written,
            "hearings_written": self.hearings_written,
            "changelog_entries": self.changelog_entries,
            "failures": list(self.failures),
            "elapsed": self.elapsed,
        }


class _SessionPaths:
    def __init__(self, data_root: Path, session_ordinal: int) -> None:
        self.data_root = data_root
        self.session_root = data_root / "raw" / str(session_ordinal)
        self.bills_dir = self.session_root / "bills"
        self.votes_dir = self.session_root / "votes"
        self.hearings_dir = self.session_root / "hearings"
        self.drafts_file = self.session_root / "drafts.json"
        self.legislators_file = self.session_root / "legislators.json"
        self.committees_file = self.session_root / "committees.json"
        self.staff_file = self.session_root / "staff.json"
        self.requesters_file = self.session_root / "requesters.json"
        self.sessions_file = data_root / "sessions.json"
        self.changelog_file = data_root / "changelog" / f"{session_ordinal}.jsonl"


@dataclass
class _ChangelogCtx:
    """Everything ``_process_bill`` needs to emit change events on a diff.

    ``config`` carries the ``actions``, ``bill_statuses`` and ``legacy_keys``
    loaders; ``ts`` is the scrape timestamp stamped on every entry
    (injectable for tests).
    """

    config: dict
    session_cfg: dict
    changelog_path: Path
    ts: str


def _derived_status(
    bill: CanonicalBill, ctx: _ChangelogCtx, votes: list[CanonicalVote]
) -> dict:
    """Derive a bill's current status dict (for status_changed detection).

    Must classify exactly as ``pipeline.db.build`` does, or the changelog
    reports a status the server never serves: the live plane reads the
    progress category off the legacy-key table (the normalized files carry
    none since Phase 3), and the third-reading correction needs the bill's
    floor tallies.
    """
    classified = classify_bill_actions(
        bill,
        ctx.config["actions"],
        ctx.config["legacy_keys"],
        votes,
        plane="live",
    )
    return derive_status(
        bill, classified, ctx.session_cfg, ctx.config["bill_statuses"]
    )


def _read_json_list(path: Path) -> list:
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def _read_session_entry(paths: _SessionPaths, session_ordinal: int) -> dict:
    """This session's entry in ``sessions.json`` as last written, or ``{}``."""
    if not paths.sessions_file.exists():
        return {}
    existing = json.loads(paths.sessions_file.read_text(encoding="utf-8"))
    return existing.get(str(session_ordinal)) or {}


async def _process_bill(
    client: LegmtClient,
    raw_bill: dict,
    session_ordinal: int,
    paths: _SessionPaths,
    summary: ScrapeSummary,
    changelog_ctx: _ChangelogCtx | None = None,
) -> None:
    """Normalize one bill; on change, fetch and write its votes/hearings, then
    the bill file last. Records a failure (and leaves the bill file stale) if a
    per-bill fetch fails after retries.

    Normalization (``ValidationError``) is deliberately NOT caught here — model
    drift must abort the whole run so it is noticed, not swallowed.
    """
    bill: CanonicalBill = bill_from_live(raw_bill, session_ordinal)
    serialized = serialize_model(bill)
    bill_path = paths.bills_dir / key_to_filename(bill.key)
    votes_path = paths.votes_dir / key_to_filename(bill.key)
    hearings_path = paths.hearings_dir / key_to_filename(bill.key)

    old_bill_text = (
        bill_path.read_text(encoding="utf-8") if bill_path.exists() else None
    )
    if old_bill_text == serialized:
        summary.skipped += 1
        return

    # Capture the pre-overwrite snapshot BEFORE any write (for the changelog).
    old_bill_json = json.loads(old_bill_text) if old_bill_text is not None else None
    old_votes = _read_json_list(votes_path)
    old_hearings = _read_json_list(hearings_path)

    try:
        raw_votes, exec_actions, raw_hearings = await asyncio.gather(
            get_votes(client, bill.api_bill_id),
            get_executive_actions(client, bill.api_bill_id),
            get_hearings(client, bill.api_bill_id),
        )
    except Exception:  # noqa: BLE001 — record and continue; exit nonzero at end.
        logger.warning("per-bill fetch failed for %s; will retry next run", bill.key)
        summary.failures.append(bill.key)
        return

    votes = votes_from_live(
        raw_votes,
        exec_actions,
        bill.key,
        session_ordinal,
        status_links=status_vote_links(raw_bill),
    )
    hearings = hearings_from_live(raw_hearings, bill.key, session_ordinal)

    # Changelog: diff the previously committed snapshot against the new state.
    if changelog_ctx is not None:
        old_status = (
            _derived_status(
                CanonicalBill.model_validate(old_bill_json),
                changelog_ctx,
                [CanonicalVote.model_validate(v) for v in old_votes],
            )
            if old_bill_json is not None
            else None
        )
        new_status = _derived_status(bill, changelog_ctx, votes)
        entries = diff_bill(
            old_bill_json,
            bill,
            old_votes,
            votes,
            old_hearings,
            hearings,
            old_status,
            new_status,
            ts=changelog_ctx.ts,
        )
        summary.changelog_entries += append_entries(
            changelog_ctx.changelog_path, entries
        )

    if number_reassigned(old_bill_json, bill):
        # The files are named by bill number; these belong to another bill.
        votes_path.unlink(missing_ok=True)
        hearings_path.unlink(missing_ok=True)
    if votes:
        _write_text(votes_path, serialize_models(votes))
        summary.votes_written += 1
    if hearings:
        _write_text(hearings_path, serialize_models(hearings))
        summary.hearings_written += 1

    # Bill file written LAST — the per-bill transaction commit.
    _write_text(bill_path, serialized)
    summary.changed += 1


def _draft_rank(draft: CanonicalDraft) -> tuple:
    """Order duplicate records of one LC: newest status, then highest id."""
    date = draft.draft_status_date
    return (date is not None, date.isoformat() if date else "", str(draft.api_bill_id))


def _write_drafts(
    raw_drafts: list[dict],
    introduced_lcs: set[str],
    session_ordinal: int,
    paths: _SessionPaths,
    summary: ScrapeSummary,
    changelog_ctx: _ChangelogCtx | None,
    *,
    seed_history: bool = False,
    staff_names: dict[int, str] | None = None,
) -> list[CanonicalDraft]:
    """Normalize the session's unintroduced LC drafts and write ``drafts.json``.

    One file per session, sorted by LC identifier, rewritten only when its
    bytes change (so a no-op scrape stays a no-op). Draft changelog events are
    diffed against the previous file before it is overwritten.

    With ``seed_history`` the drafting history up to the previous snapshot
    (or, for a session's first snapshot, up to now) is replayed into the
    changelog first (:func:`seed_draft_history`), so the diff that follows
    picks up exactly where the replay stops. Statuses an earlier diff already
    logged to the session's changelog are left out of the replay.

    After the diff, every scrape (changed snapshot or not) reports any dated
    status the changelog still lacks (:func:`reconcile_draft_statuses`).
    Returns the drafts written.

    Unlike bills, a draft record that fails validation is logged and skipped
    (counted in ``drafts_skipped``), not raised: the draft shape has no
    OpenAPI schema to pin it, and one malformed LC must not abort the bill
    scrape for this session and every live session after it. Two records with
    the same LC keep the one with the newest status (then the higher id), so
    the file stays one-per-LC and byte-stable.
    """
    by_lc: dict[str, CanonicalDraft] = {}
    for r in raw_drafts:
        try:
            draft = draft_from_live(r, session_ordinal)
        except ValidationError as exc:
            summary.drafts_skipped += 1
            logger.warning(
                "skipping draft record id=%r: %d validation error(s)",
                r.get("id") if isinstance(r, dict) else None,
                exc.error_count(),
            )
            continue
        prev = by_lc.get(draft.lc_identifier)
        if prev is not None:
            logger.warning(
                "duplicate draft %s (ids %r, %r); keeping the newest",
                draft.lc_identifier, prev.api_bill_id, draft.api_bill_id,
            )
            if _draft_rank(prev) >= _draft_rank(draft):
                continue
        by_lc[draft.lc_identifier] = draft
    drafts = sorted(by_lc.values(), key=lambda d: d.lc_identifier)
    summary.total_drafts = len(drafts)
    serialized = serialize_models(drafts)
    old_text = (
        paths.drafts_file.read_text(encoding="utf-8")
        if paths.drafts_file.exists()
        else None
    )
    old_json = json.loads(old_text) if old_text is not None else None
    if changelog_ctx is not None and seed_history:
        replay = (
            [CanonicalDraft.model_validate(d) for d in old_json]
            if old_json is not None
            else drafts
        )
        summary.changelog_entries += append_entries(
            changelog_ctx.changelog_path,
            seed_draft_history(
                replay,
                session_ordinal=session_ordinal,
                logged=read_entries(changelog_ctx.changelog_path),
            ),
        )
        summary.draft_history_seeded = True
    changed = old_text != serialized
    if changed and changelog_ctx is not None:
        entries = diff_drafts(
            old_json,
            drafts,
            introduced_lcs,
            session_ordinal=session_ordinal,
            ts=changelog_ctx.ts,
            staff_names=staff_names,
        )
        summary.changelog_entries += append_entries(
            changelog_ctx.changelog_path, entries
        )
    if changelog_ctx is not None:
        # Whatever the diff (this one or an earlier scrape's) did not report:
        # checked against the log itself, so one bad run cannot lose a status
        # for good. Runs on an unchanged snapshot too.
        backfilled = append_entries(
            changelog_ctx.changelog_path,
            reconcile_draft_statuses(
                drafts,
                read_entries(changelog_ctx.changelog_path),
                session_ordinal=session_ordinal,
                ts=changelog_ctx.ts,
            ),
        )
        summary.changelog_entries += backfilled
        summary.draft_statuses_backfilled = backfilled
    if changed:
        _write_text(paths.drafts_file, serialized)
        summary.drafts_changed = True
    return drafts


def _merge_coverage(prev_entry: dict | None) -> list[str]:
    """Union this job's coverage with anything already recorded.

    ``_COVERAGE`` lists only what the live scrape itself populates; other jobs
    (e.g. ``sync_documents``) record additional coverage ("documents", "text")
    in the same session entry. Overwriting would silently drop that, so we keep
    ``_COVERAGE``'s canonical order and append any extra recorded entries.
    """
    coverage = list(_COVERAGE)
    if prev_entry:
        for item in prev_entry.get("coverage", []):
            if item not in coverage:
                coverage.append(item)
    return coverage


def _write_sessions_json(
    paths: _SessionPaths,
    session_ordinal: int,
    session_name: str,
    bill_count: int,
    data_changed: bool = True,
    draft_count: int = 0,
    draft_history_seeded: bool = False,
) -> None:
    existing: dict = {}
    if paths.sessions_file.exists():
        existing = json.loads(paths.sessions_file.read_text(encoding="utf-8"))
    prev_entry = existing.get(str(session_ordinal))
    entry = {
        "name": session_name,
        "plane": "live",
        "coverage": _merge_coverage(prev_entry),
        "last_scraped": datetime.now(timezone.utc).isoformat(),
        "bill_count": bill_count,
        "draft_count": draft_count,
    }
    # Written only once true, so sessions that never seed (one that had
    # convened before seeding existed) keep their entry byte-identical.
    if draft_history_seeded:
        entry["draft_history_seeded"] = True
    # A true no-op run (no bill/vote/hearing/changelog writes AND no other
    # entry-field drift) keeps the previous last_scraped so sessions.json is
    # byte-identical and the scheduled scrape commits nothing. The green
    # workflow run itself is the freshness signal for a no-op.
    if prev_entry is not None and not data_changed:
        candidate = {**entry, "last_scraped": prev_entry.get("last_scraped")}
        if candidate == prev_entry:
            entry = candidate
    existing[str(session_ordinal)] = entry
    _write_text(paths.sessions_file, json.dumps(existing, indent=2, sort_keys=True) + "\n")


def _staff_names(paths: _SessionPaths) -> dict[int, str]:
    """Staff id -> display name from the session's ``staff.json``.

    Read back from the file, not from this run's fetch, so a run whose staff
    fetch failed (the previous file is kept) still names drafters. Empty when
    there is no readable file; the drafter event then carries ids only.
    """
    try:
        rows = json.loads(paths.staff_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {r["id"]: r["display_name"] for r in rows if r.get("display_name")}


async def _get_staff_or_none(client: LegmtClient) -> list[dict] | None:
    """Fetch the staff table, or ``None`` if the request fails.

    Staff only resolves drafter / fiscal-analyst names (#71), so an outage of
    that one endpoint must not fail the bill scrape the way a roster or
    committee failure does. The caller leaves the previous ``staff.json`` in
    place; bills still carry their staff ids.
    """
    try:
        return await get_staff_members(client)
    except Exception:  # noqa: BLE001 — degrade to the previous roster; logged.
        logger.warning("staff fetch failed; keeping the previous staff.json", exc_info=True)
        return None


async def _requester_tables(
    client: LegmtClient, legislature_id: int
) -> tuple[list | None, list]:
    """Fetch what requester ids resolve against beyond the roster fetches:
    the organizations table (``AGENCY``) and the previous legislature's
    non-standing committees (its interim committees request this session's
    bills; ``legislature_id - 1`` was the only populated list in October 2026).

    Names only, so either failing degrades (logged) instead of failing the
    scrape: organizations to ``None``, which keeps yesterday's names via
    :func:`requesters_from_live`'s ``previous`` fallback, and the committees
    to an empty list.
    """
    async def _orgs() -> list | None:
        try:
            return await get_organizations(client)
        except Exception:  # noqa: BLE001 — degrade to the previous names; logged.
            logger.warning("organizations fetch failed; keeping previous requester names", exc_info=True)
            return None

    async def _interim() -> list:
        if legislature_id <= 1:
            return []
        try:
            return await get_non_standing_committees(client, legislature_id - 1)
        except Exception:  # noqa: BLE001 — degrade to the previous names; logged.
            logger.warning("previous-legislature committee fetch failed", exc_info=True)
            return []

    return await asyncio.gather(_orgs(), _interim())


async def _run_scrape(
    client: LegmtClient,
    *,
    session_ordinal: int,
    session_id: int,
    legislature_id: int,
    session_name: str,
    data_root: Path,
    limit_bills: int | None,
    changelog_ctx: _ChangelogCtx | None,
    allow_shrink: bool = False,
) -> dict:
    start = time.monotonic()
    paths = _SessionPaths(data_root, session_ordinal)
    summary = ScrapeSummary()

    # 1. All records (one paged request set). The endpoint also returns
    #    unintroduced draft requests; bills and drafts are written apart.
    raw_records, envelope_total = await search_bills(client, session_id)
    raw_bills = [r for r in raw_records if is_introduced_bill(r)]
    raw_drafts = [r for r in raw_records if not is_introduced_bill(r)]
    # Before any --limit-bills cut, so a truncated run cannot report an
    # introduced LC as removed.
    introduced_lcs = {
        lc for r in raw_bills if (lc := (r.get("draft") or {}).get("draftNumber"))
    }
    total_elements = len(raw_bills)
    summary.total_elements = total_elements
    logger.info(
        "bills-search: %d introduced bills and %d drafts of %d records "
        "(envelope totalElements=%d)",
        total_elements,
        len(raw_drafts),
        len(raw_records),
        envelope_total,
    )
    # An empty or short answer must not be written as truth. Checked here,
    # before the session's first write (the roster, below) and before any
    # changelog line. A --limit-bills run records its cut as bill_count, so
    # the next full run only ever sees a lower floor.
    if not allow_shrink:
        check_shrink(
            _read_session_entry(paths, session_ordinal),
            total_elements,
            len(raw_records),
            session_ordinal,
        )

    # 2. Cheap list resources — always refreshed.
    (
        raw_legislators, raw_staff, standing, non_standing, (organizations, interim)
    ) = await asyncio.gather(
        get_legislators(client),
        _get_staff_or_none(client),
        get_standing_committees(client, session_id),
        get_non_standing_committees(client, legislature_id),
        _requester_tables(client, legislature_id),
    )
    # Roster is filtered to legislators actually serving this session (the raw
    # endpoint returns everyone the API has ever known); see serves_session.
    # The sanity gate fails the run LOUDLY (before any roster write) if the
    # filter produced an implausibly small roster — the workflow-red canary for
    # an upstream payload-shape change silently failing the filter closed.
    # Before the session opens there are drafts but no introduced bills and no
    # seated roster; the gate waives its floor (with a warning) in that state.
    legislators = legislators_from_live(raw_legislators, session_ordinal)
    check_roster_sanity(
        raw_legislators,
        len(legislators),
        session_ordinal,
        introduced_bills=total_elements,
    )
    # ...and a roster of the right size whose rows carry no chamber or district
    # is the same drift in a form the count cannot see.
    check_roster_fields(legislators, session_ordinal)
    committees = committees_from_live(standing, non_standing)
    # The whole staff table, unfiltered: drafter / fiscal-analyst ids on bills
    # resolve against it (#71). Session-independent upstream, so both live
    # sessions get an identical copy.
    # A failed staff fetch keeps the previous staff.json (see _get_staff_or_none).
    staff = staff_from_live(raw_staff, session_ordinal) if raw_staff is not None else []
    _write_text(paths.legislators_file, serialize_models(legislators))
    _write_text(paths.committees_file, serialize_models(committees))
    if raw_staff is not None:
        _write_text(paths.staff_file, serialize_models(staff))
    logger.info(
        "wrote %d legislators, %d committees, %d staff",
        len(legislators),
        len(committees),
        len(staff),
    )

    if limit_bills is not None:
        raw_bills = raw_bills[:limit_bills]
    summary.total_bills = len(raw_bills)

    # 3. Per-bill incremental processing, bounded by _BILL_CONCURRENCY.
    sem = asyncio.Semaphore(_BILL_CONCURRENCY)
    processed = 0

    async def _worker(raw_bill: dict) -> None:
        nonlocal processed
        async with sem:
            await _process_bill(
                client, raw_bill, session_ordinal, paths, summary, changelog_ctx
            )
        processed += 1
        if processed % 100 == 0:
            logger.info(
                "progress: %d/%d bills (%d changed, %d skipped, %d failed)",
                processed,
                summary.total_bills,
                summary.changed,
                summary.skipped,
                len(summary.failures),
            )

    await asyncio.gather(*(_worker(rb) for rb in raw_bills))

    # 3b. Unintroduced LC drafts, after the bills: a draft introduced this run
    #     leaves drafts.json silently because its bill_introduced entry (which
    #     carries the LC) was just written.
    #     A session that has not convened gets its drafting history replayed
    #     into the changelog once; afterwards sessions.json remembers it.
    already_seeded = bool(
        _read_session_entry(paths, session_ordinal).get("draft_history_seeded")
    )
    drafts = _write_drafts(
        raw_drafts, introduced_lcs, session_ordinal, paths, summary, changelog_ctx,
        seed_history=not already_seeded and total_elements == 0,
        staff_names=_staff_names(paths),
    )

    # 3c. Requester names for every (type, id) the session's bills and drafts
    #     carry. Built from all bills, not the --limit-bills cut.
    refs = {
        ((r.get("draft") or {}).get("requesterType"),
         (r.get("draft") or {}).get("requesterId"))
        for r in raw_records if is_introduced_bill(r)
    } | {(d.requester_type, d.requester_id) for d in drafts}
    requesters = requesters_from_live(
        refs,
        raw_legislators,
        organizations,
        [*(standing or []), *(non_standing or []), *(interim or [])],
        previous=_read_json_list(paths.requesters_file),
    )
    _write_text(paths.requesters_file, serialize_models(requesters))
    logger.info(
        "wrote %d requesters (%d unresolved)",
        len(requesters),
        sum(1 for r in requesters if r.name is None),
    )

    # 4. sessions.json (bill_count == bills processed; == totalElements on a
    #    full run).
    _write_sessions_json(
        paths,
        session_ordinal,
        session_name,
        summary.total_bills,
        data_changed=(
            summary.changed > 0
            or summary.changelog_entries > 0
            or summary.drafts_changed
        ),
        draft_count=summary.total_drafts,
        draft_history_seeded=already_seeded or summary.draft_history_seeded,
    )

    summary.elapsed = time.monotonic() - start
    return summary.as_dict()


async def run_scrape(
    *,
    session_ordinal: int,
    session_id: int,
    legislature_id: int,
    session_name: str,
    data_root: Path,
    limit_bills: int | None = None,
    client: LegmtClient | None = None,
    emit_changelog: bool = True,
    allow_shrink: bool = False,
) -> dict:
    """Run one incremental scrape cycle. Returns a summary dict.

    Manages its own :class:`LegmtClient` unless one is injected (tests rely on
    respx intercepting httpx globally, so either works). When ``emit_changelog``
    is set (default), typed change events for every changed bill are appended to
    ``data/changelog/<ordinal>.jsonl``. ``allow_shrink`` skips
    :func:`check_shrink`, for a run the operator knows returns less.
    """
    data_root = Path(data_root)
    changelog_ctx: _ChangelogCtx | None = None
    if emit_changelog:
        changelog_ctx = _ChangelogCtx(
            config={
                "actions": load_actions(),
                "bill_statuses": load_bill_statuses(),
                "legacy_keys": load_legacy_keys(),
            },
            session_cfg=load_session_config(),
            changelog_path=data_root / "changelog" / f"{session_ordinal}.jsonl",
            ts=datetime.now(timezone.utc).isoformat(),
        )

    if client is not None:
        return await _run_scrape(
            client,
            session_ordinal=session_ordinal,
            session_id=session_id,
            legislature_id=legislature_id,
            session_name=session_name,
            data_root=data_root,
            limit_bills=limit_bills,
            changelog_ctx=changelog_ctx,
            allow_shrink=allow_shrink,
        )
    async with LegmtClient() as owned:
        return await _run_scrape(
            owned,
            session_ordinal=session_ordinal,
            session_id=session_id,
            legislature_id=legislature_id,
            session_name=session_name,
            data_root=data_root,
            limit_bills=limit_bills,
            changelog_ctx=changelog_ctx,
            allow_shrink=allow_shrink,
        )


def _print_summary(summary: dict, session_ordinal: int | None = None) -> None:
    print("=" * 60)
    print(f"scrape_live summary{f' (session {session_ordinal})' if session_ordinal else ''}")
    print(f"  total bills:      {summary['total_bills']}")
    print(f"  totalElements:    {summary['total_elements']}")
    print(f"  drafts:           {summary['total_drafts']}"
          f" ({summary['drafts_skipped']} skipped)")
    print(f"  changed/new:      {summary['changed']}")
    print(f"  skipped:          {summary['skipped']}")
    print(f"  votes written:    {summary['votes_written']}")
    print(f"  hearings written: {summary['hearings_written']}")
    print(f"  changelog entries:{summary['changelog_entries']}")
    print(f"  failures:         {len(summary['failures'])}")
    if summary["failures"]:
        print(f"    {', '.join(summary['failures'])}")
    print(f"  elapsed:          {summary['elapsed']:.1f}s")
    print("=" * 60)


def main(argv: list[str] | None = None, data_root: Path | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    config = load_session_config()
    active = config["active"]
    sessions = config.get("sessions", {})

    parser = argparse.ArgumentParser(description="Incremental live scrape cycle.")
    parser.add_argument(
        "--session-ordinal",
        type=int,
        action="append",
        dest="session_ordinals",
        help="session to scrape; repeatable. Default: the active session.",
    )
    parser.add_argument(
        "--all-live",
        action="store_true",
        help="scrape every live-plane session in session.json that has a sessionId",
    )
    parser.add_argument("--limit-bills", type=int, default=None)
    parser.add_argument(
        "--allow-shrink",
        action="store_true",
        help="accept a bills-search result smaller than the last scrape's, "
        "after confirming upstream really removed the records. Not for a "
        "session that has left the live plane: flip its plane to archive "
        "instead (docs/RUNBOOK-2027.md section 8)",
    )
    args = parser.parse_args(argv)

    if args.all_live and args.session_ordinals:
        parser.error("--all-live and --session-ordinal are mutually exclusive")
    if args.all_live:
        ordinals = [int(s["sessionOrdinal"]) for s in live_sessions(config)]
        if not ordinals:
            parser.error("no live-plane session with a sessionId in session.json")
    else:
        ordinals = args.session_ordinals or [active["sessionOrdinal"]]
    try:
        session_ids = {o: live_session_id(config, o) for o in ordinals}
    except KeyError as exc:
        parser.error(exc.args[0])

    root = data_root if data_root is not None else DEFAULT_DATA_ROOT

    # Sessions run one after another so a single data commit carries all of
    # them (scrape.yml). A failure in one does not skip the rest: what the
    # others wrote is still worth committing, and the exit code says red.
    # Every failure caught here happens before the session's first write.
    # Anything else (model drift above all) still aborts the run.
    scraped = 0
    incomplete = False
    gate_tripped = False
    waits = iter(_SESSION_RETRY_WAITS)
    pending = list(ordinals)
    retry: list[int] = []
    while pending:
        session_ordinal = pending.pop(0)
        session_id = session_ids[session_ordinal]
        # MTFP passes the same value as sessionId for the legislatureId param.
        legislature_id = session_id
        session_name = sessions.get(str(session_ordinal), {}).get(
            "name", f"Session {session_ordinal}"
        )
        try:
            summary = asyncio.run(
                run_scrape(
                    session_ordinal=session_ordinal,
                    session_id=session_id,
                    legislature_id=legislature_id,
                    session_name=session_name,
                    data_root=root,
                    limit_bills=args.limit_bills,
                    allow_shrink=args.allow_shrink,
                )
            )
        except RosterSanityError as exc:
            logger.error("roster sanity gate tripped for %s: %s", session_ordinal, exc)
            incomplete = gate_tripped = True
        except ShrinkGuardError as exc:
            logger.error(
                "shrink guard tripped: %s; nothing written for this session. "
                "Check upstream before anything else: --allow-shrink is only "
                "for records upstream really removed. If the session has moved "
                "to the archive, flip its plane instead (docs/RUNBOOK-2027.md "
                "section 8)",
                exc,
            )
            incomplete = gate_tripped = True
        except FETCH_ERRORS as exc:
            logger.error("could not fetch session %s: %r", session_ordinal, exc)
            if is_transient(exc):
                retry.append(session_ordinal)
            else:
                incomplete = True
        else:
            scraped += 1
            _print_summary(summary, session_ordinal)
            if summary["failures"]:
                logger.error(
                    "%d bill(s) failed to fetch for %s",
                    len(summary["failures"]),
                    session_ordinal,
                )
                incomplete = True
        if not pending and retry:
            wait = next(waits, None)
            if wait is None:
                logger.error("giving up on session(s) %s", retry)
                incomplete = True
                break
            logger.warning("retrying session(s) %s in %d s", retry, wait)
            time.sleep(wait)
            pending, retry = retry, []

    if not incomplete:
        return 0
    if scraped:
        return EXIT_PARTIAL
    return 3 if gate_tripped else 1


if __name__ == "__main__":
    raise SystemExit(main())
