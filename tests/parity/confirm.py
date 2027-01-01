"""Tell an upstream edit the MCP has not seen yet from a real divergence.

A draft's status carries an upstream timestamp, so the parity check can excuse
a status that changed after the MCP last checked upstream. Its title,
subjects, drafter and requester carry none: when one of those differs, nothing
in either payload says whether upstream changed it five minutes ago or the MCP
has been wrong for a week. On 2026-11-16 two retitles (LC0413, LC0098), each
made between a scrape and the parity run minutes later, opened the parity
alert twice in one hour.

The missing timestamp is supplied by the check itself: the time a parity run
first saw upstream holding the value, carried from run to run in the report
file. The lag rule is then the same as for statuses. A difference in an
undated field fails only once the MCP has checked upstream *after* that first
sighting and still disagrees. Until then it is ``unconfirmed``: reported, not
failed. Two runs with no scrape between them cannot confirm anything.

More than ``max_unconfirmed`` such differences in one run fail at once, with
no waiting: editing lag is a handful of drafts, and a normalizer that drops a
field is hundreds (93 requester names on 2026-11-15).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

# Fields upstream serves with no time of change. ``status`` and
# ``status_date`` are dated by the status itself and never wait.
UNDATED_FIELDS = frozenset(
    {"title", "subjects", "drafter", "requester_type", "requester_id", "requester_name"}
)


@dataclass
class Divergence:
    lc: str
    field: str
    upstream: Any
    mcp: Any
    lag: bool  # upstream changed after the MCP last looked: reported, not failed
    # Undated fields only: when a parity run first saw upstream hold this
    # value (UTC ISO), and whether the MCP has yet to check upstream since.
    first_seen: str | None = None
    unconfirmed: bool = False


def _key(lc: str, field: str, upstream: Any) -> str:
    return json.dumps([lc, field, upstream], sort_keys=True, default=str)


def load_previous(path: str | Path | None) -> dict[str, str]:
    """First-sighting times from the previous run's report, by divergence.

    ``{}`` when there is no usable report (first run, an evicted cache, a
    truncated file, or the list-shaped report written before this module):
    every undated divergence then counts as seen for the first time, which
    delays a failure by one scrape and never hides one.
    """
    if not path:
        return {}
    try:
        report = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(report, dict):
        return {}
    seen: dict[str, str] = {}
    for row in report.get("divergences") or []:
        if isinstance(row, dict) and row.get("first_seen"):
            seen[_key(row.get("lc"), row.get("field"), row.get("upstream"))] = row["first_seen"]
    return seen


def confirm(
    divergences: list[Divergence],
    *,
    previous: dict[str, str],
    checked_at: datetime | None,
    now: datetime,
) -> None:
    """Stamp ``first_seen`` and ``unconfirmed`` on undated divergences, in place.

    ``checked_at`` is when the MCP last confirmed upstream; ``now`` is when
    this run read upstream. With no ``checked_at`` nothing can be excused.
    A divergence already excused as ``lag`` is left alone.
    """
    for d in divergences:
        if d.lag or d.field not in UNDATED_FIELDS:
            continue
        d.first_seen = previous.get(_key(d.lc, d.field, d.upstream)) or now.isoformat()
        d.unconfirmed = (
            checked_at is not None and datetime.fromisoformat(d.first_seen) >= checked_at
        )


def split(
    divergences: list[Divergence], max_unconfirmed: int
) -> tuple[list[Divergence], list[Divergence]]:
    """``(failing, waiting)``. Past the cap nothing waits."""
    waiting = [d for d in divergences if d.unconfirmed and not d.lag]
    failing = [d for d in divergences if not d.lag and not d.unconfirmed]
    if len(waiting) > max_unconfirmed:
        return failing + waiting, []
    return failing, waiting


def write_report(
    path: str | Path,
    divergences: list[Divergence],
    *,
    checked_at: datetime | None,
    now: datetime,
) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(
        json.dumps(
            {
                "observed_at": now.isoformat(),
                "checked_at": checked_at.isoformat() if checked_at else None,
                "divergences": [asdict(d) for d in divergences],
            },
            indent=1,
            default=str,
        ),
        encoding="utf-8",
    )


_UPSTREAM_TZ = ZoneInfo("America/Denver")


def _utc(ts: str) -> datetime:
    """An upstream time (naive Montana local) or a UTC ``ts`` as aware UTC."""
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_UPSTREAM_TZ)
    return dt.astimezone(timezone.utc)


def status_reported(lc: str, status: str, status_date: str, changes: list[dict]) -> bool:
    """Does a ``whats_new`` entry report this very status entry of ``lc``?

    The entry must carry the status's own upstream time in
    ``detail.status_date``. Matching on the status name alone let an earlier
    event stand in for a status entered a second time (LC0798's second
    "Draft On Hold"), which is the case the feed used to drop.

    Entries written before diffs recorded ``status_date`` can only be matched
    by name; one counts when the scrape that wrote it (``ts``) ran at or
    after the status was set, so it cannot be an older status of that name.
    """
    at = _utc(status_date)
    for c in changes:
        if c["bill_key"] != lc:
            continue
        detail = c.get("detail") or {}
        if detail.get("status_date"):
            if _utc(detail["status_date"]) == at:
                return True
        elif (
            (detail.get("new_draft_status") or detail.get("draft_status")) == status
            and _utc(c["ts"]) >= at
        ):
            return True
    return False


def late_backfills(changes: list[dict], cutoff: datetime) -> list[dict]:
    """``whats_new`` entries showing the scrape's diff missed a status.

    Each scrape reports, after its diff, any dated status the changelog lacks
    (``detail.backfilled``). The diff should leave it nothing to do, so the
    scrape summary's ``draft_statuses_backfilled`` is expected to be zero.
    The exception is what earlier versions of the diff missed, which stays in
    the changelog for good: the backlog from before it compared status ids,
    and LC1992's two statuses of 2026-11-23, missed because the draft was
    first listed with no status at all. All of it was set before ``cutoff``
    (the last scrape made with a diff known to miss statuses). A backfilled
    entry for a status set after ``cutoff`` is a status the current diff
    failed to report.
    """
    return [
        c
        for c in changes
        if (c.get("detail") or {}).get("backfilled")
        and _utc(c["detail"]["status_date"]) > cutoff
    ]
