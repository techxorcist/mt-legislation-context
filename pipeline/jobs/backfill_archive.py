"""One-shot archive-plane backfill for a single historical session.

CLI::

    uv run python -m pipeline.jobs.backfill_archive --session 20231 \
        [--limit-bills N]

Pages the archive bills-search for ``--session`` (which is BOTH the archive
``sessionId`` and the ordinal we store under — ``data/raw/<session>/``),
filters to introduced bills, normalizes each to a ``CanonicalBill`` and writes
``data/raw/<session>/bills/<KEY>.json`` in the same layout and deterministic
serialization as the live scrape.

The archive embeds each bill's full action history in the search result, so
there are no per-bill fetches. It exposes no roll-call ballots, hearings,
committee list or legislator list (see ``tests/fixtures/archive/PROBE-NOTES.md``),
so ``bills/`` is written plus a ``staff.json`` synthesised from the drafters
inlined on those bills (#71) — no ``votes/``, ``hearings/``, ``committees.json``
or ``legislators.json``. ``data/sessions.json`` records ``plane: "archive"`` with
an honest ``coverage`` list.

Idempotent: a bill file is rewritten only when its deterministic serialization
changes, so a re-run against unchanged upstream data produces zero diffs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from pipeline.fetch.archive import get_sessions, search_bills
from pipeline.fetch.client import LegmtClient
from pipeline.normalize.from_archive import (
    bill_from_archive,
    is_introduced_bill,
    staff_from_archive,
)
from pipeline.normalize.serialize import serialize_model, serialize_models

logger = logging.getLogger("pipeline.jobs.backfill_archive")

# Repo root: pipeline/jobs/backfill_archive.py -> parents[2] == repo root.
_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_ROOT = _REPO_ROOT / "data"

# The archive plane supplies bills with embedded action history, and nothing
# else (no roll-call ballots, hearings, committees or legislators). "staff" is
# the drafter roster synthesised from each bill's inline drafters[] (#71).
_COVERAGE = ["bills", "actions", "staff"]


def key_to_filename(key: str) -> str:
    """`"HB 2"` -> `"HB-2.json"`."""
    return key.replace(" ", "-") + ".json"


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@dataclass
class BackfillSummary:
    total_records: int = 0
    introduced: int = 0
    expected_from_counts: int | None = None
    changed: int = 0
    skipped: int = 0
    elapsed: float = 0.0
    failures: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "total_records": self.total_records,
            "introduced": self.introduced,
            "expected_from_counts": self.expected_from_counts,
            "changed": self.changed,
            "skipped": self.skipped,
            "elapsed": self.elapsed,
            "failures": list(self.failures),
        }


def _expected_from_counts(counts: dict) -> int | None:
    """Sum the per-type introduced totals (everything but ``NoBillType``)."""
    bill_types = counts.get("billTypes")
    if not isinstance(bill_types, dict):
        return None
    return sum(v for k, v in bill_types.items() if k != "NoBillType")


def _recorded_plane(data_root: Path, session_id: int) -> str | None:
    """The ``plane`` recorded for ``session_id`` in ``data/sessions.json``.

    Returns ``None`` if sessions.json is absent or has no entry for it.
    """
    sessions_file = data_root / "sessions.json"
    if not sessions_file.exists():
        return None
    existing = json.loads(sessions_file.read_text(encoding="utf-8"))
    entry = existing.get(str(session_id))
    if not isinstance(entry, dict):
        return None
    return entry.get("plane")


def _session_name(sessions: list[dict], session_id: int) -> str:
    for s in sessions:
        if s.get("sessionId") == session_id:
            return s.get("sessionName") or f"Session {session_id}"
    raise ValueError(f"session {session_id} not found in archive sessions list")


def _merge_coverage(prev_entry: dict | None) -> list[str]:
    """Union this job's coverage with anything already recorded for the session.

    ``_COVERAGE`` lists only what the archive backfill populates; ``sync_documents``
    records "documents"/"text" on the same entry. Overwriting would silently drop
    that, so keep ``_COVERAGE``'s order and append extra recorded entries.
    """
    coverage = list(_COVERAGE)
    if prev_entry:
        for item in prev_entry.get("coverage", []):
            if item not in coverage:
                coverage.append(item)
    return coverage


def _write_sessions_json(
    sessions_file: Path,
    session_ordinal: int,
    session_name: str,
    bill_count: int,
) -> None:
    existing: dict = {}
    if sessions_file.exists():
        existing = json.loads(sessions_file.read_text(encoding="utf-8"))
    prev_entry = existing.get(str(session_ordinal))
    existing[str(session_ordinal)] = {
        "name": session_name,
        "plane": "archive",
        "coverage": _merge_coverage(prev_entry),
        "last_scraped": datetime.now(timezone.utc).isoformat(),
        "bill_count": bill_count,
    }
    _write_text(
        sessions_file, json.dumps(existing, indent=2, sort_keys=True) + "\n"
    )


async def _run_backfill(
    client: LegmtClient,
    *,
    session_id: int,
    data_root: Path,
    limit_bills: int | None,
) -> dict:
    start = time.monotonic()
    summary = BackfillSummary()

    session_root = data_root / "raw" / str(session_id)
    bills_dir = session_root / "bills"
    sessions_file = data_root / "sessions.json"

    sessions = await get_sessions(client)
    session_name = _session_name(sessions, session_id)

    records, total, counts = await search_bills(client, session_id)
    summary.total_records = total
    summary.expected_from_counts = _expected_from_counts(counts)

    introduced = [r for r in records if is_introduced_bill(r)]
    summary.introduced = len(introduced)
    logger.info(
        "archive search: %d introduced bills of %d records "
        "(counts-derived introduced=%s)",
        summary.introduced,
        summary.total_records,
        summary.expected_from_counts,
    )

    if limit_bills is not None:
        introduced = introduced[:limit_bills]

    for raw in introduced:
        # ValidationError is deliberately NOT caught — model drift must abort.
        bill = bill_from_archive(raw, session_id)
        serialized = serialize_model(bill)
        bill_path = bills_dir / key_to_filename(bill.key)
        if bill_path.exists() and bill_path.read_text(encoding="utf-8") == serialized:
            summary.skipped += 1
            continue
        _write_text(bill_path, serialized)
        summary.changed += 1

    # Drafter roster for the DB staff join. Written only on a full run: a
    # --limit-bills run would truncate the roster for bills it never touched.
    if limit_bills is None:
        staff_path = session_root / "staff.json"
        staff_text = serialize_models(staff_from_archive(introduced))
        if not staff_path.exists() or staff_path.read_text(encoding="utf-8") != staff_text:
            _write_text(staff_path, staff_text)

    written = summary.changed + summary.skipped
    _write_sessions_json(sessions_file, session_id, session_name, written)

    summary.elapsed = time.monotonic() - start
    return summary.as_dict()


async def run_backfill(
    *,
    session_id: int,
    data_root: Path,
    limit_bills: int | None = None,
    client: LegmtClient | None = None,
) -> dict:
    """Run one archive backfill. Returns a summary dict.

    Manages its own :class:`LegmtClient` unless one is injected (tests rely on
    respx intercepting httpx globally, so either works).
    """
    data_root = Path(data_root)
    if client is not None:
        return await _run_backfill(
            client, session_id=session_id, data_root=data_root, limit_bills=limit_bills
        )
    async with LegmtClient() as owned:
        return await _run_backfill(
            owned, session_id=session_id, data_root=data_root, limit_bills=limit_bills
        )


def _print_summary(session_id: int, summary: dict) -> None:
    print("=" * 60)
    print(f"backfill_archive summary (session {session_id})")
    print(f"  total records:      {summary['total_records']}")
    print(f"  introduced bills:   {summary['introduced']}")
    print(f"  expected (counts):  {summary['expected_from_counts']}")
    print(f"  changed/new:        {summary['changed']}")
    print(f"  skipped:            {summary['skipped']}")
    print(f"  failures:           {len(summary['failures'])}")
    print(f"  elapsed:            {summary['elapsed']:.1f}s")
    print("=" * 60)


def main(argv: list[str] | None = None, data_root: Path | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    parser = argparse.ArgumentParser(description="One-shot archive-plane backfill.")
    parser.add_argument(
        "--session",
        type=int,
        required=True,
        help="Archive sessionId == storage ordinal, e.g. 20231 for 2023 regular.",
    )
    parser.add_argument("--limit-bills", type=int, default=None)
    parser.add_argument(
        "--data-root",
        type=Path,
        default=None,
        help=(
            "Write under this data tree instead of the repo's data/. Use a "
            "scratch directory for parity verification so the canonical tree "
            "is never touched."
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Override the live-plane clobber guard. Only use with a scratch "
            "--data-root for parity verification; never over canonical live data."
        ),
    )
    args = parser.parse_args(argv)

    # Precedence: injected function param (tests) > --data-root > repo default.
    root = data_root if data_root is not None else (
        args.data_root if args.data_root is not None else DEFAULT_DATA_ROOT
    )

    # Clobber guard: a session already captured on the LIVE plane holds the
    # canonical, richer snapshot (ballots/hearings/committees/legislators). The
    # archive plane carries only bills+actions, so backfilling over it would
    # silently downgrade coverage and rewrite bill files. Refuse unless --force.
    plane = _recorded_plane(root, args.session)
    if plane == "live" and not args.force:
        logger.error(
            "session %d is recorded as plane 'live' in %s; the live snapshot is "
            "canonical. Refusing to overwrite it with an archive backfill. Re-run "
            "with --force (and a scratch --data-root) only for parity checks.",
            args.session,
            root / "sessions.json",
        )
        return 2

    summary = asyncio.run(
        run_backfill(
            session_id=args.session, data_root=root, limit_bills=args.limit_bills
        )
    )
    _print_summary(args.session, summary)

    # Consistency gate: introduced-bill count must match the counts-derived
    # total (unless capped for testing).
    if (
        args.limit_bills is None
        and summary["expected_from_counts"] is not None
        and summary["introduced"] != summary["expected_from_counts"]
    ):
        logger.error(
            "introduced (%d) != counts-derived introduced (%d)",
            summary["introduced"],
            summary["expected_from_counts"],
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
