"""Unmatched-action monitor: diff the committed corpus against a baseline.

Runs ``classify_actions.collect_unmatched`` across every session listed in
``data/sessions.json`` and compares the resulting unmatched (cleaned) action
descriptions against a committed baseline
(``pipeline/monitor/unmatched-baseline.json``). Any description NOT in the
baseline is *new* — a signal that the upstream API introduced a procedure string
the ported ACTIONS table doesn't know, which the workflow surfaces as a pinned
GitHub issue.

CLI::

    uv run python -m pipeline.monitor.report \
        [--baseline pipeline/monitor/unmatched-baseline.json] \
        [--format text|json] [--inject-test-action STRING]

Exit 0 = no new unmatched strings; exit 20 = new strings found (listed).
``--inject-test-action`` appends a fake description before comparison — used
ONLY by the workflow gate to prove the create-issue path fires.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from pipeline.config import load_actions, load_legacy_keys
from pipeline.derive.classify_actions import collect_unmatched
from pipeline.normalize.schema import CanonicalBill

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = _REPO_ROOT / "data" / "raw"
DEFAULT_SESSIONS_FILE = _REPO_ROOT / "data" / "sessions.json"
DEFAULT_BASELINE = Path(__file__).resolve().parent / "unmatched-baseline.json"

EXIT_NEW_UNMATCHED = 20


def load_baseline(path: Path) -> dict[str, int]:
    """Load the committed baseline map of known unmatched strings -> counts."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return dict(data.get("unmatched", {}))


def session_ordinals(sessions_file: Path = DEFAULT_SESSIONS_FILE) -> list[str]:
    """The session ordinals to scan, from ``data/sessions.json`` keys."""
    data = json.loads(Path(sessions_file).read_text(encoding="utf-8"))
    return sorted(data.keys())


def _iter_bills(session_dir: Path):
    for path in sorted((session_dir / "bills").glob("*.json")):
        yield CanonicalBill.model_validate(json.loads(path.read_text(encoding="utf-8")))


def gather_unmatched(
    ordinals: list[str],
    data_dir: Path,
    config: dict | None = None,
) -> tuple[dict[str, int], int]:
    """Collect unmatched (cleaned) descriptions and total action count.

    Reuses ``collect_unmatched`` per session; totals actions separately so the
    monitor can report an overall rate.
    """
    cfg = config if config is not None else load_actions()
    legacy = load_legacy_keys()
    unmatched: dict[str, int] = {}
    total_actions = 0
    for ordinal in ordinals:
        bills = list(_iter_bills(Path(data_dir) / str(ordinal)))
        for bill in bills:
            total_actions += len(bill.actions)
        for key, count in collect_unmatched(bills, cfg, legacy).items():
            unmatched[key] = unmatched.get(key, 0) + count
    return unmatched, total_actions


def apply_injection(unmatched: dict[str, int], inject: str | None) -> dict[str, int]:
    """Return a copy of ``unmatched`` with ``inject`` added (gate-only)."""
    if not inject:
        return dict(unmatched)
    result = dict(unmatched)
    result[inject] = result.get(inject, 0) + 1
    return result


def diff_baseline(
    unmatched: dict[str, int], baseline: dict[str, int]
) -> dict[str, dict[str, int]]:
    """Split unmatched strings into ``new`` (not in baseline) and ``known``."""
    new = {k: v for k, v in unmatched.items() if k not in baseline}
    known = {k: v for k, v in unmatched.items() if k in baseline}
    return {"new": new, "known": known}


def _as_list(counts: dict[str, int]) -> list[dict]:
    return [
        {"description": k, "count": v}
        for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def build_report(
    ordinals: list[str],
    data_dir: Path,
    baseline: dict[str, int],
    inject: str | None = None,
    config: dict | None = None,
) -> dict:
    """Full monitor result: new/known unmatched lists, total actions, rate."""
    unmatched, total_actions = gather_unmatched(ordinals, data_dir, config)
    unmatched = apply_injection(unmatched, inject)
    diff = diff_baseline(unmatched, baseline)
    total_unmatched = sum(unmatched.values())
    return {
        "new": _as_list(diff["new"]),
        "known": _as_list(diff["known"]),
        "total_actions": total_actions,
        "total_unmatched": total_unmatched,
        "rate": (total_unmatched / total_actions) if total_actions else 0.0,
    }


def exit_code(result: dict) -> int:
    return EXIT_NEW_UNMATCHED if result["new"] else 0


def _print_text(result: dict) -> None:
    print(
        f"unmatched monitor: {result['total_unmatched']}/{result['total_actions']} "
        f"actions unmatched ({result['rate'] * 100:.4f}%)"
    )
    if result["new"]:
        print(f"NEW unmatched strings ({len(result['new'])}):")
        for item in result["new"]:
            print(f"  {item['count']:6}  {item['description']!r}")
    else:
        print("No new unmatched strings (all known to baseline).")
    if result["known"]:
        print(f"Known unmatched strings ({len(result['known'])}):")
        for item in result["known"]:
            print(f"  {item['count']:6}  {item['description']!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Unmatched-action monitor.")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--sessions-file", type=Path, default=DEFAULT_SESSIONS_FILE)
    parser.add_argument("--format", choices=["text", "json"], default="text")
    parser.add_argument("--inject-test-action", default=None)
    args = parser.parse_args(argv)

    baseline = load_baseline(args.baseline)
    ordinals = session_ordinals(args.sessions_file)
    result = build_report(
        ordinals, args.data_dir, baseline, inject=args.inject_test_action
    )

    if args.format == "json":
        print(json.dumps(result, indent=2))
    else:
        _print_text(result)

    return exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
