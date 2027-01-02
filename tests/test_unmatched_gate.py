"""Enforce the action-classification unmatched-rate gate over committed data.

This intentionally reads ``data/raw/`` directly (per the task brief) rather than
fixtures: the gate is a property of the whole committed corpus.

Policy (chosen in T11 after the deep 1999-2021 archive backfill):

* **Live plane** (the sessions the daily scrape actively updates): strict
  ``< 2%`` unmatched. This is where classification drift actually matters -- a
  new upstream procedure string the ported MTFP ACTIONS table misses must trip
  the gate. Currently 0%.
* **Archive plane** (long-closed historical sessions): a looser, documented
  ceiling. Pre-2017 sessions carry a large, FIXED body of Legislative-Council
  drafting-workflow rows (e.g. "Draft in Assembly/Executive Director Review")
  that MTFP never modeled. ``actions.json`` is a verbatim MTFP port and may not
  be extended to cover them, so these are legitimately unmatched. They are
  recorded string-by-string in ``pipeline/monitor/unmatched-baseline.json`` (so
  the monitor still flags genuinely-new strings), and the aggregate archive rate
  is bounded here as a coarse regression backstop.

A single combined ``< 2%`` gate is not applied because it would fail purely on
immutable historical vocabulary, with no corresponding data-quality problem.

The rate gate alone cannot see one missing ``(name, result)`` pair. On
2027-01-01 upstream rewrote 14 third-reading results of 2025 to
``BILL_NOT_CONCURRED``, a pair the translation table did not hold: 14 of
57,399 rows (0.02%) went unmatched, well under the gate, while a row that
decides whether a bill is alive was ignored. So the live plane is also held
to zero unresolved rows, and the failure names the pair and the bills.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pipeline.config import load_actions, load_legacy_keys
from pipeline.derive.classify_actions import classify_bill_actions, pair_id
from pipeline.jobs.report_unmatched import _iter_bills, report

_REPO = Path(__file__).resolve().parents[1]
DATA_DIR = _REPO / "data" / "raw"
SESSIONS_FILE = _REPO / "data" / "sessions.json"

# Strict gate for actively-scraped sessions.
LIVE_MAX_RATE = 0.02
# Documented ceiling for closed historical sessions (current ~3.4%; headroom for
# a re-scrape regression while still failing on a real classification collapse).
ARCHIVE_MAX_RATE = 0.05


def _planes() -> dict[str, str]:
    data = json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
    return {ordinal: meta.get("plane", "archive") for ordinal, meta in data.items()}


@pytest.mark.skipif(not DATA_DIR.exists(), reason="committed data/raw not present")
def test_unmatched_rate_per_plane():
    result = report(DATA_DIR)
    assert result["total"] > 0
    planes = _planes()

    for plane in ("live", "archive"):
        u = t = 0
        for ordinal, stats in result["per_session"].items():
            if planes.get(ordinal, "archive") == plane:
                u += stats["unmatched"]
                t += stats["total"]
        if t == 0:
            continue
        rate = u / t
        ceiling = LIVE_MAX_RATE if plane == "live" else ARCHIVE_MAX_RATE
        assert rate < ceiling, (
            f"{plane}-plane unmatched rate {rate * 100:.3f}% exceeds "
            f"{ceiling * 100:.1f}% gate ({u}/{t}); "
            f"top unmatched: {result['top_unmatched'][:10]}"
        )


@pytest.mark.skipif(not DATA_DIR.exists(), reason="committed data/raw not present")
def test_live_plane_has_no_unmatched_pair():
    """Every action of a live-plane session resolves to an ACTIONS key.

    An unresolved row carries no flags, so the bill's status is derived as
    if the row were not there. The fix is a table entry, never the baseline
    (RUNBOOK-2027 section 4, outcome 3, or outcome 1 for a new key).
    """
    cfg, legacy = load_actions(), load_legacy_keys()
    rows: dict[str, int] = {}
    bills: dict[str, list[str]] = {}
    live = sorted(ordinal for ordinal, plane in _planes().items() if plane == "live")
    assert live, "data/sessions.json lists no live-plane session"
    for ordinal in live:
        if not (DATA_DIR / ordinal / "bills").is_dir():
            continue
        for bill in _iter_bills(DATA_DIR / ordinal):
            for ca in classify_bill_actions(bill, cfg, legacy):
                if not ca.matched:
                    pair = pair_id(ca.key, ca.action.result)
                    rows[pair] = rows.get(pair, 0) + 1
                    where = f"{ordinal} {bill.key}"
                    if where not in bills.setdefault(pair, []):
                        bills[pair].append(where)
    assert not rows, "live-plane rows no (name|result) pair resolves: " + "; ".join(
        f"{pair!r} on {rows[pair]} row(s) of {', '.join(bills[pair])}" for pair in sorted(rows)
    )
