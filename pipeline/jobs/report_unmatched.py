"""Report the action-classification unmatched rate across committed bills.

Reads canonical bills straight from ``data/raw/<session>/bills/*.json``, runs
``classify_actions.collect_unmatched``, and prints the overall unmatched rate
plus the most common unmatched (cleaned) descriptions. Reused by the monitor.

Usage:
    python -m pipeline.jobs.report_unmatched [--data-dir data/raw] [--top 20]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from pipeline.config import load_actions, load_legacy_keys
from pipeline.derive.classify_actions import classify_bill_actions
from pipeline.normalize.schema import CanonicalBill


def _iter_bills(session_dir: Path):
    for path in sorted((session_dir / "bills").glob("*.json")):
        yield CanonicalBill.model_validate(json.loads(path.read_text()))


def report(data_dir: Path, top: int = 20) -> dict:
    cfg = load_actions()
    legacy = load_legacy_keys()
    per_session = {}
    grand_total = 0
    grand_unmatched = 0
    grand_counts: dict[str, int] = {}

    sessions = sorted(p.name for p in data_dir.iterdir() if (p / "bills").is_dir())
    for session in sessions:
        total = 0
        unmatched = 0
        counts: dict[str, int] = {}
        for bill in _iter_bills(data_dir / session):
            # The translation table resolves the August 2026 pairs; only what
            # neither the direct match nor the table resolves is unmatched.
            for ca in classify_bill_actions(bill, cfg, legacy):
                total += 1
                if not ca.matched:
                    unmatched += 1
                    counts[ca.key] = counts.get(ca.key, 0) + 1
        per_session[session] = {
            "total": total,
            "unmatched": unmatched,
            "rate": (unmatched / total) if total else 0.0,
        }
        grand_total += total
        grand_unmatched += unmatched
        for k, v in counts.items():
            grand_counts[k] = grand_counts.get(k, 0) + v

    combined_rate = (grand_unmatched / grand_total) if grand_total else 0.0
    top_strings = sorted(grand_counts.items(), key=lambda kv: kv[1], reverse=True)[:top]
    return {
        "per_session": per_session,
        "total": grand_total,
        "unmatched": grand_unmatched,
        "rate": combined_rate,
        "top_unmatched": top_strings,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", default="data/raw", type=Path)
    ap.add_argument("--top", default=20, type=int)
    args = ap.parse_args()

    result = report(args.data_dir, args.top)
    for session, stats in result["per_session"].items():
        print(
            f"{session}: {stats['unmatched']}/{stats['total']} unmatched "
            f"({stats['rate'] * 100:.3f}%)"
        )
    print(
        f"COMBINED: {result['unmatched']}/{result['total']} unmatched "
        f"({result['rate'] * 100:.3f}%)"
    )
    print(f"\nTop {args.top} unmatched (cleaned) descriptions:")
    for desc, count in result["top_unmatched"]:
        print(f"  {count:6}  {desc!r}")


if __name__ == "__main__":
    main()
